"""Run the local Beta on a self-created text PDF. Produces TEST_ONLY evidence."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pymupdf


def fixture(path):
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((100, 85), "A Study of Synthetic Scientific Layout", fontsize=22)
        page.insert_text((225, 125), "A. Example and B. Example", fontsize=11)
        page.insert_text((75, 180), "ABSTRACT", fontsize=12)
        page.insert_text((75, 207), "This study compares the layout of research papers.", fontsize=11)
        page.insert_text((75, 232), "The results demonstrate a clear improvement in readability.", fontsize=11)
        page.insert_text((75, 282), "Introduction", fontsize=14)
        page.insert_text((75, 311), "A controlled experiment evaluated the original document.", fontsize=11)
        document.save(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entry", required=True, type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    work = root / "PaperBridge-Lite/work"
    tag = "smoke-" + uuid4().hex[:10]
    evidence = work / tag
    evidence.mkdir()
    source = evidence / "合成 PDF.pdf"
    fixture(source)
    bad = evidence / "wrong-source.json"
    bad.write_text(json.dumps({"source_sha256": "0" * 64}), encoding="utf-8")

    def call(*argv, succeeds=True):
        result = subprocess.run([sys.executable, "-X", "utf8", "-B", str(args.entry), *map(str, argv)],
                                input="", capture_output=True, encoding="utf-8", timeout=300)
        (evidence / f"{argv[0]}.txt").write_text(result.stdout + result.stderr, encoding="utf-8")
        if (result.returncode == 0) != succeeds:
            raise RuntimeError(f"Unexpected {argv[0]} status, see {evidence}")
        return result.stdout + result.stderr

    call("doctor")
    assert "interactive_document_approval_required" in call(
        "translate", source, "--model", "fixture-model", "--run-id", tag + "-live", succeeds=False)
    assert not (work / (tag + "-live")).exists()
    assert "interactive_sign_in_required" in call("sign-in", succeeds=False)
    assert "Continuation must identify" in call("resume", source, bad, "--run-id", tag + "-bad",
                                               succeeds=False)
    assert not (work / (tag + "-bad")).exists()
    assert "PLAN_READY" in call("plan", source, "--run-id", tag + "-plan")
    plan = work / (tag + "-plan")
    assert json.loads((plan / "translation-usage.json").read_text())["model_calls"] == 0
    assert not (plan / "result.json").exists()
    assert "TEST_ONLY_LAYOUT_PRODUCED" in call("demo", source, "--run-id", tag + "-demo")
    assert "TEST_ONLY_READBACK_COMPLETE" in call("check", tag + "-demo")
    layout = work / (tag + "-demo")
    outputs = json.loads((layout / "result.json").read_text(encoding="utf-8"))
    assert outputs["status"] == "TEST_ONLY_LAYOUT_PRODUCED" and outputs["real_model_calls"] == 0
    actual = json.loads((layout / "pdf-checks.json").read_text(encoding="utf-8"))
    page, = actual["pages"]
    assert page["sheet_geometry"] and page["dual_left_text_match"] and page["dual_right_text_match"]
    assert page["zh_characters"] > 0 and page["dual_right_zh_characters"] > 0
    for folder in (plan, layout, *layout.glob("skill-readback-*")):
        receipt = json.loads((folder/"run-receipt.json").read_text())
        assert receipt["exit_code"] == 0 and not receipt["error"]
        assert not receipt["remaining_at_job_close"]
    print("TEST_ONLY_SMOKE_PASSED", evidence)


if __name__ == "__main__":
    main()
