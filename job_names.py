"""One job-name comparison for packing lists, QuickBooks lines, and legacy orders.

Auto-match only when the job code and every name word are the same. Word order,
case, and punctuation do not count, and a numeric .0 filler is ignored.
An extra or different word (Keith Pagnac.HH versus Keith Pagnac) is only a
possible match until someone confirms it. A Different order answer is remembered.
"""

import json
import os
import re


BRANCHES = {'vld', 'stv', 'alx'}
NOISE = {
    '0', '00', 'inc', 'ltd', 'llc', 'corp', 'corporation',
    'company', 'co', 'bc', 'the', 'and', 'of', 'usa', 'origin', 'hts',
}
_CODE = re.compile(
    r'(?<![a-z0-9])(?:'
    r'(?P<pre>af|vf)\.?(?P<a>\d{2})\.?(?P<b>\d{3,4})'
    r'|(?P<plain>\d{2}\.\d{3,4})'
    r')(?![a-z0-9])',
    re.I,
)
_PACKING_NUMBER = re.compile(r'(?<![A-Za-z0-9])(?:D|XF)\d{6,}(?![A-Za-z0-9])', re.I)


def _prepare(text):
    raw = str(text or '')
    raw = _PACKING_NUMBER.sub(' ', raw)
    raw = re.sub(r'(?i)\b(?:hts|origin)\b.*', ' ', raw)
    raw = re.sub(r'[\s_]+', '.', raw)
    return raw.casefold()


def identity(text):
    """The code, branch, name words, and leftover job numbers in one name."""
    folded = _prepare(text)
    codes = []
    consumed = set()
    for match in _CODE.finditer(folded):
        if match.group('pre'):
            code = match.group('pre') + match.group('a') + match.group('b')
            consumed.update({
                match.group('pre'), match.group('a'), match.group('b'),
                match.group('pre') + match.group('a'),
                match.group('a') + match.group('b'),
                code,
            })
        else:
            code = re.sub(r'\D', '', match.group('plain'))
            consumed.add(code)
        codes.append(code)
        consumed.add(re.sub(r'[^a-z0-9]+', '', match.group(0)))
    branches = []
    names = []
    numbers = []
    for token in re.findall(r'[a-z0-9]+', folded):
        if token in consumed:
            continue
        if token in BRANCHES:
            branches.append(token)
            continue
        if token in NOISE or len(token) < 2:
            continue
        if token.isdigit():
            if len(token) >= 4:
                numbers.append(token)
            continue
        names.append(token)
    return {
        'codes': tuple(sorted(set(codes))),
        'branches': tuple(sorted(set(branches))),
        'names': tuple(sorted(set(names))),
        'numbers': tuple(sorted(set(numbers))),
    }


def compare(left, right):
    """'exact' when only the formatting differs, 'possible' when a word differs, else ''."""
    first, second = identity(left), identity(right)
    if first['codes'] or second['codes']:
        if first['codes'] != second['codes']:
            return ''
        if set(first['branches']) and set(second['branches']) and set(first['branches']) != set(second['branches']):
            return ''
        if first['names'] == second['names'] and set(first['branches']) == set(second['branches']):
            return 'exact'
        return 'possible'
    if first['numbers'] != second['numbers']:
        return ''
    if not first['names'] and not first['numbers']:
        return ''
    if first['names'] == second['names']:
        return 'exact'
    if set(first['names']) & set(second['names']):
        return 'possible'
    return ''


def matches(left, right):
    """True only for an automatic match. Extra words are not automatic."""
    return compare(left, right) == 'exact'


def _signature(text):
    found = identity(text)
    return json.dumps({
        'codes': list(found['codes'] or found['numbers']),
        'branches': list(found['branches']),
        'names': list(found['names']),
    }, sort_keys=True)


def _decision_path():
    from storage import data_dir
    return os.path.join(data_dir(), 'job_name_decisions.json')


def _load_decisions():
    from storage import read_json
    rows = read_json(_decision_path(), [])
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _pair_id(customer_id, left, right):
    keys = sorted([_signature(left), _signature(right)])
    return f'{customer_id}\n{keys[0]}\n{keys[1]}'


def decision_for(customer_id, left, right):
    wanted = _pair_id(customer_id, left, right)
    for row in _load_decisions():
        if row.get('id') == wanted:
            return row.get('decision') or ''
    return ''


def remember_decision(customer_id, left, right, decision, user=None):
    """Remember that two names are the same job or different orders."""
    from datetime import datetime, timezone
    from storage import atomic_write_json, lock_for
    if decision not in {'same', 'different'}:
        return
    path = _decision_path()
    marker = _pair_id(customer_id, left, right)
    with lock_for(path):
        rows = _load_decisions()
        kept = [row for row in rows if row.get('id') != marker]
        kept.append({
            'id': marker,
            'customer_id': customer_id,
            'decision': decision,
            'left': str(left or ''),
            'right': str(right or ''),
            'at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            'by': (user or {}).get('email') or '',
        })
        atomic_write_json(path, kept)


def relation(customer_id, left, right):
    """exact, possible, or blank, after a remembered Different order or Same job answer."""
    level = compare(left, right)
    if not level:
        return ''
    decision = decision_for(customer_id, left, right) if customer_id else ''
    if decision == 'different':
        return ''
    if decision == 'same':
        return 'exact'
    return level


def same_name_set(orders, project_of):
    """True when every order carries the same name words, so they are one job."""
    found = []
    for order in orders or []:
        found.append(identity(project_of(order))['names'])
    return len(set(found)) <= 1


def describe(text):
    found = identity(text)
    parts = []
    if found['codes']:
        parts.append('job code ' + ', '.join(found['codes']))
    elif found['numbers']:
        parts.append('job number ' + ', '.join(found['numbers']))
    if found['branches']:
        parts.append('branch ' + ', '.join(branch.upper() for branch in found['branches']))
    if found['names']:
        parts.append('name ' + ' '.join(found['names']))
    return ', '.join(parts)
