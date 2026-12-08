"""Server-side mirror of src/lib/appfolioEmails/letterAddress.ts + letters.ts normalization.
Any disagreement with the dashboard fails closed: the item is skipped, never re-paired."""
import re

STREET_WORDS = {'street': 'st', 'str': 'st', 'avenue': 'ave', 'av': 'ave', 'boulevard': 'blvd', 'drive': 'dr', 'road': 'rd', 'place': 'pl',
                'court': 'ct', 'lane': 'ln', 'parkway': 'pkwy', 'terrace': 'ter', 'highway': 'hwy', 'circle': 'cir', 'square': 'sq',
                'north': 'n', 'south': 's', 'east': 'e', 'west': 'w'}
UNIT_WORDS = {'garden': 'g', 'gdn': 'g', 'grdn': 'g', 'rear': 'r', 'front': 'f', 'frnt': 'f', 'basement': 'b', 'bsmt': 'b',
              'first': '1', '1st': '1', 'second': '2', '2nd': '2', 'third': '3', '3rd': '3', 'fourth': '4', '4th': '4',
              'floor': '', 'fl': '', 'flr': '', 'unit': '', 'apt': '', 'apartment': '', 'suite': '', 'ste': '', 'no': ''}
NAME_DROP = {'mr', 'mrs', 'ms', 'miss', 'dr', 'and', 'jr', 'sr'}
UNIT_MARK = re.compile(r'(?:\s*[-–,]\s*|\s+)(?:unit|apt\.?|apartment|suite|ste\.?|#)\s*#?\s*([a-z0-9][a-z0-9 .-]*)$', re.I)


def clean(s):
    return re.sub(r'\s+', ' ', s or '').strip()


def split_street_unit(line):
    t = clean(line)
    m = UNIT_MARK.search(t)
    if not m:
        return re.sub(r'[,\s]+$', '', t), None
    return re.sub(r'[,\s-]+$', '', t[:m.start()]), (re.sub(r'[.,]+$', '', clean(m.group(1))) or None)


def street(s):
    return ' '.join(STREET_WORDS.get(w, w) for w in re.split(r'\s+', re.sub(r"[.,'#]", ' ', (s or '').lower())) if w)


def unit(u):
    if not u:
        return ''
    return ''.join(UNIT_WORDS.get(w, w) for w in re.split(r'[\s-]+', re.sub(r'[#.,]', ' ', u.lower())) if w)


def name(n):
    t = re.sub(r'[^a-z0-9,\s\'&-]', ' ', (n or '').lower())
    t = re.sub(r'[,&]', ' ', re.sub(r"['-]", '', t))
    return sorted(x for x in t.split() if x and x not in NAME_DROP)


def names_match(a, b):
    x, y = name(a), name(b)
    if not x or not y:
        return False
    if x == y:
        return True
    fx, fy = [s for s in x if len(s) > 1], [s for s in y if len(s) > 1]
    return len(fx) >= 2 and fx == fy


def row_address(row):
    s, u = split_street_unit(row['address_line'])
    return street(s), unit(row.get('unit') or u)


def letter_agrees(extraction, row):
    """True only when printed name, street and unit all agree with the report row."""
    e = extraction or {}
    if not e.get('name') or not e.get('street') or 'premises_disagrees' in (e.get('problems') or []):
        return False
    return names_match(e['name'], row['tenant_name']) and row_address(row) == (street(e['street']), unit(e.get('unit')))


def text_has(haystack, needle_tokens):
    """Every normalized token appears in the normalized live page text."""
    hay = set(re.sub(r'[^a-z0-9]', ' ', (haystack or '').lower()).split())
    return bool(needle_tokens) and all(t in hay for t in needle_tokens)

