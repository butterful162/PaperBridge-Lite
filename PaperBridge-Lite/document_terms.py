"""Deterministic document terminology from already approved collection text."""
from collections import defaultdict
import re

from translation_quality import term_pattern


SCHEMA = 1
REVISION = 'document-terms-5'
SUPPORTED_REVISIONS = ('document-terms-4', 'document-terms-5')
MAX_INFERRED = 64
JOIN = '{paperbridge_join}'
RULES = (
    ('channel attention mechanism', ('channel attention mechanisms',), '通道注意力机制', ()),
    ('attention mechanism', ('attention mechanisms',), '注意力机制', ()),
    ('feature map', ('feature maps',), '特征图', ('特征映射',)),
    ('positive sample', ('positive samples',), '正样本', ()),
    ('dry chamber', ('dry chambers',), '干燥室', ('干燥舱','干燥试验箱','干燥箱')),
    ('speckle noise', ('speckle-noise',), '相干斑噪声', ('斑点噪声','散斑噪声')),
)
PATTERNS = tuple(term_pattern([source,*aliases]) for source,aliases,_,_ in RULES)
DEFINITION = re.compile(r'(?<![A-Za-z])((?:[A-Za-z][a-z]{1,30}[ -]){1,7}[A-Za-z][a-z]{1,30})'
                        r'\s*\(([A-Z][A-Z0-9]{1,9})\)')
METHOD = re.compile(r'(?<![A-Za-z0-9_-])[A-Z][A-Z0-9]{1,8}-(?:[A-Z][A-Za-z]{0,6}Net|[A-Z][A-Z0-9]{1,8})'
                    r'(?![A-Za-z0-9_-])')


SOURCE_HYPHEN_SPACE = re.compile(r'(?<=[A-Z0-9])-[ \t]+(?=[A-Z]|v[0-9])')
LINE_WRAP_HYPHEN = re.compile(r'(?<=[A-Za-z])-[ \t]+(?=[a-z]{2,})')
PLACEHOLDER_RE = re.compile(r'\{v\d+\}')
STOPWORDS = frozenset({'a', 'an', 'the', 'of', 'and', 'for', 'to'})
SUBSEQ_STOPWORDS = STOPWORDS | frozenset({'in', 'on', 'with', 'by', 'from'})
ZH_LEAD_PREFIX = re.compile(
    r'^(?:本研究|本文|我们|作者|该|其|此|并|再|先|又|还|也|仅|进一步|最终|随后|最后|具体而言|'
    r'以及|和|与|及|由|经|通过|借助|采用|利用|使用|应用|设计|引入|构建|提出|包含|包括|'
    r'称为|名为|即|为|在|对|将|把|基于|结合|用于|面向|作为|一种|一个|第一个|第二个|'
    r'所提出的|提出的|共享的?|简单的?|通用的?|标准的?|改进的?|新型的?|新的?|原始的?)[了着过的]?'
)
ZH_CLAUSE_VERB = re.compile(r'(?:通过|借助|采用|利用|使用|应用|设计|引入|构建|提出|名为|称为)[了着过的]?')
ZH_CJK_RE = re.compile(r'[\u4e00-\u9fff]')


def identifier_pattern(terms):
    # Release names and longer hyphenated identifiers are distinct names.
    alternatives = '|'.join(map(re.escape,sorted(terms,key=lambda term:(-len(term),term))))
    return re.compile(rf'(?<![A-Za-z0-9_-])(?:{alternatives})(?![A-Za-z0-9_]|-[A-Za-z0-9])')


def glossary_matches(text):
    matches = sorted((m.start(),-m.end(),i) for i,pattern in enumerate(PATTERNS) for m in pattern.finditer(text))
    end = 0
    for start,negative_end,index in matches:
        if start>=end:
            end = -negative_end
            yield index,start,end


def canonical_definition(text):
    return ' '.join(re.split(r'[ -]+', text)).casefold()


def dehyphenate_definition_text(text):
    return LINE_WRAP_HYPHEN.sub('', text)


def abbreviation(text, short, *, allow_extended=True):
    # 1. Exact suffix match splitting on space and hyphen (preserves historical behavior).
    words = [part for part in re.split(r'[ -]+', text) if part.casefold() not in STOPWORDS]
    if len(words) >= len(short):
        start = words[-len(short):]
        if ''.join(w[0].upper() for w in start) == short:
            return ' '.join(start)
    if not allow_extended:
        return None
    # 2. Exact suffix match keeping hyphenated compounds as single words (e.g., Hue-enhancement -> H).
    spaced = [part for part in text.split() if part.casefold() not in STOPWORDS]
    if len(spaced) >= len(short):
        start = spaced[-len(short):]
        if ''.join(w[0].upper() for w in start) == short:
            return ' '.join(re.split(r'[ -]+', ' '.join(start)))
    # 3. Anchored subsequence match over trailing Title-Case noun phrases for academic
    #    initialisms that omit 1-2 interior words (e.g., Visual Cortex Hue Enhancement Module -> VCHM).
    if len(short) >= 3:
        raw_tokens = text.split()
        phrase = []
        for tok in reversed(raw_tokens):
            if tok and tok[0].isupper():
                phrase.append(tok)
            elif tok.casefold() in SUBSEQ_STOPWORDS and phrase:
                phrase.append(tok)
            else:
                break
        phrase.reverse()
        while phrase and phrase[0].casefold() in SUBSEQ_STOPWORDS:
            phrase.pop(0)
        content = [tok for tok in phrase if tok.casefold() not in SUBSEQ_STOPWORDS]
        if len(content) > len(short) and content[-1][0].upper() == short[-1]:
            max_skip = 1 if len(short) == 3 else min(2, len(short) // 2)
            for extra in range(1, max_skip + 1):
                win_len = len(short) + extra
                if len(content) < win_len:
                    break
                window = content[-win_len:]
                if window[0][0].upper() != short[0]:
                    continue
                pos = 0
                interior = short[1:-1]
                for tok in window[1:-1]:
                    if pos < len(interior) and tok[0].upper() == interior[pos]:
                        pos += 1
                if pos == len(interior):
                    return ' '.join(re.split(r'[ -]+', ' '.join(window)))
    return None


def build(logical, source_sha256, protected, *, revision=REVISION):
    if revision not in SUPPORTED_REVISIONS:
        raise ValueError(f'Unsupported document terminology revision: {revision}')
    legacy_v4 = revision == 'document-terms-4'
    # General protected objects are barriers. A source-bound split may carry a
    # phrase across slots, and is tracked explicitly for human review.
    def clean(text):
        return ' '.join(protected.sub(lambda match: ' ' if match[0].isspace() else ' | ',text).split())

    slots = [[clean(part) for part in source.split(JOIN)] for source in logical]
    plain = [' '.join(' '.join(parts).split()) for parts in slots]
    known = defaultdict(dict)
    counts = defaultdict(lambda: defaultdict(int))
    crossing = defaultdict(list)
    definitions = defaultdict(set)
    inferred = set()
    for unit,text in enumerate(plain):
        matches = list(glossary_matches(text))
        located = {index for index,_,_ in matches}
        for index,start,end in matches:
            known[index].setdefault(unit,text[max(0,start-40):end+40])
            counts[index][unit] += 1
        if len(slots[unit]) > 1:
            for index in sorted(located):
                separate = sum(match[0]==index for part in slots[unit] for match in glossary_matches(part))
                if separate != counts[index][unit]:
                    crossing[index].append(unit)
        def_source = text if legacy_v4 else dehyphenate_definition_text(text)
        for match in DEFINITION.finditer(def_source):
            full = abbreviation(*match.groups(), allow_extended=not legacy_v4)
            if full:
                definitions[match[2]].add(full.casefold() if legacy_v4 else canonical_definition(full))
        inferred.update(METHOD.findall(SOURCE_HYPHEN_SPACE.sub('-',text)))

    entries = []
    for index,(source,aliases,target,alternatives) in enumerate(RULES):
        matches = known[index]
        if not matches:
            continue
        # A surface match cannot prove which sense or referent was intended.
        entries.append({'source':source,'aliases':list(aliases),'target':target,'alternatives':list(alternatives),
                        'origin':'reviewed_phrase','mode':'recommend','units':list(matches),'strict_units':[],
                        'counts':[counts[index][unit] for unit in matches],'cross_slot_units':crossing[index],
                        'context':list(matches.values())[:2]})

    # Detect only explicit initialisms and structured names. Preserve the spelling;
    # conflicting expansions do not assign a guessed Chinese meaning.
    tokens = sorted(set(definitions)|inferred)[:MAX_INFERRED]
    if tokens:
        pattern = identifier_pattern(tokens)
        occurrences = defaultdict(set)
        for unit,text in enumerate(plain):
            for match in pattern.finditer(SOURCE_HYPHEN_SPACE.sub('-',text)):
                occurrences[match[0]].add(unit)
        for token in tokens:
            units = sorted(occurrences[token])
            if not units:
                continue
            full_forms = sorted(definitions[token]) if token in definitions else []
            entries.append({'source':token,'target':token,'origin':'explicit_initialism' if full_forms else 'structured_name',
                            'units':units,'strict_units':units if len(units)>1 and len(full_forms)<=1 else [],
                            'definitions':full_forms,'ambiguous':len(full_forms)>1,'mode':'preserve'})
    return {'schema':SCHEMA,'revision':revision,'source_sha256':source_sha256,'entries':entries}


def source_bound(logical, source_sha256, protected, pdf, pages, *, tracked_patterns=(), embedded_pattern=None,
                 revision=REVISION):
    record = build(logical, source_sha256, protected, revision=revision)
    from candidate_layout import (apply_wire_spacing, has_glued_identifier_candidate,
                                  wire_identifier_bindings, wire_spacing_bindings)

    need_wire_ids = any('{v' in text for text in logical)
    doc_preserve = [entry['source'] for entry in record['entries'] if entry.get('mode') == 'preserve']
    all_tracked = list(tracked_patterns)
    embed_parts = []
    if embedded_pattern is not None:
        embed_parts.append(embedded_pattern.pattern)
    if doc_preserve:
        all_tracked.append(('document_terms', identifier_pattern(doc_preserve)))
        embed_parts.append('|'.join(map(re.escape, sorted(doc_preserve, key=lambda t: (-len(t), t)))))
    combined_embed = re.compile('(?:' + '|'.join(embed_parts) + ')') if (all_tracked and embed_parts) else None
    need_wire_spacing = bool(combined_embed is not None
                             and has_glued_identifier_candidate(logical, protected, combined_embed))
    if not need_wire_ids and not need_wire_spacing:
        return record

    from pymupdf import open as open_pdf

    selected = [int(number) - 1 for number in pages.split(',')]
    with open_pdf(pdf) as document:
        native = ({index: [line for block in document[index].get_text('blocks') if block[6] == 0
                           for line in (*block[4].splitlines(), block[4])] for index in selected}
                  if need_wire_ids else {})
        page_words = ({index + 1: document[index].get_text('words') for index in selected}
                      if need_wire_spacing else {})

    if need_wire_ids:
        review = []
        bindings = wire_identifier_bindings(logical, native, review=review)
        if bindings:
            record['wire_identifiers'] = bindings
        if review:
            record['wire_identifier_review'] = sorted(set(review))

    if need_wire_spacing:
        spacing_review = []
        spacing = wire_spacing_bindings(
            logical, page_words, protected, all_tracked, combined_embed, review=spacing_review
        )
        if spacing:
            # Ensure document preserve terms also cover units whose identifiers were previously glued.
            spaced_logical = [
                apply_wire_spacing(text, spacing.get(text), protected) if text in spacing else text
                for text in logical
            ]
            refreshed = build(spaced_logical, source_sha256, protected, revision=revision)
            record['entries'] = refreshed['entries']
            record['wire_spacing'] = spacing
        if spacing_review:
            record['wire_spacing_review'] = sorted(set(spacing_review))
    return record


def _strip_zh_lead(phrase):
    cleaned = phrase.strip()
    matches = list(ZH_CLAUSE_VERB.finditer(cleaned))
    if matches:
        tail = cleaned[matches[-1].end():].strip()
        if len(ZH_CJK_RE.findall(tail)) >= 2:
            cleaned = tail
    while True:
        match = ZH_LEAD_PREFIX.match(cleaned)
        if not match:
            break
        candidate = cleaned[match.end():].strip()
        if len(ZH_CJK_RE.findall(candidate)) < 2:
            break
        cleaned = candidate
    if '的' in cleaned:
        tail = cleaned.rsplit('的', 1)[1].strip()
        if len(ZH_CJK_RE.findall(tail)) >= 2:
            cleaned = tail
    return cleaned


def _common_prefix_len(a, b):
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[idx] == b[idx]:
        idx += 1
    return idx


def _common_suffix_len(a, b):
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[len(a) - 1 - idx] == b[len(b) - 1 - idx]:
        idx += 1
    return idx


def _definition_source_modifier(src_clean, def_pattern, *, span=None):
    """Return the immediate preceding semantic English modifier before a definition (incl. 2D/3D)."""
    if span is not None:
        match = def_pattern.search(src_clean, span[0], span[1]) or def_pattern.search(src_clean)
    else:
        match = def_pattern.search(src_clean)
    if not match:
        return ''
    before = src_clean[:match.start()].rstrip()
    word_match = re.search(r'([A-Za-z0-9][A-Za-z0-9./-]{0,24})$', before)
    if not word_match:
        return ''
    word = word_match.group(1).strip('./-').casefold()
    if not word or not any(ch.isalnum() for ch in word):
        return ''
    if word in SUBSEQ_STOPWORDS or word in {'this', 'that', 'these', 'those', 'our', 'their', 'its', 'via',
                                             'using', 'through', 'propose', 'proposes', 'design', 'designs',
                                             'introduce', 'introduces', 'employ', 'employs', 'construct',
                                             'constructing', 'called', 'termed', 'named', 'new', 'novel',
                                             'proposed', 'second', 'first', 'generic', 'simple', 'shared',
                                             'based'}:
        return ''
    return word


def _shares_cjk_bigram(a, b):
    ca = ''.join(ZH_CJK_RE.findall(a))
    cb = ''.join(ZH_CJK_RE.findall(b))
    if len(ca) < 2 or len(cb) < 2:
        return False
    grams = {ca[i:i + 2] for i in range(len(ca) - 1)}
    return any(cb[i:i + 2] in grams for i in range(len(cb) - 1))


def _classify_concept_pair(a, b, mod_a, mod_b):
    """Classify two Chinese renderings of the same unambiguous concept definition.

    Returns:
      - ``None``: consistent (identical, suffix extension, or distinct source modifiers
        translated as non-overlapping leading prefixes before a shared concept suffix).
      - ``'advisory'``: semantically ambiguous modifier difference warranting manual review.
      - ``'blocking'``: confirmed competing translations of the same concept.
    """
    if a == b or a.endswith(b) or b.endswith(a):
        return None
    pref = _common_prefix_len(a, b)
    suff = _common_suffix_len(a, b)
    if mod_a and mod_b and mod_a != mod_b and suff >= 2:
        pa, pb = a[:-suff], b[:-suff]
        if pref == 0 and not _shares_cjk_bigram(pa, pb):
            return None
        return 'advisory'
    return 'blocking'


def _concept_variants_conflict(a, b, mod_a, mod_b):
    """Return True iff two renderings are confirmed blocking competing translations."""
    return _classify_concept_pair(a, b, mod_a, mod_b) == 'blocking'


def _find_standalone_variant(target, observed_phrases):
    """Locate a standalone concept translation (without parenthetical acronym) in a full-name unit."""
    compact = re.sub(r'\s+', '', target.replace(JOIN, ' '))
    for phrase in sorted(observed_phrases, key=len, reverse=True):
        if phrase in compact:
            return phrase
    # Check for an interior/head near-variant matching an observed rendering's frame.
    clauses = [part.strip() for part in re.split(r'[，。、；：！？（）()《》“”"\'‘’\s]+', compact) if part.strip()]
    for phrase in sorted(observed_phrases, key=len, reverse=True):
        if len(phrase) < 4:
            continue
        for clause in clauses:
            trimmed = _strip_zh_lead(clause)
            if not trimmed or len(ZH_CJK_RE.findall(trimmed)) < 2:
                continue
            if abs(len(trimmed) - len(phrase)) <= 2:
                pref = _common_prefix_len(trimmed, phrase)
                suff = _common_suffix_len(trimmed, phrase)
                if (pref >= 2 and suff >= 2) or (pref >= 3 and pref >= 0.6 * min(len(trimmed), len(phrase))):
                    return trimmed
    return None


class DocumentTerms:
    def __init__(self, record, logical):
        self.entries = list(record['entries'])
        self.by_source = defaultdict(list)
        self.wire_spacing = record.get('wire_spacing', {})
        for entry in self.entries:
            strict = set(entry['strict_units'])
            crossing = set(entry.get('cross_slot_units', ()))
            for position, unit in enumerate(entry['units']):
                count = entry['counts'][position] if entry['mode'] == 'recommend' else None
                self.by_source[logical[unit]].append((entry, unit in strict, count, unit in crossing))

    def recommendations(self, sources):
        seen = {}
        for unit,source in enumerate(sources):
            for term,strict,_,_ in self.by_source.get(source,()):
                label = term['source']
                if label not in seen:
                    item = {k:term[k] for k in ('source','target','aliases','mode') if k in term}
                    item['document_constraint'] = False
                    item['source_units'] = []
                    item['constraint_units'] = []
                    seen[label] = item
                seen[label]['document_constraint'] |= strict
                seen[label]['source_units'].append(unit)
                if strict:
                    seen[label]['constraint_units'].append(unit)
        return list(seen.values())

    def findings(self, source, target, *, comparison_source=None):
        compact = re.sub(r'\s+','',target.replace(JOIN,' '))
        source_view = comparison_source if comparison_source is not None else source
        result = []
        for term,strict,count,crossing in self.by_source.get(source,()):
            name = term['source']
            if term['mode']=='preserve':
                pattern = identifier_pattern([term['source']])
                if term['ambiguous']:
                    result.append({'term':name,'code':'ambiguous_expansion','blocking':False})
                elif strict and not pattern.search(target):
                    result.append({'term':name,'code':'identifier_changed','blocking':True})
                elif strict and len(pattern.findall(SOURCE_HYPHEN_SPACE.sub('-',source_view)))!=len(pattern.findall(target)):
                    result.append({'term':name,'code':'identifier_count_differs','blocking':False})
                continue
            forms = (term['target'],*term['alternatives'])
            variants = defaultdict(int)
            for match in re.finditer('|'.join(map(re.escape,sorted(forms,key=len,reverse=True))),compact):
                variants[match[0]] += 1
            note = {'term':name,'blocking':False,'variants':dict(variants),'source_occurrences':count}
            if crossing:
                result.append({**note,'code':'cross_slot_term'})
            if len(variants)>1:
                result.append({**note,'code':'possible_mixed_usage'})
            if not variants:
                result.append({**note,'code':'unverified_expression'})
            elif term['target'] not in variants:
                result.append({**note,'code':'advisory_variant'})
            if variants and count!=sum(variants.values()):
                result.append({**note,'code':'term_count_differs'})
        return result

    def cross_unit_findings(self, logical, translations):
        """Audit cross-unit Chinese translation consistency for unambiguous defined concepts."""
        findings = []
        clean_sources = [
            dehyphenate_definition_text(' '.join(PLACEHOLDER_RE.sub(' | ', src.replace(JOIN, ' ')).split()))
            for src in logical
        ]
        for entry in self.entries:
            if (entry.get('origin') != 'explicit_initialism'
                    or entry.get('mode') != 'preserve'
                    or entry.get('ambiguous')
                    or len(entry.get('definitions', ())) != 1
                    or len(entry.get('units', ())) < 2):
                continue
            acronym = entry['source']
            canonical_def = entry['definitions'][0]
            def_words = canonical_def.split()
            if len(def_words) < 2:
                continue
            def_pat = re.compile(
                r'(?<![A-Za-z])' + r'[ -]+'.join(map(re.escape, def_words)) + r'(?![A-Za-z])',
                re.IGNORECASE,
            )
            acr_zh_pat = re.compile(
                rf'([\u4e00-\u9fffA-Za-z0-9·-]{{2,28}})\s*[（(]\s*{re.escape(acronym)}\s*[）)]'
            )

            # 1. Collect Chinese renderings only from units whose source defines this acronym.
            observations = []  # list of (unit, cleaned_phrase, source_modifier)
            recorded_units = set()
            for unit in entry['units']:
                source = logical[unit]
                target = translations.get(source)
                if not isinstance(target, str) or not target.strip():
                    continue
                src_clean = clean_sources[unit]
                def_match = next(
                    (
                        m for m in DEFINITION.finditer(src_clean)
                        if m.group(2) == acronym and canonical_definition(abbreviation(*m.groups()) or '') == canonical_def
                    ),
                    None,
                )
                if def_match is None:
                    continue
                target_clean = PLACEHOLDER_RE.sub(' ', target.replace(JOIN, ' '))
                mod = _definition_source_modifier(src_clean, def_pat, span=(def_match.start(), def_match.end()))
                for m in acr_zh_pat.finditer(target_clean):
                    phrase = _strip_zh_lead(m.group(1))
                    if len(ZH_CJK_RE.findall(phrase)) >= 2:
                        observations.append((unit, phrase, mod))
                        recorded_units.add(unit)

            if not observations:
                continue

            # 2. Check standalone full-definition units (without parenthetical acronym).
            observed_set = {phrase for _, phrase, _ in observations}
            for unit, source in enumerate(logical):
                if unit in recorded_units:
                    continue
                target = translations.get(source)
                if not isinstance(target, str) or not target.strip():
                    continue
                src_clean = clean_sources[unit]
                if not def_pat.search(src_clean):
                    continue
                matched = _find_standalone_variant(target, observed_set)
                if matched:
                    mod = _definition_source_modifier(src_clean, def_pat)
                    observations.append((unit, matched, mod))
                    recorded_units.add(unit)

            if len(recorded_units) < 2:
                continue

            # 3. Collapse valid contextual suffix extensions (e.g., 特征融合模块 <- 颜色与边缘特征融合模块).
            unique_phrases = sorted({phrase for _, phrase, _ in observations}, key=lambda p: (len(p), p))
            if len(unique_phrases) < 2:
                continue
            roots = []
            phrase_to_root = {}
            for phrase in unique_phrases:
                matched_root = next((r for r in roots if phrase.endswith(r)), None)
                if matched_root is None:
                    roots.append(phrase)
                    phrase_to_root[phrase] = phrase
                else:
                    phrase_to_root[phrase] = matched_root
            if len(roots) < 2:
                continue

            # Map each root to representative source modifiers and units.
            root_units = defaultdict(list)
            root_mods = defaultdict(set)
            for unit, phrase, mod in observations:
                root = phrase_to_root[phrase]
                if unit not in root_units[root]:
                    root_units[root].append(unit)
                root_mods[root].add(mod)

            # Classify root pairs into confirmed blocking conflicts vs ambiguous modifier notes.
            blocking_roots = set()
            advisory_roots = set()
            for i, ra in enumerate(roots):
                for rb in roots[i + 1:]:
                    mods_a = root_mods[ra]
                    mods_b = root_mods[rb]
                    mods_a_ne = mods_a - {''}
                    mods_b_ne = mods_b - {''}
                    disjoint_nonempty = (
                        bool(mods_a_ne)
                        and bool(mods_b_ne)
                        and '' not in mods_a
                        and '' not in mods_b
                        and not (mods_a_ne & mods_b_ne)
                    )
                    mod_a = next(iter(sorted(mods_a_ne))) if disjoint_nonempty else ''
                    mod_b = next(iter(sorted(mods_b_ne))) if disjoint_nonempty else ''
                    verdict = _classify_concept_pair(ra, rb, mod_a, mod_b)
                    if verdict == 'blocking':
                        blocking_roots.add(ra)
                        blocking_roots.add(rb)
                    elif verdict == 'advisory':
                        advisory_roots.add(ra)
                        advisory_roots.add(rb)

            if blocking_roots:
                variants = {root: sorted(root_units[root]) for root in sorted(blocking_roots)}
                for root in sorted(blocking_roots):
                    for unit in sorted(root_units[root]):
                        findings.append({
                            'unit': unit,
                            'term': acronym,
                            'code': 'inconsistent_concept_translation',
                            'blocking': True,
                            'definition': canonical_def,
                            'observed': root,
                            'variants': variants,
                        })
            elif advisory_roots:
                variants = {root: sorted(root_units[root]) for root in sorted(advisory_roots)}
                modifiers = {root: sorted(root_mods[root]) for root in sorted(advisory_roots)}
                for root in sorted(advisory_roots):
                    for unit in sorted(root_units[root]):
                        findings.append({
                            'unit': unit,
                            'term': acronym,
                            'code': 'ambiguous_concept_modifier_variant',
                            'blocking': False,
                            'definition': canonical_def,
                            'observed': root,
                            'variants': variants,
                            'modifiers': modifiers,
                        })
        return findings
