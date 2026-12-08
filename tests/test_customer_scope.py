"""A customer user stays on their own company, whichever modules are stored."""

from storage import load_users, save_invoices, save_orders, save_payments, save_quotes, save_users
from tests.conftest import login, write_user


def _records():
    save_quotes([
        {
            'id': 11, 'user': 'boss@harbor.example', 'customer_id': 'harbor-glass',
            'company': 'Harbor Glass', 'project': 'Harbor lobby', 'date': '2026-06-01',
            'items': [{'total': 40}], 'currency': 'usd', 'type': 'sqf', 'status': 'draft', 'tier': 'T2',
        },
        {
            'id': 40, 'user': 'lee@summit.example', 'customer_id': 'summit-glass',
            'company': 'Summit Glass', 'project': 'Summit tower', 'date': '2026-04-01',
            'items': [{'total': 8}], 'currency': 'usd', 'type': 'sqf', 'status': 'draft', 'tier': 'T2',
        },
    ])
    save_orders([
        {
            'id': 3, 'quote_id': 11, 'customer_id': 'harbor-glass', 'company': 'Harbor Glass',
            'project': 'Harbor lobby', 'date': '2026-06-02', 'status': 'approved',
            'total': 40, 'currency': 'usd', 'items': [],
        },
        {
            'id': 9, 'quote_id': 40, 'customer_id': 'summit-glass', 'company': 'Summit Glass',
            'project': 'Summit tower', 'date': '2026-04-02', 'status': 'approved',
            'total': 8, 'currency': 'usd', 'items': [],
        },
    ])
    save_invoices([
        {
            'id': 1, 'number': 'INV-HARBOR', 'doc_type': 'invoice', 'kind': 'customer', 'issuer': 'us',
            'customer_id': 'harbor-glass', 'company': 'Harbor Glass', 'currency': 'usd',
            'total': 40, 'balance': 40, 'invoice_date': '2026-06-03', 'voided': False,
            'items': [{'name': 'Glass', 'pcs': 1, 'total': 40}],
        },
        {
            'id': 2, 'number': 'INV-SUMMIT', 'doc_type': 'invoice', 'kind': 'customer', 'issuer': 'us',
            'customer_id': 'summit-glass', 'company': 'Summit Glass', 'currency': 'usd',
            'total': 90, 'balance': 90, 'invoice_date': '2026-06-04', 'voided': False,
            'items': [{'name': 'Glass', 'pcs': 1, 'total': 90}],
        },
    ])
    save_payments([
        {
            'id': 1, 'customer_id': 'harbor-glass', 'company': 'Harbor Glass',
            'date': '2026-06-05', 'amount': 10, 'currency': 'usd', 'method': 'wire',
            'voided': False, 'allocations': [],
        },
        {
            'id': 2, 'customer_id': 'summit-glass', 'company': 'Summit Glass',
            'date': '2026-06-06', 'amount': 20, 'currency': 'usd', 'method': 'wire',
            'voided': False, 'allocations': [],
        },
    ])


def test_customer_cannot_open_another_companys_records(client):
    from app import MODULE_IDS
    write_user(
        'boss@harbor.example', 'customer', customer_id='harbor-glass',
        customer_name='Harbor Glass', customer_subrole='management',
    )
    write_user(
        'lee@summit.example', 'customer', customer_id='summit-glass',
        customer_name='Summit Glass', customer_subrole='management',
    )
    users = load_users()
    users['boss@harbor.example']['modules'] = list(MODULE_IDS)
    users['boss@harbor.example']['modules_explicit'] = True
    save_users(users)
    _records()
    assert login(client, 'boss@harbor.example').status_code == 302

    quotes = client.get('/api/quotes').get_json()
    assert [row['id'] for row in quotes] == [11]
    assert client.get('/api/quotes/11').status_code == 200
    assert client.get('/api/quotes/40').status_code == 404
    assert b'Summit tower' not in client.get('/quote-history').data
    own_page = client.get('/quote-history/11')
    assert own_page.status_code == 200
    assert b'Harbor lobby' in own_page.data
    other_page = client.get('/quote-history/40')
    assert other_page.status_code == 404
    assert b'Summit tower' not in other_page.data

    orders = client.get('/api/orders').get_json()
    assert [row['id'] for row in orders] == [3]
    assert client.get('/api/orders/3').status_code == 200
    other_order = client.get('/api/orders/9')
    assert other_order.status_code == 404
    assert b'Summit' not in other_order.data
    page = client.get('/orders/9')
    assert page.status_code != 200
    assert b'Summit tower' not in page.data

    invoices = client.get('/api/invoices').get_json()
    assert [row['number'] for row in invoices] == ['INV-HARBOR']
    assert client.get('/api/invoices/1').status_code == 200
    assert client.get('/api/invoices/2').status_code == 404
    assert b'INV-SUMMIT' not in client.get('/invoices/2').data

    payments = client.get('/api/payments').get_json()
    assert [row['id'] for row in payments] == [1]
    assert client.get('/api/payments/2').status_code == 404

    own = client.get('/api/financial').get_json()
    assert own['credit']['customer_id'] == 'harbor-glass'
    assert client.get('/api/financial?customer_id=summit-glass').status_code == 403
    assert client.get('/api/credit?customer_id=summit-glass').status_code == 403
    posted = client.post('/api/export-quote', json={'customer_id': 'summit-glass', 'items': []})
    assert posted.status_code == 403

    for path in (
        '/users', '/customers', '/pricing', '/inventory', '/shipments',
        '/production-settings', '/settings/quickbooks',
    ):
        denied = client.get(path)
        assert denied.status_code != 200, path
        assert b'Summit' not in denied.data
