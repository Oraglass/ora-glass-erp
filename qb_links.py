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


def remember_link(order_id, invoice_id, by, auto=False, amount=None):
    """Remember one link. A second save of the same pair does nothing new.

    When amount is given, the stored line amount for this order is updated.
    """
    rows = load_links()
    for row in rows:
        if row.get('order_id') == order_id and row.get('invoice_id') == invoice_id:
            if amount is not None:
                recorded = _money(amount)
                if row.get('amount') != recorded:
                    row['amount'] = recorded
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
    rows.append(entry)
    save_links(rows)
    return True


def forget_order(order_id):
    rows = [row for row in load_links() if row.get('order_id') != order_id]
    save_links(rows)


def invoice_paid(invoice):
    from billing import invoice_status
    return invoice_status(invoice, load_payments()) == 'paid'


def any_paid(order_id):
    return any(invoice_paid(row) for row in linked_invoices(order_id))


def payment_view(order_id):
    from billing import invoice_balance
    invoices = linked_invoices(order_id)
    payments = load_payments()
    amounts = {
        row.get('invoice_id'): row.get('amount')
        for row in links_for_order(order_id)
    }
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


def _line_matches(order, description):
    text = str(description or '')
    if not text.strip():
        return False
    project = normalize_job(project_text(order))
    if len(project) >= 6 and project in normalize_job(text):
        return True
    for number in packing_numbers(order):
        if len(number) < 6:
            continue
        if re.search(r'(?<![A-Za-z0-9])' + re.escape(number) + r'(?![A-Za-z0-9])', text, re.I):
            return True
    return False


def _prefer_specific(matches):
    """A shorter job name inside a longer one does not take that line."""
    kept = []
    for order in matches:
        project = normalize_job(project_text(order))
        covered = False
        for other in matches:
            if other.get('id') == order.get('id'):
                continue
            longer = normalize_job(project_text(other))
            if project and longer and len(longer) > len(project) and project in longer:
                covered = True
                break
        if not covered:
            kept.append(order)
    return kept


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


def _candidate_orders(customer_id, issuer):
    found = []
    for order in load_orders():
        if not isinstance(order, dict):
            continue
        if order.get('customer_id') != customer_id:
            continue
        if str(order.get('status') or '') == 'voided':
            continue
        if books_issuer(order) != (issuer or 'us'):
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


def _auto_mark(order, invoice, amount):
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    order['qb_manual'] = {
        'at': _now(),
        'by': 'QuickBooks sync',
        'numbers': [number] if number else [],
        'auto': True,
        'amount': _money(amount),
    }
    label = f'{_money(amount):.2f}'
    _note_link(
        order,
        f'Linked QuickBooks invoice {number} (${label}) from the line description. No ERP invoice was created.',
    )


def _link_by_lines(invoice):
    """Match each line to orders of a customer who still invoices in QuickBooks.

    Lines with no ERP order are left alone. They are the legacy jobs on the same invoice.
    An order that already has an ERP invoice is flagged and not linked.
    """
    if not manual_invoicing_enabled(invoice.get('customer_id')):
        return [], []
    orders = _candidate_orders(invoice.get('customer_id'), invoice.get('issuer') or 'us')
    if not orders:
        return [], []
    amounts = {}
    matched = {}
    for line in _invoice_lines(invoice):
        text = _line_text(line)
        hits = _prefer_specific([order for order in orders if _line_matches(order, text)])
        amount = _money(line.get('total') if line.get('total') is not None else line.get('amount'))
        for order in hits:
            oid = order.get('id')
            amounts[oid] = round(amounts.get(oid, 0.0) + amount, 2)
            matched[oid] = order
    if not matched:
        return [], []
    stored = load_orders()
    by_id = {row.get('id'): row for row in stored if isinstance(row, dict)}
    linked = []
    conflicts = []
    dirty = False
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    for oid, amount in amounts.items():
        current = by_id.get(oid)
        if not isinstance(current, dict):
            continue
        if has_native_customer_invoice(current) and not _typed_number_matches(current, invoice):
            if _flag_conflict(current, invoice):
                dirty = True
            conflicts.append({
                'order_id': oid,
                'project': project_text(current),
                'invoice_number': number,
                'invoice_id': invoice.get('id'),
            })
            continue
        if _clear_conflict(current, invoice.get('id')):
            dirty = True
        created = remember_link(oid, invoice.get('id'), 'quickbooks', auto=True, amount=amount)
        if not is_marked(current):
            _auto_mark(current, invoice, amount)
            dirty = True
        elif created:
            _note_link(current, f'Linked QuickBooks invoice {number} (${amount:.2f}) from the line description.')
            dirty = True
        if created:
            linked.append({
                'order_id': oid,
                'project': project_text(current),
                'invoice_number': number,
                'invoice_id': invoice.get('id'),
                'amount': amount,
            })
    if dirty:
        save_orders(stored)
    return linked, conflicts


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
        if remember_link(order.get('id'), invoice.get('id'), 'quickbooks', auto=True):
            linked.append({
                'order_id': order.get('id'),
                'project': project_text(order),
                'invoice_number': str(invoice.get('qbo_doc_number') or invoice.get('number') or ''),
                'invoice_id': invoice.get('id'),
                'amount': None,
            })
    return linked


def attach_synced_invoice(invoice):
    """Link a synced QuickBooks invoice to this customer's orders. Does not call QuickBooks.

    A typed invoice number still links an order that was marked by hand.
    A line description links an order when it contains that order's job name
    or one of its packing list numbers, and the customer still uses manual QuickBooks invoicing.
    """
    if not _is_qb_invoice(invoice):
        return {'linked': [], 'conflicts': []}
    by_line, conflicts = _link_by_lines(invoice)
    by_number = _link_marked_by_number(invoice)
    seen = {row.get('order_id') for row in by_line}
    linked = list(by_line)
    for row in by_number:
        if row.get('order_id') not in seen:
            linked.append(row)
    return {'linked': linked, 'conflicts': conflicts}


def recheck_all():
    """Match stored QuickBooks invoices to orders. Does not call QuickBooks."""
    linked = []
    conflicts = []
    checked = 0
    for invoice in load_invoices():
        if not _is_qb_invoice(invoice):
            continue
        checked += 1
        result = attach_synced_invoice(invoice)
        linked.extend(result.get('linked') or [])
        conflicts.extend(result.get('conflicts') or [])
    return {'checked': checked, 'linked': linked, 'conflicts': conflicts}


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
