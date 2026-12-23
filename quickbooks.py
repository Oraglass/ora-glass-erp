"""QuickBooks Online Accounting API. Tokens stay on the data disk. Secrets stay in the environment."""

import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from billing import TERM_DAYS, invoice_applied, invoice_balance, invoice_status, money
from storage import (
    append_invoice,
    append_payment,
    atomic_write_json,
    data_dir,
    PROVINCES,
    US_STATES,
    load_customers,
    load_invoices,
    load_payments,
    lock_for,
    read_json,
    save_customers,
    save_invoices,
    save_payments,
)

logger = logging.getLogger('ora_glass.quickbooks')

ACCOUNTING_SCOPE = 'com.intuit.quickbooks.accounting'
AUTH_URL = 'https://appcenter.intuit.com/connect/oauth2'
TOKEN_URL = 'https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer'
MINOR_VERSION = '75'
CDC_INTERVAL = 15 * 60
DEFAULT_ITEM = 'Insulated Glass Units'
DEFAULT_IRREGULAR_ITEM = 'Irregular shape surcharge'
DEFAULT_DWG_ITEM = 'DWG drawing creation'
DEFAULT_TAX = 'NON'
TRANSPORT = None
SLEEP = time.sleep
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
RETRY_DELAYS = (1, 2, 4)
US_REALM = '9341456057091137'
CANADA_REALM = '123146408064299'
CANADA_COMPANY_NAME = 'Ora Glass (Canada) Inc'
# Customer id of Ora Glass (Canada) Inc inside the US QuickBooks company.
INTERCOMPANY_QBO_CUSTOMER_ID = '100000001'
CONNECTIONS = (
    ('us', 'Ora Glass Inc', 'usd'),
    ('ca', 'Ora Glass (Canada) Inc', 'cad'),
)
_CURRENT = ContextVar('qbo_connection', default='us')


def connection_label(key):
    """The Ora Glass company name for a QuickBooks connection key."""
    for item_key, label, _currency in CONNECTIONS:
        if item_key == key:
            return label
    return 'QuickBooks'


class QuickBooksError(Exception):
    def __init__(self, message, status=0, sync_conflict=False):
        super().__init__(message)
        self.status = status
        self.sync_conflict = sync_conflict


def _path(name):
    return os.path.join(data_dir(), name)


def _load(name, default):
    path = _path(name)
    with lock_for(path):
        data = read_json(path, default)
    return data


def _save(name, data):
    path = _path(name)
    with lock_for(path):
        atomic_write_json(path, data)


def environment():
    return (os.environ.get('QBO_ENVIRONMENT') or '').strip().lower()


def configured():
    missing = []
    for key in ('QBO_CLIENT_ID', 'QBO_CLIENT_SECRET', 'QBO_REDIRECT_URI', 'QBO_ENVIRONMENT', 'QBO_WEBHOOK_VERIFIER'):
        if not (os.environ.get(key) or '').strip():
            missing.append(key)
    if environment() not in {'', 'sandbox', 'production'}:
        if 'QBO_ENVIRONMENT' not in missing:
            missing.append('QBO_ENVIRONMENT')
    return missing


def api_host():
    override = (os.environ.get('QBO_API_BASE') or '').strip().rstrip('/')
    if override:
        return override
    if environment() == 'production':
        return 'https://quickbooks.api.intuit.com'
    return 'https://sandbox-quickbooks.api.intuit.com'


def _connection_key():
    return _CURRENT.get() or 'us'


@contextmanager
def connection_scope(key):
    token = _CURRENT.set(key if key in {'us', 'ca'} else 'us')
    try:
        yield
    finally:
        _CURRENT.reset(token)


def _read_token_store():
    raw = _load('qbo_tokens.json', {})
    if not isinstance(raw, dict):
        raw = {}
    connections = raw.get('connections')
    if isinstance(connections, dict):
        return raw
    if raw.get('refresh_token') or raw.get('realm_id'):
        legacy = dict(raw)
        legacy.pop('connections', None)
        raw = {'connections': {'us': legacy}}
        _save('qbo_tokens.json', raw)
    else:
        raw = {'connections': {}}
    return raw


def load_tokens():
    store = _read_token_store()
    row = (store.get('connections') or {}).get(_connection_key()) or {}
    return dict(row) if isinstance(row, dict) else {}


def save_tokens(tokens):
    store = _read_token_store()
    connections = store.setdefault('connections', {})
    key = _connection_key()
    if tokens:
        connections[key] = dict(tokens)
    else:
        connections.pop(key, None)
    _save('qbo_tokens.json', store)


def connection_for_realm(realm_id):
    realm_id = str(realm_id or '')
    if not realm_id:
        return None
    if realm_id == US_REALM:
        return 'us'
    if realm_id == CANADA_REALM:
        return 'ca'
    store = _read_token_store()
    for key, row in (store.get('connections') or {}).items():
        if isinstance(row, dict) and str(row.get('realm_id') or '') == realm_id:
            return key
    return None


def disconnect():
    save_tokens({})
    settings = load_settings()
    settings['connection_expired'] = False
    save_settings(settings)
    log('info', f'Disconnected {_connection_key()} from QuickBooks.')


def mark_connection_expired(detail):
    """Drop a revoked or repeatedly rejected connection so an admin can reconnect."""
    save_tokens({})
    settings = load_settings()
    settings['connection_expired'] = True
    save_settings(settings)
    log('error', 'QuickBooks connection expired. Reconnect. ' + detail)


def connection_expired():
    settings = load_settings()
    tokens = load_tokens()
    return bool(settings.get('connection_expired')) and not tokens.get('refresh_token')


def _read_settings_store():
    raw = _load('qbo_settings.json', {})
    if not isinstance(raw, dict):
        raw = {}
    if isinstance(raw.get('connections'), dict):
        return raw
    if raw:
        raw = {'connections': {'us': raw}}
        _save('qbo_settings.json', raw)
    else:
        raw = {'connections': {}}
    return raw


def load_settings():
    store = _read_settings_store()
    data = dict((store.get('connections') or {}).get(_connection_key()) or {})
    data.setdefault('default_item', DEFAULT_ITEM)
    data.setdefault('tax_code', DEFAULT_TAX)
    data.setdefault('extra_items', {})
    return data


def save_settings(settings):
    store = _read_settings_store()
    store.setdefault('connections', {})[_connection_key()] = settings
    _save('qbo_settings.json', store)


_OPEN_WINDOW_NAMES = {'open windows', 'open windows inc'}


def company_for_realm(realm_id):
    """The Ora Glass company that owns this QuickBooks realm. Empty when unknown."""
    realm_id = str(realm_id or '').strip()
    if not realm_id:
        return ''
    if realm_id == US_REALM:
        return 'us'
    if realm_id == CANADA_REALM:
        return 'ca'
    found = connection_for_realm(realm_id)
    return found if found in {'us', 'ca'} else ''


def _open_windows_document(row):
    customer_id = str((row or {}).get('customer_id') or '')
    name = str((row or {}).get('company') or '').strip().casefold()
    return customer_id == 'open-windows' or name in _OPEN_WINDOW_NAMES


def _from_quickbooks(row):
    row = row or {}
    return bool(
        row.get('qbo_origin')
        or row.get('imported')
        or row.get('qbo_id')
        or row.get('source') == 'quickbooks'
    )


def proven_company(row, links=None):
    """The issuing company proved by QuickBooks data already stored here.

    A realm id wins. Open Windows USD invoices that came from QuickBooks and
    have no Canada realm are Ora Glass Inc. Anything else is left unchanged.
    This does not call QuickBooks.
    """
    if not isinstance(row, dict):
        return ''
    realm_company = company_for_realm(row.get('qbo_realm_id'))
    if realm_company:
        return realm_company
    link_realm = ''
    link_connection = ''
    qbo_id = str(row.get('qbo_id') or '')
    erp_id = str(row.get('id') or '')
    if qbo_id and links:
        for link in links:
            if not isinstance(link, dict) or link.get('kind') not in {'invoice', 'credit'}:
                continue
            if str(link.get('qbo_id') or '') != qbo_id:
                continue
            if erp_id and str(link.get('erp_id') or '') not in {'', erp_id}:
                continue
            link_realm = company_for_realm(link.get('realm_id'))
            if link_realm:
                return link_realm
            connection = link.get('connection') or 'us'
            if connection in {'us', 'ca'}:
                link_connection = connection
            break
    currency = str(row.get('currency') or '').lower()
    if _open_windows_document(row) and currency == 'usd' and _from_quickbooks(row):
        return 'us'
    return link_connection


def correct_invoice_issuers(invoices, links=None):
    """Rewrite a stale issuer when stored QuickBooks data proves the company.

    Returns True when a row changed. Does not read or write files, and does not
    call QuickBooks.
    """
    if links is None:
        links = load_links()
    changed = False
    for invoice in invoices or []:
        if not isinstance(invoice, dict):
            continue
        wanted = proven_company(invoice, links)
        if not wanted:
            continue
        stored = str(invoice.get('issuer') or '').strip().lower()
        if stored == wanted:
            continue
        invoice['issuer'] = wanted
        changed = True
    return changed


def _wrong_canada_open_windows(row):
    """Customer 2 in the Canada company is not Open Windows Inc."""
    return (
        isinstance(row, dict)
        and row.get('kind') == 'customer'
        and (row.get('connection') or 'us') == 'ca'
        and str(row.get('qbo_id') or '') == '2'
        and str(row.get('erp_id') or '') == 'open-windows'
    )


def drop_wrong_canada_open_windows_link(announce=False):
    """Forget the Canada link of QuickBooks customer 2 to open-windows."""
    rows = _load('qbo_links.json', [])
    if not isinstance(rows, list):
        rows = []
    kept = [row for row in rows if not _wrong_canada_open_windows(row)]
    if len(kept) == len(rows):
        return False
    _save('qbo_links.json', kept)
    if announce:
        with connection_scope('ca'):
            log(
                'info',
                'Removed QuickBooks customer 2 from Open Windows on the Canada company. '
                'That id is not Open Windows Inc. Link it on the Ora Glass Inc card, realm 9341456057091137.',
            )
    return True


def load_links():
    data = _load('qbo_links.json', [])
    return data if isinstance(data, list) else []


def save_links(rows):
    _save('qbo_links.json', rows)


def load_log():
    data = _load('qbo_log.json', [])
    return data if isinstance(data, list) else []


def log(level, message):
    rows = load_log()
    entry = {
        'at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'level': level,
        'message': message,
        'connection': _connection_key(),
        'realm_id': str((load_tokens() or {}).get('realm_id') or ''),
    }
    rows.append(entry)
    _save('qbo_log.json', rows[-200:])
    settings = load_settings()
    local = list(settings.get('log') or [])
    local.append(entry)
    settings['log'] = local[-50:]
    settings['last_sync'] = entry['at']
    save_settings(settings)


CANADA_PROVINCES = {'AB', 'BC', 'MB', 'NB', 'NL', 'NS', 'NT', 'NU', 'ON', 'PE', 'QC', 'SK', 'YT'}
FX_FETCH = None


def is_canadian(customer):
    """A selling customer in Canada. The Canada books company itself is not one."""
    if not isinstance(customer, dict) or customer.get('books_entity'):
        return False
    country = str(customer.get('country') or '').strip().lower()
    if country in {'canada', 'ca'}:
        return True
    if country in {'united states', 'usa', 'us', 'united states of america'}:
        return False
    blob = ' '.join([
        str(customer.get('address') or ''),
        str(customer.get('city') or ''),
        str(customer.get('state') or ''),
    ]).lower()
    if 'canada' in blob:
        return True
    return str(customer.get('state') or '').strip().upper() in CANADA_PROVINCES


def _payment_connection(payment):
    invoices = {row.get('id'): row for row in load_invoices()}
    for allocation in (payment or {}).get('allocations') or []:
        if allocation.get('target_type') != 'invoice':
            continue
        invoice = invoices.get(allocation.get('target_id'))
        if invoice and invoice.get('issuer'):
            return invoice.get('issuer')
    if str((payment or {}).get('currency') or '').lower() == 'cad':
        return 'ca'
    return 'us'


def fetch_fx_rate(day):
    """CAD per 1 USD from the Bank of Canada. Uses the latest business day on or before day."""
    if isinstance(day, datetime):
        day = day.date()
    start = day - timedelta(days=14)
    url = (
        'https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json'
        f'?start_date={start.isoformat()}&end_date={day.isoformat()}'
    )
    if FX_FETCH is not None:
        data = FX_FETCH(url)
    else:
        request = urllib.request.Request(url, headers={'Accept': 'application/json'}, method='GET')
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read().decode() or '{}')
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise QuickBooksError('Bank of Canada did not return an exchange rate.') from exc
    usable = [
        row for row in (data.get('observations') or [])
        if (row.get('FXUSDCAD') or {}).get('v')
    ]
    if not usable:
        raise QuickBooksError('No Bank of Canada USD/CAD rate is available.')
    last = usable[-1]
    return float(last['FXUSDCAD']['v']), last.get('d') or day.isoformat()


def cad_to_usd(amount, rate):
    if not rate:
        raise QuickBooksError('Exchange rate must be greater than zero.')
    return round(float(amount) / float(rate), 2)


def match_intercompany_customer():
    """Find Ora Glass (Canada) Inc in the US QuickBooks company. Never creates or deletes it."""
    with connection_scope('us'):
        if not connected():
            return ''
        settings = load_settings()
        if settings.get('intercompany_qbo_id'):
            return str(settings['intercompany_qbo_id'])
        safe = CANADA_COMPANY_NAME.replace("'", "\\'")
        found = query(f"select * from Customer where DisplayName = '{safe}'")
        if not found:
            log('error', 'Ora Glass (Canada) Inc is not a customer in the US QuickBooks company yet.')
            return INTERCOMPANY_QBO_CUSTOMER_ID
        qbo_id = str(found[0].get('Id'))
        settings = load_settings()
        settings['intercompany_qbo_id'] = qbo_id
        save_settings(settings)
        return qbo_id


def remember_intercompany_customer(qbo_id):
    qbo_id = str(qbo_id or '').strip()
    if not qbo_id:
        raise QuickBooksError('Enter the QuickBooks customer id for Ora Glass (Canada) Inc.')
    with connection_scope('us'):
        settings = load_settings()
        settings['intercompany_qbo_id'] = qbo_id
        save_settings(settings)
        log('info', f'Matched Ora Glass (Canada) Inc to QuickBooks customer {qbo_id}.')
    return qbo_id


def create_intercompany_customer():
    """Create the Canada company as a customer of the US QuickBooks company. Admin action only."""
    with connection_scope('us'):
        if not connected():
            raise QuickBooksError('The US QuickBooks company is not connected.')
        settings = load_settings()
        if settings.get('intercompany_qbo_id'):
            return str(settings['intercompany_qbo_id'])
        safe = CANADA_COMPANY_NAME.replace("'", "\\'")
        found = query(f"select * from Customer where DisplayName = '{safe}'")
        if found:
            qbo_id = str(found[0].get('Id'))
        else:
            data = _post_entity('customer', {
                'DisplayName': CANADA_COMPANY_NAME,
                'CompanyName': CANADA_COMPANY_NAME,
                'CurrencyRef': {'value': 'USD'},
            })
            remote = data.get('Customer') or {}
            qbo_id = str(remote.get('Id') or '')
            if not qbo_id:
                raise QuickBooksError('QuickBooks did not return the new customer.')
            log('info', 'Created Ora Glass (Canada) Inc as a customer in the US QuickBooks company.')
        settings = load_settings()
        settings['intercompany_qbo_id'] = qbo_id
        save_settings(settings)
        return qbo_id


def any_connection_expired():
    for key, _label, _currency in CONNECTIONS:
        with connection_scope(key):
            if connection_expired():
                return True
    return False


def connected():
    tokens = load_tokens()
    return bool(tokens.get('refresh_token') and tokens.get('realm_id') and not configured())


def any_connected():
    for key, _label, _currency in CONNECTIONS:
        with connection_scope(key):
            if connected():
                return True
    return False


def find_link(kind, erp_id=None, qbo_id=None):
    key = _connection_key()
    for row in load_links():
        if row.get('kind') != kind:
            continue
        if (row.get('connection') or 'us') != key:
            continue
        if erp_id is not None and str(row.get('erp_id')) == str(erp_id):
            return row
        if qbo_id is not None and str(row.get('qbo_id')) == str(qbo_id):
            return row
    return None


def upsert_link(kind, erp_id, qbo_id, sync_token, origin, realm_id=None, qbo_currency=None):
    key = _connection_key()
    rows = load_links()
    for row in rows:
        if row.get('kind') != kind or (row.get('connection') or 'us') != key:
            continue
        if str(row.get('erp_id')) == str(erp_id) or str(row.get('qbo_id')) == str(qbo_id):
            row['erp_id'] = str(erp_id)
            row['qbo_id'] = str(qbo_id)
            row['sync_token'] = str(sync_token or '0')
            row['origin'] = origin or row.get('origin') or 'erp'
            row['connection'] = key
            if realm_id:
                row['realm_id'] = str(realm_id)
            if qbo_currency:
                row['qbo_currency'] = str(qbo_currency).lower()
            save_links(rows)
            return row
    record = {
        'kind': kind,
        'connection': key,
        'erp_id': str(erp_id),
        'qbo_id': str(qbo_id),
        'sync_token': str(sync_token or '0'),
        'origin': origin or 'erp',
    }
    if realm_id:
        record['realm_id'] = str(realm_id)
    if qbo_currency:
        record['qbo_currency'] = str(qbo_currency).lower()
    rows.append(record)
    save_links(rows)
    return record


def _card(key, label, currency):
    with connection_scope(key):
        tokens = load_tokens()
        settings = load_settings()
        missing = configured()
        return {
            'key': key,
            'label': label,
            'currency': currency,
            'connected': bool(tokens.get('refresh_token') and tokens.get('realm_id') and not missing),
            'company_name': tokens.get('company_name') or '',
            'realm_id': tokens.get('realm_id') or '',
            'environment': environment(),
            'last_sync': settings.get('last_sync') or '',
            'last_cdc': settings.get('last_cdc') or '',
            'last_cdc_error': settings.get('last_cdc_error') or '',
            'last_webhook': settings.get('last_webhook') or '',
            'last_webhook_error': settings.get('last_webhook_error') or '',
            'default_item': settings.get('default_item') or DEFAULT_ITEM,
            'irregular_item': settings.get('irregular_item') or DEFAULT_IRREGULAR_ITEM,
            'dwg_item': settings.get('dwg_item') or DEFAULT_DWG_ITEM,
            'tax_code': settings.get('tax_code') or DEFAULT_TAX,
            'province_tax': dict(settings.get('province_tax') or {}),
            'tax_exempt_code': settings.get('tax_exempt_code') or '',
            'gst_number': settings.get('gst_number') or '',
            'tax_codes': _tax_code_choices(settings),
            'automated_sales_tax': detect_automated_sales_tax(settings) if key == 'us' else False,
            'state_tax': dict(settings.get('state_tax') or {}) if key == 'us' else {},
            'states': [{'code': code, 'name': name} for code, name in US_STATES] if key == 'us' else [],
            'provinces': [
                {'code': code, 'name': name, 'regime': regime}
                for code, name, regime in PROVINCES
            ] if key == 'ca' else [],
            'extra_items': settings.get('extra_items') or {},
            'connection_expired': connection_expired(),
            'intercompany_qbo_id': settings.get('intercompany_qbo_id') or '',
            'log': list(reversed((settings.get('log') or [])[-20:])),
            'erp_customers': _erp_customers(),
        }


def status_view():
    drop_wrong_canada_open_windows_link(announce=True)
    missing = configured()
    cards = [_card(key, label, currency) for key, label, currency in CONNECTIONS]
    us = next(card for card in cards if card['key'] == 'us')
    view = dict(us)
    view.update({
        'configured': not missing,
        'missing': missing,
        'connections': cards,
        'connection_expired': any(card['connection_expired'] for card in cards),
        'weekly_import': weekly_import_view(),
        'pending': pending_view(),
    })
    return view


def authorize_url(state):
    missing = configured()
    if missing:
        raise QuickBooksError('QuickBooks is not configured: ' + ', '.join(missing))
    query = urllib.parse.urlencode({
        'client_id': os.environ['QBO_CLIENT_ID'].strip(),
        'response_type': 'code',
        'scope': ACCOUNTING_SCOPE,
        'redirect_uri': os.environ['QBO_REDIRECT_URI'].strip(),
        'state': state,
    })
    return AUTH_URL + '?' + query


def _basic_auth():
    raw = (os.environ.get('QBO_CLIENT_ID') or '').strip() + ':' + (os.environ.get('QBO_CLIENT_SECRET') or '').strip()
    return 'Basic ' + base64.b64encode(raw.encode()).decode()


def _header(headers, name):
    if not headers:
        return ''
    wanted = name.lower().replace('-', '_')
    for key, value in headers.items():
        if str(key).lower().replace('-', '_') == wanted:
            return str(value or '')
    return ''


def _retry_delay(headers, attempt):
    raw = _header(headers, 'retry-after')
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]


def _token_url(url):
    token = os.environ.get('QBO_TOKEN_URL') or TOKEN_URL
    return url.split('?', 1)[0] == token.split('?', 1)[0]


def _http_once(method, url, headers, body):
    if TRANSPORT is not None:
        return TRANSPORT(method, url, headers, body)
    data = body if isinstance(body, bytes) or body is None else body.encode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read()
            return response.status, dict(response.headers), payload
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


def _send(method, url, headers, body, retry_auth=True):
    """Retry transient failures. On an API 401, refresh once and retry the request once."""
    headers = dict(headers or {})
    attempt = 0
    auth_retried = False
    while True:
        try:
            status, resp_headers, raw = _http_once(method, url, headers, body)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt >= 3:
                raise QuickBooksError(f'QuickBooks network error: {exc}') from exc
            SLEEP(RETRY_DELAYS[attempt])
            attempt += 1
            continue
        tid = _header(resp_headers, 'intuit_tid')
        if status == 401 and retry_auth and not _token_url(url):
            if auth_retried:
                detail = f'401 after refresh. intuit_tid={tid}' if tid else '401 after refresh.'
                mark_connection_expired(detail)
                raise QuickBooksError('QuickBooks connection expired. Reconnect.', status=401)
            auth_retried = True
            tokens = ensure_access_token(force=True)
            headers['Authorization'] = 'Bearer ' + tokens['access_token']
            continue
        if status in RETRYABLE_STATUS and attempt < 3:
            SLEEP(_retry_delay(resp_headers, attempt))
            attempt += 1
            continue
        if status >= 400 and tid:
            log('error', f'QuickBooks error {status}. intuit_tid={tid}')
        return status, resp_headers, raw


def _json_call(method, url, headers, payload):
    encoded = None if payload is None else json.dumps(payload).encode()
    headers = dict(headers)
    if encoded is not None:
        headers['Content-Type'] = 'application/json'
    status, _headers, raw = _send(method, url, headers, encoded)
    try:
        data = json.loads(raw.decode() or '{}')
    except json.JSONDecodeError:
        data = {'raw': (raw or b'')[:500].decode(errors='replace')}
    if status >= 400:
        fault = ((data.get('Fault') or {}).get('Error') or [{}])[0]
        code = str(fault.get('code') or '')
        message = fault.get('Message') or fault.get('Detail') or data.get('error') or 'QuickBooks request failed'
        tid = _header(_headers, 'intuit_tid')
        if tid and 'intuit_tid=' not in str(message):
            message = f'{message} intuit_tid={tid}'
        raise QuickBooksError(str(message), status=status, sync_conflict=code == '5010')
    return data


def exchange_code(code, realm_id):
    form = urllib.parse.urlencode({
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': os.environ['QBO_REDIRECT_URI'].strip(),
    }).encode()
    status, _headers, raw = _send('POST', os.environ.get('QBO_TOKEN_URL') or TOKEN_URL, {
        'Authorization': _basic_auth(),
        'Accept': 'application/json',
        'Content-Type': 'application/x-www-form-urlencoded',
    }, form, retry_auth=False)
    data = json.loads(raw.decode() or '{}')
    if status >= 400:
        raise QuickBooksError(data.get('error_description') or 'QuickBooks did not accept the authorization code.', status)
    tokens = _store_token_response(data, realm_id)
    info = api_get(f"/v3/company/{realm_id}/companyinfo/{realm_id}")
    company = ((info.get('CompanyInfo') or {}).get('CompanyName')) or ''
    tokens['company_name'] = company
    save_tokens(tokens)
    settings = load_settings()
    settings['last_cdc'] = _now()
    settings['connection_expired'] = False
    save_settings(settings)
    log('info', f'Connected to {company or realm_id}.')
    return tokens


def _store_token_response(data, realm_id):
    tokens = load_tokens()
    tokens.update({
        'access_token': data.get('access_token') or '',
        'refresh_token': data.get('refresh_token') or tokens.get('refresh_token') or '',
        'expires_at': time.time() + int(data.get('expires_in') or 3600),
        'realm_id': str(realm_id or tokens.get('realm_id') or ''),
        'token_type': data.get('token_type') or 'bearer',
    })
    save_tokens(tokens)
    return tokens


def ensure_access_token(force=False):
    tokens = load_tokens()
    if not tokens.get('refresh_token') or not tokens.get('realm_id'):
        raise QuickBooksError('QuickBooks is not connected.')
    if not force and float(tokens.get('expires_at') or 0) - 60 > time.time() and tokens.get('access_token'):
        return tokens
    form = urllib.parse.urlencode({
        'grant_type': 'refresh_token',
        'refresh_token': tokens['refresh_token'],
    }).encode()
    status, resp_headers, raw = _send('POST', os.environ.get('QBO_TOKEN_URL') or TOKEN_URL, {
        'Authorization': _basic_auth(),
        'Accept': 'application/json',
        'Content-Type': 'application/x-www-form-urlencoded',
    }, form, retry_auth=False)
    try:
        data = json.loads(raw.decode() or '{}')
    except json.JSONDecodeError:
        data = {}
    if status >= 400:
        tid = _header(resp_headers, 'intuit_tid')
        detail = data.get('error') or data.get('error_description') or f'HTTP {status}'
        if data.get('error') == 'invalid_grant' or status == 401:
            suffix = f' intuit_tid={tid}' if tid else ''
            mark_connection_expired(f'{detail}.{suffix}')
            raise QuickBooksError('QuickBooks connection expired. Reconnect.', status)
        message = data.get('error_description') or 'QuickBooks refused to refresh the connection.'
        if tid:
            message = f'{message} intuit_tid={tid}'
            log('error', message)
        raise QuickBooksError(message, status)
    tokens = _store_token_response(data, tokens.get('realm_id'))
    log('info', 'Refreshed the QuickBooks access token.')
    return tokens


def _auth_headers():
    tokens = ensure_access_token()
    return {
        'Authorization': 'Bearer ' + tokens['access_token'],
        'Accept': 'application/json',
    }, tokens['realm_id']


def api_get(path):
    headers, _realm = _auth_headers()
    joiner = '&' if '?' in path else '?'
    return _json_call('GET', api_host() + path + joiner + 'minorversion=' + MINOR_VERSION, headers, None)


def api_post(path, payload):
    headers, _realm = _auth_headers()
    joiner = '&' if '?' in path else '?'
    return _json_call('POST', api_host() + path + joiner + 'minorversion=' + MINOR_VERSION, headers, payload)


def query(statement):
    headers, realm = _auth_headers()
    url = api_host() + f'/v3/company/{realm}/query?' + urllib.parse.urlencode({
        'query': statement,
        'minorversion': MINOR_VERSION,
    })
    data = _json_call('GET', url, headers, None)
    response = data.get('QueryResponse') or {}
    for key, value in response.items():
        if isinstance(value, list):
            return value
    return []


def query_all(statement, page_size=1000):
    """Every row for a query. QuickBooks returns at most 1000 rows per request."""
    rows = []
    start = 1
    for _page in range(50):
        page = query(f'{statement} STARTPOSITION {start} MAXRESULTS {page_size}')
        rows.extend(page)
        if len(page) < page_size:
            return rows
        start += page_size
    return rows


def _entity_path(name):
    return {
        'Customer': 'customer',
        'Invoice': 'invoice',
        'Payment': 'payment',
        'CreditMemo': 'creditmemo',
        'Item': 'item',
        'Term': 'term',
    }[name]


def _normalize_name(value):
    import customer_accounts
    return customer_accounts.company_identity_key(value)


def names_match(left, right):
    import customer_accounts
    if _normalize_name(left) and _normalize_name(left) == _normalize_name(right):
        return True
    a = customer_accounts.company_name_key(left)
    b = customer_accounts.company_name_key(right)
    if not a or not b:
        return False
    if a == b:
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 8 and (long == short or long.startswith(short + ' '))


def _canada_books_match(name, customers):
    """The US QuickBooks customer for Ora Glass Canada belongs on the books record."""
    import customer_accounts
    if _connection_key() != 'us' or not customer_accounts.is_canada_books_name(name):
        return ''
    for customer_id, customer in customers.items():
        if customer_accounts.is_canada_books_customer(customer_id, customer):
            return customer_id
    return ''


def suggest_match(qbo_customer, customers):
    email = (((qbo_customer.get('PrimaryEmailAddr') or {}).get('Address')) or '').strip().lower()
    name = qbo_customer.get('DisplayName') or qbo_customer.get('CompanyName') or ''
    books_id = _canada_books_match(name, customers)
    if books_id:
        return books_id, 'name'
    for customer_id, customer in customers.items():
        if email and (customer.get('email') or '').strip().lower() == email:
            return customer_id, 'email'
        if names_match(name, customer.get('name') or ''):
            return customer_id, 'name'
    return '', ''


def preview_import():
    rows = query('select * from Customer maxresults 1000')
    customers = load_customers()
    preview = []
    for row in rows:
        customer_id, reason = suggest_match(row, customers)
        currency = str((row.get('CurrencyRef') or {}).get('value') or ('CAD' if _connection_key() == 'ca' else 'USD')).lower()
        preview.append({
            'qbo_id': str(row.get('Id')),
            'name': row.get('DisplayName') or '',
            'email': ((row.get('PrimaryEmailAddr') or {}).get('Address')) or '',
            'currency': currency if currency in {'usd', 'cad'} else 'usd',
            'open_balance': money(row.get('Balance')),
            'sync_token': str(row.get('SyncToken') or '0'),
            'suggested_customer_id': customer_id,
            'match_reason': reason,
            'action': 'link' if customer_id else 'create',
        })
    _save(f'qbo_import_preview_{_connection_key()}.json', preview)
    log('info', f'Prepared an import of {len(preview)} QuickBooks customers.')
    return preview


def _clean_address(value):
    """Same comma cleanup as a printed address. Sending it to QuickBooks does not rewrite the ERP record."""
    import documents
    return documents.normalize_address_part(value)


def _customer_from_qbo(row, customer_id, tier='T2'):
    currency = str((row.get('CurrencyRef') or {}).get('value') or ('CAD' if _connection_key() == 'ca' else 'USD')).lower()
    if currency not in {'usd', 'cad'}:
        currency = 'usd'
    address = row.get('BillAddr') or {}
    term = (row.get('SalesTermRef') or {}).get('name') or 'Net 30'
    if term not in TERM_DAYS:
        term = 'Net 30'
    return {
        'id': customer_id,
        'name': row.get('DisplayName') or row.get('CompanyName') or customer_id,
        'domain': '',
        'address': _clean_address(address.get('Line1')),
        'city': _clean_address(address.get('City')),
        'state': _clean_address(address.get('CountrySubDivisionCode')),
        'zip': _clean_address(address.get('PostalCode')),
        'phone': ((row.get('PrimaryPhone') or {}).get('FreeFormNumber')) or '',
        'email': ((row.get('PrimaryEmailAddr') or {}).get('Address')) or '',
        'country': 'Canada' if _connection_key() == 'ca' else 'United States',
        'credit_approved': False,
        'credit_limit': 0,
        'credit_currency': currency,
        'payment_terms': term,
        'payment_terms_days': TERM_DAYS[term],
        'tier': tier,
        'status': 'active',
        'kind': 'account',
        'qbo_origin': True,
    }


def _erp_customers():
    rows = [
        {'id': customer_id, 'name': (customer or {}).get('name') or customer_id}
        for customer_id, customer in load_customers().items()
    ]
    rows.sort(key=lambda row: (row['name'].lower(), row['id']))
    return rows


def customer_label(row):
    """The company name QuickBooks shows. Never the contact's GivenName or FamilyName."""
    if not isinstance(row, dict):
        return ''
    for key in ('DisplayName', 'CompanyName', 'FullyQualifiedName'):
        value = str(row.get(key) or '').strip()
        if value:
            return value
    return ''


def _active_realm():
    """Realm stored on this card. Refuses a card connected to the other company."""
    tokens = ensure_access_token()
    realm = str(tokens.get('realm_id') or '')
    key = _connection_key()
    if not realm:
        raise QuickBooksError('QuickBooks is not connected.')
    if key == 'us' and realm == CANADA_REALM:
        raise QuickBooksError(
            'The Ora Glass Inc card is connected to the Canada QuickBooks company. '
            'Reconnect it to realm 9341456057091137.'
        )
    if key == 'ca' and realm == US_REALM:
        raise QuickBooksError(
            'The Canada card is connected to the US QuickBooks company. '
            'Reconnect it to realm 123146408064299.'
        )
    store = _read_token_store()
    other = 'ca' if key == 'us' else 'us'
    other_realm = str(((store.get('connections') or {}).get(other) or {}).get('realm_id') or '')
    if other_realm and other_realm == realm:
        raise QuickBooksError(
            f'Both QuickBooks cards are connected to realm {realm}. '
            'Reconnect each card to its own company before linking.'
        )
    return realm


def unlink_customer(customer_id):
    """Remove this card's QuickBooks link for one ERP company. Does not delete QuickBooks data."""
    customer_id = str(customer_id or '').strip()
    customers = load_customers()
    if customer_id not in customers:
        raise QuickBooksError('That ERP company does not exist.')
    realm = ''
    try:
        realm = _active_realm()
    except QuickBooksError:
        realm = str(load_tokens().get('realm_id') or '')
    key = _connection_key()
    rows = load_links()
    kept = []
    removed = None
    for row in rows:
        if (
            row.get('kind') == 'customer'
            and (row.get('connection') or 'us') == key
            and str(row.get('erp_id') or '') == customer_id
        ):
            removed = row
            continue
        kept.append(row)
    if not removed:
        raise QuickBooksError('That company is not linked on this card.')
    save_links(kept)
    qbo_id = str(removed.get('qbo_id') or '')
    still = any(
        row.get('kind') == 'customer'
        and str(row.get('erp_id') or '') == customer_id
        and str(row.get('qbo_id') or '') == qbo_id
        for row in kept
    )
    if not still and str(customers[customer_id].get('qbo_id') or '') == qbo_id:
        customers[customer_id].pop('qbo_id', None)
        save_customers(customers)
    company = customers[customer_id].get('name') or customer_id
    where = f', realm {realm}' if realm else ''
    log('info', f'Unlinked QuickBooks customer {qbo_id}{where} from {company} ({customer_id}).')
    return {'qbo_id': qbo_id, 'customer_id': customer_id, 'company': company, 'realm_id': realm}


def link_customer(qbo_id, customer_id):
    """Attach one QuickBooks customer to an existing ERP company. Does not import documents."""
    if not connected():
        raise QuickBooksError('QuickBooks is not connected.')
    qbo_id = str(qbo_id or '').strip()
    customer_id = str(customer_id or '').strip()
    if not qbo_id.isdigit():
        raise QuickBooksError('Enter the QuickBooks customer id.')
    drop_wrong_canada_open_windows_link(announce=True)
    if _connection_key() == 'ca' and qbo_id == '2' and customer_id == 'open-windows':
        raise QuickBooksError(
            'QuickBooks customer 2 on the Canada company is not Open Windows Inc. '
            'Link Open Windows on the Ora Glass Inc card, realm 9341456057091137.'
        )
    customers = load_customers()
    if customer_id not in customers:
        raise QuickBooksError('That ERP company does not exist.')
    remote = _customer_record(qbo_id)
    qbo_id = str(remote.get('Id'))
    realm = remote.get('realm_id') or _active_realm()
    upsert_link(
        'customer', customer_id, qbo_id, remote.get('SyncToken'), 'qbo',
        realm_id=realm, qbo_currency=(remote.get('CurrencyRef') or {}).get('value'),
    )
    for other_id, other in customers.items():
        if other_id != customer_id and str(other.get('qbo_id') or '') == qbo_id:
            other.pop('qbo_id', None)
    customers[customer_id]['qbo_id'] = qbo_id
    import customer_accounts
    customer_accounts.remember_qbo_id(customers[customer_id], _connection_key(), qbo_id)
    save_customers(customers)
    drain_pending(qbo_id)
    name = customer_label(remote) or qbo_id
    company = customers[customer_id].get('name') or customer_id
    log('info', f'Linked QuickBooks customer {name} (id {qbo_id}, realm {realm}) to {company} ({customer_id}).')
    return {'qbo_id': qbo_id, 'customer_id': customer_id, 'name': name, 'company': company, 'realm_id': realm}


def _link_needed_message(customer, key=None):
    """Tell the admin which QuickBooks company still needs this customer linked."""
    name = str((customer or {}).get('name') or 'That customer').strip() or 'That customer'
    if key in {'us', 'ca'}:
        where = connection_label(key)
        return (
            f'{name} is not linked on {where}. '
            'Link the customer on the QuickBooks page (/quickbooks), then import again.'
        )
    return (
        f'{name} is not linked on Ora Glass Inc or Ora Glass (Canada) Inc. '
        'Link the customer on the QuickBooks page (/quickbooks), then import again.'
    )


def _relink_needed_message(customer, key):
    name = str((customer or {}).get('name') or 'That customer').strip() or 'That customer'
    where = connection_label(key if key in {'us', 'ca'} else _connection_key())
    return (
        f'{name} needs to be linked again on {where}. '
        'Link the customer on the QuickBooks page (/quickbooks), then import again.'
    )


def _customer_link_matches(remote, customer):
    """True when the QuickBooks customer name matches the ERP company."""
    erp_name = str((customer or {}).get('name') or '')
    for value in (
        customer_label(remote),
        (remote or {}).get('DisplayName'),
        (remote or {}).get('CompanyName'),
        (remote or {}).get('FullyQualifiedName'),
    ):
        if names_match(value, erp_name):
            return True
    return False


def confirm_customer_link(row):
    """Return a customer link that belongs on this connected company.

    A blank or stale realm is repaired only when the linked QuickBooks customer
    exists on the active company and matches the ERP customer. A realm that
    belongs to the other Ora Glass company is never rewritten.
    """
    if not isinstance(row, dict) or row.get('kind') != 'customer':
        return None
    key = _connection_key()
    if (row.get('connection') or 'us') != key:
        return None
    erp_id = str(row.get('erp_id') or '')
    customer = load_customers().get(erp_id)
    if not customer:
        return None
    realm = _active_realm()
    stored = str(row.get('realm_id') or '').strip()
    if stored == realm:
        return row
    stored_company = company_for_realm(stored)
    if stored_company and stored_company != key:
        log(
            'error',
            f'{erp_id} is linked to QuickBooks id {row.get("qbo_id")} on realm {stored}, '
            f'which is not {connection_label(key)}. Link that customer again on the QuickBooks page.',
        )
        return None
    qbo_id = str(row.get('qbo_id') or '')
    try:
        remote = _customer_record(qbo_id)
    except QuickBooksError as exc:
        log(
            'error',
            f'{erp_id} is linked to QuickBooks id {qbo_id} without a confirmed realm {realm}. {exc}',
        )
        return None
    if str(remote.get('Id') or '') != qbo_id or str(remote.get('realm_id') or '') != realm:
        return None
    if not _customer_link_matches(remote, customer):
        log(
            'error',
            f'QuickBooks customer {customer_label(remote) or qbo_id} (id {qbo_id}, realm {realm}) '
            f'does not match {customer.get("name") or erp_id}. '
            'Link that customer again on the QuickBooks page.',
        )
        return None
    repaired = upsert_link(
        'customer', erp_id, qbo_id, remote.get('SyncToken') or row.get('sync_token'),
        row.get('origin') or 'qbo', realm_id=realm,
        qbo_currency=(remote.get('CurrencyRef') or {}).get('value'),
    )
    log(
        'info',
        f'Confirmed QuickBooks customer {customer_label(remote) or qbo_id} '
        f'(id {qbo_id}, realm {realm}) for {customer.get("name") or erp_id}.',
    )
    return repaired


def import_linked_history():
    """Pull the full invoice, credit memo, and payment history for customers linked on this company.

    A QuickBooks document that is already stored is left as it is.
    """
    if not connected():
        raise QuickBooksError('QuickBooks is not connected.')
    drop_wrong_canada_open_windows_link(announce=True)
    from app import reconcile_duplicate_customers
    reconcile_duplicate_customers()
    realm = _active_realm()
    seen = []
    for row in load_links():
        if row.get('kind') != 'customer' or (row.get('connection') or 'us') != _connection_key():
            continue
        customer_id = str(row.get('erp_id') or '')
        if not customer_id or customer_id in seen or customer_id not in load_customers():
            continue
        seen.append(customer_id)
    invoices = credits = payments = confirmed_count = 0
    for customer_id in seen:
        link = find_link('customer', erp_id=customer_id)
        ready = confirm_customer_link(link) if link else None
        if not ready:
            log(
                'error',
                f'{customer_id} is linked to QuickBooks id {(link or {}).get("qbo_id")} without realm {realm}. '
                'Link that customer again on the QuickBooks page before importing.',
            )
            continue
        remote = _customer_record(ready.get('qbo_id'))
        log('info', f'Importing QuickBooks customer {customer_label(remote)} (id {remote.get("Id")}, realm {realm}).')
        counts = _import_customer_activity(customer_id)
        invoices += counts['invoices']
        credits += counts['credits']
        payments += counts['payments']
        confirmed_count += 1
    if not seen:
        message = 'Import found no linked customers. Link the QuickBooks customer to an ERP company, then import again.'
    elif not confirmed_count:
        message = 'No customers were imported. Link each QuickBooks customer again on the QuickBooks page so the company realm is confirmed.'
    else:
        message = (
            f'Imported existing invoices: {invoices}, credit memos: {credits}, '
            f'payments: {payments}, linked customers: {confirmed_count}.'
        )
    log('info', message)
    return {'customers': confirmed_count, 'invoices': invoices, 'credits': credits, 'payments': payments, 'message': message}


def import_open_invoices_for_customer(customer_id, issuer=None):
    """Read one customer's open invoices from the QuickBooks company they belong to.

    Open Windows Inc is QuickBooks customer 2 in the US company, realm 9341456057091137.
    This function only reads QuickBooks. It does not create or change anything there.
    When issuer is us or ca, only that company is imported. All issuers imports every
    company the customer is linked on. A blank or stale realm is repaired only after
    the QuickBooks customer is confirmed on that company.
    """
    from app import reconcile_duplicate_customers
    reconcile_duplicate_customers()
    customer_id = str(customer_id or '').strip()
    issuer = str(issuer or '').strip().lower()
    if issuer not in {'us', 'ca'}:
        issuer = ''
    customer = load_customers().get(customer_id)
    if not customer:
        raise QuickBooksError('Unknown customer.')
    if _is_open_windows(customer):
        if issuer == 'ca':
            raise QuickBooksError(
                'Open Windows Inc is imported from Ora Glass Inc. '
                'Choose All issuers or Ora Glass Inc, then import again.'
            )
        with connection_scope('us'):
            if not connected():
                raise QuickBooksError('QuickBooks is not connected for Ora Glass Inc.')
            if _active_realm() != US_REALM:
                raise QuickBooksError(
                    f'The Ora Glass Inc card is not connected to realm {US_REALM}.'
                )
            link = find_link('customer', erp_id=customer_id)
            confirmed = confirm_customer_link(link) if link else None
            if not confirmed or str(confirmed.get('qbo_id') or '') != '2':
                raise QuickBooksError(
                    'Link Open Windows Inc on Ora Glass Inc from the QuickBooks page (/quickbooks) '
                    f'as QuickBooks customer 2, realm {US_REALM}.'
                )
            return import_open_invoices(customer_id)
    keys = []
    for row in load_links():
        if row.get('kind') != 'customer' or str(row.get('erp_id') or '') != customer_id:
            continue
        key = row.get('connection') or 'us'
        if key in {'us', 'ca'} and key not in keys:
            keys.append(key)
    if issuer:
        if issuer not in keys:
            raise QuickBooksError(_link_needed_message(customer, issuer))
        keys = [issuer]
    if not keys:
        raise QuickBooksError(_link_needed_message(customer))
    combined = {'customers': 0, 'invoices': 0, 'skipped': 0, 'refreshed': 0, 'message': ''}
    messages = []
    errors = []
    for key in keys:
        with connection_scope(key):
            try:
                part = import_open_invoices(customer_id)
            except QuickBooksError as exc:
                errors.append(str(exc))
                continue
        combined['customers'] += part['customers']
        combined['invoices'] += part['invoices']
        combined['skipped'] += part['skipped']
        combined['refreshed'] += part.get('refreshed') or 0
        messages.append(part['message'])
    if not messages:
        raise QuickBooksError(' '.join(errors) or _link_needed_message(customer, issuer or None))
    if errors:
        messages.extend(errors)
    combined['message'] = ' '.join(messages)
    return combined


def import_open_invoices(customer_id=None):
    """Copy open invoices for customers linked on this QuickBooks company.

    A row is skipped when its QuickBooks id or DocNumber is already in the ERP.
    Paid invoices are left in QuickBooks. Nothing is posted back.
    """
    if not connected():
        raise QuickBooksError('QuickBooks is not connected.')
    drop_wrong_canada_open_windows_link(announce=True)
    from app import reconcile_duplicate_customers
    reconcile_duplicate_customers()
    realm = _active_realm()
    wanted = str(customer_id or '').strip()
    targets = []
    for row in load_links():
        if row.get('kind') != 'customer' or (row.get('connection') or 'us') != _connection_key():
            continue
        erp_id = str(row.get('erp_id') or '')
        if not erp_id or erp_id not in load_customers():
            continue
        if wanted and erp_id != wanted:
            continue
        confirmed = confirm_customer_link(row)
        if not confirmed:
            log(
                'error',
                f'{erp_id} is linked to QuickBooks id {row.get("qbo_id")} without realm {realm}. '
                'Link that customer again on the QuickBooks page before importing.',
            )
            continue
        if erp_id not in targets:
            targets.append(erp_id)
    created = skipped = refreshed = 0
    diagnostics = []
    for erp_id in targets:
        counts = _import_open_invoices(erp_id)
        created += counts['invoices']
        skipped += counts['skipped']
        refreshed += counts['refreshed']
        if counts.get('diagnostic'):
            diagnostics.append(counts['diagnostic'])
    if wanted and not targets:
        customer = load_customers().get(wanted) or {'name': wanted}
        link = find_link('customer', erp_id=wanted)
        if link:
            raise QuickBooksError(_relink_needed_message(customer, _connection_key()))
        raise QuickBooksError(_link_needed_message(customer, _connection_key()))
    if not targets:
        message = 'Import found no linked customers. Link the QuickBooks customer to an ERP company, then import again.'
    else:
        message = (
            f'Imported {created} open invoice{"s" if created != 1 else ""} from QuickBooks. '
            f'Updated {refreshed} existing balance{"s" if refreshed != 1 else ""}. '
            f'Skipped {skipped} that were already in the ERP. Nothing was sent to QuickBooks.'
        )
        if diagnostics:
            message = message + ' ' + ' '.join(diagnostics)
    log('info', message)
    return {
        'customers': len(targets),
        'invoices': created,
        'skipped': skipped,
        'refreshed': refreshed,
        'message': message,
    }


def _is_open_windows(customer):
    name = _normalize_name((customer or {}).get('name'))
    return (customer or {}).get('id') == 'open-windows' or name == 'open windows'


def _list_qbo_customers():
    """Every customer on this QuickBooks company, including jobs. Read-only."""
    try:
        rows = query_all('select * from Customer where Active IN (true, false)')
    except QuickBooksError:
        rows = []
    if not rows:
        try:
            rows = query_all('select * from Customer')
        except QuickBooksError:
            rows = []
    return [row for row in rows if isinstance(row, dict) and str(row.get('Id') or '').isdigit()]


def _customer_family_ids(root_id, customers):
    """The linked customer and every sub-customer, job, or project under it."""
    root_id = str(root_id or '')
    children = {}
    for row in customers or []:
        parent = str((row.get('ParentRef') or {}).get('value') or '')
        child = str(row.get('Id') or '')
        if parent and child:
            children.setdefault(parent, []).append(child)
    found = []
    stack = [root_id] if root_id else []
    seen = set()
    while stack:
        current = stack.pop()
        if not current or current in seen:
            continue
        seen.add(current)
        found.append(current)
        stack.extend(children.get(current, []))
    return found


def _qbo_customer_claimed_by_other(qbo_id, customer_id):
    link = find_link('customer', qbo_id=qbo_id)
    return bool(link and str(link.get('erp_id') or '') != str(customer_id))


def _qbo_names_for(row):
    names = []
    for key in ('DisplayName', 'CompanyName', 'FullyQualifiedName'):
        value = str((row or {}).get(key) or '').strip()
        if value and value not in names:
            names.append(value)
    fqn = str((row or {}).get('FullyQualifiedName') or '')
    if ':' in fqn:
        parent = fqn.split(':', 1)[0].strip()
        if parent and parent not in names:
            names.append(parent)
    return names


def _import_qbo_targets(customer_id, linked_id):
    """QuickBooks customers whose invoices belong on this ERP company.

    Includes the linked customer, its jobs, and another QuickBooks customer
    with the same company name when that record is not linked to someone else.
    """
    customer = load_customers().get(customer_id) or {}
    remote_rows = _list_qbo_customers()
    by_id = {str(row.get('Id')): row for row in remote_rows}
    roots = []
    if str(linked_id or '').isdigit():
        roots.append(str(linked_id))
    erp_name = customer.get('name') or ''
    for row in remote_rows:
        qbo_id = str(row.get('Id') or '')
        if qbo_id in roots or _qbo_customer_claimed_by_other(qbo_id, customer_id):
            continue
        if any(names_match(name, erp_name) for name in _qbo_names_for(row)):
            roots.append(qbo_id)
    ids = []
    for root in roots:
        for qbo_id in _customer_family_ids(root, remote_rows):
            if qbo_id not in ids and not _qbo_customer_claimed_by_other(qbo_id, customer_id):
                ids.append(qbo_id)
    if str(linked_id or '').isdigit() and str(linked_id) not in ids:
        ids.insert(0, str(linked_id))
    labels = []
    for qbo_id in ids:
        row = by_id.get(qbo_id) or {}
        labels.append({
            'qbo_id': qbo_id,
            'name': customer_label(row) or qbo_id,
            'job': bool(row.get('Job') or (row.get('ParentRef') or {}).get('value')),
        })
    return ids, labels, remote_rows


def _invoices_for_qbo_ids(qbo_ids):
    return _documents_for_qbo_ids('Invoice', qbo_ids)


def _documents_for_qbo_ids(entity, qbo_ids):
    rows = []
    seen = set()
    for qbo_id in qbo_ids:
        if not str(qbo_id).isdigit():
            continue
        for row in query_all(f"select * from {entity} where CustomerRef = '{qbo_id}'"):
            marker = str(row.get('Id') or '')
            if marker and marker in seen:
                continue
            if marker:
                seen.add(marker)
            rows.append(row)
    return rows


def _erp_link_for_qbo_customer(qbo_id):
    """Find the ERP link for a QuickBooks customer, including a job billed under its parent."""
    current = str(qbo_id or '')
    seen = set()
    remote = None
    while current and current not in seen:
        seen.add(current)
        link = find_link('customer', qbo_id=current)
        if link:
            return link
        try:
            remote = _customer_record(current)
        except QuickBooksError:
            remote = None
            break
        current = str((remote.get('ParentRef') or {}).get('value') or '')
    if not remote:
        try:
            remote = _customer_record(qbo_id)
        except QuickBooksError:
            return None
    customers = load_customers()
    matched = []
    for customer_id, customer in customers.items():
        if any(names_match(name, customer.get('name') or '') for name in _qbo_names_for(remote)):
            matched.append(customer_id)
    if len(matched) != 1:
        return None
    return find_link('customer', erp_id=matched[0])


def _open_import_diagnostic(customer_id, linked_id, labels, invoices):
    company = connection_label(_connection_key())
    linked = next((row for row in labels if row.get('qbo_id') == str(linked_id)), None)
    linked_name = (linked or {}).get('name') or linked_id
    jobs = sum(1 for row in labels if row.get('job'))
    open_count = 0
    paid_count = 0
    for row in invoices:
        balance = money(row.get('Balance') if row.get('Balance') is not None else row.get('TotalAmt'))
        if balance > 0.009:
            open_count += 1
        else:
            paid_count += 1
    checked = ', '.join(
        f"{row.get('name')} (id {row.get('qbo_id')})" for row in labels
    ) or f'id {linked_id}'
    others = [row for row in labels if row.get('qbo_id') != str(linked_id)]
    extra = ''
    if others:
        extra = ' Also checked ' + ', '.join(
            f"{row.get('name')} (id {row.get('qbo_id')})" for row in others
        ) + '.'
    return (
        f'{company} queried QuickBooks customer {linked_name} (id {linked_id}). '
        f'Checked {checked}: {jobs} sub-customer/project'
        f'{"s" if jobs != 1 else ""}, {len(invoices)} invoice'
        f'{"s" if len(invoices) != 1 else ""}, {open_count} open, {paid_count} paid.'
        f'{extra}'
    )


def _import_open_invoices(customer_id):
    link = find_link('customer', erp_id=customer_id)
    qbo_id = str((link or {}).get('qbo_id') or '')
    if not qbo_id.isdigit():
        return {'invoices': 0, 'skipped': 0, 'refreshed': 0, 'diagnostic': ''}
    remote = _customer_record(qbo_id)
    ids, labels, _customers = _import_qbo_targets(customer_id, qbo_id)
    if not any(row.get('qbo_id') == qbo_id for row in labels):
        labels.insert(0, {
            'qbo_id': qbo_id,
            'name': customer_label(remote) or qbo_id,
            'job': bool(remote.get('Job') or (remote.get('ParentRef') or {}).get('value')),
        })
    rows = _invoices_for_qbo_ids(ids)
    counts = {'invoices': 0, 'skipped': 0, 'refreshed': 0}
    for row in rows:
        outcome = _import_one_open_invoice(row, customer_id)
        if outcome == 'created':
            counts['invoices'] += 1
        elif outcome == 'skipped':
            counts['skipped'] += 1
        elif outcome == 'refreshed':
            counts['refreshed'] += 1
    diagnostic = _open_import_diagnostic(customer_id, qbo_id, labels, rows)
    log('info', diagnostic)
    counts['diagnostic'] = diagnostic
    return counts


def _is_imported_invoice(invoice):
    if not isinstance(invoice, dict):
        return False
    if invoice.get('imported'):
        return True
    return bool(invoice.get('qbo_origin') and invoice.get('source') == 'quickbooks')


def _imported_invoice_for(row, customer_id):
    """An invoice this import already copied for this customer. Native ERP invoices are left alone."""
    qbo_id = str(row.get('Id') or '')
    doc_number = str(row.get('DocNumber') or '').strip()
    realm = _active_realm()
    for invoice in load_invoices():
        if not _is_imported_invoice(invoice) or invoice.get('customer_id') != customer_id:
            continue
        if invoice.get('issuer') not in (None, '', _connection_key()):
            continue
        same_id = qbo_id and str(invoice.get('qbo_id') or '') == qbo_id
        same_number = doc_number and str(invoice.get('number') or '').strip() == doc_number
        same_doc = doc_number and str(invoice.get('qbo_doc_number') or '').strip() == doc_number
        if not (same_id or same_number or same_doc):
            continue
        stored_realm = str(invoice.get('qbo_realm_id') or '')
        if stored_realm and stored_realm != realm:
            continue
        return invoice
    return None


def _apply_qbo_balance(invoice, row):
    """Make an imported invoice show the balance QuickBooks currently reports. Does not write to QuickBooks."""
    total = money(row.get('TotalAmt'))
    balance = money(row.get('Balance') if row.get('Balance') is not None else total)
    payments = load_payments()
    applied = invoice_applied(invoice, payments)
    invoice['total'] = total
    invoice['subtotal'] = total
    invoice['qbo_balance'] = balance
    invoice['opening_applied'] = round(max(0.0, total - balance - applied), 2)
    invoice['balance'] = invoice_balance(invoice, payments)
    invoice['status'] = invoice_status(invoice, payments)
    if row.get('DueDate'):
        invoice['due_date'] = row.get('DueDate')
    invoices = load_invoices()
    for index, item in enumerate(invoices):
        if item.get('id') == invoice.get('id'):
            invoices[index] = invoice
    save_invoices(invoices)


def _import_one_open_invoice(row, customer_id):
    existing = _imported_invoice_for(row, customer_id)
    balance = money(row.get('Balance') if row.get('Balance') is not None else row.get('TotalAmt'))
    if existing:
        items, _tax = _qbo_sales_lines(row)
        if items:
            existing['lines'] = items
            existing['items'] = items
        memo = _customer_memo(row)
        if memo:
            existing['customer_memo'] = memo
        _apply_qbo_balance(existing, row)
        _attach_qb_links(existing)
        return 'refreshed'
    if balance <= 0.009:
        return 'ignored'
    if _invoice_already_known(row):
        return 'skipped'
    return _store_open_invoice(row, customer_id)


def _doc_in_this_realm(invoice, doc_number, realm):
    """A DocNumber matches only inside the same QuickBooks company."""
    if not doc_number:
        return False
    number = str(invoice.get('number') or '').strip()
    stored_doc = str(invoice.get('qbo_doc_number') or '').strip()
    project = str(invoice.get('project') or '').strip() if invoice.get('source') == 'quickbooks' else ''
    if doc_number not in {number, stored_doc, project}:
        return False
    stored_realm = str(invoice.get('qbo_realm_id') or '')
    if stored_realm:
        return stored_realm == str(realm)
    issuer = str(invoice.get('issuer') or '')
    return not issuer or issuer == _connection_key()


def _invoice_already_known(row):
    qbo_id = str(row.get('Id') or '')
    doc_number = str(row.get('DocNumber') or '').strip()
    realm = _active_realm()
    if qbo_id and find_link('invoice', qbo_id=qbo_id):
        return True
    for invoice in load_invoices():
        if qbo_id and str(invoice.get('qbo_id') or '') == qbo_id and (
            not invoice.get('qbo_realm_id') or str(invoice.get('qbo_realm_id')) == str(realm)
        ):
            return True
        if _doc_in_this_realm(invoice, doc_number, realm):
            return True
    return False


def _store_open_invoice(row, customer_id):
    """One ERP invoice whose number, dates, amount, and balance match QuickBooks."""
    doc_number = str(row.get('DocNumber') or '').strip()
    if not doc_number:
        doc_number = str(row.get('Id') or '').strip()
    if not doc_number:
        return 'skipped'
    total = money(row.get('TotalAmt'))
    balance = money(row.get('Balance') if row.get('Balance') is not None else total)
    if balance <= 0.009:
        return 'skipped'
    currency = str((row.get('CurrencyRef') or {}).get('value') or 'USD').lower()
    if currency not in {'usd', 'cad'}:
        currency = 'usd'
    items, _tax = _qbo_sales_lines(row)
    opening = round(max(0.0, total - balance), 2)
    stored = append_invoice({
        'doc_type': 'invoice',
        'kind': 'customer',
        'source': 'quickbooks',
        'qbo_origin': True,
        'imported': True,
        'legacy': True,
        'issuer': _connection_key(),
        'customer_id': customer_id,
        'company': (load_customers().get(customer_id) or {}).get('name') or '',
        'project': '',
        'number': doc_number,
        'qbo_doc_number': str(row.get('DocNumber') or doc_number),
        'qbo_id': str(row.get('Id') or ''),
        'qbo_sync': 'synced',
        'qbo_realm_id': _active_realm(),
        'currency': currency,
        'customer_memo': _customer_memo(row),
        'lines': items,
        'items': items,
        'total': total,
        'subtotal': total,
        'balance': balance,
        'opening_applied': opening,
        'status': 'paid' if balance <= 0.009 else ('partial' if opening > 0.009 else 'unpaid'),
        'invoice_date': row.get('TxnDate') or _today(),
        'due_date': row.get('DueDate') or '',
        'payment_terms': 'Net 30',
        'voided': False,
        'created_at': _now(),
        'created_by': 'quickbooks',
    })
    payments = load_payments()
    stored['balance'] = invoice_balance(stored, payments)
    stored['status'] = invoice_status(stored, payments)
    invoices = load_invoices()
    for index, item in enumerate(invoices):
        if item.get('id') == stored['id']:
            invoices[index] = stored
    save_invoices(invoices)
    upsert_link(
        'invoice', stored['id'], row.get('Id'), row.get('SyncToken'), 'qbo',
        realm_id=_active_realm(),
    )
    _attach_qb_links(stored)
    return 'created'


PACIFIC = ZoneInfo('America/Los_Angeles')
WEEKLY_IMPORT_HOUR = 6
_WEEKLY_STARTED = False


def _pacific(now=None):
    if now is None:
        return datetime.now(PACIFIC)
    if now.tzinfo is None:
        return now.replace(tzinfo=PACIFIC)
    return now.astimezone(PACIFIC)


def weekly_open_import_due(now=None):
    """True after 6:00 AM Pacific on Monday, until this week's import is stored."""
    now = _pacific(now)
    monday = (now - timedelta(days=now.weekday())).replace(
        hour=WEEKLY_IMPORT_HOUR, minute=0, second=0, microsecond=0,
    )
    week = monday.date().isoformat()
    if now < monday:
        return False, week
    guard = _load('qbo_weekly_open_import.json', {})
    if not isinstance(guard, dict):
        guard = {}
    return guard.get('week') != week, week


def sweep_company_activity():
    """Read invoices, credit memos, and payments for every linked customer. Nothing is posted."""
    mismatches = []
    if not connected():
        return mismatches
    for row in load_links():
        if row.get('kind') != 'customer' or (row.get('connection') or 'us') != _connection_key():
            continue
        qbo_id = str(row.get('qbo_id') or '')
        if not qbo_id.isdigit() or str(row.get('erp_id') or '') not in load_customers():
            continue
        ids, _labels, _customers = _import_qbo_targets(row.get('erp_id'), qbo_id)
        invoices = _invoices_for_qbo_ids(ids)
        credits = _documents_for_qbo_ids('CreditMemo', ids)
        payments = _documents_for_qbo_ids('Payment', ids)
        for remote in invoices:
            _ingest_invoice(remote)
        for remote in credits:
            _ingest_credit(remote)
        for remote in payments:
            _ingest_payment(remote)
        mismatches.extend(_reconcile_open_balances(row.get('erp_id'), invoices))
    if mismatches:
        log(
            'error',
            'QuickBooks balance mismatch for '
            + ', '.join(
                f"{item.get('number')} ({item.get('currency')} ERP {item.get('erp_balance')} vs QBO {item.get('qbo_balance')})"
                for item in mismatches
            ),
        )
    return mismatches


def run_weekly_open_import_if_due(now=None):
    """Import open invoices for every linked customer in both companies, at most once each week.

    The read uses the same rules as the manual import and then refreshes balances already copied in.
    Nothing is posted to QuickBooks.
    """
    due, week = weekly_open_import_due(now)
    if not due:
        return None
    companies = []
    for key, label, _currency in CONNECTIONS:
        with connection_scope(key):
            if not connected():
                part = {
                    'connection': key,
                    'invoices': 0,
                    'skipped': 0,
                    'refreshed': 0,
                    'message': f'{label} is not connected.',
                }
            else:
                try:
                    part = import_open_invoices()
                    part['mismatches'] = sweep_company_activity()
                except QuickBooksError as exc:
                    part = {
                        'invoices': 0,
                        'skipped': 0,
                        'refreshed': 0,
                        'message': str(exc),
                    }
                part['connection'] = key
            companies.append(part)
    message = ' '.join(part.get('message') or '' for part in companies).strip()
    record = {
        'week': week,
        'at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'message': message,
        'companies': [
            {
                'connection': part.get('connection'),
                'invoices': part.get('invoices') or 0,
                'skipped': part.get('skipped') or 0,
                'refreshed': part.get('refreshed') or 0,
                'message': part.get('message') or '',
                'mismatches': part.get('mismatches') or [],
            }
            for part in companies
        ],
        'mismatches': [
            row
            for part in companies
            for row in (part.get('mismatches') or [])
        ],
    }
    _save('qbo_weekly_open_import.json', record)
    logger.info('Weekly QuickBooks open-invoice import: %s', message)
    return record


def weekly_import_view():
    record = _load('qbo_weekly_open_import.json', {})
    if not isinstance(record, dict):
        record = {}
    at = str(record.get('at') or '')
    label = ''
    if at:
        try:
            label = _pacific(datetime.fromisoformat(at)).strftime('%Y-%m-%d %H:%M') + ' Pacific'
        except ValueError:
            label = at
    return {
        'at': at,
        'at_label': label,
        'week': record.get('week') or '',
        'message': record.get('message') or '',
        'companies': record.get('companies') or [],
        'mismatches': record.get('mismatches') or [],
        'schedule': 'Monday at 6:00 AM Pacific',
    }


def _weekly_open_import_loop():
    while True:
        try:
            run_weekly_open_import_if_due()
        except Exception:
            logger.exception('Weekly QuickBooks open-invoice import failed.')
        time.sleep(CDC_INTERVAL)


def start_weekly_open_import():
    """Start the in-process Monday import. Production only, and only in the one gunicorn worker."""
    global _WEEKLY_STARTED
    if _WEEKLY_STARTED or os.environ.get('APP_ENV') != 'production':
        return
    _WEEKLY_STARTED = True
    threading.Thread(target=_weekly_open_import_loop, name='qbo-weekly-open-import', daemon=True).start()


def apply_import(decisions):
    """decisions: {qbo_id: {action: link|create|skip, customer_id?}}"""
    preview = _load(f'qbo_import_preview_{_connection_key()}.json', [])
    if not isinstance(preview, list) or not preview:
        raise QuickBooksError('Review the QuickBooks customers before applying them.')
    by_id = {str(row.get('qbo_id')): row for row in preview}
    customers = load_customers()
    linked = []
    for qbo_id, choice in (decisions or {}).items():
        row = by_id.get(str(qbo_id))
        if not row:
            continue
        action = (choice or {}).get('action') or row.get('action')
        if action == 'skip':
            continue
        if action == 'link':
            customer_id = (choice or {}).get('customer_id') or row.get('suggested_customer_id')
            if customer_id not in customers:
                raise QuickBooksError(f'No ERP customer matches {row.get("name")}.')
        else:
            import customer_accounts
            from app import new_customer_id, reconcile_duplicate_customers
            remote = _customer_record(qbo_id)
            display = remote.get('DisplayName') or row.get('name') or 'customer'
            books_id = _canada_books_match(display, customers)
            if books_id:
                customer_id = books_id
            elif _connection_key() == 'us' and customer_accounts.is_canada_books_name(display):
                reconcile_duplicate_customers()
                customers = load_customers()
                customer_id = next(
                    (cid for cid, customer in customers.items()
                     if customer_accounts.is_canada_books_customer(cid, customer)),
                    '',
                )
                if not customer_id:
                    customer_id = 'ora-glass-canada' if 'ora-glass-canada' not in customers else new_customer_id('Ora Glass Canada', customers)
                    customers[customer_id] = {
                        'id': customer_id,
                        'name': 'Ora Glass (Canada) Inc',
                        'books_entity': 'ca',
                        'country': 'Canada',
                        'status': 'active',
                        'tier': 'T1',
                        'credit_currency': 'usd',
                        'payment_terms': 'Net 30',
                        'qbo_origin': True,
                    }
            else:
                customer_id = new_customer_id(display, customers)
                customers[customer_id] = _customer_from_qbo(remote, customer_id)
                customers[customer_id]['qbo_origin'] = True
        upsert_link(
            'customer', customer_id, qbo_id, row.get('sync_token'), 'qbo',
            realm_id=_active_realm(), qbo_currency=row.get('currency'),
        )
        customers[customer_id]['qbo_id'] = str(qbo_id)
        linked.append(customer_id)
    save_customers(customers)
    imported = {'invoices': 0, 'payments': 0}
    for customer_id in linked:
        counts = _import_customer_activity(customer_id)
        imported['invoices'] += counts['invoices'] + counts['credits']
        imported['payments'] += counts['payments']
    log('info', f"Imported {imported['invoices']} invoices and {imported['payments']} payments from QuickBooks.")
    return {'customers': len(linked), **imported}


def _customer_record(qbo_id):
    """Read one customer from this card's realm. The id must match; the name is DisplayName."""
    qbo_id = str(qbo_id or '').strip()
    if not qbo_id.isdigit():
        raise QuickBooksError('Enter the QuickBooks customer id.')
    realm = _active_realm()
    headers, token_realm = _auth_headers()
    if str(token_realm) != realm:
        raise QuickBooksError(f'QuickBooks token realm {token_realm} does not match realm {realm}.')
    statement = f"select * from Customer where Id = '{qbo_id}'"
    url = api_host() + f'/v3/company/{realm}/query?' + urllib.parse.urlencode({
        'query': statement,
        'minorversion': MINOR_VERSION,
    })
    data = _json_call('GET', url, headers, None)
    rows = []
    for key, value in (data.get('QueryResponse') or {}).items():
        if isinstance(value, list):
            rows = value
            break
    match = next((row for row in rows if isinstance(row, dict) and str(row.get('Id')) == qbo_id), None)
    if not match:
        fetched = api_get(f'/v3/company/{realm}/customer/{qbo_id}')
        candidate = fetched.get('Customer') if isinstance(fetched.get('Customer'), dict) else None
        if isinstance(candidate, dict) and str(candidate.get('Id')) == qbo_id:
            match = candidate
    if not isinstance(match, dict) or str(match.get('Id') or '') != qbo_id:
        raise QuickBooksError(f'QuickBooks customer {qbo_id} was not found in realm {realm}.')
    match = dict(match)
    match['realm_id'] = realm
    return match


def _import_customer_activity(customer_id):
    link = find_link('customer', erp_id=customer_id)
    qbo_id = link['qbo_id']
    if not str(qbo_id).isdigit():
        return {'invoices': 0, 'credits': 0, 'payments': 0}
    ids, _labels, _customers = _import_qbo_targets(customer_id, qbo_id)
    invoices = _invoices_for_qbo_ids(ids)
    credits = _documents_for_qbo_ids('CreditMemo', ids)
    payments = _documents_for_qbo_ids('Payment', ids)
    counts = {'invoices': 0, 'credits': 0, 'payments': 0}
    for row in invoices:
        if _ingest_invoice(row) is True:
            counts['invoices'] += 1
    for row in credits:
        if _ingest_credit(row) is True:
            counts['credits'] += 1
    for row in payments:
        if _ingest_payment(row) is True:
            counts['payments'] += 1
    counts['mismatches'] = _reconcile_open_balances(customer_id, invoices)
    return counts


def _reconcile_open_balances(customer_id, qbo_invoices):
    """Compare ERP and QuickBooks balances. Real payments are imported; no synthetic payment is created."""
    payments = load_payments()
    invoices = load_invoices()
    mismatches = []
    for remote in qbo_invoices:
        link = find_link('invoice', qbo_id=remote.get('Id'))
        if not link:
            continue
        local = next((row for row in invoices if str(row.get('id')) == str(link['erp_id'])), None)
        if not local:
            continue
        target = money(remote.get('Balance'))
        current = invoice_balance(local, payments)
        gap = round(current - target, 2)
        if abs(gap) > 0.009:
            mismatches.append({
                'customer_id': customer_id,
                'number': local.get('number') or '',
                'issuer': local.get('issuer') or _connection_key(),
                'currency': local.get('currency') or 'usd',
                'erp_balance': current,
                'qbo_balance': target,
            })
    return mismatches


def _today():
    return datetime.now(timezone.utc).date().isoformat()


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _qbo_currency(row):
    currency = str((row.get('CurrencyRef') or {}).get('value') or 'USD').lower()
    return currency if currency in {'usd', 'cad'} else 'usd'


def _customer_memo(row):
    memo = (row or {}).get('CustomerMemo') or {}
    if isinstance(memo, dict):
        return str(memo.get('value') or '').strip()
    return str(memo or '').strip()


def _attach_qb_links(invoice):
    """Match a stored QuickBooks invoice to orders. Does not call QuickBooks."""
    import qb_links
    fresh = next((item for item in load_invoices() if item.get('id') == (invoice or {}).get('id')), invoice)
    qb_links.attach_synced_invoice(fresh)


def _qbo_sales_lines(row):
    """Sales lines and tax from a QuickBooks invoice or credit memo. Subtotals are not lines."""
    items = []
    for line in row.get('Line') or []:
        if line.get('DetailType') in {'SubTotalLineDetail', 'DiscountLineDetail'}:
            continue
        amount = money(line.get('Amount'))
        if not line.get('Description') and amount == 0:
            continue
        sales = line.get('SalesItemLineDetail') or {}
        try:
            qty = float(sales.get('Qty') if sales.get('Qty') not in (None, '') else 1)
        except (TypeError, ValueError):
            qty = 1
        if qty <= 0:
            qty = 1
        unit = sales.get('UnitPrice')
        if unit in (None, ''):
            unit = round(amount / qty, 2) if qty else amount
        description = line.get('Description') or 'QuickBooks line'
        items.append({
            'description': description,
            'name': description,
            'qty': qty,
            'pcs': qty,
            'unit_price': money(unit),
            'price_pc': money(unit),
            'total': amount,
        })
    if not items and money(row.get('TotalAmt')):
        total = money(row.get('TotalAmt'))
        items.append({
            'description': 'QuickBooks',
            'name': 'QuickBooks',
            'qty': 1,
            'pcs': 1,
            'unit_price': total,
            'price_pc': total,
            'total': total,
        })
    tax = money((row.get('TxnTaxDetail') or {}).get('TotalTax'))
    return items, tax


def load_pending():
    rows = _load('qbo_pending.json', [])
    return rows if isinstance(rows, list) else []


def save_pending(rows):
    _save('qbo_pending.json', rows)


def queue_pending(kind, row):
    """Hold a document whose QuickBooks customer is not linked yet. It is not dropped."""
    realm = str(_active_realm() or '')
    qbo_id = str(row.get('Id') or '')
    if not qbo_id:
        return
    customer_ref = row.get('CustomerRef') or {}
    kept = [
        item for item in load_pending()
        if not (
            item.get('kind') == kind
            and str(item.get('qbo_id') or '') == qbo_id
            and str(item.get('realm_id') or '') == realm
        )
    ]
    kept.append({
        'kind': kind,
        'qbo_id': qbo_id,
        'realm_id': realm,
        'connection': _connection_key(),
        'doc_number': str(row.get('DocNumber') or ''),
        'customer_qbo_id': str(customer_ref.get('value') or ''),
        'customer_name': str(customer_ref.get('name') or ''),
        'total': money(row.get('TotalAmt')),
        'currency': _qbo_currency(row),
        'at': _now(),
        'payload': row,
    })
    save_pending(kept)
    log(
        'error',
        f'QuickBooks {kind} {qbo_id} is waiting. Customer {customer_ref.get("value") or "unknown"} is not linked.',
    )


def drain_pending(customer_qbo_id=None):
    """Ingest queued documents once their QuickBooks customer is linked."""
    kept = []
    ingested = 0
    for item in load_pending():
        if (item.get('connection') or 'us') != _connection_key():
            kept.append(item)
            continue
        pending_customer = str(item.get('customer_qbo_id') or '')
        if customer_qbo_id and pending_customer != str(customer_qbo_id):
            family = set(_customer_family_ids(customer_qbo_id, _list_qbo_customers()))
            if pending_customer not in family:
                kept.append(item)
                continue
        row = item.get('payload') or {}
        kind = item.get('kind')
        if kind == 'invoice':
            result = _ingest_invoice(row)
        elif kind == 'credit':
            result = _ingest_credit(row)
        elif kind == 'payment':
            result = _ingest_payment(row)
        else:
            result = False
        if result == 'pending':
            kept.append(item)
        else:
            ingested += 1
    save_pending(kept)
    return ingested


def pending_view():
    return [
        {
            'kind': item.get('kind') or '',
            'qbo_id': item.get('qbo_id') or '',
            'realm_id': item.get('realm_id') or '',
            'connection': item.get('connection') or '',
            'doc_number': item.get('doc_number') or '',
            'customer_qbo_id': item.get('customer_qbo_id') or '',
            'customer_name': item.get('customer_name') or '',
            'total': item.get('total') or 0,
            'currency': item.get('currency') or '',
            'at': item.get('at') or '',
        }
        for item in load_pending()
    ]


def _local_qbo_invoice(qbo_id, kind):
    realm = str(_active_realm() or '')
    qbo_id = str(qbo_id or '')
    for invoice in load_invoices():
        if str(invoice.get('qbo_id') or '') != qbo_id:
            continue
        stored_realm = str(invoice.get('qbo_realm_id') or '')
        if stored_realm and stored_realm != realm:
            continue
        if kind == 'credit' and invoice.get('doc_type') != 'credit_note':
            continue
        if kind == 'invoice' and invoice.get('doc_type') == 'credit_note':
            continue
        return invoice
    link = find_link('credit' if kind == 'credit' else 'invoice', qbo_id=qbo_id)
    if not link:
        return None
    return next((row for row in load_invoices() if str(row.get('id')) == str(link.get('erp_id'))), None)


def _save_invoice_row(invoice):
    invoices = load_invoices()
    for index, item in enumerate(invoices):
        if item.get('id') == invoice.get('id'):
            invoices[index] = invoice
            save_invoices(invoices)
            return
    save_invoices(invoices)


def _linked_allocations(row, txn_type):
    allocations = []
    for line in row.get('Line') or []:
        for linked in line.get('LinkedTxn') or []:
            if linked.get('TxnType') != txn_type:
                continue
            kind = 'invoice' if txn_type == 'Invoice' else 'credit'
            link = find_link(kind, qbo_id=linked.get('TxnId'))
            if not link:
                continue
            try:
                target_id = int(link['erp_id'])
            except (TypeError, ValueError):
                continue
            allocations.append({
                'target_type': 'invoice' if txn_type == 'Invoice' else 'credit_note',
                'target_id': target_id,
                'amount': money(line.get('Amount')),
            })
    return allocations


def _ingest_invoice(row):
    if str(row.get('status') or '') in {'Deleted', 'Void'}:
        _void_from_qbo('Invoice', row.get('Id'))
        return True
    customer_qbo = str((row.get('CustomerRef') or {}).get('value') or '')
    customer = _erp_link_for_qbo_customer(customer_qbo)
    if not customer:
        queue_pending('invoice', row)
        return 'pending'
    realm = str(_active_realm() or '')
    qbo_id = str(row.get('Id') or '')
    doc_number = str(row.get('DocNumber') or '').strip() or qbo_id
    existing = _local_qbo_invoice(qbo_id, 'invoice')
    if not existing and doc_number:
        for invoice in load_invoices():
            if _doc_in_this_realm(invoice, doc_number, realm):
                existing = invoice
                break
    if existing and not (existing.get('qbo_origin') or existing.get('source') == 'quickbooks'):
        existing['qbo_id'] = qbo_id
        existing['qbo_realm_id'] = realm
        existing['qbo_doc_number'] = str(row.get('DocNumber') or existing.get('qbo_doc_number') or '')
        existing['qbo_sync'] = 'synced'
        if not existing.get('issuer'):
            existing['issuer'] = _connection_key()
        _apply_qbo_balance(existing, row)
        upsert_link('invoice', existing['id'], qbo_id, row.get('SyncToken'), 'erp', realm_id=realm)
        return False
    items, tax = _qbo_sales_lines(row)
    total = money(row.get('TotalAmt'))
    fields = {
        'doc_type': 'invoice',
        'kind': 'customer',
        'source': 'quickbooks',
        'qbo_origin': True,
        'imported': True,
        'issuer': _connection_key(),
        'customer_id': customer['erp_id'],
        'company': (load_customers().get(customer['erp_id']) or {}).get('name') or '',
        'project': '',
        'number': doc_number,
        'qbo_doc_number': str(row.get('DocNumber') or doc_number),
        'qbo_id': qbo_id,
        'qbo_realm_id': realm,
        'qbo_sync': 'synced',
        'currency': _qbo_currency(row),
        'customer_memo': _customer_memo(row),
        'lines': items,
        'items': items,
        'tax_total': tax,
        'total': total,
        'subtotal': round(max(0.0, total - tax), 2),
        'invoice_date': row.get('TxnDate') or _today(),
        'due_date': row.get('DueDate') or '',
        'payment_terms': 'Net 30',
        'voided': False,
        'created_by': 'quickbooks',
    }
    if existing:
        existing.update(fields)
        _apply_qbo_balance(existing, row)
        upsert_link('invoice', existing['id'], qbo_id, row.get('SyncToken'), 'qbo', realm_id=realm)
        _attach_qb_links(existing)
        return False
    stored = append_invoice({**fields, 'created_at': _now(), 'balance': money(row.get('Balance') if row.get('Balance') is not None else total), 'status': 'unpaid'})
    _apply_qbo_balance(stored, row)
    upsert_link('invoice', stored['id'], qbo_id, row.get('SyncToken'), 'qbo', realm_id=realm)
    _attach_qb_links(stored)
    return True


def _ingest_credit(row):
    if str(row.get('status') or '') in {'Deleted', 'Void'}:
        _void_from_qbo('CreditMemo', row.get('Id'))
        return True
    customer_qbo = str((row.get('CustomerRef') or {}).get('value') or '')
    customer = _erp_link_for_qbo_customer(customer_qbo)
    if not customer:
        queue_pending('credit', row)
        return 'pending'
    realm = str(_active_realm() or '')
    qbo_id = str(row.get('Id') or '')
    doc_number = str(row.get('DocNumber') or '').strip() or qbo_id
    items, tax = _qbo_sales_lines(row)
    total = money(row.get('TotalAmt'))
    applications = []
    for item in _linked_allocations(row, 'Invoice'):
        applications.append({
            'invoice_id': item['target_id'],
            'amount': item['amount'],
            'voided': False,
        })
    fields = {
        'doc_type': 'credit_note',
        'source': 'quickbooks',
        'qbo_origin': True,
        'imported': True,
        'issuer': _connection_key(),
        'customer_id': customer['erp_id'],
        'company': (load_customers().get(customer['erp_id']) or {}).get('name') or '',
        'number': doc_number,
        'qbo_doc_number': str(row.get('DocNumber') or doc_number),
        'qbo_id': qbo_id,
        'qbo_realm_id': realm,
        'qbo_sync': 'synced',
        'currency': _qbo_currency(row),
        'lines': items,
        'items': items,
        'tax_total': tax,
        'total': total,
        'reason': 'Imported from QuickBooks',
        'applications': applications,
        'status': 'open',
        'voided': False,
        'invoice_date': row.get('TxnDate') or _today(),
        'created_by': 'quickbooks',
    }
    existing = _local_qbo_invoice(qbo_id, 'credit')
    if existing:
        existing.update(fields)
        _save_invoice_row(existing)
        upsert_link('credit', existing['id'], qbo_id, row.get('SyncToken'), 'qbo', realm_id=realm)
        return False
    stored = append_invoice({**fields, 'created_at': _now()})
    upsert_link('credit', stored['id'], qbo_id, row.get('SyncToken'), 'qbo', realm_id=realm)
    return True


def _payment_fields(row, customer, allocations):
    realm = str(_active_realm() or '')
    return {
        'customer_id': customer['erp_id'],
        'company': (load_customers().get(customer['erp_id']) or {}).get('name') or '',
        'amount': money(row.get('TotalAmt')),
        'currency': _qbo_currency(row),
        'issuer': _connection_key(),
        'method': 'wire',
        'reference': 'QuickBooks ' + str(row.get('Id')),
        'date': row.get('TxnDate') or _today(),
        'notes': 'Imported from QuickBooks',
        'allocations': allocations,
        'voided': False,
        'qbo_origin': True,
        'source': 'quickbooks',
        'qbo_id': str(row.get('Id') or ''),
        'qbo_realm_id': realm,
        'qbo_sync': 'synced',
    }


def _ingest_payment(row):
    if str(row.get('status') or '') in {'Deleted', 'Void'}:
        _void_from_qbo('Payment', row.get('Id'))
        return True
    customer_qbo = str((row.get('CustomerRef') or {}).get('value') or '')
    customer = _erp_link_for_qbo_customer(customer_qbo)
    if not customer:
        queue_pending('payment', row)
        return 'pending'
    allocations = _linked_allocations(row, 'Invoice')
    fields = _payment_fields(row, customer, allocations)
    existing = find_link('payment', qbo_id=row.get('Id'))
    if existing:
        payments = load_payments()
        for payment in payments:
            if str(payment.get('id')) == str(existing.get('erp_id')):
                payment.update(fields)
        save_payments(payments)
        _remember_token('payment', row)
        _refresh_imported_balances(allocations)
        return False
    stored = append_payment(fields)
    upsert_link('payment', stored['id'], row.get('Id'), row.get('SyncToken'), 'qbo', realm_id=_active_realm())
    _refresh_imported_balances(allocations)
    payments = load_payments()
    invoices = load_invoices()
    for invoice in invoices:
        if invoice.get('customer_id') != customer['erp_id']:
            continue
        invoice['balance'] = invoice_balance(invoice, payments)
        invoice['status'] = invoice_status(invoice, payments)
    save_invoices(invoices)
    return True


def _refresh_imported_balances(allocations):
    """A real QuickBooks payment replaces the unpaid portion, it is not added on top of it."""
    ids = {item.get('target_id') for item in allocations or []}
    if not ids:
        return
    payments = load_payments()
    invoices = load_invoices()
    changed = False
    for invoice in invoices:
        if invoice.get('id') not in ids or invoice.get('qbo_balance') in (None, ''):
            continue
        applied = invoice_applied(invoice, payments)
        total = money(invoice.get('total'))
        target = money(invoice.get('qbo_balance'))
        invoice['opening_applied'] = round(max(0.0, total - target - applied), 2)
        invoice['balance'] = invoice_balance(invoice, payments)
        invoice['status'] = invoice_status(invoice, payments)
        changed = True
    if changed:
        save_invoices(invoices)


def _remember_token(kind, row):
    rows = load_links()
    for item in rows:
        if item.get('kind') == kind and str(item.get('qbo_id')) == str(row.get('Id')):
            item['sync_token'] = str(row.get('SyncToken') or item.get('sync_token') or '0')
    save_links(rows)


def _item_id(name):
    settings = load_settings()
    cache = settings.setdefault('item_ids', {})
    if cache.get(name):
        return cache[name]
    safe = name.replace("'", "\\'")
    found = query(f"select * from Item where Name = '{safe}'")
    if not found:
        raise QuickBooksError(f'QuickBooks has no item named {name}.')
    cache[name] = str(found[0].get('Id'))
    save_settings(settings)
    return cache[name]


def _term_ref(label):
    settings = load_settings()
    cache = settings.setdefault('term_ids', {})
    label = label if label in TERM_DAYS else 'Net 30'
    if cache.get(label):
        return {'value': cache[label]}
    safe = label.replace("'", "\\'")
    found = query(f"select * from Term where Name = '{safe}'")
    if not found:
        return None
    cache[label] = str(found[0].get('Id'))
    save_settings(settings)
    return {'value': cache[label]}


def _line_qty(qty, unit_price, amount):
    """The quantity on the ERP line. A missing or zero quantity stays 1.

    The amount stays the line total. The unit price is derived from it, so a
    unit price that does not already multiply back to the amount must not
    collapse the quantity to 1.
    """
    del unit_price, amount
    try:
        count = float(qty if qty not in (None, '') else 1)
    except (TypeError, ValueError):
        return 1
    if count <= 0:
        return 1
    return count


def _line_unit(qty, unit_price, amount):
    """Unit price is the amount divided by the quantity. The amount is authoritative."""
    del unit_price
    count = _line_qty(qty, None, amount)
    try:
        total = round(float(amount or 0), 2)
    except (TypeError, ValueError):
        total = 0.0
    if count == 1:
        return total
    unit = total / count
    for places in (2, 4, 5, 6, 7):
        rounded = round(unit, places)
        if round(count * rounded, 2) == total:
            return rounded
    return round(unit, 7)


def _sales_line(description, qty, unit_price, amount, item_name, tax_code=None):
    settings = load_settings()
    return {
        'Amount': round(float(amount), 2),
        'Description': description,
        'DetailType': 'SalesItemLineDetail',
        'SalesItemLineDetail': {
            'ItemRef': {'value': _item_id(item_name), 'name': item_name},
            'Qty': _line_qty(qty, unit_price, amount),
            'UnitPrice': _line_unit(qty, unit_price, amount),
            'TaxCodeRef': {'value': tax_code or settings.get('tax_code') or DEFAULT_TAX},
        },
    }


def list_tax_codes():
    """Read tax codes from the connected company. This does not create or change them."""
    if not connected():
        return []
    choices = []
    for row in query('select * from TaxCode maxresults 1000'):
        if row.get('Active') is False:
            continue
        code_id = str(row.get('Id') or '').strip()
        if code_id:
            choices.append({'id': code_id, 'name': row.get('Name') or code_id})
    return choices


def _tax_code_choices(settings):
    if not connected():
        return list(settings.get('tax_code_choices') or [])
    try:
        choices = list_tax_codes()
    except QuickBooksError as exc:
        log('error', f'Could not read QuickBooks tax codes. {exc}')
        return list(settings.get('tax_code_choices') or [])
    if choices != (settings.get('tax_code_choices') or []):
        fresh = load_settings()
        fresh['tax_code_choices'] = choices
        save_settings(fresh)
    return choices


def detect_automated_sales_tax(settings=None):
    """US Automated Sales Tax is Preferences.TaxPrefs.PartnerTaxEnabled. Read-only."""
    settings = settings if settings is not None else load_settings()
    if not connected():
        return bool(settings.get('automated_sales_tax'))
    try:
        rows = query('select * from Preferences')
    except QuickBooksError as exc:
        log('error', f'Could not read QuickBooks tax preferences. {exc}')
        return bool(settings.get('automated_sales_tax'))
    prefs = rows[0] if rows else {}
    enabled = bool((prefs.get('TaxPrefs') or {}).get('PartnerTaxEnabled'))
    if bool(settings.get('automated_sales_tax')) != enabled:
        fresh = load_settings()
        fresh['automated_sales_tax'] = enabled
        save_settings(fresh)
    return enabled


HST_PROVINCES = {'NB', 'NL', 'NS', 'ON', 'PE'}
GST_PROVINCES = {'AB', 'NT', 'NU', 'YT'}
PST_PROVINCES = {'BC', 'MB', 'SK'}
PROVINCE_NAMES = {code: name for code, name, _regime in PROVINCES}


def _province_codes(province, settings):
    """One stored string is the main code. A dict holds each case for that province."""
    raw = (settings.get('province_tax') or {}).get(province or '')
    regime = next((item[2] for item in PROVINCES if item[0] == province), '')
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        if regime == 'HST':
            return {'hst': text}
        if regime == 'GST':
            return {'gst': text}
        if regime == 'GST+PST':
            return {'with_pst': text}
        if regime == 'GST+QST':
            return {'with_qst': text}
        return {}
    if isinstance(raw, dict):
        return {key: str(value).strip() for key, value in raw.items() if str(value or '').strip()}
    return {}


def suggested_tax_code(province, tax_exempt=False):
    """Exempt code, or the main code for a province. Used when a customer record is first filled."""
    with connection_scope('ca'):
        settings = load_settings()
    if tax_exempt:
        return str(settings.get('tax_exempt_code') or '').strip()
    codes = _province_codes(province, settings)
    for key in ('hst', 'gst', 'with_pst', 'with_qst'):
        if codes.get(key):
            return codes[key]
    return ''


def configured_tax_regime(customer, settings=None, choices=None, exempt_code=None, ship_province=None):
    """``gst``, ``both``, ``exempt``, or ``''`` when the ship-to rules still decide.

    GST, GST+PST, and Export on the customer win over the province default.
    A blank code leaves the PST-number rules in place.
    """
    import tax_numbers
    customer = customer or {}
    if customer.get('export_no_tax') or customer.get('tax_exempt'):
        return 'exempt'
    code = str(customer.get('qbo_tax_code') or '').strip()
    if not code:
        return ''
    if settings is None:
        with connection_scope('ca'):
            settings = load_settings()
    if exempt_code is None:
        exempt_code = str((settings or {}).get('tax_exempt_code') or '').strip()
    if exempt_code and code == exempt_code:
        return 'exempt'
    if choices is None:
        choices = {
            str(row.get('id')): row.get('name') or ''
            for row in ((settings or {}).get('tax_code_choices') or [])
            if isinstance(row, dict)
        }
    label = choices.get(code) or ''
    named = tax_numbers.regime_from_label(label) or tax_numbers.regime_from_label(code)
    if named:
        return named
    province = str(ship_province or customer.get('province') or '').strip().upper()
    mapped = _province_codes(province, settings or {})
    gst_ids = {str(mapped.get('gst_only') or ''), str(mapped.get('gst') or '')} - {''}
    if code in gst_ids:
        return 'gst'
    both_ids = {str(mapped.get('with_pst') or ''), str(mapped.get('with_qst') or '')} - {''}
    if code in both_ids:
        return 'both'
    return ''


def resolve_canada_tax(customer, ship_province=None):
    """Sales tax for a Canada invoice from the ship-to province and the customer's tax code.

    GST, GST+PST, and Export on the customer are used as saved. Any other saved code is
    used only when tax_code_override is set. Otherwise the ship-to province and the
    PST or QST number decide.
    Returns (code, warning, label).
    """
    with connection_scope('ca'):
        settings = load_settings()
    customer = customer or {}
    name = customer.get('name') or 'This customer'
    if customer.get('tax_exempt'):
        code = str(settings.get('tax_exempt_code') or '').strip() or str(customer.get('qbo_tax_code') or '').strip()
        if code:
            return code, '', 'Tax exempt'
        return '', (
            f'{name} is tax exempt and has no exempt tax code. '
            'Choose the exempt code on the customer, or set it on the Canada QuickBooks card. '
            'The invoice was kept in the ERP and was not posted.'
        ), ''
    if customer.get('export_no_tax'):
        code = str(customer.get('qbo_tax_code') or '').strip() or str(settings.get('tax_exempt_code') or '').strip()
        return code, '', 'Export'
    province = str(ship_province or customer.get('province') or '').strip().upper()
    regime = configured_tax_regime(customer, settings, ship_province=province)
    saved_code = str(customer.get('qbo_tax_code') or '').strip()
    place = PROVINCE_NAMES.get(province) or province or 'the ship-to province'
    if regime == 'exempt':
        code = saved_code or str(settings.get('tax_exempt_code') or '').strip()
        return code, '', 'Export'
    if regime == 'gst' and saved_code:
        return saved_code, '', f'GST only, shipped to {place}'
    if regime == 'both' and saved_code:
        if province == 'QC':
            label = f'GST + QST, shipped to {place}'
        elif province in HST_PROVINCES:
            label = f'HST, shipped to {place}'
        elif province in GST_PROVINCES:
            label = f'GST, shipped to {place}'
        else:
            label = f'GST + PST, shipped to {place}'
        return saved_code, '', label
    if customer.get('tax_code_override') and saved_code:
        return saved_code, '', tax_code_name(saved_code) or saved_code
    codes = _province_codes(province, settings)
    from tax_numbers import saved_number
    if province in PST_PROVINCES:
        if saved_number(customer.get('pst_number')):
            code = codes.get('gst_only') or ''
            label = f'GST only, shipped to {place} (PST number on file)'
        else:
            code = codes.get('with_pst') or ''
            label = f'GST + PST, shipped to {place}'
    elif province == 'QC':
        if saved_number(customer.get('qst_number')):
            code = codes.get('gst_only') or ''
            label = f'GST only, shipped to {place} (QST number on file)'
        else:
            code = codes.get('with_qst') or ''
            label = f'GST + QST, shipped to {place}'
    elif province in HST_PROVINCES:
        code = codes.get('hst') or ''
        label = f'HST, shipped to {place}'
    elif province in GST_PROVINCES:
        code = codes.get('gst') or ''
        label = f'GST, shipped to {place}'
    else:
        code = ''
        label = ''
    if code:
        return code, '', label
    if not province:
        return '', (
            f'{name} has no ship-to province and no QuickBooks tax code. '
            'Set the province the goods are delivered to. '
            'The invoice was kept in the ERP and was not posted.'
        ), ''
    return '', (
        f'{name} has no QuickBooks tax code for {place}. '
        'Set the tax codes on the Canada QuickBooks card. '
        'The invoice was kept in the ERP and was not posted.'
    ), ''


def suggested_us_tax_code(state):
    """State defaults on the US card are suggestions. They are not used at posting time."""
    with connection_scope('us'):
        settings = load_settings()
    return str((settings.get('state_tax') or {}).get(state or '') or '').strip()


def _choices_for(key):
    with connection_scope(key):
        settings = load_settings()
        try:
            codes = _tax_code_choices(settings)
        except QuickBooksError:
            codes = list(settings.get('tax_code_choices') or [])
        fresh = load_settings()
    return codes, fresh


def canada_tax_choices():
    """Tax codes from both companies, plus the suggestion tables. Read-only."""
    ca_codes, ca_settings = _choices_for('ca')
    us_codes, us_settings = _choices_for('us')
    with connection_scope('us'):
        ast = detect_automated_sales_tax(load_settings())
    return {
        'tax_codes': ca_codes,
        'province_tax': dict(ca_settings.get('province_tax') or {}),
        'tax_exempt_code': ca_settings.get('tax_exempt_code') or '',
        'us_tax_codes': us_codes,
        'state_tax': dict(us_settings.get('state_tax') or {}),
        'states': [{'code': code, 'name': name} for code, name in US_STATES],
        'automated_sales_tax': ast,
    }


def tax_code_name(code_id):
    if not code_id:
        return ''
    for key in ('ca', 'us'):
        with connection_scope(key):
            choices = load_settings().get('tax_code_choices') or []
        for row in choices:
            if str(row.get('id')) == str(code_id):
                return row.get('name') or str(code_id)
    if str(code_id).upper() in {'TAX', 'NON'}:
        return str(code_id).upper()
    return str(code_id)


def canada_tax_code(customer, ship_province=None):
    """Tax code for an Ora Glass (Canada) Inc invoice. A missing code is a warning, not a post."""
    code, warning, _label = resolve_canada_tax(customer, ship_province)
    return code, warning


def _customer_is_export(customer):
    if not isinstance(customer, dict):
        return False
    if customer.get('books_entity') == 'ca':
        return True
    return bool(customer.get('export_no_tax'))


def us_invoice_tax(customer):
    """Tax code for an Ora Glass Inc invoice, and whether Automated Sales Tax needs a ship-to address."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import resale
    customer = customer or {}
    name = customer.get('name') or 'This customer'
    today = datetime.now(ZoneInfo('America/Los_Angeles')).date()
    ast = detect_automated_sales_tax()
    untaxed = _customer_is_export(customer) or resale.resale_covers_tax(customer, today)
    if untaxed:
        return 'NON', '', ast
    code = str(customer.get('qbo_tax_code') or '').strip()
    if not code:
        return '', (
            f'{name} is taxable and has no QuickBooks tax code. '
            'Add a verified resale certificate or set QBO tax code on the customer. '
            'The invoice was kept in the ERP and was not posted.'
        ), ast
    if ast:
        label = tax_code_name(code).upper()
        if code.upper() == 'NON' or label == 'NON':
            return 'NON', '', True
        return 'TAX', '', True
    return code, '', False


def _stamp_invoice_warning(invoice, message):
    if not invoice:
        return
    if message:
        invoice['qbo_warning'] = message
    else:
        invoice.pop('qbo_warning', None)
    if not invoice.get('id'):
        return
    invoices = load_invoices()
    changed = False
    for row in invoices:
        if row.get('id') != invoice.get('id'):
            continue
        if message:
            row['qbo_warning'] = message
        else:
            row.pop('qbo_warning', None)
        changed = True
    if changed:
        save_invoices(invoices)


def _qbo_item_name(item, settings):
    """Glass uses the IGU item. A service keeps its own QuickBooks item and is not folded into that amount."""
    from documents import item_type
    explicit = str((item or {}).get('qbo_item_name') or '').strip()
    if explicit:
        return explicit
    default_item = settings.get('default_item') or DEFAULT_ITEM
    kind = str((item or {}).get('kind') or '')
    if kind == 'irregular_surcharge':
        return settings.get('irregular_item') or DEFAULT_IRREGULAR_ITEM
    if kind == 'dwg_creation':
        return settings.get('dwg_item') or DEFAULT_DWG_ITEM
    if item_type(item) == 'service' or kind in {'fee', 'surcharge', 'charge', 'shipping', 'crane', 'delivery', 'service'}:
        label = str((item or {}).get('name') or (item or {}).get('label') or 'Service').strip() or 'Service'
        mapped = (settings.get('extra_items') or {}).get(label) or settings.get('service_item') or ''
        return mapped or label
    return default_item


def _document_lines(invoice, tax_code=None):
    settings = load_settings()
    default_item = settings.get('default_item') or DEFAULT_ITEM
    lines = []
    source = invoice.get('lines') or invoice.get('items') or []
    for item in source:
        amount = money(item.get('total') if item.get('total') not in (None, '') else item.get('amount'))
        if amount <= 0 and item.get('price_pc') and item.get('pcs'):
            amount = round(money(item.get('price_pc')) * money(item.get('pcs')), 2)
        if amount <= 0:
            continue
        from documents import item_type
        if item_type(item) == 'service' and item.get('qty') in (None, ''):
            qty = 1
        elif item.get('qty') not in (None, ''):
            qty = item.get('qty')
        else:
            qty = item.get('pcs') or 1
        unit = item.get('unit_price') if item.get('unit_price') not in (None, '') else item.get('price_pc') or amount
        description = item.get('description') or item.get('name') or default_item
        lines.append(_sales_line(description, qty, unit, amount, _qbo_item_name(item, settings), tax_code))
    for charge in invoice.get('extra_charges') or []:
        label = charge.get('label') or charge.get('name') or 'Extra'
        amount = money(charge.get('amount'))
        if amount <= 0:
            continue
        service = {'name': label, 'label': label, 'item_type': 'service', 'kind': 'service'}
        lines.append(_sales_line(label, 1, amount, amount, _qbo_item_name(service, settings), tax_code))
    if not lines and money(invoice.get('total')) > 0:
        total = money(invoice.get('total'))
        lines.append(_sales_line(default_item, 1, total, total, default_item, tax_code))
    discount = money(invoice.get('discount_amount')) + money(invoice.get('additional_discount_amount'))
    if discount > 0:
        lines.append({
            'Amount': discount,
            'DetailType': 'DiscountLineDetail',
            'DiscountLineDetail': {'PercentBased': False},
        })
    return lines


def note_usd_canada_links(customers):
    """Flag a Canada-company link that is already USD. Do not change QuickBooks."""
    preview = _load('qbo_import_preview_ca.json', [])
    known = {}
    if isinstance(preview, list):
        for row in preview:
            if isinstance(row, dict) and row.get('qbo_id') is not None:
                known[str(row.get('qbo_id'))] = str(row.get('currency') or '').lower()
    with connection_scope('ca'):
        settings = load_settings()
        flagged = set(str(item) for item in (settings.get('usd_customer_flags') or []))
        fresh = False
        for link in load_links():
            if link.get('kind') != 'customer' or (link.get('connection') or 'us') != 'ca':
                continue
            customer_id = str(link.get('erp_id') or '')
            customer = (customers or {}).get(customer_id) or {}
            if not is_canadian(customer):
                continue
            remote = str(link.get('qbo_currency') or known.get(str(link.get('qbo_id'))) or '').lower()
            if remote != 'usd' or customer_id in flagged:
                continue
            flagged.add(customer_id)
            fresh = True
            log(
                'error',
                f"{customer.get('name') or customer_id} is linked to QuickBooks customer {link.get('qbo_id')} "
                'in the Canada company as USD. That QuickBooks customer was not changed.',
            )
        if fresh:
            settings = load_settings()
            settings['usd_customer_flags'] = sorted(flagged)
            save_settings(settings)


def push_customer(customer_id):
    customers = load_customers()
    customer = customers.get(customer_id) or {}
    key = 'ca' if is_canadian(customer) else 'us'
    if _connection_key() != key:
        with connection_scope(key):
            return push_customer(customer_id)
    if not connected():
        return None
    if not customer:
        return None
    existing = find_link('customer', erp_id=customer_id)
    if _connection_key() == 'ca' or is_canadian(customer):
        currency = 'CAD'
    else:
        currency = str(customer.get('credit_currency') or 'usd').upper()
        if currency not in {'USD', 'CAD'}:
            currency = 'USD'
    if existing and _connection_key() == 'ca' and str(existing.get('qbo_currency') or '').lower() == 'usd':
        note_usd_canada_links(customers)
        log(
            'error',
            f"{customer.get('name') or customer_id} is already a USD customer in the Canada QuickBooks company. "
            'The ERP left that customer unchanged.',
        )
        return None
    payload = {
        'DisplayName': customer.get('name') or customer_id,
        'CompanyName': customer.get('name') or '',
        'PrimaryEmailAddr': {'Address': customer.get('email') or ''},
        'PrimaryPhone': {'FreeFormNumber': customer.get('phone') or ''},
        'BillAddr': {
            'Line1': _clean_address(customer.get('address')),
            'City': _clean_address(customer.get('city')),
            'CountrySubDivisionCode': _clean_address(customer.get('state')),
            'PostalCode': _clean_address(customer.get('zip')),
        },
        'CurrencyRef': {'value': currency},
    }
    term = _term_ref(customer.get('payment_terms') or 'Net 30')
    if term:
        payload['SalesTermRef'] = term
    try:
        if existing:
            payload['Id'] = existing['qbo_id']
            payload['SyncToken'] = existing['sync_token']
            payload['sparse'] = True
            data = _post_entity('customer', payload)
        else:
            data = _post_entity('customer', payload)
        remote = data.get('Customer') or {}
        if remote:
            remote_currency = str((remote.get('CurrencyRef') or {}).get('value') or currency).lower()
            upsert_link(
                'customer', customer_id, remote.get('Id'), remote.get('SyncToken'),
                existing.get('origin') if existing else 'erp', qbo_currency=remote_currency,
            )
            log('info', f"Saved {customer.get('name')} in QuickBooks.")
        return remote
    except QuickBooksError as exc:
        log('error', f'Customer {customer_id}: {exc}')
        return None


def deactivate_customer(customer_id):
    if not connected():
        return None
    existing = find_link('customer', erp_id=customer_id)
    if not existing or existing.get('origin') == 'qbo':
        return None
    try:
        _post_entity('customer', {
            'Id': existing['qbo_id'],
            'SyncToken': existing['sync_token'],
            'sparse': True,
            'Active': False,
        })
        log('info', f'Marked QuickBooks customer {existing["qbo_id"]} inactive.')
    except QuickBooksError as exc:
        log('error', f'Customer {customer_id}: {exc}')
    return None


def _post_entity(entity, payload):
    realm = load_tokens()['realm_id']
    try:
        return api_post(f'/v3/company/{realm}/{entity}', payload)
    except QuickBooksError as exc:
        if exc.sync_conflict and payload.get('Id'):
            current = api_get(f"/v3/company/{realm}/{entity}/{payload['Id']}")
            keys = {'customer': 'Customer', 'invoice': 'Invoice', 'creditmemo': 'CreditMemo', 'payment': 'Payment'}
            remote = current.get(keys.get(entity, '')) or {}
            if not remote:
                for value in current.values():
                    if isinstance(value, dict) and value.get('Id'):
                        remote = value
                        break
            kind = {'customer': 'customer', 'invoice': 'invoice', 'creditmemo': 'credit', 'payment': 'payment'}[entity]
            if remote.get('Id'):
                rows = load_links()
                for item in rows:
                    if item.get('kind') == kind and str(item.get('qbo_id')) == str(remote.get('Id')):
                        item['sync_token'] = str(remote.get('SyncToken') or '0')
                save_links(rows)
            log('error', f'QuickBooks SyncToken conflict on {entity} {payload.get("Id")}. The ERP copy was left as saved here.')
            return {}
        raise


def _canada_invoice_memo(invoice):
    """Customer-facing registration numbers. Omitted when the customer has none."""
    if (invoice or {}).get('issuer') != 'ca' or (invoice or {}).get('kind') == 'intercompany':
        return ''
    province = str(invoice.get('ship_province') or '').strip().upper()
    lines = []
    qst = str(invoice.get('qst_number') or '').strip()
    pst = str(invoice.get('pst_number') or '').strip()
    if province == 'QC' and qst:
        lines.append(f'QST: {qst}')
    elif pst and province in {'BC', 'SK', 'MB'}:
        lines.append(f'PST: {pst}')
    gst = str(invoice.get('seller_gst_number') or '').strip()
    if gst:
        lines.insert(0, f'GST# {gst}')
    return '\n'.join(lines)


def settings_url(message='', issuer=''):
    """Where an error should send an admin: the QuickBooks card it names, when it names one."""
    text = str(message or '')
    lowered = text.lower()
    company = ''
    if 'canada quickbooks' in lowered or '123146408064299' in text or '(canada)' in lowered:
        company = 'ca'
    elif '9341456057091137' in text or 'Ora Glass Inc' in text:
        company = 'us'
    elif issuer in {'us', 'ca'}:
        company = issuer
    if not company:
        return '/settings/quickbooks'
    return f'/settings/quickbooks?company={company}#{company}'


def _company_for_push():
    key = _connection_key()
    for item_key, label, _currency in CONNECTIONS:
        if item_key == key:
            realm = US_REALM if key == 'us' else CANADA_REALM
            return label, realm
    return 'QuickBooks', ''


def _record_invoice_sync(invoice, status, error='', qbo_id='', doc_number='', realm_id=''):
    """Save the QuickBooks result on the ERP invoice. A missing connection is not a silent skip."""
    if not invoice or not invoice.get('id'):
        return
    invoices = load_invoices()
    for row in invoices:
        if row.get('id') != invoice.get('id'):
            continue
        row['qbo_sync'] = status
        if qbo_id:
            row['qbo_id'] = str(qbo_id)
        if doc_number:
            row['qbo_doc_number'] = str(doc_number)
        if realm_id:
            row['qbo_realm_id'] = str(realm_id)
        if error:
            row['qbo_error'] = error
            row['qbo_warning'] = error
        else:
            row.pop('qbo_error', None)
            row.pop('qbo_warning', None)
        invoice['qbo_sync'] = status
        if qbo_id:
            invoice['qbo_id'] = str(qbo_id)
        if doc_number:
            invoice['qbo_doc_number'] = str(doc_number)
        if realm_id:
            invoice['qbo_realm_id'] = str(realm_id)
        if error:
            invoice['qbo_error'] = error
            invoice['qbo_warning'] = error
        else:
            invoice.pop('qbo_error', None)
            invoice.pop('qbo_warning', None)
    save_invoices(invoices)


_INVOICE_REPLACE = {}


def begin_invoice_replace(qbo_id, sync_token, doc_number=''):
    """The next invoice push updates this QuickBooks invoice instead of creating one."""
    _INVOICE_REPLACE['qbo_id'] = str(qbo_id or '')
    _INVOICE_REPLACE['sync_token'] = str(sync_token or '0')
    _INVOICE_REPLACE['doc_number'] = str(doc_number or '')


def clear_invoice_replace():
    _INVOICE_REPLACE.clear()


def _fetch_remote_invoice(qbo_id):
    realm = load_tokens()['realm_id']
    data = api_get(f"/v3/company/{realm}/invoice/{qbo_id}")
    remote = data.get('Invoice') if isinstance(data, dict) else None
    if isinstance(remote, dict) and str(remote.get('Id') or '') == str(qbo_id):
        return remote
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, dict) and str(value.get('Id') or '') == str(qbo_id):
                return value
    return None


def prepare_replacement(invoice):
    """Look at QuickBooks before creating a new-numbered replacement. Nothing is changed."""
    key = (invoice or {}).get('issuer') or 'us'
    if _connection_key() != key:
        with connection_scope(key):
            return prepare_replacement(invoice)
    if not invoice or invoice.get('qbo_origin') or invoice.get('source') == 'quickbooks':
        return 'local', None
    link = find_link('invoice', erp_id=invoice.get('id'))
    if not link or link.get('origin') == 'qbo':
        return 'local', None
    company, realm = _company_for_push()
    number = invoice.get('number') or 'the invoice'
    if not connected():
        return 'error', (
            f'QuickBooks is not connected for {company}'
            + (f' (realm {realm})' if realm else '')
            + f', so {number} was not regenerated. Reconnect, then try again.'
        )
    try:
        remote = _fetch_remote_invoice(link.get('qbo_id'))
    except QuickBooksError as exc:
        return 'error', str(exc)
    if not remote:
        return 'error', f'QuickBooks invoice {link.get("qbo_id")} was not found, so {number} was not regenerated.'
    log('info', f'Replacement for {number} will be a new invoice. QuickBooks id {remote.get("Id")} is voided only after payments move.')
    return 'linked', remote


def payments_linked_to_invoice(qbo_id):
    """QuickBooks payment ids whose lines still point at this invoice. None if the lookup fails."""
    try:
        rows = query_all('select * from Payment')
    except QuickBooksError as exc:
        log('error', f'Could not list QuickBooks payments before voiding invoice {qbo_id}: {exc}')
        return None
    found = []
    for row in rows or []:
        for line in row.get('Line') or []:
            for txn in line.get('LinkedTxn') or []:
                if str(txn.get('TxnId') or '') == str(qbo_id) and txn.get('TxnType') == 'Invoice':
                    found.append(str(row.get('Id')))
                    break
    return found


def void_unlinked_invoice(qbo_id, sync_token='0'):
    """Void a QuickBooks invoice that no longer has a payment pointed at it."""
    linked = payments_linked_to_invoice(qbo_id)
    if linked is None:
        return False, f'QuickBooks payments for invoice {qbo_id} could not be checked, so it was not voided.'
    if linked:
        return False, (
            f'QuickBooks invoice {qbo_id} still has a linked payment ({", ".join(linked)}), so it was not voided.'
        )
    log('info', f'Voiding QuickBooks invoice {qbo_id} after its payments were moved.')
    try:
        realm = load_tokens()['realm_id']
        api_post(
            f"/v3/company/{realm}/invoice?operation=void",
            {'Id': str(qbo_id), 'SyncToken': str(sync_token or '0')},
        )
    except QuickBooksError as exc:
        return False, f'QuickBooks invoice {qbo_id} was not voided: {exc}'
    log('info', f'Voided QuickBooks invoice {qbo_id}.')
    return True, ''


def push_document(invoice):
    key = (invoice or {}).get('issuer') or 'us'
    if _connection_key() != key:
        with connection_scope(key):
            return push_document(invoice)
    if not invoice or invoice.get('qbo_origin') or invoice.get('source') == 'quickbooks':
        return None
    if invoice.get('voided'):
        return void_document(invoice)
    company, realm = _company_for_push()
    if not connected():
        message = (
            f'QuickBooks is not connected for {company}'
            + (f' (realm {realm})' if realm else '')
            + '. Reconnect that company, then use Send to QuickBooks.'
        )
        _record_invoice_sync(invoice, 'not_connected', error=message, realm_id=realm)
        log('error', message)
        return None
    kind = 'credit' if invoice.get('doc_type') == 'credit_note' else 'invoice'
    entity = 'creditmemo' if kind == 'credit' else 'invoice'
    response_key = 'CreditMemo' if kind == 'credit' else 'Invoice'
    replacement = dict(_INVOICE_REPLACE) if kind == 'invoice' and _INVOICE_REPLACE.get('qbo_id') else None
    existing = find_link(kind, erp_id=invoice.get('id'))
    if existing and not replacement:
        _record_invoice_sync(
            invoice, 'synced', qbo_id=existing.get('qbo_id') or '',
            doc_number=invoice.get('qbo_doc_number') or invoice.get('number') or '',
            realm_id=existing.get('realm_id') or realm,
        )
        return {'Id': existing.get('qbo_id'), 'DocNumber': invoice.get('qbo_doc_number') or ''}
    tax_code = None
    ship_to = False
    selling = load_customers().get(invoice.get('customer_id') or '') or {}
    if _connection_key() == 'ca':
        tax_code = str(invoice.get('qbo_tax_code') or '').strip()
        warning = ''
        if not tax_code:
            tax_code, warning = canada_tax_code(selling, invoice.get('ship_province'))
        if warning:
            _stamp_invoice_warning(invoice, warning)
            _record_invoice_sync(invoice, 'error', error=warning, realm_id=realm)
            log('error', warning)
            return None
    elif _connection_key() == 'us':
        tax_code, warning, ship_to = us_invoice_tax(selling)
        if warning:
            _stamp_invoice_warning(invoice, warning)
            _record_invoice_sync(invoice, 'error', error=warning, realm_id=realm)
            log('error', warning)
            return None
    books_customer = load_customers().get(invoice.get('customer_id') or '') or {}
    if books_customer.get('books_entity') == 'ca' or (invoice.get('kind') == 'intercompany'):
        qbo_id = match_intercompany_customer() or INTERCOMPANY_QBO_CUSTOMER_ID
        customer_link = {'qbo_id': qbo_id}
    else:
        customer_link = find_link('customer', erp_id=invoice.get('customer_id'))
    if not customer_link:
        push_customer(invoice.get('customer_id'))
        customer_link = find_link('customer', erp_id=invoice.get('customer_id'))
    if not customer_link:
        name = books_customer.get('name') or invoice.get('company') or invoice.get('customer_id') or 'The customer'
        message = f'{name} is not in {company}' + (f' (realm {realm})' if realm else '') + '.'
        _record_invoice_sync(invoice, 'error', error=message, realm_id=realm)
        log('error', f"Invoice {invoice.get('number') or invoice.get('id')} was not sent. {message}")
        return None
    invoice_currency = str(invoice.get('currency') or 'usd').upper()
    if _connection_key() == 'ca':
        invoice_currency = 'CAD'
    payload = {
        'CustomerRef': {'value': customer_link['qbo_id']},
        'CurrencyRef': {'value': invoice_currency},
        'TxnDate': invoice.get('invoice_date') or _today(),
        'DocNumber': str(invoice.get('number') or '')[:21],
        'Line': _document_lines(invoice, tax_code),
        'PrivateNote': invoice.get('reason') or invoice.get('project') or '',
    }
    memo = _canada_invoice_memo(invoice)
    if memo and _connection_key() == 'ca':
        # CustomerMemo prints on the QuickBooks invoice. Custom fields need a
        # DefinitionId already created in the company, so a missing one would
        # reject the invoice. The memo does not.
        payload['CustomerMemo'] = {'value': memo}
    if kind == 'invoice' and invoice.get('due_date'):
        payload['DueDate'] = invoice['due_date']
    customer = load_customers().get(invoice.get('customer_id') or '') or {}
    if ship_to:
        payload['ShipAddr'] = {
            'Line1': _clean_address(customer.get('address')),
            'City': _clean_address(customer.get('city')),
            'CountrySubDivisionCode': _clean_address(customer.get('us_state') or customer.get('state')),
            'PostalCode': _clean_address(customer.get('zip')),
            'Country': 'USA',
        }
    term = _term_ref(invoice.get('payment_terms') or customer.get('payment_terms') or 'Net 30')
    if term:
        payload['SalesTermRef'] = term
    if replacement:
        payload['Id'] = replacement['qbo_id']
        payload['SyncToken'] = replacement.get('sync_token') or '0'
        payload['sparse'] = True
        if replacement.get('doc_number'):
            payload['DocNumber'] = str(replacement['doc_number'])[:21]
        log('info', (
            f"Sparse update of QuickBooks invoice {payload['Id']} "
            f"({payload.get('DocNumber') or 'same number'})."
        ))
    try:
        data = _post_entity(entity, payload)
    except QuickBooksError as exc:
        message = str(exc)
        _record_invoice_sync(invoice, 'error', error=message, realm_id=realm)
        log('error', f"Document {invoice.get('number') or invoice.get('id')}: {message}")
        return None
    finally:
        if replacement:
            clear_invoice_replace()
    remote = data.get(response_key) or {}
    if replacement and str(remote.get('Id') or '') != str(replacement['qbo_id']):
        message = (
            f'QuickBooks returned invoice {remote.get("Id") or "nothing"} '
            f'instead of updating {replacement["qbo_id"]}.'
        )
        _record_invoice_sync(invoice, 'error', error=message, realm_id=realm)
        log('error', message)
        return None
    if remote.get('Id'):
        upsert_link(kind, invoice.get('id'), remote.get('Id'), remote.get('SyncToken'), 'erp', realm_id=realm)
        _record_invoice_sync(
            invoice, 'synced',
            qbo_id=remote.get('Id'),
            doc_number=remote.get('DocNumber') or invoice.get('number') or '',
            realm_id=realm,
        )
        log('info', f"Sent {invoice.get('number') or invoice.get('id')} to QuickBooks.")
    return remote


def push_document_id(invoice_id):
    invoice = next((row for row in load_invoices() if row.get('id') == invoice_id), None)
    try:
        return push_document(invoice)
    except QuickBooksError as exc:
        _record_invoice_sync(invoice, 'error', error=str(exc))
        log('error', f'Document {invoice_id}: {exc}')
        return None


def void_document(invoice):
    """Void the QuickBooks copy. None means there is nothing to void; False means the void failed."""
    key = (invoice or {}).get('issuer') or 'us'
    if _connection_key() != key:
        with connection_scope(key):
            return void_document(invoice)
    if not invoice:
        return None
    kind = 'credit' if invoice.get('doc_type') == 'credit_note' else 'invoice'
    entity = 'creditmemo' if kind == 'credit' else 'invoice'
    link = find_link(kind, erp_id=invoice.get('id'))
    if not link or link.get('origin') == 'qbo':
        return None
    company, realm = _company_for_push()
    if not connected():
        message = (
            f'QuickBooks is not connected for {company}'
            + (f' (realm {realm})' if realm else '')
            + f', so {invoice.get("number") or "the invoice"} was not voided there. Reconnect, then regenerate again.'
        )
        _record_invoice_sync(
            invoice, 'error', error=message,
            qbo_id=link.get('qbo_id') or '', realm_id=link.get('realm_id') or realm,
        )
        log('error', message)
        return False
    try:
        realm = load_tokens()['realm_id']
        linked = payments_linked_to_invoice(link['qbo_id'])
        if linked is None or linked:
            message = (
                f'QuickBooks invoice {link["qbo_id"]} still has a linked payment, so it was not voided.'
                if linked else
                f'QuickBooks payments for invoice {link["qbo_id"]} could not be checked, so it was not voided.'
            )
            _record_invoice_sync(invoice, 'error', error=message, qbo_id=link.get('qbo_id') or '', realm_id=realm)
            log('error', message)
            return False
        log('info', f"Voiding QuickBooks {entity} {link['qbo_id']}.")
        api_post(f"/v3/company/{realm}/{entity}?operation=void", {'Id': link['qbo_id'], 'SyncToken': link['sync_token']})
        _record_invoice_sync(invoice, 'voided', qbo_id=link.get('qbo_id') or '', realm_id=realm)
        log('info', f"Voided QuickBooks {entity} {link['qbo_id']}.")
    except QuickBooksError as exc:
        _record_invoice_sync(invoice, 'error', error=str(exc), realm_id=realm)
        log('error', f'Void {invoice.get("id")}: {exc}')
        return False
    return True


def _fetch_remote_payment(qbo_id):
    realm = load_tokens()['realm_id']
    data = api_get(f"/v3/company/{realm}/payment/{qbo_id}")
    remote = data.get('Payment') if isinstance(data, dict) else None
    if isinstance(remote, dict) and str(remote.get('Id') or '') == str(qbo_id):
        return remote
    return None


def _repoint_payment(payment_qbo_id, old_invoice_id, new_invoice_id):
    """Point one QuickBooks payment line at the replacement invoice."""
    remote = _fetch_remote_payment(payment_qbo_id)
    if not remote:
        raise QuickBooksError(f'QuickBooks payment {payment_qbo_id} was not found.')
    lines = []
    changed = False
    for line in remote.get('Line') or []:
        row = dict(line)
        linked = []
        for txn in row.get('LinkedTxn') or []:
            updated = dict(txn)
            if str(updated.get('TxnId') or '') == str(old_invoice_id) and updated.get('TxnType') == 'Invoice':
                updated['TxnId'] = str(new_invoice_id)
                changed = True
            linked.append(updated)
        if linked:
            row['LinkedTxn'] = linked
        lines.append(row)
    if not changed:
        log('info', f'QuickBooks payment {payment_qbo_id} is not linked to invoice {old_invoice_id}.')
        return remote
    realm = load_tokens()['realm_id']
    data = api_post(f'/v3/company/{realm}/payment', {
        'Id': remote.get('Id'),
        'SyncToken': remote.get('SyncToken') or '0',
        'sparse': True,
        'Line': lines,
    })
    updated = data.get('Payment') or {}
    log('info', f'QuickBooks payment {payment_qbo_id} now applies to invoice {new_invoice_id}.')
    return updated or remote


def repoint_payments_then_void(old_qbo_id, new_qbo_id, payment_ids):
    """Create-then-relink-then-void. The new invoice must already exist.

    A failed step does not void the old invoice. A payment that still points
    at the old invoice blocks the void.
    """
    old_qbo_id = str(old_qbo_id or '')
    new_qbo_id = str(new_qbo_id or '')
    log('info', f'Relinking QuickBooks payments from invoice {old_qbo_id} to {new_qbo_id}.')
    for payment_id in payment_ids or []:
        try:
            _repoint_payment(payment_id, old_qbo_id, new_qbo_id)
        except QuickBooksError as exc:
            message = f'QuickBooks payment {payment_id} was not moved to invoice {new_qbo_id}: {exc}'
            log('error', message)
            return False, message
        still = _fetch_remote_payment(payment_id) or {}
        for line in still.get('Line') or []:
            for txn in line.get('LinkedTxn') or []:
                if str(txn.get('TxnId') or '') == old_qbo_id and txn.get('TxnType') == 'Invoice':
                    message = (
                        f'QuickBooks payment {payment_id} still points at invoice {old_qbo_id}, '
                        'so that invoice was not voided.'
                    )
                    log('error', message)
                    return False, message
    log('info', f'Voiding QuickBooks invoice {old_qbo_id} after its payments were moved.')
    link_sync = '0'
    remote = _fetch_remote_invoice(old_qbo_id) or {}
    if remote.get('SyncToken') is not None:
        link_sync = str(remote.get('SyncToken'))
    try:
        realm = load_tokens()['realm_id']
        api_post(
            f"/v3/company/{realm}/invoice?operation=void",
            {'Id': old_qbo_id, 'SyncToken': link_sync},
        )
    except QuickBooksError as exc:
        message = f'QuickBooks invoice {old_qbo_id} was not voided: {exc}'
        log('error', message)
        return False, message
    log('info', f'Voided QuickBooks invoice {old_qbo_id}.')
    return True, ''


def _record_payment_sync(payment, status, error='', qbo_id='', realm_id='', sync_token=''):
    """Save the QuickBooks result on the ERP payment. A missing connection is not a silent skip."""
    if not payment or not payment.get('id'):
        return
    payments = load_payments()
    for row in payments:
        if row.get('id') != payment.get('id'):
            continue
        row['qbo_sync'] = status
        if qbo_id:
            row['qbo_id'] = str(qbo_id)
        if realm_id:
            row['qbo_realm_id'] = str(realm_id)
        if sync_token:
            row['qbo_sync_token'] = str(sync_token)
        if error:
            row['qbo_error'] = error
        else:
            row.pop('qbo_error', None)
        payment['qbo_sync'] = status
        if qbo_id:
            payment['qbo_id'] = str(qbo_id)
        if realm_id:
            payment['qbo_realm_id'] = str(realm_id)
        if sync_token:
            payment['qbo_sync_token'] = str(sync_token)
        if error:
            payment['qbo_error'] = error
        else:
            payment.pop('qbo_error', None)
    save_payments(payments)


def _payment_invoice_lines(payment):
    """Link each allocation to the QuickBooks invoice id already stored on that invoice."""
    lines = []
    missing = []
    for allocation in payment.get('allocations') or []:
        if allocation.get('voided') or allocation.get('target_type') != 'invoice':
            continue
        invoice_id = allocation.get('target_id')
        invoice = next((row for row in load_invoices() if row.get('id') == invoice_id), None)
        qbo_id = str((invoice or {}).get('qbo_id') or '').strip()
        if not qbo_id:
            link = find_link('invoice', erp_id=invoice_id)
            qbo_id = str((link or {}).get('qbo_id') or '').strip()
        if not qbo_id:
            push_document_id(invoice_id)
            invoice = next((row for row in load_invoices() if row.get('id') == invoice_id), None)
            qbo_id = str((invoice or {}).get('qbo_id') or '').strip()
            if not qbo_id:
                link = find_link('invoice', erp_id=invoice_id)
                qbo_id = str((link or {}).get('qbo_id') or '').strip()
        if not qbo_id:
            missing.append((invoice or {}).get('number') or invoice_id)
            continue
        lines.append({
            'Amount': money(allocation.get('amount')),
            'LinkedTxn': [{'TxnId': qbo_id, 'TxnType': 'Invoice'}],
        })
    return lines, missing


def _find_remote_payment(customer_qbo_id, paid_on, amount):
    """A QuickBooks payment already recorded for this customer, date, and amount."""
    customer_qbo_id = str(customer_qbo_id or '').strip()
    paid_on = str(paid_on or '')[:10]
    if not customer_qbo_id or not paid_on:
        return None
    safe = customer_qbo_id.replace("'", '')
    try:
        rows = query(
            f"select * from Payment where CustomerRef = '{safe}' and TxnDate = '{paid_on}'"
        )
    except QuickBooksError as exc:
        log('error', f'Could not look for an existing QuickBooks payment: {exc}')
        return None
    target = money(amount)
    for row in rows or []:
        ref = str((row.get('CustomerRef') or {}).get('value') or '')
        if ref and ref != customer_qbo_id:
            continue
        if str(row.get('TxnDate') or '')[:10] != paid_on:
            continue
        if money(row.get('TotalAmt')) == target:
            return row
    return None


def push_payment(payment, force_update=False):
    key = _payment_connection(payment)
    if _connection_key() != key:
        with connection_scope(key):
            return push_payment(payment, force_update)
    if not payment or payment.get('qbo_origin'):
        return None
    company, realm = _company_for_push()
    if payment.get('voided'):
        return None
    if not connected():
        message = (
            f'QuickBooks is not connected for {company}'
            + (f' (realm {realm})' if realm else '')
            + '. Reconnect that company, then use Send to QuickBooks.'
        )
        status = 'error' if payment.get('qbo_id') else 'not_connected'
        _record_payment_sync(payment, status, error=message, realm_id=realm)
        log('error', message)
        return None
    if payment.get('method') == 'credit_note':
        return _push_credit_application(payment)
    existing = find_link('payment', erp_id=payment.get('id'))
    already = str(payment.get('qbo_id') or (existing or {}).get('qbo_id') or '').strip()
    if already and not force_update:
        _record_payment_sync(
            payment, 'synced', qbo_id=already,
            realm_id=(existing or {}).get('realm_id') or realm,
            sync_token=(existing or {}).get('sync_token') or payment.get('qbo_sync_token') or '',
        )
        return {'Id': already}
    lines, missing = _payment_invoice_lines(payment)
    missing_note = ''
    if missing:
        missing_note = 'Not applied to ' + ', '.join(str(item) for item in missing) + ' because that invoice is not in QuickBooks.'
    books_customer = load_customers().get(payment.get('customer_id') or '') or {}
    if books_customer.get('books_entity') == 'ca':
        qbo_id = match_intercompany_customer() or INTERCOMPANY_QBO_CUSTOMER_ID
        customer_link = {'qbo_id': qbo_id} if qbo_id else None
    else:
        customer_link = find_link('customer', erp_id=payment.get('customer_id'))
        if not customer_link:
            push_customer(payment.get('customer_id'))
            customer_link = find_link('customer', erp_id=payment.get('customer_id'))
    if not customer_link:
        message = f"Payment {payment.get('id')} was not sent because the customer is not in QuickBooks."
        _record_payment_sync(payment, 'error', error=message, realm_id=realm)
        log('error', message)
        return None
    adopted = None
    if not already:
        adopted = _find_remote_payment(customer_link['qbo_id'], payment.get('date'), payment.get('amount'))
        if adopted and adopted.get('Id'):
            already = str(adopted.get('Id'))
            if not lines:
                upsert_link(
                    'payment', payment.get('id'), already, adopted.get('SyncToken'), 'erp', realm_id=realm,
                )
                _record_payment_sync(
                    payment, 'synced', error=missing_note, qbo_id=already, realm_id=realm,
                    sync_token=adopted.get('SyncToken') or '0',
                )
                log('info', f"Payment {payment.get('id')} matches QuickBooks payment {already}.")
                return adopted
    payload = {
        'CustomerRef': {'value': customer_link['qbo_id']},
        'TotalAmt': money(payment.get('amount')),
        'TxnDate': payment.get('date') or _today(),
        'CurrencyRef': {'value': str(payment.get('currency') or 'usd').upper()},
        'PrivateNote': payment.get('reference') or payment.get('notes') or '',
    }
    if lines or already:
        payload['Line'] = lines
    if already:
        payload['Id'] = already
        payload['SyncToken'] = (
            (adopted or {}).get('SyncToken')
            or (existing or {}).get('sync_token')
            or payment.get('qbo_sync_token')
            or '0'
        )
        payload['sparse'] = True
    try:
        data = _post_entity('payment', payload)
    except QuickBooksError as exc:
        _record_payment_sync(payment, 'error', error=str(exc), qbo_id=already, realm_id=realm)
        log('error', f"Payment {payment.get('id')}: {exc}")
        return None
    remote = data.get('Payment') or {}
    if remote.get('Id'):
        upsert_link(
            'payment', payment.get('id'), remote.get('Id'), remote.get('SyncToken'),
            (existing or {}).get('origin') or 'erp', realm_id=realm,
        )
        _record_payment_sync(
            payment, 'synced', error=missing_note, qbo_id=remote.get('Id'), realm_id=realm,
            sync_token=remote.get('SyncToken') or '',
        )
        log('info', f"Sent payment {payment.get('id')} to QuickBooks.")
    return remote


def _push_credit_application(payment):
    if find_link('payment', erp_id=payment.get('id')):
        return None
    credit = find_link('credit', erp_id=payment.get('credit_note_id'))
    invoice_id = None
    amount = money(payment.get('amount'))
    for allocation in payment.get('allocations') or []:
        if allocation.get('target_type') == 'invoice':
            invoice_id = allocation.get('target_id')
            amount = money(allocation.get('amount'))
    invoice = find_link('invoice', erp_id=invoice_id) if invoice_id else None
    customer_link = find_link('customer', erp_id=payment.get('customer_id'))
    if not (credit and invoice and customer_link):
        log('error', f"Credit application {payment.get('id')} was not sent because QuickBooks is missing the invoice or credit memo.")
        return None
    payload = {
        'CustomerRef': {'value': customer_link['qbo_id']},
        'TotalAmt': 0,
        'TxnDate': payment.get('date') or _today(),
        'Line': [
            {'Amount': amount, 'LinkedTxn': [{'TxnId': invoice['qbo_id'], 'TxnType': 'Invoice'}]},
            {'Amount': amount, 'LinkedTxn': [{'TxnId': credit['qbo_id'], 'TxnType': 'CreditMemo'}]},
        ],
    }
    try:
        data = _post_entity('payment', payload)
    except QuickBooksError as exc:
        _record_payment_sync(payment, 'error', error=str(exc))
        log('error', f"Credit application {payment.get('id')}: {exc}")
        return None
    remote = data.get('Payment') or {}
    if remote.get('Id'):
        upsert_link('payment', payment.get('id'), remote.get('Id'), remote.get('SyncToken'), 'erp', realm_id=load_tokens().get('realm_id'))
        _record_payment_sync(
            payment, 'synced', qbo_id=remote.get('Id'),
            realm_id=load_tokens().get('realm_id') or '',
            sync_token=remote.get('SyncToken') or '',
        )
    return remote


def void_payment(payment):
    key = _payment_connection(payment)
    if _connection_key() != key:
        with connection_scope(key):
            return void_payment(payment)
    if not connected() or not payment:
        return None
    link = find_link('payment', erp_id=payment.get('id'))
    if not link or link.get('origin') == 'qbo':
        return None
    try:
        realm = load_tokens()['realm_id']
        api_post(f"/v3/company/{realm}/payment?operation=void", {'Id': link['qbo_id'], 'SyncToken': link['sync_token']})
        log('info', f"Voided QuickBooks payment {link['qbo_id']}.")
    except QuickBooksError as exc:
        log('error', f'Void payment {payment.get("id")}: {exc}')
    return None


def verify_webhook(payload, signature):
    secret = (os.environ.get('QBO_WEBHOOK_VERIFIER') or '').strip()
    if not secret or not signature:
        return False
    digest = base64.b64encode(hmac.new(secret.encode(), payload, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(digest, signature.strip())


def handle_webhook(payload):
    body = json.loads(payload.decode() or '{}')
    for note in body.get('eventNotifications') or []:
        key = connection_for_realm(note.get('realmId'))
        if not key:
            log('error', f"Ignored a QuickBooks webhook for realm {note.get('realmId')}.")
            continue
        with connection_scope(key):
            settings = load_settings()
            settings['last_webhook'] = _now()
            settings['last_webhook_error'] = ''
            save_settings(settings)
            try:
                for entity in ((note.get('dataChangeEvent') or {}).get('entities') or []):
                    _handle_event(entity.get('name'), str(entity.get('id') or ''), entity.get('operation') or 'Create')
            except QuickBooksError as exc:
                settings = load_settings()
                settings['last_webhook_error'] = str(exc)
                save_settings(settings)
                log('error', f'QuickBooks webhook failed: {exc}')
    return {'ok': True}


def _handle_event(name, qbo_id, operation):
    if name not in {'Customer', 'Invoice', 'Payment', 'CreditMemo'} or not qbo_id:
        return
    if not connected():
        log('error', f'Ignored QuickBooks {name} {qbo_id} because this company is not connected.')
        return
    if operation in {'Void', 'Delete'}:
        _void_from_qbo(name, qbo_id)
        return
    realm = load_tokens()['realm_id']
    data = api_get(f"/v3/company/{realm}/{_entity_path(name)}/{qbo_id}")
    row = None
    for value in data.values():
        if isinstance(value, dict) and str(value.get('Id') or '') == qbo_id:
            row = value
            break
    if not row:
        log('error', f'QuickBooks did not return {name} {qbo_id}.')
        return
    if name == 'Customer':
        _ingest_customer_change(row)
    elif name == 'Invoice':
        _ingest_invoice(row)
    elif name == 'CreditMemo':
        _ingest_credit(row)
    elif name == 'Payment':
        _ingest_payment(row)


def _ingest_customer_change(row):
    link = find_link('customer', qbo_id=row.get('Id'))
    if link:
        _remember_token('customer', row)
        if link.get('origin') == 'erp':
            return
        customers = load_customers()
        customer = customers.get(link['erp_id'])
        if not customer:
            return
        if customer.get('books_entity') != 'ca':
            customer['name'] = row.get('DisplayName') or customer.get('name')
        email = ((row.get('PrimaryEmailAddr') or {}).get('Address')) or customer.get('email')
        customer['email'] = email
        customer['phone'] = ((row.get('PrimaryPhone') or {}).get('FreeFormNumber')) or customer.get('phone')
        customers[link['erp_id']] = customer
        save_customers(customers)
        drain_pending(row.get('Id'))
        return
    import customer_accounts
    from app import new_customer_id, reconcile_duplicate_customers
    customers = load_customers()
    display = row.get('DisplayName') or 'customer'
    books_id = _canada_books_match(display, customers)
    if not books_id and _connection_key() == 'us' and customer_accounts.is_canada_books_name(display):
        reconcile_duplicate_customers()
        customers = load_customers()
        books_id = next(
            (cid for cid, customer in customers.items()
             if customer_accounts.is_canada_books_customer(cid, customer)),
            '',
        )
        if not books_id:
            books_id = 'ora-glass-canada' if 'ora-glass-canada' not in customers else new_customer_id('Ora Glass Canada', customers)
            customers[books_id] = {
                'id': books_id,
                'name': 'Ora Glass (Canada) Inc',
                'books_entity': 'ca',
                'country': 'Canada',
                'status': 'active',
                'tier': 'T1',
                'credit_currency': 'usd',
                'payment_terms': 'Net 30',
            }
    if books_id:
        customers[books_id]['qbo_id'] = str(row.get('Id'))
        save_customers(customers)
        upsert_link(
            'customer', books_id, row.get('Id'), row.get('SyncToken'), 'qbo',
            qbo_currency=(row.get('CurrencyRef') or {}).get('value'),
        )
        log('info', f"Linked {display} from QuickBooks to the Canada books customer.")
        drain_pending(row.get('Id'))
        return
    if row.get('Job') or (row.get('ParentRef') or {}).get('value'):
        log(
            'info',
            f"QuickBooks job {display} (id {row.get('Id')}) stays under its parent customer. "
            'No separate ERP company was created.',
        )
        parent_id = str((row.get('ParentRef') or {}).get('value') or '')
        if parent_id:
            drain_pending(parent_id)
        return
    matched_id, _reason = suggest_match(row, customers)
    if matched_id and matched_id in customers:
        existing = find_link('customer', erp_id=matched_id)
        if existing and str(existing.get('qbo_id') or '') != str(row.get('Id') or ''):
            log(
                'info',
                f"{display} (id {row.get('Id')}) matches {customers[matched_id].get('name') or matched_id}, "
                f"which is already linked to QuickBooks id {existing.get('qbo_id')}. "
                'Open invoices for both QuickBooks customers are imported onto that ERP company.',
            )
            drain_pending(existing.get('qbo_id'))
            drain_pending(row.get('Id'))
            return
        customers[matched_id]['qbo_id'] = str(row.get('Id'))
        save_customers(customers)
        upsert_link(
            'customer', matched_id, row.get('Id'), row.get('SyncToken'), 'qbo',
            realm_id=str(load_tokens().get('realm_id') or '') or None,
            qbo_currency=(row.get('CurrencyRef') or {}).get('value'),
        )
        log('info', f"Linked {display} from QuickBooks to {customers[matched_id].get('name') or matched_id}.")
        drain_pending(row.get('Id'))
        return
    customer_id = new_customer_id(display, customers)
    customers[customer_id] = _customer_from_qbo(row, customer_id)
    customers[customer_id]['qbo_id'] = str(row.get('Id'))
    save_customers(customers)
    upsert_link(
        'customer', customer_id, row.get('Id'), row.get('SyncToken'), 'qbo',
        qbo_currency=(row.get('CurrencyRef') or {}).get('value'),
    )
    log('info', f"Added {row.get('DisplayName')} from QuickBooks.")
    drain_pending(row.get('Id'))


def _void_from_qbo(name, qbo_id):
    kind = {'Invoice': 'invoice', 'CreditMemo': 'credit', 'Payment': 'payment', 'Customer': 'customer'}.get(name)
    link = find_link(kind, qbo_id=qbo_id) if kind else None
    if not link:
        log('info', f'QuickBooks {name} {qbo_id} was voided. It is not in the ERP.')
        return
    if kind in {'invoice', 'credit'}:
        invoices = load_invoices()
        for row in invoices:
            if str(row.get('id')) == str(link['erp_id']) and not row.get('voided'):
                row['voided'] = True
                row['void_reason'] = 'Voided in QuickBooks'
                row['qbo_origin'] = True
        save_invoices(invoices)
    elif kind == 'payment':
        payments = load_payments()
        for row in payments:
            if str(row.get('id')) == str(link['erp_id']) and not row.get('voided'):
                row['voided'] = True
                row['void_reason'] = 'Voided in QuickBooks'
                row['qbo_origin'] = True
        save_payments(payments)
    log('info', f'Voided the ERP copy of QuickBooks {name} {qbo_id}.')


def poll_cdc():
    if not connected():
        return {'skipped': True}
    settings = load_settings()
    since = settings.get('last_cdc') or (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0).isoformat()
    realm = load_tokens()['realm_id']
    data = api_get(
        f"/v3/company/{realm}/cdc?entities=Customer,Invoice,Payment,CreditMemo&changedSince="
        + urllib.parse.quote(since)
    )
    count = 0
    for batch in data.get('CDCResponse') or []:
        for response in batch.get('QueryResponse') or []:
            for name, ingest in (
                ('Customer', _ingest_customer_change),
                ('Invoice', _ingest_invoice),
                ('CreditMemo', _ingest_credit),
                ('Payment', _ingest_payment),
            ):
                for row in response.get(name) or []:
                    if str(row.get('status') or '') in {'Deleted', 'Void'}:
                        _void_from_qbo(name, row.get('Id'))
                    else:
                        ingest(row)
                    count += 1
    settings = load_settings()
    settings['last_cdc'] = _now()
    settings['last_cdc_error'] = ''
    save_settings(settings)
    log('info', f'QuickBooks change poll read {count} records.')
    return {'count': count}


def maybe_poll():
    if os.environ.get('APP_ENV') == 'test':
        return
    for key, _label, _currency in CONNECTIONS:
        with connection_scope(key):
            if not connected():
                continue
            settings = load_settings()
            last = settings.get('last_cdc_epoch') or 0
            if time.time() - float(last) < CDC_INTERVAL:
                continue
            try:
                poll_cdc()
            except QuickBooksError as exc:
                log('error', f'QuickBooks change poll failed: {exc}')
            finally:
                settings = load_settings()
                settings['last_cdc_epoch'] = time.time()
                save_settings(settings)


_CDC_STARTED = False


def _cdc_loop():
    """Read both companies every 15 minutes, including while the site is idle."""
    while True:
        for key, label, _currency in CONNECTIONS:
            with connection_scope(key):
                if not connected():
                    continue
                try:
                    poll_cdc()
                except Exception as exc:
                    logger.exception('QuickBooks change poll failed for %s.', label)
                    try:
                        settings = load_settings()
                        settings['last_cdc'] = _now()
                        settings['last_cdc_error'] = str(exc)
                        save_settings(settings)
                        log('error', f'QuickBooks change poll failed: {exc}')
                    except Exception:
                        logger.exception('Could not store the QuickBooks poll error.')
        time.sleep(CDC_INTERVAL)


def start_cdc_loop():
    """Start the in-process change poll. Production only, and only in the one gunicorn worker."""
    global _CDC_STARTED
    if _CDC_STARTED or os.environ.get('APP_ENV') != 'production':
        return
    _CDC_STARTED = True
    threading.Thread(target=_cdc_loop, name='qbo-cdc', daemon=True).start()
