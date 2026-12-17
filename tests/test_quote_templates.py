"""Saved import templates stay on the company they were saved for.

A glass name written on a group header applies to the sized rows under it.
"""

from order_import import parse_table_rows
from tests.conftest import login, write_user
from tests.test_order_import import FIXTURES, _file, _upload


ORWELL_GLASS = '6mm Clear Tempered / 272 Low E #2 / 1/2" WE Argon / 6mm Clear Tempered'


def _orwell_rows():
    return [
        ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H'],
        ['Project Name - HHS Orwell', '', '', '', '', '', '', ''],
        [ORWELL_GLASS, '', '', '', '', '', '', ''],
        ['', 'W35/1', '2', '43', '25 1/2', '', '', ''],
        ['', 'W35/2', '1', '20', '30', '', '', ''],
        ['4mm Clear', '', '', '', '', '', '', ''],
        ['', 'L1', '4', '10', '12', '', '', ''],
    ]


def _orwell_template():
    return {
        'header_row': 1,
        'unit': 'in',
        'columns': {
            'width': 'D', 'height': 'E', 'qty': 'C', 'glass': 'H', 'spacer': '', 'mark': 'B',
        },
    }


def test_a_group_header_glass_name_fills_the_sized_rows_under_it():
    parsed = parse_table_rows(_orwell_rows(), _orwell_template())
    lines = parsed['lines']
    assert [line['mark'] for line in lines] == ['W35/1', 'W35/2', 'L1']
    assert lines[0]['width'] == 43
    assert lines[0]['height'] == 25.5
    assert lines[0]['qty'] == 2
    assert lines[0]['glass_name'] == ORWELL_GLASS
    assert lines[0]['errors'] == []
    assert lines[1]['glass_name'] == ORWELL_GLASS
    assert lines[2]['glass_name'] == '4mm Clear'
    assert lines[2]['errors'] == []
    assert parsed['looks_wrong'] is False
    assert 'Project Name' not in ' '.join(line['glass_name'] for line in lines)


def test_a_heading_with_no_real_size_is_not_an_unmatched_glass_line():
    rows = _orwell_rows()
    rows.insert(3, ['Unit Price Actual Block', '', '', '', '', '', '', ''])
    rows.insert(4, ['', '', '1', 'Unit', 'Price', '', '', 'Unit Price Actual Block'])
    parsed = parse_table_rows(rows, _orwell_template())
    lines = parsed['lines']
    assert [line['mark'] for line in lines] == ['W35/1', 'W35/2', 'L1']
    assert lines[0]['glass_name'] == ORWELL_GLASS
    assert lines[1]['glass_name'] == ORWELL_GLASS
    assert lines[2]['glass_name'] == '4mm Clear'
    assert all(line['width'] and line['height'] for line in lines)
    assert 'Unit Price Actual Block' not in ' '.join(line['glass_name'] for line in lines)


def test_a_sized_row_without_a_group_header_still_needs_a_glass_name():
    parsed = parse_table_rows(
        [
            ['Floor', 'Width', 'Height', 'Qty', 'Glass'],
            ['W1', '24', '36', '1', ''],
        ],
        {
            'header_row': 1,
            'unit': 'in',
            'columns': {'width': 'Width', 'height': 'Height', 'qty': 'Qty', 'glass': 'Glass', 'mark': 'Floor'},
        },
    )
    assert parsed['lines'][0]['errors'] == ['Glass name is missing.']


def test_saved_templates_list_the_company_and_a_placeholder_sheet_is_blank(client):
    write_user('admin@oraglass.us', 'admin', customer_id='open-windows', customer_name='Open Windows Inc')
    write_user(
        'pat@aurora.example', 'customer', customer_id='aurora',
        customer_name='Aurora Glazing Solutions Ltd', customer_subrole='management',
    )
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/quotes')
    assert b'Saved templates' in page.data
    assert b'Templates belong to one company' in page.data
    saved = client.post('/api/order-templates', json={
        'customer_id': 'open-windows',
        'name': 'excel file temp',
        'kind': 'excel',
        'unit': 'auto',
        'sheet': 'first sheet if blank',
        'header_row': 1,
        'columns': {'width': 'D', 'height': 'E', 'qty': 'C', 'glass': 'H', 'spacer': '', 'mark': 'B'},
    })
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()['sheet'] == ''
    listed = client.get('/api/order-templates')
    assert listed.headers.get('Cache-Control') == 'no-store'
    body = listed.get_json()
    assert [row['name'] for row in body] == ['excel file temp']
    assert body[0]['customer_id'] == 'open-windows'
    client.post('/logout')

    assert login(client, 'pat@aurora.example').status_code == 302
    uploaded = _upload(client, 'HHS Orwell Bid Summary.XLS', _file('order_mm.xls'))
    assert uploaded.status_code == 200, uploaded.get_json()
    result = uploaded.get_json()
    assert result['status'] == 'needs_template'
    assert result['company'] == 'Aurora Glazing Solutions Ltd'
    assert client.get('/api/order-templates').get_json() == []
