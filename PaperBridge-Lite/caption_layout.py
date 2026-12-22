"""Repair proved intra-word or horizontal cuts in native table and figure captions."""
from collections import Counter
from dataclasses import dataclass
import re
import unicodedata

import numpy as np
import pymupdf as pdf
from babeldoc.docvision.base_doclayout import DocLayoutModel, YoloBox, YoloResult

from preserve import caption_records, matches_glyphs, occurrences, padded


CAPTION_HEAD = re.compile(
    r"(?i)^(?:Table\s+(?:\d+|[A-Z]|[IVX]+)|Fig(?:ure)?\.?\s*(?:\d+|[A-Z]|[IVX]+))(?:\b|[.:])"
)
FRAGMENT_LABELS = frozenset({"plain text", "table_caption", "figure_caption", "abandon"})


def compact(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


@dataclass(frozen=True)
class Caption:
    box: pdf.Rect
    text: str
    glyphs: list
    words: list
    unique: bool
    role: str = "table"

    @property
    def target_label(self):
        return "table_caption" if self.role == "table" else "figure_caption"

    def wire_matches(self, value):
        # One known native footnote marker can be a literal or one formula slot.
        # Other formulas and hyphens retain their identity in the comparison.
        if self.text.count("†") == 1 and value.count("{v1}") == 1:
            value = value.replace("{v1}", "†")
        return compact(self.text) == compact(value)


def caption_neighbors(box, objects):
    return [obj for obj in objects
            if (0 < box.y0 - obj.y1 <= 28 or 0 < obj.y0 - box.y1 <= 28)
            and min(obj.x1, box.x1) - max(obj.x0, box.x0) >= .70 * min(box.width, obj.width)]


def native_captions(document, plans):
    records_by_page = [caption_records(page) for page in document]
    seen = Counter(compact(rec["text"]) for rows in records_by_page for rec in rows
                   if rec["role"] in ("table", "figure"))
    by_page = {}
    for page, rows in zip(document, records_by_page, strict=True):
        page_plans = plans.get(page.number + 1, ())
        for rec in rows:
            role = rec["role"]
            if role not in ("table", "figure"):
                continue
            box, text = rec["rect"], rec["text"]
            lines = text.strip().splitlines()
            if not CAPTION_HEAD.match(text) or not (1 <= len(lines) <= 4):
                continue
            # Keep the existing two-line native paragraph-break guard: a sentence-ending
            # first line followed by an uppercase second line is not merged as a wrapped cut.
            if (len(lines) == 2 and lines[0].rstrip().endswith((".", "!", "?"))
                    and not lines[1].lstrip()[:1].islower()):
                continue
            same_role = [rect for item_role, rect, _ in page_plans if item_role == role]
            neighbors = caption_neighbors(box, same_role)
            if len(neighbors) != 1 or any(box.intersects(rect) for _, rect, _ in page_plans):
                continue
            words = [pdf.Rect(word[:4]) for word in page.get_text("words", clip=padded(box, .25))
                     if sum(char.isalpha() for char in word[4]) >= 2]
            glyphs = occurrences(page, box)
            if glyphs and words:
                by_page.setdefault(page.number, []).append(
                    Caption(box, text, glyphs, words, seen[compact(text)] == 1, role=role))
    return by_page


def cuts_word(rect, words, points=None):
    for w in words:
        if not (rect.y0 < (w.y0 + w.y1) / 2 < rect.y1
                and any(w.x0 + 1 < edge < w.x1 - 1 for edge in (rect.x0, rect.x1))):
            continue
        if points is None:
            return True
        word_pts = [p for p in points if p in padded(w, 0.5)]
        if word_pts and 0 < sum(p in rect for p in word_pts) < len(word_pts):
            return True
    return False


def geometry_safe(page):
    return (page.rotation == 0 and page.cropbox == page.mediabox == page.rect
            and page.rect.tl == pdf.Point(0, 0))


def _caption_owners(rows, objects):
    # Only forced one-to-one assignments. Never resolve a tie by distance.
    remaining = {i: caption_neighbors(row["rect"], objects) for i, row in enumerate(rows)}
    owners = {}
    while remaining:
        forced = {i: boxes[0] for i, boxes in remaining.items() if len(boxes) == 1}
        if not forced or len({tuple(b) for b in forced.values()}) != len(forced):
            return {}
        owners.update(forced)
        remaining = {i: [b for b in boxes if b not in forced.values()]
                     for i, boxes in remaining.items() if i not in forced}
    return owners


def bind_caption_gaps(source, working, scope, inputs, eligible):
    """Bind only whole, uniquely collected captions. Leave layout evidence untouched."""
    from candidate_layout import spans
    from service import MARKERS, fingerprint, spacing_safe

    mapping, proof = {}, []
    candidates = {compact(s): s for s in inputs if CAPTION_HEAD.match(s)}
    if not candidates or not scope.get("captions"):
        return mapping, proof
    counts = Counter(map(compact, inputs))
    with pdf.open(source) as original, pdf.open(working) as staged:
        records = [caption_records(page) for page in original]
        seen = Counter(compact(row["text"]) for rows in records for row in rows)
        for n, rows in enumerate(records, 1):
            regions = scope["regions"].get(n, scope["regions"].get(str(n), ()))
            boxes = [pdf.Rect(b) for b in scope["captions"].get(n, scope["captions"].get(str(n), ()))]
            if not boxes or not regions:
                continue
            page, current = original[n-1], staged[n-1]
            if not geometry_safe(page) or not geometry_safe(current) or page.rect != current.rect:
                continue
            for role in ("figure", "table"):
                group = [row for row in rows if row["role"] == role]
                objects = [pdf.Rect(r["rect"]) for r in regions if r["role"] == role]
                owners = _caption_owners(group, objects)
                if not owners:
                    continue
                # A sibling that disambiguates an owner must itself survive collection intact.
                verified = []
                for row in group:
                    box, text = row["rect"], row["text"]
                    glyphs = occurrences(page, box)
                    if (box not in boxes or seen[compact(text)] != 1 or not glyphs
                            or any(box.intersects(pdf.Rect(r["rect"])) for r in regions)
                            or page.get_text(clip=box) != text or current.get_text(clip=box) != text
                            or not matches_glyphs(glyphs, occurrences(current, box))):
                        break
                    verified.append(glyphs)
                if len(verified) != len(group):
                    continue
                for i, owner in owners.items():
                    box, text = group[i]["rect"], group[i]["text"]
                    raw = candidates.get(compact(text))
                    lines = text.strip().splitlines()
                    fixed = " ".join(lines)
                    if (raw not in eligible or counts[compact(text)] != 1 or raw == fixed or not CAPTION_HEAD.match(text)
                            or any(m not in ("%", "/") for m in MARKERS.markers(raw))
                            or MARKERS.markers(raw) != MARKERS.markers(fixed)
                            or not 1 <= len(lines) <= 4 or "  " in fixed
                            or not fixed.endswith((".", "!", "?"))
                            or (len(lines) == 2 and lines[0].endswith((".", "!", "?"))
                                and not lines[1][:1].islower())):
                        continue
                    # Spaces at line breaks must already exist in the collected unit.
                    pattern = " ".join(" ?".join(map(re.escape, line.split(" "))) for line in lines)
                    if not re.fullmatch(pattern, raw) or not spacing_safe(raw, fixed):
                        continue
                    offsets = []
                    for j, char in enumerate(fixed):
                        pos = j - len(offsets)
                        if char == " " and raw[pos:pos+1] != " ":
                            offsets.append(pos)
                    if any(a < pos < b for a, b, _ in spans(raw, MARKERS.pattern) for pos in offsets):
                        continue
                    mapping[raw] = fixed
                    proof.append(dict(page=n, role=role, rect=list(box), owner=list(owner), text=text,
                                      glyphs=fingerprint(verified[i]), wire=fingerprint(raw),
                                      logical=fingerprint(fixed), offsets=offsets))
    return mapping, proof


def _safe_padded_caption(caption_box, page_rect, protected):
    """Expand caption box by 1 pt while never encroaching on adjacent protected regions."""
    x0 = max(page_rect.x0, caption_box.x0 - 1.0)
    y0 = max(page_rect.y0, caption_box.y0 - 1.0)
    x1 = min(page_rect.x1, caption_box.x1 + 1.0)
    y1 = min(page_rect.y1, caption_box.y1 + 1.0)
    for prot in protected:
        if min(prot.x1, x1) - max(prot.x0, x0) <= 0:
            continue
        if prot.y1 <= caption_box.y0 and y0 < prot.y1:
            y0 = min(caption_box.y0, prot.y1 + 0.02)
        if prot.y0 >= caption_box.y1 and y1 > prot.y0:
            y1 = max(caption_box.y1, prot.y0 - 0.02)
    return pdf.Rect(x0, y0, x1, y1)


def _colocated_duplicates(rects, indices):
    for a_pos, i in enumerate(indices):
        for j in indices[a_pos + 1:]:
            ra, rb = rects[i], rects[j]
            min_area = min(ra.get_area(), rb.get_area())
            if min_area <= 0 or (ra & rb).get_area() < 0.75 * min_area:
                return False
    return True


def repair_box(caption, page, result, boxes, *, protected=()):
    points = [pdf.Point(values[:2]) for _, values in caption.glyphs]
    rects = [pdf.Rect(list(map(float, b.xyxy))) for b in boxes]
    labels = [result.names[b.cls] for b in boxes]
    target_label = caption.target_label
    single_line = len(caption.text.strip().splitlines()) == 1

    def is_truncated(idx, rect):
        lbl = labels[idx]
        if lbl not in FRAGMENT_LABELS:
            return False
        if (rect & caption.box).width < .45 * caption.box.width:
            return False
        covered = sum(p in rect for p in points)
        if not (0 < covered < len(points)):
            return False
        if cuts_word(rect, caption.words, points):
            return True
        # Single-line caption truncated horizontally between words by a caption/abandon box.
        if (single_line and lbl in ("table_caption", "figure_caption", "abandon")
                and rect.y0 <= caption.box.y0 + 1.5 and rect.y1 >= caption.box.y1 - 1.5
                and (rect.x0 > caption.box.x0 + 3.0 or rect.x1 < caption.box.x1 - 3.0)):
            return True
        return False

    suspects = [i for i, rect in enumerate(rects) if is_truncated(i, rect)]
    if any(label == target_label and all(p in padded(rect, 1) for p in points)
           for label, rect in zip(labels, rects, strict=True)) and not suspects:
        return None, None
    if not suspects:
        return None, None
    if not caption.unique or (len(suspects) > 1 and not _colocated_duplicates(rects, suspects)):
        return None, "ambiguous native caption or layout ownership"
    suspect_set = set(suspects)
    index = max(suspects, key=lambda i: float(boxes[i].conf))
    old = rects[index]
    new = _safe_padded_caption(caption.box, page.rect, protected)
    if (not geometry_safe(page) or not page.rect.contains(new)
            or any(new.intersects(prot) for prot in protected)
            or page.get_text(clip=caption.box) != caption.text
            or not matches_glyphs(caption.glyphs, occurrences(page, caption.box))):
        return None, "native page, glyph or coordinate identity changed"
    page_occurrences = occurrences(page)
    page_nontext = [pdf.Rect(bounds) for kind, bounds in page.get_bboxlog() if not kind.endswith("-text")]

    def exclusive_to_caption(rect):
        if any(pdf.Rect(values[3:]).intersects(rect) and pdf.Point(values[:2]) not in caption.box
               for _, values in page_occurrences):
            return False
        if any(bounds.intersects(rect) and not caption.box.contains(bounds) for bounds in page_nontext):
            return False
        return True

    # Include any co-located redundant fragment/caption box exclusively covering this same caption.
    replaced = list(suspects)
    for i, rect in enumerate(rects):
        if i in suspect_set or not rect.intersects(new):
            continue
        if (labels[i] in FRAGMENT_LABELS
                and rect.get_area() > 0
                and (rect & new).get_area() >= 0.70 * rect.get_area()
                and exclusive_to_caption(rect)):
            replaced.append(i)
            suspect_set.add(i)
    old_rects = [rects[i] for i in replaced]
    for _, values in page_occurrences:
        glyph = pdf.Rect(values[3:])
        if (any(glyph.intersects(r) for r in old_rects) or glyph.intersects(new)) and pdf.Point(values[:2]) not in caption.box:
            return None, "layout box also touches neighboring text"
    if any(any(bounds.intersects(r) for r in old_rects) and not caption.box.contains(bounds)
           for bounds in page_nontext):
        return None, "layout box also touches neighboring paint"
    if any(i not in suspect_set and rect.intersects(new) for i, rect in enumerate(rects)):
        return None, "new caption box overlaps another layout region"
    categories = [key for key, label in result.names.items() if label == target_label]
    if len(categories) != 1:
        return None, f"layout model does not identify a unique {target_label} class"
    inserted = YoloBox(data=np.array([*new, .99, categories[0]], dtype=np.float32))
    extra_drops = [i for i in replaced if i != index]
    return (index, old, inserted, extra_drops), None


class CaptionLayout(DocLayoutModel):
    def __init__(self, model, source, staged, plans, source_sha256, staged_sha256):
        self.model = model
        self.source_sha256 = source_sha256
        self.staged_sha256 = staged_sha256
        self.protected = {page_number - 1: [box for _, box, _ in items] for page_number, items in plans.items()}
        with pdf.open(source) as original, pdf.open(staged) as working:
            self.pages = len(original)
            self.captions = native_captions(original, plans)
            self.identity = {
                key: len(working) == self.pages and geometry_safe(original[key])
                and geometry_safe(working[key]) and original[key].rect == working[key].rect
                and all(matches_glyphs(c.glyphs, occurrences(working[key], c.box))
                        and working[key].get_text(clip=c.box) == c.text for c in rows)
                for key, rows in self.captions.items()
            }
        self.reset()

    @property
    def stride(self):
        return self.model.stride

    def reset(self):
        self.seen = set()
        self.changes = []
        self.errors = []

    def handle_document(self, pages, mupdf_doc, config, save_debug_image):
        for projection, result in self.model.handle_document(pages, mupdf_doc, config, save_debug_image):
            number = projection.page_number
            boxes = list(result.boxes)
            modified = False
            if number in self.captions:
                if (len(mupdf_doc) != self.pages or not self.identity[number]
                        or number in self.seen):
                    self.errors.append({"page": number + 1, "reason": "unverified caption page mapping"})
                else:
                    page_protected = self.protected.get(number, ())
                    for caption in self.captions[number]:
                        repair, error = repair_box(caption, mupdf_doc[number], result, boxes,
                                                   protected=page_protected)
                        if error:
                            self.errors.append({"page": number + 1, "rect": list(caption.box), "reason": error})
                        if repair:
                            index, old, inserted, extra_drops = repair
                            row = {"page": number + 1, "role": caption.role,
                                   "source_rect": list(caption.box),
                                   "glyph_count": len(caption.glyphs), "source_text": caption.text,
                                   "removed_rect": list(old), "removed_confidence": float(boxes[index].conf),
                                   "removed_label": result.names[boxes[index].cls],
                                   "inserted_rect": list(map(float, inserted.xyxy)),
                                   "inserted_label": caption.target_label}
                            if extra_drops:
                                row["removed_duplicate_rects"] = [
                                    list(map(float, boxes[i].xyxy)) for i in extra_drops
                                ]
                            self.changes.append((caption, row))
                            boxes[index] = inserted
                            for drop_idx in sorted(extra_drops, reverse=True):
                                boxes.pop(drop_idx)
                            modified = True
                    self.seen.add(number)
            yield projection, (YoloResult(result.names, boxes=boxes) if modified else result)

    def evidence(self, units, page_scope):
        errors = list(self.errors)
        for number in sorted(self.captions.keys() & page_scope - self.seen):
            errors.append({"page": number + 1, "reason": "expected caption page missing from layout pass"})
        changes = []
        for caption, row in self.changes:
            candidates = [unit for unit in units if caption.wire_matches(unit)]
            if len(candidates) != 1:
                errors.append({"page": row["page"], "rect": row["source_rect"],
                               "reason": "corrected native caption has no unique complete wire unit"})
            changes.append({**row, "wire": candidates})
        return {"source_sha256": self.source_sha256, "staged_sha256": self.staged_sha256,
                "changes": changes, "errors": errors}
