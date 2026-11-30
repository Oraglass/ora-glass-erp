"""Displayed money uses comma thousands. Stored numbers stay plain."""

from money_format import format_amount, format_money
from documents import money_text


def test_amounts_use_comma_thousands_and_keep_the_sign():
    assert format_amount(448652.47) == '448,652.47'
    assert format_amount('53039.99') == '53,039.99'
    assert format_amount(1797.8) == '1,797.80'
    assert format_amount(12) == '12.00'
    assert format_amount(-28052.12) == '-28,052.12'
    assert format_amount(None) == '0.00'
    assert format_money('usd', 448652.47) == 'USD $448,652.47'
    assert format_money('cad', 1797.82) == 'CAD $1,797.82'
    assert format_money('cad', -15) == 'CAD -$15.00'
    assert money_text('usd', 448652.47) == 'US$ 448,652.47'
    assert money_text('usd', 180) == 'US$ 180.00'
    assert money_text('cad', -20) == 'C$ -20.00'
