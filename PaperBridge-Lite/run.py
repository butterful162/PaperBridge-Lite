"""Supervised PaperBridge-Lite test or ChatGPT-plan translation."""
from __future__ import annotations

import argparse
from hashlib import file_digest
from importlib.metadata import version
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import threading

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
sys.path.insert(0, str(PROJECT))

from adapter import LocalServer, child_environment
from paperbridge.daily.resources import budget, supervise
from service import CodexCandidates, LitePolicy, Service, normalized, validate


def sha(path):
    with path.open("rb") as data:
        return file_digest(data, "sha256").hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def read_bound_regions(path, source):
    spec = json.loads(path.read_text(encoding="utf-8-sig"))
    if (not isinstance(spec, dict) or set(spec) != {"source_sha256", "regions"}
            or spec["source_sha256"] != sha(source) or not isinstance(spec["regions"], list)
            or not spec["regions"]):
        raise ValueError("Region protection must bind to the original PDF SHA-256")
    required = {"page", "role", "detected_rect", "rect", "text_sha256"}
    for item in spec["regions"]:
        if (not isinstance(item, dict) or set(item) != required or type(item["page"]) is not int
                or item["page"] < 1 or item["role"] not in ("table", "bibliography")
                or not isinstance(item["text_sha256"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", item["text_sha256"])):
            raise ValueError("Malformed bound region protection")
        for rect in (item["rect"], item["detected_rect"]):
            if (not isinstance(rect, list) or len(rect) != 4
                    or not all(type(v) in (int, float) and math.isfinite(v) for v in rect)
                    or rect[0] >= rect[2] or rect[1] >= rect[3]):
                raise ValueError("Invalid bound region rectangle")
    return spec["regions"]


def test_scope(source, profile):
    import pymupdf

    if sha(source) != profile["source_sha256"]:
        raise ValueError("Test profile belongs to another source PDF")
    with pymupdf.open(source) as pdf:
        if len(pdf) != profile["page_count"]:
            raise ValueError("Unexpected source page count")
        mixed = pdf[profile["bibliography_heading_page"] - 1].get_text(sort=True)
        parts = re.split(r"(?im)^\s*References\s*$", mixed, maxsplit=1)
        if len(parts) != 2 or "Conclusion" not in parts[0] or not re.search(r"(?m)^\s*1\.", parts[1]):
            raise ValueError("Mixed conclusion/references boundary failed the input check")
        appendix = pdf[profile["appendix_page"] - 1].get_text(sort=True)
        if not re.search(r"(?im)^\s*(?:[A-Z]\s+)?Appendix\s*$", appendix):
            raise ValueError("Appendix boundary no longer matches the source")
        for page in profile["bibliography_only_pages"]:
            if not re.search(r"(?m)^\s*\d+\.\s+[A-Za-z]", pdf[page - 1].get_text(sort=True)):
                raise ValueError("A purported whole bibliography page has no entries")
    selected = [str(n) for n in range(1, profile["page_count"] + 1)
                if n not in profile["bibliography_only_pages"]]
    return ",".join(selected), normalized(parts[1])


def stage_assets():
    from setup_local import verify_layout_assets
    verify_layout_assets()


def load_upstream():
    # These pinned packages resolve their cache paths at import. Keep the
    # temporary profile internal to this worker, with no process launch inside it.
    previous_home = {key: os.environ.get(key) for key in ("USERPROFILE", "HOME")}
    os.environ.update(USERPROFILE=str(HERE/"home"), HOME=str(HERE/"home"))
    try:
        from pdf2zh_next.config.model import SettingsModel
        from pdf2zh_next.high_level import create_babeldoc_config
        from babeldoc.format.pdf.high_level import translate
        from babeldoc.docvision.doclayout import DocLayoutModel
    finally:
        for key, value in previous_home.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return SettingsModel, create_babeldoc_config, translate, DocLayoutModel


def upstream(source, output, page_scope, endpoint, token, accent, api, layout=None):
    SettingsModel, create_babeldoc_config, translate, _ = api
    settings = SettingsModel.model_validate({
        "basic": {"debug": False, "disable_config_auto_save": True},
        "report_interval": 0.5,
        "translation": {"lang_in": "en", "lang_out": "zh", "output": str(output),
                        "qps": 12, "pool_max_workers": 2, "no_auto_extract_glossary": True,
                        "ignore_cache": True, "min_text_length": 1},
        "pdf": {"pages": page_scope, "only_include_translated_page": False,
                "formular_char_pattern": accent,
                "skip_clean": True, "disable_rich_text_translate": True,
                "translate_table_text": False, "figure_table_protection_threshold": 0.9,
                "no_remove_non_formula_lines": True,
                "ocr_workaround": False, "auto_enable_ocr_workaround": False,
                "watermark_output_mode": "no_watermark", "dual_translate_first": False,
                "use_alternating_pages_dual": False, "no_mono": False, "no_dual": False},
        "translate_engine_settings": {
            "translate_engine_type": "OpenAICompatible",
            "openai_compatible_model": "paperbridge-lite",
            "openai_compatible_api_key": token, "openai_compatible_base_url": endpoint,
            "openai_compatible_enable_json_mode": False, "openai_compatible_timeout": "20",
        },
    })
    settings.validate_settings()
    config = create_babeldoc_config(settings, source)
    if layout is not None:
        config.doc_layout_model = layout
    result = translate(config)
    return Path(result.mono_pdf_path), Path(result.dual_pdf_path)


def with_service(service, source, output, pages, accent, api, layout):
    token = secrets.token_hex(24)
    with LocalServer(service, token, port=0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            return upstream(source, output, pages, f"http://127.0.0.1:{server.server_port}/v1",
                            token, accent, api, layout)
        finally:
            server.shutdown()
            thread.join()


def live_candidates(source, folder, working, pages, accent, api, layout, replacements, repairs,
                    continuation=None, collect_plan=False, subscription=None):
    from live import bind_splits, make_batches, reduce_layout_units, resume_candidates

    collection = Service(folder / "collect.jsonl", "", collect=True)
    # Reuse this invocation's public layout pass to enumerate actual input.
    # The passthrough files are transient and never enter the finalizer.
    scratch = folder / "collect"
    scratch.mkdir()
    for path in with_service(collection, working, scratch, pages, accent, api, layout):
        if path.resolve().parent != scratch.resolve():
            raise ValueError("Unexpected collection output location")
        path.unlink(missing_ok=True)
    if collection.snapshot().get("errors") or not collection.observed:
        raise RuntimeError("Failed to enumerate live source units")
    inputs = list(collection.observed)
    pairs = bind_splits(source, repairs, inputs)
    fixed = reduce_layout_units(inputs)
    split_inputs = {item for pair in pairs for item in pair}
    ready = {s: t for s, t in fixed.items() if s not in split_inputs}
    title = next((line.source for line in replacements if line.role == "title"), None)
    logical = list(dict.fromkeys([line.source for line in replacements] + list(pairs.values())
                                + [s for s in inputs if s not in ready and s not in split_inputs]))
    write(folder / "translation-plan.json", {"title": title, "wire_units": len(inputs),
          "natural_language_units": len(logical), "protected_wire_units": len(ready),
          "source_sha256": sha(source), "selected_pages": pages,
          "joined": [{"wire": pair, "logical": text} for pair, text in pairs.items()],
          "local_lines": [{**vars(line), "box": list(line.box)} for line in replacements]})
    if collect_plan:
        write(folder/"collected-units.json", {"translate": logical, "retain": list(ready)})
        write(folder/"translation-usage.json", {"model_calls": 0, "input_tokens": 0, "output_tokens": 0})
        return None
    policy = LitePolicy(PROJECT/"translation-instructions.txt", PROJECT/"cv-glossary.json")
    if continuation:
        all_translations, reuse = resume_candidates(source, HERE/"work", continuation, logical, policy)
        usage = {"model_calls": 0, "input_tokens": 0, "output_tokens": 0,
                 "local_repairs": len(continuation["local_repairs"]), **reuse}
        write(folder/"continuation.json", continuation)
        write(folder/"reviewed.json", all_translations)
        write(folder/"translation-usage.json", usage)
    else:
        from siwc_backend import SubscriptionBackend

        if subscription is None:
            raise ValueError("Subscription translation requires approval for this document")
        sessions, approval = subscription
        approval.check(sessions, sha(source), folder.name)
        budget(folder, "codex_translation", target=HERE)
        backend = SubscriptionBackend(sessions, approval, policy)
        candidates = CodexCandidates(backend, policy, HERE/"cache"/"siwc.sqlite3", folder/"model-events.jsonl")
        context = [{"role": "user", "content": "Paper title for context: " + title}] if title else []
        all_translations, failures = {}, {}
        try:
            for batch in make_batches(logical):
                accepted, rejected = candidates.translate(batch, context)
                all_translations.update(accepted)
                failures.update(rejected)
                write(folder/"reviewed.json", all_translations)
                if failures:
                    write(folder/"rejected.json", failures)
        finally:
            usage = {"input_tokens": 0, "output_tokens": 0, **candidates.counts,
                     "model_calls": backend.requests, "model_calls_without_usage": backend.requests_without_usage,
                     "backend": backend.cache_identity["backend"]}
            write(folder/"translation-usage.json", usage)
        if failures:
            raise RuntimeError(f"{len(failures)} source units remain rejected; see rejected.json")
    ready.update((s, all_translations[s]) for s in inputs if s not in ready and s not in split_inputs)
    for (first, second), logical_source in pairs.items():
        left, right = all_translations[logical_source].split("{paperbridge_join}")
        ready[first], ready[second] = left.strip(), right.strip()
        validate(first, ready[first])
        validate(second, ready[second])
    write(folder/"validated-wire.json", ready)
    return ready, all_translations, usage


def run(source, profile, folder, probe_pages=None, accent=None, live=False, repairs=(), continuation=None,
        collect_plan=False, subscription=None, bound_regions=()):
    import pymupdf

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    stage_assets()
    api = load_upstream()
    with pymupdf.open(source) as pdf:
        page_count = len(pdf)
    layout = None
    working = source
    replacements = []
    front_matter = None
    usage = {}
    if probe_pages:
        _, bibliography = test_scope(source, profile) if profile else ("", "")
        pages, whole = probe_pages, []
    else:
        from preserve import prepare

        if profile and sha(source) != profile["source_sha256"]:
            raise ValueError("Test profile belongs to another source PDF")
        layout = api[3].load_available()
        working = folder / "scope-input.pdf"
        region_evidence = []
        plans, whole, appendix, uncertain, refusals, captions = prepare(
            source, working, layout, bound_regions=bound_regions, region_evidence=region_evidence)
        if live:
            from live import prepare_lines

            if uncertain:
                raise ValueError("Ambiguous bibliography scope")
            live_input = folder/"live-input.pdf"
            front_matter = {}
            replacements = prepare_lines(source, working, live_input, plans, front_receipt=front_matter)
            working = live_input
        scope = {
            "regions": {n: [{"role": role, "rect": list(box)} for role, box, _ in items]
                        for n, items in plans.items()},
            "bibliography_only_pages": whole, "appendix_starts": appendix,
            "bibliography_ambiguous": uncertain, "refused": refusals, "captions": captions,
            "front_matter": front_matter,
        }
        if region_evidence:
            evidence_dir = folder / "region-carriers"
            evidence_dir.mkdir()
            for index, row in enumerate(region_evidence, 1):
                carrier = next(data for role, box, data in plans[row["page"]]
                               if role == row["role"] and list(box) == row["rect"])
                path = evidence_dir / f"region-{index}.pdf"
                path.write_bytes(carrier)
                row["carrier_file"] = path.relative_to(folder).as_posix()
            scope["region_protection"] = {"source_sha256": sha(source), "regions": region_evidence}
        write(folder / "scope.json", scope)
        bibliography = ""
        pages = ",".join(str(n) for n in range(1, page_count+1) if n not in whole)
        accent = accent or "[ˆ]"
    all_translations = {}
    supplied = None
    if live:
        collected = live_candidates(source, folder, working, pages, accent, api,
                                    layout, replacements, repairs, continuation, collect_plan, subscription)
        if collect_plan:
            return
        supplied, all_translations, usage = collected
        budget(folder, 'layout', target=HERE)
    service = Service(folder / "endpoint.jsonl", bibliography, supplied=supplied)
    output = folder / "pdf"
    output.mkdir()
    try:
        paths = with_service(service, working, output, pages, accent, api, layout)
    finally:
        write(folder / "requests.json", service.snapshot())
    if service.snapshot().get("errors") or not service.snapshot().get("units"):
        raise RuntimeError("The loopback translator recorded failed or missing requests")
    if live and set(service.observed) != set(supplied):
        raise ValueError("Some reviewed input was not used in the final PDF pass")
    for path in paths:
        if path.resolve().parent != output.resolve() or not path.is_file():
            raise ValueError("Upstream output missing or outside task directory")
        with pymupdf.open(path) as pdf:
            if len(pdf) != page_count:
                raise ValueError(f"Unexpected page count in {path.name}: {len(pdf)}")
    if not probe_pages:
        from preserve import finish

        separator = "-" if live else ".TEST_ONLY."
        outputs = tuple(output / f"{source.stem}{separator}{kind}.pdf" for kind in ("zh", "en-zh"))
        finish(paths[0], source, plans, whole, outputs, folder, refusals,
               live=live, lines=replacements, candidates=all_translations)
    else:
        outputs = []
        for kind, path in zip(("zh", "en-zh"), paths, strict=True):
            name = output / f"{source.stem}.TEST_ONLY.{kind}.pdf"
            path.rename(name)
            outputs.append(name)
    files = {}
    for kind, name in zip(("zh", "en-zh"), outputs, strict=True):
        files[kind] = {"path": str(name), "sha256": sha(name), "bytes": name.stat().st_size}
    write(folder / "result.json", {
        "status": "REAL_LAYOUT_PRODUCED" if live else "TEST_ONLY_LAYOUT_PRODUCED",
        "source": str(source), "source_sha256": sha(source),
        "versions": {pkg: version(pkg) for pkg in ("BabelDOC", "pdf2zh-next", "PyMuPDF", "pypdf")},
        "page_scope": pages, "bibliography_bypass": whole,
        "requests": service.snapshot(), "files": files, "real_model_calls": usage.get("model_calls", 0),
        "task_options": {"split_repairs": len(repairs), "reviewed_continuation": bool(continuation)},
        "transform": ("ChatGPT-plan translation and review" if subscription else
                      "source-bound offline review" if live else "deterministic CJK substitution"),
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--probe-pages")
    parser.add_argument("--accent-pattern")
    parser.add_argument("--live", action="store_true", help="use academic translation scope")
    parser.add_argument("--siwc-model", help="use the selected ChatGPT registration and request document approval")
    parser.add_argument("--repairs", type=Path, help="optional source-bound wire-split evidence")
    parser.add_argument("--protect-regions", type=Path, help="reviewed boundaries for current original-region refusals")
    parser.add_argument("--reviewed-continuation", type=Path,
                        help="finish an earlier rejected run with source-bound local review and no model calls")
    parser.add_argument("--collect-plan", action="store_true",
                        help="enumerate the live translation plan without calling a model or publishing a PDF")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", args.run_id):
        raise ValueError("Use a safe fresh run identity")
    folder = HERE / "work" / args.run_id
    source = args.source.resolve(strict=True)
    if args.live and (args.probe_pages or args.profile):
        parser.error("A live run uses all pages and automatic scope")
    online = args.live and not (args.collect_plan or args.reviewed_continuation)
    if online != bool(args.siwc_model):
        parser.error("Subscription translation requires --live and --siwc-model without an offline mode")
    if args.collect_plan and (not args.live or args.reviewed_continuation):
        parser.error("Plan collection requires --live without a reviewed continuation")
    if args.protect_regions and not args.live:
        parser.error("Region protection is available only for live-scope tasks")
    bound_regions = read_bound_regions(args.protect_regions, source) if args.protect_regions else ()
    repairs = []
    if args.repairs:
        spec = json.loads(args.repairs.read_text(encoding="utf-8-sig"))
        if not args.live or spec["source_sha256"] != sha(source):
            parser.error("Fragment evidence must identify this live source")
        repairs = spec["splits"]
    continuation = None
    if args.reviewed_continuation:
        continuation = json.loads(args.reviewed_continuation.read_text(encoding="utf-8-sig"))
        if not args.live or continuation["source_sha256"] != sha(source):
            parser.error("Continuation must identify the current live source")
    profile = json.loads(args.profile.read_text(encoding="utf-8")) if args.profile else None
    approval, subscription = None, None
    if online:
        from siwc import Sessions
        from siwc_backend import APPROVAL_ENV, decode_approval, encode_approval, request_approval

        sessions = Sessions()
        if args.worker:
            approval = decode_approval(os.environ.pop(APPROVAL_ENV, ""))
            approval.check(sessions, sha(source), args.run_id)
            if approval.model != args.siwc_model:
                parser.error("The requested model differs from the approved model")
            snapshot_dir = folder / "approved-source"
            snapshot_dir.mkdir()
            snapshot = snapshot_dir / source.name
            shutil.copyfile(source, snapshot)
            if sha(snapshot) != approval.source_sha256:
                raise ValueError("The PDF changed after authorization")
            source = snapshot
            subscription = (sessions, approval)
        else:
            approval = request_approval(sessions, args.siwc_model, sha(source), args.run_id, str(source))
    if args.worker:
        import multiprocessing
        multiprocessing.set_executable(str(Path(sys.executable).with_name("pythonw.exe")))
        run(source, profile, folder, args.probe_pages, args.accent_pattern, args.live, repairs, continuation,
            args.collect_plan, subscription, bound_regions)
        return 0
    folder.mkdir(parents=True, exist_ok=False)
    # Set the child home before any upstream package is imported.
    os.environ.update(child_environment())
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        os.environ.pop(key, None)
    os.environ.update(NO_PROXY="localhost,127.0.0.1", LOKY_MAX_CPU_COUNT="2",
                      RAYON_NUM_THREADS="2", OMP_NUM_THREADS="2")
    local_packages = HERE / ".venv/Lib/site-packages"
    os.environ["PYTHONPATH"] = str(local_packages) + os.pathsep + str(PROJECT)
    command = [sys._base_executable, "-X", "utf8", "-B", "-u", str(Path(__file__).resolve()),
               *sys.argv[1:], "--worker"]
    if approval:
        os.environ[APPROVAL_ENV] = encode_approval(approval)
    try:
        return 0 if supervise(folder, command, target=HERE, deadline=3600 if args.live else 900) else 2
    finally:
        if approval:
            os.environ.pop(APPROVAL_ENV, None)


if __name__ == "__main__":
    from siwc import SIWCError

    try:
        raise SystemExit(main())
    except SIWCError as error:
        raise SystemExit(f"BLOCKED: {error}") from None
