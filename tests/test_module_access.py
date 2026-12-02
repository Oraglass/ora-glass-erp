import json
import re

from app import (
    CUSTOMER_CEILING,
    LEGACY_ROLE_MODULES,
    MODULES,
    MODULE_IDS,
    effective_module_ids,
    user_has_module,
)
from tests.conftest import login, write_user


def test_migration_preserves_existing_role_access():
    sales = {'role': 'sales', 'email': 's@oraglass.us'}
    production = {'role': 'production', 'email': 'p@oraglass.us'}
    viewer = {'role': 'viewer', 'email': 'v@oraglass.us'}
    customer = {'role': 'customer', 'email': 'c@example.com'}
    # The old sales list, plus the pages that role could already open.
    assert effective_module_ids(sales) == [
        'dashboard', 'quotes', 'quote-history', 'orders',
        'production-settings', 'shipments', 'racks', 'financials', 'customers',
    ]
    assert set(LEGACY_ROLE_MODULES['sales']) <= set(effective_module_ids(sales))
    assert 'quotes' not in effective_module_ids(production)
    assert set(LEGACY_ROLE_MODULES['production']) <= set(effective_module_ids(production))
    assert 'shipments' in effective_module_ids(production)
    assert set(LEGACY_ROLE_MODULES['viewer']) <= set(effective_module_ids(viewer))
    assert 'pricing' not in effective_module_ids(viewer)
    customer_modules = effective_module_ids(customer)
    assert customer_modules[0] == 'dashboard'
    # Both customer roles can open Production orders to print a confirmation.
    assert set(CUSTOMER_CEILING) <= set(customer_modules)
    assert 'orders' in customer_modules
    assert 'users' not in customer_modules
    assert 'pricing' not in customer_modules
    management = dict(customer, customer_subrole='management')
    assert 'orders' in effective_module_ids(management)
    assert effective_module_ids({'role': 'admin'}) == list(MODULE_IDS)


def test_employee_sees_only_ticked_modules(client):
    write_user('admin@oraglass.us', 'admin')
    login(client, 'admin@oraglass.us')
    created = client.post('/api/users', json={
        'name': 'Riley',
        'email': 'riley@oraglass.us',
        'role': 'employee',
        'password': 'Validpass1',
        'temporary': False,
        'tier_override': 'T2',
        'allowed_tiers': ['T2'],
        'modules': ['quotes', 'orders'],
    })
    assert created.status_code == 200
    from storage import load_users
    stored = load_users()['riley@oraglass.us']
    assert stored['role'] == 'employee'
    assert stored['modules'] == ['quotes', 'orders']
    client.post('/logout')
    assert login(client, 'riley@oraglass.us').status_code == 302

    dashboard = client.get('/dashboard')
    assert dashboard.status_code in (302, 403)
    quotes = client.get('/quotes')
    assert quotes.status_code == 200
    assert b'href="/quotes"' in quotes.data
    assert b'href="/orders"' in quotes.data
    assert b'href="/pricing"' not in quotes.data
    assert b'href="/users"' not in quotes.data
    assert b'href="/inventory"' not in quotes.data

    pricing = client.get('/pricing')
    assert pricing.status_code == 302
    assert '/pricing' not in pricing.headers['Location']
    assert client.get('/api/users').status_code == 403
    assert client.post('/api/calculate', json={'glass1': 'Clear Glass 4mm', 'temper1': 'n/a'}).status_code == 200
    assert client.get('/api/quotes').status_code == 403
    orders = client.get('/orders')
    assert orders.status_code == 200


def test_customer_ceiling_cannot_be_exceeded(client):
    from storage import load_customers, load_users, save_customers
    write_user('admin@oraglass.us', 'admin')
    login(client, 'admin@oraglass.us')
    customers = load_customers()
    customers['north-glass'] = {
        'id': 'north-glass', 'name': 'North Glass', 'tier': 'T2', 'status': 'active',
        'domain': '', 'address': '', 'city': '', 'state': '', 'zip': '', 'phone': '', 'email': '',
        'credit_approved': False, 'payment_terms': 'Net 30',
    }
    save_customers(customers)
    blocked = client.post('/api/users', json={
        'name': 'Pat',
        'email': 'pat@north.example',
        'role': 'customer',
        'customer_id': 'north-glass',
        'modules': ['quotes', 'users', 'pricing'],
    })
    assert blocked.status_code == 400
    assert b'not available to customer users' in blocked.data
    assert 'pat@north.example' not in load_users()
    created = client.post('/api/users', json={
        'name': 'Pat',
        'email': 'pat@north.example',
        'role': 'customer',
        'customer_id': 'north-glass',
        'password': 'Validpass1',
        'temporary': False,
        'modules': ['quotes', 'invoices'],
    })
    assert created.status_code == 200
    tampered = client.put('/api/users/pat@north.example', json={'modules': ['quotes', 'financial', 'inventory']})
    assert tampered.status_code == 400
    stored = load_users()['pat@north.example']
    assert stored['modules'] == ['quotes', 'financials']
    assert stored['modules_explicit'] is True
    client.post('/logout')
    assert login(client, 'pat@north.example').status_code == 302
    assert client.get('/quotes').status_code == 200
    assert client.get('/invoices').status_code == 200
    assert client.get('/financial').status_code == 200
    assert client.get('/inventory').status_code == 302
    assert client.get('/api/users').status_code == 403
    assert client.post('/api/calculate', json={'glass1': 'Clear Glass 4mm', 'tier': 'T2'}).status_code == 200
    home = client.get('/dashboard')
    assert home.status_code == 200
    text = home.get_data(as_text=True)
    nav = text.split('aria-label="Modules"', 1)[1].split('</nav>', 1)[0]
    assert 'href="/quotes"' in text
    assert 'href="/financial"' in text
    assert '>Invoices<' not in nav
    assert 'href="/users"' not in text


def test_users_list_shows_module_summary_and_only_admin_edits_access(client):
    write_user('admin@oraglass.us', 'admin')
    write_user('sales@oraglass.us', 'sales')
    login(client, 'admin@oraglass.us')
    rows = client.get('/api/users').get_json()
    sales = next(row for row in rows if row['email'] == 'sales@oraglass.us')
    assert sales['role'] == 'employee'
    assert 'Quotes' in sales['modules_label']
    assert 'Pricing' not in sales['modules_label']
    admin = next(row for row in rows if row['email'] == 'admin@oraglass.us')
    assert admin['modules_label'] == 'All modules'
    page = client.get('/users')
    assert b'id="u-modules"' in page.data
    assert b'id="filter-company"' in page.data
    assert b'Ora Glass (internal staff/admins)' in page.data
    assert b'Shop workers' in page.data
    assert b'Ora Glass employee' in page.data
    client.post('/logout')
    login(client, 'sales@oraglass.us')
    denied = client.put('/api/users/sales@oraglass.us', json={'modules': ['quotes', 'pricing']})
    assert denied.status_code == 403


def _nav_labels(page):
    html = page.get_data(as_text=True)
    match = re.search(r'<nav class="module-nav"[\s\S]*?</nav>', html)
    assert match, html[:400]
    labels = re.findall(r'<a [^>]*>([^<]*)</a>', match.group(0))
    return [re.sub(r'\s*\(.*\)$', '', label) for label in labels]


def test_old_module_keys_map_without_adding_new_ones():
    invoices_only = {'role': 'employee', 'modules': ['quotes', 'invoices']}
    assert 'financials' in effective_module_ids(invoices_only)
    assert 'invoices' not in effective_module_ids(invoices_only)
    assert user_has_module(invoices_only, 'invoices')
    assert user_has_module(invoices_only, 'financial')
    both = {'role': 'employee', 'modules': ['invoices', 'financial', 'orders']}
    ids = effective_module_ids(both)
    assert ids.count('financials') == 1
    assert 'shipments' in ids
    assert 'racks' in ids
    assert 'production-settings' in ids
    assert 'quickbooks' not in ids
    assert 'pricing' not in ids
    fresh = {'role': 'employee', 'modules': ['quotes', 'orders'], 'modules_explicit': True}
    fresh_ids = effective_module_ids(fresh)
    assert fresh_ids == ['quotes', 'orders']
    clock = {'role': 'employee', 'modules': ['quotes', 'time-clock'], 'modules_explicit': True}
    assert effective_module_ids(clock) == ['quotes']
    stuffed = {'role': 'customer', 'customer_id': 'north', 'modules': list(MODULE_IDS), 'modules_explicit': True}
    assert set(effective_module_ids(stuffed)) <= set(CUSTOMER_CEILING) | {'dashboard'}
    assert 'users' not in effective_module_ids(stuffed)
    assert 'shipments' not in effective_module_ids(stuffed)


def test_module_checkboxes_match_the_nav(client):
    write_user('admin@oraglass.us', 'admin')
    login(client, 'admin@oraglass.us')
    page = client.get('/users').get_data(as_text=True)
    catalog = json.loads(re.search(r'const MODULE_CATALOG = (\[.*?\]);', page, re.S).group(1))
    customer = json.loads(re.search(r'const CUSTOMER_MODULES = (\[.*?\]);', page, re.S).group(1))
    assert [row['id'] for row in catalog] == list(MODULE_IDS)
    assert [row['label'] for row in catalog] == [item['label'] for item in MODULES]
    assert [row['label'] for row in customer] == ['Quotes', 'Quote History', 'Orders', 'Financials']
    assert 'time-clock' not in [row['id'] for row in catalog]
    assert 'invoices' not in [row['id'] for row in catalog]
    labels = _nav_labels(client.get('/dashboard'))
    assert labels == [item['label'] for item in MODULES]
    created = client.post('/api/users', json={
        'name': 'New',
        'email': 'new@oraglass.us',
        'role': 'employee',
        'password': 'Validpass1',
        'temporary': False,
        'tier_override': 'T2',
        'allowed_tiers': ['T2'],
        'modules': ['quotes', 'quote-history', 'orders'],
    })
    assert created.status_code == 200
    from storage import load_users
    stored = load_users()['new@oraglass.us']['modules']
    assert stored == ['quotes', 'quote-history', 'orders']
    assert 'shipments' not in stored
    assert 'production-settings' not in stored
    assert 'racks' not in stored
    assert 'quickbooks' not in stored
