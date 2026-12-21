"""Compare two estimates independently of VOR quantities and model selection.

Input adapters produce atomic work/resource packages. Matching never uses a
project name, a row offset or the order of neighbouring estimates. Amounts are
read from saved estimates; no price, factor or unknown amount is invented.
"""
import json
import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import load_workbook

from .works_comparison.units import unit_and_factor
from .vor_generation import mapping

FILENAME = 'Сравнение_смет.xlsx'
DATA_FILENAME = 'Сравнение_смет.json'
LABELS = {'matched': 'Совпадает', 'different': 'Различается', 'only_generated': 'Только в нашей ЛСР',
          'only_customer': 'Только в смете заказчика', 'missing_cost': 'Стоимость отсутствует или неполна',
          'price_basis_difference': 'Разный уровень или период цен', 'price_basis_unknown': 'Уровень или период цен не указан',
          'multiple_candidates': 'Несколько позиций с этим шифром'}
LABELS['matched'] = 'Количество и стоимость совпадают по доступным данным'
LABELS['missing_quantity'] = 'Количество отсутствует'


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        text = re.sub(r'[\s\u00a0\u202f]', '', str(value)).replace(',', '.')
        result = Decimal(text)
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def factor_value(value):
    if isinstance(value, dict):
        return {key: factor_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [factor_value(item) for item in value]
    if isinstance(value, str):
        expression = re.sub(r'[()\s]', '', value).strip('*')
        if re.fullmatch(r'[-+]?\d+(?:[.,]\d+)?(?:\*[-+]?\d+(?:[.,]\d+)?)*', expression):
            product = Decimal(1)
            for term in expression.split('*'):
                product *= number(term)
            return product
    return value


def norm(value):
    return re.sub(r'\s+', ' ', str(value or '').lower().replace('ё', 'е')).strip()


def known_sum(values):
    values = [number(value) for value in values]
    return sum(values, Decimal(0)) if values and all(value is not None for value in values) else None


def cost_coverage(positions):
    """Available amounts are a labelled partial sum, never a complete estimate."""
    positions = list(positions)
    amounts = [number(p.get('total')) for p in positions]
    available = [value for value in amounts if value is not None]
    return {'knownTotal': sum(available, Decimal(0)) if available or not positions else None,
            'missing': sum(value is None for value in amounts),
            'partial': sum(bool(p.get('incomplete')) for p in positions)}


def package(record, children=(), *, legacy=False):
    from .estimate_export import _corrections
    import ast
    vor_rows = []
    for source in record.get('volume_sources') or []:
        match = re.search(r'\{[^{}]*\}', str(source))
        if match:
            try:
                location = ast.literal_eval(match.group())
                if isinstance(location, dict) and isinstance(location.get('лист'), str) and isinstance(location.get('строка'), int):
                    vor_rows.append({'sheet': location['лист'], 'row': location['строка']})
            except (ValueError, SyntaxError):
                pass
    def notes(row, key):
        if row.get('decisions'):
            factors, explanations = _corrections(row['decisions'], row)
            stored = number(((row.get('components') or {}).get(key) or {}).get('correction'))
            if stored is not None and stored != factors[key]:
                return [f'В сохранённой смете учтён коэффициент {stored}; по текущей проверке — {factors[key]}. Для исправления необходим пересчёт сметы.']
            return explanations[key]
        component = (row.get('components') or {}).get(key)
        return component.get('notes', []) if isinstance(component, dict) else []
    codes = []
    for key in ('labor', 'machines', 'materials'):
        for note in notes(record, key):
            if 'Не применяется автоматически' in note or 'Коэффициент не применён' in note:
                continue
            match = re.search(r'Сборник:\s*(.+?),\s*пункт\s*(.+?)(?:,\s*стр\.|\.\s*Условие:)', note)
            if match:
                codes.append(f'{match.group(1)} {match.group(2)}')
    def resource(row):
        unit, factor = unit_and_factor(row.get('unit'))
        quantity = number(row.get('quantity_exact', row.get('quantity')))
        return {'code': row.get('code'), 'name': row.get('title'),
                'quantity': quantity * factor if quantity is not None and factor is not None else None,
                'unit': unit, 'source': row.get('source') or {'row': row.get('estimate_row'), 'sourceRow': row.get('source_row')},
                'baseTotal': (row.get('base') or {}).get('total'), 'total': row.get('total'),
                'factors': {'material': {**{key: factor_value(value) for key, value in
                                          ((row.get('calculation') or {}).get('materials') or {}).items()},
                                          **({'correction_note': '\n'.join(notes(row, 'materials'))} if notes(row, 'materials') else {})}}}
    applied_codes = set(codes)
    correction_evidence = []
    for decision in record.get('decisions') or []:
        doc, clause = decision.get('doc'), decision.get('clause')
        condition = decision.get('condition')
        if (decision.get('decision') == 'да' and condition and f'{doc} {clause}' in applied_codes):
            entry = {'doc': doc, 'clause': clause, 'condition': condition,
                     'sourcePage': decision.get('source_page')}
            if entry not in correction_evidence:
                correction_evidence.append(entry)
    quantity = number(record.get('quantity_exact', record.get('quantity')))
    unit, factor = unit_and_factor(record.get('unit'))
    quantity = quantity * factor if quantity is not None and factor is not None else None
    records = [record, *children]
    total = known_sum(row.get('total') for row in records)
    incomplete = any(row.get('incomplete', False) for row in records)
    components = {}
    for key in ('labor', 'machines', 'materials', 'drivers', 'overhead', 'profit', 'driver_charges'):
        amounts = []
        for row in records:
            value = (row.get('components') or {}).get(key)
            if isinstance(value, dict): value = value.get('value')
            if value is None: value = row.get(key)
            amounts.append(value)
        components[key] = known_sum(amounts)
    factors = {}
    for key, settings in (record.get('calculation') or {}).items():
        factors[key] = {field: factor_value(settings.get(field)) for field in ('correction', 'index', 'base_winter', 'current_winter')}
    factors.update(factor_value(record.get('factors') or {}))
    for key in ('labor', 'machines', 'materials'):
        explanation = notes(record, key)
        if explanation and isinstance(factors.get(key), dict):
            factors[key]['correction_note'] = '\n'.join(explanation)
    for key in ('overhead_rate', 'profit_rate'):
        if record.get(key) is not None: factors[key] = record[key]
    detail = record.get('catalog_detail') or {}
    for name, field in (('overhead', 'baseOverhead'), ('profit', 'baseProfit')):
        value = detail.get(field) if legacy else record.get(name + '_rate')
        if value is not None:
            factors[name + '_base_rate'] = value
    if legacy and number(record.get('drivers')) not in (None, Decimal(0)):
        factors.update(driver_charges_rate=160, driver_charges_base_rate=175)
    result = {'code': str(record.get('code') or ''), 'name': str(record.get('title') or record.get('name') or ''),
            'unit': unit, 'quantity': quantity, 'total': total, 'incomplete': incomplete,
            'baseTotal': known_sum((row.get('base') or {}).get('total') for row in records),
            'baseComponents': {**{key: (record.get('base') or {}).get('components', {}).get(key) for key in ('labor', 'machines', 'materials', 'drivers')},
                               **{key: (record.get('base') or {}).get(key) for key in ('overhead', 'profit', 'driver_charges')}},
            'components': components,
            'directComponents': {key: (value.get('value') if isinstance(value, dict) else value)
                                 for key, value in (record.get('components') or {}).items()},
            'factors': factors,
            'scope': ' > '.join([*(record.get('section_path') or []), *([str(record['group'])] if record.get('group') else [])]),
            'source': record.get('source') or {'row': record.get('estimate_row'), 'sourceRow': record.get('source_row')},
            'vorSources': record.get('volume_sources') or [],
            'vorRows': vor_rows,
            'correctionCodes': list(dict.fromkeys(codes)),
            'correctionEvidence': correction_evidence,
            'resources': [resource(row) for row in children]}
    if record.get('merged_sources'):
        result['members'] = [{'scope': item.get('group'), 'name': item.get('title'), 'unit': unit,
                              'quantity': value * factor if (value := number(item.get('quantity_exact'))) is not None and factor is not None else None,
                              'total': None, 'source': {'sheet': 'Исходный перечень работ', 'row': item.get('source_row')}}
                             for item in record['merged_sources']]
        if len({item.get('group') for item in record['merged_sources'] if item.get('group')}) > 1:
            result['scope'] = ' > '.join([*(record.get('section_path') or []), 'Сводная позиция нескольких строк ВОР'])
    return result


def from_data(data, filename=''):
    from .estimate_export import _position_groups, _resource_matches_work
    if not isinstance(data, dict) or not isinstance(data.get('rows'), list) or not all(isinstance(row, dict) for row in data['rows']):
        raise ValueError('Расчётный JSON должен содержать список позиций rows в формате ЛСР сервиса.')
    rows = [dict(row) for row in (data.get('rows') or [])]
    for row in rows:
        if not str(row.get('code', '')).startswith('1.') or row.get('estimate_parent_id') is not None or row.get('group_id') is None:
            continue
        declared_parent = (row.get('work') or {}).get('parent_work')
        parents = [work for work in rows if str(work.get('code', '')).startswith('3.')
                   and work.get('group_id') == row['group_id'] and work.get('estimate_id') is not None
                   and (norm(work.get('title')) == norm(declared_parent) if declared_parent else _resource_matches_work(row, work))]
        if len(parents) == 1:
            row['estimate_parent_id'] = parents[0]['estimate_id']
    if not any('total' in row for row in rows if row.get('code')):
        raise ValueError('В документе нет стоимости позиций сметы. ВОР сравнивается отдельно от ЛСР.')
    from .estimate_formulas import period_method
    legacy = period_method(data.get('period')) == 216
    positions = [package(record, children, legacy=legacy) for record, children in _position_groups(rows) if record.get('code')]
    for position in positions:
        if not isinstance(position['source'], dict):
            raise ValueError('Источник позиции в расчётном JSON должен быть объектом.')
        position['source'].update(file=filename, sheet=data.get('estimate_sheet', 'Смета по перечню'))
    unselected = []
    for row in (data.get('vor_review') or [])[1:]:
        if not isinstance(row, (list, tuple)) or len(row) < 6 or not number(row[3]):
            continue
        if not row[4] or 'Не выбрана группа «бетонирование»' in str(row[5] or '') or (str(row[4]).strip() == '3.6-98-1' and 'высота здания' in str(row[5] or '')):
            unselected.append({'name': str(row[1] or ''), 'source': str(row[0] or ''), 'reason': str(row[5] or '')})
    return {'positions': positions, 'unselected': unselected, 'period': str((data.get('period') or {}).get('title') or ''),
            'priceLevel': 'current', 'file': filename}


def _schema(values):
    result = {}
    for i, value in enumerate(values):
        text = norm(re.sub(r'-\s*\n\s*', '', str(value or '')))
        if text.startswith('исходн') or 'для проверки' in text:
            continue
        compact = re.sub(r'[^а-яa-z0-9]', '', text)
        if 'шифр' in text or compact in ('код', 'кодрасценки', 'обоснование'):
            result.setdefault('code', i)
        elif 'наименован' in text:
            result.setdefault('name', i)
        elif ('ед' in text and 'изм' in text) or compact == 'единица':
            result.setdefault('unit', i)
        elif any(word in compact for word in ('колич', 'колво', 'объем')) and not any(word in text for word in ('стоим', 'расчет', 'цен')):
            result.setdefault('quantity', i)
        elif ('всего' in text or 'стоимость' in text or 'сумма' in text) and 'базис' in text and not any(word in text for word in ('единиц', 'на ед', 'за ед')):
            result.setdefault('baseTotal', i)
        elif ('всего' in text or 'стоимость' in text or 'сумма' in text) and not any(word in text for word in ('базис', 'единиц', 'на ед', 'за ед')):
            if 'текущ' in text or 'total' not in result:
                result['total'] = i
                result['priceLevel'] = 'current' if 'текущ' in text else 'unspecified'
        elif compact in ('зп','эм','мр'):
            result[{'зп':'labor','эм':'machines','мр':'materials'}[compact]]=i
        elif 'коэффициент' in text and 'поправ' in text:
            result['correction'] = i
        elif 'зимн' in text:
            result['winter_current' if 'текущ' in text else 'winter_base' if 'базис' in text else 'winter_shared'] = i
        elif 'индекс' in text:
            result['index'] = i
    return result if all(key in result for key in ('code', 'name', 'unit', 'quantity', 'total')) else None


def _estimate_rows(sheet):
    """Read sparse, excessively formatted worksheets without materializing empty cells."""
    if not sheet.max_column or sheet.max_column <= 256:
        return list(sheet.iter_rows(values_only=True))
    from openpyxl.utils.cell import column_index_from_string
    from openpyxl.worksheet._reader import _cast_number
    from xml.etree.ElementTree import iterparse
    rows, width, previous = [], 0, 0
    with sheet._get_source() as source:
        for _, element in iterparse(source, events=('end',)):
            if not element.tag.endswith('}row'):
                continue
            row_number = int(element.get('r', previous + 1))
            rows.extend([[] for _ in range(max(0, row_number - previous - 1))])
            row = []
            for cell in element:
                if not cell.tag.endswith('}c'):
                    continue
                value_node = next((child for child in cell if child.tag.endswith('}v')), None)
                inline = next((child for child in cell if child.tag.endswith('}is')), None)
                value = value_node.text if value_node is not None else None
                cell_type = cell.get('t', 'n')
                if value is None and inline is not None:
                    value = ''.join(child.text or '' for child in inline.iter() if child.tag.endswith('}t'))
                if value is None:
                    continue
                if cell_type == 's':
                    value = sheet._shared_strings[int(value)]
                elif cell_type == 'b':
                    value = bool(int(value))
                elif cell_type == 'n':
                    value = _cast_number(value)
                match = re.match(r'([A-Z]+)', cell.get('r', ''))
                if not match:
                    continue
                column = column_index_from_string(match.group(1)) - 1
                row.extend([None] * max(0, column + 1 - len(row)))
                row[column] = value
            width = max(width, len(row))
            rows.append(row)
            previous = row_number
            element.clear()
    return [row + [None] * (width - len(row)) for row in rows]


def _sheet_comments(book, sheet):
    import posixpath
    from xml.etree import ElementTree
    path = sheet._worksheet_path
    relationships = posixpath.join(posixpath.dirname(path), '_rels', posixpath.basename(path) + '.rels')
    try:
        root = ElementTree.fromstring(book._archive.read(relationships))
    except KeyError:
        return {}
    comments = {}
    for relation in root:
        if not relation.get('Type', '').endswith('/comments'):
            continue
        target = relation.get('Target', '')
        target = target.lstrip('/') if target.startswith('/') else posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
        for item in ElementTree.fromstring(book._archive.read(target)).iter():
            if item.tag.endswith('}comment'):
                comments[item.get('ref')] = ''.join(child.text or '' for child in item.iter() if child.tag.endswith('}t'))
    return comments


def read_xlsx(path, *, sheet_names=None):
    """Recognize headers and block markers, never fixed sheet/row positions."""
    book = load_workbook(path, read_only=True, data_only=True)
    positions, periods, levels, document_totals, candidate_rows = [], set(), set(), [], set()
    from .workbook_notes import is_notes_sheet, read_notes
    stored_notes = read_notes(book)
    try:
        # A file can contain both a public list and its calculation source.
        # Only sheets with money columns qualify. Hidden duplicate source sheets
        # are read only when no visible estimate sheet exists.
        sheets = [sheet for sheet in book if sheet.sheet_state == 'visible' and (sheet_names is None or sheet.title in sheet_names)
                  and not is_notes_sheet(sheet)]
        for sheet in sheets:
            schema, active, hierarchy, group = None, None, [], ''
            comments = _sheet_comments(book, sheet)
            comments.update({address: text for (title, address), (text, _) in stored_notes.items() if title == sheet.title})
            rows = _estimate_rows(sheet)
            for row_index, values in enumerate(rows, 1):
                if any(isinstance(v, str) and re.fullmatch(r'\d+(?:[.-]\d+){1,}(?:[а-яa-z])?', v.strip().split('\n')[0], re.I) for v in values) and any(isinstance(v, str) and re.search(r'[а-яa-z]{3}', v, re.I) for v in values):
                    candidate_rows.add((sheet.title, row_index))
            block_layout = any(any(norm(value).startswith('всего по позиции') for value in row if isinstance(value, str)) for row in rows)
            for row_index, values in enumerate(rows, 1):
                line = ' '.join(str(value) for value in values if value is not None)
                match = next((found for value in values if isinstance(value, str)
                              if (found := re.search(r'(?:текущий период тсн|период цен|период расчета)\s*:\s*(.+)', value, re.I))), None)
                if match: periods.add(match[1].strip())
                elif 'период сборника' in norm(line):
                    found = re.search(r'строительств\w*\s*(?:№|номер)\s*(\d+)', line, re.I)
                    if found: periods.add(found.group(1) + ' индекс')
                # Section titles may precede table headers or use dotted numbering.
                # Inspect all text cells because a numbering column can come first.
                has_rate = any(re.fullmatch(r'\d+\.\d+-\d+-\d+(?:[.,]\d+)?', str(v or '').strip()) for v in values)
                heading = next((str(v).strip() for v in values if isinstance(v, str) and
                                re.match(r'^(?:(?:под)?раздел[\s.:]|(?:подземная|надземная)\s+часть|локальная смета:|автостоянка\s*$|часть здания:)', v.strip(), re.I)), None)
                if heading and schema is None and any('тыс. руб' in norm(v) for v in values if isinstance(v, str)):
                    continue
                if heading and not has_rate:
                    lower = norm(heading)
                    if lower.startswith('подраздел'):
                        hierarchy = [h for h in hierarchy if not norm(h).startswith('подраздел')] + [heading]
                    elif lower.startswith('раздел'):
                        hierarchy = [h for h in hierarchy if not norm(h).startswith(('раздел', 'подраздел'))] + [heading]
                    else:
                        hierarchy = [heading]
                    group, active = '', None
                    continue
                from .estimate_revisions import schema as revision_schema
                revision = revision_schema(values, rows[row_index]) if row_index < len(rows) else None
                candidate = revision or _schema(values)
                if candidate is None and row_index < len(rows) and any('наименован' in norm(v) for v in values):
                    candidate = _schema([' '.join(str(v or '') for v in pair) for pair in zip(values, rows[row_index])])
                if candidate:
                    schema = candidate
                    levels.add(schema['priceLevel'])
                    continue
                if schema is None:
                    continue
                def cell(key):
                    index = schema.get(key)
                    if index is None and key in ('winter_base', 'winter_current'):
                        index = schema.get('winter_shared')
                    value = values[index] if index is not None and index < len(values) else None
                    if key in ('code', 'name') and (value is None or not str(value).strip()):
                        previous = schema.get(key + '_before')
                        if previous is not None and previous < len(values):
                            return values[previous]
                    return factor_value(value) if key in ('correction', 'index', 'winter_base', 'winter_current') else value
                def correction_note():
                    from openpyxl.utils import get_column_letter
                    return comments.get(f"{get_column_letter(schema['correction'] + 1)}{row_index}") if 'correction' in schema else None
                raw_code = str(cell('code') or '').strip()
                code, name = raw_code.split('\n')[0].strip(), str(cell('name') or '').strip()
                if code and not name and not cell('unit') and number(cell('quantity')) is None:
                    code = ''  # A full-width heading can occupy the code column.
                title = norm(name or next((v for v in values if isinstance(v, str) and v.strip()), ''))
                if title.startswith(('итого по смете', 'всего по смете')):
                    document_totals.append(number(cell('total')))
                if not code:
                    if active is not None and title.startswith(('объем:', 'объем ')):
                        continue
                    if active is not None:
                        component_key = {'зп':'labor', 'эм':'machines', 'мр':'materials', 'в т.ч. зпм':'drivers'}.get(title)
                        if title.startswith('нр и сп'): component_key = 'driver_charges'
                        elif title.startswith('нр '): component_key = 'overhead'
                        if title.startswith('сп '): component_key = 'profit'
                        if component_key:
                            active['components'][component_key] = number(cell('total'))
                            active['baseComponents'][component_key] = number(cell('baseTotal'))
                            if component_key in ('labor', 'machines', 'materials', 'drivers'):
                                active['factors'][component_key] = {'correction': cell('correction'), 'index': cell('index'),
                                                                  'base_winter': cell('winter_base'),
                                                                  'current_winter': cell('winter_current')}
                                if 'winter_shared' in schema and cell('winter_base') is not None:
                                    active['factors'][component_key]['winter_shared'] = True
                                if correction_note():
                                    active['factors'][component_key]['correction_note'] = correction_note()
                                raw = values[schema['correction']] if 'correction' in schema else None
                                if isinstance(raw, str) and raw.strip('()* ').count('*'):
                                    active['factors'][component_key]['correction_expression'] = raw
                                    active['factors'][component_key]['correction_source'] = f'{Path(path).name}, {sheet.title}, строка {row_index}'
                            else:
                                active['factors'][component_key + '_rate'] = cell('index')
                                active['factors'][component_key + '_base_rate'] = cell('quantity')
                        if title.startswith('всего по позиции'):
                            # Native printed position totals include its separate
                            # resources. Do not add those children a second time.
                            active['total'] = number(cell('total'))
                            active['baseTotal'] = number(cell('baseTotal'))
                            if active['total'] is None and schema.get('total') == 10 and len(values) > 9:
                                active['total'], active['baseTotal'] = number(values[9]), number(values[7])
                            active['source']['costRow'] = row_index
                            active['hasFooter'] = True
                            active['incomplete'] = 'известным суммам' in title
                            active = None
                            continue
                    first = next((str(v).strip() for v in values if isinstance(v, str) and v.strip()), '')
                    if first and (not name or all(value is None or str(value).strip() == name for value in values)) and not title.startswith(('итого', 'всего')):
                        group = first
                        active = None
                    continue
                unit, factor = unit_and_factor(cell('unit'))
                # Component labels and numbered column captions are not rates.
                if factor is None or not name or not re.search(r'[.-]', code):
                    continue
                quantity = number(cell('quantity'))
                position = {'code':code, 'name':name, 'unit':unit,
                            'quantity':quantity * factor if quantity is not None else None,
                            'total':number(cell('total')), 'baseTotal':number(cell('baseTotal')), 'baseComponents':{},
                            'components':{key:number(cell(key)) for key in ('labor','machines','materials') if key in schema},
                            'factors':({key:cell(key) for key in ('correction','index','winter_current','winter_base') if key in schema and cell(key) not in (None,'')} if not block_layout else {}),
                            'incomplete':False,
                            'scope':' > '.join([*hierarchy, *([group] if group else [])]), 'resources':[],
                            'correctionCodes': [m.group(1).strip() for line in raw_code.splitlines()[1:]
                                                if (m := re.match(r'^\s*Поправка\s*:\s*(.+?)\s*$', line, re.I))],
                            'source':{'file':Path(path).name, 'sheet':sheet.title, 'row':row_index,
                                      'quantityColumn':schema['quantity'] + 1, 'costColumn':schema['total'] + 1}}
                if block_layout and code.startswith('1.') and active is not None:
                    position['printed_native'] = True
                    position['factors'] = {'material': {'correction': cell('correction'), 'index': cell('index'),
                                                        'base_winter': cell('winter_base'),
                                                        'current_winter': cell('winter_current')}}
                    if 'winter_shared' in schema and cell('winter_base') is not None:
                        position['factors']['material']['winter_shared'] = True
                    if correction_note():
                        position['factors']['material']['correction_note'] = correction_note()
                    raw = values[schema['correction']] if 'correction' in schema else None
                    if isinstance(raw, str) and raw.strip('()* ').count('*'):
                        position['factors']['material']['correction_expression'] = raw
                    active['resources'].append(position)
                else:
                    positions.append(position)
                    active = position if not code.startswith('1.') else None
        if not positions:
            raise ValueError('Не распознана смета с шифром, наименованием, единицей, количеством и стоимостью. ВОР не содержит денежных данных и сравнивается отдельно.')
        for position in positions:
            if not str(position.get('code', '')).startswith('3.6-98-') or _element_group(position):
                continue
            source = position.get('source') or {}
            volume = number(position.get('quantity'))
            if volume is None or volume <= 0 or not source.get('row'):
                continue
            candidates = [other for other in positions if str(other.get('code', '')).startswith('3.6-')
                          and re.search(r'бетонирован', other.get('name') or '', re.I)
                          and other.get('unit') == position.get('unit') and number(other.get('quantity')) == volume
                          and _scope(other) == _scope(position) and (other.get('source') or {}).get('sheet') == source.get('sheet')
                          and 0 < source['row'] - (other.get('source') or {}).get('row', 0) <= 100
                          and _element_group(other)]
            if len(candidates) == 1:
                parent = candidates[0]
                element = _element_group(parent)
                position['scope'] += ' > ' + element[1]
                position['elementEvidence'] = f"Связь с элементом по объёму и строке бетонирования {parent['code']} (стр. {parent['source']['row']}); проверьте."
        for position in positions:
            position['directComponents'] = dict(position['components'])
            if position['resources'] and not position.get('hasFooter'):
                # A top-row total can already include its resources; absent
                # explicit footer semantics it is retained, never multiplied.
                if position['total'] is None:
                    position['incomplete'] = True
            if position.get('hasFooter') and position['resources'] and number(position['components'].get('materials')) is not None:
                resources_total = known_sum(child['total'] for child in position['resources'])
                position['components']['materials'] = position['components']['materials'] + resources_total if resources_total is not None else None
            position['components'] = {key:value for key,value in position['components'].items()}
        return {'positions':positions, 'period':next(iter(periods)) if len(periods) == 1 else '',
                'priceLevel':next(iter(levels)) if len(levels) == 1 else 'unspecified',
                'file':Path(path).name, 'documentTotal':known_sum(document_totals),
                '_nativeComplete': candidate_rows.issubset({(p['source'].get('sheet'), p['source'].get('row'))
                    for parent in positions for p in [parent, *parent.get('resources', [])]})}
    finally:
        book.close()


def read_customer(path, *, llm=None):
    path = Path(path)
    if path.suffix.lower() == '.json':
        return from_data(json.loads(path.read_text(encoding='utf-8')), path.name)
    from .customer_documents import read_estimate
    if path.suffix.lower() == '.xlsx':
        try:
            result = read_xlsx(path)
            # A recognized first sheet must not conceal unrecognized later sheets.
            from .customer_documents.estimate import validate_native_coverage
            if validate_native_coverage(path,result):
                return result
        except ValueError:
            pass
        return read_estimate(path,llm=llm)
    if path.suffix.lower() == '.pdf':
        return read_estimate(path,llm=llm)
    raise ValueError('Для сравнения смет загрузите PDF, Excel XLSX или расчётный JSON сметы.')


def _scope(position):
    return re.sub(r'кол-во:\s*[\d.,]+', '', norm(position.get('scope'))).strip()


def _compatible(a, b):
    from .construction_method import construction_method as detect
    # An unassigned position cannot borrow a known building part from its peer.
    if building_part(a) != building_part(b):
        return False
    left_method = detect({'Name': a.get('scope', '') + ' ' + a['name']})
    right_method = detect({'Name': b.get('scope', '') + ' ' + b['name']})
    if left_method in ('monolithic', 'precast') and right_method in ('monolithic', 'precast') and left_method != right_method:
        return False
    for detector in (mapping.detect_part, mapping.detect_kind):
        left, right = detector(a['name']), detector(b['name'])
        if left and right and left != right: return False
        if detector is mapping.detect_kind and left and right:
            continue
        left, right = detector(a.get('scope', '') + ' ' + a['name']), detector(b.get('scope', '') + ' ' + b['name'])
        if left and right and left != right: return False
    return True


def building_part(position):
    text = str(position.get('scope') or '') + ' ' + str(position.get('name') or '')
    part = mapping.detect_part(text)
    if part is None:
        match = re.search(r'\b(ниже|выше)\s+отм(?:етки)?\.?\s*[+−-]?0[.,]0+\b', text, re.I)
        if match:
            part = 'underground' if match[1].lower() == 'ниже' else 'above'
    return {'underground': 'Подземная часть', 'above': 'Надземная часть',
            'parking': 'Автостоянка'}.get(part, 'Часть здания не указана')


def _aggregate(positions):
    groups = {}
    for position in positions:
        key = (norm(position['code']), position['unit'], _scope(position), norm(position['name']))
        groups.setdefault(key, []).append(position)
    result = []
    for members in groups.values():
        if len(members) == 1:
            result.append(members[0]); continue
        record = dict(members[0])
        for field in ('total', 'quantity', 'baseTotal'): record[field] = known_sum(row.get(field) for row in members)
        record['incomplete'] = any(row.get('incomplete') for row in members)
        record['source'] = {'positions':[row['source'] for row in members]}
        record['vorSources'] = list(dict.fromkeys(source for row in members for source in row.get('vorSources', [])))
        record['vorRows'] = [source for row in members for source in row.get('vorRows', [])]
        record['correctionCodes'] = list(dict.fromkeys(code for row in members for code in row.get('correctionCodes', [])))
        record['correctionEvidence'] = list({json.dumps(item, sort_keys=True, ensure_ascii=False): item for row in members for item in row.get('correctionEvidence', [])}.values())
        record['resources'] = [child for row in members for child in row.get('resources', [])]
        record['components'] = {key:known_sum(row['components'].get(key) for row in members)
                                for key in set().union(*(row['components'] for row in members))}
        record['directComponents'] = {key: known_sum(row.get('directComponents', {}).get(key) for row in members)
                                      for key in set().union(*(row.get('directComponents', {}) for row in members))}
        record['baseComponents'] = {key: known_sum(row.get('baseComponents', {}).get(key) for row in members)
                                    for key in set().union(*(row.get('baseComponents', {}) for row in members))}
        record['factors'] = {}
        for key in set().union(*(row['factors'] for row in members)):
            values = {json.dumps(_canonical_factors(row['factors'].get(key)),sort_keys=True):row['factors'].get(key) for row in members}
            record['factors'][key] = next(iter(values.values())) if len(values) == 1 else [values[k] for k in sorted(values)]
            if isinstance(record['factors'][key], dict):
                notes = list(dict.fromkeys(value.get('correction_note') for row in members
                                           if isinstance((value := row['factors'].get(key)), dict) and value.get('correction_note')))
                if notes:
                    from .estimate_export import _summarize_correction_notes
                    record['factors'][key] = dict(record['factors'][key], correction_note='\n\n'.join(
                        _summarize_correction_notes([part for note in notes for part in note.split('\n\n') if part])))
        result.append(record)
    return result


def compare_documents(generated, customer):
    ours, theirs = _aggregate(generated['positions']), _aggregate(customer['positions'])
    used, rows = set(), []
    def period_key(value):
        match = re.search(r'(\d+)\s*индекс\b', norm(value))
        return match.group(1) if match else norm(value)
    period_same = bool(generated.get('period') and period_key(generated['period']) == period_key(customer.get('period')))
    basis_known = generated.get('priceLevel') == customer.get('priceLevel') == 'current' and period_same
    basis_different = bool(generated.get('period') and customer.get('period') and not period_same) or (
        generated.get('priceLevel') not in (None, 'unspecified') and customer.get('priceLevel') not in (None, 'unspecified')
        and generated['priceLevel'] != customer['priceLevel'])

    def append(a, b, ambiguous=False):
        result = {'generated':a, 'customer':b, 'quantityDifference':None, 'costDifference':None,
                  'quantityEffect':None, 'priceEffect':None, 'componentDifferences':{}, 'factorDifferences':{},
                  'missingDetails': []}
        if not a: status = 'only_customer'
        elif not b: status = 'multiple_candidates' if ambiguous else 'only_generated'
        else:
            qg, qc, tg, tc = (number(v) for v in (a['quantity'], b['quantity'], a['total'], b['total']))
            # Coefficients can be compared even when money or its price basis is missing.
            for key in (set(a['factors']) & set(b['factors'])) - {'drivers'}:
                ag, bc = a['factors'][key], b['factors'][key]
                if _canonical_factors(ag) != _canonical_factors(bc):
                    result['factorDifferences'][key] = {'generated': ag, 'customer': bc}
            for field in ('components', 'factors'):
                for key in (set(a[field]) | set(b[field])) - {'drivers'}:
                    for side, position in (('generated', a), ('customer', b)):
                        if position[field].get(key) is None:
                            result['missingDetails'].append({'side':side, 'field':field, 'key':key})
            result['quantityDifference'] = qc-qg if qc is not None and qg is not None else None
            # Show the arithmetic difference of declared amounts even when their
            # price periods are unknown/different or the amounts are incomplete.
            # Status and coverage continue to expose those limitations separately.
            result['costDifference'] = tc-tg if tg is not None and tc is not None else None
            for key in (set(a['components']) & set(b['components'])) - {'drivers'}:
                ag, bc = number(a['components'][key]), number(b['components'][key])
                if ag is not None and bc is not None:
                    result['componentDifferences'][key] = bc-ag
            if tg is None or tc is None or a.get('incomplete') or b.get('incomplete'):
                status = 'missing_cost'
            elif basis_different:
                status = 'price_basis_difference'
            else:
                if basis_known and qg not in (None, 0) and qc not in (None, 0):
                    result['quantityEffect'] = (qc-qg)*(tg/qg)
                    result['priceEffect'] = (tc-tg)-result['quantityEffect']
                different = abs(tc-tg) > Decimal('.01') or (result['quantityDifference'] is not None and abs(result['quantityDifference']) > Decimal('.000001'))
                different |= bool(result['factorDifferences']) or any(abs(v)>Decimal('.01') for v in result['componentDifferences'].values())
                status = ('different' if different else 'missing_quantity' if qg is None or qc is None else 'matched') if basis_known else 'price_basis_unknown'
        result['status'] = status
        rows.append(result)

    # Reserve exact correspondences before considering a unique broader scope;
    # the result must not depend on which side lists a less detailed row first.
    def has_exact(a):
        return any(norm(a['code']) == norm(b['code']) and a['unit'] == b['unit']
                   and _scope(a) == _scope(b) and norm(a['name']) == norm(b['name']) and _compatible(a,b)
                   for b in theirs)
    for a in sorted(ours, key=lambda row: not has_exact(row)):
        candidates = [i for i,b in enumerate(theirs) if i not in used and norm(a['code']) == norm(b['code'])
                      and a['unit'] == b['unit'] and _compatible(a,b)]
        exact = [i for i in candidates if _scope(a) == _scope(theirs[i]) and norm(a['name']) == norm(theirs[i]['name'])]
        if exact: candidates = exact
        if len(candidates) == 1:
            i = candidates[0]; used.add(i); append(a,theirs[i])
        else: append(a,None,ambiguous=bool(candidates))
    for i,b in enumerate(theirs):
        if i not in used: append(None,b)
    order = {id(position): i for i, position in enumerate(ours)}
    rows.sort(key=lambda row: order.get(id(row['generated']), len(ours)))
    total_g, total_c = known_sum(p['total'] for p in ours), known_sum(p['total'] for p in theirs)
    coverage_g, coverage_c = cost_coverage(ours), cost_coverage(theirs)
    available_g, available_c = coverage_g['knownTotal'], coverage_c['knownTotal']
    return {'version':3, 'generatedFile':generated.get('file'), 'customerFile':customer.get('file'),
            'generatedPeriod':generated.get('period'), 'customerPeriod':customer.get('period'),
            'priceBasisComparable':basis_known, 'rows':rows,
            'summary':{'byStatus':dict(Counter(r['status'] for r in rows)), 'generatedTotal':total_g, 'customerTotal':total_c,
                       'generatedCostCoverage':coverage_g, 'customerCostCoverage':coverage_c,
                       'knownDifference':available_c-available_g if available_g is not None and available_c is not None else None,
                       'difference':total_c-total_g if total_g is not None and total_c is not None and basis_known
                       and not any(p.get('incomplete') for p in [*ours,*theirs]) else None}}


def _canonical_factors(value):
    if isinstance(value, dict): return {key:_canonical_factors(v) for key,v in value.items() if v is not None and key not in ('correction_expression', 'correction_note', 'correction_source', 'winter_shared')}
    if isinstance(value, list): return sorted((_canonical_factors(v) for v in value), key=lambda v:json.dumps(v,sort_keys=True))
    numeric = number(factor_value(value))
    return str(numeric.normalize()) if numeric is not None else norm(value)


def write_report(result, path):
    from .estimate_comparison_report import write
    write(result, path)


def build(folder, customer_path, customer_name=None):
    from .estimate_export import DATA_FILENAME as SOURCE_DATA
    folder=Path(folder)
    own=folder/SOURCE_DATA
    if not own.is_file(): raise ValueError('Сначала сформируйте нашу ЛСР по перечню работ.')
    generated=from_data(json.loads(own.read_text(encoding='utf-8')), 'Смета_по_сформированному_перечню.xlsx')
    customer=read_customer(customer_path)
    if customer_name:
        customer['file']=customer_name
        for row in customer['positions']: row['source']['file']=customer_name
    _save_customer_cache(folder, customer_path, customer)
    result=compare_documents(generated,customer)
    path=folder/FILENAME
    temporary=folder/(FILENAME+'.tmp.xlsx')
    try:
        write_report(result,temporary);temporary.replace(path)
    finally: temporary.unlink(missing_ok=True)
    (folder/DATA_FILENAME).write_text(json.dumps(result,ensure_ascii=False,default=str),encoding='utf-8')
    return {'file':str(path),'data_file':str(folder/DATA_FILENAME),'summary':result['summary'],
            'positions':len(result['rows']),'priceBasisComparable':result['priceBasisComparable']}


def _customer_digest(path):
    import hashlib
    with open(path, 'rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _parser_digest():
    from .works_comparison import units
    from . import estimate_export
    return _customer_digest(__file__) + _customer_digest(units.__file__) + _customer_digest(estimate_export.__file__)


def _save_customer_cache(folder, source, document):
    from .vor_generation.formation_cache import session_lock
    path = Path(folder) / '.estimate_customer_cache.json'
    with session_lock(folder):
        temporary = path.with_suffix('.tmp')
        try:
            temporary.write_text(json.dumps({'digest': _customer_digest(source), 'parser': _parser_digest(), 'document': document},
                                            ensure_ascii=False, default=str), encoding='utf-8')
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _cached_customer(folder, source):
    path = Path(folder) / '.estimate_customer_cache.json'
    digest = _customer_digest(source)
    if path.is_file():
        try:
            cached = json.loads(path.read_text(encoding='utf-8'))
            if cached.get('digest') == digest and cached.get('parser') == _parser_digest():
                return cached['document'], digest
        except (ValueError, KeyError, TypeError):
            pass
    document = read_customer(source)
    _save_customer_cache(folder, source, document)
    return document, digest


def _element_group(position):
    """Use the most specific construction heading, then the work name."""
    def classify(text):
        text = norm(text)
        if re.search(r'лестничн\w*\s+площад|площад\w*\s+лестниц', text):
            return 'landing', 'Лестничные площадки'
        if re.search(r'лестничн\w*\s+марш|марш\w*\s+лестниц', text):
            return 'flight', 'Лестничные марши'
        if re.search(r'ростверк|свайн\w*\s+фундамент|фундамент', text):
            return 'foundation', 'Фундаменты'
        kind = mapping.detect_kind(text)
        return {'wall': ('wall', 'Стены'), 'slab': ('slab', 'Перекрытия'),
                'column': ('column', 'Колонны'), 'beam': ('beam', 'Балки'),
                'pile': ('pile', 'Сваи'), 'parapet': ('parapet', 'Парапеты'),
                'stair': ('stair', 'Лестницы')}.get(kind)
    if re.match(r'^3\.5-', str(position.get('code') or '')) and re.search(r'(?:погружени|испытани)\w*[^.;]{0,80}сва[йияе]', position.get('name') or '', re.I):
        return 'pile', 'Сваи'
    for heading in reversed(str(position.get('scope') or '').split(' > ')[1:]):
        if kind := classify(heading):
            return kind
    return classify(position.get('name') or '')


def _interactive_rows(result):
    """Group repeated rates only for the same identified building element."""
    rows = []
    counts = {side: Counter((norm(p['code']), p['unit'], building_part(p))
                            for row in result['rows'] if (p := row[side]))
              for side in ('generated', 'customer')}
    for row in result['rows']:
        left, right = row['generated'], row['customer']
        left_group = _element_group(left) if left else None
        right_group = _element_group(right) if right else None
        rate = (norm(left['code']), left['unit'], building_part(left)) if left else None
        repeated = rate and any(counts[side][rate] > 1 for side in counts)
        incompatible = left_group and right_group and left_group[0] != right_group[0]
        if left and right and (incompatible or (repeated and (not left_group or not right_group))):
            rows.extend([dict(row, customer=None, status='only_generated'),
                         dict(row, generated=None, status='only_customer')])
        else:
            rows.append(row)
    grouped, consumed = [], set()
    for i, row in enumerate(rows):
        if i in consumed or not row['generated']:
            continue
        left = row['generated']
        element = _element_group(left)
        if not element:
            continue
        key = norm(left['code']), left['unit'], building_part(left), element[0]
        candidates = [(j, r) for j, r in enumerate(rows) if j not in consumed and
                      (p := r['generated'] or r['customer']) and
                      (norm(p['code']), p['unit'], building_part(p), (_element_group(p) or (None,))[0]) == key]
        left_rows = [r['generated'] for _, r in candidates if r['generated']]
        right_rows = [r['customer'] for _, r in candidates if r['customer']]
        if not right_rows or not any(r['generated'] is None or r['customer'] is None for _, r in candidates) or key[2] == 'Часть здания не указана':
            continue
        def combine(items):
            if len(items) == 1:
                return items[0]
            copies = [dict(item, scope=key[2], name=items[0]['name']) for item in items]
            merged = _aggregate(copies)[0]
            merged['scope'] = key[2] + ' > ' + element[1]
            merged['members'] = [{'scope': item.get('scope'), 'name': item.get('name'),
                                  'quantity': item.get('quantity'), 'unit': item.get('unit'),
                                  'total': item.get('total'), 'source': item.get('source')} for item in items]
            return merged
        grouped.append({'a': combine(left_rows), 'b': combine(right_rows), 'grouped': len(left_rows) > 1 or len(right_rows) > 1, 'elementLabel': element[1]})
        consumed.update(j for j, _ in candidates)
    def same_rate(a, b):
        return (a and b and norm(a['code']) == norm(b['code']) and a['unit'] == b['unit']
                and building_part(a) == building_part(b)
                and (not _element_group(a) or not _element_group(b) or _element_group(a)[0] == _element_group(b)[0]))
    for i, row in enumerate(rows):
        if i in consumed:
            continue
        left, right = row['generated'], row['customer']
        ambiguous = row['status'] == 'multiple_candidates'
        if left and not right:
            ambiguous |= any(same_rate(left, other['customer']) for other in rows)
        elif right and not left:
            ambiguous |= any(same_rate(other['generated'], right) for other in rows)
        standalone, opposite, side = ((left, 'customer', 'b') if left and not right else
                                      (right, 'generated', 'a') if right and not left else (None, '', ''))
        related, possible = set(), []
        if standalone and standalone.get('code') and building_part(standalone) != 'Часть здания не указана':
            for other in rows:
                parent = other[opposite]
                if parent and building_part(parent) == building_part(standalone):
                    for child in parent.get('resources', []):
                        if norm(child.get('code')) == norm(standalone['code']) and child.get('unit') == standalone['unit']:
                            related.add(parent['code'])
                            candidate = {'code': child['code'], 'name': child['name'], 'side': side, 'parentCode': parent['code'],
                                         'position': {**child, 'elementEvidence': f"В составе {parent['code']} — {parent.get('name', '')}; {parent.get('scope', '')}"},
                                         'relation': 'resource'}
                            if candidate not in possible:
                                possible.append(candidate)
        if standalone and _element_group(standalone):
            for other in rows:
                candidate = other[opposite]
                if (candidate and norm(candidate['code']) == norm(standalone['code'])
                        and candidate['unit'] == standalone['unit'] and building_part(candidate) == building_part(standalone)
                        and _element_group(candidate) and _element_group(candidate)[0] != _element_group(standalone)[0]):
                    item = {'code':candidate['code'], 'name':candidate['name'], 'side':side,
                            'position':candidate, 'relation':'different_element'}
                    if item not in possible:
                        possible.append(item)
        if standalone and ambiguous:
            for other in rows:
                candidate = other[opposite]
                if same_rate(standalone, candidate):
                    item = {'code': candidate['code'], 'name': candidate['name'], 'side': side,
                            'position': candidate, 'relation': 'same_rate'}
                    if item not in possible:
                        possible.append(item)
        if standalone and not str(standalone.get('code', '')).startswith('1.') and building_part(standalone) != 'Часть здания не указана':
            from difflib import SequenceMatcher
            from .works_comparison.matching_rules import object_scope, operation
            def element_kind(position):
                kind = mapping.detect_kind(position.get('name'))
                if kind:
                    return kind
                return next((kind for part in reversed(str(position.get('scope') or '').split(' > '))
                             if (kind := mapping.detect_kind(part))), None)
            name = re.sub(r'\s+', ' ', standalone.get('name') or '')
            kind = element_kind(standalone)
            family = re.fullmatch(r'(3\.\d+-\d+)-\d+', str(standalone.get('code', '')))
            if family and kind:
                for other in rows:
                    candidate = other[opposite]
                    if not candidate or candidate['unit'] != standalone['unit'] or building_part(candidate) != building_part(standalone):
                        continue
                    code = str(candidate.get('code', ''))
                    title = re.sub(r'\s+', ' ', candidate.get('name') or '')
                    if (not re.fullmatch(r'3\.\d+-\d+-\d+', code) or code == standalone['code']
                            or element_kind(candidate) != kind or not _compatible(standalone, candidate)):
                        continue
                    left_op, right_op = operation(standalone), operation(candidate)
                    if left_op and right_op and left_op != right_op:
                        continue
                    left_subtype, right_subtype = object_scope(standalone).get('subtype'), object_scope(candidate).get('subtype')
                    if left_subtype and right_subtype and left_subtype != right_subtype:
                        continue
                    wall = kind == 'wall' and left_op == right_op == 'concrete'
                    similarity = SequenceMatcher(None, name.lower(), title.lower()).ratio()
                    if not code.startswith(family[1] + '-') and similarity < .8:
                        continue
                    if not wall and similarity < .8:
                        continue
                    item = {'code': code, 'name': title, 'side': side, 'position': candidate}
                    if item not in possible:
                        possible.append(item)
        def same_quantity(a, b):
            a, b = number(a), number(b)
            return a is not None and b is not None and abs(a - b) <= Decimal('0.000001')
        resource_candidates = [candidate for candidate in possible if candidate.get('relation') == 'resource']
        standalone_rows = [other for other in rows if (position := other['generated' if side == 'b' else 'customer'])
                           and other[opposite] is None and norm(position['code']) == norm(standalone['code'])
                           and position['unit'] == standalone['unit'] and building_part(position) == building_part(standalone)] if resource_candidates else []
        if len(resource_candidates) == len(standalone_rows) == 1:
            resource_matches, same_standalone = resource_candidates, standalone_rows
        else:
            resource_matches = [candidate for candidate in resource_candidates
                                if same_quantity(candidate['position'].get('quantity'), standalone.get('quantity'))]
            same_standalone = [other for other in standalone_rows
                               if same_quantity(other['generated' if side == 'b' else 'customer'].get('quantity'), standalone.get('quantity'))]
        matched_resource = len(resource_matches) == len(same_standalone) == 1
        if matched_resource:
            if side == 'b':
                right = resource_matches[0]['position']
            else:
                left = resource_matches[0]['position']
        grouped.append({'a': left, 'b': right, 'status': row['status'], 'ambiguous': bool(ambiguous) and not matched_resource,
                        'elementLabel': (_element_group(left or right) or (None, ''))[1],
                        'relatedResource': {'side': side, 'workCodes': sorted(related), **({'matched': True, 'parentCode': resource_matches[0]['parentCode']} if matched_resource else {})} if related else None,
                        'possibleWorks': possible})
    def source_keys(source):
        if isinstance(source, dict) and source.get('positions'):
            return [key for position in source['positions'] for key in source_keys(position)]
        return [json.dumps(source, sort_keys=True, ensure_ascii=False)]
    order = {}
    for i, row in enumerate(rows):
        if row['generated']:
            for key in source_keys(row['generated'].get('source')):
                order.setdefault(key, i)
    def row_order(row):
        position = row.get('a') or row.get('b') or {}
        sources = [position, *(position.get('members') or [])]
        return min((order.get(key, len(rows)) for item in sources for key in source_keys(item.get('source'))), default=len(rows))
    grouped.sort(key=row_order)
    return grouped


def _place_customer_rows(rows, generated_side):
    """Use established matches to place unmatched rows without changing their source scope."""
    customer_side = 'b' if generated_side == 'a' else 'a'
    paths = {}
    for row in rows:
        generated, customer = row.get(generated_side), row.get(customer_side)
        if not generated or not customer or row.get('relatedResource'):
            continue
        path = (generated.get('scope') or '').split(' > ')[:3]
        if len(path) == 3 and customer.get('scope'):
            paths.setdefault(customer['scope'], set()).add(tuple(path))
    for row in rows:
        customer = row.get(customer_side)
        if row.get(generated_side) or not customer:
            continue
        candidates = paths.get(customer.get('scope'), set())
        name = norm(customer.get('name'))
        orientation = ('вертикальн' if re.search(r'вертикальн\w*\s+изол|боков\w*\s+изол', name)
                       else 'горизонтальн' if re.search(r'горизонтальн\w*\s+изол', name) else None)
        if orientation:
            specific = {path for path in candidates if orientation in norm(' '.join(path))}
            if len(specific) == 1:
                candidates = specific
        if len(candidates) == 1:
            row['displayScope'] = ' > '.join(next(iter(candidates)))
        elif candidates:
            common = list(next(iter(candidates)))
            for path in candidates:
                while tuple(common) != path[:len(common)]:
                    common.pop()
            if common:
                row['displayScope'] = ' > '.join([*common, 'Раздел требует уточнения', customer['scope']])


def check_customer_resources(document, folder):
    """Flag explicit customer resources already priced into their parent rate."""
    from . import works_fetcher
    positions = [p for p in document['positions'] if p.get('resources') and p.get('code')]
    if not positions:
        return {'status': 'ready'}
    match = re.search(r'(?<!\d)(\d+)\s*индекс', document.get('period') or '', re.I)
    if not match:
        return {'status': 'missing_period', 'message': 'Не указан период сметы заказчика для проверки состава расценок.'}
    cache = Path(folder) / '.estimate_catalog_resources.json'
    try:
        saved = json.loads(cache.read_text(encoding='utf-8')) if cache.is_file() else {}
        index = match.group(1)
        if saved.get('index') != index:
            saved = {'index': index, 'resources': {}}
        resources = saved['resources']
        missing = sorted({p['code'] for p in positions} - resources.keys())
        if missing:
            period = works_fetcher.fetch_period_by_index(int(index))
            for code in missing:
                resources[code] = works_fetcher.fetch_related_resources(code, period['id'])
            import os, uuid
            temp = cache.with_name(cache.name + '.' + uuid.uuid4().hex + '.tmp')
            try:
                temp.write_text(json.dumps(saved, ensure_ascii=False), encoding='utf-8')
                os.replace(temp, cache)
            finally:
                temp.unlink(missing_ok=True)
        for position in positions:
            included = {str(r.get('pressmark')) for r in resources[position['code']]
                        if str(r.get('pressmark') or '').startswith('1.')}
            for resource in position['resources']:
                if resource.get('code') in included:
                    qty = number(resource.get('quantity'))
                    resource['catalogWarning'] = ('Ресурс исключён из состава расценки' if qty is not None and qty < 0
                                                  else 'Учтён в расценке и указан отдельно — проверить повторный учёт')
        return {'status': 'ready'}
    except Exception:
        return {'status': 'unavailable', 'message': 'Не удалось получить состав расценок из цифрового сборника.'}


def _interactive_report(folder, customer_path=None, customer_name=None):
    """Prepare available estimate pairs for the interactive report."""
    folder = Path(folder)
    import hashlib
    documents, fingerprints = {}, {}
    for key, filename, label in (
        ('a', 'Смета_данные_selected.json', 'Сформированная смета — выбранный период'),
        ('c', 'Смета_данные_current.json', 'Сформированная смета — текущий период'),
    ):
        path = folder / filename
        if path.is_file():
            doc = from_data(json.loads(path.read_text(encoding='utf-8')), label)
            documents[key] = doc
            fingerprints[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    if not documents:
        workbooks = sorted(folder.glob('Смета_периоды_*.xlsx'), key=lambda path: path.stat().st_mtime, reverse=True)
        if workbooks:
            path = workbooks[0]
            for key, sheet, label in (('a', 'Выбранный период', 'Сформированная смета — выбранный период'),
                                      ('c', 'Текущий период', 'Сформированная смета — текущий период')):
                try:
                    doc = read_xlsx(path, sheet_names=[sheet])
                except ValueError:
                    continue
                doc['file'] = label
                documents[key] = doc
                fingerprints[key] = hashlib.sha256((hashlib.sha256(path.read_bytes()).hexdigest() + sheet).encode()).hexdigest()
    if not documents:
        path = folder / 'Смета_по_перечню_данные.json'
        if path.is_file():
            documents['a'] = from_data(json.loads(path.read_text(encoding='utf-8')), 'Сформированная смета')
            fingerprints['a'] = hashlib.sha256(path.read_bytes()).hexdigest()
    if customer_path:
        documents['b'], fingerprints['b'] = _cached_customer(folder, customer_path)
        documents['b']['file'] = customer_name or Path(customer_path).name
        resource_check = check_customer_resources(documents['b'], folder)
    else:
        resource_check = None
    if not documents:
        raise ValueError('Сначала сформируйте смету.')
    names = {key: doc['file'] + (' — ' + doc['period'] if doc.get('period') else '')
             for key, doc in documents.items()}
    totals = {}
    for key, doc in documents.items():
        totals[key] = {'unassigned': sum(building_part(position) == 'Часть здания не указана' for position in doc['positions'])}
        for part, label in (('underground', 'Подземная часть'), ('above', 'Надземная часть'), ('overall', None)):
            positions = [position for position in doc['positions'] if label is None or building_part(position) == label]
            totals[key][part] = []
            for field in ('baseTotal', 'total'):
                values = [number(position.get(field)) for position in positions]
                known = [value for value in values if value is not None]
                totals[key][part].append({'value': sum(known, Decimal(0)) if known else None,
                                          'missing': len(values) - len(known),
                                          'partial': sum(bool(p.get('incomplete')) for p in positions)})
    pairs = {}
    for left, first in documents.items():
        for right, second in documents.items():
            if left == right:
                continue
            result = compare_documents(first, second)
            pairs[f'{left}:{right}'] = _interactive_rows(result)
            if 'b' in (left, right) and ({left, right} & {'a', 'c'}):
                _place_customer_rows(pairs[f'{left}:{right}'], 'b' if left == 'b' else 'a')
    return {'names': names, 'pairs': pairs, 'totals': totals, 'fingerprints': fingerprints, 'resourceCheck': resource_check,
            'unselected': {key: doc.get('unselected', []) for key, doc in documents.items()},
            'periods': {key: doc.get('period') for key, doc in documents.items()}}


def interactive_report(folder, customer_path=None, customer_name=None):
    """Reuse a report only while all source files and comparison code are unchanged."""
    import hashlib
    import os
    import uuid
    from .vor_generation.formation_cache import digest, session_lock
    folder = Path(folder)
    paths = [folder / name for name in ('Смета_данные_selected.json', 'Смета_данные_current.json', 'Смета_по_перечню_данные.json')]
    paths += sorted(folder.glob('Смета_периоды_*.xlsx'))
    paths += [Path(__file__)]
    from .works_comparison import units
    paths.append(Path(units.__file__))
    paths.append(Path(__file__).with_name('estimate_export.py'))
    if customer_path:
        paths.append(Path(customer_path))
    cache = folder / '.estimate_interactive_report.json'
    with session_lock(folder):
        key = hashlib.sha256(json.dumps([str(customer_path), customer_name, [(str(p), digest(p)) for p in paths if p.is_file()]], ensure_ascii=False).encode()).hexdigest()
        try:
            saved = json.loads(cache.read_text(encoding='utf-8'))
            import time
            if saved.get('key') == key and ((saved['report'].get('resourceCheck') or {}).get('status') != 'unavailable'
                                             or time.time() - cache.stat().st_mtime < 300):
                return saved['report']
        except (OSError, ValueError, KeyError, TypeError):
            pass
        report = _interactive_report(folder, customer_path, customer_name)
        temp = cache.with_name(cache.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            temp.write_text(json.dumps({'key': key, 'report': report}, ensure_ascii=False, default=str), encoding='utf-8')
            os.replace(temp, cache)
        finally:
            temp.unlink(missing_ok=True)
        return report
