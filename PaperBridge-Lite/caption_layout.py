"""Repair proved intra-word cuts in wrapped, native table captions."""
from collections import Counter
from dataclasses import dataclass
import re

import numpy as np
import pymupdf as pdf
from babeldoc.docvision.base_doclayout import DocLayoutModel, YoloBox, YoloResult

from preserve import matches_glyphs, occurrences, original_captions, padded


def compact(text):
    return re.sub(r"\s+", "", text)


@dataclass(frozen=True)
class Caption:
    box: pdf.Rect
    text: str
    glyphs: list
    words: list
    unique: bool

    def wire_matches(self, value):
        # One known native footnote marker can be a literal or one formula slot.
        # Other formulas and hyphens retain their identity in the comparison.
        if self.text.count("†") == 1 and value.count("{v1}") == 1:
            value = value.replace("{v1}", "†")
        return compact(self.text) == compact(value)


def native_captions(document, plans):
    captions = [original_captions(page) for page in document]
    seen = Counter(compact(text) for rows in captions for _, text in rows)
    by_page = {}
    for page, rows in zip(document, captions, strict=True):
        tables = [box for role, box, _ in plans.get(page.number + 1, ()) if role == "table"]
        for box, text in rows:
            lines = text.strip().splitlines()
            if (not re.match(r"(?i)^Table\s*\d+", text) or len(lines) != 2
                    or not lines[1].lstrip()[:1].islower() or lines[0].rstrip().endswith((".", "!", "?"))):
                continue
            neighbors = [table for table in tables if 0 < box.y0 - table.y1 <= 24
                         and min(table.x1, box.x1) - max(table.x0, box.x0) >= .75 * box.width]
            if len(neighbors) != 1 or any(box.intersects(rect) for _, rect, _ in plans[page.number + 1]):
                continue
            words = [pdf.Rect(word[:4]) for word in page.get_text("words", clip=padded(box, .25))
                     if sum(char.isalpha() for char in word[4]) >= 2]
            glyphs = occurrences(page, box)
            if glyphs and words:
                by_page.setdefault(page.number, []).append(
                    Caption(box, text, glyphs, words, seen[compact(text)] == 1))
    return by_page


def cuts_word(rect, words):
    return any(rect.y0 < (w.y0 + w.y1) / 2 < rect.y1
               and any(w.x0 + 1 < edge < w.x1 - 1 for edge in (rect.x0, rect.x1))
               for w in words)


def geometry_safe(page):
    return (page.rotation == 0 and page.cropbox == page.mediabox == page.rect
            and page.rect.tl == pdf.Point(0, 0))


def repair_box(caption, page, result, boxes):
    points = [pdf.Point(values[:2]) for _, values in caption.glyphs]
    rects = [pdf.Rect(list(map(float, b.xyxy))) for b in boxes]
    labels = [result.names[b.cls] for b in boxes]
    if any(label == "table_caption" and all(p in padded(rect, 1) for p in points)
           for label, rect in zip(labels, rects, strict=True)):
        return None, None
    suspects = [i for i, rect in enumerate(rects) if labels[i] == "plain text"
                and (rect & caption.box).width >= .5 * caption.box.width
                and 0 < sum(p in rect for p in points) < len(points)
                and cuts_word(rect, caption.words)]
    if not suspects:
        return None, None
    if len(suspects) != 1 or not caption.unique:
        return None, "ambiguous native caption or layout ownership"
    index = suspects[0]
    old = rects[index]
    new = padded(caption.box, 1)
    if (not geometry_safe(page) or not page.rect.contains(new)
            or page.get_text(clip=caption.box) != caption.text
            or not matches_glyphs(caption.glyphs, occurrences(page, caption.box))):
        return None, "native page, glyph or coordinate identity changed"
    for _, values in occurrences(page):
        glyph = pdf.Rect(values[3:])
        if (glyph.intersects(old) or glyph.intersects(new)) and pdf.Point(values[:2]) not in caption.box:
            return None, "layout box also touches neighboring text"
    if any(pdf.Rect(bounds).intersects(old) and not caption.box.contains(pdf.Rect(bounds))
           for kind, bounds in page.get_bboxlog() if not kind.endswith("-text")):
        return None, "layout box also touches neighboring paint"
    if any(i != index and rect.intersects(new) for i, rect in enumerate(rects)):
        return None, "new caption box overlaps another layout region"
    categories = [key for key, label in result.names.items() if label == "table_caption"]
    if len(categories) != 1:
        return None, "layout model does not identify a unique table-caption class"
    inserted = YoloBox(data=np.array([*new, .99, categories[0]], dtype=np.float32))
    return (index, old, inserted), None


class CaptionLayout(DocLayoutModel):
    def __init__(self, model, source, staged, plans, source_sha256, staged_sha256):
        self.model = model
        self.source_sha256 = source_sha256
        self.staged_sha256 = staged_sha256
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
            if number in self.captions:
                if (len(mupdf_doc) != self.pages or not self.identity[number]
                        or number in self.seen):
                    self.errors.append({"page": number + 1, "reason": "unverified caption page mapping"})
                else:
                    for caption in self.captions[number]:
                        repair, error = repair_box(caption, mupdf_doc[number], result, boxes)
                        if error:
                            self.errors.append({"page": number + 1, "rect": list(caption.box), "reason": error})
                        if repair:
                            index, old, inserted = repair
                            row = {"page": number + 1, "source_rect": list(caption.box),
                                   "glyph_count": len(caption.glyphs), "source_text": caption.text,
                                   "removed_rect": list(old), "removed_confidence": float(boxes[index].conf),
                                   "inserted_rect": list(map(float, inserted.xyxy))}
                            self.changes.append((caption, row))
                            boxes[index] = inserted
                    self.seen.add(number)
            yield projection, (YoloResult(result.names, boxes=boxes)
                               if any(b is not a for a, b in zip(result.boxes, boxes)) else result)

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
