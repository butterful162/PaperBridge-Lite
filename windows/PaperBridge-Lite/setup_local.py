"""Locate user-installed tools and prepare the private Lite runtime."""
import argparse
from dataclasses import dataclass
from hashlib import file_digest
import json
import os
import product_paths as _pb
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
from personal_runtime import LOCAL_ASSETS, assets

CACHE = _pb.DATA_ROOT/"cache"/"personal-cli.sqlite3"
MODEL = "doclayout_yolo_docstructbench_imgsz1024.onnx"
MODEL_SHA3 = "60be061226930524958b5465c8c04af3d7c03bcb0beb66454f5da9f792e3cf2a"


@dataclass(frozen=True)
class Poppler:
    path: Path
    version: str
    source: str


def probe_poppler(candidate, source):
    try:
        if not isinstance(candidate, str) or not Path(candidate).is_absolute():
            raise ValueError("expected an absolute executable path")
        path = Path(candidate).resolve(strict=True)
        if not path.is_file() or path.suffix.lower() != ".exe":
            raise ValueError("expected a native .exe")
        output = subprocess.run([str(path), "-v"], check=True, capture_output=True, timeout=10,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        match = re.search(rb"(?m)^pdftoppm version ([0-9][0-9A-Za-z.\-]*)\b", output.stderr + output.stdout)
        if not match:
            raise ValueError("version output did not identify pdftoppm")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        detail = str(error) if type(error) is ValueError else type(error).__name__
        raise ValueError(f"Poppler failed from {source} ({detail}).") from None
    return Poppler(path, match[1].decode("ascii"), source)


def discover_poppler():
    config = HERE / "local-tools.json"
    variable = "PAPERBRIDGE_POPPLER"
    if variable in os.environ:
        try:
            return probe_poppler(os.environ[variable], variable)
        except ValueError as error:
            raise ValueError(f"{error} Correct or unset the explicit {variable} override.") from None
    settings = json.loads(config.read_text(encoding="utf-8-sig")) if config.is_file() else {}
    if not isinstance(settings, dict):
        raise ValueError("local-tools.json must contain a Poppler settings object.")
    if "pdftoppm_explicit" in settings:
        try:
            return probe_poppler(str(HERE.parent / settings["pdftoppm_explicit"]), "explicit installation setting")
        except ValueError as error:
            raise ValueError(f"{error} Run install.ps1 -PopplerExe with a working path.") from None
    failed = []
    if "pdftoppm" in settings:
        try:
            return probe_poppler(settings["pdftoppm"], "legacy installation record")
        except ValueError as error:
            failed.append(str(error))
    for folder in os.get_exec_path():
        directory = Path(folder.strip('"'))
        candidate = directory / "pdftoppm.exe"
        if directory.is_absolute() and candidate.is_file():
            try:
                result = probe_poppler(str(candidate), "PATH")
            except ValueError as error:
                failed.append(str(error))
            else:
                if failed:
                    print(f"{failed[0]} Using verified Poppler on PATH.", file=sys.stderr)
                return result
    reason = f"{failed[0]} " if failed else ""
    raise ValueError(reason + "Install Poppler and add its bin directory to PATH, or run install.ps1 -PopplerExe.")


def verify_layout_assets():
    ASSETS = assets()
    for group in ("fonts", "models", "cmap", "tiktoken"):
        directory = ASSETS / group
        if not directory.is_dir() or not any(directory.iterdir()):
            raise ValueError("BabelDOC assets missing. Run install.ps1 -Warmup")
    with (ASSETS / "models" / MODEL).open("rb") as stream:
        if file_digest(stream, "sha3_256").hexdigest() != MODEL_SHA3:
            raise ValueError("BabelDOC layout model SHA3-256 does not match the pinned 0.7.1 model")
    if not (LOCAL_ASSETS / "tiktoken").is_dir():
        raise ValueError("The isolated tiktoken cache is missing")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warmup", action="store_true", help="fetch official BabelDOC assets; no translation")
    args = parser.parse_args()
    (_pb.WORK).mkdir(exist_ok=True)
    # Use the same schema as the existing offline/online candidate consumers.
    sys.path.insert(0, str(HERE.parent))
    from adapter import Config, child_environment
    from service import CodexCandidates, LitePolicy
    policy = LitePolicy(HERE.parent / "translation-instructions.txt", HERE.parent / "cv-glossary.json")
    backend = type("Offline", (), {"config": Config(model_alias="paperbridge-lite")})()
    CodexCandidates(backend, policy, CACHE, _pb.WORK/"bootstrap.jsonl")
    if args.warmup:
        profile = _pb.HOME
        profile.mkdir(exist_ok=True)
        env = child_environment()
        env.update(USERPROFILE=str(profile), HOME=str(profile), PYTHONDONTWRITEBYTECODE="1")
        subprocess.run([sys.executable, "-B", "-m", "babeldoc.main", "--warmup"],
                       env=env, check=True, timeout=900)
        verify_layout_assets()


if __name__ == "__main__":
    main()
