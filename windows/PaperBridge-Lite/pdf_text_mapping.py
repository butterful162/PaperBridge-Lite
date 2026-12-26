"""Fill proved holes in ToUnicode on working documents only, before composition."""
from collections import Counter, defaultdict
from hashlib import sha256
from io import BytesIO
import re

from fontTools import agl, t1Lib
from fontTools.ttLib import TTFont
import pymupdf as pdf


def _name(value):
    return re.sub(r"[- ]", "", re.sub(r"^[A-Z]{6}\+", "", value)).casefold()


def _descendant(doc, xref):
    # PDF writers may inline the CIDFont dictionary or store it indirectly.
    m = pdf.mupdf
    font = m.pdf_load_object(pdf._as_pdf_document(doc), xref)
    children = m.pdf_dict_gets(font, "DescendantFonts")
    if m.pdf_array_len(children) != 1:
        return None
    child = m.pdf_array_get(children, 0)
    mapping = m.pdf_dict_gets(child, "CIDToGIDMap")
    return (m.pdf_to_name(m.pdf_dict_gets(child, "BaseFont")),
            m.pdf_to_name(m.pdf_dict_gets(child, "Subtype")),
            m.pdf_is_null(mapping) or m.pdf_to_name(mapping) == "Identity")


def _codes(page):
    # Use the fallback only as evidence of a *code*, never as a Unicode value.
    # Pair by exact origin, not text offsets (space inference can change length).
    missing = defaultdict(set)
    for span in page.get_texttrace():
        for u, gid, origin, _ in span["chars"]:
            if u == 0xFFFD:
                missing[span["font"], origin].add(gid)
    if not missing:
        return
    codes = defaultdict(set)
    flags = (pdf.TEXTFLAGS_RAWDICT | pdf.TEXT_INHIBIT_SPACES |
             pdf.TEXT_USE_CID_FOR_UNKNOWN_UNICODE) & ~pdf.TEXT_PRESERVE_IMAGES
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        for line in block["lines"]:
            for span in line["spans"]:
                for char in span["chars"]:
                    key = span["font"], char["origin"]
                    if key in missing:
                        codes[key].add(ord(char["c"]))
    for key, gids in missing.items():
        values = codes[key]
        yield key[0], next(iter(values)) if len(values) == 1 else None, tuple(sorted(gids))


def _direct_codes(page, resource, name):
    """Pair direct single-byte text operators with the entire rendered font run."""
    from pypdf.generic import ContentStream, DecodedStreamObject
    stream = DecodedStreamObject()
    stream.set_data(page.read_contents())
    active, stack, codes = None, [], []
    for operands, op in ContentStream(stream, None, forced_encoding="bytes").operations:
        if op == b"q":
            stack.append(active)
        elif op == b"Q":
            active = stack.pop()
        elif op == b"Tf":
            active = str(operands[0])
        elif op == b"gs":
            active = None  # ExtGState may select a font.
        elif op in (b"Tj", b"TJ", b"'", b'"') and active == "/" + resource:
            for part in (operands[0] if op == b"TJ" else [operands[-1]]):
                if isinstance(part, bytes):
                    codes.extend(part)
                elif not isinstance(part, (int, float)):
                    return {}
    trace = [c for span in page.get_texttrace() if _name(span["font"]) == _name(name)
             for c in span["chars"]]
    if stack or len(trace) != len(codes):
        return {}
    hits = defaultdict(Counter)
    for code, (u, gid, _, _) in zip(codes, trace, strict=True):
        if u == 0xFFFD:
            hits[gid][code] += 1
    return hits


def _targets(doc, unresolved):
    targets = defaultdict(lambda: defaultdict(list))
    for page in doc:
        hits = Counter(_codes(page))
        if not hits:
            continue
        fonts = defaultdict(dict)
        for x, _, kind, base, resource, _, owner in page.get_fonts(full=True):
            names = {_name(base)}
            if kind == "Type0" and x:
                child = _descendant(doc, x)
                if child:
                    names.add(_name(child[0]))
            for name in names:
                fonts[name].setdefault(x, set()).add((resource, owner))
        direct = {}
        for (name, code, gids), count in hits.items():
            candidates = fonts[_name(name)]
            row = {"page": page.number + 1, "font": name, "cid_fallback": code,
                   "gids": list(gids), "origins": count}
            if len(candidates) != 1 or 0 in candidates or code is None or len(gids) != 1:
                unresolved.append({**row, "reason": "ambiguous resource or code",
                                   "candidates": sorted(candidates)})
                continue
            x, refs = next(iter(candidates.items()))
            row["resources"] = sorted(refs)  # (PDF resource name, containing Form or 0)
            if doc.xref_get_key(x, "Subtype")[1] == "/Type1" and len(refs) == 1 and not row["resources"][0][1]:
                if x not in direct:
                    try:
                        direct[x] = _direct_codes(page, row["resources"][0][0], name)
                    except MemoryError:
                        raise
                    except Exception:
                        direct[x] = {}
                observed = direct[x].get(gids[0], {})
                if len(observed) != 1 or count > sum(observed.values()):
                    unresolved.append({**row, "reason": "ambiguous Type1 content code"})
                    continue
                code = next(iter(observed))
                if code != row["cid_fallback"]:
                    row["content_code"] = code
            targets[x][code].append(row)
    return targets


def _space(doc, x):
    child = _descendant(doc, x)
    if (doc.xref_get_key(x, "Encoding")[1] != "/Identity-H" or not child or
            child[1] != "CIDFontType2" or not child[2]):
        raise ValueError("unproved CID or GID mapping")
    with TTFont(BytesIO(doc.extract_font(x)[-1])) as font:
        cmap = font.getBestCmap() or {}
        glyph = cmap.get(32)
        if not glyph or "glyf" not in font:
            raise ValueError("no TrueType space")
        gid = font.getGlyphID(glyph)
        for table in font["cmap"].tables:
            if table.isUnicode() and table.format != 14:
                if (table.cmap.get(32, glyph) != glyph or
                        any(u != 32 and g == glyph for u, g in table.cmap.items())):
                    raise ValueError("ambiguous Unicode cmap")
        advance = font["hmtx"][glyph][0]
        if not gid or font["glyf"][glyph].numberOfContours != 0 or advance <= 0:
            raise ValueError("not an advancing empty space")
        return {gid: (" ", gid, f"Identity-H, Identity GID, unique U+0020, empty outline, advance {advance}")}


def _math(doc, x):
    # Only trust the embedded encoding when the PDF does not override it
    # (including Differences). A size variant must also match the rendered GID.
    if doc.xref_get_key(x, "Encoding")[0] != "null":
        raise ValueError("external Type1 Encoding or Differences")
    font = t1Lib.T1Font.__new__(t1Lib.T1Font)
    font.data = doc.extract_font(x)[-1]
    font.encoding = "ascii"
    glyphs = {name: gid for gid, name in enumerate(font["CharStrings"])}
    result = {}
    counts = Counter(font["Encoding"])
    for code, name in enumerate(font["Encoding"]):
        match = re.fullmatch(r"((?:paren|bracket|brace)(?:left|right)|summation)(?:[bB]igg?|display|text)?", name)
        if match and glyphs.get(name) and counts[name] == 1:
            result[code] = (agl.toUnicode(match[1]), glyphs[name], f"Type1 built-in Encoding and CharStrings: {name}")
    return result


def _ranges(blob, width):
    # Restrict edits to self-contained, fixed-width CMaps. Keep the original
    # bytes (including arrays, ligatures and surrogate pairs) intact.
    data = re.sub(rb"%[^\r\n]*", b"", blob)
    space = re.search(rb"\b1\s+begincodespacerange\s*<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]+)>\s*endcodespacerange\b", data)
    if (not space or any(len(v) != width for v in space.groups()) or
            data.count(b"begincmap") != 1 or b"beginbf" in data[:space.start()] or
            b"endcmap" not in data[space.end():] or b"beginbf" in data.split(b"endcmap")[-1] or
            data.count(b"begincodespacerange") != 1 or blob.count(b"endcodespacerange") != 1 or
            re.search(rb"usecmap|begincid|beginnotdef", data) or data.count(b"endcmap") != 1):
        raise ValueError("unsupported codespace or inherited mapping")
    body = data[space.end():].split(b"endcmap")[0].strip()
    hexstr = rb"<[0-9a-fA-F\s]+>"
    src = rb"<([0-9a-fA-F]{%d})>" % width
    entries = {b"char": re.compile(src + rb"\s*" + hexstr),
               b"range": re.compile(src + rb"\s*" + src + rb"\s*(?:" + hexstr +
                                    rb"|\[(?:\s*" + hexstr + rb")+\s*\])")}
    occupied = []
    start = re.compile(rb"(\d+)\s+beginbf(char|range)\s*")
    whitespace = re.compile(rb"\s*")
    pos = 0
    while pos < len(body):
        block = start.match(body, pos)
        if not block:
            raise ValueError("unrecognized mapping block")
        kind = block[2]
        pos = block.end()
        for _ in range(int(block[1])):
            entry = entries[kind].match(body, pos)
            if not entry:
                raise ValueError("unrecognized mapping entry")
            first, last = int(entry[1], 16), int(entry.groups()[-1], 16)
            if first > last:
                raise ValueError("reversed mapping range")
            occupied.append((first, last))
            pos = whitespace.match(body, entry.end()).end()
        end = re.compile(b"endbf" + kind + rb"\s*").match(body, pos)
        if not end:
            raise ValueError("inconsistent mapping block")
        pos = end.end()
    return int(space[1], 16), int(space[2], 16), occupied


def _inspect(doc, x):
    kind, value = doc.xref_get_key(x, "ToUnicode")
    if kind != "xref":
        raise ValueError("no ToUnicode stream")
    ref = int(value.split()[0])
    if not doc.xref_is_stream(ref) or set(doc.xref_get_keys(ref)) - {"Length", "Filter", "DecodeParms"}:
        raise ValueError("unsupported ToUnicode stream dictionary")
    blob = doc.xref_stream(ref)
    subtype = doc.xref_get_key(x, "Subtype")[1]
    if subtype == "/Type0":
        width, known = 4, _space(doc, x)
    elif subtype == "/Type1":
        width, known = 2, _math(doc, x)
    else:
        raise ValueError("unsupported font subtype")
    return ref, blob, width, known, _ranges(blob, width)


def repair_text_mapping(doc):
    """Return diagnostics for one side. Never modify an existing shared stream."""
    repairs, unresolved = [], []
    for x, used in _targets(doc, unresolved).items():
        try:
            ref, blob, width, known, (low, high, occupied) = _inspect(doc, x)
        except MemoryError:
            raise
        except Exception as exc:
            # Malformed embedded font programs can raise parser-specific errors.
            # No write has occurred for this font. Never suppress a write failure.
            for code, rows in used.items():
                unresolved.append({"xref": x, "cid_fallback": code, "uses": rows,
                                   "reason": f"{type(exc).__name__}: {exc}"[:240]})
            continue
        changes = []
        for code, rows in sorted(used.items()):
            item = {"code": f"{code:0{width}X}", "uses": rows}
            if not low <= code <= high or any(a <= code <= b for a, b in occupied):
                reason = "outside codespace or already mapped"
            elif code not in known or any(row["gids"] != [known[code][1]] for row in rows):
                reason = "no unique glyph evidence"
            else:
                char, gid, evidence = known[code]
                changes.append({**item, "unicode": f"{ord(char):04X}", "gid": gid, "evidence": evidence})
                continue
            unresolved.append({**item, "xref": x, "reason": reason})
        if not changes:
            continue
        lines = [f"<{c['code']}><{c['unicode']}>" for c in changes]
        extra = "\n".join([f"{len(lines)} beginbfchar", *lines, "endbfchar"]).encode("ascii")
        marker = b"endcodespacerange"
        updated = blob.replace(marker, marker + b"\n" + extra + b"\n", 1)
        new = doc.get_new_xref()
        doc.update_object(new, "<<>>")
        doc.update_stream(new, updated)
        doc.xref_set_key(x, "ToUnicode", f"{new} 0 R")
        if (doc.xref_get_key(x, "ToUnicode") != ("xref", f"{new} 0 R") or
                doc.xref_stream(new) != updated or doc.xref_stream(ref) != blob):
            raise ValueError("ToUnicode stream verification failed")
        repairs.append({"xref": x, "original_map": ref, "working_map": new, "changes": changes,
                        "before_sha256": sha256(blob).hexdigest(), "after_sha256": sha256(updated).hexdigest()})
    return {"repairs": repairs, "unresolved": unresolved}
