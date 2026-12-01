"""One intercompany invoice from Ora Glass Inc to Ora Glass (Canada) Inc.

The first PDF page is the short customs layout. The following pages break
each order into the same glass and service amounts as the customer order.
Customer invoices are not changed.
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
    """Glass and services on the customer order, kept apart."""
    del shipment
    probe = {'items': (order or {}).get('items') or [], 'extra_charges': (order or {}).get('extra_charges') or []}
    igu, services = split_invoice_lines(probe)
    glass = round(sum(money(row.get('total')) for row in igu), 2)
    service = round(sum(money(row.get('total')) for row in services), 2)
    if glass <= 0 and service <= 0:
        glass = money((order or {}).get('total'))
    return glass, service


def transfer_amounts(order):
    """What Ora Glass Inc bills Ora Glass (Canada) Inc for this order.

    Today this is the customer order amount. A markup or a discount belongs
    in this function only, so the customer invoice stays untouched.
    """
    return _order_amounts(order, None)


def intercompany_block(order):
    """An order can be on only one intercompany invoice."""
    if (order or {}).get('combined_intercompany_invoice_id'):
        number = order.get('combined_intercompany_invoice_number') or order.get('combined_intercompany_invoice_id')
        return f'Order {order.get("id")} is already on intercompany invoice {number}.'
    if (order or {}).get('intercompany_invoice_id'):
        number = order.get('intercompany_invoice_number') or order.get('intercompany_invoice_id')
        return f'Order {order.get("id")} is already on intercompany invoice {number}.'
    return None


def _split_exact(total, weights):
    """Split a money total by weights. The parts add back to the total exactly."""
    total = money(total)
    clean = [max(float(weight or 0), 0) for weight in weights]
    if not clean:
        return []
    base = sum(clean)
    if base <= 0:
        parts = [0.0 for _ in clean]
        parts[0] = total
        return parts
    parts = [money(total * weight / base) for weight in clean]
    drift = money(total - sum(parts))
    parts[-1] = money(parts[-1] + drift)
    return parts


def _serial_index(order):
    from documents import item_type
    mapping = {}
    try:
        import packing
        for row in packing.serial_catalog(order) or []:
            mapping[int(row['serial'])] = row['index']
    except (TypeError, ValueError, ImportError):
        mapping = {}
    if mapping:
        return mapping
    serial = 1
    for index, item in enumerate((order or {}).get('items') or []):
        if not isinstance(item, dict) or item_type(item) != 'igu':
            continue
        mapping[serial] = index
        if item.get('serial') not in (None, ''):
            try:
                mapping[int(item.get('serial'))] = index
            except (TypeError, ValueError):
                pass
        serial += 1
    return mapping


def _rack_order(order, shipments):
    racks = []
    for entry in (order or {}).get('packing_lists') or []:
        if not entry.get('current', True):
            continue
        for rack in _racks_from_text(entry.get('rack')) or list(entry.get('racks') or []):
            if rack not in racks:
                racks.append(rack)
    for shipment in shipments or []:
        for rack in _shipment_racks(order, shipment):
            if rack not in racks:
                racks.append(rack)
    return racks or ['']


def _packed_weights(order, racks):
    """Pieces of each order line packed on each rack. Missing pieces stay on the first rack."""
    from documents import item_type
    serial_map = _serial_index(order)
    packed = {(rack, index): 0 for rack in racks for index in range(len(order.get('items') or []))}
    for entry in (order or {}).get('packing_lists') or []:
        if not entry.get('current', True):
            continue
        names = _racks_from_text(entry.get('rack')) or [str(rack).strip() for rack in (entry.get('racks') or []) if str(rack).strip()]
        if not names:
            continue
        rack = names[0]
        if rack not in racks:
            continue
        for line in entry.get('lines') or []:
            try:
                serial = int(line.get('serial'))
                qty = int(line.get('qty') or 0)
            except (TypeError, ValueError):
                continue
            index = serial_map.get(serial)
            if index is None or qty <= 0:
                continue
            packed[(rack, index)] = packed.get((rack, index), 0) + qty
    weights = {}
    for index, item in enumerate(order.get('items') or []):
        if not isinstance(item, dict) or item_type(item) != 'igu':
            continue
        try:
            pieces = int(item.get('pcs') or item.get('qty') or 0)
        except (TypeError, ValueError):
            pieces = 0
        shares = [packed.get((rack, index), 0) for rack in racks]
        short = max(pieces, sum(shares)) - sum(shares)
        if short and racks:
            shares[0] += short
        if sum(shares) <= 0:
            shares = [1] + [0] * (len(racks) - 1)
        weights[index] = shares
    return weights, serial_map


def _service_weights(item, racks, weights, serial_map):
    serial = item.get('serial')
    if serial in (None, ''):
        serial = item.get('source_serial')
    try:
        index = serial_map.get(int(serial)) if serial not in (None, '') else None
    except (TypeError, ValueError):
        index = None
    if index is not None and weights.get(index):
        return weights[index]
    return [1] + [0] * (len(racks) - 1)


def rack_lines(order, shipments, origin):
    """One customs line per rack. The lines add up to the order's transfer amount."""
    from documents import item_type as classify
    racks = _rack_order(order, shipments)
    weights, serial_map = _packed_weights(order, racks)
    buckets = [0.0 for _ in racks]
    for index, item in enumerate(order.get('items') or []):
        if not isinstance(item, dict) or classify(item) != 'igu':
            continue
        parts = _split_exact(item.get('total'), weights.get(index) or [1])
        for slot, part in enumerate(parts):
            buckets[slot] = money(buckets[slot] + part)
    probe = {'items': order.get('items') or [], 'extra_charges': order.get('extra_charges') or []}
    _igu, services = split_invoice_lines(probe)
    for item in services:
        parts = _split_exact(item.get('total'), _service_weights(item, racks, weights, serial_map))
        for slot, part in enumerate(parts):
            buckets[slot] = money(buckets[slot] + part)
    glass, service = transfer_amounts(order)
    target = money(glass + service)
    drift = money(target - sum(buckets))
    if buckets:
        buckets[0] = money(buckets[0] + drift)
    numbers = []
    for shipment in shipments or []:
        if shipment.get('number'):
            numbers.append(shipment.get('number'))
    if not numbers and order.get('number'):
        numbers.append(order.get('number'))
    elif not numbers and order.get('id') not in (None, ''):
        numbers.append(str(order.get('id')))
    lines = []
    company = order.get('company') or ''
    project = order.get('project') or ''
    for rack, amount in zip(racks, buckets):
        amount = money(amount)
        if amount == 0 and target != 0:
            continue
        description = '\n'.join(row for row in [
            f'Rack {rack}' if rack else 'Rack',
            ' · '.join(part for part in [company, project] if part),
            ','.join(_numbers(numbers)),
            HTS,
            f'Origin: {origin_label(origin)}',
        ] if row)
        lines.append({
            'order_id': order.get('id'),
            'customer_id': order.get('customer_id') or '',
            'company': company,
            'project': project,
            'rack': rack,
            'delivery_numbers': _numbers(numbers),
            'origin': origin,
            'item_type': 'igu',
            'item_name': glass_item_name(origin),
            'qty': 1,
            'amount': amount,
            'description': description,
        })
    return lines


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
    if plate or day:
        for order, shipment in shipments_for_truck(orders, plate, day):
            if wanted and order.get('id') not in wanted:
                continue
            chosen.append((order, shipment))
    else:
        for order in orders or []:
            if wanted and order.get('id') not in wanted:
                continue
            shipments = list(order.get('shipments') or [])
            if shipments:
                for shipment in shipments:
                    chosen.append((order, shipment))
            else:
                chosen.append((order, {}))
    if not chosen:
        return None, 'Choose at least one order.'
    blocked = []
    seen_block = set()
    for order, _shipment in chosen:
        if order.get('id') in seen_block:
            continue
        reason = intercompany_block(order)
        if reason:
            blocked.append(reason)
            seen_block.add(order.get('id'))
    if blocked:
        return None, ' '.join(blocked)
    origins = selections.get('origins') or {}
    lines = []
    racks = []
    weights = []
    by_order = {}
    for order, shipment in chosen:
        by_order.setdefault(order.get('id'), {'order': order, 'shipments': []})
        by_order[order.get('id')]['shipments'].append(shipment)
        for rack in _shipment_racks(order, shipment):
            if rack not in racks:
                racks.append(rack)
        pounds = _shipment_weight(order, shipment)
        if pounds:
            weights.append(pounds)
    for bucket in by_order.values():
        order = bucket['order']
        origin = str(origins.get(str(order.get('id'))) or origins.get(order.get('id')) or order_origin(order)).strip().lower()
        origin = 'cusma' if origin == 'cusma' else 'usa'
        order['origin'] = origin
        lines.extend(rack_lines(order, bucket['shipments'], origin))
    for line in lines:
        rack = line.get('rack')
        if rack and rack not in racks:
            racks.append(rack)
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
    details = []
    for order, _shipment in chosen:
        if any(row.get('order_id') == order.get('id') for row in details):
            continue
        glass, service = transfer_amounts(order)
        details.append({
            'order_id': order.get('id'),
            'company': order.get('company') or '',
            'project': order.get('project') or '',
            'origin': order.get('origin') or 'usa',
            'items': [dict(row) for row in (order.get('items') or []) if isinstance(row, dict)],
            'extra_charges': [dict(row) for row in (order.get('extra_charges') or []) if isinstance(row, dict)],
            'glass': glass,
            'service': service,
            'total': round(glass + service, 2),
        })
    detail_total = round(sum(money(row.get('total')) for row in details), 2)
    if abs(detail_total - total) > 0.02:
        return None, 'The detail pages do not add up to the invoice total.'
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return {
        'truck_plate': plate,
        'date': day,
        'currency': 'usd',
        'lines': lines,
        'detail_orders': details,
        'racks': racks,
        'weight': weight,
        'customer_note': customer_note(racks, weight),
        'total': total,
        'source_order_ids': [row.get('order_id') for row in details],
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
    for line in (document.get('lines') or document.get('summary_lines') or []):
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
    story.append(Paragraph(
        'Ora Glass Inc invoice to Ora Glass (Canada) Inc. Customer invoices are not changed by this document.',
        styles['small'],
    ))
    from reportlab.platypus import PageBreak
    for detail in document.get('detail_orders') or []:
        story.append(PageBreak())
        story.append(Paragraph(
            f"Order {escape(str(detail.get('order_id') or ''))} · {escape(detail.get('company') or '')}<br/>{escape(detail.get('project') or '')}",
            styles['title'],
        ))
        story.append(Spacer(1, 8))
        probe = {'items': detail.get('items') or [], 'extra_charges': detail.get('extra_charges') or []}
        igu, services = split_invoice_lines(probe)
        story.extend(_detail_table(igu, 'IGU', currency, styles))
        story.append(Paragraph(f"IGU subtotal {escape(money_text(currency, detail.get('glass')))}", styles['small']))
        if services:
            story.append(Spacer(1, 8))
            story.extend(_detail_table(services, 'Services', currency, styles))
            story.append(Paragraph(f"Services subtotal {escape(money_text(currency, detail.get('service')))}", styles['small']))
        story.append(Spacer(1, 6))
        story.append(Paragraph(f"<b>Order total {escape(money_text(currency, detail.get('total')))}</b>", styles['small']))
    doc.build(story)
    return buffer.getvalue()


def _detail_table(rows, title, currency, styles):
    from reportlab.platypus import Paragraph, Spacer, Table, TableStyle
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from documents import format_invoice_money, line_quantity
    del currency
    story = [Paragraph(f'<b>{escape(title)}</b>', styles['small']), Spacer(1, 4)]
    data = [['Item', 'Qty', 'Amount']]
    for item in rows:
        quantity = line_quantity(item)
        data.append([
            Paragraph(escape(str(item.get('description') or item.get('name') or '')), styles['small']),
            str(quantity),
            format_invoice_money(item.get('total')),
        ])
    if len(data) == 1:
        data.append(['', '', ''])
    table = Table(data, colWidths=[4.6 * inch, 0.8 * inch, 1.4 * inch])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#D9D9D9')),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('ALIGN', (1, 1), (-1, -1), 'RIGHT'),
        ('GRID', (0, 0), (-1, -1), 0.25, colors.HexColor('#CCCCCC')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.append(table)
    story.append(Spacer(1, 4))
    return story
