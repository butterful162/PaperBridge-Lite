"""Regression coverage for direct Windows export paths and the rename boundary."""
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import delivery
from diagnostics import atomic_json
import test_delivery as fixtures


class DeliverySafetyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DeliveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.task = self.fixture.task
        self.audit = self.fixture.audit
        self.dest = self.fixture.dest

    def receipt(self):
        path, = (self.task/"exports").glob("*.json")
        return path

    def test_ntfs_handle_blocks_native_rename_and_rmdir_until_close(self):
        pin = self.root/"pin"
        pin.mkdir()
        renamed = self.root/"renamed"
        with delivery.hold_directory(pin):
            for action in (lambda: pin.rename(renamed), pin.rmdir):
                with self.subTest(action=action), self.assertRaises(PermissionError) as blocked:
                    action()
                self.assertEqual(blocked.exception.winerror, 32)
            child = pin/"child"
            child.mkdir()
            child.rmdir()
        pin.rename(renamed)
        renamed.rmdir()
        self.assertFalse(pin.exists() or renamed.exists())

    def test_real_83_alias_protects_both_output_and_reserved(self):
        root = self.root/"ProtectedParentDir"/"PaperBridge-Lite-Beta"
        root.mkdir(parents=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        short_name = kernel.GetShortPathNameW
        short_name.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        short_name.restype = wintypes.DWORD
        result = ctypes.create_unicode_buffer(32768)
        length = short_name(str(root), result, len(result))
        if not 0 < length < len(result) or (short := Path(result.value)) == root:
            self.skipTest("This temporary directory's volume has no generated 8.3 alias")
        self.assertEqual(short.resolve(strict=True), root.resolve(strict=True))
        for candidate, reserved in ((short/"new-out", root), (root/"new-out", short)):
            with self.subTest(alias=candidate, protected=reserved):
                with self.assertRaisesRegex(ValueError, "protected"):
                    delivery.inspect_destination(candidate, [reserved], self.task.name)
                with self.assertRaisesRegex(ValueError, "protected"):
                    delivery.export_reviewed(self.task, self.audit.name, candidate, [reserved])
        self.assertEqual(list(root.iterdir()), [])

    def test_absent_protected_root_equal_to_or_below_final_is_blocked(self):
        output = self.root/"parent"
        final = output/self.task.name
        for reserved in (final, final/"not-yet-created-vault"):
            with self.subTest(protected=reserved):
                with self.assertRaisesRegex(ValueError, "protected"):
                    delivery.inspect_destination(output, [reserved], self.task.name)
                with self.assertRaisesRegex(ValueError, "protected"):
                    delivery.export_reviewed(self.task, self.audit.name, output, [reserved])
        self.assertFalse(output.exists())
        allowed = output/"Separate-Vault"
        self.assertEqual(delivery.inspect_destination(output, [allowed], self.task.name), output)
        result = delivery.export_reviewed(self.task, self.audit.name, output, [allowed])
        self.assertEqual(Path(result["directory"]), final)
        self.assertFalse(allowed.exists())

    def test_staging_directory_does_not_create_a_protected_root(self):
        stem = self.dest/(".paperbridge-incomplete-"+"0"*32)
        with patch.object(delivery,"uuid4",return_value=SimpleNamespace(hex="0"*32)):
            with self.assertRaisesRegex(ValueError,"protected"):
                delivery.export_reviewed(self.task,self.audit.name,self.dest,[stem])
        self.assertTrue(self.dest.is_dir())
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_device_names_are_refused_in_paths_direct_export_and_cli(self):
        entry = self.fixture.entry()
        for name in ("CON","nul","COM1","LPT9","AUX","PRN"):
            with self.subTest(device=name):
                with self.assertRaisesRegex(ValueError,"run identity"):
                    delivery.inspect_destination(self.dest,[],name)
                with self.assertRaisesRegex(ValueError,"run identity"):
                    delivery.export_reviewed(self.task.with_name(name),self.audit.name,self.dest,[])
                with patch.object(sys,"argv",["entry.py","export",name,"--reviewed",self.audit.name]):
                    with self.assertRaisesRegex(ValueError,"run identity"):
                        entry.main()
        with self.assertRaisesRegex(ValueError,"invalid Windows path"):
            delivery.inspect_destination(self.dest/"CON.txt",[],self.task.name)
        self.assertFalse(self.dest.exists())

    def test_trailing_dot_or_space_refused_before_windows_normalization(self):
        entry = self.fixture.entry()
        for value in (str(self.dest)+" ", str(self.dest)+".", str(self.root/"inner. "/ "leaf")):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError,"invalid Windows path"):
                    delivery.inspect_destination(value,[],self.task.name)
                with patch.object(sys,"argv",["entry.py","export",self.task.name,"--reviewed",self.audit.name,"--output-dir",value]):
                    with self.assertRaisesRegex(ValueError,"invalid Windows path"):
                        entry.main()
        self.assertFalse(self.dest.exists())

    def test_real_case_variant_and_old_case_spelling_preserve_complete_receipt(self):
        output = self.root/"MixedCaseOutput"
        original = self.fixture.export(output)
        receipt = self.receipt()
        old = delivery.read_json(receipt)
        old["directory"] = old["directory"].lower()
        for item in old["files"].values():
            item["path"] = item["path"].lower()
        atomic_json(receipt,old)
        saved = receipt.read_bytes()
        with patch.object(delivery,"copy_pdf",side_effect=AssertionError("same directory must not recopy")):
            recovered = self.fixture.export(self.root/"mixedcaseoutput")
        self.assertEqual(recovered["directory"],old["directory"])
        self.assertEqual(recovered["directory_identity"],original["directory_identity"])
        self.assertEqual(receipt.read_bytes(),saved)

    def test_equal_case_variant_recovers_prepared_without_copy(self):
        real = delivery.atomic_json
        output = self.root/"MixedCaseOutput"

        def after_rename_fail(path,data):
            if data["status"] == "complete":
                raise OSError("complete receipt interrupted")
            real(path,data)

        with patch.object(delivery,"atomic_json",after_rename_fail), self.assertRaisesRegex(OSError,"interrupted"):
            self.fixture.export(output)
        self.assertEqual(delivery.read_json(self.receipt())["status"],"prepared")
        with patch.object(delivery,"copy_pdf",side_effect=AssertionError("recovery must not recopy")):
            recovered = self.fixture.export(self.root/"mixedcaseoutput")
        self.assertEqual(recovered["status"],"complete")
        self.assertEqual(Path(recovered["directory"]).parent,output)

    def test_stage_and_final_are_held_at_the_verification_boundaries(self):
        atomic = delivery.atomic_json
        phases = []

        def observe(path,data):
            if data["status"] in ("prepared","complete"):
                candidate = Path(data.get("staging",data["directory"]))
                barred = candidate.with_name("should-not-move-"+data["status"])
                with self.assertRaises(PermissionError) as blocked:
                    candidate.rename(barred)
                self.assertEqual(blocked.exception.winerror,32)
                if data["status"] == "complete":
                    pdf = Path(data["files"]["zh"]["path"])
                    with self.assertRaises(PermissionError):
                        with pdf.open("r+b"):
                            self.fail("A validated PDF was writable before receipt commit")
                phases.append(data["status"])
            return atomic(path,data)

        with patch.object(delivery,"atomic_json",observe):
            self.assertEqual(self.fixture.export()["status"],"complete")
        self.assertEqual(phases,["prepared","complete"])

    def test_stage_identity_substitution_during_rename_does_not_complete(self):
        rename = Path.rename

        def replace_stage(source,final):
            original = rename(source,source.with_name("original-staged"))
            source.mkdir()
            for item in original.iterdir():
                shutil.copyfile(item,source/item.name)
            return rename(source,final)

        with patch.object(Path,"rename",replace_stage):
            with self.assertRaisesRegex(FileExistsError,"directory identity"):
                self.fixture.export()
        prepared = delivery.read_json(self.receipt())
        self.assertEqual(prepared["status"],"prepared")
        self.assertNotEqual(delivery.directory_identity(self.dest/self.task.name),prepared["directory_identity"])
        with self.assertRaisesRegex(FileExistsError,"directory identity"):
            self.fixture.export()
        self.assertEqual(delivery.read_json(self.receipt())["status"],"prepared")

    def test_replaced_stage_is_preserved_after_failed_rename(self):
        rename = Path.rename
        attempted = []

        def inject(stage,final):
            rename(stage,stage.with_name("original-staged"))
            stage.mkdir()
            (stage/"foreign.pdf").write_bytes(b"unrelated")
            attempted.append(stage)
            raise PermissionError("injected transfer failure")

        with patch.object(Path,"rename",inject), self.assertRaisesRegex(PermissionError,"transfer failure"):
            self.fixture.export()
        self.assertEqual((attempted[0]/"foreign.pdf").read_bytes(),b"unrelated")
        self.assertFalse((self.dest/self.task.name).exists())
        self.assertEqual(delivery.read_json(self.receipt())["status"],"prepared")

    def test_post_rename_content_change_never_completes(self):
        rename = Path.rename

        def mutate(stage,final):
            result = rename(stage,final)
            next(final.glob("*.pdf")).write_bytes(b"modified after rename")
            return result

        with patch.object(Path,"rename",mutate), self.assertRaisesRegex(ValueError,"PDF bytes differ"):
            self.fixture.export()
        self.assertEqual(delivery.read_json(self.receipt())["status"],"prepared")

    def test_internal_job_status_mode_and_binding_are_required_in_library(self):
        path = self.task/"run-receipt.json"
        original = self.fixture.successful_job()
        for change in ({"exit_code":1},{"members_after_root_exit":["pid:1"]},
                       {"remaining_at_job_close":["pid:2"]},{"resource_mode":"low-memory"}):
            with self.subTest(change=change):
                atomic_json(path,{**original,**change})
                with self.assertRaisesRegex(ValueError,"no longer binds"):
                    self.fixture.export()
                self.fixture.set_readback()
                with self.assertRaisesRegex(ValueError,"Job failed|different resource modes"):
                    self.fixture.export()
                atomic_json(path,original)
                self.fixture.set_readback()
        self.assertFalse(self.dest.exists())

    def test_legacy_check_requires_local_recheck_and_is_preserved(self):
        path = self.audit/"readback-binding.json"
        legacy = delivery.read_json(path)
        legacy["schema"] = 1
        del legacy["inputs"]["run-receipt.json"]
        atomic_json(path,legacy)
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError,"local check again"):
            self.fixture.export()
        self.assertFalse(self.dest.exists())
        self.assertEqual(path.read_bytes(),before)
