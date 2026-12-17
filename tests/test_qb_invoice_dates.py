"""An invoice belongs to an order only when its date is on or after that order.

A line no order can take becomes one legacy order carrying that line's amount.
Running the check again does not create a second order.
"""

import qb_links
import quickbooks
from storage import append_invoice, load_orders, save_customers, load_customers
from tests.conftest import login, write_user

TRIPLE = 'AF17.0359.VLD.vlad.Triple G'
DEREK = 'AF30.0019.STV.0.Derek'


def _ready(client):
    write_user('admin@oraglass.us', 'admin', customer_id='open-windows', customer_name='Open Windows Inc')
    customers = load_customers()
    customers['open-windows']['name'] = 'Open Windows Inc'
    customers['open-windows']['qb_manual_invoicing'] = True
    save_customers(customers)


def _order(order_id, project, **extra):
    row = {
        'id': order_id,
        'customer_id': 'open-windows',
        'company': 'Open Windows Inc',
        'project': project,
        'status': extra.pop('status', 'approved'),
        'currency': extra.pop('currency', 'cad'),
        'issuer': extra.pop('issuer', 'ca'),
        'date': extra.pop('date', '2026-12-11'),
        'total': extra.pop('total', 100),
        'items': [],
        'shipments': [],
        'packing_lists': extra.pop('packing_lists', []),
        'changelog': [],
        'legacy': extra.pop('legacy', False),
    }
    row.update(extra)
    from storage import save_orders
    save_orders(load_orders() + [row])


def _qb(number, day, lines, qbo_id):
    stored = []
    total = 0.0
    for description, amount in lines:
        stored.append({
            'name': 'Insulated Glass Units - USA Origin',
            'description': description,
            'qty': 1,
            'total': amount,
        })
        total = round(total + amount, 2)
    return append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows Inc',
        'number': number, 'qbo_doc_number': number, 'qbo_id': qbo_id, 'currency': 'usd',
        'lines': stored, 'items': stored, 'total': total, 'balance': total,
        'voided': False, 'invoice_date': day,
    })


LINES_1056 = [
    ('AF16.0161.ALX.Alex.Charlie Liu D261015003', 83.46),
    ('AF30.0019.STV.0.Derek D261029003', 212.00),
    ('AF16.0202.ALX.0.Haley Macdougall D261007002', 133.92),
    ('260408.vlad.Eugene Knoedler D261029004', 548.14),
    ('AF17.0359.VLD.vlad.Triple G D261018002', 24294.78),
]


def test_lines_dated_before_the_erp_orders_become_one_legacy_each(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_a, **_k: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_a, **_k: None)
    _ready(client)
    _order(5, TRIPLE, date='2026-11-24', total=11444.14)
    _order(6, DEREK, date='2026-12-03', total=200)
    _order(
        21, TRIPLE, legacy=True, packing_leftover=True, leftover_of=[5], total=0,
        date='2026-12-17',
        packing_lists=[{'id': 1, 'current': True, 'number': 'XF261211001', 'date': '2026-12-11', 'lines': []}],
    )
    _order(13, 'AF16.0161.ALX.Alex.Charlie Liu', legacy=True, date='2026-11-01', total=0, currency='usd', issuer='us')
    _order(20, 'AF16.0202.ALX.0.Haley Macdougall', legacy=True, date='2026-12-11', total=0, currency='usd', issuer='us')
    _qb('1056', '2026-11-09', LINES_1056, '428')
    _qb('INV-0057', '2026-12-11', [
        ('AF17.0359.VLD.vlad.Triple G, D261018002,D261124008', 12115.48),
        ('AF30.0019.STV.0.Derek D261203002', 518.75),
    ], '57')
    before = qb_links.preview_legacy_plan()
    creates = [row for row in before if row['action'] == 'create']
    relinks = [row for row in before if row['action'] == 'relink']
    assert {row['project'] for row in creates} == {
        'AF30.0019.STV.0.Derek',
        'AF16.0202.ALX.0.Haley Macdougall',
        '260408.vlad.Eugene Knoedler',
        'AF17.0359.VLD.vlad.Triple G',
    }
    assert {row['amount'] for row in creates} == {212.00, 133.92, 548.14, 24294.78}
    assert all(row['invoice_number'] == '1056' and row['invoice_date'] == '2026-11-09' for row in creates)
    assert [(row['order_id'], row['amount']) for row in relinks] == [(13, 83.46)]
    assert login(client, 'admin@oraglass.us').status_code == 302
    real = client.get('/api/orders/5').get_json()
    derek = client.get('/api/orders/6').get_json()
    leftover = client.get('/api/orders/21').get_json()
    charlie = client.get('/api/orders/13').get_json()
    haley = client.get('/api/orders/20').get_json()
    assert real['qb_numbers'] == ['INV-0057']
    assert real['qb_line_amount'] == 12115.48
    assert 'Triple G' in real['qb_invoices'][0]['memo']
    assert 'Charlie' not in real['qb_invoices'][0]['memo']
    assert derek['qb_numbers'] == ['INV-0057']
    assert derek['qb_line_amount'] == 518.75
    assert 'D261203002' in derek['qb_invoices'][0]['memo']
    assert 'D261029003' not in derek['qb_invoices'][0]['memo']
    assert leftover['qb_numbers'] == ['INV-0057']
    assert leftover['qb_line_amount'] is None
    assert leftover['qb_invoices'][0]['amount'] is None
    assert 'Triple G' in leftover['qb_invoices'][0]['memo']
    assert 'Charlie' not in leftover['qb_invoices'][0]['memo']
    assert charlie['qb_numbers'] == ['1056']
    assert charlie['qb_line_amount'] == 83.46
    assert next(row for row in load_orders() if row['id'] == 13).get('qb_sync_legacy') is True
    assert haley['qb_numbers'] == []
    assert haley['invoice_state'] == 'not_invoiced'
    sync = [row for row in load_orders() if row.get('qb_sync_legacy')]
    assert len(sync) == 5
    assert {row.get('project') for row in sync} == {
        'AF16.0161.ALX.Alex.Charlie Liu',
        'AF30.0019.STV.0.Derek',
        'AF16.0202.ALX.0.Haley Macdougall',
        '260408.vlad.Eugene Knoedler',
        'AF17.0359.VLD.vlad.Triple G',
    }
    assert round(sum(float(row.get('total') or 0) for row in sync), 2) == 25272.30
    assert all(row.get('qb_manual', {}).get('numbers') == ['1056'] for row in sync)
    assert all('QuickBooks sync' in str(row.get('notes') or '') for row in sync)
    fresh = next(row for row in sync if row['id'] != 13)
    refused = client.post(f"/api/orders/{fresh['id']}/customer-invoice", json={'invoice_customer': True})
    assert refused.status_code == 400
    assert 'not invoiced' in refused.get_json()['error'].lower()
    again = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True})
    assert again.status_code == 200, again.get_json()
    assert len([row for row in load_orders() if row.get('qb_sync_legacy')]) == 5
    assert all(row['action'] == 'relink' for row in qb_links.preview_legacy_plan())
    assert client.get('/api/orders/5').get_json()['qb_numbers'] == ['INV-0057']
    assert client.get('/api/orders/21').get_json()['qb_line_amount'] is None


def test_two_fitting_invoices_wait_until_someone_chooses(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_a, **_k: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_a, **_k: None)
    _ready(client)
    _order(5, TRIPLE, date='2026-11-01', total=100)
    early = _qb('1050', '2026-11-20', [(TRIPLE, 40)], '50')
    later = _qb('1051', '2026-12-01', [(TRIPLE, 70)], '51')
    assert login(client, 'admin@oraglass.us').status_code == 302
    waiting = client.get('/api/orders/5').get_json()
    assert waiting['qb_manual'] is False
    assert [row for row in load_orders() if row.get('qb_sync_legacy')] == []
    preview = client.get('/api/orders/duplicates').get_json()
    choice = next(row for row in preview['invoice_choices'] if row['order_id'] == 5)
    assert {item['invoice_id'] for item in choice['invoices']} == {early['id'], later['id']}
    page = client.get('/orders')
    assert b'Choose the invoice for order' in page.data or b'invoice-choice' in page.data
    chosen = client.post('/api/orders/invoice-choice', json={
        'confirm': True, 'decision': 'use', 'order_id': 5, 'invoice_id': later['id'],
    })
    assert chosen.status_code == 200, chosen.get_json()
    linked = client.get('/api/orders/5').get_json()
    assert linked['qb_numbers'] == ['1051']
    assert linked['qb_line_amount'] == 70
    carried = [row for row in load_orders() if row.get('qb_sync_legacy')]
    assert len(carried) == 1
    assert carried[0]['total'] == 40
    assert carried[0]['qb_manual']['numbers'] == ['1050']
    assert client.get('/api/orders/duplicates').get_json()['invoice_choices'] == []
    count = len(load_orders())
    assert client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).status_code == 200
    assert len(load_orders()) == count
    assert client.get('/api/orders/5').get_json()['qb_numbers'] == ['1051']
