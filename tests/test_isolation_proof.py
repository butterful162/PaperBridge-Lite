"""Exercise real PDF isolation independently of layout network predictions."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import preserve as p
from preserve import pdf


class IsolationProofTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "chart.pdf"
        self.output = self.source.with_name("cleared.pdf")
        self.box = pdf.Rect(35, 45, 165, 118)
        with pdf.open() as doc:
            page = doc.new_page(width=220, height=200)
            page.draw_rect(self.box, fill=(0, .3, .7))
            page.insert_text((40, 88), "Axis label")
            page.insert_text((38, 145), "Figure 4: Weekly sample.")
            doc.save(self.source)

    def test_render_and_verification_use_independent_documents(self):
        seen = []

        def detect(page, model):
            seen.append(page.parent)
            page.get_pixmap(matrix=pdf.Matrix(1.5, 1.5))
            return [("figure", self.box)]

        verify = p.verify_isolation

        def check(original, *args, **kwargs):
            self.assertIsNot(original.parent, seen[0])
            return verify(original, *args, **kwargs)

        evidence = []
        with patch.object(p, "visual_boxes", detect), patch.object(p, "verify_isolation", check):
            _, _, _, _, refused, _ = p.prepare(self.source, self.output, None, region_evidence=evidence)
        self.assertFalse(refused)
        self.assertTrue(evidence[0]["pixel_checks_exact"])
        self.assertEqual(evidence[0]["pixel_check_scales"], [1, 2, 3])
        with pdf.open(self.output) as cleared:
            self.assertIn("Weekly sample.", cleared[0].get_text())
            self.assertNotIn("Axis label", cleared[0].get_text())

    def test_successful_extraction_without_proof_is_rejected(self):
        with patch.object(p, "visual_boxes", return_value=[("figure", self.box)]), \
                patch.object(p, "verify_isolation", return_value=None) as verify:
            plans, _, _, _, refused, _ = p.prepare(self.source, self.output, None)
        self.assertTrue(verify.called)
        self.assertFalse(plans)
        self.assertTrue(refused)
        with pdf.open(self.output) as cleared:
            self.assertIn("Axis label", cleared[0].get_text())

    def test_only_newly_cleared_exterior_allows_deferred_proof(self):
        source = self.source.with_name("pair.pdf")
        table = pdf.Rect(25, 20, 185, 90)
        image = pdf.Rect(30, 145, 180, 235)
        with pdf.open() as doc:
            page = doc.new_page(width=220, height=280)
            page.insert_text((36, 55), "Header")
            page.draw_rect(table)
            pixels = pdf.Pixmap(pdf.csRGB, pdf.IRect(0, 0, 100, 60), False)
            pixels.clear_with(60)
            page.insert_image(image, pixmap=pixels)
            doc.save(source)
        verify = p.verify_isolation

        def check(original, current, box, *args):
            if box.contains(table) and current.get_image_info():
                return None
            return verify(original, current, box, *args)

        evidence = []
        with patch.object(p, "visual_boxes", return_value=[("table", table)]), \
                patch.object(p, "subthreshold_visual_boxes", return_value=[("figure", .7, image)]), \
                patch.object(p, "verify_isolation", check):
            _, _, _, _, refused, _ = p.prepare(source, self.output, None, region_evidence=evidence)
        self.assertFalse(refused)
        self.assertEqual([r["method"] for r in evidence], ["subthreshold_visual_recovery", "automatic_cascade"])
        self.assertTrue(all(r["pixel_checks_exact"] for r in evidence))
