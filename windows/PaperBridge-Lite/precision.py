"""Certify only attributable exterior TJ rounding. Never write the control stream."""
from hashlib import sha256
from io import BytesIO
import re

import pymupdf as pdf
from pypdf.generic import ArrayObject, ByteStringObject, FloatObject, NumberObject
from pypdf.errors import PdfReadError

from native_regions import occurrences


# Restrict the witness to unambiguous simple text arrays. Nested strings,
# comments and non-text arrays are not candidates for substitution.
_ARRAY = re.compile(rb"\[(?:[\s+\d.-]|<[\dA-Fa-f\s]*>|\((?:\\.|[^()\\])*\))*\]\s*TJ", re.S)


def arrays(stream):
    rows = {}
    for match in _ARRAY.finditer(stream):
        raw = match.group()
        array = ArrayObject.read_from_stream(BytesIO(raw), None, forced_encoding="bytes")
        if not all(isinstance(t, (ByteStringObject, NumberObject, FloatObject)) for t in array):
            continue
        key = tuple(bytes(t) if isinstance(t, ByteStringObject) else None for t in array)
        numbers = [float(t) for t in array if not isinstance(t, ByteStringObject)]
        if numbers and any(key):
            rows[key] = None if key in rows else (match.span(), numbers, raw)
    return rows


def control_stream(original, cleared):
    before = arrays(original)
    changes = []
    for key, entry in arrays(cleared).items():
        reference = before.get(key)
        if reference and entry and reference[1] != entry[1]:
            if any(abs(x-y) > .001 for x,y in zip(reference[1], entry[1], strict=True)):
                return None
            changes.append((*entry[0],reference[2]))
    if not changes:
        return None
    result = bytearray(cleared)
    for start, end, value in reversed(changes):
        result[start:end] = value
    return bytes(result),len(changes)


def fonts(page):
    return {(*f[1:],sha256(page.parent.extract_font(f[0])[3]).digest()) for f in page.get_fonts()}


def paths(page):
    return [{k:v for k,v in d.items() if k!="seqno"} for d in page.get_drawings(extended=True)]


def witness(page, box, carrier, cut, scales):
    """No tolerance on carrier paint or drawings, or on the unexplained residual."""
    from preserve import matches_glyphs, outside, delta, paint
    if (scales != (1,2,3) or page.rotation or page.get_xobjects() or page.get_images()
            or any(k not in ("fill-text","stroke-path","fill-path") for k,_ in page.get_bboxlog())):
        return None
    with pdf.open(stream=carrier,filetype="pdf") as native, pdf.open(stream=cut,filetype="pdf") as copy:
        cleared = copy[0]
        if len(cleared.get_contents()) != 1 or cleared.get_links() or native[0].get_links():
            return None
        if not fonts(page) == fonts(cleared) | fonts(native[0]):
            return None
        drawings = paths(page)
        if any(d["type"] not in ("s","f","fs") for d in drawings):
            return None
        if (paths(native[0]) != [d for d in drawings if box.contains(d["rect"])]
                or paths(cleared) != [d for d in drawings if not box.contains(d["rect"])]):
            return None
        if any(k not in ("fill-text","stroke-path","fill-path")
               for side in (native[0],cleared) for k,_ in side.get_bboxlog()):
            return None
        before = [g for g in occurrences(page) if pdf.Point(g[1][:2]) not in box]
        after = occurrences(cleared)
        if not matches_glyphs(before,after):
            return None
        moved = [(x,y) for (_,x),(_,y) in zip(before,after,strict=True) if x[:2]!=y[:2]]
        if not moved:
            return None
        test = control_stream(page.read_contents(),cleared.read_contents())
        if not test:
            return None
        pixels = []
        for scale in scales:
            a,b = outside(page,box,scale=scale),outside(cleared,box,scale=scale)
            diff = (a!=b).any(axis=2)
            pixels.append(int(diff.sum()))
            for x,y in moved:
                rect = (pdf.Rect(x[3:]) | pdf.Rect(y[3:])) & page.rect
                r = (rect*scale).irect
                diff[r.y0:r.y1,r.x0:r.x1] = False
            if diff.any():
                return None
        # Replay only identical PDF string bytes with the original TJ spacing.
        # Neither the carrier nor the actual cleared bytes are modified.
        copy.update_stream(cleared.get_contents()[0],test[0])
        replay = copy[0]
        if (not matches_glyphs(before,occurrences(replay)) or paths(replay)!=paths(cleared)
                or any(delta(outside(page,box,scale=s),outside(replay,box,scale=s))
                       or paint(replay,box,scale=s).min()!=255 for s in scales)):
            return None
        return dict(method="exterior_tj_rounding",arrays=test[1],changed_pixels=pixels,
                    moved_glyphs=len(moved),max_shift_pt=max(abs(a-b) for x,y in moved
                    for a,b in zip(x[:2],y[:2])),unexplained_pixels=0)


def certify(*args):
    try:
        return witness(*args)
    except (ValueError,TypeError,IndexError,KeyError,RuntimeError,OverflowError,PdfReadError):
        return None
