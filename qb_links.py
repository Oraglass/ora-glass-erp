"""Links between ERP orders and invoices that were recorded in QuickBooks.

The ERP does not create these invoices and does not write to QuickBooks.
One QuickBooks invoice can cover several orders. One order can sit on several invoices.
"""

import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

from storage import (
    atomic_write_json, data_dir, load_customers as _load_customers_disk,
    load_invoices as _load_invoices_disk, load_orders as _load_orders_disk,
    load_payments, lock_for, read_json, save_orders as _save_orders_disk,
)


def _path():
    return os.path.join(data_dir(), 'qb_order_links.json')


class _Books:
    """One in-memory copy of the files a recheck reads over and over.

    The pass mutates these lists and writes each file once at the end.
    Indexes are rebuilt only after a write, never by rereading JSON.
    """

    def __init__(self):
        self.orders = _load_orders_disk()
        self.invoices = _load_invoices_disk()
        self.links = _read_links_disk()
        self.choices = _read_choices_disk()
        self.customers = _load_customers_disk()
        self.orders_dirty = False
        self.links_dirty = False
        self.link_by_order = None
        self.link_by_invoice = None
        self.candidates = None
        self.invoices_by_id = None
        self.qb_by_customer = None
        self.native_ids = None
        self.choice_map = None
        self.job_level = {}
        self.orders_by_sig = None
        self.orders_by_pack = None
        self.lines_by_sig = None
        self.lines_by_pack = None
        self.sig_aliases = None


_tls = threading.local()


def _books():
    return getattr(_tls, 'books', None)


def _flush_books(books):
    """Write dirty files one at a time. Do not hold one file's lock across another."""
    if books.orders_dirty:
        _save_orders_disk(books.orders)
        books.orders_dirty = False
    if books.links_dirty:
        _write_links_disk(books.links)
        books.links_dirty = False


@contextmanager
def open_books():
    """Read orders, invoices, and links once. Nested calls share that copy."""
    with _open_books() as books:
        yield books


@contextmanager
def _open_books():
    current = _books()
    if current is not None:
        yield current
        return
    books = _Books()
    _tls.books = books
    try:
        yield books
    finally:
        try:
            _flush_books(books)
        finally:
            _tls.books = None


def load_orders():
    books = _books()
    if books is not None:
        return books.orders
    return _load_orders_disk()


def save_orders(orders):
    books = _books()
    if books is not None:
        books.orders = orders
        books.orders_dirty = True
        return
    _save_orders_disk(orders)


def load_invoices():
    books = _books()
    if books is not None:
        return books.invoices
    return _load_invoices_disk()


def load_customers():
    books = _books()
    if books is not None:
        return books.customers
    return _load_customers_disk()


def _read_links_disk():
    path = _path()
    with lock_for(path):
        rows = read_json(path, [])
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _write_links_disk(rows):
    path = _path()
    with lock_for(path):
        atomic_write_json(path, rows)


def load_links():
    books = _books()
    if books is not None:
        return books.links
    return _read_links_disk()


def save_links(rows):
    books = _books()
    if books is not None:
        books.links = rows
        books.links_dirty = True
        books.link_by_order = None
        books.link_by_invoice = None
        return
    _write_links_disk(rows)


def _ensure_link_index(books):
    if books.link_by_order is not None:
        return
    by_order = {}
    by_invoice = {}
    for row in books.links:
        by_order.setdefault(row.get('order_id'), []).append(row)
        by_invoice.setdefault(row.get('invoice_id'), []).append(row)
    books.link_by_order = by_order
    books.link_by_invoice = by_invoice


def _ensure_invoice_index(books):
    if books.invoices_by_id is not None:
        return
    books.invoices_by_id = {row.get('id'): row for row in books.invoices if isinstance(row, dict)}
    native = set()
    grouped = {}
    for invoice in books.invoices:
        if not isinstance(invoice, dict):
            continue
        if (
            not invoice.get('voided')
            and invoice.get('doc_type') != 'credit_note'
            and (invoice.get('kind') or 'customer') != 'intercompany'
            and invoice.get('source') != 'quickbooks'
            and not invoice.get('qbo_origin')
            and invoice.get('order_id')
        ):
            native.add(invoice.get('order_id'))
        if _is_qb_invoice(invoice) and manual_invoicing_enabled(invoice.get('customer_id')):
            grouped.setdefault(invoice.get('customer_id'), []).append(invoice)
    for rows in grouped.values():
        rows.sort(key=lambda invoice: (_day(invoice.get('invoice_date')) or '9999', invoice.get('id') or 0))
    books.native_ids = native
    books.qb_by_customer = grouped


def _ensure_candidate_index(books):
    if books.candidates is not None:
        return
    grouped = {}
    for order in books.orders:
        if not isinstance(order, dict):
            continue
        if order.get('customer_id') is None:
            continue
        if str(order.get('status') or '') == 'voided' or order.get('legacy'):
            continue
        grouped.setdefault(order.get('customer_id'), []).append(order)
    books.candidates = grouped


def _ensure_job_index(books):
    """Group orders and invoice lines by job words so a recheck does not compare every pair."""
    if books.orders_by_sig is not None and books.lines_by_sig is not None:
        return
    import job_names
    if books.sig_aliases is None:
        aliases = {}
        for row in job_names._load_decisions():
            if row.get('decision') != 'same':
                continue
            parts = str(row.get('id') or '').split('\n')
            if len(parts) != 3:
                continue
            customer_id, left, right = parts
            aliases.setdefault((customer_id, left), set()).add(right)
            aliases.setdefault((customer_id, right), set()).add(left)
        books.sig_aliases = aliases
    if books.orders_by_sig is None:
        by_sig = {}
        by_pack = {}
        for order in books.orders:
            if not isinstance(order, dict):
                continue
            if str(order.get('status') or '') == 'voided' or order.get('legacy'):
                continue
            customer_id = order.get('customer_id')
            project = project_text(order)
            signature = job_names._signature(project)
            by_sig.setdefault((customer_id, signature), []).append(order)
            found = job_names.identity(project)
            for token in list(found['codes']) + list(found['names']):
                by_sig.setdefault((customer_id, 't:' + token), []).append(order)
            for number in packing_numbers(order):
                by_pack.setdefault((customer_id, str(number).casefold()), []).append(order)
        books.orders_by_sig = by_sig
        books.orders_by_pack = by_pack
    if books.lines_by_sig is None:
        _ensure_invoice_index(books)
        by_sig = {}
        by_pack = {}
        for customer_id, invoices in books.qb_by_customer.items():
            for invoice in invoices:
                for line in _invoice_lines(invoice):
                    text = _line_text(line)
                    if not text:
                        continue
                    row = (invoice, text, _line_amount(line))
                    signature = job_names._signature(text)
                    by_sig.setdefault((customer_id, signature), []).append(row)
                    found = job_names.identity(text)
                    for token in list(found['codes']) + list(found['names']):
                        by_sig.setdefault((customer_id, 't:' + token), []).append(row)
                    for token in job_names.packing_tokens(text):
                        by_pack.setdefault((customer_id, token), []).append(row)
        books.lines_by_sig = by_sig
        books.lines_by_pack = by_pack


def _orders_for_text(customer_id, text):
    """Orders that might match this line. None when the file cache is not open."""
    books = _books()
    if books is None:
        return None
    import job_names
    _ensure_job_index(books)
    signature = job_names._signature(text)
    keys = [signature]
    keys.extend(books.sig_aliases.get((customer_id, signature), ()))
    found_id = job_names.identity(text)
    for token in list(found_id['codes']) + list(found_id['names']):
        bucket = books.orders_by_sig.get((customer_id, 't:' + token), ())
        if len(bucket) <= 12:
            keys.append('t:' + token)
    packs = job_names.packing_tokens(text)
    if not keys and not packs:
        _ensure_candidate_index(books)
        return list(books.candidates.get(customer_id, ()))
    found = []
    seen = set()
    for key in keys:
        for order in books.orders_by_sig.get((customer_id, key), ()):
            if order.get('id') in seen:
                continue
            seen.add(order.get('id'))
            found.append(order)
    for token in packs:
        for order in books.orders_by_pack.get((customer_id, token), ()):
            if order.get('id') in seen:
                continue
            seen.add(order.get('id'))
            found.append(order)
    return found


def _invoices_for_order(order):
    """QuickBooks invoices that might match this order. None when the cache is not open."""
    books = _books()
    if books is None or not isinstance(order, dict):
        return None
    import job_names
    _ensure_job_index(books)
    customer_id = order.get('customer_id')
    project = project_text(order)
    signature = job_names._signature(project)
    keys = [signature]
    keys.extend(books.sig_aliases.get((customer_id, signature), ()))
    found_id = job_names.identity(project)
    for token in list(found_id['codes']) + list(found_id['names']):
        bucket = books.lines_by_sig.get((customer_id, 't:' + token), ())
        if len(bucket) <= 12:
            keys.append('t:' + token)
    found = []
    seen = set()
    for key in keys:
        for invoice, _text, _amount in books.lines_by_sig.get((customer_id, key), ()):
            if invoice.get('id') in seen:
                continue
            seen.add(invoice.get('id'))
            found.append(invoice)
    for number in packing_numbers(order):
        for invoice, _text, _amount in books.lines_by_pack.get((customer_id, str(number).casefold()), ()):
            if invoice.get('id') in seen:
                continue
            seen.add(invoice.get('id'))
            found.append(invoice)
    return found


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
    books = _books()
    if books is not None:
        _ensure_link_index(books)
        return list(books.link_by_order.get(order_id, ()))
    return [row for row in load_links() if row.get('order_id') == order_id]


def orders_for_invoice(invoice_id):
    books = _books()
    if books is not None:
        _ensure_link_index(books)
        return list(books.link_by_invoice.get(invoice_id, ()))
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


def remember_link(order_id, invoice_id, by, auto=False, amount=None, reason=None, display_only=False, line_memo=None):
    """Remember one link. A second save of the same pair does nothing new.

    When amount or reason is given, the stored line share for this order is updated.
    display_only keeps the invoice on the order without a line amount.
    line_memo is the QuickBooks line that matched, not the invoice's first line.
    """
    rows = load_links()
    for row in rows:
        if row.get('order_id') == order_id and row.get('invoice_id') == invoice_id:
            changed = False
            if display_only:
                if row.get('amount') is not None:
                    row['amount'] = None
                    changed = True
                if not row.get('display_only'):
                    row['display_only'] = True
                    changed = True
            elif amount is not None:
                recorded = _money(amount)
                if row.get('amount') != recorded:
                    row['amount'] = recorded
                    changed = True
                if row.get('display_only'):
                    row.pop('display_only', None)
                    changed = True
            if reason and row.get('reason') != reason:
                row['reason'] = reason
                changed = True
            if line_memo and row.get('line_memo') != line_memo:
                row['line_memo'] = line_memo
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
    if display_only:
        entry['display_only'] = True
    elif amount is not None:
        entry['amount'] = _money(amount)
    if reason:
        entry['reason'] = reason
    if line_memo:
        entry['line_memo'] = line_memo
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
    memos = {row.get('invoice_id'): row.get('line_memo') or '' for row in link_rows}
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
            'memo': memos.get(invoice.get('id')) or _memo(invoice),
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
    books = _books()
    if books is not None:
        _ensure_invoice_index(books)
        return order_id in books.native_ids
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


def _relation(order, text):
    import job_names
    key = (order.get('customer_id'), project_text(order), text)
    books = _books()
    if books is not None and key in books.job_level:
        return books.job_level[key]
    level = job_names.relation(key[0], key[1], text)
    if books is not None:
        books.job_level[key] = level
    return level


def _job_match(order, text):
    return _relation(order, text) == 'exact'


def _possible_match(order, text):
    return _relation(order, text) == 'possible'


def possible_line_rows(invoice, orders=None):
    """Lines that might be an order, without linking anything."""
    if not _is_qb_invoice(invoice) or not manual_invoicing_enabled(invoice.get('customer_id')):
        return []
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    rows = []
    for line in _invoice_lines(invoice):
        text = _line_text(line)
        if not str(text).strip():
            continue
        amount = _money(line.get('total') if line.get('total') is not None else line.get('amount'))
        pool = orders
        if pool is None:
            pool = _orders_for_text(invoice.get('customer_id'), text)
        if pool is None:
            pool = _candidate_orders(invoice.get('customer_id'))
        for order in pool:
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


def _day(value):
    text = str(value or '').strip()
    if len(text) >= 10 and text[4] == '-' and text[7] == '-':
        return text[:10]
    return ''


def _packing_days(order):
    days = []
    for entry in (order or {}).get('packing_lists') or []:
        if not isinstance(entry, dict):
            continue
        day = _day(entry.get('date')) or _day(entry.get('uploaded_at'))
        if day:
            days.append(day)
    return days


def order_match_day(order):
    """Earliest invoice date this order can belong to.

    A leftover uses the packing-list date. The order record is often created
    later, when the list is re-matched, and that later day is not the bill date.
    A real order uses the day it was created or approved. An invoice dated
    before that day is not this order's bill.
    """
    if (order or {}).get('packing_leftover'):
        packed = _packing_days(order)
        if packed:
            return min(packed)
    created = [day for day in (_day((order or {}).get('date')), _day((order or {}).get('approved_at'))) if day]
    if created:
        return min(created)
    packed = _packing_days(order)
    if packed:
        return min(packed)
    return ''


def _date_ok(order, invoice):
    anchor = order_match_day(order)
    day = _day((invoice or {}).get('invoice_date'))
    if not anchor or not day:
        return True
    return day >= anchor


def _line_amount(line):
    return _money(line.get('total') if line.get('total') is not None else line.get('amount'))


def _line_has_job(text):
    import job_names
    found = job_names.identity(text)
    return bool(found['codes'] or found['names'] or found['numbers'])


def _job_title(text):
    """The job name without the factory slip number or the HTS tail."""
    import job_names
    raw = job_names._PACKING_NUMBER.sub(' ', str(text or ''))
    raw = re.sub(r'(?i)\b(?:hts|origin)\b.*', ' ', raw)
    return re.sub(r'\s+', ' ', raw).strip(' .,')


def _line_key(invoice, text, amount):
    import job_names
    return f"{invoice.get('id')}|{job_names._signature(text)}|{_money(amount):.2f}"


def _choice_path():
    return os.path.join(data_dir(), 'invoice_choices.json')


def _read_choices_disk():
    rows = read_json(_choice_path(), [])
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _load_choices():
    books = _books()
    if books is not None:
        return books.choices
    return _read_choices_disk()


def _choice_for(order_id, invoice_id):
    books = _books()
    if books is not None:
        if books.choice_map is None:
            books.choice_map = {
                (row.get('order_id'), row.get('invoice_id')): row.get('decision') or ''
                for row in books.choices
            }
        return books.choice_map.get((order_id, invoice_id), '')
    for row in _load_choices():
        if row.get('order_id') == order_id and row.get('invoice_id') == invoice_id:
            return row.get('decision') or ''
    return ''


def remember_invoice_choice(order_id, invoice_id, decision, user=None):
    """Remember which invoice belongs to an order when more than one fits.

    Nothing is written to QuickBooks.
    """
    if decision not in {'use', 'skip'}:
        return
    path = _choice_path()
    with lock_for(path):
        rows = _load_choices()
        kept = [
            row for row in rows
            if not (row.get('order_id') == order_id and row.get('invoice_id') == invoice_id)
        ]
        kept.append({
            'order_id': order_id,
            'invoice_id': invoice_id,
            'decision': decision,
            'at': _now(),
            'by': (user or {}).get('email') or '',
        })
        atomic_write_json(path, kept)


def _customer_qb_invoices(customer_id):
    books = _books()
    if books is not None:
        _ensure_invoice_index(books)
        return books.qb_by_customer.get(customer_id, [])
    if not manual_invoicing_enabled(customer_id):
        return []
    rows = []
    for invoice in load_invoices():
        if _is_qb_invoice(invoice) and invoice.get('customer_id') == customer_id:
            rows.append(invoice)
    rows.sort(key=lambda invoice: (_day(invoice.get('invoice_date')) or '9999', invoice.get('id') or 0))
    return rows


def _line_hits(order, invoice):
    hits = []
    for line in _invoice_lines(invoice):
        text = _line_text(line)
        if not text or not _date_ok(order, invoice):
            continue
        job = _job_match(order, text)
        listed = _packing_number_match(order, text)
        if not job and not listed:
            continue
        hits.append({
            'text': text,
            'amount': _line_amount(line),
            'job': job,
            'listed': listed,
        })
    return hits


def _invoice_kept_for_order(order, invoice, hit):
    """True when this order, not a newer one, should carry this invoice line."""
    text = hit.get('text') or ''
    peers = []
    job_owner = False
    pool = _orders_for_text(order.get('customer_id'), text)
    if pool is None:
        pool = _candidate_orders(order.get('customer_id'))
    for other in pool:
        if not _date_ok(other, invoice):
            continue
        if _job_match(other, text):
            job_owner = True
            if other.get('id') != order.get('id'):
                peers.append(other)
    if not hit.get('job'):
        return bool(hit.get('listed')) and not job_owner
    focused, needs_choice = _focus_job_orders([order] + peers, text, invoice)
    if needs_choice:
        return False
    return any(item.get('id') == order.get('id') for item in focused)


def fitting_invoices(order):
    """QuickBooks invoices this order can take after the date rule and rule 2."""
    if not isinstance(order, dict) or order.get('legacy'):
        return []
    kept = []
    invoices = _invoices_for_order(order)
    if invoices is None:
        invoices = _customer_qb_invoices(order.get('customer_id'))
    for invoice in invoices:
        hits = [hit for hit in _line_hits(order, invoice) if _invoice_kept_for_order(order, invoice, hit)]
        if hits:
            kept.append((invoice, hits))
    return kept


def _narrow(order, kept):
    """One invoice is linked. Two or more wait for a remembered choice."""
    yes = [pair for pair in kept if _choice_for(order.get('id'), pair[0].get('id')) == 'use']
    if yes:
        return yes[:1], None
    remaining = [pair for pair in kept if _choice_for(order.get('id'), pair[0].get('id')) != 'skip']
    if len(remaining) > 1:
        return [], remaining
    return remaining, None


def _resolve_order(order):
    if not isinstance(order, dict) or order.get('legacy'):
        return [], None
    return _narrow(order, fitting_invoices(order))


def _real_can_take(invoice, text):
    """True while some ERP order may still carry this line.

    An order that was given a different invoice does not keep this line.
    Several newer orders, or two invoices waiting for a choice, do.
    """
    pool = _orders_for_text(invoice.get('customer_id'), text)
    if pool is None:
        pool = _candidate_orders(invoice.get('customer_id'))
    owners = [
        order for order in pool
        if _date_ok(order, invoice) and (_job_match(order, text) or _packing_number_match(order, text))
    ]
    if not owners:
        return False
    for order in owners:
        chosen, review = _resolve_order(order)
        if review and any(row.get('id') == invoice.get('id') for row, _hits in review):
            return True
        if chosen and chosen[0][0].get('id') == invoice.get('id'):
            return True
    job_owners = [order for order in owners if _job_match(order, text)]
    if job_owners:
        _focused, needs_choice = _focus_job_orders(job_owners, text, invoice)
        if needs_choice:
            return True
    return False


def _orders_with_key(orders, key):
    found = []
    for order in orders or []:
        if not isinstance(order, dict):
            continue
        for row in order.get('qb_sync_lines') or []:
            if isinstance(row, dict) and row.get('signature') == key:
                found.append(order)
                break
    return found


def _find_fitting_legacy(orders, invoice, text):
    """An existing legacy that already fits this line, other than a packing leftover."""
    for order in orders or []:
        if not isinstance(order, dict) or not order.get('legacy'):
            continue
        if order.get('packing_leftover') or order.get('qb_sync_legacy') or order.get('qb_sync_lines'):
            continue
        if order.get('customer_id') != invoice.get('customer_id'):
            continue
        if str(order.get('status') or '') == 'voided':
            continue
        if _job_match(order, text) and _date_ok(order, invoice):
            return order
    return None


def _plan_unmatched_line(invoice, line, orders, occurrence=1):
    """What Re-check would do with one line that no real order can take. Does not write."""
    text = _line_text(line)
    amount = _line_amount(line)
    if not text or not _line_has_job(text) or _real_can_take(invoice, text):
        return None
    if any(_possible_match(order, text) for order in _candidate_orders(invoice.get('customer_id')) if _date_ok(order, invoice)):
        return None
    key = _line_key(invoice, text, amount)
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    bound = _orders_with_key(orders, key)
    title = _job_title(text) or text
    base = {
        'invoice_id': invoice.get('id'),
        'invoice_number': number,
        'invoice_date': _day(invoice.get('invoice_date')),
        'customer_id': invoice.get('customer_id'),
        'description': text,
        'project': title,
        'amount': amount,
        'signature': key,
    }
    if occurrence <= len(bound):
        order = bound[occurrence - 1]
        base.update({
            'action': 'relink',
            'order_id': order.get('id'),
            'project': project_text(order) or title,
        })
        return base
    existing = _find_fitting_legacy(orders, invoice, text)
    if existing is not None and occurrence == len(bound) + 1:
        base.update({
            'action': 'relink',
            'order_id': existing.get('id'),
            'project': project_text(existing) or title,
        })
        return base
    base['action'] = 'create'
    return base


def _claim_line(order, invoice, text, amount, key):
    rows = [row for row in (order.get('qb_sync_lines') or []) if isinstance(row, dict)]
    if not any(row.get('signature') == key for row in rows):
        rows.append({
            'invoice_id': invoice.get('id'),
            'signature': key,
            'amount': _money(amount),
            'description': text,
        })
    order['qb_sync_lines'] = rows
    order['qb_sync_legacy'] = True
    order['legacy'] = True
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    reason = 'Created by QuickBooks sync for this line. This is the only order carrying the amount'
    remember_link(
        order.get('id'), invoice.get('id'), 'quickbooks', auto=True,
        amount=amount, reason=reason, line_memo=text,
    )
    if not is_marked(order):
        _auto_mark(order, invoice, amount, reason)
    elif isinstance(order.get('qb_manual'), dict) and order['qb_manual'].get('auto'):
        order['qb_manual']['amount'] = _money(amount)
        order['qb_manual']['numbers'] = [number] if number else []
        order['qb_manual'].pop('display_only', None)
    note = 'Linked by QuickBooks sync for this line. Not invoiced from the ERP.'
    if note not in str(order.get('notes') or ''):
        order['notes'] = (str(order.get('notes') or '') + '\n' + note).strip()
    if not _money(order.get('total')):
        order['total'] = _money(amount)
    return reason


def _new_sync_order(invoice, text, amount, key, stored):
    day = _day(invoice.get('invoice_date')) or datetime.now(timezone.utc).date().isoformat()
    customer = load_customers().get(invoice.get('customer_id') or '') or {}
    title = _job_title(text) or text
    note = (
        'Created by QuickBooks sync for a line no ERP order could take. '
        'Not invoiced from the ERP.'
    )
    order_id = max([item.get('id') or 0 for item in stored] or [0]) + 1
    order = {
        'id': order_id,
        'legacy': True,
        'qb_sync_legacy': True,
        'qb_sync_lines': [],
        'customer_id': invoice.get('customer_id'),
        'company': invoice.get('company') or customer.get('name') or '',
        'project': title,
        'po': '',
        'status': 'approved',
        'issuer': invoice.get('issuer') or 'us',
        'currency': invoice.get('currency') or 'usd',
        'items': [],
        'total': _money(amount),
        'shipments': [],
        'packing_lists': [],
        'notes': note,
        'date': day,
        'approved_by': 'QuickBooks sync',
        'approved_at': f'{day}T00:00:00+00:00',
        'changelog': [{
            'at': _now(),
            'user': 'QuickBooks sync',
            'changes': [{'field': 'notes', 'new': note}],
        }],
        'quote_id': None,
    }
    stored.append(order)
    _claim_line(order, invoice, text, amount, key)
    return order


def _ensure_line_legacy(invoice, line, stored, occurrence=1):
    """Create or reuse one legacy order for a line no ERP order can take."""
    plan = _plan_unmatched_line(invoice, line, stored, occurrence)
    if not plan:
        return None
    text = plan['description']
    amount = plan['amount']
    key = plan['signature']
    if plan['action'] == 'relink' and plan.get('order_id'):
        order = next((row for row in stored if row.get('id') == plan['order_id']), None)
        if order is None:
            return None
        _claim_line(order, invoice, text, amount, key)
        return order
    return _new_sync_order(invoice, text, amount, key, stored)


def _cover_unmatched_lines(invoice, stored):
    """One legacy order per QuickBooks line that the date rule leaves with nobody."""
    seen = {}
    created = []
    for line in _invoice_lines(invoice):
        text = _line_text(line)
        if not text:
            continue
        amount = _line_amount(line)
        key = _line_key(invoice, text, amount)
        seen[key] = seen.get(key, 0) + 1
        order = _ensure_line_legacy(invoice, line, stored, seen[key])
        if order is not None:
            created.append(order)
    return created


def preview_legacy_plan():
    """Read-only list of legacy orders Re-check would create or relink. Does not write."""
    orders = [row for row in load_orders() if isinstance(row, dict)]
    plans = []
    seen = {}
    for invoice in load_invoices():
        if not _is_qb_invoice(invoice) or not manual_invoicing_enabled(invoice.get('customer_id')):
            continue
        for line in _invoice_lines(invoice):
            text = _line_text(line)
            if not text:
                continue
            key = _line_key(invoice, text, _line_amount(line))
            marker = (invoice.get('id'), key)
            seen[marker] = seen.get(marker, 0) + 1
            plan = _plan_unmatched_line(invoice, line, orders, seen[marker])
            if plan:
                plans.append(plan)
    return plans


def _candidate_orders(customer_id):
    """Non-voided orders for this customer. Currency and company do not matter.

    A Canadian order can sit on a US QuickBooks invoice when the job name matches.
    Approved, made, sent, and delivered orders are all eligible.
    """
    books = _books()
    if books is not None:
        _ensure_candidate_index(books)
        return list(books.candidates.get(customer_id, ()))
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


def _apply_unmatched(invoice, stored, unmatched):
    """Create the legacy order for each line that is still nobody's."""
    wanted = {row.get('description') for row in unmatched}
    seen = {}
    handled = set()
    dirty = False
    for line in _invoice_lines(invoice):
        text = _line_text(line)
        if text not in wanted:
            continue
        key = _line_key(invoice, text, _line_amount(line))
        seen[key] = seen.get(key, 0) + 1
        if _ensure_line_legacy(invoice, line, stored, seen[key]) is not None:
            dirty = True
            handled.add(text)
    return [row for row in unmatched if row.get('description') not in handled], dirty


def _link_by_lines(invoice):
    """Match each line to orders of a customer who still invoices in QuickBooks.

    A line belongs to an order only when the invoice date is on or after the
    order's date (the packing-list date for a leftover). The job name has to
    match. When two invoices still fit one order, neither is linked until
    someone chooses. A line no order can take becomes one legacy order, and
    that order carries the line amount.
    An order that already has an ERP invoice is flagged and not linked.
    """
    number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
    if not manual_invoicing_enabled(invoice.get('customer_id')):
        return [], [], [], [], []
    amounts = {}
    reasons = {}
    memos = {}
    matched = {}
    unmatched = []
    possible = []
    confirmations = []
    blocked = []
    for line in _invoice_lines(invoice):
        text = _line_text(line)
        if not str(text).strip():
            continue
        pool = _orders_for_text(invoice.get('customer_id'), text)
        if pool is None:
            pool = _candidate_orders(invoice.get('customer_id'))
        by_job = [order for order in pool if _job_match(order, text) and _date_ok(order, invoice)]
        if by_job:
            focused, needs_choice = _focus_job_orders(by_job, text, invoice)
            if needs_choice:
                confirmations.append({
                    'invoice_number': number,
                    'invoice_id': invoice.get('id'),
                    'customer_id': invoice.get('customer_id'),
                    'description': text,
                    'amount': _line_amount(line),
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
        suggested = [
            order for order in pool
            if _possible_match(order, text) and _date_ok(order, invoice)
        ]
        by_list = [
            order for order in pool
            if order not in by_job and order not in suggested
            and _packing_number_match(order, text) and _date_ok(order, invoice)
        ]
        amount = _line_amount(line)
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
        if hits:
            eligible = []
            for order in hits:
                chosen, review = _resolve_order(order)
                if review or not chosen or chosen[0][0].get('id') != invoice.get('id'):
                    continue
                eligible.append(order)
            if not eligible:
                if not suggested and not _real_can_take(invoice, text):
                    unmatched.append({
                        'invoice_number': number,
                        'invoice_id': invoice.get('id'),
                        'description': text,
                        'amount': amount,
                        'reason': 'No order for this customer can take this line. The invoice is dated before those orders.',
                    })
                continue
            hits = eligible
        if not hits:
            if suggested or _real_can_take(invoice, text):
                continue
            unmatched.append({
                'invoice_number': number,
                'invoice_id': invoice.get('id'),
                'description': text,
                'amount': amount,
                'reason': 'No order for this customer can take this line. The invoice is dated before those orders.',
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
            if text not in memos.setdefault(oid, []):
                memos[oid].append(text)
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
        unmatched, legacy_dirty = _apply_unmatched(invoice, stored, unmatched)
        dirty = dirty or legacy_dirty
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
            line_memo=' · '.join(memos.get(oid) or []),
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
    unmatched, legacy_dirty = _apply_unmatched(invoice, stored, unmatched)
    dirty = dirty or legacy_dirty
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


def _leftover_on_invoice(order, invoice, text, real_orders):
    """A packing leftover displays this invoice, with no amount, when the date fits.

    The real order it came from has to be linked to this same invoice.
    A QuickBooks-sync legacy is not a leftover and is not shown here.
    Rack numbers are ignored.
    """
    if not order.get('packing_leftover') or order.get('qb_sync_legacy'):
        return False
    if not _job_match(order, text) or not _date_ok(order, invoice):
        return False
    focused, needs_choice = _focus_job_orders(real_orders, text, invoice) if real_orders else ([], False)
    if needs_choice:
        return False
    owner_ids = {row.get('id') for row in focused} if real_orders else set()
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


def _leftover_fits(order):
    """Invoices a leftover may display, before a two-invoice choice."""
    if not order.get('packing_leftover'):
        return []
    kept = []
    reals = _candidate_orders(order.get('customer_id'))
    for invoice in _customer_qb_invoices(order.get('customer_id')):
        hits = []
        for line in _invoice_lines(invoice):
            text = _line_text(line)
            if not text:
                continue
            line_reals = [item for item in reals if _job_match(item, text) and _date_ok(item, invoice)]
            if _leftover_on_invoice(order, invoice, text, line_reals):
                hits.append({'text': text, 'amount': _line_amount(line)})
        if hits:
            kept.append((invoice, hits))
    return kept


def _legacy_should_show(order, invoice, text, real_orders):
    """True only for the one invoice a leftover should display.

    Two fitting invoices wait for a choice. A legacy that is not a leftover
    is linked by the line it carries, with the line amount, not by this display.
    """
    if not _leftover_on_invoice(order, invoice, text, real_orders):
        return False
    chosen, review = _narrow(order, _leftover_fits(order))
    if review or not chosen:
        return False
    return chosen[0][0].get('id') == invoice.get('id')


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
    wanted = [number] if number else []
    if manual.get('auto') or manual.get('display_only'):
        if numbers != wanted or not manual.get('display_only'):
            manual['numbers'] = wanted
            manual['display_only'] = True
            manual.pop('amount', None)
            if number and number not in numbers:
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
        pool = _orders_for_text(customer_id, text)
        if pool is None:
            pool = reals
        line_reals = [order for order in pool if not order.get('legacy') and _job_match(order, text)]
        for order in legacies:
            if not _legacy_should_show(order, invoice, text, line_reals):
                continue
            reason = _legacy_cover_reason(order, invoice)
            created = remember_link(
                order.get('id'), invoice.get('id'), 'quickbooks', auto=True,
                reason=reason, display_only=True, line_memo=text,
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


def _acknowledge_legacy_coverage(customer_id=None):
    changed = False
    for invoice in list(load_invoices()):
        if not _is_qb_invoice(invoice):
            continue
        if customer_id and invoice.get('customer_id') != customer_id:
            continue
        _attach_synced(invoice)
        changed = True
    if changed:
        reconcile_auto_links()
    return changed


def acknowledge_legacy_coverage(customer_id=None):
    """Apply the date rules to stored QuickBooks invoices. Does not call QuickBooks."""
    if _books() is not None:
        return _acknowledge_legacy_coverage(customer_id)
    with _open_books():
        return _acknowledge_legacy_coverage(customer_id)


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
        if not _date_ok(order, invoice):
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


def _invoice_by_id(invoice_id):
    books = _books()
    if books is not None:
        _ensure_invoice_index(books)
        return books.invoices_by_id.get(invoice_id)
    for invoice in load_invoices():
        if invoice.get('id') == invoice_id:
            return invoice
    return None


def _typed_invoice_ids(order):
    """Invoices whose number a person typed. Automatic marks are not typed."""
    manual = order.get('qb_manual') if isinstance(order.get('qb_manual'), dict) else None
    if not manual or not manual.get('at') or manual.get('auto') or manual.get('display_only'):
        return set()
    found = set()
    for invoice in _customer_qb_invoices(order.get('customer_id')):
        if _date_ok(order, invoice) and _typed_number_matches(order, invoice):
            found.add(invoice.get('id'))
    return found


def _plain_legacy_allowed(order):
    """Keep a recorded legacy link that this pass cannot replace.

    A link to an invoice with no matching line stays. A link dated before the
    order, or a line a real order carries, does not.
    """
    allowed = set()
    for link in links_for_order(order.get('id')):
        invoice = _invoice_by_id(link.get('invoice_id'))
        if invoice is None or not _date_ok(order, invoice):
            continue
        texts = [
            text for text in (_line_text(line) for line in _invoice_lines(invoice))
            if text and _job_match(order, text)
        ]
        if not texts:
            allowed.add(invoice.get('id'))
            continue
        if any(_real_can_take(invoice, text) for text in texts):
            continue
        allowed.add(invoice.get('id'))
    return allowed


def _allowed_invoice_ids(order):
    """Auto links that still follow the date and job-name rules."""
    if order.get('qb_sync_lines'):
        allowed = set()
        for row in order.get('qb_sync_lines') or []:
            if not isinstance(row, dict):
                continue
            invoice = _invoice_by_id(row.get('invoice_id'))
            text = row.get('description') or ''
            if invoice is None:
                continue
            if text and _real_can_take(invoice, text):
                continue
            allowed.add(row.get('invoice_id'))
        return allowed
    if order.get('packing_leftover'):
        chosen, review = _narrow(order, _leftover_fits(order))
        if review or not chosen:
            return set()
        return {chosen[0][0].get('id')}
    if order.get('legacy'):
        return _plain_legacy_allowed(order)
    chosen, review = _resolve_order(order)
    allowed = set() if review or not chosen else {chosen[0][0].get('id')}
    allowed.update(_typed_invoice_ids(order))
    for link in links_for_order(order.get('id')):
        invoice = _invoice_by_id(link.get('invoice_id'))
        if invoice is None or not _date_ok(order, invoice) or _invoice_lines(invoice):
            continue
        allowed.add(invoice.get('id'))
    return allowed


def _drop_auto_links(order_id, allowed):
    rows = load_links()
    kept = []
    changed = False
    for row in rows:
        if row.get('order_id') == order_id and row.get('auto') and row.get('invoice_id') not in allowed:
            changed = True
            continue
        kept.append(row)
    if changed:
        save_links(kept)
    return changed


def _refresh_mark(order):
    """Rebuild an automatic invoice list from the links that remain."""
    manual = order.get('qb_manual') if isinstance(order.get('qb_manual'), dict) else None
    if not manual or not manual.get('at'):
        return False
    if not manual.get('auto') and not manual.get('display_only'):
        return False
    links = links_for_order(order.get('id'))
    if not links:
        order['qb_manual'] = None
        return True
    numbers = []
    total = 0.0
    has_amount = False
    for link in links:
        invoice = _invoice_by_id(link.get('invoice_id')) or {}
        number = str(invoice.get('qbo_doc_number') or invoice.get('number') or '').strip()
        if number and number not in numbers:
            numbers.append(number)
        if not link.get('display_only') and link.get('amount') is not None:
            total = round(total + _money(link.get('amount')), 2)
            has_amount = True
    changed = list(manual.get('numbers') or []) != numbers
    manual['numbers'] = numbers
    if has_amount:
        if manual.get('amount') != total or manual.get('display_only'):
            changed = True
        manual['amount'] = total
        manual.pop('display_only', None)
    else:
        if not manual.get('display_only') or 'amount' in manual:
            changed = True
        manual['display_only'] = True
        manual.pop('amount', None)
    return changed


def reconcile_auto_links():
    """Drop automatic links the date rule rejects, then show the numbers that remain.

    A number typed by a person is left as it is. Nothing is written to QuickBooks.
    """
    orders = load_orders()
    dirty = False
    for order in orders:
        if not isinstance(order, dict) or str(order.get('status') or '') == 'voided':
            continue
        if not manual_invoicing_enabled(order.get('customer_id')):
            continue
        if _drop_auto_links(order.get('id'), _allowed_invoice_ids(order)):
            dirty = True
        if _refresh_mark(order):
            dirty = True
    if dirty:
        save_orders(orders)
    return dirty


def _choice_row(order, review):
    invoices = []
    for invoice, hits in review:
        invoices.append({
            'invoice_id': invoice.get('id'),
            'number': str(invoice.get('qbo_doc_number') or invoice.get('number') or ''),
            'invoice_date': _day(invoice.get('invoice_date')),
            'description': ' · '.join(hit.get('text') or '' for hit in hits),
            'amount': round(sum(_money(hit.get('amount')) for hit in hits), 2),
        })
    return {
        'order_id': order.get('id'),
        'project': project_text(order),
        'customer_id': order.get('customer_id'),
        'reason': 'More than one QuickBooks invoice fits this order. Choose one.',
        'invoices': invoices,
    }


def invoice_choice_prompts():
    """Orders that still fit more than one invoice. Nothing is linked."""
    if _books() is None:
        with _open_books():
            return _invoice_choice_prompts()
    return _invoice_choice_prompts()


def _invoice_choice_prompts():
    found = []
    for order in load_orders():
        if not isinstance(order, dict) or str(order.get('status') or '') == 'voided':
            continue
        if order.get('qb_sync_legacy'):
            continue
        if not manual_invoicing_enabled(order.get('customer_id')):
            continue
        if order.get('packing_leftover'):
            _chosen, review = _narrow(order, _leftover_fits(order))
        elif order.get('legacy'):
            continue
        else:
            _chosen, review = _resolve_order(order)
        if review:
            found.append(_choice_row(order, review))
    found.sort(key=lambda row: row.get('order_id') or 0)
    return found


def _report_text(matches, unmatched_lines, skipped, conflicts, possible=None, confirmations=None, invoice_choices=None):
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
    if invoice_choices:
        bits = [
            f"order {row.get('order_id')} {row.get('project') or ''}".strip()
            for row in invoice_choices
        ]
        parts.append('Choose the invoice: ' + '; '.join(bits) + '.')
    return ' '.join(parts)


def _attach_synced(invoice):
    """Link one invoice. The caller reconciles once for the whole pass."""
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


def attach_synced_invoice(invoice):
    """Link a synced QuickBooks invoice to this customer's orders. Does not call QuickBooks.

    A typed invoice number still links an order that was marked by hand.
    A line description links every non-voided order whose job name is on the line,
    even when that order has no packing list and uses another currency.
    The customer must still use manual QuickBooks invoicing.
    One invoice reconciles once. A full recheck reconciles once for every invoice.
    """
    if _books() is not None:
        return _attach_synced(invoice)
    with _open_books():
        result = _attach_synced(invoice)
        reconcile_auto_links()
        return result


def _recheck_all():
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
    reconcile_auto_links()
    matches = _match_rows()
    invoice_choices = invoice_choice_prompts()
    return {
        'checked': checked,
        'linked': linked,
        'conflicts': conflicts,
        'matches': matches,
        'unmatched_lines': unmatched,
        'skipped_orders': skipped,
        'possible': possible,
        'confirmations': confirmations,
        'invoice_choices': invoice_choices,
        'report': _report_text(
            matches, unmatched, skipped, conflicts, possible, confirmations, invoice_choices,
        ),
    }


def recheck_all():
    """Match stored QuickBooks invoices to orders. Does not call QuickBooks.

    Orders, invoices, links, and remembered choices are read once. They are
    written once at the end, after every invoice has been matched.
    """
    if _books() is not None:
        return _recheck_all()
    with _open_books():
        return _recheck_all()


def replacement_prompts():
    """Same-name orders that need a person to choose. Does not link anything."""
    if _books() is None:
        with _open_books():
            return _replacement_prompts()
    return _replacement_prompts()


def _replacement_prompts():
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
            pool = _orders_for_text(invoice.get('customer_id'), text)
            if pool is None:
                pool = orders
            by_job = [
                order for order in pool
                if _job_match(order, text) and _date_ok(order, invoice)
            ]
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
