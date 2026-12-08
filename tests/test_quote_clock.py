"""Quote history date and time are both America/Vancouver, so evening quotes do not sort into the future."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from storage import correct_quote_clock, load_quotes, quote_created_stamp, save_quotes
from tests.conftest import login, write_user

VANCOUVER = ZoneInfo('America/Vancouver')


def test_an_evening_utc_date_moves_back_to_the_vancouver_day_once():
    """20:44 PT is already the next UTC date. Stored that way, it must show the previous evening."""
    quote = {'id': 34, 'date': '2026-12-08', 'time': '20:44'}
    assert correct_quote_clock(quote) is True
    assert quote['date'] == '2026-12-07'
    assert quote['time'] == '20:44'
    assert quote['date_zone'] == 'America/Vancouver'
    assert correct_quote_clock(quote) is False
    assert quote['date'] == '2026-12-07'

    morning = {'id': 35, 'date': '2026-12-08', 'time': '07:46'}
    assert correct_quote_clock(morning) is True
    assert morning['date'] == '2026-12-08'
    assert morning['time'] == '07:46'

    summer = {'id': 1, 'date': '2026-07-16', 'time': '21:00'}
    assert correct_quote_clock(summer) is True
    assert summer['date'] == '2026-07-15'
    assert summer['time'] == '21:00'


def test_new_quotes_use_vancouver_and_history_sorts_evening_before_the_next_morning(client):
    write_user('admin@oraglass.us', 'admin')
    save_quotes([
        {'id': 33, 'number': 33, 'user': 'admin@oraglass.us', 'project': 'Thirty three',
         'date': '2026-12-08', 'time': '20:08', 'items': [{'total': 1}], 'currency': 'usd', 'type': 'sqf', 'status': 'draft'},
        {'id': 34, 'number': 34, 'user': 'admin@oraglass.us', 'project': 'Thirty four',
         'date': '2026-12-08', 'time': '20:44', 'items': [{'total': 1}], 'currency': 'usd', 'type': 'sqf', 'status': 'draft'},
        {'id': 35, 'number': 35, 'user': 'admin@oraglass.us', 'project': 'Thirty five',
         'date': '2026-12-08', 'time': '07:46', 'items': [{'total': 1}], 'currency': 'usd', 'type': 'sqf', 'status': 'draft'},
    ])
    assert login(client, 'admin@oraglass.us').status_code == 302
    listed = client.get('/api/quotes').get_json()
    by_id = {row['id']: row for row in listed}
    assert by_id[33]['date'] == '2026-12-07'
    assert by_id[33]['time'] == '20:08'
    assert by_id[34]['date'] == '2026-12-07'
    assert by_id[34]['time'] == '20:44'
    assert by_id[35]['date'] == '2026-12-08'
    assert by_id[35]['time'] == '07:46'
    assert [row['id'] for row in listed] == [35, 34, 33]
    again = load_quotes()
    assert next(row for row in again if row['id'] == 34)['date'] == '2026-12-07'

    moment = datetime(2026, 12, 7, 20, 44, tzinfo=VANCOUVER)
    stamp = quote_created_stamp(moment)
    assert stamp == {'date': '2026-12-07', 'time': '20:44', 'date_zone': 'America/Vancouver'}
    utc_evening = moment.astimezone(timezone.utc)
    assert utc_evening.date() == moment.date() + timedelta(days=1)
    saved = client.post('/api/quotes', json={
        'items': [{'name': 'Lite', 'price': 10, 'total': 10}],
        'currency': 'usd', 'project': 'Now', 'type': 'sqf', 'tier': 'T2',
    })
    assert saved.status_code == 200, saved.get_json()
    created = next(row for row in load_quotes() if row['id'] == saved.get_json()['id'])
    now = datetime.now(VANCOUVER)
    assert created['date_zone'] == 'America/Vancouver'
    assert created['date'] == now.date().isoformat()
    assert created['time'] in {now.strftime('%H:%M'), (now - timedelta(minutes=1)).strftime('%H:%M')}
