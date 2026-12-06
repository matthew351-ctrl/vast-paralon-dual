"""A Paralon tenant unlists Vast (the fleet's W-459 VAST_OFF, 07ea8392 /
f4b6bd3b; owner ruling 2026-12-07): a Paralon container other than the agent
and a rental running while Paralon shows no rental unlists a listed Vast
machine in dual mode, whatever on_paralon_rental says, never under a Vast
renter (running or stored) and never on an unreadable machine; the relist
owed comes after the 300 s settle."""

import unittest

from vpdual.engine import TENANT_SETTLE_S, Controller

from helpers import FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config

TARGET = "user@gpu1"
INFER = ("inf1", "vllm/vllm-openai:latest", "paralon-inference-qwen3-3b")
RENTAL = ("r1", "ghcr.io/paraloncloud/jupyter:latest", "jupyter-abc", True, "rental")
UNLIST = ("unlist", 111)


def lists(v):
    return [w for w in v.writes if w[0] == "list"]


class Base(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]

    def ctl(self, v, p, d, policy="keep_vast_listed", mode="dual"):
        cfg = make_config(self.state_path, policy, agent=TARGET)
        c = Controller(cfg, v, p, self.store, clock=lambda: self.now[0], docker=d)
        c.set_mode(mode)
        return c

    def said(self, c):
        return " | ".join(msg for _, msg in c.pass_decisions)

    def passes(self, c, secs, step=60):
        for _ in range(int(secs // step)):
            self.now[0] += step
            c.poll()


class TenantUnlistsVast(Base):
    def unlisted_once(self, policy):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        c = self.ctl(v, p, d, policy=policy)
        c.poll()
        self.assertEqual(v.writes, [UNLIST])
        self.assertIn("a tenant whatever the API says -- unlist Vast", self.said(c))
        st = self.mstate()
        self.assertTrue(st["took_off"]["vast"])
        self.assertEqual(st["saved_listing"]["price_gpu"], 0.45)
        self.passes(c, 600)                          # no repeat unlist each pass
        self.assertEqual(v.writes, [UNLIST])
        self.assertIn("hold: not relisting Vast yet -- a Paralon container runs",
                      self.said(c))

    def test_unlisted_once_with_keep_vast_listed(self):
        self.unlisted_once("keep_vast_listed")

    def test_unlisted_once_with_unlist_vast(self):
        self.unlisted_once("unlist_vast")

    def test_relisted_after_the_settle_on_its_saved_terms(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        c = self.ctl(v, p, d)
        c.poll()
        self.passes(c, 120)
        d.containers_ = [x for x in d.containers_ if x.id != "inf1"]
        gone = self.now[0]
        self.passes(c, TENANT_SETTLE_S - 60)
        self.assertEqual(lists(v), [])
        self.assertIn("settling until", self.said(c))
        self.now[0] = gone + TENANT_SETTLE_S + 1
        c.poll()
        self.assertEqual(len(lists(v)), 1)
        self.assertEqual(lists(v)[0][2]["price_gpu"], 0.45)
        c.poll()
        self.assertFalse(self.mstate()["took_off"]["vast"])

    def test_never_under_a_running_vast_renter(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.add(*INFER)
        self.ctl(v, p, d).poll()
        self.assertNotIn(UNLIST, v.writes)
        self.assertIn(("kill", ["inf1"]), d.writes)  # rule 1 instead

    def test_never_under_a_stored_instance(self):
        v, p, d = FakeVast(running=0, resident=1), FakeParalon(available=False), FakeDocker()
        d.add(*INFER)
        self.ctl(v, p, d).poll()
        self.assertNotIn(UNLIST, v.writes)

    def test_unreadable_machine_holds_with_no_write(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        d.fail_read = True
        c = self.ctl(v, p, d)
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
        self.assertEqual(v.writes, [])
        self.assertTrue(v.listed)

    def test_a_paralon_rental_keeps_its_own_policy(self):
        # keep_vast_listed: a rental (its sidecar beside it) leaves Vast listed
        v, p, d = FakeVast(), FakeParalon(available=False, rented=True), FakeDocker()
        d.add(*RENTAL).add(*INFER)
        self.ctl(v, p, d).poll()
        self.assertNotIn(UNLIST, v.writes)

    def test_only_in_dual_mode(self):
        v, p, d = FakeVast(), FakeParalon(available=False), FakeDocker()
        d.add(*INFER)
        self.ctl(v, p, d, mode="vast").poll()
        self.assertNotIn(UNLIST, v.writes)

    def test_the_agent_alone_is_no_tenant(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        self.ctl(v, p, d).poll()
        self.assertEqual(v.writes, [])


if __name__ == "__main__":
    unittest.main()
