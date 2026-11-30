"""Focused local checks. No CLI model process or network requests."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import unicodedata

from run import HERE, PROJECT, sha
from adapter import AdapterError
from live import bind_splits, paint_lines, prepare_lines, reduce_layout_units
from preserve import bibliography, delta, paint, pdf, safely_isolate
from pypdf import PdfReader
from service import CodexCandidates, LitePolicy, Service, validate


class StubCodex:
    config = SimpleNamespace(codex_model="stub", reasoning_effort="low")

    def __init__(self):
        self.calls = []

    def translate(self, prompt, count):
        data = json.loads(prompt)
        draft = "draft" in data
        repair = "validation_feedback" in data
        self.calls.append((draft, repair, count))
        targets = []
        for source in data["source_texts"]:
            if "Good" in source:
                targets.append("合格 3")
            elif "Recover" in source and (not draft or repair):
                targets.append("已修订 4")
            else:
                targets.append("缺失数值")
        return targets, {"input_tokens": 17, "output_tokens": count}


class LiveTests(unittest.TestCase):
    def test_literal_safety(self):
        for source, target in (
                ("0-padding", "0填充"), ("Difference -5.5", "差值−5.5"),
                ("5 - 10 days", "5至10天"), ("1,000 items", "1000项"),
                ("where {v1}is t", "其中{v1}为"),
                ("a 1-by-1 square", "1×1 的正方形"),
                ("a 1-by-1 square", "1 乘 1 的正方形"),
                ("a 7 × 3 window", "7-by-3 的窗口")):
            validate(source, target)
        for source, target in (
                ("0-padding", "零填充"), ("-5.5", "5.5"), ("9%", "9个百分点"),
                ("5 − 10", "5至10"), ("1e+5", "1+5"),
                ("See [3].", "见[4]。"), ("{v1}", "{v2}"),
                ("3-by-7", "7×3"), ("1-by-1", "1+1"),
                ("1÷1", "1×1"), ("$1-by-1$", "$1×1$")):
            with self.subTest(source=source), self.assertRaises(AdapterError):
                validate(source, target)

    def test_partial_persistence_and_one_repair(self):
        with TemporaryDirectory(dir=HERE/"work") as temp:
            path = Path(temp)
            stub = StubCodex()
            policy = LitePolicy(PROJECT/"translation-instructions.txt", PROJECT/"cv-glossary.json")
            database = path/"cache.sqlite3"
            runner = CodexCandidates(stub, policy, database, path/"usage.jsonl")
            units = ["Good 3", "Recover 4", "Bad 5"]
            context = [{"role": "user", "content": "fixture"}]
            ok, bad = runner.translate(units, context)
            self.assertEqual(ok, {"Good 3": "合格 3", "Recover 4": "已修订 4"})
            self.assertEqual(bad, {"Bad 5": "numbers_changed"})
            self.assertEqual(stub.calls, [(False, False, 3), (False, True, 1),
                                          (True, False, 2), (True, True, 1)])
            runner = CodexCandidates(stub, policy, database, path/"usage.jsonl")
            self.assertEqual(runner.translate(units, context), (ok, bad))
            self.assertEqual(len(stub.calls), 4)
            self.assertEqual(runner.counts["reviewed_hits"], 2)
            self.assertEqual(runner.counts["terminal_cache_hits"], 1)

    def test_model_spelling(self):
        policy = LitePolicy(PROJECT/"translation-instructions.txt", PROJECT/"cv-glossary.json")
        compare = policy.identifiers_match
        self.assertTrue(compare("ResNet-50andResNet-101", "ResNet-50 和 ResNet-101"))
        self.assertTrue(compare("ResNet- \n50", "ResNet-50"))
        self.assertTrue(compare("ResNet-50", "ResNet‑50"))
        self.assertTrue(compare("ResNet50 gains{v1}.8AP", "ResNet-50 提升{v1}.8 AP"))
        self.assertFalse(compare("ResNet50 gains{v1}.8AP", "ResNet-101 提升{v1}.8 AP"))
        for replacement in ("AR", "AP50", ""):
            self.assertFalse(compare("Gain: 1.8AP", f"提升 1.8 {replacement}"))
        self.assertFalse(compare("Model ResNet-50 at 101 FPS", "ResNet-101 的速度为 50 FPS"))
        self.assertFalse(compare("ResNet-101 and 152 units", "ResNet-152 及 101 个单位"))
        self.assertFalse(compare("XResNet-50", "ResNet-50"))
        self.assertFalse(compare("Drop in AP: 1.3 AP", "下降 1.3 AP"))
        self.assertFalse(compare("https://example.invalid/ResNet-50andResNet-101",
                                 "https://example.invalid/ResNet-50-and-ResNet-101"))

    def test_contact_only(self):
        addresses = "one@example.invalid, two+lab@example.invalid"
        prose = "Contact one@example.invalid to request a copy."
        url = "https://example.invalid/project"
        self.assertEqual(reduce_layout_units([addresses, prose, url, "FAQ"]), {addresses: addresses, url: url})
        validate(prose, "如需副本，请联系 one@example.invalid。")
        with self.assertRaises(AdapterError):
            validate(prose, "如需副本，请联系 two@example.invalid。")

    def test_crossing_drawing_is_not_an_isolated_region(self):
        with TemporaryDirectory(dir=HERE/"work") as temp:
            path = Path(temp)/"crossing.pdf"
            with pdf.open() as doc:
                page = doc.new_page()
                page.insert_text((60, 85), "kept text")
                page.draw_line((40, 100), (215, 100), width=2)
                doc.save(path)
            with pdf.open(path) as doc:
                keep = pdf.Rect(55, 70, 170, 110)
                carrier, cut, reason = safely_isolate(doc, doc[0], keep, [], PdfReader(path))
                self.assertIsNone(carrier)
                self.assertIsNone(cut)
                self.assertTrue(reason)

    def test_bibliography_state_keeps_continuation_and_stops_at_appendix(self):
        with pdf.open() as doc:
            page = doc.new_page()
            page.insert_text((45, 500), "This conclusion remains ordinary left-column prose.")
            page.insert_text((310, 470), "References", fontname="hebo")
            page.insert_text((310, 489), "[1] Doe and Roe. Proceedings of the Annual Meeting", fontsize=10)
            page.insert_text((310, 504), "on Artificial Intelligence and Machine Learning.", fontsize=10)
            page = doc.new_page()
            page.insert_text((45, 84), "Continuing publication details from the preceding column and page.")
            page.insert_text((45, 110), "[2] Roe. Proceedings of the Annual Meeting on Scientific Computing.")
            page = doc.new_page()
            page.insert_text((45, 80), "Appendix A", fontname="hebo")
            page.insert_text((45, 100), "Extra experimental evidence belongs to the translated part.")
            mixed, whole, appendix, uncertain = bibliography(doc)
            self.assertEqual(set(mixed), {1})
            self.assertGreater(mixed[1][0].x0, 300)
            self.assertEqual(whole, [2])
            self.assertEqual(appendix, [3])
            self.assertEqual(uncertain, [])

    def test_synthetic_covers(self):
        with TemporaryDirectory(dir=HERE/"work") as temp:
            root = Path(temp)
            for case, title, abstract, centered in (
                    ("single", ["Models for Image Understanding"], "Abstract.", True),
                    ("double", ["Efficient Transformer Models", "for Scientific Image Understanding"], "ABSTRACT", True),
                    ("fallback", ["A special cover template"], "Summary", False)):
                original, staged = (root/f"{case}{suffix}.pdf" for suffix in ("", "-prepared"))
                with pdf.open() as source:
                    page = source.new_page()
                    font = pdf.Font("hebo")
                    for i, line in enumerate(title):
                        x = (page.rect.width-font.text_length(line, fontsize=22))/2 if centered else 40
                        page.insert_text((x, 85+i*23),line,fontname="hebo",fontsize=22)
                    page.insert_text((220, 140),"A. Example, B. Example",fontsize=11)
                    page.insert_text((190, 155),"Institute foo | contact@example.invalid",fontsize=10)
                    page.insert_text((51, 195),abstract,fontsize=11)
                    page.insert_text((51, 210),"A short scientific summary.",fontsize=11)
                    source.save(original)
                plans, receipt = {}, {}
                replacements = prepare_lines(original, original, staged, plans, front_receipt=receipt)
                if case == "fallback":
                    self.assertEqual(receipt["mode"], "upstream_default")
                    self.assertTrue(receipt["requires_cover_review"])
                    self.assertEqual(replacements, [])
                    self.assertEqual(plans, {})
                    with pdf.open(original) as a, pdf.open(staged) as b:
                        self.assertEqual(delta(paint(a[0]), paint(b[0])), 0)
                    continue
                row, = replacements
                self.assertEqual(row.source, " ".join(title))
                self.assertEqual(receipt["title_rows"], len(title))
                self.assertEqual(receipt["mode"], "isolated_title_and_byline")
                _, box, payload = plans[1][0]
                with pdf.open(stream=payload, filetype="pdf") as author:
                    self.assertIn("contact@example.invalid", author[0].get_text(clip=box))
                with pdf.open(staged) as output:
                    translated = ("用于科学图像理解的高效视觉变换器模型与空间表征方法研究"
                                  if case == "double" else "图像理解模型")
                    paint_lines(output, replacements, {row.source: translated}, HERE/"home/.cache/babeldoc/fonts")
                    blocks = output[0].get_text(clip=row.box).splitlines()
                    self.assertEqual(unicodedata.normalize("NFKC", "".join(blocks)), translated)
                    if case=="double":
                        self.assertGreater(len(blocks), 1)

    def test_loopback_collection_and_reviewed_replay(self):
        payload = {"model": "paperbridge-lite", "messages": [{"role": "user", "content": "Figure 3"}]}
        with TemporaryDirectory(dir=HERE/"work") as temp:
            root = Path(temp)
            collect = Service(root/"collect.jsonl", "", collect=True)
            collect.complete(payload)
            self.assertEqual(list(collect.observed), ["Figure 3"])
            replay = Service(root/"replay.jsonl", "", supplied={"Figure 3": "图 3"})
            self.assertEqual(replay.complete(payload)["choices"][0]["message"]["content"], "图 3")
            with self.assertRaises(AdapterError):
                Service(root/"reject.jsonl", "", supplied={}).complete(payload)
