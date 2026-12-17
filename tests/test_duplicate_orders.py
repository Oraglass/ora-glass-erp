"""Legacy placeholders that repeat a real job are reviewed, then merged on purpose."""

import io

import quickbooks
from storage import append_invoice, load_orders, save_orders
from tests.conftest import login, write_user
from tests.test_qb_manual_invoice import _inv_0057_qbo_row, _job, _store_inv_0057


PAIRS = (
    (17, 'PETER DZIEKIWICZ VF17.0336.VLD', 2, 'VF17.0336.VLD.Peter Dziekiwicz'),
    (18, 'DHARAMBIR SINGH VF17.0319.VLD', 4, 'VF17.0319.VLD.Dharambir Singh'),
    (15, '6759.steven.1163658 BC. Ltd', 8, '1163658.steven.6759'),
    (12, 'AF.30.0026.STV.0.Dawn Searle', 9, 'AF30.0026.STV.Dawn Searle'),
    (14, 'HALEY MACDOUGALL AF16.0202.ALX', 10, 'AF16.0202.ALX.0.Haley Macdougall'),
    (16, 'serge.Sartori 17.0252.VLD', 11, '17.0252.VLD.serge.Sartori'),
    (20, 'ALEX.JACKEN AF16.0215.ALX', 22, 'AF16.0215.ALX.Alex.Jacken'),
)
POSSIBLE = (
    (13, 'AF17.0413.VLD.Keith Pagnac', 3, 'AF17.0413.VLD.Keith Pagnac.HH'),
    (19, 'CHRIS MILLS AF17.0394.VLD', 21, 'AF17.0394.VLD.vlad.Chris Mills'),
)


def _open_windows(client):
    write_user('admin@oraglass.us', 'admin', customer_id='open-windows', customer_name='Open Windows')
    from storage import load_customers, save_customers
    customers = load_customers()
    customers['open-windows']['name'] = 'Open Windows'
    customers['open-windows']['qb_manual_invoicing'] = True
    save_customers(customers)


def _pair_orders():
    for legacy_id, legacy_name, real_id, real_name in PAIRS + POSSIBLE:
        _job(real_id, real_name, status='sent', currency='cad', issuer='ca', total=100)
        _job(legacy_id, legacy_name, status='approved', currency='usd', total=0)
        orders = load_orders()
        legacy = next(row for row in orders if row.get('id') == legacy_id)
        legacy['legacy'] = True
        legacy['notes'] = 'Legacy job. Packed before this order was in the ERP.'
        save_orders(orders)


def test_live_name_formats_are_the_same_job_and_are_not_merged_alone(client):
    _open_windows(client)
    _pair_orders()
    _job(30, 'VF99.0001.VLD.Alex One', status='sent')
    _job(31, 'VF99.0001.VLD.Alex Two', status='approved')
    _job(32, 'ALEX VF99.0001.VLD', status='approved', total=0)
    _job(33, 'Old courtyard job', status='approved', total=0)
    orders = load_orders()
    for order_id in (32, 33):
        row = next(item for item in orders if item.get('id') == order_id)
        row['legacy'] = True
    save_orders(orders)
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/orders')
    assert b'Review duplicate orders' in page.data
    preview = client.get('/api/orders/duplicates')
    assert preview.status_code == 200, preview.get_json()
    body = preview.get_json()
    found = {(row['legacy_id'], row['order_id']) for row in body['pairs']}
    assert found == {(legacy_id, real_id) for legacy_id, _legacy_name, real_id, _real_name in PAIRS}
    asked = {(row['legacy_id'], row['order_id']) for row in body['possible'] if row.get('kind') == 'order'}
    assert {(legacy_id, real_id) for legacy_id, _legacy_name, real_id, _real_name in POSSIBLE} <= asked
    assert all(row['reason'] == 'Possible match, confirm?' for row in body['possible'] if row.get('kind') == 'order')
    assert all(row['legacy_id'] != 33 for row in body['pairs'] + body['ambiguous'])
    asked_alex = {row['order_id'] for row in body['possible'] if row.get('legacy_id') == 32}
    assert asked_alex == {30, 31}
    assert all(row['legacy_id'] != 32 for row in body['ambiguous'])
    refused = client.post('/api/orders/duplicates/merge', json={'legacy_id': 17, 'order_id': 2})
    assert refused.status_code == 400
    assert next(row for row in load_orders() if row['id'] == 17)['status'] == 'approved'


def test_merging_moves_the_list_the_rack_and_the_quickbooks_link(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_args, **_kwargs: None)
    _open_windows(client)
    _job(3, 'AF17.0413.VLD.Keith Pagnac.HH', status='sent', currency='cad', issuer='ca', total=2353.09)
    _job(13, 'AF17.0413.VLD.Keith Pagnac', status='approved', currency='usd', total=0)
    orders = load_orders()
    real = next(row for row in orders if row.get('id') == 3)
    real['items'][0]['pcs'] = 12
    legacy = next(row for row in orders if row.get('id') == 13)
    legacy['legacy'] = True
    legacy['qb_manual'] = {'at': '2026-12-11T18:00:00+00:00', 'by': 'QuickBooks sync', 'numbers': ['INV-0057'], 'auto': True, 'amount': 100}
    legacy['packing_lists'] = [{
        'id': 1, 'current': True, 'number': 'D261018002', 'rack': '5016', 'racks': ['5016'],
        'filename': 'keith.txt', 'stored': '', 'lines': [{
            'serial': 1, 'qty': 12, 'floor': 'W01', 'description': 'Unit',
            'width_mm': 609.6, 'height_mm': 914.4,
        }],
    }]
    save_orders(orders)
    stored = append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows',
        'number': 'INV-0057', 'qbo_doc_number': 'INV-0057', 'qbo_id': '57',
        'currency': 'usd', 'lines': [], 'items': [], 'total': 100, 'balance': 100,
        'voided': False, 'invoice_date': '2026-12-11',
    })
    import qb_links
    qb_links.remember_link(13, stored['id'], 'quickbooks', auto=True, amount=100, reason='Matched the job name.')
    assert login(client, 'admin@oraglass.us').status_code == 302
    preview = client.get('/api/orders/duplicates').get_json()
    pair = next(row for row in preview['possible'] if row.get('legacy_id') == 13)
    assert pair['order_id'] == 3
    assert pair['reason'] == 'Possible match, confirm?'
    assert all(row.get('legacy_id') != 13 for row in preview['pairs'])
    assert pair['packing_lists'] == ['D261018002']
    assert pair['racks'] == ['5016']
    assert pair['packed_qty'] == 12
    assert pair['qb_invoiced'] is True
    assert pair['qb_numbers'] == ['INV-0057']
    merged = client.post('/api/orders/job-decisions', json={
        'confirm': True, 'decision': 'same', 'legacy_id': 13, 'order_id': 3,
        'customer_id': 'open-windows',
        'left': 'AF17.0413.VLD.Keith Pagnac',
        'right': 'AF17.0413.VLD.Keith Pagnac.HH',
    })
    assert merged.status_code == 200, merged.get_json()
    assert merged.get_json()['pairs'] == []
    real = client.get('/api/orders/3').get_json()
    placeholder = next(row for row in load_orders() if row['id'] == 13)
    assert placeholder['status'] == 'voided'
    assert placeholder.get('qb_manual') in (None, {})
    assert placeholder['packing_lists'] == []
    assert real['qb_manual'] is True
    assert real['qb_numbers'] == ['INV-0057']
    assert any(row.get('number') == 'D261018002' for row in real['packing_lists'])
    assert real['pack_status'] == 'packed'
    assert real['status'] == 'made'
    assert any('Merged legacy order 13' in str(change.get('new') or '') for entry in real['changelog'] for change in entry.get('changes') or [])
    assert qb_links.links_for_order(3)[0]['invoice_id'] == stored['id']
    assert qb_links.links_for_order(13) == []


def test_merge_all_leaves_an_ambiguous_job_and_a_genuine_legacy_job(client):
    _open_windows(client)
    _job(2, 'VF17.0336.VLD.Peter Dziekiwicz', status='sent', currency='cad', issuer='ca')
    _job(9, 'AF30.0026.STV.Dawn Searle', status='approved', currency='cad', issuer='ca')
    _job(17, 'PETER DZIEKIWICZ VF17.0336.VLD', status='approved', total=0)
    _job(12, 'AF.30.0026.STV.0.Dawn Searle', status='approved', total=0)
    _job(33, 'Old courtyard job', status='approved', total=0)
    orders = load_orders()
    for order_id in (17, 12, 33):
        row = next(item for item in orders if item.get('id') == order_id)
        row['legacy'] = True
    save_orders(orders)
    assert login(client, 'admin@oraglass.us').status_code == 302
    refused = client.post('/api/orders/duplicates/merge-all', json={})
    assert refused.status_code == 400
    assert next(row for row in load_orders() if row['id'] == 17)['status'] == 'approved'
    merged = client.post('/api/orders/duplicates/merge-all', json={'confirm': True})
    assert merged.status_code == 200, merged.get_json()
    assert {(row['legacy_id'], row['order_id']) for row in merged.get_json()['merged']} == {(17, 2), (12, 9)}
    assert merged.get_json()['pairs'] == []
    kept = next(row for row in load_orders() if row['id'] == 33)
    assert kept['legacy'] is True
    assert kept['status'] == 'approved'


def _packing(project, number='XF261123003'):
    text = (
        'Sold To: Open Windows\n'
        f'Job Name: {project}\n'
        f'Sales Delivery: {number}  Date: 11/23/2026\n'
        '1054 A1900*1220*1800\n'
        '(1) 2\n24 36\n609.6 mm 914.4 mm\n'
    )
    return (io.BytesIO(text.encode()), f'{number}.pdf.txt')


def test_a_packing_list_uses_the_real_order_when_the_job_name_is_reversed(client):
    _open_windows(client)
    _job(9, 'AF30.0026.STV.Dawn Searle', status='sent', currency='cad', issuer='ca')
    assert login(client, 'admin@oraglass.us').status_code == 302
    uploaded = client.post(
        '/api/packing-lists',
        data={'files': _packing('AF.30.0026.STV.0.Dawn Searle')},
        content_type='multipart/form-data',
    )
    assert uploaded.status_code == 200, uploaded.get_json()
    body = uploaded.get_json()
    assert body['review'] == []
    assert body['saved'][0]['order_id'] == 9
    assert all(not row.get('legacy') for row in load_orders())
    queued = client.post(
        '/api/packing-lists',
        data={'files': _packing('Some brand new courtyard', 'XF261123010')},
        content_type='multipart/form-data',
    )
    review = queued.get_json()['review'][0]
    assigned = client.post(f"/api/packing-inbox/{review['id']}/assign", json={'order_id': 'legacy', 'customer_id': 'open-windows'})
    assert assigned.status_code == 200, assigned.get_json()
    assert assigned.get_json()['legacy'] is True
    kept = next(row for row in load_orders() if row.get('id') == assigned.get_json()['order_id'])
    assert kept['legacy'] is True
    assert kept['project'] == 'Some brand new courtyard'


def test_choosing_legacy_attaches_to_the_real_order_instead(client):
    _open_windows(client)
    _job(9, 'Some other ERP job', status='sent')
    assert login(client, 'admin@oraglass.us').status_code == 302
    uploaded = client.post(
        '/api/packing-lists',
        data={'files': _packing('AF.30.0026.STV.0.Dawn Searle')},
        content_type='multipart/form-data',
    )
    review = uploaded.get_json()['review'][0]
    orders = load_orders()
    row = next(item for item in orders if item.get('id') == 9)
    row['project'] = 'AF30.0026.STV.Dawn Searle'
    save_orders(orders)
    assigned = client.post(
        f"/api/packing-inbox/{review['id']}/assign",
        json={'order_id': 'legacy', 'customer_id': 'open-windows'},
    )
    assert assigned.status_code == 200, assigned.get_json()
    assert assigned.get_json()['legacy'] is False
    assert assigned.get_json()['order_id'] == 9
    assert assigned.get_json()['created'] is False
    assert all(not item.get('legacy') for item in load_orders())


def test_an_extra_word_asks_before_a_packing_list_is_saved(client):
    _open_windows(client)
    _job(3, 'AF17.0413.VLD.Keith Pagnac.HH', status='sent', currency='cad', issuer='ca')
    assert login(client, 'admin@oraglass.us').status_code == 302
    uploaded = client.post(
        '/api/packing-lists',
        data={'files': _packing('AF17.0413.VLD.Keith Pagnac', 'XF261200013')},
        content_type='multipart/form-data',
    )
    assert uploaded.status_code == 200, uploaded.get_json()
    body = uploaded.get_json()
    assert body['saved'] == []
    review = body['review'][0]
    assert review['reason'] == 'possible'
    assert review['message'] == 'Possible match, confirm?'
    assert review['candidates'][0]['id'] == 3
    assert all(not row.get('legacy') for row in load_orders())
    page = client.get('/orders')
    assert b'Possible match, confirm?' in page.data
    assert b'Same job, link/merge' in page.data
    assert b'Different order' in page.data
    different = client.post('/api/orders/job-decisions', json={
        'confirm': True, 'decision': 'different', 'customer_id': 'open-windows',
        'inbox_id': review['id'], 'order_id': 3,
        'left': 'AF17.0413.VLD.Keith Pagnac', 'right': 'AF17.0413.VLD.Keith Pagnac.HH',
    })
    assert different.status_code == 200, different.get_json()
    again = client.post(
        '/api/packing-lists',
        data={'files': _packing('AF17.0413.VLD.Keith Pagnac', 'XF261200014')},
        content_type='multipart/form-data',
    )
    assert again.get_json()['saved'] == []
    assert again.get_json()['review'][0]['reason'] == 'no_match'
    kept = client.post('/api/orders/job-decisions', json={
        'confirm': False, 'decision': 'different', 'customer_id': 'open-windows',
        'left': 'AF17.0413.VLD.Keith Pagnac', 'right': 'AF17.0413.VLD.Keith Pagnac.HH',
    })
    assert kept.status_code == 400


def test_a_quickbooks_line_with_an_extra_word_is_not_linked_until_confirmed(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_args, **_kwargs: None)
    _open_windows(client)
    _job(3, 'AF17.0413.VLD.Keith Pagnac.HH', status='sent', currency='cad', issuer='ca', total=2353.09)
    _job(2, 'VF17.0336.VLD.Peter Dziekiwicz', status='sent', currency='cad', issuer='ca', total=156.45)
    parsed = [
        {'description': 'PETER DZIEKIWICZ VF17.0336.VLD, D261124002', 'qty': 1, 'total': 111.79, 'amount': 111.79},
        {'description': 'AF17.0413.VLD.Keith Pagnac', 'qty': 1, 'total': 2353.09, 'amount': 2353.09},
    ]
    append_invoice({
        'doc_type': 'invoice', 'kind': 'customer', 'source': 'quickbooks', 'qbo_origin': True,
        'imported': True, 'issuer': 'us', 'customer_id': 'open-windows', 'company': 'Open Windows',
        'number': 'INV-0057', 'qbo_doc_number': 'INV-0057', 'qbo_id': '57', 'currency': 'usd',
        'lines': parsed, 'items': parsed, 'total': 2464.88, 'balance': 2464.88,
        'voided': False, 'invoice_date': '2026-12-11',
    })
    assert login(client, 'admin@oraglass.us').status_code == 302
    keith = client.get('/api/orders/3').get_json()
    peter = client.get('/api/orders/2').get_json()
    assert keith['qb_manual'] is False
    assert peter['invoice_state'] == 'invoiced'
    assert peter['qb_line_amount'] == 111.79
    preview = client.get('/api/orders/duplicates').get_json()
    asked = next(row for row in preview['possible'] if row.get('kind') == 'quickbooks' and row['order_id'] == 3)
    assert asked['reason'] == 'Possible match, confirm?'
    assert 'Keith Pagnac' in asked['description']
    assert 'HH' not in asked['description']
    assert 'HH' in asked['project']
    linked = client.post('/api/orders/job-decisions', json={
        'confirm': True, 'decision': 'same', 'customer_id': 'open-windows',
        'order_id': 3, 'invoice_id': asked['invoice_id'],
        'left': asked['description'], 'right': asked['project'],
    })
    assert linked.status_code == 200, linked.get_json()
    keith = client.get('/api/orders/3').get_json()
    assert keith['invoice_state'] == 'invoiced'
    hidden = client.post('/api/orders/job-decisions', json={
        'confirm': True, 'decision': 'different', 'customer_id': 'open-windows',
        'order_id': 3, 'left': 'AF17.0413.VLD.Keith Pagnac.HH', 'right': 'AF17.0413.VLD.Keith Pagnac',
    })
    assert hidden.status_code == 200, hidden.get_json()
    assert all(not (row.get('order_id') == 3 and row.get('kind') == 'quickbooks') for row in hidden.get_json()['possible'])


def test_inv_0057_links_the_real_orders_and_not_the_placeholders(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_args, **_kwargs: None)
    _open_windows(client)
    _pair_orders()
    _job(5, 'AF17.0359.VLD.vlad.Triple G', issuer='ca', currency='cad', status='approved', total=11444.14, packing=[])
    _job(6, 'AF17.0359.VLD.vlad.Triple G', issuer='ca', currency='cad', status='made', total=5722.07, packing=[])
    _store_inv_0057()
    assert login(client, 'admin@oraglass.us').status_code == 302
    first = client.get('/api/orders/5').get_json()
    second = client.get('/api/orders/6').get_json()
    peter = client.get('/api/orders/2').get_json()
    placeholder = client.get('/api/orders/17').get_json()
    keith = client.get('/api/orders/3').get_json()
    assert first['invoice_state'] == 'invoiced'
    assert second['invoice_state'] == 'invoiced'
    assert round(first['qb_line_amount'] + second['qb_line_amount'], 2) == 12115.48
    assert 'order totals' in first['qb_split_reason'].lower()
    assert peter['invoice_state'] == 'invoiced'
    assert peter['qb_line_amount'] == 111.79
    assert placeholder['invoice_state'] == 'not_invoiced'
    assert placeholder['qb_line_amount'] is None
    assert keith['qb_manual'] is False
    listed = client.get('/api/invoices?customer_id=open-windows&issuer=us').get_json()
    label = next(item for item in listed if item['number'] == 'INV-0057')['linked_label']
    assert label.count('AF17.0359.VLD.vlad.Triple G') == 1
    assert 'VF17.0336.VLD.Peter Dziekiwicz' in label
    assert 'PETER DZIEKIWICZ' not in label
