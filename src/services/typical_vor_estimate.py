"""Подготовка групп расценок типовой ВОР к подбору."""
from copy import deepcopy
from functools import lru_cache
import re

from . import perechen_kb


def filter_geometry(groups, *, thickness_mm=None, building_height_m=None, perimeter_mm=None):
    """Оставить подходящие варианты; группы с недостатком данных сохранить для проверки."""
    result = []
    for group in groups:
        item = deepcopy(group)
        candidates, missing = [], set()
        for rate in item['расценки']:
            title = rate['наименование'] = ' '.join(rate['наименование'].split())
            thickness = perechen_kb._parse_range(title, 'толщин')
            height = perechen_kb._parse_range(title, 'высоте здания')
            perimeter = perechen_kb._parse_range(title, 'периметр')
            required = ((thickness, thickness_mm, 'толщина конструкции'),
                        (height, building_height_m, 'высота здания'),
                        (perimeter, perimeter_mm, 'периметр сечения'))
            if any(bounds and value is not None and not perechen_kb._in_range(bounds, value)
                   for bounds, value, _ in required):
                continue
            absent = [name for bounds, value, name in required if bounds and value is None]
            if absent:
                missing.update(absent)
                continue
            candidates.append(rate)
        if thickness_mm is not None:
            bounds_by_title = {}
            for rate in candidates:
                bounds = perechen_kb._parse_range(rate['наименование'], 'толщин')
                if bounds and bounds[1] is not None:
                    key = re.sub(r'толщин\w*\s*(?:(?:от|свыше|более)\s*\d+(?:[.,]\d+)?\s*)?до\s*\d+(?:[.,]\d+)?\s*(?:мм|см)',
                                 'толщина', rate['наименование'].lower())
                    bounds_by_title[key] = min(bounds_by_title.get(key, float('inf')), bounds[1])
            def narrow(rate):
                title = rate['наименование'].lower()
                bounds = perechen_kb._parse_range(title, 'толщин')
                key = re.sub(r'толщин\w*\s*(?:(?:от|свыше|более)\s*\d+(?:[.,]\d+)?\s*)?до\s*\d+(?:[.,]\d+)?\s*(?:мм|см)', 'толщина', title)
                return not bounds or bounds[1] is None or bounds[1] == bounds_by_title.get(key)
            candidates = [rate for rate in candidates if narrow(rate)]
        item['расценки'] = candidates
        if missing:
            item['не хватает данных'] = sorted(missing)
        result.append(item)
    return result


def estimate_period_index(stream, additions=None):
    """Read an unambiguous construction index from the second Excel sheet."""
    from .tsn_period import document_period
    from openpyxl import load_workbook
    book = load_workbook(stream, read_only=True, data_only=True)
    try:
        if len(book.worksheets) < 2:
            return None
        text = ' '.join(str(value) for row in book.worksheets[1].iter_rows(max_row=20, values_only=True)
                        for value in row if isinstance(value, str))
        indexes, extra = document_period(text)
        if additions is not None:
            additions.update(extra)
        return indexes.pop() if len(indexes) == 1 else None
    finally:
        book.close()


def _pile_volume(row):
    import math
    name = row.get('наименование', '')
    mark = re.match(r'^\s*([сc]\d+[\d.\-]*)', name, re.I)
    note = re.search(r'v\s*бетона\s+сваи\s+([сc]\d+[\d.\-]*)\s*=\s*(\d+(?:[.,]\d+)?)', row.get('примечание', ''), re.I)
    if not mark or not note or mark[1].lower().replace('с', 'c') != note[1].lower().replace('с', 'c'):
        return None
    value = float(note[2].replace(',', '.'))
    return value if math.isfinite(value) and value > 0 else None



def _note_quantity(note, name, unit):
    """Use only explicitly identified, unambiguous quantities in notes."""
    from .vor_parser import number
    from .works_comparison.units import unit_and_factor
    text = str(note or '').strip().replace('\xa0', ' ')
    if not text:
        return None
    numeric = r'(\d+(?:[.,]\d+)?)'
    matches = []
    patterns = [rf'(?:уточн[её]нн\w*\s*(?:об[ъь]ем|количеств\w*|площад\w*)|(?:об[ъь]ем|количеств\w*|площад\w*)\s*(?:по\s+проекции|уточн[её]нн\w*))\s*[:=—-]?\s*{numeric}',
                rf'{numeric}\s*(?:м[²2³3]|шт\.?|т)?\s*\(\s*(?:опалубк\w*\s+)?по\s+проекции\s*\)']
    for pattern in patterns:
        matches.extend(re.findall(pattern, text, re.I))
    if 'опалуб' in name.lower() and unit_and_factor(unit)[0] == unit_and_factor('м2')[0] and re.fullmatch(numeric, text):
        matches.append(text)
    values = {number(value) for value in matches}
    values.discard(None)
    if len(values) != 1:
        return None
    explicit_units = re.findall(r'(?<=\d)\s*(м[²2³3]|шт\.?|т)(?![а-яa-z])', text, re.I)
    if explicit_units:
        expected, factor = unit_and_factor(unit)
        if any(unit_and_factor(value)[0] != expected for value in explicit_units) or factor is None:
            return None
    return values.pop()


def _split_foundation_quantities(rows):
    import math
    result = {}
    for i in range(len(rows) - 3):
        first, material1, second, material2 = [tuple(row) + (None,) * 10 for row in rows[i:i + 4]]
        if (all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (first[3], first[4], second[3]))
                and second[4] is None and math.isclose(first[3] + second[3], first[4])
                and re.search(r'общая цифра на плиту', str(first[7] or ''), re.I)
                and all('бетонирован' in str(row[1] or '').lower() for row in (first, second))
                and all(re.match(r'^бетон\s+[вb]\s*\d', str(row[1] or ''), re.I) and row[4] is None for row in (material1, material2))):
            result[i + 1], result[i + 3] = first[3], second[3]
    return result


def read_vor(path):
    """Прочитать позиции ВОР и сохранить контекст заголовков и источник объёма."""
    from pathlib import Path
    from . import vor_parser
    from .vor_generation import mapping

    path = Path(path)
    if path.suffix.lower() == '.pdf':
        from .doc_pdf_parser import extract_vor_rows
        raw = extract_vor_rows(path)
        rows = [{'номер': r['pos'], 'наименование': r['name'], 'единица': r['unit'],
                 'объём': r['volume_now'] if r['volume_now'] is not None else r['volume_was'],
                 'часть': r.get('part') or '', 'раздел': r['section'] or '',
                 'подраздел': r.get('subsection') or '', 'блок': r['construction'] or r['block'] or '',
                 'источник': {'страница': r['page'], 'колонка': 'было' if r['volume_now'] is None and r['volume_was'] is not None else 'стало/объём'}} for r in raw]
        for row, source in zip(rows, raw):
            row['примечание'] = ' '.join(source.get('notes') or [])
            values = {_note_quantity(note, row['наименование'], row['единица']) for note in source.get('notes', [])}
            values.discard(None)
            if len(values) == 1:
                row['объём'] = values.pop()
                row['источник']['колонка'] = 'уточнение: примечание PDF'
    elif path.suffix.lower() == '.xlsx':
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=False, data_only=True)
        from .workbook_notes import read_notes
        linked_notes = {}
        for (title, address), (text, _) in read_notes(book).items():
            if title in book:
                linked_notes.setdefault((title, book[title][address].row), []).append((text, f'пояснение к {address}'))
        rows = []
        try:
            for sheet in [book['ВОР КР_ЖС'] if 'ВОР КР_ЖС' in book.sheetnames else book.worksheets[0]]:
                schema = None
                part = section = subsection = block = ''
                block_quantity = None
                source_rows = list(sheet.iter_rows(values_only=True))
                split_quantities = _split_foundation_quantities(source_rows)
                for index, values in enumerate(source_rows, 1):
                    cells = [vor_parser.clean(v) for v in values]
                    names = [i for i, c in enumerate(cells) if 'наименован' in vor_parser.heading(c)]
                    units = [i for i, c in enumerate(cells) if vor_parser.heading(c) in ('едизм', 'единицаизмерения', 'единицыизмерения')]
                    if names and units:
                        schema = {'name': names[0], 'unit': units[0], 'header': index,
                                  'quantities': [(i, c, vor_parser.quantity_kind(c)) for i, c in enumerate(cells) if vor_parser.quantity_kind(c)],
                                  'was': next((i for i, c in enumerate(cells) if vor_parser.heading(c) == 'было'), None),
                                  'notes': [i for i, c in enumerate(cells) if any(w in vor_parser.heading(c) for w in ('примечан', 'комментар', 'дополнительнаяинформация'))]}
                        continue
                    if not schema:
                        continue
                    cells += [''] * (max(schema['name'], schema['unit']) + 1 - len(cells))
                    lower = [(i, c, vor_parser.quantity_kind(c)) for i, c in enumerate(cells) if vor_parser.quantity_kind(c)]
                    if lower and index <= schema['header'] + 2 and not vor_parser.unit(cells[schema['unit']]):
                        schema['quantities'] = lower
                        schema['was'] = next((i for i, c in enumerate(cells) if vor_parser.heading(c) == 'было'), schema['was'])
                        continue
                    unit = vor_parser.unit(cells[schema['unit']])
                    name = cells[schema['name']]
                    inherited_quantity = (split_quantities.get(index - 1) if not unit and name
                                          and re.match(r'^бетон\s+[вb]\s*\d', name, re.I) else None)
                    inherited_preparation = False
                    if (inherited_quantity is None and not unit and name and rows
                            and re.match(r'^бетон\s+[вb]\s*\d', name, re.I)
                            and re.fullmatch(r'\d+\.\d+', cells[0])
                            and rows[-1]['номер'] == cells[0].split('.')[0]
                            and rows[-1]['источник'].get('строка') == index - 1
                            and re.search(r'бетонн\w*\s+подготов', rows[-1]['наименование'], re.I)
                            and rows[-1]['единица'].lower() in ('м3', 'м³')
                            and rows[-1]['объём'] is not None):
                        inherited_quantity = rows[-1]['объём']
                        inherited_preparation = True
                    if inherited_quantity is not None:
                        unit = 'м3'
                    if unit and name:
                        if mapping.parse_thickness(name):
                            block = name
                            block_quantity = None
                        if not schema['quantities']:
                            raise vor_parser.VorParseError(f'На листе «{sheet.title}» не найден столбец объёма')
                        col, label, _ = vor_parser.choose_quantity(schema['quantities'])
                        quantity = vor_parser.number(values[col] if col < len(values) else None)
                        if index in split_quantities:
                            quantity, label = split_quantities[index], 'уточнённый объём из колонки D'
                        elif inherited_quantity is not None:
                            quantity, label = inherited_quantity, ('объём бетонной подготовки' if inherited_preparation else 'объём родительской позиции из колонки D')
                        if quantity is None and schema['was'] is not None and schema['was'] < len(values):
                            quantity = vor_parser.number(values[schema['was']])
                            if quantity is not None:
                                label = 'было (стало не указано)'
                        note_cells = [(values[i], f'колонка {i + 1}') for i in schema['notes'] if i < len(values)]
                        note_cells += [(cell.comment.text, f'комментарий к {cell.coordinate}') for cell in sheet[index] if cell.comment]
                        note_cells += linked_notes.get((sheet.title, index), [])
                        candidates = [(value, source) for note, source in note_cells
                                      if (value := _note_quantity(note, name, unit)) is not None]
                        distinct = {value for value, _ in candidates}
                        if len(distinct) == 1:
                            quantity, label = candidates[0][0], 'уточнение: ' + candidates[0][1]
                        rows.append({'номер': cells[0], 'наименование': name, 'единица': unit, 'объём': quantity,
                                     'часть': part, 'раздел': section, 'подраздел': subsection, 'блок': block,
                                     'объём блока': block_quantity,
                                     'примечание': ' '.join(dict.fromkeys(str(note) for note, _ in note_cells if note is not None)) or (cells[7] if len(cells) > 7 else ''),
                                     'источник': {'лист': sheet.title, 'строка': index, 'колонка': label}})
                    elif not name and cells and cells[0] and (not any(cells[1:]) or cells[schema['unit']].lower() == 'мм' or mapping.parse_thickness(cells[0])):
                        title = cells[0]
                        if cells[schema['unit']].lower() == 'мм' and schema['quantities']:
                            col, _, _ = vor_parser.choose_quantity(schema['quantities'])
                            dimension = vor_parser.number(values[col] if col < len(values) else None)
                            if dimension is not None and not mapping.parse_thickness(title):
                                title += f' толщиной {dimension:g} мм'
                        block_quantity = None
                        if unit and mapping.parse_thickness(title) and schema['quantities']:
                            col, _, _ = vor_parser.choose_quantity(schema['quantities'])
                            block_quantity = vor_parser.number(values[col] if col < len(values) else None)
                        if title.lower().startswith('подраздел '):
                            subsection, block = title, ''
                        elif title.lower().startswith('раздел '):
                            section, subsection, block = title, '', ''
                        elif mapping.detect_part(title):
                            part, section, subsection, block = title, '', '', ''
                        elif not vor_parser.number(title):
                            block = title
        finally:
            book.close()
    else:
        raise ValueError('Поддерживаются только файлы PDF и XLSX')
    raft_sections = {(row['часть'], row['раздел'], row['подраздел']) for row in rows
                     if re.search(r'плит\w*-ростверк', row.get('примечание', ''), re.I)}
    for row in rows:
        row['плита-ростверк'] = (row['часть'], row['раздел'], row['подраздел']) in raft_sections
    if not rows:
        raise vor_parser.VorParseError('Не найдены позиции ВОР с единицами измерения')
    return rows



@lru_cache(maxsize=32)
def _concrete_resources_from_catalog(grade):
    """Use resources listed in the project's TSN open-resource catalogue."""
    from openpyxl import load_workbook
    from src.core.config import load_config
    from .vor_generation.mapping import parse_concrete_grade
    book = load_workbook(load_config().KOEFS_PATH, read_only=True, data_only=True)
    try:
        rows = book.active.iter_rows(values_only=True)
        header = next(rows)
        code = header.index('Шифр\nресурса')
        name = header.index('Наименование открытой группы ресурсов/\nресурса в составе открытой группы')
        unit = header.index('Ед. изм.')
        result = {}
        for row in rows:
            if len(row) <= max(code, name, unit):
                continue
            pressmark, title, measure = row[code], row[name], row[unit]
            if (isinstance(pressmark, str) and pressmark.startswith('1.') and title and measure
                    and parse_concrete_grade(str(title)) == grade and re.search(r'смес[ьи]\s+бетон', str(title), re.I)):
                result.setdefault(pressmark, {'шифр': pressmark, 'наименование': str(title), 'единица': str(measure)})
        return tuple(result.values())
    finally:
        book.close()



def _screed_thickness(row):
    from .vor_generation.thickness import millimetres
    text = ' '.join(str(row.get(key) or '') for key in ('наименование', 'примечание'))
    values = {millimetres(value, unit) for value, unit in re.findall(
        r'толщин\w*\s*[-–—:=]?\s*(\d+(?:[.,]\d+)?)\s*(мм|см|м)(?![а-яa-z0-9])', text, re.I)}
    values.discard(None)
    return values.pop() if len(values) == 1 else None


def _pile_operation(name):
    text = (name or '').lower()
    return next((kind for fragment, kind in (('испытан', 'testing'), ('вырубк', 'pile_cutting'),
                                             ('погруж', 'pile_driving')) if fragment in text), None)


def candidates_for(row, catalog, *, building_height_m=None):
    """Подготовить группы только для распознанной части и конструкции ВОР."""
    from .vor_generation import mapping
    def kind_for(text):
        value = (text or '').lower()
        if 'сантехкабин' in value:
            return 'precast_sanitary_cabin'
        if re.search(r'инженерн\w*\s+блок', value):
            return 'precast_engineering_block'
        return mapping.detect_kind(text)
    context = ' '.join(row.get(key, '') for key in ('часть', 'раздел', 'подраздел', 'блок', 'наименование'))
    part = mapping.detect_part(context)
    kind = kind_for(row.get('подраздел')) or kind_for(context)
    if 'сборн' in row['наименование'].lower() and 'марш' in row['наименование'].lower():
        kind = 'precast'
    if kind == 'pile':
        from .vor_generation import rates
        operation = rates.category(row['наименование'])
        if (operation == 'preparation' and 'бетон' in row['наименование'].lower()) or (row.get('плита-ростверк') and (operation in ('formwork', 'rebar_bars', 'rebar_frames', 'concrete') or mapping.parse_rebar_spec(row['наименование'])[0] or (re.match(r'^бетон\s+[вb]', row['наименование'], re.I) and mapping.parse_concrete_grade(row['наименование'])))):
            kind = 'foundation_slab'
    if not part or not kind:
        return [], ['Не определены часть здания или тип конструкции']
    matches = [item for item in catalog['подразделы']
               if mapping.detect_part(item['часть']) == part
               and kind_for(item['подраздел']) == kind]
    if not matches:
        return [], ['В каталоге нет подходящего подраздела']
    orientation = next((term for term in ('горизонтальн', 'вертикальн')
                        if term in row.get('подраздел', '').lower()), None)
    if orientation:
        oriented = [item for item in matches if orientation in item['подраздел'].lower()]
        if oriented:
            matches = oriented
    groups = []
    for context_index, item in enumerate(matches):
        for group_id, group in item['группы'].items():
            groups.append({'id': f'{context_index}:{group_id}', 'подраздел': item['подраздел'], **group})
    thickness = next((value for key in ('наименование', 'блок', 'подраздел')
                      if (value := mapping.parse_thickness(row.get(key, ''))) is not None), None)
    section_text = ' '.join(row.get(key, '') for key in ('наименование', 'блок', 'подраздел'))
    section = re.search(r'(?:сечени\w*\s*)?(\d+(?:[.,]\d+)?)\s*[xх×]\s*(\d+(?:[.,]\d+)?)\s*мм', section_text, re.I)
    perimeter = 2 * sum(float(value.replace(',', '.')) for value in section.groups()) if section else None
    filtered = filter_geometry(groups, thickness_mm=thickness, building_height_m=building_height_m, perimeter_mm=perimeter)
    warnings = [f"{g['id']}: не хватает данных — {', '.join(g['не хватает данных'])}"
                for g in filtered if g.get('не хватает данных')]
    return filtered, warnings


def catalog_for_period(catalog, period):
    from .estimate_formulas import period_addition, period_method

    addition = period_addition(period)
    if addition not in (83, 84):
        return catalog
    from .vor_generation.rates import expert_catalog
    extra = expert_catalog()
    if addition == 83:
        for context in extra['подразделы']:
            for group in context['группы'].values():
                group['расценки'] = [rate for rate in group['расценки'] if rate['шифр'] == '3.7-25-6']
            context['группы'] = {key: group for key, group in context['группы'].items() if group['расценки']}
        extra['подразделы'] = [context for context in extra['подразделы'] if context['группы']]
    sections = catalog['подразделы'] + extra['подразделы']
    if addition == 84 and period_method(period) == 223:
        from copy import deepcopy
        from .vor_generation.rates import verified_rates
        current = verified_rates()
        sections = deepcopy(sections)
        for section in sections:
            for group in section['группы'].values():
                if not group['ресурс']:
                    group['расценки'] = [
                        {**rate, 'наименование': current[rate['шифр']]['title'], 'единица': current[rate['шифр']]['unit']}
                        for rate in group['расценки'] if rate['шифр'] in current]
            section['группы'] = {key: group for key, group in section['группы'].items() if group['расценки']}
    return {**catalog, 'подразделы': sections}


def select_groups(row, groups, ask):
    """Выбрать совместимые группы; принимать только предложенные шифры."""
    import hashlib
    import json
    groups = [group for group in groups if group['расценки']]
    available = {group['id']: {r['шифр']: r for r in group['расценки']} for group in groups}
    prompt = ('Для позиции ВОР выбери необходимые независимые группы работ и ресурсов. '
              'В каждой группе выбери не более одной подходящей расценки; неподходящие группы пропусти. '
              'Бетонирование, бетонная смесь и уход за бетоном — разные группы. '
              'Если позиция включает монтаж и демонтаж опалубки, выбери обе совместимые расценки. '
              'Не выдумывай шифры, не выбирай при недостатке данных. '
              'Ответ строго JSON: {"выбор": [{"группа": "id", "шифр": "код"}]}.\n' +
              json.dumps({'позиция': {k: v for k, v in row.items() if k not in ('источник', 'номер')},
                          'группы': groups}, ensure_ascii=False))
    cache_key = 'typical_vor:' + hashlib.sha256((perechen_kb.KB_MODEL + prompt).encode('utf-8')).hexdigest()
    use_cache = ask is perechen_kb._ask_llm
    cached = perechen_kb._load_cache().get(cache_key) if use_cache else None
    error = ''
    for attempt in range(3 if cached else 2):
        if cached and attempt == 0:
            answer = cached
        else:
            retry = attempt - bool(cached)
            answer = ask(prompt if not retry else prompt + '\nПредыдущий ответ отклонён: ' + error +
                         '. Повтори выбор только из указанных групп и шифров, без конфликтующих вариантов.')
        if not isinstance(answer, dict) or not isinstance(answer.get('выбор'), list):
            error = 'некорректный формат ответа'
            continue
        if not answer['выбор']:
            error = 'не выбрано ни одной расценки. Проверь соответствие позиции и единиц ещё раз'
            continue
        selected, seen, codes = [], {}, set()
        for choice in answer['выбор']:
            if not isinstance(choice, dict):
                error = 'некорректный формат группы'
                break
            group, code = choice.get('группа'), choice.get('шифр')
            if (not isinstance(group, str) or not isinstance(code, str) or
                    group not in available or code not in available[group]):
                error = f'нет указанной пары группа/шифр: {str(group)[:80]} / {str(code)[:80]}'
                break
            if group in seen and seen[group] != code:
                error = f'выбраны разные варианты одной группы: {group[:80]}'
                break
            seen[group] = code
            if code in codes:
                continue
            codes.add(code)
            selected.append({'группа': group, **available[group][code]})
        else:
            material_groups = {g['id'] for g in groups if g.get('ресурс')}
            if len(seen.keys() & material_groups) > 1 and (len(material_groups) == len(groups)
                                                          or 'мембран' in row.get('наименование', '').lower()):
                error = 'для одного материала выбрано несколько ресурсов'
                continue
            placing = {g['id'] for g in groups if g.get('тип') == 'concrete' and not g.get('ресурс')}
            variants = {code for key in placing for code in available[key]}
            if len(variants) > 1 and len(seen.keys() & placing) != 1:
                error = 'нужна одна работа бетонирования, уход за бетоном её не заменяет'
                continue
            if use_cache and selected and not (cached and attempt == 0):
                try:
                    perechen_kb._save_cache({cache_key: answer})
                except OSError:
                    import logging
                    logging.getLogger(__name__).warning('Не удалось сохранить кэш подбора типовой ВОР', exc_info=True)
            return selected
    raise ValueError(f'Ответ модели не прошёл проверку после повтора: {error}')



def _bar_rates(candidates, diameter, steel):
    from .vor_generation.mapping import parse_rebar_spec
    # Prefer the specified class. The existing A500 → А-III estimate analogue needs review.
    analog = {'А240': 'I', 'А400': 'III', 'А500': 'III'}.get((steel or '').rstrip('С'))
    matches = []
    for rate in candidates:
        title = rate['наименование']
        if re.search(r'^(каркасы|сетки)|закладн', title, re.I):
            continue
        size = re.search(r'диаметр\s+(?:от\s+)?(\d+)(?:\s+до\s+(\d+))?\s*мм', title, re.I)
        if size and diameter and not int(size[1]) <= diameter <= int(size[2] or size[1]):
            continue
        exact = steel and parse_rebar_spec(title.upper())[1] == steel
        if steel and not exact and not (analog and re.search(rf'\b[АA]-{analog}\b', title, re.I)):
            continue
        matches.append(((bool(exact), bool(size)), rate))
    best = max((key for key, _ in matches), default=None)
    return [rate for key, rate in matches if key == best]


def _mix_rank(text, title):
    """Match specified aggregate, then prefer the nearest non-inferior W and F."""
    for kind in ('гранитн', 'гравийн', 'мелкозернист'):
        if kind in text.lower() and kind not in title.lower():
            return None
    rank = []
    for mark in ('W', 'F', 'П'):
        pattern = rf'\b{mark}\s*(\d+)\b'
        required = re.search(pattern, text, re.I)
        if required:
            actual = re.search(pattern, title, re.I)
            if not actual:
                return None
            delta = int(actual[1]) - int(required[1])
            if delta < 0 or (mark == 'П' and delta):
                return None
            rank.append(delta)
    return tuple(rank)


def _formwork_key(rate):
    title = re.sub(r'(?<!де)монтаж|демонтаж', 'операция', rate['наименование'].lower())
    return re.sub(r'\bперекрыти[яй]\b', 'перекрытия', title), rate['единица']


def build(path, output, *, ask=None, period=None, detail_provider=None, coefficient_provider=None, building_height_m=None, period_index=None, progress=None, location_zone=None, project_conditions=None, addition=None):
    """Разложить ВОР и передать сформированный перечень общему экспорту сметы."""
    import json
    from pathlib import Path
    from openpyxl import Workbook
    from . import estimate_export, works_fetcher
    from .perechen_kb import _ask_llm
    from .vor_generation import rates

    if progress:
        progress(20, 'Разбор ведомости объёмов работ')
    rows = read_vor(path)
    catalog_path = Path(__file__).resolve().parents[2] / 'data' / 'Типовой ВОР КР расценки.json'
    catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
    if building_height_m is None:
        from .vor_generation import mapping
        for row in rows:
            if not row.get('объём') or mapping.detect_part(row.get('часть')) != 'above':
                continue
            operation = rates.category(row['наименование'])
            if operation == 'other' and mapping.detect_kind(row['наименование']) and row['единица'].lower() in ('м3', 'м³'):
                operation = 'concrete'
            group_type = {'concrete': 'concrete', 'formwork': 'formwork',
                          'rebar_bars': 'embedded', 'rebar_frames': 'embedded'}.get(operation)
            if not group_type:
                continue
            groups, _ = candidates_for(row, catalog)
            relevant = [group for group in groups if group['тип'] == group_type and not group['ресурс']]
            if any('высота здания' in group.get('не хватает данных', []) for group in relevant) and not any(group['расценки'] for group in relevant):
                raise ValueError('Укажите подтверждённую высоту здания: без неё нельзя подобрать расценки надземной части. Смета не сформирована.')
    period = period or (works_fetcher.fetch_period_by_index(period_index) if period_index is not None else works_fetcher.fetch_actual_period())
    if not period.get('id') or not period.get('title'):
        raise ValueError('Не удалось определить период цифрового сборника ТСН')
    from .estimate_formulas import period_addition
    if addition is not None and period_addition(period) != addition:
        raise ValueError('Выбранное дополнение не соответствует периоду цифрового сборника ТСН')
    catalog = catalog_for_period(catalog, period)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    (output / 'Параметры_проекта_ВОР.json').write_text(json.dumps({'location_zone': location_zone, **(project_conditions or {})}, ensure_ascii=False), encoding='utf-8')
    ask = ask or _ask_llm
    selected, reviews = [], []
    eligible = sum(row['объём'] is not None and row['объём'] != 0 for row in rows)
    processed = 0
    from .vor_generation import mapping
    parent = None
    bar_end = 0
    context_keys = ('часть', 'раздел', 'подраздел', 'блок')
    orphan_mix = False
    for index, row in enumerate(rows):
        number = row['номер'].replace(',', '.')
        child = bool(re.fullmatch(r'\d+\.\d+', number))
        parent_matches = (child and parent is not None and all(rows[parent][k] == row[k] for k in context_keys)
                          and (orphan_mix or rows[parent]['номер'].replace(',', '.') == number.split('.')[0]))
        orphan_mix = False
        if child and not parent_matches and rates.category(row['наименование']) == 'concrete':
            child = False
        if index < bar_end:
            child = parent_matches = True
        if not child or not parent_matches:
            parent = index
        siblings = []
        if not number and mapping.is_bar_installation(row['наименование']):
            # A work without a number can have its own numbered list of diameters.
            for following in rows[index + 1:]:
                if (any(following[k] != row[k] for k in ('часть', 'раздел', 'подраздел', 'блок'))
                        or following['номер'] != str(len(siblings) + 1)
                        or not mapping.parse_rebar_spec(following['наименование'])[0]
                        or not mapping.is_rebar_text(following['наименование'])
                        or mapping.is_bar_installation(following['наименование'])):
                    break
                siblings.append(following)
            bar_end = index + 1 + len(siblings)
        if not child and number.isdigit():
            for following in rows[index + 1:]:
                n = following['номер'].replace(',', '.')
                if n.isdigit() or any(following[k] != row[k] for k in context_keys):
                    break
                # A misnumbered adjacent mix can still own the full volume of this block.
                if (following is rows[index + 1] and re.fullmatch(r'\d+\.\d+', n)
                        and n.split('.')[0] != number and row['блок'] and row['объём']
                        and row['объём'] == following['объём'] and row['единица'] == following['единица']
                        and re.match(r'^бетон\s+[вb]\s*\d', following['наименование'], re.I)
                        and mapping.detect_kind(row['наименование'])):
                    siblings.append(following)
                    orphan_mix = True
                if re.fullmatch(re.escape(number) + r'\.\d+', n):
                    siblings.append(following)
        if row['объём'] is None or row['объём'] == 0:
            reviews.append((row, [], ['Позиция не включена в смету: объём в ВОР отсутствует или равен нулю']))
            continue
        processed += 1
        if progress:
            progress(25 + int(40 * (processed - 1) / max(eligible, 1)),
                     f'Подбор расценок: позиция {processed} из {eligible} (без объёма или с нулём пропущено: {len(rows) - eligible})')
        groups, warnings = candidates_for(row, catalog, building_height_m=building_height_m)
        screed_adjustments = {rate['шифр']: {'группа': group['id'], **rate}
                              for group in groups for rate in group['расценки'] if rate['шифр'] == '3.11-10-2'}
        grade = mapping.parse_concrete_grade(row['наименование'])
        if orphan_mix:
            warnings.append('Номер смеси не совпадает с номером работы. Смесь учтена отдельно по соседней строке того же блока с тем же объёмом')
        if grade and groups and ('бетон' in row['наименование'].lower()) and not any(
                mapping.parse_concrete_grade(rate['наименование']) == grade
                and _mix_rank(row['наименование'], rate['наименование']) is not None
                for group in groups if group['ресурс'] and group['тип'] == 'concrete' for rate in group['расценки']):
            try:
                available = _concrete_resources_from_catalog(grade)
            except (OSError, ValueError, StopIteration, KeyError) as exc:
                available = ()
                warnings.append('Не удалось проверить открытые группы ресурсов ТСН: ' + str(exc))
            if available:
                groups.append({'id': 'catalog:concrete', 'подраздел': row['подраздел'], 'тип': 'concrete',
                               'таблица': '', 'ресурс': True, 'расценки': list(available)})
        pile_volume = _pile_volume(row) if child and row['единица'].lower() in ('шт', 'шт.') else None
        from .vor_generation import mapping
        operation = rates.category(row['наименование'])
        inferred_concrete = (not child and re.match(r'^бетон\s+[вb]\s*\d', row['наименование'], re.I)
                             and mapping.detect_kind(row.get('блок')) == 'wall'
                             and row.get('объём блока') is not None and row['объём'] == row['объём блока'])
        if inferred_concrete:
            operation = 'concrete'
            warnings.append('Бетонирование определено по блоку стен с совпадающим объёмом; проверьте технологию')
        if not child and operation == 'preparation' and 'бетон' in row['наименование'].lower():
            groups = [group for group in groups if group['тип'] == 'preparation' or (group['ресурс'] and group['тип'] == 'concrete')]
        elif child and re.match(r'^бетон\s+[вb]', row['наименование'], re.I) and mapping.parse_concrete_grade(row['наименование']):
            groups = [group for group in groups if group['ресурс'] and group['тип'] == 'concrete']
        elif not child and (operation == 'concrete' or
                            (operation == 'other' and mapping.detect_kind(row['наименование']) not in (None, 'pile') and row['единица'].lower() in ('м3', 'м³'))):
            operation = 'concrete'
            groups = [group for group in groups if group['тип'] in ('concrete', 'curing')]
        group_ids = {group['id'] for group in groups}
        warnings = [warning for warning in warnings
                    if ': не хватает данных — ' not in warning or warning.split(': не хватает данных — ', 1)[0] in group_ids]
        if row['источник'].get('колонка') in ('уточнённый объём из колонки D', 'объём родительской позиции из колонки D'):
            warnings.append('Общий объём разделён по уточнённым значениям исходной ВОР; требуется проверка')
        if str(row['источник'].get('колонка', '')).startswith('уточнение:'):
            warnings.append('Использован уточнённый объём из примечания или комментария ВОР')
        if row['источник'].get('колонка') == 'объём бетонной подготовки':
            warnings.append('Для смеси использован объём бетонной подготовки; проверьте норму расхода')
        if row.get('плита-ростверк'):
            warnings.append('Учитывается примечание ВОР о плите-ростверке; требуется проверка')
        if row['объём'] is None:
            warnings.append('Объём не найден в выбранной колонке исходной ВОР')
        elif row['источник'].get('колонка') in ('было', 'было (стало не указано)'):
            warnings.append('Использован объём «было»: значение «стало» не указано')
        for group in groups:
            # Pile resources and operations cannot stand in for unrelated work in the same subsection.
            pile_material = bool(pile_volume or (child and 'сва' in row['наименование'].lower()) or (not child and operation == 'pile_driving'))
            group['расценки'] = [rate for rate in group['расценки']
                                 if (not rate['шифр'].startswith('1.5-1-') or pile_material)
                                 and (not rate['шифр'].startswith('3.5-')
                                      or (_pile_operation(rate['наименование']) is not None
                                          and _pile_operation(rate['наименование']) == _pile_operation(row['наименование'])))]
            name = row['наименование'].lower()
            grade = mapping.parse_concrete_grade(row['наименование'])
            if grade and group['ресурс'] and group['тип'] == 'concrete':
                group['расценки'] = [rate for rate in group['расценки'] if mapping.parse_concrete_grade(rate['наименование']) == grade]
            if not child and operation == 'rebar_bars':
                group['расценки'] = [rate for rate in group['расценки'] if group['ресурс'] or
                                     (mapping.is_rebar_text(rate['наименование']) and mapping.rebar_bucket(rate['наименование']) == 'bars')]
            if child and 'сборн' in name and 'марш' in name:
                group['расценки'] = [rate for rate in group['расценки'] if re.search(r'марш\w*\s+лестничн|лестничн\w*\s+марш', rate['наименование'], re.I)]
            elif child and 'песок' in name:
                group['расценки'] = [rate for rate in group['расценки'] if 'песок' in rate['наименование'].lower()]
            elif not child and 'песчан' in name and 'основан' in name:
                group['расценки'] = [rate for rate in group['расценки'] if 'песчан' in rate['наименование'].lower() and 'основан' in rate['наименование'].lower()]
            elif not child and 'установка' in name and 'сборн' in name and 'марш' in name:
                group['расценки'] = [rate for rate in group['расценки'] if re.search(r'установка\s+.*лестничн\w*\s+марш', rate['наименование'], re.I)]
            elif child and 'праймер' in name:
                group['расценки'] = [rate for rate in group['расценки'] if 'праймер' in rate['наименование'].lower()]
            elif 'гидрошпон' in name:
                # A panel-joint operation is not installation of a specified waterstop.
                group['расценки'] = [rate for rate in group['расценки'] if group['ресурс']
                                     and 'шпонк' in rate['наименование'].lower()
                                     and all(value in rate['наименование'] for value in re.findall(r'\d+', name))]
            elif 'холодн' in name and 'шв' in name:
                group['расценки'] = [rate for rate in group['расценки'] if not group['ресурс']
                                     and 'шв' in rate['наименование'].lower()
                                     and 'бетон' in rate['наименование'].lower()]
            elif 'пвп' in name and 'мембран' in name:
                group['расценки'] = [rate for rate in group['расценки']
                                     if 'мембран' in rate['наименование'].lower() and
                                     (('полиэтилен' in rate['наименование'].lower()) if group['ресурс'] else
                                      ('пвп' in rate['наименование'].lower() and
                                       ('вертикальн' in rate['наименование'].lower()) == ('вертикальн' in row['подраздел'].lower())))]
            elif ('пвх' in name or 'тпо' in name) and 'мембран' in name:
                group['расценки'] = [rate for rate in group['расценки'] if 'мембран' in rate['наименование'].lower()
                                     and ('пвх' in rate['наименование'].lower() or 'тпо' in rate['наименование'].lower())]
            elif child and 'рулонн' in name and 'гидроизоляц' in name:
                group['расценки'] = [rate for rate in group['расценки']
                                     if 'рулонн' in rate['наименование'].lower() and 'гидроизоляц' in rate['наименование'].lower()]
            elif not child and 'стяжк' in name:
                group['расценки'] = [rate for rate in group['расценки']
                                     if not group['ресурс'] and re.search(r'устройство\s+стяж', rate['наименование'], re.I)]
            elif not child and 'гидроизоляц' in name and 'рулонн' in name:
                group['расценки'] = [rate for rate in group['расценки'] if group['ресурс'] or
                                     ('гидроизоляц' in rate['наименование'].lower() and 'рулонн' in rate['наименование'].lower()) or
                                     'огрунтов' in rate['наименование'].lower()]
            # A separate material row owns its quantity; do not duplicate it on the work row.
            if child and not group['ресурс'] or siblings and group['ресурс']:
                group['расценки'] = []
            else:
                group['расценки'] = [r for r in group['расценки']
                                     if rates.rate_quantity(1, row['единица'], r['единица']) is not None
                                     or (pile_volume and 'свая железобетонная' in rates.norm(r['наименование'])
                                         and rates.rate_quantity(1, 'м3', r['единица']) is not None)]
        name = row['наименование'].lower()
        precast_flight = 'сборн' in name and 'марш' in name
        if precast_flight and child:
            mark = re.search(r'марка\s+([\w.-]+)', name)
            if mark:
                for g in groups:
                    g['расценки'] = [r for r in g['расценки'] if re.search(
                        rf'\b(?:марка|типа)\s+{re.escape(mark[1])}(?![\w.-])', r['наименование'], re.I)]
                warnings.append('Изделие подобрано по марке. Проверьте исполнение и отделку поверхности')
        elif precast_flight and 'установка' in name:
            spec = name + ' ' + str(row.get('примечание') or '').lower()
            welding = re.search(r'\b(без|со?)\s+сварк', spec)
            mass = re.search(r'(?:масс\w*|вес\w*)\s*(?:марша|изделия)?\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*(кг|т)\b', spec)
            if not welding or not mass:
                groups = []
                warnings.append('Для монтажа сборного марша нужны масса одного изделия и сведения о сварке')
            else:
                tonnes = float(mass[1].replace(',', '.')) / (1000 if mass[2] == 'кг' else 1)
                for g in groups:
                    g['расценки'] = [r for r in g['расценки']
                                     if ('без сварки' in r['наименование'].lower()) == (welding[1] == 'без')
                                     and (bounds := perechen_kb._parse_range(r['наименование'], 'масс'))
                                     and perechen_kb._in_range(bounds, tonnes)]
        if grade:
            mixes = [g for g in groups if g['ресурс'] and g['тип'] == 'concrete']
            ranks = {r['шифр']: rank for g in mixes for r in g['расценки']
                     if (rank := _mix_rank(name, r['наименование'])) is not None}
            best = min(ranks.values(), default=None)
            for g in mixes:
                g['расценки'] = [r for r in g['расценки'] if best is not None and ranks.get(r['шифр']) == best]
            if best and any(best):
                warnings.append('Точного совпадения W/F нет. Выбрана смесь с повышенными характеристиками, проверьте замену и цену')
            if best is not None and not re.search('гранитн|гравийн|мелкозернист', name):
                warnings.append('В позиции не указан заполнитель смеси, проверьте материал и цену')
            if mixes and best is None and not siblings:
                warnings.append('Нет смеси с подтверждёнными характеристиками ВОР, снижение марки запрещено')
        if operation == 'pile_driving':
            length = re.search(r'длин\w*\s+сва\w*\s*[-–:=]?\s*(\d+(?:[.,]\d+)?)\s*м\b', name + ' ' + str(row.get('примечание') or ''), re.I)
            if length:
                metres = float(length[1].replace(',', '.'))
                for g in groups:
                    g['расценки'] = [r for r in g['расценки'] if not
                                     (span := re.search(r'длиной\s+(\d+)\s*[-–]\s*(\d+)\s*м\b', r['наименование'], re.I))
                                     or int(span[1]) <= metres <= int(span[2])]
        stairs = re.search(r'лестничн\w*\s+(марш|площад)', name + ' ' + row['подраздел'], re.I)
        if stairs and not child and operation in ('concrete', 'rebar_bars', 'formwork'):
            for g in groups:
                if g['ресурс'] or g['тип'] == 'curing':
                    continue
                direct = [r for r in g['расценки'] if stairs[1].lower() in r['наименование'].lower()]
                g['расценки'] = direct or ([r for r in g['расценки'] if 'перекрыти' in r['наименование'].lower()]
                                            if stairs[1].lower() == 'площад' and operation != 'concrete' else [])
            if stairs[1].lower() == 'площад' and any('перекрыти' in r['наименование'].lower() for g in groups for r in g['расценки']):
                warnings.append('Для лестничной площадки использован аналог по перекрытиям, проверьте применимость')
        if 'галтель' in name and 'цпс' in name:
            mortar = re.search(r'\b[мm]\s*(\d+)\b', name)
            for g in groups:
                g['расценки'] = [r for r in g['расценки'] if 'раствор цемент' in r['наименование'].lower()
                                 and mortar and re.search(rf'\b[мm]\s*{mortar[1]}\b', r['наименование'], re.I)]
            if not mortar:
                warnings.append('Не указана марка раствора для галтели')
        if 'бентонит' in name:
            for g in groups:
                if g['ресурс']:
                    g['расценки'] = [r for r in g['расценки'] if 'бентонит' in r['наименование'].lower()]
            if not any(g['расценки'] for g in groups):
                warnings.append('Нет бентонитового профиля, резиновый и ПВХ не равноценны')
        thermoliner = not child and operation == 'thermoliner'
        if thermoliner:
            for group in groups:
                group['расценки'] = [rate for rate in group['расценки'] if not group['ресурс']
                                     and 'теплоизоляц' in rate['наименование'].lower()
                                     and re.search(r'пенопласт|пенополистирол', rate['наименование'], re.I)]
        combined_formwork = 'опалуб' in name and 'монтаж' in name and 'демонтаж' in name
        if combined_formwork:
            for group in groups:
                group['расценки'] = [rate for rate in group['расценки']
                                     if re.match(r'^(?:де)?монтаж\b.*опалуб', rate['наименование'], re.I)]
        pairs = []
        if combined_formwork:
            choices = [{'группа': group['id'], **rate} for group in groups for rate in group['расценки']]
            for mount in choices:
                if not re.match(r'^монтаж\b.*опалуб', mount['наименование'], re.I):
                    continue
                opposite = [rate for rate in choices if rate['наименование'].lower().startswith('демонтаж')
                            and _formwork_key(rate) == _formwork_key(mount)]
                pairs.extend((mount, rate) for rate in opposite)
        thermoliner_choices = {rate['шифр']: {'группа': group['id'], **rate}
                                for group in groups for rate in group['расценки']} if thermoliner else {}
        confirmed_insulation = any(re.search(r'пенопласт|пенополистирол', item['наименование'], re.I) for item in siblings)
        bar_work = not child and operation == 'rebar_bars' and siblings
        bar_resource = child and parent_matches and mapping.is_bar_installation(rows[parent]['наименование'])
        if bar_resource:
            diameter, steel = mapping.parse_rebar_spec(row['наименование'].upper())
            for group in groups:
                if group['тип'] != 'rebar':
                    group['расценки'] = []
                    continue
                group['расценки'] = _bar_rates(group['расценки'], diameter, steel)
            if steel and not any(g['расценки'] for g in groups):
                warnings.append(f'Нет совместимой расценки для класса {steel} и указанного диаметра. Проверьте обозначение в ВОР')
        bars = {r['шифр']: {'группа': g['id'], **r} for g in groups for r in g['расценки']
                if (bar_work and mapping.is_bar_installation(r['наименование'])) or
                   (bar_resource and g['тип'] == 'rebar' and g['ресурс'])}
        options = {r['шифр']: {'группа': g['id'], **r} for g in groups for r in g['расценки']}
        concrete = {kind: {r['шифр']: options[r['шифр']] for g in groups
                           if (g.get('тип'), g['ресурс']) == kind for r in g['расценки']}
                    for kind in [('concrete', False), ('concrete', True), ('curing', False)]}
        if len(bars) == 1:
            chosen = list(bars.values())
        elif len(thermoliner_choices) == 1 and confirmed_insulation:
            chosen = list(thermoliner_choices.values())
            warnings.append('Для термовкладышей выбрана единственная расценка теплоизоляции по материалу ВОР; проверьте применимость')
        elif len(pairs) == 1:
            chosen = list(pairs[0])
        elif len(options) == 1 and (pile_volume or precast_flight or operation in ('pile_driving', 'preparation')
                                    or (child and grade and concrete['concrete', True])):
            chosen = list(options.values())
        elif (operation == 'concrete' and not child and concrete['concrete', False]
              and all(len(values) <= 1 for values in concrete.values())):
            chosen = [rate for values in concrete.values() for rate in values.values()]
        elif options:
            try:
                chosen = select_groups(row, groups, ask)
            except (ValueError, RuntimeError) as exc:
                chosen = []
                warnings.append(str(exc) if isinstance(exc, ValueError) else 'Модель не вернула корректный ответ после повтора')
        else:
            chosen = []
        if not child and operation == 'concrete' and len(concrete['concrete', False]) > 1:
            warnings.append('Несколько вариантов бетонирования. Проверьте технологию и геометрию по проекту')
        if bar_resource and steel and '500' in steel and any('А-III' in r['наименование'] for r in chosen):
            warnings.append('Для стали класса А500 выбран аналог А-III из каталога. Требуется проверка класса и цены')
        if not child and operation == 'concrete':
            concrete_works = concrete['concrete', False]
            if len(concrete_works) != 1 and not any(r['шифр'] in concrete_works for r in chosen):
                chosen = [r for r in chosen if r['шифр'] not in concrete['curing', False]]
            if len(concrete_works) == 1 and not any(rate['шифр'] in concrete_works for rate in chosen):
                chosen.append(next(iter(concrete_works.values())))
                warnings.append('Выбрана единственная подходящая работа бетонирования; проверьте технологию производства')
        if not child:
            required_code = None
            if ('гидроизоляц' in name and 'рулонн' in name and
                    any('праймер' in sibling['наименование'].lower() and sibling['объём'] == row['объём']
                        and rates.rate_quantity(1, sibling['единица'], row['единица']) == 1 for sibling in siblings)):
                required_code = '3.8-48-1'
            elif 'пвп' in name and 'мембран' in name:
                required_code = '3.8-47-2' if 'вертикальн' in row['подраздел'].lower() else None
            required = {rate['шифр']: {'группа': group['id'], **rate}
                        for group in groups if not group['ресурс'] for rate in group['расценки']
                        if rate['шифр'] == required_code}
            if required and not any(rate['шифр'] == required_code for rate in chosen):
                chosen.append(required[required_code])
                warnings.append('Добавлена работа по указанной в ВОР технологии; проверьте применимость расценки и состав материалов')
        if 'опалуб' in name and 'монтаж' in name and 'демонтаж' in name:
            def formwork_operation(rate):
                title = rate['наименование'].lower()
                return ('монтаж' if re.search(r'(?<!де)монтаж', title) else '',
                        'демонтаж' if 'демонтаж' in title else '') if 'опалуб' in title else ('', '')
            formwork = [rate for rate in chosen if any(formwork_operation(rate))]
            operations = {op for rate in formwork for op in formwork_operation(rate) if op}
            if len(formwork) == 1 and len(operations) == 1:
                selected_rate = formwork[0]
                key = _formwork_key(selected_rate)
                opposite = [{'группа': group['id'], **rate} for group in groups for rate in group['расценки']
                            if set(formwork_operation(rate)) - {'', *operations}
                            and _formwork_key(rate) == key]
                if len(opposite) == 1:
                    chosen.append(opposite[0])
                    operations.update(op for op in formwork_operation(opposite[0]) if op)
            formwork = [rate for rate in chosen if any(formwork_operation(rate))]
            keys = {_formwork_key(rate) for rate in formwork}
            if operations != {'монтаж', 'демонтаж'} or len(keys) != 1:
                chosen = [rate for rate in chosen if rate not in formwork]
                warnings.append('Не выбрана совместимая пара монтажа и демонтажа опалубки; требуется проверка')
        if not child and 'стяжк' in name and 'цемент' in name and not any(rate['шифр'] == '3.11-10-1' for rate in chosen):
            base = {rate['шифр']: {'группа': group['id'], **rate} for group in groups
                    for rate in group['расценки'] if rate['шифр'] == '3.11-10-1'}
            if len(base) == 1:
                chosen.append(next(iter(base.values())))
        screed_steps = None
        if any(rate['шифр'] == '3.11-10-1' for rate in chosen):
            thickness = _screed_thickness(row)
            if thickness is None:
                warnings.append('Не определена однозначная толщина стяжки; проверьте расценку 20 мм и изменение толщины')
            else:
                screed_steps = (thickness - 20) / 5
                if screed_steps and not screed_steps.is_integer():
                    warnings.append('Толщина стяжки отличается от 20 мм не на целое число шагов по 5 мм; требуется проверка')
                    screed_steps = None
                elif screed_steps and len(screed_adjustments) == 1:
                    chosen.append(next(iter(screed_adjustments.values())))
                    warnings.append(f'Толщина стяжки {thickness:g} мм: расценка 3.11-10-2 учтена с множителем {screed_steps:g} к объёму')
                elif screed_steps:
                    warnings.append('Не найдена расценка изменения толщины стяжки 3.11-10-2')
        if not chosen:
            warnings.append('Подходящие расценки не выбраны; требуется проверка')
        if not child and operation == 'concrete':
            if any(r['шифр'] in concrete['curing', False] for r in chosen):
                warnings.append('Проверьте температурный режим ухода за бетоном и объём работ по сезону')
            picked = {item['группа'] for item in chosen}
            required = [('бетонирование', lambda g: g['тип'] == 'concrete' and not g['ресурс']),
                        ('уход за бетоном', lambda g: g['тип'] == 'curing')]
            if not siblings:
                required.append(('бетонная смесь', lambda g: g['тип'] == 'concrete' and g['ресурс']))
            for label, matches in required:
                if not any(matches(group) and group['id'] in picked for group in groups):
                    warnings.append(f'Не выбрана группа «{label}»; требуется проверка')
        for rate in chosen:
            quantity = rates.rate_quantity(row['объём'], row['единица'], rate['единица'])
            if rate['шифр'] == '3.11-10-2' and quantity is not None and screed_steps is not None:
                quantity *= screed_steps
            if quantity is None and pile_volume and row['объём'] is not None and 'свая железобетонная' in rates.norm(rate['наименование']):
                quantity = rates.rate_quantity(row['объём'] * pile_volume, 'м3', rate['единица'])
                if quantity is not None:
                    warnings.append(f'Объём свай рассчитан по примечанию ВОР: {pile_volume:g} м³ на сваю; требуется проверка')
            if quantity is None:
                warnings.append(f"{rate['шифр']}: объём или единица требуют проверки")
            selected.append({'row': row, 'index': index, 'parent': parent if child else index,
                             'rate': rate, 'quantity': quantity,
                             'screed_steps': screed_steps if rate['шифр'] == '3.11-10-2' else None})
        reviews.append((row, chosen, warnings))
    if not selected:
        details = next((warning for _, _, warnings in reviews for warning in warnings if 'Ответ модели' in warning), '')
        raise ValueError('Не выбрано ни одной расценки. Проверьте разделы, геометрию и ответ модели.' + (' ' + details if details else ''))
    if progress:
        progress(65, 'Получение цен и индексов из цифрового сборника')
    price_rows = [dict(code=e['rate']['шифр'], title=e['row']['наименование'], unit=e['rate']['единица'], work={})
                  for e in selected]
    shop = ((project_conditions or {}).get('sources') or {}).get('rebar_shop')
    resources = works_fetcher.resolve_resources(price_rows, period, rebar_shop=shop)
    for entry, priced in zip(selected, price_rows):
        if priced['code'] != entry['rate']['шифр']:
            actual = dict(entry['rate'], шифр=priced['code'], наименование=priced['title'])
            _, chosen, warnings = reviews[entry['index']]
            chosen[chosen.index(entry['rate'])] = actual
            warnings.append(priced['estimate_note'])
            entry['rate'] = actual
    codes = {entry['rate']['шифр'] for entry in selected}
    tables, units = [], {code: detail['unitOfMeasure'] for code, detail in resources.items()}
    missing = sorted(code for code in codes if code.startswith('1.') and code not in resources)
    for table in sorted({code.rsplit('-', 1)[0] for code in codes if not code.startswith('1.')}):
        works = works_fetcher.fetch_works_for_table(table, period['title'])
        matched = []
        for code in sorted(code for code in codes if code.rsplit('-', 1)[0] == table):
            found = [work for work in works if str(work.get('pressmark') or '').strip() == code and work.get('id')]
            if len(found) == 1:
                matched.append(found[0]); units[code] = found[0].get('unitOfMeasure')
            else:
                missing.append(code)
        tables.append({'code': table, 'works': matched})
    book = Workbook(); sheet = book.active; sheet.title = 'Данные'
    sheet.append(['Шифр ТСН', 'Наименование расценки/ресурса', 'Ед. изм.', 'Объём работ', 'ЗП', 'ЭМ', 'МР', 'Стоимость'])
    review = book.create_sheet('Проверка ВОР')
    review.append(['Источник', 'Позиция', 'Ед. изм.', 'Объём', 'Выбранные расценки', 'Замечания'])
    for row, chosen, warnings in reviews:
        review.append([str(row['источник']), row['наименование'], row['единица'], row['объём'],
                       ', '.join(item['шифр'] for item in chosen), '; '.join(warnings)])
    metadata = []
    for group_id in dict.fromkeys(entry['parent'] for entry in selected):
        entries = [entry for entry in selected if entry['parent'] == group_id]
        root = rows[group_id]
        path_parts = [root[k] for k in ('часть', 'раздел', 'подраздел') if root[k]]
        group_name = root['наименование'] + f' (строка {root["источник"]})'
        heading = group_name + '  Кол-во: 1'
        sheet.append(['', heading])
        works = []
        for entry in entries:
            rate, quantity = entry['rate'], entry['quantity']
            code, unit = rate['шифр'], rate['единица']
            actual = units.get(code)
            if actual and actual != unit:
                factor = rates.rate_quantity(1, unit, actual)
                quantity = quantity * factor if quantity is not None and factor is not None else None
                unit = actual
            sheet.append([code, rate['наименование'], unit, quantity, None, None, None, None])
            works.append({'pressmark': code, 'title': rate['наименование'],
                          'volume_source': f"ВОР: {entry['row']['источник']}; {entry['row']['объём']} {entry['row']['единица']}" + (f"; изменение толщины: множитель {entry['screed_steps']:g}" if entry.get('screed_steps') is not None else ''),
                          'vor_facts': {'наименование': entry['row']['наименование'],
                                        'примечание': entry['row'].get('примечание', '')}})
        metadata.append({'element': group_name, 'count': 1, 'part': root['часть'], 'path': path_parts,
                         'el': {'source_vor_path': path_parts, 'source_vor_order': group_id,
                                'источник_данных': 'типовая ВОР', 'высота_здания_м': building_height_m}, 'rows': works})
    source = output / 'Финальный_перечень_работ.xlsx'
    book.save(source); book.close()
    (output / 'Финальный_перечень_работ.json').write_text(json.dumps({'groups': metadata, 'period_id': period['id'],
              'period': period['title'], 'estimate_source_description': 'Источник: загруженная типовая ВОР', 'typical_vor_estimate': True}, ensure_ascii=False), encoding='utf-8')
    (output / 'Подобранные_работы.json').write_text(json.dumps({'period_id': period['id'], 'period': period['title'],
                                                                'tables': tables, 'resources': resources}, ensure_ascii=False, default=str), encoding='utf-8')
    if progress:
        progress(75, 'Анализ условий и подбор поправочных коэффициентов')
    options = {'progress': lambda i, n, code: progress(75 + int(20 * i / max(n, 1)),
               f'Подбор поправочных коэффициентов: {code} ({i + 1}/{n})')} if progress else {}
    result = estimate_export.build(output, project_name=Path(path).stem, detail_provider=detail_provider,
                                   coefficient_provider=coefficient_provider, **options)
    return {**result, 'unresolved': sum(bool(warnings) for _, _, warnings in reviews), 'missing_codes': missing, 'period': period['title']}
