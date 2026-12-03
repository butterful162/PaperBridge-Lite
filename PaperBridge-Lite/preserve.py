"""Preserve separable visual and bibliography regions as original vectors."""
from collections import Counter
from hashlib import sha256
from pathlib import Path
import json
import re

import numpy as np
import pymupdf as pdf
from io import BytesIO
from pypdf import PdfReader, PdfWriter

from native_regions import (contained_form_calls, native_form, occurrences, omit_form_calls,
                            remove_complement, replay_form_calls)
from paperbridge.link_restoration import rebuild_links, skip_counts, verify_restored

REF = re.compile(r"(?i)(?:\d+\.?\s+)?(?:References|Bibliography)")
END = re.compile(r"(?i)(?:[A-Z0-9]+\.?\s+)?(?:Appendix|Appendices|Supplementary(?: Materials?)?)"
                 r"(?:\s+[A-Z0-9]|\s*[:.]\s*.+)?")
SECTION = re.compile(r"(?:[A-Z]|\d+(?:\.\d+)*)\.\s+[A-Z][^.!?]{2,80}")
ENTRY = re.compile(r"(?m)^\s*(?:\[\d+\]|\d+\.)\s+(?=[A-Za-z])")
AUTHOR = re.compile(r"(?m)^[A-Z][\w’'-]+,\s+[A-Z]\..*\b(?:19|20)\d\d\b")
CAPTION = re.compile(r"(?i)^\s*(?:Fig(?:ure)?\.?|Table)\s*\d+\s*[:.]")
LISTING = re.compile(r"(?i)^\s*(?:Code\s+)?Listing\s*\d+\s*[:.]")
PAGE_COUNT = re.compile(r"(?i)Page\s+(\d+)\s+of\s+(\d+)")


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
        if not active and not any(REF.fullmatch(t) for _, t, _ in rows):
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

        def order(row):
            r = row[0]
            # Read column-by-column between full-width rows.
            return (sum(g.y1 <= r.y0 for g in spanning),
                    2 if r in spanning else int(bool(gutter and r.x0 >= gutter)), r.y0, r.x0)

        groups, other = {}, []
        entry = False
        finished = False
        started = active
        for row in sorted(rows, key=order):
            r, t, bold = row
            if not active and not finished and REF.fullmatch(t):
                active = True
            elif active and (END.fullmatch(t) or (bold and SECTION.fullmatch(t))):
                active, finished = False, True
                appendix.append(p.number+1)
            if active:
                entry |= bool(ENTRY.match(t) or AUTHOR.match(t))
                column = order(row)[:2]
                if column in groups:
                    groups[column] |= r
                else:
                    groups[column] = pdf.Rect(r)
            else:
                other.append(r)
        if groups and not entry:
            # An unnumbered final continuation is ambiguous without an anchor.
            unresolved.append(p.number+1)
            break
        if groups:
            if started and not other:
                whole.append(p.number+1)
            elif any(b.intersects(r) for b in groups.values() for r in other):
                unresolved.append(p.number+1)
            else:
                regions[p.number+1] = list(groups.values())
        if finished:
            break
    return regions, whole, appendix, unresolved


def visual_boxes(page, model):
    raster = page.get_pixmap(matrix=pdf.Matrix(1.5,1.5),alpha=False)
    image = np.frombuffer(raster.samples,np.uint8).reshape(raster.height,raster.width,3)
    prediction = model.predict(image)[0]
    result = []
    shape = page.rect
    for item in prediction.boxes:
        label = prediction.names[int(item.cls)]
        if float(item.conf) >= .85 and label in {"figure","table","figure_caption","table_caption"}:
            x0,y0,x1,y1 = [float(x) for x in item.xyxy]
            result.append((label,pdf.Rect(x0*shape.width/raster.width,y0*shape.height/raster.height,
                                          x1*shape.width/raster.width,y1*shape.height/raster.height)))
    return result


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


def verify_isolation(original, current, box, carrier, cut, *, form=False):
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
        for scale in (1, 2, 3):
            interior = delta(paint(original, box, scale=scale), paint(native[0], box, scale=scale))
            exterior = delta(outside(current, box, scale=scale), outside(cleared[0], box, scale=scale))
            if (outside(native[0], box, scale=scale).min() != 255
                    or max(interior, exterior) > (2 if form else 0)
                    or paint(cleared[0], box, scale=scale).min() != 255):
                return None
            checks.append(interior)
            exterior_checks.append(exterior)
        if any(exterior_checks):
            # For native replay, the existing two-level pixel tolerance alone
            # does not prove that a neighboring formula or caption survived.
            traces = [[(key, values) for key, values in occurrences(p)
                       if pdf.Point(values[:2]) not in box] for p in (current, cleared[0])]
            if len(traces[0]) != len(traces[1]) or any(
                left != right or max(abs(a-b) for a, b in zip(x, y, strict=True)) > .001
                for (left, x), (right, y) in zip(*traces, strict=True)
            ):
                return None
        return {"carrier_sha256": sha256(carrier).hexdigest(), "glyph_count": len(actual),
                "max_glyph_delta_pt": movement, "source_clipped_traces": len(hidden),
                "pixel_check_scales": [1, 2, 3], "interior_max_deltas": checks,
                "exterior_max_deltas": exterior_checks, "pixel_checks_exact": not any(checks + exterior_checks)}


def original_captions(page):
    return [(pdf.Rect(block[:4]), block[4]) for block in page.get_text("blocks")
            if block[6] == 0 and (CAPTION.match(block[4]) or LISTING.match(block[4]))]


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


def apply_bound_regions(source, working, reader, plans, refusals, captions, regions, evidence):
    """Resolve explicitly reviewed failures without changing automatic protection."""
    for item in regions:
        page_number, role = item["page"], item["role"]
        if page_number > len(source):
            raise ValueError("Bound region page is outside the original PDF")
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


def prepare(source_path, target, model, *, bound_regions=(), region_evidence=None):
    reader=PdfReader(source_path)
    plans, refusals, captions={},[],{}
    with pdf.open(source_path) as source,pdf.open() as working:
        mixed, whole, appendix, uncertain=bibliography(source)
        working.insert_pdf(source,links=False,annots=False)
        for page in source:
            n=page.number+1
            if n in whole:
                continue
            detected=visual_boxes(page,model)
            mixed_footer = n in mixed and any(pagination_footer(block.get("lines", []), page, len(source))
                                             for block in page.get_text("dict")["blocks"])
            external=[r for role,r in detected if role.endswith("_caption")]
            external.extend(pdf.Rect(b[:4]) for b in page.get_text("blocks") if b[6]==0 and CAPTION.match(b[4]))
            code, code_captions = listings(page)
            external.extend(code_captions)
            captions[n]=[list(r) for r in external]
            areas=[(role,r) for role,r in detected if role in ("figure","table")]
            areas.extend(("bibliography",r) for r in mixed.get(n,[]))
            areas.extend(("listing",r) for r in code)
            pending = []
            for role,bounds in areas:
                forms = ["/"+name for _,name,parent,_ in page.get_xobjects() if parent==0] if role=="figure" else []
                frames=[pdf.Rect(d["rect"]) for d in page.get_drawings(extended=True)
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
                        proof = None
                        if role == "bibliography" and mixed_footer:
                            proof = verify_isolation(page, staged if staged is not None else page,
                                                     box, native, replacement)
                            if proof is None:
                                reasons.append("footer boundary failed original glyph and paint checks")
                                continue
                        plans.setdefault(n,[]).append((role,box,native))
                        replace_page(working, page.number, replacement)
                        if proof is not None and region_evidence is not None:
                            region_evidence.append({"page": n, "role": role, "rect": list(box),
                                                    "method": "automatic_bibliography_boundary", **proof})
                        break
                    reasons.append(error)
                else:
                    pending.append({"page":n,"role":role,"rect":list(bounds),"reasons":sorted(set(reasons))})
            for item in pending:
                bounds = pdf.Rect(item["rect"])

                def allowed(box):
                    return (page.rect.contains(box)
                            and not any(box.intersects(old) for _, old, _ in plans.get(n, ())))

                current = working[page.number] if plans.get(n) else page
                recovered = None
                method = "automatic_cascade"
                if current is not page:
                    for margin in (1.5, .5, 2.5, 0):
                        box = pdf.Rect(padded(bounds, margin).irect) & page.rect
                        if not allowed(box) or any(box.intersects(c) for c in external):
                            continue
                        carrier, cut, _ = safely_isolate(working, current, box, [], reader)
                        if carrier is not None and (proof := verify_isolation(page, current, box, carrier, cut)):
                            recovered = box, carrier, cut, proof
                            break
                if recovered is None and item["role"] == "figure":
                    try:
                        recovered = form_isolation(page, current, reader, bounds, allowed, external)
                    except (KeyError, ValueError, TypeError, IndexError):
                        recovered = None  # unsupported or ambiguous native Form state
                    method = "automatic_native_form"
                if recovered is None:
                    refusals.append(item)
                    continue
                box, carrier, cut, proof = recovered
                replace_page(working, page.number, cut)
                plans.setdefault(n, []).append((item["role"], box, carrier))
                if region_evidence is not None:
                    region_evidence.append({**item, "detected_rect": item["rect"], "rect": list(box),
                                            "method": method, **proof})
        if bound_regions:
            apply_bound_regions(source, working, reader, plans, refusals, captions, bound_regions,
                                region_evidence if region_evidence is not None else [])
        working.save(target,garbage=4,deflate=True)
    return plans,whole,appendix,uncertain,refusals,captions


def restore(translated, source, plans, whole, target, lines, candidates, font_dir):
    with pdf.open(translated) as rendered,pdf.open(source) as original,pdf.open() as output:
        for n in range(1,len(original)+1):
            if n in whole:
                output.insert_pdf(original,from_page=n-1,to_page=n-1,links=False,annots=False)
            else:
                output.insert_pdf(rendered,from_page=n-1,to_page=n-1,links=False,annots=False)
            for role,box,data in plans.get(n,[]):
                page=output[-1]
                if occurrences(page, box) or any(paint(page, box, scale=s).min() != 255 for s in (1, 2, 3)):
                    raise ValueError(f"Page {n} {role} position is occupied after typesetting")
                with pdf.open(stream=data,filetype="pdf") as carrier:
                    page.show_pdf_page(box,carrier,0,clip=box)
                if not equivalent_paint(original[n-1], page, box):
                    raise ValueError(f"Page {n} {role} restored paint differs")
        if lines:
            from live import paint_lines

            paint_lines(output, lines, candidates, font_dir)
        output.save(target,garbage=4,deflate=True)


def compact(path):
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
        if candidate.stat().st_size>=size:
            return {"before":size,"after":size,"subset":"no saving"}
        candidate.replace(path)
        return {"before":size,"after":path.stat().st_size,"subset":"exact text and <=2 pixel delta"}
    except (RuntimeError,ValueError) as error:
        return {"before":size,"after":size,"subset":str(error)}
    finally:
        candidate.unlink(missing_ok=True)


def finish(translated, source, plans, whole, outputs, folder, refusals, *, live=False, lines=(), candidates=None):
    temp=folder/"protected-mono.pdf"
    font_dir = Path(__file__).resolve().parent/"home/.cache/babeldoc/fonts"
    restore(translated,source,plans,whole,temp,lines,candidates,font_dir)
    result={}
    label = "Academic translation" if live else "TEST_ONLY"
    subject = "Personal research reading copy" if live else "Deterministic layout test"
    regions = {n:[tuple(box) for _,box,_ in entries] for n,entries in plans.items()}
    bibliography = {n:[tuple(box) for role,box,_ in entries if role=="bibliography"]
                    for n,entries in plans.items()}
    with pdf.open(source) as original,pdf.open(temp) as zh:
        with pdf.open() as dual:
            for sp,zp in zip(original,zh,strict=True):
                w,h=sp.rect.width,sp.rect.height
                page=dual.new_page(width=2*w,height=h)
                page.show_pdf_page(pdf.Rect(0,0,w,h),original,sp.number)
                page.show_pdf_page(pdf.Rect(w,0,2*w,h),zh,zp.number)
            rebuild_links(source,dual,regions,whole,("left","right"),bibliography)
            dual.set_metadata({"title":f"{source.stem} - {label} English and Chinese","subject":subject})
            dual.save(outputs[1],garbage=4,deflate=True)
        rebuild_links(source,zh,regions,whole,("mono",),bibliography)
        zh.set_metadata({"title":f"{source.stem} - {label} Chinese","subject":subject})
        zh.save(outputs[0],garbage=4,deflate=True)
        for name,path,sides in (("mono",outputs[0],("mono",)),
                                ("dual",outputs[1],("left","right"))):
            compression=compact(path)
            proof=verify_restored(source,path,regions,whole,sides,bibliography)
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
