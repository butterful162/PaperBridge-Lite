"""Optional post-layout PDF optimization with exact independent renderer checks."""
from hashlib import file_digest, sha256
import logging
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time

import pymupdf as pdf
from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NullObject, StreamObject, TextStringObject

from native_regions import occurrences
from pdf_font_subset import (
    check_annotation, font_programs, object_name, page_annotations, prove_font_usage, replace_font_stream, require, subset_program,
)
from pdf_optimization_receipt import ALGORITHM
from setup_local import discover_poppler
from paperbridge.daily.resources import LOW_MEMORY, budget

TIMEOUT_SECONDS = 240
LAYOUT_PIXEL_LIMIT = 24_000_000  # Per page at 216 DPI, before allocating a raster.
RASTER_SPILL_LIMIT = 384 * 1024**2  # Maximum uncompressed output per rendering batch.
BYTE_POSITION = re.compile(rb"(?m)^(Syntax (?:Error|Warning)) \(\d+\):")


def hash_file(path):
    with Path(path).open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def graph_equal(old_path, candidate, changed):
    """Compare reachable object semantics independent of renumbering or deduplication."""
    old = PdfReader(old_path, strict=True)
    new = PdfReader(candidate, strict=True)
    seen = set()
    checked_programs = set()

    def compare(a, b, location):
        if isinstance(a, IndirectObject) or isinstance(b, IndirectObject):
            require(isinstance(a, IndirectObject) and isinstance(b, IndirectObject),
                    f"indirection changed at {location}")
            pair = (a.idnum, a.generation, b.idnum, b.generation)
            if pair in seen:
                return
            seen.add(pair)
            compare(a.get_object(), b.get_object(), location)
            return
        # Compression can change only pypdf's stream wrapper. Compare
        # the stream dictionaries and payloads below before treating them as equal.
        require(type(a) is type(b) or isinstance(a, StreamObject) and isinstance(b, StreamObject),
                f"PDF value type changed at {location}")
        if isinstance(a, DictionaryObject):
            ignored = set()
            if isinstance(a, StreamObject):
                ignored.add("/Length")
                if object_name(a, "/Subtype") == "/Image":
                    # pypdf does not decode embedded JPEG/JPEG2000 into pixels.
                    # The encoding and dictionary must survive byte-for-byte.
                    require(a._data == b._data, f"raw image stream changed at {location}")
                else:
                    ignored.update(("/Filter", "/DecodeParms"))
                    raw, replacement = a.get_data(), b.get_data()
                    before_sha = sha256(raw).hexdigest() if changed and location.endswith("/FontFile2") else None
                    if before_sha in changed:
                        require(sha256(replacement).hexdigest() == changed[before_sha],
                                "rewritten font digest changed")
                        require(b.get("/Length1") == len(replacement) and isinstance(b.get("/DecodeParms"), (type(None), NullObject)),
                                "invalid rewritten FontFile2 stream dictionary")
                        checked_programs.add(before_sha)
                        ignored.add("/Length1")
                    else:
                        require(raw == replacement, f"decoded stream changed at {location}")
            require(a.keys() - ignored == b.keys() - ignored, f"PDF dictionary keys changed at {location}")
            for key in a.keys() - ignored:
                compare(a.raw_get(key), b.raw_get(key), f"{location}{key}")
        elif isinstance(a, ArrayObject):
            require(len(a) == len(b), f"PDF array length changed at {location}")
            for i, (x, y) in enumerate(zip(a, b, strict=True)):
                compare(x, y, f"{location}[{i}]")
        elif isinstance(a, TextStringObject):
            require(a == b and a.original_bytes == b.original_bytes, f"PDF string changed at {location}")
        elif not isinstance(a, NullObject):
            require(a == b, f"PDF value changed at {location}")

    require(not old.is_encrypted and not new.is_encrypted, "encrypted PDF")
    for key in ("/Root", "/Info"):
        require((key in old.trailer) == (key in new.trailer), f"PDF trailer changed at {key}")
        if key in old.trailer:
            compare(old.trailer.raw_get(key), new.trailer.raw_get(key), key)
    require(set(changed) == checked_programs, "rewritten font is missing from the verified object graph")
    return len(seen)


def pixels(pixmap):
    return (pixmap.width, pixmap.height, pixmap.n, sha256(pixmap.samples_mv).hexdigest())


def fitz_fingerprint(path, boxes, time_left):
    pdf.TOOLS.mupdf_warnings(reset=True)
    result = {"pages": [], "images": set(), "glyphs": [], "native": []}
    with pdf.open(path) as doc:
        require(not doc.is_repaired and not doc.is_encrypted, "repaired or encrypted PDF")
        for xref in range(1, doc.xref_length()):
            if doc.xref_get_key(xref, "Subtype")[1] == "/Image" and doc.xref_is_stream(xref):
                time_left()
                width, height = (int(doc.xref_get_key(xref, key)[1]) for key in ("Width", "Height"))
                require(0 < width * height <= LAYOUT_PIXEL_LIMIT, "image exceeds the decode budget")
                result["images"].add((sha256(doc.xref_stream_raw(xref)).hexdigest(), pixels(pdf.Pixmap(doc, xref))))
        pages = result["pages"]
        for page in doc:
            time_left()
            largest = (page.rect * pdf.Matrix(3, 3)).irect
            require(largest.width * largest.height <= LAYOUT_PIXEL_LIMIT, "page exceeds the PDF raster budget")
            text = page.get_text()
            words = list(dict.fromkeys(re.findall(r"[A-Za-z]{4,}|[\u3400-\u9fff]{2,5}", text)))[:3]
            pages.append({
                "geometry": (tuple(page.mediabox), tuple(page.cropbox), tuple(page.bleedbox),
                             tuple(page.trimbox), tuple(page.artbox), page.rotation),
                "renders": [pixels(page.get_pixmap(matrix=pdf.Matrix(scale, scale), alpha=False, annots=True))
                            for scale in (1, 2, 3)],
                "text": sha256(text.encode("utf-8")).hexdigest(),
                "search": [(word, [tuple(r) for r in page.search_for(word)]) for word in words],
                "placed_images": page.get_image_info(hashes=True),
            })
            # Placement xrefs are not included by get_image_info(hashes=True).
            result["glyphs"].append(occurrences(page))
        result["native"] = [occurrences(doc[index], pdf.Rect(box)) for index, box in boxes]
    result["warnings"] = pdf.TOOLS.mupdf_warnings(reset=True)
    return result


def poppler_tools():
    executable = discover_poppler()
    paths = {name: executable.path.with_name(name + ".exe") for name in ("pdftocairo", "pdftotext")}
    require(all(path.is_file() for path in paths.values()), "Poppler Cairo or pdftotext is unavailable")
    return {"pdftoppm": executable.path, **paths}, executable.version


def poppler_run(executable, args, time_left):
    process = subprocess.run([str(executable), *map(str, args)], stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=time_left(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    require(process.returncode == 0, f"{executable.stem} failed with exit {process.returncode}")
    return process.stdout, BYTE_POSITION.sub(rb"\1:", process.stderr)


def poppler_equal(paths, tools, scratch, pages, time_left):
    existing_warnings = False
    for label, args in (("plain", ()), ("layout", ("-layout",)), ("bbox-layout", ("-bbox-layout",))):
        before, after = [poppler_run(tools["pdftotext"], ("-enc", "UTF-8", *args, path, "-"), time_left)
                         for path in paths]
        require(before == after, f"Poppler {label} text or warnings changed")
        existing_warnings |= bool(before[1])
    for name in ("pdftoppm", "pdftocairo"):
        cairo = name == "pdftocairo"
        for dpi in (72, 144, 216):
            page = 0
            while page < len(pages):
                # Spill bounded batches to disk and compare pixels without holding two images in RAM.
                first = page + 1
                estimate = 0
                while page < len(pages):
                    width, height = pages[page]["renders"][dpi // 72 - 1][:2]
                    size = (width + 2) * (height + 2) * 4
                    if estimate and estimate + size > RASTER_SPILL_LIMIT:
                        break
                    estimate += size
                    page += 1
                require(shutil.disk_usage(scratch).free >= estimate + 64 * 1024**2,
                        "insufficient scratch disk for the Poppler render")
                sides = []
                for path in paths:
                    prefix = scratch / "page"
                    args = ("-png",) if cairo else ()
                    _, warnings = poppler_run(tools[name], (*args, "-r", dpi, "-f", first, "-l", page, path, prefix),
                                              time_left)
                    rendered = sorted(scratch.glob("page-*"), key=lambda p: int(p.stem.rsplit("-", 1)[1]))
                    require(len(rendered) == page - first + 1, f"{name} did not render every requested page")
                    signatures = []
                    for image in rendered:
                        signatures.append(pixels(pdf.Pixmap(image)) if cairo else hash_file(image))
                        image.unlink()
                    sides.append((signatures, warnings))
                before, after = sides
                require(before[1] == after[1], f"{name} {dpi} DPI warnings changed")
                existing_warnings |= bool(before[1])
                mismatch = next((n for n, (a, b) in enumerate(zip(before[0], after[0], strict=True), first)
                                 if a != b), None)
                require(mismatch is None, f"{name} {dpi} DPI pixel mismatch on page {mismatch}")
    return existing_warnings


class ParseWarnings(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def compact_verified(path, *, native_boxes, folder, resource, format_name="mono"):
    """Replace only a fresh layout intermediate, after verifying every enabled gate."""
    started = time.monotonic()
    before_sha = hash_file(path)
    before_size = path.stat().st_size
    receipt = {"algorithm": ALGORITHM, "before": before_size, "after": before_size,
               "before_sha256": before_sha, "after_sha256": before_sha, "status": "FALLBACK",
               "checks": [], "fonts": []}
    logger = logging.getLogger("pypdf")
    warnings = ParseWarnings()

    def time_left():
        remaining = TIMEOUT_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            raise TimeoutError("PDF optimization exceeded its time budget")
        return remaining

    try:
        stage = "zh_font_subset" if format_name == "mono" else "bilingual_font_subset"
        budget(folder, "layout" if resource == LOW_MEMORY else stage, resource=resource)
        tools, receipt["poppler"] = poppler_tools()
        require(path.resolve().parent == (folder / "pdf").resolve(), "optimization requires a fresh task output")
        with TemporaryDirectory(prefix=".lossless-", dir=path.parent) as temp:
            scratch = Path(temp)
            candidate = scratch / "candidate.pdf"
            changed = {}
            pdf.TOOLS.mupdf_warnings(reset=True)
            logger.addHandler(warnings)
            with pdf.open(path) as doc:
                require(not doc.is_repaired and not doc.is_encrypted, "repaired or encrypted PDF")
                reader = PdfReader(path, strict=True)
                require(not {"/AcroForm", "/OCProperties", "/Perms"} & reader.root_object.keys(),
                        "interactive, optional-content or signed PDF")
                for page in reader.pages:
                    for annot in page_annotations(page):
                        check_annotation(annot)
                programs = font_programs(doc)
                if programs:
                    gids, receipt["font_usage"] = prove_font_usage(path, doc, programs)
                    for xref, (name, interval, fingerprint) in programs.items():
                        time_left()
                        raw = doc.xref_stream(xref)
                        rewritten = subset_program(raw, name, gids[xref], interval)
                        replace_font_stream(doc, xref, rewritten)
                        original_digest = sha256(raw).hexdigest()
                        rewritten_digest = sha256(rewritten).hexdigest()
                        changed[original_digest] = rewritten_digest
                        receipt["fonts"].append({"name": name, "encoded_sha256": fingerprint,
                                                 "candidate_decoded_sha256": rewritten_digest,
                                                 "used_gids": len(gids[xref]), "retain_first_gids": interval})
                doc.save(candidate, garbage=4, deflate=True, use_objstms=1)
            require(not warnings.messages, "pypdf could not establish a clean structure proof")
            require(candidate.stat().st_size < before_size, "candidate has no size saving")
            receipt.update(candidate_bytes=candidate.stat().st_size, candidate_sha256=hash_file(candidate))
            receipt["verified_object_pairs"] = graph_equal(path, candidate, changed)
            require(not warnings.messages, "pypdf reported a diagnostic during graph comparison")
            receipt["checks"].append("pdf_object_graph")
            a, b = (fitz_fingerprint(p, native_boxes, time_left) for p in (path, candidate))
            require(len(a["pages"]) == len(b["pages"]), "page count changed")
            require(a["pages"] == b["pages"], "PyMuPDF page raster, geometry, text, search or image placement changed")
            require(a["images"] == b["images"], "raw image or decoded pixels changed")
            from preserve import matches_glyphs

            for field in ("glyphs", "native"):
                require(all(matches_glyphs(x, y) for x, y in zip(a[field], b[field], strict=True)),
                        f"native glyph identity mismatch ({field})")
            require(a["warnings"] == b["warnings"], "MuPDF warnings changed")
            receipt["checks"].extend(("pymupdf_rgb_1x_2x_3x", "native_glyph_identity",
                                      "text_and_search", "raw_and_decoded_images"))
            del b
            pop_warnings = poppler_equal((path, candidate), tools, scratch, a["pages"], time_left)
            receipt["checks"].extend(("poppler_cairo_rgb_72_144_216", "poppler_splash_rgb_72_144_216",
                                      "parse_diagnostics"))
            require(hash_file(path) == before_sha and hash_file(candidate) == receipt["candidate_sha256"],
                    "layout input or verified candidate changed during checks")
            candidate.replace(path)
            receipt.update(status="PASS_EXISTING_WARNING" if a["warnings"] or pop_warnings else "PASS",
                           after=receipt["candidate_bytes"], after_sha256=receipt["candidate_sha256"])
    except Exception as error:
        if receipt["status"] != "FALLBACK":
            raise
        receipt["reason"] = f"{type(error).__name__}: {error}"[:500]
    finally:
        logger.removeHandler(warnings)
        pdf.TOOLS.mupdf_warnings(reset=True)
        pdf.TOOLS.store_shrink(100)
        receipt["seconds"] = round(time.monotonic() - started, 3)
    return receipt
