"""v0.11.0 behaviour 2: a SERVING Paralon worker (its own GPU use at or over
worker_busy_pct) gets the card -- the host's idle job is held with docker
kill -- docker pause only as an opt-in, never a Vast default job, which
Vast destroys when left paused (the serve watch within ~0.5 s of its
reading; the pass as fallback),
its tune reverted first thing after (serve_revert_command), and Vast is
unlisted (owner ruling: protect Paralon's requests). Released once every
worker has been under it for worker_release_s; no extra 5-minute settle."""

import io
import threading
import unittest

from vpdual.agent import Container, parse_ps
from vpdual.engine import Controller
from vpdual.serve_watch import END_MARK, TICK_MARK, parse_tick, run_watch
from vpdual.workers import WorkerRead

from helpers import FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config

TARGET = "user@gpu1"
INFER = ("inf1", "ghcr.io/paraloncloud/z-image-turbo:1", "paralon-inference-z-image-turbo")
PLAIN = ("m1", "me/miner:2", "my-miner")
UNLIST = ("unlist", 111)


def read(util, age=900, free=6000, now=10_000.0):
    return WorkerRead(now=now, started={"inf1": now - age}, pids={"inf1": [4242]},
                      pmon=None if util is None else {4242: util, 5151: 100.0},
                      free_mib=[free])


class Base(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]

    def ctl(self, v, p, d, **kw):
        cfg = make_config(self.state_path, "keep_vast_listed", agent=TARGET)
        cfg.idle_job_images = ["me/miner"]
        for k, val in kw.items():
            setattr(cfg, k, val)
        c = Controller(cfg, v, p, self.store, clock=lambda: self.now[0], docker=d)
        c.set_mode("dual")
        return c

    def said(self, c):
        return " | ".join(msg for _, msg in c.pass_decisions)

    def step(self, c, d, secs=60):
        self.now[0] += secs
        d.workers.now += secs
        c.poll()

    def setup_machine(self, util=2.0):
        v, p, d = FakeVast(), FakeParalon(), FakeDocker()
        d.add(*PLAIN).add(*INFER)
        d.workers = read(util)
        return v, p, d


class PassHold(Base):
    def test_serving_kills_reverts_and_unlists_then_restarts_and_relists(self):
        v, p, d = self.setup_machine(util=55.0)
        c = self.ctl(v, p, d, serve_revert_command="sudo -n nvidia-smi -rgc")
        c.poll()
        self.assertEqual(d.writes, [("kill", ["m1"], "sudo -n nvidia-smi -rgc")])
        self.assertEqual(self.mstate()["idle_job"],
                         [{"kind": "docker", "id": "m1", "name": "my-miner"}])
        self.assertIn(UNLIST, v.writes)
        self.assertIn("serving: hold the host's idle job (my-miner) with docker kill, "
                      "then revert its tune", self.said(c))
        d.workers.pmon = {4242: 1.0}                 # done serving
        self.step(c, d, 120)                         # 120 s < release 180 s
        self.assertEqual([w[0] for w in d.writes], ["kill"])
        self.assertEqual([w[0] for w in v.writes], ["unlist"])
        self.step(c, d, 61)                          # past the release window
        self.assertEqual(d.writes[-1], ("start", "m1"))
        self.assertEqual([w[0] for w in v.writes], ["unlist", "list"])   # no 300 s settle
        self.assertIsNone(self.mstate()["tenant_seen_at"])

    def test_a_vast_default_job_is_killed_and_stopped_through_vast_never_paused(self):
        for hold in ("stop", "pause"):
            with self.subTest(hold=hold):
                v, p, d = FakeVast(), FakeParalon(), FakeDocker()
                v.add_job(777)
                d.add("j1", "me/miner:1", "C.777").add(*INFER)
                d.workers = read(70.0)
                self.ctl(v, p, d, serve_hold=hold).poll()
                self.assertEqual(d.writes, [("kill", ["j1"])])
                self.assertIn(("stop_instance", 777), v.writes)
                self.tearDown()
                self.setUp()

    def test_pause_is_opt_in_for_a_plain_container(self):
        v, p, d = self.setup_machine(util=55.0)
        c = self.ctl(v, p, d, serve_hold="pause", serve_restore_command="my-tune --apply")
        c.poll()
        self.assertEqual(d.writes, [("pause", ["m1"])])
        d.workers.pmon = {4242: 1.0}
        self.step(c, d, 181)
        self.assertEqual(d.writes[-1], ("unpause", ["m1"], "my-tune --apply"))

    def test_a_restart_leaves_no_paused_job_behind(self):
        v, p, d = self.setup_machine(util=2.0)
        d.get("m1").running, d.get("m1").paused = False, True
        c = self.ctl(v, p, d)
        c.poll()
        self.assertEqual(d.writes, [("unpause", ["m1"])])

    def test_never_beside_a_vast_renter(self):
        v, p, d = self.setup_machine(util=80.0)
        v.running = 1
        self.ctl(v, p, d).poll()
        self.assertNotIn(("kill", ["m1"]), d.writes)
        self.assertNotIn("pause", [w[0] for w in d.writes])

    def test_serve_hold_off_leaves_the_job_but_still_unlists(self):
        v, p, d = self.setup_machine(util=80.0)
        self.ctl(v, p, d, serve_hold="off").poll()
        self.assertEqual(d.writes, [])
        self.assertIn(UNLIST, v.writes)


class WatchHold(Base):
    def tick(self, c, util):
        cs = [Container(*PLAIN[:3], True), Container(*INFER[:3], True)]
        r = WorkerRead(pids={"inf1": [4242]}, pmon=None if util is None else {4242: util})
        return c.worker_tick(TARGET, cs, r)

    def test_a_busy_reading_pauses_at_once_and_asks_for_a_pass(self):
        v, p, d = self.setup_machine()
        c = self.ctl(v, p, d)
        self.assertFalse(self.tick(c, 4.0))
        self.assertEqual(d.writes, [])
        self.assertTrue(self.tick(c, 30.0))
        self.assertEqual(d.writes, [("kill", ["m1"])])
        self.assertEqual(self.mstate()["idle_job"][0]["id"], "m1")
        self.assertIn("[the serve watch]", self.mstate()["decisions"][-1]["msg"])
        self.assertTrue(c.bursting)
        # the next pass (its own pmon reads idle again) still counts it serving
        d.workers = read(3.0)
        c.poll()
        self.assertIn(UNLIST, v.writes)
        self.assertNotIn(("start", "m1"), d.writes)

    def test_unread_and_unarmed_do_nothing(self):
        v, p, d = self.setup_machine()
        c = self.ctl(v, p, d)
        self.assertFalse(self.tick(c, None))
        c.armed = False
        self.assertFalse(self.tick(c, 90.0))
        self.assertEqual(d.writes, [])

    def test_the_pass_starts_the_watch_while_a_worker_is_relaxed(self):
        v, p, d = self.setup_machine(util=2.0)
        c = self.ctl(v, p, d)
        started = []

        class T:
            alive = True

            def is_alive(self):
                return self.alive
        c.serve_watch = lambda t: started.append(t) or T()
        c.poll()
        c.poll()
        self.assertEqual(started, [TARGET])


class Stream(unittest.TestCase):
    BLOCK = ("m1\tme/miner:2\tmy-miner\trunning\t\n"
             "inf1\tz/img\tparalon-inference-z\trunning\t\n---pmon---\n"
             "pid inf1 4242\n---pmon---\n# gpu pid type sm mem command\n"
             "0 4242 C 61 2 python\n")

    def test_parse_tick(self):
        cs, r = parse_tick(self.BLOCK)
        self.assertEqual([c.name for c in cs], ["my-miner", "paralon-inference-z"])
        self.assertEqual(r.pids, {"inf1": [4242]})
        self.assertEqual(r.pmon, {4242: 61.0})

    def test_paused_state_parsed(self):
        c = parse_ps("m1\tme/miner:2\tmy-miner\tpaused\t\n")[0]
        self.assertFalse(c.running)
        self.assertTrue(c.paused)

    def test_run_watch_calls_per_tick_wakes_and_stops_at_the_end(self):
        got, wake = [], threading.Event()

        class P:
            def __init__(self, *a, **k):
                self.stdout = io.StringIO(Stream.BLOCK + TICK_MARK + "\n" + END_MARK + "\n")

            def kill(self):
                pass

            def wait(self, timeout=None):
                pass

        run_watch("local", lambda cs, r: got.append(r.pmon) or True, wake, popen=P)
        self.assertEqual(got, [{4242: 61.0}])
        self.assertTrue(wake.is_set())


if __name__ == "__main__":
    unittest.main()
