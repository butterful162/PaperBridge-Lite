"""Prose boundaries inferred from glyph placement on cleared pages."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pymupdf as pdf
import run
from live import bind_prose_gaps
from paperbridge.daily.resources import LOW_MEMORY


class ProseGapTests(unittest.TestCase):
    text = "Several different methods produce reliable measurements."
    wire = text.replace("methods produce", "methodsproduce")
    regions = {"1": [{"role": "figure", "rect": [10, 120, 200, 200]}]}

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.source = self.fixture("original")
        self.stage = self.fixture("staged")

    def fixture(self, name, shift=0, copies=1, gap=2.35):
        path = self.folder / (name + ".pdf")
        with pdf.open() as doc:
            page = doc.new_page()
            for row in range(copies):
                x = 30 + shift
                for word in self.text.split():
                    page.insert_text((x, 80 + 20*row), word, fontsize=10)
                    x += pdf.get_text_length(word, fontsize=10) + gap
            doc.save(path)
        return path

    def test_only_missing_boundaries_with_matching_geometry(self):
        wire = self.wire + " {v1}"
        mapping, proof = bind_prose_gaps(self.source, self.stage, self.regions, [wire])
        self.assertEqual(mapping, {wire: self.text + " {v1}"})
        self.assertEqual(len(proof), 1)
        self.assertEqual(proof[0]["text"], self.text)
        for stage in (self.fixture("moved", shift=1), self.fixture("repeated", copies=2),
                      self.fixture("wide", gap=6)):
            self.assertEqual(bind_prose_gaps(self.source, stage, self.regions, [wire]), ({}, []))
        self.assertEqual(bind_prose_gaps(self.source, self.stage, {}, [wire]), ({}, []))

    def test_ambiguous_protected_or_conflicting_inputs_unchanged(self):
        for units in ([self.wire, "Also " + self.wire], [self.wire * 2], ['"' + self.wire + '"'],
                      ["Table 7. " + self.wire], [self.wire.replace("methods", "met hods")],
                      [self.text], [self.wire.replace("methods", "{v1}")]):
            with self.subTest(units=units):
                self.assertEqual(bind_prose_gaps(self.source, self.stage, self.regions, units), ({}, []))

    def test_review_uses_corrected_source_and_layout_retains_wire_key(self):
        def collect(service, *args):
            service.observed[self.wire] = None
            return ()

        layout = SimpleNamespace(source_sha256=run.sha(self.source), staged_sha256=run.sha(self.stage),
                                 evidence=lambda *_: {"errors": [], "changes": []})
        scope = dict(regions=self.regions, refused=[], bibliography_ambiguous=[])
        answer = "多种不同的方法都能产生可靠的测量结果。"
        with patch("run.with_service", collect), patch("live.resume_candidates",
                return_value=({self.text: answer}, {})) as resume:
            ready, _, usage = run.live_candidates(self.source, self.folder, self.stage, "1", "", None,
                layout, [], (), continuation={"local_repairs": []}, resource=LOW_MEMORY, scope=scope)
        self.assertEqual(resume.call_args.args[3], [self.text])
        self.assertEqual(ready, {self.wire: answer})
        self.assertEqual(usage["model_calls"], 0)
        plan = json.loads((self.folder/"translation-plan.json").read_bytes())
        self.assertEqual(plan["prose_gaps"][0]["page"], 1)
