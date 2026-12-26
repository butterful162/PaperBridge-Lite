"""Supervised PaperBridge-Lite personal Codex CLI translation."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from hashlib import file_digest, sha256
from importlib.metadata import version
import json
import logging
import math
import os
import product_paths as _pb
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
from personal_cli import (APPROVAL_ENV, BACKEND, CACHE, Approval, PersonalCodexBackend,
                          bind_policy_identity, request_approval, request_identity, root_settings)
from personal_runtime import bind_assets, packages
from pdf_optimization_receipt import ALGORITHM as PDF_OPTIMIZATION
from service import (formula_pairs, CodexCandidates, LitePolicy, MARKERS, POLICY_VERSION, Service, dimension_pair,
                     dimension_signature, fingerprint, normalized, validate)


def sha(path):
    with path.open("rb") as data:
        return file_digest(data, "sha256").hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def translation_policy(terms=None, logical=None, *, identity=None):
    policy = LitePolicy(PROJECT/"translation-instructions.txt",PROJECT/"cv-glossary.json")
    if terms is not None:
        policy.bind_document_terms(terms,logical)
    return bind_policy_identity(policy, identity or {})


def source_document_terms(source, pages, logical, source_sha256, caption_literals=None, *,
                          revision=DOCUMENT_TERM_REVISION):
    base_policy = LitePolicy(PROJECT/"translation-instructions.txt",PROJECT/"cv-glossary.json")
    tracked, embedded = base_policy.spacing_patterns()
    record = source_bound(logical,source_sha256,MARKERS.pattern,source,pages,
                          tracked_patterns=tracked,embedded_pattern=embedded,revision=revision)
    if caption_literals:
        record["caption_literals"] = caption_literals
    return record


def paper_scope(layout, scope, inputs, logical, batches, terms, resource):
    from recovery import scope_identity

    data = {"source_sha256":layout["source_sha256"],"scope":fingerprint(scope_identity(scope)),
            "status":layout["scope_status"],"wire":fingerprint(sorted(inputs)),
            "logical":fingerprint(sorted(logical)),"batches":[len(batch) for batch in batches],
            "resource_mode":resource.name,"quality":POLICY_VERSION,
            "wire_identifiers":fingerprint((terms or {}).get("wire_identifiers",{})),
            "identifier_review":terms.get("wire_identifier_review",[]) if terms is not None else []}
    if terms and terms.get("wire_spacing"):
        data["wire_spacing"] = fingerprint(terms["wire_spacing"])
    return data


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


def require_document_term_audit(folder, logical, translations, policy, failures, *, originals=()):
    if policy.document_terms is None:
        return
    base = {"schema":1,"policy":policy.fingerprint,"units":len(logical),"reviewed":len(translations),
            "candidate_sha256":fingerprint([(source,translations.get(source)) for source in logical])}
    if originals:
        base["original_units"]=[i+1 for i,s in enumerate(logical) if s in originals]
    audit = None
    try:
        if not failures and (set(logical)-set(originals)!=translations.keys() or any(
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
    os.environ.update(USERPROFILE=str(_pb.HOME), HOME=str(_pb.HOME))
    try:
        bind_assets()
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


def with_service(service, source, output, pages, accent, api, layout, workers=2, *, pin=False):
    token = secrets.token_hex(24)
    with LocalServer(service, token, port=0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with ExitStack() as network:
                if pin:
                    from recovery import loopback_only
                    network.enter_context(loopback_only(port=server.server_port))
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
    api_job = (recovery or {}).get("api_job")
    for path in with_service(collection, working, scratch, pages, accent, api, layout, resource.workers,
                             **({"pin":True} if api_job else {})):
        if path.resolve().parent != scratch.resolve():
            raise ValueError("Unexpected collection output location")
        path.unlink(missing_ok=True)
    if collection.snapshot().get("errors") or not collection.observed:
        raise RuntimeError("Failed to enumerate live source units")
    inputs = list(collection.observed)
    if api_job and api_job.get("witness"):
        from recovery import restore_wire_order
        inputs = restore_wire_order(inputs,collection.occurrences,{},dict(api_job["witness"],schema=1))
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
    verify_bound_collection(scope,inputs)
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
          "local_lines": [{**{k:v for k,v in vars(line).items() if k!="literals" or v},
                           "box":list(line.box)} for line in replacements]}
    if scope.get("retained_pages"):
        layout_plan["retained_pages"] = [r["page"] for r in scope["retained_pages"]]
    if gap_proof:
        layout_plan["prose_gaps"] = gap_proof
    if caption_gaps:
        layout_plan["caption_gaps"] = caption_gaps
    write(folder/"translation-plan.json",layout_plan)
    terms = None
    literals = {}
    if status=="SCOPE_SAFE" and (collect_plan or (recovery and recovery.get('document_term_schema'))):
        literals = {line.source:list(line.literals) for line in replacements if getattr(line,"literals",())}
        sealed_rev = (recovery.get("document_terms") or {}).get("revision", DOCUMENT_TERM_REVISION) if recovery else DOCUMENT_TERM_REVISION
        terms = source_document_terms(source,pages,logical,layout_plan["source_sha256"],literals,revision=sealed_rev)
    batches = list(make_batches(logical))
    if api_job and status=="SCOPE_SAFE":
        from api_layout import capture
        capture(folder,working,scope,layout_plan,inputs,collection.occurrences,logical,terms,api_job)
    if collect_plan:
        if terms is not None:
            write(folder/"document-terms.json",terms)
        write(folder/"collected-units.json", {"translate": logical, "retain": list(ready)})
        write(folder/"paper-scope.json",paper_scope(layout_plan,scope,inputs,logical,batches,terms,resource))
        write(folder/"translation-usage.json", {"model_calls": 0, "input_tokens": 0, "output_tokens": 0})
        return None
    if status != "SCOPE_SAFE":
        raise RuntimeError("SCOPE_BLOCKED before translation or resume; see scope.json and collect.jsonl")
    identity = recovery["cache_identity"] if recovery and not api_job else {}
    policy = translation_policy(terms,logical,identity=identity)
    context = [{"role":"user","content":"Paper title for context: "+title}] if title else []
    journal = rows = None
    database = CACHE
    if recovery and not api_job:
        from diagnostics import atomic_json, read_json
        from recovery import Journal, WireOrderError, inventory, make_plan, save_root_plan

        if identity.get("single_batch") and len(batches)!=1:
            raise WireOrderError("The approved single-batch trial collected a different batch count")
        prepared = recovery.get("paper_contract")
        if prepared and paper_scope(layout_plan,scope,inputs,logical,batches,terms,resource)!=prepared["scope"]:
            raise WireOrderError("The paper scope, membership or batch sizes changed after approval")
        if recovery.get("expected_plan") and terms!=recovery.get("document_terms"):
            raise WireOrderError("Recollected document terminology differs from the frozen plan")
        plan = make_plan(logical,inputs,batches,context,scope,layout_plan,policy,recovery["cache_identity"])
        if recovery.get("expected_plan") and plan["plan_id"]!=recovery["expected_plan"]:
            if not recovery.get("wire_witness"):
                raise WireOrderError("Source-bound recovery plan drifted without a trusted wire-order witness")
            raise WireOrderError("Source-bound recovery plan or scope drifted after wire-order verification")
        if recovery.get("expected_plan") and subscription is not None:
            if not prepared or prepared.get("resume",{}).get("plan")!=plan["plan_id"]:
                raise WireOrderError("Online continuation requires the sealed GUI recovery plan")
        pending_repairs={}
        if recovery.get("repair_cache"):
            from gui_recovery import prior_inventory,repair_records,seed_cache
            ancestors=recovery["ancestor_index"]
            rows=prior_inventory(database,folder.parent,ancestors,plan,policy)
            pending_repairs=repair_records(folder.parent,ancestors,plan,rows)
        else:
            rows = inventory(database,plan,policy,checkpoints=recovery["checkpoints"])
        if recovery.get("expected_plan"):
            if subscription is not None:
                saved=recovery["checkpoints"][-1]["persisted"]
                if any(set(rows[k])!=set(saved[k]) for k in rows):
                    raise WireOrderError("Candidate inventory changed since confirmation")
            if terms is not None:
                atomic_json(folder/"document-terms.json",terms)
            atomic_json(folder/"approved-plan.json",plan)
        else:
            if terms is not None:
                atomic_json(folder/"document-terms.json",terms)
                if read_json(folder/"document-terms.json",16*1024*1024)!=terms:
                    raise WireOrderError("Document terminology did not survive durable readback")
            save_root_plan(folder,recovery["task_identity"],plan,inputs,collection.occurrences,policy)
        if recovery.get("repair_cache"):
            database=seed_cache(folder,rows)
            rows=inventory(database,plan,policy)
        journal = Journal(folder,plan,rows,recovery["prior_usage"])
    if api_job:
        from api_layout import reviewed
        all_translations,usage = reviewed(folder,api_job,logical,policy)
    elif continuation:
        all_translations, reuse = resume_candidates(source, _pb.WORK, continuation, logical, policy)
        usage = {"model_calls": 0, "input_tokens": 0, "output_tokens": 0,
                 "local_repairs": len(continuation["local_repairs"]), **reuse}
        write(folder/"continuation.json", continuation)
        write(folder/"reviewed.json", all_translations)
        write(folder/"translation-usage.json", usage)
    elif recovery and not recovery["online"]:
        from recovery import ZERO

        originals=recovery.get("originals",[])
        if "manual_edits" in recovery:
            from retained import verify_choice,checked_edits
            edits=checked_edits(plan,policy,recovery["manual_edits"])
            verify_choice(plan,rows,pending_repairs,originals,edits)
            rows["reviewed"].update(edits)  # In-memory layout only. Never write edits to model cache.
            if originals:
                atomic_json(folder/"retained-units.json",originals)
        elif len(rows["reviewed"])!=len(logical):
            raise ValueError("Offline continuation needs every reviewed candidate")
        if (parent_reviewed := recovery.get("parent_reviewed")) is not None:
            all_translations = {source: parent_reviewed[source] for source in logical}
            for source_text, target_text in all_translations.items():
                validate(source_text, target_text)
        else:
            all_translations = {source:rows["reviewed"][key] for source,key in zip(logical,plan["keys"],strict=True) if key in rows["reviewed"]}
        if repair_spec := recovery.get("offline_repair"):
            from offline_repair import apply_edits

            all_translations, applied_edits = apply_edits(all_translations, logical, repair_spec)
            usage = {**ZERO, "reused_reviewed": len(all_translations) - len(applied_edits),
                     "offline_repair_edits": len(applied_edits), "backend": recovery["cache_identity"]["backend"]}
            audit_terms = source_document_terms(source, pages, logical, layout_plan["source_sha256"], literals,
                                                revision=DOCUMENT_TERM_REVISION)
            policy = translation_policy(audit_terms, logical, identity=identity)
            recovery["offline_repair_meta"] = {
                "applied_edits": applied_edits,
                "audit_terms_revision": audit_terms["revision"],
                "parent_reviewed_sha256": repair_spec["reviewed_sha256"],
            }
        else:
            usage = {**ZERO,"reused_reviewed":len(all_translations),"backend":recovery["cache_identity"]["backend"]}
        write(folder/"reviewed.json",all_translations)
        write(folder/"translation-usage.json",usage)
    else:
        if subscription is None:
            raise ValueError("Native Codex CLI translation requires approval for this document")
        backend, approval = subscription
        budget(folder, "codex_translation", target=HERE, resource=resource)
        if resource is LOW_MEMORY:
            budget(folder, "layout_precheck", target=HERE, resource=resource)
        identity = request_identity(backend,sha(source),folder.name,single_batch=identity.get("single_batch",False),
                                    paper_contract=recovery.get("paper_contract") if recovery else None)
        approval.check(identity,folder.name)
        backend.bind(approval,identity,policy)
        backend.retry_limit=recovery.get("paper_contract",{}).get("retries",0)
        backend.strategy=recovery.get("paper_contract",{}).get("strategy","full")
        candidate_type=CodexCandidates
        if recovery and recovery.get("expected_plan"):
            from gui_recovery import same_cli, ResumedCandidates
            same_cli(recovery["cache_identity"],backend.cache_identity)
            candidate_type=ResumedCandidates
            backend.dispatch_limit-=recovery["prior_usage"]["model_calls"]
        elif not recovery or backend.cache_identity!=recovery["cache_identity"]:
            raise ValueError("Authorized backend identity changed")
        candidates = candidate_type(backend,policy,database,folder/"model-events.jsonl",journal=journal)
        if recovery.get("repair_cache"):
            candidates.pending_repairs=pending_repairs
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
    originals=[logical[u["unit"]-1] for u in (recovery or {}).get("originals",[])]
    require_document_term_audit(folder,logical,all_translations,policy,{},originals=originals)
    # Passthrough is for the typesetter only. Never add it to reviewed.json or a cache.
    for s in originals:
        validate(s,s)
        all_translations[s]=s
    ready.update((s, all_translations[spacing.get(s, s)]) for s in inputs if s not in ready and s not in split_inputs)
    allowed = formula_pairs(api_job["binding"],all_translations) if api_job else ()
    for (first, second), logical_source in pairs.items():
        left, right = all_translations[logical_source].split("{paperbridge_join}")
        ready[first], ready[second] = left.strip(), right.strip()
        validate(first, ready[first],formula=(first,ready[first]) in allowed and api_job["binding"]["formula_policy"])
        validate(second, ready[second],formula=(second,ready[second]) in allowed and api_job["binding"]["formula_policy"])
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
    retained = []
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
            region_evidence=region_evidence, diagnostics=scope_diagnostics,
            retained=retained if live and not bound_regions else None)
        kept = [item["page"] for item in retained]
        caption_proof = []
        if live:
            from live import prepare_lines

            live_input = folder/"live-input.pdf"
            front_matter = {}
            replacements = prepare_lines(source,working,live_input,plans,front_receipt=front_matter,
                                         caption_bindings=caption_bindings,caption_evidence=caption_proof,retained=kept)
            working = live_input
        scope = {
            "regions": {n: [{"role": role, "rect": list(box)} for role, box, _ in items]
                        for n, items in plans.items()},
            "bibliography_only_pages": whole, "appendix_starts": appendix,
            "bibliography_ambiguous": uncertain, "refused": refusals, "captions": captions,
            "diagnostics": scope_diagnostics,
            "front_matter": front_matter,
        }
        if retained:
            scope["retained_pages"] = retained
            whole = sorted(whole + kept)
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
    if (recovery or {}).get("api_job"):
        binding = recovery["api_job"]["binding"]
        from live import wire_formula_pairs
        service.formula_pairs = wire_formula_pairs(folder, source, binding, all_translations, supplied)
        service.formula_policy = binding.get("formula_policy")
    output = folder / "pdf"
    output.mkdir()
    try:
        api_job = (recovery or {}).get("api_job")
        paths = with_service(service, working, output, pages, accent, api, layout, resource.workers,
                             **({"pin":True} if api_job else {}))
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

        test_api = api_job and api_job["binding"]["test_only"]
        separator = "-" if live and not test_api else ".TEST_ONLY."
        originals=(recovery or {}).get("originals",[])
        if retained or originals:
            separator = "-partial" + separator
        outputs = tuple(output / f"{source.stem}{separator}{kind}.pdf" for kind in ("zh", "en-zh"))
        native_math = (recovery or {}).get("native_inline_math")
        proof = finish(paths[0], source, plans, whole, outputs, folder, refusals,
                       live=live, lines=replacements, candidates=all_translations,
                       retained=kept, strict_links=region_evidence, originals=originals,
                       native_regions=reviewed_native_regions(scope), native_math=native_math,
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
        "page_scope": pages, "bibliography_bypass": [n for n in whole if not retained or n not in kept],
        **({"partial_translation":True,"retained_pages":kept} if retained else {}),
        "resource_mode": resource.name,
        "requests": service.snapshot(), "files": files, "real_model_calls": usage.get("model_calls", 0),
        "task_options": {"split_repairs": len(repairs), "reviewed_continuation": bool(continuation)},
        "transform": ("Codex CLI translation and review" if subscription else
                      "source-bound offline repair" if (recovery or {}).get("offline_repair") else
                      "source-bound offline review" if live else "deterministic CJK substitution"),
    }
    if not probe_pages and originals:
        result.update(partial_translation=True,retained_units=originals,
                      transform="offline partial layout with original English units")
    if api_job:
        result.update(backend="api-chat-v1",transform="API reviewed cache / offline layout",
                      api_binding=api_job["binding"])
        if api_job["binding"]["test_only"]:
            result.update(status="TEST_ONLY_LAYOUT_PRODUCED",transform="TEST_ONLY API replay / offline layout")
    if optimize_pdf:
        result["task_options"]["pdf_optimization"] = PDF_OPTIMIZATION
    if not probe_pages:
        from pdf_readback import layout_inputs
        result["layout_receipt_schema"] = 3
        result["readback_inputs"] = layout_inputs(folder, live)
        result["finishing_sha256"] = sha(folder / "finishing.json")
    if not probe_pages and live:
        audit = folder / "document-term-audit.json"
        if not audit.is_file():
            raise ValueError("Live layout is missing the final terminology audit receipt")
        result["document_term_audit_sha256"] = sha(audit)
    if not probe_pages and native_math:
        audit = folder/"document-term-audit.json"
        report = folder/"native-inline-math.json"
        write(report, {"binding":native_math,"layout_id":fingerprint(native_math),"proof":proof,
                       "candidate_sha256":json.loads(audit.read_bytes())["candidate_sha256"]})
        result["native_inline_math_sha256"] = sha(report)
        result["document_term_audit_sha256"] = sha(audit)
    if not probe_pages and (repair_spec := (recovery or {}).get("offline_repair")):
        audit = folder/"document-term-audit.json"
        report = folder/"offline-repair.json"
        meta = (recovery or {}).get("offline_repair_meta", {})
        write(report, {
            "binding": repair_spec,
            "repair_id": fingerprint(repair_spec),
            "applied_edits": meta.get("applied_edits", []),
            "audit_terms_revision": meta.get("audit_terms_revision", DOCUMENT_TERM_REVISION),
            "parent_reviewed_sha256": meta.get("parent_reviewed_sha256", repair_spec["reviewed_sha256"]),
            "candidate_sha256": json.loads(audit.read_bytes())["candidate_sha256"],
        })
        result["offline_repair_sha256"] = sha(report)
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
    parser.add_argument("--codex-cli", action="store_true", help="use the existing Codex CLI ChatGPT login")
    parser.add_argument("--model", help="model listed in the local Codex CLI catalog")
    parser.add_argument("--reasoning-effort", choices=("default", "low", "medium", "high", "xhigh"),
                        help="use the personal default or a locally listed CLI setting")
    parser.add_argument("--single-batch", action="store_true", help="cap a single-batch trial at four CLI dispatches")
    parser.add_argument("--gui-ticket",nargs=2,help=argparse.SUPPRESS)
    parser.add_argument("--paper-contract", type=Path, help="bind a prepared paper scope to the native SEND")
    parser.add_argument("--repairs", type=Path, help="optional source-bound wire-split evidence")
    parser.add_argument("--protect-regions", type=Path, help="reviewed boundaries for current original-region refusals")
    parser.add_argument("--reviewed-continuation", type=Path,
                        help="finish an earlier rejected run with source-bound local review and no model calls")
    parser.add_argument("--continue-from", help="derive a new offline recovery task from the last task in its chain")
    parser.add_argument("--offline-only", action="store_true", help="refuse recovery unless all reviews are present")
    parser.add_argument("--native-inline-math", type=Path, help="restore a source-bound fraction in an offline layout")
    parser.add_argument("--offline-repair", type=Path,
                        help="derive a traceable offline repair layout from a completed parent task")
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
                          hash_file, inventory, load_plan, loopback_only, recovery_document_terms,
                          run_path, worker_status)

    resource = LOW_MEMORY if args.low_memory else DEFAULT
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", args.run_id):
        raise ValueError("Use a safe fresh run identity")
    folder = _pb.WORK / args.run_id
    source = args.source.resolve(strict=True)
    if args.live and (args.probe_pages or args.profile):
        parser.error("A live run uses all pages and automatic scope")
    from api_release import cli_route
    if (not args.low_memory or args.continue_from or
            (not args.collect_plan and not cli_route(HERE,Path(__file__).resolve(),sys.argv[1:]))):
        parser.error("PaperBridge-Lite requires offline planning or a bound GUI run")
    online = args.live and not (args.collect_plan or args.reviewed_continuation or args.continue_from)
    optimize_pdf = getattr(args, "optimize_pdf", False)
    if optimize_pdf and (args.probe_pages or args.collect_plan or args.continue_from):
        parser.error("--optimize-pdf requires a new completed-layout run")
    requested_effort = getattr(args,"reasoning_effort",None)
    single_batch = getattr(args,"single_batch",False)
    paper_contract_path = getattr(args,"paper_contract",None)
    gui_ticket = getattr(args,"gui_ticket",None)
    if gui_ticket and not (args.live and args.codex_cli and paper_contract_path and args.low_memory
                           and not args.collect_plan and not args.continue_from and not args.single_batch):
        parser.error("Invalid GUI binding")
    if paper_contract_path and (not online or single_batch):
        raise ValueError("A prepared paper uses the normal new multibatch entry")
    if (requested_effort is not None or args.model is not None or single_batch) and not online:
        parser.error("Model configuration is only allowed for a new Codex CLI translation")
    if requested_effort == "default":
        requested_effort = None
    if online != args.codex_cli:
        parser.error("Codex CLI translation requires --live and --codex-cli without an offline mode")
    if args.continue_from and (not args.live or args.collect_plan or args.reviewed_continuation
                              or args.protect_regions or args.repairs):
        parser.error("A recovery must inherit the verified prior scope and resource mode")
    if args.offline_only and not args.continue_from:
        parser.error("--offline-only requires --continue-from")
    native_math_path = getattr(args,"native_inline_math",None)
    offline_repair_path = getattr(args,"offline_repair",None)
    if native_math_path and not (args.continue_from and args.offline_only):
        parser.error("Native inline math repair requires an offline continuation")
    if offline_repair_path and not (args.continue_from and args.offline_only):
        parser.error("Offline repair requires an offline continuation")
    if native_math_path and offline_repair_path:
        parser.error("Choose either --native-inline-math or --offline-repair for one continuation")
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
    chain = index = config = recovery = disclosure = task_identity = None
    checkpoints = []
    prior_usage = ZERO
    # Only the existing release-checked GUI route can supply a bound successor.
    # Direct --continue-from remains disallowed in this candidate.
    resume = read_json(paper_contract_path,LIMIT).get("resume") if gui_ticket else None
    parent_run = resume["parent"] if resume else args.continue_from
    if args.worker and (online or parent_run):
        identity = read_json(folder/"chain.json",LIMIT)
        chain = Chain(_pb.WORK,identity["root_run_id"])
        stack.enter_context(exclusive(folder/".worker.lock",create=False))
        task_identity = chain.worker_identity(folder)
        config = task_identity["config"]
        index = chain.verify(active=folder.resolve()) if parent_run else read_json(chain.index,LIMIT)
        ancestors = [node["run_id"] for node in index["nodes"][:-1]]
        prior_usage = combined(_pb.WORK,ancestors)
        for name in ancestors:
            checkpoint = _pb.WORK/name/"checkpoint.json"
            if checkpoint.is_file():
                checkpoints.append(read_json(checkpoint,LIMIT))
        online = config["online"]
    elif parent_run:
        chain = Chain.locate(_pb.WORK,parent_run)
        if (run_path(_pb.WORK,parent_run)/"api-approval.json").exists():
            raise ValueError("Use api status or api resume for API tasks")
        index = stack.enter_context(chain.locked())
        parent = chain.head(index,parent_run,layout_repair=bool(native_math_path or offline_repair_path))
        if resume:
            from gui_recovery import assess, capacity
            if assess(_pb.WORK,parent_run)!=resume:
                raise ValueError("Recovery evidence changed before claim")
            capacity(resume)
        config = dict(parent["identity"]["config"])
        if native_math_path or offline_repair_path:
            config.pop("offline_repair", None)
            config.pop("native_inline_math", None)
            parent_folder = run_path(_pb.WORK, parent_run)
            if (not parent["seal"] or "reviewed.json" not in parent["seal"]
                    or not (parent_folder/"reviewed.json").is_file()
                    or hash_file(parent_folder/"reviewed.json") != parent["seal"]["reviewed.json"]):
                raise ValueError("Offline layout repair requires a sealed parent review")
        if config["cache_identity"].get("backend")!=BACKEND:
            raise ValueError("This task belongs to a different candidate backend")
        if sha(source)!=config["cache_identity"]["source_sha256"]:
            raise ValueError("Recovery original SHA-256 changed")
        policy = translation_policy(*recovery_document_terms(chain,index,config),identity=config["cache_identity"])
        plan = load_plan(chain.plan_folder(index),policy,config["cache_identity"])
        if native_math_path:
            from native_inline_math import bind

            config["native_inline_math"] = bind(read_json(native_math_path,LIMIT),_pb.WORK/parent_run,plan)
        if offline_repair_path:
            from offline_repair import bind as bind_offline_repair

            config["offline_repair"] = bind_offline_repair(
                read_json(offline_repair_path,LIMIT), _pb.WORK/parent_run, plan, policy
            )
            if config["offline_repair"]["reviewed_sha256"] != parent["seal"]["reviewed.json"]:
                raise ValueError("Offline repair does not match the direct parent's sealed review")
        config["expected_plan"] = plan["plan_id"]
        for node in index["nodes"]:
            checkpoint = _pb.WORK/node["run_id"]/"checkpoint.json"
            if checkpoint.is_file():
                checkpoints.append(read_json(checkpoint,LIMIT))
        if resume:
            from gui_recovery import prior_inventory
            rows=prior_inventory(CACHE,_pb.WORK,index,plan,policy)
            config["repair_cache"]=bool(resume.get("repairs") or config.get("repair_cache"))
        else:
            rows = inventory(CACHE,plan,policy,checkpoints=checkpoints)
        pending = set(plan["keys"])-rows["reviewed"].keys()
        chain.wire_order(index,plan,online=False)
        authorized_repairs={k for group in (resume or {}).get("repairs",[]) for k in group["keys"]}
        if (pending & rows["rejected"].keys())-authorized_repairs:
            raise ValueError("A persisted terminal candidate rejection needs source-bound review")
        if pending and not resume:
            raise ValueError("Offline continuation needs every reviewed candidate. "
                             "Incomplete online continuation requires a verified Codex account binding")
        online = bool(resume)
        config["online"] = online
        if not online:
            config.pop("pdf_optimization", None)
        prior_usage = chain.previous(index)
        uncertain = set()
        for node in index["nodes"]:
            attempts = _pb.WORK/node["run_id"]/"attempts.json"
            if attempts.is_file():
                for row in read_json(attempts,LIMIT)["entries"]:
                    if row["state"] in ("in_flight","provider_failed"):
                        uncertain.update(pending.intersection(row["keys"]))
        disclosure = {"plan_id":plan["plan_id"],"reviewed":len(rows["reviewed"]),
                      "draft_pending":len(pending & rows["drafts"].keys()),"missing":len(pending),
                      "uncertain_units":len(uncertain),"usage":prior_usage}
    elif online:
        chain = Chain(_pb.WORK,args.run_id)
        stack.enter_context(chain.locked(create=True))
    if config:
        if sha(source)!=config["cache_identity"]["source_sha256"]:
            raise ValueError("Recovery original SHA-256 changed")
        resource = LOW_MEMORY if config["resource_mode"]==LOW_MEMORY.name else DEFAULT
        repairs, bound_regions = config["repairs"],config["bound_regions"]
        recovery = {**config,"checkpoints":checkpoints,"prior_usage":prior_usage,"task_identity":task_identity}
        if args.worker and parent_run:
            recovery["ancestor_index"]=dict(index,nodes=index["nodes"][:-1])
            terms, logical = recovery_document_terms(chain,index,config)
            sealed = load_plan(chain.plan_folder(index),translation_policy(terms,logical,identity=config["cache_identity"]),
                               config["cache_identity"])
            if sealed["plan_id"]!=config.get("expected_plan"):
                raise WireOrderError("Recovery plan no longer agrees with preflight")
            recovery.update(wire_plan=sealed,wire_witness=chain.wire_order(index,sealed,online=online),
                            document_terms=terms)
            if config.get("offline_repair") or config.get("native_inline_math"):
                direct_parent = index["nodes"][-2]
                if (direct_parent["outcome"] != "layout_ready"
                        or not direct_parent["seal"]
                        or "reviewed.json" not in direct_parent["seal"]):
                    raise ValueError("Offline layout repair requires a sealed completed parent review")
                parent_folder = run_path(_pb.WORK, direct_parent["run_id"])
                parent_reviewed_path = parent_folder / "reviewed.json"
                actual_parent_sha = hash_file(parent_reviewed_path)
                if actual_parent_sha != direct_parent["seal"]["reviewed.json"]:
                    raise ValueError("Sealed parent review changed")
                if (repair_cfg := config.get("offline_repair")) is not None:
                    if (direct_parent["run_id"] != repair_cfg["parent"]
                            or actual_parent_sha != repair_cfg["reviewed_sha256"]):
                        raise ValueError("Offline repair no longer matches the direct parent's sealed review")
                parent_reviewed = read_json(parent_reviewed_path, LIMIT)
                if (not isinstance(parent_reviewed, dict)
                        or set(parent_reviewed.keys()) != set(sealed["logical"])
                        or any(not isinstance(val, str) or not val.strip() for val in parent_reviewed.values())):
                    raise ValueError("Sealed parent review does not match the frozen plan")
                recovery["parent_reviewed"] = parent_reviewed
    if args.worker and os.environ.get(MODE_ENV) != resource.name:
        parser.error("Worker resource mode disagrees with its supervisor")
    if not args.worker and folder.exists():
        raise ValueError("Use a new task identity")
    if online:
        paper = (config.get("paper_contract") if args.worker else read_json(paper_contract_path,LIMIT)) if paper_contract_path else None
        if paper_contract_path and not isinstance(paper,dict):
            raise ValueError("Invalid prepared paper contract")
        settings = root_settings(args.model,requested_effort,runtime=folder/"codex" if args.worker else None)
        if paper_contract_path:
            settings.timeout_seconds=paper["timeout"]
            scope = paper["scope"]
            batches = scope["batches"]
            if paper.get("optimize_pdf",False) is not optimize_pdf:
                raise ValueError("PDF optimization differs from the prepared paper")
            if (paper["run_id"]!=args.run_id or scope["source_sha256"]!=sha(source)
                    or Path(paper["source"])!=source or scope["quality"]!=POLICY_VERSION
                    or scope["resource_mode"]!=resource.name or scope["status"]!="SCOPE_SAFE"
                    or scope["identifier_review"] or not batches or any(type(n) is not int or n<=0 for n in batches)
                    or not Path(paper["cli_path"]).is_absolute()):
                raise ValueError("The prepared paper scope does not authorize this task")
            settings.codex_executable = paper["cli_path"]
            if not args.worker and (manifest := paper.get("region_manifest")):
                if args.protect_regions:
                    raise ValueError("The approved paper already binds a region manifest")
                bound_regions = read_bound_regions(Path(manifest["path"]),source,digest=manifest["sha256"])
        backend = PersonalCodexBackend(settings)
        identity = request_identity(backend,sha(source),args.run_id,single_batch=single_batch,paper_contract=paper)
        if paper and any(paper[key]!=identity[key] for key in ("cli_exe_sha256","codex_home_sha256","model","reasoning_effort")):
            raise ValueError("The prepared paper CLI identity or settings changed")
        if args.worker:
            if config.get("pdf_optimization") != (PDF_OPTIMIZATION if optimize_pdf else None):
                parser.error("PDF optimization option differs from the supervised task")
            approval = Approval(**json.loads(os.environ.pop(APPROVAL_ENV,"{}")))
            approval.check(identity,args.run_id)
            if resume:
                from gui_recovery import same_cli
                same_cli(config["cache_identity"],identity)
                if (paper["resume"]!=resume or config["expected_plan"]!=resume["plan"]
                        or prior_usage!=resume["prior"] or task_identity["parent_run_id"]!=parent_run):
                    parser.error("Worker recovery scope changed")
            elif identity!=config["cache_identity"]:
                parser.error("The worker Codex CLI configuration differs from the approved identity")
            if gui_ticket:
                backend.gui_ticket=gui_ticket
            subscription = (backend,approval)
        else:
            if gui_ticket:
                from gui_production import consume_cli
                from personal_cli import check_local_session
                check_local_session(backend,identity)
                consume_cli(*gui_ticket,paper,identity)
                approval=Approval(identity,args.run_id)
            else:
                approval = request_approval(backend,identity,args.run_id,str(source))
            if resume:
                from gui_recovery import same_cli
                same_cli(config["cache_identity"],identity)
                if source!=Path(config["source_path"]) or optimize_pdf!=resume["optimize"]:
                    raise ValueError("Source or optimization changed")
            else:
                config = {"cache_identity":identity,"source_path":str(source),"resource_mode":resource.name,
                      "repairs":repairs,"bound_regions":bound_regions,"online":True,
                      "wire_order_schema":WIRE_ORDER_SCHEMA,"document_term_schema":DOCUMENT_TERM_SCHEMA}
            if optimize_pdf:
                config["pdf_optimization"] = PDF_OPTIMIZATION
            if paper:
                config["paper_contract"] = paper
    if not (online or parent_run) and (optimize_pdf or
                                               args.worker and (folder/"chain.json").exists()):
        # A fresh offline layout also needs a sealed option before output can
        # be independently read back. It does not use online recovery config.
        chain = Chain(_pb.WORK, args.run_id)
        config = {"cache_identity": {"source_sha256": sha(source)}, "source_path": str(source),
                  "resource_mode": resource.name, "repairs": [], "bound_regions": [],
                  "online": False, "pdf_optimization": PDF_OPTIMIZATION}
        if args.worker:
            stack.enter_context(exclusive(folder/".worker.lock", create=False))
            if not optimize_pdf or chain.worker_identity(folder)["config"] != config:
                parser.error("PDF optimization option differs from the supervised task")
        else:
            stack.enter_context(chain.locked(create=True))
    if args.worker and recovery:
        snapshot_dir = folder/"approved-source"
        snapshot_dir.mkdir()
        snapshot = snapshot_dir/source.name
        shutil.copyfile(source,snapshot)
        if sha(snapshot)!=recovery["cache_identity"]["source_sha256"]:
            raise ValueError("The PDF changed after authorization")
        source = snapshot
    if args.worker:
        stack.enter_context(loopback_only())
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
    local_packages = packages()
    os.environ["PYTHONPATH"] = str(local_packages) + os.pathsep + str(PROJECT)
    command = [sys._base_executable, "-X", "utf8", "-B", "-u", str(Path(__file__).resolve()),
               *sys.argv[1:], "--worker"]
    if approval:
        os.environ[APPROVAL_ENV] = json.dumps(vars(approval))
    try:
        ok = supervise(folder,command,target=HERE,deadline=paper["run_seconds"] if gui_ticket else (3600 if args.live else 900),resource=resource)
        if chain:
            worker_status(folder,"layout_ready" if ok else "interrupted",previous=prior_usage)
            chain.finish(index,folder)
        return 0 if ok else 2
    finally:
        if approval:
            os.environ.pop(APPROVAL_ENV, None)


if __name__ == "__main__":
    from recovery import WireOrderError
    try:
        raise SystemExit(main())
    except (AdapterError,ValueError,WireOrderError,TypeError) as error:
        raise SystemExit(f"BLOCKED: {error}") from None
