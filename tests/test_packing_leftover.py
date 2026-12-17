"""Unmatched packing rows become one legacy order, even when the job name is already real.

Open Windows Triple G receipts mix ERP triples with doubles that were never entered.
The doubles stay off the real order's packed count and live on a leftover legacy order.
"""

import quickbooks
from storage import load_orders, save_orders
from tests.conftest import login
from tests.test_mixed_packing import (
    LISTS,
    PROJECT,
    _save_triple,
    _upload,
    _users,
)


def _glass_pcs(prefix):
    total = 0
    for spec in LISTS.values():
        for _serial, qty, _width, _height, _floor, build in spec['rows']:
            if build.startswith(prefix):
                total += qty
    return total


def _leftovers():
    return [row for row in load_orders() if row.get('packing_leftover') and row.get('status') != 'voided']


def test_unmatched_triple_g_lines_become_one_packed_legacy_order(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: None)
    monkeypatch.setattr(quickbooks, 'push_document', lambda *_args, **_kwargs: None)
    _users(client)
    _save_triple(order_id=5)
    assert login(client, 'admin@oraglass.us').status_code == 302
    for number in LISTS:
        uploaded = _upload(client, number)
        assert uploaded.status_code == 200, uploaded.get_json()
    real = client.get('/api/orders/5').get_json()
    matched = _glass_pcs('48')
    extra = _glass_pcs('28')
    assert real['packing_totals']['packed'] == matched
    assert real['packing_totals']['ordered'] == matched + 1
    assert real['legacy'] is False
    leftovers = _leftovers()
    assert len(leftovers) == 1
    leftover_id = leftovers[0]['id']
    shown = client.get(f'/api/orders/{leftover_id}').get_json()
    assert shown['legacy'] is True
    assert shown['packing_leftover'] is True
    assert shown['leftover_of'] == [5]
    assert shown['project'] == PROJECT
    assert shown['pack_status'] == 'packed'
    assert shown['pack_status_label'] == 'Packed'
    assert shown['invoice_state'] == 'not_invoiced'
    assert shown['invoice_state_label'] == 'Not invoiced'
    assert shown['packing_totals']['packed'] == extra
    assert shown['packing_totals']['bo'] == 0
    assert len(shown['packing_lists']) == 3
    review = client.get('/api/orders/duplicates').get_json()
    assert all(row.get('legacy_id') != leftover_id for row in review['pairs'])
    assert all(row.get('legacy_id') != leftover_id for row in review['possible'])
    assert review['leftovers'][0]['legacy_id'] == leftover_id
    assert review['leftovers'][0]['order_id'] == 5
    assert 'Not a duplicate' in review['leftovers'][0]['reason']
    refused = client.post('/api/orders/duplicates/merge', json={
        'confirm': True, 'legacy_id': leftover_id, 'order_id': 5,
    })
    assert refused.status_code == 400
    assert 'not a duplicate' in refused.get_json()['error'].lower()


def test_uploading_the_same_list_again_does_not_duplicate_the_leftover(client):
    _users(client)
    _save_triple(order_id=5)
    assert login(client, 'admin@oraglass.us').status_code == 302
    first = _upload(client, 'XF261211001')
    assert first.status_code == 200, first.get_json()
    before = client.get(f"/api/orders/{_leftovers()[0]['id']}").get_json()
    packed = before['packing_totals']['packed']
    assert packed == sum(row[1] for row in LISTS['XF261211001']['rows'] if row[5].startswith('28'))
    again = _upload(client, 'XF261211001')
    assert again.status_code == 200, again.get_json()
    assert again.get_json()['results'][0]['kind'] == 'unchanged'
    leftovers = _leftovers()
    assert len(leftovers) == 1
    shown = client.get(f"/api/orders/{leftovers[0]['id']}").get_json()
    assert shown['packing_totals']['packed'] == packed
    current = [row for row in shown['packing_lists'] if row['number'] == 'XF261211001']
    assert len(current) == 1


def test_rematch_builds_a_legacy_order_for_lines_already_saved(client):
    _users(client)
    _save_triple(order_id=5)
    assert login(client, 'admin@oraglass.us').status_code == 302
    for number in LISTS:
        assert _upload(client, number).status_code == 200
    extra = _glass_pcs('28')
    save_orders([row for row in load_orders() if not row.get('packing_leftover')])
    assert _leftovers() == []
    redone = client.post('/api/packing-lists/recompute')
    assert redone.status_code == 200, redone.get_json()
    leftovers = _leftovers()
    assert len(leftovers) == 1
    shown = client.get(f"/api/orders/{leftovers[0]['id']}").get_json()
    assert shown['packing_totals']['packed'] == extra
    assert shown['leftover_of'] == [5]
    assert shown['invoice_state'] == 'not_invoiced'
    real = client.get('/api/orders/5').get_json()
    assert real['packing_totals']['packed'] == _glass_pcs('48')
    quiet = client.post('/api/packing-lists/recompute')
    assert quiet.status_code == 200, quiet.get_json()
    assert quiet.get_json()['corrected'] == []
    assert len(_leftovers()) == 1


def test_an_existing_legacy_order_of_the_same_name_receives_the_leftover_lines(client):
    _users(client)
    _save_triple(order_id=5)
    orders = load_orders()
    orders.append({
        'id': 13,
        'legacy': True,
        'customer_id': 'open-windows',
        'company': 'Open Windows',
        'project': PROJECT,
        'status': 'approved',
        'currency': 'usd',
        'items': [],
        'total': 0,
        'packing_lists': [],
        'shipments': [],
        'changelog': [],
        'notes': 'Legacy job. Packed before this order was in the ERP.',
    })
    save_orders(orders)
    assert login(client, 'admin@oraglass.us').status_code == 302
    assert _upload(client, 'XF261211003').status_code == 200
    leftovers = _leftovers()
    assert [row['id'] for row in leftovers] == [13]
    shown = client.get('/api/orders/13').get_json()
    assert shown['pack_status'] == 'packed'
    assert shown['packing_totals']['packed'] == sum(
        row[1] for row in LISTS['XF261211003']['rows'] if row[5].startswith('28')
    )
    assert shown['invoice_state'] == 'not_invoiced'
    review = client.get('/api/orders/duplicates').get_json()
    assert all(row.get('legacy_id') != 13 for row in review['pairs'] + review['possible'])
