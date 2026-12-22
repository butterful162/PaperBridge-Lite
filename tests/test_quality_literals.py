"""Q1 and Q2 contracts across transport, persisted candidates and final audit."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from adapter import AdapterError
from candidate_layout import dimension_spans, wire_identifier_bindings
from document_terms import build
from run import require_document_term_audit, source_document_terms, translation_policy
from service import MARKERS, restore_candidate, validate


class QualityLiteralTests(unittest.TestCase):
    def test_size_representations(self):
        for expression in ("64 by 64","64 × 64","64×64","64 x 64","64 乘 64","64\t× 64"):
            for source,target in (("size 64 by 64",f"尺寸为 {expression}"),
                                  (f"size {expression}","尺寸为 64×64")):
                with self.subTest(source=source,target=target):
                    validate(source,target)
        validate("64 by 64","64 × 64")
        validate("A 3 by 5 kernel uses stride 1.","卷积核大小为3×5，步长为1。")
        validate("output remains 3 by 5 by 7 mm","输出尺寸仍为 3×5×7 毫米")
        validate("size 3 mm × 5 cm","尺寸 3 毫米×5 厘米")

    def test_dimension_negative_cases(self):
        for source,target in (
            ("size 64 by 64","尺寸 64×32"),
            ("A 3 by 5 kernel","卷积核大小为 5×3"),
            ("size 64 by 64","尺寸为 64"),
            ("Three samples with stride 1","3 个样品，步长为 1，尺寸为 2×2"),
            ("size 3 by 5 by 7","尺寸 3×5"),
            ("size 3 by 5 by 7","尺寸 3×7×5"),
            ("size 3 by 5 by 7","尺寸 3×5×7×9"),
            ("dimensions 3 by 5 mm","尺寸 3×5 厘米"),
            ("dimensions 3 mm × 5 cm","尺寸 3 厘米×5 毫米"),
            ("size 3 by 5 with stride 1","尺寸 3×5，步长为 3"),
            ("size 3 by 5; activation 0.150","尺寸 3×5，激活值 0.15"),
            ("size 3 by 5; offset -0.125","尺寸 3×5，偏移 0.125"),
            ("size 3 by 5; activation 1e-5","尺寸 3×5，激活值 1e5"),
        ):
            with self.subTest(source=source,target=target), self.assertRaises(AdapterError):
                validate(source,target)

    def test_formula_and_literal_carriers_are_not_dimensions(self):
        for source,target in (
            ("Compute 3 × 5.","计算 3 乘 5。"),
            ("size is $3 × 5$","尺寸为 $3 乘 5$"),
            ("shape is `3 × 5`","形状为 `3 乘 5`"),
            ("The kernel computes 3 × 5 = 15.","卷积核计算 3 乘 5 = 15。"),
            ("size is 3 × 5 + 1","尺寸为 3 乘 5 + 1"),
            ("size is 3.125 × 5","尺寸为 3.150 × 5"),
            ("size is 3 × 5.150","尺寸为 3 × 5.15"),
            ("size is -3 × 5","尺寸为 3 × 5"),
        ):
            with self.subTest(source=source,target=target):
                self.assertEqual(list(dimension_spans(source,MARKERS.pattern)),[])
                with self.assertRaises(AdapterError):
                    validate(source,target)
        validate("Compute 3 × 5.","计算 3 × 5。")
        validate("Arrived by 5; method x uses 2 steps.","5 时到达；方法 x 采用 2 步。")
        validate("The model size decreases by 0.11M.","模型规模减少 0.11M。")
        validate("More data are collected by oversampling images.","通过图像过采样收集更多数据。")

    def test_ascii_minus_is_an_operator_but_attached_compounds_are_not(self):
        for tail in (" - 1","−1"," − 1","-1"," - n","-n","-0.5"," - offset"):
            source = f"size is 3 × 5{tail}"
            self.assertEqual(list(dimension_spans(source,MARKERS.pattern)),[])
            with self.subTest(tail=tail),self.assertRaises(AdapterError):
                validate(source,f"尺寸为 3 乘 5{tail}")
            validate(source,f"尺寸为 3 × 5{tail}")
        for suffix in ("-pixel","-patch","-resolution"):
            source = f"size is 64×64{suffix}"
            with self.subTest(suffix=suffix):
                self.assertEqual(len(list(dimension_spans(source,MARKERS.pattern))),1)
                validate(source,f"尺寸为 64 乘 64{suffix}")
        validate("a 64×64-pixel input","64×64 像素的输入")
        validate("shape 1×3×640×640","形状 1x3x640x640")
        validate("size 3 mm × 5 cm","尺寸 3 毫米 × 5 厘米")

    def test_native_identifier_binding_and_wire_round_trip(self):
        source = "TEST{v1}ONLY: Convolution"
        terms = build([source],"a"*64,MARKERS.pattern)
        self.assertFalse(wire_identifier_bindings([source],["TEST ONLY: Convolution"]))
        self.assertFalse(wire_identifier_bindings([source],["TEST_ONLY: Different title"]))
        terms["wire_identifiers"] = wire_identifier_bindings([source],["TEST_ONLY: Convolution"])
        policy = translation_policy(terms,[source])
        correct = "TEST{v1}ONLY：卷积"
        self.assertTrue(policy.identifiers_match(source,correct))
        protection = policy.protect_candidate(source)
        self.assertEqual(list(protection.values.values()),["TEST{v1}ONLY"])
        self.assertEqual(restore_candidate(protection,next(iter(protection.values))+"：卷积"),correct)
        wrong = "测试{v1}专用：卷积"
        self.assertFalse(policy.identifiers_match(source,wrong))
        with self.assertRaises(AdapterError):
            restore_candidate(protection,wrong)
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            with self.assertRaisesRegex(RuntimeError,"Final terminology review required"):
                require_document_term_audit(folder,[source],{source:wrong},policy,{})
            audit = json.loads((folder/"document-term-audit.json").read_bytes())
            self.assertEqual([entry["code"] for entry in audit["findings"]],["code_identifier_changed"])

    def test_identifier_order_repetition_and_ordinary_prose(self):
        source = ("Use feature_map, state_dict, CUDA{v1}VISIBLE{v2}DEVICES "
                  "and TEST_ONLY; then read feature_map.")
        native = source.replace("{v1}","_").replace("{v2}","_")
        terms = build([source],"a"*64,MARKERS.pattern)
        terms["wire_identifiers"] = wire_identifier_bindings([source],[native])
        policy = translation_policy(terms,[source])
        correct = ("使用 feature_map、state_dict、CUDA{v1}VISIBLE{v2}DEVICES 和"
                   " TEST_ONLY，再读取 feature_map。")
        self.assertTrue(policy.identifiers_match(source,correct))
        for wrong in (correct.replace("state_dict","state_Dict"),correct.replace("TEST_ONLY",""),
                      correct.replace("state_dict","weights_dict"),correct+" feature_map",
                      correct.replace("feature_map、state_dict","state_dict、feature_map"),
                      correct.replace("CUDA{v1}VISIBLE{v2}DEVICES","CUDA{v2}VISIBLE{v1}DEVICES")):
            with self.subTest(wrong=wrong):
                self.assertFalse(policy.identifiers_match(source,wrong))
        self.assertTrue(policy.identifiers_match("normal_english","普通_英文"))
        self.assertTrue(policy.identifiers_match("The variable x_i indicates a component.","变量 x_i 表示分量。"))
        self.assertTrue(policy.identifiers_match("Read https://example.invalid/feature_map.",
                                                 "读取 https://example.invalid/feature_map。"))
        self.assertFalse(policy.identifiers_match("Set the variable batch_size.","设置变量 batch_length。"))

    def test_dimension_passes_between_draft_and_review_without_masking_formula(self):
        source = "A 3 by 5 kernel uses stride 1; see {v1}."
        draft = "卷积核大小为 3×5，步长 1，见 {v1}。"
        policy = translation_policy(build([source],"a"*64,MARKERS.pattern),[source])
        protection = policy.protect_candidate(source)
        self.assertEqual(list(protection.values.values()),["{v1}"])
        masked = policy.mask_draft(source,draft,protection)
        self.assertIn("3×5",masked)
        self.assertEqual(restore_candidate(protection,masked),draft)
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            with self.assertRaisesRegex(RuntimeError,"Final terminology review required"):
                require_document_term_audit(folder,[source],{source:draft.replace("3×5","5×3")},policy,{})
            audit = json.loads((folder/"document-term-audit.json").read_bytes())
            self.assertIn("dimension_changed",[entry["code"] for entry in audit["findings"]])

    def test_maximal_dimensions_and_exact_unsupported_shapes(self):
        for source,target,n in (
            ("A 3 by 5 by 7 by 9 tensor","形状为 3×5×7×9 的张量",4),
            ("shape 1×3×640×640","形状 1 x 3 x 640 x 640",4),
            ("size 1 by 2 by 3 by 4 by 5 by 6 mm","尺寸 1×2×3×4×5×6 毫米",6),
        ):
            with self.subTest(source=source):
                [(_,_,axes)] = dimension_spans(source,MARKERS.pattern)
                self.assertEqual(len(axes),n)
                validate(source,target)
        for source,target in (
            ("A 3 by 5 by 7 by 9 tensor","5×7×9 张量"),
            ("shape 1×3×640×640","形状 3×1×640×640"),
            ("A 1.5 by 3 by 5 kernel","卷积核大小为 1.5 by 3×5"),
            ("A 1.50 by 3 by 5 kernel","卷积核大小为 1.5 by 3 by 5"),
            ("shape -1 by 3 by 5","形状 1 by 3 by 5"),
            ("shape 1e-2 by 3 by 5","形状 1e2 by 3 by 5"),
            ("B×C×H×W","N×C×H×W"),
            ("shape N×C×H×W","形状 N×C×W×H"),
            ("shape 1 by B by 3 by 5","形状 1 by B by 3×5"),
            ("$N×C×H×W$","$B×C×H×W$"),
        ):
            with self.subTest(source=source),self.assertRaises(AdapterError):
                validate(source,target)
        for source,target in (
            ("A 1.5 by 3 by 5 kernel","卷积核大小为 1.5 by 3 by 5"),
            ("shape B×C×H×W","形状 B×C×H×W"),
            ("shape N×C×H×W","形状 N×C×H×W"),
        ):
            with self.subTest(source=source):
                self.assertEqual(list(dimension_spans(source,MARKERS.pattern)),[])
                validate(source,target)
        policy = translation_policy()
        self.assertIn("1.5 by 3 by 5",policy.protect_candidate("A 1.5 by 3 by 5 kernel").values.values())

    def test_native_pages_and_mixed_formula_identifier_slots(self):
        import pymupdf

        with TemporaryDirectory() as temp:
            file = Path(temp)/"source.pdf"
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((50,80),"AA + BB")
                page = pdf.new_page()
                page.insert_text((50,80),"AA_BB")
                page.insert_text((50,120),"TEST_ONLY uses x + y.")
                pdf.save(file)
            lone,mixed = "AA{v1}BB","TEST{v1}ONLY uses {v2}."
            terms = source_document_terms(file,"1,2",[lone,mixed],"d"*64)
            self.assertEqual(terms["wire_identifier_review"],[0])
            self.assertEqual(terms["wire_identifiers"],{mixed:["TEST{v1}ONLY"]})
            policy = translation_policy(terms,[lone,mixed])
            protection = policy.protect_candidate(mixed)
            self.assertEqual(list(protection.values.values()),["TEST{v1}ONLY","{v2}"])
            self.assertFalse(policy.identifiers_match(mixed,"Test{v1}only 使用 {v2}。"))
            self.assertFalse(policy.identifiers_match(mixed,"使用 {v2}。"))
            self.assertTrue(policy.identifiers_match(mixed,"TEST{v1}ONLY 使用 {v2}。"))
            self.assertNotIn("wire_identifiers",source_document_terms(file,"1",[lone],"d"*64))
            self.assertEqual(source_document_terms(file,"2",[lone],"d"*64)["wire_identifiers"],
                             {lone:[lone]})

    def test_native_competing_and_repeated_identifiers(self):
        source = "TEST{v1}ONLY calls TEST{v2}ONLY with {v3}."
        good = "TEST_ONLY calls TEST_ONLY with x + y."
        notes = []
        self.assertEqual(wire_identifier_bindings([source],{1:[good],2:["TEST + ONLY calls TEST_ONLY with x + y."]},
                                                  review=notes),{source:["TEST{v2}ONLY"]})
        self.assertEqual(notes,[0])
        self.assertEqual(wire_identifier_bindings([source],{1:[good]}),
                         {source:["TEST{v1}ONLY","TEST{v2}ONLY"]})
