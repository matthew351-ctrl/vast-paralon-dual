"""v0.11.0 behaviour 5: after serving, Paralon's image worker keeps nearly
all the card (live: 87 MiB free of 24 GB) and the relax never resumes. On a
SPOT node a worker idle grown_worker_reset_min with free memory under the
margin is reset -- pause, wait for it to exit, resume -- at most once per
node per grown_worker_reset_every_s."""

import unittest

from vpdual.engine import Controller
from vpdual.workers import WorkerRead

from helpers import FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config

TARGET = "user@gpu1"
INFER = ("inf1", "ghcr.io/paraloncloud/z-image-turbo:1", "paralon-inference-z-image-turbo")


class PausedStopsWorker(FakeDocker):
    """Paralon's agent stops its worker on a spot pause: the wait's reads
    (containers()) find it gone."""

    def __init__(self, obeys=True):
        super().__init__()
        self.obeys = obeys

    def containers(self):
        if self.obeys:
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

    def machine(self, spot=True, obeys=True, free=87, age=900):
        v, p, d = FakeVast(), FakeParalon(spot=spot), PausedStopsWorker(obeys)
        d.add(*INFER)
        d.workers = read(free, age)
        return v, p, d

    def avail(self, p):
        return [w[2] for w in p.writes if w[0] == "available"]

    def test_pause_wait_resume_once_per_window(self):
        v, p, d = self.machine()
        c = self.ctl(v, p, d)
        c.poll()
        self.assertEqual(self.avail(p), [False, True])
        self.assertIn("exited", self.said(c))
        self.assertEqual(self.mstate()["grown_reset_at"], 1000.0)
        d.get("inf1").running = True                 # Paralon reloads it ... still big
        self.now[0] += 600
        c.poll()
        self.assertEqual(self.avail(p), [False, True])   # once per 4 h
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
        self.assertEqual(self.avail(p), [False, True])
        self.assertNotIn("kill", [w[0] for w in d.writes])
        self.assertIn("did not exit within 10 s", self.said(c))

    def test_zero_turns_it_off(self):
        v, p, d = self.machine()
        self.ctl(v, p, d, grown_worker_reset_min=0).poll()
        self.assertEqual(self.avail(p), [])


if __name__ == "__main__":
    unittest.main()
