"""Detect explicit construction-period indexes in uploaded project documents."""
import json
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

_period_slots = threading.BoundedSemaphore(3)


def indexes(text):
    matches = re.findall(r'строительств\w*\s*(?:№|номер)\s*(\d+)|(\d+)\s+индекс\b|\bиндекс\s*(?:ТСН\s*(?:№|номер|:)?|№|номер)\s*(\d+)', text or '', re.I)
    return {int(a or b or c) for a, b, c in matches if 0 < int(a or b or c) <= 999999}


def document_period(text):
    """Keep the construction pair separate from the equipment index."""
    pairs = re.findall(r'(?<!\d)([1-9]\d{0,5})\s*индекс\s*[/,;–-]\s*доп(?:олнени[ея]|\.)\s*№?\s*([1-9]\d{0,2})\b', text, re.I)
    if pairs:
        return {int(i) for i, _ in pairs}, {int(a) for _, a in pairs}
    additions = re.findall(
        r'\bТСН(?:[-–]2001(?:\.(?!13\b)\d+)?)?(?![.\d-])\s*[,(/–-]?\s*(?:МГЭ\s*)?(?:с уч[её]том\s+)?'
        r'доп(?:олнени[еяй]|\.)\s*(?:№|номер)?\s*:?\s*(?:1\s*[-–]\s*)?([1-9]\d{0,2})\b',
        text, re.I)
    return indexes(text), set(map(int, additions))


def catalog_addition(index):
    from .works_fetcher import fetch_period_by_index
    from .estimate_formulas import period_addition
    try:
        return period_addition(fetch_period_by_index(index))
    except (ValueError, RuntimeError, OSError):
        return None


def document_role(title):
    """Recognize a section heading without treating generic project cover text as a type."""
    text = ' '.join(title[:3000].lower().split())
    patterns = {
        'vor': r'ведомость объ[её]мов (?:строительных )?работ',
        'estimate': r'локальн(?:ая смета|ый сметный расч[её]т)',
        'pos': r'проект организации строительства',
        'pz': r'пояснительная записка',
        'pd': r'(?:конструктивные|архитектурные) решения.{0,80}текстовая часть',
        'drawing': r'план (?:\d+[- ]?(?:го )?этажа|типового этажа|фундаментов|перекрыти[яй])',
    }
    matches = [role for role, pattern in patterns.items() if re.search(pattern, text)]
    return matches[0] if len(matches) == 1 else None


def pdf_indexes(stream, additions=None, roles=None):
    # Werkzeug spools multipart uploads to seekable files. Reuse that descriptor
    # rather than copying the PDF into RAM or sharing the HTTP process's GIL.
    if isinstance(stream, tempfile.SpooledTemporaryFile):
        with _period_slots:
            result = subprocess.run(
                [sys.executable, '-m', 'src.services.tsn_period'],
                cwd=Path(__file__).resolve().parents[2], stdin=stream,
                stdout=subprocess.PIPE, check=True, timeout=3600,
            )
        found, extra, role = json.loads(result.stdout)
    else:
        found, extra, role = _read_indexes(stream)
    if roles is not None and role:
        roles.add(role)
    if additions is not None:
        additions.update(extra)
    return set(found)


def _read_indexes(stream):
    import pdfplumber
    found, extra = set(), set()
    role = None
    with pdfplumber.open(stream, pages=range(1, 31)) as book:
        for page in book.pages:
            text = page.extract_text() or ''
            if page.page_number <= 2 and not role:
                role = document_role(text)
            periods, additions = document_period(text)
            found.update(periods)
            extra.update(additions)
            page.close()
    return sorted(found), sorted(extra), role


def estimate_parameters(stream, filename):
    """Find explicit TSN index and addition in an estimate, without guessing."""
    from pathlib import Path
    suffix = Path(filename or '').suffix.lower()
    if suffix == '.pdf':
        import pdfplumber
        with pdfplumber.open(stream) as book:
            text = '\n'.join(page.extract_text() or '' for page in book.pages[:30])
    elif suffix == '.xlsx':
        from openpyxl import load_workbook
        book = load_workbook(stream, read_only=True, data_only=True)
        try:
            text = '\n'.join(' '.join(str(v) for v in row if v is not None)
                             for sheet in book.worksheets if sheet.sheet_state == 'visible'
                             for row in sheet.iter_rows(max_row=30, values_only=True))
        finally:
            book.close()
    else:
        raise ValueError('Смета должна быть в формате PDF или XLSX')
    found, additions = document_period(text)
    if not additions:
        # The equipment supplement can follow the construction index on the same line.
        text = re.sub(r'\bТСН[-–]2001\.13(?:-\d+)?\s*(?:МГЭ\s*)?доп(?:олнени[еяй]|\.)\s*(?:№|номер)?\s*:?\s*\d+', '', text, flags=re.I)
        additions = {int(first or second) for first, second in re.findall(
            r'дополнени(?:е|я|ю|й)\s*(?:№|номер)?\s*:?\s*(?:1\s*[-–]\s*)?([1-9]\d{0,2})\b|доп\.\s*№?\s*([1-9]\d{0,2})\b', text, re.I)}
    return {'index': next(iter(found)) if len(found) == 1 else None,
            'addition': next(iter(additions)) if len(additions) == 1 else None,
            'conflict': len(found) > 1, 'addition_conflict': len(additions) > 1}


if __name__ == '__main__':
    print(json.dumps(_read_indexes(sys.stdin.buffer)))
