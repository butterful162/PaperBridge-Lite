"""Assemble a private runtime from authenticated archives, never from a mirror."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256, file_digest
import json
from pathlib import Path
import sys
import tarfile
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler
from zipfile import ZipFile

class SecureRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise ValueError("HTTPS required")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def need(ok, label):
    if not ok:
        raise ValueError(label)

def digest(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()

def acquire(item, temp, roots):
    kind,url,h,length,rel=item
    name=urlsplit(url).path.split("/")[-1]
    need(urlsplit(url).scheme=="https" and Path(name).name==name, name)
    if roots:
        file=next((p/name for p in roots if (p/name).is_file()),None)
        need(file is not None, name)
    else:
        file=temp/name
        with build_opener(SecureRedirect()).open(url,timeout=90) as resp,file.open("xb") as dst:
            left=length
            while left:
                b=resp.read(min(262144,left))
                need(b,name)
                dst.write(b)
                left-=len(b)
            need(not resp.read(1),name)
    need(file.stat().st_size==length and digest(file)==h,name)
    return file

def main(temp,roots):
    stage=temp.parent
    rt=stage/"app/runtime"
    listing={s[65:]:s[:64] for s in (stage/"files.sha256").read_text(encoding="utf8").splitlines()}
    expected={k[12:]:h for k,h in listing.items() if k.startswith("app/runtime/")}
    items=json.loads((temp/"online.lock.json").read_bytes())
    # Only emit fixed paths selected by the project manifest. No package install hooks.
    def put(key,data):
        if key not in expected:
            return
        if sha256(data).hexdigest()!=expected[key]:
            # Two Tencent wheels share this namespace file. Only the pinned copy wins.
            if key=="python/Lib/site-packages/tencentcloud/__init__.py":
                return
            raise ValueError(key)
        dest=rt/key
        dest.parent.mkdir(parents=True,exist_ok=True)
        with dest.open("xb") as f:
            f.write(data)
    with ZipFile(temp/"python.3.12.10.nupkg") as z:
        for name in z.namelist():
            if name.startswith("tools/") and "python/"+name[6:] in expected:
                put("python/"+name[6:],z.read(name))
    tool,=[r for r in items if r[0]=="tool"]
    with ZipFile(acquire(tool,temp,roots)) as z:
        for name in z.namelist():
            if name.startswith("zstandard/") and len(Path(name).parts)==2:
                p=temp/"zstandard"/Path(name).name
                p.parent.mkdir(exist_ok=True)
                p.write_bytes(z.read(name))
    sys.path.insert(0,str(temp))
    import zstandard
    def process(r):
        kind,url,_,_,rel=r
        name=urlsplit(url).path.split("/")[-1]
        try:
            file=acquire(r,temp,roots)
            if kind=="asset":
                put(rel,file.read_bytes())
            elif kind=="conda":
                with ZipFile(file) as z:
                    member,=[x for x in z.namelist() if x.startswith("pkg-") and x.endswith(".tar.zst")]
                    with z.open(member) as raw,zstandard.ZstdDecompressor().stream_reader(raw) as stream,tarfile.open(fileobj=stream,mode="r|") as tar:
                        for ent in tar:
                            if not ent.isfile():
                                continue
                            path=ent.name
                            if path.startswith("Library/bin/"):
                                path="poppler/"+path[12:]
                            if path.startswith(("poppler/","share/poppler/")) and path in expected:
                                put(path,tar.extractfile(ent).read())
            else:
                need(kind in ("net","wheel"),name)
                prefix="dotnet/" if kind=="net" else "python/Lib/site-packages/"
                with ZipFile(file) as z:
                    for n in z.namelist():
                        if prefix+n in expected:
                            put(prefix+n,z.read(n))
            if not roots:
                file.unlink()
        except Exception as exc:
            raise RuntimeError(name+" ("+type(exc).__name__+")") from exc
    work=[r for r in items if r[0]!="tool"]
    with ThreadPoolExecutor(4) as pool:
        jobs=[pool.submit(process,r) for r in work]
        try:
            for i,job in enumerate(jobs,1):
                job.result()
                if i%5==0 or i==len(work):
                    print(f"{i+2}/{len(work)+2}",flush=True)
        finally:
            for job in jobs:job.cancel()
    print("VERIFY",flush=True)
    actual={f.relative_to(stage).as_posix() for f in (stage/"app").rglob("*") if f.is_file()}
    need(actual==set(listing),"file set "+str(sorted(actual^set(listing))[:2]))
    for k,h in listing.items():
        need(digest(stage/k)==h,k)

if __name__=="__main__":
    try:
        main(Path(__file__).resolve().parent,[Path(x) for x in sys.argv[1].split(";") if x])
    except Exception as error:
        print("ERROR "+(str(error)[:150] if isinstance(error,(ValueError,RuntimeError)) else type(error).__name__),flush=True)
        sys.exit(1)
