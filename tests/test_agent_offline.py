"""v0.11.0 behaviour 6: the Paralon agent container running is not the node
online. Running while the node reads offline for agent_offline_warn_s warns
once, naming "Invalid agent image" when the agent's log tail shows it. With
two agent containers, only the newest is ever started."""

import unittest

from vpdual.engine import Controller

from helpers import (FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config,
                     settle_agent_start)

TARGET = "user@gpu1"


class Offline(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]

    def ctl(self, v, p, d, **kw):
        cfg = make_config(self.state_path, "keep_vast_listed", agent=TARGET)
        for k, val in kw.items():
            setattr(cfg, k, val)
        c = Controller(cfg, v, p, self.store, clock=lambda: self.now[0], docker=d)
        c.set_mode("dual")
        return c

    def warnings(self, c):
        return [d["msg"] for d in c.mstate(c.cfg.machines[0])["decisions"]
                if "has read OFFLINE for" in d["msg"]]

    def run_offline(self, log="", secs=900, **kw):
        v, p, d = FakeVast(), FakeParalon(available=False), FakeDocker()
        p.nodes["node-1"]["online"] = False
        d.log_text = log
        c = self.ctl(v, p, d, **kw)
        for _ in range(secs // 60 + 1):
            c.poll()
            self.now[0] += 60
        return c, d

    def test_warns_once_naming_an_invalid_image(self):
        c, d = self.run_offline("2026-12-09 ERROR register: Invalid agent image\n")
        w = self.warnings(c)
        self.assertEqual(len(w), 1)
        self.assertIn('"Invalid agent image"', w[0])
        self.assertEqual(d.log_reads, 1)

    def test_plain_warning_without_the_log_line(self):
        c, _d = self.run_offline("connected\n")
        self.assertEqual(len(self.warnings(c)), 1)
        self.assertNotIn("Invalid", self.warnings(c)[0])

    def test_not_before_the_wait_and_zero_is_off(self):
        self.assertEqual(self.warnings(self.run_offline(secs=480)[0]), [])
        self.assertEqual(self.warnings(self.run_offline(agent_offline_warn_s=0)[0]), [])


class NewestAgent(TempDirMixin, unittest.TestCase):
    def test_only_the_newest_agent_container_is_started(self):
        now = [1000.0]
        v, p = FakeVast(), FakeParalon(available=False)
        d = FakeDocker(agent=False)
        # docker ps lists newest first
        d.add("new1", "ghcr.io/paraloncloud/agent:2.1", "paralon-agent", False)
        d.add("old1", "ghcr.io/paraloncloud/agent:1.9", "paralon-agent-old", False)
        cfg = make_config(self.state_path, "keep_vast_listed", agent=TARGET)
        c = Controller(cfg, v, p, self.store, clock=lambda: now[0], docker=d)
        c.set_mode("dual")
        st = c.mstate(cfg.machines[0])
        st["took_off"]["agent"] = True
        c.store.save(c.state)
        settle_agent_start(c, now)
        self.assertEqual([w for w in d.writes if w[0] == "start"], [("start", "new1")])


if __name__ == "__main__":
    unittest.main()
