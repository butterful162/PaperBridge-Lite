"""Phase G2 positive and negative tests for tight caption boundaries, 1x recomposition, and independent readback."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pypdf import PdfReader

from check import read_caption_boundaries
from fixture_assets import assets
from preserve import (caption_records, complete_reviewed_table, delta, erase, finish, paint,
                      pdf, prepare, restore, safely_isolate, verify_isolation, verify_shared_scanline_isolation)


class GeneralityG2Tests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)

    def _below_subpixel_table_pdf(self, name="below-tight.pdf", *, gap=0.12):
        """Create a synthetic PDF whose table bottom ink (~120.15) and caption ink (~120.87) share 1x row 120."""
        path = self.folder / name
        font_file = str(assets() / "fonts" / "MaruBuri-Regular.ttf")

        def build(y_baseline):
            with pdf.open() as doc:
                page = doc.new_page(width=400, height=260)
                page.insert_font(fontname="tightcap", fontfile=font_file)
                for y in (60.0, 78.0):
                    page.draw_line((50, y), (350, y), width=0.6)
                # Stroke width 0.5 ends ink at 119.9 + 0.25 = 120.15 (inside 1x row 120, 2x row 240, 3x row 360)
                page.draw_line((160, 60.0), (160, 119.9), width=0.5)
                page.insert_text((55, 73), "Model          AP50", fontsize=9)
                page.insert_text((55, 98), "Baseline       41.2", fontsize=9)
                page.insert_text((55, 117), "Proposed       45.8", fontsize=9)
                page.insert_text((50, y_baseline), "Table 5. Tightly spaced caption below table.",
                                 fontname="tightcap", fontsize=9)
                page.insert_text((50, 175), "Independent prose paragraph below caption.", fontsize=10)
                doc.save(path)

        baseline = 127.85
        build(baseline)
        with pdf.open(path) as doc:
            page = doc[0]
            table_ink_y1 = max(pdf.Rect(r).y1 for k, r in page.get_bboxlog() if not k.endswith("-text"))
            cap = caption_records(page)[0]
            shift = (table_ink_y1 + gap) - cap["rect"].y0
        if abs(shift) > 0.005:
            build(baseline + shift)
        return path

    def _above_subpixel_table_pdf(self, name="above-tight.pdf", *, gap=0.40, table_y=100.90):
        """Create a synthetic PDF whose caption bottom sits `gap` pt above the table top ink."""
        path = self.folder / name
        font_file = str(assets() / "fonts" / "SourceHanSerifCN-Regular.ttf")

        def build(y_baseline):
            with pdf.open() as doc:
                page = doc.new_page(width=400, height=260)
                page.insert_font(fontname="tightcap", fontfile=font_file)
                page.insert_text((50, 40), "Independent prose above caption.", fontsize=10)
                page.insert_text((50, y_baseline), "Table 1. (gjpq) Main results with benchmark models.",
                                 fontname="tightcap", fontsize=9)
                for y in (table_y, 122.0, 160.0):
                    page.draw_line((50, y), (350, y), width=0.25)
                page.insert_text((55, 116), "Method         Score", fontsize=9)
                page.insert_text((55, 146), "Detector       88.4", fontsize=9)
                page.insert_text((50, 200), "Independent prose below table.", fontsize=10)
                doc.save(path)

        baseline = 97.5
        build(baseline)
        with pdf.open(path) as doc:
            page = doc[0]
            table_ink_y0 = min(pdf.Rect(r).y0 for k, r in page.get_bboxlog() if not k.endswith("-text"))
            cap = caption_records(page)[0]
            shift = (table_ink_y0 - gap) - cap["rect"].y1
        if abs(shift) > 0.005:
            build(baseline + shift)
        return path

    def test_below_subpixel_tight_table_isolates_and_passes_independent_post_layout_readback(self):
        source = self._below_subpixel_table_pdf("below-tight.pdf", gap=0.12)
        detected = pdf.Rect(50, 59.5, 350, 120.2)
        cleared = self.folder / "cleared.pdf"
        evidence = []
        with patch("preserve.visual_boxes", return_value=[("table", detected)]):
            plans, whole, _, _, refusals, _ = prepare(source, cleared, None, region_evidence=evidence)
        self.assertFalse(refusals)
        self.assertEqual(len(plans[1]), 1)
        role, box, carrier = plans[1][0]
        self.assertEqual(role, "table")
        self.assertEqual(evidence[0]["method"], "automatic_tight_caption_boundary")
        self.assertEqual(evidence[0]["shared_scanline"]["edge"], "bottom")
        self.assertEqual(evidence[0]["recombined_page_1x_max_delta"], 0)
        self.assertEqual(evidence[0]["interior_max_deltas"], [0, 0])
        self.assertEqual(evidence[0]["exterior_max_deltas"], [0, 0])
        self.assertTrue(evidence[0]["caption_boundary"])
        # Confirm full 1x isolation genuinely fails because row 120 is shared between table and caption
        with pdf.open(source) as orig, pdf.open(cleared) as clr:
            self.assertIsNone(verify_isolation(orig[0], orig[0], box, carrier, clr.tobytes(), scales=(1, 2, 3)))

        # Simulate translated page: English caption replaced with Chinese caption safely below `box`
        translated = self.folder / "translated.pdf"
        with pdf.open(cleared) as doc:
            page = doc[0]
            cap_rect = pdf.Rect(evidence[0]["caption_boundary"][0]["rect"])
            erase(page, cap_rect, images=0, graphics=0)
            page.insert_text((50, cap_rect.y1 + 4), "表 5：紧排中文表注独立译文。", fontname="china-s", fontsize=9)
            doc.save(translated)

        outputs = (self.folder / "zh.pdf", self.folder / "en-zh.pdf")
        scope = {"region_protection": {"regions": evidence}}
        finish(translated, source, plans, whole, outputs, self.folder, [], native_regions=evidence)
        with pdf.open(source) as orig, pdf.open(outputs[0]) as zh, pdf.open(outputs[1]) as dual:
            proof = read_caption_boundaries(orig, zh, dual, scope)
            self.assertEqual(len(proof), 1)
            self.assertTrue(proof[0]["shared_scanline"]["post_layout_verified_independently"])
            self.assertEqual(proof[0]["mono"]["maximum_delta_1_2_3"][1:], [0, 0])
            self.assertEqual(proof[0]["dual"]["maximum_delta_1_2_3"][1:], [0, 0])
            self.assertIn("表 5：紧排中文表注", zh[0].get_text())

            # Negative: post-layout tampering in zh.pdf MUST fail independent check.py even with pre-layout recomb=0!
            zh[0].insert_text((70, 95), "TAMPER")
            with self.assertRaisesRegex(ValueError, "changed after caption-boundary restoration"):
                read_caption_boundaries(orig, zh, dual, scope)

        # Negative: post-layout tampering in dual right-half MUST also fail independent check.py!
        with pdf.open(source) as orig, pdf.open(outputs[0]) as zh, pdf.open(outputs[1]) as dual:
            w = orig[0].rect.width
            dual[0].insert_text((w + 70, 95), "TAMPER")
            with self.assertRaisesRegex(ValueError, "changed after caption-boundary restoration"):
                read_caption_boundaries(orig, zh, dual, scope)

    def test_above_tight_caption_both_coarse_overlap_and_subpixel_seam(self):
        # Case A: Above caption with 2.0 pt ink gap where detected top overlaps caption >3% (like SET p.6 Table 1)
        coarse_pdf = self._above_subpixel_table_pdf("above-coarse.pdf", gap=2.0, table_y=101.4)
        detected_coarse = pdf.Rect(50, 95.5, 350, 161.0)
        evidence_a = []
        with patch("preserve.visual_boxes", return_value=[("table", detected_coarse)]):
            plans_a, whole_a, _, _, refusals_a, _ = prepare(
                coarse_pdf, self.folder / "cleared-a.pdf", None, region_evidence=evidence_a)
        self.assertFalse(refusals_a)
        self.assertEqual(evidence_a[0]["method"], "automatic_caption_boundary")
        self.assertEqual(evidence_a[0]["pixel_check_scales"], [1, 2, 3])
        self.assertNotIn("shared_scanline", evidence_a[0])

        # Case B: Above caption with 0.375 pt sub-pixel seam in 1x pixel row 100 -> top shared scanline
        sub_pdf = self._above_subpixel_table_pdf("above-subpixel.pdf", gap=0.375, table_y=100.95)
        detected_sub = pdf.Rect(50, 100.4, 350, 161.0)
        evidence_b = []
        with patch("preserve.visual_boxes", return_value=[("table", detected_sub)]):
            plans_b, whole_b, _, _, refusals_b, _ = prepare(
                sub_pdf, self.folder / "cleared-b.pdf", None, region_evidence=evidence_b)
        self.assertFalse(refusals_b)
        self.assertEqual(evidence_b[0]["method"], "automatic_tight_caption_boundary")
        self.assertEqual(evidence_b[0]["shared_scanline"]["edge"], "top")
        self.assertEqual(evidence_b[0]["recombined_page_1x_max_delta"], 0)
        self.assertEqual(evidence_b[0]["interior_max_deltas"], [0, 0])
        self.assertEqual(evidence_b[0]["exterior_max_deltas"], [0, 0])
        with pdf.open(sub_pdf) as orig, pdf.open(self.folder / "cleared-b.pdf") as clr:
            _, box_b, carrier_b = plans_b[1][0]
            self.assertIsNone(verify_isolation(orig[0], orig[0], box_b, carrier_b, clr.tobytes(), scales=(1, 2, 3)))

        outputs = (self.folder / "top-zh.pdf", self.folder / "top-en-zh.pdf")
        finish(self.folder / "cleared-b.pdf", sub_pdf, plans_b, whole_b, outputs, self.folder, [],
               native_regions=evidence_b)
        with pdf.open(sub_pdf) as orig, pdf.open(outputs[0]) as zh, pdf.open(outputs[1]) as dual:
            proof = read_caption_boundaries(orig, zh, dual, {"region_protection": {"regions": evidence_b}})
            self.assertEqual(len(proof), 1)
            self.assertEqual(proof[0]["shared_scanline"]["edge"], "top")
            self.assertTrue(proof[0]["shared_scanline"]["post_layout_verified_independently"])
            self.assertEqual(proof[0]["mono"]["maximum_delta_1_2_3"][1:], [0, 0])
            self.assertEqual(proof[0]["dual"]["maximum_delta_1_2_3"][1:], [0, 0])

    def test_negative_clipped_bottom_rule_and_caption_ink_overlap_are_rejected(self):
        # Negative 1: Cutting off a 0.4 pt bottom table rule MUST fail complete_reviewed_table & shared isolation
        source = self._below_subpixel_table_pdf("clip-rule.pdf", gap=0.14)
        with pdf.open(source) as doc:
            page = doc[0]
            # Add a bottom horizontal rule at y=120.25 and try a box ending 0.4 pt above it (y1=119.85)
            page.draw_line((50, 120.25), (350, 120.25), width=0.5)
            doc.save(self.folder / "clip-rule-2.pdf")
        source2 = self.folder / "clip-rule-2.pdf"
        detected = pdf.Rect(50, 59.5, 350, 120.4)
        short_box = pdf.Rect(48, 58, 352, 119.85)
        with pdf.open(source2) as doc:
            page = doc[0]
            self.assertFalse(complete_reviewed_table(page, detected, short_box))

        # Negative 2: Caption ink genuinely overlapping table bottom by 1.5 pt MUST refuse
        overlap_pdf = self._below_subpixel_table_pdf("ink-overlap.pdf", gap=-1.5)
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(50, 59.5, 350, 120.3))]):
            plans, _, _, _, refusals, _ = prepare(overlap_pdf, self.folder / "overlap-out.pdf", None)
        self.assertFalse(plans.get(1))
        self.assertEqual(len(refusals), 1)

    def test_negative_non_boundary_1x_tamper_and_post_layout_intrusion_are_rejected(self):
        source = self._below_subpixel_table_pdf("intrusion.pdf", gap=0.12)
        detected = pdf.Rect(50, 59.5, 350, 120.2)
        cleared = self.folder / "intrusion-cleared.pdf"
        evidence = []
        with patch("preserve.visual_boxes", return_value=[("table", detected)]):
            plans, _, _, _, refusals, _ = prepare(source, cleared, None, region_evidence=evidence)
        self.assertFalse(refusals)
        role, box, carrier = plans[1][0]
        cap_rect = pdf.Rect(evidence[0]["caption_boundary"][0]["rect"])

        # Negative A: Non-boundary interior tampering inside carrier MUST be rejected by verify_shared_scanline_isolation
        with pdf.open(stream=carrier, filetype="pdf") as bad_nat:
            bad_nat[0].draw_rect(pdf.Rect(100, 85, 115, 95), color=(0, 0, 0), fill=(0, 0, 0))
            tampered_carrier = bad_nat.tobytes()
        with pdf.open(source) as orig, pdf.open(cleared) as clr:
            self.assertIsNone(verify_shared_scanline_isolation(
                orig[0], orig[0], box, tampered_carrier, clr.tobytes(),
                edge="bottom", caption_rect=cap_rect, gap_pt=0.12,
            ))

        # Negative B: Post-layout translated Chinese caption intruding 2 pt up into table bottom MUST fail restore()!
        intruded = self.folder / "intruded.pdf"
        with pdf.open(cleared) as doc:
            doc[0].insert_text((55, box.y1 - 1.5), "侵入保护表区的译后题注", fontname="china-s", fontsize=9)
            doc.save(intruded)
        shared_map = {(1, role, tuple(box)): "bottom"}
        with self.assertRaisesRegex(ValueError, "occupied after typesetting"):
            restore(intruded, source, plans, [], self.folder / "invalid.pdf", (), {}, None,
                    shared_scanlines=shared_map)

        # Negative C: Forged shared_scanline on an integer-edge box MUST NOT bypass full 1x check
        int_pdf = self._above_subpixel_table_pdf("int-edge.pdf", gap=2.0, table_y=101.4)
        int_box = pdf.Rect(48, 99.0, 352, 162.0)
        with pdf.open(int_pdf) as orig:
            self.assertIsNone(verify_shared_scanline_isolation(
                orig[0], orig[0], int_box, carrier, orig.tobytes(),
                edge="top", caption_rect=pdf.Rect(50, 80, 350, 98), gap_pt=1.0,
            ))
        # Also verify check.py refuses forged shared_scanline when integer edge has a 1x boundary defect
        forged_evidence = []
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(50, 95.5, 350, 161.0))]):
            plans_i, whole_i, _, _, _, _ = prepare(
                int_pdf, self.folder / "int-cleared.pdf", None, region_evidence=forged_evidence)
        out_i = (self.folder / "int-zh.pdf", self.folder / "int-en-zh.pdf")
        finish(self.folder / "int-cleared.pdf", int_pdf, plans_i, whole_i, out_i, self.folder, [],
               native_regions=forged_evidence)
        forged_entry = {**forged_evidence[0], "recombined_page_1x_max_delta": 0,
                        "shared_scanline": {"edge": "top", "caption_rect": [50, 80, 350, 98], "gap_pt": 1.0}}
        with pdf.open(int_pdf) as orig, pdf.open(out_i[0]) as zh, pdf.open(out_i[1]) as dual:
            r_int = pdf.Rect(forged_entry["rect"])
            zh[0].draw_line((r_int.x0 + 5, r_int.y0 + 0.4), (r_int.x0 + 40, r_int.y0 + 0.4), color=(0, 0, 0), width=0.8)
            with self.assertRaisesRegex(ValueError, "changed after caption-boundary restoration"):
                read_caption_boundaries(orig, zh, dual, {"region_protection": {"regions": [forged_entry]}})


if __name__ == "__main__":
    unittest.main()
