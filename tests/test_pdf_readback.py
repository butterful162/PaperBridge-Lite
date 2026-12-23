"""Production check, binding and isolated pair export with synthetic PDF inputs."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import pymupdf as pdf

import check
import delivery
import pdf_readback
from pdf_optimization_receipt import ALGORITHM
from diagnostics import atomic_json
from paperbridge.daily.resources import LOW_MEMORY, MODE_ENV
from preserve import finish
from recovery import hash_file, scope_identity
from service import fingerprint
from test_pdf_text_mapping import fixture


def read(path):
    return json.loads(path.read_bytes())


def build(root, *, simulated_job=True, formula=None, optimize=False):
    task = root/"TEST_ONLY-work"/"TEST_ONLY-readback"
    out = task/"pdf"
    out.mkdir(parents=True)
    source, translated = task/"source.pdf", task/"translated.pdf"
    text = "Signal -9.00% 12 kg"
    zone = {"role": "figure", "rect": [10, 80, 240, 117]}
    for zh, path in ((False, source), (True, translated)):
        with pdf.open() as doc:
            page = doc.new_page(width=260, height=130)
            page.insert_text((15, 24), "Signal" if not zh else "译文", fontname="china-s" if zh else "helv")
            page.insert_text((15, 55), "-9.00% 12 kg")
            page.insert_text((15, 105), "Protected Figure")
            if formula:
                formula(page, zh)
            with pdf.open(stream=fixture(), filetype="pdf") as font:
                page.show_pdf_page(pdf.Rect(110, 0, 200, 50), font, 0)
            page = doc.new_page(width=260, height=130)
            page.insert_text((15, 40), "References in English")
            doc.new_page(width=260, height=130).draw_rect((20, 20, 70, 50), fill=(0, 0, 0))
            doc.save(path)
    paths = [out/"paper.TEST_ONLY.zh.pdf", out/"paper.TEST_ONLY.en-zh.pdf"]
    finish(translated, source, {}, [2], paths, task, [], live=True,
           lossless_resource=LOW_MEMORY if optimize else None)
    scope = {"regions": {"1": [zone]}, "bibliography_only_pages": [2], "safety": {"status": "SCOPE_SAFE"}}
    plan = {"local_lines": [], "selected_pages": "1,3", "scope_status": "SCOPE_SAFE",
            "source_sha256": hash_file(source), "natural_language_units": 1}
    job = {"exit_code": 0, "error": None, "resource_mode": LOW_MEMORY.name,
           "members_after_root_exit": [], "remaining_at_job_close": []}
    reviewed = {text: "译文 -9.00% 12 kg"}
    atomic_json(task/"scope.json", scope)
    atomic_json(task/"translation-plan.json", plan)
    atomic_json(task/"approved-plan.json", {"layout_plan": fingerprint(plan),
                "scope": fingerprint(scope_identity(scope)), "logical": list(reviewed), "source_sha256": hash_file(source)})
    atomic_json(task/"reviewed.json", reviewed)
    atomic_json(task/"validated-wire.json", reviewed)
    if simulated_job:
        atomic_json(task/"run-receipt.json", job)
    atomic_json(task/"document-term-audit.json", {"status": "CHECKED", "findings": [], "unresolved_units": [],
                                                 "candidate_sha256": fingerprint(list(reviewed.items()))})
    atomic_json(task/"endpoint.jsonl", {"input": [text], "output": list(reviewed.values())})
    files = {kind: {"path": str(p), "bytes": p.stat().st_size, "sha256": hash_file(p)}
             for kind, p in zip(("zh", "en-zh"), paths, strict=True)}
    atomic_json(task/"result.json", {"status": "TEST_ONLY_LAYOUT_PRODUCED", "layout_receipt_schema": 3,
                "source": str(source), "source_sha256": hash_file(source), "files": files,
                "task_options": {"pdf_optimization":ALGORITHM} if optimize else {},
                "page_scope": "1,3", "bibliography_bypass": [2], "resource_mode": LOW_MEMORY.name,
                "readback_inputs": pdf_readback.layout_inputs(task, True),
                "document_term_audit_sha256": hash_file(task/"document-term-audit.json"),
                "finishing_sha256": hash_file(task/"finishing.json")})
    return task


def readback(task, audit):
    inputs = delivery.check_digest(task)
    with patch.object(sys, "argv", ["check", str(task), "--review-checks", str(audit/"review-checks.json")]), \
            patch.dict("os.environ", {MODE_ENV: LOW_MEMORY.name}):
        check.main()
    shutil.copyfile(task/"run-receipt.json", audit/"run-receipt.json")
    delivery.bind_readback(task, audit, inputs)
    return delivery.reviewed_layout(task, audit.name)


class ReadbackTests(unittest.TestCase):
    def prepare(self, *, optimize=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.task = build(self.root, optimize=optimize)
        self.out = self.root/"TEST_ONLY-exports"
        self.audit = self.task/("skill-readback-"+uuid4().hex[:10])
        self.audit.mkdir()

    def export(self):
        return delivery.export_reviewed(self.task, self.audit.name, self.out, [self.task.parent])

    def absent(self):
        self.assertFalse((self.out/self.task.name).exists())
        self.assertFalse(list((self.task/"exports").glob("*.json")))

    def rejected(self, expected):
        with self.assertRaisesRegex(ValueError, expected) as caught:
            readback(self.task, self.audit)
        print("readback rejected", caught.exception)
        with self.assertRaises((ValueError, OSError)):
            self.export()
        self.absent()

    def mutate(self, side, fn, rebind=True):
        layout = read(self.task/"result.json")
        item = layout["files"]["zh" if side == "mono" else "en-zh"]
        path = Path(item["path"])
        with pdf.open(path) as doc:
            fn(doc, 260 if side == "right" else 0)
            raw = doc.tobytes()
        path.write_bytes(raw)
        if rebind:
            item.update(bytes=len(raw), sha256=hash_file(path))
            atomic_json(self.task/"result.json", layout)

    def modify(self, name, fn):
        path = self.task/name
        data = read(path)
        fn(data)
        atomic_json(path, data)
        if name in ("finishing.json", "document-term-audit.json"):
            self.modify("result.json", lambda d: d.update({name.split(".")[0].replace("-", "_")+"_sha256": hash_file(path)}))

    def test_rehearsal_and_bound_export(self):
        self.prepare()
        _, count, binding = readback(self.task, self.audit)
        self.assertEqual((count, binding["schema"]), (3, 3))
        report = read(self.audit/"review-checks.json")
        self.assertEqual([p["role"] for p in report["pages"]], ["translate", "preserved", "no_body"])
        self.assertTrue(report["source_anomalies"][0]["unknown"])
        with self.assertRaisesRegex(ValueError, "isolated rehearsal"):
            delivery.export_reviewed(self.task, self.audit.name, self.root/"other", [])
        result = self.export()
        self.assertEqual((result["schema"], result["status"]), (3, "complete"))
        self.assertEqual(result["readback_sha256"], hash_file(self.audit/"readback-binding.json"))
        self.assertEqual(len(list((self.out/self.task.name).glob("*.pdf"))), 2)
        self.assertEqual(read(Path(result["receipt"]))["status"], "complete")

    def test_missing_translation(self):
        self.prepare()
        def english(doc, dx):
            page = doc[0]
            page.add_redact_annot((dx+10, 4, dx+85, 31))
            page.apply_redactions()
            page.insert_text((dx+15, 24), "Signal")
        for side in ("mono", "right"):
            self.mutate(side, english)
        self.rejected("page 1 mono untranslated")

    def test_preserved_ink(self):
        for side in pdf_readback.VIEWS:
            with self.subTest(side=side):
                self.prepare()
                self.mutate(side, lambda doc, x: doc[1].draw_rect(
                    (x+10, 60, x+25, 81), color=None, fill=(0, 0, 0)))
                self.rejected(f"page 2 page {side} pixels .*'delta_gt_16': 1260")

    def test_right_viewport_preserves_real_damage(self):
        for defect in ("shift", "occlusion", "clip"):
            with self.subTest(defect=defect):
                self.prepare()

                def damage(doc, dx):
                    page = doc[2]  # Graphics only, so text cannot mask the pixel rejection.
                    if defect == "occlusion":
                        page.draw_rect((dx+30, 30, dx+40, 40), color=None, fill=(1, 1, 1))
                        return
                    form, = (xref for xref, _, parent, box in page.get_xobjects()
                             if not parent and box[0] == dx)
                    op = b"1 0 0 1 0.5 0 cm" if defect == "shift" else b"0 0 60 130 re W n"
                    doc.update_stream(form, b"q " + op + b" " + doc.xref_stream(form) + b" Q")

                self.mutate("right", damage)
                self.rejected(r"page 3 page right pixels .*'delta_gt_16': [1-9]\d*")

    def test_right_viewport_is_private_and_requires_exact_origin(self):
        with pdf.open() as original, pdf.open() as dual:
            source = original.new_page(width=260, height=130)
            sheet = dual.new_page(width=520, height=130)
            before = sheet.cropbox
            with pdf_readback.render_view(source, sheet, 260) as view:
                self.assertEqual(view.rect, source.rect)
                self.assertEqual(sheet.cropbox, before)
            self.assertEqual(sheet.cropbox, before)
            with self.assertRaisesRegex(ValueError, "viewport geometry"):
                pdf_readback.protected_pix(source, sheet, source.rect, 260.5, check.pix)
            sheet.set_cropbox(pdf.Rect(0, 0, 519.5, 130))
            with self.assertRaisesRegex(ValueError, "viewport geometry"):
                pdf_readback.protected_pix(source, sheet, source.rect, 260, check.pix)
            sheet.set_mediabox(pdf.Rect(0, 0, 521, 130))
            sheet.set_cropbox(pdf.Rect(1, 0, 521, 130))
            with self.assertRaisesRegex(ValueError, "viewport geometry"):
                pdf_readback.protected_pix(source, sheet, source.rect, 260, check.pix)

    def test_numeric_and_unit(self):
        for target in ("900 12 kg", "9.00% 12 kg", "-9.00 12 kg", "-9.00% 12", "+9.00% 12 kg",
                       "-900% 12 kg", "-9.00% 12 Kg", "-9.00 %  12 kg"):
            with self.subTest(target=target):
                self.prepare()
                def replace(doc, x):
                    # Change one operand in situ, keeping text order and all other glyphs fixed.
                    old = b"-9.00% 12 kg".hex().encode()
                    refs = [ref for ref, *_ in doc[0].get_xobjects()
                            if b"/china-s" in doc.xref_stream(ref) and old in doc.xref_stream(ref)]
                    self.assertEqual(len(refs), 1)
                    doc.update_stream(refs[0], doc.xref_stream(refs[0]).replace(old, target.encode().hex().encode()))
                self.mutate("right", replace)
                if target == "-9.00 %  12 kg":
                    readback(self.task, self.audit)
                else:
                    self.rejected("page 1 page right semantic text")

    def test_plan_zone_and_unresolved(self):
        for name, change, reason in [
                ("scope.json", lambda d: d["regions"].clear(), "sealed plan"),
                ("translation-plan.json", lambda d: d.update(selected_pages="3"), "sealed plan"),
                ("finishing.json", lambda d: d["text_mapping"]["left"].update(unresolved=[{}]), "unresolved"),
                ("finishing.json", lambda d: d.pop("text_mapping"), "mapping evidence"),
                ("finishing.json", lambda d: d.update(schema=2), "finishing version"),
                ("result.json", lambda d: d.pop("layout_receipt_schema"), "downgrade"),
                ("result.json", lambda d: d.pop("readback_inputs"), "sealed plan"),
                ("result.json", lambda d: d.update(page_scope="3"), "selected page"),
                ("result.json", lambda d: d.update(status="REAL_LAYOUT_PRODUCED"), "requires a sealed task"),
                ("document-term-audit.json", lambda d: d.update(status="BLOCKED"), "terminology audit")]:
            with self.subTest(name=name, reason=reason):
                self.prepare()
                self.modify(name, change)
                self.rejected(reason)

    def test_final_text_layer_and_shift(self):
        for fault in ("unknown", "control", "left shift", "zone", "wrong mapping"):
            with self.subTest(fault=fault):
                self.prepare()
                def damage(doc, dx):
                    if fault == "left shift":
                        left = next(x for x, _, owner, box in doc[0].get_xobjects()
                                    if not owner and box[0] == 0)
                        doc.xref_set_key(left, "Matrix", "[1 0 0 1 3 0]")
                    elif fault == "wrong mapping":
                        font = next(x for x, _, _, _, resource, _ in doc[0].get_fonts() if resource == "One")
                        x = int(doc.xref_get_key(font, "ToUnicode")[1].split()[0])
                        blob = doc.xref_stream(x)
                        self.assertIn(b"<0004><0020>", blob)
                        doc.update_stream(x, blob.replace(b"<0004><0020>", b"<0004><002B>"))
                    elif fault == "zone":
                        doc[0].draw_rect((15, 83, 25, 88), color=None, fill=(0, 0, 0))
                    else:
                        with pdf.open(stream=fixture(), filetype="pdf") as bad:
                            if fault == "control":
                                bad.update_stream(bad[0].get_contents()[0],
                                                  b"BT /One 11 Tf 10 80 Td <0003> Tj ET")
                            doc[0].show_pdf_page(pdf.Rect(125, 33, 215, 83), bad, 0)
                self.mutate("left" if fault == "left shift" else "mono", damage)
                self.rejected({"left shift": "page 1 page left pixels",
                               "wrong mapping": "repaired ToUnicode stream missing",
                               "zone": "page 1 figure mono pixels",
                               "control": "mono text layer .*U\\+0003",
                               "unknown": "mono text layer .*unknown"}[fault])

    def test_evidence_cannot_be_omitted_even_if_rehashed(self):
        for change, reason in [
                (lambda c: c["pages"].pop(0), "page coverage"),
                (lambda c: c["pages"][1].update(page=1), "page 2 role"),
                (lambda c: c["actual_protected_regions"].clear(), "region coverage"),
                (lambda c: c["pages"][1]["areas"][0]["pixels"].pop("left"), "page 2 page evidence"),
                (lambda c: c.pop("dual_maps"), "incomplete or stale"),
                (lambda c: c["pages"][0].pop("dual_layer"), "page 1 role"),
                (lambda c: c.pop("schema"), "incomplete or stale")]:
            with self.subTest(reason=reason):
                self.prepare()
                readback(self.task, self.audit)
                path = self.audit/"review-checks.json"
                self.modify(path, change)
                self.modify(self.audit/"readback-binding.json", lambda b: b.update(checks_sha256=hash_file(path)))
                with self.assertRaisesRegex(ValueError, reason):
                    self.export()
                self.absent()

    def test_downgrade_and_stale_reviews(self):
        self.prepare()
        self.modify("finishing.json", lambda f: f.update(schema=2))
        self.modify("result.json", lambda r: (r.update(layout_receipt_schema=2), r.pop("readback_inputs")))
        self.rejected("PDF protocol downgrade")
        for change, reason in [
                (lambda: self.modify(self.audit/"readback-binding.json", lambda b: b.update(schema=2)), "local check"),
                (lambda: self.mutate("mono", lambda d, x: d[0].insert_text((5, 70), "late"), False), "PDF changed"),
                (lambda: self.modify("result.json", lambda d: d.update(changed=True)), "no longer binds"),
                (lambda: self.modify(self.audit/"review-checks.json", lambda d: d.clear()), "no longer binds")]:
            with self.subTest(reason=reason):
                self.prepare()
                readback(self.task, self.audit)
                change()
                with self.assertRaisesRegex(ValueError, reason):
                    self.export()
                self.absent()

    def test_changed_while_staging(self):
        self.prepare()
        readback(self.task, self.audit)
        original = delivery.copy_pdf

        def late_change(source, target):
            original(source, target)
            self.modify(self.audit/"review-checks.json", lambda c: c.update(changed=True))

        with patch.object(delivery, "copy_pdf", late_change), self.assertRaisesRegex(ValueError, "no longer binds"):
            self.export()
        self.absent()

    def test_skipped_identifier(self):
        self.prepare()
        self.modify("finishing.json", lambda f: f.update(identifier_wrap_skipped=[
            {"page": 1, "identifiers": ["ID"], "reason": "fixture"}]))
        self.rejected("split technical identifiers")

    def sealed_pair(self, optimize):
        from recovery import Chain

        self.prepare(optimize=optimize)
        layout = read(self.task/"result.json")
        config = dict(cache_identity={"source_sha256":layout["source_sha256"]},
                      source_path=layout["source"],resource_mode=LOW_MEMORY.name,
                      repairs=[],bound_regions=[],online=False)
        if optimize:
            config["pdf_optimization"] = ALGORITHM
        chain = Chain(self.task.parent,self.task.name)
        with chain.locked(create=True):
            chain.finish(chain.begin(self.task,config), self.task)
        _, _, binding = readback(self.task,self.audit)
        for name in ("approved-plan.json","validated-wire.json","reviewed.json","translation-plan.json"):
            self.assertEqual(binding["inputs"][name], hash_file(self.task/name))

    def test_optimization_and_mapping_share_the_final_pdf_identity(self):
        self.sealed_pair(True)
        self.assertEqual(self.export()["status"],"complete")

    def test_subscription_layout_seal_binds_wire_inputs_with_optimization_off(self):
        self.sealed_pair(False)
        atomic_json(self.task/"validated-wire.json", {"swapped":"wrong"})
        with self.assertRaisesRegex(ValueError,"Immutable task evidence|sealed plan"):
            self.export()
        self.absent()

    def test_reviewed_resume_freezes_local_plan_without_subscription(self):
        import os
        import run
        from recovery import Chain, load_plan

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prior = root/"work/rejected"
            prior.mkdir(parents=True)
            source, material = root/"original.pdf", root/"review.json"
            unit = "The output is correct."
            with pdf.open() as doc:
                doc.new_page().insert_text((50, 80), unit)
                doc.save(source)
            digest = hash_file(source)
            atomic_json(prior/"translation-plan.json", {"source_sha256": digest})
            atomic_json(prior/"run-receipt.json", {"error": None, "exit_code": 1, "remaining_at_job_close": []})
            atomic_json(prior/"reviewed.json", {})
            atomic_json(prior/"rejected.json", {unit: "numbers_changed"})
            review = {"source_sha256": digest, "prior_run": prior.name,
                      "prior_sha256": {k: hash_file(prior/k) for k in ("reviewed.json", "rejected.json")},
                      "local_repairs": {unit: {"source_page": 1, "source_anchors": [unit], "target": "输出正确。"}}}
            atomic_json(material, review)
            scope = {"regions": {}, "refused": [], "bibliography_ambiguous": []}

            def collect(service, *args):
                service.observed[unit] = None
                return ()

            def supervise(folder, command, **kwargs):
                self.assertNotIn("PAPERBRIDGE_INTERNAL_SIWC_APPROVAL", os.environ)
                self.assertIn("--worker", command)
                with patch("run.with_service", collect):
                    _, _, usage = run.live_candidates(source, folder, source, "1", "", None, None, [], (),
                        continuation=review, scope=scope, resource=LOW_MEMORY)
                self.assertEqual(usage["model_calls"], 0)
                return False  # Stop before layout. Never manufacture a delivery receipt.

            args = ["run", str(source), "--live", "--reviewed-continuation", str(material),
                    "--run-id", "local", "--low-memory"]
            with (patch.dict(os.environ), patch.object(sys, "argv", args), patch("run.HERE", root),
                  patch("run.supervise", supervise), patch("siwc.Sessions", side_effect=AssertionError)):
                self.assertEqual(run.main(), 2)
            folder = root/"work/local"
            chain = Chain.locate(folder.parent, folder.name)
            node = chain.verify(sealed_run=folder.name)
            config = node["identity"]["config"]
            self.assertIs(config["online"], False)
            self.assertEqual(config["continuation_sha256"], hash_file(material))
            self.assertEqual(config["prior_run"], prior.name)
            frozen = load_plan(folder, run.translation_policy(), config["cache_identity"])
            self.assertEqual(frozen["logical"], [unit])
            self.assertEqual(frozen["scope"], fingerprint(scope_identity(scope)))
            self.assertEqual(frozen["layout_plan"], fingerprint(read(folder/"translation-plan.json")))
            for name in ("approved-plan.json", "continuation.json", "chain.json"):
                path = folder/name
                data = path.read_bytes()
                path.unlink()
                with self.assertRaises((OSError, ValueError)):
                    chain.verify(sealed_run=folder.name)
                path.write_bytes(data)
