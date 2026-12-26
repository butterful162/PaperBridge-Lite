"""Generic post-typesetting technical identifier line-break protection.

Repairs technical identifiers (e.g., FFM, VCHM, ResNet-50, P3/P4/P5, mAP50-95)
split mid-token across line breaks by upstream CJK typesetting without modifying
fonts, font sizes, protected regions, or text content. Operates strictly by
repositioning atomic BabelDOC `BT Tf Tm Tj ET` glyph coordinates inside verified
column bounds with paragraph-bound membership proof, word-boundary preservation,
reading-order verification, and fail-safe collision checks.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from io import BytesIO
import logging
import re
from statistics import median
from typing import Iterable
import unicodedata

import numpy as np
import pymupdf as pdf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ContentStream, FloatObject


CJK_RE = re.compile(r"[\u4e00-\u9fff]")
IDENT_CHAR_RE = re.compile(r"[A-Za-z0-9_./-]")
IDENT_RUN_RE = re.compile(r"[A-Za-z0-9_./-]+")
IDENT_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]*[A-Za-z0-9]$")
PLACEHOLDER_RE = re.compile(r"\{v\d+\}")

CLOSING_PUNCT = set("，。、；：！？）》】」』”’.,;:!?)]}%·")
OPENING_PUNCT = set("（《【「『“‘([")

SAFE_BT_STATE_OPS = {
    b"g", b"G", b"rg", b"RG", b"k", b"K", b"gs", b"Tr", b"Tc", b"Tw", b"Tz", b"TL",
}


def _norm_cjk_compat(text: str) -> str:
    """Normalize CJK Compatibility Ideographs (U+F900..U+FAFF) while keeping punctuation intact."""
    return "".join(
        unicodedata.normalize("NFKC", c) if 0xF900 <= ord(c) <= 0xFAFF else c
        for c in text
    )


def is_technical_identifier(token: str) -> bool:
    """Return True iff `token` is a structured technical identifier that must stay intact."""
    tok = token.strip()
    if len(tok) < 2 or not IDENT_TOKEN_RE.match(tok):
        return False
    if ".." in tok or "//" in tok or "--" in tok:
        return False
    uppers = sum(1 for c in tok if c.isupper())
    has_alpha = any(c.isalpha() for c in tok)
    has_digit = any(c.isdigit() for c in tok)
    if uppers >= 2:
        return True
    if has_alpha and has_digit:
        return True
    if "_" in tok and has_alpha:
        return True
    if "/" in tok:
        parts = tok.split("/")
        if all(1 <= len(p) <= 8 and p.isalnum() for p in parts) and any(
            any(c.isupper() or c.isdigit() for c in p) for p in parts
        ):
            return True
    return False


def _normalize_pool(translated_texts: Iterable[str] | None) -> list[str] | None:
    if translated_texts is None:
        return None
    pool = []
    for text in translated_texts:
        if isinstance(text, str) and text.strip():
            cleaned = _norm_cjk_compat(text.replace("{paperbridge_join}", " ").replace("\u00a0", " "))
            pool.append(cleaned)
    return pool if pool else None


def _flex_anchor_pattern(anchor: str) -> str:
    """Build a regex matching `anchor` while allowing optional whitespace or `{vN}` between chars."""
    if not anchor:
        return ""
    return r"(?:\s|\{v\d+\})*".join(re.escape(ch) for ch in anchor)


def _extract_local_anchor(text: str, *, from_end: bool, max_len: int = 10) -> str:
    """Extract contiguous non-space anchor characters immediately adjacent to a split seam."""
    cleaned = _norm_cjk_compat(text)
    nonspace = "".join(ch for ch in cleaned if not ch.isspace())
    if not nonspace:
        return ""
    if from_end:
        tail = nonspace[-max_len:]
        # Prefer CJK / standard punctuation / ASCII word characters (skip inline math symbols).
        m = re.search(r"[\u4e00-\u9fffA-Za-z0-9，。、；：！？（）()《》“”‘’.,:;/_-]+$", tail)
        return m.group(0)[-min(max_len, len(m.group(0))):] if m else ""
    head = nonspace[:max_len]
    m = re.match(r"^[\u4e00-\u9fffA-Za-z0-9，。、；：！？（）()《》“”‘’.,:;/_-]+", head)
    return m.group(0)[:min(max_len, len(m.group(0)))] if m else ""


def _paragraph_matches_unit(para_cjk: str, unit_text: str) -> bool:
    """Confirm `unit_text` genuinely corresponds to the current paragraph (not another unit)."""
    unit_cjk = "".join(CJK_RE.findall(unit_text))
    if not para_cjk or not unit_cjk:
        return False
    if len(para_cjk) <= 6:
        return para_cjk in unit_cjk
    if para_cjk in unit_cjk or unit_cjk in para_cjk:
        return True
    # Check CJK 3-gram overlap to tolerate minor inline-math/citation differences.
    p_grams = {para_cjk[i:i + 3] for i in range(len(para_cjk) - 2)}
    u_grams = {unit_cjk[i:i + 3] for i in range(len(unit_cjk) - 2)}
    if not p_grams:
        return False
    overlap = len(p_grams & u_grams) / len(p_grams)
    return overlap >= 0.5


def _matching_units_for_paragraph(para: list["VisualLine"], text_pool: list[str] | None) -> list[str] | None:
    """Restrict `text_pool` strictly to translated unit(s) matching this paragraph."""
    if text_pool is None:
        return None
    para_cjk = "".join(CJK_RE.findall(_norm_cjk_compat("".join(ln.text for ln in para))))
    matched = [unit for unit in text_pool if _paragraph_matches_unit(para_cjk, unit)]
    return matched


def _classify_split_candidate(
    left: str,
    right: str,
    left_glyphs: list["AtomicGlyph"],
    right_glyphs: list["AtomicGlyph"],
    para_units: list[str] | None,
    *,
    before_text: str = "",
    after_text: str = "",
) -> tuple[str, str | None]:
    """Separate split-candidate discovery from strict auto-reflow permission.

    Returns:
      - ``("not_a_split", None)``: not a technical identifier or proved separate words.
      - ``("repair", None)``: confirmed split with local-anchor proof; safe to attempt reflow.
      - ``("skip", reason)``: confirmed/likely split that cannot be safely auto-reflowed
        and MUST be recorded in ``identifier_wrap_skipped`` for audit review.
    """
    joined = left + right
    if not is_technical_identifier(joined):
        return "not_a_split", None

    if para_units is not None:
        if not para_units:
            if (
                left[-1] not in "-/_"
                and right[0] not in "-/_"
                and len(left) >= 2
                and left.isupper()
                and len(right) >= 2
                and right.isupper()
            ):
                return "not_a_split", None
            return "skip", "unmatched_paragraph_unit"

        pre_full = _extract_local_anchor(before_text, from_end=True, max_len=8)
        post_full = _extract_local_anchor(after_text, from_end=False, max_len=8)
        # Try progressively shorter local anchors; also include pure CJK/punct tail/head
        # so an adjacent rendered inline-formula subscript (e.g. `50` for `{v4}`) never hides `和`.
        pre_cands = [pre_full[-k:] for k in (8, 5, 3, 2) if len(pre_full) >= k]
        pre_cjk_tail = re.search(r"[\u4e00-\u9fff，。、；：！？（）()《》“”‘’]+$", pre_full)
        if pre_cjk_tail and pre_cjk_tail.group(0) not in pre_cands:
            pre_cands.append(pre_cjk_tail.group(0))
        if not pre_cands and pre_full:
            pre_cands = [pre_full]
        post_cands = [post_full[:k] for k in (8, 5, 3, 2) if len(post_full) >= k]
        post_cjk_head = re.match(r"^[\u4e00-\u9fff，。、；：！？（）()《》“”‘’]+", post_full)
        if post_cjk_head and post_cjk_head.group(0) not in post_cands:
            post_cands.append(post_cjk_head.group(0))
        if not post_cands and post_full:
            post_cands = [post_full]

        # 1. Explicit negation — if THIS paragraph's matched unit separates `left` and `right`
        # with whitespace at this local anchor position, strictly reject merging and do NOT flag.
        if pre_cands or post_cands:
            for pre in (pre_cands or [""]):
                for post in (post_cands or [""]):
                    if not pre and not post:
                        continue
                    sep_pat = re.compile(
                        _flex_anchor_pattern(pre)
                        + r"(?:\s|\{v\d+\})*"
                        + rf"(?<![A-Za-z0-9_/-]){re.escape(left)}\s+{re.escape(right)}(?![A-Za-z0-9_/-])"
                        + r"(?:\s|\{v\d+\})*"
                        + _flex_anchor_pattern(post)
                    )
                    if any(sep_pat.search(unit) for unit in para_units):
                        return "not_a_split", None

        # 2. Candidate discovery — confirm `joined` (or an inline-formula sub/superscript form)
        # genuinely occurs inside THIS paragraph's matched translated unit(s).
        joined_re = re.compile(rf"(?<![A-Za-z0-9_/-]){re.escape(joined)}(?![A-Za-z0-9_/-])")
        has_joined = any(joined_re.search(unit) for unit in para_units)
        left_min_sz = min(g.font_size for g in left_glyphs)
        right_max_sz = max(g.font_size for g in right_glyphs)
        right_min_sz = min(g.font_size for g in right_glyphs)
        left_max_sz = max(g.font_size for g in left_glyphs)
        sub_base_re = re.compile(rf"(?<![A-Za-z0-9_/-]){re.escape(left)}\{{v\d+\}}")
        sup_base_re = re.compile(rf"\{{v\d+\}}{re.escape(right)}(?![A-Za-z0-9_/-])")
        has_sub = right_max_sz <= 0.85 * left_min_sz and any(sub_base_re.search(unit) for unit in para_units)
        has_sup = left_max_sz <= 0.85 * right_min_sz and any(sup_base_re.search(unit) for unit in para_units)
        if not (has_joined or has_sub or has_sup):
            return "not_a_split", None

        # 3. Strict reflow permission — require intact local anchors on every non-empty side
        # (never relax permission when adjacent formula/non-text glyphs hide local context).
        if (before_text.strip() and not pre_cands) or (after_text.strip() and not post_cands) or (not pre_cands and not post_cands):
            return "skip", "insufficient_local_anchor"

        # Positive proof 1: exact contiguous `joined` anchored by this paragraph's local context.
        for pre in (pre_cands or [""]):
            for post in (post_cands or [""]):
                if not pre and not post:
                    continue
                if pre_cands and post_cands and (not pre or not post):
                    continue
                exact_pat = re.compile(
                    _flex_anchor_pattern(pre)
                    + r"(?:\s|\{v\d+\})*"
                    + rf"(?<![A-Za-z0-9_/-]){re.escape(joined)}(?![A-Za-z0-9_/-])"
                    + r"(?:\s|\{v\d+\})*"
                    + _flex_anchor_pattern(post)
                )
                if any(exact_pat.search(unit) for unit in para_units):
                    return "repair", None

        # Positive proof 2: inline-formula subscript/superscript attached directly to identifier (mAP{v5}).
        if right_max_sz <= 0.85 * left_min_sz:
            for pre in (pre_cands or [""]):
                for post in (post_cands or [""]):
                    if pre_cands and post_cands and (not pre or not post):
                        continue
                    sub_pat = re.compile(
                        _flex_anchor_pattern(pre)
                        + r"(?:\s|\{v\d+\})*"
                        + rf"(?<![A-Za-z0-9_/-]){re.escape(left)}\{{v\d+\}}"
                        + r"(?:\s|\{v\d+\})*"
                        + _flex_anchor_pattern(post)
                    )
                    if any(sub_pat.search(unit) for unit in para_units):
                        return "repair", None
        if left_max_sz <= 0.85 * right_min_sz:
            for pre in (pre_cands or [""]):
                for post in (post_cands or [""]):
                    if pre_cands and post_cands and (not pre or not post):
                        continue
                    sup_pat = re.compile(
                        _flex_anchor_pattern(pre)
                        + r"(?:\s|\{v\d+\})*"
                        + rf"\{{v\d+\}}{re.escape(right)}(?![A-Za-z0-9_/-])"
                        + r"(?:\s|\{v\d+\})*"
                        + _flex_anchor_pattern(post)
                    )
                    if any(sup_pat.search(unit) for unit in para_units):
                        return "repair", None
        return "skip", "unverified_local_anchor"

    # Standalone PDF-only fallback (no translated_texts provided): stay strictly conservative
    # against merging two independent space-separated acronyms like "CAM" + "VCHM".
    if left[-1] in "-/_" or right[0] in "-/_":
        return "repair", None
    if len(left) >= 2 and left.isupper() and len(right) >= 2 and right.isupper():
        return "not_a_split", None
    return "repair", None


def _proven_contiguous(
    left: str,
    right: str,
    left_glyphs: list["AtomicGlyph"],
    right_glyphs: list["AtomicGlyph"],
    para_units: list[str] | None,
    *,
    before_text: str = "",
    after_text: str = "",
) -> bool:
    """Return True iff `left + right` is strictly proven safe to auto-reflow."""
    verdict, _ = _classify_split_candidate(
        left, right, left_glyphs, right_glyphs, para_units,
        before_text=before_text, after_text=after_text,
    )
    return verdict == "repair"


@dataclass
class AtomicGlyph:
    op_idx: int
    stream_order: int
    ch: str
    tx: float
    ty: float
    ox: float
    oy: float
    bbox: pdf.Rect
    font_size: float
    advance: float
    is_space: bool
    font: str = ""
    post_gap: float = 0.0
    dy_rel_pdf: float = 0.0
    dy_rel_fitz: float = 0.0


@dataclass
class BoundaryGap:
    """Explicit word-boundary space preserved when cascading across a non-split ASCII line break."""
    width: float


@dataclass
class VisualLine:
    glyphs: list[AtomicGlyph]
    main_size: float
    main_oy: float
    main_ty: float
    rect: pdf.Rect
    editable: bool = True

    @property
    def x0(self) -> float:
        return float(self.rect.x0)

    @property
    def x1(self) -> float:
        return float(self.rect.x1)

    @property
    def y0(self) -> float:
        return float(self.rect.y0)

    @property
    def y1(self) -> float:
        return float(self.rect.y1)

    @property
    def text(self) -> str:
        return "".join(g.ch for g in self.glyphs)


@dataclass
class Token:
    glyphs: list[AtomicGlyph] = field(default_factory=list)
    trailing_spaces: list[AtomicGlyph] = field(default_factory=list)
    boundary_gap_after: float = 0.0

    def ink_width(self) -> float:
        if not self.glyphs:
            return 0.0
        total = 0.0
        for idx, g in enumerate(self.glyphs):
            total += g.advance
            if idx + 1 < len(self.glyphs):
                total += g.post_gap
        return total

    def full_width(self) -> float:
        total = self.ink_width()
        if self.glyphs and self.trailing_spaces:
            total += self.glyphs[-1].post_gap
        for idx, g in enumerate(self.trailing_spaces):
            total += g.advance
            if idx + 1 < len(self.trailing_spaces):
                total += g.post_gap
        return total

    def trailing_post_gap(self) -> float:
        if self.trailing_spaces:
            return self.trailing_spaces[-1].post_gap
        if self.glyphs:
            return self.glyphs[-1].post_gap
        return 0.0


def _page_has_candidate_split(page: pdf.Page) -> bool:
    """Fast PyMuPDF pre-check to skip pages without any CJK-context split candidate."""
    if page.rotation != 0:
        return False
    lines = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            if line.get("dir") != (1.0, 0.0):
                continue
            txt = "".join(s["text"] for s in line.get("spans", ())).replace("\x03", " ")
            if txt.strip():
                lines.append((pdf.Rect(line["bbox"]), txt))
    lines.sort(key=lambda item: (round(item[0].y0, 1), round(item[0].x0, 1)))
    for i, (ra, ta) in enumerate(lines):
        ta_r = ta.rstrip("\r\n")
        if not ta_r or ta_r[-1].isspace() or not IDENT_CHAR_RE.match(ta_r[-1]):
            continue
        for rb, tb in lines[i + 1:]:
            dy = rb.y0 - ra.y0
            if dy > 28.0:
                break
            if dy < 4.0 or abs(rb.x0 - ra.x0) > 48.0:
                continue
            tb_l = tb.lstrip("\r\n")
            if not tb_l or tb_l[0].isspace() or not IDENT_CHAR_RE.match(tb_l[0]):
                continue
            if CJK_RE.search(ta_r) or CJK_RE.search(tb_l):
                return True
    return False


def _is_identity_cm(operands) -> bool:
    if len(operands) != 6:
        return False
    vals = [float(v) for v in operands]
    return (
        abs(vals[0] - 1.0) <= 1e-4
        and abs(vals[1]) <= 1e-4
        and abs(vals[2]) <= 1e-4
        and abs(vals[3] - 1.0) <= 1e-4
        and abs(vals[4]) <= 1e-4
        and abs(vals[5]) <= 1e-4
    )


def _extract_atomic_tm_ops(cs: ContentStream, crop: pdf.Rect):
    """Extract editable axis-aligned atomic `BT ... Tf Tm Tj ... ET` entries."""
    ops = cs.operations
    ctm_identity_stack = [True]
    records = []
    idx = 0
    order = 0
    while idx < len(ops):
        operands, op = ops[idx]
        if op == b"q":
            ctm_identity_stack.append(ctm_identity_stack[-1])
            idx += 1
            continue
        if op == b"Q":
            if len(ctm_identity_stack) > 1:
                ctm_identity_stack.pop()
            idx += 1
            continue
        if op == b"cm":
            if not _is_identity_cm(operands):
                ctm_identity_stack[-1] = False
            idx += 1
            continue
        if op == b"BT":
            end = idx + 1
            while end < len(ops) and ops[end][1] != b"ET":
                end += 1
            if end < len(ops) and ctm_identity_stack[-1]:
                tf_list = []
                tm_list = []
                tj_list = []
                clean = True
                for k in range(idx + 1, end):
                    k_ops, k_name = ops[k]
                    if k_name == b"Tf":
                        tf_list.append((k, k_ops))
                    elif k_name == b"Tm":
                        tm_list.append((k, k_ops))
                    elif k_name == b"Tj":
                        tj_list.append((k, k_ops))
                    elif k_name not in SAFE_BT_STATE_OPS:
                        clean = False
                        break
                if clean and len(tf_list) == 1 and len(tm_list) == 1 and len(tj_list) == 1:
                    tm_idx, tm_ops = tm_list[0]
                    tf_ops = tf_list[0][1]
                    if len(tm_ops) == 6 and len(tf_ops) >= 2:
                        a, b, c, d, tx, ty = [float(v) for v in tm_ops]
                        fsize = float(tf_ops[1])
                        if (
                            fsize > 0
                            and abs(a - 1.0) <= 1e-3
                            and abs(b) <= 1e-3
                            and abs(c) <= 1e-3
                            and abs(d - 1.0) <= 1e-3
                        ):
                            ox = tx - float(crop.x0)
                            oy = float(crop.y1) - ty
                            records.append((tm_idx, order, tx, ty, ox, oy, fsize))
                            order += 1
            idx = end + 1
            continue
        idx += 1
    return records


def _pair_glyphs(page: pdf.Page, tm_records, exclusion_boxes: list[pdf.Rect]):
    """Pair atomic Tm ops 1-to-1 with PyMuPDF rawdict characters."""
    flags = pdf.TEXTFLAGS_SEARCH & ~pdf.TEXT_DEHYPHENATE
    raw = page.get_text("rawdict", flags=flags)
    raw_chars = []
    for block in raw.get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            for span in line.get("spans", ()):
                ssize = float(span.get("size", 0.0))
                sfont = str(span.get("font", ""))
                for ch_item in span.get("chars", ()):
                    ox, oy = ch_item["origin"]
                    bbox = pdf.Rect(ch_item["bbox"])
                    ch = " " if ch_item["c"] == "\x03" else ch_item["c"]
                    raw_chars.append((ch, float(ox), float(oy), bbox, ssize, sfont))

    buckets: dict[tuple[int, int], list[int]] = {}
    for ridx, (_, ox, oy, _, _, _) in enumerate(raw_chars):
        key = (round(oy), round(ox))
        buckets.setdefault(key, []).append(ridx)

    used_raw: set[int] = set()
    glyphs: list[AtomicGlyph] = []
    for tm_idx, order, tx, ty, ox, oy, fsize in tm_records:
        ry, rx = round(oy), round(ox)
        best = None
        best_dist = 1e9
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for ridx in buckets.get((ry + dy, rx + dx), ()):
                    if ridx in used_raw:
                        continue
                    ch, rox, roy, bbox, ssize, _ = raw_chars[ridx]
                    if abs(ssize - fsize) > 0.35:
                        continue
                    dist = abs(rox - ox) + abs(roy - oy)
                    if dist <= 0.35 and dist < best_dist:
                        best_dist = dist
                        best = ridx
        if best is None:
            continue
        used_raw.add(best)
        ch, rox, roy, bbox, _, sfont = raw_chars[best]
        if any(bbox.intersects(ex) for ex in exclusion_boxes):
            continue
        advance = max(0.0, float(bbox.x1) - rox)
        glyphs.append(
            AtomicGlyph(
                op_idx=tm_idx,
                stream_order=order,
                ch=ch,
                tx=tx,
                ty=ty,
                ox=rox,
                oy=roy,
                bbox=bbox,
                font_size=fsize,
                advance=advance,
                is_space=(ch == " "),
                font=sfont,
            )
        )

    unmatched_boxes = [
        bbox for ridx, (ch, _, _, bbox, _, _) in enumerate(raw_chars)
        if ridx not in used_raw and not ch.isspace() and bbox.width > 0 and bbox.height > 0
    ]
    return glyphs, unmatched_boxes


def _build_visual_lines(glyphs: list[AtomicGlyph], unmatched_boxes: list[pdf.Rect]) -> list[VisualLine]:
    """Cluster atomic glyphs into column-separated visual lines preserving subscripts."""
    if not glyphs:
        return []
    bands: list[dict] = []
    for g in sorted(glyphs, key=lambda item: (-round(item.font_size, 2), item.oy, item.ox)):
        best_band = None
        best_dy = 1e9
        for band in bands:
            tol = min(3.8, 0.42 * band["max_size"])
            dy = abs(g.oy - band["oy"])
            if dy <= tol and dy < best_dy:
                best_dy = dy
                best_band = band
        if best_band is None:
            bands.append({"oy": g.oy, "max_size": g.font_size, "glyphs": [g]})
        else:
            best_band["glyphs"].append(g)

    lines: list[VisualLine] = []
    for band in bands:
        row_glyphs = sorted(band["glyphs"], key=lambda item: (item.ox, item.stream_order))
        max_sz = max(g.font_size for g in row_glyphs)
        gutter_thresh = max(12.0, 1.5 * max_sz)
        segments: list[list[AtomicGlyph]] = [[row_glyphs[0]]]
        cur_right = row_glyphs[0].bbox.x1
        for g in row_glyphs[1:]:
            if g.ox - cur_right >= gutter_thresh:
                segments.append([g])
                cur_right = g.bbox.x1
            else:
                segments[-1].append(g)
                cur_right = max(cur_right, g.bbox.x1)
        for seg in segments:
            seg_max_sz = max(g.font_size for g in seg)
            prim = [g for g in seg if g.font_size >= 0.85 * seg_max_sz] or seg
            main_size = float(median(g.font_size for g in prim))
            main_oy = float(median(g.oy for g in prim))
            main_ty = float(median(g.ty for g in prim))
            rect = pdf.Rect(seg[0].bbox)
            for g in seg[1:]:
                rect |= g.bbox
            for idx, g in enumerate(seg):
                g.dy_rel_pdf = g.ty - main_ty
                g.dy_rel_fitz = g.oy - main_oy
                if idx + 1 < len(seg):
                    raw_gap = seg[idx + 1].ox - (g.ox + g.advance)
                    g.post_gap = raw_gap if 0.05 < raw_gap <= 1.2 * main_size else 0.0
                else:
                    g.post_gap = 0.0
            editable = not any(rect.intersects(ub) for ub in unmatched_boxes)
            lines.append(
                VisualLine(
                    glyphs=seg,
                    main_size=main_size,
                    main_oy=main_oy,
                    main_ty=main_ty,
                    rect=rect,
                    editable=editable,
                )
            )

    lines.sort(key=lambda ln: (ln.main_oy, ln.x0))
    return lines


def _group_paragraphs(
    lines: list[VisualLine],
    protected_boxes: list[pdf.Rect],
    nontext_boxes: list[pdf.Rect],
    *,
    include_non_editable: bool = False,
) -> list[list[VisualLine]]:
    """Chain vertically consecutive same-column lines into paragraphs."""
    used: set[int] = set()
    paragraphs: list[list[VisualLine]] = []
    for i, first in enumerate(lines):
        if i in used or (not include_non_editable and not first.editable):
            continue
        para = [first]
        used.add(i)
        step = None
        while True:
            prev = para[-1]
            col_left = min(ln.x0 for ln in para)
            col_right = max(ln.x1 for ln in para)
            best_idx = None
            best_dy = 1e9
            for j in range(i + 1, len(lines)):
                if j in used:
                    continue
                cand = lines[j]
                if not include_non_editable and not cand.editable:
                    continue
                dy = cand.main_oy - prev.main_oy
                if dy > 2.25 * prev.main_size:
                    break
                if dy < 0.82 * prev.main_size:
                    continue
                if abs(cand.main_size - prev.main_size) > 0.65:
                    continue
                if step is not None and abs(dy - step) > 2.6:
                    continue
                if len(para) == 1:
                    dx0 = prev.x0 - cand.x0
                    if not (-max(6.0, 0.8 * prev.main_size) <= dx0 <= 2.5 * prev.main_size):
                        continue
                else:
                    if abs(cand.x0 - col_left) > max(6.0, 0.8 * prev.main_size):
                        continue
                if cand.x0 > col_right - 4.0 or cand.x1 < col_left + 4.0:
                    continue
                between = pdf.Rect(min(col_left, cand.x0), prev.y1, max(col_right, cand.x1), cand.y0)
                if between.height > 0.5:
                    if any(between.intersects(pb) for pb in protected_boxes):
                        continue
                    if any(
                        between.intersects(nb) and nb.height <= 3.0 and nb.width >= 0.35 * max(1.0, between.width)
                        for nb in nontext_boxes
                    ):
                        continue
                if dy < best_dy:
                    best_dy = dy
                    best_idx = j
            if best_idx is None:
                break
            if step is None:
                step = best_dy
            para.append(lines[best_idx])
            used.add(best_idx)
        paragraphs.append(para)
    return paragraphs


def _split_tail_head(line_a: VisualLine, line_b: VisualLine):
    """Extract trailing identifier glyphs of `line_a` and leading identifier glyphs of `line_b`."""
    ga = line_a.glyphs
    gb = line_b.glyphs
    if not ga or not gb:
        return None
    if ga[-1].is_space or gb[0].is_space:
        return None
    if not IDENT_CHAR_RE.match(ga[-1].ch) or not IDENT_CHAR_RE.match(gb[0].ch):
        return None

    ia = len(ga)
    while ia > 0 and IDENT_CHAR_RE.match(ga[ia - 1].ch):
        ia -= 1
    while ia < len(ga) and ga[ia].ch == ".":
        ia += 1
    left_glyphs = ga[ia:]

    ib = 0
    while ib < len(gb) and IDENT_CHAR_RE.match(gb[ib].ch):
        ib += 1
    while ib > 0 and gb[ib - 1].ch == ".":
        ib -= 1
    right_glyphs = gb[:ib]

    if not left_glyphs or not right_glyphs:
        return None
    return left_glyphs, right_glyphs


def _tokenize_stream(items: list[AtomicGlyph | BoundaryGap | None]) -> list[Token]:
    """Group flattened glyph sequence into indivisible tokens, preserving explicit word gaps."""
    raw_tokens: list[Token] = []
    idx = 0
    n = len(items)
    while idx < n:
        item = items[idx]
        if item is None:
            idx += 1
            continue
        if isinstance(item, BoundaryGap):
            if raw_tokens:
                raw_tokens[-1].boundary_gap_after = max(raw_tokens[-1].boundary_gap_after, item.width)
            idx += 1
            continue
        g = item
        if g.is_space:
            if raw_tokens:
                raw_tokens[-1].trailing_spaces.append(g)
            else:
                raw_tokens.append(Token(glyphs=[], trailing_spaces=[g]))
            idx += 1
            continue
        if IDENT_CHAR_RE.match(g.ch):
            run = [g]
            idx += 1
            while (
                idx < n
                and isinstance(items[idx], AtomicGlyph)
                and not items[idx].is_space
                and IDENT_CHAR_RE.match(items[idx].ch)
            ):
                run.append(items[idx])
                idx += 1
            raw_tokens.append(Token(glyphs=run))
            continue
        raw_tokens.append(Token(glyphs=[g]))
        idx += 1

    # Apply Chinese kinsoku punctuation grouping (closing attaches left; opening attaches right).
    merged: list[Token] = []
    for tok in raw_tokens:
        if (
            merged
            and len(tok.glyphs) == 1
            and tok.glyphs[0].ch in CLOSING_PUNCT
            and merged[-1].boundary_gap_after == 0.0
        ):
            if merged[-1].trailing_spaces:
                merged[-1].glyphs.extend(merged[-1].trailing_spaces)
                merged[-1].trailing_spaces.clear()
            merged[-1].glyphs.extend(tok.glyphs)
            merged[-1].trailing_spaces.extend(tok.trailing_spaces)
            merged[-1].boundary_gap_after = max(merged[-1].boundary_gap_after, tok.boundary_gap_after)
        else:
            merged.append(tok)

    final_tokens: list[Token] = []
    idx = 0
    while idx < len(merged):
        tok = merged[idx]
        if (
            len(tok.glyphs) == 1
            and tok.glyphs[0].ch in OPENING_PUNCT
            and not tok.trailing_spaces
            and tok.boundary_gap_after == 0.0
            and idx + 1 < len(merged)
        ):
            nxt = merged[idx + 1]
            combined = Token(
                glyphs=tok.glyphs + nxt.glyphs,
                trailing_spaces=list(nxt.trailing_spaces),
                boundary_gap_after=nxt.boundary_gap_after,
            )
            final_tokens.append(combined)
            idx += 2
        else:
            final_tokens.append(tok)
            idx += 1
    return final_tokens


def _pack_tokens(tokens: list[Token], col_x0: float, col_x1: float) -> list[list[Token]]:
    """Greedily pack atomic tokens into lines within `[col_x0, col_x1]`."""
    max_width = max(1.0, col_x1 - col_x0)
    lines: list[list[Token]] = []
    current: list[Token] = []
    cur_w = 0.0
    for tok in tokens:
        ink_w = tok.ink_width()
        full_w = tok.full_width()
        step_w = full_w + tok.trailing_post_gap() + tok.boundary_gap_after
        if not current:
            current.append(tok)
            cur_w = step_w
            continue
        # Only ink width must fit inside col_x1; trailing blank spaces/boundary gaps draw zero ink.
        if cur_w + ink_w <= max_width + 0.35:
            current.append(tok)
            cur_w += step_w
        else:
            lines.append(current)
            current = [tok]
            cur_w = step_w
    if current:
        lines.append(current)
    return lines


def _layout_line_glyphs(
    glyphs: list[AtomicGlyph],
    start_x: float,
    target_ty: float,
    target_oy: float,
    extra_gaps: dict[int, float] | None = None,
) -> tuple[dict[int, tuple[float, float]], list[tuple[AtomicGlyph, pdf.Rect]], pdf.Rect | None]:
    """Compute exact new `(tx, ty)` and PyMuPDF bbox for each glyph on a line."""
    updates: dict[int, tuple[float, float]] = {}
    placed: list[tuple[AtomicGlyph, pdf.Rect]] = []
    ink_rect = None
    cursor = start_x
    gaps = extra_gaps or {}
    for idx, g in enumerate(glyphs):
        dx = cursor - g.ox
        new_tx = g.tx + dx
        new_ty = target_ty + g.dy_rel_pdf
        new_oy = target_oy + g.dy_rel_fitz
        dy_fitz = new_oy - g.oy
        new_bbox = pdf.Rect(
            g.bbox.x0 + dx,
            g.bbox.y0 + dy_fitz,
            g.bbox.x1 + dx,
            g.bbox.y1 + dy_fitz,
        )
        updates[g.op_idx] = (new_tx, new_ty)
        placed.append((g, new_bbox))
        if not g.is_space:
            ink_rect = pdf.Rect(new_bbox) if ink_rect is None else (ink_rect | new_bbox)
        cursor += g.advance
        if idx + 1 < len(glyphs):
            if g.op_idx in gaps:
                cursor += gaps[g.op_idx]
            elif glyphs[idx + 1].stream_order == g.stream_order + 1:
                cursor += g.post_gap
    return updates, placed, ink_rect


def _has_new_split(line_glyph_lists: list[list[AtomicGlyph]], para_units: list[str] | None) -> bool:
    for line_idx, (ga, gb) in enumerate(zip(line_glyph_lists, line_glyph_lists[1:])):
        if not ga or not gb or ga[-1].is_space or gb[0].is_space:
            continue
        if not IDENT_CHAR_RE.match(ga[-1].ch) or not IDENT_CHAR_RE.match(gb[0].ch):
            continue
        ia = len(ga)
        while ia > 0 and IDENT_CHAR_RE.match(ga[ia - 1].ch):
            ia -= 1
        while ia < len(ga) and ga[ia].ch == ".":
            ia += 1
        ib = 0
        while ib < len(gb) and IDENT_CHAR_RE.match(gb[ib].ch):
            ib += 1
        while ib > 0 and gb[ib - 1].ch == ".":
            ib -= 1
        lg, rg = ga[ia:], gb[:ib]
        before_txt = "".join(g.ch for ln in line_glyph_lists[:line_idx] for g in ln) + "".join(g.ch for g in ga[:ia])
        after_txt = "".join(g.ch for g in gb[ib:]) + "".join(g.ch for ln in line_glyph_lists[line_idx + 2:] for g in ln)
        if lg and rg:
            verdict, _ = _classify_split_candidate(
                "".join(g.ch for g in lg), "".join(g.ch for g in rg), lg, rg, para_units,
                before_text=before_txt, after_text=after_txt,
            )
            if verdict != "not_a_split":
                return True
    return False


def _render_white_check(page: pdf.Page, rect: pdf.Rect, scale: int = 2) -> bool:
    clip = rect & page.rect
    if clip.is_empty or clip.width < 0.5 or clip.height < 0.5:
        return False
    pix = page.get_pixmap(matrix=pdf.Matrix(scale, scale), clip=clip, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8)
    return bool(arr.size > 0 and int(arr.min()) == 255)


def _validate_candidate_plan(
    page: pdf.Page,
    line_glyph_lists: list[list[AtomicGlyph]],
    line_specs: list[tuple[float, float, float]],
    protected_boxes: list[pdf.Rect],
    local_line_boxes: list[pdf.Rect],
    other_obstacles: list[pdf.Rect],
    extra_line_index: int | None,
    col_x0: float,
    col_x1: float,
    para_units: list[str] | None,
    extra_gaps: dict[int, float] | None = None,
) -> tuple[dict[int, tuple[float, float]], list[pdf.Rect]] | None:
    """Validate zero overflow, zero collision, zero protected intrusion, and zero new splits."""
    if _has_new_split(line_glyph_lists, para_units):
        return None
    updates: dict[int, tuple[float, float]] = {}
    placed_rects: list[pdf.Rect] = []
    safe_page = pdf.Rect(6.0, 6.0, page.rect.width - 6.0, page.rect.height - 6.0)
    safe_extra = (
        pdf.Rect(6.0, 6.0, page.rect.width - 6.0, page.rect.height - 24.0)
        if extra_line_index is not None else safe_page
    )

    for idx, (glyphs, (start_x, target_ty, target_oy)) in enumerate(
        zip(line_glyph_lists, line_specs, strict=True)
    ):
        line_upd, placed, ink_rect = _layout_line_glyphs(glyphs, start_x, target_ty, target_oy, extra_gaps)
        if ink_rect is None:
            updates.update(line_upd)
            continue
        prev_x0 = -1e9
        for g, box in placed:
            if not g.is_space:
                if box.x0 < prev_x0 - 0.15:
                    return None
                prev_x0 = box.x0
        if ink_rect.x0 < col_x0 - 0.5 or ink_rect.x1 > col_x1 + 0.5:
            return None
        bounds = safe_extra if idx == extra_line_index else safe_page
        if not bounds.contains(ink_rect):
            return None
        prot_probe = pdf.Rect(ink_rect.x0 - 2.0, ink_rect.y0 - 2.0, ink_rect.x1 + 2.0, ink_rect.y1 + 2.0)
        if any(prot_probe.intersects(pb) for pb in protected_boxes):
            return None
        if any(prot_probe.intersects(lb) for lb in local_line_boxes):
            return None
        obs_probe = pdf.Rect(ink_rect.x0 - 1.5, ink_rect.y0 - 1.5, ink_rect.x1 + 1.5, ink_rect.y1 + 1.5)
        if any(obs_probe.intersects(ob) for ob in other_obstacles):
            return None
        if idx == extra_line_index:
            white_probe = pdf.Rect(ink_rect.x0 - 2.0, ink_rect.y0 - 2.0, ink_rect.x1 + 2.0, ink_rect.y1 + 2.0)
            if not _render_white_check(page, white_probe, scale=2):
                return None
        updates.update(line_upd)
        placed_rects.append(ink_rect)
    return updates, placed_rects


def _word_space_width(para: list[VisualLine]) -> float:
    space_advs = [g.advance for ln in para for g in ln.glyphs if g.is_space and g.advance > 0.5]
    main_sz = float(median(ln.main_size for ln in para))
    base = float(median(space_advs)) if space_advs else 0.0
    return max(base, 0.30 * main_sz)


def _needs_word_boundary_gap(prev_glyph: AtomicGlyph, next_glyph: AtomicGlyph) -> bool:
    """Return True if a non-split line break separated two ASCII glyphs without a space glyph."""
    if prev_glyph.is_space or next_glyph.is_space:
        return False
    return ord(prev_glyph.ch) < 128 and ord(next_glyph.ch) < 128


def _plan_paragraph_repair(
    page: pdf.Page,
    para: list[VisualLine],
    splits: list[tuple[int, list[AtomicGlyph], list[AtomicGlyph]]],
    protected_boxes: list[pdf.Rect],
    local_line_boxes: list[pdf.Rect],
    other_obstacles: list[pdf.Rect],
    para_units: list[str] | None,
):
    """Try push-down cascade, gated 1-extra-line cascade, then pull-up fallback."""
    first_i, first_left, first_right = splits[0]
    split_indices = {idx for idx, _, _ in splits}
    para_col_x0 = min(ln.x0 for ln in para)
    col_x1 = max(ln.x1 for ln in para)
    para_y0 = min(ln.y0 for ln in para)
    para_y1 = max(ln.y1 for ln in para)
    for ob in other_obstacles + protected_boxes + local_line_boxes:
        if ob.y1 > para_y0 + 1.0 and ob.y0 < para_y1 - 1.0 and ob.x0 > para_col_x0 + 20.0:
            if ob.x0 >= col_x1 - 2.0:
                col_x1 = min(col_x1, ob.x0 - 4.0)
    if col_x1 <= para_col_x0 + 20.0:
        return None, None, "column_too_narrow"

    if len(para) >= 2:
        steps = [b.main_oy - a.main_oy for a, b in zip(para, para[1:])]
        line_step_oy = float(median(steps))
        ty_steps = [a.main_ty - b.main_ty for a, b in zip(para, para[1:])]
        line_step_ty = float(median(ty_steps))
    else:
        line_step_oy = line_step_ty = 1.4 * para[0].main_size

    word_gap = _word_space_width(para)

    # --- Strategy 1 & 2: Push `first_left` down onto line `first_i + 1` and cascade ---
    kept_first = list(para[first_i].glyphs[:-len(first_left)])
    pushed = list(first_left)
    if kept_first and not kept_first[-1].is_space and kept_first[-1].ch in OPENING_PUNCT:
        pushed.insert(0, kept_first.pop())

    if kept_first:
        stream: list[AtomicGlyph | BoundaryGap | None] = list(pushed)
        for ln_idx in range(first_i + 1, len(para)):
            if ln_idx > first_i + 1 and (ln_idx - 1) not in split_indices:
                prev_ln = para[ln_idx - 1].glyphs
                curr_ln = para[ln_idx].glyphs
                if prev_ln and curr_ln and _needs_word_boundary_gap(prev_ln[-1], curr_ln[0]):
                    stream.append(BoundaryGap(word_gap))
                else:
                    stream.append(None)
            stream.extend(para[ln_idx].glyphs)
        tokens = _tokenize_stream(stream)
        packed = _pack_tokens(tokens, para_col_x0, col_x1)

        def flatten_packed(packed_lines: list[list[Token]]):
            glyph_lines = []
            extra_gaps: dict[int, float] = {}
            for line_toks in packed_lines:
                glist: list[AtomicGlyph] = []
                for t_idx, tok in enumerate(line_toks):
                    t_glyphs = tok.glyphs + tok.trailing_spaces
                    glist.extend(t_glyphs)
                    if t_idx + 1 < len(line_toks) and tok.boundary_gap_after > 0.0 and t_glyphs:
                        extra_gaps[t_glyphs[-1].op_idx] = tok.boundary_gap_after
                glyph_lines.append(glist)
            return glyph_lines, extra_gaps

        avail = len(para) - 1 - first_i
        if len(packed) <= avail:
            packed_glyphs, extra_gaps = flatten_packed(packed)
            line_lists = [kept_first] + packed_glyphs
            specs = [(para[first_i].x0, para[first_i].main_ty, para[first_i].main_oy)] + [
                (para_col_x0, para[first_i + 1 + k].main_ty, para[first_i + 1 + k].main_oy)
                for k in range(len(packed))
            ]
            validated = _validate_candidate_plan(
                page, line_lists, specs, protected_boxes, local_line_boxes,
                other_obstacles, None, para_col_x0, col_x1, para_units, extra_gaps,
            )
            if validated is not None:
                return validated[0], validated[1], "push_down_cascade"
        elif len(packed) == avail + 1:
            packed_glyphs, extra_gaps = flatten_packed(packed)
            line_lists = [kept_first] + packed_glyphs
            last_ln = para[-1]
            specs = (
                [(para[first_i].x0, para[first_i].main_ty, para[first_i].main_oy)]
                + [(para_col_x0, para[first_i + 1 + k].main_ty, para[first_i + 1 + k].main_oy) for k in range(avail)]
                + [(para_col_x0, last_ln.main_ty - line_step_ty, last_ln.main_oy + line_step_oy)]
            )
            validated = _validate_candidate_plan(
                page, line_lists, specs, protected_boxes, local_line_boxes,
                other_obstacles, len(line_lists) - 1, para_col_x0, col_x1, para_units, extra_gaps,
            )
            if validated is not None:
                return validated[0], validated[1], "push_down_extra_line"

    # --- Strategy 3: Fallback — pull `first_right` up onto `first_i` if it fits inside `col_x1` ---
    if len(splits) == 1:
        pulled_first = list(para[first_i].glyphs) + list(first_right)
        rem_second = list(para[first_i + 1].glyphs[len(first_right):])
        if rem_second and not rem_second[0].is_space and rem_second[0].ch in CLOSING_PUNCT:
            pulled_first.append(rem_second.pop(0))
        while rem_second and rem_second[0].is_space:
            pulled_first.append(rem_second.pop(0))
        line_lists = [pulled_first]
        specs = [(para[first_i].x0, para[first_i].main_ty, para[first_i].main_oy)]
        if rem_second:
            line_lists.append(rem_second)
            specs.append((para_col_x0, para[first_i + 1].main_ty, para[first_i + 1].main_oy))
        validated = _validate_candidate_plan(
            page, line_lists, specs, protected_boxes, local_line_boxes,
            other_obstacles, None, para_col_x0, col_x1, para_units,
        )
        if validated is not None:
            return validated[0], validated[1], "pull_up_within_margin"

    return None, None, "no_safe_reflow_space"


def _page_nonspace_multiset(page: pdf.Page) -> Counter:
    counts: Counter = Counter()
    for block in page.get_text("rawdict")["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            for span in line.get("spans", ()):
                fsize = round(float(span.get("size", 0.0)), 2)
                font = span.get("font", "")
                for ch in span.get("chars", ()):
                    c = ch["c"]
                    if c != "\x03" and not c.isspace():
                        counts[(font, fsize, c)] += 1
    return counts


def _expected_paragraph_signature(
    para: list[VisualLine],
    splits: list[tuple[int, list[AtomicGlyph], list[AtomicGlyph]]],
) -> tuple[list[tuple[str, float, str]], list[str], list[tuple[str, str]]]:
    """Compute exact expected reading-order glyph sequence, ASCII word sequence, and non-split pairs."""
    split_indices = {idx for idx, _, _ in splits}
    glyph_seq = [
        (g.font, round(g.font_size, 2), g.ch)
        for ln in para
        for g in ln.glyphs
        if not g.is_space
    ]
    # Build expected ASCII identifier runs line by line, joining ONLY confirmed split seams.
    line_runs: list[list[str]] = []
    for ln in para:
        text = "".join(g.ch for g in ln.glyphs)
        line_runs.append(IDENT_RUN_RE.findall(text))
    merged_runs: list[str] = []
    non_split_pairs: list[tuple[str, str]] = []
    for idx, runs in enumerate(line_runs):
        if idx > 0 and (idx - 1) in split_indices and merged_runs and runs:
            merged_runs[-1] = merged_runs[-1] + runs[0]
            merged_runs.extend(runs[1:])
        else:
            if (
                idx > 0
                and (idx - 1) not in split_indices
                and para[idx - 1].glyphs
                and para[idx].glyphs
                and _needs_word_boundary_gap(para[idx - 1].glyphs[-1], para[idx].glyphs[0])
                and merged_runs
                and runs
            ):
                non_split_pairs.append((merged_runs[-1], runs[0]))
            merged_runs.extend(runs)
    return glyph_seq, merged_runs, non_split_pairs


def _extract_region_reading_and_tokens(
    page: pdf.Page,
    region: pdf.Rect,
    other_obstacles: list[pdf.Rect],
) -> tuple[list[tuple[str, float, str]], list[str]]:
    """Extract ordered non-space glyph sequence and ASCII runs in `region` after patching."""
    flags = pdf.TEXTFLAGS_SEARCH & ~pdf.TEXT_DEHYPHENATE
    raw = page.get_text("rawdict", flags=flags)
    chars = []
    for block in raw.get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            for span in line.get("spans", ()):
                fsize = float(span.get("size", 0.0))
                font = str(span.get("font", ""))
                for ch_item in span.get("chars", ()):
                    bbox = pdf.Rect(ch_item["bbox"])
                    ox, oy = ch_item["origin"]
                    if not region.contains(pdf.Point((bbox.x0 + bbox.x1) / 2, (bbox.y0 + bbox.y1) / 2)):
                        continue
                    if any(ob.contains(pdf.Point((bbox.x0 + bbox.x1) / 2, (bbox.y0 + bbox.y1) / 2)) for ob in other_obstacles):
                        continue
                    c = " " if ch_item["c"] == "\x03" else ch_item["c"]
                    chars.append((c, float(ox), float(oy), bbox, fsize, font))

    # Cluster into visual lines using the exact same top-down band logic.
    bands: list[dict] = []
    for item in sorted(chars, key=lambda x: (-round(x[4], 2), x[2], x[1])):
        best = None
        best_dy = 1e9
        for band in bands:
            tol = min(3.8, 0.42 * band["max_size"])
            dy = abs(item[2] - band["oy"])
            if dy <= tol and dy < best_dy:
                best_dy = dy
                best = band
        if best is None:
            bands.append({"oy": item[2], "max_size": item[4], "chars": [item]})
        else:
            best["chars"].append(item)
    bands.sort(key=lambda b: b["oy"])

    glyph_seq: list[tuple[str, float, str]] = []
    ascii_tokens: list[str] = []
    for band in bands:
        row = sorted(band["chars"], key=lambda x: x[1])
        # Reconstruct line text preserving explicit gaps >= 0.22 * font_size as spaces.
        parts = []
        for idx, (c, ox, oy, bbox, fsize, font) in enumerate(row):
            if not c.isspace():
                glyph_seq.append((font, round(fsize, 2), c))
            if idx > 0:
                prev = row[idx - 1]
                gap = ox - float(prev[3].x1)
                if gap >= 0.22 * min(fsize, prev[4]) and not c.isspace() and not prev[0].isspace():
                    parts.append(" ")
            parts.append(c)
        ascii_tokens.extend(IDENT_RUN_RE.findall("".join(parts)))
    return glyph_seq, ascii_tokens


def repair_page_identifier_breaks(
    page_bytes: bytes,
    page_number: int,
    *,
    protected_boxes: Iterable[pdf.Rect] = (),
    local_line_boxes: Iterable[pdf.Rect] = (),
    translated_texts: Iterable[str] | None = None,
) -> tuple[bytes | None, list[dict], list[dict]]:
    """Repair split technical identifiers on a single PDF page.

    Returns `(patched_page_bytes_or_None, repairs, skipped)`.
    """
    prot_list = [pdf.Rect(b) for b in protected_boxes]
    local_list = [pdf.Rect(b) for b in local_line_boxes]
    exclusion_boxes = [
        pdf.Rect(b.x0 - 1.0, b.y0 - 1.0, b.x1 + 1.0, b.y1 + 1.0)
        for b in (*prot_list, *local_list)
    ]
    text_pool = _normalize_pool(translated_texts)

    with pdf.open(stream=page_bytes, filetype="pdf") as doc:
        page = doc[0]
        if not _page_has_candidate_split(page):
            return None, [], []
        crop = page.cropbox
        nontext = []
        for kind, raw in page.get_bboxlog():
            if kind.endswith("-text"):
                continue
            r = pdf.Rect(raw) & page.rect
            if r.width > 0 and r.height > 0:
                if not (r.width > 0.9 * page.rect.width and r.height > 0.9 * page.rect.height):
                    nontext.append(r)

        reader = PdfReader(BytesIO(page_bytes))
        pypdf_page = reader.pages[0]
        cs = ContentStream(pypdf_page.get_contents(), reader)
        tm_records = _extract_atomic_tm_ops(cs, crop)
        if not tm_records:
            return None, [], []
        glyphs, unmatched_boxes = _pair_glyphs(page, tm_records, exclusion_boxes)
        lines = _build_visual_lines(glyphs, unmatched_boxes)
        paragraphs = _group_paragraphs(lines, prot_list, nontext)

        all_updates: dict[int, tuple[float, float]] = {}
        repairs: list[dict] = []
        skipped: list[dict] = []
        paragraph_checks = []

        for para in paragraphs:
            if len(para) < 2:
                continue
            if not any(CJK_RE.search(ln.text) for ln in para):
                continue
            para_units = _matching_units_for_paragraph(para, text_pool)
            splits = []
            para_skipped: list[tuple[str, str]] = []
            for idx in range(len(para) - 1):
                pair = _split_tail_head(para[idx], para[idx + 1])
                if pair is None:
                    continue
                left_g, right_g = pair
                left_s = "".join(g.ch for g in left_g)
                right_s = "".join(g.ch for g in right_g)
                before_txt = (
                    "".join(ln.text for ln in para[:idx])
                    + "".join(g.ch for g in para[idx].glyphs[:-len(left_g)])
                )
                after_txt = (
                    "".join(g.ch for g in para[idx + 1].glyphs[len(right_g):])
                    + "".join(ln.text for ln in para[idx + 2:])
                )
                verdict, reason = _classify_split_candidate(
                    left_s, right_s, left_g, right_g, para_units,
                    before_text=before_txt, after_text=after_txt,
                )
                if verdict == "repair":
                    splits.append((idx, left_g, right_g))
                elif verdict == "skip":
                    para_skipped.append((left_s + right_s, reason or "unverified_split_candidate"))
            if para_skipped:
                for ident, reason in para_skipped:
                    skipped.append({"page": page_number, "identifiers": [ident], "reason": reason})
                if splits:
                    blocked_ids = ["".join(g.ch for g in lg) + "".join(g.ch for g in rg) for _, lg, rg in splits]
                    skipped.append({
                        "page": page_number,
                        "identifiers": blocked_ids,
                        "reason": "paragraph_has_unverified_split",
                    })
                continue
            if not splits:
                continue
            para_line_ids = {id(ln) for ln in para}
            other_obstacles = (
                [ln.rect for ln in lines if id(ln) not in para_line_ids]
                + unmatched_boxes
                + nontext
            )
            updates, placed_rects, outcome = _plan_paragraph_repair(
                page, para, splits, prot_list, local_list, other_obstacles, para_units,
            )
            identifiers = ["".join(g.ch for g in lg) + "".join(g.ch for g in rg) for _, lg, rg in splits]
            if updates is None:
                skipped.append({
                    "page": page_number,
                    "identifiers": identifiers,
                    "reason": outcome,
                })
                continue
            all_updates.update(updates)
            union = pdf.Rect(para[0].rect)
            for ln in para[1:]:
                union |= ln.rect
            for pr in (placed_rects or ()):
                union |= pr
            union = pdf.Rect(union.x0 - 1.0, union.y0 - 1.0, union.x1 + 1.0, union.y1 + 1.0) & page.rect
            exp_seq, exp_tokens, non_split_pairs = _expected_paragraph_signature(para, splits)
            paragraph_checks.append((union, other_obstacles, exp_seq, exp_tokens, non_split_pairs, identifiers))
            for (s_idx, lg, rg), ident in zip(splits, identifiers, strict=True):
                repairs.append({
                    "page": page_number,
                    "identifier": ident,
                    "before_tail": "".join(g.ch for g in lg),
                    "before_head": "".join(g.ch for g in rg),
                    "strategy": outcome,
                    "line_index": s_idx,
                })

        if any(not ln.editable for ln in lines):
            for para in _group_paragraphs(lines, prot_list, nontext, include_non_editable=True):
                if len(para) < 2 or not any(CJK_RE.search(ln.text) for ln in para):
                    continue
                para_units = _matching_units_for_paragraph(para, text_pool)
                for idx in range(len(para) - 1):
                    if para[idx].editable and para[idx + 1].editable:
                        continue
                    pair = _split_tail_head(para[idx], para[idx + 1])
                    if pair is None:
                        continue
                    left_g, right_g = pair
                    left_s = "".join(g.ch for g in left_g)
                    right_s = "".join(g.ch for g in right_g)
                    before_txt = (
                        "".join(ln.text for ln in para[:idx])
                        + "".join(g.ch for g in para[idx].glyphs[:-len(left_g)])
                    )
                    after_txt = (
                        "".join(g.ch for g in para[idx + 1].glyphs[len(right_g):])
                        + "".join(ln.text for ln in para[idx + 2:])
                    )
                    verdict, reason = _classify_split_candidate(
                        left_s, right_s, left_g, right_g, para_units,
                        before_text=before_txt, after_text=after_txt,
                    )
                    if verdict in ("repair", "skip"):
                        skipped.append({
                            "page": page_number,
                            "identifiers": [left_s + right_s],
                            "reason": "non_editable_inline_content" if verdict == "repair" else (reason or "non_editable_inline_content"),
                        })

        if not all_updates:
            return None, [], skipped

        before_multiset = _page_nonspace_multiset(page)
        blank_prot_before = [
            pb for pb in prot_list if _render_white_check(page, pb, scale=2)
        ]
        attempted_ids = [r["identifier"] for r in repairs]
        need_pypdf_boundary = any(item[4] for item in paragraph_checks)
        before_pypdf_text = ""
        if need_pypdf_boundary:
            pypdf_logger = logging.getLogger("pypdf")
            prev_level = pypdf_logger.level
            pypdf_logger.setLevel(logging.ERROR)
            try:
                before_pypdf_text = pypdf_page.extract_text() or ""
            finally:
                pypdf_logger.setLevel(prev_level)

    # Mutate ONLY the verified Tm coordinates in the PDF content stream.
    ops = cs.operations
    for op_idx, (new_tx, new_ty) in all_updates.items():
        operands, op = ops[op_idx]
        if op != b"Tm" or len(operands) != 6:
            return None, [], [*skipped, {"page": page_number, "identifiers": attempted_ids, "reason": "unexpected_tm_op"}]
        new_ops = list(operands)
        new_ops[4] = FloatObject(round(new_tx, 4))
        new_ops[5] = FloatObject(round(new_ty, 4))
        ops[op_idx] = (new_ops, op)

    pypdf_page.replace_contents(cs)
    writer = PdfWriter()
    writer.add_page(pypdf_page)
    buf = BytesIO()
    writer.write(buf)
    patched_bytes = buf.getvalue()

    # Independent post-write verification:
    # 1. Exact non-space glyph multiset;
    # 2. Protected boxes remain completely blank;
    # 3. Exact reading order & ASCII word-boundary sequence per modified paragraph (PyMuPDF + pypdf).
    with pdf.open(stream=patched_bytes, filetype="pdf") as check_doc:
        check_page = check_doc[0]
        if _page_nonspace_multiset(check_page) != before_multiset:
            return None, [], [*skipped, {"page": page_number, "identifiers": attempted_ids, "reason": "post_write_glyph_mismatch"}]
        if any(not _render_white_check(check_page, pb, scale=2) for pb in blank_prot_before):
            return None, [], [*skipped, {"page": page_number, "identifiers": attempted_ids, "reason": "post_write_protected_intrusion"}]
        after_pypdf_text = ""
        if need_pypdf_boundary:
            pypdf_logger = logging.getLogger("pypdf")
            prev_level = pypdf_logger.level
            pypdf_logger.setLevel(logging.ERROR)
            try:
                after_pypdf_text = PdfReader(BytesIO(patched_bytes)).pages[0].extract_text() or ""
            finally:
                pypdf_logger.setLevel(prev_level)
        for union, obs, exp_seq, exp_tokens, non_split_pairs, ids in paragraph_checks:
            act_seq, act_tokens = _extract_region_reading_and_tokens(check_page, union, obs)
            if act_seq != exp_seq:
                return None, [], [*skipped, {"page": page_number, "identifiers": ids, "reason": "post_write_reading_order_mismatch"}]
            if act_tokens != exp_tokens:
                return None, [], [*skipped, {"page": page_number, "identifiers": ids, "reason": "post_write_word_boundary_mismatch"}]
            for left_tok, right_tok in non_split_pairs:
                glued = left_tok + right_tok
                if glued not in before_pypdf_text and glued in after_pypdf_text:
                    return None, [], [*skipped, {"page": page_number, "identifiers": ids, "reason": "post_write_word_boundary_glued"}]

    return patched_bytes, repairs, skipped


def repair_document_identifier_breaks(
    document: pdf.Document,
    page_index: int,
    page_number: int,
    *,
    protected_boxes: Iterable[pdf.Rect] = (),
    local_line_boxes: Iterable[pdf.Rect] = (),
    translated_texts: Iterable[str] | None = None,
    replace_page_fn=None,
) -> tuple[list[dict], list[dict]]:
    """Inspect and repair one page inside an open PyMuPDF document in place."""
    if not _page_has_candidate_split(document[page_index]):
        return [], []
    with pdf.open() as single:
        single.insert_pdf(document, from_page=page_index, to_page=page_index, links=False, annots=False)
        raw = single.tobytes()
    patched, repairs, skipped = repair_page_identifier_breaks(
        raw,
        page_number,
        protected_boxes=protected_boxes,
        local_line_boxes=local_line_boxes,
        translated_texts=translated_texts,
    )
    if patched is not None and repairs:
        if replace_page_fn is not None:
            replace_page_fn(document, page_index, patched)
        else:
            with pdf.open(stream=patched, filetype="pdf") as updated:
                document.insert_pdf(updated, start_at=page_index, links=False, annots=False)
                document.delete_page(page_index + 1)
    return repairs, skipped
