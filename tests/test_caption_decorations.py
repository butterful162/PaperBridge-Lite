"""Native caption line removal preserves the neighboring page content."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pymupdf as pdf
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from caption_decorations import clear_caption_underlines, underlines
from preserve import matches_glyphs, occurrences


class CaptionDecorationTests(unittest.TestCase):
    def fixture(self, path):
        writer = PdfWriter()
        page = writer.add_blank_page(612, 792)
        name = NameObject
        page[name("/Resources")] = DictionaryObject({
            name("/Font"): DictionaryObject({
                name("/F1"): DictionaryObject({
                    name("/Type"): name("/Font"), name("/Subtype"): name("/Type1"),
                    name("/BaseFont"): name("/Helvetica"), name("/Encoding"): name("/WinAnsiEncoding"),
                }),
            }),
        })
        intro = "Table 1. Results are shown in bold and "
        font = pdf.Font("helv")
        x = 50 + font.text_length(intro, fontsize=10)
        width = font.text_length("underline", fontsize=10)
        source = (
            f"BT /F1 10 Tf 1 0 0 1 50 650 Tm [({intro})(underline)] TJ ET\n"
            f"q [] 0 d 1 0 0 1 {x:.6f} 648.6 cm 0 G 0.379 w 0 0 m {width:.6f} 0 l S Q\n"
            "BT /F1 10 Tf 1 0 0 1 100 610 Tm [(a)] TJ ET\n"
            "q [] 0 d 1 0 0 1 99 606 cm 0 G 0.379 w 0 0 m 9 0 l S Q\n"
            "BT /F1 10 Tf 1 0 0 1 100 595 Tm [(b)] TJ ET\n"
            "q [] 0 d 1 0 0 1 50 700 cm 0 G 0.379 w 0 0 m 250 0 l S Q\n"
        )
        contents = DecodedStreamObject()
        contents.set_data(source.encode("ascii"))
        page.replace_contents(contents)
        writer.write(path)

    def test_underline_removal_preserves_fraction_line_table_line_and_letters(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            source, target = root / "original.pdf", root / "cleared.pdf"
            self.fixture(source)
            plans = {1: [("table", pdf.Rect(48, 70, 302, 120), None)]}
            with pdf.open(source) as doc:
                self.assertEqual(len(list(underlines(doc[0], plans[1]))), 1)
                self.assertEqual(len(doc[0].get_drawings()), 3)
            actual, evidence = clear_caption_underlines(source, source, target, plans)
            self.assertEqual(actual, target)
            self.assertFalse(evidence["errors"])
            self.assertEqual(evidence["changes"][0]["outside_max_deltas"], [0, 0, 0])
            with pdf.open(source) as before, pdf.open(target) as after:
                self.assertTrue(matches_glyphs(occurrences(before[0]), occurrences(after[0])))
                ys = [round(draw["rect"].y0) for draw in after[0].get_drawings()]
                self.assertCountEqual(ys, [92, 186])

    def test_protected_region_cannot_lose_a_stroke(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            source, target = root / "original.pdf", root / "untouched.pdf"
            self.fixture(source)
            plans = {1: [("table", pdf.Rect(45, 80, 340, 147), None)]}
            actual, evidence = clear_caption_underlines(source, source, target, plans)
            self.assertEqual(actual, source)
            self.assertFalse(target.exists())
            self.assertFalse(evidence["changes"])


if __name__ == "__main__":
    unittest.main()
