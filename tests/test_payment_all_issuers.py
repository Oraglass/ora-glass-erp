"""A payment recorded with All issuers follows the invoices' company."""

from billing import invoice_balance, money
from quickbooks import CANADA_REALM, US_REALM
from storage import load_customers, load_invoices, load_payments, save_customers, save_invoices
from tests.conftest import login, write_user


OPEN = 24534.36
US_OPEN = 500.00


def _customer():
    save_customers({
        'open-windows': {
            'id': 'open-windows',
            'name': 'Open Windows Inc',
            'country': 'United States',
            'accounts_version': 1,
            'home_entity': 'us',
            'credit_currency': 'usd',
            'credit_limit': 0,
            'tier': 'T2',
            'status': 'active',
            'accounts': {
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


def _invoice(doc, total, issuer, opening=0):
    return {
        'id': int(doc),
        'number': doc,
        'qbo_doc_number': doc,
        'doc_type': 'invoice',
        'kind': 'customer',
        'issuer': issuer,
        'customer_id': 'open-windows',
        'company': 'Open Windows Inc',
        'project': doc,
        'currency': 'usd',
        'total': total,
        'opening_applied': opening,
        'invoice_date': '2026-11-01',
        'due_date': '2026-12-01',
        'voided': False,
        'status': 'partial' if opening else 'unpaid',
        'items': [{'name': 'IGU', 'pcs': 1, 'total': total}],
    }


def _books(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    _customer()
    save_invoices([
        _invoice('1020', 9821.75, 'ca', opening=8560.63),
        _invoice('1022', 1992.20, 'ca'),
        _invoice('1023', 12989.36, 'ca'),
        _invoice('1024', 8291.68, 'ca'),
        _invoice('9000', US_OPEN, 'us'),
    ])


def _account_open(body, entity):
    rows = [row for row in body['credit']['by_account'] if row.get('entity') == entity and row.get('currency') == 'usd']
    assert rows, body['credit']['by_account']
    return rows[0]['open_receivables']


def test_canada_invoices_keep_the_customer_on_that_overview(client):
    _books(client)
    choices = {row['id']: row for row in client.get('/api/order-customers').get_json()}
    assert 'us' in choices['open-windows']['accounts']
    assert 'ca' in choices['open-windows']['accounts']


def test_all_issuers_lists_every_company_in_the_currency(client):
    _books(client)
    listed = client.get(
        '/api/invoices?customer_id=open-windows&currency=usd&balance=open&type=invoice'
    ).get_json()
    assert [row['qbo_doc_number'] for row in listed] == ['1020', '1022', '1023', '1024', '9000']
    assert [row['issuer'] for row in listed if row['qbo_doc_number'] == '1020'] == ['ca']
    us_only = client.get(
        '/api/invoices?customer_id=open-windows&currency=usd&issuer=us&balance=open&type=invoice'
    ).get_json()
    assert [row['qbo_doc_number'] for row in us_only] == ['9000']


def test_all_issuers_payment_lands_on_the_invoices_company(client):
    _books(client)
    before = client.get('/api/financial?customer_id=open-windows').get_json()
    assert _account_open(before, 'ca') == OPEN
    assert _account_open(before, 'us') == US_OPEN
    paid = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '2026-12-10',
        'amount': OPEN,
        'currency': 'usd',
        'method': 'cheque',
        'reference': '',
        'invoice_ids': [1020, 1022, 1023, 1024],
    })
    assert paid.status_code == 200, paid.get_json()
    body = paid.get_json()
    assert body['issuer'] == 'ca'
    assert body['currency'] == 'usd'
    assert body['method'] == 'cheque'
    assert body['date'] == '2026-12-10'
    assert body['amount'] == OPEN
    assert body['unallocated'] == 0
    assert [(row['target_id'], row['amount']) for row in body['allocations']] == [
        (1020, 1261.12),
        (1022, 1992.20),
        (1023, 12989.36),
        (1024, 8291.68),
    ]
    payments = load_payments()
    invoices = load_invoices()
    assert len(payments) == 1
    assert payments[0]['issuer'] == 'ca'
    for doc in ('1020', '1022', '1023', '1024'):
        invoice = next(row for row in invoices if row.get('qbo_doc_number') == doc)
        assert invoice_balance(invoice, payments) == 0
    us_invoice = next(row for row in invoices if row.get('qbo_doc_number') == '9000')
    assert invoice_balance(us_invoice, payments) == US_OPEN

    canada = client.get('/api/financial?customer_id=open-windows&issuer=ca').get_json()
    assert [row['date'] for row in canada['payments']] == ['2026-12-10']
    assert canada['payments'][0]['amount'] == OPEN
    assert canada['payments'][0]['method'] == 'cheque'
    assert _account_open(canada, 'ca') == 0
    paid_numbers = {row['number'] for row in canada['invoices'] if money(row['balance']) == 0}
    assert paid_numbers == {'1020', '1022', '1023', '1024'}

    usa = client.get('/api/financial?customer_id=open-windows&issuer=us').get_json()
    assert usa['payments'] == []
    assert _account_open(usa, 'us') == US_OPEN

    december = client.get(
        '/api/financial?customer_id=open-windows&issuer=ca&from=2026-12-01&to=2026-12-10'
    ).get_json()
    assert [row['date'] for row in december['payments']] == ['2026-12-10']
    assert _account_open(december, 'ca') == 0
    november = client.get(
        '/api/financial?customer_id=open-windows&issuer=ca&to=2026-11-30'
    ).get_json()
    assert november['payments'] == []
    assert _account_open(november, 'ca') == 0


def test_a_short_payment_leaves_the_last_ticked_invoice_open(client):
    _books(client)
    paid = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '2026-12-10',
        'amount': 24434.36,
        'currency': 'usd',
        'method': 'cheque',
        'invoice_ids': [1020, 1022, 1023, 1024],
    })
    assert paid.status_code == 200, paid.get_json()
    assert paid.get_json()['issuer'] == 'ca'
    invoices = load_invoices()
    payments = load_payments()
    last = next(row for row in invoices if row.get('id') == 1024)
    assert invoice_balance(last, payments) == 100
    first = next(row for row in invoices if row.get('id') == 1020)
    assert invoice_balance(first, payments) == 0
    shown = client.get('/api/invoices?customer_id=open-windows&currency=usd&issuer=ca&balance=open').get_json()
    assert [row['id'] for row in shown] == [1024]
    assert shown[0]['status'] == 'partial'
    assert shown[0]['balance'] == 100


def test_mixed_companies_are_rejected_and_nothing_is_saved(client):
    _books(client)
    refused = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '2026-12-10',
        'amount': 1500,
        'currency': 'usd',
        'method': 'cheque',
        'invoice_ids': [1022, 9000],
    })
    assert refused.status_code == 400
    assert 'more than one Ora Glass company' in refused.get_json()['error']
    assert load_payments() == []
    invoices = load_invoices()
    assert invoice_balance(next(row for row in invoices if row['id'] == 1022), []) == 1992.20
    assert invoice_balance(next(row for row in invoices if row['id'] == 9000), []) == US_OPEN


def test_naming_the_other_company_does_not_move_the_payment(client):
    _books(client)
    refused = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '2026-12-10',
        'amount': 1992.20,
        'currency': 'usd',
        'method': 'cheque',
        'issuer': 'us',
        'invoice_ids': [1022],
    })
    assert refused.status_code == 400
    assert 'other Ora Glass company' in refused.get_json()['error']
    assert load_payments() == []


def test_us_invoices_still_post_to_ora_glass_inc(client):
    _books(client)
    paid = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '2026-12-10',
        'amount': US_OPEN,
        'currency': 'usd',
        'method': 'wire',
        'invoice_ids': [9000],
    })
    assert paid.status_code == 200, paid.get_json()
    assert paid.get_json()['issuer'] == 'us'
    usa = client.get('/api/financial?customer_id=open-windows&issuer=us').get_json()
    assert [row['amount'] for row in usa['payments']] == [US_OPEN]
    assert _account_open(usa, 'us') == 0


def test_unallocated_usd_stays_on_the_usd_account(client):
    _books(client)
    paid = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '2026-12-10',
        'amount': 25,
        'currency': 'usd',
        'method': 'cheque',
    })
    assert paid.status_code == 200, paid.get_json()
    assert paid.get_json()['issuer'] == 'us'
    assert paid.get_json()['unallocated'] == 25
    refused = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '2026-12-10',
        'amount': 25,
        'currency': 'usd',
        'method': 'cheque',
        'issuer': 'ca',
    })
    assert refused.status_code == 400
    assert 'Canada' in refused.get_json()['error']


def _us_qbo_invoice(doc, total, opening=0, realm=US_REALM):
    """An Ora Glass Inc invoice stored under the Canada company by mistake."""
    row = _invoice(doc, total, 'ca', opening=opening)
    row['source'] = 'quickbooks'
    row['qbo_origin'] = True
    row['imported'] = True
    row['qbo_id'] = doc
    row['qbo_doc_number'] = doc
    if realm:
        row['qbo_realm_id'] = realm
    return row


def test_mislabelled_us_invoices_record_on_ora_glass_inc(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    _customer()
    save_invoices([
        _us_qbo_invoice('1020', 9821.75, opening=8560.63),
        _us_qbo_invoice('1022', 1992.20, realm=''),
        _us_qbo_invoice('1023', 12989.36),
        _us_qbo_invoice('1024', 8291.68),
        _invoice('9000', US_OPEN, 'us'),
        _us_qbo_invoice('7001', 80, realm=CANADA_REALM),
    ])
    stored = {row['qbo_doc_number'] or row['number']: row for row in load_invoices()}
    assert stored['1020']['issuer'] == 'us'
    assert stored['1022']['issuer'] == 'us'
    assert stored['1023']['issuer'] == 'us'
    assert stored['1024']['issuer'] == 'us'
    assert stored['9000']['issuer'] == 'us'
    assert stored['7001']['issuer'] == 'ca'
    again = {row['number']: row['issuer'] for row in load_invoices()}
    assert again['1020'] == 'us'
    assert again['7001'] == 'ca'
    before = client.get('/api/financial?customer_id=open-windows&issuer=us').get_json()
    assert _account_open(before, 'us') == money(OPEN + US_OPEN)
    paid = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '2026-12-10',
        'amount': OPEN,
        'currency': 'usd',
        'method': 'cheque',
        'reference': '',
        'invoice_ids': [1020, 1022, 1023, 1024],
    })
    assert paid.status_code == 200, paid.get_json()
    body = paid.get_json()
    assert body['issuer'] == 'us'
    assert body['amount'] == OPEN
    assert body['unallocated'] == 0
    assert [(row['target_id'], row['amount']) for row in body['allocations']] == [
        (1020, 1261.12),
        (1022, 1992.20),
        (1023, 12989.36),
        (1024, 8291.68),
    ]
    usa = client.get('/api/financial?customer_id=open-windows&issuer=us').get_json()
    assert [row['date'] for row in usa['payments']] == ['2026-12-10']
    assert usa['payments'][0]['amount'] == OPEN
    assert _account_open(usa, 'us') == US_OPEN
    canada = client.get('/api/financial?customer_id=open-windows&issuer=ca').get_json()
    assert canada['payments'] == []
    assert _account_open(canada, 'ca') == 80


def test_open_windows_keeps_a_us_account_when_only_canada_was_stored(client):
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
            },
        },
    })
    loaded = load_customers()['open-windows']
    assert loaded['accounts']['us']['currency'] == 'usd'
    assert loaded['accounts']['us']['gst'] is False
    assert loaded['accounts']['ca']['currency'] == 'cad'
    assert loaded['home_entity'] == 'ca'


def test_record_payment_shows_a_failure_and_asks_before_saving(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/financial/payments').get_data(as_text=True)
    assert 'id="payment-error"' in page
    assert 'novalidate' in page
    assert 'Are you sure you want to record this payment?' in page
    assert 'Enter an amount greater than zero.' in page
    assert 'function issuerCurrency' in page
    assert "selectedIssuer() || (currency.value === 'cad'" not in page
    assert "if (issuer) params.set('issuer', issuer)" in page
    assert 'issuer_label' in page


def test_canadian_open_windows_usd_wire_pays_the_ticked_quickbooks_invoices(client):
    """Open Windows is in Canada and also has CAD activity. The USD wire still lands on Ora Glass Inc."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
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
            'export_no_tax': True,
            'accounts': {
                'ca': {
                    'entity': 'ca', 'label': 'Ora Glass (Canada) Inc', 'currency': 'cad',
                    'gst': True, 'credit_limit': 0, 'credit_currency': 'cad', 'qbo_id': '',
                },
            },
        },
    })
    save_invoices([
        _us_qbo_invoice('1020', 9821.75, opening=8560.63),
        _us_qbo_invoice('1022', 1992.20),
        _us_qbo_invoice('1023', 12989.36),
        _us_qbo_invoice('1024', 8291.68),
        _us_qbo_invoice('7001', 80, realm=CANADA_REALM),
        _invoice('8000', 40, 'us'),
    ])
    page = client.get('/financial/payments?customer_id=open-windows&issuer=us')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'issuerCurrency' in html
    assert 'localToday' in html
    paid = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '2026-12-10',
        'amount': '24,534.36',
        'currency': 'usd',
        'method': 'wire',
        'issuer': 'us',
        'reference': '',
        'notes': '',
        'invoice_ids': [1020, 1022, 1023, 1024],
    })
    assert paid.status_code == 200, paid.get_json()
    body = paid.get_json()
    assert body['issuer'] == 'us'
    assert body['currency'] == 'usd'
    assert body['method'] == 'wire'
    assert body['date'] == '2026-12-10'
    assert body['amount'] == OPEN
    assert body['unallocated'] == 0
    assert [(row['target_id'], row['amount']) for row in body['allocations']] == [
        (1020, 1261.12),
        (1022, 1992.20),
        (1023, 12989.36),
        (1024, 8291.68),
    ]
    payments = load_payments()
    invoices = load_invoices()
    assert len(payments) == 1
    assert payments[0]['issuer'] == 'us'
    for doc in ('1020', '1022', '1023', '1024'):
        invoice = next(row for row in invoices if str(row.get('qbo_doc_number')) == doc)
        assert invoice_balance(invoice, payments) == 0
    canada_invoice = next(row for row in invoices if str(row.get('qbo_doc_number')) == '7001')
    assert invoice_balance(canada_invoice, payments) == 80
    usa = client.get('/api/financial?customer_id=open-windows&issuer=us').get_json()
    assert usa['payments'][0]['amount'] == OPEN
    assert usa['payments'][0]['method'] == 'wire'
    refused = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '2026-12-10',
        'amount': '24,534.36',
        'currency': 'cad',
        'method': 'wire',
        'issuer': 'us',
        'invoice_ids': [1020],
    })
    assert refused.status_code == 400
    assert refused.get_json()['error']
    today = datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat()
    dated = client.post('/api/payments', json={
        'customer_id': 'open-windows',
        'date': '',
        'amount': 10,
        'currency': 'usd',
        'method': 'wire',
        'issuer': 'us',
        'invoice_ids': [8000],
    })
    assert dated.status_code == 200, dated.get_json()
    assert dated.get_json()['date'] == today
    assert dated.get_json()['issuer'] == 'us'
    assert dated.get_json()['allocations'][0]['amount'] == 10
