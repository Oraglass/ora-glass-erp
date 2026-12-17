"""The production-order list can be filtered by part of the job name."""

from storage import load_orders, save_orders
from tests.conftest import login, write_user


def _users():
    write_user('admin@oraglass.us', 'admin')
    write_user(
        'buyer@open.example', 'customer', customer_id='open-windows',
        customer_name='Open Windows', customer_subrole='management', password='Validpass1',
    )
    write_user(
        'buyer@maple.example', 'customer', customer_id='maple',
        customer_name='Maple Glass', customer_subrole='management', password='Validpass1',
    )


def _order(order_id, customer_id, company, project, status='approved'):
    save_orders(load_orders() + [{
        'id': order_id,
        'customer_id': customer_id,
        'company': company,
        'project': project,
        'status': status,
        'currency': 'cad',
        'issuer': 'ca',
        'date': '2026-12-11',
        'total': 100,
        'items': [{
            'name': 'Unit', 'pcs': 1, 'floor': 'W01', 'price_pc': 100, 'sqf': 10, 'total': 100,
            'spec': {'width': 24, 'height': 36, 'unit': 'in', 'glass1': 'Clear', 'temper1': 'n/a'},
        }],
        'shipments': [],
        'packing_lists': [],
        'changelog': [],
    }])


def _jobs():
    _order(5, 'open-windows', 'Open Windows', 'AF17.0359.VLD.vlad.Triple G')
    _order(6, 'open-windows', 'Open Windows', 'AF30.0019.STV.0.Derek')
    _order(7, 'maple', 'Maple Glass', 'Maple Triple G lobby')
    _order(8, 'open-windows', 'Open Windows', 'AF17.0359.VLD.vlad.Triple G void', status='voided')


def test_project_filter_is_partial_and_stays_with_the_other_filters(client):
    _users()
    _jobs()
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/orders?project=Triple%20G&customer_id=open-windows&status=approved')
    assert page.status_code == 200
    assert b'id="order-project-filter"' in page.data
    assert b'order-project-options' in page.data
    assert b"set('order-project-filter', 'project')" in page.data
    triple = client.get('/api/orders?project=triple%20g').get_json()
    assert {row['id'] for row in triple} == {5, 7}
    code = client.get('/api/orders?project=AF17.0359').get_json()
    assert [row['id'] for row in code] == [5]
    mixed_case = client.get('/api/orders?project=tRiPlE%20g&customer_id=open-windows&status=approved').get_json()
    assert [row['id'] for row in mixed_case] == [5]
    derek = client.get('/api/orders?project=derek').get_json()
    assert [row['id'] for row in derek] == [6]
    word = client.get('/api/orders', query_string={'project': 'triple'}).get_json()
    assert {row['id'] for row in word} == {5, 7}
    for fragment in ('0359', 'vlad', 'AF17.0359', 'AF17 0359', 'Derek'):
        found = client.get('/api/orders', query_string={'project': fragment}).get_json()
        assert [row['id'] for row in found] == [5 if fragment != 'Derek' else 6], fragment
    either_order = client.get('/api/orders', query_string={'project': 'vlad triple'}).get_json()
    assert [row['id'] for row in either_order] == [5]
    reversed_words = client.get('/api/orders', query_string={'project': 'triple   vlad'}).get_json()
    assert [row['id'] for row in reversed_words] == [5]
    missing_word = client.get('/api/orders', query_string={'project': 'derek triple'}).get_json()
    assert missing_word == []
    names = client.get('/api/order-projects').get_json()
    assert 'AF17.0359.VLD.vlad.Triple G' in names
    assert 'Maple Triple G lobby' in names
    narrowed = client.get('/api/order-projects?customer_id=open-windows').get_json()
    assert narrowed == ['AF17.0359.VLD.vlad.Triple G', 'AF17.0359.VLD.vlad.Triple G void', 'AF30.0019.STV.0.Derek']
    assert 'Maple Triple G lobby' not in narrowed


def test_a_customer_project_filter_cannot_see_another_company(client):
    _users()
    _jobs()
    assert login(client, 'buyer@open.example').status_code == 302
    page = client.get('/orders')
    assert b'id="order-project-filter"' in page.data
    own = client.get('/api/orders?project=Triple%20G').get_json()
    assert [row['id'] for row in own] == [5]
    other_name = client.get('/api/orders?project=Maple%20Triple%20G')
    assert other_name.status_code == 200
    assert other_name.get_json() == []
    blocked = client.get('/api/orders?project=Triple%20G&customer_id=maple')
    assert blocked.status_code == 403
    suggestions = client.get('/api/order-projects').get_json()
    assert suggestions == ['AF17.0359.VLD.vlad.Triple G', 'AF17.0359.VLD.vlad.Triple G void', 'AF30.0019.STV.0.Derek']
    assert client.get('/api/order-projects?customer_id=maple').status_code == 403
    own_names = client.get('/api/order-projects?customer_id=open-windows').get_json()
    assert own_names == suggestions
