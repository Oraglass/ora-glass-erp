"""Production-software product IDs and the order Excel export.

Product IDs come from the MAC_IGU sheet, the last tab of pricing_base.xlsx.
The factory's own list, factory_products.json, supplies the Product Name written
to the production Excel file, including a trailing space when the factory has one.
A blank ID is normal: the production software assigns one after import.
"""

import copy
import math
import os
import re
import warnings
from datetime import datetime

from openpyxl import Workbook, load_workbook

from copy_notes import strip_copy_history
from quoting import DWG_KIND, SURCHARGE_KIND, with_clear_vitro_remark
from storage import (
    VANCOUVER,
    atomic_write_json,
    data_dir,
    lock_for,
    read_json,
    resolve_pricing_path,
)

PRODUCTION_HEADERS = (
    'Serial Number',
    'Floor Code',
    'Product ID',
    'Product Name',
    'Unit Price',
    'Width(mm)',
    'Height(mm)',
    'Width(In)',
    'Height(In)',
    'Quantity',
    'Remarks',
)

MM_PER_INCH = 25.4


def production_catalog_path():
    return os.path.join(data_dir(), 'production_products.json')


def export_settings_path():
    return os.path.join(data_dir(), 'production_export_settings.json')


PRODUCTION_TABS = (
    {'id': 'ids', 'label': 'Production IDs'},
    {'id': 'excel', 'label': 'Production Excel export'},
    {'id': 'factory', 'label': 'Factory product list'},
)


def load_export_settings():
    raw = read_json(export_settings_path(), {})
    if not isinstance(raw, dict):
        raw = {}
    flag = raw.get('generate_on_confirm', True)
    if isinstance(flag, str):
        flag = flag.strip().lower() not in {'0', 'false', 'off', 'no'}
    return {'generate_on_confirm': bool(flag)}


def save_export_settings(generate_on_confirm):
    path = export_settings_path()
    with lock_for(path):
        atomic_write_json(path, {'generate_on_confirm': bool(generate_on_confirm)})
    return load_export_settings()


def _six(value):
    """Six decimal places, cut off rather than rounded, matching 1000 mm -> 39.370078."""
    return math.trunc(float(value) * 1_000_000) / 1_000_000


def dimensions_mm_in(width, height, unit):
    """Both millimetres and inches, whichever unit the line was entered in."""
    try:
        wide = float(width)
        high = float(height)
    except (TypeError, ValueError):
        return None, None, None, None
    if str(unit or 'in').lower() == 'mm':
        width_mm, height_mm = wide, high
    else:
        width_mm, height_mm = wide * MM_PER_INCH, high * MM_PER_INCH
    return (
        round(width_mm, 6),
        round(height_mm, 6),
        _six(width_mm / MM_PER_INCH),
        _six(height_mm / MM_PER_INCH),
    )


def _collapse(text):
    return re.sub(r'\s+', ' ', str(text or '')).strip()


def glass_token(name, tempered=False):
    """ERP glass name to the production makeup token. Jumbo and Large share the lite name."""
    text = _collapse(name).replace(' Jumbo', '').replace(' Large', '').replace(' / sqf', '')
    match = re.search(r'(\d+(?:\.\d+)?)mm', text)
    if not match:
        return ''
    rest = _collapse(re.sub(r'\d+(?:\.\d+)?mm', '', text))
    token = f'{match.group(1)}mm{rest}'
    if tempered:
        token += ' Tempered'
    return token


def spacer_token(name, sealant):
    match = re.search(r'(\d+)mm', str(name or ''))
    if not match:
        return ''
    kind = 'Technoform' if 'techno' in str(name).lower() else 'SuperSpacer'
    seal = 'Silicone' if sealant and 'silicone' in str(sealant).lower() else 'Polysulfide'
    return f'{match.group(1)}mm{kind} with Argon({seal})'


def igu_match_key(text):
    """Identity of a build. Spaces around '+' do not make a different IGU."""
    collapsed = re.sub(r'\s*\+\s*', '+', _collapse(text))
    return collapsed.casefold()


def _split_plus(text):
    return [part.strip() for part in re.split(r'\s*\+\s*', str(text or '')) if part.strip()]


def _thickness_token(value):
    text = str(value)
    if text.endswith('.0'):
        text = text[:-2]
    return text


def structure_key_from_code(code):
    """Build identity from a factory Product Code. Spacing around '+' is ignored."""
    parts = []
    for raw in _split_plus(code):
        folded = raw.casefold()
        if 'superspacer' in folded or 'technoform' in folded:
            match = re.match(
                r'^(\d+(?:\.\d+)?)(SuperSpacer|Technoform) with Argon\(([^)]+)\)$',
                raw, re.IGNORECASE,
            )
            if not match:
                return ''
            mm, kind, seal = match.groups()
            parts.append(f'{_thickness_token(mm)}|{kind.casefold()}|{seal.casefold()}')
            continue
        match = re.match(r'^(T)?(\d+(?:\.\d+)?)(.+)$', raw, re.IGNORECASE)
        if not match:
            return ''
        temper, mm, name = match.groups()
        flag = 't' if temper else 'a'
        parts.append(f'{flag}|{_thickness_token(mm)}|{_collapse(name).casefold()}')
    return '+'.join(parts)


def structure_key_from_makeup(makeup):
    """Same identity as a Product Code, read from an ERP makeup string."""
    parts = []
    for raw in _split_plus(makeup):
        folded = raw.casefold()
        if 'superspacer' in folded or 'technoform' in folded:
            match = re.match(
                r'^(\d+(?:\.\d+)?)mm(SuperSpacer|Technoform) with Argon\(([^)]+)\)$',
                raw, re.IGNORECASE,
            )
            if not match:
                return ''
            mm, kind, seal = match.groups()
            parts.append(f'{_thickness_token(mm)}|{kind.casefold()}|{seal.casefold()}')
            continue
        tempered = folded.endswith(' tempered')
        body = re.sub(r'\s+tempered$', '', raw, flags=re.IGNORECASE).strip()
        match = re.match(r'^(\d+(?:\.\d+)?)mm(.+)$', body, re.IGNORECASE)
        if not match:
            return ''
        mm, name = match.groups()
        flag = 't' if tempered else 'a'
        parts.append(f'{flag}|{_thickness_token(mm)}|{_collapse(name).casefold()}')
    return '+'.join(parts)


def makeup_from_code(code):
    """ERP makeup for a factory Product Code, so the build can be looked up."""
    parts = []
    for raw in _split_plus(code):
        folded = raw.casefold()
        if 'superspacer' in folded or 'technoform' in folded:
            match = re.match(
                r'^(\d+(?:\.\d+)?)(SuperSpacer|Technoform) with Argon\(([^)]+)\)$',
                raw, re.IGNORECASE,
            )
            if not match:
                return ''
            mm, kind, seal = match.groups()
            parts.append(f'{_thickness_token(mm)}mm{kind} with Argon({seal})')
            continue
        match = re.match(r'^(T)?(\d+(?:\.\d+)?)(.+)$', raw, re.IGNORECASE)
        if not match:
            return ''
        temper, mm, name = match.groups()
        token = f'{_thickness_token(mm)}mm{_collapse(name)}'
        if temper:
            token += ' Tempered'
        parts.append(token)
    return join_makeup(parts)


def _format_total_mm(total):
    if abs(total - round(total)) < 1e-9:
        return str(int(round(total)))
    return str(total)


def _factory_class_name(lites):
    """The five factory class names. Mixed builds use the annealed-plus-tempered class."""
    tempered = [bool(lite.get('tempered')) for lite in lites]
    if len(lites) >= 3:
        if tempered and all(tempered):
            return 'Tempered triple IGU'
        if tempered and not any(tempered):
            return 'Annealed Triple IGU'
        return 'Annealed + Tempered IGU'
    if tempered and all(tempered):
        return 'Tempered IGU'
    if not any(tempered):
        return 'Annealed IGU'
    return 'Annealed + Tempered IGU'


def _sequence_from_code(code):
    sequence = []
    for raw in _split_plus(code):
        folded = raw.casefold()
        if 'superspacer' in folded or 'technoform' in folded:
            match = re.match(
                r'^(\d+(?:\.\d+)?)(SuperSpacer|Technoform) with Argon\(([^)]+)\)$',
                raw, re.IGNORECASE,
            )
            if not match:
                return []
            mm, kind, seal = match.groups()
            sequence.append({
                'type': 'spacer', 'mm': _thickness_token(mm), 'kind': kind, 'seal': seal,
            })
            continue
        match = re.match(r'^(T)?(\d+(?:\.\d+)?)(.+)$', raw, re.IGNORECASE)
        if not match:
            return []
        temper, mm, name = match.groups()
        sequence.append({
            'type': 'lite', 'mm': _thickness_token(mm), 'name': _collapse(name),
            'tempered': bool(temper),
        })
    return sequence


def sequence_from_spec(spec):
    """Lites and spacers in factory order. Empty when the spec is not an IGU."""
    spec = normalize_igu_spec(spec)
    sequence = []
    for index in (1, 2, 3):
        glass = spec.get(f'glass{index}') or ''
        if not glass or str(glass).strip().lower() == 'n/a':
            continue
        token = glass_token(glass, False)
        match = re.match(r'^(\d+(?:\.\d+)?)mm(.+)$', token or '')
        if not match:
            return []
        sequence.append({
            'type': 'lite',
            'mm': _thickness_token(match.group(1)),
            'name': _collapse(match.group(2)),
            'tempered': spec.get(f'temper{index}') == 'yes',
        })
        spacer = spec.get(f'spacer{index}') or ''
        if spacer and str(spacer).strip().lower() != 'n/a' and index < 3:
            spacer_name = spacer_token(spacer, spec.get(f'sealant{index}'))
            gap = re.match(
                r'^(\d+(?:\.\d+)?)mm(SuperSpacer|Technoform) with Argon\(([^)]+)\)$',
                spacer_name or '', re.IGNORECASE,
            )
            if not gap:
                return []
            sequence.append({
                'type': 'spacer', 'mm': _thickness_token(gap.group(1)),
                'kind': gap.group(2), 'seal': gap.group(3),
            })
    return sequence


def suggest_factory_from_sequence(sequence):
    """Factory Product Name, Product Code, and Class for one build.

    Spacing follows the dominant pattern in the factory list: a space before
    '+' after Tempered on an all-tempered unit, and a trailing space when the
    name ends on a tempered lite. Annealed units stay tight and have no
    trailing space.
    """
    if not sequence or not any(part.get('type') == 'lite' for part in sequence):
        return None
    lites = [part for part in sequence if part.get('type') == 'lite']
    class_name = _factory_class_name(lites)
    all_tempered = bool(lites) and all(part.get('tempered') for part in lites)
    built = ''
    total = 0.0
    code_parts = []
    for part in sequence:
        total += float(part['mm'])
        if part.get('type') == 'lite':
            text = f"{part['mm']}mm{part['name']}"
            if part.get('tempered'):
                text += ' Tempered'
            code_parts.append(('T' if part.get('tempered') else '') + part['mm'] + part['name'])
        else:
            text = f"{part['mm']}mm{part['kind']} with Argon({part['seal']})"
            code_parts.append(f"{part['mm']}{part['kind']} with Argon({part['seal']})")
        if not built:
            built = text
        elif all_tempered and built.endswith('Tempered'):
            built += ' +' + text
        else:
            built += '+' + text
    name = f'{_format_total_mm(total)} - {built}'
    if built.endswith('Tempered'):
        name += ' '
    return {'name': name, 'code': '+'.join(code_parts), 'class': class_name}


def suggest_factory_from_code(code):
    return suggest_factory_from_sequence(_sequence_from_code(code))


def suggest_factory_product(spec):
    """Name, code, and class for an IGU the factory list does not contain yet."""
    if not isinstance(spec, dict):
        return None
    return suggest_factory_from_sequence(sequence_from_spec(spec))


def with_tempered_spacer_space(text):
    """MAC_IGU writes a tempered lite as 'Tempered +' when a spacer follows it."""
    return re.sub(r'Tempered\s*\+', 'Tempered +', str(text or ''))


def join_makeup(parts):
    """Join lite and spacer tokens. A tempered lite keeps a space before the plus."""
    if not parts:
        return ''
    built = parts[0]
    for part in parts[1:]:
        built += (' +' if built.endswith('Tempered') else '+') + part
    return built


def normalize_igu_spec(spec):
    """Drop the gap in front of a lite that is n/a, and the sealant of a spacer that is n/a.

    Lite 3 n/a makes a double: spacer 2 and sealant 2 are cleared. Lite 2 n/a makes a
    single: spacer 1 and sealant 1 are cleared, and lite 3 goes with them.
    """
    spec = dict(spec or {})

    def blank(value):
        return str(value or '').strip().lower() in {'', 'n/a'}

    if 'glass2' in spec and blank(spec.get('glass2')):
        spec['glass2'] = ''
        spec['temper2'] = 'n/a'
        spec['spacer1'] = ''
        spec['sealant1'] = ''
        spec['glass3'] = ''
        spec['temper3'] = 'n/a'
        spec['spacer2'] = ''
        spec['sealant2'] = ''
        return spec
    if 'glass3' in spec and blank(spec.get('glass3')):
        spec['glass3'] = ''
        spec['temper3'] = 'n/a'
        spec['spacer2'] = ''
        spec['sealant2'] = ''
    if 'spacer1' in spec and blank(spec.get('spacer1')):
        spec['spacer1'] = ''
        spec['sealant1'] = ''
    if 'spacer2' in spec and blank(spec.get('spacer2')):
        spec['spacer2'] = ''
        spec['sealant2'] = ''
    return spec


def makeup_from_spec(spec):
    """Canonical IGU makeup. Empty when the line is not a build-up we can name."""
    spec = normalize_igu_spec(spec)
    parts = []
    for index in (1, 2, 3):
        glass = spec.get(f'glass{index}') or ''
        if not glass or glass == 'n/a':
            continue
        token = glass_token(glass, spec.get(f'temper{index}') == 'yes')
        if not token:
            return ''
        parts.append(token)
        spacer = spec.get(f'spacer{index}') or ''
        if spacer and spacer != 'n/a':
            spacer_name = spacer_token(spacer, spec.get(f'sealant{index}'))
            if not spacer_name:
                return ''
            parts.append(spacer_name)
    built = join_makeup(parts)
    exact = _sheet_makeup(igu_match_key(built))
    return exact or built


def _sheet_makeup(key):
    """Makeup text from MAC_IGU, including its own spacing, when this build is listed."""
    if not key:
        return ''
    seed = seed_products()[0].get(key) or {}
    name = str(seed.get('product_name') or '').strip()
    if not name:
        return ''
    text = strip_size_suffix(name)
    text = strip_inch_overall(text)
    return re.sub(r'^\d+(?:\.\d+)?\s*-\s*', '', text).strip()


# Leading overall size from the quote calculator: 42 (1 5/8"), 22 (15/16"), 24 (2").
_INCH_PREFIX = re.compile(
    r'''^\s*(\d+)\s*\(\s*
        (?:
            \d+\s+\d+\s*/\s*\d+
            |
            \d+\s*/\s*\d+
            |
            \d+
        )
        \s*(?:"|″|”)\s*\)\s*-\s*''',
    re.VERBOSE,
)
_ILLEGAL_FILENAME = re.compile(r'[\\/:*?"<>|]+')


def strip_inch_overall(name):
    """Drop the inch overall thickness. 42 (1 5/8") - makeup becomes 42 - makeup."""
    text = _collapse(str(name or '').replace('\r', '\n').replace('\n', ' '))
    return _INCH_PREFIX.sub(r'\1 - ', text, count=1)


# Piece size appended by the quote page: " - 615 x 2230 mm" or " - 20 x 30 in".
_SIZE_SUFFIX = re.compile(
    r'\s+-\s+\d+(?:\.\d+)?\s+x\s+\d+(?:\.\d+)?\s*(?:mm|in)\b\s*$',
    re.IGNORECASE,
)


def strip_size_suffix(name):
    """Drop a trailing piece size. The build does not include the width and height."""
    text = _collapse(str(name or '').replace('\r', '\n').replace('\n', ' '))
    return _SIZE_SUFFIX.sub('', text).strip()


def makeup_from_product_name(product_name):
    """Drop the overall thickness, the inch part, and any piece size from a product name."""
    text = strip_size_suffix(product_name)
    text = strip_inch_overall(text)
    text = text.replace(' / ', '+')
    text = re.sub(r'\s*\+\s*', '+', text)
    text = re.sub(r'^\d+\s*-\s*', '', text)
    return _collapse(text)


def _overall_mm(makeup):
    total = 0.0
    for part in str(makeup or '').split('+'):
        match = re.match(r'\s*(\d+(?:\.\d+)?)mm', part, re.IGNORECASE)
        if match:
            total += float(match.group(1))
    if total <= 0:
        return ''
    if float(total).is_integer():
        return str(int(total))
    return str(total)


def canonical_build(name):
    """Registry identity for a line description: the build, with no inch part and no piece size.

    Returns (makeup key, production name). The production name is `24 - makeup`.
    """
    text = strip_size_suffix(name)
    text = strip_inch_overall(text)
    makeup = makeup_from_product_name(text)
    if not makeup:
        return '', ''
    key = makeup.casefold()
    match = re.match(r'^(\d+(?:\.\d+)?)\s*-\s+', text)
    if match:
        mm = match.group(1)
        if mm.endswith('.0'):
            mm = mm[:-2]
    else:
        mm = _overall_mm(makeup)
    seed = seed_products()[0].get(key) or {}
    sheet_name = str(seed.get('product_name') or '').strip()
    if sheet_name:
        return key, sheet_name
    spaced = with_tempered_spacer_space(makeup)
    normalized = f'{mm} - {spaced}' if mm else spaced
    return key, normalized


def production_name_for_makeup(makeup, seeded=None):
    """Production-software name. A workbook row keeps that sheet's text."""
    key = igu_match_key(makeup)
    if not key:
        return ''
    if seeded is None:
        seeded = seed_products()[0]
    seed = seeded.get(key) or {}
    sheet_name = str(seed.get('product_name') or '').strip()
    if sheet_name:
        return sheet_name
    spaced = with_tempered_spacer_space(re.sub(r'\s*\+\s*', '+', _collapse(makeup)))
    mm = _overall_mm(key)
    return f'{mm} - {spaced}' if mm else spaced


def _filename_part(value):
    text = _ILLEGAL_FILENAME.sub('-', str(value or ''))
    text = _collapse(text).strip(' .-')
    return text[:80]


def production_filename(order):
    """Customer.Project.PO.xlsx. An empty PO uses the ERP order number.

    A remake keeps that name and adds its child number, for example 24-R1.
    """
    order = order or {}
    company = _filename_part(order.get('company') or 'Customer')
    project = _filename_part(order.get('project') or 'Order')
    po = _filename_part(order.get('po') or order.get('customer_po') or '')
    if not po:
        po = _filename_part(order.get('id'))
    parts = [part for part in (company, project, po) if part]
    if order.get('remake') and order.get('number'):
        parts.append(_filename_part(order.get('number')))
    stem = '.'.join(parts) or f"order-{order.get('id') or 'export'}"
    return stem + '.xlsx'


def content_disposition(filename):
    """Attachment header with an ASCII filename and an RFC 5987 filename*."""
    from urllib.parse import quote
    ascii_name = filename.encode('ascii', 'ignore').decode('ascii')
    ascii_name = _ILLEGAL_FILENAME.sub('-', ascii_name).replace('"', '').strip() or 'production.xlsx'
    encoded = quote(filename, safe='')
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


def _pricing_names(path=None):
    """ERP glass and spacer names, including aliases and priced Technoform widths."""
    import pricing_catalog
    rows = pricing_catalog.pricing_rows()
    glass, spacers = [], []
    for item in rows:
        for name in [item.get('name') or ''] + list(item.get('aliases') or []):
            lowered = name.lower()
            if 'spacer' in lowered or 'technoform' in lowered:
                spacers.append(name)
            elif 'sealant' in lowered or lowered in {'n/a', ''}:
                continue
            elif 'mm' in lowered:
                glass.append(name)
    return glass, spacers


def _token_indexes(glass_names, spacer_names):
    glass = {}
    for name in glass_names:
        for tempered in (False, True):
            token = glass_token(name, tempered)
            if token:
                glass.setdefault(token.casefold(), name)
    spacers = set()
    for name in spacer_names:
        for seal in ('Silicone', 'Polysulfide'):
            token = spacer_token(name, seal)
            if token:
                spacers.add(token.casefold())
    return glass, spacers


def read_product_sheet(path=None):
    """Rows from the workbook's last tab, or from an uploaded workbook with the same columns."""
    chosen = path or resolve_pricing_path()
    if not chosen or not os.path.isfile(chosen):
        return []
    workbook = load_workbook(chosen, data_only=True, read_only=True)
    try:
        sheet = workbook[workbook.sheetnames[-1]]
        rows = list(sheet.iter_rows(values_only=True))
    finally:
        workbook.close()
    if not rows:
        return []
    header = [str(cell or '').strip() for cell in rows[0]]
    def column(name):
        for index, label in enumerate(header):
            if label.casefold() == name.casefold():
                return index
        return None
    id_col = column('Product ID')
    name_col = column('Product Name')
    if id_col is None or name_col is None:
        return []
    parsed = []
    for row in rows[1:]:
        if not row or name_col >= len(row):
            continue
        product_name = str(row[name_col] or '').strip()
        if not product_name:
            continue
        raw_id = row[id_col] if id_col < len(row) else ''
        product_id = '' if raw_id in (None, '') else str(raw_id).strip()
        if product_id.endswith('.0') and product_id[:-2].isdigit():
            product_id = product_id[:-2]
        parsed.append({'product_id': product_id, 'product_name': product_name})
    return parsed


_SEED_CACHE = {}
_FACTORY_CACHE = {}


def factory_products_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'factory_products.json')


def _factory_record(row):
    """One factory row. The Product Name is kept exactly, including trailing spaces."""
    if not isinstance(row, dict):
        return None
    raw_id = row.get('id') if 'id' in row else row.get('product_id')
    product_id = str(raw_id or '').strip()
    if product_id.endswith('.0') and product_id[:-2].isdigit():
        product_id = product_id[:-2]
    name = row.get('name') if 'name' in row else row.get('product_name')
    code = row.get('code') if 'code' in row else row.get('product_code')
    if not product_id or not isinstance(name, str):
        return None
    return {
        'id': product_id,
        'product_id': product_id,
        'name': name,
        'product_name': name,
        'code': code if isinstance(code, str) else '',
        'product_code': code if isinstance(code, str) else '',
        'class': row.get('class') or row.get('class_name') or '',
        'class_id': str(row.get('class_id') or ''),
    }


def factory_store_path():
    """Live factory list. Uploads replace rows here without a deploy."""
    return os.path.join(data_dir(), 'factory_products.json')


def _clear_factory_cache():
    _FACTORY_CACHE.clear()
    _SEED_CACHE.clear()


def _seed_factory_rows():
    loaded = read_json(factory_products_path(), [])
    rows = []
    if isinstance(loaded, list):
        for raw in loaded:
            row = _factory_record(raw)
            if row:
                rows.append(row)
    return rows


def ensure_factory_store():
    """Copy the shipped list into DATA_DIR the first time the live table is read."""
    path = factory_store_path()
    if os.path.isfile(path):
        return path
    atomic_write_json(path, {'products': _seed_factory_rows(), 'imports': {}})
    return path


def _read_factory_store():
    path = ensure_factory_store()
    loaded = read_json(path, {})
    if isinstance(loaded, list):
        products = loaded
        imports = {}
    elif isinstance(loaded, dict):
        products = loaded.get('products') if isinstance(loaded.get('products'), list) else []
        imports = loaded.get('imports') if isinstance(loaded.get('imports'), dict) else {}
    else:
        products = []
        imports = {}
    return products, imports


def _factory_index():
    """Factory rows by Product ID and by build structure. Names are not stripped."""
    path = ensure_factory_store()
    stamp = os.path.getmtime(path) if os.path.isfile(path) else None
    cached = _FACTORY_CACHE.get((path, stamp))
    if cached is not None:
        return cached
    products, imports = _read_factory_store()
    by_id = {}
    by_structure = {}
    for raw in products:
        row = _factory_record(raw)
        if not row:
            continue
        by_id[row['id']] = row
        key = structure_key_from_code(row['code'])
        if key and key not in by_structure:
            by_structure[key] = row
    index = {'by_id': by_id, 'by_structure': by_structure, 'imports': imports}
    _FACTORY_CACHE[(path, stamp)] = index
    return index


def load_factory_products():
    """Factory production-ERP rows, keyed by Product ID. Names are not stripped."""
    return _factory_index()['by_id']


def factory_export_name(product_id):
    """Exact factory Product Name for this ID, trailing space included."""
    row = load_factory_products().get(str(product_id or '').strip())
    if not row:
        return None
    name = row.get('name')
    if not isinstance(name, str) or name == '':
        return None
    return name


def factory_imports():
    """Last upload time, in America/Vancouver, and who uploaded, per class."""
    return dict(_factory_index().get('imports') or {})


FACTORY_XLS_HEADERS = (
    '自序',
    'Product Code',
    'Quick Query',
    'Product Name',
    'Product ID',
    'Product Abbreviation',
    'Class Id',
    'Class Name',
    'DefaultPrice',
)


def _normalize_factory_header(value):
    text = '' if value is None else str(value)
    text = text.replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' ')
    return re.sub(r'\s+', ' ', text).strip()


def _xls_cell(cell):
    """Cell text. Numeric ids drop a trailing .0. Text is not stripped."""
    import xlrd
    if cell.ctype == xlrd.XL_CELL_EMPTY:
        return ''
    if cell.ctype == xlrd.XL_CELL_NUMBER:
        value = cell.value
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    if cell.ctype == xlrd.XL_CELL_TEXT:
        return cell.value
    if cell.value is None:
        return ''
    return str(cell.value)


def parse_factory_xls(path):
    """Rows from a factory .xls export. The sheet is 派尔. Headers are normalized; values are not."""
    import xlrd
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', message='.*OLE2 inconsistency.*')
        warnings.filterwarnings('ignore', category=UserWarning, module='xlrd')
        book = xlrd.open_workbook(path)
    try:
        sheet = book.sheet_by_name('派尔')
    except xlrd.XLRDError as exc:
        raise ValueError('The workbook needs a sheet named 派尔.') from exc
    header_row = None
    columns = {}
    for row_index in range(min(sheet.nrows, 10)):
        labels = [_normalize_factory_header(sheet.cell_value(row_index, col)) for col in range(sheet.ncols)]
        if 'Product ID' in labels and 'Product Name' in labels and 'Product Code' in labels:
            header_row = row_index
            columns = {label: index for index, label in enumerate(labels) if label}
            break
    if header_row is None:
        raise ValueError('The 派尔 sheet needs Product Code, Product Name, and Product ID columns.')
    rows = []
    for row_index in range(header_row + 1, sheet.nrows):
        def cell(name, row_index=row_index):
            index = columns.get(name)
            if index is None or index >= sheet.ncols:
                return ''
            return _xls_cell(sheet.cell(row_index, index))
        product_id = str(cell('Product ID') or '').strip()
        name = cell('Product Name')
        if isinstance(name, str):
            pass
        else:
            name = '' if name is None else str(name)
        if not product_id or name == '':
            continue
        rows.append({
            'id': product_id,
            'code': cell('Product Code'),
            'name': name,
            'quick_query': cell('Quick Query'),
            'abbreviation': cell('Product Abbreviation'),
            'class_id': cell('Class Id'),
            'class': cell('Class Name'),
            'default_price': cell('DefaultPrice'),
        })
    if not rows:
        raise ValueError('The 派尔 sheet has no product rows.')
    return rows


def preview_factory_rows(rows):
    """Split an upload into new ids, names that changed, and names that are unchanged."""
    current = load_factory_products()
    new, changed, unchanged = [], [], []
    for raw in rows or []:
        row = _factory_record(raw)
        if not row:
            continue
        row['quick_query'] = raw.get('quick_query') or ''
        row['abbreviation'] = raw.get('abbreviation') or ''
        row['class_id'] = raw.get('class_id') or row.get('class_id') or ''
        row['default_price'] = raw.get('default_price') or ''
        old = current.get(row['id'])
        if not old:
            new.append(row)
        elif old.get('name') != row['name']:
            shown = dict(row)
            shown['previous_name'] = old.get('name') or ''
            changed.append(shown)
        else:
            unchanged.append(row)
    return {'new': new, 'changed': changed, 'unchanged': unchanged}


def save_factory_preview(token, rows):
    path = _pending_path()
    with lock_for(path):
        pending = read_json(path, {})
        if not isinstance(pending, dict):
            pending = {}
        pending[token] = {'factory_rows': rows}
        atomic_write_json(path, pending)
    return token


def load_factory_preview(token):
    pending = read_json(_pending_path(), {})
    if not isinstance(pending, dict):
        return None
    found = pending.get(token)
    if not isinstance(found, dict) or 'factory_rows' not in found:
        return None
    return found.get('factory_rows') or []


def upsert_factory_rows(rows, user):
    """Insert or replace factory products by Product ID. Names are stored exactly."""
    path = ensure_factory_store()
    with lock_for(path):
        products, imports = _read_factory_store()
        by_id = {}
        ordered = []
        for raw in products:
            row = _factory_record(raw)
            if not row:
                continue
            if row['id'] not in by_id:
                ordered.append(row['id'])
            by_id[row['id']] = row
        classes = set()
        for raw in rows or []:
            row = _factory_record(raw)
            if not row:
                continue
            row['quick_query'] = raw.get('quick_query') or ''
            row['abbreviation'] = raw.get('abbreviation') or ''
            row['class_id'] = str(raw.get('class_id') or row.get('class_id') or '')
            row['default_price'] = raw.get('default_price') or ''
            if row['id'] not in by_id:
                ordered.append(row['id'])
            by_id[row['id']] = row
            if row.get('class'):
                classes.add(row['class'])
        when = datetime.now(VANCOUVER).strftime('%Y-%m-%d %H:%M')
        for class_name in classes:
            imports[class_name] = {'at': when, 'user': user or ''}
        atomic_write_json(path, {
            'products': [by_id[product_id] for product_id in ordered],
            'imports': imports,
        })
    _clear_factory_cache()
    return load_factory_products()


def factory_match_spec(spec):
    """Factory row whose Product Code is this ERP build. Spacing around '+' is ignored."""
    if not isinstance(spec, dict) or not spec:
        return None
    key = structure_key_from_makeup(makeup_from_spec(spec))
    if not key:
        return None
    return _factory_index()['by_structure'].get(key)


def _add_factory_products(products):
    """Give a Product ID to factory builds that are not already on MAC_IGU.

    The Product Code is the build. A code that describes a different build from
    the MAC_IGU name does not replace that sheet row. The Excel name is applied
    later from the factory list and is not stored here.
    """
    known_ids = {str(record.get('product_id') or '').strip() for record in products.values()}
    for product_id, row in load_factory_products().items():
        makeup = makeup_from_code(row.get('code') or '')
        key = igu_match_key(makeup)
        if not key:
            continue
        if key in products:
            current_id = str(products[key].get('product_id') or '').strip()
            if current_id and current_id != product_id:
                products[key]['product_id'] = product_id
            continue
        if product_id in known_ids:
            continue
        products[key] = {
            'kind': 'igu',
            'key': key,
            'label': makeup,
            'product_id': product_id,
            'product_name': production_name_for_makeup(makeup, products),
            'erp_name': makeup,
            'matched': True,
            'missing': [],
        }
        known_ids.add(product_id)
    return products


def seed_products(path=None):
    """Map MAC_IGU rows onto ERP IGU makeups. Unmatched rows stay in the list for the report."""
    chosen = path or resolve_pricing_path()
    stamp = os.path.getmtime(chosen) if chosen and os.path.isfile(chosen) else None
    factory_path = factory_products_path()
    factory_stamp = os.path.getmtime(factory_path) if path is None and os.path.isfile(factory_path) else None
    live_path = factory_store_path()
    live_stamp = os.path.getmtime(live_path) if path is None and os.path.isfile(live_path) else None
    cache_key = (chosen, stamp, factory_stamp, live_stamp)
    cached = _SEED_CACHE.get(cache_key)
    if cached and path is None:
        return cached
    glass_names, spacer_names = _pricing_names(chosen) if chosen else ([], [])
    glass_index, spacer_index = _token_indexes(glass_names, spacer_names)
    products = {}
    unmatched = []
    matched = 0
    for row in read_product_sheet(chosen):
        makeup = makeup_from_product_name(row['product_name'])
        missing = []
        for part in makeup.split('+'):
            token = part.strip()
            if not token:
                continue
            folded = token.casefold()
            if 'with argon' in folded:
                if folded not in spacer_index:
                    missing.append(token)
            elif folded not in glass_index:
                missing.append(token)
        record = {
            'kind': 'igu',
            'key': makeup.casefold(),
            'label': makeup,
            'product_id': row['product_id'],
            'product_name': row['product_name'],
            'erp_name': makeup,
            'matched': not missing,
            'missing': missing,
        }
        if missing:
            unmatched.append({
                'product_id': row['product_id'],
                'product_name': row['product_name'],
                'missing': missing,
            })
            continue
        matched += 1
        products.setdefault(record['key'], record)
    report = {'matched': matched, 'unmatched': unmatched, 'sheet_rows': matched + len(unmatched)}
    if path is None:
        _add_factory_products(products)
        _SEED_CACHE[cache_key] = (products, report)
    return products, report


def _saved_overrides():
    raw = read_json(production_catalog_path(), {})
    if not isinstance(raw, dict):
        return {}
    rows = raw.get('products') if isinstance(raw.get('products'), dict) else raw
    if not isinstance(rows, dict):
        return {}
    return rows


def production_catalog():
    """Workbook seed plus every IGU configuration a quote or order has used.

    Admin values, including a blank ID, replace the seed. Usage (first date and
    order ids) always comes from the saved registry.
    """
    seeded = copy.deepcopy(seed_products()[0])
    for key, saved in _saved_overrides().items():
        if not isinstance(saved, dict):
            continue
        current = seeded.get(key) or {
            'kind': 'igu',
            'key': key,
            'label': saved.get('label') or saved.get('product_name') or key,
            'erp_name': saved.get('label') or '',
            'product_id': '',
            'product_name': saved.get('product_name') or saved.get('label') or '',
            'matched': False,
            'missing': [],
        }
        if 'product_id' in saved:
            current['product_id'] = str(saved.get('product_id') or '').strip()
        if saved.get('product_name'):
            current['product_name'] = str(saved.get('product_name')).strip()
        current['first_used'] = str(saved.get('first_used') or '')
        current['order_ids'] = [item for item in (saved.get('order_ids') or []) if item not in (None, '')]
        if saved.get('id_conflict'):
            current['id_conflict'] = True
            current['conflict_ids'] = [str(item) for item in (saved.get('conflict_ids') or []) if str(item).strip()]
        seeded[key] = current
    for record in seeded.values():
        record.setdefault('first_used', '')
        record.setdefault('order_ids', [])
    return seeded


def seed_report():
    _products, report = seed_products()
    return report


def save_production_overrides(updates):
    """Persist ID and name edits without dropping first-used dates or order counts."""
    path = production_catalog_path()
    with lock_for(path):
        current = _saved_overrides()
        catalog = production_catalog()
        for key, fields in (updates or {}).items():
            if not key or not isinstance(fields, dict):
                continue
            existing = catalog.get(key) or {}
            row = dict(current.get(key) or {})
            if 'product_id' in fields:
                row['product_id'] = str(fields.get('product_id') or '').strip()[:40]
            if fields.get('product_name'):
                row['product_name'] = str(fields.get('product_name')).strip()[:300]
            row.setdefault('label', existing.get('label') or '')
            row.setdefault('first_used', existing.get('first_used') or '')
            row.setdefault('order_ids', list(existing.get('order_ids') or []))
            current[key] = row
        atomic_write_json(path, {'products': current})
    return production_catalog()


def registry_rows():
    """IGU types for the admin page. Configurations with no ID come first."""
    rows = []
    for key, record in production_catalog().items():
        if record.get('kind') == 'glass':
            continue
        product_id = str(record.get('product_id') or '').strip()
        rows.append({
            'key': key,
            'product_name': record.get('product_name') or record.get('label') or '',
            'product_id': product_id,
            'first_used': record.get('first_used') or '',
            'order_count': len(record.get('order_ids') or []),
            'missing': not product_id,
            'id_conflict': bool(record.get('id_conflict')),
            'conflict_ids': list(record.get('conflict_ids') or []),
        })
    rows.sort(key=lambda row: (not row['missing'], row['product_name'].casefold()))
    return rows


def remember_configurations(items, used_on, order_id=None):
    """Record every IGU configuration on a quote or order. A new one starts with a blank ID."""
    path = production_catalog_path()
    with lock_for(path):
        saved = _saved_overrides()
        seeded, _report = seed_products()
        changed = False
        for item in items or []:
            if not isinstance(item, dict) or item.get('kind') in {SURCHARGE_KIND, DWG_KIND}:
                continue
            spec = item.get('spec') if isinstance(item.get('spec'), dict) else None
            makeup = makeup_from_spec(spec)
            if not makeup:
                continue
            key = igu_match_key(makeup)
            row = dict(saved.get(key) or {})
            if used_on and not row.get('first_used'):
                row['first_used'] = str(used_on)[:10]
                changed = True
            wanted = production_name_for_makeup(makeup, seeded)
            if key in seeded:
                if row.get('product_name') and row.get('product_name') != wanted:
                    row.pop('product_name', None)
                    changed = True
            elif row.get('product_name') != wanted:
                row['product_name'] = wanted[:300]
                changed = True
            if row.get('label') != makeup:
                row['label'] = makeup
                changed = True
            if order_id not in (None, ''):
                order_ids = [entry for entry in (row.get('order_ids') or [])]
                if order_id not in order_ids and str(order_id) not in {str(entry) for entry in order_ids}:
                    order_ids.append(order_id)
                    row['order_ids'] = order_ids
                    changed = True
            if row != saved.get(key):
                saved[key] = row
                changed = True
        if changed:
            atomic_write_json(path, {'products': saved})
    return production_catalog()


def _names_for(record):
    names = set()
    for field in ('product_name', 'erp_name', 'label'):
        text = str(record.get(field) or '').strip()
        if text:
            names.add(text)
    return names


def _upload_plan(rows, replace=False):
    """Which upload rows would set an ID. Nothing is written."""
    catalog = production_catalog()
    by_name = {}
    for key, record in catalog.items():
        for name in _names_for(record):
            by_name.setdefault(name, []).append(key)
    matched = []
    unmatched = []
    kept = []
    updates = {}
    for row in rows or []:
        name = str(row.get('product_name') or '').strip()
        product_id = str(row.get('product_id') or '').strip()
        if not name or not product_id:
            continue
        keys = by_name.get(name) or []
        if not keys:
            unmatched.append(name)
            continue
        for key in keys:
            current = str(catalog[key].get('product_id') or '').strip()
            if current and not replace:
                kept.append({'name': name, 'product_id': current})
                continue
            updates[key] = {
                'product_id': product_id,
                'product_name': catalog[key].get('product_name') or name,
            }
            matched.append({'name': name, 'product_id': product_id, 'replaced': bool(current)})
    return {'matched': matched, 'unmatched': unmatched, 'kept': kept, 'updates': updates}


def apply_product_upload(rows, replace=False):
    """Fill blank IDs where the product name matches exactly. Existing IDs stay unless replace is set."""
    plan = _upload_plan(rows, replace=replace)
    if plan['updates']:
        save_production_overrides(plan['updates'])
    return {'matched': plan['matched'], 'unmatched': plan['unmatched'], 'kept': plan['kept']}


def id_change_plan(updates):
    """IDs that would change, and any Product ID shared by two different names."""
    catalog = production_catalog()
    changes = []
    owners = {}
    for key, record in catalog.items():
        product_id = str(record.get('product_id') or '').strip()
        name = str(record.get('product_name') or record.get('label') or key).strip()
        if product_id:
            owners.setdefault(product_id, {})[key] = name
    for key, fields in (updates or {}).items():
        if not key or not isinstance(fields, dict):
            continue
        existing = catalog.get(key) or {}
        old = str(existing.get('product_id') or '').strip()
        new = str(fields.get('product_id') or '').strip()[:40]
        name = str(fields.get('product_name') or existing.get('product_name') or existing.get('label') or key).strip()
        for names in owners.values():
            names.pop(key, None)
        if new:
            owners.setdefault(new, {})[key] = name
        if old == new:
            continue
        changes.append({
            'key': key,
            'product_name': name,
            'old_id': old,
            'new_id': new,
            'order_count': len(existing.get('order_ids') or []),
            'replaces_existing': bool(old) or bool(existing.get('order_ids')),
        })
    duplicates = []
    for product_id, names in owners.items():
        distinct = sorted({name for name in names.values() if name})
        if len(names) > 1 and len(distinct) > 1:
            duplicates.append({'product_id': product_id, 'names': distinct})
    duplicates.sort(key=lambda row: row['product_id'])
    return {'changes': changes, 'duplicates': duplicates}


def _audit_path():
    return os.path.join(data_dir(), 'production_id_audit.json')


def load_id_audit():
    rows = read_json(_audit_path(), [])
    return rows if isinstance(rows, list) else []


def append_id_audit(entries):
    """Append-only record of Product ID changes. Nothing here is edited or deleted."""
    if not entries:
        return load_id_audit()
    path = _audit_path()
    with lock_for(path):
        rows = read_json(path, [])
        if not isinstance(rows, list):
            rows = []
        rows.extend(entries)
        atomic_write_json(path, rows)
    return rows


def _pending_path():
    return os.path.join(data_dir(), 'production_id_pending.json')


def save_pending_upload(token, rows, replace):
    path = _pending_path()
    with lock_for(path):
        pending = read_json(path, {})
        if not isinstance(pending, dict):
            pending = {}
        pending[token] = {'rows': rows, 'replace': bool(replace)}
        atomic_write_json(path, pending)
    return token


def load_pending_upload(token):
    pending = read_json(_pending_path(), {})
    if not isinstance(pending, dict):
        return None
    found = pending.get(token)
    return found if isinstance(found, dict) else None


def drop_pending_upload(token):
    path = _pending_path()
    with lock_for(path):
        pending = read_json(path, {})
        if isinstance(pending, dict) and token in pending:
            pending.pop(token, None)
            atomic_write_json(path, pending)


def _registry_hit(record):
    """A registry row counts only when it has a production Product ID and that ID is not in conflict."""
    if not record or record.get('id_conflict'):
        return None
    product_id = str(record.get('product_id') or '').strip()
    product_name = str(record.get('product_name') or '').strip()
    if not product_id or not product_name:
        return None
    return {'product_id': product_id, 'product_name': product_name}


def registry_for_makeup(makeup):
    """Exact registry row for one IGU makeup. The name is the sheet text, unchanged."""
    key = igu_match_key(makeup)
    if not key:
        return None
    return _registry_hit(production_catalog().get(key))


def registry_for_name(name):
    """Match a quote or PDF description to the registry after the inch prefix is removed."""
    return registry_for_makeup(makeup_from_product_name(name))


def lookup_product(spec, fallback_name=''):
    """ID and name for one line at export time. A missing ID stays blank."""
    catalog = production_catalog()
    makeup = makeup_from_spec(spec)
    record = catalog.get(igu_match_key(makeup)) if makeup else None
    name = ''
    product_id = ''
    if record:
        name = str(record.get('product_name') or '').strip()
        if not record.get('id_conflict'):
            product_id = str(record.get('product_id') or '').strip()
    if not name:
        name = production_name_for_makeup(makeup) if makeup else ''
    if not name:
        _key, name = canonical_build(fallback_name)
    return {'product_id': product_id, 'product_name': name, 'known': record is not None}


def _factory_identity(row):
    return {
        'product_id': row['product_id'],
        'product_name': row['name'],
        'matched': True,
    }


def _with_factory_name(identity, spec, source_name):
    """Use the factory name when this ID's Product Code is the build being exported.

    A MAC_IGU id whose factory code describes a different build is left blank.
    The full factory list wins over the sheet name.
    """
    product_id = str(identity.get('product_id') or '').strip()
    row = load_factory_products().get(product_id)
    if not row:
        return identity
    spec_key = ''
    if isinstance(spec, dict) and spec:
        spec_key = structure_key_from_makeup(makeup_from_spec(spec))
    if not spec_key:
        spec_key = structure_key_from_makeup(makeup_from_product_name(source_name))
    code_key = structure_key_from_code(row.get('code') or '')
    if spec_key and code_key and spec_key != code_key:
        identity['product_id'] = ''
        identity['matched'] = False
        return identity
    identity['product_name'] = row['name']
    identity['matched'] = True
    return identity


def excel_identity(item):
    """Production Excel name and ID. A factory ID uses that list's exact name."""
    spec = item.get('spec') if isinstance(item.get('spec'), dict) else {}
    source_name = item.get('name') or ''
    try:
        import documents
        if documents.name_thickness_mismatch(item):
            source_name = documents.build_label(spec) or source_name
    except Exception:
        source_name = item.get('name') or ''
    factory = factory_match_spec(spec)
    if factory:
        return _factory_identity(factory)
    found = lookup_product(spec, source_name)

    def _unmatched(identity):
        suggestion = suggest_factory_product(spec) if not identity.get('product_id') else None
        if suggestion:
            identity['product_name'] = suggestion['name']
            identity['suggested_code'] = suggestion['code']
            identity['suggested_class'] = suggestion['class']
            identity['matched'] = False
        return identity
    if makeup_from_spec(spec) and found.get('product_name'):
        return _unmatched(_with_factory_name({
            'product_id': found['product_id'],
            'product_name': found['product_name'],
            'matched': bool(found['product_id']),
        }, spec, source_name))
    hit = registry_for_name(source_name)
    if hit:
        return _unmatched(_with_factory_name({
            'product_id': hit['product_id'],
            'product_name': hit['product_name'],
            'matched': True,
        }, spec, source_name))
    _key, fallback = canonical_build(source_name or found.get('product_name') or '')
    if not fallback:
        fallback = strip_size_suffix(strip_inch_overall(source_name or ''))
    return _unmatched(_with_factory_name(
        {'product_id': '', 'product_name': fallback, 'matched': False}, spec, source_name,
    ))


def floor_code(item):
    """The floor where the piece is installed. Older lines called this a mark or location."""
    for key in ('floor', 'mark', 'location', 'floor_code'):
        text = str((item or {}).get(key) or '').strip()
        if text:
            return text
    return ''


def line_export(item, quantity=None, serial=None, currency=None, fx_rate=None):
    """One production-Excel row. Unit Price is always USD per square foot."""
    if not isinstance(item, dict):
        item = {}
    spec = item.get('spec') if isinstance(item.get('spec'), dict) else {}
    identity = excel_identity(item)
    width_mm, height_mm, width_in, height_in = dimensions_mm_in(
        spec.get('width'), spec.get('height'), spec.get('unit'),
    )
    try:
        unit_price = float(item.get('price_sqf'))
    except (TypeError, ValueError):
        unit_price = None
    if unit_price is not None and str(currency or '').lower() == 'cad' and fx_rate:
        unit_price = round(unit_price / float(fx_rate), 4)
    if quantity is None:
        try:
            quantity = int(item.get('pcs') or 0)
        except (TypeError, ValueError):
            quantity = 0
    row = {
        'Serial Number': serial,
        'Floor Code': floor_code(item),
        'Product ID': identity['product_id'],
        'Product Name': identity['product_name'],
        'Unit Price': unit_price,
        'Width(mm)': width_mm,
        'Height(mm)': height_mm,
        'Width(In)': width_in,
        'Height(In)': height_in,
        'Quantity': quantity,
        'Remarks': with_clear_vitro_remark(strip_copy_history(item.get('remarks')).strip(), spec),
    }
    if identity.get('suggested_code'):
        row['_new_product'] = {
            'code': identity['suggested_code'],
            'name': identity['product_name'],
            'class': identity.get('suggested_class') or '',
        }
    return row


def export_lines(items, currency=None, fx_rate=None):
    """One production row per glass line. A surcharge is a note on that line, not a unit."""
    from documents import charge_label
    glass = []
    notes = []
    leading = []
    dwg = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get('kind') == SURCHARGE_KIND:
            if notes:
                notes[-1].append(item)
            else:
                leading.append(item)
            continue
        if item.get('kind') == DWG_KIND:
            dwg.append(item)
            continue
        spec = item.get('spec') if isinstance(item.get('spec'), dict) else {}
        if spec.get('width') in (None, '') or spec.get('height') in (None, ''):
            continue
        glass.append(item)
        notes.append(list(leading))
        leading = []
    for charge in dwg:
        parent = None
        for index, item in enumerate(glass):
            if item.get('line_id') and str(item.get('line_id')) == str(charge.get('drawing_for') or ''):
                parent = index
                break
        if parent is None and glass:
            parent = len(glass) - 1
        if parent is not None:
            notes[parent].append(charge)
    rows = []
    for serial, item in enumerate(glass, start=1):
        row = line_export(item, serial=serial, currency=currency, fx_rate=fx_rate)
        extra = [charge_label(charge, currency) for charge in notes[serial - 1]]
        if extra:
            remark = row.get('Remarks') or ''
            row['Remarks'] = (remark + '\n' if remark else '') + '\n'.join(extra)
        rows.append(row)
    return rows


def _excel_mm(value):
    """Millimetres for the production file: at most two decimals, whole when exact."""
    number = round(float(value), 2)
    if abs(number - round(number)) < 1e-9:
        return int(round(number))
    return number


def _excel_inches(value):
    """Fractional inches, the same reduced 1/32 used on quotes and order PDFs."""
    from documents import inch_fraction
    return inch_fraction(value)


def workbook_bytes(items, currency=None, fx_rate=None):
    book = Workbook()
    sheet = book.active
    sheet.title = 'Production'
    sheet.append(list(PRODUCTION_HEADERS))
    exported = export_lines(items, currency=currency, fx_rate=fx_rate)
    for row_index, row in enumerate(exported, start=2):
        for column, header in enumerate(PRODUCTION_HEADERS, start=1):
            cell = sheet.cell(row_index, column)
            value = row.get(header)
            if header == 'Unit Price' and value not in (None, ''):
                cell.value = round(float(value), 2)
                cell.number_format = '0.00'
            elif header in {'Width(mm)', 'Height(mm)'} and value not in (None, ''):
                cell.value = _excel_mm(value)
                cell.number_format = '0' if isinstance(cell.value, int) else '0.##'
            elif header in {'Width(In)', 'Height(In)'} and value not in (None, ''):
                cell.value = _excel_inches(value)
            elif header == 'Product ID' and value:
                cell.value = int(value) if str(value).isdigit() else value
            else:
                cell.value = '' if value is None else value
    from openpyxl.styles import Alignment
    widths = {
        'Serial Number': 16,
        'Floor Code': 18,
        'Product ID': 14,
        'Product Name': 64,
        'Unit Price': 12,
        'Width(mm)': 14,
        'Height(mm)': 14,
        'Width(In)': 14,
        'Height(In)': 14,
        'Quantity': 12,
        'Remarks': 42,
    }
    numeric = {'Unit Price', 'Width(mm)', 'Height(mm)', 'Quantity'}
    for column, header in enumerate(PRODUCTION_HEADERS, start=1):
        sheet.column_dimensions[sheet.cell(1, column).column_letter].width = widths.get(header, 14)
        header_cell = sheet.cell(1, column)
        header_cell.alignment = Alignment(horizontal='right' if header in numeric else 'left', wrap_text=False)
    for row_index in range(2, sheet.max_row + 1):
        for column, header in enumerate(PRODUCTION_HEADERS, start=1):
            cell = sheet.cell(row_index, column)
            if header == 'Product Name':
                cell.alignment = Alignment(wrap_text=True, vertical='top', horizontal='left')
            elif header == 'Floor Code':
                cell.alignment = Alignment(wrap_text=False, horizontal='left')
            elif header in numeric:
                cell.alignment = Alignment(horizontal='right')
            elif header == 'Remarks':
                cell.alignment = Alignment(wrap_text=True, vertical='top')
    new_products = []
    seen_codes = set()
    for row in exported:
        extra = row.get('_new_product')
        if not extra or extra.get('code') in seen_codes:
            continue
        seen_codes.add(extra.get('code'))
        new_products.append(extra)
    if new_products:
        notice = book.create_sheet('New products')
        notice['A1'] = 'New products to create in the production ERP'
        notice.append(['Product Code', 'Product Name', 'Class Name'])
        for extra in new_products:
            notice.append([extra.get('code') or '', extra.get('name') or '', extra.get('class') or ''])
        notice.column_dimensions['A'].width = 72
        notice.column_dimensions['B'].width = 88
        notice.column_dimensions['C'].width = 28
    from io import BytesIO
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def present_order_line(item):
    """Copy a line and attach the registry ID. A blank ID is a note, not an error."""
    row = dict(item or {})
    if row.get('kind') in {SURCHARGE_KIND, DWG_KIND}:
        return row
    spec = row.get('spec') if isinstance(row.get('spec'), dict) else {}
    if spec.get('width') in (None, '') or spec.get('height') in (None, ''):
        return row
    found = lookup_product(spec, row.get('name') or '')
    row['production_id'] = found['product_id']
    row['production_name'] = found['product_name']
    row['production_note'] = '' if found['product_id'] else 'No production ID yet'
    return row


def _usage(rows):
    order_ids = []
    seen = set()
    first = ''
    for row in rows:
        for order_id in row.get('order_ids') or []:
            if order_id in (None, '') or str(order_id) in seen:
                continue
            seen.add(str(order_id))
            order_ids.append(order_id)
        used = str(row.get('first_used') or '')[:10]
        if used and (not first or used < first):
            first = used
    return first, order_ids


def _product_ids(rows):
    found = []
    for row in rows:
        product_id = str(row.get('product_id') or '').strip()
        if product_id and product_id not in found:
            found.append(product_id)
    return found


def migrate_registry_names():
    """Rewrite stored registry rows to the production build name.

    A line description such as '24 (15/16") - makeup - 615 x 2230 mm' becomes
    '24 - makeup'. Rows that collapse to the same build are merged. One
    non-empty Product ID is kept. Two different IDs are both kept and flagged.
    Order ids move with the build, and orders whose lines use that build are
    counted on it. A second run changes nothing.
    """
    import logging
    from storage import load_orders

    logger = logging.getLogger('ora_glass.production')
    path = production_catalog_path()
    with lock_for(path):
        saved = _saved_overrides()
        if not saved:
            return {'renamed': [], 'merged': [], 'conflicts': []}
        seeded = seed_products()[0]
        groups = {}
        order = []
        for key, row in saved.items():
            if not isinstance(row, dict):
                continue
            source = row.get('product_name') or row.get('label') or key
            canonical, normalized = canonical_build(source)
            if not canonical:
                canonical, normalized = str(key), strip_size_suffix(strip_inch_overall(source))
            if canonical not in groups:
                order.append(canonical)
                groups[canonical] = []
            groups[canonical].append((key, row, normalized))
        new_saved = {}
        renamed = []
        merged = []
        conflicts = []
        for canonical in order:
            entries = groups[canonical]
            seed = seeded.get(canonical) or {}
            sheet_name = str(seed.get('product_name') or '').strip()
            normalized = sheet_name or entries[0][2]
            makeup = str(seed.get('label') or '') or makeup_from_product_name(normalized)
            ids = _product_ids(row for _key, row, _name in entries)
            first, order_ids = _usage(row for _key, row, _name in entries)
            before = [str(row.get('product_name') or key) for key, row, _name in entries]
            explicit_blank = any(
                key == canonical and 'product_id' in row and not str(row.get('product_id') or '').strip()
                for key, row, _name in entries
            )
            if len(ids) > 1:
                conflicts.append({
                    'product_name': normalized,
                    'ids': ids,
                    'from': before,
                    'order_ids': order_ids,
                })
                for product_id in ids:
                    owned = [row for _key, row, _name in entries if str(row.get('product_id') or '').strip() == product_id]
                    owned_first, owned_orders = _usage(owned or [row for _key, row, _name in entries])
                    storage_key = canonical if product_id == ids[0] else f'{canonical}\x1f{product_id}'
                    new_saved[storage_key] = {
                        'label': makeup,
                        'product_name': normalized,
                        'product_id': product_id,
                        'first_used': owned_first,
                        'order_ids': owned_orders,
                        'id_conflict': True,
                        'conflict_ids': ids,
                    }
                continue
            row = {'label': makeup, 'first_used': first, 'order_ids': order_ids}
            if ids:
                row['product_id'] = ids[0]
            elif explicit_blank:
                row['product_id'] = ''
            if not sheet_name:
                row['product_name'] = normalized
            elif ids and ids[0] != str(seed.get('product_id') or '').strip():
                row['product_name'] = normalized
            new_saved[canonical] = row
            changed_name = any(name != normalized for name in before)
            if len(entries) > 1:
                merged.append({
                    'product_name': normalized,
                    'product_id': ids[0] if ids else '',
                    'from': before,
                    'order_ids': order_ids,
                })
            elif changed_name or any(key != canonical for key, _row, _name in entries):
                renamed.append({
                    'before': before[0],
                    'after': normalized,
                    'product_id': ids[0] if ids else '',
                    'order_ids': order_ids,
                })
        conflict_keys = {key for key, row in new_saved.items() if row.get('id_conflict')}
        for order_row in load_orders():
            order_id = order_row.get('id')
            if order_id in (None, ''):
                continue
            for item in order_row.get('items') or []:
                if not isinstance(item, dict) or item.get('kind') in {SURCHARGE_KIND, DWG_KIND}:
                    continue
                spec = item.get('spec') if isinstance(item.get('spec'), dict) else None
                makeup = makeup_from_spec(spec) if spec else ''
                if not makeup:
                    makeup = makeup_from_product_name(item.get('name') or '')
                key = igu_match_key(makeup)
                if not key or key not in new_saved or key in conflict_keys or new_saved[key].get('id_conflict'):
                    continue
                current = new_saved[key]
                linked = list(current.get('order_ids') or [])
                if order_id not in linked and str(order_id) not in {str(entry) for entry in linked}:
                    linked.append(order_id)
                    current['order_ids'] = linked
                    if not current.get('first_used'):
                        current['first_used'] = str(order_row.get('date') or '')[:10]
        if new_saved != saved:
            atomic_write_json(path, {'products': new_saved})
            logger.info(
                'Production ID names normalized: %s renamed, %s merged, %s ID conflicts.',
                len(renamed), len(merged), len(conflicts),
            )
            for row in renamed + merged:
                logger.info('Production build %s from %s', row.get('after') or row.get('product_name'), row.get('before') or row.get('from'))
            for row in conflicts:
                logger.warning('Production ID conflict for %s: %s', row['product_name'], ', '.join(row['ids']))
        return {'renamed': renamed, 'merged': merged, 'conflicts': conflicts}


def write_order_workbook(order):
    """Save the file generated when an order is confirmed. A blank product ID does not stop this."""
    import currency_rules
    rate, _effective = currency_rules.rate_on((order or {}).get('date'))
    folder = os.path.join(data_dir(), 'production_exports')
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, production_filename(order))
    payload = workbook_bytes(order.get('items') or [], (order or {}).get('currency'), rate)
    with open(path, 'wb') as handle:
        handle.write(payload)
    return path
