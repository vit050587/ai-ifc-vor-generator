"""A single object-wide stair quantity sheet, independent of work-row repetition."""
from collections import defaultdict

TITLE = 'Объёмы лестниц'
UNALLOCATED = 'Не разделено на марши и площадки'
CONTROL_TITLE = 'Контроль лестниц'
ELEMENTS_TITLE = 'Расчёт лестниц'


def element_records(index):
    """One auditable contribution per GUID; excluded containers contribute nothing."""
    from .builder import _formwork_area
    seen, rows = set(), []
    for element in index.elements:
        if not (element.kind in ('stair', 'precast') or element.component in ('flight', 'landing')):
            continue
        if element.guid and element.guid in seen:
            continue
        if element.guid:
            seen.add(element.guid)
        volume = element.quantities.get('volume')
        status = 'Нет объёма' if volume is None else 'Учтён'
        note = element.quantity_sources.get('volume', '')
        if element.quantity_sources.get('volume_status') in ('estimated', 'conflicting_data'):
            status = 'Требует проверки'
        formwork = _formwork_area('stair', {}, [element]) if element.construction_method != 'precast' else None
        key = 'gross_projection_area' if element.component == 'landing' else 'projection_area'
        formwork_source = element.quantity_sources.get(key) or element.quantity_sources.get('projection_fallback', '')
        rows.append(dict(guid=element.guid, name=element.name, storey=element.storey, method=element.construction_method,
                         component={'flight': 'Лестничные марши', 'landing': 'Лестничные площадки'}.get(element.component, UNALLOCATED),
                         volume=volume, status=status, note=note,
                         formwork=float(formwork) if formwork is not None else None,
                         formwork_note='; '.join(filter(None, [
                             'Горизонтальная проекция; вертикальные грани и наклонный низ не прибавляются.',
                             formwork_source, getattr(formwork, 'calculation', '')]))))
    for container in getattr(index, 'excluded_stair_containers', ()):
        rows.append(dict(guid=container['guid'], name='Лестница-контейнер', storey='', method='', component='',
                         volume=None, status='Исключён контейнер',
                         note='Собственной геометрии нет; учтены дочерние элементы: ' + ', '.join(container['children'])))
    return rows


def write_elements(book, rows):
    from ..quantity_comments import annotate
    from openpyxl.styles import Alignment, Font, PatternFill
    if ELEMENTS_TITLE in book.sheetnames:
        del book[ELEMENTS_TITLE]
    sheet = book.create_sheet(ELEMENTS_TITLE)
    included = sorted((r for r in rows if r['status'] != 'Исключён контейнер'),
                      key=lambda r: (storey_sort_key(r['storey']), r['component'], r['name'], r['guid'] or ''))
    excluded = [r for r in rows if r['status'] == 'Исключён контейнер']
    precast = [r for r in included if r['method'] == 'precast']
    included = [r for r in included if r['method'] != 'precast']
    known = [r['volume'] for r in included if r['volume'] is not None]
    sheet.append(['Расчёт лестниц: бетонирование и опалубка отдельно от монтажа сборных изделий'])
    sheet.append([f'Для бетонирования: {len(included)} элементов, из них без объёма {len(included) - len(known)}. Сборные изделия: {len(precast)} шт. Исключено контейнеров: {len(excluded)}.'])
    sheet.append(['Сборные изделия приведены ниже отдельным блоком и не входят в итог бетонирования. Источники — в комментариях к величинам. Жёлтые ячейки требуют проверки.'])
    headers = ['Этаж', 'Конструкция', 'Технология', 'Элемент', 'Бетонирование, м³', 'Статус учёта бетонирования',
               'Опалубка, м²', 'Статус учёта опалубки', 'GlobalId']
    sheet.append(headers)
    methods = {'precast': 'Сборная', 'monolithic': 'Монолитная', 'unknown': 'Не указана', 'conflicting': 'Противоречие'}
    def add(row, installation=False):
        status = {'Требует проверки': 'Учтён; объём требует проверки',
                  'Нет объёма': 'Нет объёма; в итог не включён'}.get(row['status'], row['status'])
        if installation:
            status = 'Монтаж; в бетонирование не включён'
        area = row.get('formwork')
        formwork_note = row.get('formwork_note', '')
        if installation:
            area, formwork_status = None, 'Не учитывается: сборное изделие'
        elif row['status'] == 'Исключён контейнер':
            area, formwork_status = None, 'Не учитывается: контейнер'
        elif area is None:
            formwork_status = 'Нет площади; в итог не включена'
        elif 'оценка' in formwork_note.lower():
            formwork_status = 'Учтена; площадь требует проверки'
        else:
            formwork_status = 'Учтена'
        sheet.append([row['storey'] or 'Этаж не указан', row['component'], methods.get(row['method'], row['method']),
                      row['name'], 1 if installation else row['volume'], status, area, formwork_status, row['guid']])
        physical = (f"Справочно: физический объём готового изделия IFC — {row['volume']:g} м³. Это не объём бетонирования на площадке."
                    if installation and row['volume'] is not None else None)
        annotate(sheet.cell(sheet.max_row, 5),
                 '1 готовое изделие IFC = 1 шт. монтажа. Бетонирование и опалубка изделия не требуются.' if installation else None,
                 physical, row['note'], status,
                 warning=not installation and row['status'] not in ('Учтён', 'Исключён контейнер'))
        if installation:
            sheet.cell(sheet.max_row, 5).number_format = '0'
        annotate(sheet.cell(sheet.max_row, 7), formwork_status,
                 formwork_note if not installation and row['status'] != 'Исключён контейнер' else None,
                 warning=formwork_status.startswith(('Нет площади', 'Учтена;')))
    for row in included:
        add(row)
    last = sheet.max_row
    known_formwork = [r['formwork'] for r in included if r.get('formwork') is not None]
    missing_formwork = len(included) - len(known_formwork)
    sheet.append(['Итого (без сборных изделий)', None, None, None, sum(known) if known else None,
                  None, sum(known_formwork) if known_formwork else None,
                  f'Без площади: {missing_formwork} элементов' if missing_formwork else 'Все площади учтены'])
    sheet.merge_cells(start_row=sheet.max_row, start_column=1, end_row=sheet.max_row, end_column=4)
    headings = [1, 4, sheet.max_row]
    installation_start = None
    if precast:
        sheet.append([])
        sheet.append(['Сборные изделия — только монтаж; бетонирование и опалубка не учитываются'])
        headings.append(sheet.max_row)
        sheet.merge_cells(start_row=sheet.max_row, start_column=1, end_row=sheet.max_row, end_column=9)
        sheet.append(headers[:4] + ['Монтаж, шт.'] + headers[5:])
        headings.append(sheet.max_row)
        installation_start = sheet.max_row + 1
        for row in precast:
            add(row, installation=True)
        sheet.append(['Итого монтаж сборных изделий, шт.', None, None, None, len(precast)])
        sheet.merge_cells(start_row=sheet.max_row, start_column=1, end_row=sheet.max_row, end_column=4)
        headings.append(sheet.max_row)
    installation_end = sheet.max_row
    if excluded:
        sheet.append([])
        sheet.append(['Исключённые контейнеры — в итог не входят; дочерние элементы указаны в комментариях'])
        headings.append(sheet.max_row)
        sheet.merge_cells(start_row=sheet.max_row, start_column=1, end_row=sheet.max_row, end_column=9)
        for row in excluded:
            add(row)
    for column, width in (('A', 26), ('B', 33), ('C', 19), ('D', 55), ('E', 18), ('F', 36), ('G', 18), ('H', 38), ('I', 30)):
        sheet.column_dimensions[column].width = width
    for cells in sheet:
        for cell in cells:
            cell.alignment = Alignment(wrap_text=True, vertical='top', indent=1 if cell.column == 6 else 0)
            if cell.column == 5:
                cell.number_format = '0' if installation_start and installation_start <= cell.row <= installation_end else '0.000'
            elif cell.column == 7:
                cell.number_format = '0.000'
        sheet.row_dimensions[cells[0].row].height = 34
    for number in (1, 2, 3):
        sheet.merge_cells(start_row=number, start_column=1, end_row=number, end_column=9)
    for number in headings:
        for cell in sheet[number]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='24476B')
    sheet.auto_filter.ref = f'A4:I{last}'
    return sheet


def records(index):
    groups = defaultdict(list)
    seen = set()
    for element in index.elements:
        if not (element.kind in ('stair', 'precast') or element.component in ('flight', 'landing')):
            continue
        if element.guid and element.guid in seen:
            continue
        if element.guid:
            seen.add(element.guid)
        component = {'flight': 'Лестничные марши', 'landing': 'Лестничные площадки'}.get(element.component, UNALLOCATED)
        groups[(element.storey or 'Этаж не указан', component, element.construction_method)].append(element)
    result = []
    for (storey, component, method), elements in sorted(groups.items()):
        known = [e.quantity('volume') for e in elements if 'volume' in e.quantities]
        from .builder import _formwork_area
        formwork = [_formwork_area('stair', {}, [e]) for e in elements] if method != 'precast' else []
        result.append({'storey': storey, 'component': component, 'method': method,
                       'count': len(elements), 'volume': sum(known) if known else None,
                       'formwork': sum(v for v in formwork if v is not None) if any(v is not None for v in formwork) else None,
                       'missing_formwork': sum(v is None for v in formwork),
                       'missing': len(elements) - len(known), 'part': elements[0].part if hasattr(elements[0], 'part') else ''})
    return result


def write(book, rows):
    from openpyxl.styles import Font, Alignment, PatternFill
    from openpyxl.utils import get_column_letter
    if TITLE in book.sheetnames:
        del book[TITLE]
    sheet = book.create_sheet(TITLE)
    sheet.append(['Объёмы лестниц по всему объекту'])
    sheet.append(['Физический объём элементов IFC, м³. Для сборных это объём готовых изделий, а не бетонирования на площадке. Каждый элемент учтён один раз. Неразделённый остаток не распределяется между маршами и площадками.'])
    sheet.append(['Этаж', 'Конструкция', 'Технология', 'Количество элементов', 'Объём, м³', 'Без объёма в IFC'])
    methods = {'precast': 'Сборная', 'monolithic': 'Монолитная', 'unknown': 'Не указана'}
    for row in sorted(rows, key=lambda r: (storey_sort_key(r['storey']), r['component'], r['method'])):
        sheet.append([row['storey'], row['component'], methods.get(row['method'], row['method']),
                      row['count'], row['volume'], row['missing'], row.get('part', '')])
    last = sheet.max_row
    sheet.append(['ИТОГО по объекту', None, None, sum(r['count'] for r in rows),
                  sum(r['volume'] for r in rows if r['volume'] is not None) if any(r['volume'] is not None for r in rows) else None,
                  sum(r['missing'] for r in rows)])
    sheet.append([])
    sheet.append(['Итого по этажам', 'Объём, м³', 'Без объёма в IFC'])
    for storey in sorted({r['storey'] for r in rows}, key=storey_sort_key):
        selected = [r for r in rows if r['storey'] == storey]
        known = [r['volume'] for r in selected if r['volume'] is not None]
        sheet.append([storey, sum(known) if known else None, sum(r['missing'] for r in selected)])
    sheet.column_dimensions['G'].hidden = True
    sheet.auto_filter.ref = f'A3:F{max(3, last)}'
    for col, width in enumerate((28, 34, 24, 24, 22, 25), 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    for row in sheet:
        for cell in row:
            cell.alignment = Alignment(vertical='top', wrap_text=True)
            if isinstance(cell.value, (int, float)):
                cell.number_format = '0.000' if cell.column == 5 or (cell.column == 2 and cell.row > last) else '0'
    for number in (1, 3, last + 1, last + 3):
        for cell in sheet[number]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='24476B')
    sheet.row_dimensions[2].height = 34
    return sheet


def completeness(rows, rebar=None):
    """Independent operation totals; absent quantities remain absent, never zero.

    Scope includes the building part and technology. Reinforcement keeps its
    source scope: an overall stair quantity is not proportionally allocated.
    """
    from . import mapping
    result = []
    components = ('Лестничные марши', 'Лестничные площадки', UNALLOCATED)
    groups = defaultdict(list)
    for row in rows:
        groups[(row.get('part', ''), row.get('method', 'unknown'))].append(row)
    for (part, method), members in sorted(groups.items()):
        if method == 'precast':
            counts = [_sum_values([r for r in members if r['component'] == c], 'count') for c in components]
            unallocated = counts[2] or 0
            result.append(dict(operation='Монтаж сборных конструкций', unit='шт.', scope=part, method=method,
                               total=sum(r['count'] for r in members), flight=counts[0], landing=counts[1],
                               unallocated=counts[2], missing=0,
                               status='Неполно' if unallocated else 'Разделено',
                               note='Количество готовых изделий IFC. Бетонирование, опалубка и заводская арматура не являются работами на площадке.'
                                    + (' Есть изделия без разделения на марши и площадки.' if unallocated else '')))
            continue
        for operation, unit, value_key, missing_key in (
                ('Бетонирование', 'м³', 'volume', 'missing'),
                ('Опалубка', 'м²', 'formwork', 'missing_formwork')):
            if operation == 'Опалубка' and method == 'precast':
                continue
            values = [_sum_values([r for r in members if r['component'] == c], value_key) for c in components]
            missing = sum(r.get(missing_key, 0) for r in members)
            unallocated = [r for r in members if r['component'] == UNALLOCATED]
            notes = []
            if unallocated:
                notes.append(f'Не разделены {sum(r.get("count", 0) for r in unallocated)} элементов; общий объём не распределён')
            if missing:
                notes.append(f'Без величины для этой работы: {missing} элементов; итог только по известным данным')
            if method in ('unknown', 'conflicting'):
                notes.append('Технология не подтверждена; применимость монолитных работ требует проверки')
            result.append(dict(operation=operation, unit=unit, scope=part, method=method,
                               total=_sum_values(members, value_key), flight=values[0], landing=values[1],
                               unallocated=values[2], missing=missing,
                               status='Неполно' if notes else 'Разделено', note='; '.join(notes)))
    rebar_groups = defaultdict(list)
    for row in (rebar.rows if rebar is not None else []):
        kind = row.source_kind or mapping.detect_kind(row.section)
        if kind != 'stair':
            continue
        rebar_groups[(row.source_part or '', row.section, kind)].append(row)
    for (part, section, kind), members in sorted(rebar_groups.items()):
        buckets = defaultdict(list)
        for row in members:
            component = row.component or mapping.stair_component(' '.join((row.section, row.group, row.source_context)))
            buckets[component if component in ('flight', 'landing') else 'combined'].append(row.volume)
        values = [sum(buckets[c]) if buckets[c] else None for c in ('flight', 'landing', 'combined')]
        result.append(dict(operation='Армирование', unit='т', scope=' / '.join(filter(None, (part, section))),
                           method='precast' if kind == 'precast' else 'source', total=sum(r.volume for r in members),
                           flight=values[0], landing=values[1], unallocated=values[2], missing=0,
                           status='Неполно' if buckets['combined'] else 'Разделено',
                           note='Общая арматура сохранена без распределения между маршами и площадками' if buckets['combined'] else 'По исходным строкам ВОР заказчика'))
    if any(r.get('method') != 'precast' for r in rows) and not rebar_groups:
        result.append(dict(operation='Армирование', unit='т', scope='Лестницы', method='source',
                           total=None, flight=None, landing=None, unallocated=None, missing=None,
                           status='Нет данных', note='В исходных документах нет подтверждённых строк арматуры лестниц; масса не рассчитывается из объёма бетона'))
    return result


def _sum_values(rows, key):
    known = [r.get(key) for r in rows if r.get(key) is not None]
    return sum(known) if known else None


def write_control(book, rows):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    if CONTROL_TITLE in book.sheetnames:
        del book[CONTROL_TITLE]
    sheet = book.create_sheet(CONTROL_TITLE)
    sheet.append(['Контроль полноты разделения лестниц'])
    sheet.append(['Итого = марши + площадки + известный неразделённый остаток. Пустые величины означают отсутствие данных. Работы и ресурсы повторно не суммируются.'])
    sheet.append(['Работа', 'Область исходных данных', 'Технология', 'Ед. изм.', 'Итого известно',
                  'Марши', 'Площадки', 'Не разделено', 'Элементов без величины', 'Статус', 'Примечание'])
    methods = {'monolithic': 'Монолитная', 'precast': 'Сборная', 'unknown': 'Не подтверждена',
               'conflicting': 'Противоречие', 'source': 'По документу'}
    for row in sorted(rows, key=lambda r: (storey_sort_key(r['scope']), r['operation'], r['method'])):
        scope = {'above': 'Надземная часть', 'underground': 'Подземная часть'}.get(row['scope'], row['scope'])
        sheet.append([row['operation'], scope, methods.get(row['method'], row['method']), row['unit'],
                      row['total'], row['flight'], row['landing'], row['unallocated'], row['missing'], row['status'], row['note']])
    sheet.auto_filter.ref = f'A3:K{max(3, sheet.max_row)}'
    for i, width in enumerate((25, 42, 23, 12, 20, 20, 20, 22, 25, 22, 85), 1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    for cells in sheet:
        for cell in cells:
            cell.alignment = Alignment(vertical='top', wrap_text=True)
            if cell.row == 3:
                cell.font = Font(bold=True, color='FFFFFF')
                cell.fill = PatternFill('solid', fgColor='24476B')
            if cell.row > 3 and cell.column in (5, 6, 7, 8):
                cell.number_format = '0.000'
    sheet.row_dimensions[2].height = 34
    return sheet


def floor_number(text):
    import re
    text = str(text or '').lower().replace('ё', 'е')
    for pattern in (r'(-?\d+)[_\s-]*(?:(?:го|ого|й)[_\s-]*)?этаж', r'этаж\s*[_ -]*(-?\d+)'):
        match = re.search(pattern, text)
        if match:
            return int(match[1])
    return None


def storey_sort_key(text):
    """Sort IFC floor labels numerically; unspecified floors follow known ones."""
    label = str(text or '').lower().replace('ё', 'е')
    number = floor_number(label)
    if number is not None:
        return (1, number, label)
    if label == 'underground' or any(word in label for word in ('подзем', 'подвал')):
        return (0, 0, label)
    if label == 'above' or any(word in label for word in ('надзем', 'кровл', 'чердак')):
        return (2, 0, label)
    return (3, 0, label)


def customer_records(rows):
    """Use source concrete once; never spread a source total over IFC floors."""
    from .stair_grouping import source_band
    grouped = defaultdict(list)
    for row in rows:
        if (row.kind not in ('stair', 'precast') and row.component not in ('flight', 'landing', 'combined')):
            continue
        if row.category != 'concrete' or row.unit_family != 'm3':
            continue
        text = ' '.join((row.section, row.block, row.source_context))
        band, number = source_band(text), floor_number(text)
        if band == 'upper':
            storey = 'Выше 1-го этажа'
        elif number is not None:
            storey = f'{number} этаж'
        elif row.part == 'underground':
            storey = 'Подземные этажи'
        else:
            storey = 'Без разбивки по этажам'
        component = {'flight': 'Лестничные марши', 'landing': 'Лестничные площадки'}.get(row.component, 'Марши и площадки вместе')
        grouped[(storey, component, row.part or '')].append(row)
    return [{'storey': storey, 'component': component, 'part': part,
             'method': '', 'count': 0, 'missing': 0,
             'volume': float(sum(row.volume for row in members))}
            for (storey, component, part), members in sorted(grouped.items())]


def read_records(path):
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        if TITLE not in book.sheetnames:
            return None
        result = []
        for values in book[TITLE].iter_rows(min_row=4, max_col=7, values_only=True):
            if values[0] == 'ИТОГО по объекту':
                break
            storey, component, method, count, volume, missing, part = values
            if storey and component:
                result.append(dict(storey=storey, component=component, method=method or '',
                                   count=count or 0, volume=volume, missing=missing or 0, part=part or ''))
        return result
    finally:
        book.close()


def _sum(rows):
    values = [row['volume'] for row in rows if row['volume'] is not None]
    return sum(values) if values else None


def _in_scope(row, scope, part=''):
    number = floor_number(row['storey'])
    if scope == 'Без разбивки по этажам':
        return not part or row.get('part') == part
    if scope == 'Выше 1-го этажа':
        return number is not None and number > 1
    if scope == 'Подземные этажи':
        return row.get('part') == 'underground' or number is not None and number <= 0
    return number is not None and number == floor_number(scope)


def write_comparison(book, generated, customer):
    from openpyxl.styles import Font, Alignment, PatternFill
    from openpyxl.utils import get_column_letter
    if TITLE in book.sheetnames:
        del book[TITLE]
    sheet = book.create_sheet(TITLE)
    sheet.append(['Сравнение объёмов лестниц'])
    sheet.append(['Физические объёмы элементов в м³; сборные изделия не являются объёмом бетонирования. Разница = ВОР заказчика − сформированная ВОР. Общие объёмы заказчика по нескольким этажам не распределяются по отдельным этажам.'])
    headers = ['Этаж / группа этажей', 'Конструкция', 'Сформированная ВОР, м³', 'ВОР заказчика, м³',
               'Разница, м³', 'Разница, %', 'Примечание']
    sheet.append(headers)
    def add(scope, component, ours, theirs, note=''):
        g, c = _sum(ours), _sum(theirs)
        difference = c - g if c is not None and g is not None else None
        percent = difference / g if difference is not None and g else None
        if any(row.get('missing') for row in ours):
            note = (note + '; ' if note else '') + 'В IFC есть элементы без объёма: сумма по известным данным'
        if any(row.get('component') in (UNALLOCATED, 'Лестничные клетки', 'Марши и площадки вместе') for row in ours + theirs):
            note = (note + '; ' if note else '') + 'Есть объём без разделения на марши и площадки; раздельное сравнение неполно'
        sheet.append([scope, component, g, c, difference, percent, note])
    add('ИТОГО по объекту', 'Все лестницы', generated, customer)
    for component in sorted({row['component'] for row in generated + customer}):
        add('По всему объекту', component, [r for r in generated if r['component'] == component],
            [r for r in customer if r['component'] == component])
    sheet.append([])
    section_row = sheet.max_row + 1
    sheet.append(['Сравнение по этажам и группам этажей ВОР заказчика'])
    scopes = sorted({(r['storey'], r.get('part', '')) for r in customer}, key=lambda r: (storey_sort_key(r[0]), r[1]))
    for scope, part in scopes:
        theirs = [r for r in customer if r['storey'] == scope and r.get('part', '') == part]
        ours = [r for r in generated if _in_scope(r, scope, part)]
        label = scope + (' (подземная часть)' if scope == 'Без разбивки по этажам' and part == 'underground' else
                         ' (надземная часть)' if scope == 'Без разбивки по этажам' and part == 'above' else '')
        add(label, 'Всего', ours, theirs)
        for component in sorted({r['component'] for r in ours + theirs}):
            add(label, component, [r for r in ours if r['component'] == component],
                [r for r in theirs if r['component'] == component])
    sheet.append([])
    detail_row = sheet.max_row + 1
    sheet.append(['Поэтажная детализация'])
    floors = {f'{floor_number(r["storey"])} этаж' if floor_number(r['storey']) is not None else r['storey'] for r in generated}
    for storey in sorted(floors, key=storey_sort_key):
        ours = [r for r in generated if (floor_number(r['storey']) == floor_number(storey)
                 if floor_number(storey) is not None else r['storey'] == storey)]
        theirs = [r for r in customer if floor_number(r['storey']) is not None
                  and r['storey'] != 'Выше 1-го этажа' and floor_number(r['storey']) == floor_number(storey)]
        note = '' if theirs else 'В ВОР заказчика нет отдельного объёма этого этажа; сравнение общего объёма приведено выше'
        add(storey, 'Всего', ours, theirs, note)
    sheet.auto_filter.ref = f'A3:G{sheet.max_row}'
    for column, width in enumerate((34, 34, 25, 25, 22, 20, 75), 1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    for cells in sheet:
        for cell in cells:
            cell.alignment = Alignment(vertical='top', wrap_text=True)
            if cell.column in (3, 4, 5):
                cell.number_format = '0.000'
            if cell.column == 6:
                cell.number_format = '0.00%'
    for number in (1, 3, 4, section_row, detail_row):
        for cell in sheet[number]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='24476B')
    sheet.row_dimensions[2].height = 48
    sheet.row_dimensions[3].height = 32
    sheet.page_setup.orientation = 'landscape'
    sheet.page_setup.fitToWidth = 1
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    return sheet
