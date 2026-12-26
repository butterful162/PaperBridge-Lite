"""Read-only dependencies and a private writable BabelDOC cache for Personal Next."""
import json
import product_paths as _pb
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
SETTINGS = HERE / "local-runtime.json"
LOCAL_ASSETS = _pb.HOME/".cache/babeldoc"


def configured_path(key, fallback):
    if not SETTINGS.is_file():
        return fallback
    raw = Path(json.loads(SETTINGS.read_bytes())[key])
    if raw.is_absolute() or ".." in raw.parts:
        raise ValueError("Invalid runtime path")
    raw = HERE.parent / raw
    return raw.resolve(strict=True)


def python():
    return configured_path("python", HERE / ".venv/Scripts/python.exe")


def packages():
    return python().parent / "Lib/site-packages"


def assets():
    return configured_path("layout_assets", LOCAL_ASSETS)


def assert_interpreter():
    if sys.version_info[:2] != (3, 12) or Path(sys.executable).resolve() != python().resolve():
        raise ValueError("Use the explicitly configured Python 3.12 runtime")


def bind_assets():
    from babeldoc.assets import assets as upstream

    original = upstream.get_cache_file_path
    shared = assets()
    if shared == LOCAL_ASSETS:
        return

    def locate(filename, sub_folder=None):
        if sub_folder not in {"fonts", "models", "cmap"} or filename == "rapidocr-retired-dummy.txt":
            return original(filename, sub_folder)
        if Path(filename).name != filename:
            raise ValueError("Unexpected BabelDOC asset name")
        if sub_folder == "fonts":
            expected = upstream.EMBEDDING_FONT_METADATA[filename]["sha3_256"]
        elif sub_folder == "cmap":
            expected = upstream.CMAP_METADATA[filename]["sha3_256"]
        elif filename == "doclayout_yolo_docstructbench_imgsz1024.onnx":
            expected = upstream.DOCLAYOUT_YOLO_DOCSTRUCTBENCH_IMGSZ1024ONNX_SHA3_256
        else:
            raise ValueError("Unrecognized shared model")
        path = shared / sub_folder / filename
        if not upstream.verify_file(path, expected):
            raise ValueError(f"Shared layout asset failed integrity check: {sub_folder}/{filename}")
        return path

    async def deny_download(*args, **kwargs):
        raise ValueError("The shared BabelDOC asset path is read-only")

    upstream.get_cache_file_path = locate
    upstream.download_file = deny_download
