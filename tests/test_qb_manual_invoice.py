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


INV_0057_LINES = [
    ('AF17.0359.VLD.vlad.Triple G, D261018002,D261124008, HTS 7008.00.00.00 / Origin: USA', 12115.48),
    ('AF30.0019.STV.0.Derek, D261203002, HTS 7008.00.00.00 / Origin: USA', 518.75),
    ('AF16.0215.ALX.Alex.Jacken, D261007003, HTS 7008.00.00.00 / Origin: USA', 0.00),
    ('17.0252.VLD.serge.Sartori, D261029007, HTS 7008.00.00.00 / Origin: USA', 399.15),
    ('DHARAMBIR SINGH VF17.0319.VLD, D261118001, HTS 7008.00.00.00 / Origin: USA', 188.60),
    ('PETER DZIEKIWICZ VF17.0336.VLD, D261124002, HTS 7008.00.00.00 / Origin: USA', 111.79),
    ('AF16.0202.ALX.0.Haley Macdougall, D261116001, HTS 7008.00.00.00 / Origin: USA', 265.16),
    ('6759.steven.1163658 BC. Ltd, D261101001, HTS 7008.00.00.00 / Origin: USA', 192.68),
    ('AF17.0394.VLD.vlad.Chris Mills, XF260911002, HTS 7008.00.00.00 / Origin: USA', 3241.79),
    ('IGU SAMPELS (no packing list)', 500.00),
]


def _inv_0057_qbo_row():
    lines = [
        {
            'Amount': amount,
            'Description': description,
            'DetailType': 'SalesItemLineDetail',
            'SalesItemLineDetail': {
                'Qty': 1,
                'UnitPrice': amount,
                'ItemRef': {'name': 'Insulated Glass Units - USA Origin'},
            },
        }
        for description, amount in INV_0057_LINES
    ]
    lines.append({'Amount': 17533.40, 'DetailType': 'SubTotalLineDetail'})
    return {
        'Id': '57',
        'DocNumber': 'INV-0057',
        'TxnDate': '2026-12-11',
        'DueDate': '2027-01-10',
        'TotalAmt': 17533.40,
        'Balance': 17533.40,
        'CustomerRef': {'value': '2', 'name': 'Open Windows Inc'},
        'CustomerMemo': {'value': '5016, 6013, 6017, 1054, 5001'},
        'CurrencyRef': {'value': 'USD'},
        'SalesTermRef': {'name': 'Net 30'},
        'Line': lines,
    }


def _job(order_id, project, customer_id='open-windows', packing=None, issuer='us', currency='usd', status='made', total=500):
    company = 'Open Windows Inc' if customer_id == 'open-windows' else 'Harbor Glass'
    _order(order_id=order_id, project=project, customer_id=customer_id, status=status)
    orders = load_orders()
    row = next(item for item in orders if item.get('id') == order_id)
    row['company'] = company
    row['issuer'] = issuer
    row['currency'] = currency
    row['total'] = total
    row['packing_lists'] = [
        {'id': index + 1, 'number': number, 'current': True, 'lines': []}
        for index, number in enumerate(packing or [])
    ]
    save_orders(orders)


def test_inv_0057_links_erp_jobs_and_leaves_legacy_lines(client, monkeypatch):
    import qb_links
    from storage import load_customers, save_customers
    pushed = []
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: pushed.append('push'))
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_args, **_kwargs: pushed.append('push'))
    row = _inv_0057_qbo_row()
    parsed, _tax = quickbooks._qbo_sales_lines(row)
    assert len(parsed) == 10
    assert parsed[0]['description'].startswith('AF17.0359.VLD.vlad.Triple G')
    assert parsed[1]['total'] == 518.75
    assert parsed[-1]['description'] == 'IGU SAMPELS (no packing list)'
    assert quickbooks._customer_memo(row) == '5016, 6013, 6017, 1054, 5001'
    assert round(sum(item['total'] for item in parsed), 2) == 17533.40
    _users(client)
    customers = load_customers()
    customers['open-windows']['name'] = 'Open Windows Inc'
    customers['open-windows']['qb_manual_invoicing'] = True
    customers['harbor'] = {
        'id': 'harbor', 'name': 'Harbor Glass', 'tier': 'T2', 'status': 'active',
        'payment_terms': 'Net 30', 'credit_currency': 'usd',
    }
    save_customers(customers)
    _job(21, 'AF17.0359.VLD.vlad.Triple G', packing=['D261018002', 'D261124008'])
    _job(22, 'af30 0019 stv 0 derek', packing=['D261203002'])
    _job(23, 'Shop samples job', packing=['XF260911002'])
    _job(24, 'AF16.0215.ALX.Alex.Jacken', packing=['D261007003'])
    _job(25, 'AF16.0202.ALX.0.Haley Macdougall', customer_id='harbor')
    _job(26, 'Hold rack 1054')
    _job(28, 'AF17.0359.VLD.vlad.Triple G', issuer='ca', currency='cad')
    _job(29, 'Insulated Glass Units - USA Origin')
    append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'manual', 'order_id': 24,
        'customer_id': 'open-windows', 'company': 'Open Windows Inc',
        'project': 'AF16.0215.ALX.Alex.Jacken', 'issuer': 'us', 'currency': 'usd',
        'number': 'ERP-24',
        'items': [{'description': 'Glass', 'qty': 1, 'total': 10}],
        'lines': [{'description': 'Glass', 'qty': 1, 'total': 10}],
        'total': 10, 'balance': 10, 'voided': False, 'invoice_date': '2026-12-01',
    })
    stored = append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows Inc',
        'number': 'INV-0057', 'qbo_doc_number': 'INV-0057', 'qbo_id': '57', 'qbo_sync': 'synced',
        'currency': 'usd', 'project': '', 'customer_memo': quickbooks._customer_memo(row),
        'lines': parsed, 'items': parsed, 'total': 17533.40, 'balance': 17533.40,
        'voided': False, 'invoice_date': '2026-12-11', 'due_date': '2027-01-10',
        'payment_terms': 'Net 30',
    })
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert pushed == []
    triple = client.get('/api/orders/21').get_json()
    derek = client.get('/api/orders/22').get_json()
    chris = client.get('/api/orders/23').get_json()
    assert triple['invoice_state'] == 'invoiced'
    assert triple['qb_marked_by'] == 'QuickBooks sync'
    assert triple['qb_numbers'] == ['INV-0057']
    assert triple['qb_line_amount'] == 6057.74
    assert triple['qb_invoices'][0]['number'] == 'INV-0057'
    assert triple['qb_invoices'][0]['amount'] == 6057.74
    assert 'order totals' in triple['qb_split_reason'].lower()
    assert triple['qb_pending'] is False
    assert derek['qb_line_amount'] == 518.75
    assert derek['invoice_state'] == 'invoiced'
    assert chris['qb_line_amount'] == 3241.79
    assert {triple['qb_invoices'][0]['id'], derek['qb_invoices'][0]['id'], chris['qb_invoices'][0]['id']} == {stored['id']}
    jacken = client.get('/api/orders/24').get_json()
    assert jacken['qb_manual'] is False
    assert jacken['qb_invoices'] == []
    assert jacken['qb_conflicts'][0]['number'] == 'INV-0057'
    assert 'double invoice' in jacken['qb_conflicts'][0]['reason'].lower()
    cad = client.get('/api/orders/28').get_json()
    assert cad['invoice_state'] == 'invoiced'
    assert cad['qb_line_amount'] == 6057.74
    assert 'order totals' in cad['qb_split_reason'].lower()
    assert round(triple['qb_line_amount'] + cad['qb_line_amount'], 2) == 12115.48
    for order_id in (25, 26, 29):
        untouched = client.get('/api/orders/' + str(order_id)).get_json()
        assert untouched['qb_manual'] is False
        assert untouched['qb_invoices'] == []
    listed = client.get('/api/invoices?customer_id=open-windows&issuer=us').get_json()
    label = next(item for item in listed if item['number'] == 'INV-0057')['linked_label']
    assert label.count('AF17.0359.VLD.vlad.Triple G') == 1
    assert 'AF17.0359.VLD.vlad.Triple G' in label
    assert 'af30 0019 stv 0 derek' in label
    assert 'Shop samples job' in label
    page = client.get('/orders')
    assert b'Re-check QB links' in page.data
    again = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True})
    assert again.status_code == 200, again.get_json()
    assert again.get_json()['linked'] == []
    assert again.get_json()['conflicts'][0]['order_id'] == 24
    assert len(client.get('/api/orders/24').get_json()['qb_conflicts']) == 1
    assert pushed == []
    turned_off = client.put('/api/customers/open-windows', json={
        'name': 'Open Windows Inc', 'qb_manual_invoicing': False,
    })
    assert turned_off.status_code == 200, turned_off.get_json()
    _job(27, 'AF16.0202.ALX.0.Haley Macdougall', packing=['D261116001'])
    skipped = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True})
    assert skipped.status_code == 200, skipped.get_json()
    assert all(row.get('order_id') != 27 for row in skipped.get_json()['linked'])
    haley = client.get('/api/orders/27').get_json()
    assert haley['qb_manual'] is False
    still = client.get('/api/orders/22').get_json()
    assert still['invoice_state'] == 'invoiced'
    assert still['qb_invoices'][0]['number'] == 'INV-0057'
    assert len(load_invoices()) == 2
    client.post('/logout')
    assert login(client, 'buyer@open.example').status_code == 302
    assert client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).status_code == 403


def _store_inv_0057():
    row = _inv_0057_qbo_row()
    parsed, _tax = quickbooks._qbo_sales_lines(row)
    return append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows Inc',
        'number': 'INV-0057', 'qbo_doc_number': 'INV-0057', 'qbo_id': '57', 'qbo_sync': 'synced',
        'currency': 'usd', 'project': '', 'customer_memo': quickbooks._customer_memo(row),
        'lines': parsed, 'items': parsed, 'total': 17533.40, 'balance': 17533.40,
        'voided': False, 'invoice_date': '2026-12-11', 'due_date': '2027-01-10',
        'payment_terms': 'Net 30',
    })


def _change_notes(order):
    notes = []
    for entry in order.get('changelog') or []:
        for change in entry.get('changes') or []:
            notes.append(str(change.get('new') or ''))
    return notes


def test_triple_g_orders_link_by_job_name_without_packing_lists(client, monkeypatch):
    """Two Approved Canadian orders share one job name and have no packing lists.

    INV-0057 line 1 still links both of them. The USD line is split by the order
    totals until the packing lists D261018002 and D261124008 are uploaded.
    """
    from storage import load_customers, save_customers
    pushed = []
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: pushed.append('push'))
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_args, **_kwargs: pushed.append('push'))
    _users(client)
    customers = load_customers()
    customers['open-windows']['name'] = 'Open Windows Inc'
    customers['open-windows']['qb_manual_invoicing'] = True
    save_customers(customers)
    project = 'AF17.0359.VLD.vlad.Triple G'
    _job(5, project, issuer='ca', currency='cad', status='approved', total=11444.14, packing=[])
    _job(6, project, issuer='ca', currency='cad', status='made', total=5722.07, packing=[])
    _job(7, project, issuer='ca', currency='cad', status='voided', total=1000, packing=[])
    _job(22, 'AF30.0019.STV.0.Derek', issuer='ca', currency='cad', status='sent', total=900, packing=[])
    _store_inv_0057()
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert pushed == []
    first = client.get('/api/orders/5').get_json()
    second = client.get('/api/orders/6').get_json()
    derek = client.get('/api/orders/22').get_json()
    voided = client.get('/api/orders/7').get_json()
    assert first['status'] == 'approved'
    assert first['packing_lists'] == [] or first.get('packing_lists') in (None, [])
    assert first['invoice_state'] == 'invoiced'
    assert second['invoice_state'] == 'invoiced'
    assert derek['invoice_state'] == 'invoiced'
    assert voided['qb_manual'] is False
    assert voided['qb_invoices'] == []
    line = 12115.48
    weight = 11444.14 + 5722.07
    cents = int(round(line * 100))
    share_first = int((cents * 11444.14) / weight) / 100
    share_second = round(line - share_first, 2)
    assert first['qb_line_amount'] == share_first
    assert second['qb_line_amount'] == share_second
    assert round(first['qb_line_amount'] + second['qb_line_amount'], 2) == line
    assert first['qb_line_amount'] > second['qb_line_amount']
    assert first['qb_line_amount'] != 11444.14
    assert 'order totals' in first['qb_split_reason'].lower()
    assert 'packing lists are not uploaded' in first['qb_split_reason'].lower()
    assert 'not a currency conversion' in first['qb_split_reason'].lower()
    assert any('order totals' in note.lower() for note in _change_notes(first))
    assert derek['qb_line_amount'] == 518.75
    assert derek['qb_split_reason'] == 'Matched the job name on the QuickBooks line.'
    listed = client.get('/api/invoices?customer_id=open-windows&issuer=us').get_json()
    label = next(item for item in listed if item['number'] == 'INV-0057')['linked_label']
    assert label.count(project) == 1
    assert 'AF30.0019.STV.0.Derek' in label
    report = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True})
    assert report.status_code == 200, report.get_json()
    body = report.get_json()
    assert body['linked'] == []
    triple = [row for row in body['matches'] if row['project'] == project]
    assert {row['order_id'] for row in triple} == {5, 6}
    assert round(sum(row['amount'] for row in triple), 2) == line
    assert all('order totals' in row['reason'].lower() for row in triple)
    samples = [row for row in load_orders() if 'SAMPELS' in str(row.get('project') or '')]
    assert len(samples) == 1
    assert samples[0].get('qb_sync_legacy') is True
    assert samples[0].get('total') == 500
    void_row = next(row for row in body['skipped_orders'] if row['order_id'] == 7)
    assert 'voided' in void_row['reason'].lower()
    assert project in body['report']
    assert 'SAMPELS' in body['report']
    assert 'voided' in body['report'].lower()
    orders = load_orders()
    for order_id, number in ((5, 'D261018002'), (6, 'D261124008')):
        row = next(item for item in orders if item.get('id') == order_id)
        row['packing_lists'] = [{'id': 1, 'number': number, 'current': True, 'lines': []}]
    save_orders(orders)
    again = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True})
    assert again.status_code == 200, again.get_json()
    split = {row['order_id']: row for row in again.get_json()['matches'] if row['project'] == project}
    assert split[5]['amount'] == 6057.74
    assert split[6]['amount'] == 6057.74
    assert 'packing list numbers' in split[5]['reason'].lower()
    refreshed = client.get('/api/orders/5').get_json()
    notes = _change_notes(refreshed)
    assert any('order totals' in note.lower() for note in notes)
    assert any('packing list numbers' in note.lower() for note in notes)
    assert derek['qb_line_amount'] == client.get('/api/orders/22').get_json()['qb_line_amount']
    assert pushed == []


def test_a_quickbooks_sync_links_a_matching_line_without_writing_back(client, monkeypatch):
    from storage import load_customers, save_customers
    from tests.test_qbo_ingest import _post_webhook
    from tests.test_quickbooks import FakeQBO, _configure, _connect
    _configure(monkeypatch)
    _users(client)
    customers = load_customers()
    customers['open-windows']['qb_manual_invoicing'] = True
    save_customers(customers)
    _order(order_id=8, project='AF30.0019.STV.0.Derek')
    assert login(client, 'admin@oraglass.us').status_code == 302
    fake = FakeQBO()
    fake.invoices[0]['DocNumber'] = 'INV-0057'
    fake.invoices[0]['TotalAmt'] = 518.75
    fake.invoices[0]['Balance'] = 518.75
    fake.invoices[0]['TxnDate'] = '2026-12-11'
    fake.invoices[0]['DueDate'] = '2027-01-10'
    fake.invoices[0]['CustomerMemo'] = {'value': '5016, 6013, 6017, 1054, 5001'}
    fake.invoices[0]['Line'] = [{
        'Amount': 518.75,
        'Description': 'AF30.0019.STV.0.Derek, D261203002, HTS 7008.00.00.00 / Origin: USA',
        'DetailType': 'SalesItemLineDetail',
        'SalesItemLineDetail': {
            'Qty': 1,
            'UnitPrice': 518.75,
            'ItemRef': {'name': 'Insulated Glass Units - USA Origin'},
        },
    }]
    try:
        _connect(client, fake)
        quickbooks.upsert_link('customer', 'open-windows', '2', '0', 'qbo', realm_id='123456')
        before = len(fake.calls)
        created = _post_webhook(client, {'eventNotifications': [{
            'realmId': '123456',
            'dataChangeEvent': {'entities': [{'name': 'Invoice', 'id': '90', 'operation': 'Create'}]},
        }]})
        assert created.status_code == 200, created.get_json()
        fresh = fake.calls[before:]
        assert all(method != 'POST' for method, _url, _body in fresh)
        view = client.get('/api/orders/8').get_json()
        assert view['invoice_state'] == 'invoiced'
        assert view['qb_invoices'][0]['number'] == 'INV-0057'
        assert view['qb_line_amount'] == 518.75
        stored = next(row for row in load_invoices() if row.get('number') == 'INV-0057')
        assert stored['customer_memo'] == '5016, 6013, 6017, 1054, 5001'
        assert stored['lines'][0]['description'].startswith('AF30.0019.STV.0.Derek')
    finally:
        quickbooks.TRANSPORT = None


def test_a_marked_order_is_not_counted_twice_in_open_receivables(client):
    _users(client)
    _order(status='sent')
    assert login(client, 'admin@oraglass.us').status_code == 302
    before = open_receivables('open-windows', 'usd', load_orders(), [], [])
    assert before == 500
    assert _mark(client, number='QB-1').status_code == 200
    after = open_receivables('open-windows', 'usd', load_orders(), load_invoices(), [])
    assert after == 0
