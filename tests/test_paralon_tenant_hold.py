"""A Paralon container other than the agent and a rental (an inference
worker, a model download, a benchmark) is a tenant whatever Paralon's API
says: Vast is not relisted under it, nor within TENANT_SETTLE_S of the last
one (the fleet's W-459, 2026-12-06: Vast was relisted under a running
`paralon-inference-*` container, Vast's bandwidth test ran out of GPU memory
and Vast hid the machine). Reverses v0.5.0's "a side job never holds Vast"."""

import unittest

from vpdual.engine import TENANT_SETTLE_S, Controller

from helpers import FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config

TARGET = "user@gpu1"
RENTAL = ("r1", "ghcr.io/paraloncloud/jupyter:latest", "jupyter-abc", True, "rental")
INFER = ("inf1", "vllm/vllm-openai:latest", "paralon-inference-qwen3-3b")
PLAIN = ("m1", "me/miner:2", "my-miner")     # the host's plain Docker idle job


def lists(v):
    return [w for w in v.writes if w[0] == "list"]


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class TenantHold(TempDirMixin, unittest.TestCase):
    def ctl(self, v, p, d, agent=TARGET, idle=("me/miner",)):
        cfg = make_config(self.state_path, "unlist_vast", agent=agent)
        cfg.idle_job_images = list(idle)
        c = Controller(cfg, v, p, self.store, clock=self.clock, docker=d)
        c.set_mode("dual")
        return c

    def setUp(self):
        super().setUp()
        self.clock = Clock()

    def said(self, c):
        return " | ".join(msg for _, msg in c.pass_decisions)

    def after_rental(self, *extra, agent=TARGET):
        """Unlisted for a Paralon rental; the rental has ended (API and
        container) and `extra` containers run on the machine."""
        v, p, d = FakeVast(), FakeParalon(available=True, rented=True), FakeDocker()
        d.add(*RENTAL)
        c = self.ctl(v, p, d, agent=agent)
        c.poll()
        self.assertFalse(v.listed)
        p.rented = False
        d.containers_ = [x for x in d.containers_ if x.id != "r1"]
        for x in extra:
            d.add(*x)
        return c, v, p, d

    def test_leftover_running_holds_the_relist_with_a_reason(self):
        c, v, p, d = self.after_rental(INFER)
        for _ in range(3):
            self.clock.t += 600
            c.poll()
        self.assertEqual(lists(v), [])
        self.assertIn("hold: not relisting Vast yet -- a Paralon container runs on the "
                      "machine (paralon-inference-qwen3-3b): a tenant whatever Paralon's "
                      "API says", self.said(c))
        self.assertTrue(self.mstate()["took_off"]["vast"])
        self.assertEqual(self.mstate()["tenant_seen_at"], self.clock.t)
        self.assertNotIn(111, c.recovering)          # no 5 s passes for an hours-long hold

    def test_leftover_gone_relists_after_the_settle(self):
        c, v, p, d = self.after_rental(INFER)
        c.poll()
        d.containers_ = [x for x in d.containers_ if x.id != "inf1"]
        self.clock.t += 60
        c.poll()
        self.assertEqual(lists(v), [])
        self.assertIn("settling until 00:21:40Z", self.said(c))   # 1000 + 300 s
        self.clock.t = 1000 + TENANT_SETTLE_S - 1
        c.poll()
        self.assertEqual(lists(v), [])
        self.clock.t = 1000 + TENANT_SETTLE_S
        c.poll()
        self.assertEqual(len(lists(v)), 1)
        self.assertIsNone(self.mstate()["tenant_seen_at"])

    def test_the_settle_survives_a_restart(self):
        c, v, p, d = self.after_rental(INFER)
        c.poll()
        d.containers_ = [x for x in d.containers_ if x.id != "inf1"]
        self.clock.t += 100
        c2 = self.ctl(v, p, d)                         # a fresh process, same state file
        c2.poll()
        self.assertEqual(lists(v), [])
        self.assertIn("settling", self.said(c2))

    def test_a_clock_stepped_back_still_settles(self):
        c, v, p, d = self.after_rental(INFER)
        c.poll()
        d.containers_ = [x for x in d.containers_ if x.id != "inf1"]
        self.clock.t -= 3600
        c.poll()
        self.assertEqual(lists(v), [])
        self.assertEqual(self.mstate()["tenant_seen_at"], self.clock.t)
        self.clock.t += TENANT_SETTLE_S
        c.poll()
        self.assertEqual(len(lists(v)), 1)

    def test_unreadable_machine_holds(self):
        c, v, p, d = self.after_rental(INFER)
        d.fail_read = True
        self.clock.t += 3600
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
        self.assertEqual(lists(v), [])
        self.assertIn("not relisting Vast yet -- the machine is unreadable", self.said(c))

    def test_idle_job_not_started_beside_a_leftover(self):
        v, p, d = FakeVast(), FakeParalon(available=True, rented=True), FakeDocker()
        d.add(*RENTAL).add(*PLAIN)
        c = self.ctl(v, p, d)
        c.poll()                                      # the rental stops the idle job
        self.assertIn(("stop", ["m1"]), d.writes)
        p.rented = False
        d.containers_ = [x for x in d.containers_ if x.id != "r1"]
        d.add(*INFER)
        c.poll()
        self.assertNotIn(("start", "m1"), d.writes)
        self.assertIn("not starting the host's idle job yet -- a Paralon container runs",
                      self.said(c))

    def test_a_vast_renter_still_kills_the_leftover_at_once(self):
        c, v, p, d = self.after_rental(INFER)
        c.poll()
        v.running = 1
        c.poll()
        self.assertIn(("kill", ["inf1"]), d.writes)
        self.assertIn(("stop", ["agent1"]), d.writes)

    def test_the_agent_and_a_vast_container_are_not_tenants(self):
        c, v, p, d = self.after_rental(("v1", "me/miner:1", "C.777"))
        c.poll()                                      # agent1 runs, the idle job is C.777
        self.assertEqual(len(lists(v)), 1)

    def test_api_only_machine_is_unchanged(self):
        v, p = FakeVast(), FakeParalon(available=True, rented=True)
        c = self.ctl(v, p, FakeDocker(), agent="")
        c.poll()
        p.rented = False
        c.poll()
        self.assertEqual(len(lists(v)), 1)


if __name__ == "__main__":
    unittest.main()
