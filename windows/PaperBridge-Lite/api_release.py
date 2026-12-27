"""Check the relocatable desktop candidate. This module never writes trust data."""
import json
import os
import re
from hashlib import sha256
import product_paths as _pb
from pathlib import Path
import sys

from recovery import hash_file


def check_process():
    """Exercise both real locks without reading a contract, stdin or a credential."""
    from api_authorization import require_release
    from api_driver import require_standard_transport
    failed = False
    for role,gate in (("application",require_release),("driver",require_standard_transport)):
        try:
            gate()
        except (OSError,ValueError):
            failed = True
            print(role,"rejected")
        else:
            print(role,"verified (candidate-lite)")
    return int(failed)


def cli_route(app,script,args):
    """Reconstruct the exact permitted argv from the paper contract, including worker ordering."""
    parent=script==app.parent/"skills/paperbridge-lite/scripts/entry.py"
    if not parent and script!=app/"run.py":
        return False
    if not parent and args[-1:]==["--worker"]:
        args=args[:-1]
    if len(args)<7:
        return False
    root=args[3 if parent else 2]
    if not re.fullmatch("paper-[0-9a-f]{16}",root):
        return False
    contract=_pb.WORK/root.replace("paper-","paper-plan-")/"paper-trial.json"
    if not contract.is_file() or contract.resolve()!=contract:
        return False
    paper=json.loads(contract.read_bytes())
    source=Path(paper["source"])
    if (paper["run_id"]!=root or paper["plan_run_id"]!=contract.parent.name or source.resolve()!=source
            or paper["scope"]["resource_mode"]!="low-memory" or paper.get("region_manifest")
            or hash_file(source)!=paper["scope"]["source_sha256"]):
        return False
    optimize=["--optimize-pdf"] if paper.get("optimize_pdf") else []
    if parent and optimize:
        if args[-1:]!=optimize:
            return False
        args=args[:-1]
    key,run=args[-2:]
    if not re.fullmatch("gui-[0-9a-f]{32}",key) or not re.fullmatch("[0-9a-f]{32}",run):
        return False
    common=[str(source),"--run-id",root]
    settings=["--model",paper["model"],"--reasoning-effort",paper["reasoning_effort"]]
    prefix=(["translate",*common,*settings,"--low-memory"] if parent else
            [*common,"--low-memory",*optimize,"--live","--codex-cli",*settings])
    return args==[*prefix,"--paper-contract",str(contract),"--gui-ticket",key,run]


def standard_plan(plan,config,record):
    # Model capability, price validity, budget and identity are checked by eligible().
    return (not plan.get("first_sample") and plan["resource"]=="low-memory"
            and plan["transport"]=="direct" and plan["currency"]=="CNY"
            and config["provider"]=="deepseek" and config["endpoint"]=="https://api.deepseek.com/chat/completions"
            and record["source_sha256"]==plan["identity"]["source_sha256"])


def verify_job(app,script,path,digest):
    work=_pb.WORK
    if path.resolve(strict=True)!=path or path.parent.parent!=work or hash_file(path)!=digest:
        raise ValueError
    job=json.loads(path.read_bytes())
    folder=path.parent
    if script.name=="api_workflow.py":
        grant=job["grant"]
        if (path.name!="send.json" or not re.fullmatch("approval-[0-9a-f]{32}",folder.name)
                or folder.name!="approval-"+grant["claim"] or "quality" in grant
                or not re.fullmatch("api-[0-9a-f]{16}",job["root"])):
            raise ValueError
        root=work/job["root"]
        plan,profile,record=[json.loads((root/(name+".json")).read_bytes())
                             for name in ("approved-plan","api-profile","api-source")]
        if not standard_plan(plan,profile,record) or not record["slot_assigned"] or job["scope"]["plan"]!=plan["plan_id"]:
            raise ValueError
        return
    source=Path(job["source"])
    if (path.name!="layout-input.json" or job["resource"]!="low-memory" or job["regions"]!=[]
            or source.resolve(strict=True)!=source or source.suffix.lower()!=".pdf" or source.parent.name!="input"
            or source.parents[2]!=work or not re.fullmatch("api-[0-9a-f]{16}-scan",source.parents[1].name)
            or hash_file(source)!=job["source_sha256"]):
        raise ValueError
    fields={"source","source_sha256","regions","resource"}
    if re.fullmatch("approval-[0-9a-f]{32}",folder.name):
        fields.add("witness")
    elif re.fullmatch("api-layout-[0-9a-f]{16}",folder.name):
        fields.update(["witness","binding","reviewed","optimize"])
        if job["binding"]["test_only"] is not False or type(job["optimize"]) is not bool:
            raise ValueError
    elif folder!=source.parents[1]:
        raise ValueError
    if set(job)!=fields:
        raise ValueError


def verify(app, pin):
    try:
        manifest = app/"release-c40.json"
        raw = manifest.read_bytes()
        if sha256(raw).hexdigest()!=pin:
            raise ValueError
        data = json.loads(raw)
        root = app.parent
        entry=root/"skills/paperbridge-lite/scripts/entry.py"
        permitted={entry:{("api","check-release"),("api","slot","list"),("api","slot","add"),("gui",),("gui-login",)},
                   app/"api_workflow.py":{("--check-release",)},app/"api_worker.py":{("--check-release",),()}}
        script=Path(sys.argv[0]).resolve()
        child=script in (app/"api_workflow.py",app/"api_layout.py") and len(sys.argv)==3
        args=sys.argv[1:]
        if (script==entry and len(args)==6 and args[:2]==["api","slot"] and args[2] in ("rotate","revoke")
                and re.fullmatch("[0-9a-f]{32}",args[3]) and args[4]=="--epoch" and re.fullmatch("[1-9][0-9]*",args[5])):
            permitted[script].add(tuple(args))
        cli=cli_route(app,script,args)
        if cli:
            worker=script==app/"run.py" and args[-1]=="--worker"
            if (Path(sys.executable).resolve()!=root/Path(data["base" if worker else "python"])
                    or not sys.dont_write_bytecode or Path(sys.modules["__main__"].__file__).absolute()!=script):
                raise ValueError
            permitted.setdefault(script,set()).add(tuple(args))
        if child or cli or (script==entry and args==["gui"]):
            if (os.environ.get("PAPERBRIDGE_SUPERVISED_RESOURCE_MODE")!="low-memory"
                    or os.environ.get("PAPERBRIDGE_GUI_TREE_MIB") not in ("3072","6144","8192")):
                raise ValueError
        if child:
            if (Path(sys.executable).resolve()!=root/Path(data["base"]) or not sys.flags.isolated
                    or not sys.dont_write_bytecode or Path(sys.modules["__main__"].__file__).absolute()!=script):
                raise ValueError
            verify_job(app,script,Path(sys.argv[1]) if script.name=="api_workflow.py" else
                       Path(sys.argv[1])/"layout-input.json",sys.argv[2])
            permitted[script]={tuple(sys.argv[1:])}
        if (data["mode"]!="candidate-lite" or data["version"]!="5.0.0-rc.7" or app!=root/Path(data["app"])
                or _pb.DATA_ROOT/data["work"]!=_pb.WORK or root/Path(data["entry"])!=entry
                or tuple(sys.argv[1:]) not in permitted.get(Path(sys.argv[0]).resolve(),set())
                or app.resolve(strict=True)!=app or Path(__file__).resolve()!=app/"api_release.py"
                or Path(sys._base_executable).resolve()!=root/Path(data["base"])
                or os.path.lexists(root/"skills/paperbridge-lite/local.json")
                or "PAPERBRIDGE_POPPLER" in os.environ):
            raise ValueError
        for name,digest in data["files"].items():
            path = root/name
            if path.resolve(strict=True)!=path:
                raise ValueError
            if name in ("PaperBridge-Lite/api_authorization.py","PaperBridge-Lite/api_driver.py"):
                # The single manifest literal cannot be included in its own digest.
                # Require the exact pinned literal before normalizing only that field.
                source = path.read_bytes()
                field = b'PROFILE_SHA256 = "'+pin.encode("ascii")+b'"'
                if source.count(field)!=1:
                    raise ValueError
                actual = sha256(source.replace(field,b'PROFILE_SHA256 = "'+b'0'*64+b'"')).hexdigest()
            else:
                actual = hash_file(path)
            if actual!=digest:
                raise ValueError
        sources = [*app.glob("*.py"),*root.glob("*.py"),*(root/"paperbridge").rglob("*.py"),
                   *(root/"skills/paperbridge-lite/scripts").glob("*.py")]
        if any(p.relative_to(root).as_posix() not in data["files"] for p in sources):
            raise ValueError
        # A diagnostic may precede the first GUI launch. Validate all pinned
        # program files first. Never bootstrap a task, authorization or slot here.
        for folder in (_pb.WORK,_pb.HOME):
            if args in (["--check-release"],["api","check-release"]):
                folder.mkdir(exist_ok=True)
            if (not folder.is_dir() or folder.is_symlink() or folder.is_junction()
                    or folder.resolve(strict=True)!=folder):
                raise ValueError
    except (OSError,KeyError,TypeError,ValueError,RuntimeError):
        raise PermissionError("PaperBridge-Lite release configuration or asset mismatch") from None
