"""Production Excel uses the factory's exact Product Name, trailing space included."""

import io
import json

from openpyxl import load_workbook

import production


def _spec(glass1, spacer1, glass2, spacer2, glass3, temper='yes'):
    return {
        'glass1': glass1, 'temper1': temper,
        'spacer1': spacer1, 'sealant1': 'Polysulfide',
        'glass2': glass2, 'temper2': temper,
        'spacer2': spacer2, 'sealant2': 'Polysulfide',
        'glass3': glass3, 'temper3': temper,
        'width': 1015, 'height': 2230, 'unit': 'mm',
    }


def _rows():
    return json.loads(open(production.factory_products_path(), encoding='utf-8').read())


def _factory():
    names = {}
    for row in _rows():
        product_id = str(row['id'] if 'id' in row else row['product_id'])
        name = row['name'] if 'name' in row else row['product_name']
        names[product_id] = name
    return names


def test_every_factory_entry_round_trips_unchanged():
    path = production.factory_products_path()
    original = open(path, encoding='utf-8').read()
    rows = json.loads(original)
    assert json.loads(original) == rows
    assert len(rows) == 190
    assert len({row['id'] for row in rows}) == 190
    counts = {}
    for row in rows:
        counts[row['class']] = counts.get(row['class'], 0) + 1
        assert production.factory_export_name(row['id']) == row['name']
        assert production.factory_export_name(str(row['id'])) == row['name']
    assert counts == {
        'Tempered IGU': 65,
        'Tempered triple IGU': 62,
        'Annealed IGU': 43,
        'Annealed Triple IGU': 15,
        'Annealed + Tempered IGU': 5,
    }


def test_id_213_exports_with_the_factory_trailing_space():
    spec = _spec(
        'Solarban60 VT 4mm', 'Superspacer 18mm / sqf',
        'Clear Glass 4mm', 'Superspacer 18mm / sqf',
        'Clear Glass 4mm',
    )
    item = {'name': 'stale', 'spec': spec, 'pcs': 1, 'floor': 'W42 / 1', 'price_sqf': 11.58}
    identity = production.excel_identity(item)
    exact = _factory()['213']
    assert identity['product_id'] == '213'
    assert identity['product_name'] == exact
    assert identity['product_name'].endswith(' ')
    book = load_workbook(io.BytesIO(production.workbook_bytes([item])))
    sheet = book['Production']
    headers = [cell.value for cell in sheet[1]]
    name_col = headers.index('Product Name') + 1
    id_col = headers.index('Product ID') + 1
    assert sheet.cell(2, id_col).value == 213
    assert sheet.cell(2, name_col).value == exact
    assert sheet.cell(2, name_col).value.endswith(' ')


def test_id_145_exports_without_a_trailing_space():
    spec = _spec(
        'Solarban60 VT 6mm', 'Superspacer 18mm / sqf',
        'SolarCoat 4mm', 'Superspacer 18mm / sqf',
        'Clear Glass 6mm',
    )
    identity = production.excel_identity({'name': 'stale', 'spec': spec})
    exact = _factory()['145']
    assert identity['product_id'] == '145'
    assert identity['product_name'] == exact
    assert not identity['product_name'].endswith(' ')


def test_munish_6184164_is_228_and_technoform_w07_is_229():
    """The two builds that were blank in the old MUNISH file now have factory IDs."""
    superspacer = _spec(
        'Solarban60 VT 6mm', 'Superspacer 18mm / sqf',
        'Clear Glass 4mm', 'Superspacer 16mm / sqf',
        'Clear Glass 4mm',
    )
    technoform = _spec(
        'Solarban60 VT 6mm', 'Technoform 16mm / sqf',
        'Clear Glass 6mm', 'Technoform 14mm / sqf',
        'Clear Glass 6mm',
    )
    rows = production.export_lines([
        {'name': 'old', 'floor': 'W02 / 1', 'pcs': 1, 'price_sqf': 14.15, 'spec': superspacer},
        {'name': 'old', 'floor': 'W07 / 1', 'pcs': 2, 'price_sqf': 14.79, 'spec': technoform},
    ])
    exact = _factory()
    assert rows[0]['Floor Code'] == 'W02 / 1'
    assert rows[0]['Product ID'] == '228'
    assert rows[0]['Product Name'] == exact['228']
    assert rows[0]['Product Name'].endswith(' ')
    assert rows[1]['Floor Code'] == 'W07 / 1'
    assert rows[1]['Product ID'] == '229'
    assert rows[1]['Product Name'] == exact['229']
    assert rows[1]['Product Name'].endswith(' ')


def test_id_226_keeps_the_factory_spelling_of_the_overall_size():
    spec = _spec(
        'LoE Q-270 4mm', 'Superspacer 16mm / sqf',
        'Clear Glass 4mm', 'Superspacer 14mm / sqf',
        'Clear Glass 4mm',
    )
    identity = production.excel_identity({'name': 'stale', 'spec': spec})
    assert identity['product_id'] == '226'
    assert identity['product_name'] == _factory()['226']
    assert identity['product_name'].startswith('42- 4mmLoE')


def test_a_tight_tempered_plus_still_matches_the_same_id():
    spaced = production.registry_for_name(_factory()['213'])
    tight = production.registry_for_name(_factory()['213'].replace('Tempered +', 'Tempered+').rstrip(' '))
    assert spaced['product_id'] == tight['product_id'] == '213'


def test_generator_reproduces_the_dominant_factory_pattern():
    """179 of 190 names match. The rest are odd spacing or a code that disagrees with the name."""
    rows = _rows()
    exceptions = []
    for row in rows:
        got = production.suggest_factory_from_code(row['code'])
        if not got or got['name'] != row['name'] or got['code'] != row['code'] or got['class'] != row['class']:
            exceptions.append(row['id'])
    assert len(rows) - len(exceptions) == 179
    assert exceptions == [51, 145, 226, 227, 134, 7, 64, 101, 111, 122, 224]


def test_an_unmatched_build_exports_a_factory_style_name_and_a_new_product_sheet():
    spec = {
        'glass1': 'Planitherm 6mm', 'temper1': 'yes',
        'spacer1': 'Superspacer 12mm / sqf', 'sealant1': 'Polysulfide',
        'glass2': 'Clear Glass 6mm', 'temper2': 'yes',
        'width': 24, 'height': 36, 'unit': 'in',
    }
    item = {'name': 'new', 'spec': spec, 'pcs': 1, 'price_sqf': 4}
    identity = production.excel_identity(item)
    suggestion = production.suggest_factory_product(spec)
    assert identity['product_id'] == ''
    assert identity['matched'] is False
    assert identity['product_name'] == suggestion['name']
    assert identity['product_name'] == (
        '24 - 6mmPlanitherm Tempered +12mmSuperSpacer with Argon(Polysulfide)+6mmClear Glass Tempered '
    )
    assert suggestion['code'] == 'T6Planitherm+12SuperSpacer with Argon(Polysulfide)+T6Clear Glass'
    assert suggestion['class'] == 'Tempered IGU'
    book = load_workbook(io.BytesIO(production.workbook_bytes([item])))
    notice = book['New products']
    assert notice['A1'].value == 'New products to create in the production ERP'
    assert notice['A3'].value == suggestion['code']
    assert notice['B3'].value == suggestion['name']
    assert notice['B3'].value.endswith(' ')
    assert notice['C3'].value == 'Tempered IGU'
    assert book['Production']['C2'].value in (None, '')


def test_each_igu_class_exports_its_exact_factory_name():
    """One build from each factory class, including trailing spaces and Tempered+."""
    samples = [
        ('7', _spec('Clear Glass 6mm', 'Superspacer 16mm / sqf', 'Clear Glass 6mm', '', '', temper='yes'), 'Tempered IGU'),
        ('213', _spec('Solarban60 VT 4mm', 'Superspacer 18mm / sqf', 'Clear Glass 4mm', 'Superspacer 18mm / sqf', 'Clear Glass 4mm'), 'Tempered triple IGU'),
        ('134', {
            'glass1': 'SolarCoat 4mm', 'temper1': 'n/a',
            'spacer1': 'Superspacer 12mm / sqf', 'sealant1': 'Polysulfide',
            'glass2': 'Clear Glass 4mm', 'temper2': 'n/a',
            'width': 20, 'height': 30, 'unit': 'in',
        }, 'Annealed IGU'),
        ('27', {
            'glass1': 'Solarban60 4mm', 'temper1': 'n/a',
            'spacer1': 'Superspacer 12mm / sqf', 'sealant1': 'Polysulfide',
            'glass2': 'SolarCoat 4mm', 'temper2': 'n/a',
            'spacer2': 'Superspacer 12mm / sqf', 'sealant2': 'Polysulfide',
            'glass3': 'Clear Glass 4mm', 'temper3': 'n/a',
            'width': 24, 'height': 36, 'unit': 'in',
        }, 'Annealed Triple IGU'),
        ('199', {
            'glass1': 'LoE 180 4mm', 'temper1': 'n/a',
            'spacer1': 'Superspacer 16mm / sqf', 'sealant1': 'Polysulfide',
            'glass2': 'SolarCoat 4mm', 'temper2': 'yes',
            'width': 24, 'height': 36, 'unit': 'in',
        }, 'Annealed + Tempered IGU'),
    ]
    classes = {row['class']: row for row in _rows()}
    names = _factory()
    for product_id, spec, class_name in samples:
        identity = production.excel_identity({'name': 'stale', 'spec': spec})
        assert identity['product_id'] == product_id, class_name
        assert identity['product_name'] == names[product_id]
        assert classes[class_name]['class'] == class_name
    assert names['7'].endswith('Tempered ')
    assert 'Tempered+16mm' in names['7']
    assert names['213'].endswith('Tempered ')
    assert names['134'].startswith('20- 4mmSolarCoat')
    assert not names['134'].endswith(' ')
    assert not names['27'].endswith(' ')
    assert names['199'].endswith('Tempered ')
