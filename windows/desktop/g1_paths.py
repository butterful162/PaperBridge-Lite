"""Isolated offline preflight."""
import ctypes
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "PaperBridge-Lite"
DESKTOP = ROOT / "desktop"
sys.path.insert(0,str(APP))
from product_paths import HOME, DATA, known_folder
PLANS = DATA / "plans"
RUNTIME = ROOT / "runtime"
PROD = ROOT
CATALOG = known_folder(40) / ".codex/models_cache.json"
DOMAIN = "LITE_ISOLATED_PREFLIGHT_V1"


class Block(ValueError):
    pass


def fixed(path):
    if path.resolve() != path or path.is_junction() or path.is_symlink():
        raise Block("隔离目录被重定向，已停止。")
    return path


VENV = RUNTIME/"python"
BASE = VENV/"python.exe"
events = dict(protected=0, external=0, denied_processes=[], workers=0, loopback=0)


def setup(worker=False):
    if (Path(__file__).resolve() != DESKTOP/"g1_paths.py" or not sys.flags.isolated
            or not sys.dont_write_bytecode or Path(sys.executable).resolve() != BASE):
        raise Block("请使用随附的运行环境。")
    for folder in (ROOT, APP, DESKTOP, DATA, PLANS):
        fixed(folder)
    if worker:
        sys.path.append(str(fixed(VENV/"Lib/site-packages")))
    sys.path[:0] = [str(APP), str(ROOT)]


def source_file(name):
    if not isinstance(name,str) or not re.match(r"^[a-zA-Z]:[\\/]",name) or ":" in name[2:]:
        raise Block("只允许本地绝对路径。")
    p = Path(name)
    if p.suffix.lower() != ".pdf":
        raise Block("文件类型不是 PDF。")
    if ctypes.windll.kernel32.GetDriveTypeW(p.anchor) != 3:
        raise Block("仅支持本机固定磁盘。")
    if p.is_relative_to(PROD) or "paperbridge-lite-personal-next-c40" in {x.lower() for x in p.parts} or {".api-slots",".codex",".recovery",".agents"} & set(x.lower() for x in p.parts):
        raise Block("生产或凭据目录不可用。")
    try:
        if p.resolve(strict=True)!=p or p.stat().st_nlink!=1 or not p.is_file():
            raise Block("请使用普通 PDF 文件，禁止链接或重定向。")
    except OSError:
        raise Block("来源丢失或无法访问。") from None
    return p


def audit(event, args):
    if event == "open" and isinstance(args[0],(str,bytes)):
        path = Path(os.fsdecode(args[0])).absolute()
        parts = {x.lower() for x in path.parts}
        if ("paperbridge-lite-personal-next-c40" in parts or ".api-slots" in parts or ".recovery" in parts
                or path.name.lower() in ("auth.json","api-v1.sqlite3","personal-cli.sqlite3")
                or (".codex" in parts and path!=CATALOG)):
            events["protected"]+=1
            raise PermissionError("G1 protected path")
    if event in ("socket.connect","socket.getaddrinfo"):
        host = args[1][0] if event=="socket.connect" else args[0]
        if host not in ("localhost","127.0.0.1","::1",None):
            events["external"]+=1
            raise PermissionError("G1 offline")
        events["loopback"]+=1
    if event=="subprocess.Popen":
        import subprocess
        prefix=subprocess.list2cmdline([str(BASE),"-I","-B","-X","utf8",str(DESKTOP/"g1_collect.py")])
        if args[0] not in (None,str(BASE)) or not re.fullmatch(re.escape(prefix)+r" g1-[0-9a-f]{32}",str(args[1])):
            events["denied_processes"].append(Path(str(args[1]).split()[0]).name[:50])
            raise PermissionError("G1 no dispatch")
        events["workers"]+=1
