"""JSON persistence. Paths come from the environment and writes are atomic."""

import json
import logging
import os
import re
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger('ora_glass.storage')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Tier 5 sell prices are exactly twice Tier 2. 40% markup is a 1.40 multiplier, so Tier 5 is a 180% markup.
DEFAULT_TIERS = {
    'T1': {'label': 'Tier 1', 'glass_markup': 0.30, 'spacer_markup': 0.20},
    'T2': {'label': 'Tier 2', 'glass_markup': 0.40, 'spacer_markup': 0.40},
    'T3': {'label': 'Tier 3', 'glass_markup': 0.60, 'spacer_markup': 0.60},
    'T4': {'label': 'Tier 4', 'glass_markup': 0.75, 'spacer_markup': 0.75},
    'T5': {'label': 'Tier 5', 'glass_markup': 1.80, 'spacer_markup': 1.80},
}
TIER_ORDER = ('T1', 'T2', 'T3', 'T4', 'T5')

_locks = {}
_locks_guard = threading.Lock()
_reads = threading.local()


def _cached(key, loader):
    """Return one read of a JSON file for the rest of this request."""
    if not getattr(_reads, 'on', False):
        return loader()
    data = _reads.data
    if key not in data:
        data[key] = loader()
    return data[key]


def _store_cached(key, value):
    if getattr(_reads, 'on', False) and _reads.data is not None:
        _reads.data[key] = value


class read_cache:
    """Hold orders, invoices, payments, quotes, customers, and racks in memory.

    Nested uses share the same copies. A save replaces the cached copy so the
    rest of the request sees it without reading the file again.
    """

    def __enter__(self):
        if getattr(_reads, 'on', False):
            self._outer = True
            return self
        self._outer = False
        _reads.on = True
        _reads.data = {}
        return self

    def __exit__(self, *_args):
        if self._outer:
            return False
        _reads.on = False
        _reads.data = None
        return False


def pricing_settings_path():
    return os.path.join(data_dir(), 'pricing_settings.json')


def load_pricing_settings():
    raw = read_json(pricing_settings_path(), {})
    if not isinstance(raw, dict):
        raw = {}
    def amount(key):
        try:
            value = round(float(raw.get(key, 50)), 2)
        except (TypeError, ValueError):
            value = 50.0
        if value < 0 or value > 100000:
            value = 50.0
        return value
    return {
        'irregular_shape_surcharge': amount('irregular_shape_surcharge'),
        'dwg_creation_fee': amount('dwg_creation_fee'),
    }


def save_pricing_settings(settings):
    if not isinstance(settings, dict):
        raise TypeError('settings must be an object')
    path = pricing_settings_path()
    with lock_for(path):
        current = load_pricing_settings()
        if 'irregular_shape_surcharge' in settings:
            current['irregular_shape_surcharge'] = round(float(settings.get('irregular_shape_surcharge', 50)), 2)
        if 'dwg_creation_fee' in settings:
            current['dwg_creation_fee'] = round(float(settings.get('dwg_creation_fee', 50)), 2)
        atomic_write_json(path, current)


def data_dir():
    """Directory for JSON state. Follows DATA_DIR, else the folder that holds QUOTES_PATH."""
    explicit = os.environ.get('DATA_DIR', '').strip()
    if explicit:
        return explicit
    quotes = os.environ.get('QUOTES_PATH', '').strip()
    if quotes:
        parent = os.path.dirname(os.path.abspath(quotes))
        if parent:
            return parent
    return os.path.join(BASE_DIR, 'data')


def quotes_path():
    explicit = os.environ.get('QUOTES_PATH', '').strip()
    if explicit:
        return explicit
    return os.path.join(data_dir(), 'quotes.json')


def customers_path():
    explicit = os.environ.get('CUSTOMERS_PATH', '').strip()
    if explicit:
        return explicit
    return os.path.join(data_dir(), 'customers.json')


def users_path():
    explicit = os.environ.get('USERS_PATH', '').strip()
    if explicit:
        return explicit
    return os.path.join(data_dir(), 'users.json')


def tiers_path():
    explicit = os.environ.get('TIERS_PATH', '').strip()
    if explicit:
        return explicit
    return os.path.join(data_dir(), 'tiers.json')


def orders_path():
    explicit = os.environ.get('ORDERS_PATH', '').strip()
    if explicit:
        return explicit
    return os.path.join(data_dir(), 'orders.json')


def pricing_search_paths(base_dir=None, data_directory=None):
    """Absolute paths, in order: PRICING_PATH, next to app.py, then DATA_DIR.

    Production main used the relative path data/pricing_base.xlsx. That file is not
    in the deploy, so the workbook never opened. The copy beside app.py is addressed
    from this file's location, not the process working directory.
    """
    base = os.path.abspath(base_dir or BASE_DIR)
    data = os.path.abspath(data_directory or data_dir())
    paths = []
    env = os.environ.get('PRICING_PATH', '').strip()
    if env:
        paths.append(os.path.abspath(env))
    beside_app = os.path.join(base, 'pricing_base.xlsx')
    on_disk = os.path.join(data, 'pricing_base.xlsx')
    for path in (beside_app, on_disk):
        if path not in paths:
            paths.append(path)
    return paths


def resolve_pricing_path(base_dir=None, data_directory=None):
    """First existing pricing workbook, or the path beside app.py when none exist."""
    paths = pricing_search_paths(base_dir, data_directory)
    for candidate in paths:
        if os.path.isfile(candidate):
            return candidate
    return paths[0]


def lock_for(path):
    key = os.path.abspath(path)
    with _locks_guard:
        if key not in _locks:
            _locks[key] = threading.RLock()
        return _locks[key]


def atomic_write_json(path, data):
    """Write JSON via a temp file in the destination directory, then replace it."""
    destination = os.path.abspath(path)
    directory = os.path.dirname(destination)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.tmp-', suffix='.json', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, destination)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def read_json(path, default):
    if not path or not os.path.exists(path):
        return default
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        logger.exception('Failed to read %s', path)
        return default


def _read_quote_list(path):
    data = read_json(path, [])
    if isinstance(data, list):
        return data
    logger.error('Quotes file %s is not a list', path)
    return []


def quote_display_number(quote):
    """The number printed on the quote PDF. A stored number wins, then the id."""
    if not isinstance(quote, dict):
        return ''
    number = quote.get('number')
    if number not in (None, ''):
        return number
    ident = quote.get('id')
    if ident in (None, ''):
        return ''
    return ident


def _ensure_quote_numbers(quotes):
    """Backfill a stable quote number. An existing id is that number, so old PDFs stay the same."""
    changed = False
    used = set()
    highest = 0
    pending = []
    for quote in quotes or []:
        if not isinstance(quote, dict):
            continue
        raw = quote.get('number')
        if raw not in (None, ''):
            if isinstance(raw, str) and raw.strip() != raw:
                quote['number'] = raw.strip()
                raw = quote['number']
                changed = True
            text = str(raw).strip()
            if text.isdigit():
                value = int(text)
                used.add(value)
                highest = max(highest, value)
            continue
        ident = quote.get('id')
        if ident not in (None, '') and str(ident).strip().isdigit():
            value = int(str(ident).strip())
            quote['number'] = value
            used.add(value)
            highest = max(highest, value)
            changed = True
            continue
        pending.append(quote)
    for quote in pending:
        highest += 1
        while highest in used:
            highest += 1
        used.add(highest)
        quote['number'] = highest
        if quote.get('id') in (None, ''):
            quote['id'] = highest
        changed = True
    return changed


VANCOUVER = ZoneInfo('America/Vancouver')


def quote_created_stamp(now=None):
    """Quote history date and time, both on the America/Vancouver clock."""
    moment = now or datetime.now(VANCOUVER)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=VANCOUVER)
    else:
        moment = moment.astimezone(VANCOUVER)
    return {
        'date': moment.date().isoformat(),
        'time': moment.strftime('%H:%M'),
        'date_zone': 'America/Vancouver',
    }


def _vancouver_clock_on(day, hour, minute):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=VANCOUVER)


def correct_quote_clock(quote):
    """Repair a quote whose date is the UTC day and whose time is Vancouver.

    date.today() on the UTC server and a Vancouver clock were stored separately.
    An evening quote then showed the next morning's date with that evening time,
    which sorts it into the future. Run once; date_zone marks it done.
    """
    if not isinstance(quote, dict) or quote.get('date_zone') == 'America/Vancouver':
        return False
    raw_date = str(quote.get('date') or '').strip()
    raw_time = str(quote.get('time') or '').strip()
    quote['date_zone'] = 'America/Vancouver'
    match = re.fullmatch(r'(\d{1,2}):(\d{2})', raw_time)
    day_match = re.fullmatch(r'(\d{4})-(\d{2})-(\d{2})', raw_date)
    if not match or not day_match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        return True
    hour, minute = int(match.group(1)), int(match.group(2))
    stored = datetime(int(day_match.group(1)), int(day_match.group(2)), int(day_match.group(3))).date()
    same_day = _vancouver_clock_on(stored, hour, minute).astimezone(timezone.utc).date()
    previous = stored - timedelta(days=1)
    previous_day = _vancouver_clock_on(previous, hour, minute).astimezone(timezone.utc).date()
    if same_day != stored and previous_day == stored:
        quote['date'] = previous.isoformat()
    quote['time'] = f'{hour:02d}:{minute:02d}'
    return True


def _correct_quote_clocks(quotes):
    changed = False
    for quote in quotes or []:
        if correct_quote_clock(quote):
            changed = True
    return changed


def load_quotes(legacy_dir=None):
    if legacy_dir is not None:
        return _read_quotes(legacy_dir)
    return _cached('quotes', lambda: _read_quotes(None))


def _read_quotes(legacy_dir=None):
    path = quotes_path()
    with lock_for(path):
        if os.path.exists(path):
            quotes = _read_quote_list(path)
        else:
            legacy_root = BASE_DIR if legacy_dir is None else legacy_dir
            legacy = os.path.join(legacy_root, 'quotes.json')
            if os.path.abspath(legacy) == os.path.abspath(path) or not os.path.exists(legacy):
                return []
            data = read_json(legacy, [])
            quotes = data if isinstance(data, list) else []
            atomic_write_json(path, quotes)
            logger.info('Migrated %s quotes from %s to %s', len(quotes), legacy, path)
        if _ensure_quote_numbers(quotes) or _correct_quote_clocks(quotes):
            atomic_write_json(path, quotes)
        return quotes


def save_quotes(quotes):
    if not isinstance(quotes, list):
        raise TypeError('quotes must be a list')
    path = quotes_path()
    with lock_for(path):
        atomic_write_json(path, quotes)
    _store_cached('quotes', quotes)


def replace_quote(quote_id, quote):
    path = quotes_path()
    with lock_for(path):
        quotes = _read_quote_list(path) if os.path.exists(path) else load_quotes()
        for index, row in enumerate(quotes):
            if row.get('id') == quote_id:
                quotes[index] = quote
                atomic_write_json(path, quotes)
                return quote
    return None


def racks_path():
    return os.path.join(data_dir(), 'racks.json')


def damage_reports_path():
    return os.path.join(data_dir(), 'damage_reports.json')


def load_damage_reports():
    path = damage_reports_path()
    with lock_for(path):
        data = read_json(path, [])
    return data if isinstance(data, list) else []


def save_damage_reports(rows):
    if not isinstance(rows, list):
        raise TypeError('damage reports must be a list')
    path = damage_reports_path()
    with lock_for(path):
        atomic_write_json(path, rows)


def load_racks():
    return _cached('racks', _read_racks)


def _read_racks():
    path = racks_path()
    with lock_for(path):
        data = read_json(path, {})
    return data if isinstance(data, dict) else {}


def save_racks(racks):
    if not isinstance(racks, dict):
        raise TypeError('racks must be a dict')
    path = racks_path()
    with lock_for(path):
        atomic_write_json(path, racks)
    _store_cached('racks', racks)


def _read_orders():
    path = orders_path()
    with lock_for(path):
        data = read_json(path, [])
    if not isinstance(data, list):
        return []
    return [row for row in data if isinstance(row, dict)]


def load_orders():
    return _cached('orders', _read_orders)


def save_orders(orders):
    if not isinstance(orders, list):
        raise TypeError('orders must be a list')
    path = orders_path()
    with lock_for(path):
        atomic_write_json(path, orders)
    _store_cached('orders', orders)


def append_order(order):
    path = orders_path()
    with lock_for(path):
        orders = read_json(path, [])
        if not isinstance(orders, list):
            orders = []
        stored = dict(order)
        stored['id'] = max([item.get('id') or 0 for item in orders] or [0]) + 1
        orders.append(stored)
        atomic_write_json(path, orders)
        return stored


def update_order(order_id, mutator):
    """Replace one order under the file lock.

    mutator(order) returns (new_order, error). An error leaves the file unchanged.
    """
    path = orders_path()
    with lock_for(path):
        orders = read_json(path, [])
        if not isinstance(orders, list):
            orders = []
        for index, row in enumerate(orders):
            if row.get('id') == order_id:
                updated, error = mutator(dict(row))
                if error:
                    return None, error
                orders[index] = updated
                atomic_write_json(path, orders)
                return updated, None
    return None, 'Not found'


def punches_path():
    explicit = os.environ.get('PUNCHES_PATH', '').strip()
    if explicit:
        return explicit
    return os.path.join(data_dir(), 'punches.json')


def load_punches():
    path = punches_path()
    with lock_for(path):
        data = read_json(path, [])
    return data if isinstance(data, list) else []


def save_punches(punches):
    if not isinstance(punches, list):
        raise TypeError('punches must be a list')
    path = punches_path()
    with lock_for(path):
        atomic_write_json(path, punches)


def append_punch(punch):
    path = punches_path()
    with lock_for(path):
        punches = read_json(path, [])
        if not isinstance(punches, list):
            punches = []
        stored = dict(punch)
        stored['id'] = max([item.get('id') or 0 for item in punches] or [0]) + 1
        punches.append(stored)
        atomic_write_json(path, punches)
        return stored


def kiosks_path():
    explicit = os.environ.get('KIOSKS_PATH', '').strip()
    if explicit:
        return explicit
    return os.path.join(data_dir(), 'kiosks.json')


def load_kiosks():
    path = kiosks_path()
    with lock_for(path):
        data = read_json(path, [])
    return data if isinstance(data, list) else []


def save_kiosks(kiosks):
    if not isinstance(kiosks, list):
        raise TypeError('kiosks must be a list')
    path = kiosks_path()
    with lock_for(path):
        atomic_write_json(path, kiosks)


def time_settings_path():
    explicit = os.environ.get('TIME_SETTINGS_PATH', '').strip()
    if explicit:
        return explicit
    return os.path.join(data_dir(), 'time_settings.json')


def load_time_settings():
    data = read_json(time_settings_path(), {})
    if not isinstance(data, dict):
        data = {}
    else:
        data = dict(data)
    days = data.get('photo_retention_days', 90)
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = 90
    if days < 90:
        days = 90
    data['photo_retention_days'] = days
    return data


def save_time_settings(settings):
    if not isinstance(settings, dict):
        raise TypeError('settings must be an object')
    path = time_settings_path()
    with lock_for(path):
        atomic_write_json(path, settings)


def punch_photo_dir():
    path = os.path.join(data_dir(), 'punch_photos')
    os.makedirs(path, exist_ok=True)
    return path


def update_punch(punch_id, mutator):
    """Replace one punch under the file lock. mutator returns (new_punch, error)."""
    path = punches_path()
    with lock_for(path):
        punches = read_json(path, [])
        if not isinstance(punches, list):
            punches = []
        for index, row in enumerate(punches):
            if row.get('id') == punch_id:
                updated, error = mutator(dict(row), punches)
                if error:
                    return None, error
                punches[index] = updated
                atomic_write_json(path, punches)
                return updated, None
    return None, 'Not found'


def invoices_path():
    explicit = os.environ.get('INVOICES_PATH', '').strip()
    if explicit:
        return explicit
    return os.path.join(data_dir(), 'invoices.json')


def load_invoices():
    return _cached('invoices', _read_invoices)


def _read_invoices():
    path = invoices_path()
    with lock_for(path):
        data = read_json(path, [])
    if not isinstance(data, list):
        return []
    if _INVOICE_COMPANY_FIX:
        return [row for row in data if isinstance(row, dict)]
    _with_invoice_companies(data)
    return [row for row in data if isinstance(row, dict)]


_INVOICE_COMPANY_FIX = False


def _with_invoice_companies(data):
    """Put QuickBooks invoices on the company that actually issued them.

    The realm on the invoice wins over a stale issuer. This does not call QuickBooks.
    """
    global _INVOICE_COMPANY_FIX
    _INVOICE_COMPANY_FIX = True
    try:
        import logging
        import quickbooks
        if quickbooks.correct_invoice_issuers(data):
            save_invoices(data)
            logging.getLogger('ora_glass.quickbooks').info(
                'Corrected the issuing company on stored QuickBooks invoices.'
            )
    except Exception:
        import logging
        logging.getLogger('ora_glass.quickbooks').exception(
            'Could not correct the issuing company on stored invoices'
        )
    finally:
        _INVOICE_COMPANY_FIX = False
    return data


def save_invoices(invoices):
    if not isinstance(invoices, list):
        raise TypeError('invoices must be a list')
    path = invoices_path()
    with lock_for(path):
        atomic_write_json(path, invoices)
    _store_cached('invoices', invoices)


def payments_path():
    explicit = os.environ.get('PAYMENTS_PATH', '').strip()
    if explicit:
        return explicit
    return os.path.join(data_dir(), 'payments.json')


def load_payments():
    return _cached('payments', _read_payments)


def _read_payments():
    path = payments_path()
    with lock_for(path):
        data = read_json(path, [])
    if not isinstance(data, list):
        return []
    return [row for row in data if isinstance(row, dict)]


def save_payments(payments):
    if not isinstance(payments, list):
        raise TypeError('payments must be a list')
    path = payments_path()
    with lock_for(path):
        atomic_write_json(path, payments)
    _store_cached('payments', payments)


def append_payment(payment):
    path = payments_path()
    with lock_for(path):
        payments = read_json(path, [])
        if not isinstance(payments, list):
            payments = []
        stored = dict(payment)
        stored['id'] = max([item.get('id') or 0 for item in payments] or [0]) + 1
        payments.append(stored)
        atomic_write_json(path, payments)
        return stored


def append_invoice(invoice):
    path = invoices_path()
    with lock_for(path):
        invoices = read_json(path, [])
        if not isinstance(invoices, list):
            invoices = []
        stored = dict(invoice)
        stored['id'] = max([item.get('id') or 0 for item in invoices] or [0]) + 1
        issuer = stored.get('issuer') or 'us'
        if issuer == 'ca':
            prefix = 'CA-CN' if stored.get('doc_type') == 'credit_note' else 'CA-INV'
        else:
            prefix = 'CN' if stored.get('doc_type') == 'credit_note' else 'INV'
        pattern = re.compile(rf'{re.escape(prefix)}-(\d+)')
        highest = 0
        for item in invoices:
            match = pattern.fullmatch(str(item.get('number') or ''))
            if match:
                highest = max(highest, int(match.group(1)))
        if not stored.get('number'):
            stored['number'] = f'{prefix}-{highest + 1:04d}'
        invoices.append(stored)
        atomic_write_json(path, invoices)
        return stored



def append_quote(quote):
    path = quotes_path()
    with lock_for(path):
        quotes = load_quotes()
        stored = dict(quote)
        stored['id'] = max([item.get('id') or 0 for item in quotes] or [0]) + 1
        if stored.get('number') in (None, ''):
            stored['number'] = stored['id']
        quotes.append(stored)
        atomic_write_json(path, quotes)
        return stored


PROVINCES = (
    ('AB', 'Alberta', 'GST'),
    ('BC', 'British Columbia', 'GST+PST'),
    ('MB', 'Manitoba', 'GST+PST'),
    ('NB', 'New Brunswick', 'HST'),
    ('NL', 'Newfoundland and Labrador', 'HST'),
    ('NS', 'Nova Scotia', 'HST'),
    ('NT', 'Northwest Territories', 'GST'),
    ('NU', 'Nunavut', 'GST'),
    ('ON', 'Ontario', 'HST'),
    ('PE', 'Prince Edward Island', 'HST'),
    ('QC', 'Quebec', 'GST+QST'),
    ('SK', 'Saskatchewan', 'GST+PST'),
    ('YT', 'Yukon', 'GST'),
)
PROVINCE_CODES = {code for code, _name, _regime in PROVINCES}
US_STATES = (
    ('AL', 'Alabama'), ('AK', 'Alaska'), ('AZ', 'Arizona'), ('AR', 'Arkansas'),
    ('CA', 'California'), ('CO', 'Colorado'), ('CT', 'Connecticut'), ('DE', 'Delaware'),
    ('DC', 'District of Columbia'), ('FL', 'Florida'), ('GA', 'Georgia'), ('HI', 'Hawaii'),
    ('ID', 'Idaho'), ('IL', 'Illinois'), ('IN', 'Indiana'), ('IA', 'Iowa'),
    ('KS', 'Kansas'), ('KY', 'Kentucky'), ('LA', 'Louisiana'), ('ME', 'Maine'),
    ('MD', 'Maryland'), ('MA', 'Massachusetts'), ('MI', 'Michigan'), ('MN', 'Minnesota'),
    ('MS', 'Mississippi'), ('MO', 'Missouri'), ('MT', 'Montana'), ('NE', 'Nebraska'),
    ('NV', 'Nevada'), ('NH', 'New Hampshire'), ('NJ', 'New Jersey'), ('NM', 'New Mexico'),
    ('NY', 'New York'), ('NC', 'North Carolina'), ('ND', 'North Dakota'), ('OH', 'Ohio'),
    ('OK', 'Oklahoma'), ('OR', 'Oregon'), ('PA', 'Pennsylvania'), ('RI', 'Rhode Island'),
    ('SC', 'South Carolina'), ('SD', 'South Dakota'), ('TN', 'Tennessee'), ('TX', 'Texas'),
    ('UT', 'Utah'), ('VT', 'Vermont'), ('VA', 'Virginia'), ('WA', 'Washington'),
    ('WV', 'West Virginia'), ('WI', 'Wisconsin'), ('WY', 'Wyoming'),
)
US_STATE_CODES = {code for code, _name in US_STATES}
_US_STATE_NAMES = {name.lower(): code for code, name in US_STATES}
_EXPORT_NAMES = {'open windows', 'open windows inc'}
_PROVINCE_ALIASES = {
    'AB': ('ab', 'alta', 'alberta'),
    'BC': ('bc', 'b.c.', 'british columbia'),
    'MB': ('mb', 'man', 'manitoba'),
    'NB': ('nb', 'n.b.', 'new brunswick'),
    'NL': ('nl', 'n.l.', 'nfld', 'newfoundland', 'newfoundland and labrador'),
    'NS': ('ns', 'n.s.', 'nova scotia'),
    'NT': ('nt', 'nwt', 'n.w.t.', 'northwest territories'),
    'NU': ('nu', 'nunavut'),
    'ON': ('on', 'ont', 'ontario'),
    'PE': ('pe', 'pei', 'p.e.i.', 'prince edward island'),
    'QC': ('qc', 'que', 'pq', 'quebec', 'québec'),
    'SK': ('sk', 'sask', 'saskatchewan'),
    'YT': ('yt', 'yk', 'yukon', 'yukon territory'),
}
_POSTAL_PROVINCE = {
    'A': 'NL', 'B': 'NS', 'C': 'PE', 'E': 'NB',
    'G': 'QC', 'H': 'QC', 'J': 'QC',
    'K': 'ON', 'L': 'ON', 'M': 'ON', 'N': 'ON', 'P': 'ON',
    'R': 'MB', 'S': 'SK', 'T': 'AB', 'V': 'BC', 'Y': 'YT',
}


def inferred_country(customer):
    country = str((customer or {}).get('country') or '').strip()
    if country:
        return country
    blob = ' '.join([
        str(customer.get('address') or ''),
        str(customer.get('city') or ''),
        str(customer.get('state') or ''),
    ]).lower()
    if 'canada' in blob or str(customer.get('state') or '').strip().upper() in PROVINCE_CODES:
        return 'Canada'
    return 'United States'


def inferred_province(customer):
    """Two-letter province from a saved code, a province name, or a Canadian postal code."""
    customer = customer or {}
    current = str(customer.get('province') or '').strip().upper()
    if current in PROVINCE_CODES:
        return current
    state = str(customer.get('state') or '').strip().lower().rstrip('.')
    for code, aliases in _PROVINCE_ALIASES.items():
        if state in aliases:
            return code
    raw = ' '.join([
        str(customer.get('address') or ''),
        str(customer.get('city') or ''),
        str(customer.get('state') or ''),
    ])
    lowered = raw.lower()
    for code, aliases in _PROVINCE_ALIASES.items():
        for alias in aliases:
            if len(alias) <= 4:
                if re.search(rf'(?<![A-Za-z]){re.escape(alias.upper())}(?![A-Za-z])', raw):
                    return code
            elif alias in lowered:
                return code
    postal = re.sub(r'[^A-Za-z0-9]', '', str(customer.get('zip') or '')).upper()
    if re.fullmatch(r'[A-Z]\d[A-Z]\d[A-Z]\d', postal):
        return _POSTAL_PROVINCE.get(postal[0], '')
    return ''


def inferred_us_state(customer):
    customer = customer or {}
    current = str(customer.get('us_state') or '').strip().upper()
    if current in US_STATE_CODES:
        return current
    state = str(customer.get('state') or '').strip()
    if state.upper() in US_STATE_CODES:
        return state.upper()
    return _US_STATE_NAMES.get(state.lower(), '')


def load_customers():
    return _cached('customers', _read_customers)


def _read_customers():
    data = read_json(customers_path(), {})
    if not isinstance(data, dict):
        return {}
    changed = False
    for customer in data.values():
        if not isinstance(customer, dict):
            continue
        if customer.get('kind') == 'order_only':
            customer['kind'] = 'account'
            changed = True
        if not str(customer.get('country') or '').strip():
            customer['country'] = inferred_country(customer)
            changed = True
        if customer.get('country') == 'Canada' and str(customer.get('province') or '').strip().upper() not in PROVINCE_CODES:
            province = inferred_province(customer)
            if province:
                customer['province'] = province
                changed = True
        if 'export_no_tax' not in customer:
            identity = str(customer.get('id') or '').strip().lower()
            name = str(customer.get('name') or '').strip().lower()
            if identity == 'open-windows' or name in _EXPORT_NAMES:
                customer['export_no_tax'] = True
                changed = True
        if customer.get('country') != 'Canada' and str(customer.get('us_state') or '').strip().upper() not in US_STATE_CODES:
            state = inferred_us_state(customer)
            if state:
                customer['us_state'] = state
                changed = True
    try:
        import currency_rules
        if currency_rules.migrate_customer_currencies(data):
            changed = True
    except Exception:
        import logging
        logging.getLogger('ora_glass.currency').exception('Could not align Canadian credit currencies')
    try:
        import customer_accounts
        for customer in data.values():
            if isinstance(customer, dict) and customer_accounts.ensure_accounts(customer):
                changed = True
    except Exception:
        import logging
        logging.getLogger('ora_glass.currency').exception('Could not attach customer accounts')
    if changed:
        save_customers(data)
    try:
        import quickbooks
        quickbooks.note_usd_canada_links(data)
    except Exception:
        import logging
        logging.getLogger('ora_glass.currency').exception('Could not check Canada QuickBooks currency links')
    return data


def save_customers(customers):
    if not isinstance(customers, dict):
        raise TypeError('customers must be an object')
    path = customers_path()
    with lock_for(path):
        atomic_write_json(path, customers)
    _store_cached('customers', customers)


def load_users():
    data = read_json(users_path(), {})
    return data if isinstance(data, dict) else {}


def save_users(users):
    if not isinstance(users, dict):
        raise TypeError('users must be an object')
    path = users_path()
    with lock_for(path):
        atomic_write_json(path, users)


def default_tiers():
    return json.loads(json.dumps(DEFAULT_TIERS))


def tier5_markup(tier2_markup):
    """Markup whose multiplier is twice Tier 2's multiplier."""
    try:
        markup = float(tier2_markup)
    except (TypeError, ValueError):
        markup = 0.40
    return round(2 * (1 + markup) - 1, 6)


def apply_tier5_from_tier2(tiers):
    """Point Tier 5 at twice Tier 2 and name it Tier 5. Returns True when the record changed."""
    if not isinstance(tiers, dict):
        return False
    tier2 = tiers.get('T2') if isinstance(tiers.get('T2'), dict) else {}
    tier5 = tiers.get('T5')
    if not isinstance(tier5, dict):
        tier5 = {}
        tiers['T5'] = tier5
    glass = tier5_markup(tier2.get('glass_markup', 0.40))
    spacer = tier5_markup(tier2.get('spacer_markup', 0.40))
    changed = False
    if tier5.get('label') != 'Tier 5':
        tier5['label'] = 'Tier 5'
        changed = True
    if tier5.get('glass_markup') != glass:
        tier5['glass_markup'] = glass
        changed = True
    if tier5.get('spacer_markup') != spacer:
        tier5['spacer_markup'] = spacer
        changed = True
    return changed


def load_tiers():
    path = tiers_path()
    with lock_for(path):
        stored = read_json(path, None)
        defaults = default_tiers()
        if not isinstance(stored, dict):
            atomic_write_json(path, defaults)
            return defaults
        changed = False
        for key in list(stored):
            if key not in TIER_ORDER:
                del stored[key]
                changed = True
        for key, value in defaults.items():
            current = stored.get(key)
            if not isinstance(current, dict):
                stored[key] = value
                changed = True
                continue
            for field, fallback in value.items():
                if field not in current:
                    current[field] = fallback
                    changed = True
        if apply_tier5_from_tier2(stored):
            changed = True
        if changed:
            atomic_write_json(path, stored)
        return stored


def save_tiers(tiers):
    if not isinstance(tiers, dict):
        raise TypeError('tiers must be an object')
    apply_tier5_from_tier2(tiers)
    path = tiers_path()
    with lock_for(path):
        atomic_write_json(path, tiers)


def _json_list(path_fn):
    data = read_json(path_fn(), [])
    return data if isinstance(data, list) else []


def _json_dict(path_fn):
    data = read_json(path_fn(), {})
    return data if isinstance(data, dict) else {}


def _save_json(path_fn, payload):
    path = path_fn()
    with lock_for(path):
        atomic_write_json(path, payload)


def shifts_path():
    return os.path.join(data_dir(), 'shifts.json')


def load_shifts():
    return _json_list(shifts_path)


def save_shifts(shifts):
    if not isinstance(shifts, list):
        raise TypeError('shifts must be a list')
    _save_json(shifts_path, shifts)


def shift_assignments_path():
    return os.path.join(data_dir(), 'shift_assignments.json')


def load_shift_assignments():
    return _json_dict(shift_assignments_path)


def save_shift_assignments(assignments):
    if not isinstance(assignments, dict):
        raise TypeError('assignments must be an object')
    _save_json(shift_assignments_path, assignments)


def pay_rates_path():
    return os.path.join(data_dir(), 'pay_rates.json')


def load_pay_rates():
    return _json_dict(pay_rates_path)


def save_pay_rates(rates):
    if not isinstance(rates, dict):
        raise TypeError('rates must be an object')
    _save_json(pay_rates_path, rates)


def pay_adjustments_path():
    return os.path.join(data_dir(), 'pay_adjustments.json')


def load_pay_adjustments():
    return _json_list(pay_adjustments_path)


def save_pay_adjustments(adjustments):
    if not isinstance(adjustments, list):
        raise TypeError('adjustments must be a list')
    _save_json(pay_adjustments_path, adjustments)


def paystubs_path():
    return os.path.join(data_dir(), 'paystubs.json')


def load_paystubs():
    return _json_list(paystubs_path)


def save_paystubs(stubs):
    if not isinstance(stubs, list):
        raise TypeError('paystubs must be a list')
    _save_json(paystubs_path, stubs)


def payroll_audit_path():
    return os.path.join(data_dir(), 'payroll_audit.json')


def load_payroll_audit():
    return _json_list(payroll_audit_path)


def append_payroll_audit(entry):
    path = payroll_audit_path()
    with lock_for(path):
        rows = read_json(path, [])
        if not isinstance(rows, list):
            rows = []
        rows.append(dict(entry))
        atomic_write_json(path, rows)


def tax_number_history_path():
    return os.path.join(data_dir(), 'tax_number_history.json')


def load_tax_number_history():
    rows = _json_list(tax_number_history_path)
    return [row for row in rows if isinstance(row, dict)]


def append_tax_number_history(entry):
    """Append one tax-number event. There is no update or delete."""
    path = tax_number_history_path()
    with lock_for(path):
        rows = read_json(path, [])
        if not isinstance(rows, list):
            rows = []
        rows.append(dict(entry))
        atomic_write_json(path, rows)
        return dict(entry)


def ordered_tiers(tiers=None):
    tiers = tiers if tiers is not None else load_tiers()
    keys = [key for key in TIER_ORDER if key in tiers]
    keys.extend(key for key in tiers if key not in TIER_ORDER)
    return [(key, tiers[key]) for key in keys]
