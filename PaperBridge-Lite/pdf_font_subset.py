"""Conservative proof and subsetting for approved embedded TrueType programs."""
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
import re
import zlib

from fontTools import subset
from fontTools.ttLib import TTFont
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pypdf.generic import (
    ArrayObject, ByteStringObject, ContentStream, DictionaryObject, IndirectObject,
    NameObject, NullObject, NumberObject, FloatObject, StreamObject, TextStringObject,
)

ALLOWED_PROGRAMS = {
    # SHA-256 of the encoded, originally Flate-compressed FontFile2 stream.
    "1d89369ff72a69865cba5a1b948278a54868713114f3d88fd6cc8171c02ad35e": ("SourceHanSerifCN-Bold", 1500),
    "22d7bf7890d39ec0b1ad8aa4ead5c4964d66aaa4ca58a3bd26e0267fd59f036c": ("SourceHanSerifCN-Regular", 1500),
    "780fe07b2d63c084049af4c9a2ccc4ce116c1d1e7206e9c3f2fb22e42bd09b49": ("LXGWWenKaiGB-Regular", 0),
}
FONT_DISPLAY_NAMES = {
    "SourceHanSerifCN-Bold": "Source Han Serif CN Bold",
    "SourceHanSerifCN-Regular": "Source Han Serif CN Regular",
    "LXGWWenKaiGB-Regular": "LXGW WenKai GB Regular",
}
MIN_FONT_BYTES = 4_000_000
SHOW = frozenset((b"Tj", b"TJ", b"'", b'"'))
# Operators with no text, XObject, ExtGState or marked-content dependencies.
VECTOR = frozenset(b"q Q cm w J j M d ri i m l c v y h re S s f F f* B B* b b* n W W* CS cs SC SCN sc scn G g RG rg K k sh".split())
OPERATORS = VECTOR | SHOW | frozenset(b"BT ET Tc Tw Tz TL Tf Tr Ts Td TD Tm T* Do gs MP DP BMC BDC EMC BX EX".split())
STRING_START = re.compile(rb"%[^\r\n]*|<<|<[^>]*>|\(")
LITERAL_CHAR = re.compile(rb"\\(?:[0-7]{1,3}|\r\n|[\s\S])|[()\r]")


class UnsupportedPDF(ValueError):
    """Document cannot be proved safe for the requested optimization."""


def require(condition, reason):
    if not condition:
        raise UnsupportedPDF(reason)


def object_id(ref):
    require(isinstance(ref, IndirectObject), "expected an indirect PDF reference")
    return ref.idnum, ref.generation


def xref_objects(reader):
    for number in reader.xref_objStm:
        yield IndirectObject(number, 0, reader)
    for generation, entries in reader.xref.items():
        for number in entries:
            if number and not reader.xref_free_entry.get(generation, {}).get(number, False):
                yield IndirectObject(number, generation, reader)


def dictionary(value):
    value = value.get_object()
    require(isinstance(value, DictionaryObject), "expected a PDF resource dictionary")
    return value


def object_name(obj, key):
    """Resolve an optional PDF name, refusing malformed or chained indirection."""
    if key not in obj:
        return None
    try:
        value = obj.raw_get(key).get_object()
    except (PdfReadError, RecursionError) as error:
        raise UnsupportedPDF(f"unresolved PDF name {key}") from error
    require(isinstance(value, NameObject), f"invalid or unresolved PDF name {key}")
    return value


def reject_literal_cr(data):
    """Check literal-string syntax before pypdf loses the original byte escapes."""
    if b"\r" not in data and b"\\" not in data:
        return
    pos = 0
    while match := STRING_START.search(data, pos):
        pos = match.end()
        if match[0] != b"(":
            continue
        depth = 1
        while depth:
            token = LITERAL_CHAR.search(data, pos)
            require(token is not None, "unterminated literal string")
            pos = token.end()
            require(token[0] != b"\r", "unescaped CR in a PDF literal string")
            require(not re.fullmatch(rb"\\[4-7][0-7]{2}", token[0]),
                    "out-of-range octal escape in a PDF literal string")
            depth += (token[0] == b"(") - (token[0] == b")")


def font_programs(doc):
    programs = {}
    unsupported = []
    for xref in range(1, doc.xref_length()):
        if doc.xref_get_key(xref, "Type")[1] != "/FontDescriptor":
            continue
        kind, value = doc.xref_get_key(xref, "FontFile2")
        if kind != "xref":
            continue
        stream = int(value.split()[0])
        if stream in programs:
            continue
        raw = doc.xref_stream_raw(stream)
        declared = doc.xref_get_key(xref, "FontName")[1].lstrip("/").split("+")[-1]
        if declared in FONT_DISPLAY_NAMES or declared in FONT_DISPLAY_NAMES.values():
            content = doc.xref_stream(stream) or b""
            require(content.startswith((b"\x00\x01\x00\x00", b"true")), "invalid declared TrueType font program")
        if raw is None or len(raw) < MIN_FONT_BYTES:
            continue
        fingerprint = sha256(raw).hexdigest()
        if fingerprint not in ALLOWED_PROGRAMS:
            unsupported.append(fingerprint)
            continue
        require(doc.xref_get_key(stream, "Filter")[1] == "/FlateDecode"
                and zlib.decompress(raw) == doc.xref_stream(stream), "unexpected FontFile2 decoding")
        programs[stream] = (*ALLOWED_PROGRAMS[fingerprint], fingerprint)
    require(not unsupported, "large FontFile2 has an unapproved fingerprint")
    return programs


def prove_font_usage(path, doc, programs):
    """Return the GIDs used in all proved contexts, including undisplayed content."""
    reader = PdfReader(path, strict=True)
    require(not reader.is_encrypted, "encrypted PDF")
    require(not {"/AcroForm", "/OCProperties"} & reader.root_object.keys(),
            "interactive form or optional content")
    selected = {}
    approved_edges = defaultdict(set)
    used = {xref: {0} for xref in programs}
    visited, visiting = set(), set()
    operations = 0
    empty = DictionaryObject()

    def target(ref):
        font = dictionary(ref)
        subtype = object_name(font, "/Subtype")
        require(subtype != "/Type3", "Type3 font")
        if subtype != "/Type0":
            return None
        require(isinstance(ref, IndirectObject), "inline Type0 font")
        identifier = object_id(ref)
        if identifier in selected:
            return selected[identifier]
        descendants = font["/DescendantFonts"]
        require(isinstance(descendants, ArrayObject) and len(descendants) == 1,
                "unsupported Type0 descendant array")
        cid_ref = descendants[0]
        cid = dictionary(cid_ref)
        descriptor_ref = cid.get("/FontDescriptor")
        descriptor = dictionary(descriptor_ref) if descriptor_ref is not None else empty
        program_ref = descriptor.get("/FontFile2")
        xref = program_ref.idnum if isinstance(program_ref, IndirectObject) else None
        if xref not in programs:
            selected[identifier] = None
            return None
        name, _, _ = programs[xref]
        require(isinstance(font.raw_get("/DescendantFonts"), ArrayObject)
                and object_name(cid, "/Subtype") == "/CIDFontType2"
                and font.get("/Encoding") == "/Identity-H"
                and cid.get("/CIDToGIDMap", "/Identity") == "/Identity"
                and str(font.get("/BaseFont")).lstrip("/") in (name, FONT_DISPLAY_NAMES[name])
                and str(cid.get("/BaseFont")).lstrip("/") == name
                and str(descriptor.get("/FontName")).lstrip("/") in (name, FONT_DISPLAY_NAMES[name]),
                "unsupported target font mapping")
        approved_edges[object_id(program_ref)].add((object_id(descriptor_ref), ("/FontFile2",)))
        approved_edges[object_id(descriptor_ref)].add((object_id(cid_ref), ("/FontDescriptor",)))
        approved_edges[object_id(cid_ref)].add((identifier, ("/DescendantFonts", 0)))
        selected[identifier] = xref
        return xref

    def parse(stream):
        content = ContentStream(stream, reader)
        reject_literal_cr(content.get_data())
        return content.operations

    def vector_form(form):
        # A resource-less Form may depend on a caller. Only inspect it when its
        # entire stream is provably free of text, nested Forms and ExtGStates.
        require(all(op in VECTOR for _, op in parse(form)), "Form has unresolved resource context")

    def walk_form(ref):
        identifier = object_id(ref)
        require(identifier not in visiting and len(visiting) < 48, "recursive or deeply nested Form")
        if identifier in visited:
            return
        visiting.add(identifier)
        form = dictionary(ref)
        if "/Resources" not in form:
            vector_form(form)
        else:
            walk(dictionary(form["/Resources"]), form)
        visiting.remove(identifier)
        visited.add(identifier)

    def walk(resources, stream):
        nonlocal operations
        fonts = dictionary(resources.get("/Font", empty))
        by_name = {name: target(ref) for name, ref in fonts.items()}
        xobjects = dictionary(resources.get("/XObject", empty))
        states = dictionary(resources.get("/ExtGState", empty))
        for ref in states.values():
            state = dictionary(ref)
            require("/Font" not in state, "ExtGState font selection")
        active = None
        stack = []
        if stream is not None:
            for args, op in parse(stream):
                operations += 1
                require(op in OPERATORS, f"unsupported content operator {op!r}")
                if op == b"q":
                    stack.append(active)
                elif op == b"Q":
                    require(bool(stack), "unbalanced graphics state")
                    active = stack.pop()
                elif op == b"Tf":
                    require(len(args) == 2 and args[0] in by_name, "unresolved Tf font")
                    active = args[0]
                elif op in SHOW:
                    require(active is not None, "text display without a locally selected Tf font")
                    xref = by_name[active]
                    if xref is None:
                        continue
                    require(len(args) == (3 if op == b'"' else 1), "malformed text display")
                    strings = args[0] if op == b"TJ" else (args[-1],)
                    require(isinstance(strings, (ArrayObject, tuple)), "malformed TJ array")
                    for string in strings:
                        if op == b"TJ" and isinstance(string, (NumberObject, FloatObject)):
                            continue
                        require(isinstance(string, (TextStringObject, ByteStringObject)), "invalid text operand")
                        raw = string.original_bytes if isinstance(string, TextStringObject) else bytes(string)
                        require(len(raw) % 2 == 0, "odd-length Identity-H text operand")
                        used[xref].update(int.from_bytes(raw[i:i + 2], "big") for i in range(0, len(raw), 2))
                elif op == b"Do":
                    require(len(args) == 1 and args[0] in xobjects, "unresolved XObject")
                elif op == b"gs":
                    require(len(args) == 1 and isinstance(args[0], NameObject) and args[0] in states,
                            "unresolved gs resource")
            require(not stack, "unbalanced graphics state")
        for ref in xobjects.values():
            kind = object_name(dictionary(ref), "/Subtype")
            require(kind in ("/Image", "/Form"), "unknown XObject type")
            if kind == "/Form":
                walk_form(ref)

    for page in reader.pages:
        for annot in page_annotations(page):
            check_annotation(annot)
        walk(dictionary(page.get("/Resources", empty)), page.get_contents())

    seen_edges = defaultdict(set)

    def inspect(value, owner, keys=()):
        if isinstance(value, IndirectObject):
            key = object_id(value)
            if key in approved_edges:
                seen_edges[key].add((owner, keys))
        elif isinstance(value, DictionaryObject):
            subtype = object_name(value, "/Subtype")
            require(subtype != "/Type3", "Type3 font")
            require("/PatternType" not in value or
                    (value.get("/PatternType") == 2 and not isinstance(value, StreamObject)
                     and "/Resources" not in value), "unsupported pattern content")
            require(not keys or subtype != "/Type0", "inline Type0 font")
            require(object_name(value, "/Type") != "/ExtGState" or "/Font" not in value,
                    "ExtGState font selection")
            if subtype == "/Form" and owner not in visited:
                require(not keys, "inline Form")
                try:
                    vector_form(value)
                except UnsupportedPDF as error:
                    raise UnsupportedPDF("unproved Form (including SMask): " + str(error)) from error
            for name, item in value.items():
                inspect(item, owner, (*keys, name))
        elif isinstance(value, ArrayObject):
            for index, item in enumerate(value):
                inspect(item, owner, (*keys, index))

    for ref in xref_objects(reader):
        inspect(ref.get_object(), object_id(ref))
    inspect(reader.trailer, None)
    require(approved_edges == seen_edges, "unexpected reverse reference to target font program, descriptor or CIDFont")
    require({xref for xref in selected.values() if xref is not None} == set(programs),
            "approved font program not bound to a checked Type0")
    for page in doc:
        for span in page.get_texttrace():
            name = span["font"].split("+")[-1]
            for xref, (target_name, _, _) in programs.items():
                if name == target_name:
                    require(all(ch[1] in used[xref] for ch in span["chars"]),
                            "MuPDF found a target GID outside the content proof")
    return used, {"operations": operations, "forms_checked": len(visited)}


def page_annotations(page):
    annotation_array = page.get("/Annots")
    if annotation_array is None:
        return ()
    value = annotation_array.get_object()
    if isinstance(value, NullObject):
        return ()
    require(isinstance(value, ArrayObject), "invalid page annotation array")
    return value


def check_annotation(ref):
    annotation = ref.get_object()
    require(isinstance(annotation, DictionaryObject) and not isinstance(annotation, StreamObject),
            "invalid PDF annotation object")
    require(object_name(annotation, "/Subtype") == "/Link"
            and not {"/AP", "/DA", "/DR", "/DS", "/RC"} & annotation.keys(),
            "annotation can synthesize or draw text/appearance")


def glyph_signature(font, gid):
    name = font.getGlyphOrder()[gid]
    glyph = font["glyf"][name]
    coords, ends, flags = glyph.getCoordinates(font["glyf"])
    instructions = glyph.program.getBytecode() if hasattr(glyph, "program") else b""
    return (tuple(coords), tuple(ends), bytes(flags), bytes(instructions),
            font["hmtx"][name], font["vmtx"][name] if "vmtx" in font else None)


def subset_program(raw, name, used, retain):
    with TTFont(BytesIO(raw), recalcTimestamp=False) as font:
        require("glyf" in font and font["name"].getDebugName(6) == name, "unexpected font program")
        total = len(font.getGlyphOrder())
        require(all(0 <= gid < total for gid in used), "GID out of range")
        # Preserve a glyph interval in the approved Source Han files to avoid
        # Splash's hinting change. All candidates must still pass raster checks.
        keep = used | set(range(min(retain, total)))
        before = {gid: glyph_signature(font, gid) for gid in keep}
        hinting = {tag: font.getTableData(tag) for tag in ("prep", "fpgm", "cvt ", "gasp") if tag in font}
        options = subset.Options(
            retain_gids=True, notdef_outline=True, glyph_names=True, recalc_timestamp=False,
            name_IDs=["*"], name_legacy=True, name_languages=["*"],
        )
        engine = subset.Subsetter(options=options)
        engine.populate(gids=keep)
        engine.subset(font)
        output = BytesIO()
        font.save(output)
    result = output.getvalue()
    with TTFont(BytesIO(result)) as reopened:
        require(all(gid < len(reopened.getGlyphOrder()) and glyph_signature(reopened, gid) == signature
                    for gid, signature in before.items()), "serialized glyph identity, outline or metrics changed")
        require(all(tag in reopened and reopened.getTableData(tag) == content for tag, content in hinting.items()),
                "serialized TrueType hinting tables changed")
    return result


def replace_font_stream(doc, xref, content):
    doc.update_stream(xref, content, compress=True)
    doc.xref_set_key(xref, "DecodeParms", "null")
    doc.xref_set_key(xref, "Length1", str(len(content)))
    require(doc.xref_stream(xref) == content, "rewritten FontFile2 payload does not decode")
