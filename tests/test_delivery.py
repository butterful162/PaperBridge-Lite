from contextlib import chdir, contextmanager
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pymupdf

import delivery
from diagnostics import atomic_json


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve(strict=True)
        self.project = self.root/"protected"
        self.task = self.project/"TEST_ONLY-output-test"
        self.audit = self.task/"skill-readback-123456789a"
        self.audit.mkdir(parents=True)
        pdf_folder = self.task/"pdf"
        pdf_folder.mkdir()
        self.source = self.root/"source.pdf"
        self.make_pdf(self.source, "Original PDF")
        self.original_sha = delivery.hash_file(self.source)
        files = {}
        for kind in ("zh", "en-zh"):
            path = pdf_folder/f"source.TEST_ONLY.{kind}.pdf"
            self.make_pdf(path, f"Reviewed format {kind}")
            files[kind] = {"path": str(path), "sha256": delivery.hash_file(path), "bytes": path.stat().st_size}
        atomic_json(self.task/"finishing.json", {
            "schema": 2, "identifier_wrap_repairs": [], "identifier_wrap_skipped": [],
        })
        atomic_json(self.task/"document-term-audit.json", {
            "schema": 1, "policy": "fixture", "units": 0, "reviewed": 0,
            "candidate_sha256": "0" * 64, "findings": [], "unresolved_units": [], "status": "CHECKED",
        })
        self.term_audit_sha = delivery.hash_file(self.task/"document-term-audit.json")
        atomic_json(self.task/"result.json", {"status": "TEST_ONLY_LAYOUT_PRODUCED", "source": str(self.source),
                    "source_sha256": self.original_sha, "resource_mode": "default", "files": files,
                    "layout_receipt_schema": 2, "finishing_sha256": delivery.hash_file(self.task/"finishing.json"),
                    "document_term_audit_sha256": self.term_audit_sha})
        atomic_json(self.task/"run-receipt.json", self.successful_job())
        atomic_json(self.audit/"run-receipt.json", self.successful_job())
        (self.task/"endpoint.jsonl").write_text("", encoding="utf-8")
        atomic_json(self.task/"scope.json", {"safety": {"status": "SCOPE_SAFE"}})
        self.set_readback()
        self.dest = self.root/"中文 空格"/"输出"

    def successful_job(self):
        return {"exit_code": 0, "error": None, "members_after_root_exit": [],
                "remaining_at_job_close": [], "resource_mode": "default"}

    def set_readback(self, geometry=True):
        atomic_json(self.audit/"review-checks.json", {
            "resource_mode": "default", "pages": [{"sheet_geometry": geometry,
            "dual_left_text_match": True, "dual_right_text_match": True}], "actual_protected_regions": [],
            "identifier_wrap": {"status": "CLEAN", "repairs": [], "skipped": []},
            "document_term_audit": {
                "path": str(self.task/"document-term-audit.json"),
                "sha256": self.term_audit_sha,
                "status": "CHECKED",
                "blocking_count": 0,
                "note_count": 0,
                "notes": [],
            },
        })
        delivery.bind_readback(self.task, self.audit, delivery.check_digest(self.task))

    @staticmethod
    def make_pdf(path, text):
        with pymupdf.open() as doc:
            doc.new_page().insert_text((40, 60), text)
            doc.save(path)

    def export(self, destination=None):
        return delivery.export_reviewed(self.task, self.audit.name, destination or self.dest, [self.project])

    def test_relative_chinese_path_and_dual_file_delivery(self):
        with chdir(self.root):
            relative = self.dest.relative_to(self.root)
            self.assertEqual(delivery.inspect_destination(relative, [self.project], self.task.name), self.dest)
            self.assertFalse(self.dest.exists())
            receipt = self.export(relative)
        final = self.dest/self.task.name
        self.assertEqual(receipt["directory"], str(final))
        self.assertEqual(receipt["status"], "complete")
        self.assertEqual(set(final.iterdir()), {Path(row["path"]) for row in receipt["files"].values()})
        for name, record in receipt["files"].items():
            path = Path(record["path"])
            self.assertEqual(delivery.hash_file(path), record["sha256"])
            self.assertIn("TEST_ONLY", path.name)
        self.assertEqual(list(self.dest.iterdir()), [final])

    def test_reexport_to_new_path_preserves_source_and_existing_output(self):
        first = self.export(self.source.parent)
        second = self.export(self.dest)
        self.assertEqual(delivery.hash_file(self.source), self.original_sha)
        self.assertNotEqual(first["directory"], second["directory"])
        self.assertEqual(delivery.hash_file(Path(first["files"]["zh"]["path"])), second["files"]["zh"]["sha256"])
        self.assertFalse((self.dest/"cache").exists())

    def test_existing_bundle_or_file_is_never_overwritten(self):
        self.dest.mkdir(parents=True)
        other = self.dest/self.task.name
        other.mkdir()
        frozen = other/"existing.pdf"
        frozen.write_bytes(b"Do not replace")
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(frozen.read_bytes(), b"Do not replace")
        with self.assertRaises(ValueError):
            delivery.inspect_destination(self.source, [self.project], self.task.name)
        self.assertEqual(delivery.hash_file(self.source), self.original_sha)

    def test_inside_protected_root_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "protected"):
            self.export(self.project/"new")
        self.assertFalse((self.project/"new").exists())

    def test_reparse_attribute_is_rejected_even_on_directory(self):
        real = Path.lstat
        directory = self.root/"reparse"
        directory.mkdir()

        def tagged(path):
            return SimpleNamespace(st_mode=real(path).st_mode, st_file_attributes=0x400) if path == directory else real(path)

        with patch.object(Path, "lstat", tagged), self.assertRaisesRegex(ValueError, "direct local"):
            delivery.inspect_destination(directory/"child", [self.project], self.task.name)

    def test_permission_failure_preflight_and_export(self):
        self.dest.mkdir(parents=True)
        existing = delivery.hold_directory

        @contextmanager
        def denied(path, *, create_child=False):
            if path == self.dest and create_child:
                raise PermissionError("destination ACL denies creation")
            with existing(path, create_child=create_child) as handle:
                yield handle

        with patch.object(delivery, "hold_directory", denied):
            with self.assertRaises(PermissionError):
                delivery.inspect_destination(self.dest, [self.project], self.task.name)
            with self.assertRaises(PermissionError):
                self.export()
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_disk_resource_failure(self):
        with patch.object(delivery.shutil, "disk_usage", return_value=SimpleNamespace(free=1)):
            with self.assertRaisesRegex(OSError, "Insufficient disk space"):
                self.export()
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_second_file_cannot_be_written_and_recovery_is_local(self):
        real = delivery.copy_pdf

        def copy(src, dst):
            if "en-zh" in src.name:
                dst.write_bytes(b"Partial file")
                raise PermissionError("file in use")
            real(src, dst)

        with patch.object(delivery, "copy_pdf", copy), self.assertRaises(PermissionError):
            self.export()
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual(self.export()["status"], "complete")

    def test_rename_race_preserves_competing_bundle(self):
        target = self.dest/self.task.name
        real = Path.rename

        def collide(src, dst):
            if dst == target:
                dst.mkdir()
                (dst/"existing.txt").write_text("other writer", encoding="utf-8")
            return real(src, dst)

        with patch.object(Path, "rename", collide), self.assertRaises(OSError):
            self.export()
        self.assertEqual(list(self.dest.iterdir()), [target])
        self.assertEqual((target/"existing.txt").read_text(encoding="utf-8"), "other writer")
        with self.assertRaises(FileExistsError):
            self.export()

    def test_commit_receipt_interruption_recovers_only_same_directory(self):
        def fail_after_pair(path, data):
            if data["status"] == "complete":
                raise OSError("failure committing receipt")
            atomic_json(path, data)

        with patch.object(delivery, "atomic_json", fail_after_pair), self.assertRaises(OSError):
            self.export()
        final = self.dest/self.task.name
        self.assertEqual(len(list(final.iterdir())), 2)
        with patch.object(delivery, "copy_pdf", side_effect=AssertionError("already exported")):
            self.assertEqual(self.export()["status"], "complete")
        (final/"extra.txt").touch()
        with self.assertRaisesRegex(ValueError, "unexpected files"):
            self.export()

    def test_missing_readback_and_quality_gate(self):
        (self.audit/"readback-binding.json").unlink()
        with self.assertRaises(FileNotFoundError):
            self.export()
        self.set_readback(geometry=False)
        with self.assertRaisesRegex(ValueError, "failed delivery check"):
            self.export()
        self.assertFalse(self.dest.exists())

    def test_changed_review_inputs_or_pdf_are_rejected(self):
        path = self.task/"scope.json"
        saved = path.read_bytes()
        atomic_json(path, {"safety": {"status": "SCOPE_BLOCKED"}})
        with self.assertRaisesRegex(ValueError, "no longer binds"):
            self.export()
        path.write_bytes(saved)
        candidate = next((self.task/"pdf").glob("*.pdf"))
        candidate.write_bytes(b"not a PDF")
        with self.assertRaisesRegex(ValueError, "PDF bytes differ"):
            self.export()
        self.assertFalse(self.dest.exists())

    def entry(self):
        spec = importlib.util.spec_from_file_location("delivery_test_entry",
            Path(__file__).resolve().parents[1]/"skills/paperbridge-lite/scripts/entry.py")
        entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry)
        entry.PYTHON = Path(sys.executable)
        entry.WORK = self.project
        return entry

    def test_cli_default_and_optional_output_keep_worker_model_arguments(self):
        entry = self.entry()
        args = ["entry.py", "translate", str(self.source), "--model", "selected-model", "--run-id", "natural-task"]
        runnable = self.project/"natural-task"
        worker_args = []
        with patch.object(entry, "verified_run"), patch.object(entry, "candidate"), \
                patch.object(entry, "independent_check", return_value=self.audit) as check, \
                patch.object(entry, "announce_review") as announce, \
                patch.object(entry, "translation_preflight"), \
                patch("sys.stdout", new_callable=io.StringIO), \
                patch.object(entry.subprocess, "run", side_effect=lambda argv, **_: (
                    worker_args.append(argv), runnable.mkdir(exist_ok=True), subprocess.CompletedProcess(argv, 0))[-1]):
            with patch.object(sys, "argv", args):
                self.assertEqual(entry.main(), 0)
            check.assert_called_once_with(runnable, entry.DEFAULT)
            announce.assert_called_once_with(runnable, self.audit)
            self.assertFalse((runnable/"delivery-request.json").exists())
            runnable.rmdir()
            with patch.object(sys, "argv", args+["--output-dir", str(self.dest)]):
                self.assertEqual(entry.main(), 0)
            self.assertEqual(check.call_count, 2)
            self.assertEqual(announce.call_count, 2)
        self.assertEqual(worker_args[0], worker_args[1])
        self.assertFalse(self.dest.exists())
        self.assertEqual(json.loads((runnable/"delivery-request.json").read_text())["output_dir"], str(self.dest))

    def test_cli_reviewed_export_does_not_launch_a_worker(self):
        entry = self.entry()
        atomic_json(self.task/"delivery-request.json", {"output_dir": str(self.dest)})
        args = ["entry.py", "export", self.task.name, "--reviewed", self.audit.name]
        with patch.object(sys, "argv", args), patch("sys.stdout", new_callable=io.StringIO) as out, \
                patch.object(entry.subprocess, "run", side_effect=AssertionError("worker invoked")):
            self.assertEqual(entry.main(), 0)
        self.assertIn("PDF_PAIR_EXPORTED", out.getvalue())

    def test_missing_locked_dependency_has_recovery_diagnostic(self):
        from importlib.metadata import PackageNotFoundError
        entry = self.entry()
        with patch.object(entry,"version",side_effect=PackageNotFoundError("BabelDOC")):
            with self.assertRaisesRegex(ValueError,r"dependency missing .* Run install.ps1"):
                entry.dependency_versions()
