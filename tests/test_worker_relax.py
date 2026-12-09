"""v0.11.0 behaviour 1: an IDLE Paralon inference worker is no tenant in dual
mode (the fleet's W-488 / W-497 idle relax, rebuilt): Vast stays listed and
the host's idle job runs beside it while the card keeps the free-memory
margin; a loading worker or pre-worker sidecar holds the idle job but never
unlists Vast, and a warm-up leaves no settle behind it."""

import os
import stat
import subprocess
import tempfile
import unittest

from vpdual.agent import MACHINE_SCRIPT, Container, parse_machine
from vpdual.config import Config
from vpdual.engine import RELAX_GRACE_PASSES, Controller
from vpdual.workers import WorkerRead, judge, parse_pmon

from helpers import FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config

TARGET = "user@gpu1"
INFER = ("inf1", "ghcr.io/paraloncloud/z-image-turbo:1", "paralon-inference-z-image-turbo")
SIDE = ("hf1", "ghcr.io/paraloncloud/hf-download:1", "paralon-hf-download-z")
PLAIN = ("m1", "me/miner:2", "my-miner")
UNLIST = ("unlist", 111)

PMON = """# gpu         pid   type     sm    mem    enc    dec    jpg    ofa    command
# Idx           #    C/G      %      %      %      %      %      %    name
    0       4242     C      3      1      -      -      -      -    python
    0       5151     C    100     40      -      -      -      -    miner
"""


def cfg(**kw):
    c = Config(machines=[])
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def read(age=600, util=3.0, free=6000, cid="inf1", now=10_000.0, pids=True):
    pmon = None if util is None else {4242: util, 5151: 100.0}
    return WorkerRead(now=now, started={cid: now - age} if age is not None else {},
                      pids={cid: [4242]} if pids else {}, pmon=pmon,
                      free_mib=[] if free is None else [free])


def c_(spec):
    return Container(spec[0], spec[1], spec[2], True)


class Pmon(unittest.TestCase):
    def test_columns_by_name_and_dash_reads_zero(self):
        self.assertEqual(parse_pmon(PMON), {4242: 3.0, 5151: 100.0})
        self.assertEqual(parse_pmon("# gpu pid type sm mem command\n0 7 C - - x\n"), {7: 0.0})

    def test_no_header_is_unread_empty_is_no_process(self):
        self.assertIsNone(parse_pmon("No devices were found"))
        self.assertEqual(parse_pmon("# gpu pid type sm mem command\n# Idx # C/G % % name\n"), {})


class MachineRead(unittest.TestCase):
    """The real MACHINE_SCRIPT under sh, docker / nvidia-smi / date faked."""

    def run_script(self, docker_ps_rc=0):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", d]))
        fakes = {
            "docker": f"""#!/bin/sh
case "$1" in
ps) if [ "$2" = "-a" ]; then [ {docker_ps_rc} = 0 ] || exit {docker_ps_rc}
    printf 'w1\\tz/img\\tparalon-inference-z\\trunning\\t\\n'; else echo w1; fi;;
inspect) echo "started w1 2026-12-09T01:00:00.123456789Z";;
top) printf 'PID\\n4242\\n';;
esac
""",
            "nvidia-smi": """#!/bin/sh
case "$*" in
*compute-apps*) echo 4242;;
*memory.used*) echo 20000;;
*memory.free*) echo 4100;;
*pmon*) printf '# gpu pid type sm mem command\\n0 4242 C 55 3 python\\n';;
esac
""",
            "date": "#!/bin/sh\necho 1796778600\n"}
        for name, body in fakes.items():
            path = os.path.join(d, name)
            with open(path, "w") as fh:
                fh.write(body)
            os.chmod(path, stat.S_IRWXU)
        return subprocess.run(["sh", "-c", MACHINE_SCRIPT], capture_output=True, text=True,
                              env={"PATH": d + ":/usr/bin:/bin"})

    def test_workers_section_parsed(self):
        res = self.run_script()
        self.assertEqual(res.returncode, 0)
        w = parse_machine(res.stdout).workers
        self.assertEqual(w.age("w1"), 600.0)
        self.assertEqual(w.pids, {"w1": [4242]})
        self.assertEqual(w.pmon, {4242: 55.0})
        self.assertEqual(w.free_one_gpu, 4100)

    def test_a_failed_docker_ps_is_still_a_failed_read(self):
        self.assertNotEqual(self.run_script(docker_ps_rc=3).returncode, 0)


class Judge(unittest.TestCase):
    S = cfg()

    def j(self, containers, r, busy=None, idle_running=True, now=10_000.0, **kw):
        return judge([c_(x) for x in containers], r, cfg(**kw) if kw else self.S, now=now,
                     last_busy=busy or {}, idle_running=idle_running)

    def test_idle_warm_worker_within_the_margin_is_relaxed(self):
        j = self.j([INFER], read())
        self.assertEqual(j.relaxed, [INFER[2]])
        self.assertEqual(j.unlists, [])
        self.assertEqual(j.holds_idle_job, [])
        self.assertEqual(j.vram, {"free_mib": 6000, "need_mib": 3000, "ok": True})

    def test_the_margin_and_the_idle_jobs_reserve(self):
        self.assertEqual(self.j([INFER], read(free=2999)).tenants, [INFER[2]])
        # idle job not running: 512 MiB more is kept for its start
        j = self.j([INFER], read(free=3300), idle_running=False)
        self.assertEqual(j.tenants, [INFER[2]])
        self.assertIn("512 MiB kept for the idle job", j.states[INFER[2]]["why"])
        self.assertEqual(self.j([INFER], read(free=3600), idle_running=False).relaxed,
                         [INFER[2]])
        self.assertEqual(self.j([INFER], read(free=1000), worker_free_vram_mib=800).relaxed,
                         [INFER[2]])

    def test_loading_worker_holds_the_job_but_never_unlists(self):
        j = self.j([INFER], read(age=60, free=100))
        self.assertEqual(j.loading, [INFER[2]])
        self.assertEqual(j.unlists, [])
        self.assertEqual(j.holds_idle_job, [INFER[2]])

    def test_sidecars(self):
        young = read(age=30, cid="hf1")
        self.assertEqual(self.j([SIDE], young).loading, [SIDE[2]])
        old = read(age=400, cid="hf1")
        self.assertEqual(self.j([SIDE], old).tenants, [SIDE[2]])
        both = read()
        both.started["hf1"] = both.now - 900
        self.assertEqual(self.j([INFER, SIDE], both).relaxed, [INFER[2], SIDE[2]])

    def test_unread_readings_hold(self):
        self.assertEqual(self.j([INFER], read(util=None)).tenants, [INFER[2]])
        self.assertEqual(self.j([INFER], read(free=None)).tenants, [INFER[2]])
        self.assertEqual(self.j([INFER], read(age=None)).tenants, [INFER[2]])
        self.assertEqual(self.j([INFER], None).tenants, [INFER[2]])
        two = read()
        two.free_mib = [9000, 9000]                   # which card is the worker's?
        self.assertEqual(self.j([INFER], two).tenants, [INFER[2]])

    def test_relax_off_is_0_10_0(self):
        self.assertEqual(self.j([INFER], read(), worker_relax=False).tenants, [INFER[2]])


class Engine(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]

    def ctl(self, v, p, d):
        c_ = make_config(self.state_path, "keep_vast_listed", agent=TARGET)
        c_.idle_job_images = ["me/miner"]
        c = Controller(c_, v, p, self.store, clock=lambda: self.now[0], docker=d)
        c.set_mode("dual")
        return c

    def said(self, c):
        return " | ".join(msg for _, msg in c.pass_decisions)

    def step(self, c, d, secs=60):
        self.now[0] += secs
        if d.workers is not None:
            d.workers.now += secs
        c.poll()

    def test_idle_worker_keeps_vast_listed_and_the_idle_job_running(self):
        v, p, d = FakeVast(), FakeParalon(), FakeDocker()
        d.add(*PLAIN).add(*INFER)
        d.workers = read()
        c = self.ctl(v, p, d)
        for _ in range(10):
            self.step(c, d)
        self.assertEqual(v.writes, [])
        self.assertEqual(d.writes, [])

    def test_loading_then_idle_holds_the_job_never_unlists_and_skips_the_settle(self):
        v, p, d = FakeVast(), FakeParalon(), FakeDocker()
        d.add(*PLAIN).add(*INFER)
        d.workers = read(age=10, free=20000)
        c = self.ctl(v, p, d)
        c.poll()
        self.assertEqual(d.writes, [("stop", ["m1"])])
        self.assertNotIn(UNLIST, v.writes)
        self.step(c, d, 120)
        self.assertEqual(d.writes, [("stop", ["m1"])])
        self.assertIn("still hold it", self.said(c))
        self.step(c, d, 120)                         # warm and idle: no 300 s settle
        self.assertEqual(d.writes, [("stop", ["m1"]), ("start", "m1")])
        self.assertEqual(v.writes, [])
        self.assertIsNone(self.mstate()["tenant_seen_at"])

    def test_short_margin_is_a_tenant_again(self):
        v, p, d = FakeVast(), FakeParalon(), FakeDocker()
        d.add(*PLAIN).add(*INFER)
        d.workers = read(free=1200)
        c = self.ctl(v, p, d)
        c.poll()
        self.assertIn(UNLIST, v.writes)
        self.assertIn("free GPU memory 1200 MiB < 3000 MiB", self.said(c))

    def test_an_unread_gpu_reading_is_ridden_out_then_holds(self):
        v, p, d = FakeVast(), FakeParalon(), FakeDocker()
        d.add(*PLAIN).add(*INFER)
        d.workers = read()
        c = self.ctl(v, p, d)
        c.poll()
        d.workers.pmon = None
        for _ in range(RELAX_GRACE_PASSES):
            self.step(c, d)
        self.assertEqual(v.writes, [])
        self.step(c, d)
        self.assertEqual(v.writes, [UNLIST])

    def test_a_relaxed_worker_does_not_hold_the_relist_after_a_rental(self):
        v, p, d = FakeVast(listed=False), FakeParalon(), FakeDocker()
        d.add(*INFER)
        d.workers = read()
        d.gpu_procs, d.gpu_mem_mib = 1, 18000          # the worker's own memory
        c = self.ctl(v, p, d)
        st = c.mstate(c.cfg.machines[0])
        st["took_off"]["vast"] = True
        st["saved_listing"] = {"price_gpu": 0.45, "price_min_bid": 0.35}
        c.store.save(c.state)
        c.poll()
        self.assertEqual([w[0] for w in v.writes], ["list"])


if __name__ == "__main__":
    unittest.main()
