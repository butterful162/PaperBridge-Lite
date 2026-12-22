"""Inspect the actual PDFs and build compact Poppler contact sheets."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

import pymupdf as pdf
import numpy as np
from PIL import Image, ImageDraw

import pdf_readback
from delivery import validate_document_term_audit, validate_finishing_receipt
from run import sha, write
from native_regions import occurrences
from paperbridge.daily.resources import DEFAULT, MODE_ENV
from paperbridge.link_restoration import skip_counts, verify_restored
from preserve import delta, matches_glyphs, reviewed_native_regions
from setup_local import discover_poppler
from service import normalized, validate


CJK = re.compile(r"[\u3400-\u9fff]")


def pix(page, box, offset=0, *, scale=2):
    result = page.get_pixmap(matrix=pdf.Matrix(scale,0,0,scale,-scale*offset,0),
                             clip=box, alpha=False, annots=False)
    return np.frombuffer(result.samples, np.uint8).reshape(result.height, result.width, 3)


def compare(a, b):
    if a.shape != b.shape:
        return {"shape_equal": False}
    delta = np.max(np.abs(a.astype(np.int16)-b), axis=-1)
    return {"shape_equal": True, "pixels": int(delta.size),
            "changed": int(np.count_nonzero(delta)), "delta_gt_16": int((delta > 16).sum())}


def read_caption_boundaries(original, mono, dual, plan):
    """Reopen the final formats and independently check every precision-isolated native region."""
    proof = []
    precise = []
    seen = set()
    candidates = [entry for entry in plan.get("region_protection", {}).get("regions", ())
                  if entry.get("caption_boundary") or entry.get("shared_scanline")] + reviewed_native_regions(plan)
    for entry in candidates:
        key = (entry["page"], entry["role"], tuple(pdf.Rect(entry["rect"])))
        if key not in seen:
            seen.add(key)
            precise.append(entry)
    for entry in precise:
        n = entry["page"]
        source = original[n-1]
        box = pdf.Rect(entry["rect"])
        shared = entry.get("shared_scanline")
        shared_edge = (
            shared.get("edge")
            if isinstance(shared, dict)
            and shared.get("edge") in ("top", "bottom")
            and entry.get("recombined_page_1x_max_delta") == 0
            and entry.get("caption_boundary")
            and ((shared["edge"] == "top" and box.y0 != int(box.y0))
                 or (shared["edge"] == "bottom" and box.y1 != int(box.y1)))
            else None
        )
        reference = occurrences(source, box, normalize_fonts=True)
        source_text = normalized(source.get_text(clip=box))
        result = {"page": n, "role": entry["role"], "rect": list(box)}
        for name, page, offset in (("mono", mono[n-1], 0), ("dual", dual[n-1], source.rect.width)):
            region = box + pdf.Rect(offset, 0, offset, 0)
            # Shift the rendering origin with a view of the actual right half.
            # A device-space offset can change antialiasing after Form nesting.
            with pdf.open() as view:
                view.insert_pdf(page.parent, from_page=page.number, to_page=page.number,
                                links=False, annots=False)
                viewport = view[0]
                if offset:
                    viewport.set_cropbox(pdf.Rect(offset, 0, offset+source.rect.width, source.rect.height))
                pixels = []
                for scale in (1, 2, 3):
                    expected = pix(source, box, scale=scale)
                    actual = pix(viewport, box, scale=scale)
                    if shared_edge and scale == 1:
                        sl = slice(1, None) if shared_edge == "top" else slice(None, -1)
                        expected, actual = expected[sl], actual[sl]
                    pixels.append(delta(expected, actual))
            if (max(pixels) > 2
                    or (shared_edge and any(pixels[1:]))
                    or normalized(page.get_text(clip=region)) != source_text
                    or not matches_glyphs(reference, occurrences(page, box, dx=offset, normalize_fonts=True))):
                raise ValueError(f"Page {n} {entry['role']} changed after caption-boundary restoration ({name})")
            result[name] = {"maximum_delta_1_2_3": pixels, "glyph_count": len(reference)}
        if shared_edge:
            result["shared_scanline"] = {
                "edge": shared_edge,
                "pre_layout_recombined_1x_max_delta": 0,
                "post_layout_verified_independently": True,
            }
        proof.append(result)
    return proof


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


def poppler(executable, path, index, dpi, scratch):
    prefix = scratch / "raster"
    subprocess.run([str(executable), "-f", str(index), "-l", str(index), "-r", str(dpi),
                    "-singlefile", "-png", str(path), str(prefix)],
                   check=True, capture_output=True, timeout=25,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    with Image.open(prefix.with_suffix(".png")) as image:
        return image.convert("RGB")


def sheets(folder, original, mono, dual, *, live=False):
    executable = discover_poppler().path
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
                poppler(executable, mono, number, 72, temporary)
                image = poppler(executable, dual, number, 72, temporary)
                image.thumbnail((480, 314))
                x, y = (i % 3)*500+8, (i // 3)*342+18
                draw.text((x, y-14), f"{title} {number} | English / {caption}", fill="black")
                sheet.paste(image, (x,y))
            sheet.save(folder/f"dual-pages-{start:02d}-{end:02d}.jpg", quality=91)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path)
    parser.add_argument("--review-checks", type=Path, help=argparse.SUPPRESS)
    args=parser.parse_args()
    folder=args.folder.resolve()
    data=json.loads((folder/"result.json").read_text(encoding="utf-8"))
    mode = os.environ.get(MODE_ENV, DEFAULT.name)
    if data.get("resource_mode", DEFAULT.name) != mode:
        raise ValueError("Readback resource mode disagrees with the layout")
    plan=json.loads((folder/"scope.json").read_text(encoding="utf-8")) if (folder/"scope.json").is_file() else {}
    live=data["status"]=="REAL_LAYOUT_PRODUCED"
    source=Path(data["source"])
    paths={k:Path(v["path"]) for k,v in data["files"].items()}
    source_hash=sha(source)
    if source_hash!=data["source_sha256"] or any(sha(p)!=data["files"][k]["sha256"]
                                               for k,p in paths.items()):
        raise ValueError("PDF file identity changed")
    checks={"front_matter":plan.get("front_matter"), "resource_mode": mode}
    finishing = validate_finishing_receipt(folder, data)
    wrap_repairs = finishing["repairs"]
    wrap_skipped = finishing["skipped"]
    for item in wrap_skipped:
        print(
            f"IDENTIFIER_WRAP_SKIPPED page={item['page']} "
            f"identifiers={','.join(item['identifiers'])} reason={item['reason']}",
            file=sys.stderr,
        )
    checks["identifier_wrap"] = {
        "status": "SKIPPED_REVIEW_REQUIRED" if wrap_skipped else "CLEAN",
        "repairs": wrap_repairs,
        "skipped": wrap_skipped,
    }
    checks["document_term_audit"] = validate_document_term_audit(folder, data)
    regions = {int(n):[tuple(item["rect"]) for item in entries]
               for n,entries in plan.get("regions",{}).items()}
    bibliography = {int(n):[tuple(item["rect"]) for item in entries if item["role"]=="bibliography"]
                    for n,entries in plan.get("regions",{}).items()}
    checks["links"] = {}
    for name,sides in (("zh",("mono",)), ("en-zh",("left","right"))):
        proof = verify_restored(source,paths[name],regions,data["bibliography_bypass"],sides,bibliography)
        checks["links"][name] = {
            "verified":len(proof["matches"]),
            "skips":{side:skip_counts(proof["skipped"],side) for side in sides},
        }
    mapping = finishing.get("mapping")
    with pdf_readback.reference(source, mapping, checks) as original, pdf.open(paths["zh"]) as zh, pdf.open(paths["en-zh"]) as dual:
        checks["pages"]=scopes(original,zh,dual,data["bibliography_bypass"])
        if mapping is not None:
            pdf_readback.inspect(folder, data, plan, mapping, checks, original, zh, dual, pix, compare)
        checks["caption_boundaries"] = read_caption_boundaries(original, zh, dual, plan)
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
                    "dual_pixels":compare(pix(a,box),pdf_readback.protected_pix(a,c,box,w,pix)),
                    "mono_text_matches":normalized(a.get_text(clip=box))==normalized(b.get_text(clip=box)),
                    "dual_text_matches":normalized(b.get_text(clip=box))==normalized(c.get_text(clip=right)),
                })
        if live or (mapping is not None and "translation-plan.json" in data["readback_inputs"]):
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
    if mapping is not None:
        pdf_readback.verify_report(folder, data, checks, mapping)
    sheets(folder,source,paths["zh"],paths["en-zh"],live=live)
    write(folder/"pdf-checks.json",checks)
    if args.review_checks is not None:
        with args.review_checks.open("x", encoding="utf-8") as stream:
            json.dump(checks, stream, ensure_ascii=False)


if __name__=="__main__":
    main()
