"""Inspect the actual PDFs and build compact Poppler contact sheets."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

import pymupdf as pdf
import numpy as np
from PIL import Image, ImageDraw

from run import sha, write
from setup_local import native_executable
from service import normalized, validate


CJK = re.compile(r"[\u3400-\u9fff]")


def pix(page, box, offset=0):
    result = page.get_pixmap(matrix=pdf.Matrix(2,0,0,2,-2*offset,0), clip=box, alpha=False, annots=False)
    return np.frombuffer(result.samples, np.uint8).reshape(result.height, result.width, 3)


def compare(a, b):
    if a.shape != b.shape:
        return {"shape_equal": False}
    delta = np.max(np.abs(a.astype(np.int16)-b), axis=-1)
    return {"shape_equal": True, "pixels": int(delta.size),
            "changed": int(np.count_nonzero(delta)), "delta_gt_16": int((delta > 16).sum())}


def scopes(original, mono, dual, whole):
    rows = []
    for n, (sp, zp, dp) in enumerate(zip(original, mono, dual, strict=True), 1):
        w = sp.rect.width
        geometry = (abs(dp.rect.width-2*w) < .01 and abs(zp.rect.width-w) < .01
                    and abs(dp.rect.height-sp.rect.height) < .01 and abs(zp.rect.height-sp.rect.height) < .01)
        left = pdf.Rect(0, 0, w, dp.rect.height)
        right = pdf.Rect(w, 0, dp.rect.width, dp.rect.height)
        source, translated = normalized(sp.get_text()), normalized(zp.get_text())
        rows.append({
            "page": n, "sheet_geometry": geometry,
            "zh_characters": len(CJK.findall(zp.get_text())),
            "dual_right_zh_characters": len(CJK.findall(dp.get_text(clip=right))),
            "dual_left_text_match": normalized(dp.get_text(clip=left)) == source,
            "dual_right_text_match": normalized(dp.get_text(clip=right)) == translated,
            "mono_text_matches_original": translated == source,
            "source_links": len(sp.get_links()), "mono_links": len(zp.get_links()),
            "dual_links": len(dp.get_links()),
        })
        if n in whole:
            rows[-1]["preserved_page_pixels"] = compare(pix(sp,sp.rect),pix(zp,zp.rect))
    return rows


def poppler(path, index, dpi, scratch):
    prefix = scratch / "raster"
    subprocess.run([native_executable("pdftoppm", "PAPERBRIDGE_POPPLER"), "-f", str(index), "-l", str(index), "-r", str(dpi),
                    "-singlefile", "-png", str(path), str(prefix)],
                   check=True, capture_output=True, timeout=25,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    with Image.open(prefix.with_suffix(".png")) as image:
        return image.convert("RGB")


def sheets(folder, original, mono, dual, *, live=False):
    caption = "Chinese translation" if live else "TEST_ONLY Chinese"
    with pdf.open(original) as source:
        page_count = len(source)
    title = original.stem
    with TemporaryDirectory(dir=folder) as temporary:
        temporary = Path(temporary)
        for start in range(1, page_count+1, 13):
            end = min(start + 12, page_count)
            sheet = Image.new("RGB", (1500, 1720), "#e9edef")
            draw = ImageDraw.Draw(sheet)
            for i, number in enumerate(range(start, end+1)):
                poppler(mono, number, 72, temporary)
                image = poppler(dual, number, 72, temporary)
                image.thumbnail((480, 314))
                x, y = (i % 3)*500+8, (i // 3)*342+18
                draw.text((x, y-14), f"{title} {number} | English / {caption}", fill="black")
                sheet.paste(image, (x,y))
            sheet.save(folder/f"dual-pages-{start:02d}-{end:02d}.jpg", quality=91)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path)
    args=parser.parse_args()
    folder=args.folder.resolve()
    data=json.loads((folder/"result.json").read_text(encoding="utf-8"))
    plan=json.loads((folder/"scope.json").read_text(encoding="utf-8")) if (folder/"scope.json").is_file() else {}
    live=data["status"]=="REAL_LAYOUT_PRODUCED"
    source=Path(data["source"])
    paths={k:Path(v["path"]) for k,v in data["files"].items()}
    source_hash=sha(source)
    if source_hash!=data["source_sha256"] or any(sha(p)!=data["files"][k]["sha256"]
                                               for k,p in paths.items()):
        raise ValueError("PDF file identity changed")
    checks={"front_matter":plan.get("front_matter")}
    with pdf.open(source) as original,pdf.open(paths["zh"]) as zh,pdf.open(paths["en-zh"]) as dual:
        checks["pages"]=scopes(original,zh,dual,data["bibliography_bypass"])
        checks["actual_protected_regions"]=[]
        for key,items in plan.get("regions",{}).items():
            n=int(key)
            a,b,c=original[n-1],zh[n-1],dual[n-1]
            w=a.rect.width
            for item in items:
                box=pdf.Rect(item["rect"])
                right=box+pdf.Rect(w,0,w,0)
                checks["actual_protected_regions"].append({
                    "page":n,**item,
                    "mono_pixels":compare(pix(a,box),pix(b,box)),
                    "dual_pixels":compare(pix(a,box),pix(c,right,offset=w)),
                    "mono_text_matches":normalized(a.get_text(clip=box))==normalized(b.get_text(clip=box)),
                    "dual_text_matches":normalized(b.get_text(clip=box))==normalized(c.get_text(clip=right)),
                })
        if live:
            translation_plan=json.loads((folder/"translation-plan.json").read_text(encoding="utf-8"))
            reviewed=json.loads((folder/"reviewed.json").read_text(encoding="utf-8"))
            checks["local_lines"]=[]
            for row in translation_plan["local_lines"]:
                page = zh[row["page"]-1]
                text = page.get_text(clip=pdf.Rect(row["box"]))
                checks["local_lines"].append({
                    "page": row["page"], "role": row["role"],
                    "reviewed_text": reviewed[row["source"]], "actual_text": text,
                    "matches": normalized(text)==normalized(reviewed[row["source"]]),
                })
    transcript=[json.loads(l) for l in (folder/"endpoint.jsonl").read_text(encoding="utf-8").splitlines()]
    counts=Counter()
    for request in transcript:
        for a,b in zip(request["input"],request["output"],strict=True):
            validate(a,b)
            counts["unit_responses"]+=1
            counts["changed_to_cjk"]+=bool(CJK.search(b) and a!=b)
            if re.match(r"^\s*(Fig\.?\s*\d+|Table\s*\d+)",a,re.I):
                counts["figure_table_prefix_responses"]+=1
    checks["wire_checks"]=dict(counts)
    sheets(folder,source,paths["zh"],paths["en-zh"],live=live)
    write(folder/"pdf-checks.json",checks)


if __name__=="__main__":
    main()
