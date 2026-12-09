"""Phase G4 positive and negative tests for bidirectional minimum-displacement post-layout caption clearance."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unicodedata
import unittest
from unittest.mock import patch

from check import read_caption_boundaries
from fixture_assets import assets
from preserve import _matches_translated_caption_head, caption_records, erase, finish, pdf, prepare, restore


class GeneralityG4Tests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.cjk_font = str(assets() / "fonts" / "SourceHanSerifCN-Regular.ttf")
        self.tight_font = str(assets() / "fonts" / "MaruBuri-Regular.ttf")

    def _below_table_pdf(self, name="below.pdf", *, prose_y=175.0, gap=0.12, two_lines=False):
        path = self.folder / name

        def build(cap_baseline):
            with pdf.open() as doc:
                page = doc.new_page(width=400, height=260)
                page.insert_font(fontname="tightcap", fontfile=self.tight_font)
                for y in (60.0, 78.0):
                    page.draw_line((50, y), (350, y), width=0.6)
                page.draw_line((160, 60.0), (160, 119.9), width=0.5)
                page.insert_text((55, 73), "Model          AP50", fontsize=9)
                page.insert_text((55, 98), "Baseline       41.2", fontsize=9)
                page.insert_text((55, 117), "Proposed       45.8", fontsize=9)
                page.insert_text((50, cap_baseline), "Table 5. Tightly spaced caption below table.",
                                 fontname="tightcap", fontsize=9)
                if two_lines:
                    page.insert_text((50, cap_baseline + 11.5), "Second line reports AP50 benchmark metrics.",
                                     fontname="tightcap", fontsize=9)
                if prose_y is not None:
                    page.insert_text((50, prose_y), "Independent prose paragraph below caption.", fontsize=10)
                doc.save(path)

        baseline = 127.85
        build(baseline)
        with pdf.open(path) as doc:
            page = doc[0]
            ink_y1 = max(pdf.Rect(r).y1 for k, r in page.get_bboxlog() if not k.endswith("-text"))
            cap = caption_records(page)[0]
            shift = (ink_y1 + gap) - cap["rect"].y0
        if abs(shift) > 0.005:
            build(baseline + shift)
        return path

    def _above_table_pdf(self, name="above.pdf", *, table_y0=110.0, cap_baseline=104.0, top_prose_y=40.0):
        path = self.folder / name
        with pdf.open() as doc:
            page = doc.new_page(width=400, height=260)
            if top_prose_y is not None:
                page.insert_text((50, top_prose_y), "Independent prose above caption.", fontsize=10)
            page.insert_text((50, cap_baseline), "Table 4. Quantitative comparison on benchmark.", fontsize=9)
            for y in (table_y0, table_y0 + 18.0, table_y0 + 54.0):
                page.draw_line((50, y), (350, y), width=0.6)
            page.insert_text((55, table_y0 + 13), "Method         Score", fontsize=9)
            page.insert_text((55, table_y0 + 40), "Detector       88.4", fontsize=9)
            page.insert_text((50, 215), "Independent prose below table.", fontsize=10)
            doc.save(path)
        return path

    def test_below_tight_caption_minimum_shift_and_independent_readback(self):
        source = self._below_table_pdf("below-ok.pdf", prose_y=175.0, gap=0.12, two_lines=True)
        detected = pdf.Rect(50, 59.5, 350, 120.2)
        cleared = self.folder / "below-cleared.pdf"
        evidence = []
        with patch("preserve.visual_boxes", return_value=[("table", detected)]):
            plans, whole, _, _, refusals, _ = prepare(source, cleared, None, region_evidence=evidence)
        self.assertFalse(refusals)
        self.assertEqual(evidence[0]["method"], "automatic_tight_caption_boundary")
        _, box, _ = plans[1][0]
        cap_rect = pdf.Rect(evidence[0]["caption_boundary"][0]["rect"])

        # Simulate translated 2-line Chinese caption whose top intrudes ~3.4 pt into table bottom
        translated = self.folder / "below-zh-raw.pdf"
        with pdf.open(cleared) as doc:
            page = doc[0]
            erase(page, cap_rect, images=0, graphics=0)
            page.insert_font(fontname="cjk", fontfile=self.cjk_font)
            # SourceHanSerifCN 9pt ascender sits ~10.35 pt above baseline -> baseline=box.y1+6.95 puts y0≈box.y1-3.4
            page.insert_text((50, box.y1 + 6.95), "表 5：紧排多行中文表注第一行内容。", fontname="cjk", fontsize=9)
            page.insert_text((50, box.y1 + 19.5), "第二行补充指标说明 54.6 AP50。", fontname="cjk", fontsize=9)
            doc.save(translated)

        outputs = (self.folder / "below-zh.pdf", self.folder / "below-en-zh.pdf")
        finish(translated, source, plans, whole, outputs, self.folder, [], native_regions=evidence)
        fin = json.loads((self.folder / "finishing.json").read_text(encoding="utf-8"))
        self.assertEqual(len(fin["caption_clearances"]), 1)
        move = fin["caption_clearances"][0]
        self.assertEqual(move["side"], "below")
        self.assertGreater(move["dy"], 0)
        self.assertLessEqual(move["dy"], 5)
        self.assertEqual(move["interior_1_2_3"], [0, 0, 0])
        self.assertEqual(move["exterior_1_2_3"], [0, 0, 0])

        # Independent check.py readback must pass with zero 2x/3x pixel delta on BOTH mono and dual
        with pdf.open(source) as orig, pdf.open(outputs[0]) as zh, pdf.open(outputs[1]) as dual:
            proof = read_caption_boundaries(orig, zh, dual, {"region_protection": {"regions": evidence}})
            self.assertEqual(len(proof), 1)
            self.assertEqual(proof[0]["mono"]["maximum_delta_1_2_3"], [0, 0, 0])
            self.assertEqual(proof[0]["dual"]["maximum_delta_1_2_3"], [0, 0, 0])
            self.assertTrue(proof[0]["shared_scanline"]["post_layout_verified_independently"])
            zh_text = unicodedata.normalize("NFKC", zh[0].get_text())
            self.assertIn(unicodedata.normalize("NFKC", "表 5：紧排多行中文表注第一行内容"), zh_text)
            self.assertIn(unicodedata.normalize("NFKC", "第二行补充指标说明"), zh_text)
            self.assertIn("Independent prose paragraph below caption.", zh_text)

    def test_above_tight_caption_minimum_upward_shift_and_readback(self):
        source = self._above_table_pdf("above-ok.pdf", table_y0=110.0, cap_baseline=104.0, top_prose_y=40.0)
        detected = pdf.Rect(50, 109.5, 350, 165.0)
        cleared = self.folder / "above-cleared.pdf"
        evidence = []
        with patch("preserve.visual_boxes", return_value=[("table", detected)]):
            plans, whole, _, _, refusals, _ = prepare(source, cleared, None, region_evidence=evidence)
        self.assertFalse(refusals)
        _, box, _ = plans[1][0]
        with pdf.open(source) as doc:
            cap_rect = caption_records(doc[0])[0]["rect"]

        # Simulate translated Chinese caption expanding ~2.6 pt downward into table top
        translated = self.folder / "above-zh-raw.pdf"
        with pdf.open(cleared) as doc:
            page = doc[0]
            erase(page, cap_rect, images=0, graphics=0)
            page.insert_font(fontname="cjk", fontfile=self.cjk_font)
            page.insert_text((50, box.y0 - 0.1), "表 4：基准对比结果（含下行偏移侵入表顶）。", fontname="cjk", fontsize=9)
            doc.save(translated)

        outputs = (self.folder / "above-zh.pdf", self.folder / "above-en-zh.pdf")
        finish(translated, source, plans, whole, outputs, self.folder, [], native_regions=evidence)
        fin = json.loads((self.folder / "finishing.json").read_text(encoding="utf-8"))
        self.assertEqual(len(fin["caption_clearances"]), 1)
        move = fin["caption_clearances"][0]
        self.assertEqual(move["side"], "above")
        self.assertLess(move["dy"], 0)
        self.assertGreaterEqual(move["dy"], -5)
        self.assertEqual(move["interior_1_2_3"], [0, 0, 0])
        self.assertEqual(move["exterior_1_2_3"], [0, 0, 0])
        with pdf.open(outputs[0]) as zh:
            zh_text = unicodedata.normalize("NFKC", zh[0].get_text())
            self.assertIn(unicodedata.normalize("NFKC", "表 4：基准对比结果"), zh_text)
            self.assertIn("Independent prose above caption.", zh_text)

    def test_negative_no_safe_clearance_blocks_without_overwriting_prose_or_regions(self):
        # Negative A: Prose sits only ~2 pt below intruding caption -> shifting down would collide -> MUST block!
        source_a = self._below_table_pdf("tight-prose.pdf", prose_y=142.0, gap=0.12)
        cleared_a = self.folder / "tight-prose-cleared.pdf"
        evidence_a = []
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(50, 59.5, 350, 120.2))]):
            plans_a, _, _, _, refusals_a, _ = prepare(source_a, cleared_a, None, region_evidence=evidence_a)
        self.assertFalse(refusals_a)
        role_a, box_a, _ = plans_a[1][0]
        cap_a = pdf.Rect(evidence_a[0]["caption_boundary"][0]["rect"])
        tr_a = self.folder / "tight-prose-zh.pdf"
        with pdf.open(cleared_a) as doc:
            page = doc[0]
            erase(page, cap_a, images=0, graphics=0)
            page.insert_font(fontname="cjk", fontfile=self.cjk_font)
            page.insert_text((50, box_a.y1 + 6.95), "表 5：下方紧贴正文无让位空间。", fontname="cjk", fontsize=9)
            doc.save(tr_a)
        shared_a = {(1, role_a, tuple(box_a)): "bottom"}
        rej_a = []
        with self.assertRaisesRegex(ValueError, "occupied after typesetting"):
            restore(tr_a, source_a, plans_a, [], self.folder / "bad-a.pdf", (), {}, None,
                    shared_scanlines=shared_a, clearance_rejections=rej_a)
        self.assertEqual([r["reason"] for r in rej_a], ["no_safe_displacement"])

        # Negative B: Another protected table starts only 2 pt below intruding caption -> MUST block!
        source_b = self._below_table_pdf("tight-second-table.pdf", prose_y=None, gap=0.12)
        cleared_b = self.folder / "tight-second-cleared.pdf"
        evidence_b = []
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(50, 59.5, 350, 120.2))]):
            plans_b, _, _, _, refusals_b, _ = prepare(source_b, cleared_b, None, region_evidence=evidence_b)
        self.assertFalse(refusals_b)
        role_b, box_b, carrier_b = plans_b[1][0]
        cap_b = pdf.Rect(evidence_b[0]["caption_boundary"][0]["rect"])
        tr_b = self.folder / "tight-second-zh.pdf"
        with pdf.open(cleared_b) as doc:
            page = doc[0]
            erase(page, cap_b, images=0, graphics=0)
            page.insert_font(fontname="cjk", fontfile=self.cjk_font)
            page.insert_text((50, box_b.y1 + 6.95), "表 5：下方紧贴第二保护表。", fontname="cjk", fontsize=9)
            doc.save(tr_b)
        plans_b[1].append(("table", pdf.Rect(50, box_b.y1 + 11.0, 350, 190.0), carrier_b))
        shared_b = {(1, role_b, tuple(box_b)): "bottom"}
        rej_b = []
        with self.assertRaisesRegex(ValueError, "occupied after typesetting"):
            restore(tr_b, source_b, plans_b, [], self.folder / "bad-b.pdf", (), {}, None,
                    shared_scanlines=shared_b, clearance_rejections=rej_b)
        self.assertEqual([r["reason"] for r in rej_b], ["no_safe_displacement"])

        # Negative C: Above-table caption near page top ceiling -> shifting up exits page.rect -> MUST block!
        source_c = self._above_table_pdf("ceiling.pdf", table_y0=13.0, cap_baseline=9.0, top_prose_y=None)
        cleared_c = self.folder / "ceiling-cleared.pdf"
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(50, 12.5, 350, 68.0))]):
            plans_c, _, _, _, refusals_c, _ = prepare(source_c, cleared_c, None)
        self.assertFalse(refusals_c)
        _, box_c, _ = plans_c[1][0]
        with pdf.open(source_c) as doc:
            cap_c = caption_records(doc[0])[0]["rect"]
        tr_c = self.folder / "ceiling-zh.pdf"
        with pdf.open(cleared_c) as doc:
            page = doc[0]
            erase(page, cap_c, images=0, graphics=0)
            page.insert_font(fontname="cjk", fontfile=self.cjk_font)
            page.insert_text((50, box_c.y0 - 0.1), "表 4：紧贴页顶无法上移。", fontname="cjk", fontsize=9)
            doc.save(tr_c)
        rej_c = []
        with self.assertRaisesRegex(ValueError, "occupied after typesetting"):
            restore(tr_c, source_c, plans_c, [], self.folder / "bad-c.pdf", (), {}, None,
                    clearance_rejections=rej_c)
        self.assertEqual([r["reason"] for r in rej_c], ["no_safe_displacement"])

    def test_negative_non_caption_prose_and_deep_or_core_intrusion_are_never_moved(self):
        # Negative A: Non-caption prose/label intruding into table top (mirrors ESOD p.1 figure) -> MUST NEVER move!
        source = self._below_table_pdf("non-caption.pdf", prose_y=175.0, gap=0.12)
        cleared = self.folder / "non-caption-cleared.pdf"
        evidence = []
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(50, 59.5, 350, 120.2))]):
            plans, _, _, _, refusals, _ = prepare(source, cleared, None, region_evidence=evidence)
        self.assertFalse(refusals)
        role, box, _ = plans[1][0]
        cap_rect = pdf.Rect(evidence[0]["caption_boundary"][0]["rect"])
        shared = {(1, role, tuple(box)): "bottom"}

        tr_noncap = self.folder / "non-caption-zh.pdf"
        with pdf.open(cleared) as doc:
            page = doc[0]
            # Leave caption clean below, but put non-caption text intruding 2 pt into TOP of table (plenty of white space above!)
            page.insert_font(fontname="cjk", fontfile=self.cjk_font)
            page.insert_text((60, box.y0 - 0.5), "(分析关系) 普通标签文字侵入表顶。", fontname="cjk", fontsize=9)
            doc.save(tr_noncap)
        rej_noncap = []
        with self.assertRaisesRegex(ValueError, "occupied after typesetting"):
            restore(tr_noncap, source, plans, [], self.folder / "bad-noncap.pdf", (), {}, None,
                    shared_scanlines=shared, clearance_rejections=rej_noncap)
        self.assertEqual([r["reason"] for r in rej_noncap], ["protected_core_occupied"])

        # Negative B: Intrusion deeper than MAX_CAPTION_INTRUSION_PT (8 pt) -> MUST block with intrusion_exceeds_limit!
        tr_deep = self.folder / "deep-zh.pdf"
        with pdf.open(cleared) as doc:
            page = doc[0]
            erase(page, cap_rect, images=0, graphics=0)
            page.insert_font(fontname="cjk", fontfile=self.cjk_font)
            page.insert_text((50, box.y1 + 0.5), "表 5：深度侵入超过 8pt 阈值。", fontname="cjk", fontsize=9)
            doc.save(tr_deep)
        rej_deep = []
        with self.assertRaisesRegex(ValueError, "occupied after typesetting"):
            restore(tr_deep, source, plans, [], self.folder / "bad-deep.pdf", (), {}, None,
                    shared_scanlines=shared, clearance_rejections=rej_deep)
        self.assertEqual([r["reason"] for r in rej_deep], ["intrusion_exceeds_limit"])

        # Negative C: Valid slight caption intrusion PLUS stray text inside table core -> MUST block with protected_core_occupied!
        tr_core = self.folder / "core-zh.pdf"
        with pdf.open(cleared) as doc:
            page = doc[0]
            erase(page, cap_rect, images=0, graphics=0)
            page.insert_font(fontname="cjk", fontfile=self.cjk_font)
            page.insert_text((50, box.y1 + 6.95), "表 5：轻微侵入但表内核心被占。", fontname="cjk", fontsize=9)
            page.insert_text((80, 90), "STRAY", fontsize=9)
            doc.save(tr_core)
        rej_core = []
        with self.assertRaisesRegex(ValueError, "occupied after typesetting"):
            restore(tr_core, source, plans, [], self.folder / "bad-core.pdf", (), {}, None,
                    shared_scanlines=shared, clearance_rejections=rej_core)
        self.assertEqual([r["reason"] for r in rej_core], ["protected_core_occupied"])

    def test_p1_1_foreign_text_and_vector_paint_never_moved_and_per_line_bands(self):
        source = self._below_table_pdf("p11.pdf", prose_y=185.0, gap=0.12, two_lines=True)
        cleared = self.folder / "p11-cleared.pdf"
        evidence = []
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(50, 59.5, 350, 120.2))]):
            plans, whole, _, _, refusals, _ = prepare(source, cleared, None, region_evidence=evidence)
        self.assertFalse(refusals)
        role, box, _ = plans[1][0]
        cap_rect = pdf.Rect(evidence[0]["caption_boundary"][0]["rect"])
        shared = {(1, role, tuple(box)): "bottom"}

        # Negative A: Foreign text "Body[7]" placed INSIDE caption hull right of short 2nd line -> foreign_glyphs_in_carrier!
        tr_ft = self.folder / "p11-foreign-in.pdf"
        with pdf.open(cleared) as doc:
            pg = doc[0]
            erase(pg, cap_rect, images=0, graphics=0)
            pg.insert_font(fontname="cjk", fontfile=self.cjk_font)
            pg.insert_text((50, box.y1 + 6.95), "表 5：紧排多行中文表注第一行内容。", fontname="cjk", fontsize=9)
            pg.insert_text((50, box.y1 + 19.5), "第二行。", fontname="cjk", fontsize=9)
            pg.insert_text((140, box.y1 + 19.5), "Body[7]", fontsize=8)
            doc.save(tr_ft)
        rej_ft = []
        with self.assertRaisesRegex(ValueError, "occupied after typesetting"):
            restore(tr_ft, source, plans, [], self.folder / "p11-bad-ft.pdf", (), {}, None,
                    shared_scanlines=shared, clearance_rejections=rej_ft)
        self.assertEqual([r["reason"] for r in rej_ft], ["foreign_glyphs_in_carrier"])

        # Negative B: Red vector rectangle INSIDE caption hull (exact Opus probe2(a) trigger) -> nontext_paint_in_carrier!
        tr_vec = self.folder / "p11-vec-in.pdf"
        with pdf.open(cleared) as doc:
            pg = doc[0]
            erase(pg, cap_rect, images=0, graphics=0)
            pg.insert_font(fontname="cjk", fontfile=self.cjk_font)
            pg.insert_text((50, box.y1 + 6.95), "表 5：紧排多行中文表注第一行内容。", fontname="cjk", fontsize=9)
            pg.insert_text((50, box.y1 + 19.5), "第二行。", fontname="cjk", fontsize=9)
            pg.draw_rect(pdf.Rect(150, box.y1 + 13, 154, box.y1 + 16), color=(1, 0, 0), fill=(1, 0, 0))
            doc.save(tr_vec)
        rej_vec = []
        with self.assertRaisesRegex(ValueError, "occupied after typesetting"):
            restore(tr_vec, source, plans, [], self.folder / "p11-bad-vec.pdf", (), {}, None,
                    shared_scanlines=shared, clearance_rejections=rej_vec)
        self.assertEqual([r["reason"] for r in rej_vec], ["nontext_paint_in_carrier"])

        # Positive A: Non-caption "Body[7]" OUTSIDE caption x-envelope (Opus probe_g4 trigger) stays completely unmoved!
        tr_out = self.folder / "p11-foreign-out.pdf"
        with pdf.open(cleared) as doc:
            pg = doc[0]
            erase(pg, cap_rect, images=0, graphics=0)
            pg.insert_font(fontname="cjk", fontfile=self.cjk_font)
            pg.insert_text((50, box.y1 + 6.95), "表 5：紧排多行中文表注第一行内容。", fontname="cjk", fontsize=9)
            pg.insert_text((50, box.y1 + 19.5), "第二行。", fontname="cjk", fontsize=9)
            pg.insert_text((290, box.y1 + 19.5), "Body[7]", fontsize=8)
            doc.save(tr_out)
        with pdf.open(tr_out) as doc:
            before_y = [w[1] for w in doc[0].get_text("words") if w[4] == "Body[7]"][0]
        out_a = (self.folder / "p11-ok-zh.pdf", self.folder / "p11-ok-dual.pdf")
        finish(tr_out, source, plans, whole, out_a, self.folder, [], live=True, native_regions=evidence)
        fin = json.loads((self.folder / "finishing.json").read_text(encoding="utf-8"))
        self.assertEqual(fin["caption_clearances"][0]["glyph_count"], 22)
        self.assertLess(fin["caption_clearances"][0]["from"][2], 210.0)
        with pdf.open(out_a[0]) as doc:
            after_y = [w[1] for w in doc[0].get_text("words") if w[4] == "Body[7]"][0]
        self.assertAlmostEqual(before_y, after_y, places=2)

        # Positive B: Non-touching 2-line caption isolates into 2 per-line tight bands, leaving a lower-right marker untouched!
        tr_two = self.folder / "p11-two-bands.pdf"
        with pdf.open(cleared) as doc:
            pg = doc[0]
            erase(pg, cap_rect, images=0, graphics=0)
            pg.insert_font(fontname="cjk", fontfile=self.cjk_font)
            # Line 1 y≈116.8..129.7; Line 2 baseline=y1+22.5 -> y≈132.4..145.3 (2.7pt clear vertical gap -> 2 bands!)
            pg.insert_text((50, box.y1 + 6.95), "表 5：行距较宽的两行表注第一行内容。", fontname="cjk", fontsize=9)
            pg.insert_text((50, box.y1 + 22.5), "第二行。", fontname="cjk", fontsize=9)
            # Place a red vector mark right of short Line 2, BELOW Line 1's destination (y1_dst ≈ 134.2) -> y=137..140!
            pg.draw_rect(pdf.Rect(150, box.y1 + 17.5, 154, box.y1 + 20.5), color=(1, 0, 0), fill=(1, 0, 0))
            doc.save(tr_two)
        clr_two = []
        restore(tr_two, source, plans, [], self.folder / "p11-two-ok.pdf", (), {}, None,
                shared_scanlines=shared, caption_clearances=clr_two)
        self.assertEqual(len(clr_two), 1)
        self.assertEqual(clr_two[0]["band_count"], 2)
        self.assertEqual(clr_two[0]["interior_1_2_3"], [0, 0, 0])
        self.assertEqual(clr_two[0]["exterior_1_2_3"], [0, 0, 0])
        with pdf.open(tr_two) as a, pdf.open(self.folder / "p11-two-ok.pdf") as b:
            clip = pdf.Rect(148, box.y1 + 15, 156, box.y1 + 23)
            d_before = [tuple(round(v, 2) for v in d["rect"]) for d in a[0].get_drawings() if d["rect"].intersects(clip)]
            d_after = [tuple(round(v, 2) for v in d["rect"]) for d in b[0].get_drawings() if d["rect"].intersects(clip)]
            self.assertEqual(d_before, d_after)

    def test_p2_4_caption_identity_rejects_non_caption_wrong_id_wrong_role_and_supports_multiline_above(self):
        source = self._below_table_pdf("p24-below.pdf", prose_y=185.0, gap=0.12)
        cleared = self.folder / "p24-cleared.pdf"
        evidence = []
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(50, 59.5, 350, 120.2))]):
            plans, whole, _, _, refusals, _ = prepare(source, cleared, None, region_evidence=evidence)
        self.assertFalse(refusals)
        role, box, _ = plans[1][0]
        cap_rect = pdf.Rect(evidence[0]["caption_boundary"][0]["rect"])
        shared = {(1, role, tuple(box)): "bottom"}

        # All 5 negatives sit directly on the ACTUAL caption side (below Table 5, ~3.4pt intrusion, ample blank space below).
        bad_texts = (
            ("plain_prose", "紧接在表底的普通正文段落，没有任何表注编号。"),
            ("wrong_number", "表 6：错误编号的表注侵入表 5 底部。"),
            ("wrong_role", "图 5：错误角色的图注侵入表 5 底部。"),
            ("prose_ref", "表 5 给出了所有目标检测模型的结果对比分析。"),
            ("demo_word_in_live", "方法 5：模拟替换词不得在真实译文模式下放行。"),
        )
        for tag, text in bad_texts:
            tr = self.folder / f"p24-{tag}.pdf"
            with pdf.open(cleared) as doc:
                pg = doc[0]
                erase(pg, cap_rect, images=0, graphics=0)
                pg.insert_font(fontname="cjk", fontfile=self.cjk_font)
                pg.insert_text((50, box.y1 + 6.95), text, fontname="cjk", fontsize=9)
                doc.save(tr)
            rej = []
            with self.subTest(case=tag), self.assertRaisesRegex(ValueError, "occupied after typesetting"):
                restore(tr, source, plans, [], self.folder / f"p24-bad-{tag}.pdf", (), {}, None,
                        shared_scanlines=shared, demo_mode=False, clearance_rejections=rej)
            self.assertEqual([r["reason"] for r in rej], ["caption_identity_mismatch"], (tag, rej))

        # Also verify BabelDOC CJK ToUnicode \x03 space encoding matches strict caption heads while rejecting demo words in live mode.
        self.assertTrue(_matches_translated_caption_head("表\x035：不同高度域的结果。", "table", "Table", "5"))
        self.assertTrue(_matches_translated_caption_head("图\x031.（a）典型图像示例。", "figure", "Figure", "1"))
        self.assertFalse(_matches_translated_caption_head("表\x035\x03给出了结果。", "table", "Table", "5"))
        self.assertFalse(_matches_translated_caption_head("方法\x035.\x03模拟替换。", "table", "Table", "5", demo_mode=False))
        self.assertTrue(_matches_translated_caption_head("方法\x035.\x03模拟替换。", "table", "Table", "5", demo_mode=True))

        # Positive: Multi-line ABOVE-table caption where Line 1 holds "表 4：" and Line 2 intrudes into table top.
        above_src = self._above_table_pdf("p24-above.pdf", table_y0=120.0, cap_baseline=113.0, top_prose_y=35.0)
        # Add a 2-line English original caption above Table 4
        with pdf.open(above_src) as doc:
            pg = doc[0]
            orig_c = caption_records(pg)[0]["rect"]
            erase(pg, orig_c, images=0, graphics=0)
            pg.insert_text((50, 102.0), "Table 4. Quantitative comparison across", fontsize=9)
            pg.insert_text((50, 113.5), "multiple benchmark splits.", fontsize=9)
            doc.save(self.folder / "p24-above2.pdf")
        above_src2 = self.folder / "p24-above2.pdf"
        above_clr = self.folder / "p24-above-clr.pdf"
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(50, 119.5, 350, 175.0))]):
            plans_up, whole_up, _, _, ref_up, _ = prepare(above_src2, above_clr, None)
        self.assertFalse(ref_up)
        _, box_up, _ = plans_up[1][0]
        with pdf.open(above_src2) as doc:
            cap_up = caption_records(doc[0])[0]["rect"]
        tr_up = self.folder / "p24-above-zh.pdf"
        with pdf.open(above_clr) as doc:
            pg = doc[0]
            erase(pg, cap_up, images=0, graphics=0)
            pg.insert_font(fontname="cjk", fontfile=self.cjk_font)
            # Line 1 sits completely above box_up.y0; Line 2 intrudes ~2.5pt down into box_up.y0!
            pg.insert_text((50, box_up.y0 - 12.6), "表 4：多行上方表注第一行，", fontname="cjk", fontsize=9)
            pg.insert_text((50, box_up.y0 - 0.1), "第二行下行侵入表顶两磅。", fontname="cjk", fontsize=9)
            doc.save(tr_up)
        clr_up = []
        restore(tr_up, above_src2, plans_up, whole_up, self.folder / "p24-above-ok.pdf", (), {}, None,
                caption_clearances=clr_up)
        self.assertEqual(len(clr_up), 1)
        self.assertEqual(clr_up[0]["side"], "above")
        self.assertEqual(clr_up[0]["caption_ident"], "4")
        self.assertLess(clr_up[0]["dy"], 0)
        self.assertEqual(clr_up[0]["interior_1_2_3"], [0, 0, 0])
        self.assertEqual(clr_up[0]["exterior_1_2_3"], [0, 0, 0])
        with pdf.open(self.folder / "p24-above-ok.pdf") as zh:
            ztxt = unicodedata.normalize("NFKC", zh[0].get_text())
            self.assertIn(unicodedata.normalize("NFKC", "表 4：多行上方表注第一行"), ztxt)
            self.assertIn(unicodedata.normalize("NFKC", "第二行下行侵入表顶两磅"), ztxt)
            self.assertIn("Independent prose above caption.", ztxt)


if __name__ == "__main__":
    unittest.main()
