"""Annealed and temperable glass names stay paired on the quote form.

The pairs come from the priced catalog, not from a handwritten nickname list.
"""

from quoting import temper_pairs, temper_switch_map
from tests.conftest import login, write_user


EXPECTED_PAIRS = [
    ('ClimaGuard 53/23 Clear 4mm', 'ClimaGuard 53 HT Clear 4mm'),
    ('ClimaGuard 53/23 Clear 5mm', 'ClimaGuard 53 HT Clear 5mm'),
    ('ClimaGuard 55 Clear 4mm', 'ClimaGuard 55 HT Clear 4mm'),
    ('ClimaGuard 55 Clear 5mm', 'ClimaGuard 55 HT Clear 5mm'),
    ('ClimaGuard 62/27 Clear 4mm', 'ClimaGuard 62 HT Clear 4mm'),
    ('ClimaGuard 62/27 Clear 5mm', 'ClimaGuard 62 HT Clear 5mm'),
    ('ClimaGuard 70 Clear 4mm', 'ClimaGuard 70 HT Clear 4mm'),
    ('ClimaGuard 70 Clear 5mm', 'ClimaGuard 70 HT Clear 5mm'),
    ('LoE 180 4mm', 'LoE Q-180 4mm'),
    ('LoE 180 5mm', 'LoE Q-180 5mm'),
    ('LoE 180 6mm', 'LoE Q-180 6mm'),
    ('LoE 270 4mm', 'LoE Q-270 4mm'),
    ('LoE 270 5mm', 'LoE Q-270 5mm'),
    ('LoE 270 6mm', 'LoE Q-270 6mm'),
    ('LoE 366 4mm', 'LoE Q-366 4mm'),
    ('LoE 366 5mm', 'LoE Q-366 5mm'),
    ('LoE 366 6mm', 'LoE Q-366 6mm'),
    ('Planitherm 4mm', 'Planitherm II EZP 4mm'),
    ('Planitherm 6mm', 'Planitherm  II EZP 6mm'),
    ('Planitherm Lux 4mm', 'Planitherm Lux II EZP 4mm'),
    ('Planitherm Lux 6mm', 'Planitherm Lux II EZP 6mm'),
    ('SKN176 4mm 3300x5100 MXC tariff 0%', 'SKN176II EZP 4mm 3300x5100 MXC tariff 0%'),
    ('SKN176 4mm 3300x5100 MXC tariff 15%', 'SKN176II EZP 4mm 3300x5100 MXC tariff 15%'),
    ('SKN176 6mm 3300x5100 MXC tariff 0%', 'SKN176II EZP 6mm 3300x5100 MXC tariff 0%'),
    ('SKN176 6mm 3300x5100 MXC tariff 15%', 'SKN176II EZP 6mm 3300x5100 MXC tariff 15%'),
    ('Solarban60 4mm', 'Solarban60 VT 4mm'),
    ('Solarban60 5mm', 'Solarban60 VT 5mm'),
    ('Solarban60 6mm', 'Solarban60 VT 6mm'),
]


def _rows():
    import pricing_catalog
    glass, _spacers, _sealants = pricing_catalog.material_lists()
    return glass


def test_every_priced_annealed_and_temperable_pair():
    rows = _rows()
    assert temper_pairs(rows) == EXPECTED_PAIRS
    switches = temper_switch_map(rows)
    clear = switches['Clear Glass 6mm']
    assert clear == {'annealed': 'Clear Glass 6mm', 'tempered': 'Clear Glass 6mm'}
    solar = switches['SolarCoat 6mm']
    assert solar['annealed'] == solar['tempered'] == 'SolarCoat 6mm'
    ezp = switches['Planitherm II EZP 4mm']
    assert ezp['annealed'] == ezp['tempered'] == 'Planitherm II EZP 4mm'
    plain = switches['Planitherm 6mm']
    assert plain['annealed'] == 'Planitherm 6mm'
    assert plain['tempered'] == 'Planitherm  II EZP 6mm'
    coated = switches['LoE i89 4mm']
    assert coated['annealed'] == coated['tempered'] == 'LoE i89 4mm'
    annealed = switches['ClimaGuard 55 Clear 4mm']
    assert annealed['annealed'] == 'ClimaGuard 55 Clear 4mm'
    assert annealed['tempered'] == 'ClimaGuard 55 HT Clear 4mm'
    tempered = switches['ClimaGuard 55 HT Clear 4mm']
    assert tempered['tempered'] == 'ClimaGuard 55 HT Clear 4mm'
    assert tempered['annealed'] == 'ClimaGuard 55 Clear 4mm'


def test_quote_page_can_switch_a_paired_glass(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/quotes').get_data(as_text=True)
    assert 'const TEMPER_SWITCH = ' in page
    assert 'LoE Q-270 4mm' in page
    assert 'Solarban60 VT 4mm' in page
    assert 'function alignSelectPair' in page
    assert 'refreshSizeLite' in page
    assert 'onPanelTemper' in page
