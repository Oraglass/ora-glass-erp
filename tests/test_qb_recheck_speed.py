"""Recheck must stay fast. Login and /orders wait on it at startup."""

import time

from storage import append_invoice, save_customers, save_orders, load_customers
from tests.conftest import login, write_user


def test_recheck_and_the_orders_page_finish_within_a_second(client):
    write_user('admin@oraglass.us', 'admin', customer_id='open-windows', customer_name='Open Windows Inc')
    customers = load_customers()
    customers['open-windows']['qb_manual_invoicing'] = True
    save_customers(customers)
    orders = []
    for number in range(1, 201):
        orders.append({
            'id': number,
            'customer_id': 'open-windows',
            'company': 'Open Windows Inc',
            'project': f'AF{number:04d}.0001.VLD.Job {number}',
            'status': 'approved',
            'currency': 'cad',
            'issuer': 'ca',
            'date': '2026-11-01',
            'total': 100,
            'items': [],
            'shipments': [],
            'packing_lists': [],
            'changelog': [],
            'legacy': False,
        })
    orders.append({
        'id': 201,
        'customer_id': 'open-windows',
        'company': 'Open Windows Inc',
        'project': 'AF17.0359.VLD.vlad.Triple G',
        'status': 'approved',
        'currency': 'cad',
        'issuer': 'ca',
        'date': '2026-11-24',
        'total': 100,
        'items': [],
        'shipments': [],
        'packing_lists': [],
        'changelog': [],
        'legacy': False,
    })
    orders.append({
        'id': 202,
        'customer_id': 'open-windows',
        'company': 'Open Windows Inc',
        'project': 'AF17.0359.VLD.vlad.Triple G',
        'status': 'approved',
        'currency': 'cad',
        'issuer': 'ca',
        'date': '2026-12-03',
        'total': 80,
        'items': [],
        'shipments': [],
        'packing_lists': [],
        'changelog': [],
        'legacy': False,
    })
    save_orders(orders)
    for number in range(1, 201):
        description = f'AF{number:04d}.0001.VLD.Job {number}'
        append_invoice({
            'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
            'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows Inc',
            'number': str(2000 + number), 'qbo_doc_number': str(2000 + number), 'qbo_id': str(number),
            'currency': 'usd', 'lines': [{'description': description, 'qty': 1, 'total': 10}],
            'items': [{'description': description, 'qty': 1, 'total': 10}],
            'total': 10, 'balance': 10, 'voided': False, 'invoice_date': '2026-12-11',
        })
    append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows Inc',
        'number': '1056', 'qbo_doc_number': '1056', 'qbo_id': '428', 'currency': 'usd',
        'lines': [{'description': 'AF17.0359.VLD.vlad.Triple G early', 'qty': 1, 'total': 50}],
        'items': [{'description': 'AF17.0359.VLD.vlad.Triple G early', 'qty': 1, 'total': 50}],
        'total': 50, 'balance': 50, 'voided': False, 'invoice_date': '2026-10-01',
    })
    append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows Inc',
        'number': 'INV-0057', 'qbo_doc_number': 'INV-0057', 'qbo_id': '57', 'currency': 'usd',
        'lines': [{'description': 'AF17.0359.VLD.vlad.Triple G', 'qty': 1, 'total': 80}],
        'items': [{'description': 'AF17.0359.VLD.vlad.Triple G', 'qty': 1, 'total': 80}],
        'total': 80, 'balance': 80, 'voided': False, 'invoice_date': '2026-12-11',
    })
    import qb_links
    started = time.perf_counter()
    first = qb_links.recheck_all()
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, f'first recheck took {elapsed:.3f}s'
    assert first['checked'] == 202
    started = time.perf_counter()
    qb_links.recheck_all()
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, f'second recheck took {elapsed:.3f}s'
    from storage import load_invoices, save_invoices
    invoices = load_invoices()
    for invoice in invoices:
        lines = list(invoice.get('lines') or [])
        while len(lines) < 3:
            lines.append({'description': lines[0]['description'] if lines else 'Extra', 'qty': 1, 'total': 1})
        invoice['lines'] = lines
        invoice['items'] = lines
    save_invoices(invoices)
    links = qb_links.load_links()
    while len(links) < 500:
        links.append({
            'order_id': (len(links) % 200) + 1,
            'invoice_id': (len(links) % len(invoices)) + 1,
            'auto': True,
            'amount': 1,
            'at': '2026-12-11T00:00:00+00:00',
            'by': 'test',
        })
    qb_links.save_links(links)
    assert login(client, 'admin@oraglass.us').status_code == 302
    started = time.perf_counter()
    page = client.get('/orders')
    assert time.perf_counter() - started < 1.0, 'orders page'
    assert page.status_code == 200
    assert b'Production orders' in page.data
    started = time.perf_counter()
    listed = client.get('/api/orders')
    assert time.perf_counter() - started < 1.0, f'/api/orders took {time.perf_counter() - started:.3f}s'
    assert listed.status_code == 200
    assert len(listed.get_json()) >= 200
    started = time.perf_counter()
    duplicates = client.get('/api/orders/duplicates')
    assert time.perf_counter() - started < 1.0, f'/api/orders/duplicates took {time.perf_counter() - started:.3f}s'
    assert duplicates.status_code == 200
