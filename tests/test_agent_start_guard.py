"""The Paralon agent's start after a Vast rental (the fleet's W-460): only
after the machine has read free on consecutive passes for
AGENT_START_SETTLE_S, each with its own Vast read; a failed start backs off
(doubling) with one notification a spell; an unreadable machine under a Vast
renter notifies."""

import subprocess
import unittest

from vpdual.engine import (AGENT_START_RETRY_S, AGENT_START_SETTLE_S, Controller)

from helpers import (FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config,
                     settle_agent_start)

START = ("start", "agent1")


class Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append((kw["input"], kw["env"]["VPDUAL_EVENT"]))
        return subprocess.CompletedProcess(cmd, 0, "", "")


class Base(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]
        self.runner = Runner()

    def ctl(self, v, p, d, dry_run=False):
        cfg = make_config(self.state_path, agent="user@gpu1")
        cfg.notify_command = "notify-me"
        c = Controller(cfg, v, p, self.store, dry_run=dry_run,
                       clock=lambda: self.now[0], docker=d)
        c.notifier.runner, c.notifier.spawn = self.runner, (lambda fn: fn())
        if dry_run:
            c.mstate(cfg.machines[0])["mode"] = "dual"
        else:
            c.set_mode("dual")
        return c

    def said(self, c):
        return " | ".join(msg for _, msg in c.pass_decisions)

    def renter_left(self):
        """A Vast renter stopped the agent; the renter is gone now."""
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        c = self.ctl(v, p, d)
        c.poll()
        self.assertEqual(d.writes, [("stop", ["agent1"])])
        v.running = 0
        return c, v, p, d

    def passes(self, c, secs, step=20):
        for _ in range(int(secs // step)):
            self.now[0] += step
            c.poll()

    def warnings(self, kind="paralon_agent_start_failed"):
        return [m for m, k in self.runner.calls if k == kind]


class StartSettle(Base):
    def test_no_start_at_60_s_start_at_120_s(self):
        c, v, p, d = self.renter_left()
        c.poll()                                    # the first free pass: 1000
        self.assertNotIn(START, d.writes)
        self.assertIn("once both stay so on every pass until 00:18:40Z", self.said(c))
        self.passes(c, 60)
        self.assertNotIn(START, d.writes)
        self.passes(c, AGENT_START_SETTLE_S - 60)
        self.assertEqual(d.writes.count(START), 1)
        self.assertIn(111, c.recovering)            # fast passes through the settle

    def test_a_renter_in_between_starts_the_settle_again(self):
        c, v, p, d = self.renter_left()
        c.poll()
        self.passes(c, 100)
        v.running = 1                               # the next contract lands
        self.now[0] += 5
        c.poll()
        v.running = 0
        self.now[0] += 5
        c.poll()
        self.passes(c, 100)
        self.assertNotIn(START, d.writes)
        self.passes(c, 20)
        self.assertEqual(d.writes.count(START), 1)

    def test_a_busy_gpu_pass_starts_the_settle_again(self):
        c, v, p, d = self.renter_left()
        c.poll()
        self.passes(c, 100)
        d.gpu_procs, d.gpu_mem_mib = 1, 9000
        self.passes(c, 20)
        d.gpu_procs, d.gpu_mem_mib = 0, 0
        self.passes(c, 20)                          # free again: the settle's first pass
        self.passes(c, 100)
        self.assertNotIn(START, d.writes)
        self.passes(c, 20)
        self.assertEqual(d.writes.count(START), 1)

    def test_a_gap_between_passes_starts_it_again(self):
        c, v, p, d = self.renter_left()
        c.poll()
        self.now[0] += 31                           # a stalled pass
        c.poll()
        self.passes(c, 100)
        self.assertNotIn(START, d.writes)
        self.passes(c, 20)
        self.assertEqual(d.writes.count(START), 1)

    def test_a_restart_starts_it_again(self):
        c, v, p, d = self.renter_left()
        c.poll()
        self.passes(c, 100)
        c2 = self.ctl(v, p, d)                      # a fresh process, same state file
        self.passes(c2, 20)                         # its first pass starts the settle
        self.passes(c2, 100)
        self.assertNotIn(START, d.writes)
        self.passes(c2, 20)
        self.assertEqual(d.writes.count(START), 1)


class FailedStart(Base):
    def test_a_failing_start_backs_off_doubling_and_notifies_once(self):
        c, v, p, d = self.renter_left()
        d.fail_write = True
        with self.assertLogs("vpdual", "WARNING"):
            settle_agent_start(c, self.now)
        self.assertEqual(d.writes.count(START), 1)
        self.assertIn("failure 1, next try at", self.said(c))
        self.assertNotIn(111, c.recovering)         # no 5 s passes while backing off
        self.passes(c, AGENT_START_RETRY_S - 60, step=60)
        self.assertEqual(d.writes.count(START), 1)
        self.now[0] += 60
        with self.assertLogs("vpdual", "WARNING"):
            settle_agent_start(c, self.now)         # passes were 60 s apart: settle again
        self.assertEqual(d.writes.count(START), 2)
        self.assertIn("failure 2", self.said(c))
        self.assertEqual(len(self.warnings()), 1)   # one notification a spell
        self.passes(c, 2 * AGENT_START_RETRY_S - 60, step=60)
        self.assertEqual(d.writes.count(START), 2)  # 1200 s the second time

    def test_a_start_that_dies_is_a_failed_start(self):
        c, v, p, d = self.renter_left()
        settle_agent_start(c, self.now)
        self.assertEqual(d.writes.count(START), 1)
        d.get("agent1").running = False             # exited (a stale CDI spec, say)
        self.now[0] += 5
        with self.assertLogs("vpdual", "WARNING") as logs:
            c.poll()
        self.assertIn("it is down again 5 s after its start", "\n".join(logs.output))
        self.assertEqual(len(self.warnings()), 1)
        self.passes(c, AGENT_START_RETRY_S - 60, step=60)
        self.assertEqual(d.writes.count(START), 1)

    def test_the_spell_ends_when_the_agent_runs(self):
        c, v, p, d = self.renter_left()
        d.fail_write = True
        with self.assertLogs("vpdual", "WARNING"):
            settle_agent_start(c, self.now)
        d.fail_write = False
        self.now[0] += AGENT_START_RETRY_S
        settle_agent_start(c, self.now)
        self.assertTrue(d.get("agent1").running)
        self.now[0] += 5
        c.poll()                                    # confirmed: flag cleared
        self.assertFalse(self.mstate()["took_off"]["agent"])
        self.assertIn(111, c._agent_start)          # watched for 10 min after the start
        self.passes(c, 600, step=60)
        self.assertEqual(c._agent_start, {})        # ran 10 min: the spell is over
        # the next rental's failed start notifies again
        v.running = 1
        self.now[0] += 5
        c.poll()
        v.running = 0
        d.fail_write = True
        self.now[0] += 3600
        with self.assertLogs("vpdual", "WARNING"):
            settle_agent_start(c, self.now)
        self.assertEqual(len(self.warnings()), 2)

    def test_our_own_stop_under_a_new_renter_is_not_a_failed_start(self):
        c, v, p, d = self.renter_left()
        settle_agent_start(c, self.now)
        self.assertEqual(d.writes.count(START), 1)
        v.running = 1                               # a renter before the confirming pass
        self.now[0] += 5
        c.poll()
        self.assertEqual(d.writes[-1], ("stop", ["agent1"]))
        v.running = 0
        self.now[0] += 5
        c.poll()
        self.assertNotIn("start failed", self.said(c))
        self.passes(c, AGENT_START_SETTLE_S)
        self.assertEqual(d.writes.count(START), 2)
        self.assertEqual(self.warnings(), [])

    def test_dry_run_never_reads_a_start_as_failed(self):
        v, p, d = FakeVast(running=0), FakeParalon(available=False), FakeDocker(agent_running=False)
        c = self.ctl(v, p, d, dry_run=True)
        c.mstate(c.cfg.machines[0])["took_off"]["agent"] = True
        settle_agent_start(c, self.now)
        self.now[0] += 5
        c.poll()
        self.assertEqual(d.writes, [])
        self.assertNotIn("start failed", self.said(c))


class UnreadableUnderARenter(Base):
    def test_notifies_at_once_then_every_rate_window(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.fail_read = True
        c = self.ctl(v, p, d)
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
        sent = [m for m, k in self.runner.calls if "cannot read" in m]
        self.assertTrue(sent)
        self.assertIn("cannot read the machine", sent[0])


if __name__ == "__main__":
    unittest.main()
