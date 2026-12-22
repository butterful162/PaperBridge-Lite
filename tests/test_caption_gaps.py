"""Whole-caption spacing, plan identity and offline layout keys."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pymupdf as pdf

from caption_layout import bind_caption_gaps
from paperbridge.daily.resources import LOW_MEMORY
from preserve import caption_records
import recovery
import run
from service import fingerprint


class CaptionGapTests(unittest.TestCase):
    text = "Figure 2. Comparison of dense predictions."
    raw = text.replace("of dense", "ofdense")
    target = "图 2. 密集预测对比。"

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.source = self.fixture("source")
        self.stage = self.fixture("staged")
        with pdf.open(self.source) as doc:
            box = caption_records(doc[0])[0]["rect"]
        self.scope = dict(captions={1: [list(box)]}, refused=[], bibliography_ambiguous=[],
                          regions={1: [dict(role="figure", rect=[20, 20, 300, 80])]})

    def fixture(self, name, shift=0, copies=1):
        path = self.folder/(name + ".pdf")
        with pdf.open() as doc:
            for _ in range(copies):
                doc.new_page().insert_text((25 + shift, 100), self.text, fontsize=10)
            doc.save(path)
        return path

    def test_duplicate_incomplete_slot_and_geometry_conflicts(self):
        for wires in ([self.raw, self.raw], [self.raw, self.text], [self.raw[:-1]],
                      [self.raw.replace("dense", "{v1}")], [self.raw.replace("predictions", "pre dictions")]):
            self.assertEqual(bind_caption_gaps(self.source, self.stage, self.scope, wires, wires), ({}, []))
        other = self.fixture("duplicate", copies=2)
        for source, stage in [(other, other), (self.source, self.fixture("moved", shift=.5))]:
            self.assertEqual(bind_caption_gaps(source, stage, self.scope, [self.raw], [self.raw]), ({}, []))

    def test_ambiguous_cross_object_and_wrong_role(self):
        for boxes in ([("figure", 80), ("figure", 130)], [("table", 80)], [("figure", 80), ("table", 105)]):
            self.scope["regions"][1] = [dict(role=k, rect=[20, y-20, 300, y]) for k, y in boxes]
            self.assertEqual(bind_caption_gaps(self.source, self.stage, self.scope, [self.raw], [self.raw]), ({}, []))

    def test_offline_subscription_use_new_logical_key_and_original_wire(self):
        def collect(service, *args, **kwargs):
            service.observed[self.raw] = None
            service.occurrences[self.raw] = 1
            return ()

        def load(folder, name):
            return json.loads((folder/(name + ".json")).read_bytes())

        reviews = {self.text: self.target}
        layout = SimpleNamespace(source_sha256=run.sha(self.source), staged_sha256=run.sha(self.stage),
                                 evidence=lambda *_: {"errors": [], "changes": []})
        policy = run.translation_policy()
        folder = self.folder/"subscription"
        folder.mkdir()
        with patch("run.with_service", collect), patch("live.resume_candidates",
                return_value=(reviews, {})) as resume:
            ready, logical, usage = run.live_candidates(self.source, folder, self.stage, "1", "", None,
                layout, [], (), resource=LOW_MEMORY, scope=self.scope, continuation={"local_repairs": []})
        self.assertEqual(ready, {self.raw: self.target})
        self.assertEqual(logical, reviews)
        self.assertEqual(usage["model_calls"], 0)
        plan = load(folder, "translation-plan")
        proof, = plan["caption_gaps"]
        self.assertEqual((proof["wire"], proof["logical"]), (fingerprint(self.raw), fingerprint(self.text)))
        self.assertEqual(resume.call_args.args[3], [self.text])
        identity = {"backend": "siwc"}
        current = recovery.make_plan([self.text], [self.raw], [[self.text]], [], self.scope, plan, policy, identity)
        self.assertEqual(current["keys"], [recovery.cache_key(self.text, [], policy, identity)])
        self.assertNotEqual(current["keys"][0], recovery.cache_key(self.raw, [], policy, identity))
