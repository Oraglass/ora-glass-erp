"""A later order can reuse a job name after the earlier order was invoiced."""

import io

from storage import append_invoice, load_orders, save_orders
from tests.conftest import login, write_user


PROJECT = 'AF17.0359.VLD.vlad.Triple G'


def _ready(client):
    write_user('admin@oraglass.us', 'admin', customer_id='open-windows', customer_name='Open Windows')
    from storage import load_customers, save_customers
    customers = load_customers()
    customers['open-windows']['qb_manual_invoicing'] = True
    save_customers(customers)


def _order(order_id, date, project=PROJECT, customer_id='open-windows'):
    save_orders(load_orders() + [{
        'id': order_id,
        'customer_id': customer_id,
        'company': 'Open Windows' if customer_id == 'open-windows' else 'Maple Glass',
        'project': project,
        'status': 'approved',
        'currency': 'cad',
        'issuer': 'ca',
        'date': date,
        'total': 100,
        'items': [{
            'name': 'Unit', 'pcs': 1, 'floor': 'W01', 'price_pc': 100, 'sqf': 10, 'total': 100,
            'spec': {'width': 24, 'height': 36, 'unit': 'in', 'glass1': 'Clear', 'temper1': 'n/a'},
        }],
        'shipments': [],
        'packing_lists': [],
        'changelog': [],
    }])


def _qb(number, description, amount, qbo_id):
    return append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows',
        'number': number, 'qbo_doc_number': number, 'qbo_id': qbo_id, 'currency': 'usd',
        'lines': [{'description': description, 'qty': 1, 'total': amount, 'amount': amount}],
        'items': [{'description': description, 'qty': 1, 'total': amount, 'amount': amount}],
        'total': amount, 'balance': amount, 'voided': False, 'invoice_date': '2026-12-17',
    })


def test_a_new_invoice_links_the_newer_uninvoiced_order(client):
    _ready(client)
    _order(2, '2026-01-15')
    _qb('INV-1', PROJECT, 100, '1')
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).status_code == 200
    assert client.get('/api/orders/2').get_json()['invoice_state'] == 'invoiced'
    _order(9, '2026-12-11')
    _qb('INV-2', PROJECT + ', D261200099', 80, '2')
    again = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True})
    assert again.status_code == 200, again.get_json()
    fresh = client.get('/api/orders/9').get_json()
    older = client.get('/api/orders/2').get_json()
    assert fresh['invoice_state'] == 'invoiced'
    assert fresh['qb_line_amount'] == 80
    assert fresh['qb_invoices'][0]['number'] == 'INV-2'
    assert older['qb_invoices'][0]['number'] == 'INV-1'
    assert older['qb_conflicts'] == []
    assert 'double invoice' not in again.get_json()['report'].lower()


def test_without_a_new_order_the_double_invoice_warning_stays(client):
    _ready(client)
    _order(2, '2026-01-15')
    append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'manual', 'order_id': 2,
        'customer_id': 'open-windows', 'company': 'Open Windows', 'project': PROJECT,
        'issuer': 'us', 'currency': 'usd', 'number': 'ERP-2',
        'lines': [{'description': 'Glass', 'qty': 1, 'total': 10}],
        'items': [{'description': 'Glass', 'qty': 1, 'total': 10}],
        'total': 10, 'balance': 10, 'voided': False, 'invoice_date': '2026-02-01',
    })
    _qb('INV-9', PROJECT, 50, '9')
    assert login(client, 'admin@oraglass.us').status_code == 302
    body = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).get_json()
    assert body['conflicts'][0]['order_id'] == 2
    order = client.get('/api/orders/2').get_json()
    assert order['qb_manual'] is False
    assert 'double invoice' in order['qb_conflicts'][0]['reason'].lower()


def test_several_newer_orders_wait_unless_a_packing_list_number_picks_one(client):
    _ready(client)
    _order(2, '2026-01-15')
    _qb('INV-1', PROJECT, 100, '1')
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).status_code == 200
    _order(9, '2026-12-16')
    _order(10, '2026-12-11')
    _qb('INV-2', PROJECT + ', D261200099', 80, '2')
    waiting = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).get_json()
    assert waiting['linked'] == []
    choice = waiting['confirmations'][0]
    assert {row['order_id'] for row in choice['orders']} == {9, 10}
    assert client.get('/api/orders/9').get_json()['qb_manual'] is False
    assert client.get('/api/orders/10').get_json()['qb_manual'] is False
    assert client.get('/api/orders/2').get_json()['qb_conflicts'] == []
    linked = client.post('/api/orders/replacement-link', json={
        'confirm': True, 'order_id': 10, 'invoice_id': choice['invoice_id'],
    })
    assert linked.status_code == 200, linked.get_json()
    assert client.get('/api/orders/10').get_json()['qb_invoices'][0]['number'] == 'INV-2'
    assert client.get('/api/orders/9').get_json()['qb_manual'] is False
    quiet = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).get_json()
    assert quiet['confirmations'] == []
    assert client.get('/api/orders/9').get_json()['qb_manual'] is False


def test_a_packing_list_number_on_the_line_picks_one_newer_order(client):
    _ready(client)
    _order(2, '2026-01-15')
    _qb('INV-1', PROJECT, 100, '1')
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).status_code == 200
    _order(9, '2026-12-11')
    _order(10, '2026-12-12')
    orders = load_orders()
    row = next(item for item in orders if item.get('id') == 9)
    row['packing_lists'] = [{'id': 1, 'current': True, 'number': 'D261200099', 'lines': []}]
    save_orders(orders)
    _qb('INV-2', PROJECT + ', D261200099', 80, '2')
    picked = client.post('/api/orders/quickbooks-links/recheck', json={'confirm': True}).get_json()
    assert [row.get('order_id') for row in picked['linked']] == [9]
    assert picked['confirmations'] == []
    assert client.get('/api/orders/9').get_json()['qb_line_amount'] == 80
    assert client.get('/api/orders/10').get_json()['qb_manual'] is False
    assert client.get('/api/orders/2').get_json()['qb_conflicts'] == []


def _packing(project, number):
    text = (
        'Sold To: Open Windows\n'
        f'Job Name: {project}\n'
        f'Sales Delivery: {number}  Date: 12/11/2026\n'
        '1054 A1900*1220*1800\n'
        '(1) 1\n24 36\n609.6 mm 914.4 mm\n'
    )
    return (io.BytesIO(text.encode()), f'{number}.pdf.txt')


def test_a_packing_list_for_a_reinvoiced_job_goes_to_the_new_order(client):
    _ready(client)
    _order(2, '2026-01-15', project='AF30.0026.STV.Dawn Searle')
    append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'manual', 'order_id': 2,
        'customer_id': 'open-windows', 'company': 'Open Windows',
        'project': 'AF30.0026.STV.Dawn Searle', 'issuer': 'us', 'currency': 'usd',
        'number': 'ERP-2',
        'lines': [{'description': 'Glass', 'qty': 1, 'total': 10}],
        'items': [{'description': 'Glass', 'qty': 1, 'total': 10}],
        'total': 10, 'balance': 10, 'voided': False, 'invoice_date': '2026-02-01',
    })
    _order(9, '2026-12-11', project='AF30.0026.STV.Dawn Searle')
    _order(10, '2026-12-12', project='AF30.0026.STV.Dawn Searle')
    assert login(client, 'admin@oraglass.us').status_code == 302
    uploaded = client.post(
        '/api/packing-lists',
        data={'files': _packing('AF.30.0026.STV.0.Dawn Searle', 'XF261200010')},
        content_type='multipart/form-data',
    )
    assert uploaded.status_code == 200, uploaded.get_json()
    review = uploaded.get_json()['review'][0]
    assert review['reason'] == 'ambiguous'
    assert {row['id'] for row in review['candidates']} == {9, 10}
    assert uploaded.get_json()['saved'] == []
    orders = load_orders()
    orders[:] = [row for row in orders if row.get('id') != 10]
    save_orders(orders)
    alone = client.post(
        '/api/packing-lists',
        data={'files': _packing('AF.30.0026.STV.0.Dawn Searle', 'XF261200011')},
        content_type='multipart/form-data',
    )
    assert alone.status_code == 200, alone.get_json()
    assert alone.get_json()['saved'][0]['order_id'] == 9
