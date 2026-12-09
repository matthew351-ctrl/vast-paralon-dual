"""The serve watch (v0.11.0): hold the host's idle job within ~0.5 s of a
Paralon inference worker starting to serve.

A pass runs every minute; a Paralon request is served in seconds. While an
idle worker runs beside the host's idle job (workers.py, "relaxed"), one
watch per machine keeps ONE shell open on it (local, or one ssh) that prints
a reading about once a second: the running containers, each worker's
process ids, and `nvidia-smi pmon -c 1 -s u` (the worker's own GPU use --
the card's total is the idle job's 100 %). Each reading goes to
`Controller.worker_tick`, which freezes the idle job (`docker pause`, then
serve_revert_command) the moment a worker's own use reaches worker_busy_pct,
and wakes a pass (which unlists Vast). The release is the passes' job, once
every worker has been under it for worker_release_s.

The shell ends by itself once no worker runs; the next pass that sees a
worker beside the idle job starts a new one. It only reads; the pause is
the controller's.
"""

import logging
import shlex
import subprocess
import threading

from .agent import PMON_MARK, PS_FORMAT, parse_ps
from .workers import WorkerRead, parse_pmon

log = logging.getLogger("vpdual.serve")

TICK_MARK = "---tick---"
END_MARK = "---end---"
TICK_SLEEP_S = 0.2     # pmon itself takes ~1 s: a reading every ~1.2 s
WATCH_SCRIPT = (
    "while :; do w=; "
    f"docker ps --no-trunc --format {shlex.quote(PS_FORMAT)} || exit 1; "
    f"echo {PMON_MARK}; "
    "for id in $(docker ps -q --no-trunc --filter name=paralon-inference-); do w=1; "
    "docker top \"$id\" -eo pid | awk -v id=\"$id\" 'NR>1{print \"pid\", id, $1}'; done; "
    f"[ -n \"$w\" ] || {{ echo {END_MARK}; exit 0; }}; "
    f"echo {PMON_MARK}; nvidia-smi pmon -c 1 -s u 2>/dev/null; echo {TICK_MARK}; "
    f"sleep {TICK_SLEEP_S}; done"
)


def watch_cmd(target):
    if target == "local":
        return ["sh", "-c", WATCH_SCRIPT]
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", target, WATCH_SCRIPT]


def parse_tick(block):
    """One reading -> (containers, WorkerRead with pids and pmon)."""
    ps, _sep, rest = block.partition(PMON_MARK)
    pids, _sep, pmon = rest.partition(PMON_MARK)
    read = WorkerRead(pmon=parse_pmon(pmon))
    for line in pids.splitlines():
        f = line.split()
        if len(f) == 3 and f[0] == "pid" and f[2].isdigit():
            read.pids.setdefault(f[1], []).append(int(f[2]))
    return parse_ps(ps), read


def run_watch(target, on_tick, wake=None, popen=subprocess.Popen):
    """Read `target`'s stream until it ends; on_tick(containers, read) per
    reading, `wake.set()` when it returns True."""
    try:
        proc = popen(watch_cmd(target), stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, text=True)
    except OSError as exc:
        log.warning("serve watch on %s unavailable (%s); the passes hold", target, exc)
        return
    lines = []
    try:
        for line in proc.stdout:
            if line.strip() == END_MARK:
                break
            if line.strip() != TICK_MARK:
                lines.append(line)
                continue
            block, lines = "".join(lines), []
            try:
                if on_tick(*parse_tick(block)) and wake is not None:
                    wake.set()
            except Exception:                  # never kill the watch
                log.exception("serve watch on %s: a reading failed", target)
    finally:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
    log.info("serve watch on %s ended (no Paralon worker running)", target)


def start(target, on_tick, wake=None, popen=subprocess.Popen):
    t = threading.Thread(target=run_watch, args=(target, on_tick, wake, popen),
                         name=f"serve-watch-{target}", daemon=True)
    t.start()
    return t
