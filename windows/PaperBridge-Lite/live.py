"""Source-bound preparation for the real translation and PDF pass."""
from contextlib import closing
from dataclasses import dataclass
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

import pymupdf as pdf
from pypdf import PdfReader

from preserve import safely_isolate, removed, replace_page, paint, occurrences, padded, matches_glyphs, outside, delta
from adapter import Config
from service import MARKERS, cache_key, contact_only, fingerprint, formula_pairs, spacing_safe, validate


@dataclass
class Line:
    role: str
    page: int
    box: pdf.Rect
    source: str
    fontsize: float
    rows: int = 1
    literals: tuple = ()


def lines(page):
    for block in page.get_text("dict")["blocks"]:
        for row in block.get("lines", []):
            if row["dir"] == (1.0, 0.0) and row["spans"]:
                yield row["spans"], pdf.Rect(row["bbox"])


def text_of(spans):
    return " ".join(unicodedata.normalize("NFKC", "".join(s["text"] for s in spans)).split())


def isolate_line(source, page, bounds, reader, *, retain=False, staged=None):
    for box in (pdf.Rect(padded(bounds, 1).irect), pdf.Rect(bounds.irect),
                pdf.Rect(round(bounds.x0), int(bounds.y0)-1, int(bounds.x1)+2, int(bounds.y1)+2)):
        if retain:
            carrier, replacement, _ = safely_isolate(source, page, box, [], reader, staged=staged)
            if carrier:
                return box, carrier, replacement
        else:
            cut = removed(staged if staged is not None else page, box)
            if cut:
                return box, None, cut
    raise ValueError(f"Cannot separate the complete source line on page {page.number+1}")


def cover_page(original, working, reader, plans):
    first = original[0]
    top = sorted(((spans, box) for spans, box in lines(first)
                  if box.y0 < .45 * first.rect.height), key=lambda row: row[1].y0)
    abstract = [box for spans, box in top if re.match(r"^abstract\b", text_of(spans), re.I)]
    if len(abstract) != 1:
        raise ValueError("Title and byline boundaries are ambiguous")
    above = [(spans, box) for spans, box in top if box.y1 <= abstract[0].y0]
    centered = [(spans, box) for spans, box in above
                if abs(box.x0 + box.x1 - first.rect.width) < .10*first.rect.width]
    if not centered:
        raise ValueError("No centered title above the abstract")
    largest = max(max(s["size"] for s in spans) for spans, _ in centered)
    title_rows = [(spans, box) for spans, box in centered
                  if max(s["size"] for s in spans) >= .90*largest]
    if any(not .75*largest <= b[0]["origin"][1]-a[0]["origin"][1] <= 2*largest
           for (a, _), (b, _) in zip(title_rows, title_rows[1:])):
        raise ValueError("Large cover lines do not form a single title")
    text = " ".join(text_of(spans) for spans, _ in title_rows)
    bounds = pdf.Rect(title_rows[0][1])
    for _, row in title_rows[1:]:
        bounds |= row
    byline = [box for _, box in above if box.y0 > bounds.y1]
    if (not byline or len(text.split()) < 2
            or any(box.intersects(bounds) for _, box in above
                   if all(box != title_box for _, title_box in title_rows))):
        raise ValueError("Title and publication metadata cannot be separated")
    authors = pdf.Rect(byline[0])
    for box in byline[1:]:
        authors |= box
    box, _, cut = isolate_line(original, first, bounds, reader, staged=working[0])
    with pdf.open(stream=cut, filetype="pdf") as staged:
        authors_box, carrier, cut = isolate_line(original, first, authors, reader, retain=True, staged=staged[0])
    if box.intersects(authors_box) or any(r.intersects(box) or r.intersects(authors_box)
                                         for _, r, _ in plans.get(1, ())):
        raise ValueError("Cover regions overlap")
    for region in (box, authors_box):
        if working[0].get_text(clip=region).strip() != first.get_text(clip=region).strip():
            raise ValueError("Cover text changed before isolation")
    # Commit both changes only after the title and the entire byline pass.
    replace_page(working, 0, cut)
    plans.setdefault(1, []).append(("authors", authors_box, carrier))
    return Line("title", 1, box, text, largest, len(title_rows))


def prepare_lines(source_path, working_path, target, plans, front_receipt=None, *, caption_bindings=(), caption_evidence=None, retained=()):
    """Optionally isolate a cover title, byline and source-credit URLs."""
    reader = PdfReader(source_path)
    replacements = []
    with pdf.open(source_path) as original, pdf.open(working_path) as working:
        try:
            if 1 in retained:
                raise ValueError("Cover page retained in original language")
            title = cover_page(original, working, reader, plans)
        except ValueError as reason:
            if front_receipt is not None:
                front_receipt.update(mode="upstream_default", reason=str(reason),
                                     requires_cover_review=True)
        else:
            replacements.append(title)
            if front_receipt is not None:
                front_receipt.update(mode="isolated_title_and_byline", title_rows=title.rows)
        for page in original:
            if page.number+1 in retained:
                continue
            for spans, _ in lines(page):
                # A leading superscript is supplied by the PDF and stays in place.
                if (spans[0]["text"].strip().isdigit()
                        and spans[0]["size"] < .8*max(s["size"] for s in spans)):
                    spans = spans[1:]
                if not spans or not re.fullmatch(
                        r"(?i)(?:base\s+)?(?:picture|photo|image)\s+credit:\s+https?://\S+",
                        text_of(spans)):
                    continue
                ink = [s for s in spans if s["text"].strip()]
                if not ink:
                    continue
                bounds = pdf.Rect(ink[0]["bbox"])
                for span in ink[1:]:
                    bounds |= pdf.Rect(span["bbox"])
                box, _, cut = isolate_line(original, page, bounds, reader, staged=working[page.number])
                if any(box.intersects(old) for _, old, _ in plans.get(page.number+1, [])):
                    raise ValueError("A credit line intersects an already protected region")
                replace_page(working, page.number, cut)
                replacements.append(Line("credit", page.number+1, box, text_of(spans),
                                         max(s["size"] for s in ink)))
        for item in caption_bindings:
            line, proof = prepare_bound_caption(original,working,plans,item)
            replacements.append(line)
            if caption_evidence is not None:
                caption_evidence.append(proof)
        working.save(target, garbage=4, deflate=True)
    return replacements


def prepare_bound_caption(original, working, plans, item):
    """Place a complete native caption in the existing local text-line layout path."""
    n = item["page"]
    if n>len(original):
        raise ValueError("Reviewed caption page is outside the original")
    source, staged = original[n-1],working[n-1]
    box = pdf.Rect(item["rect"])
    text = "".join(item["wire"])
    matching = [(spans,bounds) for spans,bounds in lines(source) if box.contains(bounds)
                and "".join(s["text"] for s in spans)==text]
    tables = [r for role,r,_ in plans.get(n,()) if role=="table"
              and 0<box.y0-r.y1<=24 and (r & pdf.Rect(box.x0,r.y0,box.x1,r.y1)).width>=.75*r.width]
    glyphs = occurrences(source,box)
    trace = "".join(chr(key[0]) for key,_ in glyphs)
    native = source.get_text(clip=box)
    if (source.rotation or source.rect!=staged.rect or not source.rect.contains(box)
            or len(matching)!=1 or len(tables)!=1 or not re.match(r"^Table\s+(?:\d+|[A-Z])\.",text)
            or text!=native.rstrip("\n") or sha256(native.encode()).hexdigest()!=item["text_sha256"]
            or native!=staged.get_text(clip=box) or not matches_glyphs(glyphs,occurrences(staged,box))
            or any(box.intersects(other) for _,other,_ in plans.get(n,()))
            or any(box.intersects(pdf.Rect(bounds)) for kind,bounds in source.get_bboxlog() if not kind.endswith("-text"))
            or "".join(trace.split())!="".join(text.split())
            or any(literal not in text for literal in item["literals"])):
        raise ValueError("Reviewed caption lacks an exact, separate native source line")
    offsets = []
    visible = [values for key,values in glyphs if not chr(key[0]).isspace()]
    start = 0
    for fragment in item["wire"]:
        stop = start+len("".join(fragment.split()))
        piece = visible[start:stop]
        if not piece or any(a[0]>=b[0] for a,b in zip(piece,piece[1:])):
            raise ValueError("Reviewed caption fragments are not in native reading order")
        offsets.append({"glyph_start":start,"glyph_end":stop,"first_x":piece[0][0],"last_x":piece[-1][0]})
        start = stop
    if any(a["last_x"]>=b["first_x"] for a,b in zip(offsets,offsets[1:])):
        raise ValueError("Reviewed caption fragments cross native reading order")
    cut = removed(staged,box)
    if cut is None:
        raise ValueError("Reviewed caption could not be separated from the table")
    with pdf.open(stream=cut,filetype="pdf") as cleared:
        if any(delta(outside(staged,box,scale=s),outside(cleared[0],box,scale=s)) for s in (1,2,3)):
            raise ValueError("Clearing the reviewed caption changed neighboring paint")
    replace_page(working,n-1,cut)
    fontsize = max(span["size"] for span in matching[0][0])
    return (Line("table_caption",n,box,text,fontsize,literals=tuple(item["literals"])),
            {**item,"source_text":text,"fragment_locations":offsets,"table_rect":list(tables[0])})


def _prose_runs(page):
    """Only horizontal prose with consistent, geometric (not literal) word gaps."""
    flags = pdf.TEXTFLAGS_RAWDICT & ~pdf.TEXT_PRESERVE_IMAGES
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        for line in block.get("lines", ()):
            if line["dir"] != (1, 0):
                continue
            for span in line["spans"]:
                chars = span["chars"]
                text = "".join(c["c"] for c in chars).strip()
                if (span["flags"] & (pdf.TEXT_FONT_SUPERSCRIPT | pdf.TEXT_FONT_ITALIC
                                     | pdf.TEXT_FONT_MONOSPACED | pdf.TEXT_FONT_BOLD) or len(text) < 20
                        or not re.fullmatch(r"[A-Za-z0-9 (),.%-]+", text)
                        or re.search(r"[a-z][A-Z]|[A-Z]{2}|  |[a-z]-[a-z]|[a-z]\(", text)
                        or len(re.findall(r"\b[A-Z]?[a-z]{2,}\b", text)) < 3):
                    continue
                spaces = [c for c in chars[1:-1] if c["c"] == " "]
                if len(spaces) < 3 or not all(c.get("synthetic") for c in spaces):
                    continue
                gaps = [c["bbox"][2] - c["bbox"][0] for c in spaces]
                if (.18 * span["size"] <= min(gaps) and max(gaps) <= .45 * span["size"]
                        and max(gaps) - min(gaps) <= .05 * span["size"]):
                    yield text, tuple(c["bbox"] for c in chars), span["bbox"]


def bind_prose_gaps(source, working, regions, units):
    """Keep the exact wire keys. Repair only uniquely located, intact prose runs."""
    from candidate_layout import spans

    if not regions or not units:
        return {}, []
    native = {}
    with pdf.open(source) as original, pdf.open(working) as staged:
        for n, entries in regions.items():
            if not any(r["role"] in ("figure", "table") for r in entries):
                continue
            current = {}
            for text, boxes, _ in _prose_runs(staged[int(n)-1]):
                current[text] = boxes if text not in current else None
            for text, boxes, rect in _prose_runs(original[int(n)-1]):
                key = text.replace(" ", "")
                if key in native or not current.get(text):
                    native[key] = None
                    continue
                other = current[text]
                same = len(boxes) == len(other) and all(abs(x-y) <= .001
                    for a, b in zip(boxes, other) for x, y in zip(a, b))
                native[key] = (int(n), text, list(rect)) if same else None

    edits = {}
    corpus = "\n".join(s.replace(" ", "") for s in units)
    for unit in units:
        if re.match(r"(?i)^(?:fig(?:ure)?\.?|table|algorithm)\s*\d", unit):
            continue
        protected = [(i, j) for i, j, _ in spans(unit, MARKERS.pattern) if unit[i:j] != "%"]
        compact = unit.replace(" ", "")
        offsets = [i for i, c in enumerate(unit) if c != " "]
        for key, row in native.items():
            if not row or key not in compact:
                continue
            pos = compact.index(key)
            if compact.find(key, pos+1) != -1 or corpus.count(key) != 1:
                continue
            start, end = offsets[pos], offsets[pos+len(key)-1]+1
            page, text, rect = row
            raw = unit[start:end]
            if (raw == text or (start and unit[start-1].isalnum())
                    or (end < len(unit) and unit[end].isalnum())
                    or any(start < j and end > i for i, j in protected)
                    or not re.fullmatch(" ?".join(map(re.escape, text.split(" "))), raw)):
                continue
            edits.setdefault(unit, []).append((start, end, text, page, rect))

    mapping, proof = {}, []
    for unit, changes in edits.items():
        fixed = unit
        limit = len(unit)
        for start, end, text, page, rect in sorted(changes, reverse=True):
            if end > limit:
                break
            fixed = fixed[:start] + text + fixed[end:]
            limit = start
        else:
            if not spacing_safe(unit, fixed):
                continue
            mapping[unit] = fixed
            proof.extend({"wire": fingerprint(unit), "start": i, "end": j, "text": t, "page": n, "rect": r}
                         for i, j, t, n, r in changes)
    if len(set(mapping.values())) != len(mapping) or set(mapping.values()).intersection(units):
        raise ValueError("Prose gap repair would merge source units")
    return mapping, proof


def original_units(wire,plan):
    local = [row["source"] for row in plan["local_lines"]] + [row["logical"] for row in plan["joined"]]
    excluded = set(reduce_layout_units(wire)) | {s for row in plan["joined"] for s in row["wire"]}
    return list(dict.fromkeys(local + [s for s in wire if s not in excluded]))


def wire_formula_pairs(folder, source, binding, reviewed, supplied):
    """Replay approved prose edits by unit, never by whitespace-insensitive lookup."""
    from diagnostics import read_json
    from recovery import LIMIT, hash_file

    approved = formula_pairs(binding, reviewed)
    if not approved:
        return approved
    plan = read_json(folder/"translation-plan.json", LIMIT)
    allowed = {(s, t) for s, t in approved if supplied.get(s) == t}
    if not plan.get("prose_gaps"):
        return frozenset(allowed)
    frozen = read_json(folder/"collection.json", LIMIT)
    wire = frozen["wire"]
    if (plan["scope_status"] != "SCOPE_SAFE" or fingerprint(plan) != frozen["layout_sha256"]
            or not (hash_file(source) == plan["source_sha256"] == frozen["source_sha256"])
            or list(reviewed) != frozen["logical"] or len(set(wire)) != len(wire)
            or set(wire) != set(supplied)):
        raise ValueError("Formula spacing plan mismatch")
    local = [row["source"] for row in plan["local_lines"]] + [row["logical"] for row in plan["joined"]]
    original = original_units(wire,plan)
    with pdf.open(source) as doc:
        for raw, fixed in zip(original, frozen["logical"], strict=True):
            target = reviewed[fixed]
            if raw == fixed or (fixed, target) not in approved:
                continue
            rows = [row for row in plan["prose_gaps"] if row["wire"] == fingerprint(raw)]
            if (not rows or raw in local or raw in reviewed or fixed in supplied
                    or supplied.get(raw) != target or not spacing_safe(raw, fixed)):
                raise ValueError("Formula spacing unit mismatch")
            restored, limit = raw, len(raw)
            for row in sorted(rows, key=lambda item: -item["start"]):
                i, j, text, n = row["start"], row["end"], row["text"], row["page"]
                if (not 0 <= i < j <= limit or str(n) not in plan["selected_pages"].split(",")
                        or raw[i:j] == text or not re.fullmatch(" ?".join(map(re.escape, text.split(" "))), raw[i:j])
                        or not any(t == text and list(box) == row["rect"] for t, _, box in _prose_runs(doc[n-1]))):
                    raise ValueError("Invalid formula spacing source proof")
                restored, limit = restored[:i] + text + restored[j:], i
            if restored != fixed:
                raise ValueError("Incomplete formula spacing proof")
            validate(raw, target, formula=binding["formula_policy"])
            allowed.add((raw, target))
    return frozenset(allowed)


def bind_splits(source, specification, inputs):
    """Verify a task's exceptional wire split against one actual source line."""
    if not specification:
        return {}
    observed = set(inputs)
    joined = {}
    with pdf.open(source) as doc:
        all_lines = [text_of(spans) for page in doc for spans, _ in lines(page)]
    for row in specification:
        first, tail = row["wire"]
        left, right = row["normalized_slots"]
        if all_lines.count(row["source_line"]) != 1:
            raise ValueError("Fragment repair does not identify a unique complete source line")
        if first not in observed or tail not in observed or first == tail:
            raise ValueError("The previously observed fragment split changed")
        markers = MARKERS.markers(left)
        source_pattern = re.escape(left + " " + right)
        for marker in markers:
            source_pattern = source_pattern.replace(re.escape(marker), r"\S+", 1)
        if not re.fullmatch(source_pattern, row["source_line"]):
            raise ValueError("The repaired text does not match the complete source line")
        if MARKERS.markers(first) != markers or MARKERS.markers(tail) != MARKERS.markers(right):
            raise ValueError("Fragment repair would change original formula slots")
        joined[(first, tail)] = left + " {paperbridge_join} " + right
    return joined


def make_batches(units, max_chars=7200, max_units=24):
    batch, chars = [], 0
    for unit in units:
        if batch and (chars+len(unit)>max_chars or len(batch)>=max_units):
            yield batch
            batch, chars = [], 0
        batch.append(unit)
        chars += len(unit)
    if batch:
        yield batch


def resume_candidates(source, work, specification, logical, policy):
    """Rebind completed model results and documented local repairs without invoking a backend."""
    name = specification["prior_run"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", name):
        raise ValueError("Invalid prior run identity")
    prior = (work / name).resolve(strict=True)
    if prior.parent != work.resolve():
        raise ValueError("Continuation must use an isolated Lite task")
    receipt = json.loads((prior/"run-receipt.json").read_text(encoding="utf-8"))
    if receipt["error"] or receipt["exit_code"] != 1 or receipt["remaining_at_job_close"]:
        raise ValueError("Prior task did not finish cleanly at candidate rejection")
    snapshots = []
    for artifact in ("reviewed.json", "rejected.json"):
        path = prior/artifact
        with path.open("rb") as stream:
            identity = file_digest(stream, "sha256").hexdigest()
        if identity != specification["prior_sha256"][artifact]:
            raise ValueError("Prior candidate snapshot identity changed")
        snapshots.append(json.loads(path.read_text(encoding="utf-8")))
    accepted, rejected = snapshots
    if not rejected or set(accepted) & set(rejected):
        raise ValueError("Inconsistent prior candidate snapshot")
    wanted = set(logical)
    repairs = specification["local_repairs"]
    if specification.get("scope_reconciled"):
        from diagnostics import optional_record

        previous_usage = optional_record(prior/"translation-usage.json")
        previous_backend = previous_usage.get("backend")
        if ((prior/"chain.json").is_file()
                or isinstance(previous_backend,str) and previous_backend.startswith("siwc-")):
            raise ValueError("The legacy scope-reconciled cache does not support SIWC tasks")
        if specification["plan_fingerprint"] != fingerprint(sorted(wanted)):
            raise ValueError("The zero-model translation plan changed")
        plan = json.loads((prior/"translation-plan.json").read_text(encoding="utf-8"))
        with source.open("rb") as stream:
            current_sha = file_digest(stream, "sha256").hexdigest()
        if current_sha != specification["source_sha256"] or (
                plan.get("title") is not None and plan.get("source_sha256") != current_sha):
            raise ValueError("Cannot bind the previous cache context to the current source")
        context = [{"role": "user", "content": ("Paper title for context: " + plan["title"] if plan.get("title")
                                               else "Source document SHA-256: " + current_sha)}]
        config = Config(model_alias="paperbridge-lite")
        database = work.parent/"cache/live.sqlite3"
        # Require the persisted reviewed row, keyed by the previous context, to
        # agree exactly with the hashed task snapshot. Never write to this DB.
        with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            for unit in wanted & accepted.keys():
                key = cache_key(unit, context, policy, config)
                if db.execute("SELECT target FROM reviewed WHERE key=?", (key,)).fetchone() != (accepted[unit],):
                    raise ValueError("A historical candidate has no same-context cache witness")
        if not set(repairs) <= wanted or not wanted - accepted.keys() <= repairs.keys():
            raise ValueError("Local review does not cover the regenerated plan")
        counts = {"reused_reviewed": len(wanted & accepted.keys() - repairs.keys()),
                  "excluded_reviewed": len(accepted.keys() - wanted),
                  "excluded_rejected": len(rejected.keys() - wanted),
                  "new_units": len(wanted - accepted.keys() - rejected.keys())}
        accepted = {unit: target for unit, target in accepted.items() if unit in wanted and unit not in repairs}
    else:
        if set(accepted) | set(rejected) != wanted:
            raise ValueError("The regenerated source plan differs from the completed candidate run")
        if set(repairs) != set(rejected):
            raise ValueError("Local review must cover exactly the rejected units")
        counts = {"reused_reviewed": len(accepted), "excluded_reviewed": 0,
                  "excluded_rejected": 0, "new_units": 0}
    for unit, target in accepted.items():
        validate(unit, target)
        if not policy.identifiers_match(unit, target):
            raise ValueError("Previously reviewed technical identifier changed")
    with pdf.open(source) as original:
        for unit, review in repairs.items():
            corrected = review.get("source_with_spaces", unit)
            if re.sub(r"\s+", "", corrected) != re.sub(r"\s+", "", unit):
                raise ValueError("Local review changed source identity beyond spacing")
            if not 1 <= review["source_page"] <= len(original) or not review["source_anchors"]:
                raise ValueError("Local review lacks a source page or anchors")
            page = original[review["source_page"]-1]
            actual = " ".join(unicodedata.normalize("NFKC", page.get_text()).split())
            if not all(anchor in actual for anchor in review["source_anchors"]):
                raise ValueError("Local review source evidence does not match the original page")
            target = review["target"]
            validate(unit, target)
            if not re.search(r"[\u3400-\u9fff]", target):
                raise ValueError("Local review must translate the natural-language unit")
            if not policy.identifiers_match(corrected, target):
                raise ValueError("Local review changed a technical identifier")
            accepted[unit] = target
    return accepted, counts


def reduce_layout_units(inputs):
    # Names and isolated numbers may appear as native PDF runs. Keep structural
    # markers and meaningful short English headings on their normal path.
    return {s: s for s in inputs if contact_only(s) or not re.search(r"[A-Za-z]", MARKERS.pattern.sub("", s))}


def paint_lines(document, replacements, candidates, font_dir: Path):
    for line in replacements:
        page = document[line.page-1]
        box = line.box
        if paint(page, box).min() != 255 or any(pdf.Point(v[:2]) in box for _, v in occurrences(page)):
            raise ValueError(f"Page {line.page}: the {line.role} placement is occupied")
        desired = candidates[line.source]
        validate(line.source, desired)
        caption = line.role=="table_caption"
        if caption:
            if any(desired.count(value)!=line.source.count(value) for value in line.literals):
                raise ValueError("Reviewed caption changed a bound literal")
            exterior = outside(page,box)
        title = line.role == "title"
        style = "Bold" if title else "Regular"
        fontfile = font_dir / f"SourceHanSerifCN-{style}.ttf"
        font = pdf.Font(fontfile=str(fontfile))
        # Some CJK fonts map '-' and U+2011 to the same glyph. PyMuPDF then
        # writes U+2011 to ToUnicode, corrupting exact title identifiers.
        if title and "-" in desired and font.has_glyph(45)==font.has_glyph(0x2011)!=0:
            hyphen=pdf.Font("hebo")
            parts=re.split("(-)",desired)
            runs=[(s,hyphen if s=="-" else font) for s in parts if s]
            size=min(line.fontsize,box.height*.85)
            widths=[face.text_length(s,fontsize=size) for s,face in runs]
            if sum(widths)<=box.width:
                writer=pdf.TextWriter(page.rect)
                x=box.x0+(box.width-sum(widths))/2
                y=box.y0+(box.height+size*.65)/2
                for (s,face),width in zip(runs,widths,strict=True):
                    writer.append((x,y),s,font=face,fontsize=size)
                    x+=width
                writer.write_text(page)
                continue
        if title and line.rows > 1:
            for scale in (1, .95, .9, .85):
                writer = pdf.TextWriter(page.rect)
                remaining = writer.fill_textbox(box, desired, font=font, fontsize=line.fontsize*scale,
                                                align=pdf.TEXT_ALIGN_CENTER, warn=None)
                if not remaining:
                    writer.write_text(page)
                    break
            else:
                raise ValueError(f"Page {line.page}: verified multiline title does not fit")
            continue
        before, uri, after = desired, "", ""
        if line.role == "credit":
            expected = line.source.split()[-1]
            before, uri, after = desired.partition(expected)
            if not uri or re.search(r"[\w\u3400-\u9fff]", after):
                raise ValueError("The complete source-credit URL must follow its translated label")
        latin = pdf.Font("helv") if uri else None
        initial = min(line.fontsize, box.height*.85)
        for scale in (1, .95, .9, .85):
            size = initial*scale
            before_width = font.text_length(before, fontsize=size)
            uri_width = latin.text_length(uri, fontsize=size) if latin else 0
            width = before_width + uri_width + font.text_length(after, fontsize=size)
            if width <= box.width:
                x = (page.rect.width - width)/2 if title else box.x0
                y = box.y0 + (box.height + size*.65)/2
                if x >= box.x0 and x+width <= box.x1:
                    page.insert_text((x,y),before,fontname=f"PB{style}",fontfile=str(fontfile),
                                     fontsize=size)
                    if uri:
                        page.insert_text((x+before_width,y),uri,fontname="helv",fontsize=size)
                    if after:
                        page.insert_text((x+before_width+uri_width,y),after,fontname=f"PB{style}",fontsize=size)
                    break
        else:
            raise ValueError(f"Page {line.page}: verified {line.role} does not fit its source line")
        if caption:
            compact = lambda value:"".join(unicodedata.normalize("NFKC",value).split())
            if (delta(exterior,outside(page,box))!=0
                    or compact(page.get_text(clip=box))!=compact(desired)):
                raise ValueError(f"Page {line.page}: caption placement exceeds its verified box")
