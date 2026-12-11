"""A sent order becomes Made when every ERP line is packed. Legacy glass does not count."""

import io

import quickbooks
from storage import load_orders, save_orders
from tests.conftest import login, write_user


def _users(client):
    write_user('admin@oraglass.us', 'admin', customer_id='harbor-glass', customer_name='Harbor Glass')


def _line(name, pcs, floor, width, height):
    return {
        'name': name,
        'pcs': pcs,
        'floor': floor,
        'price_pc': 10,
        'sqf': 1,
        'total': 10 * pcs,
        'spec': {
            'width': width, 'height': height, 'unit': 'in',
            'glass1': 'Clear Glass 4mm', 'temper1': 'n/a',
        },
    }


def _order(status='sent', items=None, order_id=1):
    save_orders([{
        'id': order_id,
        'customer_id': 'harbor-glass',
        'company': 'Harbor Glass',
        'project': 'Lobby',
        'po': 'PO-9',
        'status': status,
        'currency': 'usd',
        'date': '2026-12-11',
        'items': items or [
            _line('Unit A', 2, 'W01', 24, 36),
            _line('Unit B', 1, 'W02', 20, 30),
        ],
        'total': 30,
        'igu_total': 30,
        'discount': {'type': 'percent', 'value': 0},
        'discount_amount': 0,
        'extra_charges': [],
        'shipments': [],
        'packing_lists': [],
        'changelog': [],
    }])


def _csv(rows):
    header = 'Customer,Project,PO,Packing List,Date,Rack,Serial Number,Quantity,Floor,Description'
    lines = [header]
    for row in rows:
        lines.append(','.join(str(cell) for cell in row))
    return '\n'.join(lines).encode()


def _upload(client, rows, name='xf.csv'):
    return client.post(
        '/api/packing-lists',
        data={'files': (io.BytesIO(_csv(rows)), name)},
        content_type='multipart/form-data',
    )


def _full_rows():
    return [
        ['Harbor Glass', 'Lobby', 'PO-9', 'XF9', '2026-12-11', '6017', 1, 2, 'W01', 'shop note'],
        ['Harbor Glass', 'Lobby', 'PO-9', 'XF9', '2026-12-11', '6017', 2, 1, 'W02', 'shop note'],
    ]


def test_a_fully_packed_sent_order_becomes_made(client, monkeypatch):
    called = []
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: called.append('push'))
    _users(client)
    _order('sent')
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/orders')
    assert b'packing_totals' in page.data
    assert b"packed + '/' + ordered" in page.data
    uploaded = _upload(client, _full_rows())
    assert uploaded.status_code == 200, uploaded.get_json()
    view = client.get('/api/orders/1').get_json()
    assert view['status'] == 'made'
    assert view['status_label'] == 'Made'
    assert view['packing_totals'] == {'ordered': 3, 'packed': 3, 'bo': 0}
    note = 'Status changed to Made automatically - all items packed, packing lists XF9.'
    assert any(
        change.get('new') == note
        for entry in view['changelog']
        for change in entry.get('changes') or []
    )
    assert called == []


def test_partial_packing_stays_sent_and_shows_the_count(client):
    _users(client)
    _order('sent')
    assert login(client, 'admin@oraglass.us').status_code == 302
    uploaded = _upload(client, [_full_rows()[0]])
    assert uploaded.status_code == 200, uploaded.get_json()
    view = client.get('/api/orders/1').get_json()
    assert view['status'] == 'sent'
    assert view['status_label'] == 'Sent to production'
    assert view['packing_totals']['packed'] == 2
    assert view['packing_totals']['ordered'] == 3
    assert view['pack_status'] == 'partial'


def test_legacy_glass_does_not_finish_the_order(client):
    _users(client)
    _order('sent', [
        _line('48 - 6mmSB60 VT T +16SS +4mmSolarCoat T +16SS +6mmClear T', 2, 'P45/1', 41.65, 111.42),
        _line('Unit B', 1, 'W02', 20, 30),
    ])
    # The stored name is a factory build. Give the first line millimetre sizes the receipt uses.
    orders = load_orders()
    orders[0]['items'][0]['spec'] = {
        'width': 1058, 'height': 2830, 'unit': 'mm',
        'glass1': '6mm SB60 VT', 'temper1': 'yes',
        'spacer1': '16mm Super Spacer', 'sealant1': 'polysulfide',
        'glass2': '4mm SolarCoat', 'temper2': 'yes',
        'spacer2': '16mm Super Spacer', 'sealant2': 'polysulfide',
        'glass3': '6mm Clear', 'temper3': 'yes',
    }
    save_orders(orders)
    text = """
Sold To: Harbor Glass
Job Name: Lobby
Sales Delivery: XF261211001  Date: 12/11/2026
6017 A2400*1220*2200(THK:380*2)
Total Pcs: 3
Total SQ/FT: 10
Total Weight: 100 LBS
(1) 2
1058 mm 2830 mm
P45/1
48 - 6mmSB60 VT T +16SS +4mmSolarCoat T +16SS +6mmClear T
(5) 1
1145 mm 1978 mm
W35/1
28 - 4mmSolarban60 VT Tempered +20mmSuperSpacer +4mmSolarCoat Tempered
""".encode()
    assert login(client, 'admin@oraglass.us').status_code == 302
    uploaded = client.post(
        '/api/packing-lists',
        data={'files': (io.BytesIO(text), 'xf.txt')},
        content_type='multipart/form-data',
    )
    assert uploaded.status_code == 200, uploaded.get_json()
    view = client.get('/api/orders/1').get_json()
    assert view['status'] == 'sent'
    assert view['packing_totals']['packed'] == 2
    assert view['packing_totals']['bo'] == 1
    assert view['packing_lists'][0]['legacy_lines']


def test_approved_and_delivered_orders_are_not_moved(client):
    _users(client)
    _order('approved', order_id=4)
    assert login(client, 'admin@oraglass.us').status_code == 302
    uploaded = _upload(client, _full_rows())
    assert uploaded.status_code == 200, uploaded.get_json()
    assert client.get('/api/orders/4').get_json()['status'] == 'approved'
    orders = load_orders()
    orders[0]['status'] = 'delivered'
    save_orders(orders)
    again = _upload(client, _full_rows(), 'xf-again.csv')
    assert again.status_code == 200, again.get_json()
    assert client.get('/api/orders/4').get_json()['status'] == 'delivered'


def test_removing_the_list_returns_only_an_automatic_made_order(client):
    _users(client)
    _order('sent')
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert _upload(client, _full_rows()).status_code == 200
    view = client.get('/api/orders/1').get_json()
    assert view['status'] == 'made'
    list_id = view['packing_lists'][0]['id']
    removed = client.delete(f'/api/orders/1/packing-lists/{list_id}')
    assert removed.status_code == 200, removed.get_json()
    back = removed.get_json()
    assert back['status'] == 'sent'
    assert any(
        'Sent to production' in str(change.get('new') or '')
        for entry in back['changelog']
        for change in entry.get('changes') or []
    )
    orders = load_orders()
    orders[0]['status'] = 'made'
    orders[0]['status_auto'] = ''
    orders[0]['packing_lists'] = view['packing_lists'] and [{
        'id': 7, 'current': True, 'number': 'XF9', 'rack': '6017', 'lines': [
            {'serial': 1, 'qty': 2}, {'serial': 2, 'qty': 1},
        ],
    }]
    save_orders(orders)
    kept = client.delete('/api/orders/1/packing-lists/7')
    assert kept.status_code == 200, kept.get_json()
    assert kept.get_json()['status'] == 'made'


def test_startup_recompute_marks_an_already_packed_order_made(client, monkeypatch):
    called = []
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: called.append('push'))
    _users(client)
    _order('sent')
    orders = load_orders()
    orders[0]['packing_lists'] = [{
        'id': 1, 'current': True, 'number': 'XF9', 'rack': '6017', 'lines': [
            {'serial': 1, 'qty': 2}, {'serial': 2, 'qty': 1},
        ],
    }]
    orders[0]['pack_status'] = 'packed'
    save_orders(orders)
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert client.get('/api/orders/1').get_json()['status'] == 'made'
    redone = client.post('/api/packing-lists/recompute')
    assert redone.status_code == 200, redone.get_json()
    assert redone.get_json()['made_orders'] == []
    assert client.get('/api/orders/1').get_json()['status'] == 'made'
    assert called == []
