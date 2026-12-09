"""v0.11.0 behaviour 3: a Paralon render (blender-render) holds the host's
idle job but does not unlist Vast; a Vast renter arriving still wins the
card (rule 1 kills the render). render_unlists_vast: the 0.10.0 tenant."""

import unittest

from vpdual.engine import Controller

from helpers import FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config

TARGET = "user@gpu1"
RENDER = ("rd1", "ghcr.io/paraloncloud/blender-render:4.2", "paralon-render-7f3a")
PLAIN = ("m1", "me/miner:2", "my-miner")
UNLIST = ("unlist", 111)


class Render(TempDirMixin, unittest.TestCase):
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

    def machine(self):
        v, p, d = FakeVast(), FakeParalon(), FakeDocker()
        d.add(*PLAIN).add(*RENDER)
        return v, p, d

    def test_holds_the_idle_job_keeps_vast_listed_no_settle(self):
        v, p, d = self.machine()
        c = self.ctl(v, p, d)
        c.poll()
        self.assertEqual(d.writes, [("stop", ["m1"])])
        self.assertEqual(v.writes, [])
        d.containers_ = [x for x in d.containers_ if x.id != "rd1"]
        self.now[0] += 60
        c.poll()                                    # gone: the job back, no 300 s settle
        self.assertEqual(d.writes, [("stop", ["m1"]), ("start", "m1")])
        self.assertIsNone(self.mstate()["tenant_seen_at"])

    def test_with_the_relax_off_too(self):
        v, p, d = self.machine()
        self.ctl(v, p, d, worker_relax=False).poll()
        self.assertEqual(v.writes, [])

    def test_a_vast_renter_wins(self):
        v, p, d = self.machine()
        v.running = 1
        self.ctl(v, p, d).poll()
        self.assertIn(("kill", ["rd1"]), d.writes)

    def test_render_unlists_vast_option(self):
        v, p, d = self.machine()
        self.ctl(v, p, d, render_unlists_vast=True).poll()
        self.assertIn(UNLIST, v.writes)


if __name__ == "__main__":
    unittest.main()
