# Copyright 2026 XY (GitHub: zhao960728-crypto)
# SPDX-License-Identifier: LicenseRef-XY-Source
"""Compare independent source records with first recognition and reviewed DXF inventories."""

import math
import re
import unicodedata

from restoration_fields import FIELD_KEYS

CATEGORIES = ('dimensions', 'holes_slots', 'text', 'views')
SYMBOLS = str.maketrans({'⌀':'Ø', '∅':'Ø', 'ϕ':'Ø', 'φ':'Ø', 'Φ':'Ø', '−':'-',
                         '–':'-', '—':'-', '×':'x', '。':'.', '﹒':'.', '•':'·'})
FEATURE_NAMES = {'孔':'circle', '圆孔':'circle', '圆':'circle', 'round':'circle', 'round_hole':'circle',
                 '椭圆':'circle', '槽':'slot', '长槽':'slot', '长圆孔':'slot', '腰孔':'slot', 'obround':'slot',
                 '开口槽':'open_slot', '开槽':'open_slot', 'notch':'open_slot'}
PROJECTED_FEATURES = {'圆孔投影':'circle','长圆孔投影':'slot','腰孔投影':'slot'}


def normalized(text):
    value = re.sub(r'%%c', 'Ø', re.sub(r'%%d', '°', text, flags=re.I), flags=re.I)
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', value).translate(SYMBOLS).casefold())


def _value(item, category):
    if category=='title_fields':
        field, value, literal = (item.get(k) for k in ('field','value_text','source_text'))
        if field not in FIELD_KEYS or not all(isinstance(x,str) and x.strip() for x in (value,literal)):
            raise ValueError('A title field needs its semantic field, original value and original text.')
        return field, normalized(value), normalized(literal)
    key = {'views':'name', 'holes_slots':'kind'}.get(category, 'text')
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Missing {key} in {category}.')
    value = normalized(value)
    if category != 'holes_slots':
        return value
    if value == 'other' and isinstance(item.get('view'), str):
        description = normalized(item['view']).rsplit(':', 1)[-1]
        value = PROJECTED_FEATURES.get(description, value)
    return FEATURE_NAMES.get(value, value)


def _page_map(payload):
    pages = payload.get('pages')
    if not isinstance(pages, list) or not pages:
        raise ValueError('Provide a non-empty pages array.')
    found = {}
    for page in pages:
        number = page.get('page')
        if type(number) is not int or number <= 0 or number in found:
            raise ValueError('Page numbers must be unique positive integers.')
        found[number] = page
    return found


def _box(item):
    box = item.get('box')
    if (not isinstance(box, list) or len(box) != 4 or any(type(v) not in (int,float) or not math.isfinite(v)
            or not 0 <= v <= 100 for v in box) or not (box[0] < box[2] and box[1] < box[3])):
        raise ValueError('Each item needs a valid source-relative [left, top, right, bottom] percent box.')
    return box


def _intersection(a,b):
    return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))


def _area(box):
    return (box[2]-box[0]) * (box[3]-box[1])


def _distance(a,b,category):
    if category == 'views':
        common = _intersection(a,b)
        sizes = sorted((_area(a),_area(b)))
        overlap = common / (sum(sizes)-common)
        if overlap >= .38:
            return 1 - overlap
        if common >= .75*sizes[0] and sizes[1] <= 8*sizes[0]:
            # A view can include its dimensions and leaders as well as its outline.
            return 2 - common/sizes[0]
        return None
    center_delta = [abs((a[i] + a[i+2]) - (b[i] + b[i+2])) / 2 for i in (0,1)]
    limit = 2.1 if category == 'holes_slots' else 2.5
    if max(center_delta) <= limit:
        return math.hypot(*center_delta)
    if category in {'dimensions','text','title_fields'}:
        # A callout can be listed with its leader or enclosing table cell.
        overlap = _intersection(a,b) / min(_area(a), _area(b))
        if overlap >= .50:
            return limit + 1 - overlap
    return None


def _rows(page, category):
    items = page.get(category, [])
    if not isinstance(items, list):
        raise ValueError(f'{category} must be a list.')
    return [(item, _value(item,category), _box(item)) for item in items]


def _match(expected, actual, category):
    choices = []
    for item, value, box in expected:
        options = []
        for index, (observed, other, other_box) in enumerate(actual):
            if (observed.get('checked') is False or
                    (category != 'views' and other != value)):
                continue
            distance = _distance(box, other_box, category)
            if distance is not None:
                options.append((distance, index))
        choices.append([index for _, index in sorted(options)])

    owner = {}

    def assign(index, seen):
        agenda = [(index, None)]
        parents = {}
        for root, arrived in agenda:
            for match in choices[root]:
                if match in seen:
                    continue
                seen.add(match)
                parents[match] = (root, arrived)
                if match not in owner:
                    while match is not None:
                        root, previous = parents[match]
                        owner[match] = root
                        match = previous
                    return True
                agenda.append((owner[match], match))
        return False

    for index in sorted(range(len(choices)), key=lambda i: len(choices[i])):
        assign(index, set())
    by_expected = {index: observed for observed,index in owner.items()}
    return {'matched': len(owner), 'expected': len(expected), 'observed': len(actual),
            'checks':[{'source': item, 'observed': actual[by_expected[i]][0] if i in by_expected else None,
                       'correct': i in by_expected} for i,(item,_,_) in enumerate(expected)],
            'unmatched_observations':[item for i,(item,_,_) in enumerate(actual) if i not in owner]}


def evaluate(reference, observation):
    """Score one inventory with one-to-one matches in each original page."""
    source_pages, observed_pages = _page_map(reference), _page_map(observation)
    categories = CATEGORIES + (('title_fields',) if any('title_fields' in row
                         for row in (*source_pages.values(),*observed_pages.values())) else ())
    pages, totals = [], {category:{'matched':0,'expected':0,'observed':0} for category in categories}
    for page in sorted(source_pages.keys() | observed_pages.keys()):
        source, observed = source_pages.get(page,{}), observed_pages.get(page,{})
        fields = {k:_match(_rows(source,k),_rows(observed,k),k) for k in categories}
        for category, values in fields.items():
            for key in totals[category]:
                totals[category][key] += values[key]
        pages.append({'page':page,'checks':fields,'unverified_source':source.get('unverified',[])})
    return {'pages':pages,'totals':totals,'unexpected_pages':sorted(observed_pages.keys()-source_pages.keys())}


def audit(args):
    from restore_tools import protect_output, read_json, sha, write_json

    inputs = [args.reference,args.first,args.final,args.dxf]
    protect_output(args.out, inputs)
    reference, first, final = map(read_json, inputs[:3])
    source = reference.get('source_sha256')
    if (not isinstance(source,str) or not re.fullmatch(r'[0-9a-f]{64}',source)
            or first.get('source_sha256') != source or final.get('source_sha256') != source):
        raise ValueError('Inventories must share the same frozen original SHA-256.')
    if first.get('before_generation') is not True or final.get('dxf_sha256') != sha(args.dxf):
        raise ValueError('Use the frozen first recognition and reviewed inventory of the exact final DXF.')
    return_report = {'source_sha256':source,'dxf_sha256':final['dxf_sha256'],
                     'first':evaluate(reference,first),'final':evaluate(reference,final),
                     'report_kind':'comparative_inventory','automated_checks':'completed'}
    write_json(args.out, return_report)
    return {'automated_checks':'completed','report':str(args.out),
            'first':return_report['first']['totals'],'final':return_report['final']['totals']}
