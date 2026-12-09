"""Phase G3 positive and negative tests for generalized CaptionLayout, source-PDF-backed degluing, and rejection diagnostics."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np
import pymupdf as pdf

from caption_layout import CaptionLayout, YoloBox, YoloResult, native_captions, repair_box
from fixture_assets import assets
from run import sha, source_document_terms, translation_policy
from service import CodexCandidates, validate


class GeneralityG3Tests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.names = {
            0: "title", 1: "plain text", 2: "abandon", 3: "figure",
            4: "figure_caption", 5: "table", 6: "table_caption",
        }

    def _yolo(self, items):
        boxes = [YoloBox(data=np.array([*rect, conf, cls], dtype=np.float32)) for rect, conf, cls in items]
        return YoloResult(self.names, boxes=boxes)

    def test_caption_layout_single_line_letter_figure_tight_and_colocated_duplicates(self):
        source = self.folder / "captions-g3.pdf"
        cap_d = "Table D. AP/AR (%) in terms of merit with GFL V1 on VisDrone."
        cap_9 = "Table 9. Results on different altitude- and angle-domains."
        cap_f = "Fig. 10: Architecture of DETR’s transformer. See Section A.3."
        cap_t3 = "Table 3. Quantitative comparison on ESD with ﬁltered results."
        font_file = str(assets() / "fonts" / "NotoSerif-Regular.ttf")
        with pdf.open() as doc:
            # Page 1: single-line letter-numbered Table D below table
            p1 = doc.new_page(width=595, height=400)
            p1.insert_text((50, 140), cap_d, fontsize=9)
            # Page 2: single-line Table 9 tightly below table (0.07 pt gap)
            p2 = doc.new_page(width=595, height=400)
            p2.insert_text((65, 300), cap_9, fontsize=9)
            # Page 3: single-line Fig. 10 below figure (with typographic apostrophe)
            p3 = doc.new_page(width=595, height=400)
            p3.insert_font(fontname="noto", fontfile=font_file)
            p3.insert_text((50, 260), cap_f, fontname="noto", fontsize=9)
            # Page 4: above-table caption with NFKC ligature and two co-located duplicate boxes
            p4 = doc.new_page(width=595, height=400)
            p4.insert_font(fontname="noto", fontfile=font_file)
            p4.insert_text((80, 90), cap_t3, fontname="noto", fontsize=9)
            doc.save(source)

        with pdf.open(source) as doc:
            # Compute tight table box 0.07 pt above Table 9's actual rect
            b2 = next(pdf.Rect(b[:4]) for b in doc[1].get_text("blocks") if b[6] == 0)
            b4 = next(pdf.Rect(b[:4]) for b in doc[3].get_text("blocks") if b[6] == 0)
            plans = {
                1: [("table", pdf.Rect(48, 60, 540, 125), None)],
                2: [("table", pdf.Rect(48, 220, 291, b2.y0 - 0.07), None)],
                3: [("figure", pdf.Rect(48, 120, 380, 240), None)],
                4: [("table", pdf.Rect(75, b4.y1 + 6, 510, 220), None)],
            }
            caps = native_captions(doc, plans)
            self.assertEqual(sorted(caps), [0, 1, 2, 3])
            self.assertEqual([caps[i][0].role for i in range(4)], ["table", "table", "figure", "table"])

            # Construct realistic truncated YOLO outputs mirroring CEASC Table D, SeaDronesSee Table 9,
            # DETR/ESOD Fig. 10, and Salience DETR/NWD co-located duplicates.
            c0, c1, c2, c3 = (caps[i][0] for i in range(4))
            y0 = self._yolo([([c0.box.x0 + 45, c0.box.y0 - 0.5, c0.box.x1 - 12, c0.box.y1 + 0.5], 0.26, 2)])  # abandon
            y1 = self._yolo([([c1.box.x0 + 3, c1.box.y0 - 0.5, c1.box.x1 - 14, c1.box.y1 + 0.5], 0.59, 4)])   # figure_caption
            y2 = self._yolo([([c2.box.x0 + 25, c2.box.y0 - 0.5, c2.box.x1 - 10, c2.box.y1 + 0.5], 0.57, 4)])  # figure_caption
            y3 = self._yolo([
                ([c3.box.x0 + 30, c3.box.y0 - 0.5, c3.box.x1 - 10, c3.box.y1 + 0.5], 0.65, 1),  # plain text cut
                ([c3.box.x0 - 0.5, c3.box.y0 - 0.5, c3.box.x1 + 0.5, c3.box.y1 + 0.5], 0.28, 4),  # redundant figure_caption
            ])
            pages_info = [SimpleNamespace(page_number=i) for i in range(4)]
            raw = list(zip(pages_info, (y0, y1, y2, y3), strict=True))
            base = SimpleNamespace(stride=32, handle_document=lambda *_: iter(raw))
            wrapper = CaptionLayout(base, source, source, plans, sha(source), sha(source))
            outs = list(wrapper.handle_document(pages_info, doc, None, None))
            self.assertEqual(len(outs), 4)
            # Page 1: abandon -> table_caption
            self.assertEqual(outs[0][1].names[outs[0][1].boxes[0].cls], "table_caption")
            # Page 2: figure_caption -> table_caption, clamped strictly outside tight protected table!
            ins1 = pdf.Rect(list(map(float, outs[1][1].boxes[0].xyxy)))
            self.assertEqual(outs[1][1].names[outs[1][1].boxes[0].cls], "table_caption")
            self.assertFalse(ins1.intersects(plans[2][0][1]))
            # Page 3: truncated figure_caption -> complete figure_caption
            self.assertEqual(outs[2][1].names[outs[2][1].boxes[0].cls], "figure_caption")
            # Page 4: BOTH co-located boxes collapsed into ONE clean table_caption
            self.assertEqual(len(outs[3][1].boxes), 1)
            self.assertEqual(outs[3][1].names[outs[3][1].boxes[0].cls], "table_caption")

            # Evidence matches complete wires (including NFKC ligature 'ﬁ' -> 'fi')
            wires = [cap_d, cap_9, cap_f, cap_t3.replace("ﬁ", "fi")]
            ev = wrapper.evidence(wires, {0, 1, 2, 3})
            self.assertFalse(ev["errors"])
            self.assertEqual(len(ev["changes"]), 4)
            self.assertTrue(all(len(c["wire"]) == 1 for c in ev["changes"]))

    def test_caption_layout_negatives_neighboring_text_unrelated_box_and_overlong_refused(self):
        source = self.folder / "captions-neg.pdf"
        cap_text = "Table 2. Short caption near body prose."
        with pdf.open() as doc:
            p1 = doc.new_page(width=595, height=400)
            p1.insert_text((50, 140), cap_text, fontsize=9)
            p1.insert_text((50, 156), "Adjacent body prose paragraph right below caption.", fontsize=9)
            # Page 2: 5-line caption (>4 lines) must not be touched by native_captions
            p2 = doc.new_page(width=595, height=400)
            for i in range(5):
                p2.insert_text((50, 140 + 11 * i),
                               ("Table 5. " if i == 0 else "") + f"Line {i} describing extended ablation settings.",
                               fontsize=9)
            doc.save(source)

        with pdf.open(source) as doc:
            plans = {
                1: [("table", pdf.Rect(48, 60, 420, 125), None)],
                2: [("table", pdf.Rect(48, 60, 420, 125), None)],
            }
            caps = native_captions(doc, plans)
            self.assertIn(0, caps)
            self.assertNotIn(1, caps)  # 5-line caption excluded
            cap = caps[0][0]
            # Negative A: suspect box extends down into adjacent body prose -> refused
            bad_prose = self._yolo([([cap.box.x0 + 25, cap.box.y0 - 0.5, cap.box.x1 - 10, 162], 0.6, 1)])
            fixed, err = repair_box(cap, doc[0], bad_prose, bad_prose.boxes)
            self.assertIsNone(fixed)
            self.assertIn("neighboring text", err)
            # Negative B: separate layout region touching adjacent body prose overlaps new box -> refused
            bad_overlap = self._yolo([
                ([cap.box.x0 + 25, cap.box.y0 - 0.5, cap.box.x1 - 10, cap.box.y1 + 0.5], 0.6, 1),
                ([48, cap.box.y1 - 0.5, 400, 165], 0.85, 1),
            ])
            fixed2, err2 = repair_box(cap, doc[0], bad_overlap, bad_overlap.boxes)
            self.assertIsNone(fixed2)
            self.assertIn("overlaps another layout region", err2)

    def test_wire_spacing_source_pdf_location_uniqueness_and_gate_preservation(self):
        source_pdf = self.folder / "glued-source.pdf"
        with pdf.open() as doc:
            p1 = doc.new_page(width=595, height=842)
            p1.insert_text((50, 80), "FairMOT uses a CenterNet with a DLA34 and a ResNet34 backbone, respectively.", fontsize=10)
            p1.insert_text((50, 110), "For example, 5xAngle@3 outperforms its ResNet-50-FPN baseline by 3.1 AP on SeaDronesSee.", fontsize=10)
            p1.insert_text((50, 140), "It achieves a 3.2% AP increment and reports its FLOPs results on VisDrone.", fontsize=10)
            # Truly glued tokens with NO spaces in source PDF -> must NEVER be split!
            p1.insert_text((50, 170), "The operator MyResNet34Op and format RGB2COCO run directly.", fontsize=10)
            # Repeated identically on page 1 and page 2 -> non-unique location -> must NOT auto-split!
            p1.insert_text((50, 200), "Compare with IoU in the benchmark.", fontsize=10)
            p2 = doc.new_page(width=595, height=842)
            p2.insert_text((50, 200), "Compare with IoU in the benchmark.", fontsize=10)
            doc.save(source_pdf)

        u_rn34 = "FairMOT uses a CenterNet with a DLA34 andaResNet34backbone, respectively."
        u_rn50 = "For example, {v1}Angle@3 outperforms itsResNet-50-FPN baseline by 3.1 AP on SeaDronesSee."
        u_ap_flops = "It achieves a 3.2%APincrement and reports itsFLOPsresults on VisDrone."
        u_true_glued = "The operator MyResNet34Op and format RGB2COCO run directly."
        u_ambiguous = "Compare withIoU in the benchmark."
        u_quoted = "Keep exact literal `itsResNet-50-FPN` in the baseline."
        logical = [u_rn34, u_rn50, u_ap_flops, u_true_glued, u_ambiguous, u_quoted]

        terms = source_document_terms(source_pdf, "1,2", logical, sha(source_pdf))
        ws = terms.get("wire_spacing", {})
        # Positive: concrete page=1 + rect + anchor proved for all 3 genuine PDF-spaced units
        for unit, expected_pairs in (
            (u_rn34, [("andaResNet34backbone", "and a ResNet34 backbone")]),
            (u_rn50, [("itsResNet-50-FPN", "its ResNet-50-FPN")]),
            (u_ap_flops, [("APincrement", "AP increment"), ("itsFLOPsresults", "its FLOPs results")]),
        ):
            self.assertIn(unit, ws)
            got = [(e["glued"], e["spaced"]) for e in ws[unit]]
            self.assertEqual(got, expected_pairs)
            for entry in ws[unit]:
                self.assertEqual(entry["page"], 1)
                self.assertEqual(len(entry["rect"]), 4)
                self.assertLess(entry["rect"][0], entry["rect"][2])
                self.assertLess(entry["rect"][1], entry["rect"][3])
                self.assertTrue(entry["anchor"])

        # Negative: no PDF spacing proof (MyResNet34Op/RGB2COCO), non-unique (withIoU on p.1+p.2), or backtick literal
        self.assertNotIn(u_true_glued, ws)
        self.assertNotIn(u_ambiguous, ws)
        self.assertIn(4, terms.get("wire_spacing_review", []))
        self.assertNotIn(u_quoted, ws)

        # Gate preservation: valid Chinese translations pass; ANY identifier tamper is still 100% rejected!
        policy = translation_policy(terms, logical)
        good_rn34 = "FairMOT 使用的 CenterNet 分别以 DLA34 和 ResNet34 为骨干网络。"
        good_rn50 = "例如，{v1}Angle@3 在 SeaDronesSee 上比其 ResNet-50-FPN 基线高出 3.1 AP。"
        good_ap = "该方法在 VisDrone 上实现 3.2% AP 提升，并报告其 FLOPs 结果。"
        for src, tgt in ((u_rn34, good_rn34), (u_rn50, good_rn50), (u_ap_flops, good_ap)):
            validate(src, tgt)
            self.assertTrue(policy.identifiers_match(src, tgt))
        self.assertFalse(policy.identifiers_match(u_rn34, good_rn34.replace("ResNet34", "ResNet18")))
        self.assertFalse(policy.identifiers_match(u_rn34, good_rn34.replace("ResNet34", "骨干")))
        self.assertFalse(policy.identifiers_match(u_rn50, good_rn50.replace("ResNet-50", "ResNet-101")))
        self.assertFalse(policy.identifiers_match(u_ap_flops, good_ap.replace("AP", "精度")))
        self.assertFalse(policy.identifiers_match(u_ap_flops, good_ap.replace("FLOPs", "计算量")))
        # Unproved glued operator must NOT allow inventing standalone ResNet34 or COCO
        self.assertFalse(policy.identifiers_match(u_true_glued, "算子 ResNet34 与 COCO 直接运行。"))
        # Quoted/backtick code literal must remain exact verbatim
        self.assertFalse(policy.identifiers_match(u_quoted, "基线保留字面值 `its ResNet-50-FPN`。"))

        # Forged wire_spacing without valid source evidence must be rejected by bind_document_terms
        bad_terms = json.loads(json.dumps(terms))
        bad_terms["wire_spacing"][u_true_glued] = [{
            "glued": "MyResNet34Op", "spaced": "My ResNet18 Op", "page": 1, "rect": [1, 2, 3, 4], "anchor": "forged",
        }]
        with self.assertRaisesRegex(ValueError, "unique valid source location"):
            translation_policy(bad_terms, logical)

    def test_document_preserve_term_degluing_and_rejection_diagnostics_persisted(self):
        source_pdf = self.folder / "doc-term-deglue.pdf"
        with pdf.open() as doc:
            p1 = doc.new_page(width=595, height=842)
            p1.insert_text((50, 80), "Context-Enhanced Adaptive Sparse Convolution (CEASC) improves efficiency.", fontsize=10)
            p1.insert_text((50, 110), "For instance, CEASC decreases the FLOPs of base detectors significantly.", fontsize=10)
            doc.save(source_pdf)

        u1 = "Context-Enhanced Adaptive Sparse Convolution (CEASC) improves efficiency."
        u2 = "For instance, CEASCdecreases theFLOPs of base detectors significantly."
        logical = [u1, u2]
        terms = source_document_terms(source_pdf, "1", logical, sha(source_pdf))
        self.assertIn(u2, terms.get("wire_spacing", {}))
        self.assertEqual(
            [(e["glued"], e["spaced"]) for e in terms["wire_spacing"][u2]],
            [("CEASCdecreases", "CEASC decreases"), ("theFLOPs", "the FLOPs")],
        )
        # Document preserve term CEASC must now strictly cover BOTH unit 0 and unit 1!
        ceasc_entry = next(e for e in terms["entries"] if e["source"] == "CEASC")
        self.assertEqual(ceasc_entry["strict_units"], [0, 1])

        policy = translation_policy(terms, logical)
        good_u2 = "例如，CEASC 显著降低了基础检测器的 FLOPs。"
        self.assertTrue(policy.identifiers_match(u2, good_u2))
        self.assertFalse(policy.term_findings(u2, good_u2))
        # Dropping document preserve term CEASC is blocked by document_term_review!
        self.assertTrue(any(f["blocking"] and f["term"] == "CEASC"
                            for f in policy.term_findings(u2, "例如，该方法显著降低了基础检测器的 FLOPs。")))

        # Verify CodexCandidates persists structured rejection diagnostics on first failure + targeted retry
        class MockBackend:
            cache_identity = {"model": "fixture"}
            calls = []

            def translate(self, prompt, count):
                body = json.loads(prompt)
                self.calls.append(body)
                if "validation_feedback" in body:
                    return [good_u2], {}
                # First attempt drops FLOPs -> triggers identifier_mismatch
                return ["例如，CEASC 显著降低了基础检测器的计算量。"], {}

        backend = MockBackend()
        runner = CodexCandidates(backend, policy, self.folder / "cache.sqlite3", self.folder / "model-events.jsonl")
        accepted, failures = runner.translate([u2], [])
        self.assertFalse(failures)
        self.assertEqual(accepted[u2], good_u2)
        # Retry feedback must carry exact expected vs observed identifier_differences
        retry_calls = [c for c in backend.calls if "validation_feedback" in c]
        self.assertTrue(retry_calls)
        self.assertIn("metrics", retry_calls[0]["validation_feedback"][0]["identifier_differences"])
        # Task-level identifier-rejections.jsonl must record the first rejection with wire_spacing_applied
        rej_log = [json.loads(line) for line in (self.folder / "identifier-rejections.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertGreaterEqual(len(rej_log), 1)
        self.assertEqual(rej_log[0]["reason"], "identifier_mismatch")
        self.assertIn("metrics", rej_log[0]["identifier_differences"])
        self.assertEqual(len(rej_log[0]["wire_spacing_applied"]), 2)


if __name__ == "__main__":
    unittest.main()
