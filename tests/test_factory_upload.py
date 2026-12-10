"""Admin upload of the factory .xls product list."""

import io

import xlwt
from openpyxl import load_workbook

import production
from tests.conftest import login
from tests.test_production_orders import _company_users


def _xls(rows, header_code='Product Code'):
    book = xlwt.Workbook()
    sheet = book.add_sheet('派尔')
    headers = [
        '自序', header_code, 'Quick Query', 'Product Name', 'Product ID',
        'Product Abbreviation', 'Class Id', 'Class Name', 'DefaultPrice',
    ]
    for col, header in enumerate(headers):
        sheet.write(0, col, header)
    for row_index, row in enumerate(rows, start=1):
        for col, value in enumerate(row):
            sheet.write(row_index, col, value)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_parser_keeps_trailing_spaces_and_normalizes_headers_only():
    payload = _xls([
        [1, 'T6Planitherm+12SuperSpacer with Argon(Polysulfide)+T6Clear Glass', '6+6',
         '24 - 6mmPlanitherm Tempered +12mmSuperSpacer with Argon(Polysulfide)+6mmClear Glass Tempered ',
         900, '', '0503', 'Tempered IGU', 0],
    ], header_code='Product Code\r\n ')
    path = '/tmp/factory-sample.xls'
    open(path, 'wb').write(payload)
    rows = production.parse_factory_xls(path)
    assert len(rows) == 1
    assert rows[0]['id'] == '900'
    assert rows[0]['name'].endswith('Tempered ')
    assert rows[0]['name'] == (
        '24 - 6mmPlanitherm Tempered +12mmSuperSpacer with Argon(Polysulfide)+6mmClear Glass Tempered '
    )
    assert rows[0]['code'].startswith('T6Planitherm')
    assert rows[0]['class'] == 'Tempered IGU'


def test_admin_upload_previews_then_updates_the_export(client):
    _company_users(client)
    assert login(client, 'staff@oraglass.us').status_code == 302
    staff = client.get('/production-settings')
    assert b'Factory product list' not in staff.data
    blocked = client.get('/production-settings?tab=factory')
    assert blocked.status_code == 302
    client.post('/logout')

    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/production-settings')
    assert b'Factory product list' in page.data
    opened = client.get('/production-settings?tab=factory')
    assert opened.status_code == 200
    assert b'id="factory-upload"' in opened.data

    name = '24 - 6mmPlanitherm Tempered +12mmSuperSpacer with Argon(Polysulfide)+6mmClear Glass Tempered '
    payload = _xls([
        [1, 'T6Planitherm+12SuperSpacer with Argon(Polysulfide)+T6Clear Glass', '6+6',
         name, 900, 'PI', '0503', 'Tempered IGU', 0],
    ])
    preview = client.post('/production-settings?tab=factory', data={
        'action': 'factory_upload',
        'tab': 'factory',
        'factory_list': (io.BytesIO(payload), 'tempered.xls'),
    })
    assert preview.status_code == 200, preview.data[:400]
    assert b'id="factory-review"' in preview.data
    assert b'900' in preview.data
    assert name.encode() in preview.data
    saved = client.post('/production-settings?tab=factory', data={
        'action': 'factory_confirm',
        'tab': 'factory',
        'pending': preview.data.split(b'name="pending" value="')[1].split(b'"')[0].decode(),
    })
    assert saved.status_code == 302
    assert production.factory_export_name('900') == name
    stamp = production.factory_imports()['Tempered IGU']
    assert stamp['user'] == 'admin@oraglass.us'
    assert stamp['at']

    spec = {
        'glass1': 'Planitherm 6mm', 'temper1': 'yes',
        'spacer1': 'Superspacer 12mm / sqf', 'sealant1': 'Polysulfide',
        'glass2': 'Clear Glass 6mm', 'temper2': 'yes',
        'width': 24, 'height': 36, 'unit': 'in',
    }
    identity = production.excel_identity({'name': 'new', 'spec': spec})
    assert identity['product_id'] == '900'
    assert identity['product_name'] == name
    book = load_workbook(io.BytesIO(production.workbook_bytes([{'name': 'new', 'spec': spec, 'pcs': 1}])))
    assert 'New products' not in book.sheetnames

    again = client.post('/production-settings?tab=factory', data={
        'action': 'factory_upload',
        'tab': 'factory',
        'factory_list': (io.BytesIO(payload), 'tempered.xls'),
    })
    assert b'0 new, 0 names changed' in again.data
