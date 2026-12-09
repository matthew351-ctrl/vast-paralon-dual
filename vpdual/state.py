"""A small JSON state file, written atomically.

Per Vast machine it records the mode, which side THIS tool took off (and
whether it stopped the Paralon agent, or the host's idle job), and the
listing terms the Vast machine had just before the tool unlisted it, so a
restart never forgets to relist something (and never relists something it did
not unlist), and a relist restores the machine's own prices.

    {"machines": {"123": {"mode": "dual",
                          "took_off": {"vast": false, "paralon": false,
                                       "agent": false},
                          "saved_listing": null,
                          "idle_job": [],
                          "reclaim_sent_at": null,
                          "tenant_seen_at": null,
                          "decisions": [...]}}}
"""

import json
import logging
import math
import os
import tempfile

MODES = ("vast", "paralon", "dual")
MAX_DECISIONS = 30


def default_machine_state():
    return {
        "mode": None,
        # True = this tool took that side off and owes it a relist; "agent":
        # it stopped the Paralon agent and owes it a start.
        "took_off": {"vast": False, "paralon": False, "agent": False},
        # The Vast listing terms saved just before the tool unlisted it.
        "saved_listing": None,
        # The host's idle job(s) THIS tool stopped for a Paralon rental and
        # owes a start (v0.5.0): [{"kind": "vast", "id": <instance id>} or
        # {"kind": "docker", "id": <container id>}, each with a "name"]. Saved
        # before the stop; an entry goes only when a later read shows it back.
        "idle_job": [],
        "reclaim_sent_at": None,
        # v0.7.0: Vast relists sent with the side still down (`vastai list
        # machine` exits 0 on a refused listing), and when the next may go
        # once they are throttled. Cleared when the side is confirmed back.
        "relist_attempts": 0,
        "relist_next_at": None,
        # When a Paralon container other than the agent and a rental (an
        # inference worker, a model download, a benchmark) last ran on the
        # machine: Vast is not relisted while one runs, nor for
        # TENANT_SETTLE_S after (engine._tenant_block).
        "tenant_seen_at": None,
        # v0.11.0: when this tool last reset a grown Paralon worker (pause,
        # wait, resume): at most once per grown_worker_reset_every_s.
        "grown_reset_at": None,
        "decisions": [],
    }


def _clean(saved):
    st = default_machine_state()
    if not isinstance(saved, dict):
        return st
    if saved.get("mode") in MODES:
        st["mode"] = saved["mode"]
    took = saved.get("took_off") or {}
    st["took_off"] = {k: bool(took.get(k)) for k in ("vast", "paralon", "agent")}
    if isinstance(saved.get("saved_listing"), dict) and saved["saved_listing"]:
        st["saved_listing"] = dict(saved["saved_listing"])
    if isinstance(saved.get("idle_job"), list):
        st["idle_job"] = [dict(j) for j in saved["idle_job"]
                          if isinstance(j, dict) and j.get("kind") in ("vast", "docker")
                          and j.get("id") not in (None, "")]
    if isinstance(saved.get("reclaim_sent_at"), (int, float)):
        st["reclaim_sent_at"] = saved["reclaim_sent_at"]
    tries = saved.get("relist_attempts")
    if isinstance(tries, int) and not isinstance(tries, bool) and tries > 0:
        st["relist_attempts"] = tries
    for key in ("relist_next_at", "tenant_seen_at", "grown_reset_at"):
        if _finite(saved.get(key)):
            st[key] = saved[key]
    if isinstance(saved.get("decisions"), list):
        st["decisions"] = saved["decisions"][-MAX_DECISIONS:]
    return st


def _finite(value):
    """A real, finite number (a time): never a bool, NaN or infinity."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def owes_something(mstate):
    return any(mstate["took_off"].values()) or bool(mstate.get("idle_job"))


class StateStore:
    def __init__(self, path):
        self.path = path

    def load(self, machine_ids=()):
        ids = [str(i) for i in machine_ids]
        try:
            with open(self.path, encoding="utf-8") as fh:
                saved = json.load(fh)
        except FileNotFoundError:
            saved = {}
        if not isinstance(saved, dict):
            raise ValueError(f"state file {self.path} is not a JSON object")
        if "machines" not in saved and ("took_off" in saved or "mode" in saved):
            saved = self._migrate(saved, ids)
        machines = saved.get("machines") or {}
        if not isinstance(machines, dict):
            raise ValueError(f"state file {self.path}: bad \"machines\"")
        # Keep machines no longer in the config: an owed relist is not lost.
        state = {"machines": {k: _clean(v) for k, v in machines.items()}}
        for i in ids:
            state["machines"].setdefault(i, default_machine_state())
        return state

    def _migrate(self, old, ids):
        """Read a v0.1 single-machine state file."""
        st = _clean(old)
        if len(ids) == 1:
            return {"machines": {ids[0]: st}}
        logging.getLogger("vpdual").warning(
            "state file %s is from the single-machine version and the config "
            "now has %d machines: its mode is not carried over; run `mode ...`",
            self.path, len(ids))
        if owes_something(st):
            raise ValueError(
                f"state file {self.path} is from the single-machine version "
                f"and still owes a relist ({st['took_off']}), but the config "
                f"now has {len(ids)} machines. Relist by hand or run once "
                "with only the original machine in the config.")
        return {"machines": {}}

    def save(self, state):
        write_json_atomic(self.path, state, prefix=".state-")


def write_json_atomic(path, obj, prefix=".tmp-"):
    """Write `obj` as JSON to `path`: a temp file in the same directory,
    fsynced, then os.replace -- a reader never sees half a file. The state
    file and (v0.7.0) the `run` service's status snapshot both use it."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=prefix, dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    try:
        dfd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
