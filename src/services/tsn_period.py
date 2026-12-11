"""Detect explicit construction-period indexes in uploaded project documents."""
import re


def indexes(text):
    matches = re.findall(r'строительств\w*\s*(?:№|номер)\s*(\d+)|(\d+)\s+индекс\b|индекс(?:\s+ТСН)?\s*(?:№|номер)\s*(\d+)', text or '', re.I)
    return {int(a or b or c) for a, b, c in matches if 0 < int(a or b or c) <= 999999}


def pdf_indexes(stream):
    import pdfplumber
    with pdfplumber.open(stream) as book:
        return set().union(*(indexes(page.extract_text() or '') for page in book.pages[:30]))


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
    found = indexes(text)
    additions = {int(first or second) for first, second in re.findall(
        r'дополнени(?:е|я|ю|й)\s*(?:№|номер)?\s*(?:1\s*[-–]\s*)?(\d+)|доп\.\s*(?:№)?\s*(\d+)', text, re.I)}
    paired = {(int(index), int(addition)) for index, addition in re.findall(
        r'(?<!\d)(\d+)\s*индекс\s*/\s*дополнени(?:е|я)\s*(\d+)', text, re.I)}
    if paired:
        found = {index for index, _ in paired}
        additions = {addition for _, addition in paired}
    return {'index': next(iter(found)) if len(found) == 1 else None,
            'addition': next(iter(additions)) if len(additions) == 1 else None,
            'conflict': len(found) > 1, 'addition_conflict': len(additions) > 1}
