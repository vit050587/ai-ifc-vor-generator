"""Final presentation of VOR workbooks, after volume warnings have been collected."""
from copy import copy
from itertools import chain
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZipFile

from openpyxl import load_workbook

from openpyxl.styles import PatternFill


def save_vor(book, output):
    # Templates and copied sheets also carry styles. Work on existing cells only.
    empty = PatternFill()
    for sheet in book:
        for cell in chain(sheet._cells.values(), sheet.row_dimensions.values(), sheet.column_dimensions.values()):
            if not cell.has_style:
                continue
            if cell._style.fillId:
                cell._style = copy(cell._style)
                cell.fill = empty
            color = cell.font.color
            if color and ((color.type == 'rgb' and color.rgb[-6:].upper() == 'FFFFFF')
                          or (color.type == 'theme' and color.theme == 0)
                          or (color.type == 'indexed' and color.indexed in (1, 9))):
                font = copy(cell.font)
                font.color = '172B40'
                cell.font = font
        for group in sheet.conditional_formatting:
            for rule in group.rules:
                if rule.dxf:
                    rule.dxf.fill = None
    book.save(output)


def vor_download(path):
    """Serve a plain copy for old sessions without invalidating saved checksums."""
    from .typical_fill import GENERATED_FILENAME, CUSTOMER_FILENAME, OUTPUT_FILENAME
    if Path(path).name not in (GENERATED_FILENAME, CUSTOMER_FILENAME, OUTPUT_FILENAME,
                               'Сравнение_ВОР_и_перечня.xlsx'):
        return path
    with ZipFile(path) as archive:
        if not re.search(rb'fillId="[1-9]', archive.read('xl/styles.xml')):
            return path
    book = load_workbook(path)
    try:
        for sheet in book:
            if sheet.title.startswith('Пояснения') and str(sheet['A2'].value).startswith('Жёлтая подсветка — '):
                sheet['A2'] = sheet['A2'].value.replace('Жёлтая подсветка — требуется', 'Требуется', 1)
            if sheet.title == 'Расчёт лестниц' and isinstance(sheet['A3'].value, str):
                sheet['A3'] = sheet['A3'].value.removesuffix(' Жёлтые ячейки требуют проверки.')
        output = BytesIO()
        save_vor(book, output)
        output.seek(0)
        return output
    finally:
        book.close()
