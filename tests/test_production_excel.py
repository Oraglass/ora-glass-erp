"""Production Excel export, the IGU registry, and quote remarks."""

import io

from openpyxl import Workbook, load_workbook

import production
from storage import load_orders, load_quotes
from tests.conftest import login, write_user
from tests.test_production_orders import _company_users, _size_item


def _area(row):
    return round(row['Width(In)'] * row['Height(In)'] / 144, 2)


def test_dimensions_and_price_per_square_foot_round_trip():
    spec = {
        'glass1': 'Solarban60 4mm', 'temper1': 'n/a',
        'spacer1': 'Superspacer 16mm / sqf', 'sealant1': 'Sealant -  16mm Polysulfide',
        'glass2': 'Clear Glass 4mm', 'temper2': 'n/a',
        'width': 1000, 'height': 1000, 'unit': 'mm',
    }
    wide = dict(spec, width=2000, height=2500)
    rows = production.export_lines([
        {'name': 'Small', 'price_sqf': 6.4, 'pcs': 1, 'remarks': 'Lobby', 'mark': '2', 'spec': spec},
        {'name': 'Large', 'price_sqf': 6.4, 'pcs': 2, 'spec': wide},
    ])
    assert [row['Serial Number'] for row in rows] == [1, 2]
    assert rows[0]['Floor Code'] == '2'
    assert rows[0]['Remarks'] == 'Lobby'
    assert rows[0]['Unit Price'] == 6.4
    assert rows[0]['Quantity'] == 1
    assert rows[0]['Product ID'] == '84'
    assert rows[0]['Product Name'] == (
        '24 - 4mmSolarban60+16mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass'
    )
    assert '(15/16' not in rows[0]['Product Name']
    assert ' / ' not in rows[0]['Product Name']
    assert rows[0]['Width(mm)'] == 1000
    assert rows[0]['Height(mm)'] == 1000
    assert rows[0]['Width(In)'] == 39.370078
    assert rows[0]['Height(In)'] == 39.370078
    assert _area(rows[0]) == 10.76
    assert round(_area(rows[0]) * rows[0]['Unit Price'], 2) == 68.86
    assert rows[1]['Width(mm)'] == 2000
    assert rows[1]['Height(mm)'] == 2500
    assert rows[1]['Width(In)'] == 78.740157
    assert rows[1]['Height(In)'] == 98.425196
    assert _area(rows[1]) == 53.82
    assert round(_area(rows[1]) * rows[1]['Unit Price'], 2) == 344.45
    book = load_workbook(io.BytesIO(production.workbook_bytes([
        {'name': 'Small', 'price_sqf': 6.4, 'pcs': 1, 'spec': spec},
    ])))
    headers = [cell.value for cell in next(book.active.iter_rows(min_row=1, max_row=1))]
    assert headers == list(production.PRODUCTION_HEADERS)


def test_workbook_seed_matches_erp_configurations():
    report = production.seed_report()
    assert report['sheet_rows'] == 169
    assert report['matched'] == 163
    missing_names = {row['product_name'] for row in report['unmatched']}
    assert len(report['unmatched']) == 6
    assert all('Technoform' not in name for name in missing_names)
    assert any('Solarban70' in name for name in missing_names)
    assert any('Reeded' in name for name in missing_names)


def test_registry_page_is_for_ora_staff_and_export_uses_the_current_id(client):
    _company_users(client)
    assert client.get('/production-settings').status_code == 302
    assert login(client, 'boss@harbor.example').status_code == 302
    denied = client.get('/production-settings')
    assert denied.status_code == 302
    assert b'Production IDs' not in denied.data
    client.post('/logout')
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/production-settings')
    assert page.status_code == 200
    assert b'Production settings' in page.data
    assert b'Production IDs' in page.data
    assert b'Production Excel export' in page.data
    excel = client.get('/production-settings?tab=excel')
    assert excel.status_code == 200
    for header in production.PRODUCTION_HEADERS:
        assert header.encode() in excel.data
    client.post('/logout')
    assert login(client, 'staff@oraglass.us').status_code == 302
    staff_page = client.get('/production-settings')
    assert staff_page.status_code == 200
    assert b'Production settings' in staff_page.data
    client.post('/logout')
    assert login(client, 'admin@oraglass.us').status_code == 302
    saved = client.post('/production-settings', data={'action': 'excel', 'tab': 'excel'})
    assert saved.status_code == 302
    assert production.load_export_settings()['generate_on_confirm'] is False
    client.post('/production-settings', data={'action': 'excel', 'tab': 'excel', 'generate_on_confirm': 'on'})
    assert production.load_export_settings()['generate_on_confirm'] is True

    client.post('/logout')
    assert login(client, 'sales@harbor.example').status_code == 302
    quote = client.post('/api/quotes', json={
        'items': [{
            **_size_item(),
            'remarks': 'Tempered edge',
            'mark': 'L3',
            'spec': {
                'glass1': 'Clear Glass 6mm', 'temper1': 'n/a',
                'spacer1': 'Superspacer 12mm / sqf', 'sealant1': 'n/a',
                'glass2': 'Bronze 4mm', 'temper2': 'n/a',
                'width': 20, 'height': 30, 'unit': 'in',
            },
        }],
        'currency': 'usd', 'project': 'Remarks', 'type': 'size', 'tier': 'T5',
    })
    assert quote.status_code == 200, quote.get_json()
    quote_id = quote.get_json()['id']
    stored = next(row for row in load_quotes() if row['id'] == quote_id)
    assert stored['items'][0]['remarks'] == 'Tempered edge'
    copied = client.post(f'/api/quotes/{quote_id}/copy', json={})
    assert copied.status_code == 200, copied.get_json()
    fresh = next(row for row in load_quotes() if row['id'] == copied.get_json()['id'])
    glass = next(row for row in fresh['items'] if row.get('spec'))
    assert glass['remarks'] == 'Tempered edge'
    assert glass['floor'] == 'L3'
    assert 'mark' not in glass
    build_name = production.production_name_for_makeup(production.makeup_from_spec(stored['items'][0]['spec']))
    assert ' x ' not in build_name
    assert '"' not in build_name
    rows = production.registry_rows()
    custom = next(row for row in rows if row['product_name'] == build_name)
    assert custom['product_id'] == ''
    assert custom['first_used']
    assert custom['order_count'] == 0

    client.post('/logout')
    assert login(client, 'admin@oraglass.us').status_code == 302
    created = client.post(f'/api/quotes/{quote_id}/order', json={'customer_id': 'harbor-glass'})
    assert created.status_code == 200, created.get_json()
    order_id = created.get_json()['order_id']
    order = next(row for row in load_orders() if row['id'] == order_id)
    assert order['items'][0]['remarks'] == 'Tempered edge'
    assert order['items'][0]['floor'] == 'L3'
    counted = next(row for row in production.registry_rows() if row['product_name'] == build_name)
    assert counted['order_count'] == 1
    detail = client.get(f'/api/orders/{order_id}').get_json()
    assert detail['items'][0]['production_note'] == 'No production ID yet'
    download = client.get(f'/api/orders/{order_id}/production.xlsx')
    assert download.status_code == 200
    disposition = download.headers['Content-Disposition']
    expected_name = production.production_filename(order)
    assert expected_name.endswith(f'.{order_id}.xlsx')
    assert 'filename*=UTF-8\'\'' in disposition
    assert expected_name.replace(' ', '%20') in disposition
    sheet = load_workbook(io.BytesIO(download.data)).active
    header = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
    assert header == list(production.PRODUCTION_HEADERS)
    values = [cell.value for cell in next(sheet.iter_rows(min_row=2, max_row=2))]
    assert values[2] in (None, '')
    assert values[3] == build_name
    assert values[10] == 'Tempered edge'
    assert values[1] == 'L3'

    refused = client.post('/production-settings?filter=missing', data={
        'action': 'ids',
        'tab': 'ids',
        'filter': 'missing',
        'row_key': counted['key'],
        'product_id': '501',
        'product_name': counted['product_name'],
    })
    assert refused.status_code == 200
    assert b'I checked these IDs against the production software' in refused.data
    assert b'Confirm save' in refused.data
    assert counted['product_name'].encode() in refused.data
    assert next(row for row in production.registry_rows() if row['key'] == counted['key'])['product_id'] == ''
    filled = client.post('/production-settings?filter=missing', data={
        'action': 'ids',
        'tab': 'ids',
        'filter': 'missing',
        'confirmed': 'yes',
        'acknowledged': 'yes',
        'row_key': counted['key'],
        'product_id': '501',
        'product_name': counted['product_name'],
    })
    assert filled.status_code == 302
    again = client.get(f'/api/orders/{order_id}/production.xlsx')
    refreshed = [cell.value for cell in list(load_workbook(io.BytesIO(again.data)).active.iter_rows(min_row=2, max_row=2))[0]]
    assert refreshed[2] == 501

    def product_file():
        book = Workbook()
        grid = book.active
        grid.append(['Product Name', 'Product ID'])
        grid.append([counted['product_name'], 777])
        grid.append(['Not a real IGU', 12])
        payload = io.BytesIO()
        book.save(payload)
        payload.seek(0)
        return payload
    uploaded = client.post('/production-settings', data={
        'action': 'upload', 'tab': 'ids', 'product_list': (product_file(), 'products.xlsx'),
    }, content_type='multipart/form-data')
    assert uploaded.status_code == 302
    kept = next(row for row in production.registry_rows() if row['key'] == counted['key'])
    assert kept['product_id'] == '501'
    replaced = client.post('/production-settings', data={
        'action': 'upload', 'tab': 'ids', 'replace_ids': 'on',
        'product_list': (product_file(), 'products.xlsx'),
    }, content_type='multipart/form-data')
    assert replaced.status_code == 200
    assert b'Confirm save' in replaced.data
    assert next(row for row in production.registry_rows() if row['key'] == counted['key'])['product_id'] == '501'
    pending = replaced.data.split(b'name="pending" value="', 1)[1].split(b'"', 1)[0].decode()
    replaced = client.post('/production-settings', data={
        'action': 'upload_confirm', 'tab': 'ids', 'pending': pending,
        'confirmed': 'yes', 'acknowledged': 'yes', 'reason': 'Matched the production software',
    })
    assert replaced.status_code == 302
    changed = next(row for row in production.registry_rows() if row['key'] == counted['key'])
    assert changed['product_id'] == '777'

    client.post('/logout')
    assert login(client, 'boss@harbor.example').status_code == 302
    assert client.get(f'/api/orders/{order_id}/production.xlsx').status_code == 403


def test_duplicate_product_ids_are_blocked_and_changes_are_audited(client):
    _company_users(client)
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/production-settings?filter=all')
    assert b'class="product-name"' in page.data
    assert b'aria-label="Production product name"' not in page.data
    rows = production.registry_rows()
    first, second = rows[0], rows[1]
    assert first['product_name'] != second['product_name']
    assert first['product_name'].encode() in page.data
    blocked = client.post('/production-settings', data={
        'action': 'ids', 'tab': 'ids', 'confirmed': 'yes', 'acknowledged': 'yes',
        'row_key': [first['key'], second['key']],
        'product_id': ['900', '900'],
        'product_name': [first['product_name'], second['product_name']],
    })
    assert blocked.status_code == 200
    assert b'two different product names' in blocked.data
    after = {row['key']: row['product_id'] for row in production.registry_rows()}
    assert after[first['key']] == first['product_id']
    assert after[second['key']] == second['product_id']
    saved = client.post('/production-settings', data={
        'action': 'ids', 'tab': 'ids', 'confirmed': 'yes', 'acknowledged': 'yes',
        'reason': 'Checked in the production software',
        'row_key': first['key'],
        'product_id': '901',
        'product_name': first['product_name'],
    })
    assert saved.status_code == 302
    audit = production.load_id_audit()
    assert audit[-1]['user'] == 'admin@oraglass.us'
    assert audit[-1]['old'] == first['product_id']
    assert audit[-1]['new'] == '901'
    assert audit[-1]['product_name'] == first['product_name']
    assert audit[-1]['reason'] == 'Checked in the production software'
    assert audit[-1]['at']


def test_excel_uses_the_registry_name_and_a_customer_project_po_filename():
    quoted = (
        '24 (15/16") - 4mmSolarban60+16mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass'
    )
    row = production.excel_identity({'name': quoted, 'spec': {}})
    assert row['matched'] is True
    assert row['product_id'] == '84'
    assert row['product_name'] == (
        '24 - 4mmSolarban60+16mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass'
    )
    example = (
        '42 (1 5/8") - 4mmSolarban60 VT Tempered+16mmSuperSpacer with Argon(Polysulfide)'
        '+4mmClear Glass Tempered+14mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass Tempered'
    )
    assert production.strip_inch_overall(example) == (
        '42 - 4mmSolarban60 VT Tempered+16mmSuperSpacer with Argon(Polysulfide)'
        '+4mmClear Glass Tempered+14mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass Tempered'
    )
    assert production.strip_inch_overall('22 (15/16") - 6mmClear Glass') == '22 - 6mmClear Glass'
    assert production.strip_inch_overall('28 (1 1/4") - 6mmClear Glass') == '28 - 6mmClear Glass'
    assert production.strip_inch_overall('24 (2") - 4mmClear Glass') == '24 - 4mmClear Glass'
    sized = quoted + ' - 1000 x 2000 mm'
    sized_row = production.excel_identity({'name': sized, 'spec': {}})
    assert sized_row['product_id'] == '84'
    assert sized_row['product_name'] == row['product_name']
    assert '1000' not in sized_row['product_name']
    matched_triple = production.excel_identity({'name': example, 'spec': {}})
    assert matched_triple['matched'] is True
    assert matched_triple['product_id'] == '215'
    assert matched_triple['product_name'].endswith(' ')
    assert '(1 5/8' not in matched_triple['product_name']
    filename = production.production_filename({
        'company': 'HighQ Developments Inc',
        'project': 'Misc',
        'po': '',
        'id': 1,
    })
    assert filename == 'HighQ Developments Inc.Misc.1.xlsx'
    named = production.production_filename({
        'company': 'Café Glass',
        'project': 'Job/12',
        'po': 'PO:1',
        'id': 9,
    })
    assert named == 'Café Glass.Job-12.PO-1.xlsx'
    header = production.content_disposition(named)
    assert 'filename*=UTF-8\'\'' in header
    assert 'Caf%C3%A9%20Glass.Job-12.PO-1.xlsx' in header


_CLEAR = (
    '24 (15/16") - 4mmClear Glass Tempered+16mmSuperSpacer with Argon(Polysulfide)'
    '+4mmClear Glass Tempered'
)
_LIVE_ROWS = (
    _CLEAR + ' - 615 x 2230 mm',
    '32 (1 1/4") - 4mmLoE Q-270 Tempered+24mmSuperSpacer with Argon(Polysulfide)'
    '+4mmClear Glass Tempered - 940 x 3260 mm',
    '32 (1 1/4") - 4mmSolarban60 VT Tempered+24mmSuperSpacer with Argon(Polysulfide)'
    '+4mmClear Glass Tempered - 940 x 3260 mm',
    '42 (1 5/8") - 4mmLoE Q-270 Tempered+16mmSuperSpacer with Argon(Polysulfide)'
    '+4mmClear Glass Tempered+14mmSuperSpacer with Argon(Polysulfide)'
    '+4mmClear Glass Tempered - 686 x 1866 mm',
    '42 (1 5/8") - 4mmSolarban60 VT Tempered+16mmSuperSpacer with Argon(Polysulfide)'
    '+4mmClear Glass Tempered+14mmSuperSpacer with Argon(Polysulfide)'
    '+4mmClear Glass Tempered - 686 x 1866 mm',
)


def test_line_descriptions_collapse_to_the_build_and_existing_rows_are_migrated(data_dir):
    import json
    from storage import save_orders

    other_size = _CLEAR + ' - 800 x 1200 mm'
    conflict_a = (
        '28 (1 1/8") - 6mmClear Glass+16mmSuperSpacer with Argon(Polysulfide)'
        '+6mmClear Glass - 100 x 200 mm'
    )
    conflict_b = (
        '28 (1 1/8") - 6mmClear Glass+16mmSuperSpacer with Argon(Polysulfide)'
        '+6mmClear Glass - 300 x 400 mm'
    )
    products = {}
    for name in _LIVE_ROWS:
        products[name.casefold()] = {
            'product_name': name,
            'product_id': '',
            'label': name,
            'order_ids': [4] if '615 x 2230' in name else [],
            'first_used': '2026-11-01',
        }
    products[other_size.casefold()] = {
        'product_name': other_size,
        'product_id': '501',
        'order_ids': [9],
        'first_used': '2026-11-02',
    }
    products[conflict_a.casefold()] = {
        'product_name': conflict_a, 'product_id': '11', 'order_ids': [2], 'first_used': '2026-11-01',
    }
    products[conflict_b.casefold()] = {
        'product_name': conflict_b, 'product_id': '22', 'order_ids': [3], 'first_used': '2026-11-03',
    }
    seeded_line = (
        '24 (15/16") - 4mmSolarban60+16mmSuperSpacer with Argon(Polysulfide)'
        '+4mmClear Glass - 500 x 900 mm'
    )
    products[seeded_line.casefold()] = {
        'product_name': seeded_line, 'product_id': '', 'order_ids': [8], 'first_used': '2026-11-01',
    }
    path = data_dir / 'production_products.json'
    path.write_text(json.dumps({'products': products}), encoding='utf-8')
    save_orders([{
        'id': 15,
        'date': '2026-11-04',
        'items': [{
            'name': _LIVE_ROWS[0],
            'spec': {
                'glass1': 'Clear Glass 4mm', 'temper1': 'yes',
                'spacer1': 'Superspacer 16mm / sqf', 'sealant1': 'Polysulfide',
                'glass2': 'Clear Glass 4mm', 'temper2': 'yes',
                'width': 615, 'height': 2230, 'unit': 'mm',
            },
        }],
    }])
    report = production.migrate_registry_names()
    clear_name = (
        '24 - 4mmClear Glass Tempered +16mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass Tempered'
    )
    assert clear_name in {row['product_name'] for row in report['merged']}
    saved = {row['product_name']: row for row in production.registry_rows()}
    clear = saved[clear_name]
    assert clear['product_id'] == '501'
    assert clear['order_count'] == 3
    seeded_name = '24 - 4mmSolarban60+16mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass'
    assert saved[seeded_name]['product_id'] == '84'
    assert saved[seeded_name]['order_count'] == 1
    assert '615' not in clear_name and '"' not in clear_name
    still_blank = {
        '32 - 4mmLoE Q-270 Tempered +24mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass Tempered',
        '32 - 4mmSolarban60 VT Tempered +24mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass Tempered',
    }
    now_known = {
        '42 - 4mmLoE Q-270 Tempered +16mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass Tempered'
        ' +14mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass Tempered': '226',
        '42 - 4mmSolarban60 VT Tempered +16mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass Tempered'
        ' +14mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass Tempered': '215',
    }
    for name in still_blank:
        assert saved[name]['product_id'] == ''
        assert ' x ' not in name
    for name, product_id in now_known.items():
        assert saved[name]['product_id'] == product_id
        assert ' x ' not in name
    flagged = [row for row in production.registry_rows() if row['id_conflict']]
    assert {row['product_id'] for row in flagged} == {'11', '22'}
    assert all(row['conflict_ids'] == ['11', '22'] for row in flagged)
    again = path.read_text(encoding='utf-8')
    production.migrate_registry_names()
    assert path.read_text(encoding='utf-8') == again

    production.remember_configurations([
        {'name': _LIVE_ROWS[0], 'spec': {
            'glass1': 'Clear Glass 4mm', 'temper1': 'yes',
            'spacer1': 'Superspacer 16mm / sqf', 'sealant1': 'n/a',
            'glass2': 'Bronze 6mm', 'temper2': 'n/a',
            'width': 500, 'height': 800, 'unit': 'mm',
        }},
        {'name': 'same build, other size - 900 x 1100 mm', 'spec': {
            'glass1': 'Clear Glass 4mm', 'temper1': 'yes',
            'spacer1': 'Superspacer 16mm / sqf', 'sealant1': 'n/a',
            'glass2': 'Bronze 6mm', 'temper2': 'n/a',
            'width': 900, 'height': 1100, 'unit': 'mm',
        }},
    ], '2026-11-18', order_id=20)
    created = [
        row for row in production.registry_rows()
        if row['product_name'].startswith('26 - 4mmClear Glass Tempered +16mm')
    ]
    assert len(created) == 1
    assert created[0]['product_name'] == (
        '26 - 4mmClear Glass Tempered +16mmSuperSpacer with Argon(Polysulfide)+6mmBronze'
    )
    assert created[0]['order_count'] == 1
    assert ' x ' not in created[0]['product_name']
