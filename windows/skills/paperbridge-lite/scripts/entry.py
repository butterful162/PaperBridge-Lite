"""PaperBridge-Lite Personal Next local planning and delivery entry."""
import argparse
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from uuid import uuid4

template_root = Path(__file__).resolve().parents[3] / "PaperBridge-Lite"
binding = Path(__file__).resolve().parents[1] / "local.json"
if binding.is_file():
    LITE = Path(json.loads(binding.read_text(encoding="utf-8-sig"))["lite"]).resolve(strict=True)
else:
    LITE = template_root
PROJECT = LITE.parent
sys.path[:0] = [str(LITE), str(PROJECT)]
from product_paths import WORK
from personal_cli import CACHE, EFFORTS, require_local_model, root_settings
from personal_runtime import assert_interpreter, packages, python

PYTHON = python()
from setup_local import discover_poppler, verify_layout_assets
from diagnostics import atomic_json, failure_lines
from delivery import (bind_readback, check_digest, export_reviewed, inspect_destination, ordinary,
                      reviewed_layout, validate_document_term_audit, validate_recorded_term_audit,
                      validate_run_id)
from paperbridge.daily.resources import DEFAULT, LOW_MEMORY, RESOURCE_MODES, GIB, available, budget, supervise
from run import sha


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def dependency_versions():
    try:
        return {p:version(p) for p in ("BabelDOC", "pdf2zh-next", "PyMuPDF", "pypdf", "cryptography")}
    except PackageNotFoundError as error:
        raise ValueError(f"Locked runtime dependency missing ({error.name}). Run install.ps1.") from None


def doctor(resource=DEFAULT):
    poppler = discover_poppler()
    verify_layout_assets()
    with sqlite3.connect(CACHE.resolve().as_uri() + "?mode=ro", uri=True) as db:
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("Local cache check failed")
    reserve = {key: round(value/GIB, 3) for key, value in available().items()}
    reserve["work_disk"] = round(shutil.disk_usage(WORK).free/GIB, 3)
    print(json.dumps({"python": str(PYTHON), "runtime": str(LITE), "cache": str(CACHE),
                      "poppler": {"path": str(poppler.path), "version": poppler.version, "source": poppler.source},
                      "backend": "codex-cli-personal-v1",
                      "default_model": root_settings().codex_model,
                      "default_reasoning_effort": root_settings().reasoning_effort,
                      "versions": dependency_versions(),
                      "available_gib": reserve, **resource.evidence(),
                      "runtime_commit_floor_gib": resource.floors["system_commit"]/GIB,
                      "tree_peak_limit_gib": resource.peak_limit/GIB}, indent=2))


def verified_run(folder, resource=None):
    data = read(folder/"run-receipt.json")
    if data["exit_code"] or data["error"] or data["members_after_root_exit"] or data["remaining_at_job_close"]:
        raise ValueError("The supervised Lite run did not finish successfully")
    mode = data.get("resource_mode", DEFAULT.name)
    if mode not in RESOURCE_MODES or (resource is not None and mode != resource.name):
        raise ValueError("The job receipt has a different resource mode")
    selected = RESOURCE_MODES[mode]
    if mode == LOW_MEMORY.name and data.get("tree_limits_bytes") != selected.evidence()["tree_limits_bytes"]:
        raise ValueError("The job receipt has a different memory limit")
    return selected


def candidate(folder):
    data = read(folder/"result.json")
    if data["status"] not in {"REAL_LAYOUT_PRODUCED", "TEST_ONLY_LAYOUT_PRODUCED"} or sha(Path(data["source"])) != data["source_sha256"]:
        raise ValueError("The original or the real-layout receipt is missing or changed")
    if set(data["files"]) != {"zh", "en-zh"}:
        raise ValueError("Both layouts are required")
    for item in data["files"].values():
        path = Path(item["path"]).resolve(strict=True)
        if path.parent != (folder/"pdf").resolve() or sha(path) != item["sha256"]:
            raise ValueError("The layout file does not match its receipt")


def independent_check(folder, expected_resource=None):
    resource = verified_run(folder, expected_resource)
    candidate(folder)
    if read(folder/"result.json").get("resource_mode", DEFAULT.name) != resource.name:
        raise ValueError("The layout result has a different resource mode")
    inputs = check_digest(folder)
    audit = folder/f"skill-readback-{uuid4().hex[:10]}"
    audit.mkdir()
    os.environ["PYTHONPATH"] = os.pathsep.join((str(packages()), str(PROJECT)))
    options = {}
    if (folder/"layout-input.json").exists():
        from api_workflow import worker_env
        options["worker_env"] = worker_env()
    ok = supervise(audit, [sys._base_executable, "-X", "utf8", "-B", str(LITE/"check.py"), str(folder),
                           "--review-checks", str(audit/"review-checks.json")],
                   target=LITE, deadline=900, start_stage="actual_file_receipt", resource=resource, **options)
    if not ok or not (folder/"pdf-checks.json").is_file():
        raise ValueError("Independent readback did not complete")
    verified_run(audit, resource)
    candidate(folder)
    bind_readback(folder, audit, inputs)
    reviewed_layout(folder, audit.name)
    print("TEST_ONLY_READBACK_COMPLETE" if read(folder/"result.json")["status"].startswith("TEST_ONLY")
          else "READBACK_READY_FOR_AGENT_REVIEW")
    return audit


def announce_review(folder, audit):
    layout = read(folder/"result.json")
    payload = {
        "run_id": folder.name, "readback_id": audit.name, "source": layout["source"],
        "source_sha256": layout["source_sha256"], "files": layout["files"],
        "checks": str(audit/"review-checks.json"),
    }
    term_audit = validate_document_term_audit(folder, layout)
    checks = read(audit/"review-checks.json")
    validate_recorded_term_audit(checks, term_audit)
    binding = read(audit/"readback-binding.json")
    if binding.get("inputs", {}).get("document-term-audit.json") != term_audit["sha256"]:
        raise ValueError("The final terminology audit is not bound to this readback")
    payload["document_term_audit"] = term_audit
    print(f"Readback ID: {audit.name}")
    print("REVIEW_TARGETS " + json.dumps(payload, ensure_ascii=True), flush=True)


def protected_output_roots():
    roots = [PROJECT, WORK, CACHE.parent, Path(__file__).resolve().parents[1],
             Path.home()/".codex", Path.home()/".agents"]
    roots.extend(path for path in PROJECT.parent.glob("PaperBridge-Lite*") if path.is_dir())
    if local := os.environ.get("LOCALAPPDATA"):
        roots.append(Path(local)/"PaperBridge-Lite-Beta")
    return roots


def translation_preflight(resource):
    budget(WORK, "startup", target=LITE, resource=resource, record=False)
    discover_poppler()
    verify_layout_assets()
    dependency_versions()


def main():
    if sys.argv[1:]==["gui"]:
        assert_interpreter()
        from api_authorization import require_release
        require_release()
        sys.path.insert(0,str(Path(__file__).resolve().parent))
        from gui_production import factory
        from gui_queue import serve
        return serve(factory)
    if sys.argv[1:]==["gui-login"]:
        assert_interpreter()
        from api_authorization import require_release
        from api_console import console
        require_release()
        console()
        import gui_codex
        backend=gui_codex.backend(gui_codex.resolve_cli()[0])
        return subprocess.run([backend.executable,"login"],env=backend.environment()).returncode
    if sys.argv[1:2]==["api"]:
        assert_interpreter()
        from api_authorization import require_release
        require_release()
        if sys.argv[2:]==["check-release"]:
            print("PaperBridge-Lite application verified (candidate-lite)")
            return 0
        if sys.argv[2:]==["slot","add"]:
            from api_vault import Vault
            if any(not s["revoked"] for s in Vault(WORK,WORK.parent/"output").list_slots()):
                raise PermissionError("Candidate already has a slot")
        from api_workflow import main as api_main
        return api_main(sys.argv[2:],sys.modules[__name__])
    parser = argparse.ArgumentParser(description=__doc__,epilog="Use api --help for the explicitly selected offline API workflow.")
    modes = parser.add_subparsers(dest="mode", required=True)
    def resource_flag(mode):
        mode.add_argument("--low-memory", action="store_true", help="opt into experimental low-memory budgets")

    resource_flag(modes.add_parser("doctor", help="read-only local installation and resource check"))
    for name in ("plan", "translate", "resume", "demo"):
        mode = modes.add_parser(name)
        resource_flag(mode)
        mode.add_argument("source", type=Path)
        if name in ("translate", "resume", "demo"):
            mode.add_argument("--optimize-pdf", action="store_true",
                              help="try verified lossless size optimization after layout")
        if name == "resume":
            mode.add_argument("reviewed_continuation", type=Path)
        if name == "translate":
            mode.add_argument("--model", help="local Codex catalog model ID (default: gpt-6.2-sol)")
            mode.add_argument("--reasoning-effort", choices=("default", *EFFORTS),
                              help="use high by default or choose a locally listed setting")
            mode.add_argument("--single-batch", action="store_true", help="cap a single-batch trial at four CLI dispatches")
            mode.add_argument("--gui-ticket",nargs=2,help=argparse.SUPPRESS)
            mode.add_argument("--paper-contract", type=Path, help="bind a prepared paper scope to this task")
            mode.add_argument("--output-dir", help="destination for the reviewed pair after local export")
        if name != "demo":
            mode.add_argument("--protect-regions", type=Path,
                              help="optional source-bound boundaries for reviewed isolation refusals")
        mode.add_argument("--run-id")
    onward = modes.add_parser("continue",help="derive an offline task from the latest interrupted personal task")
    onward.add_argument("parent_run_id")
    onward.add_argument("--run-id")
    onward.add_argument("--offline-only",action="store_true")
    onward.add_argument("--native-inline-math",type=Path,help="source-bound native fraction repair for an offline layout")
    onward.add_argument("--offline-repair",type=Path,help="source-bound offline repair manifest for a completed task")
    onward.add_argument("--output-dir", help="destination for the reviewed pair after local export")
    check = modes.add_parser("check", help="independent file readback and rendering")
    resource_flag(check)
    check.add_argument("run_id")
    export = modes.add_parser("export", help="publish both PDFs locally after review of an independent check")
    export.add_argument("run_id")
    export.add_argument("--reviewed", required=True, metavar="READBACK_ID", help="confirm review of this skill-readback evidence")
    export.add_argument("--output-dir", help="use this path instead of the recorded destination")
    args = parser.parse_args()
    assert_interpreter()
    if args.mode not in ("doctor","plan","translate"):
        raise PermissionError("PaperBridge-Lite only")
    if args.mode!="doctor" and (not args.low_memory or args.protect_regions):
        raise PermissionError("PaperBridge-Lite requires supervised automatic scope")
    if args.mode=="translate" and not args.gui_ticket:
        raise PermissionError("GUI authorization required")
    if args.mode == "doctor":
        doctor(LOW_MEMORY if args.low_memory else DEFAULT)
        return 0
    gui_ticket = getattr(args,"gui_ticket",None)
    if gui_ticket:
        from api_authorization import require_release
        require_release()
        if not args.paper_contract or not args.low_memory or not args.run_id:
            raise ValueError("Missing GUI paper binding")
    run_id = args.run_id or f"lite-{args.mode}-{uuid4().hex[:16]}"
    validate_run_id(run_id)
    folder = WORK/run_id
    print(f"Lite task: {folder}", flush=True)
    if args.mode == "check":
        audit = independent_check(folder, LOW_MEMORY if args.low_memory else None)
        announce_review(folder, audit)
        return 0
    if args.mode == "export":
        if not re.fullmatch(r"skill-readback-[a-f0-9]{10}", args.reviewed):
            raise ValueError("Use the reviewed check's exact Readback ID")
        ordinary(folder, directory=True)
        resource = verified_run(folder)
        candidate(folder)
        if read(folder/"result.json").get("resource_mode", DEFAULT.name) != resource.name:
            raise ValueError("The layout and internal Job receipts use different resource modes")
        destination = args.output_dir
        if destination is None:
            request = folder/"delivery-request.json"
            if not request.is_file():
                raise ValueError("Specify --output-dir for this task")
            destination = read(request)["output_dir"]
        receipt = export_reviewed(folder, args.reviewed, destination, protected_output_roots())
        print("PDF_PAIR_EXPORTED")
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    if folder.exists():
        raise ValueError("Use a new task identity")
    resource = LOW_MEMORY if getattr(args,"low_memory",False) else DEFAULT
    if args.mode=="continue":
        from recovery import Chain, LIMIT, run_path
        from diagnostics import read_json

        validate_run_id(args.parent_run_id)
        prior = run_path(WORK,args.parent_run_id)
        chain = Chain.locate(WORK,args.parent_run_id)
        identity = read_json(prior/"chain.json",LIMIT)
        source = chain.source(identity).resolve(strict=True)
        resource = RESOURCE_MODES[identity["config"]["resource_mode"]]
    else:
        source = args.source.resolve(strict=True)
    if source.suffix.casefold() != ".pdf" or not source.is_file():
        raise ValueError("Select an original PDF file")
    output = getattr(args, "output_dir", None)
    if output is not None:
        output = inspect_destination(output, protected_output_roots(), run_id)
    if args.mode in {"translate", "continue"}:
        translation_preflight(resource)
    command = [str(PYTHON), "-X", "utf8", "-B", str(LITE/"run.py"), str(source), "--run-id", run_id]
    if getattr(args,"low_memory",False):
        command.append("--low-memory")
    if getattr(args, "optimize_pdf", False):
        command.append("--optimize-pdf")
    if args.mode != "demo":
        command.append("--live")
    if args.mode == "plan":
        command.append("--collect-plan")
    elif args.mode == "resume":
        command.extend(("--reviewed-continuation", str(args.reviewed_continuation.resolve(strict=True))))
    elif args.mode == "translate":
        selected = root_settings(args.model, args.reasoning_effort)
        require_local_model(selected.codex_model,selected.reasoning_effort)
        command.append("--codex-cli")
        if args.model is not None:
            command.extend(("--model",args.model))
        if args.reasoning_effort is not None:
            command.extend(("--reasoning-effort", args.reasoning_effort))
        if args.single_batch:
            command.append("--single-batch")
        if args.paper_contract:
            contract = args.paper_contract.resolve(strict=True)
            paper = read(contract)
            if paper.get("optimize_pdf",False) is not args.optimize_pdf:
                raise ValueError("PDF optimization differs from the prepared paper")
            if paper["output_dir"] != (str(output) if output is not None else None):
                raise ValueError("The output directory differs from the prepared paper")
            command.extend(("--paper-contract",str(contract)))
    elif args.mode=="continue":
        command.extend(("--continue-from",args.parent_run_id))
        if args.offline_only:
            command.append("--offline-only")
        if args.native_inline_math:
            if not args.offline_only:
                raise ValueError("Native inline math repair requires --offline-only")
            command.extend(("--native-inline-math",str(args.native_inline_math.resolve(strict=True))))
        if args.offline_repair:
            if not args.offline_only:
                raise ValueError("Offline repair requires --offline-only")
            if args.native_inline_math:
                raise ValueError("Choose either --native-inline-math or --offline-repair for one continuation")
            command.extend(("--offline-repair",str(args.offline_repair.resolve(strict=True))))
    if getattr(args, "protect_regions", None):
        command.extend(("--protect-regions", str(args.protect_regions.resolve(strict=True))))
    if gui_ticket:
        from api_release import cli_route
        command.extend(["--gui-ticket",*gui_ticket])
        if not cli_route(LITE,LITE/"run.py",command[5:]):
            raise PermissionError("Unexpected CLI child route")
    result = subprocess.run(command, cwd=PROJECT)
    if result.returncode:
        if not folder.is_dir():
            print("Preflight stopped before creating a task.",file=sys.stderr)
            return result.returncode
        scope = folder/"scope.json"
        status = read(scope).get("safety", {}).get("status") if scope.is_file() else None
        if status == "SCOPE_BLOCKED":
            print("SCOPE_BLOCKED: source scope requires review",file=sys.stderr)
        for line in failure_lines(folder):
            print(line,file=sys.stderr)
        try:
            from recovery import Chain

            chain = Chain.locate(WORK,run_id)
            with chain.locked() as index:
                chain.head(index,run_id)
                chain.plan_folder(index)
            example = f'& "{PYTHON}" -X utf8 -B "{Path(__file__).resolve()}" continue {run_id} --offline-only'
            print(f"Offline continuation requires every reviewed candidate.\n{example}",file=sys.stderr)
        except (OSError,ValueError,KeyError,RuntimeError):
            print("Continuation: no eligible sealed plan was found for this task.",file=sys.stderr)
        print(f"Task evidence: {folder}",file=sys.stderr)
        return result.returncode
    verified_run(folder,None if args.mode=="continue" else resource)
    if args.mode in {"plan", "resume"} and read(folder/"translation-usage.json")["model_calls"] != 0:
        raise ValueError("Unexpected model use in an offline mode")
    if args.mode == "plan":
        if not (folder/"collected-units.json").is_file():
            raise ValueError("The source plan is missing")
        status = read(folder/"scope.json")["safety"]["status"]
        if status == "SCOPE_BLOCKED":
            print("PLAN_SCOPE_BLOCKED (diagnostic only; see scope.json)")
            return 2
        if status != "SCOPE_SAFE":
            raise ValueError("Source plan has no completed scope safety assessment")
        print("PLAN_READY (SCOPE_SAFE)")
    else:
        candidate(folder)
        print("TEST_ONLY_LAYOUT_PRODUCED" if args.mode == "demo" else "LAYOUT_CANDIDATE_REQUIRES_REVIEW")
        if args.mode in {"translate", "continue"} or (args.mode == "resume" and args.optimize_pdf):
            audit = independent_check(folder, None if args.mode=="continue" else resource)
            if output is not None:
                atomic_json(folder/"delivery-request.json", {"output_dir": str(output)})
            announce_review(folder, audit)
    return 0


if __name__ == "__main__":
    from adapter import AdapterError

    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, RuntimeError, AdapterError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"BLOCKED: {error}")
