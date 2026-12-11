"""Links between ERP orders and invoices that were recorded in QuickBooks.

The ERP does not create these invoices and does not write to QuickBooks.
One QuickBooks invoice can cover several orders. One order can sit on several invoices.
"""

import os
import re
from datetime import datetime, timezone

from storage import (
    atomic_write_json, data_dir, load_customers, load_invoices, load_orders,
    load_payments, lock_for, read_json,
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


def remember_link(order_id, invoice_id, by, auto=False):
    """Remember one link. A second save of the same pair does nothing."""
    rows = load_links()
    for row in rows:
        if row.get('order_id') == order_id and row.get('invoice_id') == invoice_id:
            return False
    rows.append({
        'order_id': order_id,
        'invoice_id': invoice_id,
        'at': _now(),
        'by': by or '',
        'auto': bool(auto),
    })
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


def attach_synced_invoice(invoice):
    """Link a synced QuickBooks invoice to orders that were marked with its number."""
    if not isinstance(invoice, dict) or invoice.get('voided'):
        return []
    if invoice.get('source') != 'quickbooks' and not invoice.get('qbo_origin'):
        return []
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
        typed = {str(number).strip().casefold() for number in typed_numbers(order)}
        if not typed & numbers:
            continue
        if remember_link(order.get('id'), invoice.get('id'), 'quickbooks', auto=True):
            linked.append(order.get('id'))
    return linked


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
