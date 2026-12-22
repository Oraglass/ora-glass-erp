"""Open QuickBooks invoices are copied in. The import never writes to QuickBooks."""

import json
import urllib.parse

import quickbooks
from datetime import datetime
from zoneinfo import ZoneInfo

from billing import invoice_balance, money
from quickbooks import CANADA_REALM, US_REALM
from storage import (
    append_invoice, load_customers, load_invoices, load_payments, load_users, save_customers, save_users,
)
from tests.conftest import login, write_user
from tests.test_quickbooks import _configure, _save_connection


class OpenInvoiceQBO:
    def __init__(self):
        self.calls = []
        self.customers = {
            US_REALM: {
                '2': {
                    'Id': '2', 'SyncToken': '1',
                    'DisplayName': 'Open Windows Inc',
                    'CompanyName': 'Open Windows Inc',
                    'CurrencyRef': {'value': 'USD'},
                },
            },
        }
        self.invoices = {
            US_REALM: [
                _invoice('501', '5001', 500000, 500000, '2026-03-01', '2026-03-31'),
                _invoice('502', '5002', 4000, 1000, '2026-04-02', '2026-05-02'),
                _invoice('503', '5003', 200, 0, '2026-01-01', '2026-01-31'),
                _invoice('504', '5004', 50, 50, '2026-02-01', '2026-03-01'),
                _invoice('77', '5005', 80, 80, '2026-02-02', '2026-03-02'),
            ],
            CANADA_REALM: [
                _invoice('9', 'CA-9', 2635.02, 2635.02, '2026-05-01', '2026-06-01', 'CAD'),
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
                row = self.customers.get(realm, {}).get('2') if "Id = '2'" in statement else None
                payload = {'Customer': [row] if row else []}
            elif 'from Invoice' in statement:
                payload = {'Invoice': self.invoices.get(realm, [])}
            else:
                payload = {}
            return 200, {}, json.dumps({'QueryResponse': payload}).encode()
        if '/customer/' in parsed.path:
            row = self.customers.get(realm, {}).get(parts[-1])
            if not row:
                return 404, {}, b'{}'
            return 200, {}, json.dumps({'Customer': row}).encode()
        return 404, {}, b'{}'


def _invoice(qbo_id, number, total, balance, day, due, currency='USD'):
    return {
        'Id': qbo_id,
        'SyncToken': '0',
        'DocNumber': number,
        'CustomerRef': {'value': '2'},
        'TotalAmt': total,
        'Balance': balance,
        'CurrencyRef': {'value': currency},
        'TxnDate': day,
        'DueDate': due,
        'Line': [{'Description': 'IGU', 'Amount': total}],
    }


def _open_windows(limit=12345):
    write_user('admin@oraglass.us', 'admin')
    write_user(
        'ap@openwindows.example', 'customer', customer_id='open-windows',
        customer_name='Open Windows Inc',
    )
    customers = load_customers()
    customers['open-windows'].update({
        'credit_limit': limit,
        'credit_currency': 'cad',
        'credit_approved': True,
        'country': 'Canada',
    })
    save_customers(customers)


def test_open_invoice_import_copies_balances_and_does_not_write_to_quickbooks(client, monkeypatch):
    _configure(monkeypatch)
    _open_windows()
    assert login(client, 'admin@oraglass.us').status_code == 302
    settings = client.get('/settings/quickbooks')
    assert b'Import open invoices from QuickBooks' in settings.data
    kept = append_invoice({
        'number': '5004', 'doc_type': 'invoice', 'kind': 'customer', 'issuer': 'us',
        'customer_id': 'open-windows', 'company': 'Open Windows Inc', 'currency': 'usd',
        'total': 50, 'balance': 0, 'opening_applied': 50, 'invoice_date': '2026-02-01',
        'voided': False, 'items': [{'name': 'Glass', 'pcs': 1, 'total': 50}],
    })
    linked_local = append_invoice({
        'number': 'OLD-77', 'doc_type': 'invoice', 'kind': 'customer', 'issuer': 'us',
        'customer_id': 'open-windows', 'company': 'Open Windows Inc', 'currency': 'usd',
        'total': 80, 'balance': 80, 'qbo_id': '77', 'invoice_date': '2026-02-02',
        'voided': False, 'items': [{'name': 'Glass', 'pcs': 1, 'total': 80}],
    })
    fake = OpenInvoiceQBO()
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('us', US_REALM, 'Ora Glass Inc')
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        with quickbooks.connection_scope('us'):
            quickbooks.upsert_link('invoice', linked_local['id'], '77', '0', 'qbo', realm_id=US_REALM)
        linked = client.post('/api/quickbooks/link-customer', json={
            'connection': 'us', 'qbo_id': '2', 'customer_id': 'open-windows',
        })
        assert linked.status_code == 200, linked.get_json()
        before = len(fake.calls)
        imported = client.post('/api/financial/import-open-invoices', json={'customer_id': 'open-windows'})
        assert imported.status_code == 200, imported.get_json()
        result = imported.get_json()
        assert result['invoices'] == 2
        assert result['skipped'] == 2
        fresh_calls = fake.calls[before:]
        assert fresh_calls
        assert all(method == 'GET' for method, _url, _body in fresh_calls)
        assert all(CANADA_REALM not in url for _method, url, _body in fresh_calls)
        assert all(US_REALM in url for _method, url, _body in fresh_calls)
        assert not any(urllib.parse.urlparse(url).path.rstrip('/').endswith('/invoice') for _method, url, _body in fresh_calls)
        stored = [row for row in load_invoices() if row.get('customer_id') == 'open-windows']
        by_number = {row.get('number'): row for row in stored}
        assert set(by_number) == {'5004', 'OLD-77', '5001', '5002'}
        assert by_number['5004']['id'] == kept['id']
        opened = by_number['5001']
        assert opened['qbo_id'] == '501'
        assert opened['invoice_date'] == '2026-03-01'
        assert opened['due_date'] == '2026-03-31'
        assert opened['total'] == 500000
        assert opened['currency'] == 'usd'
        assert opened['imported'] is True
        assert opened['legacy'] is True
        assert opened['qbo_sync'] == 'synced'
        assert opened['qbo_origin'] is True
        assert invoice_balance(opened, load_payments()) == 500000
        partial = by_number['5002']
        assert partial['total'] == 4000
        assert invoice_balance(partial, load_payments()) == 1000
        assert partial['status'] == 'partial'
        customer = load_customers()['open-windows']
        assert customer['credit_limit'] == 12345
        credit = client.get('/api/credit?customer_id=open-windows').get_json()
        books = {row['currency']: row for row in credit['by_currency']}
        assert books['usd']['open_receivables'] == money(500000 + 1000 + 80)
        assert credit['credit_limit'] == 12345
        calls_after = len(fake.calls)
        assert quickbooks.push_document(opened) is None
        assert len(fake.calls) == calls_after
        again = client.post('/api/quickbooks/import/open-invoices', json={'connection': 'us', 'customer_id': 'open-windows'})
        assert again.status_code == 200, again.get_json()
        assert again.get_json()['result']['invoices'] == 0
        assert again.get_json()['result']['skipped'] == 2
        assert again.get_json()['result']['refreshed'] == 2
        assert len([row for row in load_invoices() if row.get('customer_id') == 'open-windows']) == 4
        client.post('/logout')
        write_user('lee@oraglass.us', 'employee')
        users = load_users()
        users['lee@oraglass.us']['modules'] = ['dashboard', 'financial']
        save_users(users)
        assert login(client, 'lee@oraglass.us').status_code == 302
        page = client.get('/financial')
        assert b'Import open invoices from QuickBooks' not in page.data
        refused = client.post('/api/financial/import-open-invoices', json={'customer_id': 'open-windows'})
        assert refused.status_code == 403
    finally:
        quickbooks.TRANSPORT = None


class WeeklyQBO:
    def __init__(self):
        self.calls = []
        self.customers = {
            US_REALM: {'2': {'Id': '2', 'SyncToken': '1', 'DisplayName': 'Open Windows Inc', 'CurrencyRef': {'value': 'USD'}}},
            CANADA_REALM: {'8': {'Id': '8', 'SyncToken': '1', 'DisplayName': 'Harbor Glass', 'CurrencyRef': {'value': 'CAD'}}},
        }
        self.invoices = {
            US_REALM: [
                _invoice('502', '5002', 4000, 0, '2026-04-02', '2026-05-02'),
                _invoice('506', '5006', 900, 900, '2026-11-20', '2026-12-20'),
                _invoice('504', '5004', 50, 50, '2026-02-01', '2026-03-01'),
            ],
            CANADA_REALM: [
                _invoice('20', 'CA-20', 80, 80, '2026-11-02', '2026-12-02', 'CAD'),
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
                wanted = '8' if "Id = '8'" in statement else '2'
                row = self.customers.get(realm, {}).get(wanted)
                payload = {'Customer': [row] if row else []}
            elif 'from Invoice' in statement:
                payload = {'Invoice': self.invoices.get(realm, [])}
            else:
                payload = {}
            return 200, {}, json.dumps({'QueryResponse': payload}).encode()
        if '/customer/' in parsed.path:
            row = self.customers.get(realm, {}).get(parts[-1])
            if not row:
                return 404, {}, b'{}'
            return 200, {}, json.dumps({'Customer': row}).encode()
        return 404, {}, b'{}'


def test_weekly_import_runs_monday_morning_pacific_and_refreshes_balances(client, monkeypatch):
    _configure(monkeypatch)
    _open_windows(limit=15000)
    write_user('ap@harbor.example', 'customer', customer_id='harbor-glass', customer_name='Harbor Glass')
    customers = load_customers()
    customers['harbor-glass'].update({'country': 'Canada', 'credit_currency': 'cad', 'credit_limit': 800, 'credit_approved': True})
    save_customers(customers)
    append_invoice({
        'number': '5002', 'doc_type': 'invoice', 'kind': 'customer', 'issuer': 'us', 'source': 'quickbooks',
        'imported': True, 'legacy': True, 'qbo_origin': True, 'qbo_id': '502', 'qbo_sync': 'synced',
        'qbo_realm_id': US_REALM, 'customer_id': 'open-windows', 'company': 'Open Windows Inc',
        'currency': 'usd', 'total': 4000, 'balance': 1000, 'opening_applied': 3000, 'status': 'partial',
        'invoice_date': '2026-04-02', 'due_date': '2026-05-02', 'voided': False,
        'items': [{'name': 'Glass', 'pcs': 1, 'total': 4000}],
    })
    append_invoice({
        'number': '5004', 'doc_type': 'invoice', 'kind': 'customer', 'issuer': 'us',
        'customer_id': 'open-windows', 'company': 'Open Windows Inc', 'currency': 'usd',
        'total': 50, 'balance': 50, 'invoice_date': '2026-02-01', 'voided': False,
        'items': [{'name': 'Glass', 'pcs': 1, 'total': 50}],
    })
    assert login(client, 'admin@oraglass.us').status_code == 302
    before = client.get('/settings/quickbooks')
    assert b'Monday at 6:00 AM Pacific' in before.data
    assert b'It has not run yet' in before.data
    assert b'2026-11-23' not in before.data
    pacific = ZoneInfo('America/Los_Angeles')
    fake = WeeklyQBO()
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('us', US_REALM, 'Ora Glass Inc')
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        with quickbooks.connection_scope('us'):
            quickbooks.upsert_link('customer', 'open-windows', '2', '0', 'qbo', realm_id=US_REALM)
        with quickbooks.connection_scope('ca'):
            quickbooks.upsert_link('customer', 'harbor-glass', '8', '0', 'qbo', realm_id=CANADA_REALM)
        early = datetime(2026, 11, 23, 5, 59, tzinfo=pacific)
        assert quickbooks.run_weekly_open_import_if_due(early) is None
        assert fake.calls == []
        assert '5006' not in {row.get('number') for row in load_invoices()}
        monday = datetime(2026, 11, 23, 6, 0, tzinfo=pacific)
        record = quickbooks.run_weekly_open_import_if_due(monday)
        assert record['week'] == '2026-11-23'
        by_company = {row['connection']: row for row in record['companies']}
        assert by_company['us']['invoices'] == 1
        assert by_company['us']['refreshed'] == 1
        assert by_company['ca']['invoices'] == 1
        assert all(method == 'GET' for method, _url, _body in fake.calls)
        assert any(US_REALM in url for _method, url, _body in fake.calls)
        assert any(CANADA_REALM in url for _method, url, _body in fake.calls)
        assert not any(urllib.parse.urlparse(url).path.rstrip('/').endswith('/invoice') for _method, url, _body in fake.calls)
        stored = {row.get('number'): row for row in load_invoices()}
        assert stored['5006']['imported'] is True
        assert stored['5006']['qbo_id'] == '506'
        assert invoice_balance(stored['5006'], load_payments()) == 900
        paid = stored['5002']
        assert invoice_balance(paid, load_payments()) == 0
        assert paid['status'] == 'paid'
        assert stored['5004']['balance'] == 50
        assert len([row for row in load_invoices() if row.get('number') == '5004']) == 1
        canada = stored['CA-20']
        assert canada['customer_id'] == 'harbor-glass'
        assert canada['currency'] == 'cad'
        assert canada['issuer'] == 'ca'
        assert load_customers()['open-windows']['credit_limit'] == 15000
        assert load_customers()['harbor-glass']['credit_limit'] == 800
        calls = len(fake.calls)
        assert quickbooks.run_weekly_open_import_if_due(datetime(2026, 11, 23, 18, 0, tzinfo=pacific)) is None
        assert len(fake.calls) == calls
        page = client.get('/settings/quickbooks')
        assert b'2026-11-23' in page.data
        assert b'Updated 1 existing balance' in page.data
        assert b'Pacific' in page.data
        next_week = quickbooks.run_weekly_open_import_if_due(datetime(2026, 11, 30, 6, 0, tzinfo=pacific))
        assert next_week['week'] == '2026-11-30'
        assert len(fake.calls) > calls
        assert quickbooks.start_weekly_open_import() is None
    finally:
        quickbooks.TRANSPORT = None


class EnerstarQBO:
    """Customer 15 is a different company in each QuickBooks realm."""

    def __init__(self, canada_name='Enerstar Windows'):
        self.calls = []
        self.customers = {
            US_REALM: {
                '15': {
                    'Id': '15', 'SyncToken': '1',
                    'DisplayName': 'Other US Customer',
                    'CompanyName': 'Other US Customer',
                    'CurrencyRef': {'value': 'USD'},
                },
            },
            CANADA_REALM: {
                '15': {
                    'Id': '15', 'SyncToken': '1',
                    'DisplayName': canada_name,
                    'CompanyName': canada_name,
                    'CurrencyRef': {'value': 'CAD'},
                },
            },
        }
        self.invoices = {
            US_REALM: [
                {
                    'Id': '801', 'SyncToken': '0', 'DocNumber': 'US-801',
                    'CustomerRef': {'value': '15'}, 'TotalAmt': 40, 'Balance': 40,
                    'CurrencyRef': {'value': 'USD'}, 'TxnDate': '2026-06-01', 'DueDate': '2026-07-01',
                    'Line': [{'Description': 'IGU', 'Amount': 40}],
                },
            ],
            CANADA_REALM: [
                {
                    'Id': '901', 'SyncToken': '0', 'DocNumber': 'CA-901',
                    'CustomerRef': {'value': '15'}, 'TotalAmt': 2635.02, 'Balance': 2635.02,
                    'CurrencyRef': {'value': 'CAD'}, 'TxnDate': '2026-06-02', 'DueDate': '2026-07-02',
                    'Line': [{'Description': 'IGU', 'Amount': 2635.02}],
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
                row = self.customers.get(realm, {}).get('15') if "Id = '15'" in statement else None
                payload = {'Customer': [row] if row else []}
            elif 'from Invoice' in statement:
                payload = {'Invoice': self.invoices.get(realm, [])}
            else:
                payload = {}
            return 200, {}, json.dumps({'QueryResponse': payload}).encode()
        if '/customer/' in parsed.path:
            row = self.customers.get(realm, {}).get(parts[-1])
            if not row:
                return 404, {}, b'{}'
            return 200, {}, json.dumps({'Customer': row}).encode()
        return 404, {}, b'{}'


def _enerstar():
    write_user('admin@oraglass.us', 'admin')
    write_user(
        'ap@enerstar.example', 'customer', customer_id='enerstar-windows',
        customer_name='Enerstar Windows',
    )
    customers = load_customers()
    customers['enerstar-windows'].update({
        'country': 'Canada',
        'credit_currency': 'cad',
        'credit_limit': 10000,
        'credit_approved': True,
    })
    save_customers(customers)


def test_blank_canada_realm_is_repaired_and_open_invoices_import(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar()
    assert login(client, 'admin@oraglass.us').status_code == 302
    fake = EnerstarQBO()
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('us', US_REALM, 'Ora Glass Inc')
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        quickbooks.save_links([{
            'kind': 'customer', 'connection': 'ca', 'erp_id': 'enerstar-windows',
            'qbo_id': '15', 'sync_token': '0', 'origin': 'qbo',
        }])
        imported = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows',
        })
        assert imported.status_code == 200, imported.get_json()
        result = imported.get_json()
        assert result['invoices'] == 1
        assert 'on this card' not in result['message']
        stored = [row for row in load_invoices() if row.get('customer_id') == 'enerstar-windows']
        assert len(stored) == 1
        assert stored[0]['number'] == 'CA-901'
        assert stored[0]['issuer'] == 'ca'
        assert stored[0]['currency'] == 'cad'
        assert stored[0]['qbo_realm_id'] == CANADA_REALM
        link = next(row for row in quickbooks.load_links() if row.get('kind') == 'customer')
        assert link.get('realm_id') == CANADA_REALM
        assert all(method == 'GET' for method, _url, _body in fake.calls)
        assert any(CANADA_REALM in url for _method, url, _body in fake.calls)
        assert not any(
            US_REALM in url and 'Invoice' in url
            for _method, url, _body in fake.calls
        )
        overview = client.get('/api/financial?customer_id=enerstar-windows').get_json()
        accounts = {row['entity']: row for row in overview['credit']['by_account']}
        assert accounts['ca']['open_receivables'] == 2635.02
    finally:
        quickbooks.TRANSPORT = None


def test_stale_canada_realm_is_repaired_when_the_customer_matches(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar()
    assert login(client, 'admin@oraglass.us').status_code == 302
    fake = EnerstarQBO()
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('us', US_REALM, 'Ora Glass Inc')
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        quickbooks.save_links([{
            'kind': 'customer', 'connection': 'ca', 'erp_id': 'enerstar-windows',
            'qbo_id': '15', 'sync_token': '0', 'origin': 'qbo', 'realm_id': '999999',
        }])
        imported = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows', 'issuer': 'ca',
        })
        assert imported.status_code == 200, imported.get_json()
        assert imported.get_json()['invoices'] == 1
        link = next(row for row in quickbooks.load_links() if row.get('kind') == 'customer')
        assert link.get('realm_id') == CANADA_REALM
        assert [row['number'] for row in load_invoices()] == ['CA-901']
    finally:
        quickbooks.TRANSPORT = None


def test_canada_link_with_the_us_realm_is_not_rewritten(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar()
    assert login(client, 'admin@oraglass.us').status_code == 302
    fake = EnerstarQBO()
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('us', US_REALM, 'Ora Glass Inc')
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        quickbooks.save_links([{
            'kind': 'customer', 'connection': 'ca', 'erp_id': 'enerstar-windows',
            'qbo_id': '15', 'sync_token': '0', 'origin': 'qbo', 'realm_id': US_REALM,
        }])
        refused = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows',
        })
        assert refused.status_code == 400, refused.get_json()
        error = refused.get_json()['error']
        assert 'Ora Glass (Canada) Inc' in error
        assert '/quickbooks' in error
        assert 'on this card' not in error
        assert load_invoices() == []
        link = next(row for row in quickbooks.load_links() if row.get('kind') == 'customer')
        assert link.get('realm_id') == US_REALM
        assert not any('Invoice' in url for _method, url, _body in fake.calls)
    finally:
        quickbooks.TRANSPORT = None


def test_blank_realm_is_not_repaired_when_the_quickbooks_name_differs(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar()
    assert login(client, 'admin@oraglass.us').status_code == 302
    fake = EnerstarQBO(canada_name='Someone Else Ltd')
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('us', US_REALM, 'Ora Glass Inc')
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        quickbooks.save_links([{
            'kind': 'customer', 'connection': 'ca', 'erp_id': 'enerstar-windows',
            'qbo_id': '15', 'sync_token': '0', 'origin': 'qbo',
        }])
        refused = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows',
        })
        assert refused.status_code == 400, refused.get_json()
        error = refused.get_json()['error']
        assert 'Enerstar Windows' in error
        assert 'Ora Glass (Canada) Inc' in error
        assert '/quickbooks' in error
        assert load_invoices() == []
        link = next(row for row in quickbooks.load_links() if row.get('kind') == 'customer')
        assert not link.get('realm_id')
    finally:
        quickbooks.TRANSPORT = None


def test_unlinked_customer_import_names_the_quickbooks_companies(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar()
    assert login(client, 'admin@oraglass.us').status_code == 302
    fake = EnerstarQBO()
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('us', US_REALM, 'Ora Glass Inc')
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        refused = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows',
        })
        assert refused.status_code == 400, refused.get_json()
        error = refused.get_json()['error']
        assert 'Enerstar Windows' in error
        assert 'Ora Glass Inc' in error
        assert 'Ora Glass (Canada) Inc' in error
        assert '/quickbooks' in error
        assert 'on this card' not in error
        canada = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows', 'issuer': 'ca',
        })
        assert canada.status_code == 400
        assert 'Ora Glass (Canada) Inc' in canada.get_json()['error']
        assert 'not linked on Ora Glass Inc.' not in canada.get_json()['error']
        page = client.get('/financial?customer_id=enerstar-windows')
        assert b'on this card' not in page.data
        assert b'href="/quickbooks"' in page.data
    finally:
        quickbooks.TRANSPORT = None


def test_one_valid_company_still_imports_when_the_other_link_is_unsafe(client, monkeypatch):
    _configure(monkeypatch)
    _enerstar()
    customers = load_customers()
    customers['enerstar-windows']['country'] = 'Canada'
    save_customers(customers)
    assert login(client, 'admin@oraglass.us').status_code == 302
    fake = EnerstarQBO()
    fake.customers[US_REALM]['15']['DisplayName'] = 'Enerstar Windows'
    fake.customers[US_REALM]['15']['CompanyName'] = 'Enerstar Windows'
    quickbooks.TRANSPORT = fake
    try:
        _save_connection('us', US_REALM, 'Ora Glass Inc')
        _save_connection('ca', CANADA_REALM, 'Ora Glass (Canada) Inc')
        quickbooks.save_links([
            {
                'kind': 'customer', 'connection': 'us', 'erp_id': 'enerstar-windows',
                'qbo_id': '15', 'sync_token': '0', 'origin': 'qbo', 'realm_id': US_REALM,
            },
            {
                'kind': 'customer', 'connection': 'ca', 'erp_id': 'enerstar-windows',
                'qbo_id': '15', 'sync_token': '0', 'origin': 'qbo', 'realm_id': US_REALM,
            },
        ])
        imported = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows',
        })
        assert imported.status_code == 200, imported.get_json()
        result = imported.get_json()
        assert result['invoices'] == 1
        assert 'Ora Glass (Canada) Inc' in result['message']
        assert '/quickbooks' in result['message']
        stored = load_invoices()
        assert [row['number'] for row in stored] == ['US-801']
        assert stored[0]['issuer'] == 'us'
        us_only = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows', 'issuer': 'us',
        })
        assert us_only.status_code == 200, us_only.get_json()
        assert 'Canada' not in us_only.get_json()['message']
        canada_only = client.post('/api/financial/import-open-invoices', json={
            'customer_id': 'enerstar-windows', 'issuer': 'ca',
        })
        assert canada_only.status_code == 400
        assert 'Ora Glass (Canada) Inc' in canada_only.get_json()['error']
    finally:
        quickbooks.TRANSPORT = None
