"""Narrow, source-supported repairs applied before candidate persistence."""
from collections import Counter
import re

from translation_quality import term_pattern


CJK = r'\u3400-\u9fff'
IDENTIFIERS = ('IoU','COCO','mAP','AP','DETR','YOLOv5','YOLOv8','SFS-CNet','NWD-RKA')
JOINS = (
    ('withIoU','with IoU','IoU',r'\b(?i:compared)\s+with\s*IoU\b'),
    ('boxunderIoU','box under IoU','IoU',r'\b(?i:(?:gt\s+)?box)\s*under\s*IoU\b'),
    ('underIoU','under IoU','IoU',r'\b(?i:(?:gt\s+)?box)\s*under\s*IoU\b'),
    ('onCOCO','on COCO','COCO',r'\b(?i:evaluated|trained|tested|results|experiments|evaluation)\s+on\s*COCO\b'),
)
CITATION = re.compile(r'\[\d[\d\s,;–—-]*\]')
MIXED_COMMA = r'(?:[,，][ \t\u00a0]*，|，[ \t\u00a0]*,)'
QUOTES = {'“':'”','‘':'’','「':'」','『':'』','"':'"',"'":"'"}
QUOTE_TOKENS = re.compile(r'`+|[“”‘’「」『』"\']')
LITERAL_INTRO = re.compile(r'\b(?:literal(?:\s+(?:value|string|token))?|verbatim|exact\s+(?:flag|argument|parameter))\s*[:=]?\s*$',re.I)
PARAMETER = (r'(?<![\w-])--[a-zA-Z][\w-]*'
             r'''(?:=(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s<>"'、，。；！？）」』】]+))?''')
DOI = r'(?<!\w)10\.\d{4,9}/[^\s<>。，、；！？）》」』】]+'
PARAMETER_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
OPTION_IN_PROSE = re.compile(r'\b(?:set|use|pass|run|specify|configure)\s',re.I)
OPTION_SEPARATOR = re.compile(r'\s+(?:--[A-Za-z]|(?:then|and|before|after)\s)',re.I)

# Size syntax must be locally supported by prose, or be a standalone “by” size.
# Bare multiplication and the contents of existing formula and code carriers
# do not gain interchangeable operators.
SIZE_UNIT = r'(?:(?:(?:pixels?|px|mm|cm|km|nm|[µμu]m|m|inches|inch|ft)(?![A-Za-z0-9_]))|像素|毫米|厘米|千米|纳米|微米|米|英寸|英尺)'
AXIS_NUMBER = r'(?:[+\-−][ \t]*)?(?:[0-9]+(?:[.,][0-9]+)?|[.,][0-9]+)(?:e[+\-−]?[0-9]+)?'
MEASURE = rf'{AXIS_NUMBER}(?:[ \t]*{SIZE_UNIT})?'
AXIS = rf'(?:{MEASURE}|[A-Za-z](?:[0-9]+|_[A-Za-z0-9]+)?)'
NAMED_AXIS = rf'(?:{MEASURE}|[A-Za-z][A-Za-z0-9_]*)'
AXIS_SEPARATOR = r'(?:[ \t]*[×x乘][ \t]*|[ \t]+by[ \t]+|-by-)'
SIZE = re.compile(
    rf'(?<![\w.])(?:{AXIS}(?:{AXIS_SEPARATOR}{AXIS})+|{NAMED_AXIS}(?:[ \t]*[×乘][ \t]*{NAMED_AXIS})+)',
    re.I | re.ASCII,
)
SIZE_BEFORE = re.compile(
    r'(?:\b(?:size|dimensions?|resolution|shape)(?:[ \t]+(?:of|is|are|was|were))?'
    r'|\b(?:input|output)[ \t]+(?:is|was|remains)'
    r'|(?:尺寸|大小|分辨率|形状)(?:[ \t]*(?:仍为|保持|为|是|达到))?)[ \t:：]*$',
    re.I,
)
SIZE_AFTER = re.compile(
    r'^[ \t]*(?:(?:[-–][ \t]*)?(?:convolution(?:al)?[ \t]+(?:layers?|kernels?)|kernels?|windows?|squares?|patch(?:es)?|'
    r'(?:feature[ \t]+)?maps?|matri(?:x|ces)|tensors?|images?|voxels?)\b'
    r'|(?:的[ \t]*)?(?:卷积[核层]|窗口|正方形|特征图|矩阵|张量|图像|体素))',
    re.I,
)
UNIT_NAMES = {
    'pixel':'px','pixels':'px','像素':'px','毫米':'mm','厘米':'cm','千米':'km',
    '纳米':'nm','微米':'um','µm':'um','μm':'um','米':'m','英寸':'inch',
    'inches':'inch','英尺':'ft',
}
INTEGER_AXES = re.compile(
    rf'[0-9]+(?:[ \t]*{SIZE_UNIT})?(?:{AXIS_SEPARATOR}[0-9]+(?:[ \t]*{SIZE_UNIT})?)+',
    re.I,
)
SIZE_AXIS = re.compile(rf'([0-9]+)(?:[ \t]*({SIZE_UNIT}))?', re.I)
STANDALONE_BY = re.compile(r'[ \t]+by[ \t]+|-by-', re.I)
AXIS_LEFT = re.compile(r'(?:[0-9][.,]|[×乘*/=+−^]|\bby\b|-by-|\b[0-9]+[ \t]*x)[ \t]*$',re.I)
# A spaced ASCII minus or one before a numeric/single-symbol operand is an
# operator. An attached prose compound such as "-pixel" can follow a size.
AXIS_RIGHT = re.compile(rf'(?:[A-Za-z0-9_]|[.,][0-9]|{AXIS_SEPARATOR}(?=[A-Za-z0-9.,+\-−])'
                        r'|[ \t]*[+−=*/^×÷<>≤≥]|[ \t]+-|-(?![A-Za-z]{2}))',
                        re.I)

# Narrow code naming conventions. Lowercase names outside code syntax
# require a recognized technical spelling or a local code role.
CODE_WORD = re.compile(
    r'(?<![A-Za-z0-9_./\\-])(?:[A-Z][A-Z0-9]{1,}(?:_[A-Z][A-Z0-9]{1,})+'
    r'|[a-z][a-z0-9]{1,}(?:_[a-z][a-z0-9]{1,})+)(?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9])'
)
WIRE_UNDERSCORE = re.compile(r'\{v[0-9]+\}')
CODE_CONTEXT = re.compile(
    r'\b(?:variables?|identifiers?|arguments?|parameters?|attributes?|functions?|methods?|'
    r'keys?|fields?|flags?|constants?|env(?:ironment)?[ \t]+(?:vars?|variables?))'
    r'(?:[ \t]+(?:named|called))?[ \t:\x22\x27]*$',
    re.I,
)
KNOWN_CODE_WORDS = frozenset({'feature_map','state_dict'})


def size_spans(text, protected, *, standalone=False):
    """Recognize maximal sizes and carry unsupported shapes as exact literals."""
    matches = list(SIZE.finditer(text))
    if not matches:
        return
    carriers = list(spans(text, protected))
    for match in matches:
        start,end = match.span()
        bare = not (text[:start].strip() or text[end:].strip())
        length = match[0]
        spatial = bool(SIZE_BEFORE.search(text[:start]) or SIZE_AFTER.match(text[end:]))
        lexical = bool(STANDALONE_BY.search(length))
        if not (spatial or (bare and (standalone or lexical or '×' in length))):
            continue
        if AXIS_LEFT.search(text[:start]) or AXIS_RIGHT.match(text[end:]):
            continue
        if any(left < end and right > start
               and (kind != 'protected' or left < start or right > end or
                    not re.fullmatch(r'[0-9×乘 \t-]+|[0-9]+-by-[0-9]+',text[left:right],re.I))
               for left,right,kind in carriers):
            continue
        if not INTEGER_AXES.fullmatch(length) or (bare and not (spatial or standalone or lexical)):
            yield start,end,length
            continue
        values = SIZE_AXIS.findall(length)
        suffix = values[-1][1]
        # A lone final unit applies to every axis. Mixed printed units stay
        # attached to the axes that actually carried them.
        shared = suffix if not any(unit for _,unit in values[:-1]) else ''
        yield start,end,tuple((value,UNIT_NAMES.get((unit or shared).lower(),(unit or shared).lower()))
                              for value,unit in values)


def dimension_spans(text, protected, *, standalone=False):
    yield from (item for item in size_spans(text,protected,standalone=standalone) if isinstance(item[2],tuple))


def code_words(text):
    for match in CODE_WORD.finditer(text):
        name = match[0]
        if (name.isupper() or name in KNOWN_CODE_WORDS or CODE_CONTEXT.search(text[:match.start()])
                or text[match.start()-1:match.start()] == '\x60'
                or text[match.end():match.end()+1] in ('(', '=')):
            yield match


def slot_alignment(line, fields):
    """Align full lines by literal fields; ambiguous field occurrences stay opaque."""
    left,right = fields[0],fields[-1]
    if not line.startswith(left) or not line.endswith(right) or len(line)<len(left)+len(right):
        return None
    rest = line[len(left):len(line)-len(right)]
    slots = []
    uncertain = False
    for field in fields[1:-1]:
        index = rest.find(field)
        if index<0:
            return None
        uncertain |= not field.strip() or rest.find(field,index+1)>=0
        slots.append(rest[:index])
        rest = rest[index+len(field):]
    return () if uncertain else (*slots,rest)


def wire_identifier_bindings(logical, native, *, review=None):
    """Compare compatible full lines, including competing formula renderings."""
    pages = native if isinstance(native,dict) else {1:native}
    native = {page:{' '.join(line.split()) for line in lines if line.strip()} for page,lines in pages.items()}
    bindings = {}
    for unit,source in enumerate(logical):
        if '{v' not in source:
            continue
        unmasked = WIRE_UNDERSCORE.sub('_',source)
        cursor = 0
        pieces = []
        for match in WIRE_UNDERSCORE.finditer(source):
            pieces.append((match.start()-cursor,match[0],len(pieces)))
            cursor += len(match[0])-1
        names = list(code_words(unmasked))
        if not names:
            continue
        fields = WIRE_UNDERSCORE.split(' '.join(source.split()))
        aligned = [(page,row) for page,lines in native.items() for line in lines
                   if (row:=slot_alignment(line,fields)) is not None]
        bound = []
        for match in names:
            start,end = match.span()
            slots = [(position,token,index) for position,token,index in pieces if start <= position < end]
            if not slots:
                continue
            positive = [page for page,row in aligned if row and all(row[index]=='_' for _,_,index in slots)]
            has_anchor = bool(re.search(r'[A-Za-z]{2,}',unmasked[:start]+unmasked[end:]))
            # The callback has no page number. Every compatible occurrence
            # must agree, and an isolated name cannot locate a multipage wire.
            if positive and len(positive)==len(aligned) and (has_anchor or len(pages)==1):
                positions = {position:token for position,token,_ in slots}
                bound.append(''.join(positions.get(i,unmasked[i]) for i in range(start,end)))
            elif review is not None and (positive or any(' '.join(unmasked.split()) in lines for lines in native.values())):
                review.append(unit)
        if bound:
            bindings[source] = list(dict.fromkeys(bound))
    return bindings


GLUED_TOKEN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._%+-]*[A-Za-z0-9]')
_LEAD_STRIP = '([{\'"“‘「『'
_TRAIL_STRIP = ')]}\'"”’」』.,;:!?'


def _norm_anchor_word(text):
    return re.sub(r'[^A-Za-z0-9]+', '', text).casefold()


def _extract_context_words(text, *, from_right):
    """Extract up to 3 clean context words adjacent to a glued token, stopping at formula slots."""
    raw_words = text.split()
    if from_right:
        raw_words = list(reversed(raw_words))
    selected = []
    for item in raw_words:
        if '{v' in item or '@@KEEP_' in item or '{paperbridge_join}' in item:
            break
        cleaned = _norm_anchor_word(item)
        if not cleaned:
            continue
        selected.append(cleaned)
        if len(selected) >= 3:
            break
    if from_right:
        selected.reverse()
    return selected


def _matches_left_anchor(block_words, start_idx, left_ctx):
    if not left_ctx:
        return True
    target = ''.join(left_ctx)
    acc = ''
    for k in range(start_idx - 1, max(-1, start_idx - 9), -1):
        piece = _norm_anchor_word(block_words[k][4])
        if not piece:
            continue
        acc = piece + acc
        if acc == target:
            return True
        if len(acc) >= len(target):
            return False
    return False


def _matches_right_anchor(block_words, end_idx, right_ctx):
    if not right_ctx:
        return True
    target = ''.join(right_ctx)
    acc = ''
    for k in range(end_idx + 1, min(len(block_words), end_idx + 9)):
        piece = _norm_anchor_word(block_words[k][4])
        if not piece:
            continue
        acc += piece
        if acc == target:
            return True
        if len(acc) >= len(target):
            return False
    return False


def _count_tracked(text, patterns):
    counts = Counter()
    for name, pat in patterns:
        for m in pat.findall(text):
            key = m if isinstance(m, str) else '-'.join(m)
            counts[(name, key)] += 1
    return counts


def _strip_word_edge(word, *, leading=False, trailing=False):
    value = word
    if leading:
        value = value.lstrip(_LEAD_STRIP)
    if trailing:
        value = value.rstrip(_TRAIL_STRIP)
    return value


def _glued_candidates_in_unit(source, protected, embedded_pattern):
    carriers = list(spans(source, protected))
    if any(kind == 'uncertain' for _, _, kind in carriers):
        return [], Counter()
    prose_segments = []
    cursor = 0
    for left, right, _ in carriers:
        prose_segments.append((cursor, source[cursor:left]))
        cursor = right
    prose_segments.append((cursor, source[cursor:]))
    candidates = []
    prose_counts = Counter()
    for seg_start, seg in prose_segments:
        for match in GLUED_TOKEN.finditer(seg):
            tok = match[0].rstrip('.,;:')
            if not tok or '_' in tok or len(tok) < 4:
                continue
            prose_counts[tok] += 1
            if not embedded_pattern.search(tok) or any(True for _ in code_words(tok)):
                continue
            for m in embedded_pattern.finditer(tok):
                left_glued = m.start() > 0 and (tok[m.start() - 1].isalnum() or tok[m.start() - 1] == '%')
                right_glued = m.end() < len(tok) and tok[m.end()].isalnum()
                if left_glued or right_glued:
                    candidates.append((seg_start + match.start(), seg_start + match.start() + len(tok), tok))
                    break
    return candidates, prose_counts


def has_glued_identifier_candidate(logical, protected, embedded_pattern):
    return any(_glued_candidates_in_unit(source, protected, embedded_pattern)[0] for source in logical)


def wire_spacing_bindings(logical, page_words, protected, tracked_patterns, embedded_pattern, *, review=None):
    """Prove missing spaces inside glued identifiers using unique source-PDF word coordinates."""
    # Group PyMuPDF word tuples (x0, y0, x1, y1, text, block_no, line_no, word_no) by (page, block).
    blocks_by_page = {}
    for pno, words in sorted(page_words.items()):
        grouped = {}
        for row in words:
            grouped.setdefault(row[5], []).append(row)
        blocks_by_page[pno] = [
            sorted(items, key=lambda r: (r[6], r[7]))
            for _, items in sorted(grouped.items())
        ]

    bindings = {}
    for unit, source in enumerate(logical):
        candidates, prose_counts = _glued_candidates_in_unit(source, protected, embedded_pattern)
        if not candidates:
            continue

        unit_bindings = []
        seen_glued = set()
        for start, end, glued in candidates:
            if glued in seen_glued:
                continue
            seen_glued.add(glued)
            if prose_counts[glued] != 1 or source.count(glued) != 1:
                if review is not None:
                    review.append(unit)
                continue
            left_ctx = _extract_context_words(source[:start], from_right=True)
            right_ctx = _extract_context_words(source[end:], from_right=False)
            anchor_chars = sum(len(w) for w in left_ctx) + sum(len(w) for w in right_ctx)
            anchor_words = len(left_ctx) + len(right_ctx)
            if anchor_words < 2 or anchor_chars < 6:
                if review is not None:
                    review.append(unit)
                continue
            # Also try progressively narrower context only when both sides are present? No:
            # match the exact adjacent 2-word left and 2-word right anchors to prevent false hits.
            l_anchor = left_ctx[-2:]
            r_anchor = right_ctx[:2]
            matches = []
            for pno, blocks in blocks_by_page.items():
                for bwords in blocks:
                    n = len(bwords)
                    for i in range(n):
                        first_core = _strip_word_edge(bwords[i][4], leading=True)
                        if not first_core or not glued.startswith(first_core) or first_core == glued:
                            continue
                        acc = first_core
                        parts = [first_core]
                        for j in range(i + 1, min(n, i + 7)):
                            raw_w = bwords[j][4]
                            # Stop if line jump is unreasonably far (different paragraph/column).
                            prev = bwords[j - 1]
                            curr = bwords[j]
                            if curr[6] == prev[6] and curr[0] < prev[0] - 2.0:
                                break
                            if curr[6] > prev[6] + 1:
                                break
                            # Try exact word or trailing-punctuation-stripped final word.
                            cand_full = acc + raw_w
                            if glued.startswith(cand_full):
                                acc = cand_full
                                parts.append(raw_w)
                                if acc == glued:
                                    break
                                continue
                            trimmed = _strip_word_edge(raw_w, trailing=True)
                            if trimmed and acc + trimmed == glued:
                                acc = acc + trimmed
                                parts.append(trimmed)
                                break
                            break
                        else:
                            continue
                        if acc != glued or len(parts) < 2:
                            continue
                        if not (_matches_left_anchor(bwords, i, l_anchor)
                                and _matches_right_anchor(bwords, j, r_anchor)):
                            continue
                        spaced = ' '.join(parts)
                        if ''.join(spaced.split()) != glued or spaced == glued:
                            continue
                        x0 = min(bwords[k][0] for k in range(i, j + 1))
                        y0 = min(bwords[k][1] for k in range(i, j + 1))
                        x1 = max(bwords[k][2] for k in range(i, j + 1))
                        y1 = max(bwords[k][3] for k in range(i, j + 1))
                        lo = max(0, i - 2)
                        hi = min(n, j + 3)
                        anchor_text = ' '.join(bwords[k][4] for k in range(lo, hi))
                        matches.append({
                            'glued': glued,
                            'spaced': spaced,
                            'page': pno,
                            'rect': [round(float(x0), 2), round(float(y0), 2),
                                     round(float(x1), 2), round(float(y1), 2)],
                            'anchor': anchor_text,
                        })
            if len(matches) == 1:
                proved = matches[0]
                if _count_tracked(proved['spaced'], tracked_patterns) != _count_tracked(glued, tracked_patterns):
                    unit_bindings.append(proved)
            elif len(matches) > 1 and review is not None:
                review.append(unit)
        if unit_bindings:
            bindings[source] = unit_bindings
    return bindings


def validate_wire_spacing_entries(source, entries):
    """Validate source-PDF spacing evidence before applying it to any comparison view."""
    if not isinstance(entries, list) or not entries:
        raise ValueError('Wire spacing binding must be a non-empty list')
    validated = []
    seen = set()
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError('Invalid wire spacing entry')
        glued = item.get('glued')
        spaced = item.get('spaced')
        page = item.get('page')
        rect = item.get('rect')
        anchor = item.get('anchor')
        if (not isinstance(glued, str) or not isinstance(spaced, str)
                or not glued or glued == spaced or ''.join(spaced.split()) != glued
                or type(page) is not int or page < 1
                or not isinstance(rect, list) or len(rect) != 4
                or not all(isinstance(v, (int, float)) for v in rect)
                or rect[0] >= rect[2] or rect[1] >= rect[3]
                or not isinstance(anchor, str) or not anchor.strip()
                or glued in seen or source.count(glued) != 1):
            raise ValueError('Wire spacing evidence lacks a unique valid source location')
        seen.add(glued)
        validated.append(item)
    return validated


def apply_wire_spacing(source, entries, protected):
    """Apply source-PDF-proven word spaces only to unquoted prose for identifier comparison."""
    if not entries:
        return source
    carriers = list(spans(source, protected))
    if any(kind == 'uncertain' for _, _, kind in carriers):
        return source

    def transform(prose):
        for item in entries:
            glued, spaced = item['glued'], item['spaced']
            pat = re.compile(rf'(?<![A-Za-z0-9_]){re.escape(glued)}(?![A-Za-z0-9_])')
            prose = pat.sub(spaced, prose)
        return prose

    return prose_view(source, protected, transform)


def parameter_end(text,start,end):
    _,equals,value = text[start:end].partition('=')
    if not equals or not value or value[0] in "\"'" or not re.fullmatch(PARAMETER,text[start:end]):
        return end

    before = text[:start].rstrip()
    for opener,closer in (('(',')'),('[',']')):
        if before.endswith(opener):
            body = value[:-1] if value[-1] in ',.;:!?' else value
            if len(body)>1 and body.endswith(closer) and body[:-1].count(opener)==body[:-1].count(closer):
                return end-(len(value)-len(body))-1

    stem,tail = value[:-1],value[-1]
    # A documented option list or an instructional numeric sentence provides
    # evidence for prose punctuation. Keep ambiguous bare values byte-exact.
    if tail in ',;' and (PARAMETER_NUMBER.fullmatch(stem) or re.fullmatch(r'[A-Za-z0-9_-]+',stem)):
        if OPTION_SEPARATOR.match(text[end:]):
            return end-1
    if (tail=='.' and PARAMETER_NUMBER.fullmatch(stem) and not text[end:].strip()
            and OPTION_IN_PROSE.search(text.split('--',1)[0])):
        return end-1
    return end


def spans(text, protected):
    """Return carrier boundaries, keeping an uncertain quote tail opaque."""
    tokens = re.compile(r'(?P<quote>'+QUOTE_TOKENS.pattern+r')|'+PARAMETER+'|'+DOI+'|'+protected.pattern,
                        protected.flags)
    stack = []
    start = 0
    for match in tokens.finditer(text):
        token = match[0]
        if match.lastgroup!='quote':
            if not stack:
                end = parameter_end(text,match.start(),match.end()) if token.startswith('--') else match.end()
                yield match.start(),end,'protected'
            continue
        left,right = text[match.start()-1:match.start()] if match.start() else '',text[match.end():match.end()+1]
        # An apostrophe in a double/corner quotation cannot close that quotation.
        # Preserve the closing interpretation inside real single quotes.
        plural_possessive = (left.lower()=='s' and not right.isalnum()
                             and (not stack or stack[-1] in ('"','”','」','』')))
        if token in ("'",'’') and re.fullmatch('[A-Za-z]',left) and (
                re.fullmatch('[A-Za-z]',right) or plural_possessive):
            continue
        if stack and token==stack[-1]:
            stack.pop()
            if not stack:
                yield start,match.end(),'code' if token.startswith('`') else 'quote'
        elif stack and stack[-1].startswith('`'):
            continue
        elif token in QUOTES or token.startswith('`'):
            if not stack:
                start=match.start()
            stack.append(QUOTES.get(token,token))
        else:
            # An orphan closer cannot prove which preceding text is prose.
            if stack:
                break
            yield match.start(),match.end(),'uncertain'
    if stack:
        yield start,len(text),'uncertain'


def explicit_literal_differences(source,target,protected):
    def values(text, *, required):
        result = Counter()
        for start,end,kind in spans(text,protected):
            part = text[start:end]
            if kind=='code' or (kind=='protected' and re.fullmatch(PARAMETER,part)):
                result[('exact',part)] += 1
            elif kind=='quote' and (not required or LITERAL_INTRO.search(text[:start])):
                result[('quoted_value',part[1:-1])] += 1
        return result

    expected = values(source,required=True)
    observed = values(target,required=False)
    missing = expected-observed
    return {value:{'source':expected[(kind,value)],'target':observed[(kind,value)]}
            for kind,value in missing}


def prose_view(text, protected, transform):
    parts = []
    start = 0
    for left,right,_ in spans(text,protected):
        parts.extend((transform(text[start:left]),text[left:right]))
        start = right
    parts.append(transform(text[start:]))
    return ''.join(parts)


def verified_joins(source_prose, target_prose, notes):
    for glued,replacement,identifier,evidence in JOINS:
        boundary = term_pattern([glued],True)
        candidate = list(boundary.finditer(target_prose))
        if not candidate:
            continue
        bindings = list(re.finditer(evidence,source_prose))
        source_candidates = list(boundary.finditer(source_prose))
        # The exact glued token must have a unique syntactic source span.
        # A normally spaced phrase elsewhere doesn't prove a candidate-only join.
        if (len(candidate)==len(bindings)==len(source_candidates)==1
                and bindings[0].start()<=source_candidates[0].start()<source_candidates[0].end()<=bindings[0].end()):
            yield boundary,replacement,identifier
        elif notes is not None:
            notes.add('unproved_english_boundary:'+glued)


def masked_prose(text, carriers):
    # Keep carrier boundaries between adjacent words; quoted syntax is not
    # evidence for a candidate edit elsewhere in the unit.
    parts = []
    start = 0
    for left,right,_ in carriers:
        parts.extend((text[start:left],'|'))
        start = right
    parts.append(text[start:])
    return ''.join(parts)


def identifier_source(source,protected):
    carriers = list(spans(source,protected))
    if any(kind=='uncertain' for _,_,kind in carriers):
        return source
    plain = masked_prose(source,carriers)
    for boundary,replacement,_ in verified_joins(plain,plain,None):
        source = prose_view(source,protected,lambda text:boundary.sub(replacement,text))
    return source


def normalize(source, target, protected, notes=None):
    source_spans = list(spans(source,protected))
    target_spans = list(spans(target,protected))
    if any(kind=='uncertain' for _,_,kind in source_spans+target_spans):
        if notes is not None:
            notes.add('uncertain_quote_boundary')
        return target,[]
    source_prose = masked_prose(source,source_spans)
    identifiers = set(term_pattern(list(IDENTIFIERS),True).findall(source_prose))
    joins = list(verified_joins(source_prose,masked_prose(target,target_spans),notes))
    identifiers.update(identifier for _,_,identifier in joins)
    pattern = term_pattern(sorted(identifiers),True) if identifiers else None
    changes = set()

    def change(text, regex, replacement, rule):
        value,count = re.subn(regex,replacement,text)
        if count:
            changes.add(rule)
        return value

    def prose(text, previous):
        for join,replacement,_ in joins:
            text = change(text,join,replacement,'source_supported_english_boundary')
        if pattern:
            def space(match):
                left = match.start()>0 and re.fullmatch(f'[{CJK}]',text[match.start()-1])
                right = match.end()<len(text) and re.fullmatch(f'[{CJK}]',text[match.end()])
                if left or right:
                    changes.add('cjk_identifier_spacing')
                return (' ' if left else '')+match[0]+(' ' if right else '')
            text = pattern.sub(space,text)
        if previous and CITATION.fullmatch(previous):
            text = change(text,rf'^[ \t\u00a0]*{MIXED_COMMA}(?=[ \t\u00a0]*[{CJK}])','，','literal_citation_comma')
        text = change(text,rf'(?<=[{CJK}]){MIXED_COMMA}(?=[ \t\u00a0]*[{CJK}])','，','duplicate_prose_comma')
        text = change(text,rf'(?<=[{CJK}）])。[。.](?![。.])(?=$|[ \t\u00a0]*[{CJK}])','。','duplicate_prose_period')
        text = change(text,rf'（[ \t\u00a0]+(?=[{CJK}])','（','cjk_parenthesis_space')
        return change(text,rf'(?<=[{CJK}])[ \t\u00a0]+）','）','cjk_parenthesis_space')

    parts = []
    start = 0
    previous = None
    for left,right,_ in target_spans:
        previous_text = target[left:right]
        parts.extend((prose(target[start:left],previous),previous_text))
        start = right
        previous = previous_text
    parts.append(prose(target[start:],previous))
    return ''.join(parts),sorted(changes)
