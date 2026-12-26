"""Stable per-user locations, including for isolated layout workers."""
import ctypes
import os
from pathlib import Path


def known_folder(csidl):
    buf = ctypes.create_unicode_buffer(32768)
    if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) or not buf.value:
        raise OSError("无法定位 Windows 用户目录。")
    return Path(buf.value)


# Workers deliberately have a synthetic USERPROFILE. Shell32 expands the
# LocalAppData known-folder value against it, even with an explicit token.
_saved=os.environ.get("USERPROFILE")
try:
    os.environ["USERPROFILE"]=str(known_folder(40))
    _profile=known_folder(28)/"PaperBridge-Lite"
finally:
    if _saved is None:
        os.environ.pop("USERPROFILE",None)
    else:
        os.environ["USERPROFILE"]=_saved
if _profile.is_symlink() or _profile.is_junction():
    raise OSError("用户数据目录不可重定向。")
# Resolve the effective LocalAppData path after Windows has created its
# virtualized parent, including before the very first release check.
if not _profile.exists():
    _profile.mkdir(exist_ok=True)
DATA_ROOT = _profile.resolve()
WORK = DATA_ROOT / "work"
HOME = DATA_ROOT / "home"
DATA = DATA_ROOT / "desktop"
