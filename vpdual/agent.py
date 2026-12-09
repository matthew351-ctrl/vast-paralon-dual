"""Stop the Paralon agent while a Vast renter has the GPU; start it after.

Paralon's agent keeps working on a PAUSED node: by itself it starts inference
workers, model downloads and GPU verification benchmarks. Beside a Vast renter
those take the renter's GPU memory, and when one is killed Paralon answers
with a fresh benchmark, which can mark the node "failed". With the agent
stopped, nothing on the machine can start them.

Docker on the GPU machine is reached directly ("local", when this tool runs
on that machine) or over ssh ("user@host": key login, a user in the docker
group). Only these commands are run:
  docker ps -a --no-trunc --format ...
  docker stop -t 2 <agent id>
  docker kill <id> [<id> ...]        (the containers the agent started)
  docker start <id>

Only Paralon's containers are ever stopped or started: the agent (found by its
image, because it renames its own container when it updates) and the
containers it started. Never a Vast container, and never a Paralon rental.
The one exception is the host's OWN idle job (`idle_job_images`) when it is a
plain Docker container (not a Vast C.<id> instance): it is stopped while a
Paralon rental runs and started again after (v0.5.0). A Vast default job is
stopped and started through Vast instead (vast.py), never through Docker.

It also reads the machine itself (`machine_state`): which containers run,
and whether the GPU is free (nvidia-smi: compute processes and memory in use).
Decisions come from that, with Vast's rental count only as a hint.

How the agent itself is stopped and started is the machine's
`agent_control` (v0.8.0, AgentControl below): "docker" (the default, the
container above), "systemd" (`systemctl --user stop|start <paralon_agent_unit>`
over the same local / ssh path; the containers it started are still killed
with docker) or "none" (the agent is never touched).

It also keeps Paralon's Jupyter image on the machine (`pin_jupyter`). Paralon
rents a node only while that image is present, and Vast's daemon deletes
images no container uses within minutes once images pass 10% of the disk. A
container that is created but never started (`docker create`) references the
image, so the delete is refused. Never pulls: if the image is absent, nothing.
"""

import logging
import re
import shlex
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone

log = logging.getLogger("vpdual.agent")

AGENT_IMAGE = "paraloncloud/agent"
PARALON_IMAGE_PREFIX = "ghcr.io/paraloncloud/"
PARALON_NAME_PREFIX = "paralon-"
TYPE_LABEL = "paralon.type"
RENTAL = "rental"
STOP_GRACE_S = 2     # the agent exits on SIGTERM well inside this
# [user@]host -- never starting with "-", so it cannot be read as an ssh option.
SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*(@[A-Za-z0-9_][A-Za-z0-9._:-]*)?$")
JUPYTER_IMAGE = PARALON_IMAGE_PREFIX + "jupyter:latest"
PIN_LABEL = "vpdual.pin=jupyter"
PIN_PREFIX = "vpdual-pin-jupyter-"
# One shell pass: pin the CURRENT image id, drop pins on older ids. `docker
# create` never starts the container; the inspect first means it never pulls.
PIN_SCRIPT = (
    f"id=$(docker image inspect -f '{{{{.Id}}}}' {JUPYTER_IMAGE} 2>/dev/null) "
    "|| { echo absent; exit 0; }; "
    "s=${id#sha256:}; s=$(printf %.12s \"$s\"); "
    f"n={PIN_PREFIX}$s; "
    "if docker ps -a --format '{{.Names}}' | grep -qx \"$n\"; then echo \"kept $s\"; "
    f"else docker create --name \"$n\" --label {PIN_LABEL} {JUPYTER_IMAGE} /bin/true "
    ">/dev/null && echo \"pinned $s\" || { echo failed; exit 1; }; fi; "
    f"for o in $(docker ps -a --filter label={PIN_LABEL} --format '{{{{.Names}}}}'); do "
    "[ \"$o\" = \"$n\" ] || { docker rm \"$o\" >/dev/null && echo \"removed $o\"; }; done"
)
# JUPYTER REFRESH (v0.4.6): while the agent is stopped (a Vast rental), nothing
# pulls a NEW Jupyter image, and Paralon then reports the node "jupyter present
# but digest not approved" -- unrentable until the agent pulls ~9 GB after the
# renter leaves. A low-priority pull keeps it current; the pin pass pins it.
# A pull of an unchanged image is a registry manifest check only.
REFRESH_SCRIPT = (
    f"if command -v ionice >/dev/null; then io='ionice -c3'; else io=''; fi; "
    f"$io nice -n 19 docker pull -q {JUPYTER_IMAGE} >/dev/null && "
    f"docker image inspect -f '{{{{.Id}}}}' {JUPYTER_IMAGE}"
)
REFRESH_TIMEOUT_S = 900
PS_FORMAT = "{{.ID}}\t{{.Image}}\t{{.Names}}\t{{.State}}\t{{.Label \"%s\"}}" % TYPE_LABEL
# Vast names every rental's container C.<contract id> (Docker and VM rentals).
VAST_NAME_RE = re.compile(r"^C\.\d+$")
GPU_MARK = "---gpu---"
IMG_MARK = "---img---"
# A container whose image's tag has since moved to a newer image: `docker ps`
# shows the old image's bare id, not its name (the agent after an update).
BARE_ID_RE = re.compile(r"^(sha256:)?[0-9a-f]{12,64}$")
AGENT_NAME = "paralon-agent"
RESOLVE_MAX = 8      # bare-id rows resolved a read, at most
# One shell: the containers, then each bare-id row's image NAME (its
# Config.Image, one `docker inspect` only when a row shows a bare id). A
# container gone between the two reads keeps its bare id.
PS_SCRIPT = (
    f"ps=$(docker ps -a --no-trunc --format '{PS_FORMAT}') && "
    f"printf '%s\\n' \"$ps\" && echo {IMG_MARK} && "
    "ids=$(printf '%s\\n' \"$ps\" | cut -f1,2 | "
    "grep -E '[[:space:]](sha256:)?[0-9a-f]{12,64}$' | "
    f"cut -f1 | head -n {RESOLVE_MAX}) && "
    "{ [ -z \"$ids\" ] || docker inspect --format '{{.Id}} {{.Config.Image}}' "
    "$ids 2>/dev/null || true; }"
)
# One shell: containers, then the GPU. nvidia-smi missing or failing reads
# "gpu unreadable", never "free".
MACHINE_SCRIPT = (
    f"{PS_SCRIPT} && echo {GPU_MARK} && "
    "if p=$(nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null) && "
    "m=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>/dev/null); "
    "then echo \"procs $(printf '%s\\n' \"$p\" | grep -c .)\"; "
    "echo \"mem $(printf '%s\\n' \"$m\" | awk '{s+=$1} END{print s+0}')\"; "
    "else echo 'gpu unreadable'; fi"
)
# v0.11.0: Paralon's containers' start times (the machine's own clock), each
# inference worker's process ids and its own GPU use (`nvidia-smi pmon`, read
# only while a worker runs: it takes about a second), and the free memory of
# each GPU -- workers.judge's readings. A failure here never fails the read:
# a missing reading is judged as unread.
WORKERS_MARK = "---workers---"
PMON_MARK = "---pmon---"
WORKER_FILTER = "name=paralon-"          # a substring: the prefix is checked in Python
WORKERS_SCRIPT = (
    f"echo {WORKERS_MARK}; echo \"now $(date +%s)\"; "
    f"ids=$(docker ps -q --no-trunc --filter {WORKER_FILTER}); "
    "if [ -n \"$ids\" ]; then docker inspect -f 'started {{.Id}} {{.State.StartedAt}}' "
    "$ids; fi; w=; "
    "for id in $(docker ps -q --no-trunc --filter name=paralon-inference-); do w=1; "
    "docker top \"$id\" -eo pid | awk -v id=\"$id\" 'NR>1{print \"pid\", id, $1}'; done; "
    f"if [ -n \"$w\" ]; then echo {PMON_MARK}; nvidia-smi pmon -c 1 -s u; "
    f"echo {PMON_MARK}; fi; "
    "for f in $(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits); do "
    "echo \"free $f\"; done"
)
# The read's exit status stays the containers' and GPU's: a failed `docker ps`
# is a failed read, never "no containers".
MACHINE_SCRIPT = ("{ " + MACHINE_SCRIPT + "; }; rc=$?; "
                  "{ " + WORKERS_SCRIPT + "; } 2>/dev/null; exit $rc")


class AgentError(Exception):
    """Docker on the GPU machine could not be read or written."""


def valid_target(target):
    return target == "local" or bool(SSH_TARGET_RE.match(target or ""))


@dataclass
class Container:
    id: str
    image: str
    name: str
    running: bool
    paralon_type: str = ""
    config_image: str = ""     # the image NAME when `image` is a bare id
    paused: bool = False       # v0.11.0: `docker pause`d (the serve hold); not running

    @property
    def image_ref(self):
        """The image's name: Config.Image when `docker ps` showed a bare id."""
        return (self.config_image or self.image).lower()

    @property
    def is_agent(self):
        # A bare id that did not resolve (a read racing a removal, past
        # RESOLVE_MAX rows): the agent's own container name still tells.
        return AGENT_IMAGE in self.image_ref or (
            self.name == AGENT_NAME and bool(BARE_ID_RE.match(self.image_ref)))

    @property
    def is_paralon(self):
        return (self.image_ref.startswith(PARALON_IMAGE_PREFIX)
                or self.name.lower().startswith(PARALON_NAME_PREFIX)
                or bool(self.paralon_type))


@dataclass
class MachineState:
    """What runs on the GPU machine right now, read from the machine."""
    containers: list
    gpu_procs: object = None       # int, or None when nvidia-smi was unreadable
    gpu_mem_mib: object = None
    workers: object = None         # v0.11.0: workers.WorkerRead, None = not read

    def _idle(self, c, idle_images):
        return any(c.image_ref.startswith(i.lower()) for i in idle_images)

    def vast_running(self, idle_images=()):
        """Names of running Vast rental containers (C.<id>), not counting the
        host's own idle job (`idle_job_images`)."""
        return [c.name for c in self.containers if c.running
                and VAST_NAME_RE.match(c.name) and not self._idle(c, idle_images)]

    def idle_job_running(self, idle_images=()):
        return any(c.running and self._idle(c, idle_images) for c in self.containers)

    def idle_jobs(self, idle_images=()):
        """The host's own idle job containers running now (`idle_job_images`)."""
        return [c for c in self.containers if c.running and self._idle(c, idle_images)]

    def idle_jobs_paused(self, idle_images=()):
        """The host's idle job containers held by `docker pause` (v0.11.0)."""
        return [c for c in self.containers if c.paused and self._idle(c, idle_images)]

    def paralon_rentals(self):
        """Names of running Paralon RENTAL containers (label paralon.type=rental,
        which Paralon puts on a tenant's container and on nothing else)."""
        return [c.name for c in self.containers if c.running and c.paralon_type == RENTAL]

    def gpu_free(self, limit_mib, idle_images=()):
        """True: no compute process and memory near 0 (or only the host's idle
        job on it). False: busy. None: nvidia-smi unreadable."""
        if self.idle_job_running(idle_images):
            return True
        if self.gpu_procs is None or self.gpu_mem_mib is None:
            return None
        return self.gpu_procs == 0 and self.gpu_mem_mib <= limit_mib

    def gpu_text(self):
        if self.gpu_procs is None:
            return "GPU unreadable"
        return f"{self.gpu_procs} compute process(es), {self.gpu_mem_mib} MiB in use"


def parse_machine(text):
    ps, _sep, gpu = text.partition(GPU_MARK)
    gpu, sep, wtext = gpu.partition(WORKERS_MARK)
    workers = parse_workers(wtext) if sep else None
    procs = mem = None
    for line in gpu.splitlines():
        k, _, v = line.strip().partition(" ")
        if k in ("procs", "mem") and v.strip().isdigit():
            if k == "procs":
                procs = int(v)
            else:
                mem = int(v)
    if procs is None or mem is None:
        procs = mem = None
    return MachineState(parse_containers(ps), procs, mem, workers)


def _epoch(stamp):
    """Docker's StartedAt (RFC 3339, UTC, nanoseconds) -> epoch s; None if
    it does not parse (a container never started reads 0001-01-01)."""
    try:
        t = datetime.strptime(stamp.strip()[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    if t.year < 2000:
        return None
    return t.replace(tzinfo=timezone.utc).timestamp()


def parse_workers(text):
    """WORKERS_SCRIPT's output (after its mark) -> workers.WorkerRead."""
    from .workers import WorkerRead, parse_pmon
    out = WorkerRead()
    body, sep, rest = text.partition(PMON_MARK)
    pmon, _sep, tail = rest.partition(PMON_MARK)
    if sep:
        out.pmon = parse_pmon(pmon)
    for line in (body + "\n" + tail).splitlines():
        f = line.split()
        if len(f) == 2 and f[0] == "now" and f[1].isdigit():
            out.now = float(f[1])
        elif len(f) == 3 and f[0] == "started":
            t = _epoch(f[2])
            if t is not None:
                out.started[f[1]] = t
        elif len(f) == 3 and f[0] == "pid" and f[2].isdigit():
            out.pids.setdefault(f[1], []).append(int(f[2]))
        elif len(f) == 2 and f[0] == "free" and f[1].isdigit():
            out.free_mib.append(int(f[1]))
    return out


def parse_containers(text):
    """PS_SCRIPT's output: the `docker ps` rows, each bare-id row given the
    image name `docker inspect` resolved for it."""
    ps, _sep, img = text.partition(IMG_MARK)
    names = {}
    for line in img.splitlines():
        cid, _, ref = line.strip().partition(" ")
        if cid and ref.strip():
            names[cid] = ref.strip()
    out = parse_ps(ps)
    for c in out:
        if BARE_ID_RE.match(c.image.lower()) and c.id in names:
            c.config_image = names[c.id]
    return out


def label_value(text):
    """A label rendered by a Docker template: a missing one can read
    `<no value>` (Go's template for a nil map entry), which is no label."""
    text = (text or "").strip()
    return "" if text == "<no value>" else text


def parse_ps(text):
    out = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 4 or not parts[0].strip():
            continue
        out.append(Container(id=parts[0].strip(), image=parts[1].strip(),
                             name=parts[2].strip(),
                             running=parts[3].strip().lower() == "running",
                             paused=parts[3].strip().lower() == "paused",
                             paralon_type=label_value(parts[4] if len(parts) > 4
                                                      else "")))
    return out


def agent_of(containers):
    """The agent container: a running one if any, else the newest (docker ps
    lists newest first). None if the machine has no agent."""
    agents = [c for c in containers if c.is_agent]
    return next((c for c in agents if c.running), agents[0] if agents else None)


AGENT_CONTROLS = ("docker", "systemd", "none")
UNIT_RE = re.compile(r"^[A-Za-z0-9_.@:-]+$")   # a unit name, never an option
_USER_SYSTEMCTL = ("XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)} "
                   "systemctl --user")


class DockerControl:
    """The agent is a container (agent_of); stop / start it with docker."""
    managed = True

    def __init__(self, host):
        self.host = host

    def agent(self, containers):
        return agent_of(containers)

    def stop(self, agent):
        self.host.stop([agent.id])

    def start(self, agent):
        self.host.start(agent.id)


class SystemdControl:
    """The agent is a systemd --user unit on the machine (v0.8.0). Its state
    is the unit's, read with one `systemctl --user show`; a unit that is not
    loaded reads as no agent. XDG_RUNTIME_DIR is filled in for a service
    with no login session (`systemctl --user` needs it)."""
    managed = True

    def __init__(self, host, unit):
        if not UNIT_RE.match(unit or "") or unit.startswith("-"):
            raise ValueError(f"not a systemd unit name: {unit!r}")
        self.host, self.unit = host, unit

    def _systemctl(self, *args):
        return self.host.shell(" ".join((_USER_SYSTEMCTL,) + args + (
            "--", shlex.quote(self.unit))), f"systemctl --user {args[0]}")

    def agent(self, containers=None):
        props = dict(ln.partition("=")[::2] for ln in self._systemctl(
            "show", "-p", "LoadState", "-p", "ActiveState").splitlines())
        if props.get("LoadState") != "loaded":
            return None
        return Container(self.unit, f"systemd:{self.unit}", self.unit,
                         props.get("ActiveState") == "active")

    def stop(self, agent):
        self._systemctl("stop")

    def start(self, agent):
        self._systemctl("start")


class NoControl:
    """agent_control "none": the tool never stops or starts the agent (nor
    kills what it started), and never waits for it."""
    managed = False

    def agent(self, containers=None):
        return None


def agent_control(machine, docker):
    """The AgentControl for a config Machine; `docker` is target ->
    DockerHost (a fake in tests)."""
    kind = getattr(machine, "agent_control", "docker")
    if kind == "none" or not machine.paralon_agent:
        return NoControl()
    host = docker(machine.paralon_agent)
    if kind == "systemd":
        return SystemdControl(host, machine.paralon_agent_unit)
    return DockerControl(host)


def leftovers(containers):
    """Running Paralon containers other than the agent and a rental: its
    inference workers, model downloads, benchmarks."""
    return [c for c in containers if c.running and c.is_paralon
            and not c.is_agent and c.paralon_type != RENTAL
            and not VAST_NAME_RE.match(c.name)]      # never a Vast container


class DockerHost:
    def __init__(self, target, run=subprocess.run, timeout=60):
        if not valid_target(target):
            raise ValueError(f"not 'local' or user@host: {target!r}")
        self.target = target
        self._run = run
        self.timeout = timeout

    def _cmd(self, args):
        return self._remote("docker " + " ".join(shlex.quote(a) for a in args),
                            ["docker", *args])

    def _remote(self, shell, local_argv=None):
        if self.target == "local":
            return local_argv or ["sh", "-c", shell]
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                self.target, shell]

    def _exec(self, argv, what):
        try:
            res = self._run(argv, capture_output=True, text=True,
                            timeout=self.timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise AgentError(f"{self.target}: {exc}") from exc
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip().splitlines()
            raise AgentError(f"{self.target}: {what} exited "
                             f"{res.returncode}: {err[-1] if err else 'no output'}")
        return res.stdout

    def _docker(self, *args):
        return self._exec(self._cmd(list(args)), f"docker {args[0]}")

    def shell(self, script, what):
        """One shell line on the machine (sh -c, or the ssh command)."""
        return self._exec(self._remote(script), what)

    def pin_jupyter(self):
        """Pin Paralon's Jupyter image. Returns the script's lines: 'absent',
        'kept <id>' or 'pinned <id>', then any 'removed <old pin>'."""
        return [ln.strip() for ln in self._exec(self._remote(PIN_SCRIPT),
                                               "jupyter pin").splitlines() if ln.strip()]

    def refresh_jupyter(self):
        """Pull Paralon's Jupyter image at low priority. Returns its image id
        afterwards. Slow when the image changed (~9 GB): run off the pass."""
        try:
            res = self._run(self._remote(REFRESH_SCRIPT), capture_output=True,
                            text=True, timeout=REFRESH_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as exc:
            raise AgentError(f"{self.target}: {exc}") from exc
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip().splitlines()
            raise AgentError(f"{self.target}: jupyter refresh exited "
                             f"{res.returncode}: {err[-1] if err else 'no output'}")
        return res.stdout.strip()

    def containers(self):
        return parse_containers(self._exec(self._remote(PS_SCRIPT), "docker ps"))

    def machine_state(self):
        """Containers and GPU in one call (one ssh for a remote machine)."""
        return parse_machine(self._exec(self._remote(MACHINE_SCRIPT), "machine read"))

    def stop(self, ids):
        if ids:
            self._docker("stop", "-t", str(STOP_GRACE_S), *ids)

    def kill(self, ids, then=""):
        """The agent's leftovers (inference, model download, benchmark): no
        grace -- the inference worker ignores SIGTERM, so a stop would wait
        Docker's whole timeout while it holds the GPU's memory. `then`
        (v0.11.0, the serve hold): a shell line run on the machine after."""
        if ids and then:
            self._pause("kill", ids, then)
        elif ids:
            self._docker("kill", *ids)

    def start(self, cid):
        self._docker("start", cid)

    def logs_tail(self, cid, lines=50):
        """The last `lines` lines of a container's log (stdout and stderr)."""
        return self.shell(f"docker logs --tail {int(lines)} {shlex.quote(cid)} 2>&1",
                          "docker logs")

    def pause(self, ids, then=""):
        """v0.11.0 serve hold: freeze the host's idle job (`docker pause`:
        every process stopped at once, the container stays up), then run
        `then` (serve_revert_command) on the machine."""
        self._pause("pause", ids, then)

    def unpause(self, ids, then=""):
        """Release the serve hold, then run `then` (serve_restore_command)."""
        self._pause("unpause", ids, then)

    def _pause(self, verb, ids, then):
        if not ids:
            return
        line = "docker " + verb + " " + " ".join(shlex.quote(i) for i in ids)
        if then:
            # the command runs whatever the pause did; the pause's status is kept
            line = f"{line}; rc=$?; {{ {then} ; }} >/dev/null 2>&1; exit $rc"
        self.shell(line, f"docker {verb}")
