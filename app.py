"""
ORA Glass ERP - quoting, customers, and accounts.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from io import BytesIO
from zoneinfo import ZoneInfo

import click
from flask import Flask, abort, flash, has_request_context, jsonify, redirect, render_template, request, send_file, session, url_for
from flask.sessions import SecureCookieSessionInterface
from flask_wtf.csrf import CSRFError, CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

import shipments
from copy_notes import strip_copy_history
from money_format import format_amount, format_money
from billing import (
    CURRENCIES,
    NEXT_STATUS,
    PAYMENT_METHODS,
    RELEASED_STATUSES,
    REVIEW_STATUSES,
    STATUS_LABELS,
    apply_credit_limit,
    apply_payment_terms,
    available_credit,
    conversion_allowed,
    coverage,
    credit_message,
    credit_note_applied,
    document_type,
    diff_changes,
    invoice_balance,
    open_receivables,
    allocated_to_target,
    spread_payment,
    invoice_status,
    invoice_status_label,
    money,
    order_status,
    payment_term_days,
    price_summary,
    unallocated_amount,
    unallocated_credit,
    unapplied_credits,
)
import production
from quoting import (
    allowed_tier_ids,
    area_sqf,
    calculate_price_sqf,
    classify,
    DRAWING_NOTE,
    dwg_creation_line,
    expand_irregular_lines,
    irregular_glass_lines,
    default_quote_tier,
    load_pricing,
    reprice_size_line,
    resolve_effective_tier,
    sealant_match_map,
    suggest_sealant,
    tier_for_request,
    with_clear_vitro_remark,
)
import orgadata_import
from order_import import (
    OrderImportError,
    add_import,
    add_request,
    check_upload,
    choose_template,
    company_mappings,
    load_imports,
    load_requests,
    load_templates,
    open_request_count,
    parse_upload,
    public_request,
    public_template,
    remember_mappings,
    replace_import,
    safe_filename,
    save_requests,
    save_templates,
    store_upload,
    upload_abspath,
)
from seed_data import apply_seed, new_user
from security import (
    attach_invite,
    hash_password,
    invite_matches,
    is_development,
    login_limiter,
    normalize_email,
    password_is_strong,
    resolve_secret_key,
    session_cookie_secure,
    trust_proxy,
    valid_email,
    verify_password,
)
from payroll import (
    GROSS_LABEL,
    WEEKDAY_NAMES,
    attendance_range,
    build_stub,
    normalize_settings as normalize_payroll_settings,
    period_containing,
    q_money,
    validate_settings as validate_payroll_settings,
    weeks_covering,
)
from storage import (
    append_payroll_audit,
    append_punch,
    append_quote,
    load_kiosks,
    load_pay_adjustments,
    load_pricing_settings,
    save_pricing_settings,
    load_pay_rates,
    load_paystubs,
    load_payroll_audit,
    load_shift_assignments,
    load_shifts,
    load_time_settings,
    punch_photo_dir,
    save_kiosks,
    save_pay_adjustments,
    save_pay_rates,
    save_paystubs,
    save_shift_assignments,
    save_shifts,
    save_time_settings,
    data_dir,
    append_invoice,
    append_order,
    append_payment,
    load_customers,
    load_invoices,
    load_orders as _load_stored_orders,
    load_payments,
    load_punches,
    load_quotes,
    quote_created_stamp,
    quote_display_number,
    load_tiers,
    load_users,
    save_customers,
    save_invoices,
    save_orders,
    save_payments,
    update_order,
    ordered_tiers,
    replace_quote,
    save_punches,
    save_quotes,
    save_tiers,
    save_users,
    update_punch,
)
from timeclock import (
    ACTIONS,
    as_utc,
    clock_status,
    live_hours,
    pacific_clock,
    pacific_date,
    pacific_label,
    replay,
    stamp,
    summarize,
)

logger = logging.getLogger('ora_glass')

# One list, in menu order. It builds the top nav, the route checks, and the
# Modules checkboxes. Invoices is part of Financials. The shop time clock is
# not a module. Company is a customer's own account page, not a module.
MODULES = (
    {'id': 'dashboard', 'label': 'Dashboard', 'short': 'Dashboard', 'endpoint': 'dashboard'},
    {'id': 'quotes', 'label': 'Quotes', 'short': 'Quotes', 'endpoint': 'quotes'},
    {'id': 'quote-history', 'label': 'Quote History', 'short': 'History', 'endpoint': 'quote_history'},
    {'id': 'orders', 'label': 'Orders', 'short': 'Orders', 'endpoint': 'orders'},
    {'id': 'production-settings', 'label': 'Production settings', 'short': 'Production', 'endpoint': 'production_settings'},
    {'id': 'shipments', 'label': 'Shipments', 'short': 'Shipments', 'endpoint': 'shipments_page'},
    {'id': 'racks', 'label': 'Racks', 'short': 'Racks', 'endpoint': 'racks_page'},
    {'id': 'inventory', 'label': 'Inventory', 'short': 'Inventory', 'endpoint': 'inventory'},
    {'id': 'pricing', 'label': 'Pricing', 'short': 'Pricing', 'endpoint': 'pricing_admin'},
    {'id': 'financials', 'label': 'Financials', 'short': 'Financials', 'endpoint': 'financial'},
    {'id': 'quickbooks', 'label': 'QuickBooks', 'short': 'QuickBooks', 'endpoint': 'quickbooks_settings'},
    {'id': 'customers', 'label': 'Customers', 'short': 'Customers', 'endpoint': 'customers_page'},
    {'id': 'users', 'label': 'Users', 'short': 'Users', 'endpoint': 'users_page'},
)
MODULE_IDS = tuple(item['id'] for item in MODULES)
MODULE_BY_ID = {item['id']: item for item in MODULES}
# Stored keys from before this list. None means the key is not a module.
MODULE_ALIASES = {
    'invoices': 'financials',
    'financial': 'financials',
    'financials': 'financials',
    'time-clock': None,
}
# Customers may only be given these. Dashboard stays available as their home page.
CUSTOMER_CEILING = ('quotes', 'quote-history', 'orders', 'financials')
# Access that existing roles already had, plus Dashboard, which was not gated.
LEGACY_ROLE_MODULES = {
    'admin': MODULE_IDS,
    'sales': ('dashboard', 'quotes', 'quote-history', 'orders', 'customers', 'financials'),
    'production': ('dashboard', 'orders', 'inventory'),
    'viewer': ('dashboard', 'quotes', 'quote-history', 'orders'),
    'customer': ('dashboard',) + CUSTOMER_CEILING,
    'employee': ('dashboard',),
}
LEGACY_STAFF_ROLES = ('sales', 'production', 'viewer', 'employee')
ROLES = {
    'admin': {'name': 'Admin'},
    'employee': {'name': 'Ora Glass employee'},
    'shop': {'name': 'Shop worker'},
    'driver': {'name': 'Driver'},
    'customer': {'name': 'Customer'},
}

PASSWORD_CHANGE_ENDPOINTS = {'change_password', 'logout'}
ID_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,62})$')

app = Flask(__name__)
app.secret_key = resolve_secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=session_cookie_secure(),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=9 * 1024 * 1024,
    WTF_CSRF_TIME_LIMIT=None,
)
csrf = CSRFProtect(app)
app.jinja_env.filters['amount'] = format_amount
if trust_proxy():
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


class LongPunchSessionInterface(SecureCookieSessionInterface):
    """The punch page keeps a phone signed in for 30 days. Other pages stay on the normal lifetime."""

    def get_expiration_time(self, app, session):
        if session.get('long_session'):
            return datetime.now(timezone.utc) + timedelta(days=30)
        return super().get_expiration_time(app, session)


app.session_interface = LongPunchSessionInterface()

PRICING, PRICING_SOURCE = load_pricing()
GLASS, SPACERS, SEALANTS = classify(PRICING)
logger.info('Loaded %s pricing rows from %s', len(PRICING), PRICING_SOURCE or 'built-in fallback')


def _price_options():
    import pricing_catalog
    return pricing_catalog.calc_options()


def _live_materials():
    import pricing_catalog
    return pricing_catalog.material_lists()


def _percent(value, limit=100):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if number < 0:
        return 0.0
    if number > limit:
        return float(limit)
    return number


def _price_factor(percent):
    return 1 + _percent(percent, 1000) / 100.0


def _scale_prices(priced, factor):
    if not priced or factor == 1:
        return priced
    priced = dict(priced)
    priced['price_sqf'] = round(priced['price_sqf'] * factor, 2)
    priced['price_pc'] = round(priced['price_pc'] * factor, 2)
    priced['total'] = round(priced['price_pc'] * priced['pcs'], 2)
    return priced


def _sell_price(data, tier, tiers, price_factor=1):
    options = _price_options()
    price = calculate_price_sqf(
        data, tier, options['pricing'], tiers,
        temper_prices=options['temper_prices'],
        tier5_scale=options['tier5_scale'],
        unknown_temper=options['unknown_temper'],
        extra_per_sqf=options['extra_per_sqf'],
        triple_factor=options['triple_factor'],
    )
    return round(price * (price_factor or 1), 2)


def _effective_minimum(customer):
    """Company minimum per piece wins. Otherwise the Pricing formula minimum is used."""
    try:
        company = float((customer or {}).get('minimum_sqf_per_piece') or 0)
    except (TypeError, ValueError):
        company = 0.0
    if company > 0:
        return company
    return float(_price_options().get('minimum_sqf') or 0)


def _reprice(spec, pcs, tier, currency, tiers, fx_rate=None, price_factor=1, minimum_sqf=None):
    options = _price_options()
    minimum = options['minimum_sqf'] if minimum_sqf is None else minimum_sqf
    priced = reprice_size_line(
        spec, pcs, tier, currency, options['pricing'], tiers, fx_rate,
        temper_prices=options['temper_prices'],
        tier5_scale=options['tier5_scale'],
        unknown_temper=options['unknown_temper'],
        extra_per_sqf=options['extra_per_sqf'],
        triple_factor=options['triple_factor'],
        minimum_sqf=minimum,
        minimum_charge=options['minimum_charge'],
    )
    return _scale_prices(priced, price_factor or 1)


def _size_price_fields(priced):
    return {
        'sqf': priced['sqf'],
        'real_sqf': priced.get('real_sqf', priced['sqf']),
        'minimum_sqf': priced.get('minimum_sqf') or 0,
        'price_sqf': priced['price_sqf'],
        'price_pc': priced['price_pc'],
        'pcs': priced['pcs'],
        'total': priced['total'],
    }

_state = {'bootstrapped': False}


def reset_runtime_state():
    _state['bootstrapped'] = False
    login_limiter.reset()


def json_error(message, status):
    return jsonify({'error': message}), status


def _qbo(action, *args):
    """QuickBooks sync never rolls back an ERP save. Failures stay in the sync log."""
    try:
        import quickbooks
        getattr(quickbooks, action)(*args)
    except Exception:
        logger.exception('QuickBooks %s failed', action)


def wants_json():
    return request.path.startswith('/api/') or request.is_json


def unauthenticated():
    if wants_json():
        return json_error('Authentication required', 401)
    target = request.path if request.path.startswith('/') and not request.path.startswith('//') else None
    return redirect(url_for('login', next=target))


def forbidden():
    if wants_json():
        return json_error('Access denied', 403)
    flash('Access denied.', 'error')
    user = current_user()
    if user and user.get('role') == 'shop':
        return redirect(url_for('punch'))
    if user and user.get('role') == 'driver':
        return redirect(url_for('rack_scan'))
    if user:
        for item in MODULES:
            if item['endpoint'] == request.endpoint:
                continue
            if user_has_module(user, item['id']):
                return redirect(url_for(item['endpoint']))
    return render_template('module.html', module='Access denied', note='No modules are enabled for this account.'), 403


def current_user():
    email = session.get('user')
    if not email:
        return None
    user = load_users().get(email)
    if not user or not user.get('active', True):
        return None
    return user


def canonical_module_id(module_id):
    """Map a stored or requested key onto the current module id."""
    text = str(module_id or '').strip()
    if text in MODULE_ALIASES:
        return MODULE_ALIASES[text]
    if text in MODULE_BY_ID:
        return text
    return None


def normalize_module_list(raw):
    """Old keys become the current module. Unknown keys and the time clock drop out."""
    chosen = []
    for item in raw or []:
        module_id = canonical_module_id(item)
        if module_id and module_id not in chosen:
            chosen.append(module_id)
    return [module_id for module_id in MODULE_IDS if module_id in set(chosen)]


def _with_implied_modules(user, chosen):
    """Pages a staff account could already open before they were checkboxes.

    A saved choice (modules_explicit) is left alone, so a new module stays unticked.
    """
    if (user or {}).get('modules_explicit'):
        return list(chosen)
    role = (user or {}).get('role') or ''
    if role not in LEGACY_STAFF_ROLES:
        return list(chosen)
    extra = list(chosen)
    if 'production-settings' not in extra:
        extra.append('production-settings')
    if 'orders' in extra:
        for module_id in ('shipments', 'racks'):
            if module_id not in extra:
                extra.append(module_id)
    return [module_id for module_id in MODULE_IDS if module_id in set(extra)]


def effective_module_ids(user):
    """Modules this account may open. Admins get every module. Missing lists keep the old role access."""
    if not user:
        return []
    role = user.get('role') or ''
    if role == 'admin':
        return list(MODULE_IDS)
    if role == 'shop' or role == 'driver':
        return []
    stored = user.get('modules', None)
    if role == 'customer':
        if stored is None:
            chosen = list(CUSTOMER_CEILING)
        else:
            chosen = [module_id for module_id in normalize_module_list(stored) if module_id in CUSTOMER_CEILING]
        if 'dashboard' not in chosen:
            chosen.insert(0, 'dashboard')
        # Every customer can open Production orders to print a confirmation.
        # Sending a quote to production stays the separate place-orders privilege.
        if 'orders' not in chosen:
            chosen.append('orders')
        return [module_id for module_id in MODULE_IDS if module_id in set(chosen)]
    if stored is None:
        chosen = list(LEGACY_ROLE_MODULES.get(role, ('dashboard',)))
    else:
        chosen = normalize_module_list(stored)
    return _with_implied_modules(user, chosen)


def user_has_module(user, module):
    canonical = canonical_module_id(module)
    if not canonical:
        return False
    return canonical in effective_module_ids(user)


def can_manage_time(user):
    """Admins manage timesheets. Employees need the Manage time privilege. Customers never can."""
    if not user or user.get('role') == 'customer':
        return False
    if user.get('role') == 'admin':
        return True
    return bool(user.get('manage_time'))


def apply_manage_time(record, data):
    role = record.get('role')
    if role == 'admin' or role == 'customer' or role == 'shop' or role not in LEGACY_STAFF_ROLES:
        record['manage_time'] = False
        return
    if 'manage_time' in data:
        record['manage_time'] = bool(data.get('manage_time'))
    elif 'manage_time' not in record:
        record['manage_time'] = False


def can_manage_payroll(user):
    """Admins always can. Other staff need Manage payroll. Shop workers and customers cannot."""
    if not user or user.get('role') in {'customer', 'shop'}:
        return False
    if user.get('role') == 'admin':
        return True
    return bool(user.get('manage_payroll'))


def apply_manage_payroll(record, data):
    role = record.get('role')
    if role == 'admin' or role == 'customer' or role == 'shop' or role not in LEGACY_STAFF_ROLES:
        record['manage_payroll'] = False
        return
    if 'manage_payroll' in data:
        record['manage_payroll'] = bool(data.get('manage_payroll'))
    elif 'manage_payroll' not in record:
        record['manage_payroll'] = False


def uses_time_clock(user):
    """Shop workers punch on the tablet. Other staff punch only when Uses time clock is on."""
    if not user or user.get('role') in {'customer', 'admin'}:
        return False
    if user.get('role') == 'shop':
        return True
    if 'uses_time_clock' in user:
        return bool(user.get('uses_time_clock'))
    return 'time-clock' in (user.get('modules') or [])


def apply_uses_time_clock(record, data):
    """Employees punch only when Uses time clock is on. Shop workers never get modules."""
    role = record.get('role')
    if role == 'shop':
        record['modules'] = []
        record['uses_time_clock'] = False
        record['manage_time'] = False
        record['manage_payroll'] = False
        return None
    if role not in LEGACY_STAFF_ROLES:
        record['uses_time_clock'] = False
        return None
    modules = list(record.get('modules') or [])
    if 'uses_time_clock' in data:
        enabled = bool(data.get('uses_time_clock'))
    elif 'uses_time_clock' in record:
        enabled = bool(record.get('uses_time_clock'))
    else:
        enabled = 'time-clock' in modules
    record['modules'] = [module_id for module_id in modules if module_id != 'time-clock']
    record['uses_time_clock'] = enabled
    return None


def normalize_employee_number(value):
    return re.sub(r'\s+', '', str(value or '')).strip().upper()


def employee_number_ok(number):
    return bool(number) and len(number) <= 20 and re.fullmatch(r'[A-Z0-9-]+', number) is not None


def pin_ok(pin):
    return isinstance(pin, str) and pin.isdigit() and 4 <= len(pin) <= 6


def shop_account_key(number):
    return 'shop:' + normalize_employee_number(number)


def normalize_phone(value):
    """Digits only. Spaces, dashes, and brackets are ignored, and a leading +1 is dropped."""
    text = re.sub(r'[\s\-()\[\]]', '', str(value or '').strip())
    if text.startswith('+1'):
        text = text[2:]
    elif text.startswith('+'):
        return ''
    if len(text) == 11 and text.startswith('1') and text.isdigit():
        text = text[1:]
    if text.isdigit() and 10 <= len(text) <= 15:
        return text
    return ''


def _login_names(value):
    text = normalize_email(value)
    names = set()
    if text:
        names.add(text)
    phone = normalize_phone(value)
    if phone:
        names.add(phone)
    return names


def login_taken(value, users, except_key=None):
    """True when this email or phone number is already a login."""
    wanted = _login_names(value)
    if not wanted:
        return False
    for key, user in (users or {}).items():
        if except_key is not None and key == except_key:
            continue
        row = user or {}
        if wanted & _login_names(key) or wanted & _login_names(row.get('email')) or wanted & _login_names(row.get('phone')):
            return True
    return False


def find_login(raw, users):
    """Match an email or a driver phone number. The stored account key is returned."""
    text = str(raw or '').strip()
    email = normalize_email(text)
    if email and email in users:
        return email, users[email]
    phone = normalize_phone(text)
    if phone and phone in users:
        return phone, users[phone]
    if not phone:
        return None, None
    for key, user in users.items():
        if normalize_phone((user or {}).get('phone')) == phone:
            return key, user
    return None, None


def find_shop_by_number(number, users=None):
    number = normalize_employee_number(number)
    users = load_users() if users is None else users
    for key, user in users.items():
        if user.get('role') == 'shop' and normalize_employee_number(user.get('employee_number')) == number:
            return key, user
    return None, None


def modules_label(user):
    if (user or {}).get('role') == 'admin':
        return 'All modules'
    labels = [item['short'] for item in MODULES if item['id'] in effective_module_ids(user) and item['id'] != 'dashboard']
    return ', '.join(labels) if labels else 'Dashboard only'


def normalize_role(role):
    """Map retired staff roles onto Ora Glass employee. Returns (stored role, module preset role)."""
    if role in LEGACY_STAFF_ROLES:
        return 'employee', role
    if role in ROLES:
        return role, role
    return None, None


def apply_modules(record, data, preset_role=None):
    """Persist module access. Customers cannot be given anything outside their ceiling."""
    role = record.get('role')
    if role == 'admin':
        record.pop('modules', None)
        return None
    if role == 'shop':
        if isinstance(data.get('modules'), list) and any(str(item or '').strip() for item in data.get('modules')):
            return 'Shop workers cannot be given modules.'
        record['modules'] = []
        return None
    if role == 'driver':
        record['modules'] = []
        return None
    if 'modules' not in data:
        if preset_role in LEGACY_ROLE_MODULES:
            record['modules'] = list(LEGACY_ROLE_MODULES[preset_role])
        return None
    raw = data.get('modules')
    if not isinstance(raw, list):
        return 'Modules must be a list.'
    cleaned = []
    for item in raw:
        module_id = canonical_module_id(clean_text(item, 40))
        if module_id is None:
            if not clean_text(item, 40):
                continue
            return 'Unknown module.'
        if module_id not in cleaned:
            cleaned.append(module_id)
    if role == 'customer':
        extra = [module_id for module_id in cleaned if module_id not in CUSTOMER_CEILING]
        if extra:
            return 'That module is not available to customer users.'
        record['modules'] = [module_id for module_id in CUSTOMER_CEILING if module_id in cleaned]
        record['modules_explicit'] = True
        return None
    record['modules'] = [module_id for module_id in MODULE_IDS if module_id in cleaned]
    record['modules_explicit'] = True
    return None


def _enforce(module=None, admin=False):
    user = current_user()
    if not user:
        return None, unauthenticated()
    if user.get('must_change_password') and not session.get('impersonator') and request.endpoint not in PASSWORD_CHANGE_ENDPOINTS:
        if wants_json():
            return None, json_error('Password change required', 403)
        return None, redirect(url_for('change_password'))
    if admin and user.get('role') != 'admin':
        return None, forbidden()
    if module and not user_has_module(user, module):
        return None, forbidden()
    return user, None


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        _user, response = _enforce()
        if response is not None:
            return response
        return view(*args, **kwargs)
    return wrapped


def module_required(module):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            _user, response = _enforce(module=module)
            if response is not None:
                return response
            return view(*args, **kwargs)
        return wrapped
    return decorator


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        _user, response = _enforce(admin=True)
        if response is not None:
            return response
        return view(*args, **kwargs)
    return wrapped


def json_body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None
    return data


def clean_text(value, limit):
    return str(value or '').replace('\x00', '').strip()[:limit]


def slugify(value):
    text = re.sub(r'[^a-z0-9]+', '-', (value or '').strip().lower()).strip('-')
    return text[:64]


def new_customer_id(name, customers):
    base = slugify(name) or 'customer'
    candidate = base
    suffix = 2
    while candidate in customers:
        candidate = f'{base[:50]}-{suffix}'
        suffix += 1
    return candidate


def safe_next(url):
    if not url or not isinstance(url, str):
        return None
    if not url.startswith('/') or url.startswith('//') or '\\' in url:
        return None
    return url


def external_base():
    configured = os.environ.get('BASE_URL', '').strip().rstrip('/')
    if configured:
        return configured
    return request.host_url.rstrip('/')


def setup_url_for(token):
    return external_base() + url_for('setup_password', token=token)


def scope_note(user=None):
    user = current_user() if user is None else user
    if not user or user.get('role') != 'customer':
        return ''
    customer = load_customers().get(user.get('customer_id') or '')
    if not customer:
        return ''
    return f"Showing records for {customer['name']}."


def effective_tier_for(user, customers=None, tiers=None):
    customers = load_customers() if customers is None else customers
    tiers = load_tiers() if tiers is None else tiers
    return resolve_effective_tier(user, customers, tiers)


def tier_label(tier, tiers=None):
    tiers = load_tiers() if tiers is None else tiers
    return (tiers.get(tier) or {}).get('label') or tier


def _resale_label(customer):
    import resale
    return resale.resale_label(customer)


def _qbo_tax_label(customer):
    if customer.get('tax_exempt'):
        import quickbooks
        exempt = quickbooks.suggested_tax_code('', tax_exempt=True)
        name = quickbooks.tax_code_name(exempt or customer.get('qbo_tax_code'))
        return name or 'Tax exempt'
    import quickbooks
    return quickbooks.tax_code_name(customer.get('qbo_tax_code'))


def _current_fx():
    import currency_rules
    return currency_rules.rate_on(date.today())


def _stored_fx(record):
    """The USD/CAD rate saved on a quote or order. Missing rates use the rate in effect today."""
    try:
        rate = float((record or {}).get('fx_rate'))
    except (TypeError, ValueError):
        rate = 0
    if rate > 0:
        return rate
    rate, _effective = _current_fx()
    return rate


def _currency_factor(target, fx_rate):
    """Multiply a USD amount to reach the target currency. CAD uses the stored ERP rate."""
    if str(target or 'usd').lower() != 'cad':
        return 1.0
    return float(fx_rate) if fx_rate else 1.0


def _switch_factor(target, fx_rate):
    """Convert an amount that is already in the other currency."""
    rate = float(fx_rate) if fx_rate else 1.0
    if rate <= 0:
        rate = 1.0
    return rate if str(target or 'usd').lower() == 'cad' else (1 / rate)


def _required_currency(customer):
    import customer_accounts
    row = customer_accounts.home_account(customer or {})
    if row and row.get('currency') in CURRENCIES:
        return row['currency']
    import currency_rules
    return currency_rules.customer_currency(customer or {})


def _shown_credit_currency(customer):
    import quickbooks
    if quickbooks.is_canadian(customer):
        return _required_currency(customer)
    return str((customer or {}).get('credit_currency') or 'usd').lower()


def _lock_credit_currency(customer):
    import quickbooks
    if quickbooks.is_canadian(customer):
        customer['credit_currency'] = _required_currency(customer)


def _erp_fx(day):
    """CAD per 1 USD from the rate history, for the invoice date."""
    import currency_rules
    return currency_rules.rate_on(day)


def _shown_fx_date(invoice):
    """The seed rate has no real effective day, so the invoice date is the date to show."""
    import currency_rules
    stored = str((invoice or {}).get('fx_date') or '')[:10]
    if stored and stored != currency_rules.SEED_EFFECTIVE:
        return stored
    return str((invoice or {}).get('invoice_date') or '')[:10] or stored


def _rack_alert_days(customer):
    import racks as rack_book
    return rack_book.alert_days(customer)


def _account_rows(customer, orders=None, invoices=None, payments=None):
    """Each issuing company, with its balance when the books were passed in."""
    import customer_accounts
    customer_accounts.ensure_accounts(customer)
    rows = []
    home = customer_accounts.home_entity(customer)
    seen = set()
    for entity in customer_accounts.ENTITIES:
        row = customer_accounts.account(customer, entity)
        if not row:
            continue
        seen.add((entity, row.get('currency')))
        rows.append(_account_balance(customer, row, orders, invoices, payments))
    if invoices is not None:
        for invoice in invoices:
            if invoice.get('customer_id') != customer.get('id') or invoice.get('voided'):
                continue
            entity = customer_accounts.document_entity(invoice, home)
            currency = str(invoice.get('currency') or 'usd').lower()
            if (entity, currency) in seen:
                continue
            seen.add((entity, currency))
            rows.append(_account_balance(customer, {
                'entity': entity,
                'label': customer_accounts.LABELS.get(entity, entity),
                'currency': currency,
                'gst': entity == 'ca',
                'credit_limit': 0,
                'qbo_id': '',
            }, orders, invoices, payments))
    return rows


def _account_balance(customer, row, orders, invoices, payments):
    import customer_accounts
    entity = row.get('entity')
    currency = row.get('currency') or 'usd'
    view = {
        'entity': entity,
        'label': row.get('label') or customer_accounts.LABELS.get(entity, ''),
        'currency': currency,
        'gst': bool(row.get('gst')),
        'credit_limit': money(row.get('credit_limit') or 0),
        'qbo_id': row.get('qbo_id') or '',
        'balance': 0,
        'open_receivables': 0,
    }
    if orders is None or invoices is None or payments is None:
        return view
    available, limit, receivables = available_credit(
        customer, currency, orders, invoices, payments, issuer=entity,
    )
    credits = 0.0
    for note in invoices:
        if document_type(note) != 'credit_note' or note.get('voided'):
            continue
        if note.get('customer_id') != customer.get('id'):
            continue
        if str(note.get('currency') or 'usd').lower() != currency:
            continue
        if (note.get('issuer') or 'us') != entity:
            continue
        remaining = round(money(note.get('total')) - credit_note_applied(note), 2)
        if remaining > 0:
            credits += remaining
    view['credit_limit'] = limit
    view['open_receivables'] = receivables
    view['available_credit'] = available
    view['unapplied_credits'] = round(credits, 2)
    view['balance'] = round(receivables - credits, 2)
    return view


def public_customer(customer_id, customer, tiers, user_count, orders=None, invoices=None, payments=None):
    import customer_accounts
    return {
        'id': customer_id,
        'name': customer.get('name') or '',
        'domain': customer.get('domain') or '',
        'address': customer.get('address') or '',
        'city': customer.get('city') or '',
        'state': customer.get('state') or '',
        'zip': customer.get('zip') or '',
        'country': customer.get('country') or 'United States',
        'province': customer.get('province') or '',
        'pst_number': customer.get('pst_number') or '',
        'qst_number': customer.get('qst_number') or '',
        'tax_code_override': bool(customer.get('tax_code_override')),
        'tax_exempt': bool(customer.get('tax_exempt')),
        'qbo_tax_code': customer.get('qbo_tax_code') or '',
        'qbo_tax_code_label': _qbo_tax_label(customer),
        'us_state': customer.get('us_state') or '',
        'export_no_tax': bool(customer.get('export_no_tax')),
        'resale_label': _resale_label(customer),
        'phone': customer.get('phone') or '',
        'email': customer.get('email') or '',
        'credit_approved': bool(customer.get('credit_approved')),
        'payment_terms': customer.get('payment_terms') or 'Net 30',
        'payment_terms_days': payment_term_days(customer),
        'credit_limit': money(customer.get('credit_limit') or 0),
        'credit_currency': _shown_credit_currency(customer),
        'home_entity': customer_accounts.home_entity(customer),
        'accounts': _account_rows(customer, orders, invoices, payments),
        'tier': customer.get('tier') or '',
        'tier_label': tier_label(customer.get('tier'), tiers),
        'additional_discount_percent': _percent(customer.get('additional_discount_percent')),
        'minimum_sqf_per_piece': _percent(customer.get('minimum_sqf_per_piece'), 100000),
        'rack_alert_days': _rack_alert_days(customer),
        'show_overdue_racks': bool(customer.get('show_overdue_racks')),
        'qb_manual_invoicing': bool(customer.get('qb_manual_invoicing')),
        'status': customer.get('status') or 'active',
        'user_count': user_count,
    }


def public_user(user, customers, tiers):
    customer_id = user.get('customer_id')
    customer = customers.get(customer_id) if customer_id else None
    effective = effective_tier_for(user, customers, tiers)
    allowed = allowed_tier_ids(user, customers, tiers)
    return {
        'email': user.get('email'),
        'name': user.get('name') or '',
        'role': 'employee' if user.get('role') in LEGACY_STAFF_ROLES else user.get('role'),
        'role_label': role_display_name(user),
        'customer_id': customer_id,
        'company': customer.get('name') if customer else None,
        'company_tier': customer.get('tier') if customer else None,
        'company_tier_label': tier_label(customer.get('tier'), tiers) if customer else None,
        'tier_override': user.get('tier_override'),
        'effective_tier': effective,
        'effective_tier_label': tier_label(effective, tiers),
        'allowed_tiers': allowed,
        'allowed_tier_labels': [tier_label(tid, tiers) for tid in allowed],
        'active': bool(user.get('active', True)),
        'must_change_password': bool(user.get('must_change_password')),
        'has_password': bool(user.get('password_hash')),
        'invite_pending': bool(user.get('invite_token_hash')),
        'modules': effective_module_ids(user),
        'modules_label': modules_label(user),
        'customer_subrole': customer_subrole(user) if user.get('role') == 'customer' else None,
        'customer_subrole_label': customer_subrole_label(user) if user.get('role') == 'customer' else None,
        'place_production_orders': can_place_production_orders(user) if user.get('role') == 'customer' else False,
        'edit_orders': bool(user.get('edit_orders')) if user.get('role') in LEGACY_STAFF_ROLES else False,
        'update_order_status': bool(user.get('update_order_status')) if user.get('role') in LEGACY_STAFF_ROLES else False,
        'record_payments': bool(user.get('record_payments')) if user.get('role') in LEGACY_STAFF_ROLES else False,
        'issue_invoices': bool(user.get('issue_invoices')) if user.get('role') in LEGACY_STAFF_ROLES else False,
        'manage_time': bool(user.get('manage_time')) if user.get('role') in LEGACY_STAFF_ROLES else False,
        'manage_payroll': bool(user.get('manage_payroll')) if user.get('role') in LEGACY_STAFF_ROLES else False,
        'uses_time_clock': uses_time_clock(user) if user.get('role') != 'shop' else False,
        'employee_number': user.get('employee_number') or '',
        'has_pin': bool(user.get('pin_hash')),
        'allow_phone_punch': bool(user.get('allow_phone_punch')),
        'pin_locked': bool(user.get('pin_locked')),
        'account': user.get('account') or user.get('email'),
        'phone': user.get('phone') or '',
    }


def apply_allowed_tiers(record, data, customers, tiers):
    """Store an explicit allowed-tier list. The company tier is included only when it is sent."""
    if 'allowed_tiers' not in data:
        return None
    raw = data.get('allowed_tiers')
    if not isinstance(raw, list):
        return 'Allowed tiers must be a list.'
    cleaned = []
    for item in raw:
        tid = clean_text(item, 20)
        if not tid:
            continue
        if tid not in tiers:
            return 'Unknown pricing tier.'
        if tid not in cleaned:
            cleaned.append(tid)
    if not cleaned:
        return 'Choose at least one allowed tier.'
    override = record.get('tier_override') or ''
    customer = (customers or {}).get(record.get('customer_id') or '') or {}
    company_tier = customer.get('tier') or ''
    if override:
        if override not in cleaned:
            return "This user's tier must be one of the allowed tiers."
    elif company_tier:
        if company_tier not in cleaned:
            return 'The company tier is not allowed. Choose one of the allowed tiers for this user.'
    else:
        fallback = 'T2' if 'T2' in tiers else next(iter(tiers), '')
        if fallback not in cleaned:
            return "This user's tier must be one of the allowed tiers."
    draft = dict(record)
    draft['allowed_tiers'] = cleaned
    record['allowed_tiers'] = allowed_tier_ids(draft, customers, tiers)
    return None


def customer_user_counts(users=None):
    users = load_users() if users is None else users
    counts = {}
    for user in users.values():
        customer_id = user.get('customer_id')
        if customer_id:
            counts[customer_id] = counts.get(customer_id, 0) + 1
    return counts


def customer_subrole(user):
    """Customer team role. Missing values stay Sales force so existing accounts do not gain Management."""
    if (user or {}).get('role') != 'customer':
        return None
    value = (user or {}).get('customer_subrole') or 'sales'
    return value if value in {'management', 'sales'} else 'sales'


def customer_subrole_label(user):
    return 'Management' if customer_subrole(user) == 'management' else 'Operations'


def can_place_production_orders(user):
    """Customer privilege to send a quote to production.

    A missing value keeps today's rule: Management can, Operations cannot.
    Ora Glass staff are not this privilege; they use the Orders module.
    """
    if not user or user.get('role') != 'customer':
        return False
    if 'place_production_orders' in user:
        return bool(user.get('place_production_orders'))
    return customer_subrole(user) == 'management'


def apply_place_production_orders(record, data):
    if record.get('role') != 'customer':
        record.pop('place_production_orders', None)
        return
    if 'place_production_orders' in data:
        record['place_production_orders'] = bool(data.get('place_production_orders'))
    elif 'place_production_orders' not in record:
        record['place_production_orders'] = customer_subrole(record) == 'management'


def apply_customer_subrole(record, data):
    if record.get('role') != 'customer':
        record['customer_subrole'] = None
        return None
    if 'customer_subrole' not in data:
        if not record.get('customer_subrole'):
            record['customer_subrole'] = 'sales'
        return None
    value = clean_text(data.get('customer_subrole'), 20).lower()
    if value not in {'management', 'sales'}:
        return 'Customer role must be Management or Operations.'
    record['customer_subrole'] = value
    if value != 'management' and isinstance(record.get('modules'), list):
        record['modules'] = [module_id for module_id in record['modules'] if module_id != 'orders']
    return None


def quotes_visible_to(user, quotes):
    role = user.get('role')
    if role == 'customer':
        customer_id = user.get('customer_id')
        own_company = [quote for quote in quotes if quote.get('customer_id') == customer_id]
        if customer_subrole(user) == 'management':
            return own_company
        email = user.get('email')
        return [quote for quote in own_company if quote.get('user') == email]
    if role == 'admin' or role in LEGACY_STAFF_ROLES:
        return list(quotes)
    return [quote for quote in quotes if quote.get('user') == user.get('email')]


def can_edit_quote(user, quote):
    """Draft quotes can be changed in the calculator until they are ordered or voided.

    Admin and sales can edit any draft they can see. A customer can edit a draft
    of their own company when Quote History already shows it to them.
    """
    if not user or not isinstance(quote, dict):
        return False
    if quote.get('order_id'):
        return False
    if str(quote.get('status') or '').lower() in {'void', 'voided'}:
        return False
    if quote.get('status') != 'draft':
        return False
    if not quotes_visible_to(user, [quote]):
        return False
    role = user.get('role')
    if role in {'admin', 'sales'}:
        return True
    if role == 'customer':
        return True
    return False


def staff_can_order(user):
    """Admins and Ora Glass staff who have the Orders module. Customers never qualify."""
    if not user or user.get('role') == 'customer':
        return False
    return user_has_module(user, 'orders')


def _is_ora_staff(user):
    role = (user or {}).get('role') or ''
    return role == 'admin' or role in LEGACY_STAFF_ROLES


def can_edit_job_address(user, order=None):
    """Ora Glass staff with Orders, and Management at that company, can correct the job address."""
    if not user:
        return False
    if order and user.get('role') == 'customer' and user.get('customer_id') != order.get('customer_id'):
        return False
    if staff_can_order(user):
        return True
    return user.get('role') == 'customer' and customer_subrole(user) == 'management'


def can_edit_orders(user):
    """Admins can edit orders. Employees need the Edit orders privilege. Customers never can."""
    if not _is_ora_staff(user):
        return False
    if user.get('role') == 'admin':
        return True
    return bool(user.get('edit_orders'))


def can_update_order_status(user):
    """Admins can move an order along. Employees need a separate status privilege. Customers never can."""
    if not _is_ora_staff(user):
        return False
    if user.get('role') == 'admin':
        return True
    return bool(user.get('update_order_status'))


def can_record_payments(user):
    """Admins can record payments. Employees need the Record payments privilege. Customers never can."""
    if not _is_ora_staff(user):
        return False
    if user.get('role') == 'admin':
        return True
    return bool(user.get('record_payments')) and (
        user_has_module(user, 'invoices') or user_has_module(user, 'financial')
    )


def can_issue_invoices(user):
    """Admins can create invoices and credit notes. Employees need Issue invoices."""
    if not _is_ora_staff(user):
        return False
    if user.get('role') == 'admin':
        return True
    return bool(user.get('issue_invoices'))


def apply_order_privileges(record, data):
    """Store staff-only order privileges. Customers and admins never keep them."""
    role = record.get('role')
    if role == 'admin' or role == 'customer' or role not in LEGACY_STAFF_ROLES:
        record['edit_orders'] = False
        record['update_order_status'] = False
        record['record_payments'] = False
        record['issue_invoices'] = False
        return
    for field in ('edit_orders', 'update_order_status', 'record_payments', 'issue_invoices'):
        if field in data:
            record[field] = bool(data.get(field))
        elif field not in record:
            record[field] = False


def account_customer(customer_id, customers):
    """A customer company a person can be linked to."""
    if not customer_id or not ID_RE.fullmatch(customer_id or ''):
        return None
    customer = (customers or {}).get(customer_id)
    if not customer:
        return None
    return customer


def blank_customer(customer_id, name, tier):
    return {
        'id': customer_id,
        'name': name,
        'domain': '',
        'address': '',
        'city': '',
        'state': '',
        'zip': '',
        'country': 'United States',
        'phone': '',
        'email': '',
        'credit_approved': False,
        'payment_terms': 'Net 30',
        'tier': tier,
        'status': 'active',
    }


def apply_customer_fields(customer, data, tiers, creating):
    if creating or 'name' in data:
        name = clean_text(data.get('name'), 200)
        if not name:
            return 'Company name is required.'
        customer['name'] = name
    if creating or 'domain' in data:
        domain = clean_text(data.get('domain'), 253).lower()
        domain = domain.replace('https://', '').replace('http://', '').strip().strip('/')
        customer['domain'] = domain
    for field, limit in (
        ('address', 300),
        ('city', 80),
        ('state', 80),
        ('zip', 20),
        ('phone', 40),
    ):
        if creating or field in data:
            value = clean_text(data.get(field), limit)
            if field in {'address', 'city', 'state', 'zip'}:
                import documents
                value = documents.normalize_address_part(value)
            customer[field] = value
    if creating or 'country' in data:
        country = clean_text(data.get('country') or customer.get('country') or 'United States', 80)
        lowered = country.lower()
        if lowered in {'canada', 'ca'}:
            country = 'Canada'
        elif lowered in {'', 'us', 'usa', 'united states', 'united states of america'}:
            country = 'United States'
        customer['country'] = country
    if creating or 'province' in data or 'state' in data or 'zip' in data or 'address' in data or 'country' in data:
        from storage import PROVINCE_CODES, US_STATE_CODES, inferred_province, inferred_us_state
        chosen = clean_text(data.get('province') if 'province' in data else customer.get('province'), 8).upper()
        if chosen not in PROVINCE_CODES and customer.get('country') == 'Canada':
            probe = dict(customer)
            probe['province'] = ''
            chosen = inferred_province(probe)
        customer['province'] = chosen if chosen in PROVINCE_CODES else ''
        state = clean_text(data.get('us_state') if 'us_state' in data else customer.get('us_state'), 8).upper()
        if state not in US_STATE_CODES and customer.get('country') != 'Canada':
            probe = dict(customer)
            probe['us_state'] = ''
            state = inferred_us_state(probe)
        customer['us_state'] = state if state in US_STATE_CODES else ''
    if 'export_no_tax' in data:
        customer['export_no_tax'] = bool(data.get('export_no_tax'))
    if creating or 'tax_exempt' in data:
        customer['tax_exempt'] = bool(data.get('tax_exempt'))
    if creating:
        import tax_numbers
        for field, label in (('pst_number', 'PST'), ('qst_number', 'QST')):
            if field not in data:
                continue
            raw = tax_numbers.normalize(data.get(field))
            if raw and not tax_numbers.saved_number(raw):
                return f'Enter a {label} number with at least 5 characters and one digit.'
            customer[field] = tax_numbers.saved_number(raw)
    if creating or 'tax_code_override' in data:
        customer['tax_code_override'] = bool(data.get('tax_code_override'))
    if creating or 'qbo_tax_code' in data or 'province' in data or 'us_state' in data or 'tax_exempt' in data or 'export_no_tax' in data:
        code = clean_text(data.get('qbo_tax_code') if 'qbo_tax_code' in data else customer.get('qbo_tax_code'), 40)
        if not code and not customer.get('export_no_tax'):
            import quickbooks
            if customer.get('country') == 'Canada' and customer.get('tax_exempt'):
                code = quickbooks.suggested_tax_code(customer.get('province'), True)
            elif customer.get('country') == 'United States':
                code = quickbooks.suggested_us_tax_code(customer.get('us_state'))
        customer['qbo_tax_code'] = code
    if creating or 'email' in data:
        email = normalize_email(data.get('email'))
        if email and not valid_email(email):
            return 'Company email is invalid.'
        customer['email'] = email
    if creating or 'payment_terms' in data or 'payment_terms_days' in data:
        terms_error = apply_payment_terms(customer, data)
        if terms_error:
            return terms_error
    if creating or 'credit_limit' in data or 'credit_currency' in data:
        credit_error = apply_credit_limit(customer, data if not creating else {
            'credit_limit': data.get('credit_limit', 0),
            'credit_currency': data.get('credit_currency') or 'usd',
        })
        if credit_error:
            return credit_error
    _lock_credit_currency(customer)
    if creating or 'credit_approved' in data:
        customer['credit_approved'] = bool(data.get('credit_approved'))
    if creating or 'tier' in data:
        tier = clean_text(data.get('tier'), 20)
        if tier not in tiers:
            return 'Unknown pricing tier.'
        customer['tier'] = tier
    if creating or 'additional_discount_percent' in data:
        customer['additional_discount_percent'] = _percent(data.get('additional_discount_percent'))
    if creating or 'price_addon_percent' in data:
        customer['price_addon_percent'] = _percent(data.get('price_addon_percent'), 1000)
    if creating or 'minimum_sqf_per_piece' in data:
        customer['minimum_sqf_per_piece'] = _percent(data.get('minimum_sqf_per_piece'), 100000)
    if creating or 'status' in data:
        status = clean_text(data.get('status') or 'active', 20)
        if status not in {'active', 'inactive'}:
            return 'Status must be active or inactive.'
        customer['status'] = status
    if creating or 'rack_alert_days' in data:
        raw = data.get('rack_alert_days', 14)
        if isinstance(raw, bool) or isinstance(raw, float):
            return 'Rack alert after (days) must be a whole number of at least 1.'
        text = str(raw).strip()
        if not text.isdigit():
            return 'Rack alert after (days) must be a whole number of at least 1.'
        days = int(text)
        if days < 1:
            return 'Rack alert after (days) must be a whole number of at least 1.'
        customer['rack_alert_days'] = days
    if creating or 'show_overdue_racks' in data:
        customer['show_overdue_racks'] = bool(data.get('show_overdue_racks'))
    if 'qb_manual_invoicing' in data:
        customer['qb_manual_invoicing'] = bool(data.get('qb_manual_invoicing'))
    return None


def active_admin_count(users, ignore_email=None):
    total = 0
    for email, user in users.items():
        if ignore_email and email == ignore_email:
            continue
        if user.get('role') == 'admin' and user.get('active', True):
            total += 1
    return total


def bootstrap_admin():
    """Create the first admin from ADMIN_EMAIL and ADMIN_PASSWORD. Never resets an existing admin."""
    email = normalize_email(os.environ.get('ADMIN_EMAIL'))
    password = os.environ.get('ADMIN_PASSWORD') or ''
    if not email or not password:
        return 'skipped'
    if not valid_email(email):
        logger.error('ADMIN_EMAIL is not a valid email; admin was not created')
        return 'rejected'
    ok, message = password_is_strong(password)
    if not ok:
        logger.error('ADMIN_PASSWORD was rejected (%s). Admin was not created.', message)
        return 'rejected'
    users = load_users()
    if any(user.get('role') == 'admin' and user.get('password_hash') for user in users.values()):
        return 'exists'
    if email in users and users[email].get('role') != 'admin':
        logger.error('ADMIN_EMAIL %s already exists as %s; not overwriting', email, users[email].get('role'))
        return 'rejected'
    name = clean_text(os.environ.get('ADMIN_NAME') or 'Administrator', 120) or 'Administrator'
    record = users.get(email) or new_user(email=email, name=name, role='admin')
    record['name'] = name
    record['role'] = 'admin'
    record['customer_id'] = None
    record['tier_override'] = None
    record['password_hash'] = hash_password(password)
    record['must_change_password'] = False
    record['active'] = True
    record['invite_token_hash'] = None
    record['invite_expires'] = None
    users[email] = record
    save_users(users)
    logger.warning('Bootstrapped admin %s from ADMIN_EMAIL. Unset ADMIN_PASSWORD after confirming login.', email)
    return 'created'


_bootstrap_lock = threading.Lock()


def bootstrap_once():
    if _state['bootstrapped']:
        return
    with _bootstrap_lock:
        if _state['bootstrapped']:
            return
        _bootstrap_work()


def _bootstrap_work():
    os.makedirs(data_dir(), exist_ok=True)
    if os.environ.get('AUTO_SEED', '1') != '0':
        apply_seed(issue_links=False)
    bootstrap_admin()
    try:
        import highq_owners
        highq_owners.reassign_quote_owners()
    except Exception:
        logger.exception('HighQ quote owner fix failed')
    try:
        import copy_notes
        copy_notes.strip_stored_copy_notes()
    except Exception:
        logger.exception('Copy history cleanup failed')
    try:
        production.migrate_registry_names()
    except Exception:
        logger.exception('Production ID name migration failed')
    try:
        import tax_numbers
        tax_numbers.seed_current_numbers()
        tax_numbers.seed_seller_gst()
    except Exception:
        logger.exception('Tax number history seed failed')
    try:
        _migrate_order_one_review()
    except Exception:
        logger.exception('Order 1 review migration failed')
    try:
        _migrate_igu_names()
    except Exception:
        logger.exception('IGU name normalization failed')
    try:
        load_invoices()
    except Exception:
        logger.exception('Invoice company correction failed')
    try:
        recompute_packing_allocations({'email': 'system', 'role': 'admin', 'name': 'System'})
    except Exception:
        logger.exception('Packing list recompute failed')
    try:
        _enable_open_windows_manual_invoicing()
    except Exception:
        logger.exception('Open Windows manual QuickBooks invoicing was not enabled')
    try:
        import qb_links
        qb_links.recheck_all()
    except Exception:
        logger.exception('QuickBooks invoice link check failed')
    _state['bootstrapped'] = True


def _customer_scope_block(status, message):
    if wants_json() or request.path.startswith('/api/'):
        return json_error(message, status)
    flash(message, 'error')
    user = current_user()
    if user and user_has_module(user, 'dashboard'):
        return redirect(url_for('dashboard'))
    return render_template('module.html', module='Access denied', note=message), status


def _customer_record_owner(kind, record_id):
    if kind == 'order':
        rows = load_orders()
    elif kind == 'quote':
        rows = load_quotes()
    elif kind == 'invoice':
        rows = load_invoices()
    else:
        rows = load_payments()
    row = next((item for item in rows or [] if item.get('id') == record_id), None)
    if not isinstance(row, dict):
        return None
    return str(row.get('customer_id') or '')


_CUSTOMER_RECORD_PATHS = (
    (re.compile(r'^/(?:api/)?orders/(\d+)(?:/|$)'), 'order'),
    (re.compile(r'^/api/quotes/(\d+)(?:/|$)'), 'quote'),
    (re.compile(r'^/(?:api/)?invoices/(\d+)(?:/|$)'), 'invoice'),
    (re.compile(r'^/api/payments/(\d+)(?:/|$)'), 'payment'),
)


def _keep_customer_on_their_account():
    """A customer account cannot ask for another company's records, by id or by customer id."""
    user = current_user()
    if not user or user.get('role') != 'customer':
        return None
    own = str(user.get('customer_id') or '')
    for key in ('customer_id', 'cid'):
        for source in (request.args, request.form):
            supplied = source.get(key)
            if supplied not in (None, '') and str(supplied) != own:
                return _customer_scope_block(403, 'Access denied')
        if request.view_args and key in request.view_args and str(request.view_args.get(key)) != own:
            return _customer_scope_block(403, 'Access denied')
    if request.method in {'POST', 'PUT', 'PATCH'}:
        data = request.get_json(silent=True)
        if isinstance(data, dict):
            for key in ('customer_id', 'cid'):
                supplied = data.get(key)
                if supplied not in (None, '') and str(supplied) != own:
                    return _customer_scope_block(403, 'Access denied')
    for pattern, kind in _CUSTOMER_RECORD_PATHS:
        match = pattern.match(request.path)
        if not match:
            continue
        owner = _customer_record_owner(kind, int(match.group(1)))
        if owner is None:
            return None
        if owner != own:
            return _customer_scope_block(404, 'Not found')
        return None
    return None


@app.before_request
def _bootstrap_before_request():
    bootstrap_once()
    try:
        import quickbooks
        quickbooks.maybe_poll()
    except Exception:
        logger.exception('QuickBooks poll failed')
    return _keep_customer_on_their_account()


@app.after_request
def _security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    if response.headers.get('Content-Type', '').startswith('text/html'):
        response.headers['Cache-Control'] = 'no-store'
    return response


@app.context_processor
def inject_user():
    user = current_user()
    allowed = set(effective_module_ids(user)) if user else set()
    if user and user.get('role') == 'customer':
        allowed.add('racks')
    nav = [dict(item) for item in MODULES if item['id'] in allowed]
    if user and user.get('role') == 'driver':
        nav = [{'id': 'racks', 'label': 'Racks', 'endpoint': 'rack_scan'}]
    if user and user.get('role') == 'customer':
        nav.append({'id': 'company', 'label': 'Company', 'endpoint': 'company_page'})
    review_count = _orders_awaiting_staff(user)
    if review_count:
        nav = [
            dict(item, label=f"{item['label']} ({review_count})") if item.get('id') == 'orders' else item
            for item in nav
        ]
    stale_packed_count = len(_stale_packed_rows(user)) if user and staff_can_order(user) else 0
    if stale_packed_count and not review_count:
        nav = [
            dict(item, label=f"{item['label']} ({stale_packed_count} packed)") if item.get('id') == 'orders' else item
            for item in nav
        ]
    if user and staff_can_order(user):
        import racks as rack_book
        open_damage = rack_book.open_damage_count()
        if open_damage:
            nav = [
                dict(item, label=f"{item['label']} ({open_damage})")
                if item.get('endpoint') == 'racks_page' else item
                for item in nav
            ]
    impersonation = None
    admin = _impersonator_user()
    if admin and user and user.get('role') == 'customer':
        customer = load_customers().get(user.get('customer_id') or '') or {}
        impersonation = {
            'user': user.get('name') or user.get('email') or '',
            'customer': customer.get('name') or user.get('customer_id') or '',
        }
    return {
        'current_user': user,
        'nav_modules': nav,
        'has_dashboard': 'dashboard' in allowed,
        'review_count': review_count,
        'impersonation': impersonation,
    }


@app.errorhandler(CSRFError)
def handle_csrf(_error):
    if wants_json():
        return json_error('CSRF validation failed', 400)
    flash('Your session expired. Please try again.', 'error')
    if current_user():
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))


@app.route('/')
def index():
    user = current_user()
    if user:
        if user.get('role') == 'shop':
            return redirect(url_for('punch'))
        if user.get('role') == 'driver':
            return redirect(url_for('rack_scan'))
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user() and request.method == 'GET':
        user = current_user()
        if user.get('role') == 'shop':
            return redirect(url_for('punch'))
        if user.get('role') == 'driver':
            return redirect(url_for('rack_scan'))
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        submitted = request.form.get('email') or ''
        password = request.form.get('password') or ''
        ip = request.remote_addr or ''
        next_url = safe_next(request.form.get('next') or request.args.get('next')) or ''
        login_key = normalize_email(submitted) or normalize_phone(submitted)
        if login_limiter.is_limited(login_key, ip):
            flash('Too many login attempts. Try again in a few minutes.', 'error')
            return render_template('login.html', next_url=next_url), 429
        users = load_users()
        account, user = find_login(submitted, users)
        if not user or not verify_password(user.get('password_hash'), password):
            login_limiter.record_failure(login_key, ip)
            logger.info('Failed login for %s', login_key or '(blank)')
            flash('Invalid credentials', 'error')
            return render_template('login.html', next_url=next_url)
        if not user.get('active', True):
            login_limiter.record_failure(login_key, ip)
            flash('This account is disabled.', 'error')
            return render_template('login.html', next_url=next_url)
        if user.get('role') == 'customer':
            customer = load_customers().get(user.get('customer_id') or '')
            if not customer or customer.get('status') == 'inactive':
                login_limiter.record_failure(login_key, ip)
                flash('This account is disabled.', 'error')
                return render_template('login.html', next_url=next_url)
        login_limiter.clear(login_key, ip)
        session.clear()
        session['user'] = account
        session.permanent = True
        if user.get('must_change_password'):
            return redirect(url_for('change_password'))
        if user.get('role') == 'shop':
            session['long_session'] = True
            return redirect(url_for('punch'))
        if user.get('role') == 'driver':
            return redirect(next_url or url_for('rack_scan'))
        if user.get('role') == 'admin':
            return redirect(url_for('enter_account', next=next_url) if next_url else url_for('enter_account'))
        return redirect(next_url or url_for('dashboard'))
    return render_template('login.html', next_url=safe_next(request.args.get('next')) or '')


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    return redirect(url_for('login'))


def _impersonator_user():
    if not has_request_context():
        return None
    key = session.get('impersonator')
    if not key:
        return None
    user = load_users().get(key)
    if not user or user.get('role') != 'admin' or not user.get('active', True):
        return None
    return user


def _acting_sentence(admin, viewer):
    import impersonation
    return impersonation.acting_label(
        (admin or {}).get('name') or (admin or {}).get('email'),
        (viewer or {}).get('name') or (viewer or {}).get('email'),
    )


def _note_acting(record, kind):
    """Keep a new record on the customer user, and note the admin who made it."""
    admin = _impersonator_user()
    if not admin or not isinstance(record, dict):
        return record
    viewer = current_user() or {}
    import impersonation
    record['by_admin'] = True
    record['created_by_admin'] = admin.get('email') or ''
    record['created_by_admin_name'] = admin.get('name') or admin.get('email') or 'Admin'
    record['on_behalf_of'] = viewer.get('email') or ''
    record['on_behalf_of_name'] = viewer.get('name') or viewer.get('email') or ''
    record['acting_label'] = _acting_sentence(admin, viewer)
    if isinstance(record.get('changelog'), list):
        record['changelog'].append({
            'at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            'user': viewer.get('email') or '',
            'changes': [{'field': 'acting', 'new': record['acting_label']}],
        })
    impersonation.record(admin, viewer, kind, record.get('acting_label'))
    return record


def _portal_users(customer_id):
    rows = []
    customers = load_customers()
    tiers = load_tiers()
    for key, user in load_users().items():
        if user.get('role') != 'customer' or user.get('customer_id') != customer_id:
            continue
        if not user.get('active', True):
            continue
        view = dict(user)
        view['account'] = key
        public = public_user(view, customers, tiers)
        public['account'] = key
        rows.append(public)
    rows.sort(key=lambda row: (row.get('name') or '', row.get('email') or ''))
    return rows


def _start_impersonation(admin_key, target_key):
    users = load_users()
    admin = users.get(admin_key)
    if not admin or admin.get('role') != 'admin' or not admin.get('active', True):
        return 'Only an administrator can view the portal as a customer.'
    target = users.get(target_key)
    if not target or target.get('role') != 'customer' or not target.get('active', True):
        return 'Choose one of that customer\'s portal users.'
    customer = load_customers().get(target.get('customer_id') or '')
    if not customer or customer.get('status') == 'inactive':
        return 'That customer is not active.'
    import impersonation
    impersonation.record(admin, target, 'start', customer.get('name') or '')
    session['user'] = target_key
    session['impersonator'] = admin_key
    session.permanent = True
    return None


@app.route('/enter', methods=['GET'])
@admin_required
def enter_account():
    return render_template('enter.html', next_url=safe_next(request.args.get('next')) or '')


@app.route('/enter/continue', methods=['POST'])
@admin_required
def enter_as_admin():
    return redirect(safe_next(request.form.get('next')) or url_for('dashboard'))


@app.route('/api/impersonation/customers', methods=['GET'])
@admin_required
def impersonation_customers():
    rows = []
    for customer_id, customer in load_customers().items():
        if customer.get('books_entity') or customer.get('status') == 'inactive':
            continue
        users = _portal_users(customer_id)
        rows.append({
            'id': customer_id,
            'name': customer.get('name') or customer_id,
            'users': [
                {
                    'account': user.get('account'),
                    'name': user.get('name') or user.get('email') or '',
                    'email': user.get('email') or '',
                    'role_label': user.get('customer_subrole_label') or '',
                }
                for user in users
            ],
        })
    rows.sort(key=lambda row: row['name'].lower())
    return jsonify(rows)


@app.route('/impersonate', methods=['POST'])
@admin_required
def impersonate():
    data = json_body() or request.form
    target = clean_text((data or {}).get('account'), 120)
    error = _start_impersonation(session.get('user'), target)
    if error:
        if wants_json():
            return json_error(error, 400)
        flash(error, 'error')
        return redirect(url_for('enter_account'))
    if wants_json():
        return jsonify({'ok': True})
    return redirect(url_for('dashboard'))


@app.route('/impersonate/stop', methods=['POST'])
@login_required
def stop_impersonation():
    admin_key = session.get('impersonator')
    admin = _impersonator_user()
    viewer = current_user()
    if not admin:
        return redirect(url_for('dashboard'))
    import impersonation
    impersonation.record(admin, viewer, 'stop', '')
    session['user'] = admin_key
    session.pop('impersonator', None)
    return redirect(url_for('dashboard'))


@app.route('/setup-password/<token>', methods=['GET', 'POST'])
def setup_password(token):
    user = _user_for_token(token)
    if not user:
        return render_template('setup_password.html', invalid=True), 400
    if request.method == 'POST':
        password = request.form.get('password') or ''
        confirm = request.form.get('confirm') or ''
        if password != confirm:
            flash('Passwords do not match.', 'error')
            return render_template('setup_password.html', invalid=False, email=user['email'])
        ok, message = password_is_strong(password)
        if not ok:
            flash(message, 'error')
            return render_template('setup_password.html', invalid=False, email=user['email'])
        users = load_users()
        current = users.get(user['email'])
        if not current or not invite_matches(current, token):
            return render_template('setup_password.html', invalid=True), 400
        current['password_hash'] = hash_password(password)
        current['must_change_password'] = False
        current['invite_token_hash'] = None
        current['invite_expires'] = None
        current['active'] = True
        users[current['email']] = current
        save_users(users)
        flash('Password saved. You can sign in.', 'success')
        return redirect(url_for('login'))
    return render_template('setup_password.html', invalid=False, email=user['email'])


def _user_for_token(token):
    now = datetime.now(timezone.utc)
    for user in load_users().values():
        if invite_matches(user, token, now=now):
            return user
    return None


@app.route('/account/password', methods=['GET', 'POST'])
@login_required
def change_password():
    user = current_user()
    if request.method == 'POST':
        current_password = request.form.get('current_password') or ''
        password = request.form.get('password') or ''
        confirm = request.form.get('confirm') or ''
        if not verify_password(user.get('password_hash'), current_password):
            flash('Current password is incorrect.', 'error')
            return render_template('change_password.html', must_change=bool(user.get('must_change_password')))
        if password != confirm:
            flash('Passwords do not match.', 'error')
            return render_template('change_password.html', must_change=bool(user.get('must_change_password')))
        if password == current_password:
            flash('Choose a different password.', 'error')
            return render_template('change_password.html', must_change=bool(user.get('must_change_password')))
        ok, message = password_is_strong(password)
        if not ok:
            flash(message, 'error')
            return render_template('change_password.html', must_change=bool(user.get('must_change_password')))
        users = load_users()
        account = session.get('user')
        users[account]['password_hash'] = hash_password(password)
        users[account]['must_change_password'] = False
        save_users(users)
        flash('Password updated.', 'success')
        if users[account].get('role') == 'driver':
            return redirect(url_for('rack_scan'))
        return redirect(url_for('dashboard'))
    return render_template('change_password.html', must_change=bool(user.get('must_change_password')))


def _quickbooks_expired(user):
    if not user or user.get('role') != 'admin':
        return False
    import quickbooks
    return quickbooks.any_connection_expired()


def role_display_name(user):
    role = (user or {}).get('role') or ''
    if role in ROLES:
        return ROLES[role]['name']
    return {'sales': 'Ora Glass employee', 'production': 'Ora Glass employee', 'viewer': 'Ora Glass employee'}.get(role, role)


def _own_customer(user):
    if not user or user.get('role') != 'customer':
        return None
    return load_customers().get(user.get('customer_id') or '')


def _customer_uses_resale(user):
    import quickbooks
    customer = _own_customer(user)
    return bool(customer) and not quickbooks.is_canadian(customer)


def _canada_tax_label(user):
    import quickbooks
    customer = _own_customer(user)
    if not customer or not quickbooks.is_canadian(customer):
        return ''
    if str(customer.get('province') or '').upper() == 'QC':
        return 'QST number'
    return 'PST number'


def _resale_warnings(user):
    import resale
    customers = load_customers()
    if user.get('role') == 'customer':
        customer = customers.get(user.get('customer_id') or '')
        scoped = {user.get('customer_id'): customer} if customer else {}
        return resale.warnings_for(scoped)
    if user.get('role') in {'admin', 'employee'}:
        return resale.warnings_for(customers)
    return []


def _can_review_resale(user):
    return bool(user) and user.get('role') in {'admin', 'employee'}


def _can_view_resale(user, customer_id):
    if not user:
        return False
    if _can_review_resale(user):
        return True
    return user.get('role') == 'customer' and user.get('customer_id') == customer_id


@app.route('/dashboard')
@login_required
def dashboard():
    user = current_user()
    if not user_has_module(user, 'dashboard'):
        return forbidden()
    import racks as rack_book
    return render_template(
        'dashboard.html',
        user=user,
        role_name=role_display_name(user),
        modules=effective_module_ids(user),
        can_payroll=can_manage_payroll(user),
        can_time=can_manage_time(user),
        template_requests=open_request_count() if user.get('role') == 'admin' else 0,
        qbo_expired=_quickbooks_expired(user),
        resale_warnings=_resale_warnings(user),
        show_resale=_customer_uses_resale(user),
        canada_tax_label=_canada_tax_label(user),
        review_count=_orders_awaiting_staff(user),
        stale_packed=_stale_packed_rows(user),
        stale_packed_days=_stale_packed_days(),
        is_admin=user.get('role') == 'admin',
        overdue_racks=_overdue_rack_panel(user),
        overdue_report=_overdue_report(user),
        customer_overdue=_customer_overdue_panel(user),
        open_damage_reports=rack_book.open_damage_count() if staff_can_order(user) else 0,
    )


def quote_template_context(user):
    tiers = load_tiers()
    customers = load_customers()
    ordered = ordered_tiers(tiers)
    if user.get('role') == 'customer':
        allowed = set(allowed_tier_ids(user, customers, tiers))
        choices = [(tid, cfg) for tid, cfg in ordered if tid in allowed]
        effective = default_quote_tier(user, customers, tiers)
    else:
        choices = ordered
        effective = effective_tier_for(user, customers, tiers)
    locked = len(choices) <= 1
    locked_id = choices[0][0] if locked and choices else effective
    glass, spacers, sealants = _live_materials()
    from quoting import temper_flags_map, temper_switch_map
    import quickbooks
    with quickbooks.connection_scope('ca'):
        tax_settings = quickbooks.load_settings()
    tax_choices = {
        str(row.get('id')): row.get('name') or ''
        for row in (tax_settings.get('tax_code_choices') or [])
        if isinstance(row, dict)
    }
    tax_exempt_code = str(tax_settings.get('tax_exempt_code') or '').strip()
    own = customers.get(user.get('customer_id') or '') or {}
    return {
        'glass': glass,
        'spacers': spacers,
        'sealants': sealants,
        'can_choose_tier': not locked,
        'tiers': choices,
        'default_tier': effective,
        'locked_tier': locked_id,
        'locked_tier_label': tier_label(locked_id, tiers),
        'sealant_matches': sealant_match_map(spacers, sealants),
        'import_admin': user.get('role') == 'admin',
        'import_customer': user.get('role') == 'customer',
        'import_customer_id': user.get('customer_id') or '',
        'irregular_rate': load_pricing_settings()['irregular_shape_surcharge'],
        'drawing_note': DRAWING_NOTE,
        'erp_rate': _current_fx()[0] if user.get('role') != 'customer' else 1,
        'show_fx_rate': user.get('role') != 'customer',
        'tax_rates': __import__('tax_numbers').TAX_RATES,
        'own_tax': {
            'province': own.get('province') or '',
            'pst_number': own.get('pst_number') or '',
            'qst_number': own.get('qst_number') or '',
            'tax_regime': quickbooks.configured_tax_regime(own, tax_settings, tax_choices, tax_exempt_code),
        } if user.get('role') == 'customer' else None,
        'company_discount_percent': _percent((customers.get(user.get('customer_id') or '') or {}).get('additional_discount_percent')) if user.get('role') == 'customer' else 0,
        'company_minimum_sqf': _effective_minimum(customers.get(user.get('customer_id') or '')) if user.get('role') == 'customer' else 0,
        'formula_minimum_sqf': float(_price_options().get('minimum_sqf') or 0),
        'currency_locked': user.get('role') == 'customer',
        'locked_currency': _required_currency(customers.get(user.get('customer_id') or '')) if user.get('role') == 'customer' else '',
        'import_companies': [
            {
                'id': customer_id,
                'name': (customer or {}).get('name') or customer_id,
                'currency': _required_currency(customer),
                'discount_percent': _percent(customer.get('additional_discount_percent')),
                'minimum_sqf': _effective_minimum(customer),
                'province': (customer or {}).get('province') or '',
                'pst_number': (customer or {}).get('pst_number') or '',
                'qst_number': (customer or {}).get('qst_number') or '',
                'tax_regime': quickbooks.configured_tax_regime(customer, tax_settings, tax_choices, tax_exempt_code),
            }
            for customer_id, customer in sorted(customers.items(), key=lambda item: ((item[1] or {}).get('name') or '').lower())
            if isinstance(customer, dict)
            and customer.get('status') != 'inactive'
            and not __import__('customer_accounts').is_issuing_company_customer(customer_id, customer)
        ] if user.get('role') != 'customer' else [],
        'temper_switch': temper_switch_map(glass),
        'temper_flags': temper_flags_map(glass),
        'import_glass': [item.get('name') for item in glass],
        'import_spacers': [item.get('name') for item in spacers],
        'import_sealants': [item.get('name') for item in sealants],
    }


@app.route('/eula')
def eula():
    return render_template('eula.html')


@app.route('/privacy')
def privacy():
    return render_template('privacy.html')


@app.route('/quickbooks')
@app.route('/quickbooks/launch')
def quickbooks_launch():
    user = current_user()
    if not user:
        return redirect(url_for('login', next='/settings/quickbooks'))
    if user.get('must_change_password'):
        return redirect(url_for('change_password'))
    if user.get('role') != 'admin':
        return forbidden()
    return redirect(url_for('quickbooks_settings'))


@app.route('/quickbooks/disconnected')
def quickbooks_disconnected():
    import quickbooks
    realm = (request.args.get('realmId') or '').strip()
    cleared = False
    mismatched = False
    if realm:
        key = quickbooks.connection_for_realm(realm)
        if key:
            with quickbooks.connection_scope(key):
                tokens = quickbooks.load_tokens()
                if tokens.get('refresh_token') and str(tokens.get('realm_id') or '') == realm:
                    quickbooks.disconnect()
                    cleared = True
                elif tokens.get('refresh_token'):
                    mismatched = True
        elif quickbooks.load_tokens().get('refresh_token'):
            mismatched = True
    else:
        tokens = quickbooks.load_tokens()
        if tokens.get('refresh_token'):
            quickbooks.disconnect()
            cleared = True
    return render_template('quickbooks_disconnected.html', cleared=cleared, mismatched=mismatched)


def _quickbooks_tab_redirect(key=None):
    chosen = key or session.get('qbo_connection') or 'us'
    if chosen not in {'us', 'ca'}:
        chosen = 'us'
    return redirect(url_for('quickbooks_settings', company=chosen) + '#' + chosen)


@app.route('/settings/quickbooks')
@module_required('quickbooks')
def quickbooks_settings():
    import quickbooks
    return render_template('quickbooks.html', status=quickbooks.status_view())


@app.route('/quickbooks/connect')
@module_required('quickbooks')
def quickbooks_connect():
    import secrets as token_secrets
    import quickbooks
    try:
        state = token_secrets.token_urlsafe(24)
        session['qbo_state'] = state
        key = request.args.get('connection') or 'us'
        session['qbo_connection'] = key if key in {'us', 'ca'} else 'us'
        return redirect(quickbooks.authorize_url(state))
    except quickbooks.QuickBooksError as exc:
        flash(str(exc), 'error')
        return _quickbooks_tab_redirect()


@app.route('/quickbooks/callback')
@module_required('quickbooks')
def quickbooks_callback():
    import quickbooks
    if request.args.get('error'):
        flash('QuickBooks authorization was cancelled.', 'error')
        return _quickbooks_tab_redirect()
    state = request.args.get('state') or ''
    if not state or state != session.get('qbo_state'):
        flash('QuickBooks authorization could not be verified.', 'error')
        return _quickbooks_tab_redirect()
    code = request.args.get('code') or ''
    realm_id = request.args.get('realmId') or ''
    if not code or not realm_id:
        flash('QuickBooks did not return a company.', 'error')
        return _quickbooks_tab_redirect()
    try:
        key = session.get('qbo_connection') or 'us'
        with quickbooks.connection_scope(key if key in {'us', 'ca'} else 'us'):
            quickbooks.exchange_code(code, realm_id)
    except quickbooks.QuickBooksError as exc:
        flash(str(exc), 'error')
        return _quickbooks_tab_redirect()
    session.pop('qbo_state', None)
    session.pop('qbo_connection', None)
    flash('QuickBooks is connected.', 'success')
    return _quickbooks_tab_redirect(key)


@app.route('/api/quickbooks/status', methods=['GET'])
@module_required('quickbooks')
def quickbooks_status():
    import quickbooks
    return jsonify(quickbooks.status_view())


@app.route('/api/quickbooks/disconnect', methods=['POST'])
@module_required('quickbooks')
def quickbooks_disconnect():
    import quickbooks
    data = json_body() or {}
    key = data.get('connection') if data.get('connection') in {'us', 'ca'} else 'us'
    with quickbooks.connection_scope(key):
        quickbooks.disconnect()
    return jsonify(quickbooks.status_view())


@app.route('/api/quickbooks/settings', methods=['PUT'])
@module_required('quickbooks')
def quickbooks_save_settings():
    import quickbooks
    data = json_body() or {}
    key = data.get('connection') if data.get('connection') in {'us', 'ca'} else 'us'
    with quickbooks.connection_scope(key):
        return _quickbooks_save_settings(quickbooks, data)


def _quickbooks_save_settings(quickbooks, data):
    settings = quickbooks.load_settings()
    default_item = clean_text(data.get('default_item') or settings.get('default_item'), 120)
    tax_code = clean_text(data.get('tax_code') or settings.get('tax_code'), 40)
    extra = data.get('extra_items') if isinstance(data.get('extra_items'), dict) else settings.get('extra_items') or {}
    cleaned = {}
    for key, value in extra.items():
        label = clean_text(key, 80)
        item = clean_text(value, 120)
        if label and item:
            cleaned[label] = item
    settings['default_item'] = default_item or 'Insulated Glass Units'
    settings['irregular_item'] = clean_text(
        data.get('irregular_item') or settings.get('irregular_item') or 'Irregular shape surcharge',
        120,
    ) or 'Irregular shape surcharge'
    settings['dwg_item'] = clean_text(
        data.get('dwg_item') or settings.get('dwg_item') or 'DWG drawing creation',
        120,
    ) or 'DWG drawing creation'
    connection = data.get('connection') if data.get('connection') in {'us', 'ca'} else 'us'
    if connection == 'ca':
        from storage import PROVINCE_CODES
        raw_tax = data.get('province_tax') if isinstance(data.get('province_tax'), dict) else settings.get('province_tax') or {}
        province_tax = {}
        allowed_cases = {'hst', 'gst', 'with_pst', 'gst_only', 'with_qst'}
        for code in PROVINCE_CODES:
            value = raw_tax.get(code)
            if isinstance(value, dict):
                cleaned = {}
                for case, item in value.items():
                    if case not in allowed_cases:
                        continue
                    text = clean_text(item, 40)
                    if text:
                        cleaned[case] = text
                if cleaned:
                    province_tax[code] = cleaned
                continue
            text = clean_text(value, 40)
            if text:
                province_tax[code] = text
        settings['province_tax'] = province_tax
        if 'tax_exempt_code' in data:
            settings['tax_exempt_code'] = clean_text(data.get('tax_exempt_code'), 40)
    else:
        settings['tax_code'] = tax_code or 'NON'
        if 'state_tax' in data:
            from storage import US_STATE_CODES
            raw_states = data.get('state_tax') if isinstance(data.get('state_tax'), dict) else {}
            settings['state_tax'] = {
                code: clean_text(raw_states.get(code), 40)
                for code in US_STATE_CODES
                if clean_text(raw_states.get(code), 40)
            }
    settings['extra_items'] = cleaned
    quickbooks.save_settings(settings)
    return jsonify(quickbooks.status_view())


@app.route('/api/quickbooks/gst-number', methods=['POST'])
@module_required('quickbooks')
def change_seller_gst():
    """Change Ora Glass (Canada) Inc's GST/HST number. The general settings save cannot."""
    import quickbooks
    import tax_numbers
    data = json_body() or {}
    user = current_user()
    with quickbooks.connection_scope('ca'):
        settings = quickbooks.load_settings()
        current = settings.get('gst_number') or ''
        stored, error = tax_numbers.validate_change(
            current, data.get('number'), data.get('number_confirm'),
            data.get('reason'), bool(data.get('remove')),
        )
        if error:
            return json_error(error, 400)
        settings['gst_number'] = stored
        quickbooks.save_settings(settings)
    tax_numbers.record_change(
        {'gst_number': tax_numbers.normalize(current)}, tax_numbers.SELLER_GST_ID, 'gst_number',
        stored, user.get('email') or '', data.get('reason'), request.remote_addr or '',
    )
    return jsonify(quickbooks.status_view())


@app.route('/api/quickbooks/tax-codes', methods=['GET'])
@module_required('customers')
def quickbooks_tax_codes():
    import quickbooks
    return jsonify(quickbooks.canada_tax_choices())


@app.route('/api/quickbooks/sync', methods=['POST'])
@module_required('quickbooks')
def quickbooks_sync():
    import quickbooks
    data = json_body() or {}
    key = data.get('connection') if data.get('connection') in {'us', 'ca'} else 'us'
    with quickbooks.connection_scope(key):
        if not quickbooks.connected():
            return json_error('QuickBooks is not connected.', 400)
        try:
            result = quickbooks.poll_cdc()
        except quickbooks.QuickBooksError as exc:
            return json_error(str(exc), 400)
    body = quickbooks.status_view()
    body['result'] = result
    return jsonify(body)


@app.route('/api/quickbooks/import/preview', methods=['POST'])
@module_required('quickbooks')
def quickbooks_import_preview():
    import quickbooks
    data = json_body() or {}
    key = data.get('connection') if data.get('connection') in {'us', 'ca'} else 'us'
    with quickbooks.connection_scope(key):
        if not quickbooks.connected():
            return json_error('QuickBooks is not connected.', 400)
        try:
            rows = quickbooks.preview_import()
        except quickbooks.QuickBooksError as exc:
            return json_error(str(exc), 400)
    return jsonify({'customers': rows, 'connection': key})


@app.route('/api/quickbooks/import/apply', methods=['POST'])
@module_required('quickbooks')
def quickbooks_import_apply():
    import quickbooks
    data = json_body() or {}
    decisions = data.get('decisions') if isinstance(data.get('decisions'), dict) else {}
    key = data.get('connection') if data.get('connection') in {'us', 'ca'} else 'us'
    try:
        with quickbooks.connection_scope(key):
            result = quickbooks.apply_import(decisions)
    except quickbooks.QuickBooksError as exc:
        return json_error(str(exc), 400)
    return jsonify(result)


@app.route('/api/quickbooks/link-customer', methods=['POST'])
@module_required('quickbooks')
def quickbooks_link_customer():
    import quickbooks
    data = json_body() or {}
    key = data.get('connection') if data.get('connection') in {'us', 'ca'} else 'us'
    try:
        with quickbooks.connection_scope(key):
            linked = quickbooks.link_customer(data.get('qbo_id'), data.get('customer_id'))
    except quickbooks.QuickBooksError as exc:
        return json_error(str(exc), 400)
    body = quickbooks.status_view()
    body['result'] = linked
    body['message'] = f"Linked {linked['name']} to {linked['company']}."
    return jsonify(body)


@app.route('/api/quickbooks/unlink-customer', methods=['POST'])
@module_required('quickbooks')
def quickbooks_unlink_customer():
    import quickbooks
    data = json_body() or {}
    key = data.get('connection') if data.get('connection') in {'us', 'ca'} else 'us'
    try:
        with quickbooks.connection_scope(key):
            unlinked = quickbooks.unlink_customer(data.get('customer_id'))
    except quickbooks.QuickBooksError as exc:
        return json_error(str(exc), 400)
    body = quickbooks.status_view()
    body['result'] = unlinked
    body['message'] = f"Unlinked {unlinked['company']} on this card."
    return jsonify(body)


@app.route('/api/quickbooks/import/open-invoices', methods=['POST'])
@module_required('quickbooks')
def quickbooks_import_open_invoices():
    """Copy open QuickBooks invoices into the ERP. This request never writes to QuickBooks."""
    import quickbooks
    data = json_body() or {}
    key = data.get('connection') if data.get('connection') in {'us', 'ca'} else 'us'
    customer_id = clean_text(data.get('customer_id'), 80)
    try:
        with quickbooks.connection_scope(key):
            result = quickbooks.import_open_invoices(customer_id or None)
    except quickbooks.QuickBooksError as exc:
        return json_error(str(exc), 400)
    body = quickbooks.status_view()
    body['result'] = result
    body['message'] = result['message']
    return jsonify(body)


@app.route('/api/financial/import-open-invoices', methods=['POST'])
@admin_required
def financial_import_open_invoices():
    """Import one customer's open QuickBooks invoices from the company they are linked on."""
    import quickbooks
    data = json_body() or {}
    customer_id = clean_text(data.get('customer_id'), 80)
    issuer = clean_text(data.get('issuer'), 8).lower()
    if not customer_id:
        return json_error('Choose a customer.', 400)
    reconcile_duplicate_customers()
    try:
        result = quickbooks.import_open_invoices_for_customer(customer_id, issuer=issuer)
    except quickbooks.QuickBooksError as exc:
        return json_error(str(exc), 400)
    return jsonify(result)


@app.route('/api/quickbooks/import/history', methods=['POST'])
@module_required('quickbooks')
def quickbooks_import_history():
    import quickbooks
    data = json_body() or {}
    key = data.get('connection') if data.get('connection') in {'us', 'ca'} else 'us'
    try:
        with quickbooks.connection_scope(key):
            result = quickbooks.import_linked_history()
    except quickbooks.QuickBooksError as exc:
        return json_error(str(exc), 400)
    body = quickbooks.status_view()
    body['result'] = result
    body['message'] = result['message']
    return jsonify(body)


@app.route('/api/quickbooks/intercompany', methods=['POST'])
@module_required('quickbooks')
def quickbooks_intercompany():
    import quickbooks
    data = json_body() or {}
    action = clean_text(data.get('action') or 'match', 20)
    try:
        if action == 'create':
            qbo_id = quickbooks.create_intercompany_customer()
        elif action == 'save':
            qbo_id = quickbooks.remember_intercompany_customer(data.get('qbo_id'))
        else:
            qbo_id = quickbooks.match_intercompany_customer()
    except quickbooks.QuickBooksError as exc:
        return json_error(str(exc), 400)
    body = quickbooks.status_view()
    body['intercompany_qbo_id'] = qbo_id
    if not qbo_id:
        body['message'] = 'Ora Glass (Canada) Inc is not a customer in the US QuickBooks company yet.'
    return jsonify(body)


@app.route('/quickbooks/webhook', methods=['POST'])
@csrf.exempt
def quickbooks_webhook():
    import quickbooks
    payload = request.get_data() or b''
    signature = request.headers.get('intuit-signature', '')
    if not quickbooks.verify_webhook(payload, signature):
        return json_error('Invalid signature', 401)
    if not quickbooks.any_connected():
        return jsonify({'ok': True})
    try:
        return jsonify(quickbooks.handle_webhook(payload))
    except quickbooks.QuickBooksError as exc:
        quickbooks.log('error', str(exc))
        return json_error(str(exc), 400)


@app.route('/quotes')
@module_required('quotes')
def quotes():
    return render_template('quotes.html', **quote_template_context(current_user()))


@app.route('/api/calculate', methods=['POST'])
@module_required('quotes')
def calculate():
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    user = current_user()
    tiers = load_tiers()
    customers = load_customers()
    tier = tier_for_request(user, clean_text(data.get('tier'), 20), customers, tiers)
    if not tier:
        return json_error('That pricing tier is not available.', 400)
    customer = None
    if user.get('role') == 'customer':
        customer = customers.get(user.get('customer_id') or '')
    else:
        requested = clean_text(data.get('customer_id'), 64)
        customer = customers.get(requested) if requested else None
    price = _sell_price(data, tier, tiers, _price_factor(_percent((customer or {}).get('price_addon_percent'), 1000)))
    minimum_sqf = _effective_minimum(customer)
    # A customer page hides the exchange rate and sends 1. Their CAD price still uses the ERP rate.
    if user.get('role') == 'customer':
        fx_rate = _current_fx()[0]
    else:
        try:
            supplied = float(data.get('fx_rate'))
        except (TypeError, ValueError):
            supplied = 0
        fx_rate = supplied if supplied > 0 else _current_fx()[0]
    body = {'price_sqf': price, 'tier': tier, 'minimum_sqf': minimum_sqf}
    if user.get('role') == 'customer':
        if _required_currency(customer) == 'cad':
            body['price_sqf'] = round(price * fx_rate, 2)
    else:
        body['fx_rate'] = fx_rate
    return jsonify(body)


def _job_lines(value):
    import documents
    if isinstance(value, list):
        raw = value
    else:
        raw = str(value or '').replace('\r\n', '\n').replace('\r', '\n').split('\n')
    return [line for line in (documents.normalize_address_part(part) for part in raw) if line]


def _address_lines(customer):
    """Street, then city and region, then country. Empty pieces and a typed ``,,`` are left out."""
    import documents
    if not customer:
        return []
    lines = documents.address_lines(customer.get('address'))
    city = documents.normalize_address_part(customer.get('city'))
    state = documents.normalize_address_part(
        customer.get('state') or customer.get('province') or customer.get('us_state')
    )
    postal = documents.normalize_address_part(customer.get('zip'))
    place = ', '.join(part for part in (city, state) if part)
    if postal:
        place = f'{place} {postal}'.strip()
    place = documents.normalize_address_part(place)
    if place:
        lines.append(place)
    country = documents.normalize_address_part(customer.get('country'))
    if country and country not in {'United States', 'USA', 'US'}:
        lines.append(country)
    return lines


def _pdf_document(source, kind, user=None):
    """Fields the shared quote and order PDF knows how to print. The add-on is not one of them."""
    import documents
    import pricing_catalog
    customers = load_customers()
    customer_id = (source or {}).get('customer_id') or ''
    customer = customers.get(customer_id)
    if not customer and user and user.get('role') == 'customer':
        customer = customers.get(user.get('customer_id') or '')
    company = (source or {}).get('company') or (customer or {}).get('name') or ''
    quote_by = (source or {}).get('user') or ''
    updated_by = (source or {}).get('updated_by') or ''
    if kind == 'order':
        quote_id = source.get('quote_id')
        quote = None
        if quote_id not in (None, ''):
            quote = next((row for row in load_quotes() if row.get('id') == quote_id), None)
        if quote and quote.get('user'):
            quote_by = quote.get('user')
        elif source.get('approved_by'):
            quote_by = source.get('approved_by')
        log = source.get('changelog') or []
        if log and isinstance(log[-1], dict) and log[-1].get('user'):
            updated_by = log[-1].get('user')
    remarks = strip_copy_history(source.get('notes') or source.get('remarks') or '')
    customer_note = strip_copy_history(source.get('customer_note') or '')
    if customer_note and customer_note not in remarks:
        remarks = (remarks + '\n' + customer_note).strip()
    return {
        'kind': kind,
        'revision': source.get('revision') or 0,
        'id': '' if quote_display_number(source) in (None, '') else quote_display_number(source),
        'date': source.get('date') or source.get('approved_at') or '',
        'project': source.get('project') or '',
        'company': company,
        'sold_to': _address_lines(customer),
        'job_address': _job_lines(source.get('job_address')),
        'currency': source.get('currency') or 'usd',
        'quote_by': quote_by,
        'updated_by': updated_by,
        'po': source.get('po') or source.get('customer_po') or '',
        'payment_terms': (customer or {}).get('payment_terms') or '',
        'remarks': remarks,
        'items': source.get('items') or [],
        'extra_charges': source.get('extra_charges') or [],
        'additional_discount_percent': source.get('additional_discount_percent') or 0,
        'additional_discount_amount': source.get('additional_discount_amount') or 0,
        'tax_label': source.get('tax_label') or '',
        'tax_amount': source.get('tax_amount'),
        'tax_lines': source.get('tax_lines') or [],
        'pst_number': source.get('pst_number') or '',
        'qst_number': source.get('qst_number') or '',
        'seller_gst_number': source.get('seller_gst_number') or '',
        'show_seller_gst': bool(source.get('show_seller_gst')),
        'ship_province': source.get('ship_province') or '',
        'type': source.get('type') or ('size' if kind == 'order' else ''),
        'weight_factor': pricing_catalog.formula_number('glass_lb_per_sqf_mm', 0.512),
        '_builder': documents,
    }


def _pdf_bytes(document):
    import documents
    payload = dict(document)
    payload.pop('_builder', None)
    return documents.build_pdf(payload)


@app.route('/api/export-quote', methods=['POST'])
@module_required('quotes')
def export_quote():
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    user = current_user()
    stored = None
    raw_id = data.get('id')
    if raw_id not in (None, ''):
        try:
            stored = _visible_quote(user, int(raw_id))
        except (TypeError, ValueError):
            stored = None
    if stored:
        document = _pdf_document(_with_quote_tax(stored), 'quote', user)
    else:
        items = data.get('items', [])
        if not isinstance(items, list):
            return json_error('Items must be a list', 400)
        items = expand_irregular_lines(items, load_pricing_settings()['irregular_shape_surcharge'])
        tax_label = clean_text(data.get('tax_label'), 200)
        if not tax_label and user and user.get('role') == 'customer':
            owner = load_customers().get(user.get('customer_id') or '')
            tax_label = _canada_tax_fields(owner, data.get('ship_province')).get('tax_label') or ''
        customer_id = ''
        if user and user.get('role') == 'customer':
            customer_id = user.get('customer_id') or ''
        else:
            customer_id = clean_text(data.get('customer_id'), 64)
        customer = load_customers().get(customer_id or '')
        document = _pdf_document(_with_quote_tax({
            'id': '',
            'date': data.get('date') or date.today().isoformat(),
            'project': clean_text(data.get('project'), 200),
            'job_address': clean_text(data.get('job_address'), 500),
            'company': (customer or {}).get('name') or clean_text(data.get('company'), 200),
            'customer_id': customer_id,
            'currency': data.get('currency') or 'usd',
            'user': user.get('email') if user else '',
            'notes': strip_copy_history(clean_text(data.get('remarks') or data.get('notes'), 2000)),
            'items': items,
            'extra_charges': data.get('extra_charges') or [],
            'additional_discount_percent': data.get('additional_discount_percent') or 0,
            'additional_discount_amount': data.get('additional_discount_amount') or 0,
            'tax_label': tax_label,
            'ship_province': data.get('ship_province') or '',
            'type': data.get('type') or '',
            'po': clean_text(data.get('po'), 80),
        }), 'quote', user)
    buffer = BytesIO(_pdf_bytes(document))
    return send_file(buffer, mimetype='application/pdf', as_attachment=True, download_name='ORA_Quote.pdf')


@app.route('/shipments')
@module_required('shipments')
def shipments_page():
    return render_template('shipments.html')


@app.route('/shipments/broker')
@module_required('shipments')
def broker_invoice_page():
    return render_template('broker_invoice.html')


@app.route('/api/shipments/broker/trucks', methods=['GET'])
@module_required('shipments')
def broker_trucks():
    import broker_invoice
    return jsonify(broker_invoice.truck_choices(load_orders()))


@app.route('/api/shipments/broker', methods=['POST'])
@module_required('shipments')
def create_broker_invoice():
    user = current_user()
    data = json_body() or {}
    if not data.get('confirm_qbo'):
        return json_error('Confirm the combined intercompany invoice before it is issued.', 400)
    import broker_invoice
    orders = load_orders()
    draft, error = broker_invoice.build_broker_invoice(orders, load_customers(), data, user)
    if error:
        return json_error(error, 400)
    books_id = _canada_books_customer()
    books = load_customers().get(books_id) or {}
    invoice_day = datetime.now(ZoneInfo('America/Los_Angeles')).date()
    days = payment_term_days(books)
    items = []
    for line in draft.get('lines') or []:
        amount = money(line.get('amount'))
        items.append({
            'name': line.get('item_name') or '',
            'description': line.get('description') or '',
            'pcs': 1,
            'qty': 1,
            'unit_price': amount,
            'price_pc': amount,
            'total': amount,
            'item_type': line.get('item_type') or 'igu',
            'kind': 'service' if line.get('item_type') == 'service' else '',
            'qbo_item_name': line.get('item_name') or '',
        })
    document = {
        'customer_id': books_id,
        'company': 'Ora Glass (Canada) Inc',
        'project': 'Combined intercompany',
        'currency': 'usd',
        'items': items,
        'discount': {'type': 'percent', 'value': 0},
        'discount_amount': 0,
        'extra_charges': [],
        'igu_subtotal': draft.get('total'),
        'igu_total': draft.get('total'),
        'extras_total': 0,
        'total': draft.get('total'),
        'balance': draft.get('total'),
        'invoice_date': invoice_day.isoformat(),
        'due_date': (invoice_day + timedelta(days=days)).isoformat(),
        'payment_terms': books.get('payment_terms') or 'Net 30',
        'payment_terms_days': days,
        'status': 'unpaid',
        'issuer': 'us',
        'kind': 'intercompany',
        'combined_intercompany': True,
        'source_order_ids': draft.get('source_order_ids') or [],
        'summary_lines': draft.get('lines') or [],
        'detail_orders': draft.get('detail_orders') or [],
        'customer_note': draft.get('customer_note') or '',
        'shipment_notes': draft.get('customer_note') or '',
        'reason': draft.get('customer_note') or '',
        'truck_plate': draft.get('truck_plate') or '',
        'shipment_date': draft.get('date') or '',
        'created_at': draft.get('created_at'),
        'created_by': user.get('email') or '',
    }
    stored = _finish_invoice(append_invoice(document), user)
    chosen = set(draft.get('source_order_ids') or [])
    origins = data.get('origins') or {}
    for order in orders:
        if order.get('id') not in chosen:
            continue
        order['combined_intercompany_invoice_id'] = stored['id']
        order['combined_intercompany_invoice_number'] = stored['number']
        origin = str(origins.get(str(order.get('id'))) or origins.get(order.get('id')) or order.get('origin') or 'usa').lower()
        order['origin'] = 'cusma' if origin == 'cusma' else 'usa'
    save_orders(orders)
    _qbo('push_document_id', stored['id'])
    fresh = next((row for row in load_invoices() if row.get('id') == stored['id']), stored)
    payload = _present_invoice(fresh, load_payments())
    payload['pdf_url'] = f"/api/invoices/{stored['id']}/pdf"
    payload['qbo_error'] = fresh.get('qbo_error') or ''
    payload['qbo_id'] = fresh.get('qbo_id') or ''
    payload['lines'] = draft.get('lines') or []
    payload['customer_note'] = draft.get('customer_note') or ''
    payload['detail_orders'] = draft.get('detail_orders') or []
    return jsonify(payload)


def _rack_user_ok(user, scan=False):
    if not user or user.get('role') == 'shop':
        return False
    if user.get('role') == 'driver':
        return bool(scan)
    if scan:
        return user_has_module(user, 'racks')
    if user.get('role') == 'customer':
        return True
    return user_has_module(user, 'racks')


@app.route('/racks')
@login_required
def racks_page():
    user = current_user()
    if not _rack_user_ok(user):
        return forbidden()
    import racks as rack_book
    report = rack_book.weekly_report_view() if user.get('role') == 'admin' else None
    return render_template(
        'racks.html', staff=user_has_module(user, 'racks'), admin=user.get('role') == 'admin',
        report=report, customer_overdue=_customer_overdue_panel(user),
        open_damage_reports=rack_book.open_damage_count() if user_has_module(user, 'racks') else 0,
    )


@app.route('/racks/damage')
@login_required
def damage_reports_page():
    user = current_user()
    if not user_has_module(user, 'racks'):
        return forbidden()
    import racks as rack_book
    status = clean_text(request.args.get('status'), 20)
    customer_id = clean_text(request.args.get('customer_id'), 80)
    rack = clean_text(request.args.get('rack'), 40)
    start = clean_text(request.args.get('from'), 10)
    end = clean_text(request.args.get('to'), 10)
    rows = rack_book.filter_damage_reports(
        rack_book.load_damage_reports(),
        status=status, customer_id=customer_id, rack=rack, start=start, end=end,
    )
    customers = [
        {'id': key, 'name': customer.get('name') or key}
        for key, customer in load_customers().items()
        if isinstance(customer, dict) and not customer.get('books_entity')
    ]
    customers.sort(key=lambda row: row['name'].lower())
    return render_template(
        'damage_reports.html',
        reports=rows,
        customers=customers,
        filters={'status': status, 'customer_id': customer_id, 'rack': rack, 'from': start, 'to': end},
        open_damage_reports=rack_book.open_damage_count(),
        can_invoice=can_issue_invoices(user),
        statuses=[
            {'id': 'open', 'label': 'To be repaired'},
            {'id': 'repaired', 'label': 'Repaired, no cost'},
            {'id': 'charged', 'label': 'Charge customer'},
        ],
    )


@app.route('/racks/<rack_number>')
@login_required
def rack_detail(rack_number):
    user = current_user()
    if user.get('role') in {'driver', 'customer', 'shop'} or not user_has_module(user, 'racks'):
        return forbidden()
    import racks as rack_book
    _refresh_racks(user)
    number = str(rack_number or '').strip()
    row = rack_book.load_rows().get(number)
    if not isinstance(row, dict):
        return json_error('That rack was not found.', 404) if request.accept_mimetypes.best == 'application/json' else (
            render_template('rack_detail.html', rack=None, missing=number), 404
        )
    company = load_customers().get(row.get('customer_id') or '') or {}
    shown = rack_book.present(row, alert_after=rack_book.alert_days(company))
    shown['number'] = number
    return render_template(
        'rack_detail.html', rack=shown, missing='', admin=user.get('role') == 'admin',
    )


@app.route('/racks/scan')
@login_required
def rack_scan():
    user = current_user()
    if not _rack_user_ok(user, scan=True):
        return forbidden()
    return render_template('rack_scan.html', driver=user.get('role') == 'driver')


@app.route('/api/racks', methods=['GET'])
@login_required
def rack_list():
    user = current_user()
    if not _rack_user_ok(user):
        return json_error('Access denied', 403)
    import racks as rack_book
    _refresh_racks(user)
    rows = rack_book.visible_rows(
        rack_book.load_rows(), user,
        status=clean_text(request.args.get('status'), 40),
        customer_id=clean_text(request.args.get('customer_id'), 80),
        number=clean_text(request.args.get('number'), 40),
    )
    return jsonify(rows)


@app.route('/api/racks/sites', methods=['GET'])
@login_required
def rack_sites():
    user = current_user()
    if user.get('role') == 'driver' or not _rack_user_ok(user, scan=True):
        return json_error('Access denied', 403)
    rows = [
        {'id': customer_id, 'name': customer.get('name') or customer_id}
        for customer_id, customer in load_customers().items()
        if not customer.get('books_entity') and customer.get('status') != 'inactive'
    ]
    rows.sort(key=lambda row: row['name'].lower())
    return jsonify(rows)


@app.route('/api/racks/check', methods=['POST'])
@login_required
def rack_check():
    user = current_user()
    if not _rack_user_ok(user, scan=True):
        return json_error('Access denied', 403)
    data = json_body() or {}
    import racks as rack_book
    customer_id = '' if user.get('role') == 'driver' else clean_text(data.get('customer_id'), 80)
    verdict = rack_book.check_scan(
        rack_book.load_rows(), data.get('text'), customer_id, data.get('already') or [],
    )
    if verdict.get('rack'):
        recorded = rack_book.record_scan(verdict.get('rack'), user, data.get('scan_method'))
        if recorded == 'pickup':
            verdict['result'] = 'ok'
            verdict['message'] = 'Picked up onto the truck.'
        elif recorded == 'delivery':
            verdict['result'] = 'ok'
            verdict['message'] = 'Delivered to ' + (verdict.get('customer_name') or 'the customer') + '.'
    return jsonify(verdict)


def _pickup_field(data, key):
    value = data.get(key)
    if isinstance(value, (list, dict)):
        return value
    text = str(value or '').strip()
    if not text:
        return [] if key != 'notes' and key != 'methods' else {}
    if text[:1] in '[{':
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, (list, dict)):
            return parsed
    if key in {'notes', 'methods'}:
        return {}
    return [part.strip() for part in text.split(',') if part.strip()]


def _discard_damage_photos(pending):
    import racks as rack_book
    for number, photo_id in pending:
        rack_book.discard_damage_photo(number, photo_id)


@app.route('/api/racks/pickup', methods=['POST'])
@login_required
def rack_pickup():
    user = current_user()
    if not _rack_user_ok(user, scan=True):
        return json_error('Access denied', 403)
    data = (json_body() or {}) if request.is_json else request.form
    if user.get('role') == 'driver':
        customer_id = ''
        customer_name = ''
    else:
        customer_id = clean_text(data.get('customer_id'), 80)
        customer = load_customers().get(customer_id) if customer_id else None
        if not customer:
            return json_error('Choose the customer.', 400)
        customer_name = customer.get('name') or ''
    import racks as rack_book
    racks = _pickup_field(data, 'racks')
    methods = _pickup_field(data, 'methods')
    notes = _pickup_field(data, 'notes')
    if not isinstance(notes, dict):
        notes = {}
    if not isinstance(methods, dict):
        methods = {}
    damage = {}
    pending = []
    for raw_number in _pickup_field(data, 'damaged') or []:
        number = rack_book.rack_number_from_scan(raw_number)
        if not number or number in damage:
            continue
        uploads = request.files.getlist('photos-' + number) if request.files else []
        if len(uploads) > rack_book.MAX_DAMAGE_PHOTOS:
            _discard_damage_photos(pending)
            return json_error('Each rack can have up to 8 damage photos.', 400)
        photos = []
        for upload in uploads:
            raw = upload.read()
            if not raw:
                continue
            saved = rack_book.store_damage_photo(number, raw)
            if not saved:
                _discard_damage_photos(pending)
                return json_error('Add a photo the phone can read. Use an image.', 400)
            pending.append((number, saved['id']))
            photos.append(saved)
        damage[number] = {'note': clean_text(notes.get(number), 240), 'photos': photos}
    result = rack_book.confirm_pickup(
        racks, customer_id, customer_name,
        clean_text(data.get('truck_plate'), 40), user,
        methods=methods, damage=damage,
    )
    moved = set(result.get('moved') or [])
    for number, photo_id in pending:
        if number not in moved:
            rack_book.discard_damage_photo(number, photo_id)
    if not result['moved'] and not result.get('already'):
        return json_error('None of those racks are at this customer.', 400)
    if not result['moved'] and result.get('skipped'):
        return json_error('None of those racks are at this customer.', 400)
    return jsonify(result)


@app.route('/api/racks/<rack_number>/clear-damage', methods=['POST'])
@login_required
def clear_rack_damage(rack_number):
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can clear the damaged flag.', 403)
    import racks as rack_book
    row = rack_book.clear_damage(rack_number, user)
    if not row:
        return json_error('That rack is not marked damaged.', 400)
    return jsonify(rack_book.present(row))


def _repair_invoice(customer, user, amount, description, order_id=None, shipment_number=''):
    """A one-line service invoice on the customer's account, in that company's currency."""
    import customer_accounts
    customer_accounts.ensure_accounts(customer)
    issuer = customer_accounts.home_entity(customer)
    selling, account_error = customer_accounts.require_account(customer, issuer)
    if account_error or not selling:
        issuer = 'us'
        currency = 'usd'
    else:
        currency = selling.get('currency') or ('cad' if issuer == 'ca' else 'usd')
    if currency not in CURRENCIES:
        currency = 'cad' if issuer == 'ca' else 'usd'
    total = money(amount)
    line = {
        'description': description,
        'name': description,
        'qty': 1,
        'pcs': 1,
        'unit_price': total,
        'price_pc': total,
        'total': total,
        'kind': 'service',
        'item_type': 'service',
    }
    today = datetime.now(ZoneInfo('America/Los_Angeles')).date()
    days = payment_term_days(customer)
    document = {
        'doc_type': 'invoice',
        'source': 'repair',
        'order_id': order_id,
        'quote_id': None,
        'customer_id': customer.get('id'),
        'company': customer.get('name') or '',
        'project': 'Rack repair',
        'shipment_number': shipment_number or '',
        'currency': currency,
        'lines': [line],
        'items': [line],
        'discount': {'type': 'percent', 'value': 0},
        'discount_amount': 0,
        'extra_charges': [],
        'igu_subtotal': 0,
        'igu_total': 0,
        'extras_total': 0,
        'service_total': total,
        'subtotal': total,
        'pretax_total': total,
        'tax_free': issuer != 'ca',
        'total': total,
        'invoice_date': today.isoformat(),
        'due_date': (today + timedelta(days=days)).isoformat(),
        'payment_terms': customer.get('payment_terms') or 'Net 30',
        'payment_terms_days': days,
        'status': 'unpaid',
        'balance': total,
        'voided': False,
        'created_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'created_by': user.get('email') or user.get('phone') or '',
        'issuer': issuer,
        'kind': 'customer',
    }
    if issuer == 'ca':
        _apply_canada_tax(document, customer, customer.get('province'))
    else:
        document.update(_tax_number_snapshot(customer))
    document['audit'] = [_audit(user, 'created', 'repair invoice')]
    stored = append_invoice(document)
    _qbo('push_document', stored)
    return stored


@app.route('/api/racks/damage-reports', methods=['GET'])
@login_required
def damage_report_list():
    user = current_user()
    if not user_has_module(user, 'racks'):
        return json_error('Access denied', 403)
    import racks as rack_book
    rows = rack_book.filter_damage_reports(
        rack_book.load_damage_reports(),
        status=clean_text(request.args.get('status'), 20),
        customer_id=clean_text(request.args.get('customer_id'), 80),
        rack=clean_text(request.args.get('rack'), 40),
        start=clean_text(request.args.get('from'), 10),
        end=clean_text(request.args.get('to'), 10),
    )
    return jsonify(rows)


@app.route('/api/racks/damage-reports/<int:report_id>/repaired', methods=['POST'])
@login_required
def damage_report_repaired(report_id):
    user = current_user()
    if not user_has_module(user, 'racks'):
        return json_error('Access denied', 403)
    import racks as rack_book
    saved, error = rack_book.close_damage_report(report_id, user, rack_book.REPORT_REPAIRED)
    if error:
        return json_error(error, 400)
    return jsonify(saved)


@app.route('/api/racks/damage-reports/<int:report_id>/charge', methods=['POST'])
@login_required
def damage_report_charge(report_id):
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to issue invoices.', 403)
    data = json_body() or {}
    description = clean_text(data.get('description'), 200)
    if not description:
        return json_error('Enter a description.', 400)
    try:
        amount = money(data.get('amount'))
    except (TypeError, ValueError):
        return json_error('Enter an amount.', 400)
    if amount <= 0:
        return json_error('The amount must be greater than zero.', 400)
    import racks as rack_book
    report = rack_book.damage_report(report_id)
    if not report:
        return json_error('That report was not found.', 400)
    if report.get('status') != rack_book.REPORT_OPEN:
        return json_error('That report is already closed.', 400)
    customer = load_customers().get(report.get('customer_id') or '')
    if not customer:
        return json_error('That customer was not found.', 400)
    customer = dict(customer)
    customer['id'] = report.get('customer_id')
    invoice = _repair_invoice(
        customer, user, amount, description,
        order_id=report.get('order_id'),
        shipment_number=report.get('shipment_number') or '',
    )
    saved, error = rack_book.close_damage_report(
        report_id, user, rack_book.REPORT_CHARGED,
        invoice_id=invoice.get('id'), invoice_number=invoice.get('number') or '',
    )
    if error:
        return json_error(error, 400)
    saved['invoice_id'] = invoice.get('id')
    saved['invoice_number'] = invoice.get('number') or ''
    return jsonify(saved)


@app.route('/api/racks/<rack_number>/photos/<photo_id>', methods=['GET'])
@login_required
def rack_damage_photo(rack_number, photo_id):
    user = current_user()
    if not user_has_module(user, 'racks') or user.get('role') == 'driver':
        return json_error('Access denied', 403)
    import racks as rack_book
    number = rack_book.rack_number_from_scan(rack_number)
    row = rack_book.load_rows().get(number) if number else None
    known = set()
    if isinstance(row, dict):
        for item in row.get('history') or []:
            if not isinstance(item, dict):
                continue
            for photo in item.get('photos') or []:
                if isinstance(photo, dict) and photo.get('id'):
                    known.add(str(photo.get('id')))
        for photo in row.get('damage_photos') or []:
            if isinstance(photo, dict) and photo.get('id'):
                known.add(str(photo.get('id')))
    if str(photo_id) not in known:
        return json_error('That photo was not found.', 404)
    path = rack_book.damage_photo_path(number, photo_id)
    if not path or not os.path.isfile(path):
        return json_error('That photo was not found.', 404)
    return send_file(path, mimetype='image/jpeg')


@app.route('/api/racks/<rack_number>/return', methods=['POST'])
@login_required
def mark_rack_returned(rack_number):
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can mark a rack returned.', 403)
    import racks as rack_book
    row = rack_book.mark_returned(rack_number, user)
    if not row:
        return json_error('That rack is not in a customer inventory.', 400)
    return jsonify(rack_book.present(row))


@app.route('/api/racks/labels.pdf', methods=['GET'])
@login_required
def rack_labels():
    user = current_user()
    if not user_has_module(user, 'racks'):
        return json_error('Access denied', 403)
    import racks as rack_book
    rows = rack_book.visible_rows(
        rack_book.load_rows(), user,
        status=clean_text(request.args.get('status'), 40),
        customer_id=clean_text(request.args.get('customer_id'), 80),
        number=clean_text(request.args.get('number'), 40),
    )
    payload = rack_book.labels_pdf(rows)
    return send_file(BytesIO(payload), mimetype='application/pdf', as_attachment=True, download_name='rack-labels.pdf')


def _refresh_racks(user):
    """List and detail rebuild rack state the same way before either page reads it."""
    import racks as rack_book
    orders = load_orders()
    rack_book.backfill_driver_scans()
    rack_book.backfill_from_orders(orders, user)
    for order in orders:
        if isinstance(order, dict) and str(order.get('status') or '').lower() == 'delivered':
            rack_book.deliver_order(order, user)


def _open_shipment_rows(user):
    rows = []
    for order in orders_visible_to(user, load_orders()):
        if not isinstance(order, dict):
            continue
        try:
            row = _one_open_shipment(order)
        except Exception:
            logger.exception('Skipped order %s on the open shipments list', order.get('id'))
            continue
        if row:
            row.update(_qb_order_view(order, user))
            rows.append(row)
    rows.sort(key=lambda row: row.get('id') or 0)
    return rows


def _one_open_shipment(order):
    has_packing = bool(order.get('packing_lists'))
    if not has_packing and order_status(order) not in {'sent', 'made', 'delivered'} and not order.get('shipments'):
        return None
    progress = shipments.shipment_progress(order)
    lines = shipments.open_order_lines(order)
    if not lines:
        return None
    ready = sum(int(line.get('ready_to_ship') or 0) for line in lines)
    return {
        'id': order.get('id'),
        'company': order.get('company') or '',
        'project': order.get('project') or '',
        'status': order_status(order),
        'shipping_label': progress['label'],
        'remaining_pcs': progress['remaining_pcs'],
        'remaining_sqf': progress['remaining_sqf'],
        'remaining_value': progress['remaining_value'],
        'ready_to_ship': ready,
        'currency': order.get('currency') or 'usd',
        'lines': lines,
    }


@app.route('/api/shipments/open', methods=['GET'])
@module_required('shipments')
def open_shipments():
    return jsonify(_open_shipment_rows(current_user()))


@app.route('/api/shipments/open.xlsx', methods=['GET'])
@module_required('shipments')
def export_open_shipments_excel():
    payload = shipments.backorder_workbook(_open_shipment_rows(current_user()))
    return send_file(
        BytesIO(payload),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='backorders.xlsx',
    )


@app.route('/api/shipments/open.pdf', methods=['GET'])
@module_required('shipments')
def export_open_shipments_pdf():
    payload = shipments.backorder_pdf(_open_shipment_rows(current_user()))
    return send_file(BytesIO(payload), mimetype='application/pdf', as_attachment=True, download_name='backorders.pdf')


@app.route('/orders')
@module_required('orders')
def orders():
    user = current_user()
    glass, spacers, _sealants = _live_materials()
    return render_template(
        'orders.html',
        note=scope_note(),
        prices_visible=_order_prices_visible(user),
        staff_view=staff_can_order(user),
        can_edit=can_edit_orders(user),
        can_job_address=can_edit_job_address(user),
        can_decide=can_place_production_orders(user),
        show_fx_rate=user.get('role') != 'customer',
        can_status=can_update_order_status(user),
        can_remake=_can_create_remake(user),
        can_issue=can_issue_invoices(user),
        is_admin=user.get('role') == 'admin',
        glass_names=[item.get('name') for item in glass],
        spacer_names=[item.get('name') for item in spacers],
        irregular_rate=load_pricing_settings()['irregular_shape_surcharge'],
        stale_packed_count=len(_stale_packed_rows(user)) if staff_can_order(user) else 0,
        stale_packed_days=_stale_packed_days(),
    )


@app.route('/api/orders/stale-packed', methods=['GET'])
@module_required('orders')
def stale_packed_list():
    user = current_user()
    if not staff_can_order(user):
        return json_error('Access denied', 403)
    return jsonify({
        'days': _stale_packed_days(),
        'orders': _stale_packed_rows(user),
        'check': __import__('packed_reminders').check_view(),
    })


@app.route('/api/orders/<int:order_id>/stale-packed/dismiss', methods=['POST'])
@module_required('orders')
def dismiss_stale_packed(order_id):
    user = current_user()
    if not staff_can_order(user):
        return json_error('Access denied', 403)
    data = json_body() or {}
    import packed_reminders

    def mutator(order):
        updated, error = packed_reminders.dismiss(dict(order), user, data.get('reason'))
        if error:
            return None, error
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    return jsonify({'id': saved.get('id'), 'dismissed': True})


@app.route('/api/settings/stale-packed-days', methods=['POST'])
@admin_required
def save_stale_packed_days():
    """Save the packed-reminder threshold. The dashboard form posts here.

    The number is stored in order_reminder_settings.json on DATA_DIR, the same
    disk Render mounts at /data. A redeploy does not wipe that file. The
    dashboard count and the daily check both read it back through threshold_days.
    """
    import packed_reminders
    if request.is_json:
        raw = (json_body() or {}).get('days')
    else:
        raw = request.form.get('days')
    saved, error = packed_reminders.save_threshold(raw)
    if request.is_json:
        if error:
            return json_error(error, 400)
        return jsonify({'days': saved, 'message': 'Saved'})
    if error:
        flash(error, 'error')
    else:
        flash('Saved', 'success')
    return redirect(url_for('dashboard'))


@app.route('/orders/<int:order_id>')
@module_required('orders')
def order_detail(order_id):
    user = current_user()
    order = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not order:
        flash('Order not found.', 'error')
        return redirect(url_for('orders'))
    glass, spacers, _sealants = _live_materials()
    return render_template(
        'orders.html',
        note=scope_note(),
        prices_visible=_order_prices_visible(user),
        staff_view=staff_can_order(user),
        can_edit=can_edit_orders(user),
        can_job_address=can_edit_job_address(user, order),
        can_decide=can_place_production_orders(user),
        show_fx_rate=user.get('role') != 'customer',
        can_status=can_update_order_status(user),
        can_remake=_can_create_remake(user),
        can_issue=can_issue_invoices(user),
        is_admin=user.get('role') == 'admin',
        glass_names=[item.get('name') for item in glass],
        spacer_names=[item.get('name') for item in spacers],
        irregular_rate=load_pricing_settings()['irregular_shape_surcharge'],
        focus_id=order_id,
    )


@app.route('/customers')
@module_required('customers')
def customers_page():
    user = current_user()
    return render_template(
        'customers.html',
        can_manage=user.get('role') == 'admin',
        tiers=ordered_tiers(),
    )


def _can_change_tax_number(user, customer_id):
    if not user:
        return False
    if user.get('role') == 'admin' or user.get('role') in LEGACY_STAFF_ROLES:
        return True
    return user.get('role') == 'customer' and user.get('customer_id') == customer_id


def _apply_tax_number_change(customer_id, field, new_value, confirm, reason, remove, user):
    import tax_numbers
    if field not in tax_numbers.FIELDS:
        return 'Choose PST or QST.'
    customers = load_customers()
    customer = customers.get(customer_id)
    if not customer:
        return 'Unknown customer.'
    stored, error = tax_numbers.validate_change(
        customer.get(field), new_value, confirm, reason, remove=remove,
    )
    if error:
        return error
    tax_numbers.record_change(
        customer, customer_id, field, stored, user.get('email') or '',
        reason, request.remote_addr or '',
    )
    customers[customer_id] = customer
    save_customers(customers)
    return None


def _canada_tax_page(customer_id, user):
    import quickbooks
    customer = load_customers().get(customer_id)
    if not customer:
        return json_error('Unknown customer.', 404) if wants_json() else redirect(url_for('customers_page'))
    province = str(customer.get('province') or '').upper()
    kind = 'qst' if province == 'QC' else 'pst'
    can_edit = _can_change_tax_number(user, customer_id)
    staff_view = user.get('role') != 'customer'
    import tax_numbers
    field = 'qst_number' if kind == 'qst' else 'pst_number'
    if request.method == 'POST' and can_edit:
        error = _apply_tax_number_change(
            customer_id, field,
            request.form.get('number'), request.form.get('number_confirm'),
            request.form.get('reason'), bool(request.form.get('remove')), user,
        )
        if error:
            flash(error, 'error')
        else:
            flash('Tax number saved.', 'success')
        customer = load_customers().get(customer_id) or customer
    import racks as rack_book
    return render_template(
        'company_tax.html',
        customer_id=customer_id,
        company=customer.get('name') or customer_id,
        province=province,
        kind=kind,
        field_label=tax_numbers.FIELDS[field],
        current_number=tax_numbers.saved_number(customer.get(field)),
        can_edit=can_edit,
        staff_view=staff_view,
        history=tax_numbers.history_for(customer_id) if staff_view else [],
        changelog=(customer.get('changelog') or []) if staff_view else [],
        canadian=quickbooks.is_canadian(customer),
        rack_count=rack_book.held_count(customer_id),
    )


def _resale_page(customer_id):
    import resale
    import quickbooks
    user = current_user()
    if not _can_view_resale(user, customer_id):
        return forbidden()
    customer = load_customers().get(customer_id)
    if not customer:
        return json_error('Unknown customer.', 404) if wants_json() else redirect(url_for('customers_page'))
    if quickbooks.is_canadian(customer):
        return _canada_tax_page(customer_id, user)
    from storage import US_STATES
    import racks as rack_book
    return render_template(
        'resale.html',
        customer_id=customer_id,
        company=customer.get('name') or customer_id,
        certificates=[resale.public_certificate(row) for row in customer.get('resale_certificates') or []],
        can_review=_can_review_resale(user),
        states=US_STATES,
        warning=(resale.warnings_for({customer_id: customer}) or [{}])[0].get('text', ''),
        rack_count=rack_book.held_count(customer_id),
    )


@app.route('/company', methods=['GET', 'POST'])
@login_required
def company_page():
    user = current_user()
    if user.get('role') != 'customer' or not user.get('customer_id'):
        return forbidden()
    return _resale_page(user.get('customer_id'))


@app.route('/customers/<cid>/resale', methods=['GET', 'POST'])
@login_required
def customer_resale_page(cid):
    if not _can_review_resale(current_user()):
        return forbidden()
    return _resale_page(cid)


@app.route('/api/customers/<cid>/resale', methods=['GET'])
@login_required
def customer_resale_list(cid):
    import resale
    import quickbooks
    user = current_user()
    if not _can_view_resale(user, cid):
        return json_error('Access denied', 403)
    customer = load_customers().get(cid)
    if customer and quickbooks.is_canadian(customer):
        return json_error('A Canadian company uses a PST or QST number, not a US resale certificate.', 400)
    if not customer:
        return json_error('Unknown customer.', 404)
    return jsonify([resale.public_certificate(row) for row in customer.get('resale_certificates') or []])


@app.route('/api/customers/<cid>/resale', methods=['POST'])
@login_required
def customer_resale_upload(cid):
    import resale
    import quickbooks
    user = current_user()
    customer = load_customers().get(cid)
    if customer and quickbooks.is_canadian(customer):
        return json_error('A Canadian company uses a PST or QST number, not a US resale certificate.', 400)
    if user.get('role') == 'customer':
        if user.get('customer_id') != cid:
            return json_error('Access denied', 403)
        verified = False
    elif _can_review_resale(user):
        verified = str(request.form.get('verified') or '').lower() in {'1', 'true', 'on', 'yes'}
    else:
        return json_error('Access denied', 403)
    upload = request.files.get('file')
    if not upload or not upload.filename:
        return json_error('Choose a certificate file.', 400)
    payload = upload.read(9 * 1024 * 1024)
    try:
        record = resale.add_certificate(
            cid,
            upload.filename,
            payload,
            clean_text(request.form.get('number'), 80),
            clean_text(request.form.get('state'), 8),
            clean_text(request.form.get('expires'), 10),
            user.get('email') or '',
            verified=verified,
        )
    except resale.ResaleError as exc:
        return json_error(str(exc), 400)
    return jsonify(resale.public_certificate(record))


@app.route('/api/customers/<cid>/resale/<certificate_id>', methods=['POST'])
@login_required
def customer_resale_review(cid, certificate_id):
    import resale
    import quickbooks
    user = current_user()
    if not _can_review_resale(user):
        return json_error('Access denied', 403)
    customer = load_customers().get(cid)
    if customer and quickbooks.is_canadian(customer):
        return json_error('A Canadian company uses a PST or QST number, not a US resale certificate.', 400)
    data = json_body() or {}
    try:
        record = resale.review_certificate(
            cid,
            certificate_id,
            clean_text(data.get('status'), 20),
            user.get('email') or '',
            clean_text(data.get('note'), 300),
        )
    except resale.ResaleError as exc:
        return json_error(str(exc), 400)
    return jsonify(resale.public_certificate(record))


@app.route('/api/customers/<cid>/resale/<certificate_id>/file', methods=['GET'])
@login_required
def customer_resale_file(cid, certificate_id):
    import resale
    user = current_user()
    if not _can_view_resale(user, cid):
        return json_error('Access denied', 403)
    import quickbooks
    customer = load_customers().get(cid) or {}
    if quickbooks.is_canadian(customer):
        return json_error('A Canadian company uses a PST or QST number, not a US resale certificate.', 400)
    found = next((row for row in customer.get('resale_certificates') or [] if row.get('id') == certificate_id), None)
    if not found:
        return json_error('Unknown certificate.', 404)
    path = resale.certificate_path(cid, found.get('stored'))
    if not path:
        return json_error('The file is missing.', 404)
    return send_file(path, mimetype=found.get('content_type') or 'application/octet-stream', as_attachment=True, download_name=found.get('filename') or 'certificate')


@app.route('/inventory')
@module_required('inventory')
def inventory():
    return render_template('module.html', module='Inventory', note='')


def _form_rows(fields):
    columns = {field: request.form.getlist(field) for field in fields}
    count = max((len(values) for values in columns.values()), default=0)
    rows = []
    for index in range(count):
        rows.append({field: (values[index] if index < len(values) else '') for field, values in columns.items()})
    return rows


def _flag(value):
    return str(value or '').strip().lower() in {'yes', '1', 'true', 'on'}


def _save_currency_action(user):
    import currency_rules
    import pricing_catalog
    action = clean_text(request.form.get('action'), 20)
    try:
        if action == 'countries':
            before = currency_rules.load_currency_settings()['countries']
            currency_rules.save_country_map({
                'Canada': request.form.get('canada'),
                'United States': request.form.get('united_states'),
            })
            after = currency_rules.load_currency_settings()['countries']
            for name in ('Canada', 'United States'):
                pricing_catalog.record_change('currency', name, 'currency', before.get(name), after.get(name), user.get('email'))
            flash('Country currencies saved.', 'success')
        elif action == 'rate':
            old_rate, _effective = currency_rules.rate_on(date.today())
            currency_rules.record_rate(
                request.form.get('rate'),
                request.form.get('effective') or date.today().isoformat(),
                user.get('email'),
            )
            new_rate, _effective = currency_rules.rate_on(request.form.get('effective') or date.today().isoformat())
            pricing_catalog.record_change('currency', 'ERP exchange rate', 'rate', old_rate, new_rate, user.get('email'))
            flash('ERP exchange rate saved.', 'success')
        else:
            flash('Unknown currency action.', 'error')
    except ValueError as exc:
        flash(str(exc), 'error')


@app.route('/pricing', methods=['GET', 'POST'])
@module_required('pricing')
def pricing_admin():
    import currency_rules
    import pricing_catalog
    user = current_user()
    if user.get('role') != 'admin':
        flash('Only an administrator can change pricing.', 'error')
        return redirect(url_for('dashboard'))
    tab = clean_text(request.values.get('tab') or 'markups', 20)
    if tab not in pricing_catalog.TAB_IDS:
        tab = 'markups'
    if request.method == 'POST':
        action = clean_text(request.form.get('action') or 'markups', 40)
        if action in {'countries', 'rate'}:
            _save_currency_action(user)
            return redirect(url_for('pricing_admin', tab='currency'))
        if action == 'markups':
            _save_markups(user)
            return redirect(url_for('pricing_admin', tab='markups'))
        if action == 'glass':
            rows = _material_posts(('id', 'name', 'thickness', 'sheet_width', 'sheet_height', 'raw_price', 'tariff_percent', 'surcharge_percent', 'tariff_pct', 'tariff', 'waste_percent', 'temperable', 'annealed', 'in_price', 'active'), 'glass')
            new_name = clean_text(request.form.get('new_name'), 120)
            if new_name:
                rows.append({
                    'name': new_name,
                    'kind': 'glass',
                    'thickness': clean_text(request.form.get('new_thickness'), 20),
                    'sheet_width': request.form.get('new_sheet_width'),
                    'sheet_height': request.form.get('new_sheet_height'),
                    'raw_price': request.form.get('new_raw_price'),
                    'tariff_percent': request.form.get('new_tariff_percent') or request.form.get('new_surcharge_percent'),
                    'waste_percent': request.form.get('new_waste_percent'),
                    'temperable': _flag(request.form.get('new_temperable')),
                    'annealed': _flag(request.form.get('new_annealed')),
                    'in_price': True,
                    'active': True,
                })
            pricing_catalog.update_materials(rows, user.get('email'), 'glass')
            flash('Glass prices saved. Saved quotes and orders keep their prices.', 'success')
            return redirect(url_for('pricing_admin', tab='glass'))
        if action == 'temper':
            pricing_catalog.update_temper(_form_rows(('thickness', 'addon')), user.get('email'))
            flash('Tempering add-ons saved. Saved quotes and orders keep their prices.', 'success')
            return redirect(url_for('pricing_admin', tab='temper'))
        if action == 'components':
            rows = _material_posts(('id', 'name', 'price_per_ft', 'foot_factor', 'price_per_set', 'spacer_width_mm', 'raw_price', 'tariff_percent', 'surcharge_percent', 'tariff_pct', 'tariff', 'waste_percent', 'in_price', 'active'), None)
            new_name = clean_text(request.form.get('new_name'), 120)
            if new_name:
                kind = clean_text(request.form.get('new_kind'), 20)
                if kind not in {'spacer', 'sealant', 'desiccant', 'butyl', 'corner'}:
                    kind = 'spacer'
                rows.append({
                    'name': new_name,
                    'kind': kind,
                    'price_per_ft': request.form.get('new_price_per_ft'),
                    'price_per_set': request.form.get('new_price_per_set'),
                    'spacer_width_mm': request.form.get('new_spacer_width_mm'),
                    'raw_price': request.form.get('new_raw_price'),
                    'tariff_percent': request.form.get('new_tariff_percent') or request.form.get('new_surcharge_percent'),
                    'waste_percent': request.form.get('new_waste_percent'),
                    'in_price': _flag(request.form.get('new_in_price')),
                    'active': True,
                })
            pricing_catalog.update_materials(rows, user.get('email'), 'components')
            if request.form.get('technoform_foot_factor') not in (None, ''):
                pricing_catalog.update_formula(
                    {'technoform_foot_factor': request.form.get('technoform_foot_factor')},
                    user.get('email'),
                )
            flash('Component prices saved. Saved quotes and orders keep their prices.', 'success')
            return redirect(url_for('pricing_admin', tab='components'))
        if action == 'formula':
            posted = {}
            for row in pricing_catalog.FORMULA_DEFAULTS:
                posted[row['key']] = request.form.get(row['key'])
            pricing_catalog.update_formula(posted, user.get('email'))
            flash('Formula settings saved. Saved quotes and orders keep their prices.', 'success')
            return redirect(url_for('pricing_admin', tab='formula'))
        flash('Unknown pricing action.', 'error')
        return redirect(url_for('pricing_admin', tab=tab))
    return _render_pricing(tab)


def _material_posts(fields, kind):
    rows = []
    for posted in _form_rows(fields):
        if not posted.get('id') and not posted.get('name'):
            continue
        item = {'id': posted.get('id') or '', 'name': clean_text(posted.get('name'), 120)}
        if kind:
            item['kind'] = kind
        for key in ('thickness',):
            if key in posted:
                item[key] = clean_text(posted.get(key), 40)
        for key in ('sheet_width', 'sheet_height', 'raw_price', 'tariff_percent', 'waste_percent', 'price_per_ft', 'foot_factor', 'price_per_set', 'spacer_width_mm'):
            if key in posted:
                item[key] = posted.get(key)
        if 'tariff_percent' not in item or item.get('tariff_percent') in (None, ''):
            alias = posted.get('surcharge_percent', posted.get('tariff_pct', posted.get('tariff')))
            if alias not in (None, ''):
                item['tariff_percent'] = alias
        for key in ('temperable', 'annealed', 'in_price', 'active'):
            if key in posted:
                item[key] = _flag(posted.get(key))
        rows.append(item)
    return rows


def _save_markups(user):
    import pricing_catalog
    tiers = load_tiers()
    before = {key: dict(cfg) for key, cfg in tiers.items()}
    errors = []
    for key, cfg in list(tiers.items()):
        if key == 'T5':
            continue
        glass_raw = request.form.get(f'glass_{key}', '')
        spacer_raw = request.form.get(f'spacer_{key}', '')
        label = clean_text(request.form.get(f'label_{key}'), 40)
        try:
            glass = float(glass_raw)
            spacer = float(spacer_raw)
        except (TypeError, ValueError):
            errors.append(key)
            continue
        if not label or glass < 0 or spacer < 0 or glass > 2000 or spacer > 2000:
            errors.append(key)
            continue
        cfg['label'] = label
        cfg['glass_markup'] = round(glass / 100.0, 6)
        cfg['spacer_markup'] = round(spacer / 100.0, 6)
    try:
        surcharge = round(float(request.form.get('irregular_shape_surcharge', 50)), 2)
        dwg_fee = round(float(request.form.get('dwg_creation_fee', 50)), 2)
    except (TypeError, ValueError):
        surcharge = -1
        dwg_fee = -1
    if surcharge < 0 or surcharge > 100000:
        errors.append('surcharge')
    if dwg_fee < 0 or dwg_fee > 100000:
        errors.append('dwg')
    if errors:
        flash('Check markup values for: ' + ', '.join(errors), 'error')
        return
    save_tiers(tiers)
    previous = load_pricing_settings()
    save_pricing_settings({'irregular_shape_surcharge': surcharge, 'dwg_creation_fee': dwg_fee})
    changes = []
    for key, cfg in tiers.items():
        if key == 'T5':
            continue
        old = before.get(key) or {}
        if old.get('label') != cfg.get('label'):
            changes.append({'tab': 'markups', 'item': key, 'field': 'label', 'old': old.get('label'), 'new': cfg.get('label')})
        if old.get('glass_markup') != cfg.get('glass_markup'):
            changes.append({'tab': 'markups', 'item': key, 'field': 'glass_markup', 'old': old.get('glass_markup'), 'new': cfg.get('glass_markup')})
        if old.get('spacer_markup') != cfg.get('spacer_markup'):
            changes.append({'tab': 'markups', 'item': key, 'field': 'spacer_markup', 'old': old.get('spacer_markup'), 'new': cfg.get('spacer_markup')})
    if previous['irregular_shape_surcharge'] != surcharge:
        changes.append({'tab': 'markups', 'item': 'Irregular shape surcharge', 'field': 'amount', 'old': previous['irregular_shape_surcharge'], 'new': surcharge})
    if previous['dwg_creation_fee'] != dwg_fee:
        changes.append({'tab': 'markups', 'item': 'DWG drawing creation', 'field': 'amount', 'old': previous['dwg_creation_fee'], 'new': dwg_fee})
    if changes:
        pricing_catalog.save_catalog(pricing_catalog.load_catalog(), user.get('email'), changes)
    flash('Tier markups saved. Tier 5 is twice Tier 2. Irregular shape surcharge and DWG drawing fee saved.', 'success')


def _render_pricing(tab):
    import currency_rules
    import pricing_catalog
    tiers = load_tiers()
    catalog = pricing_catalog.load_catalog()
    rate, effective = currency_rules.rate_on(date.today())
    settings = currency_rules.load_currency_settings()
    price_rows = pricing_catalog.price_list(tiers, rate) if tab == 'prices' else []
    return render_template(
        'pricing.html',
        tabs=pricing_catalog.TABS,
        tab=tab,
        tiers=ordered_tiers(tiers),
        irregular_shape_surcharge=load_pricing_settings()['irregular_shape_surcharge'],
        dwg_creation_fee=load_pricing_settings()['dwg_creation_fee'],
        glass_rows=[row for row in catalog['materials'] if row['kind'] == 'glass'],
        component_rows=[row for row in catalog['materials'] if row['kind'] != 'glass'],
        temper_rows=catalog['temper'],
        formula_rows=catalog['formula'],
        gaps=pricing_catalog.GAPS,
        history=pricing_catalog.history_for(tab, catalog),
        settings=settings,
        current_rate=rate,
        current_effective=effective,
        today=date.today().isoformat(),
        currency_history=list(reversed(settings['history'])),
        price_rows=price_rows,
        catalog_source=catalog.get('source') or '',
    )


def _production_staff():
    user, response = _enforce(module='production-settings')
    if response is not None:
        return None, response
    return user, None


def _remember_igus(items, used_on=None, order_id=None):
    try:
        production.remember_configurations(items, used_on or date.today().isoformat(), order_id)
    except Exception:
        logger.exception('Could not record IGU types')


def _write_production_file(order):
    if not production.load_export_settings().get('generate_on_confirm', True):
        return
    try:
        production.write_order_workbook(order)
    except Exception:
        logger.exception('Could not write the production Excel file')


@app.route('/currency', methods=['GET', 'POST'])
@app.route('/currency-settings', methods=['GET', 'POST'])
@login_required
def currency_settings():
    """Old currency page. The editor now lives on the Pricing currency tab."""
    user = current_user()
    if user.get('role') != 'admin':
        flash('Only an administrator can change currency settings.', 'error')
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        _save_currency_action(user)
    return redirect(url_for('pricing_admin', tab='currency'))


def _production_id_confirmed():
    return request.form.get('confirmed') == 'yes' and request.form.get('acknowledged') == 'yes'


def _audit_production_ids(changes):
    user = current_user() or {}
    reason = clean_text(request.form.get('reason'), 500)
    when = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    production.append_id_audit([
        {
            'at': when,
            'user': user.get('email') or '',
            'key': change.get('key') or '',
            'product_name': change.get('product_name') or '',
            'old': change.get('old_id') or '',
            'new': change.get('new_id') or '',
            'reason': reason,
            'order_count': change.get('order_count') or 0,
        }
        for change in changes or []
    ])


def _production_id_review(list_filter, plan, mode, pending, replace, unmatched):
    rows = production.registry_rows()
    if list_filter == 'missing':
        rows = [row for row in rows if row['missing']]
    review = {
        'changes': plan.get('changes') or [],
        'duplicates': plan.get('duplicates') or [],
        'sensitive': any(change.get('replaces_existing') for change in (plan.get('changes') or [])),
        'mode': mode,
        'pending': pending,
        'replace': replace,
        'unmatched': unmatched or [],
    }
    return render_template(
        'production_settings.html',
        tabs=production.PRODUCTION_TABS,
        tab='ids',
        rows=rows,
        list_filter=list_filter,
        seed=production.seed_report(),
        settings=production.load_export_settings(),
        headers=production.PRODUCTION_HEADERS,
        review=review,
        is_admin=False,
        factory_preview=None,
        factory_imports=production.factory_imports(),
    )


@app.route('/production-settings', methods=['GET', 'POST'])
def production_settings():
    user, response = _production_staff()
    if response is not None:
        return response
    is_admin = (user or {}).get('role') == 'admin'
    tab = clean_text(request.values.get('tab') or 'ids', 20)
    if tab not in {item['id'] for item in production.PRODUCTION_TABS}:
        tab = 'ids'
    if tab == 'factory' and not is_admin:
        return redirect(url_for('production_settings', tab='ids'))
    list_filter = clean_text(request.values.get('filter') or 'missing', 20)
    if list_filter not in {'missing', 'all'}:
        list_filter = 'missing'
    if request.method == 'POST':
        action = clean_text(request.form.get('action'), 20)
        if action == 'factory_upload' and is_admin:
            uploads = request.files.getlist('factory_list')
            parsed = []
            try:
                import tempfile
                for upload in uploads:
                    if not upload or not upload.filename:
                        continue
                    handle, path = tempfile.mkstemp(suffix='.xls')
                    os.close(handle)
                    try:
                        upload.save(path)
                        parsed.extend(production.parse_factory_xls(path))
                    finally:
                        try:
                            os.remove(path)
                        except OSError:
                            pass
            except ValueError as exc:
                flash(str(exc), 'error')
                return redirect(url_for('production_settings', tab='factory'))
            if not parsed:
                flash('Choose one or more factory .xls files.', 'error')
                return redirect(url_for('production_settings', tab='factory'))
            preview = production.preview_factory_rows(parsed)
            token = secrets.token_hex(8)
            production.save_factory_preview(token, parsed)
            return render_template(
                'production_settings.html',
                tabs=production.PRODUCTION_TABS,
                tab='factory',
                rows=[],
                list_filter=list_filter,
                seed=production.seed_report(),
                settings=production.load_export_settings(),
                headers=production.PRODUCTION_HEADERS,
                review=None,
                is_admin=True,
                factory_preview=preview,
                factory_token=token,
                factory_imports=production.factory_imports(),
            )
        if action == 'factory_confirm' and is_admin:
            token = clean_text(request.form.get('pending'), 40)
            rows = production.load_factory_preview(token)
            if not rows:
                flash('That upload review expired. Upload the file again.', 'error')
                return redirect(url_for('production_settings', tab='factory'))
            preview = production.preview_factory_rows(rows)
            production.upsert_factory_rows(rows, (user or {}).get('email') or '')
            production.drop_pending_upload(token)
            flash(
                f"Factory list saved. {len(preview['new'])} new, "
                f"{len(preview['changed'])} names changed, "
                f"{len(preview['unchanged'])} unchanged.",
                'success',
            )
            return redirect(url_for('production_settings', tab='factory'))
        if action == 'excel':
            production.save_export_settings(request.form.get('generate_on_confirm') == 'on')
            flash('Production Excel settings saved.', 'success')
            return redirect(url_for('production_settings', tab='excel'))
        if action == 'upload':
            upload = request.files.get('product_list')
            if not upload or not upload.filename:
                flash('Choose an Excel file.', 'error')
                return redirect(url_for('production_settings', tab='ids', filter=list_filter))
            import tempfile
            handle, path = tempfile.mkstemp(suffix='.xlsx')
            os.close(handle)
            try:
                upload.save(path)
                rows = production.read_product_sheet(path)
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
            if not rows:
                flash('That file needs Product ID and Product Name columns.', 'error')
                return redirect(url_for('production_settings', tab='ids', filter=list_filter))
            replace = request.form.get('replace_ids') == 'on'
            planned = production._upload_plan(rows, replace=replace)
            if not planned['updates']:
                flash(
                    f"Matched {len(planned['matched'])} names. "
                    f"{len(planned['unmatched'])} names were not in the registry. "
                    f"{len(planned['kept'])} existing IDs were left unchanged.",
                    'success',
                )
                return redirect(url_for('production_settings', tab='ids', filter=list_filter))
            token = secrets.token_hex(8)
            production.save_pending_upload(token, rows, replace)
            return _production_id_review(
                list_filter, production.id_change_plan(planned['updates']),
                'upload', token, replace, planned['unmatched'],
            )
        if action == 'upload_confirm':
            token = clean_text(request.form.get('pending'), 40)
            pending = production.load_pending_upload(token)
            if not pending:
                flash('That upload review expired. Upload the file again.', 'error')
                return redirect(url_for('production_settings', tab='ids', filter=list_filter))
            planned = production._upload_plan(pending.get('rows') or [], replace=bool(pending.get('replace')))
            plan = production.id_change_plan(planned['updates'])
            if plan['duplicates'] or not _production_id_confirmed():
                return _production_id_review(
                    list_filter, plan, 'upload', token, bool(pending.get('replace')), planned['unmatched'],
                )
            production.apply_product_upload(pending.get('rows') or [], replace=bool(pending.get('replace')))
            _audit_production_ids(plan['changes'])
            production.drop_pending_upload(token)
            flash('Production IDs saved.', 'success')
            return redirect(url_for('production_settings', tab='ids', filter=list_filter))
        keys = request.form.getlist('row_key')
        ids = request.form.getlist('product_id')
        names = request.form.getlist('product_name')
        updates = {}
        for key, product_id, product_name in zip(keys, ids, names):
            updates[key] = {'product_id': product_id, 'product_name': product_name}
        plan = production.id_change_plan(updates)
        if not plan['changes'] and not plan['duplicates']:
            flash('No Product IDs changed.', 'success')
            return redirect(url_for('production_settings', tab='ids', filter=list_filter))
        if plan['duplicates'] or not _production_id_confirmed():
            return _production_id_review(list_filter, plan, 'ids', '', False, [])
        production.save_production_overrides(updates)
        _audit_production_ids(plan['changes'])
        flash('Production IDs saved.', 'success')
        return redirect(url_for('production_settings', tab='ids', filter=list_filter))
    rows = production.registry_rows()
    if list_filter == 'missing':
        rows = [row for row in rows if row['missing']]
    return render_template(
        'production_settings.html',
        tabs=production.PRODUCTION_TABS,
        tab=tab,
        rows=rows,
        list_filter=list_filter,
        seed=production.seed_report(),
        settings=production.load_export_settings(),
        headers=production.PRODUCTION_HEADERS,
        review=None,
        is_admin=is_admin,
        factory_preview=None,
        factory_imports=production.factory_imports(),
    )


@app.route('/users')
@module_required('users')
def users_page():
    user = current_user()
    return render_template(
        'users.html',
        tiers=ordered_tiers(),
        roles=ROLES,
        can_manage=user.get('role') == 'admin',
        module_catalog=[{'id': item['id'], 'label': item['label']} for item in MODULES],
        customer_modules=[{'id': item['id'], 'label': item['label']} for item in MODULES if item['id'] in CUSTOMER_CEILING],
    )


@app.route('/quote-history')
@module_required('quote-history')
def quote_history():
    user = current_user()
    staff = staff_can_order(user)
    return render_template(
        'quote_history.html',
        note=scope_note(),
        can_order=can_place_production_orders(user) or staff,
        staff_order=staff,
        staff_tools=user.get('role') != 'customer',
        show_fx_rate=user.get('role') != 'customer',
        order_tiers=[
            {'id': tid, 'label': (cfg or {}).get('label') or tid}
            for tid, cfg in ordered_tiers()
        ] if staff else [],
        is_admin=user.get('role') == 'admin',
        dwg_rate=load_pricing_settings()['dwg_creation_fee'],
        drawing_note=DRAWING_NOTE,
    )


@app.route('/quote-history/<int:quote_id>')
@module_required('quote-history')
def quote_history_detail(quote_id):
    user = current_user()
    quote = _visible_quote(user, quote_id)
    if not quote:
        abort(404)
    shown = _with_quote_tax(_quote_for_viewer(quote, user))
    return render_template(
        'quote_detail.html',
        quote=shown,
        lines=_quote_line_views(shown),
        summary=_quote_detail_summary(shown),
        person=_person_and_notes(shown),
        show_fx_rate=user.get('role') != 'customer',
        staff_tools=user.get('role') != 'customer',
    )


def _book_page_flags(user):
    return {
        'note': scope_note(),
        'can_financial': user_has_module(user, 'financial'),
        'can_invoices': user_has_module(user, 'invoices'),
        'staff_view': user.get('role') != 'customer',
        'can_record': can_record_payments(user),
        'can_issue': can_issue_invoices(user),
        'is_admin': user.get('role') == 'admin',
    }


@app.route('/invoices')
@module_required('invoices')
def invoices():
    return render_template('invoices.html', fin_tab='invoices', focus_id=None, **_book_page_flags(current_user()))


@app.route('/invoices/<int:invoice_id>')
@module_required('invoices')
def invoice_detail(invoice_id):
    return render_template('invoices.html', fin_tab='invoices', focus_id=invoice_id, **_book_page_flags(current_user()))


@app.route('/financial/payments')
@module_required('invoices')
def financial_payments():
    return render_template('invoices.html', fin_tab='payments', focus_id=None, **_book_page_flags(current_user()))


@app.route('/financial')
@module_required('financial')
def financial():
    user = current_user()
    customer_name = ''
    if user.get('role') == 'customer':
        customer = load_customers().get(user.get('customer_id') or '') or {}
        customer_name = customer.get('name') or ''
    return render_template(
        'financial.html', fin_tab='overview', customer_name=customer_name, **_book_page_flags(user),
    )


@app.route('/api/customers', methods=['GET'])
@module_required('customers')
def get_customers():
    user = current_user()
    tiers = load_tiers()
    customers = load_customers()
    counts = customer_user_counts()
    orders = load_orders()
    invoices = load_invoices()
    payments = load_payments()
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id')
        customer = customers.get(customer_id)
        if not customer:
            return jsonify([])
        row = public_customer(
            customer_id, customer, tiers, counts.get(customer_id, 0), orders, invoices, payments,
        )
        import racks as rack_book
        row['rack_count'] = rack_book.held_count(customer_id)
        return jsonify([row])
    import racks as rack_book
    rack_rows = rack_book.load_rows()
    rows = []
    for customer_id, customer in customers.items():
        if customer.get('books_entity'):
            continue
        row = public_customer(
            customer_id, customer, tiers, counts.get(customer_id, 0), orders, invoices, payments,
        )
        row['rack_count'] = rack_book.held_count(customer_id, rack_rows)
        row['price_addon_percent'] = _percent(customer.get('price_addon_percent'), 1000)
        rows.append(row)
    rows.sort(key=lambda row: row['name'].lower())
    return jsonify(rows)


@app.route('/api/customers', methods=['POST'])
@admin_required
def add_customer():
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    tiers = load_tiers()
    customers = load_customers()
    name = clean_text(data.get('name'), 200)
    if not name:
        return json_error('Company name is required.', 400)
    customer_id = new_customer_id(name, customers)
    customer = blank_customer(customer_id, name, 'T2')
    error = apply_customer_fields(customer, data, tiers, creating=True)
    if error:
        return json_error(error, 400)
    customer['id'] = customer_id
    import tax_numbers
    for field in tax_numbers.FIELDS:
        number = tax_numbers.saved_number(customer.get(field))
        if not number:
            customer[field] = ''
            continue
        customer[field] = ''
        tax_numbers.record_change(
            customer, customer_id, field, number, current_user().get('email') or '',
            'Initial number on file', request.remote_addr or '',
        )
    customers[customer_id] = customer
    save_customers(customers)
    _qbo('push_customer', customer_id)
    return jsonify({'success': True, 'id': customer_id})


@app.route('/api/customers/<cid>', methods=['PUT'])
@admin_required
def update_customer(cid):
    if not ID_RE.fullmatch(cid or ''):
        return json_error('Not found', 404)
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    customers = load_customers()
    customer = customers.get(cid)
    if not customer:
        return json_error('Not found', 404)
    error = apply_customer_fields(customer, data, load_tiers(), creating=False)
    if error:
        return json_error(error, 400)
    customer['id'] = cid
    customers[cid] = customer
    save_customers(customers)
    _qbo('push_customer', cid)
    return jsonify({'success': True})


@app.route('/api/customers/<cid>/tax-number', methods=['GET'])
@login_required
def get_tax_number_history(cid):
    if not _can_change_tax_number(current_user(), cid) or current_user().get('role') == 'customer':
        return json_error('Access denied', 403)
    if not ID_RE.fullmatch(cid or '') or cid not in load_customers():
        return json_error('Not found', 404)
    import tax_numbers
    return jsonify(tax_numbers.history_for(cid))


@app.route('/api/customers/<cid>/tax-number', methods=['POST'])
@login_required
def change_tax_number(cid):
    user = current_user()
    if not _can_change_tax_number(user, cid):
        return json_error('Access denied', 403)
    if not ID_RE.fullmatch(cid or '') or cid not in load_customers():
        return json_error('Not found', 404)
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    error = _apply_tax_number_change(
        cid, clean_text(data.get('field'), 20),
        data.get('number'), data.get('number_confirm'),
        data.get('reason'), bool(data.get('remove')), user,
    )
    if error:
        return json_error(error, 400)
    import tax_numbers
    customer = load_customers()[cid]
    return jsonify({
        'success': True,
        'pst_number': customer.get('pst_number') or '',
        'qst_number': customer.get('qst_number') or '',
        'history': tax_numbers.history_for(cid),
        'changelog': customer.get('changelog') or [],
    })


@app.route('/api/customers/<cid>/accounts', methods=['POST'])
@admin_required
def add_customer_account(cid):
    """Add the other issuing company. This does not create a QuickBooks customer."""
    if not ID_RE.fullmatch(cid or ''):
        return json_error('Not found', 404)
    data = json_body() or {}
    entity = clean_text(data.get('entity'), 8).lower()
    customers = load_customers()
    customer = customers.get(cid)
    if not customer or customer.get('books_entity'):
        return json_error('Not found', 404)
    import customer_accounts
    error = customer_accounts.add_account(customer, entity)
    if error:
        return json_error(error, 400)
    customers[cid] = customer
    save_customers(customers)
    tiers = load_tiers()
    row = public_customer(
        cid, load_customers()[cid], tiers, customer_user_counts().get(cid, 0),
        load_orders(), load_invoices(), load_payments(),
    )
    return jsonify(row)


@app.route('/customers/<cid>/tax-numbers.pdf', methods=['GET'])
@login_required
def download_tax_number_history(cid):
    user = current_user()
    if user.get('role') == 'customer' or not _can_change_tax_number(user, cid):
        return forbidden()
    if not ID_RE.fullmatch(cid or ''):
        return json_error('Not found', 404)
    customer = load_customers().get(cid)
    if not customer:
        return json_error('Not found', 404)
    import tax_numbers
    payload = tax_numbers.history_pdf(cid, customer.get('name') or cid, tax_numbers.history_for(cid))
    return send_file(
        BytesIO(payload), mimetype='application/pdf', as_attachment=True,
        download_name=f'{cid}-tax-numbers.pdf',
    )


@app.route('/api/customers/<cid>', methods=['DELETE'])
@admin_required
def delete_customer(cid):
    if not ID_RE.fullmatch(cid or ''):
        return json_error('Not found', 404)
    customers = load_customers()
    customer = customers.get(cid)
    if not customer:
        return json_error('Not found', 404)
    if customer_user_counts().get(cid):
        return json_error("Reassign or delete this customer's users first.", 409)
    del customers[cid]
    save_customers(customers)
    _qbo('deactivate_customer', cid)
    return jsonify({'success': True})


@app.route('/api/users', methods=['GET'])
@module_required('users')
def get_users():
    customers = load_customers()
    tiers = load_tiers()
    rows = []
    for key, user in load_users().items():
        view = dict(user)
        view['account'] = key
        rows.append(public_user(view, customers, tiers))
    rows.sort(key=lambda row: (row.get('company') or '', row.get('email') or ''))
    return jsonify(rows)


def _apply_shop_fields(user, data, users, current_key=None):
    """Shop workers have a name and either an employee number, an email, or both. No modules."""
    if 'employee_number' in data or current_key is None:
        number = normalize_employee_number(data.get('employee_number'))
        if number and not employee_number_ok(number):
            return 'Employee number must be letters, digits, or dashes.'
        if number:
            other, _found = find_shop_by_number(number, users)
            if other and other != current_key:
                return 'That employee number is already in use.'
        user['employee_number'] = number or None
    if 'pin' in data and str(data.get('pin') or '').strip():
        pin = str(data.get('pin')).strip()
        if not pin_ok(pin):
            return 'PIN must be 4 to 6 digits.'
        user['pin_hash'] = hash_password(pin)
        user['pin_failures'] = 0
        user['pin_locked'] = False
    if 'allow_phone_punch' in data:
        user['allow_phone_punch'] = bool(data.get('allow_phone_punch'))
    elif 'allow_phone_punch' not in user:
        user['allow_phone_punch'] = False
    if 'email' in data or current_key is None:
        email = normalize_email(data.get('email'))
        if email and not valid_email(email):
            return 'Email is not valid.'
        if email and email != current_key and email in users:
            return 'A user with that email already exists.'
        user['email'] = email or None
    user['role'] = 'shop'
    user['customer_id'] = None
    user['tier_override'] = None
    user['modules'] = []
    user['manage_time'] = False
    user['manage_payroll'] = False
    user['uses_time_clock'] = False
    user['customer_subrole'] = None
    if not user.get('employee_number') and not valid_email(user.get('email')):
        return 'Enter an employee number or an email.'
    return None


def _add_shop_worker(data):
    if isinstance(data.get('modules'), list) and any(str(item or '').strip() for item in data.get('modules')):
        return json_error('Shop workers cannot be given modules.', 400)
    name = clean_text(data.get('name'), 120)
    if not name:
        return json_error('Name is required.', 400)
    users = load_users()
    record = new_user(email='', name=name, role='shop')
    error = _apply_shop_fields(record, data, users, current_key=None)
    if error:
        return json_error(error, 400)
    email = record.get('email') if valid_email(record.get('email')) else ''
    key = email or shop_account_key(record.get('employee_number'))
    if key in users:
        return json_error('A user with that email already exists.', 409)
    record['account'] = key
    setup_url = None
    if email and not record.get('pin_hash') and not data.get('password'):
        token = attach_invite(record)
        setup_url = setup_url_for(token)
    elif data.get('password'):
        ok, message = password_is_strong(data.get('password'))
        if not ok:
            return json_error(message, 400)
        record['password_hash'] = hash_password(data.get('password'))
        record['must_change_password'] = bool(data.get('temporary', True))
    users[key] = record
    save_users(users)
    payload = {'success': True, 'email': email, 'account': key}
    if setup_url:
        payload['setup_url'] = setup_url
        payload['expires_in_days'] = 7
    return jsonify(payload)


def _add_driver(data):
    """A driver signs in with a phone number and a temporary password. Setup links need an email."""
    name = clean_text(data.get('name'), 120)
    if not name:
        return json_error('Name is required.', 400)
    raw = data.get('phone') if 'phone' in data else data.get('username', data.get('email'))
    users = load_users()
    if login_taken(raw, users):
        return json_error('That phone number is already in use.', 409)
    phone = normalize_phone(raw)
    if not phone:
        return json_error('Enter a phone number.', 400)
    if login_taken(phone, users):
        return json_error('That phone number is already in use.', 409)
    password = data.get('password') or ''
    if not str(password).strip():
        return json_error('A temporary password is required for a driver.', 400)
    ok, message = password_is_strong(password)
    if not ok:
        return json_error(message, 400)
    record = new_user(
        email='', name=name, role='driver',
        password_hash=hash_password(password), must_change_password=True,
    )
    record['phone'] = phone
    record['account'] = phone
    record['modules'] = []
    record['customer_id'] = None
    users[phone] = record
    save_users(users)
    return jsonify({'success': True, 'email': '', 'phone': phone, 'account': phone})


@app.route('/api/users', methods=['POST'])
@admin_required
def add_user():
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    role, _preset = normalize_role(clean_text(data.get('role'), 20))
    if role == 'shop':
        return _add_shop_worker(data)
    if role == 'driver' and not valid_email(data.get('email')):
        return _add_driver(data)
    email = normalize_email(data.get('email'))
    if not valid_email(email):
        return json_error('A valid email is required.', 400)
    users = load_users()
    if login_taken(email, users):
        return json_error('A user with that email already exists.', 409)
    name = clean_text(data.get('name'), 120)
    if not name:
        return json_error('Name is required.', 400)
    role, preset_role = normalize_role(clean_text(data.get('role'), 20))
    if not role:
        return json_error('Unknown role.', 400)
    customer_id = clean_text(data.get('customer_id'), 64) or None
    if role == 'customer' and not customer_id:
        return json_error('Customer users must be linked to a company.', 400)
    if customer_id and not account_customer(customer_id, load_customers()):
        return json_error('Unknown customer.', 400)
    tier_override = clean_text(data.get('tier_override'), 20) or None
    tiers = load_tiers()
    if tier_override and tier_override not in tiers:
        return json_error('Unknown pricing tier.', 400)
    customers = load_customers()
    record = new_user(
        email=email,
        name=name,
        role=role,
        customer_id=customer_id,
        tier_override=tier_override,
    )
    allowed_error = apply_allowed_tiers(record, data, customers, tiers)
    if allowed_error:
        return json_error(allowed_error, 400)
    module_error = apply_modules(record, data, preset_role=preset_role)
    if module_error:
        return json_error(module_error, 400)
    subrole_error = apply_customer_subrole(record, data)
    if subrole_error:
        return json_error(subrole_error, 400)
    apply_place_production_orders(record, data)
    apply_order_privileges(record, data)
    apply_manage_time(record, data)
    apply_manage_payroll(record, data)
    apply_uses_time_clock(record, data)
    setup_url = None
    password = data.get('password') or ''
    if password:
        ok, message = password_is_strong(password)
        if not ok:
            return json_error(message, 400)
        record['password_hash'] = hash_password(password)
        temporary = data.get('temporary', True)
        record['must_change_password'] = bool(temporary)
    else:
        token = attach_invite(record)
        setup_url = setup_url_for(token)
        logger.info('Issued password setup link for %s', email)
    users[email] = record
    save_users(users)
    payload = {'success': True, 'email': email}
    if setup_url:
        payload['setup_url'] = setup_url
        payload['expires_in_days'] = 7
    return jsonify(payload)


@app.route('/api/users/<path:email>', methods=['PUT'])
@admin_required
def update_user(email):
    email = normalize_email(email)
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    users = load_users()
    user = users.get(email)
    if not user:
        return json_error('Not found', 404)
    if 'name' in data:
        name = clean_text(data.get('name'), 120)
        if not name:
            return json_error('Name is required.', 400)
        user['name'] = name
    if 'role' in data:
        role, _preset = normalize_role(clean_text(data.get('role'), 20))
        if not role:
            return json_error('Unknown role.', 400)
        if user.get('role') == 'admin' and role != 'admin' and active_admin_count(users) <= 1:
            return json_error('The last administrator cannot be demoted.', 400)
        user['role'] = role
    if 'customer_id' in data:
        customer_id = clean_text(data.get('customer_id'), 64) or None
        if customer_id and not account_customer(customer_id, load_customers()):
            return json_error('Unknown customer.', 400)
        user['customer_id'] = customer_id
    if 'tier_override' in data:
        tier_override = clean_text(data.get('tier_override'), 20) or None
        if tier_override and tier_override not in load_tiers():
            return json_error('Unknown pricing tier.', 400)
        user['tier_override'] = tier_override
    if user.get('role') != 'shop':
        allowed_error = apply_allowed_tiers(user, data, load_customers(), load_tiers())
        if allowed_error:
            return json_error(allowed_error, 400)
    module_error = apply_modules(user, data)
    if module_error:
        return json_error(module_error, 400)
    subrole_error = apply_customer_subrole(user, data)
    if subrole_error:
        return json_error(subrole_error, 400)
    apply_place_production_orders(user, data)
    apply_order_privileges(user, data)
    apply_manage_time(user, data)
    apply_manage_payroll(user, data)
    apply_uses_time_clock(user, data)
    if user.get('role') == 'shop':
        pin_error = _apply_shop_fields(user, data, users, current_key=email)
        if pin_error:
            return json_error(pin_error, 400)
    if user.get('role') == 'driver' and ('phone' in data or 'username' in data):
        raw = str(data.get('phone') if 'phone' in data else data.get('username') or '').strip()
        if valid_email(raw) and normalize_email(raw) == normalize_email(user.get('email') or ''):
            pass
        elif raw:
            if login_taken(raw, users, except_key=email):
                return json_error('That phone number is already in use.', 409)
            phone = normalize_phone(raw)
            if not phone:
                return json_error('Enter a phone number.', 400)
            if login_taken(phone, users, except_key=email):
                return json_error('That phone number is already in use.', 409)
            user['phone'] = phone
            if not valid_email(user.get('email')) and phone != email:
                user['account'] = phone
                users.pop(email, None)
                email = phone
    if 'active' in data:
        active = bool(data.get('active'))
        if user.get('role') == 'admin' and not active and active_admin_count(users) <= 1:
            return json_error('The last administrator cannot be disabled.', 400)
        user['active'] = active
    if user.get('role') == 'customer' and not user.get('customer_id'):
        return json_error('Customer users must be linked to a company.', 400)
    users[email] = user
    save_users(users)
    return jsonify({'success': True})


@app.route('/api/users/<path:email>', methods=['DELETE'])
@admin_required
def delete_user(email):
    email = normalize_email(email)
    actor = current_user()
    if email == actor.get('email'):
        return json_error('You cannot delete your own account.', 400)
    users = load_users()
    user = users.get(email)
    if not user:
        return json_error('Not found', 404)
    if user.get('role') == 'admin' and active_admin_count(users) <= 1:
        return json_error('The last administrator cannot be deleted.', 400)
    del users[email]
    save_users(users)
    return jsonify({'success': True})


@app.route('/api/users/<path:email>/invite', methods=['POST'])
@admin_required
def invite_user(email):
    email = normalize_email(email)
    users = load_users()
    user = users.get(email)
    if not user:
        return json_error('Not found', 404)
    if user.get('role') == 'shop' and not valid_email(user.get('email')):
        return json_error('Add an email before sending a setup link.', 400)
    if user.get('role') == 'driver' and not valid_email(user.get('email')):
        return json_error('Drivers sign in with a phone number and a temporary password.', 400)
    token = attach_invite(user)
    users[email] = user
    save_users(users)
    logger.info('Issued password setup link for %s', email)
    return jsonify({
        'success': True,
        'email': email,
        'setup_url': setup_url_for(token),
        'expires_in_days': 7,
    })


@app.route('/api/users/<path:email>/password', methods=['POST'])
@admin_required
def set_temporary_password(email):
    email = normalize_email(email)
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    users = load_users()
    user = users.get(email)
    if not user:
        return json_error('Not found', 404)
    password = data.get('password') or ''
    ok, message = password_is_strong(password)
    if not ok:
        return json_error(message, 400)
    user['password_hash'] = hash_password(password)
    user['must_change_password'] = True
    user['invite_token_hash'] = None
    user['invite_expires'] = None
    users[email] = user
    save_users(users)
    return jsonify({'success': True, 'must_change_password': True})


def _ship_province(value, customer):
    from storage import PROVINCE_CODES
    chosen = clean_text(value, 8).upper()
    if chosen in PROVINCE_CODES:
        return chosen
    billing = str((customer or {}).get('province') or '').strip().upper()
    return billing if billing in PROVINCE_CODES else ''


def _canada_tax_fields(customer, ship_province=None, issuer=None):
    """Resolved Canada tax for a document. Empty unless that company account charges GST."""
    import customer_accounts
    entity = issuer or customer_accounts.home_entity(customer or {})
    row = customer_accounts.account(customer or {}, entity)
    import quickbooks
    if row is not None:
        if not row.get('gst'):
            return {}
    elif not customer or not quickbooks.is_canadian(customer):
        return {}
    province = _ship_province(ship_province, customer)
    code, _warning, label = quickbooks.resolve_canada_tax(customer, province)
    regime = quickbooks.configured_tax_regime(customer, ship_province=province)
    return {'ship_province': province, 'qbo_tax_code': code, 'tax_label': label, 'tax_regime': regime}


def _tax_number_snapshot(customer):
    """PST and QST in effect now. Blank means the number is not saved."""
    import tax_numbers
    customer = customer or {}
    return {
        'pst_number': tax_numbers.saved_number(customer.get('pst_number')),
        'qst_number': tax_numbers.saved_number(customer.get('qst_number')),
    }


def _apply_canada_tax(document, customer, ship_province=None, rates=None):
    """Store the tax result and the numbers that produced it. Later edits do not rewrite this."""
    import tax_numbers
    document.update(_canada_tax_fields(customer, ship_province, (document or {}).get('issuer')))
    document.update(_tax_number_snapshot(customer))
    document['seller_gst_number'] = tax_numbers.seller_gst_number()
    document['show_seller_gst'] = True
    pretax = document.get('pretax_total')
    if pretax in (None, ''):
        pretax = document.get('total')
    lines = tax_numbers.tax_breakdown(
        document.get('ship_province'), pretax,
        document.get('pst_number'), document.get('qst_number'), rates=rates,
        regime=document.get('tax_regime') or None,
    )
    document['tax_lines'] = lines
    document['tax_total'] = tax_numbers.tax_total(lines)
    document['pretax_total'] = round(float(pretax or 0), 2)
    document['total'] = round(document['pretax_total'] + document['tax_total'], 2)
    if 'balance' in document and not document.get('voided'):
        document['balance'] = document['total']
    return document


def _quote_pretax(quote):
    goods = 0.0
    for item in (quote or {}).get('items') or []:
        if isinstance(item, dict):
            raw = item.get('total') if item.get('total') not in (None, '') else item.get('price')
            try:
                goods += float(raw or 0)
            except (TypeError, ValueError):
                continue
    extras = 0.0
    for charge in (quote or {}).get('extra_charges') or []:
        if isinstance(charge, dict):
            try:
                extras += float(charge.get('amount') or 0)
            except (TypeError, ValueError):
                continue
    discount = float((quote or {}).get('additional_discount_amount') or 0)
    return round(goods + extras - discount, 2)


def _with_quote_tax(quote):
    row = dict(quote)
    owner = load_customers().get(row.get('customer_id') or '')
    tax = _canada_tax_fields(owner, row.get('ship_province'))
    if tax:
        import tax_numbers
        row['ship_province'] = row.get('ship_province') or tax.get('ship_province') or ''
        row['tax_label'] = tax.get('tax_label') or ''
        row['qbo_tax_code'] = tax.get('qbo_tax_code') or ''
        snapshot = _tax_number_snapshot(owner)
        row['pst_number'] = snapshot['pst_number']
        row['qst_number'] = snapshot['qst_number']
        row['seller_gst_number'] = tax_numbers.seller_gst_number()
        row['show_seller_gst'] = True
        row['tax_regime'] = tax.get('tax_regime') or ''
        row['tax_lines'] = tax_numbers.tax_breakdown(
            row.get('ship_province'), _quote_pretax(row),
            snapshot['pst_number'], snapshot['qst_number'],
            regime=tax.get('tax_regime') or None,
        )
        row['tax_total'] = tax_numbers.tax_total(row['tax_lines'])
    return row


def _remember_floor(item):
    """Keep one Floor value. A mark or location on an older line is the same field."""
    if not isinstance(item, dict):
        return item
    text = ''
    for key in ('floor', 'mark', 'location', 'floor_code'):
        if str(item.get(key) or '').strip():
            text = clean_text(item.get(key), 80)
            break
    for key in ('mark', 'location', 'floor_code'):
        item.pop(key, None)
    if text:
        item['floor'] = text
    else:
        item.pop('floor', None)
    return item


def _export_discount(data, subtotal):
    percent = _percent((data or {}).get('additional_discount_percent'))
    if not percent:
        return 0, 0.0
    return percent, round(float(subtotal) * percent / 100.0, 2)


def _line_subtotal(items):
    total = 0.0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        raw = item.get('total') if item.get('total') not in (None, '') else item.get('price')
        try:
            total += float(raw or 0)
        except (TypeError, ValueError):
            continue
    return round(total, 2)


def _charge_saved_size_lines(items, minimum):
    """Bill each size line at the charged square feet and remember the minimum used.

    Per-square-foot lines have no size spec and are left unchanged.
    """
    from quoting import area_sqf
    try:
        floor = float(minimum or 0)
    except (TypeError, ValueError):
        floor = 0.0
    if floor < 0:
        floor = 0.0
    for item in items or []:
        if not isinstance(item, dict) or item.get('kind') in {'irregular_surcharge', 'dwg_creation'}:
            continue
        spec = item.get('spec') if isinstance(item.get('spec'), dict) else None
        if not spec or spec.get('width') in (None, '') or spec.get('height') in (None, ''):
            continue
        real = round(area_sqf(spec.get('width'), spec.get('height'), spec.get('unit')), 2)
        charged = round(max(real, floor), 2) if floor > 0 else real
        item['real_sqf'] = real
        item['minimum_sqf'] = floor
        item['sqf'] = charged
        try:
            price_sqf = float(item.get('price_sqf') or 0)
        except (TypeError, ValueError):
            price_sqf = 0.0
        try:
            pieces = int(item.get('pcs') or 1)
        except (TypeError, ValueError):
            pieces = 1
        if pieces < 1:
            pieces = 1
        if price_sqf and charged > real + 0.001:
            item['price_pc'] = round(price_sqf * charged, 2)
            item['total'] = round(item['price_pc'] * pieces, 2)
        from quoting import with_clear_vitro_remark
        remark = with_clear_vitro_remark(item.get('remarks'), spec)
        if remark:
            item['remarks'] = remark
    return items


def _stamp_terms(document, items, discount_percent, addon_percent):
    document['additional_discount_percent'] = _percent(discount_percent)
    document['additional_discount_amount'] = round(
        _line_subtotal(items) * document['additional_discount_percent'] / 100.0, 2,
    )
    document['price_addon_percent'] = _percent(addon_percent, 1000)


def _saved_or_company_terms(existing, customer):
    """Keep a percent already stored on the document. A new document takes the company values."""
    if existing and 'additional_discount_percent' in existing:
        discount = existing.get('additional_discount_percent')
    else:
        discount = (customer or {}).get('additional_discount_percent')
    if existing and 'price_addon_percent' in existing:
        addon = existing.get('price_addon_percent')
    else:
        addon = (customer or {}).get('price_addon_percent')
    return discount, addon


def _item_description(item):
    from xml.sax.saxutils import escape
    description = escape(str(item.get('name') or ''))
    floor = production.floor_code(item)
    if floor:
        description += '<br/>Floor: ' + escape(floor)
    if str(item.get('remarks') or '').strip():
        description += '<br/>' + escape(str(item.get('remarks')).strip())
    return description


@app.route('/api/quotes', methods=['POST'])
@module_required('quotes')
def save_quote():
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    items = [_remember_floor(dict(item)) if isinstance(item, dict) else item for item in data.get('items', [])]
    if not isinstance(items, list) or len(items) > 200:
        return json_error('Items must be a list of at most 200 lines.', 400)
    currency = clean_text(data.get('currency') or 'usd', 8).lower()
    if currency not in {'usd', 'cad'}:
        return json_error('Currency must be usd or cad.', 400)
    quote_type = clean_text(data.get('type') or 'sqf', 20)
    if quote_type not in {'sqf', 'size'}:
        quote_type = 'sqf'
    user = current_user()
    customers = load_customers()
    fx_rate, _fx_effective = _current_fx()
    raw_id = data.get('id')
    if raw_id not in (None, ''):
        try:
            prior = _visible_quote(user, int(raw_id))
        except (TypeError, ValueError):
            prior = None
        if prior and prior.get('fx_rate'):
            fx_rate = _stored_fx(prior)
    currency_changed = False
    selling_entity = None
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id')
        customer = customers.get(customer_id or '')
        if not customer:
            return json_error('Your account is not linked to a customer.', 400)
        company = customer.get('name') or 'Customer'
        required = _required_currency(customer)
        selling_entity = __import__('customer_accounts').home_entity(customer)
        currency_changed = currency != required
        if currency_changed and quote_type != 'size':
            factor = _switch_factor(required, fx_rate)
            for item in items:
                if not isinstance(item, dict):
                    continue
                for key in ('price', 'total', 'price_sqf', 'price_pc'):
                    if item.get(key) in (None, ''):
                        continue
                    try:
                        item[key] = round(float(item[key]) * factor, 2)
                    except (TypeError, ValueError):
                        pass
        currency = required
    else:
        raw_customer = clean_text(data.get('customer_id'), 64)
        customer = customers.get(raw_customer) if raw_customer else None
        if raw_customer and not customer:
            return json_error('Unknown customer.', 400)
        if customer:
            customer_id = raw_customer
            company = customer.get('name') or 'Customer'
            import customer_accounts
            requested_issuer = clean_text(data.get('issuer'), 8).lower()
            if requested_issuer in customer_accounts.ENTITIES:
                chosen, account_error = customer_accounts.require_account(customer, requested_issuer)
                if account_error:
                    return json_error(account_error, 400)
            else:
                chosen = customer_accounts.home_account(customer)
            selling_entity = (chosen or {}).get('entity')
            required = (chosen or {}).get('currency') or _required_currency(customer)
            currency_changed = currency != required
            if currency_changed and quote_type != 'size':
                factor = _switch_factor(required, fx_rate)
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    for key in ('price', 'total', 'price_sqf', 'price_pc'):
                        if item.get(key) in (None, ''):
                            continue
                        try:
                            item[key] = round(float(item[key]) * factor, 2)
                        except (TypeError, ValueError):
                            pass
            currency = required
        else:
            customer_id = None
            customer = None
            company = 'ORA'
    tiers = load_tiers()
    tier = tier_for_request(user, clean_text(data.get('tier'), 20), customers, tiers)
    if not tier:
        return json_error('That pricing tier is not available.', 400)
    project = clean_text(data.get('project'), 200)
    new_discount, new_addon = _saved_or_company_terms(None, customer)
    if currency_changed and quote_type == 'size':
        items = _repriced_quote_items(items, tier, currency, tiers, fx_rate, _price_factor(new_addon))
    priced = expand_irregular_lines(items, load_pricing_settings()['irregular_shape_surcharge'])
    quote_id = data.get('id')
    if quote_id not in (None, ''):
        try:
            quote_id = int(quote_id)
        except (TypeError, ValueError):
            return json_error('Not found', 404)
        existing = _visible_quote(user, quote_id)
        if not existing or not can_edit_quote(user, existing):
            return json_error('That quote cannot be replaced.', 400)
        stored_tier = clean_text(existing.get('tier'), 20)
        if stored_tier in tiers:
            tier = stored_tier
        old_items = list(existing.get('items') or [])
        existing['project'] = project
        existing['customer_id'] = customer_id
        existing['company'] = company
        kept_discount, kept_addon = _saved_or_company_terms(existing, customer)
        existing['items'] = _assign_line_numbers(_repriced_quote_items(
            items, tier, currency, tiers, fx_rate, _price_factor(kept_addon),
            _effective_minimum(customer), keep_identity=True,
        ) if quote_type == 'size' else priced)
        _stamp_terms(existing, existing['items'], kept_discount, kept_addon)
        existing['currency'] = currency
        if selling_entity:
            existing['issuer'] = selling_entity
        existing['fx_rate'] = fx_rate
        existing['type'] = quote_type
        existing['tier'] = tier
        existing['updated_by'] = user.get('email') or ''
        if 'notes' in data or 'remarks' in data:
            existing['notes'] = strip_copy_history(clean_text(data.get('notes') or data.get('remarks'), 2000))
        if 'job_address' in data:
            existing['job_address'] = clean_text(data.get('job_address'), 500)
        if 'extra_charges' in data:
            existing['extra_charges'] = _copied_extras(data.get('extra_charges'))
        owner = customers.get(existing.get('customer_id') or '')
        if 'ship_province' in data:
            existing['ship_province'] = _ship_province(data.get('ship_province'), owner)
        existing.update(_canada_tax_fields(owner, existing.get('ship_province'), existing.get('issuer')))
        _record_quote_edit(existing, user, old_items)
        saved = replace_quote(quote_id, existing)
        if saved:
            _remember_igus(saved.get('items'), saved.get('date'))
        if not saved:
            return json_error('Not found', 404)
        return jsonify({'success': True, 'id': saved['id']})
    quote = {
        **quote_created_stamp(),
        'user': user.get('email'),
        'company': company,
        'customer_id': customer_id,
        'project': project,
        'job_address': clean_text(data.get('job_address'), 500),
        'items': _assign_line_numbers(_charge_saved_size_lines(priced, _effective_minimum(customer)) if quote_type == 'size' else priced),
        'currency': currency,
        'issuer': selling_entity or '',
        'fx_rate': fx_rate,
        'type': quote_type,
        'tier': tier,
    }
    if 'notes' in data or 'remarks' in data:
        quote['notes'] = strip_copy_history(clean_text(data.get('notes') or data.get('remarks'), 2000))
    _stamp_terms(quote, quote['items'], new_discount, new_addon)
    if user.get('role') == 'customer':
        quote.update(_canada_tax_fields(customer, data.get('ship_province')))
    _note_acting(quote, 'quote')
    stored = append_quote(quote)
    _remember_igus(stored.get('items'), stored.get('date'))
    return jsonify({'success': True, 'id': stored['id']})


def _quote_for_viewer(quote, user, orders=None):
    row = dict(quote)
    row.pop('copy_note', None)
    row.pop('copied_from', None)
    row['notes'] = strip_copy_history(row.get('notes') or '')
    if isinstance(row.get('remarks'), str):
        row['remarks'] = strip_copy_history(row.get('remarks'))
    items = []
    for item in row.get('items') or []:
        if isinstance(item, dict):
            item = dict(item)
            if isinstance(item.get('remarks'), str):
                item['remarks'] = strip_copy_history(item.get('remarks'))
        items.append(item)
    import documents
    row['items'] = _assign_line_numbers(documents.describe_items(items))
    for item in row['items']:
        if not isinstance(item, dict) or item.get('kind') in {'irregular_surcharge', 'dwg_creation'}:
            continue
        if not item.get('irregular_shape'):
            continue
        title, spec = documents.drawing_caption(item)
        item['drawing_title'] = title
        item['drawing_spec'] = spec
    if user.get('role') == 'customer':
        row.pop('price_addon_percent', None)
        row.pop('fx_rate', None)
    row['can_edit'] = can_edit_quote(user, quote)
    row['has_source_pdf'] = bool(row.get('source_file'))
    row.pop('source_file', None)
    row['source_filenames'] = _source_filenames(row)
    row.pop('source_files', None)
    row.update(_append_state(quote, orders))
    return row


def _visible_quote(user, quote_id):
    if not (user_has_module(user, 'quotes') or user_has_module(user, 'quote-history')):
        return None
    return next((row for row in quotes_visible_to(user, load_quotes()) if row.get('id') == quote_id), None)


def _copied_extras(raw):
    charges = []
    for row in raw or []:
        if not isinstance(row, dict):
            continue
        label = clean_text(row.get('label'), 80)
        if not label:
            continue
        try:
            amount = round(float(row.get('amount') or 0), 2)
        except (TypeError, ValueError):
            continue
        charges.append({'label': label, 'amount': amount})
    return charges


def _quote_money_total(items):
    total = 0.0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        raw = item.get('total') if item.get('total') not in (None, '') else item.get('price') or 0
        try:
            total += float(raw)
        except (TypeError, ValueError):
            continue
    return round(total, 2)


def _record_quote_edit(quote, user, old_items):
    """Keep the quote number and record who edited it, when, and which lines changed."""
    new_items = quote.get('items') or []
    number = int(quote.get('revision') or 0) + 1
    at = datetime.now(ZoneInfo('America/Los_Angeles')).replace(microsecond=0).isoformat()
    email = user.get('email') or ''
    revisions = [row for row in (quote.get('revisions') or []) if isinstance(row, dict)]
    revision = {
        'number': number,
        'at': at,
        'user': email,
        'kind': 'edit',
        'lines': _revision_lines(old_items, new_items),
        'old_total': _quote_money_total(old_items),
        'new_total': _quote_money_total(new_items),
    }
    admin = _impersonator_user()
    if admin:
        revision['note'] = _acting_sentence(admin, user)
    revisions.append(revision)
    quote['revisions'] = revisions
    quote['revision'] = number
    quote['edited_at'] = at
    quote['edited_by'] = email
    quote['updated_by'] = email


def _fill_open_sealants(spec):
    """A spacer with no sealant, or a sealant that does not fit it, gets the quote-form auto-select."""
    sealants = [item.get('name') for item in _live_materials()[2]]
    for index in (1, 2):
        spacer = spec.get(f'spacer{index}') or ''
        if not spacer:
            continue
        current = spec.get(f'sealant{index}') or ''
        suggestion = suggest_sealant(spacer, sealants)
        options = list(suggestion.get('options') or [])
        if current and current in options:
            continue
        spec[f'sealant{index}'] = suggestion.get('selected') or ''
    return spec


def _assign_line_numbers(items):
    """Glass lines are numbered 1, 2, 3… by their position. A copied number is not kept."""
    number = 1
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get('kind') in {'irregular_surcharge', 'dwg_creation'}:
            item.pop('line_number', None)
            continue
        item['line_number'] = number
        number += 1
    return items


def _repriced_quote_items(items, tier, currency, tiers, fx_rate=None, price_factor=1, minimum_sqf=0, keep_identity=False):
    """Price a copy at the current tier. Surcharge lines and drawing files are left out."""
    rows = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get('kind') in {'irregular_surcharge', 'dwg_creation'}:
            continue
        spec = item.get('spec') if isinstance(item.get('spec'), dict) else None
        if spec:
            spec = _fill_open_sealants(production.normalize_igu_spec(spec))
        if spec and spec.get('width') not in (None, '') and spec.get('height') not in (None, ''):
            stored_minimum = item.get('minimum_sqf') if 'minimum_sqf' in item else minimum_sqf
            priced = _reprice(spec, item.get('pcs'), tier, currency, tiers, fx_rate, price_factor, stored_minimum)
            copied_line = {
                'name': item.get('name') or 'Glass',
                'spec': spec,
                'irregular_shape': bool(item.get('irregular_shape')),
            }
            import documents
            label = documents.igu_name_from_spec(spec)
            if label:
                copied_line['name'] = label
            copied_line.update(_size_price_fields(priced))
            remark = with_clear_vitro_remark(
                strip_copy_history(clean_text(item.get('remarks'), 500)), spec,
            )
            if remark:
                copied_line['remarks'] = remark
            floor = production.floor_code(item)
            if floor:
                copied_line['floor'] = floor
            if keep_identity:
                for key in ('line_id', 'source_filename'):
                    if item.get(key) not in (None, ''):
                        copied_line[key] = item.get(key)
            rows.append(copied_line)
            continue
        plain = {
            'name': item.get('name') or '',
            'price': item.get('price') if item.get('price') not in (None, '') else item.get('total') or 0,
            'size': item.get('size') or '-',
            'pcs': item.get('pcs') if item.get('pcs') not in (None, '') else '-',
            'currency': currency,
        }
        if item.get('remarks'):
            remark = strip_copy_history(clean_text(item.get('remarks'), 500))
            if remark:
                plain['remarks'] = remark
        floor = production.floor_code(item)
        if floor:
            plain['floor'] = floor
        rows.append(plain)
    return expand_irregular_lines(_assign_line_numbers(rows), load_pricing_settings()['irregular_shape_surcharge'])


def _tier_for_copy(user, source, customers, tiers):
    requested = str((source or {}).get('tier') or '').strip()
    chosen = tier_for_request(user, requested, customers, tiers)
    if chosen:
        return chosen
    return tier_for_request(user, '', customers, tiers)


@app.route('/api/quotes/<int:quote_id>', methods=['GET'])
@login_required
def get_quote(quote_id):
    user = current_user()
    quote = _visible_quote(user, quote_id)
    if not quote:
        return json_error('Not found', 404)
    import documents
    if documents.sync_item_names(quote.get('items'), only_mismatch=True):
        replace_quote(quote_id, quote)
    return jsonify(_with_quote_tax(_quote_for_viewer(quote, user)))


@app.route('/api/quotes/<int:quote_id>/copy', methods=['POST'])
@login_required
def copy_quote(quote_id):
    user = current_user()
    source = _visible_quote(user, quote_id)
    if not source:
        return json_error('Not found', 404)
    customers = load_customers()
    tiers = load_tiers()
    tier = _tier_for_copy(user, source, customers, tiers)
    if not tier:
        return json_error('That pricing tier is not available.', 400)
    currency = str(source.get('currency') or 'usd').lower()
    if currency not in {'usd', 'cad'}:
        currency = 'usd'
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id')
        customer = customers.get(customer_id or '')
        if not customer or source.get('customer_id') != customer_id:
            return json_error('Not found', 404)
        company = customer.get('name') or source.get('company') or 'Customer'
        currency = _required_currency(customer)
    else:
        customer_id = source.get('customer_id')
        company = source.get('company') or 'ORA'
        owner_for_currency = customers.get(customer_id or '')
        if owner_for_currency:
            currency = _required_currency(owner_for_currency)
    fx_rate = _stored_fx(source)
    notes = strip_copy_history(clean_text(source.get('notes'), 2000))
    quote_type = source.get('type') if source.get('type') in {'sqf', 'size'} else 'sqf'
    owner = customers.get(customer_id or '')
    ship = source.get('ship_province') or ''
    copied = {
        **quote_created_stamp(),
        'user': user.get('email'),
        'company': company,
        'customer_id': customer_id,
        'project': source.get('project') or '',
        'job_address': source.get('job_address') or '',
        'notes': notes,
        'copied_from': quote_id,
        'items': _repriced_quote_items(
            source.get('items'), tier, currency, tiers, fx_rate,
            _price_factor(source.get('price_addon_percent') if 'price_addon_percent' in source else (owner or {}).get('price_addon_percent')),
        ),
        'fx_rate': fx_rate,
        'extra_charges': _copied_extras(source.get('extra_charges')),
        'currency': currency,
        'type': quote_type,
        'tier': tier,
        'status': 'draft',
    }
    if ship:
        copied['ship_province'] = ship
    copied.update(_canada_tax_fields(owner, ship))
    copy_discount, copy_addon = _saved_or_company_terms(source if 'price_addon_percent' in source or 'additional_discount_percent' in source else None, owner)
    _stamp_terms(copied, copied['items'], copy_discount, copy_addon)
    _note_acting(copied, 'quote')
    stored = append_quote(copied)
    _remember_igus(stored.get('items'), stored.get('date'))
    return jsonify({'success': True, 'id': stored['id']})


@app.route('/api/quotes/<int:quote_id>/currency', methods=['POST'])
@login_required
def change_quote_currency(quote_id):
    """Reprice a quote in the customer's currency. Staff and the quote's owner can do this."""
    user = current_user()
    quote = _visible_quote(user, quote_id)
    if not quote:
        return json_error('Not found', 404)
    if quote.get('order_id'):
        return json_error('This quote was already sent to production.', 409)
    data = json_body() or {}
    requested = clean_text(data.get('currency'), 8).lower()
    if requested not in {'usd', 'cad'}:
        return json_error('Currency must be usd or cad.', 400)
    if user.get('role') == 'customer' and quote.get('customer_id') != user.get('customer_id'):
        return json_error('Not found', 404)
    if user.get('role') != 'customer' and not _is_ora_staff(user):
        return json_error('You do not have permission to change this quote.', 403)
    customers = load_customers()
    tiers = load_tiers()
    tier = quote.get('tier') or _tier_for_copy(user, quote, customers, tiers)
    fx_rate = _stored_fx(quote)
    items = _repriced_quote_items(
        quote.get('items'), tier, requested, tiers, fx_rate, _price_factor(quote.get('price_addon_percent')),
    )
    if quote.get('type') != 'size' and str(quote.get('currency') or 'usd').lower() != requested:
        factor = _switch_factor(requested, fx_rate)
        for item in items:
            if item.get('spec'):
                continue
            for key in ('price', 'total'):
                if item.get(key) in (None, ''):
                    continue
                try:
                    item[key] = round(float(item[key]) * factor, 2)
                except (TypeError, ValueError):
                    pass
    quote['items'] = expand_irregular_lines(items, load_pricing_settings()['irregular_shape_surcharge'])
    _stamp_terms(quote, quote['items'], quote.get('additional_discount_percent'), quote.get('price_addon_percent'))
    quote['currency'] = requested
    quote['fx_rate'] = fx_rate
    saved = replace_quote(quote_id, quote)
    if not saved:
        return json_error('Not found', 404)
    return jsonify(_quote_for_viewer(saved, user))


_IMPORT_COLUMNS = ('width', 'height', 'qty', 'glass', 'spacer', 'mark')


def _catalog_names():
    glass, spacers, _sealants = _live_materials()
    return [item['name'] for item in glass], [item['name'] for item in spacers]


def _known_product(name, names):
    token = str(name or '').strip()
    if not token:
        return ''
    folded = {item.casefold(): item for item in names}
    return folded.get(token.casefold(), '')


def _import_company(user, requested):
    customers = load_customers()
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id') or ''
        customer = customers.get(customer_id)
        if not customer:
            return None, None, 'Your account is not linked to a customer.'
        return customer_id, customer, None
    customer_id = clean_text(requested, 64)
    customer = customers.get(customer_id)
    if not customer_id or not customer:
        return None, None, 'Choose a customer company.'
    return customer_id, customer, None


def _templates_visible(user, customer_id):
    rows = load_templates()
    if user.get('role') == 'customer':
        own = user.get('customer_id') or ''
        return [row for row in rows if row.get('customer_id') == own]
    if user.get('role') != 'admin':
        if not customer_id:
            return None
        return [row for row in rows if row.get('customer_id') == customer_id]
    if customer_id:
        return [row for row in rows if row.get('customer_id') == customer_id]
    return rows


def _owned_import(user, import_id):
    """Customers only reach their company's upload. Staff with Quotes can open any company import."""
    record = next((row for row in load_imports() if row.get('id') == import_id), None)
    if not record or user.get('role') == 'shop':
        return None
    if user.get('role') == 'customer' and record.get('customer_id') != user.get('customer_id'):
        return None
    return record


def _template_payload(data, existing=None):
    customer_id = clean_text(data.get('customer_id'), 64)
    if customer_id not in load_customers():
        return None, 'Choose a customer company.'
    name = clean_text(data.get('name'), 120)
    if not name:
        return None, 'Template name is required.'
    kind = clean_text(data.get('kind'), 20)
    if kind not in {'excel', 'pdf'}:
        return None, 'Template type must be excel or pdf.'
    unit = clean_text(data.get('unit') or 'auto', 10)
    if unit not in {'auto', 'mm', 'in'}:
        return None, 'Unit must be auto, mm, or in.'
    try:
        header_row = int(data.get('header_row') or 1)
    except (TypeError, ValueError):
        return None, 'Header row must be a number.'
    if header_row < 1 or header_row > 100:
        return None, 'Header row must be between 1 and 100.'
    incoming = data.get('columns') if isinstance(data.get('columns'), dict) else {}
    columns = {key: clean_text(incoming.get(key), 80) for key in _IMPORT_COLUMNS}
    pdf_mode = clean_text(data.get('pdf_mode') or 'table', 20)
    if pdf_mode not in {'table', 'regex'}:
        return None, 'PDF mode must be table or regex.'
    pattern = str(data.get('line_pattern') or '')[:300]
    if kind == 'pdf' and pdf_mode == 'regex':
        if not pattern:
            return None, 'A PDF line pattern is required.'
    else:
        for key in ('width', 'height', 'qty', 'glass'):
            if not columns[key]:
                return None, 'Map the width, height, quantity, and glass columns.'
    sheet = clean_text(data.get('sheet'), 80)
    if sheet.casefold() == 'first sheet if blank':
        sheet = ''
    record = {
        'customer_id': customer_id,
        'name': name,
        'kind': kind,
        'unit': unit,
        'match': clean_text(data.get('match'), 80),
        'sheet': sheet,
        'header_row': header_row,
        'columns': columns,
        'pdf_mode': pdf_mode,
        'line_pattern': pattern if kind == 'pdf' else '',
        'active': data.get('active', True) is not False,
    }
    if existing:
        record['id'] = existing.get('id')
    return record, None


def _trim_num(value):
    number = round(float(value), 4)
    if number == int(number):
        return str(int(number))
    text = f'{number:.4f}'.rstrip('0').rstrip('.')
    return text


def _import_spec(line):
    sealants = _live_materials()[2]
    if line.get('igu'):
        glasses = [
            line.get('glass_product') or '',
            line.get('glass2_product') or '',
            line.get('glass3_product') or '',
        ]
        spacers = [line.get('spacer_product') or '', line.get('spacer2_product') or '']
        lites = line.get('lites') if isinstance(line.get('lites'), list) else []
        spec = {
            'width': line.get('width'),
            'height': line.get('height'),
            'unit': 'in',
            'argon': bool(line.get('argon')),
        }
        for index in range(3):
            glass = glasses[index]
            temper = 'n/a'
            if index < len(lites) and isinstance(lites[index], dict) and lites[index].get('temper') in {'yes', 'n/a'}:
                temper = lites[index]['temper']
            spec[f'glass{index + 1}'] = glass
            spec[f'temper{index + 1}'] = temper if glass else 'n/a'
            spacer = spacers[index] if index < 2 else ''
            spec[f'spacer{index + 1}'] = spacer
            spec[f'sealant{index + 1}'] = suggest_sealant(spacer, sealants).get('selected') or '' if spacer else ''
        return spec
    spacer = line.get('spacer_product') or ''
    sealant = ''
    if spacer:
        sealant = suggest_sealant(spacer, sealants).get('selected') or ''
    return {
        'glass1': line.get('glass_product') or '',
        'temper1': _line_temper(line, 0),
        'spacer1': spacer,
        'sealant1': sealant,
        'glass2': '',
        'temper2': 'n/a',
        'spacer2': '',
        'sealant2': '',
        'glass3': '',
        'temper3': 'n/a',
        'width': line.get('width'),
        'height': line.get('height'),
        'unit': 'in',
    }


def _line_temper(line, index):
    lites = line.get('lites') if isinstance(line.get('lites'), list) else []
    if index < len(lites) and isinstance(lites[index], dict) and lites[index].get('temper') in {'yes', 'n/a'}:
        return lites[index]['temper']
    posted = line.get(f'temper{index + 1}')
    if posted in {'yes', 'n/a'}:
        return posted
    return 'n/a'


def _temper_flag(value):
    if isinstance(value, str) and value.strip().lower() in {'yes', 'tempered', 'true', '1'}:
        return 'yes'
    return 'n/a'


def _truthy_flag(value):
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes', 'argon', 'igu'}
    return bool(value)


def _glass_choice(value, glass_names, spacer_names):
    """A saved match is a product name, or a single tempered lite, or a double/triple IGU."""
    if isinstance(value, str):
        return _known_product(value, glass_names)
    if not isinstance(value, dict):
        return ''
    glass = _known_product(value.get('glass') or value.get('glass_product'), glass_names)
    wants_igu = _truthy_flag(value.get('igu')) or bool(
        value.get('glass2') or value.get('glass2_product') or value.get('panes')
    )
    if not wants_igu:
        if not glass:
            return ''
        temper = _temper_flag(value.get('temper1') if 'temper1' in value else value.get('temper'))
        if temper != 'yes':
            return glass
        return {'igu': False, 'glass': glass, 'temper1': 'yes'}
    try:
        panes = int(value.get('panes') or 2)
    except (TypeError, ValueError):
        panes = 2
    if any(value.get(key) for key in ('glass3', 'glass3_product', 'spacer2', 'spacer2_product')):
        panes = max(panes, 3)
    panes = 3 if panes >= 3 else 2
    glass2 = _known_product(value.get('glass2') or value.get('glass2_product'), glass_names)
    spacer = _known_product(value.get('spacer') or value.get('spacer_product'), spacer_names)
    if not glass or not glass2 or not spacer:
        return ''
    choice = {
        'igu': True,
        'panes': panes,
        'argon': _truthy_flag(value.get('argon')),
        'glass': glass,
        'temper1': _temper_flag(value.get('temper1')),
        'glass2': glass2,
        'temper2': _temper_flag(value.get('temper2')),
        'glass3': '',
        'temper3': 'n/a',
        'spacer': spacer,
        'spacer2': '',
    }
    if panes >= 3:
        glass3 = _known_product(value.get('glass3') or value.get('glass3_product'), glass_names)
        spacer2 = _known_product(value.get('spacer2') or value.get('spacer2_product'), spacer_names)
        if not glass3 or not spacer2:
            return ''
        choice['glass3'] = glass3
        choice['temper3'] = _temper_flag(value.get('temper3'))
        choice['spacer2'] = spacer2
    return choice


def _remember_glass(target, pairs, glass_names, spacer_names):
    for source, product in (pairs or {}).items():
        choice = _glass_choice(product, glass_names, spacer_names)
        if source and choice:
            target[str(source).casefold()] = choice


def _apply_glass_choice(line, choice, sealants):
    if isinstance(choice, str):
        choice = {'igu': False, 'glass': choice, 'temper1': 'n/a'}
    if not choice.get('igu'):
        line['igu'] = False
        line['panes'] = 1
        line['argon'] = False
        line['glass_product'] = choice.get('glass') or ''
        line['glass2_product'] = ''
        line['glass3_product'] = ''
        line['spacer2_product'] = ''
        line['temper1'] = choice.get('temper1') or 'n/a'
        line['lites'] = [{'product': line['glass_product'], 'temper': line['temper1']}]
        return
    panes = 3 if int(choice.get('panes') or 2) >= 3 else 2
    line['igu'] = True
    line['panes'] = panes
    line['argon'] = bool(choice.get('argon'))
    line['glass_product'] = choice.get('glass') or ''
    line['glass2_product'] = choice.get('glass2') or ''
    line['glass3_product'] = choice.get('glass3') or '' if panes >= 3 else ''
    line['spacer_product'] = choice.get('spacer') or ''
    line['spacer2_product'] = choice.get('spacer2') or '' if panes >= 3 else ''
    products = [line['glass_product'], line['glass2_product'], line['glass3_product']]
    tempers = [
        choice.get('temper1') if choice.get('temper1') in {'yes', 'n/a'} else 'n/a',
        choice.get('temper2') if choice.get('temper2') in {'yes', 'n/a'} else 'n/a',
        choice.get('temper3') if choice.get('temper3') in {'yes', 'n/a'} else 'n/a',
    ]
    line['lites'] = [
        {'product': products[index], 'temper': tempers[index]}
        for index in range(panes)
    ]
    line['temper1'] = tempers[0]
    line['temper2'] = tempers[1] if panes > 1 else 'n/a'
    line['temper3'] = tempers[2] if panes > 2 else 'n/a'
    line['sealant'] = suggest_sealant(line['spacer_product'], sealants).get('selected') or '' if line['spacer_product'] else ''
    line['sealant2'] = suggest_sealant(line['spacer2_product'], sealants).get('selected') or '' if line['spacer2_product'] else ''


def _price_import_line(line, tier, currency, fx_rate=None):
    line['price_sqf'] = None
    line['price_pc'] = None
    line['sqf'] = None
    line['total'] = None
    if line.get('errors') or not line.get('glass_product') or not line.get('width') or not line.get('height') or not line.get('qty'):
        return
    if line.get('igu') and (not line.get('glass2_product') or not line.get('spacer_product')):
        return
    if line.get('igu') and int(line.get('panes') or 2) >= 3 and (not line.get('glass3_product') or not line.get('spacer2_product')):
        return
    priced = _reprice(_import_spec(line), line.get('qty'), tier, currency, load_tiers(), fx_rate)
    line.update(priced)


def _apply_saved_mappings(parsed, customer_id, tier, currency, extra_glass=None, extra_spacer=None):
    glass_names, spacer_names = _catalog_names()
    saved = company_mappings(customer_id)
    glass_map = {}
    spacer_map = {}
    _remember_glass(glass_map, saved.get('glass'), glass_names, spacer_names)
    _remember_glass(glass_map, extra_glass, glass_names, spacer_names)
    for source, product in (saved.get('spacer') or {}).items():
        known = _known_product(product, spacer_names)
        if source and known:
            spacer_map[str(source).casefold()] = known
    for source, product in (extra_spacer or {}).items():
        known = _known_product(product, spacer_names)
        if source and known:
            spacer_map[str(source).casefold()] = known
    exact_glass = {name.casefold(): name for name in glass_names}
    exact_spacer = {name.casefold(): name for name in spacer_names}
    aliases = orgadata_import.aliases_for(customer_id)
    glass_aliases = dict(aliases.get('glass') or {})
    spacer_aliases = dict(aliases.get('spacer') or {})
    for source, product in glass_map.items():
        if isinstance(product, str):
            glass_aliases.setdefault(orgadata_import.glass_alias_key(source), product)
    sealants = _live_materials()[2]
    unmatched_glass = []
    unmatched_spacer = []
    for line in parsed.get('lines') or []:
        if line.get('width') in (None, 0) and line.get('height') in (None, 0):
            continue
        errors = [error for error in (line.get('errors') or []) if not str(error).startswith('Unmatched') and not str(error).startswith('Choose an ERP')]
        raw_glass = line.get('glass_name') or ''
        build = orgadata_import.match_igu_description(
            raw_glass, glass_names, spacer_names, {'glass': glass_aliases, 'spacer': spacer_aliases},
        ) if raw_glass else None
        if build:
            line['igu'] = True
            line['argon'] = bool(build.get('argon'))
            line['lites'] = build.get('lites') or []
            line['spacers'] = build.get('spacers') or []
            line['panes'] = len(line['lites'])
            line['glass_product'] = line['lites'][0].get('product') if line['lites'] else ''
            line['glass2_product'] = line['lites'][1].get('product') if len(line['lites']) > 1 else ''
            line['glass3_product'] = line['lites'][2].get('product') if len(line['lites']) > 2 else ''
            line['spacer_product'] = line['spacers'][0].get('product') if line['spacers'] else ''
            line['spacer2_product'] = line['spacers'][1].get('product') if len(line['spacers']) > 1 else ''
            line['sealant'] = suggest_sealant(line['spacer_product'], sealants).get('selected') or '' if line['spacer_product'] else ''
            line['sealant2'] = suggest_sealant(line['spacer2_product'], sealants).get('selected') or '' if line['spacer2_product'] else ''
            if build.get('warnings'):
                errors.extend(build['warnings'])
            line['errors'] = errors
            _price_import_line(line, tier, currency)
            _note_import_clear_vitro(line)
            continue
        choice = glass_map.get(raw_glass.casefold()) or exact_glass.get(raw_glass.casefold(), '') if raw_glass else ''
        if choice:
            _apply_glass_choice(line, choice, sealants)
            if line.get('igu'):
                line['errors'] = errors
                _price_import_line(line, tier, currency)
                _note_import_clear_vitro(line)
                continue
        else:
            line['igu'] = False
            line['panes'] = 1
            line['argon'] = False
            line['glass_product'] = ''
            line['glass2_product'] = ''
            line['glass3_product'] = ''
            line['spacer2_product'] = ''
            line['lites'] = []
            if raw_glass:
                errors.append('Unmatched glass')
                if raw_glass not in unmatched_glass:
                    unmatched_glass.append(raw_glass)
        raw_spacer = line.get('spacer_name') or ''
        if raw_spacer:
            spacer = spacer_map.get(raw_spacer.casefold()) or exact_spacer.get(raw_spacer.casefold(), '')
            line['spacer_product'] = spacer or ''
            if not spacer:
                errors.append('Unmatched spacer')
                if raw_spacer not in unmatched_spacer:
                    unmatched_spacer.append(raw_spacer)
        else:
            line['spacer_product'] = ''
        line['errors'] = errors
        _price_import_line(line, tier, currency)
        _note_import_clear_vitro(line)
    return unmatched_glass, unmatched_spacer


def _note_import_clear_vitro(line):
    """Flag a spreadsheet or CSV line whose regular clear does not fit the sheet."""
    from quoting import CLEAR_VITRO_REQUIRED, clear_vitro_switch_needed
    spec = _import_spec(line)
    line['clear_vitro_note'] = CLEAR_VITRO_REQUIRED if clear_vitro_switch_needed(spec) else ''


def _import_tier(user, requested):
    tiers = load_tiers()
    tier = tier_for_request(user, clean_text(requested, 20), load_customers(), tiers)
    return tier


def _present_import(record, template, user, currency='usd', extra_glass=None, extra_spacer=None, tier_requested=''):
    currency = currency if currency in {'usd', 'cad'} else 'usd'
    tier = _import_tier(user, tier_requested)
    if not tier:
        return {'id': record['id'], 'status': 'failed', 'error': 'That pricing tier is not available.', 'lines': [], 'currency': currency, 'tier': ''}
    path = upload_abspath(record.get('stored'))
    if not path:
        record['status'] = 'failed'
        replace_import(record['id'], record)
        return {'id': record['id'], 'status': 'failed', 'error': 'The uploaded file is missing.', 'lines': [], 'currency': currency, 'tier': tier}
    ext = os.path.splitext(path)[1].lower().lstrip('.')
    try:
        parsed = parse_upload(path, ext, template)
    except OrderImportError as exc:
        record['status'] = 'failed'
        record['template_id'] = template.get('id')
        replace_import(record['id'], record)
        return {
            'id': record['id'],
            'status': 'failed',
            'error': str(exc),
            'lines': [],
            'looks_wrong': True,
            'template': public_template(template),
            'currency': currency,
            'tier': tier or '',
        }
    unmatched_glass, unmatched_spacer = _apply_saved_mappings(
        parsed, record.get('customer_id'), tier, currency, extra_glass, extra_spacer,
    )
    igu_open = any(line.get('igu') and line.get('errors') for line in parsed.get('lines') or [])
    if parsed.get('error') or parsed.get('looks_wrong'):
        status = 'needs_review'
    elif unmatched_glass or unmatched_spacer or igu_open:
        status = 'needs_mapping'
    else:
        status = 'preview'
    record['status'] = status
    record['template_id'] = template.get('id')
    replace_import(record['id'], record)
    return {
        'id': record['id'],
        'status': status,
        'error': parsed.get('error') or '',
        'looks_wrong': bool(parsed.get('looks_wrong')),
        'unit_used': parsed.get('unit_used') or 'in',
        'template': public_template(template),
        'lines': parsed.get('lines') or [],
        'unmatched_glass': unmatched_glass,
        'unmatched_spacer': unmatched_spacer,
        'currency': currency,
        'tier': tier or '',
        'company': record.get('company') or '',
        'filename': record.get('filename') or '',
        'acting_label': record.get('acting_label') or '',
        'by_admin': bool(record.get('by_admin')),
    }


def _find_template(template_id, customer_id):
    return next(
        (row for row in load_templates() if row.get('id') == template_id and row.get('customer_id') == customer_id),
        None,
    )


@app.route('/api/order-templates', methods=['GET'])
@module_required('quotes')
def list_order_templates():
    user = current_user()
    customer_id = user.get('customer_id') if user.get('role') == 'customer' else clean_text(request.args.get('customer_id'), 64)
    if user.get('role') not in {'admin', 'customer'} and not customer_id:
        return json_error('Choose a customer company.', 400)
    rows = _templates_visible(user, customer_id)
    response = jsonify([public_template(row) for row in rows])
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/order-templates', methods=['POST'])
@admin_required
def create_order_template():
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    record, error = _template_payload(data)
    if error:
        return json_error(error, 400)
    rows = load_templates()
    record['id'] = max([int(row.get('id') or 0) for row in rows] or [0]) + 1
    rows.append(record)
    save_templates(rows)
    return jsonify(public_template(record))


@app.route('/api/order-templates/<int:template_id>', methods=['PUT'])
@admin_required
def update_order_template(template_id):
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    rows = load_templates()
    existing = next((row for row in rows if row.get('id') == template_id), None)
    if not existing:
        return json_error('Not found', 404)
    record, error = _template_payload(data, existing)
    if error:
        return json_error(error, 400)
    for index, row in enumerate(rows):
        if row.get('id') == template_id:
            rows[index] = record
    save_templates(rows)
    return jsonify(public_template(record))


@app.route('/api/order-templates/<int:template_id>', methods=['DELETE'])
@admin_required
def delete_order_template(template_id):
    rows = [row for row in load_templates() if row.get('id') != template_id]
    if len(rows) == len(load_templates()):
        return json_error('Not found', 404)
    save_templates(rows)
    return jsonify({'success': True})


@app.route('/api/order-templates/preview', methods=['POST'])
@admin_required
def preview_order_template():
    raw = request.form.get('template') or ''
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return json_error('Template details must be JSON.', 400)
    if not isinstance(data, dict):
        return json_error('Template details must be JSON.', 400)
    record, error = _template_payload(data)
    if error:
        return json_error(error, 400)
    request_id = clean_text(request.form.get('request_id'), 20)
    filename = 'sample'
    temp_path = None
    try:
        if request_id:
            found = next((row for row in load_requests() if str(row.get('id')) == request_id), None)
            if not found:
                return json_error('That template request was not found.', 404)
            path = upload_abspath(found.get('stored'))
            filename = found.get('filename') or filename
            if not path:
                return json_error('The sample file is missing.', 404)
            ext = os.path.splitext(path)[1].lower().lstrip('.')
        else:
            upload = request.files.get('file')
            if not upload or not upload.filename:
                return json_error('Choose a sample file.', 400)
            payload = upload.read(9 * 1024 * 1024)
            _kind, ext = check_upload(upload.filename, payload)
            filename = safe_filename(upload.filename)
            fd, temp_path = tempfile.mkstemp(suffix='.' + ext)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(payload)
            path = temp_path
        parsed = parse_upload(path, ext, record)
    except OrderImportError as exc:
        return jsonify({'status': 'failed', 'error': str(exc), 'lines': [], 'looks_wrong': True})
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
    return jsonify({
        'status': 'needs_review' if parsed.get('looks_wrong') or parsed.get('error') else 'preview',
        'error': parsed.get('error') or '',
        'looks_wrong': bool(parsed.get('looks_wrong')),
        'unit_used': parsed.get('unit_used') or 'in',
        'filename': filename,
        'lines': parsed.get('lines') or [],
    })


@app.route('/api/order-mappings', methods=['GET'])
@module_required('quotes')
def list_order_mappings():
    user = current_user()
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id') or ''
    else:
        customer_id = clean_text(request.args.get('customer_id'), 64)
        if not customer_id:
            return json_error('Choose a customer company.', 400)
        if customer_id not in load_customers():
            return json_error('Unknown customer.', 404)
    if user.get('role') == 'customer' and not customer_id:
        return json_error('Your account is not linked to a customer.', 400)
    return jsonify(company_mappings(customer_id))


@app.route('/api/order-imports', methods=['GET'])
@module_required('quotes')
def list_order_imports():
    user = current_user()
    customer_id = user.get('customer_id') if user.get('role') == 'customer' else clean_text(request.args.get('customer_id'), 64)
    if user.get('role') != 'admin' and not customer_id:
        return json_error('Choose a customer company.', 400)
    rows = []
    for row in load_imports():
        if user.get('role') == 'customer' and row.get('customer_id') != customer_id:
            continue
        if user.get('role') != 'admin' and user.get('role') != 'customer' and row.get('customer_id') != customer_id:
            continue
        if user.get('role') == 'admin' and customer_id and row.get('customer_id') != customer_id:
            continue
        rows.append({
            'id': row.get('id'),
            'customer_id': row.get('customer_id') or '',
            'company': row.get('company') or '',
            'filename': row.get('filename') or '',
            'status': row.get('status') or '',
            'created_at': row.get('created_at') or '',
            'user': row.get('user') or '',
        })
    return jsonify(rows)


@app.route('/api/order-imports', methods=['POST'])
@module_required('quotes')
def create_order_import():
    user = current_user()
    upload = request.files.get('file')
    if not upload or not upload.filename:
        return json_error('Choose a file.', 400)
    payload = upload.read(9 * 1024 * 1024)
    try:
        check_upload(upload.filename, payload)
    except OrderImportError as exc:
        return json_error(str(exc), 400)
    customer_id, customer, error = _import_company(user, request.form.get('customer_id'))
    if error:
        return json_error(error, 400)
    stored = store_upload(upload.filename, payload)
    record = {
        'customer_id': customer_id,
        'company': customer.get('name') or '',
        'user': user.get('email'),
        'filename': safe_filename(upload.filename),
        'stored': stored,
        'status': 'uploaded',
        'template_id': None,
        'project': clean_text(request.form.get('project'), 200),
    }
    _note_acting(record, 'import')
    record = add_import(record)
    templates = [row for row in load_templates() if row.get('customer_id') == customer_id and row.get('active', True)]
    requested = clean_text(request.form.get('template_id'), 20)
    currency = clean_text(request.form.get('currency') or 'usd', 8).lower()
    if requested:
        template = next((row for row in templates if str(row.get('id')) == requested), None)
        if not template:
            return json_error('That template is not for this company.', 400)
        return jsonify(_present_import(record, template, user, currency))
    path = upload_abspath(stored)
    ext = os.path.splitext(path)[1].lower().lstrip('.')
    chosen, options, reason = choose_template(templates, upload.filename, ext, path)
    if reason == 'needs_template':
        record['status'] = 'needs_template'
        replace_import(record['id'], record)
        return jsonify({
            'id': record['id'], 'status': 'needs_template', 'templates': [], 'lines': [],
            'company': record['company'], 'filename': record['filename'],
            'acting_label': record.get('acting_label') or '', 'by_admin': bool(record.get('by_admin')),
        })
    if reason == 'choose':
        record['status'] = 'choose_template'
        replace_import(record['id'], record)
        return jsonify({
            'id': record['id'],
            'status': 'choose_template',
            'templates': [public_template(row) for row in options],
            'lines': [],
            'company': record['company'],
            'filename': record['filename'],
            'acting_label': record.get('acting_label') or '',
            'by_admin': bool(record.get('by_admin')),
        })
    return jsonify(_present_import(record, chosen, user, currency))


@app.route('/api/order-imports/<int:import_id>/parse', methods=['POST'])
@module_required('quotes')
def parse_order_import(import_id):
    user = current_user()
    record = _owned_import(user, import_id)
    if not record:
        return json_error('Not found', 404)
    data = json_body() or {}
    template = _find_template(int(data.get('template_id') or 0), record.get('customer_id'))
    if not template:
        return json_error('Choose a template for this company.', 400)
    currency = clean_text(data.get('currency') or 'usd', 8).lower()
    return jsonify(_present_import(record, template, user, currency, tier_requested=data.get('tier')))


@app.route('/api/order-imports/<int:import_id>/map', methods=['POST'])
@module_required('quotes')
def map_order_import(import_id):
    user = current_user()
    record = _owned_import(user, import_id)
    if not record:
        return json_error('Not found', 404)
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    template = _find_template(int(record.get('template_id') or 0), record.get('customer_id'))
    if not template:
        return json_error('Choose a template before matching names.', 400)
    glass_names, spacer_names = _catalog_names()
    glass = data.get('glass') if isinstance(data.get('glass'), dict) else {}
    spacer = data.get('spacer') if isinstance(data.get('spacer'), dict) else {}
    valid_glass = {str(source): _glass_choice(product, glass_names, spacer_names) for source, product in glass.items()}
    valid_spacer = {str(source): _known_product(product, spacer_names) for source, product in spacer.items()}
    if any(source and not product for source, product in list(valid_glass.items()) + list(valid_spacer.items())):
        return json_error('Each name has to match one of our products.', 400)
    if data.get('remember', True):
        remember_mappings(record.get('customer_id'), valid_glass, valid_spacer)
        extra_glass, extra_spacer = None, None
    else:
        extra_glass, extra_spacer = valid_glass, valid_spacer
    currency = clean_text(data.get('currency') or 'usd', 8).lower()
    return jsonify(_present_import(record, template, user, currency, extra_glass, extra_spacer, data.get('tier')))


def _normalize_import_lines(raw_lines):
    if not isinstance(raw_lines, list) or not raw_lines or len(raw_lines) > 200:
        return None, 'Add at least one line, and no more than 200.'
    glass_names, spacer_names = _catalog_names()
    lines = []
    blocked = False
    for raw in raw_lines:
        if not isinstance(raw, dict):
            return None, 'Each line must be an object.'
        errors = []
        try:
            width = round(float(raw.get('width')), 4)
            height = round(float(raw.get('height')), 4)
        except (TypeError, ValueError):
            width = height = 0
        if width <= 0 or height <= 0 or width > 300 or height > 300:
            errors.append('Size must be a positive number of inches.')
        try:
            qty = int(raw.get('qty'))
        except (TypeError, ValueError):
            qty = 0
        if qty < 1 or qty > 10000:
            errors.append('Quantity must be a whole number.')
        glass_name = clean_text(raw.get('glass_name'), 500)
        parsed_igu = orgadata_import.parse_igu_description(glass_name)
        igu = bool(raw.get('igu')) or bool(parsed_igu)
        glass = _known_product(raw.get('glass_product'), glass_names)
        if not glass:
            errors.append('Choose one of our glass products.')
        spacer_raw = raw.get('spacer_product') or ''
        spacer = _known_product(spacer_raw, spacer_names) if spacer_raw else ''
        if spacer_raw and not spacer:
            errors.append('Choose one of our spacers.')
        glass2 = _known_product(raw.get('glass2_product'), glass_names) if raw.get('glass2_product') else ''
        glass3 = _known_product(raw.get('glass3_product'), glass_names) if raw.get('glass3_product') else ''
        spacer2 = _known_product(raw.get('spacer2_product'), spacer_names) if raw.get('spacer2_product') else ''
        if parsed_igu:
            panes = len(parsed_igu['lites'])
        else:
            try:
                posted_panes = int(raw.get('panes') or 0)
            except (TypeError, ValueError):
                posted_panes = 0
            panes = 3 if glass3 or spacer2 or posted_panes >= 3 else 2
        if igu:
            if not glass2:
                errors.append('Choose the middle glass.' if panes >= 3 else 'Choose the inner glass.')
            if not spacer:
                errors.append('Choose a spacer.')
            if panes >= 3 and not glass3:
                errors.append('Choose the inner glass.')
            if panes >= 3 and not spacer2:
                errors.append('Choose the second spacer.')
        if errors:
            blocked = True
        argon = raw.get('argon')
        if isinstance(argon, str):
            argon = argon.lower() in {'1', 'true', 'yes', 'argon'}
        elif argon is None and parsed_igu:
            argon = parsed_igu.get('argon')
        lites = []
        if igu:
            products = [glass, glass2, glass3]
            count = panes if panes >= 2 else 2
            for index in range(count):
                posted = raw.get(f'temper{index + 1}')
                if posted in {'yes', 'n/a'}:
                    temper = posted
                elif parsed_igu:
                    temper = 'yes' if parsed_igu.get('tempered') else 'n/a'
                else:
                    temper = 'n/a'
                source = ''
                thickness = None
                if parsed_igu and index < len(parsed_igu.get('lites') or []):
                    source = parsed_igu['lites'][index].get('source') or ''
                    thickness = parsed_igu['lites'][index].get('thickness_mm')
                lites.append({
                    'source': source,
                    'thickness_mm': thickness,
                    'product': products[index] if index < len(products) else '',
                    'temper': temper,
                })
        else:
            posted = raw.get('temper1')
            lites = [{'product': glass, 'temper': posted if posted in {'yes', 'n/a'} else 'n/a'}]
        line = {
            'mark': clean_text(raw.get('mark'), 80),
            'width': width,
            'height': height,
            'unit': 'in',
            'qty': qty,
            'glass_name': glass_name,
            'spacer_name': clean_text(raw.get('spacer_name'), 200),
            'glass_product': glass,
            'glass2_product': glass2,
            'glass3_product': glass3,
            'spacer_product': spacer,
            'spacer2_product': spacer2,
            'igu': igu,
            'panes': panes if igu else 1,
            'argon': bool(argon),
            'lites': lites,
            'irregular_shape': bool(raw.get('irregular_shape') or raw.get('irregular')),
            'errors': errors,
        }
        lines.append(line)
    if blocked:
        return lines, 'Fix the highlighted lines before creating the quote.'
    return lines, None


@app.route('/api/order-imports/<int:import_id>/quote', methods=['POST'])
@module_required('quotes')
def quote_from_import(import_id):
    user = current_user()
    record = _owned_import(user, import_id)
    if not record:
        return json_error('Not found', 404)
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    lines, error = _normalize_import_lines(data.get('lines'))
    if error:
        return json_error(error, 400)
    currency = clean_text(data.get('currency') or 'usd', 8).lower()
    if currency not in {'usd', 'cad'}:
        return json_error('Currency must be usd or cad.', 400)
    tier = _import_tier(user, data.get('tier'))
    if not tier:
        return json_error('That pricing tier is not available.', 400)
    fx_rate, _fx_effective = _current_fx()
    items = []
    for line in lines:
        _price_import_line(line, tier, currency, fx_rate)
        spec = _import_spec(line)
        size = f"{_trim_num(line['width'])} x {_trim_num(line['height'])} in"
        makeup = production.makeup_from_spec(spec) if line.get('igu') else ''
        if makeup and not line.get('argon'):
            makeup = makeup.replace(' with Argon', '')
        if makeup:
            parts = [line.get('mark') or '', makeup, size]
        else:
            parts = [line.get('mark') or '', line.get('glass_product') or '']
            if line.get('spacer_product'):
                parts.append(line['spacer_product'])
            parts.append(size)
        item = {
            'name': ' - '.join(part for part in parts if part),
            'sqf': line.get('sqf'),
            'price_sqf': line.get('price_sqf'),
            'price_pc': line.get('price_pc'),
            'total': line.get('total'),
            'pcs': line.get('qty'),
            'spec': spec,
            'floor': line.get('mark') or '',
            'source_glass': line.get('glass_name') or '',
            'irregular_shape': bool(line.get('irregular_shape') or line.get('irregular')),
        }
        remark = with_clear_vitro_remark('', spec)
        if remark:
            item['remarks'] = remark
        items.append(item)
    if user.get('role') == 'customer':
        company = record.get('company') or 'Customer'
        customer_id = record.get('customer_id')
    else:
        company = record.get('company') or 'ORA'
        customer_id = record.get('customer_id')
    quote = {
        **quote_created_stamp(),
        'user': user.get('email'),
        'company': company,
        'customer_id': customer_id,
        'project': clean_text(data.get('project') or record.get('project'), 200),
        'items': items,
        'currency': currency,
        'fx_rate': fx_rate,
        'type': 'size',
        'tier': tier,
        'import_id': record.get('id'),
    }
    quote['items'] = expand_irregular_lines(quote['items'], load_pricing_settings()['irregular_shape_surcharge'])
    filename = record.get('filename') or ''
    _stamp_import_lines(quote['items'], filename)
    quote['import_kind'] = 'order'
    quote['import_template_id'] = record.get('template_id')
    quote['source_filename'] = filename
    quote['source_files'] = [{'filename': filename, 'stored': record.get('stored') or ''}]
    _note_acting(quote, 'import')
    stored = append_quote(quote)
    _remember_igus(stored.get('items'), stored.get('date'))
    record['status'] = 'quoted'
    record['quote_id'] = stored['id']
    replace_import(record['id'], record)
    return jsonify({'success': True, 'id': stored['id'], 'items': items, 'tier': tier, 'currency': currency})


@app.route('/api/order-imports/<int:import_id>/request', methods=['POST'])
@module_required('quotes')
def request_order_template(import_id):
    user = current_user()
    record = _owned_import(user, import_id)
    if not record:
        return json_error('Not found', 404)
    data = json_body() or {}
    note = clean_text(data.get('note'), 2000)
    created = add_request({
        'import_id': record.get('id'),
        'customer_id': record.get('customer_id'),
        'company': record.get('company') or '',
        'user': user.get('email'),
        'filename': record.get('filename') or '',
        'stored': record.get('stored') or '',
        'note': note,
    })
    record['status'] = 'requested'
    record['request_id'] = created['id']
    replace_import(record['id'], record)
    return jsonify(public_request(created))


@app.route('/api/order-template-requests', methods=['GET'])
@admin_required
def list_template_requests():
    return jsonify([public_request(row) for row in load_requests()])


@app.route('/api/order-template-requests/<int:request_id>/file', methods=['GET'])
@admin_required
def download_template_request(request_id):
    found = next((row for row in load_requests() if row.get('id') == request_id), None)
    if not found:
        return json_error('Not found', 404)
    path = upload_abspath(found.get('stored'))
    if not path:
        return json_error('The sample file is missing.', 404)
    return send_file(path, as_attachment=True, download_name=found.get('filename') or 'order')


@app.route('/api/order-template-requests/<int:request_id>/done', methods=['POST'])
@admin_required
def finish_template_request(request_id):
    rows = load_requests()
    found = None
    for row in rows:
        if row.get('id') == request_id:
            row['status'] = 'done'
            row['done_by'] = current_user().get('email')
            found = row
    if not found:
        return json_error('Not found', 404)
    save_requests(rows)
    return jsonify(public_request(found))


def _orgadata_owned(user, import_id):
    record = next((row for row in orgadata_import.load_imports() if row.get('id') == import_id), None)
    if not record or user.get('role') == 'shop':
        return None
    if user.get('role') == 'customer':
        if record.get('customer_id') != user.get('customer_id'):
            return None
        if record.get('user') != user.get('email') and customer_subrole(user) != 'management':
            return None
    return record


def _orgadata_choose_customer(user, requested, sender):
    customers = load_customers()
    matches = orgadata_import.matching_customers(sender, customers)
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id') or ''
        customer = customers.get(customer_id)
        if not customer:
            return '', None, matches, 'Your account is not linked to a customer.'
        return customer_id, customer, matches, ''
    customer_id = clean_text(requested, 64)
    if customer_id:
        customer = customers.get(customer_id)
        if not customer:
            return '', None, matches, 'Unknown customer.'
        return customer_id, customer, matches, ''
    if len(matches) == 1:
        return matches[0], customers.get(matches[0]), matches, ''
    return '', None, matches, ''


def _orgadata_apply_edits(mapped, edits, glass_names, spacer_names):
    sealant_names = [item.get('name') for item in _live_materials()[2]]
    if not isinstance(edits, dict):
        return mapped
    for key, limit in (('project', 200), ('po', 80), ('contact', 200), ('reference_date', 10)):
        if key in edits:
            mapped[key] = clean_text(edits.get(key), limit)
    incoming_blocks = edits.get('blocks') if isinstance(edits.get('blocks'), list) else []
    for index, incoming in enumerate(incoming_blocks):
        if index >= len(mapped.get('blocks') or []) or not isinstance(incoming, dict):
            continue
        block = mapped['blocks'][index]
        for field, limit in (('name', 500), ('configuration', 80), ('thickness', 80), ('spacer_source', 80)):
            if field in incoming:
                block[field] = clean_text(incoming.get(field), limit)
        lites_in = incoming.get('lites') if isinstance(incoming.get('lites'), list) else []
        for lite_index, lite_in in enumerate(lites_in):
            if lite_index >= len(block.get('lites') or []) or not isinstance(lite_in, dict):
                continue
            lite = block['lites'][lite_index]
            if 'product' in lite_in:
                lite['product'] = _known_product(lite_in.get('product'), glass_names)
                lite['matched'] = bool(lite['product'])
            if lite_in.get('temper') in {'yes', 'n/a'}:
                lite['temper'] = lite_in.get('temper')
        spacers_in = incoming.get('spacers') if isinstance(incoming.get('spacers'), list) else []
        for spacer_index, spacer_in in enumerate(spacers_in):
            if spacer_index >= len(block.get('spacers') or []) or not isinstance(spacer_in, dict):
                continue
            spacer = block['spacers'][spacer_index]
            if 'product' in spacer_in:
                spacer['product'] = _known_product(spacer_in.get('product'), spacer_names)
                spacer['matched'] = bool(spacer['product'])
            if 'sealant' in spacer_in:
                spacer['sealant'] = _known_product(spacer_in.get('sealant'), sealant_names)
    incoming_lines = edits.get('lines') if isinstance(edits.get('lines'), list) else []
    by_number = {}
    for block in mapped.get('blocks') or []:
        for line in block.get('lines') or []:
            by_number[line.get('line_number')] = line
    for incoming in incoming_lines:
        if not isinstance(incoming, dict):
            continue
        try:
            number = int(incoming.get('line_number'))
        except (TypeError, ValueError):
            continue
        line = by_number.get(number)
        if not line:
            continue
        if 'floor' in incoming:
            line['floor'] = clean_text(incoming.get('floor'), 80)
        if 'qty' in incoming:
            try:
                line['qty'] = int(incoming.get('qty'))
            except (TypeError, ValueError):
                line['qty'] = 0
        for key in ('width_mm', 'height_mm'):
            if key in incoming:
                try:
                    line[key] = float(incoming.get(key))
                except (TypeError, ValueError):
                    line[key] = 0
    return mapped


def _orgadata_refresh_warnings(mapped):
    mapped['warnings'] = [
        warning for warning in (mapped.get('warnings') or [])
        if not str(warning).startswith('Quantity ')
    ]
    total = 0
    for block in mapped.get('blocks') or []:
        block['warnings'] = [
            warning for warning in (block.get('warnings') or [])
            if not str(warning).startswith('Choose an ERP') and not str(warning).startswith('Quantity ')
        ]
        active_lites, active_spacers = _orgadata_active(block)
        for lite in active_lites:
            if not lite.get('product'):
                block['warnings'].append(f'Choose an ERP glass for {lite.get("source") or "this lite"}.')
        for spacer in active_spacers:
            if not spacer.get('product') and (spacer.get('source') or spacer.get('gap_mm')):
                block['warnings'].append(
                    f'Choose an ERP spacer for {spacer.get("source") or "the spacer"} {spacer.get("gap_mm")} mm.'
                )
        got = 0
        for line in block.get('lines') or []:
            try:
                got += int(line.get('qty') or 0)
            except (TypeError, ValueError):
                pass
        total += got
        if block.get('sum_qty') is not None and got != block.get('sum_qty'):
            block['warnings'].append(f'Quantity {got} does not match the Sum: row ({block.get("sum_qty")}).')
    if mapped.get('sum_quantity') is not None and total != mapped.get('sum_quantity'):
        mapped['warnings'].append(
            f'Quantity {total} does not match Sum Quantity: {mapped.get("sum_quantity")} Pcs.'
        )
    return mapped


def _orgadata_ready(block):
    lites, spacers = _orgadata_active(block)
    if not lites or any(not lite.get('product') for lite in lites):
        return False
    if any(not spacer.get('product') or not spacer.get('sealant') for spacer in spacers):
        return False
    return True


def _orgadata_spec(block, width_mm, height_mm):
    sealants = _live_materials()[2]
    spec = {
        'width': width_mm,
        'height': height_mm,
        'unit': 'mm',
        'argon': bool(block.get('argon')),
    }
    lites = block.get('lites') or []
    spacers = block.get('spacers') or []
    for index, lite in enumerate(lites[:3], 1):
        spec[f'glass{index}'] = lite.get('product') or ''
        spec[f'temper{index}'] = lite.get('temper') if lite.get('temper') in {'yes', 'n/a'} else 'n/a'
        if index <= len(spacers) and index < 3:
            chosen = spacers[index - 1]
            spacer = chosen.get('product') or ''
            spec[f'spacer{index}'] = spacer
            sealant = chosen.get('sealant') or ''
            if not sealant and spacer:
                sealant = suggest_sealant(spacer, sealants).get('selected') or ''
            spec[f'sealant{index}'] = sealant
    for index in range(len(lites) + 1, 4):
        spec.setdefault(f'glass{index}', '')
        spec.setdefault(f'temper{index}', 'n/a')
        spec.setdefault(f'spacer{index}', '')
        spec.setdefault(f'sealant{index}', '')
    return production.normalize_igu_spec(spec)


def _blank_product(value):
    return str(value or '').strip().lower() in {'', 'n/a'}


def _orgadata_active(block):
    """Lites and gaps that are still part of the unit. The first n/a lite ends it."""
    lites = list(block.get('lites') or [])
    spacers = list(block.get('spacers') or [])
    cut = len(lites)
    for index, lite in enumerate(lites):
        if index > 0 and _blank_product(lite.get('product')):
            cut = index
            break
    return lites[:cut], spacers[:max(cut - 1, 0)]


def _clear_spacer(spacer):
    spacer['product'] = ''
    spacer['sealant'] = ''
    spacer['matched'] = False
    spacer['sealant_options'] = []
    spacer['sealant_message'] = ''


def _orgadata_drop_empty_gaps(mapped, edits):
    """A lite set to n/a clears the gap in front of it. A spacer set to n/a clears its sealant.

    The rows stay on the preview so the lite or spacer can be chosen again. Pricing and
    the IGU name use only the lites that are still set.
    """
    incoming_blocks = edits.get('blocks') if isinstance(edits, dict) and isinstance(edits.get('blocks'), list) else []
    for index, block in enumerate(mapped.get('blocks') or []):
        lites = block.get('lites') or []
        spacers = block.get('spacers') or []
        posted = incoming_blocks[index] if index < len(incoming_blocks) and isinstance(incoming_blocks[index], dict) else {}
        posted_lites = posted.get('lites') if isinstance(posted.get('lites'), list) else []
        cut = len(lites)
        for lite_index, lite_in in enumerate(posted_lites):
            if lite_index == 0 or lite_index >= len(lites) or not isinstance(lite_in, dict) or 'product' not in lite_in:
                continue
            if _blank_product(lite_in.get('product')):
                cut = lite_index
                break
        if cut < len(lites):
            for lite in lites[cut:]:
                lite['product'] = ''
                lite['matched'] = False
                if lite.get('temper') not in {'yes', 'n/a'}:
                    lite['temper'] = 'n/a'
            for spacer in spacers[max(cut - 1, 0):]:
                _clear_spacer(spacer)
        posted_spacers = posted.get('spacers') if isinstance(posted.get('spacers'), list) else []
        for spacer_index, spacer_in in enumerate(posted_spacers):
            if spacer_index >= len(spacers) or not isinstance(spacer_in, dict) or 'product' not in spacer_in:
                continue
            if _blank_product(spacer_in.get('product')):
                _clear_spacer(spacers[spacer_index])
    return mapped


def _orgadata_fill_sealants(mapped):
    """Keep a chosen sealant when it fits the spacer. Otherwise use the quote-form rule."""
    sealants = _live_materials()[2]
    for block in mapped.get('blocks') or []:
        for spacer in block.get('spacers') or []:
            product = spacer.get('product') or ''
            if not product or product == 'n/a':
                spacer['sealant'] = ''
                spacer['sealant_options'] = []
                spacer['sealant_message'] = ''
                continue
            suggestion = suggest_sealant(product, sealants)
            options = list(suggestion.get('options') or [])
            posted = spacer.get('sealant') or ''
            if posted and posted in options:
                spacer['sealant'] = posted
            else:
                spacer['sealant'] = suggestion.get('selected') or ''
            spacer['sealant_options'] = options
            spacer['sealant_message'] = suggestion.get('message') or ''
            if spacer.get('product') and not spacer.get('sealant'):
                block.setdefault('warnings', [])
                block['warnings'].append(f'Choose a sealant for {spacer.get("product")}.')
    return mapped


def _pdf_overall_mm(thickness):
    match = re.search(r'=\s*(\d+(?:\.\d+)?)', str(thickness or ''))
    if not match:
        return None
    value = float(match.group(1))
    return int(value) if value.is_integer() else value


def _orgadata_build(block):
    """IGU name and overall thickness from the selected glass, spacers, and sealants."""
    import documents
    sample = next((line for line in (block.get('lines') or []) if line.get('width_mm') and line.get('height_mm')), None)
    spec = _orgadata_spec(
        block,
        (sample or {}).get('width_mm') or 0,
        (sample or {}).get('height_mm') or 0,
    )
    if not _orgadata_ready(block):
        return {'igu_name': '', 'computed_thickness_mm': None, 'pdf_thickness_mm': _pdf_overall_mm(block.get('thickness')), 'thickness_mismatch': False}
    total = documents.overall_thickness_mm(spec)
    pdf_mm = _pdf_overall_mm(block.get('thickness'))
    computed = int(total) if float(total).is_integer() else total
    mismatch = pdf_mm is not None and abs(float(computed) - float(pdf_mm)) > 0.01
    return {
        'igu_name': documents.build_label(spec),
        'computed_thickness_mm': computed,
        'pdf_thickness_mm': pdf_mm,
        'thickness_mismatch': mismatch,
    }


def _orgadata_aliases_from(mapped):
    glass = {}
    spacer = {}
    for block in mapped.get('blocks') or []:
        for lite in block.get('lites') or []:
            if lite.get('source') and lite.get('product'):
                glass[lite['source']] = lite['product']
        for item in block.get('spacers') or []:
            if item.get('product'):
                spacer[f'{item.get("source") or ""} {item.get("gap_mm")}'] = item['product']
    return glass, spacer


def _orgadata_preview(record, user, edits=None, locked=None):
    path = upload_abspath(record.get('stored'))
    if not path:
        return {'id': record.get('id'), 'source': orgadata_import.SOURCE_LABEL, 'error': 'The uploaded file is missing.', 'blocks': [], 'lines': []}
    try:
        parsed = orgadata_import.parse_pdf(path)
    except orgadata_import.OrgadataImportError as exc:
        return {'id': record.get('id'), 'source': orgadata_import.SOURCE_LABEL, 'error': str(exc), 'blocks': [], 'lines': []}
    requested = (edits or {}).get('customer_id') if isinstance(edits, dict) else None
    if requested in (None, ''):
        requested = record.get('customer_id')
    customer_id, customer, matches, error = _orgadata_choose_customer(user, requested, parsed.get('sender'))
    if error:
        return {'id': record.get('id'), 'source': orgadata_import.SOURCE_LABEL, 'error': error, 'blocks': [], 'lines': []}
    if customer_id and customer_id != record.get('customer_id'):
        record['customer_id'] = customer_id
        record['company'] = (customer or {}).get('name') or ''
        orgadata_import.replace_import(record.get('id'), record)
    glass_names, spacer_names = _catalog_names()
    aliases = orgadata_import.aliases_for(customer_id)
    mapped = orgadata_import.map_document(parsed, glass_names, spacer_names, aliases)
    mapped = _orgadata_apply_edits(mapped, edits or {}, glass_names, spacer_names)
    mapped = _orgadata_drop_empty_gaps(mapped, edits or {})
    mapped = _orgadata_refresh_warnings(mapped)
    mapped = _orgadata_fill_sealants(mapped)
    if isinstance(edits, dict) and edits.get('remember') and customer_id:
        glass, spacer = _orgadata_aliases_from(mapped)
        orgadata_import.remember_aliases(customer_id, glass, spacer)
    if customer and user.get('role') == 'customer' and customer_id not in matches and parsed.get('sender'):
        mapped['warnings'] = list(mapped.get('warnings') or []) + [
            f'This file is from {parsed.get("sender")}. The quote stays on your company.',
        ]
    currency = _required_currency(customer) if customer else 'usd'
    tier = _import_tier(user, (edits or {}).get('tier') if isinstance(edits, dict) else '')
    fx_rate = _current_fx()[0]
    addon = _price_factor(_percent((customer or {}).get('price_addon_percent'), 1000))
    minimum = _effective_minimum(customer)
    if isinstance(locked, dict):
        if locked.get('currency') in {'usd', 'cad'}:
            currency = locked['currency']
        if locked.get('tier'):
            tier = locked['tier']
        if locked.get('fx_rate') not in (None, ''):
            fx_rate = locked['fx_rate']
        if 'addon_percent' in locked:
            addon = _price_factor(locked.get('addon_percent'))
        if locked.get('minimum') is not None:
            minimum = locked['minimum']
    lines = []
    blocks_out = []
    for index, block in enumerate(mapped.get('blocks') or []):
        ready = _orgadata_ready(block)
        product_id = ''
        missing_id = False
        sample = None
        for line in block.get('lines') or []:
            if line.get('width_mm') and line.get('height_mm'):
                sample = line
                break
        if ready and sample:
            spec = _orgadata_spec(block, sample.get('width_mm'), sample.get('height_mm'))
            found = production.lookup_product(spec)
            product_id = str(found.get('product_id') or '').strip()
            missing_id = not product_id
            if missing_id:
                block['warnings'].append(
                    'No production ID yet. Staff can add it in Production settings. This import does not invent one.'
                )
        block_lines = []
        for line in block.get('lines') or []:
            warnings = []
            try:
                width = float(line.get('width_mm') or 0)
                height = float(line.get('height_mm') or 0)
                qty = int(line.get('qty') or 0)
            except (TypeError, ValueError):
                width = height = 0
                qty = 0
            if width <= 0 or height <= 0:
                warnings.append('Width and height must be millimeters greater than zero.')
            if qty < 1:
                warnings.append('Quantity must be a whole number.')
            priced = {}
            if ready and not warnings and tier:
                spec = _orgadata_spec(block, width, height)
                priced = _reprice(spec, qty, tier, currency, load_tiers(), fx_rate, addon, minimum)
            else:
                spec = _orgadata_spec(block, width, height) if width > 0 and height > 0 else None
            from quoting import CLEAR_VITRO_REQUIRED, clear_vitro_switch_needed
            vitro = bool(spec and clear_vitro_switch_needed(spec))
            width_in = height_in = None
            if width > 0 and height > 0:
                _wmm, _hmm, width_in, height_in = production.dimensions_mm_in(width, height, 'mm')
            row = {
                'line_number': line.get('line_number'),
                'block': index,
                'floor': line.get('floor') or '',
                'qty': qty,
                'width_mm': width,
                'height_mm': height,
                'width_in': width_in,
                'height_in': height_in,
                'product_id': product_id if ready else '',
                'product_id_missing': missing_id if ready else False,
                'price_sqf': priced.get('price_sqf'),
                'price_pc': priced.get('price_pc'),
                'sqf': priced.get('sqf'),
                'real_sqf': priced.get('real_sqf'),
                'minimum_sqf': priced.get('minimum_sqf') or 0,
                'total': priced.get('total'),
                'warnings': warnings,
                'clear_vitro_note': CLEAR_VITRO_REQUIRED if vitro else '',
            }
            block_lines.append(row)
            lines.append(row)
        build = _orgadata_build(block)
        if build['thickness_mismatch']:
            block.setdefault('warnings', [])
            block['warnings'].append(
                f'Computed thickness {build["computed_thickness_mm"]} mm does not match the PDF thickness ({build["pdf_thickness_mm"]} mm).'
            )
        blocks_out.append({
            'name': block.get('name') or '',
            'igu_name': build['igu_name'],
            'configuration': block.get('configuration') or '',
            'thickness': block.get('thickness') or '',
            'computed_thickness_mm': build['computed_thickness_mm'],
            'pdf_thickness_mm': build['pdf_thickness_mm'],
            'thickness_mismatch': build['thickness_mismatch'],
            'spacer_source': block.get('spacer_source') or '',
            'tempered': bool(block.get('tempered')),
            'argon': bool(block.get('argon')),
            'sum_qty': block.get('sum_qty'),
            'lites': block.get('lites') or [],
            'spacers': block.get('spacers') or [],
            'product_id': product_id if ready else '',
            'product_id_missing': missing_id if ready else False,
            'warnings': block.get('warnings') or [],
            'lines': block_lines,
        })
    body = {
        'id': record.get('id'),
        'source': orgadata_import.SOURCE_LABEL,
        'filename': record.get('filename') or '',
        'sender': mapped.get('sender') or '',
        'customer_id': customer_id,
        'customer_matches': matches,
        'project': mapped.get('project') or '',
        'po': mapped.get('po') or '',
        'contact': mapped.get('contact') or '',
        'reference_date': mapped.get('reference_date') or '',
        'currency': currency,
        'tier': tier or '',
        'sum_quantity': mapped.get('sum_quantity'),
        'warnings': mapped.get('warnings') or [],
        'blocks': blocks_out,
        'lines': lines,
        'can_set_production_id': _is_ora_staff(user),
        'error': '',
    }
    if user.get('role') != 'customer':
        body['fx_rate'] = fx_rate
    return body


def _orgadata_quote_items(preview):
    items = []
    blocked = False
    for block in preview.get('blocks') or []:
        active_lites, active_spacers = _orgadata_active(block)
        if any(not lite.get('matched') for lite in active_lites):
            blocked = True
        if any(not spacer.get('matched') for spacer in active_spacers):
            blocked = True
        for line in block.get('lines') or []:
            if line.get('warnings') or line.get('total') in (None, ''):
                blocked = True
            width_in, height_in = production.dimensions_mm_in(line.get('width_mm'), line.get('height_mm'), 'mm')[2:]
            spec = _orgadata_spec(block, line.get('width_mm'), line.get('height_mm'))
            import documents
            from quoting import with_clear_vitro_remark
            remark = with_clear_vitro_remark(line.get('clear_vitro_note') or '', spec)
            item = {
                'name': documents.build_label(spec) or block.get('name') or 'Glass',
                'floor': line.get('floor') or '',
                'pcs': line.get('qty'),
                'sqf': line.get('sqf'),
                'real_sqf': line.get('real_sqf') if line.get('real_sqf') not in (None, '') else line.get('sqf'),
                'minimum_sqf': line.get('minimum_sqf') or 0,
                'price_sqf': line.get('price_sqf'),
                'price_pc': line.get('price_pc'),
                'total': line.get('total'),
                'spec': spec,
                'width_in': width_in,
                'height_in': height_in,
            }
            if remark:
                item['remarks'] = remark
            items.append(item)
    if blocked:
        return None, 'Choose an ERP glass, spacer, and sealant for every lite before creating the quote.'
    if not items:
        return None, 'The file has no size rows.'
    return items, None


@app.route('/api/orgadata-imports', methods=['POST'])
@module_required('quotes')
def create_orgadata_import():
    user = current_user()
    upload = request.files.get('file')
    if not upload or not upload.filename:
        return json_error('Choose a PDF.', 400)
    payload = upload.read(9 * 1024 * 1024)
    try:
        kind, ext = check_upload(upload.filename, payload)
    except OrderImportError as exc:
        return json_error(str(exc), 400)
    if kind != 'pdf' or ext != 'pdf':
        return json_error('Upload a PDF.', 400)
    stored_name = store_upload(upload.filename, payload)
    path = upload_abspath(stored_name)
    try:
        parsed = orgadata_import.parse_pdf(path)
    except orgadata_import.OrgadataImportError as exc:
        return json_error(str(exc), 400)
    customer_id, customer, _matches, error = _orgadata_choose_customer(
        user, request.form.get('customer_id'), parsed.get('sender'),
    )
    if error:
        return json_error(error, 400)
    if user.get('role') != 'customer' and not customer_id:
        return json_error('Choose a customer company.', 400)
    record = orgadata_import.add_import({
        'customer_id': customer_id,
        'company': (customer or {}).get('name') or '',
        'user': user.get('email'),
        'filename': safe_filename(upload.filename),
        'stored': stored_name,
        'sender': parsed.get('sender') or '',
        'status': 'preview',
    })
    return jsonify(_orgadata_preview(record, user))


@app.route('/api/orgadata-imports/<int:import_id>/preview', methods=['POST'])
@module_required('quotes')
def preview_orgadata_import(import_id):
    user = current_user()
    record = _orgadata_owned(user, import_id)
    if not record:
        return json_error('Not found', 404)
    data = json_body() or {}
    return jsonify(_orgadata_preview(record, user, data))


@app.route('/api/orgadata-imports/<int:import_id>/quote', methods=['POST'])
@module_required('quotes')
def quote_from_orgadata(import_id):
    user = current_user()
    record = _orgadata_owned(user, import_id)
    if not record:
        return json_error('Not found', 404)
    data = json_body() or {}
    data = dict(data)
    data['remember'] = bool(data.get('remember'))
    preview = _orgadata_preview(record, user, data)
    if preview.get('error'):
        return json_error(preview['error'], 400)
    if not preview.get('customer_id'):
        return json_error('Choose a customer company.', 400)
    items, error = _orgadata_quote_items(preview)
    if error:
        return json_error(error, 400)
    filename = record.get('filename') or ''
    _stamp_import_lines(items, filename)
    customer = load_customers().get(preview['customer_id'])
    tier = preview.get('tier')
    if not tier:
        return json_error('That pricing tier is not available.', 400)
    contact = clean_text(preview.get('contact'), 200)
    notes = f'Person in Charge: {contact}' if contact else ''
    discount, addon = _saved_or_company_terms(None, customer)
    quote = {
        **quote_created_stamp(),
        'user': user.get('email'),
        'company': (customer or {}).get('name') or record.get('company') or '',
        'customer_id': preview['customer_id'],
        'project': clean_text(preview.get('project'), 200),
        'po': clean_text(preview.get('po'), 80),
        'reference_date': clean_text(preview.get('reference_date'), 10),
        'notes': notes,
        'items': items,
        'currency': preview.get('currency') or 'usd',
        'fx_rate': _current_fx()[0],
        'type': 'size',
        'tier': tier,
        'status': 'draft',
        'source': orgadata_import.SOURCE_LABEL,
        'source_file': record.get('stored') or '',
        'source_filename': filename,
        'source_files': [{'filename': filename, 'stored': record.get('stored') or ''}],
        'import_kind': 'orgadata',
        'orgadata_import_id': record.get('id'),
    }
    _stamp_terms(quote, items, discount, addon)
    quote.update(_canada_tax_fields(customer, None))
    _note_acting(quote, 'import')
    stored = append_quote(quote)
    _remember_igus(stored.get('items'), stored.get('date'))
    record['status'] = 'quoted'
    record['quote_id'] = stored['id']
    record['customer_id'] = preview['customer_id']
    orgadata_import.replace_import(record['id'], record)
    shown = _quote_for_viewer(_with_quote_tax(stored), user)
    return jsonify({'success': True, 'id': stored['id'], 'source': orgadata_import.SOURCE_LABEL, 'quote': shown})


_CHARGE_KINDS = {'irregular_surcharge', 'dwg_creation'}


def _import_kind_of(quote):
    if not isinstance(quote, dict):
        return ''
    kind = quote.get('import_kind')
    if kind in {'orgadata', 'order'}:
        return kind
    if quote.get('source') == orgadata_import.SOURCE_LABEL:
        return 'orgadata'
    if quote.get('import_id'):
        return 'order'
    return ''


def _customer_invoiced_reason(order):
    if not order:
        return ''
    state, _label = _customer_invoice_state(order)
    if state == 'invoiced' or order.get('invoice_id') or order.get('customer_invoice_id'):
        return 'This order has been invoiced.'
    return ''


def _append_state(quote, orders=None):
    kind = _import_kind_of(quote)
    if not kind:
        return {'import_kind': '', 'can_append_file': False, 'append_blocked': ''}
    order = None
    order_id = (quote or {}).get('order_id')
    if order_id:
        rows = orders if orders is not None else load_orders()
        order = next((row for row in rows if row.get('id') == order_id), None)
        if order is None and orders is not None and len(orders) == 1 and orders[0].get('id') == order_id:
            order = orders[0]
    elif orders is not None and len(orders) == 1 and not quote:
        order = orders[0]
    reason = _customer_invoiced_reason(order)
    return {'import_kind': kind, 'can_append_file': not reason, 'append_blocked': reason}


def _source_filenames(quote):
    names = []
    for entry in (quote or {}).get('source_files') or []:
        if isinstance(entry, dict) and entry.get('filename') and entry['filename'] not in names:
            names.append(entry['filename'])
    filename = (quote or {}).get('source_filename') or ''
    if filename and filename not in names:
        names.insert(0, filename)
    return names


def _source_name_set(names):
    found = set()
    for name in names or []:
        text = str(name or '').strip()
        if text:
            found.add(text)
    return found


def line_remark_text(item, source_names):
    """A remark that is only the source file name is not a user remark."""
    remark = str((item or {}).get('remarks') or '').strip()
    if not remark:
        return ''
    names = source_names if isinstance(source_names, set) else _source_name_set(source_names)
    line_name = str((item or {}).get('source_filename') or '').strip()
    if line_name and line_name not in names:
        names = set(names)
        names.add(line_name)
    return '' if remark in names else remark


def _drop_source_filename_remarks(items, filename):
    names = _source_name_set([filename])
    for item in items or []:
        if isinstance(item, dict) and str(item.get('remarks') or '').strip() and not line_remark_text(item, names):
            item.pop('remarks', None)
    return items


def _stamp_import_lines(items, filename):
    number = 1
    for item in items or []:
        if not isinstance(item, dict) or item.get('kind') in _CHARGE_KINDS:
            continue
        item['line_number'] = number
        item['source_filename'] = filename
        number += 1
    _drop_source_filename_remarks(items, filename)
    return items


def _next_import_line_number(items, default_filename=''):
    glass = [
        item for item in items or []
        if isinstance(item, dict) and item.get('kind') not in _CHARGE_KINDS
    ]
    if any(not item.get('line_number') for item in glass):
        number = 1
        for item in glass:
            item['line_number'] = number
            if default_filename and not item.get('source_filename'):
                item['source_filename'] = default_filename
            number += 1
        return number
    highest = 0
    for item in glass:
        try:
            highest = max(highest, int(item.get('line_number') or 0))
        except (TypeError, ValueError):
            pass
    return highest + 1


def _number_new_lines(items, filename, start):
    number = start
    for item in items or []:
        if not isinstance(item, dict) or item.get('kind') in _CHARGE_KINDS:
            continue
        item['line_number'] = number
        item['source_filename'] = filename
        number += 1
    _drop_source_filename_remarks(items, filename)
    return items


def _format_money(value):
    try:
        number = round(float(value or 0), 2)
    except (TypeError, ValueError):
        number = 0.0
    sign = '-' if number < 0 else ''
    return sign + f'{abs(number):,.2f}'


def _person_and_notes(quote):
    text = str((quote or {}).get('notes') or '').strip()
    prefix = 'person in charge:'
    if text.lower().startswith(prefix):
        rest = text.split(':', 1)[1].strip()
        first, _, more = rest.partition('\n')
        return {'person': first.strip(), 'notes': more.strip()}
    return {'person': '', 'notes': text}


def _quote_line_views(quote):
    names = _source_name_set(_source_filenames(quote))
    rows = []
    number = 0
    for item in (quote or {}).get('items') or []:
        if not isinstance(item, dict):
            continue
        charge = item.get('kind') in _CHARGE_KINDS
        if not charge:
            number += 1
        label = str(item.get('size_label') or '')
        match = re.fullmatch(r'(.*) in \((.*) mm\)', label)
        amount = item.get('total') if item.get('total') not in (None, '') else item.get('price')
        rows.append({
            'number': '' if charge else number,
            'name': item.get('name') or '',
            'remarks': line_remark_text(item, names),
            'size_imperial': (match.group(1) + ' in') if match else '',
            'size_metric': (match.group(2) + ' mm') if match else '',
            'size_text': '' if match else label,
            'floor': item.get('floor') or item.get('mark') or '',
            'pcs': '' if item.get('pcs') in (None, '') else item.get('pcs'),
            'amount': _format_money(amount),
        })
    return rows


def _quote_detail_summary(quote):
    items = (quote or {}).get('items') or []
    subtotal = 0.0
    glass = 0
    pieces = 0.0
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            subtotal += float(item.get('total') or item.get('price') or 0)
        except (TypeError, ValueError):
            pass
        if item.get('kind') in _CHARGE_KINDS:
            continue
        glass += 1
        try:
            qty = float(item.get('pcs') or 0)
        except (TypeError, ValueError):
            qty = 0
        if qty > 0:
            pieces += qty
    tax_lines = []
    tax_sum = 0.0
    for line in (quote or {}).get('tax_lines') or []:
        try:
            amount = float(line.get('amount') or 0)
        except (TypeError, ValueError):
            amount = 0.0
        tax_sum += amount
        rate = str(line.get('rate') or '').strip()
        tax_lines.append({
            'label': f"{line.get('name') or 'Tax'} {rate}%".strip(),
            'amount': _format_money(amount),
        })
    try:
        discount = float((quote or {}).get('additional_discount_amount') or 0)
    except (TypeError, ValueError):
        discount = 0.0
    piece_count = int(pieces) if pieces == int(pieces) else pieces
    return {
        'pieces': f"{glass} line{'' if glass == 1 else 's'} · {piece_count} piece{'' if piece_count == 1 else 's'}",
        'discount_percent': (quote or {}).get('additional_discount_percent') or 0,
        'discount_amount': _format_money(discount) if discount else '',
        'tax_lines': tax_lines,
        'tax_label': '' if tax_lines else ((quote or {}).get('tax_label') or ''),
        'total': _format_money(subtotal - discount + tax_sum),
        'currency': str((quote or {}).get('currency') or '').upper(),
        'addon': (quote or {}).get('price_addon_percent') or 0,
        'extras': [
            {'label': charge.get('label') or '', 'amount': _format_money(charge.get('amount') or 0)}
            for charge in ((quote or {}).get('extra_charges') or []) if isinstance(charge, dict)
        ],
    }


def _remember_source_file(quote, filename, stored):
    files = [dict(entry) for entry in (quote.get('source_files') or []) if isinstance(entry, dict)]
    if not files and (quote.get('source_filename') or quote.get('source_file')):
        files.append({
            'filename': quote.get('source_filename') or '',
            'stored': quote.get('source_file') or '',
        })
    files.append({'filename': filename or '', 'stored': stored or ''})
    quote['source_files'] = files


def _quote_pricing_lock(quote, customer):
    addon = quote.get('price_addon_percent') if isinstance(quote, dict) and 'price_addon_percent' in quote else (customer or {}).get('price_addon_percent')
    return {
        'tier': (quote or {}).get('tier') or '',
        'currency': str((quote or {}).get('currency') or 'usd').lower(),
        'fx_rate': _stored_fx(quote),
        'addon_percent': addon,
        'minimum': _effective_minimum(customer),
    }


def _items_from_order_import_lines(lines, tier, currency, fx_rate):
    built = []
    for line in lines or []:
        fresh = dict(line)
        fresh['errors'] = [error for error in (fresh.get('errors') or []) if error]
        _price_import_line(fresh, tier, currency, fx_rate)
        if fresh.get('total') in (None, ''):
            return None, 'Match every name before adding these lines.'
        spec = _import_spec(fresh)
        size = f"{_trim_num(fresh['width'])} x {_trim_num(fresh['height'])} in"
        makeup = production.makeup_from_spec(spec) if fresh.get('igu') else ''
        if makeup and not fresh.get('argon'):
            makeup = makeup.replace(' with Argon', '')
        if makeup:
            parts = [fresh.get('mark') or '', makeup, size]
        else:
            parts = [fresh.get('mark') or '', fresh.get('glass_product') or '']
            if fresh.get('spacer_product'):
                parts.append(fresh['spacer_product'])
            parts.append(size)
        built.append({
            'name': ' - '.join(part for part in parts if part),
            'sqf': fresh.get('sqf'),
            'real_sqf': fresh.get('real_sqf', fresh.get('sqf')),
            'minimum_sqf': fresh.get('minimum_sqf') or 0,
            'price_sqf': fresh.get('price_sqf'),
            'price_pc': fresh.get('price_pc'),
            'total': fresh.get('total'),
            'pcs': fresh.get('qty'),
            'spec': spec,
            'floor': fresh.get('mark') or '',
            'source_glass': fresh.get('glass_name') or '',
            'irregular_shape': bool(fresh.get('irregular_shape') or fresh.get('irregular')),
        })
    return expand_irregular_lines(built, load_pricing_settings()['irregular_shape_surcharge']), None


def _order_lines_for_appended(quote_items, order):
    customer = load_customers().get(order.get('customer_id') or '') or {}
    tiers = load_tiers()
    currency = str(order.get('currency') or 'usd').lower()
    tier = order.get('tier')
    factor = _price_factor(order.get('price_addon_percent'))
    minimum = _effective_minimum(customer)
    rows = []
    for item in quote_items or []:
        if not isinstance(item, dict) or item.get('kind') in _CHARGE_KINDS:
            continue
        spec = item.get('spec') if isinstance(item.get('spec'), dict) else None
        if not _usable_size_spec(spec):
            return None, 'A line in this file cannot be priced on the order.'
        priced = _reprice(
            spec, item.get('pcs'), tier, currency, tiers, _stored_fx(order), factor, minimum,
        )
        line = {
            'name': item.get('name') or '',
            'spec': spec,
            'irregular_shape': bool(item.get('irregular_shape')),
            'floor': item.get('floor') or '',
            'source_filename': item.get('source_filename') or '',
            'line_number': item.get('line_number'),
        }
        if item.get('line_id'):
            line['line_id'] = item.get('line_id')
        if item.get('surcharge_rate') not in (None, ''):
            line['surcharge_rate'] = item.get('surcharge_rate')
        line.update(_size_price_fields(priced))
        rows.append(line)
    return expand_irregular_lines(rows, load_pricing_settings()['irregular_shape_surcharge']), None


def _retotal_order(order):
    summary, error = price_summary(
        order.get('items') or [],
        order.get('discount') or {'type': 'percent', 'value': 0},
        order.get('extra_charges') or [],
    )
    if error:
        return error
    from billing import apply_additional_discount
    summary = apply_additional_discount(summary, order.get('additional_discount_percent'))
    import tax_numbers
    tax_lines = tax_numbers.tax_breakdown(
        order.get('ship_province') or '', summary['total'],
        order.get('pst_number') or '', order.get('qst_number') or '',
        regime=order.get('tax_regime') or None,
    )
    tax_due = tax_numbers.tax_total(tax_lines)
    order['igu_subtotal'] = summary['igu_subtotal']
    order['discount_amount'] = summary['discount_amount']
    order['igu_total'] = summary['igu_total']
    order['extras_total'] = summary['extras_total']
    order['additional_discount_percent'] = summary['additional_discount_percent']
    order['additional_discount_amount'] = summary['additional_discount_amount']
    order['pretax_total'] = summary['total']
    order['tax_lines'] = tax_lines
    order['tax_total'] = tax_due
    order['total'] = round(summary['total'] + tax_due, 2)
    return None


def _save_appended_lines(quote, new_items, filename, stored, user):
    customer = load_customers().get(quote.get('customer_id') or '') or {}
    start = _next_import_line_number(quote.get('items') or [], quote.get('source_filename') or '')
    numbered = _number_new_lines(new_items, filename, start)
    added = sum(1 for item in numbered if isinstance(item, dict) and item.get('kind') not in _CHARGE_KINDS)
    updated = dict(quote)
    updated['items'] = list(quote.get('items') or []) + numbered
    updated['import_kind'] = _import_kind_of(quote)
    discount, addon = _saved_or_company_terms(updated, customer)
    _stamp_terms(updated, updated['items'], discount, addon)
    _remember_source_file(updated, filename, stored)
    saved_order = None
    order_id = quote.get('order_id')
    if order_id:
        current = next((row for row in load_orders() if row.get('id') == order_id), None)
        if current:
            reason = _customer_invoiced_reason(current)
            if reason:
                return None, None, reason
            extra, error = _order_lines_for_appended(numbered, current)
            if error:
                return None, None, error
            preview = dict(current)
            preview['items'] = list(current.get('items') or []) + extra
            if _retotal_order(preview):
                return None, None, 'The new lines could not be priced.'
            if user.get('role') == 'customer':
                check = conversion_allowed(
                    preview.get('total'), customer, str(preview.get('currency') or 'usd').lower(),
                    load_orders(), load_invoices(), load_payments(),
                )
                if not check['allowed']:
                    return None, None, credit_message(check)

            def mutator(row):
                blocked = _customer_invoiced_reason(row)
                if blocked:
                    return None, blocked
                row['items'] = list(row.get('items') or []) + extra
                failed = _retotal_order(row)
                if failed:
                    return None, failed
                _stamp_log(row, user, [{
                    'field': 'lines',
                    'action': 'added',
                    'new': f'{added} from {filename}',
                }])
                return row, None

            saved_order, error = update_order(order_id, mutator)
            if error:
                return None, None, error
            if order_status(saved_order) in RELEASED_STATUSES:
                _write_production_file(saved_order)
    saved_quote = replace_quote(quote['id'], updated)
    if not saved_quote:
        return None, None, 'Not found'
    _remember_igus(saved_quote.get('items'), saved_quote.get('date'), (saved_order or {}).get('id'))
    return saved_quote, saved_order, None


def _append_response(quote, order, user, added):
    body = {
        'success': True,
        'id': quote.get('id'),
        'added': added,
        'quote': _with_quote_tax(_quote_for_viewer(quote, user)),
    }
    if order:
        body['order'] = order_for_viewer(order, user)
    return jsonify(body)


def _glass_added(items):
    return sum(1 for item in items or [] if isinstance(item, dict) and item.get('kind') not in _CHARGE_KINDS)


def _orgadata_review(record, preview):
    glass, spacers = _catalog_names()
    return {
        'needs_review': True,
        'import_id': record.get('id'),
        'import_kind': 'orgadata',
        'filename': record.get('filename') or '',
        'error': preview.get('error') or '',
        'warnings': preview.get('warnings') or [],
        'blocks': preview.get('blocks') or [],
        'glass': glass,
        'spacers': spacers,
    }


def _order_import_review(presented):
    glass, spacers = _catalog_names()
    return {
        'needs_review': True,
        'import_id': presented.get('id'),
        'import_kind': 'order',
        'filename': presented.get('filename') or '',
        'status': presented.get('status') or '',
        'error': presented.get('error') or '',
        'lines': presented.get('lines') or [],
        'unmatched_glass': presented.get('unmatched_glass') or [],
        'unmatched_spacer': presented.get('unmatched_spacer') or [],
        'templates': presented.get('templates') or [],
        'glass': glass,
        'spacers': spacers,
    }


def _order_template_for(quote, record=None):
    customer_id = quote.get('customer_id')
    for raw in (quote.get('import_template_id'), (record or {}).get('template_id')):
        try:
            template_id = int(raw or 0)
        except (TypeError, ValueError):
            template_id = 0
        if template_id:
            found = _find_template(template_id, customer_id)
            if found:
                return found
    original = next((row for row in load_imports() if row.get('id') == quote.get('import_id')), None)
    if original and original.get('template_id'):
        return _find_template(int(original['template_id']), customer_id)
    return None


def _finish_orgadata_append(quote, user, record, edits):
    customer = load_customers().get(quote.get('customer_id') or '') or {}
    locked = _quote_pricing_lock(quote, customer)
    preview = _orgadata_preview(record, user, edits, locked)
    if preview.get('error'):
        return json_error(preview['error'], 400)
    items, error = _orgadata_quote_items(preview)
    if error:
        return jsonify(_orgadata_review(record, preview))
    saved, order, error = _save_appended_lines(
        quote, items, record.get('filename') or '', record.get('stored') or '', user,
    )
    if error:
        return json_error(error, 400)
    record['status'] = 'quoted'
    record['quote_id'] = quote.get('id')
    orgadata_import.replace_import(record.get('id'), record)
    return _append_response(saved, order, user, _glass_added(items))


def _finish_order_append(quote, user, record, presented):
    if presented.get('status') != 'preview':
        presented = dict(presented)
        presented['filename'] = presented.get('filename') or record.get('filename') or ''
        return jsonify(_order_import_review(presented))
    customer = load_customers().get(quote.get('customer_id') or '') or {}
    locked = _quote_pricing_lock(quote, customer)
    items, error = _items_from_order_import_lines(
        presented.get('lines') or [], locked['tier'], locked['currency'], locked['fx_rate'],
    )
    if error:
        return json_error(error, 400)
    saved, order, error = _save_appended_lines(
        quote, items, record.get('filename') or '', record.get('stored') or '', user,
    )
    if error:
        return json_error(error, 400)
    record['status'] = 'quoted'
    record['quote_id'] = quote.get('id')
    replace_import(record['id'], record)
    return _append_response(saved, order, user, _glass_added(items))


def _owned_append_import(user, quote, import_id):
    kind = _import_kind_of(quote)
    if kind == 'orgadata':
        return _orgadata_owned(user, import_id), 'orgadata'
    record = _owned_import(user, import_id)
    return record, 'order'


@app.route('/api/quotes/<int:quote_id>/import-file', methods=['POST'])
@login_required
def append_imported_file(quote_id):
    user = current_user()
    if not (user_has_module(user, 'quotes') or user_has_module(user, 'quote-history')):
        return json_error('You do not have access to that.', 403)
    quote = _visible_quote(user, quote_id)
    if not quote:
        return json_error('Not found', 404)
    if not _import_kind_of(quote):
        return json_error('This quote did not come from an imported file.', 400)
    if quote.get('type') not in (None, '', 'size'):
        return json_error('Only per-size quotes can take another file.', 400)
    linked = None
    if quote.get('order_id'):
        linked = next((row for row in load_orders() if row.get('id') == quote.get('order_id')), None)
    blocked = _customer_invoiced_reason(linked)
    if blocked:
        return json_error(blocked, 400)
    if request.is_json:
        data = json_body() or {}
        try:
            import_id = int(data.get('import_id') or 0)
        except (TypeError, ValueError):
            import_id = 0
        record, kind = _owned_append_import(user, quote, import_id)
        if not record:
            return json_error('Not found', 404)
        if kind == 'orgadata':
            edits = dict(data)
            edits['customer_id'] = quote.get('customer_id')
            edits['remember'] = True if data.get('remember', True) else False
            return _finish_orgadata_append(quote, user, record, edits)
        template = _order_template_for(quote, record)
        requested = data.get('template_id')
        if requested:
            template = _find_template(int(requested or 0), quote.get('customer_id')) or template
        if not template:
            return json_error('Choose a template for this company.', 400)
        glass = data.get('glass') if isinstance(data.get('glass'), dict) else {}
        spacer = data.get('spacer') if isinstance(data.get('spacer'), dict) else {}
        if glass or spacer:
            glass_names, spacer_names = _catalog_names()
            valid_glass = {str(source): _known_product(product, glass_names) for source, product in glass.items()}
            valid_spacer = {str(source): _known_product(product, spacer_names) for source, product in spacer.items()}
            if any(source and not product for source, product in list(valid_glass.items()) + list(valid_spacer.items())):
                return json_error('Each name has to match one of our products.', 400)
            if data.get('remember', True):
                remember_mappings(record.get('customer_id'), valid_glass, valid_spacer)
                extra_glass, extra_spacer = None, None
            else:
                extra_glass, extra_spacer = valid_glass, valid_spacer
        else:
            extra_glass = extra_spacer = None
        presented = _present_import(
            record, template, user, str(quote.get('currency') or 'usd').lower(),
            extra_glass, extra_spacer, quote.get('tier'),
        )
        return _finish_order_append(quote, user, record, presented)

    upload = request.files.get('file')
    if not upload or not upload.filename:
        return json_error('Choose a file.', 400)
    payload = upload.read(9 * 1024 * 1024)
    try:
        kind_name, ext = check_upload(upload.filename, payload)
    except OrderImportError as exc:
        return json_error(str(exc), 400)
    kind = _import_kind_of(quote)
    if kind == 'orgadata':
        if kind_name != 'pdf' or ext != 'pdf':
            return json_error('Upload a PDF.', 400)
        stored_name = store_upload(upload.filename, payload)
        path = upload_abspath(stored_name)
        try:
            parsed = orgadata_import.parse_pdf(path)
        except orgadata_import.OrgadataImportError as exc:
            return json_error(str(exc), 400)
        customer = load_customers().get(quote.get('customer_id') or '') or {}
        record = orgadata_import.add_import({
            'customer_id': quote.get('customer_id'),
            'company': customer.get('name') or quote.get('company') or '',
            'user': user.get('email'),
            'filename': safe_filename(upload.filename),
            'stored': stored_name,
            'sender': parsed.get('sender') or '',
            'status': 'preview',
            'quote_id': quote.get('id'),
        })
        return _finish_orgadata_append(quote, user, record, {
            'customer_id': quote.get('customer_id'),
            'remember': True,
        })

    stored_name = store_upload(upload.filename, payload)
    customer = load_customers().get(quote.get('customer_id') or '') or {}
    record = add_import({
        'customer_id': quote.get('customer_id'),
        'company': customer.get('name') or quote.get('company') or '',
        'user': user.get('email'),
        'filename': safe_filename(upload.filename),
        'stored': stored_name,
        'status': 'uploaded',
        'template_id': quote.get('import_template_id'),
        'project': quote.get('project') or '',
    })
    template = _order_template_for(quote, record)
    if not template:
        templates = [row for row in load_templates() if row.get('customer_id') == quote.get('customer_id') and row.get('active', True)]
        path = upload_abspath(stored_name)
        chosen, options, reason = choose_template(templates, upload.filename, ext, path)
        if reason == 'needs_template':
            record['status'] = 'needs_template'
            replace_import(record['id'], record)
            return json_error('No template can read this file.', 400)
        if reason == 'choose':
            record['status'] = 'choose_template'
            replace_import(record['id'], record)
            return jsonify(_order_import_review({
                'id': record['id'],
                'status': 'choose_template',
                'filename': record.get('filename') or '',
                'templates': [public_template(row) for row in options],
                'lines': [],
            }))
        template = chosen
    presented = _present_import(
        record, template, user, str(quote.get('currency') or 'usd').lower(),
        None, None, quote.get('tier'),
    )
    if presented.get('status') == 'failed':
        return json_error(presented.get('error') or 'The file could not be read.', 400)
    return _finish_order_append(quote, user, record, presented)


@app.route('/api/quotes/<int:quote_id>/source-pdf', methods=['GET'])
@module_required('quotes')
def download_orgadata_pdf(quote_id):
    user = current_user()
    quote = _visible_quote(user, quote_id)
    if not quote or quote.get('source') != orgadata_import.SOURCE_LABEL:
        return json_error('Not found', 404)
    path = upload_abspath(quote.get('source_file'))
    if not path:
        return json_error('The PDF is missing.', 404)
    return send_file(path, as_attachment=True, download_name=quote.get('source_filename') or 'orgadata-glass-order.pdf')


@app.route('/api/quotes/clear', methods=['POST'])
@admin_required
def clear_quotes():
    save_quotes([])
    return jsonify({'success': True})


def _query_date(name):
    text = clean_text(request.args.get(name), 10)
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
        return text
    return ''


def quote_total(quote):
    total = 0.0
    for item in quote.get('items') or []:
        if not isinstance(item, dict):
            continue
        raw = item.get('total')
        if raw in (None, ''):
            raw = item.get('price')
        try:
            total += float(raw)
        except (TypeError, ValueError):
            continue
    return round(total, 2)


def order_total_value(order):
    try:
        return round(float(order.get('total') or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def order_day(order):
    text = str(order.get('date') or order.get('approved_at') or '')
    return text[:10]


def _clock(value):
    """HH:MM:SS from a quote time or an order timestamp, so 9:05 sorts before 10:00."""
    text = str(value or '').strip()
    if 'T' in text:
        text = text.split('T', 1)[1]
    match = re.match(r'(\d{1,2}):(\d{2})(?::(\d{2}))?', text)
    if not match:
        return ''
    hour, minute, second = int(match.group(1)), match.group(2), match.group(3) or '00'
    return f'{hour:02d}:{minute}:{second}'


def _newest_key(record):
    """Date, then time, then id. Reverse this to list the newest record first."""
    approved = str(record.get('approved_at') or '')
    day = str(record.get('date') or '')[:10] or approved[:10]
    clock = _clock(record.get('time')) or _clock(approved)
    try:
        record_id = int(record.get('id') or 0)
    except (TypeError, ValueError):
        record_id = 0
    return (day, clock, record_id)


def filter_quote_rows(quotes):
    customer_id = clean_text(request.args.get('customer_id'), 80)
    user_email = clean_text(request.args.get('user'), 200)
    project = clean_text(request.args.get('project'), 200).lower()
    date_from = _query_date('from')
    date_to = _query_date('to')
    sort = clean_text(request.args.get('sort'), 20)
    rows = []
    for quote in quotes:
        if customer_id == '__none__':
            if quote.get('customer_id'):
                continue
        elif customer_id and quote.get('customer_id') != customer_id:
            continue
        if user_email and (quote.get('user') or '') != user_email:
            continue
        if project:
            name = str(quote.get('project') or '').lower()
            number = str(quote_display_number(quote)).lower()
            if project not in name and project not in number:
                continue
        quote_date = str(quote.get('date') or '')
        if date_from and quote_date < date_from:
            continue
        if date_to and quote_date > date_to:
            continue
        rows.append(quote)
    if sort in {'total_asc', 'total_desc'}:
        rows.sort(key=lambda row: (quote_total(row), row.get('id') or 0), reverse=sort == 'total_desc')
    else:
        rows.sort(key=_newest_key, reverse=True)
    return rows


def _project_search_text(value):
    """Letters and digits only, so dots and extra spaces do not block a fragment."""
    return re.sub(r'[^0-9a-z]+', '', str(value or '').casefold())


def _project_matches(order, query):
    """Every typed word or fragment must appear somewhere in the job name."""
    haystack = _project_search_text(order.get('project') or order.get('job') or '')
    terms = [_project_search_text(part) for part in re.split(r'\s+', str(query or '').strip())]
    terms = [term for term in terms if term]
    return all(term in haystack for term in terms)


def filter_order_rows(orders):
    customer_id = clean_text(request.args.get('customer_id'), 80)
    project = clean_text(request.args.get('project'), 200)
    date_from = _query_date('from')
    date_to = _query_date('to')
    sort = clean_text(request.args.get('sort'), 20)
    rows = []
    for order in orders:
        if customer_id and order.get('customer_id') != customer_id:
            continue
        if project and not _project_matches(order, project):
            continue
        day = order_day(order)
        if date_from and day < date_from:
            continue
        if date_to and day > date_to:
            continue
        status = clean_text(request.args.get('status'), 20).lower()
        if not status and order_status(order) == 'voided':
            continue
        if status in {'packed', 'partial'} and order.get('pack_status') != status:
            continue
        if status == 'remake' and (not order.get('remake') or order_status(order) == 'voided'):
            continue
        if status in STATUS_LABELS and order_status(order) != status:
            continue
        invoice_state = clean_text(request.args.get('invoice'), 20).lower()
        if invoice_state == 'not_invoiced' and order.get('invoice_state') == 'invoiced':
            continue
        if invoice_state in {'ready', 'pending', 'partial', 'invoiced'} and order.get('invoice_state') != invoice_state:
            continue
        rows.append(order)
    if sort in {'total_asc', 'total_desc'}:
        rows.sort(key=lambda row: (order_total_value(row), row.get('id') or 0), reverse=sort == 'total_desc')
    else:
        rows.sort(key=_newest_key, reverse=True)
    return rows


def _fallback_tier(tiers):
    if 'T2' in tiers:
        return 'T2'
    return next(iter(tiers), '')


def _chosen_tier(raw, tiers):
    text = clean_text(raw, 20)
    if not text:
        return _fallback_tier(tiers), None
    if text not in tiers:
        return None, 'Unknown pricing tier.'
    return text, None


def suggested_order_tier(quote, tiers):
    """Tier to offer when a customer is created from this quote. Falls back to the usual default."""
    stored = clean_text((quote or {}).get('tier'), 20)
    if stored and stored in (tiers or {}):
        return stored
    return _fallback_tier(tiers)


def _tier_for_new_customer(data, new_customer, tiers, suggested):
    raw = None
    if data.get('tier') not in (None, ''):
        raw = data.get('tier')
    elif isinstance(new_customer, dict) and new_customer.get('tier') not in (None, ''):
        raw = new_customer.get('tier')
    else:
        raw = suggested
    return _chosen_tier(raw, tiers)


def _company_tier(customer, tiers):
    tier = (customer or {}).get('tier') or ''
    if tier in tiers:
        return tier
    return _fallback_tier(tiers)


@app.route('/api/quotes', methods=['GET'])
@module_required('quote-history')
def get_quotes():
    user = current_user()
    visible = []
    orders = load_orders()
    for quote in quotes_visible_to(user, load_quotes()):
        row = _quote_for_viewer(quote, user, orders)
        # The quote keeps the tier and prices it was created with. Do not reprice it.
        if row.get('order_id') and not row.get('order_status'):
            row['order_status'] = 'Approved for order'
        linked = next((item for item in orders if item.get('id') == row.get('order_id')), None)
        if linked:
            row['order_status'] = _order_review_label(linked)
        visible.append(_with_quote_tax(row))
    return jsonify(filter_quote_rows(visible))


def _repoint_customer_rows(rows, old_id, new_id):
    changed = False
    for row in rows or []:
        if isinstance(row, dict) and row.get('customer_id') == old_id:
            row['customer_id'] = new_id
            changed = True
    return changed


def _absorb_customer_accounts(canonical, duplicate):
    """Keep both issuing companies when two records for one customer are joined."""
    import customer_accounts
    if canonical.get('books_entity') or duplicate.get('books_entity'):
        return
    customer_accounts.ensure_accounts(canonical)
    customer_accounts.ensure_accounts(duplicate)
    accounts = canonical.setdefault('accounts', {})
    for entity, row in (duplicate.get('accounts') or {}).items():
        if entity not in customer_accounts.ENTITIES or not isinstance(row, dict):
            continue
        current = accounts.get(entity)
        if not isinstance(current, dict):
            accounts[entity] = dict(row)
            continue
        if not current.get('qbo_id') and row.get('qbo_id'):
            current['qbo_id'] = row.get('qbo_id')


def _customer_activity(customer_id, invoices, payments):
    count = 0
    for row in invoices or []:
        if isinstance(row, dict) and row.get('customer_id') == customer_id:
            count += 1
    for row in payments or []:
        if isinstance(row, dict) and row.get('customer_id') == customer_id:
            count += 1
    return count


def _canonical_customer_id(ids, customers, invoices, payments):
    def score(customer_id):
        customer = customers.get(customer_id) or {}
        return (
            1 if customer.get('books_entity') == 'ca' else 0,
            1 if customer_id == 'ora-glass-canada' else 0,
            0 if re.search(r'-\d+$', customer_id) else 1,
            0 if customer.get('qbo_origin') else 1,
            _customer_activity(customer_id, invoices, payments),
            -len(str(customer_id)),
            customer_id,
        )
    return max(ids, key=score)


def reconcile_duplicate_customers():
    """Join customer records that are the same company.

    Ora Glass Canada can be stored as the books customer and again as a
    QuickBooks import. Other companies can also be saved twice, once for each
    issuer. The payment list reads these records, so the copies are joined
    before that list is built. Invoices, payments, and QuickBooks links move
    onto the record that stays.
    """
    import customer_accounts
    import quickbooks
    from storage import load_quotes, load_racks, load_users, save_quotes, save_racks, save_users

    customers = load_customers()
    invoices = load_invoices()
    payments = load_payments()
    groups = {}
    for customer_id, customer in customers.items():
        if not isinstance(customer, dict):
            continue
        if customer_accounts.is_canada_books_customer(customer_id, customer):
            key = 'canada-books'
        else:
            name_key = customer_accounts.company_identity_key(customer.get('name'))
            if not name_key:
                continue
            key = 'name:' + name_key
        groups.setdefault(key, []).append(customer_id)

    replacements = {}
    stamped = False
    for key, ids in groups.items():
        if key == 'canada-books':
            keeper = _canonical_customer_id(ids, customers, invoices, payments)
            kept = customers[keeper]
            if (
                kept.get('id') != keeper
                or kept.get('books_entity') != 'ca'
                or kept.get('name') != 'Ora Glass (Canada) Inc'
                or not kept.get('status')
            ):
                stamped = True
            kept['id'] = keeper
            kept['books_entity'] = 'ca'
            kept['name'] = 'Ora Glass (Canada) Inc'
            kept['status'] = kept.get('status') or 'active'
            for customer_id in ids:
                if customer_id != keeper:
                    replacements[customer_id] = keeper
            continue
        if len(ids) < 2:
            continue
        keeper = _canonical_customer_id(ids, customers, invoices, payments)
        for customer_id in ids:
            if customer_id == keeper:
                continue
            _absorb_customer_accounts(customers[keeper], customers[customer_id])
            replacements[customer_id] = keeper

    if not replacements and not stamped:
        return None

    orders = load_orders()
    quotes = load_quotes()
    users = load_users()
    racks = load_racks()
    links = quickbooks.load_links()
    invoices_changed = payments_changed = orders_changed = quotes_changed = False
    users_changed = racks_changed = links_changed = False

    for old_id, new_id in replacements.items():
        invoices_changed = _repoint_customer_rows(invoices, old_id, new_id) or invoices_changed
        payments_changed = _repoint_customer_rows(payments, old_id, new_id) or payments_changed
        orders_changed = _repoint_customer_rows(orders, old_id, new_id) or orders_changed
        quotes_changed = _repoint_customer_rows(quotes, old_id, new_id) or quotes_changed
        for user in users.values():
            if isinstance(user, dict) and user.get('customer_id') == old_id:
                user['customer_id'] = new_id
                users_changed = True
        for rack in racks.values():
            if isinstance(rack, dict) and rack.get('customer_id') == old_id:
                rack['customer_id'] = new_id
                racks_changed = True
        kept_links = {
            (row.get('connection') or 'us')
            for row in links
            if row.get('kind') == 'customer' and str(row.get('erp_id') or '') == new_id
        }
        kept_links_rows = []
        for row in links:
            if row.get('kind') == 'customer' and str(row.get('erp_id') or '') == old_id:
                connection = row.get('connection') or 'us'
                if connection in kept_links:
                    links_changed = True
                    continue
                row['erp_id'] = new_id
                kept_links.add(connection)
                links_changed = True
            kept_links_rows.append(row)
        links = kept_links_rows
        duplicate = customers.get(old_id) or {}
        canonical = customers.get(new_id) or {}
        if not canonical.get('qbo_id') and duplicate.get('qbo_id'):
            canonical['qbo_id'] = duplicate.get('qbo_id')
        customers.pop(old_id, None)

    if invoices_changed:
        save_invoices(invoices)
    if payments_changed:
        save_payments(payments)
    if orders_changed:
        save_orders(orders)
    if quotes_changed:
        save_quotes(quotes)
    if users_changed:
        save_users(users)
    if racks_changed:
        save_racks(racks)
    if links_changed:
        quickbooks.save_links(links)
    save_customers(customers)
    canada_id = next(
        (customer_id for customer_id, customer in customers.items()
         if isinstance(customer, dict) and customer.get('books_entity') == 'ca'),
        None,
    )
    return canada_id


def _issuer_choices(customer_id, customer, invoices, payments, orders=None, links=None):
    """Companies this customer can be filtered by.

    A formal account counts. So does an order, invoice, payment, or QuickBooks
    link already stored for that company, even when the account record was
    never added. A customer with no issuer yet stays available to both.
    """
    import customer_accounts
    found = []
    if customer.get('books_entity') == 'ca' or customer_accounts.is_canada_books_customer(customer_id, customer):
        # Ora Glass Inc bills the Canada company. That record has no selling account.
        found.append('us')
    elif not customer_accounts.is_us_books_customer(customer_id, customer):
        customer_accounts.ensure_accounts(customer)
    for entity in customer_accounts.ENTITIES:
        if customer_accounts.account(customer, entity):
            found.append(entity)
    for invoice in invoices or []:
        if invoice.get('customer_id') != customer_id or invoice.get('voided'):
            continue
        if document_type(invoice) != 'invoice':
            continue
        found.append(customer_accounts.document_entity(invoice))
    for payment in payments or []:
        if payment.get('customer_id') != customer_id or payment.get('voided'):
            continue
        stored = str(payment.get('issuer') or '').lower()
        if stored not in customer_accounts.ENTITIES:
            stored = 'ca' if str(payment.get('currency') or '').lower() == 'cad' else 'us'
        found.append(stored)
    for order in orders or []:
        if not isinstance(order, dict) or order.get('customer_id') != customer_id:
            continue
        if str(order.get('status') or '').lower() == 'voided':
            continue
        found.append(customer_accounts.document_entity(order, customer_accounts.home_entity(customer)))
    for link in links or []:
        if not isinstance(link, dict) or link.get('kind') != 'customer':
            continue
        if str(link.get('erp_id') or '') != str(customer_id):
            continue
        connection = str(link.get('connection') or 'us').lower()
        if connection in customer_accounts.ENTITIES:
            found.append(connection)
    choices = []
    for entity in found:
        if entity in customer_accounts.ENTITIES and entity not in choices:
            choices.append(entity)
    if not choices and not customer_accounts.is_issuing_company_customer(customer_id, customer):
        return list(customer_accounts.ENTITIES)
    return choices


@app.route('/api/order-customers', methods=['GET'])
@login_required
def order_customer_choices():
    """Customers a staff member can attach to a production order."""
    user = current_user()
    if user.get('role') == 'customer' or not (
        user_has_module(user, 'quote-history') or user_has_module(user, 'orders')
        or user_has_module(user, 'invoices') or user_has_module(user, 'financial')
    ):
        return json_error('Access denied', 403)
    reconcile_duplicate_customers()
    import customer_accounts
    import quickbooks
    tiers = load_tiers()
    invoices = load_invoices()
    payments = load_payments()
    orders = load_orders()
    links = quickbooks.load_links()
    rows = []
    for customer_id, customer in load_customers().items():
        if customer.get('status') == 'inactive':
            continue
        if customer_accounts.is_us_books_customer(customer_id, customer):
            continue
        intercompany = customer_accounts.is_canada_books_customer(customer_id, customer)
        tier = customer.get('tier') or ''
        known = tier if tier in tiers else ''
        rows.append({
            'id': customer_id,
            'name': customer.get('name') or '',
            'tier': known,
            'tier_label': tier_label(known, tiers) if known else '',
            'kind': 'account',
            'province': customer.get('province') or '',
            'country': customer.get('country') or '',
            'currency': _required_currency(customer),
            'accounts': _issuer_choices(customer_id, customer, invoices, payments, orders, links),
            'intercompany': intercompany,
        })
    rows.sort(key=lambda row: (row['name'].lower(), row['id']))
    return jsonify(rows)


@app.route('/api/order-projects', methods=['GET'])
@module_required('orders')
def order_project_choices():
    """Job names the viewer can filter by. A customer only sees their own."""
    user = current_user()
    customer_id = clean_text(request.args.get('customer_id'), 80)
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id') or ''
    found = []
    seen = set()
    for order in orders_visible_to(user, load_orders()):
        if customer_id and order.get('customer_id') != customer_id:
            continue
        project = str(order.get('project') or order.get('job') or '').strip()
        key = project.casefold()
        if not project or key in seen:
            continue
        seen.add(key)
        found.append(project)
    found.sort(key=str.casefold)
    return jsonify(found)


def _order_prices_visible(user):
    """Management and Ora Glass see production prices. Sales force never sees company-tier amounts."""
    if not user or user.get('role') != 'customer':
        return True
    return customer_subrole(user) == 'management'


def orders_visible_to(user, orders):
    """Customers see every order for their company. Staff see every order."""
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id')
        return [order for order in orders if order.get('customer_id') == customer_id]
    return list(orders)


def format_pacific(value):
    """Show an approval timestamp in Pacific time, for example 2026-11-18 7:37 AM PT."""
    text = str(value or '').strip()
    if not text:
        return ''
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    local = parsed.astimezone(ZoneInfo('America/Los_Angeles'))
    hour = local.strftime('%I').lstrip('0') or '12'
    return f"{local:%Y-%m-%d} {hour}:{local:%M} {local:%p} PT"


SPEC_KEYS = (
    'glass1', 'temper1', 'spacer1', 'sealant1',
    'glass2', 'temper2', 'spacer2', 'sealant2',
    'glass3', 'temper3', 'width', 'height', 'unit',
)
MONEY_LOG_FIELDS = {
    'discount', 'discount_amount', 'extra_charge', 'total', 'igu_subtotal', 'igu_total', 'extras_total',
}


def _dimension(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    if abs(number - round(number)) < 1e-9:
        return int(round(number))
    return round(number, 4)


def _known_priced_name(name):
    if not name or name == 'n/a':
        return True
    import pricing_catalog
    return name in pricing_catalog.known_names()


def _scrub_shown_text(value):
    """Remove copy-history sentences from text that a screen or PDF will show."""
    if isinstance(value, str):
        return strip_copy_history(value)
    if isinstance(value, dict):
        return {key: _scrub_shown_text(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_shown_text(item) for item in value]
    return value


def _shown_order_line(item):
    row = production.present_order_line(item)
    if isinstance(row.get('remarks'), str):
        row['remarks'] = strip_copy_history(row.get('remarks'))
    return row


def _shown_order_items(items):
    import documents
    rows = [_shown_order_line(item) if isinstance(item, dict) else item for item in items or []]
    return documents.describe_items(rows)


def _packing_lines_for(order, entry):
    import packing
    catalog = {row['serial']: row for row in packing.serial_catalog(order)}
    lines = []
    for line in (entry or {}).get('lines') or []:
        try:
            serial = int(line.get('serial'))
        except (TypeError, ValueError):
            continue
        info = catalog.get(serial)
        if not info:
            continue
        rack = str(line.get('rack') or (entry or {}).get('rack') or '').strip()
        lines.append({
            'serial': serial,
            'floor': info['floor'],
            'product': info['product'],
            'size': info['size'],
            'qty': line.get('qty') or 0,
            'rack': rack,
        })
    return lines


def _intercompany_invoiced_by_serial(order):
    linked = {
        row.get('id') for row in load_invoices()
        if isinstance(row, dict) and row.get('order_id') == order.get('id') and row.get('kind') == 'intercompany' and not row.get('voided')
    }
    totals = {}
    for shipment in order.get('shipments') or []:
        if shipment.get('invoice_id') not in linked:
            continue
        for line in shipment.get('lines') or []:
            try:
                serial = int(line.get('serial'))
                qty = int(line.get('qty') or 0)
            except (TypeError, ValueError):
                continue
            totals[serial] = totals.get(serial, 0) + qty
    return totals


def _invoice_documents(order, kind):
    rows = []
    for row in load_invoices():
        if not isinstance(row, dict) or row.get('order_id') != order.get('id') or row.get('voided'):
            continue
        if document_type(row) != 'invoice':
            continue
        row_kind = row.get('kind') or 'customer'
        if kind == 'intercompany':
            if row_kind == 'intercompany':
                rows.append(row)
        elif row_kind != 'intercompany':
            rows.append(row)
    return rows


def _invoiced_qty_by_serial(order, kind):
    """Pieces already on a live invoice of this kind, keyed by production serial."""
    totals = {}
    blanket = False
    for row in _invoice_documents(order, kind):
        glass = [
            line for line in (row.get('items') or [])
            if line.get('kind') not in {'irregular_surcharge', 'dwg_creation'}
        ]
        numbered = False
        for line in glass:
            try:
                serial = int(line.get('serial'))
                qty = int(line.get('pcs') or line.get('qty') or 0)
            except (TypeError, ValueError):
                continue
            if qty > 0:
                numbered = True
                totals[serial] = totals.get(serial, 0) + qty
        if glass and not numbered:
            blanket = True
    if blanket:
        import packing
        for row in packing.serial_catalog(order):
            totals[row['serial']] = max(totals.get(row['serial'], 0), int(row.get('ordered') or 0))
    if kind == 'intercompany':
        for serial, qty in _intercompany_invoiced_by_serial(order).items():
            totals[serial] = max(totals.get(serial, 0), qty)
    return totals


def _needs_intercompany(order):
    import quickbooks
    customer = _order_customer(order)
    return bool(quickbooks.is_canadian(customer) or shipments.is_open_windows(customer))


def _unbilled_packed(order, kind):
    """Packed pieces that are not yet on an invoice of this kind. Index to quantity."""
    import packing
    if not (order or {}).get('packing_lists'):
        return {}
    billed = _invoiced_qty_by_serial(order, kind)
    chosen = {}
    for row in packing.packing_progress(order)['serials']:
        left = max(0, int(row.get('packed') or 0) - int(billed.get(row['serial'], 0)))
        if left > 0:
            chosen[row['index']] = left
    return chosen


def _scale_addon(item, ratio):
    """A line add-on follows its glass quantity, so a partial invoice takes the same share."""
    if ratio <= 0:
        return None
    scaled = dict(item)
    amount = round(money(item.get('total')) * ratio, 2)
    if amount <= 0:
        return None
    scaled['total'] = amount
    scaled['price_pc'] = amount
    scaled['unit_price'] = amount
    return scaled


def _limit_to_unbilled(order, items, kind):
    """Drop invoice lines whose serials are already billed, so a piece is never billed twice."""
    import packing
    billed = _invoiced_qty_by_serial(order, kind)
    catalog = {row['serial']: row for row in packing.serial_catalog(order)}
    kept = []
    pending = []
    last_ratio = None

    def flush(ratio):
        for charge in pending:
            scaled = _scale_addon(charge, ratio)
            if scaled:
                kept.append(scaled)
        pending.clear()

    for item in items or []:
        if item.get('kind') in _CHARGE_KINDS:
            pending.append(item)
            continue
        if pending:
            flush(0 if last_ratio is None else last_ratio)
        try:
            serial = int(item.get('serial'))
            pcs = int(item.get('pcs') or 0)
        except (TypeError, ValueError):
            kept.append(item)
            last_ratio = 1
            continue
        ordered = int((catalog.get(serial) or {}).get('ordered') or pcs)
        left = max(0, ordered - int(billed.get(serial, 0)))
        take = min(pcs, left)
        if take <= 0:
            last_ratio = 0
            continue
        ratio = take / pcs if pcs else 0
        if take == pcs:
            kept.append(item)
        else:
            scaled = dict(item)
            scaled['pcs'] = take
            scaled['qty'] = take
            scaled['total'] = round(money(item.get('total')) * ratio, 2)
            scaled['sqf'] = round(float(item.get('sqf') or 0) * ratio, 2)
            kept.append(scaled)
        last_ratio = ratio
    if pending:
        flush(0 if last_ratio is None else last_ratio)
    return kept


def _marked_in_quickbooks(order):
    manual = (order or {}).get('qb_manual')
    return isinstance(manual, dict) and bool(manual.get('at'))


def _customer_allows_manual_qb(order):
    """Temporary per-customer switch. Missing means off. Already marked orders are unchanged."""
    customer = load_customers().get((order or {}).get('customer_id') or '') or {}
    return bool(customer.get('qb_manual_invoicing'))


def _enable_open_windows_manual_invoicing():
    """Turn the temporary switch on for Open Windows once. A later off is left off."""
    customers = load_customers()
    changed = False
    for customer_id, customer in list(customers.items()):
        if not isinstance(customer, dict):
            continue
        if 'qb_manual_invoicing' in customer:
            continue
        name = str(customer.get('name') or '').strip().casefold()
        if customer_id == 'open-windows' or name in {'open windows', 'open windows inc'}:
            customer['qb_manual_invoicing'] = True
            changed = True
    if changed:
        save_customers(customers)
        logger.info('Open Windows can be invoiced manually in QuickBooks until that switch is turned off.')


def _qb_order_view(order, user):
    """What the order page shows about a QuickBooks invoice that was not created here."""
    import qb_links
    manual = order.get('qb_manual') if isinstance(order.get('qb_manual'), dict) else {}
    marked = _marked_in_quickbooks(order)
    payment = qb_links.payment_view(order.get('id')) if marked else {'pending': False, 'paid': False, 'invoices': []}
    staff = bool(user) and user.get('role') != 'customer'
    can_mark = (
        staff and can_issue_invoices(user) and order_status(order) != 'voided'
        and not marked and _customer_allows_manual_qb(order)
    )
    paid_link = marked and qb_links.any_paid(order.get('id'))
    line_amounts = [
        row.get('amount') for row in (payment.get('invoices') or []) if row.get('amount') is not None
    ]
    split_reasons = []
    for row in payment.get('invoices') or []:
        reason = str(row.get('reason') or '').strip()
        if reason and reason not in split_reasons:
            split_reasons.append(reason)
    conflicts = order.get('qb_conflicts') if isinstance(order.get('qb_conflicts'), list) else []
    return {
        'qb_manual': marked,
        'qb_marked_by': manual.get('by') or '',
        'qb_marked_at': manual.get('at') or '',
        'qb_marked_at_label': format_pacific(manual.get('at')) if marked else '',
        'qb_numbers': qb_links.typed_numbers(order) if marked else [],
        'qb_invoices': payment.get('invoices') or [],
        'qb_line_amount': round(sum(float(value) for value in line_amounts), 2) if line_amounts else None,
        'qb_split_reason': ' '.join(split_reasons),
        'qb_conflicts': conflicts if staff else [],
        'qb_pending': marked and payment.get('pending'),
        'qb_paid': bool(payment.get('paid')),
        'qb_balance': payment.get('balance'),
        'can_mark_qb': can_mark,
        'can_unmark_qb': staff and can_issue_invoices(user) and marked and not paid_link,
    }


def _customer_invoice_state(order):
    """Ready as soon as packed pieces are not yet invoiced. Invoiced only when every piece is billed."""
    if _marked_in_quickbooks(order):
        return 'invoiced', 'Invoiced'
    if (order or {}).get('legacy'):
        return 'not_invoiced', 'Not invoiced'
    if order.get('remake') and not order.get('charge_customer'):
        return 'not_invoiced', 'Not charged'
    if not order.get('packing_lists'):
        has_customer_invoice = bool(_invoice_documents(order, 'customer')) or bool(order.get('customer_invoice_id'))
        if has_customer_invoice:
            return 'invoiced', 'Invoiced'
        if shipments.shipment_progress(order)['fully_shipped']:
            return 'ready', 'Ready to invoice'
        return 'not_invoiced', 'Not invoiced'
    import packing
    progress = packing.packing_progress(order)
    customer_billed = _invoiced_qty_by_serial(order, 'customer')
    canada = _needs_intercompany(order)
    intercompany_billed = _invoiced_qty_by_serial(order, 'intercompany') if canada else {}
    fully_customer = all(int(customer_billed.get(row['serial'], 0)) >= int(row['ordered']) for row in progress['serials'])
    fully_intercompany = (not canada) or all(
        int(intercompany_billed.get(row['serial'], 0)) >= int(row['ordered']) for row in progress['serials']
    )
    if progress['serials'] and fully_customer and fully_intercompany:
        return 'invoiced', 'Invoiced'
    customer_waiting = any(int(row['packed']) > int(customer_billed.get(row['serial'], 0)) for row in progress['serials'])
    intercompany_waiting = canada and any(
        int(row['packed']) > int(intercompany_billed.get(row['serial'], 0)) for row in progress['serials']
    )
    if customer_waiting or intercompany_waiting:
        ic_caught_up = customer_waiting and not intercompany_waiting
        if ic_caught_up and (
            order.get('customer_invoice_deferred') or _invoice_documents(order, 'intercompany')
        ):
            return 'pending', 'Customer invoice pending'
        return 'ready', 'Ready to invoice'
    if int(progress['totals'].get('bo') or 0) > 0:
        return 'partial', 'Partially invoiced'
    return 'not_invoiced', 'Not invoiced'


def _can_invoice_packed(order):
    if _marked_in_quickbooks(order):
        return False
    if (order or {}).get('legacy') or not (order or {}).get('packing_lists'):
        return False
    if order.get('remake') and not order.get('charge_customer'):
        return False
    if _unbilled_packed(order, 'customer'):
        return True
    return bool(_needs_intercompany(order) and _unbilled_packed(order, 'intercompany'))


def _known_rack_numbers():
    import racks as rack_book
    return {str(number) for number in (rack_book.load_rows() or {})}


def _rack_ref(number, known):
    text = str(number or '').strip()
    if not text:
        return None
    return {'number': text, 'known': text in known}


def _packing_payload(order, staff):
    import packing
    progress = packing.packing_progress(order)
    known = _known_rack_numbers()
    billed = _invoiced_qty_by_serial(order, 'intercompany')
    customer_billed = _invoiced_qty_by_serial(order, 'customer')
    racks_by_serial = {}
    for entry in order.get('packing_lists') or []:
        if not entry.get('current', True):
            continue
        for line in entry.get('lines') or []:
            try:
                serial = int(line.get('serial'))
            except (TypeError, ValueError):
                continue
            ref = _rack_ref(line.get('rack') or entry.get('rack'), known)
            if not ref:
                continue
            bucket = racks_by_serial.setdefault(serial, [])
            if all(item['number'] != ref['number'] for item in bucket):
                bucket.append(ref)
    for row in progress['serials']:
        row['intercompany_invoiced'] = billed.get(row['serial'], 0)
        row['customer_invoiced'] = customer_billed.get(row['serial'], 0)
        row['shipped'] = shipments.shipped_qty(order, row['index'])
        row['racks'] = racks_by_serial.get(row['serial'], [])
    current = []
    history = []
    for entry in order.get('packing_lists') or []:
        lines = _packing_lines_for(order, entry)
        for line in lines:
            line['rack_known'] = bool(line.get('rack')) and line['rack'] in known
        legacy_lines = []
        for line in entry.get('legacy_lines') or []:
            if not isinstance(line, dict):
                continue
            legacy_lines.append({
                'serial': line.get('serial'),
                'qty': line.get('qty') or 0,
                'floor': line.get('floor') or '',
                'description': line.get('description') or '',
                'width_mm': line.get('width_mm'),
                'height_mm': line.get('height_mm'),
                'label': line.get('label') or 'Legacy / not in ERP',
                'rack': line.get('rack') or entry.get('rack') or '',
            })
        ambiguous_lines = []
        for line in entry.get('ambiguous_lines') or []:
            if not isinstance(line, dict):
                continue
            ambiguous_lines.append({
                'serial': line.get('serial'),
                'qty': line.get('qty') or 0,
                'floor': line.get('floor') or '',
                'description': line.get('description') or '',
                'width_mm': line.get('width_mm'),
                'height_mm': line.get('height_mm'),
                'reason': line.get('reason') or '',
                'candidates': line.get('candidates') or [],
            })
        shown = {
            'id': entry.get('id'),
            'number': entry.get('number') or '',
            'rack': entry.get('rack') or '',
            'rack_known': bool(str(entry.get('rack') or '').strip()) and str(entry.get('rack')).strip() in known,
            'date': entry.get('date') or '',
            'filename': entry.get('filename') or '',
            'uploaded_at': entry.get('uploaded_at') or '',
            'total_pcs': entry.get('total_pcs'),
            'total_sqft': entry.get('total_sqft'),
            'weight': entry.get('weight'),
            'lines': lines,
            'legacy_lines': legacy_lines,
            'ambiguous_lines': ambiguous_lines,
        }
        if staff:
            shown['uploaded_by'] = entry.get('uploaded_by') or ''
            shown['unmatched'] = entry.get('unmatched') or []
        if entry.get('current', True):
            current.append(shown)
        elif staff:
            history.append(shown)
    payload = {
        'pack_status': progress['status'],
        'pack_status_label': progress['status_label'],
        'packing_totals': progress['totals'],
        'packing_serials': progress['serials'],
        'packing_lists': current,
    }
    if staff:
        payload['packing_history'] = history
    return payload


def _can_create_remake(user):
    """Admin, sales, and production can send a service order. Customers cannot."""
    return bool(user) and user.get('role') in {'admin', 'sales', 'production'}


def _remake_number(parent, orders):
    label = str((parent or {}).get('number') or (parent or {}).get('id') or '')
    prefix = f'{label}-R'
    taken = []
    for order in orders or []:
        if order.get('remake_of') != (parent or {}).get('id'):
            continue
        suffix = str(order.get('number') or '')
        if suffix.startswith(prefix) and suffix[len(prefix):].isdigit():
            taken.append(int(suffix[len(prefix):]))
    return f'{prefix}{max(taken or [0]) + 1}'


def _remake_view(order):
    orders = load_orders()
    parent = next((row for row in orders if row.get('id') == order.get('remake_of')), None)
    import packing
    import shipments as shipment_rules
    children = []
    for other in orders:
        if other.get('remake_of') != order.get('id'):
            continue
        progress = packing.packing_progress(other)
        shipped = shipment_rules.shipment_progress(other)
        if shipped['fully_shipped']:
            ship_label = 'Shipped'
        elif shipped['shipped_pcs'] > 0:
            ship_label = 'Partially shipped'
        else:
            ship_label = 'Not shipped'
        children.append({
            'id': other.get('id'),
            'number': other.get('number') or str(other.get('id') or ''),
            'status': order_status(other),
            'status_label': _order_review_label(other),
            'charge_customer': bool(other.get('charge_customer')),
            'reason': other.get('remake_reason') or '',
            'pack_status': progress['status'],
            'pack_status_label': progress['status_label'] or 'Not packed',
            'ship_status_label': ship_label,
            'packed': progress['totals']['packed'],
            'bo': progress['totals']['bo'],
            'shipped': shipped['shipped_pcs'],
        })
    children.sort(key=lambda row: row.get('number') or '')
    return {
        'number': order.get('number') or '',
        'remake': bool(order.get('remake')),
        'remake_of': order.get('remake_of'),
        'remake_of_number': (parent or {}).get('number') or (str(parent.get('id')) if parent else ''),
        'remake_reason': order.get('remake_reason') or '',
        'charge_customer': bool(order.get('charge_customer')) if order.get('remake') else None,
        'remakes': children,
    }


def _remake_line(source, qty, serial, reason):
    item = json.loads(json.dumps(source))
    try:
        ordered = int(item.get('pcs') or 0)
    except (TypeError, ValueError):
        ordered = 0
    each = item.get('price_pc')
    if each in (None, ''):
        each = item.get('unit_price')
    if each in (None, '') and ordered:
        each = money(item.get('total')) / ordered
    each = money(each)
    item['pcs'] = qty
    item['qty'] = qty
    item['price_pc'] = each
    item['unit_price'] = each
    item['total'] = round(each * qty, 2)
    item['source_serial'] = serial
    if reason:
        existing = strip_copy_history(item.get('remarks') or '')
        item['remarks'] = f'{existing} {reason}'.strip() if existing else reason
    return item


def _public_drawings(order):
    numbers = {}
    for item in (order or {}).get('items') or []:
        if isinstance(item, dict) and item.get('line_id') and item.get('line_number') not in (None, ''):
            numbers[str(item.get('line_id'))] = item.get('line_number')
    rows = []
    for drawing in (order or {}).get('drawings') or []:
        if not isinstance(drawing, dict):
            continue
        number = drawing.get('line_number')
        if number in (None, ''):
            number = numbers.get(str(drawing.get('line_id') or ''))
        rows.append({
            'line_id': drawing.get('line_id'),
            'line_number': number if number not in (None, '') else '',
            'filename': drawing.get('filename') or '',
            'is_dwg': bool(drawing.get('is_dwg')),
            'uploaded_at': drawing.get('uploaded_at') or '',
        })
    return rows


def order_for_viewer(order, user, with_coverage=False):
    status = order_status(order)
    summary, _error = price_summary(
        order.get('items') or [],
        order.get('discount') or {'type': 'percent', 'value': 0},
        order.get('extra_charges') or [],
    )
    from billing import apply_additional_discount
    summary = apply_additional_discount(summary or {
        'igu_subtotal': 0, 'igu_total': 0, 'total': 0, 'discount_amount': 0,
        'discount': {'type': 'percent', 'value': 0}, 'extra_charges': [], 'extras_total': 0,
    }, order.get('additional_discount_percent'))
    base = {
        'id': order.get('id'),
        'quote_id': order.get('quote_id'),
        'customer_id': order.get('customer_id'),
        'company': order.get('company') or '',
        'legacy': bool(order.get('legacy')),
        'packing_leftover': bool(order.get('packing_leftover')),
        'leftover_of': list(order.get('leftover_of') or []),
        'project': order.get('project') or '',
        'po': order.get('po') or order.get('customer_po') or '',
        'job_address': order.get('job_address') or '',
        'notes': strip_copy_history(order.get('notes') or ''),
        'approved_by': order.get('approved_by'),
        'converted_by': order.get('converted_by') or order.get('approved_by') or '',
        'approved_at': order.get('approved_at'),
        'approved_at_display': format_pacific(order.get('approved_at')),
        'date': order.get('date'),
        'currency': order.get('currency') or 'usd',
        'issuer': _order_books_issuer(order),
        'tier': order.get('tier'),
        'tier_label': tier_label(order.get('tier')) or order.get('tier_label'),
        'status': status,
        'status_label': _order_review_label(order),
        'voided_by': order.get('voided_by') or '',
        'voided_at': order.get('voided_at') or '',
        'voided_at_display': format_pacific(order.get('voided_at')),
        'void_reason': order.get('void_reason') or '',
        'can_void': _can_void(user, order),
        **_remake_view(order),
        **_review_payload(order, user),
        'invoice_id': order.get('invoice_id'),
        'invoice_number': order.get('invoice_number'),
        'acting_label': order.get('acting_label') or '',
        'by_admin': bool(order.get('by_admin')),
        'delivery_creates_invoice': not (
            (order.get('remake') and not order.get('charge_customer'))
            or order.get('legacy')
            or order.get('shipments')
            or order.get('invoice_id')
        ),
        'delivery_confirm': _delivery_confirm(order),
        'drawings': _public_drawings(order),
        'ship_province': order.get('ship_province') or '',
        'tax_label': order.get('tax_label') or '',
        'tax_lines': order.get('tax_lines') or [],
        'tax_total': order.get('tax_total') or 0,
        'pretax_total': order.get('pretax_total') if order.get('pretax_total') not in (None, '') else order.get('total'),
        'seller_gst_number': order.get('seller_gst_number') or '',
        'documents': [],
    }
    staff_view = user.get('role') != 'customer'
    if staff_view:
        base['assign_orders'] = [
            {'id': row.get('id'), 'project': row.get('project') or '', 'company': row.get('company') or ''}
            for row in load_orders()
            if isinstance(row, dict)
            and row.get('customer_id') == order.get('customer_id')
            and not row.get('legacy')
            and str(row.get('status') or '').lower() not in {'voided', 'delivered'}
        ]
    if staff_view and order.get('legacy'):
        base['reassign_orders'] = [
            {'id': row.get('id'), 'project': row.get('project') or '', 'company': row.get('company') or ''}
            for row in load_orders()
            if row.get('customer_id') == order.get('customer_id') and not row.get('legacy') and row.get('id') != order.get('id')
            and str(row.get('status') or '').lower() != 'delivered'
        ]
    if staff_view and order.get('fx_rate') not in (None, ''):
        base['fx_rate'] = order.get('fx_rate')
    import quickbooks
    documents = []
    for row in load_invoices():
        if row.get('order_id') != order.get('id'):
            continue
        document = {
            'id': row.get('id'),
            'number': row.get('number'),
            'doc_type': document_type(row),
            'issuer': row.get('issuer') or 'us',
            'kind': row.get('kind') or 'customer',
            'currency': row.get('currency') or 'usd',
            'qbo_warning': row.get('qbo_warning') or '',
            'qbo_settings_url': quickbooks.settings_url(row.get('qbo_warning') or row.get('qbo_error') or '', row.get('issuer') or 'us') if (row.get('qbo_warning') or row.get('qbo_error')) else '',
            'total': money(row.get('total')),
            'voided': bool(row.get('voided')),
        }
        if staff_view:
            document['fx_rate'] = row.get('fx_rate')
            document['fx_date'] = _shown_fx_date(row)
            document['fx_source'] = row.get('fx_source') or ''
        documents.append(document)
    base['documents'] = documents
    base['pst_number'] = order.get('pst_number') or ''
    base['qst_number'] = order.get('qst_number') or ''
    base.update(_packing_payload(order, user.get('role') != 'customer'))
    invoice_state, invoice_label = _customer_invoice_state(order)
    base['invoice_state'] = invoice_state
    base['invoice_state_label'] = invoice_label
    base['needs_intercompany'] = _needs_intercompany(order)
    base['can_invoice_packed'] = _can_invoice_packed(order)
    base.update(_qb_order_view(order, user))
    linked_quote = None
    if order.get('quote_id'):
        linked_quote = next((row for row in load_quotes() if row.get('id') == order.get('quote_id')), None)
    base.update(_append_state(linked_quote or {}, [order]))
    base['source_filenames'] = _source_filenames(linked_quote or {})
    if not _order_prices_visible(user):
        items = []
        for item in _shown_order_items(order.get('items') or []):
            spec = item.get('spec') if isinstance(item.get('spec'), dict) else {}
            items.append({
                'name': item.get('name') or '',
                'sqf': item.get('sqf'),
                'pcs': item.get('pcs'),
                'line_number': item.get('line_number') or '',
                'source_filename': item.get('source_filename') or '',
                'spec': {
                    'width': spec.get('width'),
                    'height': spec.get('height'),
                    'unit': spec.get('unit'),
                    'glass1': spec.get('glass1'),
                },
            })
        changelog = []
        for entry in order.get('changelog') or []:
            changes = []
            for change in entry.get('changes') or []:
                if change.get('field') in MONEY_LOG_FIELDS:
                    continue
                if change.get('field') == 'line':
                    changes.append({
                        'field': 'line',
                        'action': change.get('action'),
                        'old': _public_line_log(change.get('old'), False),
                        'new': _public_line_log(change.get('new'), False),
                    })
                else:
                    changes.append(change)
            if changes:
                changelog.append({'at': entry.get('at'), 'user': entry.get('user'), 'changes': changes})
        base.update({'items': items, 'changelog': _scrub_shown_text(changelog), 'prices_visible': False})
        return base
    view = dict(base)
    shown_items = _shown_order_items(order.get('items') or [])
    if user.get('role') == 'customer':
        shown_items = [
            {key: value for key, value in item.items() if not str(key).startswith('internal_')}
            if isinstance(item, dict) else item
            for item in shown_items
        ]
    view['items'] = shown_items
    view['shipping'] = shipments.shipment_progress(order)
    view['shipments'] = _public_shipments(order)
    view['billing_mode'] = _billing_mode(order)
    view['partial_invoicing'] = bool(order.get('partial_invoicing'))
    view['discount'] = summary.get('discount') or {'type': 'percent', 'value': 0}
    view['discount_amount'] = summary.get('discount_amount', 0)
    view['additional_discount_percent'] = summary.get('additional_discount_percent') or 0
    view['additional_discount_amount'] = summary.get('additional_discount_amount') or 0
    if user.get('role') != 'customer':
        view['price_addon_percent'] = _percent(order.get('price_addon_percent'), 1000)
    view['extra_charges'] = summary.get('extra_charges') or []
    view['igu_subtotal'] = summary.get('igu_subtotal', money(order.get('total')))
    view['igu_total'] = summary.get('igu_total', view['igu_subtotal'])
    view['extras_total'] = summary.get('extras_total', 0)
    view['total'] = summary.get('total', money(order.get('total')))
    view['changelog'] = _scrub_shown_text(list(order.get('changelog') or []))
    view['prices_visible'] = True
    if with_coverage:
        customer = dict(load_customers().get(order.get('customer_id') or '') or {})
        customer.setdefault('id', order.get('customer_id'))
        view['coverage'] = coverage(view, customer, load_orders(), load_invoices(), load_payments())
    return view


def _public_line_log(snapshot, prices):
    if not isinstance(snapshot, dict):
        return None
    if prices:
        return snapshot
    return {
        'name': snapshot.get('name') or '',
        'pcs': snapshot.get('pcs'),
        'width': snapshot.get('width'),
        'height': snapshot.get('height'),
        'unit': snapshot.get('unit') or '',
        'glass1': snapshot.get('glass1') or '',
    }


def _usable_size_spec(spec):
    if not isinstance(spec, dict):
        return False
    glass = spec.get('glass1') or ''
    if not glass or glass == 'n/a':
        return False
    return area_sqf(spec.get('width'), spec.get('height'), spec.get('unit')) > 0


def _order_only_from_request(data, customers, tiers, user, suggested=None):
    new_customer = data.get('new_customer')
    if not isinstance(new_customer, dict):
        return None, None, 'Choose a customer.'
    name = clean_text(new_customer.get('name'), 200)
    if not name:
        return None, None, 'Customer name is required.'
    tier, error = _tier_for_new_customer(data, new_customer, tiers, suggested)
    if error:
        return None, None, error
    customer_id = new_customer_id(name, customers)
    customer = blank_customer(customer_id, name, tier)
    customer['kind'] = 'account'
    customer['contact'] = clean_text(new_customer.get('contact'), 120)
    customer['email'] = clean_text(new_customer.get('email'), 200)
    customer['phone'] = clean_text(new_customer.get('phone'), 40)
    import documents
    customer['address'] = documents.normalize_address_part(clean_text(new_customer.get('address'), 300))
    country = clean_text(new_customer.get('country') or 'United States', 80)
    customer['country'] = 'Canada' if country.lower() in {'canada', 'ca'} else 'United States'
    terms_error = apply_payment_terms(customer, new_customer)
    if terms_error:
        return None, None, terms_error
    if user.get('role') == 'admin':
        credit_error = apply_credit_limit(customer, {
            'credit_limit': new_customer.get('credit_limit', 0),
            'credit_currency': new_customer.get('credit_currency') or 'usd',
        })
        if credit_error:
            return None, None, credit_error
    else:
        customer['credit_limit'] = 0
        customer['credit_currency'] = 'usd'
    _lock_credit_currency(customer)
    customers[customer_id] = customer
    save_customers(customers)
    return customer_id, customer, None


def _customer_for_staff_order(data, customers, tiers, user, suggested=None):
    """Staff pick a saved customer, or create a normal customer from the quote."""
    if isinstance(data.get('new_customer'), dict):
        return _order_only_from_request(data, customers, tiers, user, suggested)
    customer_id = clean_text(data.get('customer_id'), 64)
    if not customer_id or not ID_RE.fullmatch(customer_id):
        return None, None, 'Choose a customer.'
    customer = customers.get(customer_id)
    if not customer:
        return None, None, 'Unknown customer.'
    if (customer.get('tier') or '') not in tiers and data.get('tier') not in (None, ''):
        tier, error = _chosen_tier(data.get('tier'), tiers)
        if error:
            return None, None, error
        customer['tier'] = tier
        customers[customer_id] = customer
        save_customers(customers)
    return customer_id, customer, None


@app.route('/api/quotes/<int:quote_id>/order', methods=['POST'])
@module_required('quote-history')
def convert_quote_to_order(quote_id):
    user = current_user()
    staff = staff_can_order(user)
    customer_order = can_place_production_orders(user)
    if not staff and not customer_order:
        return json_error('You are not allowed to send a quote to production.', 403)
    if request.files or (request.content_type or '').startswith('multipart/'):
        data = request.form.to_dict(flat=True)
        if data.get('new_customer'):
            try:
                data['new_customer'] = json.loads(data['new_customer'])
            except (TypeError, ValueError):
                return json_error('Customer details could not be read.', 400)
    else:
        data = json_body()
        if data is None:
            data = {}
    quotes = load_quotes()
    quote = next((row for row in quotes if row.get('id') == quote_id), None)
    if not quote:
        return json_error('Not found', 404)
    if customer_order:
        if quote.get('customer_id') != user.get('customer_id'):
            return json_error('Not found', 404)
        if not quotes_visible_to(user, [quote]):
            return json_error('Not found', 404)
    if quote.get('type') != 'size':
        return json_error('Only per-size quotes can be sent to production.', 400)
    if quote.get('order_id'):
        return json_error('This quote was already sent to production.', 409)
    items = quote.get('items') or []
    if not items:
        return json_error('This quote has no lines.', 400)
    customers = load_customers()
    tiers = load_tiers()
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id')
        customer = customers.get(customer_id or '') or {}
        company_tier = _company_tier(customer, tiers)
        company = customer.get('name') or quote.get('company') or ''
    else:
        suggested = suggested_order_tier(quote, tiers)
        customer_id, customer, error = _customer_for_staff_order(data, customers, tiers, user, suggested)
        if error:
            return json_error(error, 400)
        company_tier = _company_tier(customer, tiers)
        company = customer.get('name') or ''
    if not quote.get('fx_rate'):
        quote['fx_rate'] = _stored_fx(quote)
    currency = str(quote.get('currency') or 'usd').lower()
    import customer_accounts
    requested = quote.get('issuer') if quote.get('issuer') in customer_accounts.ENTITIES else ''
    if requested and customer_accounts.account(customer, requested):
        selling_entity = requested
    else:
        selling_entity = customer_accounts.home_entity(customer)
    selling_account, account_error = customer_accounts.require_account(customer, selling_entity)
    if account_error:
        return json_error(account_error, 400)
    expected = selling_account['currency']
    currency_notice = None
    if currency != expected:
        currency_notice = f'Converted this quote to {expected.upper()} for {company}.'
        quote_tier = quote.get('tier') or company_tier
        converted = _repriced_quote_items(quote.get('items'), quote_tier, expected, tiers, _stored_fx(quote))
        quote['items'] = expand_irregular_lines(converted, load_pricing_settings()['irregular_shape_surcharge'])
        quote['currency'] = expected
        items = quote['items']
        currency = expected
    priced_items = []
    for item in items:
        if item.get('kind') == 'irregular_surcharge':
            continue
        spec = item.get('spec') if isinstance(item.get('spec'), dict) else None
        if not _usable_size_spec(spec):
            return json_error('This quote does not include the size inputs needed to reprice it.', 400)
        priced = _reprice(
            spec, item.get('pcs'), company_tier, currency, tiers, _stored_fx(quote),
            _price_factor((customer or {}).get('price_addon_percent')),
            _effective_minimum(customer),
        )
        line = {
            'name': item.get('name') or '',
            'spec': spec,
            'irregular_shape': bool(item.get('irregular_shape')),
        }
        line.update(_size_price_fields(priced))
        if item.get('remarks'):
            remark = strip_copy_history(clean_text(item.get('remarks'), 500))
            if remark:
                line['remarks'] = remark
        floor = production.floor_code(item)
        if floor:
            line['floor'] = clean_text(floor, 80)
        if item.get('line_id'):
            line['line_id'] = item.get('line_id')
        if item.get('source_filename'):
            line['source_filename'] = item.get('source_filename')
        line['line_number'] = len(priced_items) + 1
        if item.get('surcharge_rate') not in (None, ''):
            line['surcharge_rate'] = item.get('surcharge_rate')
        priced_items.append(line)
    priced_items = expand_irregular_lines(priced_items, load_pricing_settings()['irregular_shape_surcharge'])
    pricing = load_pricing_settings()
    irregular_lines = irregular_glass_lines(priced_items)
    drawing_uploads = []
    if irregular_lines:
        missing = []
        for line in irregular_lines:
            upload = request.files.get('drawing_' + str(line.get('line_id')))
            if not upload or not upload.filename:
                missing.append({'line_id': line.get('line_id'), 'name': line.get('name') or 'Glass'})
            else:
                drawing_uploads.append((line, upload))
        if missing:
            return jsonify({
                'error': 'Upload a drawing for each irregular shape before the order can be confirmed.',
                'needs_drawings': True,
                'dwg_creation_fee': pricing['dwg_creation_fee'],
                'lines': missing,
                'note': DRAWING_NOTE,
            }), 400
        import drawings as drawing_store
        prepared = []
        for line, upload in drawing_uploads:
            payload = upload.read(drawing_store.MAX_BYTES + 1)
            prepared.append((line, upload.filename, payload))
            if not payload:
                return json_error('The drawing file is empty.', 400)
            if len(payload) > drawing_store.MAX_BYTES:
                return json_error('The drawing is larger than 25 MB.', 400)
            if not drawing_store.is_dwg(upload.filename):
                priced_items.append(dwg_creation_line(line.get('line_id'), pricing['dwg_creation_fee']))
    else:
        prepared = []
    grand = round(sum(line['total'] for line in priced_items), 2)
    if 'additional_discount_percent' in quote:
        order_discount_percent = quote.get('additional_discount_percent')
    else:
        order_discount_percent = (customer or {}).get('additional_discount_percent')
    order_addon_percent = (customer or {}).get('price_addon_percent')
    from billing import apply_additional_discount
    commercial = apply_additional_discount(
        {'igu_subtotal': grand, 'igu_total': grand, 'total': grand, 'discount_amount': 0},
        order_discount_percent,
    )
    ship = _ship_province(data.get('ship_province'), customer)
    tax = _canada_tax_fields(customer, ship, selling_entity)
    snapshot = _tax_number_snapshot(customer)
    import tax_numbers
    tax_lines = tax_numbers.tax_breakdown(
        tax.get('ship_province') or ship, commercial['total'],
        snapshot['pst_number'], snapshot['qst_number'],
        regime=tax.get('tax_regime') or None,
    )
    tax_due = tax_numbers.tax_total(tax_lines)
    amount_due = round(commercial['total'] + tax_due, 2)
    credit_check = conversion_allowed(
        amount_due, customer, str(currency).lower(), load_orders(), load_invoices(), load_payments(),
    )
    warning = None
    if not credit_check['allowed']:
        message = credit_message(credit_check)
        if user.get('role') == 'customer':
            return json_error(message, 400)
        warning = message
    approved_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    order = {
        'quote_id': quote_id,
        'customer_id': customer_id,
        'company': company,
        'project': quote.get('project') or '',
        'po': quote.get('po') or quote.get('customer_po') or '',
        'job_address': quote.get('job_address') or '',
        'notes': '',
        'currency': currency,
        'issuer': selling_entity,
        'fx_rate': _stored_fx(quote),
        'tier': company_tier,
        'tier_label': tier_label(company_tier, tiers),
        'items': priced_items,
        'discount': {'type': 'percent', 'value': 0},
        'discount_amount': 0,
        'additional_discount_percent': commercial['additional_discount_percent'],
        'additional_discount_amount': commercial['additional_discount_amount'],
        'price_addon_percent': _percent(order_addon_percent, 1000),
        'extra_charges': [],
        'igu_subtotal': grand,
        'igu_total': commercial['igu_total'],
        'extras_total': 0,
        'pretax_total': commercial['total'],
        'tax_lines': tax_lines,
        'tax_total': tax_due,
        'total': amount_due,
        'dwg_rate': pricing['dwg_creation_fee'] if irregular_lines else None,
        'ship_province': tax.get('ship_province') or ship,
        'qbo_tax_code': tax.get('qbo_tax_code') or '',
        'tax_label': tax.get('tax_label') or '',
        'tax_regime': tax.get('tax_regime') or '',
        'pst_number': snapshot['pst_number'],
        'qst_number': snapshot['qst_number'],
        'seller_gst_number': tax_numbers.seller_gst_number() if tax else '',
        'show_seller_gst': bool(tax),
        'drawings': [],
        'status': 'submitted' if user.get('role') == 'customer' else 'approved',
        'changelog': [],
        'revisions': [],
        'revision': 0,
        'customer_note': '',
        'approved_by': user.get('email'),
        'converted_by': user.get('email'),
        'approved_at': approved_at,
        'date': approved_at[:10],
    }
    _note_acting(order, 'order')
    order = append_order(order)
    if prepared:
        import drawings as drawing_store
        saved_drawings = []
        for line, filename, payload in prepared:
            try:
                record = drawing_store.store_drawing(order['id'], line.get('line_id'), filename, payload)
            except drawing_store.DrawingError as exc:
                return json_error(str(exc), 400)
            record['line_number'] = line.get('line_number')
            record['uploaded_by'] = user.get('email') or ''
            saved_drawings.append(record)
        def remember(row):
            row['drawings'] = saved_drawings
            return row, None
        update_order(order['id'], remember)
        order['drawings'] = saved_drawings
    _remember_igus(order.get('items'), order.get('date'), order.get('id'))
    if order.get('status') in RELEASED_STATUSES:
        _write_production_file(order)
    updated = dict(quote)
    updated['order_id'] = order['id']
    updated['order_status'] = (
        'Submitted - awaiting Ora Glass review'
        if order.get('status') == 'submitted' else 'Approved for order'
    )
    replace_quote(quote_id, updated)
    payload = {
        'success': True,
        'order_id': order['id'],
        'tier': company_tier,
        'customer_id': customer_id,
        'customer_name': company,
        'kind': 'account',
        'total': grand,
    }
    if warning:
        payload['credit_warning'] = warning
    if currency_notice:
        payload['currency_notice'] = currency_notice
    return jsonify(payload)


def _owned_order(user, order_id):
    order = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not order:
        return None
    if user.get('role') == 'customer' and user.get('customer_id') != order.get('customer_id'):
        return None
    return order


@app.route('/api/orders/<int:order_id>/production.xlsx', methods=['GET'])
@login_required
def download_production_excel(order_id):
    user = current_user()
    if not staff_can_order(user):
        return json_error('Access denied', 403)
    order = _owned_order(user, order_id)
    if not order:
        return json_error('Not found', 404)
    if order_status(order) not in RELEASED_STATUSES:
        return json_error(
            'This order is not approved for production yet. The Excel file is available after Ora Glass approves it for production.',
            409,
        )
    import currency_rules
    rate, _effective = currency_rules.rate_on(order.get('date'))
    payload = production.workbook_bytes(order.get('items') or [], order.get('currency'), rate)
    filename = production.production_filename(order)
    try:
        production.write_order_workbook(order)
    except Exception:
        logger.exception('Could not refresh the stored production Excel file')
    response = send_file(
        BytesIO(payload),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=filename,
    )
    response.headers['Content-Disposition'] = production.content_disposition(filename)
    return response


@app.route('/api/orders/<int:order_id>/confirmation.pdf', methods=['GET'])
@module_required('orders')
def download_order_confirmation(order_id):
    user = current_user()
    order = _owned_order(user, order_id)
    if not order:
        return json_error('Not found', 404)
    document = _pdf_document(order, 'order', user)
    buffer = BytesIO(_pdf_bytes(document))
    return send_file(
        buffer, mimetype='application/pdf', as_attachment=False,
        download_name=f'order-{order_id}.pdf',
    )


@app.route('/api/orders/<int:order_id>/drawings/<line_id>', methods=['GET'])
@module_required('orders')
def download_order_drawing(order_id, line_id):
    user = current_user()
    order = _owned_order(user, order_id)
    drawing = next(
        (row for row in (order or {}).get('drawings') or [] if str(row.get('line_id')) == str(line_id)),
        None,
    )
    if not order or not drawing:
        return json_error('Not found', 404)
    import drawings as drawing_store
    path = drawing_store.drawing_path(order_id, line_id, drawing.get('stored'))
    if not path:
        return json_error('Not found', 404)
    return send_file(path, as_attachment=True, download_name=drawing.get('filename') or 'drawing')


@app.route('/api/orders/<int:order_id>/drawings/<line_id>', methods=['POST'])
@module_required('orders')
def replace_order_drawing(order_id, line_id):
    user = current_user()
    order = _owned_order(user, order_id)
    if not order:
        return json_error('Not found', 404)
    if not any(str(row.get('line_id')) == str(line_id) for row in order.get('drawings') or []):
        return json_error('Not found', 404)
    upload = request.files.get('drawing')
    if not upload or not upload.filename:
        return json_error('Choose a drawing file.', 400)
    import drawings as drawing_store
    payload = upload.read(drawing_store.MAX_BYTES + 1)
    try:
        record = drawing_store.store_drawing(order_id, line_id, upload.filename, payload)
    except drawing_store.DrawingError as exc:
        return json_error(str(exc), 400)
    record['uploaded_by'] = user.get('email') or ''
    previous = next(
        (item for item in order.get('drawings') or [] if str(item.get('line_id')) == str(line_id)),
        None,
    )
    if previous and previous.get('line_number') not in (None, ''):
        record['line_number'] = previous.get('line_number')
    else:
        match = next(
            (item for item in order.get('items') or [] if str(item.get('line_id')) == str(line_id)),
            None,
        )
        if match and match.get('line_number') not in (None, ''):
            record['line_number'] = match.get('line_number')

    def mutator(row):
        row['drawings'] = [
            record if str(item.get('line_id')) == str(line_id) else item
            for item in row.get('drawings') or []
        ]
        if row.get('dwg_rate') in (None, ''):
            row['dwg_rate'] = load_pricing_settings()['dwg_creation_fee']
        items = _apply_drawing_charges(row.get('items') or [], row)
        summary, error = price_summary(
            items,
            row.get('discount') or {'type': 'percent', 'value': 0},
            row.get('extra_charges') or [],
        )
        if error:
            return None, error
        from billing import apply_additional_discount
        summary = apply_additional_discount(summary, row.get('additional_discount_percent'))
        row['items'] = items
        row['discount_amount'] = summary['discount_amount']
        row['additional_discount_amount'] = summary['additional_discount_amount']
        row['igu_subtotal'] = summary['igu_subtotal']
        row['igu_total'] = summary['igu_total']
        row['extras_total'] = summary['extras_total']
        row['total'] = summary['total']
        return row, None

    saved, error = update_order(order_id, mutator)
    if error:
        return json_error(error if error != 'Not found' else 'Not found', 400 if error != 'Not found' else 404)
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


@app.route('/api/orders', methods=['GET'])
@module_required('orders')
def get_orders():
    user = current_user()
    from storage import read_cache
    import qb_links
    with read_cache(), qb_links.open_books():
        rows = [order_for_viewer(order, user) for order in orders_visible_to(user, load_orders())]
    return jsonify(filter_order_rows(rows))


@app.route('/api/orders/<int:order_id>', methods=['GET'])
@module_required('orders')
def get_order(order_id):
    user = current_user()
    orders = load_orders()
    order = next((row for row in orders_visible_to(user, orders) if row.get('id') == order_id), None)
    if not order:
        return json_error('Not found', 404)
    import documents
    if documents.sync_item_names(order.get('items'), only_mismatch=True):
        save_orders(orders)
    return jsonify(order_for_viewer(order, user, with_coverage=True))


def _stamp_log(order, user, changes):
    if not changes:
        return order
    log = list(order.get('changelog') or [])
    admin = _impersonator_user()
    noted = list(changes)
    if admin:
        noted.append({'field': 'acting', 'new': _acting_sentence(admin, user)})
    log.append({
        'at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'user': user.get('email') or '',
        'changes': noted,
    })
    order['changelog'] = log
    return order


def _apply_drawing_charges(items, order):
    """Keep one DWG drawing creation line for each stored drawing that is not a DWG."""
    kept = [item for item in items or [] if item.get('kind') != 'dwg_creation']
    rate = order.get('dwg_rate')
    if rate in (None, ''):
        rate = load_pricing_settings()['dwg_creation_fee']
    for drawing in order.get('drawings') or []:
        if drawing.get('is_dwg'):
            continue
        kept.append(dwg_creation_line(drawing.get('line_id'), rate))
    return kept


def _parse_order_items(raw, tier, currency, tiers, fx_rate=None, price_factor=1, minimum_sqf=None):
    if not isinstance(raw, list) or not raw:
        return None, 'An order needs at least one line.'
    items = []
    for raw_item in raw:
        if not isinstance(raw_item, dict):
            return None, 'Each line must be an object.'
        if raw_item.get('kind') in {'irregular_surcharge', 'dwg_creation'}:
            continue
        spec_in = raw_item.get('spec')
        if not isinstance(spec_in, dict):
            return None, 'Each line needs a size spec.'
        spec = {}
        for key in SPEC_KEYS:
            if key in {'width', 'height'}:
                spec[key] = _dimension(spec_in.get(key))
            elif key == 'unit':
                unit = clean_text(spec_in.get(key) or 'in', 8).lower()
                spec[key] = unit if unit in {'in', 'mm'} else 'in'
            else:
                spec[key] = clean_text(spec_in.get(key), 120)
        if not _usable_size_spec(spec):
            return None, 'Each line needs a glass type and a positive size.'
        spec = _fill_open_sealants(production.normalize_igu_spec(spec))
        for key in ('glass1', 'glass2', 'glass3', 'spacer1', 'spacer2', 'sealant1', 'sealant2'):
            if spec.get(key) and not _known_priced_name(spec.get(key)):
                return None, 'Unknown material on a line.'
        try:
            pcs = int(raw_item.get('pcs') or 0)
        except (TypeError, ValueError):
            return None, 'Quantity must be a whole number.'
        if pcs < 1 or pcs > 10000:
            return None, 'Quantity must be at least 1.'
        line_minimum = raw_item.get('minimum_sqf') if 'minimum_sqf' in raw_item else minimum_sqf
        priced = _reprice(spec, pcs, tier, currency, tiers, fx_rate, price_factor, line_minimum)
        import documents
        name = documents.igu_name_from_spec(spec) or clean_text(raw_item.get('name'), 200)
        if not name:
            name = f"{spec.get('glass1')} - {spec.get('width')} x {spec.get('height')} {spec.get('unit')}"
        line = {
            'name': name,
            'spec': spec,
            'irregular_shape': bool(raw_item.get('irregular_shape')),
        }
        line.update(_size_price_fields(priced))
        if raw_item.get('surcharge_rate') not in (None, ''):
            line['surcharge_rate'] = raw_item.get('surcharge_rate')
        remark = with_clear_vitro_remark(
            strip_copy_history(clean_text(raw_item.get('remarks'), 500)), spec,
        )
        if remark:
            line['remarks'] = remark
        floor = production.floor_code(raw_item)
        if floor:
            line['floor'] = clean_text(floor, 80)
        items.append(line)
    items = expand_irregular_lines(items, load_pricing_settings()['irregular_shape_surcharge'])
    return items, None


def _parse_charges(raw):
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return None, 'Extra charges must be a list.'
    if len(raw) > 50:
        return None, 'Too many extra charges.'
    charges = []
    for row in raw:
        if not isinstance(row, dict):
            return None, 'Each extra charge needs a label and an amount.'
        label = clean_text(row.get('label'), 80)
        if not label:
            return None, 'Each extra charge needs a label.'
        try:
            amount = money(row.get('amount'))
        except (TypeError, ValueError):
            return None, 'Extra charge amounts must be numbers.'
        if amount < 0:
            return None, 'Extra charge amounts cannot be negative.'
        charges.append({'label': label, 'amount': amount})
    return charges, None


def _orders_awaiting_staff(user):
    """Orders a customer submitted, or re-approved, that Ora Glass has not released."""
    if not user or not staff_can_order(user):
        return 0
    return sum(
        1 for order in load_orders()
        if order_status(order) in {'submitted', 'reapproved'} and order.get('review_for') != 'customer'
    )


def _migrate_igu_names():
    """Stored lines whose thickness prefix does not match the spec are rebuilt once."""
    import documents
    quotes = load_quotes()
    changed = False
    for quote in quotes:
        if documents.sync_item_names(quote.get('items'), only_mismatch=True):
            changed = True
    if changed:
        save_quotes(quotes)
        logger.info('Rebuilt IGU names on saved quotes so the thickness matches the spec.')
    orders = load_orders()
    changed = False
    for order in orders:
        if documents.sync_item_names(order.get('items'), only_mismatch=True):
            changed = True
    if changed:
        save_orders(orders)
        logger.info('Rebuilt IGU names on saved orders so the thickness matches the spec.')


def _migrate_order_one_review():
    """Order 1 stays Approved when a production file already exists. Otherwise it waits for review."""
    orders = load_orders()
    order = next((row for row in orders if row.get('id') == 1), None)
    if not order or order_status(order) != 'approved':
        return {'order': 1, 'action': 'unchanged'}
    folder = os.path.join(data_dir(), 'production_exports')
    exported = os.path.isfile(os.path.join(folder, production.production_filename(order)))
    if exported:
        logger.info('Order 1 already has a production Excel file, so it stays Approved.')
        return {'order': 1, 'action': 'kept', 'reason': 'exported'}
    order['status'] = 'submitted'
    save_orders(orders)
    logger.info('Order 1 was Approved and had not been exported. It now awaits Ora Glass review.')
    return {'order': 1, 'action': 'submitted'}


def _line_brief(item):
    spec = item.get('spec') if isinstance(item.get('spec'), dict) else {}
    parts = [str(item.get('name') or spec.get('glass1') or 'Line')]
    glass = spec.get('glass1') or ''
    if glass and glass not in parts[0]:
        parts.append(str(glass))
    if spec.get('width') not in (None, ''):
        parts.append(f"{spec.get('width')} x {spec.get('height')} {spec.get('unit') or ''}".strip())
    if item.get('pcs') not in (None, ''):
        parts.append(f"qty {item.get('pcs')}")
    floor = item.get('floor') or item.get('mark') or ''
    if floor:
        parts.append(f"floor {floor}")
    if item.get('remarks'):
        parts.append(str(item.get('remarks')))
    return ' · '.join(parts)


def _revision_lines(before_items, after_items):
    rows = []
    old_items = [item for item in before_items or [] if isinstance(item, dict)]
    new_items = [item for item in after_items or [] if isinstance(item, dict)]
    shared = min(len(old_items), len(new_items))
    for index in range(shared):
        old, new = old_items[index], new_items[index]
        if _line_brief(old) == _line_brief(new) and money(old.get('total')) == money(new.get('total')):
            continue
        rows.append({
            'name': new.get('name') or old.get('name') or 'Line',
            'before': _line_brief(old),
            'after': _line_brief(new),
            'old_total': money(old.get('total')),
            'new_total': money(new.get('total')),
        })
    for item in old_items[shared:]:
        rows.append({'name': item.get('name') or 'Line', 'before': _line_brief(item), 'after': 'Removed', 'old_total': money(item.get('total')), 'new_total': 0})
    for item in new_items[shared:]:
        rows.append({'name': item.get('name') or 'Line', 'before': '', 'after': _line_brief(item), 'old_total': 0, 'new_total': money(item.get('total'))})
    return rows


def _retax_snapshot(order):
    """Recalculate Canada tax from the numbers stored on the order. USD orders are unchanged."""
    import tax_numbers
    pretax = order.get('pretax_total')
    if pretax in (None, ''):
        pretax = order.get('total')
    if not order.get('show_seller_gst') and not order.get('tax_lines'):
        order['pretax_total'] = round(float(pretax or 0), 2)
        order['total'] = order['pretax_total']
        return order
    lines = tax_numbers.tax_breakdown(
        order.get('ship_province'), pretax, order.get('pst_number'), order.get('qst_number'),
        regime=order.get('tax_regime') or None,
    )
    order['tax_lines'] = lines
    order['tax_total'] = tax_numbers.tax_total(lines)
    order['pretax_total'] = round(float(pretax or 0), 2)
    order['total'] = round(order['pretax_total'] + order['tax_total'], 2)
    return order


def _technical_prices(original, updated):
    """Keep the customer's line prices. The recalculated price is stored for staff only."""
    priced = list(updated.get('items') or [])
    old_items = [
        item for item in (original.get('items') or [])
        if isinstance(item, dict) and item.get('kind') not in {'irregular_surcharge', 'dwg_creation'}
    ]
    internal = 0.0
    kept = []
    money_keys = ('sqf', 'real_sqf', 'minimum_sqf', 'price_sqf', 'price_pc', 'total')
    glass_index = 0
    for item in priced:
        row = dict(item)
        if row.get('kind') in {'irregular_surcharge', 'dwg_creation'}:
            kept.append(row)
            continue
        internal += money(row.get('total'))
        row['internal_total'] = money(row.get('total'))
        row['internal_price_sqf'] = row.get('price_sqf')
        if glass_index < len(old_items):
            source = old_items[glass_index]
            for key in money_keys:
                if key in source:
                    row[key] = source[key]
        else:
            row['price_sqf'] = 0
            row['price_pc'] = 0
            row['total'] = 0
        glass_index += 1
        kept.append(row)
    updated['items'] = kept
    for key in (
        'igu_subtotal', 'igu_total', 'discount_amount', 'additional_discount_amount',
        'extras_total', 'pretax_total', 'tax_lines', 'tax_total', 'total', 'discount', 'extra_charges',
    ):
        if key in original:
            updated[key] = original[key]
    customer_base = money(original.get('pretax_total') if original.get('pretax_total') not in (None, '') else original.get('total'))
    updated['internal_total'] = round(internal, 2)
    updated['internal_price_difference'] = round(internal - customer_base, 2)
    return updated


def _append_revision(order, user, kind, lines, price_choice='', note='', comment='', old_total=None, new_total=None):
    revisions = list(order.get('revisions') or [])
    number = int(order.get('revision') or 0)
    if kind == 'staff_edit':
        number += 1
    entry = {
        'number': number,
        'at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'user': user.get('email') or '',
        'kind': kind,
        'price_choice': price_choice,
        'note': note,
        'comment': comment,
        'old_total': None if old_total is None else money(old_total),
        'new_total': None if new_total is None else money(new_total),
        'internal_total': order.get('internal_total'),
        'internal_price_difference': order.get('internal_price_difference'),
        'lines': lines,
    }
    revisions.append(entry)
    order['revisions'] = revisions
    order['revision'] = number
    return entry


def _review_payload(order, user):
    staff = user.get('role') != 'customer'
    prices = _order_prices_visible(user)
    revisions = []
    for rev in order.get('revisions') or []:
        if not isinstance(rev, dict):
            continue
        lines = []
        for line in rev.get('lines') or []:
            shown = {
                'name': line.get('name') or '',
                'before': line.get('before') or '',
                'after': line.get('after') or '',
            }
            if prices or staff:
                if rev.get('price_choice') != 'technical':
                    shown['old_total'] = line.get('old_total')
                    shown['new_total'] = line.get('new_total')
            lines.append(shown)
        shown_rev = {
            'number': rev.get('number') or 0,
            'at': rev.get('at') or '',
            'user': rev.get('user') or '',
            'kind': rev.get('kind') or '',
            'note': rev.get('note') or '',
            'comment': rev.get('comment') or '',
            'price_choice': rev.get('price_choice') or '',
            'lines': lines,
        }
        if prices and rev.get('price_choice') == 'apply':
            shown_rev['old_total'] = rev.get('old_total')
            shown_rev['new_total'] = rev.get('new_total')
        if staff:
            shown_rev['old_total'] = rev.get('old_total')
            shown_rev['new_total'] = rev.get('new_total')
            shown_rev['internal_total'] = rev.get('internal_total')
            shown_rev['internal_price_difference'] = rev.get('internal_price_difference')
        revisions.append(shown_rev)
    latest = next((rev for rev in reversed(revisions) if rev.get('kind') == 'staff_edit'), None)
    status = order_status(order)
    payload = {
        'customer_note': order.get('customer_note') or '',
        'customer_comment': order.get('customer_comment') or '',
        'price_choice': order.get('price_choice') or '',
        'revision': order.get('revision') or 0,
        'revisions': revisions,
        'change_summary': latest if status == 'customer_review' else None,
        'excel_ready': status in RELEASED_STATUSES and not order.get('legacy'),
        'can_release': staff and status in {'submitted', 'reapproved'},
        'can_unapprove': bool(staff and _can_unapprove(order)),
        'can_respond': bool(can_place_production_orders(user) and status == 'customer_review'),
        'can_approve_for_customer': user.get('role') == 'admin' and status == 'customer_review',
        'behalf_note': order.get('behalf_note') or '',
        'behalf_by': order.get('behalf_by') or '',
    }
    if staff:
        payload['internal_price_difference'] = order.get('internal_price_difference')
        payload['internal_total'] = order.get('internal_total')
    return payload


def _edited_order(order, data, tiers):
    currency = order.get('currency') or 'usd'
    tier = order.get('tier')
    if 'items' in data:
        items, error = _parse_order_items(
            data.get('items'), tier, currency, tiers, _stored_fx(order),
            _price_factor(order.get('price_addon_percent')),
            _effective_minimum(load_customers().get(order.get('customer_id') or '')),
        )
        if error:
            return None, error
    else:
        items = order.get('items') or []
    if 'extra_charges' in data:
        charges, error = _parse_charges(data.get('extra_charges'))
        if error:
            return None, error
    else:
        charges = order.get('extra_charges') or []
    discount = data.get('discount') if 'discount' in data else (order.get('discount') or {'type': 'percent', 'value': 0})
    items = _apply_drawing_charges(items, order)
    summary, error = price_summary(items, discount, charges)
    if error:
        return None, error
    from billing import apply_additional_discount
    summary = apply_additional_discount(summary, order.get('additional_discount_percent'))
    updated = dict(order)
    updated['items'] = items
    updated['project'] = clean_text(data.get('project'), 200) if 'project' in data else (order.get('project') or '')
    updated['job_address'] = clean_text(data.get('job_address'), 500) if 'job_address' in data else (order.get('job_address') or '')
    updated['notes'] = strip_copy_history(clean_text(data.get('notes'), 2000) if 'notes' in data else (order.get('notes') or ''))
    if 'ship_province' in data:
        from storage import PROVINCE_CODES
        chosen = clean_text(data.get('ship_province'), 8).upper()
        updated['ship_province'] = chosen if chosen in PROVINCE_CODES else ''
    updated.update(summary)
    updated['changelog'] = list(order.get('changelog') or [])
    return updated, None


def _order_is_invoiced(order):
    return bool(order.get('invoice_id')) or order_status(order) == 'delivered'


def _log_is_staff_unapprove(entry):
    """A changelog row written by unapprove before review_for existed.

    The revision kind was already staff_unapprove. The log only recorded the
    status falling back to Submitted from Approved or Sent to production.
    A customer sending the order back uses a different previous status.
    """
    for change in (entry or {}).get('changes') or []:
        if not isinstance(change, dict) or change.get('field') != 'status':
            continue
        new = str(change.get('new') or '')
        old = str(change.get('old') or '')
        if 'unapprov' in new.casefold():
            return True
        if new == STATUS_LABELS['submitted'] and old in {
            STATUS_LABELS['approved'], STATUS_LABELS['sent'], 'Approved for production',
        }:
            return True
    return False


def _returned_to_customer(order):
    """A submitted order staff unapproved, including ones saved before review_for existed."""
    if order_status(order) != 'submitted':
        return False
    marker = (order or {}).get('review_for')
    if marker == 'customer':
        return True
    if marker == 'staff':
        return False
    revisions = [row for row in (order or {}).get('revisions') or [] if isinstance(row, dict)]
    if revisions:
        return revisions[-1].get('kind') == 'staff_unapprove'
    logs = [row for row in (order or {}).get('changelog') or [] if isinstance(row, dict)]
    if not logs:
        return False
    return _log_is_staff_unapprove(logs[-1])


def _stamp_unapproved_customer_review(orders):
    """Remember the customer-review flag the first time an older unapprove is read."""
    changed = False
    for order in orders or []:
        if not isinstance(order, dict) or order.get('review_for'):
            continue
        if _returned_to_customer(order):
            order['review_for'] = 'customer'
            changed = True
    return changed


def load_orders():
    orders = _load_stored_orders()
    if _stamp_unapproved_customer_review(orders):
        save_orders(orders)
    return orders


def _order_review_label(order):
    """Name the company when the order is back with that customer. Ora Glass only when it is waiting here."""
    status = order_status(order)
    if status == 'voided':
        return 'Voided'
    if _returned_to_customer(order):
        company = str((order or {}).get('company') or '').strip() or 'Customer'
        return f'{company} review'
    return STATUS_LABELS.get(status, status)


def _void_block_reason(order):
    status = order_status(order)
    if status == 'voided':
        return 'This order is already voided.'
    if order.get('remake'):
        if status in {'made', 'delivered'}:
            return 'This order cannot be voided because it has been sent to production.'
    elif status in {'sent', 'made', 'delivered'}:
        return 'This order cannot be voided because it has been sent to production.'
    if order.get('shipments'):
        return 'This order cannot be voided because it has a shipment.'
    state, _label = _customer_invoice_state(order)
    if state == 'invoiced' or order.get('invoice_id') or order.get('customer_invoice_id'):
        return 'This order cannot be voided because it has been invoiced.'
    if order.get('packing_lists'):
        return 'This order cannot be voided because a packing list is attached.'
    import packing
    if packing.packing_progress(order)['totals'].get('packed'):
        return 'This order cannot be voided because pieces have been packed.'
    return ''


def _can_void(user, order):
    if not user or not order or order_status(order) == 'voided':
        return False
    if user.get('role') == 'customer':
        if user.get('customer_id') != order.get('customer_id'):
            return False
    elif user.get('role') not in {'admin', 'sales'}:
        return False
    return _void_block_reason(order) == ''


def _can_unapprove(order):
    """Approved or sent orders can return to review until something has shipped or been invoiced."""
    if order.get('remake') or order.get('legacy'):
        return False
    if _order_is_invoiced(order) or (order.get('shipments') or []):
        return False
    return order_status(order) in {'approved', 'sent'}


def _needs_customer_reapproval(order):
    return order_status(order) in REVIEW_STATUSES or _can_unapprove(order)


@app.route('/api/orders/<int:order_id>', methods=['PUT'])
@module_required('orders')
def edit_order(order_id):
    user = current_user()
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    if order_status(visible) == 'voided':
        return json_error('This order is voided and cannot be changed.', 400)
    address_only = not can_edit_orders(user)
    if address_only:
        if not can_edit_job_address(user, visible):
            return json_error('You do not have permission to edit orders.', 403)
        if set(data.keys()) - {'job_address'}:
            return json_error('You can only edit the job address.', 403)
    elif _order_is_invoiced(visible) and user.get('role') != 'admin':
        return json_error('This order has been invoiced and can only be changed by an administrator.', 403)

    def mutator(order):
        if _order_is_invoiced(order) and user.get('role') != 'admin' and not address_only:
            return None, 'This order has been invoiced and can only be changed by an administrator.'
        updated, error = _edited_order(order, data, load_tiers())
        if error:
            return None, error
        if address_only:
            _stamp_log(updated, user, diff_changes(order, updated))
            return updated, None
        if _needs_customer_reapproval(order):
            choice = clean_text(data.get('price_choice'), 20)
            note = strip_copy_history(clean_text(data.get('customer_note'), 2000))
            if choice not in {'apply', 'technical'}:
                return None, 'Choose whether the new price applies to the customer.'
            if not note:
                return None, 'Write a note to the customer explaining the change.'
            old_total = money(order.get('total'))
            if choice == 'technical':
                _technical_prices(order, updated)
            else:
                updated.pop('internal_price_difference', None)
                updated.pop('internal_total', None)
                priced_pretax = updated.get('total')
                updated['pretax_total'] = priced_pretax
                _retax_snapshot(updated)
            updated['status'] = 'customer_review'
            updated['customer_note'] = note
            updated['price_choice'] = choice
            lines = _revision_lines(order.get('items'), updated.get('items'))
            _append_revision(
                updated, user, 'staff_edit', lines, choice, note,
                old_total=old_total, new_total=updated.get('total'),
            )
            changes = diff_changes(order, updated)
            changes.append({'field': 'customer_note', 'new': note})
            changes.append({'field': 'price_choice', 'new': choice})
            _stamp_log(updated, user, changes)
            return updated, None
        if order_status(order) in {'sent', 'made'}:
            customer = dict(load_customers().get(order.get('customer_id') or '') or {})
            customer.setdefault('id', order.get('customer_id'))
            probe = dict(updated)
            check = coverage(probe, customer, load_orders(), load_invoices(), load_payments())
            if not check['can_send']:
                return None, (
                    f"This order is not covered. Shortfall {format_money(check['currency'], check['shortfall'])}."
                )
        changes = diff_changes(order, updated)
        _stamp_log(updated, user, changes)
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    _remember_igus(saved.get('items'), saved.get('date'), saved.get('id'))
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/approve-production', methods=['POST'])
@module_required('orders')
def approve_order_for_production(order_id):
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to approve an order for production.', 403)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)

    def mutator(order):
        current = order_status(order)
        if current == 'voided':
            return None, 'This order is voided and cannot be changed.'
        if current not in {'submitted', 'reapproved'}:
            return None, f'An order that is {STATUS_LABELS[current]} cannot be approved for production.'
        updated = dict(order)
        updated['status'] = 'approved'
        updated.pop('review_for', None)
        updated['production_approved_by'] = user.get('email') or ''
        updated['production_approved_at'] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        _append_revision(updated, user, 'staff_approve', [], note='Approved for production')
        _stamp_log(updated, user, [{
            'field': 'status',
            'old': STATUS_LABELS[current],
            'new': 'Approved for production',
        }])
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    _write_production_file(saved)
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/unapprove', methods=['POST'])
@module_required('orders')
def unapprove_order(order_id):
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to unapprove an order.', 403)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)

    def mutator(order):
        current = order_status(order)
        if not _can_unapprove(order):
            return None, f'An order that is {STATUS_LABELS.get(current, current)} cannot be unapproved.'
        updated = dict(order)
        updated['status'] = 'submitted'
        updated['review_for'] = 'customer'
        company = (order.get('company') or 'the customer').strip() or 'the customer'
        _append_revision(updated, user, 'staff_unapprove', [], note=f'Unapproved. Back to {company} review.')
        _stamp_log(updated, user, [{
            'field': 'status',
            'old': STATUS_LABELS[current],
            'new': _order_review_label(updated),
        }])
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/void', methods=['POST'])
@module_required('orders')
def void_order(order_id):
    user = current_user()
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    if user.get('role') == 'customer':
        if user.get('customer_id') != visible.get('customer_id'):
            return json_error('Not found', 404)
    elif user.get('role') not in {'admin', 'sales'}:
        return json_error('You do not have permission to void this order.', 403)
    data = json_body() or {}
    reason = strip_copy_history(clean_text(data.get('reason'), 500))

    def mutator(order):
        blocked = _void_block_reason(order)
        if blocked:
            return None, blocked
        updated = dict(order)
        updated['status'] = 'voided'
        updated['voided_by'] = user.get('email') or ''
        updated['voided_at'] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        updated['void_reason'] = reason
        note = 'Voided.' if not reason else f'Voided. {reason}'
        _append_revision(updated, user, 'void', [], note=note)
        _stamp_log(updated, user, [{
            'field': 'status',
            'old': _order_review_label(order),
            'new': 'Voided',
        }])
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/remake', methods=['POST'])
@module_required('orders')
def create_remake(order_id):
    """A service order for pieces that have to be made again. No new quote."""
    user = current_user()
    if not _can_create_remake(user):
        return json_error('You do not have permission to create a remake.', 403)
    parent = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not parent:
        return json_error('Not found', 404)
    if order_status(parent) == 'voided':
        return json_error('This order is voided.', 400)
    if order_status(parent) not in RELEASED_STATUSES:
        return json_error('A remake starts from a production order.', 400)
    data = json_body() or {}
    if 'charge_customer' not in data or not isinstance(data.get('charge_customer'), bool):
        return json_error('Choose whether to charge the customer.', 400)
    charge = data.get('charge_customer')
    reason = strip_copy_history(clean_text(data.get('reason'), 300))
    requested = data.get('lines')
    if not isinstance(requested, list) or not requested:
        return json_error('Select at least one glass line.', 400)
    import packing
    catalog = {row['serial']: row for row in packing.serial_catalog(parent)}
    chosen = {}
    for row in requested:
        if not isinstance(row, dict):
            return json_error('Each remake line needs a serial and a quantity.', 400)
        try:
            serial = int(row.get('serial'))
            qty = int(row.get('qty') or 0)
        except (TypeError, ValueError):
            return json_error('Remake quantity must be a whole number.', 400)
        if serial not in catalog:
            return json_error(f'Serial {serial} is not on this order.', 400)
        if serial in chosen:
            return json_error(f'Serial {serial} can only be entered once.', 400)
        ordered = int(catalog[serial]['ordered'] or 0)
        if qty < 1 or qty > ordered:
            return json_error(f'Remake quantity for serial {serial} must be from 1 to {ordered}.', 400)
        chosen[serial] = qty
    items = []
    for serial, qty in sorted(chosen.items()):
        source = (parent.get('items') or [])[catalog[serial]['index']]
        items.append(_remake_line(source, qty, serial, reason))
    discount = parent.get('discount') or {'type': 'percent', 'value': 0}
    if discount.get('type') != 'percent':
        discount = {'type': 'percent', 'value': 0}
    summary, error = price_summary(items, discount, [])
    if error:
        return json_error(error, 400)
    from billing import apply_additional_discount
    summary = apply_additional_discount(summary, parent.get('additional_discount_percent'))
    orders = load_orders()
    number = _remake_number(parent, orders)
    created_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    record = {
        'remake': True,
        'number': number,
        'remake_of': parent.get('id'),
        'remake_reason': reason,
        'charge_customer': charge,
        'quote_id': None,
        'customer_id': parent.get('customer_id'),
        'company': parent.get('company') or '',
        'project': parent.get('project') or '',
        'po': parent.get('po') or parent.get('customer_po') or '',
        'job_address': parent.get('job_address') or '',
        'notes': f'Remake of Order {parent.get("number") or parent.get("id")}.' + (f' {reason}' if reason else ''),
        'currency': parent.get('currency') or 'usd',
        'fx_rate': parent.get('fx_rate'),
        'tier': parent.get('tier'),
        'tier_label': parent.get('tier_label') or '',
        'items': items,
        'discount': discount,
        'discount_amount': summary.get('discount_amount') or 0,
        'additional_discount_percent': summary.get('additional_discount_percent') or 0,
        'additional_discount_amount': summary.get('additional_discount_amount') or 0,
        'price_addon_percent': parent.get('price_addon_percent') or 0,
        'extra_charges': [],
        'igu_subtotal': summary.get('igu_subtotal') or 0,
        'igu_total': summary.get('igu_total') or 0,
        'extras_total': 0,
        'pretax_total': summary.get('total') or 0,
        'tax_lines': [],
        'tax_total': 0,
        'total': summary.get('total') or 0,
        'ship_province': parent.get('ship_province') or '',
        'qbo_tax_code': parent.get('qbo_tax_code') or '',
        'tax_label': parent.get('tax_label') or '',
        'pst_number': parent.get('pst_number') or '',
        'qst_number': parent.get('qst_number') or '',
        'seller_gst_number': parent.get('seller_gst_number') or '',
        'show_seller_gst': bool(parent.get('show_seller_gst')),
        'drawings': [],
        'status': 'sent',
        'changelog': [],
        'revisions': [],
        'revision': 0,
        'shipments': [],
        'packing_lists': [],
        'approved_by': user.get('email') or '',
        'converted_by': user.get('email') or '',
        'approved_at': created_at,
        'date': date.today().isoformat(),
    }
    if not charge:
        record['total'] = 0
        record['pretax_total'] = 0
        record['igu_subtotal'] = 0
        record['igu_total'] = 0
        record['discount_amount'] = 0
        record['additional_discount_amount'] = 0
    _stamp_log(record, user, [{
        'field': 'remake',
        'action': 'added',
        'new': number,
    }])
    saved = append_order(record)
    try:
        production.write_order_workbook(saved)
    except Exception:
        logger.exception('Could not write the remake production Excel file')
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/customer-decision', methods=['POST'])
@module_required('orders')
def customer_order_decision(order_id):
    user = current_user()
    if not can_place_production_orders(user):
        return json_error('You are not allowed to approve production changes.', 403)
    data = json_body() or {}
    action = clean_text(data.get('action'), 20)
    if action not in {'approve', 'reject'}:
        return json_error('Choose approve or reject.', 400)
    comment = strip_copy_history(clean_text(data.get('comment'), 2000))
    if action == 'reject' and not comment:
        return json_error('Write a comment for Ora Glass.', 400)
    visible = _owned_order(user, order_id)
    if not visible:
        return json_error('Not found', 404)

    def mutator(order):
        if user.get('customer_id') != order.get('customer_id'):
            return None, 'Not found'
        if order_status(order) != 'customer_review':
            return None, 'This order is not waiting for customer approval.'
        updated = dict(order)
        if action == 'approve':
            updated['status'] = 'reapproved'
            updated['customer_comment'] = ''
            _append_revision(updated, user, 'customer_approve', [], note='Approved the changes')
            _stamp_log(updated, user, [{
                'field': 'status',
                'old': STATUS_LABELS['customer_review'],
                'new': STATUS_LABELS['reapproved'],
            }])
        else:
            updated['status'] = 'submitted'
            updated['review_for'] = 'staff'
            updated['customer_comment'] = comment
            _append_revision(updated, user, 'customer_reject', [], comment=comment)
            _stamp_log(updated, user, [
                {'field': 'status', 'old': STATUS_LABELS['customer_review'], 'new': STATUS_LABELS['submitted']},
                {'field': 'comment', 'new': comment},
            ])
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/approve-for-customer', methods=['POST'])
@module_required('orders')
def approve_order_for_customer(order_id):
    """An admin records a customer's approval when it was given outside the ERP."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can approve on behalf of the customer.', 403)
    data = json_body() or {}
    staff_note = strip_copy_history(clean_text(data.get('note'), 500))
    if not staff_note:
        return json_error('Write a short note, such as who approved by phone.', 400)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    who = user.get('email') or 'admin'
    phrase = f'Approved on behalf of customer by {who}'

    def mutator(order):
        if order_status(order) != 'customer_review':
            return None, 'This order is not waiting for customer approval.'
        updated = dict(order)
        updated['status'] = 'reapproved'
        updated['behalf_note'] = staff_note
        updated['behalf_by'] = who
        _append_revision(
            updated, user, 'admin_approve_for_customer', [],
            note=phrase, comment=staff_note,
        )
        _stamp_log(updated, user, [
            {
                'field': 'status',
                'old': STATUS_LABELS['customer_review'],
                'new': STATUS_LABELS['reapproved'],
            },
            {'field': 'note', 'new': f'{phrase}. {staff_note}'},
        ])
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


def _apply_prepayments_to_invoice(order_id, invoice_id, user):
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    payments = load_payments()
    changed = False
    for payment in payments:
        if payment.get('voided'):
            continue
        moved = False
        allocations = []
        for row in payment.get('allocations') or []:
            if row.get('target_type') == 'order' and row.get('target_id') == order_id and not row.get('voided'):
                allocations.append({
                    'target_type': 'invoice',
                    'target_id': invoice_id,
                    'amount': money(row.get('amount')),
                    'at': row.get('at'),
                    'user': row.get('user'),
                    'applied_from_order': order_id,
                    'applied_at': now,
                    'applied_by': user.get('email'),
                })
                moved = True
            else:
                allocations.append(row)
        if moved:
            payment['allocations'] = allocations
            log = list(payment.get('log') or [])
            log.append({
                'at': now,
                'user': user.get('email') or '',
                'action': 'applied_to_invoice',
                'invoice_id': invoice_id,
                'order_id': order_id,
            })
            payment['log'] = log
            changed = True
    if changed:
        save_payments(payments)
    return payments


def _delivery_billing_note(order):
    """The invoice sentence for Mark delivered. Matches set_order_status."""
    if order.get('remake') and not order.get('charge_customer'):
        return 'No invoice is created. This remake is not charged to the customer.'
    if order.get('legacy'):
        return 'No invoice is created. Legacy jobs are not invoiced.'
    if order.get('shipments'):
        return 'Billing follows the shipments; existing invoice(s) are kept, no new invoice is created.'
    if order.get('invoice_id'):
        return 'The existing invoice is kept. No new invoice is created.'
    return 'This creates an invoice.'


def _delivery_confirm(order):
    return (
        'Mark this order as delivered? '
        + _delivery_billing_note(order)
        + ' Racks on this order start their customer stay timer now. '
        + 'Further edits are limited to an administrator, and the invoice is not changed.'
    )


@app.route('/api/orders/<int:order_id>/status', methods=['POST'])
@module_required('orders')
def set_order_status(order_id):
    user = current_user()
    if not can_update_order_status(user):
        return json_error('You do not have permission to update order status.', 403)
    data = json_body() or {}
    target = clean_text(data.get('status'), 20).lower()
    if target not in NEXT_STATUS.values():
        return json_error('Unknown order status.', 400)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    if order_status(visible) == 'voided':
        return json_error('This order is voided and cannot be changed.', 400)

    def mutator(order):
        current = order_status(order)
        if current == 'voided':
            return None, 'This order is voided and cannot be changed.'
        if NEXT_STATUS.get(current) != target:
            return None, f'An order that is {STATUS_LABELS[current]} cannot be marked {STATUS_LABELS[target]}.'
        if target == 'sent':
            customer = dict(load_customers().get(order.get('customer_id') or '') or {})
            customer.setdefault('id', order.get('customer_id'))
            check = coverage(order, customer, load_orders(), load_invoices(), load_payments())
            if not check['can_send']:
                return None, (
                    f"This order is not covered. Shortfall {format_money(check['currency'], check['shortfall'])}. "
                    f"Available credit {format_money(check['currency'], check['available_credit'])}, "
                    f"prepayments on this order {format_money(check['currency'], check['prepayments'])}."
                )
        updated = dict(order)
        updated['status'] = target
        changes = [{
            'field': 'status',
            'old': STATUS_LABELS[current],
            'new': STATUS_LABELS[target],
        }]
        if target == 'delivered':
            delivered_on = date.today().isoformat()
            stamped = []
            for shipment in updated.get('shipments') or []:
                recorded = dict(shipment) if isinstance(shipment, dict) else {}
                if str(recorded.get('status') or '').lower() != 'delivered':
                    recorded['status'] = 'delivered'
                    recorded['delivered_on'] = recorded.get('delivered_on') or delivered_on
                stamped.append(recorded)
            updated['shipments'] = stamped
            if updated.get('remake') and not updated.get('charge_customer'):
                changes.append({'field': 'invoice', 'action': 'kept', 'new': 'This remake is not charged to the customer.'})
            elif updated.get('legacy'):
                changes.append({'field': 'invoice', 'action': 'kept', 'new': 'Legacy jobs are not invoiced.'})
            elif updated.get('shipments'):
                changes.append({'field': 'shipments', 'action': 'kept', 'new': 'Billing follows the shipments.'})
            elif updated.get('invoice_id') or updated.get('customer_invoice_id'):
                changes.append({'field': 'invoice', 'action': 'kept', 'new': 'The existing invoice is kept.'})
            elif _marked_in_quickbooks(updated):
                changes.append({
                    'field': 'invoice',
                    'action': 'kept',
                    'new': 'Invoiced in QuickBooks. No ERP invoice was created.',
                })
            else:
                issued, issue_error = _issue_delivery_invoices(updated, user)
                if issue_error:
                    return None, issue_error
                changes.append({'field': 'invoice', 'action': 'added', 'new': issued})
        _stamp_log(updated, user, changes)
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        status = 400
        return json_error(error, status)
    if target == 'delivered' and saved:
        import racks as rack_book
        rack_book.deliver_order(saved, user)
        if saved.get('invoice_id'):
            _qbo('push_document_id', saved.get('invoice_id'))
            if saved.get('intercompany_invoice_id'):
                _qbo('push_document_id', saved.get('intercompany_invoice_id'))
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


def _save_packing_list(order_id, shipment_id, filename, payload):
    if not payload:
        return ''
    if not payload.startswith(b'%PDF'):
        return None
    folder = os.path.join(data_dir(), 'shipment_files', str(order_id))
    os.makedirs(folder, exist_ok=True)
    safe = os.path.basename(filename or '') or 'packing-list.pdf'
    with open(os.path.join(folder, f'{shipment_id}.pdf'), 'wb') as handle:
        handle.write(payload)
    return safe


def _record_shipment(order, user, data, packing_name='', packing_bytes=b''):
    number = clean_text(data.get('number'), 40)
    if not number:
        return None, 'Enter the shipment number.'
    if any(row.get('number') == number for row in order.get('shipments') or []):
        return None, 'That shipment number is already on this order.'
    shipped_on = clean_text(data.get('date'), 10)
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', shipped_on or ''):
        return None, 'Enter the shipment date.'
    quantities, error = shipments.parse_quantities(data.get('lines'), order)
    if error:
        return None, error
    serial_by_index = {row['index']: row['serial'] for row in shipments.glass_rows(order)}
    if order.get('packing_lists'):
        packed_left = shipments.packed_quantities_to_ship(order)
        for index, qty in quantities.items():
            allowed = packed_left.get(index, 0)
            if qty > allowed:
                return None, (
                    f'Only {allowed} packed pieces of serial {serial_by_index.get(index)} '
                    'are left to ship. The customer invoice is not required.'
                )
    weight = clean_text(data.get('weight'), 40)
    preview_lines = [
        {'index': index, 'qty': qty, 'serial': serial_by_index.get(index)}
        for index, qty in quantities.items()
    ]
    preview = {'lines': preview_lines, 'invoiced': False}
    probe = dict(order)
    probe['shipments'] = list(order.get('shipments') or []) + [preview]
    finishing = shipments.shipment_progress(probe)['fully_shipped']
    built, pcs, sqf = shipments.shipment_lines(order, quantities)
    full_value = shipments.shipment_progress(order)['ordered_value'] or money(order.get('total'))
    portion = round(sum(money(row.get('total')) for row in built), 2)
    charges = (order.get('extra_charges') or []) if finishing else []
    summary, error = price_summary(built, _scaled_discount(order, portion, full_value), charges)
    if error:
        return None, error
    from billing import apply_additional_discount
    summary = apply_additional_discount(summary, order.get('additional_discount_percent'))
    shipment_id = max([row.get('id') or 0 for row in order.get('shipments') or []] or [0]) + 1
    stored_name = ''
    if packing_bytes:
        stored_name = _save_packing_list(order.get('id'), shipment_id, packing_name, packing_bytes)
        if stored_name is None:
            return None, 'The packing list must be a PDF.'
    shipment = {
        'id': shipment_id,
        'number': number,
        'date': shipped_on,
        'rack': clean_text(data.get('rack'), 80),
        'truck_plate': clean_text(data.get('truck_plate'), 40),
        'notes': clean_text(data.get('notes'), 300),
        'weight': weight,
        'lines': preview_lines,
        'pcs': pcs,
        'sqf': sqf,
        'total': summary.get('total'),
        'items': built,
        'invoiced': False,
        'packing_list': stored_name,
        'created_by': user.get('email') or '',
        'status': 'delivered' if str(order.get('status') or '').lower() == 'delivered' else 'shipped',
    }
    if shipment['status'] == 'delivered':
        shipment['delivered_on'] = shipped_on
    mode = _billing_mode(order)
    if not order.get('legacy') and mode != 'us_full':
        _number, error = _issue_shipment_invoice(order, shipment, user, finishing)
        if error:
            return None, error
    order.setdefault('shipments', []).append(shipment)
    if not order.get('legacy'):
        error = _close_shipment_billing(order, user)
        if error:
            return None, error
    if shipment.get('status') == 'delivered':
        import racks as rack_book
        rack_book.deliver_order(order, user)
    return order, None


def _packing_inbox_path():
    return os.path.join(data_dir(), 'packing_inbox.json')


def _load_packing_inbox():
    from storage import lock_for, read_json
    path = _packing_inbox_path()
    with lock_for(path):
        rows = read_json(path, [])
    return rows if isinstance(rows, list) else []


def _save_packing_inbox(rows):
    from storage import atomic_write_json, lock_for
    path = _packing_inbox_path()
    with lock_for(path):
        atomic_write_json(path, rows)


_PACKING_FILE_SEQ = 0


def _write_packing_file(scope, filename, payload):
    global _PACKING_FILE_SEQ
    _PACKING_FILE_SEQ += 1
    folder = os.path.join(data_dir(), 'packing_files', str(scope))
    os.makedirs(folder, exist_ok=True)
    safe = re.sub(r'[^A-Za-z0-9._-]+', '_', os.path.basename(filename or '') or 'packing-list')[:80]
    stored = f'{_PACKING_FILE_SEQ}-{safe}'
    with open(os.path.join(folder, stored), 'wb') as handle:
        handle.write(payload)
    return stored


def _packing_status_label(status):
    return {'packed': 'Packed', 'partial': 'Partially packed'}.get(status or '', 'Not packed')


def _current_packing_numbers(order):
    numbers = []
    for entry in (order or {}).get('packing_lists') or []:
        if not isinstance(entry, dict) or not entry.get('current', True):
            continue
        label = str(entry.get('number') or entry.get('rack') or '').strip()
        if label and label not in numbers:
            numbers.append(label)
    return numbers


def _order_is_fully_packed(order):
    """Every ERP line is covered. Legacy lines on the rack are not counted."""
    import packing
    progress = packing.packing_progress(order)
    totals = progress.get('totals') or {}
    if int(totals.get('ordered') or 0) <= 0 or progress.get('status') != 'packed':
        return False
    return all(int(row.get('packed') or 0) >= int(row.get('ordered') or 0) for row in progress.get('serials') or [])


def _sync_made_from_packing(order, user):
    """Sent becomes Made when the matched packing covers every line.

    A later list change returns it to Sent only when this step set Made and
    nobody has moved the order on. Delivered, voided, and a Made set by hand
    stay where they are. Legacy jobs are not changed.
    """
    if not isinstance(order, dict) or order.get('legacy'):
        return order
    current = order_status(order)
    complete = _order_is_fully_packed(order)
    if complete and current == 'sent':
        numbers = ', '.join(_current_packing_numbers(order))
        order['status'] = 'made'
        order['status_auto'] = 'made'
        _stamp_log(order, user, [{
            'field': 'status',
            'old': STATUS_LABELS['sent'],
            'new': f'Status changed to Made automatically - all items packed, packing lists {numbers}.',
        }])
        return order
    if not complete and current == 'made' and order.get('status_auto') == 'made':
        order['status'] = 'sent'
        order['status_auto'] = ''
        _stamp_log(order, user, [{
            'field': 'status',
            'old': STATUS_LABELS['made'],
            'new': 'Status returned to Sent to production automatically - packing is no longer complete.',
        }])
    return order


def _attach_packing_list(order, parsed, user, filename, stored, classified=None, replacing=False):
    """Save one list on an order. The same rack number replaces the previous version."""
    import packing
    if classified is None:
        matched, unmatched = packing.classify_rows(order, parsed)
        legacy_lines = []
        ambiguous_lines = []
        receipt_home = False
        source_rows = [row for row in (parsed.get('rows') or []) if isinstance(row, dict)]
        line_assignments = None
    else:
        matched = list(classified.get('lines') or [])
        unmatched = list(classified.get('unmatched') or [])
        legacy_lines = list(classified.get('legacy') or [])
        ambiguous_lines = list(classified.get('ambiguous') or [])
        receipt_home = bool(classified.get('home'))
        source_rows = classified.get('source_rows')
        line_assignments = classified.get('line_assignments')
    lists = list(order.get('packing_lists') or [])
    key = packing.list_key(parsed)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    next_id = max([int(row.get('id') or 0) for row in lists] or [0]) + 1
    replaced = None
    if key:
        for entry in lists:
            if entry.get('current', True) and entry.get('key') == key:
                entry['current'] = False
                entry['superseded_at'] = now
                replaced = entry
    lists.append({
        'id': next_id,
        'key': key,
        'current': True,
        'number': parsed.get('number') or '',
        'rack': parsed.get('rack') or '',
        'rack_name': parsed.get('rack_name') or '',
        'racks': [
            str(number).strip() for number in (parsed.get('racks') or [])
            if str(number or '').strip()
        ] or ([str(parsed.get('rack')).strip()] if str(parsed.get('rack') or '').strip() else []),
        'weight': parsed.get('weight'),
        'weight_unit': parsed.get('weight_unit') or '',
        'weight_missing': parsed.get('weight') in (None, ''),
        'total_pcs': parsed.get('total_pcs'),
        'total_sqft': parsed.get('total_sqft'),
        'date': parsed.get('date') or '',
        'customer': parsed.get('customer') or '',
        'project': parsed.get('project') or '',
        'po': parsed.get('po') or '',
        'filename': filename,
        'stored': stored,
        'uploaded_at': now,
        'uploaded_by': user.get('email') or '',
        'lines': matched,
        'unmatched': unmatched,
        'legacy_lines': legacy_lines,
        'ambiguous_lines': ambiguous_lines,
        'receipt_home': receipt_home,
        'source_rows': source_rows,
        'line_assignments': line_assignments if receipt_home else None,
        'replaces': replaced.get('id') if replaced else None,
    })
    order['packing_lists'] = lists
    before = order.get('pack_status') or ''
    progress = packing.packing_progress(order)
    order['pack_status'] = progress['status']
    import packed_reminders
    packed_reminders.apply_pack_status(order, progress['status'])
    label = parsed.get('number') or parsed.get('rack') or filename or 'Packing list'
    changes = []
    if replaced:
        who = (user or {}).get('email') or 'unknown'
        changes.append({
            'field': 'packing list',
            'action': 'replaced',
            'old': label,
            'new': (
                f'Packing list {label} replaced by {who}.'
                if replacing else
                f'{label} was uploaded again. The latest file replaces the previous one.'
            ),
        })
    else:
        changes.append({'field': 'packing list', 'action': 'added', 'new': label})
    if unmatched:
        detail = ', '.join(
            str(row.get('serial')) if row.get('serial') not in (None, '') else 'no serial'
            for row in unmatched
        )
        changes.append({
            'field': 'packing list',
            'action': 'added',
            'new': f'Unmatched on {label}: {detail}.',
        })
    if before != (progress['status'] or ''):
        changes.append({
            'field': 'pack status',
            'old': _packing_status_label(before),
            'new': progress['status_label'] or 'Not packed',
        })
    _stamp_log(order, user, changes)
    import racks as rack_book
    rack_book.sync_order_racks(order, user)
    _sync_made_from_packing(order, user)
    return order, progress, unmatched


def _packing_order_choice(order):
    return {
        'id': order.get('id'),
        'customer_id': order.get('customer_id') or '',
        'company': order.get('company') or '',
        'project': order.get('project') or '',
        'po': order.get('po') or '',
    }


def _stale_packing_message(message):
    text = message or ''
    return (
        'No glass rows were found' in text
        or text == 'The packing list could not be read.'
        or text == 'The file is empty.'
    )


def _packing_name_key(filename):
    base = os.path.basename(str(filename or '')).strip().casefold()
    return re.sub(r'(\.(pdf|txt|csv|xlsx|xls))+$', '', base)


def _drop_stale_packing_inbox(filename, number=''):
    """A later successful read of the same file replaces the old 'no glass rows' note."""
    key = _packing_name_key(filename)
    number_key = str(number or '').strip().casefold()
    inbox = []
    for row in _load_packing_inbox():
        message = row.get('message') or ''
        stale = _stale_packing_message(message)
        same_file = bool(key) and _packing_name_key(row.get('filename')) == key
        same_number = bool(number_key) and str(row.get('number') or '').strip().casefold() == number_key
        if stale and (same_file or same_number):
            continue
        inbox.append(row)
    _save_packing_inbox(inbox)


def _prune_resolved_packing_inbox():
    """Drop a no-glass note once that file or packing number is already on an order."""
    names = set()
    numbers = set()
    for order in load_orders():
        if order_status(order) == 'voided':
            continue
        for entry in order.get('packing_lists') or []:
            key = _packing_name_key(entry.get('filename'))
            if key:
                names.add(key)
            number = str(entry.get('number') or '').strip().casefold()
            if number:
                numbers.add(number)
    kept = []
    changed = False
    for row in _load_packing_inbox():
        message = row.get('message') or ''
        if not _stale_packing_message(message):
            kept.append(row)
            continue
        key = _packing_name_key(row.get('filename'))
        number = str(row.get('number') or '').strip().casefold()
        if key in names or (number and number in numbers) or any(saved and saved in key for saved in numbers):
            changed = True
            continue
        kept.append(row)
    if changed:
        _save_packing_inbox(kept)
    return kept


def _queue_packing(parsed, filename, stored, user, reason, message, candidates):
    rows = _load_packing_inbox()
    next_id = max([int(row.get('id') or 0) for row in rows] or [0]) + 1
    record = {
        'id': next_id,
        'filename': filename,
        'stored': stored,
        'parsed': parsed,
        'uploaded_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'uploaded_by': user.get('email') or '',
        'reason': reason,
        'message': message,
        'customer': parsed.get('customer') or '',
        'project': parsed.get('project') or parsed.get('job') or '',
        'po': parsed.get('po') or '',
        'number': parsed.get('number') or '',
        'rack': parsed.get('rack') or '',
        'candidates': [_packing_order_choice(order) for order in candidates],
        'customer_locked': False,
        'customer_id': '',
        'customer_name': '',
        'choices': [],
        'customers': [],
    }
    import packing
    recognized = packing.recognized_customer_ids(parsed, load_orders())
    if len(recognized) != 1:
        named = packing.match_customer_ids(parsed.get('customer'), load_customers())
        if len(named) == 1:
            recognized = named
    if len(recognized) == 1:
        allowed = [
            order for order in packing.orders_for_customer(recognized[0], load_orders())
            if not order.get('legacy')
        ]
        company = (
            (load_customers().get(recognized[0]) or {}).get('name')
            or next(
                (order.get('company') for order in load_orders() if order.get('customer_id') == recognized[0] and order.get('company')),
                parsed.get('customer') or '',
            )
        )
        record['customer_locked'] = True
        record['customer_id'] = recognized[0]
        record['customer_name'] = company
        record['choices'] = [_packing_order_choice(order) for order in allowed]
        if reason == 'no_match':
            record['message'] = (
                f'{parsed.get("project") or parsed.get("job") or "This job"} does not match a '
                f'{company} project. Choose one of that customer\'s orders.'
            )
    else:
        seen = []
        for order in load_orders():
            customer_id = order.get('customer_id')
            if not customer_id or customer_id in seen:
                continue
            if str(order.get('status') or '').lower() == 'delivered':
                continue
            seen.append(customer_id)
            record['customers'].append({
                'id': customer_id,
                'name': order.get('company') or customer_id,
            })
        record['orders'] = [
            _packing_order_choice(order) for order in load_orders()
            if str(order.get('status') or '').lower() != 'delivered' and not order.get('legacy')
        ]
        if parsed.get('rows') and not (parsed.get('customer') or '').strip():
            record['message'] = 'This packing list has no customer. Pick the customer, then one of their orders.'
        elif parsed.get('rows') and reason == 'no_match':
            record['message'] = 'The customer on this packing list was not recognized. Pick the customer, then one of their orders.'
    rows.append(record)
    _save_packing_inbox(rows)
    return record


def _retire_packing_number(number):
    """Take one packing-list number off every order before it is split again.

    Racks are left as they are. The following save allocates them from the new lists.
    """
    import packing
    label = str(number or '').strip()
    if not label:
        return []
    orders = load_orders()
    touched = []
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    for order in orders:
        changed = False
        for entry in order.get('packing_lists') or []:
            if entry.get('current', True) and str(entry.get('number') or '').strip() == label:
                entry['current'] = False
                entry['superseded_at'] = now
                changed = True
        if not changed:
            continue
        progress = packing.packing_progress(order)
        order['pack_status'] = progress['status']
        touched.append(order.get('id'))
    if touched:
        save_orders(orders)
    return touched


def _saved_packing_view(order, parsed):
    import packing
    lists = [row for row in (order.get('packing_lists') or []) if row.get('current', True)]
    current = next((row for row in reversed(lists) if str(row.get('number') or '') == str(parsed.get('number') or '')), None)
    if current is None and lists:
        current = lists[-1]
    current = current or {}
    return {
        'order_id': order.get('id'),
        'company': order.get('company') or '',
        'project': order.get('project') or '',
        'number': parsed.get('number') or '',
        'rack': parsed.get('rack') or '',
        'pack_status': order.get('pack_status') or '',
        'pack_status_label': _packing_status_label(order.get('pack_status')),
        'totals': packing.packing_progress(order)['totals'],
        'unmatched': current.get('unmatched') or [],
        'legacy_count': len(current.get('legacy_lines') or []),
        'ambiguous_count': len(current.get('ambiguous_lines') or []),
    }


def _leftover_piece_key(rows):
    """Identity of unmatched packing rows, using the printed serial when we renumbered."""
    found = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        serial = row.get('packing_serial', row.get('serial'))
        try:
            qty = int(row.get('qty') or 0)
        except (TypeError, ValueError):
            qty = 0
        found.append((str(serial), qty, str(row.get('floor') or '').strip().casefold()))
    return tuple(sorted(found))


def _leftovers_parked(orders, number, legacy_rows):
    """True when those unmatched rows already sit on a leftover legacy order."""
    if not legacy_rows:
        return True
    wanted = _leftover_piece_key(legacy_rows)
    label = str(number or '').strip()
    for order in orders or []:
        if not isinstance(order, dict) or not order.get('packing_leftover'):
            continue
        if str(order.get('status') or '').lower() == 'voided':
            continue
        for entry in order.get('packing_lists') or []:
            if not isinstance(entry, dict) or not entry.get('current', True):
                continue
            if str(entry.get('number') or '').strip() != label:
                continue
            if _leftover_piece_key(entry.get('lines') or []) == wanted:
                return True
    return False


def _leftover_serials(order, number, rows):
    """Serials that do not collide with another current list on this leftover order."""
    used = set()
    label = str(number or '').strip()
    for entry in (order or {}).get('packing_lists') or []:
        if not isinstance(entry, dict) or not entry.get('current', True):
            continue
        if str(entry.get('number') or '').strip() == label:
            continue
        for line in entry.get('lines') or []:
            try:
                used.add(int(line.get('serial')))
            except (TypeError, ValueError):
                continue
    assigned = []
    cursor = 1
    for _row in rows:
        while cursor in used:
            cursor += 1
        assigned.append(cursor)
        used.add(cursor)
        cursor += 1
    return assigned


def _mark_packing_leftover(order, source_ids):
    """Remember that this placeholder holds glass the real order did not match."""
    order['packing_leftover'] = True
    found = []
    for value in list(order.get('leftover_of') or []) + list(source_ids or []):
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number not in found:
            found.append(number)
    order['leftover_of'] = found
    label = ', '.join(str(number) for number in found) or 'the real order'
    sentence = (
        f'Leftover glass from packing lists on order {label}. '
        'These pieces were not on that order. This is not a duplicate and it is not invoiced.'
    )
    notes = str(order.get('notes') or '')
    if 'Leftover glass from packing lists' not in notes:
        order['notes'] = (notes + '\n' + sentence).strip()


def _park_packing_leftovers(parsed, plan, user, filename, stored, raw, home_id):
    """Save unmatched packing rows on one legacy order for this job name.

    A later list for the same customer and job is added to that order.
    Uploading the same packing-list number again replaces those rows.
    The rack stays on the real order, which still shows the lines as not in the ERP.
    """
    rows = []
    for row in (plan or {}).get('legacy') or []:
        if not isinstance(row, dict):
            continue
        try:
            qty = int(row.get('qty') or 0)
        except (TypeError, ValueError):
            qty = 0
        if qty > 0:
            rows.append(row)
    if not rows or home_id in (None, ''):
        return None
    orders = load_orders()
    home = next((row for row in orders if isinstance(row, dict) and row.get('id') == home_id), None)
    if not isinstance(home, dict) or home.get('legacy') or not home.get('customer_id'):
        return None
    project = _legacy_project(parsed) or str(home.get('project') or '').strip()
    if not project:
        return None
    customer_id = home.get('customer_id')
    customer = load_customers().get(customer_id) or {'name': home.get('company') or ''}
    source_ids = []
    for order_id, lines in ((plan or {}).get('by_order') or {}).items():
        if lines and order_id not in source_ids:
            source_ids.append(order_id)
    if home_id not in source_ids:
        source_ids.append(home_id)
    existing = _find_legacy_job(customer_id, project)
    if existing is None:
        existing = _new_legacy_order(customer_id, customer, project, user)
    order_id = existing.get('id')
    payload = raw if raw not in (None, b'') else _read_packing_file('inbox', stored)
    order_stored = _write_packing_file(order_id, filename, payload) if payload else (stored or '')
    serials = _leftover_serials(existing, (parsed or {}).get('number'), rows)
    lines = []
    for row, serial in zip(rows, serials):
        lines.append({
            'serial': serial,
            'packing_serial': row.get('serial'),
            'qty': int(row.get('qty') or 0),
            'floor': row.get('floor') or '',
            'description': row.get('description') or '',
            'width_mm': row.get('width_mm'),
            'height_mm': row.get('height_mm'),
            'rack': row.get('rack') or (parsed or {}).get('rack') or '',
            'label': row.get('label') or 'Legacy / not in ERP',
        })
    quiet = dict(parsed or {})
    quiet['rack'] = ''
    quiet['racks'] = []
    quiet['total_pcs'] = sum(line['qty'] for line in lines)
    quiet['total_sqft'] = None
    quiet['weight'] = None
    prepared = {
        'lines': lines,
        'unmatched': [],
        'legacy': [],
        'ambiguous': [],
        'home': False,
        'source_rows': None,
        'line_assignments': None,
    }

    def mutator(current):
        _mark_packing_leftover(current, source_ids)
        updated, _progress, _unmatched = _attach_packing_list(
            current, quiet, user, filename, order_stored, prepared,
        )
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error or not saved:
        return None
    import qb_links
    qb_links.acknowledge_legacy_coverage(saved.get('customer_id'))
    fresh = next((row for row in load_orders() if row.get('id') == saved.get('id')), saved)
    return _saved_packing_view(fresh, quiet)


def _place_split_packing(parsed, filename, stored, user, assignments=None, payload=None, home_override=None, header=None, replacing=False):
    """Save one receipt across the orders its lines actually match.

    Legacy lines stay on the header order's copy of the receipt so the rack
    still shows them. They are not packed quantity and they are not invoiced.
    """
    import packing
    orders = load_orders()
    hits = packing.candidate_orders(parsed, orders)
    chosen = packing.choose_packing_order(parsed, hits, orders)
    if header is None and home_override not in (None, ''):
        header = next((order for order in orders if order.get('id') == home_override), None)
    if header is None:
        header = chosen
    plan = packing.apply_line_assignments(
        packing.allocate_packing_lines(parsed, orders, header=header), assignments,
    )
    if not plan:
        return None
    home_id = home_override if home_override not in (None, '') else (chosen.get('id') if chosen else None)
    if home_id is None and header is not None:
        home_id = header.get('id')
    if home_id is None and plan['by_order']:
        home_id = next(iter(plan['by_order']))
    if home_id is None:
        message = 'No order matches this customer and project.'
        if plan['ambiguous']:
            message = 'These lines match more than one order. Choose the order before anything is packed.'
        queued = _queue_packing(parsed, filename, stored, user, 'ambiguous' if plan['ambiguous'] else 'no_match', message, hits)
        return [{'saved': None, 'review': queued}]
    raw = payload if payload is not None else _read_packing_file('inbox', stored)
    _retire_packing_number(parsed.get('number') or '')
    order_ids = [order_id for order_id in plan['by_order'] if order_id != home_id]
    order_ids.append(home_id)
    saved_rows = []
    source_rows = [row for row in (parsed.get('rows') or []) if isinstance(row, dict)]
    for order_id in order_ids:
        lines = list(plan['by_order'].get(order_id) or [])
        home = order_id == home_id
        if not lines and not home:
            continue
        order_stored = _write_packing_file(order_id, filename, raw) if raw else (stored or '')
        prepared = {
            'lines': lines,
            'unmatched': [
                {'serial': row.get('serial'), 'qty': row.get('qty'), 'reason': row.get('reason') or ''}
                for row in (plan['ambiguous'] if home else [])
            ],
            'legacy': plan['legacy'] if home else [],
            'ambiguous': plan['ambiguous'] if home else [],
            'home': home,
            'source_rows': source_rows if home else None,
            'line_assignments': list(assignments or []) if home else None,
        }

        def mutator(current, prepared=prepared, order_stored=order_stored):
            updated, _progress, _unmatched = _attach_packing_list(
                current, parsed, user, filename, order_stored, prepared, replacing=replacing,
            )
            return updated, None

        saved, error = update_order(order_id, mutator)
        if error:
            queued = _queue_packing(parsed, filename, stored, user, 'no_match', error, [])
            return [{'saved': None, 'review': queued}]
        saved_rows.append({'saved': _saved_packing_view(saved, parsed), 'review': None})
    parked = _park_packing_leftovers(parsed, plan, user, filename, stored, raw, home_id)
    if parked:
        saved_rows.append({'saved': parked, 'review': None})
    return saved_rows or [{'saved': None, 'review': None}]


def _place_parsed_packing(parsed, filename, stored, user, replacing=False):
    import packing
    rows = parsed.get('rows') or []
    warnings = list(parsed.get('warnings') or [])
    if rows:
        _drop_stale_packing_inbox(filename, parsed.get('number') or '')
    if rows and packing.allocate_packing_lines(parsed, load_orders()) is not None:
        placed = _place_split_packing(parsed, filename, stored, user, replacing=replacing)
        if placed is not None:
            return placed
    if not rows:
        message = warnings[0] if warnings else 'No glass rows were found in that packing list.'
        queued = _queue_packing(parsed, filename, stored, user, 'no_match', message, [])
        return {'saved': None, 'review': queued}
    orders = load_orders()
    hits = packing.candidate_orders(parsed, orders)
    hits, needs_choice = packing.focus_replacements(parsed, hits)
    if needs_choice:
        message = (
            'This job is already invoiced on an older order. '
            'Several newer orders are not invoiced yet. Choose the order.'
        )
        queued = _queue_packing(parsed, filename, stored, user, 'ambiguous', message, hits)
        return {'saved': None, 'review': queued}
    chosen = packing.choose_packing_order(parsed, hits, orders)
    if chosen is None:
        possible = [] if hits else packing.possible_orders(parsed, orders)
        if len(hits) > 1:
            message = 'More than one order matches this customer and project. Choose the order.'
            reason = 'ambiguous'
            candidates = hits
        elif possible:
            message = 'Possible match, confirm?'
            reason = 'possible'
            candidates = possible
        else:
            message = 'No order matches this customer and project.'
            reason = 'no_match'
            candidates = hits
        if warnings and reason != 'possible':
            message = message + ' ' + ' '.join(warnings)
        queued = _queue_packing(parsed, filename, stored, user, reason, message, candidates)
        return {'saved': None, 'review': queued}
    order = chosen
    order_stored = _write_packing_file(order.get('id'), filename, _read_packing_file('inbox', stored))

    def mutator(current):
        updated, progress, unmatched = _attach_packing_list(
            current, parsed, user, filename, order_stored, replacing=replacing,
        )
        return updated, None

    saved, error = update_order(order.get('id'), mutator)
    if error:
        queued = _queue_packing(parsed, filename, stored, user, 'no_match', error, [])
        return {'saved': None, 'review': queued}
    return {
        'saved': {
            'order_id': saved.get('id'),
            'company': saved.get('company') or '',
            'project': saved.get('project') or '',
            'number': parsed.get('number') or '',
            'rack': parsed.get('rack') or '',
            'pack_status': saved.get('pack_status') or '',
            'pack_status_label': _packing_status_label(saved.get('pack_status')),
            'totals': packing.packing_progress(saved)['totals'],
            'unmatched': (saved.get('packing_lists') or [])[-1].get('unmatched') or [],
        },
        'review': None,
    }


def _current_split_signature(orders, number):
    import packing
    matched = []
    legacy = []
    ambiguous = []
    label = str(number or '').strip()
    for order in orders or []:
        if not isinstance(order, dict):
            continue
        for entry in order.get('packing_lists') or []:
            if not isinstance(entry, dict) or not entry.get('current', True):
                continue
            if str(entry.get('number') or '').strip() != label:
                continue
            if order.get('packing_leftover'):
                continue
            for line in entry.get('lines') or []:
                try:
                    matched.append((int(order.get('id')), int(line.get('serial')), int(line.get('qty') or 0)))
                except (TypeError, ValueError):
                    continue
            for line in entry.get('legacy_lines') or []:
                try:
                    qty = int(line.get('qty') or 0)
                except (TypeError, ValueError):
                    qty = 0
                legacy.append((str(line.get('serial')), qty, str(line.get('floor') or '')))
            for line in entry.get('ambiguous_lines') or []:
                try:
                    qty = int(line.get('qty') or 0)
                except (TypeError, ValueError):
                    qty = 0
                ambiguous.append((str(line.get('serial')), qty, str(line.get('floor') or '')))
    return (tuple(sorted(matched)), tuple(sorted(legacy)), tuple(sorted(ambiguous)))


def _parsed_for_stored_list(order, entry):
    """Rows to match again: the copy saved with the list, or the file on disk."""
    import packing
    rows = entry.get('source_rows')
    if isinstance(rows, list) and rows:
        return {
            'rows': rows,
            'customer': entry.get('customer') or order.get('company') or '',
            'project': entry.get('project') or order.get('project') or '',
            'job': entry.get('project') or order.get('project') or '',
            'number': entry.get('number') or '',
            'rack': entry.get('rack') or '',
            'rack_name': entry.get('rack_name') or '',
            'racks': list(entry.get('racks') or []),
            'date': entry.get('date') or '',
            'po': entry.get('po') or '',
            'weight': entry.get('weight'),
            'weight_unit': entry.get('weight_unit') or '',
            'total_pcs': entry.get('total_pcs'),
            'total_sqft': entry.get('total_sqft'),
            'warnings': [],
        }
    path = _locate_packing_file(order.get('id'), entry.get('stored'), entry.get('number'))
    if not path:
        return None
    try:
        with open(path, 'rb') as handle:
            payload = handle.read()
    except OSError:
        return None
    if not payload:
        return None
    documents = packing.parse_packing_upload(entry.get('filename') or os.path.basename(path), payload)
    number = str(entry.get('number') or '')
    chosen = next((doc for doc in documents if str(doc.get('number') or '') == number), None)
    if chosen is None and len(documents) == 1:
        chosen = documents[0]
    return chosen


def _packing_file_bytes(order, entry):
    path = _locate_packing_file(order.get('id'), entry.get('stored'), entry.get('number'))
    if not path:
        return b''
    try:
        with open(path, 'rb') as handle:
            return handle.read()
    except OSError:
        return b''


def _invoice_packing_reasons(invoice, order, legacy_lines):
    """Why an issued invoice needs a person: it billed glass the order does not have packed."""
    import packing
    reasons = []
    packed = {}
    if order:
        packed = {int(row['serial']): int(row['packed']) for row in packing.packing_progress(order)['serials']}
    for line in (invoice or {}).get('items') or []:
        if not isinstance(line, dict):
            continue
        try:
            serial = int(line.get('serial'))
            pcs = int(line.get('pcs') or 0)
        except (TypeError, ValueError):
            serial = None
            pcs = 0
        if serial is not None and pcs > int(packed.get(serial) or 0):
            reasons.append(
                f'Serial {serial} is billed for {pcs}, and only {int(packed.get(serial) or 0)} are packed.'
            )
        signature = packing.build_signature(line.get('name') or line.get('description'))
        if not signature:
            continue
        for legacy in legacy_lines or []:
            if packing.build_signature(legacy.get('description')) != signature:
                continue
            width = line.get('width_mm')
            height = line.get('height_mm')
            if width in (None, '') or height in (None, ''):
                reasons.append(
                    f'Legacy / not in ERP ({legacy.get("floor") or legacy.get("serial")}) is on this invoice.'
                )
                break
            try:
                same = packing.sizes_match(legacy.get('width_mm'), legacy.get('height_mm'), width, height)
            except (TypeError, ValueError):
                same = False
            if same:
                reasons.append(
                    f'Legacy / not in ERP ({legacy.get("floor") or legacy.get("serial")}) is on this invoice.'
                )
                break
    return reasons


def _correct_draft_invoice(invoice, order):
    """Shrink a draft that is not in QuickBooks down to the packed ERP lines.

    Returns True when the draft changed, False when it was already right, and
    None when the totals are not a plain sum of the lines (left for a person).
    """
    import packing
    items = [row for row in (invoice.get('items') or []) if isinstance(row, dict)]
    try:
        item_sum = round(sum(float(row.get('total') or 0) for row in items), 2)
        invoice_total = round(float(invoice.get('total') or 0), 2)
    except (TypeError, ValueError):
        return None
    if abs(item_sum - invoice_total) > 0.05:
        return None
    packed = {int(row['serial']): int(row['packed']) for row in packing.packing_progress(order)['serials']}
    used = {}
    rewritten = []
    changed = False
    for item in items:
        try:
            serial = int(item.get('serial'))
            pcs = int(item.get('pcs') or 0)
        except (TypeError, ValueError):
            rewritten.append(item)
            continue
        room = max(0, int(packed.get(serial) or 0) - int(used.get(serial) or 0))
        keep = min(pcs, room) if serial in packed else pcs
        if serial not in packed:
            signature = packing.build_signature(item.get('name') or item.get('description'))
            legacy_hit = False
            if signature:
                for entry in order.get('packing_lists') or []:
                    if not entry.get('current', True):
                        continue
                    for legacy in entry.get('legacy_lines') or []:
                        if packing.build_signature(legacy.get('description')) == signature:
                            legacy_hit = True
                            break
            if legacy_hit:
                changed = True
                continue
            rewritten.append(item)
            continue
        used[serial] = int(used.get(serial) or 0) + keep
        if keep == pcs:
            rewritten.append(item)
            continue
        changed = True
        if keep <= 0:
            continue
        copy = dict(item)
        factor = keep / pcs if pcs else 0
        copy['pcs'] = keep
        if item.get('total') not in (None, ''):
            copy['total'] = round(float(item['total']) * factor, 2)
        if item.get('sqf') not in (None, ''):
            copy['sqf'] = round(float(item['sqf']) * factor, 2)
        rewritten.append(copy)
    if not changed:
        return False
    new_total = round(sum(float(row.get('total') or 0) for row in rewritten), 2)
    try:
        paid = round(float(invoice.get('total') or 0) - float(invoice.get('balance') if invoice.get('balance') not in (None, '') else invoice.get('total') or 0), 2)
    except (TypeError, ValueError):
        paid = 0
    invoice['items'] = rewritten
    invoice['total'] = new_total
    invoice['balance'] = round(new_total - paid, 2)
    audit = list(invoice.get('audit') or [])
    audit.append({
        'action': 'corrected',
        'note': 'Packed quantity was corrected. Legacy glass was taken off this draft.',
    })
    invoice['audit'] = audit
    return True


def _review_packing_invoices(order_ids):
    """Correct drafts on the orders that were re-split. Issued invoices are only listed."""
    orders = {row.get('id'): row for row in load_orders() if isinstance(row, dict)}
    legacy_lines = []
    for order_id in order_ids:
        for entry in (orders.get(order_id) or {}).get('packing_lists') or []:
            if entry.get('current', True):
                legacy_lines.extend(entry.get('legacy_lines') or [])
    drafts = []
    issued = []
    invoices = load_invoices()
    changed = False
    for invoice in invoices:
        if not isinstance(invoice, dict) or invoice.get('voided'):
            continue
        if invoice.get('order_id') not in order_ids:
            continue
        order = orders.get(invoice.get('order_id'))
        if not order:
            continue
        reasons = _invoice_packing_reasons(invoice, order, legacy_lines)
        issued_now = bool(invoice.get('qbo_id')) or str(invoice.get('qbo_sync') or '') == 'synced'
        if issued_now:
            if reasons:
                issued.append({
                    'id': invoice.get('id'),
                    'number': invoice.get('number'),
                    'order_id': invoice.get('order_id'),
                    'reasons': reasons,
                })
            continue
        result = _correct_draft_invoice(invoice, order)
        if result is None:
            issued.append({
                'id': invoice.get('id'),
                'number': invoice.get('number'),
                'order_id': invoice.get('order_id'),
                'reasons': reasons or ['This draft could not be recalculated safely.'],
            })
        elif result:
            changed = True
            drafts.append({'id': invoice.get('id'), 'number': invoice.get('number'), 'order_id': invoice.get('order_id')})
    if changed:
        save_invoices(invoices)
    return drafts, issued


def recompute_packing_allocations(user):
    """Re-match packing lists already on orders. QuickBooks is not called.

    A list that is already split the same way is left alone. Issued invoices
    that still contain legacy glass are returned for a person to review.
    A leftover order is shown on the QuickBooks invoice already linked to its
    real order. No line amount is assigned, and rack numbers are not read.
    """
    import packing
    orders = load_orders()
    jobs = []
    seen = set()
    for order in orders:
        if not isinstance(order, dict):
            continue
        for entry in order.get('packing_lists') or []:
            if not isinstance(entry, dict) or not entry.get('current', True):
                continue
            number = str(entry.get('number') or '').strip()
            if not number or number in seen:
                continue
            if entry.get('receipt_home') is False:
                continue
            parsed = _parsed_for_stored_list(order, entry)
            if not parsed:
                continue
            plan = packing.allocate_packing_lines(parsed, orders, header=order)
            if plan is None:
                continue
            plan = packing.apply_line_assignments(plan, entry.get('line_assignments') or [])
            if (
                packing.split_signature(plan) == _current_split_signature(orders, number)
                and _leftovers_parked(orders, number, plan.get('legacy') or [])
            ):
                seen.add(number)
                continue
            seen.add(number)
            jobs.append((order, entry, parsed, list(entry.get('line_assignments') or [])))
    corrected = []
    order_ids = set()
    for order, entry, parsed, assignments in jobs:
        placed = _place_split_packing(
            parsed,
            entry.get('filename') or '',
            entry.get('stored') or '',
            user,
            assignments=assignments,
            payload=_packing_file_bytes(order, entry),
            header=order,
        )
        for row in placed or []:
            saved = row.get('saved') or {}
            if saved.get('order_id') not in (None, ''):
                order_ids.add(saved.get('order_id'))
            if saved.get('number'):
                corrected.append({
                    'number': saved.get('number'),
                    'order_id': saved.get('order_id'),
                    'packed': (saved.get('totals') or {}).get('packed'),
                    'legacy_count': saved.get('legacy_count') or 0,
                    'ambiguous_count': saved.get('ambiguous_count') or 0,
                })
    drafts, issued = _review_packing_invoices(order_ids)
    made = _promote_packed_orders(user)
    import qb_links
    qb_links.acknowledge_legacy_coverage()
    return {
        'corrected': corrected,
        'draft_invoices': drafts,
        'issued_invoices': issued,
        'made_orders': made,
    }


def _promote_packed_orders(user):
    """Set Made on orders whose packing already covers every line. No QuickBooks call."""
    orders = load_orders()
    changed = []
    for order in orders:
        if not isinstance(order, dict):
            continue
        before = order_status(order)
        _sync_made_from_packing(order, user)
        after = order_status(order)
        if after != before:
            changed.append({'id': order.get('id'), 'status': after})
    if changed:
        save_orders(orders)
    return changed


def _read_packing_file(scope, stored):
    path = _locate_packing_file(scope, stored)
    if not path:
        return b''
    with open(path, 'rb') as handle:
        return handle.read()


def _locate_packing_file(order_id, stored, number=''):
    """Find a saved packing list on the data disk.

    Uploads are written under DATA_DIR/packing_files. A deploy does not keep
    files that were written next to the app, so both places are checked, and a
    file whose name contains the packing-list number still counts.
    """
    from storage import BASE_DIR, data_dir
    raw = str(stored or '').replace('\\', '/').strip()
    name = os.path.basename(raw)
    roots = []
    for root in (data_dir(), os.path.join(BASE_DIR, 'data')):
        if root and root not in roots:
            roots.append(root)
    candidates = []
    if raw and os.path.isabs(raw):
        candidates.append(raw)
    if name:
        for root in roots:
            candidates.append(os.path.join(root, 'packing_files', str(order_id), name))
            candidates.append(os.path.join(root, 'packing_files', 'inbox', name))
            candidates.append(os.path.join(root, 'shipment_files', str(order_id), name))
    seen = set()
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        if path and os.path.isfile(path):
            return path
    token = re.sub(r'[^A-Za-z0-9]+', '', str(number or '')).lower()
    for root in roots:
        for folder in ('packing_files', 'shipment_files'):
            base = os.path.join(root, folder)
            if not os.path.isdir(base):
                continue
            for dirpath, _dirs, files in os.walk(base):
                for filename in files:
                    full = os.path.join(dirpath, filename)
                    if name and filename == name:
                        return full
                    compact = re.sub(r'[^A-Za-z0-9]+', '', filename).lower()
                    if token and token in compact:
                        return full
    return ''


def _pending_packing_path():
    return os.path.join(data_dir(), 'packing_pending.json')


def _load_pending_packing():
    from storage import lock_for, read_json
    path = _pending_packing_path()
    with lock_for(path):
        rows = read_json(path, [])
    return rows if isinstance(rows, list) else []


def _save_pending_packing(rows):
    from storage import atomic_write_json, lock_for
    path = _pending_packing_path()
    with lock_for(path):
        atomic_write_json(path, rows)


def _current_lists_for_number(number):
    label = str(number or '').strip().casefold()
    if not label:
        return []
    found = []
    for order in load_orders():
        if not isinstance(order, dict):
            continue
        for entry in order.get('packing_lists') or []:
            if not isinstance(entry, dict) or not entry.get('current', True):
                continue
            if str(entry.get('number') or '').strip().casefold() == label:
                found.append((order, entry))
    return found


def _preferred_packing_entry(holders):
    for order, entry in holders:
        if entry.get('receipt_home') and entry.get('source_rows'):
            return order, entry
    for order, entry in holders:
        if entry.get('source_rows'):
            return order, entry
    return holders[0]


def _packed_after_replace(order, number, new_lines):
    """Packed totals if this packing-list number is swapped for new_lines."""
    import packing
    catalog = packing.serial_catalog(order)
    packed = {row['serial']: 0 for row in catalog}
    label = str(number or '').strip().casefold()
    for entry in order.get('packing_lists') or []:
        if not isinstance(entry, dict) or not entry.get('current', True):
            continue
        if str(entry.get('number') or '').strip().casefold() == label:
            continue
        for line in entry.get('lines') or []:
            try:
                serial = int(line.get('serial'))
                qty = int(line.get('qty') or 0)
            except (TypeError, ValueError):
                continue
            if serial in packed and qty > 0:
                packed[serial] += qty
    for line in new_lines or []:
        try:
            serial = int(line.get('serial'))
            qty = int(line.get('qty') or 0)
        except (TypeError, ValueError):
            continue
        if serial in packed and qty > 0:
            packed[serial] += qty
    ordered_total = packed_total = 0
    complete = True
    for item in catalog:
        got = min(packed.get(item['serial'], 0), item['ordered'])
        if got < item['ordered']:
            complete = False
        ordered_total += item['ordered']
        packed_total += got
    if ordered_total <= 0:
        complete = False
    current = order_status(order)
    if complete and current == 'sent':
        after = 'made'
    elif (not complete) and current == 'made' and order.get('status_auto') == 'made':
        after = 'sent'
    else:
        after = current
    return {'packed': packed_total, 'ordered': ordered_total, 'status': after}


def _replacement_warnings(holders):
    """Issued invoices and trucks already out. Replacing a list does not change them."""
    warnings = []
    order_ids = {order.get('id') for order, _entry in holders}
    for invoice in load_invoices():
        if not isinstance(invoice, dict) or invoice.get('voided'):
            continue
        if invoice.get('order_id') not in order_ids:
            continue
        issued = bool(invoice.get('qbo_id')) or str(invoice.get('qbo_sync') or '') == 'synced'
        if not issued:
            continue
        number = invoice.get('number') or invoice.get('id')
        warnings.append({
            'kind': 'invoice',
            'id': invoice.get('id'),
            'number': number,
            'message': f'Invoice {number} is already issued. It is left unchanged for review.',
        })
    rack_numbers = []
    for _order, entry in holders:
        numbers = [str(value).strip() for value in (entry.get('racks') or []) if str(value or '').strip()]
        if not numbers and str(entry.get('rack') or '').strip():
            numbers = [str(entry.get('rack')).strip()]
        rack_numbers.extend(numbers)
    from storage import racks_path, read_json
    import racks as rack_book
    stored = read_json(racks_path(), {})
    if not isinstance(stored, dict):
        stored = {}
    seen_racks = set()
    for number in rack_numbers:
        if number in seen_racks:
            continue
        seen_racks.add(number)
        row = stored.get(number) if isinstance(stored.get(number), dict) else {}
        if row.get('status') == rack_book.AT_CUSTOMER:
            warnings.append({
                'kind': 'rack',
                'number': number,
                'message': f'Rack {number} is already at the customer. Replacing the list does not change that delivery.',
            })
    seen_shipments = set()
    for order, _entry in holders:
        for shipment in order.get('shipments') or []:
            if not isinstance(shipment, dict) or shipment.get('voided'):
                continue
            key = (order.get('id'), shipment.get('id') or shipment.get('number'))
            if key in seen_shipments:
                continue
            seen_shipments.add(key)
            label = shipment.get('number') or 'shipment'
            state = shipment.get('status') or 'shipped'
            warnings.append({
                'kind': 'shipment',
                'message': (
                    f'Order {order.get("project") or order.get("id")} has shipment {label} ({state}). '
                    'Replacing the list does not change it.'
                ),
            })
    return warnings


def _replacement_effect(parsed, holders):
    import packing
    orders = load_orders()
    by_id = {order.get('id'): order for order in orders if isinstance(order, dict)}
    header = holders[0][0] if len({order.get('id') for order, _entry in holders}) == 1 else None
    if header is None:
        hits = packing.candidate_orders(parsed, orders)
        header = packing.choose_packing_order(parsed, hits, orders)
    plan = packing.allocate_packing_lines(parsed, orders, header=header)
    new_lines = {}
    if plan is None:
        target = header or (holders[0][0] if holders else None)
        if target is not None:
            matched, _unmatched = packing.classify_rows(target, parsed)
            new_lines = {target.get('id'): matched}
    else:
        new_lines = dict(plan.get('by_order') or {})
    affected = {order.get('id') for order, _entry in holders}
    affected.update(new_lines)
    number = parsed.get('number') or ''
    effects = []
    for order_id in sorted(affected, key=lambda value: value or 0):
        order = by_id.get(order_id)
        if not order or order.get('packing_leftover'):
            continue
        before = packing.packing_progress(order)
        after = _packed_after_replace(order, number, new_lines.get(order_id) or [])
        effects.append({
            'order_id': order_id,
            'project': order.get('project') or '',
            'company': order.get('company') or '',
            'packed_before': before['totals']['packed'],
            'ordered': before['totals']['ordered'],
            'packed_after': after['packed'],
            'status_before': STATUS_LABELS.get(order_status(order), order_status(order)),
            'status_after': STATUS_LABELS.get(after['status'], after['status']),
        })
    return effects


def _queue_packing_replacement(parsed, filename, stored, user, holders):
    import packing
    _order, entry = _preferred_packing_entry(holders)
    diff = packing.packing_content_diff(entry, parsed)
    number = str((parsed or {}).get('number') or '').strip().casefold()
    rows = [
        row for row in _load_pending_packing()
        if str(row.get('number') or '').strip().casefold() != number
    ]
    next_id = max([int(row.get('id') or 0) for row in _load_pending_packing()] or [0]) + 1
    record = {
        'id': next_id,
        'filename': filename,
        'stored': stored,
        'number': parsed.get('number') or '',
        'parsed': parsed,
        'uploaded_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'uploaded_by': user.get('email') or '',
        'preview': {
            'differences': diff or {},
            'effect': _replacement_effect(parsed, holders),
            'warnings': _replacement_warnings(holders),
        },
    }
    rows.append(record)
    _save_pending_packing(rows)
    return record


def _public_pending(record):
    return {
        'kind': 'changed',
        'id': record.get('id'),
        'filename': record.get('filename') or '',
        'number': record.get('number') or '',
        'preview': record.get('preview') or {},
    }


def _accept_packing_upload(filename, payload, user):
    import packing
    if not payload:
        parsed = {'rows': [], 'warnings': ['The file is empty.'], 'customer': '', 'project': '', 'po': '', 'number': '', 'rack': '', 'job': ''}
        stored = ''
        return [_describe_upload_result(_place_parsed_packing(parsed, filename, stored, user), filename)]
    if len(payload) > 25 * 1024 * 1024:
        parsed = {'rows': [], 'warnings': ['The packing list is larger than 25 MB.'], 'customer': '', 'project': '', 'po': '', 'number': '', 'rack': '', 'job': ''}
        return [_describe_upload_result(_place_parsed_packing(parsed, filename, '', user), filename)]
    try:
        documents = packing.parse_packing_upload(filename, payload)
    except Exception:
        documents = [{
            'rows': [], 'warnings': ['The packing list could not be read.'],
            'customer': '', 'project': '', 'po': '', 'number': '', 'rack': '', 'job': '',
        }]
    stored = _write_packing_file('inbox', filename, payload)
    results = []
    for parsed in documents:
        number = str((parsed or {}).get('number') or '').strip()
        holders = _current_lists_for_number(number) if (parsed or {}).get('rows') else []
        if holders:
            _order, entry = _preferred_packing_entry(holders)
            if packing.packing_content_diff(entry, parsed) is None:
                when = format_pacific(entry.get('uploaded_at')) or 'an earlier upload'
                who = entry.get('uploaded_by') or 'unknown'
                results.append({
                    'kind': 'unchanged',
                    'filename': filename,
                    'number': number,
                    'uploaded_at': entry.get('uploaded_at') or '',
                    'uploaded_by': who,
                    'message': f'{number} was already uploaded on {when} by {who}. Nothing changed.',
                })
                continue
            pending = _queue_packing_replacement(parsed, filename, stored, user, holders)
            shown = _public_pending(pending)
            shown['filename'] = filename
            results.append(shown)
            continue
        placed = _place_parsed_packing(parsed, filename, stored, user)
        items = placed if isinstance(placed, list) else [placed]
        for item in items:
            results.append(_describe_upload_result(item, filename))
    return results


def _describe_upload_result(item, filename):
    item = dict(item or {})
    item['filename'] = filename
    if item.get('kind'):
        return item
    if item.get('saved'):
        item['kind'] = 'new'
        item['number'] = (item.get('saved') or {}).get('number') or ''
        return item
    review = item.get('review') or {}
    item['message'] = review.get('message') or 'The packing list was not saved.'
    item['kind'] = 'error' if not (review.get('parsed') or {}).get('rows') else 'review'
    return item


@app.route('/api/packing-lists', methods=['GET'])
@module_required('orders')
def list_packing_lists():
    user = current_user()
    if not staff_can_order(user):
        return json_error('Access denied', 403)
    import packing
    groups = []
    for order in orders_visible_to(user, load_orders()):
        current = [row for row in order.get('packing_lists') or [] if row.get('current', True)]
        if not current and not order.get('pack_status'):
            continue
        progress = packing.packing_progress(order)
        groups.append({
            'order_id': order.get('id'),
            'company': order.get('company') or '',
            'project': order.get('project') or '',
            'po': order.get('po') or '',
            'pack_status': progress['status'],
            'pack_status_label': progress['status_label'],
            'totals': progress['totals'],
            'lists': _packing_payload(order, True)['packing_lists'],
        })
    return jsonify({
        'projects': groups,
        'inbox': _prune_resolved_packing_inbox(),
        'pending': [_public_pending(row) for row in _load_pending_packing()],
    })


@app.route('/api/packing-lists', methods=['POST'])
@module_required('orders')
def upload_packing_lists():
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to upload packing lists.', 403)
    uploads = request.files.getlist('files') or request.files.getlist('file')
    uploads = [item for item in uploads if item and item.filename]
    if not uploads:
        return json_error('Choose at least one packing list.', 400)
    saved = []
    review = []
    results = []
    for upload in uploads:
        payload = upload.read(25 * 1024 * 1024 + 1)
        try:
            batch = _accept_packing_upload(upload.filename, payload, user)
        except Exception:
            logger.exception('Packing list %s was not read', upload.filename)
            results.append({
                'kind': 'error',
                'filename': upload.filename,
                'message': f'{upload.filename} could not be read.',
            })
            continue
        for result in batch:
            results.append(result)
            if result.get('saved'):
                saved.append(result['saved'])
            if result.get('review'):
                review.append(result['review'])
    return jsonify({'saved': saved, 'review': review, 'results': results})


@app.route('/api/packing-lists/replace', methods=['POST'])
@module_required('orders')
def replace_packing_list():
    """Swap one saved packing list for a new version. Issued invoices are not changed."""
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to upload packing lists.', 403)
    data = json_body() or {}
    if not data.get('confirm'):
        return json_error('Confirm the replacement before the new version is saved.', 400)
    try:
        pending_id = int(data.get('id'))
    except (TypeError, ValueError):
        return json_error('Choose the packing list to replace.', 400)
    rows = _load_pending_packing()
    record = next((row for row in rows if row.get('id') == pending_id), None)
    if not record:
        return json_error('That replacement is no longer waiting.', 404)
    placed = _place_parsed_packing(
        record.get('parsed') or {}, record.get('filename') or '', record.get('stored') or '', user, replacing=True,
    )
    items = placed if isinstance(placed, list) else [placed]
    saved = []
    review = []
    for item in items:
        described = _describe_upload_result(item, record.get('filename') or '')
        if described.get('saved'):
            saved.append(described['saved'])
        if described.get('review'):
            review.append(described['review'])
    if not saved:
        message = (review[0].get('message') if review else '') or 'The new version was not saved.'
        return json_error(message, 400)
    _save_pending_packing([row for row in rows if row.get('id') != pending_id])
    warnings = ((record.get('preview') or {}).get('warnings') or [])
    return jsonify({
        'saved': saved,
        'review': review,
        'warnings': warnings,
        'number': record.get('number') or '',
        'message': f'Packing list {record.get("number") or ""} replaced by {user.get("email") or "unknown"}.',
    })


@app.route('/api/packing-lists/pending/<int:pending_id>', methods=['DELETE'])
@module_required('orders')
def cancel_packing_replacement(pending_id):
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to upload packing lists.', 403)
    rows = _load_pending_packing()
    if not any(row.get('id') == pending_id for row in rows):
        return json_error('That replacement is no longer waiting.', 404)
    _save_pending_packing([row for row in rows if row.get('id') != pending_id])
    return jsonify({'cancelled': pending_id})


@app.route('/api/packing-lists/recompute', methods=['POST'])
@module_required('orders')
def recompute_saved_packing_lists():
    """Match saved packing lists again. Issued invoices and QuickBooks are not changed."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can re-read packing lists.', 403)
    return jsonify(recompute_packing_allocations(user))


def _legacy_project(parsed):
    return str((parsed or {}).get('project') or (parsed or {}).get('job') or '').strip()


def _find_legacy_job(customer_id, project):
    import job_names
    if not customer_id or not str(project or '').strip():
        return None
    for order in load_orders():
        if str(order.get('status') or '').lower() == 'voided':
            continue
        if order.get('qb_sync_legacy'):
            continue
        if order.get('legacy') and order.get('customer_id') == customer_id and job_names.relation(customer_id, project, order.get('project')) == 'exact':
            return order
    return None


def _real_orders_for_job(customer_id, project):
    """Non-voided ERP orders for this customer that are the same job."""
    import job_names
    found = []
    for order in load_orders():
        if not isinstance(order, dict) or order.get('legacy'):
            continue
        if order.get('customer_id') != customer_id:
            continue
        if str(order.get('status') or '').lower() == 'voided':
            continue
        if job_names.relation(customer_id, project, order.get('project')) == 'exact':
            found.append(order)
    return found


def _new_legacy_order(customer_id, customer, project, user):
    approved_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return append_order({
        'legacy': True,
        'customer_id': customer_id,
        'company': (customer or {}).get('name') or '',
        'project': project,
        'po': '',
        'status': 'approved',
        'currency': _required_currency(customer) if customer else 'usd',
        'items': [],
        'total': 0,
        'igu_subtotal': 0,
        'igu_total': 0,
        'discount': {'type': 'percent', 'value': 0},
        'discount_amount': 0,
        'extra_charges': [],
        'shipments': [],
        'packing_lists': [],
        'notes': 'Legacy job. Packed before this order was in the ERP. No quote price and no customer invoice.',
        'date': date.today().isoformat(),
        'approved_by': user.get('email') or '',
        'approved_at': approved_at,
        'changelog': [],
        'quote_id': None,
    })


def _attach_inbox_to_order(record, order, user):
    payload = _read_packing_file('inbox', record.get('stored'))
    stored = _write_packing_file(order.get('id'), record.get('filename') or '', payload) if payload else ''

    def mutator(current):
        updated, _progress, _unmatched = _attach_packing_list(
            current, record.get('parsed') or {}, user, record.get('filename') or '', stored,
        )
        return updated, None

    return update_order(order.get('id'), mutator)


def _assign_legacy_packing(inbox_id, user, data):
    inbox = _load_packing_inbox()
    record = next((row for row in inbox if row.get('id') == inbox_id), None)
    if not record:
        return json_error('Not found', 404)
    parsed = record.get('parsed') or {}
    if not parsed.get('rows'):
        return json_error('This packing list has no glass rows to save.', 400)
    customer_id = record.get('customer_id') or clean_text(data.get('customer_id'), 80)
    if not customer_id:
        return json_error('Pick the customer first, then choose Not an ERP order.', 400)
    customer = load_customers().get(customer_id)
    if not customer:
        return json_error('Unknown customer.', 400)
    project = _legacy_project(parsed)
    if not project:
        return json_error('This packing list has no job name to keep as the legacy reference.', 400)
    real_orders = _real_orders_for_job(customer_id, project)
    import job_names
    import packing
    if not real_orders and packing.possible_orders(parsed, load_orders()):
        return json_error(
            'Possible match, confirm? Choose Same job or Different order before creating a placeholder.',
            400,
        )
    if real_orders and not job_names.same_name_set(real_orders, lambda order: order.get('project')):
        return json_error(
            'This job matches more than one order. Choose the order. No placeholder was created.',
            400,
        )
    if len(real_orders) > 1:
        return json_error(
            'This job is already on more than one order. Choose the order. No placeholder was created.',
            400,
        )
    if len(real_orders) == 1:
        saved, error = _attach_inbox_to_order(record, real_orders[0], user)
        if error:
            return json_error(error, 400)
        _save_packing_inbox([row for row in inbox if row.get('id') != inbox_id])
        import packing
        progress = packing.packing_progress(saved)
        return jsonify({
            'order_id': saved.get('id'),
            'legacy': False,
            'created': False,
            'company': saved.get('company') or '',
            'project': saved.get('project') or '',
            'pack_status': progress['status'],
            'pack_status_label': progress['status_label'],
            'totals': progress['totals'],
            'unmatched': (saved.get('packing_lists') or [])[-1].get('unmatched') or [],
        })
    existing = _find_legacy_job(customer_id, project)
    created = existing is None
    if created:
        existing = _new_legacy_order(customer_id, customer, project, user)
    saved, error = _attach_inbox_to_order(record, existing, user)
    if error:
        return json_error(error, 400)
    _save_packing_inbox([row for row in inbox if row.get('id') != inbox_id])
    import packing
    progress = packing.packing_progress(saved)
    return jsonify({
        'order_id': saved.get('id'),
        'legacy': True,
        'created': created,
        'company': saved.get('company') or '',
        'project': saved.get('project') or '',
        'pack_status': progress['status'],
        'pack_status_label': progress['status_label'],
        'totals': progress['totals'],
        'unmatched': (saved.get('packing_lists') or [])[-1].get('unmatched') or [],
    })


@app.route('/api/packing-inbox/<int:inbox_id>/assign', methods=['POST'])
@module_required('orders')
def assign_packing_list(inbox_id):
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to upload packing lists.', 403)
    data = json_body() or {}
    if str(data.get('order_id') or '') == 'legacy':
        return _assign_legacy_packing(inbox_id, user, data)
    try:
        order_id = int(data.get('order_id'))
    except (TypeError, ValueError):
        return json_error('Choose the order this packing list belongs to.', 400)
    inbox = _load_packing_inbox()
    record = next((row for row in inbox if row.get('id') == inbox_id), None)
    if not record:
        return json_error('Not found', 404)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    import packing
    recognized = packing.recognized_customer_ids(record.get('parsed') or {}, load_orders())
    if len(recognized) == 1 and visible.get('customer_id') != recognized[0]:
        company = record.get('customer_name') or (record.get('parsed') or {}).get('customer') or 'the packing list customer'
        return json_error(
            f'This packing list is for {company}. It cannot be saved on {visible.get("company") or "another customer"}.',
            400,
        )
    if len(recognized) != 1:
        customer_id = clean_text(data.get('customer_id'), 80)
        if not customer_id:
            return json_error('Pick the customer first, then one of that customer\'s orders.', 400)
        if visible.get('customer_id') != customer_id:
            return json_error('That order belongs to a different customer.', 400)
    if str(visible.get('status') or '').lower() == 'delivered':
        return json_error('That order is already delivered.', 400)
    payload = _read_packing_file('inbox', record.get('stored'))
    parsed = record.get('parsed') or {}
    if packing.allocate_packing_lines(parsed, load_orders()) is not None:
        placed = _place_split_packing(
            parsed, record.get('filename') or '', record.get('stored') or '', user,
            payload=payload, home_override=order_id,
        )
        if not placed or not any(row.get('saved') for row in placed):
            review = next((row.get('review') for row in (placed or []) if row.get('review')), None)
            return json_error((review or {}).get('message') or 'That packing list could not be saved.', 400)
        _save_packing_inbox([row for row in inbox if row.get('id') != inbox_id])
        _drop_stale_packing_inbox(record.get('filename') or '', parsed.get('number') or record.get('number') or '')
        saved = next(row for row in load_orders() if row.get('id') == order_id)
        progress = packing.packing_progress(saved)
        current = next((row for row in reversed(saved.get('packing_lists') or []) if row.get('current', True)), {})
        return jsonify({
            'order_id': saved.get('id'),
            'pack_status': progress['status'],
            'pack_status_label': progress['status_label'],
            'totals': progress['totals'],
            'unmatched': current.get('unmatched') or [],
        })
    stored = _write_packing_file(order_id, record.get('filename'), payload) if payload else ''

    def mutator(current):
        updated, _progress, _unmatched = _attach_packing_list(
            current, parsed, user, record.get('filename') or '', stored,
        )
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error:
        return json_error(error, 400)
    _save_packing_inbox([row for row in inbox if row.get('id') != inbox_id])
    _drop_stale_packing_inbox(record.get('filename') or '', (record.get('parsed') or {}).get('number') or record.get('number') or '')
    import packing
    progress = packing.packing_progress(saved)
    return jsonify({
        'order_id': saved.get('id'),
        'pack_status': progress['status'],
        'pack_status_label': progress['status_label'],
        'totals': progress['totals'],
        'unmatched': (saved.get('packing_lists') or [])[-1].get('unmatched') or [],
    })


@app.route('/api/orders/<int:order_id>/packing-lists/<int:list_id>/reassign', methods=['POST'])
@module_required('orders')
def reassign_legacy_packing(order_id, list_id):
    """Move one packing list from a legacy job onto a real ERP order."""
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to change packing lists.', 403)
    data = json_body() or {}
    try:
        target_id = int(data.get('order_id'))
    except (TypeError, ValueError):
        return json_error('Choose the ERP order.', 400)
    legacy = next((row for row in load_orders() if row.get('id') == order_id), None)
    target = next((row for row in load_orders() if row.get('id') == target_id), None)
    if not legacy or not target:
        return json_error('Not found', 404)
    if not legacy.get('legacy'):
        return json_error('Only a packing list on a legacy job can be moved to an ERP order.', 400)
    if target.get('legacy'):
        return json_error('Choose an ERP order, not another legacy job.', 400)
    if target.get('customer_id') != legacy.get('customer_id'):
        return json_error('That order belongs to a different customer.', 400)
    if legacy.get('shipments'):
        return json_error('Shipments are already recorded on this legacy job. The packing list stays with it.', 400)
    entry = next((row for row in legacy.get('packing_lists') or [] if row.get('id') == list_id and row.get('current', True)), None)
    if not entry:
        return json_error('Not found', 404)
    payload = _read_packing_file(order_id, entry.get('stored'))
    stored = _write_packing_file(target_id, entry.get('filename') or '', payload) if payload else ''
    parsed = {
        'number': entry.get('number') or '',
        'date': entry.get('date') or '',
        'job': legacy.get('project') or '',
        'customer': entry.get('customer') or legacy.get('company') or '',
        'project': entry.get('project') or legacy.get('project') or '',
        'po': entry.get('po') or '',
        'rack': entry.get('rack') or '',
        'rack_name': entry.get('rack_name') or '',
        'rows': [{
            'serial': line.get('serial'),
            'qty': line.get('qty'),
            'floor': line.get('floor') or '',
            'description': line.get('description') or '',
            'width_in': line.get('width_in'),
            'height_in': line.get('height_in'),
            'width_mm': line.get('width_mm'),
            'height_mm': line.get('height_mm'),
        } for line in entry.get('lines') or []],
    }

    def add_to_target(current):
        updated, _progress, _unmatched = _attach_packing_list(
            current, parsed, user, entry.get('filename') or '', stored,
        )
        return updated, None

    saved, error = update_order(target_id, add_to_target)
    if error:
        return json_error(error, 400)

    def take_off_legacy(current):
        updated = dict(current)
        updated['packing_lists'] = [
            row for row in current.get('packing_lists') or [] if row.get('id') != list_id
        ]
        import packing
        progress = packing.packing_progress(updated)
        updated['pack_status'] = progress['status']
        import packed_reminders
        packed_reminders.apply_pack_status(updated, progress['status'])
        return updated, None

    left, error = update_order(order_id, take_off_legacy)
    if error:
        return json_error(error, 400)
    import racks as rack_book
    if not left.get('shipments') and not any(row.get('current', True) for row in left.get('packing_lists') or []):
        rack_book.release_order_packing(order_id, user)
        save_orders([row for row in load_orders() if row.get('id') != order_id])
        left = None
    else:
        rack_book.sync_order_racks(left, user)
    return jsonify({
        'order_id': saved.get('id'),
        'legacy_id': None if left is None else left.get('id'),
        'legacy_removed': left is None,
    })


@app.route('/api/orders/<int:order_id>/packing-lists/<int:list_id>/file', methods=['GET'])
@module_required('orders')
def download_order_packing_list(order_id, list_id):
    user = current_user()
    order = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    entry = next((row for row in (order or {}).get('packing_lists') or [] if row.get('id') == list_id), None)
    path = os.path.join(data_dir(), 'packing_files', str(order_id), os.path.basename((entry or {}).get('stored') or ''))
    if not order or not entry or not entry.get('stored') or not os.path.isfile(path):
        return json_error('Not found', 404)
    return send_file(path, as_attachment=True, download_name=entry.get('filename') or 'packing-list')


@app.route('/api/orders/<int:order_id>/packing-lists/<int:list_id>/assign-line', methods=['POST'])
@module_required('orders')
def assign_packing_line(order_id, list_id):
    """Put one legacy or ambiguous line on an ERP order line the admin picks."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can assign a packing line.', 403)
    data = json_body() or {}
    kind = str(data.get('kind') or 'legacy')
    if kind not in {'legacy', 'ambiguous'}:
        return json_error('Choose a legacy line or a line that needs review.', 400)
    try:
        index = int(data.get('index'))
        target_id = int(data.get('order_id'))
        serial = int(data.get('serial'))
    except (TypeError, ValueError):
        return json_error('Choose the order and the serial.', 400)
    orders = load_orders()
    source = next((row for row in orders if row.get('id') == order_id), None)
    target = next((row for row in orders if row.get('id') == target_id), None)
    if not source or not target:
        return json_error('Not found', 404)
    if target.get('legacy') or str(target.get('status') or '').lower() in {'voided', 'delivered'}:
        return json_error('Choose an open ERP order.', 400)
    if source.get('customer_id') != target.get('customer_id'):
        return json_error('That order belongs to a different customer.', 400)
    entry = next((row for row in (source.get('packing_lists') or []) if row.get('id') == list_id and row.get('current', True)), None)
    if not entry:
        return json_error('Not found', 404)
    import packing
    catalog = {row['serial']: row for row in packing.serial_catalog(target)}
    if serial not in catalog:
        return json_error('That serial is not on the chosen order.', 400)
    bucket_name = 'legacy_lines' if kind == 'legacy' else 'ambiguous_lines'
    bucket = list(entry.get(bucket_name) or [])
    if index < 0 or index >= len(bucket):
        return json_error('That line is no longer on this packing list.', 400)
    line = bucket.pop(index)
    entry[bucket_name] = bucket
    if kind == 'ambiguous':
        entry['unmatched'] = [
            row for row in (entry.get('unmatched') or [])
            if str(row.get('serial')) != str(line.get('serial'))
        ]
    assignments = list(entry.get('line_assignments') or [])
    assignments.append({
        'packing_serial': line.get('serial'),
        'order_id': target_id,
        'serial': serial,
        'qty': line.get('qty') or 0,
        'floor': line.get('floor') or '',
        'description': line.get('description') or '',
    })
    entry['line_assignments'] = assignments
    placed = {
        'serial': serial,
        'qty': line.get('qty') or 0,
        'floor': line.get('floor') or '',
        'description': line.get('description') or '',
        'width_mm': line.get('width_mm'),
        'height_mm': line.get('height_mm'),
        'packing_serial': line.get('serial'),
        'assigned': True,
        'rack': line.get('rack') or entry.get('rack') or '',
    }
    if target_id == order_id:
        entry.setdefault('lines', []).append(placed)
    else:
        lists = list(target.get('packing_lists') or [])
        number = str(entry.get('number') or '')
        host = next((row for row in lists if row.get('current', True) and str(row.get('number') or '') == number), None)
        if host is None:
            next_id = max([int(row.get('id') or 0) for row in lists] or [0]) + 1
            host = {
                'id': next_id,
                'key': packing.list_key({'number': number, 'rack': entry.get('rack')}),
                'current': True,
                'number': number,
                'rack': entry.get('rack') or '',
                'rack_name': entry.get('rack_name') or '',
                'racks': list(entry.get('racks') or []),
                'date': entry.get('date') or '',
                'customer': entry.get('customer') or '',
                'project': entry.get('project') or '',
                'filename': entry.get('filename') or '',
                'stored': entry.get('stored') or '',
                'uploaded_at': entry.get('uploaded_at') or '',
                'uploaded_by': user.get('email') or '',
                'lines': [],
                'unmatched': [],
                'legacy_lines': [],
                'ambiguous_lines': [],
                'receipt_home': False,
            }
            lists.append(host)
            target['packing_lists'] = lists
        host.setdefault('lines', []).append(placed)
    for row in (source, target):
        progress = packing.packing_progress(row)
        row['pack_status'] = progress['status']
        _sync_made_from_packing(row, user)
    save_orders(orders)
    import racks as rack_book
    rack_book.sync_order_racks(source, user)
    if target_id != order_id:
        rack_book.sync_order_racks(target, user)
    fresh = next(row for row in load_orders() if row.get('id') == order_id)
    return jsonify(order_for_viewer(fresh, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/packing-lists/<int:list_id>', methods=['DELETE'])
@module_required('orders')
def remove_packing_list(order_id, list_id):
    """Take one packing-list version off an order and recalculate packed quantity."""
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to change packing lists.', 403)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    entry = next((row for row in visible.get('packing_lists') or [] if row.get('id') == list_id), None)
    if not entry:
        return json_error('Not found', 404)
    if visible.get('shipments'):
        return json_error(
            'This packing list cannot be removed because the order already has a shipment. '
            'Remove the shipment first.',
            400,
        )
    if any(
        row.get('order_id') == order_id and row.get('kind') == 'intercompany' and not row.get('voided')
        for row in load_invoices()
    ):
        return json_error(
            'This packing list cannot be removed because the order already has an intercompany invoice.',
            400,
        )

    def mutator(order):
        updated = dict(order)
        label = entry.get('number') or entry.get('rack') or entry.get('filename') or 'Packing list'
        updated['packing_lists'] = [row for row in order.get('packing_lists') or [] if row.get('id') != list_id]
        import packing
        progress = packing.packing_progress(updated)
        updated['pack_status'] = progress['status']
        import packed_reminders
        packed_reminders.apply_pack_status(updated, progress['status'])
        _stamp_log(updated, user, [{
            'field': 'packing list',
            'action': 'removed',
            'old': label,
            'new': 'Removed. Packed quantity was recalculated.',
        }, {
            'field': 'pack status',
            'old': _packing_status_label(order.get('pack_status')),
            'new': progress['status_label'] or 'Not packed',
        }])
        _sync_made_from_packing(updated, user)
        return updated, None

    saved, error = update_order(order_id, mutator)
    if not error:
        import racks as rack_book
        rack_book.sync_order_racks(saved, user)
    if error:
        return json_error(error, 400)
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/packing-lists.pdf', methods=['GET'])
@module_required('orders')
def download_order_packing_lists_pdf(order_id):
    user = current_user()
    order = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not order:
        return json_error('Not found', 404)
    payload = shipments.packing_lists_pdf_bytes(order)
    return send_file(BytesIO(payload), mimetype='application/pdf', as_attachment=True, download_name=f'order-{order_id}-packing-list.pdf')


@app.route('/api/orders/<int:order_id>/backorder.pdf', methods=['GET'])
@module_required('orders')
def download_order_backorder_pdf(order_id):
    user = current_user()
    order = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not order:
        return json_error('Not found', 404)
    payload = shipments.backorder_list_pdf_bytes(order)
    return send_file(BytesIO(payload), mimetype='application/pdf', as_attachment=True, download_name=f'order-{order_id}-backorder.pdf')


@app.route('/api/orders/<int:order_id>/shipments/preview', methods=['POST'])
@module_required('orders')
def preview_packing_list(order_id):
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to record a shipment.', 403)
    order = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not order:
        return json_error('Not found', 404)
    upload = request.files.get('packing_list')
    if not upload or not upload.filename:
        return json_error('Choose a packing-list PDF.', 400)
    payload = upload.read(25 * 1024 * 1024 + 1)
    if len(payload) > 25 * 1024 * 1024:
        return json_error('The packing list is larger than 25 MB.', 400)
    if not payload.startswith(b'%PDF'):
        return json_error('The packing list must be a PDF.', 400)
    import packing
    try:
        parsed = packing.parse_packing_pdf(payload)
    except Exception:
        return json_error('The packing list could not be read.', 400)
    if not parsed.get('rows'):
        return json_error('No glass rows were found in that packing list.', 400)
    return jsonify(packing.match_packing(order, parsed))


@app.route('/api/orders/<int:order_id>/shipments', methods=['POST'])
@module_required('orders')
def create_shipment(order_id):
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to record a shipment.', 403)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    packing_name, packing_bytes = '', b''
    if request.files or (request.content_type or '').startswith('multipart/'):
        data = request.form.to_dict(flat=True)
        try:
            data['lines'] = json.loads(data.get('lines') or '[]')
        except (TypeError, ValueError):
            return json_error('Shipment lines could not be read.', 400)
        upload = request.files.get('packing_list')
        if upload and upload.filename:
            packing_name = upload.filename
            packing_bytes = upload.read(25 * 1024 * 1024 + 1)
            if len(packing_bytes) > 25 * 1024 * 1024:
                return json_error('The packing list is larger than 25 MB.', 400)
    else:
        data = json_body()
        if data is None:
            return json_error('Expected a JSON object', 400)

    def mutator(order):
        updated = dict(order)
        updated['shipments'] = list(order.get('shipments') or [])
        recorded, error = _record_shipment(updated, user, data, packing_name, packing_bytes)
        if error:
            return None, error
        _stamp_log(recorded, user, [{
            'field': 'shipment',
            'action': 'added',
            'new': data.get('number'),
        }])
        return recorded, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/ship-packed', methods=['POST'])
@module_required('orders')
def ship_packed_pieces(order_id):
    """Ship every packed piece that has not gone out yet. The customer invoice is not created."""
    user = current_user()
    if not staff_can_order(user):
        return json_error('You do not have permission to record a shipment.', 403)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    if order_status(visible) == 'voided':
        return json_error('This order is voided and cannot be changed.', 400)
    data = json_body() or {}
    shipped_on = clean_text(data.get('date'), 10)
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', shipped_on or ''):
        return json_error('Enter the shipping date.', 400)
    available = shipments.packed_quantities_to_ship(visible)
    if not available:
        return json_error('Nothing packed is left to ship.', 400)
    quantities = dict(available)
    if isinstance(data.get('lines'), list):
        serial_by_index = {row['index']: row['serial'] for row in shipments.glass_rows(visible)}
        chosen = {}
        for line in data.get('lines') or []:
            if not isinstance(line, dict):
                return json_error('Enter a quantity for each serial.', 400)
            try:
                index = int(line.get('index'))
                qty = int(line.get('qty') or 0)
            except (TypeError, ValueError):
                return json_error('Enter a quantity for each serial.', 400)
            if qty <= 0:
                continue
            allowed = available.get(index, 0)
            if qty > allowed:
                return json_error(
                    f'Only {allowed} packed pieces of serial {serial_by_index.get(index)} are left to ship.',
                    400,
                )
            chosen[index] = qty
        quantities = chosen
    if not quantities:
        return json_error('Nothing packed is left to ship.', 400)
    number = clean_text(data.get('number'), 40) or f"SHIP-{order_id}-{len(visible.get('shipments') or []) + 1}"
    racks = clean_text(data.get('rack'), 80)
    if not racks:
        racks = _racks_for_quantities(visible, quantities)
    payload = {
        'number': number,
        'date': shipped_on,
        'rack': racks,
        'truck_plate': data.get('truck_plate') or '',
        'notes': data.get('notes') or '',
        'weight': data.get('weight') or '',
        'lines': [{'index': index, 'qty': qty} for index, qty in quantities.items()],
    }

    def mutator(order):
        updated = dict(order)
        updated['shipments'] = list(order.get('shipments') or [])
        recorded, error = _record_shipment(updated, user, payload)
        if error:
            return None, error
        _stamp_log(recorded, user, [{
            'field': 'shipment',
            'action': 'added',
            'new': f'{number} · packed pieces only',
        }])
        return recorded, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


def _issue_packed_customer_invoice(order, user, quantities=None):
    """Customer invoice for packed pieces that are not on a customer invoice yet."""
    if _marked_in_quickbooks(order):
        return None, None
    if quantities is None:
        quantities = _unbilled_packed(order, 'customer')
    if not quantities:
        return None, None
    items, _pcs, _sqf = shipments.shipment_lines(order, quantities)
    import packing
    progress = packing.packing_progress(order)
    billed = _invoiced_qty_by_serial(order, 'customer')
    finishing = all(
        int(billed.get(row['serial'], 0)) + int(quantities.get(row['index'], 0)) >= int(row['ordered'])
        for row in progress['serials']
    )
    full_value = shipments.shipment_progress(order)['ordered_value'] or money(order.get('total'))
    portion = round(sum(
        money(row.get('total')) for row in items
        if row.get('kind') not in {'irregular_surcharge', 'dwg_creation'}
    ), 2)
    charges = (order.get('extra_charges') or []) if finishing else []
    summary, error = price_summary(items, _scaled_discount(order, portion, full_value), charges)
    if error:
        return None, error
    from billing import apply_additional_discount
    summary = apply_additional_discount(summary, order.get('additional_discount_percent'))
    customer = _order_customer(order)
    import customer_accounts
    issuer = customer_accounts.entity_for_order(customer, order)
    _selling, account_error = customer_accounts.require_account(customer, issuer, order.get('currency'))
    if account_error:
        return None, account_error
    shipment = {
        'number': '', 'id': None, 'date': '', 'rack': '', 'truck_plate': '',
        'notes': '', 'source': 'packed',
    }
    document = _invoice_for_items(order, user, customer, items, summary, issuer, 'customer', shipment)
    stored = append_invoice(document)
    _apply_prepayments_to_invoice(order.get('id'), stored['id'], user)
    fresh = _finish_invoice(stored, user)
    order['customer_invoice_deferred'] = False
    if not order.get('customer_invoice_id'):
        order['customer_invoice_id'] = fresh['id']
        order['customer_invoice_number'] = fresh['number']
    if not order.get('invoice_id'):
        order['invoice_id'] = fresh['id']
        order['invoice_number'] = fresh['number']
    _qbo('push_document_id', fresh['id'])
    return fresh['number'], None


def _issue_packed_intercompany(order, user):
    """Ora Glass Inc bills Ora Glass (Canada) Inc for packed pieces not yet on an intercompany invoice."""
    if _marked_in_quickbooks(order):
        return None, None
    if (order or {}).get('combined_intercompany_invoice_id'):
        return None, None
    quantities = _unbilled_packed(order, 'intercompany')
    if not quantities:
        return None, None
    items, _pcs, _sqf = shipments.shipment_lines(order, quantities)
    shipment = {
        'id': None,
        'number': '',
        'date': datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat(),
        'rack': '',
        'truck_plate': '',
        'notes': '',
        'source': 'packed',
        'items': items,
        'lines': [
            {'serial': item.get('serial'), 'qty': item.get('pcs'), 'index': item.get('source_index')}
            for item in items if item.get('serial') not in (None, '')
        ],
        'invoiced': False,
    }
    return _issue_shipment_invoice(order, shipment, user, False)


def _native_erp_invoices(order):
    """Invoices the ERP created for this order. Synced QuickBooks invoices are not included."""
    found = []
    for invoice in load_invoices():
        if not isinstance(invoice, dict) or invoice.get('voided'):
            continue
        if invoice.get('order_id') != (order or {}).get('id'):
            continue
        if invoice.get('doc_type') == 'credit_note':
            continue
        if invoice.get('source') == 'quickbooks' or invoice.get('qbo_origin'):
            continue
        found.append(invoice)
    return found


def _link_synced_invoices_for_customer(customer_id):
    import qb_links
    for invoice in load_invoices():
        if invoice.get('customer_id') != customer_id:
            continue
        qb_links.attach_synced_invoice(invoice)


def _parsed_from_packing_entry(order, entry):
    rows = entry.get('source_rows')
    if not isinstance(rows, list) or not rows:
        rows = []
        for line in (entry.get('lines') or []) + (entry.get('legacy_lines') or []) + (entry.get('ambiguous_lines') or []):
            if not isinstance(line, dict):
                continue
            rows.append({
                'serial': line.get('serial'),
                'qty': line.get('qty'),
                'floor': line.get('floor') or '',
                'description': line.get('description') or '',
                'width_in': line.get('width_in'),
                'height_in': line.get('height_in'),
                'width_mm': line.get('width_mm'),
                'height_mm': line.get('height_mm'),
                'rack': line.get('rack') or '',
            })
    return {
        'number': entry.get('number') or '',
        'date': entry.get('date') or '',
        'job': order.get('project') or '',
        'customer': entry.get('customer') or order.get('company') or '',
        'project': entry.get('project') or order.get('project') or '',
        'po': entry.get('po') or '',
        'rack': entry.get('rack') or '',
        'rack_name': entry.get('rack_name') or '',
        'racks': list(entry.get('racks') or []),
        'weight': entry.get('weight'),
        'weight_unit': entry.get('weight_unit') or '',
        'total_pcs': entry.get('total_pcs'),
        'total_sqft': entry.get('total_sqft'),
        'rows': rows,
    }


def _copy_packing_file(source_id, entry, target_id):
    folder = os.path.join(data_dir(), 'packing_files', str(source_id))
    path = os.path.join(folder, os.path.basename(entry.get('stored') or ''))
    if not entry.get('stored') or not os.path.isfile(path):
        return ''
    with open(path, 'rb') as handle:
        payload = handle.read()
    return _write_packing_file(target_id, entry.get('filename') or entry.get('number') or 'packing-list', payload)


def _duplicate_move_summary(order):
    import packing
    import qb_links
    lists = []
    racks = []
    for entry in order.get('packing_lists') or []:
        if not isinstance(entry, dict) or not entry.get('current', True):
            continue
        number = str(entry.get('number') or '').strip()
        if number and number not in lists:
            lists.append(number)
        for rack in list(entry.get('racks') or []) + [entry.get('rack')]:
            label = str(rack or '').strip()
            if label and label not in racks:
                racks.append(label)
    progress = packing.packing_progress(order)
    manual = order.get('qb_manual') if isinstance(order.get('qb_manual'), dict) else {}
    return {
        'packing_lists': lists,
        'packed_qty': (progress.get('totals') or {}).get('packed') or 0,
        'racks': racks,
        'qb_invoiced': bool(manual.get('at')),
        'qb_numbers': qb_links.typed_numbers(order) if manual.get('at') else [],
    }


def _order_match_row(legacy, real):
    import job_names
    row = {
        'kind': 'order',
        'legacy_id': legacy.get('id'),
        'legacy_project': legacy.get('project') or '',
        'legacy_status': legacy.get('status') or '',
        'order_id': real.get('id'),
        'project': real.get('project') or '',
        'order_status': real.get('status') or '',
        'company': real.get('company') or legacy.get('company') or '',
        'customer_id': legacy.get('customer_id') or '',
        'reason': job_names.describe(legacy.get('project')),
    }
    row.update(_duplicate_move_summary(legacy))
    return row


def duplicate_order_rows():
    """Legacy placeholders beside the real order. Exact names can be merged.

    An extra or different word is only a possible match. A remembered
    Different order answer is left out. Nothing is merged here.
    """
    import job_names
    pairs = []
    ambiguous = []
    possible = []
    leftovers = []
    orders = [row for row in load_orders() if isinstance(row, dict)]
    reals_by_token = {}
    reals_by_customer = {}
    for real in orders:
        if real.get('legacy') or str(real.get('status') or '').lower() == 'voided':
            continue
        customer_id = real.get('customer_id')
        reals_by_customer.setdefault(customer_id, []).append(real)
        identity = job_names.identity(real.get('project'))
        tokens = list(identity['codes']) + list(identity['names'])
        for token in tokens or ['']:
            reals_by_token.setdefault((customer_id, token), []).append(real)
    for legacy in orders:
        if not legacy.get('legacy') or str(legacy.get('status') or '').lower() == 'voided':
            continue
        if legacy.get('qb_sync_legacy'):
            continue
        if legacy.get('packing_leftover'):
            sources = []
            for value in legacy.get('leftover_of') or []:
                try:
                    number = int(value)
                except (TypeError, ValueError):
                    continue
                if number not in sources:
                    sources.append(number)
            label = ', '.join(str(number) for number in sources) or 'the real order'
            leftovers.append({
                'legacy_id': legacy.get('id'),
                'legacy_project': legacy.get('project') or '',
                'order_id': sources[0] if sources else None,
                'order_ids': sources,
                'company': legacy.get('company') or '',
                'customer_id': legacy.get('customer_id') or '',
                'reason': (
                    f'Leftover glass from packing lists on order {label}. '
                    'Not a duplicate. Nothing is merged.'
                ),
            })
            continue
        exact = []
        maybe = []
        customer_id = legacy.get('customer_id')
        identity = job_names.identity(legacy.get('project'))
        tokens = list(identity['codes']) + list(identity['names'])
        candidates = []
        seen_ids = set()
        selective = False
        for token in tokens:
            bucket = reals_by_token.get((customer_id, token), ())
            if len(bucket) > 12:
                continue
            selective = True
            for real in bucket:
                if real.get('id') in seen_ids:
                    continue
                seen_ids.add(real.get('id'))
                candidates.append(real)
        if not selective:
            candidates = reals_by_customer.get(customer_id, [])
        for real in candidates:
            level = job_names.relation(customer_id, legacy.get('project'), real.get('project'))
            if level == 'exact':
                exact.append(real)
            elif level == 'possible':
                maybe.append(real)
        if len(exact) == 1:
            pairs.append(_order_match_row(legacy, exact[0]))
        elif len(exact) > 1:
            ambiguous.append({
                'legacy_id': legacy.get('id'),
                'legacy_project': legacy.get('project') or '',
                'legacy_status': legacy.get('status') or '',
                'company': legacy.get('company') or '',
                'reason': 'This job matches more than one order. Nothing is merged until someone chooses.',
                'matches': [
                    {'order_id': item.get('id'), 'project': item.get('project') or '', 'status': item.get('status') or ''}
                    for item in exact
                ],
            })
        for real in maybe:
            row = _order_match_row(legacy, real)
            row['reason'] = 'Possible match, confirm?'
            possible.append(row)
    pairs.sort(key=lambda row: row.get('legacy_id') or 0)
    ambiguous.sort(key=lambda row: row.get('legacy_id') or 0)
    possible.sort(key=lambda row: (row.get('legacy_id') or 0, row.get('order_id') or 0))
    leftovers.sort(key=lambda row: row.get('legacy_id') or 0)
    possible.extend(_quickbooks_possible_rows())
    return pairs, ambiguous, possible, leftovers


def _quickbooks_possible_rows():
    """QuickBooks lines that share a job code but not every name word. Nothing is linked."""
    import qb_links
    rows = []
    seen = set()
    for invoice in load_invoices():
        for item in qb_links.possible_line_rows(invoice):
            marker = (item.get('invoice_id'), item.get('order_id'), item.get('description'))
            if marker in seen:
                continue
            seen.add(marker)
            rows.append({
                'kind': 'quickbooks',
                'order_id': item.get('order_id'),
                'project': item.get('project') or '',
                'customer_id': item.get('customer_id') or '',
                'invoice_id': item.get('invoice_id'),
                'invoice_number': item.get('invoice_number') or '',
                'description': item.get('description') or '',
                'amount': item.get('amount'),
                'reason': 'Possible match, confirm?',
            })
    return rows


def merge_legacy_into(legacy_id, target_id, user):
    """Move a confirmed placeholder onto the real order, then void the placeholder.

    QuickBooks is not called. Packed and back-order quantities are read again
    from the lists that moved.
    """
    orders = load_orders()
    legacy = next((row for row in orders if row.get('id') == legacy_id), None)
    target = next((row for row in orders if row.get('id') == target_id), None)
    if not legacy or not target:
        return None, 'Not found'
    if not legacy.get('legacy'):
        return None, 'Only a legacy placeholder can be merged.'
    if legacy.get('packing_leftover'):
        return None, 'This order is leftover glass from a packing list. It is not a duplicate and was not merged.'
    if legacy.get('qb_sync_legacy'):
        return None, 'This order was created by QuickBooks sync for one invoice line. It is not a duplicate and was not merged.'
    if target.get('legacy'):
        return None, 'Choose the real order, not another placeholder.'
    if legacy.get('customer_id') != target.get('customer_id'):
        return None, 'That order belongs to a different customer.'
    if str(legacy.get('status') or '').lower() == 'voided':
        return None, 'That placeholder is already voided.'
    import job_names
    level = job_names.compare(legacy.get('project'), target.get('project'))
    if level not in {'exact', 'possible'}:
        return None, 'Those orders are not the same job.'
    if job_names.relation(legacy.get('customer_id'), legacy.get('project'), target.get('project')) == '':
        return None, 'These were marked as different orders.'
    if level == 'exact':
        reals = _real_orders_for_job(legacy.get('customer_id'), legacy.get('project'))
        if len(reals) != 1 or reals[0].get('id') != target_id:
            return None, 'This job matches more than one order. Nothing was merged.'
    lists = [row for row in (legacy.get('packing_lists') or []) if isinstance(row, dict) and row.get('current', True)]

    def add(current):
        for entry in lists:
            stored = _copy_packing_file(legacy_id, entry, target_id)
            parsed = _parsed_from_packing_entry(legacy, entry)
            _attach_packing_list(current, parsed, user, entry.get('filename') or '', stored)
        shipments = list(current.get('shipments') or [])
        next_id = max([int(row.get('id') or 0) for row in shipments] or [0]) + 1
        for shipment in legacy.get('shipments') or []:
            if not isinstance(shipment, dict):
                continue
            row = dict(shipment)
            row['id'] = next_id
            next_id += 1
            shipments.append(row)
        current['shipments'] = shipments
        manual = legacy.get('qb_manual') if isinstance(legacy.get('qb_manual'), dict) else None
        marked = isinstance(current.get('qb_manual'), dict) and current['qb_manual'].get('at')
        if manual and manual.get('at') and not marked:
            current['qb_manual'] = dict(manual)
        numbers = ', '.join(
            str(entry.get('number') or entry.get('rack') or '')
            for entry in lists if entry.get('number') or entry.get('rack')
        )
        _stamp_log(current, user, [{
            'field': 'order',
            'new': (
                f'Merged legacy order {legacy_id} ({legacy.get("project") or ""}) into this order. '
                f'Moved packing lists {numbers or "none"}, packed pieces, rack contents, and the QuickBooks link. '
                'The placeholder was voided. Nothing was written to QuickBooks.'
            ),
        }])
        return current, None

    saved, error = update_order(target_id, add)
    if error:
        return None, error
    import qb_links
    qb_links.reassign_links(legacy_id, target_id)

    def void_legacy(current):
        updated = dict(current)
        updated['status'] = 'voided'
        updated['void_reason'] = f'Merged into order {target_id}.'
        updated['voided_by'] = user.get('email') or ''
        updated['voided_at'] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        updated['packing_lists'] = []
        updated['shipments'] = []
        updated['qb_manual'] = None
        updated['pack_status'] = ''
        _stamp_log(updated, user, [{
            'field': 'status',
            'old': current.get('status') or '',
            'new': f'Voided. Merged into order {target_id}.',
        }])
        return updated, None

    update_order(legacy_id, void_legacy)
    import racks as rack_book
    left = next((row for row in load_orders() if row.get('id') == legacy_id), None)
    fresh = next((row for row in load_orders() if row.get('id') == target_id), saved)
    if left:
        rack_book.sync_order_racks(left, user)
    if fresh:
        rack_book.sync_order_racks(fresh, user)
    return fresh, None


@app.route('/api/orders/duplicates', methods=['GET'])
@module_required('orders')
def list_duplicate_orders():
    """Preview legacy placeholders that repeat a real order. Nothing is merged."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can review duplicate orders.', 403)
    from storage import read_cache
    import qb_links
    with read_cache(), qb_links.open_books():
        pairs, ambiguous, possible, leftovers = duplicate_order_rows()
        confirmations = qb_links.replacement_prompts()
        invoice_choices = qb_links.invoice_choice_prompts()
    return jsonify({
        'pairs': pairs,
        'ambiguous': ambiguous,
        'possible': possible,
        'leftovers': leftovers,
        'confirmations': confirmations,
        'invoice_choices': invoice_choices,
    })


@app.route('/api/orders/replacement-link', methods=['POST'])
@module_required('orders')
def link_replacement_order():
    """Link one chosen newer order to a QuickBooks line. Does not call QuickBooks."""
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to link a QuickBooks invoice.', 403)
    data = json_body() or {}
    if not data.get('confirm'):
        return json_error('Confirm before linking this order.', 400)
    try:
        order_id = int(data.get('order_id'))
        invoice_id = int(data.get('invoice_id'))
    except (TypeError, ValueError):
        return json_error('Choose the order and the invoice.', 400)
    import qb_links
    invoice = next((row for row in load_invoices() if row.get('id') == invoice_id), None)
    order = next((row for row in load_orders() if row.get('id') == order_id), None)
    if not invoice or not order:
        return json_error('Not found', 404)
    prompts = [
        row for row in qb_links.replacement_prompts()
        if row.get('invoice_id') == invoice_id and any(item.get('order_id') == order_id for item in row.get('orders') or [])
    ]
    if not prompts:
        return json_error('That order is not one of the choices for this invoice.', 400)
    amount = round(sum(float(row.get('amount') or 0) for row in prompts), 2)
    reason = 'Matched the job name. Linked this newer order. The older invoiced order was left as it is.'
    qb_links.remember_link(order_id, invoice_id, user.get('email') or '', auto=True, amount=amount, reason=reason)

    def mark(current):
        if not qb_links.is_marked(current):
            qb_links._auto_mark(current, invoice, amount, reason)
        else:
            qb_links._note_link(current, qb_links._link_sentence(
                invoice.get('qbo_doc_number') or invoice.get('number') or '', amount, reason,
            ))
        return current, None

    saved, error = update_order(order_id, mark)
    if error:
        return json_error(error, 400)
    return jsonify(order_for_viewer(saved, user))


@app.route('/api/orders/invoice-choice', methods=['POST'])
@module_required('orders')
def choose_invoice_for_order():
    """Remember which QuickBooks invoice belongs to an order. Does not call QuickBooks."""
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to link a QuickBooks invoice.', 403)
    data = json_body() or {}
    if not data.get('confirm'):
        return json_error('Confirm before choosing this invoice.', 400)
    decision = data.get('decision')
    if decision not in {'use', 'skip'}:
        return json_error('Choose this invoice or say it is not this order.', 400)
    try:
        order_id = int(data.get('order_id'))
        invoice_id = int(data.get('invoice_id'))
    except (TypeError, ValueError):
        return json_error('Choose the order and the invoice.', 400)
    import qb_links
    prompts = [
        row for row in qb_links.invoice_choice_prompts()
        if row.get('order_id') == order_id and any(
            item.get('invoice_id') == invoice_id for item in row.get('invoices') or []
        )
    ]
    if not prompts:
        return json_error('That invoice is not one of the choices for this order.', 400)
    qb_links.remember_invoice_choice(order_id, invoice_id, decision, user)
    qb_links.recheck_all()
    return jsonify({'invoice_choices': qb_links.invoice_choice_prompts()})


@app.route('/api/orders/job-decisions', methods=['POST'])
@module_required('orders')
def decide_job_name():
    """Confirm that an extra word is the same job, or remember that it is not.

    Nothing is written to QuickBooks.
    """
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can confirm a job name.', 403)
    data = json_body() or {}
    if not data.get('confirm'):
        return json_error('Confirm before answering the job question.', 400)
    decision = str(data.get('decision') or '')
    if decision not in {'same', 'different'}:
        return json_error('Choose Same job or Different order.', 400)
    import job_names
    customer_id = clean_text(data.get('customer_id'), 80)
    left = str(data.get('left') or '')
    right = str(data.get('right') or '')
    legacy_id = data.get('legacy_id')
    order_id = data.get('order_id')
    orders = load_orders()
    if legacy_id not in (None, ''):
        legacy = next((row for row in orders if row.get('id') == int(legacy_id)), None)
        if legacy:
            left = left or legacy.get('project') or ''
            customer_id = customer_id or legacy.get('customer_id') or ''
    if order_id not in (None, ''):
        target = next((row for row in orders if row.get('id') == int(order_id)), None)
        if target:
            right = right or target.get('project') or ''
            customer_id = customer_id or target.get('customer_id') or ''
    if not customer_id or not left or not right:
        return json_error('Choose the two job names.', 400)
    job_names.remember_decision(customer_id, left, right, decision, user)
    if decision == 'different':
        _drop_possible_candidate(data.get('inbox_id'), order_id)
    elif legacy_id not in (None, '') and order_id not in (None, ''):
        saved, error = merge_legacy_into(int(legacy_id), int(order_id), user)
        if error:
            return json_error(error, 404 if error == 'Not found' else 400)
    elif data.get('inbox_id') not in (None, '') and order_id not in (None, ''):
        error = _assign_inbox_to_order(int(data.get('inbox_id')), int(order_id), user)
        if error:
            return json_error(error, 400)
    if decision == 'same':
        import qb_links
        qb_links.recheck_all()
    pairs, ambiguous, possible, leftovers = duplicate_order_rows()
    return jsonify({
        'decision': decision, 'pairs': pairs, 'ambiguous': ambiguous,
        'possible': possible, 'leftovers': leftovers,
    })


def _assign_inbox_to_order(inbox_id, order_id, user):
    inbox = _load_packing_inbox()
    record = next((row for row in inbox if row.get('id') == inbox_id), None)
    order = next((row for row in load_orders() if row.get('id') == order_id), None)
    if not record or not order:
        return 'Not found'
    saved, error = _attach_inbox_to_order(record, order, user)
    if error:
        return error
    _save_packing_inbox([row for row in inbox if row.get('id') != inbox_id])
    return None


def _drop_possible_candidate(inbox_id, order_id):
    if inbox_id in (None, '') or order_id in (None, ''):
        return
    try:
        inbox_id = int(inbox_id)
        order_id = int(order_id)
    except (TypeError, ValueError):
        return
    rows = _load_packing_inbox()
    for row in rows:
        if row.get('id') != inbox_id:
            continue
        row['candidates'] = [
            item for item in (row.get('candidates') or [])
            if item.get('id') != order_id
        ]
        if row.get('reason') == 'possible' and not row['candidates']:
            row['reason'] = 'no_match'
            row['message'] = 'No order matches this customer and project.'
    _save_packing_inbox(rows)


@app.route('/api/orders/duplicates/merge', methods=['POST'])
@module_required('orders')
def merge_duplicate_order():
    """Merge one confirmed placeholder into its real order. Does not call QuickBooks."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can merge duplicate orders.', 403)
    data = json_body() or {}
    if not data.get('confirm'):
        return json_error('Confirm before merging a duplicate order.', 400)
    try:
        legacy_id = int(data.get('legacy_id'))
        order_id = int(data.get('order_id'))
    except (TypeError, ValueError):
        return json_error('Choose the placeholder and the real order.', 400)
    saved, error = merge_legacy_into(legacy_id, order_id, user)
    if error:
        return json_error(error, 404 if error == 'Not found' else 400)
    pairs, ambiguous, possible, leftovers = duplicate_order_rows()
    return jsonify({
        'order_id': saved.get('id'),
        'legacy_id': legacy_id,
        'pairs': pairs,
        'ambiguous': ambiguous,
        'possible': possible,
        'leftovers': leftovers,
    })


@app.route('/api/orders/duplicates/merge-all', methods=['POST'])
@module_required('orders')
def merge_all_duplicate_orders():
    """Merge every unambiguous pair. Ambiguous jobs stay for someone to choose."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can merge duplicate orders.', 403)
    data = json_body() or {}
    if not data.get('confirm'):
        return json_error('Confirm before merging duplicate orders.', 400)
    merged = []
    for pair in duplicate_order_rows()[0]:
        saved, error = merge_legacy_into(pair['legacy_id'], pair['order_id'], user)
        if error:
            return json_error(error, 400)
        merged.append({'legacy_id': pair['legacy_id'], 'order_id': saved.get('id')})
    pairs, ambiguous, possible, leftovers = duplicate_order_rows()
    return jsonify({
        'merged': merged, 'pairs': pairs, 'ambiguous': ambiguous,
        'possible': possible, 'leftovers': leftovers,
    })


@app.route('/api/orders/quickbooks-links/recheck', methods=['POST'])
@module_required('orders')
def recheck_quickbooks_links():
    """Match stored QuickBooks invoices to orders. Does not call QuickBooks."""
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to check QuickBooks links.', 403)
    data = json_body() or {}
    if not data.get('confirm'):
        return json_error('Confirm before checking QuickBooks links.', 400)
    import qb_links
    return jsonify(qb_links.recheck_all())


@app.route('/api/orders/quickbooks-pending', methods=['GET'])
@module_required('orders')
def quickbooks_pending_orders():
    """Orders marked invoiced in QuickBooks that are not linked to a synced invoice yet."""
    user = current_user()
    import qb_links
    rows = []
    for order in qb_links.pending_orders(orders_visible_to(user, load_orders())):
        manual = order.get('qb_manual') or {}
        rows.append({
            'id': order.get('id'),
            'number': order.get('number') or str(order.get('id') or ''),
            'company': order.get('company') or '',
            'project': order.get('project') or '',
            'qb_numbers': qb_links.typed_numbers(order),
            'qb_marked_at_label': format_pacific(manual.get('at')),
            'qb_marked_by': manual.get('by') or '',
        })
    return jsonify(rows)


@app.route('/api/orders/<int:order_id>/quickbooks-invoice', methods=['POST'])
@module_required('orders')
def mark_invoiced_in_quickbooks(order_id):
    """Record that this order was invoiced in QuickBooks. Does not create an ERP or QBO invoice."""
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to mark an order invoiced.', 403)
    data = json_body() or {}
    if not data.get('confirm'):
        return json_error('Confirm before marking this order invoiced in QuickBooks.', 400)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    if order_status(visible) == 'voided':
        return json_error('This order is voided and cannot be invoiced.', 400)
    if not _customer_allows_manual_qb(visible):
        return json_error('This customer is invoiced in the ERP. Manual QuickBooks invoicing is off.', 400)
    if _marked_in_quickbooks(visible):
        return json_error('This order is already marked invoiced in QuickBooks.', 400)
    existing = _native_erp_invoices(visible)
    if existing and not data.get('acknowledge_existing'):
        return jsonify({
            'needs_acknowledgement': True,
            'error': 'This order already has an ERP invoice. Marking it does not change that invoice, and the ERP will not create another.',
            'invoices': [{'id': row.get('id'), 'number': row.get('number')} for row in existing],
        }), 409
    import qb_links
    numbers = qb_links.parse_numbers(data.get('number'))

    def mutator(order):
        if _marked_in_quickbooks(order):
            return None, 'This order is already marked invoiced in QuickBooks.'
        updated = dict(order)
        updated['qb_manual'] = {
            'at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            'by': user.get('email') or '',
            'numbers': numbers,
        }
        detail = ', '.join(numbers) if numbers else 'no number entered yet'
        _stamp_log(updated, user, [{
            'field': 'invoice',
            'action': 'kept',
            'new': f'Marked invoiced in QuickBooks ({detail}). No ERP invoice was created.',
        }])
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    _link_synced_invoices_for_customer(saved.get('customer_id'))
    fresh = next(row for row in load_orders() if row.get('id') == order_id)
    return jsonify(order_for_viewer(fresh, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/quickbooks-invoice', methods=['DELETE'])
@module_required('orders')
def unmark_invoiced_in_quickbooks(order_id):
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to change this order.', 403)
    data = json_body() or {}
    if not data.get('confirm'):
        return json_error('Confirm before undoing the QuickBooks invoice mark.', 400)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    if not _marked_in_quickbooks(visible):
        return json_error('This order is not marked invoiced in QuickBooks.', 400)
    import qb_links
    if qb_links.any_paid(order_id):
        return json_error('This order is linked to a paid QuickBooks invoice. It cannot be unmarked.', 400)

    def mutator(order):
        updated = dict(order)
        updated.pop('qb_manual', None)
        _stamp_log(updated, user, [{
            'field': 'invoice',
            'action': 'kept',
            'new': 'QuickBooks invoice mark removed. The order is not invoiced in the ERP.',
        }])
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error:
        return json_error(error if error != 'Not found' else 'Not found', 400 if error != 'Not found' else 404)
    qb_links.forget_order(order_id)
    fresh = next(row for row in load_orders() if row.get('id') == order_id)
    return jsonify(order_for_viewer(fresh, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/quickbooks-invoices', methods=['GET'])
@module_required('orders')
def quickbooks_invoice_choices(order_id):
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to link a QuickBooks invoice.', 403)
    order = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not order:
        return json_error('Not found', 404)
    import qb_links
    return jsonify(qb_links.choices_for_order(order))


@app.route('/api/orders/<int:order_id>/quickbooks-invoice/links', methods=['POST'])
@module_required('orders')
def link_quickbooks_invoice(order_id):
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to link a QuickBooks invoice.', 403)
    data = json_body() or {}
    if not data.get('confirm'):
        return json_error('Confirm before linking this QuickBooks invoice.', 400)
    order = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not order:
        return json_error('Not found', 404)
    if not _marked_in_quickbooks(order):
        return json_error('Mark the order invoiced in QuickBooks before linking an invoice.', 400)
    try:
        invoice_id = int(data.get('invoice_id'))
    except (TypeError, ValueError):
        return json_error('Choose a QuickBooks invoice.', 400)
    import qb_links
    allowed = {row.get('id') for row in qb_links.choices_for_order(order)}
    if invoice_id not in allowed:
        return json_error('That invoice is not a synced QuickBooks invoice for this customer.', 400)
    qb_links.remember_link(order_id, invoice_id, user.get('email') or '', auto=False)

    def mutator(current):
        number = next(
            (row.get('qbo_doc_number') or row.get('number') for row in load_invoices() if row.get('id') == invoice_id),
            invoice_id,
        )
        updated = dict(current)
        _stamp_log(updated, user, [{
            'field': 'invoice',
            'action': 'kept',
            'new': f'Linked QuickBooks invoice {number}.',
        }])
        return updated, None

    update_order(order_id, mutator)
    fresh = next(row for row in load_orders() if row.get('id') == order_id)
    return jsonify(order_for_viewer(fresh, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/customer-invoice', methods=['POST'])
@module_required('orders')
def invoice_completed_order(order_id):
    """Bill packed pieces. A back order does not hold up what is already packed."""
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to issue invoices.', 403)
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    if order_status(visible) == 'voided':
        return json_error('This order is voided and cannot be invoiced.', 400)
    if visible.get('remake') and not visible.get('charge_customer'):
        return json_error('This remake is not charged to the customer.', 400)
    if visible.get('legacy'):
        return json_error('Legacy jobs are not invoiced in the ERP. There is no quote price to bill.', 400)
    if _marked_in_quickbooks(visible):
        return json_error('This order is marked invoiced in QuickBooks. The ERP will not create an invoice for it.', 400)
    data = json_body() or {}

    def mutator(order):
        if order_status(order) == 'voided':
            return None, 'This order is voided and cannot be invoiced.'
        if order.get('remake') and not order.get('charge_customer'):
            return None, 'This remake is not charged to the customer.'
        if order.get('legacy'):
            return None, 'Legacy jobs are not invoiced in the ERP. There is no quote price to bill.'
        if not order.get('packing_lists'):
            state, _label = _customer_invoice_state(order)
            if state == 'invoiced':
                return None, 'This order already has a customer invoice.'
            if state != 'ready':
                return None, 'Upload a packing list before invoicing packed pieces.'
            updated = dict(order)
            number, error = _issue_final_customer_invoice(updated, user)
            if error:
                return None, error
            _stamp_log(updated, user, [{
                'field': 'customer invoice',
                'action': 'added',
                'new': number or updated.get('customer_invoice_number') or updated.get('invoice_number') or '',
            }])
            return updated, None
        updated = dict(order)
        changes = []
        if data.get('create_intercompany', True) and _needs_intercompany(updated):
            number, error = _issue_packed_intercompany(updated, user)
            if error:
                return None, error
            if number:
                changes.append({'field': 'intercompany invoice', 'action': 'added', 'new': number})
        if 'invoice_customer' not in data:
            if changes:
                _stamp_log(updated, user, changes)
            return updated, None
        if data.get('invoice_customer'):
            number, error = _issue_packed_customer_invoice(updated, user)
            if error:
                return None, error
            if number:
                changes.append({'field': 'customer invoice', 'action': 'added', 'new': number})
        else:
            updated['customer_invoice_deferred'] = True
            changes.append({'field': 'customer invoice', 'action': 'kept', 'new': 'Customer invoice pending'})
        if changes:
            _stamp_log(updated, user, changes)
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    if saved.get('customer_invoice_id'):
        _qbo('push_document_id', saved.get('customer_invoice_id'))
    elif saved.get('invoice_id'):
        _qbo('push_document_id', saved.get('invoice_id'))
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


@app.route('/api/orders/<int:order_id>/shipments/<int:shipment_id>/pdf', methods=['GET'])
@module_required('orders')
def download_shipment_pdf(order_id, shipment_id):
    user = current_user()
    order = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    shipment = next((row for row in (order or {}).get('shipments') or [] if row.get('id') == shipment_id), None)
    if not order or not shipment:
        return json_error('Not found', 404)
    payload = shipments.shipment_pdf_bytes(order, shipment)
    return send_file(
        BytesIO(payload), mimetype='application/pdf', as_attachment=True,
        download_name=f"{shipment.get('number') or 'shipment'}.pdf",
    )


@app.route('/api/orders/<int:order_id>/shipments/<int:shipment_id>/packing-list', methods=['GET'])
@module_required('orders')
def download_packing_list(order_id, shipment_id):
    user = current_user()
    if not staff_can_order(user):
        return json_error('Access denied', 403)
    order = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    shipment = next((row for row in (order or {}).get('shipments') or [] if row.get('id') == shipment_id), None)
    path = os.path.join(data_dir(), 'shipment_files', str(order_id), f'{shipment_id}.pdf')
    if not shipment or not shipment.get('packing_list') or not os.path.isfile(path):
        return json_error('Not found', 404)
    return send_file(path, mimetype='application/pdf', as_attachment=True, download_name=shipment.get('packing_list'))


@app.route('/api/orders/<int:order_id>/partial-invoicing', methods=['POST'])
@module_required('orders')
def set_partial_invoicing(order_id):
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an admin can turn on partial invoicing.', 403)
    data = json_body() or {}
    visible = next((row for row in orders_visible_to(user, load_orders()) if row.get('id') == order_id), None)
    if not visible:
        return json_error('Not found', 404)
    if _billing_mode(visible) not in {'us_full', 'us_partial'}:
        return json_error('Partial invoicing is only for US customers.', 400)
    if visible.get('shipments'):
        return json_error('Partial invoicing has to be chosen before the first shipment.', 400)

    def mutator(order):
        updated = dict(order)
        updated['partial_invoicing'] = bool(data.get('partial_invoicing'))
        return updated, None

    saved, error = update_order(order_id, mutator)
    if error:
        return json_error(error, 400)
    return jsonify(order_for_viewer(saved, user, with_coverage=True))


def _invoice_from_order(order, user):
    customer = load_customers().get(order.get('customer_id') or '') or {}
    days = payment_term_days(customer)
    invoice_day = datetime.now(ZoneInfo('America/Los_Angeles')).date()
    due = invoice_day + timedelta(days=days)
    summary, _error = price_summary(
        order.get('items') or [],
        order.get('discount') or {'type': 'percent', 'value': 0},
        order.get('extra_charges') or [],
    )
    from billing import apply_additional_discount
    summary = apply_additional_discount(summary or {
        'igu_subtotal': 0, 'igu_total': 0, 'total': 0, 'discount_amount': 0,
        'discount': {'type': 'percent', 'value': 0}, 'extra_charges': [], 'extras_total': 0,
    }, order.get('additional_discount_percent'))
    return {
        'order_id': order.get('id'),
        'quote_id': order.get('quote_id'),
        'customer_id': order.get('customer_id'),
        'company': order.get('company') or customer.get('name') or '',
        'project': order.get('project') or '',
        'currency': order.get('currency') or 'usd',
        'items': json.loads(json.dumps(order.get('items') or [])),
        'discount': summary.get('discount') or {'type': 'percent', 'value': 0},
        'discount_amount': summary.get('discount_amount', 0),
        'additional_discount_percent': summary.get('additional_discount_percent') or 0,
        'additional_discount_amount': summary.get('additional_discount_amount') or 0,
        'extra_charges': json.loads(json.dumps(summary.get('extra_charges') or [])),
        'igu_subtotal': summary.get('igu_subtotal', 0),
        'igu_total': summary.get('igu_total', 0),
        'extras_total': summary.get('extras_total', 0),
        'total': summary.get('total', money(order.get('total'))),
        'invoice_date': invoice_day.isoformat(),
        'due_date': due.isoformat(),
        'payment_terms': customer.get('payment_terms') or 'Net 30',
        'payment_terms_days': days,
        'status': 'unpaid',
        'balance': summary.get('total', money(order.get('total'))),
        'issuer': 'us',
        'kind': 'customer',
        'created_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'created_by': user.get('email') or '',
    }


def _finish_invoice(stored, user):
    payments = load_payments()
    fresh = next((row for row in load_invoices() if row.get('id') == stored.get('id')), stored)
    fresh['status'] = invoice_status(fresh, payments)
    fresh['balance'] = invoice_balance(fresh, payments)
    invoices = load_invoices()
    for index, row in enumerate(invoices):
        if row.get('id') == fresh['id']:
            invoices[index] = fresh
    save_invoices(invoices)
    return fresh


def _canada_books_customer():
    reconcile_duplicate_customers()
    customers = load_customers()
    for customer_id, customer in customers.items():
        if customer.get('books_entity') == 'ca':
            return customer_id
    customer_id = 'ora-glass-canada'
    if customer_id in customers:
        customer_id = new_customer_id('Ora Glass Canada', customers)
    customers[customer_id] = {
        'id': customer_id,
        'name': 'Ora Glass (Canada) Inc',
        'books_entity': 'ca',
        'domain': '',
        'address': '',
        'city': '',
        'state': '',
        'zip': '',
        'country': 'Canada',
        'phone': '',
        'email': '',
        'credit_approved': True,
        'payment_terms': 'Net 30',
        'credit_currency': 'usd',
        'tier': 'T1',
        'status': 'active',
    }
    save_customers(customers)
    return customer_id


def _issue_delivery_invoices(order, user):
    if _marked_in_quickbooks(order):
        return None, None
    import quickbooks
    import tax_numbers
    customer = load_customers().get(order.get('customer_id') or '') or {}
    base = _invoice_from_order(order, user)
    if not quickbooks.is_canadian(customer):
        stored = append_invoice(base)
        _apply_prepayments_to_invoice(order.get('id'), stored['id'], user)
        fresh = _finish_invoice(stored, user)
        order['invoice_id'] = fresh['id']
        order['invoice_number'] = fresh['number']
        return fresh['number'], None
    currency = str(base.get('currency') or 'usd').lower()
    invoice_day = date.fromisoformat(base['invoice_date'])
    if currency == 'cad':
        rate, fx_date = _erp_fx(invoice_day)
        usd_total = quickbooks.cad_to_usd(base.get('total'), rate)
    else:
        rate, fx_date = 1.0, invoice_day.isoformat()
        usd_total = money(base.get('total'))
    customer_invoice = dict(base)
    customer_invoice['issuer'] = 'ca'
    customer_invoice['kind'] = 'customer'
    _apply_canada_tax(customer_invoice, customer, order.get('ship_province'))
    stored_customer = append_invoice(customer_invoice)
    _apply_prepayments_to_invoice(order.get('id'), stored_customer['id'], user)
    fresh_customer = _finish_invoice(stored_customer, user)
    books_id = _canada_books_customer()
    if order.get('combined_intercompany_invoice_id'):
        return fresh_customer['number'], None
    intercompany = dict(base)
    intercompany.update({
        'issuer': 'us',
        'kind': 'intercompany',
        'customer_id': books_id,
        'company': 'Ora Glass (Canada) Inc',
        'currency': 'usd',
        'items': [{
            'name': 'Intercompany glass',
            'description': order.get('project') or 'Intercompany glass',
            'pcs': 1,
            'qty': 1,
            'unit_price': usd_total,
            'price_pc': usd_total,
            'total': usd_total,
        }],
        'discount': {'type': 'percent', 'value': 0},
        'discount_amount': 0,
        'extra_charges': [],
        'igu_subtotal': usd_total,
        'igu_total': usd_total,
        'extras_total': 0,
        'total': usd_total,
        'balance': usd_total,
        'fx_rate': rate,
        'fx_date': fx_date,
        'fx_source': 'erp',
        'fx_pair': 'FXUSDCAD',
        'cad_total': money(base.get('total')) if currency == 'cad' else None,
        'pst_number': order.get('pst_number') or '',
        'qst_number': order.get('qst_number') or '',
        'seller_gst_number': tax_numbers.displayed_gst_number(),
    })
    fresh_intercompany = _finish_invoice(append_invoice(intercompany), user)
    order['invoice_id'] = fresh_customer['id']
    order['invoice_number'] = fresh_customer['number']
    order['intercompany_invoice_id'] = fresh_intercompany['id']
    order['intercompany_invoice_number'] = fresh_intercompany['number']
    if not order.get('fx_rate'):
        order['fx_rate'] = rate
    order['fx_date'] = fx_date
    return f"{fresh_customer['number']} and {fresh_intercompany['number']}", None


def _order_customer(order):
    return load_customers().get(order.get('customer_id') or '') or {}


def _billing_mode(order):
    import quickbooks
    return shipments.billing_mode(order, _order_customer(order), quickbooks.is_canadian(_order_customer(order)))


def _racks_for_quantities(order, quantities):
    """Rack numbers on the current packing lists that cover the pieces being shipped."""
    import packing
    catalog = {row['index']: row['serial'] for row in packing.serial_catalog(order)}
    serials = {catalog[index] for index in quantities if index in catalog}
    racks = []
    for entry in order.get('packing_lists') or []:
        if not entry.get('current', True):
            continue
        covers = False
        for line in entry.get('lines') or []:
            try:
                serial = int(line.get('serial'))
            except (TypeError, ValueError):
                continue
            if serial in serials:
                covers = True
                break
        rack = str(entry.get('rack') or '').strip()
        if covers and rack and rack not in racks:
            racks.append(rack)
    return ', '.join(racks)


def _public_shipments(order):
    rows = []
    for shipment in order.get('shipments') or []:
        rows.append({
            'id': shipment.get('id'),
            'number': shipment.get('number') or '',
            'date': shipment.get('date') or '',
            'rack': shipment.get('rack') or '',
            'truck_plate': shipment.get('truck_plate') or '',
            'notes': shipment.get('notes') or '',
            'weight': shipment.get('weight') or '',
            'pcs': shipment.get('pcs') or 0,
            'sqf': shipment.get('sqf') or 0,
            'total': shipment.get('total') or 0,
            'invoiced': bool(shipment.get('invoiced')),
            'invoice_id': shipment.get('invoice_id'),
            'invoice_number': shipment.get('invoice_number') or '',
            'packing_list': shipment.get('packing_list') or '',
            'status': shipment.get('status') or '',
            'delivered_on': shipment.get('delivered_on') or '',
        })
    return rows


def _scaled_discount(order, portion, full):
    discount = order.get('discount') or {'type': 'percent', 'value': 0}
    if discount.get('type') != 'amount' or full <= 0:
        return discount
    share = round(money(discount.get('value')) * portion / full, 2)
    return {'type': 'amount', 'value': share}


def _invoice_for_items(order, user, customer, items, summary, issuer, kind, shipment):
    import documents
    days = payment_term_days(customer)
    invoice_day = datetime.now(ZoneInfo('America/Los_Angeles')).date()
    due = invoice_day + timedelta(days=days)
    stamped = [documents.stamp_item_type(dict(row)) if isinstance(row, dict) else row for row in items or []]
    document = {
        'order_id': order.get('id'),
        'quote_id': order.get('quote_id'),
        'customer_id': customer.get('id') or order.get('customer_id'),
        'company': customer.get('name') or order.get('company') or '',
        'project': order.get('project') or '',
        'shipment_number': shipment.get('number') or '',
        'shipment_id': shipment.get('id'),
        'currency': order.get('currency') or 'usd',
        'items': stamped,
        'discount': summary.get('discount') or {'type': 'percent', 'value': 0},
        'discount_amount': summary.get('discount_amount', 0),
        'additional_discount_percent': summary.get('additional_discount_percent') or 0,
        'additional_discount_amount': summary.get('additional_discount_amount') or 0,
        'extra_charges': summary.get('extra_charges') or [],
        'igu_subtotal': summary.get('igu_subtotal', 0),
        'igu_total': summary.get('igu_total', 0),
        'extras_total': summary.get('extras_total', 0),
        'total': summary.get('total', 0),
        'invoice_date': invoice_day.isoformat(),
        'due_date': due.isoformat(),
        'payment_terms': customer.get('payment_terms') or 'Net 30',
        'payment_terms_days': days,
        'shipment_date': (shipment or {}).get('date') or '',
        'shipment_rack': (shipment or {}).get('rack') or '',
        'truck_plate': (shipment or {}).get('truck_plate') or '',
        'shipment_notes': _printed_shipment_note((shipment or {}).get('notes')),
        'shipment_source': (shipment or {}).get('source') or '',
        'status': 'unpaid',
        'balance': summary.get('total', 0),
        'issuer': issuer,
        'kind': kind,
        'created_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'created_by': user.get('email') or '',
    }
    if issuer == 'ca':
        _apply_canada_tax(document, customer, order.get('ship_province'))
    else:
        document.update(_tax_number_snapshot(customer))
    return document


def _items_repeat_invoice_total(items, total):
    """True when every row was stored as the whole invoice total."""
    rows = [row for row in items or [] if isinstance(row, dict)]
    if len(rows) < 2:
        return False
    target = money(total)
    if target <= 0:
        return False
    return all(abs(money(row.get('total')) - target) < 0.009 for row in rows)


def _usd_intercompany_items(items, rate):
    """Convert each CAD line, including a prorated surcharge, at this invoice rate."""
    import quickbooks
    usd_total = quickbooks.cad_to_usd(round(sum(money(row.get('total')) for row in items), 2), rate)
    remaining = usd_total
    built = []
    for index, item in enumerate(items):
        addon = item.get('kind') in _CHARGE_KINDS
        try:
            pcs = int(item.get('pcs') or 0)
        except (TypeError, ValueError):
            pcs = 0
        if index == len(items) - 1:
            share = remaining
        else:
            share = min(quickbooks.cad_to_usd(item.get('total'), rate), remaining)
        remaining = round(remaining - share, 2)
        if addon:
            built.append({
                'kind': item.get('kind'),
                'name': item.get('name') or 'Charge',
                'description': item.get('description') or item.get('name') or 'Charge',
                'serial': item.get('serial') or '',
                'pcs': '',
                'qty': '',
                'sqf': 0,
                'unit_price': share,
                'price_pc': share,
                'total': share,
            })
            continue
        each = round(share / pcs, 2) if pcs else share
        built.append({
            'name': item.get('name') or 'Glass',
            'description': item.get('description') or item.get('name') or 'Glass',
            'serial': item.get('serial'),
            'spec': item.get('spec'),
            'pcs': pcs,
            'qty': pcs,
            'sqf': item.get('sqf') or 0,
            'unit_price': each,
            'price_pc': each,
            'total': share,
        })
    return built, usd_total


def _invoice_quantities(order, invoice):
    import shipments
    by_serial = {row['serial']: row['index'] for row in shipments.glass_rows(order)}
    quantities = {}
    for item in (invoice or {}).get('items') or []:
        if not isinstance(item, dict) or item.get('kind') in _CHARGE_KINDS:
            continue
        try:
            serial = int(item.get('serial'))
            pcs = int(item.get('pcs') or item.get('qty') or 0)
        except (TypeError, ValueError):
            continue
        index = by_serial.get(serial)
        if index is None or pcs <= 0:
            continue
        quantities[index] = quantities.get(index, 0) + pcs
    return quantities


def _shown_intercompany_items(invoice):
    """Replace rows that were all saved as the invoice total with each line's own amount."""
    items = invoice.get('items') or []
    if not _items_repeat_invoice_total(items, invoice.get('total')):
        return items
    order = next((row for row in load_orders() if row.get('id') == invoice.get('order_id')), None)
    rate = invoice.get('fx_rate')
    if not order or not rate:
        return items
    quantities = _invoice_quantities(order, invoice)
    if not quantities:
        return items
    import shipments
    built, _pcs, _sqf = shipments.shipment_lines(order, quantities)
    if not built:
        return items
    converted, _total = _usd_intercompany_items(built, rate)
    return converted or items


def _scale_invoice_lines(items, new_total):
    """Keep each line's share when the invoice total changes."""
    rows = [dict(row) if isinstance(row, dict) else row for row in items or []]
    amounts = [money(row.get('total')) if isinstance(row, dict) else 0 for row in rows]
    base = round(sum(amounts), 2)
    if base <= 0:
        return rows
    remaining = money(new_total)
    last = max((index for index, row in enumerate(rows) if isinstance(row, dict)), default=None)
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        if index == last:
            share = remaining
        else:
            share = min(round(amounts[index] * money(new_total) / base, 2), remaining)
        remaining = round(remaining - share, 2)
        try:
            pcs = int(row.get('pcs') or 0)
        except (TypeError, ValueError):
            pcs = 0
        row['total'] = share
        row['unit_price'] = round(share / pcs, 2) if pcs else share
        row['price_pc'] = row['unit_price']
    return rows


def _issue_shipment_invoice(order, shipment, user, include_extras):
    """Invoice this shipment once. Returns the invoice number."""
    import quickbooks
    customer = _order_customer(order)
    mode = _billing_mode(order)
    if mode != 'canada' and order.get('remake') and not order.get('charge_customer'):
        return None, None
    items = json.loads(json.dumps(shipment.get('items') or []))
    kind = 'intercompany' if mode == 'canada' else 'customer'
    items = _limit_to_unbilled(order, items, kind)
    if not any(row.get('kind') not in {'irregular_surcharge', 'dwg_creation'} for row in items):
        return None, None
    full_value = shipments.shipment_progress(order)['ordered_value'] or money(order.get('total'))
    charges = order.get('extra_charges') or [] if include_extras else []
    summary, error = price_summary(
        items,
        _scaled_discount(order, money(shipment.get('total')), full_value),
        charges,
    )
    if error:
        return None, error
    from billing import apply_additional_discount
    summary = apply_additional_discount(summary, order.get('additional_discount_percent'))
    if mode == 'canada':
        if order.get('combined_intercompany_invoice_id'):
            return None, None
        portion = round(sum(money(row.get('total')) for row in items), 2)
        summary, error = price_summary(
            items, _scaled_discount(order, portion, full_value), [],
        )
        if error:
            return None, error
        summary = apply_additional_discount(summary, order.get('additional_discount_percent'))
        invoice_day = datetime.now(ZoneInfo('America/Los_Angeles')).date()
        currency = str(order.get('currency') or 'usd').lower()
        if currency == 'cad':
            rate, fx_date = _erp_fx(invoice_day)
            usd_total = quickbooks.cad_to_usd(summary.get('total'), rate)
        else:
            rate, fx_date = 1.0, invoice_day.isoformat()
            usd_total = money(summary.get('total'))
        books = load_customers().get(_canada_books_customer()) or {}
        books['id'] = _canada_books_customer()
        if currency == 'cad':
            intercompany_items, usd_total = _usd_intercompany_items(items, rate)
        else:
            intercompany_items, usd_total = _usd_intercompany_items(items, 1)
        document = _invoice_for_items(
            order, user, books, intercompany_items,
            {'discount': {'type': 'percent', 'value': 0}, 'discount_amount': 0, 'extra_charges': [],
             'igu_subtotal': usd_total, 'igu_total': usd_total, 'extras_total': 0, 'total': usd_total},
            'us', 'intercompany', shipment,
        )
        import tax_numbers
        document.update({
            'currency': 'usd',
            'fx_rate': rate,
            'fx_date': fx_date,
            'fx_source': 'erp',
            'fx_pair': 'FXUSDCAD',
            'cad_total': money(summary.get('total')) if currency == 'cad' else None,
            'company': 'Ora Glass (Canada) Inc',
            'customer_id': books.get('id'),
            'seller_gst_number': tax_numbers.displayed_gst_number(),
        })
        stored = _finish_invoice(append_invoice(document), user)
        shipment['invoice_id'] = stored['id']
        shipment['invoice_number'] = stored['number']
        shipment['invoiced'] = True
        _qbo('push_document_id', stored['id'])
        return stored['number'], None
    document = _invoice_for_items(order, user, customer, items, summary, 'us', 'customer', shipment)
    stored = _finish_invoice(append_invoice(document), user)
    _apply_prepayments_to_invoice(order.get('id'), stored['id'], user)
    shipment['invoice_id'] = stored['id']
    shipment['invoice_number'] = stored['number']
    shipment['invoiced'] = True
    if not order.get('invoice_id'):
        order['invoice_id'] = stored['id']
        order['invoice_number'] = stored['number']
    _qbo('push_document_id', stored['id'])
    return stored['number'], None


def _issue_final_customer_invoice(order, user):
    """One invoice for the whole order. Used for US orders when shipping is complete, and for Canada."""
    if _marked_in_quickbooks(order):
        return None, None
    import customer_accounts
    if order.get('remake') and not order.get('charge_customer'):
        return None, None
    if order.get('packing_lists'):
        return _issue_packed_customer_invoice(order, user)
    if any(
        row.get('order_id') == order.get('id') and row.get('kind') != 'intercompany' and not row.get('voided')
        and (row.get('issuer') or 'us') == customer_accounts.entity_for_order(_order_customer(order), order)
        for row in load_invoices()
    ):
        return None, None
    customer = _order_customer(order)
    issuer = customer_accounts.entity_for_order(customer, order)
    selling, account_error = customer_accounts.require_account(customer, issuer, order.get('currency'))
    if account_error:
        return None, account_error
    if selling.get('gst'):
        base = _invoice_from_order(order, user)
        base['issuer'] = issuer
        base['kind'] = 'customer'
        _apply_canada_tax(base, customer, order.get('ship_province'))
        stored = append_invoice(base)
        _apply_prepayments_to_invoice(order.get('id'), stored['id'], user)
        fresh = _finish_invoice(stored, user)
        order['customer_invoice_id'] = fresh['id']
        order['customer_invoice_number'] = fresh['number']
        _qbo('push_document_id', fresh['id'])
        return fresh['number'], None
    number, error = _issue_delivery_invoices(order, user)
    if not error and order.get('invoice_id'):
        _qbo('push_document_id', order.get('invoice_id'))
    return number, error


def _close_shipment_billing(order, user):
    if _marked_in_quickbooks(order):
        return None
    progress = shipments.shipment_progress(order)
    mode = _billing_mode(order)
    if not progress['fully_shipped']:
        return None
    if mode == 'us_full':
        _number, error = _issue_final_customer_invoice(order, user)
        if error:
            return error
        for shipment in order.get('shipments') or []:
            shipment['invoiced'] = True
        return None
    if mode == 'canada':
        if order.get('packing_lists'):
            import packing
            if packing.packing_progress(order)['status'] != 'packed':
                return None
        _number, error = _issue_final_customer_invoice(order, user)
        return error
    return None


def _invoices_visible(user):
    rows = [row for row in load_invoices() if isinstance(row, dict)]
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id')
        return [row for row in rows if row.get('customer_id') == customer_id]
    return rows


def _printed_shipment_note(value):
    """A customer-facing shipment note. The packed-pieces placeholder is not one."""
    note = str(value or '').strip()
    if note == 'Packed pieces':
        return ''
    return note


def _order_books_issuer(order):
    """The company an order's invoice uses when the order does not name one."""
    stored = str((order or {}).get('issuer') or '').strip().lower()
    if stored in {'us', 'ca'}:
        return stored
    return 'ca' if str((order or {}).get('currency') or 'usd').lower() == 'cad' else 'us'


def _invoice_project(invoice):
    """The job name on an invoice. A linked order supplies it when the invoice has none."""
    project = str((invoice or {}).get('project') or '').strip()
    if project and project != '-':
        return project
    order_id = (invoice or {}).get('order_id')
    if order_id in (None, ''):
        return ''
    order = next((row for row in load_orders() if row.get('id') == order_id), None)
    return str((order or {}).get('project') or '').strip()


def _present_invoice(invoice, payments):
    view = dict(invoice)
    view['project'] = _invoice_project(invoice)
    import qb_links
    linked = []
    display_only = {
        row.get('order_id') for row in qb_links.orders_for_invoice(invoice.get('id'))
        if row.get('display_only')
    }
    for order in qb_links.linked_orders(invoice.get('id')):
        if order.get('id') in display_only:
            continue
        linked.append({
            'id': order.get('id'),
            'number': order.get('number') or str(order.get('id') or ''),
            'project': order.get('project') or '',
        })
    view['linked_orders'] = linked
    if linked:
        labels = []
        seen = set()
        for row in linked:
            label = row['project'] or row['number']
            key = str(label or '').casefold()
            if not label or key in seen:
                continue
            seen.add(key)
            labels.append(label)
        view['linked_label'] = ', '.join(labels)
    view['shipment_notes'] = _printed_shipment_note(invoice.get('shipment_notes'))
    view.pop('price_addon_percent', None)
    view['doc_type'] = document_type(invoice)
    view['issuer'] = invoice.get('issuer') or 'us'
    view['issuer_label'] = 'Ora Glass (Canada) Inc' if view['issuer'] == 'ca' else 'Ora Glass Inc'
    view['kind'] = invoice.get('kind') or 'customer'
    if view['doc_type'] == 'credit_note':
        view['type_label'] = 'Credit note'
    elif view['kind'] == 'intercompany':
        view['type_label'] = 'Intercompany invoice'
    else:
        view['type_label'] = 'Invoice'
    view['audit'] = list(invoice.get('audit') or [])
    if view['doc_type'] == 'credit_note':
        applied = credit_note_applied(invoice)
        view['applied'] = applied
        view['unapplied'] = 0.0 if invoice.get('voided') else round(max(0.0, money(invoice.get('total')) - applied), 2)
        view['balance'] = view['unapplied']
        if invoice.get('voided'):
            view['status'] = 'void'
        elif view['unapplied'] <= 0.009:
            view['status'] = 'applied'
        elif applied > 0.009:
            view['status'] = 'partial'
        else:
            view['status'] = 'open'
        view['status_label'] = invoice_status_label(view['status'])
        _attach_invoice_gst(view, invoice)
        _attach_invoice_party(view)
        _attach_invoice_customs(view)
        _attach_invoice_summary(view)
        return view
    view['applied'] = round(money(invoice.get('total')) - invoice_balance(invoice, payments), 2)
    view['balance'] = invoice_balance(invoice, payments)
    view['status'] = 'void' if invoice.get('voided') else invoice_status(invoice, payments)
    view['status_label'] = invoice_status_label(view['status'])
    doc_number = str(invoice.get('qbo_doc_number') or '')
    if not doc_number and invoice.get('source') == 'quickbooks':
        doc_number = str(invoice.get('project') or '')
    view['qbo_doc_number'] = doc_number or str(invoice.get('number') or '') if invoice.get('qbo_id') else doc_number
    import quickbooks
    view['qbo_id'] = str(invoice.get('qbo_id') or '')
    view['qbo_sync'] = invoice.get('qbo_sync') or ''
    view['qbo_error'] = invoice.get('qbo_error') or invoice.get('qbo_warning') or ''
    view['regenerate_warning'] = invoice.get('regenerate_warning') or ''
    view['qbo_settings_url'] = quickbooks.settings_url(view['qbo_error'], view.get('issuer') or 'us') if view['qbo_error'] else ''
    view['qbo_warning_url'] = quickbooks.settings_url(invoice.get('qbo_warning') or '', view.get('issuer') or 'us') if invoice.get('qbo_warning') else ''
    if not view['qbo_id'] and not view['qbo_sync']:
        with quickbooks.connection_scope(invoice.get('issuer') or 'us'):
            link = quickbooks.find_link(
                'credit' if document_type(invoice) == 'credit_note' else 'invoice',
                erp_id=invoice.get('id'),
            )
        if link and link.get('qbo_id'):
            view['qbo_id'] = str(link.get('qbo_id'))
            view['qbo_sync'] = 'synced'
            if not view['qbo_doc_number']:
                view['qbo_doc_number'] = str(invoice.get('number') or '')
    if not view['qbo_sync']:
        view['qbo_sync'] = 'synced' if view.get('qbo_id') else 'not_sent'
    view['qbo_sync_label'] = {
        'synced': 'Synced',
        'error': 'Not sent',
        'not_connected': 'Not connected',
        'voided': 'Voided in QuickBooks',
        'moved': 'Updated in QuickBooks',
    }.get(view['qbo_sync'], 'Not sent')
    if view.get('fx_rate') not in (None, ''):
        view['fx_date'] = _shown_fx_date(invoice)
    if view['kind'] == 'intercompany':
        view['items'] = _shown_intercompany_items(invoice)
    _attach_invoice_gst(view, invoice)
    _attach_invoice_party(view)
    _attach_invoice_customs(view)
    _attach_invoice_summary(view)
    if _invoice_shows_shipment(view) and invoice.get('order_id'):
        order = next((row for row in load_orders() if row.get('id') == invoice.get('order_id')), None)
        if order:
            import packing
            summary = packing.packing_for_intercompany(
                _with_packing_measures(order), invoice, load_invoices(),
            )
            view['packing'] = summary if summary.get('lists') else None
    return view


def _invoice_shows_shipment(invoice):
    """Intercompany invoices and Canada CAD customer invoices list the same racks and weight."""
    if (invoice or {}).get('doc_type') == 'credit_note':
        return False
    if (invoice or {}).get('kind') == 'intercompany':
        return True
    return (invoice or {}).get('issuer') == 'ca' and str((invoice or {}).get('currency') or '').lower() == 'cad'


def _attach_invoice_customs(view):
    if (view or {}).get('kind') != 'intercompany':
        view['customs'] = None
        return
    import packing
    view['customs'] = packing.intercompany_customs()


def _attach_invoice_party(view):
    """Name, billing address, GST, PST, project, then order. Empty lines are omitted."""
    import documents
    customer = load_customers().get(view.get('customer_id') or '') or {}
    if not view.get('customer_address'):
        view['customer_address'] = _address_lines(customer)
    gst = str(customer.get('gst_number') or view.get('customer_gst_number') or '').strip()
    if not gst and view.get('gst_place') == 'customer':
        gst = str(view.get('seller_gst_number') or '').strip()
    view['customer_gst_number'] = gst
    if not str(view.get('pst_number') or '').strip():
        view['pst_number'] = str(customer.get('pst_number') or '').strip()
    if not str(view.get('qst_number') or '').strip():
        view['qst_number'] = str(customer.get('qst_number') or '').strip()
    view['party'] = documents.invoice_party(view)


def _attach_invoice_summary(view):
    """Label Canada tax rows and build the totals the page and the PDF both print."""
    import documents
    labeled = []
    for line in view.get('tax_lines') or []:
        if not isinstance(line, dict):
            continue
        row = dict(line)
        row['label'] = documents.tax_line_label(row, view)
        labeled.append(row)
    if view.get('tax_lines'):
        view['tax_lines'] = labeled
    view['igu_lines'], view['service_lines'] = documents.split_invoice_lines(view)
    view['summary'] = documents.invoice_summary(view)


def _attach_invoice_gst(view, invoice):
    place = _invoice_gst_place(view)
    view['gst_place'] = place
    if not place:
        return
    import tax_numbers
    view['seller_gst_number'] = tax_numbers.displayed_gst_number(invoice.get('seller_gst_number'))


def _invoice_gst_place(invoice):
    """Where Ora Glass (Canada) Inc's GST number belongs on this invoice."""
    kind = (invoice or {}).get('kind') or 'customer'
    if kind == 'intercompany':
        return 'customer'
    issuer = (invoice or {}).get('issuer') or 'us'
    currency = str((invoice or {}).get('currency') or 'usd').lower()
    if issuer == 'ca' and currency == 'cad':
        return 'header'
    return ''


def _with_packing_measures(order):
    """Fill rack numbers and weight from the saved packing-list file when the order does not store them."""
    measured = [
        _measured_packing_list(entry, (order or {}).get('id'))
        for entry in (order or {}).get('packing_lists') or []
    ]
    if order and order.get('id') and _packing_measures_changed(order.get('packing_lists') or [], measured):
        _store_packing_measures(order.get('id'), measured)
    copied = dict(order or {})
    copied['packing_lists'] = measured
    return copied


def _packing_measures_changed(original, measured):
    by_id = {row.get('id'): row for row in original or []}
    for row in measured or []:
        before = by_id.get(row.get('id')) or {}
        if row.get('weight') not in (None, '') and before.get('weight') in (None, ''):
            return True
        if row.get('total_pcs') not in (None, '') and before.get('total_pcs') in (None, ''):
            return True
        if row.get('total_sqft') not in (None, '') and before.get('total_sqft') in (None, ''):
            return True
        if row.get('racks') and not (before.get('racks') or before.get('rack')):
            return True
    return False


def _store_packing_measures(order_id, measured, replace=False):
    """Keep figures read from a packing-list file on the order."""
    orders = load_orders()
    order = next((row for row in orders if row.get('id') == order_id), None)
    if not order:
        return
    by_id = {row.get('id'): row for row in measured or []}
    for entry in order.get('packing_lists') or []:
        fresh = by_id.get(entry.get('id'))
        if not fresh:
            continue
        if fresh.get('weight') not in (None, '') and (replace or entry.get('weight') in (None, '')):
            entry['weight'] = fresh.get('weight')
            entry['weight_unit'] = fresh.get('weight_unit') or ''
            entry['weight_missing'] = False
        elif entry.get('weight') in (None, '') and fresh.get('weight_missing'):
            entry['weight_missing'] = True
        if fresh.get('total_pcs') not in (None, '') and (replace or entry.get('total_pcs') in (None, '')):
            entry['total_pcs'] = fresh.get('total_pcs')
        if fresh.get('total_sqft') not in (None, '') and (replace or entry.get('total_sqft') in (None, '')):
            entry['total_sqft'] = fresh.get('total_sqft')
        if not (entry.get('racks') or entry.get('rack')) and fresh.get('racks'):
            entry['racks'] = list(fresh.get('racks') or [])
            if not entry.get('rack'):
                entry['rack'] = fresh.get('rack') or (fresh.get('racks') or [''])[0]
    save_orders(orders)


def _measured_packing_list(entry, order_id, force=False):
    row = dict(entry or {})
    has_weight = row.get('weight') not in (None, '')
    has_racks = bool(row.get('racks') or row.get('rack'))
    has_pcs = row.get('total_pcs') not in (None, '')
    has_sqft = row.get('total_sqft') not in (None, '')
    if not force and has_weight and has_racks and has_pcs and has_sqft:
        row['measure_status'] = 'stored'
        return row
    path = _locate_packing_file(order_id, row.get('stored'), row.get('number'))
    if not path:
        row['measure_status'] = 'missing'
        row['measure_error'] = 'The saved packing-list file was not found on the data disk.'
        return row
    try:
        with open(path, 'rb') as handle:
            payload = handle.read()
    except OSError:
        row['measure_status'] = 'missing'
        row['measure_error'] = 'The saved packing-list file could not be read.'
        return row
    if not payload:
        row['measure_status'] = 'missing'
        row['measure_error'] = 'The saved packing-list file is empty.'
        return row
    import packing
    if payload.startswith(b'%PDF') and not packing.pdf_has_text(payload):
        row['measure_status'] = 'unread'
        row['measure_error'] = (
            'This packing list PDF has no text layer, so Total Pcs, Total SQ/FT, '
            'and Total Weight could not be read.'
        )
        return row
    try:
        if payload.startswith(b'%PDF'):
            text_lines = packing.pdf_lines(payload)
        else:
            text_lines = payload.decode('utf-8', errors='replace').splitlines()
        parsed = packing.parse_packing_lines(text_lines)
        measures = packing.measures_by_number(text_lines)
    except Exception:
        row['measure_status'] = 'unread'
        row['measure_error'] = 'The packing-list file could not be read as text.'
        return row
    number = str(row.get('number') or '')
    chosen = measures.get(number)
    if not chosen and len(measures) == 1:
        only = next(iter(measures))
        if not number or number == only:
            chosen = measures[only]
    if not has_weight or force:
        if chosen and chosen.get('weight') is not None:
            row['weight'] = chosen.get('weight')
            row['weight_unit'] = chosen.get('weight_unit') or ''
            row['weight_missing'] = False
        elif (not number or parsed.get('number') == number) and parsed.get('weight') is not None:
            row['weight'] = parsed.get('weight')
            row['weight_unit'] = parsed.get('weight_unit') or ''
            row['weight_missing'] = False
    if (not has_pcs or force) and chosen and chosen.get('total_pcs') not in (None, ''):
        row['total_pcs'] = chosen.get('total_pcs')
    elif (not has_pcs or force) and parsed.get('total_pcs') not in (None, '') and (not number or parsed.get('number') == number):
        row['total_pcs'] = parsed.get('total_pcs')
    if (not has_sqft or force) and chosen and chosen.get('total_sqft') not in (None, ''):
        row['total_sqft'] = chosen.get('total_sqft')
    elif (not has_sqft or force) and parsed.get('total_sqft') not in (None, '') and (not number or parsed.get('number') == number):
        row['total_sqft'] = parsed.get('total_sqft')
    if not row.get('racks') and parsed.get('racks'):
        row['racks'] = list(parsed.get('racks') or [])
    if not row.get('rack') and parsed.get('rack'):
        row['rack'] = parsed.get('rack')
    row['measure_path'] = path
    if row.get('weight') in (None, '') and row.get('total_pcs') in (None, '') and row.get('total_sqft') in (None, ''):
        row['measure_status'] = 'unread'
        row['measure_error'] = 'The file was read, but Total Pcs, Total SQ/FT, and Total Weight were not in the text.'
    else:
        row['measure_status'] = 'read'
        row.pop('measure_error', None)
    return row


def _can_view_books(user):
    return user_has_module(user, 'financials')


def _scoped_customer_id(user, requested):
    if user.get('role') == 'customer':
        return user.get('customer_id'), None
    customer_id = clean_text(requested, 80)
    if not customer_id:
        return None, 'Choose a customer.'
    if customer_id not in load_customers():
        return None, 'Unknown customer.'
    return customer_id, None


@app.route('/api/invoices', methods=['GET'])
@login_required
def get_invoices():
    user = current_user()
    if not user_has_module(user, 'invoices'):
        return json_error('Access denied', 403)
    payments = load_payments()
    rows = [_present_invoice(row, payments) for row in _invoices_visible(user)]
    customer_id = clean_text(request.args.get('customer_id'), 80)
    status = clean_text(request.args.get('status'), 20).lower()
    doc_type = clean_text(request.args.get('type'), 20).lower()
    currency = clean_text(request.args.get('currency'), 8).lower()
    issuer = clean_text(request.args.get('issuer'), 8).lower()
    open_only = clean_text(request.args.get('balance'), 20).lower() == 'open'
    date_from = _query_date('from')
    date_to = _query_date('to')
    filtered = []
    for row in rows:
        if user.get('role') != 'customer' and customer_id and row.get('customer_id') != customer_id:
            continue
        if doc_type in {'invoice', 'credit_note'} and row.get('doc_type') != doc_type:
            continue
        if currency in CURRENCIES and str(row.get('currency') or 'usd').lower() != currency:
            continue
        if issuer in {'us', 'ca'} and (row.get('issuer') or 'us') != issuer:
            continue
        if open_only and (row.get('doc_type') != 'invoice' or row.get('voided') or money(row.get('balance')) <= 0.009):
            continue
        if status in {'unpaid', 'partial', 'paid', 'void', 'open', 'applied'} and row.get('status') != status:
            continue
        day = str(row.get('invoice_date') or '')
        if date_from and day < date_from:
            continue
        if date_to and day > date_to:
            continue
        filtered.append(row)
    if open_only:
        filtered.sort(key=lambda row: (str(row.get('invoice_date') or ''), str(row.get('qbo_doc_number') or row.get('number') or ''), row.get('id') or 0))
    else:
        filtered.sort(key=lambda row: row.get('id') or 0, reverse=True)
    return jsonify(filtered)


def _audit(user, action, detail):
    return {
        'at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'by': user.get('email') or '',
        'action': action,
        'detail': detail or '',
    }


def _manual_lines(data):
    raw = data.get('lines')
    if not isinstance(raw, list) or not raw:
        return None, 'Add at least one line.'
    lines = []
    for row in raw:
        if not isinstance(row, dict):
            return None, 'Each line needs a description, quantity, and unit price.'
        description = clean_text(row.get('description'), 200)
        if not description:
            return None, 'Each line needs a description.'
        try:
            qty = money(row.get('qty'))
            price = money(row.get('unit_price'))
        except (TypeError, ValueError):
            return None, 'Quantity and unit price must be numbers.'
        if qty <= 0:
            return None, 'Quantity must be greater than zero.'
        if price < 0:
            return None, 'Unit price cannot be negative.'
        total = round(qty * price, 2)
        lines.append({
            'description': description,
            'qty': qty,
            'unit_price': price,
            'total': total,
            'name': description,
            'pcs': qty,
            'price_pc': price,
        })
    return lines, None


@app.route('/api/invoices', methods=['POST'])
@module_required('invoices')
def create_document():
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to issue invoices.', 403)
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    doc_type = clean_text(data.get('doc_type') or 'invoice', 20)
    if doc_type not in {'invoice', 'credit_note'}:
        return json_error('Type must be an invoice or a credit note.', 400)
    lines, error = _manual_lines(data)
    if error:
        return json_error(error, 400)
    orders = load_orders()
    invoices = load_invoices()
    customers = load_customers()
    order = None
    linked_invoice = None
    if data.get('order_id') not in (None, ''):
        try:
            order_id = int(data.get('order_id'))
        except (TypeError, ValueError):
            return json_error('Unknown order.', 400)
        order = next((row for row in orders if row.get('id') == order_id), None)
        if not order:
            return json_error('Unknown order.', 400)
        if order_status(order) == 'voided' and doc_type == 'invoice':
            return json_error('This order is voided and cannot be invoiced.', 400)
        customer_id = order.get('customer_id')
        currency = str(order.get('currency') or 'usd').lower()
    else:
        customer_id = clean_text(data.get('customer_id'), 80)
        currency = None
    if data.get('invoice_id') not in (None, '') and doc_type == 'credit_note':
        try:
            linked_id = int(data.get('invoice_id'))
        except (TypeError, ValueError):
            return json_error('Unknown invoice.', 400)
        linked_invoice = next((row for row in invoices if row.get('id') == linked_id and document_type(row) == 'invoice'), None)
        if not linked_invoice or linked_invoice.get('voided'):
            return json_error('Unknown invoice.', 400)
        if order and linked_invoice.get('customer_id') != order.get('customer_id'):
            return json_error('That invoice belongs to a different customer.', 400)
        customer_id = linked_invoice.get('customer_id')
        currency = str(linked_invoice.get('currency') or 'usd').lower()
    customer = customers.get(customer_id or '')
    if not customer:
        return json_error('Choose a customer.', 400)
    import customer_accounts
    requested_issuer = clean_text(data.get('issuer'), 8).lower()
    if customer.get('books_entity'):
        issuer = 'us'
        selling = {'currency': 'usd', 'gst': False}
    elif linked_invoice:
        issuer = linked_invoice.get('issuer') or 'us'
    elif order and order.get('issuer') in customer_accounts.ENTITIES:
        issuer = order.get('issuer')
    elif requested_issuer in customer_accounts.ENTITIES:
        issuer = requested_issuer
    else:
        issuer = customer_accounts.home_entity(customer)
    if customer.get('books_entity'):
        selling = {'currency': currency or 'usd', 'gst': False}
        account_error = None
    else:
        selling, account_error = customer_accounts.require_account(customer, issuer, currency)
        if account_error:
            return json_error(account_error, 400)
    if not currency:
        currency = selling['currency']
    if currency not in CURRENCIES:
        return json_error('Currency must be USD or CAD.', 400)
    reason = clean_text(data.get('reason'), 300)
    if doc_type == 'credit_note' and not reason:
        return json_error('A credit note needs a reason.', 400)
    total = round(sum(line['total'] for line in lines), 2)
    if total <= 0:
        return json_error('The total must be greater than zero.', 400)
    today = datetime.now(ZoneInfo('America/Los_Angeles')).date()
    days = payment_term_days(customer)
    due_text = clean_text(data.get('due_date'), 10)
    if due_text:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', due_text):
            return json_error('Due date is not a date.', 400)
        due = due_text
    else:
        due = (today + timedelta(days=days)).isoformat()
    document = {
        'doc_type': doc_type,
        'source': 'manual',
        'order_id': order.get('id') if order else (linked_invoice.get('order_id') if linked_invoice else None),
        'related_invoice_id': linked_invoice.get('id') if linked_invoice else None,
        'related_invoice_number': linked_invoice.get('number') if linked_invoice else '',
        'quote_id': order.get('quote_id') if order else None,
        'customer_id': customer_id,
        'company': customer.get('name') or (order.get('company') if order else ''),
        'project': (order.get('project') if order else '') or clean_text(data.get('project'), 200),
        'currency': currency,
        'lines': lines,
        'items': lines,
        'discount': {'type': 'percent', 'value': 0},
        'discount_amount': 0,
        'extra_charges': [],
        'igu_subtotal': total,
        'igu_total': total,
        'extras_total': 0,
        'subtotal': total,
        'tax_free': True,
        'total': total,
        'reason': reason,
        'applications': [],
        'invoice_date': today.isoformat(),
        'due_date': due if doc_type == 'invoice' else '',
        'payment_terms': customer.get('payment_terms') or 'Net 30',
        'payment_terms_days': days,
        'status': 'unpaid' if doc_type == 'invoice' else 'open',
        'balance': total,
        'voided': False,
        'created_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'created_by': user.get('email') or '',
        'issuer': issuer,
        'kind': 'customer',
    }
    ship = data.get('ship_province') or (order.get('ship_province') if order else None)
    if issuer == 'ca' and doc_type == 'invoice':
        _apply_canada_tax(document, customer, ship)
    else:
        document.update(_tax_number_snapshot(customer))
    document['audit'] = [_audit(user, 'created', document['doc_type'])]
    stored = append_invoice(document)
    _qbo('push_document', stored)
    return jsonify(_present_invoice(stored, load_payments()))


@app.route('/api/invoices/<int:invoice_id>/exchange-rate', methods=['POST'])
@module_required('invoices')
def override_exchange_rate(invoice_id):
    import quickbooks
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to issue invoices.', 403)
    data = json_body() or {}
    try:
        rate = float(data.get('rate'))
    except (TypeError, ValueError):
        return json_error('Enter an exchange rate.', 400)
    if rate <= 0:
        return json_error('Exchange rate must be greater than zero.', 400)
    invoices = load_invoices()
    invoice = next((row for row in invoices if row.get('id') == invoice_id), None)
    if not invoice or invoice.get('kind') != 'intercompany':
        return json_error('Only an intercompany invoice has an exchange rate.', 400)
    if invoice.get('cad_total') in (None, ''):
        return json_error('This invoice has no CAD amount to convert.', 400)
    usd_total = quickbooks.cad_to_usd(invoice.get('cad_total'), rate)
    old_total = money(invoice.get('total'))
    invoice['fx_rate'] = rate
    invoice['fx_override'] = True
    if _items_repeat_invoice_total(invoice.get('items'), old_total):
        repaired = _shown_intercompany_items(invoice)
        if not _items_repeat_invoice_total(repaired, old_total):
            invoice['items'] = repaired
            usd_total = round(sum(money(row.get('total')) for row in repaired if isinstance(row, dict)), 2)
        else:
            invoice['items'] = _scale_invoice_lines(invoice.get('items') or [], usd_total)
    else:
        invoice['items'] = _scale_invoice_lines(invoice.get('items') or [], usd_total)
    invoice['total'] = usd_total
    invoice['balance'] = usd_total
    invoice['igu_subtotal'] = usd_total
    invoice['igu_total'] = usd_total
    invoice.setdefault('audit', []).append(_audit(user, 'exchange-rate', f'FXUSDCAD {rate}'))
    save_invoices(invoices)
    return jsonify(_present_invoice(invoice, load_payments()))


@app.route('/api/invoices/<int:note_id>/apply', methods=['POST'])
@module_required('invoices')
def apply_credit_note(note_id):
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to issue invoices.', 403)
    data = json_body() or {}
    invoices = load_invoices()
    note = next((row for row in invoices if row.get('id') == note_id), None)
    if not note or document_type(note) != 'credit_note':
        return json_error('Not found', 404)
    if note.get('voided'):
        return json_error('This credit note is void.', 400)
    try:
        invoice_id = int(data.get('invoice_id'))
        amount = money(data.get('amount'))
    except (TypeError, ValueError):
        return json_error('Choose an invoice and an amount.', 400)
    if amount <= 0:
        return json_error('Amount must be greater than zero.', 400)
    invoice = next((row for row in invoices if row.get('id') == invoice_id and document_type(row) == 'invoice'), None)
    if not invoice or invoice.get('voided'):
        return json_error('Unknown invoice.', 400)
    if invoice.get('customer_id') != note.get('customer_id'):
        return json_error('That invoice belongs to a different customer.', 400)
    if str(invoice.get('currency') or 'usd').lower() != str(note.get('currency') or 'usd').lower():
        return json_error('That invoice uses a different currency.', 400)
    remaining = round(money(note.get('total')) - credit_note_applied(note), 2)
    if amount - remaining > 0.009:
        return json_error('That is more than the unapplied credit.', 400)
    payments = load_payments()
    balance = invoice_balance(invoice, payments)
    if amount - balance > 0.009:
        return json_error('That is more than the invoice balance.', 400)
    payment = append_payment({
        'customer_id': note.get('customer_id'),
        'amount': amount,
        'currency': note.get('currency'),
        'method': 'credit_note',
        'reference': note.get('number') or '',
        'credit_note_id': note.get('id'),
        'date': datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat(),
        'notes': f"Applied {note.get('number') or 'credit note'}",
        'allocations': [{'target_type': 'invoice', 'target_id': invoice_id, 'amount': amount}],
        'voided': False,
        'created_by': user.get('email') or '',
    })
    applications = list(note.get('applications') or [])
    applications.append({
        'invoice_id': invoice_id,
        'invoice_number': invoice.get('number') or '',
        'amount': amount,
        'payment_id': payment.get('id'),
        'at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'by': user.get('email') or '',
    })
    note['applications'] = applications
    audit = list(note.get('audit') or [])
    audit.append(_audit(user, 'applied', f"{invoice.get('number') or invoice_id} ${format_amount(amount)}"))
    note['audit'] = audit
    for index, row in enumerate(invoices):
        if row.get('id') == note.get('id'):
            invoices[index] = note
    save_invoices(invoices)
    _refresh_invoice_statuses(load_payments())
    fresh = next(row for row in load_invoices() if row.get('id') == note.get('id'))
    _qbo('push_payment', payment)
    return jsonify(_present_invoice(fresh, load_payments()))


def _quantities_on_invoice(order, invoice):
    """Glass quantities already on one invoice, keyed by order line index."""
    import packing
    catalog = {int(row['serial']): row['index'] for row in packing.serial_catalog(order)}
    quantities = {}
    for line in (invoice or {}).get('items') or []:
        if line.get('kind') in _CHARGE_KINDS:
            continue
        try:
            serial = int(line.get('serial'))
            pcs = int(line.get('pcs') or 0)
        except (TypeError, ValueError):
            continue
        index = catalog.get(serial)
        if index is None or pcs <= 0:
            continue
        quantities[index] = quantities.get(index, 0) + pcs
    return quantities


def _mark_invoice_void(document, user, reason):
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    document['voided'] = True
    document['void_reason'] = reason
    document['voided_by'] = user.get('email') or ''
    document['voided_at'] = now
    audit = list(document.get('audit') or [])
    audit.append(_audit(user, 'voided', reason))
    document['audit'] = audit


def _save_invoice_row(document):
    rows = load_invoices()
    for index, row in enumerate(rows):
        if row.get('id') == document.get('id'):
            rows[index] = document
            save_invoices(rows)
            return document
    rows.append(document)
    save_invoices(rows)
    return document


def _rebuilt_invoice(order, document, user):
    """New lines and totals for this invoice, still on the same number."""
    quantities = _quantities_on_invoice(order, document)
    if not quantities:
        return None, 'This invoice has no glass pieces to regenerate.'
    kind = document.get('kind') or 'customer'
    items, _pcs, _sqf = shipments.shipment_lines(order, quantities)
    shipment = {
        'id': document.get('shipment_id'),
        'number': document.get('shipment_number') or '',
        'date': document.get('shipment_date') or '',
        'rack': document.get('shipment_rack') or '',
        'truck_plate': document.get('truck_plate') or '',
        'notes': document.get('shipment_notes') or '',
        'items': items,
    }
    full_value = shipments.shipment_progress(order)['ordered_value'] or money(order.get('total'))
    if kind == 'intercompany':
        portion = round(sum(money(row.get('total')) for row in items), 2)
        summary, error = price_summary(items, _scaled_discount(order, portion, full_value), [])
        if error:
            return None, error
        from billing import apply_additional_discount
        summary = apply_additional_discount(summary, order.get('additional_discount_percent'))
        invoice_day = date.fromisoformat(document.get('invoice_date')) if document.get('invoice_date') else datetime.now(ZoneInfo('America/Los_Angeles')).date()
        currency = str(order.get('currency') or 'usd').lower()
        import quickbooks
        if currency == 'cad':
            rate, fx_date = _erp_fx(invoice_day)
        else:
            rate, fx_date = 1.0, invoice_day.isoformat()
        books = load_customers().get(_canada_books_customer()) or {}
        books['id'] = _canada_books_customer()
        if currency == 'cad':
            intercompany_items, usd_total = _usd_intercompany_items(items, rate)
        else:
            intercompany_items, usd_total = _usd_intercompany_items(items, 1)
        built = _invoice_for_items(
            order, user, books, intercompany_items,
            {'discount': {'type': 'percent', 'value': 0}, 'discount_amount': 0, 'extra_charges': [],
             'igu_subtotal': usd_total, 'igu_total': usd_total, 'extras_total': 0, 'total': usd_total},
            'us', 'intercompany', shipment,
        )
        import tax_numbers
        built.update({
            'currency': 'usd',
            'fx_rate': rate,
            'fx_date': fx_date,
            'fx_source': 'erp',
            'fx_pair': 'FXUSDCAD',
            'cad_total': money(summary.get('total')) if currency == 'cad' else None,
            'company': 'Ora Glass (Canada) Inc',
            'customer_id': books.get('id'),
            'seller_gst_number': tax_numbers.displayed_gst_number(),
        })
    else:
        portion = round(sum(
            money(row.get('total')) for row in items
            if row.get('kind') not in {'irregular_surcharge', 'dwg_creation'}
        ), 2)
        summary, error = price_summary(items, _scaled_discount(order, portion, full_value), order.get('extra_charges') or [])
        if error:
            return None, error
        from billing import apply_additional_discount
        summary = apply_additional_discount(summary, order.get('additional_discount_percent'))
        customer = _order_customer(order)
        issuer = document.get('issuer') or ('ca' if _needs_intercompany(order) else 'us')
        built = _invoice_for_items(order, user, customer, items, summary, issuer, 'customer', shipment)
    built['id'] = document.get('id')
    built['number'] = document.get('number')
    built['invoice_date'] = document.get('invoice_date') or built.get('invoice_date')
    built['due_date'] = document.get('due_date') or built.get('due_date')
    built['created_at'] = document.get('created_at') or built.get('created_at')
    built['created_by'] = document.get('created_by') or built.get('created_by')
    for key in ('qbo_id', 'qbo_doc_number', 'qbo_realm_id', 'qbo_sync_token'):
        if document.get(key) not in (None, ''):
            built[key] = document.get(key)
    built['qbo_sync'] = document.get('qbo_sync') or ''
    audit = list(document.get('audit') or [])
    audit.append(_audit(user, 'regenerated', 'Rebuilt lines and totals on this invoice'))
    built['audit'] = audit
    return built, None


@app.route('/api/invoices/<int:invoice_id>/regenerate', methods=['POST'])
@module_required('invoices')
def regenerate_invoice(invoice_id):
    """Issue a new invoice number, move payments onto it, then void the old one."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can regenerate an invoice.', 403)
    invoices = load_invoices()
    document = next((row for row in invoices if row.get('id') == invoice_id), None)
    if not document:
        return json_error('Not found', 404)
    if document_type(document) != 'invoice':
        return json_error('Only an invoice can be regenerated.', 400)
    if document.get('voided'):
        return json_error('This document is already void.', 400)
    order = next((row for row in load_orders() if row.get('id') == document.get('order_id')), None)
    if not order:
        return json_error('The order for this invoice was not found.', 404)
    import quickbooks
    quickbooks.clear_invoice_replace()
    plan, remote = quickbooks.prepare_replacement(document)
    if plan == 'error':
        return json_error(remote or 'QuickBooks did not accept a replacement, so the original invoice was left unchanged.', 400)
    logger.info('Regenerating %s. Payments are moved before the old invoice is voided.', document.get('number'))
    draft, error = _rebuilt_invoice(order, document, user)
    if error or not draft:
        return json_error(error or 'Could not regenerate this invoice.', 400)
    replacement = dict(draft)
    for key in ('id', 'number', 'qbo_id', 'qbo_doc_number', 'qbo_sync', 'qbo_realm_id', 'qbo_sync_token', 'qbo_error', 'qbo_warning', 'regenerate_warning'):
        replacement.pop(key, None)
    stored = append_invoice(replacement)
    logger.info('Created %s to replace %s.', stored.get('number'), document.get('number'))
    if plan == 'linked':
        quickbooks.push_document_id(stored.get('id'))
        fresh = next((row for row in load_invoices() if row.get('id') == stored.get('id')), None)
        if not fresh or fresh.get('qbo_sync') != 'synced' or not fresh.get('qbo_id'):
            _void_local_invoice(fresh or stored, 'Removed because QuickBooks did not accept the replacement.')
            detail = (fresh or {}).get('qbo_error') or 'QuickBooks did not accept the replacement invoice'
            return json_error(f'{detail} The original invoice was left unchanged.', 400)
    else:
        fresh = next((row for row in load_invoices() if row.get('id') == stored.get('id')), stored)
    warning = _move_invoice_allocations(document, fresh)
    if plan == 'linked':
        moved, message = _sync_moved_payments(document, fresh, remote)
        if not moved:
            _restore_allocations(fresh.get('id'), document.get('id'))
            _void_local_invoice(fresh, 'Removed because the QuickBooks payment was not moved.')
            if fresh.get('qbo_id'):
                quickbooks.void_unlinked_invoice(fresh.get('qbo_id'), '0')
            return json_error(message or 'The QuickBooks payment was not moved, so the original invoice was left unchanged.', 400)
    elif _payments_on_invoice(document):
        logger.info('Moved ERP payments from %s to %s. This invoice was not in QuickBooks.', document.get('number'), fresh.get('number'))
    _apply_regenerate_warning(fresh, warning)
    _void_local_invoice(document, 'Regenerated to include line add-ons')
    logger.info('Voided %s after %s took its payments.', document.get('number'), fresh.get('number'))
    done = _finish_invoice(next(row for row in load_invoices() if row.get('id') == fresh.get('id')), user)
    return jsonify(_present_invoice(done, load_payments()))


def _drop_invoice_allocations(invoice):
    """Remove allocations to this invoice. The payment amount stays as unapplied credit."""
    payments = load_payments()
    changed = False
    for payment in payments:
        if payment.get('voided'):
            continue
        kept = [
            row for row in payment.get('allocations') or []
            if row.get('voided') or row.get('target_type') != 'invoice' or row.get('target_id') != invoice.get('id')
        ]
        if len(kept) != len(payment.get('allocations') or []):
            payment['allocations'] = kept
            changed = True
            logger.info('Left payment %s as unapplied credit.', payment.get('id'))
    if changed:
        save_payments(payments)


def _payments_on_invoice(invoice):
    found = []
    for payment in load_payments():
        if payment.get('voided'):
            continue
        for row in payment.get('allocations') or []:
            if not row.get('voided') and row.get('target_type') == 'invoice' and row.get('target_id') == invoice.get('id'):
                found.append(payment)
                break
    return found


def _sync_moved_payments(original, replacement, remote):
    """Point each QuickBooks payment at the replacement, then void the old invoice."""
    import quickbooks
    old_qbo = str((remote or {}).get('Id') or original.get('qbo_id') or '')
    for payment in _payments_on_invoice(replacement):
        if not payment.get('qbo_id'):
            continue
        logger.info('Updating QuickBooks payment %s to invoice %s.', payment.get('qbo_id'), replacement.get('qbo_id'))
        updated = quickbooks.push_payment(payment, force_update=True)
        if not updated:
            return False, payment.get('qbo_error') or f'QuickBooks payment {payment.get("qbo_id")} was not updated, so the original invoice was left unchanged.'
    if not old_qbo:
        return True, ''
    ok, message = quickbooks.void_unlinked_invoice(old_qbo, (remote or {}).get('SyncToken') or '0')
    if not ok:
        return False, message
    return True, ''


def _apply_regenerate_warning(invoice, warning):
    if not warning or not invoice:
        return
    logger.warning(warning)
    rows = load_invoices()
    for row in rows:
        if row.get('id') == invoice.get('id'):
            row['regenerate_warning'] = warning
            invoice['regenerate_warning'] = warning
    save_invoices(rows)


def _replace_rejected_invoice(original, draft, user, remote):
    """The in-place QuickBooks update was rejected. Replace, move payments, then void."""
    import quickbooks
    replacement = dict(draft)
    for key in ('id', 'number', 'qbo_id', 'qbo_doc_number', 'qbo_sync', 'qbo_realm_id', 'qbo_sync_token', 'qbo_error', 'qbo_warning'):
        replacement.pop(key, None)
    stored = append_invoice(replacement)
    logger.info(
        'QuickBooks rejected the update of %s. Created %s before voiding the old invoice.',
        original.get('number'), stored.get('number'),
    )
    quickbooks.push_document_id(stored.get('id'))
    fresh = next((row for row in load_invoices() if row.get('id') == stored.get('id')), None)
    if not fresh or not fresh.get('qbo_id') or fresh.get('qbo_sync') != 'synced':
        _void_local_invoice(fresh or stored, 'Replacement was removed because QuickBooks did not accept it.')
        return None, (fresh or {}).get('qbo_error') or 'QuickBooks did not accept the replacement invoice, so the original was left unchanged.'
    warning = _move_invoice_allocations(original, fresh)
    _apply_regenerate_warning(fresh, warning)
    payment_ids = []
    for payment in load_payments():
        if payment.get('voided') or not payment.get('qbo_id'):
            continue
        if any(
            not row.get('voided') and row.get('target_type') == 'invoice' and row.get('target_id') == fresh.get('id')
            for row in payment.get('allocations') or []
        ):
            payment_ids.append(str(payment.get('qbo_id')))
    old_qbo = str((remote or {}).get('Id') or original.get('qbo_id') or '')
    if old_qbo:
        if payment_ids:
            ok, message = quickbooks.repoint_payments_then_void(old_qbo, fresh.get('qbo_id'), payment_ids)
            if not ok:
                _void_local_invoice(fresh, 'Replacement was removed because the QuickBooks payment could not be moved.')
                _restore_allocations(fresh.get('id'), original.get('id'))
                return None, message or 'The QuickBooks payment was not moved, so the original invoice was left unchanged.'
        else:
            voided = quickbooks.void_document(original)
            if voided is False:
                _void_local_invoice(fresh, 'Replacement was removed because the old QuickBooks invoice could not be voided.')
                _restore_allocations(fresh.get('id'), original.get('id'))
                return None, original.get('qbo_error') or 'The old QuickBooks invoice was not voided, so the original was left unchanged.'
    _void_local_invoice(original, 'Replaced after QuickBooks rejected an in-place update.')
    logger.info('Voided %s after %s took its payments.', original.get('number'), fresh.get('number'))
    done = _finish_invoice(next(row for row in load_invoices() if row.get('id') == fresh.get('id')), user)
    return done, None


def _trim_invoice_allocations(invoice):
    """Keep the payment on this invoice. Amounts above the new total become unallocated credit."""
    return _move_invoice_allocations(invoice, invoice)


def _restore_allocations(new_id, old_id):
    payments = load_payments()
    changed = False
    for payment in payments:
        for row in payment.get('allocations') or []:
            if row.get('target_type') == 'invoice' and row.get('target_id') == new_id:
                row['target_id'] = old_id
                changed = True
    if changed:
        save_payments(payments)


def _void_local_invoice(document, reason):
    if not document or not document.get('id'):
        return
    rows = load_invoices()
    for row in rows:
        if row.get('id') != document.get('id'):
            continue
        row['voided'] = True
        row['void_reason'] = reason
    save_invoices(rows)


def _move_invoice_allocations(original, replacement):
    """Point payment allocations at the replacement invoice.

    Amounts stay the same until they would exceed the new total. The rest
    stays on the payment as unallocated credit.
    """
    from billing import money
    if not original or not replacement:
        return ''
    new_total = money(replacement.get('total'))
    room = new_total
    dropped = 0.0
    payments = load_payments()
    changed = False
    for payment in payments:
        if payment.get('voided'):
            continue
        kept = []
        touched = False
        for row in payment.get('allocations') or []:
            if row.get('voided') or row.get('target_type') != 'invoice' or row.get('target_id') != original.get('id'):
                kept.append(row)
                continue
            touched = True
            amount = money(row.get('amount'))
            take = money(min(amount, room)) if room > 0 else 0.0
            if take > 0.009:
                moved = dict(row)
                moved['target_id'] = replacement.get('id')
                moved['amount'] = take
                kept.append(moved)
                room = money(room - take)
            leftover = money(amount - take)
            if leftover > 0.009:
                dropped = money(dropped + leftover)
        if touched:
            payment['allocations'] = kept
            changed = True
            logger.info(
                'Moved payment %s from invoice %s to %s.',
                payment.get('id'), original.get('number') or original.get('id'),
                replacement.get('number') or replacement.get('id'),
            )
    if changed:
        save_payments(payments)
    if dropped > 0.009:
        return (
            f'{format_amount(dropped)} of the payment was more than the new invoice total '
            'and was left as unallocated credit.'
        )
    return ''


def _abort_regenerated_invoice(original, replacement):
    """Put the original invoice back and drop the new one when QuickBooks was not updated."""
    rows = load_invoices()
    for row in rows:
        if row.get('id') == (original or {}).get('id'):
            row['voided'] = False
            row.pop('void_reason', None)
            row.pop('voided_by', None)
            row.pop('voided_at', None)
        if replacement and row.get('id') == replacement.get('id'):
            row['voided'] = True
            row['void_reason'] = 'Regenerate was rolled back because QuickBooks was not updated.'
            row.pop('qbo_id', None)
    save_invoices(rows)


def _release_replaced_quickbooks_id(original):
    """The QuickBooks id now belongs to the new invoice. The voided one no longer claims it."""
    rows = load_invoices()
    for row in rows:
        if row.get('id') != (original or {}).get('id'):
            continue
        row.pop('qbo_id', None)
        row['qbo_sync'] = 'moved'
    save_invoices(rows)


@app.route('/api/invoices/<int:invoice_id>/void', methods=['POST'])
@module_required('invoices')
def void_document(invoice_id):
    user = current_user()
    if not can_issue_invoices(user):
        return json_error('You do not have permission to issue invoices.', 403)
    data = json_body() or {}
    reason = clean_text(data.get('reason'), 300)
    if not reason:
        return json_error('A void reason is required.', 400)
    invoices = load_invoices()
    document = next((row for row in invoices if row.get('id') == invoice_id), None)
    if not document:
        return json_error('Not found', 404)
    if document.get('voided'):
        return json_error('This document is already void.', 400)
    disposition = str(data.get('disposition') or '').strip()
    qbo_voided = False
    if document_type(document) == 'invoice' and _payments_on_invoice(document):
        if disposition not in {'credit', 'invoice'}:
            from billing import invoice_balance
            return jsonify({
                'error': 'This invoice has a payment applied. Move it to another open invoice for this customer, or leave it as unapplied credit.',
                'needs_payment_choice': True,
                'open_invoices': [
                    {'id': row.get('id'), 'number': row.get('number'), 'balance': invoice_balance(row, load_payments())}
                    for row in load_invoices()
                    if row.get('id') != document.get('id')
                    and not row.get('voided')
                    and document_type(row) == 'invoice'
                    and row.get('customer_id') == document.get('customer_id')
                    and str(row.get('currency') or 'usd').lower() == str(document.get('currency') or 'usd').lower()
                    and invoice_balance(row, load_payments()) > 0.009
                ],
            }), 409
        snapshot = json.loads(json.dumps(load_payments()))
        if disposition == 'credit':
            _drop_invoice_allocations(document)
            logger.info('Left the payment on %s as unapplied credit before voiding.', document.get('number'))
        else:
            target = next((row for row in load_invoices() if row.get('id') == data.get('target_invoice_id')), None)
            if not target or target.get('voided') or target.get('customer_id') != document.get('customer_id'):
                return json_error('Choose an open invoice for the same customer.', 400)
            if str(target.get('currency') or 'usd').lower() != str(document.get('currency') or 'usd').lower():
                return json_error('Choose an invoice in the same currency.', 400)
            logger.info('Moving the payment from %s to %s before voiding.', document.get('number'), target.get('number'))
            _move_invoice_allocations(document, target)
        import quickbooks
        for payment in load_payments():
            if payment.get('voided') or not payment.get('qbo_id'):
                continue
            if payment.get('id') not in {row.get('id') for row in snapshot}:
                continue
            touched = any(
                row.get('target_type') == 'invoice' and row.get('target_id') == document.get('id')
                for row in next(item for item in snapshot if item.get('id') == payment.get('id')).get('allocations') or []
            )
            if not touched:
                continue
            updated = quickbooks.push_payment(payment, force_update=True)
            if not updated:
                save_payments(snapshot)
                return json_error(
                    payment.get('qbo_error') or 'QuickBooks did not update the payment, so the invoice was not voided.',
                    400,
                )
        if document.get('qbo_id'):
            ok, message = quickbooks.void_unlinked_invoice(document.get('qbo_id'), '0')
            if not ok:
                save_payments(snapshot)
                for payment in snapshot:
                    if payment.get('qbo_id'):
                        quickbooks.push_payment(payment, force_update=True)
                return json_error(message or 'The invoice was not voided because a payment is still linked in QuickBooks.', 400)
            qbo_voided = True
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    document['voided'] = True
    document['void_reason'] = reason
    document['voided_by'] = user.get('email') or ''
    document['voided_at'] = now
    audit = list(document.get('audit') or [])
    audit.append(_audit(user, 'voided', reason))
    document['audit'] = audit
    payments = load_payments()
    if document_type(document) == 'credit_note':
        for payment in payments:
            if payment.get('credit_note_id') == document.get('id') and not payment.get('voided'):
                payment['voided'] = True
                payment['void_reason'] = reason
                payment['voided_by'] = user.get('email') or ''
                payment['voided_at'] = now
        for application in document.get('applications') or []:
            application['voided'] = True
    else:
        for note in invoices:
            if document_type(note) != 'credit_note':
                continue
            for application in note.get('applications') or []:
                if application.get('invoice_id') == document.get('id') and not application.get('voided'):
                    application['voided'] = True
                    payment_id = application.get('payment_id')
                    payment = next((row for row in payments if row.get('id') == payment_id), None)
                    if payment and not payment.get('voided'):
                        payment['voided'] = True
                        payment['void_reason'] = reason
                        payment['voided_at'] = now
    for index, row in enumerate(invoices):
        if row.get('id') == document.get('id'):
            invoices[index] = document
    save_invoices(invoices)
    save_payments(payments)
    _refresh_invoice_statuses(payments)
    fresh = next(row for row in load_invoices() if row.get('id') == invoice_id)
    if not qbo_voided:
        _qbo('void_document', fresh)
    return jsonify(_present_invoice(fresh, load_payments()))


@app.route('/api/invoices/<int:invoice_id>/quickbooks', methods=['POST'])
@module_required('invoices')
def send_invoice_to_quickbooks(invoice_id):
    """Post one ERP invoice to the QuickBooks company that should hold it."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can send an invoice to QuickBooks.', 403)
    invoice = next((row for row in load_invoices() if row.get('id') == invoice_id), None)
    if not invoice:
        return json_error('Not found', 404)
    import quickbooks
    if invoice.get('voided'):
        quickbooks.void_document(invoice)
    else:
        quickbooks.push_document_id(invoice_id)
    fresh = next(row for row in load_invoices() if row.get('id') == invoice_id)
    return jsonify(_present_invoice(fresh, load_payments()))


@app.route('/api/invoices/<int:invoice_id>/packing-lists/reread', methods=['POST'])
@module_required('invoices')
def reread_invoice_packing_lists(invoice_id):
    """Re-parse saved packing lists and store the printed figures. The invoice itself is not changed."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can re-read packing lists.', 403)
    invoice = next((row for row in load_invoices() if row.get('id') == invoice_id), None)
    if not invoice:
        return json_error('Not found', 404)
    number = invoice.get('number')
    qbo_id = invoice.get('qbo_id')
    order = next((row for row in load_orders() if row.get('id') == invoice.get('order_id')), None)
    if not order:
        return json_error('The order for this invoice was not found.', 404)
    measured = [
        _measured_packing_list(entry, order.get('id'), force=True)
        for entry in order.get('packing_lists') or []
        if entry.get('current', True)
    ]
    _store_packing_measures(order.get('id'), measured, replace=True)
    notes = []
    for row in measured:
        notes.append({
            'number': row.get('number') or '',
            'status': row.get('measure_status') or '',
            'error': row.get('measure_error') or '',
            'weight': row.get('weight'),
            'weight_unit': row.get('weight_unit') or '',
            'total_pcs': row.get('total_pcs'),
            'total_sqft': row.get('total_sqft'),
        })
    fresh = next(row for row in load_invoices() if row.get('id') == invoice_id)
    if fresh.get('number') != number or fresh.get('qbo_id') != qbo_id:
        return json_error('Re-reading packing lists must not change the invoice.', 500)
    view = _present_invoice(fresh, load_payments())
    view['reread'] = notes
    return jsonify(view)


@app.route('/api/invoices/<int:invoice_id>', methods=['GET'])
@module_required('invoices')
def get_invoice(invoice_id):
    user = current_user()
    invoice = next((row for row in _invoices_visible(user) if row.get('id') == invoice_id), None)
    if not invoice:
        return json_error('Not found', 404)
    return jsonify(_present_invoice(invoice, load_payments()))


@app.route('/api/invoices/<int:invoice_id>/pdf', methods=['GET'])
@module_required('invoices')
def invoice_pdf(invoice_id):
    user = current_user()
    invoice = next((row for row in _invoices_visible(user) if row.get('id') == invoice_id), None)
    if not invoice:
        return json_error('Not found', 404)
    view = _present_invoice(invoice, load_payments())
    return _render_invoice_pdf(view)


def _render_invoice_pdf(invoice):
    if (invoice or {}).get('combined_intercompany'):
        import broker_invoice
        payload = broker_invoice.pdf_bytes(invoice)
        filename = f"{invoice.get('number') or 'invoice'}.pdf"
        return send_file(BytesIO(payload), mimetype='application/pdf', as_attachment=True, download_name=filename)
    from xml.sax.saxutils import escape
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, HRFlowable, Image
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    import documents

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=letter,
        leftMargin=0.6 * inch, rightMargin=0.6 * inch,
        topMargin=0.55 * inch, bottomMargin=0.55 * inch,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('InvTitle', parent=styles['Normal'], fontSize=14, fontName='Helvetica-Bold', alignment=1)
    small_style = ParagraphStyle('InvSmall', parent=styles['Normal'], fontSize=8, leading=10)
    cell_style = ParagraphStyle('InvCell', parent=styles['Normal'], fontSize=8, leading=11)
    from reportlab.lib.enums import TA_RIGHT
    num_style = ParagraphStyle('InvNum', parent=cell_style, alignment=TA_RIGHT)
    head_left = ParagraphStyle('InvHeadL', parent=styles['Normal'], fontSize=8, leading=10, fontName='Helvetica-Bold', textColor=colors.black)
    head_right = ParagraphStyle('InvHeadR', parent=head_left, alignment=TA_RIGHT)
    label_style = ParagraphStyle('InvLabel', parent=styles['Normal'], fontSize=9, leading=12)
    money_style = ParagraphStyle('InvMoney', parent=cell_style, alignment=TA_RIGHT)
    money_bold = ParagraphStyle('InvMoneyBold', parent=money_style, fontName='Helvetica-Bold')
    label_bold = ParagraphStyle('InvLabelBold', parent=cell_style, fontName='Helvetica-Bold')
    logo_path = 'logo.png' if os.path.exists('logo.png') else None
    logo = Image(logo_path, width=1.2 * inch, height=0.8 * inch) if logo_path else Paragraph(
        '<font color="#C41E3A" size="18"><b>ORA</b></font><br/><font size="10">GLASS</font>', small_style,
    )
    currency = str(invoice.get('currency') or 'usd').upper()
    header = [[
        logo,
        Paragraph(
            f"<b>{'Credit Note' if document_type(invoice) == 'credit_note' else 'Invoice'}</b>"
            + '<br/><font size="8">' + documents.header_address_block({
                'issuer': invoice.get('issuer'),
                'kind': invoice.get('kind'),
                'currency': invoice.get('currency'),
                'seller_gst_number': invoice.get('seller_gst_number') or '',
                'omit_issuer_address': True,
            }) + '</font>',
            title_style,
        ),
        Paragraph(
            f"<font size='8'><b>{escape(invoice.get('number') or '')}</b><br/>"
            f"Invoice date: {escape(invoice.get('invoice_date') or '')}<br/>"
            f"Due: {escape(invoice.get('due_date') or '')}<br/>"
            f"Terms: {escape(invoice.get('payment_terms') or 'Net 30')}</font>",
            small_style,
        ),
    ]]
    elements = []
    header_table = Table(header, colWidths=[1.5 * inch, 3.2 * inch, 2.6 * inch])
    header_table.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    elements.append(header_table)
    elements.append(Spacer(1, 8))
    elements.append(HRFlowable(width='100%', thickness=1, color=colors.black))
    elements.append(Spacer(1, 8))
    party = invoice.get('party') or documents.invoice_party(invoice)
    if party:
        party_html = []
        for row in party:
            text = escape(row.get('text') or '')
            if row.get('key') == 'customer':
                text = f'<b>Customer:</b> {text}'
            elif row.get('key') == 'project':
                text = f'<b>{text}</b>' if text.startswith('Project:') else f'<b>Project:</b> {text}'
            party_html.append(text)
        elements.append(Paragraph('<br/>'.join(party_html), label_style))
    shipment_bits = []
    if invoice.get('shipment_number') or invoice.get('shipment_rack') or invoice.get('truck_plate'):
        shipment_bits.append(
            f"<b>Shipment:</b> {escape(invoice.get('shipment_number') or '')}"
            f" &nbsp; <b>Ship date:</b> {escape(invoice.get('shipment_date') or '')}"
            f" &nbsp; <b>Rack:</b> {escape(invoice.get('shipment_rack') or '')}"
            f" &nbsp; <b>Truck:</b> {escape(invoice.get('truck_plate') or '')}"
        )
    note = _printed_shipment_note(invoice.get('shipment_notes'))
    if note:
        shipment_bits.append(f"<b>Notes:</b> {escape(note)}")
    packing = invoice.get('packing') or {}
    customs = invoice.get('customs') or {}
    shipment = packing.get('shipment') or {}
    if shipment_bits:
        elements.append(Paragraph('<br/>'.join(shipment_bits), label_style))
    table_rows = list(shipment.get('rows') or [])
    total = shipment.get('total') or {}
    if table_rows:
        def ship_num(text, bold=False):
            shown = escape(str(text if text is not None else ''))
            if bold:
                shown = f'<b>{shown}</b>'
            return Paragraph(shown, num_style)

        head = [
            Paragraph('Packing list', head_left),
            Paragraph('Racks', head_right),
            Paragraph('Pcs', head_right),
            Paragraph('Sq ft', head_right),
            Paragraph('Weight (lb)', head_right),
        ]
        body = [head]
        for row in table_rows:
            body.append([
                Paragraph(escape(row.get('number') or ''), cell_style),
                ship_num(row.get('racks')),
                ship_num(row.get('pcs')),
                ship_num(row.get('sqft')),
                ship_num(row.get('weight')),
            ])
        body.append([
            Paragraph('<b>Total</b>', cell_style),
            ship_num(total.get('racks'), bold=True),
            ship_num(total.get('pcs'), bold=True),
            ship_num(total.get('sqft'), bold=True),
            ship_num(total.get('weight'), bold=True),
        ])
        shipment_table = Table(body, colWidths=[1.8 * inch, 1.6 * inch, 1.1 * inch, 1.3 * inch, 1.5 * inch])
        shipment_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f5f5f5')),
            ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#dddddd')),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (-1, -1), 4),
            ('RIGHTPADDING', (0, 0), (-1, -1), 4),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]))
        elements.append(Spacer(1, 10))
        elements.append(Paragraph('<b>Shipment</b>', label_style))
        elements.append(Spacer(1, 4))
        elements.append(shipment_table)
        elements.append(Spacer(1, 8))
    extra_lines = []
    if customs.get('hts'):
        extra_lines.append(f"HTS {escape(customs.get('hts'))}")
    if customs.get('origin'):
        extra_lines.append(f"Origin: {escape(customs.get('origin'))}")
    if invoice.get('tax_label') and not invoice.get('tax_lines'):
        extra_lines.append(f"<b>Tax:</b> {escape(invoice.get('tax_label'))}")
    if extra_lines:
        elements.append(Paragraph('<br/>'.join(extra_lines), label_style))
    if document_type(invoice) == 'credit_note' and invoice.get('reason'):
        elements.append(Paragraph(f"<b>Reason:</b> {escape(invoice.get('reason') or '')}", label_style))
    if invoice.get('tax_free'):
        elements.append(Paragraph('Tax-free subtotal. No tax is added on this document.', label_style))
    elements.append(Spacer(1, 10))
    igu_lines = invoice.get('igu_lines')
    service_lines = invoice.get('service_lines')
    if igu_lines is None or service_lines is None:
        igu_lines, service_lines = documents.split_invoice_lines(invoice)

    def line_table(rows):
        data = [[
            Paragraph('Item', head_left),
            Paragraph('Qty', head_right),
            Paragraph(currency, head_right),
        ]]
        for item in rows:
            quantity = item.get('display_qty')
            if quantity in (None, ''):
                quantity = documents.line_quantity(item)
            data.append([
                Paragraph(_item_description(item), cell_style),
                Paragraph(escape(str(quantity)), num_style),
                Paragraph(documents.format_invoice_money(item.get('total')), num_style),
            ])
        table = Table(data, colWidths=[5.2 * inch, 0.8 * inch, 1.3 * inch])
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f5f5f5')),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#dddddd')),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 4),
            ('RIGHTPADDING', (0, 0), (-1, -1), 4),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]))
        return table

    elements.append(line_table(igu_lines or []))
    if service_lines:
        elements.append(Spacer(1, 10))
        elements.append(Paragraph('<b>Services</b>', label_style))
        elements.append(Spacer(1, 4))
        elements.append(line_table(service_lines))
    elements.append(Spacer(1, 10))
    summary_data = []
    grand_at = None
    for index, row in enumerate(invoice.get('summary') or documents.invoice_summary(invoice)):
        role = row.get('role') or ''
        emphasis = role in {'grand', 'due'}
        label_paragraph = Paragraph(escape(row.get('label') or ''), label_bold if emphasis else cell_style)
        amount_paragraph = Paragraph(documents.format_invoice_money(row.get('amount')), money_bold if emphasis else money_style)
        summary_data.append([label_paragraph, amount_paragraph])
        if role == 'grand':
            grand_at = index
    summary_table = Table(summary_data, colWidths=[6.0 * inch, 1.3 * inch])
    summary_style = [
        ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 2),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 1),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
    ]
    if grand_at is not None:
        summary_style.append(('LINEABOVE', (0, grand_at), (-1, grand_at), 0.6, colors.black))
    summary_table.setStyle(TableStyle(summary_style))
    elements.append(summary_table)
    elements.append(Spacer(1, 16))
    elements.append(Paragraph('<font size="7">Ora Glass Inc Terms And Conditions of Sale apply.</font>', small_style))
    doc.build(elements)
    buffer.seek(0)
    filename = f"{invoice.get('number') or 'invoice'}.pdf"
    return send_file(buffer, mimetype='application/pdf', as_attachment=True, download_name=filename)


def _present_payment(payment):
    view = dict(payment)
    view['unallocated'] = unallocated_amount(payment)
    view['allocated'] = round(money(payment.get('amount')) - view['unallocated'], 2) if not payment.get('voided') else 0
    view['qbo_id'] = str(payment.get('qbo_id') or '')
    view['qbo_sync'] = payment.get('qbo_sync') or ''
    view['qbo_error'] = payment.get('qbo_error') or ''
    if not view['qbo_id'] and not view['qbo_sync']:
        import quickbooks
        with quickbooks.connection_scope(quickbooks._payment_connection(payment)):
            link = quickbooks.find_link('payment', erp_id=payment.get('id'))
        if link and link.get('qbo_id'):
            view['qbo_id'] = str(link.get('qbo_id'))
            view['qbo_sync'] = 'synced'
    if not view['qbo_sync']:
        view['qbo_sync'] = 'synced' if view.get('qbo_id') else 'not_sent'
    view['qbo_sync_label'] = {
        'synced': 'Synced',
        'error': 'Not sent',
        'not_connected': 'Not connected',
        'voided': 'Voided in QuickBooks',
    }.get(view['qbo_sync'], 'Not sent')
    stored_issuer = str(payment.get('issuer') or '').lower()
    issuer = stored_issuer if stored_issuer in {'us', 'ca'} else (
        'ca' if str(payment.get('currency') or '').lower() == 'cad' else 'us'
    )
    view['issuer'] = issuer
    import quickbooks
    view['qbo_settings_url'] = quickbooks.settings_url(view['qbo_error'], issuer) if view['qbo_error'] else ''
    return view


def _fresh_payment(payment_id):
    return next(row for row in load_payments() if row.get('id') == payment_id)


def _posted_payment_amount(value):
    """Accept 24534.36 and the formatted amount shown on the page, such as $24,534.36."""
    text = str(value or '').strip()
    for token in ('USD', 'CAD', 'usd', 'cad', '$', ',', ' '):
        text = text.replace(token, '')
    if not text:
        return 0.0
    return money(text)


def _payment_issuer(currency):
    return 'ca' if currency == 'cad' else 'us'


def _company_for_unallocated_payment(customer, currency, requested_issuer):
    """A payment with no invoices still has to land on one company account."""
    import customer_accounts
    if customer.get('books_entity') == 'ca':
        if str(currency or '').lower() != 'usd':
            return None, 'Ora Glass (Canada) Inc is billed in USD by Ora Glass Inc.'
        if requested_issuer in {'', 'us'}:
            return 'us', None
        return None, 'That invoice belongs to the other Ora Glass company.'
    if requested_issuer in customer_accounts.ENTITIES:
        _row, error = customer_accounts.require_account(customer, requested_issuer, currency)
        if error:
            return None, error
        return requested_issuer, None
    customer_accounts.ensure_accounts(customer)
    matches = [
        entity for entity in customer_accounts.ENTITIES
        if str((customer_accounts.account(customer, entity) or {}).get('currency') or '').lower() == currency
    ]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        return None, 'Choose the Ora Glass company this payment belongs to, or tick the invoices it covers.'
    issuer = _payment_issuer(currency)
    _row, error = customer_accounts.require_account(customer, issuer, currency)
    if error:
        return None, error
    return issuer, None


def _allocations_for_invoices(customer_id, currency, invoice_ids, amount, payments, invoices, issuer=None):
    """Turn a tick order into payment lines. Each invoice receives at most its open balance.

    The company is the invoices' issuer. Every ticked invoice has to belong to that
    same company. A partly covered invoice keeps whatever balance is left.
    """
    import customer_accounts
    if not isinstance(invoice_ids, list) or not invoice_ids:
        return None, 'Choose at least one invoice.', None
    seen = []
    rows = []
    companies = []
    for raw in invoice_ids:
        try:
            invoice_id = int(raw)
        except (TypeError, ValueError):
            return None, 'Choose invoices from the list.', None
        if invoice_id in seen:
            return None, 'Each invoice can only be selected once.', None
        seen.append(invoice_id)
        invoice = next((row for row in invoices if row.get('id') == invoice_id), None)
        if not invoice or invoice.get('customer_id') != customer_id or document_type(invoice) != 'invoice':
            return None, 'Unknown invoice for this customer.', None
        if invoice.get('voided'):
            return None, 'A voided invoice cannot take a payment.', None
        if str(invoice.get('currency') or 'usd').lower() != currency:
            return None, 'The invoice currency does not match the payment.', None
        company = customer_accounts.document_entity(invoice)
        if issuer and company != issuer:
            return None, 'That invoice belongs to the other Ora Glass company.', None
        companies.append(company)
        balance = invoice_balance(invoice, payments)
        if balance <= 0.009:
            return None, 'That invoice is already paid.', None
        rows.append({'id': invoice_id, 'balance': balance})
    if len(set(companies)) != 1:
        return None, (
            'Those invoices belong to more than one Ora Glass company. '
            'Record a separate payment for each company.'
        ), None
    plan = spread_payment(amount, rows)
    additions = [
        {'target_type': 'invoice', 'target_id': row['id'], 'amount': row['applied']}
        for row in plan['applications'] if row['applied'] > 0.009
    ]
    if not additions:
        return None, 'None of the selected invoices can take this payment.', None
    return additions, None, companies[0]


@app.route('/api/payments', methods=['GET'])
@login_required
def get_payments():
    user = current_user()
    if not _can_view_books(user):
        return json_error('Access denied', 403)
    customer_id, error = _scoped_customer_id(user, request.args.get('customer_id'))
    if user.get('role') == 'customer':
        rows = [row for row in load_payments() if row.get('customer_id') == user.get('customer_id')]
    else:
        if error and customer_id is None and clean_text(request.args.get('customer_id'), 80):
            return json_error(error, 400)
        requested = clean_text(request.args.get('customer_id'), 80)
        rows = load_payments()
        if requested:
            rows = [row for row in rows if row.get('customer_id') == requested]
    issuer = clean_text(request.args.get('issuer'), 8).lower()
    rows = [_present_payment(row) for row in rows]
    if issuer in {'us', 'ca'}:
        rows = [row for row in rows if (row.get('issuer') or 'us') == issuer]
    rows.sort(key=lambda row: row.get('id') or 0, reverse=True)
    return jsonify(rows)


@app.route('/api/payments', methods=['POST'])
@login_required
def record_payment():
    user = current_user()
    if not can_record_payments(user):
        return json_error('You do not have permission to record payments.', 403)
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    customer_id = clean_text(data.get('customer_id'), 80)
    customer = load_customers().get(customer_id or '')
    if not customer:
        return json_error('Unknown customer.', 400)
    amount = _posted_payment_amount(data.get('amount'))
    if amount <= 0:
        return json_error('Amount must be greater than zero.', 400)
    currency = clean_text(data.get('currency'), 8).lower()
    if currency not in CURRENCIES:
        return json_error('Currency must be USD or CAD.', 400)
    method = clean_text(data.get('method'), 20).lower()
    if method not in PAYMENT_METHODS:
        return json_error('Unknown payment method.', 400)
    paid_on = clean_text(data.get('date'), 10)
    if not paid_on:
        paid_on = datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat()
    elif not re.fullmatch(r'\d{4}-\d{2}-\d{2}', paid_on):
        return json_error('Payment date is required.', 400)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    invoice_ids = data.get('invoice_ids')
    requested_issuer = clean_text(data.get('issuer'), 8).lower()
    additions = []
    if invoice_ids not in (None, []):
        additions, error, payment_entity = _allocations_for_invoices(
            customer_id, currency, invoice_ids, amount, load_payments(), load_invoices(),
            issuer=requested_issuer if requested_issuer in {'us', 'ca'} else None,
        )
        if error:
            return json_error(error, 400)
    else:
        payment_entity, error = _company_for_unallocated_payment(customer, currency, requested_issuer)
        if error:
            return json_error(error, 400)
    for item in additions:
        item['at'] = now
        item['user'] = user.get('email') or ''
    log = [{
        'at': now,
        'user': user.get('email') or '',
        'action': 'recorded',
        'amount': amount,
        'currency': currency,
    }]
    if additions:
        log.append({
            'at': now,
            'user': user.get('email') or '',
            'action': 'allocated',
            'allocations': [
                {'target_type': 'invoice', 'target_id': item['target_id'], 'amount': item['amount']}
                for item in additions
            ],
        })
    stored = append_payment({
        'customer_id': customer_id,
        'company': customer.get('name') or '',
        'date': paid_on,
        'amount': amount,
        'currency': currency,
        'issuer': payment_entity,
        'method': method,
        'reference': clean_text(data.get('reference'), 80),
        'notes': clean_text(data.get('notes'), 500),
        'voided': False,
        'allocations': additions,
        'recorded_by': user.get('email') or '',
        'recorded_at': now,
        'log': log,
    })
    if additions:
        _refresh_invoice_statuses(load_payments())
    _qbo('push_payment', stored)
    return jsonify(_present_payment(_fresh_payment(stored.get('id'))))


@app.route('/api/payments/quickbooks', methods=['POST'])
@module_required('invoices')
def send_unsynced_payments():
    """Post every payment that has never reached QuickBooks."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can send payments to QuickBooks.', 403)
    import quickbooks
    ids = [
        row.get('id') for row in load_payments()
        if row.get('id') and not row.get('voided') and not row.get('qbo_origin')
        and not row.get('qbo_id') and row.get('qbo_sync') != 'synced'
    ]
    for payment_id in ids:
        quickbooks.push_payment(_fresh_payment(payment_id))
    fresh = [_present_payment(row) for row in load_payments() if row.get('id') in ids]
    return jsonify({'count': len(fresh), 'payments': fresh})


@app.route('/api/payments/<int:payment_id>/quickbooks', methods=['POST'])
@module_required('invoices')
def send_payment_to_quickbooks(payment_id):
    """Post one ERP payment to the QuickBooks company that should hold it."""
    user = current_user()
    if user.get('role') != 'admin':
        return json_error('Only an administrator can send payments to QuickBooks.', 403)
    payment = next((row for row in load_payments() if row.get('id') == payment_id), None)
    if not payment:
        return json_error('Not found', 404)
    if payment.get('voided'):
        return json_error('A voided payment is not sent to QuickBooks.', 400)
    import quickbooks
    quickbooks.push_payment(payment)
    return jsonify(_present_payment(_fresh_payment(payment_id)))


@app.route('/api/payments/<int:payment_id>/allocations', methods=['POST'])
@login_required
def allocate_payment(payment_id):
    user = current_user()
    if not can_record_payments(user):
        return json_error('You do not have permission to record payments.', 403)
    data = json_body() or {}
    requested = data.get('allocations')
    invoice_ids = data.get('invoice_ids')
    if invoice_ids not in (None, []) and requested:
        return json_error('Choose invoices or enter allocations, not both.', 400)
    if invoice_ids in (None, []) and (not isinstance(requested, list) or not requested):
        return json_error('Choose at least one invoice.', 400)
    payments = load_payments()
    payment = next((row for row in payments if row.get('id') == payment_id), None)
    if not payment:
        return json_error('Not found', 404)
    if payment.get('voided'):
        return json_error('A voided payment cannot be allocated.', 400)
    room = unallocated_amount(payment)
    if invoice_ids not in (None, []):
        stored_issuer = str(payment.get('issuer') or '').lower()
        payment_issuer = stored_issuer if stored_issuer in {'us', 'ca'} else _payment_issuer(payment.get('currency'))
        additions, error, _company = _allocations_for_invoices(
            payment.get('customer_id'), payment.get('currency'), invoice_ids, room, payments, load_invoices(),
            issuer=payment_issuer,
        )
        if error:
            return json_error(error, 400)
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        for item in additions:
            item['at'] = now
            item['user'] = user.get('email') or ''
        payment['allocations'] = list(payment.get('allocations') or []) + additions
        log = list(payment.get('log') or [])
        log.append({
            'at': now,
            'user': user.get('email') or '',
            'action': 'allocated',
            'allocations': [
                {'target_type': 'invoice', 'target_id': item['target_id'], 'amount': item['amount']}
                for item in additions
            ],
        })
        payment['log'] = log
        for index, row in enumerate(payments):
            if row.get('id') == payment_id:
                payments[index] = payment
        save_payments(payments)
        _refresh_invoice_statuses(payments)
        _qbo('push_payment', payment, True)
        return jsonify(_present_payment(_fresh_payment(payment_id)))
    additions = []
    for row in requested:
        if not isinstance(row, dict):
            return json_error('Each allocation needs a target and an amount.', 400)
        target_type = clean_text(row.get('target_type'), 20)
        if target_type not in {'order', 'invoice'}:
            return json_error('Allocate to an order or an invoice.', 400)
        try:
            target_id = int(row.get('target_id'))
            amount = money(row.get('amount'))
        except (TypeError, ValueError):
            return json_error('Each allocation needs a target and an amount.', 400)
        if amount <= 0:
            return json_error('Allocation amounts must be greater than zero.', 400)
        additions.append({'target_type': target_type, 'target_id': target_id, 'amount': amount})
    if round(sum(item['amount'] for item in additions), 2) - room > 0.009:
        return json_error('That allocates more than the unallocated balance.', 400)
    orders = load_orders()
    invoices = load_invoices()
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    pending = {}
    for item in additions:
        if item['target_type'] == 'order':
            order = next((row for row in orders if row.get('id') == item['target_id']), None)
            if not order or order.get('customer_id') != payment.get('customer_id'):
                return json_error('Unknown order for this customer.', 400)
            if str(order.get('currency') or 'usd').lower() != payment.get('currency'):
                return json_error('The order currency does not match the payment.', 400)
            if order_status(order) == 'delivered' or order.get('invoice_id'):
                return json_error('Allocate a delivered order through its invoice.', 400)
            covered = allocated_to_target(payments, payment.get('customer_id'), payment.get('currency'), 'order', order.get('id'))
            covered += pending.get(('order', order.get('id')), 0)
            if covered + item['amount'] - money(order.get('total')) > 0.009:
                return json_error('That is more than the order total.', 400)
            pending[('order', order.get('id'))] = pending.get(('order', order.get('id')), 0) + item['amount']
        else:
            invoice = next((row for row in invoices if row.get('id') == item['target_id']), None)
            if not invoice or invoice.get('customer_id') != payment.get('customer_id'):
                return json_error('Unknown invoice for this customer.', 400)
            if str(invoice.get('currency') or 'usd').lower() != payment.get('currency'):
                return json_error('The invoice currency does not match the payment.', 400)
            balance = invoice_balance(invoice, payments) - pending.get(('invoice', invoice.get('id')), 0)
            if item['amount'] - balance > 0.009:
                return json_error('That is more than the invoice balance.', 400)
            pending[('invoice', invoice.get('id'))] = pending.get(('invoice', invoice.get('id')), 0) + item['amount']
        item['at'] = now
        item['user'] = user.get('email') or ''
    payment['allocations'] = list(payment.get('allocations') or []) + additions
    log = list(payment.get('log') or [])
    log.append({
        'at': now,
        'user': user.get('email') or '',
        'action': 'allocated',
        'allocations': [{'target_type': item['target_type'], 'target_id': item['target_id'], 'amount': item['amount']} for item in additions],
    })
    payment['log'] = log
    for index, row in enumerate(payments):
        if row.get('id') == payment_id:
            payments[index] = payment
    save_payments(payments)
    _refresh_invoice_statuses(payments)
    _qbo('push_payment', payment, True)
    return jsonify(_present_payment(_fresh_payment(payment_id)))


def _refresh_invoice_statuses(payments):
    invoices = load_invoices()
    changed = False
    for invoice in invoices:
        status = invoice_status(invoice, payments)
        balance = invoice_balance(invoice, payments)
        if invoice.get('status') != status or money(invoice.get('balance')) != balance:
            invoice['status'] = status
            invoice['balance'] = balance
            changed = True
    if changed:
        save_invoices(invoices)


@app.route('/api/payments/<int:payment_id>/void', methods=['POST'])
@login_required
def void_payment(payment_id):
    user = current_user()
    if not can_record_payments(user):
        return json_error('You do not have permission to record payments.', 403)
    data = json_body() or {}
    reason = clean_text(data.get('reason'), 300)
    if not reason:
        return json_error('A void reason is required.', 400)
    payments = load_payments()
    payment = next((row for row in payments if row.get('id') == payment_id), None)
    if not payment:
        return json_error('Not found', 404)
    if payment.get('voided'):
        return json_error('This payment is already void.', 400)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    payment['voided'] = True
    payment['void_reason'] = reason
    payment['voided_by'] = user.get('email') or ''
    payment['voided_at'] = now
    log = list(payment.get('log') or [])
    log.append({'at': now, 'user': user.get('email') or '', 'action': 'voided', 'reason': reason})
    payment['log'] = log
    for index, row in enumerate(payments):
        if row.get('id') == payment_id:
            payments[index] = payment
    save_payments(payments)
    _refresh_invoice_statuses(payments)
    _qbo('void_payment', payment)
    return jsonify(_present_payment(payment))


@app.route('/api/credit', methods=['GET'])
@login_required
def get_credit():
    user = current_user()
    if not _can_view_books(user) and not user_has_module(user, 'orders'):
        return json_error('Access denied', 403)
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id')
    else:
        customer_id = clean_text(request.args.get('customer_id'), 80)
        if not customer_id:
            return json_error('Choose a customer.', 400)
    customer = load_customers().get(customer_id or '')
    if not customer:
        return json_error('Unknown customer.', 404)
    if user.get('role') == 'customer' and customer_id != user.get('customer_id'):
        return json_error('Access denied', 403)
    requested_currency = clean_text(request.args.get('currency'), 8).lower()
    if requested_currency and requested_currency not in CURRENCIES:
        return json_error('Currency must be USD or CAD.', 400)
    return jsonify(_credit_body(
        customer, load_orders(), load_invoices(), load_payments(), requested_currency, user,
    ))


def _credit_body(customer, orders, invoices, payments, requested_currency='', user=None):
    customer_id = customer.get('id')
    preferred = str(customer.get('credit_currency') or 'usd').lower()
    if preferred not in CURRENCIES:
        preferred = 'usd'
    if requested_currency:
        currency = requested_currency
    else:
        other = 'cad' if preferred == 'usd' else 'usd'

        def _books_active(code):
            receivables = open_receivables(customer_id, code, orders, invoices, payments)
            unallocated = unallocated_credit(payments, customer_id, code)
            return receivables > 0.009 or unallocated > 0.009

        currency = other if not _books_active(preferred) and _books_active(other) else preferred
    available, limit, receivables = available_credit(customer, currency, orders, invoices, payments)
    credit_currency = str(customer.get('credit_currency') or 'usd').lower()
    return {
        'customer_id': customer_id,
        'company': customer.get('name') or '',
        'credit_limit': limit if credit_currency == currency else money(customer.get('credit_limit') or 0),
        'credit_currency': credit_currency,
        'currency': currency,
        'open_receivables': receivables,
        'available_credit': available,
        'unallocated_payments': unallocated_credit(payments, customer_id, currency),
        'unapplied_credits': unapplied_credits(invoices, customer_id, currency),
        'balance': round(receivables - unapplied_credits(invoices, customer_id, currency), 2),
        'by_currency': _credit_books(customer, orders, invoices, payments),
        'by_account': _account_rows(customer, orders, invoices, payments),
        'cards_all_time': True,
        'read_only': (user or {}).get('role') == 'customer' or not can_record_payments(user or {}),
    }


def _credit_books(customer, orders, invoices, payments):
    """Open balances in each currency. The issuing company does not matter."""
    books = []
    for code in ('usd', 'cad'):
        available, limit, receivables = available_credit(customer, code, orders, invoices, payments)
        unallocated = unallocated_credit(payments, customer.get('id'), code)
        credits = unapplied_credits(invoices, customer.get('id'), code)
        books.append({
            'currency': code,
            'credit_limit': limit,
            'open_receivables': receivables,
            'available_credit': available,
            'unallocated_payments': unallocated,
            'unapplied_credits': credits,
            'balance': round(receivables - credits, 2),
        })
    return books


def _in_date_range(day, date_from, date_to):
    day = str(day or '')[:10]
    if not date_from and not date_to:
        return True
    if not day:
        return False
    if date_from and day < date_from:
        return False
    if date_to and day > date_to:
        return False
    return True


def _order_invoice_split(order, invoices):
    """Customer invoices in the order's currency. Intercompany bills are a different company."""
    currency = str(order.get('currency') or 'usd').lower()
    total = money(order.get('total'))
    invoiced = 0.0
    for invoice in invoices or []:
        if invoice.get('voided') or document_type(invoice) != 'invoice':
            continue
        if invoice.get('order_id') != order.get('id'):
            continue
        if (invoice.get('kind') or 'customer') == 'intercompany':
            continue
        if str(invoice.get('currency') or 'usd').lower() != currency:
            continue
        invoiced += money(invoice.get('total'))
    invoiced = round(invoiced, 2)
    return invoiced, round(max(0.0, total - invoiced), 2)


@app.route('/api/financial', methods=['GET'])
@module_required('financial')
def financial_overview():
    """All-time credit cards, plus payments, invoices, and orders in the requested dates."""
    user = current_user()
    if user.get('role') == 'customer':
        customer_id = user.get('customer_id') or ''
        requested = clean_text(request.args.get('customer_id'), 80)
        if not customer_id or (requested and requested != customer_id):
            return json_error('Access denied', 403)
    else:
        customer_id = clean_text(request.args.get('customer_id'), 80)
        if not customer_id:
            return json_error('Choose a customer.', 400)
    reconcile_duplicate_customers()
    customer = load_customers().get(customer_id or '')
    if not customer:
        return json_error('Unknown customer.', 404)
    date_from = _query_date('from')
    date_to = _query_date('to')
    issuer = clean_text(request.args.get('issuer'), 8).lower()
    if issuer not in {'us', 'ca'}:
        issuer = ''
    orders = [row for row in load_orders() if isinstance(row, dict)]
    invoices = [row for row in load_invoices() if isinstance(row, dict)]
    payments = [row for row in load_payments() if isinstance(row, dict)]
    credit = _credit_body(customer, orders, invoices, payments, '', user)
    if issuer:
        credit['by_account'] = [
            row for row in (credit.get('by_account') or []) if row.get('entity') == issuer
        ]
    pay_rows = []
    for row in payments:
        if row.get('customer_id') != customer_id:
            continue
        if not _in_date_range(row.get('date'), date_from, date_to):
            continue
        shown_payment = _present_payment(row)
        if issuer and (shown_payment.get('issuer') or 'us') != issuer:
            continue
        pay_rows.append(shown_payment)
    pay_rows.sort(key=lambda row: (str(row.get('date') or ''), row.get('id') or 0), reverse=True)
    invoice_rows = []
    for row in invoices:
        if row.get('customer_id') != customer_id or document_type(row) != 'invoice':
            continue
        if not _in_date_range(row.get('invoice_date'), date_from, date_to):
            continue
        if issuer and (row.get('issuer') or 'us') != issuer:
            continue
        shown = _present_invoice(row, payments)
        invoice_rows.append({
            'id': shown.get('id'),
            'number': shown.get('number') or '',
            'invoice_date': shown.get('invoice_date') or '',
            'due_date': shown.get('due_date') or '',
            'project': shown.get('project') or '',
            'currency': shown.get('currency') or 'usd',
            'total': shown.get('total'),
            'balance': shown.get('balance'),
            'status': shown.get('status') or '',
            'status_label': shown.get('status_label') or '',
            'issuer': shown.get('issuer') or 'us',
            'qbo_sync': shown.get('qbo_sync') or '',
            'qbo_sync_label': shown.get('qbo_sync_label') or '',
        })
    invoice_rows.sort(key=lambda row: (str(row.get('invoice_date') or ''), row.get('id') or 0), reverse=True)
    order_rows = []
    for order in orders:
        if order.get('customer_id') != customer_id or order_status(order) == 'voided':
            continue
        if not _in_date_range(order_day(order), date_from, date_to):
            continue
        order_issuer = str(order.get('issuer') or '').lower()
        if order_issuer not in {'us', 'ca'}:
            order_issuer = 'ca' if str(order.get('currency') or '').lower() == 'cad' else 'us'
        if issuer and order_issuer != issuer:
            continue
        status = order_status(order)
        invoiced, not_invoiced = _order_invoice_split(order, invoices)
        order_rows.append({
            'id': order.get('id'),
            'number': order.get('number') or str(order.get('id') or ''),
            'date': order_day(order),
            'project': order.get('project') or '',
            'status': status,
            'status_label': STATUS_LABELS.get(status, status),
            'currency': str(order.get('currency') or 'usd').lower(),
            'total': money(order.get('total')),
            'invoiced': invoiced,
            'not_invoiced': not_invoiced,
        })
    order_rows.sort(key=lambda row: (str(row.get('date') or ''), row.get('id') or 0), reverse=True)
    return jsonify({
        'credit': credit,
        'payments': pay_rows,
        'invoices': invoice_rows,
        'orders': order_rows,
        'from': date_from,
        'to': date_to,
        'cards_all_time': True,
    })


@app.route('/api/customers/<cid>/credit', methods=['PUT'])
@admin_required
def update_customer_credit(cid):
    if not ID_RE.fullmatch(cid or ''):
        return json_error('Not found', 404)
    data = json_body()
    if data is None:
        return json_error('Expected a JSON object', 400)
    customers = load_customers()
    customer = customers.get(cid)
    if not customer:
        return json_error('Not found', 404)
    error = apply_credit_limit(customer, data)
    if error:
        return json_error(error, 400)
    customers[cid] = customer
    save_customers(customers)
    return jsonify({
        'success': True,
        'credit_limit': customer.get('credit_limit'),
        'credit_currency': customer.get('credit_currency'),
    })


def _upsert_admin(email, name, password):
    email = normalize_email(email)
    if not valid_email(email):
        raise click.ClickException('A valid email is required.')
    ok, message = password_is_strong(password)
    if not ok:
        raise click.ClickException(message)
    users = load_users()
    record = users.get(email) or new_user(email=email, name=name, role='admin')
    record['name'] = clean_text(name, 120) or 'Administrator'
    record['role'] = 'admin'
    record['customer_id'] = None
    record['tier_override'] = None
    record['password_hash'] = hash_password(password)
    record['must_change_password'] = False
    record['active'] = True
    record['invite_token_hash'] = None
    record['invite_expires'] = None
    users[email] = record
    save_users(users)
    return email


PUNCH_LABELS = {
    'in': 'Punch in',
    'out': 'Punch out',
    'break_start': 'Break start',
    'break_end': 'Break end',
}


def _remember_phone():
    session.permanent = True
    session['long_session'] = True
    session.modified = True


def _punch_snapshot(punch):
    return {
        'action': punch.get('action'),
        'at': punch.get('at'),
        'note': punch.get('note') or '',
        'lat': punch.get('lat'),
        'lng': punch.get('lng'),
        'accuracy': punch.get('accuracy'),
        'no_location': bool(punch.get('no_location')),
        'no_photo': bool(punch.get('no_photo', True)),
        'kiosk_id': punch.get('kiosk_id'),
    }


def _punch_view(punch):
    view = _punch_snapshot(punch)
    view.update({
        'id': punch.get('id'),
        'user': punch.get('user'),
        'action_label': PUNCH_LABELS.get(punch.get('action'), punch.get('action')),
        'pacific': pacific_label(punch.get('at')),
        'corrected': bool(punch.get('corrections')),
        'original': punch.get('original'),
        'corrections': punch.get('corrections') or [],
        'has_photo': bool(punch.get('photo')) and not punch.get('no_photo'),
    })
    return view


def _punch_owner(user):
    return user.get('account') or user.get('email')


def _punches_for(account):
    return [row for row in load_punches() if row.get('user') == account]


def _own_clock(user):
    rows = _punches_for(_punch_owner(user))
    status, since = clock_status(rows)
    today = pacific_date(datetime.now(timezone.utc))
    history_start = today - timedelta(days=13)
    week_start = today - timedelta(days=today.weekday())
    days, _period = summarize(rows, history_start, today)
    _week_days, week_hours = summarize(rows, week_start, today)
    history = [
        _punch_view(row) for row in sorted(rows, key=lambda row: (row.get('at') or '', row.get('id') or 0), reverse=True)
        if pacific_date(row.get('at')) >= history_start
    ]
    return {
        'status': status,
        'since': stamp(since) if since else None,
        'since_pacific': pacific_clock(since) if since else None,
        'today_hours': live_hours(rows, today, today),
        'week_hours': week_hours,
        'days': days,
        'history': history,
    }


def _can_punch(user):
    return uses_time_clock(user)


def _shop_gate():
    user = current_user()
    if not user or user.get('role') != 'shop':
        return None
    if request.endpoint in {
        'punch', 'punch_login', 'my_punches', 'create_punch', 'logout',
        'web_manifest', 'service_worker', 'static', 'kiosk', 'kiosk_workers',
        'kiosk_identify', 'kiosk_punch',
    }:
        return None
    if wants_json():
        return json_error('Access denied', 403)
    return redirect(url_for('punch'))


def _driver_gate():
    user = current_user()
    if not user or user.get('role') != 'driver':
        return None
    if request.endpoint in {
        'rack_scan', 'rack_check', 'rack_pickup', 'rack_sites', 'logout',
        'web_manifest', 'service_worker', 'static', 'change_password',
    }:
        return None
    if wants_json():
        return json_error('Access denied', 403)
    return redirect(url_for('rack_scan'))


app.before_request(_shop_gate)
app.before_request(_driver_gate)


@app.route('/manifest.webmanifest')
def web_manifest():
    path = os.path.join(app.root_path, 'static', 'manifest.webmanifest')
    return send_file(path, mimetype='application/manifest+json')


@app.route('/sw.js')
def service_worker():
    path = os.path.join(app.root_path, 'static', 'sw.js')
    response = send_file(path, mimetype='application/javascript')
    response.headers['Service-Worker-Allowed'] = '/'
    response.headers['Cache-Control'] = 'no-cache'
    return response


@app.route('/punch', methods=['GET'])
def punch():
    user = current_user()
    if user and not _can_punch(user):
        return forbidden()
    if user:
        _remember_phone()
    return render_template('punch.html', user=user, can_manage=can_manage_time(user) if user else False)


WORKER_PIN_LIMIT = 5
KIOSK_PIN_LIMIT = 10


def _token_hash(token):
    return hashlib.sha256(str(token or '').encode('utf-8')).hexdigest()


def _kiosk_from_request():
    token = request.headers.get('X-Kiosk-Token') or request.cookies.get('kiosk_token') or ''
    digest = _token_hash(token)
    for kiosk in load_kiosks():
        if kiosk.get('revoked'):
            continue
        stored = kiosk.get('token_hash') or ''
        if len(stored) == len(digest) and hmac.compare_digest(stored, digest):
            return kiosk
    return None


def _save_user(key, user):
    users = load_users()
    users[key] = user
    save_users(users)


def _register_pin_failure(user, key, kiosk):
    if user and key:
        user['pin_failures'] = int(user.get('pin_failures') or 0) + 1
        if user['pin_failures'] >= WORKER_PIN_LIMIT:
            user['pin_locked'] = True
        _save_user(key, user)
    if kiosk:
        kiosks = load_kiosks()
        for row in kiosks:
            if row.get('id') == kiosk.get('id'):
                row['pin_failures'] = int(row.get('pin_failures') or 0) + 1
                if row['pin_failures'] >= KIOSK_PIN_LIMIT:
                    row['locked'] = True
                kiosk.update(row)
        save_kiosks(kiosks)


def _clear_pin_failure(user, key, kiosk):
    if user and key:
        user['pin_failures'] = 0
        user['pin_locked'] = False
        _save_user(key, user)
    if kiosk and (kiosk.get('pin_failures') or kiosk.get('locked')):
        kiosks = load_kiosks()
        for row in kiosks:
            if row.get('id') == kiosk.get('id') and not row.get('locked'):
                row['pin_failures'] = 0
        save_kiosks(kiosks)


def _check_pin(number, pin, kiosk=None):
    if kiosk and kiosk.get('locked'):
        return None, None, json_error('This tablet is locked. Ask an administrator to unlock it.', 423)
    key, user = find_shop_by_number(number)
    if user and user.get('pin_locked'):
        return None, None, json_error('This PIN is locked. Ask an administrator to unlock it.', 423)
    if not user or not user.get('active', True) or not verify_password(user.get('pin_hash'), pin):
        if user and user.get('active', True):
            _register_pin_failure(user, key, kiosk)
            if user.get('pin_locked') or (kiosk and kiosk.get('locked')):
                return None, None, json_error('Too many PIN attempts. Ask an administrator to unlock it.', 423)
        elif kiosk:
            _register_pin_failure(None, None, kiosk)
            if kiosk.get('locked'):
                return None, None, json_error('This tablet is locked. Ask an administrator to unlock it.', 423)
        return None, None, json_error('Invalid employee number or PIN.', 401)
    _clear_pin_failure(user, key, kiosk)
    return key, user, None


@app.route('/punch/login', methods=['POST'])
def punch_login():
    number = normalize_employee_number(request.form.get('employee_number'))
    pin = str(request.form.get('pin') or '').strip()
    ip = request.remote_addr or ''
    if login_limiter.is_limited('pin:' + number, ip):
        flash('Too many login attempts. Try again in a few minutes.', 'error')
        return render_template('punch.html', user=None, can_manage=False), 429
    key, user = find_shop_by_number(number)
    if user and user.get('pin_locked'):
        flash('This PIN is locked. Ask an administrator to unlock it.', 'error')
        return render_template('punch.html', user=None, can_manage=False), 423
    if not user or not user.get('active', True) or not user.get('allow_phone_punch') or not verify_password(user.get('pin_hash'), pin):
        if user and user.get('active', True) and user.get('allow_phone_punch'):
            _register_pin_failure(user, key, None)
            if user.get('pin_locked'):
                flash('This PIN is locked. Ask an administrator to unlock it.', 'error')
                return render_template('punch.html', user=None, can_manage=False), 423
        elif user and user.get('active', True) and not user.get('allow_phone_punch') and verify_password(user.get('pin_hash'), pin):
            flash('Use the shop tablet. Phone punch is not enabled for this worker.', 'error')
            return render_template('punch.html', user=None, can_manage=False), 403
        login_limiter.record_failure('pin:' + number, ip)
        flash('Invalid employee number or PIN.', 'error')
        return render_template('punch.html', user=None, can_manage=False)
    _clear_pin_failure(user, key, None)
    login_limiter.clear('pin:' + number, ip)
    session.clear()
    session['user'] = key
    session.permanent = True
    session['long_session'] = True
    return redirect(url_for('punch'))


def _kiosk_cookie(response, token):
    response.set_cookie(
        'kiosk_token',
        token,
        max_age=60 * 60 * 24 * 365,
        httponly=True,
        samesite='Lax',
        secure=session_cookie_secure(),
    )
    return response


def _public_kiosk(kiosk):
    return {
        'id': kiosk.get('id'),
        'name': kiosk.get('name') or '',
        'created_at': kiosk.get('created_at'),
        'created_by': kiosk.get('created_by'),
        'revoked': bool(kiosk.get('revoked')),
        'locked': bool(kiosk.get('locked')),
    }


@app.route('/api/time-clock/kiosks', methods=['GET'])
@login_required
def list_kiosks():
    if not can_manage_time(current_user()):
        return json_error('Access denied', 403)
    return jsonify([_public_kiosk(row) for row in load_kiosks()])


@app.route('/api/time-clock/kiosks', methods=['POST'])
@login_required
def activate_kiosk():
    actor = current_user()
    if not can_manage_time(actor):
        return json_error('Access denied', 403)
    data = json_body() or {}
    name = clean_text(data.get('name') or 'Shop tablet', 80) or 'Shop tablet'
    token = secrets.token_urlsafe(32)
    kiosks = load_kiosks()
    kiosk = {
        'id': max([row.get('id') or 0 for row in kiosks] or [0]) + 1,
        'name': name,
        'token_hash': _token_hash(token),
        'created_at': stamp(datetime.now(timezone.utc)),
        'created_by': actor.get('email') or '',
        'revoked': False,
        'locked': False,
        'pin_failures': 0,
    }
    kiosks.append(kiosk)
    save_kiosks(kiosks)
    session.clear()
    response = jsonify({'success': True, 'kiosk': _public_kiosk(kiosk), 'token': token})
    return _kiosk_cookie(response, token)


@app.route('/api/time-clock/kiosks/<int:kiosk_id>/revoke', methods=['POST'])
@login_required
def revoke_kiosk(kiosk_id):
    if not can_manage_time(current_user()):
        return json_error('Access denied', 403)
    kiosks = load_kiosks()
    found = None
    for row in kiosks:
        if row.get('id') == kiosk_id:
            row['revoked'] = True
            row['revoked_at'] = stamp(datetime.now(timezone.utc))
            found = row
    if not found:
        return json_error('Not found', 404)
    save_kiosks(kiosks)
    return jsonify(_public_kiosk(found))


@app.route('/api/time-clock/kiosks/<int:kiosk_id>/unlock', methods=['POST'])
@login_required
def unlock_kiosk(kiosk_id):
    if not can_manage_time(current_user()):
        return json_error('Access denied', 403)
    kiosks = load_kiosks()
    found = None
    for row in kiosks:
        if row.get('id') == kiosk_id:
            row['locked'] = False
            row['pin_failures'] = 0
            found = row
    if not found:
        return json_error('Not found', 404)
    save_kiosks(kiosks)
    return jsonify(_public_kiosk(found))


@app.route('/api/users/<path:account>/pin/unlock', methods=['POST'])
@admin_required
def unlock_shop_pin(account):
    account = normalize_email(account)
    users = load_users()
    user = users.get(account)
    if not user or user.get('role') != 'shop':
        return json_error('Not found', 404)
    user['pin_locked'] = False
    user['pin_failures'] = 0
    users[account] = user
    save_users(users)
    return jsonify({'success': True})


def _store_punch_photo(punch_id, raw):
    try:
        from io import BytesIO as _Bytes
        from PIL import Image
        image = Image.open(_Bytes(raw)).convert('RGB')
    except Exception:
        return False
    image.thumbnail((640, 640))
    path = os.path.join(punch_photo_dir(), f'{int(punch_id)}.jpg')
    image.save(path, 'JPEG', quality=70)
    return True


def _purge_old_photos():
    days = load_time_settings().get('photo_retention_days', 90)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    punches = load_punches()
    changed = False
    for punch in punches:
        if not punch.get('photo'):
            continue
        try:
            moment = as_utc(punch.get('at'))
        except ValueError:
            continue
        if moment >= cutoff:
            continue
        path = os.path.join(punch_photo_dir(), f"{int(punch.get('id'))}.jpg")
        if os.path.exists(path):
            os.remove(path)
        punch['photo'] = False
        punch['no_photo'] = True
        punch['photo_purged'] = True
        changed = True
    if changed:
        save_punches(punches)


def _record_kiosk_punch(kiosk, user, key, action, note, photo_bytes, lat, lng, accuracy):
    moment = stamp(datetime.now(timezone.utc))
    locked = _payroll_lock(key, moment)
    if locked:
        return locked
    existing = _punches_for(key)
    try:
        replay(existing + [{'id': 10 ** 9, 'action': action, 'at': moment}])
    except ValueError as exc:
        status = 409 if action == 'in' else 400
        return json_error(str(exc), status)
    no_location = lat is None or lng is None
    snapshot = {
        'action': action,
        'at': moment,
        'note': note,
        'lat': lat,
        'lng': lng,
        'accuracy': accuracy,
        'no_location': no_location,
        'no_photo': True,
        'kiosk_id': kiosk.get('id'),
    }
    stored = append_punch({
        'user': key,
        'photo': False,
        'corrections': [],
        'original': dict(snapshot),
        **snapshot,
    })
    if photo_bytes and _store_punch_photo(stored['id'], photo_bytes):
        punches = load_punches()
        for row in punches:
            if row.get('id') == stored['id']:
                row['photo'] = True
                row['no_photo'] = False
                row['original']['no_photo'] = False
                stored = row
        save_punches(punches)
    _purge_old_photos()
    status, since = clock_status(_punches_for(key))
    return jsonify({
        'success': True,
        'name': user.get('name') or '',
        'employee_number': user.get('employee_number') or '',
        'action': action,
        'action_label': PUNCH_LABELS.get(action, action),
        'pacific': pacific_label(moment),
        'status': status,
        'since_pacific': pacific_clock(since) if since else None,
        'no_photo': bool(stored.get('no_photo')),
        'kiosk_id': kiosk.get('id'),
    })


@app.route('/kiosk')
def kiosk():
    device = _kiosk_from_request()
    return render_template('kiosk.html', kiosk=_public_kiosk(device) if device else None)


@app.route('/api/kiosk/workers', methods=['GET'])
def kiosk_workers():
    device = _kiosk_from_request()
    if not device:
        return json_error('This tablet is not an active time clock.', 403)
    if device.get('locked'):
        return json_error('This tablet is locked. Ask an administrator to unlock it.', 423)
    rows = []
    for _key, user in load_users().items():
        if user.get('role') == 'shop' and user.get('active', True) and user.get('employee_number'):
            rows.append({'name': user.get('name') or '', 'employee_number': user.get('employee_number')})
    rows.sort(key=lambda row: row['name'].lower())
    return jsonify(rows)


@app.route('/api/kiosk/identify', methods=['POST'])
@csrf.exempt
def kiosk_identify():
    device = _kiosk_from_request()
    if not device:
        return json_error('This tablet is not an active time clock.', 403)
    data = json_body() or {}
    number = normalize_employee_number(data.get('employee_number'))
    pin = str(data.get('pin') or '').strip()
    key, user, error = _check_pin(number, pin, device)
    if error:
        return error
    status, since = clock_status(_punches_for(key))
    today = pacific_date(datetime.now(timezone.utc))
    return jsonify({
        'name': user.get('name') or '',
        'employee_number': user.get('employee_number') or '',
        'status': status,
        'since_pacific': pacific_clock(since) if since else None,
        'today_hours': live_hours(_punches_for(key), today, today),
    })


@app.route('/api/kiosk/punch', methods=['POST'])
@csrf.exempt
def kiosk_punch():
    device = _kiosk_from_request()
    if not device:
        return json_error('This tablet is not an active time clock.', 403)
    number = normalize_employee_number(request.form.get('employee_number') or (json_body() or {}).get('employee_number'))
    pin = str(request.form.get('pin') or (json_body() or {}).get('pin') or '').strip()
    action = clean_text(request.form.get('action') or (json_body() or {}).get('action'), 20)
    note = clean_text(request.form.get('note') or (json_body() or {}).get('note'), 300)
    if action not in ACTIONS:
        return json_error('Unknown punch.', 400)
    key, user, error = _check_pin(number, pin, device)
    if error:
        return error
    lat = lng = accuracy = None
    raw_lat = request.form.get('lat')
    raw_lng = request.form.get('lng')
    if raw_lat not in (None, '') and raw_lng not in (None, ''):
        try:
            lat = float(raw_lat)
            lng = float(raw_lng)
            raw_accuracy = request.form.get('accuracy')
            accuracy = None if raw_accuracy in (None, '') else float(raw_accuracy)
        except (TypeError, ValueError):
            lat = lng = accuracy = None
    photo = request.files.get('photo')
    photo_bytes = photo.read() if photo else b''
    return _record_kiosk_punch(device, user, key, action, note, photo_bytes, lat, lng, accuracy)


@app.route('/api/time-clock/photos/<int:punch_id>', methods=['GET'])
@login_required
def punch_photo(punch_id):
    if not can_manage_time(current_user()):
        return json_error('Access denied', 403)
    path = os.path.join(punch_photo_dir(), f'{int(punch_id)}.jpg')
    punch = next((row for row in load_punches() if row.get('id') == punch_id), None)
    if not punch or not punch.get('photo') or not os.path.exists(path):
        return json_error('Not found', 404)
    return send_file(path, mimetype='image/jpeg')


@app.route('/api/time-clock/settings', methods=['GET', 'PUT'])
@login_required
def time_clock_settings():
    if not can_manage_time(current_user()):
        return json_error('Access denied', 403)
    if request.method == 'GET':
        _purge_old_photos()
        return jsonify(load_time_settings())
    data = json_body() or {}
    try:
        days = int(data.get('photo_retention_days'))
    except (TypeError, ValueError):
        return json_error('Photo retention must be a number of days.', 400)
    if days < 90:
        return json_error('Photos are kept for at least 90 days.', 400)
    if days > 3650:
        return json_error('Photo retention is too long.', 400)
    current = load_time_settings()
    current['photo_retention_days'] = days
    save_time_settings(current)
    return jsonify(load_time_settings())


@app.route('/time-clock')
@login_required
def time_clock_admin():
    if not can_manage_time(current_user()):
        return forbidden()
    return redirect(url_for('payroll_page') + '#time-kiosk')


@app.route('/kiosk/setup')
@login_required
def kiosk_setup():
    if not can_manage_time(current_user()):
        return forbidden()
    return render_template('kiosk_setup.html')


@app.route('/api/punches/me', methods=['GET'])
@login_required
def my_punches():
    user = current_user()
    if not _can_punch(user):
        return json_error('Access denied', 403)
    _remember_phone()
    return jsonify(_own_clock(user))


@app.route('/api/users/<path:account>/pin', methods=['POST'])
@admin_required
def reset_shop_pin(account):
    account = normalize_email(account)
    data = json_body() or {}
    pin = str(data.get('pin') or '').strip()
    if not pin_ok(pin):
        return json_error('PIN must be 4 to 6 digits.', 400)
    users = load_users()
    user = users.get(account)
    if not user:
        return json_error('Not found', 404)
    if user.get('role') != 'shop':
        return json_error('Only shop workers use a PIN.', 400)
    user['pin_hash'] = hash_password(pin)
    user['pin_failures'] = 0
    user['pin_locked'] = False
    users[account] = user
    save_users(users)
    return jsonify({'success': True})


@app.route('/api/punches', methods=['POST'])
@login_required
def create_punch():
    user = current_user()
    if not _can_punch(user):
        return json_error('Access denied', 403)
    if user.get('role') == 'shop' and not user.get('allow_phone_punch'):
        return json_error('Use the shop tablet. Phone punch is not enabled for this worker.', 403)
    _remember_phone()
    data = json_body() or {}
    action = clean_text(data.get('action'), 20)
    if action not in ACTIONS:
        return json_error('Unknown punch.', 400)
    note = clean_text(data.get('note'), 300)
    lat = lng = accuracy = None
    no_location = True
    if data.get('lat') not in (None, '') or data.get('lng') not in (None, ''):
        try:
            lat = float(data.get('lat'))
            lng = float(data.get('lng'))
            accuracy = None if data.get('accuracy') in (None, '') else float(data.get('accuracy'))
        except (TypeError, ValueError):
            return json_error('Location must be numbers.', 400)
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            return json_error('Location is out of range.', 400)
        no_location = False
    moment = stamp(datetime.now(timezone.utc))
    locked = _payroll_lock(_punch_owner(user), moment)
    if locked:
        return locked
    existing = _punches_for(_punch_owner(user))
    try:
        replay(existing + [{'id': 10 ** 9, 'action': action, 'at': moment}])
    except ValueError as exc:
        status = 409 if action == 'in' else 400
        return json_error(str(exc), status)
    snapshot = {
        'action': action,
        'at': moment,
        'note': note,
        'lat': lat,
        'lng': lng,
        'accuracy': accuracy,
        'no_location': no_location,
        'no_photo': True,
        'kiosk_id': None,
    }
    append_punch({
        'user': _punch_owner(user),
        'photo': False,
        'corrections': [],
        'original': dict(snapshot),
        **snapshot,
    })
    return jsonify(_own_clock(user))


def _date_arg(name):
    text = clean_text(request.args.get(name), 10)
    if not text:
        return None
    try:
        return datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        return None


def _timesheet_rows(user_email, start, end):
    punches = load_punches()
    if user_email:
        punches = [row for row in punches if row.get('user') == user_email]
    selected = []
    for row in punches:
        day = pacific_date(row.get('at'))
        if start and day < start:
            continue
        if end and day > end:
            continue
        selected.append(row)
    by_user = {}
    for row in selected:
        by_user.setdefault(row.get('user'), []).append(row)
    days = []
    for email, rows in sorted(by_user.items()):
        summarized, _total = summarize(rows, start, end)
        for day in summarized:
            days.append(dict(day, user=email))
    period_hours = round(sum(day['hours'] for day in days), 2)
    selected.sort(key=lambda row: (row.get('at') or '', row.get('id') or 0))
    return selected, days, period_hours


@app.route('/api/time-clock', methods=['GET'])
@login_required
def time_clock_data():
    user = current_user()
    if not can_manage_time(user):
        return json_error('Access denied', 403)
    start = _date_arg('from')
    end = _date_arg('to')
    email = normalize_email(request.args.get('user'))
    _purge_old_photos()
    punches, days, period_hours = _timesheet_rows(email, start, end)
    employees = []
    for key, record in load_users().items():
        if record.get('role') == 'customer':
            continue
        label = record.get('name') or key
        if record.get('employee_number'):
            label = f"{label} ({record.get('employee_number')})"
        employees.append({'email': key, 'name': label})
    employees.sort(key=lambda row: (row['name'] or '').lower())
    names = {key: (record.get('name') or key) for key, record in load_users().items()}
    punch_rows = []
    for row in punches:
        view = _punch_view(row)
        view['name'] = names.get(row.get('user'), row.get('user'))
        punch_rows.append(view)
    attendance = _attendance_rows(email, start, end, names)
    return jsonify({
        'employees': employees,
        'punches': punch_rows,
        'days': days,
        'attendance': attendance,
        'period_hours': period_hours,
    })


@app.route('/api/time-clock/<int:punch_id>/correct', methods=['POST'])
@login_required
def correct_punch(punch_id):
    actor = current_user()
    if not can_manage_time(actor):
        return json_error('Access denied', 403)
    data = json_body() or {}
    reason = clean_text(data.get('reason'), 300)
    if not reason:
        return json_error('A reason is required.', 400)
    existing = next((row for row in load_punches() if row.get('id') == punch_id), None)
    if not existing:
        return json_error('Not found', 404)
    moments = [existing.get('at')]
    if data.get('at_pacific'):
        moments.append(data.get('at_pacific'))
    locked = _payroll_lock(existing.get('user'), *moments)
    if locked:
        return locked

    def mutator(punch, all_rows):
        updated = dict(punch)
        if 'action' in data and data.get('action'):
            action = clean_text(data.get('action'), 20)
            if action not in ACTIONS:
                return None, 'Unknown punch.'
            updated['action'] = action
        if 'note' in data:
            updated['note'] = clean_text(data.get('note'), 300)
        if data.get('at_pacific'):
            try:
                updated['at'] = stamp(as_utc(data.get('at_pacific'), naive_is_pacific=True))
            except ValueError:
                return None, 'That time is not valid.'
        if not updated.get('original'):
            updated['original'] = _punch_snapshot(punch)
        trial = []
        for row in all_rows:
            if row.get('user') != punch.get('user'):
                continue
            trial.append(updated if row.get('id') == punch.get('id') else row)
        try:
            replay(trial)
        except ValueError as exc:
            return None, str(exc)
        before = _punch_snapshot(punch)
        after = _punch_snapshot(updated)
        corrections = list(updated.get('corrections') or [])
        corrections.append({
            'at': stamp(datetime.now(timezone.utc)),
            'by': actor.get('email') or '',
            'reason': reason,
            'before': before,
            'after': after,
        })
        updated['corrections'] = corrections
        return updated, None

    saved, error = update_punch(punch_id, mutator)
    if error == 'Not found':
        return json_error('Not found', 404)
    if error:
        return json_error(error, 400)
    return jsonify(_punch_view(saved))


@app.route('/api/time-clock/export.csv', methods=['GET'])
@login_required
def export_time_csv():
    import csv
    from io import StringIO
    if not can_manage_time(current_user()):
        return json_error('Access denied', 403)
    email = normalize_email(request.args.get('user'))
    punches, days, period_hours = _timesheet_rows(email, _date_arg('from'), _date_arg('to'))
    buffer = StringIO()
    writer = csv.writer(buffer)
    writer.writerow(['id', 'user', 'action', 'at_utc', 'at_pacific', 'note', 'lat', 'lng', 'accuracy', 'no_location', 'corrected'])
    for row in punches:
        view = _punch_view(row)
        writer.writerow([
            view['id'], view['user'], view['action'], view['at'], view['pacific'], view['note'],
            '' if view['lat'] is None else view['lat'], '' if view['lng'] is None else view['lng'],
            '' if view['accuracy'] is None else view['accuracy'], 'yes' if view['no_location'] else 'no',
            'yes' if view['corrected'] else 'no',
        ])
    writer.writerow([])
    writer.writerow(['date', 'user', 'hours', 'missing_punch_out'])
    for day in days:
        writer.writerow([day['date'], day['user'], f"{day['hours']:.2f}", 'yes' if day['missing_out'] else 'no'])
    writer.writerow(['period_hours', '', f'{period_hours:.2f}', ''])
    payload = buffer.getvalue().encode('utf-8')
    return send_file(
        BytesIO(payload), mimetype='text/csv', as_attachment=True, download_name='timesheet.csv',
    )


@app.route('/api/time-clock/timesheet.pdf', methods=['GET'])
@login_required
def export_time_pdf():
    if not can_manage_time(current_user()):
        return json_error('Access denied', 403)
    email = normalize_email(request.args.get('user'))
    if not email:
        return json_error('Choose an employee.', 400)
    start = _date_arg('from')
    end = _date_arg('to')
    punches, days, period_hours = _timesheet_rows(email, start, end)
    users = load_users()
    name = (users.get(email) or {}).get('name') or email
    return _timesheet_pdf(name, email, start, end, punches, days, period_hours)


def _timesheet_pdf(name, email, start, end, punches, days, period_hours):
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image, HRFlowable

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter, leftMargin=0.5 * inch, rightMargin=0.5 * inch, topMargin=0.45 * inch, bottomMargin=0.45 * inch)
    styles = getSampleStyleSheet()
    small = ParagraphStyle('TsSmall', parent=styles['Normal'], fontSize=8, leading=10)
    title = ParagraphStyle('TsTitle', parent=styles['Normal'], fontSize=14, fontName='Helvetica-Bold', alignment=1)
    cell = ParagraphStyle('TsCell', parent=styles['Normal'], fontSize=8, leading=10)
    head = ParagraphStyle('TsHead', parent=styles['Normal'], fontSize=8, fontName='Helvetica-Bold', textColor=colors.white)
    logo_path = 'logo.png' if os.path.exists('logo.png') else None
    logo = Image(logo_path, width=1.2 * inch, height=0.8 * inch) if logo_path else Paragraph('ORA GLASS', title)
    period = f"{start.isoformat() if start else 'start'} to {end.isoformat() if end else 'today'}"
    elements = []
    header = Table([[
        logo,
        Paragraph('<b>Timesheet</b><br/><font size="8">2312 Leatherwood Pl.<br/>Lynden, WA 98264, USA</font>', title),
        Paragraph(f"<font size='8'><b>{escape(name)}</b><br/>{escape(email)}<br/>{escape(period)}<br/>Pacific time</font>", small),
    ]], colWidths=[1.5 * inch, 3.1 * inch, 2.7 * inch])
    header.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    elements.append(header)
    elements.append(Spacer(1, 8))
    elements.append(HRFlowable(width='100%', thickness=1, color=colors.black))
    elements.append(Spacer(1, 8))
    table_data = [[Paragraph(f'<b>{label}</b>', head) for label in ('Date', 'Hours', 'Missing punch-out')]]
    for day in days:
        table_data.append([
            Paragraph(escape(day['date']), cell),
            Paragraph(f"{day['hours']:.2f}", cell),
            Paragraph('Yes' if day['missing_out'] else '', cell),
        ])
    table_data.append([
        Paragraph('<b>Period total</b>', cell),
        Paragraph(f'<b>{period_hours:.2f}</b>', cell),
        Paragraph('', cell),
    ])
    table = Table(table_data, colWidths=[2.2 * inch, 1.5 * inch, 3.6 * inch])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#9f1830')),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.black),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#f6f6f6')),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(table)
    elements.append(Spacer(1, 12))
    punch_data = [[Paragraph(f'<b>{label}</b>', head) for label in ('When', 'Action', 'Note', 'Location')]]
    for row in punches:
        view = _punch_view(row)
        place = 'No location' if view['no_location'] else f"{view['lat']}, {view['lng']}"
        punch_data.append([
            Paragraph(escape(view['pacific']), cell),
            Paragraph(escape(view['action_label']), cell),
            Paragraph(escape(view['note']), cell),
            Paragraph(escape(place), cell),
        ])
    if len(punch_data) == 1:
        punch_data.append([Paragraph('No punches', cell), '', '', ''])
    details = Table(punch_data, colWidths=[1.7 * inch, 1.3 * inch, 2.2 * inch, 2.1 * inch])
    details.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#9f1830')),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.black),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
    ]))
    elements.append(details)
    doc.build(elements)
    buffer.seek(0)
    return send_file(buffer, mimetype='application/pdf', as_attachment=True, download_name='timesheet.pdf')


def _as_payroll_day(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value or '')
    naive = 'Z' not in text and '+' not in text[10:]
    try:
        return pacific_date(as_utc(value, naive_is_pacific=naive))
    except (TypeError, ValueError):
        return None


def _payroll_lock(worker, *moments):
    """Approved gross-pay periods stay fixed until someone reopens them."""
    if not worker:
        return None
    stubs = load_paystubs()
    for moment in moments:
        day = _as_payroll_day(moment)
        if not day:
            continue
        for stub in stubs:
            if stub.get('worker') != worker or stub.get('status') != 'approved':
                continue
            try:
                start = date.fromisoformat(stub.get('period_start'))
                end = date.fromisoformat(stub.get('period_end'))
            except (TypeError, ValueError):
                continue
            if start <= day <= end:
                return json_error('This pay period is approved. Reopen it before changing hours.', 409)
    return None


def _payroll_workers():
    rows = []
    for key, record in load_users().items():
        role = record.get('role')
        if role == 'shop' or (role in LEGACY_STAFF_ROLES and uses_time_clock(record)):
            rows.append({
                'account': key,
                'name': record.get('name') or key,
                'employee_number': record.get('employee_number') or '',
                'role': 'employee' if role in LEGACY_STAFF_ROLES else role,
            })
    rows.sort(key=lambda row: (row['name'] or '').lower())
    return rows


def _payroll_audit(actor, action, target, before=None, after=None, reason=''):
    append_payroll_audit({
        'at': stamp(datetime.now(timezone.utc)),
        'by': (actor or {}).get('email') or (actor or {}).get('account') or '',
        'action': action,
        'target': target,
        'before': before,
        'after': after,
        'reason': reason or '',
    })


def _stored_stub(worker, period_start):
    key = period_start.isoformat() if isinstance(period_start, date) else str(period_start)
    for stub in load_paystubs():
        if stub.get('worker') == worker and stub.get('period_start') == key:
            return stub
    return None


def _prior_ytd(worker, period_start):
    from decimal import Decimal
    total = Decimal('0')
    for stub in load_paystubs():
        if stub.get('worker') != worker or stub.get('status') != 'approved':
            continue
        try:
            start = date.fromisoformat(stub.get('period_start'))
        except (TypeError, ValueError):
            continue
        if start.year != period_start.year or start >= period_start:
            continue
        gross = (stub.get('snapshot') or {}).get('gross_pay')
        if gross not in (None, ''):
            total += Decimal(str(gross))
    return total


def _attendance_rows(user_filter, start, end, names):
    settings = normalize_payroll_settings(load_time_settings())
    shifts = {row.get('id'): row for row in load_shifts()}
    assignments = load_shift_assignments()
    punches = load_punches()
    if user_filter:
        keys = [user_filter]
    else:
        keys = [row['account'] for row in _payroll_workers()]
        for punch in punches:
            if punch.get('user') and punch.get('user') not in keys:
                keys.append(punch.get('user'))
    rows = []
    for key in keys:
        owned = [row for row in punches if row.get('user') == key]
        row_start, row_end = start, end
        if row_start is None or row_end is None:
            dates = []
            for punch in owned:
                day = _as_payroll_day(punch.get('at'))
                if day:
                    dates.append(day)
            if not dates:
                continue
            row_start = row_start or min(dates)
            row_end = row_end or max(dates)
        for item in attendance_range(owned, assignments.get(key) or [], shifts, settings, row_start, row_end):
            if item['scheduled_hours'] == '0.00' and item['actual_hours'] == '0.00' and not item['flags']:
                continue
            item = dict(item)
            item['user'] = key
            item['name'] = names.get(key, key)
            rows.append(item)
    rows.sort(key=lambda row: (row['date'], row.get('name') or ''))
    return rows


def _worker_stub(worker_key, period_start, period_end):
    settings = normalize_payroll_settings(load_time_settings())
    first, last = weeks_covering(period_start, period_end, settings['work_week_start'])
    punches = [row for row in load_punches() if row.get('user') == worker_key]
    shifts = {row.get('id'): row for row in load_shifts()}
    days = attendance_range(
        punches,
        load_shift_assignments().get(worker_key) or [],
        shifts,
        settings,
        first,
        last,
    )
    stub = build_stub(
        worker_key,
        period_start,
        period_end,
        days,
        load_pay_rates().get(worker_key) or [],
        load_pay_adjustments(),
        settings,
        _prior_ytd(worker_key, period_start),
    )
    record = load_users().get(worker_key) or {}
    stub['name'] = record.get('name') or worker_key
    stub['employee_number'] = record.get('employee_number') or ''
    stored = _stored_stub(worker_key, period_start)
    if stored and stored.get('status') == 'approved' and stored.get('snapshot'):
        frozen = dict(stored['snapshot'])
        frozen['status'] = 'approved'
        frozen['approved_at'] = stored.get('approved_at')
        frozen['approved_by'] = stored.get('approved_by')
        return frozen
    stub['status'] = (stored or {}).get('status') or 'draft'
    return stub


def _require_payroll():
    actor = current_user()
    if not can_manage_payroll(actor):
        return None, json_error('Access denied', 403)
    return actor, None


def _period_from_request():
    settings = normalize_payroll_settings(load_time_settings())
    raw = (request.args.get('start') or (json_body() or {}).get('period_start') or '').strip()
    if raw:
        try:
            day = date.fromisoformat(raw)
        except ValueError:
            return None, None, json_error('Period start is not a date.', 400)
    else:
        day = pacific_date(datetime.now(timezone.utc))
    start, end = period_containing(day, settings)
    return (start, end), settings, None


def _money_ok(value):
    from decimal import Decimal, InvalidOperation
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        return None
    if amount <= 0 or amount > Decimal('100000'):
        return None
    return q_money(amount)


@app.route('/payroll')
@login_required
def payroll_page():
    user = current_user()
    if not can_manage_payroll(user) and not can_manage_time(user):
        return forbidden()
    return render_template(
        'payroll.html',
        can_payroll=can_manage_payroll(user),
        can_time=can_manage_time(user),
    )


@app.route('/api/payroll/period', methods=['GET'])
@login_required
def payroll_period():
    _actor, denied = _require_payroll()
    if denied:
        return denied
    period, settings, error = _period_from_request()
    if error:
        return error
    start, end = period
    stubs = [_worker_stub(row['account'], start, end) for row in _payroll_workers()]
    from decimal import Decimal
    gross = sum(
        (Decimal(stub['gross_pay']) for stub in stubs if stub.get('gross_pay') not in (None, '')),
        Decimal('0'),
    )
    return jsonify({
        'settings': settings,
        'period_start': start.isoformat(),
        'period_end': end.isoformat(),
        'label': GROSS_LABEL,
        'workers': _payroll_workers(),
        'shifts': load_shifts(),
        'assignments': load_shift_assignments(),
        'rates': load_pay_rates(),
        'stubs': stubs,
        'gross_total': f'{gross:.2f}',
        'weekdays': list(WEEKDAY_NAMES),
    })


@app.route('/api/payroll/settings', methods=['PUT'])
@login_required
def save_payroll_settings():
    actor, denied = _require_payroll()
    if denied:
        return denied
    data = json_body() or {}
    settings, error = validate_payroll_settings(data)
    if error:
        return json_error(error, 400)
    current = load_time_settings()
    before = normalize_payroll_settings(current)
    current.update(settings)
    save_time_settings(current)
    _payroll_audit(actor, 'settings', 'payroll', before, settings)
    return jsonify(normalize_payroll_settings(load_time_settings()))


@app.route('/api/payroll/shifts', methods=['POST'])
@login_required
def create_shift():
    actor, denied = _require_payroll()
    if denied:
        return denied
    shift, error = _shift_from_body(json_body() or {})
    if error:
        return json_error(error, 400)
    shifts = load_shifts()
    shift['id'] = max([row.get('id') or 0 for row in shifts] or [0]) + 1
    shift['active'] = True
    shifts.append(shift)
    save_shifts(shifts)
    _payroll_audit(actor, 'shift', str(shift['id']), None, shift)
    return jsonify(shift)


@app.route('/api/payroll/shifts/<int:shift_id>', methods=['PUT'])
@login_required
def update_shift(shift_id):
    actor, denied = _require_payroll()
    if denied:
        return denied
    shifts = load_shifts()
    current = next((row for row in shifts if row.get('id') == shift_id), None)
    if not current:
        return json_error('Not found', 404)
    incoming, error = _shift_from_body(json_body() or {}, current)
    if error:
        return json_error(error, 400)
    before = dict(current)
    current.update(incoming)
    save_shifts(shifts)
    _payroll_audit(actor, 'shift', str(shift_id), before, current)
    return jsonify(current)


def _shift_from_body(data, current=None):
    name = clean_text(data.get('name') if 'name' in data else (current or {}).get('name'), 80)
    start = str(data.get('start') if 'start' in data else (current or {}).get('start') or '').strip()
    end = str(data.get('end') if 'end' in data else (current or {}).get('end') or '').strip()
    if not name:
        return None, 'Shift name is required.'
    try:
        from payroll import shift_bounds
        shift_bounds(date(2026, 1, 5), {'start': start, 'end': end, 'unpaid_break_minutes': 0})
    except (TypeError, ValueError):
        return None, 'Shift times must look like 07:00 and 15:30.'
    weekdays = data.get('weekdays') if 'weekdays' in data else (current or {}).get('weekdays')
    if not isinstance(weekdays, list) or not weekdays:
        return None, 'Choose at least one weekday.'
    cleaned = []
    for item in weekdays:
        try:
            day = int(item)
        except (TypeError, ValueError):
            return None, 'Weekdays are not valid.'
        if day not in range(7) or day in cleaned:
            continue
        cleaned.append(day)
    if not cleaned:
        return None, 'Choose at least one weekday.'
    raw_break = data.get('unpaid_break_minutes') if 'unpaid_break_minutes' in data else (current or {}).get('unpaid_break_minutes')
    try:
        unpaid = int(raw_break or 0)
    except (TypeError, ValueError):
        return None, 'Unpaid break must be a number of minutes.'
    if unpaid < 0 or unpaid > 240:
        return None, 'Unpaid break must be between 0 and 240 minutes.'
    return {
        'name': name,
        'start': start,
        'end': end,
        'weekdays': cleaned,
        'unpaid_break_minutes': unpaid,
        'active': True if current is None else current.get('active', True),
    }, None


@app.route('/api/payroll/assignments', methods=['POST'])
@login_required
def assign_shift():
    actor, denied = _require_payroll()
    if denied:
        return denied
    data = json_body() or {}
    worker = str(data.get('worker') or '').strip()
    if worker not in load_users() or worker not in {row['account'] for row in _payroll_workers()}:
        return json_error('Choose a shop worker or an employee who uses the time clock.', 400)
    try:
        effective = date.fromisoformat(str(data.get('effective_from') or ''))
    except ValueError:
        return json_error('Effective date is required.', 400)
    shift_id = data.get('shift_id')
    if shift_id in ('', None):
        shift_id = None
    else:
        try:
            shift_id = int(shift_id)
        except (TypeError, ValueError):
            return json_error('Unknown shift.', 400)
        if not any(row.get('id') == shift_id for row in load_shifts()):
            return json_error('Unknown shift.', 400)
    assignments = load_shift_assignments()
    history = list(assignments.get(worker) or [])
    before = next((dict(row) for row in history if row.get('effective_from') == effective.isoformat()), None)
    if before:
        for row in history:
            if row.get('effective_from') == effective.isoformat():
                row['shift_id'] = shift_id
                row['updated_at'] = stamp(datetime.now(timezone.utc))
                row['updated_by'] = actor.get('email') or ''
                saved = row
    else:
        saved = {
            'id': max([row.get('id') or 0 for rows in assignments.values() for row in rows] or [0]) + 1,
            'shift_id': shift_id,
            'effective_from': effective.isoformat(),
            'created_at': stamp(datetime.now(timezone.utc)),
            'created_by': actor.get('email') or '',
        }
        history.append(saved)
    assignments[worker] = history
    save_shift_assignments(assignments)
    _payroll_audit(actor, 'assignment', worker, before, saved)
    return jsonify(saved)


@app.route('/api/payroll/rates', methods=['POST'])
@login_required
def save_pay_rate():
    actor, denied = _require_payroll()
    if denied:
        return denied
    data = json_body() or {}
    worker = str(data.get('worker') or '').strip()
    if worker not in {row['account'] for row in _payroll_workers()}:
        return json_error('Choose a shop worker or an employee who uses the time clock.', 400)
    amount = _money_ok(data.get('hourly_rate'))
    if not amount:
        return json_error('Hourly rate must be greater than zero.', 400)
    currency = str(data.get('currency') or 'USD').strip().upper()
    if not re.fullmatch(r'[A-Z]{3}', currency):
        return json_error('Currency must be a 3-letter code.', 400)
    try:
        effective = date.fromisoformat(str(data.get('effective_from') or ''))
    except ValueError:
        return json_error('Effective date is required.', 400)
    rates = load_pay_rates()
    history = list(rates.get(worker) or [])
    before = next((dict(row) for row in history if row.get('effective_from') == effective.isoformat()), None)
    if before:
        for row in history:
            if row.get('effective_from') == effective.isoformat():
                row['hourly_rate'] = amount
                row['currency'] = currency
                row['updated_at'] = stamp(datetime.now(timezone.utc))
                row['updated_by'] = actor.get('email') or ''
                saved = row
    else:
        saved = {
            'id': max([row.get('id') or 0 for rows in rates.values() for row in rows] or [0]) + 1,
            'hourly_rate': amount,
            'currency': currency,
            'effective_from': effective.isoformat(),
            'created_at': stamp(datetime.now(timezone.utc)),
            'created_by': actor.get('email') or '',
        }
        history.append(saved)
    rates[worker] = history
    save_pay_rates(rates)
    _payroll_audit(actor, 'pay_rate', worker, before, saved)
    return jsonify(saved)


@app.route('/api/payroll/adjustments', methods=['POST'])
@login_required
def add_pay_adjustment():
    actor, denied = _require_payroll()
    if denied:
        return denied
    data = json_body() or {}
    worker = str(data.get('worker') or '').strip()
    if worker not in {row['account'] for row in _payroll_workers()}:
        return json_error('Choose a shop worker or an employee who uses the time clock.', 400)
    kind = str(data.get('kind') or '').strip()
    if kind not in {'bonus', 'reimbursement'}:
        return json_error('Adjustment must be a bonus or a reimbursement.', 400)
    amount = _money_ok(data.get('amount'))
    if not amount:
        return json_error('Amount must be greater than zero.', 400)
    reason = clean_text(data.get('reason'), 300)
    if not reason:
        return json_error('A reason is required.', 400)
    try:
        period_start = date.fromisoformat(str(data.get('period_start') or ''))
    except ValueError:
        return json_error('Period start is not a date.', 400)
    settings = normalize_payroll_settings(load_time_settings())
    start, _end = period_containing(period_start, settings)
    if start != period_start:
        return json_error('That date is not the start of a pay period.', 400)
    if _stored_stub(worker, period_start) and _stored_stub(worker, period_start).get('status') == 'approved':
        return json_error('This pay period is approved. Reopen it before changing pay.', 409)
    rows = load_pay_adjustments()
    saved = {
        'id': max([row.get('id') or 0 for row in rows] or [0]) + 1,
        'worker': worker,
        'period_start': period_start.isoformat(),
        'kind': kind,
        'amount': amount,
        'reason': reason,
        'created_at': stamp(datetime.now(timezone.utc)),
        'created_by': actor.get('email') or '',
    }
    rows.append(saved)
    save_pay_adjustments(rows)
    _payroll_audit(actor, 'adjustment', worker, None, saved, reason)
    return jsonify(saved)


@app.route('/api/payroll/adjustments/<int:adjustment_id>', methods=['DELETE'])
@login_required
def delete_pay_adjustment(adjustment_id):
    actor, denied = _require_payroll()
    if denied:
        return denied
    rows = load_pay_adjustments()
    found = next((row for row in rows if row.get('id') == adjustment_id), None)
    if not found:
        return json_error('Not found', 404)
    try:
        period_start = date.fromisoformat(found.get('period_start'))
    except (TypeError, ValueError):
        period_start = None
    if period_start and (_stored_stub(found.get('worker'), period_start) or {}).get('status') == 'approved':
        return json_error('This pay period is approved. Reopen it before changing pay.', 409)
    save_pay_adjustments([row for row in rows if row.get('id') != adjustment_id])
    _payroll_audit(actor, 'adjustment_delete', found.get('worker'), found, None, found.get('reason') or '')
    return jsonify({'success': True})


@app.route('/api/payroll/approve', methods=['POST'])
@login_required
def approve_paystub():
    actor, denied = _require_payroll()
    if denied:
        return denied
    data = json_body() or {}
    worker = str(data.get('worker') or '').strip()
    try:
        period_start = date.fromisoformat(str(data.get('period_start') or ''))
    except ValueError:
        return json_error('Period start is not a date.', 400)
    settings = normalize_payroll_settings(load_time_settings())
    start, end = period_containing(period_start, settings)
    if start != period_start:
        return json_error('That date is not the start of a pay period.', 400)
    if worker not in {row['account'] for row in _payroll_workers()}:
        return json_error('Unknown worker.', 400)
    existing = _stored_stub(worker, period_start)
    if existing and existing.get('status') == 'approved':
        return json_error('This pay period is already approved.', 400)
    stub = _worker_stub(worker, start, end)
    if stub.get('mixed_currency'):
        return json_error('This period uses more than one currency.', 400)
    stub['status'] = 'approved'
    stub['approved_at'] = stamp(datetime.now(timezone.utc))
    stub['approved_by'] = actor.get('email') or ''
    rows = load_paystubs()
    saved = {
        'id': (existing or {}).get('id') or (max([row.get('id') or 0 for row in rows] or [0]) + 1),
        'worker': worker,
        'period_start': start.isoformat(),
        'period_end': end.isoformat(),
        'status': 'approved',
        'approved_at': stub['approved_at'],
        'approved_by': stub['approved_by'],
        'snapshot': stub,
        'history': (existing or {}).get('history') or [],
    }
    if existing:
        rows = [saved if row.get('id') == existing.get('id') else row for row in rows]
    else:
        rows.append(saved)
    save_paystubs(rows)
    _payroll_audit(actor, 'approve', worker, None, {'period_start': start.isoformat(), 'gross_pay': stub.get('gross_pay')})
    return jsonify(stub)


@app.route('/api/payroll/reopen', methods=['POST'])
@login_required
def reopen_paystub():
    actor, denied = _require_payroll()
    if denied:
        return denied
    data = json_body() or {}
    reason = clean_text(data.get('reason'), 300)
    if not reason:
        return json_error('A reason is required.', 400)
    worker = str(data.get('worker') or '').strip()
    try:
        period_start = date.fromisoformat(str(data.get('period_start') or ''))
    except ValueError:
        return json_error('Period start is not a date.', 400)
    rows = load_paystubs()
    found = next((row for row in rows if row.get('worker') == worker and row.get('period_start') == period_start.isoformat()), None)
    if not found or found.get('status') != 'approved':
        return json_error('That pay period is not approved.', 400)
    history = list(found.get('history') or [])
    history.append({
        'at': stamp(datetime.now(timezone.utc)),
        'by': actor.get('email') or '',
        'reason': reason,
        'snapshot': found.get('snapshot'),
    })
    found['history'] = history
    found['status'] = 'draft'
    found['snapshot'] = None
    found['reopened_at'] = history[-1]['at']
    save_paystubs(rows)
    _payroll_audit(actor, 'reopen', worker, {'period_start': period_start.isoformat()}, {'status': 'draft'}, reason)
    settings = normalize_payroll_settings(load_time_settings())
    start, end = period_containing(period_start, settings)
    return jsonify(_worker_stub(worker, start, end))


@app.route('/api/payroll/summary.csv', methods=['GET'])
@login_required
def payroll_summary_csv():
    import csv
    from io import StringIO
    _actor, denied = _require_payroll()
    if denied:
        return denied
    period, _settings, error = _period_from_request()
    if error:
        return error
    start, end = period
    stubs = [_worker_stub(row['account'], start, end) for row in _payroll_workers()]
    buffer = StringIO()
    writer = csv.writer(buffer)
    writer.writerow(['Gross pay (before taxes)', start.isoformat(), end.isoformat()])
    writer.writerow(['worker', 'name', 'regular_hours', 'overtime_hours', 'regular_pay', 'overtime_pay', 'adjustments', 'gross_pay', 'ytd_gross', 'status'])
    for stub in stubs:
        writer.writerow([
            stub.get('worker'), stub.get('name'), stub.get('regular_hours'), stub.get('overtime_hours'),
            stub.get('regular_pay'), stub.get('overtime_pay'), stub.get('adjustment_total'),
            stub.get('gross_pay') or '', stub.get('ytd_gross') or '', stub.get('status'),
        ])
    return send_file(
        BytesIO(buffer.getvalue().encode('utf-8')),
        mimetype='text/csv', as_attachment=True, download_name='payroll.csv',
    )


@app.route('/api/payroll/summary.pdf', methods=['GET'])
@login_required
def payroll_summary_pdf():
    _actor, denied = _require_payroll()
    if denied:
        return denied
    period, _settings, error = _period_from_request()
    if error:
        return error
    start, end = period
    stubs = [_worker_stub(row['account'], start, end) for row in _payroll_workers()]
    return _payroll_pdf(stubs, start, end, summary=True)


@app.route('/api/payroll/paystub.pdf', methods=['GET'])
@login_required
def paystub_pdf():
    _actor, denied = _require_payroll()
    if denied:
        return denied
    worker = str(request.args.get('worker') or '').strip()
    period, _settings, error = _period_from_request()
    if error:
        return error
    if worker not in {row['account'] for row in _payroll_workers()}:
        return json_error('Unknown worker.', 400)
    start, end = period
    return _payroll_pdf([_worker_stub(worker, start, end)], start, end, summary=False)


def _logo_flowable(width, height, title_style):
    from reportlab.platypus import Image, Paragraph
    for path in (
        os.path.join(app.root_path, 'static', 'logo.png'),
        os.path.join(app.root_path, 'logo.png'),
        'logo.png',
    ):
        if os.path.exists(path):
            return Image(path, width=width, height=height)
    return Paragraph('ORA GLASS', title_style)


def _payroll_pdf(stubs, start, end, summary):
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, HRFlowable

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=letter, leftMargin=0.5 * inch, rightMargin=0.5 * inch,
        topMargin=0.45 * inch, bottomMargin=0.45 * inch,
    )
    styles = getSampleStyleSheet()
    small = ParagraphStyle('PaySmall', parent=styles['Normal'], fontSize=8, leading=10)
    title = ParagraphStyle('PayTitle', parent=styles['Normal'], fontSize=14, fontName='Helvetica-Bold', alignment=1)
    cell = ParagraphStyle('PayCell', parent=styles['Normal'], fontSize=8, leading=10)
    head = ParagraphStyle('PayHead', parent=styles['Normal'], fontSize=8, fontName='Helvetica-Bold', textColor=colors.white)
    logo = _logo_flowable(1.2 * inch, 0.8 * inch, title)
    heading = 'Payroll summary' if summary else 'Paystub'
    elements = [
        Table([[
            logo,
            Paragraph(f'<b>{heading}</b><br/><font size="8">2312 Leatherwood Pl.<br/>Lynden, WA 98264, USA</font>', title),
            Paragraph(f"<font size='8'>{escape(start.isoformat())} to {escape(end.isoformat())}<br/>{escape(GROSS_LABEL)}</font>", small),
        ]], colWidths=[1.5 * inch, 3.2 * inch, 2.6 * inch]),
        Spacer(1, 8),
        HRFlowable(width='100%', thickness=1, color=colors.black),
        Spacer(1, 8),
    ]
    header = ['Worker', 'Regular h', 'OT h', 'Regular pay', 'OT pay', 'Adjustments', 'Gross']
    table_data = [[Paragraph(f'<b>{label}</b>', head) for label in header]]
    for stub in stubs:
        table_data.append([
            Paragraph(escape(stub.get('name') or ''), cell),
            Paragraph(escape(stub.get('regular_hours') or ''), cell),
            Paragraph(escape(stub.get('overtime_hours') or ''), cell),
            Paragraph(escape(format_amount(stub.get('regular_pay')) if stub.get('regular_pay') not in (None, '') else ''), cell),
            Paragraph(escape(format_amount(stub.get('overtime_pay')) if stub.get('overtime_pay') not in (None, '') else ''), cell),
            Paragraph(escape(format_amount(stub.get('adjustment_total')) if stub.get('adjustment_total') not in (None, '') else ''), cell),
            Paragraph(escape(format_amount(stub.get('gross_pay')) if stub.get('gross_pay') not in (None, '') else ''), cell),
        ])
    table = Table(table_data, colWidths=[1.7 * inch, 0.8 * inch, 0.7 * inch, 1.0 * inch, 0.9 * inch, 1.0 * inch, 1.0 * inch])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#9f1830')),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.black),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(table)
    if not summary and stubs:
        stub = stubs[0]
        elements.append(Spacer(1, 10))
        elements.append(Paragraph(
            f"Year-to-date gross: {escape(format_amount(stub.get('ytd_gross') or 0))} {escape(stub.get('currency') or 'USD')}",
            small,
        ))
        for rate in stub.get('rates') or []:
            elements.append(Paragraph(
                f"Rate {escape(rate.get('hourly_rate') or '')} {escape(rate.get('currency') or '')}: "
                f"{escape(rate.get('regular_hours') or '')} regular h, {escape(rate.get('overtime_hours') or '')} OT h",
                small,
            ))
        for adjustment in stub.get('adjustments') or []:
            elements.append(Paragraph(
                f"{escape(adjustment.get('kind') or '')} {escape(adjustment.get('amount') or '')}: {escape(adjustment.get('reason') or '')}",
                small,
            ))
        elements.append(Spacer(1, 8))
        elements.append(Paragraph('Gross pay (before taxes). This is not official tax withholding.', small))
    elif summary:
        elements.append(Spacer(1, 8))
        elements.append(Paragraph('Gross pay (before taxes). This is not official tax withholding.', small))
    doc.build(elements)
    buffer.seek(0)
    name = 'payroll.pdf' if summary else 'paystub.pdf'
    return send_file(buffer, mimetype='application/pdf', as_attachment=True, download_name=name)


@app.cli.command('create-admin')
@click.option('--email', default='', help='Admin email. Defaults to ADMIN_EMAIL.')
@click.option('--name', default='Administrator')
def create_admin_command(email, name):
    """Create or reset an administrator. Reads the password from ADMIN_PASSWORD or a prompt."""
    os.makedirs(data_dir(), exist_ok=True)
    email = email or os.environ.get('ADMIN_EMAIL') or ''
    if not email:
        email = click.prompt('Email')
    password = os.environ.get('ADMIN_PASSWORD')
    if not password:
        password = click.prompt('Password', hide_input=True, confirmation_prompt=True)
    saved = _upsert_admin(email, name, password)
    click.echo(f'Admin {saved} is ready. If ADMIN_PASSWORD is set in the environment, unset it after you sign in.')


@app.cli.command('seed')
@click.option('--links', is_flag=True, help='Print one-time setup links for seeded users who have no password.')
@click.option('--base-url', default='', help='Public origin used in setup links. Defaults to BASE_URL or http://localhost:5000.')
def seed_command(links, base_url):
    """Create the Open Windows customer and users if they are missing. Does not set passwords."""
    os.makedirs(data_dir(), exist_ok=True)
    tokens = apply_seed(issue_links=links)
    click.echo('Seed complete. Open Windows and its users are present. No passwords were written.')
    if not links:
        click.echo('Run with --links to print one-time setup URLs, or generate them from the Users page.')
        return
    base = (base_url or os.environ.get('BASE_URL') or 'http://localhost:5000').rstrip('/')
    if not tokens:
        click.echo('No setup links issued. Those users already have passwords.')
        return
    click.echo('Give each person their link. It works once, expires in 7 days, and is not stored in the clear.')
    for email, token in tokens.items():
        click.echo(f'{email}  {base}/setup-password/{token}')


def _stale_packed_days():
    import packed_reminders
    return packed_reminders.threshold_days()


def _stale_packed_rows(user):
    if not user or not staff_can_order(user):
        return []
    import packed_reminders
    return packed_reminders.stale_orders(load_orders(), threshold=packed_reminders.threshold_days())


def _customer_overdue_panel(user):
    """A customer's own overdue racks, and only when that company turned the alert on."""
    if not user or user.get('role') != 'customer':
        return None
    customer_id = user.get('customer_id') or ''
    customer = load_customers().get(customer_id) or {}
    if not customer.get('show_overdue_racks'):
        return None
    import racks as rack_book
    rows = [
        row for row in rack_book.overdue_rows(rack_book.load_rows())
        if row.get('customer_id') == customer_id
    ]
    return {'count': len(rows), 'rows': rows, 'alert_after': rack_book.alert_days(customer)}


def _overdue_rack_panel(user):
    if not user or user.get('role') != 'admin':
        return None
    import racks as rack_book
    rack_book.backfill_from_orders(load_orders(), user)
    rows = rack_book.overdue_rows(rack_book.load_rows())
    return {'count': len(rows), 'rows': rows[:8]}


def _overdue_report(user):
    if not user or user.get('role') != 'admin':
        return None
    import racks as rack_book
    return rack_book.weekly_report_view()


def _start_background_jobs():
    import packed_reminders
    import quickbooks
    import racks as rack_book
    quickbooks.start_weekly_open_import()
    quickbooks.start_cdc_loop()
    packed_reminders.start_daily_check()
    rack_book.start_weekly_overdue_report()


_start_background_jobs()


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', '5000')), debug=os.environ.get('FLASK_DEBUG') == '1')
