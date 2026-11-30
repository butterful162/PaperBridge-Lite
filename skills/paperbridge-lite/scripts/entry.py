"""PaperBridge-Lite Beta local planning and review entry."""
import argparse
from importlib.metadata import version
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
from setup_local import native_executable, verify_layout_assets
from paperbridge.daily.resources import BUDGETS, FLOOR, GIB, LIMIT, available, supervise
from run import sha


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def doctor():
    poppler = native_executable("pdftoppm", "PAPERBRIDGE_POPPLER")
    subprocess.run([poppler, "-v"], capture_output=True, check=True, timeout=10)
    verify_layout_assets()
    with sqlite3.connect(CACHE.resolve().as_uri() + "?mode=ro", uri=True) as db:
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("Local cache check failed")
    reserve = {key: round(value/GIB, 3) for key, value in available().items()}
    reserve["work_disk"] = round(shutil.disk_usage(WORK).free/GIB, 3)
    print(json.dumps({"python": str(PYTHON), "runtime": str(LITE), "cache": str(CACHE),
                      "subscription_mode": "siwc_preview_requires_interactive_approval",
                      "versions": {p: version(p) for p in ("BabelDOC", "pdf2zh-next", "PyMuPDF", "pypdf", "cryptography")},
                      "available_gib": reserve, "stage_budgets_gib": {
                          s: dict(zip(("commit", "physical"), BUDGETS[s], strict=True))
                          for s in ("startup", "codex_translation", "layout")},
                      "runtime_commit_floor_gib": FLOOR/GIB, "tree_peak_limit_gib": LIMIT/GIB}, indent=2))


def verified_run(folder):
    data = read(folder/"run-receipt.json")
    if data["exit_code"] or data["error"] or data["members_after_root_exit"] or data["remaining_at_job_close"]:
        raise ValueError("The supervised Lite run did not finish successfully")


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


def subscription_command(args):
    from siwc import Sessions, SIWCError, USAGE_URL
    from siwc_backend import SMOKE_TEXT, SubscriptionBackend, request_approval

    sessions = Sessions()
    if args.mode == "sign-in":
        if not sys.stdin.isatty():
            raise SIWCError("interactive_sign_in_required")
        print("Continue with ChatGPT in your browser to authorize PaperBridge-Lite. No paper will be sent.")
        print(json.dumps({"active_profile": sessions.login(args.profile)}))
    elif args.mode == "accounts":
        print(json.dumps(sessions.accounts(), ensure_ascii=False, indent=2))
    elif args.mode == "models":
        selected, _ = sessions.selected()
        print(json.dumps({"profile": selected, "models": sessions.models(selected), "usage": USAGE_URL},
                         ensure_ascii=False, indent=2))
    elif args.mode == "sign-out":
        revoked = sessions.logout(args.profile)
        print(json.dumps({"credentials_cleared": True, "remote_revocation_confirmed": revoked, "usage": USAGE_URL}))
        if not revoked:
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
    modes.add_parser("doctor", help="read-only local installation and resource check")
    sign_in = modes.add_parser("sign-in", help="open official ChatGPT authorization in your browser")
    sign_in.add_argument("--profile", help="reauthorize a saved account or workspace registration")
    modes.add_parser("accounts", help="list saved registrations without exposing credentials")
    modes.add_parser("models", help="query eligible models for the active registration")
    sign_out = modes.add_parser("sign-out", help="revoke a session and clear its local tokens")
    sign_out.add_argument("--profile", help="select a saved registration, otherwise use the active one")
    smoke = modes.add_parser("siwc-smoke", help="with explicit approval, translate one fixed synthetic sentence")
    smoke.add_argument("--model", required=True)
    for name in ("plan", "translate", "resume", "demo"):
        mode = modes.add_parser(name)
        mode.add_argument("source", type=Path)
        if name == "resume":
            mode.add_argument("reviewed_continuation", type=Path)
        if name == "translate":
            mode.add_argument("--model", required=True)
        if name != "demo":
            mode.add_argument("--protect-regions", type=Path,
                              help="optional source-bound boundaries for reviewed isolation refusals")
        mode.add_argument("--run-id")
    check = modes.add_parser("check", help="independent file readback and rendering")
    check.add_argument("run_id")
    args = parser.parse_args()
    if Path(sys.executable).resolve() != PYTHON.resolve():
        raise ValueError("Use the existing PaperBridge-Lite .venv interpreter")
    if args.mode == "doctor":
        doctor()
        return 0
    if args.mode in {"sign-in", "accounts", "models", "sign-out", "siwc-smoke"}:
        return subscription_command(args)
    run_id = args.run_id or f"lite-{args.mode}-{uuid4().hex[:16]}"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", run_id):
        raise ValueError("Invalid Lite run identity")
    folder = WORK/run_id
    print(f"Lite task: {folder}", flush=True)
    if args.mode == "check":
        verified_run(folder)
        candidate(folder)
        audit = folder/f"skill-readback-{uuid4().hex[:10]}"
        audit.mkdir()
        os.environ["PYTHONPATH"] = os.pathsep.join((str(LITE/".venv/Lib/site-packages"), str(PROJECT)))
        ok = supervise(audit, [sys._base_executable, "-X", "utf8", "-B", str(LITE/"check.py"), str(folder)],
                       target=LITE, deadline=900, start_stage="actual_file_receipt")
        if not ok or not (folder/"pdf-checks.json").is_file():
            raise ValueError("Independent readback did not complete")
        print("TEST_ONLY_READBACK_COMPLETE" if read(folder/"result.json")["status"].startswith("TEST_ONLY")
              else "READBACK_READY_FOR_AGENT_REVIEW")
        return 0

    source = args.source.resolve(strict=True)
    if source.suffix.casefold() != ".pdf" or not source.is_file():
        raise ValueError("Select an original PDF file")
    command = [str(PYTHON), "-X", "utf8", "-B", str(LITE/"run.py"), str(source), "--run-id", run_id]
    if args.mode != "demo":
        command.append("--live")
    if args.mode == "plan":
        command.append("--collect-plan")
    elif args.mode == "resume":
        command.extend(("--reviewed-continuation", str(args.reviewed_continuation.resolve(strict=True))))
    elif args.mode == "translate":
        command.extend(("--siwc-model", args.model))
    if getattr(args, "protect_regions", None):
        command.extend(("--protect-regions", str(args.protect_regions.resolve(strict=True))))
    result = subprocess.run(command, cwd=PROJECT)
    if result.returncode:
        print(f"BLOCKED: inspect {folder}", file=sys.stderr)
        return result.returncode
    verified_run(folder)
    if args.mode in {"plan", "resume"} and read(folder/"translation-usage.json")["model_calls"] != 0:
        raise ValueError("Unexpected model use in an offline mode")
    if args.mode == "plan":
        if not (folder/"collected-units.json").is_file():
            raise ValueError("The source plan is missing")
        print("PLAN_READY")
    else:
        candidate(folder)
        print("TEST_ONLY_LAYOUT_PRODUCED" if args.mode == "demo" else "LAYOUT_CANDIDATE_REQUIRES_REVIEW")
    return 0


if __name__ == "__main__":
    from adapter import AdapterError

    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, RuntimeError, AdapterError, subprocess.SubprocessError) as error:
        sys.exit(f"BLOCKED: {error}")
