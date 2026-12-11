"""Uploading a packing list that is already saved must say so, and must not stack a second copy."""

import io

import quickbooks
from storage import load_invoices, racks_path, read_json, save_invoices, save_orders, load_orders
from tests.conftest import login, write_user
from tests.test_packing_upload import SERIAL_LIST, _csv, _save_order, _upload, _users


def _packed_events():
    racks = read_json(racks_path(), {})
    events = []
    for row in (racks or {}).values():
        if isinstance(row, dict):
            events.extend(item for item in row.get('history') or [] if item.get('action') == 'packed')
    return events


def test_the_same_file_again_says_who_uploaded_it_and_adds_nothing(client, monkeypatch):
    called = []
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: called.append('push'))
    _users(client)
    _save_order()
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/orders')
    assert b'data-replace=' in page.data
    assert b'id="packing-unchanged"' in page.data
    assert b'id="packing-error"' in page.data
    first = _upload(client, 'xf1.txt', SERIAL_LIST.encode())
    assert first.status_code == 200, first.get_json()
    assert first.get_json()['results'][0]['kind'] == 'new'
    before = len(_packed_events())
    again = _upload(client, 'xf1-same.txt', SERIAL_LIST.encode())
    assert again.status_code == 200, again.get_json()
    body = again.get_json()
    assert body['saved'] == []
    unchanged = body['results'][0]
    assert unchanged['kind'] == 'unchanged'
    assert unchanged['message'].startswith('XF1 was already uploaded on ')
    assert 'by admin@oraglass.us. Nothing changed.' in unchanged['message']
    assert 'PT' in unchanged['message']
    view = client.get('/api/orders/1').get_json()
    assert view['packing_totals']['packed'] == 1
    assert [row['number'] for row in view['packing_lists']] == ['XF1']
    assert len(_packed_events()) == before
    assert called == []


def test_a_changed_list_waits_for_replace_and_does_not_touch_an_issued_invoice(client, monkeypatch):
    called = []
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: called.append('push'))
    _users(client)
    _save_order()
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert _upload(client, 'xf2.csv', _csv([
        ['Harbor Glass', 'Lobby', 'PO-9', 'XF2', '2026-10-29', 'R2', 1, 2, 'W01', 'first'],
        ['Harbor Glass', 'Lobby', 'PO-9', 'XF2', '2026-10-29', 'R2', 2, 2, 'W02', 'first'],
    ])).status_code == 200
    orders = load_orders()
    orders[0]['status'] = 'sent'
    orders[0]['shipments'] = [{'id': 1, 'number': 'SHIP-1', 'status': 'shipped', 'lines': []}]
    save_orders(orders)
    save_invoices([{
        'id': 9, 'number': 'INV-9', 'order_id': 1, 'kind': 'customer', 'voided': False,
        'qbo_id': '80', 'qbo_sync': 'synced',
        'items': [{'serial': 1, 'pcs': 2, 'total': 20, 'name': 'Unit A'}],
        'total': 20, 'balance': 20,
    }])
    changed = _upload(client, 'xf2-new.csv', _csv([
        ['Harbor Glass', 'Lobby', 'PO-9', 'XF2', '2026-10-30', 'R9', 1, 4, 'W01', 'more'],
        ['Harbor Glass', 'Lobby', 'PO-9', 'XF2', '2026-10-30', 'R9', 2, 1, 'W02', 'less'],
    ]))
    assert changed.status_code == 200, changed.get_json()
    preview = next(row for row in changed.get_json()['results'] if row['kind'] == 'changed')
    assert preview['number'] == 'XF2'
    diff = preview['preview']['differences']
    assert diff['rack']['old'] == 'R2'
    assert diff['rack']['new'] == 'R9'
    assert any(row['serial'] == 1 and 'qty' in row['fields'] for row in diff['changed'])
    effect = preview['preview']['effect'][0]
    assert effect['packed_before'] == 4
    assert effect['packed_after'] != effect['packed_before']
    warnings = ' '.join(item['message'] for item in preview['preview']['warnings'])
    assert 'INV-9' in warnings
    assert 'SHIP-1' in warnings
    assert client.get('/api/orders/1').get_json()['packing_totals']['packed'] == 4
    refused = client.post('/api/packing-lists/replace', json={'id': preview['id']})
    assert refused.status_code == 400
    confirmed = client.post('/api/packing-lists/replace', json={'id': preview['id'], 'confirm': True})
    assert confirmed.status_code == 200, confirmed.get_json()
    assert 'replaced by admin@oraglass.us' in confirmed.get_json()['message']
    view = client.get('/api/orders/1').get_json()
    assert any(
        change.get('new') == 'Packing list XF2 replaced by admin@oraglass.us.'
        for entry in view['changelog']
        for change in entry.get('changes') or []
    )
    assert len([row for row in view['packing_lists'] if row['number'] == 'XF2']) == 1
    invoice = next(row for row in load_invoices() if row.get('id') == 9)
    assert invoice['items'][0]['pcs'] == 2
    assert invoice['qbo_id'] == '80'
    assert invoice['total'] == 20
    assert called == []


def test_cancel_leaves_the_saved_list_in_place(client):
    _users(client)
    _save_order()
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert _upload(client, 'xf1.txt', SERIAL_LIST.encode()).status_code == 200
    changed = _upload(client, 'xf1-b.txt', SERIAL_LIST.replace('1\n1\n', '1\n4\n').encode())
    pending = next(row for row in changed.get_json()['results'] if row['kind'] == 'changed')
    cancelled = client.delete(f"/api/packing-lists/pending/{pending['id']}")
    assert cancelled.status_code == 200, cancelled.get_json()
    view = client.get('/api/orders/1').get_json()
    assert view['packing_totals']['packed'] == 1
    assert client.get('/api/packing-lists').get_json()['pending'] == []


def test_each_file_in_one_upload_gets_its_own_result(client):
    _users(client)
    _save_order()
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert _upload(client, 'xf1.txt', SERIAL_LIST.encode()).status_code == 200
    both = client.post(
        '/api/packing-lists',
        data={
            'files': [
                (io.BytesIO(SERIAL_LIST.encode()), 'xf1-again.txt'),
                (io.BytesIO(_csv([
                    ['Harbor Glass', 'Lobby', 'PO-9', 'XF7', '2026-10-29', 'R7', 2, 1, 'W02', 'new list'],
                ])), 'xf7.csv'),
                (io.BytesIO(b''), 'empty.txt'),
            ],
        },
        content_type='multipart/form-data',
    )
    assert both.status_code == 200, both.get_json()
    kinds = [(row.get('number') or row.get('filename'), row['kind']) for row in both.get_json()['results']]
    assert ('XF1', 'unchanged') in kinds
    assert ('XF7', 'new') in kinds
    assert any(row['kind'] == 'error' and 'empty' in (row.get('message') or '').lower() for row in both.get_json()['results'])
    view = client.get('/api/orders/1').get_json()
    assert sorted(row['number'] for row in view['packing_lists']) == ['XF1', 'XF7']
    assert view['packing_totals']['packed'] == 2
