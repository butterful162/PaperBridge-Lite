import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from document_terms import build
from run import translation_policy
from service import CodexCandidates, MARKERS, validate


def policy_for(source):
    return translation_policy(build([source],'a'*64,MARKERS.pattern),[source])


class CandidateLayoutTests(unittest.TestCase):
    def test_source_supported_historical_joins(self):
        for source, target, expected in (
            ('Compared withIoU, NWD is more robust.', '相比于withIoU而言，NWD 更稳健。', '相比于with IoU 而言，NWD 更稳健。'),
            ('The gt boxunderIoU is shown.', '此处给出boxunderIoU结果。', '此处给出box under IoU 结果。'),
            ('Evaluated onCOCO with the new model.', '该模型评估onCOCO。', '该模型评估on COCO。'),
        ):
            with self.subTest(source=source):
                policy = policy_for(source)
                revised, rules = policy.candidate_layout(source,target)
                self.assertEqual(revised,expected)
                self.assertIn('source_supported_english_boundary',rules)
                self.assertFalse(policy.identifier_differences(source,revised))
                self.assertEqual(policy.candidate_layout(source,revised),(revised,[]))

    def test_unproven_and_quoted_identifiers_are_unchanged(self):
        source = 'Define withIoU, onCOCO and RGB2COCO as separate operators. The IoU metric is useful.'
        target = '定义withIoU、onCOCO 与 RGB2COCO。使用“IoU阈值”和`IoU变量`。'
        self.assertEqual(policy_for(source).candidate_layout(source,target),(target,[]))

    def test_safe_local_punctuation_and_whitelisted_spacing(self):
        source = 'IoU improves the result [23, 44]. This is the final result.'
        target = '比较IoU阈值，,得到（ 结果 ）。.文献[23, 44],，给出结论。。'
        expected = '比较 IoU 阈值，得到（结果）。文献[23, 44]，给出结论。'
        policy = policy_for(source)
        self.assertEqual(policy.candidate_layout(source,target), (expected,[
            'cjk_identifier_spacing','cjk_parenthesis_space','duplicate_prose_comma',
            'duplicate_prose_period','literal_citation_comma']))
        validate(source,expected)
        self.assertEqual(translation_policy().candidate_layout(source,target),(target,[]))

    def test_formula_range_citation_slot_url_and_doi_are_unchanged(self):
        source = 'See $x=-1.25$, 2–4, {v3}, https://host.invalid/COCO and 10.1234/ab/c [3].'
        target = '见$x=-1.25$，范围2–4，{v3},，以及https://host.invalid/COCO 和 10.1234/ab/c [3]。'
        self.assertEqual(policy_for(source).candidate_layout(source,target),(target,[]))
        validate(source,target)

    def test_normalization_is_audited_before_isolated_cache_reuse(self):
        source = 'Compared with IoU, NWD is far more robust.'

        class Local:
            cache_identity = {'model':'fixture'}
            calls = 0

            def translate(self,prompt,count):
                self.calls += 1
                return ['相比IoU而言，,NWD 更稳健。'],{}

        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            local = Local()
            runner = CodexCandidates(local,policy_for(source),folder/'cache.sqlite3',folder/'events.jsonl')
            verified, errors = runner.translate([source],[])
            self.assertFalse(errors)
            self.assertEqual(verified[source],'相比 IoU 而言，,NWD 更稳健。')
            self.assertEqual(runner.translate([source],[])[0],verified)
            self.assertEqual(local.calls,2)
            events = [json.loads(line) for line in (folder/'candidate-layout-normalizations.jsonl').read_text().splitlines()]
            self.assertEqual([event['stage'] for event in events],['drafts','reviewed'])
            self.assertTrue(all(event['rules']==['cjk_identifier_spacing'] for event in events))

    def test_raw_literal_is_separate_from_prose_identity(self):
        source='The samples compared with IoU, using the exact parser literal 「withIoU」.'
        target='样品与 IoU 比较，并采用原样解析器字面值「withIoU」。'
        active=policy_for(source)
        self.assertEqual(active.candidate_layout(source,target),(target,[]))
        self.assertTrue(active.identifiers_match(source,target))
        for changed in (target.replace('「withIoU」','「with IoU」'),target.replace('「withIoU」','「withIOU」')):
            self.assertIn('source_literals',active.identifier_differences(source,changed))
        draft='样品与 IoU 比较，并保留原样值“withIoU”。'
        self.assertTrue(active.identifiers_match(source,draft))

    def test_quote_code_and_parameter_boundaries(self):
        source='Compared withIoU, use `withIoU` and --label="withIoU label" in the authors\' model.'
        for quoted in ('「用IoU比较，，结果」','『用IoU比较，，结果』',"'用IoU比较，，结果'",'“用IoU比较，，结果”',
                       '‘用IoU比较，，结果’','「外层『用IoU比较，，结果』内层」',r'"值\" 用IoU比较，，结果"'):
            sample=source.replace(' and --label',r', noting "value\" remains", and --label') if '\\' in quoted else source
            target=f'相比于withIoU而言，保留 {quoted} 与 `withIoU`、--label="withIoU label"。'
            active=policy_for(sample)
            revised,changes=active.candidate_layout(sample,target)
            self.assertEqual(revised,target.replace('相比于withIoU而言','相比于with IoU 而言'))
            self.assertTrue(active.identifiers_match(sample,revised.replace(quoted,'「内容」')))
            self.assertFalse(active.identifiers_match(sample,revised.replace('`withIoU`','`with IoU`')))
            self.assertFalse(active.identifiers_match(sample,revised.replace('--label="withIoU label"','--label="withIOU label"')))
            self.assertEqual(active.candidate_layout(sample,revised),(revised,[]))

    def test_unknown_and_ambiguous_joins_leave_evidence(self):
        for source,target,reason in (
            ('Compared with IoU, use the parser.','采用解析器参数withIoU。','unproved_english_boundary:withIoU'),
            ('Compared withIoU, use the parser.','采用「与withIoU比较，，结果。','uncertain_quote_boundary'),
            ('Compared withIoU and using withIoU as a method.','相比withIoU，结果较好。','unproved_english_boundary:withIoU'),
            ('Compared withIoU, use the parser.','相比withIoU，并保留withIoU。','unproved_english_boundary:withIoU'),
        ):
            with self.subTest(source=source,target=target):
                notes=set()
                self.assertEqual(policy_for(source).candidate_layout(source,target,notes),(target,[]))
                self.assertIn(reason,notes)

    def test_natural_quotes_are_translatable(self):
        source='He reports “The robust method is useful.”'
        target='他报告“这一稳健方法有效”。'
        self.assertTrue(policy_for(source).identifiers_match(source,target))

    def test_model_literal_error_takes_existing_bounded_repair(self):
        source='Use the exact parser literal 「withIoU」 in the calculation.'
        exact='计算中使用原样字面值「withIoU」。'

        class Local:
            cache_identity={'model':'fixture'}
            calls=[]

            def translate(self,prompt,count):
                body=json.loads(prompt)
                self.calls.append(body)
                return [exact if 'validation_feedback' in body or 'draft' not in body else exact.replace('withIoU','with IoU')],{}

        with TemporaryDirectory() as temp:
            root=Path(temp)
            local=Local()
            service=CodexCandidates(local,policy_for(source),root/'cache.sqlite3',root/'model-events.jsonl')
            self.assertEqual(service.translate([source],[]),({source:exact},{}))
            self.assertEqual(len(local.calls),3)
            self.assertEqual(local.calls[-1]['validation_feedback'][0]['reason'],'identifier_mismatch')
            logged=[json.loads(row) for row in (root/'model-events.jsonl').read_text(encoding='utf-8').splitlines()]
            rejected=[row for row in logged if row.get('validation_error')]
            self.assertEqual(rejected[0]['candidate_before_normalization'],exact.replace('withIoU','with IoU'))
            self.assertIn('source_literals',rejected[0]['identifier_differences'])
            service.translate([source],[])
            self.assertEqual(len(local.calls),3)

    def test_proven_parameter_punctuation_boundary(self):
        for source, target, wrong in (
            ('Set --lr=0.001, --epochs=100.', '设置 --lr=0.001、--epochs=100。', '设置 --lr=0.002、--epochs=100。'),
            ('Set --gain=-1.25e-4; --epochs=100.', '设置 --gain=-1.25e-4；--epochs=100。', '设置 --gain=-1.25e-3；--epochs=100。'),
            ('Set --mode=fast, then run.', '设置 --mode=fast，然后运行。', '设置 --mode=slow，然后运行。'),
            ('(--mode=fast)', '（--mode=fast）', '（--mode=slow）'),
            ('[--mode=fast]', '【--mode=fast】', '【--mode=slow】'),
            ('Use (--filter=(x,y)).', '使用（--filter=(x,y)）。', '使用（--filter=(x,z)）。'),
        ):
            with self.subTest(source=source):
                policy = policy_for(source)
                self.assertEqual(policy.candidate_layout(source,target),(target,[]))
                self.assertTrue(policy.identifiers_match(source,target))
                self.assertIn('source_literals',policy.identifier_differences(source,wrong))

    def test_parameter_value_punctuation_is_preserved_when_ambiguous_or_internal(self):
        for token, changed in (
            ('--ratio=100.', '--ratio=100'),
            ('--tags=a,b,c,', '--tags=a,b,c'),
            ('--label="v1.2, final."', '--label="v1.2, final"'),
            ("--label='fast,'", "--label='fast'"),
            ('--filter=(x,y)', '--filter=(x,y'),
            ('--path=relative/a.b.', '--path=relative/a.b'),
            ('--url=https://example.invalid/a.b?x=a,b', '--url=https://example.invalid/a.b?x=a,c'),
            ('--doi=10.1234/test.v2.', '--doi=10.1234/test.v2'),
        ):
            with self.subTest(token=token):
                policy = policy_for(token)
                self.assertTrue(policy.identifiers_match(token,token))
                self.assertIn('source_literals',policy.identifier_differences(token,changed))

    def test_quoted_possessives_do_not_hide_following_exact_literal(self):
        for quoted in ('"the authors\' model"','“the authors’ model”','「the authors\' model」',
                       '『the authors’ model』','"the model\'s output"',
                       '「the model’s output」','"the authors\' ‘reported model’"'):
            source = f'He cited {quoted} with exact literal 「withIoU」.'
            target = '他引用了“作者的模型”，并使用精确字面量「withIoU」。'
            with self.subTest(quoted=quoted):
                policy = policy_for(source)
                notes = set()
                self.assertEqual(policy.candidate_layout(source,target,notes),(target,[]))
                self.assertFalse(notes)
                self.assertTrue(policy.identifiers_match(source,target))
                for change in ('「with IoU」',''):
                    self.assertIn('source_literals',policy.identifier_differences(source,target.replace('「withIoU」',change)))

    def test_real_single_quotation_closes_after_s(self):
        for quoted in ("'James'",'‘James’','"He named \'James\'"',r'"values \" and the authors\' results"'):
            # Existing escape tokens remain subject to the numeric/marker gate.
            source = f'He cited {quoted} with exact literal 「withIoU」.'
            target = f'他引用 {quoted}，使用原样值「withIoU」。'
            with self.subTest(quoted=quoted):
                policy = policy_for(source)
                self.assertTrue(policy.identifiers_match(source,target))
                self.assertIn('source_literals',policy.identifier_differences(source,target.replace('withIoU','with IoU')))
        source = 'He cited "the authors\' model with exact literal 「withIoU」.'
        notes = set()
        self.assertEqual(policy_for(source).candidate_layout(source,'他引用了作者的模型。',notes),('他引用了作者的模型。',[]))
        self.assertIn('uncertain_quote_boundary',notes)
