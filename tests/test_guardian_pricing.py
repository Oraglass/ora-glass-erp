"""Guardian Q-431039 glass prices, Surcharge % labels, and production catalog sync."""

import json
import os

import openpyxl

from quoting import glass_family, load_pricing
from storage import load_quotes
from tests.conftest import login, write_user

WORKBOOK = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'pricing_base.xlsx')

CLEAR_ROWS = {
    'Clear Glass 3mm': {'raw': 0.593, 'surcharge': 5.0, 'waste': 30.0, 'width': 144.0, 'height': 102.0, 'base': 0.809445},
    'Clear Glass 4mm': {'raw': 0.691, 'surcharge': 5.0, 'waste': 30.0, 'width': 144.0, 'height': 102.0, 'base': 0.943215},
    'Clear Glass 5mm': {'raw': 0.891, 'surcharge': 5.0, 'waste': 30.0, 'width': 144.0, 'height': 102.0, 'base': 1.216215},
    'Clear Glass 6mm': {'raw': 1.010, 'surcharge': 5.0, 'waste': 30.0, 'width': 204.0, 'height': 130.0, 'base': 1.37865},
    'Clear Glass 8mm': {'raw': 1.560, 'surcharge': 5.0, 'waste': 40.0, 'width': 204.0, 'height': 130.0, 'base': 2.2932},
    'Clear Glass 10mm': {'raw': 1.810, 'surcharge': 5.0, 'waste': 40.0, 'width': 204.0, 'height': 130.0, 'base': 2.6607},
    'Clear Glass 12mm': {'raw': 2.260, 'surcharge': 5.0, 'waste': 40.0, 'width': 204.0, 'height': 130.0, 'base': 3.3222},
}

ULTRA_ROWS = {
    'Ultra Clear 6mm': {'raw': 2.150, 'waste': 30.0, 'base': 2.93475},
    'Ultra Clear 8mm': {'raw': 2.750, 'waste': 40.0, 'base': 4.0425},
    'Ultra Clear 10mm': {'raw': 3.908, 'waste': 40.0, 'base': 5.74476},
    'Ultra Clear 12mm': {'raw': 5.264, 'waste': 40.0, 'base': 7.73808},
}

LOWE_ROWS = {
    'ClimaGuard 53 HT Clear 3.2mm': (1.300, True, False),
    'ClimaGuard 53 HT Clear 4mm': (1.490, True, False),
    'ClimaGuard 53 HT Clear 5mm': (1.660, True, False),
    'ClimaGuard 53/23 Clear 3mm': (0.980, False, True),
    'ClimaGuard 53/23 Clear 4mm': (1.290, False, True),
    'ClimaGuard 53/23 Clear 5mm': (1.490, False, True),
    'ClimaGuard 55 Clear 3mm': (0.840, False, True),
    'ClimaGuard 55 Clear 4mm': (1.320, False, True),
    'ClimaGuard 55 Clear 5mm': (1.520, False, True),
    'ClimaGuard 55 HT Clear 3.2mm': (1.055, True, False),
    'ClimaGuard 55 HT Clear 4mm': (1.530, True, False),
    'ClimaGuard 55 HT Clear 5mm': (1.800, True, False),
    'ClimaGuard 62 HT Clear 3.2mm': (1.580, True, False),
    'ClimaGuard 62 HT Clear 4mm': (1.710, True, False),
    'ClimaGuard 62 HT Clear 5mm': (2.220, True, False),
    'ClimaGuard 62/27 Clear 3mm': (0.960, False, True),
    'ClimaGuard 62/27 Clear 4mm': (1.250, False, True),
    'ClimaGuard 62/27 Clear 5mm': (1.600, False, True),
    'ClimaGuard 70 Clear 3mm': (1.010, False, True),
    'ClimaGuard 70 Clear 4mm': (1.192, False, True),
    'ClimaGuard 70 Clear 5mm': (1.562, False, True),
    'ClimaGuard 70 HT Clear 3.2mm': (1.210, True, False),
    'ClimaGuard 70 HT Clear 4mm': (1.380, True, False),
    'ClimaGuard 70 HT Clear 5mm': (1.760, True, False),
}


def _catalog_row(catalog, name):
    return next(item for item in catalog['materials'] if item['name'] == name)


def test_glass_tab_says_surcharge_and_keeps_tariff_field(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/pricing?tab=glass').get_data(as_text=True)
    assert 'Surcharge %' in page
    assert 'raw price &times; (1 + surcharge %) &times; (1 + waste %)' in page
    assert 'Tariff %' not in page
    assert 'name="tariff_percent"' in page
    assert 'aria-label="Surcharge percent"' in page
    saved = client.post('/pricing?tab=glass', data={
        'action': 'glass',
        'new_name': 'Alias Glass 6mm',
        'new_thickness': '6mm',
        'new_sheet_width': '144',
        'new_sheet_height': '102',
        'new_raw_price': '2',
        'new_surcharge_percent': '5',
        'new_waste_percent': '30',
        'new_temperable': 'yes',
        'new_annealed': 'yes',
    })
    assert saved.status_code == 302
    import pricing_catalog
    row = _catalog_row(pricing_catalog.load_catalog(), 'Alias Glass 6mm')
    assert row['tariff_percent'] == 5
    assert abs(row['base_price'] - 2 * 1.05 * 1.30) < 1e-9


def test_workbook_and_catalog_have_guardian_clear_ultra_and_lowe(data_dir):
    import pricing_catalog
    book = openpyxl.load_workbook(WORKBOOK, data_only=True)
    sheet_rows = {}
    for row in book['pricelist'].iter_rows(min_row=2, values_only=True):
        name = str(row[0] or '').strip()
        if name:
            sheet_rows[name] = row
    catalog = pricing_catalog.load_catalog()
    assert catalog['revision'] == pricing_catalog.CATALOG_REVISION
    for name, expected in CLEAR_ROWS.items():
        row = sheet_rows[name]
        assert float(row[4]) == expected['raw']
        assert float(row[5]) == expected['surcharge']
        assert float(row[7]) == expected['waste']
        assert float(row[2]) == expected['width']
        assert float(row[3]) == expected['height']
        stored = _catalog_row(catalog, name)
        assert stored['raw_price'] == expected['raw']
        assert stored['tariff_percent'] == expected['surcharge']
        assert stored['waste_percent'] == expected['waste']
        assert stored['sheet_width'] == expected['width']
        assert stored['sheet_height'] == expected['height']
        assert abs(stored['base_price'] - expected['base']) < 1e-9
        assert stored['in_price'] is True
        assert stored['temperable'] is True
        assert stored['annealed'] is True
    catalog_names = {item['name'] for item in catalog['materials']}
    assert not any(name.endswith(' Large') and name.startswith('Clear Glass') for name in catalog_names)
    assert not any(str(name).endswith(' Large') for name in sheet_rows)
    for name, expected in ULTRA_ROWS.items():
        stored = _catalog_row(catalog, name)
        assert stored['raw_price'] == expected['raw']
        assert stored['tariff_percent'] == 5.0
        assert stored['waste_percent'] == expected['waste']
        assert stored['sheet_width'] == 144.0
        assert stored['sheet_height'] == 102.0
        assert abs(stored['base_price'] - expected['base']) < 1e-9
        assert stored['temperable'] is True and stored['annealed'] is True
        assert stored['in_price'] is True
    for name, (raw, temperable, annealed) in LOWE_ROWS.items():
        stored = _catalog_row(catalog, name)
        thickness = '3.2mm' if '3.2mm' in name else name.split()[-1]
        assert stored['raw_price'] == raw
        assert stored['tariff_percent'] == 5.0
        assert stored['waste_percent'] == 30.0
        assert stored['sheet_width'] == 144.0
        assert stored['sheet_height'] == 102.0
        assert stored['thickness'] == thickness
        assert stored['temperable'] is temperable
        assert stored['annealed'] is annealed
        assert stored['in_price'] is True
        assert abs(stored['base_price'] - raw * 1.05 * 1.30) < 1e-9
    names = {item['name'] for item in catalog['materials']}
    for kept in ('LoE 180 4mm', 'LoE 270 5mm', 'LoE 366 6mm', 'LoE Q-180 4mm'):
        assert kept in names
    assert glass_family('ClimaGuard 53 HT Clear 4mm') == glass_family('ClimaGuard 53/23 Clear 4mm')
    assert glass_family('ClimaGuard 62 HT Clear 5mm') == glass_family('ClimaGuard 62/27 Clear 5mm')
    pricing, _source = load_pricing()
    assert next(item for item in pricing if item['name'] == 'Clear Glass 4mm')['base_price'] == 0.943215
    assert any(item['name'] == 'Ultra Clear 10mm' for item in pricing)


def test_new_guardian_glass_can_be_quoted(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    quotes = client.get('/quotes').get_data(as_text=True)
    for name in ('Clear Glass 3mm', 'Ultra Clear 8mm', 'ClimaGuard 70 Clear 3mm', 'ClimaGuard 70 HT Clear 3.2mm'):
        assert name in quotes
    ultra = client.post('/api/calculate', json={'glass1': 'Ultra Clear 6mm', 'temper1': 'n/a', 'tier': 'T2'}).get_json()
    assert ultra['price_sqf'] > 0
    lowe = client.post('/api/calculate', json={'glass1': 'ClimaGuard 55 Clear 4mm', 'temper1': 'n/a', 'tier': 'T2'}).get_json()
    tempered = client.post('/api/calculate', json={'glass1': 'ClimaGuard 55 Clear 4mm', 'temper1': 'yes', 'tier': 'T2'}).get_json()
    ht = client.post('/api/calculate', json={'glass1': 'ClimaGuard 55 HT Clear 4mm', 'temper1': 'yes', 'tier': 'T2'}).get_json()
    assert lowe['price_sqf'] > 0
    assert tempered['price_sqf'] == ht['price_sqf']
    three = client.post('/api/calculate', json={'glass1': 'Clear Glass 3mm', 'temper1': 'n/a', 'tier': 'T2'}).get_json()
    assert three['price_sqf'] > 0


def test_existing_production_catalog_picks_up_guardian_rows_and_keeps_saved_quotes(client, data_dir):
    import pricing_catalog
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    catalog = pricing_catalog.load_catalog()
    saved = client.post('/api/quotes', json={
        'items': [{'name': 'Clear Glass 6mm', 'price_sqf': 2.33, 'price': 2.33, 'total': 100}],
        'currency': 'usd',
        'project': 'Keep Guardian quote',
        'type': 'sqf',
        'tier': 'T2',
    })
    assert saved.status_code == 200
    quote_id = saved.get_json()['id']

    # Simulate a production disk that was seeded before Q-431039.
    stale = {
        'source': 'old-workbook',
        'materials': [
            {
                'id': 'clear-glass-6mm-1',
                'name': 'Clear Glass 6mm',
                'kind': 'glass',
                'thickness': '6mm',
                'sheet_width': 144,
                'sheet_height': 96,
                'raw_price': 0.95,
                'tariff_percent': 35,
                'waste_percent': 30,
                'base_price': 1.66725,
                'temperable': True,
                'annealed': True,
                'active': True,
                'in_price': True,
            },
            {
                'id': 'bronze-4mm-2',
                'name': 'Bronze 4mm',
                'kind': 'glass',
                'thickness': '4mm',
                'sheet_width': 130,
                'sheet_height': 96,
                'raw_price': 1.63,
                'tariff_percent': 5,
                'waste_percent': 30,
                'base_price': 2.22495,
                'temperable': True,
                'annealed': True,
                'active': True,
                'in_price': True,
            },
            {
                'id': 'clear-glass-6mm-large-4',
                'name': 'Clear Glass 6mm Large',
                'kind': 'glass',
                'thickness': '6mm',
                'sheet_width': 204,
                'sheet_height': 130,
                'raw_price': 1.75,
                'tariff_percent': 5,
                'waste_percent': 30,
                'base_price': 2.38875,
                'temperable': True,
                'annealed': True,
                'active': True,
                'in_price': True,
            },
            {
                'id': 'loe-180-4mm-3',
                'name': 'LoE 180 4mm',
                'kind': 'glass',
                'thickness': '4mm',
                'raw_price': 1.148,
                'tariff_percent': 5,
                'waste_percent': 30,
                'base_price': 1.56702,
                'temperable': False,
                'annealed': True,
                'active': True,
                'in_price': True,
            },
        ],
        'temper': catalog['temper'],
        'formula': catalog['formula'],
        'history': [],
    }
    path = pricing_catalog.catalog_path()
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(stale, handle)

    synced = pricing_catalog.load_catalog()
    assert synced['revision'] == pricing_catalog.CATALOG_REVISION
    clear = _catalog_row(synced, 'Clear Glass 6mm')
    assert clear['raw_price'] == 1.010
    assert clear['tariff_percent'] == 5.0
    assert clear['sheet_width'] == 204.0
    assert clear['sheet_height'] == 130.0
    assert abs(clear['base_price'] - 1.37865) < 1e-9
    assert _catalog_row(synced, 'Clear Glass 3mm')['raw_price'] == 0.593
    assert _catalog_row(synced, 'Ultra Clear 12mm')['raw_price'] == 5.264
    assert _catalog_row(synced, 'ClimaGuard 62 HT Clear 5mm')['raw_price'] == 2.220
    assert not any(item['name'] == 'Clear Glass 6mm Large' for item in synced['materials'])
    assert 'Clear Glass 6mm Large' in (_catalog_row(synced, 'Clear Glass 6mm').get('aliases') or [])
    bronze = _catalog_row(synced, 'Bronze 4mm')
    assert bronze['raw_price'] == 1.63
    assert bronze['base_price'] == 2.22495
    loe = _catalog_row(synced, 'LoE 180 4mm')
    assert loe['raw_price'] == 1.148
    stored = next(item for item in load_quotes() if item['id'] == quote_id)
    assert stored['items'][0]['price_sqf'] == 2.33
    live = client.post('/api/calculate', json={'glass1': 'Clear Glass 6mm', 'temper1': 'n/a', 'tier': 'T2'}).get_json()
    assert live['price_sqf'] != 2.33
    assert live['price_sqf'] > 0
