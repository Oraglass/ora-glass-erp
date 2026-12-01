"""QuickBooks keeps invoice quantities, and a truck can have one broker PDF."""

import json

import quickbooks
from storage import load_customers, load_invoices, load_orders, load_payments, save_customers, save_orders
from tests.conftest import login, write_user
from tests.test_quickbooks import FakeQBO, _configure, _connect
from tests.test_quote_export import pdf_text


def test_qbo_payload_keeps_the_real_quantity(monkeypatch):
    monkeypatch.setattr(quickbooks, '_item_id', lambda name: '10')
    lines = quickbooks._document_lines({
        'items': [
            {'description': 'Lite A', 'qty': 4, 'unit_price': 100, 'total': 350, 'item_type': 'igu'},
            {'description': 'Lite B', 'pcs': 3, 'price_pc': 10, 'total': 10, 'item_type': 'igu'},
            {'description': 'Irregular surcharge', 'total': 25, 'kind': 'surcharge', 'item_type': 'service'},
        ],
    }, 'NON')
    first, second, surcharge = lines
    assert first['Amount'] == 350
    assert first['SalesItemLineDetail']['Qty'] == 4
    assert first['SalesItemLineDetail']['UnitPrice'] == 87.5
    assert second['Amount'] == 10
    assert second['SalesItemLineDetail']['Qty'] == 3
    assert round(second['SalesItemLineDetail']['Qty'] * second['SalesItemLineDetail']['UnitPrice'], 2) == 10
    assert surcharge['Amount'] == 25
    assert surcharge['SalesItemLineDetail']['Qty'] == 1
    assert surcharge['SalesItemLineDetail']['UnitPrice'] == 25


def _truck_orders():
    write_user('admin@oraglass.us', 'admin')
    customers = load_customers()
    customers['open-windows'] = {
        'id': 'open-windows', 'name': 'Open Windows Inc', 'country': 'United States',
        'status': 'active', 'tier': 'T2', 'address': '1 Dock St', 'city': 'Seattle',
        'state': 'WA', 'zip': '98101',
    }
    customers['other-glass'] = {
        'id': 'other-glass', 'name': 'Other Glass', 'country': 'United States',
        'status': 'active', 'tier': 'T2',
    }
    save_customers(customers)
    save_orders([
        {
            'id': 1,
            'customer_id': 'open-windows',
            'company': 'Open Windows Inc',
            'project': 'AF16.0231.ALX.Alex.Dave',
            'status': 'made',
            'currency': 'usd',
            'invoice_id': 54,
            'total': 1000,
            'items': [{'name': 'IGU', 'pcs': 4, 'total': 1000, 'item_type': 'igu'}],
            'shipments': [{
                'id': 1, 'number': 'D261014001', 'date': '2026-11-15', 'truck_plate': 'TRK-9',
                'rack': '5016', 'weight': '800', 'lines': [], 'status': 'shipped',
            }],
        },
        {
            'id': 2,
            'customer_id': 'other-glass',
            'company': 'Other Glass',
            'project': 'Second job',
            'status': 'made',
            'currency': 'usd',
            'total': 50,
            'items': [{'name': 'IGU', 'pcs': 1, 'total': 40, 'item_type': 'igu'}],
            'extra_charges': [{'label': 'Crane', 'amount': 10}],
            'shipments': [{
                'id': 1, 'number': 'D261111001', 'date': '2026-11-15', 'truck_plate': 'TRK-9',
                'rack': '2002', 'weight': '200', 'lines': [], 'status': 'shipped',
            }],
        },
    ])


def test_broker_invoice_is_a_pdf_and_does_not_touch_receivables(client, monkeypatch):
    _configure(monkeypatch)
    _truck_orders()
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/shipments/broker')
    assert page.status_code == 200
    assert b'Broker document only' in page.data
    assert b'Customs broker invoice' in client.get('/shipments').data
    trucks = client.get('/api/shipments/broker/trucks').get_json()
    assert trucks[0]['truck_plate'] == 'TRK-9'
    assert sorted(row['id'] for row in trucks[0]['orders']) == [1, 2]
    missing = client.post('/api/shipments/broker', json={
        'truck_plate': 'TRK-9', 'date': '2026-11-15', 'order_ids': [1, 2], 'push_qbo': True,
    })
    assert missing.status_code == 400
    assert 'Confirm' in missing.get_json()['error']
    assert load_invoices() == []
    created = client.post('/api/shipments/broker', json={
        'truck_plate': 'TRK-9',
        'date': '2026-11-15',
        'order_ids': [1, 2],
        'bill_to_customer_id': 'open-windows',
        'origins': {'2': 'cusma'},
        'weight': '1250',
    })
    assert created.status_code == 200, created.get_json()
    body = created.get_json()
    assert body['ar_impact'] is False
    assert body['qbo'] is False
    assert body['total'] == 1050
    assert body['company'] == 'Open Windows Inc'
    names = [line['item_name'] for line in body['lines']]
    assert names == [
        'Insulated Glass Units - USA Origin',
        'Insulated Glass Units',
        'Services',
    ]
    glass = body['lines'][0]
    assert glass['qty'] == 1
    assert glass['amount'] == 1000
    assert 'AF16.0231.ALX.Alex.Dave' in glass['description']
    assert 'D261014001' in glass['description']
    assert 'HTS 7008.00.00.00' in glass['description']
    assert 'Origin: USA' in glass['description']
    assert 'Origin: CUSMA' in body['lines'][1]['description']
    assert '5016' in body['customer_note']
    assert '2002' in body['customer_note']
    assert '2 RACKS, 1,250.00 lbs' in body['customer_note']
    assert load_invoices() == []
    assert load_payments() == []
    assert load_orders()[0]['invoice_id'] == 54
    assert load_orders()[0]['origin'] == 'usa'
    assert load_orders()[1]['origin'] == 'cusma'
    pdf = client.get(body['pdf_url'])
    assert pdf.status_code == 200
    assert pdf.mimetype == 'application/pdf'
    assert pdf.data.startswith(b'%PDF')
    text = pdf_text(pdf.data)
    assert b'1,000.00' in text
    assert b'1,050.00' in text
    assert b'HTS 7008.00.00.00' in text
    assert b'Open Windows Inc' in text
    fake = FakeQBO()
    try:
        _connect(client, fake)
        monkeypatch.setattr(quickbooks, '_item_id', lambda name: '10')
        sent = client.post('/api/shipments/broker', json={
            'truck_plate': 'TRK-9',
            'date': '2026-11-15',
            'order_ids': [1],
            'origins': {'1': 'usa'},
            'push_qbo': True,
            'confirm_qbo': True,
        })
        assert sent.status_code == 200, sent.get_json()
        assert sent.get_json().get('qbo_id'), sent.get_json().get('qbo_error')
        posts = [json.loads(call[2]) for call in fake.posts('/invoice') if json.loads(call[2]).get('DocNumber', '').startswith('BRK')]
        assert posts
        line = posts[-1]['Line'][0]
        assert line['Amount'] == 1000
        assert line['SalesItemLineDetail']['Qty'] == 1
        assert line['SalesItemLineDetail']['UnitPrice'] == 1000
        assert line['SalesItemLineDetail']['ItemRef']['name'] == 'Insulated Glass Units - USA Origin'
        assert '5016' in posts[-1]['CustomerMemo']['value']
        assert load_invoices() == []
        assert load_orders()[0]['invoice_id'] == 54
    finally:
        quickbooks.TRANSPORT = None
