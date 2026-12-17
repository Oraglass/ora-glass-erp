"""A Triple G leftover shows the same QuickBooks invoice as its real order, with no amount.

Rack numbers on the invoice note are not used. The match is the job name and the
real order the leftover was created from.
"""

import quickbooks
from storage import append_invoice, load_orders, load_racks, save_customers, save_orders, load_customers
from tests.conftest import login, write_user

PROJECT = 'AF17.0359.VLD.vlad.Triple G'
LINE = (
    'AF17.0359.VLD.vlad.Triple G / D261018002,D261124008 / '
    'HTS 7008.00.00.00 / Origin: USA'
)
MEMO = '5016, 6013, 6017, 1054, 5001'


def _ready(client):
    write_user('admin@oraglass.us', 'admin', customer_id='open-windows', customer_name='Open Windows Inc')
    customers = load_customers()
    customers['open-windows']['name'] = 'Open Windows Inc'
    customers['open-windows']['qb_manual_invoicing'] = True
    save_customers(customers)
    assert login(client, 'admin@oraglass.us').status_code == 302


def _order(order_id, project, **extra):
    row = {
        'id': order_id,
        'customer_id': 'open-windows',
        'company': 'Open Windows Inc',
        'project': project,
        'status': extra.pop('status', 'approved'),
        'currency': extra.pop('currency', 'cad'),
        'issuer': 'ca',
        'date': extra.pop('date', '2026-12-11'),
        'total': extra.pop('total', 0),
        'items': extra.pop('items', []),
        'shipments': [],
        'packing_lists': extra.pop('packing_lists', []),
        'changelog': [],
        'legacy': extra.pop('legacy', False),
    }
    row.update(extra)
    save_orders(load_orders() + [row])


def _invoice(number, description, amount, qbo_id, memo=MEMO, day='2026-12-11'):
    line = {
        'name': 'Insulated Glass Units - USA Origin',
        'description': description,
        'qty': 1,
        'total': amount,
    }
    return append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows Inc',
        'number': number, 'qbo_doc_number': number, 'qbo_id': qbo_id, 'currency': 'usd',
        'lines': [line], 'items': [line], 'total': 17533.40, 'balance': 17533.40,
        'voided': False, 'invoice_date': day, 'customer_memo': memo,
    })


def test_triple_g_leftover_shows_the_same_invoice_with_no_amount(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_a, **_k: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_a, **_k: None)
    _ready(client)
    _order(5, PROJECT, total=11444.14, status='approved')
    _order(
        21, PROJECT, legacy=True, packing_leftover=True, leftover_of=[5], total=0,
        date='2026-12-17', status='approved',
        packing_lists=[{
            'id': 1, 'current': True, 'number': 'XF261211001', 'date': '2026-12-11',
            'rack': '6017', 'racks': ['6017'],
            'lines': [{'serial': 1, 'qty': 9, 'floor': 'W35/1', 'description': 'double'}],
        }],
    )
    _invoice('INV-0057', LINE, 12115.48, '57')
    checked = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True})
    assert checked.status_code == 200, checked.get_json()
    report = checked.get_json()['report'].lower()
    assert 'double invoice' not in report
    real = client.get('/api/orders/5').get_json()
    leftover = client.get('/api/orders/21').get_json()
    assert real['invoice_state'] == 'invoiced'
    assert real['qb_line_amount'] == 12115.48
    assert real['qb_invoices'][0]['number'] == 'INV-0057'
    assert leftover['invoice_state'] == 'invoiced'
    assert leftover['invoice_state_label'] == 'Invoiced'
    assert leftover['qb_numbers'] == ['INV-0057']
    assert leftover['qb_invoices'][0]['number'] == 'INV-0057'
    assert leftover['qb_invoices'][0]['amount'] is None
    assert leftover['qb_line_amount'] is None
    assert leftover['qb_conflicts'] == []
    assert real['qb_conflicts'] == []
    amounts = [
        row.get('amount') for row in checked.get_json()['matches']
        if row.get('invoice_number') == 'INV-0057' and row.get('amount') is not None
    ]
    assert round(sum(amounts), 2) == 12115.48
    assert '5016' not in load_racks()
    assert '6017' not in load_racks()


def test_a_rack_number_on_the_invoice_does_not_link_a_different_job(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_a, **_k: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_a, **_k: None)
    _ready(client)
    _order(5, PROJECT, total=100)
    _order(
        21, 'AF99.0001.VLD.Other Job', legacy=True, packing_leftover=True, leftover_of=[5],
        packing_lists=[{
            'id': 1, 'current': True, 'number': 'XF1', 'rack': '5016', 'racks': ['5016'],
            'lines': [{'serial': 1, 'qty': 1}],
        }],
    )
    _invoice('INV-0057', 'AF30.0019.STV.0.Derek', 50, '57', memo='5016, 6013, 6017')
    checked = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True})
    assert checked.status_code == 200, checked.get_json()
    leftover = client.get('/api/orders/21').get_json()
    assert leftover['invoice_state'] == 'not_invoiced'
    assert leftover['qb_numbers'] == []
    assert '5016' not in load_racks()


def test_a_newer_erp_order_keeps_the_new_invoice(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_a, **_k: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_a, **_k: None)
    _ready(client)
    _order(5, PROJECT, total=11444.14, date='2026-12-01')
    _order(21, PROJECT, legacy=True, packing_leftover=True, leftover_of=[5], date='2026-12-11')
    _invoice('INV-0057', LINE, 12115.48, '57')
    assert client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).status_code == 200
    _order(30, PROJECT, total=80, date='2026-12-20', legacy=False)
    _invoice('INV-0099', LINE, 80, '99', memo='5016', day='2026-12-20')
    again = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True})
    assert again.status_code == 200, again.get_json()
    assert 'double invoice' not in again.get_json()['report'].lower()
    fresh = client.get('/api/orders/30').get_json()
    leftover = client.get('/api/orders/21').get_json()
    older = client.get('/api/orders/5').get_json()
    assert fresh['invoice_state'] == 'invoiced'
    assert fresh['qb_line_amount'] == 80
    assert fresh['qb_invoices'][0]['number'] == 'INV-0099'
    assert leftover['qb_numbers'] == ['INV-0057']
    assert leftover['qb_line_amount'] is None
    assert older['qb_line_amount'] == 12115.48
    assert all(row['number'] != 'INV-0099' for row in leftover['qb_invoices'])


def test_a_legacy_job_with_no_erp_order_shows_the_matching_invoice(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_a, **_k: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_a, **_k: None)
    _ready(client)
    _order(13, 'AF30.0026.STV.Dawn Searle', legacy=True, total=0)
    _invoice('INV-8', 'AF30.0026.STV.Dawn Searle, D261100001', 40, '8', memo='')
    checked = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True})
    assert checked.status_code == 200, checked.get_json()
    shown = client.get('/api/orders/13').get_json()
    assert shown['invoice_state'] == 'invoiced'
    assert shown['qb_numbers'] == ['INV-8']
    assert shown['qb_line_amount'] == 40
    assert shown['qb_conflicts'] == []


def test_rematch_marks_an_existing_leftover_without_using_the_rack_note(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_a, **_k: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_a, **_k: None)
    _ready(client)
    _order(5, PROJECT, total=11444.14)
    _invoice('INV-0057', LINE, 12115.48, '57')
    assert client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).status_code == 200
    _order(21, PROJECT, legacy=True, packing_leftover=True, leftover_of=[5], total=0)
    redone = client.post('/api/packing-lists/recompute')
    assert redone.status_code == 200, redone.get_json()
    leftover = client.get('/api/orders/21').get_json()
    assert leftover['invoice_state'] == 'invoiced'
    assert leftover['qb_numbers'] == ['INV-0057']
    assert leftover['qb_line_amount'] is None
    assert client.get('/api/orders/5').get_json()['qb_line_amount'] == 12115.48
