"""A customs broker invoice for one truck.

It is a PDF for the broker. It is not an accounts-receivable invoice: it does
not change order invoices, payments, or the customer's balance unless someone
explicitly confirms a QuickBooks copy.
"""

import os
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from billing import money
from documents import money_text, split_invoice_lines
from storage import atomic_write_json, data_dir, lock_for, read_json

HTS = 'HTS 7008.00.00.00'
USA_ITEM = 'Insulated Glass Units - USA Origin'
CUSMA_ITEM = 'Insulated Glass Units'
SERVICE_ITEM = 'Services'


def broker_path():
    return os.path.join(data_dir(), 'broker_invoices.json')


def load_broker_invoices():
    rows = read_json(broker_path(), [])
    return rows if isinstance(rows, list) else []


def order_origin(order):
    """USA unless the order says CUSMA."""
    raw = str((order or {}).get('origin') or '').strip().lower()
    if raw in {'cusma', 'c', 'canada', 'mx', 'mexico'}:
        return 'cusma'
    return 'usa'


def origin_label(origin):
    return 'CUSMA' if origin == 'cusma' else 'USA'


def glass_item_name(origin):
    return CUSMA_ITEM if origin == 'cusma' else USA_ITEM


def _numbers(values):
    found = []
    for value in values or []:
        text = str(value or '').strip()
        if text and text not in found:
            found.append(text)
    return found


def _racks_from_text(text):
    found = []
    for part in str(text or '').replace(';', ',').split(','):
        number = part.strip()
        if number and number not in found:
            found.append(number)
    return found


def _shipment_racks(order, shipment):
    racks = _racks_from_text((shipment or {}).get('rack'))
    for entry in (order or {}).get('packing_lists') or []:
        if not entry.get('current', True):
            continue
        number = str(entry.get('rack') or '').strip()
        if number and number not in racks:
            racks.append(number)
    return racks


def _weight_number(value):
    text = str(value if value is not None else '').replace(',', '').strip()
    if not text:
        return None
    try:
        return round(float(text), 2)
    except (TypeError, ValueError):
        return None


def _shipment_weight(order, shipment):
    stored = _weight_number((shipment or {}).get('weight'))
    if stored:
        return stored
    import shipments as shipment_rules
    total = 0.0
    for line in (shipment or {}).get('lines') or []:
        try:
            index = int(line.get('index'))
            qty = int(line.get('qty') or 0)
        except (TypeError, ValueError):
            continue
        _sqft, pounds = shipment_rules._line_measures(order, index, qty)
        total += pounds
    return round(total, 2) if total > 0 else None


def customer_note(racks, weight):
    """Rack list, then the rack count and the weight when one was entered."""
    numbers = _numbers(racks)
    count = len(numbers)
    noun = 'RACK' if count == 1 else 'RACKS'
    head = ', '.join(numbers)
    summary = f'{count} {noun}'
    pounds = _weight_number(weight)
    if pounds:
        summary = f'{summary}, {pounds:,.2f} lbs'
    if head:
        return f'{head}\n{summary}'
    return summary


def line_description(project, delivery_numbers, origin):
    rows = [str(project or '').strip(), ','.join(_numbers(delivery_numbers)), HTS, f'Origin: {origin_label(origin)}']
    return '\n'.join(row for row in rows if row)


def _order_amounts(order, shipment):
    """The order's glass and services, kept apart. The shipment only places the order on the truck."""
    del shipment
    probe = {'items': (order or {}).get('items') or [], 'extra_charges': (order or {}).get('extra_charges') or []}
    igu, services = split_invoice_lines(probe)
    glass = round(sum(money(row.get('total')) for row in igu), 2)
    service = round(sum(money(row.get('total')) for row in services), 2)
    if glass <= 0 and service <= 0:
        glass = money((order or {}).get('total'))
    return glass, service


def _line(order, shipment, origin, kind, amount):
    numbers = []
    if shipment and shipment.get('number'):
        numbers.append(shipment.get('number'))
    if not numbers and order.get('number'):
        numbers.append(order.get('number'))
    elif not numbers and order.get('id') not in (None, ''):
        numbers.append(str(order.get('id')))
    if kind == 'service':
        description = '\n'.join(row for row in [
            str(order.get('project') or '').strip(),
            ','.join(_numbers(numbers)),
            'Services',
        ] if row)
        item_name = SERVICE_ITEM
    else:
        description = line_description(order.get('project'), numbers, origin)
        item_name = glass_item_name(origin)
    return {
        'order_id': order.get('id'),
        'customer_id': order.get('customer_id') or '',
        'project': order.get('project') or '',
        'delivery_numbers': _numbers(numbers),
        'origin': origin,
        'item_type': kind,
        'item_name': item_name,
        'qty': 1,
        'amount': money(amount),
        'description': description,
    }


def shipments_for_truck(orders, truck_plate='', shipment_date=''):
    """Shipments that share a truck plate and date. A blank plate matches that plate only."""
    plate = str(truck_plate or '').strip()
    day = str(shipment_date or '')[:10]
    found = []
    for order in orders or []:
        for shipment in (order or {}).get('shipments') or []:
            if str(shipment.get('truck_plate') or '').strip() != plate:
                continue
            if day and str(shipment.get('date') or '')[:10] != day:
                continue
            found.append((order, shipment))
    return found


def truck_choices(orders):
    groups = {}
    for order in orders or []:
        for shipment in (order or {}).get('shipments') or []:
            plate = str(shipment.get('truck_plate') or '').strip()
            day = str(shipment.get('date') or '')[:10]
            key = (plate, day)
            bucket = groups.setdefault(key, {'truck_plate': plate, 'date': day, 'orders': [], 'racks': []})
            if order.get('id') not in [row.get('id') for row in bucket['orders']]:
                bucket['orders'].append({
                    'id': order.get('id'),
                    'company': order.get('company') or '',
                    'customer_id': order.get('customer_id') or '',
                    'project': order.get('project') or '',
                    'origin': order_origin(order),
                    'total': money(order.get('total')),
                })
            for rack in _shipment_racks(order, shipment):
                if rack not in bucket['racks']:
                    bucket['racks'].append(rack)
    rows = list(groups.values())
    rows.sort(key=lambda row: (row.get('date') or '', row.get('truck_plate') or ''))
    return rows


def shared_customer_id(orders):
    ids = []
    for order in orders or []:
        customer_id = str(order.get('customer_id') or '')
        if customer_id and customer_id not in ids:
            ids.append(customer_id)
    if len(ids) == 1:
        return ids[0]
    return ''


def build_broker_invoice(orders, customers, selections, user):
    """Draft the broker document. selections names the orders, origins, and weight."""
    selections = selections or {}
    customers = customers or {}
    wanted = {int(item) for item in (selections.get('order_ids') or [])}
    plate = str(selections.get('truck_plate') or '').strip()
    day = str(selections.get('date') or '')[:10]
    chosen = []
    for order, shipment in shipments_for_truck(orders, plate, day):
        if wanted and order.get('id') not in wanted:
            continue
        chosen.append((order, shipment))
    if not chosen:
        return None, 'Choose at least one order on this truck.'
    bill_id = str(selections.get('bill_to_customer_id') or '').strip()
    if not bill_id:
        bill_id = shared_customer_id([order for order, _shipment in chosen])
    customer = customers.get(bill_id) or {}
    if not bill_id or not customer:
        return None, 'Choose who to bill.'
    origins = selections.get('origins') or {}
    lines = []
    racks = []
    weights = []
    seen_orders = set()
    for order, shipment in chosen:
        order_id = order.get('id')
        origin = str(origins.get(str(order_id)) or origins.get(order_id) or order_origin(order)).strip().lower()
        origin = 'cusma' if origin == 'cusma' else 'usa'
        order['origin'] = origin
        if order_id not in seen_orders:
            glass, service = _order_amounts(order, shipment)
            if glass > 0:
                lines.append(_line(order, shipment, origin, 'igu', glass))
            if service > 0:
                lines.append(_line(order, shipment, origin, 'service', service))
            seen_orders.add(order_id)
        else:
            # Another delivery number for an order already on the truck.
            for line in lines:
                if line.get('order_id') == order_id and shipment.get('number'):
                    if shipment.get('number') not in line['delivery_numbers']:
                        line['delivery_numbers'].append(shipment.get('number'))
                        line['description'] = line_description(line.get('project'), line['delivery_numbers'], line.get('origin'))
        for rack in _shipment_racks(order, shipment):
            if rack not in racks:
                racks.append(rack)
        pounds = _shipment_weight(order, shipment)
        if pounds:
            weights.append(pounds)
    if not lines:
        return None, 'Those orders have no amount to put on a broker invoice.'
    if 'weight' in selections and str(selections.get('weight') or '').strip() == '':
        weight = None
    elif selections.get('weight') not in (None, ''):
        weight = _weight_number(selections.get('weight'))
        if weight is None:
            return None, 'Weight must be a number of pounds.'
    else:
        weight = round(sum(weights), 2) if weights else None
    total = round(sum(money(line.get('amount')) for line in lines), 2)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return {
        'bill_to_customer_id': bill_id,
        'company': customer.get('name') or '',
        'ship_to_name': customer.get('name') or '',
        'customer_address': _address(customer),
        'truck_plate': plate,
        'date': day,
        'currency': 'usd',
        'lines': lines,
        'racks': racks,
        'weight': weight,
        'customer_note': customer_note(racks, weight),
        'total': total,
        'qbo': False,
        'ar_impact': False,
        'created_at': now,
        'created_by': (user or {}).get('email') or '',
    }, None


def _address(customer):
    lines = []
    for key in ('address', 'city', 'state', 'zip'):
        text = str((customer or {}).get(key) or '').strip()
        if text:
            lines.append(text)
    return lines


def save_broker_invoice(document):
    path = broker_path()
    with lock_for(path):
        rows = read_json(path, [])
        if not isinstance(rows, list):
            rows = []
        stored = dict(document)
        stored['id'] = max([row.get('id') or 0 for row in rows] or [0]) + 1
        stored['number'] = f'BRK-{stored["id"]:04d}'
        rows.append(stored)
        atomic_write_json(path, rows)
        return stored


def qbo_items(document):
    """The same lines a QuickBooks copy would send. Qty 1, rate equals the amount."""
    items = []
    for line in (document or {}).get('lines') or []:
        amount = money(line.get('amount'))
        items.append({
            'description': line.get('description') or '',
            'name': line.get('item_name') or '',
            'item_type': line.get('item_type') or 'igu',
            'kind': 'service' if line.get('item_type') == 'service' else '',
            'qty': 1,
            'unit_price': amount,
            'total': amount,
        })
    return items


def mark_qbo(document_id, qbo_id):
    path = broker_path()
    with lock_for(path):
        rows = read_json(path, [])
        saved = None
        for row in rows:
            if row.get('id') == document_id:
                row['qbo'] = True
                row['qbo_id'] = qbo_id
                row['ar_impact'] = False
                saved = row
        atomic_write_json(path, rows)
        return saved


def push_to_quickbooks(document):
    """Send the same lines to the US QuickBooks company. This does not create an ERP invoice."""
    import quickbooks
    with quickbooks.connection_scope('us'):
        return _push_to_us_quickbooks(document)


def _push_to_us_quickbooks(document):
    import quickbooks
    if not quickbooks.connected():
        return None, 'QuickBooks is not connected for Ora Glass Inc.'
    customer_id = document.get('bill_to_customer_id') or ''
    customer = quickbooks.load_customers().get(customer_id) or {}
    link = quickbooks.find_link('customer', erp_id=customer_id)
    if not link:
        data = quickbooks._post_entity('customer', {
            'DisplayName': customer.get('name') or customer_id,
            'CompanyName': customer.get('name') or '',
            'CurrencyRef': {'value': 'USD'},
        })
        remote = data.get('Customer') or {}
        if remote.get('Id'):
            quickbooks.upsert_link(
                'customer', customer_id, remote.get('Id'), remote.get('SyncToken'), 'erp',
                qbo_currency='usd',
            )
            link = quickbooks.find_link('customer', erp_id=customer_id)
    if not link:
        return None, 'That customer is not in QuickBooks.'
    payload = {
        'CustomerRef': {'value': link['qbo_id']},
        'CurrencyRef': {'value': 'USD'},
        'TxnDate': document.get('date') or quickbooks._today(),
        'DocNumber': str(document.get('number') or '')[:21],
        'Line': [
            quickbooks._sales_line(
                line.get('description') or '', 1, money(line.get('amount')), money(line.get('amount')),
                line.get('item_name') or USA_ITEM, 'NON',
            )
            for line in (document or {}).get('lines') or []
        ],
        'PrivateNote': 'Customs broker invoice. Not an ERP accounts-receivable invoice.',
        'CustomerMemo': {'value': document.get('customer_note') or ''},
    }
    try:
        data = quickbooks._post_entity('invoice', payload)
    except quickbooks.QuickBooksError as exc:
        return None, str(exc)
    remote = data.get('Invoice') or {}
    if not remote.get('Id'):
        return None, 'QuickBooks did not return an invoice.'
    quickbooks.upsert_link('broker', document.get('id'), remote.get('Id'), remote.get('SyncToken'), 'erp')
    return str(remote.get('Id')), None


def pdf_bytes(document):
    """The broker invoice as a PDF. Money uses comma thousands separators."""
    import io
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from reportlab.lib import colors
    from documents import _styles
    styles = _styles()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=letter, leftMargin=0.6 * inch, rightMargin=0.6 * inch,
        topMargin=0.55 * inch, bottomMargin=0.5 * inch,
    )
    currency = (document or {}).get('currency') or 'usd'
    company = escape(document.get('company') or '')
    address = '<br/>'.join(escape(line) for line in document.get('customer_address') or [])
    party = company + (('<br/>' + address) if address else '')
    story = [
        Paragraph('Customs broker invoice', styles['title']),
        Spacer(1, 8),
        Paragraph(f'<b>Invoice:</b> {escape(document.get("number") or "")}&nbsp;&nbsp;<b>Date:</b> {escape(document.get("date") or "")}&nbsp;&nbsp;<b>Truck:</b> {escape(document.get("truck_plate") or "")}', styles['small']),
        Spacer(1, 8),
        Paragraph(f'<b>Bill to</b><br/>{party}', styles['small']),
        Spacer(1, 4),
        Paragraph(f'<b>Ship to</b><br/>{party}', styles['small']),
        Spacer(1, 10),
    ]
    header = ['Product / service', 'Description', 'Qty', 'Rate', 'Amount']
    data = [header]
    for line in document.get('lines') or []:
        amount = money(line.get('amount'))
        data.append([
            Paragraph(escape(line.get('item_name') or ''), styles['small']),
            Paragraph(escape(line.get('description') or '').replace('\n', '<br/>'), styles['small']),
            '1',
            money_text(currency, amount),
            money_text(currency, amount),
        ])
    data.append(['', '', '', 'Total', money_text(currency, document.get('total'))])
    table = Table(data, colWidths=[1.8 * inch, 2.6 * inch, 0.6 * inch, 1.2 * inch, 1.3 * inch])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#D9D9D9')),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTNAME', (3, -1), (-1, -1), 'Helvetica-Bold'),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('GRID', (0, 0), (-1, -2), 0.25, colors.HexColor('#CCCCCC')),
        ('ALIGN', (2, 1), (-1, -1), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.append(table)
    story.append(Spacer(1, 12))
    note = escape(document.get('customer_note') or '').replace('\n', '<br/>')
    story.append(Paragraph(f'<b>Note to customer</b><br/>{note}', styles['small']))
    story.append(Spacer(1, 8))
    story.append(Paragraph('Broker document only. This copy does not change the customer balance or the order invoices.', styles['small']))
    doc.build(story)
    return buffer.getvalue()
