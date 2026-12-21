"""Reconcile source measurements with the actual rendered customer workbook."""
from collections import defaultdict
import re

from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


def control_rows(raw, rows, rebar):
    from types import SimpleNamespace
    from .customer_vor import _pick, _SKIP_SECTION_WORDS
    from .quantity import prepare_measures, source_quantity

    inputs = [r for r in rows if r.category != 'rebar'] + rebar
    yield from inputs
    seen = {s for r in inputs for s in getattr(r.volume, 'sources', ())}
    for row in prepare_measures(raw):
        value = _pick(row)
        if not value or row.get('has_diameters'):
            continue
        volume = source_quantity(value, row)
        if volume.sources[0] in seen:
            continue
        outside = any(w in (row.get('section') or '').lower() for w in _SKIP_SECTION_WORDS)
        yield SimpleNamespace(volume=volume, unit=row.get('unit'),
                              excluded='Вне типовой ВОР' if outside else 'Проверить разбор')


def write_control(book, sheet, inputs, output, first):
    # A work and its material can share a measure, two works cannot.
    assigned = defaultdict(lambda: ([], []))
    for number, item in enumerate(output, first):
        if item.hidden or item.volume is None:
            continue
        label = str(sheet.cell(number, 1).value or '')
        resource = bool(re.fullmatch(r'\d+[.,]\d+', label))
        for source in getattr(item.volume, 'sources', ()):
            assigned[source][resource].append(number)

    control = book.create_sheet('Контроль распределения')
    control.append(['Источник проектной ВОР', 'Объём', 'Ед.', 'Строки работ',
                    'Строки ресурсов', 'Проверка', 'Комментарий'])
    for row in inputs:
        if not row.volume:
            continue
        for source in getattr(row.volume, 'sources', ()):
            works, resources = assigned[source]
            warning = getattr(row, 'discrepancy', '')
            if getattr(row, 'control_total', None) is not None:
                status = 'Контрольный итог' if abs(row.control_total - row.volume) < .005 else 'Проверить итог'
                warning = f'По детализации {row.control_total:g}. Родительский итог повторно не учитывается.'
            elif len(works) > 1 or len(resources) > 1:
                status = 'Проверить повтор'
            elif not works and not resources:
                status = getattr(row, 'excluded', 'Не распределено')
            elif warning:
                status = 'Проверить итог'
            elif getattr(row, 'external_scope', ''):
                status = 'Отдельная группа'
            else:
                status = 'Учтено'
            control.append([source, float(row.volume), getattr(row, 'unit', 'т'),
                            ', '.join(map(str, works)), ', '.join(map(str, resources)),
                            status, warning])
            control.cell(control.max_row, 1).data_type = 's'
            if status.startswith('Проверить') or status == 'Не распределено':
                control.cell(control.max_row, 6).fill = PatternFill('solid', fgColor='FFE1AC')
    for col, width in enumerate((90, 15, 10, 20, 20, 24, 58), 1):
        control.column_dimensions[get_column_letter(col)].width = width
    for cell in control[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='25496B')
    for line in control.iter_rows(min_row=2):
        line[0].alignment = line[-1].alignment = Alignment(wrap_text=True)
    control.freeze_panes = 'B2'
    control.auto_filter.ref = control.dimensions
