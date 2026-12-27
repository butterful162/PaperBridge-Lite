"""Retrieve or check original source archives. Does not unpack, build, or install."""
import argparse
import csv
import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
from urllib.parse import urlsplit
from urllib import request

ROOT = Path(__file__).resolve().parent


def table(name):
    with (ROOT/name).open(encoding="utf-8", newline="") as stream:
        yield from csv.DictReader(stream)


def archives(full):
    for row in table("python.csv"):
        if row["sdist_url"] and (full or row["name"] in (
            "babeldoc", "pdf2zh-next", "pymupdf", "certifi", "orjson", "tqdm"
        )):
            yield row["sdist_url"], row["sdist_sha256"]
    for row in table("sources.csv"):
        if row["type"] == "archive" and (full or row["name"] in (
            "mupdf", "poppler", "poppler-data", "libfreetype6"
        )):
            yield row["url"], row["pin"]
    for row in table("rust.csv"):
        yield row["src"], row["sha256"]


class SecureRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.port not in (None, 443):
        raise ValueError("HTTPS source required")


def verify(filename, expected):
    with filename.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("SHA-256 mismatch")


def obtain(url, expected, args):
    check(url)
    name = urlsplit(url).path.rsplit("/", 1)[1]
    if not name or name in (".", "..") or Path(name).name != name:
        raise ValueError("unexpected archive name")
    for folder in args.cache:
        p = folder/name
        if p.is_file():
            verify(p, expected)
            return
    if not args.fetch:
        raise FileNotFoundError("missing")
    folder = args.cache[0]
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        partial = Path(tmp)/name
        opener = request.build_opener(SecureRedirect())
        with opener.open(url, timeout=90) as response, partial.open("xb") as out:
            shutil.copyfileobj(response, out)
        verify(partial, expected)
        # Do not replace any existing file, including an invalid prior download.
        with (folder/name).open("xb") as dst, partial.open("rb") as src:
            shutil.copyfileobj(src, dst)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path, nargs="+", help="directories with archive basenames")
    parser.add_argument("--fetch", action="store_true", help="fetch missing archives to first directory over HTTPS")
    parser.add_argument("--all", action="store_true", help="include all other hash-pinned source archives")
    args = parser.parse_args()
    failed = 0
    items = list(archives(args.all))
    for url, expected in items:
        try:
            obtain(url, expected, args)
        except (OSError, ValueError) as exc:
            print(urlsplit(url).path.split("/")[-1], type(exc).__name__, file=sys.stderr)
            failed += 1
    print("Verified source archives:", len(items)-failed, "/", len(items))
    return int(failed != 0)


if __name__ == "__main__":
    sys.exit(main())
