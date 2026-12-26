"""Conservative numeric citation correspondence from actual PDF glyph lines."""

from collections import Counter
from dataclasses import dataclass
import re

from paperbridge.link_objects import LinkError, within


GROUP = re.compile(r"\[\s*([0-9]+(?:\s*[,，]\s*[0-9]+)*)\s*\]")
NUMBER = re.compile(r"[0-9]+")
ENTRY = re.compile(r"^\s*(?:\[([0-9]{1,6})\]|([0-9]{1,6})\.)(?:\s|[^\W\d_])")


@dataclass(frozen=True)
class Citation:
    numbers: tuple
    # Non-space glyphs, including punctuation. Each records its line position.
    glyphs: tuple
    digit_positions: tuple


def numbered_entries(page):
    for block in page.get_text("rawdict")["blocks"]:
        if block["type"] != 0:
            continue
        for line in block["lines"]:
            if line["wmode"] != 0 or abs(line["dir"][0]-1) > .001:
                continue
            chars = [char for span in line["spans"] for char in span["chars"]]
            if any(len(c["c"]) != 1 for c in chars):
                continue
            text = "".join(" " if c["c"] == "\x03" else c["c"] for c in chars)
            match = ENTRY.match(text)
            if match:
                first = next(i for i,c in enumerate(text) if not c.isspace())
                label = tuple(chars[i]["bbox"] for i in range(first,match.end()-1))
                yield int(match[1] or match[2]),tuple(line["bbox"]),label


def citation_groups(page, side):
    """Group numeric citations from reading order within one native text block."""
    groups = []
    for block in page.get_text("rawdict", clip=side)["blocks"]:
        if block["type"] != 0:
            continue
        chars = []
        anchors = []
        last = None
        for i, line in enumerate(block["lines"]):
            bbox = line["bbox"]
            if line["wmode"] != 0 or abs(line["dir"][0]-1) > .001:
                last = None
                chars.append("\0")
                anchors.append(None)
                continue
            if last is not None:
                dy = bbox[1]-last[1]
                height = max(last[3]-last[1],bbox[3]-bbox[1])
                # A regular new line can continue an already-open bracket.
                # Other transitions must break a potential citation.
                continuation = height*.3 <= dy <= height*1.65
                chars.append("\n" if continuation else "\0")
                anchors.append(None)
            elif chars:
                chars.append("\0")
                anchors.append(None)
            last = bbox
            for span in line["spans"]:
                for char in span["chars"]:
                    c = char["c"]
                    if len(c) != 1:
                        c = "\0"
                    if c.isspace() or c == "\x03":
                        chars.append(" ")
                        anchors.append(None)
                    else:
                        chars.append(c)
                        anchors.append((i, c, tuple(char["bbox"])))
        text = "".join(chars)
        for match in GROUP.finditer(text):
            start,end = match.span()
            positions = [j for j in range(start,end) if anchors[j] is not None]
            indices = {original:j for j,original in enumerate(positions)}
            digits = tuple(tuple(indices[j] for j in range(start+a, start+b))
                           for a,b in (m.span() for m in NUMBER.finditer(match[0])))
            numbers = tuple(int(m[0]) for m in NUMBER.finditer(match[0]) if len(m[0]) <= 6)
            if len(numbers) == len(digits) and len(set(numbers)) == len(numbers):
                groups.append(Citation(numbers,tuple(anchors[j] for j in positions),digits))
    return groups


def click_box(pieces):
    return (min(g[2][0] for g in pieces),min(g[2][1] for g in pieces),
            max(g[2][2] for g in pieces),max(g[2][3] for g in pieces))


def citation_match(link, original, source_groups, output_groups, target_glyphs, viewport, choose):
    """Match the full group, and retain only its source-linked subrange."""
    candidates = []
    for group in source_groups:
        positions = tuple(j for j,(_,_,(x0,y0,x1,y1)) in enumerate(group.glyphs)
                          if link.rect[0] <= (x0+x1)/2 <= link.rect[2]
                          and link.rect[1] <= (y0+y1)/2 <= link.rect[3])
        chars = [group.glyphs[j][1] for j in positions]
        if not positions or Counter(chars)!=Counter(g[2] for g in original):
            continue
        # In a joint group, identify the one clicked member by its glyphs.
        members = [j for j,piece in enumerate(group.digit_positions)
                   if set(piece).intersection(positions)]
        if len(members)==1 and set(group.digit_positions[members[0]]).issubset(positions):
            candidates.append((group,positions,group.numbers[members[0]]))
    if len(candidates)!=1:
        raise LinkError("click is not uniquely bound to a complete numeric citation group")
    group, positions, number = candidates[0]
    if sum(g.numbers==group.numbers for g in source_groups)!=1:
        raise LinkError("repeated source citation group")
    targets = [g for g in output_groups if g.numbers==group.numbers]
    if len(targets)!=1:
        raise LinkError("translated citation group missing or repeated")
    target = targets[0]
    if tuple(g[1] for g in group.glyphs)!=tuple(g[1] for g in target.glyphs):
        raise LinkError("translated citation group punctuation is unverified")
    pieces = [target.glyphs[j] for j in positions]
    if len({g[0] for g in pieces})!=1:
        raise LinkError("translated click spans multiple lines")
    rect = click_box(pieces)
    observed = choose(target_glyphs, rect)
    if not within(rect,viewport) or Counter(g[1] for g in pieces)!=Counter(g[2] for g in observed):
        raise LinkError("translated click includes adjacent glyphs")
    return rect,number,group.numbers
