"""Phase G1 positive and negative tests for region completeness, recall, and diagnostics."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from preserve import caption_records, delta, original_captions, paint, pdf, prepare, visual_detections
from recovery import scope_identity
from run import read_bound_regions, verify_bound_collection


def _png_bytes(color="navy", size=(80, 50)):
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class GeneralityG1Tests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)

    def test_line_and_multiformat_captions_reject_prose_wraps(self):
        source = self.folder / "captions.pdf"
        with pdf.open() as doc:
            page = doc.new_page(width=600, height=820)
            # 1. Merged subfigure label + Figure 1 caption
            page.insert_text((240, 60), "(b)", fontsize=10)
            page.insert_text((50, 71), "Figure 1. Typical examples at multiple altitudes.", fontsize=9)
            # 2. Merged numeric table row + centered Table 9 caption (tightly spaced)
            page.insert_text((50, 120), "Method    AP50    AP75    APs    APm    APl", fontsize=9)
            page.insert_text((50, 130), "5xAngle@3 42.0    35.5    39.3   35.7   36.0", fontsize=9)
            page.insert_text((65, 141), "Table 5. Results on altitude domains.", fontsize=9)
            # 3. Appendix lettered captions
            page.insert_text((50, 180), "Table A. Appendix comparison on VisDrone.", fontsize=9)
            page.insert_text((50, 210), "Figure B. Dynamic mask visualization.", fontsize=9)
            # 4. IEEE / Springer two-line caption without colon/period on line 1
            page.insert_text((180, 250), "TABLE I", fontsize=9)
            page.insert_text((60, 261), "PERFORMANCE COMPARISON ON BENCHMARK.", fontsize=9)
            # 5. Shared caption and continued caption
            page.insert_text((50, 300), "Tables 1 and 2. Joint ablation results.", fontsize=9)
            page.insert_text((50, 330), "Table 3 (continued). Additional model rows.", fontsize=9)
            # 6. Negative: prose wrap ending in bare "Fig. 2."
            page.insert_text((50, 400), "The complete architecture of the proposed module is displayed in", fontsize=10)
            page.insert_text((50, 412), "Fig. 2.", fontsize=10)
            # 7. Negative: mid-paragraph prose wrap "Fig. 5. Specifically..."
            page.insert_text((50, 460), "We present a lightweight detector whose framework is depicted in", fontsize=10)
            page.insert_text((50, 472), "Fig. 5. Specifically, we construct four convolutional stages", fontsize=10)
            # 8. Negative: mid-paragraph prose wrap "Fig. 6 (a). Model..."
            page.insert_text((50, 520), "We evaluate channel reduction using the FCOS detector trained in", fontsize=10)
            page.insert_text((50, 532), "Fig. 6 (a). Model performance with different settings is shown.", fontsize=10)
            # 9. Negative: prose mention & decimal numbering
            page.insert_text((50, 580), "Table 4 shows that our model improves accuracy substantially.", fontsize=10)
            page.insert_text((50, 610), "Fig. 2.1 illustrates the internal feature map.", fontsize=10)
            doc.save(source)

        with pdf.open(source) as doc:
            page = doc[0]
            records = caption_records(page)
            texts = [" ".join(r["text"].split()) for r in records]
            self.assertEqual(len(records), 7, texts)
            self.assertTrue(any(t.startswith("Figure 1. Typical") and "(b)" not in t for t in texts), texts)
            self.assertTrue(any(t.startswith("Table 5. Results") and "5xAngle@3" not in t for t in texts), texts)
            self.assertTrue(any(t.startswith("Table A.") for t in texts), texts)
            self.assertTrue(any(t.startswith("Figure B.") for t in texts), texts)
            self.assertTrue(any(t.startswith("TABLE I PERFORMANCE") for t in texts), texts)
            self.assertTrue(any(r["shared"] and "Tables 1 and 2." in r["text"] for r in records))
            self.assertTrue(any(r["continued"] and "Table 3 (continued)." in r["text"] for r in records))
            # Verify negative prose cases are absent
            for forbidden in ("Fig. 2.", "Fig. 5.", "Fig. 6 (a).", "Table 4 shows", "Fig. 2.1"):
                self.assertFalse(any(forbidden in t for t in texts), f"False positive caption: {forbidden}")
            # Verify get_text(clip=rect) == text invariant on every record
            for rect, text in original_captions(page):
                self.assertEqual(page.get_text(clip=rect), text)

    def test_subthreshold_table_recovery_snaps_rules_and_ignores_prose(self):
        source = self.folder / "subthreshold-table.pdf"
        with pdf.open() as doc:
            page = doc.new_page(width=420, height=340)
            # Ruled table whose top/bottom rules extend slightly beyond the raw YOLO box
            for y in (60, 78, 120):
                page.draw_line((45, y), (370, y), width=0.8)
            page.insert_text((55, 73), "Method             mAP       FPS", fontsize=9)
            page.insert_text((55, 95), "Baseline           31.2      42.0", fontsize=9)
            page.insert_text((55, 112), "Ours               35.8      48.5", fontsize=9)
            page.insert_text((50, 140), "Table 1. Detection comparison on benchmark.", fontsize=9)
            page.insert_text((50, 210), "This paragraph discusses the experimental setup in plain prose.", fontsize=10)
            page.insert_text((50, 224), "It has neither table rules nor multi-column tabular layout.", fontsize=10)
            doc.save(source)

        raw_table = pdf.Rect(50, 60, 365, 120)
        false_prose = pdf.Rect(48, 198, 375, 232)
        target = self.folder / "cleared.pdf"
        evidence, diag = [], []
        with (patch("preserve.visual_boxes", return_value=[]),
              patch("preserve.subthreshold_visual_boxes",
                    return_value=[("table", 0.82, raw_table), ("table", 0.42, false_prose)])):
            plans, _, _, _, refusals, _ = prepare(source, target, None,
                                                  region_evidence=evidence, diagnostics=diag)
        self.assertFalse(refusals)
        self.assertFalse(diag)
        self.assertEqual(len(plans[1]), 1)
        role, box, carrier = plans[1][0]
        self.assertEqual(role, "table")
        self.assertLessEqual(box.x0, 45.0)
        self.assertGreaterEqual(box.x1, 370.0)
        self.assertEqual(evidence[0]["method"], "subthreshold_visual_recovery")
        self.assertTrue(evidence[0]["pixel_checks_exact"])
        self.assertIn("caption_anchored", evidence[0]["witnesses"])
        self.assertIn("table_rules", evidence[0]["witnesses"])
        with pdf.open(source) as orig, pdf.open(target) as cleared, pdf.open(stream=carrier, filetype="pdf") as iso:
            self.assertEqual(delta(paint(orig[0], box), paint(iso[0], box)), 0)
            cleared_text = cleared[0].get_text()
            self.assertNotIn("Baseline", cleared_text)
            self.assertIn("Table 1. Detection comparison", cleared_text)
            self.assertIn("experimental setup in plain prose", cleared_text)

    def test_subthreshold_unisolatable_table_must_block_not_pass(self):
        source = self.folder / "crossing-table.pdf"
        with pdf.open() as doc:
            page = doc.new_page(width=420, height=280)
            # Draw a continuous long vertical line crossing from table directly through caption into prose
            for y in (60, 80, 120):
                page.draw_line((50, y), (350, y), width=0.8)
            page.draw_line((180, 58), (180, 210), width=0.8)
            page.insert_text((55, 74), "Model              Score", fontsize=9)
            page.insert_text((55, 102), "ModelA             90.1", fontsize=9)
            page.insert_text((50, 138), "Table 1. Crossing vector line cannot isolate.", fontsize=9)
            page.insert_text((50, 195), "Body prose crossed by vector stroke.", fontsize=10)
            doc.save(source)

        raw_table = pdf.Rect(50, 60, 350, 120)
        diag = []
        with (patch("preserve.visual_boxes", return_value=[]),
              patch("preserve.subthreshold_visual_boxes", return_value=[("table", 0.78, raw_table)])):
            plans, _, _, _, refusals, _ = prepare(source, self.folder / "out.pdf", None, diagnostics=diag)
        self.assertFalse(plans.get(1))
        self.assertTrue(refusals)
        self.assertTrue(any(r.get("kind") == "subthreshold_recovery_failed" for r in refusals))
        self.assertTrue(any(d["category"] == "subthreshold_recovery_failed" for d in diag))

    def test_subthreshold_figure_with_image_and_caption_recovers_cleanly(self):
        source = self.folder / "subthreshold-fig.pdf"
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=300)
            page.insert_image(pdf.Rect(60, 50, 160, 110), stream=_png_bytes("teal"))
            page.insert_image(pdf.Rect(170, 50, 270, 110), stream=_png_bytes("orange"))
            page.insert_text((85, 125), "(a) CE-GN", fontsize=8)
            page.insert_text((200, 125), "(b) GN", fontsize=8)
            page.insert_text((55, 152), "Figure 3. Feature correlation heatmap comparison.", fontsize=9)
            doc.save(source)

        raw_fig = pdf.Rect(58, 48, 272, 128)
        target = self.folder / "fig-cleared.pdf"
        evidence = []
        with (patch("preserve.visual_boxes", return_value=[]),
              patch("preserve.subthreshold_visual_boxes", return_value=[("figure", 0.38, raw_fig)])):
            plans, _, _, _, refusals, _ = prepare(source, target, None, region_evidence=evidence)
        self.assertFalse(refusals)
        self.assertEqual(len(plans[1]), 1)
        self.assertEqual(evidence[0]["method"], "subthreshold_visual_recovery")
        self.assertIn("caption_anchored", evidence[0]["witnesses"])
        self.assertIn("embedded_images", evidence[0]["witnesses"])
        with pdf.open(target) as cleared:
            text = cleared[0].get_text()
            self.assertNotIn("(a) CE-GN", text)
            self.assertIn("Figure 3. Feature correlation", text)

    def test_unanchored_caption_for_borderless_table_blocks_scope(self):
        source = self.folder / "borderless-missed.pdf"
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=260)
            page.insert_text((60, 80), "A    1.0    2.0", fontsize=9)
            page.insert_text((60, 96), "B    3.0    4.0", fontsize=9)
            page.insert_text((50, 125), "Table 1. Borderless table missed by detector.", fontsize=9)
            doc.save(source)

        diag = []
        with (patch("preserve.visual_boxes", return_value=[]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals, _ = prepare(source, self.folder / "out.pdf", None, diagnostics=diag)
        self.assertEqual(len(refusals), 1)
        self.assertEqual(refusals[0]["kind"], "unanchored_caption")
        self.assertEqual(refusals[0]["role"], "table")
        self.assertEqual(diag[0]["category"], "unanchored_caption")

    def test_captionless_figure_blocks_when_missed_and_recovers_when_subthreshold_or_bound(self):
        source = self.folder / "captionless-fig.pdf"
        img_rect = pdf.Rect(70, 60, 230, 160)
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=300)
            page.insert_image(img_rect, stream=_png_bytes("purple", (120, 80)))
            page.insert_text((50, 210), "This page contains a teaser graphic with no caption.", fontsize=10)
            doc.save(source)

        # 1. Missed completely by YOLO -> MUST block via unprotected_visual_image
        diag = []
        with (patch("preserve.visual_boxes", return_value=[]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals, _ = prepare(source, self.folder / "blocked.pdf", None, diagnostics=diag)
        self.assertEqual(len(refusals), 1)
        self.assertEqual(refusals[0]["kind"], "unprotected_visual_image")
        self.assertEqual(diag[0]["category"], "unprotected_visual_image")

        # 2. Sub-threshold YOLO candidate -> recovered via embedded_images witness (no caption needed!)
        evidence = []
        with (patch("preserve.visual_boxes", return_value=[]),
              patch("preserve.subthreshold_visual_boxes", return_value=[("figure", 0.52, img_rect)])):
            plans, _, _, _, refusals, _ = prepare(source, self.folder / "auto.pdf", None, region_evidence=evidence)
        self.assertFalse(refusals)
        self.assertEqual(len(plans[1]), 1)
        self.assertEqual(evidence[0]["witnesses"], ["embedded_images"])

        # 3. Explicit captionless source-bound manifest resolves completeness refusal
        box = pdf.Rect(66, 56, 234, 164)
        manifest_path = self.folder / "captionless-manifest.json"
        manifest_path.write_text(json.dumps({
            "source_sha256": sha256(source.read_bytes()).hexdigest(),
            "regions": [{
                "page": 1, "role": "figure", "rect": list(box),
                "text_sha256": sha256(b"").hexdigest(), "wire": [], "captionless": True,
            }],
        }), encoding="utf-8")
        bound = read_bound_regions(manifest_path, source)
        bound_evidence = []
        with (patch("preserve.visual_boxes", return_value=[]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            plans, _, _, _, refusals, _ = prepare(source, self.folder / "bound.pdf", None,
                                                  bound_regions=bound, region_evidence=bound_evidence)
        self.assertFalse(refusals)
        self.assertEqual(bound_evidence[0]["method"], "reviewed_native_figure")

    def test_shared_caption_missed_second_panel_is_caught_and_recoverable(self):
        source = self.folder / "shared-caption.pdf"
        panel_a = pdf.Rect(60, 40, 260, 110)
        panel_b = pdf.Rect(60, 145, 260, 215)
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=320)
            page.insert_image(panel_a, stream=_png_bytes("green", (140, 60)))
            page.insert_text((65, 125), "(a) First qualitative panel.", fontsize=8)
            page.insert_image(panel_b, stream=_png_bytes("red", (140, 60)))
            page.insert_text((65, 230), "(b) Second qualitative panel.", fontsize=8)
            page.insert_text((55, 252), "Figures 1 and 2. Shared caption covering both panels.", fontsize=9)
            doc.save(source)

        # Only panel_b detected at high confidence; panel_a missed completely -> MUST still block!
        diag = []
        with (patch("preserve.visual_boxes", return_value=[("figure", panel_b)]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals, _ = prepare(source, self.folder / "shared-blocked.pdf", None, diagnostics=diag)
        self.assertEqual(len(refusals), 1)
        self.assertEqual(refusals[0]["kind"], "unprotected_visual_image")
        self.assertTrue(pdf.Rect(refusals[0]["rect"]).intersects(panel_a))

        # When panel_a appears at sub-threshold conf -> auto-recovered via shared_caption_panel + embedded_images!
        evidence = []
        with (patch("preserve.visual_boxes", return_value=[("figure", panel_b)]),
              patch("preserve.subthreshold_visual_boxes", return_value=[("figure", 0.56, panel_a)])):
            plans, _, _, _, refusals, _ = prepare(source, self.folder / "shared-ok.pdf", None, region_evidence=evidence)
        self.assertFalse(refusals)
        self.assertEqual(len(plans[1]), 2)
        self.assertIn("shared_caption_panel", evidence[0]["witnesses"])
        self.assertIn("embedded_images", evidence[0]["witnesses"])

    def test_cross_page_continued_table_blocked_while_abstract_rules_allowed(self):
        source = self.folder / "cross-page-table.pdf"
        p1_table = pdf.Rect(50, 220, 350, 320)
        p2_table = pdf.Rect(50, 50, 350, 120)
        with pdf.open() as doc:
            # Page 1: Two-column publisher ARTICLE INFO / ABSTRACT frame between 2 rules (must NOT false-positive)
            p1 = doc.new_page(width=400, height=360)
            p1.draw_line((50, 55), (350, 55), width=0.6)
            p1.insert_text((52, 72), "A R T I C L E  I N F O", fontsize=8)
            p1.insert_text((170, 72), "A B S T R A C T", fontsize=8)
            p1.insert_text((52, 86), "Keywords:", fontsize=8)
            p1.insert_text((170, 86), "This study evaluates object detection across varied", fontsize=8)
            p1.insert_text((52, 100), "Tiny objects", fontsize=8)
            p1.insert_text((170, 100), "aerial altitudes with a unified pipeline and prose.", fontsize=8)
            p1.draw_line((50, 112), (350, 112), width=0.6)
            p1.insert_text((50, 208), "Table 1. Multi-page ablation study.", fontsize=9)
            for y in (225, 245, 315):
                p1.draw_line((50, y), (350, y), width=0.8)
            p1.insert_text((55, 240), "Model             mAP", fontsize=9)
            p1.insert_text((55, 270), "Part1             40.1", fontsize=9)
            # Page 2: Continued table at top with NO caption
            p2 = doc.new_page(width=400, height=360)
            for y in (55, 115):
                p2.draw_line((50, y), (350, y), width=0.8)
            p2.insert_text((55, 78), "Part2             41.5", fontsize=9)
            p2.insert_text((55, 98), "Part3             42.9", fontsize=9)
            p2.insert_text((50, 175), "Following discussion paragraph on page two.", fontsize=10)
            doc.save(source)

        # Page 1 table detected high-conf; Page 2 continued table missed -> Page 1 abstract clean, Page 2 blocked!
        def fake_high(page, _):
            return [("table", p1_table)] if page.number == 0 else []

        diag = []
        with (patch("preserve.visual_boxes", side_effect=fake_high),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals, _ = prepare(source, self.folder / "cont-blocked.pdf", None, diagnostics=diag)
        self.assertEqual(len(refusals), 1)
        self.assertEqual(refusals[0]["page"], 2)
        self.assertEqual(refusals[0]["kind"], "unprotected_structural_table")
        self.assertTrue(refusals[0]["continued_from_prev_page"])
        self.assertEqual(diag[0]["category"], "unprotected_structural_table")

        # When Page 2 continued table has a sub-threshold detection -> auto-recovered cleanly!
        def fake_sub(page, _):
            return [("table", 0.64, p2_table)] if page.number == 1 else []

        evidence = []
        with (patch("preserve.visual_boxes", side_effect=fake_high),
              patch("preserve.subthreshold_visual_boxes", side_effect=fake_sub)):
            plans, _, _, _, refusals, _ = prepare(source, self.folder / "cont-ok.pdf", None, region_evidence=evidence)
        self.assertFalse(refusals)
        self.assertEqual(len(plans[2]), 1)
        self.assertIn("continued_from_prev_page", evidence[0]["witnesses"])
        self.assertIn("table_rules", evidence[0]["witnesses"])

    def test_reviewed_native_table_manifest_and_fail_closed(self):
        source = self.folder / "missed-table-manifest.pdf"
        box = pdf.Rect(46, 56, 354, 124)
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=260)
            for y in (60, 80, 120):
                page.draw_line((50, y), (350, y), width=0.8)
            page.insert_text((55, 74), "Method             AP", fontsize=9)
            page.insert_text((55, 102), "DetectorX          44.2", fontsize=9)
            page.insert_text((50, 142), "Table 2. Missed native table.", fontsize=9)
            doc.save(source)
            caption = original_captions(page)[0][1]
            native_text = page.get_text(clip=box)
            row = {
                "page": 1, "role": "table", "rect": list(box),
                "wire": ["DetectorX          44.2"],
                "text_sha256": sha256(native_text.encode()).hexdigest(),
                "caption_sha256": sha256(caption.encode()).hexdigest(),
            }
        manifest = self.folder / "table-manifest.json"
        manifest.write_text(json.dumps({
            "source_sha256": sha256(source.read_bytes()).hexdigest(),
            "regions": [row],
        }), encoding="utf-8")
        bound = read_bound_regions(manifest, source)
        proof = []
        target = self.folder / "table-bound-cleared.pdf"
        with (patch("preserve.visual_boxes", return_value=[]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals, _ = prepare(source, target, None, bound_regions=bound, region_evidence=proof)
            self.assertFalse(refusals)
            self.assertEqual(proof[0]["method"], "reviewed_native_table")
            self.assertTrue(proof[0]["pixel_checks_exact"])
            # Fail-closed checks: narrower box cutting table rules or bad caption hash
            with self.assertRaisesRegex(ValueError, "geometry|paint"):
                prepare(source, target, None, bound_regions=[{**row, "rect": [60, 56, 354, 124]}])
            with self.assertRaisesRegex(ValueError, "caption"):
                prepare(source, target, None, bound_regions=[{**row, "caption_sha256": "0" * 64}])
        scope = {"region_protection": {"regions": proof}}
        verify_bound_collection(scope, [caption.strip()])
        self.assertNotIn("source_binding_errors", scope)
        self.assertIn("source_bound_tables", scope_identity(scope))
        for bad_inputs in ([caption.strip(), "DetectorX          44.2"], ["Unrelated prose."]):
            bad_scope = {"region_protection": {"regions": proof}}
            verify_bound_collection(bad_scope, bad_inputs)
            self.assertTrue(bad_scope["source_binding_errors"])

    def test_scope_diagnostics_classify_tight_caption_overlap(self):
        source = self.folder / "tight-gap.pdf"
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=260)
            for y in (60, 80, 120):
                page.draw_line((50, y), (350, y), width=0.8)
            # Continuous vertical line crosses from table straight into the tight caption -> unisolatable
            page.draw_line((180, 60), (180, 132), width=0.8)
            page.insert_text((55, 74), "Method     Score", fontsize=9)
            page.insert_text((55, 118), "ModelB     88.4", fontsize=9)
            # Caption sits 1.4 pt below table bottom
            page.insert_text((50, 130.4), "Table 5. Tightly spaced caption.", fontsize=9)
            doc.save(source)

        # Detected rect slightly overlaps the tightly spaced caption
        detected = pdf.Rect(50, 60, 350, 123)
        diag = []
        with (patch("preserve.visual_boxes", return_value=[("table", detected)]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals, _ = prepare(source, self.folder / "tight-out.pdf", None, diagnostics=diag)
        self.assertEqual(len(refusals), 1)
        self.assertEqual(len(diag), 1)
        self.assertEqual(diag[0]["category"], "shared_1x_scanline_candidate")
        self.assertTrue(diag[0]["adjacent_captions"])
        self.assertLessEqual(abs(diag[0]["adjacent_captions"][0]["gap_pt"]), 3.0)

    def test_p1_2_subthreshold_caption_only_and_prose_12pt_below_caption_rejected(self):
        # Directly mirrors Opus P1-2 probe: prose starts only ~12 pt below Figure 1 caption (well inside 55pt).
        source = self.folder / "p12-prose.pdf"
        fig_rect = pdf.Rect(60, 60, 360, 220)
        prose_box = pdf.Rect(58, 250, 362, 294)
        with pdf.open() as doc:
            page = doc.new_page(width=420, height=560)
            page.insert_image(fig_rect, stream=_png_bytes("steelblue", (120, 80)))
            page.insert_text((60, 236), "Figure 1. Overview of the proposed detection pipeline.", fontsize=9)
            y = 262
            for line in (
                "Our method first extracts multi-scale features from the image and",
                "then aggregates them with a lightweight neck before prediction of",
                "the final boxes, which are refined by a cascade of heads in turn.",
            ):
                page.insert_text((60, y), line, fontsize=10)
                y += 13
            # Positive vector-only chart below Figure 2 caption (no raster image, 4+ vector strokes, short labels)
            for k in range(5):
                page.draw_rect(pdf.Rect(70 + k * 45, 360, 100 + k * 45, 430), color=(0, 0, 0), width=0.8)
            page.insert_text((72, 442), "mAP", fontsize=8)
            page.insert_text((117, 442), "AP50", fontsize=8)
            page.insert_text((60, 462), "Figure 2. Vector bar chart benchmark comparison.", fontsize=9)
            doc.save(source)

        vec_fig_box = pdf.Rect(68, 358, 298, 446)
        evidence, diag = [], []
        with (patch("preserve.visual_boxes", return_value=[("figure", pdf.Rect(59, 59, 361, 221))]),
              patch("preserve.subthreshold_visual_boxes",
                    return_value=[("figure", 0.31, prose_box), ("figure", 0.36, vec_fig_box)])):
            plans, _, _, _, refusals, _ = prepare(source, self.folder / "p12-out.pdf", None,
                                                  region_evidence=evidence, diagnostics=diag)
        # Real Figure 1 + structural vector Figure 2 protected; prose box MUST NEVER be protected.
        self.assertEqual(len(plans[1]), 2)
        with pdf.open(source) as doc:
            for _, pbox, _ in plans[1]:
                self.assertNotIn("multi-scale features", doc[0].get_text(clip=pbox))
        self.assertEqual(evidence[0]["method"], "subthreshold_visual_recovery")
        self.assertIn("vector_graphics", evidence[0]["witnesses"])
        # Caption-only prose box MUST downgrade to subthreshold_recovery_failed with explicit reasons.
        sub_refs = [r for r in refusals if r.get("kind") == "subthreshold_recovery_failed"]
        self.assertEqual(len(sub_refs), 1)
        self.assertIn("subthreshold candidate lacks structural witness", sub_refs[0]["reasons"])
        self.assertIn("subthreshold candidate matches running body prose", sub_refs[0]["reasons"])
        self.assertEqual(diag[0]["category"], "subthreshold_recovery_failed")

        # Even if 4 stray vector strokes sit inside running body prose, anti-prose check MUST still reject it!
        source_vec_prose = self.folder / "p12-vec-prose.pdf"
        with pdf.open(source) as doc:
            p = doc[0]
            for k in range(4):
                p.draw_line((62, 253 + k * 12), (355, 253 + k * 12), width=0.5)
            doc.save(source_vec_prose)
        with (patch("preserve.visual_boxes", return_value=[("figure", pdf.Rect(59, 59, 361, 221))]),
              patch("preserve.subthreshold_visual_boxes", return_value=[("figure", 0.35, prose_box)])):
            plans2, _, _, _, refusals2, _ = prepare(source_vec_prose, self.folder / "p12-out2.pdf", None)
        self.assertEqual(len(plans2[1]), 1)
        sub_refs2 = [r for r in refusals2 if r.get("kind") == "subthreshold_recovery_failed"]
        self.assertEqual(len(sub_refs2), 1)
        self.assertIn("subthreshold candidate matches running body prose", sub_refs2[0]["reasons"])

    def test_p2_1_unanchored_caption_enforces_same_role_and_one_to_one_matching(self):
        # Negative A: Borderless missed table whose Table 1 caption sits within 35pt of a protected Figure -> MUST block!
        cross_pdf = self.folder / "p21-cross.pdf"
        fig_box = pdf.Rect(60, 40, 260, 120)
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=340)
            page.insert_image(fig_box, stream=_png_bytes("navy", (120, 60)))
            page.insert_text((60, 134), "Figure 1. Protected visual diagram.", fontsize=9)
            page.insert_text((60, 152), "Table 1. Missed borderless table near figure.", fontsize=9)
            page.insert_text((60, 170), "M1    10.2    20.4", fontsize=9)
            page.insert_text((60, 184), "M2    12.5    23.1", fontsize=9)
            doc.save(cross_pdf)
        with (patch("preserve.visual_boxes", return_value=[("figure", fig_box)]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals_a, _ = prepare(cross_pdf, self.folder / "p21-a.pdf", None)
        self.assertEqual(len(refusals_a), 1)
        self.assertEqual(refusals_a[0]["kind"], "unanchored_caption")
        self.assertEqual(refusals_a[0]["role"], "table")
        self.assertIn("unanchored native table caption", refusals_a[0]["reasons"][0])

        # Negative B: One protected table between TWO table captions (second table borderless/missed) -> MUST block!
        many_pdf = self.folder / "p21-many.pdf"
        t1_box = pdf.Rect(50, 92, 350, 146)
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=340)
            page.insert_text((50, 82), "Table 1. First protected table.", fontsize=9)
            for y in (95, 112, 142):
                page.draw_line((55, y), (345, y), width=0.7)
            page.insert_text((60, 108), "Model          AP", fontsize=9)
            page.insert_text((60, 132), "NetA           51.0", fontsize=9)
            page.insert_text((50, 166), "Table 2. Second borderless missed table.", fontsize=9)
            page.insert_text((60, 184), "NetB           52.4", fontsize=9)
            doc.save(many_pdf)
        with (patch("preserve.visual_boxes", return_value=[("table", t1_box)]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals_b, _ = prepare(many_pdf, self.folder / "p21-b.pdf", None)
        self.assertEqual(len(refusals_b), 1)
        self.assertEqual(refusals_b[0]["kind"], "unanchored_caption")
        self.assertEqual(refusals_b[0]["role"], "table")

        # Positive: Two stacked tables where Table 1's caption sits slightly closer to Table 2 -> 1-to-1 bipartite matches BOTH!
        stack_pdf = self.folder / "p21-stack.pdf"
        s1_box = pdf.Rect(50, 40, 350, 96)
        s2_box = pdf.Rect(50, 122, 350, 178)
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=300)
            for box_r, label in ((s1_box, "A"), (s2_box, "B")):
                for dy in (4, 22, 52):
                    page.draw_line((55, box_r.y0 + dy), (345, box_r.y0 + dy), width=0.7)
                page.insert_text((60, box_r.y0 + 18), f"Model{label}        AP", fontsize=9)
                page.insert_text((60, box_r.y0 + 42), f"Run{label}          44.0", fontsize=9)
            # Table 1 caption at y≈104..115: 8pt below Table 1, only 7pt above Table 2!
            page.insert_text((50, 113), "Table 1. Upper stacked table caption.", fontsize=9)
            page.insert_text((50, 196), "Table 2. Lower stacked table caption.", fontsize=9)
            doc.save(stack_pdf)
        with (patch("preserve.visual_boxes", return_value=[("table", s2_box), ("table", s1_box)]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals_c, _ = prepare(stack_pdf, self.folder / "p21-c.pdf", None)
        self.assertFalse(refusals_c)

    def test_p2_2_partial_image_and_table_coverage_refused_above_50pct(self):
        # Negative A: Composite raster image whose left 66% is white behind a protected panel while right 34% has visible
        # graphics -> old 50% threshold silently passed it; new full-containment gate MUST emit partially_protected_visual_image!
        img_pdf = self.folder / "p22-img.pdf"
        img_rect = pdf.Rect(60, 60, 260, 160)
        partial_fig = pdf.Rect(58, 58, 192, 162)  # covers 66% of img_rect width!
        comp = Image.new("RGB", (200, 100), "white")
        for x in range(138, 198):
            for y in range(10, 90):
                comp.putpixel((x, y), (180, 20, 40))
        comp_buf = BytesIO()
        comp.save(comp_buf, format="PNG")
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=300)
            page.insert_image(img_rect, stream=comp_buf.getvalue())
            page.draw_rect(pdf.Rect(70, 70, 180, 150), color=(0, 0, 0), width=0.8)
            page.insert_text((85, 115), "Panel A", fontsize=9)
            page.insert_text((60, 185), "Figure 1. Partially covered composite raster graphic.", fontsize=9)
            doc.save(img_pdf)
        diag_a = []
        with (patch("preserve.visual_boxes", return_value=[("figure", partial_fig)]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            plans_a, _, _, _, refusals_a, _ = prepare(img_pdf, self.folder / "p22-a.pdf", None, diagnostics=diag_a)
        self.assertEqual(len(plans_a[1]), 1)  # partial_fig actually isolated into plans!
        partial_img_refs = [r for r in refusals_a if r.get("kind") == "partially_protected_visual_image"]
        self.assertEqual(len(partial_img_refs), 1, refusals_a)
        self.assertIn("only partially covered", partial_img_refs[0]["reasons"][0])
        self.assertTrue(any(d["category"] == "partially_protected_visual_image" for d in diag_a))

        # Negative B: 3-rule table with top 2 rules (66% height) isolated cleanly, leaving bottom rule + row exposed -> MUST block!
        tbl_pdf = self.folder / "p22-tbl.pdf"
        partial_tbl = pdf.Rect(48, 58, 352, 102)
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=300)
            for y in (62, 82, 126):
                page.draw_line((52, y), (348, y), width=0.8)
            page.insert_text((58, 76), "Method            AP50", fontsize=9)
            page.insert_text((58, 96), "Baseline          41.2", fontsize=9)
            page.insert_text((58, 118), "ExposedRow        49.7", fontsize=9)
            page.insert_text((52, 146), "Table 1. Partially protected ruled table.", fontsize=9)
            doc.save(tbl_pdf)
        diag_b = []
        with (patch("preserve.visual_boxes", return_value=[("table", partial_tbl)]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals_b, _ = prepare(tbl_pdf, self.folder / "p22-b.pdf", None, diagnostics=diag_b)
        partial_tbl_refs = [r for r in refusals_b if r.get("kind") == "partially_protected_structural_table"]
        self.assertEqual(len(partial_tbl_refs), 1)
        self.assertIn("only partially covered", partial_tbl_refs[0]["reasons"][0])
        self.assertTrue(any(d["category"] == "partially_protected_structural_table" for d in diag_b))

        # Positive: Full containment within 2pt tolerance passes cleanly.
        full_tbl = pdf.Rect(52, 62, 348, 126)
        with (patch("preserve.visual_boxes", return_value=[("table", full_tbl)]),
              patch("preserve.subthreshold_visual_boxes", return_value=[])):
            _, _, _, _, refusals_ok, _ = prepare(tbl_pdf, self.folder / "p22-ok.pdf", None)
        self.assertFalse(refusals_ok)

    def test_p2_3_bound_region_does_not_clear_neighboring_objects_refusal(self):
        source = self.folder / "p23-two-figs.pdf"
        box1 = pdf.Rect(56, 36, 264, 114)
        img1 = pdf.Rect(60, 40, 260, 110)
        img2 = pdf.Rect(60, 152, 260, 222)
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=320)
            page.insert_image(img1, stream=_png_bytes("teal", (140, 50)))
            page.insert_text((65, 102), "(a) Top panel", fontsize=8)
            page.insert_text((60, 128), "Figure 1. Bound top figure.", fontsize=9)
            page.insert_image(img2, stream=_png_bytes("orange", (140, 50)))
            # Draw a crossing stroke on Figure 2 so sub-threshold recovery fails on Figure 2!
            page.draw_line((150, 148), (150, 255), width=0.8)
            page.insert_text((60, 240), "Figure 2. Adjacent unbound figure.", fontsize=9)
            doc.save(source)
            caps = original_captions(page)
            cap1_text = next(t for _, t in caps if "Figure 1." in t)
            row1 = {
                "page": 1, "role": "figure", "rect": list(box1), "wire": ["(a) Top panel"],
                "text_sha256": sha256(page.get_text(clip=box1).encode()).hexdigest(),
                "caption_sha256": sha256(cap1_text.encode()).hexdigest(),
            }
        manifest = self.folder / "p23-manifest.json"
        manifest.write_text(json.dumps({
            "source_sha256": sha256(source.read_bytes()).hexdigest(),
            "regions": [row1],
        }), encoding="utf-8")
        bound = read_bound_regions(manifest, source)
        # Bind ONLY Figure 1 while Figure 2 has a failing sub-threshold candidate within 55pt -> Figure 2 refusal MUST stay!
        with (patch("preserve.visual_boxes", return_value=[]),
              patch("preserve.subthreshold_visual_boxes", return_value=[("figure", 0.55, img2)])):
            plans, _, _, _, refusals, _ = prepare(source, self.folder / "p23-out.pdf", None, bound_regions=bound)
        self.assertEqual(len(plans[1]), 1)
        self.assertTrue(any(r.get("kind") == "subthreshold_recovery_failed" and pdf.Rect(r["rect"]).intersects(img2)
                            for r in refusals), refusals)

    def test_r1_missing_layout_model_fails_closed(self):
        source = self.folder / "r1-nomodel.pdf"
        with pdf.open() as doc:
            page = doc.new_page(width=300, height=200)
            page.insert_text((50, 80), "Plain page requiring layout model.", fontsize=10)
            doc.save(source)
        with self.assertRaisesRegex(ValueError, "Layout detection model is unavailable"):
            prepare(source, self.folder / "r1-out.pdf", None)
        with pdf.open(source) as doc, self.assertRaisesRegex(ValueError, "Layout detection model is unavailable"):
            visual_detections(doc[0], None)


if __name__ == "__main__":
    unittest.main()
