"""Exercise memory budgets and real Windows Job cleanup with injected readings."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from paperbridge.daily import resources
from run import PROJECT, live_candidates, upstream
from service import CodexCandidates, LitePolicy


GIB = resources.GIB
LOW = resources.LOW_MEMORY
DEFAULT = resources.DEFAULT
RAW = "The sample reports 2 measurements."
TARGET = "该样本报告了 2 次测量结果。"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def room(physical=6, caller=8, system=8):
    return {"physical": int(physical * GIB), "caller_commit": int(caller * GIB),
            "system_commit": int(system * GIB)}


def fixture(folder):
    class Backend:
        config = SimpleNamespace(codex_model="fixture", reasoning_effort="low")

        def translate(self, prompt, count):
            assert count == 1 and json.loads(prompt)["source_texts"] == [RAW]
            return [TARGET], {}

    assert os.environ[resources.MODE_ENV] == LOW.name
    assert all(os.environ[name] == "1" for name in
               ("LOKY_MAX_CPU_COUNT", "RAYON_NUM_THREADS", "OMP_NUM_THREADS"))
    policy = LitePolicy(PROJECT / "translation-instructions.txt", PROJECT / "cv-glossary.json")
    cache = CodexCandidates(Backend(), policy, folder / "fixture.sqlite3", folder / "model-events.jsonl")
    assert cache.translate([RAW], []) == ({RAW: TARGET}, {})
    child = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(45)"])
    pending = folder / "pending.json"
    pending.write_text(json.dumps({"child": child.pid, "root": os.getpid()}), encoding="utf-8")
    pending.replace(folder / "ready.json")
    # The supervisor kills this small process and child. No large allocations.
    time.sleep(45)


class ResourceTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)

    def test_default_matches_frozen_thresholds(self):
        frozen = {
            "startup": (8.5, 7.5), "assets": (8.5, 7.5), "capture": (8.5, 7.5),
            "source_controls": (9, 8), "planning": (9, 8), "codex_translation": (10.5, 10),
            "candidate_validation": (9, 8), "layout": (10.5, 10), "premerge_checks": (10.5, 10),
            "zh_export": (10.5, 10), "bilingual_export": (10.5, 10),
            "zh_font_subset": (10.5, 10), "bilingual_font_subset": (10.5, 10),
            "zh_final_readback": (10.5, 10), "bilingual_final_readback": (10.5, 10),
            "publish": (8.5, 7.5), "actual_file_receipt": (8.5, 7.5),
        }
        self.assertEqual(DEFAULT.budgets_gib, frozen)
        self.assertEqual(DEFAULT.floors, dict.fromkeys(room(), 2 * GIB))
        self.assertEqual(DEFAULT.peak_limit, 8 * GIB)
        self.assertEqual(DEFAULT.workers, 2)
        self.assertEqual(resources.INTERVAL, .15)

    def test_resident_stage_budgets_can_pass_below_startup(self):
        with patch.object(resources, "available", return_value=room(2.15, 3.15, 3.15)):
            with self.assertRaisesRegex(RuntimeError, "RESOURCE_BLOCKED at startup"):
                resources.budget(self.folder, "startup", target=self.folder, resource=LOW)
            for phase in ("planning", "codex_translation", "layout_precheck", "layout"):
                resources.budget(self.folder, phase, resource=LOW)
        rows = [json.loads(line) for line in (self.folder / "stages.jsonl").read_text().splitlines()]
        self.assertEqual([row["passed"] for row in rows], [False, True, True, True, True])
        self.assertEqual({row["resource_mode"] for row in rows}, {LOW.name})

    def test_startup_block_keeps_disk_gate_and_skips_worker(self):
        with (patch.object(resources, "available", return_value=room(2.99, 5, 6)),
              patch.object(resources.subprocess, "Popen") as launch):
            self.assertFalse(resources.supervise(self.folder, ["unused"], target=self.folder, resource=LOW))
        launch.assert_not_called()
        stage = json.loads((self.folder / "stages.jsonl").read_text())
        self.assertEqual(stage["required_bytes"]["task_disk"], 8 * GIB)
        self.assertEqual(stage["required_bytes"]["output_disk"], 8 * GIB)
        receipt = read(self.folder / "run-receipt.json")
        self.assertEqual(receipt["resource_mode"], LOW.name)
        self.assertIsNone(receipt["exit_code"])
        self.assertEqual(receipt["samples"], 0)

    def test_layout_forecast_precedes_provider_creation(self):
        source = self.folder / "fixture.pdf"
        source.write_bytes(b"source identity fixture")

        def collect(service, *args):
            service.observed[RAW] = None
            self.assertEqual(args[-1], 1)
            return ()

        with (patch("run.with_service", collect), patch("siwc_backend.SubscriptionBackend") as backend,
              patch.object(resources, "available", return_value=room(1.6, 2.8, 2.8))):
            with self.assertRaisesRegex(RuntimeError, "RESOURCE_BLOCKED at layout_precheck"):
                live_candidates(source, self.folder, source, "1", None, None, None, [], [],
                                subscription=(Mock(), Mock()), resource=LOW,
                                scope={"refused": [], "bibliography_ambiguous": []})
        backend.assert_not_called()
        stages = [json.loads(line) for line in (self.folder / "stages.jsonl").read_text().splitlines()]
        self.assertEqual([(x["stage"], x["passed"]) for x in stages],
                         [("codex_translation", True), ("layout_precheck", False)])

    def test_public_upstream_settings_only_change_pool_size(self):
        snapshots = []
        settings = Mock()

        def capture(configuration):
            snapshots.append(configuration)
            return Mock()

        settings.model_validate.side_effect = capture
        build = Mock(return_value=SimpleNamespace())
        render = Mock(return_value=SimpleNamespace(mono_pdf_path="zh.pdf", dual_pdf_path="dual.pdf"))
        for mode in (DEFAULT, LOW):
            upstream("source.pdf", "out", "1", "http://127.0.0.1:1234/v1", "fixture", "[ˆ]",
                     (settings, build, render, None), layout=None, workers=mode.workers)
        self.assertEqual([s["translation"].pop("pool_max_workers") for s in snapshots], [2, 1])
        self.assertEqual(*snapshots)

    def test_owned_job_stops_each_resource_violation_and_preserves_cache(self):
        real_memory = resources.process_memory
        for key in ("physical", "caller_commit", "system_commit", "PrivateUsage", "WorkingSet"):
            with self.subTest(resource=key):
                test = self.folder / key
                test.mkdir()
                ready = test / "ready.json"

                def available():
                    values = room()
                    if ready.exists() and key in values:
                        values[key] = LOW.floors[key] - 1
                    return values

                def measured(handle):
                    data = real_memory(handle)
                    if data and ready.exists() and key in ("PrivateUsage", "WorkingSet"):
                        data[key] = LOW.peak_limit + 1
                    return data

                command = [sys._base_executable, "-B", str(Path(__file__)), str(test)]
                with (patch.object(resources, "available", available),
                      patch.object(resources, "process_memory", measured)):
                    self.assertFalse(resources.supervise(test, command, target=test, deadline=10, resource=LOW))
                job = read(test / "run-receipt.json")
                self.assertIn(f"supervision: {key}", job["error"])
                self.assertEqual(job["exit_code"], 125)
                self.assertEqual(job["remaining_at_job_close"], [])
                self.assertEqual(job["resource_mode"], LOW.name)
                members = read(ready)
                self.assertTrue(any(f"child:{members['child']}:" in name
                                    for name in job["observed_process_peaks_bytes"]))
                for pid in members.values():
                    handle = resources.kernel.OpenProcess(0x100000, False, pid)
                    if handle:
                        try:
                            self.assertEqual(resources.kernel.WaitForSingleObject(handle, 0), 0, pid)
                        finally:
                            resources.kernel.CloseHandle(handle)
                with closing(sqlite3.connect(test / "fixture.sqlite3")) as db:
                    self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))
                    self.assertEqual(db.execute("SELECT target FROM reviewed").fetchall(), [(TARGET,)])
                print(f"Injected {key}: exit 125, owned Job empty, reviewed cache intact")


if __name__ == "__main__":
    fixture(Path(sys.argv[1]))
