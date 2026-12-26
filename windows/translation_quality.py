"""Local terminology and conservative checks; never calls a model or rewrites text."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import re

POLICY_VERSION = "academic-zh-1"

# Compare literal Arabic values as a multiset: Chinese/date order may differ.
NUMBER = re.compile(r"(?<![A-Za-z0-9])[+-]?[0-9]+(?:[.,][0-9]+)*(?:[eE][+-]?[0-9]+)?|[0-9]+(?:[.,][0-9]+)*(?:[eE][+-]?[0-9]+)?")
MONTHS = {name: i for i, name in enumerate(
    ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"), 1)}
MONTHS.update({name[:3]: value for name, value in list(MONTHS.items())})
ENGLISH_DATE = re.compile(r"\b([0-9]{1,2})\s+(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\.?\s+([0-9]{4})\b", re.I)


def numbers(text: str, marker_pattern: re.Pattern) -> Counter:
    # Formula, citation, tag and URL numbers are already locked verbatim.
    text = marker_pattern.sub(" ", text)
    # A named month becomes an Arabic month in normal Chinese date formatting.
    # Limit this exception to explicit day-month-year dates, not arbitrary words.
    text = ENGLISH_DATE.sub(lambda m: f"{m[1]} {MONTHS[m[2].lower()]} {m[3]}", text)
    return Counter(NUMBER.findall(text))


def term_pattern(terms: list[str], case_sensitive: bool = False) -> re.Pattern:
    # ASCII boundaries permit “VisDrone数据集”, but not “AP” inside “MAP”.
    return re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(
        re.escape(x) for x in sorted(terms, key=len, reverse=True)
    ) + r")(?![A-Za-z0-9_])", 0 if case_sensitive else re.IGNORECASE)


class TranslationPolicy:
    def __init__(self, instructions_path: Path, glossary_path: Path):
        self.paths = (instructions_path, glossary_path)
        self.contents = tuple(p.read_bytes() for p in self.paths)
        self.instructions = self.contents[0].decode("utf-8-sig")
        data = json.loads(self.contents[1].decode("utf-8-sig"))
        if (not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("revision"), str)
                or not data["revision"].strip() or not isinstance(data.get("entries"), list)):
            raise ValueError("Invalid glossary schema or revision")
        self.revision = data["revision"]
        self.entries, self.patterns = data["entries"], []
        seen = set()
        for entry in self.entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("aliases", []), list):
                raise ValueError("Invalid glossary entry or aliases")
            terms = [entry.get("source")] + entry.get("aliases", [])
            if (any(not isinstance(t, str) or not t.strip() for t in terms)
                    or not isinstance(entry.get("target"), str) or not entry["target"].strip()
                    or entry.get("mode", "translate") not in {"translate", "preserve"}
                    or not isinstance(entry.get("discouraged", []), list)
                    or any(not isinstance(t, str) or not t for t in entry.get("discouraged", []))):
                raise ValueError("Invalid glossary terms, target or mode")
            for term in terms:
                if term.casefold() in seen:
                    raise ValueError("Duplicate or conflicting glossary term")
                seen.add(term.casefold())
            # Exact case for names/acronyms: ordinary “map” must not imply mAP.
            self.patterns.append(term_pattern(terms, entry.get("mode") == "preserve"))
        self.fingerprint = hashlib.sha256(POLICY_VERSION.encode() + b"\0" +
            self.contents[0] + b"\0" + self.contents[1]).hexdigest()

    def assert_current(self) -> None:
        if tuple(p.read_bytes() for p in self.paths) != self.contents:
            raise ValueError("Translation policy changed; restart the adapter")

    def recommendations(self, texts: list[str], messages: list[dict]) -> list[dict]:
        # Only supplied text/context; no guessed document history or title.
        context = "\n".join(texts + [m["content"] for m in messages])
        return [entry for entry, pattern in zip(self.entries, self.patterns) if pattern.search(context)]

    def identifiers_match(self, source: str, target: str) -> bool:
        for entry, pattern in zip(self.entries, self.patterns):
            if entry.get("mode") == "preserve":
                # Compare actual spelling, not lowercased forms; never silently fix names.
                if Counter(pattern.findall(source)) != Counter(pattern.findall(target)):
                    return False
        return True

    def warnings(self, source: str, target: str, unit: int) -> list[dict]:
        codes = []
        patterns = {
            "mechanical_performed": r"进行了",
            "mechanical_implementation": r"实现了对",
            "mechanical_by_using": r"通过使用[^。！？\n]{0,32}来",
            "literal_wasted_computation": r"计算被浪费在",
            "literal_size_problem": r"规避小目标的尺寸问题",
        }
        for code, pattern in patterns.items():
            if re.search(pattern, target):
                codes.append(code)
        if len(target) > max(180, len(source) * 1.35):
            codes.append("possible_expansion")
        for entry, pattern in zip(self.entries, self.patterns):
            if pattern.search(source) and any(t in target for t in entry.get("discouraged", [])):
                codes.append("terminology_variant")
        # No source/translation text in findings; advice is not a fidelity score.
        return [{"unit": unit, "code": code} for code in sorted(set(codes))]
