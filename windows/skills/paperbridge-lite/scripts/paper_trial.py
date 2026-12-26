"""Prepare or inspect a paper contract locally. This command never translates."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parent))
from entry import (LITE, PROJECT, PYTHON, WORK, inspect_destination, protected_output_roots,
                   read, sha, translation_preflight)
from adapter import native_codex_executable
from personal_cli import PersonalCodexBackend, require_local_model, request_identity, root_settings
from paperbridge.daily.resources import DEFAULT, LOW_MEMORY, RESOURCE_MODES
from recovery import run_path


def cli_identity(contract, source, *, executable=None):
    settings = root_settings(contract["model"],contract["reasoning_effort"])
    require_local_model(settings.codex_model,settings.reasoning_effort)
    if executable:
        settings.codex_executable = str(executable)
    backend = PersonalCodexBackend(settings)
    identity = request_identity(backend,sha(source),contract["run_id"])
    backend.cache_identity = identity
    with backend.launch_environment():
        pass
    return {"cli_path":backend.executable,
            **{key:identity[key] for key in ("cli_exe_sha256","codex_home_sha256","model","reasoning_effort")}}


def inspect(path):
    contract = read(path)
    if type(contract.get("optimize_pdf",False)) is not bool:
        raise ValueError("The prepared PDF optimization option is invalid")
    plan = run_path(WORK,contract["plan_run_id"])
    if path!=plan/"paper-trial.json" or (plan/"paper-terminal-claim.json").exists():
        raise ValueError("The paper contract location changed or this launch has already been claimed")
    if run_path(WORK,contract["run_id"]).exists() or sha(Path(contract["source"]))!=contract["scope"]["source_sha256"]:
        raise ValueError("The source changed or the prepared run ID has already been used")
    for name,digest in contract["files"].items():
        item = (PROJECT/name).resolve(strict=True)
        if not item.is_relative_to(PROJECT) or sha(item)!=digest:
            raise ValueError(f"Prepared project file changed: {name}")
    if (sha(plan/"paper-scope.json")!=contract["scope_file_sha256"]
            or read(plan/"paper-scope.json")!=contract["scope"]
            or sha(PYTHON)!=contract["python_sha256"] or str(PYTHON)!=contract["python"]):
        raise ValueError("The prepared plan or Python identity changed")
    if (manifest:=contract.get("region_manifest")) and sha(Path(manifest["path"]))!=manifest["sha256"]:
        raise ValueError("The prepared source-bound manifest changed")
    actual = cli_identity(contract,Path(contract["source"]),executable=contract["cli_path"])
    if any(contract[key]!=value for key,value in actual.items()):
        raise ValueError("The prepared CLI or CODEX_HOME identity changed")
    scope = contract["scope"]
    if scope["status"]!="SCOPE_SAFE" or scope["identifier_review"] or not scope["batches"]:
        raise ValueError("The prepared paper scope needs local review")
    translation_preflight(RESOURCE_MODES[scope["resource_mode"]])
    destination = contract["output_dir"]
    if destination is not None and str(inspect_destination(destination,protected_output_roots(),contract["run_id"]))!=destination:
        raise ValueError("The prepared output directory identity changed")
    return summary(path,contract)


def dispatch_counts(batches,strategy="full"):
    return {"expected_dispatches":(1 if strategy=="focused" else 2)*len(batches),"max_dispatches":4*len(batches)}


def summary(path, contract):
    batches = contract["scope"]["batches"]
    return {"contract":str(path),"sha256":sha(path),"run_id":contract["run_id"],"source":contract["source"],
            "scope":contract["scope"],"model":contract["model"],"reasoning_effort":contract["reasoning_effort"],
            "optimize_pdf":contract.get("optimize_pdf",False),
            **dispatch_counts(batches,contract.get("strategy","full")),
            "real_authentication":0,"real_send":0,"real_requests":0,"real_tokens":0}


def prepare(args):
    source = args.source.resolve(strict=True)
    if source.suffix.lower()!=".pdf" or not source.is_file():
        raise ValueError("Select one local PDF")
    manifest_path = LITE/"release-c40.json"
    from api_authorization import PROFILE_SHA256
    if sha(manifest_path)!=PROFILE_SHA256:
        raise ValueError("Release identity changed")
    name = uuid4().hex[:16]
    run_id,plan_id = f"paper-{name}",f"paper-plan-{name}"
    output = str(inspect_destination(args.output_dir,protected_output_roots(),run_id)) if args.output_dir else None
    resource = LOW_MEMORY if args.low_memory else DEFAULT
    command = [str(PYTHON),"-I","-B","-X","utf8",str(Path(__file__).with_name("entry.py")),
               "plan",str(source),"--run-id",plan_id]
    if args.low_memory:
        command.append("--low-memory")
    manifest = None
    if args.protect_regions:
        path = args.protect_regions.resolve(strict=True)
        manifest = {"path":str(path),"sha256":sha(path)}
        command.extend(("--protect-regions",str(path)))
    before = sha(source)
    subprocess.run(command,cwd=PROJECT,check=True)
    plan = run_path(WORK,plan_id)
    scope_path = plan/"paper-scope.json"
    scope = read(scope_path)
    if (scope["status"]!="SCOPE_SAFE" or scope["identifier_review"] or not scope["batches"]
            or scope["source_sha256"]!=before or sha(source)!=before
            or read(plan/"translation-usage.json")!={"model_calls":0,"input_tokens":0,"output_tokens":0}):
        raise ValueError(f"Paper planning requires manual review. See {scope_path}")
    settings = root_settings(args.model,args.reasoning_effort)
    contract = {"run_id":run_id,"plan_run_id":plan_id,"source":str(source),"output_dir":output,
                "python":str(PYTHON),"python_sha256":sha(PYTHON),"source_commit":PROFILE_SHA256,
                "model":settings.codex_model,"reasoning_effort":settings.reasoning_effort,
                "scope":scope,"scope_file_sha256":sha(scope_path),"optimize_pdf":args.optimize_pdf}
    contract["timeout"]=getattr(args,"timeout",240)
    contract["retries"]=getattr(args,"retries",0)
    contract["run_seconds"]=min(86400,1800+len(scope["batches"])*4*(contract["timeout"]+15))
    contract["strategy"]=getattr(args,"strategy","full")
    if resume:=getattr(args,"resume",None):
        if resume["scope"]!=scope["scope"] or resume["source"]!=before:
            raise ValueError("Recovery source or scope changed")
        contract["resume"]=resume
    if manifest:
        if sha(Path(manifest["path"]))!=manifest["sha256"]:
            raise ValueError("The source-bound manifest changed during planning")
        contract["region_manifest"] = manifest
    executable = args.codex_exe or native_codex_executable(settings.codex_executable)
    if not Path(executable).is_absolute():
        raise ValueError("The Codex CLI image must have an absolute path")
    contract.update(cli_identity(contract,source,executable=executable))
    paths = read(manifest_path)["files"]
    local = ["PaperBridge-Lite/local-runtime.json","PaperBridge-Lite/local-tools.json"]
    contract["files"] = {name:sha(PROJECT/name) for name in [*filter(None,paths),*local]}
    path = plan/"paper-trial.json"
    with path.open("x",encoding="utf-8") as stream:
        json.dump(contract,stream,ensure_ascii=False,indent=2)
    return summary(path,contract)


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode",required=True)
    root = modes.add_parser("prepare")
    root.add_argument("source",type=Path)
    root.add_argument("--output-dir")
    root.add_argument("--low-memory",action="store_true")
    root.add_argument("--optimize-pdf",action="store_true",help="opt in to verified lossless PDF optimization")
    root.add_argument("--model")
    root.add_argument("--reasoning-effort")
    root.add_argument("--codex-exe",type=Path)
    root.add_argument("--protect-regions",type=Path)
    modes.add_parser("inspect").add_argument("contract",type=Path)
    args = parser.parse_args()
    try:
        result = prepare(args) if args.mode=="prepare" else inspect(args.contract.resolve(strict=True))
        print(json.dumps(result,ensure_ascii=True,indent=2))
    except (OSError,ValueError,subprocess.CalledProcessError) as error:
        raise SystemExit(f"BLOCKED: {error}") from None
