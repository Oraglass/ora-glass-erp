"""Financials holds Overview, Invoices, and Record payment. An invoice opens over the list."""

from tests.conftest import login, write_user


def _nav(page):
    html = page.get_data(as_text=True)
    start = html.split('aria-label="Modules"', 1)[1]
    return start.split('</nav>', 1)[0]


def test_invoices_leave_the_top_nav_and_the_financial_tabs_split_the_work(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    overview = client.get('/financial')
    assert overview.status_code == 200
    nav = _nav(overview)
    assert '>Invoices<' not in nav
    assert '>Financials<' in nav
    assert 'href="/financial"' in nav
    body = overview.get_data(as_text=True)
    assert 'aria-label="Financial"' in body
    assert '>Overview<' in body
    assert 'href="/invoices"' in body
    assert 'href="/financial/payments"' in body
    assert 'class="active"' in body
    invoices = client.get('/invoices')
    text = invoices.get_data(as_text=True)
    assert 'id="invoice-panel"' in text
    assert 'id="invoice-list"' in text
    assert 'Create invoice' in text
    assert 'Create credit note' in text
    assert 'id="invoice-modal"' in text
    assert 'aria-label="Close"' in text
    assert 'id="invoice-detail"' in text
    assert text.index('id="invoice-modal"') < text.index('id="invoice-detail"')
    assert 'data-invoice=' in text
    assert "event.key === 'Escape'" in text
    assert 'id="payment-screen" hidden' in text or 'id="payment-screen" hidden' in text.replace('  ', ' ')
    payments = client.get('/financial/payments')
    pay = payments.get_data(as_text=True)
    assert '>Record payment<' in pay
    assert pay.count('>Save payment<') == 2
    assert 'id="save-payment" disabled' in pay
    assert 'id="save-payment-bottom" disabled' in pay
    assert 'function syncSaveButtons' in pay
    assert 'pickedIds.length > 0' in pay
    assert 'background:#C41E3A' not in pay.split('aria-label="Financial"', 1)[0].split('.fin-tabs')[-1].split('</style>', 1)[0]
    assert 'id="payment-form"' in pay
    assert pay.index('id="allocation-preview"') < pay.index('id="open-invoice-list"')
    assert pay.index('id="save-payment"') < pay.index('id="open-invoice-list"')
    assert pay.index('id="open-invoice-list"') < pay.index('id="save-payment-bottom"')
    assert 'Send unsynced payments to QuickBooks' in pay
    assert 'id="open-invoice-list"' in pay
    assert 'Order prepayment' in pay
    assert 'id="alloc-order"' in pay
    assert 'No unallocated payments.' in pay
    assert "esc(row.date) + ' · ' + esc(row.company) + ' · ' + money(row.currency, row.unallocated)" in pay
    assert 'id="alloc-controls" hidden' in pay
    assert 'id="invoice-panel" hidden' in pay
    detail = client.get('/invoices/12')
    assert detail.status_code == 200
    assert 'const FOCUS = 12' in detail.get_data(as_text=True)
    client.post('/logout')
    write_user('pat@oraglass.us', 'sales')
    assert login(client, 'pat@oraglass.us').status_code == 302
    sales = client.get('/invoices')
    sales_nav = _nav(sales)
    assert '>Financials<' in sales_nav
    assert 'href="/financial"' in sales_nav
    assert '>Invoices<' not in sales_nav
    sales_body = sales.get_data(as_text=True)
    assert '>Invoices<' in sales_body
    assert client.get('/financial').status_code == 200
