"""Detect missing native two-row indexed fractions without modifying a PDF."""
from collections import Counter
import re

from native_regions import occurrences


def text(rows):
    return "".join(chr(key[0]) for key, _ in rows)


def indexed_shape(top, bottom, rule):
    """Two function calls with the same indexed argument, separated by one rule."""
    left, right, width = rule
    y = left[1]
    if not width or not 0 < width < 1 or left[0] >= right[0]:
        return False
    a, b = (re.fullmatch(r"[A-Za-z]+\(([A-Za-z][A-Za-z0-9])\)",text(r)) for r in (top,bottom))
    if not a or not b or a[1]!=b[1]:
        return False
    for rows, sign in ((top,-1),(bottom,1)):
        positions = [v for _,v in rows]
        _, base, size = positions[0][:3]
        sub = positions[-2]
        if not (0 < sub[2] < size and 0 < sub[1]-base < size/2
                and left[0]-.01 <= positions[0][0] < positions[-1][0] < right[0]
                and all(u[0]<v[0] for u,v in zip(positions,positions[1:]))
                and all(width/2 < sign*(v[1]-y) < size*1.6 for v in positions)
                and all(abs(v[1]-base)<.01 and abs(v[2]-size)<.01
                        for v in positions[:-2]+positions[-1:])):
            return False
    return True


def indexed_fractions(page, offset=0):
    """Keep rule-relative geometry, including repeated expressions on one page."""
    rows = [(k,v) for k,v in occurrences(page) if v[0]>=offset and not chr(k[0]).isspace()]
    stream = text(rows)
    rules = None
    for m in re.finditer(r"\(([A-Za-z][A-Za-z0-9])\)[A-Za-z]+\(\1\)",stream):
        if rules is None:
            rules = [(tuple(i[1]),tuple(i[2]),d["width"]) for d in page.get_drawings()
                     for i in d["items"] if i[0]=="l" and i[1].y==i[2].y and i[1].x>=offset]
        mid = m.start()+4
        bottom = rows[mid:m.end()]
        for rule in rules:
            (x,y),end,_ = rule
            if not (rows[m.start()][1][1]<y<bottom[0][1][1] and abs(bottom[0][1][0]-x)<end[0]-x):
                continue
            start = m.start()
            while start and stream[start-1].isalpha() and x-.01<=rows[start-1][1][0]<rows[start][1][0]:
                if abs(rows[start-1][1][1]-rows[start][1][1])>=.01:
                    break
                start -= 1
            top = rows[start:mid]
            if indexed_shape(top,bottom,rule):
                shape = [end[0]-x,rule[2]]
                for line in (top,bottom):
                    # Font subsetting may round advances inside a function name.
                    # Bind its start and the full indexed argument to the rule.
                    for _,v in line[:1]+line[-4:]:
                        shape.extend((v[0]-x,v[1]-y,v[2]))
                yield text(top)+"/"+text(bottom), shape
                break


def same_geometry(source, observed):
    # A uniformly scaled Form is valid only if the rule thickness, both rows,
    # font sizes and both indexed arguments all follow the same transform.
    scale = observed[0] / source[0]
    return all(abs(a*scale-b)<=.001 for a,b in zip(source,observed,strict=True))


def fraction_faults(source, mono, dual):
    expected = list(indexed_fractions(source))
    if not expected:
        return {}
    faults = {}
    for side,page,x in (("mono",mono,0),("right",dual,source.rect.width)):
        actual = list(indexed_fractions(page,x))
        missing = Counter()
        for name,shape in expected:
            for i,(key,values) in enumerate(actual):
                if key==name and same_geometry(shape,values):
                    actual.pop(i)
                    break
            else:
                missing[name] += 1
        if missing:
            faults[side] = dict(missing)
    return faults
