"""v0.11.0 behaviour 4: under a Vast renter on a SPOT node, Paralon's pause
(PATCH available=false) makes its own agent stop its workers (~1.7 s, live
2026-12-09); the tool waits for that (spot_pause_wait_docker_s / _vm_s)
before stopping the agent, and kills only what is left at the deadline. An
on-demand node's pause does not stop a worker: killed at once, as before."""

import unittest

from vpdual.engine import Controller

from helpers import FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config

TARGET = "user@gpu1"
INFER = ("inf1", "ghcr.io/paraloncloud/z-image-turbo:1", "paralon-inference-z-image-turbo")
RENTER = ("c9", "pytorch/pytorch:2", "C.9001")


class AgentStopsOnPause(FakeDocker):
    """Paralon's agent stops its workers `after` machine reads into the wait."""

    def __init__(self, after=None):
        super().__init__()
        self.after, self.waits = after, 0

    def containers(self):
        self.waits += 1
        if self.after is not None and self.waits > self.after:
            for c in self.containers_:
                if c.id == "inf1":
                    c.running = False
        return super().containers()


class SpotPause(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]

    def ctl(self, v, p, d, **kw):
        cfg = make_config(self.state_path, "keep_vast_listed", agent=TARGET)
        for k, val in kw.items():
            setattr(cfg, k, val)

        def sleep(s):
            self.now[0] += s
        c = Controller(cfg, v, p, self.store, clock=lambda: self.now[0], docker=d,
                       sleep=sleep)
        c.set_mode("dual")
        return c

    def said(self, c):
        return " | ".join(msg for _, msg in c.pass_decisions)

    def run_renter(self, d, spot=True, docker_renter=True, **kw):
        v, p = FakeVast(running=1), FakeParalon(available=True, spot=spot)
        d.add(*INFER)
        if docker_renter:
            d.add(*RENTER)
        start = self.now[0]
        c = self.ctl(v, p, d, **kw)
        c.poll()
        return c, p, self.now[0] - start

    def test_the_pause_frees_the_card_no_kill(self):
        d = AgentStopsOnPause(after=3)
        c, p, took = self.run_renter(d)
        self.assertIn(("available", "node-1", False), p.writes)
        self.assertNotIn("kill", [w[0] for w in d.writes])
        self.assertEqual(d.writes, [("stop", ["agent1"])])        # the agent after
        self.assertIn("the card was freed by the pause, nothing killed", self.said(c))
        self.assertLess(took, 3)

    def test_deadline_then_kill(self):
        d = AgentStopsOnPause(after=None)
        c, _p, took = self.run_renter(d)
        self.assertEqual(d.writes, [("stop", ["agent1"]), ("kill", ["inf1"])])
        self.assertIn("did not stop paralon-inference-z-image-turbo within 20 s", self.said(c))
        self.assertGreaterEqual(took, 20)
        self.assertLess(took, 21)

    def test_a_vm_rental_waits_less(self):
        d = AgentStopsOnPause(after=None)
        c, _p, took = self.run_renter(d, docker_renter=False)
        self.assertIn("within 5 s", self.said(c))
        self.assertLess(took, 6)

    def test_on_demand_kills_at_once(self):
        d = AgentStopsOnPause(after=None)
        c, _p, took = self.run_renter(d, spot=False)
        self.assertEqual(d.writes, [("stop", ["agent1"]), ("kill", ["inf1"])])
        self.assertEqual(took, 0)

    def test_zero_turns_it_off(self):
        d = AgentStopsOnPause(after=None)
        _c, _p, took = self.run_renter(d, spot_pause_wait_docker_s=0)
        self.assertIn(("kill", ["inf1"]), d.writes)
        self.assertEqual(took, 0)


if __name__ == "__main__":
    unittest.main()
