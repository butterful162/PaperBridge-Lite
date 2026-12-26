"""Version 3 PDF readback. Verify final documents independently of working xrefs."""
from contextlib import contextmanager
import json
from hashlib import sha256
from pathlib import Path
import re

import pymupdf as pdf

from diagnostics import read_json
from native_regions import occurrences
from preserve import matches_glyphs, reviewed_native_regions
from recovery import LIMIT, hash_file, scope_identity
from service import fingerprint

SCHEMA = 3
CJK = re.compile(r"[\u3400-\u9fff]")
VIEWS = ("mono", "left", "right")
BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]")


def require(ok, message):
    if not ok:
        raise ValueError(f"PDF readback: {message}")


def dual_geometry(source, sheet):
    return (abs(sheet.rect.width-2*source.rect.width) < .01
            and abs(sheet.rect.height-source.rect.height) < .01)


@contextmanager
def render_view(source, page, offset):
    """Move the render origin before Form rasterization, only on a private copy."""
    width, height = source.rect.width, source.rect.height
    if offset:
        # Never reset an existing crop displacement or reinterpret rotated axes.
        require(offset == width > 0 and dual_geometry(source, page)
                and page.rotation == 0 and page.cropbox == page.rect, "right viewport geometry")
    with pdf.open() as view:
        view.insert_pdf(page.parent, from_page=page.number, to_page=page.number,
                        links=False, annots=False)
        viewport = view[0]
        if offset:
            viewport.set_cropbox(pdf.Rect(width, 0, 2*width, height))
        yield viewport


def protected_pix(source, page, box, offset, pix):
    if not offset:
        return pix(page, box)
    with render_view(source, page, offset) as viewport:
        return pix(viewport, box)


def layout_inputs(folder, live):
    names = ["scope.json"]
    if live:
        names.extend(("translation-plan.json", "reviewed.json", "validated-wire.json"))
    for name in ("approved-plan.json", "collection.json","retained-units.json","choice.json"):
        if (folder/name).is_file():
            names.append(name)
    return {name: hash_file(folder/name) for name in names}


def protocol(folder, layout, finishing):
    version = layout.get("layout_receipt_schema")
    if version != SCHEMA:
        # Detect a stripped layout even if the finishing receipt was also replaced.
        require("readback_inputs" not in layout and finishing.get("schema") != SCHEMA,
                "layout protocol downgrade")
        for item in layout.get("files", {}).values():
            require(hash_file(Path(item["path"])) == item["sha256"], "PDF bytes differ from the approved result")
            with pdf.open(item["path"]) as doc:
                require(doc.metadata.get("producer") != "PaperBridge-Lite/3", "PDF protocol downgrade")
        return False
    require(type(version) is int and type(finishing.get("schema")) is int and
            finishing["schema"] == SCHEMA, "finishing version")
    require(layout.get("status") in ("REAL_LAYOUT_PRODUCED", "TEST_ONLY_LAYOUT_PRODUCED"),
            "layout status")
    live = (layout["status"] == "REAL_LAYOUT_PRODUCED" or "api_binding" in layout or
            (folder/"translation-plan.json").exists())
    require(layout.get("readback_inputs") == layout_inputs(folder, live), "sealed plan or scope changed")
    if live:
        frozen = "collection.json" if "api_binding" in layout else "approved-plan.json"
        require(frozen in layout["readback_inputs"], "missing frozen plan")
    if layout["status"] == "REAL_LAYOUT_PRODUCED":
        # Real CLI and API layouts are sealed by the supervisor. A loose test
        # directory cannot acquire export authority by changing the status.
        require((folder/"chain.json").is_file(), "real layout requires a sealed task")
    mapping = finishing.get("text_mapping")
    require(isinstance(mapping, dict) and set(mapping) == {"left", "mono_right"}, "mapping evidence")
    for side, proof in mapping.items():
        require(isinstance(proof, dict) and isinstance(proof.get("repairs"), list)
                and proof.get("unresolved") == [], f"{side} unresolved or missing mapping evidence")
    require(set(layout["files"]) == {"zh", "en-zh"}, "PDF pair")
    require(hash_file(Path(layout["source"])) == layout["source_sha256"], "source changed")
    for kind, item in layout["files"].items():
        path = Path(item["path"])
        require(path.resolve().parent == (folder/"pdf").resolve() and path.stat().st_size == item["bytes"]
                and hash_file(path) == item["sha256"], f"{kind} PDF changed")
    return True


def plan_for(folder, layout, scope, count):
    whole = scope["bibliography_only_pages"]
    require(isinstance(whole, list) and all(type(n) is int and 1 <= n <= count for n in whole)
            and len(set(whole)) == len(whole) and whole == layout["bibliography_bypass"], "whole-page scope")
    retained = [r["page"] for r in scope.get("retained_pages",[])]
    require(retained == layout.get("retained_pages",[]) and bool(retained or layout.get("retained_units")) == layout.get("partial_translation",False)
            and all(type(n) is int and 1 <= n <= count and n not in whole for n in retained)
            and retained == sorted(set(retained)), "retained page disclosure")
    whole = sorted(whole + retained)
    selected = [n for n in range(1, count+1) if n not in whole]
    require(layout["page_scope"] == ",".join(map(str, selected)), "selected page coverage")
    zones = []
    for key, entries in scope["regions"].items():
        n = int(key)
        require(str(n) == key and 1 <= n <= count and isinstance(entries, list), "region page")
        for item in entries:
            zone = {"page": n, "role": item["role"], "rect": item["rect"]}
            require(zone not in zones and not pdf.Rect(item["rect"]).is_empty, f"page {n} region")
            zones.append(zone)
    local = []
    captions = []
    for unit in [r for r in scope.get("region_protection", {}).get("regions", [])
                 if r.get("caption_boundary") or r.get("shared_scanline")] + reviewed_native_regions(scope):
        zone = {"page": unit["page"], "role": unit["role"], "rect": list(pdf.Rect(unit["rect"]))}
        if zone not in captions:
            captions.append(zone)
    if "translation-plan.json" in layout["readback_inputs"]:
        plan = read_json(folder/"translation-plan.json", LIMIT)
        reviewed = read_json(folder/"reviewed.json", LIMIT)
        originals=layout.get("retained_units",[])
        require(bool(originals)==("retained-units.json" in layout["readback_inputs"]),"retention receipt")
        if originals:
            receipt=folder/"retained-units.json"
            require(not layout.get("api_binding") and receipt.stat().st_size<=LIMIT
                    and originals==json.loads(receipt.read_bytes())
                    and originals==read_json(folder/"choice.json",LIMIT)["originals"],
                    "retained units changed")
            frozen=read_json(folder/"approved-plan.json",LIMIT)
            for u in originals:
                i=u["unit"]-1
                require(0<=i<len(frozen["keys"]) and u["key"]==frozen["keys"][i],"original identity")
                source=frozen["logical"][i]
                require(source not in reviewed and u["source_sha256"]==fingerprint(source),"original overlaps review")
                reviewed[source]=source
        require(scope["safety"]["status"] == plan["scope_status"] == "SCOPE_SAFE"
                and plan.get("retained_pages",[]) == retained
                and plan["selected_pages"] == layout["page_scope"]
                and plan["source_sha256"] == layout["source_sha256"]
                and plan["natural_language_units"] == len(reviewed), "translation plan")
        api = "api_binding" in layout
        frozen = read_json(folder/("collection.json" if api else "approved-plan.json"), LIMIT)
        identity = scope_identity(scope)
        # Recovery hashes page keys as integers before JSON serialization.
        identity["regions"] = {int(k): v for k, v in scope["regions"].items()}
        if "captions" in identity:
            require(all(str(int(k)) == k and 1 <= int(k) <= count for k in identity["captions"]),
                    "caption page")
            identity["captions"] = {int(k): v for k, v in identity["captions"].items()}
        require(frozen["layout_sha256" if api else "layout_plan"] == fingerprint(plan)
                and frozen["scope_sha256" if api else "scope"] == fingerprint(identity)
                and frozen["source_sha256"] == layout["source_sha256"]
                and len(frozen["logical"]) == len(reviewed)
                and set(frozen["logical"]) == set(reviewed), "frozen plan mismatch")
        audit = read_json(folder/"document-term-audit.json", LIMIT)
        untouched={u["unit"] for u in originals}
        if originals:
            require(audit["reviewed"]==len(reviewed)-len(originals) and
                    audit["original_units"]==sorted(untouched),"audit counted originals as reviewed")
        require(audit["candidate_sha256"] == fingerprint([(s,None if i in untouched else reviewed[s])
                    for i,s in enumerate(frozen["logical"],1)]),
                "reviewed candidates changed")
        for line in plan["local_lines"]:
            n = line["page"]
            require(type(n) is int and n in selected and line["source"] in reviewed, "local line")
            local.append({"page": n, "role": line["role"], "box": line["box"],
                          "target": reviewed[line["source"]]})
    return {"whole": whole, "selected": selected, "zones": zones, "local": local, "captions": captions}


def strict_text(text):
    # Preserve punctuation, unit case, signs and digit grouping across each view.
    return (re.sub(r"\s+", "", text), re.findall(r"\d+(?:\.\d+)*", text),
            [re.sub(r"\s+", "", line) for line in text.splitlines() if line.strip()])


def body(page, boxes, offset=0, width=None):
    clip = pdf.Rect(offset, 0, offset+(width or page.rect.width), page.rect.height)
    parts = []
    for x0, y0, x1, y1, word, *_ in page.get_text("words", clip=clip):
        center = pdf.Point((x0+x1)/2-offset, (y0+y1)/2)
        if not any(center in box for box in boxes):
            parts.append(word)
    return " ".join(parts)


def page_role(page, n, plan):
    if n in plan["whole"]:
        return "preserved", [], ""
    boxes = [pdf.Rect(z["rect"]) for z in plan["zones"] if z["page"] == n]
    local = [pdf.Rect(row["box"]) for row in plan["local"] if row["page"] == n]
    require(all(page.rect.contains(box) for box in boxes+local), f"page {n} scope outside page")
    text = body(page, boxes+local)
    if re.search(r"[a-zA-Z]{2,}", text):
        return "translate", boxes+local, text
    require(not re.search(r"[^\W\d_]", text), f"page {n} uncertain text scope")
    if local:
        return "local", boxes+local, text
    # Pure graphics or a page wholly covered by retained regions.
    return "no_body", boxes, text


def anomalies(page):
    raw = page.get_text()
    strict = page.get_text(flags=pdf.TEXTFLAGS_TEXT & ~pdf.TEXT_USE_CID_FOR_UNKNOWN_UNICODE)
    invalid = sorted({f"U+{ord(c):04X}" for c in BAD.findall(raw+strict)})
    unknown = sum(u == 0xfffd or (0 <= u < 32 and u not in (9, 10, 13))
                  for span in page.get_texttrace() for u, *_ in span["chars"])
    return {"invalid": invalid, "unknown": unknown}


@contextmanager
def reference(path, mapping, report):
    from pdf_text_mapping import repair_text_mapping

    with pdf.open(path) as original:
        if mapping is None:
            yield original
            return
        report["source_anomalies"] = [anomalies(page) for page in original]
        proof = repair_text_mapping(original)
        require(fingerprint(proof) == fingerprint(mapping["left"]), "source mapping evidence mismatch")
        if not proof["repairs"]:
            yield original
            return
        # Reopen to discard the engine's cached pre-repair text. Never save the source.
        with pdf.open(stream=original.tobytes(), filetype="pdf") as corrected:
            yield corrected


def font_key(name):
    # Subsetting can switch a PostScript name to its PDF display name.
    return re.sub("[- ]", "", name.split("+")[-1]).removesuffix("Regular")


def retained_glyphs(page, box, dx=0):
    return [((u, gid, font_key(font), *style), position)
            for (u, gid, font, *style), position in occurrences(page, box, dx=dx)]


def final_maps(doc, proofs):
    require(doc.metadata.get("producer") == "PaperBridge-Lite/3", "missing PDF version")
    streams = {}
    for side, proof in enumerate(proofs):
        for repair in proof["repairs"]:
            digest = repair["after_sha256"]
            require(repair["changes"], "empty repair")
            for change in repair["changes"]:
                require(change["uses"], "empty mapping uses")
                for use in change["uses"]:
                    n = use["page"]
                    require(type(n) is int and 1 <= n <= len(doc), "mapping page")
                    if n not in streams:
                        hashes = {}
                        for x, _, _, _, resource, *_ in doc[n-1].get_fonts(full=True):
                            if not x:
                                continue
                            kind, value = doc.xref_get_key(x, "ToUnicode")
                            if kind == "xref":
                                blob = doc.xref_stream(int(value.split()[0]))
                                hashes.setdefault(sha256(blob).hexdigest(), set()).add(resource)
                        streams[n] = hashes
                    require(streams[n].get(digest, set()).intersection(name for name, _ in use["resources"]),
                            f"page {n} repaired ToUnicode stream missing")
                    page = doc[n-1]
                    width = page.rect.width/len(proofs)
                    origins = {origin for span in page.get_texttrace()
                               if font_key(span["font"]) == font_key(use["font"])
                               for u, gid, origin, _ in span["chars"]
                               if side*width <= origin[0] < (side+1)*width
                               and u == int(change["unicode"], 16) and gid == change["gid"]}
                    require(len(origins) >= use["origins"] > 0, f"page {n} view {side} repaired glyph missing")
    return fingerprint(proofs)


def require_fraction_geometry(layout):
    """Recheck the files at export, including parents with older readback records."""
    from api_fraction import fraction_faults
    files = layout["files"]
    require(hash_file(Path(layout["source"]))==layout["source_sha256"], "fraction source changed")
    with (pdf.open(layout["source"]) as original, pdf.open(files["zh"]["path"]) as mono,
          pdf.open(files["en-zh"]["path"]) as dual):
        for n, pages in enumerate(zip(original,mono,dual,strict=True),1):
            faults = fraction_faults(*pages)
            require(not faults, f"page {n} indexed fraction geometry requires repair: {faults}")


def inspect(folder, layout, scope, mapping, report, original, mono, dual, pix, compare):
    from api_fraction import fraction_faults
    plan = plan_for(folder, layout, scope, len(original))
    report.update(schema=SCHEMA, plan=fingerprint(plan), result=hash_file(folder/"result.json"),
                  mono_maps=final_maps(mono, [mapping["mono_right"]]),
                  dual_maps=final_maps(dual, [mapping["left"], mapping["mono_right"]]))
    for n, (sp, zp, dp, row) in enumerate(zip(original, mono, dual, report["pages"], strict=True), 1):
        require(row["sheet_geometry"], f"page {n} geometry")
        # A faithful observation of a faulty layout is usable for native repair.
        # It is never sufficient for release, even if this diagnostic is removed.
        if faults := fraction_faults(sp,zp,dp):
            row["fraction_repair_required"] = faults
        width = sp.rect.width
        for label, page in (("mono", zp), ("dual", dp)):
            status = anomalies(page)
            require(status == {"invalid": [], "unknown": 0}, f"page {n} {label} text layer {status}")
            row[label+"_layer"] = status
        role, boxes, source_body = page_role(sp, n, plan)
        row["role"] = role
        views = {"mono": (zp, 0), "left": (dp, 0), "right": (dp, width)}
        if role == "translate":
            row["body"] = {"source": fingerprint(strict_text(source_body))}
            for side in ("mono", "right"):
                text = body(views[side][0], boxes, views[side][1], width)
                require(CJK.search(text) and CJK.findall(text) != CJK.findall(source_body),
                        f"page {n} {side} untranslated body")
                row["body"][side] = fingerprint(strict_text(text))
        areas = [("page", sp.rect)] + [(zone["role"], pdf.Rect(zone["rect"]))
                                       for zone in plan["zones"] if zone["page"] == n]
        row["areas"] = []
        for index, (label, box) in enumerate(areas):
            keep = index != 0 or role in ("preserved", "no_body")
            require(sp.rect.contains(box), f"page {n} region bounds")
            source = strict_text(sp.get_text(clip=box))
            translated = strict_text(zp.get_text(clip=box))
            evidence = {"role": label, "rect": list(box), "text": {}, "pixels": {}, "glyphs": {}}
            baseline = pix(sp, box)
            for side, (page, dx) in views.items():
                region = box + pdf.Rect(dx, 0, dx, 0)
                actual = strict_text(page.get_text(clip=region))
                expected = source if keep or side == "left" else translated
                require(actual == expected, f"page {n} {label} {side} semantic text mismatch")
                evidence["text"][side] = fingerprint(actual)
                if keep or side == "left":
                    delta = compare(baseline, protected_pix(sp, page, box, dx, pix))
                    require(delta.get("shape_equal") and delta["delta_gt_16"] == 0,
                            f"page {n} {label} {side} pixels {delta}")
                    evidence["pixels"][side] = delta
                    if index == 0 and keep:
                        reference_glyphs = retained_glyphs(sp, box)
                        actual_glyphs = retained_glyphs(page, box, dx)
                        require(matches_glyphs(reference_glyphs, actual_glyphs),
                                f"page {n} {side} preserved glyphs")
                        evidence["glyphs"][side] = len(reference_glyphs)
            row["areas"].append(evidence)
    for line in plan["local"]:
        n = line["page"]
        box = pdf.Rect(line["box"])
        width = original[n-1].rect.width
        for side, page, dx in (("mono", mono[n-1], 0), ("right", dual[n-1], width)):
            actual = page.get_text(clip=box+pdf.Rect(dx, 0, dx, 0))
            # Local titles/captions may wrap at a new line in the laid-out PDF.
            require(strict_text(actual)[:2] == strict_text(line["target"])[:2], f"page {n} {side} local text")


def pixels_ok(value):
    return (isinstance(value, dict) and value.get("shape_equal") is True
            and type(value.get("pixels")) is int and value["pixels"] > 0
            and type(value.get("delta_gt_16")) is int and value["delta_gt_16"] == 0)


def verify_report(folder, layout, checks, mapping):
    """Reconstruct coverage from the frozen scope, never from a reported count."""
    if "native_parent" in layout.get("api_binding",{}):
        report = checks["native_inline_math"]
        receipt = read_json(folder/"native-inline-math.json",LIMIT)
        require(report["scales"]==[1,2,3] and report["exact_pages"]==len(checks["pages"]),
                "native fraction coverage")
        by_page = {row["page"]:row for row in report["repairs"]}
        require(len(by_page)==len(report["repairs"])==len(receipt["proofs"]), "native fraction count")
        for item,proof in zip(receipt["binding"]["repairs"],receipt["proofs"],strict=True):
            row = by_page[item["page"]]
            require(row["unit"]==item["unit"] and proof["isolation"]["pixel_checks_exact"] is True
                    and row["mono"]==row["dual"] and row["mono"]["placed"]==proof["placed"]
                    and proof["placed"]["pixel_deltas_1_2_3"]==row["mono"]["exterior_1_2_3"]==[0,0,0],
                    "native fraction evidence")
    scope = read_json(folder/"scope.json", LIMIT)
    # Classify the same verified source glyphs as inspect(), without rewriting checks.
    with reference(layout["source"], mapping, {}) as src:
        count = len(src)
        plan = plan_for(folder, layout, scope, count)
        require(checks.get("schema") == SCHEMA and checks.get("plan") == fingerprint(plan)
                and checks.get("result") == hash_file(folder/"result.json")
                and checks.get("mono_maps") == fingerprint([mapping["mono_right"]])
                and checks.get("dual_maps") == fingerprint([mapping["left"], mapping["mono_right"]]),
                "incomplete or stale v3 evidence")
        require(len(checks.get("source_anomalies", [])) == count
                and len(checks.get("pages", [])) == count, "page coverage")
        for n, (page, row) in enumerate(zip(src, checks["pages"], strict=True), 1):
            role, _, _ = page_role(page, n, plan)
            require(type(row.get("page")) is int and row["page"] == n and row.get("role") == role
                    and row.get("mono_layer") == row.get("dual_layer") == {"invalid": [], "unknown": 0},
                    f"page {n} role or text layer")
            if role == "translate":
                body_hashes = row.get("body", {})
                require(set(body_hashes) == {"source", "mono", "right"}
                        and body_hashes["source"] != body_hashes["mono"] == body_hashes["right"]
                        and row["zh_characters"] > 0 and row["dual_right_zh_characters"] > 0
                        and row["mono_text_matches_original"] is False, f"page {n} untranslated")
            if role == "preserved":
                require(pixels_ok(row.get("preserved_page_pixels")), f"page {n} preserved pixels")
            expected = [("page", list(page.rect))] + [(z["role"], z["rect"])
                                                       for z in plan["zones"] if z["page"] == n]
            require(len(row.get("areas", [])) == len(expected), f"page {n} area coverage")
            for i, ((label, box), area) in enumerate(zip(expected, row["areas"], strict=True)):
                keep = i != 0 or role in ("preserved", "no_body")
                values, pixels = area["text"], area["pixels"]
                if i == 0 and keep:
                    require(area.get("glyphs") == dict.fromkeys(VIEWS, len(occurrences(page, page.rect))),
                            f"page {n} glyph evidence")
                require((area["role"], area["rect"]) == (label, box)
                        and set(values) == set(VIEWS) and values["mono"] == values["right"]
                        and all(re.fullmatch("[a-f0-9]{64}", v) for v in values.values())
                        and (not keep or values["left"] == values["mono"])
                        and set(pixels) == (set(VIEWS) if keep else {"left"})
                        and all(pixels_ok(v) for v in pixels.values()), f"page {n} {label} evidence")
    zones = checks.get("actual_protected_regions", [])
    require([{k: z[k] for k in ("page", "rect", "role")} for z in checks.get("caption_boundaries", [])]
            == plan["captions"], "caption coverage")
    for z in checks.get("caption_boundaries", []):
        for side in ("mono", "dual"):
            deltas = z[side]["maximum_delta_1_2_3"]
            require(len(deltas) == 3 and max(deltas) <= 2 and
                    ("shared_scanline" not in z or not any(deltas[1:])), "caption pixels")
    require([{k: z[k] for k in ("page", "rect", "role")} for z in zones] == plan["zones"],
            "region coverage")
    require([(r["page"], r["role"], r["reviewed_text"]) for r in checks.get("local_lines", [])] ==
            [(r["page"], r["role"], r["target"]) for r in plan["local"]], "local line coverage")
    require(("translation-plan.json" not in layout["readback_inputs"] or "local_lines" in checks)
            and all(set(v.get("skips", {})) == sides and type(v.get("verified")) is int
                    for k, sides in (("zh", {"mono"}), ("en-zh", {"left", "right"}))
                    for v in [checks.get("links", {}).get(k, {})])
            and set(checks.get("links", {})) == {"zh", "en-zh"} and "caption_boundaries" in checks
            and "wire_checks" in checks and "actual_protected_regions" in checks, "missing independent evidence")
