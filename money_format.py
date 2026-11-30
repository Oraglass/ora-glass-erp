"""Displayed money: comma thousands and two decimals. Stored numbers stay plain."""


def format_amount(value):
    """'448652.47' -> '448,652.47'. A negative keeps its sign. Invalid is 0.00."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    if number != number:  # NaN
        number = 0.0
    return f'{number:,.2f}'


def format_money(currency, amount):
    """'usd', 448652.47 -> 'USD $448,652.47'. Negatives read 'USD -$1,234.56'."""
    code = str(currency or 'usd').strip().upper() or 'USD'
    text = format_amount(amount)
    if text.startswith('-'):
        return f'{code} -${text[1:]}'
    return f'{code} ${text}'
