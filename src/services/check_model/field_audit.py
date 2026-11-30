"""Explain per-element field choices against the configured CIM requirements."""
import math

from ..quantity_comments import annotate


def field_name(key):
    return str(key).rsplit('::', 1)[-1].strip().rstrip('*').strip()


def explain(requirement, row, traces):
    from .mapping import _convert_units, _to_number
    result = {}
    for attribute in requirement.attributes:
        trace = traces[attribute.name]
        value = trace['value']
        standards = {key: raw for key, raw in row.items() if field_name(key) == attribute.name}
        present = {key: raw for key, raw in standards.items() if raw not in (None, '')}
        source = trace.get('source') or ''
        standard = source in present and trace['method'] in ('mapping', 'volume')
        missing = value in (None, '')
        status = 'missing' if missing else 'standard' if standard else 'alternative'
        if missing:
            reason = 'Значение не определено; отсутствие данных не заменено нулём.'
        elif standard:
            reason = 'Использовано поле с требуемым именем.'
        elif not standards:
            reason = 'Поле с требуемым именем отсутствует; применён альтернативный источник.'
        elif not present:
            reason = 'Поле с требуемым именем пустое; применён альтернативный источник.'
        else:
            reason = 'Поле с требуемым именем заполнено, но выбрано другое правило; выбор требует проверки.'
        if trace['method'] == 'fallback':
            reason += ' Основная колонка не дала пригодного значения; использован запасной источник.'
        elif trace['method'] == 'geometry':
            reason += f' Применены геометрические правила {requirement.ifc_class}.'
        elif trace['method'] == 'volume':
            reason += ' Применено общее правило выбора объёма: чистый/проектный объём, контроль противоречий и явные оценки.'
        elif trace.get('selection'):
            reason += ' ' + trace['selection']
        differences = {}
        number = _to_number(value)
        if not missing and attribute.data_type.lower().startswith(('веществен', 'числ', 'целочисл')):
            if isinstance(value, bool) or number is None or not math.isfinite(number):
                status = 'conflict'
                reason += ' Значение не соответствует ожидаемому конечному числу.'
        for key, raw in present.items():
            normalized = _convert_units(raw, key, attribute.unit)
            other = _to_number(normalized)
            if number is not None and other is not None and not math.isclose(number, other, rel_tol=1e-6, abs_tol=1e-8):
                differences[key] = normalized
        if differences or trace.get('status') == 'conflicting_data':
            status = 'conflict'
            reason += ' Обнаружено противоречие значений; требуется проверка исходных данных.'
        result[attribute.name] = dict(trace, status=status, reason=reason, standard_fields=standards,
                                      differences=differences, expected_set=attribute.set_name)
    return result


def comment(item, name):
    lines = [f'Требуемое поле: {item["expected_set"]}::{name}', item['reason'],
             f'Источник: {item.get("source") or "расчёт по геометрии / источник не найден"}',
             f'Результат: {item["value"]} {item.get("unit") or ""}',
             f'Преобразование: {item["transform"]}']
    if item.get('standard_fields'):
        lines.append('Исходные стандартные поля: ' + '; '.join(f'{k} = {v}' for k, v in item['standard_fields'].items()))
    if item.get('inputs'):
        lines.append('Проверенные исходные данные геометрического расчёта: ' + '; '.join(f'{k} = {v}' for k, v in item['inputs'].items()))
    return '\n'.join(lines)


def write(book, audits, raw_rows, requirements, meanings):
    sheet = book['Проверка_ЦИМ']
    columns = {cell.value: cell.column for cell in sheet[1]}
    for number, audit in enumerate(audits, 2):
        for name, item in audit['fields'].items():
            annotate(sheet.cell(number, columns[name]), comment(item, name), warning=item['status'] != 'standard')
    from .field_meaning import explanation
    by_source = {(item['field'],item['ifc_class']): item for item in meanings}
    raw_by_guid = {row.get('GlobalId'): row for row in raw_rows}
    for number, audit in enumerate(audits, 2):
        cls = raw_by_guid.get(audit['guid'], {}).get('IfcClass')
        for name, item in audit['fields'].items():
            meaning = by_source.get((item.get('source'),cls))
            if meaning:
                annotate(sheet.cell(number, columns[name]), explanation(meaning), warning=item['status']!='standard')
    inventory = book.create_sheet('Нестандартные поля')
    inventory.append(['Поле модели вне RUS-справочника', 'IFC-класс', 'Элементов с данными',
                      'Вероятный смысл', 'Статус гипотезы', 'Числовая проверка'])
    labels = {'unknown':'Не установлен', 'ambiguous':'Неоднозначно', 'small_sample':'Мало данных',
              'inconsistent':'Неоднородные данные', 'probable':'Вероятно', 'by_name':'По имени поля', 'verified':'Подтверждено численно'}
    for item in meanings:
        inventory.append([item['field'],item['ifc_class'],item['count'], item['meaning'],labels[item['status']],
                          item['comparison']])
        annotate(inventory.cell(inventory.max_row, 4), explanation(item), warning=True)
    inventory.freeze_panes = None
    inventory.auto_filter.ref = inventory.dimensions
    from openpyxl.styles import Alignment
    for row in inventory:
        for cell in row:
            cell.alignment = Alignment(vertical='top',wrap_text=True)
    for key, width in (('A',70),('B',24),('C',24),('D',65),('E',28),('F',32)):
        inventory.column_dimensions[key].width = width
    return len(meanings)
