"""Jumbo Clear Glass prices large panes directly. Retired Large names still load."""

import io

import openpyxl

import documents
import production
from quoting import (
    calculate_price_sqf,
    clear_vitro_for,
    clear_vitro_label,
    exceeds_regular_clear_limit,
    is_regular_clear,
    retired_clear_large_name,
)
from storage import load_quotes, load_tiers
from tests.conftest import login, write_user

WORKBOOK = 'pricing_base.xlsx'
WARNING = 'Size exceeds regular clear limit, Clear Vitro required'


def _workbook_sheets():
    book = openpyxl.load_workbook(WORKBOOK, data_only=True)
    rows = {}
    for row in book['pricelist'].iter_rows(min_row=2, values_only=True):
        name = str(row[0] or '').strip()
        if not name:
            continue
        rows[name] = (row[2], row[3])
    return rows


def test_regular_clear_limits_come_from_the_workbook_sheet_size():
    sheets = _workbook_sheets()
    regular = {name: size for name, size in sheets.items() if is_regular_clear(name)}
    assert regular == {
        'Clear Glass 3mm': (144, 102),
        'Clear Glass 4mm': (144, 102),
        'Clear Glass 5mm': (144, 102),
        'Clear Glass 6mm': (204, 130),
        'Clear Glass 8mm': (204, 130),
        'Clear Glass 10mm': (204, 130),
        'Clear Glass 12mm': (204, 130),
    }
    large = {name: size for name, size in sheets.items() if 'Clear Glass' in name and 'Large' in name}
    assert large == {}
    assert exceeds_regular_clear_limit('Clear Glass 6mm', '204"x130"', 205, 40)
    assert exceeds_regular_clear_limit('Clear Glass 4mm', '144"x102"', 103, 145)
    assert not exceeds_regular_clear_limit('Clear Glass 6mm', '204"x130"', 130, 204)
    assert not exceeds_regular_clear_limit('Clear Glass 6mm', '204"x130"', 204, 130)
    assert not exceeds_regular_clear_limit('Clear Glass 6mm', '204"x130"', 160, 100)
    assert exceeds_regular_clear_limit('Clear Glass 6mm', '204"x130"', 5300, 1000, 'mm')
    assert not exceeds_regular_clear_limit('Bronze 6mm', '130"x96"', 200, 100)
    names = list(sheets)
    assert clear_vitro_for('Clear Glass 6mm', names) == ''
    assert clear_vitro_for('Clear Glass 8mm', names) == ''
    assert clear_vitro_for('Clear Glass 10mm', names) == ''
    assert clear_vitro_for('Clear Glass 12mm', names) == ''
    assert clear_vitro_for('Clear Glass 3mm', names) == ''
    assert retired_clear_large_name('Clear Glass 6mm Large') == 'Clear Glass 6mm'
    assert clear_vitro_label('Clear Glass 6mm Large') == 'Clear Vitro 6mm'
    assert clear_vitro_label('Clear Glass 6mm') == ''


def test_size_tab_prices_jumbo_clear_without_a_large_row(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/quotes').get_data(as_text=True)
    assert WARNING in page
    assert 'id="clear-vitro-prompt"' in page
    assert 'function switchLineToClearVitro(index)' in page
    assert 'value="Clear Glass 6mm" data-size="204&#34;x130&#34;" data-regular-clear="yes" data-vitro=""' in page
    assert 'value="Clear Glass 4mm" data-size="144&#34;x102&#34;" data-regular-clear="yes" data-vitro=""' in page
    assert 'value="Clear Glass 3mm" data-size="144&#34;x102&#34;" data-regular-clear="yes" data-vitro=""' in page
    assert 'Clear Glass 6mm Large' not in page
    assert 'Clear Vitro 6mm' not in page
    assert 'Ultra Clear 6mm' in page
    priced = client.post('/api/calculate', json={
        'glass1': 'Clear Glass 6mm', 'temper1': 'n/a', 'tier': 'T2',
    })
    assert priced.status_code == 200
    assert priced.get_json()['price_sqf'] > 0
    large = client.post('/api/calculate', json={
        'glass1': 'Clear Glass 6mm Large', 'temper1': 'n/a', 'tier': 'T2',
    })
    assert large.status_code == 200
    assert large.get_json()['price_sqf'] == priced.get_json()['price_sqf']


def test_jumbo_clear_import_does_not_ask_for_a_retired_large_row(client):
    from quoting import CLEAR_VITRO_REQUIRED
    from tests.test_order_import import _template, _upload
    write_user('admin@oraglass.us', 'admin')
    write_user('lee@harbor.example', 'customer', customer_id='harbor', customer_name='Harbor Glass')
    assert login(client, 'admin@oraglass.us').status_code == 302
    _template(client, {
        'customer_id': 'harbor',
        'name': 'Harbor sheet',
        'kind': 'excel',
        'unit': 'in',
        'header_row': 1,
        'columns': {'width': 'Width', 'height': 'Height', 'qty': 'Qty', 'glass': 'Glass', 'spacer': 'Spacer', 'mark': 'Mark'},
    })
    csv_text = 'Mark,Width,Height,Qty,Glass,Spacer\nW1,160,100,1,Clear Glass 6mm,\n'
    uploaded = _upload(client, 'jumbo.csv', csv_text.encode(), customer_id='harbor')
    assert uploaded.status_code == 200, uploaded.get_json()
    line = uploaded.get_json()['lines'][0]
    assert line['glass_product'] == 'Clear Glass 6mm'
    assert line['clear_vitro_note'] == ''
    created = client.post(f"/api/order-imports/{uploaded.get_json()['id']}/quote", json={
        'currency': 'usd',
        'project': 'Jumbo clear',
        'lines': [{
            'mark': 'W1', 'width': 160, 'height': 100, 'qty': 1,
            'glass_product': 'Clear Glass 6mm', 'glass_name': 'Clear Glass 6mm',
        }],
    })
    assert created.status_code == 200, created.get_json()
    stored = next(row for row in load_quotes() if row['id'] == created.get_json()['id'])
    assert CLEAR_VITRO_REQUIRED not in (stored['items'][0].get('remarks') or '')
    assert stored['items'][0]['price_sqf'] > 0


def test_saved_large_clear_quote_keeps_its_price_and_still_loads(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    spec = {
        'glass1': 'Clear Glass 6mm Large', 'temper1': 'n/a',
        'spacer1': 'Superspacer 12mm / sqf', 'sealant1': 'n/a',
        'glass2': 'Clear Glass 6mm', 'temper2': 'n/a',
        'width': 20, 'height': 30, 'unit': 'in',
    }
    name = documents.igu_name_from_spec(spec)
    assert 'Large' not in name
    assert '6mmClear Glass' in name
    saved = client.post('/api/quotes', json={
        'items': [{
            'name': 'Clear Glass 6mm Large', 'pcs': 1, 'price_sqf': 3.34, 'total': 10,
            'remarks': 'Edge work', 'spec': spec,
        }],
        'currency': 'usd', 'project': 'Vitro', 'type': 'size', 'tier': 'T2',
    })
    assert saved.status_code == 200, saved.get_json()
    quote_id = saved.get_json()['id']
    stored = next(row for row in load_quotes() if row['id'] == quote_id)
    line = stored['items'][0]
    assert line['price_sqf'] == 3.34
    assert line['remarks'] == 'Edge work Clear Vitro'
    assert 'Large' not in line['name']
    detail = client.get(f'/quote-history/{quote_id}')
    assert detail.status_code == 200
    assert b'3.34' in detail.data
    history = client.get('/quote-history')
    assert history.status_code == 200
    book = openpyxl.load_workbook(io.BytesIO(production.workbook_bytes(stored['items'])))
    rows = list(book.active.iter_rows(min_row=1, max_row=2, values_only=True))
    header, values = rows
    assert values[header.index('Remarks')] == 'Edge work Clear Vitro'
    assert 'Large' not in values[header.index('Product Name')]
    assert 'Clear Glass' in values[header.index('Product Name')]
    import pricing_catalog
    options = pricing_catalog.calc_options()
    live = calculate_price_sqf(
        {'glass1': 'Clear Glass 6mm Large', 'temper1': 'n/a'},
        'T2', options['pricing'], load_tiers(),
    )
    standard = calculate_price_sqf(
        {'glass1': 'Clear Glass 6mm', 'temper1': 'n/a'},
        'T2', options['pricing'], load_tiers(),
    )
    assert live == standard
    assert live > 0
