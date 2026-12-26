"""Translation service for the upstream public OpenAI-compatible interface."""
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

from adapter import AdapterError, Config, Protector, TranslationRequest
from candidate_layout import code_words, size_spans
from diagnostics import safe_api_detail, usage as measured_usage
from translation_quality import ENGLISH_DATE, MONTHS, TranslationPolicy

POLICY_VERSION = "lite-academic-review-5"
DOCUMENT_OUTPUT_REVISION = "document-output-8"
PROTOCOL_VERSION = "babeldoc-openai-v1"
WORD = re.compile(r"[A-Za-z0-9]+(?:[-.'’][A-Za-z0-9]+)*")
DIMENSION = (
    r"(?<![A-Za-z0-9_.+\-−×])(?<![+\-−×]\s)([0-9]+)"
    r"(?:\s*[×乘]\s*|-by-)([0-9]+)(?![A-Za-z0-9_]|\.[0-9]|\s*[×乘]|-by-)"
)
EMAIL = (r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9_%+-]+(?:\.[A-Za-z0-9_%+-]+)*@"
         r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,63}(?![A-Za-z0-9_-])")
CONTACT = re.compile(rf"https?://[^\s<>,;]+|(?:mailto:)?{EMAIL}", re.I)
# Preserve the existing literal carriers outside source-supported dimensions.
MARKERS = Protector([DIMENSION, EMAIL])
TEST_WORDS = ("研究", "模型", "用于", "目标", "方法", "分析", "分别", "说明", "比较", "结果", "检测", "关系")
NUMERIC = re.compile(
    r"(?:(?<![A-Za-z0-9.])(?<![0-9]\s)[+\-−](?=[0-9]))?"
    r"[0-9]+(?:\.[0-9]+)*(?:[eE][+\-−]?[0-9]+)?"
)


def _numeric_text(text, marker_pattern):
    # Check semantic numbers independently of PDF spacing, the thousands
    # separator and ASCII/Unicode minus. Hyphens within names or ranges do
    # not carry the sign of the second term.
    text = ENGLISH_DATE.sub(lambda m: f"{m[1]} {MONTHS[m[2].lower()]} {m[3]}", text)
    text = re.sub(r"(?<![0-9])([+\-−])\s+(?=[0-9])", r"\1", text)
    text = marker_pattern.sub(lambda m: m[0] if m[0] in {"+", "−"} else " ", text)
    text = re.sub(r"(?<![0-9])([0-9]{1,3})(?:,[0-9]{3})+(?![0-9])",
                  lambda m: m[0].replace(",", ""), text)
    return text


def numbers(text, marker_pattern):
    return Counter(value.replace("−", "-") for value in NUMERIC.findall(_numeric_text(text,marker_pattern)))


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def cache_key(source, context, policy, config):
    return fingerprint({"source": source, "context": context, "target": "zh",
                        "glossary_policy": policy.fingerprint, "policy": POLICY_VERSION,
                        "model": config.codex_model, "reasoning": config.reasoning_effort,
                        "protocol": PROTOCOL_VERSION})


def dimension_pair(source, target):
    dimensions = list(size_spans(source,MARKERS.pattern))
    standalone = bool(dimensions and isinstance(dimensions[0][2],tuple)
                      and dimensions[0][:2] == (len(source)-len(source.lstrip()),len(source.rstrip())))
    return dimensions, list(size_spans(target,MARKERS.pattern,standalone=standalone))


def dimension_signature(dimensions):
    return [axes for _,_,axes in dimensions]


def without_dimensions(text, dimensions):
    parts = []
    previous = 0
    for start,end,_ in dimensions:
        parts.extend((text[previous:start]," "))
        previous = end
    parts.append(text[previous:])
    return ''.join(parts)


# A Unicode minus and ASCII minus are equivalent in an unmasked unary
# number. Formula and URL tokens retain their exact bytes.
def _unary(text):
    return re.sub(r"(?<![A-Za-z0-9.\-])−(?=\s*[0-9])",
                  lambda m: m[0] if text[:m.start()].rstrip()[-1:].isdigit() else "-", text)


FORMULA = re.compile(r"\{v[1-9][0-9]*\}")
FORMULA_TEMPLATE = "ordered-items-4"
FORMULA_POLICY = "formula-bijection-v1"
RATIO_TEMPLATE = "ordered-items-5"
RATIO_POLICY = "formula-bijection-v2"
FORMULA_POLICIES = {FORMULA_TEMPLATE:FORMULA_POLICY,RATIO_TEMPLATE:RATIO_POLICY}
RATIO = re.compile(rf"(?<!/)({FORMULA.pattern})/({FORMULA.pattern})(?!/)")
FORMULA_RULE = ("每个 @@KEEP_...@@ 标记逐字复制且仅出现一次。仅限各单元列出的同组公式可按身份调整语序，"
                "不得跨组、跨固定标记或跨单元。其余标记原序不变。禁止自造标记。"
                "逐项核对输入与输出、特征与通道、比较及因果方向，不得因语序改变公式所指。")


def formula_mode(profile):
    policy = profile and FORMULA_POLICIES.get(profile.get("template"))
    return policy if policy and profile.get("masking")==policy else False


def ratio_blocks(source, formula):
    """Only unambiguous, literal {vN}/{vM} triples. Never infer adjacency from a token list."""
    if formula!=RATIO_POLICY or "/" not in source:
        return {}
    counts = Counter(FORMULA.findall(source))
    return {a:(a,"/",b) for a,b in RATIO.findall(source) if a!=b and counts[a]==counts[b]==1}


def spacing_safe(raw, fixed):
    """A spacing edit must preserve the source signatures used by layout validation."""
    before, after = dimension_pair(raw, fixed)
    if numbers(raw, MARKERS.pattern) != numbers(fixed, MARKERS.pattern):
        conflict = "numbers"
    elif dimension_signature(before) != dimension_signature(after):
        conflict = "dimensions"
    elif MARKERS.markers(raw) != MARKERS.markers(fixed):
        conflict = "markers"
    elif ratio_blocks(raw, RATIO_POLICY) != ratio_blocks(fixed, RATIO_POLICY):
        conflict = "ratios"
    else:
        return True
    logging.getLogger(__name__).warning("Skipping spacing edit: changed %s wire=%s", conflict, fingerprint(raw))
    return False


def formula_order(values, observed, blocks=None):
    """Return original KEEP indices, including each slash's own identity."""
    values,observed = list(values),list(observed)
    if blocks:
        def pack(items):
            atoms = []
            i = 0
            while i<len(items):
                block = blocks.get(items[i])
                if block and tuple(items[i:i+3])==block:
                    atoms.append(block)
                    i += 3
                else:
                    atoms.append(items[i])
                    i += 1
            return atoms
        packed = pack(values)
        if len(packed)!=len(values)-2*len(blocks):
            return None
        order = _atom_order(packed,pack(observed))
        if order is None:
            return None
        indices = []
        offset = 0
        for atom in packed:
            width = 3 if isinstance(atom,tuple) else 1
            indices.append(range(offset,offset+width))
            offset += width
        return [index for i in order for index in indices[i]]
    return _atom_order(values,observed)


def _atom_order(values,observed):
    if values==observed:
        return list(range(len(values)))
    movable = [isinstance(v,tuple) or bool(FORMULA.fullmatch(v)) for v in values]
    ids = {v:i for i,v in enumerate(values) if movable[i]}
    if (len(ids)!=sum(movable)
            or Counter(values)!=Counter(observed)):
        return None
    order = [ids.get(v,i) for i,v in enumerate(observed)]
    group = 0
    groups = []
    for v in values:
        groups.append(group)
        if v not in ids:
            group += 1
    if any(values[j]!=v or groups[i]!=groups[j] for i,(v,j) in enumerate(zip(observed,order))):
        return None
    return order


def validate(source, target, *, formula=False):
    if not isinstance(target, str) or not target.strip():
        raise AdapterError("empty_target", "Empty translation", 422)
    source, target = _unary(source), _unary(target)
    expected, observed = dimension_pair(source,target)
    if dimension_signature(expected) != dimension_signature(observed):
        raise AdapterError("markers_changed", "Protected dimensions changed", 422)
    if formula:
        # Keep even normalized sizes as barriers instead of erasing their position.
        def partition(text,dims):
            out,prev = [],0
            for a,b,_ in dims:
                out.extend(MARKERS.markers(text[prev:a]))
                out.append("size")
                prev = b
            return out+MARKERS.markers(text[prev:])
        blocks = ratio_blocks(source,formula)
        if (any("".join(block) not in target for block in blocks.values())
                or formula_order(partition(source,expected),partition(target,observed),blocks) is None):
            raise AdapterError("markers_changed","Formula partition changed",422)
    source, target = without_dimensions(source,expected), without_dimensions(target,observed)
    if not formula and MARKERS.markers(source) != MARKERS.markers(target):
        raise AdapterError("markers_changed", "Protected markers changed", 422)
    if numbers(source, MARKERS.pattern) != numbers(target, MARKERS.pattern):
        raise AdapterError("numbers_changed", "Protected numeric values changed", 422)


class LitePolicy(TranslationPolicy):
    """Compare proven PDF spacing variants within glossary model families."""

    def __init__(self, instructions_path, glossary_path):
        super().__init__(instructions_path, glossary_path)
        self.document_terms = None
        self.wire_identifiers = {}
        self.wire_spacing = {}
        self.caption_literals = {}
        families = set()
        for entry in self.entries:
            if entry.get("mode") == "preserve":
                for term in (entry["source"], *entry.get("aliases", [])):
                    match = re.fullmatch(r"([A-Za-z][A-Za-z0-9-]*)-[0-9]+[A-Z]?", term)
                    if match:
                        families.add(match[1])
        family = "|".join(map(re.escape, sorted(families, key=lambda f: (-len(f), f))))
        model = rf"({family})[ \t]*(?:[-‐‑]\s*)?([0-9]+[A-Z]?)"
        self.model = re.compile(rf"(?<![A-Za-z0-9_]){model}(?![A-Za-z0-9_])") if families else None
        self.joined_models = re.compile(
            rf"(?<![A-Za-z0-9_])({model})(and|or)(?={model}(?![A-Za-z0-9_]))"
        ) if families else None
        metrics = r"mAP|AP(?:[0-9]+|[SML])?|AR(?:[0-9]+|[SML])?|FPS|FLOPs"
        self.metric = re.compile(rf"(?<![A-Za-z0-9_])(?:{metrics})(?![A-Za-z0-9_])")
        self.attached_metric = re.compile(
            rf"(?<![A-Za-z0-9_.])([0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
            rf"({metrics})(?![A-Za-z0-9_])")

    def model_spacing(self, text):
        # Work outside literal URLs/formulas/markup. A glued conjunction is
        # split only when both sides are recognizable family members.
        def normalize(plain):
            if self.model:
                plain = self.joined_models.sub(r"\1 \4 ", plain)
                plain = self.model.sub(r"\1-\2", plain)
            return self.attached_metric.sub(r"\1 \2", plain)

        parts = []
        start = 0
        for match in MARKERS.pattern.finditer(text):
            if match[0].isspace():
                continue
            parts.extend((normalize(text[start:match.start()]), match[0]))
            start = match.end()
        parts.append(normalize(text[start:]))
        return "".join(parts)

    def spacing_patterns(self):
        """Return (tracked_patterns, embedded_pattern) used to detect source-PDF-proven degluing."""
        tracked = [(entry["source"], pattern) for entry, pattern in zip(self.entries, self.patterns)
                   if entry.get("mode") == "preserve"]
        extended_metrics = re.compile(
            r"(?<![A-Za-z0-9_])(?:mAP|AP(?:[0-9]+|[SML])?|AR(?:[0-9]+|[SML])?|FPS|(?:[GMTKk])?FLOP[sS])(?![A-Za-z0-9_])"
        )
        tracked.append(("metrics", extended_metrics))
        embed_alts = [r"mAP", r"AP(?:[0-9]+|[SML])?", r"AR(?:[0-9]+|[SML])?", r"FPS", r"(?:[GMTKk])?FLOP[sS]"]
        for entry in self.entries:
            if entry.get("mode") == "preserve":
                for term in (entry["source"], *entry.get("aliases", [])):
                    embed_alts.append(re.escape(term))
        if self.model:
            tracked.append(("model_families", self.model))
            embed_alts.append(self.model.pattern.replace("(?<![A-Za-z0-9_])", "").replace("(?![A-Za-z0-9_])", ""))
        return tracked, re.compile("(?:" + "|".join(embed_alts) + ")")

    def source_with_spacing(self, source):
        entries = self.wire_spacing.get(source)
        if not entries:
            return source
        from candidate_layout import apply_wire_spacing

        return apply_wire_spacing(source, entries, MARKERS.pattern)

    def identifiers_match(self, source, target):
        return not self.identifier_differences(source, target)

    def identifier_differences(self, source, target):
        code_difference = self.code_difference(source,target)
        literals = {"code_identifiers":code_difference} if code_difference else {}
        comparison_source = self.source_with_spacing(source)
        if self.document_terms is not None:
            from candidate_layout import explicit_literal_differences, identifier_source, prose_view

            literals.update(explicit_literal_differences(source,target,MARKERS.pattern))
            comparison_source = identifier_source(comparison_source,MARKERS.pattern)
            comparison_source,target = (prose_view(text,MARKERS.pattern,self.model_spacing)
                                        for text in (comparison_source,target))
        else:
            comparison_source,target = self.model_spacing(comparison_source),self.model_spacing(target)
        pairs = [(entry["source"], pattern) for entry, pattern in zip(self.entries, self.patterns)
                 if entry.get("mode") == "preserve"]
        pairs.append(("metrics", self.metric))
        if self.model:
            pairs.append(("model_families", self.model))
        differences = {name: {"source": pattern.findall(comparison_source), "target": pattern.findall(target)}
                       for name, pattern in pairs
                       if Counter(pattern.findall(comparison_source)) != Counter(pattern.findall(target))}
        if literals:
            differences["source_literals"] = literals
        return differences

    def recommendations(self, texts, messages):
        terms = super().recommendations([self.model_spacing(self.source_with_spacing(text)) for text in texts], messages)
        if not self.document_terms:
            return terms
        selected = self.document_terms.recommendations(texts)
        selected_sources = {term['source'] for term in selected}
        return [term for term in terms if term['source'] not in selected_sources]+selected

    def bind_document_terms(self, record, logical):
        from candidate_layout import validate_wire_spacing_entries
        from document_terms import DocumentTerms

        self.document_terms = DocumentTerms(record,logical)
        self.wire_identifiers = record.get('wire_identifiers',{})
        raw_spacing = record.get('wire_spacing',{})
        self.wire_spacing = {
            src: validate_wire_spacing_entries(src, entries)
            for src, entries in raw_spacing.items()
        }
        self.caption_literals = record.get('caption_literals',{})
        self.fingerprint = fingerprint([self.fingerprint,DOCUMENT_OUTPUT_REVISION,record])
        self.instructions += ('\n论文术语约束只用于 constraint_units 指定的 source_texts 下标（从 0 起）。'
                              '同一概念优先沿用推荐译法。遇到不同义项、合理同义表达或槽边界时，以源文语义为准。'
                              '只保留源中已有的缩写，不推测含义或补写全称。代码、命令参数和明确标为原样的字面值逐字保留。'
                              '\n重排中文时保留施事、条件与结论的对应关系。正文采用中文标点，'
                              '引用或公式标记外只加一枚必要标点。'
                              '\n保留代码标识符的完整拼写、大小写和顺序，包括内部排版标记。'
                              '已明确为尺寸的整数轴可用 × 连接，保留数值、次序、维数及原有单位。'
                              '普通乘法、公式、变量及代码继续按原样保护。')
        return self

    def code_pattern(self, source):
        names = {*self.wire_identifiers.get(source,()),*self.caption_literals.get(source,()),
                 *(m[0] for m in code_words(source))}
        if not names:
            return None
        choices = '|'.join(map(re.escape,sorted(names,key=lambda name:(-len(name),name))))
        return re.compile(rf'(?<![A-Za-z0-9_])(?:{choices})(?![A-Za-z0-9_])')

    def code_difference(self, source, target):
        pattern = self.code_pattern(source)
        if pattern:
            expected, observed = pattern.findall(source),pattern.findall(target)
            if expected!=observed:
                return {"source":expected,"target":observed}
        return None

    def carrier_spans(self, source, text):
        dimensions = dimension_pair(source,text)[1]
        code = self.code_pattern(source)
        # The full source-proven identifier takes precedence over a nested
        # underline or numbered layout token. Its exact wire text is restored.
        markers = [match.span() for match in MARKERS.pattern.finditer(text)]
        sizes = [(start,end) for start,end,value in dimensions if isinstance(value,str)]
        code_spans = [(a,b) for a,b in (match.span() for match in code.finditer(text))
                      if not any(left <= a and b <= right for left,right in markers+sizes)] if code else []
        excluded = code_spans + [(start,end) for start,end,_ in dimensions]
        return sorted(sizes + code_spans + [(start,end) for start,end in markers
                                      if not any(left <= start and end <= right for left,right in excluded)])

    def protect_candidate(self, source):
        return MARKERS.protect(source,spans=self.carrier_spans(source,source))

    def formula_indices(self, source, target, formula=True):
        def carriers(text):
            return [text[a:b] for a,b in self.carrier_spans(source,text)]
        order = formula_order(carriers(source),carriers(target),ratio_blocks(source,formula))
        if order is None:
            raise AdapterError("marker_mismatch","Carrier identity or boundary changed",422)
        return order

    def mask_draft(self, source, draft, protection, profile=None):
        parts = []
        previous = 0
        tokens = list(protection.values)
        formula = formula_mode(profile)
        if formula:
            validate(source,draft,formula=formula)
            tokens = [tokens[i] for i in self.formula_indices(source,draft,formula)]
        for (start,end),token in zip(self.carrier_spans(source,draft),tokens,strict=True):
            if draft[start:end]!=protection.values[token]:
                raise ValueError("Draft carrier identity changed")
            parts.extend((draft[previous:start],token))
            previous = end
        parts.append(draft[previous:])
        return ''.join(parts)

    def term_findings(self, source, target):
        if not self.document_terms:
            return []
        return self.document_terms.findings(source, target, comparison_source=self.source_with_spacing(source))

    def validate_reviewed_terms(self, source, target):
        findings = [item for item in self.term_findings(source,target) if item['blocking']]
        if findings:
            raise AdapterError("document_term_review", "Frozen paper terminology needs reviewed verification", 422)

    def candidate_layout(self, source, target, notes=None, *, formula=False):
        if self.document_terms is None:
            return target,[]
        from candidate_layout import normalize

        revised,changes = normalize(source,target,MARKERS.pattern,notes)
        if changes:
            validate(source,revised,formula=formula)
        return revised,changes


KEEP_PREFIX = r"(?i:@@KEEP|@KEEP_|KEEP_[0-9a-f]{16}_)"


def keep_feedback(policy, source, protection, candidate, formula=False):
    """Describe the failed unit by position only. Never trust a suffix as an identity."""
    from api_authorization import verified_masks

    verified_masks(policy,[source],[protection])
    positions = {token:i for i,token in enumerate(protection.values)}
    expected = list(range(len(positions)))
    observed = []
    # Only exact tokens in the verified old map have positions. Keep broken
    # prefixes visible without consuming a following, possibly adjacent token.
    for match in re.finditer(r"@@KEEP_[0-9a-f]{16}_[0-9]{5}@@|"+KEEP_PREFIX,candidate):
        token = match[0]
        observed.append(positions.get(token,"unknown") if token.endswith("@@") else "malformed")
    counts = Counter(observed)
    missing = [i for i in expected if not counts[i]]
    duplicate = [i for i in expected if counts[i]>1]
    order = list(dict.fromkeys(i for i in observed if type(i) is int))
    if formula:
        values = list(protection.values.values())
        if formula_order(values,[values[i] for i in order],ratio_blocks(source,formula)) is not None:
            order = expected
    issues = [name for name,found in (("missing",missing),("duplicate",duplicate),
              ("unknown",counts["unknown"]),("order",order!=sorted(order)),
              ("malformed",counts["malformed"])) if found]
    first = next((i for i,v in enumerate(observed) if i!=v),
                 len(observed) if len(observed)<len(expected) else None)
    return dict(expected_order=expected,observed_order=observed,first_mismatch=first if not formula or issues else None,
                issues=issues,missing=missing,duplicate=duplicate,
                guidance=FORMULA_RULE if formula else "编号仅表示本单元标记从零开始的位置。只复制本次 source_texts 中的 KEEP 标记，"
                         "逐字、依次、各一次，不输出编号列表。可拆分长句或在语义适合时用“均来自”等句式保序。")


def _at_edges(text):
    """Bind literal @ runs to their adjacent KEEP identities, excluding token delimiters."""
    parts = re.split(r"(@@KEEP_[0-9a-f]{16}_[0-9]{5}@@)",text)
    edges = set()
    for i in range(0,len(parts),2):
        gap = parts[i]
        for run in re.finditer(r"[@＠]+",gap):
            left = parts[i-1] if i and run.start()==0 else None
            right = parts[i+1] if i+1<len(parts) and run.end()==len(gap) else None
            if left or right:
                edges.add((left,run[0],right))  # A shared run cannot be split or duplicated.
    return edges


def restore_candidate(protection, candidate, *, formula=False):
    """Restore exact upstream tokens with the Lite numerical comparison."""
    if not isinstance(candidate, str) or not candidate.strip():
        raise AdapterError("empty_target", "Candidate is empty", 422)
    tokens = re.findall(r"@@KEEP_[^@\s]+@@", candidate)
    if formula:
        # Check nonce identities before unmasking, including repeated fixed literals.
        mapping = protection.values
        rest = re.sub(r"@@KEEP_[0-9a-f]{16}_[0-9]{5}@@","\0",candidate)
        order = (formula_order(mapping.values(),[mapping[t] for t in tokens],ratio_blocks(protection.original,formula))
                 if Counter(tokens)==Counter(mapping.keys()) else None)
        if (order is None or [list(mapping)[i] for i in order]!=tokens
                or re.search(r"(?i)[@＠]+\s*keep|keep_|[｛{]\s*[vｖ]",rest)
                or _at_edges(candidate)!=_at_edges(protection.masked)):
            raise AdapterError("marker_mismatch","KEEP identity or partition changed",422)
    elif tokens != list(protection.values):
        raise AdapterError("marker_mismatch", "KEEP tokens differ", 422)
    target = re.sub(r"@@KEEP_[^@\s]+@@", lambda m: protection.values[m[0]], candidate)
    if "@@KEEP_" in target or re.search(r"\x60{3}|</?(?:think|analysis)\b", target, re.I):
        raise AdapterError("unexpected_output", "Unexpected model formatting", 422)
    validate(protection.original, target,formula=formula)
    prose = MARKERS.pattern.sub(" ", protection.original)
    if len(re.findall(r"[A-Za-z]{2,}", prose)) >= 4 and not re.search(r"[\u3400-\u9fff]", target):
        raise AdapterError("missing_chinese", "Natural language source needs Chinese", 422)
    return target


def formula_pairs(binding, reviewed):
    """Allow layout exceptions only for explicitly audited source/target pairs."""
    if binding.get("formula_policy") not in FORMULA_POLICIES.values():
        return frozenset()
    if fingerprint(reviewed)!=binding["reviewed_sha256"]:
        raise ValueError("Reviewed translations changed")
    evidence = {(item["source"],item["target"]) for item in binding.get("segment_review",[])}
    pairs = set()
    for source,target in reviewed.items():
        if binding["formula_policy"]==RATIO_POLICY:
            validate(source,target,formula=RATIO_POLICY)
        if MARKERS.markers(source)==MARKERS.markers(target):
            continue
        if (fingerprint(source),fingerprint(target)) not in evidence:
            raise ValueError("Formula review missing")
        pairs.add((source,target))
        if "{paperbridge_join}" in source or "{paperbridge_join}" in target:
            for a,b in zip(source.split("{paperbridge_join}"),target.split("{paperbridge_join}"),strict=True):
                pairs.add((a.strip(),b.strip()))
    return frozenset(pairs)


def deterministic(source):
    """Keep protected spans; replace prose locally to exercise actual CJK layout."""
    if not WORD.search(source):
        return source

    def replace(m):
        if any(c.isdigit() for c in m[0]):
            return m[0]
        return TEST_WORDS[sum(ord(c) for c in m[0].lower()) % len(TEST_WORDS)]

    spans = sorted([(m.start(), m.end()) for pattern in (MARKERS.pattern, ENGLISH_DATE)
                    for m in pattern.finditer(source)])
    pieces = []
    edits = []
    previous = 0
    for start, end in spreads(spans, len(source)):
        chunk = source[previous:start]
        for word in WORD.finditer(chunk):
            value = replace(word)
            if value != word[0]:
                edits.append((previous + word.start(), previous + word.end(), value))
        pieces.extend((WORD.sub(replace, chunk), source[start:end]))
        previous = end
    target = "".join(pieces)
    # Attached signs and unit abbreviations must keep the same numeric reading.
    if numbers(source, MARKERS.pattern) != numbers(target, MARKERS.pattern):
        target = source
        for start, end, value in reversed(edits):
            proposed = target[:start] + value + target[end:]
            if numbers(source, MARKERS.pattern) == numbers(proposed, MARKERS.pattern):
                target = proposed
    target = re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", target)
    validate(source, target)
    return target


def spreads(spans, length):
    """Merge overlapping protected word/date ranges before substituting."""
    current = None
    for start, end in spans:
        if current is None:
            current = start, end
        elif start <= current[1]:
            current = current[0], max(end, current[1])
        else:
            yield current
            current = start,end
    if current is not None:
        yield current
    yield length,length


def normalized(text):
    import unicodedata
    return re.sub(r"\W+", "", unicodedata.normalize("NFKC", text)).casefold()


def contact_only(text):
    remainder, hits = CONTACT.subn("", text)
    return bool(hits and not remainder.strip(" \t\r\n,;，；|()<>[]"))


def residual_english(policy, source, target):
    """Route likely untranslated prose to review, excluding source-backed names."""
    plain=MARKERS.pattern.sub(" ",target)
    # Retain names such as Faster R-CNN, but never exempt ordinary title-case prose.
    for model in re.findall(r"(?<![A-Za-z])(?:[A-Z][a-z]+ +)?(?:[A-Z]+-[A-Z]{2,}|(?:Vision +)?Transformers?)\b",source):
        plain=plain.replace(model," ")
    for term in policy.recommendations([source],[]):
        translated=term.get("target","")
        names=[translated,*re.findall(r"[A-Za-z][A-Za-z0-9-]+",translated)]
        if term.get("mode")=="preserve":
            names.extend([term["source"],*term.get("aliases",[])])
        for name in names:
            if name and re.search("[A-Za-z]",name):
                plain=re.sub(r"(?<![A-Za-z0-9_])"+re.escape(name)+r"(?![A-Za-z0-9_])"," ",plain)
    for word in re.findall(r"[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*",plain):
        if len(word)==1:
            continue
        if word in source and (word.isupper() or re.search(r"[0-9]|[a-z][A-Z]|[A-Z]{2}|[_-]",word)
                               or word in ("px","ms","mm","cm","km","Hz","sec","et","al")):
            continue
        return True
    return False


def candidate_payload(policy, sources, context, stage, profile=None):
    protected = [policy.protect_candidate(text) for text in sources]
    return protected, candidate_fields(policy,sources,context,stage,[p.masked for p in protected],profile)


def candidate_fields(policy, sources, context, stage, masked, profile=None):
    instruction = ("Translate source_texts into academic Simplified Chinese." if stage == "drafts"
                   else "Compare each draft to its source and return the full corrected Chinese translation.")
    # Title is context only. It cannot introduce additional glossary requirements.
    hints = policy.recommendations(sources, [])
    payload = {
        "source_texts": masked,
        "request_messages": context,
        "term_recommendations": [{k:v for k,v in t.items() if not (k=="target" and t.get("mode")=="preserve"
                                 and v==t["source"])} for t in hints],
        "instructions": instruction + " Copy each KEEP once in order. "
                        "保留负号、小数精度、引用、尺寸轴顺序和单位。区分百分比与百分点。"
                        "逐项核对条件、比较和结论，槽两侧语义不得迁移。"
                        "指标缩写（如 AP）逐项保持原次数，并列比较不重复补写。",
    }
    if profile and profile.get("deep_review") and stage=="reviewed":
        payload["instructions"] += " 逐句反查遗漏、否定、因果强度、比较基线、图表指代与跨段术语，直接修正偏差。"
    if any("0-padding" in s for s in sources):
        payload["instructions"] += " 0-padding 译为 0填充。"
    if formula_mode(profile):
        groups = []
        for text in sources:
            spans = policy.carrier_spans(text,text)
            ids = [text[a:b] for a,b in spans if FORMULA.fullmatch(text[a:b])]
            runs = []
            if len(ids)==len(set(ids)):
                sizes = list(size_spans(text,MARKERS.pattern))
                blocks = ratio_blocks(text,formula_mode(profile))
                end = -1
                for i,(a,b) in enumerate(spans):
                    if i>end and FORMULA.fullmatch(text[a:b]):
                        if (end!=i-1 or not runs or any(spans[end][1]<=start<a for start,_,_ in sizes)):
                            runs.append([])
                        end = i+2 if text[a:b] in blocks else i
                        runs[-1].append([i,i+1,end] if end!=i else i)
            groups.append([run for run in runs if len(run)>1])
        if any(groups):
            payload["instructions"] = payload["instructions"].replace("in order.",
                "in order except for the specified formula groups.") + (
                " 每项可调序组如下（按各自 source_texts 中 KEEP 出现顺序从零编号，空列表表示不可调序）"
                + json.dumps(groups,separators=(",",":")))
            if formula_mode(profile)==RATIO_POLICY:
                payload["instructions"] += " 组内嵌套的三项是连续比值，只能整体移动，三个 KEEP 必须原序紧邻，内部不得插入文字或空格。"
    return payload

def numeric_feedback(source,candidate):
    """Use validate's numeric view. Token context never decides acceptance."""
    source,candidate = _unary(source),_unary(candidate)
    left,right = dimension_pair(source,candidate)
    source,candidate = without_dimensions(source,left),without_dimensions(candidate,right)
    expected,observed = (numbers(s,MARKERS.pattern) for s in (source,candidate))
    missing,extra = expected-observed,observed-expected
    delta = missing.keys() | extra.keys()

    def tokens(text):
        text = _numeric_text(text,MARKERS.pattern)
        result = {}
        end = 0
        for match in NUMERIC.finditer(text):
            if match.start()<end or match[0].replace("−","-") not in delta:
                continue
            start,end = match.span()
            while start and text[start-1].isascii() and text[start-1].isalnum():
                start -= 1
            while end<len(text) and text[end].isascii() and text[end].isalnum():
                end += 1
            result[text[start:end]] = None
        return list(result)

    def describe(counts):
        return "、".join(f"{n}（{count}次）" for n,count in sorted(counts.items())) or "无"

    before,after = tokens(source),tokens(candidate)
    common = set(before) & set(after)
    context = ""
    for label,side in (("原文",before),("候选",after)):
        unique = [t for t in side if t not in common]
        if unique:
            context += f"仅{label}出现的相关片段 {'、'.join(unique)}。"
    return dict(expected_numbers=sorted(expected.items()),observed_numbers=sorted(observed.items()),
                missing_numbers=sorted(missing.items()),extra_numbers=sorted(extra.items()),
                source_tokens=before,candidate_tokens=after,
                guidance=f"本单元缺失 {describe(missing)}，多出 {describe(extra)}。{context}"
                         "严格按本单元原文保留数字和技术标识符，禁止从相邻单元移入或移出。")


def evaluate_candidate(policy,protection,output,stage,draft,api,segmented=False,profile=None):
    source = protection.original
    original = target = None
    notes,changes,differences = set(),[],{}
    error = None
    try:
        formula = api and formula_mode(profile)
        original = restore_candidate(protection,output,formula=formula)
        target,changes = policy.candidate_layout(source,original,notes,formula=formula)
        if formula:
            policy.formula_indices(source,target,formula)
        if segmented:
            from api_segments import check_prose
            try:
                check_prose(policy,protection,target)
            except ValueError:
                raise AdapterError("segment_content","Invalid segment coverage",422) from None
        differences = policy.identifier_differences(source,target)
        if differences:
            raise AdapterError("identifier_mismatch","Glossary-protected identifier changed",422)
        if stage=="reviewed":
            policy.validate_reviewed_terms(source,target)
    except AdapterError as exc:
        error = dict(reason=exc.code,expected_numbers=sorted(numbers(source,MARKERS.pattern).items()))
        precise = False
        if api and profile and "segments" in profile:
            from api_segments import CURRENT
            precise = profile["template"] in (CURRENT,*FORMULA_POLICIES)
        candidate = output
        if not api and exc.code in ("marker_mismatch","markers_changed"):
            error.update(guidance="逐字复制本次 KEEP，不合并或增删。保留尺寸轴和公式，不补符号。",
                         keep_count=len(protection.values))
        if api and (protection.values or re.search(KEEP_PREFIX,output) or
                    (precise and re.search(r"(?i)KEEP_",output))):
            error["keep"] = keep_feedback(policy,source,protection,output,formula)
            if precise:
                # Only exact entries of the independently verified map may contribute numbers.
                candidate = re.sub(r"@@KEEP_[0-9a-f]{16}_[0-9]{5}@@|(?i:@@KEEP|@?KEEP_)[^\s@]*",
                                   lambda m: protection.values.get(m[0]," "),output)
        else:
            error.update(candidate=output,draft=draft)
        if precise:
            diff = numeric_feedback(source,candidate)
            if exc.code=="numbers_changed" or diff["missing_numbers"] or diff["extra_numbers"]:
                error.update(diff)
        if exc.code=="document_term_review":
            error["document_terms"] = policy.term_findings(source,target)
        if differences:
            error["identifier_differences"] = differences
    return dict(error=error,target=target,original=original,changes=changes,notes=notes,differences=differences)


class CodexCandidates:
    """Translate and review bounded batches, committing each accepted unit."""
    def __init__(self, backend, policy: TranslationPolicy, database: Path, audit: Path, *, journal=None):
        self.backend = backend
        self.policy = policy
        self.database = database
        self.audit = audit
        self.journal = journal
        self.counts = Counter()
        from api_plan import CACHE_NAME, is_api
        self.api = is_api(getattr(backend, "cache_identity", {}))
        if not self.api and (database.name == CACHE_NAME or getattr(journal, "api", False)):
            raise ValueError("Cannot open API cache as legacy candidates")
        if self.api:
            if not journal or not journal.api or journal.plan["identity"] != backend.cache_identity:
                raise ValueError("API candidates require a verified journal")
            if hasattr(backend,"route") and backend.route.binding != journal.plan["transport"]:
                raise ValueError("API transport differs from plan")
            journal.verify_cache(database, policy)
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as db, db:
            for table in ("drafts", "reviewed"):
                db.execute(f"CREATE TABLE IF NOT EXISTS {table}(key TEXT PRIMARY KEY, target TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS rejected(key TEXT, stage TEXT, reason TEXT, "
                       "PRIMARY KEY(key, stage))")

    def record(self, value):
        with self.audit.open("a", encoding="utf-8") as log:
            log.write(json.dumps(value, ensure_ascii=False) + "\n")

    def key(self, source, context):
        if hasattr(self.backend, "cache_identity"):
            from recovery import cache_key as bound_key
            return bound_key(source,context,self.policy,self.backend.cache_identity)
        return cache_key(source, context, self.policy, self.backend.config)

    def call(self, sources, context, stage, drafts, feedback):
        retries=0 if self.api else getattr(self.backend,"retry_limit",0)
        for n in range(retries+1):
            try:
                return self._attempt(sources,context,stage,drafts,feedback)
            except AdapterError as e:
                if (n==retries or not self.journal or self.journal.entries[-1]["state"]!="provider_failed"
                        or getattr(e,"diagnostic",{}).get("error_category") not in ("network","request_deadline")
                        or self.backend.requests>=self.backend.dispatch_limit):
                    raise
                time.sleep(2**n)
                self.backend.blocked=False

    def _attempt(self, sources, context, stage, drafts, feedback):
        if self.api:
            if self.journal.prior["model_calls_without_usage"]:
                raise AdapterError("recovery_plan","Unsettled ancestor request")
            if (self.backend.cache_identity != self.journal.plan["identity"]
                    or getattr(self.backend,"policy",self.policy) is not self.policy):
                raise ValueError("API backend or policy changed")
            self.journal.verify_cache(self.database, self.policy)
            self.journal.check_subset([self.key(s,context) for s in sources])
            if hasattr(self.backend,"route") and self.backend.route.binding != self.journal.plan["transport"]:
                raise ValueError("API transport changed")
        profile = getattr(self.backend,"config",None) if self.api else None
        protected, payload = candidate_payload(self.policy, sources, context, stage,profile)
        if drafts is not None:
            payload["draft"] = [
                self.policy.mask_draft(source,draft,p,profile)
                for source,p,draft in zip(sources,protected,drafts,strict=True)
            ]
        if feedback and not self.api:
            # Old KEEP nonces are invalid in a new request. Only send diagnostics.
            payload["validation_feedback"] = [
                {k:v for k,v in f.items() if k not in ("candidate","draft")} for f in feedback]
        elif feedback:
            from api_segments import prepare
            prepare(payload,protected,feedback,self.api and "segments" in self.backend.config
                    and not getattr(self.journal,"grant",{}).get("extra"),self.backend.config)
        if self.api and getattr(self.journal,"unit_mode",False):
            from api_segments import target_only
            target_only(payload,self.journal.plan["logical"],sources)
        if not self.api and stage=="reviewed" and getattr(self.backend,"strategy",None)=="deep":
            payload["instructions"] += " 逐句反查遗漏、否定、因果强度、比较基线、图表指代与跨段术语。发现偏差直接定修，不输出说明。"
        action = "repair_" + stage if feedback else stage
        if self.api and getattr(self.journal,"grant",{}).get("extra"):
            if stage!="drafts" or not feedback or self.journal.entries:
                raise ValueError("Expected exactly one additional draft")
            action = "extra_drafts"
        self.counts["model_calls"] += 1
        self.counts[action + "_calls"] += 1
        if feedback:
            self.counts["targeted_retry_units"] += len(sources)
        attempt = self.journal.start(action,[self.key(s,context) for s in sources]) if self.journal else None
        def stamp(event):
            if attempt:
                try:
                    with (self.journal.folder/"request-times.jsonl").open("a",encoding="ascii") as log:
                        log.write(json.dumps([event,attempt["attempt_id"],action,time.time()])+"\n")
                except OSError:
                    pass  # Telemetry never controls billing or candidate persistence.
        stamp("start")
        try:
            body = json.dumps(payload,ensure_ascii=False,separators=(",",":"))
            if self.api:
                # In-memory only. Bind the original map and immutable prompt to this attempt.
                if "protocol_mode" in payload:
                    from api_segments import metadata
                    attempt.update(metadata(payload))
                    self.journal.flush_attempts()
                    self.journal.checkpoint()
                self.journal.wire_candidate = (attempt,tuple(protected),body)
            if attempt:
                result, usage = self.backend.translate(body,len(sources),before_send=lambda:self.journal.sending(attempt))
            else:
                result, usage = self.backend.translate(body,len(sources))
            if (not isinstance(result,list) or len(result) != len(sources)
                    or any(not isinstance(x,str) or (self.api and not x.strip()) for x in result
                           if not (x is None and self.api and getattr(self.journal,"flexible",False)))):
                problem = AdapterError("protocol","Invalid candidate batch")
                problem.diagnostic = {"error_category":"protocol","usage":measured_usage(usage)}
                raise problem
            if self.api:
                usage = measured_usage(usage) or {}
                if attempt["state"] != "in_flight":
                    raise AdapterError("protocol","Missing request callback")
        except AdapterError as error:
            detail = getattr(error,"diagnostic",{})
            if self.api:
                detail = safe_api_detail(detail)
                detail.setdefault("error_category","protocol")
                error = AdapterError(detail["error_category"],"API request blocked")
                error.diagnostic = detail
            usage = detail.get("usage")
            if usage:
                self.counts.update(usage)
            error.stage = action
            if attempt:
                self.journal.finish(attempt,detail,failed=True)
            self.record({"stage":action,"units":len(sources),"error":error.code,"usage":usage,
                         "diagnostic":detail})
            if self.api:
                raise error from None
            raise
        finally:
            stamp("end")
            if self.api:
                self.journal.wire_candidate = None
        if attempt:
            self.journal.finish(attempt,{**self.backend.last_response,"usage":usage},failed=False)
        self.counts.update({k: v for k, v in usage.items() if k.endswith("_tokens")})
        self.record({"stage": action, "units": len(sources), "usage": usage or None})
        return protected, result

    def translate(self, sources, context):
        sources = list(dict.fromkeys(sources))
        keys = {s: self.key(s, context) for s in sources}
        if self.api:
            self.journal.verify_cache(self.database, self.policy)
            self.journal.check_subset(list(keys.values()))
        self.policy.assert_current()
        with closing(sqlite3.connect(self.database)) as db:
            def cached(table, source):
                if self.api:
                    value = self.journal.rows[table].get(keys[source])
                    row = (value,) if value is not None else None
                else:
                    row = db.execute(f"SELECT target FROM {table} WHERE key=?", (keys[source],)).fetchone()
                if row:
                    formula = self.api and formula_mode(getattr(self.backend,"config",None))
                    validate(source,row[0],formula=formula)
                    if formula:
                        self.policy.formula_indices(source,row[0],formula)
                    if not self.policy.identifiers_match(source, row[0]):
                        raise AdapterError("identifier_mismatch", "Cached translation needs identifier review", 422)
                    if table == "reviewed":
                        self.policy.validate_reviewed_terms(source,row[0])
                    self.counts[table + "_hits"] += 1
                    return row[0]
                return None

            overlay = self.api and getattr(self.journal,"overlay",False)
            reviewed = {s: value for s in sources if (value := cached("reviewed", s)) is not None}
            remaining = [s for s in sources if s not in reviewed]
            drafts = {s: value for s in remaining if (value := cached("drafts", s)) is not None}
            failures = {}
            focused = not self.api and getattr(self.backend,"strategy",None)=="focused"
            extra = self.api and getattr(self.journal,"grant",{}).get("extra")
            for stage, accepted in (("drafts", drafts), ("reviewed", reviewed)):
                candidates = [s for s in remaining if s not in accepted and s not in failures]
                todo = []
                for source in candidates:
                    if self.api:
                        reason = dict(self.journal.rows["rejected"].get(keys[source], ())).get(stage)
                        row = (reason,) if reason else None
                    else:
                        row = db.execute("SELECT reason FROM rejected WHERE key=? AND stage=?",
                                         (keys[source], stage)).fetchone()
                    if extra:
                        if (stage!="drafts" or row!=("marker_mismatch",) or len(sources)!=1
                                or keys[source]!=self.journal.grant["quality"]["key"]):
                            raise ValueError("Unexpected quality recovery target")
                        todo.append(source)
                    elif row:
                        failures[source] = row[0]
                        self.counts["terminal_cache_hits"] += 1
                    else:
                        todo.append(source)

                # Only promote a clean first-pass draft after the same hard checks
                # as reviewed output. Mark its origin separately in the sealed ledger.
                if focused and stage=="reviewed" and self.journal:
                    for source in list(todo):
                        key=keys[source]
                        first=next((r for r in self.journal.entries if r["stage"]=="drafts"
                                    and r["state"]=="provider_completed" and key in r["keys"]
                                    and key not in r.get("rejected_keys",[])),None)
                        target=drafts[source]
                        if (not first or self.policy.term_findings(source,target)
                                or self.policy.identifier_differences(source,target)
                                or residual_english(self.policy,source,target)):
                            continue
                        validate(source,target)
                        self.policy.validate_reviewed_terms(source,target)
                        first.setdefault("automatic_keys",[]).append(key)
                        self.journal.flush_attempts()
                        with db:
                            db.execute("INSERT INTO reviewed VALUES (?,?)",(key,target))
                        self.journal.candidate("reviewed",key,target)
                        self.counts["basic_validated"]+=1
                        reviewed[source]=target
                        todo.remove(source)

                def check_batch(items, feedback=None):
                    protected, outputs = self.call(items, context, stage,
                                                   [drafts[s] for s in items] if stage == "reviewed" else None,
                                                   feedback)
                    if self.api and not feedback:
                        self.journal.primary = (protected,outputs)
                    errors = {}
                    for source, protection, output in zip(items, protected, outputs, strict=True):
                        if output is None:
                            continue  # A format gap is neither a candidate nor a quality rejection.
                        result = evaluate_candidate(self.policy,protection,output,stage,drafts.get(source),self.api,
                                                    self.api and bool(self.journal.entries[-1].get("protocol_mode")),
                                                    getattr(self.backend,"config",None) if self.api else None)
                        target,layout_changes = result["target"],result["changes"]
                        original_target,notes = result["original"],result["notes"]
                        differences = result["differences"]
                        if result["error"]:
                            self.counts["validation_failures"] += 1
                            errors[source] = result["error"]
                            code = result["error"]["reason"]
                            detail = {"stage": stage, "source": source, "key": keys[source],
                                      "validation_error": code, "repair": bool(feedback)}
                            if "keep" in errors[source]:
                                detail["keep"] = errors[source]["keep"]
                            if notes:
                                detail['layout_notes'] = sorted(notes)
                            if differences:
                                detail.update(candidate_before_normalization=original_target,identifier_differences=differences)
                            if feedback:
                                detail.update(candidate=target if target is not None else output,
                                              protected_values=list(protection.values.values()),
                                              identifier_differences=differences)
                            self.record(detail)
                            if code in ("identifier_mismatch", "document_term_review"):
                                diag = {
                                    "stage": stage, "repair": bool(feedback), "key": keys[source],
                                    "reason": code, "source": source,
                                    "candidate": target if target is not None else output,
                                    "identifier_differences": differences,
                                }
                                if code == "document_term_review":
                                    diag["document_terms"] = errors[source].get("document_terms", [])
                                spacing_used = getattr(self.policy, "wire_spacing", {}).get(source)
                                if spacing_used:
                                    diag["wire_spacing_applied"] = spacing_used
                                with self.audit.with_name("identifier-rejections.jsonl").open("a", encoding="utf-8") as log:
                                    log.write(json.dumps(diag, ensure_ascii=False) + "\n")
                            if feedback and not extra and not overlay:
                                with db:
                                    db.execute(("INSERT" if self.api else "INSERT OR REPLACE")+" INTO rejected VALUES (?,?,?)",
                                               (keys[source], stage, code))
                            if self.journal:
                                saved = [(stage,code)] if overlay and feedback else db.execute("SELECT stage,reason FROM rejected WHERE key=?",
                                                   (keys[source],)).fetchall() if feedback and not extra else None
                                self.journal.candidate("rejected",keys[source],
                                                       sorted(map(list,saved)) if saved else None,rejected=True)
                            continue
                        if not overlay:
                            with db:
                                insert = "INSERT" if self.api else "INSERT OR REPLACE"
                                db.execute(f"{insert} INTO {stage} VALUES (?,?)", (keys[source], target))
                        if self.journal:
                            self.journal.candidate(stage,keys[source],target)
                        if (self.api and getattr(self.journal,"flexible",False) and stage=="reviewed"
                                and re.search(r"[\u3400-\u9fff]",target) and re.search(r"\b[a-z]{4,}\b",target)):
                            notes.add("possible_english_residue")
                        if self.api and getattr(self.journal,"flexible",False) and stage=="reviewed":
                            if any(not f["blocking"] for f in self.policy.term_findings(source,target)):
                                notes.add("term_suggestion")
                        if layout_changes or notes:
                            with self.audit.with_name('candidate-layout-normalizations.jsonl').open('a',encoding='utf-8') as log:
                                log.write(json.dumps({'stage':stage,'key':keys[source],'rules':layout_changes,
                                                      'notes':sorted(notes),'source':source,'before':original_target,
                                                      'after':target},ensure_ascii=False)+'\n')
                        self.counts[stage + "_saved"] += 1
                        accepted[source] = target
                    return errors

                if todo and self.api and getattr(self.journal,"flexible",False):
                    from api_backend import chunks
                    if getattr(self.journal,"unit_mode",False):
                        def independent(part,retry):
                            bad = check_batch(part)
                            current = self.journal.entries[-1]
                            gaps = [s for s in part if keys[s] in current.get("missing_keys",())]
                            for s,error in bad.items():
                                refused = check_batch([s],[error])
                                if refused or self.journal.entries[-1].get("missing_keys"):
                                    failures[s] = refused[s]["reason"] if refused else "format_gap"
                            if retry:
                                for group in chunks(gaps,(len(part)+1)//2):
                                    independent(group,False)
                            else:
                                failures.update((s,"format_gap") for s in gaps)
                        independent(todo,True)
                        continue

                    def submit(part,feedback=None):
                        bad = check_batch(part,feedback)
                        missing = self.journal.entries[-1].get("missing_keys",())
                        if bad and not feedback:
                            bad = check_batch(list(bad),list(bad.values()))
                            feedback = True
                        if bad:
                            failures.update((s,d["reason"]) for s,d in bad.items())
                        if feedback and self.journal.entries[-1].get("missing_keys"):
                            raise AdapterError("protocol","Repair incomplete; separate approval required")
                        return [s for s in part if keys[s] in missing]

                    prior = None if self.journal.entries else getattr(self.journal,"resume_feedback",None)
                    gaps = submit(todo,prior)
                    if failures:
                        break
                    for part in chunks(gaps,(len(todo)+1)//2):
                        if submit(part):
                            raise AdapterError("protocol","Format retry exhausted; retained valid candidates")
                        if failures:
                            break
                    if failures:
                        break
                    continue
                if extra:
                    from api_quality import feedback as extra_feedback
                    source, = todo
                    bad = check_batch(todo,extra_feedback(self.policy,source))
                    failures.update((s,detail["reason"]) for s,detail in bad.items())
                    break
                if todo and not self.api and hasattr(self,"repair_feedback") and (
                        feedback:=self.repair_feedback(todo,context,stage)):
                    bad = check_batch(todo,feedback)
                    failures.update((s,detail["reason"]) for s,detail in bad.items())
                elif todo and self.api and not self.journal.entries and hasattr(self.journal,"resume_feedback"):
                    bad = check_batch(todo,self.journal.resume_feedback)
                    failures.update((s,detail["reason"]) for s,detail in bad.items())
                elif todo:
                    bad = check_batch(todo)
                    if self.api and self.journal.plan.get("first_sample"):
                        failures.update((s, detail["reason"]) for s, detail in bad.items())
                        if bad or not self.journal.entries[-1].get("usage"):
                            break
                    elif bad:
                        still_bad = check_batch(list(bad), list(bad.values()))
                        failures.update((s, detail["reason"]) for s, detail in still_bad.items())
                if failures and self.api and getattr(self.journal,"paid_resume",False):
                    break
        return reviewed, failures


@dataclass
class Service:
    audit: Path
    bibliography: str
    config: Config = field(default_factory=lambda: Config(model_alias="paperbridge-lite"))
    supplied: dict | None = None
    collect: bool = False
    counts: Counter = field(default_factory=Counter)
    lock: threading.Lock = field(default_factory=threading.Lock)
    observed: dict = field(default_factory=dict)
    occurrences: Counter = field(default_factory=Counter)

    formula_pairs: frozenset = frozenset()
    formula_policy: str = FORMULA_POLICY

    def increment(self, name):
        with self.lock:
            self.counts[name] += 1

    def snapshot(self):
        with self.lock:
            return dict(self.counts)

    def complete(self, body):
        # Ignore optional sampling/result-budget fields emitted by the pinned
        # upstream client. They cannot select a backend or destination.
        body = {k: v for k, v in body.items()
                if k not in {"max_tokens", "max_completion_tokens", "top_p", "extra_body"}}
        request = TranslationRequest.parse(body, self.config)
        targets = [None] * len(request.texts)
        pending = []
        kept = []
        for i, text in enumerate(request.texts):
            key = normalized(re.sub(r"\{v\d+\}", "", text))
            if (key == "references" or (request.mode == "pdf2zh_paragraph" and text == "Hello")
                    or (len(key) >= 18 and key in self.bibliography)):
                targets[i] = text
                kept.append(i)
            else:
                pending.append(i)
        if self.collect:
            result = [request.texts[i] for i in pending]
        elif self.supplied is not None:
            missing = [request.texts[i] for i in pending if request.texts[i] not in self.supplied]
            if missing:
                with self.lock, self.audit.open("a", encoding="utf-8") as log:
                    log.write(json.dumps({"unexpected": missing}, ensure_ascii=False) + "\n")
                raise AdapterError("uncertified_input", "Unexpected translation input during PDF production", 422)
            result = [self.supplied[request.texts[i]] for i in pending]
        else:
            result = [deterministic(request.texts[i]) for i in pending]
        for i, target in zip(pending, result, strict=True):
            targets[i] = target
        for source, target in zip(request.texts, targets, strict=True):
            validate(source, target,formula=(source,target) in self.formula_pairs and self.formula_policy)
        with self.lock:
            for i in pending:
                self.observed.setdefault(request.texts[i], None)
                if self.collect:
                    self.occurrences[request.texts[i]] += 1
            self.counts[request.mode] += 1
            self.counts["units"] += len(targets)
            self.counts["bibliography_passthrough"] += len(kept)
            with self.audit.open("a", encoding="utf-8") as log:
                log.write(json.dumps({"mode": request.mode, "ids": request.ids,
                                      "input": request.texts, "output": targets,
                                      "protected_indices": kept}, ensure_ascii=False) + "\n")
        return {"id": "chatcmpl-" + secrets.token_hex(8), "object": "chat.completion",
                "created": 0, "model": self.config.model_alias,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": request.render(targets)},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
