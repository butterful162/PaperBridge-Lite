"""Same-user snapshots. Never replace the active dispatch, recovery or credential stores."""
from hashlib import file_digest, sha256
import json
from pathlib import Path
import shutil
import stat
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

sys.path[:0]=[str(Path(__file__).resolve().parents[1]/"PaperBridge-Lite"),str(Path(__file__).resolve().parents[1])]
from product_paths import DATA_ROOT
from api_vault import _dpapi

LEGACY="PaperBridge-Lite snapshot v1"
LABEL="PaperBridge-Lite snapshot v2"


def inventory(root):
    result={}
    for f in root.rglob("*"):
        if f.resolve()!=f or f.is_junction() or f.is_symlink():
            raise ValueError("Unexpected redirect")
        if f.is_file():
            with f.open("rb") as stream:
                result[f.relative_to(root).as_posix()]=file_digest(stream,"sha256").hexdigest()
    return result


def business(key):
    # Only the desktop presentation and offline previews may enter the live workspace.
    if key in ("desktop/workspace.json","desktop/workspace.memory.json") or key.startswith("desktop/plans/"):
        return True
    # Reading copies and usage reports are for offline history only.
    parts=key.split("/")
    return (len(parts)>=3 and parts[0]=="work" and not parts[1].startswith(".")
            and (key.lower().endswith(".pdf") or parts[-1] in ("translation-usage.json","usage.json")))


def witness(files):
    # A digest is a comparison, never a substitute ledger. Absent state cannot match.
    if "work/.gui/queue.sqlite3" not in files:
        return None
    live={k:v for k,v in files.items() if k.startswith(("work/","cache/"))}
    return sha256(json.dumps(live,sort_keys=True).encode()).hexdigest()


def check(z):
    data=z.read("index.json")
    record=json.loads(data)
    current=record.get("version")==2
    if _dpapi(bytearray(z.read("index.dpapi")),LABEL if current else LEGACY,False)!=sha256(data).digest():
        raise ValueError("Invalid snapshot")
    index=record["files"] if current else record
    for key,value in index.items():
        if any(part in ("",".","..") for part in key.split("/")) or "\\" in key or ":" in key:
            raise ValueError("Invalid path")
        with z.open("data/"+key) as stream:
            if file_digest(stream,"sha256").hexdigest()!=value:
                raise ValueError("Damaged file")
    return {k:v for k,v in index.items() if business(k)},record.get("live") if current else None


def maintain(op,path,root=DATA_ROOT):
    if path.resolve().is_relative_to(root) or root.resolve()!=root:
        raise ValueError("Choose external location")
    with TemporaryDirectory(dir=path.parent if op=="backup" else root.parent) as tmp:
        stage=Path(tmp)
        if op=="backup":
            files=inventory(root)
            index={k:v for k,v in files.items() if business(k)}
            data=json.dumps(dict(version=2,files=index,live=witness(files)),sort_keys=True).encode()
            with ZipFile(stage/"archive","x",ZIP_DEFLATED,compresslevel=2) as z:
                for key in index:
                    z.write(root/key,"data/"+key)
                z.writestr("index.json",data)
                z.writestr("index.dpapi",_dpapi(bytearray(sha256(data).digest()),LABEL,True))
            with ZipFile(stage/"archive") as z:
                check(z)
            (stage/"archive").rename(path)
            return "备份已核验。密钥、派发授权和活动账本仅保留在本机。"
        if op!="restore":
            raise ValueError("Unknown operation")
        dest=stage/"profile"
        dest.mkdir()
        with ZipFile(path) as z:
            index,live=check(z)
            for key in index:
                target=dest/key
                target.parent.mkdir(parents=True,exist_ok=True)
                with z.open("data/"+key) as src,target.open("xb") as out:
                    shutil.copyfileobj(src,out)
        if inventory(dest)!=index:
            raise ValueError("Restore mismatch")
        suffix=uuid4().hex[:12]
        if not live or "desktop/workspace.json" not in index or witness(inventory(root))!=live:
            # In particular, never import a legacy queue, approval, recovery chain or slot.
            history=root.with_name(root.name+".history-"+suffix)
            dest.rename(history)
            for key in index:
                (history/key).chmod(stat.S_IREAD)
            return "仅恢复为只读历史资料。当前任务、用量和密钥未变，历史资料不能派发。\n"+str(history)
        current=root/"desktop"
        prior=root.with_name(root.name+".before-"+suffix)
        if current.exists():
            current.rename(prior)
        try:
            (dest/"desktop").rename(current)
        except OSError:
            if prior.exists():
                prior.rename(current)
            raise
        return "工作区已恢复。任务、用量、冻结状态和密钥均沿用本机当前记录。"


if __name__=="__main__":
    print(maintain(sys.argv[1],Path(sys.argv[2])))
