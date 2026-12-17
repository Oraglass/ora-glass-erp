"""Excel product names that describe a full IGU are priced as an IGU."""

import io

from orgadata_import import match_igu_description, parse_igu_description
from quoting import suggest_sealant
from tests.conftest import login, write_user
from tests.test_orgadata_import import _open_windows

EXACT = '28 - 4mmSolarban60+20mmSuperSpacer with Argon(Polysulfide)+4mmSolarCoat'
TECHNO = '28 - 4mmSolarban60+16mmTechnoform with Argon(Polysulfide)+4mmSolarCoat'
NO_GAS = '28 - 4mmSolarban60+20mmSuperSpacer+4mmSolarCoat'
TRIPLE = (
    '42 - 4mmSolarban60+12mmSuperSpacer with Argon(Polysulfide)'
    '+4mmClear Glass+12mmTechnoform with Argon(Polysulfide)+4mmSolarCoat'
)
UNKNOWN = '28 - 4mmNotARealGlass+20mmSuperSpacer with Argon(Polysulfide)+4mmSolarCoat'


def _names():
    import pricing_catalog
    glass, spacers, sealants = pricing_catalog.material_lists()
    return [row['name'] for row in glass], [row['name'] for row in spacers], [row['name'] for row in sealants]


def test_exact_open_windows_string_and_variants_match_the_catalog():
    glass, spacers, sealants = _names()
    parsed = parse_igu_description(EXACT)
    assert parsed['argon'] is True
    assert parsed['lites'] == [
        {'thickness_mm': 4, 'source': 'Solarban60', 'tempered': False},
        {'thickness_mm': 4, 'source': 'SolarCoat', 'tempered': False},
    ]
    assert parsed['spacers'][0]['source'] == 'SuperSpacer'
    assert parsed['spacers'][0]['gap_mm'] == 20
    assert parsed['spacers'][0]['sealant_note'] == 'Polysulfide'
    matched = match_igu_description(EXACT, glass, spacers)
    assert matched['matched'] is True
    assert matched['lites'][0]['product'] == 'Solarban60 4mm'
    assert matched['lites'][1]['product'] == 'SolarCoat 4mm'
    assert matched['spacers'][0]['product'] == 'Superspacer 20mm / sqf'
    assert 'Polyurethane' in (suggest_sealant('Superspacer 20mm / sqf', sealants)['selected'] or '')

    techno = match_igu_description(TECHNO, glass, spacers)
    assert techno['spacers'][0]['product'] == 'Technoform 16mm / sqf'
    assert techno['argon'] is True

    plain_gas = parse_igu_description(NO_GAS)
    assert plain_gas['argon'] is False
    assert plain_gas['spacers'][0]['source'] == 'SuperSpacer'
    assert match_igu_description(NO_GAS, glass, spacers)['matched'] is True

    triple = match_igu_description(TRIPLE, glass, spacers)
    assert [lite['product'] for lite in triple['lites']] == [
        'Solarban60 4mm', 'Clear Glass 4mm', 'SolarCoat 4mm',
    ]
    assert [spacer['product'] for spacer in triple['spacers']] == [
        'Superspacer 12mm / sqf', 'Technoform 12mm / sqf',
    ]
    assert triple['argon'] is True

    missed = match_igu_description(UNKNOWN, glass, spacers)
    assert missed['matched'] is False
    assert missed['lites'][0]['product'] == ''
    assert missed['lites'][1]['product'] == 'SolarCoat 4mm'
    assert any('NotARealGlass' in warning for warning in missed['warnings'])
    assert parse_igu_description('Solarban60 4mm') is None
    assert parse_igu_description('Their Clear') is None


def _csv(*rows):
    lines = ['Width,Height,Qty,Product name,Mark']
    for width, height, qty, glass, mark in rows:
        safe = str(glass).replace('"', '""')
        lines.append(f'{width},{height},{qty},"{safe}",{mark}')
    return '\n'.join(lines).encode()


def test_import_preview_prices_the_igu_and_flags_an_unmatched_lite(client):
    write_user('admin@test.com', 'admin')
    _open_windows()
    login(client, 'admin@test.com')
    page = client.get('/quotes')
    assert b'data-field="glass2"' in page.data
    assert b'>Outer</div>' in page.data
    assert b'data-field="argon"' in page.data
    saved = client.post('/api/order-templates', json={
        'customer_id': 'open-windows',
        'name': 'Open Windows product name',
        'kind': 'excel',
        'unit': 'in',
        'header_row': 1,
        'columns': {
            'width': 'Width', 'height': 'Height', 'qty': 'Qty',
            'glass': 'Product name', 'mark': 'Mark',
        },
    })
    assert saved.status_code == 200, saved.get_json()
    uploaded = client.post('/api/order-imports', data={
        'customer_id': 'open-windows',
        'currency': 'cad',
        'template_id': saved.get_json()['id'],
        'file': (io.BytesIO(_csv(
            (24, 36, 2, EXACT, 'W1'),
            (24, 36, 2, 'Clear Glass 6mm', 'W2'),
            (24, 36, 1, UNKNOWN, 'W3'),
        )), 'open-windows.csv'),
    })
    assert uploaded.status_code == 200, uploaded.get_json()
    body = uploaded.get_json()
    assert body['status'] == 'needs_mapping'
    igu, single, missed = body['lines']
    assert igu['igu'] is True
    assert igu['argon'] is True
    assert igu['glass_product'] == 'Solarban60 4mm'
    assert igu['glass2_product'] == 'SolarCoat 4mm'
    assert igu['spacer_product'] == 'Superspacer 20mm / sqf'
    assert 'Polyurethane' in (igu.get('sealant') or '')
    assert igu['errors'] == []
    assert igu['total'] > single['total']
    assert single['igu'] is False
    assert single['glass_product'] == 'Clear Glass 6mm'
    assert single['glass2_product'] == ''
    assert single['spacer_product'] == ''
    assert missed['igu'] is True
    assert missed['glass_product'] == ''
    assert missed['total'] is None
    assert any('NotARealGlass' in error for error in missed['errors'])
    assert EXACT not in body['unmatched_glass']

    created = client.post(f"/api/order-imports/{body['id']}/quote", json={
        'currency': 'cad',
        'tier': body['tier'],
        'lines': [{
            'mark': igu['mark'],
            'width': igu['width'],
            'height': igu['height'],
            'qty': igu['qty'],
            'glass_name': igu['glass_name'],
            'glass_product': igu['glass_product'],
            'glass2_product': igu['glass2_product'],
            'spacer_product': igu['spacer_product'],
            'argon': True,
            'igu': True,
        }],
    })
    assert created.status_code == 200, created.get_json()
    quote_id = created.get_json()['id']
    quote = next(row for row in client.get('/api/quotes').get_json() if row['id'] == quote_id)
    spec = quote['items'][0]['spec']
    assert spec['glass1'] == 'Solarban60 4mm'
    assert spec['glass2'] == 'SolarCoat 4mm'
    assert spec['spacer1'] == 'Superspacer 20mm / sqf'
    assert spec['argon'] is True
    assert 'Polyurethane' in spec['sealant1']
    assert 'Solarban60' in quote['items'][0]['name']
    assert 'SolarCoat' in quote['items'][0]['name']
    assert quote['items'][0]['total'] == igu['total']


DOUBLE = '6mm Clear Tempered / 272 Low E #2 / 1/2" WE Argon / 6mm Clear Tempered'
TRIPLE_COAT = DOUBLE + ' / Opaci Coat #4'
CLEAR = 'Clear Glass 6mm'
LOE = 'LoE 270 6mm'
COAT = 'SolarCoat 6mm'
SPACER = 'Superspacer 12mm / sqf'


def _igu_choice(panes):
    choice = {
        'igu': True,
        'panes': panes,
        'argon': True,
        'glass': CLEAR,
        'temper1': 'yes',
        'glass2': LOE,
        'temper2': 'yes',
        'spacer': SPACER,
    }
    if panes >= 3:
        choice['glass3'] = COAT
        choice['temper3'] = 'n/a'
        choice['spacer2'] = SPACER
    return choice


def test_manual_igu_match_prices_the_quote_and_can_be_remembered(client):
    write_user('admin@test.com', 'admin')
    _open_windows()
    login(client, 'admin@test.com')
    page = client.get('/quotes').get_data(as_text=True)
    assert 'id="map-remember" checked' not in page
    assert 'Double IGU' in page
    assert 'Triple IGU' in page
    assert 'class="map-build"' in page
    saved = client.post('/api/order-templates', json={
        'customer_id': 'open-windows',
        'name': 'Orwell bid',
        'kind': 'excel',
        'unit': 'in',
        'header_row': 1,
        'columns': {
            'width': 'Width', 'height': 'Height', 'qty': 'Qty',
            'glass': 'Product name', 'mark': 'Mark',
        },
    })
    assert saved.status_code == 200, saved.get_json()
    template_id = saved.get_json()['id']
    payload = _csv(
        ('', '', '', 'Unit Price Actual Block', ''),
        ('Unit', 'Price', '1', 'Unit Price Actual Block', 'H0'),
        (24, 36, 2, DOUBLE, 'W1'),
        (24, 36, 1, TRIPLE_COAT, 'W2'),
        (24, 36, 2, CLEAR, 'W3'),
    )
    uploaded = client.post('/api/order-imports', data={
        'customer_id': 'open-windows',
        'currency': 'usd',
        'template_id': template_id,
        'file': (io.BytesIO(payload), 'orwell.csv'),
    })
    assert uploaded.status_code == 200, uploaded.get_json()
    body = uploaded.get_json()
    assert body['status'] == 'needs_mapping'
    assert [line['mark'] for line in body['lines']] == ['W1', 'W2', 'W3']
    assert 'Unit Price Actual Block' not in body['unmatched_glass']
    assert DOUBLE in body['unmatched_glass']
    assert TRIPLE_COAT in body['unmatched_glass']
    assert all(line['width'] and line['height'] for line in body['lines'])

    incomplete = client.post(f"/api/order-imports/{body['id']}/map", json={
        'remember': False,
        'glass': {TRIPLE_COAT: {'igu': True, 'panes': 3, 'glass': CLEAR, 'glass2': LOE, 'spacer': SPACER}},
    })
    assert incomplete.status_code == 400

    once = client.post(f"/api/order-imports/{body['id']}/map", json={
        'remember': False,
        'glass': {DOUBLE: _igu_choice(2), TRIPLE_COAT: _igu_choice(3)},
    })
    assert once.status_code == 200, once.get_json()
    priced = once.get_json()
    assert priced['status'] == 'preview'
    assert priced['unmatched_glass'] == []
    double, triple, single = priced['lines']
    assert double['igu'] is True and double['panes'] == 2 and double['argon'] is True
    assert double['glass_product'] == CLEAR and double['glass2_product'] == LOE
    assert double['spacer_product'] == SPACER
    assert double['lites'][0]['temper'] == 'yes' and double['lites'][1]['temper'] == 'yes'
    assert double['total'] > single['total'] > 0
    assert triple['igu'] is True and triple['panes'] == 3
    assert triple['glass3_product'] == COAT and triple['spacer2_product'] == SPACER
    assert triple['lites'][2]['temper'] == 'n/a'
    assert triple['total'] / triple['qty'] > double['total'] / double['qty']

    created = client.post(f"/api/order-imports/{body['id']}/quote", json={
        'currency': 'usd',
        'tier': priced['tier'],
        'lines': [{
            'mark': line['mark'],
            'width': line['width'],
            'height': line['height'],
            'qty': line['qty'],
            'glass_name': line['glass_name'],
            'glass_product': line['glass_product'],
            'glass2_product': line['glass2_product'],
            'glass3_product': line['glass3_product'],
            'spacer_product': line['spacer_product'],
            'spacer2_product': line['spacer2_product'],
            'temper1': line['lites'][0]['temper'] if line.get('lites') else 'n/a',
            'temper2': line['lites'][1]['temper'] if line.get('igu') else 'n/a',
            'temper3': line['lites'][2]['temper'] if line.get('panes', 1) >= 3 else 'n/a',
            'argon': line.get('argon'),
            'igu': line.get('igu'),
            'panes': line.get('panes'),
        } for line in priced['lines'] if line['mark'] != 'W3'],
    })
    assert created.status_code == 200, created.get_json()
    quote_id = created.get_json()['id']
    quote = next(row for row in client.get('/api/quotes').get_json() if row['id'] == quote_id)
    spec = quote['items'][0]['spec']
    assert spec['glass1'] == CLEAR and spec['temper1'] == 'yes'
    assert spec['glass2'] == LOE and spec['temper2'] == 'yes'
    assert spec['spacer1'] == SPACER and spec['argon'] is True
    assert spec['glass3'] in ('', 'n/a')
    triple_spec = quote['items'][1]['spec']
    assert triple_spec['glass1'] == CLEAR and triple_spec['glass2'] == LOE and triple_spec['glass3'] == COAT
    assert triple_spec['spacer1'] == SPACER and triple_spec['spacer2'] == SPACER
    assert triple_spec['temper3'] == 'n/a' and triple_spec['argon'] is True
    assert quote['items'][0]['total'] == double['total']
    assert quote['items'][1]['total'] == triple['total']

    again = client.post('/api/order-imports', data={
        'customer_id': 'open-windows',
        'currency': 'usd',
        'template_id': template_id,
        'file': (io.BytesIO(payload), 'orwell.csv'),
    })
    assert again.get_json()['status'] == 'needs_mapping'
    assert DOUBLE in again.get_json()['unmatched_glass']

    remembered = client.post(f"/api/order-imports/{again.get_json()['id']}/map", json={
        'remember': True,
        'glass': {DOUBLE: _igu_choice(2), TRIPLE_COAT: _igu_choice(3)},
    })
    assert remembered.status_code == 200, remembered.get_json()
    third = client.post('/api/order-imports', data={
        'customer_id': 'open-windows',
        'currency': 'usd',
        'template_id': template_id,
        'file': (io.BytesIO(payload), 'orwell-again.csv'),
    })
    reused = third.get_json()
    assert reused['status'] == 'preview'
    assert reused['unmatched_glass'] == []
    reused_double = next(line for line in reused['lines'] if line['mark'] == 'W1')
    reused_triple = next(line for line in reused['lines'] if line['mark'] == 'W2')
    assert reused_double['igu'] is True and reused_double['glass2_product'] == LOE and reused_double['argon'] is True
    assert reused_double['total'] == double['total']
    assert reused_triple['panes'] == 3 and reused_triple['glass3_product'] == COAT
    assert reused_triple['total'] == triple['total']
