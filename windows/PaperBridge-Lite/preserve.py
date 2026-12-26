"""Preserve separable visual and bibliography regions as original vectors."""
from collections import Counter
from hashlib import sha256
from pathlib import Path
import json
import math
import re
import unicodedata

import numpy as np
import pymupdf as pdf
from io import BytesIO
from pypdf import PdfReader, PdfWriter

from native_regions import (contained_form_calls, native_form, occurrences, omit_form_calls,
                            remove_complement, replay_form_calls)
from paperbridge.link_restoration import rebuild_links, skip_counts, verify_restored

REF = re.compile(r"(?i)(?:\d+\.?\s+)?(?:References|Bibliography)")
SPLIT_SECTION_NUM = re.compile(r"(?:\d+(?:\.\d+)*|[IVX]+)\.?")
END = re.compile(r"(?i)(?:[A-Z0-9]+\.?\s+)?(?:Appendix|Appendices|Supplementary(?: Materials?)?)"
                 r"(?:\s+[A-Z0-9]|\s*[:.]\s*.+)?")
SECTION = re.compile(r"(?:[A-Z]|\d+(?:\.\d+)*)\.\s+[A-Z][^.!?]{2,80}")
ENTRY = re.compile(r"(?m)^\s*(?:\[\d+\]|\d+\.)\s+(?=[A-Za-z])")
AUTHOR = re.compile(r"(?m)^[A-Z][\w’'-]+,\s+[A-Z]\..*\b(?:19|20)\d\d\b")
CAPTION = re.compile(r"(?i)^\s*(?:Fig(?:ure)?\.?|Table)\s*\d+\s*[:.]")
CAPTION_HEAD_DELIM = re.compile(
    r"^\s*(?P<kind>(?i:Fig(?:ure)?s?\.?|Tables?))\s*"
    r"(?P<ident>\d+|[IVX]+(?=\s*(?:[-–—,&]|(?i:and)\b|\([^)]{1,24}\)\s*)?[:.])"
    r"|[A-Z](?=\s*(?:[-–—,&]|(?i:and)\b|\([^)]{1,24}\)\s*)?[:.]))"
    r"(?P<extra>(?:\s*(?:[-–—,&]|(?i:and))\s*(?:\d+|[IVX]+|[A-Z]))*)"
    r"(?P<note>(?:\s*\([^)]{1,24}\))?)\s*(?::\s*|\.(?:\s+|$))(?P<tail>.*)$"
)
CAPTION_HEAD_STANDALONE = re.compile(
    r"^\s*(?P<kind>(?i:Fig(?:ure)?s?\.?|Tables?))\s*"
    r"(?P<ident>\d+|[IVX]+|[A-Z])"
    r"(?P<extra>(?:\s*(?:[-–—,&]|(?i:and))\s*(?:\d+|[IVX]+|[A-Z]))*)"
    r"(?P<note>(?:\s*\((?i:cont(?:inued)?\.?)\))?)\s*$"
)
SUBFIGURE_LABEL = re.compile(r"^\([a-z]\)(?:\s|$)")
LISTING = re.compile(r"(?i)^\s*(?:Code\s+)?Listing\s*(?:\d+|[A-Z])\s*[:.]")
PAGE_COUNT = re.compile(r"(?i)Page\s+(\d+)\s+of\s+(\d+)")
HIGH_CONFIDENCE = 0.85
SUBTHRESHOLD_MIN_CONFIDENCE = 0.25
STRUCTURAL_WITNESSES = frozenset({"embedded_images", "vector_graphics", "table_rules", "tabular_rows"})


def pagination_footer(block_lines, page, total):
    """Recognize a bottom-margin text block with its own matching page counter."""
    lines = [(pdf.Rect(line["bbox"]), " ".join("".join(s["text"] for s in line["spans"]).split()))
             for line in block_lines]
    counters = [(box, match) for box, text in lines if (match := PAGE_COUNT.fullmatch(text))]
    if len(counters) != 1:
        return False
    box, match = counters[0]
    return (
        tuple(map(int, match.groups())) == (page.number + 1, total)
        and box.y0 >= .94 * page.rect.height and box.x0 > .65 * page.rect.width
        and all(abs(r.y0 - box.y0) <= 2 and abs(r.y1 - box.y1) <= 2
                and r.width < .23 * page.rect.width for r, _ in lines)
    )


def _page_horizontal_rules(page):
    """Extract horizontal rule rectangles from page vector drawings (individual or multi-segment)."""
    width = page.rect.width
    height = page.rect.height
    min_w = 0.22 * width
    y_lo, y_hi = 0.04 * height, 0.96 * height
    rules = []

    def add(rect):
        if rect.height <= 3.5 and rect.width >= min_w and y_lo <= rect.y0 and rect.y1 <= y_hi:
            rules.append(rect)

    for drawing in page.get_drawings():
        rect = pdf.Rect(drawing["rect"])
        if rect.height <= 3.5 and rect.width >= min_w:
            add(rect)
            continue
        for item in drawing.get("items", ()):
            op = item[0]
            if op == "l":
                p1, p2 = item[1], item[2]
                if abs(p1.y - p2.y) <= 2.0 and abs(p2.x - p1.x) >= min_w:
                    add(pdf.Rect(min(p1.x, p2.x), min(p1.y, p2.y), max(p1.x, p2.x), max(p1.y, p2.y)))
            elif op == "re":
                add(pdf.Rect(item[1]))
    return rules


def _page_column_split(rows, width, gutter):
    if gutter is not None:
        return gutter
    mid_lo, mid_hi = 0.42 * width, 0.58 * width
    left_x1 = [r.x1 for r, _, _ in rows if r.x1 <= mid_hi]
    right_x0 = [r.x0 for r, _, _ in rows if r.x0 >= mid_lo]
    crossing = [r for r, _, _ in rows if r.x0 < mid_lo and r.x1 > mid_hi]
    if left_x1 and right_x0 and not crossing:
        split = (max(left_x1) + min(right_x0)) / 2
        if max(left_x1) + 8.0 <= min(right_x0) and mid_lo <= split <= mid_hi:
            return split
    return None


def _same_visual_line(a, b):
    overlap = min(a.y1, b.y1) - max(a.y0, b.y0)
    min_h = min(max(a.height, 1.0), max(b.height, 1.0))
    if overlap > 0.25 * min_h:
        return True
    return abs((a.y0 + a.y1) / 2 - (b.y0 + b.y1) / 2) <= 0.45 * max(a.height, b.height, 1.0)


def _is_split_section_number(candidate_rect, peer_rect, peer_text):
    return 0.0 <= candidate_rect.x0 - peer_rect.x1 <= 28.0 and bool(SPLIT_SECTION_NUM.fullmatch(peer_text))


def _is_bibliography_section_heading(page, rect, rows, gutter, hrules):
    """Return True when a REF-matching row behaves like a standalone section heading.

    Rejects table cells and multi-cell horizontal rows using pure layout geometry:
    1) Same-column horizontal sibling text on the same visual line (except a split
       section number immediately to the left, e.g. '7.' + 'References').
    2) Enclosure between aligned horizontal table rules (header band or 3-rule
       table body band) with either same-line sibling text across the rule span
       or a ruled tabular body beneath.
    """
    width = page.rect.width
    split = _page_column_split(rows, width, gutter)
    if split is not None and rect.x1 <= split:
        col_lo, col_hi = 0.0, split
    elif split is not None and rect.x0 >= split:
        col_lo, col_hi = split, width
    else:
        col_lo, col_hi = 0.0, width

    for sr, st, _ in rows:
        if sr == rect or not _same_visual_line(rect, sr):
            continue
        scx = (sr.x0 + sr.x1) / 2
        if col_lo <= scx <= col_hi and not _is_split_section_number(rect, sr, st):
            return False

    covering_above = [hr for hr in hrules
                      if hr.x0 <= rect.x0 + 4.0 and hr.x1 >= rect.x1 - 4.0
                      and hr.y0 <= rect.y0 + 1.5 and 0.0 <= rect.y0 - hr.y1 <= 200.0]
    covering_below = [hr for hr in hrules
                      if hr.x0 <= rect.x0 + 4.0 and hr.x1 >= rect.x1 - 4.0
                      and hr.y1 >= rect.y1 - 1.5 and 0.0 <= hr.y0 - rect.y1 <= 200.0]
    if covering_above and covering_below:
        top_rule = max(covering_above, key=lambda hr: hr.y1)
        bot_rule = min(covering_below, key=lambda hr: hr.y0)
        aligned = _overlap_ratio_1d(top_rule.x0, top_rule.x1, bot_rule.x0, bot_rule.x1) >= 0.85
        span_x0 = min(top_rule.x0, bot_rule.x0)
        span_x1 = max(top_rule.x1, bot_rule.x1)
        wide_enough = (span_x1 - span_x0) >= max(1.8 * rect.width, 0.22 * width)
        if aligned and wide_enough:
            tight_band = (rect.y0 - top_rule.y1 <= 28.0) and (bot_rule.y0 - rect.y1 <= 28.0)
            has_header_above = any(
                0.0 < top_rule.y0 - hr.y1 <= 32.0
                and _overlap_ratio_1d(hr.x0, hr.x1, span_x0, span_x1) >= 0.85
                for hr in hrules
            )
            has_closing_below = any(
                hr.y0 >= bot_rule.y1 + 8.0
                and _overlap_ratio_1d(hr.x0, hr.x1, span_x0, span_x1) >= 0.85
                for hr in hrules
            )
            band_has_citations = any(
                (ENTRY.match(st) or AUTHOR.match(st))
                for sr, st, _ in rows
                if top_rule.y1 - 1.0 <= sr.y0 and sr.y1 <= bot_rule.y0 + 1.0
                and sr.x0 >= span_x0 - 4.0 and sr.x1 <= span_x1 + 4.0
            )
            if tight_band or (has_header_above and not band_has_citations):
                for sr, st, _ in rows:
                    if sr == rect or not _same_visual_line(rect, sr):
                        continue
                    if sr.x0 >= span_x0 - 4.0 and sr.x1 <= span_x1 + 4.0:
                        if not _is_split_section_number(rect, sr, st):
                            return False
            if tight_band and has_closing_below:
                closing_y = min(
                    hr.y0 for hr in hrules
                    if hr.y0 >= bot_rule.y1 + 8.0
                    and _overlap_ratio_1d(hr.x0, hr.x1, span_x0, span_x1) >= 0.85
                )
                body_rect = pdf.Rect(span_x0, bot_rule.y1, span_x1, closing_y)
                if _tabular_row_count(page, body_rect) >= 2:
                    return False
    return True


def bibliography(document):
    regions, whole, appendix, unresolved = {}, [], [], []
    active = False
    for p in document:
        rows = []
        for block in p.get_text("dict")["blocks"]:
            block_lines = block.get("lines", [])
            if pagination_footer(block_lines, p, len(document)):
                continue  # role boundary only: the page's original paint is untouched
            block_text = " ".join(" ".join("".join(s["text"] for s in line["spans"]).split())
                                  for line in block_lines)
            if len(block_lines) > 1 and (REF.fullmatch(block_text) or END.fullmatch(block_text)):
                # PDF extractors can split a heading number and its title.
                rows.append((pdf.Rect(block["bbox"]), block_text, True))
                continue
            for line in block_lines:
                spans = line["spans"]
                text = " ".join("".join(s["text"] for s in spans).split())
                rect = pdf.Rect(line["bbox"])
                if not text or rect.y0 < .04*p.rect.height or rect.y1 > .98*p.rect.height:
                    continue
                if text.isdecimal() and rect.y0 > .90*p.rect.height and rect.width < .10*p.rect.width:
                    continue  # marginal printed page number
                rows.append((rect, text, all(s["flags"] & 16 for s in spans if s["text"].strip())))
        has_ref_candidate = any(REF.fullmatch(t) for _, t, _ in rows)
        if not active and not has_ref_candidate:
            continue
        # Infer a gutter from long lines, so short labels or the final short
        # line of a single-column block cannot define a second column.
        width = p.rect.width
        left = [r for r, _, _ in rows if .26*width < r.width < .48*width and r.x0 < .2*width]
        right = [r for r, _, _ in rows if .26*width < r.width < .48*width and r.x0 > .42*width]
        gutter = (max(r.x1 for r in left) + min(r.x0 for r in right))/2 if left and right else None
        if gutter and max(r.x1 for r in left) >= min(r.x0 for r in right):
            gutter = None
        spanning = [r for r, _, _ in rows if gutter and r.x0 < gutter < r.x1 and r.width > .48*width]
        hrules = _page_horizontal_rules(p) if has_ref_candidate else ()

        def order(row):
            r = row[0]
            # Read column-by-column between full-width rows.
            return (sum(g.y1 <= r.y0 for g in spanning),
                    2 if r in spanning else int(bool(gutter and r.x0 >= gutter)), r.y0, r.x0)

        groups, other, candidate_rows = {}, [], []
        entry = False
        finished = False
        started = active
        candidate_ambiguous = False
        page_num = p.number + 1
        for row in sorted(rows, key=order):
            r, t, bold = row
            if (not active and not finished and REF.fullmatch(t)
                    and _is_bibliography_section_heading(p, r, rows, gutter, hrules)):
                active = True
            elif active and (END.fullmatch(t) or (bold and SECTION.fullmatch(t))):
                if started or entry:
                    active, finished = False, True
                    appendix.append(page_num)
                else:
                    # An unconfirmed candidate hit another section heading without
                    # any citation entry: record ambiguity without fabricating an
                    # appendix or blocking discovery of later real references.
                    active = False
                    candidate_ambiguous = True
                    other.extend(candidate_rows)
                    candidate_rows.clear()
                    groups.clear()
            if active:
                entry |= bool(ENTRY.match(t) or AUTHOR.match(t))
                if not started and not entry:
                    candidate_rows.append(r)
                else:
                    candidate_rows.clear()
                column = order(row)[:2]
                if column in groups:
                    groups[column] |= r
                else:
                    groups[column] = pdf.Rect(r)
            else:
                other.append(r)
        if candidate_ambiguous and not (groups and entry):
            if page_num not in unresolved:
                unresolved.append(page_num)
            active = False
            continue
        if groups and not entry:
            # An unnumbered continuation or unconfirmed heading is ambiguous
            # without an entry anchor: stay fail-closed on this page, stop active
            # carry-over, and keep scanning later pages for genuine sections.
            if page_num not in unresolved:
                unresolved.append(page_num)
            active = False
            continue
        if groups:
            if candidate_ambiguous and page_num not in unresolved:
                unresolved.append(page_num)
            if started and not other:
                whole.append(page_num)
            elif any(b.intersects(r) for b in groups.values() for r in other):
                if page_num not in unresolved:
                    unresolved.append(page_num)
            else:
                regions[page_num] = list(groups.values())
        if finished:
            break
    return regions, whole, appendix, unresolved


def visual_detections(page, model, *, min_conf=SUBTHRESHOLD_MIN_CONFIDENCE):
    if model is None:
        raise ValueError("Layout detection model is unavailable")
    raster = page.get_pixmap(matrix=pdf.Matrix(1.5,1.5),alpha=False)
    image = np.frombuffer(raster.samples,np.uint8).reshape(raster.height,raster.width,3)
    prediction = model.predict(image)[0]
    result = []
    shape = page.rect
    for item in prediction.boxes:
        label = prediction.names[int(item.cls)]
        conf = float(item.conf)
        if conf >= min_conf and label in {"figure","table","figure_caption","table_caption"}:
            x0,y0,x1,y1 = [float(x) for x in item.xyxy]
            result.append((label,conf,pdf.Rect(x0*shape.width/raster.width,y0*shape.height/raster.height,
                                               x1*shape.width/raster.width,y1*shape.height/raster.height)))
    return result


def visual_boxes(page, model):
    return [(label, rect) for label, conf, rect in visual_detections(page, model, min_conf=HIGH_CONFIDENCE)]


def subthreshold_visual_boxes(page, model, *, min_conf=SUBTHRESHOLD_MIN_CONFIDENCE, max_conf=HIGH_CONFIDENCE):
    return [(label, conf, rect) for label, conf, rect in visual_detections(page, model, min_conf=min_conf)
            if conf < max_conf and label in {"figure", "table"}]


_DEFAULT_VISUAL_BOXES = visual_boxes
_DEFAULT_SUBTHRESHOLD_BOXES = subthreshold_visual_boxes


def listings(page):
    """Keep numbered, predominantly monospaced code next to its own caption."""
    rows, captions = [], []
    for block in page.get_text("dict")["blocks"]:
        spans = [s for line in block.get("lines",[]) for s in line["spans"] if s["text"].strip()]
        if not spans:
            continue
        rect = pdf.Rect(block["bbox"])
        if LISTING.match(" ".join(s["text"] for s in spans)):
            captions.append(rect)
        elif spans[0]["text"].strip().isdecimal() and all(s["flags"]&8 for s in spans[1:]):
            rows.append((int(spans[0]["text"]),rect,len(spans)>1))
    runs = []
    for number,rect,monospaced in sorted(rows,key=lambda row: row[1].y0):
        if runs:
            p,previous,_=runs[-1][-1]
            if number==p+1 and abs(rect.x0-previous.x0)<6 and 0<=rect.y0-previous.y1<12:
                runs[-1].append((number,rect,monospaced))
                continue
        runs.append([(number,rect,monospaced)])
    regions = []
    for run in runs:
        if len(run)<5 or sum(row[2] for row in run)<.7*len(run):
            continue
        rect=pdf.Rect(run[0][1])
        for _,r,_ in run[1:]:
            rect |= r
        if any(0<=c.y0-rect.y1<=36 or 0<=rect.y0-c.y1<=36 for c in captions):
            regions.append(rect)
    return regions,captions


def paint(page, box=None, *, scale=2):
    bit = page.get_pixmap(matrix=pdf.Matrix(scale,scale),clip=box,alpha=False,annots=False)
    return np.frombuffer(bit.samples,np.uint8).reshape(bit.height,bit.width,3)


def delta(a, b):
    if a.shape != b.shape:
        return 255
    return int(np.max(np.abs(a.astype(np.int16)-b.astype(np.int16))))


def outside(page, box, *, scale=2):
    image = paint(page, scale=scale).copy()
    b = (box*pdf.Matrix(scale,scale)).irect
    image[b.y0:b.y1,b.x0:b.x1] = 255
    return image


def erase(page, box, *, images=pdf.PDF_REDACT_IMAGE_REMOVE, graphics=pdf.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED):
    page.add_redact_annot(box,fill=False,cross_out=False)
    page.apply_redactions(images=images, graphics=graphics)


def equivalent_paint(a, b, box, *, exterior=False):
    render = outside if exterior else paint
    if delta(render(a, box), render(b, box)) <= 2:
        return True
    # A redaction can reserialize text positions just across a raster hinting
    # threshold. Require agreement at two other scales and matching traces.
    if any(delta(render(a, box, scale=s), render(b, box, scale=s)) > 2 for s in (1, 3)):
        return False
    expected, actual = ([row for row in occurrences(p) if (pdf.Point(row[1][:2]) in box) != exterior]
                        for p in (a, b))
    return len(expected) == len(actual) and all(
        left == right and max(abs(x-y) for x, y in zip(lv, rv, strict=True)) <= .001
        for (left, lv), (right, rv) in zip(expected, actual, strict=True))


def removed(page, box):
    """Return a physically cleared page only if neighboring paint survives."""
    for images, graphics in ((0, 0), (0, 2), (1, 2)):
        with pdf.open() as cut:
            cut.insert_pdf(page.parent, from_page=page.number, to_page=page.number, links=False, annots=False)
            p = cut[0]
            erase(p, box, images=images, graphics=graphics)
            if paint(p, box).min() != 255 or occurrences(p, box):
                continue
            if equivalent_paint(page, p, box, exterior=True):
                return cut.tobytes(garbage=4, deflate=True)
    return None


def replace_page(document, number, data):
    with pdf.open(stream=data, filetype="pdf") as clear:
        document.insert_pdf(clear, start_at=number, links=False, annots=False)
    document.delete_page(number+1)


def without_form(page, reader, name):
    writer = PdfWriter()
    copied = writer.add_page(reader.pages[page.number])
    content = copied.get_contents()
    ops = content.operations
    filtered = [(args, op) for args, op in ops if not (op == b"Do" and args == [name])]
    if len(ops)-len(filtered) != 1:
        return None
    content.operations = filtered
    copied.replace_contents(content)
    del copied["/Resources"]["/XObject"][name]
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def safely_isolate(source, page, box, forms, reader, *, staged=None):
    """A clean original carrier and a removal that leaves adjacent paint alone."""
    expected_text = Counter(key for key, _ in occurrences(page, box))

    def checked(doc):
        p = doc[0]
        text = occurrences(p)
        if (outside(p, box).min() == 255
                and all(pdf.Point(v[:2]) in box for _, v in text)
                and Counter(key for key, _ in text) == expected_text
                and equivalent_paint(page, p, box)):
            return doc.tobytes(garbage=4, deflate=True)
        return None

    with remove_complement(source, page.number, box) as sanitized:
        carrier = checked(sanitized)
    if carrier is None:
        with pdf.open() as clipped:
            clipped.insert_pdf(source, from_page=page.number, to_page=page.number, links=False, annots=False)
            # This API filters the page content; it does not just change its
            # CropBox. Shadings can survive the filter and must be removed and
            # independently checked before any Form is imported.
            clipped[0].clip_to_rect(box)
            carrier = checked(clipped)
            if carrier is None:
                with remove_complement(clipped, 0, box) as sanitized:
                    carrier = checked(sanitized)
    if carrier is None:
        for name in forms:
            try:
                doc, _ = native_form(reader, page.number, name)
            except ValueError:
                continue
            with doc:
                carrier = checked(doc)
            if carrier is not None:
                break
    if carrier is None:
        return None, None, "source region cannot be separated with unchanged paint"
    current = staged if staged is not None else page
    cut = removed(current, box)
    if cut is not None:
        return carrier, cut, None
    # The original Form identity is valid only on the unmodified page.
    if staged is None:
        for name in forms:
            data = without_form(page, reader, name)
            if data is None:
                continue
            with pdf.open(stream=data, filetype="pdf") as filtered:
                cut = removed(filtered[0], box)
            if cut is None:
                continue
            with pdf.open(stream=cut, filetype="pdf") as verified:
                if equivalent_paint(page, verified[0], box, exterior=True):
                    return carrier, cut, None
    return None,None,"removal would alter adjacent paint or leave content behind"


def padded(rect, amount):
    return pdf.Rect(rect.x0-amount,rect.y0-amount,rect.x1+amount,rect.y1+amount)


def verify_isolation(original, current, box, carrier, cut, *, form=False, scales=(1, 2, 3), allow_rounding=False):
    """Certify a recovered carrier and its actual extraction and clearance."""
    with pdf.open(stream=carrier, filetype="pdf") as native, pdf.open(stream=cut, filetype="pdf") as cleared:
        reference = occurrences(original, box)
        actual = occurrences(native[0], box)
        if ([key for key, _ in reference] != [key for key, _ in actual]
                or native[0].get_text() != original.get_text(clip=box)
                or occurrences(cleared[0], box)):
            return None
        hidden = [row for row in occurrences(native[0]) if pdf.Point(row[1][:2]) not in box]
        # Native Forms can contain intrinsically clipped traces. The original
        # page must already contain every such trace, and none may be extractable.
        if hidden and (not form or Counter(hidden) - Counter(occurrences(original))):
            return None
        movement = max((abs(a - b) for (_, x), (_, y) in zip(reference, actual, strict=True)
                        for a, b in zip(x, y, strict=True)), default=0)
        if movement > .001:
            return None
        checks = []
        exterior_checks = []
        for scale in scales:
            interior = delta(paint(original, box, scale=scale), paint(native[0], box, scale=scale))
            exterior = delta(outside(current, box, scale=scale), outside(cleared[0], box, scale=scale))
            if (outside(native[0], box, scale=scale).min() != 255
                    or interior > (2 if form else 0)
                    or (exterior > (2 if form else 0) and (form or not allow_rounding))
                    or paint(cleared[0], box, scale=scale).min() != 255):
                return None
            checks.append(interior)
            exterior_checks.append(exterior)
        rounding = None
        if any(exterior_checks) and not form:
            from precision import certify
            if not allow_rounding or original is not current:
                return None
            rounding = certify(original, box, carrier, cut, scales)
            if rounding is None:
                return None
        if any(exterior_checks) or allow_rounding:
            # For native replay, the existing two-level pixel tolerance alone
            # does not prove that a neighboring formula or caption survived.
            traces = [[(key, values) for key, values in occurrences(p)
                       if pdf.Point(values[:2]) not in box] for p in (current, cleared[0])]
            if len(traces[0]) != len(traces[1]) or any(
                left != right or max(abs(a-b) for a, b in zip(x, y, strict=True)) > .001
                for (left, x), (right, y) in zip(*traces, strict=True)
            ):
                return None
        return {**({"rendering_witness": rounding} if rounding else {}),
                "carrier_sha256": sha256(carrier).hexdigest(), "glyph_count": len(actual),
                "max_glyph_delta_pt": movement, "source_clipped_traces": len(hidden),
                "pixel_check_scales": list(scales), "interior_max_deltas": checks,
                "exterior_max_deltas": exterior_checks, "pixel_checks_exact": not any(checks + exterior_checks)}


def _edge_slice(edge):
    if edge == "top":
        return slice(1, None)
    if edge == "bottom":
        return slice(None, -1)
    raise ValueError(f"Unsupported shared scanline edge: {edge!r}")


def verify_shared_scanline_isolation(original, current, box, carrier, cut, *, edge, caption_rect, gap_pt, form=False):
    """Certify a single non-integer caption-adjacent 1x scanline only with exact 2x/3x and 1x recomposition."""
    if edge not in ("top", "bottom") or not 0 < gap_pt <= 2.5:
        return None
    coord = box.y0 if edge == "top" else box.y1
    if coord == int(coord):
        return None
    proof = verify_isolation(original, current, box, carrier, cut, form=form, scales=(2, 3))
    if proof is None or not proof["glyph_count"] or not proof["pixel_checks_exact"]:
        return None
    sl = _edge_slice(edge)
    with pdf.open(stream=carrier, filetype="pdf") as native, pdf.open(stream=cut, filetype="pdf") as cleared:
        before = [row for row in occurrences(current) if pdf.Point(row[1][:2]) not in box]
        after = [row for row in occurrences(cleared[0]) if pdf.Point(row[1][:2]) not in box]
        if not matches_glyphs(before, after):
            return None
        if (outside(native[0], box, scale=1).min() != 255
                or delta(outside(current, box, scale=1), outside(cleared[0], box, scale=1)) != 0):
            return None
        orig_1x = paint(original, box, scale=1)[sl]
        nat_1x = paint(native[0], box, scale=1)[sl]
        clr_1x = paint(cleared[0], box, scale=1)[sl]
        if orig_1x.shape[0] < 1 or clr_1x.min() != 255 or delta(orig_1x, nat_1x) != 0:
            return None
        recombined = cleared[0]
        recombined.show_pdf_page(box, native, 0, clip=box)
        if delta(paint(current, scale=1), paint(recombined, scale=1)) != 0:
            return None
    return {
        **proof,
        "recombined_page_1x_max_delta": 0,
        "one_x_interior_excluding_shared_max_delta": 0,
        "one_x_exterior_max_delta": 0,
        "shared_scanline": {
            "edge": edge,
            "caption_rect": list(caption_rect),
            "gap_pt": round(float(gap_pt), 3),
        },
    }


def _visual_rows(block):
    """Group horizontal PyMuPDF lines on the same visual baseline into rows."""
    raw = []
    for line in block.get("lines", ()):
        if line.get("dir") != (1.0, 0.0):
            continue
        spans = [s for s in line.get("spans", ()) if s.get("text", "").strip()]
        if not spans:
            continue
        text = " ".join("".join(s["text"] for s in line["spans"]).split())
        if not text:
            continue
        rect = pdf.Rect(line["bbox"])
        sizes = [float(s["size"]) for s in spans]
        sizes.sort()
        raw.append((rect, text, sizes[len(sizes) // 2]))
    raw.sort(key=lambda item: (round((item[0].y0 + item[0].y1) / 2, 1), item[0].x0))
    grouped = []
    for rect, text, size in raw:
        ymid = (rect.y0 + rect.y1) / 2
        placed = False
        for group in grouped:
            grect = group["rect"]
            gymid = (grect.y0 + grect.y1) / 2
            tol = 0.45 * min(max(rect.height, 1.0), max(grect.height, 1.0))
            if abs(ymid - gymid) <= tol:
                group["parts"].append((rect, text, size))
                group["rect"] |= rect
                placed = True
                break
        if not placed:
            grouped.append({"rect": pdf.Rect(rect), "parts": [(rect, text, size)]})
    rows = []
    for group in sorted(grouped, key=lambda item: (item["rect"].y0, item["rect"].x0)):
        parts = sorted(group["parts"], key=lambda item: item[0].x0)
        sizes = sorted(item[2] for item in parts)
        gaps = sum(1 for a, b in zip(parts, parts[1:]) if b[0].x0 - a[0].x1 >= 18.0)
        rows.append({
            "rect": group["rect"],
            "text": " ".join(item[1] for item in parts),
            "size": sizes[len(sizes) // 2],
            "tabular_gaps": gaps,
            "parts": parts,
        })
    return rows


def _caption_role(kind):
    low = kind.lower()
    if low.startswith("tab"):
        return "table"
    if low.startswith("fig"):
        return "figure"
    return "listing"


def _is_caption_head(text):
    if LISTING.match(text):
        return {"role": "listing", "standalone": False, "tail": text, "shared": False, "continued": False}
    match = CAPTION_HEAD_DELIM.match(text)
    if match:
        kind = match.group("kind")
        extra = (match.group("extra") or "").strip()
        note = (match.group("note") or "").strip()
        shared = bool(extra) or kind.lower().rstrip(".").endswith("s")
        continued = bool(re.search(r"(?i)cont(?:inued)?", note))
        return {
            "role": _caption_role(kind),
            "standalone": False,
            "tail": (match.group("tail") or "").strip(),
            "shared": shared,
            "continued": continued,
        }
    match = CAPTION_HEAD_STANDALONE.match(text)
    if match:
        kind = match.group("kind")
        extra = (match.group("extra") or "").strip()
        note = (match.group("note") or "").strip()
        shared = bool(extra) or kind.lower().rstrip(".").endswith("s")
        continued = bool(re.search(r"(?i)cont(?:inued)?", note))
        return {
            "role": _caption_role(kind),
            "standalone": True,
            "tail": "",
            "shared": shared,
            "continued": continued,
        }
    return None


def _preceded_by_running_prose(rows, index, block_width):
    if index <= 0:
        return False
    prev, cur = rows[index - 1], rows[index]
    gap = cur["rect"].y0 - prev["rect"].y1
    tokens = prev["text"].split()
    if len(tokens) < 4:
        return False
    # Wrapped prose keeps the left column margin (allowing an indented paragraph first line above),
    # is predominantly alphabetic (not numeric table cells), and ends mid-sentence on a word.
    left_aligned = -20.0 <= cur["rect"].x0 - prev["rect"].x0 <= 4.0
    numeric_ratio = sum(any(ch.isdigit() for ch in tok) for tok in tokens) / len(tokens)
    last_token = tokens[-1].rstrip(",;-–—")
    ends_with_word = bool(last_token) and last_token[-1].isalpha()
    return (
        left_aligned
        and abs(cur["size"] - prev["size"]) <= 0.7
        and -2.0 <= gap <= max(5.5, 0.7 * prev["size"])
        and prev["rect"].width >= 0.60 * block_width
        and prev["tabular_gaps"] == 0
        and numeric_ratio < 0.35
        and ends_with_word
        and not prev["text"].rstrip().endswith((".", "!", "?", ":"))
    )


def caption_records(page):
    """Identify complete native captions (single/multi-line, lettered, Roman, IEEE, merged blocks)."""
    text_blocks = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0:
            continue
        rows = _visual_rows(block)
        if rows:
            text_blocks.append((pdf.Rect(block["bbox"]), rows))
    records = []
    consumed_blocks = set()
    for b_idx, (block_rect, rows) in enumerate(text_blocks):
        if b_idx in consumed_blocks:
            continue
        i = 0
        while i < len(rows):
            head = _is_caption_head(rows[i]["text"])
            if head is None:
                i += 1
                continue
            if _preceded_by_running_prose(rows, i, block_rect.width):
                i += 1
                continue
            merged_next_block = None
            if head["standalone"]:
                if i + 1 < len(rows):
                    nxt_text = rows[i + 1]["text"].lstrip()
                    gap = rows[i + 1]["rect"].y0 - rows[i]["rect"].y1
                    if (not nxt_text or nxt_text[0].islower()
                            or _is_caption_head(nxt_text) is not None
                            or gap > max(10.0, 1.4 * rows[i]["size"])):
                        i += 1
                        continue
                elif i == 0 and len(rows) == 1:
                    # Support split-block IEEE headers like "TABLE I" followed immediately by title block.
                    for nb_idx, (nb_rect, nb_rows) in enumerate(text_blocks):
                        if nb_idx == b_idx or nb_idx in consumed_blocks or len(nb_rows) > 6:
                            continue
                        gap = nb_rect.y0 - rows[0]["rect"].y1
                        xov = min(nb_rect.x1, rows[0]["rect"].x1) - max(nb_rect.x0, rows[0]["rect"].x0)
                        first = nb_rows[0]["text"].lstrip()
                        if (0 <= gap <= 14.0 and xov >= 0.4 * min(nb_rect.width, rows[0]["rect"].width)
                                and first and not first[0].islower()
                                and _is_caption_head(first) is None and nb_rows[0]["tabular_gaps"] < 2):
                            merged_next_block = (nb_idx, nb_rect, nb_rows)
                            break
                    if merged_next_block is None:
                        i += 1
                        continue
                else:
                    i += 1
                    continue
            elif not head["tail"] and head["role"] != "listing":
                # Reject bare "Fig. 2." / "Table 1." without description on same or following line.
                if i + 1 >= len(rows):
                    i += 1
                    continue
                nxt = rows[i + 1]
                gap = nxt["rect"].y0 - rows[i]["rect"].y1
                if (_is_caption_head(nxt["text"]) is not None
                        or gap > max(7.0, 1.15 * rows[i]["size"])
                        or nxt["size"] > rows[i]["size"] + 0.75):
                    i += 1
                    continue
            end = i
            while end + 1 < len(rows):
                nxt = rows[end + 1]
                if _is_caption_head(nxt["text"]) is not None:
                    break
                gap = nxt["rect"].y0 - rows[end]["rect"].y1
                max_gap = max(10.0, 1.4 * rows[i]["size"]) if (head["standalone"] and end == i) else max(7.0, 1.15 * rows[i]["size"])
                if gap > max_gap:
                    break
                if nxt["size"] > rows[i]["size"] + 0.75:
                    break
                if nxt["tabular_gaps"] >= 2:
                    break
                end += 1
            if merged_next_block is not None:
                nb_idx, nb_rect, _ = merged_next_block
                box = pdf.Rect(block_rect) | nb_rect
                consumed_blocks.add(nb_idx)
            elif i == 0 and end == len(rows) - 1:
                box = pdf.Rect(block_rect)
            else:
                box = pdf.Rect(rows[i]["rect"])
                for r in rows[i + 1:end + 1]:
                    box |= r["rect"]
                if i > 0 and rows[i - 1]["rect"].y1 > box.y0:
                    trimmed = pdf.Rect(box.x0, min(box.y1 - 1.0, rows[i - 1]["rect"].y1), box.x1, box.y1)
                    if trimmed.height > 1.0 and _is_caption_head(page.get_text(clip=trimmed).lstrip()) is not None:
                        box = trimmed
            text = page.get_text(clip=box)
            if not text.strip():
                i = end + 1
                continue
            continued = head["continued"] or bool(re.search(r"(?i)\(\s*cont(?:inued)?\.?\s*\)", text.splitlines()[0]))
            records.append({
                "rect": box,
                "text": text,
                "role": head["role"],
                "shared": head["shared"],
                "continued": continued,
                "line_split": not (i == 0 and end == len(rows) - 1 and merged_next_block is None),
            })
            i = end + 1
    return records


def original_captions(page):
    return [(record["rect"], record["text"]) for record in caption_records(page)]


def matches_glyphs(expected, actual):
    return len(expected) == len(actual) and all(
        left == right and max(abs(a-b) for a, b in zip(x, y, strict=True)) <= .001
        for (left, x), (right, y) in zip(expected, actual, strict=True))


def caption_partition(original, current, box, touching, carrier, cut, proof):
    """Confirm complete outside captions when only their coarse rectangles intersect."""
    if any(proof["exterior_max_deltas"]):
        return None
    recognized = original_captions(original)
    matched = {}
    with pdf.open(stream=carrier, filetype="pdf") as native, pdf.open(stream=cut, filetype="pdf") as cleared:
        before, after = ([row for row in occurrences(page) if pdf.Point(row[1][:2]) not in box]
                         for page in (current, cleared[0]))
        if not matches_glyphs(before, after):
            return None
        for region in touching:
            source_text = original.get_text(clip=region)
            candidates = [(bounds, text) for bounds, text in recognized
                          if bounds.intersects(region) and source_text == text]
            if len(candidates) != 1:
                return None
            bounds, text = candidates[0]
            glyphs = occurrences(original, bounds)
            if (not glyphs or occurrences(native[0], bounds) or native[0].get_text(clip=bounds)
                    or cleared[0].get_text(clip=bounds) != text
                    or not matches_glyphs(glyphs, occurrences(cleared[0], bounds))
                    or any(pdf.Point(position[:2]) in box for _, position in glyphs)):
                return None
            matched[tuple(bounds)] = {"rect": list(bounds), "glyph_count": len(glyphs),
                                      "text_sha256": sha256(text.encode("utf-8")).hexdigest()}
    return list(matched.values())


def form_isolation(original, current, reader, detected, allowed, captions=()):
    """Recover complete source Forms whose native footprint proves the bounds."""
    selected = contained_form_calls(reader, original.number, original, detected)
    if not selected:
        return None
    box = pdf.Rect(detected)
    for _, bounds, _, _ in selected:
        box |= bounds
    box = pdf.Rect(box.irect)
    if not padded(detected, 12).contains(box) or not allowed(box):
        return None
    touching = [c for c in captions if box.intersects(c)]
    raw_cut = omit_form_calls(reader, original.number, selected)
    with replay_form_calls(reader, original.number, selected) as replay:
        with pdf.open(stream=raw_cut, filetype="pdf") as complement:
            if paint(complement[0], box).min() != 255:
                # Keep additional labels native too. Verification checks the
                # recombined region against the whole original, not either layer.
                with remove_complement(complement, 0, box) as labels, pdf.open() as merged:
                    page = merged.new_page(width=original.rect.width, height=original.rect.height)
                    page.show_pdf_page(original.rect, replay, 0)
                    page.show_pdf_page(original.rect, labels, 0)
                    carrier = merged.tobytes(garbage=4, deflate=True)
            else:
                carrier = replay.tobytes(garbage=4, deflate=True)
    # A previously cleared page has different operation indexes. Rebind the
    # selected geometry to its independent stream before performing deletion.
    if current is not original:
        with pdf.open() as staged:
            staged.insert_pdf(current.parent, from_page=current.number, to_page=current.number,
                              links=False, annots=False)
            staged_reader = PdfReader(BytesIO(staged.tobytes()))
            calls = contained_form_calls(staged_reader, 0, staged[0], detected)
            if [item[1] for item in selected] != [item[1] for item in calls]:
                return None
            raw_cut = omit_form_calls(staged_reader, 0, calls)
    with pdf.open(stream=raw_cut, filetype="pdf") as cut_page:
        if paint(cut_page[0], box).min() != 255 or occurrences(cut_page[0], box):
            if touching:
                return None  # The unmodified caption side must already be clean.
            raw_cut = removed(cut_page[0], box)
    if raw_cut is None:
        return None
    proved = verify_isolation(original, current, box, carrier, raw_cut, form=True)
    if proved is not None:
        if touching:
            boundary = caption_partition(original, current, box, touching, carrier, raw_cut, proved)
            if not boundary:
                return None
            proved["caption_boundary"] = boundary
        return box, carrier, raw_cut, {**proved, "form_xrefs": [ref.idnum for _, _, _, ref in selected]}
    return None


def covers_detected_paint(original, detected, box):
    for scale in (1, 2, 3):
        remaining = paint(original, scale=scale).copy()
        x0, y0, x1, y1 = ((box & original.rect) * scale).irect
        remaining[y0:y1, x0:x1] = 255
        x0, y0, x1, y1 = ((detected & original.rect) * scale).irect
        if np.any(remaining[y0:y1, x0:x1] != 255):
            return False
    return True


def complete_reviewed_table(original, detected, box):
    """Check all table paint inside the original detection, allowing proven caption text."""
    captions = [bounds for bounds, text in original_captions(original)
                if bounds.intersects(detected) and original.get_text(clip=bounds) == text]
    if not captions:
        return covers_detected_paint(original, detected, box)
    if any(pdf.Point(position[:2]) not in box
           and not any(pdf.Point(position[:2]) in c for c in captions)
           for _, position in occurrences(original, detected)):
        return False
    # Keep all paths and images, including any rule inside the caption's
    # extraction box. Removing caption rectangles from the pixels would hide it.
    with pdf.open() as scratch:
        scratch.insert_pdf(original.parent, from_page=original.number, to_page=original.number,
                           links=False, annots=False)
        erase(scratch[0], scratch[0].rect, images=0, graphics=0)
        return not occurrences(scratch[0]) and covers_detected_paint(scratch[0], detected, box)


def _bboxlog_nontext(page):
    result = []
    for kind, raw in page.get_bboxlog():
        if kind.endswith("-text"):
            continue
        rect = pdf.Rect(raw) & page.rect
        if rect.width > 0 and rect.height > 0:
            result.append((kind, rect))
    return result


def _overlap_ratio_1d(a0, a1, b0, b1):
    span = min(a1 - a0, b1 - b0)
    if span <= 0:
        return 0.0
    return max(0.0, min(a1, b1) - max(a0, b0)) / span


def _caption_gap(cap_rect, region_rect):
    """Signed vertical gap between a caption and a nearby visual region, or None if not vertically aligned."""
    if _overlap_ratio_1d(cap_rect.x0, cap_rect.x1, region_rect.x0, region_rect.x1) < 0.25:
        return None
    if cap_rect.y0 >= region_rect.y0:
        return cap_rect.y0 - region_rect.y1
    return region_rect.y0 - cap_rect.y1


def _caption_region_distance(cap_rect, region_rect, *, max_vgap=55.0, max_hgap=45.0):
    vgap = _caption_gap(cap_rect, region_rect)
    if vgap is not None and -15.0 <= vgap <= max_vgap:
        return max(0.0, float(vgap))
    if _overlap_ratio_1d(cap_rect.y0, cap_rect.y1, region_rect.y0, region_rect.y1) >= 0.35:
        hgap = (cap_rect.x0 - region_rect.x1) if cap_rect.x0 >= region_rect.x0 else (region_rect.x0 - cap_rect.x1)
        if -15.0 <= hgap <= max_hgap:
            return max(0.0, float(hgap)) + 0.01
    return None


def _caption_near_region(cap_rect, region_rect, *, max_vgap=55.0, max_hgap=45.0):
    return _caption_region_distance(cap_rect, region_rect, max_vgap=max_vgap, max_hgap=max_hgap) is not None


def _is_covered(rect, boxes, *, threshold=0.5):
    area = rect.get_area()
    if area <= 0:
        return False
    return any((rect & box).get_area() >= threshold * area for box in boxes)


def _is_contained_in_single(rect, boxes, *, tol=2.0):
    return any(padded(box, tol).contains(rect) for box in boxes)


def _max_bipartite_match_indices(adj):
    """Exact maximum-cardinality 1-to-1 matching (Kuhn DFS) returning matched left-side indices."""
    right_owner = {}

    def augment(left_idx, seen):
        for right_idx in adj[left_idx]:
            if right_idx in seen:
                continue
            seen.add(right_idx)
            if right_idx not in right_owner or augment(right_owner[right_idx], seen):
                right_owner[right_idx] = left_idx
                return True
        return False

    matched = set()
    for left_idx in range(len(adj)):
        if augment(left_idx, set()):
            matched.add(left_idx)
    return matched


def _looks_like_prose_paragraph(page, rect):
    """Detect running body prose inside a candidate box so prose paragraphs are never auto-protected."""
    segments = []
    for block in page.get_text("dict", clip=rect)["blocks"]:
        if block.get("type") != 0:
            continue
        for row in _visual_rows(block):
            # Split visual rows on wide column gaps (>=14pt) so 2-column prose is inspected per column.
            parts = row["parts"]
            if not parts:
                continue
            cur_rect, cur_texts, cur_size = pdf.Rect(parts[0][0]), [parts[0][1]], parts[0][2]
            for pr, pt, ps in parts[1:]:
                if pr.x0 - cur_rect.x1 >= 14.0:
                    segments.append((cur_rect, " ".join(cur_texts), cur_size))
                    cur_rect, cur_texts, cur_size = pdf.Rect(pr), [pt], ps
                else:
                    cur_rect |= pr
                    cur_texts.append(pt)
            segments.append((cur_rect, " ".join(cur_texts), cur_size))
    # Group column-aligned segments and look for consecutive running prose lines.
    segments.sort(key=lambda item: (item[0].y0, item[0].x0))
    prose_segments = []
    for srect, stext, ssize in segments:
        tokens = stext.split()
        if len(tokens) < 5:
            continue
        digit_ratio = sum(any(ch.isdigit() for ch in tok) for tok in tokens) / len(tokens)
        alpha_ratio = sum(any(ch.isalpha() for ch in tok) for tok in tokens) / len(tokens)
        if digit_ratio < 0.20 and alpha_ratio >= 0.75:
            prose_segments.append((srect, stext, ssize))
    if len(prose_segments) < 3:
        return False
    wraps = 0
    for i, (r1, t1, sz1) in enumerate(prose_segments):
        t1s = t1.rstrip()
        if not t1s or t1s.endswith((".", "!", "?", ":")):
            continue
        for r2, t2, sz2 in prose_segments[i + 1:]:
            vgap = r2.y0 - r1.y1
            if vgap > max(8.0, 1.15 * sz1):
                break
            if (-2.0 <= vgap <= max(8.0, 1.15 * sz1)
                    and abs(r2.x0 - r1.x0) <= 18.0
                    and abs(sz2 - sz1) <= 0.75
                    and t2.lstrip()[:1].islower()):
                wraps += 1
                break
    return wraps >= 2


def _tabular_row_count(page, clip_rect):
    """Count visual text rows inside clip_rect having >=2 horizontally separated cell columns."""
    rows = []
    for block in page.get_text("dict", clip=clip_rect)["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            if line.get("dir") != (1.0, 0.0):
                continue
            text = " ".join("".join(s["text"] for s in line.get("spans", ())).split())
            if not text:
                continue
            rect = pdf.Rect(line["bbox"])
            ymid = (rect.y0 + rect.y1) / 2
            placed = False
            for row in rows:
                if abs(ymid - row["ymid"]) <= 0.45 * min(max(rect.height, 1.0), max(row["h"], 1.0)):
                    row["rects"].append(rect)
                    placed = True
                    break
            if not placed:
                rows.append({"ymid": ymid, "h": rect.height, "rects": [rect]})
    tabular = 0
    for row in rows:
        parts = sorted(row["rects"], key=lambda r: r.x0)
        if any(b.x0 - a.x1 >= 14.0 for a, b in zip(parts, parts[1:])):
            tabular += 1
    return tabular


def _horizontal_rules(nontext, page_rect, *, min_width_ratio=0.22):
    rules = []
    for kind, rect in nontext:
        if kind not in ("stroke-path", "fill-path"):
            continue
        if (rect.height <= 3.0 and rect.width >= min_width_ratio * page_rect.width
                and 0.05 * page_rect.height <= rect.y0 and rect.y1 <= 0.94 * page_rect.height):
            rules.append(rect)
    return rules


def _distinct_y_levels(rects, *, min_sep=4.0):
    ys = sorted(r.y0 for r in rects)
    if not ys:
        return []
    levels = [ys[0]]
    for y in ys[1:]:
        if y - levels[-1] > min_sep:
            levels.append(y)
    return levels


def _previous_page_bottom_tables(plans, page_number, source):
    if page_number <= 1:
        return []
    prev_height = source[page_number - 2].rect.height
    return [box for role, box, _ in plans.get(page_number - 1, ())
            if role == "table" and box.y1 >= 0.55 * prev_height]


def _continued_table_match(rect, page_rect, prev_tables):
    if not prev_tables or rect.y0 > 0.25 * page_rect.height:
        return False
    return any(_overlap_ratio_1d(rect.x0, rect.x1, prev.x0, prev.x1) >= 0.65 for prev in prev_tables)


def _has_subfigure_label(page, rect):
    probe = pdf.Rect(rect.x0 - 8, rect.y0 - 4, rect.x1 + 8, rect.y1 + 24) & page.rect
    for block in page.get_text("dict", clip=probe)["blocks"]:
        if block.get("type") != 0:
            continue
        for row in _visual_rows(block):
            if SUBFIGURE_LABEL.match(row["text"]):
                return True
    return False


def _painted_nonwhite_ratio(page, rect, exclude_boxes=()):
    clip = rect & page.rect
    if clip.is_empty or clip.width < 1 or clip.height < 1:
        return 0, 0.0
    image = paint(page, scale=1).copy()
    for box in exclude_boxes:
        b = ((box & page.rect) * pdf.Matrix(1, 1)).irect
        image[b.y0:b.y1, b.x0:b.x1] = 255
    b = (clip * pdf.Matrix(1, 1)).irect
    patch = image[b.y0:b.y1, b.x0:b.x1]
    if patch.size == 0:
        return 0, 0.0
    nonwhite = int((patch.min(axis=-1) < 250).sum())
    return nonwhite, nonwhite / max(1, patch.shape[0] * patch.shape[1])


def candidate_witnesses(page, current, role, conf, rect, page_captions, prev_tables, protected_boxes):
    """Collect independent caption or structural witnesses corroborating a sub-threshold candidate."""
    witnesses = []
    same_role_caps = [c for c in page_captions if c["role"] == role]
    if any(_caption_near_region(c["rect"], rect) for c in same_role_caps):
        witnesses.append("caption_anchored")
    elif any(
        _overlap_ratio_1d(c["rect"].x0, c["rect"].x1, rect.x0, rect.x1) >= 0.25
        and (c["shared"] or (role == "figure" and _has_subfigure_label(page, rect)))
        for c in same_role_caps
    ):
        witnesses.append("shared_caption_panel")

    nontext = _bboxlog_nontext(current)
    in_rect = [(k, r) for k, r in nontext if r.intersects(padded(rect, 4))]
    if role == "figure":
        images = [r for k, r in in_rect if k == "fill-image" and r.get_area() >= 400]
        if any(_painted_nonwhite_ratio(current, r & rect, protected_boxes)[0] >= 16 for r in images):
            witnesses.append("embedded_images")
        else:
            vec = [r for k, r in in_rect if k in ("stroke-path", "fill-path")]
            if len(vec) >= 4:
                union = pdf.Rect(vec[0])
                for r in vec[1:]:
                    union |= r
                if (union & rect).get_area() >= 0.15 * max(1.0, rect.get_area()):
                    witnesses.append("vector_graphics")
    elif role == "table":
        h_rules = [r for k, r in in_rect if k in ("stroke-path", "fill-path")
                   and r.height <= 3.0 and r.width >= 0.45 * rect.width]
        v_rules = [r for k, r in in_rect if k in ("stroke-path", "fill-path")
                   and r.width <= 3.0 and r.height >= 12.0]
        if len(_distinct_y_levels(h_rules)) >= 2 or (len(h_rules) >= 1 and len(v_rules) >= 1):
            witnesses.append("table_rules")
        if conf >= 0.50 and _tabular_row_count(current, rect) >= 3:
            witnesses.append("tabular_rows")
        if _continued_table_match(rect, page.rect, prev_tables):
            witnesses.append("continued_from_prev_page")
    return witnesses


def _snap_candidate_to_nontext(page, rect, external):
    """Expand a sub-threshold box tightly to enclose intersecting rules/images within a 12 pt envelope."""
    envelope = padded(rect, 12.0) & page.rect
    snapped = pdf.Rect(rect)
    for _, r in _bboxlog_nontext(page):
        if (r.intersects(rect) and envelope.contains(r)
                and r.width <= rect.width + 24.0 and r.height <= rect.height + 24.0):
            snapped |= r
    if snapped == rect:
        return rect
    # Do not adopt snapping if it introduces new caption overlap.
    if any((snapped & c).get_area() > max(0.03 * c.get_area(), (rect & c).get_area()) for c in external):
        return rect
    return snapped


def _nontext_contained(page, box):
    """Ensure a recovered box does not slice an intersecting local image or table rule."""
    envelope = padded(box, 12.0) & page.rect
    for _, r in _bboxlog_nontext(page):
        if not r.intersects(box):
            continue
        if r.width > 1.5 * box.width or r.height > 1.5 * box.height:
            continue  # full-page frame or background
        if envelope.contains(r) and not padded(box, 2.0).contains(r):
            return False
    return True


def _reconcile_nested(source, working, plans, refusals, failed, captions, evidence):
    """Only a single exact automatic carrier may discharge a structural failure."""
    for refusal, raw in failed:
        if (refusal not in refusals or refusal["kind"] != "subthreshold_recovery_failed"
                or not set(refusal["witnesses"]) <= STRUCTURAL_WITNESSES
                or "caption_rect" in refusal):
            continue
        n, role = refusal["page"], refusal["role"]
        snapped = pdf.Rect(refusal["rect"])
        owners = [(box, data) for kind, box, data in plans.get(n, ())
                  if kind == role and box.contains(raw) and box.contains(snapped)]
        if len(owners) != 1:
            continue
        (box, data), = owners
        proofs = [r for r in evidence if r["page"] == n and r["role"] == role
                  and r["method"] == "subthreshold_visual_recovery" and r["rect"] == list(box)]
        if len(proofs) != 1:
            continue
        proof, = proofs
        if (proof.get("carrier_sha256") != sha256(data).hexdigest()
                or proof.get("pixel_check_scales") != [1, 2, 3] or not proof.get("pixel_checks_exact")
                or proof.get("interior_max_deltas") != [0, 0, 0] or proof.get("exterior_max_deltas") != [0, 0, 0]
                or proof.get("source_clipped_traces") != 0 or proof.get("max_glyph_delta_pt", math.inf) > .001):
            continue
        # Leave independent captions, continuation and shared panels to their own gates.
        if any(box.intersects(pdf.Rect(c)) or _caption_near_region(pdf.Rect(c), box)
               for c in captions[n]):
            continue
        page, cleared = source[n-1], working[n-1]
        # A clipped title, rule or label can extend well beyond the detector box.
        # Require whole text blocks, including nearby potential heading lines.
        if any(not box.contains(pdf.Rect(b[:4])) and
               (box.intersects(pdf.Rect(b[:4])) or _caption_near_region(pdf.Rect(b[:4]), box))
               for b in page.get_text("blocks") if b[6] == 0):
            continue
        paint_boxes = [pdf.Rect(r) for _, r in page.get_bboxlog() if box.intersects(pdf.Rect(r))]
        if (not any(r.intersects(raw) for r in paint_boxes)
                or not all(box.contains(r) for r in paint_boxes)
                or occurrences(cleared, box)
                or any(paint(cleared, box, scale=s).min() != 255 for s in (1, 2, 3))):
            continue
        glyphs = occurrences(page, box)
        with pdf.open(stream=data, filetype="pdf") as native:
            if (len(glyphs) != proof.get("glyph_count")
                    or not matches_glyphs(glyphs, occurrences(native[0]))
                    or page.get_text(clip=box) != native[0].get_text()):
                continue
        proof.setdefault("resolved_nested", []).append({
            "refusal": refusal, "detected_rect": list(raw),
            "reason": "single exact carrier covers complete nested paint and text; no caption or residue",
        })
        refusals.remove(refusal)


def _clear_resolved_completeness_refusals(refusals, page_number, role, box, anchor_rect=None, caption_sha256=None):
    completeness_kinds = {
        "unanchored_caption",
        "unprotected_visual_image",
        "partially_protected_visual_image",
        "unprotected_structural_table",
        "partially_protected_structural_table",
        "subthreshold_recovery_failed",
    }
    remaining = []
    for row in refusals:
        if row["page"] == page_number and row.get("role") == role and row.get("kind") in completeness_kinds:
            rbox = pdf.Rect(row["rect"])
            if row.get("kind") == "unanchored_caption":
                if ((caption_sha256 is not None and row.get("caption_sha256") == caption_sha256)
                        or (anchor_rect is not None and padded(anchor_rect, 2.0).contains(rbox))):
                    continue
            else:
                if (padded(box, 2.0).contains(rbox)
                        or (caption_sha256 is not None and row.get("caption_sha256") == caption_sha256)):
                    continue
        remaining.append(row)
    refusals[:] = remaining


def _cluster_rects(rects, *, gap=15.0):
    clusters = []
    for rect in rects:
        merged = False
        for i, existing in enumerate(clusters):
            if padded(existing, gap).intersects(rect):
                clusters[i] = existing | rect
                merged = True
                break
        if not merged:
            clusters.append(pdf.Rect(rect))
    changed = True
    while changed:
        changed = False
        out = []
        for rect in clusters:
            for i, existing in enumerate(out):
                if padded(existing, gap).intersects(rect):
                    out[i] = existing | rect
                    changed = True
                    break
            else:
                out.append(rect)
        clusters = out
    return clusters


def audit_completeness(source, working, plans, refusals, whole, caption_map, *, reviewed_caption_hashes=()):
    """Verify no missed figures, tables, captionless visuals, or continued tables pass silently."""
    for page in source:
        n = page.number + 1
        if n in whole:
            continue
        current = working[page.number]
        protected = [(role, box) for role, box, _ in plans.get(n, ())]
        protected_boxes = [box for _, box in protected]
        page_refusal_boxes = [pdf.Rect(row["rect"]) for row in refusals if row["page"] == n]
        covered_boxes = protected_boxes + page_refusal_boxes
        nontext = _bboxlog_nontext(current)
        page_caps = caption_map.get(n, ())
        prev_tables = _previous_page_bottom_tables(plans, n, source)

        # 1. Unprotected or partially covered visible raster images (catches captionless & shared-caption figures).
        uncovered_images = []
        for kind, rect in nontext:
            if kind != "fill-image":
                continue
            if rect.width < 36.0 or rect.height < 36.0 or rect.get_area() < 2500.0:
                continue
            if _is_contained_in_single(rect, covered_boxes, tol=2.0):
                continue
            nonwhite, ratio = _painted_nonwhite_ratio(current, rect, protected_boxes)
            if nonwhite >= 16 and ratio >= 0.01:
                uncovered_images.append(rect)
        for cluster in _cluster_rects(uncovered_images, gap=15.0):
            if _is_contained_in_single(cluster, covered_boxes, tol=2.0):
                continue
            partial = any(cluster.intersects(box) for box in protected_boxes)
            entry = {
                "page": n, "role": "figure", "rect": list(cluster),
                "reasons": [
                    "visual image is only partially covered by protected regions"
                    if partial else "unprotected visual image outside protected regions"
                ],
                "kind": "partially_protected_visual_image" if partial else "unprotected_visual_image",
            }
            for cap in page_caps:
                if cap["role"] == "figure" and _caption_near_region(cap["rect"], cluster):
                    entry["caption_rect"] = list(cap["rect"])
                    entry["caption_text"] = " ".join(cap["text"].split())[:120]
                    entry["caption_sha256"] = sha256(cap["text"].encode("utf-8")).hexdigest()
                    break
            refusals.append(entry)
            covered_boxes.append(cluster)

        # 2. Unprotected or partially covered ruled tables (catches captionless, shared-caption & cross-page tables).
        h_rules = [r for r in _horizontal_rules(nontext, page.rect)
                   if not _is_contained_in_single(r, covered_boxes, tol=2.0)]
        h_rules.sort(key=lambda r: r.y0)
        used = set()
        for i, first in enumerate(h_rules):
            if i in used:
                continue
            group = [first]
            used.add(i)
            for j, other in enumerate(h_rules):
                if j in used:
                    continue
                if (_overlap_ratio_1d(first.x0, first.x1, other.x0, other.x1) >= 0.75
                        and abs(first.x0 - other.x0) <= 20.0 and abs(first.x1 - other.x1) <= 20.0):
                    group.append(other)
                    used.add(j)
            levels = _distinct_y_levels(group)
            if len(levels) < 2:
                continue
            union = pdf.Rect(group[0])
            for g in group[1:]:
                union |= g
            if union.height < 18.0 or _is_contained_in_single(union, covered_boxes, tol=2.0):
                continue
            union_text = current.get_text(clip=union)
            if not union_text.strip():
                continue
            v_rules = [r for k, r in nontext if k in ("stroke-path", "fill-path")
                       and r.width <= 3.0 and r.height >= 12.0 and r.intersects(padded(union, 2.0))]
            tabular_rows = _tabular_row_count(current, union)
            continued = _continued_table_match(union, page.rect, prev_tables)
            # Exclude page-1 front-matter Abstract / Article Info callout frames (e.g. Elsevier/MDPI).
            if (n == 1 and len(levels) == 2 and not v_rules and not continued
                    and re.search(r"(?im)^\s*(?:A\s*B\s*S\s*T\s*R\s*A\s*C\s*T|A\s*R\s*T\s*I\s*C\s*L\s*E\s+I\s*N\s*F\s*O)\b",
                                  union_text)):
                continue
            if len(levels) >= 3 or v_rules or tabular_rows >= 2 or continued:
                partial = any(union.intersects(box) for box in protected_boxes)
                entry = {
                    "page": n, "role": "table", "rect": list(union),
                    "reasons": [
                        "structural table is only partially covered by protected regions"
                        if partial else "unprotected structural table outside protected regions"
                    ],
                    "kind": "partially_protected_structural_table" if partial else "unprotected_structural_table",
                    "rule_count": len(levels),
                    "continued_from_prev_page": continued,
                }
                for cap in page_caps:
                    if cap["role"] == "table" and _caption_near_region(cap["rect"], union):
                        entry["caption_rect"] = list(cap["rect"])
                        entry["caption_text"] = " ".join(cap["text"].split())[:120]
                        entry["caption_sha256"] = sha256(cap["text"].encode("utf-8")).hexdigest()
                        break
                refusals.append(entry)
                covered_boxes.append(union)

        # 2b. Single uncovered horizontal rule directly extending an adjacent protected table without a separating caption.
        protected_tables = [box for role, box in protected if role == "table"]
        for r in h_rules:
            if _is_contained_in_single(r, covered_boxes, tol=2.0):
                continue
            for pbox in protected_tables:
                if (_overlap_ratio_1d(r.x0, r.x1, pbox.x0, pbox.x1) < 0.75
                        or abs(r.x0 - pbox.x0) > 20.0 or abs(r.x1 - pbox.x1) > 20.0):
                    continue
                if r.y0 >= pbox.y1 and r.y0 - pbox.y1 <= 45.0:
                    strip = pdf.Rect(min(r.x0, pbox.x0), pbox.y1, max(r.x1, pbox.x1), r.y1)
                elif pbox.y0 >= r.y1 and pbox.y0 - r.y1 <= 45.0:
                    strip = pdf.Rect(min(r.x0, pbox.x0), r.y0, max(r.x1, pbox.x1), pbox.y0)
                else:
                    continue
                if any(cap["rect"].intersects(strip) for cap in page_caps):
                    continue
                if not current.get_text(clip=strip).strip():
                    continue
                extended = pbox | r
                entry = {
                    "page": n, "role": "table", "rect": list(extended),
                    "reasons": ["structural table is only partially covered by protected regions"],
                    "kind": "partially_protected_structural_table",
                    "rule_count": 1,
                    "continued_from_prev_page": False,
                }
                for cap in page_caps:
                    if cap["role"] == "table" and _caption_near_region(cap["rect"], extended):
                        entry["caption_rect"] = list(cap["rect"])
                        entry["caption_text"] = " ".join(cap["text"].split())[:120]
                        entry["caption_sha256"] = sha256(cap["text"].encode("utf-8")).hexdigest()
                        break
                refusals.append(entry)
                covered_boxes.append(extended)
                break

        # 3. Unanchored native table/figure captions (same-role 1-to-1 matching prevents cross-role & many-to-one bypass).
        for role in ("figure", "table"):
            role_caps = [
                cap for cap in page_caps
                if cap["role"] == role
                and (n, sha256(cap["text"].encode("utf-8")).hexdigest()) not in reviewed_caption_hashes
            ]
            if not role_caps:
                continue
            role_protected = [box for r, box in protected if r == role]
            adj_prot = []
            for cap in role_caps:
                edges = []
                for idx, box in enumerate(role_protected):
                    dist = _caption_region_distance(cap["rect"], box)
                    if dist is not None:
                        edges.append((dist, idx))
                edges.sort(key=lambda item: item[0])
                adj_prot.append([idx for _, idx in edges])
            matched_prot = _max_bipartite_match_indices(adj_prot)
            unmatched_caps = [cap for idx, cap in enumerate(role_caps) if idx not in matched_prot]
            if not unmatched_caps:
                continue
            role_refusals = [pdf.Rect(row["rect"]) for row in refusals
                             if row["page"] == n and row["role"] == role]
            adj_ref = []
            for cap in unmatched_caps:
                crect = cap["rect"]
                edges = []
                for idx, rbox in enumerate(role_refusals):
                    dist = _caption_region_distance(crect, rbox)
                    if dist is not None:
                        edges.append((dist, idx))
                    elif crect.intersects(rbox):
                        edges.append((0.0, idx))
                edges.sort(key=lambda item: item[0])
                adj_ref.append([idx for _, idx in edges])
            matched_ref = _max_bipartite_match_indices(adj_ref)
            for idx, cap in enumerate(unmatched_caps):
                if idx in matched_ref:
                    continue
                crect = cap["rect"]
                refusals.append({
                    "page": n, "role": role, "rect": list(crect),
                    "reasons": [f"unanchored native {role} caption without protected region"],
                    "kind": "unanchored_caption",
                    "caption_rect": list(crect),
                    "caption_text": " ".join(cap["text"].split())[:120],
                    "caption_sha256": sha256(cap["text"].encode("utf-8")).hexdigest(),
                })


def build_scope_diagnostics(source, refusals, uncertain, caption_map):
    """Build structured, actionable preflight diagnostics for scope.json."""
    items = []
    for refusal in refusals:
        n = refusal["page"]
        rect = pdf.Rect(refusal["rect"])
        reasons = list(refusal.get("reasons", ()))
        adjacent = []
        min_gap = None
        for cap in caption_map.get(n, ()):
            crect = cap["rect"]
            vgap = _caption_gap(crect, rect)
            if vgap is not None and -6.0 <= vgap <= 12.0:
                adjacent.append({
                    "role": cap["role"], "rect": list(crect),
                    "gap_pt": round(vgap, 2),
                    "text": " ".join(cap["text"].split())[:100],
                })
                if min_gap is None or abs(vgap) < abs(min_gap):
                    min_gap = vgap
            elif crect.intersects(rect):
                adjacent.append({
                    "role": cap["role"], "rect": list(crect),
                    "gap_pt": round(vgap, 2) if vgap is not None else 0.0,
                    "text": " ".join(cap["text"].split())[:100],
                })
                min_gap = 0.0
        kind = refusal.get("kind")
        if kind in ("unanchored_caption", "unprotected_visual_image", "partially_protected_visual_image",
                    "unprotected_structural_table", "partially_protected_structural_table",
                    "subthreshold_recovery_failed"):
            category = kind
            action = f"inspect_or_bind_missed_{refusal['role']}"
        elif any("caption overlap" in r for r in reasons):
            if min_gap is not None and -4.0 <= min_gap <= 3.0:
                category = "shared_1x_scanline_candidate"
                action = "tight_caption_boundary"
            else:
                category = "caption_overlap"
                action = "separate_caption_and_region_boundary"
        elif any("protected region overlap" in r for r in reasons):
            category = "protected_region_overlap"
            action = "resolve_overlapping_protected_regions"
        elif min_gap is not None and -4.0 <= min_gap <= 3.0 and refusal["role"] in ("table", "figure"):
            category = "shared_1x_scanline_candidate"
            action = "tight_caption_boundary"
        else:
            category = "crossing_paint"
            action = "inspect_crossing_paint_or_bind_boundary"
        record = {
            "page": n, "role": refusal["role"], "category": category,
            "rect": refusal["rect"], "reasons": reasons,
            "adjacent_captions": adjacent, "suggested_action": action,
        }
        if "confidence" in refusal:
            record["confidence"] = refusal["confidence"]
        if "witnesses" in refusal:
            record["witnesses"] = refusal["witnesses"]
        if "continued_from_prev_page" in refusal:
            record["continued_from_prev_page"] = refusal["continued_from_prev_page"]
        items.append(record)
    for page_number in uncertain:
        items.append({
            "page": page_number, "role": "bibliography",
            "category": "bibliography_ambiguous",
            "rect": list(source[page_number - 1].rect),
            "reasons": ["ambiguous bibliography boundary"],
            "adjacent_captions": [],
            "suggested_action": "inspect_bibliography_boundary",
        })
    return items


def _split_candidates(low, high):
    """Build exact split coordinates strictly inside (low, high), preferring integer coordinates first."""
    gap = high - low
    if gap <= 0.02:
        return []
    ints = [float(y) for y in range(math.ceil(low + 0.01), math.floor(high - 0.01) + 1) if low < y < high]
    fracs = []
    for ratio in (0.5, 0.75, 0.25):
        val = round(low + ratio * gap, 2)
        if low < val < high and val not in ints and val not in fracs:
            fracs.append(val)
    tenth = round(high, 1)
    if low < tenth < high and tenth not in ints and tenth not in fracs:
        fracs.append(tenth)
    return ints + fracs


def tight_caption_isolation(source, working, page, current, reader, role, bounds, external, page_caps, plans_n):
    """Bidirectional precise boundary split for regions tightly adjacent to a proven native caption."""
    if role not in ("table", "figure"):
        return None
    same_caps = [c for c in page_caps if c["role"] == role]
    above_caps = [
        c for c in same_caps
        if c["rect"].y0 < bounds.y0 and -6.0 <= bounds.y0 - c["rect"].y1 <= 4.0 and c["rect"].y1 <= bounds.y1
        and _overlap_ratio_1d(c["rect"].x0, c["rect"].x1, bounds.x0, bounds.x1) >= 0.35
    ]
    below_caps = [
        c for c in same_caps
        if c["rect"].y1 > bounds.y1 and -6.0 <= c["rect"].y0 - bounds.y1 <= 4.0 and c["rect"].y0 >= bounds.y0
        and _overlap_ratio_1d(c["rect"].x0, c["rect"].x1, bounds.x0, bounds.x1) >= 0.35
    ]
    if not above_caps and not below_caps:
        return None
    above_cap = max(above_caps, key=lambda c: c["rect"].y1) if above_caps else None
    below_cap = min(below_caps, key=lambda c: c["rect"].y0) if below_caps else None
    tight_caps = [c for c in (above_cap, below_cap) if c is not None]
    tight_rects = [c["rect"] for c in tight_caps]
    all_cap_rects = [c["rect"] for c in page_caps]

    # Measure exact region ink (glyphs + local non-text drawings), excluding native caption ink.
    region_glyphs = [v for _, v in occurrences(page, padded(bounds, 2.0))
                     if not any(pdf.Point(v[:2]) in cr for cr in all_cap_rects)]
    envelope = padded(bounds, 12.0) & page.rect
    region_drawings = [
        r for _, r in _bboxlog_nontext(page)
        if r.intersects(bounds) and envelope.contains(r)
        and r.width <= bounds.width + 24.0 and r.height <= bounds.height + 24.0
        and not any(padded(cr, 1.5).contains(r) for cr in tight_rects)
    ]
    if not region_glyphs and not region_drawings:
        return None
    ink = None
    for v in region_glyphs:
        r = pdf.Rect(v[3], v[4], v[5], v[6])
        ink = pdf.Rect(r) if ink is None else (ink | r)
    for r in region_drawings:
        ink = pdf.Rect(r) if ink is None else (ink | r)
    ink &= page.rect
    if ink.is_empty:
        return None

    above_gap = below_gap = None
    y0_candidates = []
    y1_candidates = []
    if above_cap is not None:
        cg = occurrences(page, above_cap["rect"])
        if not cg:
            return None
        cap_ink_y1 = max(v[6] for _, v in cg)
        above_gap = ink.y0 - cap_ink_y1
        if not 0.02 < above_gap <= 4.0:
            return None
        rect_cands = _split_candidates(above_cap["rect"].y1, ink.y0) if above_cap["rect"].y1 < ink.y0 else []
        y0_candidates = list(dict.fromkeys(rect_cands + _split_candidates(cap_ink_y1, ink.y0)))
    if below_cap is not None:
        cg = occurrences(page, below_cap["rect"])
        if not cg:
            return None
        cap_ink_y0 = min(v[4] for _, v in cg)
        below_gap = cap_ink_y0 - ink.y1
        if not 0.02 < below_gap <= 4.0:
            return None
        rect_cands = _split_candidates(ink.y1, below_cap["rect"].y0) if ink.y1 < below_cap["rect"].y0 else []
        y1_candidates = list(dict.fromkeys(rect_cands + _split_candidates(ink.y1, cap_ink_y0)))

    forms = ["/" + name for _, name, parent, _ in page.get_xobjects() if parent == 0] if role == "figure" else []
    non_tight_external = [c for c in external if not any(c.intersects(tr) for tr in tight_rects)]

    for margin in (1.5, 0.5, 2.0):
        x0 = max(0.0, float(math.floor(ink.x0 - margin)))
        x1 = min(page.rect.width, float(math.ceil(ink.x1 + margin)))
        y0s = y0_candidates if above_cap is not None else [max(0.0, float(math.floor(ink.y0 - margin)))]
        y1s = y1_candidates if below_cap is not None else [min(page.rect.height, float(math.ceil(ink.y1 + margin)))]
        for y0 in y0s:
            for y1 in y1s:
                box = pdf.Rect(x0, y0, x1, y1) & page.rect
                if box.is_empty or not page.rect.contains(box):
                    continue
                if any(box.intersects(old) for _, old, _ in plans_n):
                    continue
                if any((box & c).get_area() > 0.03 * c.get_area() for c in non_tight_external):
                    continue
                if any(occurrences(page, box & cr) for cr in all_cap_rects if box.intersects(cr)):
                    continue
                if not complete_reviewed_table(page, bounds, box):
                    continue
                staged = current if plans_n else None
                carrier, cut, _ = safely_isolate(source, page, box, forms, reader, staged=staged)
                if carrier is None and plans_n:
                    carrier, cut, _ = safely_isolate(working, current, box, [], reader)
                if carrier is None or cut is None:
                    continue
                # Path A (preferred): exact 1x/2x/3x isolation without shared scanline.
                proof = verify_isolation(page, current, box, carrier, cut)
                if proof is not None and proof["glyph_count"] and proof["pixel_checks_exact"]:
                    boundary = caption_partition(page, current, box, tight_rects, carrier, cut, proof)
                    if boundary:
                        proof["caption_boundary"] = boundary
                        return box, carrier, cut, proof, "automatic_caption_boundary"
                # Path B: strictly single-edge non-integer shared 1x scanline with exact 2x/3x + 1x recomposition.
                shared_spec = None
                if above_cap is not None and below_cap is None and box.y0 != int(box.y0) and above_gap <= 2.5:
                    shared_spec = ("top", above_cap["rect"], above_gap)
                elif below_cap is not None and above_cap is None and box.y1 != int(box.y1) and below_gap <= 2.5:
                    shared_spec = ("bottom", below_cap["rect"], below_gap)
                if shared_spec is not None:
                    edge, cap_rect, gap_pt = shared_spec
                    proof = verify_shared_scanline_isolation(
                        page, current, box, carrier, cut,
                        edge=edge, caption_rect=cap_rect, gap_pt=gap_pt,
                    )
                    if proof is not None:
                        boundary = caption_partition(page, current, box, tight_rects, carrier, cut, proof)
                        if boundary:
                            proof["caption_boundary"] = boundary
                            return box, carrier, cut, proof, "automatic_tight_caption_boundary"
    return None


def apply_bound_regions(source, working, reader, plans, refusals, captions, regions, evidence):
    """Resolve explicitly reviewed failures without changing automatic protection."""
    for item in regions:
        page_number, role = item["page"], item["role"]
        if page_number > len(source):
            raise ValueError("Bound region page is outside the original PDF")
        if role == "figure" and ("caption_sha256" in item or item.get("captionless")):
            apply_reviewed_figure(source, working, reader, plans, refusals, captions, item, evidence)
            continue
        if role == "table" and ("caption_sha256" in item or item.get("captionless")):
            apply_reviewed_table(source, working, reader, plans, refusals, captions, item, evidence)
            continue
        matches = [row for row in refusals if row["page"] == page_number and row["role"] == role
                   and row["rect"] == item["detected_rect"]]
        if len(matches) != 1:
            raise ValueError("Bound region must identify exactly one current isolation refusal")
        (refusal,) = matches
        box = pdf.Rect(item["rect"])
        detected = pdf.Rect(refusal["rect"])
        original, current = source[page_number - 1], working[page_number - 1]
        touching = [pdf.Rect(c) for c in captions[page_number] if box.intersects(pdf.Rect(c))]
        if (box.is_empty or not original.rect.contains(box)
                or (box & detected).get_area() < .9 * box.get_area()
                or (touching and role not in ("figure", "table"))
                or any(box.intersects(old) for _, old, _ in plans.get(page_number, ()))):
            raise ValueError("Bound region overlaps protected or caption paint, or its boundary is unproved")
        if touching and any(occurrences(original, box & c) for c in touching):
            raise ValueError("Bound region overlaps caption paint")
        if role == "figure" and not covers_detected_paint(original, detected, box):
            raise ValueError("Bound region leaves original figure paint unprotected")
        if role == "table" and not complete_reviewed_table(original, detected, box):
            raise ValueError("Bound region leaves original table paint unprotected")
        text = original.get_text(clip=box)
        if not text.strip() or sha256(text.encode("utf-8")).hexdigest() != item["text_sha256"]:
            raise ValueError("Bound region text differs from the reviewed original")

        carrier, cut, reason = safely_isolate(source, original, box, [], reader, staged=current)
        origin = "original_pdf"
        if carrier is None and plans.get(page_number):
            # Retry on the already certified, physically cleared page.
            # Verify the resulting carrier against the original below.
            carrier, cut, reason = safely_isolate(working, current, box, [], reader)
            origin = "previously_cleared_page"
        if carrier is None or cut is None:
            raise ValueError(f"Bound region failed original protection on page {page_number}: {reason}")
        proof = verify_isolation(original, current, box, carrier, cut)
        if proof is None and touching:
            # Allow certified single-edge 1x shared scanline only when uniquely adjacent to one native caption.
            native_touch = [(r, t) for r, t in original_captions(original) if any(r.intersects(c) for c in touching)]
            if len(native_touch) == 1:
                cap_rect = native_touch[0][0]
                cg = occurrences(original, cap_rect)
                if cg:
                    edge = gap_pt = None
                    if cap_rect.y0 < box.y0 and box.y0 != int(box.y0):
                        edge, gap_pt = "top", box.y0 - max(v[6] for _, v in cg)
                    elif cap_rect.y1 > box.y1 and box.y1 != int(box.y1):
                        edge, gap_pt = "bottom", min(v[4] for _, v in cg) - box.y1
                    if edge is not None and 0 < gap_pt <= 2.5:
                        proof = verify_shared_scanline_isolation(
                            original, current, box, carrier, cut,
                            edge=edge, caption_rect=cap_rect, gap_pt=gap_pt,
                        )
        if not proof or not proof["glyph_count"]:
            raise ValueError("Bound region changes original text, glyphs or adjacent paint")
        if touching:
            boundary = caption_partition(original, current, box, touching, carrier, cut, proof)
            if not boundary:
                raise ValueError("Bound region overlaps caption paint or cannot prove caption separation")
            proof["caption_boundary"] = boundary
        evidence.append({**item, "method": "reviewed_manifest", "carrier_origin": origin, **proof})
        replace_page(working, page_number - 1, cut)
        plans.setdefault(page_number, []).append((role, box, carrier))
        refusals.remove(refusal)


def apply_reviewed_figure(source, working, reader, plans, refusals, captions, item, evidence):
    """Recover a missed figure with its native caption or verified captionless image witness."""
    n = item["page"]
    original, current = source[n-1], working[n-1]
    box = pdf.Rect(item["rect"])
    if (not original.rect.contains(box)
            or any(box.intersects(old) for _,old,_ in plans.get(n,()))
            or any(box.intersects(pdf.Rect(other)) for other in captions.get(n,()))):
        raise ValueError("Reviewed figure has no separate native caption or intersects another region")
    bounds = text = None
    if not item.get("captionless"):
        anchors = [(r,t) for r,t in original_captions(original)
                   if re.match(r"(?i)^\s*Fig",t) and sha256(t.encode()).hexdigest()==item["caption_sha256"]]
        if len(anchors) != 1:
            raise ValueError("Reviewed figure has no separate native caption or intersects another region")
        bounds, text = anchors[0]
        overlap = min(bounds.x1,box.x1)-max(bounds.x0,box.x0)
        gap_below = bounds.y0 - box.y1
        gap_above = box.y0 - bounds.y1
        if not ((0 < gap_below <= 36 or 0 < gap_above <= 36) and overlap >= .75*min(box.width,bounds.width)):
            raise ValueError("Reviewed figure geometry, paint or native labels changed")
    drawing = [(kind,pdf.Rect(rect)) for kind,rect in original.get_bboxlog()
               if not kind.endswith("-text") and box.intersects(pdf.Rect(rect))]
    native = original.get_text(clip=box)
    if (not any(kind=="fill-image" for kind,_ in drawing)
            or any(not box.contains(rect) for _,rect in drawing)
            or sha256(native.encode()).hexdigest()!=item["text_sha256"]
            or not set(item["wire"]) <= set(native.splitlines())):
        raise ValueError("Reviewed figure geometry, paint or native labels changed")
    carrier, cut, _ = safely_isolate(source, original, box, [], reader, staged=current)
    proof = verify_isolation(original,current,box,carrier,cut) if carrier is not None else None
    need_glyphs = bool(item["wire"]) or not item.get("captionless")
    if not proof or (need_glyphs and not proof["glyph_count"]) or not proof["pixel_checks_exact"]:
        raise ValueError("Reviewed figure could not be separated without changing paint or glyphs")
    replace_page(working,n-1,cut)
    plans.setdefault(n,[]).append(("figure",box,carrier))
    _clear_resolved_completeness_refusals(refusals, n, "figure", box, bounds, item.get("caption_sha256"))
    record = {**item, **proof, "method": "reviewed_native_figure",
              "images": sum(kind == "fill-image" for kind, _ in drawing)}
    if bounds is not None:
        record["caption_rect"] = list(bounds)
        record["native_caption"] = text
    evidence.append(record)


def apply_reviewed_table(source, working, reader, plans, refusals, captions, item, evidence):
    """Recover a missed table with its native caption or verified structural table witness."""
    n = item["page"]
    original, current = source[n - 1], working[n - 1]
    box = pdf.Rect(item["rect"])
    if (not original.rect.contains(box)
            or any(box.intersects(old) for _, old, _ in plans.get(n, ()))
            or any(box.intersects(pdf.Rect(other)) for other in captions.get(n, ()))):
        raise ValueError("Reviewed table has no separate native caption or intersects another region")
    bounds = text = None
    if not item.get("captionless"):
        anchors = [(r, t) for r, t in original_captions(original)
                   if re.match(r"(?i)^\s*Table", t) and sha256(t.encode()).hexdigest() == item["caption_sha256"]]
        if len(anchors) != 1:
            raise ValueError("Reviewed table has no separate native caption or intersects another region")
        bounds, text = anchors[0]
        overlap = min(bounds.x1, box.x1) - max(bounds.x0, box.x0)
        gap_below = bounds.y0 - box.y1
        gap_above = box.y0 - bounds.y1
        if not ((0 < gap_below <= 36 or 0 < gap_above <= 36) and overlap >= .75 * min(box.width, bounds.width)):
            raise ValueError("Reviewed table geometry, paint or native labels changed")
    drawing = [(kind, pdf.Rect(rect)) for kind, rect in original.get_bboxlog()
               if not kind.endswith("-text") and box.intersects(pdf.Rect(rect))]
    native = original.get_text(clip=box)
    if (any(not box.contains(rect) for _, rect in drawing)
            or not native.strip()
            or sha256(native.encode()).hexdigest() != item["text_sha256"]
            or not set(item["wire"]) <= set(native.splitlines())):
        raise ValueError("Reviewed table geometry, paint or native labels changed")
    if item.get("captionless"):
        h_rules = [r for k, r in drawing if k in ("stroke-path", "fill-path")
                   and r.height <= 3.0 and r.width >= 0.45 * box.width]
        if len(_distinct_y_levels(h_rules)) < 2 and _tabular_row_count(original, box) < 2:
            raise ValueError("Reviewed captionless table lacks verified tabular structure")
    carrier, cut, _ = safely_isolate(source, original, box, [], reader, staged=current)
    proof = verify_isolation(original, current, box, carrier, cut) if carrier is not None else None
    if not proof or not proof["glyph_count"] or not proof["pixel_checks_exact"]:
        raise ValueError("Reviewed table could not be separated without changing paint or glyphs")
    replace_page(working, n - 1, cut)
    plans.setdefault(n, []).append(("table", box, carrier))
    _clear_resolved_completeness_refusals(refusals, n, "table", box, bounds, item.get("caption_sha256"))
    record = {**item, **proof, "method": "reviewed_native_table",
              "rules": sum(kind in ("stroke-path", "fill-path") for kind, _ in drawing)}
    if bounds is not None:
        record["caption_rect"] = list(bounds)
        record["native_caption"] = text
    evidence.append(record)


def _cascade_isolation(original, working, reader, bounds, allowed, external):
    current = working[original.number]
    for margin in (1.5, .5, 2.5, 0):
        box = pdf.Rect(padded(bounds, margin).irect) & original.rect
        if not allowed(box) or any(box.intersects(c) for c in external):
            continue
        carrier, cut, _ = safely_isolate(working, current, box, [], reader)
        if carrier is not None and (proof := verify_isolation(original, current, box, carrier, cut)):
            return box, carrier, cut, proof
    return None


def safe_original_page(path, page, *, split=None):
    # Staged carrier pages never transport annotations. The original link
    # inventory remains authoritative and both output sides are rechecked.
    from paperbridge.link_objects import read_links, LinkError
    try:
        if (page.rotation or page.rect != page.mediabox or page.cropbox != page.mediabox
                or any(kind != pdf.PDF_ANNOT_LINK for _,kind,_ in page.annot_xrefs())):
            return False
        _, links, rejected = read_links(path)
        local = [link for link in links if link.page==page.number]
        if (any(row["page"]==page.number for row in rejected)
                or len(local)!=len(page.get_links()) or len(local)!=len(page.annot_xrefs())):
            return False
        if not local:
            if split:
                split[-1].update(source_links=0, associated_links=[])
            return True
        # Replay click geometry and destinations on the original content, before
        # translated prose requires its own independent citation mapping.
        from paperbridge.link_restoration import plan_links
        with pdf.open(path) as scratch:
            if split:
                box, carrier, cut, witness = split
                with pdf.open(stream=cut,filetype="pdf") as cleared, pdf.open(stream=carrier,filetype="pdf") as native:
                    before = [g for g in occurrences(page) if pdf.Point(g[1][:2]) not in box]
                    touched = [box] + [pdf.Rect(x[3:]) | pdf.Rect(y[3:])
                        for (_,x),(_,y) in zip(before,occurrences(cleared[0]),strict=True) if x[:2]!=y[:2]]
                    witness.update(source_links=len(local), associated_links=[
                        list(link.object) for link in local if any(r.intersects(link.rect) for r in touched)])
                    cleared[0].show_pdf_page(page.rect,native,0)
                    replace_page(scratch,page.number,cleared.tobytes())
            rows, skipped = plan_links(path,scratch,{},range(1,len(scratch)+1),("mono",))
            return (not any(r["page"]==page.number for r in skipped)
                    and sum(r.source.page==page.number for r in rows)==len(local))
    except (ValueError, RuntimeError, LinkError, IndexError, KeyError, TypeError):
        return False


def retain_unresolved(path, source, working, plans, whole, refusals, evidence, retained):
    """After all region recoveries, keep certified original pages out of collection."""
    pages = sorted({r["page"] for r in refusals})
    if (not pages or len(set(whole).union(pages)) >= len(source)
            or any(not 1<=n<=len(source) or n in whole or not safe_original_page(path,source[n-1]) for n in pages)):
        return
    for n in pages:
        page = source[n-1]
        # Use the untouched source during restoration. Never offer even local
        # title/credit lines or already isolated carriers from this page.
        with pdf.open() as blank:
            blank.new_page(width=page.rect.width,height=page.rect.height)
            replace_page(working,n-1,blank.tobytes())
        plans.pop(n,None)
        if evidence is not None:
            evidence[:] = [e for e in evidence if e["page"]!=n]
        retained.append({"page":n,"reason":"unresolved_protection",
                         "refusals":[r for r in refusals if r["page"]==n]})
    refusals.clear()


def prepare(source_path, target, model, *, bound_regions=(), region_evidence=None, diagnostics=None, retained=None):
    if model is None and visual_boxes is _DEFAULT_VISUAL_BOXES:
        raise ValueError("Layout detection model is unavailable")
    # Bind detection, verification and native Form replay to one immutable PDF.
    # A detector's 1.5x render can affect later image sampling on that handle.
    data = Path(source_path).read_bytes()
    reader = PdfReader(BytesIO(data))
    plans, refusals, captions, caption_map={},[],{},{}
    failed_structural = []
    with pdf.open(stream=data, filetype="pdf") as detection, \
            pdf.open(stream=data, filetype="pdf") as source, pdf.open() as working:
        mixed, whole, appendix, uncertain=bibliography(detection)
        working.insert_pdf(source,links=False,annots=False)
        for page in detection:
            n=page.number+1
            if n in whole:
                continue
            if (visual_boxes is _DEFAULT_VISUAL_BOXES
                    and subthreshold_visual_boxes is _DEFAULT_SUBTHRESHOLD_BOXES
                    and model is not None):
                raw_detected = visual_detections(page, model, min_conf=SUBTHRESHOLD_MIN_CONFIDENCE)
                detected = [(label, rect) for label, conf, rect in raw_detected if conf >= HIGH_CONFIDENCE]
                subthreshold = [(label, conf, rect) for label, conf, rect in raw_detected
                                if conf < HIGH_CONFIDENCE and label in ("figure", "table")]
            else:
                detected = visual_boxes(page, model)
                subthreshold = (subthreshold_visual_boxes(page, model)
                                if subthreshold_visual_boxes is not _DEFAULT_SUBTHRESHOLD_BOXES else [])
            mixed_footer = n in mixed and any(pagination_footer(block.get("lines", []), page, len(source))
                                             for block in page.get_text("dict")["blocks"])
            page_caps = caption_records(page)
            caption_map[n] = page_caps
            external=[r for role,r in detected if role.endswith("_caption")]
            external.extend(c["rect"] for c in page_caps if c["role"] in ("figure", "table"))
            code, code_captions = listings(page)
            external.extend(code_captions)
            captions[n]=[list(r) for r in external]
            areas=[(role,r) for role,r in detected if role in ("figure","table")]
            areas.extend(("bibliography",r) for r in mixed.get(n,[]))
            areas.extend(("listing",r) for r in code)
            detected_page = page
            page = source[detected_page.number]
            pending = []
            proof_failure = "boundary failed original glyph and paint checks"
            for role,bounds in areas:
                forms = ["/"+name for _,name,parent,_ in page.get_xobjects() if parent==0] if role=="figure" else []
                frames=[pdf.Rect(d["rect"]) for d in detected_page.get_drawings(extended=True)
                        if d["type"]=="group" and d["level"]==1
                        and (d["rect"]&bounds).get_area() >= .85*d["rect"].get_area()
                        and d["rect"].get_area()>=.65*bounds.get_area()] if role=="figure" else []
                if len(frames)==1:
                    bounds=frames[0]
                reasons = []
                for margin in (1.5,.5,2.5,0):
                    box=padded(bounds,margin).irect
                    box=pdf.Rect(box)&page.rect
                    above=[c.y1 for c in external if c.y0<bounds.y0 and abs(c.y1-bounds.y0)<=2
                           and min(c.x1,box.x1)-max(c.x0,box.x0)>.5*box.width]
                    if above:
                        box.y0=max(box.y0, int(max(above)) + (0 if margin <= .5 else 1))
                    if any((box & c).get_area() > .03*c.get_area() for c in external):
                        reasons.append("caption overlap")
                        continue
                    if any(box.intersects(old_box) for _,old_box,_ in plans.get(n,[])):
                        reasons.append("protected region overlap")
                        continue
                    staged = working[page.number] if plans.get(n) else None
                    native,replacement,error=safely_isolate(source,page,box,forms,reader,staged=staged)
                    if native is not None:
                        proof = verify_isolation(page, staged if staged is not None else page,
                                                 box, native, replacement,
                                                 allow_rounding=role in ("table","figure") and staged is None)
                        if proof and proof.get("rendering_witness"):
                            if not safe_original_page(source_path, page, split=(
                                    box, native, replacement, proof["rendering_witness"])):
                                proof = None
                        if proof is None:
                            reasons.append(proof_failure)
                            continue
                        plans.setdefault(n,[]).append((role,box,native))
                        replace_page(working, page.number, replacement)
                        if region_evidence is not None:
                            region_evidence.append({"page": n, "role": role, "rect": list(box),
                                                    "method": ("automatic_bibliography_boundary"
                                                               if role == "bibliography" and mixed_footer
                                                               else "automatic_isolation"), **proof})
                        break
                    reasons.append(error)
                else:
                    pending.append({"page":n,"role":role,"rect":list(bounds),"reasons":sorted(set(reasons))})
            def allowed(box):
                return (page.rect.contains(box)
                        and not any(box.intersects(old) for _, old, _ in plans.get(n, ())))

            def accept_recovery(item, recovered, method):
                box, carrier, cut, proof = recovered
                replace_page(working, page.number, cut)
                plans.setdefault(n, []).append((item["role"], box, carrier))
                if region_evidence is not None:
                    region_evidence.append({**item, "detected_rect": item["rect"], "rect": list(box),
                                            "method": method, **proof})

            deferred = []
            for item in pending:
                bounds = pdf.Rect(item["rect"])
                current = working[page.number] if plans.get(n) else page
                recovered = None
                method = "automatic_cascade"
                if current is not page:
                    recovered = _cascade_isolation(page, working, reader, bounds, allowed, external)
                if recovered is None and item["role"] == "figure":
                    try:
                        recovered = form_isolation(page, current, reader, bounds, allowed, external)
                    except (KeyError, ValueError, TypeError, IndexError):
                        recovered = None  # unsupported or ambiguous native Form state
                    method = "automatic_native_form"
                if recovered is None and item["role"] in ("table", "figure"):
                    tight = tight_caption_isolation(
                        source, working, page, current, reader, item["role"], bounds,
                        external, page_caps, plans.get(n, ()),
                    )
                    if tight is not None:
                        box, carrier, cut, proof, method = tight
                        recovered = box, carrier, cut, proof
                if recovered is None:
                    refusals.append(item)
                    if item["role"] in ("table", "figure") and proof_failure in item["reasons"]:
                        deferred.append(item)
                    continue
                accept_recovery(item, recovered, method)
            # Attempt corroborated sub-threshold recovery (highest confidence first).
            before_recovery = len(plans.get(n, ()))
            prev_tables = _previous_page_bottom_tables(plans, n, source)
            for role, conf, raw_rect in sorted(subthreshold, key=lambda row: row[1], reverse=True):
                protected_boxes = [box for _, box, _ in plans.get(n, ())]
                refused_boxes = [pdf.Rect(row["rect"]) for row in refusals if row["page"] == n]
                if _is_covered(raw_rect, protected_boxes + refused_boxes, threshold=0.5):
                    continue
                current = working[page.number] if plans.get(n) else page
                witness_page = detected_page if current is page else current
                witnesses = candidate_witnesses(detected_page, witness_page, role, conf, raw_rect, page_caps,
                                                prev_tables, protected_boxes)
                if not witnesses:
                    continue
                adj_caps = [c for c in page_caps if c["role"] == role and _caption_near_region(c["rect"], raw_rect)]
                has_structural = any(w in STRUCTURAL_WITNESSES for w in witnesses)
                prose_like = (not any(w in ("embedded_images", "table_rules") for w in witnesses)
                              and _looks_like_prose_paragraph(witness_page, raw_rect))
                if not has_structural or prose_like:
                    if (any(w in ("caption_anchored", "shared_caption_panel", "continued_from_prev_page")
                            for w in witnesses) or conf >= 0.45):
                        fail_reasons = []
                        if not has_structural:
                            fail_reasons.append("subthreshold candidate lacks structural witness")
                        if prose_like:
                            fail_reasons.append("subthreshold candidate matches running body prose")
                        ref_entry = {
                            "page": n, "role": role, "rect": list(raw_rect),
                            "confidence": round(conf, 4), "witnesses": witnesses,
                            "reasons": fail_reasons,
                            "kind": "subthreshold_recovery_failed",
                        }
                        if len(adj_caps) == 1:
                            ref_entry["caption_rect"] = list(adj_caps[0]["rect"])
                            ref_entry["caption_text"] = " ".join(adj_caps[0]["text"].split())[:120]
                            ref_entry["caption_sha256"] = sha256(adj_caps[0]["text"].encode("utf-8")).hexdigest()
                        refusals.append(ref_entry)
                    continue
                snapped = _snap_candidate_to_nontext(detected_page, raw_rect, external)
                bases = [snapped] if snapped == raw_rect else [snapped, raw_rect]
                forms = ["/" + name for _, name, parent, _ in page.get_xobjects() if parent == 0] if role == "figure" else []
                reasons = []
                recovered = None
                for base in bases:
                    for margin in (1.5, .5, 2.5, 0):
                        box = pdf.Rect(padded(base, margin).irect) & page.rect
                        above = [c.y1 for c in external if c.y0 < base.y0 and abs(c.y1 - base.y0) <= 2
                                 and min(c.x1, box.x1) - max(c.x0, box.x0) > .5 * box.width]
                        if above:
                            box.y0 = max(box.y0, int(max(above)) + (0 if margin <= .5 else 1))
                        if any((box & c).get_area() > .03 * c.get_area() for c in external):
                            reasons.append("caption overlap")
                            continue
                        if any(occurrences(page, box & c) for c in external if box.intersects(c)):
                            reasons.append("caption overlap")
                            continue
                        if any(box.intersects(old_box) for _, old_box, _ in plans.get(n, ())):
                            reasons.append("protected region overlap")
                            continue
                        if not _nontext_contained(detected_page, box):
                            reasons.append("subthreshold candidate leaves intersecting paint outside box")
                            continue
                        staged = working[page.number] if plans.get(n) else None
                        carrier, cut, error = safely_isolate(source, page, box, forms, reader, staged=staged)
                        if carrier is None:
                            reasons.append(error)
                            continue
                        proof = verify_isolation(page, current, box, carrier, cut)
                        if proof is None or not proof["pixel_checks_exact"]:
                            reasons.append("subthreshold candidate failed exact 1x/2x/3x isolation proof")
                            continue
                        recovered = box, carrier, cut, proof
                        break
                    if recovered is not None:
                        break
                if recovered is None and role == "figure":
                    def sub_allowed(box):
                        return (page.rect.contains(box)
                                and not any(box.intersects(old) for _, old, _ in plans.get(n, ())))
                    try:
                        recovered = form_isolation(page, current, reader, snapped, sub_allowed, external)
                    except (KeyError, ValueError, TypeError, IndexError):
                        recovered = None
                if recovered is not None:
                    box, carrier, cut, proof = recovered
                    replace_page(working, page.number, cut)
                    plans.setdefault(n, []).append((role, box, carrier))
                    if region_evidence is not None:
                        region_evidence.append({
                            "page": n, "role": role, "detected_rect": list(raw_rect),
                            "rect": list(box), "confidence": round(conf, 4),
                            "witnesses": witnesses, "method": "subthreshold_visual_recovery", **proof,
                        })
                elif (any(w in ("caption_anchored", "shared_caption_panel", "continued_from_prev_page")
                          for w in witnesses) or conf >= 0.45):
                    ref_entry = {
                        "page": n, "role": role, "rect": list(snapped),
                        "confidence": round(conf, 4), "witnesses": witnesses,
                        "reasons": sorted(set(reasons or ["subthreshold visual candidate could not be safely isolated"])),
                        "kind": "subthreshold_recovery_failed",
                    }
                    failed_structural.append((ref_entry, raw_rect))
                    if len(adj_caps) == 1:
                        ref_entry["caption_rect"] = list(adj_caps[0]["rect"])
                        ref_entry["caption_text"] = " ".join(adj_caps[0]["text"].split())[:120]
                        ref_entry["caption_sha256"] = sha256(adj_caps[0]["text"].encode("utf-8")).hexdigest()
                    refusals.append(ref_entry)
            # Only a newly certified removal changes the exterior comparison.
            if len(plans.get(n, ())) > before_recovery:
                for item in deferred:
                    recovered = _cascade_isolation(page, working, reader, pdf.Rect(item["rect"]), allowed, external)
                    if recovered is not None:
                        accept_recovery(item, recovered, "automatic_cascade")
                        refusals.remove(item)
        local_bound_evidence = []
        if bound_regions:
            apply_bound_regions(source, working, reader, plans, refusals, captions, bound_regions, local_bound_evidence)
            if region_evidence is not None:
                region_evidence.extend(local_bound_evidence)
        reviewed_caption_hashes = set()
        for row in local_bound_evidence:
            if row.get("method") != "reviewed_manifest":
                continue
            rn = row["page"]
            for cb in row.get("caption_boundary", ()):
                if "text_sha256" in cb:
                    reviewed_caption_hashes.add((rn, cb["text_sha256"]))
            det = pdf.Rect(row["detected_rect"])
            overlap_caps = [pdf.Rect(c) for c in captions.get(rn, ()) if det.intersects(pdf.Rect(c))]
            matched_native = [
                cap for cap in caption_map.get(rn, ())
                if any(cap["rect"].intersects(oc) for oc in overlap_caps)
            ]
            if len(matched_native) == 1:
                reviewed_caption_hashes.add((rn, sha256(matched_native[0]["text"].encode("utf-8")).hexdigest()))
        if region_evidence is not None:
            _reconcile_nested(source, working, plans, refusals, failed_structural, captions, region_evidence)
        audit_completeness(source, working, plans, refusals, whole, caption_map,
                           reviewed_caption_hashes=reviewed_caption_hashes)
        if diagnostics is not None:
            diagnostics.extend(build_scope_diagnostics(source, refusals, uncertain, caption_map))
        if region_evidence is not None:
            # Keep pre-existing recovery records and their carrier numbering first.
            region_evidence.sort(key=lambda row: row["method"] == "automatic_isolation")
        if retained is not None and refusals and not bound_regions:
            retain_unresolved(source_path, source, working, plans, whole, refusals,
                              region_evidence, retained)
        working.save(target,garbage=4,deflate=True)
    return plans,whole,appendix,uncertain,refusals,captions


MAX_CAPTION_INTRUSION_PT = 8.0
MAX_CAPTION_SHIFT_PT = 16


def _region_occupied(page, box, shared_edge=None):
    if shared_edge in ("top", "bottom"):
        sl = _edge_slice(shared_edge)
        return (
            bool(occurrences(page, box))
            or paint(page, box, scale=1)[sl].min() != 255
            or any(paint(page, box, scale=s).min() != 255 for s in (2, 3))
        )
    return bool(occurrences(page, box)) or any(
        paint(page, box, scale=s).min() != 255 for s in (1, 2, 3))


def _caption_identity(text, role):
    """Extract canonical (kind, ident) from an original native caption head."""
    norm = unicodedata.normalize("NFKC", text or "").strip()
    if not norm:
        return None
    first = norm.splitlines()[0].strip()
    match = CAPTION_HEAD_DELIM.match(first) or CAPTION_HEAD_STANDALONE.match(first)
    if not match:
        return None
    kind = match.group("kind")
    if _caption_role(kind) != role:
        return None
    return kind, match.group("ident")


def _matches_translated_caption_head(text, role, orig_kind, orig_ident, *, demo_mode=False):
    """Verify the translated caption head matches the original caption's exact role and number."""
    norm = re.sub(r"[\s\x03]+", " ", unicodedata.normalize("NFKC", text or "")).strip()
    if not norm:
        return False
    ident = re.escape(orig_ident)
    extra = r"(?:\s*(?:和|与|及|、|,|&|-|–|—|(?i:and)\b)\s*(?:表|图|(?i:Tables?|Figs?\.?|Figures?))?\s*(?:\d+|[IVX]+|[A-Z]))*"
    note = r"(?:\s*[（(][^）)]{1,24}[）)])?"
    delim = r"(?:\s*[:：.\-—–]|\s*$)"
    if role == "table":
        zh_pat = rf"^表\s*{ident}{extra}{note}{delim}"
        en_pat = rf"^(?i:Tables?)\s*{ident}{extra}{note}{delim}"
    elif role == "figure":
        zh_pat = rf"^图\s*{ident}{extra}{note}{delim}"
        en_pat = rf"^(?i:Figs?\.?|Figures?)\s*{ident}{extra}{note}{delim}"
    else:
        return False
    if re.match(zh_pat, norm) or re.match(en_pat, norm):
        return True
    if demo_mode:
        from service import deterministic

        demo_kind = deterministic(orig_kind).strip()
        if demo_kind and re.match(rf"^{re.escape(demo_kind)}\s*\.?\s*{ident}{extra}{note}{delim}", norm):
            return True
    return False


def _visual_line_fragments(page):
    """Split horizontal text into visual line fragments, separating spans across horizontal gaps >=18pt."""
    spans = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            if line.get("dir") != (1.0, 0.0):
                continue
            for sp in line.get("spans", ()):
                txt = sp.get("text", "")
                if not txt.strip():
                    continue
                r = pdf.Rect(sp["bbox"])
                if r.is_empty or r.width <= 0 or r.height <= 0:
                    continue
                spans.append((r, txt, float(sp["size"])))
    spans.sort(key=lambda item: (round((item[0].y0 + item[0].y1) / 2, 1), item[0].x0))
    baselines = []
    for r, txt, sz in spans:
        ymid = (r.y0 + r.y1) / 2
        placed = False
        for grp in baselines:
            gr = grp["rect"]
            gymid = (gr.y0 + gr.y1) / 2
            vov = max(0.0, min(r.y1, gr.y1) - max(r.y0, gr.y0))
            if (abs(ymid - gymid) <= 0.45 * max(r.height, gr.height)
                    or vov >= 0.50 * min(max(r.height, 1.0), max(gr.height, 1.0))):
                grp["spans"].append((r, txt, sz))
                grp["rect"] |= r
                placed = True
                break
        if not placed:
            baselines.append({"rect": pdf.Rect(r), "spans": [(r, txt, sz)]})
    fragments = []
    for grp in baselines:
        ordered = sorted(grp["spans"], key=lambda item: item[0].x0)
        cur = [ordered[0]]
        cur_rect = pdf.Rect(ordered[0][0])
        for item in ordered[1:]:
            if item[0].x0 - cur_rect.x1 >= 18.0:
                sizes = sorted(s[2] for s in cur)
                fragments.append({
                    "rect": cur_rect,
                    "text": " ".join("".join(s[1] for s in cur).replace("\x03", " ").split()),
                    "line_height": max(1.0, cur_rect.height),
                    "size": sizes[len(sizes) // 2],
                    "span_rects": [s[0] for s in cur],
                })
                cur = [item]
                cur_rect = pdf.Rect(item[0])
            else:
                cur.append(item)
                cur_rect |= item[0]
        sizes = sorted(s[2] for s in cur)
        fragments.append({
            "rect": cur_rect,
            "text": " ".join("".join(s[1] for s in cur).replace("\x03", " ").split()),
            "line_height": max(1.0, cur_rect.height),
            "size": sizes[len(sizes) // 2],
            "span_rects": [s[0] for s in cur],
        })
    fragments.sort(key=lambda item: (item["rect"].y0, item["rect"].x0))
    return fragments


def _glyph_multiset(items):
    return Counter((key, tuple(round(float(v), 3) for v in vals)) for key, vals in items)


def _carrier_is_pure_text(carrier_doc, src_box):
    """Prove an isolated caption carrier contains zero vector paths, images, or non-text paint."""
    cpage = carrier_doc[0]
    if any(not kind.endswith("-text") for kind, _ in cpage.get_bboxlog()):
        return False
    with pdf.open() as scratch:
        scratch.insert_pdf(carrier_doc, from_page=0, to_page=0, links=False, annots=False)
        erase(scratch[0], src_box, images=0, graphics=0)
        return all(paint(scratch[0], src_box, scale=s).min() == 255 for s in (1, 2, 3))


def _outside_multi(page, rects, *, scale=2):
    image = paint(page, scale=scale).copy()
    for rect in rects:
        x0, y0, x1, y1 = ((rect & page.rect) * scale).irect
        image[y0:y1, x0:x1] = 255
    return image


def _clear_intruding_caption(output, page_index, orig_page, role, box, page_plans, shared_edge, *,
                             demo_mode=False, rejections=None):
    """Bidirectional minimum-displacement clearance moving strictly proved caption-only glyphs."""
    def reject(side_label, reason):
        if rejections is not None:
            rejections.append({"page": page_index + 1, "role": role, "side": side_label, "reason": reason})

    if role not in ("table", "figure"):
        return None
    page = output[page_index]
    orig_caps = [c for c in caption_records(orig_page) if c["role"] == role]
    candidates = []
    for cap in orig_caps:
        ident = _caption_identity(cap["text"], role)
        if ident is None:
            continue
        cr = cap["rect"]
        if _overlap_ratio_1d(cr.x0, cr.x1, box.x0, box.x1) < 0.35:
            continue
        if any(pdf.Point(v[:2]) in box for _, v in occurrences(orig_page, cr)):
            continue
        if -2.0 <= cr.y0 - box.y1 <= 16.0 and cr.y1 > box.y1:
            candidates.append(("below", cap, ident))
        elif -2.0 <= box.y0 - cr.y1 <= 16.0 and cr.y0 < box.y0:
            candidates.append(("above", cap, ident))
    if not candidates:
        reject(None, "no_adjacent_native_caption")
        return None

    other_protected = [obox for _, obox, _ in page_plans if obox != box]
    vlines = _visual_line_fragments(page)

    for side, orig_cap, (orig_kind, orig_ident) in candidates:
        cr = orig_cap["rect"]
        # Ensure the interior of `box` beyond MAX_CAPTION_INTRUSION_PT from the caption edge is clean.
        if side == "below":
            core = pdf.Rect(box.x0, box.y0, box.x1, max(box.y0 + 1.0, box.y1 - MAX_CAPTION_INTRUSION_PT))
        else:
            core = pdf.Rect(box.x0, min(box.y1 - 1.0, box.y0 + MAX_CAPTION_INTRUSION_PT), box.x1, box.y1)
        if core.height >= 2.0 and (occurrences(page, core) or any(paint(page, core, scale=s).min() != 255 for s in (1, 2, 3))):
            reject(side, "protected_core_occupied")
            continue

        # Seed visual line fragments intersecting `box` AND aligned with `orig_cap["rect"]`.
        seeds = []
        exceeded_limit = False
        for idx, frag in enumerate(vlines):
            br = frag["rect"]
            if not br.intersects(box):
                continue
            if _overlap_ratio_1d(br.x0, br.x1, cr.x0, cr.x1) < 0.35:
                continue
            if br.x0 < min(cr.x0, box.x0) - 8.0 or br.x1 > max(cr.x1, box.x1) + 8.0:
                continue
            if not br.intersects(padded(cr, 1.0)):
                continue
            depth = (box.y1 - br.y0) if side == "below" else (br.y1 - box.y0)
            if depth > MAX_CAPTION_INTRUSION_PT:
                exceeded_limit = True
                continue
            if depth <= 0:
                continue
            if side == "below" and br.y1 > cr.y1 + 12.0:
                continue
            if side == "above" and br.y0 < cr.y0 - 12.0:
                continue
            seeds.append(idx)
        if not seeds:
            reject(side, "intrusion_exceeds_limit" if exceeded_limit else "no_caption_seed_in_intrusion_band")
            continue

        # Expand strictly along the vertical continuation axis within orig_cap's column envelope.
        selected = set(seeds)
        union = pdf.Rect(vlines[seeds[0]]["rect"])
        med_lh = vlines[seeds[0]]["line_height"]
        for idx in seeds[1:]:
            union |= vlines[idx]["rect"]
        col_x0 = min(cr.x0, union.x0) - 6.0
        col_x1 = max(cr.x1, union.x1) + 6.0
        found_above_head = (
            side == "above"
            and any(_matches_translated_caption_head(vlines[i]["text"], role, orig_kind, orig_ident, demo_mode=demo_mode)
                    for i in selected)
        )
        changed = True
        while changed and not found_above_head:
            changed = False
            candidates_exp = range(len(vlines)) if side == "below" else range(len(vlines) - 1, -1, -1)
            for idx in candidates_exp:
                if idx in selected:
                    continue
                frag = vlines[idx]
                br, txt = frag["rect"], frag["text"]
                if br.x0 < col_x0 or br.x1 > col_x1:
                    continue
                if any(br.intersects(obox) for obox in other_protected):
                    continue
                # Never absorb a separate fragment sharing the same row as an already-selected line.
                if any(abs((br.y0 + br.y1) / 2 - (vlines[s]["rect"].y0 + vlines[s]["rect"].y1) / 2)
                       <= 0.45 * min(br.height, vlines[s]["rect"].height) for s in selected):
                    continue
                if side == "below":
                    if _is_caption_head(txt) is not None or re.match(r"^(?:表|图)\s*\d+", txt):
                        continue
                    vgap = br.y0 - union.y1
                    if (-2.5 <= vgap <= max(6.0, 0.7 * med_lh)
                            and br.y0 >= union.y0 + 0.35 * med_lh
                            and br.y1 <= cr.y1 + 6.0):
                        selected.add(idx)
                        union |= br
                        changed = True
                else:
                    vgap = union.y0 - br.y1
                    if (-2.5 <= vgap <= max(6.0, 0.7 * med_lh)
                            and br.y1 <= union.y1 - 0.35 * med_lh
                            and br.y0 >= cr.y0 - 6.0):
                        is_match_head = _matches_translated_caption_head(
                            txt, role, orig_kind, orig_ident, demo_mode=demo_mode
                        )
                        if not is_match_head and (_is_caption_head(txt) is not None or re.match(r"^(?:表|图)\s*\d+", txt)):
                            continue
                        selected.add(idx)
                        union |= br
                        changed = True
                        if is_match_head:
                            found_above_head = True
                            break

        ordered = sorted(selected, key=lambda i: (vlines[i]["rect"].y0, vlines[i]["rect"].x0))
        head_idx = ordered[0]
        head_text = vlines[head_idx]["text"]
        if (not _matches_translated_caption_head(head_text, role, orig_kind, orig_ident, demo_mode=demo_mode)
                or (side == "below" and head_idx not in seeds)):
            reject(side, "caption_identity_mismatch")
            continue

        # Assign exact page glyphs strictly belonging to the selected caption lines.
        pool = occurrences(page, padded(union, 1.0), normalize_fonts=True)
        line_glyphs = {i: [] for i in ordered}
        for occ in pool:
            pt = pdf.Point(occ[1][:2])
            for i in ordered:
                if pt in padded(vlines[i]["rect"], 0.5):
                    line_glyphs[i].append(occ)
                    break
        if any(not line_glyphs[i] for i in ordered):
            reject(side, "empty_caption_line_glyphs")
            continue

        # Build per-line tight boxes (preserving font ascent/descent metrics), merging consecutive lines
        # ONLY when their font/glyph boxes touch vertically.
        line_items = []
        for i in ordered:
            lrect = pdf.Rect(vlines[i]["rect"])
            for _, v in line_glyphs[i]:
                lrect |= pdf.Rect(v[3], v[4], v[5], v[6])
            lrect &= page.rect
            line_items.append((lrect, line_glyphs[i]))
        bands = []
        for lrect, lglyphs in line_items:
            if bands and lrect.y0 - 0.3 <= bands[-1][0].y1 + 0.3:
                bands[-1] = (bands[-1][0] | lrect, bands[-1][1] + lglyphs)
            else:
                bands.append((pdf.Rect(lrect), list(lglyphs)))

        full_rect = pdf.Rect(bands[0][0])
        for brect, _ in bands[1:]:
            full_rect |= brect
        if any(brect.intersects(obox) for brect, _ in bands for obox in other_protected):
            reject(side, "intersects_other_protected_region")
            continue
        intrusion = (box.y1 - full_rect.y0) if side == "below" else (full_rect.y1 - box.y0)
        if not (0 < intrusion <= MAX_CAPTION_INTRUSION_PT):
            reject(side, "intrusion_exceeds_limit")
            continue

        # Isolate each tight caption band with exact glyph-multiset equality and zero non-text paint proof.
        isolated_bands = []
        isolation_fail_reason = None
        with pdf.open() as staged_doc:
            staged_doc.insert_pdf(output, from_page=page_index, to_page=page_index, links=False, annots=False)
            for brect, bglyphs in bands:
                expected_ms = _glyph_multiset(bglyphs)
                band_iso = None
                band_reason = None
                for pad_y in (0.5, 0.25, 0.1):
                    src_box = pdf.Rect(
                        max(page.rect.x0, brect.x0 - 1.0),
                        max(page.rect.y0, brect.y0 - pad_y),
                        min(page.rect.x1, brect.x1 + 1.0),
                        min(page.rect.y1, brect.y1 + pad_y),
                    )
                    if (any(src_box.intersects(obox) for obox in other_protected)
                            or any(src_box.intersects(prev[0]) for prev in isolated_bands)):
                        band_reason = "intersects_other_protected_region"
                        continue
                    box_obs = occurrences(staged_doc[0], src_box, normalize_fonts=True)
                    if _glyph_multiset(box_obs) != expected_ms:
                        band_reason = "foreign_glyphs_in_carrier"
                        continue
                    native, clear, _ = safely_isolate(staged_doc, staged_doc[0], src_box, (), None)
                    if native is None or clear is None:
                        band_reason = "caption_isolation_failed"
                        continue
                    proof = verify_isolation(staged_doc[0], staged_doc[0], src_box, native, clear)
                    if proof is None or proof["glyph_count"] != len(bglyphs) or not proof["pixel_checks_exact"]:
                        band_reason = "caption_isolation_failed"
                        continue
                    with pdf.open(stream=native, filetype="pdf") as cdoc:
                        if not _carrier_is_pure_text(cdoc, src_box):
                            band_reason = "nontext_paint_in_carrier"
                            continue
                        if _glyph_multiset(occurrences(cdoc[0], src_box, normalize_fonts=True)) != expected_ms:
                            band_reason = "foreign_glyphs_in_carrier"
                            continue
                    band_iso = (src_box, native, bglyphs, expected_ms, clear)
                    break
                if band_iso is None:
                    isolation_fail_reason = band_reason or "caption_isolation_failed"
                    break
                src_box, native, bglyphs, expected_ms, clear = band_iso
                replace_page(staged_doc, 0, clear)
                isolated_bands.append((src_box, native, bglyphs, expected_ms))
            if isolation_fail_reason is not None:
                reject(side, isolation_fail_reason)
                continue
            if _region_occupied(staged_doc[0], box, shared_edge):
                reject(side, "box_still_occupied_after_caption_removal")
                continue
            clear_bytes = staged_doc.tobytes(garbage=4, deflate=True)

        sign = 1 if side == "below" else -1
        min_mag = max(1, math.ceil(intrusion))
        max_mag = min(MAX_CAPTION_SHIFT_PT, math.ceil(intrusion) + 4)

        placed_result = None
        for mag in range(min_mag, max_mag + 1):
            dy = sign * mag
            dst_boxes = [src_box + pdf.Rect(0, dy, 0, dy) for src_box, _, _, _ in isolated_bands]
            if any(not page.rect.contains(d) or d.intersects(box) for d in dst_boxes):
                continue
            if any(
                d.intersects(obox) or not ((d * pdf.Matrix(1, 1)).irect & (obox * pdf.Matrix(1, 1)).irect).is_empty
                for d in dst_boxes for obox in other_protected
            ):
                continue
            sweeps = [s | d for (s, _, _, _), d in zip(isolated_bands, dst_boxes, strict=True)]
            with pdf.open(stream=clear_bytes, filetype="pdf") as blank:
                moved = blank[0]
                if any(
                    occurrences(moved, sw) or any(paint(moved, sw, scale=s).min() != 255 for s in (1, 2, 3))
                    for sw in sweeps
                ):
                    continue
                interior_max = [0, 0, 0]
                glyphs_ok = True
                for (src_box, native, bglyphs, _), dst_box in zip(isolated_bands, dst_boxes, strict=True):
                    with pdf.open(stream=native, filetype="pdf") as carrier:
                        moved.show_pdf_page(dst_box, carrier, 0, clip=src_box)
                        for idx_s, s in enumerate((1, 2, 3)):
                            interior_max[idx_s] = max(
                                interior_max[idx_s],
                                delta(paint(carrier[0], src_box, scale=s), paint(moved, dst_box, scale=s)),
                            )
                    shifted_expected = _glyph_multiset([
                        (k, (v[0], v[1] + dy, v[2], v[3], v[4] + dy, v[5], v[6] + dy)) for k, v in bglyphs
                    ])
                    if _glyph_multiset(occurrences(moved, dst_box, normalize_fonts=True)) != shifted_expected:
                        glyphs_ok = False
                        break
                if not glyphs_ok or any(interior_max) or _region_occupied(moved, box, shared_edge):
                    continue
                outside_deltas = [
                    delta(_outside_multi(page, sweeps, scale=s), _outside_multi(moved, sweeps, scale=s))
                    for s in (1, 2, 3)
                ]
                if any(outside_deltas):
                    continue
                moved_bytes = blank.tobytes(garbage=4, deflate=True)
            replace_page(output, page_index, moved_bytes)
            from_union = pdf.Rect(isolated_bands[0][0])
            for s, _, _, _ in isolated_bands[1:]:
                from_union |= s
            to_union = pdf.Rect(dst_boxes[0])
            for d in dst_boxes[1:]:
                to_union |= d
            placed_result = {
                "page": page_index + 1, "role": role, "side": side,
                "caption_ident": orig_ident,
                "band_count": len(isolated_bands),
                "protected_rect": [round(float(v), 2) for v in box],
                "orig_caption_rect": [round(float(v), 2) for v in cr],
                "from": [round(float(v), 2) for v in from_union],
                "to": [round(float(v), 2) for v in to_union],
                "bands": [
                    {"from": [round(float(v), 2) for v in s], "to": [round(float(v), 2) for v in d]}
                    for (s, _, _, _), d in zip(isolated_bands, dst_boxes, strict=True)
                ],
                "dy": dy, "glyph_count": sum(len(g) for _, _, g, _ in isolated_bands),
                "interior_1_2_3": interior_max, "exterior_1_2_3": outside_deltas,
            }
            break
        if placed_result is not None:
            return placed_result
        reject(side, "no_safe_displacement")
    return None


def restore(translated, source, plans, whole, target, lines, candidates, font_dir, *,
            native_math=None, shared_scanlines=None, caption_clearances=None,
            demo_mode=False, clearance_rejections=None,
            identifier_repairs=None, identifier_skipped=None, translated_texts=None):
    with pdf.open(translated) as rendered,pdf.open(source) as original,pdf.open() as output:
        for n in range(1,len(original)+1):
            if n in whole:
                output.insert_pdf(original,from_page=n-1,to_page=n-1,links=False,annots=False)
            else:
                output.insert_pdf(rendered,from_page=n-1,to_page=n-1,links=False,annots=False)
            page_plans = plans.get(n, [])
            if n not in whole:
                from identifier_wrap import repair_document_identifier_breaks

                page_index = output[-1].number
                local_boxes = [line.box for line in lines if line.page == n]
                wrap_texts = translated_texts
                if wrap_texts is None and candidates:
                    wrap_texts = list(candidates.values())
                repairs_n, skipped_n = repair_document_identifier_breaks(
                    output, page_index, n,
                    protected_boxes=[box for _, box, _ in page_plans],
                    local_line_boxes=local_boxes,
                    translated_texts=wrap_texts,
                    replace_page_fn=replace_page,
                )
                if repairs_n and identifier_repairs is not None:
                    identifier_repairs.extend(repairs_n)
                if skipped_n and identifier_skipped is not None:
                    identifier_skipped.extend(skipped_n)
            # Pre-paste safe clearance pass: move only proved external captions slightly intruding
            # into protected regions before pasting any native carriers onto the page.
            if n not in whole and page_plans:
                page_index = output[-1].number
                for role, box, _ in page_plans:
                    shared_edge = (shared_scanlines or {}).get((n, role, tuple(box)))
                    if _region_occupied(output[page_index], box, shared_edge):
                        moved_proof = _clear_intruding_caption(
                            output, page_index, original[n - 1], role, box, page_plans, shared_edge,
                            demo_mode=demo_mode, rejections=clearance_rejections,
                        )
                        if moved_proof is not None and caption_clearances is not None:
                            caption_clearances.append(moved_proof)
            for role,box,data in page_plans:
                page=output[-1]
                shared_edge = (shared_scanlines or {}).get((n, role, tuple(box)))
                if _region_occupied(page, box, shared_edge):
                    raise ValueError(f"Page {n} {role} position is occupied after typesetting")
                with pdf.open(stream=data,filetype="pdf") as carrier:
                    page.show_pdf_page(box,carrier,0,clip=box)
                if shared_edge in ("top", "bottom"):
                    # Independent post-layout verification: pre-translation source recomposition
                    # never substitutes for checking the actual restored output at 1x/2x/3x + glyphs.
                    sl = _edge_slice(shared_edge)
                    ref_glyphs = occurrences(original[n - 1], box, normalize_fonts=True)
                    act_glyphs = occurrences(page, box, normalize_fonts=True)
                    if (delta(paint(original[n - 1], box, scale=1)[sl], paint(page, box, scale=1)[sl]) > 2
                            or any(delta(paint(original[n - 1], box, scale=s), paint(page, box, scale=s)) > 2
                                   for s in (2, 3))
                            or not matches_glyphs(ref_glyphs, act_glyphs)
                            or original[n - 1].get_text(clip=box) != page.get_text(clip=box)):
                        raise ValueError(f"Page {n} {role} restored paint differs")
                elif not equivalent_paint(original[n-1], page, box):
                    raise ValueError(f"Page {n} {role} restored paint differs")
        if lines:
            from live import paint_lines

            paint_lines(output, lines, candidates, font_dir)
        proof = None
        if native_math:
            from native_inline_math import repair

            proof = repair(original,output[native_math["page"]-1],native_math)
        output.save(target,garbage=4,deflate=True)
    return proof


def reviewed_native_regions(scope):
    methods = ("reviewed_native_figure", "reviewed_native_table", "subthreshold_visual_recovery",
               "automatic_caption_boundary", "automatic_tight_caption_boundary")
    recovered = [r for r in scope.get("region_protection",{}).get("regions",())
                 if r.get("method") in methods]
    seen = {(r["page"], r["role"], tuple(pdf.Rect(r["rect"]))) for r in recovered}
    tables = []
    for r in scope.get("source_bound_captions", ()):
        key = (r["page"], "table", tuple(pdf.Rect(r["table_rect"])))
        if key not in seen:
            tables.append({"page": r["page"], "role": "table", "rect": r["table_rect"]})
            seen.add(key)
    return recovered + tables


def compact(path, *, native_boxes=(), lossless_context=None):
    if lossless_context is not None:
        from pdf_lossless import compact_verified

        folder, resource, format_name = lossless_context
        return compact_verified(path, native_boxes=native_boxes, folder=folder,
                                resource=resource, format_name=format_name)
    candidate=path.with_suffix(".compact.pdf")
    size=path.stat().st_size
    try:
        with pdf.open(path) as doc:
            doc.subset_fonts()
            doc.save(candidate,garbage=4,deflate=True,deflate_fonts=True)
        with pdf.open(path) as a,pdf.open(candidate) as b:
            if len(a)!=len(b) or any(
                    x.get_text()!=y.get_text() or delta(paint(x),paint(y))>2
                    for x,y in zip(a,b,strict=True)):
                return {"before":size,"after":size,"subset":"rejected by text or render comparison"}
            if any(not matches_glyphs(occurrences(a[n],box),occurrences(b[n],box))
                   for n,box in native_boxes):
                return {"before":size,"after":size,"subset":"rejected by native glyph identity"}
        if candidate.stat().st_size>=size:
            return {"before":size,"after":size,"subset":"no saving"}
        candidate.replace(path)
        return {"before":size,"after":path.stat().st_size,"subset":"exact text and <=2 pixel delta"}
    except (RuntimeError,ValueError) as error:
        return {"before":size,"after":size,"subset":str(error)}
    finally:
        candidate.unlink(missing_ok=True)


def require_page_links(proof, retained, regions):
    affected = {r["page"]:r["rendering_witness"]["associated_links"]
                for r in regions if "rendering_witness" in r}
    for item in proof["skipped"]:
        n = item["page"]+1
        if n in retained or (n in affected and (item["side"]=="left"
                                               or list(item["object"]) in affected[n])):
            raise ValueError("Unrestored link on retained page or protected content")


def finish(translated, source, plans, whole, outputs, folder, refusals, *, live=False, lines=(),
           candidates=None, native_regions=(), native_math=None, lossless_resource=None, retained=(), strict_links=(), originals=()):
    from personal_runtime import assets

    temp=folder/"protected-mono.pdf"
    font_dir = assets()/"fonts"
    shared_scanlines = {
        (row["page"], row["role"], tuple(pdf.Rect(row["rect"]))): row["shared_scanline"]["edge"]
        for row in native_regions
        if isinstance(row.get("shared_scanline"), dict)
        and row["shared_scanline"].get("edge") in ("top", "bottom")
        and row.get("recombined_page_1x_max_delta") == 0
    }
    translated_texts = list(candidates.values()) if candidates else None
    if not translated_texts and (folder / "endpoint.jsonl").is_file():
        endpoint_texts = []
        for raw_line in (folder / "endpoint.jsonl").read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            out_val = rec.get("output")
            if isinstance(out_val, str) and out_val.strip():
                endpoint_texts.append(out_val)
            elif isinstance(out_val, list):
                endpoint_texts.extend(item for item in out_val if isinstance(item, str) and item.strip())
        if endpoint_texts:
            translated_texts = endpoint_texts
    caption_clearances = []
    identifier_repairs = []
    identifier_skipped = []
    math_proof = restore(translated,source,plans,whole,temp,lines,candidates,font_dir,
                         native_math=native_math,shared_scanlines=shared_scanlines,
                         caption_clearances=caption_clearances,demo_mode=not live,
                         identifier_repairs=identifier_repairs,identifier_skipped=identifier_skipped,
                         translated_texts=translated_texts)
    if native_math:
        native_regions = [*native_regions,{"page":native_math["page"],"rect":math_proof["placed"]["rect"]}]
    result={"schema": 3}
    if caption_clearances:
        result["caption_clearances"] = caption_clearances
    result["identifier_wrap_repairs"] = identifier_repairs
    result["identifier_wrap_skipped"] = identifier_skipped
    label = "Academic translation" if live else "TEST_ONLY"
    subject = "Personal research reading copy" if live else "Deterministic layout test"
    if retained:
        if not set(retained)<=set(whole):
            raise ValueError("Retained page missing from restoration")
        label += " (partial)"
        subject += " | 部分翻译，以下页保留原文：" + ", ".join(map(str,retained))
        result["retained_pages"] = list(retained)
    regions = {n:[tuple(box) for _,box,_ in entries] for n,entries in plans.items()}
    bibliography = {n:[tuple(box) for role,box,_ in entries if role=="bibliography"]
                    for n,entries in plans.items()}
    with pdf.open(source) as original,pdf.open(temp) as zh:
        from pdf_text_mapping import repair_text_mapping

        result["text_mapping"] = {"left": repair_text_mapping(original),
                                  "mono_right": repair_text_mapping(zh)}
        if originals:
            from retained import mark_partial
            mark_partial(zh,originals,whole,plans)
            label+=" (partial)"
            subject+=" | 部分翻译，以下单元保留英文原文：" + ", ".join(str(u["unit"]) for u in originals)
        with pdf.open() as dual:
            for sp,zp in zip(original,zh,strict=True):
                w,h=sp.rect.width,sp.rect.height
                page=dual.new_page(width=2*w,height=h)
                page.show_pdf_page(pdf.Rect(0,0,w,h),original,sp.number)
                page.show_pdf_page(pdf.Rect(w,0,2*w,h),zh,zp.number)
            rebuild_links(source,dual,regions,whole,("left","right"),bibliography)
            dual.set_metadata({"title":f"{source.stem} - {label} English and Chinese","subject":subject,
                               "producer":"PaperBridge-Lite/3"})
            dual.save(outputs[1],garbage=4,deflate=True)
        rebuild_links(source,zh,regions,whole,("mono",),bibliography)
        zh.set_metadata({"title":f"{source.stem} - {label} Chinese","subject":subject,
                         "producer":"PaperBridge-Lite/3"})
        zh.save(outputs[0],garbage=4,deflate=True)
        for name,path,sides in (("mono",outputs[0],("mono",)),
                                ("dual",outputs[1],("left","right"))):
            boxes = []
            for row in native_regions:
                index = row["page"]-1
                box = pdf.Rect(row["rect"])
                boxes.append((index,box))
                if name=="dual":
                    width = original[index].rect.width
                    boxes.append((index,box+pdf.Rect(width,0,width,0)))
            if lossless_resource is None:
                compression=compact(path,native_boxes=boxes)
            else:
                compression=compact(path,native_boxes=boxes,lossless_context=(folder,lossless_resource,name))
            proof=verify_restored(source,path,regions,whole,sides,bibliography)
            require_page_links(proof, retained, strict_links)
            skipped={side:skip_counts(proof["skipped"],side) for side in sides}
            result[name]={"verified_links":len(proof["matches"]),
                          "skipped_links":skipped["mono"] if name=="mono" else skipped,
                          "compression":compression}
            if name=="dual":
                for side in sides:
                    result[name][f"{side}_links"]=sum(m["side"]==side for m in proof["matches"])
        result["upstream_regions"]=[]
        with pdf.open(outputs[0]) as final:
            for refusal in refusals:
                n=refusal["page"]-1
                b=pdf.Rect(pdf.Rect(refusal["rect"]).irect)
                exact=delta(paint(original[n],b),paint(final[n],b))<=2 and (
                    original[n].get_text(clip=b)==final[n].get_text(clip=b))
                result["upstream_regions"].append({**refusal,"post_layout_preserved":exact})
    (folder/"finishing.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    temp.unlink()
    return math_proof
