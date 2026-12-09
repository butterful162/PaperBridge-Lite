"""Actual region failures and encoded units must stop before the cloud backend."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from examples.synthetic_regions import DETECTED, fixture
from pypdf import PdfReader
from preserve import form_isolation, pdf, prepare, restore
from run import live_candidates, read_bound_regions, run


class ScopeTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.source, self.manifest = fixture(self.folder)

    def see_scope(self, task):
        return json.loads((task / "scope.json").read_text(encoding="utf-8"))

    def test_actual_unresolved_region_blocks_translate_and_resume_before_backend(self):
        for name, continuation in (("translate", None), ("resume", {"synthetic": True})):
            with (
                self.subTest(name=name),
                patch("run.stage_assets"),
                patch("run.load_upstream", return_value=(None, None, None, Mock())),
                patch("preserve.visual_boxes", return_value=[("figure", pdf.Rect(DETECTED))]),
                patch("run.with_service") as upstream,
                patch("siwc_backend.SubscriptionBackend") as provider,
                patch("live.resume_candidates") as resume,
            ):
                task = self.folder / name
                task.mkdir()
                with self.assertRaisesRegex(RuntimeError, "SCOPE_BLOCKED before source collection"):
                    run(self.source, None, task, live=True, continuation=continuation, subscription=Mock())
                scope = self.see_scope(task)
                self.assertEqual(scope["safety"]["status"], "SCOPE_BLOCKED")
                self.assertEqual(scope["refused"][0]["role"], "figure")
                self.assertFalse((task / "endpoint.jsonl").exists())
                upstream.assert_not_called()
                provider.assert_not_called()
                resume.assert_not_called()

    def test_diagnostic_nul_plan_keeps_source_but_does_not_authorize_translation(self):
        original_wire = "Chart \x00<\x002"

        def collect(service, *args):
            service.observed[original_wire] = None
            return ()

        geometry = {"refused": [], "bibliography_ambiguous": []}
        with (patch("run.with_service", collect),
              patch("siwc_backend.SubscriptionBackend") as provider,
              patch("live.resume_candidates") as resume):
            live_candidates(self.source, self.folder, self.source, "1", None, None,
                            None, [], [], collect_plan=True, scope=geometry)
            saved = json.loads((self.folder/"collected-units.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["translate"], [original_wire])
            self.assertEqual(self.see_scope(self.folder)["safety"]["nul_units"][0]["count"], 2)
            for index, options in enumerate(({"subscription": Mock()}, {"continuation": {"previous": True}})):
                task = self.folder / f"fresh-{index}"
                task.mkdir()
                with self.assertRaisesRegex(RuntimeError, "SCOPE_BLOCKED before translation or resume"):
                    live_candidates(self.source, task, self.source, "1", None, None,
                                    None, [], [], scope=geometry, **options)
            provider.assert_not_called()
            resume.assert_not_called()

    def test_reviewed_figure_manifest_is_tied_to_actual_refusal(self):
        declaration = json.loads(self.manifest.read_text(encoding="utf-8"))
        detected = (50, 100, 260, 174)
        declaration["regions"][0].update(role="figure", detected_rect=detected)
        self.manifest.write_text(json.dumps(declaration), encoding="utf-8")
        manifest = read_bound_regions(self.manifest, self.source)
        evidence = []
        detections = [("figure", pdf.Rect(detected)), ("figure_caption", pdf.Rect(55, 71, 219, 103))]
        with patch("preserve.visual_boxes", return_value=detections):
            _, _, _, _, refused, _ = prepare(self.source, self.folder/"cleared.pdf", None,
                                            bound_regions=manifest, region_evidence=evidence)
            self.assertEqual(evidence[0]["method"], "reviewed_manifest")
            self.assertFalse(refused)
            partial = {**manifest[0], "rect": [52, 106, 258, 134]}
            with self.assertRaisesRegex(ValueError, "leaves original figure paint"):
                prepare(self.source, self.folder/"cleared.pdf", None, bound_regions=[partial])
        with patch("preserve.visual_boxes", return_value=[("figure", pdf.Rect(DETECTED))]):
            with self.assertRaisesRegex(ValueError, "leaves original figure paint"):
                prepare(self.source, self.folder/"cleared.pdf", None,
                        bound_regions=[{**manifest[0], "detected_rect": list(DETECTED)}])
        with patch("preserve.visual_boxes", return_value=[]):
            with self.assertRaisesRegex(ValueError, "current isolation refusal"):
                prepare(self.source, self.folder/"cleared.pdf", None, bound_regions=manifest)

    def test_complete_native_form_and_adjacent_caption_remain_separate(self):
        original = self.folder / "synthetic-form.pdf"
        with pdf.open() as picture, pdf.open() as doc:
            inner = picture.new_page(width=160, height=60)
            inner.draw_rect(pdf.Rect(1, 1, 159, 59), width=1)
            inner.insert_text((15, 30), "Native label")
            page = doc.new_page(width=300, height=260)
            page.show_pdf_page(pdf.Rect(39, 45, 199, 105), picture, 0)
            page.insert_text((40, 123), "Figure 1. External caption.")
            page.insert_text((40, 175), "This is source prose.")
            doc.save(original)
        detected = pdf.Rect(44, 46, 196, 104)
        with pdf.open(original) as old:
            page = old[0]
            repaired = form_isolation(page, page, PdfReader(original), detected,
                                     lambda box: box.y1 < 110)
            self.assertIsNotNone(repaired)
            box, carrier, cut, proof = repaired
            self.assertEqual(proof["pixel_check_scales"], [1, 2, 3])
            self.assertGreater(proof["glyph_count"], 0)
            with pdf.open(stream=carrier, filetype="pdf") as native:
                self.assertEqual(native[0].get_text().strip(), "Native label")
            self.assertIsNone(form_isolation(page, page, PdfReader(original), detected,
                                            lambda box: box.y1 < 100))
        cleared = self.folder / "cleared-form.pdf"
        cleared.write_bytes(cut)
        restored = self.folder / "restored-form.pdf"
        restore(cleared, original, {1: [("figure", box, carrier)]}, [], restored, (), {}, None)
        with pdf.open(restored) as doc:
            self.assertIn("Figure 1. External caption.", doc[0].get_text())
            self.assertIn("This is source prose.", doc[0].get_text())
