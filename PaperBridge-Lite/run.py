"""Supervised PaperBridge-Lite test or ChatGPT-plan translation."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from hashlib import file_digest, sha256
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

from adapter import AdapterError, LocalServer, child_environment
from diagnostics import atomic_json, write_failure
from document_terms import REVISION as DOCUMENT_TERM_REVISION, SCHEMA as DOCUMENT_TERM_SCHEMA, source_bound
from paperbridge.daily.resources import DEFAULT, LOW_MEMORY, MODE_ENV, budget, supervise
from pdf_optimization_receipt import ALGORITHM as PDF_OPTIMIZATION
from service import dimension_pair, dimension_signature
from service import CodexCandidates, LitePolicy, MARKERS, Service, fingerprint, normalized, validate


def sha(path):
    with path.open("rb") as data:
        return file_digest(data, "sha256").hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def translation_policy(terms=None, logical=None):
    policy = LitePolicy(PROJECT/"translation-instructions.txt",PROJECT/"cv-glossary.json")
    return policy if terms is None else policy.bind_document_terms(terms,logical)



def source_document_terms(source, pages, logical, source_sha256, caption_literals=None, *,
                          revision=DOCUMENT_TERM_REVISION):
    base_policy = LitePolicy(PROJECT/"translation-instructions.txt",PROJECT/"cv-glossary.json")
    tracked, embedded = base_policy.spacing_patterns()
    record = source_bound(logical,source_sha256,MARKERS.pattern,source,pages,
                          tracked_patterns=tracked,embedded_pattern=embedded,revision=revision)
    if caption_literals:
        record["caption_literals"] = caption_literals
    return record


def document_term_audit(logical, translations, policy, failures):
    findings = [{"unit":unit,**item} for unit,source in enumerate(logical)
                if source in translations for item in policy.term_findings(source,translations[source])]
    if policy.document_terms is not None:
        findings.extend(policy.document_terms.cross_unit_findings(logical, translations))
    for unit,source in enumerate(logical):
        if source not in translations:
            continue
        target = translations[source]
        if policy.code_difference(source,target):
            findings.append({"unit":unit,"term":"code identifier","code":"code_identifier_changed","blocking":True})
        expected,observed = dimension_pair(source,target)
        if dimension_signature(expected)!=dimension_signature(observed):
            findings.append({"unit":unit,"term":"dimension","code":"dimension_changed","blocking":True})
    unresolved = [unit for unit,source in enumerate(logical) if failures.get(source)=="document_term_review"]
    return {"findings":findings,"unresolved_units":unresolved}


def require_document_term_audit(folder, logical, translations, policy, failures):
    base = {"schema":1,"policy":policy.fingerprint,"units":len(logical),"reviewed":len(translations),
            "candidate_sha256":fingerprint([(source,translations.get(source)) for source in logical])}
    audit = None
    try:
        if not failures and (set(logical)!=translations.keys() or any(
                not isinstance(target,str) or not target.strip() for target in translations.values())):
            raise ValueError("Incomplete final candidate set")
        audit = document_term_audit(logical,translations,policy,failures)
        if not isinstance(audit,dict) or set(audit)!={"findings","unresolved_units"}:
            raise ValueError("Missing final terminology audit result")
        findings,unresolved = audit["findings"],audit["unresolved_units"]
        valid_unit = lambda unit: type(unit) is int and 0<=unit<len(logical)
        if (not isinstance(findings,list) or not isinstance(unresolved,list)
                or any(not isinstance(item,dict) or not valid_unit(item.get("unit"))
                       or type(item.get("blocking")) is not bool or not isinstance(item.get("code"),str)
                       or not isinstance(item.get("term"),str) for item in findings)
                or unresolved!=[unit for unit,source in enumerate(logical)
                                if failures.get(source)=="document_term_review"]):
            raise ValueError("Invalid final terminology audit result")
        status = ("REVIEW_REQUIRED" if failures or any(item["blocking"] for item in findings)
                  else "CHECKED_WITH_NOTES" if findings else "CHECKED")
        atomic_json(folder/"document-term-audit.json",{**base,**audit,"status":status})
    except Exception as error:
        status = "AUDIT_FAILED"
        write_failure(folder,"candidate_validation","reviewed",detail={"quality_gate":"final_document_terms",
                      "audit_status":status,"audit_error_type":type(error).__name__})
        atomic_json(folder/"document-term-audit.json",{**base,"status":status,
                    "audit_error_type":type(error).__name__})
        raise RuntimeError("Final terminology audit failed; see document-term-audit.json") from None
    if status=="REVIEW_REQUIRED" and not failures:
        write_failure(folder,"candidate_validation","reviewed",detail={"quality_gate":"final_document_terms",
                      "audit_status":status})
        raise RuntimeError("Final terminology review required; see document-term-audit.json")


def read_bound_regions(path, source, *, digest=None):
    data = path.read_bytes()
    if digest and sha256(data).hexdigest()!=digest:
        raise ValueError("Prepared source-bound manifest changed")
    spec = json.loads(data.decode("utf-8-sig"))
    if (not isinstance(spec, dict) or set(spec) != {"source_sha256", "regions"}
            or spec["source_sha256"] != sha(source) or not isinstance(spec["regions"], list)
            or not spec["regions"]):
        raise ValueError("Region protection must bind to the original PDF SHA-256")
    common = {"page","role","rect","text_sha256"}
    for item in spec["regions"]:
        if (not isinstance(item,dict) or not common<=item.keys() or type(item["page"]) is not int
                or item["page"]<1 or not isinstance(item["text_sha256"],str)
                or not re.fullmatch(r"[a-f0-9]{64}",item["text_sha256"])):
            raise ValueError("Malformed bound region protection")
        role = item["role"]
        coords = ("rect",)
        if set(item)==common|{"detected_rect"} and role in ("table","bibliography","figure"):
            coords += ("detected_rect",)
        elif set(item)==common|{"caption_sha256","wire"} and role in ("figure","table"):
            if not isinstance(item["caption_sha256"],str) or not re.fullmatch(r"[a-f0-9]{64}",item["caption_sha256"]):
                raise ValueError(f"Reviewed {role} needs a native caption identity")
        elif set(item)==common|{"captionless","wire"} and role in ("figure","table"):
            if item["captionless"] is not True:
                raise ValueError(f"Captionless reviewed {role} requires captionless=true")
        elif not (set(item)==common|{"wire","literals"} and role=="table_caption"):
            raise ValueError("Unknown source-bound region format")
        for name in ("wire","literals"):
            allow_empty = name=="wire" and role=="figure" and item.get("captionless") is True
            if name in item and (not isinstance(item[name],list) or (not allow_empty and not item[name])
                    or not all(isinstance(x,str) and x.strip() for x in item[name])
                    or len(set(item[name]))!=len(item[name])):
                raise ValueError("Invalid source-bound wire or literals")
        if role=="table_caption" and len(item["wire"])<2:
            raise ValueError("Reviewed caption must identify its original fragments")
        for name in coords:
            rect = item[name]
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


def upstream(source, output, page_scope, endpoint, token, accent, api, layout=None, workers=2):
    SettingsModel, create_babeldoc_config, translate, _ = api
    settings = SettingsModel.model_validate({
        "basic": {"debug": False, "disable_config_auto_save": True},
        "report_interval": 0.5,
        "translation": {"lang_in": "en", "lang_out": "zh", "output": str(output),
                        "qps": 12, "pool_max_workers": workers, "no_auto_extract_glossary": True,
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


def with_service(service, source, output, pages, accent, api, layout, workers=2):
    token = secrets.token_hex(24)
    with LocalServer(service, token, port=0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            return upstream(source, output, pages, f"http://127.0.0.1:{server.server_port}/v1",
                            token, accent, api, layout, workers)
        finally:
            server.shutdown()
            thread.join()


def scope_safety(folder, scope, inputs=None):
    refused = scope["refused"]
    ambiguous = scope["bibliography_ambiguous"]
    nulls = [{"unit": i, "sha256": sha256(text.encode("utf-8")).hexdigest(), "count": text.count("\x00")}
             for i, text in enumerate(inputs or (), 1) if "\x00" in text]
    caption_errors = scope.get("caption_layout", {}).get("errors", ())
    decoration_errors = scope.get("caption_decorations", {}).get("errors", ())
    status = ("SCOPE_BLOCKED" if refused or ambiguous or nulls or caption_errors or decoration_errors
              or scope.get("source_binding_errors") else
              "SCOPE_SAFE" if inputs is not None else "SCOPE_PENDING")
    scope["safety"] = {"status": status, "unresolved_regions": len(refused),
                       "ambiguous_bibliography_pages": ambiguous, "nul_units": nulls}
    write(folder/"scope.json", scope)
    return status



def verify_bound_collection(scope, inputs):
    errors = []
    bound_visuals = [row for row in scope.get("region_protection",{}).get("regions",())
                     if row.get("method") in ("reviewed_native_figure","reviewed_native_table")]
    compact = lambda x:"".join(x.split())
    for row in bound_visuals:
        role = row.get("role","figure")
        caption_mismatch = ("native_caption" in row
                            and sum(compact(row["native_caption"])==compact(unit) for unit in inputs)!=1)
        if (set(row.get("wire",())) & set(inputs)) or caption_mismatch:
            errors.append({"page":row["page"],"reason":f"Reviewed {role} labels or exterior caption drifted"})
    for caption in scope.get("source_bound_captions",()):
        if set([*caption["wire"],caption["source_text"]]) & set(inputs):
            errors.append({"page":caption["page"],"reason":"Removed native caption still reached collection"})
    if errors:
        scope["source_binding_errors"] = errors


def verify_final_caption_layout(folder, evidence, planned):
    write(folder / "caption-layout-final-pass.json", evidence)
    if evidence["errors"] or (planned is not None and evidence != planned):
        raise ValueError("Caption layout proof is incomplete or changed during the final pass")


def live_candidates(source, folder, working, pages, accent, api, layout, replacements, repairs,
                    continuation=None, collect_plan=False, subscription=None, resource=DEFAULT, *, scope,recovery=None):
    from live import bind_prose_gaps, bind_splits, make_batches, reduce_layout_units, resume_candidates

    if scope_safety(folder, scope) == "SCOPE_BLOCKED" and not collect_plan:
        raise RuntimeError("SCOPE_BLOCKED before source collection; see scope.json")
    collection = Service(folder / "collect.jsonl", "", collect=True)
    # Reuse this invocation's public layout pass to enumerate actual input.
    # The passthrough files are transient and never enter the finalizer.
    scratch = folder / "collect"
    scratch.mkdir()
    for path in with_service(collection, working, scratch, pages, accent, api, layout, resource.workers):
        if path.resolve().parent != scratch.resolve():
            raise ValueError("Unexpected collection output location")
        path.unlink(missing_ok=True)
    if collection.snapshot().get("errors") or not collection.observed:
        raise RuntimeError("Failed to enumerate live source units")
    inputs = list(collection.observed)
    if recovery and recovery.get("wire_witness"):
        from recovery import fingerprint, restore_wire_order

        sealed = recovery["wire_plan"]
        observed = inputs
        inputs = restore_wire_order(observed,collection.occurrences,sealed,recovery["wire_witness"])
        write(folder/"offline-wire-order.json",{"plan_id":sealed["plan_id"],"wire_units":len(inputs),
                    "observed_wire_sha256":fingerprint(observed),"sealed_wire_sha256":sealed["wire"],
                    "restored_order":inputs!=observed})
    pairs = bind_splits(source, repairs, inputs)
    fixed = reduce_layout_units(inputs)
    split_inputs = {item for pair in pairs for item in pair}
    ready = {s: t for s, t in fixed.items() if s not in split_inputs}
    title = next((line.source for line in replacements if line.role == "title"), None)
    logical = list(dict.fromkeys([line.source for line in replacements] + list(pairs.values())
                                + [s for s in inputs if s not in ready and s not in split_inputs]))
    if layout is not None:
        evidence = layout.evidence(logical, {int(n) - 1 for n in pages.split(",")})
        if not evidence["errors"] and (sha(source), sha(working)) != (
            layout.source_sha256, layout.staged_sha256
        ):
            evidence["errors"].append({"reason": "caption layout source or staged input changed during collection"})
        scope["caption_layout"] = evidence
    verify_bound_collection(scope, inputs)
    status = scope_safety(folder, scope, list(dict.fromkeys(inputs + logical)))
    # Keep raw layout keys, caption witnesses and occurrence counts unchanged.
    spacing, gap_proof, caption_gaps = {}, [], []
    if status == "SCOPE_SAFE" and layout is not None:
        from caption_layout import bind_caption_gaps

        excluded = {line.source for line in replacements} | set(pairs.values())
        excluded.update(s for row in evidence.get("changes", ()) for s in row.get("wire", ()))
        eligible = [s for s in logical if s not in excluded]
        spacing, gap_proof = bind_prose_gaps(source, working, scope.get("regions", {}), eligible)
        captions, caption_gaps = bind_caption_gaps(source, working, scope, inputs, eligible)
        if spacing.keys() & captions.keys():
            raise ValueError("Conflicting prose and caption spacing")
        spacing.update(captions)
        if len(set(spacing.values())) != len(spacing) or set(spacing.values()).intersection(excluded | set(inputs)):
            raise ValueError("Spacing collides with an existing source")
        logical = [spacing.get(s, s) for s in logical]
    layout_plan = {"title": title, "wire_units": len(inputs),
          "natural_language_units": len(logical), "protected_wire_units": len(ready),
          "scope_status": status,
          "source_sha256": sha(source), "selected_pages": pages,
          "joined": [{"wire": pair, "logical": text} for pair, text in pairs.items()],
          "local_lines": [{**vars(line), "box": list(line.box)} for line in replacements]}
    if gap_proof:
        layout_plan["prose_gaps"] = gap_proof
    if caption_gaps:
        layout_plan["caption_gaps"] = caption_gaps
    write(folder/"translation-plan.json",layout_plan)
    terms = None
    if status=="SCOPE_SAFE" and (collect_plan or (recovery and recovery.get('document_term_schema'))):
        literals = {line.source: list(line.literals) for line in replacements if line.literals}
        sealed_terms = (recovery or {}).get("document_terms") or {}
        revision = sealed_terms.get("revision", DOCUMENT_TERM_REVISION)
        terms = source_document_terms(source, pages, logical, layout_plan["source_sha256"],
                                      literals, revision=revision)
    if collect_plan:
        if terms is not None:
            write(folder/"document-terms.json",terms)
        write(folder/"collected-units.json", {"translate": logical, "retain": list(ready)})
        write(folder/"translation-usage.json", {"model_calls": 0, "input_tokens": 0, "output_tokens": 0})
        return None
    if status != "SCOPE_SAFE":
        raise RuntimeError("SCOPE_BLOCKED before translation or resume; see scope.json and collect.jsonl")
    policy = translation_policy(terms,logical)
    context = [{"role":"user","content":"Paper title for context: "+title}] if title else []
    batches = list(make_batches(logical))
    journal = rows = None
    database = HERE/"cache"/"siwc.sqlite3"
    if recovery:
        from diagnostics import atomic_json, read_json
        from recovery import Journal, WireOrderError, inventory, make_plan, save_root_plan

        if recovery.get("expected_plan") and terms!=recovery.get("document_terms"):
            raise WireOrderError("Recollected document terminology differs from the frozen plan")
        plan = make_plan(logical,inputs,batches,context,scope,layout_plan,policy,recovery["cache_identity"])
        if recovery.get("expected_plan") and plan["plan_id"]!=recovery["expected_plan"]:
            if not recovery.get("wire_witness"):
                raise WireOrderError("Source-bound recovery plan drifted without a trusted wire-order witness")
            raise WireOrderError("Source-bound recovery plan or scope drifted after wire-order verification")
        if subscription and subscription[1].plan_id!=recovery.get("expected_plan"):
            raise WireOrderError("Document approval did not cover the regenerated recovery plan")
        rows = inventory(database,plan,policy,checkpoints=recovery["checkpoints"])
        if recovery.get("expected_plan"):
            atomic_json(folder/"approved-plan.json",plan)
        else:
            if terms is not None:
                atomic_json(folder/"document-terms.json",terms)
                if read_json(folder/"document-terms.json",16*1024*1024)!=terms:
                    raise WireOrderError("Document terminology did not survive durable readback")
            save_root_plan(folder,recovery["task_identity"],plan,inputs,collection.occurrences,policy)
        journal = Journal(folder,plan,rows,recovery["prior_usage"])
    if continuation:
        all_translations, reuse = resume_candidates(source, HERE/"work", continuation, logical, policy)
        usage = {"model_calls": 0, "input_tokens": 0, "output_tokens": 0,
                 "local_repairs": len(continuation["local_repairs"]), **reuse}
        from recovery import make_plan, reviewed_identity
        identity = reviewed_identity(layout_plan["source_sha256"], continuation)
        frozen = make_plan(logical,inputs,batches,context,scope,layout_plan,policy,identity)
        write(folder/"approved-plan.json", frozen)
        write(folder/"continuation.json", continuation)
        write(folder/"reviewed.json", all_translations)
        write(folder/"translation-usage.json", usage)
    elif recovery and not recovery["online"]:
        from recovery import ZERO

        if len(rows["reviewed"])!=len(logical):
            raise ValueError("Offline continuation needs every reviewed candidate")
        all_translations = {source:rows["reviewed"][key] for source,key in zip(logical,plan["keys"],strict=True)}
        usage = {**ZERO,"reused_reviewed":len(all_translations),"backend":recovery["cache_identity"]["backend"]}
        write(folder/"reviewed.json",all_translations)
        write(folder/"translation-usage.json",usage)
    else:
        from siwc_backend import SubscriptionBackend

        if subscription is None:
            raise ValueError("Subscription translation requires approval for this document")
        sessions, approval = subscription
        approval.check(sessions, sha(source), folder.name)
        budget(folder, "codex_translation", target=HERE, resource=resource)
        if resource is LOW_MEMORY:
            budget(folder, "layout_precheck", target=HERE, resource=resource)
        backend = SubscriptionBackend(sessions, approval, policy)
        if recovery and backend.cache_identity!=recovery["cache_identity"]:
            raise ValueError("Authorized backend identity changed")
        candidates = CodexCandidates(backend,policy,database,folder/"model-events.jsonl",journal=journal)
        all_translations, failures = {}, {}
        try:
            for number,batch in enumerate(batches,1):
                if journal:
                    journal.batch = number
                    journal.checkpoint()
                accepted, rejected = candidates.translate(batch, context)
                all_translations.update(accepted)
                failures.update(rejected)
                write(folder/"reviewed.json", all_translations)
                if failures:
                    write(folder/"rejected.json", failures)
        except AdapterError as error:
            detail = getattr(error,"diagnostic",{})
            write_failure(folder,detail.get("error_category","candidate_validation"),
                          getattr(error,"stage","worker"),batch=number,detail=detail)
            raise
        finally:
            usage = {"input_tokens": 0, "output_tokens": 0, **candidates.counts,
                     "model_calls": backend.requests, "model_calls_without_usage": backend.requests_without_usage,
                     "backend": backend.cache_identity["backend"]}
            if journal:
                from recovery import totals

                usage.update(totals(journal.entries))
            write(folder/"translation-usage.json", usage)
        if failures:
            require_document_term_audit(folder,logical,all_translations,policy,failures)
            write_failure(folder,"candidate_validation","reviewed")
            raise RuntimeError(f"{len(failures)} source units remain rejected; see rejected.json")
    require_document_term_audit(folder,logical,all_translations,policy,{})
    ready.update((s, all_translations[spacing.get(s, s)]) for s in inputs if s not in ready and s not in split_inputs)
    for (first, second), logical_source in pairs.items():
        left, right = all_translations[logical_source].split("{paperbridge_join}")
        ready[first], ready[second] = left.strip(), right.strip()
        validate(first, ready[first])
        validate(second, ready[second])
    write(folder/"validated-wire.json", ready)
    return ready, all_translations, usage


def run(source, profile, folder, probe_pages=None, accent=None, live=False, repairs=(), continuation=None,
        collect_plan=False, subscription=None, bound_regions=(), resource=DEFAULT, *,recovery=None,optimize_pdf=False):
    import pymupdf

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    stage_assets()
    if resource is LOW_MEMORY:
        budget(folder, "model_load", target=HERE, resource=resource)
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
        scope_diagnostics = []
        caption_bindings = [item for item in bound_regions if item["role"]=="table_caption"]
        visual_bindings = [item for item in bound_regions if item["role"]!="table_caption"]
        plans, whole, appendix, uncertain, refusals, captions = prepare(
            source, working, layout, bound_regions=visual_bindings,
            region_evidence=region_evidence, diagnostics=scope_diagnostics)
        caption_proof = []
        if live:
            from live import prepare_lines

            live_input = folder/"live-input.pdf"
            front_matter = {}
            replacements = prepare_lines(source,working,live_input,plans,front_receipt=front_matter,
                                         caption_bindings=caption_bindings,caption_evidence=caption_proof)
            working = live_input
        scope = {
            "regions": {n: [{"role": role, "rect": list(box)} for role, box, _ in items]
                        for n, items in plans.items()},
            "bibliography_only_pages": whole, "appendix_starts": appendix,
            "bibliography_ambiguous": uncertain, "refused": refusals, "captions": captions,
            "diagnostics": scope_diagnostics,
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
        if caption_proof:
            scope["source_bound_captions"] = caption_proof
        write(folder / "scope.json", scope)
        bibliography = ""
        pages = ",".join(str(n) for n in range(1, page_count+1) if n not in whole)
        accent = accent or "[ˆ]"
        from caption_decorations import clear_caption_underlines
        from caption_layout import CaptionLayout

        working, scope["caption_decorations"] = clear_caption_underlines(
            source, working, folder / "caption-input.pdf", plans)
        if not live and scope["caption_decorations"]["errors"]:
            write(folder / "scope.json", scope)
            raise ValueError("Native caption decorations could not be safely removed")
        layout = CaptionLayout(layout, source, working, plans, sha(source), sha(working))
        write(folder / "scope.json", scope)
    all_translations = {}
    supplied = None
    if live:
        if resource is LOW_MEMORY:
            budget(folder, "planning", target=HERE, resource=resource)
        collected = live_candidates(source, folder, working, pages, accent, api,
                                    layout, replacements, repairs, continuation, collect_plan, subscription, resource,
                                    scope=scope,recovery=recovery)
        if collect_plan:
            return
        supplied, all_translations, usage = collected
        if layout is not None:
            if (sha(source), sha(working)) != (layout.source_sha256, layout.staged_sha256):
                raise ValueError("Caption layout source or staged input changed after collection")
            layout.reset()
    if live or resource is LOW_MEMORY:
        budget(folder, "layout", target=HERE, resource=resource)
    service = Service(folder / "endpoint.jsonl", bibliography, supplied=supplied)
    output = folder / "pdf"
    output.mkdir()
    try:
        paths = with_service(service, working, output, pages, accent, api, layout, resource.workers)
    finally:
        write(folder / "requests.json", service.snapshot())
    if service.snapshot().get("errors") or not service.snapshot().get("units"):
        raise RuntimeError("The loopback translator recorded failed or missing requests")
    if live and set(service.observed) != set(supplied):
        raise ValueError("Some reviewed input was not used in the final PDF pass")
    if layout is not None:
        caption_evidence = layout.evidence(service.observed, {int(n) - 1 for n in pages.split(",")})
        verify_final_caption_layout(folder, caption_evidence, scope.get("caption_layout"))
    for path in paths:
        if path.resolve().parent != output.resolve() or not path.is_file():
            raise ValueError("Upstream output missing or outside task directory")
        with pymupdf.open(path) as pdf:
            if len(pdf) != page_count:
                raise ValueError(f"Unexpected page count in {path.name}: {len(pdf)}")
    if not probe_pages:
        from preserve import finish, reviewed_native_regions

        separator = "-" if live else ".TEST_ONLY."
        outputs = tuple(output / f"{source.stem}{separator}{kind}.pdf" for kind in ("zh", "en-zh"))
        finish(paths[0], source, plans, whole, outputs, folder, refusals,
               live=live, lines=replacements, candidates=all_translations,
               native_regions=reviewed_native_regions(scope),
               **({"lossless_resource": resource} if optimize_pdf else {}))
    else:
        outputs = []
        for kind, path in zip(("zh", "en-zh"), paths, strict=True):
            name = output / f"{source.stem}.TEST_ONLY.{kind}.pdf"
            path.rename(name)
            outputs.append(name)
    files = {}
    for kind, name in zip(("zh", "en-zh"), outputs, strict=True):
        files[kind] = {"path": str(name), "sha256": sha(name), "bytes": name.stat().st_size}
    result = {
        "status": "REAL_LAYOUT_PRODUCED" if live else "TEST_ONLY_LAYOUT_PRODUCED",
        "source": str(source), "source_sha256": sha(source),
        "versions": {pkg: version(pkg) for pkg in ("BabelDOC", "pdf2zh-next", "PyMuPDF", "pypdf")},
        "page_scope": pages, "bibliography_bypass": whole,
        "resource_mode": resource.name,
        "requests": service.snapshot(), "files": files, "real_model_calls": usage.get("model_calls", 0),
        "task_options": {"split_repairs": len(repairs), "reviewed_continuation": bool(continuation)},
        "transform": ("ChatGPT-plan translation and review" if subscription else
                      "source-bound offline review" if live else "deterministic CJK substitution"),
    }
    if optimize_pdf:
        result["task_options"]["pdf_optimization"] = PDF_OPTIMIZATION
    if not probe_pages:
        from pdf_readback import layout_inputs
        result["layout_receipt_schema"] = 3
        result["readback_inputs"] = layout_inputs(folder, live)
        result["finishing_sha256"] = sha(folder / "finishing.json")
        audit = folder / "document-term-audit.json"
        if not live:
            atomic_json(audit, {"schema": 1, "policy": "deterministic-layout-fixture", "units": 0,
                                "reviewed": 0, "candidate_sha256": fingerprint([]), "findings": [],
                                "unresolved_units": [], "status": "CHECKED"})
        if not audit.is_file():
            raise ValueError("Layout is missing the final terminology audit receipt")
        result["document_term_audit_sha256"] = sha(audit)
    write(folder / "result.json", result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--probe-pages")
    parser.add_argument("--accent-pattern")
    parser.add_argument("--live", action="store_true", help="use academic translation scope")
    parser.add_argument("--siwc-model", nargs="?", const="",
                        help="use ChatGPT plan usage, optionally with an explicit model")
    parser.add_argument("--reasoning-effort", choices=("default", "low", "high"),
                        help="use the service default or a qualified explicit setting")
    parser.add_argument("--repairs", type=Path, help="optional source-bound wire-split evidence")
    parser.add_argument("--protect-regions", type=Path, help="reviewed boundaries for current original-region refusals")
    parser.add_argument("--reviewed-continuation", type=Path,
                        help="finish an earlier rejected run with source-bound local review and no model calls")
    parser.add_argument("--continue-from", help="derive a new SIWC recovery task from the last task in its chain")
    parser.add_argument("--offline-only", action="store_true", help="refuse recovery unless all reviews are present")
    parser.add_argument("--collect-plan", action="store_true",
                        help="enumerate the live translation plan without calling a model or publishing a PDF")
    parser.add_argument("--low-memory", action="store_true", help="opt into the experimental low-memory budgets")
    parser.add_argument("--optimize-pdf", action="store_true",
                        help="try verified lossless size optimization after layout")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    with ExitStack() as stack:
        return execute(args,parser,stack)


def execute(args,parser,stack):
    from diagnostics import atomic_json, read_json
    from recovery import (Chain, LIMIT, WIRE_ORDER_SCHEMA, ZERO, WireOrderError, combined, exclusive,
                          inventory, load_plan, loopback_only, recovery_document_terms, worker_status)

    resource = LOW_MEMORY if args.low_memory else DEFAULT
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", args.run_id):
        raise ValueError("Use a safe fresh run identity")
    folder = HERE / "work" / args.run_id
    source = args.source.resolve(strict=True)
    if args.live and (args.probe_pages or args.profile):
        parser.error("A live run uses all pages and automatic scope")
    online = args.live and not (args.collect_plan or args.reviewed_continuation or args.continue_from)
    optimize_pdf = getattr(args, "optimize_pdf", False)
    if optimize_pdf and (args.probe_pages or args.collect_plan or args.continue_from or args.reviewed_continuation):
        parser.error("--optimize-pdf is available for a new SIWC translation or a demo")
    requested_effort = getattr(args,"reasoning_effort",None)
    if requested_effort is not None and not online:
        parser.error("--reasoning-effort is only allowed for a new subscription translation")
    if requested_effort == "default":
        requested_effort = None
    if online != (args.siwc_model is not None):
        parser.error("Subscription translation requires --live and --siwc-model without an offline mode")
    if args.continue_from and (not args.live or args.collect_plan or args.reviewed_continuation
                              or args.protect_regions or args.repairs):
        parser.error("A recovery must inherit the verified prior scope and resource mode")
    if args.offline_only and not args.continue_from:
        parser.error("--offline-only requires --continue-from")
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
        material = args.reviewed_continuation.resolve(strict=True)
        raw = material.read_bytes()
        continuation = json.loads(raw.decode("utf-8-sig"))
        if not args.live or continuation["source_sha256"] != sha(source):
            parser.error("Continuation must identify the current live source")
    profile = json.loads(args.profile.read_text(encoding="utf-8")) if args.profile else None
    approval, subscription = None, None
    chain = index = config = recovery = disclosure = task_identity = None
    checkpoints = []
    prior_usage = ZERO
    if args.worker and (online or args.continue_from):
        identity = read_json(folder/"chain.json",LIMIT)
        chain = Chain(HERE/"work",identity["root_run_id"])
        stack.enter_context(exclusive(folder/".worker.lock",create=False))
        task_identity = chain.worker_identity(folder)
        config = task_identity["config"]
        if config.get("pdf_optimization") != (PDF_OPTIMIZATION if optimize_pdf else None):
            parser.error("PDF optimization option differs from the supervised task")
        index = chain.verify(active=folder.resolve()) if args.continue_from else read_json(chain.index,LIMIT)
        ancestors = [node["run_id"] for node in index["nodes"][:-1]]
        prior_usage = combined(HERE/"work",ancestors)
        for name in ancestors:
            checkpoint = HERE/"work"/name/"checkpoint.json"
            if checkpoint.is_file():
                checkpoints.append(read_json(checkpoint,LIMIT))
        online = config["online"]
    elif args.continue_from:
        chain = Chain.locate(HERE/"work",args.continue_from)
        index = stack.enter_context(chain.locked())
        parent = chain.head(index,args.continue_from)
        config = dict(parent["identity"]["config"])
        if config.get("reviewed_continuation"):
            parser.error("A local reviewed task cannot authorize subscription recovery")
        config.pop("pdf_optimization", None)
        if sha(source)!=config["cache_identity"]["source_sha256"]:
            raise ValueError("Recovery original SHA-256 changed")
        policy = translation_policy(*recovery_document_terms(chain,index,config))
        plan = load_plan(chain.plan_folder(index),policy,config["cache_identity"])
        config["expected_plan"] = plan["plan_id"]
        for node in index["nodes"]:
            checkpoint = HERE/"work"/node["run_id"]/"checkpoint.json"
            if checkpoint.is_file():
                checkpoints.append(read_json(checkpoint,LIMIT))
        rows = inventory(HERE/"cache"/"siwc.sqlite3",plan,policy,checkpoints=checkpoints)
        pending = set(plan["keys"])-rows["reviewed"].keys()
        if pending & rows["rejected"].keys():
            raise ValueError("A persisted terminal candidate rejection needs source-bound review")
        online = bool(pending)
        if online and args.offline_only:
            raise ValueError("Offline continuation needs every reviewed candidate")
        chain.wire_order(index,plan,online=online)
        config["online"] = online
        prior_usage = chain.previous(index)
        uncertain = set()
        for node in index["nodes"]:
            attempts = HERE/"work"/node["run_id"]/"attempts.json"
            if attempts.is_file():
                for row in read_json(attempts,LIMIT)["entries"]:
                    if row["state"] in ("in_flight","provider_failed"):
                        uncertain.update(pending.intersection(row["keys"]))
        identity = config["cache_identity"]
        disclosure = {"registration":identity["registration"],"binding":identity["grant"],
                      "plan_id":plan["plan_id"],"reviewed":len(rows["reviewed"]),
                      "draft_pending":len(pending & rows["drafts"].keys()),"missing":len(pending),
                      "uncertain_units":len(uncertain),"usage":prior_usage}
    elif online:
        chain = Chain(HERE/"work",args.run_id)
        stack.enter_context(chain.locked(create=True))
    if config:
        if sha(source)!=config["cache_identity"]["source_sha256"]:
            raise ValueError("Recovery original SHA-256 changed")
        resource = LOW_MEMORY if config["resource_mode"]==LOW_MEMORY.name else DEFAULT
        repairs, bound_regions = config["repairs"],config["bound_regions"]
        recovery = {**config,"checkpoints":checkpoints,"prior_usage":prior_usage,"task_identity":task_identity}
        if args.worker and args.continue_from:
            terms, logical = recovery_document_terms(chain,index,config)
            sealed = load_plan(chain.plan_folder(index),translation_policy(terms,logical),config["cache_identity"])
            if sealed["plan_id"]!=config.get("expected_plan"):
                raise WireOrderError("Recovery plan no longer agrees with preflight")
            recovery.update(wire_plan=sealed,wire_witness=chain.wire_order(index,sealed,online=online),
                            document_terms=terms)
    if args.worker and os.environ.get(MODE_ENV) != resource.name:
        parser.error("Worker resource mode disagrees with its supervisor")
    if not args.worker and folder.exists():
        raise ValueError("Use a new task identity")
    if online:
        from siwc import Sessions
        from siwc_backend import APPROVAL_ENV, decode_approval, encode_approval, production_effort, request_approval

        sessions = Sessions()
        identity = config["cache_identity"] if config else None
        model = identity["model"] if identity else args.siwc_model
        effort = identity.get("reasoning_effort") if identity else requested_effort
        if args.worker:
            approval = decode_approval(os.environ.pop(APPROVAL_ENV, ""))
            approval.check(sessions, sha(source), args.run_id)
            if (approval.model != model or approval.reasoning_effort != effort
                    or approval.cache_identity() != identity or approval.plan_id != config.get("expected_plan")
                    or (not args.continue_from and (requested_effort != effort
                                                    or args.siwc_model not in ("", model)))):
                parser.error("The worker request configuration differs from the approved configuration")
            subscription = (sessions, approval)
        else:
            if model:
                production_effort(model,effort)
            if disclosure and effort is not None:
                disclosure["reasoning_effort"] = effort
            if optimize_pdf:
                print("Verified lossless PDF size optimization requested for local layout.")
            approval = request_approval(sessions,model,sha(source),args.run_id,str(source),
                                        recovery=disclosure,setup=not bool(args.continue_from),
                                        reasoning_effort=effort)
            if config is None:
                config = {"cache_identity":approval.cache_identity(),
                          "source_path":str(source),"resource_mode":resource.name,
                          "repairs":repairs,"bound_regions":bound_regions,"online":True,
                          "wire_order_schema":WIRE_ORDER_SCHEMA,"document_term_schema":DOCUMENT_TERM_SCHEMA}
                if optimize_pdf:
                    config["pdf_optimization"] = PDF_OPTIMIZATION
    if continuation is not None:
        from recovery import reviewed_identity, reviewed_origin
        chain = Chain(HERE/"work",args.run_id)
        digest, prior = continuation["source_sha256"], continuation["prior_run"]
        config = {"cache_identity":reviewed_identity(digest,continuation), "source_path":str(source),
                  "resource_mode":resource.name, "repairs":repairs, "bound_regions":list(bound_regions),
                  "online":False, "reviewed_continuation":True, "prior_run":prior,
                  "prior_evidence":reviewed_origin(chain.work,prior,digest),
                  "continuation_path":str(material), "continuation_sha256":sha256(raw).hexdigest()}
        if args.worker:
            stack.enter_context(exclusive(folder/".worker.lock",create=False))
            if chain.worker_identity(folder)["config"] != config:
                parser.error("Reviewed continuation differs from the supervised task")
        else:
            stack.enter_context(chain.locked(create=True))
    elif not (online or args.continue_from) and (optimize_pdf or
                                               args.worker and (folder/"chain.json").exists()):
        chain = Chain(HERE/"work",args.run_id)
        config = {"cache_identity":{"source_sha256":sha(source)},"source_path":str(source),
                  "resource_mode":resource.name,"repairs":[],"bound_regions":[],"online":False,
                  "pdf_optimization":PDF_OPTIMIZATION}
        if args.worker:
            stack.enter_context(exclusive(folder/".worker.lock",create=False))
            if not optimize_pdf or chain.worker_identity(folder)["config"] != config:
                parser.error("PDF optimization option differs from the supervised task")
        else:
            stack.enter_context(chain.locked(create=True))
    if args.worker and (recovery or continuation is not None):
        snapshot_dir = folder/"approved-source"
        snapshot_dir.mkdir()
        snapshot = snapshot_dir/source.name
        shutil.copyfile(source,snapshot)
        if sha(snapshot)!=config["cache_identity"]["source_sha256"]:
            raise ValueError("The PDF changed after authorization")
        source = snapshot
        if not online:
            stack.enter_context(loopback_only())
    if args.worker:
        import multiprocessing
        multiprocessing.set_executable(str(Path(sys.executable).with_name("pythonw.exe")))
        try:
            run(source, profile, folder, args.probe_pages, args.accent_pattern, args.live, repairs, continuation,
                args.collect_plan, subscription, bound_regions, resource,recovery=recovery,
                **({"optimize_pdf": True} if optimize_pdf else {}))
        except (Exception,KeyboardInterrupt) as error:
            if args.live and not (folder/"error-summary.json").is_file():
                detail = getattr(error,"diagnostic",{})
                category = detail.get("error_category","unknown")
                stage = "layout" if (folder/"validated-wire.json").is_file() else "worker"
                if isinstance(error,WireOrderError):
                    category, stage = "recovery_plan", "planning"
                    print(f"BLOCKED: {error}",file=sys.stderr)
                elif isinstance(error,KeyboardInterrupt):
                    category = "cancelled"
                elif isinstance(error,RuntimeError) and str(error).startswith("RESOURCE_BLOCKED"):
                    category = "resource_gate"
                write_failure(folder,category,stage,detail=detail)
            if args.live:
                raise SystemExit("BLOCKED: see structured task diagnostics") from None
            raise
        return 0
    folder.mkdir(parents=True, exist_ok=False)
    if chain:
        index = chain.begin(folder,config,index)
    if disclosure:
        atomic_json(folder/"recovery-preflight.json",{"schema":1,"plan_id":disclosure["plan_id"],
                    "reviewed":disclosure["reviewed"],"drafts":disclosure["reviewed"]+disclosure["draft_pending"],
                    "missing":disclosure["missing"],"unresolved_dispatched_units":disclosure["uncertain_units"]})
    # Set the child home before any upstream package is imported.
    os.environ.update(child_environment())
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        os.environ.pop(key, None)
    os.environ["NO_PROXY"] = "localhost,127.0.0.1"
    local_packages = HERE / ".venv/Lib/site-packages"
    os.environ["PYTHONPATH"] = str(local_packages) + os.pathsep + str(PROJECT)
    command = [sys._base_executable, "-X", "utf8", "-B", "-u", str(Path(__file__).resolve()),
               *sys.argv[1:], "--worker"]
    if approval:
        os.environ[APPROVAL_ENV] = encode_approval(approval)
    try:
        ok = supervise(folder,command,target=HERE,deadline=3600 if args.live else 900,resource=resource)
        if chain:
            worker_status(folder,"layout_ready" if ok else "interrupted",previous=prior_usage)
            chain.finish(index,folder)
        return 0 if ok else 2
    finally:
        if approval:
            os.environ.pop(APPROVAL_ENV, None)


if __name__ == "__main__":
    from recovery import WireOrderError
    from siwc import SIWCError

    try:
        raise SystemExit(main())
    except (SIWCError,WireOrderError) as error:
        raise SystemExit(f"BLOCKED: {error}") from None
