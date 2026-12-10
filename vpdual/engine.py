"""The decision rules. One call to `Controller.poll()` = one pass over every
configured machine (or one, if a machine id is given).

Every pass reads BOTH sides first, with ONE `vastai show machines --raw` and
ONE `GET /nodes` shared by all machines. If either read fails, nothing is
written to Vast or Paralon (rule 4: never act on unreadable state); only
rule 1's machine half (stop the agent, kill its containers under a renter
the machine shows) still runs. A machine missing from a read holds on its
own.

Rules (all modes):
  1. A Vast renter is running -> Paralon goes unavailable. If Paralon also
     has a running rental on a SPOT node, reclaim it (Vast wins). An
     on-demand rental cannot be reclaimed: warn.
     For a machine with `paralon_agent` set, the Paralon agent is stopped
     too, then the containers it started (inference, downloads, benchmarks):
     a paused node's agent keeps starting them, and they take the Vast
     renter's GPU. While a Paralon rental is being reclaimed the agent stays
     up (it runs the reclaim; a rental container counts before the API
     shows it); its other containers are killed even then, and with
     agent_control none. For the agent a STORED Vast instance is a renter
     too, except beside a live Paralon rental (nothing killed, agent up).
     When no Vast renter is left, the agent is started again -- only if
     this tool stopped it, and only once the machine shows the GPU free (no
     compute process, memory near 0) and no Vast renter on consecutive
     passes for AGENT_START_SETTLE_S (and at least AGENT_START_MIN_PASSES
     of them); a failed start backs off (AGENT_START_RETRY_S, doubling),
     notifying once.
     "A Vast renter is running" = Vast's running count OR a running Vast
     container (C.<id>) on the machine itself: the count is a hint, the
     machine decides. Paralon is made available again only when the machine
     shows no Vast container, the agent running and the node online. While a
     machine recovers after a Vast rental, passes run every fast_poll_s.
     ANY node, spot or on-demand, stays paused while the Vast machine has a
     STORED instance (stopped, can resume: resident > running) -- unlisting
     Vast cannot stop a resume, and a resume beside a spot rental shares the
     GPU for the 2-minute reclaim (v0.5.0; on-demand only before). The node
     stays registered (available:false, never deleted) and is made available
     again once nothing is stored. A node already RENTED when an instance is
     stored cannot be paused out of its rental: warn; a resume is rule 1.
     With docker_events, a non-Paralon container starting on the machine
     pauses its Paralon node at once; the full pass follows.
  Every pass, for a machine with `paralon_agent` set: keep Paralon's Jupyter
  image pinned (Paralon rents a node only while it is present, and Vast's
  daemon deletes unused images within minutes). Never pulls.

Mode rules:
  vast     Paralon unavailable, Vast listed.
  paralon  Vast unlisted (a running Vast renter is never evicted), Paralon
           available once no Vast renter is running.
  dual     2. Paralon rented and no Vast renter -> per `on_paralon_rental`:
              keep Vast listed, or unlist it. "Rented" = the API says so OR a
              Paralon RENTAL container (label paralon.type=rental) runs on the
              machine; with docker_events the unlist happens the moment that
              container starts (v0.5.0), not at the next pass.
              A Paralon TENANT (a Paralon container other than the agent
              and a rental, running while Paralon shows no rental) unlists
              Vast whatever the policy; never under a Vast renter, running
              or stored (Unreleased; the fleet's W-459 VAST_OFF).
           3. When the reason ends, relist ONLY what this tool took off. After
              a Paralon rental, for a machine with `paralon_agent`, Vast is
              relisted only once no Paralon rental container runs and the GPU
              is free (v0.5.0), and no other Paralon container (inference
              worker, download, benchmark) runs nor ran in the last
              TENANT_SETTLE_S: a tenant whatever the API says (Unreleased;
              v0.5.0 let those run beside the relist).

The host's idle job (`idle_job_images`, machines with `paralon_agent`): it
never runs under a Paralon rental (v0.5.0), nor beside a Paralon tenant
(Unreleased: the fleet's STOP_OURS). While one runs (and no Vast renter),
the idle job is stopped -- a Vast default job through Vast (`vastai
stop instance`; a plain `docker stop` would be undone by Vast's daemon), a
plain container with `docker stop` -- and started again once the rental is
over and the GPU free, in the same pass AFTER the Vast relist. Only what this
tool stopped is started (the `idle_job` list in the state file).

"Took off" flags live in the state file. A flag is saved BEFORE the
unlist/pause call, and cleared only AFTER the relist call succeeds, so a crash
or restart at any point leaves a flag that the next pass resolves.

Before unlisting Vast, the machine's current listing terms (GPU price, min
bid, disk, bandwidth, offer end) are saved with the flag, from the same read.
The relist passes them all back, because `vastai list machine` resets any term
it is not given. Config prices are only a fallback when nothing was saved; if
neither has a GPU price and min bid, the relist holds.
"""

import fcntl
import logging
import threading
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from .agent import (AGENT_IMAGE, AgentError, DockerControl, DockerHost, MachineState,
                    PARALON_IMAGE_PREFIX,
                    PARALON_NAME_PREFIX, PIN_PREFIX, RENTAL, VAST_NAME_RE, agent_control,
                    leftovers)
from .config import REQUIRED_PRICES
from .notify import Notifier
from .paralon import ParalonError
from .state import MAX_DECISIONS, MODES
from .vast import VastError
from .workers import judge, worker_utils, is_worker

log = logging.getLogger("vpdual")


class _NotRented:
    rented = False


_NOT_RENTED = _NotRented()


def _needs_the_minute(node):
    """Read once a minute: a node rented, or an ON-DEMAND node waiting online.
    A Paralon rental whose container shows up late is seen only through the
    API, and an on-demand rental cannot be reclaimed if a Vast renter takes
    the GPU meanwhile (v0.4.5). A spot node waiting is read every 2 minutes."""
    if node is None:
        return False
    if node.rented:
        return True
    return bool(node.available) and node.spot is False and not _offline(node)


def _offline(node):
    """The node reads OFFLINE on Paralon (its agent is not connected)."""
    raw = getattr(node, "raw", None) or {}
    return raw.get("online") is False or raw.get("state") == "offline"

ON_DEMAND_WARN_EVERY_S = 3600
FORCED_NODES_EVERY_S = 60     # fresh GET /nodes while a node is rented or an on-demand node waits
# BURSTS at critical moments (v0.4.4): after a write that landed, a Vast renter
# or a Paralon container starting on a machine, and while a machine recovers
# after a Vast rental, GET /nodes is read fresh every BURST_EVERY_S. 30 s keeps
# the burst read, a node write and a reclaim inside 4 calls a minute.
BURST_EVERY_S = 30
BURST_S = 240
# After `vastai stop instance` on the host's idle job, do not re-read `show
# instances` for this long while its container winds down (passes can run
# every 5 s in a burst).
IDLE_STOP_WAIT_S = 60
# The idle job's stop beside a Paralon TENANT (STOP_OURS, the fleet's W-459
# r3) backs off when the job still runs: 30 s, 60 s, 120 s ... capped at 10
# min between attempts, and ONE warning a spell once it still runs after
# IDLE_STOP_WARN_AFTER attempts -- an inference worker's whole life is no
# notification every 10 min. The spell clears once the job reads stopped or
# no tenant remains. (Under a Paralon RENTAL the stop is retried every pass:
# the renter shares the GPU with it.)
IDLE_STOP_BACKOFF_S = 30
IDLE_STOP_BACKOFF_MAX_S = 600
IDLE_STOP_WARN_AFTER = 4
# v0.7.0: a Vast relist still not showing after this many passes is retried
# only every RELIST_BACKOFF_S (Vast refuses some listings with exit 0).
RELIST_FAST_TRIES = 5
RELIST_BACKOFF_S = 600
# A PARALON CONTAINER IS A TENANT WHATEVER THE API SAYS: a running inference
# worker, model download or benchmark (`leftovers()`) holds Vast's relist and
# the idle job's start, and so does the last one for this long after it is
# gone -- Paralon's download and its next inference worker follow each other,
# and a relist in the gap would only put Vast back under the next one.
TENANT_SETTLE_S = 300
TENANT_SEEN_SAVE_S = 60
# A Paralon rental CONTAINER with no rental on the API keeps the agent up
# beside a running Vast renter (the API lags the container) this long at most.
RENTAL_ONLY_HOLD_S = 180
# The agent this tool stopped is started ONCE per Paralon rental to run its
# reclaim when the API reads the node rented beside a running Vast renter; a
# rental still there this long after (the 2-minute notice plus a margin)
# warns once.
RECLAIM_AGENT_WARN_S = 300
# THE AGENT'S START (the fleet's W-460). The agent mounts docker.sock and asks
# for every GPU, so a start beside a renter reaches the renter. It is started
# only once the machine has read free (no Vast renter, the GPU free) on
# consecutive passes for AGENT_START_SETTLE_S, each pass with its own fresh
# Vast read: a renter hand-over (one contract ends, the next lands) is then
# not a start-then-stop. A gap over AGENT_PASS_GAP_S (or 3 x fast_poll_s)
# between free passes starts the count again.
AGENT_START_SETTLE_S = 120
AGENT_START_MIN_PASSES = 3      # and at least this many free passes in the run
AGENT_PASS_GAP_S = 30
# A FAILED start -- `docker start` failing, or the agent read down again
# within AGENT_START_HOLD_S of a start that returned -- is retried after
# AGENT_START_RETRY_S, doubling to AGENT_START_BACKOFF_MAX_S, with ONE
# notification a spell; the spell ends when the agent has run
# AGENT_START_HOLD_S.
AGENT_START_RETRY_S = 600
AGENT_START_BACKOFF_MAX_S = 6 * 3600
AGENT_START_HOLD_S = 600
# A start owed this long with no Vast renter and still not made (the GPU
# never reads free, or the 2-minute run keeps restarting) warns once; and a
# Vast relist held this long by a Paralon tenant warns once (the fleet's
# 10-minute figure for both).
AGENT_START_STUCK_S = 600
TENANT_HOLD_WARN_S = 600
# v0.11.0: a worker relaxed last pass rides out this many passes in a row
# whose GPU reading is unread (one failed `nvidia-smi pmon` never flaps the
# listing); then it is a tenant.
RELAX_GRACE_PASSES = 4
SPOT_POLL_S = 0.5      # the spot pause's wait reads the machine this often
DEFAULT_SLEEP = time.sleep


def _rental_ids(machine):
    """The ids of the Paralon rental containers running on the machine
    ([] when it was not read)."""
    if machine is None:
        return []
    return [c.id for c in machine.containers if c.running and c.paralon_type == RENTAL]


def _hms(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M:%SZ")


def describe_listing(listing):
    parts = [f"gpu ${listing['price_gpu']:g}" if "price_gpu" in listing else "",
             f"min bid ${listing['price_min_bid']:g}"
             if "price_min_bid" in listing else ""]
    extra = sorted(k for k in listing if k not in REQUIRED_PRICES)
    if extra:
        parts.append("+ " + ", ".join(extra))
    return " ".join(p for p in parts if p) or "no prices"


class Controller:
    def __init__(self, cfg, vast, paralon, store, *, dry_run=False,
                 clock=time.time, docker=DockerHost, sleep=None):
        self.cfg = cfg
        self.docker = docker          # target -> DockerHost (a fake in tests)
        self.vast = vast
        self.paralon = paralon
        self.store = store
        self.dry_run = dry_run
        # v0.8.0: an unarmed config (`"armed": false`, what `init` writes)
        # makes every decision but none of the writes -- no Vast list/unlist,
        # no Paralon set_available or reclaim, no agent or idle-job
        # start/stop, no Jupyter pin. Unlike a dry run it locks, re-reads the
        # state each pass and publishes the status snapshot; it saves a mode
        # change but never a took-off flag (nothing was taken off).
        self.armed = getattr(cfg, "armed", True)
        command = getattr(cfg, "notify_command", "")
        self.notifier = Notifier(command, clock=clock) if command else None
        self.clock = clock
        # v0.11.0: the spot pause's wait (a fake in tests)
        self.sleep = sleep if sleep is not None else DEFAULT_SLEEP
        self.state = store.load([m.vast_machine_id for m in cfg.machines])
        self._dirty = False
        self._last_on_demand_warn = {}
        self._told_no_mode = set()
        self.pass_decisions = []      # (machine id, msg) made this pass
        self.last_read = None         # (vast machines, paralon nodes), last read
        # v0.7.0: what the last pass read, for the status snapshot `run`
        # publishes (status.pass_snapshot) -- the web UI then makes no
        # vastai, Paralon or SSH call of its own. Reset at each pass start.
        self.last_read_error = None   # why the last pass could not read
        self.last_machines = {}       # paralon_agent -> MachineState | AgentError
        self.recovering = set()       # machine ids waiting on GPU / agent / node
        self._last_forced_nodes = 0.0
        self.burst_until = 0.0
        self._jupyter_refresh = {}    # machine id -> (last start, running thread)
        self._idle_stop_sent = {}     # machine id -> when `stop instance` was sent
        # machine id -> the idle job's stop beside a tenant {"n", "next", "warned"}
        self._idle_stop_spell = {}
        # machine id -> ids of the containers rule 1 killed in this pass
        self._killed_pass = {}
        # The agent's start (in memory: a restart starts the settle again):
        # machine id -> (free since, last free pass, free passes in the run);
        # machine id -> the start
        # spell {"at": last start that returned, "fails", "next", "told"}.
        self._agent_free = {}
        self._agent_start = {}
        self._agent_owed_since = {}   # machine id -> [since, warned]: a start owed, no renter
        self._tenant_hold_since = {}  # machine id -> [since, warned]: a relist held by a tenant
        # The idle time before this pass (start of this pass - end of the
        # last one), so a slow pass (an ssh hanging on another machine) is
        # never a gap in the agent's settle; None before the first pass.
        self._last_pass_end = None
        self._pass_gap = None
        self._pass_vms = None
        # machine id -> when a Paralon tenant was last seen (survives reload();
        # the state file's tenant_seen_at is written at most once a minute)
        self._tenant_last_seen = {}
        # machine id -> [since, warned]: only a rental CONTAINER (no API
        # rental) keeps the agent up beside a running Vast renter
        self._rental_only_since = {}
        # machine id -> {"at", "warned"}: the agent started once to run the
        # reclaim of the rental the API reads now (cleared once it reads none)
        self._reclaim_agent = {}
        # v0.11.0 (workers.py): machine id -> {worker name: when its own GPU
        # use was last at or over worker_busy_pct}; the judgement of this
        # pass's machine read; the names relaxed last pass and how many
        # passes in a row a relaxed worker's GPU use was unread.
        self._worker_busy = {}
        self._judged = {}
        self._relaxed_prev = {}
        self._relax_unread = {}
        # v0.11.0 serve hold: `run` sets serve_watch (target -> a started
        # serve_watch thread); the live ones by target. None: the passes
        # alone hold (a dry run, the tests).
        self.serve_watch = None
        self._serve_watches = {}
        # machine id -> [since, warned]: the agent runs, the node reads offline
        self._offline_since = {}

    # -- bookkeeping ---------------------------------------------------
    @property
    def writes_off(self):
        return self.dry_run or not self.armed

    @property
    def bursting(self):
        return self.clock() < self.burst_until

    def burst(self, why):
        """Read GET /nodes every BURST_EVERY_S for the next BURST_S."""
        if not self.bursting:
            log.info("burst reads for %ds: %s", BURST_S, why)
        self.burst_until = max(self.burst_until, self.clock() + BURST_S)

    def mstate(self, machine):
        return self.state["machines"][str(machine.vast_machine_id)]

    def targets(self, machine_id=None):
        if machine_id is None:
            return list(self.cfg.machines)
        m = self.cfg.machine(machine_id)
        if m is None:
            raise ValueError(
                f"machine {machine_id} is not in the config (configured: "
                + ", ".join(str(x.vast_machine_id) for x in self.cfg.machines)
                + ")")
        return [m]

    def _decide(self, machine, msg, level=logging.INFO, notify=True):
        would = level == logging.INFO and not msg.startswith(("hold", "ok"))
        prefix = ("DRY-RUN would: " if self.dry_run else
                  "NOT ARMED: would " if not self.armed else "") if would else ""
        log.log(level, "[%s] %s%s", machine.vast_machine_id, prefix, msg)
        if level >= logging.WARNING and notify and self._notifying:
            self.notifier.warning(machine.vast_machine_id, msg)
        self.pass_decisions.append((machine.vast_machine_id, msg))
        now = datetime.fromtimestamp(self.clock(), timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        decisions = self.mstate(machine)["decisions"]
        if decisions and decisions[-1]["msg"] == msg:
            decisions[-1]["t"] = now
            decisions[-1]["count"] = decisions[-1].get("count", 1) + 1
        else:
            decisions.append({"t": now, "msg": msg})
            del decisions[:-MAX_DECISIONS]
        self._dirty = True

    @property
    def _notifying(self):
        """v0.8.0: the hook runs for real passes only: never a dry run, nor
        `status` / the web UI (both read through a dry-run Controller)."""
        return self.notifier is not None and not self.dry_run

    def _save(self, force=False):
        """`force`: an unarmed controller saves a mode change, nothing else."""
        if self.dry_run or (not self.armed and not force):
            return
        self.store.save(self.state)
        self._dirty = False

    def reload(self):
        """Re-read the state file. The service and a `mode` command run as
        separate processes on one file: without this the service kept the
        state it loaded at start and wrote it back over a mode change."""
        if self.dry_run:
            return                  # a dry run is short-lived; keep its view
        self.state = self.store.load([m.vast_machine_id for m in self.cfg.machines])
        self._dirty = False

    @contextmanager
    def locked(self):
        """One pass at a time across processes (`run` and `mode`), so the two
        never act on the same machine at once. A dry run takes no lock."""
        if self.dry_run:
            yield
            return
        path = self.store.path + ".lock"
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def set_mode(self, mode, machine_id=None):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        with self.locked():
            self.reload()
            for m in self.targets(machine_id):
                self.mstate(m)["mode"] = mode
                self._decide(m, f"mode set to {mode}")
            self._save(force=True)

    # -- one pass ------------------------------------------------------
    def read(self, fresh_ok=True):
        """Read both sides once. Returns (vast machines, paralon nodes) or
        raises VastError / ParalonError. `fresh_ok=False` (the web UI's
        status) never forces GET /nodes past the client's cache."""
        self._pass_vms = None
        vms = self.vast.read_machines()
        self._pass_vms = vms          # for rule 1 on the machine if Paralon fails
        fresh = False
        # Once a minute while it matters (a machine recovering, or one of our
        # nodes rented); otherwise every paralon_min_get_interval_s (120 s) --
        # a once-a-minute read all day is ~1440 calls on its own.
        every = None
        if self.recovering or self.bursting:
            every = BURST_EVERY_S                 # a critical moment
        elif any(_needs_the_minute(self.paralon.cached_node(m.paralon_node_id))
                 for m in self.cfg.machines):
            every = FORCED_NODES_EVERY_S
        if (fresh_ok and every
                and self.clock() - self._last_forced_nodes >= every):
            fresh, self._last_forced_nodes = True, self.clock()
        nodes = {n.id: n for n in self.paralon.list_nodes(refresh=fresh)}
        self.last_read = (vms, nodes)   # the web UI's machine discovery reuses it
        return vms, nodes

    def poll(self, machine_id=None):
        with self.locked():
            self.reload()
            return self._poll(machine_id)

    def _poll(self, machine_id):
        targets = self.targets(machine_id)
        self.pass_decisions = []
        active = []
        for m in targets:
            if self.mstate(m)["mode"] in MODES:
                active.append(m)
            elif m.vast_machine_id not in self._told_no_mode:
                self._told_no_mode.add(m.vast_machine_id)   # say it once
                log.error("[%s] no mode set: run `mode vast|paralon|dual` "
                          "first; skipped", m.vast_machine_id)
        self.last_read, self.last_read_error, self.last_machines = None, None, {}
        if not active:
            return False
        start = self.clock()
        self._pass_gap = (None if self._last_pass_end is None
                          else start - self._last_pass_end)
        try:
            return self._read_and_apply(active)
        finally:
            self._last_pass_end = self.clock()

    def _read_and_apply(self, active):
        try:
            data = self.read()
        except (VastError, ParalonError) as exc:
            self.last_read_error = str(exc)
            side = "Vast" if isinstance(exc, VastError) else "Paralon"
            vms = self._pass_vms if side == "Paralon" else None
            for m in active:
                self._agent_free.pop(m.vast_machine_id, None)   # no fresh read: not a free pass
                self._decide(m, f"hold: {side} unreadable ({exc})",
                             logging.WARNING)
                self._rule1_on_the_machine(
                    m, (vms or {}).get(m.vast_machine_id), f"{side} unreadable",
                    api_rented=self._cached_rented(m) if side == "Vast" else None)
            self._save()
            return False
        return self.apply(data, active)

    def apply(self, data, machines):
        vms, nodes = data
        ok = True
        for m in machines:
            ok = self._apply_one(m, vms.get(m.vast_machine_id),
                                 nodes.get(m.paralon_node_id)) and ok
        if self._dirty:
            self._save()
        return ok

    def _apply_one(self, m, vm, node):
        st = self.mstate(m)
        mode = st["mode"]
        # The agent's start settle counts consecutive free passes of this
        # machine: a pass that does not reach the agent's start is not one.
        prev_free = self._agent_free.pop(m.vast_machine_id, None)
        self._killed_pass.pop(m.vast_machine_id, None)
        if mode not in MODES:
            return False
        if vm is None or isinstance(vm, VastError):
            why = vm or "not found in your Vast account"
            self._decide(m, f"hold: Vast machine unreadable ({why})",
                         logging.WARNING)
            # Paralon WAS read this pass: no node means no rental on it
            self._rule1_on_the_machine(m, None, "the Vast machine unreadable",
                                       api_rented=bool(node and node.rented))
            return False
        if node is None:
            machine = self._read_machine(m) if m.paralon_agent else None
            # the API was read and has no such node: no rental on it
            self._reclaim_agent.pop(m.vast_machine_id, None)
            self._rule1_on_the_machine(m, vm, "the Paralon node not in GET /nodes",
                                       api_rented=False, machine=machine,
                                       read_tried=bool(m.paralon_agent))
            if st["took_off"]["vast"] and not vm.listed:
                # The node is gone (deleted, or re-created with a new id): give
                # Vast back rather than leaving the machine unlisted with nobody
                # owing it -- once the machine shows the hand-back is safe (a
                # rental container, a Paralon tenant or a busy GPU holds it).
                block = tenant = None
                if m.paralon_agent:
                    if machine is not None:
                        tenant = self._tenant_block(m, machine)
                    block = self._handback_block(
                        m, machine, machine.paralon_rentals() if machine else [],
                        tenant)
                self._warn_tenant_hold(m, bool(tenant) and block == tenant, tenant)
                if block:
                    self._decide(m, f"Paralon node {m.paralon_node_id} is not in "
                                 "GET /nodes (deleted or re-created? fix the "
                                 "config); the Vast machine this tool unlisted "
                                 "waits for the machine", logging.WARNING)
                else:
                    self._decide(m, f"Paralon node {m.paralon_node_id} is not in "
                                 "GET /nodes; relisting the Vast machine this tool "
                                 "unlisted", logging.WARNING)
                return self._side(m, "vast", want_off=False, is_up=vm.listed,
                                  force_up=False, vm=vm, block=block)
            self._warn_tenant_hold(m, False, None)
            self._decide(m, f"hold: Paralon node {m.paralon_node_id} not "
                         "found in GET /nodes (deleted or re-created? fix the "
                         "config)", logging.WARNING)
            return False

        log.debug("[%s] vast listed=%s running=%s resident=%s | paralon "
                  "state=%s available=%s spot=%s", m.vast_machine_id,
                  vm.listed, vm.running, vm.resident, node.state,
                  node.available, node.spot)
        if self._notifying:
            label = m.name or str(m.vast_machine_id)
            self.notifier.seen(m.vast_machine_id, "vast", vm.listed, label)
            self.notifier.seen(m.vast_machine_id, "paralon", node.available, label)

        if mode == "dual" and not node.spot:
            self._warn_on_demand(m)

        idle = self.cfg.idle_job_images
        machine = self._read_machine(m) if m.paralon_agent else None
        on_machine = machine.vast_running(idle) if machine else []
        # Vast's count is a hint: a renter's container may still be pulling
        # its image (count 1, no container) or already running before Vast's
        # count moves (container, count 0). Either one means a renter.
        vast_renter = vm.running > 0 or bool(on_machine)
        # Paralon is rented when the API says so OR a Paralon RENTAL container
        # already runs on the machine: the API can lag it by a minute (v0.5.0).
        rentals = machine.paralon_rentals() if machine else []
        paralon_rented = node.rented or bool(rentals)
        if rentals and not node.rented:
            self._decide(m, f"Paralon rental container(s) running ({', '.join(rentals)}) "
                         "though the API shows no rental yet (starting, or tearing "
                         "down): counted as rented until it is gone")
        # An OFFLINE node cannot be rented, whatever `available` says (its agent
        # is stopped while Vast rents): no pause write for it. One machine looped
        # on that write all night once the API refused it (v0.4.3).
        paralon_up = node.available and not _offline(node)
        # A STORED Vast instance (stopped, can resume at any moment) keeps
        # Paralon paused, spot or on-demand (v0.5.0; on-demand only before).
        # Unlisting Vast cannot stop a resume, and a resume beside a SPOT
        # rental shares the GPU for the 2-minute reclaim notice.
        stored = max(0, vm.resident - vm.running)
        if stored and node.rented and not vast_renter:
            self._decide(
                m, f"Vast has {stored} stored instance(s) that can resume while "
                "Paralon is RENTED: the rental cannot be paused (no new one "
                "follows it); if an instance resumes, "
                + ("rule 1 reclaims the spot rental (2 minutes' notice)" if node.spot
                   else "this ON-DEMAND rental cannot be reclaimed and both share the GPU"),
                logging.WARNING)
        elif stored and paralon_up and not vast_renter and mode != "vast":
            self._decide(m, f"Vast has {stored} stored instance(s) that can resume: "
                         "pause Paralon (the node stays registered; it is made "
                         "available again once none is stored)")
        policy = self.cfg.on_paralon_rental

        paralon_off = vast_renter or mode == "vast" or stored > 0
        # A PARALON TENANT UNLISTS VAST (the fleet's W-459 VAST_OFF): a
        # Paralon container other than the agent and a rental runs on the
        # machine while Paralon shows no rental -- whatever on_paralon_rental
        # says (unlike a rental, it cannot be reclaimed through the API).
        # Never under a Vast renter, running or stored; never on an unread
        # machine. Its settle only holds the relist (rule 3).
        judged = self._judgement(m, machine)
        tenants = judged.unlists if judged is not None else []
        tenant_off = (mode == "dual" and bool(tenants) and not paralon_rented
                      and not vast_renter and not stored)
        vast_off = mode == "paralon" or tenant_off or (
            mode == "dual" and paralon_rented and not vast_renter
            and policy == "unlist_vast")
        if tenant_off and vm.listed:
            self._decide(m, f"a Paralon container runs on the machine ({', '.join(tenants)}) "
                         "and Paralon shows no rental: a tenant whatever the API says -- "
                         "unlist Vast" + self._judged_why(judged, tenants))
        # After a Paralon rental, Vast is relisted only once its container is
        # gone and the GPU is free (v0.5.0); the host's idle job restarts on
        # the same condition, after the relist.
        tenant_block = self._tenant_block(m, machine)
        handback_block = self._handback_block(m, machine, rentals, tenant_block)
        vast_block = (handback_block if self.mstate(m)["took_off"]["vast"]
                      and not node.rented else None)
        if tenant_off and not vm.listed and st["took_off"]["vast"]:
            # off for the tenant: the same reason the relist will hold on
            self._decide(m, f"hold: not relisting Vast yet -- {tenant_block}")

        # Pause Paralon BEFORE reclaiming, so a reclaimed node is not open to
        # a new rental in the gap between the two calls.
        ok = self._side(m, "paralon", want_off=paralon_off,
                        is_up=paralon_up, force_up=(mode == "paralon"),
                        node=node, block=self._paralon_block(m, machine))
        # On a SPOT node Paralon's real pause, POST /nodes/{id}/reclaim (its
        # dashboard's Pause button; v0.11.1: PATCH available:false only stops
        # new rentals), makes its agent stop its own workers; a Vast renter
        # waits that long for it before they are killed. No C.<id> container
        # yet = a VM rental (or an image still pulling): the shorter wait.
        spot_wait = 0
        if vast_renter and paralon_off and ok and node.spot:
            spot_wait = (self.cfg.spot_pause_wait_docker_s if on_machine
                         else self.cfg.spot_pause_wait_vm_s)
        # Rule 1 (every mode): a Vast renter wins the GPU.
        if vast_renter and node.rented:
            self._reclaim(m, node)
        elif not node.rented and st["reclaim_sent_at"] is not None:
            st["reclaim_sent_at"] = None
            self._dirty = True
        if not node.rented:
            self._reclaim_agent.pop(m.vast_machine_id, None)
        ok = self._side(m, "vast", want_off=vast_off, is_up=vm.listed,
                        force_up=(mode == "vast"), vm=vm, block=vast_block) and ok
        # For the agent a STORED instance is a renter too: it can resume onto
        # the GPU at any moment (the fleet's W-460).
        agent_renter = ("Vast renter running" if vast_renter else
                        f"Vast has {stored} stored instance(s) that can resume"
                        if stored else None)
        if m.paralon_agent:
            ok = self._agent(m, agent_renter, node, machine, prev_free,
                             rented=self._agent_rented(m, rentals, node.rented,
                                                       vast_renter,
                                                       _rental_ids(machine)),
                             stored_only=not vast_renter, spot_wait=spot_wait) and ok
            # AFTER the Vast relist above: a restarted idle job can never hold
            # the relist back (and gpu_free counts the idle job as free anyway).
            ok = self._idle_job(m, machine, paralon_rented, vast_renter,
                                handback_block, stored) and ok
            if (mode == "dual" and node.spot and paralon_up and not paralon_rented
                    and not vast_renter and not stored):
                ok = self._grown_reset(m, node, machine, judged) and ok
            self._pin_jupyter(m)
            self._refresh_jupyter(m, machine)
            self._watch_offline(m, node, machine)
        # A tenant hold can last hours (an inference worker) and its settle
        # names its end: no fast passes for it, only for the GPU-free wait.
        vast_held = bool(vast_block) and not vast_off and not vm.listed
        # Only while a relist is owed and Paralon is not taking work either:
        # a tenant on an AVAILABLE node is Paralon's work, however long.
        self._warn_tenant_hold(m, (tenant_off or (vast_held and vast_block == tenant_block))
                               and st["took_off"]["vast"] and not paralon_up,
                               tenant_block)
        self._track_recovery(m, bool(agent_renter), node,
                             vast_held and vast_block != tenant_block)
        return ok

    def _rule1_on_the_machine(self, m, vm, why, *, api_rented, machine=None,
                              read_tried=False):
        """Rule 1's machine half on a pass that cannot run the full rules (Vast
        or Paralon unreadable, the node not in GET /nodes): a running Vast
        renter -- a C.<id> container on the machine, or Vast's running count
        when Vast was read -- still gets the agent stopped and its containers
        killed. No API call: the pause and the reclaim wait for the API.
        `api_rented`: None when Paralon's API was not read (an outage), False
        when it was read and shows no rental. `read_tried`: the caller already
        tried the machine read (`machine` None = it failed): not read again."""
        if not m.paralon_agent or self.mstate(m)["mode"] not in MODES:
            return
        if machine is None and not read_tried:
            machine = self._read_machine(m)
        if machine is None:
            return
        on = machine.vast_running(self.cfg.idle_job_images)
        if not on and not (vm is not None and vm.running > 0):
            return
        rentals = machine.paralon_rentals()
        self._agent_under_renter(
            m, f"Vast renter running ({why}: rule 1 on the machine alone)",
            self._agent_rented(m, rentals, api_rented, True, _rental_ids(machine)),
            machine.containers, self._control(m), api_rented=api_rented is True)

    def _cached_rented(self, m):
        """The node's `rented` from the Paralon client's last GOOD GET /nodes
        when that reading is within the slow read cadence
        (paralon_min_get_interval_s + poll_interval_s); else None. No call."""
        age = getattr(self.paralon, "nodes_age", lambda: None)()
        slow = self.cfg.paralon_min_get_interval_s + self.cfg.poll_interval_s
        if age is None or age > slow:
            return None
        node = self.paralon.cached_node(m.paralon_node_id)
        return bool(node is not None and node.rented)

    def _agent_rented(self, m, rentals, api_rented, running_renter, ids=()):
        """Is Paralon rented, for the agent's stop? The API, or a rental
        container on the machine -- but a container alone keeps the agent up
        beside a RUNNING Vast renter for RENTAL_ONLY_HOLD_S at most, counted
        only over consecutive passes whose API read shows no rental: then it
        is an orphan (one warning) and the agent is stopped. `api_rented`
        None (Paralon's API unread): the container counts as rented and the
        count neither starts nor advances. `ids`: the rental containers' ids
        -- the count and an orphan verdict belong to those containers; a
        different one starts afresh."""
        mid = m.vast_machine_id
        if api_rented or not rentals or not running_renter:
            self._rental_only_since.pop(mid, None)
            return bool(api_rented or rentals)
        now = self.clock()
        # {"counted": s, "last": the last counted pass or None, "warned"}
        key = sorted(ids)
        hold = self._rental_only_since.get(mid)
        if hold is None or hold["ids"] != key:
            hold = self._rental_only_since[mid] = {
                "counted": 0.0, "last": None, "warned": False, "ids": key}
        if api_rented is None:
            hold["last"] = None       # an outage pass: not counted, and a gap
            return hold["counted"] < RENTAL_ONLY_HOLD_S
        if hold["last"] is not None and now >= hold["last"]:
            hold["counted"] += now - hold["last"]
        hold["last"] = now
        if hold["counted"] < RENTAL_ONLY_HOLD_S:
            return True
        if not hold["warned"]:
            hold["warned"] = True
            self._decide(m, f"Paralon rental container(s) {', '.join(rentals)} kept the "
                         f"Paralon agent up beside a Vast renter for "
                         f"{RENTAL_ONLY_HOLD_S // 60} min+ with Paralon's API read and "
                         "showing no rental (an orphaned rental container?): the "
                         "agent is stopped",
                         logging.WARNING)
        return False

    def _warn_tenant_hold(self, m, holding, why):
        """One warning when a Paralon tenant has held Vast's relist for
        TENANT_HOLD_WARN_S (once a hold; a new hold warns again)."""
        mid = m.vast_machine_id
        if not holding:
            self._tenant_hold_since.pop(mid, None)
            return
        hold = self._tenant_hold_since.setdefault(mid, [self.clock(), False])
        if not hold[1] and self.clock() - hold[0] >= TENANT_HOLD_WARN_S:
            hold[1] = True
            self._decide(m, f"Vast relist held for {TENANT_HOLD_WARN_S // 60} min+ by "
                         f"Paralon's containers: {why}", logging.WARNING)

    # -- the machine ---------------------------------------------------
    def _read_machine(self, m):
        try:
            ms = self.docker(m.paralon_agent).machine_state()
            self.last_machines[m.paralon_agent] = ms
            return ms
        except AgentError as exc:
            self.last_machines[m.paralon_agent] = exc
            self._decide(m, f"cannot read the machine ({exc}); nothing is made "
                         "available until it reads", logging.WARNING)
            return None

    def _judgement(self, m, machine):
        """workers.judge on this pass's machine read (cached for the pass:
        the busy times and the unread count move once a pass). None for an
        unread machine."""
        if machine is None:
            return None
        mid = m.vast_machine_id
        got = self._judged.get(mid)
        if got is not None and got[0] is machine:
            return got[1]
        now = self.clock()
        extra = leftovers(machine.containers)
        busy = self._worker_busy.setdefault(mid, {})
        workers = [c for c in extra if is_worker(c)]
        for name in [n for n in busy if n not in {c.name for c in workers}]:
            busy.pop(name)            # gone: a new worker of that name starts afresh
        for name, u in worker_utils(machine.workers, workers).items():
            if u is not None and u >= self.cfg.worker_busy_pct:
                busy[name] = now
        prev = self._relaxed_prev.get(mid, set())
        unread_ok = bool(prev) and self._relax_unread.get(mid, 0) < RELAX_GRACE_PASSES
        j = judge(extra, machine.workers, self.cfg, now=now, last_busy=busy,
                  idle_running=machine.idle_job_running(self.cfg.idle_job_images),
                  unread_ok=unread_ok)
        rode = [n for n in j.relaxed if j.states[n]["util"] is None and n in prev]
        self._relax_unread[mid] = self._relax_unread.get(mid, 0) + 1 if rode else 0
        self._relaxed_prev[mid] = set(j.relaxed)
        self._judged[mid] = (machine, j)
        return j

    @staticmethod
    def _judged_why(judged, names):
        """" (name: why; ...)" for the names the judgement has a reason for."""
        if judged is None:
            return ""
        why = [f"{n}: {judged.states[n]['why']}" for n in names
               if n in judged.states and judged.states[n]["why"]]
        return f" ({'; '.join(why)})" if why else ""

    def _paralon_block(self, m, machine):
        """Why Paralon must not be made available yet (None: it may). Only for
        a machine this tool can read; others keep the API-only rules."""
        if not m.paralon_agent:
            return None
        if machine is None:
            return "the machine is unreadable"
        on = machine.vast_running(self.cfg.idle_job_images)
        if on:
            return f"Vast container(s) running on the machine: {', '.join(on)}"
        control = self._control(m)
        if not control.managed:
            return None               # agent_control none: never waited for
        try:
            agent = control.agent(machine.containers)
        except AgentError as exc:
            return f"the Paralon agent's state is unreadable ({exc})"
        if agent is None or not agent.running:
            return "the Paralon agent is not running yet"
        return None

    def _tenant_block(self, m, machine):
        """Why a Paralon container other than the agent and a rental holds
        the hand-back (Vast's relist, the host's idle job), or None: one runs
        on the machine now, or the last one left under TENANT_SETTLE_S ago.
        Whatever Paralon's API says: an inference worker can run on a node
        the API reads available. The time it was last seen is kept in the
        state file, so a restart does not cut the settle short."""
        if not m.paralon_agent or machine is None:
            return None
        st, now = self.mstate(m), self.clock()
        judged = self._judgement(m, machine)
        mid = m.vast_machine_id
        if judged.serving and not judged.tenants:
            # v0.11.0: a serving worker holds while it serves; its release
            # window (worker_release_s) is its settle -- nothing is stamped
            return ("a Paralon inference worker is serving ("
                    + ", ".join(judged.serving) + ")")
        if judged.tenants:
            # Saved (reload() reads the file each pass) at most once per
            # TENANT_SEEN_SAVE_S while one runs; the exact last sighting is
            # kept in memory and saved on the first pass with none, so the
            # settle runs its full TENANT_SETTLE_S (after a restart in
            # between, from up to TENANT_SEEN_SAVE_S early).
            self._tenant_last_seen[mid] = now
            seen = st["tenant_seen_at"]
            if seen is None or not 0 <= now - seen < TENANT_SEEN_SAVE_S:
                st["tenant_seen_at"] = now
                self._dirty = True
            return ("a Paralon container runs on the machine ("
                    + ", ".join(judged.unlists)
                    + "): a tenant whatever Paralon's API says")
        last = self._tenant_last_seen.pop(mid, None)
        seen = st["tenant_seen_at"]
        if last is not None and (seen is None or last > seen):
            st["tenant_seen_at"] = seen = last
            self._dirty = True
        if seen is None:
            return None
        if seen > now:                # the clock stepped back: settle from now
            st["tenant_seen_at"] = seen = now
            self._dirty = True
        if now - seen >= TENANT_SETTLE_S:
            st["tenant_seen_at"] = None
            self._dirty = True
            return None
        until = datetime.fromtimestamp(seen + TENANT_SETTLE_S, timezone.utc)
        return ("the last Paralon container left the machine under "
                f"{TENANT_SETTLE_S // 60} min ago; settling until "
                f"{until.strftime('%H:%M:%SZ')}")

    def _handback_block(self, m, machine, rentals, tenant_block=None):
        """Why the GPU is not yet free to hand back after a Paralon rental (to
        Vast's relist and the host's idle job), or None. Only for a machine
        this tool can read; others keep the API-only rule. `tenant_block`:
        _tenant_block's answer for the machine this pass."""
        if not m.paralon_agent:
            return None
        if machine is None:
            return "the machine is unreadable"
        if rentals:
            return ("the Paralon rental's container is still running on the "
                    f"machine ({', '.join(rentals)})")
        if tenant_block:
            # Reverses v0.5.0, which let Vast relist beside the agent's own
            # inference worker / download / benchmark. A Vast renter arriving
            # still kills them at once (rule 1, _agent).
            return tenant_block
        judged = self._judgement(m, machine)
        if judged.relaxed and not judged.holds_idle_job:
            return None               # an idle worker, within the free-memory margin
        if machine.gpu_free(self.cfg.gpu_free_mib, self.cfg.idle_job_images) is not True:
            return ("the Paralon rental has ended but the GPU is not free yet "
                    f"({machine.gpu_text()})")
        return None

    def _track_recovery(self, m, vast_renter, node, vast_held=False):
        """A machine is recovering from a Vast rental while this tool owes it
        the agent's start or Paralon's relist, or from a Paralon rental while
        a Vast relist waits for the GPU: passes then run every fast_poll_s so
        the machine comes back within seconds, not a minute."""
        flags = self.mstate(m)["took_off"]
        owed = flags["agent"] or (flags["paralon"] and not node.available)
        if self._agent_backing_off(m):
            owed = False              # a failed start waits minutes: no 5 s passes
        if m.paralon_agent and (vast_held or (not vast_renter and owed)):
            self.recovering.add(m.vast_machine_id)
        else:
            self.recovering.discard(m.vast_machine_id)

    def container_started(self, target, name, image, paralon_type=""):
        """docker events on `target`: a container started. A non-Paralon one
        (not ours, not the host's idle job) pauses every available Paralon
        node on that machine NOW; the caller wakes the full pass, which
        stops the agent and checks Vast. A Paralon RENTAL container (label
        paralon.type=rental) unlists Vast NOW (dual + unlist_vast) and stops
        the host's idle job NOW (v0.5.0). Returns True if it acted."""
        img, nm = (image or "").lower(), (name or "").lstrip("/")
        ptype = (paralon_type or "").strip()
        if nm.startswith(PIN_PREFIX) or any(img.startswith(i.lower())
                                            for i in self.cfg.idle_job_images):
            return False
        if (ptype or img.startswith(PARALON_IMAGE_PREFIX)
                or nm.lower().startswith(PARALON_NAME_PREFIX)):
            if AGENT_IMAGE in img:
                return False          # the agent restarting is nobody's work
            # a Paralon rental/worker starting: confirm it on the API soon
            self.burst(f"Paralon container {nm} started on {target or 'this machine'}")
            if ptype == RENTAL:
                return self._paralon_rental_started(target, nm)
            return False              # a benchmark / inference worker / download
        self.burst(f"container {nm} started on {target or 'this machine'}")
        acted = False
        with self.locked():
            self.reload()
            for m in self.cfg.machines:
                if m.paralon_agent != target or self.mstate(m)["mode"] not in MODES:
                    continue
                node = self.paralon.cached_node(m.paralon_node_id)
                if node is None or not node.available or node.rented:
                    continue          # unknown, already paused, or rented: the pass decides
                self._decide(m, f"container {nm} started on the machine: pause Paralon now")
                self.mstate(m)["took_off"]["paralon"] = True
                self._save()          # the owed relist is on disk first
                acted = True
                if not self.writes_off:
                    try:
                        self.paralon.set_available(m.paralon_node_id, False)
                    except ParalonError as exc:
                        self._decide(m, f"paralon write failed, the pass retries: {exc}",
                                     logging.WARNING)
            if self._dirty:
                self._save()
        return acted

    def _paralon_rental_started(self, target, nm):
        """A Paralon rental's container started on `target`: before any pass
        sees node.rented (up to a minute later), unlist Vast in dual +
        unlist_vast -- through the pass's own _side, so the flag and listing
        terms are on disk first -- and stop the host's idle job. Nothing when
        a Vast renter already runs (rule 1). The next pass confirms on the
        API; a false alarm relists through the normal relist path."""
        acted = False
        with self.locked():
            self.reload()
            for m in self.cfg.machines:
                mode = self.mstate(m)["mode"]
                if m.paralon_agent != target or mode not in MODES:
                    continue
                unlist = mode == "dual" and self.cfg.on_paralon_rental == "unlist_vast"
                vm = None
                if unlist:
                    try:
                        vm = self.vast.read_machines().get(m.vast_machine_id)
                    except VastError as exc:
                        vm = exc
                    if vm is None or isinstance(vm, VastError):
                        self._decide(m, f"Paralon rental container {nm} started, but "
                                     f"Vast is unreadable ({vm or 'machine not found'}); "
                                     "the pass decides", logging.WARNING)
                        vm, unlist = None, False
                machine = self._read_machine(m)
                vast_renter = ((vm is not None and vm.running > 0)
                               or bool(machine and machine.vast_running(self.cfg.idle_job_images)))
                if vast_renter:
                    self._decide(m, f"Paralon rental container {nm} started while a "
                                 "Vast renter runs: rule 1 decides on the pass")
                    continue
                if unlist and vm.listed:
                    self._decide(m, f"Paralon rental container {nm} started on the "
                                 "machine: unlist Vast now")
                    self._side(m, "vast", want_off=True, is_up=True, force_up=False, vm=vm)
                    acted = True
                if machine is not None and self.cfg.idle_job_images \
                        and machine.idle_jobs(self.cfg.idle_job_images):
                    self._stop_idle_job(m, machine)
                    acted = True
            if self._dirty:
                self._save()
        return acted

    def _pin_jupyter(self, m):
        """Keep Paralon's Jupyter image from Vast's image cleanup. A failure
        is logged and retried next pass; it never holds anything else."""
        if self.writes_off:
            return
        try:
            lines = self.docker(m.paralon_agent).pin_jupyter()
        except AgentError as exc:
            self._decide(m, f"Jupyter pin failed, will retry: {exc}",
                         logging.WARNING)
            return
        changed = [ln for ln in lines if ln.startswith(("pinned", "removed"))]
        if changed:
            self._decide(m, "Paralon's Jupyter image: " + "; ".join(changed))

    def _refresh_jupyter(self, m, machine):
        """While the agent is stopped, pull Paralon's Jupyter image once every
        jupyter_refresh_s on a background thread (a changed image is ~9 GB;
        the pass never waits for it). The next pass's pin keeps it."""
        if self.writes_off or machine is None:
            return
        control = self._control(m)
        try:
            agent = control.agent(machine.containers) if control.managed else None
        except AgentError:
            return
        if not control.managed or (agent is not None and agent.running):
            return                    # the agent pulls its own image
        last, thread = self._jupyter_refresh.get(m.vast_machine_id, (None, None))
        if thread is not None and thread.is_alive():
            return
        now = self.clock()
        if last is None:
            # first sight of a stopped agent: wait a few minutes so a Vast
            # hand-over settles before any pull
            self._jupyter_refresh[m.vast_machine_id] = (
                now - self.cfg.jupyter_refresh_s + 300, None)
            return
        if now - last < self.cfg.jupyter_refresh_s:
            return
        host = self.docker(m.paralon_agent)

        def pull():
            try:
                image_id = host.refresh_jupyter()
                log.info("machine %s: Paralon's Jupyter image checked (%s)",
                         m.vast_machine_id, image_id[:19])
            except AgentError as exc:
                log.warning("machine %s: Jupyter refresh failed, retried later: %s",
                            m.vast_machine_id, exc)

        t = threading.Thread(target=pull, name=f"jupyter-{m.vast_machine_id}", daemon=True)
        self._jupyter_refresh[m.vast_machine_id] = (now, t)
        t.start()

    def _agent(self, m, renter, node, machine=None, prev_free=None, *,
               rented=None, stored_only=False, spot_wait=0):
        """Rule 1, agent half: the Paralon agent is off while Vast rents.
        `renter`: why a Vast renter has (or may resume onto) the GPU, else
        None. `prev_free`: the start settle's (since, last free pass) carried
        from this machine's previous pass, None if that was not a free pass.
        `rented`: Paralon is rented (the API, or a rental container on the
        machine; node.rented when not given). `stored_only`: the renter is
        only a stored instance, nobody's process is on the GPU yet."""
        mid = m.vast_machine_id
        flags = self.mstate(m)["took_off"]
        control = self._control(m)
        spell = self._agent_start.get(mid)
        if renter:
            self._agent_owed_since.pop(mid, None)
            if spell:
                spell["at"] = None    # down from here on is our stop, not a failed start
        watching = spell is not None and spell["at"] is not None
        if not renter and (not control.managed
                           or not (flags["agent"] or watching)):
            self._agent_owed_since.pop(mid, None)
            return True               # nothing to stop, no start owed or watched
        if machine is not None:
            containers = machine.containers
        else:
            try:
                containers = self.docker(m.paralon_agent).containers()
            except AgentError as exc:
                self._decide(m, f"hold: cannot read Docker for the Paralon agent "
                             f"({exc})", logging.WARNING)
                return False
        if renter:
            return self._agent_under_renter(
                m, renter, node.rented if rented is None else rented,
                containers, control, stored_only,
                api_rented=bool(node.rented) and not stored_only, spot_wait=spot_wait)
        try:
            agent = control.agent(containers)
        except AgentError as exc:
            self._decide(m, f"hold: cannot read the Paralon agent's state "
                         f"({exc})", logging.WARNING)
            return False
        if agent is None:
            self._no_agent(m)
            return True
        now = self.clock()
        if agent.running:
            if flags["agent"]:
                flags["agent"] = False                # confirmed back
                self._dirty = True
                self._decide(m, "Paralon agent is running again; flag cleared")
            self._agent_owed_since.pop(mid, None)
            if spell is not None and (spell["at"] is None
                                      or now - spell["at"] > AGENT_START_HOLD_S):
                self._agent_start.pop(mid, None)      # ran its 10 min: the spell is over
            return True
        if spell is not None and spell["at"] is not None:
            if now - spell["at"] <= AGENT_START_HOLD_S:
                # our start died, even after a read showed it running: a
                # failed start, and the start is owed again
                if not flags["agent"]:
                    flags["agent"] = True
                    self._dirty = True
                self._agent_start_failed(m, spell, now, "it is down again "
                                         f"{int(now - spell['at'])} s after its start")
            else:
                spell["at"] = None
        if not flags["agent"]:
            self._agent_owed_since.pop(mid, None)
            return True               # someone else stopped it: leave it
        spell = self._agent_start.setdefault(mid, {"at": None, "fails": 0,
                                                   "next": None, "told": False})
        if spell["next"] is not None and now < spell["next"]:
            self._agent_owed_since.pop(mid, None)   # the failure already notified
            self._decide(m, f"hold: the Paralon agent's start failed {spell['fails']} "
                         f"time(s); next try at {_hms(spell['next'])}")
            return True               # the settle runs afresh after the back-off
        owed = self._agent_owed_since.setdefault(mid, [now, False])
        free = machine.gpu_free(self.cfg.gpu_free_mib, self.cfg.idle_job_images) \
            if machine is not None else None
        if free is not True:
            self._decide(m, "Vast renter gone; waiting for the GPU to be free "
                         "before starting the Paralon agent "
                         f"({machine.gpu_text() if machine else 'machine unread'})")
            self._warn_start_stuck(m, owed, now, "the GPU has not read free"
                                   + (f" ({machine.gpu_text()})" if machine else ""))
            return True
        since, _last, n = prev_free or (None, None, 0)
        gap = max(AGENT_PASS_GAP_S, 3 * self.cfg.fast_poll_s)
        if since is None or self._pass_gap is None or not 0 <= self._pass_gap <= gap:
            since, n = now, 0         # the first free pass, or after an idle gap
        n += 1
        self._agent_free[mid] = (since, now, n)
        if now - since < AGENT_START_SETTLE_S or n < AGENT_START_MIN_PASSES:
            self._decide(m, "hold: no Vast renter and the GPU is free; starting the "
                         "Paralon agent once both stay so on every pass until "
                         + _hms(since + AGENT_START_SETTLE_S)
                         + f" (at least {AGENT_START_MIN_PASSES} passes)")
            self._warn_start_stuck(m, owed, now, "the 2-minute free run keeps "
                                   "restarting (a renter, a busy GPU, an unread "
                                   "read or a long gap between passes)")
            return True
        self._agent_owed_since.pop(mid, None)
        self._decide(m, "no Vast renter and the GPU free for "
                     f"{AGENT_START_SETTLE_S} s: start the Paralon agent")
        if self.writes_off:
            return True
        try:
            control.start(agent)
        except AgentError as exc:
            self._agent_start_failed(m, spell, now, str(exc))
            return False
        spell["at"] = now
        return True

    def _agent_under_renter(self, m, renter, rented, containers, control,
                            stored_only=False, api_rented=False, spot_wait=0):
        """Stop the agent (unless a Paralon rental runs: it runs the reclaim),
        then KILL the containers it started, whatever the API says of the
        node and whatever agent_control is: they take the renter's GPU. A
        stored-only instance beside a live Paralon rental kills nothing: no
        renter's process is on the GPU yet, and the rental's own sidecars
        are among those containers (a resume is rule 1 for a running one).
        `api_rented`: Paralon's API itself reads the node rented beside a
        running Vast renter: while the rental's container runs on the
        machine, an agent THIS tool stopped is started once for that rental,
        to run the reclaim (_reclaim_start)."""
        flags = self.mstate(m)["took_off"]
        extra = [] if stored_only and rented else leftovers(containers)
        names = ", ".join(c.name for c in extra)
        steps, ok = [], True
        if control.managed:
            try:
                agent = control.agent(containers)
            except AgentError as exc:
                self._decide(m, f"hold: cannot read the Paralon agent's state "
                             f"({exc})", logging.WARNING)
                agent, ok = None, False
            else:
                if agent is None:
                    self._no_agent(m)
            if agent is not None and agent.running:
                if rented:
                    self._decide(m, "Paralon agent stays up until the Paralon "
                                 "rental ends (it runs the reclaim)")
                else:
                    self._decide(m, f"{renter}: stop the Paralon agent"
                                 + (f", then {names}" if extra else ""))
                    if not flags["agent"]:
                        flags["agent"] = True
                        self._save()  # the owed start is on disk first
                    steps.append(("stop", agent))
        if (spot_wait and steps and extra and not rented and not stored_only
                and not self.writes_off):
            # No Paralon rental runs here (`not rented`), and a Vast renter
            # has arrived: the reclaim ends no rental, it stops the worker.
            if self._reclaim_pause(m, renter):
                extra = self._spot_pause_wait(m, extra, spot_wait)
            else:
                self._decide(m, f"{renter}: Paralon's pause (reclaim) was not sent: "
                             "stop its containers now", logging.WARNING)
            names = ", ".join(c.name for c in extra)
        start = None
        # Only while the rental's container runs on the machine: with none,
        # the API's "rented" is an error (the node reads offline because the
        # agent is stopped) and a start would only put the agent beside the
        # renter -- or flap with the API.
        if (control.managed and api_rented and agent is not None
                and not agent.running
                and any(c.running and c.paralon_type == RENTAL for c in containers)):
            start = self._reclaim_start(m, agent, flags)
        if extra and not steps:
            self._decide(m, f"{renter}: stop Paralon's containers ({names})")
        if extra:
            steps.append(("kill", [c.id for c in extra]))
        # Agent first (2 s grace), so it is gone before the containers it
        # watches die; then the leftovers are KILLED at once -- the
        # inference worker ignores SIGTERM and holds ~20 GB of the
        # renter's GPU memory for as long as a stop would wait.
        done = []
        for verb, arg in steps:
            done.append(self._docker_write(m, verb, arg, control=control
                                           if verb != "kill" else None))
            if verb == "kill" and done[-1]:
                # gone for the rest of this pass: no tenant for the idle job
                self._killed_pass.setdefault(m.vast_machine_id, set()).update(arg)
        ok = all(done) and ok
        if start is not None:
            ok = start() and ok
        if api_rented:
            self._warn_reclaim_slow(m)
        return ok

    def _reclaim_pause(self, m, why):
        """Paralon's real pause, the one its dashboard's Pause button sends
        (Paralon, 2026-12-10): POST /nodes/{id}/reclaim stops new rentals
        AND the node's worker; PATCH available:false only stops new rentals.
        The resume stays PATCH available:true. On a node with an active spot
        rental the reclaim also ENDS it (the renter gets ~2 min notice): the
        callers send it only with no Paralon rental running. True once sent."""
        try:
            self.paralon.reclaim(m.paralon_node_id)
        except ParalonError as exc:
            self._decide(m, f"{why}: Paralon pause (reclaim) failed: {exc}",
                         logging.WARNING)
            return False
        return True

    def _spot_pause_wait(self, m, extra, wait_s):
        """The SPOT node was just paused through reclaim (_reclaim_pause) and
        its agent still runs: Paralon's agent stops its own workers on that
        pause (~2 s). Wait up to `wait_s` for `extra` to exit, reading the machine
        every SPOT_POLL_S, so the card is freed without a kill (Paralon's
        quarantine rules count killed containers). Returns the containers
        still to kill: none when the pause freed the card, else the rest.
        A worker started while the node was on-demand ignores the pause."""
        left, waited = self._wait_gone(m, extra, wait_s)
        if left is None:
            self._decide(m, "cannot read the machine while waiting for Paralon's "
                         "pause: stop its containers now", logging.WARNING)
            return extra
        if not left:
            self._decide(m, "Vast renter: Paralon's pause stopped its containers ("
                         + ", ".join(c.name for c in extra)
                         + f") in {waited:.1f} s -- the card was freed by the pause, "
                         "nothing killed")
            return []
        self._decide(m, "Vast renter: Paralon's pause did not stop "
                     + ", ".join(c.name for c in left)
                     + f" within {wait_s} s (on-demand, or a worker started while the "
                     "node was on-demand): the card is freed by a kill", logging.WARNING)
        return left

    def _wait_gone(self, m, cs, wait_s):
        """Read the machine every SPOT_POLL_S, up to `wait_s`, until none of
        `cs` runs. (still running, seconds waited); (None, s) on a failed
        read. Bounded by reads too: a clock that does not move never waits
        forever."""
        ids = {c.id for c in cs}
        start = self.clock()
        left = list(cs)
        for _ in range(int(wait_s / SPOT_POLL_S) + 2):
            try:
                left = [c for c in self.docker(m.paralon_agent).containers()
                        if c.running and c.id in ids]
            except AgentError:
                return None, self.clock() - start
            if not left or self.clock() - start >= wait_s:
                break
            self.sleep(SPOT_POLL_S)
        return left, self.clock() - start

    # -- agent running, node offline (v0.11.0) ---------------------------
    def _watch_offline(self, m, node, machine):
        """The agent container runs but Paralon reads the node OFFLINE for
        agent_offline_warn_s: one warning a spell, naming "Invalid agent
        image" when the agent's log tail shows it (Paralon refuses an agent
        image it no longer approves; the container keeps running). With
        more than one agent container, which one runs is said too: only the
        newest is ever started by this tool."""
        mid, wait = m.vast_machine_id, self.cfg.agent_offline_warn_s
        control = self._control(m)
        try:
            agent = control.agent(machine.containers) if (
                wait and machine is not None and control.managed) else None
        except AgentError:
            agent = None
        if agent is None or not agent.running or not _offline(node):
            self._offline_since.pop(mid, None)
            return
        spell = self._offline_since.setdefault(mid, [self.clock(), False])
        if spell[1] or self.clock() - spell[0] < wait:
            return
        spell[1] = True
        why = ""
        if isinstance(control, DockerControl):
            try:
                tail = self.docker(m.paralon_agent).logs_tail(agent.id)
            except AgentError:
                tail = ""
            if "invalid agent image" in tail.lower():
                why = (": its log says \"Invalid agent image\" -- Paralon no longer "
                       "accepts this agent image; update the agent (Paralon's install "
                       "command) and remove the old container")
        agents = [c for c in machine.containers if c.is_agent]
        many = (f" ({len(agents)} agent containers on the machine; the running one is "
                f"{agent.name} {agent.image_ref}, the newest is {agents[0].image_ref})"
                if len(agents) > 1 else "")
        self._decide(m, f"the Paralon agent runs but the node has read OFFLINE for "
                     f"{wait // 60} min+{why}{many}", logging.WARNING)

    # -- the grown-worker reset (v0.11.0) --------------------------------
    def _grown_reset(self, m, node, machine, judged):
        """After serving, Paralon's image worker keeps nearly the whole card
        (live: 87 MiB free of 24 GB) and the relax never comes back. On a
        SPOT node, a worker idle for grown_worker_reset_min with free memory
        under the margin is reset: pause the node (its agent stops the
        worker), wait for it to exit, resume -- Paralon reloads it at its
        normal size. Once per node per grown_worker_reset_every_s. The
        took-off flag is on disk before the pause, so a crash between the
        two writes is resumed by the next pass. The pause is reclaim (v0.11.1:
        PATCH available:false leaves the worker running), which would END an
        active rental: never while a worker serves or renders, and never with
        a Paralon rental container on a fresh read of the machine (the
        caller already requires no rental on this pass's read and the API)."""
        cfg, st, now = self.cfg, self.mstate(m), self.clock()
        if (not cfg.grown_worker_reset_min or machine is None or judged is None
                or machine.workers is None or not judged.vram
                or judged.serving or judged.renders):
            return True
        last = st["grown_reset_at"]
        if last is not None and 0 <= now - last < cfg.grown_worker_reset_every_s:
            return True
        busy = self._worker_busy.get(m.vast_machine_id, {})
        grown = []
        for c in leftovers(machine.containers):
            s = judged.states.get(c.name) or {}
            if not is_worker(c) or s.get("state") != "tenant" or s.get("util") is None \
                    or s["util"] >= cfg.worker_busy_pct or s.get("age_s") is None:
                continue
            idle_for = s["age_s"] if c.name not in busy else now - busy[c.name]
            if idle_for >= cfg.grown_worker_reset_min * 60 and judged.vram["ok"] is False:
                grown.append(c)
        if not grown:
            return True
        if not self.writes_off:
            try:      # a rental may have started since this pass's read
                fresh = self.docker(m.paralon_agent).containers()
            except AgentError:
                return True
            if any(c.running and c.paralon_type == RENTAL for c in fresh):
                return True
        names = ", ".join(c.name for c in grown)
        self._decide(m, f"Paralon worker {names} idle {cfg.grown_worker_reset_min} min+ "
                     f"with {judged.vram['free_mib']} MiB free (< {judged.vram['need_mib']} "
                     "MiB): reset it -- pause the spot node (reclaim), wait for the worker "
                     "to exit, resume (Paralon reloads it at its normal size)")
        st["grown_reset_at"] = now
        if self.writes_off:
            return True
        st["took_off"]["paralon"] = True
        self._save()                  # the owed resume is on disk before the pause
        if not self._reclaim_pause(m, "grown-worker reset"):
            return False              # the owed resume follows on the next pass
        left, waited = self._wait_gone(m, grown, cfg.grown_worker_wait_s)
        ok = self._write(m, "paralon", up=True)
        if left:
            self._decide(m, f"grown-worker reset: {', '.join(c.name for c in left)} did not "
                         f"exit within {cfg.grown_worker_wait_s} s of the pause (a worker "
                         "started while the node was on-demand ignores it until restarted); "
                         "node resumed, nothing killed", logging.WARNING)
        elif left is None:
            self._decide(m, "grown-worker reset: the machine was unreadable during the "
                         "wait; node resumed", logging.WARNING)
        else:
            self._decide(m, f"grown-worker reset: {names} exited {waited:.1f} s after the "
                         "pause; node resumed" + ("" if ok else " (resume failed: retried)"))
        return ok

    def _reclaim_start(self, m, agent, flags):
        """The start for a reclaim, or None: only for an agent this tool
        stopped, only after the reclaim was sent, only while the rental's
        container runs (the caller), and only ONCE per rental (the mark
        clears when the API reads no rental)."""
        mid = m.vast_machine_id
        if (not flags["agent"] or mid in self._reclaim_agent
                or self.mstate(m)["reclaim_sent_at"] is None):
            return None
        self._reclaim_agent[mid] = {"at": self.clock(), "warned": False}
        self._decide(m, "Paralon's API reads the node rented beside a Vast renter: "
                     "start the Paralon agent this tool stopped, once, to run the "
                     "reclaim (its other containers are still killed)")

        def start():
            if self.writes_off:
                return True
            try:
                self._control(m).start(agent)
            except AgentError as exc:
                self._decide(m, f"Paralon agent start for the reclaim failed ({exc}); "
                             "the Paralon rental cannot be reclaimed on the machine "
                             "and shares the GPU with the Vast renter", logging.WARNING)
                return False
            return True
        return start

    def _warn_reclaim_slow(self, m):
        mark = self._reclaim_agent.get(m.vast_machine_id)
        if (mark is None or mark["warned"]
                or self.clock() - mark["at"] < RECLAIM_AGENT_WARN_S):
            return
        mark["warned"] = True
        self._decide(m, f"the Paralon rental is still on the API {RECLAIM_AGENT_WARN_S // 60} "
                     "min after the agent was started to run its reclaim, beside a "
                     "Vast renter: check the node in the Paralon dashboard",
                     logging.WARNING)

    def _no_agent(self, m):
        what = (f"unit {m.paralon_agent_unit}" if m.agent_control == "systemd"
                else "container")
        self._decide(m, f"no Paralon agent {what} on {m.paralon_agent}; "
                     "nothing to stop or start", logging.WARNING)

    def _warn_start_stuck(self, m, owed, now, why):
        """One warning when the agent's start has been owed, with no Vast
        renter, for AGENT_START_STUCK_S and still not made."""
        if not owed[1] and now - owed[0] >= AGENT_START_STUCK_S:
            owed[1] = True
            self._decide(m, "the Paralon agent is still not started "
                         f"{AGENT_START_STUCK_S // 60} min+ after the Vast renter "
                         f"left: {why}", logging.WARNING)

    def _agent_start_failed(self, m, spell, now, why):
        """A failed start: back off (doubling), notify once a spell."""
        spell["at"] = None
        spell["fails"] += 1
        wait = min(AGENT_START_RETRY_S * 2 ** (spell["fails"] - 1),
                   AGENT_START_BACKOFF_MAX_S)
        spell["next"] = now + wait
        self._decide(m, f"Paralon agent start failed ({why}); failure "
                     f"{spell['fails']}, next try at {_hms(spell['next'])} -- "
                     "the node stays offline on Paralon until it starts",
                     logging.WARNING, notify=not spell["told"])
        spell["told"] = True

    def _agent_backing_off(self, m):
        spell = self._agent_start.get(m.vast_machine_id)
        return bool(spell and spell["next"] is not None
                    and self.clock() < spell["next"])

    def _control(self, m):
        """v0.8.0: the machine's AgentControl (docker | systemd | none)."""
        return agent_control(m, self.docker)

    def _docker_write(self, m, verb, arg, what="Paralon agent", control=None,
                      notify=True):
        """A Docker write on the machine; with `control`, the agent's own
        stop / start through it (arg = the agent)."""
        if self.writes_off:
            return True
        try:
            if control is not None:
                {"stop": control.stop, "start": control.start}[verb](arg)
            else:
                host = self.docker(m.paralon_agent)
                {"stop": host.stop, "kill": host.kill, "start": host.start}[verb](arg)
        except AgentError as exc:
            self._decide(m, f"{what} {verb} failed, will retry: {exc}",
                         logging.WARNING, notify=notify)
            return False
        return True

    # -- the host's idle job (v0.5.0) ------------------------------------
    def _idle_job(self, m, machine, paralon_rented, vast_renter, handback_block,
                  stored=0):
        """The host's idle job never runs under a Paralon rental, nor beside a
        Paralon tenant: stopped while one runs (and no Vast renter, running
        or stored), started again -- only what this tool stopped -- once it
        is over (a tenant's settle too) and the GPU is free."""
        if not self.cfg.idle_job_images or machine is None:
            return True
        mid = m.vast_machine_id
        judged = self._judgement(m, machine)
        if paralon_rented and not vast_renter:
            self._idle_stop_spell.pop(mid, None)
            return self._stop_idle_job(m, machine)
        ok = self._serve_hold(m, machine, judged, vast_renter or bool(stored))
        # STOP_OURS (the fleet's W-459): a Paralon tenant running beside it
        # stops it too; its restart is held by the tenant and its settle. Not
        # a tenant rule 1 killed in this pass.
        killed = self._killed_pass.get(mid, ())
        hold = set(judged.holds_idle_job)
        hold -= set(judged.serving)          # held by the serve hold, or not at all (off)
        tenants = [c for c in leftovers(machine.containers)
                   if c.id not in killed and c.name in hold]
        if (tenants and not vast_renter and not stored
                and machine.idle_jobs(self.cfg.idle_job_images)):
            return self._tenant_stop_idle_job(m, machine, tenants) and ok
        self._idle_stop_spell.pop(mid, None)    # the job reads stopped, or no tenant
        if not tenants and not vast_renter and not stored:
            ok = self._serve_release(m, machine, judged) and ok
        if not self.mstate(m)["idle_job"] or paralon_rented or vast_renter:
            return ok                 # nothing owed, or the GPU is not ours to give
        if self.cfg.serve_hold != "off" and judged.serving:
            tenants = tenants or [c for c in leftovers(machine.containers)
                                  if c.name in judged.serving]
        if tenants:
            handback_block = handback_block or (
                "Paralon's container(s) " + ", ".join(c.name for c in tenants)
                + " still hold it" + self._judged_why(self._judgement(m, machine),
                                                       [c.name for c in tenants]))
        if handback_block:
            self._decide(m, f"hold: not starting the host's idle job yet -- {handback_block}")
            return ok
        return self._start_idle_job(m, machine) and ok

    # -- the serve hold (v0.11.0) ----------------------------------------
    def _serve_hold(self, m, machine, judged, renter):
        """While a Paralon worker serves (workers.py), the host's idle job is
        held (_hold_idle), then serve_revert_command runs: the worker gets
        the card at stock. The serve watch does this within ~0.5 s of its
        reading; the pass is the fallback. Never under a Vast renter
        (running or stored): the job is Vast's business then."""
        if self.cfg.serve_hold == "off" or renter:
            return True
        if judged.relaxed or judged.serving:
            self._ensure_serve_watch(m)   # watching BEFORE a worker serves
        if not judged.serving:
            return True
        running = machine.idle_jobs(self.cfg.idle_job_images)
        if not running:
            return True
        ok = self._hold_idle(m, running, judged.serving)
        for c in machine.containers:          # off the card for the rest of the pass
            if c in running:
                c.running = False
        return ok

    def _hold_split(self, jobs):
        """(to pause, to kill). serve_hold "stop" (the default) kills them
        all. "pause" pauses only a plain Docker idle job: Vast DESTROYS a
        default-job container (C.<id>) left paused, so that one is killed
        and stopped through Vast whatever the setting."""
        if self.cfg.serve_hold != "pause":
            return [], list(jobs)
        return ([c for c in jobs if not VAST_NAME_RE.match(c.name)],
                [c for c in jobs if VAST_NAME_RE.match(c.name)])

    def _send_hold(self, m, jobs):
        """The hold's Docker write, at once: `docker kill` (or `docker
        pause`), then serve_revert_command. None, or the AgentError."""
        pause, kill = self._hold_split(jobs)
        host, then = self.docker(m.paralon_agent), self.cfg.serve_revert_command
        try:
            if pause:
                host.pause([c.id for c in pause], "" if kill else then)
            if kill:
                host.kill([c.id for c in kill], then)
        except AgentError as exc:
            return exc
        return None

    def _hold_idle(self, m, jobs, serving, by="the pass", failed=None):
        """Hold the idle job for a serving worker. A killed job is owed its
        start (the `idle_job` list) and a Vast default job is also stopped
        through Vast (`vastai stop instance`), so Vast's daemon does not
        start it again beside the worker; both come back after the release
        like any held idle job. `failed`: the serve watch already sent the
        write (None = it worked); else the pass sends it, owed entries saved
        first."""
        pause, kill = self._hold_split(jobs)
        how = " and ".join(x for x in (
            "docker pause" if pause else "", "docker kill" if kill else "") if x)
        self._decide(m, f"Paralon worker {', '.join(serving)} serving: hold the host's "
                     f"idle job ({', '.join(c.name for c in jobs)}) with {how}"
                     + (", then revert its tune (serve_revert_command)"
                        if self.cfg.serve_revert_command else "") + f" [{by}]")
        if self.writes_off:
            return True
        for c in kill:
            if not VAST_NAME_RE.match(c.name):
                self._owe_idle(m, "docker", c.id, c.name)
        if by == "the pass":
            failed = self._send_hold(m, jobs)
        if failed is not None:
            self._decide(m, f"idle job hold failed, will retry: {failed}", logging.WARNING)
            return False
        vast_jobs = [c.name for c in kill if VAST_NAME_RE.match(c.name)]
        if vast_jobs:
            return self._stop_vast_idle_job(
                m, vast_jobs, f"Paralon worker {', '.join(serving)} serving")
        return True

    def _serve_release(self, m, machine, judged):
        """Unpause the idle job once no worker serves and nothing else holds
        it -- also a pause left by a restart, or by another serve_hold."""
        paused = machine.idle_jobs_paused(self.cfg.idle_job_images)
        if not paused or judged.serving:
            return True
        names = ", ".join(c.name for c in paused)
        self._decide(m, f"no Paralon worker served for {self.cfg.worker_release_s} s: "
                     f"release the host's idle job ({names}) with docker unpause"
                     + (", then serve_restore_command" if self.cfg.serve_restore_command
                        else ""))
        if self.writes_off:
            return True
        try:
            self.docker(m.paralon_agent).unpause([c.id for c in paused],
                                                 self.cfg.serve_restore_command)
        except AgentError as exc:
            self._decide(m, f"idle job unpause failed, will retry: {exc}", logging.WARNING)
            return False
        return True

    def _ensure_serve_watch(self, m):
        """One serve watch per machine while a worker may serve (a real,
        armed `run` only). It ends by itself once no worker runs."""
        if self.serve_watch is None or self.writes_off:
            return
        t = self._serve_watches.get(m.paralon_agent)
        if t is None or not t.is_alive():
            self._serve_watches[m.paralon_agent] = self.serve_watch(m.paralon_agent)

    def worker_tick(self, target, containers, read):
        """The serve watch's reading on `target` (about once a second): the
        running containers and the workers' own GPU use. A worker at or over
        worker_busy_pct -- or one whose use is unread -- freezes the host's
        running idle job AT ONCE (no lock: the card is the worker's first),
        then records it -- the owed start, a Vast stop -- under the pass lock and
        returns True (the caller wakes a pass: the Vast unlist). Never beside
        a Vast renter's container; an unread use is left to the pass."""
        if self.cfg.serve_hold == "off" or self.writes_off:
            return False
        now = self.clock()
        idle = self.cfg.idle_job_images
        for m in self.cfg.machines:
            if m.paralon_agent != target or self.mstate(m)["mode"] != "dual":
                continue
            workers = [c for c in containers if c.running and is_worker(c)]
            utils = worker_utils(read, workers)
            busy = self._worker_busy.setdefault(m.vast_machine_id, {})
            # an unread use is the pass's to judge (with its grace), never a
            # pause the next pass would undo
            serving = [n for n, u in utils.items()
                       if u is not None and u >= self.cfg.worker_busy_pct]
            for n, u in utils.items():
                if u is not None and u >= self.cfg.worker_busy_pct:
                    busy[n] = now
            ms = MachineState(containers)
            jobs = ms.idle_jobs(idle)
            if not serving or not jobs or ms.vast_running(idle):
                continue
            failed = self._send_hold(m, jobs)       # first: the card is the worker's
            with self.locked():
                self.reload()
                ok = self._hold_idle(m, jobs, serving, by="the serve watch",
                                     failed=failed)
                self._save()
            self.burst(f"a Paralon worker serves on {target}")
            return ok
        return False

    def _tenant_stop_idle_job(self, m, machine, tenants):
        """The idle job's stop beside a tenant, in a spell: attempts back off
        IDLE_STOP_BACKOFF_S doubling to IDLE_STOP_BACKOFF_MAX_S; their
        failures are logged, and ONE warning goes out once the job still runs
        after IDLE_STOP_WARN_AFTER attempts."""
        mid, now = m.vast_machine_id, self.clock()
        names = ", ".join(c.name for c in machine.idle_jobs(self.cfg.idle_job_images))
        spell = self._idle_stop_spell.get(mid)
        if spell is not None and spell["next"] - now > IDLE_STOP_BACKOFF_MAX_S:
            spell["next"] = now               # the clock stepped back
        if spell is not None and now < spell["next"]:
            self._decide(m, f"hold: the host's idle job ({names}) still runs beside a "
                         f"Paralon tenant after {spell['n']} stop attempt(s); the next "
                         f"after a {spell['wait']:.0f} s back-off")
            return True
        if spell is None:
            spell = self._idle_stop_spell[mid] = {"n": 0, "next": now, "wait": 0.0,
                                                  "warned": False}
        if spell["n"] >= IDLE_STOP_WARN_AFTER and not spell["warned"]:
            spell["warned"] = True
            self._decide(m, f"the host's idle job ({names}) still runs beside a Paralon "
                         f"tenant after {spell['n']} stop attempts (see the log); "
                         f"retried every {IDLE_STOP_BACKOFF_MAX_S // 60} min at most",
                         logging.WARNING)
        spell["n"] += 1
        spell["wait"] = float(min(IDLE_STOP_BACKOFF_S * 2 ** (spell["n"] - 1),
                                  IDLE_STOP_BACKOFF_MAX_S))
        spell["next"] = now + spell["wait"]
        return self._stop_idle_job(
            m, machine, f"Paralon container {', '.join(c.name for c in tenants)} "
            "running (a tenant whatever the API says)", notify=False)

    def _idle_instance(self, m, inst):
        """An instance on the host's account that is this machine's idle job:
        on this machine_id, image_uuid under an idle_job_images prefix."""
        try:
            on_machine = int(inst.get("machine_id") or 0) == m.vast_machine_id
        except (TypeError, ValueError):
            return False
        image = str(inst.get("image_uuid") or "").lower()
        return on_machine and any(image.startswith(i.lower()) for i in self.cfg.idle_job_images)

    def _owe_idle(self, m, kind, ident, name):
        owed = self.mstate(m)["idle_job"]
        if not any(j["kind"] == kind and j["id"] == ident for j in owed):
            owed.append({"kind": kind, "id": ident, "name": name})
        self._save()                  # the owed start is on disk before the stop

    def _stop_idle_job(self, m, machine, why="Paralon rental running", notify=True):
        running = machine.idle_jobs(self.cfg.idle_job_images)
        ok = True
        if any(VAST_NAME_RE.match(c.name) for c in running):
            ok = self._stop_vast_idle_job(m, [c.name for c in running
                                              if VAST_NAME_RE.match(c.name)], why,
                                          notify)
        for c in running:
            if VAST_NAME_RE.match(c.name):
                continue
            self._decide(m, f"{why}: stop the host's idle job "
                         f"(container {c.name})")
            self._owe_idle(m, "docker", c.id, c.name)
            ok = self._docker_write(m, "stop", [c.id], what="idle job",
                                    notify=notify) and ok
        return ok

    def _stop_vast_idle_job(self, m, names, why="Paralon rental running", notify=True):
        """A Vast DEFAULT JOB: stopped through Vast. `docker stop` is not
        enough -- Vast's daemon restarts a job it believes should run."""
        now = self.clock()
        sent = self._idle_stop_sent.get(m.vast_machine_id)
        if sent is not None and now - sent < IDLE_STOP_WAIT_S:
            return True               # Vast is stopping it; give it a minute
        try:
            insts = self.vast.read_instances()
        except VastError as exc:
            self._decide(m, "cannot read Vast instances to stop the host's idle "
                         f"job ({', '.join(names)}): {exc}; retried",
                         logging.WARNING, notify=notify)
            return False
        jobs = [i for i in insts if self._idle_instance(m, i)]
        if not jobs:
            self._decide(
                m, f"the host's idle job ({', '.join(names)}) is a Vast instance, but "
                "`vastai show instances` lists none on this machine with an "
                "idle_job_images image: cannot stop it, and the Paralon renter "
                "shares the GPU with it", logging.WARNING, notify=notify)
            return False
        to_stop = [i for i in jobs if i.get("intended_status") == "running"]
        if not to_stop:
            self._decide(m, "waiting for Vast to stop the host's idle job (instance "
                         + ", ".join(str(i["id"]) for i in jobs)
                         + f" is {jobs[0].get('intended_status')} on Vast, its "
                         "container still runs)")
            return True
        ok = True
        for inst in to_stop:
            iid = int(inst["id"])
            self._decide(m, f"{why}: stop the host's idle job "
                         f"(Vast instance {iid}) through Vast")
            self._owe_idle(m, "vast", iid, f"C.{iid}")
            if self.writes_off:
                continue
            try:
                self.vast.stop_instance(iid)
            except VastError as exc:
                self._decide(m, f"idle job stop failed, will retry: {exc}",
                             logging.WARNING, notify=notify)
                ok = False
                continue
            self._idle_stop_sent[m.vast_machine_id] = now
        return ok

    def _start_idle_job(self, m, machine):
        owed = self.mstate(m)["idle_job"]
        keep, ok = [], True
        if any(j["kind"] == "vast" for j in owed):
            try:
                insts = {int(i["id"]): i for i in self.vast.read_instances()}
            except (VastError, TypeError, ValueError) as exc:
                self._decide(m, "cannot read Vast instances to start the host's "
                             f"idle job: {exc}; retried next pass", logging.WARNING)
                return False
        for j in owed:
            if j["kind"] == "vast":
                inst = insts.get(int(j["id"]))
                status = None if inst is None else inst.get("intended_status")
                if inst is None:
                    self._decide(m, f"the host's idle job (Vast instance {j['id']}) "
                                 "no longer exists; nothing to start", logging.WARNING)
                elif status == "running":
                    self._decide(m, f"the host's idle job (Vast instance {j['id']}) "
                                 "is running again; flag cleared")
                else:
                    keep.append(j)
                    self._decide(m, "Paralon rental over and the GPU is free: start "
                                 f"the host's idle job (Vast instance {j['id']})")
                    if not self.writes_off:
                        try:
                            self.vast.start_instance(int(j["id"]))
                        except VastError as exc:
                            self._decide(m, f"idle job start failed, will retry: {exc}",
                                         logging.WARNING)
                            ok = False
                continue
            c = next((c for c in machine.containers if c.id == j["id"]), None)
            if c is None:
                self._decide(m, f"the host's idle job container {j.get('name') or j['id']} "
                             "no longer exists; nothing to start", logging.WARNING)
            elif c.running:
                self._decide(m, f"the host's idle job ({c.name}) is running again; "
                             "flag cleared")
            else:
                keep.append(j)
                self._decide(m, "Paralon rental over and the GPU is free: start "
                             f"the host's idle job (container {c.name})")
                ok = self._docker_write(m, "start", c.id, what="idle job") and ok
        if keep != owed:
            self.mstate(m)["idle_job"] = keep
            self._dirty = True
        return ok

    # -- helpers -------------------------------------------------------
    def _warn_on_demand(self, m):
        now = self.clock()
        last = self._last_on_demand_warn.get(m.vast_machine_id)
        if last is None or now - last >= ON_DEMAND_WARN_EVERY_S:
            self._last_on_demand_warn[m.vast_machine_id] = now
            log.warning(
                "!!! [%s] Paralon node %s is ON-DEMAND, not spot. In dual mode "
                "an on-demand rental CANNOT be reclaimed when a Vast renter "
                "arrives, so both renters would share the GPU. Switch the "
                "node to spot in the Paralon dashboard. !!!",
                m.vast_machine_id, m.paralon_node_id)

    def _reclaim(self, m, node):
        st = self.mstate(m)
        if not node.spot:
            self._decide(
                m, "Vast renter running while an ON-DEMAND Paralon rental is "
                "active: cannot reclaim; both share the GPU until one ends",
                logging.WARNING)
            return
        sent = st["reclaim_sent_at"]
        if sent is not None and self.clock() - sent < self.cfg.reclaim_retry_s:
            return  # already asked; the renter has 2 minutes' notice
        self._decide(m, "Vast renter running: reclaim Paralon spot rental")
        if self.writes_off:
            return
        try:
            self.paralon.reclaim(m.paralon_node_id)
        except ParalonError as exc:
            self._decide(m, f"reclaim failed, will retry: {exc}",
                         logging.WARNING)
            return
        st["reclaim_sent_at"] = self.clock()
        self._dirty = True
        self.burst("reclaim sent -- confirm it")

    def relist_listing(self, m):
        """Listing terms for a relist: config fallbacks overlaid with the
        terms saved at take-off. None if a required price is missing."""
        listing = dict(m.vast_listing)
        saved = dict(self.mstate(m)["saved_listing"] or {})
        end = saved.pop("end_date", None)
        rolling = saved.pop("duration", None)
        listing.update(saved)
        # ONE offer end, never two (the CLI refuses both). A machine listed
        # with a rolling `duration` must come back rolling: Vast reports it
        # as `duration` seconds, and relisting with the absolute end_date
        # instead would turn a "14 days, extended daily" offer into one that
        # expires on a fixed date (seen on the first live test).
        if isinstance(rolling, (int, float)) and rolling > 0:
            listing["duration"] = int(rolling)
            listing.pop("end_date", None)
        elif end is not None and end > self.clock():
            listing["end_date"] = end
            listing.pop("duration", None)
        if any(not isinstance(listing.get(k), (int, float))
               for k in REQUIRED_PRICES):
            return None
        return listing

    def _side(self, m, side, *, want_off, is_up, force_up, vm=None, node=None,
              block=None):
        st = self.mstate(m)
        flags = st["took_off"]
        if not want_off and not is_up and block and (flags[side] or force_up):
            what = "making Paralon available" if side == "paralon" else "relisting Vast"
            self._decide(m, f"hold: not {what} yet -- {block}")
            return True
        if (side == "paralon" and not want_off and not is_up and node is not None
                and node.raw.get("online") is False):
            # Paralon cannot rent an offline node whatever `available` says,
            # and PATCHing it every pass only spends the call budget.
            self._decide(m, "hold: Paralon node is OFFLINE (its agent is not "
                         "connected on the machine); not making it available",
                         logging.WARNING)
            return False
        if side == "vast" and (want_off or is_up):
            self._relist_done(st)
        if want_off:
            if is_up:
                msg = f"take {side} off"
                if side == "vast":
                    terms = vm.listing_terms
                    st["saved_listing"] = terms or None
                    msg += (f" (saved its listing for the relist: "
                            f"{describe_listing(terms)})" if terms else
                            " (Vast reported no listing terms to save; the "
                            "relist will use the config prices)")
                self._decide(m, msg)
                flags[side] = True
                self._save()          # flag + saved terms on disk first
                return self._write(m, side, up=False)
            return True               # already off (by us or by the host)
        if not is_up and (flags[side] or force_up):
            listing = None
            if side == "vast":
                listing = self.relist_listing(m)
                if listing is None:
                    self._decide(
                        m, "hold: cannot relist Vast: no saved price (this "
                        "tool did not unlist it) and no price_gpu + "
                        "price_min_bid in the config vast_listing. Add them "
                        "to the config, or list it by hand.", logging.WARNING)
                    return False
                if self._relist_throttled(m, st):
                    return True
                self._decide(m, f"put vast back ({describe_listing(listing)})")
                self._relist_sent(m, st)
            else:
                self._decide(m, f"put {side} back")
            if not self._write(m, side, up=True, listing=listing):
                return False
            # The flag and saved terms stay until the NEXT read shows the
            # side back up: a write that returned cleanly is not proof (the
            # vastai CLI exits 0 on a refused list). A force_up relist of a
            # side the host had taken down is ours to confirm from here.
            if not flags[side]:
                flags[side] = True
                self._save()
            return True
        if is_up and flags[side]:
            flags[side] = False       # confirmed back (by us, or by the host)
            if side == "vast":
                st["saved_listing"] = None
            self._decide(m, f"{side} is back; flag cleared")
        return True

    # -- relist backoff (v0.7.0) ----------------------------------------
    # `vastai list machine` exits 0 on a listing Vast refuses (an unverified
    # or de-listed machine), so such a machine was re-listed every pass
    # forever, silently. After RELIST_FAST_TRIES sent with the side still
    # down, one try every RELIST_BACKOFF_S and one warning.
    def _relist_throttled(self, m, st):
        nxt = st["relist_next_at"]
        if st["relist_attempts"] < RELIST_FAST_TRIES or nxt is None \
                or self.clock() >= nxt:
            return False
        at = datetime.fromtimestamp(nxt, timezone.utc).strftime("%H:%M:%SZ")
        self._decide(m, f"hold: Vast has not accepted the relist after "
                     f"{st['relist_attempts']} attempts; next try at {at}",
                     logging.DEBUG)
        return True

    def _relist_sent(self, m, st):
        st["relist_attempts"] += 1
        self._dirty = True
        if st["relist_attempts"] >= RELIST_FAST_TRIES:
            st["relist_next_at"] = self.clock() + RELIST_BACKOFF_S
            if st["relist_attempts"] == RELIST_FAST_TRIES:
                self._decide(m, "Vast has not accepted the relist after "
                             f"{st['relist_attempts']} attempts; retrying "
                             f"every {RELIST_BACKOFF_S // 60} min (is the "
                             "machine verified and listable on Vast?)",
                             logging.WARNING)

    def _relist_done(self, st):
        if st["relist_attempts"] or st["relist_next_at"] is not None:
            st["relist_attempts"], st["relist_next_at"] = 0, None
            self._dirty = True

    def _write(self, m, side, *, up, listing=None):
        if self.writes_off:
            return True
        try:
            if side == "paralon":
                self.paralon.set_available(m.paralon_node_id, up)
            elif up:
                self.vast.list_machine(m.vast_machine_id, listing)
            else:
                self.vast.unlist_machine(m.vast_machine_id)
        except (ParalonError, VastError) as exc:
            self._decide(m, f"{side} write failed, will retry: {exc}",
                         logging.WARNING)
            return False
        self.burst(f"{side} {'listed' if up else 'taken off'} -- confirm it")
        return True
