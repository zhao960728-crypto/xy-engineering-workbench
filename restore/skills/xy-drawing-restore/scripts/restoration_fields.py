# Copyright 2026 XY (GitHub: zhao960728-crypto)
# SPDX-License-Identifier: LicenseRef-XY-Source
"""Classify visible engineering title fields while retaining exact source text."""

import math
import re
import unicodedata


FIELD_LABELS = {
    'thickness': r'(?:板材厚度|材料厚度|板厚|厚度|THICKNESS|THK\.?|T(?=[:=]))',
    'specification': r'(?:尺寸规格|规格型号|规格|SPECIFICATION|SPEC\.?)',
    'unfolded_size': r'(?:展开下料尺寸|展开外形尺寸|展开尺寸|展开规格|UNFOLDEDSIZE|FLAT(?:PATTERN)?(?:DIMENSIONS?|SIZE))',
    'overall_size': r'(?:外形尺寸|OVERALL(?:DIMENSIONS?|SIZE))',
    'fixed_distance': r'(?:固定距离|固定距|FIXINGDISTANCE)',
    'scale': r'(?:图样比例|图纸比例|比例尺|比例|SCALE)',
}
NUMBER = r'\d{1,6}(?:[.,]\d{1,8})?'
UNIT = r'(?:MM|毫米|CM|厘米|IN|英寸)'
AXES = rf'{NUMBER}(?:[X×*]{NUMBER}){{1,2}}(?:{UNIT})?'
VALUES = {
    'thickness': re.compile(rf'(?:T=?)?{NUMBER}(?:±{NUMBER})?(?:{UNIT})?(?:±{NUMBER})?'),
    'specification': re.compile(rf'(?:{AXES}|(?:Φ|Ø|⌀)?{NUMBER}(?:{UNIT})?|[A-Z]{{1,8}}[-_]\d[A-Z0-9._-]{{0,18}})'),
    'unfolded_size': re.compile(AXES),
    'overall_size': re.compile(AXES),
    'fixed_distance': re.compile(rf'{NUMBER}(?:{UNIT})?'),
    'scale': re.compile(rf'{NUMBER}:{NUMBER}'),
}
LABELS = {name:re.compile(rf'^{pattern}(?:\({UNIT}\))?') for name,pattern in FIELD_LABELS.items()}
FIELD_KEYS = frozenset(FIELD_LABELS)


def _fold(text):
    chars, offsets = [], []
    for position, char in enumerate(text):
        for equivalent in unicodedata.normalize('NFKC',char).upper():
            if not equivalent.isspace():
                chars.append(equivalent)
                offsets.append(position)
    return ''.join(chars), offsets


def parse_title_label(text):
    """Return a field name and exact inline value, or an empty value for a heading."""
    folded, offsets = _fold(text)
    for field, pattern in LABELS.items():
        match = pattern.match(folded)
        if match is None:
            continue
        start = match.end()
        if folded[start:start+1] in {':','='}:
            start += 1
        if start == len(folded):
            return field, ''
        if VALUES[field].fullmatch(folded[start:]):
            return field, text[offsets[start]:].rstrip()
    return None


def valid_percent_box(box):
    return (isinstance(box,(list,tuple)) and len(box)==4 and all(
        type(v) in (int,float) and math.isfinite(v) and 0<=v<=100 for v in box)
        and box[0]<box[2] and box[1]<box[3])


def _upright(box, turn):
    x,y,u,v = box
    return {0:(x,y,u,v),90:(y,100-u,v,100-x),180:(100-u,100-v,100-x,100-y),
            270:(100-v,x,100-y,u)}[turn]


def _adjacent(heading, value, turn):
    a,b,c,d = _upright(heading,turn)
    x,y,u,v = _upright(value,turn)
    height = max(.55,min(3.6,max(d-b,v-y)))
    dy = abs((b+d-y-v)/2)
    dx = x-c
    if -.2 <= dx <= 13 and dy <= min(1.2,height*.7):
        return dx*.55+dy*2
    down = y-d
    center = abs((x+u-a-c)/2)
    overlap = min(u,c)-max(x,a)
    if -.30 <= down <= min(5,height*2.8) and (overlap > 0 or center <= max(1.6,.75*(c-a)+.3)):
        return 1.65+down+center*.65
    return None


def _intersection(a,b):
    return max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))


def _related(a,b):
    area = min((p[2]-p[0])*(p[3]-p[1]) for p in (a,b))
    return _intersection(a,b) >= .65*area


def _split_axes(rows):
    """Recover an explicit size written as separate numbers and a printed multiplier."""
    if sum(_fold(r['text'])[0] in {'X','×','*'} for r in rows)>80:
        return []
    number_pattern = re.compile(rf'{NUMBER}(?:{UNIT})?')
    numbers = [r for r in rows if number_pattern.fullmatch(_fold(r['text'])[0])]
    result = []
    for symbol in rows:
        if _fold(symbol['text'])[0] not in {'X','×','*'}:
            continue
        turn = symbol.get('upright_rotation',0)
        x,y,u,v = _upright(symbol['box'],turn)
        left, right = [], []
        for row in numbers:
            if row.get('upright_rotation',0)!=turn:
                continue
            a,b,c,d = _upright(row['box'],turn)
            if abs((b+d-y-v)/2)>max(.55,(d-b)*.6):
                continue
            if -.2<=x-c<=2.1:
                left.append((abs(x-c),row))
            if -.2<=a-u<=2.1:
                right.append((abs(a-u),row))
        if len(left)==1 and len(right)==1:
            parts = [left[0][1],symbol,right[0][1]]
            box = [fn(r['box'][k] for r in parts) for k,fn in enumerate((min,min,max,max))]
            result.append({'text':''.join(r['text'].strip() for r in parts),'box':box,
                           'upright_rotation':turn,'parts':parts,'origin':'split_dimension_text'})
    return result


def title_fields(observations):
    """Find typed inline values and nearby title-cell values on one source page.

    Observations carry `text`, a percent `box`, and optional `upright_rotation`
    as the counterclockwise rotation that makes the reading horizontal.
    The returned literal and the separate source parts keep their punctuation.
    """
    rows = [r for r in observations if isinstance(r.get('text'),str) and r['text'].strip()
            and valid_percent_box(r.get('box')) and r.get('upright_rotation',0) in (0,90,180,270)]
    rows = rows[:2400]
    rows += _split_axes(rows)
    parsed = [parse_title_label(r['text']) for r in rows]
    folded = [_fold(r['text'])[0] for r in rows]
    used = set()
    result = []
    inline = [i for i,p in enumerate(parsed) if p and p[1]]
    headings = [i for i,p in enumerate(parsed) if p and not p[1]]
    for i in inline + sorted(headings,key=lambda i: parsed[i][0] not in {'unfolded_size','overall_size','specification'}):
        row = rows[i]
        field, value = parsed[i]
        parts = [row]
        bounds = list(row['box'])
        if not value:
            turn = row.get('upright_rotation',0)
            nearby = []
            for j,other in enumerate(rows):
                if j==i or j in used or parsed[j] or not VALUES[field].fullmatch(folded[j]):
                    continue
                if 'parts' in other and field not in {'unfolded_size','overall_size','specification'}:
                    continue
                if other.get('upright_rotation',0) != turn:
                    continue
                distance = _adjacent(bounds,other['box'],turn)
                if distance is not None:
                    nearby.append((distance,j))
            nearby.sort()
            if not nearby or len(nearby)>1 and nearby[1][0]-nearby[0][0] < .7:
                continue
            _, j = nearby[0]
            parts.append(rows[j])
            value = rows[j]['text'].strip()
            used.add(j)
            bounds = [fn(r['box'][k] for r in parts) for k,fn in enumerate((min,min,max,max))]
        literal = ' '.join(p['text'].strip() for p in parts)
        if any(r['field']==field and _related(r['box'],bounds)
               and _fold(r['source_text'])[0]==_fold(literal)[0] for r in result):
            continue
        result.append({'field':field,'value_text':value,'source_text':literal,'box':bounds,
                       'source_parts':[{k:p[k] for k in ('text','box','origin') if k in p}
                                       for row in parts for p in row.get('parts',[row])]})
    return result
