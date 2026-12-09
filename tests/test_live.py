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
from fixture_assets import assets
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
        with TemporaryDirectory() as temp:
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
        with TemporaryDirectory() as temp:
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

    def test_bibliography_ignores_table_references_header_and_finds_author_year(self):
        with pdf.open() as doc:
            # Page 1: full-width ruled table with a 'References' column header + two-column prose.
            p1 = doc.new_page(width=612, height=792)
            p1.draw_line((68, 54), (544, 54))
            p1.insert_text((99, 68), "Method", fontsize=10)
            p1.insert_text((178, 68), "References", fontsize=10)
            p1.insert_text((271, 68), "ResNet-50", fontsize=10)
            p1.insert_text((390, 68), "AP", fontsize=10)
            p1.draw_line((68, 76), (544, 76))
            p1.insert_text((99, 92), "Faster-RCNN", fontsize=10)
            p1.insert_text((178, 92), "(Ren et al. 2017)", fontsize=10)
            p1.insert_text((271, 92), "21.4", fontsize=10)
            p1.insert_text((390, 92), "40.7", fontsize=10)
            p1.insert_text((99, 108), "ClusDet", fontsize=10)
            p1.insert_text((178, 108), "(Yang et al. 2019)", fontsize=10)
            p1.insert_text((271, 108), "26.7", fontsize=10)
            p1.insert_text((390, 108), "50.6", fontsize=10)
            p1.draw_line((68, 118), (544, 118))
            p1.insert_text((54, 240), "Left column body prose discussing experimental results on drone datasets.", fontsize=10)
            p1.insert_text((320, 240), "Right column body prose comparing efficiency against baseline detectors.", fontsize=10)
            # Page 2: two-column Author-Year References section.
            p2 = doc.new_page(width=612, height=792)
            p2.insert_text((145, 65), "References", fontname="hebo", fontsize=12)
            p2.insert_text((54, 86), "Cai, Z.; and Vasconcelos, N. 2018. Cascade R-CNN: Delving into", fontsize=9)
            p2.insert_text((54, 100), "High Quality Object Detection. In CVPR.", fontsize=9)
            p2.insert_text((320, 65), "Du, D.; Qi, Y.; Yu, H.; and Tian, Q. 2018. The Unmanned Aerial", fontsize=9)
            p2.insert_text((320, 79), "Vehicle Benchmark: Object Detection and Tracking. In ECCV.", fontsize=9)

            mixed, whole, appendix, uncertain = bibliography(doc)
            self.assertEqual(uncertain, [])
            self.assertEqual(appendix, [])
            self.assertEqual(whole, [])
            self.assertEqual(set(mixed), {2})
            self.assertEqual(len(mixed[2]), 2)

    def test_bibliography_ignores_borderless_and_two_column_ruled_table_cells(self):
        with pdf.open() as doc:
            # Page 1: single-column page with a borderless tabular header containing 'References'.
            p1 = doc.new_page(width=612, height=792)
            p1.insert_text((54, 90), "This single-column paragraph spans across the full page width to establish layout.", fontsize=10)
            p1.insert_text((70, 140), "Model", fontsize=10)
            p1.insert_text((185, 140), "References", fontsize=10)
            p1.insert_text((360, 140), "Score", fontsize=10)
            p1.insert_text((70, 158), "Baseline", fontsize=10)
            p1.insert_text((185, 158), "Doe 2020", fontsize=10)
            p1.insert_text((360, 158), "41.2", fontsize=10)
            # Page 2: two-column page with a full-width 2-column ruled table ('References' left, 'Notes' right).
            p2 = doc.new_page(width=612, height=792)
            p2.draw_line((60, 60), (550, 60))
            p2.insert_text((80, 74), "References", fontsize=10)
            p2.insert_text((340, 74), "Notes", fontsize=10)
            p2.draw_line((60, 82), (550, 82))
            p2.insert_text((80, 98), "Smith 2021", fontsize=10)
            p2.insert_text((340, 98), "Single stage", fontsize=10)
            p2.insert_text((80, 114), "Jones 2022", fontsize=10)
            p2.insert_text((340, 114), "Two stage", fontsize=10)
            p2.draw_line((60, 124), (550, 124))
            p2.insert_text((54, 240), "Left column body text continuing the discussion of model design.", fontsize=10)
            p2.insert_text((320, 240), "Right column body text summarizing ablation observations clearly.", fontsize=10)
            # Page 3: mixed prose + numbered References; Page 4: full bibliography continuation.
            p3 = doc.new_page(width=612, height=792)
            p3.insert_text((54, 120), "6. Conclusion", fontname="hebo", fontsize=11)
            p3.insert_text((54, 140), "Our framework improves small object accuracy across aerial benchmarks.", fontsize=10)
            p3.insert_text((54, 210), "References", fontname="hebo", fontsize=12)
            p3.insert_text((54, 232), "[1] Alice Doe. Visual Recognition in Aerial Imagery. CVPR, 2022.", fontsize=10)
            p4 = doc.new_page(width=612, height=792)
            p4.insert_text((54, 90), "[2] Bob Roe. Compact Feature Pyramids for Detection. ICCV, 2023.", fontsize=10)

            mixed, whole, appendix, uncertain = bibliography(doc)
            self.assertEqual(uncertain, [])
            self.assertEqual(appendix, [])
            self.assertEqual(set(mixed), {3})
            self.assertEqual(whole, [4])

    def test_bibliography_mixed_page_with_table_header_and_real_section(self):
        with pdf.open() as doc:
            p1 = doc.new_page(width=612, height=792)
            p1.draw_line((60, 56), (550, 56))
            p1.insert_text((80, 70), "Method", fontsize=10)
            p1.insert_text((170, 70), "References", fontsize=10)
            p1.insert_text((340, 70), "mAP", fontsize=10)
            p1.draw_line((60, 78), (550, 78))
            p1.insert_text((80, 94), "Ours", fontsize=10)
            p1.insert_text((170, 94), "Proposed", fontsize=10)
            p1.insert_text((340, 94), "50.5", fontsize=10)
            p1.draw_line((60, 104), (550, 104))
            p1.insert_text((54, 240), "Left column conclusion text explaining all experimental findings in full.", fontsize=10)
            p1.insert_text((320, 240), "Right column acknowledgment text thanking sponsors and reviewers warmly.", fontsize=10)
            p1.insert_text((320, 460), "References", fontname="hebo", fontsize=12)
            p1.insert_text((320, 480), "[1] A. Author. Detection Benchmarks for Small Objects. ECCV, 2022.", fontsize=10)
            p1.insert_text((320, 496), "[2] B. Writer. Efficient Packing in Aerial Vision. AAAI, 2023.", fontsize=10)

            mixed, whole, appendix, uncertain = bibliography(doc)
            self.assertEqual(uncertain, [])
            self.assertEqual(whole, [])
            self.assertEqual(set(mixed), {1})
            self.assertEqual(len(mixed[1]), 1)
            self.assertGreater(mixed[1][0].x0, 300)
            self.assertGreater(mixed[1][0].y0, 400)

    def test_bibliography_accepts_nonbold_uppercase_and_between_two_tables(self):
        with pdf.open() as doc:
            p1 = doc.new_page(width=612, height=792)
            # Top full-width table.
            p1.draw_line((60, 55), (550, 55))
            p1.insert_text((80, 68), "Model", fontsize=9)
            p1.insert_text((340, 68), "AP50", fontsize=9)
            p1.draw_line((60, 74), (550, 74))
            p1.insert_text((80, 90), "Net-A", fontsize=9)
            p1.insert_text((340, 90), "62.1", fontsize=9)
            p1.draw_line((60, 100), (550, 100))
            # Genuine non-bold uppercase IEEE-style heading below Table 1, with right-column citations on same y.
            p1.insert_text((130, 150), "REFERENCES", fontsize=10)
            p1.insert_text((54, 170), "[1] C. Lin. Small Target Feature Enhancement in Remote Sensing.", fontsize=9)
            p1.insert_text((320, 150), "[2] D. Huang. Foreground Packing for Aerial Object Detection.", fontsize=9)
            p1.insert_text((320, 170), "[3] E. Chen. Proxy Learning for Fine-Grained Visual Recognition.", fontsize=9)
            # Second full-width table below references.
            p1.draw_line((60, 290), (550, 290))
            p1.insert_text((80, 304), "Ablation", fontsize=9)
            p1.insert_text((340, 304), "FPS", fontsize=9)
            p1.draw_line((60, 312), (550, 312))
            p1.insert_text((80, 328), "Full", fontsize=9)
            p1.insert_text((340, 328), "48.0", fontsize=9)
            p1.draw_line((60, 338), (550, 338))

            mixed, whole, appendix, uncertain = bibliography(doc)
            self.assertEqual(uncertain, [])
            self.assertEqual(set(mixed), {1})

    def test_bibliography_ambiguous_candidate_blocks_safely_without_skipping_later_section(self):
        with pdf.open() as doc:
            # Page 1: standalone bold 'References' heading with prose and a later bold section, NO citation entries.
            p1 = doc.new_page(width=612, height=792)
            p1.insert_text((54, 100), "References", fontname="hebo", fontsize=12)
            p1.insert_text((54, 122), "This unusual note mentions related resources without structured entries.", fontsize=10)
            p1.insert_text((54, 160), "5. Experimental Setup", fontname="hebo", fontsize=12)
            p1.insert_text((54, 182), "All detectors are trained on two aerial imagery datasets.", fontsize=10)
            # Page 2: genuine numbered References section must NOT be skipped.
            p2 = doc.new_page(width=612, height=792)
            p2.insert_text((54, 90), "References", fontname="hebo", fontsize=12)
            p2.insert_text((54, 112), "[1] Alice Doe. Drone Vision Detection Survey. TPAMI, 2022.", fontsize=10)
            p2.insert_text((54, 130), "[2] Bob Roe. Multi-Scale Mosaic Packing. CVPR, 2023.", fontsize=10)

            mixed, whole, appendix, uncertain = bibliography(doc)
            self.assertEqual(uncertain, [1])
            self.assertEqual(appendix, [])
            self.assertEqual(set(mixed), {2})

    def test_bibliography_ambiguous_only_and_unnumbered_continuation_stay_blocked(self):
        # Case A: standalone ambiguous heading with no entries anywhere still fail-closes.
        with pdf.open() as doc:
            p1 = doc.new_page(width=612, height=792)
            p1.insert_text((54, 100), "References", fontname="hebo", fontsize=12)
            p1.insert_text((54, 122), "Unparsed unnumbered reference notes lacking year or numbering.", fontsize=10)
            mixed, whole, appendix, uncertain = bibliography(doc)
            self.assertEqual(mixed, {})
            self.assertEqual(whole, [])
            self.assertEqual(uncertain, [1])

        # Case B: confirmed bibliography followed by an unnumbered continuation page with no entry anchor.
        with pdf.open() as doc:
            p1 = doc.new_page(width=612, height=792)
            p1.insert_text((54, 100), "References", fontname="hebo", fontsize=12)
            p1.insert_text((54, 122), "[1] Alice Doe. Object Detection on Drone Imagery. AAAI, 2022.", fontsize=10)
            p2 = doc.new_page(width=612, height=792)
            p2.insert_text((54, 90), "trailing venue details without any new numbered or author-year anchor.", fontsize=10)
            mixed, whole, appendix, uncertain = bibliography(doc)
            self.assertEqual(set(mixed), {1})
            self.assertEqual(whole, [])
            self.assertEqual(uncertain, [2])

    def test_synthetic_covers(self):
        with TemporaryDirectory() as temp:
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
                    paint_lines(output, replacements, {row.source: translated}, assets()/"fonts")
                    blocks = output[0].get_text(clip=row.box).splitlines()
                    self.assertEqual(unicodedata.normalize("NFKC", "".join(blocks)), translated)
                    if case=="double":
                        self.assertGreater(len(blocks), 1)

    def test_loopback_collection_and_reviewed_replay(self):
        payload = {"model": "paperbridge-lite", "messages": [{"role": "user", "content": "Figure 3"}]}
        with TemporaryDirectory() as temp:
            root = Path(temp)
            collect = Service(root/"collect.jsonl", "", collect=True)
            collect.complete(payload)
            self.assertEqual(list(collect.observed), ["Figure 3"])
            replay = Service(root/"replay.jsonl", "", supplied={"Figure 3": "图 3"})
            self.assertEqual(replay.complete(payload)["choices"][0]["message"]["content"], "图 3")
            with self.assertRaises(AdapterError):
                Service(root/"reject.jsonl", "", supplied={}).complete(payload)
