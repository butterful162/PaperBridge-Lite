"""Deterministic document terminology from already approved collection text."""
from collections import defaultdict
import re

from translation_quality import term_pattern


SCHEMA = 1
REVISION = 'document-terms-4'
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


def abbreviation(text, short):
    # Try suffixes because an extractor can expose preceding prose in the match.
    words = [part for part in re.split(r'[ -]+',text) if part.casefold() not in {'a','an','the','of','and','for','to'}]
    if len(words)>=len(short):
        start = words[-len(short):]
        if ''.join(w[0].upper() for w in start)==short:
            return ' '.join(start)
    return None


def build(logical, source_sha256, protected):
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
        for match in DEFINITION.finditer(text):
            full = abbreviation(*match.groups())
            if full:
                definitions[match[2]].add(full.casefold())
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
    return {'schema':SCHEMA,'revision':REVISION,'source_sha256':source_sha256,'entries':entries}


class DocumentTerms:
    def __init__(self, record, logical):
        self.by_source = defaultdict(list)
        for entry in record['entries']:
            strict = set(entry['strict_units'])
            crossing = set(entry.get('cross_slot_units', ()))
            for position,unit in enumerate(entry['units']):
                count = entry['counts'][position] if entry['mode']=='recommend' else None
                self.by_source[logical[unit]].append((entry,unit in strict,count,unit in crossing))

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

    def findings(self, source, target):
        compact = re.sub(r'\s+','',target.replace(JOIN,' '))
        result = []
        for term,strict,count,crossing in self.by_source.get(source,()):
            name = term['source']
            if term['mode']=='preserve':
                pattern = identifier_pattern([term['source']])
                if term['ambiguous']:
                    result.append({'term':name,'code':'ambiguous_expansion','blocking':False})
                elif strict and not pattern.search(target):
                    result.append({'term':name,'code':'identifier_changed','blocking':True})
                elif strict and len(pattern.findall(SOURCE_HYPHEN_SPACE.sub('-',source)))!=len(pattern.findall(target)):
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
