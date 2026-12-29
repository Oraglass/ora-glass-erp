"""IGU price calculation and the pricing workbook loader."""

import logging
import os
import re
import secrets
import warnings

from storage import TIER_ORDER, pricing_search_paths, resolve_pricing_path

logger = logging.getLogger('ora_glass.quoting')

# Workbook temper rows. These are the add-ons the calculator uses.
TEMPER_PRICES = {'4mm': 0.50, '5mm': 0.60, '6mm': 0.65, '8mm': 0.95, '10mm': 1.00, '12mm': 1.20}

# Used only when pricing_base.xlsx cannot be read. Numbers mirror the historical fallback.
FALLBACK_PRICING = [
    {'name': 'Clear Glass 3mm', 'sheet_size': '144"x102"', 'base_price': 0.809445, 'temperable': True, 'annealed': True},
    {'name': 'Clear Glass 4mm', 'sheet_size': '144"x102"', 'base_price': 0.943215, 'temperable': True, 'annealed': True},
    {'name': 'Clear Glass 5mm', 'sheet_size': '144"x102"', 'base_price': 1.216215, 'temperable': True, 'annealed': True},
    {'name': 'Clear Glass 6mm', 'sheet_size': '204"x130"', 'base_price': 1.37865, 'temperable': True, 'annealed': True, 'aliases': ['Clear Glass 6mm Large']},
    {'name': 'Clear Glass 8mm', 'sheet_size': '204"x130"', 'base_price': 2.2932, 'temperable': True, 'annealed': True, 'aliases': ['Clear Glass 8mm Large']},
    {'name': 'Clear Glass 10mm', 'sheet_size': '204"x130"', 'base_price': 2.6607, 'temperable': True, 'annealed': True, 'aliases': ['Clear Glass 10mm Large']},
    {'name': 'Clear Glass 12mm', 'sheet_size': '204"x130"', 'base_price': 3.3222, 'temperable': True, 'annealed': True, 'aliases': ['Clear Glass 12mm Large']},
    {'name': 'Ultra Clear 6mm', 'sheet_size': '144"x102"', 'base_price': 2.93475, 'temperable': True, 'annealed': True},
    {'name': 'Ultra Clear 8mm', 'sheet_size': '144"x102"', 'base_price': 4.0425, 'temperable': True, 'annealed': True},
    {'name': 'Ultra Clear 10mm', 'sheet_size': '144"x102"', 'base_price': 5.74476, 'temperable': True, 'annealed': True},
    {'name': 'Ultra Clear 12mm', 'sheet_size': '144"x102"', 'base_price': 7.73808, 'temperable': True, 'annealed': True},
    {'name': 'Bronze 4mm', 'sheet_size': '130"x84"', 'base_price': 2.22, 'temperable': True, 'annealed': True},
    {'name': 'Bronze 6mm', 'sheet_size': '130"x84"', 'base_price': 3.49, 'temperable': True, 'annealed': True},
    {'name': 'Sandblast 4mm', 'sheet_size': '130"x84"', 'base_price': 1.84, 'temperable': True, 'annealed': True},
    {'name': 'Sandblast 6mm', 'sheet_size': '130"x84"', 'base_price': 2.88, 'temperable': True, 'annealed': True},
    {'name': 'SolarCoat 4mm', 'sheet_size': '130"x84"', 'base_price': 2.18, 'temperable': True, 'annealed': True},
    {'name': 'SolarCoat 6mm', 'sheet_size': '130"x84"', 'base_price': 3.28, 'temperable': True, 'annealed': True},
    {'name': 'Solarban60 4mm', 'sheet_size': '130"x84"', 'base_price': 2.22, 'temperable': True, 'annealed': False},
    {'name': 'Solarban60 6mm', 'sheet_size': '130"x84"', 'base_price': 3.85, 'temperable': True, 'annealed': False},
    {'name': 'Solarban60 VT 4mm', 'sheet_size': '130"x84"', 'base_price': 2.50, 'temperable': True, 'annealed': False},
    {'name': 'Solarban60 VT 6mm', 'sheet_size': '130"x84"', 'base_price': 4.27, 'temperable': True, 'annealed': False},
    {'name': 'LoE 180 4mm', 'sheet_size': '130"x84"', 'base_price': 1.57, 'temperable': True, 'annealed': False},
    {'name': 'LoE 180 6mm', 'sheet_size': '130"x84"', 'base_price': 2.38, 'temperable': True, 'annealed': False},
    {'name': 'LoE 270 4mm', 'sheet_size': '130"x84"', 'base_price': 1.57, 'temperable': True, 'annealed': False},
    {'name': 'LoE 270 6mm', 'sheet_size': '130"x84"', 'base_price': 2.38, 'temperable': True, 'annealed': False},
    {'name': 'LoE 366 4mm', 'sheet_size': '130"x84"', 'base_price': 2.12, 'temperable': True, 'annealed': False},
    {'name': 'LoE 366 6mm', 'sheet_size': '130"x84"', 'base_price': 2.95, 'temperable': True, 'annealed': False},
    {'name': 'LoE Q-180 4mm', 'sheet_size': '130"x84"', 'base_price': 2.21, 'temperable': True, 'annealed': False},
    {'name': 'LoE Q-180 6mm', 'sheet_size': '130"x84"', 'base_price': 2.88, 'temperable': True, 'annealed': False},
    {'name': 'LoE Q-270 4mm', 'sheet_size': '130"x84"', 'base_price': 2.21, 'temperable': True, 'annealed': False},
    {'name': 'LoE Q-270 6mm', 'sheet_size': '130"x84"', 'base_price': 2.88, 'temperable': True, 'annealed': False},
    {'name': 'LoE Q-366 4mm', 'sheet_size': '130"x84"', 'base_price': 3.00, 'temperable': True, 'annealed': False},
    {'name': 'LoE Q-366 6mm', 'sheet_size': '130"x84"', 'base_price': 3.64, 'temperable': True, 'annealed': False},
    {'name': 'LoE i89 4mm', 'sheet_size': '130"x84"', 'base_price': 3.36, 'temperable': True, 'annealed': False},
    {'name': 'LoE i89 6mm', 'sheet_size': '130"x84"', 'base_price': 3.85, 'temperable': True, 'annealed': False},
    {'name': 'Planitherm 4mm', 'sheet_size': '130"x84"', 'base_price': 2.75, 'temperable': True, 'annealed': False},
    {'name': 'Planitherm 6mm', 'sheet_size': '130"x84"', 'base_price': 3.81, 'temperable': True, 'annealed': False},
    {'name': 'Planitherm II EZP 4mm', 'sheet_size': '130"x84"', 'base_price': 2.95, 'temperable': True, 'annealed': False},
    {'name': 'Planitherm II EZP 6mm', 'sheet_size': '130"x84"', 'base_price': 3.81, 'temperable': True, 'annealed': False},
    {'name': 'Planitherm Lux 4mm', 'sheet_size': '130"x84"', 'base_price': 2.61, 'temperable': True, 'annealed': False},
    {'name': 'Planitherm Lux 6mm', 'sheet_size': '130"x84"', 'base_price': 3.51, 'temperable': True, 'annealed': False},
    {'name': 'SKN176 4mm', 'sheet_size': '130"x84"', 'base_price': 3.35, 'temperable': True, 'annealed': False},
    {'name': 'SKN176 6mm', 'sheet_size': '130"x84"', 'base_price': 4.50, 'temperable': True, 'annealed': False},
    {'name': 'SKN176II EZP 4mm', 'sheet_size': '130"x84"', 'base_price': 3.48, 'temperable': True, 'annealed': False},
    {'name': 'SKN176II EZP 6mm', 'sheet_size': '130"x84"', 'base_price': 4.63, 'temperable': True, 'annealed': False},
    {'name': 'Superspacer 10mm / sqf', 'sheet_size': '', 'base_price': 0.73, 'temperable': False, 'annealed': False},
    {'name': 'Superspacer 11mm / sqf', 'sheet_size': '', 'base_price': 0.75, 'temperable': False, 'annealed': False},
    {'name': 'Superspacer 12mm / sqf', 'sheet_size': '', 'base_price': 0.80, 'temperable': False, 'annealed': False},
    {'name': 'Superspacer 14mm / sqf', 'sheet_size': '', 'base_price': 0.85, 'temperable': False, 'annealed': False},
    {'name': 'Superspacer 16mm / sqf', 'sheet_size': '', 'base_price': 0.90, 'temperable': False, 'annealed': False},
    {'name': 'Superspacer 18mm / sqf', 'sheet_size': '', 'base_price': 0.95, 'temperable': False, 'annealed': False},
    {'name': 'Superspacer 20mm / sqf', 'sheet_size': '', 'base_price': 1.00, 'temperable': False, 'annealed': False},
    {'name': 'Technoform 11mm / sqf', 'sheet_size': '', 'base_price': 0.45, 'temperable': False, 'annealed': False},
    {'name': 'Technoform 12mm / sqf', 'sheet_size': '', 'base_price': 0.47, 'temperable': False, 'annealed': False},
    {'name': 'Technoform 14mm / sqf', 'sheet_size': '', 'base_price': 0.51, 'temperable': False, 'annealed': False},
    {'name': 'Technoform 16mm / sqf', 'sheet_size': '', 'base_price': 0.55, 'temperable': False, 'annealed': False},
    {'name': 'Technoform 18mm / sqf', 'sheet_size': '', 'base_price': 0.59, 'temperable': False, 'annealed': False},
    {'name': 'Technoform 20mm / sqf', 'sheet_size': '', 'base_price': 0.63, 'temperable': False, 'annealed': False},
    # Sealant prices are copied from pricing_base.xlsx. Widths match the workbook
    # (10, 11, 12, 14, 16, 18, 20, 24, 26). Technoform prices below are the old
    # fallback only; the workbook prices those rows at 0 and they are not added here.
    {'name': 'Sealant - 10mm Polyurethane', 'sheet_size': '', 'base_price': 0.14831243227223856, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 11mm Polyurethane', 'sheet_size': '', 'base_price': 0.16243742582197554, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 12mm Polyurethane', 'sheet_size': '', 'base_price': 0.16949992259684407, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 14mm Polyurethane', 'sheet_size': '', 'base_price': 0.19774990969631806, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 16mm Polyurethane', 'sheet_size': '', 'base_price': 0.2259998967957921, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 18mm Polyurethane', 'sheet_size': '', 'base_price': 0.2542498838952661, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 20mm Polyurethane', 'sheet_size': '', 'base_price': 0.28249987099474017, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 24mm Polyurethane', 'sheet_size': '', 'base_price': 0.33899984519368814, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 26mm Polyurethane', 'sheet_size': '', 'base_price': 0.3672498322931621, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 10mm Silicone', 'sheet_size': '', 'base_price': 0.1795788450989665, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 11mm Silicone', 'sheet_size': '', 'base_price': 0.19668159225124895, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 12mm Silicone', 'sheet_size': '', 'base_price': 0.20523296582739026, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 14mm Silicone', 'sheet_size': '', 'base_price': 0.23943846013195527, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 16mm Silicone', 'sheet_size': '', 'base_price': 0.27364395443652034, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 18mm Silicone', 'sheet_size': '', 'base_price': 0.30784944874108533, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 20mm Silicone', 'sheet_size': '', 'base_price': 0.3420549430456505, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 24mm Silicone', 'sheet_size': '', 'base_price': 0.4104659316547805, 'temperable': False, 'annealed': False},
    {'name': 'Sealant - 26mm Silicone', 'sheet_size': '', 'base_price': 0.4446714259593455, 'temperable': False, 'annealed': False},
]


def resolve_effective_tier(user, customers, valid_tiers):
    """User override, otherwise the customer company tier, otherwise T2."""
    valid = set(valid_tiers)
    user = user or {}
    override = user.get('tier_override') or ''
    if override in valid:
        return override
    customer = (customers or {}).get(user.get('customer_id') or '') or {}
    tier = customer.get('tier') or ''
    if tier in valid:
        return tier
    if 'T2' in valid:
        return 'T2'
    if not valid_tiers:
        return 'T2'
    return next(iter(valid_tiers))


def _ordered_tier_ids(ids, valid_tiers):
    valid = set(valid_tiers)
    chosen = []
    for tid in ids:
        if tid in valid and tid not in chosen:
            chosen.append(tid)
    ordered = [tid for tid in TIER_ORDER if tid in chosen]
    ordered.extend(tid for tid in chosen if tid not in ordered)
    return ordered


def allowed_tier_ids(user, customers, valid_tiers):
    """Tiers this user may quote at.

    A missing allowed_tiers list is the legacy set: company tier and override.
    An explicit list is used as stored. The company tier is not added to it.
    """
    user = user or {}
    customers = customers or {}
    customer = customers.get(user.get('customer_id') or '') or {}
    company_tier = customer.get('tier') or ''
    override = user.get('tier_override') or ''
    stored = user.get('allowed_tiers', None)
    if stored is None:
        base = [company_tier, override]
        if not _ordered_tier_ids(base, valid_tiers):
            base.append(resolve_effective_tier(user, customers, valid_tiers))
    else:
        base = []
        if isinstance(stored, (list, tuple)):
            base.extend(str(item or '').strip() for item in stored)
    return _ordered_tier_ids(base, valid_tiers)


def default_quote_tier(user, customers, valid_tiers):
    """Tier used when the request does not choose one. Never a tier the user is not allowed."""
    user = user or {}
    if user.get('role') == 'customer':
        allowed = allowed_tier_ids(user, customers, valid_tiers)
        allowed_set = set(allowed)
        override = user.get('tier_override') or ''
        if override in allowed_set:
            return override
        customer = (customers or {}).get(user.get('customer_id') or '') or {}
        company_tier = customer.get('tier') or ''
        if company_tier in allowed_set:
            return company_tier
        if allowed:
            return allowed[0]
        return ''
    return resolve_effective_tier(user, customers, valid_tiers)


def tier_for_request(user, requested, customers, valid_tiers):
    """Tier to price and store.

    Customers may only use an allowed tier. A requested tier outside that list
    is refused (None) instead of priced. Staff may use any known tier.
    """
    user = user or {}
    requested = str(requested or '').strip()
    if user.get('role') == 'customer':
        allowed = set(allowed_tier_ids(user, customers, valid_tiers))
        if requested:
            if requested in allowed:
                return requested
            return None
        chosen = default_quote_tier(user, customers, valid_tiers)
        if chosen in allowed:
            return chosen
        return None
    if requested in set(valid_tiers):
        return requested
    return resolve_effective_tier(user, customers, valid_tiers)


def _markup(cfg, key, fallback):
    try:
        value = float((cfg or {}).get(key))
    except (TypeError, ValueError):
        return fallback
    if value < 0:
        return fallback
    return value


_WIDTH_MM = re.compile(r'(\d+(?:\.\d+)?)\s*mm', re.IGNORECASE)


def component_width_mm(name):
    """Spacer or sealant width. Accepts '14mm', '14 mm', '14MM', and extra spaces."""
    if not name:
        return None
    match = _WIDTH_MM.search(str(name))
    if not match:
        return None
    width = float(match.group(1))
    if width != int(width):
        return None
    return int(width)


def _sealant_names(sealants):
    names = []
    for item in sealants or []:
        name = item.get('name') if isinstance(item, dict) else item
        if name:
            names.append(str(name))
    return names


def _prefer_polyurethane(options):
    """Default material is polyurethane, then silicone, matching the quote screen."""
    for name in options:
        if 'poly' in name.lower():
            return name
    return options[0] if options else None


def suggest_sealant(spacer_name, sealants):
    """Choose the sealant for a spacer.

    Exact width wins. Polyurethane is selected when that width has more than one material.
    Technoform with no exact width uses a sealant 1mm smaller, then 1mm larger.
    Other spacers never use that ±1mm rule: the sealant stays unselected.
    """
    names = _sealant_names(sealants)
    width = component_width_mm(spacer_name)
    if width is None:
        return {
            'selected': None,
            'options': names,
            'message': 'Could not read a spacer width. Choose a sealant.',
            'width': None,
            'match': 'none',
        }
    by_width = {}
    for name in names:
        sealant_width = component_width_mm(name)
        if sealant_width is None:
            continue
        by_width.setdefault(sealant_width, []).append(name)
    technoform = 'techno' in str(spacer_name).lower()
    chosen_width = None
    match = 'none'
    if width in by_width:
        chosen_width = width
        match = 'exact'
    elif technoform and (width - 1) in by_width:
        # Both neighbors can exist. The smaller one is the consistent choice.
        chosen_width = width - 1
        match = 'technoform_narrower'
    elif technoform and (width + 1) in by_width:
        chosen_width = width + 1
        match = 'technoform_wider'
    if chosen_width is None:
        return {
            'selected': None,
            'options': names,
            'message': f'No {width}mm sealant found. Choose a sealant.',
            'width': width,
            'match': 'none',
        }
    options = by_width[chosen_width]
    message = ''
    if match != 'exact':
        message = f'No {width}mm sealant. Using {chosen_width}mm.'
    return {
        'selected': _prefer_polyurethane(options),
        'options': options,
        'message': message,
        'width': width,
        'match': match,
    }


def sealant_match_map(spacers, sealants):
    """Spacer name to the sealant suggestion used by both quote calculators."""
    mapping = {}
    for item in spacers or []:
        name = item.get('name') if isinstance(item, dict) else item
        if name:
            mapping[str(name)] = suggest_sealant(name, sealants)
    return mapping


def area_sqf(width, height, unit):
    """Square feet from a width and height. Millimetres use the same divisor as the size calculator."""
    try:
        wide = float(width)
        high = float(height)
    except (TypeError, ValueError):
        return 0.0
    if wide <= 0 or high <= 0:
        return 0.0
    if str(unit or 'in').lower() == 'mm':
        return (wide * high) / 92903.04
    return (wide * high) / 144


def reprice_size_line(spec, pcs, tier, currency, pricing, tiers, fx_rate=None, **price_options):
    """Price one per-size line in the quote currency.

    The USD sell price comes from the price list. CAD multiplies that once by the
    ERP exchange rate stored on the quote, not by a fixed 1.40 factor.
    """
    usd = calculate_price_sqf(spec, tier, pricing, tiers, **{
        key: price_options[key]
        for key in ('temper_prices', 'tier5_scale', 'unknown_temper', 'extra_per_sqf', 'triple_factor')
        if key in price_options
    })
    if str(currency or 'usd').lower() == 'cad':
        if fx_rate in (None, ''):
            import currency_rules
            from datetime import date
            rate, _effective = currency_rules.rate_on(date.today())
        else:
            rate = float(fx_rate)
    else:
        rate = 1.0
    sqf = area_sqf((spec or {}).get('width'), (spec or {}).get('height'), (spec or {}).get('unit'))
    try:
        minimum_sqf = float(price_options.get('minimum_sqf') or 0)
    except (TypeError, ValueError):
        minimum_sqf = 0.0
    if minimum_sqf < 0:
        minimum_sqf = 0.0
    billed = sqf
    if minimum_sqf > 0 and sqf < minimum_sqf:
        billed = minimum_sqf
    price_sqf = round(usd * rate, 2)
    price_pc = round(usd * billed * rate, 2)
    try:
        pieces = int(pcs or 1)
    except (TypeError, ValueError):
        pieces = 1
    if pieces < 1:
        pieces = 1
    total = round(price_pc * pieces, 2)
    minimum_charge = float(price_options.get('minimum_charge') or 0)
    if minimum_charge > 0 and total < minimum_charge:
        total = round(minimum_charge, 2)
        price_pc = round(total / pieces, 2)
    return {
        'sqf': round(billed, 2),
        'real_sqf': round(sqf, 2),
        'minimum_sqf': round(minimum_sqf, 4) if minimum_sqf > 0 else 0,
        'price_sqf': price_sqf,
        'price_pc': price_pc,
        'pcs': pieces,
        'total': total,
    }


def _live_glass_rows():
    """Priced catalog glass, including temperable and annealed flags."""
    try:
        import pricing_catalog
        glass, _spacers, _sealants = pricing_catalog.material_lists()
        return glass
    except Exception:
        logger.exception('Could not load catalog glass flags for temper defaults')
        return []


def heuristic_temper_flags(name):
    """Last-resort Annealed/Tempered guess when a name is missing from the catalog."""
    text = str(name or '').strip().lower()
    if not text or text == 'n/a':
        return False, False
    is_q = 'q-' in text
    is_vt = ' vt' in text
    is_ht = bool(re.search(r'\bht\b', text))
    can_temper = is_q or is_vt or is_ht or any(
        token in text for token in ('clear', 'solarcoat', 'bronze', 'ezp', 'sandblast')
    )
    can_anneal = not is_q and not is_vt and not is_ht
    return can_temper, can_anneal


def catalog_temper_flags(name, rows=None):
    """Catalog (temperable, annealed) flags for a glass name, or None if unknown."""
    text = str(name or '').strip()
    if not text or text.lower() == 'n/a':
        return None
    lookup = rows if rows is not None else _live_glass_rows()
    item = _find_named(lookup, text)
    if not item:
        return None
    if 'temperable' not in item and 'annealed' not in item:
        return None
    return bool(item.get('temperable', True)), bool(item.get('annealed', True))


def temper_flags(name, rows=None):
    """Whether this glass may be tempered and annealed. Catalog flags win."""
    found = catalog_temper_flags(name, rows)
    if found is not None:
        return found
    return heuristic_temper_flags(name)


def temper_flags_map(rows):
    """Each glass name maps to the catalog temperable and annealed flags."""
    result = {}
    for item in rows or []:
        name = item.get('name')
        if not name:
            continue
        result[name] = {
            'temperable': bool(item.get('temperable', True)),
            'annealed': bool(item.get('annealed', True)),
        }
    return result


def default_temper(name, rows=None):
    """The temper the quote form selects when this glass is chosen.

    Catalog temperable/annealed flags decide the default. Tempered is selected
    only when the glass can be tempered and cannot be annealed, such as
    Solarban60 VT, LoE Q, or ClimaGuard HT. Glass that allows both, including
    LoE i89, stays Annealed until the user chooses Tempered. A name missing
    from the catalog falls back to the old name heuristic.
    """
    text = str(name or '').strip().lower()
    if not text or text == 'n/a':
        return 'n/a'
    can_temper, can_anneal = temper_flags(name, rows)
    if can_temper and not can_anneal:
        return 'yes'
    return 'n/a'


def temper_partner(item, rows, want_temper):
    """The other product in this family that can be used the requested way.

    Same thickness and, when several sheets share a family, the same surcharge.
    A dedicated annealed-only or temperable-only row wins over one that can do both.
    Empty when this product is already allowed, or when no counterpart exists.
    """
    if not item:
        return ''
    family = item.get('family') or glass_family(item.get('name') or '')
    thickness = str(item.get('thickness') or '')
    tariff = item.get('tariff_percent')
    pool = []
    for row in rows or []:
        if not row or row.get('name') == item.get('name'):
            continue
        row_family = row.get('family') or glass_family(row.get('name'))
        if row_family != family:
            continue
        if thickness and str(row.get('thickness') or '') and str(row.get('thickness')) != thickness:
            continue
        if want_temper and not row.get('temperable'):
            continue
        if not want_temper and not row.get('annealed'):
            continue
        pool.append(row)
    if not pool:
        return ''
    same_tariff = [row for row in pool if row.get('tariff_percent') == tariff]
    candidates = same_tariff or pool
    if want_temper:
        exclusive = [row for row in candidates if row.get('temperable') and not row.get('annealed')]
    else:
        exclusive = [row for row in candidates if row.get('annealed') and not row.get('temperable')]
    chosen = sorted(exclusive or candidates, key=lambda row: row.get('name') or '')
    return chosen[0].get('name') or ''


def temper_switch_map(rows):
    """Each glass name maps to the product to select for Annealed and for Tempered.

    The value is the product itself when it can be used that way. It is a counterpart
    when this product cannot, and empty when nothing in the family can.
    """
    result = {}
    for item in rows or []:
        name = item.get('name')
        if not name:
            continue
        if item.get('annealed'):
            annealed = name
        else:
            annealed = temper_partner(item, rows, False)
        if item.get('temperable'):
            tempered = name
        else:
            tempered = temper_partner(item, rows, True)
        result[name] = {'annealed': annealed, 'tempered': tempered}
    return result


def temper_pairs(rows):
    """Unique (annealed name, temperable name) pairs. Names are the catalog strings."""
    found = set()
    for choice in temper_switch_map(rows).values():
        annealed = choice.get('annealed') or ''
        tempered = choice.get('tempered') or ''
        if annealed and tempered and annealed != tempered:
            found.add((annealed, tempered))
    return sorted(found)


def glass_family(name):
    """Shared key for an annealed product and its temperable twin (II EZP, Q-, VT)."""
    text = str(name or '')
    text = re.sub(r'\s+\d{3,5}x\d{3,5}.*$', '', text)
    text = re.sub(r'\s+tariff\s+[\d.]+%.*$', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\s+surcharge\s+[\d.]+%.*$', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\s+II\s+EZP', ' ', text, flags=re.IGNORECASE)
    text = re.sub(r'II\s+EZP', ' ', text, flags=re.IGNORECASE)
    text = re.sub(r'\s+VT\b', ' ', text, flags=re.IGNORECASE)
    text = re.sub(r'\bQ-', '', text)
    if 'climaguard' in text.lower():
        text = re.sub(r'\s+HT\b', ' ', text, flags=re.IGNORECASE)
        text = re.sub(r'\b53/23\b', '53', text)
        text = re.sub(r'\b62/27\b', '62', text)
    return re.sub(r'\s+', ' ', text).strip().lower()


_RETIRED_CLEAR_LARGE = re.compile(r'(?i)^clear glass (\d+mm) large$')


def retired_clear_large_name(name):
    """Standard jumbo Clear Glass name for a retired Large row, or blank."""
    match = _RETIRED_CLEAR_LARGE.match(str(name or '').strip())
    if not match:
        return ''
    return f'Clear Glass {match.group(1)}'


def _find_named(pricing, name):
    for row in pricing or []:
        if row.get('name') == name:
            return row
        if name and name in (row.get('aliases') or []):
            return row
    standard = retired_clear_large_name(name)
    if standard:
        for row in pricing or []:
            if row.get('name') == standard:
                return row
    return None


def _glass_for(pricing, name, temper):
    """Pick the annealed or temperable row when the selected product cannot be used that way.

    A row with no temperable/annealed flags keeps today's behavior: the named
    price, plus a flat temper add-on when tempering is selected.
    """
    item = _find_named(pricing, name)
    if not item:
        return None
    if 'temperable' not in item and 'annealed' not in item:
        return item
    want_temper = str(temper or '') == 'yes'
    allowed = item.get('temperable', True) if want_temper else item.get('annealed', True)
    if allowed:
        return item
    family = item.get('family') or glass_family(item.get('name') or name)
    thickness = str(item.get('thickness') or '')
    tariff = item.get('tariff_percent')
    pool = []
    for row in pricing or []:
        row_family = row.get('family') or glass_family(row.get('name'))
        if row_family != family:
            continue
        if thickness and row.get('thickness') and str(row.get('thickness')) != thickness:
            continue
        if want_temper and not row.get('temperable'):
            continue
        if not want_temper and not row.get('annealed'):
            continue
        pool.append(row)
    if not pool:
        return item
    same = [row for row in pool if row.get('tariff_percent') == tariff]
    return (same or pool)[0]


def calculate_price_sqf(
    data, tier, pricing, tiers, temper_prices=None, *,
    tier5_scale=2, unknown_temper=0.65, extra_per_sqf=0.0, triple_factor=1.0,
):
    """Per-square-foot sell price. Sealants use the spacer markup, matching the existing engine.

    Tier 5 multiplies each glass, spacer, sealant, and temper add-on by the same scale.
    The default scale is 2, so Tier 5 is exactly twice Tier 2, including temper. Other
    tiers use scale 1, so their temper add-on stays the flat tempering amount.
    extra_per_sqf is added once and is not scaled.
    """
    from production import normalize_igu_spec
    data = normalize_igu_spec(data)
    temper_prices = TEMPER_PRICES if temper_prices is None else temper_prices
    try:
        scale = float(tier5_scale) if tier == 'T5' else 1.0
    except (TypeError, ValueError):
        scale = 2.0 if tier == 'T5' else 1.0
    if scale < 0:
        scale = 0.0
    try:
        temper_fallback = float(unknown_temper)
    except (TypeError, ValueError):
        temper_fallback = 0.65
    try:
        third = float(triple_factor)
    except (TypeError, ValueError):
        third = 1.0
    try:
        extra = float(extra_per_sqf or 0)
    except (TypeError, ValueError):
        extra = 0.0
    source = 'T2' if tier == 'T5' else tier
    cfg = (tiers or {}).get(source) or (tiers or {}).get('T2') or {}
    glass_markup = _markup(cfg, 'glass_markup', 0.40)
    spacer_markup = _markup(cfg, 'spacer_markup', 0.40)
    total = 0.0
    for key in ('glass1', 'glass2', 'glass3'):
        name = data.get(key) or ''
        if not name or name == 'n/a':
            continue
        item = _glass_for(pricing, name, data.get(key.replace('glass', 'temper')))
        if not item:
            continue
        line = round(float(item['base_price']) * (1 + glass_markup), 2) * scale
        if key == 'glass3':
            line *= third
        total += line
        if data.get(key.replace('glass', 'temper')) == 'yes':
            thick = str(item.get('thickness') or '')
            if not thick.endswith('mm'):
                last = name.split()[-1] if name else ''
                thick = last if str(last).endswith('mm') else thick
            total += temper_prices.get(thick, temper_fallback) * scale
    for key in ('spacer1', 'spacer2', 'sealant1', 'sealant2'):
        name = data.get(key) or ''
        if not name or name == 'n/a':
            continue
        item = next((row for row in pricing if row['name'] == name), None)
        if not item:
            continue
        total += round(float(item['base_price']) * (1 + spacer_markup), 2) * scale
    total += extra
    return round(total, 2)


_REGULAR_CLEAR = re.compile(r'^clear glass \d+mm$', re.IGNORECASE)


def is_regular_clear(name):
    """A standard clear lite, not the Large or Jumbo sheet of the same thickness."""
    return bool(_REGULAR_CLEAR.match(str(name or '').strip()))


def clear_vitro_label(name):
    """Quote-form label for a large clear sheet. The stored price name stays unchanged."""
    match = re.match(r'(?i)^clear glass (\d+mm) large$', str(name or '').strip())
    if not match:
        return ''
    return f'Clear Vitro {match.group(1)}'


CLEAR_VITRO_REMARK = 'Clear Vitro'
CLEAR_VITRO_REQUIRED = 'Size exceeds regular clear limit, Clear Vitro required'
_LARGE_CLEAR = re.compile(r'(?i)^clear glass \d+mm large$')


def uses_clear_vitro(spec):
    """True when any lite is a large clear sheet (shown as Clear Vitro)."""
    if not isinstance(spec, dict):
        return False
    return any(_LARGE_CLEAR.match(str(spec.get(key) or '').strip()) for key in ('glass1', 'glass2', 'glass3'))


def _sheet_by_name(pricing):
    sheets = {}
    for row in pricing or []:
        if not isinstance(row, dict):
            continue
        name = row.get('name')
        size = row.get('sheet_size') or ''
        if name and size:
            sheets[name] = size
    return sheets


def _pricing_rows():
    import pricing_catalog
    return pricing_catalog.calc_options().get('pricing') or []


def clear_vitro_switch_needed(spec, pricing=None):
    """True when an oversized regular clear lite still has a Large fallback row."""
    rows = pricing if pricing is not None else _pricing_rows()
    names = [row.get('name') for row in rows or [] if isinstance(row, dict)]
    return any(clear_vitro_for(name, names) for name in oversized_clear_lites(spec, rows))


def oversized_clear_lites(spec, pricing=None):
    """Regular clear lites that do not fit the sheet. Large and Jumbo clear do not."""
    if not isinstance(spec, dict):
        return []
    sheets = _sheet_by_name(pricing if pricing is not None else _pricing_rows())
    found = []
    for key in ('glass1', 'glass2', 'glass3'):
        name = spec.get(key)
        if exceeds_regular_clear_limit(
            name, sheets.get(name), spec.get('width'), spec.get('height'), spec.get('unit') or 'in',
        ):
            found.append(name)
    return found


def with_clear_vitro_remark(remarks, spec, pricing=None):
    """Keep the Clear Vitro note on a line.

    A large clear sheet appends "Clear Vitro". A regular clear lite that is
    bigger than its sheet keeps "Size exceeds regular clear limit, Clear Vitro
    required", the same sentence as the size calculator.
    """
    text = str(remarks or '').strip()
    if uses_clear_vitro(spec):
        if not re.search(r'(?i)(?<!\w)clear vitro(?!\w)', text):
            text = f'{text} {CLEAR_VITRO_REMARK}'.strip() if text else CLEAR_VITRO_REMARK
    if clear_vitro_switch_needed(spec, pricing) and CLEAR_VITRO_REQUIRED.casefold() not in text.casefold():
        text = f'{text} {CLEAR_VITRO_REQUIRED}'.strip() if text else CLEAR_VITRO_REQUIRED
    return text


def clear_vitro_for(name, names):
    """The same-thickness Large clear row, or blank when that thickness has none."""
    match = re.match(r'(?i)^clear glass (\d+mm)$', str(name or '').strip())
    if not match:
        return ''
    wanted = f'clear glass {match.group(1)} large'
    for candidate in names or []:
        if str(candidate).strip().lower() == wanted:
            return candidate
    return ''


def sheet_limit_inches(sheet_size):
    """Sheet Width x Sheet Height from the pricing row, in inches."""
    match = re.search(r'(\d+(?:\.\d+)?)"x(\d+(?:\.\d+)?)"', str(sheet_size or ''))
    if not match:
        return None
    return float(match.group(1)), float(match.group(2))


def exceeds_regular_clear_limit(name, sheet_size, width, height, unit='in'):
    """True when a regular clear lite does not fit its sheet in either direction.

    The limit is that row's sheet size. A piece that fits when turned still fits.
    Large and Jumbo clear are not regular clear, so they do not raise this flag.
    """
    if not is_regular_clear(name):
        return False
    limit = sheet_limit_inches(sheet_size)
    try:
        wide = float(width)
        high = float(height)
    except (TypeError, ValueError):
        return False
    if not limit or wide <= 0 or high <= 0:
        return False
    if str(unit or 'in').lower() == 'mm':
        wide, high = wide / 25.4, high / 25.4
    sheet_w, sheet_h = limit
    fits = (wide <= sheet_w and high <= sheet_h) or (wide <= sheet_h and high <= sheet_w)
    return not fits


def classify(pricing):
    glass, spacers, sealants = [], [], []
    for item in pricing:
        name = item['name'].lower()
        if 'spacer' in name or 'technoform' in name:
            spacers.append(item)
        elif 'sealant' in name:
            sealants.append(item)
        elif 'mm' in name and 'tempering' not in name and 'desic' not in name:
            glass.append(item)
    return glass, spacers, sealants


def _workbook_base(row):
    """Workbook base, or raw × (1 + surcharge %) × (1 + waste %) when the cached formula is empty."""
    try:
        cached = float(row[8]) if row[8] not in (None, '') else 0.0
    except (TypeError, ValueError):
        cached = 0.0
    if cached:
        return cached
    try:
        raw = float(row[4])
        surcharge = float(row[5] or 0)
        waste = float(row[7] or 0)
    except (TypeError, ValueError, IndexError):
        return 0.0
    return raw * (1 + surcharge / 100.0) * (1 + waste / 100.0)


def load_pricing_workbook(path):
    import openpyxl

    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', message='Data Validation extension is not supported')
        workbook = openpyxl.load_workbook(path, data_only=True)
    if 'pricelist' not in workbook.sheetnames:
        raise ValueError('pricelist sheet not found')
    sheet = workbook['pricelist']
    pricing = []
    seen = set()

    def add(item):
        if item['name'] in seen:
            logger.warning('Skipping duplicate price row %s', item['name'])
            return
        seen.add(item['name'])
        pricing.append(item)

    for row in sheet.iter_rows(min_row=2, values_only=True):
        if not row or not row[0]:
            continue
        name = str(row[0]).strip()
        lowered = name.lower()
        # Tempering and desiccant are add-ons, not lites. Temper prices stay in TEMPER_PRICES.
        if lowered.startswith('tempering') or 'desic' in lowered:
            continue
        base = _workbook_base(row)
        if not base:
            continue
        item = {
            'thickness': str(row[1]) if row[1] else '',
            'sheet_size': f'{row[2]}"x{row[3]}"' if row[2] and row[3] else '',
            'base_price': base,
            'temperable': True,
            'annealed': True,
        }
        if '180/270' in name:
            add({**item, 'name': name.replace('180/270', '180')})
            add({**item, 'name': name.replace('180/270', '270')})
        else:
            add({**item, 'name': name})
    if not pricing:
        raise ValueError('pricelist was empty')
    return pricing


def _announce_pricing(message):
    """Print as well as log. Render captured the old print() line, not the logger."""
    print(message, flush=True)
    logger.warning(message)


def load_pricing(path=None):
    if path:
        candidates = [os.path.abspath(path)]
    else:
        candidates = pricing_search_paths()
    chosen = next((candidate for candidate in candidates if os.path.isfile(candidate)), None)
    try:
        if not chosen:
            raise FileNotFoundError('pricing_base.xlsx not found')
        pricing = load_pricing_workbook(chosen)
        _announce_pricing(f'Pricing loaded: {len(pricing)} items from {chosen}')
        return pricing, chosen
    except Exception:
        logger.exception('Pricing load error for %s; using built-in fallback', chosen or candidates)
        fallback = [dict(item) for item in FALLBACK_PRICING]
        tried = ', '.join(candidates) if candidates else '(none)'
        _announce_pricing(
            f'Pricing loaded: {len(fallback)} items from built-in fallback. '
            f'Workbook not found or unreadable. Tried: {tried}'
        )
        return fallback, None


SURCHARGE_KIND = 'irregular_surcharge'
DWG_KIND = 'dwg_creation'
DEFAULT_IRREGULAR_RATE = 50.0
DEFAULT_DWG_FEE = 50.0
DRAWING_NOTE = 'A CAD drawing (DWG) will be required for irregular shapes when the order is placed.'


def _surcharge_rate(value, fallback):
    try:
        rate = round(float(value), 2)
    except (TypeError, ValueError):
        rate = round(float(fallback), 2)
    if rate < 0:
        rate = round(float(fallback), 2)
    return rate


def _piece_count(value):
    try:
        pieces = int(value or 1)
    except (TypeError, ValueError):
        pieces = 1
    return pieces if pieces >= 1 else 1


def irregular_surcharge_line(description, pcs, rate):
    """Flat per-piece surcharge. The rate is not a tier markup."""
    pieces = _piece_count(pcs)
    amount = _surcharge_rate(rate, DEFAULT_IRREGULAR_RATE)
    label = f"Irregular shape surcharge – {description or 'Glass'}"
    return {
        'kind': SURCHARGE_KIND,
        'item_type': 'service',
        'name': label,
        'description': label,
        'pcs': pieces,
        'qty': pieces,
        'unit_price': amount,
        'price_pc': amount,
        'price_sqf': 0,
        'sqf': 0,
        'total': round(amount * pieces, 2),
        'surcharge_rate': amount,
    }


def expand_irregular_lines(items, default_rate=DEFAULT_IRREGULAR_RATE):
    """Put a surcharge line after each irregular glass line. Stored rates stay as saved."""
    rows = [item for item in items or [] if isinstance(item, dict)]
    result = []
    index = 0
    while index < len(rows):
        item = dict(rows[index])
        if item.get('kind') in {SURCHARGE_KIND, DWG_KIND}:
            index += 1
            continue
        following = rows[index + 1] if index + 1 < len(rows) else None
        irregular = bool(item.get('irregular_shape') or item.get('irregular'))
        stored = None
        if irregular and isinstance(following, dict) and following.get('kind') == SURCHARGE_KIND:
            stored = following.get('surcharge_rate', following.get('price_pc', following.get('unit_price')))
            index += 1
        elif item.get('surcharge_rate') not in (None, ''):
            stored = item.get('surcharge_rate')
        item['irregular_shape'] = irregular
        import documents
        documents.sync_line_name(item)
        if irregular:
            if not item.get('line_id'):
                item['line_id'] = secrets.token_hex(4)
            rate = _surcharge_rate(stored if stored not in (None, '') else default_rate, default_rate)
            item['surcharge_rate'] = rate
            pieces = item.get('pcs') if item.get('pcs') not in (None, '', '-') else item.get('qty')
            result.append(item)
            result.append(irregular_surcharge_line(item.get('name') or 'Glass', pieces, rate))
        else:
            item.pop('surcharge_rate', None)
            result.append(item)
        index += 1
    return result


def dwg_creation_line(line_id, rate):
    """One flat charge for a drawing that was not supplied as a DWG file."""
    amount = _surcharge_rate(rate, DEFAULT_DWG_FEE)
    return {
        'kind': DWG_KIND,
        'item_type': 'service',
        'name': 'DWG drawing creation',
        'description': 'DWG drawing creation',
        'drawing_for': line_id,
        'pcs': 1,
        'qty': 1,
        'unit_price': amount,
        'price_pc': amount,
        'price_sqf': 0,
        'sqf': 0,
        'total': amount,
        'surcharge_rate': amount,
    }


def irregular_glass_lines(items):
    return [
        item for item in items or []
        if isinstance(item, dict) and item.get('irregular_shape') and item.get('kind') != SURCHARGE_KIND
    ]
