"""An order can be marked invoiced in QuickBooks without the ERP creating an invoice."""

import quickbooks
from billing import open_receivables
from storage import append_invoice, load_invoices, load_orders, save_orders
from tests.conftest import login, write_user


def _users(client):
    write_user('admin@oraglass.us', 'admin', customer_id='open-windows', customer_name='Open Windows')
    write_user(
        'buyer@open.example', 'customer', customer_id='open-windows',
        customer_name='Open Windows', customer_subrole='management', password='Validpass1',
    )
    write_user(
        'other@maple.example', 'customer', customer_id='maple',
        customer_name='Maple Glass', customer_subrole='management', password='Validpass1',
    )


def _order(status='made', order_id=8, project='AF30.0019.STV.0.Derek', customer_id='open-windows'):
    save_orders(load_orders() + [{
        'id': order_id,
        'customer_id': customer_id,
        'company': 'Open Windows' if customer_id == 'open-windows' else 'Maple Glass',
        'project': project,
        'po': '',
        'status': status,
        'currency': 'usd',
        'issuer': 'us',
        'date': '2026-12-11',
        'total': 500,
        'items': [{
            'name': 'Unit', 'pcs': 1, 'floor': 'W01', 'price_pc': 500, 'sqf': 10, 'total': 500,
            'spec': {'width': 24, 'height': 36, 'unit': 'in', 'glass1': 'Clear', 'temper1': 'n/a'},
        }],
        'shipments': [],
        'packing_lists': [],
        'changelog': [],
    }])


def _mark(client, order_id=8, number='QB-1042', **extra):
    body = {'confirm': True, 'number': number}
    body.update(extra)
    return client.post(f'/api/orders/{order_id}/quickbooks-invoice', json=body)


def test_marking_does_not_create_an_erp_or_quickbooks_invoice(client, monkeypatch):
    called = []
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: called.append('push'))
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_args, **_kwargs: called.append('push'))
    _users(client)
    _order()
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/orders/8')
    assert b'Mark invoiced in QuickBooks' in page.data
    marked = _mark(client)
    assert marked.status_code == 200, marked.get_json()
    body = marked.get_json()
    assert body['invoice_state'] == 'invoiced'
    assert body['invoice_state_label'] == 'Invoiced'
    assert body['qb_pending'] is True
    assert body['qb_numbers'] == ['QB-1042']
    assert body['qb_marked_by'] == 'admin@oraglass.us'
    assert 'PT' in body['qb_marked_at_label']
    assert load_invoices() == []
    assert called == []
    delivered = client.post('/api/orders/8/status', json={'status': 'delivered'})
    assert delivered.status_code == 200, delivered.get_json()
    assert load_invoices() == []
    assert called == []
    refused = client.post('/api/orders/8/customer-invoice', json={'invoice_customer': True})
    assert refused.status_code == 400
    assert 'QuickBooks' in refused.get_json()['error']


def test_existing_erp_invoice_must_be_acknowledged(client):
    _users(client)
    _order(status='sent')
    append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'manual', 'order_id': 8,
        'customer_id': 'open-windows', 'company': 'Open Windows', 'project': 'AF30.0019.STV.0.Derek',
        'issuer': 'us', 'currency': 'usd', 'number': 'INV-1',
        'items': [{'description': 'Glass', 'qty': 1, 'total': 500}],
        'lines': [{'description': 'Glass', 'qty': 1, 'total': 500}],
        'total': 500, 'balance': 500, 'voided': False, 'invoice_date': '2026-12-11',
    })
    assert login(client, 'admin@oraglass.us').status_code == 302
    warned = _mark(client)
    assert warned.status_code == 409
    assert warned.get_json()['needs_acknowledgement'] is True
    assert warned.get_json()['invoices'][0]['number'] == 'INV-1'
    assert load_orders()[0].get('qb_manual') in (None, {})
    marked = _mark(client, acknowledge_existing=True)
    assert marked.status_code == 200, marked.get_json()
    assert len(load_invoices()) == 1


def test_a_synced_doc_number_links_and_one_invoice_can_cover_two_orders(client):
    _users(client)
    _order(order_id=8, project='AF30.0019.STV.0.Derek')
    _order(order_id=9, project='AF30.0020.STV.Other', status='sent')
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert _mark(client, 8, 'QB-1042').status_code == 200
    assert _mark(client, 9, 'QB-1042').status_code == 200
    pending = client.get('/api/orders/quickbooks-pending').get_json()
    assert {row['project'] for row in pending} == {'AF30.0019.STV.0.Derek', 'AF30.0020.STV.Other'}
    stored = append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows',
        'number': 'QB-1042', 'qbo_doc_number': 'QB-1042', 'qbo_id': '88', 'qbo_sync': 'synced',
        'currency': 'usd', 'project': '',
        'lines': [{'description': 'Legacy plus Derek', 'qty': 1, 'unit_price': 900, 'total': 900}],
        'items': [{'description': 'Legacy plus Derek', 'qty': 1, 'unit_price': 900, 'total': 900}],
        'total': 900, 'balance': 900, 'voided': False, 'invoice_date': '2026-12-11',
    })
    import qb_links
    qb_links.attach_synced_invoice(stored)
    derek = client.get('/api/orders/8').get_json()
    other = client.get('/api/orders/9').get_json()
    assert derek['qb_pending'] is False
    assert derek['qb_invoices'][0]['number'] == 'QB-1042'
    assert derek['qb_invoices'][0]['memo'] == 'Legacy plus Derek'
    assert other['qb_invoices'][0]['id'] == derek['qb_invoices'][0]['id']
    assert client.get('/api/orders/quickbooks-pending').get_json() == []
    listed = client.get('/api/invoices?customer_id=open-windows&issuer=us').get_json()
    row = next(item for item in listed if item['number'] == 'QB-1042')
    assert 'AF30.0019.STV.0.Derek' in row['linked_label']
    assert 'AF30.0020.STV.Other' in row['linked_label']
    second = append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows',
        'number': 'QB-2000', 'qbo_doc_number': 'QB-2000', 'qbo_id': '89',
        'currency': 'usd',
        'lines': [{'description': 'Second half', 'qty': 1, 'unit_price': 100, 'total': 100}],
        'items': [{'description': 'Second half', 'qty': 1, 'unit_price': 100, 'total': 100}],
        'total': 100, 'balance': 100, 'voided': False, 'invoice_date': '2026-12-12',
    })
    linked = client.post('/api/orders/8/quickbooks-invoice/links', json={'confirm': True, 'invoice_id': second['id']})
    assert linked.status_code == 200, linked.get_json()
    assert {row['number'] for row in linked.get_json()['qb_invoices']} == {'QB-1042', 'QB-2000'}


def test_unmark_is_blocked_once_the_quickbooks_invoice_is_paid(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_a, **_k: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_a, **_k: None)
    monkeypatch.setattr(quickbooks, 'push_payment', lambda *_a, **_k: None, raising=False)
    _users(client)
    _order()
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert _mark(client, number='').status_code == 200
    assert client.get('/api/orders/8').get_json()['qb_pending'] is True
    stored = append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows',
        'number': 'QB-9', 'qbo_doc_number': 'QB-9', 'qbo_id': '90', 'currency': 'usd',
        'lines': [{'description': 'Job', 'qty': 1, 'unit_price': 40, 'total': 40}],
        'items': [{'description': 'Job', 'qty': 1, 'unit_price': 40, 'total': 40}],
        'total': 40, 'balance': 40, 'voided': False, 'invoice_date': '2026-12-11',
    })
    assert client.post('/api/orders/8/quickbooks-invoice/links', json={
        'confirm': True, 'invoice_id': stored['id'],
    }).status_code == 200
    undone = client.delete('/api/orders/8/quickbooks-invoice', json={'confirm': True})
    assert undone.status_code == 200, undone.get_json()
    assert undone.get_json()['qb_manual'] is False
    assert _mark(client, number='QB-9').status_code == 200
    paid = client.post('/api/payments', json={
        'customer_id': 'open-windows', 'amount': 40, 'currency': 'usd', 'method': 'wire', 'date': '2026-12-11',
        'invoice_ids': [stored['id']],
    })
    assert paid.status_code == 200, paid.get_json()
    view = client.get('/api/orders/8').get_json()
    assert view['qb_paid'] is True
    blocked = client.delete('/api/orders/8/quickbooks-invoice', json={'confirm': True})
    assert blocked.status_code == 400
    assert 'paid' in blocked.get_json()['error'].lower()


def test_a_customer_cannot_mark_another_companys_order(client):
    _users(client)
    _order()
    _order(order_id=3, project='Maple job', customer_id='maple', status='sent')
    assert login(client, 'buyer@open.example').status_code == 302
    assert _mark(client).status_code == 403
    assert client.get('/api/orders/3').status_code == 404
    client.post('/logout')
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert _mark(client, 8, '').status_code == 200
    refused_maple = _mark(client, 3, '')
    assert refused_maple.status_code == 400
    assert 'off' in refused_maple.get_json()['error'].lower()
    client.post('/logout')
    assert login(client, 'buyer@open.example').status_code == 302
    pending = client.get('/api/orders/quickbooks-pending').get_json()
    assert [row['id'] for row in pending] == [8]


def test_manual_quickbooks_invoicing_is_only_for_open_windows_until_turned_off(client):
    from storage import load_customers, save_customers
    _users(client)
    customers = load_customers()
    customers['harbor'] = {
        'id': 'harbor', 'name': 'Harbor Glass', 'tier': 'T2', 'status': 'active',
        'payment_terms': 'Net 30', 'credit_currency': 'usd',
    }
    customers['open-windows']['name'] = 'Open Windows Inc'
    save_customers(customers)
    _order(order_id=8, project='AF30.0019.STV.0.Derek')
    _order(order_id=11, project='Harbor lobby', customer_id='harbor', status='sent')
    assert login(client, 'admin@oraglass.us').status_code == 302
    enabled = load_customers()
    assert enabled['open-windows']['qb_manual_invoicing'] is True
    assert 'qb_manual_invoicing' not in enabled['harbor']
    page = client.get('/customers')
    assert b'Invoice in QuickBooks manually (temporary)' in page.data
    assert b'Orders already marked stay marked' in page.data
    assert _mark(client, 11, 'QB-1').status_code == 400
    assert _mark(client, 8, 'QB-1042').status_code == 200
    saved = client.put('/api/customers/open-windows', json={
        'name': 'Open Windows Inc',
        'qb_manual_invoicing': False,
    })
    assert saved.status_code == 200, saved.get_json()
    assert load_customers()['open-windows']['qb_manual_invoicing'] is False
    kept = client.get('/api/orders/8').get_json()
    assert kept['invoice_state'] == 'invoiced'
    assert kept['qb_manual'] is True
    assert kept['qb_numbers'] == ['QB-1042']
    assert kept['can_mark_qb'] is False
    _order(order_id=12, project='Next Open Windows job', status='sent')
    assert _mark(client, 12, 'QB-2').status_code == 400
    assert client.get('/api/orders/quickbooks-pending').get_json() == []
    from app import _enable_open_windows_manual_invoicing
    _enable_open_windows_manual_invoicing()
    assert load_customers()['open-windows']['qb_manual_invoicing'] is False


def test_a_marked_order_is_not_counted_twice_in_open_receivables(client):
    _users(client)
    _order(status='sent')
    assert login(client, 'admin@oraglass.us').status_code == 302
    before = open_receivables('open-windows', 'usd', load_orders(), [], [])
    assert before == 500
    assert _mark(client, number='QB-1').status_code == 200
    after = open_receivables('open-windows', 'usd', load_orders(), load_invoices(), [])
    assert after == 0
