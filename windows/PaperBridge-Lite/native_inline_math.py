"""Layout-only, source-bound restoration of one two-row native fraction."""
import math
from pathlib import Path

import pymupdf as pdf
from pypdf import PdfReader

from diagnostics import read_json
from preserve import delta, matches_glyphs, occurrences, outside, paint, safely_isolate, verify_isolation
from recovery import LIMIT, hash_file
from service import MARKERS, fingerprint


def box(values):
    if not isinstance(values, list) or len(values) != 4 or not all(
            type(x) in (int, float) and math.isfinite(x) for x in values):
        raise ValueError("Invalid native fraction rectangle")
    rect = pdf.Rect(values)
    if rect.is_empty or rect.is_infinite:
        raise ValueError("Invalid native fraction rectangle")
    return rect


def trace_digest(rows):
    return fingerprint([(key, [round(value, 3) for value in values]) for key, values in rows])


def bind(spec, parent, plan):
    fields = {"schema", "parent", "source_sha256", "plan_id", "reviewed_sha256", "parent_pdf_sha256",
              "unit", "source_candidate_sha256", "formula_wire", "page", "source_box", "change_box", "text_cut", "rule_cut",
              "delta", "numerator", "denominator", "observed_trace_sha256"}
    if (not isinstance(spec, dict) or spec.keys() != fields or spec["schema"] != 1
            or spec["parent"] != parent.name or spec["source_sha256"] != plan["source_sha256"]
            or spec["plan_id"] != plan["plan_id"] or type(spec["page"]) is not int or spec["page"] < 1
            or type(spec["unit"]) is not int or not 1 <= spec["unit"] <= len(plan["logical"])
            or any(not isinstance(spec[k], str) or not spec[k] for k in ("numerator", "denominator"))):
        raise ValueError("Native fraction does not identify the sealed source and parent plan")
    reviews = parent / "reviewed.json"
    result = read_json(parent / "result.json", LIMIT)
    if hash_file(reviews) != spec["reviewed_sha256"] or result["status"] != "REAL_LAYOUT_PRODUCED":
        raise ValueError("The native fraction requires the authenticated parent review and layout")
    source = plan["logical"][spec["unit"]-1]
    approved = read_json(reviews, LIMIT)[source]
    formula_wire = spec["formula_wire"]
    if (fingerprint([source, approved]) != spec["source_candidate_sha256"]
            or MARKERS.markers(source) != MARKERS.markers(approved)
            or not isinstance(formula_wire,str) or len(MARKERS.markers(formula_wire)) < 2
            or source.count(formula_wire) != 1 or approved.count(formula_wire) != 1):
        raise ValueError("Native fraction text or slots changed from the reviewed source unit")
    for key in ("source_box", "change_box", "text_cut", "rule_cut"):
        box(spec[key])
    if not isinstance(spec["delta"], list) or len(spec["delta"]) != 2 or any(type(x) is not int for x in spec["delta"]):
        raise ValueError("Native fraction must be translated as one object by whole points")
    expected = {}
    for kind in ("zh", "en-zh"):
        item = result["files"][kind]
        path = Path(item["path"]).resolve(strict=True)
        if path.parent != (parent/"pdf").resolve() or hash_file(path) != item["sha256"]:
            raise ValueError("Native fraction parent PDF changed")
        expected[kind] = item["sha256"]
    if spec["parent_pdf_sha256"] != expected:
        raise ValueError("Native fraction parent PDF identity differs")
    return spec


def fraction(page, area, names, *, ink_rows=False):
    rules = []
    for draw in page.get_drawings():
        for item in draw["items"]:
            if item[0] == "l" and item[1] in area and item[2] in area and item[1].y == item[2].y:
                rules.append((tuple(item[1]), tuple(item[2]), draw["width"]))
    if len(rules) != 1:
        raise ValueError("Native fraction must have one distinct horizontal rule")
    left, right, width = rules[0]
    if not width or left[0] == right[0]:
        raise ValueError("Native fraction rule is not visible")
    if ink_rows:
        # Metric boxes may straddle a thin rule. Require actual white separation
        # on both sides before using baselines to identify the two rows.
        scale = 16
        mask = paint(page, area, scale=scale).min(axis=(1, 2))
        y = (left[1]-area.y0)*scale
        start, end = math.floor(y-width*scale/2), math.ceil(y+width*scale/2)
        if (not 1 < start < end < len(mask)-1 or mask[start:end].min()==255
                or mask[start-1]!=255 or mask[end]!=255):
            raise ValueError("Fraction rule has no clear ink separation")
    rows = [[], []]
    for key, values in occurrences(page, area, normalize_fonts=True):
        _, _, _, _, top, _, bottom = values
        if ink_rows:
            top = bottom = values[1]
        if bottom < left[1]-width/2:
            rows[0].append((key, values))
        elif top > left[1]+width/2:
            rows[1].append((key, values))
        else:
            raise ValueError("Native fraction glyph intersects the horizontal rule")
    if ["".join(chr(key[0]) for key, _ in row) for row in rows] != names:
        raise ValueError("Native fraction numerator or denominator differs")
    return left, right, width


def verify(source, page, spec, offset=0, *, ink_rows=False):
    src = box(spec["source_box"])
    dx, dy = spec["delta"]
    dx += offset
    dst = src + pdf.Rect(dx, dy, dx, dy)
    names = [spec["numerator"], spec["denominator"]]
    a, b, width = fraction(source, src, names, ink_rows=ink_rows)
    c, d, placed_width = fraction(page, dst, names, ink_rows=ink_rows)
    if max(abs(c[0]-a[0]-dx),abs(c[1]-a[1]-dy),abs(d[0]-b[0]-dx),abs(d[1]-b[1]-dy),
           abs(width-placed_width)) > .001:
        raise ValueError("Native fraction rule moved relative to the source glyphs")
    expected = occurrences(source, src, normalize_fonts=True)
    if not matches_glyphs(expected, occurrences(page, src, dx=dx, dy=dy, normalize_fonts=True)):
        raise ValueError("Native fraction glyph identity or relative geometry changed")
    pixels = [delta(paint(source, src, scale=k), paint(page, dst, scale=k)) for k in (1, 2, 3)]
    if any(pixels):
        raise ValueError("Native fraction paint differs from the translated source region")
    return {"rect": list(dst), "glyphs": len(expected), "rule": [list(c),list(d),placed_width],
            "pixel_deltas_1_2_3": pixels}


def repair(original, page, spec):
    source = original[spec["page"]-1]
    src, change, text_cut, rule_cut = (box(spec[k]) for k in ("source_box", "change_box", "text_cut", "rule_cut"))
    dx, dy = spec["delta"]
    dest = src + pdf.Rect(dx, dy, dx, dy)
    if (source.rect != page.rect or source.rotation or not source.rect.contains(src) or not page.rect.contains(change)
            or not all(change.contains(part) for part in (dest, text_cut, rule_cut))
            or trace_digest(occurrences(page, change, normalize_fonts=True)) != spec["observed_trace_sha256"]):
        raise ValueError("Observed native fraction fault changed")
    carrier, cut, reason = safely_isolate(original, source, src, (), PdfReader(original.name))
    proof = verify_isolation(source, source, src, carrier, cut) if carrier is not None else None
    if not proof or not proof["pixel_checks_exact"]:
        raise ValueError(f"Native fraction cannot be safely isolated: {reason}")
    exterior = [outside(page, change, scale=k) for k in (1, 2, 3)]
    neighbors = lambda: [(key, row) for key, row in occurrences(page, normalize_fonts=True)
                         if pdf.Point(row[:2]) not in change]
    before = neighbors()
    page.add_redact_annot(text_cut, fill=False, cross_out=False)
    page.apply_redactions(images=0, graphics=0, text=0)
    page.add_redact_annot(rule_cut, fill=False, cross_out=False)
    page.apply_redactions(images=0, graphics=1, text=1)
    if occurrences(page, change) or any(paint(page, change, scale=k).min() != 255 for k in (1, 2, 3)):
        raise ValueError("Native fraction clearance is not empty")
    with pdf.open(stream=carrier, filetype="pdf") as native:
        page.show_pdf_page(dest, native, 0, clip=src)
    placement = verify(source, page, spec)
    changes = [delta(expected, outside(page, change, scale=k)) for k, expected in enumerate(exterior, 1)]
    if any(changes) or not matches_glyphs(before, neighbors()):
        raise ValueError("Native fraction repair changed neighboring content")
    return {"source_isolation":proof, "placed":placement, "exterior_deltas_1_2_3":changes}
