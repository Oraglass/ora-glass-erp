"""The production orders list stays one line. Actions and packing upload keep their hooks."""

from pathlib import Path


def test_orders_list_is_compact_and_keeps_the_action_hooks():
    page = Path('templates/orders.html').read_text()
    assert 'table class="orders"' in page
    assert 'text-overflow:ellipsis' in page
    assert 'class="row-more"' in page
    assert 'class="approved-when"' in page
    assert 'function compactPacific' in page
    assert 'Awaiting re-approval' in page
    assert 'class="pack-card"' in page
    assert 'class="pack-list"' in page
    assert 'class="pack-controls"' in page
    assert "order.approved_by || '') + '<br>'" not in page
    assert 'id="combined-intercompany"' in page
    assert 'Customer invoices are not changed.' in page
    assert 'Choose an order' in page
    assert 'Save on this order' in page
    assert 'Upload the packing list first' in page
    assert 'Print / Download PDF' in page
    assert 'Download production Excel' in page
    assert 'data-list-void' in page
    assert 'data-list-invoice' in page
    assert 'data-list-behalf' in page
    assert "'Open'" in page
    assert 'id="open-order-' in page
    assert '>Sq ft<' in page
