"""Canada open-invoice import finds Enerstar Windows Ltd, jobs, and sibling ERP records."""

import json
import urllib.parse

import customer_accounts
import quickbooks
from billing import invoice_balance
from storage import load_customers, load_invoices, load_payments, save_customers, save_invoices
from tests.conftest import login, write_user
from tests.test_quickbooks import _configure, _save_connection
from quickbooks import CANADA_REALM, US_REALM


def test_legal_suffixes_and_commas_are_the_same_company():
    assert customer_accounts.company_identity_key('Enerstar Windows') == 'enerstar windows'
    assert customer_accounts.company_identity_key('Enerstar Windows Ltd') == 'enerstar windows'
    assert customer_accounts.company_identity_key('Open Windows, Inc') == 'open windows'
    assert quickbooks.names_match('Enerstar Windows', 'Enerstar Windows Ltd')
    assert quickbooks.names_match('Open Windows Inc', 'Open Windows, Inc')
    assert not quickbooks.names_match('Ora Glass Inc', 'Ora Glass (Canada) Inc')
    assert not customer_accounts.is_us_books_name('Ora Glass (Canada) Inc')
    assert customer_accounts.is_canada_books_name('Ora Glass (Canada) Inc')


class CanadaBooksQBO:
    """Ora Glass (Canada) Inc with Enerstar Windows and Enerstar Windows Ltd."""

    def __init__(self):
        self.calls = []
        self.customers = {
            US_REALM: {
                '15': {
                    'Id': '15', 'SyncToken': '1', 'DisplayName': 'Other US Customer',
                    'CompanyName': 'Other US Customer', 'CurrencyRef': {'value': 'USD'},
                },
            },
            CANADA_REALM: {
                '15': {
                    'Id': '15', 'SyncToken': '1', 'DisplayName': 'Enerstar Windows',
                    'CompanyName': 'Enerstar Windows', 'FullyQualifiedName': 'Enerstar Windows',
                    'CurrencyRef': {'value': 'CAD'}, 'Active': True,
                },
                '22': {
                    'Id': '22', 'SyncToken': '1', 'DisplayName': 'Enerstar Windows Ltd',
                    'CompanyName': 'Enerstar Windows Ltd', 'FullyQualifiedName': 'Enerstar Windows Ltd',
                    'CurrencyRef': {'value': 'CAD'}, 'Active': True, 'Balance': 6957.92,
                },
                '23': {
                    'Id': '23', 'SyncToken': '1', 'DisplayName': 'Lobby Reno',
                    'FullyQualifiedName': 'Enerstar Windows Ltd:Lobby Reno',
                    'ParentRef': {'value': '22', 'name': 'Enerstar Windows Ltd'},
                    'Job': True, 'CurrencyRef': {'value': 'CAD'}, 'Active': True,
                },
            },
        }
        self.invoices = {
            US_REALM: [],
            CANADA_REALM: [
                {
                    'Id': '901', 'SyncToken': '0', 'DocNumber': '1499',
                    'CustomerRef': {'value': '22', 'name': 'Enerstar Windows Ltd'},
                    'TotalAmt': 6957.92, 'Balance': 6957.92,
                    'CurrencyRef': {'value': 'CAD'}, 'TxnDate': '2026-10-21', 'DueDate': '2026-11-20',
                    'Line': [{'Description': 'IGU', 'Amount': 6957.92}],
                },
                {
                    'Id': '902', 'SyncToken': '0', 'DocNumber': '1501',
                    'CustomerRef': {'value': '23', 'name': 'Enerstar Windows Ltd:Lobby Reno'},
                    'TotalAmt': 120.00, 'Balance': 120.00,
                    'CurrencyRef': {'value': 'CAD'}, 'TxnDate': '2026-11-02', 'DueDate': '2026-12-02',
                    'Line': [{'Description': 'Lobby glass', 'Amount': 120.00}],
                },
                {
                    'Id': '800', 'SyncToken': '0', 'DocNumber': '1400',
                    'CustomerRef': {'value': '15', 'name': 'Enerstar Windows'},
                    'TotalAmt': 50.00, 'Balance': 0,
                    'CurrencyRef': {'value': 'CAD'}, 'TxnDate': '2026-01-02', 'DueDate': '2026-02-02',
                    'Line': [{'Description': 'Paid glass', 'Amount': 50.00}],
                },
            ],
        }

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, body))
        parsed = urllib.parse.urlparse(url)
        parts = [part for part in parsed.path.split('/') if part]
        realm = parts[parts.index('company') + 1] if 'company' in parts else ''
        if method != 'GET':
            return 500, {}, b'{"Fault":{"Error":[{"Message":"writes are not allowed"}]}}'
        if parsed.path.rstrip('/').endswith('/query'):
            statement = urllib.parse.parse_qs(parsed.query).get('query', [''])[0]
            if 'from Customer' in statement:
                rows = list(self.customers.get(realm, {}).values())
                if "Id = '" in statement:
                    wanted = statement.split("Id = '", 1)[1].split("'", 1)[0]
                    rows = [row for row in rows if str(row.get('Id')) == wanted]
                payload = {'Customer': rows}
            elif 'from Invoice' in statement:
                rows = list(self.invoices.get(realm, []))
                if "CustomerRef = '" in statement:
                    wanted = statement.split("CustomerRef = '", 1)[1].split("'", 1)[0]
                    rows = [
                        row for row in rows
                        if str((row.get('CustomerRef') or {}).get('value') or '') == wanted
                    ]
                payload = {'Invoice': rows}
            else:
                payload = {}
            return 200, {}, json.dumps({'QueryResponse': payload}).encode()
        if '/customer/' in parsed.path:
            row = self.customers.get(realm, {}).get(parts[-1])
            if not row:
                return 404, {}, b'{}'
            return 200, {}, json.dumps({'Customer': row}).encode()
        return 404, {}, b'{}'


def _enerstar_admin(client):
    write_user('admin@oraglass.us', 'admin')
    write_user(
        'ap@enerstar.example', 'customer', customer_id='enerstar-windows',
        customer_name='Enerstar Windows',
    )
    customers = load_customers()
    customers['enerstar-windows'].update({
        'country': 'Canada', 'credit_currency': 'cad',
        'credit_limit': 10000, 'credit_approved': True,
    })
    customers['ora-glass-canada'] = {
        'id': 'ora-glass-canada', 'name': 'Ora Glass (Canada) Inc', 'books_entity': 'ca',
        'country': 'Canada', 'status': 'active', 'tier': 'T1',
    }
    customers['ora-glass-inc'] = {
        'id': 'ora-glass-inc', 'name': 'Ora Glass Inc', 'country': 'United States',
        'status': 'active', 'tier': 'T2', 'qbo_origin': True,
    }
    save_customers(customers)
    assert login(client, 'admin@oraglass.us').status_code == 302


def test_import_finds_ltd_customer_and_job_invoices_when_linked_to_short_name(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar_admin(client)
    fake = CanadaBooksQBO()
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('us', US_REALM, 'Ora Glass Inc')
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        quickbooks.save_links([{
            'kind': 'customer', 'connection': 'ca', 'erp_id': 'enerstar-windows',
            'qbo_id': '15', 'sync_token': '0', 'origin': 'qbo', 'realm_id': CANADA_REALM,
        }])
        imported = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows', 'issuer': 'ca',
        })
        assert imported.status_code == 200, imported.get_json()
        result = imported.get_json()
        assert result['invoices'] == 2
        assert 'Enerstar Windows Ltd' in result['message']
        assert 'id 22' in result['message']
        assert 'Ora Glass (Canada) Inc' in result['message']
        assert 'Nothing was sent to QuickBooks.' in result['message']
        stored = {row['number']: row for row in load_invoices() if row.get('customer_id') == 'enerstar-windows'}
        assert set(stored) == {'1499', '1501'}
        assert stored['1499']['issuer'] == 'ca'
        assert stored['1499']['currency'] == 'cad'
        assert stored['1499']['qbo_realm_id'] == CANADA_REALM
        assert invoice_balance(stored['1499'], load_payments()) == 6957.92
        assert invoice_balance(stored['1501'], load_payments()) == 120.00
        assert all(method == 'GET' for method, _url, _body in fake.calls)
        assert any(CANADA_REALM in url for _method, url, _body in fake.calls)
        assert not any(US_REALM in url and 'Invoice' in url for _method, url, _body in fake.calls)
        overview = client.get('/api/financial?customer_id=enerstar-windows&issuer=ca').get_json()
        accounts = {row['entity']: row for row in overview['credit']['by_account']}
        assert accounts['ca']['open_receivables'] == 7077.92
        assert [row['number'] for row in overview['invoices']] == ['1501', '1499']
    finally:
        quickbooks.TRANSPORT = None


def test_zero_open_import_names_the_quickbooks_customer_that_was_queried(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar_admin(client)
    fake = CanadaBooksQBO()
    fake.customers[CANADA_REALM].pop('22')
    fake.customers[CANADA_REALM].pop('23')
    fake.invoices[CANADA_REALM] = [
        row for row in fake.invoices[CANADA_REALM] if row['CustomerRef']['value'] == '15'
    ]
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('us', US_REALM, 'Ora Glass Inc')
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        quickbooks.save_links([{
            'kind': 'customer', 'connection': 'ca', 'erp_id': 'enerstar-windows',
            'qbo_id': '15', 'sync_token': '0', 'origin': 'qbo', 'realm_id': CANADA_REALM,
        }])
        imported = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows', 'issuer': 'ca',
        })
        assert imported.status_code == 200, imported.get_json()
        message = imported.get_json()['message']
        assert imported.get_json()['invoices'] == 0
        assert 'Enerstar Windows (id 15)' in message
        assert '1 invoice' in message
        assert '0 open' in message
        assert '1 paid' in message
        assert load_invoices() == []
        assert all(method == 'GET' for method, _url, _body in fake.calls)
    finally:
        quickbooks.TRANSPORT = None


def test_ltd_duplicate_erp_customer_is_joined_onto_enerstar_windows(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar_admin(client)
    customers = load_customers()
    customers['enerstar-windows-ltd'] = {
        'id': 'enerstar-windows-ltd',
        'name': 'Enerstar Windows Ltd',
        'country': 'Canada',
        'status': 'active',
        'tier': 'T2',
        'qbo_origin': True,
    }
    save_customers(customers)
    save_invoices([{
        'id': 44, 'number': '1499', 'doc_type': 'invoice', 'kind': 'customer', 'issuer': 'ca',
        'customer_id': 'enerstar-windows-ltd', 'company': 'Enerstar Windows Ltd', 'currency': 'cad',
        'total': 6957.92, 'balance': 6957.92, 'invoice_date': '2026-10-21', 'due_date': '2026-11-20',
        'voided': False, 'status': 'unpaid', 'imported': True, 'source': 'quickbooks',
        'qbo_origin': True, 'qbo_id': '901', 'qbo_realm_id': CANADA_REALM,
        'items': [{'name': 'IGU', 'pcs': 1, 'total': 6957.92}],
    }])
    rows = client.get('/api/order-customers').get_json()
    names = [row['name'] for row in rows]
    assert names.count('Enerstar Windows') + names.count('Enerstar Windows Ltd') == 1
    assert 'enerstar-windows-ltd' not in load_customers()
    overview = client.get('/api/financial?customer_id=enerstar-windows&issuer=ca').get_json()
    assert [row['number'] for row in overview['invoices']] == ['1499']
    accounts = {row['entity']: row for row in overview['credit']['by_account']}
    assert accounts['ca']['open_receivables'] == 6957.92
    assert all(row['name'] != 'Ora Glass Inc' for row in rows)
    canada = [row for row in rows if row.get('intercompany')]
    assert [row['name'] for row in canada] == ['Ora Glass (Canada) Inc']


def test_cdc_links_enerstar_windows_ltd_to_the_existing_erp_company(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar_admin(client)
    fake = CanadaBooksQBO()
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        with quickbooks.connection_scope('ca'):
            quickbooks._ingest_customer_change(fake.customers[CANADA_REALM]['22'])
        customers = load_customers()
        assert 'enerstar-windows-ltd' not in customers
        assert customers['enerstar-windows']['name'] == 'Enerstar Windows'
        with quickbooks.connection_scope('ca'):
            link = quickbooks.find_link('customer', erp_id='enerstar-windows')
        assert link['qbo_id'] == '22'
        with quickbooks.connection_scope('ca'):
            assert quickbooks._ingest_invoice(fake.invoices[CANADA_REALM][0]) is True
        stored = load_invoices()
        assert len(stored) == 1
        assert stored[0]['customer_id'] == 'enerstar-windows'
        assert stored[0]['number'] == '1499'
        assert stored[0]['issuer'] == 'ca'
    finally:
        quickbooks.TRANSPORT = None


def test_cdc_job_invoice_lands_on_the_linked_parent_customer(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar_admin(client)
    fake = CanadaBooksQBO()
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        with quickbooks.connection_scope('ca'):
            quickbooks.upsert_link(
                'customer', 'enerstar-windows', '22', '1', 'qbo', realm_id=CANADA_REALM,
            )
            quickbooks._ingest_customer_change(fake.customers[CANADA_REALM]['23'])
            assert 'lobby-reno' not in load_customers()
            assert quickbooks._ingest_invoice(fake.invoices[CANADA_REALM][1]) is True
        stored = load_invoices()
        assert len(stored) == 1
        assert stored[0]['number'] == '1501'
        assert stored[0]['customer_id'] == 'enerstar-windows'
        assert stored[0]['issuer'] == 'ca'
        assert all(method == 'GET' for method, _url, _body in fake.calls)
    finally:
        quickbooks.TRANSPORT = None
