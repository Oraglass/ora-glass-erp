"""A packing list can mix ERP orders and old glass that is not in the ERP.

The 12/11/2026 Open Windows receipts put 48mm Triple G units on the same rack
as 28mm doubles from a legacy job. The doubles stay on the rack and are not
packed, shipped, or invoiced.
"""

import io
import os
import re

import packing
import quickbooks
from storage import data_dir, load_invoices, load_orders, save_invoices, save_orders
from tests.conftest import login, write_user


PROJECT = 'AF17.0359.VLD.vlad.Triple G'
TRIPLE_16 = '48 - 6mmSB60 VT T +16SS +4mmSolarCoat T +16SS +6mmClear T'
TRIPLE_18 = '48 - 6mmSB60 VT T +18SS +4mmSolarCoat T +16SS +4mmClear T'
TRIPLE_14 = '48 - 6mmSB60 VT T +14SS +8mmSolarCoat T +14SS +6mmClear T'
DOUBLE_20 = '28 - 4mmSolarban60 VT Tempered +20mmSuperSpacer +4mmSolarCoat Tempered'
DOUBLE_18 = '28 - 6mmSolarban60 VT Tempered +18mmSuperSpacer +4mmSolarCoat Tempered'
DOUBLE_16 = '28 - 6mmSolarban60 VT Tempered +16mmSuperSpacer +8mmSolarCoat Tempered'
LONG_TRIPLE = (
    '6mm Solarban 60 VT Tempered / 16mm Super Spacer / 4mm SolarCoat Tempered / '
    '16mm Super Spacer / 6mm Clear Tempered'
)

LISTS = {
    'XF261211001': {
        'rack': '6017',
        'name': 'A2400*1220*2200(THK:380*2)',
        'pcs': 10,
        'sqft': 233.42,
        'weight': 956,
        'rows': [
            (1, 2, 1058, 2830, 'P45/1', TRIPLE_16),
            (3, 2, 1058, 2830, 'P46/1', TRIPLE_16),
            (5, 1, 1145, 1978, 'W35/1', DOUBLE_20),
            (6, 1, 1144, 1513, 'W35/2', DOUBLE_20),
            (7, 1, 1144, 1513, 'W36/1', DOUBLE_20),
            (8, 1, 1145, 1978, 'W36/2', DOUBLE_20),
            (11, 1, 989, 868, 'W25/2', DOUBLE_20),
            (12, 1, 989, 868, 'W26/2', DOUBLE_20),
        ],
    },
    'XF261211002': {
        'rack': '6013',
        'name': 'A2400*1220*2200(THK:380*2)',
        'pcs': 13,
        'sqft': 312.15,
        'weight': 2126,
        'rows': [
            (2, 2, 1145, 824, 'P45/3', TRIPLE_18),
            (4, 2, 1145, 824, 'P46/3', TRIPLE_18),
            (9, 1, 1269, 2386, 'W15/1', TRIPLE_16),
            (10, 1, 1280, 2386, 'W15/2', TRIPLE_16),
            (11, 1, 1268, 2386, 'W15/3', TRIPLE_16),
            (21, 1, 1168, 2386, 'W17/1', TRIPLE_16),
            (22, 1, 1179, 2386, 'W17/2', TRIPLE_16),
            (27, 1, 1110, 2830, 'D39 Just for sash/1', TRIPLE_16),
            (38, 1, 1120, 1751, 'W04/1', DOUBLE_18),
            (47, 1, 1120, 2386, 'W12/1', DOUBLE_18),
            (51, 1, 1150, 2386, 'W19/1', DOUBLE_18),
        ],
    },
    'XF261211003': {
        'rack': '5016',
        'name': 'L3000*920*2200(THK:550)',
        'pcs': 4,
        'sqft': 234.7,
        'weight': 2084,
        'rows': [
            (9, 1, 2679, 2268, 'W13/2', TRIPLE_14),
            (10, 1, 2679, 2268, 'W14/2', TRIPLE_14),
            (13, 1, 2361, 2044, 'W28/1', DOUBLE_16),
            (14, 1, 2361, 2044, 'W29/1', DOUBLE_16),
        ],
    },
}


def _users(client):
    write_user('admin@oraglass.us', 'admin', customer_id='open-windows', customer_name='Open Windows')
    customers_path_fix()


def customers_path_fix():
    from storage import load_customers, save_customers
    customers = load_customers()
    row = customers.setdefault('open-windows', {'id': 'open-windows', 'name': 'Open Windows'})
    row['name'] = 'Open Windows'
    row['country'] = 'United States'
    row['status'] = 'active'
    save_customers(customers)


def _spec_for(build, width, height):
    """The ERP spec whose makeup is the same stack as the factory build."""
    body = re.sub(r'^\s*\d+\s*-\s*', '', build)
    spec = {'width': width, 'height': height, 'unit': 'mm'}
    glass_index = 0
    spacer_index = 0
    for part in [piece.strip() for piece in body.split('+') if piece.strip()]:
        if re.search(r'SS\b|spacer', part, re.I):
            spacer_index += 1
            millimetres = re.search(r'(\d+)', part).group(1)
            spec[f'spacer{spacer_index}'] = f'{millimetres}mm Super Spacer'
            spec[f'sealant{spacer_index}'] = 'polysulfide'
            continue
        glass_index += 1
        millimetres = re.search(r'(\d+)\s*mm', part, re.I).group(1)
        rest = re.sub(r'^\d+\s*mm', '', part, flags=re.I)
        rest = re.sub(r'\bT\b', '', rest).strip()
        spec[f'glass{glass_index}'] = f'{millimetres}mm {rest}'.strip()
        spec[f'temper{glass_index}'] = 'yes'
    return spec


def _item(name, pcs, floor, width, height):
    import documents
    spec = _spec_for(name, width, height) if '+' in name or 'SS' in name else {
        'width': width, 'height': height, 'unit': 'mm',
    }
    label = documents.build_label(spec) if spec.get('glass1') else name
    return {
        'name': label or name,
        'pcs': pcs,
        'floor': floor,
        'price_pc': 10,
        'price_sqf': 10,
        'sqf': 1,
        'total': 10 * pcs,
        'spec': spec,
    }


def _triple_items():
    items = []
    for number, spec in LISTS.items():
        for serial, qty, width, height, floor, build in spec['rows']:
            if build.startswith('28'):
                continue
            stored_floor = 'D39/1' if floor.startswith('D39') else floor
            items.append(_item(build, qty, stored_floor, width, height))
    items.append(_item('Clear annealed lite', 1, 'Z99/1', 500, 500))
    return items


def _save_triple(items=None, order_id=1, project=PROJECT):
    save_orders([{
        'id': order_id,
        'customer_id': 'open-windows',
        'company': 'Open Windows',
        'project': project,
        'po': '',
        'status': 'approved',
        'currency': 'usd',
        'date': '2026-12-11',
        'items': items if items is not None else _triple_items(),
        'total': 100,
        'igu_total': 100,
        'discount': {'type': 'percent', 'value': 0},
        'discount_amount': 0,
        'extra_charges': [],
        'shipments': [],
        'packing_lists': [],
        'changelog': [],
    }])


def _receipt(number):
    spec = LISTS[number]
    lines = [
        'Sold To: Open Windows',
        f'Job Name: {PROJECT}',
        f'Sales Delivery: {number}  Date: 12/11/2026',
        f"{spec['rack']} {spec['name']}",
        f"Total Pcs: {spec['pcs']}",
        f"Total SQ/FT: {spec['sqft']}",
        f"Total Weight: {spec['weight']} LBS",
    ]
    for serial, qty, width, height, floor, build in spec['rows']:
        lines.extend([f'({serial}) {qty}', f'{width} mm {height} mm', floor, build])
    return '\n'.join(lines)


def _upload(client, number):
    return client.post(
        '/api/packing-lists',
        data={'files': (io.BytesIO(_receipt(number).encode()), f'{number}.txt')},
        content_type='multipart/form-data',
    )


def test_factory_shorthand_matches_the_erp_build_name():
    assert packing.build_signature(TRIPLE_16) == packing.build_signature(LONG_TRIPLE)
    assert packing.build_signature(TRIPLE_16) != packing.build_signature(DOUBLE_20)
    assert packing.build_signature('99 - substituted glass the shop used instead') == ()
    parsed = packing.parse_packing_lines(_receipt('XF261211001').splitlines())
    assert parsed['customer'] == 'Open Windows'
    assert parsed['project'] == PROJECT
    assert parsed['number'] == 'XF261211001'
    assert parsed['rack'] == '6017'
    assert parsed['total_pcs'] == 10
    assert parsed['total_sqft'] == 233.42
    assert parsed['weight'] == 956
    first = parsed['rows'][0]
    assert first['description'] == TRIPLE_16
    assert first['floor'] == 'P45/1'
    assert (first['width_mm'], first['height_mm']) == (1058, 2830)
    sash = packing.parse_packing_lines(_receipt('XF261211002').splitlines())
    d39 = next(row for row in sash['rows'] if row['serial'] == 27)
    assert d39['floor'] == 'D39/1'
    assert d39['description'] == TRIPLE_16


def test_three_open_windows_lists_keep_legacy_doubles_off_the_order(client, monkeypatch):
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: None)
    _users(client)
    _save_triple()
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/orders')
    assert b'Re-match saved packing lists' in page.data
    legacy_pcs = 0
    triple_pcs = 0
    for number, spec in LISTS.items():
        uploaded = _upload(client, number)
        assert uploaded.status_code == 200, uploaded.get_json()
        saved = uploaded.get_json()['saved'][0]
        assert saved['order_id'] == 1
        assert saved['legacy_count'] == sum(1 for row in spec['rows'] if row[5].startswith('28'))
        assert saved['ambiguous_count'] == 0
        legacy_pcs += saved['legacy_count']
        triple_pcs += sum(row[1] for row in spec['rows'] if row[5].startswith('48'))
    order = client.get('/api/orders/1').get_json()
    assert order['packing_totals']['packed'] == triple_pcs
    assert order['packing_totals']['ordered'] == triple_pcs + 1
    assert order['packing_totals']['bo'] == 1
    serials = {row['serial']: row for row in order['packing_serials']}
    assert serials[len(serials)]['floor'] == 'Z99/1'
    assert serials[len(serials)]['packed'] == 0
    listed = {row['number']: row for row in order['packing_lists']}
    first = listed['XF261211001']
    assert first['total_pcs'] == 10
    assert first['total_sqft'] == 233.42
    assert first['weight'] == 956
    assert len(first['legacy_lines']) == 6
    assert all(line['label'] == 'Legacy / not in ERP' for line in first['legacy_lines'])
    assert {line['floor'] for line in first['legacy_lines']} == {'W35/1', 'W35/2', 'W36/1', 'W36/2', 'W25/2', 'W26/2'}
    assert '28 -' in first['legacy_lines'][0]['description']
    assert client.get('/api/orders/1/packing-lists.pdf').status_code == 200
    rack = client.get('/racks/6017')
    assert rack.status_code == 200
    assert b'Legacy / not in ERP' in rack.data
    assert b'W35/1' in rack.data
    assert b'10 pcs' in rack.data or b'>10<' in rack.data
    assert b'233.42' in rack.data
    shipments = client.get('/api/shipments/open')
    assert shipments.status_code == 200, shipments.get_json()
    body = shipments.get_json()
    assert body[0]['ready_to_ship'] == triple_pcs
    floors = {line.get('floor_code') for line in body[0]['lines']}
    assert 'W35/1' not in floors
    assert 'W04/1' not in floors
    assert 'W28/1' not in floors
    billed = client.post('/api/orders/1/customer-invoice', json={'invoice_customer': True, 'create_intercompany': True})
    assert billed.status_code == 200, billed.get_json()
    invoices = [row for row in load_invoices() if row.get('order_id') == 1 and not row.get('voided')]
    assert invoices
    for invoice in invoices:
        pcs = sum(int(line.get('pcs') or 0) for line in invoice.get('items') or [] if line.get('serial') not in (None, ''))
        assert pcs == triple_pcs
        text = ' '.join(str(line.get('name') or '') for line in invoice.get('items') or [])
        assert '28 (' not in text
        assert '4mmSolarban60' not in text
        assert '20mmSuperSpacer' not in text
        assert not invoice.get('qbo_id')
    assert legacy_pcs == 11


def test_a_line_that_matches_two_orders_is_not_guessed(client):
    _users(client)
    item = _item(TRIPLE_16, 2, 'P45/1', 1058, 2830)
    save_orders([
        {
            'id': 1, 'customer_id': 'open-windows', 'company': 'Open Windows',
            'project': PROJECT, 'status': 'approved', 'currency': 'usd', 'items': [item],
        },
        {
            'id': 2, 'customer_id': 'open-windows', 'company': 'Open Windows',
            'project': 'Other lobby', 'status': 'approved', 'currency': 'usd', 'items': [dict(item)],
        },
    ])
    assert login(client, 'admin@oraglass.us').status_code == 302
    uploaded = _upload(client, 'XF261211001')
    assert uploaded.status_code == 200, uploaded.get_json()
    saved = {row['order_id']: row for row in uploaded.get_json()['saved']}
    assert saved[1]['ambiguous_count'] >= 1
    assert saved[1]['totals']['packed'] == 0
    review = client.get('/api/orders/1').get_json()
    ambiguous = review['packing_lists'][0]['ambiguous_lines']
    assert ambiguous
    assert 'More than one order line' in ambiguous[0]['reason']
    other = client.get('/api/orders/2').get_json()
    assert other['packing_totals']['packed'] == 0


def test_one_receipt_can_pack_two_erp_orders(client):
    _users(client)
    _save_triple()
    orders = load_orders()
    moved = orders[0]['items'].pop(1)
    orders.append({
        'id': 2,
        'customer_id': 'open-windows',
        'company': 'Open Windows',
        'project': 'Side order',
        'status': 'approved',
        'currency': 'usd',
        'date': '2026-12-11',
        'items': [moved],
        'total': 20,
        'igu_total': 20,
        'discount': {'type': 'percent', 'value': 0},
        'discount_amount': 0,
        'extra_charges': [],
        'shipments': [],
        'packing_lists': [],
        'changelog': [],
    })
    save_orders(orders)
    assert login(client, 'admin@oraglass.us').status_code == 302
    uploaded = _upload(client, 'XF261211001')
    assert uploaded.status_code == 200, uploaded.get_json()
    by_order = {row['order_id']: row for row in uploaded.get_json()['saved']}
    assert by_order[2]['totals']['packed'] == 2
    assert by_order[1]['legacy_count'] == 6
    home = client.get('/api/orders/1').get_json()
    assert home['packing_lists'][0]['legacy_lines']
    side = client.get('/api/orders/2').get_json()
    assert side['packing_totals']['packed'] == 2
    assert not any(row.get('legacy_lines') for row in side['packing_lists'])


def test_recompute_fixes_a_dumped_list_and_leaves_issued_invoices(client, monkeypatch):
    called = []
    monkeypatch.setattr(quickbooks, 'push_document_id', lambda *_args, **_kwargs: called.append('push'))
    _users(client)
    _save_triple()
    text = _receipt('XF261211001').encode()
    folder = os.path.join(data_dir(), 'packing_files', '1')
    os.makedirs(folder, exist_ok=True)
    filename = 'old-xf.txt'
    with open(os.path.join(folder, filename), 'wb') as handle:
        handle.write(text)
    order = load_orders()[0]
    order['packing_lists'] = [{
        'id': 1,
        'key': 'xf261211001',
        'current': True,
        'number': 'XF261211001',
        'rack': '6017',
        'racks': ['6017'],
        'filename': filename,
        'stored': filename,
        'customer': 'Open Windows',
        'project': PROJECT,
        'lines': [
            {'serial': 1, 'qty': 2},
            {'serial': 5, 'qty': 1},
        ],
        'unmatched': [],
    }]
    order['pack_status'] = 'partial'
    save_orders([order])
    save_invoices([
        {
            'id': 1, 'number': 'DRAFT-1', 'order_id': 1, 'kind': 'customer', 'voided': False,
            'items': [{'serial': 5, 'pcs': 1, 'total': 10, 'name': 'Wrong serial'}],
            'total': 10, 'balance': 10,
        },
        {
            'id': 2, 'number': 'ISSUED-2', 'order_id': 1, 'kind': 'customer', 'voided': False,
            'qbo_id': '999', 'qbo_sync': 'synced',
            'items': [{
                'serial': 9, 'pcs': 1, 'total': 40, 'name': DOUBLE_20,
                'width_mm': 1145, 'height_mm': 1978,
            }],
            'total': 40, 'balance': 40,
        },
    ])
    from app import recompute_packing_allocations
    first = recompute_packing_allocations({'email': 'admin@oraglass.us', 'role': 'admin', 'name': 'Admin'})
    assert any(row['number'] == 'XF261211001' for row in first['corrected'])
    assert first['draft_invoices'][0]['number'] == 'DRAFT-1'
    assert first['issued_invoices'][0]['number'] == 'ISSUED-2'
    assert called == []
    assert login(client, 'admin@oraglass.us').status_code == 302
    redone = client.post('/api/packing-lists/recompute')
    assert redone.status_code == 200, redone.get_json()
    assert redone.get_json()['corrected'] == []
    assert called == []
    fresh = client.get('/api/orders/1').get_json()
    serials = {row['serial']: row for row in fresh['packing_serials']}
    assert serials[5]['packed'] == 0
    assert fresh['packing_lists'][0]['legacy_lines']
    invoices = {row['number']: row for row in load_invoices()}
    assert invoices['DRAFT-1']['items'] == []
    assert invoices['DRAFT-1']['total'] == 0
    assert invoices['ISSUED-2']['items'][0]['pcs'] == 1
    assert invoices['ISSUED-2']['qbo_id'] == '999'
    assert invoices['ISSUED-2']['total'] == 40
    again = client.post('/api/packing-lists/recompute')
    assert again.status_code == 200
    assert again.get_json()['corrected'] == []
    assigned = client.post('/api/orders/1/packing-lists/' + str(fresh['packing_lists'][0]['id']) + '/assign-line', json={
        'kind': 'legacy',
        'index': 0,
        'order_id': 1,
        'serial': len(serials),
    })
    assert assigned.status_code == 200, assigned.get_json()
    after = assigned.get_json()
    filler = next(row for row in after['packing_serials'] if row['floor'] == 'Z99/1')
    assert filler['packed'] == 1
    kept = client.post('/api/packing-lists/recompute')
    assert kept.status_code == 200, kept.get_json()
    still = client.get('/api/orders/1').get_json()
    filler = next(row for row in still['packing_serials'] if row['floor'] == 'Z99/1')
    assert filler['packed'] == 1
    settled = client.post('/api/packing-lists/recompute')
    assert settled.status_code == 200, settled.get_json()
    assert settled.get_json()['corrected'] == []


def test_staff_who_are_not_admin_cannot_recompute_or_assign(client):
    write_user('sales@oraglass.us', 'sales')
    _save_triple()
    assert login(client, 'sales@oraglass.us').status_code == 302
    assert client.post('/api/packing-lists/recompute').status_code == 403
