"""A draft quote can be edited in place. The quote number stays, and the order uses the new lines."""

import io

from quoting import reprice_size_line
from storage import load_orders, load_quotes, load_tiers, save_orders, save_quotes, save_tiers
from tests.conftest import login, write_user
from tests.test_irregular_shape import SPEC, _line


def _draft(client, items, project='Lobby', tier='T2'):
    saved = client.post('/api/quotes', json={
        'items': items, 'currency': 'usd', 'project': project, 'type': 'size', 'tier': tier,
    })
    assert saved.status_code == 200, saved.get_json()
    quotes = load_quotes()
    quote = next(row for row in quotes if row['id'] == saved.get_json()['id'])
    quote['status'] = 'draft'
    quote['items'][0]['floor'] = 'W12'
    quote['items'][0]['remarks'] = 'Lobby lite'
    quote['items'][0]['line_id'] = 'line-1'
    quote['items'][0]['source_filename'] = 'glass-order.pdf'
    quote['items'][0]['line_number'] = 1
    save_quotes(quotes)
    return quote


def test_editing_a_draft_keeps_the_quote_number_and_reprices_at_its_tier(client):
    write_user('admin@oraglass.us', 'admin')
    write_user('sales@oraglass.us', 'sales')
    write_user('view@oraglass.us', 'viewer')
    write_user(
        'boss@harbor.example', 'customer', customer_id='harbor-glass', customer_name='Harbor Glass',
        customer_tier='T2', customer_subrole='management',
    )
    write_user(
        'other@maple.example', 'customer', customer_id='maple', customer_name='Maple Glass',
        customer_tier='T2', customer_subrole='management',
    )
    assert login(client, 'admin@oraglass.us').status_code == 302
    original = _draft(client, [_line(pcs=2, irregular=False)])
    quote_id = original['id']
    old_total = next(row['total'] for row in original['items'] if row.get('spec'))
    tiers = load_tiers()
    tiers['T2']['glass_markup'] = tiers['T2']['glass_markup'] + 0.25
    save_tiers(tiers)
    changed = dict(SPEC)
    changed['glass1'] = 'Clear Glass 6mm'
    edited = client.post('/api/quotes', json={
        'id': quote_id,
        'items': [{
            'name': 'Clear Glass 6mm - 24 x 36 in',
            'pcs': 3,
            'spec': changed,
            'floor': 'W12',
            'remarks': 'Lobby lite',
            'line_id': 'line-1',
            'source_filename': 'glass-order.pdf',
            'line_number': 1,
            'irregular_shape': False,
        }],
        'currency': 'usd',
        'project': 'Lobby revised',
        'job_address': '10 Dock St',
        'type': 'size',
        'tier': 'T5',
    })
    assert edited.status_code == 200, edited.get_json()
    assert edited.get_json()['id'] == quote_id
    stored = next(row for row in load_quotes() if row['id'] == quote_id)
    assert stored['status'] == 'draft'
    assert stored['project'] == 'Lobby revised'
    assert stored['job_address'] == '10 Dock St'
    assert stored['tier'] == 'T2'
    assert stored['edited_by'] == 'admin@oraglass.us'
    assert stored['edited_at']
    assert stored['revision'] == 1
    assert stored['revisions'][0]['user'] == 'admin@oraglass.us'
    assert stored['revisions'][0]['kind'] == 'edit'
    assert stored['revisions'][0]['number'] == 1
    glass = next(row for row in stored['items'] if row.get('spec'))
    assert glass['pcs'] == 3
    assert glass['spec']['glass1'] == 'Clear Glass 6mm'
    assert glass['floor'] == 'W12'
    assert glass['remarks'] == 'Lobby lite'
    assert glass['line_id'] == 'line-1'
    assert glass['source_filename'] == 'glass-order.pdf'
    expected = reprice_size_line(changed, 3, 'T2', 'usd', __import__('app').PRICING, load_tiers())
    assert glass['total'] == expected['total']
    assert glass['total'] != old_total
    listed = client.get('/api/quotes').get_json()
    row = next(item for item in listed if item['id'] == quote_id)
    assert row['can_edit'] is True
    assert row['edited_by'] == 'admin@oraglass.us'
    page = client.get('/quote-history')
    assert b'Edit quote' in page.data
    calculator = client.get(f'/quotes?edit={quote_id}')
    assert b'Save quote' in calculator.data
    assert b'Editing quote #' in calculator.data
    assert b'Duplicate line' in calculator.data
    assert b'class="igu-name"' in calculator.data
    assert b'-webkit-line-clamp' not in calculator.data
    assert b'max-height:2.7em' not in calculator.data
    assert b'white-space:normal' in calculator.data
    assert b'class="line-actions"' in calculator.data
    assert b'Update line' in calculator.data
    assert b'openSizeIndex === i' in calculator.data
    assert b'aria-label="Quantity"' in calculator.data

    created = client.post(f'/api/quotes/{quote_id}/order', json={'customer_id': 'harbor-glass'})
    assert created.status_code == 200, created.get_json()
    order = next(item for item in load_orders() if item['id'] == created.get_json()['order_id'])
    ordered = next(item for item in order['items'] if item.get('spec'))
    assert ordered['pcs'] == 3
    assert ordered['spec']['glass1'] == 'Clear Glass 6mm'
    blocked = client.post('/api/quotes', json={
        'id': quote_id, 'items': [_line(pcs=1, irregular=False)],
        'currency': 'usd', 'project': 'Too late', 'type': 'size', 'tier': 'T2',
    })
    assert blocked.status_code == 400
    assert next(row for row in load_quotes() if row['id'] == quote_id)['project'] == 'Lobby revised'

    client.post('/logout')
    assert login(client, 'admin@oraglass.us').status_code == 302
    draft = _draft(client, [_line(pcs=1, irregular=False)], project='Still draft')
    client.post('/logout')
    assert login(client, 'view@oraglass.us').status_code == 302
    denied = client.post('/api/quotes', json={
        'id': draft['id'], 'items': [_line(pcs=4, irregular=False)],
        'currency': 'usd', 'project': 'Viewer edit', 'type': 'size', 'tier': 'T2',
    })
    assert denied.status_code == 400
    visible = client.get('/api/quotes').get_json()
    assert next(item for item in visible if item['id'] == draft['id'])['can_edit'] is False

    client.post('/logout')
    assert login(client, 'sales@oraglass.us').status_code == 302
    sales = client.post('/api/quotes', json={
        'id': draft['id'], 'items': [_line(pcs=1, irregular=False)],
        'currency': 'usd', 'project': 'Sales edit', 'type': 'size', 'tier': 'T2',
    })
    assert sales.status_code == 200, sales.get_json()
    assert sales.get_json()['id'] == draft['id']
    assert next(row for row in load_quotes() if row['id'] == draft['id'])['edited_by'] == 'sales@oraglass.us'

    client.post('/logout')
    assert login(client, 'other@maple.example').status_code == 302
    assert client.post('/api/quotes', json={
        'id': draft['id'], 'items': [_line(pcs=1, irregular=False)],
        'currency': 'usd', 'project': 'Not mine', 'type': 'size', 'tier': 'T2',
    }).status_code == 400

    client.post('/logout')
    assert login(client, 'boss@harbor.example').status_code == 302
    own = client.post('/api/quotes', json={
        'items': [_line(pcs=1, irregular=False)],
        'currency': 'usd', 'project': 'Own', 'type': 'size', 'tier': 'T2',
    })
    own_id = own.get_json()['id']
    quotes = load_quotes()
    mine = next(row for row in quotes if row['id'] == own_id)
    mine['status'] = 'draft'
    save_quotes(quotes)
    customer_edit = client.post('/api/quotes', json={
        'id': own_id, 'items': [_line(pcs=2, irregular=False)],
        'currency': 'usd', 'project': 'Own edited', 'type': 'size', 'tier': 'T2',
    })
    assert customer_edit.status_code == 200, customer_edit.get_json()
    assert customer_edit.get_json()['id'] == own_id
    assert next(row for row in load_quotes() if row['id'] == own_id)['edited_by'] == 'boss@harbor.example'
    voided = load_quotes()
    row = next(item for item in voided if item['id'] == own_id)
    row['status'] = 'voided'
    save_quotes(voided)
    assert client.post('/api/quotes', json={
        'id': own_id, 'items': [_line(pcs=1, irregular=False)],
        'currency': 'usd', 'project': 'After void', 'type': 'size', 'tier': 'T2',
    }).status_code == 400


def test_a_duplicated_line_is_priced_on_its_own_and_needs_its_own_drawing(client):
    write_user('admin@oraglass.us', 'admin')
    write_user(
        'boss@harbor.example', 'customer', customer_id='harbor-glass', customer_name='Harbor Glass',
        customer_tier='T2', customer_subrole='management',
    )
    assert login(client, 'admin@oraglass.us').status_code == 302
    original = _draft(client, [_line(pcs=2, irregular=True)])
    quote_id = original['id']
    wider = dict(SPEC)
    wider['width'] = 30
    wider['height'] = 20
    saved = client.post('/api/quotes', json={
        'id': quote_id,
        'items': [
            {
                'name': 'Clear Glass 4mm - 24 x 36 in',
                'pcs': 2,
                'spec': SPEC,
                'floor': 'W12',
                'remarks': 'Lobby lite',
                'line_id': 'line-1',
                'line_number': 1,
                'irregular_shape': True,
                'source_filename': 'glass-order.pdf',
            },
            {
                'name': 'Clear Glass 4mm - 30 x 20 in',
                'pcs': 1,
                'spec': wider,
                'floor': 'W13',
                'remarks': 'Lobby lite',
                'line_number': 2,
                'irregular_shape': True,
                'source_filename': 'glass-order.pdf',
            },
        ],
        'currency': 'usd',
        'project': 'Lobby',
        'type': 'size',
        'tier': 'T2',
    })
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()['id'] == quote_id
    stored = next(row for row in load_quotes() if row['id'] == quote_id)
    glass = [row for row in stored['items'] if row.get('spec')]
    assert [row['line_number'] for row in glass] == [1, 2]
    assert glass[0]['line_id'] == 'line-1'
    assert glass[1]['line_id'] and glass[1]['line_id'] != 'line-1'
    assert glass[1]['floor'] == 'W13'
    assert glass[1]['remarks'] == 'Lobby lite'
    assert glass[1]['spec']['glass1'] == 'Clear Glass 4mm'
    assert glass[1]['spec']['width'] == 30
    pricing = __import__('app').PRICING
    tiers = load_tiers()
    assert glass[0]['total'] == reprice_size_line(SPEC, 2, 'T2', 'usd', pricing, tiers)['total']
    assert glass[1]['total'] == reprice_size_line(wider, 1, 'T2', 'usd', pricing, tiers)['total']
    assert glass[0]['total'] != glass[1]['total']
    page = client.get('/quotes')
    assert b'duplicateSizeItem' in page.data
    assert b'duplicateSqfItem' in page.data
    assert b'aria-label="Width"' in page.data
    missing = client.post(f'/api/quotes/{quote_id}/order', data={
        'customer_id': 'harbor-glass',
        'drawing_line-1': (io.BytesIO(b'AC1015'), 'lobby.dwg'),
    }, content_type='multipart/form-data')
    assert missing.status_code == 400
    body = missing.get_json()
    assert body['needs_drawings'] is True
    assert [row['line_id'] for row in body['lines']] == [glass[1]['line_id']]
    created = client.post(f'/api/quotes/{quote_id}/order', data={
        'customer_id': 'harbor-glass',
        'drawing_line-1': (io.BytesIO(b'AC1015'), 'lobby.dwg'),
        f"drawing_{glass[1]['line_id']}": (io.BytesIO(b'other'), 'copy.pdf'),
    }, content_type='multipart/form-data')
    assert created.status_code == 200, created.get_json()
    order = next(row for row in load_orders() if row['id'] == created.get_json()['order_id'])
    drawings = {row['line_id']: row for row in order['drawings']}
    assert set(drawings) == {'line-1', glass[1]['line_id']}
    assert drawings['line-1']['filename'] == 'lobby.dwg'
    assert drawings[glass[1]['line_id']]['filename'] == 'copy.pdf'


def test_changing_a_line_to_silicone_rebuilds_the_name_and_the_price(client):
    from quoting import suggest_sealant
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    sealants = [item['name'] for item in __import__('app').SEALANTS]
    spacers = [item['name'] for item in __import__('app').SPACERS]
    spacer = next(name for name in spacers if 'super' in name.lower() and '16' in name)
    choice = suggest_sealant(spacer, sealants)
    poly = choice['selected']
    silicone = next(name for name in choice['options'] if 'silicone' in name.lower())
    assert 'poly' in poly.lower()
    base = dict(SPEC)
    base.update({
        'glass1': 'Clear Glass 6mm', 'temper1': 'yes',
        'spacer1': spacer, 'sealant1': poly,
        'glass2': 'Clear Glass 6mm', 'temper2': 'yes',
    })
    original = _draft(client, [_line(pcs=1, irregular=False)])
    quote_id = original['id']
    saved = client.post('/api/quotes', json={
        'id': quote_id,
        'items': [{
            'name': 'old name', 'pcs': 1, 'spec': base, 'floor': 'W12', 'remarks': 'Seal',
            'line_number': 1, 'irregular_shape': False,
        }],
        'currency': 'usd', 'project': 'Sealant', 'type': 'size', 'tier': 'T2',
    })
    assert saved.status_code == 200, saved.get_json()
    stored_poly = next(row for row in load_quotes() if row['id'] == quote_id)
    poly_line = next(row for row in stored_poly['items'] if row.get('spec'))
    assert poly_line['spec']['sealant1'] == poly
    assert 'Polysulfide' in poly_line['name']
    assert 'Silicone' not in poly_line['name']
    switched = dict(base)
    switched['sealant1'] = silicone
    edited = client.post('/api/quotes', json={
        'id': quote_id,
        'items': [{
            'name': 'old name', 'pcs': 1, 'spec': switched, 'floor': 'W12', 'remarks': 'Seal',
            'line_number': 1, 'irregular_shape': False,
        }],
        'currency': 'usd', 'project': 'Sealant', 'type': 'size', 'tier': 'T5',
    })
    assert edited.status_code == 200, edited.get_json()
    stored_silicone = next(row for row in load_quotes() if row['id'] == quote_id)
    line = next(row for row in stored_silicone['items'] if row.get('spec'))
    assert line['spec']['sealant1'] == silicone
    assert 'Silicone' in line['name']
    assert 'Polysulfide' not in line['name']
    assert stored_silicone['tier'] == 'T2'
    expected = reprice_size_line(switched, 1, 'T2', 'usd', __import__('app').PRICING, load_tiers())
    assert line['total'] == expected['total']
    assert line['total'] != poly_line['total']


def _save_spec(client, quote_id, spec):
    saved = client.post('/api/quotes', json={
        'id': quote_id,
        'items': [{
            'name': 'stale name with Sealant - 14mm Polyurethane',
            'pcs': 1, 'spec': spec, 'floor': 'W12', 'remarks': 'Gap',
            'line_number': 3, 'irregular_shape': False,
        }],
        'currency': 'usd', 'project': 'Gap', 'type': 'size', 'tier': 'T2',
    })
    assert saved.status_code == 200, saved.get_json()
    stored = next(row for row in load_quotes() if row['id'] == quote_id)
    return next(row for row in stored['items'] if row.get('spec'))


def test_clearing_a_lite_or_spacer_clears_that_gap_and_reprices(client):
    """Lite 3 n/a makes a double. A spacer set to n/a drops its sealant. Choosing it again auto-selects."""
    from production import normalize_igu_spec
    from quoting import suggest_sealant
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    sealants = [item['name'] for item in __import__('app').SEALANTS]
    spacers = [item['name'] for item in __import__('app').SPACERS]
    spacer = next(name for name in spacers if 'super' in name.lower() and '14' in name)
    poly = suggest_sealant(spacer, sealants)['selected']
    assert 'poly' in poly.lower()
    triple = {
        'glass1': 'Clear Glass 6mm', 'temper1': 'n/a',
        'spacer1': spacer, 'sealant1': poly,
        'glass2': 'Clear Glass 6mm', 'temper2': 'n/a',
        'spacer2': spacer, 'sealant2': poly,
        'glass3': 'Clear Glass 4mm', 'temper3': 'n/a',
        'width': 30, 'height': 20, 'unit': 'in',
    }
    quote_id = _draft(client, [_line(pcs=1, irregular=False)])['id']
    pricing = __import__('app').PRICING
    tiers = load_tiers()
    triple_total = reprice_size_line(triple, 1, 'T2', 'usd', pricing, tiers)['total']

    stale_lite = dict(triple)
    stale_lite['glass3'] = 'n/a'
    line = _save_spec(client, quote_id, stale_lite)
    assert line['spec']['glass3'] == ''
    assert line['spec']['spacer2'] == ''
    assert line['spec']['sealant2'] == ''
    assert line['spec']['sealant1'] == poly
    assert line['name'].count('+') == 2
    assert line['name'].count('14mm') == 1
    assert 'Sealant' not in line['name']
    double_total = reprice_size_line(normalize_igu_spec(stale_lite), 1, 'T2', 'usd', pricing, tiers)['total']
    assert line['total'] == double_total
    assert line['total'] != triple_total

    stale_spacer = dict(triple)
    stale_spacer['spacer2'] = 'n/a'
    line = _save_spec(client, quote_id, stale_spacer)
    assert line['spec']['glass3'] == 'Clear Glass 4mm'
    assert line['spec']['spacer2'] == ''
    assert line['spec']['sealant2'] == ''
    assert line['name'].count('14mm') == 1
    assert line['name'].endswith('+4mmClear Glass')
    gap_total = reprice_size_line(normalize_igu_spec(stale_spacer), 1, 'T2', 'usd', pricing, tiers)['total']
    assert line['total'] == gap_total
    assert line['total'] != triple_total
    assert line['total'] != double_total

    single = dict(triple)
    single['glass2'] = ''
    line = _save_spec(client, quote_id, single)
    assert line['spec']['glass2'] == ''
    assert line['spec']['glass3'] == ''
    assert line['spec']['spacer1'] == ''
    assert line['spec']['sealant1'] == ''
    assert line['spec']['spacer2'] == ''
    assert line['spec']['sealant2'] == ''
    assert '+' not in line['name']
    assert '14mm' not in line['name']
    single_total = reprice_size_line(normalize_igu_spec(single), 1, 'T2', 'usd', pricing, tiers)['total']
    assert line['total'] == single_total
    assert line['total'] != double_total

    restored = dict(triple)
    restored['sealant2'] = ''
    line = _save_spec(client, quote_id, restored)
    assert line['spec']['spacer2'] == spacer
    assert line['spec']['sealant2'] == poly
    assert line['name'].count('+') == 4
    assert line['name'].count('14mm') == 2
    assert line['total'] == triple_total


def test_line_numbers_follow_position_after_duplicate_remove_and_add(client):
    """A duplicate does not keep line 3. Saved lines, history, and the PDF are 1, 2, 3…"""
    import pdfplumber
    from pathlib import Path
    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    quote_id = _draft(client, [_line(pcs=1, irregular=False)])['id']
    spec = dict(SPEC)

    def row(number, floor, remarks, pcs=1, line_id=''):
        item = {
            'name': 'Clear Glass 4mm', 'pcs': pcs, 'spec': spec, 'floor': floor,
            'remarks': remarks, 'line_number': number, 'irregular_shape': False,
        }
        if line_id:
            item['line_id'] = line_id
        return item

    saved = client.post('/api/quotes', json={
        'id': quote_id,
        'items': [
            row(1, 'W1', 'First', line_id='line-1'),
            row(3, 'W3', 'Original third', line_id='line-3'),
            row(3, 'W3', 'Copied third', pcs=2),
            row(4, 'W4', 'Fourth'),
        ],
        'currency': 'usd', 'project': 'Numbers', 'type': 'size', 'tier': 'T2',
    })
    assert saved.status_code == 200, saved.get_json()
    stored = next(entry for entry in load_quotes() if entry['id'] == quote_id)
    glass = [item for item in stored['items'] if item.get('spec')]
    assert [item['line_number'] for item in glass] == [1, 2, 3, 4]
    assert glass[1]['line_id'] == 'line-3'
    assert glass[2].get('line_id') != 'line-3'
    assert [item['remarks'] for item in glass] == ['First', 'Original third', 'Copied third', 'Fourth']
    assert glass[2]['pcs'] == 2
    viewed = client.get(f'/api/quotes/{quote_id}')
    assert viewed.status_code == 200, viewed.get_json()
    shown = [item for item in viewed.get_json()['items'] if item.get('spec')]
    assert [item['line_number'] for item in shown] == [1, 2, 3, 4]
    assert [item['remarks'] for item in shown] == ['First', 'Original third', 'Copied third', 'Fourth']
    pdf = client.post('/api/export-quote', json={'id': quote_id})
    assert pdf.status_code == 200, pdf.data[:200]
    with pdfplumber.open(io.BytesIO(pdf.data)) as document:
        text = '\n'.join(page.extract_text() or '' for page in document.pages)
    assert text.index('First') < text.index('Original third') < text.index('Copied third') < text.index('Fourth')
    assert '3\n3' not in text

    removed = client.post('/api/quotes', json={
        'id': quote_id,
        'items': [row(1, 'W1', 'First', line_id='line-1'), row(4, 'W4', 'Fourth')],
        'currency': 'usd', 'project': 'Numbers', 'type': 'size', 'tier': 'T2',
    })
    assert removed.status_code == 200, removed.get_json()
    after_remove = next(entry for entry in load_quotes() if entry['id'] == quote_id)
    assert [item['line_number'] for item in after_remove['items'] if item.get('spec')] == [1, 2]
    assert [item['remarks'] for item in after_remove['items'] if item.get('spec')] == ['First', 'Fourth']

    added = client.post('/api/quotes', json={
        'id': quote_id,
        'items': [row(None, 'W1', 'First'), row(None, 'W9', 'Added')],
        'currency': 'usd', 'project': 'Numbers', 'type': 'size', 'tier': 'T2',
    })
    assert added.status_code == 200, added.get_json()
    after_add = next(entry for entry in load_quotes() if entry['id'] == quote_id)
    assert [item['line_number'] for item in after_add['items'] if item.get('spec')] == [1, 2]

    page = Path('templates/quotes.html').read_text()
    history = Path('templates/quote_history.html').read_text()
    assert 'function renumberLines' in page
    assert 'renumberLines(sizeQuoteItems)' in page
    assert 'renumberLines(quoteItems)' in page
    assert 'nextLineNumber' not in page
    assert 'target="_blank"' in history
    assert 'rel="noopener"' in history


def test_a_thicker_exterior_lite_rebuilds_the_overall_thickness(client):
    """4mm + 20mm + 4mm is 28. A 6mm exterior lite makes 30, on screen and in storage."""
    import documents
    from pathlib import Path
    spec = {
        'glass1': 'Clear Glass 4mm', 'temper1': 'n/a',
        'spacer1': 'Superspacer 20mm / sqf', 'sealant1': '',
        'glass2': 'Clear Glass 4mm', 'temper2': 'n/a',
        'spacer2': '', 'sealant2': '',
        'glass3': '', 'temper3': 'n/a',
        'width': 30, 'height': 40, 'unit': 'in',
    }
    assert documents.overall_thickness_mm(spec) == 28
    assert documents.build_label(spec).startswith('28 (1 1/8") - 4mmClear Glass+20mm')
    thicker = dict(spec, glass1='Clear Glass 6mm')
    assert documents.overall_thickness_mm(thicker) == 30
    label = documents.build_label(thicker)
    assert label.startswith('30 (1 3/16") - 6mmClear Glass+20mm')
    assert documents.component_thickness_mm('Laminated 4mm + 0.76mm PVB + 4mm') == 8.76
    laminated = dict(spec, glass1='Laminated 4mm + 0.76mm PVB + 4mm')
    assert documents.overall_thickness_mm(laminated) == 32.76

    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    quote_id = _draft(client, [_line(pcs=1, irregular=False)])['id']
    saved = client.post('/api/quotes', json={
        'id': quote_id,
        'items': [{
            'name': '28 (1 1/8") - 4mmClear Glass+20mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass',
            'pcs': 1,
            'spec': thicker,
            'floor': 'W28/1',
        }],
        'currency': 'usd', 'project': 'Thickness', 'type': 'size', 'tier': 'T2',
    })
    assert saved.status_code == 200, saved.get_json()
    quotes = load_quotes()
    stored = next(row for row in quotes if row['id'] == quote_id)
    glass = next(item for item in stored['items'] if item.get('spec'))
    assert glass['name'] == label
    glass['name'] = '28 (1 1/8") - 4mmClear Glass+20mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass'
    save_quotes(quotes)
    viewed = client.get(f'/api/quotes/{quote_id}').get_json()
    shown = next(item for item in viewed['items'] if item.get('spec'))
    assert shown['name'].startswith('30 (1 3/16")')
    reloaded = next(row for row in load_quotes() if row['id'] == quote_id)
    assert next(item for item in reloaded['items'] if item.get('spec'))['name'] == label

    from tests.test_production_orders import _company_users
    _company_users(client)
    assert login(client, 'boss@harbor.example').status_code == 302
    # The admin draft is not this customer's quote. Build the order from a company quote.
    company_quote = client.post('/api/quotes', json={
        'items': [{
            'name': '28 (1 1/8") - 4mmClear Glass+20mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass',
            'pcs': 1, 'spec': thicker, 'floor': 'W29/1', 'total': '10.00', 'price_sqf': '10.00',
        }],
        'currency': 'usd', 'project': 'Order thickness', 'type': 'size', 'tier': 'T2',
    })
    assert company_quote.status_code == 200, company_quote.get_json()
    created = client.post(f"/api/quotes/{company_quote.get_json()['id']}/order", json={})
    assert created.status_code == 200, created.get_json()
    order_id = created.get_json()['order_id']
    orders = load_orders()
    order = next(row for row in orders if row['id'] == order_id)
    order['items'][0]['name'] = '28 - 4mmClear Glass+20mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass'
    order['items'][0]['spec'] = dict(thicker)
    save_orders(orders)
    client.post('/logout')
    assert login(client, 'admin@oraglass.us').status_code == 302
    opened = client.get(f'/api/orders/{order_id}').get_json()
    assert opened['items'][0]['name'].startswith('30 (1 3/16")')
    assert next(row for row in load_orders() if row['id'] == order_id)['items'][0]['name'] == label
    edited = client.put(f'/api/orders/{order_id}', json={
        'items': [{
            'name': '28 (1 1/8") - 4mmClear Glass+20mmSuperSpacer with Argon(Polysulfide)+4mmClear Glass',
            'pcs': 2,
            'spec': thicker,
            'floor': 'W29/1',
        }],
        'price_choice': 'apply',
        'customer_note': 'Exterior lite is now 6mm. The overall thickness is 30mm.',
    })
    assert edited.status_code == 200, edited.get_json()
    assert edited.get_json()['items'][0]['name'] == label
    assert next(row for row in load_orders() if row['id'] == order_id)['items'][0]['name'] == label
    page = Path('templates/quotes.html').read_text()
    orders_page = Path('templates/orders.html').read_text()
    orgadata = Path('templates/partials/orgadata_import.html').read_text()
    assert 'function componentThickness' in page
    assert 'total += componentThickness(glass)' in page
    assert 'function orderIguName' in orders_page
    assert 'componentThickness(lite.product)' in orgadata
