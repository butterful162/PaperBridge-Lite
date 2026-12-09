from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import pymupdf as pdf

from adapter import Config
from diagnostics import atomic_json
from live import resume_candidates
from run import PROJECT, sha
from service import CodexCandidates, LitePolicy, cache_key, fingerprint


class LegacyResumeTests(unittest.TestCase):
    def test_old_cache_witness_remains_valid_but_cannot_be_used_for_siwc(self):
        with TemporaryDirectory() as temporary:
            host = Path(temporary)
            prior = host/"work/legacy"
            prior.mkdir(parents=True)
            source = host/"original.pdf"
            reviewed_unit, rejected_unit = "The sample is complete.", "The output is correct."
            with pdf.open() as doc:
                page = doc.new_page()
                page.insert_text((50,50),reviewed_unit)
                page.insert_text((50,80),rejected_unit)
                doc.save(source)
            digest = sha(source)
            policy = LitePolicy(PROJECT/"translation-instructions.txt",PROJECT/"cv-glossary.json")
            context = [{"role":"user","content":"Paper title for context: Demo"}]
            config = Config(model_alias="paperbridge-lite")
            cache = host/"cache/live.sqlite3"
            CodexCandidates(None,policy,cache,prior/"unused.log")
            with closing(sqlite3.connect(cache)) as db,db:
                db.execute("INSERT INTO reviewed VALUES (?,?)",
                           (cache_key(reviewed_unit,context,policy,config),"样本齐备。"))
            atomic_json(prior/"run-receipt.json",{"error":None,"exit_code":1,"remaining_at_job_close":[]})
            atomic_json(prior/"translation-plan.json",{"title":"Demo","source_sha256":digest})
            atomic_json(prior/"reviewed.json",{reviewed_unit:"样本齐备。"})
            atomic_json(prior/"rejected.json",{rejected_unit:"definition_changed"})
            spec = {"prior_run":"legacy","source_sha256":digest,"scope_reconciled":True,
                    "plan_fingerprint":fingerprint(sorted((reviewed_unit,rejected_unit))),
                    "prior_sha256":{name:sha(prior/name) for name in ("reviewed.json","rejected.json")},
                    "local_repairs":{rejected_unit:{"source_page":1,"source_anchors":[rejected_unit],
                                                  "target":"输出正确。"}}}
            result,stat = resume_candidates(source,prior.parent,spec,[reviewed_unit,rejected_unit],policy)
            self.assertEqual(result,{reviewed_unit:"样本齐备。",rejected_unit:"输出正确。"})
            self.assertEqual(stat["reused_reviewed"],1)
            atomic_json(prior/"translation-usage.json",{"backend":"siwc-responses-text-v1"})
            with self.assertRaisesRegex(ValueError,"does not support SIWC"):
                resume_candidates(source,prior.parent,spec,[reviewed_unit,rejected_unit],policy)
