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

from native_regions import native_form, occurrences, remove_complement
from paperbridge.links import clean_link, insert_preserved_link, verify_links

REF = re.compile(r"(?i)(?:\d+\.?\s+)?(?:References|Bibliography)")
END = re.compile(r"(?i)(?:[A-Z0-9]+\.?\s+)?(?:Appendix|Appendices|Supplementary(?: Materials?)?)"
                 r"(?:\s+[A-Z0-9]|\s*[:.]\s*.+)?")
SECTION = re.compile(r"(?:[A-Z]|\d+(?:\.\d+)*)\.\s+[A-Z][^.!?]{2,80}")
ENTRY = re.compile(r"(?m)^\s*(?:\[\d+\]|\d+\.)\s+(?=[A-Za-z])")
AUTHOR = re.compile(r"(?m)^[A-Z][\w’'-]+,\s+[A-Z]\..*\b(?:19|20)\d\d\b")
CAPTION = re.compile(r"(?i)^\s*(?:Fig(?:ure)?\.?|Table)\s*\d+\s*[:.]")
LISTING = re.compile(r"(?i)^\s*(?:Code\s+)?Listing\s*\d+\s*[:.]")


def bibliography(document):
    regions, whole, appendix, unresolved = {}, [], [], []
    active = False
    for p in document:
        rows = []
        for block in p.get_text("dict")["blocks"]:
            block_lines = block.get("lines", [])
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
        original, current = source[page_number - 1], working[page_number - 1]
        if (box.is_empty or not original.rect.contains(box)
                or (box & pdf.Rect(refusal["rect"])).get_area() < .9 * box.get_area()
                or any(box.intersects(pdf.Rect(c)) for c in captions[page_number])
                or any(box.intersects(old) for _, old, _ in plans.get(page_number, ()))):
            raise ValueError("Bound region overlaps protected or caption paint, or its boundary is unproved")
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
        with pdf.open(stream=carrier, filetype="pdf") as native, pdf.open(stream=cut, filetype="pdf") as cleared:
            reference = occurrences(original, box)
            actual = occurrences(native[0])
            if (not reference or len(reference) != len(actual)
                    or [key for key, _ in reference] != [key for key, _ in actual]
                    or native[0].get_text(clip=box) != text):
                raise ValueError("Bound region changes original text or glyph identity")
            movement = max(abs(a - b) for (_, left), (_, right) in zip(reference, actual, strict=True)
                           for a, b in zip(left, right, strict=True))
            if movement > .001 or occurrences(cleared[0], box):
                raise ValueError("Bound region moves original glyphs or leaves text behind")
            for scale in (1, 2, 3):
                if (outside(native[0], box, scale=scale).min() != 255
                        or delta(paint(original, box, scale=scale), paint(native[0], box, scale=scale)) != 0
                        or paint(cleared[0], box, scale=scale).min() != 255
                        or delta(outside(current, box, scale=scale),
                                 outside(cleared[0], box, scale=scale)) != 0):
                    raise ValueError("Bound region changes original or adjacent paint")
            evidence.append({**item, "carrier_origin": origin, "carrier_sha256": sha256(carrier).hexdigest(),
                             "glyph_count": len(actual), "max_glyph_delta_pt": movement,
                             "pixel_check_scales": [1, 2, 3], "pixel_checks_exact": True})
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
            external=[r for role,r in detected if role.endswith("_caption")]
            external.extend(pdf.Rect(b[:4]) for b in page.get_text("blocks") if b[6]==0 and CAPTION.match(b[4]))
            code, code_captions = listings(page)
            external.extend(code_captions)
            captions[n]=[list(r) for r in external]
            areas=[(role,r) for role,r in detected if role in ("figure","table")]
            areas.extend(("bibliography",r) for r in mixed.get(n,[]))
            areas.extend(("listing",r) for r in code)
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
                        plans.setdefault(n,[]).append((role,box,native))
                        replace_page(working, page.number, replacement)
                        break
                    reasons.append(error)
                else:
                    refusals.append({"page":n,"role":role,"rect":list(bounds),"reasons":sorted(set(reasons))})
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
                if paint(page,box).min()!=255 or any(pdf.Point(v[:2]) in box for _,v in occurrences(page)):
                    raise ValueError(f"Page {n} {role} position is occupied after typesetting")
                with pdf.open(stream=data,filetype="pdf") as carrier:
                    page.show_pdf_page(box,carrier,0,clip=box)
                if not equivalent_paint(original[n-1], page, box):
                    raise ValueError(f"Page {n} {role} restored paint differs")
        if lines:
            from live import paint_lines

            paint_lines(output, lines, candidates, font_dir)
        output.save(target,garbage=4,deflate=True)


def add_links(source, target, translated, plans, whole, *, english=False, offset=0):
    rows, skipped = [], {}
    page_map = {p.number: p.number for p in source}
    for page in source:
        for raw in page.get_links():
            link = clean_link(source, raw)
            origin = raw["from"]
            internal = raw["kind"] in (pdf.LINK_GOTO, pdf.LINK_NAMED)
            reason = None
            if internal and (raw.get("page") not in page_map or not isinstance(raw.get("to"),pdf.Point)):
                reason = "unresolved internal destination"
            elif not internal and (raw["kind"] != pdf.LINK_URI
                                   or not re.match(r"(?i)^(https?://|mailto:)",raw.get("uri",""))):
                reason = "unsupported action"
            elif any(kind=="xref" for kind,_ in link["appearance"].values()):
                reason = "indirect link appearance"
            if not reason and not english and page.number+1 not in whole and not any(
                    box.contains(origin) for _,box,_ in plans.get(page.number+1,[])):
                translated_page = translated[page.number]
                anchor = raw.get("uri","") if not internal else " ".join(page.get_text(clip=origin).split())
                if internal and not re.fullmatch(r"\[(?:\d+(?:\s*,\s*\d+)*)\]|(?:Figure|Fig\.?|Table|Section)\s+\d+[.\d]*",anchor):
                    anchor = ""
                # An unchanged, unique visible anchor can move with reflow.
                hits = translated_page.search_for(anchor) if anchor else []
                if len(hits)==1 and " ".join(translated_page.get_text(clip=hits[0]).split())==anchor:
                    origin=hits[0]
                else:
                    reason="translated anchor cannot be uniquely mapped"
            if not reason and internal and not english and raw["page"]+1 not in whole and not any(
                    raw["to"] in padded(box, 2) for _,box,_ in plans.get(raw["page"]+1,[])):
                reason="translated destination position unverified"
            if reason:
                skipped[reason]=skipped.get(reason,0)+1
                continue
            rect=origin+pdf.Rect(offset,0,offset,0)
            if internal and offset:
                link["to"][0]+=offset
            insert_preserved_link(target[page.number],link,rect,page_map)
            rows.append({"source":link,"output_page":page.number,"rectangles":[list(rect)],
                         "anchor_method":"original left" if english else "verified translated side"})
    return rows,skipped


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
    with pdf.open(source) as original,pdf.open(temp) as zh:
        with pdf.open() as dual:
            for sp,zp in zip(original,zh,strict=True):
                w,h=sp.rect.width,sp.rect.height
                page=dual.new_page(width=2*w,height=h)
                page.show_pdf_page(pdf.Rect(0,0,w,h),original,sp.number)
                page.show_pdf_page(pdf.Rect(w,0,2*w,h),zh,zp.number)
            left,left_skips=add_links(original,dual,zh,plans,whole,english=True)
            # The runner accepts standard fixed-size paper pages; different
            # source widths would require per-page annotation destinations.
            right,right_skips=[],{"mixed widths":sum(len(p.get_links()) for p in original)}
            if all(p.rect.width==original[0].rect.width for p in original):
                right,right_skips=add_links(original,dual,zh,plans,whole,offset=original[0].rect.width)
            dual.set_metadata({"title":f"{source.stem} - {label} English and Chinese","subject":subject})
            dual.save(outputs[1],garbage=4,deflate=True)
        mono,mono_skips=add_links(original,zh,zh,plans,whole)
        zh.set_metadata({"title":f"{source.stem} - {label} Chinese","subject":subject})
        zh.save(outputs[0],garbage=4,deflate=True)
        page_map={p.number:p.number for p in original}
        for name,path,links,skips in (("mono",outputs[0],mono,mono_skips),
                                     ("dual",outputs[1],left+right,{"left":left_skips,"right":right_skips})):
            compression=compact(path)
            with pdf.open(path) as final:
                verified=verify_links(final,None,links,page_map)
                if sum(len(p.get_links()) for p in final)!=len(verified):
                    raise ValueError("Unexpected extra link")
            result[name]={"verified_links":len(verified),"skipped_links":skips,"compression":compression}
        result["upstream_regions"]=[]
        with pdf.open(outputs[0]) as final:
            for refusal in refusals:
                n=refusal["page"]-1
                b=pdf.Rect(pdf.Rect(refusal["rect"]).irect)
                exact=delta(paint(original[n],b),paint(final[n],b))<=2 and (
                    original[n].get_text(clip=b)==final[n].get_text(clip=b))
                result["upstream_regions"].append({**refusal,"post_layout_preserved":exact})
        result["dual"]["left_links"]=len(left)
        result["dual"]["right_links"]=len(right)
    (folder/"finishing.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    temp.unlink()
