"""Positive and negative offline tests for generic technical identifier line-break protection."""
from __future__ import annotations

from io import BytesIO
import json
import unicodedata
import unittest

import pymupdf as pdf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ContentStream, NameObject, TextStringObject

from identifier_wrap import (
    _page_nonspace_multiset,
    is_technical_identifier,
    repair_page_identifier_breaks,
)
from fixture_assets import assets


CJK_FONT_PATH = str(assets() / "fonts" / "SourceHanSerifCN-Regular.ttf")


def _build_atomic_page(
    lines: list[tuple[float, float, list[tuple[str, float, float]]]],
    *,
    width: float = 420.0,
    height: float = 320.0,
    draw_rects: list[tuple[pdf.Rect, tuple[float, float, float]]] = (),
    rotated_items: list[tuple[float, float, str, float]] = (),
) -> bytes:
    """Build a synthetic PDF page using BabelDOC's atomic `BT Tf Tm Tj ET` glyph blocks.

    Each entry in `lines` is `(start_x, baseline_y_fitz, runs)` where each run is
    `(text, fontsize, dy_fitz)` so subscripts/superscripts can be placed cleanly.
    """
    cjk_font = pdf.Font(fontfile=CJK_FONT_PATH)
    latin_font = pdf.Font("helv")

    doc = pdf.open()
    page = doc.new_page(width=width, height=height)
    for rect, color in draw_rects:
        page.draw_rect(rect, color=color, fill=color)

    for start_x, base_y, runs in lines:
        x = start_x
        for text, fsize, dy in runs:
            for ch in text:
                if ord(ch) > 127:
                    page.insert_text((x, base_y + dy), ch, fontname="FCJK", fontfile=CJK_FONT_PATH, fontsize=fsize)
                    adv = cjk_font.text_length(ch, fontsize=fsize)
                else:
                    page.insert_text((x, base_y + dy), ch, fontname="helv", fontsize=fsize)
                    adv = latin_font.text_length(ch, fontsize=fsize)
                x += adv

    for rx, ry, rtext, rsize in rotated_items:
        page.insert_text((rx, ry), rtext, fontname="helv", fontsize=rsize, rotate=90)

    raw = doc.tobytes()
    doc.close()

    # Convert PyMuPDF's single-glyph `[Tm, Tf, TJ([x])]` blocks into exact BabelDOC `[Tf, Tm, Tj(x)]`.
    reader = PdfReader(BytesIO(raw))
    pypdf_page = reader.pages[0]
    cs = ContentStream(pypdf_page.get_contents(), reader)
    new_ops = []
    ops = cs.operations
    idx = 0
    while idx < len(ops):
        if ops[idx][1] == b"BT":
            end = idx + 1
            while end < len(ops) and ops[end][1] != b"ET":
                end += 1
            inner = ops[idx + 1:end]
            tm = [o for o in inner if o[1] == b"Tm"]
            tf = [o for o in inner if o[1] == b"Tf"]
            tj = [o for o in inner if o[1] == b"TJ"]
            if len(inner) == 3 and len(tm) == 1 and len(tf) == 1 and len(tj) == 1 and len(tj[0][0][0]) == 1:
                new_ops.append(([], b"BT"))
                new_ops.append(tf[0])
                new_ops.append(tm[0])
                new_ops.append(([tj[0][0][0][0]], b"Tj"))
                new_ops.append(([], b"ET"))
            else:
                new_ops.extend(ops[idx:end + 1])
            idx = end + 1
        else:
            new_ops.append(ops[idx])
            idx += 1
    cs.operations = new_ops
    pypdf_page.replace_contents(cs)
    writer = PdfWriter()
    writer.add_page(pypdf_page)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _extract_lines(page_bytes: bytes) -> list[tuple[pdf.Rect, str]]:
    with pdf.open(stream=page_bytes, filetype="pdf") as doc:
        result = []
        for block in doc[0].get_text("dict")["blocks"]:
            if block.get("type") != 0:
                continue
            for line in block.get("lines", ()):
                if line.get("dir") != (1.0, 0.0):
                    continue
                raw_txt = "".join(s["text"] for s in line.get("spans", ()))
                txt = "".join(
                    unicodedata.normalize("NFKC", c) if 0xF900 <= ord(c) <= 0xFAFF else c
                    for c in raw_txt
                )
                result.append((pdf.Rect(line["bbox"]), txt))
        result.sort(key=lambda item: (round(item[0].y0, 1), round(item[0].x0, 1)))
        return result


class IdentifierWrapTests(unittest.TestCase):
    def test_technical_identifier_classifier_positive_and_negative(self):
        for positive in (
            "FFM", "VCHM", "OrSM", "TestNet", "ResNet-50", "P3/P4/P5",
            "mAP50-95", "YOLOv8", "AI-TODv2", "LGN/V1", "Conv2d",
            "batch_size", "2025GXNSFAA069690", "Params/M", "fp16",
        ):
            with self.subTest(positive=positive):
                self.assertTrue(is_technical_identifier(positive))
        for negative in ("Hello", "Figure", "Table", "model", "cross-entropy", "1234", "A", ""):
            with self.subTest(negative=negative):
                self.assertFalse(is_technical_identifier(negative))

    def test_caption_ffm_split_repaired_without_overflow_or_font_change(self):
        raw = _build_atomic_page([
            (40.0, 100.0, [("图 1 架构框图：分别提取颜色和边缘信息。随后，FF", 9.0, 0.0)]),
            (40.0, 114.0, [("M 对双通路特征进行交互融合。", 9.0, 0.0)]),
        ])
        with pdf.open(stream=raw, filetype="pdf") as before_doc:
            before_ms = _page_nonspace_multiset(before_doc[0])
            orig_max_x1 = max(r.x1 for r, _ in _extract_lines(raw))

        patched, repairs, skipped = repair_page_identifier_breaks(
            raw, 3,
            translated_texts=["图 1 架构框图：分别提取颜色和边缘信息。随后，FFM 对双通路特征进行交互融合。"],
        )
        self.assertIsNotNone(patched)
        self.assertEqual(skipped, [])
        self.assertEqual(len(repairs), 1)
        self.assertEqual((repairs[0]["identifier"], repairs[0]["strategy"]), ("FFM", "push_down_cascade"))

        lines = _extract_lines(patched)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0][1].endswith("随后，"))
        self.assertTrue(lines[1][1].startswith("FFM 对双通路特征进行交互融合。"))
        self.assertLessEqual(max(r.x1 for r, _ in lines), orig_max_x1 + 0.5)
        with pdf.open(stream=patched, filetype="pdf") as after_doc:
            self.assertEqual(_page_nonspace_multiset(after_doc[0]), before_ms)

    def test_body_prose_vchm_resnet_and_slashed_layers_repaired(self):
        cases = [
            ("VCHM", "在颜色骨干中引入视觉皮层色相增强模块 VC", "HM 以强化色相特征表示。",
             "在颜色骨干中引入视觉皮层色相增强模块 VCHM 以强化色相特征表示。"),
            ("ResNet-50", "主干特征提取网络分别在标准骨干 ResNet-", "50 上开展消融实验验证。",
             "主干特征提取网络分别在标准骨干 ResNet-50 上开展消融实验验证。"),
            ("P3/P4/P5", "多尺度特征金字塔融合输出层级为 P3/", "P4/P5 三层特征图。",
             "多尺度特征金字塔融合输出层级为 P3/P4/P5 三层特征图。"),
        ]
        for expected_id, line1, line2, full_zh in cases:
            with self.subTest(identifier=expected_id):
                raw = _build_atomic_page([
                    (40.0, 80.0, [(line1, 9.5, 0.0)]),
                    (40.0, 95.0, [(line2, 9.5, 0.0)]),
                ])
                patched, repairs, skipped = repair_page_identifier_breaks(
                    raw, 1, translated_texts=[full_zh],
                )
                self.assertIsNotNone(patched)
                self.assertEqual(skipped, [])
                self.assertEqual([r["identifier"] for r in repairs], [expected_id])
                lines = _extract_lines(patched)
                self.assertTrue(any(expected_id in txt for _, txt in lines))

    def test_subscript_inline_formula_identifier_repaired_preserving_baseline_offset(self):
        raw = _build_atomic_page([
            (40.0, 100.0, [("性能评估指标包括标准格式下的 mAP", 10.0, 0.0)]),
            (40.0, 115.0, [("50-95", 7.0, 1.5), (" 与其他检测指标。", 10.0, 0.0)]),
        ])
        patched, repairs, skipped = repair_page_identifier_breaks(
            raw, 6, translated_texts=["性能评估指标包括标准格式下的 mAP{v1}与其他检测指标。"],
        )
        self.assertIsNotNone(patched)
        self.assertEqual(skipped, [])
        self.assertEqual(repairs[0]["identifier"], "mAP50-95")

        # Verify `50-95` remains on the same line as `mAP` AND retains its 1.5 pt subscript offset.
        with pdf.open(stream=patched, filetype="pdf") as doc:
            chars = [
                (ch["c"], ch["origin"][1], s["size"])
                for b in doc[0].get_text("rawdict")["blocks"] if b.get("type") == 0
                for ln in b["lines"] for s in ln["spans"] for ch in s["chars"]
            ]
        y_p = next(y for c, y, sz in chars if c == "P" and sz > 9.0)
        y_5 = next(y for c, y, sz in chars if c == "5" and sz < 8.0)
        self.assertAlmostEqual(y_5 - y_p, 1.5, delta=0.25)

    def test_push_down_extra_line_and_pull_up_fallback_respect_protected_regions(self):
        # Case A: Full 2-line paragraph with pure white space below -> push_down_extra_line succeeds.
        raw_open = _build_atomic_page([
            (40.0, 90.0, [("本文在多尺度特征提取网络中接入 VCH", 9.0, 0.0)]),
            (40.0, 104.0, [("M 并与标准主干网络进行多维度定量对比分析。", 9.0, 0.0)]),
        ])
        patched_open, repairs_open, _ = repair_page_identifier_breaks(
            raw_open, 2,
            translated_texts=["本文在多尺度特征提取网络中接入 VCHM 并与标准主干网络进行多维度定量对比分析。"],
        )
        self.assertIsNotNone(patched_open)
        self.assertEqual(repairs_open[0]["strategy"], "push_down_extra_line")
        self.assertEqual(len(_extract_lines(patched_open)), 3)

        # Case B: Protected region immediately below blocks extra line, Line 3 is full,
        # while Line 2 has horizontal slack inside col_x1 -> pull_up_within_margin!
        raw_pull = _build_atomic_page([
            (40.0, 76.0, [("首先通过颜色信息通路完整提取目标特征并保留细节结构信息。", 9.0, 0.0)]),
            (40.0, 90.0, [("随后引入双通路特征融合模块 FF", 9.0, 0.0)]),
            (40.0, 104.0, [("M 对双通路多尺度特征交互融合并完整输出最终目标检测结果。", 9.0, 0.0)]),
        ])
        protected_below = pdf.Rect(35.0, 112.0, 380.0, 220.0)
        patched_pull, repairs_pull, _ = repair_page_identifier_breaks(
            raw_pull, 2,
            protected_boxes=[protected_below],
            translated_texts=[
                "首先通过颜色信息通路完整提取目标特征并保留细节结构信息。随后引入双通路特征融合模块 FFM 对双通路多尺度特征交互融合并完整输出最终目标检测结果。"
            ],
        )
        self.assertIsNotNone(patched_pull)
        self.assertEqual(repairs_pull[0]["strategy"], "pull_up_within_margin")
        lines_pull = _extract_lines(patched_pull)
        self.assertTrue(any("FFM" in txt for _, txt in lines_pull))
        self.assertFalse(any(r.intersects(protected_below) for r, _ in lines_pull))

    def test_negative_no_false_merge_of_separate_acronyms(self):
        raw = _build_atomic_page([
            (40.0, 100.0, [("颜色信息通路顺序串联颜色拮抗模块 CAM", 9.0, 0.0)]),
            (40.0, 114.0, [("VCHM 共同增强低对比度目标的颜色线索。", 9.0, 0.0)]),
        ])
        # With translated_texts showing space-separated "CAM VCHM", must NOT merge into "CAMVCHM".
        patched, repairs, skipped = repair_page_identifier_breaks(
            raw, 2,
            translated_texts=["颜色信息通路顺序串联颜色拮抗模块 CAM VCHM 共同增强低对比度目标的颜色线索。"],
        )
        self.assertIsNone(patched)
        self.assertEqual(repairs, [])
        self.assertEqual(skipped, [])

        # Even without translated_texts, standalone conservative mode must NOT merge two >=2-char ALL-CAPS tokens.
        patched_fb, repairs_fb, _ = repair_page_identifier_breaks(raw, 2, translated_texts=None)
        self.assertIsNone(patched_fb)
        self.assertEqual(repairs_fb, [])

    def test_negative_blocked_below_and_full_line_fails_safe_without_intrusion(self):
        # Line 1 is widest (no pull-up slack inside col_x1); Line 2 is also full; protected region sits right below!
        raw = _build_atomic_page([
            (40.0, 90.0, [("颜色提取骨干网络采用视觉皮层增强模块 VCH", 9.0, 0.0)]),
            (40.0, 104.0, [("M 与方向选择模块协同完成多尺度特征提取。", 9.0, 0.0)]),
        ])
        protected_below = pdf.Rect(35.0, 111.0, 320.0, 220.0)
        patched, repairs, skipped = repair_page_identifier_breaks(
            raw, 4,
            protected_boxes=[protected_below],
            translated_texts=["颜色提取骨干网络采用视觉皮层增强模块 VCHM 与方向选择模块协同完成多尺度特征提取。"],
        )
        self.assertIsNone(patched)
        self.assertEqual(repairs, [])
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["reason"], "no_safe_reflow_space")

    def test_negative_protected_region_rotated_and_english_only_untouched(self):
        # 1. Split inside protected box is skipped.
        raw_prot = _build_atomic_page([
            (40.0, 100.0, [("图示内部标签 FF", 9.0, 0.0)]),
            (40.0, 114.0, [("M 融合模块。", 9.0, 0.0)]),
        ])
        patched, repairs, _ = repair_page_identifier_breaks(
            raw_prot, 1,
            protected_boxes=[pdf.Rect(35.0, 88.0, 220.0, 125.0)],
            translated_texts=["图示内部标签 FFM 融合模块。"],
        )
        self.assertIsNone(patched)
        self.assertEqual(repairs, [])

        # 2. Pure English lines without CJK are untouched.
        raw_en = _build_atomic_page([
            (40.0, 100.0, [("Feature Fusion Module FF", 9.0, 0.0)]),
            (40.0, 114.0, [("M combines dual-path cues.", 9.0, 0.0)]),
        ])
        patched_en, repairs_en, _ = repair_page_identifier_breaks(
            raw_en, 1, translated_texts=["Feature Fusion Module FFM combines dual-path cues."],
        )
        self.assertIsNone(patched_en)
        self.assertEqual(repairs_en, [])

        # 3. Rotated text is never touched.
        raw_rot = _build_atomic_page(
            [(40.0, 100.0, [("正常中文段落。", 9.0, 0.0)])],
            rotated_items=[(200.0, 200.0, "FF", 9.0), (214.0, 200.0, "M", 9.0)],
        )
        patched_rot, repairs_rot, _ = repair_page_identifier_breaks(
            raw_rot, 1, translated_texts=["FFM"],
        )
        self.assertIsNone(patched_rot)
        self.assertEqual(repairs_rot, [])

    def test_two_column_reflow_respects_right_column_gutter(self):
        # Left column has a split identifier; right column starts at x=255.
        raw = _build_atomic_page([
            (30.0, 90.0, [("左栏特征融合模块随后采用 FF", 9.0, 0.0)]),
            (30.0, 104.0, [("M 进行跨通路信息交互。", 9.0, 0.0)]),
            (255.0, 90.0, [("右栏正文保持原有列宽位置。", 9.0, 0.0)]),
            (255.0, 104.0, [("右栏第二行不受左栏重排影响。", 9.0, 0.0)]),
        ], width=460.0)
        patched, repairs, _ = repair_page_identifier_breaks(
            raw, 5,
            translated_texts=["左栏特征融合模块随后采用 FFM 进行跨通路信息交互。"],
        )
        self.assertIsNotNone(patched)
        self.assertEqual([r["identifier"] for r in repairs], ["FFM"])
        lines = _extract_lines(patched)
        left_lines = [(r, t) for r, t in lines if r.x0 < 150.0]
        right_lines = [(r, t) for r, t in lines if r.x0 >= 250.0]
        self.assertTrue(any("FFM" in t for _, t in left_lines))
        self.assertTrue(all(r.x1 <= 251.0 for r, _ in left_lines))
        self.assertEqual(len(right_lines), 2)

    def test_p1_1_cascade_preserves_non_split_word_boundary_no_camvchm_glue(self):
        # Codex P1-1A counterexample: fixing FF|M on line 0/1 cascades CAM down onto line 2
        # right before VCHM (where line break had dropped the space glyph).
        # Must keep "CAM VCHM" separate in BOTH PyMuPDF and pypdf, never gluing "CAMVCHM"!
        raw = _build_atomic_page([
            (40.0, 90.0, [("本文先采用特征融合模块 FF", 9.0, 0.0)]),
            (40.0, 104.0, [("M 并将特征送入通道模块 CAM", 9.0, 0.0)]),
            (40.0, 118.0, [("VCHM 完成多尺度增强。", 9.0, 0.0)]),
        ])
        full_unit = "本文先采用特征融合模块 FFM 并将特征送入通道模块 CAM VCHM 完成多尺度增强。"
        patched, repairs, skipped = repair_page_identifier_breaks(
            raw, 1, translated_texts=[full_unit],
        )
        self.assertIsNotNone(patched)
        self.assertEqual(skipped, [])
        self.assertEqual([r["identifier"] for r in repairs], ["FFM"])
        lines = _extract_lines(patched)
        joined_lines = "\n".join(t for _, t in lines)
        self.assertIn("FFM", joined_lines)
        self.assertNotIn("CAMVCHM", joined_lines)
        self.assertTrue(
            any("CAM VCHM" in t for _, t in lines)
            or (any("CAM" in t for _, t in lines) and any("VCHM" in t for _, t in lines))
        )
        pypdf_txt = PdfReader(BytesIO(patched)).pages[0].extract_text() or ""
        self.assertNotIn("CAMVCHM", pypdf_txt)

    def test_p1_1_global_pool_and_same_unit_distractor_cannot_force_false_merge(self):
        # Codex P1-1B counterexample: paragraph has space-separated "CAM VCHM" across line break,
        # while another unit (and even a later clause in the same unit) contains "CAMVCHM".
        raw = _build_atomic_page([
            (40.0, 90.0, [("本文在颜色支路顺序串联模块 CAM", 9.0, 0.0)]),
            (40.0, 104.0, [("VCHM 以提升低对比度目标表示。", 9.0, 0.0)]),
        ])
        texts_other_unit = [
            "本文在颜色支路顺序串联模块 CAM VCHM 以提升低对比度目标表示。",
            "消融实验表中组合命名记作 CAMVCHM 用于对照。",
        ]
        patched, repairs, skipped = repair_page_identifier_breaks(
            raw, 2, translated_texts=texts_other_unit,
        )
        self.assertIsNone(patched)
        self.assertEqual(repairs, [])
        self.assertEqual(skipped, [])

        # Even if the SAME unit contains "CAMVCHM" elsewhere, the local seam still has "CAM VCHM".
        texts_same_unit = [
            "本文在颜色支路顺序串联模块 CAM VCHM 以提升低对比度目标表示，简称 CAMVCHM 组合。",
        ]
        patched_same, repairs_same, skipped_same = repair_page_identifier_breaks(
            raw, 2, translated_texts=texts_same_unit,
        )
        self.assertIsNone(patched_same)
        self.assertEqual(repairs_same, [])
        self.assertEqual(skipped_same, [])

    def test_p1_2_skipped_wrap_binds_to_delivery_review_and_blocks_export(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import delivery
        from diagnostics import atomic_json

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            task = root / "protected" / "TEST_ONLY-skip-gate"
            audit = task / "skill-readback-abcdef1234"
            pdf_dir = task / "pdf"
            audit.mkdir(parents=True)
            pdf_dir.mkdir(parents=True)
            src = root / "source.pdf"
            for p, txt in (
                (src, "Original"),
                (pdf_dir / "source.TEST_ONLY.zh.pdf", "ZH"),
                (pdf_dir / "source.TEST_ONLY.en-zh.pdf", "DUAL"),
            ):
                with pdf.open() as d:
                    d.new_page().insert_text((40, 60), txt)
                    d.save(p)
            finishing_path = task / "finishing.json"
            atomic_json(finishing_path, {
                "identifier_wrap_repairs": [],
                "identifier_wrap_skipped": [
                    {"page": 4, "identifiers": ["VCHM"], "reason": "no_safe_reflow_space"},
                ],
            })
            term_audit_path = task / "document-term-audit.json"
            atomic_json(term_audit_path, {
                "schema": 1, "policy": "fixture", "units": 0, "reviewed": 0,
                "candidate_sha256": "0" * 64, "findings": [], "unresolved_units": [], "status": "CHECKED",
            })
            term_audit_sha = delivery.hash_file(term_audit_path)
            term_block = {
                "path": str(term_audit_path),
                "sha256": term_audit_sha,
                "status": "CHECKED",
                "blocking_count": 0,
                "note_count": 0,
                "notes": [],
            }
            files = {
                kind: {
                    "path": str(pdf_dir / f"source.TEST_ONLY.{kind}.pdf"),
                    "sha256": delivery.hash_file(pdf_dir / f"source.TEST_ONLY.{kind}.pdf"),
                    "bytes": (pdf_dir / f"source.TEST_ONLY.{kind}.pdf").stat().st_size,
                }
                for kind in ("zh", "en-zh")
            }
            atomic_json(task / "result.json", {
                "status": "TEST_ONLY_LAYOUT_PRODUCED",
                "source": str(src),
                "source_sha256": delivery.hash_file(src),
                "resource_mode": "default",
                "files": files,
                "finishing_sha256": delivery.hash_file(finishing_path),
                "document_term_audit_sha256": term_audit_sha,
            })
            job = {"exit_code": 0, "error": None, "members_after_root_exit": [],
                   "remaining_at_job_close": [], "resource_mode": "default"}
            atomic_json(task / "run-receipt.json", job)
            atomic_json(audit / "run-receipt.json", job)
            (task / "endpoint.jsonl").write_text("", encoding="utf-8")

            # 1. Non-empty skipped list must FAIL CLOSED in reviewed_layout & export_reviewed,
            # reporting page, identifier, and reason!
            atomic_json(audit / "review-checks.json", {
                "resource_mode": "default",
                "pages": [{"sheet_geometry": True, "dual_left_text_match": True, "dual_right_text_match": True}],
                "actual_protected_regions": [],
                "identifier_wrap": {
                    "status": "SKIPPED_REVIEW_REQUIRED",
                    "repairs": [],
                    "skipped": [{"page": 4, "identifiers": ["VCHM"], "reason": "no_safe_reflow_space"}],
                },
                "document_term_audit": term_block,
            })
            delivery.bind_readback(task, audit, delivery.check_digest(task))
            with self.assertRaisesRegex(ValueError, r"page 4.*VCHM.*no_safe_reflow_space"):
                delivery.reviewed_layout(task, audit.name)
            with self.assertRaisesRegex(ValueError, r"page 4.*VCHM.*no_safe_reflow_space"):
                delivery.export_reviewed(task, audit.name, root / "out", [root / "protected"])

            # 2. Missing identifier_wrap check when finishing_sha256 is bound must also FAIL CLOSED!
            atomic_json(audit / "review-checks.json", {
                "resource_mode": "default",
                "pages": [{"sheet_geometry": True, "dual_left_text_match": True, "dual_right_text_match": True}],
                "actual_protected_regions": [],
                "document_term_audit": term_block,
            })
            delivery.bind_readback(task, audit, delivery.check_digest(task))
            with self.assertRaisesRegex(ValueError, "missing the identifier wrap check"):
                delivery.reviewed_layout(task, audit.name)

            # 3. Clean status passes, and tampering finishing.json breaks digest binding.
            atomic_json(finishing_path, {"identifier_wrap_repairs": [], "identifier_wrap_skipped": []})
            res = json.loads((task / "result.json").read_text(encoding="utf-8"))
            res["finishing_sha256"] = delivery.hash_file(finishing_path)
            atomic_json(task / "result.json", res)
            atomic_json(audit / "review-checks.json", {
                "resource_mode": "default",
                "pages": [{"sheet_geometry": True, "dual_left_text_match": True, "dual_right_text_match": True}],
                "actual_protected_regions": [],
                "identifier_wrap": {"status": "CLEAN", "repairs": [], "skipped": []},
                "document_term_audit": term_block,
            })
            delivery.bind_readback(task, audit, delivery.check_digest(task))
            delivery.reviewed_layout(task, audit.name)
            atomic_json(finishing_path, {"identifier_wrap_repairs": [{"page": 1}], "identifier_wrap_skipped": []})
            with self.assertRaisesRegex(ValueError, "finishing layout receipt changed"):
                delivery.reviewed_layout(task, audit.name)

    def test_p1_1_finishing_receipt_and_wrap_fields_required_before_first_readback(self):
        from pathlib import Path
        import sys
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import check as check_mod
        import delivery
        from diagnostics import atomic_json

        def build_task(root: Path, name: str, *, status: str = "REAL_LAYOUT_PRODUCED", extra_result: dict | None = None):
            task = root / "protected" / name
            audit = task / "skill-readback-0123456789"
            pdf_dir = task / "pdf"
            audit.mkdir(parents=True)
            pdf_dir.mkdir(parents=True)
            src = root / f"{name}.pdf"
            for p, txt in (
                (src, "Original"),
                (pdf_dir / f"{name}-zh.pdf", "ZH"),
                (pdf_dir / f"{name}-en-zh.pdf", "DUAL"),
            ):
                with pdf.open() as d:
                    if p.name.endswith("en-zh.pdf"):
                        pg = d.new_page(width=200, height=100)
                        pg.insert_text((20, 40), "Original")
                        pg.insert_text((120, 40), "ZH")
                    else:
                        pg = d.new_page(width=100, height=100)
                        pg.insert_text((20, 40), txt)
                    d.save(p)
            files = {
                kind: {
                    "path": str(pdf_dir / f"{name}-{kind}.pdf"),
                    "sha256": delivery.hash_file(pdf_dir / f"{name}-{kind}.pdf"),
                    "bytes": (pdf_dir / f"{name}-{kind}.pdf").stat().st_size,
                }
                for kind in ("zh", "en-zh")
            }
            result_data = {
                "status": status,
                "source": str(src),
                "source_sha256": delivery.hash_file(src),
                "resource_mode": "default",
                "bibliography_bypass": [],
                "files": files,
                **(extra_result or {}),
            }
            atomic_json(task / "result.json", result_data)
            job = {"exit_code": 0, "error": None, "members_after_root_exit": [],
                   "remaining_at_job_close": [], "resource_mode": "default"}
            atomic_json(task / "run-receipt.json", job)
            atomic_json(audit / "run-receipt.json", job)
            (task / "endpoint.jsonl").write_text("", encoding="utf-8")
            atomic_json(task / "scope.json", {"regions": {}, "front_matter": None})
            atomic_json(task / "translation-plan.json", {"local_lines": []})
            atomic_json(task / "reviewed.json", {})
            return task, audit

        def run_check(task: Path, audit: Path):
            review_path = audit / "review-checks.json"
            if review_path.exists():
                review_path.unlink()
            with patch.object(check_mod, "sheets"), patch.object(
                sys, "argv", ["check.py", str(task), "--review-checks", str(review_path)],
            ):
                check_mod.main()
            return json.loads(review_path.read_text(encoding="utf-8"))

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()

            # 1. REAL_LAYOUT_PRODUCED missing finishing.json and finishing_sha256 before first readback -> FAIL CLOSED!
            t1, a1 = build_task(root, "real-no-finishing", extra_result={"transform": "source-bound offline repair"})
            with self.assertRaisesRegex(ValueError, "finishing_sha256"):
                run_check(t1, a1)
            with self.assertRaisesRegex(ValueError, "finishing_sha256"):
                delivery.check_digest(t1)

            # 2. REAL_LAYOUT_PRODUCED with finishing_sha256 present, but finishing.json deleted -> FAIL CLOSED!
            t2, a2 = build_task(root, "real-missing-file", extra_result={"finishing_sha256": "a" * 64})
            with self.assertRaisesRegex(ValueError, "finishing.json.*missing"):
                run_check(t2, a2)
            with self.assertRaisesRegex(ValueError, "finishing.json.*missing"):
                delivery.check_digest(t2)

            # 3. finishing.json exists & sha matches, but identifier_wrap_skipped field is OMITTED -> FAIL CLOSED!
            # Must NEVER treat missing field as [] / CLEAN.
            t3, a3 = build_task(root, "real-missing-field")
            atomic_json(t3 / "finishing.json", {"schema": 2, "identifier_wrap_repairs": []})
            r3 = json.loads((t3 / "result.json").read_text(encoding="utf-8"))
            r3["layout_receipt_schema"] = 2
            r3["finishing_sha256"] = delivery.hash_file(t3 / "finishing.json")
            atomic_json(t3 / "result.json", r3)
            with self.assertRaisesRegex(ValueError, "missing required identifier_wrap_repairs or identifier_wrap_skipped"):
                run_check(t3, a3)
            with self.assertRaisesRegex(ValueError, "missing required identifier_wrap_repairs or identifier_wrap_skipped"):
                delivery.check_digest(t3)

            # 4. Mutating status to TEST_ONLY_LAYOUT_PRODUCED (with or without layout_receipt_schema)
            #    and omitting finishing.json / finishing_sha256 must STILL FAIL CLOSED (no test_only bypass!).
            for label, extra in (
                ("testonly-v2-missing", {"layout_receipt_schema": 2}),
                ("testonly-unversioned-bypass-attempt", {}),
            ):
                with self.subTest(case=label):
                    t4, a4 = build_task(
                        root, label, status="TEST_ONLY_LAYOUT_PRODUCED", extra_result=extra,
                    )
                    with self.assertRaisesRegex(ValueError, "finishing_sha256"):
                        run_check(t4, a4)
                    with self.assertRaisesRegex(ValueError, "finishing_sha256"):
                        delivery.check_digest(t4)
                    atomic_json(a4 / "review-checks.json", {
                        "resource_mode": "default",
                        "pages": [{"sheet_geometry": True, "dual_left_text_match": True, "dual_right_text_match": True}],
                        "actual_protected_regions": [],
                    })
                    atomic_json(a4 / "readback-binding.json", {
                        "schema": 2, "run_id": t4.name, "inputs": {},
                        "checks_sha256": delivery.hash_file(a4 / "review-checks.json"),
                        "job_sha256": delivery.hash_file(a4 / "run-receipt.json"),
                    })
                    with self.assertRaisesRegex(ValueError, "finishing_sha256"):
                        delivery.reviewed_layout(t4, a4.name)

            # 5. Positive case: explicit empty lists [] with schema 2, valid finishing_sha256,
            #    and bound document-term-audit.json -> CLEAN & passes!
            t5, a5 = build_task(root, "real-clean-explicit-empty")
            atomic_json(t5 / "finishing.json", {
                "schema": 2,
                "identifier_wrap_repairs": [],
                "identifier_wrap_skipped": [],
            })
            atomic_json(t5 / "document-term-audit.json", {
                "schema": 1,
                "policy": "p",
                "units": 0,
                "reviewed": 0,
                "candidate_sha256": "0" * 64,
                "findings": [],
                "unresolved_units": [],
                "status": "CHECKED",
            })
            r5 = json.loads((t5 / "result.json").read_text(encoding="utf-8"))
            r5["layout_receipt_schema"] = 2
            r5["finishing_sha256"] = delivery.hash_file(t5 / "finishing.json")
            r5["document_term_audit_sha256"] = delivery.hash_file(t5 / "document-term-audit.json")
            atomic_json(t5 / "result.json", r5)
            checked = run_check(t5, a5)
            self.assertEqual(checked["identifier_wrap"], {"status": "CLEAN", "repairs": [], "skipped": []})
            self.assertEqual(checked["document_term_audit"]["notes"], [])
            delivery.bind_readback(t5, a5, delivery.check_digest(t5))
            _, page_count, binding = delivery.reviewed_layout(t5, a5.name)
            self.assertEqual(page_count, 1)
            self.assertEqual(binding["inputs"]["finishing.json"], r5["finishing_sha256"])
            self.assertEqual(binding["inputs"]["document-term-audit.json"], r5["document_term_audit_sha256"])

            # 6. Forging review-checks.json to claim skipped=[] when finishing.json has skipped -> FAIL CLOSED!
            atomic_json(t5 / "finishing.json", {
                "schema": 2,
                "identifier_wrap_repairs": [],
                "identifier_wrap_skipped": [{"page": 1, "identifiers": ["FFM"], "reason": "insufficient_local_anchor"}],
            })
            r5["finishing_sha256"] = delivery.hash_file(t5 / "finishing.json")
            atomic_json(t5 / "result.json", r5)
            delivery.bind_readback(t5, a5, delivery.check_digest(t5))
            with self.assertRaisesRegex(ValueError, "disagrees with finishing.json"):
                delivery.reviewed_layout(t5, a5.name)

    def test_p1_2_detected_splits_without_safe_anchor_or_editable_line_enter_skipped(self):
        # 1. Codex P1-2 exact counterexample: αFF | Mβ with contiguous FFM in unit ->
        #    must NOT reflow, and MUST emit a traceable skipped record!
        raw_alpha_beta = _build_atomic_page([
            (40.0, 90.0, [("本文结合模块 αFF", 9.0, 0.0)]),
            (40.0, 104.0, [("Mβ 进行融合。", 9.0, 0.0)]),
        ])
        for unit_text in ("本文结合模块 αFFMβ 进行融合。", "本文结合模块 {v1}FFM{v2} 进行融合。"):
            with self.subTest(unit=unit_text):
                patched, repairs, skipped = repair_page_identifier_breaks(
                    raw_alpha_beta, 3, translated_texts=[unit_text],
                )
                self.assertIsNone(patched)
                self.assertEqual(repairs, [])
                self.assertEqual(
                    skipped,
                    [{"page": 3, "identifiers": ["FFM"], "reason": "insufficient_local_anchor"}],
                )

        # 2. Single-sided formula interference (αFF | M 进行融合。) must also stay conservative & log skip
        #    (no relaxation of auto-reflow permission!).
        raw_one_side = _build_atomic_page([
            (40.0, 90.0, [("本文结合模块 αFF", 9.0, 0.0)]),
            (40.0, 104.0, [("M 进行融合。", 9.0, 0.0)]),
        ])
        patched_os, repairs_os, skipped_os = repair_page_identifier_breaks(
            raw_one_side, 4, translated_texts=["本文结合模块 {v1}FFM 进行融合。"],
        )
        self.assertIsNone(patched_os)
        self.assertEqual(repairs_os, [])
        self.assertEqual(
            skipped_os,
            [{"page": 4, "identifiers": ["FFM"], "reason": "insufficient_local_anchor"}],
        )

        # 3. Unmatched paragraph unit for a real split (FF | M) must enter skipped, not silently disappear!
        raw_unmatched = _build_atomic_page([
            (40.0, 90.0, [("本段介绍特征融合模块 FF", 9.0, 0.0)]),
            (40.0, 104.0, [("M 的多尺度交互。", 9.0, 0.0)]),
        ])
        patched_u, repairs_u, skipped_u = repair_page_identifier_breaks(
            raw_unmatched, 5, translated_texts=["完全无关的另一段译文。"],
        )
        self.assertIsNone(patched_u)
        self.assertEqual(repairs_u, [])
        self.assertEqual(
            skipped_u,
            [{"page": 5, "identifiers": ["FFM"], "reason": "unmatched_paragraph_unit"}],
        )

        # 4. Non-editable inline formula glyph intersecting a split line -> discovered & recorded in skipped!
        raw_non_edit = _build_atomic_page([
            (40.0, 90.0, [("本文采用特征融合模块 FF", 9.0, 0.0)]),
            (40.0, 104.0, [("M 完成跨尺度融合。", 9.0, 0.0)]),
        ])
        # Inject an uneditable multi-glyph Tj right over line 0 so line 0 becomes editable=False.
        with pdf.open(stream=raw_non_edit, filetype="pdf") as d:
            d[0].insert_text((90.0, 90.0), "x+y", fontsize=8.0)
            raw_non_edit_with_formula = d.tobytes()
        patched_ne, repairs_ne, skipped_ne = repair_page_identifier_breaks(
            raw_non_edit_with_formula, 6,
            translated_texts=["本文采用特征融合模块 FFM 完成跨尺度融合。"],
        )
        self.assertIsNone(patched_ne)
        self.assertEqual(repairs_ne, [])
        self.assertTrue(
            any(item["page"] == 6 and "FFM" in item["identifiers"] for item in skipped_ne),
            f"Expected FFM skipped on non-editable line, got {skipped_ne}",
        )

        # 5. Preserve CAM / VCHM independent word boundary (must NOT merge AND must NOT emit false skip!).
        raw_cam_vchm = _build_atomic_page([
            (40.0, 90.0, [("本文结合 α CAM", 9.0, 0.0)]),
            (40.0, 104.0, [("VCHM β 完成增强。", 9.0, 0.0)]),
        ])
        patched_cv, repairs_cv, skipped_cv = repair_page_identifier_breaks(
            raw_cam_vchm, 7,
            translated_texts=["本文结合 {v1} CAM VCHM {v2} 完成增强。", "消融表中的 CAMVCHM 仅作对比。"],
        )
        self.assertIsNone(patched_cv)
        self.assertEqual(repairs_cv, [])
        self.assertEqual(skipped_cv, [])


if __name__ == "__main__":
    unittest.main()
