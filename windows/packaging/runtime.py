"""Assemble a private x64 runtime from local qualified build inputs. No downloads."""
import csv
import hashlib
from importlib import metadata
import os
from pathlib import Path
import shutil
import sys
from zipfile import ZipFile, ZIP_DEFLATED

def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()

def copy(path,target):
    if not path.is_file() or path.is_symlink() or path.resolve()!=path:
        raise ValueError(path)
    target.parent.mkdir(parents=True,exist_ok=True)
    if not target.exists() or digest(path)!=digest(target):
        shutil.copyfile(path,target)

def tree(src,dst):
    assert src.is_dir(),src
    for folder,dirs,files in os.walk(src):
        dirs[:]=[d for d in dirs if d.lower() not in {"__pycache__","test","tests",".git","examples","pip","ensurepip","idlelib","turtledemo","venv"}]
        for name in files:
            if name.lower() in {"direct_url.json","record","auth.json",".env"} or Path(name).suffix.lower() in {".pyc",".pdb",".pdf",".pth",".ipynb"}:
                continue
            rel=Path(folder).relative_to(src)/name
            copy(src/rel,dst/rel)

def bundle(base,out):
    dot=Path(os.environ["ProgramFiles"])/"dotnet"
    lite=base/"runtimes/paperbridge-lite"
    py=base/"reports/beta-preparation-local/cpython/tools"
    pop=base/"runtimes/zotero-poppler/26.07.0-h6618ce5_3-ec562760ce05"
    src=pop/"prefix/Library/bin"
    rt=out/"stage/app/runtime"
    rt.mkdir(parents=True,exist_ok=True)
    for part in ("host/fxr","shared/Microsoft.NETCore.App","shared/Microsoft.WindowsDesktop.App"):
        rel=part+"/10.0.10"
        tree(dot/rel,rt/"dotnet"/rel)
    for name in ("dotnet.exe","LICENSE.txt","ThirdPartyNotices.txt"):
        copy(dot/name,rt/"dotnet"/name)
    for part in ("DLLs","Lib"):
        tree(py/part,rt/"python"/part)
    for f in [*py.glob("*.dll"),py/"python.exe",py/"pythonw.exe",py/"LICENSE.txt",*src.glob("msvcp140*.dll"),src/"concrt140.dll"]:
        copy(f,rt/"python"/f.name)
    site=rt/"python/Lib/site-packages"
    tree(lite/"python312-venv/Lib/site-packages",site)
    tree(lite/"babeldoc",rt/"babeldoc")
    for f in [*src.glob("*.dll"),src/"pdftoppm.exe",src/"pdftotext.exe"]:
        copy(f,rt/"poppler"/f.name)
    tree(pop/"prefix/share/poppler",rt/"share/poppler")
    from fontTools.ttLib import TTFont
    with (rt/"dependencies.csv").open("w",encoding="utf-8-sig",newline="") as fh:
        writer=csv.writer(fh)
        writer.writerow(("Component","Version","License / notices"))
        writer.writerows([("Microsoft.NETCore.App + WindowsDesktop.App","10.0.10","dotnet/LICENSE.txt; ThirdPartyNotices.txt"),
                          ("CPython",sys.version.split()[0],"python/LICENSE.txt"),("Poppler","26.07.0","GPL; see notices")])
        for dist in sorted(metadata.distributions(path=[site]),key=lambda x:x.name.lower()):
            m=dist.metadata
            writer.writerow((dist.name,dist.version,(m.get("License-Expression") or m.get("License") or " | ".join(c for c in m.get_all("Classifier",[]) if c.startswith("License")) or "See package metadata").splitlines()[0][:200]))
        for f in sorted((rt/"babeldoc/fonts").glob("*.ttf")):
            with TTFont(f,lazy=True) as font:
                n=font["name"].getDebugName
                writer.writerow((f.name,n(5),str(n(13))+" "+str(n(14))))
    files=sorted(f for f in rt.rglob("*") if f.is_file())
    print(len(files),sum(f.stat().st_size for f in files),max(len(str(f.relative_to(rt))) for f in files),flush=True)
    with ZipFile(out/"runtime.zip","x",ZIP_DEFLATED,compresslevel=2) as z:
        for f in files:
            z.write(f,f.relative_to(rt.parents[1]).as_posix())

if __name__=="__main__":
    bundle(*(Path(arg).resolve() for arg in sys.argv[1:]))
