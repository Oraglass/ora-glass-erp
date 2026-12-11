"""One bad order or invoice must not take down the open shipments page."""

from quickbooks import US_REALM
from storage import save_customers, save_invoices, save_orders, save_payments
from tests.conftest import login, write_user


def _books(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    save_customers({
        'open-windows': {
            'id': 'open-windows',
            'name': 'Open Windows Inc',
            'country': 'Canada',
            'accounts_version': 1,
            'home_entity': 'ca',
            'credit_currency': 'cad',
            'credit_limit': 0,
            'tier': 'T2',
            'status': 'active',
            'accounts': {
                'ca': {
                    'entity': 'ca',
                    'label': 'Ora Glass (Canada) Inc',
                    'currency': 'cad',
                    'gst': True,
                    'credit_limit': 0,
                    'credit_currency': 'cad',
                    'qbo_id': '',
                },
                'us': {
                    'entity': 'us',
                    'label': 'Ora Glass Inc',
                    'currency': 'usd',
                    'gst': False,
                    'credit_limit': 0,
                    'credit_currency': 'usd',
                    'qbo_id': '',
                },
            },
        },
    })
    save_invoices([
        None,
        {
            'id': 1020,
            'number': '1020',
            'qbo_doc_number': '1020',
            'doc_type': 'invoice',
            'kind': 'customer',
            'issuer': 'ca',
            'source': 'quickbooks',
            'qbo_origin': True,
            'qbo_id': '1020',
            'qbo_realm_id': US_REALM,
            'customer_id': 'open-windows',
            'company': 'Open Windows Inc',
            'currency': 'usd',
            'total': 100,
            'invoice_date': '2026-11-01',
            'voided': False,
            'items': [],
        },
        {
            'id': 77,
            'number': 'IC-1',
            'doc_type': 'invoice',
            'kind': 'intercompany',
            'issuer': 'us',
            'customer_id': 'open-windows',
            'currency': 'usd',
            'total': 40,
            'invoice_date': '2026-11-02',
            'voided': False,
            'order_id': 2,
            'items': [{'name': 'Glass', 'pcs': 1, 'serial': 1}],
        },
    ])
    save_payments([None, {
        'id': 1,
        'customer_id': 'open-windows',
        'date': '2026-11-25',
        'amount': 10,
        'currency': 'usd',
        'issuer': 'us',
        'method': 'wire',
        'voided': False,
        'allocations': [],
    }])
    save_orders([
        None,
        {
            'id': 1,
            'company': 'Harbor Glass',
            'customer_id': 'harbor-glass',
            'project': 'Lobby',
            'status': 'sent',
            'currency': 'usd',
            'date': '2026-11-01',
            'items': [{
                'name': '4mm Clear',
                'pcs': 3,
                'price_pc': 10,
                'price_sqf': 4,
                'spec': {
                    'glass1': 'Clear Glass 4mm',
                    'temper1': 'n/a',
                    'width': 24,
                    'height': 36,
                    'unit': 'in',
                },
            }],
        },
        {
            'id': 2,
            'legacy': True,
            'company': 'Open Windows Inc',
            'customer_id': 'open-windows',
            'project': 'Dawn Searle',
            'status': 'made',
            'currency': 'usd',
            'date': '2026-11-23',
            'items': [],
            'packing_lists': [{
                'current': True,
                'lines': [{
                    'serial': 1,
                    'qty': 2,
                    'floor': 'A',
                    'description': 'Glass',
                    'width_in': 24,
                    'height_in': 36,
                }],
            }],
        },
        {
            'id': 3,
            'company': 'Open Windows Inc',
            'customer_id': 'open-windows',
            'project': 'Bad size',
            'status': 'sent',
            'currency': 'usd',
            'date': '2026-11-02',
            'items': [{
                'name': 'Odd size',
                'pcs': 1,
                'spec': {'glass1': 'Clear Glass 4mm', 'width': 'see drawing', 'height': 36, 'unit': 'in'},
            }],
        },
    ])


def test_a_legacy_job_and_a_bad_size_do_not_blank_open_shipments(client):
    _books(client)
    opened = client.get('/api/shipments/open')
    assert opened.status_code == 200, opened.data
    rows = {row['id']: row for row in opened.get_json()}
    assert 1 in rows
    assert rows[1]['lines'][0]['width_in']
    assert rows[2]['company'] == 'Open Windows Inc'
    assert rows[2]['lines'][0]['serial'] == 1
    assert rows[2]['lines'][0]['size']
    assert 3 in rows
    page = client.get('/shipments')
    assert page.status_code == 200
    assert b'/api/shipments/open' in page.data


def test_books_pages_survive_two_accounts_and_a_blank_invoice_row(client):
    _books(client)
    invoices = client.get('/api/invoices')
    assert invoices.status_code == 200, invoices.data
    numbers = {row.get('number') for row in invoices.get_json()}
    assert '1020' in numbers
    assert 'IC-1' in numbers
    shown = next(row for row in invoices.get_json() if row.get('number') == '1020')
    assert shown['issuer'] == 'us'
    overview = client.get('/api/financial?customer_id=open-windows&issuer=us')
    assert overview.status_code == 200, overview.data
    body = overview.get_json()
    assert body['payments'][0]['amount'] == 10
    assert any(row['number'] == '1020' for row in body['invoices'])
    payments = client.get('/api/payments?customer_id=open-windows')
    assert payments.status_code == 200, payments.data
    credit = client.get('/api/credit?customer_id=open-windows')
    assert credit.status_code == 200, credit.data
    accounts = {row['entity'] for row in credit.get_json()['by_account']}
    assert 'us' in accounts and 'ca' in accounts
    assert client.get('/financial/payments').status_code == 200
    assert client.get('/').status_code in {200, 302}
    dashboard = client.get('/dashboard')
    assert dashboard.status_code == 200
    racks = client.get('/api/racks')
    assert racks.status_code == 200, racks.data
    from app import _invoice_documents
    docs = _invoice_documents({'id': 2}, 'intercompany')
    assert [row['number'] for row in docs] == ['IC-1']
