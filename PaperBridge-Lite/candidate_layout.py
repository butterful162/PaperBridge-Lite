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
