"""ORGADATA GLASS ORDER PDFs become draft per-size quotes."""

import io
from pathlib import Path

from orgadata_import import SCANNED_MESSAGE, SOURCE_LABEL, parse_pdf, parse_text
from production import line_export, makeup_from_spec, production_catalog, save_production_overrides
from storage import load_customers, load_quotes, save_customers
from tests.conftest import login, write_user

FIXTURE = Path('tests/fixtures/orgadata_glass_order.txt')
CLEAR = 'Clear Glass 6mm'
COATED = 'Solarban60 VT 6mm'
SPACER = 'Technoform 16mm / sqf'
SEEDED_SPACER = 'Superspacer 16mm / sqf'


def sample_text():
    return FIXTURE.read_text()


def two_block_text():
    """The sample, then a second glass block, with the size rows split across pages."""
    lines = sample_text().splitlines()
    head = []
    rows = []
    tail = []
    seen_row = False
    for line in lines:
        if line.startswith('W0') or line.startswith('D0'):
            seen_row = True
            rows.append(line)
        elif seen_row and line.startswith('Sum:'):
            tail.append(line)
            seen_row = False
        elif seen_row:
            rows.append(line)
        else:
            if line.startswith('Sum Quantity'):
                continue
            head.append(line) if not tail else tail.append(line)
    # The sample tail still has Page markers and the original Sum Quantity. Drop that total.
    tail = [line for line in tail if not line.startswith('Sum Quantity') and not line.startswith('Page')]
    second = [
        'Glass',
        'Name: 4mm Clear',
        'Configuration: 1x4mm',
        'Thickness: 4 mm',
        'Position / Number | Quantity | Width [mm] | Height [mm] | Area | Perimeter | Weight',
        'A02 / 1 1 500 800 0.40 2.60 5.0',
        'Page 2',
        'A02 / 2 3 400 600 0.72 2.00 6.0',
        'Sum: 4  1.12 4.60 11.0',
        'Sum Quantity: 16 Pcs.',
    ]
    return '\n'.join(head + ['Page 1'] + rows[:4] + ['Page 2'] + rows[4:] + tail + second)


def pdf_bytes(text):
    from reportlab.pdfgen import canvas
    buffer = io.BytesIO()
    drawing = canvas.Canvas(buffer, pagesize=(792, 1000))
    y = 960
    for line in text.splitlines():
        if y < 40:
            drawing.showPage()
            y = 960
        drawing.drawString(36, y, line[:140])
        y -= 16
    drawing.save()
    return buffer.getvalue()


def blank_pdf():
    from reportlab.pdfgen import canvas
    buffer = io.BytesIO()
    drawing = canvas.Canvas(buffer)
    drawing.showPage()
    drawing.save()
    return buffer.getvalue()


def _upload(client, text, **fields):
    data = {'file': (io.BytesIO(pdf_bytes(text)), 'glass-order.pdf')}
    data.update(fields)
    return client.post('/api/orgadata-imports', data=data)


def _open_windows(email='orders@openwindows.test', subrole='management', **extra):
    write_user(email, 'customer', customer_id='open-windows', customer_name='Open Windows', customer_subrole=subrole, **extra)
    customers = load_customers()
    customers['open-windows'].update({'country': 'Canada', 'province': 'BC', 'name': 'Open Windows'})
    save_customers(customers)


def test_sample_text_parses_floors_quantities_and_clear_glass():
    parsed = parse_text(sample_text())
    assert parsed['sender'] == 'Open Windows'
    assert parsed['project'] == 'AF17.0413.VLD.iKeith Pagnac.HH'
    assert parsed['po'] == '2026-00348'
    assert parsed['contact'] == 'Alaleh Ashrafi'
    assert parsed['reference_date'] == '2026-11-16'
    block = parsed['blocks'][0]
    assert [line['floor'] for line in block['lines']][0] == 'W01 / 1'
    assert block['lines'][4]['width_mm'] == 1015
    assert block['lines'][0]['height_mm'] == 1288
    assert sum(line['qty'] for line in block['lines']) == 12
    assert parsed['warnings'] == []
    assert block['lites'][0]['source'] == 'ULTRACLEAR Optisolar UD80'
    assert block['lites'][1]['source'] == 'Planibel G'
    assert block['tempered'] is True and block['argon'] is True
    assert 'id' not in block['lines'][0]


def test_wrapped_name_keeps_the_triple_and_each_block_sum():
    """The first block's name starts on the line after Name:, and it is a 48 mm triple."""
    from production import makeup_from_spec
    parsed = parse_text(Path('tests/fixtures/orgadata_triple_name.txt').read_text())
    assert parsed['sender'] == 'Open Windows'
    assert parsed['project'] == 'AF17.0359.VLD.vlad.Triple G'
    assert parsed['po'] == '2026-00341'
    assert parsed['sum_quantity'] == 12
    assert parsed['warnings'] == []
    assert len(parsed['blocks']) == 2
    triple, double = parsed['blocks']
    assert '48mm' in triple['name'] and '4mm clear' in triple['name']
    assert triple['configuration'] == '6+4+6mm'
    assert triple['gaps'] == [16, 16]
    assert [lite['thickness_mm'] for lite in triple['lites']] == [6, 4, 6]
    assert triple['lites'][0]['source'] == 'ULTRACLEAR Optisolar UD80'
    assert triple['lites'][1]['source'] == 'clear'
    assert triple['lites'][2]['source'] == 'Optisolar UD80'
    assert triple['tempered'] is True and triple['argon'] is True
    assert triple['sum_qty'] == 8
    assert sum(line['qty'] for line in triple['lines']) == 8
    assert [line['floor'] for line in triple['lines']] == ['P45 / 1', 'P45 / 3', 'P46 / 1', 'P46 / 3']
    assert triple['lines'][0]['width_mm'] == 1058
    assert triple['lines'][0]['height_mm'] == 2830
    assert double['configuration'] == '2x6mm'
    assert double['gaps'] == [16]
    assert len(double['lites']) == 2
    assert double['lites'][1]['source'] == 'Planibel G'
    assert double['sum_qty'] == 4
    assert [line['floor'] for line in double['lines']] == ['W35 / 1', 'W35 / 2', 'W36 / 1', 'W36 / 2']
    assert sum(line['qty'] for line in double['lines']) == 4
    assert double['lines'][2]['line_number'] == 7
    assert sum(line['qty'] for block in parsed['blocks'] for line in block['lines']) == 12
    name = makeup_from_spec({
        'glass1': 'Clear Glass 6mm', 'temper1': 'yes', 'spacer1': 'Superspacer 16mm / sqf', 'sealant1': 'Polysulfide',
        'glass2': 'Clear Glass 4mm', 'temper2': 'yes', 'spacer2': 'Superspacer 16mm / sqf', 'sealant2': 'Polysulfide',
        'glass3': 'Clear Glass 6mm', 'temper3': 'yes',
    })
    assert name.count('+') == 4
    assert name.startswith('6mmClear Glass Tempered +')
    assert name.endswith('+6mmClear Glass Tempered')
    short = parse_text(Path('tests/fixtures/orgadata_triple_name.txt').read_text().replace(
        'Sum:                                     8', 'Sum:                                     9', 1,
    ))
    assert any('Sum: row (9)' in warning for warning in short['blocks'][0]['warnings'])
    assert short['blocks'][1]['warnings'] == []
    grand = parse_text(Path('tests/fixtures/orgadata_triple_name.txt').read_text().replace(
        'Sum Quantity:               12 Pcs.', 'Sum Quantity:               99 Pcs.',
    ))
    assert any('99' in warning for warning in grand['warnings'])


def test_triple_preview_has_a_selector_for_every_lite_and_gap(client):
    """8 pieces of the 48 mm triple and 4 of the 28 mm double, 12 in total."""
    write_user('admin@test.com', 'admin')
    _open_windows()
    login(client, 'admin@test.com')
    text = Path('tests/fixtures/orgadata_triple_name.txt').read_text()
    uploaded = _upload(client, text)
    assert uploaded.status_code == 200, uploaded.get_json()
    body = uploaded.get_json()
    assert body['project'] == 'AF17.0359.VLD.vlad.Triple G'
    assert body['po'] == '2026-00341'
    assert body['sum_quantity'] == 12
    assert body['warnings'] == []
    assert len(body['blocks']) == 2
    triple, double = body['blocks']
    assert len(triple['lites']) == 3
    assert len(triple['spacers']) == 2
    assert [lite['thickness_mm'] for lite in triple['lites']] == [6, 4, 6]
    assert [spacer['gap_mm'] for spacer in triple['spacers']] == [16, 16]
    assert triple['lites'][1]['product'] == 'Clear Glass 4mm'
    assert triple['sum_qty'] == 8
    assert sum(line['qty'] for line in triple['lines']) == 8
    assert len(double['lites']) == 2 and len(double['spacers']) == 1
    assert double['lites'][1]['product'] == CLEAR
    assert double['sum_qty'] == 4
    assert sum(line['qty'] for line in double['lines']) == 4
    assert sum(line['qty'] for line in body['lines']) == 12
    assert all('Sum: row' not in warning for block in body['blocks'] for warning in block['warnings'])
    page = client.get('/quotes')
    assert b'ERP glass ' in page.data
    assert b'ERP spacer ' in page.data
    created = client.post(f"/api/orgadata-imports/{body['id']}/quote", json={
        'customer_id': 'open-windows',
        'blocks': [
            {
                'lites': [
                    {'product': CLEAR, 'temper': 'yes'},
                    {'product': 'Clear Glass 4mm', 'temper': 'yes'},
                    {'product': CLEAR, 'temper': 'yes'},
                ],
                'spacers': [{'product': SEEDED_SPACER}, {'product': SEEDED_SPACER}],
            },
            {
                'lites': [{'product': COATED, 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
                'spacers': [{'product': SPACER}],
            },
        ],
    })
    assert created.status_code == 200, created.get_json()
    items = created.get_json()['quote']['items']
    assert len(items) == 8
    assert sum(item['pcs'] for item in items) == 12
    from documents import build_label
    triple_name = items[0]['name']
    assert triple_name == build_label(items[0]['spec'])
    assert triple_name.startswith('48 (1 7/8") - 6mmClear Glass Tempered +')
    assert triple_name.count('+') == 4
    assert items[0]['spec']['glass1'] == CLEAR
    assert items[0]['spec']['glass2'] == 'Clear Glass 4mm'
    assert items[0]['spec']['glass3'] == CLEAR
    assert items[0]['spec']['spacer1'] == SEEDED_SPACER
    assert items[0]['spec']['spacer2'] == SEEDED_SPACER
    assert items[4]['spec']['glass3'] == ''
    assert items[4]['name'].count('+') == 2


def test_clearing_lite_3_drops_spacer_2_and_restoring_it_picks_the_sealant(client):
    """A lite set to n/a removes that gap. Choosing the spacer again auto-selects the sealant."""
    from quoting import suggest_sealant
    write_user('admin@test.com', 'admin')
    _open_windows()
    login(client, 'admin@test.com')
    text = Path('tests/fixtures/orgadata_triple_name.txt').read_text()
    uploaded = _upload(client, text)
    assert uploaded.status_code == 200, uploaded.get_json()
    import_id = uploaded.get_json()['id']
    triple = {
        'lites': [
            {'product': CLEAR, 'temper': 'yes'},
            {'product': 'Clear Glass 4mm', 'temper': 'yes'},
            {'product': CLEAR, 'temper': 'yes'},
        ],
        'spacers': [{'product': SEEDED_SPACER}, {'product': SEEDED_SPACER}],
    }
    full = client.post(f'/api/orgadata-imports/{import_id}/preview', json={
        'customer_id': 'open-windows', 'blocks': [triple, {
            'lites': [{'product': COATED, 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
            'spacers': [{'product': SPACER}],
        }],
    })
    assert full.status_code == 200, full.get_json()
    built = full.get_json()['blocks'][0]
    poly = built['spacers'][1]['sealant']
    assert poly == suggest_sealant(SEEDED_SPACER, built['spacers'][1]['sealant_options'])['selected']
    assert built['igu_name'].count('+') == 4
    assert built['computed_thickness_mm'] == 48
    triple_total = full.get_json()['lines'][0]['total']

    cleared = client.post(f'/api/orgadata-imports/{import_id}/preview', json={
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [
                {'product': CLEAR, 'temper': 'yes'},
                {'product': 'Clear Glass 4mm', 'temper': 'yes'},
                {'product': '', 'temper': 'n/a'},
            ],
            'spacers': [
                {'product': SEEDED_SPACER, 'sealant': poly},
                {'product': SEEDED_SPACER, 'sealant': poly},
            ],
        }],
    })
    assert cleared.status_code == 200, cleared.get_json()
    dropped = cleared.get_json()['blocks'][0]
    assert len(dropped['lites']) == 3
    assert dropped['lites'][2]['product'] == ''
    assert dropped['spacers'][1]['product'] == ''
    assert dropped['spacers'][1]['sealant'] == ''
    assert dropped['spacers'][0]['sealant'] == poly
    assert dropped['igu_name'].count('+') == 2
    assert '48' not in dropped['igu_name'].split(' - ')[0]
    assert dropped['computed_thickness_mm'] == 26
    assert cleared.get_json()['lines'][0]['total'] != triple_total
    assert poly not in dropped['igu_name'] or dropped['igu_name'].count('Polysulfide') == 1

    no_sealant = client.post(f'/api/orgadata-imports/{import_id}/preview', json={
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [
                {'product': CLEAR, 'temper': 'yes'},
                {'product': 'Clear Glass 4mm', 'temper': 'yes'},
                {'product': CLEAR, 'temper': 'yes'},
            ],
            'spacers': [
                {'product': SEEDED_SPACER, 'sealant': poly},
                {'product': '', 'sealant': poly},
            ],
        }],
    })
    assert no_sealant.status_code == 200, no_sealant.get_json()
    gap = no_sealant.get_json()['blocks'][0]['spacers'][1]
    assert gap['product'] == ''
    assert gap['sealant'] == ''
    assert no_sealant.get_json()['blocks'][0]['igu_name'] == ''

    restored = client.post(f'/api/orgadata-imports/{import_id}/preview', json={
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [
                {'product': CLEAR, 'temper': 'yes'},
                {'product': 'Clear Glass 4mm', 'temper': 'yes'},
                {'product': CLEAR, 'temper': 'yes'},
            ],
            'spacers': [{'product': SEEDED_SPACER}, {'product': SEEDED_SPACER, 'sealant': ''}],
        }],
    })
    assert restored.status_code == 200, restored.get_json()
    again = restored.get_json()['blocks'][0]
    assert again['spacers'][1]['sealant'] == poly
    assert again['igu_name'].count('+') == 4
    assert again['computed_thickness_mm'] == 48


def test_multi_block_multi_page_and_a_quantity_mismatch():
    parsed = parse_text(two_block_text())
    assert len(parsed['blocks']) == 2
    assert sum(line['qty'] for block in parsed['blocks'] for line in block['lines']) == 16
    assert parsed['sum_quantity'] == 16
    assert parsed['warnings'] == []
    assert parsed['blocks'][1]['lines'][0]['floor'] == 'A02 / 1'
    assert parsed['blocks'][1]['lines'][1]['line_number'] == 13
    broken = sample_text().replace('Sum Quantity: 12 Pcs.', 'Sum Quantity: 99 Pcs.')
    warned = parse_text(broken)
    assert any('99' in warning for warning in warned['warnings'])


def test_pdf_words_round_trip_and_a_scan_is_refused():
    parsed = parse_pdf_bytes(pdf_bytes(sample_text()))
    assert parsed['po'] == '2026-00348'
    assert len(parsed['blocks'][0]['lines']) == 11
    try:
        parse_pdf_bytes(blank_pdf())
    except Exception as exc:
        assert str(exc) == SCANNED_MESSAGE
    else:
        raise AssertionError('a PDF with no text layer was accepted')


def parse_pdf_bytes(payload):
    path = Path('/tmp/orgadata-test.pdf')
    path.write_bytes(payload)
    return parse_pdf(path)


def test_preview_maps_planibel_to_clear_and_keeps_position_on_the_floor(client):
    write_user('admin@test.com', 'admin')
    _open_windows()
    login(client, 'admin@test.com')
    uploaded = _upload(client, sample_text())
    assert uploaded.status_code == 200, uploaded.get_json()
    body = uploaded.get_json()
    assert body['source'] == SOURCE_LABEL
    assert body['customer_id'] == 'open-windows'
    assert body['currency'] == 'usd'
    assert 'fx_rate' in body
    block = body['blocks'][0]
    assert block['lites'][1]['product'] == CLEAR
    assert block['lites'][0]['product'] == ''
    assert block['product_id'] == ''
    assert block['product_id_missing'] is False
    line = body['lines'][0]
    assert line['line_number'] == 1
    assert line['floor'] == 'W01 / 1'
    assert line['product_id'] == ''
    assert line['total'] is None
    page = client.get('/quotes')
    assert b'Import ORGADATA GLASS ORDER' in page.data
    assert b'ORGADATA GLASS ORDER preview' in page.data
    assert b'<th>#</th><th>Floor</th><th>ID</th>' in page.data
    assert b'id="orgadata-company"' not in page.data
    assert b'id="quote-customer-error"' in page.data
    assert b'Upload an Open Windows or HighQ' not in page.data
    assert b'millimeters' in page.data
    assert b'millimetres' not in page.data
    assert b'id="orgadata-cancel"' in page.data
    assert b'resetOrgadataImport' in page.data
    assert b'data-field="sealant"' in page.data


def test_top_customer_is_sent_and_a_changed_lite_renames_the_igu(client):
    """The quote line name follows the selected glass, spacer, and sealant."""
    from documents import build_label
    from quoting import suggest_sealant
    write_user('admin@test.com', 'admin')
    _open_windows()
    customers = load_customers()
    customers['open-windows-west'] = dict(customers['open-windows'])
    customers['open-windows-west']['name'] = 'Open Windows West'
    save_customers(customers)
    login(client, 'admin@test.com')
    missing = _upload(client, sample_text())
    assert missing.status_code == 400
    assert missing.get_json()['error'] == 'Choose a customer company.'
    uploaded = _upload(client, sample_text(), customer_id='open-windows')
    assert uploaded.status_code == 200, uploaded.get_json()
    body = uploaded.get_json()
    assert body['customer_id'] == 'open-windows'
    both = {
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [{'product': CLEAR, 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
            'spacers': [{'product': SEEDED_SPACER}],
        }],
    }
    preview = client.post(f"/api/orgadata-imports/{body['id']}/preview", json=both)
    assert preview.status_code == 200, preview.get_json()
    block = preview.get_json()['blocks'][0]
    sealant = block['spacers'][0]['sealant']
    assert sealant == suggest_sealant(SEEDED_SPACER, block['spacers'][0]['sealant_options'])['selected']
    assert 'Polyurethane' in sealant
    assert any('Silicone' in name for name in block['spacers'][0]['sealant_options'])
    assert block['computed_thickness_mm'] == 28
    assert block['thickness_mismatch'] is False
    assert block['igu_name'].startswith('28 (1 1/8") - 6mmClear Glass Tempered+')
    assert 'Polysulfide' in block['igu_name']
    poly_total = preview.get_json()['lines'][0]['total']
    silicone = next(name for name in block['spacers'][0]['sealant_options'] if 'Silicone' in name)
    changed = client.post(f"/api/orgadata-imports/{body['id']}/preview", json={
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [{'product': 'Clear Glass 5mm', 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
            'spacers': [{'product': SEEDED_SPACER, 'sealant': silicone}],
        }],
    })
    assert changed.status_code == 200, changed.get_json()
    renamed = changed.get_json()['blocks'][0]
    assert renamed['computed_thickness_mm'] == 27
    assert renamed['pdf_thickness_mm'] == 28
    assert renamed['thickness_mismatch'] is True
    assert any('27 mm does not match the PDF thickness (28 mm)' in warning for warning in renamed['warnings'])
    assert renamed['igu_name'].startswith('27 (1 1/16") - 5mmClear Glass Tempered +')
    assert renamed['igu_name'].endswith('+6mmClear Glass Tempered')
    assert 'Silicone' in renamed['igu_name']
    assert changed.get_json()['lines'][0]['total'] != poly_total
    narrow = client.post(f"/api/orgadata-imports/{body['id']}/preview", json={
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [{'product': CLEAR, 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
            'spacers': [{'product': 'Technoform 11mm / sqf'}],
        }],
    }).get_json()['blocks'][0]
    offered = narrow['spacers'][0]['sealant_options']
    choice = suggest_sealant('Technoform 11mm / sqf', offered)
    assert narrow['spacers'][0]['sealant'] == choice['selected']
    assert choice['selected']
    if choice['match'] != 'exact':
        assert 'Using' in narrow['spacers'][0]['sealant_message']
    created = client.post(f"/api/orgadata-imports/{body['id']}/quote", json={
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [{'product': 'Clear Glass 5mm', 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
            'spacers': [{'product': SEEDED_SPACER, 'sealant': silicone}],
        }],
    })
    assert created.status_code == 200, created.get_json()
    item = created.get_json()['quote']['items'][0]
    assert item['name'] == renamed['igu_name']
    assert item['name'] == build_label(item['spec'])
    assert item['spec']['glass1'] == 'Clear Glass 5mm'
    assert item['spec']['sealant1'] == silicone
    assert '5mmClear Glass Tempered' in item['name']


def test_alias_prices_the_build_and_a_missing_production_id_is_not_invented(client):
    write_user('admin@test.com', 'admin')
    _open_windows()
    customers = load_customers()
    customers['open-windows']['additional_discount_percent'] = 10
    customers['open-windows']['price_addon_percent'] = 10
    customers['open-windows']['minimum_sqf_per_piece'] = 20
    save_customers(customers)
    login(client, 'admin@test.com')
    uploaded = _upload(client, sample_text()).get_json()
    mapped = client.post(f"/api/orgadata-imports/{uploaded['id']}/preview", json={
        'customer_id': 'open-windows',
        'remember': True,
        'blocks': [{
            'lites': [{'product': COATED, 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
            'spacers': [{'product': SPACER}],
        }],
    })
    assert mapped.status_code == 200, mapped.get_json()
    body = mapped.get_json()
    block = body['blocks'][0]
    assert block['lites'][0]['product'] == COATED
    assert block['spacers'][0]['product'] == SPACER
    assert block['product_id'] == ''
    assert block['product_id_missing'] is True
    assert any('No production ID yet' in warning for warning in block['warnings'])
    seeded = client.post(f"/api/orgadata-imports/{uploaded['id']}/preview", json={
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [{'product': COATED, 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
            'spacers': [{'product': SEEDED_SPACER}],
        }],
    }).get_json()
    assert seeded['blocks'][0]['product_id'] == '70'
    assert body['lines'][0]['floor'] == 'W01 / 1'
    assert body['lines'][0]['product_id'] == ''
    assert body['lines'][0]['total'] > 0
    assert any(line['sqf'] == 20 and line['real_sqf'] < 20 for line in body['lines'])
    created = client.post(f"/api/orgadata-imports/{uploaded['id']}/quote", json={
        'customer_id': 'open-windows',
        'project': body['project'],
        'po': body['po'],
        'contact': body['contact'],
        'reference_date': body['reference_date'],
        'remember': True,
        'blocks': [{
            'lites': [{'product': COATED, 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
            'spacers': [{'product': SPACER}],
        }],
    })
    assert created.status_code == 200, created.get_json()
    quote = created.get_json()['quote']
    assert quote['source'] == SOURCE_LABEL
    assert quote['project'] == 'AF17.0413.VLD.iKeith Pagnac.HH'
    assert quote['po'] == '2026-00348'
    assert quote['reference_date'] == '2026-11-16'
    assert quote['notes'] == 'Person in Charge: Alaleh Ashrafi'
    assert quote['status'] == 'draft'
    assert quote['type'] == 'size'
    assert quote['currency'] == 'usd'
    assert quote['has_source_pdf'] is True
    assert quote['additional_discount_percent'] == 10
    assert quote['price_addon_percent'] == 10
    assert quote['items'][0]['floor'] == 'W01 / 1'
    assert 'id' not in quote['items'][0]
    makeup = makeup_from_spec(quote['items'][0]['spec'])
    from production import igu_match_key
    stored = production_catalog()[igu_match_key(makeup)]
    assert not str(stored.get('product_id') or '').strip()
    exported = line_export(quote['items'][0], serial=1, currency='cad', fx_rate=quote.get('fx_rate'))
    assert exported['Floor Code'] == 'W01 / 1'
    assert exported['Serial Number'] == 1
    assert exported['Product ID'] == ''
    save_production_overrides({igu_match_key(makeup): {'product_id': 'IGU-48', 'product_name': makeup}})
    again = client.post(f"/api/orgadata-imports/{uploaded['id']}/preview", json={
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [{'product': COATED, 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
            'spacers': [{'product': SPACER}],
        }],
    })
    assert again.get_json()['blocks'][0]['product_id'] == 'IGU-48'
    assert again.get_json()['lines'][0]['product_id'] == 'IGU-48'
    reused = _upload(client, sample_text(), customer_id='open-windows').get_json()
    assert reused['blocks'][0]['lites'][0]['product'] == ''
    assert any(
        'Optisolar UD80 6mm is not in the price list' in warning
        for warning in reused['blocks'][0]['warnings']
    )
    assert reused['blocks'][0]['spacers'][0]['product'] == SPACER
    exported_later = line_export(quote['items'][0], serial=1)
    assert exported_later['Product ID'] == 'IGU-48'
    assert reused['blocks'][0]['lites'][0]['product'] != 'Solarban60 VT 6mm'
    pdf = client.get(f"/api/quotes/{quote['id']}/source-pdf")
    assert pdf.status_code == 200
    assert pdf.data.startswith(b'%PDF')
    assert not any(line.get('name') == 'GST' for line in quote.get('tax_lines') or [])


def test_customer_fx_is_hidden_and_operations_see_only_their_quote(client):
    _open_windows('ops@openwindows.test', 'sales')
    _open_windows('lead@openwindows.test', 'management')
    login(client, 'ops@openwindows.test')
    uploaded = _upload(client, sample_text())
    assert uploaded.status_code == 200, uploaded.get_json()
    body = uploaded.get_json()
    assert 'fx_rate' not in body
    assert body['customer_id'] == 'open-windows'
    created = client.post(f"/api/orgadata-imports/{body['id']}/quote", json={
        'blocks': [{
            'lites': [{'product': COATED, 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
            'spacers': [{'product': SPACER}],
        }],
    })
    assert created.status_code == 200, created.get_json()
    quote_id = created.get_json()['id']
    assert 'fx_rate' not in created.get_json()['quote']
    login(client, 'lead@openwindows.test')
    visible = client.get('/api/quotes')
    assert any(row['id'] == quote_id for row in visible.get_json())
    write_user('other@openwindows.test', 'customer', customer_id='open-windows', customer_name='Open Windows', customer_subrole='sales')
    login(client, 'other@openwindows.test')
    hidden = client.get('/api/quotes')
    assert all(row['id'] != quote_id for row in hidden.get_json())
    denied = client.get(f'/api/quotes/{quote_id}/source-pdf')
    assert denied.status_code == 404


def test_compact_triple_keeps_plain_solarban_annealed_and_notes_clear_vitro(client):
    """Plain Solarban 60 is the annealable 6 mm row. VT is only for a tempered lite."""
    from quoting import CLEAR_VITRO_REQUIRED, default_temper
    write_user('admin@test.com', 'admin')
    _open_windows()
    login(client, 'admin@test.com')
    text = Path('tests/fixtures/orgadata_compact_triple.txt').read_text()
    parsed = parse_text(text)
    assert parsed['project'] == 'AF30.0019 STV.0.Derek'
    assert parsed['po'] == '2025-00156'
    block = parsed['blocks'][0]
    assert block['configuration'] == '6+4+6mm'
    assert block['gaps'] == [18, 18]
    assert [lite['thickness_mm'] for lite in block['lites']] == [6, 4, 6]
    assert [lite['source'] for lite in block['lites']] == ['Solarban 60', 'SolarCoat', 'Clear']
    assert block['tempered'] is False
    assert sum(line['qty'] for line in block['lines']) == 2
    assert parsed['sum_quantity'] == 2
    assert parsed['warnings'] == []
    assert block['warnings'] == []
    assert default_temper('Solarban60 VT 6mm') == 'yes'
    assert default_temper('Solarban60 6mm') == 'n/a'
    assert default_temper('SolarCoat 4mm') == 'n/a'
    uploaded = _upload(client, text)
    assert uploaded.status_code == 200, uploaded.get_json()
    body = uploaded.get_json()
    shown = body['blocks'][0]
    assert [lite['product'] for lite in shown['lites']] == [
        'Solarban60 6mm', 'SolarCoat 4mm', 'Clear Glass 6mm',
    ]
    assert [lite['temper'] for lite in shown['lites']] == ['n/a', 'n/a', 'n/a']
    assert shown['tempered'] is False
    assert sum(line['qty'] for line in shown['lines']) == 2
    # 4000 x 2500 mm fits the Guardian jumbo 204 x 130 sheet used for Clear Glass 6mm.
    assert all(not line.get('clear_vitro_note') for line in shown['lines'])
    page = client.get('/quotes').get_data(as_text=True)
    assert 'data-clear-vitro' in page
    assert CLEAR_VITRO_REQUIRED in page
    spacer = 'Superspacer 18mm / sqf'
    preview = client.post(f"/api/orgadata-imports/{body['id']}/preview", json={
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [
                {'product': 'Solarban60 VT 6mm', 'temper': 'yes'},
                {'product': 'SolarCoat 4mm', 'temper': 'n/a'},
                {'product': 'Clear Glass 6mm', 'temper': 'n/a'},
            ],
            'spacers': [{'product': spacer}, {'product': spacer}],
        }],
    })
    assert preview.status_code == 200, preview.get_json()
    built = preview.get_json()['blocks'][0]
    assert built['computed_thickness_mm'] == 52
    assert built['thickness_mismatch'] is False
    assert built['igu_name'].startswith('52 (2 1/16") - 6mmSolarban60 VT Tempered +')
    assert '4mmSolarCoat' in built['igu_name']
    assert '6mmClear Glass' in built['igu_name']
    assert 'Tempered +18mm' in built['igu_name'] or '6mmSolarban60 VT Tempered +' in built['igu_name']
    created = client.post(f"/api/orgadata-imports/{body['id']}/quote", json={
        'customer_id': 'open-windows',
        'blocks': [{
            'lites': [
                {'product': 'Solarban60 VT 6mm', 'temper': 'yes'},
                {'product': 'SolarCoat 4mm', 'temper': 'n/a'},
                {'product': 'Clear Glass 6mm', 'temper': 'n/a'},
            ],
            'spacers': [{'product': spacer}, {'product': spacer}],
        }],
    })
    assert created.status_code == 200, created.get_json()
    stored = next(row for row in load_quotes() if row['id'] == created.get_json()['id'])
    assert CLEAR_VITRO_REQUIRED not in (stored['items'][0].get('remarks') or '')
    import documents
    assert CLEAR_VITRO_REQUIRED not in documents.line_description(stored['items'][0])


GENERATED_IGU = (
    '52 (2 1/16") - 6mmSolarban60 VT Tempered +18mmSuperSpacer with Argon(Polysulfide)'
    '+4mmSolarCoat Tempered +18mmSuperSpacer with Argon(Polysulfide)+6mmClear Glass Tempered'
)


def test_plain_solarban_60_stays_annealed_and_ignores_the_generated_igu_name():
    """The Derek block name has no VT and no Tempered. The preview IGU line is not PDF text."""
    from orgadata_import import glass_alias_key, map_document, match_glass
    import pricing_catalog
    glass = [row['name'] for row in pricing_catalog.material_lists()[0]]
    spacers = [row['name'] for row in pricing_catalog.material_lists()[1]]
    assert 'Solarban60 6mm' in glass
    text = Path('tests/fixtures/orgadata_compact_triple.txt').read_text()
    text += '\n' + GENERATED_IGU + '\n'
    parsed = parse_text(text)
    block = parsed['blocks'][0]
    assert block['name'] == '6Solarban 60-18-4SolarCoat-18- 6Clear'
    assert block['tempered'] is False
    mapped = map_document(parsed, glass, spacers, {
        'glass': {glass_alias_key('Solarban 60'): 'Solarban60 VT 6mm'},
        'spacer': {},
    })
    lites = mapped['blocks'][0]['lites']
    assert [lite['product'] for lite in lites] == [
        'Solarban60 6mm', 'SolarCoat 4mm', 'Clear Glass 6mm',
    ]
    assert [lite['temper'] for lite in lites] == ['n/a', 'n/a', 'n/a']
    assert all('VT' not in (lite['product'] or '') for lite in lites)
    assert match_glass('Solarban60 VT', 6, glass, {}) == 'Solarban60 VT 6mm'
    assert match_glass('Solarban 60 Tempered', 6, glass, {}) == 'Solarban60 VT 6mm'
    without_plain = [name for name in glass if name != 'Solarban60 6mm']
    missed = map_document(parse_text(Path('tests/fixtures/orgadata_compact_triple.txt').read_text()), without_plain, spacers, {})
    first = missed['blocks'][0]['lites'][0]
    assert first['product'] == ''
    assert first['temper'] == 'n/a'
    assert any('Solarban60 VT was not used' in warning for warning in missed['blocks'][0]['warnings'])


def test_size_rows_survive_a_split_table_inch_fractions_and_a_bare_id_header():
    split = """
Open Windows / Richmond BC
Date: 2026-12-02
Glass/Panel Order
Project name: AF30.0019.STV.0.Derek    Job number: 2025-00156
Person in Charge: Derek
Glass
Name: 6Solarban 60-18-4SolarCoat-18- 6Clear
Configuration: 6+4+6mm
Thickness: 6/18/4/18/6 = 52 mm   Spacer: Aluminium/Steel
Position / Number Quantity Width [mm] Height [mm]
ID
W01 / 1
2
4,000
2,500
Sum: 2
Sum Quantity: 2 Pcs
"""
    parsed = parse_text(split)
    row = parsed['blocks'][0]['lines'][0]
    assert row['floor'] == 'W01 / 1'
    assert row['qty'] == 2
    assert row['width_mm'] == 4000
    assert row['height_mm'] == 2500
    assert parsed['warnings'] == []
    assert parsed['blocks'][0]['warnings'] == []

    inches = split.replace(
        'W01 / 1\n2\n4,000\n2,500',
        'W01 / 1    2    157 1/2"    98 7/16"',
    )
    inch_row = parse_text(inches)['blocks'][0]['lines'][0]
    assert inch_row['qty'] == 2
    assert inch_row['width_mm'] == round(157.5 * 25.4, 2)
    assert inch_row['height_mm'] == round((98 + 7 / 16) * 25.4, 2)

    missing = split.replace('W01 / 1\n2\n4,000\n2,500\n', '')
    missed = parse_text(missing)
    warning = ' '.join(missed['blocks'][0]['warnings'])
    assert 'no size rows' in warning
    assert 'Text near the size table' in warning
    assert 'ID' in warning
    assert 'Sum Quantity: 2 Pcs' in warning


def test_header_fields_merge_when_size_rows_come_from_another_read(monkeypatch):
    """The row read must not wipe Job, PO, or Person in Charge found on another read."""
    header = """
Position / Number Quantity Width [mm] Height [mm]
Date: 2026-12-02
Glass/Panel Order
Project name: AF30.0019.STV.0.Derek    Job number: 2025-00156
Person in Charge: Alaleh Ashrafi
Glass
Name: 6Solarban 60-18-4SolarCoat-18- 6Clear
Configuration: 6+4+6mm
Thickness: 6/18/4/18/6 = 52 mm
Sum Quantity: 2 Pcs
"""
    rows = """
Rev.1 / draft
Date: 2026-12-02
Glass/Panel Order
Glass
Name: 6Solarban 60-18-4SolarCoat-18- 6Clear
Configuration: 6+4+6mm
Thickness: 6/18/4/18/6 = 52 mm
ID
W01 / 1
2
4,000
2,500
Sum: 2
Sum Quantity: 2 Pcs
"""
    monkeypatch.setattr('orgadata_import.read_pdf_texts', lambda path: [header, rows])
    document = parse_pdf('derek.pdf')
    assert document['sender'] == 'Position'
    assert document['project'] == 'AF30.0019.STV.0.Derek'
    assert document['po'] == '2025-00156'
    assert document['contact'] == 'Alaleh Ashrafi'
    assert document['reference_date'] == '2026-12-02'
    assert document['sum_quantity'] == 2
    row = document['blocks'][0]['lines'][0]
    assert row['floor'] == 'W01 / 1'
    assert row['qty'] == 2
    assert row['width_mm'] == 4000
    assert row['height_mm'] == 2500
    assert document['blocks'][0]['lites'][0]['source'] == 'Solarban 60'


VICTOR_ERIC = """
Open Windows / Richmond BC
Date: 2026-11-27
Glass/Panel Order
Project name: AF16.0232.ALX.Alex.Victor Eric        Job number:   2026-00382
Person in Charge: Nicu Florescu
Glass
Name:
        48 6UD80 + 4clear+ 6UD80, 48mm ULTRACLEAR 6mm Optisolar UD80 (2) + 4mm
        clear + 6mm Optisolar UD80 (5) TEMPERED ARGON
Configuration:          6+4+6mm
Thickness:              6/16/4/16/6 = 48 mm           Spacer:         Aluminium/Steel
Position /              Quantity       Width       Height         Area    Perimeter         Weight
Number                                 [mm]         [mm]      [m²/Sum]     [m/Sum]        [kg/Sum]
Door 02 / 1                      1       654        2,149         1.41           5.61         56.2
Sum:                             1                                1.41           5.61         56.2
Sum Quantity:        1 Pcs.
"""

MUNISH_ROWS = [
    ('W01 / 1', 2, 1776, 2357),
    ('W02 / 1', 1, 1015, 2230),
    ('W03 / 1', 1, 2975, 689),
    ('Panel 04 / 1', 2, 1667, 2543),
    ('Panel 04 / 3', 1, 687, 2497),
    ('W05 / 1', 1, 1015, 562),
    ('W06 / 1', 1, 1142, 2360),
    ('W07 / 1', 2, 1776, 2365),
    ('W08 / 1', 1, 1015, 2238),
    ('W09 / 1', 1, 1765, 1142),
    ('W09 / 2', 1, 438, 1015),
    ('W10 / 1', 1, 1765, 1142),
    ('W10 / 2', 1, 438, 1015),
    ('W11 / 1', 1, 562, 1015),
    ('W12 / 1', 1, 1015, 625),
    ('W13 / 1', 1, 1765, 1142),
    ('W13 / 2', 1, 438, 1015),
    ('W14 / 1', 1, 1765, 1142),
    ('W14 / 2', 1, 438, 1015),
    ('W15 / 1', 1, 1019, 625),
    ('W16 / 1', 1, 1142, 2360),
    ('W17 / 1', 1, 1142, 1142),
    ('Door 18 / 1', 2, 2150, 1813),
    ('W19 / 1', 1, 2665, 1142),
    ('W20 / 1', 1, 2665, 1142),
    ('W21 / 1', 1, 1146, 1752),
    ('Door 22 / 1', 2, 2150, 1813),
]


def _mm(value):
    return f'{value:,}' if value >= 1000 else str(value)


def _munish_text():
    body = []
    for index, (floor, qty, width, height) in enumerate(MUNISH_ROWS):
        if index == 19:
            body.extend([
                'Page 1',
                'Page 2',
                'Interior View',
                'Position /              Quantity       Width       Height         Area    Perimeter         Weight',
                'Number                                 [mm]         [mm]      [m²/Sum]     [m/Sum]        [kg/Sum]',
            ])
        body.append(f'{floor}                      {qty}       {_mm(width)}        {_mm(height)}         1.00           1.00         10.0')
    rows = '\n'.join(body)
    return f"""
Open Windows / Richmond BC
Date: 2026-11-27
Glass/Panel Order
Project name: AF.11.0125.MRS.marius.MUNISH        Job number:   2026-00372
Person in Charge: Marius
Glass
Name:
        48 6UD80 + 4clear+ 6UD80, 48mm ULTRACLEAR 6mm Optisolar UD80 (2) + 4mm
        clear + 6mm Optisolar UD80 (5) TEMPERED ARGON
Configuration:          6+4+6mm
Thickness:              6/16/4/16/6 = 48 mm           Spacer:         Aluminium/Steel
Position /              Quantity       Width       Height         Area    Perimeter         Weight
Number                                 [mm]         [mm]      [m²/Sum]     [m/Sum]        [kg/Sum]
{rows}
Sum:                             32                               32.00          32.00        320.0
Sum Quantity:        32 Pcs.
"""


def test_door_position_parses_and_optisolar_ud80_is_not_solarban():
    """Door 02 / 1 is a position. Optisolar UD80 is not Solarban, even via a saved alias."""
    from orgadata_import import glass_alias_key, map_document, match_glass
    import pricing_catalog
    glass = [row['name'] for row in pricing_catalog.material_lists()[0]]
    spacers = [row['name'] for row in pricing_catalog.material_lists()[1]]
    assert not any('optisolar' in name.casefold() or 'ud80' in name.casefold() for name in glass)
    parsed = parse_text(VICTOR_ERIC)
    assert parsed['project'] == 'AF16.0232.ALX.Alex.Victor Eric'
    assert parsed['po'] == '2026-00382'
    assert parsed['sum_quantity'] == 1
    assert parsed['warnings'] == []
    block = parsed['blocks'][0]
    assert block['warnings'] == []
    row = block['lines'][0]
    assert row['floor'] == 'Door 02 / 1'
    assert row['qty'] == 1
    assert row['width_mm'] == 654
    assert row['height_mm'] == 2149
    assert block['tempered'] is True
    assert [lite['source'] for lite in block['lites']] == [
        'ULTRACLEAR Optisolar UD80', 'clear', 'Optisolar UD80',
    ]
    aliases = {
        'glass': {
            glass_alias_key('Optisolar UD80'): 'Solarban60 VT 6mm',
            glass_alias_key('ULTRACLEAR Optisolar UD80'): 'Solarban60 VT 6mm',
        },
        'spacer': {},
    }
    mapped = map_document(parsed, glass, spacers, aliases)
    lites = mapped['blocks'][0]['lites']
    assert [lite['product'] for lite in lites] == ['', 'Clear Glass 4mm', '']
    assert [lite['temper'] for lite in lites] == ['yes', 'yes', 'yes']
    assert all('Solarban' not in (lite['product'] or '') for lite in lites)
    note = 'Optisolar UD80 6mm is not in the price list; add it under Pricing > Add a glass'
    assert mapped['blocks'][0]['warnings'].count(note) == 2
    assert match_glass('Optisolar UD80', 6, glass, aliases['glass'], tempered=True) == ''
    found = map_document(parsed, glass + ['Optisolar UD80 6mm'], spacers, aliases)
    assert [lite['product'] for lite in found['blocks'][0]['lites']] == [
        'Optisolar UD80 6mm', 'Clear Glass 4mm', 'Optisolar UD80 6mm',
    ]


def test_munish_keeps_panel_and_door_rows_across_the_page_break():
    """Word-prefixed positions on both pages are size rows. 27 lines, 32 pieces."""
    parsed = parse_text(_munish_text())
    assert parsed['project'] == 'AF.11.0125.MRS.marius.MUNISH'
    assert parsed['po'] == '2026-00372'
    assert parsed['sum_quantity'] == 32
    assert parsed['warnings'] == []
    block = parsed['blocks'][0]
    assert not any('Quantity' in warning or 'no size rows' in warning for warning in block['warnings'])
    lines = block['lines']
    assert len(lines) == 27
    assert sum(line['qty'] for line in lines) == 32
    assert [(line['floor'], line['qty'], line['width_mm'], line['height_mm']) for line in lines] == [
        (floor, qty, width, height) for floor, qty, width, height in MUNISH_ROWS
    ]
    assert lines[3]['floor'] == 'Panel 04 / 1'
    assert lines[22]['floor'] == 'Door 18 / 1'
    assert lines[26]['floor'] == 'Door 22 / 1'


def test_remember_matches_stays_off_until_the_box_is_ticked(client):
    """The company match checkbox starts unchecked and only saves when it is ticked."""
    from orgadata_import import aliases_for
    page = Path('templates/partials/orgadata_import.html').read_text()
    assert 'id="orgadata-remember" checked' not in page
    assert 'id="orgadata-remember"' in page
    assert 'const keepRemember' in page
    assert 'rememberBox.checked = keepRemember' in page
    write_user('admin@test.com', 'admin')
    _open_windows()
    assert login(client, 'admin@test.com').status_code == 302
    assert b'id="orgadata-remember" checked' not in client.get('/quotes').data
    uploaded = _upload(client, sample_text(), customer_id='open-windows')
    assert uploaded.status_code == 200, uploaded.get_json()
    import_id = uploaded.get_json()['id']
    blocks = [{
        'lites': [{'product': COATED, 'temper': 'yes'}, {'product': CLEAR, 'temper': 'yes'}],
        'spacers': [{'product': SPACER}],
    }]
    quiet = client.post(f'/api/orgadata-imports/{import_id}/preview', json={
        'customer_id': 'open-windows', 'blocks': blocks,
    })
    assert quiet.status_code == 200, quiet.get_json()
    assert aliases_for('open-windows') == {'glass': {}, 'spacer': {}}
    still = client.post(f'/api/orgadata-imports/{import_id}/preview', json={
        'customer_id': 'open-windows', 'remember': False, 'blocks': blocks,
    })
    assert still.status_code == 200, still.get_json()
    assert aliases_for('open-windows') == {'glass': {}, 'spacer': {}}
    created = client.post(f'/api/orgadata-imports/{import_id}/quote', json={
        'customer_id': 'open-windows', 'blocks': blocks,
    })
    assert created.status_code == 200, created.get_json()
    assert aliases_for('open-windows') == {'glass': {}, 'spacer': {}}
    again = _upload(client, sample_text(), customer_id='open-windows')
    assert again.status_code == 200, again.get_json()
    remembered = client.post(f"/api/orgadata-imports/{again.get_json()['id']}/preview", json={
        'customer_id': 'open-windows', 'remember': True, 'blocks': blocks,
    })
    assert remembered.status_code == 200, remembered.get_json()
    saved = aliases_for('open-windows')
    assert COATED in saved['glass'].values()
    assert SPACER in saved['spacer'].values()


def test_scanned_and_other_pdfs_are_rejected(client):
    write_user('admin@test.com', 'admin')
    login(client, 'admin@test.com')
    scanned = client.post('/api/orgadata-imports', data={'file': (io.BytesIO(blank_pdf()), 'scan.pdf')})
    assert scanned.status_code == 400
    assert scanned.get_json()['error'] == SCANNED_MESSAGE
    other = client.post('/api/orgadata-imports', data={'file': (io.BytesIO(pdf_bytes('Hello from a packing list')), 'note.pdf')})
    assert other.status_code == 400
    assert 'Glass/Panel Order' in other.get_json()['error']
    assert load_quotes() == [] or all(row.get('source') != SOURCE_LABEL for row in load_quotes())
