"""Launch the bundled WPF client inside the existing Windows resource supervisor."""
from datetime import datetime
from pathlib import Path
import hashlib
import json
import os
import shutil
import sys

sys.path.insert(0,str(Path(__file__).resolve().parent))
from g1_paths import DATA, DESKTOP, HOME, PLANS, RUNTIME, fixed, setup
setup()
from product_paths import WORK, DATA_ROOT, known_folder
from paperbridge.daily.resources import gui_resource, supervise
from memory_modes import startup


def prepare():
    for folder in (DATA_ROOT, WORK, HOME, DATA, PLANS, DATA_ROOT/"cache"):
        fixed(folder).mkdir(exist_ok=True)
    for src in (RUNTIME/"babeldoc/tiktoken").iterdir():
        dest=fixed(HOME/".cache/babeldoc/tiktoken"/src.name)
        dest.parent.mkdir(exist_ok=True,parents=True)
        if not dest.exists():
            shutil.copyfile(src,dest)
        if hashlib.sha256(dest.read_bytes()).digest()!=hashlib.sha256(src.read_bytes()).digest():
            raise ValueError("Tokenizer cache mismatch")
    if not (DATA_ROOT/"cache/personal-cli.sqlite3").exists():
        from setup_local import main
        main()


if __name__=="__main__":
    if len(sys.argv)!=1:
        raise SystemExit(2)
    prepare()
    where=fixed(DATA_ROOT/"sessions"/datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    where.mkdir(parents=True)
    info=startup(fixed(DATA/"workspace.memory.json"))
    snapshot=json.dumps(info)
    (where/"memory.json").write_text(snapshot,encoding="utf8")
    dotnet=fixed(known_folder(38)/"dotnet")
    command=[str(fixed(dotnet/"dotnet.exe")),str(DESKTOP/"bin/Release/net10.0-windows/PaperBridge-Lite.dll"),"--window"]
    env=dict(os.environ,PAPERBRIDGE_USER_ROOT=str(DATA_ROOT),PAPERBRIDGE_MEMORY_START=snapshot,DOTNET_ROOT=str(dotnet),DOTNET_MULTILEVEL_LOOKUP="0",DOTNET_ROLL_FORWARD="LatestPatch")
    for key in ("DOTNET_STARTUP_HOOKS","DOTNET_ADDITIONAL_DEPS","DOTNET_SHARED_STORE","DOTNET_ROLL_FORWARD_TO_PRERELEASE"):
        env.pop(key,None)
    if not supervise(where,command,target=where,resource=gui_resource(info["active"]),worker_env=env,deadline=float("inf")):
        raise SystemExit(1)
