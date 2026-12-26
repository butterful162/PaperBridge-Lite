"""One source-bound native fraction per affected page of a completed API pair."""
from collections import Counter
import re

import pymupdf as pdf

from native_inline_math import box, fraction, trace_digest, verify
from preserve import delta, erase, matches_glyphs, occurrences, paint, verify_isolation
from service import MARKERS, fingerprint


def require(ok, message):
    if not ok:
        raise ValueError("Native API fraction: "+message)


def text(rows):
    return "".join(chr(key[0]) for key, _ in rows)


def indexed_shape(top, bottom, rule):
    """Two function calls with the same indexed argument, separated by one rule."""
    left, right, width = rule
    y = left[1]
    if not width or not 0 < width < 1 or left[0] >= right[0]:
        return False
    a, b = (re.fullmatch(r"[A-Za-z]+\(([A-Za-z][A-Za-z0-9])\)",text(r)) for r in (top,bottom))
    if not a or not b or a[1]!=b[1]:
        return False
    for rows, sign in ((top,-1),(bottom,1)):
        positions = [v for _,v in rows]
        _, base, size = positions[0][:3]
        sub = positions[-2]
        if not (0 < sub[2] < size and 0 < sub[1]-base < size/2
                and left[0]-.01 <= positions[0][0] < positions[-1][0] < right[0]
                and all(u[0]<v[0] for u,v in zip(positions,positions[1:]))
                and all(width/2 < sign*(v[1]-y) < size*1.6 for v in positions)
                and all(abs(v[1]-base)<.01 and abs(v[2]-size)<.01
                        for v in positions[:-2]+positions[-1:])):
            return False
    return True


def indexed_fractions(page, offset=0):
    """Keep rule-relative geometry, including repeated expressions on one page."""
    rows = [(k,v) for k,v in occurrences(page) if v[0]>=offset and not chr(k[0]).isspace()]
    stream = text(rows)
    rules = None
    for m in re.finditer(r"\(([A-Za-z][A-Za-z0-9])\)[A-Za-z]+\(\1\)",stream):
        if rules is None:
            rules = [(tuple(i[1]),tuple(i[2]),d["width"]) for d in page.get_drawings()
                     for i in d["items"] if i[0]=="l" and i[1].y==i[2].y and i[1].x>=offset]
        mid = m.start()+4
        bottom = rows[mid:m.end()]
        for rule in rules:
            (x,y),end,_ = rule
            if not (rows[m.start()][1][1]<y<bottom[0][1][1] and abs(bottom[0][1][0]-x)<end[0]-x):
                continue
            start = m.start()
            while start and stream[start-1].isalpha() and x-.01<=rows[start-1][1][0]<rows[start][1][0]:
                if abs(rows[start-1][1][1]-rows[start][1][1])>=.01:
                    break
                start -= 1
            top = rows[start:mid]
            if indexed_shape(top,bottom,rule):
                shape = [end[0]-x,rule[2]]
                for line in (top,bottom):
                    # Font subsetting may round advances inside a function name.
                    # Bind its start and the full indexed argument to the rule.
                    for _,v in line[:1]+line[-4:]:
                        shape.extend((v[0]-x,v[1]-y,v[2]))
                yield text(top)+"/"+text(bottom), shape
                break


def fraction_faults(source, mono, dual):
    expected = list(indexed_fractions(source))
    if not expected:
        return {}
    faults = {}
    for side,page,x in (("mono",mono,0),("right",dual,source.rect.width)):
        actual = list(indexed_fractions(page,x))
        missing = Counter()
        for name,shape in expected:
            for i,(key,values) in enumerate(actual):
                if key==name and all(abs(a-b)<=.001 for a,b in zip(shape,values,strict=True)):
                    actual.pop(i)
                    break
            else:
                missing[name] += 1
        if missing:
            faults[side] = dict(missing)
    return faults


def fragment(source, target, spec):
    a, b = spec["source_fragment"], spec["target_fragment"]
    markers = MARKERS.markers(a)
    require(source.count(a)==target.count(b)==1 and markers and markers==MARKERS.markers(b)
            and all(source.count(m)==target.count(m)==1 for m in markers)
            and MARKERS.markers(source)==MARKERS.markers(target), "ambiguous slots")
    # Only the paired delimiters around the first slot may differ.
    if len(markers)==1:
        require(a==b==markers[0] and re.fullmatch(r"[≥≤=<>][0-9A-Za-z]+",spec["suffix"]),
                "single slot requires the complete adjacent comparison")
    elif len(markers)==4:
        u,v,w,z = map(re.escape,markers)
        require(a==b and not spec["suffix"] and
                re.fullmatch(u+r"\(([A-Za-z])"+v+r"\) +"+w+r"\(\1"+z+r"\)",a),
                "unsupported indexed slots")
    else:
        require(len(markers)==2 and not spec["suffix"] and
                all(f in [left+markers[0]+right+markers[1] for left,right in ("()","（）")]
                    for f in (a,b)), "unsupported bracket structure")
    return len(markers)==1


def anchored(page, logical, part, rows, suffix):
    """Require the physical sequence between both sealed prose anchors, in reading order."""
    before, after = logical.split(part)
    left = re.split(r"\{[^{}]+\}",before)[-1].replace(" ","")[-8:]
    right = re.split(r"\{[^{}]+\}",after)[0].replace(" ","")[:6]
    stream = [row for row in occurrences(page,normalize_fonts=True) if not chr(row[0][0]).isspace()]
    content = text(stream)
    needle = left+text(rows)+suffix+right
    enough = min(len(left),len(right))>=3
    if len(MARKERS.markers(part))==4:
        enough = min(len(left),len(right))>=2 and len(left)+len(right)>=6
    require(enough and content.count(needle)==1, "formula context missing or ambiguous")
    start = content.index(needle)+len(left)
    require(stream[start:start+len(rows)]==rows, "wrong occurrence")
    return stream[start+len(rows):start+len(rows)+len(suffix)]


def geometry(original, parent, source, target, spec):
    require(spec["source_candidate_sha256"]==fingerprint([source,target]), "unit changed")
    single = fragment(source,target,spec)
    indexed = len(MARKERS.markers(spec["source_fragment"]))==4
    src, change = box(spec["source_box"]), box(spec["change_box"])
    shift = spec["delta"]
    require(len(shift)==2 and all(type(x) is int for x in shift)
            and all(x==int(x) for x in (*src,*change)), "nonintegral placement")
    dest = src + pdf.Rect(*shift,*shift)
    require(original.rect==parent.rect and not original.rotation and not parent.rotation
            and original.rect.contains(src) and parent.rect.contains(change)
            and change.contains(dest) and (indexed or not src.intersects(change)), "invalid bounds")
    a = occurrences(original,src,normalize_fonts=True)
    b = occurrences(parent,change,normalize_fonts=True)
    num, den = spec["numerator"],spec["denominator"]
    require(num and den and text(a)==num+den
            and trace_digest(b)==spec["observed_trace_sha256"], "incomplete source or target")
    rule, end, width = fraction(original,src,[num,den],ink_rows=True)
    require(rule[0]<end[0] and width<1 and src.width-(end[0]-rule[0])<=5
            and change.width<=2*src.width and change.height<=src.height+4, "loose fraction bounds")
    literals = set()
    if indexed:
        b = [row for row in b if row[0][0]!=32]
        require(indexed_shape(a[:len(num)],a[len(num):],(rule,end,width))
                and num[-3]==spec["source_fragment"].split("(")[1][0]
                and pdf.Point(rule) in change and pdf.Point(end) in change
                and all(u[1][0]<v[1][0] for u,v in zip(b,b[1:])), "indexed fraction geometry")
        # The literal base and parentheses may use the prose font. All four
        # marker spans must keep their original glyph identities.
        literals = {n-i for n in (len(num),len(a)) for i in (4,3,1)}
    require(len(a)==len(b), "incomplete target")
    for i,((ka,va),(kb,vb)) in enumerate(zip(a,b,strict=True)):
        require(ka==kb or (i in literals and ka[0]==kb[0])
                or (not single and not indexed and (chr(ka[0]),chr(kb[0])) in (("(","（"),(")","）"))),
                "formula glyph changed")
    suffix = spec["suffix"]
    first = anchored(original,source,spec["source_fragment"],a,suffix)
    last = anchored(parent,target,spec["target_fragment"],b,suffix)
    if single:
        # One opaque slot is admissible only with the same numerator, powers,
        # denominator and adjacent comparison translated together in the faulty PDF.
        require(last and first[0][1][0]>src.x1 and last[0][1][0]>change.x1,
                "comparison would be covered")
        for (ka,va),(kb,vb) in zip(a+first,b+last,strict=True):
            require(ka==kb and abs(va[2]-vb[2])<.001 and
                    all(abs(vb[i]-va[i]-shift[i])<=.5 for i in (0,1)), "single-slot geometry")
    elif not indexed:
        require(num.startswith("(") and num.count("(")==num.count(")")==1 and ")" in num[2:-1]
                and spec["source_fragment"].startswith("(") and text(b).startswith(spec["target_fragment"][0]),
                "brackets do not enclose the numerator factor")
    # Center the carrier on the observed ink, never on an arbitrary free area.
    for axis in (0,1):
        limits = [v[axis+3] for _,v in b]+[v[axis+5] for _,v in b]
        require(abs(min(limits)+max(limits)-dest[axis]-dest[axis+2])<4, "unbound placement")
    return src, change, dest, (rule,end,width)


def account_spaces(page, spec, mapping):
    """Derive F01 use counts only for proven U+0020 separators in a four-slot cut.

    Called on the parent in both the worker and the independent verifier. The
    original mapping stays sealed there. All surviving origins remain mandatory.
    """
    from pdf_readback import font_key
    if len(MARKERS.markers(spec["source_fragment"]))!=4:
        return []
    area = box(spec["change_box"])
    spaces = [(k,v) for k,v in occurrences(page) if k[0]==32]
    changes = []
    seen = set()
    for repair in mapping["repairs"]:
        for change in repair["changes"]:
            if change["unicode"]!="0020":
                continue
            for use in change["uses"]:
                if use["page"]!=spec["page"]:
                    continue
                key = font_key(use["font"]),change["gid"]
                origins = {v[:2] for k,v in spaces if (font_key(k[2]),k[1])==key}
                removed = sorted(pt for pt in origins if pdf.Point(pt) in area)
                if not removed:
                    continue
                require(key not in seen and len(removed)<len(origins)==use["origins"],
                        "ambiguous mapped separators")
                seen.add(key)
                use["origins"] -= len(removed)
                changes.append(dict(font=use["font"],gid=key[1],before=len(origins),
                                    removed=[list(pt) for pt in removed],after=use["origins"]))
    return changes


def isolate(doc, page, area):
    """Use a narrow interior cut for tight baselines, with the full isolation proof."""
    with pdf.open() as carrier, pdf.open() as cleared:
        for view in (carrier,cleared):
            view.insert_pdf(doc,from_page=page.number,to_page=page.number,links=False,annots=False)
        crop = carrier[0]
        crop.clip_to_rect(area)
        for _,row in occurrences(crop):
            x,y = row[:2]
            if pdf.Point(x,y) not in area:
                erase(crop,pdf.Rect(row[3],y-row[2]/2,row[5],y),images=0,graphics=0)
        erase(cleared[0],area+pdf.Rect(0,2,0,-2),images=0,graphics=1)
        blob = carrier.tobytes(no_new_id=True,garbage=4,deflate=True)
        proof = verify_isolation(page,page,area,blob,cleared.tobytes())
        require(proof and proof["pixel_checks_exact"], "isolation failed")
        return blob,proof


def without_rule(page, rule):
    left,right,width = rule
    area = pdf.Rect(left[0]-1,left[1]-width-0.2,right[0]+1,left[1]+width+0.2)
    lines = [(tuple(i[1]),tuple(i[2]),d["width"]) for d in page.get_drawings()
             for i in d["items"] if i[0]=="l" and i[1] in area and i[2] in area]
    require(lines==[rule], "stale vector rule mismatch")
    page.add_redact_annot(area,fill=False,cross_out=False)
    page.apply_redactions(images=0,graphics=1,text=1)
    return area


def repair(doc, page, source, target, spec):
    original = doc[spec["page"]-1]
    src, change, dest, rule = geometry(original,page,source,target,spec)
    carrier, proof = isolate(doc,original,src)
    without_rule(page,rule)
    erase(page,change+pdf.Rect(1,3,-1,-2),images=0,graphics=0)
    require(not occurrences(page,change) and all(paint(page,change,scale=k).min()==255 for k in (1,2,3)),
            "residual ink")
    with pdf.open(stream=carrier,filetype="pdf") as native:
        page.show_pdf_page(dest,native,0,clip=src)
    return dict(isolation=proof,placed=verify(original,page,spec,ink_rows=True))


def compare_page(original, old, new, source, target, spec, *, left_count=0):
    """Rebuild the expected clearance independently. No tolerance outside the edit."""
    src, change, dest, rule = geometry(original,old,source,target,spec)
    placed = verify(original,new,spec,ink_rows=True)
    with pdf.open() as clean:
        clean.insert_pdf(old.parent,from_page=old.number,to_page=old.number,links=False,annots=False)
        ref = clean[0]
        strip = without_rule(ref,rule)
        nearby = [(key,v) for key,v in occurrences(old,normalize_fonts=True)
                  if pdf.Point(v[:2]) not in change]
        # CropBox clips paint but get_texttrace still returns the verified left prefix.
        actual = [(key,v) for key,v in occurrences(new,normalize_fonts=True)[left_count:]
                  if pdf.Point(v[:2]) not in dest]
        require(matches_glyphs(nearby,actual), "adjacent glyphs changed")
        exterior = []
        for k in (1,2,3):
            before, cleared, after = [paint(page,scale=k).copy() for page in (old,ref,new)]
            def rect(area):
                x0,y0,x1,y1 = (area*pdf.Matrix(k,k)).irect
                return slice(y0,y1),slice(x0,x1)
            before[rect(strip)] = cleared[rect(strip)]
            require(delta(before,cleared)==0, "rule removal changed other graphics")
            after[rect(dest)] = 255
            require(after[rect(change)].min()==255, "residual material")
            cleared[rect(change)] = 255
            exterior.append(delta(cleared,after))
        require(not any(exterior), "adjacent pixels changed")
    return dict(placed=placed,rule_cut=list(strip),neighbors=len(nearby),exterior_1_2_3=exterior)
