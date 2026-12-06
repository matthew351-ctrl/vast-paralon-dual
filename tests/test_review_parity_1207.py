"""Review of the W-459 / W-460 ports (2026-12-07): each confirmed scenario
of the reviewer's probes, as a regression test."""

import math
import subprocess
import unittest

from vpdual import notify
from vpdual.engine import (AGENT_START_BACKOFF_MAX_S, AGENT_START_RETRY_S,
                           RECLAIM_AGENT_WARN_S, RENTAL_ONLY_HOLD_S, TENANT_SETTLE_S,
                           Controller)
from vpdual.state import StateStore, _clean
from vpdual.status import pass_snapshot

from helpers import (FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config,
                     settle_agent_start)

SIDE = ("s1", "ghcr.io/paraloncloud/sidecar:1", "paralon-sidecar-abc")
VAST_C = ("c9", "renter/img:1", "C.999")       # a Vast renter's container

TARGET = "user@gpu1"
INFER = ("inf1", "vllm/vllm-openai:latest", "paralon-inference-qwen3-3b")
RENTAL = ("r1", "ghcr.io/paraloncloud/jupyter:latest", "jupyter-abc", True, "rental")
START = ("start", "agent1")


class Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append((kw["input"], kw["env"]["VPDUAL_EVENT"]))
        return subprocess.CompletedProcess(cmd, 0, "", "")


class SlowDocker(FakeDocker):
    """A machine read that takes `slow` seconds of the clock (an ssh hanging)."""
    slow = 0

    def machine_state(self):
        self.now[0] += self.slow
        return super().machine_state()


class Base(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]
        self.runner = Runner()

    def ctl(self, v, p, d, policy="unlist_vast", mode="dual", control="docker"):
        cfg = make_config(self.state_path, policy, agent=TARGET)
        cfg.machines[0].agent_control = control
        cfg.notify_command = "notify-me"
        c = Controller(cfg, v, p, self.store, clock=lambda: self.now[0], docker=d)
        c.notifier.runner, c.notifier.spawn = self.runner, (lambda fn: fn())
        c.set_mode(mode)
        return c

    def said(self, c):
        return " | ".join(msg for _, msg in c.pass_decisions)

    def passes(self, c, secs, step=20):
        for _ in range(int(secs // step)):
            self.now[0] += step
            c.poll()

    def sent(self, text):
        return [m for m, _k in self.runner.calls if text in m]


def lists(v):
    return [w for w in v.writes if w[0] == "list"]


class H1LeftoversKilledUnderARenterWhateverTheApi(Base):
    def test_stale_rented_api_does_not_shield_an_inference_worker(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False, rented=True), FakeDocker()
        d.add(*INFER)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.poll()
        self.assertEqual(d.writes, [("kill", ["inf1"])])       # the agent stays up
        self.assertIn("stays up until the Paralon rental ends", self.said(c))


class M1TenantSeenAtIsSaved(Base):
    def test_settle_holds_after_a_long_worker_in_mode_paralon(self):
        v, p, d = FakeVast(listed=True), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        c = self.ctl(v, p, d, mode="paralon")
        c.poll()                                     # mode paralon: Vast unlisted
        self.assertFalse(v.listed)
        self.passes(c, 1800, step=60)                # the worker runs half an hour
        d.containers_ = [x for x in d.containers_ if x.id != "inf1"]
        self.now[0] += 30
        c.set_mode("dual")
        c.poll()
        self.assertEqual(lists(v), [])
        self.assertIn("settling until", self.said(c))
        self.now[0] = 1000 + 1800 + TENANT_SETTLE_S
        c.poll()
        self.assertEqual(len(lists(v)), 1)

    def test_in_file_value_follows_the_worker(self):
        v, p, d = FakeVast(), FakeParalon(available=False, rented=True), FakeDocker()
        d.add(*RENTAL)
        c = self.ctl(v, p, d)
        c.poll()
        d.containers_ = [x for x in d.containers_ if x.id != "r1"]
        d.add(*INFER)
        seen = []
        for _ in range(10):
            self.passes(c, 30, step=30)
            seen.append(StateStore(self.state_path).load([111])["machines"]["111"]
                        ["tenant_seen_at"])
        # follows the worker, written at most once a minute (review L-d)
        self.assertTrue(all(0 <= t - s < 60 for t, s in
                            zip(range(1030, 1330, 30), seen)), seen)
        self.assertEqual(len(set(seen)), 5)


class M2SlowPassesDoNotBreakTheSettle(Base):
    def renter_left(self, d):
        v, p = FakeVast(running=1), FakeParalon(available=False)
        c = self.ctl(v, p, d)
        c.poll()
        v.running = 0
        return c

    def test_a_60_s_pass_with_5_s_between_passes_still_starts(self):
        d = SlowDocker()
        d.now = self.now
        c = self.renter_left(d)
        d.slow = 60
        for _ in range(4):
            self.now[0] += 5
            c.poll()
        self.assertEqual(d.writes.count(START), 1)

    def test_settle_never_completing_warns_once(self):
        d = FakeDocker()
        c = self.renter_left(d)
        for _ in range(60):                          # 31 s idle gaps: 31 min
            self.now[0] += 31
            c.poll()
        self.assertNotIn(START, d.writes)
        self.assertEqual(len(self.sent("still not started 10 min+")), 1)

    def test_gpu_never_free_warns_once(self):
        d = FakeDocker()
        c = self.renter_left(d)
        d.gpu_procs, d.gpu_mem_mib = 1, 20000
        self.passes(c, 1800, step=20)
        msgs = self.sent("still not started 10 min+")
        self.assertEqual(len(msgs), 1)
        self.assertIn("the GPU has not read free", msgs[0])


class M3NodeMissingRelistHolds(Base):
    def after_rental_node_gone(self, *extra):
        v, p, d = FakeVast(), FakeParalon(available=True, rented=True), FakeDocker()
        d.add(*RENTAL)
        c = self.ctl(v, p, d)
        c.poll()
        self.assertFalse(v.listed)
        d.containers_ = [x for x in d.containers_ if x.id != "r1"]
        for x in extra:
            d.add(*x)
        p.nodes.clear()
        return c, v, p, d

    def test_a_running_worker_holds(self):
        c, v, p, d = self.after_rental_node_gone(INFER)
        self.now[0] += 60
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
        self.assertEqual(lists(v), [])
        self.assertIn("not relisting Vast yet -- a Paralon container runs", self.said(c))
        d.containers_ = [x for x in d.containers_ if x.id != "inf1"]
        self.now[0] += TENANT_SETTLE_S
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
        self.assertEqual(len(lists(v)), 1)

    def test_an_unreadable_machine_holds(self):
        c, v, p, d = self.after_rental_node_gone()
        d.fail_read = True
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
        self.assertEqual(lists(v), [])
        self.assertIn("not relisting Vast yet -- the machine is unreadable", self.said(c))


class M4StoredInstanceIsARenterForTheAgent(Base):
    def test_agent_stopped_and_not_started_while_stored(self):
        v, p, d = FakeVast(running=0, resident=1), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        c = self.ctl(v, p, d)
        c.poll()
        self.assertEqual(d.writes, [("stop", ["agent1"]), ("kill", ["inf1"])])
        self.assertIn("stored instance(s) that can resume: stop the Paralon agent",
                      self.said(c))
        self.passes(c, 600, step=60)
        self.assertNotIn(START, d.writes)
        self.assertNotIn(111, c.recovering)          # no 5 s passes while stored
        v.resident = 0
        settle_agent_start(c, self.now)
        self.assertEqual(d.writes.count(START), 1)


class M5TenantHoldWarnsOnce(Base):
    def test_one_warning_after_10_min(self):
        v, p, d = FakeVast(), FakeParalon(available=True, rented=True), FakeDocker()
        d.add(*RENTAL)
        c = self.ctl(v, p, d)
        c.poll()
        p.rented = False
        p.available = False          # the node paused: nothing earns on either side
        d.containers_ = [x for x in d.containers_ if x.id != "r1"]
        d.add(*INFER)
        self.passes(c, 540, step=60)
        self.assertEqual(self.sent("Vast relist held"), [])
        self.passes(c, 3600, step=60)
        msgs = self.sent("Vast relist held for 10 min+")
        self.assertEqual(len(msgs), 1)               # once a hold, past the 10-min rate
        self.assertIn("paralon-inference-qwen3-3b", msgs[0])


class M6AStartThatDiesAfterARunningRead(Base):
    def test_counts_as_failed_and_is_retried(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        c = self.ctl(v, p, d)
        c.poll()
        v.running = 0
        settle_agent_start(c, self.now)
        self.now[0] += 5
        c.poll()                                     # reads running: flag cleared
        self.assertFalse(self.mstate()["took_off"]["agent"])
        d.get("agent1").running = False              # then it exits
        self.now[0] += 60
        with self.assertLogs("vpdual", "WARNING") as logs:
            c.poll()
        self.assertIn("down again 65 s after its start", "\n".join(logs.output))
        self.assertTrue(self.mstate()["took_off"]["agent"])     # owed again
        self.assertEqual(len(self.sent("start failed")), 1)
        self.now[0] += AGENT_START_RETRY_S
        settle_agent_start(c, self.now)
        self.assertEqual(d.writes.count(START), 2)

    def test_after_10_min_running_a_stop_is_not_ours(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        c = self.ctl(v, p, d)
        c.poll()
        v.running = 0
        settle_agent_start(c, self.now)
        self.passes(c, 660, step=60)
        d.get("agent1").running = False              # stopped by hand
        self.passes(c, 600, step=60)
        self.assertEqual(d.writes.count(START), 1)
        self.assertEqual(self.sent("start failed"), [])


class L1AFailedVastReadRestartsTheSettle(Base):
    def test_unreadable_vast_passes_are_not_free_passes(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        c = self.ctl(v, p, d)
        c.poll()
        v.running = 0
        c.poll()
        with self.assertLogs("vpdual", "WARNING"):
            for i in range(12):                      # every other read fails
                self.now[0] += 10
                v.fail_read = i % 2 == 0
                c.poll()
        self.assertNotIn(START, d.writes)
        v.fail_read = False
        settle_agent_start(c, self.now)
        self.assertEqual(d.writes.count(START), 1)


class L2StatusShowsTheRealSettle(Base):
    def test_next_pass_names_the_services_end_time(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        c = self.ctl(v, p, d)
        c.poll()
        v.running = 0
        c.poll()                                     # settle from 1000: until 00:18:40Z
        self.passes(c, 60)
        snap = pass_snapshot(c, c.cfg)
        msgs = " | ".join(x["msg"] for x in snap["next_pass"])
        self.assertIn("until 00:18:40Z", msgs)
        self.assertEqual(c._agent_free[111][0], 1000.0)          # the service untouched


class L3NotifyRepeatAndBackoffCap(Base):
    def test_unreadable_machine_under_a_renter_repeats_each_rate_window(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.fail_read = True
        c = self.ctl(v, p, d)
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
            self.passes(c, notify.RATE_S - 60, step=60)
        self.assertEqual(len(self.sent("cannot read the machine")), 1)
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 60, step=60)
        self.assertEqual(len(self.sent("cannot read the machine")), 2)

    def test_back_off_doubles_to_6_h(self):
        c = self.ctl(FakeVast(), FakeParalon(), FakeDocker())
        spell = {"at": None, "fails": 0, "next": None, "told": False}
        waits = []
        with self.assertLogs("vpdual", "WARNING"):
            for _ in range(8):
                c._agent_start_failed(c.cfg.machines[0], spell, 0.0, "x")
                waits.append(spell["next"])
        self.assertEqual(waits[:3], [AGENT_START_RETRY_S, 2 * AGENT_START_RETRY_S,
                                     4 * AGENT_START_RETRY_S])
        self.assertEqual(waits[-1], AGENT_START_BACKOFF_MAX_S)
        self.assertEqual(max(waits), AGENT_START_BACKOFF_MAX_S)


class L4StateRejectsNonFiniteTimes(unittest.TestCase):
    def test_nan_and_inf_dropped(self):
        for bad in (math.nan, math.inf, -math.inf, True):
            st = _clean({"tenant_seen_at": bad, "relist_next_at": bad})
            self.assertIsNone(st["tenant_seen_at"])
            self.assertIsNone(st["relist_next_at"])
        st = _clean({"tenant_seen_at": 1234.5, "relist_next_at": 99})
        self.assertEqual((st["tenant_seen_at"], st["relist_next_at"]), (1234.5, 99))


class L5AgentControlNoneStillKillsLeftovers(Base):
    def test_leftovers_killed_agent_untouched(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.add(*INFER)
        c = self.ctl(v, p, d, control="none")
        c.poll()
        self.assertEqual(d.writes, [("kill", ["inf1"])])
        self.assertFalse(self.mstate()["took_off"]["agent"])


# -- re-review (PASS WITH FIXES), probe4 ------------------------------------
class MAStoredOnlyBesideALiveParalonRental(Base):
    def test_rental_sidecar_and_agent_left_alone(self):
        v = FakeVast(running=0, resident=1)
        p, d = FakeParalon(available=False, rented=True), FakeDocker()
        d.add(*RENTAL).add(*SIDE)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        with self.assertLogs("vpdual", "WARNING"):          # rented + stored: warns
            self.passes(c, 180, step=60)
        self.assertEqual(d.writes, [])
        self.assertIn("stays up until the Paralon rental ends", self.said(c))

    def test_api_lag_rental_container_keeps_the_agent_up(self):
        v = FakeVast(running=0, resident=1)
        p, d = FakeParalon(available=False), FakeDocker()   # API: not rented yet
        d.add(*RENTAL).add(*SIDE)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.poll()
        self.assertEqual(d.writes, [])

    def test_stored_only_without_a_rental_still_stops_and_kills(self):
        v = FakeVast(running=0, resident=1)
        p, d = FakeParalon(available=False), FakeDocker()
        d.add(*SIDE)
        self.ctl(v, p, d).poll()
        self.assertEqual(d.writes, [("stop", ["agent1"]), ("kill", ["s1"])])

    def test_a_running_renter_still_kills_beside_a_rental(self):
        v = FakeVast(running=1)
        p, d = FakeParalon(available=False, rented=True), FakeDocker()
        d.add(*RENTAL).add(*SIDE)
        self.ctl(v, p, d, policy="keep_vast_listed").poll()
        self.assertEqual(d.writes, [("kill", ["s1"])])      # the agent stays up


class MBNodeMissingUsesTheFullHandBack(Base):
    def unlisted_then_node_gone(self):
        v, p, d = FakeVast(), FakeParalon(available=True, rented=True), FakeDocker()
        d.add(*RENTAL)
        c = self.ctl(v, p, d)
        c.poll()
        self.assertFalse(v.listed)
        p.nodes.clear()
        self.now[0] += 60
        return c, v, p, d

    def test_a_rental_container_holds(self):
        c, v, p, d = self.unlisted_then_node_gone()
        with self.assertLogs("vpdual", "WARNING") as logs:
            c.poll()
        self.assertEqual(lists(v), [])
        self.assertIn("rental's container is still running", self.said(c))
        self.assertNotIn("relisting the Vast machine", "\n".join(logs.output))   # L-c

    def test_a_busy_gpu_holds_then_relists(self):
        c, v, p, d = self.unlisted_then_node_gone()
        d.containers_ = [x for x in d.containers_ if x.id != "r1"]
        d.gpu_procs, d.gpu_mem_mib = 1, 20000
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
        self.assertEqual(lists(v), [])
        self.assertIn("GPU is not free", self.said(c))
        d.gpu_procs, d.gpu_mem_mib = 0, 0
        self.now[0] += 60
        with self.assertLogs("vpdual", "WARNING") as logs:
            c.poll()
        self.assertEqual(len(lists(v)), 1)
        self.assertIn("relisting the Vast machine", "\n".join(logs.output))

    def test_tenant_hold_warns_after_10_min_here_too(self):
        c, v, p, d = self.unlisted_then_node_gone()
        d.containers_ = [x for x in d.containers_ if x.id != "r1"]
        d.add(*INFER)
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 900, step=60)
        self.assertEqual(lists(v), [])
        self.assertEqual(len(self.sent("Vast relist held for 10 min+")), 1)


class LaAtLeastThreeFreePasses(Base):
    def test_two_slow_free_passes_130_s_apart_do_not_start(self):
        d = SlowDocker()
        d.now = self.now
        v, p = FakeVast(running=1), FakeParalon(available=False)
        c = self.ctl(v, p, d)
        c.poll()
        v.running = 0
        d.slow = 125
        c.poll()                                     # free pass 1
        self.now[0] += 5
        c.poll()                                     # free pass 2, 130 s later
        self.assertNotIn(START, d.writes)
        self.assertIn("(at least 3 passes)", self.said(c))
        self.now[0] += 5
        c.poll()                                     # the third
        self.assertEqual(d.writes.count(START), 1)


# -- final check (probe5) ------------------------------------------------------
class Rule1RunsWhenAnApiReadFails(Base):
    """Rule 1's machine half (stop the agent, kill its containers) needs no
    API: a pass that cannot read Vast or Paralon, or cannot find the node,
    still runs it for a renter it can see. A gap since before bfda4b8."""

    def setup_listed(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.poll()
        self.assertEqual(d.writes, [])
        return c, v, p, d

    def outage(self, c):
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 300, step=60)

    def test_paralon_unreadable_with_a_renter(self):
        c, v, p, d = self.setup_listed()
        d.add(*VAST_C)
        v.running = 1
        p.fail_read = True
        self.outage(c)
        self.assertEqual(d.writes, [("stop", ["agent1"]), ("kill", ["inf1"])])
        self.assertEqual(p.writes, [])               # no API write: the API is down
        self.assertTrue(self.mstate()["took_off"]["agent"])

    def test_paralon_unreadable_vast_count_alone(self):
        c, v, p, d = self.setup_listed()
        v.running = 1                                # pulling: no container yet
        p.fail_read = True
        self.outage(c)
        self.assertEqual(d.writes, [("stop", ["agent1"]), ("kill", ["inf1"])])

    def test_vast_unreadable_with_a_renter_container(self):
        c, v, p, d = self.setup_listed()
        d.add(*VAST_C)
        v.fail_read = True
        self.outage(c)
        self.assertEqual(d.writes, [("stop", ["agent1"]), ("kill", ["inf1"])])

    def test_vast_unreadable_and_no_renter_touches_nothing(self):
        c, v, p, d = self.setup_listed()
        v.fail_read = True
        self.outage(c)
        self.assertEqual(d.writes, [])

    def test_node_missing_with_a_renter(self):
        c, v, p, d = self.setup_listed()
        d.add(*VAST_C)
        v.running = 1
        p.nodes.clear()
        self.outage(c)
        self.assertEqual(d.writes, [("stop", ["agent1"]), ("kill", ["inf1"])])
        self.assertEqual(p.writes, [])


class TenantSettleFromTheLastSighting(Base):
    def test_full_settle_with_the_once_a_minute_save(self):
        v, p, d = FakeVast(), FakeParalon(available=False, rented=True), FakeDocker()
        d.add(*RENTAL)
        c = self.ctl(v, p, d)
        c.poll()
        p.rented = False
        d.containers_ = [x for x in d.containers_ if x.id != "r1"]
        d.add(*INFER)
        self.passes(c, 300, step=30)                 # last sighting 1300
        last = self.now[0]
        d.containers_ = [x for x in d.containers_ if x.id != "inf1"]
        self.passes(c, 30, step=30)
        on_disk = StateStore(self.state_path).load([111])["machines"]["111"]
        self.assertEqual(on_disk["tenant_seen_at"], last)
        self.now[0] = last + TENANT_SETTLE_S - 1
        c.poll()
        self.assertEqual(lists(v), [])
        self.now[0] = last + TENANT_SETTLE_S
        c.poll()
        self.assertEqual(len(lists(v)), 1)


class RentalContainerAloneIsCapped(Base):
    def test_orphan_rental_container_stops_the_agent_after_3_min(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.add(*RENTAL).add(*VAST_C)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.poll()
        self.passes(c, RENTAL_ONLY_HOLD_S - 20, step=20)
        self.assertEqual(d.writes, [])               # the API may still be lagging
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 20)
        self.assertEqual(d.writes, [("stop", ["agent1"])])
        self.passes(c, 600, step=60)
        self.assertEqual(len(self.sent("orphaned rental container")), 1)
        self.assertNotIn("r1", [i for w in d.writes for i in w[1]])   # never touched

    def test_api_rented_is_not_capped(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False, rented=True), FakeDocker()
        d.add(*RENTAL).add(*VAST_C)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        self.passes(c, 600, step=60)
        self.assertEqual(d.writes, [])
        self.assertEqual(self.sent("orphaned"), [])


class RentalCapIgnoresAnOutage(Base):
    """probe6: a Paralon outage is not "no rental on the API" -- it never
    stops the agent of a live rental mid-reclaim."""

    def live_rental_with_a_renter(self):
        v, p, d = FakeVast(), FakeParalon(available=False, rented=True), FakeDocker()
        d.add(*RENTAL)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.poll()
        d.add(*VAST_C)
        v.running = 1
        self.now[0] += 5
        c.poll()
        self.assertIn(("reclaim", "node-1"), p.writes)
        return c, v, p, d

    def test_paralon_outage_keeps_the_agent_up(self):
        c, v, p, d = self.live_rental_with_a_renter()
        p.fail_read = True
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 240, step=30)
        p.fail_read = False
        self.passes(c, 300, step=30)
        self.assertEqual(d.writes, [])
        self.assertTrue(d.get("agent1").running)
        self.assertEqual(self.sent("orphaned"), [])

    def test_only_api_read_passes_count_toward_the_cap(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.add(*RENTAL).add(*VAST_C)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.poll()
        self.passes(c, 120)                          # 120 s counted (API: no rental)
        p.fail_read = True
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 300, step=30)             # the outage: not counted
        p.fail_read = False
        self.passes(c, 40)                           # a gap, then 20 s counted
        self.assertEqual(d.writes, [])
        self.passes(c, 40)                           # 140 + 40 = 180 s
        self.assertEqual(d.writes, [("stop", ["agent1"])])


class NodeMissingReadsTheMachineOnce(Base):
    def test_unreadable_machine_is_not_read_twice(self):
        v, p, d = FakeVast(), FakeParalon(available=True, rented=True), FakeDocker()
        d.add(*RENTAL)
        c = self.ctl(v, p, d)
        c.poll()
        p.nodes.clear()
        d.fail_read = True
        before = d.machine_reads
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
        self.assertEqual(d.machine_reads - before, 1)
        self.assertEqual(lists(v), [])


# -- last check (probe7) --------------------------------------------------------
class OrphanLagThenTheApiReadsRented(Base):
    """(ii): the cap stopped the agent while the API lagged; the API then
    reads the node rented beside the Vast renter -- the agent this tool
    stopped is started ONCE to run the reclaim."""

    def capped(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.add(*RENTAL).add(*VAST_C)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.poll()
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 240, step=30)
        self.assertEqual(d.writes, [("stop", ["agent1"])])
        return c, v, p, d

    def test_started_once_for_the_reclaim_and_warns_if_it_lingers(self):
        c, v, p, d = self.capped()
        p.rented = True
        self.now[0] += 30
        c.poll()
        self.assertIn(("reclaim", "node-1"), p.writes)
        self.assertEqual(d.writes[-1], ("start", "agent1"))
        self.assertIn("once, to run the reclaim", self.said(c))
        d.add(*SIDE)                                 # the agent's own container
        self.now[0] += 30
        c.poll()
        self.assertEqual(d.writes[-1], ("kill", ["s1"]))   # still killed
        self.assertIn("stays up until the Paralon rental ends", self.said(c))
        d.get("agent1").running = False              # down again: no second start
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, RECLAIM_AGENT_WARN_S, step=30)
        self.assertEqual(d.writes.count(START), 1)
        self.assertEqual(len(self.sent("still on the API")), 1)
        p.rented = False                             # the rental ends: a new one may start it
        d.containers_ = [x for x in d.containers_ if x.id != "r1"]
        d.get("agent1").running = True
        self.now[0] += 30
        c.poll()
        self.assertEqual(d.writes[-1], ("stop", ["agent1"]))   # stopped beside the renter

    def test_a_failed_start_warns(self):
        c, v, p, d = self.capped()
        p.rented = True
        d.fail_write = True
        self.now[0] += 30
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
        self.assertEqual(len(self.sent("start for the reclaim failed")), 1)
        d.fail_write = False
        self.passes(c, 120, step=30)
        self.assertEqual(d.writes.count(START), 1)            # once per rental

    def test_not_for_an_agent_this_tool_did_not_stop(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False, rented=True), \
            FakeDocker(agent_running=False)
        d.add(*RENTAL).add(*VAST_C)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        self.passes(c, 120, step=30)
        self.assertNotIn(START, d.writes)


class NoReclaimStartWithoutARentalContainer(Base):
    """probe8: the API's "rented" with no rental container on the machine is
    an error (the node reads offline because the agent is stopped): no start
    for the reclaim, and a flipping API makes nothing flap."""

    def test_no_container_no_start_and_no_flap(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.add(*VAST_C)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.poll()
        self.assertEqual(d.writes, [("stop", ["agent1"])])
        p.rented = True
        self.passes(c, 120, step=30)
        self.assertNotIn(START, d.writes)
        for i in range(6):                           # the API flips
            p.rented = i % 2 == 0
            self.now[0] += 30
            c.poll()
        self.assertEqual(d.writes, [("stop", ["agent1"])])
        self.assertFalse(d.get("agent1").running)


class OrphanVerdictBelongsToItsContainer(Base):
    def test_a_new_rental_container_is_not_inherited(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.add(*RENTAL).add(*VAST_C)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.poll()
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 240, step=30)
        self.assertEqual(d.writes, [("stop", ["agent1"])])
        p.fail_read = True                           # (i) as built: still an orphan
        d.get("agent1").running = True
        self.now[0] += 30
        with self.assertLogs("vpdual", "WARNING"):
            c.poll()
        self.assertEqual(d.writes.count(("stop", ["agent1"])), 2)
        p.fail_read = False
        d.containers_ = [x for x in d.containers_ if x.id != "r1"]
        d.add("r2", "ghcr.io/paraloncloud/jupyter:latest", "jupyter-def", True, "rental")
        d.get("agent1").running = True
        self.passes(c, RENTAL_ONLY_HOLD_S - 30, step=30)
        self.assertEqual(d.writes.count(("stop", ["agent1"])), 2)   # a fresh 3 min


class ApiReadingOnVastOutages(Base):
    def orphan(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker()
        d.add(*RENTAL).add(*VAST_C)
        return v, p, d

    def test_machine_missing_from_vasts_read_uses_this_passs_node(self):
        v, p, d = self.orphan()
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        del v.machines[111]
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 240, step=30)
        self.assertEqual(d.writes, [("stop", ["agent1"])])   # the API read: no rental

    def test_whole_vast_read_failing_uses_a_fresh_cached_node(self):
        v, p, d = self.orphan()
        p.nodes_age = lambda: 30.0
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        v.fail_read = True
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 240, step=30)
        self.assertEqual(d.writes, [("stop", ["agent1"])])

    def test_a_stale_cached_node_is_an_unknown_api(self):
        v, p, d = self.orphan()
        p.nodes_age = lambda: 600.0
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        v.fail_read = True
        with self.assertLogs("vpdual", "WARNING"):
            self.passes(c, 600, step=30)
        self.assertEqual(d.writes, [])


if __name__ == "__main__":
    unittest.main()


# --- probe9 (review of 44506af / 26ea68f) ----------------------------------
BARE = "sha256:" + "ab" * 32
PLAIN_JOB = ("m1", "me/miner:2", "my-miner")


class BareIdAgentIsNotATenant(Base):
    """MED 1: the agent whose image tag moved shows a bare id in `docker ps`:
    still the agent -- never a tenant, still STOPPED under a renter."""

    def test_alone_it_unlists_nothing_and_stops_no_idle_job(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker(agent=False)
        d.add("agent1", BARE, "paralon-agent", True)
        d.add(*PLAIN_JOB)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.cfg.idle_job_images = ["me/miner"]
        self.passes(c, 180, step=60)
        self.assertEqual(v.writes, [])
        self.assertEqual(d.writes, [])
        self.assertNotIn("tenant", self.said(c))

    def test_stopped_under_a_vast_renter_as_the_agent(self):
        v, p, d = FakeVast(running=1), FakeParalon(available=False), FakeDocker(agent=False)
        d.add("agent1", BARE, "paralon-agent", True)
        c = self.ctl(v, p, d)
        c.poll()
        self.assertEqual(d.writes, [("stop", ["agent1"])])     # a stop, not a kill

    def test_resolved_by_config_image_whatever_its_name(self):
        from vpdual.agent import IMG_MARK, agent_of, leftovers, parse_containers
        text = (f"a1\t{BARE}\tagent-renamed\trunning\t\n"
                "i1\t0123456789ab\tparalon-inference-x\trunning\tinference\n"
                "j1\t" + "cd" * 32 + "\tmy-miner\trunning\t\n"
                f"{IMG_MARK}\n"
                "a1 ghcr.io/paraloncloud/agent:latest\n"
                "j1 me/miner:2\n")
        cs = parse_containers(text)
        self.assertEqual(agent_of(cs).id, "a1")
        self.assertEqual([c.id for c in leftovers(cs)], ["i1"])   # unresolved: its name
        from vpdual.agent import MachineState
        self.assertEqual([c.id for c in MachineState(cs).idle_jobs(["me/miner"])], ["j1"])
        # a bare id under another name, unresolved: not the agent
        self.assertIsNone(agent_of(parse_containers(f"x1\t{BARE}\tsomething\trunning\t\n")))

    def test_the_machine_read_runs_one_inspect_only_for_bare_ids(self):
        import os
        import shutil
        import stat
        from vpdual.agent import DockerHost
        if shutil.which("sh") is None:
            self.skipTest("no sh")
        bindir = os.path.join(self.tmp, "bin")
        os.mkdir(bindir)
        log = os.path.join(self.tmp, "inspect.log")
        script = os.path.join(bindir, "docker")
        with open(script, "w") as f:
            f.write("#!/bin/sh\n"
                    "if [ \"$1\" = ps ]; then\n"
                    f"  printf 'a1\\t{BARE}\\tparalon-agent-2\\trunning\\t\\n'\n"
                    "  printf 'i1\\tvllm/vllm-openai:1\\tparalon-inference-x"
                    "\\trunning\\tinference\\n'\n"
                    "  exit 0; fi\n"
                    f"if [ \"$1\" = inspect ]; then echo \"$4\" >> {log}; "
                    "echo 'a1 ghcr.io/paraloncloud/agent:latest'; exit 0; fi\n"
                    "exit 1\n")
        os.chmod(script, os.stat(script).st_mode | stat.S_IEXEC)
        old = os.environ["PATH"]
        os.environ["PATH"] = bindir + os.pathsep + old
        try:
            cs = DockerHost("local").containers()
        finally:
            os.environ["PATH"] = old
        with open(log) as f:
            self.assertEqual(f.read().split(), ["a1"])            # the bare-id row only
        self.assertEqual([c.id for c in cs if c.is_agent], ["a1"])


class TenantIdleStopBacksOff(Base):
    """MED 2: a failing idle-job stop beside a tenant backs off 30 s doubling
    to 10 min and warns ONCE a spell, after 4 attempts."""

    def _ctl(self, v, p, d):
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.cfg.idle_job_images = ["me/miner"]
        c.notifier.clock = lambda: self.now[0]
        return c

    def test_failing_vast_job_stop_two_hours(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        d.add("c5", "me/miner:1", "C.555")          # a Vast default job
        v.fail_instances = True
        c = self._ctl(v, p, d)
        self.passes(c, 7200, step=60)
        warned = [m for m, _k in self.runner.calls if "idle" in m or "instances" in m]
        self.assertEqual(len(warned), 1)
        self.assertIn("after 4 stop attempts", warned[0])
        self.assertLessEqual(v.instance_reads, 16)      # not one every pass (120)
        self.assertGreaterEqual(v.instance_reads, 4)

    def test_failing_docker_stop_backs_off_and_capped_at_10_min(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        d.add(*PLAIN_JOB)
        d.fail_write = True
        c = self._ctl(v, p, d)
        at = []
        for _ in range(240):
            self.now[0] += 15
            n = len(d.writes)
            c.poll()
            if any(w == ("stop", ["m1"]) for w in d.writes[n:]):
                at.append(self.now[0])
        gaps = [b - a for a, b in zip(at, at[1:])]
        self.assertEqual(gaps[:5], [30, 60, 120, 240, 480])
        self.assertEqual(set(gaps[5:]), {600})
        self.assertEqual(len(self.sent("still runs beside a Paralon tenant")), 1)
        self.assertEqual(self.sent("idle job stop failed"), [])

    def test_spell_clears_when_no_tenant_or_the_job_reads_stopped(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        d.add(*PLAIN_JOB)
        d.fail_write = True
        c = self._ctl(v, p, d)
        self.passes(c, 300, step=30)
        self.assertGreater(c._idle_stop_spell[111]["n"], 1)
        d.containers_ = [x for x in d.containers_ if x.id != "inf1"]
        self.passes(c, 30, step=30)
        self.assertNotIn(111, c._idle_stop_spell)          # no tenant: cleared
        d.add(*INFER)
        n = len(d.writes)
        self.passes(c, 30, step=30)
        self.assertIn(("stop", ["m1"]), d.writes[n:])      # a new spell tries at once
        d.fail_write = False
        for x in d.containers_:
            if x.id == "m1":
                x.running = False
        self.passes(c, 30, step=30)
        self.assertNotIn(111, c._idle_stop_spell)          # the job reads stopped

    def test_under_a_paralon_rental_retried_every_pass(self):
        v, p, d = FakeVast(), FakeParalon(available=False, rented=True), FakeDocker()
        d.add(*RENTAL)
        d.add(*PLAIN_JOB)
        d.fail_write = True
        c = self._ctl(v, p, d)
        self.passes(c, 300, step=30)
        self.assertEqual(d.writes.count(("stop", ["m1"])), 10)
        self.assertNotIn(111, c._idle_stop_spell)


class TenantIdleStopNotUnderStoredOrKilled(Base):
    """LOW 3: no tenant stop beside a stored instance, nor for a tenant rule 1
    killed in the same pass."""

    def test_stored_instance(self):
        v, p, d = FakeVast(resident=1), FakeParalon(available=False), FakeDocker()
        d.add(*INFER)
        d.add(*PLAIN_JOB)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.cfg.idle_job_images = ["me/miner"]
        c.poll()
        self.assertEqual(d.writes, [("stop", ["agent1"]), ("kill", ["inf1"])])

    def test_a_tenant_killed_this_pass_is_no_tenant(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        d.add(*PLAIN_JOB)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        c.cfg.idle_job_images = ["me/miner"]
        m = c.cfg.machines[0]
        c._killed_pass[111] = {"inf1"}
        self.assertTrue(c._idle_job(m, d.machine_state(), False, False, None))
        self.assertEqual(d.writes, [])
        c._killed_pass.clear()
        c._idle_job(m, d.machine_state(), False, False, None)
        self.assertEqual(d.writes, [("stop", ["m1"])])


class TenantHoldWarnsOnlyWhenNothingEarns(Base):
    """LOW 4: the tenant-hold warning only while a relist is owed and the
    node is not available on Paralon."""

    def test_available_node_never_warns(self):
        v, p, d = FakeVast(), FakeParalon(available=True), FakeDocker()
        d.add(*INFER)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        self.passes(c, 3600, step=60)
        self.assertEqual([w for w in v.writes if w[0] == "unlist"], [("unlist", 111)])
        self.assertEqual(self.sent("Vast relist held"), [])

    def test_no_relist_owed_never_warns(self):
        v, p, d = FakeVast(listed=False), FakeParalon(available=False), FakeDocker()
        d.add(*INFER)
        c = self.ctl(v, p, d, policy="keep_vast_listed")
        self.passes(c, 3600, step=60)
        self.assertEqual(self.sent("Vast relist held"), [])
