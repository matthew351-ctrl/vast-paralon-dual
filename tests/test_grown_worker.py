"""v0.11.0 behaviour 5: after serving, Paralon's image worker keeps nearly
all the card (live: 87 MiB free of 24 GB) and the relax never resumes. On a
SPOT node a worker idle grown_worker_reset_min with free memory under the
margin is reset -- pause, wait for it to exit, resume -- at most once per
node per grown_worker_reset_every_s. v0.11.1: the pause is POST reclaim
(PATCH available=false leaves Paralon's worker running); the resume stays
PATCH available=true."""

import unittest

from vpdual.engine import Controller
from vpdual.workers import WorkerRead

from vpdual.agent import RENTAL
from vpdual.paralon import ParalonError

from helpers import FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config

TARGET = "user@gpu1"
INFER = ("inf1", "ghcr.io/paraloncloud/z-image-turbo:1", "paralon-inference-z-image-turbo")
RECLAIM = ("reclaim", "node-1")
RESET = [RECLAIM, ("available", "node-1", True)]


class ReclaimFails(FakeParalon):
    def reclaim(self, node_id):
        raise ParalonError("HTTP 503")


class PausedStopsWorker(FakeDocker):
    """Paralon's agent stops its worker on a spot pause: the wait's reads
    (containers()) find it gone. `rental_after`: a Paralon rental container
    appears from that read on (a rental started after the pass's read)."""

    def __init__(self, obeys=True, rental_after=None):
        super().__init__()
        self.obeys, self.rental_after, self.n = obeys, rental_after, 0

    def containers(self):
        self.n += 1
        if self.rental_after is not None and self.n == self.rental_after:
            self.add("r1", "ghcr.io/paraloncloud/rental:1", "paralon-rental-x",
                     paralon_type=RENTAL)
        if self.obeys and self.rental_after is None:
            for c in self.containers_:
                if c.id == "inf1":
                    c.running = False
        return super().containers()


def read(free, age=900, util=0.0, now=10_000.0):
    return WorkerRead(now=now, started={"inf1": now - age}, pids={"inf1": [4242]},
                      pmon={4242: util}, free_mib=[free])


class Grown(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]

    def ctl(self, v, p, d, **kw):
        cfg = make_config(self.state_path, "keep_vast_listed", agent=TARGET)
        for k, val in kw.items():
            setattr(cfg, k, val)
        c = Controller(cfg, v, p, self.store, clock=lambda: self.now[0], docker=d,
                       sleep=lambda s: self.now.__setitem__(0, self.now[0] + s))
        c.set_mode("dual")
        return c

    def said(self, c):
        return " | ".join(msg for _, msg in c.pass_decisions)

    def machine(self, spot=True, obeys=True, free=87, age=900, util=0.0, p=None,
                rental_after=None):
        v, p = FakeVast(), p or FakeParalon(spot=spot)
        d = PausedStopsWorker(obeys, rental_after)
        d.add(*INFER)
        d.workers = read(free, age, util)
        return v, p, d

    def avail(self, p):
        return [w[2] for w in p.writes if w[0] == "available"]

    def test_pause_wait_resume_once_per_window(self):
        v, p, d = self.machine()
        c = self.ctl(v, p, d)
        c.poll()
        self.assertEqual(p.writes, RESET)        # reclaim pauses, PATCH true resumes
        self.assertNotIn(("available", "node-1", False), p.writes)
        self.assertIn("exited", self.said(c))
        self.assertEqual(self.mstate()["grown_reset_at"], 1000.0)
        d.get("inf1").running = True                 # Paralon reloads it ... still big
        self.now[0] += 600
        c.poll()
        self.assertEqual(p.writes, RESET)                # once per 4 h
        self.assertFalse(self.mstate()["took_off"]["paralon"])   # resume confirmed

    def test_not_before_idle_long_enough(self):
        v, p, d = self.machine(age=300)
        self.ctl(v, p, d).poll()
        self.assertEqual(self.avail(p), [])

    def test_not_with_the_margin_kept(self):
        v, p, d = self.machine(free=8000)
        self.ctl(v, p, d).poll()
        self.assertEqual(self.avail(p), [])

    def test_never_on_demand(self):
        v, p, d = self.machine(spot=False)
        self.ctl(v, p, d).poll()
        self.assertEqual(self.avail(p), [])

    def test_a_worker_ignoring_the_pause_is_left_and_the_node_resumed(self):
        v, p, d = self.machine(obeys=False)
        c = self.ctl(v, p, d, grown_worker_wait_s=10)
        c.poll()
        self.assertEqual(p.writes, RESET)
        self.assertNotIn("kill", [w[0] for w in d.writes])
        self.assertIn("did not exit within 10 s", self.said(c))

    def test_zero_turns_it_off(self):
        v, p, d = self.machine()
        self.ctl(v, p, d, grown_worker_reset_min=0).poll()
        self.assertEqual(p.writes, [])

    def test_never_during_a_paralon_rental(self):
        v, p, d = self.machine()
        p.rented, p.available = True, False
        self.ctl(v, p, d).poll()
        self.assertNotIn(RECLAIM, p.writes)

    def test_never_while_a_worker_serves(self):
        v, p, d = self.machine(util=90.0)
        self.ctl(v, p, d).poll()
        self.assertNotIn(RECLAIM, p.writes)

    def test_never_once_a_rental_container_appears(self):
        # this pass read no rental; the fresh read just before the reclaim does
        v, p, d = self.machine(rental_after=1)
        self.ctl(v, p, d).poll()
        self.assertNotIn(RECLAIM, p.writes)
        self.assertIsNone(self.mstate()["grown_reset_at"])

    def test_a_failed_reclaim_is_resumed_next_pass(self):
        v, p, d = self.machine(p=ReclaimFails())
        c = self.ctl(v, p, d)
        c.poll()
        self.assertIn("Paralon pause (reclaim) failed", self.said(c))
        self.assertEqual(self.avail(p), [])
        self.assertTrue(self.mstate()["took_off"]["paralon"])


if __name__ == "__main__":
    unittest.main()
