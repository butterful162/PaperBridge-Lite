"""Clear standalone native underlines whose caption word proves their role."""
from collections import Counter
from io import BytesIO
import re

import pymupdf as pdf
from pypdf import PdfReader, PdfWriter

from caption_layout import geometry_safe
from preserve import delta, matches_glyphs, occurrences, original_captions, padded, paint, replace_page


def signature(drawing):
    return repr({key: value for key, value in drawing.items() if key != "seqno"})


def underlines(page, protected):
    """Require a literal style-description word and its exact standalone stroke."""
    for box, text in original_captions(page):
        if not re.match(r"(?i)^Table\s*\d+", text) or not re.search(r"\bbold\s+and\s+underline\b", text):
            continue
        words = page.search_for("underline", clip=box)
        if len(words) != 1 or page.get_text(clip=words[0]).strip() != "underline":
            continue
        word = words[0]
        glyphs = [row for row in occurrences(page, word) if row[1][0] < word.x1 - .02]
        if "".join(chr(key[0]) for key, _ in glyphs) != "underline":
            continue
        base, size = glyphs[0][1][1:3]
        candidates = []
        for drawing in page.get_drawings():
            rect = drawing["rect"]
            if (drawing["type"] != "s" or drawing["closePath"] or drawing["dashes"] != "[] 0"
                    or not 0 < drawing["width"] < 1 or [d[0] for d in drawing["items"]] != ["l"]
                    or rect.y0 != rect.y1 or not 0 < rect.y0 - base < size / 3
                    or max(abs(rect.x0 - word.x0), abs(rect.x1 - word.x1)) > .02):
                continue
            margin = padded(rect, 1)
            if padded(box, 1.02).contains(margin) and not any(
                margin.intersects(region) for _, region, _ in protected
            ):
                candidates.append(drawing)
        if len(candidates) == 1:
            yield box, text, word, candidates[0]


def omit_strokes(reader, number, page, targets):
    writer = PdfWriter()
    copied = writer.add_page(reader.pages[number])
    content = copied.get_contents()
    operations = content.operations
    transforms = [pdf.Matrix(1, 1)]
    matches = [[] for _ in targets]
    stroke_frame = (b"TJ", b"ET", b"q", b"d", b"cm", b"G", b"w", b"m", b"l", b"S", b"Q")
    for i, (args, operation) in enumerate(operations):
        if operation == b"q":
            transforms.append(transforms[-1])
        elif operation == b"Q":
            transforms.pop()
        elif operation == b"cm":
            transforms[-1] = pdf.Matrix(*map(float, args)) * transforms[-1]
        elif operation == b"S" and i >= 9 and tuple(op for _, op in operations[i-9:i+2]) == stroke_frame:
            previous_text = operations[i - 9][0][0]
            if not previous_text or previous_text[-1] != "underline" or operations[i - 6][0] != [[], 0]:
                continue
            points = [pdf.Point(*map(float, operations[j][0])) * transforms[-1] * page.transformation_matrix
                      for j in (i - 2, i - 1)]
            for indices, drawing in zip(matches, targets, strict=True):
                _, a, b = drawing["items"][0]
                if all(abs(l - r) <= .001 for start, end in zip(points, (a, b), strict=True)
                       for l, r in zip(start, end, strict=True)):
                    indices.append(i)
    if len(transforms) != 1 or any(len(rows) != 1 for rows in matches):
        raise ValueError("Underline is not one uniquely isolated native stroke")
    for (i,) in matches:
        operations[i] = ([], b"n")
    copied.replace_contents(content)
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


def verify_edit(before, after, drawings):
    if not matches_glyphs(occurrences(before), occurrences(after)):
        raise ValueError("Underline removal moves or changes native glyphs")
    expected = Counter(signature(draw) for draw in before.get_drawings())
    expected.subtract(signature(draw) for draw in drawings)
    if +expected != Counter(signature(draw) for draw in after.get_drawings()):
        raise ValueError("Underline removal changes other native paths")
    outside = []
    for scale in (1, 2, 3):
        a, b = paint(before, scale=scale).copy(), paint(after, scale=scale).copy()
        for drawing in drawings:
            rect = (padded(drawing["rect"], 1) * pdf.Matrix(scale, scale)).irect
            a[rect.y0:rect.y1, rect.x0:rect.x1] = 255
            b[rect.y0:rect.y1, rect.x0:rect.x1] = 255
        outside.append(delta(a, b))
    if any(outside):
        raise ValueError("Underline removal changes paint outside the approved strokes")
    return outside


def clear_caption_underlines(source, staged, target, plans):
    """Work on the translated-side input and retain the source for the left page."""
    changes, errors = [], []
    with pdf.open(source) as original, pdf.open(staged) as working:
        reader = PdfReader(staged)
        for index, page in enumerate(original):
            protected = plans.get(index + 1, ())
            if not any(role == "table" for role, _, _ in protected):
                continue
            records = list(underlines(page, protected))
            if not records:
                continue
            staged_page = working[index]
            drawings = [record[3] for record in records]
            try:
                if (not geometry_safe(page) or not geometry_safe(staged_page)
                        or page.rect != staged_page.rect):
                    raise ValueError("Underline page geometry differs from the original")
                for box, text, _, drawing in records:
                    if (staged_page.get_text(clip=box) != text
                            or not matches_glyphs(occurrences(page, box), occurrences(staged_page, box))
                            or sum(signature(d) == signature(drawing) for d in staged_page.get_drawings()) != 1):
                        raise ValueError("Underline or its original caption has changed")
                contents = omit_strokes(reader, index, staged_page, drawings)
                with pdf.open(stream=contents, filetype="pdf") as edited:
                    exterior = verify_edit(staged_page, edited[0], drawings)
                replace_page(working, index, contents)
            except ValueError as error:
                errors.append({"page": index + 1, "reason": str(error)})
                continue
            changes.extend({"page": index + 1, "caption_rect": list(box), "word_rect": list(word),
                            "stroke": list(draw["rect"]), "width": draw["width"],
                            "outside_max_deltas": exterior} for box, _, word, draw in records)
        if changes and not errors:
            working.save(target, garbage=4, deflate=True)
            return target, {"changes": changes, "errors": errors}
    return staged, {"changes": [], "errors": errors}
