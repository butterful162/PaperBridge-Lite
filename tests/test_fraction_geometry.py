"""Synthetic two-row native fractions. This does not edit the translated PDF."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

import pymupdf as pdf

import delivery
from fraction_geometry import fraction_faults
from pdf_readback import require_fraction_geometry
from test_pdf_readback import build, readback, read


def draw(page, *, x=0, scale=1, flat=False, sub=1, line=39, count=1):
    for occurrence in range(count):
        def point(u, v):
            return x+scale*u, 22+scale*v+occurrence*48
        for j, f in enumerate("fg"):
            a, b = (43+j*18,41) if flat and occurrence==0 else (50,37+8*j)
            for char,dx in zip(f+"(Bk)",[0,4,7,12,15],strict=True):
                page.insert_text(point(a+dx,b+(sub if char=="k" else 0)),char,
                                 fontsize=scale*(5 if char=="k" else 7))
        if line:
            page.draw_line(point(49,line),point(70,line),width=.4*scale)


class FractionGeometry(unittest.TestCase):
    def compare(self, mono, right, count=1):
        with pdf.open() as doc:
            draw(doc.new_page(width=260,height=160),count=count)
            draw(doc.new_page(width=260,height=160),count=count,**mono)
            pair=doc.new_page(width=520,height=160)
            draw(pair,count=count)
            draw(pair,x=260,count=count,**right)
            return fraction_faults(doc[0],doc[1],doc[2])

    def test_repositioned_and_uniformly_scaled_form(self):
        self.assertEqual(self.compare(dict(x=33),dict(scale=.8)),{})
        self.assertEqual(self.compare({},{},count=2),{})

    def test_rule_and_subscripts_on_each_side(self):
        self.assertEqual(set(self.compare(dict(line=39.5),dict(sub=0))),{"mono","right"})
        self.assertEqual(set(self.compare(dict(line=None),{})),{"mono"})
        self.assertEqual(self.compare({},dict(flat=True),count=2),{"right":{"f(Bk)/g(Bk)":1}})

    def test_inline_calls_without_fraction_are_outside_scope(self):
        with pdf.open() as doc:
            doc.new_page().insert_text((12,42),"f(Bk)g(Bk) = 1/2")
            doc.new_page()
            doc.new_page()
            self.assertEqual(fraction_faults(*doc),{})

    def test_bad_layout_is_diagnosed_and_cannot_export(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = build(root,formula=lambda page,zh: draw(page,x=130,flat=zh))
            audit = task/("skill-readback-"+uuid4().hex[:10])
            audit.mkdir()
            with self.assertRaisesRegex(ValueError,"page 1 indexed fraction.*cannot automatically repair"):
                readback(task,audit)
            row = read(audit/"review-checks.json")["pages"][0]
            self.assertEqual(set(row["fraction_repair_required"]),{"mono","right"})
            with self.assertRaisesRegex(ValueError,"Export blocked"):
                require_fraction_geometry(read(task/"result.json"))
            with self.assertRaisesRegex(ValueError,"Export blocked"):
                delivery.export_reviewed(task,audit.name,root/"TEST_ONLY-exports",[task.parent])
            self.assertFalse((task/"exports").exists())

    def test_intact_fraction_passes_bound_export(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = build(root,formula=lambda page,zh: draw(page,x=120+zh*15))
            audit = task/("skill-readback-"+uuid4().hex[:10])
            audit.mkdir()
            readback(task,audit)
            receipt = delivery.export_reviewed(task,audit.name,root/"TEST_ONLY-exports",[task.parent])
            self.assertEqual(receipt["status"],"complete")
