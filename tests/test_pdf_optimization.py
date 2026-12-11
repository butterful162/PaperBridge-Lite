"""Offline regression for the independent PDF review's structural cases."""
from copy import deepcopy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import pymupdf
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NullObject, NumberObject
from fontTools.ttLib import TTLibError

from pdf_font_subset import (
    UnsupportedPDF, check_annotation, font_programs, page_annotations, prove_font_usage, reject_literal_cr, replace_font_stream, subset_program,
)
from pdf_lossless import compact_verified, graph_equal, hash_file, poppler_equal
from pdf_optimization_receipt import ALGORITHM, CHECKS, validate_pdf_optimization
from paperbridge.daily.resources import LOW_MEMORY


def dictionary(**kwargs):
    return DictionaryObject({NameObject("/" + key): value for key, value in kwargs.items()})


def named(name):
    return NameObject("/" + name)


def put(obj, key, value):
    obj[named(key)] = value


class Document:
    """Small writable analogue of the audited font graph; no external assets."""
    def __init__(self):
        self.writer = PdfWriter()
        self.page = self.writer.add_blank_page(100, 100)
        self.program = self.stream(b"fake-font-program")
        self.xref = self.program.idnum
        self.fd = dictionary(Type=named("FontDescriptor"), FontName=named("SourceHanSerifCN-Regular"),
                             FontFile2=self.program)
        self.fdref = self.writer._add_object(self.fd)
        self.cid = dictionary(Type=named("Font"), Subtype=named("CIDFontType2"),
                              BaseFont=named("SourceHanSerifCN-Regular"), FontDescriptor=self.fdref)
        self.cidref = self.writer._add_object(self.cid)
        self.font = dictionary(Type=named("Font"), Subtype=named("Type0"),
                               BaseFont=named("SourceHanSerifCN-Regular"), Encoding=named("Identity-H"),
                               DescendantFonts=ArrayObject([self.cidref]))
        self.fontref = self.writer._add_object(self.font)
        self.fonts = dictionary(F=self.fontref)
        self.xobjects = dictionary()
        self.states = dictionary()
        self.resources = dictionary(Font=self.fonts, XObject=self.xobjects, ExtGState=self.states)
        put(self.page, "Resources", self.resources)

    def stream(self, data, **entries):
        stream = DecodedStreamObject()
        stream.update(dictionary(**entries))
        stream.set_data(data)
        return self.writer._add_object(stream)

    def form(self, data, *, resources=None):
        extra = {"Resources": resources} if resources is not None else {}
        return self.stream(data, Type=named("XObject"), Subtype=named("Form"),
                           BBox=ArrayObject([NumberObject(i) for i in (0, 0, 100, 100)]), **extra)

    def own_font(self):
        return dictionary(Font=dictionary(F=self.fontref))

    def annotation(self, **kwargs):
        put(self.page, "Annots", ArrayObject([self.writer._add_object(dictionary(**kwargs))]))

    def mask(self, content, resources=None, painted=False):
        put(self.states, "G", dictionary(Type=named("ExtGState"),
            SMask=dictionary(G=self.form(content, resources=resources))))
        if painted:
            put(self.page, "Contents", self.stream(b"/G gs 0 0 10 10 re f"))

    def write(self, path):
        self.writer.write(path)


def alter(doc, name):
    """One mutation per audited case."""
    target_text = b"BT /F 12 Tf <03e8> Tj ET"
    root = doc.writer.root_object
    match name:
        case "A1":
            put(root, "AcroForm", dictionary(Fields=ArrayObject()))
        case "A2":
            put(root, "OCProperties", dictionary())
        case "A3":
            doc.annotation(Subtype=named("Stamp"), AP=dictionary(N=doc.form(b"")))
        case "A4":
            put(doc.states, "G", dictionary(Type=named("ExtGState"), Font=ArrayObject([doc.fontref, NumberObject(12)])))
        case "A5":
            put(doc.fonts, "Other", doc.writer._add_object(dictionary(Subtype=named("Type3"))))
        case "A6":
            put(doc.resources, "Pattern", dictionary(Tile=doc.stream(b"", PatternType=NumberObject(1))))
        case "A7":
            put(doc.cid, "CIDToGIDMap", doc.stream(b"\0\0\0\1"))
        case "A8":
            put(doc.font, "Encoding", named("Identity-V"))
        case "A9":
            doc.mask(target_text, doc.own_font())
        case "A10":
            put(root, "Other", doc.writer._add_object(dictionary(Subtype=named("CIDFontType2"), FontDescriptor=doc.fdref)))
        case "A11":
            put(doc.xobjects, "T", doc.form(b"BT /F 12 Tf <004100> Tj ET", resources=doc.own_font()))
        case "A12":
            objects = dictionary()
            put(objects, "R", doc.form(b"/R Do", resources=dictionary(XObject=objects)))
            put(doc.xobjects, "T", objects.raw_get("/R"))
        case "P2-smask":
            doc.mask(target_text, doc.own_font())
            mask = doc.states["/G"]["/SMask"]["/G"]
            put(mask, "Subtype", doc.writer._add_object(named("Form")))
        case "P2-type3":
            kind = doc.writer._add_object(named("Type3"))
            put(doc.fonts, "Indirect", doc.writer._add_object(dictionary(Subtype=kind)))
        case "P2-extgstate":
            kind = doc.writer._add_object(named("ExtGState"))
            put(root, "HiddenState", doc.writer._add_object(dictionary(Type=kind, Font=ArrayObject())))
        case "P2-invalid-name":
            put(doc.font, "Subtype", doc.writer._add_object(NumberObject(5)))
        case "P3-gs":
            put(doc.xobjects, "T", doc.form(b"/Missing gs", resources=dictionary()))
        case "P3-octal":
            put(doc.xobjects, "T", doc.form(b"BT /F 12 Tf (\\401\\401) Tj ET", resources=doc.own_font()))
        case "B1":
            put(doc.page, "Contents", doc.stream(
                b"q BT /F 10 Tf 3 Tr <03e8> Tj ET Q "
                b'q 0 0 0 0 re W n BT /F 10 Tf <03e9> Tj 0 0 <03ea> " ET Q'))
            put(doc.xobjects, "T", doc.form(b"BT /F 10 Tf <03eb> ' ET", resources=doc.own_font()))
        case "B2" | "B2b":
            text = b"BT /F 12 Tf (\\001\r) Tj ET"
            if name == "B2":
                put(doc.xobjects, "T", doc.form(text, resources=doc.own_font()))
            else:
                put(doc.page, "Contents", doc.stream(text))
        case "B3":
            doc.annotation(Subtype=named("FreeText"), DR=doc.own_font())
        case "B4":
            shared = doc.form(target_text)
            second = doc.writer.add_blank_page(100, 100)
            put(second, "Resources", dictionary(Font=doc.fonts, XObject=dictionary(T=shared)))
            simple = doc.writer._add_object(dictionary(Subtype=named("Type1"), BaseFont=named("Helvetica")))
            put(doc.page, "Resources", dictionary(Font=dictionary(F=simple), XObject=dictionary(T=shared)))
        case "B5":
            clone = DictionaryObject(doc.font)
            put(clone, "Encoding", named("Identity-V"))
            put(root, "Other", doc.writer._add_object(clone))
        case "B6":
            put(doc.xobjects, "T", doc.form(b"BT <03e8> Tj ET", resources=doc.own_font()))
        case "B7a" | "B7b":
            doc.mask(target_text, painted=name == "B7a")
        case "B8":
            put(doc.fonts, "Inline", DictionaryObject(doc.font))
        case "B9":
            put(doc.page["/Parent"], "Resources", doc.resources)
            del doc.page[named("Resources")]
            put(doc.xobjects, "T", doc.form(target_text, resources=doc.own_font()))
        case other:
            raise ValueError(other)


class PDFStructureTests(unittest.TestCase):
    def check(self, name):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "case.pdf"
            fixture = Document()
            alter(fixture, name)
            fixture.write(path)
            with pymupdf.open(path) as doc:
                usage, _ = prove_font_usage(path, doc, {fixture.xref: ("SourceHanSerifCN-Regular", 0, "test")})
        return usage[fixture.xref]

    def test_audit_rejections(self):
        reasons = {
            "A1": "interactive", "A2": "optional", "A3": "annotation", "A4": "ExtGState", "A5": "Type3",
            "A6": "pattern", "A7": "mapping", "A8": "mapping", "A9": "SMask", "A10": "reverse",
            "A11": "odd-length", "A12": "recursive", "B2": "unescaped CR", "B2b": "unescaped CR",
            "B3": "annotation", "B4": "resource context", "B5": "reverse", "B6": "locally selected Tf",
            "B7a": "SMask", "B7b": "SMask", "B8": "inline Type0",
        }
        for case, reason in reasons.items():
            with self.subTest(case=case), self.assertRaisesRegex(UnsupportedPDF, reason):
                self.check(case)

    def test_closeout_structure_rejections(self):
        for case, reason in (
            ("P2-smask", "SMask"), ("P2-type3", "Type3"), ("P2-extgstate", "ExtGState"),
            ("P2-invalid-name", "unresolved PDF name"), ("P3-gs", "unresolved gs"),
            ("P3-octal", "out-of-range octal"),
        ):
            with self.subTest(case=case), self.assertRaisesRegex(UnsupportedPDF, reason):
                self.check(case)

    def test_octal_escape_boundaries(self):
        reject_literal_cr(rb"(\0\12\377\\400\(\)) Tj % (\400)")
        for escape in (b"400", b"401", b"777"):
            with self.subTest(escape=escape), self.assertRaisesRegex(UnsupportedPDF, "out-of-range octal"):
                reject_literal_cr(b"(" + bytes([92]) + escape + b") Tj")

    def test_annotation_type_rejected(self):
        for item in (NullObject(), NumberObject(4), DecodedStreamObject()):
            with self.subTest(item=item), self.assertRaisesRegex(UnsupportedPDF, "invalid PDF annotation"):
                check_annotation(item)

    def test_hidden_and_uninvoked_text_is_counted(self):
        self.assertTrue({1000, 1001, 1002, 1003} <= self.check("B1"))

    def test_page_tree_resources_are_inherited(self):
        self.assertIn(1000, self.check("B9"))

    def test_corrupt_font_and_unapproved_fingerprint_are_rejected(self):
        with self.assertRaises(TTLibError):
            subset_program(b"corrupt font", "SourceHanSerifCN-Regular", {0}, 0)
        with tempfile.TemporaryDirectory() as d, patch("pdf_font_subset.MIN_FONT_BYTES", 0):
            path = Path(d) / "case.pdf"
            Document().write(path)
            with pymupdf.open(path) as doc, self.assertRaisesRegex(UnsupportedPDF, "invalid declared TrueType"):
                font_programs(doc)

    def test_literal_string_checks_escaping_and_pdf_whitespace(self):
        reject_literal_cr(b"q\r <000d> Tj % (comment\r (a\\rb\\\r\nc) Tj\r Q")
        for sequence in (b"((a\rb))", b"(a\r\nb)", b"(a\\\\\rb)"):
            with self.subTest(sequence=sequence), self.assertRaisesRegex(UnsupportedPDF, "unescaped CR"):
                reject_literal_cr(sequence)

    def test_replaced_stream_has_no_active_decode_parameters(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "stream.pdf"
            fixture = Document()
            fixture.write(path)
            with pymupdf.open(path) as doc:
                doc.xref_set_key(fixture.xref, "DecodeParms", "<< /Predictor 1 >>")
                replace_font_stream(doc, fixture.xref, b"font-data" * 100)
                self.assertEqual(doc.xref_get_key(fixture.xref, "DecodeParms")[0], "null")
                self.assertEqual(doc.xref_get_key(fixture.xref, "Length1")[1], "900")
                self.assertEqual(doc.xref_stream(fixture.xref), b"font-data" * 100)

    def test_explicit_null_annotations_are_absent(self):
        self.assertEqual((), page_annotations(dictionary(Annots=NullObject())))
        with self.assertRaisesRegex(UnsupportedPDF, "invalid page annotation array"):
            page_annotations(dictionary(Annots=NumberObject(7)))

    def test_content_stream_may_change_encoding_but_not_payload(self):
        with tempfile.TemporaryDirectory() as d:
            path, compressed, changed = (Path(d) / name for name in ("a.pdf", "b.pdf", "c.pdf"))
            with pymupdf.open() as doc:
                page = doc.new_page()
                page.insert_text((36, 36), "Readable PDF text " * 20)
                doc.save(path)
            with pymupdf.open(path) as doc:
                doc.save(compressed, garbage=4, deflate=True, use_objstms=1)
            self.assertGreater(graph_equal(path, compressed, {}), 0)
            with pymupdf.open(compressed) as doc:
                stream = doc[0].get_contents()[0]
                doc.update_stream(stream, doc.xref_stream(stream).replace(b" ET", b" q ET") + b" q")
                doc.save(changed)
            with self.assertRaisesRegex(UnsupportedPDF, "decoded stream changed"):
                graph_equal(path, changed, {})

    def test_structural_link_mutation_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            path, tampered = Path(d) / "original.pdf", Path(d) / "tampered.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page()
                page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(5, 5, 50, 50),
                                  "uri": "https://example.com/original"})
                doc.save(path)
            with pymupdf.open(path) as doc:
                page = doc[0]
                link, = page.get_links()
                link["uri"] = "https://example.com/changed"
                page.update_link(link)
                doc.save(tampered)
            with self.assertRaisesRegex(UnsupportedPDF, "PDF string changed"):
                graph_equal(path, tampered, {})


class PDFReceiptTests(unittest.TestCase):
    def test_resource_refusal_keeps_original_and_records_reason(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            output = folder / "pdf"
            output.mkdir()
            original = output / "test.pdf"
            original.write_bytes(b"existing layout bytes")
            with patch("pdf_lossless.budget", side_effect=RuntimeError("RESOURCE_BLOCKED at layout")):
                receipt = compact_verified(original, native_boxes=(), folder=folder, resource=LOW_MEMORY)
            self.assertEqual("FALLBACK", receipt["status"])
            self.assertIn("RESOURCE_BLOCKED", receipt["reason"])
            self.assertEqual(receipt["before_sha256"], hash_file(original))
            self.assertEqual(receipt["before_sha256"], receipt["after_sha256"])

    def test_enabled_option_requires_both_independently_bound_receipts(self):
        before, after = "a" * 64, "b" * 64
        passed = {"algorithm": ALGORITHM, "status": "PASS_EXISTING_WARNING", "checks": list(CHECKS),
                  "before": 100, "after": 50, "before_sha256": before, "after_sha256": after,
                  "candidate_bytes": 50, "candidate_sha256": after, "fonts": [], "seconds": 0.1,
                  "poppler": "26.07.0", "verified_object_pairs": 4}
        fallback = {"algorithm": ALGORITHM, "status": "FALLBACK", "checks": [],
                    "before": 100, "after": 100, "before_sha256": before, "after_sha256": before,
                    "reason": "timeout", "fonts": [], "seconds": 0.2}
        layout = {"task_options": {"pdf_optimization": ALGORITHM},
                  "files": {"zh": {"bytes": 50, "sha256": after}, "en-zh": {"bytes": 100, "sha256": before}}}
        finishing = {"mono": {"compression": passed}, "dual": {"compression": fallback}}
        validate_pdf_optimization(finishing, layout, expected=ALGORITHM)
        with self.assertRaisesRegex(ValueError, "Missing PDF optimization receipt"):
            validate_pdf_optimization({"mono": finishing["mono"]}, layout, expected=ALGORITHM)
        with self.assertRaisesRegex(ValueError, "Missing or unsupported"):
            validate_pdf_optimization(finishing, {**layout, "task_options": {}})
        no_algorithm = {k: v for k, v in passed.items() if k != "algorithm"}
        with self.assertRaisesRegex(ValueError, "Missing or unsupported"):
            validate_pdf_optimization({"mono": {"compression": no_algorithm}}, {**layout, "task_options": {}})
        mutations = (
            ("mono", {"checks": list(CHECKS) + [CHECKS[-1]]}, "checks"),
            ("mono", {"checks": list(CHECKS[:-1])}, "Incomplete"),
            ("mono", {"candidate_bytes": 50.0}, "candidate"),
            ("mono", {"fonts": [{}]}, "metadata"),
            ("mono", {"font_usage": {"operations": True, "forms_checked": 0}}, "font usage"),
            ("mono", {"seconds": float("nan")}, "metadata"),
            ("mono", {"verified_object_pairs": False}, "evidence"),
            ("dual", {"reason": " \t "}, "fallback"),
        )
        for kind, mutation, reason in mutations:
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, reason):
                changed = deepcopy(finishing)
                changed[kind]["compression"].update(mutation)
                validate_pdf_optimization(changed, layout, expected=ALGORITHM)
        with self.assertRaisesRegex(ValueError, "optimization files"):
            validate_pdf_optimization(finishing, {**layout, "files": []}, expected=ALGORITHM)
        passed.pop("fonts")
        passed.pop("seconds")
        with self.assertRaisesRegex(ValueError, "receipt fields"):
            validate_pdf_optimization(finishing, layout, expected=ALGORITHM)

    def test_poppler_warning_delta_is_rejected_before_rasterization(self):
        with patch("pdf_lossless.poppler_run", side_effect=[(b"abc", b""), (b"abc", b"Syntax Error")]):
            with self.assertRaisesRegex(UnsupportedPDF, "Poppler plain text or warnings changed"):
                poppler_equal(("before.pdf", "after.pdf"), {"pdftotext": "mock"}, None, (), lambda: 1)



class PDFDeliveryBindingTests(unittest.TestCase):
    def setUp(self):
        import delivery
        from test_delivery import DeliveryTests

        self.fixture = DeliveryTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        folder = self.fixture.task
        self.layout_path = folder / "result.json"
        self.finishing_path = folder / "finishing.json"
        self.layout = delivery.read_json(self.layout_path)
        self.finishing = delivery.read_json(self.finishing_path)
        self.layout["task_options"] = {"pdf_optimization": ALGORITHM}
        for kind, file_kind in (("mono", "zh"), ("dual", "en-zh")):
            item = self.layout["files"][file_kind]
            self.finishing[kind] = {"compression": {
                "algorithm": ALGORITHM, "status": "FALLBACK", "reason": "fixture resource refusal", "checks": [],
                "fonts": [], "seconds": 0.1,
                "before": item["bytes"], "after": item["bytes"],
                "before_sha256": item["sha256"], "after_sha256": item["sha256"],
            }}
        self.write_receipt()

    def seal_task(self, *, enabled=True):
        from recovery import Chain

        folder = self.fixture.task
        config = {"cache_identity": {"source_sha256": self.layout["source_sha256"]},
                  "source_path": self.layout["source"], "resource_mode": "default",
                  "repairs": [], "bound_regions": [], "online": True}
        if enabled:
            config["pdf_optimization"] = ALGORITHM
        chain = Chain(folder.parent, folder.name)
        with chain.locked(create=True):
            chain.finish(chain.begin(folder, config), folder)
        return chain

    def write_receipt(self):
        from diagnostics import atomic_json

        atomic_json(self.finishing_path, self.finishing)
        self.layout["finishing_sha256"] = hash_file(self.finishing_path)
        atomic_json(self.layout_path, self.layout)

    def test_stale_readback_rejected_and_fresh_binding_exports_pair(self):
        self.seal_task()
        with self.assertRaisesRegex(ValueError, "readback"):
            self.fixture.export()
        self.fixture.set_readback()
        self.assertEqual(self.fixture.export()["status"], "complete")

    def test_deleted_optimization_receipt_cannot_be_rebound(self):
        del self.finishing["dual"]
        self.write_receipt()
        self.seal_task()
        with self.assertRaisesRegex(ValueError, "Missing PDF optimization receipt for en-zh"):
            self.fixture.set_readback()
        with self.assertRaisesRegex(ValueError, "Missing PDF optimization receipt for en-zh"):
            self.fixture.export()

    def test_file_mutation_after_binding_refuses_export(self):
        self.seal_task()
        self.fixture.set_readback()
        path = Path(self.layout["files"]["zh"]["path"])
        with path.open("ab") as stream:
            stream.write(b"\nchanged")
        with self.assertRaisesRegex(ValueError, "PDF bytes differ"):
            self.fixture.export()


    def test_sealed_option_cannot_be_downgraded_before_readback(self):
        from diagnostics import atomic_json, read_json

        chain = self.seal_task()
        index = chain.index.read_bytes()
        identity = self.fixture.task/"chain.json"
        identity_bytes, layout, finishing = identity.read_bytes(), self.layout_path.read_bytes(), self.finishing_path.read_bytes()
        for mutation in ("strip_result_only", "strip_config_and_receipts", "delete_task_identity"):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                try:
                    self.layout = read_json(self.layout_path)
                    self.finishing = read_json(self.finishing_path)
                    self.layout["status"] = "TEST_ONLY_LAYOUT_PRODUCED"
                    self.layout.pop("task_options")
                    for kind in ("mono", "dual"):
                        self.finishing.pop(kind)
                    self.write_receipt()
                    if mutation == "strip_config_and_receipts":
                        config = read_json(identity)
                        config["config"].pop("pdf_optimization")
                        atomic_json(identity, config)
                    if mutation == "delete_task_identity":
                        identity.unlink()
                    self.fixture.set_readback()
                finally:
                    identity.write_bytes(identity_bytes)
                    self.layout_path.write_bytes(layout)
                    self.finishing_path.write_bytes(finishing)
        self.assertEqual(chain.index.read_bytes(), index)

    def test_sealed_default_off_keeps_legacy_delivery(self):
        self.layout.pop("task_options")
        for kind in ("mono", "dual"):
            self.finishing[kind]["compression"] = {"before": 10, "after": 10, "subset": "no saving"}
        self.write_receipt()
        self.seal_task(enabled=False)
        self.fixture.set_readback()
        self.assertEqual(self.fixture.export()["status"], "complete")

    def test_single_format_fallbacks_can_be_rebound(self):
        for accepted, other in (("mono", "dual"), ("dual", "mono")):
            with self.subTest(accepted=accepted):
                fixture = PDFDeliveryBindingTests()
                fixture.setUp()
                try:
                    row = fixture.finishing[accepted]["compression"]
                    row.pop("reason")
                    row.update(status="PASS", checks=list(CHECKS), poppler="26.07.0", verified_object_pairs=9,
                               before=row["after"] + 1, before_sha256="a"*64,
                               candidate_bytes=row["after"], candidate_sha256=row["after_sha256"])
                    self.assertEqual(fixture.finishing[other]["compression"]["status"], "FALLBACK")
                    fixture.write_receipt()
                    fixture.seal_task()
                    fixture.fixture.set_readback()
                    self.assertEqual(fixture.fixture.export()["status"], "complete")
                finally:
                    fixture.doCleanups()

    def test_public_translate_forwards_only_explicit_opt_in(self):
        entry = self.fixture.entry()
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                run_id = "translate-optimized" if enabled else "translate-legacy"
                args = ["entry.py", "translate", str(self.fixture.source), "--run-id", run_id]
                if enabled:
                    args.append("--optimize-pdf")
                with patch.object(sys, "argv", args), patch.object(entry, "verified_run"), \
                        patch.object(entry, "candidate"), patch.object(entry, "announce_review"), \
                        patch.object(entry, "translation_preflight"), \
                        patch.object(entry, "independent_check", return_value=self.fixture.audit) as check, \
                        patch.object(entry.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
                    self.assertEqual(entry.main(), 0)
                    self.assertEqual("--optimize-pdf" in run.call_args.args[0], enabled)
                    self.assertIn("--siwc-model", run.call_args.args[0])
                    check.assert_called_once_with(entry.WORK / run_id, entry.DEFAULT)
