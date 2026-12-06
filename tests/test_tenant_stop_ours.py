"""STOP_OURS (the fleet's W-459, owner ruling 2026-12-07): the host's idle
job already running beside a Paralon tenant is stopped through the same
path as under a Paralon rental, and started again (only what this tool
stopped) once the tenant is gone and its 300 s settle is over."""

import unittest

from vpdual.engine import TENANT_SETTLE_S, Controller

from helpers import FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config

TARGET = "user@gpu1"
INFER = ("inf1", "vllm/vllm-openai:latest", "paralon-inference-qwen3-3b")
PLAIN = ("m1", "me/miner:2", "my-miner")      # the host's plain Docker idle job
JOB = ("j1", "me/miner:1", "C.777")           # the host's Vast default job
OTHER = ("o1", "someone/else:1", "unrelated")


class Base(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]

    def ctl(self, v, p, d):
        cfg = make_config(self.state_path, "keep_vast_listed", agent=TARGET)
        cfg.idle_job_images = ["me/miner"]
        c = Controller(cfg, v, p, self.store, clock=lambda: self.now[0], docker=d)
        c.set_mode("dual")
        return c

    def said(self, c):
        return " | ".join(msg for _, msg in c.pass_decisions)

    def passes(self, c, secs, step=60):
        for _ in range(int(secs // step)):
            self.now[0] += step
            c.poll()


class StopOurs(Base):
    def test_plain_idle_job_stopped_once_then_restarted_after_the_settle(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*PLAIN).add(*INFER)
        c = self.ctl(v, p, d)
        c.poll()
        self.assertEqual(d.writes, [("stop", ["m1"])])
        self.assertIn("Paralon container paralon-inference-qwen3-3b running (a tenant "
                      "whatever the API says): stop the host's idle job (container "
                      "my-miner)", self.said(c))
        self.assertEqual(self.mstate()["idle_job"],
                         [{"kind": "docker", "id": "m1", "name": "my-miner"}])
        self.passes(c, 600)
        self.assertEqual(d.writes, [("stop", ["m1"])])          # once
        self.assertIn("not starting the host's idle job yet -- a Paralon container runs",
                      self.said(c))
        d.containers_ = [x for x in d.containers_ if x.id != "inf1"]
        gone = self.now[0]
        self.passes(c, TENANT_SETTLE_S - 60)
        self.assertNotIn(("start", "m1"), d.writes)
        self.now[0] = gone + TENANT_SETTLE_S + 1
        c.poll()
        self.assertIn(("start", "m1"), d.writes)
        c.poll()
        self.assertEqual(self.mstate()["idle_job"], [])

    def test_vast_default_job_stopped_through_vast(self):
        v = FakeVast().add_job(777)
        p, d = FakeParalon(available=True), FakeDocker()
        d.add(*JOB).add(*INFER)
        c = self.ctl(v, p, d)
        c.poll()
        self.assertIn(("stop_instance", 777), v.writes)
        self.assertNotIn(("stop", ["j1"]), d.writes)            # never a docker stop

    def test_never_touches_another_container(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*OTHER).add(*INFER).add(*PLAIN)
        c = self.ctl(v, p, d)
        self.passes(c, 300)
        touched = {i for w in d.writes if w[0] in ("stop", "kill", "start")
                   for i in (w[1] if isinstance(w[1], list) else [w[1]])}
        self.assertEqual(touched, {"m1"})                       # not o1, inf1 or the agent

    def test_not_under_a_vast_renter(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.add(*PLAIN).add(*INFER)
        self.ctl(v, p, d).poll()
        self.assertNotIn(("stop", ["m1"]), d.writes)
        self.assertEqual(self.mstate()["idle_job"], [])

    def test_nothing_without_a_tenant(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*PLAIN)
        c = self.ctl(v, p, d)
        self.passes(c, 300)
        self.assertEqual(d.writes, [])


if __name__ == "__main__":
    unittest.main()
