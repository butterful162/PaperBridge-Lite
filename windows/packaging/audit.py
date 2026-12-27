"""Check public payload names, embedded identities and contents. No credential stores."""
import sys
from zipfile import ZipFile
from pathlib import Path
import json
from hashlib import sha256
import re
sys.path.insert(0,str(Path(__file__).resolve().parent))
from make_resources import verify as verify_resources

out=Path(sys.argv[1]).resolve()
archive=out/"project.zip"
root=Path(__file__).resolve().parent
if not __debug__:
    raise SystemExit("Optimized Python disables required audit checks")
installer=next(out.glob("*-setup.exe"))
with archive.open("rb") as a,installer.open("rb") as b:
    stub=b.read(installer.stat().st_size-archive.stat().st_size)
    assert sha256(archive.read_bytes()).hexdigest().encode("utf-16-le") in stub
    while block:=a.read(4*1024**2):
        assert block==b.read(len(block))
with ZipFile(archive) as z:
    keys=z.namelist()
    assert len(set(k.casefold() for k in keys))==len(keys)
    listing={s[65:]:s[:64] for s in z.read("files.sha256").decode().splitlines()}
    assert len(listing)==len(z.read("files.sha256").splitlines())
    assert sha256(z.read("files.sha256")).hexdigest().encode("utf-16-le") in z.read("PaperBridge-Lite.exe")
    rt={s[65:]:s[:64] for s in (root/"runtime.sha256").read_text(encoding="utf8").splitlines()}
    assert rt=={k:h for k,h in listing.items() if k.startswith("app/runtime/")}
    project=set(listing)-set(rt)
    assert "app/SUPPLEMENT.txt" in project and all(k.startswith("app/") for k in project)
    for n in ("online.lock.json","obtain.py"):
        assert z.read(".obtain/"+n)==(root/n).read_bytes()
    assert project|{"files.sha256","PaperBridge-Lite.exe",".obtain/online.lock.json",".obtain/obtain.py",".obtain/resources.zip"}==set(keys)
    with z.open(".obtain/resources.zip") as resources:
        verify_resources(resources)
    assert not any(k.lower().endswith((".whl",".onnx",".nupkg",".ttf",".otf",".conda")) for k in keys)
    assert {k for k in keys if k.lower().endswith((".dll",".exe"))}=={"PaperBridge-Lite.exe","app/desktop/bin/Release/net10.0-windows/PaperBridge-Lite.dll"}
    suspect=[]
    markers=["pdf2zh-adapter",r"\Users\User","DQ-DETR","workspace-g4","gui-g4"]
    for k in keys+["#stub"]:
        if k==".obtain/resources.zip":continue  # checked byte-for-byte against asset pins above
        data=stub if k=="#stub" else z.read(k)
        if k in project: assert sha256(data).hexdigest()==listing[k]
        if re.search(r"(^|/)(auth\.json|\.codex|\.api-slots|\.recovery|\.git|workspace\.json|g2b-data|\.env|plans|work)(/|$)|\.(pdf|sqlite3?|dpapi|db|key|log|jsonl|pdb|pyc)$",k,re.I):
            suspect.append((k,"name"))
        for mark in markers:
            if mark.encode() in data or mark.encode("utf-16-le") in data:
                suspect.append((k,mark))
        if not k.startswith("app/runtime/") and re.search(rb"\bsk-[a-zA-Z0-9_-]{25,}",data):
            suspect.append((k,"key format"))
    print("files",len(keys),"total bytes",sum(i.file_size for i in z.infolist()),"max path",max(len(k) for k in keys))
    print("findings",len(suspect),suspect[:15])
    assert not suspect
    print("PASS embedded payload identical to ZIP, file list, SHA-256 and targeted privacy scan")
