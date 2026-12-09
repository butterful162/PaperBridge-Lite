"""Exercise real PDF carrier, caption and final-output boundaries."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from check import read_caption_boundaries
from examples.synthetic_regions import DETECTED, fixture
from pypdf import PdfReader
from preserve import erase, finish, form_isolation, pdf, prepare, restore, verify_isolation
from run import read_bound_regions


class RegionBoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def figure(self, name, caption_bottom=117):
        path = self.folder / f"{name}.pdf"
        with pdf.open() as image, pdf.open() as paper:
            chart = image.new_page(width=200, height=63)
            chart.draw_rect(pdf.Rect(1, 1, 199, 62))
            chart.insert_text((15, 27), "Native chart label")
            page = paper.new_page(width=300, height=200)
            page.show_pdf_page(pdf.Rect(40, 40, 240, 103), image, 0)
            page.insert_text((40, caption_bottom), "Figure 1. External caption.")
            page.insert_text((40, 156), "Independent source prose.")
            paper.save(path)
        return path

    def isolate(self, source, page):
        captions = [pdf.Rect(38, 96, 258, 124)]
        detected = pdf.Rect(41, 41, 239, 102)
        return form_isolation(page, page, PdfReader(source), detected, lambda box: True, captions)

    def test_extraction_overlap_separates_and_survives_final_readback(self):
        source = self.figure("figure")
        cleared = self.folder / "cleared.pdf"
        with pdf.open(source) as original:
            box, carrier, cut, proof = self.isolate(source, original[0])
            self.assertEqual(len(proof["caption_boundary"]), 1)
            self.assertEqual(proof["exterior_max_deltas"], [0, 0, 0])
            with pdf.open(stream=carrier, filetype="pdf") as native:
                self.assertEqual(native[0].get_text().strip(), "Native chart label")
            with pdf.open(stream=cut, filetype="pdf") as temp:
                self.assertIn("External caption.", temp[0].get_text())
                self.assertIn("Independent source prose.", temp[0].get_text())
                erase(temp[0], pdf.Rect(40, 105, 260, 127), images=0, graphics=0)
                temp[0].insert_text((40, 117), "图一：独立的中文图注。", fontname="china-s")
                temp.save(cleared)
        plan = {"region_protection": {"regions": [{"page": 1, "role": "figure",
                                                   "rect": list(box), **proof}]}}
        outputs = (self.folder/"zh.pdf", self.folder/"en-zh.pdf")
        finish(cleared, source, {1: [("figure", box, carrier)]}, [], outputs, self.folder, [])
        with pdf.open(source) as original, pdf.open(outputs[0]) as zh, pdf.open(outputs[1]) as dual:
            self.assertTrue(read_caption_boundaries(original, zh, dual, plan))
            self.assertIn("独立的中文图注", zh[0].get_text())
            self.assertNotIn("External caption.", zh[0].get_text())
            zh[0].insert_text((50, 76), "Duplicated label")
            with self.assertRaisesRegex(ValueError, "changed after caption-boundary restoration"):
                read_caption_boundaries(original, zh, dual, plan)

    def test_actual_caption_ink_inside_figure_is_rejected(self):
        source = self.figure("paint-overlap", caption_bottom=107)
        with pdf.open(source) as original:
            self.assertIsNone(self.isolate(source, original[0]))

    def test_table_top_rule_cannot_be_left_in_translation_input(self):
        source, manifest = fixture(self.folder)
        bound, = read_bound_regions(manifest, source)
        narrower = {**bound, "rect": [52, 116, 258, 168]}
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(DETECTED))]):
            with self.assertRaisesRegex(ValueError, "leaves original table paint"):
                prepare(source, self.folder/"not-cleared.pdf", None, bound_regions=[narrower])

    def test_lost_prose_leaked_label_duplicate_region_and_layout_ink_fail(self):
        source = self.figure("safety")
        with pdf.open(source) as original:
            box, carrier, cut, _ = self.isolate(source, original[0])
            with pdf.open(stream=cut, filetype="pdf") as temp:
                erase(temp[0], pdf.Rect(39, 139, 285, 171), images=0, graphics=0)
                self.assertIsNone(verify_isolation(original[0], original[0], box, carrier, temp.tobytes()))
            with pdf.open(stream=cut, filetype="pdf") as temp:
                temp[0].insert_text((50, 105), "侵入图形的题注", fontname="china-s")
                collision = self.folder/"collision.pdf"
                temp.save(collision)
        clear_path = self.folder/"clear.pdf"
        clear_path.write_bytes(cut)
        item = ("figure", box, carrier)
        for input_path, items in ((source, [item]), (clear_path, [item, item]), (collision, [item])):
            with self.subTest(input=input_path.name), self.assertRaisesRegex(ValueError, "occupied after typesetting"):
                restore(input_path, source, {1: items}, [], self.folder/"invalid.pdf", (), {}, None)


if __name__ == "__main__":
    unittest.main()
