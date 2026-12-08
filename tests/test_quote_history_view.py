"""Quote history stays one line, and a source file name is not a line remark."""

from pathlib import Path

from storage import save_quotes
from tests.conftest import login, write_user


FILENAME = 'AF.11.0125.MRS.marius.MUNISH - Glass - 2026-11-27-ORA.pdf'


def test_history_list_is_compact_and_details_open_a_new_tab():
    page = Path('templates/quote_history.html').read_text()
    assert '<th>Time</th>' not in page
    assert 'when-time' in page
    assert 'text-overflow:ellipsis' in page
    assert 'more-badge' in page
    assert 'warn-icon' in page
    assert 'more-actions' in page
    assert 'Awaiting re-approval' in page
    assert "quote.type !== 'size'" in page
    assert 'target="_blank"' in page
    assert 'rel="noopener"' in page
    assert 'PO #' in page
    assert 'function showQuoteDetail' not in page


def test_a_source_filename_is_not_stored_or_shown_as_a_line_remark(client):
    from app import _quote_line_views, _stamp_import_lines

    stamped = [
        {'name': 'Glass', 'pcs': 2, 'remarks': FILENAME},
        {'name': 'Glass', 'pcs': 1, 'remarks': 'Lobby lite'},
    ]
    _stamp_import_lines(stamped, FILENAME)
    assert 'remarks' not in stamped[0]
    assert stamped[0]['source_filename'] == FILENAME
    assert stamped[1]['remarks'] == 'Lobby lite'
    assert stamped[1]['source_filename'] == FILENAME

    rows = _quote_line_views({'items': [
        {'name': 'Long IGU', 'pcs': 2, 'remarks': FILENAME, 'source_filename': FILENAME},
        {'kind': 'irregular_surcharge', 'name': 'Irregular shape surcharge', 'pcs': 1},
        {'name': 'Second', 'pcs': 1, 'remarks': 'Edge work', 'source_filename': FILENAME},
    ], 'source_filename': FILENAME})
    assert rows[0]['number'] == 1
    assert rows[0]['remarks'] == ''
    assert rows[1]['number'] == ''
    assert rows[2]['number'] == 2
    assert rows[2]['remarks'] == 'Edge work'

    write_user('admin@oraglass.us', 'admin')
    assert login(client, 'admin@oraglass.us').status_code == 302
    save_quotes([{
        'id': 8,
        'number': 8,
        'user': 'admin@oraglass.us',
        'company': 'Open Windows',
        'project': 'Munish',
        'po': 'PO-44',
        'reference_date': '2026-11-27',
        'notes': 'Person in Charge: Marius',
        'date': '2026-12-08',
        'time': '20:08',
        'status': 'draft',
        'type': 'size',
        'currency': 'usd',
        'source': 'ORGADATA GLASS ORDER',
        'source_filename': FILENAME,
        'source_file': 'stored.pdf',
        'items': [
            {'name': 'Long IGU', 'pcs': 2, 'total': 10, 'remarks': FILENAME, 'source_filename': FILENAME, 'floor': '1'},
            {'name': 'Second', 'pcs': 1, 'total': 4, 'remarks': 'Edge work', 'source_filename': FILENAME, 'floor': '2'},
        ],
    }])
    page = client.get('/quote-history/8')
    assert page.status_code == 200
    visible = page.data.split(b'const quote =')[0]
    assert visible.count(FILENAME.encode()) == 1
    lines = visible.split(b'<tbody>', 1)[1].split(b'</tbody>', 1)[0]
    assert FILENAME.encode() not in lines
    assert b'Edge work' in visible
    assert b'Person in charge' in visible
    assert b'Marius' in visible
    assert b'PO-44' in visible
    assert b'Quote #8' in visible
