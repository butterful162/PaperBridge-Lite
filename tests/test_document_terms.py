from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from diagnostics import atomic_json
from document_terms import SCHEMA, build
from recovery import Chain, WireOrderError, cache_key, load_plan, make_plan, recovery_document_terms
from run import translation_policy
from service import CodexCandidates, MARKERS


DIGEST = 'a'*64
FIRST = 'The bronze sample remained stable in the dry chamber.'
SECOND = 'The bamboo sample remained stable in the dry chamber.'


def terms(*units):
    return build(list(units),DIGEST,MARKERS.pattern)


class MockCandidates:
    cache_identity = {'model':'fixture-model'}

    def __init__(self):
        self.calls = []

    def translate(self,prompt,count):
        body = json.loads(prompt)
        self.calls.append(body)
        output = ('该样品通过 QDK 在干燥室内保持稳定。' if 'validation_feedback' in body or 'draft' not in body
                  else '该样品在干燥舱内保持稳定。')
        return [output]*count,{}


class DocumentTermsTests(unittest.TestCase):
    def test_same_frozen_phrase_across_batches_and_limited_request_context(self):
        sources=[FIRST,SECOND,'SAR images contain speckle noise.','Suppress speckle noise for these SAR images.']
        policy = translation_policy(terms(*sources),sources)
        self.assertEqual([x['source'] for x in policy.document_terms.recommendations([FIRST])],['dry chamber'])
        variant,=policy.term_findings(SECOND,'竹材样品在干燥舱保持稳定。')
        self.assertEqual((variant['code'],variant['blocking']),('advisory_variant',False))
        self.assertFalse(policy.term_findings(FIRST,'青铜样品在干燥室保持稳定。'))
        self.assertEqual(policy.term_findings(sources[2],'雷达图像有斑点噪声。')[0]['term'],'speckle noise')
        self.assertEqual(policy.term_findings(sources[2],'雷达图像很嘈杂。')[0]['code'],'unverified_expression')

    def test_ambiguous_prose_overlap_and_forms(self):
        sources = ['channel attention mechanisms and feature maps','We pay attention to these results.',
                   'We map features to a positive number.','The positive samples are shown.',
                   'The specimens cooled in the dry chamber.','People call this a dry chamber in the game.']
        plan = terms(*sources)
        selected={x['source']:x for x in plan['entries']}
        self.assertIn('channel attention mechanism',selected)
        self.assertNotIn('attention mechanism',selected)
        self.assertEqual(selected['feature map']['units'],[0])
        self.assertEqual(selected['positive sample']['units'],[3])
        self.assertFalse(selected['dry chamber']['strict_units'])
        policy=translation_policy(plan,sources)
        self.assertFalse(policy.term_findings(sources[2],'我们将特征映射为正数。'))
        self.assertFalse(policy.term_findings(sources[5],'游戏中称其为干燥舱。')[0]['blocking'])
        self.assertEqual(plan,terms(*sources))

    def test_initialism_and_author_spelling_without_inventing_definitions(self):
        sources=['Normalized Wasserstein Distance (NWD) helps SFS-CNet.',
                 'NWD with SFS-CNet.','Visible Object Model (VOM) applies.',
                 'Visual Optics Module (VOM) uses a different definition.']
        policy=translation_policy(terms(*sources),sources)
        batch=policy.document_terms.recommendations([sources[1]])
        self.assertEqual({term['source'] for term in batch},{'NWD','SFS-CNet'})
        self.assertTrue(all(term['mode']=='preserve' for term in batch))
        self.assertEqual({item['code'] for item in policy.term_findings(sources[1],'尝试对另一模型进行检测。')},{'identifier_changed'})
        self.assertEqual(policy.term_findings(sources[2],'模型适用。')[0]['code'],'ambiguous_expansion')
        self.assertTrue(all(not item['blocking'] for item in policy.term_findings(sources[2],'模型适用。')))

    def test_versions_repeated_identifier_and_speckle_context(self):
        sources=['AI-TOD complements AI-TOD-v2.','AI-TOD has smaller objects.',
                 'A SAR image has speckle noise.','Remove speckle noise from SAR data.',
                 'Speckle noise is also observed in the microscope.',
                 'AI- TOD and NWD- RKA are compared to AI-TOD- v2.',
                 'NWD-RKA was evaluated on AI-TOD-v2.']
        policy=translation_policy(terms(*sources),sources)
        self.assertEqual(policy.term_findings(sources[0],'AI-TOD 与 AI-TOD-v2 互为补充。'),[])
        self.assertEqual(policy.term_findings(sources[0],'AI-TOD 新版和 AI-TOD 相互补充。')[0]['blocking'],False)
        self.assertEqual(policy.term_findings(sources[1],'AI-TOD-v2 中的目标更小。')[0]['blocking'],True)
        self.assertEqual(policy.term_findings(sources[3],'消除 SAR 数据中的散斑噪声。')[0]['blocking'],False)
        self.assertEqual(policy.term_findings(sources[4],'显微镜也观察到散斑噪声。')[0]['blocking'],False)
        self.assertEqual(policy.term_findings(sources[5],'将 AI-TOD 和 NWD-RKA 与 AI-TOD-v2 比较。'),[])
        self.assertEqual(policy.term_findings(sources[6],'在 AI-TOD-v2 上评估 NWD-RKA。'),[])

    def test_review_and_bounded_repair_use_same_plan_then_reuse(self):
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            inputs=['Quantum Drift Kernel (QDK) confirms this. '+FIRST,'Use QDK. '+SECOND]
            policy=translation_policy(terms(*inputs),inputs)
            backend=MockCandidates()
            runner=CodexCandidates(backend,policy,folder/'isolated.sqlite3',folder/'events.jsonl')
            for source in inputs:
                accepted,failed=runner.translate([source],[])
                self.assertFalse(failed)
                self.assertIn('干燥室',accepted[source])
            self.assertEqual(len(backend.calls),6)
            for call in backend.calls:
                active={item['source']:item for item in call['term_recommendations']}
                self.assertEqual(active['QDK']['constraint_units'],[0])
                self.assertEqual(active['dry chamber']['source_units'],[0])
                self.assertEqual(active['dry chamber']['constraint_units'],[])
            self.assertEqual(sum('validation_feedback' in call for call in backend.calls),2)
            runner.translate(inputs,[])
            self.assertEqual(len(backend.calls),6)

    def test_context_and_legitimate_synonyms_are_advisory(self):
        controls=['SAR images contain speckle noise.','Suppress speckle noise in SAR images.']
        samples=['The SAR benchmark defines targets. The optical microscope shows speckle noise.',
                 'The SAR source was used as a control; only the microscope shows speckle noise.',
                 'SAR does not exhibit speckle noise here; the assumed microscope does.',
                 'If the microscope were substituted for SAR, speckle noise could occur.',
                 'The author cites SAR as background and examines speckle noise in the microscope.']
        active=translation_policy(terms(*controls,*samples,FIRST),[*controls,*samples,FIRST])
        for sentence in samples:
            with self.subTest(sentence=sentence):
                notes=active.term_findings(sentence,'光学显微镜出现散斑噪声。')
                self.assertEqual([note['code'] for note in notes],['advisory_variant'])
                self.assertFalse(any(note['blocking'] for note in notes))
        variant,=active.term_findings(FIRST,'青铜样品在干燥试验箱内保持稳定。')
        self.assertEqual(variant['variants'],{'干燥试验箱':1})
        self.assertFalse(variant['blocking'])

    def test_mixed_variants_and_counts_remain_visible(self):
        source='The samples enter the dry chamber and later return to the dry chamber.'
        record=terms(source)
        active=translation_policy(record,[source])
        mixed,=active.term_findings(source,'样品先进入干燥室，然后返回干燥舱。')
        self.assertEqual((mixed['code'],mixed['variants'],mixed['blocking']),
                         ('possible_mixed_usage',{'干燥室':1,'干燥舱':1},False))
        count,=active.term_findings(source,'样品进入干燥室，然后返回该处。')
        self.assertEqual((count['code'],count['source_occurrences'],count['blocking']),('term_count_differs',2,False))

    def test_source_bound_split_is_reported_without_changing_a_slot(self):
        import pymupdf
        from live import bind_splits
        from service import validate
        with TemporaryDirectory() as tmp:
            source=Path(tmp)/'split.pdf'
            first,last='The samples entered the dry','chamber.'
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((40,100),first+' '+last)
                pdf.save(source)
            spec=[{'wire':[first,last],'normalized_slots':[first,last],'source_line':first+' '+last}]
            logical=bind_splits(source,spec,[first,last])[(first,last)]
            active=translation_policy(terms(logical,FIRST),[logical,FIRST])
            target='样品进入干燥 {paperbridge_join} 室。'
            validate(logical,target)
            note,=active.term_findings(logical,target)
            self.assertEqual((note['code'],note['blocking'],note['variants']),('cross_slot_term',False,{'干燥室':1}))

    def test_cache_key_and_sealed_root_paper_context(self):
        sources=[FIRST,SECOND]
        original=terms(*sources)
        policy=translation_policy(original,sources)
        identity={'source_sha256':DIGEST,'model':'fixture'}
        config={'cache_identity':identity,'source_path':'fixture.pdf','resource_mode':'default','repairs':[],
                'bound_regions':[],'document_term_schema':SCHEMA}
        alternate=deepcopy(original)
        alternate['entries'][0]['target']='干燥舱'
        self.assertNotEqual(cache_key(FIRST,[],policy,identity),cache_key(FIRST,[],translation_policy(alternate,sources),identity))
        self.assertNotEqual(cache_key(FIRST,[],policy,identity),cache_key(FIRST,[],translation_policy(),identity))
        plan=make_plan(sources,sources,[[FIRST],[SECOND]],[],{},identity,policy,identity)
        with TemporaryDirectory() as tmp:
            work=Path(tmp)
            root=work/'root'
            root.mkdir()
            chain=Chain(work,'root')
            with chain.locked(create=True):
                index=chain.begin(root,config)
                atomic_json(root/'approved-plan.json',plan)
                atomic_json(root/'document-terms.json',original)
                chain.finish(index,root)
            self.assertEqual(recovery_document_terms(chain,index,config),(original,sources))
            self.assertEqual(load_plan(root,translation_policy(*recovery_document_terms(chain,index,config)),identity),plan)
            self.assertEqual(recovery_document_terms(chain,index,{}),(None,None))
            with self.assertRaises(ValueError):
                load_plan(root,translation_policy(),identity)
            for payload in (None,b'{',json.dumps(alternate).encode()):
                path=root/'document-terms.json'
                if payload is None:
                    path.unlink()
                else:
                    path.write_bytes(payload)
                with self.assertRaisesRegex(WireOrderError,'missing, changed or unsupported'):
                    recovery_document_terms(chain,index,config)

    def test_dehyphenated_compound_and_subsequence_initialism_extraction(self):
        sources = [
            'We design a Visual Cortex Hue En- hancement Module (VCHM) to improve hue representation.',
            'It uses a Visual Cortex Hue Enhancement Module (VCHM) in V2.',
            'The path employs the Visual Cortex Hue-enhancement Module (VCHM).',
            'We evaluate VCHM on small targets and cite unrelated prose words (XYZ).',
        ]
        plan = terms(*sources)
        by_name = {entry['source']: entry for entry in plan['entries']}
        self.assertIn('VCHM', by_name)
        vchm = by_name['VCHM']
        self.assertEqual(vchm['origin'], 'explicit_initialism')
        self.assertFalse(vchm['ambiguous'])
        self.assertEqual(vchm['definitions'], ['visual cortex hue enhancement module'])
        self.assertEqual(vchm['units'], [0, 1, 2, 3])
        self.assertEqual(vchm['strict_units'], [0, 1, 2, 3])
        self.assertNotIn('XYZ', by_name)

    def test_cross_unit_concept_translation_conflict_caught_including_standalone(self):
        sources = [
            'We design a Visual Cortex Hue En- hancement Module (VCHM) for color cues.',
            'It employs the Visual Cortex Hue-enhancement Module (VCHM) in V2.',
            'Visual Cortex Hue Enhancement Module. After processing, hue improves.',
            'Finally, a Feature Fusion Module (FFM) merges features.',
            'The Feature Fusion Module (FFM) aligns dual streams.',
            'The Color Antagonism Module (CAM) boosts contrast.',
            'We apply a Color Antagonism Module (CAM) first.',
        ]
        plan = terms(*sources)
        policy = translation_policy(plan, sources)

        # 1. Competing interior translations (色调 vs 色相) across parenthetical + standalone units.
        mixed_vchm = {
            sources[0]: '我们设计视觉皮层色调增强模块（VCHM）以增强颜色线索。',
            sources[1]: '它采用视觉皮层色相增强模块（VCHM）。',
            sources[2]: '视觉皮层色相增强模块。处理后色相改善。',
            sources[3]: '最后，特征融合模块（FFM）融合特征。',
            sources[4]: '特征融合模块（FFM）对齐双通路。',
            sources[5]: '颜色拮抗模块（CAM）提升对比度。',
            sources[6]: '我们首先应用颜色拮抗模块（CAM）。',
        }
        findings = policy.document_terms.cross_unit_findings(sources, mixed_vchm)
        self.assertEqual({f['term'] for f in findings}, {'VCHM'})
        self.assertEqual({f['code'] for f in findings}, {'inconsistent_concept_translation'})
        self.assertTrue(all(f['blocking'] for f in findings))
        self.assertEqual(findings[0]['variants'], {'视觉皮层色相增强模块': [1, 2], '视觉皮层色调增强模块': [0]})

        # 2. Even when all (VCHM) units agree, a conflicting standalone full-name unit is still caught.
        only_standalone = dict(mixed_vchm)
        only_standalone[sources[1]] = '它采用视觉皮层色调增强模块（VCHM）。'
        standalone_findings = policy.document_terms.cross_unit_findings(sources, only_standalone)
        self.assertEqual({f['term'] for f in standalone_findings}, {'VCHM'})
        self.assertEqual(standalone_findings[0]['variants'], {'视觉皮层色相增强模块': [2], '视觉皮层色调增强模块': [0, 1]})

        # 3. Head-noun divergence (模块 vs 单元) and leading-word divergence (颜色 vs 色彩) are caught.
        head_and_lead = dict(mixed_vchm)
        head_and_lead[sources[0]] = '我们设计视觉皮层色相增强模块（VCHM）以增强颜色线索。'
        head_and_lead[sources[4]] = '特征融合单元（FFM）对齐双通路。'
        head_and_lead[sources[6]] = '我们首先应用色彩拮抗模块（CAM）。'
        hl_findings = policy.document_terms.cross_unit_findings(sources, head_and_lead)
        self.assertEqual({f['term'] for f in hl_findings}, {'FFM', 'CAM'})

        # 4. Unified translations pass cleanly with zero cross-unit findings.
        unified = dict(mixed_vchm)
        unified[sources[0]] = '我们设计视觉皮层色相增强模块（VCHM）以增强颜色线索。'
        self.assertEqual(policy.document_terms.cross_unit_findings(sources, unified), [])

    def test_cross_unit_valid_contextual_differences_not_flagged(self):
        sources = [
            'Finally, a Feature Fusion Module (FFM) merges cues.',
            'Figure 4. Design of the Color and Edge Feature Fusion Module (FFM).',
            'We design a Color Antagonism Module (CAM) to amplify contrast.',
            'It first employs the Color Antagonism Module (CAM).',
            'Visible Object Model (VOM) applies here.',
            'Visual Optics Module (VOM) uses a different design.',
            'We build a mobile screen surface dataset (MSSD) for testing.',
            'Quantitative comparison on MSSD shows steady gains.',
            'Targets have similar tones to the background.',
            'We test a Red Feature Fusion Module (RFFM) and Blue Feature Fusion Module (BFFM).',
        ]
        # Also test two occurrences of the same acronym preceded by different English modifiers.
        sources_mod = [
            'We use a Red Feature Fusion Module (FFM) here.',
            'We use a Blue Feature Fusion Module (FFM) there.',
        ]
        plan = terms(*sources)
        policy = translation_policy(plan, sources)
        translations = {
            sources[0]: '最后，特征融合模块（FFM）融合线索。',
            sources[1]: '图 4 颜色与边缘特征融合模块（FFM）的设计。',
            sources[2]: '我们设计颜色拮抗模块（CAM）以放大对比度。',
            sources[3]: '先采用颜色拮抗模块（CAM）。',
            sources[4]: '可见目标模型（VOM）适用于此。',
            sources[5]: '视觉光学模块（VOM）采用不同设计。',
            sources[6]: '我们构建了手机屏幕表面数据集（MSSD）用于测试。',
            sources[7]: '定量比较（MSSD）表明增益稳定。',
            sources[8]: '目标色调与背景相近。',
            sources[9]: '我们测试红色特征融合模块（RFFM）和蓝色特征融合模块（BFFM）。',
        }
        self.assertEqual(policy.document_terms.cross_unit_findings(sources, translations), [])

        mod_policy = translation_policy(terms(*sources_mod), sources_mod)
        mod_trans = {
            sources_mod[0]: '此处采用红色特征融合模块（FFM）。',
            sources_mod[1]: '彼处采用蓝色特征融合模块（FFM）。',
        }
        self.assertEqual(mod_policy.document_terms.cross_unit_findings(sources_mod, mod_trans), [])

    def test_p2_numeric_modifiers_2d_3d_preserved_and_same_definition_conflicts_caught(self):
        # 1. 2D vs 3D semantic modifiers before same definition must NOT be false-flagged.
        src_2d3d = [
            'We design a 2D Feature Fusion Module (FFM) for spatial cues.',
            'We design a 3D Feature Fusion Module (FFM) for volumetric cues.',
        ]
        pol_2d3d = translation_policy(terms(*src_2d3d), src_2d3d)
        self.assertEqual(
            pol_2d3d.document_terms.cross_unit_findings(src_2d3d, {
                src_2d3d[0]: '我们设计二维特征融合模块（FFM）以提取空间线索。',
                src_2d3d[1]: '我们设计三维特征融合模块（FFM）以提取体素线索。',
            }),
            [],
        )
        # 2D vs 3D with inconsistent head noun (模块 vs 单元) IS still caught!
        head_diff = pol_2d3d.document_terms.cross_unit_findings(src_2d3d, {
            src_2d3d[0]: '我们设计二维特征融合模块（FFM）以提取空间线索。',
            src_2d3d[1]: '我们设计三维特征融合单元（FFM）以提取体素线索。',
        })
        self.assertEqual({f['term'] for f in head_diff}, {'FFM'})

        # 2. Same modifier (both 2D) translated inconsistently IS caught!
        src_same2d = [
            'We design a 2D Feature Fusion Module (FFM) first.',
            'We reuse the 2D Feature Fusion Module (FFM) later.',
        ]
        pol_same2d = translation_policy(terms(*src_same2d), src_same2d)
        same2d_diff = pol_same2d.document_terms.cross_unit_findings(src_same2d, {
            src_same2d[0]: '我们首先设计二维特征融合模块（FFM）。',
            src_same2d[1]: '我们随后复用平面特征融合模块（FFM）。',
        })
        self.assertEqual({f['term'] for f in same2d_diff}, {'FFM'})

        # 3. Same-definition competing translations with pref==1 (色相 vs 色调) AND pref==0/suff==0
        # (颜色拮抗模块 vs 色彩对立单元) must BOTH be caught!
        src_miss = [
            'We design a Hue Enhancement Module (HEM) for color cues.',
            'The Hue Enhancement Module (HEM) refines features.',
            'We introduce a Color Antagonism Module (CAM) here.',
            'We apply a Color Antagonism Module (CAM) there.',
        ]
        pol_miss = translation_policy(terms(*src_miss), src_miss)
        miss_findings = pol_miss.document_terms.cross_unit_findings(src_miss, {
            src_miss[0]: '我们设计色相增强模块（HEM）以增强颜色线索。',
            src_miss[1]: '色调增强模块（HEM）用于细化特征。',
            src_miss[2]: '我们引入颜色拮抗模块（CAM）。',
            src_miss[3]: '我们应用色彩对立单元（CAM）。',
        })
        self.assertEqual({f['term'] for f in miss_findings}, {'HEM', 'CAM'})
        self.assertTrue(all(f['blocking'] for f in miss_findings))

    def test_legacy_v4_revision_replay_and_unknown_revision_rejected(self):
        sources = [
            'We design a Visual Cortex Hue En- hancement Module (VCHM) and a Feature Fusion Module (FFM).',
            'We evaluate VCHM and FFM.',
        ]
        v4 = build(sources, DIGEST, MARKERS.pattern, revision='document-terms-4')
        v5 = build(sources, DIGEST, MARKERS.pattern, revision='document-terms-5')
        self.assertEqual(v4['revision'], 'document-terms-4')
        self.assertEqual(v5['revision'], 'document-terms-5')
        self.assertNotIn('VCHM', {e['source'] for e in v4['entries']})
        self.assertIn('VCHM', {e['source'] for e in v5['entries']})
        self.assertIn('FFM', {e['source'] for e in v4['entries']})
        with self.assertRaisesRegex(ValueError, 'Unsupported document terminology revision'):
            build(sources, DIGEST, MARKERS.pattern, revision='document-terms-99')

    def test_p2_2_long_distinct_modifiers_allowed_and_ambiguous_modifiers_emit_review_note(self):
        from run import require_document_term_audit

        # 1. Codex P2-2 counterexample: cross-modal vs infrared-guided (prefix > 4 Chinese chars,
        #    no fixed character cap!) must NOT false-block or generate noise.
        src_cm = [
            'We design a cross-modal Feature Fusion Module (FFM) for RGB cues.',
            'We design an infrared-guided Feature Fusion Module (FFM) for thermal cues.',
        ]
        pol_cm = translation_policy(terms(*src_cm), src_cm)
        trans_cm = {
            src_cm[0]: '我们设计跨模态特征融合模块（FFM）用于可见光线索。',
            src_cm[1]: '我们设计红外图像引导特征融合模块（FFM）用于热红外线索。',
        }
        self.assertEqual(pol_cm.document_terms.cross_unit_findings(src_cm, trans_cm), [])
        # Even a longer legitimate Chinese modifier translation stays cleanly allowed.
        trans_cm_long = {
            src_cm[0]: '我们设计跨模态特征融合模块（FFM）用于可见光线索。',
            src_cm[1]: '我们设计多光谱红外图像引导特征融合模块（FFM）用于热红外线索。',
        }
        self.assertEqual(pol_cm.document_terms.cross_unit_findings(src_cm, trans_cm_long), [])

        # 2. Semantically ambiguous modifier overlap (shared leading char or shared interior CJK bigram):
        #    must emit explicit non-blocking human review note (CHECKED_WITH_NOTES), NOT silent drop & NOT hard block.
        src_amb = [
            'We design a cross-modal Feature Fusion Module (FFM) for RGB cues.',
            'We design a cross-scale Feature Fusion Module (FFM) for pyramid cues.',
        ]
        pol_amb = translation_policy(terms(*src_amb), src_amb)
        trans_amb = {
            src_amb[0]: '我们设计跨模态特征融合模块（FFM）用于可见光线索。',
            src_amb[1]: '我们设计跨尺度特征融合模块（FFM）用于金字塔线索。',
        }
        amb_findings = pol_amb.document_terms.cross_unit_findings(src_amb, trans_amb)
        self.assertEqual(len(amb_findings), 2)
        self.assertTrue(all(f['code'] == 'ambiguous_concept_modifier_variant' for f in amb_findings))
        self.assertTrue(all(f['blocking'] is False for f in amb_findings))
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            require_document_term_audit(folder, src_amb, trans_amb, pol_amb, {})
            audit = json.loads((folder / 'document-term-audit.json').read_text(encoding='utf-8'))
            self.assertEqual(audit['status'], 'CHECKED_WITH_NOTES')
            self.assertTrue(all(not item['blocking'] for item in audit['findings']))

        # 3. Distinct modifiers WITH shared core words + interior mismatch (2D 视觉皮层色调 vs 3D 视觉皮层色相)
        #    is surfaced as an explicit non-blocking review prompt rather than silently passing!
        src_2d3d_vchm = [
            'We design a 2D Visual Cortex Hue Enhancement Module (VCHM) for color cues.',
            'We design a 3D Visual Cortex Hue Enhancement Module (VCHM) for volumetric cues.',
        ]
        pol_2d3d_vchm = translation_policy(terms(*src_2d3d_vchm), src_2d3d_vchm)
        amb_vchm = pol_2d3d_vchm.document_terms.cross_unit_findings(src_2d3d_vchm, {
            src_2d3d_vchm[0]: '我们设计二维视觉皮层色调增强模块（VCHM）以增强颜色线索。',
            src_2d3d_vchm[1]: '我们设计三维视觉皮层色相增强模块（VCHM）以增强体素线索。',
        })
        self.assertEqual(len(amb_vchm), 2)
        self.assertEqual({f['code'] for f in amb_vchm}, {'ambiguous_concept_modifier_variant'})
        self.assertTrue(all(f['blocking'] is False for f in amb_vchm))

        # 4. Head-noun divergence under cross-modal vs infrared-guided IS STILL blocked!
        head_bad = pol_cm.document_terms.cross_unit_findings(src_cm, {
            src_cm[0]: '我们设计跨模态特征融合模块（FFM）用于可见光线索。',
            src_cm[1]: '我们设计红外图像引导特征融合单元（FFM）用于热红外线索。',
        })
        self.assertEqual(len(head_bad), 2)
        self.assertEqual({f['code'] for f in head_bad}, {'inconsistent_concept_translation'})
        self.assertTrue(all(f['blocking'] is True for f in head_bad))

    def test_p2_ambiguous_modifier_notes_flow_into_review_checks_and_review_targets(self):
        import importlib.util
        import io
        import sys
        from unittest.mock import patch
        import pymupdf as pdf
        import check as check_mod
        import delivery
        from run import require_document_term_audit

        src_amb = [
            'We design a cross-modal Feature Fusion Module (FFM) for RGB cues.',
            'We design a cross-scale Feature Fusion Module (FFM) for pyramid cues.',
        ]
        pol_amb = translation_policy(terms(*src_amb), src_amb)
        trans_amb = {
            src_amb[0]: '我们设计跨模态特征融合模块（FFM）用于可见光线索。',
            src_amb[1]: '我们设计跨尺度特征融合模块（FFM）用于金字塔线索。',
        }
        entry_path = Path(__file__).resolve().parents[1] / 'skills/paperbridge-lite/scripts/entry.py'
        spec = importlib.util.spec_from_file_location('term_handoff_entry', entry_path)
        entry_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry_mod)

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            task = root / 'protected' / 'term-handoff-task'
            audit_dir = task / 'skill-readback-aabbccddee'
            pdf_dir = task / 'pdf'
            audit_dir.mkdir(parents=True)
            pdf_dir.mkdir(parents=True)

            # Produce genuine document-term-audit.json containing ambiguous_concept_modifier_variant notes.
            require_document_term_audit(task, src_amb, trans_amb, pol_amb, {})
            audit_path = task / 'document-term-audit.json'
            expected_audit = json.loads(audit_path.read_text(encoding='utf-8'))
            self.assertEqual(expected_audit['status'], 'CHECKED_WITH_NOTES')
            self.assertEqual(len(expected_audit['findings']), 2)
            self.assertTrue(all(item['code'] == 'ambiguous_concept_modifier_variant' for item in expected_audit['findings']))

            # Build minimal valid PDFs and layout receipts bound to document-term-audit.json.
            src_pdf = root / 'paper.pdf'
            for p, txt in (
                (src_pdf, 'Original'),
                (pdf_dir / 'paper-zh.pdf', 'ZH'),
                (pdf_dir / 'paper-en-zh.pdf', 'DUAL'),
            ):
                with pdf.open() as d:
                    if p.name.endswith('en-zh.pdf'):
                        pg = d.new_page(width=200, height=100)
                        pg.insert_text((20, 40), 'Original')
                        pg.insert_text((120, 40), 'ZH')
                    else:
                        pg = d.new_page(width=100, height=100)
                        pg.insert_text((20, 40), txt)
                    d.save(p)
            files = {
                kind: {
                    'path': str(pdf_dir / f'paper-{kind}.pdf'),
                    'sha256': delivery.hash_file(pdf_dir / f'paper-{kind}.pdf'),
                    'bytes': (pdf_dir / f'paper-{kind}.pdf').stat().st_size,
                }
                for kind in ('zh', 'en-zh')
            }
            finishing_path = task / 'finishing.json'
            atomic_json(finishing_path, {'schema': 2, 'identifier_wrap_repairs': [], 'identifier_wrap_skipped': []})
            atomic_json(task / 'result.json', {
                'status': 'REAL_LAYOUT_PRODUCED',
                'source': str(src_pdf),
                'source_sha256': delivery.hash_file(src_pdf),
                'resource_mode': 'default',
                'bibliography_bypass': [],
                'files': files,
                'layout_receipt_schema': 2,
                'finishing_sha256': delivery.hash_file(finishing_path),
                'document_term_audit_sha256': delivery.hash_file(audit_path),
            })
            job = {'exit_code': 0, 'error': None, 'members_after_root_exit': [],
                   'remaining_at_job_close': [], 'resource_mode': 'default'}
            atomic_json(task / 'run-receipt.json', job)
            atomic_json(audit_dir / 'run-receipt.json', job)
            (task / 'endpoint.jsonl').write_text('', encoding='utf-8')
            atomic_json(task / 'scope.json', {'regions': {}, 'front_matter': None})
            atomic_json(task / 'translation-plan.json', {'local_lines': []})
            atomic_json(task / 'reviewed.json', trans_amb)

            # 1. check.py propagates bound document-term-audit.json & ambiguous_concept_modifier_variant into review-checks.json!
            review_checks_path = audit_dir / 'review-checks.json'
            with patch.object(check_mod, 'sheets'), patch.object(
                sys, 'argv', ['check.py', str(task), '--review-checks', str(review_checks_path)],
            ):
                check_mod.main()
            checks_data = json.loads(review_checks_path.read_text(encoding='utf-8'))
            self.assertIn('document_term_audit', checks_data)
            term_rec = checks_data['document_term_audit']
            self.assertEqual(term_rec['path'], str(audit_path))
            self.assertEqual(term_rec['sha256'], delivery.hash_file(audit_path))
            self.assertEqual(term_rec['status'], 'CHECKED_WITH_NOTES')
            self.assertEqual(term_rec['blocking_count'], 0)
            self.assertEqual(term_rec['note_count'], 2)
            self.assertEqual(term_rec['notes'], expected_audit['findings'])

            # 2. delivery binding + reviewed_layout + entry.announce_review surface full notes in REVIEW_TARGETS!
            inputs = delivery.check_digest(task)
            self.assertEqual(inputs['document-term-audit.json'], delivery.hash_file(audit_path))
            delivery.bind_readback(task, audit_dir, inputs)
            delivery.reviewed_layout(task, audit_dir.name)
            stdout = io.StringIO()
            with patch('sys.stdout', stdout):
                entry_mod.announce_review(task, audit_dir)
            target_lines = [ln for ln in stdout.getvalue().splitlines() if ln.startswith('REVIEW_TARGETS ')]
            self.assertEqual(len(target_lines), 1)
            targets = json.loads(target_lines[0].split('REVIEW_TARGETS ', 1)[1])
            self.assertEqual(targets['document_term_audit'], term_rec)
            self.assertEqual(
                {n['code'] for n in targets['document_term_audit']['notes']},
                {'ambiguous_concept_modifier_variant'},
            )
            self.assertEqual(
                targets['document_term_audit']['notes'][0]['modifiers'],
                {'跨尺度特征融合模块': ['cross-scale'], '跨模态特征融合模块': ['cross-modal']},
            )

            # 3. Negative: dropping notes inside review-checks.json must FAIL CLOSED in reviewed_layout!
            tampered_checks = dict(checks_data)
            tampered_checks['document_term_audit'] = {**term_rec, 'note_count': 0, 'notes': []}
            atomic_json(review_checks_path, tampered_checks)
            delivery.bind_readback(task, audit_dir, delivery.check_digest(task))
            with self.assertRaisesRegex(ValueError, 'disagrees with document-term-audit.json'):
                delivery.reviewed_layout(task, audit_dir.name)

            # 4. Negative: mutating document-term-audit.json after binding fails closed in announce_review & reviewed_layout!
            atomic_json(review_checks_path, checks_data)
            delivery.bind_readback(task, audit_dir, delivery.check_digest(task))
            atomic_json(audit_path, {**expected_audit, 'status': 'REVIEW_REQUIRED'})
            with self.assertRaisesRegex(ValueError, 'terminology audit'):
                entry_mod.announce_review(task, audit_dir)
            with self.assertRaisesRegex(ValueError, 'terminology audit'):
                delivery.reviewed_layout(task, audit_dir.name)

    def test_p2_term_audit_receipt_completeness_all_six_cases(self):
        """One-shot verification of all 6 terminology receipt completeness cases on normal REAL_LAYOUT_PRODUCED:
        1) missing file, 2) missing digest, 3) missing whole block, 4) missing field (vs empty list),
        5) tampered content, 6) valid explicit empty findings/notes list.
        """
        import importlib.util
        import io
        import sys
        from unittest.mock import patch
        import pymupdf as pdf
        import check as check_mod
        import delivery
        from run import require_document_term_audit

        entry_path = Path(__file__).resolve().parents[1] / 'skills/paperbridge-lite/scripts/entry.py'
        spec = importlib.util.spec_from_file_location('term_complete_entry', entry_path)
        entry_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry_mod)

        sources = [
            'We design a Feature Fusion Module (FFM) for RGB cues.',
            'The Feature Fusion Module (FFM) aligns dual streams.',
        ]
        pol = translation_policy(terms(*sources), sources)
        trans = {
            sources[0]: '我们设计特征融合模块（FFM）用于可见光线索。',
            sources[1]: '特征融合模块（FFM）对齐双通路。',
        }

        def build_normal_live_task(root: Path, name: str):
            task = root / 'protected' / name
            audit_dir = task / 'skill-readback-0123456789'
            pdf_dir = task / 'pdf'
            audit_dir.mkdir(parents=True)
            pdf_dir.mkdir(parents=True)
            src_pdf = root / f'{name}.pdf'
            for p, txt in (
                (src_pdf, 'Original'),
                (pdf_dir / f'{name}-zh.pdf', 'ZH'),
                (pdf_dir / f'{name}-en-zh.pdf', 'DUAL'),
            ):
                with pdf.open() as d:
                    if p.name.endswith('en-zh.pdf'):
                        pg = d.new_page(width=200, height=100)
                        pg.insert_text((20, 40), 'Original')
                        pg.insert_text((120, 40), 'ZH')
                    else:
                        pg = d.new_page(width=100, height=100)
                        pg.insert_text((20, 40), txt)
                    d.save(p)
            files = {
                kind: {
                    'path': str(pdf_dir / f'{name}-{kind}.pdf'),
                    'sha256': delivery.hash_file(pdf_dir / f'{name}-{kind}.pdf'),
                    'bytes': (pdf_dir / f'{name}-{kind}.pdf').stat().st_size,
                }
                for kind in ('zh', 'en-zh')
            }
            require_document_term_audit(task, sources, trans, pol, {})
            finishing_path = task / 'finishing.json'
            atomic_json(finishing_path, {'schema': 2, 'identifier_wrap_repairs': [], 'identifier_wrap_skipped': []})
            audit_path = task / 'document-term-audit.json'
            result_data = {
                'status': 'REAL_LAYOUT_PRODUCED',
                'source': str(src_pdf),
                'source_sha256': delivery.hash_file(src_pdf),
                'resource_mode': 'default',
                'bibliography_bypass': [],
                'files': files,
                'transform': 'Codex CLI translation and review',
                'layout_receipt_schema': 2,
                'finishing_sha256': delivery.hash_file(finishing_path),
                'document_term_audit_sha256': delivery.hash_file(audit_path),
            }
            atomic_json(task / 'result.json', result_data)
            job = {'exit_code': 0, 'error': None, 'members_after_root_exit': [],
                   'remaining_at_job_close': [], 'resource_mode': 'default'}
            atomic_json(task / 'run-receipt.json', job)
            atomic_json(audit_dir / 'run-receipt.json', job)
            (task / 'endpoint.jsonl').write_text('', encoding='utf-8')
            atomic_json(task / 'scope.json', {'regions': {}, 'front_matter': None})
            atomic_json(task / 'translation-plan.json', {'local_lines': []})
            atomic_json(task / 'reviewed.json', trans)
            return task, audit_dir, audit_path, result_data

        def run_check(task: Path, audit_dir: Path):
            review_path = audit_dir / 'review-checks.json'
            if review_path.exists():
                review_path.unlink()
            with patch.object(check_mod, 'sheets'), patch.object(
                sys, 'argv', ['check.py', str(task), '--review-checks', str(review_path)],
            ):
                check_mod.main()
            return json.loads(review_path.read_text(encoding='utf-8'))

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()

            # Case 6 (Positive): Legitimate explicit empty list (findings=[] / notes=[], status=CHECKED)
            # on normal REAL_LAYOUT_PRODUCED passes check, binding, reviewed_layout, and REVIEW_TARGETS!
            task, audit_dir, audit_path, base_result = build_normal_live_task(root, 'live-clean-empty')
            base_audit = json.loads(audit_path.read_text(encoding='utf-8'))
            self.assertEqual(base_audit['status'], 'CHECKED')
            self.assertEqual(base_audit['findings'], [])
            checks = run_check(task, audit_dir)
            self.assertEqual(checks['document_term_audit'], {
                'path': str(audit_path),
                'sha256': base_result['document_term_audit_sha256'],
                'status': 'CHECKED',
                'blocking_count': 0,
                'note_count': 0,
                'notes': [],
            })
            inputs = delivery.check_digest(task)
            self.assertEqual(inputs['document-term-audit.json'], base_result['document_term_audit_sha256'])
            delivery.bind_readback(task, audit_dir, inputs)
            delivery.reviewed_layout(task, audit_dir.name)
            stdout = io.StringIO()
            with patch('sys.stdout', stdout):
                entry_mod.announce_review(task, audit_dir)
            target_line = [ln for ln in stdout.getvalue().splitlines() if ln.startswith('REVIEW_TARGETS ')][0]
            targets = json.loads(target_line.split('REVIEW_TARGETS ', 1)[1])
            self.assertEqual(targets['document_term_audit'], checks['document_term_audit'])

            # Case 1: Missing document-term-audit.json file (digest still present) -> FAIL CLOSED!
            t1, a1, ap1, _ = build_normal_live_task(root, 'live-missing-file')
            ap1.unlink()
            with self.assertRaisesRegex(ValueError, r'document-term-audit\.json.*missing'):
                run_check(t1, a1)
            with self.assertRaisesRegex(ValueError, r'document-term-audit\.json.*missing'):
                delivery.check_digest(t1)

            # Case 2: Missing document_term_audit_sha256 in result.json (both with and without file on disk) -> FAIL CLOSED!
            for sub, remove_file in (('digest-only-missing', False), ('digest-and-file-missing', True)):
                with self.subTest(case=sub):
                    t2, a2, ap2, r2 = build_normal_live_task(root, sub)
                    del r2['document_term_audit_sha256']
                    atomic_json(t2 / 'result.json', r2)
                    if remove_file:
                        ap2.unlink()
                    with self.assertRaisesRegex(ValueError, 'document_term_audit_sha256'):
                        run_check(t2, a2)
                    with self.assertRaisesRegex(ValueError, 'document_term_audit_sha256'):
                        delivery.check_digest(t2)

            # Case 3: Entire document_term_audit block missing from review-checks.json -> FAIL CLOSED!
            t3, a3, _, _ = build_normal_live_task(root, 'live-missing-block')
            c3 = run_check(t3, a3)
            del c3['document_term_audit']
            atomic_json(a3 / 'review-checks.json', c3)
            delivery.bind_readback(t3, a3, delivery.check_digest(t3))
            with self.assertRaisesRegex(ValueError, 'missing the document_term_audit check'):
                delivery.reviewed_layout(t3, a3.name)
            with self.assertRaisesRegex(ValueError, 'missing the document_term_audit check'):
                entry_mod.announce_review(t3, a3)

            # Case 4A: Missing required field inside document-term-audit.json (must NOT default to []) -> FAIL CLOSED!
            for missing_field in ('findings', 'unresolved_units', 'status', 'candidate_sha256'):
                with self.subTest(source_missing_field=missing_field):
                    t4, a4, ap4, r4 = build_normal_live_task(root, f'src-missing-{missing_field}')
                    bad_audit = json.loads(ap4.read_text(encoding='utf-8'))
                    del bad_audit[missing_field]
                    atomic_json(ap4, bad_audit)
                    r4['document_term_audit_sha256'] = delivery.hash_file(ap4)
                    atomic_json(t4 / 'result.json', r4)
                    with self.assertRaisesRegex(ValueError, f'missing required field: {missing_field}'):
                        run_check(t4, a4)
                    with self.assertRaisesRegex(ValueError, f'missing required field: {missing_field}'):
                        delivery.check_digest(t4)

            # Case 4B: Missing required field inside review-checks.json["document_term_audit"] -> FAIL CLOSED!
            for missing_key in ('notes', 'note_count', 'blocking_count', 'status', 'sha256', 'path'):
                with self.subTest(checks_missing_field=missing_key):
                    t4b, a4b, _, _ = build_normal_live_task(root, f'chk-missing-{missing_key}')
                    c4b = run_check(t4b, a4b)
                    del c4b['document_term_audit'][missing_key]
                    atomic_json(a4b / 'review-checks.json', c4b)
                    delivery.bind_readback(t4b, a4b, delivery.check_digest(t4b))
                    with self.assertRaisesRegex(ValueError, 'missing required fields'):
                        delivery.reviewed_layout(t4b, a4b.name)
                    with self.assertRaisesRegex(ValueError, 'missing required fields'):
                        entry_mod.announce_review(t4b, a4b)

            # Case 5: Tampered content (status/findings mismatch, blocking finding, or tampered review-checks fields) -> FAIL CLOSED!
            for label, mutator, err_pat in (
                ('status-empty-mismatch', lambda d: {**d, 'status': 'CHECKED_WITH_NOTES'}, 'disagrees with findings'),
                ('blocking-finding', lambda d: {**d, 'status': 'CHECKED_WITH_NOTES', 'findings': [
                    {'unit': 0, 'term': 'FFM', 'code': 'inconsistent_concept_translation', 'blocking': True},
                ]}, 'blocking or malformed'),
                ('unresolved-nonempty', lambda d: {**d, 'unresolved_units': [0]}, 'invalid or blocked'),
            ):
                with self.subTest(tamper=label):
                    t5, a5, ap5, r5 = build_normal_live_task(root, f'tamper-{label}')
                    mut = mutator(json.loads(ap5.read_text(encoding='utf-8')))
                    atomic_json(ap5, mut)
                    r5['document_term_audit_sha256'] = delivery.hash_file(ap5)
                    atomic_json(t5 / 'result.json', r5)
                    with self.assertRaisesRegex(ValueError, err_pat):
                        run_check(t5, a5)
                    with self.assertRaisesRegex(ValueError, err_pat):
                        delivery.check_digest(t5)

            # Tampering note_count or blocking_count inside review-checks.json also fails closed.
            t5b, a5b, _, _ = build_normal_live_task(root, 'tamper-review-checks-count')
            c5b = run_check(t5b, a5b)
            c5b['document_term_audit']['blocking_count'] = False
            atomic_json(a5b / 'review-checks.json', c5b)
            delivery.bind_readback(t5b, a5b, delivery.check_digest(t5b))
            with self.assertRaisesRegex(ValueError, 'disagrees with document-term-audit.json'):
                delivery.reviewed_layout(t5b, a5b.name)
            with self.assertRaisesRegex(ValueError, 'disagrees with document-term-audit.json'):
                entry_mod.announce_review(t5b, a5b)

            # Case 7 (Codex combined bypass counterexample):
            # Simultaneously downgrade status -> TEST_ONLY_LAYOUT_PRODUCED, transform -> deterministic CJK substitution,
            # real_model_calls -> 0, delete document-term-audit.json, strip document_term_audit_sha256,
            # and omit document_term_audit from review-checks.json -> MUST FAIL CLOSED everywhere!
            t7, a7, ap7, r7 = build_normal_live_task(root, 'codex-combined-downgrade-bypass')
            c7 = run_check(t7, a7)
            ap7.unlink()
            r7['status'] = 'TEST_ONLY_LAYOUT_PRODUCED'
            r7['transform'] = 'deterministic CJK substitution'
            r7['real_model_calls'] = 0
            del r7['document_term_audit_sha256']
            atomic_json(t7 / 'result.json', r7)
            del c7['document_term_audit']
            atomic_json(a7 / 'review-checks.json', c7)
            atomic_json(a7 / 'readback-binding.json', {
                'schema': 2, 'run_id': t7.name,
                'inputs': {
                    'result.json': delivery.hash_file(t7 / 'result.json'),
                    'endpoint.jsonl': delivery.hash_file(t7 / 'endpoint.jsonl'),
                    'run-receipt.json': delivery.hash_file(t7 / 'run-receipt.json'),
                    'finishing.json': r7['finishing_sha256'],
                },
                'checks_sha256': delivery.hash_file(a7 / 'review-checks.json'),
                'job_sha256': delivery.hash_file(a7 / 'run-receipt.json'),
            })
            with self.assertRaisesRegex(ValueError, 'document_term_audit_sha256'):
                run_check(t7, a7)
            with self.assertRaisesRegex(ValueError, 'document_term_audit_sha256'):
                delivery.check_digest(t7)
            with self.assertRaisesRegex(ValueError, 'document_term_audit_sha256'):
                delivery.reviewed_layout(t7, a7.name)
            with self.assertRaisesRegex(ValueError, 'document_term_audit_sha256'):
                delivery.export_reviewed(t7, a7.name, root / 'out-bypass', [root / 'protected'])
            with self.assertRaisesRegex(ValueError, 'document_term_audit_sha256'):
                entry_mod.announce_review(t7, a7)

            # Case 8 (Simultaneous multi-field deletion / tampering):
            # 8A: Delete findings + unresolved_units + candidate_sha256 simultaneously in document-term-audit.json.
            t8a, a8a, ap8a, r8a = build_normal_live_task(root, 'multi-delete-source-fields')
            atomic_json(ap8a, {'status': 'CHECKED'})
            r8a['document_term_audit_sha256'] = delivery.hash_file(ap8a)
            atomic_json(t8a / 'result.json', r8a)
            with self.assertRaisesRegex(ValueError, 'missing required field'):
                run_check(t8a, a8a)
            with self.assertRaisesRegex(ValueError, 'missing required field'):
                delivery.check_digest(t8a)

            # 8B: Simultaneously strip notes + note_count + blocking_count in review-checks.json["document_term_audit"].
            t8b, a8b, _, _ = build_normal_live_task(root, 'multi-delete-checks-fields')
            c8b = run_check(t8b, a8b)
            for k in ('notes', 'note_count', 'blocking_count'):
                del c8b['document_term_audit'][k]
            atomic_json(a8b / 'review-checks.json', c8b)
            delivery.bind_readback(t8b, a8b, delivery.check_digest(t8b))
            with self.assertRaisesRegex(ValueError, 'missing required fields'):
                delivery.reviewed_layout(t8b, a8b.name)
            with self.assertRaisesRegex(ValueError, 'missing required fields'):
                entry_mod.announce_review(t8b, a8b)

            # 8C: Simultaneously flip status -> TEST_ONLY_LAYOUT_PRODUCED and tamper review-checks status/notes.
            t8c, a8c, ap8c, r8c = build_normal_live_task(root, 'downgrade-plus-tamper-checks')
            r8c['status'] = 'TEST_ONLY_LAYOUT_PRODUCED'
            atomic_json(t8c / 'result.json', r8c)
            c8c = run_check(t8c, a8c)
            c8c['document_term_audit']['status'] = 'CHECKED_WITH_NOTES'
            c8c['document_term_audit']['note_count'] = 1
            atomic_json(a8c / 'review-checks.json', c8c)
            delivery.bind_readback(t8c, a8c, delivery.check_digest(t8c))
            with self.assertRaisesRegex(ValueError, 'disagrees with document-term-audit.json'):
                delivery.reviewed_layout(t8c, a8c.name)
            with self.assertRaisesRegex(ValueError, 'disagrees with document-term-audit.json'):
                entry_mod.announce_review(t8c, a8c)
