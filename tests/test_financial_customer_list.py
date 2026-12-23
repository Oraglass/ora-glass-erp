"""Financial customer lists keep real customers and leave issuing companies out."""

from storage import save_customers, save_invoices, save_orders, save_payments
from tests.conftest import login, write_user


def _admin(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302


def _books():
    save_customers({
        'harbor-glass': {
            'id': 'harbor-glass', 'name': 'Harbor Glass', 'country': 'United States',
            'status': 'active', 'tier': 'T2',
        },
        'enerstar-windows': {
            'id': 'enerstar-windows', 'name': 'Enerstar Windows', 'country': 'Canada',
            'status': 'active', 'tier': 'T2',
        },
        'open-windows': {
            'id': 'open-windows', 'name': 'Open Windows Inc', 'country': 'Canada',
            'status': 'active', 'tier': 'T2',
        },
        'no-issuer-yet': {
            'id': 'no-issuer-yet', 'name': 'No Issuer Yet Glass',
            'status': 'active', 'tier': 'T2',
        },
        'ora-glass-canada': {
            'id': 'ora-glass-canada', 'name': 'Ora Glass (Canada) Inc', 'books_entity': 'ca',
            'country': 'Canada', 'status': 'active', 'tier': 'T1', 'credit_currency': 'usd',
        },
        'ora-glass-canada-copy': {
            'id': 'ora-glass-canada-copy', 'name': 'Ora Glass Canada',
            'country': 'United States', 'status': 'active', 'tier': 'T2', 'qbo_origin': True,
        },
        'ora-glass-inc': {
            'id': 'ora-glass-inc', 'name': 'Ora Glass Inc', 'country': 'United States',
            'status': 'active', 'tier': 'T2', 'qbo_origin': True,
        },
        'ora-glass-us': {
            'id': 'imported-us-issuer', 'name': 'Ora Glass US', 'country': 'United States',
            'status': 'active', 'tier': 'T2', 'qbo_origin': True,
        },
    })
    save_orders([{
        'id': 4, 'number': '4', 'customer_id': 'enerstar-windows', 'company': 'Enerstar Windows',
        'project': 'Lobby', 'status': 'approved', 'currency': 'cad', 'issuer': 'ca',
        'date': '2026-12-01', 'total': 200, 'items': [],
    }])
    save_invoices([{
        'id': 11, 'number': 'IC-11', 'doc_type': 'invoice', 'kind': 'intercompany', 'issuer': 'us',
        'customer_id': 'ora-glass-canada', 'company': 'Ora Glass (Canada) Inc', 'currency': 'usd',
        'total': 150, 'balance': 150, 'invoice_date': '2026-12-01', 'due_date': '2026-12-31',
        'voided': False, 'status': 'unpaid',
        'items': [{'name': 'Intercompany glass', 'pcs': 1, 'total': 150}],
    }])
    save_payments([])


def test_order_customers_lists_real_companies_and_hides_issuers(client):
    _admin(client)
    _books()
    rows = client.get('/api/order-customers').get_json()
    names = [row['name'] for row in rows]
    assert 'Harbor Glass' in names
    assert 'Enerstar Windows' in names
    assert 'Open Windows Inc' in names
    assert 'No Issuer Yet Glass' in names
    assert names.count('Ora Glass (Canada) Inc') == 1
    assert 'Ora Glass Canada' not in names
    assert 'Ora Glass Inc' not in names
    assert 'Ora Glass US' not in names
    by_id = {row['id']: row for row in rows}
    assert by_id['harbor-glass']['intercompany'] is False
    assert by_id['enerstar-windows']['intercompany'] is False
    assert 'us' in by_id['harbor-glass']['accounts']
    assert 'ca' in by_id['enerstar-windows']['accounts']
    assert by_id['no-issuer-yet']['accounts']
    assert set(by_id['no-issuer-yet']['accounts']) <= {'us', 'ca'}
    canada = by_id['ora-glass-canada']
    assert canada['intercompany'] is True
    assert canada['accounts'] == ['us']
    assert 'ora-glass-canada-copy' not in by_id
    assert 'ora-glass-inc' not in by_id
    assert 'imported-us-issuer' not in by_id


def test_financial_pages_label_issuer_and_customer_separately(client):
    _admin(client)
    overview = client.get('/financial').get_data(as_text=True)
    invoices = client.get('/invoices').get_data(as_text=True)
    payments = client.get('/financial/payments').get_data(as_text=True)
    for page in (overview, invoices, payments):
        assert 'Issued by' in page
        assert '>Customer' in page or 'Customer\n' in page
        assert 'aria-label="Issued by"' in page
        assert 'aria-label="Customer"' in page
        assert 'Ora Glass Inc · USD' in page
        assert 'Ora Glass (Canada) Inc · CAD' in page
        assert 'optgroup label="Intercompany"' in page
    assert 'id="fin-issuer"' in overview
    assert 'id="fin-customer"' in overview
    assert 'fillOverviewCustomers' in overview
    assert 'overviewCustomers.filter(row => (row.accounts || []).indexOf(issuer)' not in overview
    assert 'id="filter-issuer"' in invoices
    assert 'id="filter-invoice-customer"' in invoices
    assert 'id="pay-issuer"' in payments
    assert 'id="pay-customer"' in payments
    assert 'customerRows.filter(row => (row.accounts || []).indexOf(issuer)' not in invoices


def test_intercompany_payment_still_uses_the_canada_books_customer(client):
    _admin(client)
    _books()
    rows = client.get('/api/order-customers').get_json()
    customer_id = next(row['id'] for row in rows if row.get('intercompany'))
    open_rows = client.get(
        f'/api/invoices?customer_id={customer_id}&currency=usd&balance=open&type=invoice'
    ).get_json()
    assert [row['id'] for row in open_rows] == [11]
    paid = client.post('/api/payments', json={
        'customer_id': customer_id,
        'date': '2026-12-15',
        'amount': 150,
        'currency': 'usd',
        'method': 'wire',
        'invoice_ids': [11],
    })
    assert paid.status_code == 200, paid.get_json()
    assert paid.get_json()['customer_id'] == 'ora-glass-canada'
    assert paid.get_json()['issuer'] == 'us'
