"""PaperBridge-Lite Beta local planning and review entry."""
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
PYTHON = LITE / ".venv/Scripts/python.exe"
WORK = LITE / "work"
CACHE = LITE / "cache/live.sqlite3"
sys.path[:0] = [str(LITE), str(PROJECT)]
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
                      "subscription_mode": "siwc_preview_requires_interactive_approval",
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
    return RESOURCE_MODES[mode]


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
    os.environ["PYTHONPATH"] = os.pathsep.join((str(LITE/".venv/Lib/site-packages"), str(PROJECT)))
    ok = supervise(audit, [sys._base_executable, "-X", "utf8", "-B", str(LITE/"check.py"), str(folder),
                           "--review-checks", str(audit/"review-checks.json")],
                   target=LITE, deadline=900, start_stage="actual_file_receipt", resource=resource)
    if not ok or not (folder/"pdf-checks.json").is_file():
        raise ValueError("Independent readback did not complete")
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
    if local := os.environ.get("LOCALAPPDATA"):
        roots.append(Path(local)/"PaperBridge-Lite-Beta")
    return roots


def translation_preflight(resource):
    budget(WORK, "startup", target=LITE, resource=resource, record=False)
    discover_poppler()
    verify_layout_assets()
    dependency_versions()


def subscription_command(args):
    from siwc import Sessions, SIWCError, USAGE_URL
    from siwc_backend import SMOKE_TEXT, SubscriptionBackend, request_approval, sign_in

    sessions = Sessions()
    if args.mode == "sign-in":
        if not sys.stdin.isatty():
            raise SIWCError("interactive_sign_in_required")
        print(json.dumps({"active_profile": sign_in(sessions,args.profile,enable_plan=args.enable_plan)}))
    elif args.mode == "accounts":
        print(json.dumps(sessions.accounts(), ensure_ascii=False, indent=2))
    elif args.mode == "account-select":
        sessions.select(args.profile)
        print(json.dumps({"active_profile":args.profile,"verification":"local_only"}))
    elif args.mode == "models":
        selected, _ = sessions.selected()
        catalog = sessions.models(selected,binding=sessions.binding(selected))
        print(json.dumps({"profile": selected, "models": catalog, "session_status":"model_catalog_verified",
                          "usage": USAGE_URL},
                         ensure_ascii=False, indent=2))
    elif args.mode == "sign-out":
        revoked = sessions.logout(args.profile)
        print(json.dumps({"credentials_cleared": True, "remote_revocation_confirmed": revoked is True,
                          "usage": USAGE_URL, **({"remote_revocation_not_applicable": True} if revoked is None else {})}))
        if revoked is False:
            print("Remote revocation unconfirmed. Disconnect PaperBridge-Lite in ChatGPT Settings.",
                  file=sys.stderr)
            return 2
    elif args.mode == "siwc-smoke":
        from service import LitePolicy, validate
        approval = request_approval(sessions, args.model, "synthetic", "siwc-smoke", "fixed synthetic sentence")
        policy = LitePolicy(PROJECT/"translation-instructions.txt", PROJECT/"cv-glossary.json")
        backend = SubscriptionBackend(sessions, approval, policy)
        values, usage = backend.translate(json.dumps({"source_texts": [SMOKE_TEXT]}), 1)
        validate(SMOKE_TEXT, values[0])
        if not re.search(r"[\u3400-\u9fff]", values[0]):
            raise SIWCError("synthetic_translation_missing_chinese")
        print(json.dumps({"status": "SYNTHETIC_REQUEST_COMPLETE", "model_calls": 1, **usage}, indent=2))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    def resource_flag(mode):
        mode.add_argument("--low-memory", action="store_true", help="opt into experimental low-memory budgets")

    resource_flag(modes.add_parser("doctor", help="read-only local installation and resource check"))
    sign_in = modes.add_parser("sign-in", help="open official ChatGPT authorization in your browser")
    sign_in.add_argument("--profile", help="reauthorize a saved account or workspace registration")
    sign_in.add_argument("--enable-plan", action="store_true", help="request plan consent for --profile")
    modes.add_parser("accounts", help="list saved registrations without exposing credentials")
    select = modes.add_parser("account-select", help="activate a previously verified saved registration")
    select.add_argument("profile")
    modes.add_parser("models", help="query eligible models for the active registration")
    sign_out = modes.add_parser("sign-out", help="revoke a session and clear its local tokens")
    sign_out.add_argument("--profile", help="select a saved registration, otherwise use the active one")
    smoke = modes.add_parser("siwc-smoke", help="with explicit approval, translate one fixed synthetic sentence")
    smoke.add_argument("--model", required=True)
    for name in ("plan", "translate", "resume", "demo"):
        mode = modes.add_parser(name)
        resource_flag(mode)
        mode.add_argument("source", type=Path)
        if name in ("translate", "demo"):
            mode.add_argument("--optimize-pdf", action="store_true",
                              help="try verified lossless size optimization after layout")
        if name == "resume":
            mode.add_argument("reviewed_continuation", type=Path)
        if name == "translate":
            mode.add_argument("--model", help="eligible model ID; otherwise use a verified preference or choose")
            mode.add_argument("--reasoning-effort", choices=("default", "low", "high"),
                              help="use the service default or a qualified explicit setting")
            mode.add_argument("--output-dir", help="destination for the reviewed pair after local export")
        if name != "demo":
            mode.add_argument("--protect-regions", type=Path,
                              help="optional source-bound boundaries for reviewed isolation refusals")
        mode.add_argument("--run-id")
    onward = modes.add_parser("continue",help="derive a new SIWC task from the latest interrupted task")
    onward.add_argument("parent_run_id")
    onward.add_argument("--run-id")
    onward.add_argument("--offline-only",action="store_true")
    onward.add_argument("--output-dir", help="destination for the reviewed pair after local export")
    check = modes.add_parser("check", help="independent file readback and rendering")
    resource_flag(check)
    check.add_argument("run_id")
    export = modes.add_parser("export", help="publish both PDFs locally after review of an independent check")
    export.add_argument("run_id")
    export.add_argument("--reviewed", required=True, metavar="READBACK_ID", help="confirm review of this skill-readback evidence")
    export.add_argument("--output-dir", help="use this path instead of the recorded destination")
    args = parser.parse_args()
    if Path(sys.executable).resolve() != PYTHON.resolve():
        raise ValueError("Use the existing PaperBridge-Lite .venv interpreter")
    if args.mode == "doctor":
        doctor(LOW_MEMORY if args.low_memory else DEFAULT)
        return 0
    if args.mode in {"sign-in", "accounts", "account-select", "models", "sign-out", "siwc-smoke"}:
        return subscription_command(args)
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
    if getattr(args,"optimize_pdf",False):
        command.append("--optimize-pdf")
    if args.mode != "demo":
        command.append("--live")
    if args.mode == "plan":
        command.append("--collect-plan")
    elif args.mode == "resume":
        command.extend(("--reviewed-continuation", str(args.reviewed_continuation.resolve(strict=True))))
    elif args.mode == "translate":
        command.append("--siwc-model")
        if args.model is not None:
            command.append(args.model)
        if args.reasoning_effort is not None:
            command.extend(("--reasoning-effort", args.reasoning_effort))
    elif args.mode=="continue":
        command.extend(("--continue-from",args.parent_run_id))
        if args.offline_only:
            command.append("--offline-only")
    if getattr(args, "protect_regions", None):
        command.extend(("--protect-regions", str(args.protect_regions.resolve(strict=True))))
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
            example = f'& "{PYTHON}" -X utf8 -B "{Path(__file__).resolve()}" continue {run_id}'
            print(f"Continuation: available for source/cache verification.\n{example}",file=sys.stderr)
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
        if args.mode in {"translate", "continue"}:
            audit = independent_check(folder, None if args.mode=="continue" else resource)
            if output is not None:
                atomic_json(folder/"delivery-request.json", {"output_dir": str(output)})
            announce_review(folder, audit)
    return 0


if __name__ == "__main__":
    from adapter import AdapterError

    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, RuntimeError, AdapterError, subprocess.SubprocessError) as error:
        sys.exit(f"BLOCKED: {error}")
