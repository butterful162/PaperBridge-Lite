"""Assemble the fixed OFL fonts and Adobe mappings. Only --fetch uses the network."""
import argparse
import csv
from hashlib import sha256
from pathlib import Path
from urllib import request
from zipfile import ZipFile, ZipInfo, ZIP_LZMA

ROOT = Path(__file__).resolve().parent


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("Unexpected redirect while fetching static resources")


def resources():
    with (ROOT/"assets.csv").open(encoding="utf-8", newline="") as stream:
        rows = [r for r in csv.DictReader(stream) if r["file"].startswith(("babeldoc/cmap/", "babeldoc/fonts/"))]
    return sorted(rows, key=lambda r: r["file"])


def verify(path):
    rows = resources()
    with ZipFile(path) as z:
        if z.namelist() != [r["file"] for r in rows]:
            raise ValueError("Unexpected resource file set or order")
        for r in rows:
            name = r["file"]
            if z.getinfo(name).file_size != int(r["bytes"]) or sha256(z.read(name)).hexdigest() != r["sha256"]:
                raise ValueError(name)


def assemble(folder, target, fetch):
    if target.exists():
        raise FileExistsError(target)
    if fetch:
        folder.mkdir(parents=True, exist_ok=True)
    rows = resources()
    opener = request.build_opener(NoRedirect())
    for r in rows:
        name, url, size, h = r["file"], r["url"], int(r["bytes"]), r["sha256"]
        src = folder/h
        if not src.exists() and fetch:
            if not url.startswith("https://raw.githubusercontent.com/funstory-ai/BabelDOC-Assets/"):
                raise ValueError(url)
            with opener.open(url, timeout=120) as response:
                data = response.read(size+1)
            if len(data) != size or sha256(data).hexdigest() != h:
                raise ValueError(name)
            with src.open("xb") as f:
                f.write(data)
        if src.stat().st_size != size or sha256(src.read_bytes()).hexdigest() != h:
            raise ValueError(name)
    partial = target.with_name(target.name+".partial")
    with ZipFile(partial, "x") as z:
        for r in rows:
            info = ZipInfo(r["file"])
            info.create_system = 0
            info.external_attr = 0x20
            z.writestr(info, (folder/r["sha256"]).read_bytes(), compress_type=ZIP_LZMA)
    verify(partial)
    partial.rename(target)
    print(len(rows), "resources verified", target.stat().st_size, "bytes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--fetch", action="store_true")
    args = parser.parse_args()
    assemble(args.cache, args.target, args.fetch)
