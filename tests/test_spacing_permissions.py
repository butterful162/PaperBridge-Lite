from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pymupdf as pdf

from caption_layout import bind_caption_gaps
from live import bind_prose_gaps
from preserve import caption_records
from adapter import AdapterError
from service import MARKERS, numbers, spacing_safe, validate


class SpacingSignatures(unittest.TestCase):
    regions = {1: [{"role": "figure", "rect": [10, 140, 200, 220]}]}

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
    def fixture(self, name, text, caption=False):
        path = self.folder/(name + ".pdf")
        with pdf.open() as doc:
            page = doc.new_page()
            x = 30
            for word in ([text] if caption else text.split()):
                page.insert_text((x, 100), word, fontsize=10)
                x += pdf.get_text_length(word, fontsize=10) + 2.35
            doc.save(path)
        return path

    def test_numbers_and_equal_number_dimension_conflicts(self):
        for i, (text, pair) in enumerate([
            ("The values 10 20 produce reliable results.", "10 20"),
            ("The temperature drops around -5 degrees today.", "around -5"),
            ("The input size is 64 x 32 with padding.", "is 64"),
        ]):
            raw = text.replace(pair, pair.replace(" ", ""))
            if i == 2:
                self.assertEqual(numbers(text, MARKERS.pattern), numbers(raw, MARKERS.pattern))
            with self.subTest(text=text), self.assertLogs("service", "WARNING") as logs:
                src = self.fixture("prose"+str(i), text)
                self.assertEqual(bind_prose_gaps(src, src, self.regions, [raw]), ({}, []))
                cap = self.fixture("cap"+str(i), "Figure 2. "+text, caption=True)
                with pdf.open(cap) as doc:
                    rect = caption_records(doc[0])[0]["rect"]
                scope = dict(regions={1: [{"role": "figure", "rect": [20, 20, 310, 80]}]},
                             captions={1: [list(rect)]})
                wires = ["Figure 2. "+raw]
                self.assertEqual(bind_caption_gaps(cap, cap, scope, wires, wires), ({}, []))
            self.assertEqual(len(logs.output), 2)
            self.assertTrue(all(("dimensions" if i == 2 else "numbers") in msg for msg in logs.output))
        self.assertFalse(spacing_safe("Compare {v1}/{v2}", "Compare {v1}/ {v2}"))

    def test_siwc_retains_strict_formula_order_and_ratios(self):
        source = "Compare {v1}/{v2} with {v3}."
        validate(source, "对照 {v1}/{v2} 和 {v3}。")
        for target in ("{v2}/{v1} 和 {v3}", "{v1} 和 {v2}/{v3}", "{v1} {v2} {v3}"):
            with self.subTest(target=target), self.assertRaises(AdapterError) as failure:
                validate(source, target)
            self.assertEqual(failure.exception.code, "markers_changed")
