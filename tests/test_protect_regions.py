"""Check source-bound table protection using a real synthetic PDF."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.synthetic_regions import DETECTED, REVIEWED, fixture
from preserve import delta, paint, pdf, prepare
from run import read_bound_regions


class BoundRegionTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.source, self.manifest = fixture(self.folder)

    def run_fixture(self, regions=(), evidence=None):
        # Fix only detector output, so this fixture exercises real PDF
        # isolation, original glyph and paint checks independently of ONNX.
        with patch("preserve.visual_boxes", return_value=[("table", pdf.Rect(DETECTED))]):
            return prepare(self.source, self.folder / "cleared.pdf", None,
                           bound_regions=regions, region_evidence=evidence)

    def test_reviewed_boundary_preserves_table_and_leaves_caption(self):
        _, _, _, _, refusals, _ = self.run_fixture()
        [refusal] = refusals
        self.assertEqual(refusal["rect"], list(DETECTED))
        self.assertIn("caption overlap", refusal["reasons"])
        evidence = []
        plans, _, _, _, refusals, _ = self.run_fixture(
            read_bound_regions(self.manifest, self.source), evidence)
        self.assertFalse(refusals)
        [check] = evidence
        self.assertTrue(check["pixel_checks_exact"])
        self.assertEqual(check["pixel_check_scales"], [1, 2, 3])
        [(role, box, carrier)] = plans[1]
        self.assertEqual((role, list(box)), ("table", list(REVIEWED)))
        with (pdf.open(self.source) as original, pdf.open(self.folder / "cleared.pdf") as cleared,
              pdf.open(stream=carrier, filetype="pdf") as isolated):
            self.assertEqual(delta(paint(original[0], box), paint(isolated[0], box)), 0)
            self.assertNotIn("Example A", cleared[0].get_text())
            self.assertIn("Table 1. Synthetic timing results.", cleared[0].get_text())
            self.assertIn("The experiment uses a fixed input.", cleared[0].get_text())

    def test_stale_source_region_text_and_caption_fail_closed(self):
        original = json.loads(self.manifest.read_text(encoding="utf-8"))
        for changes, error in (
            ({"page": 2}, "outside the original PDF"),
            ({"detected_rect": [49, *DETECTED[1:]]}, "current isolation refusal"),
            ({"text_sha256": "0" * 64}, "text differs"),
            ({"rect": [52, 75, 258, 168]}, "caption paint"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, error):
                self.run_fixture([{**original["regions"][0], **changes}])
        self.manifest.write_text(json.dumps({**original, "source_sha256": "0" * 64}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "original PDF SHA-256"):
            read_bound_regions(self.manifest, self.source)
