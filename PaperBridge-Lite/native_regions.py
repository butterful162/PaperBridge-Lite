"""Source-region helpers extracted from the previously verified PDF round trip."""
from hashlib import sha256
from io import BytesIO
import json

import pymupdf as fitz
from pypdf import PdfWriter
from pypdf.generic import ContentStream, DictionaryObject, IndirectObject, NameObject, StreamObject

TEXT_OPERATORS = {b'Tj', b'TJ', b"'", b'"'}


def digest(value):
    return sha256(json.dumps(value,ensure_ascii=True,sort_keys=True).encode()).hexdigest()


class Semantics:
    """Hash reachable typed resource data, independent of serialization and xref."""
    def __init__(self):
        self.memo = {}
        self.path = set()

    def read(self, value):
        if isinstance(value, IndirectObject):
            key = (id(value.pdf),value.idnum,value.generation)
            if key in self.path:
                raise ValueError('cyclic resource graph')
            if key not in self.memo:
                self.path.add(key)
                self.memo[key] = self.read(value.get_object())
                self.path.remove(key)
            return self.memo[key]
        if isinstance(value, dict):
            payload = {str(k):self.read(v) for k,v in value.items()
                       if not isinstance(value,StreamObject) or k not in ('/Length','/Filter','/DecodeParms')}
            if isinstance(value,StreamObject):
                payload['$decoded-sha256'] = sha256(value.get_data()).hexdigest()
            return ['dictionary',digest(payload)]
        if isinstance(value,(list,tuple)):
            return [self.read(v) for v in value]
        if isinstance(value,bytes):
            return ['bytes',value.hex()]
        if hasattr(value,'original_bytes'):
            return ['bytes',value.original_bytes.hex()]
        if isinstance(value,(int,float)):
            return ['number',float(value)]
        return [type(value).__name__,str(value)]


def native_form(reader, index, name):
    """Replay the existing Form call. Refuse unsupported inherited state."""
    page = reader.pages[index]
    contents = page.get_contents()
    matches = [i for i, (args, op) in enumerate(contents.operations)
               if op == b'Do' and args == [name]]
    if len(matches) != 1 or page.rotation or page.cropbox != page.mediabox:
        raise ValueError('Form call or page frame is ambiguous')

    call = matches[0]
    prefix = []
    in_text = False
    depth = 0
    for args, op in contents.operations[:call]:
        if op == b'BT':
            in_text = True
        elif op == b'ET':
            in_text = False
        elif op in {b'q', b'Q', b'cm', b'G', b'g'}:
            prefix.append((args, op))
            depth += int(op == b'q') - int(op == b'Q')
            if depth < 0:
                raise ValueError('unbalanced inherited graphics state')
        elif not in_text or op not in TEXT_OPERATORS | {b'Tf', b'Td', b'Tm'}:
            raise ValueError(f'unsupported inherited state {op!r}')
    if in_text or contents.operations[call + 1:call + 1 + depth] != [([], b'Q')] * depth:
        raise ValueError('unproved end of source call scope')

    form = page['/Resources']['/XObject'].raw_get(name)
    if form.get_object().get('/Subtype') != '/Form':
        raise ValueError('selected object is not a Form')
    writer = PdfWriter()
    dest = writer.add_blank_page(width=float(page.mediabox.width), height=float(page.mediabox.height))
    dest[NameObject('/Resources')] = DictionaryObject({
        NameObject('/XObject'): DictionaryObject({NameObject(name): form.clone(writer)}),
    })
    program = ContentStream(None, writer)
    program.operations = prefix + contents.operations[call:call + 1 + depth]
    dest.replace_contents(program)
    stream = BytesIO()
    writer.write(stream)
    return fitz.open(stream=stream.getvalue(), filetype='pdf'), Semantics().read(form)


def contained_form_calls(reader, index, page, detected):
    """Select top-level native Forms whose transformed boxes agree with a figure detection."""
    source = reader.pages[index]
    resources = source["/Resources"].get("/XObject")
    if resources is None or source.rotation or source.cropbox != source.mediabox:
        return []
    resources = resources.get_object()
    graphics = {b"cm", b"g", b"G", b"rg", b"RG", b"k", b"K", b"d", b"J", b"j", b"M", b"w"}
    drawing = {b"m", b"l", b"c", b"v", b"y", b"h", b"re", b"S", b"s", b"f", b"F", b"f*",
               b"B", b"B*", b"b", b"b*", b"n"}
    text = TEXT_OPERATORS | {b"Tf", b"Td", b"TD", b"Tm", b"T*", b"TL", b"Tc", b"Tw", b"Ts", b"Tz"}
    frames = [[]]
    ctm = [fitz.Matrix(1, 1)]
    unsupported = [False]
    marked = 0
    in_text = False
    selected = []
    for i, (args, op) in enumerate(source.get_contents().operations):
        if op == b"q":
            frames.append([])
            ctm.append(ctm[-1])
            unsupported.append(unsupported[-1])
        elif op == b"Q":
            if len(frames) == 1:
                return []
            frames.pop()
            ctm.pop()
            unsupported.pop()
        elif op in (b"BMC", b"BDC"):
            marked += 1
        elif op == b"EMC":
            marked -= 1
            if marked < 0:
                return []
        elif op == b"BT":
            in_text = True
        elif op == b"ET":
            in_text = False
        elif op in graphics:
            frames[-1].append((args, op))
            if op == b"cm":
                ctm[-1] = fitz.Matrix(*map(float, args)) * ctm[-1]
        elif op == b"Do" and not unsupported[-1] and not marked and not in_text and len(frames) > 1:
            form = resources.raw_get(args[0])
            obj = form.get_object()
            if not isinstance(form, IndirectObject) or obj.get("/Subtype") != "/Form" or "/BBox" not in obj:
                continue
            matrix = fitz.Matrix(*map(float, obj.get("/Matrix", (1, 0, 0, 1, 0, 0))))
            box = (fitz.Rect(obj["/BBox"]) * matrix * ctm[-1] * page.transformation_matrix)
            if (box.is_empty or not page.rect.contains(box) or
                    (box & detected).get_area() < .9 * box.get_area()):
                continue
            program = list(frames[0])
            for frame in frames[1:]:
                program += [([], b"q"), *frame]
            program += [(args, op)] + [([], b"Q")] * (len(frames) - 1)
            selected.append((i, box, program, form))
        elif op != b"Do" and not (op in drawing or (in_text and op in text)):
            # Includes clipping, unknown inherited resources and text clipping.
            unsupported[-1] = True
    return selected if len(frames) == 1 and not in_text and marked == 0 else []


def replay_form_calls(reader, index, selected):
    """Replay only the selected original Form calls and their proved state."""
    original = reader.pages[index]
    writer = PdfWriter()
    dest = writer.add_blank_page(width=float(original.mediabox.width), height=float(original.mediabox.height))
    objects = DictionaryObject()
    for _, _, program, form in selected:
        (name,) = next(args for args, op in program if op == b"Do")
        objects[NameObject(name)] = form.clone(writer)
    dest[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): objects})
    program = ContentStream(None, writer)
    program.operations = [op for _, _, ops, _ in selected for op in [([], b"q"), *ops, ([], b"Q")]]
    dest.replace_contents(program)
    stream = BytesIO()
    writer.write(stream)
    return fitz.open(stream=stream.getvalue(), filetype="pdf")


def omit_form_calls(reader, index, selected):
    """Remove only the selected painted calls; keep the rest of the page stream."""
    writer = PdfWriter()
    page = writer.add_page(reader.pages[index])
    stream = page.get_contents()
    omitted = {i for i, _, _, _ in selected}
    stream.operations = [op for i, op in enumerate(stream.operations) if i not in omitted]
    page.replace_contents(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def remove_complement(source, index, box):
    """Strip complements on an isolated page. Revalidate the result before importing."""
    out = fitz.open()
    out.insert_pdf(source, from_page=index, to_page=index, links=False, annots=False)
    p = out[0]
    for rect in [(0, 0, p.rect.width, box.y0), (0, box.y1, p.rect.width, p.rect.height),
                 (0, box.y0, box.x0, box.y1), (box.x1, box.y0, p.rect.width, box.y1)]:
        p.add_redact_annot(fitz.Rect(rect), fill=False, cross_out=False)
    p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_REMOVE,
                       graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
                       text=fitz.PDF_REDACT_TEXT_REMOVE)
    return out


def occurrences(page, box=None, dx=0, dy=0, *, normalize_fonts=False):
    result = []
    for span in page.get_texttrace():
        font = span['font'].split('+')[-1] if normalize_fonts else span['font']
        for code, gid, origin, bbox in span['chars']:
            x, y = origin[0] - dx, origin[1] - dy
            if box is None or fitz.Point(x, y) in box:
                result.append(((code, gid, font, span['type'], span['opacity'],
                                tuple(span['dir']), tuple(span['color'] or [])),
                               (x, y, span['size'], bbox[0] - dx, bbox[1] - dy,
                                bbox[2] - dx, bbox[3] - dy)))
    return result
