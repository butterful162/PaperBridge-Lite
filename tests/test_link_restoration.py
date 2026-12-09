import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pymupdf as pdf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NullObject, NumberObject, TextStringObject

from paperbridge.link_objects import LinkError, PageGeometry, appearances, dereference, read_links
from paperbridge.link_restoration import rebuild_links, verify_restored


def names(**items):
    return DictionaryObject({NameObject("/"+key): value for key,value in items.items()})


def numbers(*items):
    return ArrayObject([NullObject() if value is None else NumberObject(value) for value in items])


def source_pdf(path, *, named=True, kind="/XYZ", parameters=(42, 175, None), appearance=None):
    writer = PdfWriter()
    for width,height,lines in (
        (250, 200, [(42, 40, "Reference [18]")]),
        (310, 240, [(42, 73, "[18] Actual target"), (42, 183, "[26] Distractor")]),
    ):
        with pdf.open() as seed:
            page = seed.new_page(width=width, height=height)
            for x,y,text in lines:
                page.insert_text((x,y),text)
            writer.add_page(PdfReader(BytesIO(seed.tobytes())).pages[0])
    dest = ArrayObject([writer.pages[1].indirect_reference, NameObject(kind), *numbers(*parameters)])
    if named:
        writer.add_named_destination_array(TextStringObject("cite.test"), dest)
        dest = TextStringObject("cite.test")
    style = writer._add_object(appearance if appearance is not None else names(W=NumberObject(0)))
    annot = names(Type=NameObject("/Annot"), Subtype=NameObject("/Link"), Rect=numbers(89, 156, 113, 174),
                  A=names(S=NameObject("/GoTo"), D=dest), BS=style)
    writer.add_annotation(0, annot)
    writer.write(path)


def bilingual(path, target):
    with pdf.open(path) as source, pdf.open() as out:
        for page in source:
            w,h = page.rect.width, page.rect.height
            new = out.new_page(width=2*w,height=h)
            new.show_pdf_page(pdf.Rect(0,0,w,h),source,page.number)
            new.show_pdf_page(pdf.Rect(w,0,2*w,h),source,page.number)
        out.save(target)


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.source = Path(self.scratch.name)/"source.pdf"
        self.target = Path(self.scratch.name)/"TEST_ONLY-dual.pdf"

    def rebuild(self, **kwargs):
        source_pdf(self.source, **kwargs)
        bilingual(self.source, self.target)
        with pdf.open(self.target) as dst:
            proof = rebuild_links(self.source,dst,{},[1,2],("left","right"))
            if proof[0]:
                dst.saveIncr()
        return proof

    def verify(self):
        return verify_restored(self.source,self.target,{},[1,2],("left","right"))

    def test_named_upper_half_target_and_mixed_page_width(self):
        self.rebuild()
        src = read_links(self.source)[1][0]
        self.assertEqual((src.destination.name,src.destination.point),("cite.test",(42,65)))
        actual = read_links(self.target)[1]
        self.assertEqual([x.destination.point for x in actual],[(42,65),(352,65)])
        self.assertEqual([x.destination.parameters[2] for x in actual],[None,None])
        self.assertEqual([x.appearance for x in actual],[{"/BS":{"/W":0}}]*2)
        self.assertIn("[18]Actualtarget",self.verify()["matches"][0]["target_glyphs"])

    def test_explicit_lower_target_and_nonzero_zoom(self):
        self.rebuild(named=False, parameters=(42, 65, 2))
        result = self.verify()["matches"]
        self.assertEqual(result[0]["point"],(42,175))
        self.assertIn("[26]Distractor",result[0]["target_glyphs"])

    def test_flipped_y_and_cross_side_are_rejected(self):
        for point in [(42,65),(352,175)]:
            with self.subTest(point=point):
                if self.target.exists():
                    self.target.unlink()
                self.rebuild()
                with pdf.open(self.target) as doc:
                    xref = doc[0].get_links()[0]["xref"]
                    doc.xref_set_key(xref, "Dest", f"[{doc.page_xref(1)} 0 R /XYZ {point[0]} {point[1]} null]")
                    doc.saveIncr()
                with self.assertRaisesRegex(LinkError,"incorrect target coordinates|wrong bilingual side"):
                    self.verify()

    def test_fit_and_null_position_are_skipped(self):
        for options in ({"kind":"/Fit","parameters":()}, {"parameters":(None,175,None)}):
            with self.subTest(options=options):
                if self.target.exists():
                    self.target.unlink()
                rows, reasons = self.rebuild(**options)
                self.assertFalse(rows)
                self.assertEqual({x["reason"] for x in reasons},{"unproven destination viewport semantics"})

    def test_crop_rotation_and_user_unit_contract(self):
        writer = PdfWriter()
        page = writer.add_blank_page(width=400,height=500)
        for key,value in {
            "/MediaBox":numbers(10,20,410,520),
            "/CropBox":numbers(30,50,330,450),
            "/UserUnit":NumberObject(2),
            "/Rotate":NumberObject(90),
        }.items():
            page[NameObject(key)] = value
        g = PageGeometry.read(page)
        self.assertEqual(g.viewport,(0,0,800,600))
        self.assertEqual(g.visual(80,100),(100,100))
        self.assertEqual(g.pdf_point(100,100),(80,100))
        self.assertEqual(g.visual_rect((80,100,100,140)),(100,100,180,140))

    def test_invalid_and_cyclic_appearance(self):
        for style in (names(Extra=NumberObject(0)), names(W=NumberObject(-1)), numbers(0)):
            source_pdf(self.source,appearance=style)
            self.assertEqual(len(read_links(self.source)[2]),1)
        writer = PdfWriter()
        style = names()
        ref = writer._add_object(style)
        style[NameObject("/W")] = ref
        with self.assertRaises(LinkError):
            appearances(names(BS=ref))
        with patch.object(writer,"get_object",return_value=ref), self.assertRaisesRegex(LinkError,"cyclic"):
            dereference(ref)

    def test_new_annotation_identity_not_document_size(self):
        real = pdf.Page.insert_link

        def also_allocate(page, value):
            junk = page.parent.get_new_xref()
            page.parent.update_object(junk,"<< /Value 1 >>")
            return real(page,value)

        with patch.object(pdf.Page,"insert_link",also_allocate):
            self.rebuild()
        self.assertEqual(len(self.verify()["matches"]),2)

    def test_extra_and_non_link_annotations(self):
        self.rebuild()
        with pdf.open(self.target) as doc:
            doc[0].add_text_annot((180,120),"Retained note")
            doc.saveIncr()
        self.assertEqual(len(self.verify()["matches"]),2)
        with pdf.open(self.target) as doc:
            doc[0].insert_link({"kind":pdf.LINK_URI,"from":pdf.Rect(170,90,200,110),"uri":"https://example.org"})
            doc.saveIncr()
        with self.assertRaisesRegex(LinkError,"unexpected extra"):
            self.verify()

    def numeric_fixture(self, original, moved, anchor, destination=18, extra=0):
        # Both PDFs keep the same bibliography page, while the citation reflows.
        seed = PdfWriter()
        for path,line in ((self.source,original),(self.target,moved)):
            with pdf.open() as doc:
                page = doc.new_page(width=250,height=200)
                page.insert_text((34,70),line)
                page = doc.new_page(width=250,height=200)
                page.insert_text((40,75),f"[{destination}] Bibliography entry")
                if path == self.target:
                    doc.save(path)
                    continue
                hit, = doc[0].search_for(anchor)
                for item in PdfReader(BytesIO(doc.tobytes())).pages:
                    seed.add_page(item)
                g = PageGeometry.read(seed.pages[0])
                raw = g.pdf_rect((hit.x0-extra,hit.y0,hit.x1,hit.y1))
                rect = ArrayObject([NumberObject(round(v)) for v in raw])
                dest = ArrayObject([seed.pages[1].indirect_reference,NameObject("/XYZ"),*numbers(40,132,None)])
                seed.add_annotation(0,names(Subtype=NameObject("/Link"),Rect=rect,
                                            A=names(S=NameObject("/GoTo"),D=dest)))
                seed.write(path)
        with pdf.open(self.target) as doc:
            rows,skips = rebuild_links(self.source,doc,{},[2],("mono",))
            if rows:
                doc.saveIncr()
        return rows,skips

    def test_numeric_citation_next_to_text_and_joint_member(self):
        for group,anchor,expected in (("[18]", "[18]", (18,)), ("[18, 19]", "18", (18,19))):
            with self.subTest(group=group):
                if self.target.exists():
                    self.target.unlink()
                rows,skips = self.numeric_fixture("Text "+group,"Move"+group+"text",anchor)
                self.assertFalse(skips)
                self.assertEqual(rows[0].citation,expected)
                self.assertEqual(rows[0].anchor_method,"unique numeric citation glyphs")
                self.assertEqual(len(verify_restored(self.source,self.target,{},[2],("mono",))["matches"]),1)

    def test_joint_citation_can_cross_lines_with_one_click_line(self):
        rows,skips = self.numeric_fixture("Text [18, 19]","Text [18,\n19] end","18")
        self.assertFalse(skips)
        self.assertEqual(rows[0].citation,(18,19))

    def test_numeric_ambiguity_wrong_reference_and_neighbor_glyphs(self):
        for moved,reference,extra,reason in (
            ("[18] again [18]",18,0,"translated citation group missing or repeated"),
            ("Repeat [18]",19,0,"numeric citation original bibliography label unverified"),
            ("Repeat [18]",18,16,"click is not uniquely bound to a complete numeric citation group"),
        ):
            with self.subTest(reason=reason):
                if self.target.exists():
                    self.target.unlink()
                rows,skips = self.numeric_fixture("Source [18]",moved,"[18]",reference,extra)
                self.assertFalse(rows)
                self.assertEqual(skips[0]["reason"],reason)

    def test_page_origin_does_not_generalize_to_other_bare_positions(self):
        source_pdf(self.source, parameters=(0,240,None))
        bilingual(self.source,self.target)
        regions = {1:[(0,0,250,200)]}
        with pdf.open(self.target) as doc:
            rows,skips = rebuild_links(self.source,doc,regions,[],("left","right"))
            doc.saveIncr()
        self.assertFalse(skips)
        self.assertEqual([r.target_method for r in rows],["explicit source page origin"]*2)
        with pdf.open(self.target) as doc:
            xref = doc[0].get_links()[0]["xref"]
            doc.xref_set_key(xref,"Dest",f"[{doc.page_xref(1)} 0 R /XYZ 0 200 null]")
            doc.saveIncr()
        with self.assertRaises(LinkError):
            verify_restored(self.source,self.target,regions,[],("left","right"))

    def test_unsafe_action_out_of_bounds_and_dangling_are_blocked(self):
        for key,value,reason in (
            ("Rect","[-30 120 30 145]","click rectangle outside page"),
            ("Dest","[999999 0 R /XYZ 42 175 null]","dangling destination page"),
            ("A","<</S /GoToR /F (other.pdf) /D [0 /Fit]>>","unsupported link action"),
        ):
            with self.subTest(reason=reason):
                if self.target.exists():
                    self.target.unlink()
                self.rebuild()
                with pdf.open(self.target) as doc:
                    xref = doc[0].get_links()[0]["xref"]
                    if key=="A":
                        doc.xref_set_key(xref,"Dest","null")
                    doc.xref_set_key(xref,key,value)
                    doc.saveIncr()
                with self.assertRaisesRegex(LinkError,reason):
                    self.verify()

    def test_duplicate_serialized_click_region_is_blocked(self):
        self.rebuild()
        with pdf.open(self.target) as doc:
            link = dict(doc[0].get_links()[0])
            link.pop("xref")
            doc[0].insert_link(link)
            doc.saveIncr()
        with self.assertRaisesRegex(LinkError,"duplicate"):
            self.verify()
