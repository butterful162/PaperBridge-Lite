"""Isolated, offline PDF finishing fixtures. No layout assets or model required."""
from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
import pymupdf as pdf

from paperbridge.daily.resources import LOW_MEMORY
from pdf_text_mapping import repair_text_mapping
from preserve import finish


def program(name, blank):
    order = [".notdef", "X", "Y", "other", "gap"]
    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder(order)
    fb.setupCharacterMap({88: "X", 89: "Y", 90: "other", blank: "gap"})
    glyphs = {}
    for key in order:
        pen = TTGlyphPen(None)
        if key in ("X", "Y"):
            pen.moveTo((0, 0))
            pen.lineTo((200, 500))
            pen.lineTo((400, 0))
            pen.closePath()
        glyphs[key] = pen.glyph()
    fb.setupGlyf(glyphs)
    fb.setupHorizontalMetrics({key: (500, 0) for key in order})
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable({"familyName": name, "styleName": "Regular", "psName": name, "fullName": name})
    fb.setupOS2()
    fb.setupPost()
    fb.setupMaxp()
    out = BytesIO()
    fb.save(out)
    return out.getvalue()


def ref(doc, font):
    return int(doc.xref_get_key(font, "ToUnicode")[1].split()[0])


def fixture(shared=False, extra=b"", cid_map=False):
    with pdf.open() as doc:
        page = doc.new_page(width=180, height=100)
        x = page.insert_font(fontname="One", fontbuffer=program("PlainOne", 32))
        page.insert_text((10, 20), "X Y", fontname="One")
        cmap = ref(doc, x)
        doc.update_stream(cmap, b"""/CIDInit /ProcSet findresource begin
12 dict begin begincmap
/CMapName /Demo def /CMapType 2 def
1 begincodespacerange <0000><ffff> endcodespacerange
1 beginbfrange <0001><0002><0058> endbfrange
2 beginbfchar <0006><00660069> <0007><D83DDE01> endbfchar
""" + extra + b"\nendcmap CMapName currentdict /CMap defineresource pop end end")
        if shared:
            y = page.insert_font(fontname="Two", fontbuffer=program("PlainTwo", 0x200B))
            doc.xref_set_key(y, "ToUnicode", f"{cmap} 0 R")
            page.insert_text((10, 50), "X\u200bY", fontname="Two")
        if cid_map:
            cid = int(doc.xref_get_key(x, "DescendantFonts")[1][1:].split()[0])
            table = doc.get_new_xref()
            doc.update_object(table, "<<>>")
            doc.update_stream(table, bytes.fromhex("0000 0001 0002 0004 0003"))
            doc.xref_set_key(cid, "CIDToGIDMap", f"{table} 0 R")
        return doc.tobytes()


def math_pdf(*, alias=False, brace=False):
    from fontTools import t1Lib as t1
    from fontTools.misc.psCharStrings import T1CharString
    names = [".notdef", "bracketleftbig", "bracketrightBig", "summationdisplay",
             "parenleftbigg", "parenrightBigg", "unknown"]
    if brace:
        names[1] = "braceleftBigg"
    encoding = [".notdef"] * 256
    encoding[65:71] = names[1:]
    if alias:
        encoding[90] = names[1]
    font = t1.T1Font.__new__(t1.T1Font)
    font.encoding = "ascii"
    font.font = dict(FontName="DemoMath", FontType=1, PaintType=0,
                     FontMatrix=[0.001, 0, 0, 0.001, 0, 0], FontBBox=[0, 0, 500, 700],
                     Encoding=encoding,
                     Private=dict(RD=t1.RD_value, ND=t1.ND_values[0], NP=t1.PD_values[0],
                                  lenIV=4, Subrs=[], BlueValues=[]),
                     CharStrings={name: T1CharString(program=[0, 500, "hsbw", 0, 0, "rmoveto",
                                                              200, 500, "rlineto", 200, -500,
                                                              "rlineto", "closepath", "endchar"])
                                  for name in names})
    program = font.createData()
    with pdf.open() as doc:
        def add(obj, data=None):
            x = doc.get_new_xref()
            doc.update_object(x, obj)
            if data is not None:
                doc.update_stream(x, data)
            return x

        page = doc.new_page(width=180, height=100)
        n = program.index(b"eexec ") + 6
        end = program.index(b"0" * 64)
        file = add(f"<</Length1 {n} /Length2 {end-n} /Length3 {len(program)-end}>>", program)
        descriptor = add("<</Type/FontDescriptor/FontName/DemoMath/Flags 4/FontBBox[0 0 500 700]"
                         f"/ItalicAngle 0/Ascent 800/Descent -200/CapHeight 700/StemV 80/FontFile {file} 0 R>>")
        cmap = add("<<>>", b"begincmap 1 begincodespacerange <00><ff> endcodespacerange\n"
                   b"1 beginbfchar <47><0047> endbfchar endcmap")
        x = add("<</Type/Font/Subtype/Type1/BaseFont/DemoMath/FirstChar 65/LastChar 70"
                f"/Widths[500 500 500 500 500 500]/FontDescriptor {descriptor} 0 R/ToUnicode {cmap} 0 R>>")
        doc.xref_set_key(page.xref, "Resources", f"<</Font<</Demo {x} 0 R>>>>")
        page.set_contents(add("<<>>", b"BT /Demo 16 Tf 20 40 Td (ABCDEF) Tj ET"))
        return doc.tobytes()


class TextMapping(unittest.TestCase):
    def test_type1_content_codes_and_aliases(self):
        import pdf_text_mapping as mapping
        for alias in (False, True):
            with pdf.open(stream=math_pdf(alias=alias, brace=True), filetype="pdf") as doc:
                before = doc[0].get_pixmap().samples
                hits = [(name, 99, gids) for name, _, gids in mapping._codes(doc[0])]
                with patch.object(mapping, "_codes", return_value=hits):
                    result = repair_text_mapping(doc)
                changes = {c["code"]: c for c in result["repairs"][0]["changes"]}
                self.assertEqual("41" in changes, not alias)
                if not alias:
                    self.assertEqual(changes["41"]["unicode"], "007B")
                    self.assertEqual(changes["41"]["uses"][0]["content_code"], 65)
                self.assertEqual(changes["43"]["unicode"], "2211")
                self.assertEqual(doc[0].get_pixmap().samples, before)

    def test_type1_unconfirmed_run_blocked(self):
        with pdf.open(stream=math_pdf(), filetype="pdf") as doc:
            with patch("pdf_text_mapping._direct_codes", return_value={1: {65: 1, 66: 1}}):
                self.assertFalse(repair_text_mapping(doc)["repairs"])
            self.assertFalse(doc.is_dirty)

    def test_shared_map_conflict_isolated(self):
        with pdf.open(stream=fixture(shared=True), filetype="pdf") as doc:
            good, other = [row[0] for row in doc[0].get_fonts()]
            original = ref(doc, good)
            self.assertEqual(original, ref(doc, other))
            old = doc.xref_stream(original)
            result = repair_text_mapping(doc)
            self.assertEqual([r["xref"] for r in result["repairs"]], [good])
            self.assertEqual([r["xref"] for r in result["unresolved"]], [other])
            self.assertEqual(ref(doc, other), original)
            self.assertEqual(doc.xref_stream(original), old)
            new = doc.xref_stream(ref(doc, good))
            self.assertEqual(sha256(new).hexdigest(), result["repairs"][0]["after_sha256"])
            self.assertEqual(new.replace(b"\n1 beginbfchar\n<0004><0020>\nendbfchar\n", b""), old)
            with pdf.open(stream=doc.tobytes(), filetype="pdf") as saved:
                self.assertEqual(saved[0].get_text().splitlines(), ["X Y", "X\x04Y"])
                self.assertFalse(repair_text_mapping(saved)["repairs"])

    def test_non_identity_and_ambiguous_name(self):
        for shared in (True, False):
            with self.subTest(shared=shared), pdf.open(
                    stream=fixture(shared=shared, cid_map=not shared), filetype="pdf") as doc:
                if shared:
                    x = doc[0].get_fonts()[1][0]
                    doc.xref_set_key(x, "BaseFont", "/PlainOne")
                with pdf.open(stream=doc.tobytes(), filetype="pdf") as saved:
                    size = saved.xref_length()
                    result = repair_text_mapping(saved)
                    self.assertFalse(result["repairs"])
                    self.assertTrue(result["unresolved"])
                    self.assertEqual(saved.xref_length(), size)
                    self.assertFalse(saved.is_dirty)

    def test_valid_and_explicit_replacement_preserved(self):
        for code in (b"0020", b"00A0", b"0003", b"FFFD"):
            extra = b"1 beginbfrange <0004><0004> [<" + code + b">] endbfrange"
            with self.subTest(code=code), pdf.open(stream=fixture(extra=extra), filetype="pdf") as doc:
                result = repair_text_mapping(doc)
                self.assertFalse(result["repairs"])
                # MuPDF treats both explicit C0 and U+FFFD as unknown. Neither
                # permits overriding a code already occupied by the range.
                if code in (b"0003", b"FFFD"):
                    self.assertEqual(len(result["unresolved"]), 1)
                    self.assertIn("already mapped", result["unresolved"][0]["reason"])
                else:
                    self.assertFalse(result["unresolved"])
                self.assertFalse(doc.is_dirty)

    def test_inherited_map_and_missing_stream(self):
        for inherited in (True, False):
            with self.subTest(inherited=inherited), pdf.open(stream=fixture(), filetype="pdf") as doc:
                x = doc[0].get_fonts()[0][0]
                if inherited:
                    doc.xref_set_key(ref(doc, x), "UseCMap", "/Identity-H")
                else:
                    doc.xref_set_key(x, "ToUnicode", "null")
                with pdf.open(stream=doc.tobytes(), filetype="pdf") as saved:
                    result = repair_text_mapping(saved)
                    self.assertFalse(result["repairs"])
                    self.assertTrue(result["unresolved"])
                    self.assertFalse(saved.is_dirty)

    def test_type1_math_unknown_and_differences(self):
        with pdf.open(stream=math_pdf(), filetype="pdf") as doc:
            self.assertEqual(doc[0].get_text().strip(), "ABCDEF")
            pixels = doc[0].get_pixmap().samples
            result = repair_text_mapping(doc)
            self.assertEqual([r["code"] for r in result["unresolved"]], ["46"])
            with pdf.open(stream=doc.tobytes(), filetype="pdf") as saved:
                self.assertEqual(saved[0].get_text().strip(), "[]∑()F")
                self.assertEqual(saved[0].get_pixmap().samples, pixels)
        with pdf.open(stream=math_pdf(), filetype="pdf") as doc:
            x = doc[0].get_fonts()[0][0]
            doc.xref_set_key(x, "Encoding", "<</Differences[65/bracketrightBig]>>")
            with pdf.open(stream=doc.tobytes(), filetype="pdf") as saved:
                result = repair_text_mapping(saved)
                self.assertFalse(result["repairs"])
                self.assertTrue(any("Differences" in row["reason"] for row in result["unresolved"]))
                self.assertFalse(saved.is_dirty)

    def test_math_and_links_through_finish(self):
        from test_link_restoration import source_pdf
        from paperbridge.link_objects import read_links
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            base, source = folder / "links.pdf", folder / "math.pdf"
            source_pdf(base)
            with pdf.open(base) as doc, pdf.open(stream=math_pdf(), filetype="pdf") as math:
                doc.insert_pdf(math)
                doc.save(source)
            paths = [folder / "mono.pdf", folder / "dual.pdf"]
            finish(source, source, {}, [1, 2], paths, folder, [], live=True)
            receipt = json.loads((folder / "finishing.json").read_text("utf8"))
            for side in ("left", "mono_right"):
                self.assertEqual(receipt["text_mapping"][side]["unresolved"][0]["code"], "46")
            for count, path in enumerate(paths, 1):
                with pdf.open(path) as doc:
                    self.assertEqual(doc[2].get_text().count("[]∑()F"), count)
                self.assertEqual([link.destination.point for link in read_links(path)[1]],
                                 [(42, 65), (352, 65)][:count])

    def test_shared_finish(self):
        for optimized, fallback in ((False, False), (True, False), (True, True), (False, True)):
            with self.subTest(optimized=optimized, fallback=fallback), TemporaryDirectory() as tmp:
                folder = Path(tmp)
                (folder / "pdf").mkdir()
                source, translated = folder / "source.pdf", folder / "rendered.pdf"
                raw = fixture()
                source.write_bytes(raw)
                with pdf.open(stream=raw, filetype="pdf") as src, pdf.open() as render:
                    self.assertEqual(src[0].get_text().strip(), "X\x04Y")
                    render.new_page(width=180, height=100).show_pdf_page(src[0].rect, src, 0)
                    render.save(translated)
                paths = [folder / "pdf" / name for name in ("mono.pdf", "dual.pdf")]
                target = "pdf_lossless.poppler_tools" if optimized else "pymupdf.Document.subset_fonts"
                failure = patch(target, side_effect=RuntimeError("forced fallback"))
                with failure if fallback else nullcontext():
                    finish(translated, source, {}, [], paths, folder, [], live=True,
                           lossless_resource=LOW_MEMORY if optimized else None)
                self.assertEqual(source.read_bytes(), raw)
                for count, path in enumerate(paths, 1):
                    with pdf.open(path) as doc:
                        self.assertEqual(doc[0].get_text().count("X Y"), count)
                        self.assertEqual(len(doc[0].search_for("X Y")), count)
                        for x, *_ in doc[0].get_fonts():
                            self.assertIn(b"<0004><0020>", doc.xref_stream(ref(doc, x)))
                receipt = json.loads((folder / "finishing.json").read_text("utf8"))
                for output in ("mono", "dual"):
                    compression = receipt[output]["compression"]
                    if fallback:
                        self.assertEqual(compression["before"], compression["after"])
                        self.assertIn("forced fallback", compression.get("reason", compression.get("subset")))
                    elif optimized:
                        self.assertEqual(compression["status"], "PASS", compression)
                    else:
                        self.assertIn("exact text", compression["subset"])
                for side in ("left", "mono_right"):
                    proof = receipt["text_mapping"][side]
                    self.assertFalse(proof["unresolved"])
                    self.assertEqual(proof["repairs"][0]["changes"][0]["code"], "0004")


if __name__ == "__main__":
    unittest.main(verbosity=2)
