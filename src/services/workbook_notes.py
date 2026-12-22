"""Keep cell explanations on a linked worksheet rather than floating notes."""
from copy import copy
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.hyperlink import Hyperlink

SHEET = 'Пояснения'
HEADERS = ('Лист', 'Ячейка', 'Элемент', 'Поясняемые параметры', 'Часть', 'Пояснение', 'Исходная ссылка')
PREVIOUS_HEADERS = ('Лист', 'Ячейка', 'Часть', 'Пояснение', 'Элемент', 'Поясняемые параметры', 'Исходная ссылка')
OLD_HEADERS = ('Лист', 'Ячейка', 'Часть', 'Пояснение', 'Автор', 'Исходная ссылка')


def is_notes_sheet(sheet):
    if not sheet.title.startswith(SHEET):
        return False
    header = tuple(next(sheet.iter_rows(max_row=1, values_only=True), ()))
    return header[:len(HEADERS)] in (HEADERS, PREVIOUS_HEADERS) or header[:len(OLD_HEADERS)] == OLD_HEADERS


def _location(sheet, cell):
    return "'" + sheet.replace("'", "''") + "'!" + cell


def _chunks(text):
    start = column = 0
    lines = 1
    for index, character in enumerate(text):
        column += 1
        if character == '\n' or column >= 90:
            lines += 1
            column = 0
        if lines > 14:
            yield text[start:index + 1], 14
            start, lines = index + 1, 1
    if start < len(text) or not text:
        yield text[start:], lines


def _context(sheet, cell, text):
    estimate = str(sheet['C26'].value or '').startswith('Наименование работ')
    if estimate:
        element = ''
        for row in range(cell.row, 27, -1):
            code, name = sheet.cell(row, 2).value, sheet.cell(row, 3).value
            if code and name and isinstance(name, str):
                element = str(name)
                break
        component = str(sheet.cell(cell.row, 3).value or '')
        parameter = {2: 'Шифр работы или ресурса', 5: 'Количество', 6: 'Базисная цена',
                     7: 'Поправочный коэффициент', 8: 'Зимний коэффициент',
                     9: 'Базисная стоимость', 10: 'Индекс или норматив',
                     11: 'Стоимость работ и ресурсов', 12: 'Зимний коэффициент'}.get(cell.column, 'Параметр сметы')
        if component in ('ЗП', 'ЭМ', 'МР', 'в т.ч. ЗПМ'):
            parameter += ' — ' + component
        return element, parameter
    candidates = [sheet.cell(cell.row, col).value for col in (3, 2, 1)]
    element = next((str(value) for value in candidates if isinstance(value, str) and len(value.strip()) > 3), '')
    lowered = text.lower()
    if 'коэффициент' in lowered or 'поправк' in lowered:
        parameter = 'Поправочные коэффициенты'
    elif 'стоимост' in lowered or 'цен' in lowered:
        parameter = 'Стоимость и цены'
    elif 'объём' in lowered or 'объем' in lowered or 'количеств' in lowered:
        parameter = 'Объём и количество'
    else:
        parameter = 'Пояснение к ячейке ' + cell.coordinate
    return element, parameter


def _volume_warning(cell, text):
    if cell.column == 4:
        reason = str(cell.parent.cell(cell.row, 6).value or text)
        if cell.value in (None, ''):
            if 'работа не является типовой' in reason.lower():
                return 'Нетиповая позиция. Объём по исходным данным независимо не рассчитан. Проверьте объём по проекту.'
            return 'Объём не рассчитан. ' + reason
        if 'оценка площади контакта' in reason.lower():
            return 'Площадь опалубки оценочная. Сверьте с проектом условия опирания и примыкания, от которых зависит площадь контакта с бетоном.'
    else:
        reason = text
    return 'Требуется проверка. ' + reason


def move_notes(book, *, volume_warnings=False):
    notes = [(sheet, cell, cell.comment) for sheet in list(book.worksheets)
             for row in sheet.iter_rows() for cell in row if cell.comment]
    if not notes:
        return
    name = SHEET
    suffix = 2
    while name in book.sheetnames:
        name = f'{SHEET} {suffix}'
        suffix += 1
    details = book.create_sheet(name)
    details.append(HEADERS)
    for i, width in enumerate((25, 16, 48, 34, 10, 110, 24), 1):
        details.column_dimensions[chr(64+i)].width = width
    for cell in details[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='244A73')
    from itertools import groupby
    # openpyxl scans every populated cell for max_row/max_column.
    widths = {sheet: sheet.max_column for sheet in book.worksheets}
    last_row = 1
    warnings = {cell for _, cell, _ in notes if volume_warnings and cell.fill.patternType == 'solid'
                and cell.fill.fgColor.type == 'rgb' and cell.fill.fgColor.rgb.endswith('FFF2CC')}
    if warnings:
        details.merge_cells('A2:F2')
        legend = details['A2']
        legend.value = ('Жёлтая подсветка — требуется проверка объёма. Значение может быть оценочным, '
                        'данные — неполными или противоречивыми. Пустая ячейка означает, что объём не определён. '
                        'Причина указана в столбце H «Причина проверки».')
        legend.fill = PatternFill('solid', fgColor='FFF2CC')
        legend.alignment = Alignment(wrap_text=True, vertical='center')
        details.row_dimensions[2].height = 42
        details['H1'] = 'Причина проверки'
        details['H1'].font = copy(details['A1'].font)
        details['H1'].fill = copy(details['A1'].fill)
        details.column_dimensions['H'].width = 65
        last_row = 2
    details.freeze_panes = 'C3' if warnings else 'C2'
    for (sheet, _), group in groupby(notes, key=lambda item: (item[0], item[1].row)):
        group = list(group)
        first = last_row + 1
        destinations = {}
        anchors = [cell for _, cell, _ in group if cell.value is not None and cell.value != '' and cell.data_type != 'f']
        if any(cell.value is None or cell.value == '' or cell.data_type == 'f' for _, cell, _ in group):
            row_number = group[0][1].row
            row_cells = [cell for cell in next(sheet.iter_rows(min_row=row_number, max_row=row_number, max_col=widths[sheet])) if cell.value is not None and cell.value != '' and cell.data_type != 'f']
            if row_cells:
                anchor = next((cell for cell in row_cells if cell.column == 3), row_cells[0])
                if anchor not in anchors:
                    anchors.append(anchor)
        for _, cell, note in group:
            text = note.text or ''
            destinations[cell.coordinate] = last_row + 1
            element, parameter = _context(sheet, cell, text)
            original_link = copy(cell.hyperlink)
            for number, (chunk, lines) in enumerate(_chunks(text), 1):
                last_row += 1
                details.append([sheet.title, cell.coordinate, element, parameter, number, chunk, 'Открыть' if original_link and number == 1 else ''])
                details.row_dimensions[last_row].height = max(30, 17 * lines)
                for column in range(1, len(HEADERS) + 1):
                    item = details.cell(last_row, column)
                    item.alignment = Alignment(vertical='top', wrap_text=True)
                    if isinstance(item.value, str):
                        item.data_type = 's'
                back = details.cell(last_row, 2)
                back.hyperlink = Hyperlink(ref=back.coordinate, location=_location(sheet.title, cell.coordinate), tooltip='Вернуться к ячейке')
                if original_link and number == 1:
                    original_link.ref = details.cell(last_row, 7).coordinate
                    details.cell(last_row, 7).hyperlink = original_link
            if cell in warnings:
                reason_row = destinations[cell.coordinate]
                warning = details.cell(reason_row, 8, _volume_warning(cell, text))
                warning.fill = copy(legend.fill)
                warning.alignment = Alignment(wrap_text=True, vertical='top')
                height = details.row_dimensions[reason_row]
                lines = sum(1 + len(line) // 55 for line in warning.value.splitlines())
                height.height = max(height.height, min(400, 18 * lines))
            cell.comment = None
        for cell in anchors:
            if cell.hyperlink and all(cell is not noted for _, noted, _ in group):
                original_link = copy(cell.hyperlink)
                last_row += 1
                details.append([None, None, None, None, None, None, f'Исходная ссылка: {sheet.title}!{cell.coordinate}'])
                original_link.ref = details.cell(last_row, 7).coordinate
                details.cell(last_row, 7).hyperlink = original_link
            destination = destinations.get(cell.coordinate, first)
            cell.hyperlink = Hyperlink(ref=cell.coordinate, location=_location(name, f'A{destination}'), tooltip='Открыть пояснение')
            font = copy(cell.font)
            font.underline = 'single'
            cell.font = font
    details.auto_filter.ref = details.dimensions


def read_notes(book):
    notes = {}
    for sheet in book.worksheets:
        if not is_notes_sheet(sheet):
            continue
        values = sheet.iter_rows(values_only=True)
        header = tuple(next(values, ()))
        for row in values:
            if len(row) < 5 or not row[0] or not row[1]:
                continue
            key = (str(row[0]), str(row[1]))
            value = notes.setdefault(key, {'parts': [], 'author': row[4] or 'Пояснение' if header[:len(OLD_HEADERS)] == OLD_HEADERS else 'Пояснение'})
            part, text = (row[4], row[5]) if header[:len(HEADERS)] == HEADERS else (row[2], row[3])
            value['parts'].append((int(part or 1), text or ''))
    return {key: (''.join(text for _, text in sorted(value['parts'])), value['author']) for key, value in notes.items()}


def restore_notes(book):
    for (sheet, address), (text, author) in read_notes(book).items():
        if sheet in book.sheetnames:
            book[sheet][address].comment = Comment(text, str(author))
