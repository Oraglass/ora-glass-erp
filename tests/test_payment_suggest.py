"""Record payment offers the open balance of the invoices that are ticked."""

from tests.conftest import login, write_user


def test_record_payment_offers_the_selected_open_balance(client):
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    page = client.get('/financial/payments?customer_id=open-windows&issuer=us')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'id="selected-open-total"' in html
    assert 'Use this amount' not in html
    assert 'id="copy-selected-amount"' in html
    assert 'total open balance' in html
    assert 'if (!amountEdited) amount.value = show ? summary.total.toFixed(2) : \'\'' in html
    assert 'row.balance' in html
    assert 'id="pay-amount"' in html
    assert html.count('>Save payment<') == 2
    assert 'id="save-payment" disabled' in html
    assert 'id="save-payment-bottom" disabled' in html


def test_customer_portal_has_no_invoice_picker(client):
    write_user(
        'ap@openwindows.example', 'customer', customer_id='open-windows',
        customer_name='Open Windows Inc', customer_subrole='management',
    )
    assert login(client, 'ap@openwindows.example').status_code == 302
    page = client.get('/financial')
    html = page.get_data(as_text=True)
    assert 'id="pay-amount"' not in html
    assert 'data-pick' not in html
