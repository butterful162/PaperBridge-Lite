import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from document_terms import build
from run import require_document_term_audit, translation_policy
from service import MARKERS


class FinalDocumentAuditTests(unittest.TestCase):
    sources = ['Quantum Drift Kernel (QDK) helps the sample in a dry chamber.', 'We used QDK.']

    def setUp(self):
        work=TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.folder=Path(work.name)
        self.policy=translation_policy(build(self.sources,'a'*64,MARKERS.pattern),self.sources)
        self.candidates=dict(zip(self.sources,('QDK 有助于样品在干燥舱保持稳定。','我们使用了 QDK。'),strict=True))

    def receipt(self):
        return json.loads((self.folder/'document-term-audit.json').read_bytes())

    def check(self):
        return require_document_term_audit(self.folder,self.sources,self.candidates,self.policy,{})

    def test_notes_pass_with_candidate_binding(self):
        self.check()
        audit=self.receipt()
        self.assertEqual((audit['status'],audit['reviewed']),('CHECKED_WITH_NOTES',2))
        self.assertEqual(audit['findings'][0]['code'],'advisory_variant')
        self.assertRegex(audit['candidate_sha256'],r'^[a-f0-9]{64}$')
        self.assertFalse((self.folder/'error-summary.json').exists())

    def test_unresolved_exact_identifier_blocks(self):
        self.candidates[self.sources[1]]='我们使用了该方法。'
        with self.assertRaisesRegex(RuntimeError,'review required'):
            self.check()
        self.assertEqual(self.receipt()['status'],'REVIEW_REQUIRED')
        self.assertTrue(self.receipt()['findings'][-1]['blocking'])

    def test_invalid_missing_or_errored_audit_fails_closed(self):
        for output in (None,{}, {'findings':[{'unit':True,'blocking':False}], 'unresolved_units':[]},
                       RuntimeError('injected failure')):
            with self.subTest(output=output), patch('run.document_term_audit',return_value=output) as audit:
                if isinstance(output,Exception):
                    audit.side_effect=output
                with self.assertRaisesRegex(RuntimeError,'audit failed'):
                    self.check()
                self.assertEqual(self.receipt()['status'],'AUDIT_FAILED')
                failure=json.loads((self.folder/'error-summary.json').read_bytes())
                self.assertEqual(failure['quality_gate'],'final_document_terms')

    def test_incomplete_candidates_fail_before_audit(self):
        self.candidates.pop(self.sources[1])
        with patch('run.document_term_audit') as audit, self.assertRaisesRegex(RuntimeError,'audit failed'):
            self.check()
        audit.assert_not_called()
        self.assertEqual(self.receipt()['status'],'AUDIT_FAILED')

    def test_inconsistent_concept_translation_blocks_then_passes_when_unified(self):
        sources = [
            'We design a Visual Cortex Hue En- hancement Module (VCHM).',
            'It employs the Visual Cortex Hue-enhancement Module (VCHM).',
            'Visual Cortex Hue Enhancement Module. It refines hue features.',
            'Background targets have similar tones.',
        ]
        policy = translation_policy(build(sources, 'b' * 64, MARKERS.pattern), sources)
        inconsistent = {
            sources[0]: '我们设计视觉皮层色调增强模块（VCHM）。',
            sources[1]: '其采用视觉皮层色相增强模块（VCHM）。',
            sources[2]: '视觉皮层色相增强模块。其细化色相特征。',
            sources[3]: '背景目标具有相近色调。',
        }
        with self.assertRaisesRegex(RuntimeError, 'review required'):
            require_document_term_audit(self.folder, sources, inconsistent, policy, {})
        receipt = self.receipt()
        self.assertEqual(receipt['status'], 'REVIEW_REQUIRED')
        codes = {item['code'] for item in receipt['findings']}
        self.assertIn('inconsistent_concept_translation', codes)
        self.assertTrue(any(item['term'] == 'VCHM' and item['blocking'] for item in receipt['findings']))
        failure = json.loads((self.folder / 'error-summary.json').read_bytes())
        self.assertEqual(failure['quality_gate'], 'final_document_terms')

        # Unify VCHM while preserving unrelated contextual "tones" -> "色调".
        (self.folder / 'error-summary.json').unlink()
        unified = dict(inconsistent)
        unified[sources[0]] = '我们设计视觉皮层色相增强模块（VCHM）。'
        require_document_term_audit(self.folder, sources, unified, policy, {})
        clean_receipt = self.receipt()
        self.assertEqual(clean_receipt['status'], 'CHECKED')
        self.assertEqual(clean_receipt['findings'], [])
        self.assertFalse((self.folder / 'error-summary.json').exists())
