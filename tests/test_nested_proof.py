"""Fail closed unless a single, verified carrier owns the complete nested content."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import preserve as p
from preserve import pdf


class NestedProofTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "readings.pdf"
        self.output = self.source.with_name("out.pdf")
        self.inner = pdf.Rect(38, 52, 265, 146)
        self.outer = pdf.Rect(38, 38, 312, 290)
        with pdf.open() as doc:
            doc.new_page(width=360, height=360)
            page = doc.new_page(width=360, height=360)
            for top in (40, 183):
                page.insert_text((45, top+14), "Block of readings")
                for y in (top, top+20, top+105):
                    page.draw_line((40, y), (310, y))
                for row in range(4):
                    page.insert_text((48, top+36+row*15), f"{row+1}                 entry              {row+5}")
            doc.save(self.source)

    def prepare(self, outer_confidence=.62):
        candidates = [("table", .81, self.inner)]
        if outer_confidence:
            candidates.append(("table", outer_confidence, self.outer))
        evidence = []
        with patch.object(p, "visual_boxes", return_value=[]), \
                patch.object(p, "subthreshold_visual_boxes", side_effect=[[], candidates]):
            plans, _, _, _, refused, _ = p.prepare(self.source, self.output, None, region_evidence=evidence)
        return plans, refused, evidence

    def test_later_complete_region_audits_failure_and_order_is_safe(self):
        plans, refused, evidence = self.prepare()
        self.assertFalse(refused)
        self.assertEqual(len(plans[2]), 1)
        record, = evidence[0]["resolved_nested"]
        self.assertEqual(record["detected_rect"], list(self.inner))
        self.assertEqual(record["refusal"]["kind"], "subthreshold_recovery_failed")
        self.assertTrue(record["refusal"]["reasons"])
        self.assertTrue(record["reason"])
        earlier, refused, proof = self.prepare(.84)
        self.assertFalse(refused)
        self.assertEqual(len(earlier[2]), 1)
        self.assertEqual(proof[0]["glyph_count"], evidence[0]["glyph_count"])
        self.assertNotIn("resolved_nested", proof[0])

    def test_unprotected_table_remains_blocked(self):
        _, refused, _ = self.prepare(None)
        self.assertTrue(any(r.get("kind") == "subthreshold_recovery_failed" for r in refused))

    def test_no_merge_on_incomplete_or_unrelated_evidence(self):
        plans, _, evidence = self.prepare()
        proof, = evidence
        refusal = proof.pop("resolved_nested")[0]["refusal"]
        role, box, data = plans[2][0]
        with pdf.open(self.source) as src, pdf.open(self.output) as cleared:
            def blocked(label, *, row=refusal, raw=self.inner, entries=plans, records=evidence, caps=()):
                with self.subTest(label):
                    remaining = [row]
                    p._reconcile_nested(src, cleared, entries, remaining, [(row, raw)], {2: caps}, records)
                    self.assertEqual(remaining, [row])
                    self.assertNotIn("resolved_nested", proof)

            blocked("wrong page", row={**refusal, "page": 1})
            blocked("wrong role", row={**refusal, "role": "figure"})
            blocked("wrong kind", row={**refusal, "kind": "unprotected_visual_image"})
            blocked("raw protrudes", raw=pdf.Rect(10, 50, 200, 100))
            blocked("snap protrudes", row={**refusal, "rect": [30, 50, 200, 100]})
            blocked("two halves", entries={2: [(role, pdf.Rect(36, 36, 150, 292), data),
                                                (role, pdf.Rect(150, 36, 314, 292), data)]})
            blocked("ambiguous owner", entries={2: plans[2] * 2})
            blocked("missing proof", records=[])
            blocked("wrong carrier", records=[{**proof, "carrier_sha256": "0"*64}])
            blocked("partial scales", records=[{**proof, "pixel_check_scales": [2, 3]}])
            blocked("pixel drift", records=[{**proof, "exterior_max_deltas": [1, 0, 0]}])
            blocked("glyph drift", records=[{**proof, "glyph_count": 0}])
            blocked("caption obligation", caps=[[40, 295, 301, 311]])
            blocked("caption anchor", row={**refusal, "witnesses": ["caption_anchored"]})
            cleared[1].draw_rect(pdf.Rect(60, 75, 65, 80), fill=(0, 0, 0))
            blocked("residual paint")
            with pdf.open(self.output) as cleared:
                src[1].draw_line((280, 60), (box.x1+20, 60))
                blocked("clipped rule")
            with pdf.open(self.source) as src, pdf.open(self.output) as cleared:
                src[1].insert_text((45, 26), "External heading")
                blocked("unprotected heading")
