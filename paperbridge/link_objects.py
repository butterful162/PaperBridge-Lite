"""Read the PDF link contract directly from annotations and destination objects."""

from dataclasses import dataclass
import math
import re
from urllib.parse import urlsplit
import zlib

from pypdf import PdfReader
from pypdf.generic import (
    ArrayObject, DictionaryObject, FloatObject, IndirectObject, NameObject,
    NullObject, NumberObject, StreamObject, TextStringObject,
)


class LinkError(ValueError):
    pass


def object_id(obj):
    if not isinstance(obj, IndirectObject):
        raise LinkError("expected indirect PDF object identity")
    return obj.idnum, obj.generation


def dereference(value, budget=None, path=()):
    while isinstance(value, IndirectObject):
        key = object_id(value)
        if key in path or len(path) >= 6:
            raise LinkError("cyclic or deep PDF reference")
        path = (*path, key)
        if budget is not None:
            budget[0] -= 1
            if budget[0] < 0:
                raise LinkError("link appearance object budget exceeded")
        try:
            value = value.pdf.get_object(value)
        except (KeyError, ValueError, RecursionError) as error:
            raise LinkError("invalid PDF reference") from error
    return value


def scalar(value):
    if not isinstance(value, (NumberObject, FloatObject)):
        raise LinkError("invalid PDF number type")
    number = float(value)
    if not math.isfinite(number) or abs(number) > 1_000_000:
        raise LinkError("PDF number out of bounds")
    return number


def array(value, length):
    if not isinstance(value, ArrayObject) or len(value) not in length:
        raise LinkError("invalid PDF array")
    return value


def dictionary(value):
    if not isinstance(value, DictionaryObject) or isinstance(value, StreamObject):
        raise LinkError("invalid PDF dictionary")
    return value


def within(rect, extent, tolerance=.005):
    return (extent[0]-tolerance <= rect[0] < rect[2] <= extent[2]+tolerance
            and extent[1]-tolerance <= rect[1] < rect[3] <= extent[3]+tolerance)


@dataclass(frozen=True)
class PageGeometry:
    media: tuple
    crop: tuple
    rotation: int
    unit: float

    @classmethod
    def read(cls, page):
        media = tuple(scalar(v) for v in page.mediabox)
        crop = tuple(scalar(v) for v in page.cropbox)
        rotation = page.rotation % 360
        unit = float(page.user_unit)
        if (rotation not in (0, 90, 180, 270) or not 0 < unit <= 75000
                or not within(crop, media, 0)):
            raise LinkError("unsupported page geometry")
        return cls(media, crop, rotation, unit)

    @property
    def size(self):
        x0, y0, x1, y1 = self.crop
        return (x1-x0)*self.unit, (y1-y0)*self.unit

    @property
    def viewport(self):
        w, h = self.size
        return (0, 0, h, w) if self.rotation in (90, 270) else (0, 0, w, h)

    def visual(self, x, y):
        u, v = (x-self.crop[0])*self.unit, (self.crop[3]-y)*self.unit
        w, h = self.size
        return {0:(u,v), 90:(h-v,u), 180:(w-u,h-v), 270:(v,w-u)}[self.rotation]

    def pdf_point(self, x, y):
        w, h = self.size
        u, v = {0:(x,y), 90:(y,h-x), 180:(w-x,h-y), 270:(w-y,x)}[self.rotation]
        return self.crop[0]+u/self.unit, self.crop[3]-v/self.unit

    def visual_rect(self, rect):
        return transform_rectangle(self.visual, rect)

    def pdf_rect(self, rect):
        return transform_rectangle(self.pdf_point, rect)


def transform_rectangle(transform, rect):
    a, b = transform(*rect[:2]), transform(*rect[2:])
    return min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])


def appearances(annotation):
    budget = [24]

    def resolve(value):
        return dereference(value, budget)

    def numbers(value, lengths, upper):
        values = tuple(scalar(resolve(v)) for v in array(resolve(value), lengths))
        if any(not 0 <= v <= upper for v in values):
            raise LinkError("invalid link appearance values")
        return values

    result = {}
    for key in ("/Border", "/BS", "/C", "/H"):
        if key not in annotation:
            continue
        value = resolve(annotation.raw_get(key))
        if isinstance(value, NullObject):
            continue
        if key == "/Border":
            border = array(value, (3, 4))
            base = numbers(ArrayObject(border[:3]), (3,), 1000)
            result[key] = base + ((numbers(border[3], range(1, 17), 1000),) if len(border) == 4 else ())
        elif key == "/BS":
            fields = dictionary(value)
            if set(fields) - {"/Type", "/W", "/S", "/D"}:
                raise LinkError("unsupported border style field")
            style = {}
            for field, raw in fields.items():
                item = resolve(raw)
                if field == "/W":
                    width = scalar(item)
                    if not 0 <= width <= 1000:
                        raise LinkError("invalid border width")
                    style[field] = width
                elif field == "/D":
                    style[field] = numbers(item, range(1, 17), 1000)
                elif (not isinstance(item, NameObject)
                      or item not in ({"/Border"} if field == "/Type" else {"/S","/D","/B","/I","/U"})):
                    raise LinkError("invalid border style name")
                else:
                    style[field] = str(item)
            result[key] = style
        elif key == "/C":
            result[key] = numbers(value, (0, 1, 3, 4), 1)
        elif isinstance(value, NameObject) and value in {"/N", "/I", "/O", "/P"}:
            result[key] = str(value)
        else:
            raise LinkError("unsupported highlight mode")
    return result


def check_inert_appearance(raw):
    """Allow the zero-area, non-painting Form used by some PDF producers."""
    state = dictionary(dereference(raw))
    form = dereference(state.get("/N"))
    if (set(state) != {"/N"} or not isinstance(form, StreamObject)
            or form.get("/Subtype") != "/Form" or "/Matrix" in form
            or any(scalar(v) for v in array(form.get("/BBox"), (4,)))):
        raise LinkError("unsupported link appearance stream")
    encoded = form._data
    if not isinstance(encoded, bytes) or len(encoded) > 128 or "/DecodeParms" in form:
        raise LinkError("unsupported link appearance stream")
    if form.get("/Filter") == "/FlateDecode":
        decoder = zlib.decompressobj()
        try:
            encoded = decoder.decompress(encoded, 32)
        except zlib.error as error:
            raise LinkError("invalid empty link appearance") from error
        if not decoder.eof or decoder.unused_data:
            raise LinkError("unsupported link appearance stream")
    elif "/Filter" in form:
        raise LinkError("unsupported link appearance stream")
    if re.fullmatch(rb"\s*q\s+Q\s*|\s*", encoded) is None:
        raise LinkError("nonempty link appearance stream")


@dataclass(frozen=True)
class Destination:
    page: int
    page_object: tuple
    name: str | None
    kind: str
    parameters: tuple
    point: tuple | None


@dataclass(frozen=True)
class Link:
    page: int
    object: tuple
    rect: tuple
    raw_rect: tuple
    action: str
    destination: Destination | None
    uri: str | None
    appearance: dict


def named_targets(reader):
    root = reader.root_object
    legacy = root.get("/Dests")
    names = dereference(root.get("/Names"))
    tree = dictionary(names).get("/Dests") if names is not None else None
    result = {}
    visited = set()

    def add(name, value):
        if not isinstance(name, (NameObject, TextStringObject)) or str(name) in result:
            raise LinkError("ambiguous named destination")
        result[str(name)] = value

    def visit(ref, depth):
        key = object_id(ref) if isinstance(ref, IndirectObject) else id(ref)
        if key in visited or depth > 16 or len(visited) >= 4096:
            raise LinkError("invalid destination name tree")
        visited.add(key)
        node = dictionary(dereference(ref))
        if ("/Kids" in node) == ("/Names" in node):
            raise LinkError("invalid destination name tree node")
        if "/Kids" in node:
            for kid in array(dereference(node.raw_get("/Kids")), range(1, 4097)):
                visit(kid, depth+1)
        else:
            entries = array(dereference(node.raw_get("/Names")), range(0, 20001, 2))
            for name, value in zip(entries[::2], entries[1::2], strict=True):
                add(dereference(name), value)

    if legacy is not None:
        for name, value in dictionary(dereference(legacy)).items():
            add(name, value)
    if tree is not None:
        visit(tree, 0)
    return result


def destination(raw, names, page_indices, geometry):
    raw = dereference(raw)
    name = str(raw) if isinstance(raw, (NameObject, TextStringObject)) else None
    if name is not None:
        if name not in names:
            raise LinkError("unresolved named destination")
        raw = dereference(names[name])
        if isinstance(raw, DictionaryObject) and not isinstance(raw, StreamObject):
            raw = dereference(raw.get("/D"))
    raw = array(raw, range(2, 7))
    page_object = object_id(raw[0])
    if page_object not in page_indices:
        raise LinkError("dangling destination page")
    page = page_indices[page_object]
    kind = raw[1]
    lengths = {"/XYZ":3, "/Fit":0, "/FitH":1, "/FitV":1, "/FitR":4, "/FitB":0, "/FitBH":1, "/FitBV":1}
    if not isinstance(kind, NameObject) or kind not in lengths or lengths[kind] != len(raw)-2:
        raise LinkError("unsupported or malformed destination type")
    params = tuple(None if isinstance(v, NullObject) else scalar(v) for v in raw[2:])
    point = geometry[page].visual(*params[:2]) if kind == "/XYZ" and None not in params[:2] else None
    return Destination(page, page_object, name, str(kind), params, point)


def read_links(path):
    """Return all link objects, keeping rejected object identities in the inventory."""
    reader = PdfReader(path, strict=True)
    pages = list(reader.pages)
    geometry = [PageGeometry.read(p) for p in pages]
    page_indices = {object_id(p.indirect_reference): i for i, p in enumerate(pages)}
    names = named_targets(reader)
    links, refusals = [], []
    seen = set()
    for i, page in enumerate(pages):
        annots = dereference(page.get("/Annots"))
        if annots is None or isinstance(annots, NullObject):
            continue
        for raw in array(annots, range(10001)):
            value = dictionary(dereference(raw))
            if value.get("/Subtype") != "/Link":
                continue
            identity = object_id(raw)
            try:
                if identity in seen:
                    raise LinkError("duplicate link object identity")
                seen.add(identity)
                rect = tuple(scalar(v) for v in array(dereference(value.get("/Rect")), (4,)))
                visual = geometry[i].visual_rect(rect)
                if not within(visual, geometry[i].viewport):
                    raise LinkError("click rectangle outside page")
                flags = dereference(value.get("/F", NumberObject(0)))
                if not isinstance(flags, NumberObject) or flags not in (0,4):
                    raise LinkError("unsupported link annotation flags")
                if "/QuadPoints" in value or "/AA" in value:
                    raise LinkError("unsupported link geometry or secondary action")
                if "/AP" in value:
                    check_inert_appearance(value.raw_get("/AP"))
                act = value.get("/A")
                dest = value.get("/Dest")
                uri = None
                if act is not None:
                    act = dictionary(dereference(act))
                    if "/Next" in act:
                        raise LinkError("ambiguous or chained link action")
                    if act.get("/S") == "/GoTo" and set(act) <= {"/S","/D","/Type"}:
                        if dest is not None and destination(dest, names, page_indices, geometry) != destination(
                                act.get("/D"), names, page_indices, geometry):
                            raise LinkError("conflicting /Dest and /GoTo destinations")
                        action = "GoTo" if dest is None else "Dest+GoTo"
                        dest = act.get("/D")
                    elif act.get("/S") == "/URI" and set(act) <= {"/S","/URI","/Type"}:
                        if dest is not None:
                            raise LinkError("conflicting /Dest and /URI")
                        uri = act.get("/URI")
                        if (not isinstance(uri, TextStringObject) or len(uri) > 4096
                                or re.search(r"[\s\x00-\x1f\x7f]", uri)):
                            raise LinkError("unsafe link URI")
                        try:
                            parsed = urlsplit(uri)
                        except ValueError as error:
                            raise LinkError("unsafe link URI") from error
                        if not ((parsed.scheme in {"http", "https"} and parsed.hostname)
                                or (parsed.scheme == "mailto" and parsed.path)):
                            raise LinkError("unsafe link URI")
                        action = "URI"
                    else:
                        raise LinkError("unsupported link action")
                else:
                    action = "Dest"
                target = None if uri is not None else destination(dest, names, page_indices, geometry)
                links.append(Link(i, identity, visual, rect, action, target, uri, appearances(value)))
            except LinkError as error:
                refusals.append({"page": i, "object": identity, "reason": str(error)})
    return geometry, links, refusals
