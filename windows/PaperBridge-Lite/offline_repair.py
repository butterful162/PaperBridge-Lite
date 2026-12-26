"""Source-bound, zero-model offline repair binding for completed recovery chains."""
from __future__ import annotations

from pathlib import Path
import re

from diagnostics import read_json
from document_terms import DocumentTerms, build as build_document_terms
from recovery import LIMIT, hash_file
from service import MARKERS, fingerprint, validate


CJK_RE = re.compile(r"[\u3400-\u9fff]")
SPEC_FIELDS = frozenset({
    "schema",
    "parent",
    "source_sha256",
    "plan_id",
    "reviewed_sha256",
    "parent_pdf_sha256",
    "reason",
    "unit_edits",
})
EDIT_FIELDS = frozenset({
    "unit",
    "source_sha256",
    "previous_sha256",
    "target",
    "rationale",
})


def bind(spec, parent: Path, plan: dict, policy) -> dict:
    """Cryptographically bind an offline repair manifest to a sealed completed parent task."""
    if (
        not isinstance(spec, dict)
        or set(spec.keys()) != SPEC_FIELDS
        or spec["schema"] != 1
        or spec["parent"] != parent.name
        or spec["source_sha256"] != plan["source_sha256"]
        or spec["plan_id"] != plan["plan_id"]
        or not isinstance(spec["reason"], str)
        or not spec["reason"].strip()
        or not isinstance(spec["unit_edits"], list)
    ):
        raise ValueError("Offline repair does not identify the sealed source and parent plan")

    reviews_path = parent / "reviewed.json"
    result = read_json(parent / "result.json", LIMIT)
    if (
        not reviews_path.is_file()
        or hash_file(reviews_path) != spec["reviewed_sha256"]
        or result.get("status") != "REAL_LAYOUT_PRODUCED"
    ):
        raise ValueError("Offline repair requires the authenticated parent review and layout")

    expected_pdfs = {}
    for kind in ("zh", "en-zh"):
        item = result.get("files", {}).get(kind)
        if not isinstance(item, dict) or "path" not in item or "sha256" not in item:
            raise ValueError("Offline repair parent layout receipt is incomplete")
        path = Path(item["path"]).resolve(strict=True)
        if path.parent != (parent / "pdf").resolve() or hash_file(path) != item["sha256"]:
            raise ValueError("Offline repair parent PDF changed")
        expected_pdfs[kind] = item["sha256"]
    if spec["parent_pdf_sha256"] != expected_pdfs:
        raise ValueError("Offline repair parent PDF identity differs")

    parent_reviewed = read_json(reviews_path, LIMIT)
    logical = plan["logical"]
    if (
        not isinstance(parent_reviewed, dict)
        or set(parent_reviewed.keys()) != set(logical)
        or any(not isinstance(val, str) or not val.strip() for val in parent_reviewed.values())
    ):
        raise ValueError("Offline repair parent review does not match the frozen plan")
    current_terms = DocumentTerms(build_document_terms(logical, plan["source_sha256"], MARKERS.pattern), logical)
    seen_units: set[int] = set()
    for edit in spec["unit_edits"]:
        if not isinstance(edit, dict) or set(edit.keys()) != EDIT_FIELDS:
            raise ValueError("Malformed offline repair unit edit")
        unit = edit["unit"]
        if type(unit) is not int or not (1 <= unit <= len(logical)) or unit in seen_units:
            raise ValueError("Offline repair edit targets an invalid or duplicate unit")
        seen_units.add(unit)
        source = logical[unit - 1]
        if source not in parent_reviewed:
            raise ValueError("Offline repair parent review is missing the target unit")
        previous = parent_reviewed[source]
        if edit["source_sha256"] != fingerprint([source]):
            raise ValueError("Offline repair source unit fingerprint differs")
        if edit["previous_sha256"] != fingerprint([previous]):
            raise ValueError("Offline repair previous translation fingerprint differs")
        target = edit["target"]
        rationale = edit["rationale"]
        if (
            not isinstance(target, str)
            or not target.strip()
            or target == previous
            or not isinstance(rationale, str)
            or not rationale.strip()
        ):
            raise ValueError("Offline repair edit requires a changed translation and rationale")
        validate(source, target)
        if not CJK_RE.search(target):
            raise ValueError("Offline repair edit must keep the unit translated in Chinese")
        if not policy.identifiers_match(source, target) or any(
            item.get("blocking") for item in current_terms.findings(source, target)
        ):
            raise ValueError("Offline repair edit changed a technical identifier")

    return spec


def apply_edits(all_translations: dict[str, str], logical: list[str], spec: dict, *, formula=False) -> tuple[dict[str, str], list[dict]]:
    """Apply verified source-bound unit edits to a fresh copy of parent reviewed translations."""
    updated = dict(all_translations)
    applied = []
    for edit in spec["unit_edits"]:
        unit = edit["unit"]
        source = logical[unit - 1]
        previous = updated[source]
        if fingerprint([previous]) != edit["previous_sha256"]:
            raise ValueError("Offline repair cached parent review differs from sealed previous translation")
        target = edit["target"]
        validate(source, target, formula=formula)
        updated[source] = target
        applied.append({
            "unit": unit,
            "source_sha256": edit["source_sha256"],
            "previous_sha256": edit["previous_sha256"],
            "target_sha256": fingerprint([target]),
            "rationale": edit["rationale"],
        })
    return updated, applied
