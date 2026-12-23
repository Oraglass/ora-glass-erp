"""Record payment lists each company once, including Ora Glass Canada."""

import quickbooks
from storage import load_customers, load_invoices, load_payments, save_customers, save_invoices
from tests.conftest import login, write_user


def _admin(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302


def _canada_pair():
    save_customers({
        'ora-glass-canada': {
            'id': 'ora-glass-canada',
            'name': 'Ora Glass (Canada) Inc',
            'books_entity': 'ca',
            'country': 'Canada',
            'status': 'active',
            'tier': 'T1',
            'credit_currency': 'usd',
        },
        'ora-glass-canada-2': {
            'id': 'ora-glass-canada-2',
            'name': 'Ora Glass Canada',
            'country': 'United States',
            'status': 'active',
            'tier': 'T2',
            'qbo_origin': True,
            'qbo_id': '88',
            'accounts_version': 1,
            'home_entity': 'us',
            'accounts': {
                'us': {
                    'entity': 'us', 'label': 'Ora Glass Inc', 'currency': 'usd',
                    'gst': False, 'credit_limit': 0, 'credit_currency': 'usd', 'qbo_id': '88',
                },
            },
        },
        'harbor': {
            'id': 'harbor',
            'name': 'Harbor Glass',
            'country': 'Canada',
            'status': 'active',
            'tier': 'T2',
        },
    })


def _invoice(invoice_id, customer_id, company, total=150):
    return {
        'id': invoice_id,
        'number': f'IC-{invoice_id}',
        'doc_type': 'invoice',
        'kind': 'intercompany',
        'issuer': 'us',
        'customer_id': customer_id,
        'company': company,
        'currency': 'usd',
        'total': total,
        'balance': total,
        'invoice_date': '2026-12-01',
        'due_date': '2026-12-31',
        'voided': False,
        'status': 'unpaid',
        'items': [{'name': 'Intercompany glass', 'pcs': 1, 'total': total}],
    }


def test_all_issuers_lists_ora_glass_canada_once(client):
    _admin(client)
    _canada_pair()
    save_invoices([
        _invoice(11, 'ora-glass-canada', 'Ora Glass (Canada) Inc'),
        _invoice(12, 'ora-glass-canada-2', 'Ora Glass Canada', total=40),
    ])
    rows = client.get('/api/order-customers').get_json()
    canada = [row for row in rows if 'ora glass' in row['name'].lower() and 'canada' in row['name'].lower()]
    assert len(canada) == 1
    assert canada[0]['id'] == 'ora-glass-canada'
    assert canada[0]['name'] == 'Ora Glass (Canada) Inc'
    assert canada[0]['accounts'] == ['us']
    assert canada[0]['intercompany'] is True
    assert [row['name'] for row in rows].count('Harbor Glass') == 1
    assert all(row['name'] != 'Ora Glass Inc' for row in rows)
    customers = load_customers()
    assert 'ora-glass-canada-2' not in customers
    assert customers['ora-glass-canada']['books_entity'] == 'ca'
    moved = {row['id']: row['customer_id'] for row in load_invoices()}
    assert moved == {11: 'ora-glass-canada', 12: 'ora-glass-canada'}


def test_issuer_filter_keeps_the_canada_company_on_ora_glass_inc(client):
    _admin(client)
    _canada_pair()
    rows = client.get('/api/order-customers').get_json()
    canada = next(row for row in rows if row['id'] == 'ora-glass-canada')
    assert 'us' in canada['accounts']
    assert 'ca' not in canada['accounts']
    page = client.get('/financial/payments').get_data(as_text=True)
    assert 'id="pay-customer"' in page
    assert 'All issuers' in page
    overview = client.get('/financial').get_data(as_text=True)
    assert 'id="fin-customer"' in overview
    invoices = client.get('/invoices').get_data(as_text=True)
    assert 'id="filter-invoice-customer"' in invoices


def test_payment_against_the_joined_canada_invoices(client):
    _admin(client)
    _canada_pair()
    save_invoices([
        _invoice(11, 'ora-glass-canada', 'Ora Glass (Canada) Inc', total=150),
        _invoice(12, 'ora-glass-canada-2', 'Ora Glass Canada', total=40),
    ])
    choices = client.get('/api/order-customers').get_json()
    customer_id = next(row['id'] for row in choices if row['name'] == 'Ora Glass (Canada) Inc')
    open_rows = client.get(
        f'/api/invoices?customer_id={customer_id}&currency=usd&balance=open&type=invoice'
    ).get_json()
    assert sorted(row['id'] for row in open_rows) == [11, 12]
    paid = client.post('/api/payments', json={
        'customer_id': customer_id,
        'date': '2026-12-15',
        'amount': 190,
        'currency': 'usd',
        'method': 'wire',
        'invoice_ids': [11, 12],
    })
    assert paid.status_code == 200, paid.get_json()
    body = paid.get_json()
    assert body['customer_id'] == 'ora-glass-canada'
    assert body['issuer'] == 'us'
    assert body['amount'] == 190
    stored = load_payments()
    assert len(stored) == 1
    assert stored[0]['customer_id'] == 'ora-glass-canada'
    balances = {row['id']: row['balance'] for row in client.get(
        f'/api/invoices?customer_id={customer_id}&type=invoice'
    ).get_json()}
    assert balances[11] == 0
    assert balances[12] == 0


def test_same_name_customers_keep_both_issuer_accounts(client):
    _admin(client)
    save_customers({
        'harbor': {
            'id': 'harbor',
            'name': 'Harbor Glass',
            'country': 'Canada',
            'status': 'active',
            'tier': 'T2',
            'accounts_version': 1,
            'home_entity': 'ca',
            'accounts': {
                'ca': {
                    'entity': 'ca', 'label': 'Ora Glass (Canada) Inc', 'currency': 'cad',
                    'gst': True, 'credit_limit': 0, 'credit_currency': 'cad', 'qbo_id': '',
                },
            },
        },
        'harbor-2': {
            'id': 'harbor-2',
            'name': 'Harbor Glass.',
            'country': 'United States',
            'status': 'active',
            'tier': 'T2',
            'accounts_version': 1,
            'home_entity': 'us',
            'accounts': {
                'us': {
                    'entity': 'us', 'label': 'Ora Glass Inc', 'currency': 'usd',
                    'gst': False, 'credit_limit': 0, 'credit_currency': 'usd', 'qbo_id': '19',
                },
            },
        },
    })
    save_invoices([{
        'id': 3, 'number': 'US-3', 'doc_type': 'invoice', 'kind': 'customer', 'issuer': 'us',
        'customer_id': 'harbor-2', 'company': 'Harbor Glass.', 'currency': 'usd',
        'total': 25, 'balance': 25, 'invoice_date': '2026-12-02', 'voided': False, 'status': 'unpaid',
        'items': [{'name': 'Glass', 'pcs': 1, 'total': 25}],
    }])
    rows = client.get('/api/order-customers').get_json()
    harbor = [row for row in rows if row['name'].startswith('Harbor Glass')]
    assert len(harbor) == 1
    assert harbor[0]['id'] == 'harbor'
    assert set(harbor[0]['accounts']) == {'us', 'ca'}
    assert 'harbor-2' not in load_customers()
    assert load_invoices()[0]['customer_id'] == 'harbor'
    us_rows = [row for row in rows if 'us' in row['accounts']]
    assert [row['id'] for row in us_rows] == ['harbor']


def test_quickbooks_canada_customer_links_to_the_books_record(client):
    _admin(client)
    save_customers({
        'ora-glass-canada': {
            'id': 'ora-glass-canada',
            'name': 'Ora Glass (Canada) Inc',
            'books_entity': 'ca',
            'country': 'Canada',
            'status': 'active',
            'tier': 'T1',
        },
    })
    with quickbooks.connection_scope('us'):
        quickbooks._ingest_customer_change({
            'Id': '88',
            'SyncToken': '1',
            'DisplayName': 'Ora Glass Canada',
            'CurrencyRef': {'value': 'USD'},
        })
    customers = load_customers()
    assert list(customers) == ['ora-glass-canada']
    assert customers['ora-glass-canada']['books_entity'] == 'ca'
    assert customers['ora-glass-canada']['name'] == 'Ora Glass (Canada) Inc'
    link = None
    with quickbooks.connection_scope('us'):
        link = quickbooks.find_link('customer', erp_id='ora-glass-canada')
    assert link['qbo_id'] == '88'
    rows = client.get('/api/order-customers').get_json()
    canada = [row for row in rows if 'canada' in row['name'].lower()]
    assert [row['name'] for row in canada] == ['Ora Glass (Canada) Inc']
    assert canada[0]['intercompany'] is True


def test_canada_books_customer_reuses_an_imported_ora_glass_canada(client):
    _admin(client)
    save_customers({
        'ora-glass-canada-inc': {
            'id': 'ora-glass-canada-inc',
            'name': 'Ora Glass Canada',
            'country': 'United States',
            'status': 'active',
            'tier': 'T2',
            'qbo_origin': True,
        },
    })
    import app as app_module
    customer_id = app_module._canada_books_customer()
    assert customer_id == 'ora-glass-canada-inc'
    customers = load_customers()
    assert list(customers) == ['ora-glass-canada-inc']
    assert customers[customer_id]['books_entity'] == 'ca'
    assert customers[customer_id]['name'] == 'Ora Glass (Canada) Inc'
