"""Annealed and temperable glass names stay paired on the quote form.

The pairs come from the priced catalog, not from a handwritten nickname list.
Quote temper choices follow each row's temperable and annealed flags.
"""

import json

from quoting import (
    TEMPER_PRICES,
    calculate_price_sqf,
    default_temper,
    temper_flags,
    temper_flags_map,
    temper_pairs,
    temper_switch_map,
)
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
    assert 'const TEMPER_FLAGS = ' in page
    assert 'LoE Q-270 4mm' in page
    assert 'Solarban60 VT 4mm' in page
    assert 'function alignSelectPair' in page
    assert 'function catalogTemperFlags' in page
    assert "name.includes('i89')" not in page
    assert 'refreshSizeLite' in page
    assert 'onPanelTemper' in page
    flags = json.loads(page.split('const TEMPER_FLAGS = ', 1)[1].split(';\nfunction twinChoice', 1)[0])
    for name in ('LoE i89 4mm', 'LoE i89 5mm', 'LoE i89 6mm'):
        assert flags[name] == {'temperable': True, 'annealed': True}
    assert flags['Solarban60 VT 4mm'] == {'temperable': True, 'annealed': False}
    assert flags['ClimaGuard 55 HT Clear 4mm'] == {'temperable': True, 'annealed': False}
    assert flags['ClimaGuard 55 Clear 4mm'] == {'temperable': False, 'annealed': True}


def test_loe_i89_can_be_quoted_tempered_and_annealed(client):
    import pricing_catalog
    from storage import load_tiers

    rows = _rows()
    flags = temper_flags_map(rows)
    options = pricing_catalog.calc_options()
    tiers = load_tiers()
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    for name, addon in (('LoE i89 4mm', TEMPER_PRICES['4mm']), ('LoE i89 5mm', TEMPER_PRICES['5mm']), ('LoE i89 6mm', TEMPER_PRICES['6mm'])):
        stored = next(item for item in rows if item['name'] == name)
        assert stored['temperable'] is True and stored['annealed'] is True
        assert flags[name] == {'temperable': True, 'annealed': True}
        assert temper_flags(name, rows) == (True, True)
        assert default_temper(name, rows) == 'n/a'
        annealed = calculate_price_sqf(
            {'glass1': name, 'temper1': 'n/a'}, 'T2', options['pricing'], tiers,
            temper_prices=options['temper_prices'],
        )
        tempered = calculate_price_sqf(
            {'glass1': name, 'temper1': 'yes'}, 'T2', options['pricing'], tiers,
            temper_prices=options['temper_prices'],
        )
        assert tempered == round(annealed + addon, 2)
        api_annealed = client.post('/api/calculate', json={'glass1': name, 'temper1': 'n/a', 'tier': 'T2'})
        api_tempered = client.post('/api/calculate', json={'glass1': name, 'temper1': 'yes', 'tier': 'T2'})
        assert api_annealed.status_code == 200, api_annealed.get_json()
        assert api_tempered.status_code == 200, api_tempered.get_json()
        assert api_tempered.get_json()['price_sqf'] == round(api_annealed.get_json()['price_sqf'] + addon, 2)


def test_ht_and_vt_only_rows_still_default_to_tempered():
    rows = _rows()
    for name in ('Solarban60 VT 4mm', 'Solarban60 VT 6mm', 'LoE Q-180 4mm', 'ClimaGuard 55 HT Clear 4mm'):
        stored = next(item for item in rows if item['name'] == name)
        assert stored['temperable'] is True and stored['annealed'] is False
        assert temper_flags(name, rows) == (True, False)
        assert default_temper(name, rows) == 'yes'
        assert default_temper(name) == 'yes'


def test_annealed_only_climaguard_still_switches_to_ht_partner():
    rows = _rows()
    switches = temper_switch_map(rows)
    annealed = switches['ClimaGuard 55 Clear 4mm']
    assert annealed['annealed'] == 'ClimaGuard 55 Clear 4mm'
    assert annealed['tempered'] == 'ClimaGuard 55 HT Clear 4mm'
    assert temper_flags('ClimaGuard 55 Clear 4mm', rows) == (False, True)
    assert default_temper('ClimaGuard 55 Clear 4mm', rows) == 'n/a'
    import pricing_catalog
    from storage import load_tiers
    options = pricing_catalog.calc_options()
    tiers = load_tiers()
    switched = calculate_price_sqf(
        {'glass1': 'ClimaGuard 55 Clear 4mm', 'temper1': 'yes'}, 'T2', options['pricing'], tiers,
        temper_prices=options['temper_prices'],
    )
    ht = calculate_price_sqf(
        {'glass1': 'ClimaGuard 55 HT Clear 4mm', 'temper1': 'yes'}, 'T2', options['pricing'], tiers,
        temper_prices=options['temper_prices'],
    )
    assert switched == ht


def test_missing_catalog_name_uses_heuristic_without_blocking_i89():
    assert temper_flags('Mystery Glass 6mm', []) == (False, True)
    assert default_temper('Clear Glass 6mm', []) == 'n/a'
    assert default_temper('Solarban60 VT 6mm', []) == 'yes'
    assert temper_flags('LoE i89 4mm', []) == (False, True)
    assert default_temper('LoE i89 4mm', []) == 'n/a'
