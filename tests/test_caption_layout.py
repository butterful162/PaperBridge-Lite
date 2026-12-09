"""Source-bound caption layout and the pre-candidate scope gate."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
import pymupdf as pdf

from caption_layout import CaptionLayout, YoloBox, YoloResult, native_captions, repair_box
from run import live_candidates, sha, verify_final_caption_layout


class CaptionLayoutTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.source = self.folder / "caption.pdf"
        self.names = {4: "plain text", 21: "table_caption"}
        self.text = "Table 1. A compact caption compares SFS-CNet in bold\nand marks the result with †."

    def fixture(self, *, second=None, neighbor=False, rotation=0):
        plans = {}
        with pdf.open() as document:
            for index, text in enumerate([self.text] if second is None else [self.text, second], 1):
                page = document.new_page()
                writer = pdf.TextWriter(page.rect)
                for line, value in enumerate(text.splitlines()):
                    writer.append((50, 140 + 12 * line), value, font=pdf.Font("helv"), fontsize=10)
                writer.write_text(page)
                if neighbor:
                    page.insert_text((70, 168), "Adjacent English body", fontsize=10)
                page.set_rotation(rotation)
                plans[index] = [("table", pdf.Rect(49, 70, 450, 128), None)]
            document.save(self.source)
        return plans

    def native(self, document, plans):
        return native_captions(document, plans)[0][0]

    def wrong(self, caption, *, bottom=None):
        # Use the first word with a broad cut across subsequent prose.
        word = next(w for w in caption.words if w.x0 > caption.box.x0 + 40 and w.width > 10)
        edge = (word.x0 + word.x1) / 2
        return self.out([edge, caption.box.y0 - 1, caption.box.x1 + 1, bottom or caption.box.y1 + 1])

    def out(self, rect, role=4):
        box = YoloBox(data=np.array([*rect, .9, role], dtype=np.float32))
        return YoloResult(self.names, boxes=[box])

    def test_native_words_and_placeholder_are_bound_to_one_complete_wire(self):
        plans = self.fixture()
        with pdf.open(self.source) as document:
            caption = self.native(document, plans)
            wrong = self.wrong(caption)
            page_info = SimpleNamespace(page_number=0)
            base = SimpleNamespace(stride=32, handle_document=lambda *_: iter([(page_info, wrong)]))
            wrapper = CaptionLayout(base, self.source, self.source, plans, sha(self.source), sha(self.source))
            projection, result = next(wrapper.handle_document([page_info], document, None, None))
            self.assertIs(projection, page_info)
            self.assertEqual(wrapper.stride, 32)
            self.assertEqual(result.names[result.boxes[0].cls], "table_caption")
            wire = self.text.replace("\n", " ").replace("†", "{v1}")
            success = wrapper.evidence([wire], {0})
            self.assertFalse(success["errors"])
            self.assertEqual(success["changes"][0]["wire"], [wire])
            for bad in (wire.replace("{v1}", ""), wire.replace("SFS-CNet", "SFSCNet"),
                        wire.replace("{v1}", "{v2}"), wire[:25]):
                self.assertTrue(wrapper.evidence([bad], {0})["errors"])
            wrapper.reset()
            self.assertTrue(wrapper.evidence([wire], {0})["errors"])

    def test_complete_caption_and_native_paragraph_break_are_untouched(self):
        plans = self.fixture(second=self.text.replace("\nand", ".\nAnd"))
        with pdf.open(self.source) as document:
            caption = self.native(document, plans)
            correct = self.out(list(caption.box), 21)
            self.assertEqual(repair_box(caption, document[0], correct, correct.boxes), (None, None))
            self.assertNotIn(1, native_captions(document, plans))

    def test_neighboring_body_blocks_exclusion_of_plain_text_box(self):
        plans = self.fixture(neighbor=True)
        with pdf.open(self.source) as document:
            caption = self.native(document, plans)
            wrong = self.wrong(caption, bottom=170)
            fixed, error = repair_box(caption, document[0], wrong, wrong.boxes)
            self.assertIsNone(fixed)
            self.assertIn("neighboring text", error)

    def test_duplicate_caption_text_has_no_unambiguous_wire_association(self):
        plans = self.fixture(second=self.text)
        with pdf.open(self.source) as document:
            caption = self.native(document, plans)
            self.assertFalse(caption.unique)
            wrong = self.wrong(caption)
            fixed, error = repair_box(caption, document[0], wrong, wrong.boxes)
            self.assertIsNone(fixed)
            self.assertIn("ambiguous", error)

    def test_rotated_page_keeps_its_layout_and_cannot_supply_a_safe_plan(self):
        plans = self.fixture(rotation=90)
        with pdf.open(self.source) as document:
            caption = self.native(document, plans)
            wrong = self.wrong(caption)
            fixed, error = repair_box(caption, document[0], wrong, wrong.boxes)
            self.assertIsNone(fixed)
            self.assertIn("coordinate identity", error)

    def test_known_caption_error_prevents_candidate_access_in_both_modes(self):
        self.fixture()

        def collect(service, *_):
            service.observed["Table 1. Fragment"] = None
            return ()

        for name, options in (("translate", {"subscription": Mock()}), ("resume", {"continuation": {}})):
            with self.subTest(name=name):
                task = self.folder / name
                task.mkdir()
                scope = {"refused": [], "bibliography_ambiguous": []}
                layout = Mock()
                layout.evidence.return_value = {"changes": [], "errors": [{"page": 1, "reason": "test cut"}]}
                with (patch("run.with_service", collect),
                      patch("siwc_backend.SubscriptionBackend") as cloud,
                      patch("live.resume_candidates") as resume):
                    with self.assertRaisesRegex(RuntimeError, "SCOPE_BLOCKED before translation or resume"):
                        live_candidates(self.source, task, self.source, "1", None, None, layout,
                                        [], [], scope=scope, **options)
                    cloud.assert_not_called()
                    resume.assert_not_called()
                self.assertEqual(scope["safety"]["status"], "SCOPE_BLOCKED")

    def test_final_pass_must_observe_same_source_and_caption_box(self):
        planned = {"source_sha256": "source", "staged_sha256": "staged",
                   "changes": [{"page": 1, "inserted_rect": [10, 15, 100, 30]}], "errors": []}
        verify_final_caption_layout(self.folder, planned, planned)
        for changed in ({**planned, "staged_sha256": "other"}, {**planned, "changes": []}):
            with self.assertRaisesRegex(ValueError, "changed during the final pass"):
                verify_final_caption_layout(self.folder, changed, planned)


if __name__ == "__main__":
    unittest.main()
