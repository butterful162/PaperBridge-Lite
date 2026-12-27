"""Offline assembly from locked inputs. No pip, network or install hooks."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256, file_digest
import json
from pathlib import Path
import sys
import tarfile
from urllib.parse import urlsplit
from zipfile import ZipFile


def need(ok, label):
    if not ok:
        raise ValueError(label)


def digest(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def acquire(item, roots):
    _, url, h, length, _ = item
    name = urlsplit(url).path.split("/")[-1]
    need(urlsplit(url).scheme == "https" and Path(name).name == name, name)
    file = next((p/n for p in roots for n in (h, name) if (p/n).is_file()), None)
    need(file is not None and not file.is_symlink() and file.stat().st_size == length and digest(file) == h, name)
    return file


# Undo only the private VC import name added by the wheel builder. Both input
# and output are pinned. These three open-source extensions are unsigned.
VC_IMPORTS = {
    "hyperscan/_hs_ext.cp312-win_amd64.pyd": "abf4c6b3c29974bcf8cad846a007b6912aba09f4f8705224f1231e92bf3dbf57",
    "numpy/_core/_multiarray_umath.cp312-win_amd64.pyd": "984e1530910fcae3af7dd555fc9de2e6b082b717f59001e4d68d42e31951c8d9",
    "numpy/fft/_pocketfft_umath.cp312-win_amd64.pyd": "93ca6320ff04cc968e0deac60bc10457deda6f2137d89e973fa14e3a8d70e340",
}


def extension(name, data):
    if name not in VC_IMPORTS:
        return data
    old = b"msvcp140-a4c2229bdc2a2a630acdc095b4d86008.dll\x00"
    need(sha256(data).hexdigest() == VC_IMPORTS[name] and data.count(old) == 1, name)
    return data.replace(old, b"msvcp140.dll".ljust(len(old), b"\x00"))


# Keep the Python interface but use exactly the same FTL build as Poppler.
# ctypes loads dependent libraries from the directory of the standalone DLL.
FONT_LIBS = {
    "poppler/freetype.dll": "python/Lib/site-packages/freetype/libfreetype.dll",
    "poppler/libpng16.dll": "python/Lib/site-packages/freetype/libpng16.dll",
    "poppler/zlib.dll": "python/Lib/site-packages/freetype/zlib.dll",
}


def main(temp, roots):
    stage = temp.parent
    rt = stage/"app/runtime"
    listing = {s[65:]:s[:64] for s in (stage/"files.sha256").read_text(encoding="utf8").splitlines()}
    expected = {k[12:]:h for k,h in listing.items() if k.startswith("app/runtime/")}
    items = json.loads((temp/"online.lock.json").read_bytes())

    def put(key, data):
        need(key in expected and sha256(data).hexdigest() == expected[key], key)
        dest = rt/key
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as f:
            f.write(data)

    print("RESOURCES", flush=True)
    with ZipFile(temp/"resources.zip") as z:
        for entry in z.infolist():
            key = entry.filename
            need(key.startswith(("babeldoc/cmap/", "babeldoc/fonts/")), key)
            data = z.read(entry)
            put(key, data)
            if key == "babeldoc/fonts/SourceHanSansCN-Regular.ttf":
                # Poppler Windows searches this private filename. The OFL font
                # remains unmodified with its original family and copyright.
                put("share/fonts/arialuni.ttf", data)
    # Bootstrap has already extracted the locked interpreter and standard library.
    tool, = [r for r in items if r[0] == "tool"]
    with ZipFile(acquire(tool, roots)) as z:
        for name in z.namelist():
            if name.startswith("zstandard/") and len(Path(name).parts) == 2:
                p = temp/"zstandard"/Path(name).name
                p.parent.mkdir(exist_ok=True)
                p.write_bytes(z.read(name))
    sys.path.insert(0, str(temp))
    import zstandard

    def process(r):
        kind, url, _, _, rel = r
        name = urlsplit(url).path.split("/")[-1]
        try:
            file = acquire(r, roots)
            if kind == "asset":
                put(rel, file.read_bytes())
            elif kind == "conda":
                with ZipFile(file) as z:
                    member, = [x for x in z.namelist() if x.startswith("pkg-") and x.endswith(".tar.zst")]
                    with z.open(member) as raw, zstandard.ZstdDecompressor().stream_reader(raw) as stream, tarfile.open(fileobj=stream, mode="r|") as tar:
                        for ent in tar:
                            if not ent.isfile():
                                continue
                            path = ent.name
                            if path.startswith("Library/bin/"):
                                path = "poppler/"+path[12:]
                            if path.startswith(("poppler/", "share/poppler/")) and path in expected:
                                data = tar.extractfile(ent).read()
                                put(path, data)
                                if path in FONT_LIBS:
                                    put(FONT_LIBS[path], data)
            else:
                need(kind == "wheel", name)
                prefix = "python/Lib/site-packages/"
                with ZipFile(file) as z:
                    for n in z.namelist():
                        if prefix+n in expected and prefix+n not in FONT_LIBS.values():
                            data = extension(n, z.read(n))
                            put(prefix+n, data)
                            if n == "babeldoc/_rust_il.pyd":
                                # tiktoken-rs 0.12.1 in the pinned BabelDOC wheel.
                                # Same bytes as o200k_base. Preserve the independent
                                # cache digest and both pre-existing offline checks.
                                put("babeldoc/tiktoken/fb374d419588a4632f3f557e76b4b70aebbca790",
                                    data[14304208:14304208+3613922])
        except Exception as exc:
            raise RuntimeError(name+" ("+type(exc).__name__+")") from exc

    work = [r for r in items if r[0] not in ("python", "tool")]
    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(process, r) for r in work]
        try:
            for i,job in enumerate(jobs, 1):
                job.result()
                if i%5 == 0 or i == len(work):
                    print(f"{i+2}/{len(work)+2}", flush=True)
        finally:
            for job in jobs:
                job.cancel()
    print("VERIFY", flush=True)
    actual = {f.relative_to(stage).as_posix() for f in (stage/"app").rglob("*") if f.is_file()}
    need(actual == set(listing), "file set "+str(sorted(actual ^ set(listing))[:2]))
    for k,h in listing.items():
        need(digest(stage/k) == h, k)


if __name__ == "__main__":
    try:
        main(Path(__file__).resolve().parent, [Path(x) for x in sys.argv[1].split(";") if x])
    except Exception as error:
        print("ERROR "+(str(error)[:150] if isinstance(error, (ValueError,RuntimeError)) else type(error).__name__), flush=True)
        sys.exit(1)
