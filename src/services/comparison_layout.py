"""Comparison sheets based on the saved VOR, with quantities shown first."""
from copy import copy
from pathlib import Path
import re

from openpyxl import load_workbook
from openpyxl.formula.translate import Translator
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.dimensions import ColumnDimension


def copy_cell_style(source, target):
    # Register components in the destination workbook, including customer styles.
    for field in ('font', 'fill', 'border', 'alignment', 'protection'):
        setattr(target, field, copy(getattr(source, field)))
    target.number_format = source.number_format


def difference_format(percent):
    suffix = '' if percent is None else f' ({percent:+.2f}%)'
    return f'+0.###"{suffix}";-0.###"{suffix}";0"{suffix}"'


def compact_calculation(value, quantity=None, unit=''):
    if not isinstance(value, str) or value.startswith('='):
        return value
    text = re.sub(r'\s+', ' ', re.sub(r'\[[^\]]*\]', '', value)).strip()
    if len(text) <= 220:
        return text
    total = '' if quantity is None else f' Итого: {quantity:g} {unit}'.rstrip()
    return text[:180].rstrip() + '…' + total


def compact_quantity_comment(cell, row, side, source_file, details, detail_rows):
    """Keep the popup brief and retain its full audit text on a separate sheet."""
    from openpyxl.comments import Comment

    technical = ''
    if side == 'generated':
        from .quantity_comments import annotate, quantity_note
        note = quantity_note({'code': (row.get('generatedRates') or {}).get('code'),
                              'title': row.get('generatedWork') or row.get('work'),
                              'volume_sources': [row.get('generatedVolumeSource'), row.get('modelReason'),
                                                 row.get('generatedCalculation'), cell.comment.text if cell.comment else '']})
        references = re.findall(r'ТСН(?:[-– ]2001\.3-\d+)?(?:,\s*техническая часть)?[,]?\s*пп?\.\s*\d+(?:\.\d+)*(?:\s*[-–,]\s*\d+(?:\.\d+)*)*', note)
        if references:
            technical = 'Техническая часть: ' + '; '.join(dict.fromkeys(references)) + '.'
            annotate(cell, technical)

    key = (id(row), side)
    if key not in detail_rows:
        from openpyxl.styles import Alignment, Font, PatternFill
        hierarchy = tuple(row.get(field) or '' for field in ('part', 'section', 'subsection', 'elementGroup'))
        previous = detail_rows.get('hierarchy', ())
        for depth, label in enumerate(hierarchy):
            if not label or hierarchy[:depth + 1] == previous[:depth + 1]:
                continue
            details.append([label])
            number = details.max_row
            details.merge_cells(start_row=number, end_row=number, start_column=1, end_column=7)
            heading = details.cell(number, 1)
            heading.data_type = 's'
            heading.fill = PatternFill('solid', fgColor=('244A73', 'D8E5F2', 'E8F0F7', 'F1F5F9')[depth])
            heading.font = Font(bold=True, color='FFFFFF' if depth == 0 else '244A73', size=11)
            heading.alignment = Alignment(indent=depth, wrap_text=True, vertical='center')
            details.row_dimensions[number].height = max(28, 15 * ((len(label) + 109) // 110))
        detail_rows['hierarchy'] = hierarchy
        details.append([
            'Сформированная ВОР' if side == 'generated' else 'ВОР заказчика',
            row.get('elementGroup'), row.get(side + 'Work'), source_file,
            row.get(side + 'SourceRow'), row.get(side + 'Calculation'),
            cell.comment.text if cell.comment else '',
        ])
        detail_rows[key] = details.max_row
        # Excel limits cell text to 32767 characters; the comment retains all of it.
        details.cell(details.max_row, 7).comment = copy(cell.comment)
        for item in details[details.max_row]:
            if isinstance(item.value, str):
                item.data_type = 's'
    quantity = row.get(side + 'Quantity')
    lines = ['Итог: ' + (f"{quantity:g} {row.get('unit') or ''}".strip() if quantity is not None else 'не определён')]
    if row.get(side + 'SourceRow') is not None:
        lines.append(f"Источник: {Path(source_file).name}, строка {row[side + 'SourceRow']}.")
    elif row.get(side + 'SourceRows'):
        lines.append(f"Источник: {Path(source_file).name}; объединено строк: {len(row[side + 'SourceRows'])}.")
    reason = row.get(side + 'VolumeSource') or (row.get('modelReason') if side == 'generated' else '') or ''
    if reason:
        lines.append('Данные: ' + reason)
    mixes = list(dict.fromkeys(re.findall(r'объём бетонирования[^;\n]*×[^;\n]*', reason)))
    calculation = re.sub(r'\s+', ' ', re.sub(r'\[[^\]]*\]', '', row.get(side + 'Calculation') or '')).strip()
    if len(mixes) == 1:
        lines.append('Расход смеси: ' + mixes[0])
    elif mixes:
        factors = dict.fromkeys(re.findall(r'×\s*([\d.,]+)', '; '.join(mixes)))
        lines.append('Расход смеси: сумма исходных строк с коэффициентами ' + ', '.join(factors) + '.')
    elif calculation and len(calculation) <= 100:
        lines.append('Расчёт: ' + calculation)
    elif calculation:
        lines.append('Расчёт: сумма по группе.' if '+' in calculation else 'Расчёт: по исходным величинам группы.')
    count = re.search(r'В расчёте (\d+) элементов IFC', cell.comment.text if cell.comment else '')
    if count:
        lines.append(f'Учтено элементов IFC: {count[1]}.')
    status = row.get('quantityComparisonStatus') or row.get('status')
    incomplete = 'ifc_quantity_incomplete' if side == 'generated' else 'project_quantity_incomplete'
    if status == incomplete or 'неполны' in reason.lower():
        lines.append('Важно: известна только часть объёма; сравнивать как полный нельзя.')
    elif 'оценка' in reason.lower() or 'не подтверждены проектными данными' in reason.lower():
        lines.append('Важно: оценочный объём; требуется проверка исходных данных.')
    elif 'противореч' in reason.lower():
        lines.append('Важно: противоречие в исходных данных; требуется проверка.')
    if quantity is None:
        lines.append('Нет объёма или сопоставленной позиции.')
    if technical:
        lines.append(technical)
    lines.append(f"Подробности: лист «Расчёты», строка {detail_rows[key]}.")
    cell.comment = Comment('\n'.join(lines), 'Расчёт объёма')
    cell.comment.width, cell.comment.height = 420, 230 if technical else 180


def reorder_comparison_sheet(sheet, order):
    """Move cells and their styles together, retaining section headings."""
    merged = list(sheet.merged_cells.ranges)
    for area in merged:
        sheet.unmerge_cells(str(area))
    dimensions = {index: copy(sheet.column_dimensions.get(get_column_letter(index))) for index in order}
    for cells in list(sheet.iter_rows(max_col=len(order))):
        source = [copy(cell) for cell in cells]
        heading = source[0].value is not None and all(cell.value is None for cell in source[1:])
        for column, original in enumerate(order, 1):
            cell = sheet.cell(cells[0].row, column)
            old = source[original - 1]
            cell.value = old.value
            cell._style = copy(old._style)
            cell.comment = copy(old.comment)
            cell.hyperlink = copy(old.hyperlink)
        if heading:
            for cell in sheet[cells[0].row]:
                cell.value = None
            sheet.cell(cells[0].row, 1).value = source[0].value
            sheet.cell(cells[0].row, 1)._style = copy(source[0]._style)
    sheet.column_dimensions.clear()
    for column, original in enumerate(order, 1):
        letter = get_column_letter(column)
        dimension = dimensions[original] or ColumnDimension(sheet, index=letter,
                                                           width=sheet.sheet_format.defaultColWidth or 13)
        dimension.index = letter
        dimension.min = dimension.max = column
        sheet.column_dimensions[letter] = dimension
    for area in merged:
        if area.min_row == 1 or area.max_col > area.min_col:
            sheet.merge_cells(start_row=area.min_row, end_row=area.max_row, start_column=1, end_column=len(order))
        else:
            column = order.index(area.min_col) + 1
            sheet.merge_cells(start_row=area.min_row, end_row=area.max_row, start_column=column, end_column=column)


def _heading_level(value):
    value = value.lower()
    if value.startswith(('подраздел ', 'подраздел.')):
        return 2
    if value.startswith(('раздел ', 'раздел.')):
        return 1
    if value.startswith(('подземная часть', 'надземная часть', 'автостоянка', 'часть здания:')):
        return 0
    return 3


def typical_views(typical):
    """Build the discrepancy and full VOR sheets using source cell styles."""
    from openpyxl.worksheet.hyperlink import Hyperlink
    sources = typical.get('sourceFiles') or []
    if len(sources) < 2:
        raise ValueError('Для оформления сравнения нужны исходные файлы типового ВОР')
    book = load_workbook(Path(sources[0]))
    customer = load_workbook(Path(sources[1]))
    sheet = book['ВОР АР'] if 'ВОР АР' in book.sheetnames else book['ВОР КР_ЖС']
    for other in list(book):
        if other != sheet:
            book.remove(other)
    sheet.title = 'По типовому ВОР'
    rows = typical['rows']
    include_ai = 'aiReasonVersion' in typical or any(row.get('aiReason') for row in rows)
    by_source = {row['generatedSourceRow']: row for row in rows if row.get('generatedSourceRow') is not None}
    # Each record retains the source cell objects until both views are written.
    records = []
    ancestors = {}
    for number in range(1, sheet.max_row + 1):
        cells = [copy(sheet.cell(number, column)) for column in range(1, 7)]
        value = str(cells[0].value or '')
        if number > 3 and value and not cells[1].value:
            level = _heading_level(value)
            ancestors = {key: index for key, index in ancestors.items() if key < level}
            ancestors[level] = len(records)
        records.append(dict(cells=cells, dimension=copy(sheet.row_dimensions[number]), source=number,
                            comparison=by_source.get(number), ancestors=list(ancestors.values())))
    # Keep unmatched resources beside their owning operation. A different
    # concrete grade is a real discrepancy, not a reason to move it to the tail.
    display_order = list(range(len(records)))
    generated_indices = {record['source']: i for i, record in enumerate(records)}
    generated_rows = [(i, row) for i, row in enumerate(rows) if row.get('generatedSourceRow') is not None]
    insertions = {}
    contexts = {}
    customer_sheet = customer['ВОР АР'] if 'ВОР АР' in customer.sheetnames else customer['ВОР КР_ЖС']
    customer_headings = {}
    active_headings = {}
    for number in range(4, customer_sheet.max_row + 1):
        value = str(customer_sheet.cell(number, 1).value or '')
        if value and not customer_sheet.cell(number, 2).value:
            level = _heading_level(value)
            active_headings = {key: index for key, index in active_headings.items() if key < level}
            active_headings[level] = number
        customer_headings[number] = list(active_headings.values())
    def context_of(row):
        return tuple(row.get(key) or '' for key in ('part', 'section', 'subsection', 'elementGroup'))

    for position, row in enumerate(rows):
        if row.get('generatedSourceRow') is not None or row.get('customerSourceRow') is None or row.get('isSeparator'):
            continue
        if customer_sheet.row_dimensions[row['customerSourceRow']].hidden:
            row['sourceOnly'] = True
            continue
        context = context_of(row)
        exact = [(i, candidate) for i, candidate in generated_rows if context_of(candidate) == context]
        prefix = 4
        candidates = exact
        while not candidates and prefix:
            prefix -= 1
            candidates = [(i, candidate) for i, candidate in generated_rows if context_of(candidate)[:prefix] == context[:prefix]]
        previous = [(i, candidate) for i, candidate in candidates if i < position]
        anchor_row = (previous[-1] if previous else candidates[0]) if candidates else None
        after = bool(previous) or prefix < 4
        if prefix < 4 and candidates:
            anchor_row = candidates[-1]
        anchor = generated_indices[anchor_row[1]['generatedSourceRow']] if anchor_row else len(display_order)-1
        insertion_key = (anchor, after)
        additions = insertions.setdefault(insertion_key, [])
        context_key = (context, insertion_key)
        if context_key not in contexts:
            ancestors = {_heading_level(str(records[index]['cells'][0].value or '')):index
                         for index in records[anchor]['ancestors']
                         if _heading_level(str(records[index]['cells'][0].value or '')) < prefix}
            for heading in customer_headings[row['customerSourceRow']]:
                level = _heading_level(str(customer_sheet.cell(heading, 1).value or ''))
                if level < prefix:
                    continue
                cells = [copy(customer_sheet.cell(heading, col)) for col in range(1, 7)]
                ancestors[level] = len(records)
                additions.append(len(records))
                records.append(dict(cells=cells, dimension=copy(customer_sheet.row_dimensions[heading]),
                                    source=None, comparison=None, ancestors=list(ancestors.values())))
            contexts[context_key] = dict(ancestors)
        ancestors = contexts[context_key]
        cells = [copy(customer_sheet.cell(row['customerSourceRow'], col)) for col in range(1, 7)]
        cells[3].value = None
        cells[4].value = None
        cells[5].value = None
        additions.append(len(records))
        records.append(dict(cells=cells, dimension=copy(customer_sheet.row_dimensions[row['customerSourceRow']]),
                            source=None, comparison=row, ancestors=list(ancestors.values())))
    display_order = [index for original in display_order
                     for index in [*insertions.get((original, False), []), original, *insertions.get((original, True), [])]]
    # A many-to-one match is displayed on an existing work row. The source
    # sheets retain the individual quantities; no additional total works or
    # headings belong in the typical VOR form.
    hidden = set()
    for row in rows:
        if not row.get('isAggregate'):
            continue
        anchor = generated_indices[row['generatedSourceRows'][0]]
        record = records[anchor]
        record['comparison'] = row
        record['cells'][3].value = row.get('generatedQuantity')
        record['cells'][4].value = row.get('generatedCalculation')
        record['cells'][5].value = row.get('modelReason')
        # The displayed quantity covers the customer scope, rather than just
        # the first IFC thickness contributing to it. Reuse its existing header.
        heading = next((i for i in reversed(record['ancestors'])
                        if _heading_level(str(records[i]['cells'][0].value or '')) == 3), None)
        if heading is not None:
            records[heading]['cells'][0].value = row.get('comparisonObject') or row.get('customerElementGroup') or records[heading]['cells'][0].value
        generated_members = set(row['generatedSourceRows'])
        customer_members = set(row['customerSourceRows'])
        for index in display_order:
            member = records[index].get('comparison') or {}
            if index != anchor and member.get('coveredByAggregate') and (
                    member.get('generatedSourceRow') in generated_members
                    or member.get('customerSourceRow') in customer_members):
                hidden.add(index)
    display_order = [index for index in display_order if index not in hidden]
    merges = list(sheet.merged_cells.ranges)
    different = set(range(min(3, len(records))))
    populated = set(different)
    for index, record in enumerate(records):
        if index in hidden:
            continue
        row = record['comparison']
        has_quantity = row and (row.get('generatedQuantity') is not None or row.get('customerQuantity') is not None)
        if has_quantity:
            populated.add(index)
            populated.update(record['ancestors'])
        # The first view shows observed deviations in paired positions only.
        # Missing positions/data and equal quantities remain in the full view.
        paired = row and bool(row.get('generatedWork') and row.get('customerWork'))
        delta = row.get('difference') if row else None
        deviation = (delta is not None and abs(delta) >= 1e-6) or (
            row and (row.get('parameterComparison') or {}).get('status') == 'mismatch')
        if paired and deviation:
            different.add(index)
            different.update(record['ancestors'])
    full = book.copy_worksheet(sheet)
    full.title = 'Типовой ВОР — все строки'
    full.views = copy(sheet.views)
    full.print_title_rows = sheet.print_title_rows
    full.print_title_cols = sheet.print_title_cols
    if sheet.print_area:
        full.print_area = str(sheet.print_area)
    details = book.create_sheet('Расчёты')
    details.append(['Сторона', 'Группа', 'Работа', 'Файл', 'Строка источника', 'Полный расчёт', 'Полное примечание'])
    detail_rows = {}
    # Build audit entries in full VOR order before the discrepancy-only view.
    for target, indices in ((full, [i for i in display_order if i in populated]),
                            (sheet, [i for i in display_order if i in different])):
        for merged in list(target.merged_cells.ranges):
            target.unmerge_cells(str(merged))
        target.delete_rows(1, target.max_row)
        target.row_dimensions.clear()
        row_map = {}
        for number, index in enumerate(indices, 1):
            record = records[index]
            if record['source'] is not None:
                row_map[record['source']] = number
            dimension = copy(record['dimension']); dimension.index = number
            target.row_dimensions[number] = dimension
            for column, source in enumerate(record['cells'], 1):
                cell = target.cell(number, column)
                cell.value = Translator(source.value, origin=source.coordinate).translate_formula(cell.coordinate) if source.data_type == 'f' else source.value
                copy_cell_style(source, cell)
                if source.comment:
                    cell.comment = copy(source.comment)
                if source.hyperlink:
                    cell.hyperlink = copy(source.hyperlink)
            row = record['comparison']
            for column, field in ((7, 'customerQuantity'), (8, 'difference')):
                cell = target.cell(number, column)
                copy_cell_style(record['cells'][3], cell)
                cell.value = row.get(field) if row else None
                if field == 'difference' and cell.value is not None:
                    cell.value = -cell.value
                if number == 2:
                    cell.value = 'Объём заказчика' if column == 7 else 'Расхождение'
                    alignment = copy(cell.alignment)
                    alignment.wrap_text = True
                    cell.alignment = alignment
            if row:
                project = row.get('customerQuantity')
                delta = target.cell(number, 8).value
                percent = delta / abs(project) * 100 if project and isinstance(delta, (int, float)) else None
                target.cell(number, 8).number_format = difference_format(percent)
                calculation = target.cell(number, 5)
                calculation.value = compact_calculation(calculation.value, row.get('generatedQuantity'), row.get('unit', ''))
                alignment = copy(calculation.alignment); alignment.wrap_text = True
                calculation.alignment = alignment
        for merged in merges:
            mapped = [row_map.get(row) for row in range(merged.min_row, merged.max_row + 1)]
            if all(value is not None for value in mapped) and mapped[-1] - mapped[0] == len(mapped) - 1:
                target.merge_cells(start_row=mapped[0], end_row=mapped[-1], start_column=merged.min_col, end_column=merged.max_col)
                if merged.min_col == merged.max_col == 4 and merged.min_row == 2:
                    for column in (7, 8):
                        target.merge_cells(start_row=mapped[0], end_row=mapped[-1], start_column=column, end_column=column)
        for number, column in ((7, 'G'), (8, 'H')):
            volume_dimension = target.column_dimensions.get('D')
            target.column_dimensions[column] = copy(volume_dimension) if volume_dimension else ColumnDimension(
                target, index=column, width=target.sheet_format.defaultColWidth or 13)
            target.column_dimensions[column].index = column
            target.column_dimensions[column].min = number
            target.column_dimensions[column].max = number
        target.freeze_panes = None
        target.auto_filter.ref = None
        reorder_comparison_sheet(target, (1, 2, 3, 4, 7, 8, 5, 6))
        for column, title in enumerate(('№ п/п', 'Наименование работы', 'Ед. изм.', 'Объём сформированной ВОР', 'Объём ВОР заказчика',
                                        'Расхождение', 'Расчёт объёма', 'Обоснование объёма работ'), 1):
            target.cell(2, column).value = title
            alignment = copy(target.cell(2, column).alignment); alignment.wrap_text = True
            target.cell(2, column).alignment = alignment
        for column, field, title in ((9, 'generatedVolumeSource', 'Источник объёма сформированного ВОР'),
                                     (10, 'customerVolumeSource', 'Источник объёма ВОР заказчика')):
            copy_cell_style(target.cell(2, 8), target.cell(2, column))
            target.cell(2, column).value = title
            target.column_dimensions[get_column_letter(column)].width = 65
            for number, index in enumerate(indices, 1):
                row = records[index]['comparison']
                if not row:
                    continue
                cell = target.cell(number, column)
                copy_cell_style(target.cell(number, 8), cell)
                cell.value = row.get(field) or (row.get('modelReason') if column == 9 and row.get('generatedSourceRow') is not None else '')
                cell.data_type = 's'
                alignment = copy(cell.alignment); alignment.wrap_text = True; alignment.vertical = 'top'
                cell.alignment = alignment
        from .quantity_comments import annotate
        for number, index in enumerate(indices, 1):
            row = records[index]['comparison']
            if not row:
                continue
            annotate(target.cell(number, 4), row.get('generatedCalculation'),
                     row.get('generatedVolumeSource'), row.get('modelReason'),
                     'Объём не определён или работа отсутствует в сформированном ВОР.' if row.get('generatedQuantity') is None else None,
                     warning=row.get('generatedQuantity') is None or row.get('quantityComparisonStatus') in ('ifc_quantity_incomplete', 'quantity_estimate'))
            annotate(target.cell(number, 5), row.get('customerCalculation'), row.get('customerVolumeSource'),
                     'Объём заказчика не определён или позиция отсутствует.' if row.get('customerQuantity') is None else None,
                     warning=row.get('customerQuantity') is None)
            for column, side, source in ((4, 'generated', sources[0]), (5, 'customer', sources[1])):
                compact_quantity_comment(target.cell(number, column), row, side, source, details, detail_rows)
                cell = target.cell(number, column)
                if cell.value is not None:
                    cell.hyperlink = Hyperlink(ref=cell.coordinate,
                                              location=f"'Расчёты'!F{detail_rows[(id(row), side)]}",
                                              tooltip='Перейти к полному расчёту объёма')
            side = 'generated' if row.get('generatedWork') else 'customer'
            work = target.cell(number, 2)
            work.hyperlink = Hyperlink(ref=work.coordinate,
                                      location=f"'Расчёты'!F{detail_rows[(id(row), side)]}",
                                      tooltip='Перейти к расчёту работы')
            annotate(target.cell(number, 6), row.get('comments'), row.get('modelReason'))
        # Keep the existing reader layout until the customer's new form arrives.
        for column in ('G', 'H', 'I', 'J'):
            target.column_dimensions[column].hidden = True
        from .estimate_parameter_comparison import explanation
        parameter_columns = (
            (11, 'Параметр от ВОР к ТСН', lambda r: '\n'.join(dict.fromkeys(filter(None, (
                r.get('generatedEstimateParameters'), r.get('customerEstimateParameters')))))),
            (12, 'Значения параметров сформированного ВОР', lambda r: r.get('generatedEstimateParameterValues')),
            (13, 'Значения параметров ВОР заказчика', lambda r: r.get('customerEstimateParameterValues')),
            (14, 'Сравнение сметных параметров', lambda r: explanation(r.get('parameterComparison') or {'status':'not_applicable'})),
        )
        for column, title, value in parameter_columns:
            copy_cell_style(target.cell(2, 8), target.cell(2, column))
            target.cell(2, column, title)
            target.column_dimensions[get_column_letter(column)].width = 45
            for number, index in enumerate(indices, 1):
                row = records[index]['comparison']
                if row:
                    cell = target.cell(number, column)
                    copy_cell_style(target.cell(number, 8), cell)
                    cell.value = value(row) or None
                    cell.data_type = 's'
                    cell.alignment = copy(target.cell(number, 9).alignment)
        from .vor_generation.rates import HEADERS as RATE_HEADERS
        for column, field, title in zip(range(16, 21), ('code', 'title', 'unit', 'quantity', 'source'), RATE_HEADERS):
            copy_cell_style(target.cell(2, 8), target.cell(2, column))
            target.cell(2, column, title)
            target.column_dimensions[get_column_letter(column)].width = 65 if field == 'title' else 28
            for number, index in enumerate(indices, 1):
                row = records[index]['comparison']
                if row:
                    cell = target.cell(number, column)
                    copy_cell_style(target.cell(number, 8), cell)
                    cell.value = (row.get('generatedRates') or {}).get(field)
                    if isinstance(cell.value, str): cell.data_type = 's'
                    cell.alignment = copy(target.cell(number, 9).alignment)
                    if field == 'quantity': cell.number_format = '0.00000###'
        if include_ai:
            from .comparison_ai_reason import reason_text
            target.cell(2, 15).value = 'Обоснование ИИ'
            copy_cell_style(target.cell(2, 8), target.cell(2, 15))
            target.column_dimensions['O'].width = 85
            for number, index in enumerate(indices, 1):
                row = records[index]['comparison']
                if not row:
                    continue
                cell = target.cell(number, 15)
                copy_cell_style(target.cell(number, 8), cell)
                cell.value = reason_text(row)
                cell.data_type = 's'
                alignment = copy(cell.alignment); alignment.wrap_text = True; alignment.vertical = 'top'
                cell.alignment = alignment
                if cell.value:
                    target.row_dimensions[number].height = max(target.row_dimensions[number].height or 30,
                                                              min(300, 18 * (len(cell.value) // 65 + 2)))
        for merged in list(target.merged_cells.ranges):
            if merged.min_col == 1 and merged.max_col == 8 and merged.min_row == merged.max_row:
                target.unmerge_cells(str(merged))
                target.merge_cells(start_row=merged.min_row, end_row=merged.max_row, start_column=1, end_column=15 if include_ai else 14)
        for number, index in enumerate(indices,1):
            record = records[index]
            if number > 3 and record['cells'][0].value and not record['comparison'] and not any(target.cell(number,c).value for c in range(2,15 if include_ai else 14)):
                target.merge_cells(start_row=number,end_row=number,start_column=1,end_column=15 if include_ai else 14)
                alignment = copy(target.cell(number,1).alignment); alignment.wrap_text=True; alignment.horizontal='left'
                target.cell(number,1).alignment=alignment
        target.column_dimensions['G'].width = 60
        for column in ('D', 'E', 'F'):
            target.column_dimensions[column].width = 24
        if target.print_area:
            target.print_area = f'A1:T{target.max_row}'
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    details.sheet_view.showGridLines = False
    details.row_dimensions[1].height = 34
    for cell in details[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='244A73')
        cell.alignment = Alignment(wrap_text=True, vertical='center')
    for column, width in zip('ABCDEFG', (24, 40, 50, 30, 18, 80, 80)):
        details.column_dimensions[column].width = width
    heading_rows = {area.min_row for area in details.merged_cells.ranges}
    for cells in details:
        if cells[0].row in heading_rows:
            continue
        if cells[0].row > 1:
            details.row_dimensions[cells[0].row].height = 72
        for cell in cells:
            if not cell.alignment.wrap_text:
                cell.alignment = Alignment(wrap_text=True, vertical='top')
                cell.fill = PatternFill('solid', fgColor='F6F8FB' if cell.row % 2 == 0 else 'FFFFFF')
                cell.border = Border(bottom=Side(style='hair', color='D8E5F2'))
    details.print_title_rows = '1:1'
    details.page_setup.orientation = 'landscape'
    customer.close()
    book.active = 0
    return book
