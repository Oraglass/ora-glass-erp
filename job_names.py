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


_decision_cache = {}


def _load_decisions():
    """Read the remembered answers once per file until someone saves a new one."""
    path = _decision_path()
    cached = _decision_cache.get(path)
    if cached is not None:
        return cached
    from storage import read_json
    rows = read_json(path, [])
    if not isinstance(rows, list):
        rows = []
    stored = [row for row in rows if isinstance(row, dict)]
    _decision_cache[path] = stored
    return stored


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
    from storage import read_json
    path = _decision_path()
    marker = _pair_id(customer_id, left, right)
    with lock_for(path):
        rows = read_json(path, [])
        if not isinstance(rows, list):
            rows = []
        kept = [row for row in rows if isinstance(row, dict) and row.get('id') != marker]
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
    _decision_cache[path] = kept


_PACKING_TOKEN = re.compile(r'(?<![a-z0-9])((?:d|xf)\d{6,})(?![a-z0-9])', re.I)


def order_rank(order):
    """Older orders sort first. The date leads, then the order id."""
    day = str((order or {}).get('date') or (order or {}).get('approved_at') or '')[:10]
    try:
        number = int((order or {}).get('id') or 0)
    except (TypeError, ValueError):
        number = 0
    return (day, number)


def packing_tokens(text):
    found = []
    seen = set()
    for match in _PACKING_TOKEN.finditer(str(text or '')):
        token = match.group(1).casefold()
        if token in seen:
            continue
        seen.add(token)
        found.append(token)
    return found


def focus_replacement_orders(orders, line_text, is_invoiced, packing_numbers, already_chosen=None):
    """Send a new invoice or packing list to the newer order that is not invoiced yet.

    Returns (chosen, needs_confirmation). When this is not a replacement of an
    already invoiced order, chosen is the original list and nothing is asked.
    Several newer uninvoiced orders are not guessed: a packing-list number on
    the line can pick one, otherwise needs_confirmation is true and chosen is
    those newer orders.
    """
    rows = [order for order in orders or [] if isinstance(order, dict)]
    if already_chosen:
        linked_here = [order for order in rows if already_chosen(order)]
        if linked_here:
            return linked_here, False
    invoiced = [order for order in rows if is_invoiced(order)]
    if not invoiced:
        return rows, False
    newest = max(invoiced, key=order_rank)
    fresh = [order for order in rows if order not in invoiced and order_rank(order) > order_rank(newest)]
    if not fresh:
        return rows, False
    if already_chosen:
        chosen = [order for order in fresh if already_chosen(order)]
        if len(chosen) == 1:
            return chosen, False
    if len(fresh) == 1:
        return fresh, False
    tokens = set(packing_tokens(line_text))
    owners = []
    for order in fresh:
        numbers = {str(number or '').strip().casefold() for number in (packing_numbers(order) or [])}
        if tokens & numbers:
            owners.append(order)
    if len(owners) == 1:
        return owners, False
    return fresh, True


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
