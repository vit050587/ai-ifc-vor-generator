"""Session-scoped expert decisions, independent of generated calculation caches."""
import hashlib
import json
from pathlib import Path

from .vor_generation import formation_cache

REASONS = {'none': 'Нет ошибки', 'model': 'Ошибка в модели', 'customer': 'Ошибка заказчика',
           'method': 'Различие методики расчёта', 'missing': 'Неполные исходные данные',
           'other': 'Другая причина'}
DECISIONS = {'passed': 'Пройдено', 'correction': 'Требует корректировки'}
FILENAME = 'Решения_экспертизы_ВОР.json'


def identify(rows):
    for row in rows:
        identity = [row.get(k) for k in ('part', 'section', 'subsection', 'elementGroup', 'code', 'kind',
                                        'generatedWork', 'customerWork', 'generatedSourceRow', 'customerSourceRow',
                                        'unit', 'generatedQuantity', 'customerQuantity', 'parameterComparison')]
        row['reviewId'] = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:24]
    return rows


def load(folder):
    path = Path(folder) / FILENAME
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def save(folder, row_id, reason, decision):
    if reason not in REASONS or decision not in DECISIONS:
        raise ValueError('Выберите причину и решение экспертизы из списка')
    with formation_cache.session_lock(folder):
        result = load_snapshot(folder)
        if row_id not in {r['reviewId'] for r in result.get('comparisonRows', [])}:
            raise ValueError('Строка сравнения устарела. Откройте сравнение повторно')
        reviews = load(folder)
        reviews[row_id] = {'reason': reason, 'decision': decision}
        _write(Path(folder) / FILENAME, reviews)
        return reviews[row_id]


STATUS = {'matched':'Совпало', 'tolerance':'В допуске', 'different':'Отклонение',
          'expert':'Только у экспертизы', 'customer':'Только у заказчика', 'empty':'Нет данных'}
DEFAULT_TOLERANCES = {'concrete':3, 'formwork':3, 'rebar':3, 'pieces':0, 'other':3}


def quantity_state(row, tolerances):
    import re
    g, c = row.get('generatedQuantity'), row.get('customerQuantity')
    if g is None and c is None:
        return 'empty'
    if g is None:
        return 'customer'
    if c is None:
        return 'expert'
    if row.get('status') in ('ifc_quantity_incomplete','project_quantity_incomplete','quantity_estimate') or row.get('quantityComparisonStatus') == 'partial_data':
        return 'different'
    name = (row.get('work') or row.get('generatedWork') or row.get('customerWork') or '').lower()
    family = ('rebar' if re.search('арматур|стержн|каркас', name) else 'formwork' if 'опалуб' in name
              else 'concrete' if 'бетон' in name else 'pieces' if 'шт' in (row.get('unit') or '') else 'other')
    difference = abs(g-c)
    if difference < 1e-6:
        return 'matched'
    return 'tolerance' if c and difference / abs(c)*100 <= tolerances[family] + 1e-10 else 'different'


def row_state(row, tolerances):
    state = quantity_state(row, tolerances)
    if state in ('matched','tolerance') and (row.get('parameterComparison') or {}).get('status') in ('mismatch','missing_data'):
        return 'different'
    return state


def deviation_reason(row, tolerances):
    state = quantity_state(row, tolerances)
    reasons = []
    if state in ('empty','customer','expert'):
        reasons.append({'empty':'Нет данных об объёмах','customer':'Нет объёма экспертизы','expert':'Нет объёма заказчика'}[state])
    elif row.get('status') == 'quantity_estimate':
        reasons.append('Объём рассчитан оценочно')
    elif row.get('quantityComparisonStatus') == 'partial_data' or row.get('status') in ('ifc_quantity_incomplete','project_quantity_incomplete'):
        reasons.append('Неполные данные об объёме')
    elif state == 'different':
        reasons.append('Объём за пределами допуска')
    parameters = row.get('parameterComparison') or {}
    status = parameters.get('status')
    if status in ('mismatch', 'missing_data'):
        details = [f"{item['label']}: у заказчика — {item.get('customer') or 'не указано'}, у экспертизы — {item.get('generated') or 'не указано'}"
                   for item in parameters.get('differences', [])]
        details.extend(f"{label}: у заказчика — не указано" for label in parameters.get('missingCustomer', []))
        details.extend(f"{label}: у экспертизы — не указано" for label in parameters.get('missingGenerated', []))
        reasons.append('Сметные параметры: ' + '; '.join(details) if details else 'Сметные параметры не совпадают или не заполнены')
    return '; '.join(reasons) or '—'


def export(folder, row_ids, tolerances):
    """Export the visible modal snapshot using saved quantities and expert decisions."""
    import io
    import math
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    if (not isinstance(row_ids, list) or any(not isinstance(v, str) for v in row_ids)
            or len(row_ids) != len(set(row_ids))):
        raise ValueError('Некорректный список строк для выгрузки')
    if (not isinstance(tolerances, dict) or set(tolerances) != set(DEFAULT_TOLERANCES)
            or any(isinstance(v, bool) or not isinstance(v, (int,float)) or not math.isfinite(v) or not 0 <= v <= 100 for v in tolerances.values())):
        raise ValueError('Допуски должны быть числами от 0 до 100%')
    with formation_cache.session_lock(folder):
        result = load_snapshot(folder)
        rows = {r['reviewId']:r for r in result.get('comparisonRows', [])}
        if any(key not in rows for key in row_ids):
            raise ValueError('Сравнение устарело. Откройте его повторно')
        reviews = load(folder)
    book = Workbook()
    sheet = book.active
    sheet.title = 'Сравнение ВОР'
    sheet.sheet_view.showGridLines = False
    sheet.append(['Сравнение ВОР: заказчик → экспертиза'])
    sheet.merge_cells('A1:O1')
    labels = {'concrete':'Бетон','formwork':'Опалубка','rebar':'Арматура','pieces':'Штучные','other':'Прочее'}
    sheet.append(['Допуски: ' + '; '.join(f'{labels[k]} {v:g}%' for k,v in tolerances.items())])
    sheet.merge_cells('A2:O2')
    sheet.append(['Разность = экспертиза − заказчик. Выгружены строки по текущим фильтрам окна.'])
    sheet.merge_cells('A3:O3')
    headers = ['Раздел / группа','№ п/п','Позиция типового ВОР','Ед. заказчика','Ед. экспертизы',
               'Объём заказчика','Объём экспертизы','Δ абс.','Δ, %','Статус','Причина отклонения','Причина ошибки',
               'Решение экспертизы','Обоснование заказчика','Обоснование экспертизы']
    sheet.append(headers)
    scope = None
    for key in row_ids:
        row = rows[key]
        heading = ' / '.join(row.get(k) or '' for k in ('part','section','subsection') if row.get(k))
        if heading != scope:
            scope = heading
            sheet.append([heading or 'Без раздела'])
            sheet.merge_cells(start_row=sheet.max_row, end_row=sheet.max_row, start_column=1, end_column=15)
            for cell in sheet[sheet.max_row]:
                cell.fill = PatternFill('solid', fgColor='E9EDF3')
                cell.font = Font(name='Arial', size=10, bold=True)
        g, c = row.get('generatedQuantity'), row.get('customerQuantity')
        delta = None if g is None or c is None else g-c
        review = reviews.get(key) or ({'reason':'none', 'decision':'passed'} if row_state(row,tolerances) == 'matched' else {})
        from .estimate_parameter_comparison import explanation
        parameters = row.get('parameterComparison') or {}
        parameter_note = ('Объём: ' + STATUS[quantity_state(row,tolerances)].lower() + '. ' + explanation(parameters)) if parameters.get('status') in ('mismatch','missing_data') else ''
        sheet.append([row.get('elementGroup'), row.get('code'),row.get('work') or row.get('generatedWork') or row.get('customerWork'),
                      row.get('unit') if c is not None else None,row.get('unit') if g is not None else None,
                      c,g,delta,delta/abs(c) if delta is not None and c else None,STATUS[row_state(row,tolerances)],deviation_reason(row,tolerances),
                      REASONS.get(review.get('reason'),'Не указана'), DECISIONS.get(review.get('decision'),'Не рассмотрено'),
                      row.get('customerVolumeSource'),
                      '\n'.join(filter(None, [row.get('generatedVolumeSource') or row.get('modelReason'), parameter_note]))])
        for column, field in ((6, 'customerCalculation'), (7, 'generatedCalculation')):
            if row.get(field):
                sheet.cell(sheet.max_row, column).comment = Comment(str(row[field]), 'Расчёт объёма')
        for cell in sheet[sheet.max_row]:
            cell.font = Font(name='Arial',size=10)
        for column in (6,7,8):
            sheet.cell(sheet.max_row,column).number_format = '#,##0.#####'
        sheet.cell(sheet.max_row,9).number_format = '0.0%'
    for row in sheet:
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical='top')
            # Source text must remain literal even if it begins with '='.
            if isinstance(cell.value, str):
                cell.data_type = 's'
    for row in (1,4):
        for cell in sheet[row]:
            cell.fill = PatternFill('solid', fgColor='243E61')
            cell.font = Font(name='Arial',size=11,bold=True,color='FFFFFF')
    sheet.row_dimensions[1].height = 28
    sheet.row_dimensions[4].height = 42
    for column,width in enumerate((26,9,55,12,12,18,18,16,12,24,42,28,28,55,55),1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.freeze_panes = 'D5'
    sheet.auto_filter.ref = f'A4:O{sheet.max_row}'
    sheet.print_title_rows = '1:4'
    sheet.page_setup.orientation = 'landscape'
    output = io.BytesIO()
    try:
        book.save(output)
    finally:
        book.close()
    output.seek(0)
    return output


SNAPSHOT = 'Итоговый_отчёт_данные.json'


def _write(target, value):
    import os
    import uuid
    temporary = target.with_name(target.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def load_snapshot(folder):
    path = Path(folder) / SNAPSHOT
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def build(folder):
    """Read finished workbooks. Never rebuild or change an input report."""
    from .comparison_typical import compare_workbooks, NATIVE_FILES
    from .vor_generation.typical_fill import GENERATED_FILENAME, CUSTOMER_FILENAME
    folder = Path(folder)
    pair = next(((folder/a, folder/b) for a,b in ((GENERATED_FILENAME,CUSTOMER_FILENAME),NATIVE_FILES)
                 if (folder/a).is_file() and (folder/b).is_file()), None)
    if pair is None:
        raise ValueError('Сначала сформируйте типовые ВОР для итогового отчёта')
    with formation_cache.session_lock(folder):
        comparison = compare_workbooks(*pair)
        rows = identify([r for r in comparison['rows'] if not r.get('isSeparator')
                         and not r.get('sourceOnly') and not r.get('coveredByAggregate')])
        _write(folder / SNAPSHOT, {'comparisonRows':rows})
        return {'comparisonRows':rows, 'expertReviews':load(folder),
                'reviewReasons':REASONS, 'reviewDecisions':DECISIONS}
