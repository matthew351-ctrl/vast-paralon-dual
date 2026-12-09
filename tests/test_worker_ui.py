"""v0.11.0 behaviour 7 (the page and `status`): each Paralon container's
verdict (relaxed / loading / serving / render / tenant) and the free-VRAM
margin, from the same machine read; a help line for every new setting."""

import unittest

from vpdual import settings
from vpdual.engine import Controller
from vpdual.status import status_data, status_lines
from vpdual.webui import PAGE
from vpdual.workers import WorkerRead

from helpers import FakeDocker, FakeParalon, FakeVast, TempDirMixin, make_config
from test_webui_parity import js_function

NEW_KEYS = ["worker_relax", "worker_free_vram_mib", "idle_job_reserve_mib",
            "worker_warm_s", "worker_busy_pct", "worker_release_s", "serve_hold",
            "serve_revert_command", "serve_restore_command", "render_unlists_vast",
            "spot_pause_wait_vm_s", "spot_pause_wait_docker_s", "grown_worker_reset_min",
            "grown_worker_reset_every_s", "grown_worker_wait_s", "agent_offline_warn_s"]


class Page(unittest.TestCase):
    def test_every_new_setting_is_shown_with_help(self):
        shown = settings.shown_keys()
        for k in NEW_KEYS:
            self.assertIn(k, shown)
            self.assertIn('"cfg.%s":' % k, PAGE)
        f = {x["key"]: x for g in settings.schema()["groups"] for x in g["fields"]}
        self.assertEqual(f["serve_hold"]["options"], ["stop", "pause", "off"])

    def test_the_details_show_workers_and_the_margin(self):
        d = js_function("details")
        self.assertIn('rows.push(["Paralon containers", workerList(ms.workers), "workers"])', d)
        self.assertIn('"Free VRAM margin", vramText(ms.vram), "vram_margin"', d)
        self.assertIn("tipWord(w.state", js_function("workerList"))
        for state in ("relaxed", "loading", "serving", "render", "tenant"):
            self.assertIn(state + ":", PAGE[PAGE.index("const WORKER_TONE"):])


class Status(TempDirMixin, unittest.TestCase):
    def test_status_names_each_verdict_and_the_margin(self):
        d = FakeDocker()
        d.add("m1", "me/miner:2", "my-miner")
        d.add("inf1", "z/img", "paralon-inference-z")
        d.workers = WorkerRead(now=5000.0, started={"inf1": 4000.0}, pids={"inf1": [7]},
                               pmon={7: 2.0}, free_mib=[6000])
        cfg = make_config(self.state_path, agent="user@gpu1")
        cfg.idle_job_images = ["me/miner"]
        c = Controller(cfg, FakeVast(), FakeParalon(), self.store, clock=lambda: 1000.0,
                       docker=d)
        c.set_mode("dual")
        s = status_data(c, cfg)
        ms = s["machines"][0]["machine"]
        self.assertEqual(ms["workers"][0]["state"], "relaxed")
        self.assertEqual(ms["vram"], {"free_mib": 6000, "need_mib": 3000, "ok": True})
        self.assertIn("  Paralon containers: paralon-inference-z relaxed (2%, 1000 s); "
                      "free 6000 MiB, margin 3000 MiB: kept", status_lines(s))


if __name__ == "__main__":
    unittest.main()
