"""Resolve the desktop user's CLI, without changing PATH or the AppX registration."""
import ctypes as ct
import json
import product_paths as _pb
from pathlib import Path
import re

from adapter import AdapterError, native_codex_executable
from diagnostics import atomic_json
from gui_queue import need, Refused

PREFERENCE = _pb.WORK/"gui-codex.json"
FAMILY = "OpenAI.Codex_2p2nqsd0c76g0"


def registered_cli():
    # AppModel returns packages registered for this user, including non-default volumes.
    kernel = ct.WinDLL("kernel32")
    lookup = kernel.GetPackagesByPackageFamily
    count, size = ct.c_uint(), ct.c_uint()
    if lookup(FAMILY,ct.byref(count),None,ct.byref(size),None)!=122:  # ERROR_INSUFFICIENT_BUFFER
        return
    names = (ct.c_wchar_p*count.value)()
    storage = ct.create_unicode_buffer(size.value)
    if lookup(FAMILY,ct.byref(count),names,ct.byref(size),storage):
        return
    def version(full):
        return tuple(int(n) for n in full.split("_")[1].split("."))
    for full in sorted(names[:count.value],key=version,reverse=True):
        length = ct.c_uint()
        path = kernel.GetPackagePathByFullName
        if path(full,ct.byref(length),None)!=122:
            continue
        folder = ct.create_unicode_buffer(length.value)
        if not path(full,ct.byref(length),folder):
            yield Path(folder.value)/"app/resources/codex.exe"


def manual(value):
    path = Path(value)
    need(path.is_absolute() and re.fullmatch("[A-Za-z]:",path.drive)
         and path.name.lower()=="codex.exe" and ":" not in value[2:],
         "请选择本机的 codex.exe。")
    resolved = native_codex_executable(value)
    need(Path(resolved).name.lower()=="codex.exe","所选文件不是 codex.exe。")
    return resolved


def resolve_cli():
    stale = False
    if PREFERENCE.exists():
        try:
            value = json.loads(PREFERENCE.read_bytes())
            if value:
                return manual(value),"手动选择"
        except (OSError,ValueError,TypeError,AdapterError):
            stale = True
    prefix = "原路径失效 · " if stale else ""
    try:
        return native_codex_executable("codex"),prefix+"PATH"
    except (AdapterError,OSError):
        pass
    for path in registered_cli():
        try:
            return native_codex_executable(str(path)),prefix+"WindowsApps (MSIX)"
        except (AdapterError,OSError):
            continue
    raise Refused("未找到 Codex CLI，请在设置中选择 codex.exe。")


def backend(executable):
    # Initial login must work even before the user has a .codex directory.
    from adapter import CodexBackend
    from personal_cli import root_settings
    settings=root_settings()
    settings.codex_executable=executable
    return CodexBackend(settings)


def status(selection=None):
    source,version,path="未找到","",""
    try:
        if selection:
            path,source=manual(selection),"手动选择"
        else:
            if selection=="":
                atomic_json(PREFERENCE,"")
            path,source=resolve_cli()
        cli=backend(path)
        label,logged_in=cli.local_status()
        need(re.fullmatch(r"codex-cli [0-9][0-9A-Za-z.+-]{0,63}",label),"无法识别 Codex CLI 版本。")
        version=label
        if selection:
            atomic_json(PREFERENCE,path)
        login="已登录 ChatGPT · "+account(path) if logged_in else "未登录 ChatGPT"
    except (AdapterError,OSError,ValueError) as error:
        if selection:
            raise Refused("无法验证所选 codex.exe，请检查安装。原设置未更改。") from None
        login=str(error) if isinstance(error,Refused) else "无法核实，请检查安装与本机登录目录"
    return dict(cli=login,source=source,version=version,path=path)


def check_binding(paper):
    from recovery import hash_file
    try:
        current,_=resolve_cli()
        if current==paper["cli_path"] and hash_file(Path(current))==paper["cli_exe_sha256"]:
            return
    except (OSError,Refused):
        pass
    raise Refused("Codex CLI 路径或文件已变化，请重新预检。")


def account_label(account):
    email=account.get("email") or ""
    left,_,domain=email.partition("@")
    masked=left[:1]+"***@"+domain if left and re.fullmatch(r"[A-Za-z0-9.-]+",domain) else "邮箱未提供"
    workspace=account.get("workspaceName") or "未提供"
    if "@" in workspace:
        workspace="已隐藏"
    plan=account.get("planType") or "未提供"
    return f"{masked} · 工作区 {workspace[:80]} · 订阅 {plan[:32]}"


def account(executable):
    # A cold app-server can exit before answering. Retry metadata only.
    return _read_account(executable) or _read_account(executable) or "邮箱、工作区及订阅暂不可用"


def _read_account(executable):
    """Query public account metadata only. Never open auth files or start a turn."""
    import subprocess, threading
    cli=backend(executable)
    calls=[dict(id=1,method="initialize",params=dict(clientInfo=dict(name="paperbridge",title="PaperBridge",version="3"))),
           dict(method="initialized"),dict(id=2,method="account/read",params=dict(refreshToken=False))]
    try:
        with subprocess.Popen([cli.executable,"app-server","--listen","stdio://"],env=cli.environment(),
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            timer=threading.Timer(10,proc.kill)
            timer.start()
            try:
                for call in calls:
                    proc.stdin.write(json.dumps(call).encode()+b"\n")
                proc.stdin.flush()
                for line in proc.stdout:
                    msg=json.loads(line)
                    if msg.get("id")==2:
                        row=msg.get("result",{}).get("account")
                        if isinstance(row,dict) and row.get("type")=="chatgpt":
                            return account_label(row)
                        break
            finally:
                timer.cancel()
                proc.stdin.close()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
    except (OSError,ValueError,TypeError):
        pass
    return None
