"""Read an ORGADATA GLASS ORDER PDF into a per-size quote.

The file is a text PDF from combit List & Label. The heading on the page is
still "Glass/Panel Order". A scan with no text layer is refused. Position /
Number is a floor code. The production product ID is looked up later from the
IGU build and is never invented here.
"""

import os
import re

from storage import atomic_write_json, data_dir, lock_for, read_json

SOURCE_LABEL = 'ORGADATA GLASS ORDER'
HEADING = 'Glass/Panel Order'
SCANNED_MESSAGE = 'scanned PDF not supported yet'

_PAGE_RE = re.compile(r'^page\s+\d+\s*$', re.IGNORECASE)
_DATE_RE = re.compile(r'^Date:\s*(\d{4}-\d{2}-\d{2})\b', re.IGNORECASE)
_PROJECT_RE = re.compile(
    r'^Project name:\s*(?P<project>.*?)\s+Job number:\s*(?P<po>\S+)\s*$',
    re.IGNORECASE,
)
_CONTACT_RE = re.compile(r'^Person in Charge:\s*(?P<name>.+?)\s*$', re.IGNORECASE)
_THICKNESS_RE = re.compile(
    r'^Thickness:\s*(?P<body>.+?)(?:\s+Spacer:\s*(?P<spacer>.+))?$',
    re.IGNORECASE,
)
_ROW_RE = re.compile(
    r'^(?P<floor>[A-Za-z]{1,6}\d{1,4}\s*/\s*\d+)\s+'
    r'(?P<qty>\d+)\s+'
    r'(?P<width>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s+'
    r'(?P<height>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?:\s|$)',
)
_SUM_RE = re.compile(r'^Sum:\s*(?P<qty>\d+)\b', re.IGNORECASE)
_SUM_QTY_RE = re.compile(r'Sum Quantity:\s*(?P<qty>\d+)\s*Pcs', re.IGNORECASE)
_PANE_RE = re.compile(r'(\d+(?:\.\d+)?)\s*mm', re.IGNORECASE)
_MM_VALUE_RE = re.compile(r'(\d+(?:\.\d+)?)\s*mm', re.IGNORECASE)
_CLEAR = {
    'planibel g', 'planibel clear', 'clear', 'clear glass', 'float', 'float glass',
}
_MAKERS = {'agc', 'guardian', 'vitro', 'cardinal', 'pilkington'}
_SKIP_TOKENS = {'tempered', 'argon', 'annealed', 'and', 'with', 'the', 'mm'}


class OrgadataImportError(ValueError):
    pass


def _collapse(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip()


def _norm(value):
    text = _collapse(value).casefold().replace('aluminium', 'aluminum')
    text = re.sub(r'\([^)]*\)', ' ', text)
    text = re.sub(r'\b\d+(?:\.\d+)?\s*mm\b', ' ', text)
    text = re.sub(r'[^a-z0-9+./ -]+', ' ', text)
    return _collapse(text)


def _number(token):
    return float(str(token).replace(',', '').replace(' ', ''))


_DIM = (
    r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?'
    r'(?:\s*-\s*\d+\s*/\s*\d+|\s+\d+\s*/\s*\d+)?'
    r'\s*(?:"|″|”)?'
)
# A position is any label ending in " / n", including "Door 02 / 1" and "W01 / 1".
_FLOOR_LABEL = r'[A-Za-z].{0,40}?\s*/\s*\d+'
_ROW_LOOSE_RE = re.compile(
    r'^(?:(?P<floor>' + _FLOOR_LABEL + r')\s+)?'
    r'(?P<qty>\d{1,4})\s+'
    r'(?P<width>' + _DIM + r')\s+'
    r'(?P<height>' + _DIM + r')(?:\s|$)',
    re.IGNORECASE,
)
_FLOOR_ONLY_RE = re.compile(r'^' + _FLOOR_LABEL + r'\s*$')
_LONE_DIM_RE = re.compile(r'^' + _DIM + r'$', re.IGNORECASE)


def _measure_mm(token):
    """A millimetre number, or an inch fraction such as 47 1/4 or 47-1/4\"."""
    text = _collapse(token).replace('″', '"').replace('”', '"')
    fraction = re.search(r'(\d+)\s*/\s*(\d+)', text)
    if fraction:
        den = int(fraction.group(2)) or 1
        head = text[:fraction.start()].replace('"', '').replace(',', '')
        whole_match = re.search(r'(\d+(?:\.\d+)?)\s*$', head)
        whole = float(whole_match.group(1)) if whole_match else 0.0
        inches = whole + int(fraction.group(1)) / den
        return round(inches * 25.4, 2)
    return _number(text.replace('"', ''))


def _usable_size(width, height):
    try:
        return float(width) >= 50 and float(height) >= 50
    except (TypeError, ValueError):
        return False


def _parse_size_line(line):
    """One size row. Width and height may be millimetres or inch fractions."""
    match = _ROW_RE.match(line) or _ROW_LOOSE_RE.match(line)
    if not match:
        return None
    width = _measure_mm(match.group('width'))
    height = _measure_mm(match.group('height'))
    if not _usable_size(width, height):
        return None
    try:
        qty = int(match.group('qty'))
    except (TypeError, ValueError):
        return None
    if qty < 1 or qty > 10000:
        return None
    floor = match.group('floor') if 'floor' in match.groupdict() else ''
    return {
        'floor': _floor(floor) if floor else '',
        'qty': qty,
        'width_mm': width,
        'height_mm': height,
    }


def _floor(value):
    text = _collapse(value)
    return re.sub(r'\s*/\s*', ' / ', text)


def _path(name):
    return os.path.join(data_dir(), name)


def load_imports():
    rows = read_json(_path('orgadata_imports.json'), [])
    return rows if isinstance(rows, list) else []


def save_imports(rows):
    path = _path('orgadata_imports.json')
    with lock_for(path):
        atomic_write_json(path, rows)


def add_import(record):
    rows = load_imports()
    stored = dict(record)
    stored['id'] = max([int(row.get('id') or 0) for row in rows] or [0]) + 1
    rows.append(stored)
    save_imports(rows)
    return stored


def replace_import(import_id, record):
    rows = load_imports()
    for index, row in enumerate(rows):
        if row.get('id') == import_id:
            rows[index] = record
            save_imports(rows)
            return record
    return None


def load_aliases():
    data = read_json(_path('orgadata_aliases.json'), {})
    return data if isinstance(data, dict) else {}


def aliases_for(customer_id):
    stored = load_aliases().get(customer_id or '') or {}
    glass = stored.get('glass') if isinstance(stored.get('glass'), dict) else {}
    spacer = stored.get('spacer') if isinstance(stored.get('spacer'), dict) else {}
    return {'glass': {str(key): value for key, value in glass.items()},
            'spacer': {str(key): value for key, value in spacer.items()}}


def remember_aliases(customer_id, glass, spacer):
    """Remember source text to an ERP product. Blank keys are ignored."""
    if not customer_id:
        return aliases_for('')
    all_rows = load_aliases()
    current = aliases_for(customer_id)
    for source, product in (glass or {}).items():
        key = _norm(source)
        if key and product:
            current['glass'][key] = product
    for source, product in (spacer or {}).items():
        key = _norm(source)
        if key and product:
            current['spacer'][key] = product
    all_rows[customer_id] = current
    path = _path('orgadata_aliases.json')
    with lock_for(path):
        atomic_write_json(path, all_rows)
    return current


def _lines_from_words(words):
    """Rebuild reading order from word boxes. Words on one baseline stay one line."""
    rows = []
    for word in sorted(words or [], key=lambda item: (round(float(item.get('top') or 0), 1), float(item.get('x0') or 0))):
        text = _collapse(word.get('text'))
        if not text:
            continue
        top = float(word.get('top') or 0)
        if rows and abs(top - rows[-1]['top']) <= 2.5:
            rows[-1]['words'].append(text)
        else:
            rows.append({'top': top, 'words': [text]})
    return [' '.join(row['words']) for row in rows]


def _pdftotext(path, mode):
    import shutil
    import subprocess
    binary = shutil.which('pdftotext')
    if not binary:
        return ''
    try:
        out = subprocess.check_output(
            [binary, mode, '-enc', 'UTF-8', path, '-'],
            stderr=subprocess.DEVNULL, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return ''
    return out.decode('utf-8', errors='replace')


def read_pdf_texts(path):
    """Layout text, raw text, and word boxes. A PDF with no text layer is refused.

    pdftotext -layout keeps the table in rows. -raw and pdfplumber's plain
    extract follow the file order, which is sometimes the only place a size
    row survives. The caller keeps whichever read finds the size rows.
    """
    import pdfplumber

    texts = []
    for mode in ('-layout', '-raw'):
        extracted = _pdftotext(path, mode)
        if extracted.strip():
            texts.append(extracted)
    saw_text = False
    with pdfplumber.open(path) as pdf:
        if not pdf.pages:
            raise OrgadataImportError('The PDF has no pages.')
        layout_pages = []
        raw_pages = []
        word_pages = []
        for page in pdf.pages:
            layout = page.extract_text(layout=True) or ''
            raw = page.extract_text(layout=False) or ''
            words = page.extract_words(use_text_flow=False, keep_blank_chars=False) or []
            if not words and page.chars:
                words = _words_from_chars(page.chars)
            if layout.strip() or raw.strip() or words or page.chars:
                saw_text = True
            layout_pages.append(layout)
            raw_pages.append(raw)
            word_pages.append('\n'.join(_lines_from_words(words)))
    if not saw_text and not texts:
        raise OrgadataImportError(SCANNED_MESSAGE)
    for pages in (layout_pages, raw_pages, word_pages):
        text = '\n'.join(page for page in pages if page)
        if text.strip():
            texts.append(text)
    return texts


def read_pdf_text(path):
    """Layout text from a text PDF. A PDF with no text layer is refused."""
    texts = read_pdf_texts(path)
    return texts[0] if texts else ''


def _words_from_chars(chars):
    groups = []
    for char in sorted(chars, key=lambda item: (float(item.get('top') or 0), float(item.get('x0') or 0))):
        text = str(char.get('text') or '')
        if not text or text.isspace():
            continue
        top = float(char.get('top') or 0)
        x0 = float(char.get('x0') or 0)
        x1 = float(char.get('x1') or x0)
        if groups and abs(top - groups[-1]['top']) <= 2.5 and x0 - groups[-1]['x1'] <= 1.8:
            groups[-1]['text'] += text
            groups[-1]['x1'] = max(groups[-1]['x1'], x1)
        else:
            groups.append({'text': text, 'top': top, 'x0': x0, 'x1': x1})
    return groups


_HEADER_FIELDS = ('sender', 'reference_date', 'project', 'po', 'contact', 'sum_quantity')


def _size_row_count(document):
    return sum(len(block.get('lines') or []) for block in (document or {}).get('blocks') or [])


def parse_pdf(path):
    """Use the read with the size rows, and the first non-empty header from every read.

    One extract can keep the table and drop Project name, Job number, and
    Person in Charge. Another extract keeps those lines and drops the rows.
    The blocks come from the read with the most size rows. Each header field
    is the first non-empty value in read order, so a later row-only extract
    cannot replace a job name that an earlier read already found.
    """
    texts = read_pdf_texts(path)
    parsed = []
    failure = None
    for text in texts:
        try:
            parsed.append(parse_text(text))
        except OrgadataImportError as exc:
            failure = exc
    if not parsed:
        raise failure or OrgadataImportError(SCANNED_MESSAGE)
    best = max(parsed, key=_size_row_count)
    for field in _HEADER_FIELDS:
        for document in parsed:
            if document.get(field):
                best[field] = document[field]
                break
    return best


def _pane_parts(thickness):
    """Glass, gap, glass... from '6/16/6 = 28 mm'. Overall millimetres are the last number."""
    body = str(thickness or '')
    formula = body.split('=', 1)[0]
    numbers = [int(float(part)) for part in re.findall(r'\d+(?:\.\d+)?', formula)]
    overall = None
    match = re.search(r'=\s*(\d+(?:\.\d+)?)', body)
    if match:
        overall = int(float(match.group(1)))
    if len(numbers) >= 3 and len(numbers) % 2 == 1:
        return numbers, overall
    return [], overall


def _lite_source(raw):
    text = _collapse(re.sub(r'\(\s*\d+\s*\)', ' ', raw or ''))
    parts = [part for part in text.split() if part.casefold() not in _MAKERS]
    return _collapse(' '.join(parts))


def _lites_from_compact(name):
    """'6Solarban 60-18-4SolarCoat-18- 6Clear' is glass, gap, glass, gap, glass.

    Thickness is glued to the glass name. Gaps sit between hyphens. Stray
    spaces, as in '-18- 6Clear' and 'Solarban 60', are not part of the gap.
    """
    text = _collapse(name)
    if not text or 'mm' in text.casefold():
        return None
    glasses = list(re.finditer(
        r'(\d+(?:\.\d+)?)([A-Za-z](?:[A-Za-z]| \d+)*)',
        text,
    ))
    if len(glasses) < 2:
        return None
    gaps = [int(float(part)) for part in re.findall(r'-\s*(\d+(?:\.\d+)?)\s*-', text)]
    if len(gaps) != len(glasses) - 1:
        return None
    lites = []
    for match in glasses:
        source = _lite_source(match.group(2))
        if not source:
            return None
        lites.append({'thickness_mm': int(float(match.group(1))), 'source': source})
    return {'lites': lites, 'gaps': gaps}


def _lites_from_name(name, panes):
    """Named lites in order. A leading overall thickness is not a lite."""
    detail = name
    if ',' in name and 'mm' in name.split(',', 1)[1].casefold():
        detail = name.split(',', 1)[1]
    detail = re.sub(r'\bTEMPERED\b', ' ', detail, flags=re.IGNORECASE)
    detail = re.sub(r'\bARGON\b', ' ', detail, flags=re.IGNORECASE)
    detail = _collapse(detail)
    glass_mm = panes[::2] if panes else []
    matches = list(_PANE_RE.finditer(detail))
    prefix = ''
    start = 0
    if matches and glass_mm:
        first = int(float(matches[0].group(1)))
        if first != glass_mm[0]:
            following = matches[1].start() if len(matches) > 1 else len(detail)
            prefix = _lite_source(detail[matches[0].end():following])
            start = 1
    lites = []
    usable = matches[start:]
    for index, match in enumerate(usable):
        thickness = int(float(match.group(1)))
        end = usable[index + 1].start() if index + 1 < len(usable) else len(detail)
        source = _lite_source(detail[match.end():end].strip(' +'))
        if index == 0 and prefix:
            source = _collapse(f'{prefix} {source}')
        if source:
            lites.append({'thickness_mm': thickness, 'source': source})
    if glass_mm and len(lites) != len(glass_mm):
        return [], prefix
    for lite, expected in zip(lites, glass_mm):
        lite['thickness_mm'] = expected
    return lites, prefix


def _take_size_line(block, line):
    """Accept a size row on one line, or a floor, quantity, and two sizes on separate lines."""
    pending = block.setdefault('_pending', {'floor': '', 'qty': None, 'dims': []})
    parsed = _parse_size_line(line)
    if parsed:
        if not parsed['floor'] and pending.get('floor'):
            parsed['floor'] = pending['floor']
        block['lines'].append(parsed)
        block['_pending'] = {'floor': '', 'qty': None, 'dims': []}
        return True
    if _FLOOR_ONLY_RE.match(line):
        block['_pending'] = {'floor': _floor(line), 'qty': None, 'dims': []}
        return True
    if pending.get('floor') and pending.get('qty') is None and re.fullmatch(r'\d{1,4}', line):
        pending['qty'] = int(line)
        return True
    if pending.get('qty') and _LONE_DIM_RE.match(line):
        measured = _measure_mm(line)
        pending.setdefault('dims', []).append(measured)
        if len(pending['dims']) >= 2 and _usable_size(pending['dims'][0], pending['dims'][1]):
            block['lines'].append({
                'floor': pending.get('floor') or '',
                'qty': pending['qty'],
                'width_mm': pending['dims'][0],
                'height_mm': pending['dims'][1],
            })
            block['_pending'] = {'floor': '', 'qty': None, 'dims': []}
        return True
    return False


def _table_excerpt(lines):
    """The lines around the size table, so a missed layout can be read in the preview."""
    keys = ('position', 'quantity', 'width', 'height', 'sum:', 'sum quantity', ' id', 'id')
    indexes = []
    for index, line in enumerate(lines or []):
        folded = f' {line.casefold()} '
        if any(key in folded for key in keys):
            indexes.append(index)
    if not indexes:
        chosen = list(lines or [])[:30]
    else:
        start = max(0, min(indexes) - 1)
        end = min(len(lines), max(indexes) + 20)
        chosen = list(lines)[start:end]
    text = '\n'.join(chosen).strip()
    if len(text) > 1200:
        text = text[:1200].rstrip() + '…'
    return text


def _pdf_says_vt(source):
    """VT as its own word. STV in a job code is not VT."""
    return bool(re.search(r'(?i)(?<![A-Za-z])vt(?![A-Za-z])', str(source or '')))


def _pdf_says_tempered(source):
    return bool(re.search(r'(?i)\btempered\b', str(source or '')))


def _pdf_lite_marked(source):
    """Tempered only when this lite's own PDF text says VT or Tempered.

    The IGU name shown in the preview is built from the ERP selection. It is
    not PDF text and must not be read back as the tempered signal.
    """
    return _pdf_says_vt(source) or _pdf_says_tempered(source)


def _blank_block():
    return {
        'name': '',
        'configuration': '',
        'thickness': '',
        'spacer_source': '',
        'panes': [],
        'gaps': [],
        'lites': [],
        'tempered': False,
        'argon': False,
        'lines': [],
        'sum_qty': None,
        'warnings': [],
    }


def parse_text(text):
    """Turn pdftotext -layout output, or rebuilt PDF lines, into blocks and rows."""
    raw_lines = [line.rstrip() for line in str(text or '').replace('\r\n', '\n').replace('\r', '\n').split('\n')]
    lines = [_collapse(line) for line in raw_lines]
    if not any('glass/panel order' in line.casefold() for line in lines):
        raise OrgadataImportError(
            'This file is not an ORGADATA GLASS ORDER. The PDF must contain the heading Glass/Panel Order.'
        )
    document = {
        'sender': '',
        'reference_date': '',
        'project': '',
        'po': '',
        'contact': '',
        'blocks': [],
        'sum_quantity': None,
        'warnings': [],
    }
    for line in lines:
        if not document['sender'] and ' / ' in line and 'project name' not in line.casefold():
            document['sender'] = _collapse(line.split(' / ', 1)[0])
        date_match = _DATE_RE.match(line)
        if date_match:
            document['reference_date'] = date_match.group(1)
        project_match = _PROJECT_RE.match(line)
        if project_match:
            document['project'] = _collapse(project_match.group('project'))
            document['po'] = project_match.group('po')
        contact_match = _CONTACT_RE.match(line)
        if contact_match:
            document['contact'] = _collapse(contact_match.group('name'))
        sum_match = _SUM_QTY_RE.search(line)
        if sum_match:
            document['sum_quantity'] = int(sum_match.group('qty'))

    block = None
    collecting_name = False
    for line in lines:
        if not line or _PAGE_RE.match(line):
            continue
        if line.casefold() == 'glass':
            if block and (block['lines'] or block['name']):
                document['blocks'].append(block)
                block = _blank_block()
            elif block is None:
                block = _blank_block()
            collecting_name = False
            continue
        if line.lower().startswith('name:'):
            if block and (block['lines'] or block['name']):
                document['blocks'].append(block)
                block = _blank_block()
            elif block is None:
                block = _blank_block()
            block['name'] = _collapse(line.split(':', 1)[1])
            collecting_name = True
            continue
        if block is None:
            continue
        if line.lower().startswith('configuration:'):
            collecting_name = False
            block['configuration'] = _collapse(line.split(':', 1)[1])
            continue
        if line.lower().startswith('thickness:'):
            collecting_name = False
            match = _THICKNESS_RE.match(line)
            block['thickness'] = _collapse(match.group('body') if match else line.split(':', 1)[1])
            if match and match.group('spacer'):
                block['spacer_source'] = _collapse(match.group('spacer'))
            continue
        if line.lower().startswith('spacer:') and not block['spacer_source']:
            block['spacer_source'] = _collapse(line.split(':', 1)[1])
            continue
        if collecting_name and not line.lower().startswith('position'):
            igu_line = '+' in line and 'mm' in line.casefold() and parse_igu_description(line)
            if _parse_size_line(line) or _SUM_RE.match(line) or _FLOOR_ONLY_RE.match(line) or igu_line:
                collecting_name = False
            else:
                block['name'] = _collapse(f"{block['name']} {line}")
                block.setdefault('source_lines', []).append(line)
                continue
        block.setdefault('source_lines', []).append(line)
        if line.casefold() in {'id', 'position', 'number'} or line.casefold().startswith('position /'):
            collecting_name = False
            continue
        taken = _take_size_line(block, line)
        if taken:
            collecting_name = False
            continue
        sum_match = _SUM_RE.match(line)
        if sum_match:
            block['sum_qty'] = int(sum_match.group('qty'))
    if block and (block['lines'] or block['name']):
        document['blocks'].append(block)
    if not document['blocks']:
        raise OrgadataImportError('The Glass/Panel Order has no glass blocks.')

    line_number = 1
    total_qty = 0
    for block_index, block in enumerate(document['blocks']):
        panes, overall = _pane_parts(block['thickness'])
        block['gaps'] = panes[1::2]
        folded = block['name'].casefold()
        block['tempered'] = bool(re.search(r'\btempered\b', folded))
        block['argon'] = bool(re.search(r'\bargon\b', folded))
        lites, _prefix = _lites_from_name(block['name'], panes)
        if not lites:
            compact = _lites_from_compact(block['name'])
            if compact:
                lites = compact['lites']
                glass_mm = panes[::2] if panes else []
                if glass_mm and len(lites) == len(glass_mm):
                    for lite, mm in zip(lites, glass_mm):
                        lite['thickness_mm'] = mm
                    block['gaps'] = panes[1::2]
                elif not block['gaps']:
                    block['gaps'] = compact['gaps']
        if panes and not lites:
            block['warnings'].append('The glass name could not be split into the thicknesses on this block.')
            lites = [{'thickness_mm': mm, 'source': block['name']} for mm in panes[::2]]
        block['lites'] = lites
        for lite in lites:
            lite['tempered'] = _pdf_lite_marked(lite.get('source'))
        if not block['lines']:
            excerpt = _table_excerpt(block.get('source_lines') or [])
            note = 'This glass block has no size rows.'
            if excerpt:
                note += ' Text near the size table:\n' + excerpt
            block['warnings'].append(note)
        got = sum(row['qty'] for row in block['lines'])
        total_qty += got
        if block['sum_qty'] is not None and got != block['sum_qty']:
            block['warnings'].append(
                f'Quantity {got} does not match the Sum: row ({block["sum_qty"]}).'
            )
        for row in block['lines']:
            row['line_number'] = line_number
            row['block'] = block_index
            line_number += 1
        if overall and panes and sum(panes) != overall:
            block['warnings'].append(
                f'Thickness parts add up to {sum(panes)} mm, not {overall} mm.'
            )
        block.pop('source_lines', None)
        block.pop('_pending', None)
    if document['sum_quantity'] is not None and total_qty != document['sum_quantity']:
        document['warnings'].append(
            f'Quantity {total_qty} does not match Sum Quantity: {document["sum_quantity"]} Pcs.'
        )
    return document


def _thickness_of(name):
    match = _MM_VALUE_RE.search(str(name or ''))
    if not match:
        return None
    value = float(match.group(1))
    return int(value) if value == int(value) else value


def _phrase(name):
    text = _norm(name)
    text = re.sub(r'\b(jumbo|large|sqf)\b', ' ', text)
    return _collapse(text)


def _clear_product(thickness, names):
    hits = []
    for name in names:
        if _thickness_of(name) != thickness:
            continue
        if _phrase(name) == 'clear glass':
            hits.append(name)
    plain = [name for name in hits if 'jumbo' not in name.casefold() and 'large' not in name.casefold()]
    if len(plain) == 1:
        return plain[0]
    if len(hits) == 1:
        return hits[0]
    return ''


def _is_temper_twin(name):
    from quoting import default_temper
    return default_temper(name) == 'yes' or _pdf_says_vt(name)


def _choose_family_hit(hits, tempered):
    """Plain Solarban 60 stays Solarban60. VT is used only when the PDF says so."""
    from quoting import glass_family
    if len(hits) == 1:
        only = hits[0]
        if _is_temper_twin(only) and not tempered:
            return ''
        return only
    families = {}
    for name in hits:
        families.setdefault(glass_family(name), []).append(name)
    if len(families) != 1:
        return ''
    group = next(iter(families.values()))
    twins = [name for name in group if _is_temper_twin(name)]
    plains = [name for name in group if name not in twins]
    if tempered and len(twins) == 1:
        return twins[0]
    if not tempered and len(plains) == 1:
        return plains[0]
    return ''


def _token_product(source, thickness, names, tempered=False):
    tokens = [
        token for token in _norm(source).split()
        if token not in _SKIP_TOKENS and token not in _MAKERS and not token.isdigit()
    ]
    if not tokens:
        return ''
    hits = []
    for name in names:
        if _thickness_of(name) != thickness:
            continue
        if 'jumbo' in name.casefold() or ' large' in name.casefold():
            continue
        phrase = _phrase(name)
        if all(token in phrase for token in tokens):
            hits.append(name)
    if len(hits) == 1:
        return hits[0]
    wanted = ' '.join(tokens)
    exact = [name for name in hits if _phrase(name) == wanted]
    if len(exact) == 1:
        return exact[0]
    return _choose_family_hit(hits, tempered)


def glass_alias_key(source):
    return _norm(source)


def spacer_alias_key(source, gap):
    return _norm(f'{source} {gap}')


def _family_at(product, thickness, names):
    from quoting import glass_family
    family = glass_family(product)
    hits = [
        name for name in names
        if glass_family(name) == family and _thickness_of(name) == thickness
        and 'jumbo' not in name.casefold() and ' large' not in name.casefold()
    ]
    if len(hits) == 1:
        return hits[0]
    return ''


def _mentions_optisolar(text):
    folded = _norm(text).replace(' ', '')
    return 'optisolar' in folded or 'ud80' in folded


def _optisolar_product(thickness, names, tempered):
    """Optisolar UD80 only. Solarban and other coatings are a different glass."""
    hits = []
    for name in names:
        if _thickness_of(name) != thickness:
            continue
        if 'jumbo' in name.casefold() or ' large' in name.casefold():
            continue
        if _mentions_optisolar(name):
            hits.append(name)
    if len(hits) == 1:
        only = hits[0]
        if _is_temper_twin(only) and not tempered:
            return ''
        return only
    return _choose_family_hit(hits, tempered)


def _missing_glass_warning(source, thickness, marked=False):
    if _mentions_optisolar(source):
        mm = thickness if thickness not in (None, '') else ''
        return (
            f'Optisolar UD80 {mm}mm is not in the price list; '
            'add it under Pricing > Add a glass'
        )
    if re.search(r'(?i)solarban\s*60', source or '') and not marked:
        return (
            f'No regular Solarban60 {thickness}mm product for {source}. '
            'Solarban60 VT was not used because the PDF does not say VT or Tempered.'
        )
    return f'Choose an ERP glass for {source or "this lite"}.'


def match_glass(source, thickness, names, aliases, tempered=False):
    """One ERP glass, or blank when the source is not a confident price-list match.

    Plain Solarban 60 and Solarban60 stay on Solarban60 and Annealed. Solarban60
    VT is used only when this lite's PDF text itself says VT or Tempered. A
    remembered alias that points at VT is ignored unless the PDF says that.
    Optisolar UD80 never falls back to Solarban or another coating, even when
    a saved alias says so. If that product is missing, the lite stays unmatched.
    If the regular product is missing, the lite stays unmatched.
    """
    marked = bool(tempered) or _pdf_lite_marked(source)
    if _mentions_optisolar(source):
        saved = (aliases or {}).get(glass_alias_key(source)) or ''
        if saved and not _mentions_optisolar(saved):
            saved = ''
        if saved and _is_temper_twin(saved) and not marked:
            saved = ''
        if saved:
            known = next((name for name in names if name.casefold() == str(saved).casefold()), '')
            if known and _mentions_optisolar(known) and _thickness_of(known) == thickness:
                if not (_is_temper_twin(known) and not marked):
                    return known
        return _optisolar_product(thickness, names, marked)
    saved = (aliases or {}).get(glass_alias_key(source)) or ''
    if saved and _is_temper_twin(saved) and not marked:
        saved = ''
    if saved:
        known = next((name for name in names if name.casefold() == str(saved).casefold()), '')
        if known and _is_temper_twin(known) and not marked:
            known = ''
        if known and _thickness_of(known) == thickness:
            return known
        if known:
            moved = _family_at(known, thickness, names)
            if moved and not (_is_temper_twin(moved) and not marked):
                return moved
    text = _norm(source)
    text = _collapse(' '.join(part for part in text.split() if part not in _MAKERS))
    if text in _CLEAR:
        return _clear_product(thickness, names)
    return _token_product(source, thickness, names, tempered=marked)


def parse_igu_description(text):
    """Split a plus-joined IGU name. A plain glass name returns None.

    '28 - 4mmSolarban60+20mmSuperSpacer with Argon(Polysulfide)+4mmSolarCoat'
    is two 4 mm lites, a 20 mm SuperSpacer, and argon. A triple pane is
    glass, spacer, glass, spacer, glass. The leading overall millimetres
    are not a lite.
    """
    raw = _collapse(text)
    if not raw or '+' not in raw:
        return None
    from production import makeup_from_product_name
    makeup = makeup_from_product_name(raw)
    if not makeup or makeup.count('+') < 2:
        return None
    parts = [part for part in makeup.split('+') if part]
    if len(parts) < 3 or len(parts) % 2 == 0:
        return None
    parsed = []
    for part in parts:
        match = re.match(r'(\d+(?:\.\d+)?)\s*mm\s*(.+)$', part, re.IGNORECASE)
        if not match:
            return None
        body = _collapse(match.group(2))
        if not body:
            return None
        parsed.append((int(float(match.group(1))), body))
    lites = []
    spacers = []
    argon = False
    tempered = False
    for index, (mm, body) in enumerate(parsed):
        if index % 2 == 0:
            marked = bool(re.search(r'\btempered\b', body, re.IGNORECASE))
            if marked:
                tempered = True
            source = _lite_source(re.sub(r'\btempered\b', ' ', body, flags=re.IGNORECASE))
            if not source:
                return None
            lites.append({'thickness_mm': mm, 'source': source, 'tempered': marked})
            continue
        if re.search(r'\bargon\b', body, re.IGNORECASE):
            argon = True
        note = ''
        found = re.search(r'\(([^)]+)\)', body)
        if found:
            note = _collapse(found.group(1))
        source = re.split(r'\bwith\b', body, maxsplit=1, flags=re.IGNORECASE)[0]
        source = _collapse(re.sub(r'\([^)]*\)', ' ', source))
        if not source:
            return None
        spacers.append({'gap_mm': mm, 'source': source, 'sealant_note': note})
    if len(lites) < 2 or len(spacers) != len(lites) - 1:
        return None
    return {'lites': lites, 'spacers': spacers, 'argon': argon, 'tempered': tempered}


def match_igu_description(text, glass_names, spacer_names, aliases=None):
    """Map an IGU description with the same glass and spacer matchers as a Glass/Panel Order."""
    parsed = parse_igu_description(text)
    if not parsed:
        return None
    aliases = aliases or {}
    glass_aliases = aliases.get('glass') or {}
    spacer_aliases = aliases.get('spacer') or {}
    lites = []
    spacers = []
    warnings = []
    for lite in parsed['lites']:
        marked = bool(lite.get('tempered')) or bool(parsed['tempered'] and not any(
            row.get('tempered') for row in parsed['lites']
        ))
        product = match_glass(
            lite['source'], lite['thickness_mm'], glass_names, glass_aliases, tempered=marked,
        )
        lites.append({
            'source': lite['source'],
            'thickness_mm': lite['thickness_mm'],
            'product': product,
            'temper': _lite_temper(product, lite['source'], marked),
            'matched': bool(product),
        })
        if not product:
            warnings.append(f'Choose an ERP glass for {lite["source"]}.')
    for spacer in parsed['spacers']:
        product = match_spacer(spacer['source'], spacer['gap_mm'], spacer_names, spacer_aliases)
        spacers.append({
            'source': spacer['source'],
            'gap_mm': spacer['gap_mm'],
            'product': product,
            'matched': bool(product),
            'sealant_note': spacer.get('sealant_note') or '',
        })
        if not product:
            warnings.append(f'Choose an ERP spacer for {spacer["source"]} {spacer["gap_mm"]} mm.')
    return {
        'igu': True,
        'argon': parsed['argon'],
        'tempered': parsed['tempered'],
        'lites': lites,
        'spacers': spacers,
        'warnings': warnings,
        'matched': not warnings,
    }


def _lite_temper(product, source, lite_tempered):
    """Annealed unless this lite's PDF text says VT or Tempered.

    The product name is not a signal. Choosing Solarban60 VT by mistake must
    not then flip the selector to Tempered.
    """
    if lite_tempered or _pdf_lite_marked(source):
        return 'yes'
    return 'n/a'


def match_spacer(source, gap, names, aliases):
    saved = (aliases or {}).get(spacer_alias_key(source, gap)) or ''
    if saved:
        known = next((name for name in names if name.casefold() == str(saved).casefold()), '')
        if known and _thickness_of(known) == gap:
            return known
    folded = _norm(source)
    if 'technoform' in folded or folded.startswith('techno'):
        kind = 'techno'
    elif 'superspacer' in folded or 'super spacer' in folded:
        kind = 'super'
    else:
        return ''
    hits = []
    for name in names:
        if _thickness_of(name) != gap:
            continue
        lowered = name.casefold()
        if kind == 'techno' and 'techno' in lowered:
            hits.append(name)
        if kind == 'super' and 'super' in lowered:
            hits.append(name)
    if len(hits) == 1:
        return hits[0]
    return ''


def map_document(document, glass_names, spacer_names, aliases=None):
    """Fill ERP products on each block. Unmatched lites stay blank."""
    aliases = aliases or {'glass': {}, 'spacer': {}}
    mapped = []
    for block in document.get('blocks') or []:
        item = dict(block)
        item['warnings'] = list(block.get('warnings') or [])
        lites = []
        for lite in block.get('lites') or []:
            source = lite.get('source') or ''
            marked = bool(lite.get('tempered')) or _pdf_lite_marked(source) or bool(block.get('tempered'))
            product = match_glass(
                source, lite.get('thickness_mm'), glass_names, aliases.get('glass'),
                tempered=marked,
            )
            if product and _is_temper_twin(product) and not marked:
                product = ''
            lites.append({
                'source': source,
                'thickness_mm': lite.get('thickness_mm'),
                'product': product,
                'temper': _lite_temper(product, source, marked),
                'matched': bool(product),
            })
            if not product:
                item['warnings'].append(_missing_glass_warning(source, lite.get('thickness_mm'), marked))
        spacers = []
        gaps = list(block.get('gaps') or [])
        for index, gap in enumerate(gaps):
            product = match_spacer(block.get('spacer_source'), gap, spacer_names, aliases.get('spacer'))
            spacers.append({
                'source': block.get('spacer_source') or '',
                'gap_mm': gap,
                'product': product,
                'matched': bool(product),
            })
            if not product and block.get('spacer_source'):
                item['warnings'].append(
                    f'Choose an ERP spacer for {block.get("spacer_source")} {gap} mm.'
                )
        item['lites'] = lites
        item['spacers'] = spacers
        item['lines'] = [dict(line) for line in block.get('lines') or []]
        mapped.append(item)
    output = dict(document)
    output['blocks'] = mapped
    return output


def customer_matches(sender, customer_id, customer):
    """Open Windows and HighQ match the company name the ERP already uses."""
    key = _norm(sender)
    name = _norm((customer or {}).get('name'))
    ident = _norm(customer_id)
    if key.startswith('highq'):
        return name.startswith('highq') or ident.startswith('highq')
    if key.startswith('open windows') or key.startswith('openwindows'):
        return name.startswith('open windows') or name.startswith('openwindows') or ident.startswith('open windows')
    if not key:
        return False
    return name == key or name.startswith(key) or ident == key


def matching_customers(sender, customers):
    found = []
    for customer_id, customer in (customers or {}).items():
        if customer_matches(sender, customer_id, customer):
            found.append(customer_id)
    return found
