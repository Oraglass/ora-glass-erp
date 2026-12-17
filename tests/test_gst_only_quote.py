"""A customer's QuickBooks tax code decides GST, GST+PST, or no tax.

British Columbia with no PST number still charges GST only when the code is GST.
"""

from tax_numbers import regime_from_label, tax_breakdown
from tests.conftest import login, write_user
from tests.test_quote_export import pdf_text


def test_a_tax_code_name_picks_the_regime():
    assert regime_from_label('GST') == 'gst'
    assert regime_from_label('GST only') == 'gst'
    assert regime_from_label('GST+PST') == 'both'
    assert regime_from_label('GST/PST BC') == 'both'
    assert regime_from_label('Export') == 'exempt'
    assert regime_from_label('') == ''
    gst_only = tax_breakdown('BC', 100, regime='gst')
    assert [(row['name'], row['rate'], row['amount']) for row in gst_only] == [('GST', '5', 5.0)]
    both = tax_breakdown('BC', 100, pst_number='PST-10000', regime='both')
    assert [row['name'] for row in both] == ['GST', 'PST']
    assert tax_breakdown('BC', 100, regime='exempt') == []


def _company(customers, customer_id, name, **extra):
    customers[customer_id] = {
        'id': customer_id,
        'name': name,
        'country': 'Canada',
        'province': 'BC',
        'city': 'Langley',
        'pst_number': '',
        'qst_number': '',
        'tax_code_override': False,
        'credit_approved': True,
        'credit_limit': 100000,
        'credit_currency': 'cad',
        'tier': 'T2',
        'status': 'active',
    }
    customers[customer_id].update(extra)


def _quote(client, customer_id, project):
    saved = client.post('/api/quotes', json={
        'customer_id': customer_id,
        'currency': 'cad',
        'type': 'size',
        'tier': 'T2',
        'project': project,
        'ship_province': 'BC',
        'items': [{
            'name': 'Lite',
            'spec': {'glass1': 'Clear Glass 6mm', 'temper1': 'n/a', 'width': 24, 'height': 36, 'unit': 'in'},
            'sqf': 6, 'price_sqf': 10, 'price_pc': 60, 'pcs': 1, 'total': 100,
        }],
    })
    assert saved.status_code == 200, saved.get_json()
    quote_id = saved.get_json()['id']
    listed = client.get('/api/quotes').get_json()
    return quote_id, next(row for row in listed if row['id'] == quote_id)


def _invoice(client, customer_id, description):
    posted = client.post('/api/invoices', json={
        'customer_id': customer_id,
        'ship_province': 'BC',
        'lines': [{'description': description, 'qty': 1, 'unit_price': 100}],
    })
    assert posted.status_code == 200, posted.get_json()
    return posted.get_json()


def test_bc_without_a_pst_number_follows_the_qbo_tax_code(client):
    from storage import load_customers, save_customers
    write_user('admin@oraglass.us', 'admin')
    write_user(
        'pat@aurora.example', 'customer', customer_id='aurora',
        customer_name='Aurora Glazing Solutions Ltd', customer_subrole='management',
    )
    write_user(
        'lee@open.example', 'customer', customer_id='open-windows',
        customer_name='Open Windows Inc',
    )
    customers = load_customers()
    _company(customers, 'aurora', 'Aurora Glazing Solutions Ltd', qbo_tax_code='GST')
    _company(
        customers, 'open-windows', 'Open Windows Inc',
        country='United States', province='', us_state='WA', export_no_tax=True,
        qbo_tax_code='Export', credit_currency='usd',
    )
    save_customers(customers)
    assert login(client, 'admin@oraglass.us').status_code == 302

    page = client.get('/quotes').get_data(as_text=True)
    assert 'data-tax="gst"' in page
    assert 'Aurora Glazing Solutions Ltd' in page
    assert 'data-tax="exempt"' in page
    assert "if (regime === 'gst')" in page
    assert "if (regime === 'exempt') return [];" in page

    quote_id, gst_quote = _quote(client, 'aurora', 'GST only')
    assert [line['name'] for line in gst_quote['tax_lines']] == ['GST']
    assert gst_quote['tax_lines'][0]['rate'] == '5'
    assert gst_quote['tax_lines'][0]['amount'] == 5.0
    assert gst_quote['tax_label'].startswith('GST only')
    pdf = pdf_text(client.post('/api/export-quote', json={'id': quote_id}).data)
    assert b'GST 5%' in pdf
    assert b'PST 7%' not in pdf

    gst_bill = _invoice(client, 'aurora', 'GST only invoice')
    assert [line['name'] for line in gst_bill['tax_lines']] == ['GST']
    assert gst_bill['tax_lines'][0]['amount'] == 5.0
    assert gst_bill['qbo_tax_code'] == 'GST'
    assert 'PST' not in gst_bill['tax_label']

    customers = load_customers()
    customers['aurora']['qbo_tax_code'] = 'GST+PST'
    save_customers(customers)
    both_page = client.get('/quotes').get_data(as_text=True)
    assert 'data-tax="both"' in both_page
    _both_id, both_quote = _quote(client, 'aurora', 'GST and PST')
    assert [line['name'] for line in both_quote['tax_lines']] == ['GST', 'PST']
    assert [line['amount'] for line in both_quote['tax_lines']] == [5.0, 7.0]
    both_bill = _invoice(client, 'aurora', 'GST and PST invoice')
    assert [line['name'] for line in both_bill['tax_lines']] == ['GST', 'PST']
    assert both_bill['qbo_tax_code'] == 'GST+PST'

    customers = load_customers()
    customers['aurora']['qbo_tax_code'] = 'Export'
    save_customers(customers)
    export_page = client.get('/quotes').get_data(as_text=True)
    assert 'data-tax="exempt"' in export_page
    _export_id, export_quote = _quote(client, 'aurora', 'Export')
    assert export_quote['tax_lines'] == []
    assert export_quote['tax_total'] == 0
    export_bill = _invoice(client, 'aurora', 'Export invoice')
    assert export_bill['tax_lines'] == []
    assert export_bill['tax_total'] == 0
    assert export_bill['tax_label'] == 'Export'

    customers = load_customers()
    customers['aurora']['qbo_tax_code'] = ''
    save_customers(customers)
    _plain_id, plain_quote = _quote(client, 'aurora', 'Province default')
    assert [line['name'] for line in plain_quote['tax_lines']] == ['GST', 'PST']

    _windows_id, windows_quote = _quote(client, 'open-windows', 'Open Windows')
    assert not windows_quote.get('tax_lines')
