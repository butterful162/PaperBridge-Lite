"""Locate installed, separately obtained layout assets for synthetic PDF fixture tests."""
import os
from pathlib import Path


def assets():
    installed = Path(__file__).resolve().parents[1] / "PaperBridge-Lite/home/.cache/babeldoc"
    return Path(os.environ.get("PAPERBRIDGE_TEST_ASSETS", installed))
