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


def _factory():
    rows = json.loads(open(production.factory_products_path(), encoding='utf-8').read())
    return {row['product_id']: row['product_name'] for row in rows}


def test_factory_list_keeps_a_trailing_space_on_every_name_except_145():
    names = _factory()
    assert len(names) == 62
    assert names['213'].endswith('Tempered ')
    assert names['145'].endswith('Tempered')
    assert not names['145'].endswith(' ')
    assert sum(name.endswith(' ') for name in names.values()) == 61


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
