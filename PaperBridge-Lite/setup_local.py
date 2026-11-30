"""Locate user-installed tools and prepare the private Lite runtime."""
import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ASSETS = HERE / "home/.cache/babeldoc"
CACHE = HERE / "cache/live.sqlite3"
MODEL = "doclayout_yolo_docstructbench_imgsz1024.onnx"
MODEL_SHA3 = "60be061226930524958b5465c8c04af3d7c03bcb0beb66454f5da9f792e3cf2a"


def native_executable(name, variable):
    config = HERE / "local-tools.json"
    settings = json.loads(config.read_text(encoding="utf-8-sig")) if config.is_file() else {}
    configured = os.environ.get(variable) or settings.get(name)
    located = configured or shutil.which(name + ".exe")
    if not located:
        raise ValueError(f"Install {name} or set {variable} to its native .exe path")
    path = Path(located).resolve(strict=True)
    if not path.is_file() or path.suffix.lower() != ".exe":
        raise ValueError(f"{name} must be a native .exe")
    return str(path)


def verify_layout_assets():
    for group in ("fonts", "models", "cmap", "tiktoken"):
        directory = ASSETS / group
        if not directory.is_dir() or not any(directory.iterdir()):
            raise ValueError("BabelDOC assets missing. Run install.ps1 -Warmup")
    with (ASSETS / "models" / MODEL).open("rb") as stream:
        if file_digest(stream, "sha3_256").hexdigest() != MODEL_SHA3:
            raise ValueError("BabelDOC layout model SHA3-256 does not match the pinned 0.7.1 model")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warmup", action="store_true", help="fetch official BabelDOC assets; no translation")
    args = parser.parse_args()
    (HERE / "work").mkdir(exist_ok=True)
    # Use the same schema as the existing offline/online candidate consumers.
    sys.path.insert(0, str(HERE.parent))
    from adapter import Config, child_environment
    from service import CodexCandidates, LitePolicy
    policy = LitePolicy(HERE.parent / "translation-instructions.txt", HERE.parent / "cv-glossary.json")
    backend = type("Offline", (), {"config": Config(model_alias="paperbridge-lite")})()
    CodexCandidates(backend, policy, CACHE, HERE / "work/bootstrap.jsonl")
    if args.warmup:
        profile = HERE / "home"
        profile.mkdir(exist_ok=True)
        env = child_environment()
        env.update(USERPROFILE=str(profile), HOME=str(profile), PYTHONDONTWRITEBYTECODE="1")
        subprocess.run([sys.executable, "-B", "-m", "babeldoc.main", "--warmup"],
                       env=env, check=True, timeout=900)
        verify_layout_assets()


if __name__ == "__main__":
    main()
