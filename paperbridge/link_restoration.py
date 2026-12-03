"""Restore only PDF links whose click and destination positions can be proved."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from hashlib import file_digest
from io import BytesIO

import pymupdf as pdf
from pypdf.generic import FloatObject, TextStringObject

from paperbridge.link_citations import citation_groups, citation_match, numbered_entries
from paperbridge.link_objects import LinkError, PageGeometry, read_links, within


TOLERANCE = .015


def close(a, b):
    return len(a) == len(b) and all(abs(x-y) <= TOLERANCE for x, y in zip(a, b))


def shift(rect, offset):
    return rect[0]+offset, rect[1], rect[2]+offset, rect[3]


def inside(point, box):
    return (box[0]-TOLERANCE <= point[0] <= box[2]+TOLERANCE
            and box[1]-TOLERANCE <= point[1] <= box[3]+TOLERANCE)


def source_sha(path):
    with open(path, "rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def visible_glyphs(page):
    glyphs = []
    rotation = page.rotation_matrix
    for span in page.get_texttrace():
        if span["type"] == 3:
            continue
        for code, _, _, box in span["chars"]:
            if 32 < code <= 0x10ffff and not chr(code).isspace():
                x0,y0,x1,y1 = pdf.Rect(box)*rotation
                glyphs.append(((x0+x1)/2, (y0+y1)/2, chr(code), x0,y0,x1,y1))
    return glyphs


def selected(glyphs, rect):
    return [g for g in glyphs if inside(g[:2], rect)]


def glyph_identity(left, right, offset):
    if len(left) != len(right):
        return False
    candidates = list(right)
    for x,y,letter,*bounds in left:
        found = next((i for i, g in enumerate(candidates) if g[2] == letter
                      and close((x+offset,y),g[:2])), None)
        if found is None:
            return False
        candidates.pop(found)
    return True


def nearby_glyphs(glyphs, point):
    x, y = point
    return selected(glyphs, (x-5, y-3, x+100, y+15))


def placements(source_geometry, output_geometry, sides):
    if len(source_geometry) != len(output_geometry):
        raise LinkError("source/output page count differs")
    output = {}
    for i, (source, target) in enumerate(zip(source_geometry, output_geometry, strict=True)):
        _, _, w, h = source.viewport
        if (target.rotation != 0 or target.unit != 1
                or target.crop[:2] != (0,0) or target.crop != target.media):
            raise LinkError(f"unsupported output placement on page {i+1}")
        if not close(target.viewport, (0, 0, w*(2 if sides == ("left","right") else 1), h)):
            raise LinkError(f"unproven sheet geometry on page {i+1}")
        output[i] = {"left": 0, "right": w, "mono": 0}
    return output


@dataclass(frozen=True)
class PlacedLink:
    source: object
    side: str
    rect: tuple
    point: tuple | None
    anchor_method: str
    anchor_glyphs: str
    target_glyphs: str
    target_method: str | None
    citation: tuple | None


def protected_click(link, original, regions):
    if not original:
        return None
    for region in regions:
        if not all(within(g[3:], region, .03) for g in original):
            continue
        a,b=link.rect, region
        clipped = (max(a[0],b[0]),max(a[1],b[1]),min(a[2],b[2]),min(a[3],b[3]))
        if not within(clipped,region,0):
            continue
        covered = (clipped[2]-clipped[0])*(clipped[3]-clipped[1])
        if covered >= .8*(a[2]-a[0])*(a[3]-a[1]):
            return clipped
    return None


def citation_target(entries, target, number, regions):
    x,y = target.point
    # A citation's raw destination is tied to a nearby, unique labelled entry.
    # Look at the actual source object location, never at its destination name.
    candidates = [(bounds,region) for entry,bounds,label in entries
                  if entry==number and x-4 <= bounds[0] <= x+100 and y-6 <= bounds[1] <= y+18
                  for region in regions if all(within(a,region,.03) for a in label)]
    if len(candidates)!=1:
        raise LinkError("numeric citation original bibliography label unverified")
    return candidates[0][1]


def candidate(source, output, link, side, offsets, regions, whole, glyphs, citations, bibliography):
    """Derive eligible link geometry anew from raw source and actual page content."""
    i = link.page
    offset = offsets[i][side]
    old = selected(glyphs[0][i], link.rect)
    new_rect = shift(link.rect, offset)
    local_regions = regions.get(i+1, ())
    number = citation = None
    visual_placement = side == "left" or i+1 in whole or any(
        within(link.rect, r) for r in local_regions)
    if visual_placement:
        new = selected(glyphs[1][i], new_rect)
        if not glyph_identity(old, new, offset):
            raise LinkError("unchanged click glyph correspondence failed")
        if not old:
            o, n = source[i], output[i]
            a = o.get_pixmap(clip=pdf.Rect(link.rect), annots=False)
            b = n.get_pixmap(clip=pdf.Rect(new_rect), annots=False)
            if (a.width, a.height, a.samples) != (b.width, b.height, b.samples):
                raise LinkError("unproven non-text click region")
        method = "original left" if side == "left" else "protected source rectangle"
    elif clipped := protected_click(link, old, local_regions):
        new_rect = shift(clipped,offset)
        if not glyph_identity(old, selected(glyphs[1][i], new_rect), offset):
            raise LinkError("clipped protected click has unrelated or missing glyphs")
        method = "protected glyphs with clipped padding"
    elif link.uri and "".join(g[2] for g in old) == link.uri:
        viewport = pdf.Rect(shift(tuple(source[i].rect),offset))
        hits = output[i].search_for(link.uri,clip=viewport)
        if len(hits)!=1 or "".join(g[2] for g in selected(glyphs[1][i],hits[0])) != link.uri:
            raise LinkError("visible URI click is missing, repeated or includes other glyphs")
        new_rect = tuple(hits[0])
        method = "unique unchanged URI glyphs"
    elif link.destination and source[i].rotation == 0:
        viewport = shift(tuple(source[i].rect),offset)
        for key,page,box in (("source",source[i],source[i].rect),(side,output[i],pdf.Rect(viewport))):
            if (i,key) not in citations:
                citations[i,key] = citation_groups(page,box)
        new_rect,number,citation = citation_match(link,old,citations[i,"source"],citations[i,side],
                                                 glyphs[1][i],viewport,selected)
        method = "unique numeric citation glyphs"
    else:
        raise LinkError("translated anchor cannot be uniquely mapped")

    target = link.destination
    point = None
    contents = ""
    target_method = None
    if target:
        if target.kind != "/XYZ" or target.point is None or (target.parameters[2] or 0) < 0:
            raise LinkError("unproven destination viewport semantics")
        if not inside(target.point, source[target.page].rect):
            raise LinkError("destination outside source viewport")
        dst_offset = offsets[target.page][side]
        point = target.point[0]+dst_offset, target.point[1]
        native_regions = regions.get(target.page+1, ())
        entry_region = None
        if number is not None:
            page = source[target.page]
            key = (target.page,"bibliography")
            if key not in citations:
                citations[key] = list(numbered_entries(page))
            references = ((tuple(page.rect),) if target.page+1 in whole
                          else bibliography.get(target.page+1, ()))
            entry_region = citation_target(citations[key],target,number,references)
        protected = target.page+1 in whole or any(inside(target.point,r) for r in native_regions)
        origin = number is None and target.point == (0,0)
        if side != "left" and not protected and entry_region is None and not origin:
            raise LinkError("translated destination position unverified")
        base = nearby_glyphs(glyphs[0][target.page], target.point)
        mapped = nearby_glyphs(glyphs[1][target.page], point)
        target_method = "native target position"
        if entry_region is not None and not protected and side != "left":
            base = [g for g in base if inside(g[:2],entry_region)]
            mapped = [g for g in mapped if inside(g[:2],shift(entry_region,dst_offset))]
            target_method = "unique bibliography label in preserved region"
        if not base and side == "left":
            x,y = target.point
            window = (x-75,y-55,x+175,y+115)
            base = selected(glyphs[0][target.page],window)
            mapped = selected(glyphs[1][target.page],shift(window,dst_offset))
            target_method = "retained original target viewport"
        if origin:
            target_method = "explicit source page origin"
        elif not base:
            raise LinkError("destination lacks nearby original content")
        if not origin and not glyph_identity(base, mapped, dst_offset):
            raise LinkError("destination content correspondence failed")
        contents = "".join(g[2] for g in base)
    return PlacedLink(link, side, new_rect, point, method, "".join(g[2] for g in old),
                      contents, target_method, citation)


def plan_links(source_path, target, regions, whole, sides, bibliography=None):
    source_geometry, links, refused = read_links(source_path)
    target_geometry = [PageGeometry(tuple(p.mediabox), tuple(p.cropbox), p.rotation, 1) for p in target]
    offsets = placements(source_geometry, target_geometry, sides)
    rows, skips = [], []
    bibliography = bibliography or {}
    with pdf.open(source_path) as source:
        if any(not close(tuple(page.rect), g.viewport) for page, g in zip(source, source_geometry, strict=True)):
            raise LinkError("visual geometry disagrees with PDF geometry")
        glyphs = ([visible_glyphs(p) for p in source], [visible_glyphs(p) for p in target]) if links else ((), ())
        citations = {}
        for side in sides:
            skips.extend({**row, "side":side} for row in refused)
            occupied = defaultdict(list)
            for link in links:
                try:
                    row = candidate(source, target, link, side, offsets, regions, whole, glyphs, citations, bibliography)
                    if any(close(box, row.rect) for box in occupied[link.page]):
                        raise LinkError("ambiguous duplicate click rectangle")
                    occupied[link.page].append(row.rect)
                    rows.append(row)
                except LinkError as error:
                    skips.append({"page":link.page,"object":link.object,"side":side,"reason":str(error)})
    return rows, skips


def pdf_value(value):
    if isinstance(value, (tuple, list)):
        return "[" + " ".join(pdf_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "<<" + " ".join(f"{k} {pdf_value(v)}" for k,v in value.items()) + ">>"
    if value is None:
        return "null"
    if isinstance(value, str) and value.startswith("/"):
        return value
    return FloatObject(value).myrepr()


def insert_link(page, row, target_geometry):
    # Locate the allocated object by the page's actual annotation references.
    # The provisional link's coordinates/action are discarded.
    before = {(xref, kind) for xref,kind,_ in page.annot_xrefs()}
    page.insert_link({"kind":pdf.LINK_GOTO, "from":pdf.Rect(row.rect),
                      "page":page.number, "to":pdf.Point(0,0)})
    after = {(xref, kind) for xref,kind,_ in page.annot_xrefs()}
    added = after-before
    if before-after or len(added) != 1 or next(iter(added))[1] != pdf.PDF_ANNOT_LINK:
        raise LinkError("unable to identify newly attached link annotation")
    xref = next(iter(added))[0]
    target = row.source.destination
    if target:
        page_ref = page.parent.page_xref(target.page)
        x,y = target_geometry[target.page].pdf_point(*row.point)
        zoom = pdf_value(target.parameters[2])
        action = f"/Dest [{page_ref} 0 R /XYZ {pdf_value(x)} {pdf_value(y)} {zoom}]"
    else:
        text = TextStringObject(row.source.uri)
        stream = BytesIO()
        text.write_to_stream(stream)
        action = f"/A <</S /URI /URI {stream.getvalue().decode('ascii')}>>"
    rect = pdf_value(target_geometry[page.number].pdf_rect(row.rect))
    attrs = " ".join(f"{k} {pdf_value(v)}" for k,v in row.source.appearance.items())
    page.parent.update_object(xref, f"<</Type /Annot /Subtype /Link /Rect {rect} {action} {attrs}>>")


def rebuild_links(source_path, target, regions, whole, sides, bibliography=None):
    rows, skips = plan_links(source_path, target, regions, whole, sides, bibliography)
    geometry = [PageGeometry(tuple(p.mediabox), tuple(p.cropbox), 0, 1) for p in target]
    for row in rows:
        insert_link(target[row.source.page], row, geometry)
    return rows, skips


def verify_restored(source_path, target_path, regions, whole, sides, bibliography=None):
    """Reopen the serialized PDF; no writer receipt or generated positions are trusted."""
    source_geometry, _, _ = read_links(source_path)
    target_geometry, actual, malformed = read_links(target_path)
    offsets = placements(source_geometry, target_geometry, sides)
    if malformed:
        raise LinkError(f"malformed output link: {malformed[0]}")
    with pdf.open(target_path) as target:
        if any(not close(tuple(page.rect), g.viewport) for page, g in zip(target, target_geometry, strict=True)):
            raise LinkError("output PDF geometry disagrees with visible sheet")
        expected, skips = plan_links(source_path, target, regions, whole, sides, bibliography)
    groups = defaultdict(list)
    for link in actual:
        groups[link.page].append(link)
    matches = []
    for row in expected:
        indexed = groups[row.source.page]
        found = [i for i,link in enumerate(indexed) if close(link.rect, row.rect)]
        if len(found) != 1:
            raise LinkError(f"missing, duplicate or displaced click region on page {row.source.page+1}")
        live = indexed.pop(found[0])
        original = row.source.destination
        dest = live.destination
        if original:
            if dest is None or dest.page != original.page or dest.kind != original.kind or dest.point is None:
                raise LinkError(f"wrong or dangling destination for source {row.source.object}")
            offset = offsets[dest.page][row.side]
            if not offset-TOLERANCE <= dest.point[0] <= offset+source_geometry[dest.page].viewport[2]+TOLERANCE:
                raise LinkError(f"destination on wrong bilingual side for source {row.source.object}")
            if not close(dest.point, row.point) or dest.parameters[-1] != original.parameters[-1]:
                raise LinkError(f"incorrect target coordinates or viewport for source {row.source.object}")
        elif live.uri != row.source.uri:
            raise LinkError("URI changed")
        if live.appearance != row.source.appearance:
            raise LinkError("link appearance changed")
        matches.append({**asdict(row),"output_object":live.object})
    if any(groups.values()):
        raise LinkError("unexpected extra link annotation or unsafe click rectangle")
    return {"source_sha256":source_sha(source_path),"output_sha256":source_sha(target_path),
            "matches":matches,"skipped":skips}


def skip_counts(skips, side):
    return dict(Counter(row["reason"] for row in skips if row["side"] == side))
