"""Links between ERP orders and invoices that were recorded in QuickBooks.

The ERP does not create these invoices and does not write to QuickBooks.
One QuickBooks invoice can cover several orders. One order can sit on several invoices.
"""

import os
import re
from datetime import datetime, timezone

from storage import (
    atomic_write_json, data_dir, load_customers, load_invoices, load_orders,
    load_payments, lock_for, read_json, save_orders,
)


def _path():
    return os.path.join(data_dir(), 'qb_order_links.json')


def load_links():
    path = _path()
    with lock_for(path):
        rows = read_json(path, [])
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def save_links(rows):
    path = _path()
    with lock_for(path):
        atomic_write_json(path, rows)


def books_issuer(order):
    stored = str((order or {}).get('issuer') or '').strip().lower()
    if stored in {'us', 'ca'}:
        return stored
    return 'ca' if str((order or {}).get('currency') or 'usd').lower() == 'cad' else 'us'


def is_marked(order):
    manual = (order or {}).get('qb_manual')
    return isinstance(manual, dict) and bool(manual.get('at'))


def typed_numbers(order):
    manual = (order or {}).get('qb_manual') or {}
    found = []
    for value in manual.get('numbers') or []:
        text = str(value or '').strip()
        if text and text not in found:
            found.append(text)
    return found


def parse_numbers(text):
    parts = re.split(r'[,;\s]+', str(text or '').strip())
    found = []
    for part in parts:
        if part and part not in found:
            found.append(part)
    return found


def links_for_order(order_id):
    return [row for row in load_links() if row.get('order_id') == order_id]


def orders_for_invoice(invoice_id):
    return [row for row in load_links() if row.get('invoice_id') == invoice_id]


def linked_invoices(order_id):
    wanted = {row.get('invoice_id') for row in links_for_order(order_id)}
    if not wanted:
        return []
    return [row for row in load_invoices() if row.get('id') in wanted and not row.get('voided')]


def linked_orders(invoice_id):
    wanted = {row.get('order_id') for row in orders_for_invoice(invoice_id)}
    if not wanted:
        return []
    return [row for row in load_orders() if row.get('id') in wanted]


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def remember_link(order_id, invoice_id, by, auto=False, amount=None, reason=None, display_only=False):
    """Remember one link. A second save of the same pair does nothing new.

    When amount or reason is given, the stored line share for this order is updated.
    """
    rows = load_links()
    for row in rows:
        if row.get('order_id') == order_id and row.get('invoice_id') == invoice_id:
            changed = False
            if amount is not None:
                recorded = _money(amount)
                if row.get('amount') != recorded:
                    row['amount'] = recorded
                    changed = True
            if reason and row.get('reason') != reason:
                row['reason'] = reason
                changed = True
            if changed:
                save_links(rows)
            return False
    entry = {
        'order_id': order_id,
        'invoice_id': invoice_id,
        'at': _now(),
        'by': by or '',
        'auto': bool(auto),
    }
    if amount is not None:
        entry['amount'] = _money(amount)
    if reason:
        entry['reason'] = reason
    if display_only:
        entry['display_only'] = True
    rows.append(entry)
    save_links(rows)
    return True


def forget_order(order_id):
    rows = [row for row in load_links() if row.get('order_id') != order_id]
    save_links(rows)


def reassign_links(source_id, target_id):
    """Point this placeholder's QuickBooks links at the real order. Does not call QuickBooks."""
    rows = load_links()
    taken = {row.get('invoice_id') for row in rows if row.get('order_id') == target_id}
    kept = []
    for row in rows:
        if row.get('order_id') != source_id:
            kept.append(row)
            continue
        if row.get('invoice_id') in taken:
            continue
        moved = dict(row)
        moved['order_id'] = target_id
        kept.append(moved)
        taken.add(row.get('invoice_id'))
    save_links(kept)


def invoice_paid(invoice):
    from billing import invoice_status
    return invoice_status(invoice, load_payments()) == 'paid'


def any_paid(order_id):
    return any(invoice_paid(row) for row in linked_invoices(order_id))


def payment_view(order_id):
    from billing import invoice_balance
    invoices = linked_invoices(order_id)
    payments = load_payments()
    link_rows = links_for_order(order_id)
    amounts = {row.get('invoice_id'): row.get('amount') for row in link_rows}
    reasons = {row.get('invoice_id'): row.get('reason') or '' for row in link_rows}
    if not invoices:
        return {'pending': True, 'paid': False, 'balance': None, 'invoices': []}
    shown = []
    balance = 0.0
    for invoice in invoices:
        left = invoice_balance(invoice, payments)
        balance = round(balance + left, 2)
        shown.append({
            'id': invoice.get('id'),
            'number': invoice.get('qbo_doc_number') or invoice.get('number') or '',
            'invoice_date': invoice.get('invoice_date') or '',
            'total': invoice.get('total'),
            'balance': left,
            'amount': amounts.get(invoice.get('id')),
            'reason': reasons.get(invoice.get('id')) or '',
            'status': 'paid' if left <= 0.009 else ('partial' if left < float(invoice.get('total') or 0) else 'unpaid'),
            'memo': _memo(invoice),
        })
    return {
        'pending': False,
        'paid': balance <= 0.009,
        'balance': balance,
        'invoices': shown,
    }


def _memo(invoice):
    for line in (invoice or {}).get('lines') or (invoice or {}).get('items') or []:
        if isinstance(line, dict) and str(line.get('description') or line.get('name') or '').strip():
            return str(line.get('description') or line.get('name')).strip()
    return str((invoice or {}).get('reason') or '').strip()


def _doc_numbers(invoice):
    found = set()
    for value in ((invoice or {}).get('number'), (invoice or {}).get('qbo_doc_number')):
        text = str(value or '').strip().casefold()
        if text:
            found.add(text)
    return found


def normalize_job(text):
    """Ignore case, spaces, and dots so a job name still matches the QuickBooks line."""
    return re.sub(r'[\s.]+', '', str(text or '')).casefold()


def project_text(order):
    return str((order or {}).get('project') or (order or {}).get('job') or '')


def packing_numbers(order):
    found = []
    seen = set()
    for entry in (order or {}).get('packing_lists') or []:
        if not isinstance(entry, dict):
            continue
        number = str(entry.get('number') or '').strip()
        key = number.casefold()
        if not number or key in seen:
            continue
        seen.add(key)
        found.append(number)
    return found


def _money(value):
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _is_qb_invoice(invoice):
    if not isinstance(invoice, dict) or invoice.get('voided'):
        return False
    if invoice.get('doc_type') == 'credit_note':
        return False
    return invoice.get('source') == 'quickbooks' or bool(invoice.get('qbo_origin'))


def _line_text(line):
    if not isinstance(line, dict):
        return ''
    description = str(line.get('description') or '').strip()
    name = str(line.get('name') or '').strip()
    if description and name and description != name:
        return description
    return description or name


def _invoice_lines(invoice):
    rows = (invoice or {}).get('lines') or (invoice or {}).get('items') or []
    return [row for row in rows if isinstance(row, dict)]


def _packing_number_match(order, text):
    for number in packing_numbers(order):
        if len(number) < 6:
            continue
        if re.search(r'(?<![A-Za-z0-9])' + re.escape(number) + r'(?![A-Za-z0-9])', text, re.I):
            return True
    return False


def _line_matches(order, description):
    text = str(description or '')
    if not text.strip():
        return False
    if _job_match(order, text):
        return True
    return _packing_number_match(order, text)


def has_native_customer_invoice(order):
    """An invoice the ERP created for this order. QuickBooks copies and intercompany bills do not count."""
    order_id = (order or {}).get('id')
    if not order_id:
        return False
    for invoice in load_invoices():
        if not isinstance(invoice, dict) or invoice.get('voided'):
            continue
        if invoice.get('order_id') != order_id:
            continue
        if invoice.get('doc_type') == 'credit_note':
            continue
        if (invoice.get('kind') or 'customer') == 'intercompany':
            continue
        if invoice.get('source') == 'quickbooks' or invoice.get('qbo_origin'):
            continue
        return True
    return False


def _typed_number_matches(order, invoice):
    typed = {str(number).strip().casefold() for number in typed_numbers(order)}
    return bool(typed & _doc_numbers(invoice))


_LIST_TOKEN = re.compile(r'(?<![A-Za-z0-9])((?:D|XF)\d{6,})(?![A-Za-z0-9])', re.I)

_TOTALS_SPLIT = (
    'Split by order totals because packing lists are not uploaded on every order yet. '
    'The shares are portions of the QuickBooks line, not a currency conversion.'
)
_LIST_SPLIT = 'Split by the packing list numbers on the QuickBooks line.'
_LIST_EXCLUDED = (
    "This order's packing lists are not on that QuickBooks line, so it takes none of the line amount."
)


def order_invoiced_elsewhere(order, invoice_id=None):
    """True when this order was already billed by an ERP invoice or another QuickBooks invoice."""
    if has_native_customer_invoice(order):
        return True
    return any(row.get('invoice_id') != invoice_id for row in links_for_order(order.get('id')))


def _focus_job_orders(orders, text, invoice):
    import job_names
    return job_names.focus_replacement_orders(
        orders,
        text,
        lambda order: order_invoiced_elsewhere(order, invoice.get('id')),
        packing_numbers,
        lambda order: any(
            row.get('invoice_id') == invoice.get('id') for row in links_for_order(order.get('id'))
        ),
    )


def _job_match(order, text):
    import job_names
    return job_names.relation(order.get('customer_id'), project_text(order), text) == 'exact'


def _possible_match(order, text):
    import job_names
    return job_names.relation(order.get('customer_id'), project_text(order), text) == 'possible'


def possible_line_rows(invoice, orders=None):
    """Lines that might be an order, without linking anything."""
    if not _is_qb_invoice(invoice) or not manual_invoicing_enabled(invoice.get('customer_id')):
        return []
    if orders is None:
        orders = _candidate_orders(invoice.get('customer_id'))
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    rows = []
    for line in _invoice_lines(invoice):
        text = _line_text(line)
        if not str(text).strip():
            continue
        amount = _money(line.get('total') if line.get('total') is not None else line.get('amount'))
        for order in orders:
            if not _possible_match(order, text):
                continue
            rows.append({
                'order_id': order.get('id'),
                'project': project_text(order),
                'customer_id': invoice.get('customer_id'),
                'invoice_number': number,
                'invoice_id': invoice.get('id'),
                'description': text,
                'amount': amount,
                'reason': 'Possible match, confirm?',
            })
    return rows


def _line_list_tokens(text):
    found = []
    seen = set()
    for match in _LIST_TOKEN.finditer(str(text or '')):
        token = match.group(1)
        key = token.casefold()
        if key in seen:
            continue
        seen.add(key)
        found.append(token)
    return found


def _order_weight(order):
    return max(_money((order or {}).get('total')), 0.0)


def _allocate(amount, orders, weights):
    """Split a line so the shares sum to it. The last order keeps the remainder."""
    pairs = sorted(
        zip(orders, weights),
        key=lambda pair: (pair[0].get('id') is None, pair[0].get('id') or 0),
    )
    usable = []
    for _order, weight in pairs:
        try:
            value = float(weight or 0)
        except (TypeError, ValueError):
            value = 0.0
        usable.append(value if value > 0 else 0.0)
    if not pairs:
        return {}
    if sum(usable) <= 0:
        usable = [1.0] * len(pairs)
    total_w = sum(usable)
    cents = int(round(float(_money(amount)) * 100))
    shares = {}
    running = 0
    for index, (order, weight) in enumerate(zip((pair[0] for pair in pairs), usable)):
        if index == len(pairs) - 1:
            share_cents = cents - running
        else:
            share_cents = int((cents * weight) / total_w)
            running += share_cents
        shares[order.get('id')] = round(share_cents / 100.0, 2)
    return shares


def _split_line(orders, amount, text):
    """Share one QuickBooks line across every order that matched it.

    Job name alone is enough to link. Packing list numbers on the line change
    the shares only after every matched order has lists uploaded. Until then
    the line is split by order totals. One match keeps the whole line.
    """
    tokens = {token.casefold() for token in _line_list_tokens(text)}
    owned = {}
    for order in orders:
        numbers = {number.casefold() for number in packing_numbers(order)}
        owned[order.get('id')] = tokens & numbers
    if len(orders) == 1:
        order = orders[0]
        if _job_match(order, text):
            reason = 'Matched the job name on the QuickBooks line.'
        else:
            reason = 'Matched a packing list number on the QuickBooks line.'
        return {order.get('id'): _money(amount)}, {order.get('id'): reason}
    lists_uploaded = all(packing_numbers(order) for order in orders)
    owners = [order for order in orders if owned.get(order.get('id'))]
    reasons = {}
    if lists_uploaded and owners:
        shares = _allocate(amount, owners, [len(owned[order.get('id')]) for order in owners])
        for order in orders:
            oid = order.get('id')
            prefix = 'Matched the job name.' if _job_match(order, text) else 'Matched a packing list number.'
            if oid in shares:
                reasons[oid] = f'{prefix} {_LIST_SPLIT}'
            else:
                shares[oid] = 0.0
                reasons[oid] = f'{prefix} {_LIST_EXCLUDED}'
        return shares, reasons
    shares = _allocate(amount, orders, [_order_weight(order) for order in orders])
    for order in orders:
        prefix = 'Matched the job name.' if _job_match(order, text) else 'Matched a packing list number.'
        reasons[order.get('id')] = f'{prefix} {_TOTALS_SPLIT}'
    return shares, reasons


def _candidate_orders(customer_id):
    """Non-voided orders for this customer. Currency and company do not matter.

    A Canadian order can sit on a US QuickBooks invoice when the job name matches.
    Approved, made, sent, and delivered orders are all eligible.
    """
    found = []
    for order in load_orders():
        if not isinstance(order, dict):
            continue
        if order.get('customer_id') != customer_id:
            continue
        if str(order.get('status') or '') == 'voided':
            continue
        if order.get('legacy'):
            continue
        found.append(order)
    return found


def _note_link(order, text):
    log = list(order.get('changelog') or [])
    log.append({
        'at': _now(),
        'user': 'quickbooks',
        'changes': [{'field': 'invoice', 'action': 'kept', 'new': text}],
    })
    order['changelog'] = log


def _flag_conflict(order, invoice):
    invoice_id = invoice.get('id')
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '')
    previous = [row for row in (order.get('qb_conflicts') or []) if isinstance(row, dict)]
    for row in previous:
        if row.get('invoice_id') == invoice_id and row.get('number') == number:
            return False
    conflicts = [row for row in previous if row.get('invoice_id') != invoice_id]
    conflicts.append({
        'invoice_id': invoice_id,
        'number': number,
        'at': _now(),
        'reason': 'Possible double invoice. A QuickBooks line matches this order, and an ERP invoice already exists.',
    })
    order['qb_conflicts'] = conflicts
    return True


def _clear_conflict(order, invoice_id):
    previous = [row for row in (order.get('qb_conflicts') or []) if isinstance(row, dict)]
    kept = [row for row in previous if row.get('invoice_id') != invoice_id]
    if kept == previous:
        return False
    order['qb_conflicts'] = kept
    return True


def _link_sentence(number, amount, reason):
    detail = f' {reason}' if reason else ''
    return f'Linked QuickBooks invoice {number} (${_money(amount):.2f}).{detail} No ERP invoice was created.'


def _auto_mark(order, invoice, amount, reason):
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    order['qb_manual'] = {
        'at': _now(),
        'by': 'QuickBooks sync',
        'numbers': [number] if number else [],
        'auto': True,
        'amount': _money(amount),
    }
    _note_link(order, _link_sentence(number, amount, reason))


def _link_by_lines(invoice):
    """Match each line to orders of a customer who still invoices in QuickBooks.

    A job name matches on its own. Packing lists are not required, and the order
    can be in another currency or still Approved. Every order that shares that
    job name is linked. The line amount is split across them.
    Lines with no ERP order are left alone. They are the legacy jobs on the same invoice.
    An order that already has an ERP invoice is flagged and not linked.
    """
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    if not manual_invoicing_enabled(invoice.get('customer_id')):
        return [], [], [], [], []
    orders = _candidate_orders(invoice.get('customer_id'))
    amounts = {}
    reasons = {}
    matched = {}
    unmatched = []
    possible = []
    confirmations = []
    blocked = []
    for line in _invoice_lines(invoice):
        text = _line_text(line)
        if not str(text).strip():
            continue
        by_job = [order for order in orders if _job_match(order, text)]
        if by_job:
            focused, needs_choice = _focus_job_orders(by_job, text, invoice)
            if needs_choice:
                confirmations.append({
                    'invoice_number': number,
                    'invoice_id': invoice.get('id'),
                    'customer_id': invoice.get('customer_id'),
                    'description': text,
                    'amount': _money(line.get('total') if line.get('total') is not None else line.get('amount')),
                    'reason': 'Several newer orders with this job name are not invoiced yet. Choose one. The older invoiced order is left as it is.',
                    'orders': [
                        {
                            'order_id': order.get('id'),
                            'project': project_text(order),
                            'date': str(order.get('date') or '')[:10],
                        }
                        for order in focused
                    ],
                })
                continue
            by_job = focused
        suggested = [order for order in orders if _possible_match(order, text)]
        by_list = [
            order for order in orders
            if order not in by_job and order not in suggested and _packing_number_match(order, text)
        ]
        amount = _money(line.get('total') if line.get('total') is not None else line.get('amount'))
        for order in suggested:
            possible.append({
                'order_id': order.get('id'),
                'project': project_text(order),
                'customer_id': invoice.get('customer_id'),
                'invoice_number': number,
                'invoice_id': invoice.get('id'),
                'description': text,
                'amount': amount,
                'reason': 'Possible match, confirm?',
            })
        hits = by_job or ([] if suggested else by_list)
        if not hits:
            if suggested:
                continue
            unmatched.append({
                'invoice_number': number,
                'invoice_id': invoice.get('id'),
                'description': text,
                'amount': amount,
                'reason': 'No order for this customer has this job name or packing list number.',
            })
            continue
        linkable = []
        for order in hits:
            if has_native_customer_invoice(order) and not _typed_number_matches(order, invoice):
                blocked.append(order)
            else:
                linkable.append(order)
        if not linkable:
            continue
        shares, line_reasons = _split_line(linkable, amount, text)
        for order in linkable:
            oid = order.get('id')
            amounts[oid] = round(amounts.get(oid, 0.0) + shares.get(oid, 0.0), 2)
            reason = line_reasons.get(oid) or ''
            if reason and reason not in reasons.setdefault(oid, []):
                reasons[oid].append(reason)
            matched[oid] = order
    stored = load_orders()
    by_id = {row.get('id'): row for row in stored if isinstance(row, dict)}
    linked = []
    conflicts = []
    dirty = False
    seen_blocked = set()
    for order in blocked:
        oid = order.get('id')
        if oid in seen_blocked:
            continue
        seen_blocked.add(oid)
        current = by_id.get(oid)
        if not isinstance(current, dict):
            continue
        if _flag_conflict(current, invoice):
            dirty = True
        conflicts.append({
            'order_id': oid,
            'project': project_text(current),
            'invoice_number': number,
            'invoice_id': invoice.get('id'),
            'reason': 'Possible double invoice. A QuickBooks line matches this order, and an ERP invoice already exists.',
        })
    if not matched:
        covered, cover_dirty, covered_text = _mark_legacy_coverage(invoice, stored)
        dirty = dirty or cover_dirty
        if covered_text:
            unmatched = [row for row in unmatched if row.get('description') not in covered_text]
        if dirty:
            save_orders(stored)
        return covered, conflicts, unmatched, possible, confirmations
    before = {
        row.get('order_id'): row.get('amount')
        for row in load_links()
        if row.get('invoice_id') == invoice.get('id')
    }
    for oid, amount in amounts.items():
        current = by_id.get(oid)
        if not isinstance(current, dict):
            continue
        reason = ' '.join(reasons.get(oid) or [])
        if _clear_conflict(current, invoice.get('id')):
            dirty = True
        created = remember_link(
            oid, invoice.get('id'), 'quickbooks', auto=True, amount=amount, reason=reason,
        )
        amount_changed = oid in before and _money(before.get(oid)) != _money(amount)
        manual = current.get('qb_manual') if isinstance(current.get('qb_manual'), dict) else None
        if not is_marked(current):
            _auto_mark(current, invoice, amount, reason)
            dirty = True
        else:
            if manual and manual.get('auto') and manual.get('amount') != _money(amount):
                manual['amount'] = _money(amount)
                dirty = True
            if created or amount_changed:
                _note_link(current, _link_sentence(number, amount, reason))
                dirty = True
        if created:
            linked.append({
                'order_id': oid,
                'project': project_text(current),
                'invoice_number': number,
                'invoice_id': invoice.get('id'),
                'amount': amount,
                'reason': reason,
            })
    covered, cover_dirty, covered_text = _mark_legacy_coverage(invoice, stored)
    dirty = dirty or cover_dirty
    if covered_text:
        unmatched = [row for row in unmatched if row.get('description') not in covered_text]
    linked.extend(covered)
    if dirty:
        save_orders(stored)
    return linked, conflicts, unmatched, possible, confirmations


def _source_ids(order):
    found = []
    for value in (order or {}).get('leftover_of') or []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number not in found:
            found.append(number)
    return found


def _legacy_should_show(order, invoice, text, real_orders):
    """A legacy order displays the invoice, and is not given any of the line amount.

    A leftover does this only when the line is linked to the real order it came
    from. Rack numbers are ignored. A newer uninvoiced ERP order keeps a new
    invoice; the older leftover is not added to that invoice.
    """
    if not _job_match(order, text):
        return False
    focused, needs_choice = _focus_job_orders(real_orders, text, invoice) if real_orders else ([], False)
    if needs_choice:
        return False
    owner_ids = {row.get('id') for row in focused} if real_orders else set()
    narrowed = bool(real_orders) and owner_ids != {row.get('id') for row in real_orders}
    if order.get('packing_leftover'):
        sources = set(_source_ids(order))
        if not sources:
            return False
        linked_here = {
            row.get('order_id') for row in load_links()
            if row.get('invoice_id') == invoice.get('id')
        }
        if not (sources & linked_here):
            return False
        if owner_ids and not (sources & owner_ids):
            return False
        return True
    return not narrowed


def _legacy_cover_reason(order, invoice):
    sources = _source_ids(order)
    linked_here = {
        row.get('order_id') for row in load_links()
        if row.get('invoice_id') == invoice.get('id')
    }
    mine = [number for number in sources if number in linked_here]
    if mine:
        label = ', '.join(str(number) for number in mine)
        return (
            f'This invoice is linked to order {label}. '
            'This leftover is the same job, so it is shown as invoiced. No amount is assigned here'
        )
    return (
        'This QuickBooks invoice matches this job. '
        'Legacy orders are shown as invoiced and are not given a share of the line'
    )


def _display_sentence(number, reason):
    prefix = f'QuickBooks invoice {number} covers this job.' if number else 'A QuickBooks invoice covers this job.'
    return f'{prefix} {reason} No ERP invoice was created.'


def _note_display_only(order, invoice, reason):
    """Mark the order invoiced for display. The link stores no line amount."""
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    manual = order.get('qb_manual') if isinstance(order.get('qb_manual'), dict) else None
    if not manual or not manual.get('at'):
        order['qb_manual'] = {
            'at': _now(),
            'by': 'QuickBooks sync',
            'numbers': [number] if number else [],
            'auto': True,
            'display_only': True,
        }
        _note_link(order, _display_sentence(number, reason))
        return True
    numbers = [str(value).strip() for value in (manual.get('numbers') or []) if str(value).strip()]
    if number and number not in numbers:
        numbers.append(number)
        manual['numbers'] = numbers
        _note_link(order, _display_sentence(number, reason))
        return True
    return False


def _mark_legacy_coverage(invoice, orders):
    """Show a matching legacy order as invoiced without taking any of the line amount.

    Does not call QuickBooks. Does not read rack numbers from the invoice.
    """
    if not manual_invoicing_enabled(invoice.get('customer_id')):
        return [], False, set()
    customer_id = invoice.get('customer_id')
    legacies = []
    reals = []
    for order in orders or []:
        if not isinstance(order, dict) or order.get('customer_id') != customer_id:
            continue
        if str(order.get('status') or '') == 'voided':
            continue
        if order.get('legacy'):
            legacies.append(order)
        else:
            reals.append(order)
    if not legacies:
        return [], False, set()
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    covered = []
    covered_text = set()
    dirty = False
    for line in _invoice_lines(invoice):
        text = _line_text(line)
        if not str(text).strip():
            continue
        line_reals = [order for order in reals if _job_match(order, text)]
        for order in legacies:
            if not _legacy_should_show(order, invoice, text, line_reals):
                continue
            reason = _legacy_cover_reason(order, invoice)
            created = remember_link(
                order.get('id'), invoice.get('id'), 'quickbooks', auto=True,
                reason=reason, display_only=True,
            )
            if _note_display_only(order, invoice, reason):
                dirty = True
            if created:
                dirty = True
                covered.append({
                    'order_id': order.get('id'),
                    'project': project_text(order),
                    'invoice_number': number,
                    'invoice_id': invoice.get('id'),
                    'amount': None,
                    'reason': reason,
                })
            covered_text.add(text)
    return covered, dirty, covered_text


def acknowledge_legacy_coverage(customer_id=None):
    """Apply legacy invoice display to stored QuickBooks invoices. Does not call QuickBooks."""
    orders = load_orders()
    dirty = False
    for invoice in load_invoices():
        if not _is_qb_invoice(invoice):
            continue
        if customer_id and invoice.get('customer_id') != customer_id:
            continue
        _covered, changed, _text = _mark_legacy_coverage(invoice, orders)
        dirty = dirty or changed
    if dirty:
        save_orders(orders)
    return dirty


def _link_marked_by_number(invoice):
    numbers = _doc_numbers(invoice)
    if not numbers:
        return []
    issuer = invoice.get('issuer') or 'us'
    linked = []
    for order in load_orders():
        if not isinstance(order, dict) or not is_marked(order):
            continue
        if order.get('customer_id') != invoice.get('customer_id'):
            continue
        if books_issuer(order) != issuer:
            continue
        if not _typed_number_matches(order, invoice):
            continue
        if any(row.get('invoice_id') == invoice.get('id') for row in links_for_order(order.get('id'))):
            continue
        if remember_link(
            order.get('id'), invoice.get('id'), 'quickbooks', auto=True,
            reason='Matched the invoice number typed on the order.',
        ):
            linked.append({
                'order_id': order.get('id'),
                'project': project_text(order),
                'invoice_number': str(invoice.get('qbo_doc_number') or invoice.get('number') or ''),
                'invoice_id': invoice.get('id'),
                'amount': None,
                'reason': 'Matched the invoice number typed on the order.',
            })
    return linked


def _voided_name_hits(invoice):
    """Voided orders whose job name is on a line. They stay unlinked."""
    if not manual_invoicing_enabled(invoice.get('customer_id')):
        return []
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    found = []
    for order in load_orders():
        if not isinstance(order, dict):
            continue
        if order.get('customer_id') != invoice.get('customer_id'):
            continue
        if str(order.get('status') or '') != 'voided':
            continue
        for line in _invoice_lines(invoice):
            if _line_matches(order, _line_text(line)):
                found.append({
                    'order_id': order.get('id'),
                    'project': project_text(order),
                    'invoice_number': number,
                    'reason': 'This order is voided, so it was not linked.',
                })
                break
    return found


def _unlinked_orders(conflict_ids):
    """Orders for a manual-QuickBooks customer that no synced line claimed."""
    qb_customers = set()
    for invoice in load_invoices():
        if _is_qb_invoice(invoice) and manual_invoicing_enabled(invoice.get('customer_id')):
            qb_customers.add(invoice.get('customer_id'))
    skipped = []
    for order in load_orders():
        if not isinstance(order, dict):
            continue
        customer_id = order.get('customer_id')
        if customer_id not in qb_customers:
            continue
        order_id = order.get('id')
        if links_for_order(order_id):
            continue
        if order_id in conflict_ids or any(isinstance(row, dict) for row in (order.get('qb_conflicts') or [])):
            continue
        if str(order.get('status') or '') == 'voided':
            continue
        project = normalize_job(project_text(order))
        if len(project) < 6 and not packing_numbers(order):
            reason = 'The job name is too short to match a QuickBooks line, and this order has no packing list number.'
        else:
            reason = 'No synced QuickBooks line contains this job name or packing list number.'
        skipped.append({
            'order_id': order_id,
            'project': project_text(order),
            'reason': reason,
        })
    return skipped


def _dedupe_rows(rows, key):
    found = []
    seen = set()
    for row in rows or []:
        marker = row.get(key)
        if marker in seen:
            continue
        seen.add(marker)
        found.append(row)
    return found


def _match_rows():
    invoices = {row.get('id'): row for row in load_invoices() if _is_qb_invoice(row)}
    orders = {row.get('id'): row for row in load_orders() if isinstance(row, dict)}
    found = []
    for link in load_links():
        invoice = invoices.get(link.get('invoice_id'))
        if not invoice:
            continue
        order = orders.get(link.get('order_id')) or {}
        found.append({
            'order_id': link.get('order_id'),
            'project': project_text(order),
            'invoice_number': str(invoice.get('qbo_doc_number') or invoice.get('number') or ''),
            'invoice_id': invoice.get('id'),
            'amount': link.get('amount'),
            'reason': link.get('reason') or '',
        })
    found.sort(key=lambda row: (str(row.get('invoice_number') or ''), row.get('order_id') or 0))
    return found


def _clip(text, limit=80):
    raw = str(text or '').strip()
    if len(raw) <= limit:
        return raw
    return raw[:limit - 3] + '...'


def _report_text(matches, unmatched_lines, skipped, conflicts, possible=None, confirmations=None):
    parts = []
    if matches:
        bits = []
        for row in matches:
            amount = row.get('amount')
            money = '' if amount is None else f" ${float(amount):.2f}"
            why = f" — {row['reason']}" if row.get('reason') else ''
            bits.append(f"{row.get('project') or row.get('order_id')}{money}{why}")
        parts.append('Matched ' + '; '.join(bits) + '.')
    else:
        parts.append('No QuickBooks links.')
    if unmatched_lines:
        bits = [
            f"{_clip(row.get('description'))} — {row.get('reason')}"
            for row in unmatched_lines
        ]
        parts.append('Not matched: ' + '; '.join(bits) + '.')
    if skipped:
        shown = skipped[:8]
        bits = [f"{row.get('project') or row.get('order_id')} — {row.get('reason')}" for row in shown]
        extra = len(skipped) - len(shown)
        more = f'; and {extra} more' if extra else ''
        parts.append('Not linked: ' + '; '.join(bits) + more + '.')
    if conflicts:
        bits = [
            f"{row.get('project') or row.get('order_id')} — {row.get('reason') or 'Possible double invoice.'}"
            for row in conflicts
        ]
        parts.append('Possible double invoice: ' + '; '.join(bits) + '.')
    if possible:
        bits = [
            f"{row.get('project') or row.get('order_id')} — { _clip(row.get('description')) }"
            for row in possible
        ]
        parts.append('Possible match, confirm? ' + '; '.join(bits) + '.')
    if confirmations:
        bits = []
        for row in confirmations:
            names = ', '.join(
                f"order {item.get('order_id')} {item.get('project') or ''}".strip()
                for item in (row.get('orders') or [])
            )
            bits.append(f"{_clip(row.get('description'))} — {names}")
        parts.append('Choose the uninvoiced order: ' + '; '.join(bits) + '.')
    return ' '.join(parts)


def attach_synced_invoice(invoice):
    """Link a synced QuickBooks invoice to this customer's orders. Does not call QuickBooks.

    A typed invoice number still links an order that was marked by hand.
    A line description links every non-voided order whose job name is on the line,
    even when that order has no packing list and uses another currency.
    The customer must still use manual QuickBooks invoicing.
    """
    if not _is_qb_invoice(invoice):
        return {
            'linked': [], 'conflicts': [], 'unmatched_lines': [], 'skipped_orders': [],
            'possible': [], 'confirmations': [],
        }
    by_line, conflicts, unmatched, possible, confirmations = _link_by_lines(invoice)
    by_number = _link_marked_by_number(invoice)
    seen = {row.get('order_id') for row in by_line}
    linked = list(by_line)
    for row in by_number:
        if row.get('order_id') not in seen:
            linked.append(row)
    return {
        'linked': linked,
        'conflicts': conflicts,
        'unmatched_lines': unmatched,
        'skipped_orders': _voided_name_hits(invoice),
        'possible': possible,
        'confirmations': confirmations,
    }


def recheck_all():
    """Match stored QuickBooks invoices to orders. Does not call QuickBooks."""
    linked = []
    conflicts = []
    unmatched = []
    skipped = []
    possible = []
    confirmations = []
    checked = 0
    for invoice in load_invoices():
        if not _is_qb_invoice(invoice):
            continue
        checked += 1
        result = attach_synced_invoice(invoice)
        linked.extend(result.get('linked') or [])
        conflicts.extend(result.get('conflicts') or [])
        unmatched.extend(result.get('unmatched_lines') or [])
        skipped.extend(result.get('skipped_orders') or [])
        possible.extend(result.get('possible') or [])
        confirmations.extend(result.get('confirmations') or [])
    conflict_ids = {row.get('order_id') for row in conflicts}
    skipped.extend(_unlinked_orders(conflict_ids))
    skipped = _dedupe_rows(skipped, 'order_id')
    skipped.sort(key=lambda row: row.get('order_id') or 0)
    conflicts = _dedupe_rows(conflicts, 'order_id')
    matches = _match_rows()
    return {
        'checked': checked,
        'linked': linked,
        'conflicts': conflicts,
        'matches': matches,
        'unmatched_lines': unmatched,
        'skipped_orders': skipped,
        'possible': possible,
        'confirmations': confirmations,
        'report': _report_text(matches, unmatched, skipped, conflicts, possible, confirmations),
    }


def replacement_prompts():
    """Same-name orders that need a person to choose. Does not link anything."""
    found = []
    for invoice in load_invoices():
        if not _is_qb_invoice(invoice) or not manual_invoicing_enabled(invoice.get('customer_id')):
            continue
        number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
        orders = _candidate_orders(invoice.get('customer_id'))
        for line in _invoice_lines(invoice):
            text = _line_text(line)
            if not str(text).strip():
                continue
            by_job = [order for order in orders if _job_match(order, text)]
            if not by_job:
                continue
            focused, needs_choice = _focus_job_orders(by_job, text, invoice)
            if not needs_choice:
                continue
            found.append({
                'invoice_number': number,
                'invoice_id': invoice.get('id'),
                'customer_id': invoice.get('customer_id'),
                'description': text,
                'amount': _money(line.get('total') if line.get('total') is not None else line.get('amount')),
                'reason': 'Several newer orders with this job name are not invoiced yet. Choose one. The older invoiced order is left as it is.',
                'orders': [
                    {
                        'order_id': order.get('id'),
                        'project': project_text(order),
                        'date': str(order.get('date') or '')[:10],
                    }
                    for order in focused
                ],
            })
    return found


def choices_for_order(order):
    """Synced QuickBooks invoices for this customer and issuing company."""
    if not isinstance(order, dict):
        return []
    issuer = books_issuer(order)
    customer_id = order.get('customer_id')
    already = {row.get('invoice_id') for row in links_for_order(order.get('id'))}
    from billing import invoice_balance
    payments = load_payments()
    rows = []
    for invoice in load_invoices():
        if not isinstance(invoice, dict) or invoice.get('voided'):
            continue
        if invoice.get('customer_id') != customer_id:
            continue
        if (invoice.get('issuer') or 'us') != issuer:
            continue
        if invoice.get('source') != 'quickbooks' and not invoice.get('qbo_origin') and not invoice.get('qbo_id'):
            continue
        if document_is_credit(invoice):
            continue
        left = invoice_balance(invoice, payments)
        rows.append({
            'id': invoice.get('id'),
            'number': invoice.get('qbo_doc_number') or invoice.get('number') or '',
            'invoice_date': invoice.get('invoice_date') or '',
            'total': invoice.get('total'),
            'balance': left,
            'currency': invoice.get('currency') or 'usd',
            'memo': _memo(invoice),
            'linked': invoice.get('id') in already,
        })
    rows.sort(key=lambda row: (str(row.get('invoice_date') or ''), row.get('id') or 0), reverse=True)
    return rows


def document_is_credit(invoice):
    return (invoice or {}).get('doc_type') == 'credit_note'


def manual_invoicing_enabled(customer_id):
    customer = load_customers().get(customer_id or '') or {}
    return bool(customer.get('qb_manual_invoicing'))


def pending_orders(orders):
    """Marked invoiced in QuickBooks, and not linked to an invoice yet.

    Only customers who still have the temporary switch on are listed.
    """
    found = []
    for order in orders or []:
        if not isinstance(order, dict) or not is_marked(order):
            continue
        if not manual_invoicing_enabled(order.get('customer_id')):
            continue
        if links_for_order(order.get('id')):
            continue
        found.append(order)
    found.sort(key=lambda row: str((row.get('qb_manual') or {}).get('at') or ''))
    return found
