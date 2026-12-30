"""Session-scoped expert decisions, independent of generated calculation caches."""
import hashlib
import json
import re
from pathlib import Path

from .vor_generation import formation_cache

REASONS = {'none': 'Нет ошибки', 'model': 'Ошибка в модели', 'customer': 'Ошибка застройщика',
           'method': 'Различие методики расчёта', 'missing': 'Неполные исходные данные',
           'other': 'Другая причина'}
DECISIONS = {'passed': 'Пройдено', 'correction': 'Требует корректировки'}
FILENAME = 'Решения_экспертизы_ВОР.json'


def identify(rows):
    for row in rows:
        if 'сва' in (row.get('work') or '').lower():
            from .vor_generation.mapping import pile_marks
            customer, model = (pile_marks([row.get(side+'VolumeSource') or '']) for side in ('customer', 'generated'))
            if customer and model and customer != model:
                row['pileMarkDifference'] = f'Марки свай различаются. ВОР — {customer}, IFC — {model}.'
        identity = [row.get(k) for k in ('part', 'section', 'subsection', 'elementGroup', 'code', 'kind',
                                        'generatedWork', 'customerWork', 'generatedSourceRow', 'customerSourceRow',
                                        'unit', 'generatedQuantity', 'customerQuantity', 'parameterComparison')]
        if row.get('sections'):
            identity.append(row['sections'])
        if row.get('sectionPartial'):
            identity.append('sectionPartial')
        if row.get('sectionResourceDifference'):
            identity.append('sectionResourceDifference')
        row['reviewId'] = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:24]
    return rows


def load(folder):
    path = Path(folder) / FILENAME
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def save(folder, row_id, reason, decision, comment=None):
    if reason not in REASONS or decision not in DECISIONS:
        raise ValueError('Выберите причину и решение эксперта из списка')
    if comment is not None and (not isinstance(comment, str) or len(comment) > 10000):
        raise ValueError('Комментарий эксперта должен быть текстом до 10000 символов')
    with formation_cache.vor_lock(folder):
        result = load_snapshot(folder)
        if row_id not in {r['reviewId'] for r in result.get('comparisonRows', [])}:
            raise ValueError('Строка сравнения устарела. Откройте сравнение повторно')
        reviews = load(folder)
        reviews[row_id] = {**reviews.get(row_id, {}), 'reason': reason, 'decision': decision}
        if comment is not None:
            reviews[row_id]['comment'] = comment
        _write(Path(folder) / FILENAME, reviews)
        return reviews[row_id]


STATUS = {'matched':'Совпало', 'copied':'Совпало, скопировано из ВОР проекта', 'tolerance':'В допуске', 'different':'Отклонение', 'resources':'Отличие ресурсов',
          'expert':'Только в расчёте', 'customer':'Только в ВОР проекта', 'empty':'Нет данных',
          'unassigned':'Без разбивки'}
DEFAULT_TOLERANCES = {'concrete':3, 'formwork':3, 'rebar':3, 'pieces':0, 'other':3}


def has_volume(row):
    return any(row.get(key) not in (None, 0) for key in ('generatedQuantity', 'customerQuantity'))


def report_rows(rows):
    parents = {row.get('parentReviewId') for row in rows if has_volume(row) and row.get('parentReviewId')}
    return [row for row in rows if has_volume(row) or (
        (row.get('reviewId') in parents or has_volume(row.get('inlineResource') or {}))
        and row.get('generatedQuantity') is None and row.get('customerQuantity') is None)]


def concrete_difference(resources):
    from .estimate_parameter_comparison import values
    from .vor_generation.mapping import classify_resource
    specs = []
    for side in ('customer', 'generated'):
        group = set()
        for r in resources:
            name = r.get(side + 'Work') or r.get('work') or ''
            if r.get(side + 'Quantity') is None or classify_resource(name) != 'concrete':
                continue
            fields = values('', name)
            spec = ', '.join(prefix + fields[k].replace(', ', ', ' + prefix) for k, prefix in
                             [('concrete', 'В'), ('water', 'W'), ('frost', 'F')] if k in fields)
            group.add(spec or 'марка не указана')
        if not group:
            return ''
        specs.append(' / '.join(sorted(group)))
    if specs[0] == specs[1]:
        return ''
    notes = []
    for r in resources:
        if not (r.get('customerWork') and r.get('generatedWork')):
            continue
        a, b = (values('', r[k]) for k in ('customerWork','generatedWork'))
        if a.get('concrete') and a.get('concrete') == b.get('concrete'):
            for field, label in [('water','W'),('frost','F')]:
                if (field in a) != (field in b):
                    notes.append(f"{label} отсутствует в " + ('ВОР проекта' if field not in a else 'IFC'))
    return f'Бетон по ВОР — {specs[0]}. По IFC — {specs[1]}.' + ''.join(' ' + n + '.' for n in dict.fromkeys(notes))


def inline_single_resources(rows):
    children = {}
    for row in rows:
        if row.get('kind') == 'resource' and row.get('parentReviewId'):
            children.setdefault(row['parentReviewId'], []).append(row)
    removed = set()
    result = []
    for row in rows:
        resources = children.get(row.get('reviewId'), []) if row.get('kind') == 'work' else []
        if resources and row.get('customerQuantity') is not None and row.get('generatedQuantity') is not None:
            # Compare paired resources separately from the work's geometry.
            if (all(any(r.get(side + 'Quantity') for r in resources) for side in ('customer', 'generated'))
                    and any(bool(r.get('customerQuantity')) != bool(r.get('generatedQuantity'))
                            or (r.get('parameterComparison') or {}).get('status') == 'mismatch' for r in resources)):
                row = dict(row, resourceDifference=True)
            difference = concrete_difference(resources)
            if 'Проверить расхождение свойств IFC' in (row.get('generatedVolumeSource') or ''):
                difference = (difference + ' В IFC расходятся характеристики бетона. См. обоснование расчёта.').strip()
            if difference:
                row = dict(row, concreteDifference=difference)
        if len(resources) == 2 and row.get('concreteDifference'):
            # После суммирования сечений две одиночные марки могут остаться под одной работой.
            from .vor_generation.mapping import parse_concrete_grade
            project = next((r for r in resources if r.get('generatedQuantity') is None), None)
            model = next((r for r in resources if r.get('customerQuantity') is None), None)
            if (project and model and project is not model and project.get('unit') == model.get('unit') == row.get('unit')
                    and parse_concrete_grade(project['work']) and parse_concrete_grade(project['work']) == parse_concrete_grade(model['work'])
                    and project['customerQuantity'] == row['customerQuantity'] and model['generatedQuantity'] == row['generatedQuantity']):
                removed.add(project['reviewId'])
                resources = [{**model, **{k:v for k,v in project.items() if k.startswith('customer')}}]
        if len(resources) == 1:
            child = resources[0]
            row = dict(row)
            if not row.get('unit') or row.get('unit') == child.get('unit'):
                for side in ('customer', 'generated'):
                    if row.get(side + 'Quantity') is None and child.get(side + 'Quantity') is not None:
                        row[side + 'Quantity'] = child[side + 'Quantity']
                        row[side + 'Calculation'] = child.get(side + 'Calculation', '')
                        row[side + 'VolumeSource'] = child.get(side + 'VolumeSource', '')
                        row['unit'] = child.get('unit') or row.get('unit')
            name = child.get('work') or child.get('generatedWork') or child.get('customerWork') or ''
            project, model = child.get('customerWork'), child.get('generatedWork')
            if project and model and project.strip() != model.strip():
                name = f'{project} (проект), {model} (расчёт)'
            detail = ''
            if (child.get('unit') != row.get('unit') or
                    any(child.get(side + 'Quantity') != row.get(side + 'Quantity') for side in ('customer', 'generated'))):
                def amount(side):
                    value = child.get(side + 'Quantity')
                    return 'нет данных' if value is None else f'{value:.12g}'.replace('.', ',') + (f' {child["unit"]}' if child.get('unit') else '')
                detail = f' (проект: {amount("customer")}; расчёт: {amount("generated")})'
            row['work'] = f'{row.get("work") or row.get("generatedWork") or row.get("customerWork")}. Ресурс: {name}{detail}'
            row['inlineResource'] = child
            removed.add(child['reviewId'])
        if (row.get('unit') == 'т' and 'арматурных стержней' in (row.get('work') or '').lower()
                and 'Проверьте ' not in (row.get('customerVolumeSource') or '')):
            values = sorted(float(v.replace(',', '.')) for v in re.findall(
                r'(?m)^([0-9]+(?:[.,][0-9]+)?) \[стр\.', row.get('customerCalculation') or ''))
            # Сигнал о возможной путанице кг и т, без изменения исходных объёмов.
            if len(values) >= 3 and values[-2] > 0 and values[-1] >= 100 * values[-2]:
                warning = f'Проверьте сумму ресурсов и единицы арматуры. Значение {values[-1]:g} т как минимум в 100 раз больше остальных слагаемых.'
                row = dict(row, customerVolumeSource=(row.get('customerVolumeSource') or '') + '\n' + warning)
        result.append(row)
    return [row for row in result if row['reviewId'] not in removed]


def quantity_state(row, tolerances):
    import re
    g, c = row.get('generatedQuantity'), row.get('customerQuantity')
    if row.get('architectureComparison') and row.get('status') in ('ifc_quantity_incomplete', 'project_quantity_incomplete'):
        return 'different'
    if g in (None, 0) and c in (None, 0):
        return 'empty'
    if row.get('sectionUnassigned'):
        return 'unassigned'
    if g is None:
        return 'customer'
    if c is None:
        return 'expert'
    name = (row.get('work') or row.get('generatedWork') or row.get('customerWork') or '').lower()
    family = ('pieces' if 'шт' in (row.get('unit') or '').lower() else 'rebar' if re.search('арматур|стержн|каркас', name) else 'formwork' if 'опалуб' in name
              else 'concrete' if 'бетон' in name else 'other')
    difference = abs(g-c)
    if g == c:
        return 'matched'
    return 'tolerance' if c and difference / abs(c)*100 <= tolerances[family] + 1e-10 else 'different'


def _copied_bars(row):
    from .vor_generation.mapping import is_bar_installation
    source = row.get('generatedVolumeSource') or row.get('modelReason') or ''
    work = row.get('parentWork') if row.get('kind') == 'resource' else row.get('work')
    return bool(re.match(r'ВОР (?:заказчика|застройщика|проекта)\b', source.strip(), re.I) and is_bar_installation(work or ''))


def row_state(row, tolerances):
    if row.get('rebarTotalMismatch'):
        return 'different'
    state = quantity_state(row, tolerances)
    if state in ('matched', 'tolerance'):
        if row.get('resourceDifference') or row.get('sectionResourceDifference') or row.get('concreteDifference'):
            return 'resources'
        if ((row.get('parameterComparison') or {}).get('status') in ('mismatch', 'missing_data')
                or row.get('status') == 'group_composition_difference' or row.get('pileMarkDifference')):
            return 'different'
    if state == 'matched' and row.get('sectionPartial'):
        return 'tolerance'
    if state == 'matched' and (row.get('copiedFromVor') or _copied_bars(row)):
        return 'copied'
    return state


def status_label(row, tolerances):
    return STATUS[row_state(row, tolerances)]


def group_difference(row):
    from .comparison_typical import crane_plate_thickness
    from .vor_generation.mapping import thickness_values
    project = row.get('customerElementGroup') or ''
    model = row.get('generatedElementGroup') or ''
    customer = thickness_values(project)
    generated = crane_plate_thickness(model)
    if customer and generated and set(customer) != set(generated):
        def sizes(values):
            return ' и '.join(map(str, values)) + ' мм'
        return f'Толщина плит фундамента под кран в ВОР проекта — {sizes(customer)}, в сопоставленной группе IFC — {sizes(generated)}'
    if project and model and project != model:
        return f'В ВОР проекта группа «{project}», в IFC — «{model}»'
    return 'Различается состав группы'


def deviation_reason(row, tolerances):
    if row.get('architectureComparison') and row.get('status') in ('ifc_quantity_incomplete', 'project_quantity_incomplete'):
        return 'Исходный объём неполон; разность не рассчитана.'
    warning = re.search(r'Проверьте (?:поз\.|сумму ресурсов)[^\n]*', row.get('customerVolumeSource') or '')
    if warning:
        return warning[0]
    if row.get('parentRebarCheck') and quantity_state(row, tolerances) == 'customer':
        return '—'
    state = quantity_state(row, tolerances)
    if 'Работа не является типовой' in str(row.get('generatedVolumeSource') or row.get('customerVolumeSource') or ''):
        return 'Работа не является типовой'
    reasons = [row['pileMarkDifference']] if row.get('pileMarkDifference') else []
    if row.get('concreteDifference'):
        reasons.append(row['concreteDifference'])
    if state == 'unassigned':
        return 'Секция не определена; объёмы не сравниваются'
    if row.get('sectionPartial'):
        reasons.append('Часть элементов группы не распределена по секциям; расчётный объём неполный')
    if row.get('sectionCounterpartUnassigned'):
        reasons.append('На другой стороне есть объёмы без указания секции')
    if state in ('empty','customer','expert'):
        reasons.append({'empty':'Нет данных об объёмах','customer':'Не найдено в IFC модели','expert':'Не найдено в ВОР проекта, есть в IFC модели'}[state])
    elif state == 'different':
        reasons.append('Объём за пределами допуска')
    resource = row.get('inlineResource') or row
    if 'марка в ifc не указана' in str(resource.get('work') or resource.get('generatedWork') or '').lower():
        source = resource.get('generatedVolumeSource') or resource.get('modelReason') or ''
        marker = next((phrase for phrase in ('Возможная марка бетона по проектным документам', 'Марка бетона для этой конструкции не найдена', 'Марка бетона не установлена') if phrase in source), None)
        reasons.append(source[source.index(marker):] if marker else 'Проверка марки бетона по ПОС, ПД и ПЗ не подтверждена; сформируйте ВОР повторно')
    if row.get('status') == 'group_composition_difference':
        reasons.append(row.get('groupDifference') or group_difference(row))
    if row.get('sectionResourceDifference') or (row.get('resourceDifference') and not row.get('concreteDifference')):
        reasons.append('Различается состав или параметры ресурсов')
    parameters = row.get('parameterComparison') or {}
    status = parameters.get('status')
    if status in ('mismatch', 'missing_data'):
        details = [f"{item['label']}: в проекте — {item.get('customer') or 'не указано'}, в расчёте — {item.get('generated') or 'не указано'}"
                   for item in parameters.get('differences', [])]
        details.extend(f"{label}: в проекте — не указано" for label in parameters.get('missingCustomer', []))
        details.extend(f"{label}: в расчёте — не указано" for label in parameters.get('missingGenerated', []))
        reasons.append('Сметные параметры: ' + '; '.join(details) if details else 'Сметные параметры не совпадают или не заполнены')
    if (row.get('groupDifference') or row.get('concreteDifference') or status in ('mismatch','missing_data')) and state in ('matched', 'tolerance'):
        reasons.insert(0, 'Объём совпадает' if state == 'matched' else 'Объём в допуске')
    return '; '.join(reasons) or '—'


def explain_rebar_warnings(folder, rows):
    """Expand saved VOR checks without rerunning the model or changing quantities."""
    from .vor_generation.quantity import prepare_measures
    affected = [row for row in rows if ', по диаметрам ' in (row.get('customerVolumeSource') or '')]
    if not affected:
        return
    path = folder / 'ВОР_заказчика_разбор.json'
    try:
        facts = prepare_measures(json.loads(path.read_text(encoding='utf-8')).get('facts') or [])
    except (OSError, ValueError):
        facts = []

    from .vor_generation.documents import rebar_warning
    checks = {}
    for i, fact in enumerate(facts):
        declared, total = fact.get('volume_now'), fact.get('diameter_total')
        if not fact.get('has_diameters') or declared is None or total is None:
            continue
        old = f"Проверьте поз. {fact.get('pos')} на стр. {fact.get('page')}. Указано {declared:g} т, по диаметрам {total:g} т."
        checks.setdefault(old, set()).add(rebar_warning(facts, i))
    for row in affected:
        source = row['customerVolumeSource']
        if row.get('kind') == 'resource':
            # Legacy workbooks repeat a whole-group warning on every diameter.
            row['customerVolumeSource'] = re.sub(
                r'Проверьте поз\. \S+ на стр\. \S+\. Указано \S+ т, по диаметрам \S+ т\.',
                '', source).rstrip()
            continue
        for old, messages in checks.items():
            if old in source and len(messages) == 1:
                source = source.replace(old, next(iter(messages)))
        amount = row.get('customerQuantity')
        if amount is not None and 'По диаметрам ' in source:
            label = f'{amount:.12g}'.replace('.', ',')
            source += f' В объёме работы {label} т учтена сумма по диаметрам.'
        row['customerVolumeSource'] = source


def template_outline(rows):
    """Collect missing operations once per template subsection, before UI filters."""
    from .vor_generation.rates import norm, category
    from .vor_generation.mapping import stair_component
    from collections import defaultdict
    works = defaultdict(list)
    used = set()
    from .vor_generation.template import parse_template
    paths = []
    parking = section = ''
    for r in parse_template():
        if r.kind == 'work':
            path = tuple(paths[-1])
            component = stair_component(r.name) or component
            works[path].append((r, component))
            continue
        if r.kind not in ('part', 'section', 'subsection'):
            continue
        if r.kind == 'part' and r.part == 'parking':
            parking = r.number
        if r.kind == 'section':
            section = r.number
        elif r.kind == 'part' and not (parking and r.number != parking):
            section = ''
        part = ' / '.join(filter(None, (parking if r.part_text != parking else '', r.part_text)))
        component = None
        paths.append([part, section, r.subsection or ''])
    for row in rows:
        if row.get('kind') != 'work':
            continue
        path = group_key(row)[:3]
        for field in ('work', 'generatedWork', 'customerWork'):
            name = norm(row.get(field)).split('ресурс:', 1)[0].split(' · ', 1)[0].rstrip('.; ')
            if not name:
                continue
            component = stair_component(name) or stair_component(group_key(row)[3])
            candidates = [r for r, comp in works.get(path, ()) if not component or not comp or comp == component]
            matches = [r for r in candidates if norm(r.name).rstrip('.') == name]
            if not matches and category(name) not in ('other', 'count', 'volume', 'hydro_area'):
                matches = [r for r in candidates if category(r.name) == category(name)]
            if len(matches) == 1:
                used.add(matches[0].index)
    missing = [dict(part=part, section=section, subsection=sub, code=r.number, work=r.name,
                    unit=r.unit, kind='work', templateOnly=True, reviewId=f'template-{r.index}',
                    generatedQuantity=None, customerQuantity=None)
               for (part, section, sub), items in works.items() for r, _ in items if r.index not in used]
    return paths, missing


def export(folder, row_ids, tolerances, show_empty=False):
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
    with formation_cache.vor_lock(folder):
        result = load_snapshot(folder)
        rows = {r['reviewId']:r for r in result.get('comparisonRows', [])}
        if show_empty:
            rows.update((r['reviewId'], r) for r in result.get('emptyWorks', []))
        if any(key not in rows for key in row_ids):
            raise ValueError('Сравнение устарело. Откройте его повторно')
        reviews = load(folder)
    book = Workbook()
    sheet = book.active
    sheet.title = 'Сравнение ВОР'
    sheet.sheet_view.showGridLines = False
    sheet.append(['Сравнение ВОР: проект → расчёт'])
    sheet.merge_cells('A1:O1')
    labels = {'concrete':'Бетон','formwork':'Опалубка','rebar':'Арматура','pieces':'Штучные','other':'Прочее'}
    sheet.append(['Допуски: ' + '; '.join(f'{labels[k]} {v:g}%' for k,v in tolerances.items())])
    sheet.merge_cells('A2:O2')
    sheet.append(['Разность = расчёт − проект. Выгружены строки по текущим фильтрам окна.'])
    sheet.merge_cells('A3:O3')
    headers = ['Секции','№ п/п','Позиция типового ВОР','Ед. проекта','Ед. расчёта',
               'Объём проекта','Расчётный объём','Δ абс.','Δ, %','Статус','Причина отклонения','Комментарий эксперта',
               'Решение эксперта','Обоснование проекта','Обоснование расчёта']
    sheet.append(headers)
    selected = set(row_ids)
    allowed = {row['reviewId'] for row in report_rows(rows.values())}
    row_ids = [key for key in rows if key in selected and (key in allowed or rows[key].get('templateOnly'))]
    scope = ('', '', '', '')
    groups = {tuple(path): [] for path in result.get('templateOutline', [])} if show_empty else {}
    for key in row_ids:
        groups.setdefault(group_key(rows[key])[:3], []).append(key)
    for path, key in ((path, key) for path, keys in groups.items() for key in (keys or [None])):
        row = rows.get(key)
        hierarchy = group_key(row) if row else (*path, '')
        changed = next((i for i, (before, after) in enumerate(zip(scope, hierarchy)) if before != after), len(hierarchy))
        for level in range(changed, len(hierarchy)):
            if not hierarchy[level] or (level == 1 and hierarchy[1] == scope[1] and ' / ' in hierarchy[0]):
                continue
            sheet.append([hierarchy[level]])
            sheet.merge_cells(start_row=sheet.max_row, end_row=sheet.max_row, start_column=1, end_column=15)
            for cell in sheet[sheet.max_row]:
                cell.fill = PatternFill('solid', fgColor=('173955', 'B5D3EC', 'DCEBFA', 'F6F7F9')[level])
                cell.font = Font(name='Arial', size=10, bold=level != 3, color='FFFFFF' if level == 0 else '173955')
        scope = hierarchy
        if not row:
            continue
        if row.get('templateOnly'):
            sheet.append([None, row['code'], row['work'], None, None, None, None, None, None, STATUS['empty']])
            continue
        g, c = row.get('generatedQuantity'), row.get('customerQuantity')
        delta = None if g is None or c is None or row.get('sectionUnassigned') else g-c
        review = reviews.get(key) or ({'reason':'none', 'decision':'passed'} if row_state(row,tolerances) in ('matched', 'copied') else {})
        from .estimate_parameter_comparison import explanation
        parameters = row.get('parameterComparison') or {}
        parameter_note = ('Объём: ' + STATUS[quantity_state(row,tolerances)].lower() + '. ' + explanation(parameters)) if parameters.get('status') in ('mismatch','missing_data') else ''
        sheet.append([row.get('sections', 'Все секции'), row.get('displayCode', row.get('code')),row.get('work') or row.get('generatedWork') or row.get('customerWork'),
                      row.get('unit') if c is not None else None,row.get('unit') if g is not None else None,
                      c,g,delta,delta/abs(c) if delta is not None and c else None,status_label(row,tolerances),deviation_reason(row,tolerances),
                      review.get('comment', REASONS.get(review.get('reason'), '') if review.get('reason') != 'none' else ''), DECISIONS.get(review.get('decision'),'Не рассмотрено'),
                      row.get('customerVolumeSource'),
                      '\n'.join(filter(None, [row.get('generatedVolumeSource') or row.get('modelReason'), (row.get('inlineResource') or {}).get('generatedVolumeSource'), parameter_note]))])
        if row.get('displayGroup') != row.get('elementGroup') and row.get('elementGroup'):
            sheet.cell(sheet.max_row, 3).comment = Comment('Группа в исходных данных: ' + row['elementGroup'], 'Источник')
        for column, field in ((6, 'customerCalculation'), (7, 'generatedCalculation')):
            if row.get(field):
                sheet.cell(sheet.max_row, column).comment = Comment(str(row[field]), 'Расчёт объёма')
        for cell in sheet[sheet.max_row]:
            cell.font = Font(name='Arial',size=10)
        volume_color = '198754' if quantity_state(row,tolerances) in ('matched','tolerance') else 'B42318'
        for column in (6,7,8,9):
            sheet.cell(sheet.max_row,column).font = Font(name='Arial',size=10,color=volume_color)
        for column in (6,7,8):
            sheet.cell(sheet.max_row,column).number_format = '#,##0.#####'
        sheet.cell(sheet.max_row,9).number_format = '0.0%'
    for row in sheet:
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical='top')
            # Source text must remain literal even if it begins with '='.
            if isinstance(cell.value, str):
                cell.value = re.sub(r'ВОР (?:заказчика|застройщика)', 'ВОР проекта', cell.value, flags=re.I)
                cell.data_type = 's'
            if cell.comment:
                cell.comment.text = re.sub(r'ВОР (?:заказчика|застройщика)', 'ВОР проекта', cell.comment.text, flags=re.I)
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
    if result.get('warnings'):
        checks = book.create_sheet('Проверки')
        checks.column_dimensions['A'].width = 125
        for warning in result['warnings']:
            checks.append([warning])
    output = io.BytesIO()
    from .workbook_notes import move_notes
    move_notes(book)
    try:
        from .vor_generation.workbook import save_vor
        save_vor(book, output)
    finally:
        book.close()
    output.seek(0)
    return output


SNAPSHOT = 'Итоговый_отчёт_данные.json'
SECTION_SNAPSHOT = 'Итоговый_отчёт_секции.json'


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


EXPLANATION = ('Сравнение: часть здания → раздел → подраздел → объект → номер подпункта. '
               'Разность = расчёт − проект; процент — относительно объёма проекта. '
               'Точное равенство объёмов — «Совпало», расхождение в пределах процентного допуска — «В допуске», включая оценочные объёмы. '
               'Различия сметных параметров и состава группы проверяются отдельно. '
               'Строки без ненулевых объёмов считаются пустыми.')


def prepare_rows(rows):
    """Keep template operation order across all source scopes of the displayed object."""
    from collections import OrderedDict
    import re
    tree = OrderedDict()
    # A workbook boundary resets parking context. It is not a building part.
    original = [dict(r, part='') if r.get('part') == 'Часть здания: не указана в исходном ВОР'
                and r.get('section') else r for r in rows]
    def has_data(row):
        return (not {'generatedQuantity', 'customerQuantity'} <= row.keys()
                or row.get('generatedQuantity') not in (None, 0) or row.get('customerQuantity') not in (None, 0)
                or any((row.get(field) or {}).get('code') for field in ('generatedRates', 'customerRates', 'rates')))
    fields = ('part', 'section', 'subsection', 'elementGroup', 'sections')
    active_parents = {(tuple(row.get(k) or '' for k in fields), str(row.get('code') or '').replace(',', '.').split('.')[0])
                      for row in original if row.get('kind') == 'resource' and has_data(row)}
    rows = [r for r in original if not (r.get('isSeparator') or r.get('sourceOnly') or r.get('coveredByAggregate'))
            and (has_data(r) or (r.get('kind') == 'work' and
                 (tuple(r.get(k) or '' for k in fields), str(r.get('code') or '')) in active_parents))]
    # Keep material rows under the aggregate that already covers their work.
    totals = {(tuple(r.get('generatedSourceRows') or ()), tuple(r.get('customerSourceRows') or ())): r
              for r in rows if r.get('isAggregate') and r.get('kind') == 'work'}
    covered = {}
    for work in original:
        if work.get('coveredByAggregate') and work.get('kind') == 'work':
            ids = (tuple(work.get('aggregateGeneratedSourceRows') or ()),
                   tuple(work.get('aggregateCustomerSourceRows') or ()))
            if any(ids) and ids in totals:
                covered[(tuple(work.get(k) or '' for k in fields), str(work.get('code')))] = totals[ids]
    if covered:
        rows = [dict(r) for r in rows]
        for child in rows:
            if child.get('kind') != 'resource':
                continue
            code = str(child.get('code')).replace(',', '.').partition('.')
            owner = covered.get((tuple(child.get(k) or '' for k in fields), code[0]))
            if owner:
                child.update({k:owner.get(k) for k in fields})
                child.update(code=f"{owner['code']}.{code[2]}", parentWork=owner['work'],
                             aggregateResource=True)
    restore_parent_works(rows, original)
    display_groups(rows)
    separate_disputed_bars(rows)
    rows = merge_duplicate_works(rows)
    align_construction_headings(rows)
    from .vor_generation import template, mapping
    from .vor_generation.rates import category, norm
    template_works = [r for r in template.parse_template() if r.kind == 'work']
    stair_components = {}
    current_scope, component = None, None
    for r in template_works:
        scope = (r.part, r.section, r.subsection)
        if scope != current_scope:
            current_scope, component = scope, None
        component = mapping.stair_component(r.name) or component
        stair_components[r.index] = component
    fields = ('part','section','subsection','elementGroup')
    owners = {}
    for r in rows:
        if r.get('kind') == 'work' and re.fullmatch(r'\d+', str(r.get('code') or '')):
            owners.setdefault((tuple(r.get(k) or '' for k in fields), str(r.get('code'))), []).append(r)
    beam_priority = {'formwork': 0, 'rebar': 1, 'concrete': 2}

    def work_order(row):
        code = tuple(int(n) for n in re.findall(r'\d+', str(row.get('code') or ''))) or (float('inf'),)
        scope = tuple(row.get(k) or '' for k in fields)
        candidates_for_owner = owners.get((scope, str(code[0])), [])
        parent_name = norm(row.get('parentWork') or '')
        matching_owners = [r for r in candidates_for_owner if norm((r.get('work') or '').split('; Ресурс:', 1)[0]) == parent_name]
        owner = row if row.get('kind') == 'work' else (matching_owners[0] if len(matching_owners) == 1
                                                       else candidates_for_owner[0] if len(candidates_for_owner) == 1 else None)
        name = ((owner or {}).get('work') or (owner or {}).get('generatedWork') or (owner or {}).get('customerWork')
                or row.get('parentWork') or row.get('work') or row.get('generatedWork') or row.get('customerWork') or '')
        name = name.split('; Ресурс:', 1)[0]
        kind = mapping.detect_kind(row.get('subsection')) or mapping.detect_kind(row.get('displayGroup'))
        if kind == 'beam':
            return beam_priority.get(mapping.classify_work(name), 3), code[0], scope, code[1:]
        kind = 'foundation_slab' if kind == 'crane_foundation' else kind
        part = mapping.detect_part(row.get('part'))
        candidates = [r for r in template_works if r.element_kind == kind and (not part or r.part == part)]
        component = mapping.stair_component(row.get('displayGroup') or '') if kind == 'stair' else None
        if component in ('flight', 'landing'):
            candidates = [r for r in candidates if stair_components.get(r.index) == component]
        exact = [r.index for r in candidates if norm(r.name) == norm(name)]
        operation = category(name)
        matching = [r.index for r in candidates if operation != 'other' and category(r.name) == operation
                    and mapping.stair_component(r.name) == mapping.stair_component(name)]
        family = mapping.classify_work(name)
        related = [r.index for r in candidates if family in ('concrete', 'rebar', 'embedded', 'formwork')
                   and mapping.classify_work(r.name) == family]
        rank = min(exact or matching or related, default=float('inf'))
        return rank, code[0], scope, code[1:]
    for row in rows:
        branch = tree
        for field in ('part','section','subsection'):
            branch = branch.setdefault(row.get(field) or '', OrderedDict())
        branch.setdefault(row['displayGroup'], []).append(row)
    def beam_order(group):
        # Empty template positions with rates must not determine the visible group order.
        for row in group:
            if row.get('customerQuantity') or row.get('generatedQuantity'):
                return work_order(row)[0]
        return 4

    def walk(branch, depth=0):
        for key, value in branch.items():
            if isinstance(value, list):
                yield from sorted(value, key=work_order)
            elif depth == 2 and mapping.detect_kind(key) == 'foundation_slab':
                def foundation_order(title):
                    if title == 'Фундаментная плита · бетонная подготовка':
                        return 0
                    if title.startswith('Плита по грунту'):
                        return 3
                    if title.startswith('Перепад фундаментной плиты'):
                        return 2
                    return 1
                for title in sorted(value, key=foundation_order):
                    yield from sorted(value[title], key=work_order)
            elif depth == 2 and mapping.detect_kind(key) == 'beam':
                groups = [sorted(group, key=work_order) for group in value.values()]
                for group in sorted(groups, key=beam_order):
                    yield from group
            else:
                yield from walk(value, depth + 1)
    # Unassigned IFC geometry does not reduce tonnes copied from a VOR section.
    result = [dict(row, sectionPartial=False) if row.get('sectionPartial') and _copied_bars(row)
              else row for row in walk(tree)]
    from .comparison_typical import norm as normalize_name
    section_parents = {(tuple(row.get(k) or '' for k in fields), str(row.get('code'))): row
                       for row in result if row.get('kind') == 'work' and row.get('sectionPartial')}
    for row in result:
        match = re.fullmatch(r'(\d+)[.,]\d+', str(row.get('code') or ''))
        if row.get('kind') != 'resource' or not match:
            continue
        parent = section_parents.get((tuple(row.get(k) or '' for k in fields), match[1]))
        if not parent:
            continue
        g, c = row.get('generatedQuantity'), row.get('customerQuantity')
        if (g is None) != (c is None) and (g or c):
            parent['sectionResourceDifference'] = True
        elif g is not None and c is not None:
            names = [normalize_name(row.get(key)) for key in ('generatedWork', 'customerWork')]
            if (all(names) and names[0] != names[1]) or (row.get('parameterComparison') or {}).get('status') in ('mismatch', 'missing_data'):
                parent['sectionResourceDifference'] = True
    result = identify(result)
    parents = {}
    for row in result:
        code = str(row.get('code') or '')
        source = tuple(row.get(k) or '' for k in (*fields, 'sections'))
        if re.fullmatch(r'\d+', code):
            parents[source, code] = row['reviewId']
        elif re.fullmatch(r'\d+[.,]\d+', code) and (row.get('kind') == 'resource' or not row.get('isAggregate')):
            # Saved section rows may still point to a different section's work.
            row.pop('parentReviewId', None)
            parent = parents.get((source, re.split(r'[.,]', code)[0]))
            if parent:
                row['parentReviewId'] = parent
    return number_rows(result)


def number_rows(rows):
    """Number visible works within each group and section, keeping source codes intact."""
    from collections import Counter
    works, resources = Counter(), Counter()
    parents = {}
    for row in rows:
        key = group_key(row), row.get('sections')
        owner = row.get('parentReviewId')
        if owner in parents:
            resources[owner] += 1
            row['displayCode'] = f'{parents[owner]}.{resources[owner]}'
        else:
            works[key] += 1
            row['displayCode'] = str(works[key])
            parents[row['reviewId']] = row['displayCode']
    return rows


def prepare_architecture_rows(rows):
    """Number template works and their resources within each construction group."""
    from collections import OrderedDict
    import re
    from .architecture.typical_reference import rows as reference_rows
    reference = reference_rows()
    groups = OrderedDict()
    for row in rows:
        if row.get('isSeparator') or row.get('coveredByAggregate'):
            continue
        key = tuple(row.get(field) or '' for field in ('part', 'section', 'subsection', 'elementGroup', 'sections'))
        groups.setdefault(key, []).append(dict(row))
    result, links = [], []
    for members in groups.values():
        members.sort(key=lambda row: row.get('architectureReferenceId') or float('inf'))
        displayed, resources, parents = [], {}, {}
        for row in members:
            ref_id = row.get('architectureReferenceId')
            ref_index = ref_id - 1 if isinstance(ref_id, int) and 1 <= ref_id <= len(reference) else None
            owner = None
            if ref_index is not None and 'Работа добавлена в подраздел' not in str(row.get('reason') or ''):
                cursor = ref_index
                while cursor >= 0 and reference[cursor]['subsection'] == reference[ref_index]['subsection']:
                    number = str(reference[cursor].get('number') or '')
                    if re.fullmatch(r'\d+', number):
                        if cursor < ref_index:
                            owner = cursor
                        break
                    cursor -= 1
            if owner is not None:
                if owner not in parents:
                    parent = dict(row, architectureReferenceId=owner + 1, code=str(reference[owner]['number']),
                        work=reference[owner]['name'], generatedWork='', customerWork='',
                        generatedQuantity=None, customerQuantity=None, difference=None, differencePercent=None,
                        generatedSourceRow=None, customerSourceRow=None, kind='work', status='no_quantity',
                        isDifferent=False, generatedVolumeSource='', customerVolumeSource='',
                        generatedCalculation='', customerCalculation='', generatedRates={}, customerRates={},
                        reason='', modelReason='', comments='', isAggregate=False,
                        generatedSourceRows=[], customerSourceRows=[],
                        parameterComparison={'status': 'not_applicable', 'differences': []})
                    displayed.append(parent)
                    parents[owner] = parent
                row['kind'] = 'resource'
                row['_architecture_owner'] = owner
            else:
                row['kind'] = 'work'
                if ref_index is not None:
                    parents.setdefault(ref_index, row)
            displayed.append(row)
        work = 0
        for row in displayed:
            if row['kind'] == 'resource':
                parent = parents[row.pop('_architecture_owner')]
                parent_number = parent['displayCode']
                resources[parent_number] = resources.get(parent_number, 0) + 1
                row['displayCode'] = f"{parent_number}.{resources[parent_number]}"
                links.append((row, parent))
            else:
                work += 1
                row['displayCode'] = str(work)
            row['displayGroup'] = row.get('elementGroup') or ''
            result.append(row)
    identify(result)
    for row, parent in links:
        row['parentReviewId'] = parent['reviewId']
    return result


def separate_disputed_bars(rows):
    """Keep the original floor before combining bars of equal wall thickness."""
    from .vor_generation import mapping
    from .vor_generation.source_totals import wall_band

    fields = ('part', 'section', 'subsection', 'elementGroup', 'sections')
    owners = {}
    for r in rows:
        if r.get('kind') == 'work' and r.get('displayGroup', '').startswith('Стены толщиной'):
            owners.setdefault((tuple(r.get(k) or '' for k in fields), str(r.get('code'))), []).append(r)
    # Keep disputed reinforcement and its diameters together without splitting other works by floor.
    disputed = {}
    for key, works in owners.items():
        if len(works) != 1:
            continue
        work = works[0]
        heading = work['displayGroup']
        note = work.get('customerVolumeSource') or ''
        if not (heading.startswith('Стены толщиной') and 'по диаметрам' in note.lower()
                and mapping.is_bar_installation(work.get('work') or work.get('customerWork') or '')):
            continue
        context = work.get('elementGroup') or ''
        floors = set(re.findall(r'\bстены\s+(\d+)(?:-?го)?\s+этажа\b', context, re.I))
        if len(floors) == 1:
            exact = re.fullmatch(r'Стены толщиной (\d+) мм', heading, re.I)
            if exact:
                heading = wall_band(int(exact[1]))
            floor = floors.pop()
            disputed[key] = heading.replace('Стены ', f'Стены {floor}-го этажа ', 1)
    if disputed:
        for row in rows:
            key = (tuple(row.get(k) or '' for k in fields), re.split(r'[.,]', str(row.get('code')))[0])
            if key in disputed:
                row['displayGroup'] = disputed[key]


def merge_duplicate_works(rows):
    """Sum identical works and resources within the same displayed group."""
    import re
    from .comparison_typical import norm
    def scope(row):
        return tuple(row.get(k) or '' for k in ('part', 'section', 'subsection', 'sections')) + (row.get('displayGroup', row.get('elementGroup')) or '',)
    def source_scope(row):
        return tuple(row.get(k) or '' for k in ('part', 'section', 'subsection', 'elementGroup', 'sections'))
    def key(row):
        return (scope(row), norm(row.get('work')), norm(row.get('generatedWork')), norm(row.get('customerWork')),
               norm(row.get('unit')), json.dumps(row.get('parameterComparison'), ensure_ascii=False, sort_keys=True),
               row.get('status') in ('group_composition_difference', 'quantity_estimate'),
               row.get('generatedQuantity') is None, row.get('customerQuantity') is None)
    def add(target, row):
        for side in ('generated', 'customer'):
            field = side + 'Quantity'
            if target.get(field) is not None:
                target[field] = round(target[field] + row[field], 8)
            for suffix in ('Calculation', 'VolumeSource'):
                field = side + suffix
                target[field] = '\n'.join(filter(None, dict.fromkeys((target.get(field), row.get(field)))))
        target['generatedSourceRow'] = str(target.get('generatedSourceRow') or '') + ',' + str(row.get('generatedSourceRow') or '')
        target['customerSourceRow'] = str(target.get('customerSourceRow') or '') + ',' + str(row.get('customerSourceRow') or '')
        g, c = target.get('generatedQuantity'), target.get('customerQuantity')
        target['difference'] = None if g is None or c is None else round(c-g, 8)
        target['differencePercent'] = None if g in (None, 0) or c is None else (c-g)/abs(g)*100
    result, merged, aliases = [], {}, {}
    for source in rows:
        row = dict(source)
        code = str(row.get('code') or '')
        eligible = (row.get('kind') == 'work' and re.fullmatch(r'\d+', code) and row.get('work')
                    and not row.get('isAggregate') and row.get('status') not in ('ifc_quantity_incomplete', 'project_quantity_incomplete'))
        if eligible and key(row) in merged:
            target = merged[key(row)]
            add(target, row)
            # A work number may recur in separate source groups of the same displayed object.
            aliases[(source_scope(row), code)] = target
            aliases[(source_scope(target), str(target['code']))] = target
        else:
            result.append(row)
            if eligible:
                merged[key(row)] = row
    resources, numbers, output = {}, {}, []
    for row in result:
        match = re.fullmatch(r'(\d+)[.,]\d+', str(row.get('code') or ''))
        if row.get('kind') != 'resource' or not match:
            output.append(row)
            continue
        target = aliases.get((source_scope(row), match[1]))
        if target is None and not row.get('aggregateResource'):
            output.append(row)
            continue
        owner = str(target['code']) if target else match[1]
        if target and row.get('elementGroup') != target.get('elementGroup'):
            row['sourceElementGroup'] = row.get('elementGroup')
            row['elementGroup'] = target.get('elementGroup')
        owner_key = (source_scope(row), owner)
        resource_key = (owner_key, key(row))
        if resource_key in resources and not row.get('isAggregate') and row.get('status') not in ('ifc_quantity_incomplete', 'project_quantity_incomplete'):
            add(resources[resource_key], row)
            continue
        numbers[owner_key] = numbers.get(owner_key, 0) + 1
        row['code'] = f'{owner}.{numbers[owner_key]}'
        resources[resource_key] = row
        output.append(row)
    return output


def group_key(row):
    return tuple(row.get(k) or '' for k in ('part', 'section', 'subsection')) + (row.get('displayGroup', row.get('elementGroup')) or '',)




def restore_parent_works(rows, original):
    """Aggregation may replace a concrete work with grade resources; keep their owner."""
    import re
    from .vor_generation.mapping import classify_work
    fields = ('part','section','subsection','elementGroup')
    def key(row, code):
        return tuple(row.get(k) or '' for k in fields) + (code,)
    owners = {key(r,str(r.get('code'))):r for r in original if r.get('kind')=='work'}
    present = {key(r,str(r.get('code'))) for r in rows if r.get('kind')=='work'}
    missing = {}
    for row in rows:
        match = re.fullmatch(r'(\d+)[.,]\d+', str(row.get('code') or ''))
        if row.get('kind')!='resource' or not match or not row.get('parentWork'):
            continue
        owner = key(row,match[1])
        if owner not in present:
            missing.setdefault(owner, []).append(row)
    for owner, children in missing.items():
        source = children[0]
        parent = dict(owners.get(owner, source), code=owner[-1], kind='work', work=source['parentWork'], parentWork='')
        for flag in ('coveredByAggregate','sourceOnly','isAggregate','parentReviewId','reviewId'):
            parent.pop(flag, None)
        additive = classify_work(parent['work']) in ('concrete','rebar','embedded')
        for side in ('generated','customer'):
            values = [child.get(side+'Quantity') for child in children]
            compatible = all(child.get('unit')==parent.get('unit') for child in children)
            complete = additive and compatible and all(value is not None for value in values)
            parent[side+'Quantity'] = sum(values) if complete else None
            parent[side+'Work'] = parent['work']
            parent[side+'Calculation'] = ' + '.join(f'{v:g}' for v in values) + f' = {sum(values):g}' if complete else ''
            parent[side+'VolumeSource'] = 'Сумма объёмов ресурсов этой работы в группе' if complete else ''
        rows.append(parent)


def display_groups(rows):
    """Keep source scopes for provenance; display construction names as headings."""
    import re
    from .vor_generation import mapping
    titles = {'foundation_slab':'Фундаментная плита', 'crane_foundation':'Фундамент под башенный кран',
              'wall':'Стены', 'slab':'Плиты перекрытия', 'column':'Колонны, пилоны',
              'stair':'Лестницы', 'beam':'Балки', 'pile':'Сваи', 'precast_vent':'Вентиляционные блоки'}
    candidates = {}
    def scope(row, kind):
        return tuple(row.get(k) or '' for k in ('part','section','subsection')) + (kind,)
    for row in rows:
        original = row.get('elementGroup') or ''
        shared = re.split(r'\s+—\s+общий объ[её]м армирования по ВОР (?:заказчика|застройщика):', original, flags=re.I)
        name = shared[0]
        if len(shared) > 1 and name.startswith('Конструкции') and shared[1].strip():
            name = re.sub(r'^\d+\.\s*', '', shared[1].strip())
        if len(shared) == 1 and ' / ' in original:
            parts = original.split(' / ')
            tail = parts[-1].strip()
            works = [str(row.get(k) or '').strip() for k in ('work','generatedWork','customerWork')]
            # A material's name cannot become the construction it belongs to.
            if any(work and tail.endswith(work) for work in works):
                kind = mapping.detect_kind(row.get('subsection')) or mapping.detect_kind(' / '.join(parts[:-1]))
                name = titles.get(kind) or (parts[-2] if len(parts)>1 else '')
            else:
                name = tail
            name = re.sub(r'^\d+(?:\.\d+)*\.?\s*', '', name).strip()
            if 'ведомост' in name.lower():
                name = 'Прочие конструкции'
        if re.fullmatch(r'(?:\d+\.\s*)?фундаменты башенных кранов', name, re.I) and 'фундаментн' in (row.get('subsection') or '').lower():
            name = 'Фундаментная плита'
        name = re.sub(r'\s+толщиной\s*[—–…-]\s*мм\b', '', name)
        name = re.sub(r'\s+сечением\s+[—–…-]\s*мм\b', '', name)
        if re.fullmatch(r'\d+\.\s*фундаменты', name, re.I):
            name = 'Фундаменты'
        if 'профнастил' in original.lower() and 'перекрыти' in original.lower():
            name = re.split(r',?\s+в том числе', original.split(' / ')[-1], flags=re.I)[0].strip()
        if re.match(r'Армирование — металлическая лестница\b', name, re.I):
            name = name.split(' — ', 1)[1]
        if 'фундаментная плита' in (row.get('subsection') or '').lower():
            step = re.fullmatch(r'Перепад\d*:Перепад \(толщина по IFC: (\d+) мм\)', name, re.I)
            if step:
                name = f'Перепад фундаментной плиты · размер по IFC {step[1]} мм'
        name = mapping.common_heading(name)
        kind = mapping.detect_kind(name)
        if kind in titles and '_' in name:
            thickness = re.search(r'толщина(?: по IFC)?:\s*(\d+)\s*мм', name, re.I)
            if thickness:
                name = titles[kind] + ' толщиной ' + thickness[1] + ' мм'
        if kind in ('crane_foundation','foundation_slab') and len(shared)>1:
            name = re.sub(r'\s+сечением.*$', '', name)
        row['displayGroup'] = name
        if (len(shared)==1 and ' / ' not in original and re.search(r'толщиной\s+\d', name)
                and not re.search(r'под (?:лифт|оборудован)', name, re.I)):
            candidates.setdefault(scope(row, kind), set()).add(name)
    for row in rows:
        name = row['displayGroup']
        kind = mapping.detect_kind(name)
        source_kind = mapping.detect_kind(row.get('elementGroup') or '')
        if name == titles['foundation_slab'] and source_kind == 'crane_foundation':
            kind = source_kind
        choices = candidates.get(scope(row, kind), set())
        if kind in ('crane_foundation','foundation_slab') and name in (titles[kind], titles['foundation_slab']) and len(choices)==1:
            row['displayGroup'] = next(iter(choices))


def align_construction_headings(rows):
    """Share headings after quantity aggregation, keeping each work's source and resources."""
    from collections import defaultdict
    from .vor_generation import mapping
    from .vor_generation.source_totals import wall_band

    foundations = defaultdict(set)
    preparations = []
    for row in rows:
        name = row['displayGroup']
        wall = re.fullmatch(r'Стены толщиной (\d+) мм', name, re.I)
        if wall:
            row['displayGroup'] = wall_band(int(wall[1]))
            continue
        kind = 'ground_slab' if name.startswith('Плита по грунту') else mapping.detect_kind(name)
        if kind not in ('foundation_slab', 'crane_foundation', 'ground_slab'):
            continue
        key = (*group_key(row)[:3], row.get('sections'), kind)
        if name.endswith(' · бетонная подготовка') or name == 'Плита по грунту':
            preparations.append((row, key))
        elif ' · ' not in name and not re.search(r'под (?:лифт|оборудован)', name, re.I):
            foundations[key].add(name)
    for row, key in preparations:
        choices = foundations[key]
        if len(choices) == 1:
            row['displayGroup'] = next(iter(choices))


def object_sections(folder, extra_sections=()):
    """The current report covers every section of the input model."""
    from . import vor_comparison as vc
    import re
    raw = vc._find_session_dir(str(folder), 'IFC_исходные_параметры.json')
    numbers = set()
    for label in extra_sections:
        match = re.fullmatch(r'Секция\s+(\d+)', label)
        if match:
            numbers.add(int(match[1]))
    if raw:
        from types import SimpleNamespace
        from .vor_generation.section_reports import model_section, model_section_properties
        data = json.loads(Path(raw).read_text(encoding='utf-8'))
        for row in data:
            values = model_section_properties(row)
            label = model_section(SimpleNamespace(model_section='', model_section_values=values, storey=row.get('Этаж', '')))
            if label:
                numbers.add(int(re.search(r'\d+', label)[0]))
    source_rows, _ = vc._load_vor_rows(str(folder))
    for row in source_rows:
        for key in ('section', 'block', 'construction', 'source_context'):
            text = str(row.get(key) or '')
            for match in re.finditer(r'секци[яиюй]\s*(?:№|N)?\s*(\d+)(?:\s*[-–—]\s*(\d+))?', text, re.I):
                start, end = int(match[1]), int(match[2] or match[1])
                if 0 < start <= end <= 1000:
                    numbers.update(range(start, end + 1))
    if len(numbers) == 1:
        return f'Секция {next(iter(numbers))}'
    if numbers:
        ordered = sorted(numbers)
        suffix = f'{ordered[0]}–{ordered[-1]}' if ordered == list(range(ordered[0], ordered[-1]+1)) else ', '.join(map(str, ordered))
        return 'Секции ' + suffix
    return 'Все секции'


def summarize(rows, tolerances=None):
    from collections import Counter
    tolerances = tolerances or DEFAULT_TOLERANCES
    counts = Counter(row_state(row,tolerances) for row in rows)
    return {'total':len(rows), 'counts':{key:counts[key] for key in STATUS}, 'labels':STATUS,
            'tolerances':tolerances, 'explanation':EXPLANATION,
            'filled_ours':sum(row.get('generatedQuantity') not in (None, 0) for row in rows),
            'filled_vor':sum(row.get('customerQuantity') not in (None, 0) for row in rows),
            'filled_both':sum(row.get('generatedQuantity') not in (None, 0) and row.get('customerQuantity') not in (None, 0) for row in rows)}


def prepared_report(folder):
    """Read the last completed report with the current expert decisions."""
    try:
        snapshot = load_snapshot(folder)
        if snapshot.get('formationDigest') != formation_cache.digest(Path(folder) / formation_cache.CACHE_FILENAME):
            return None
    except (OSError, ValueError):
        return None
    if not snapshot.get('summary'):
        return None
    rows = snapshot['comparisonRows']
    split = snapshot['overallCount']
    return {**{k: snapshot[k] for k in ('summary', 'sectionLabels', 'sectionDataAvailable', 'templateOutline', 'emptyWorks')},
            'comparisonRows':rows[:split], 'sectionRows':rows[split:], 'expertReviews':load(folder),
            'reviewReasons':REASONS, 'reviewDecisions':DECISIONS}


def build(folder):
    """Read finished workbooks. Never rebuild or change an input report."""
    from .comparison_typical import compare_workbooks, NATIVE_FILES
    from .vor_generation.typical_fill import GENERATED_FILENAME, CUSTOMER_FILENAME
    folder = Path(folder)
    pair = next(((folder/a, folder/b) for a,b in ((GENERATED_FILENAME,CUSTOMER_FILENAME),NATIVE_FILES)
                 if (folder/a).is_file() and (folder/b).is_file()), None)
    if pair is None:
        raise ValueError('Сначала сформируйте типовые ВОР для итогового отчёта')
    with formation_cache.vor_lock(folder):
        comparison = compare_workbooks(*pair)
        if comparison.get('discipline') == 'ARCH':
            rows = prepare_architecture_rows(comparison['rows'])
        else:
            rows = prepare_rows(comparison['rows'])
        section_path = folder / SECTION_SNAPSHOT
        section_data = json.loads(section_path.read_text(encoding='utf-8')) if section_path.exists() else {}
        if section_data.get('sources') != [formation_cache.digest(path) for path in pair]:
            section_data = {}
        section_rows = (prepare_architecture_rows(section_data.get('rows', [])) if comparison.get('discipline') == 'ARCH'
                        else prepare_rows(section_data.get('rows', [])))
        rows = number_rows(inline_single_resources(report_rows(rows)))
        section_rows = number_rows(inline_single_resources(report_rows(section_rows)))
        from .vor_generation.section_reports import UNASSIGNED
        section_labels = [label for label in section_data.get('sections', []) if label != UNASSIGNED]
        sections = object_sections(folder, section_labels)
        for row in rows:
            row['sections'] = sections
        for row in section_rows:
            if row.get('sections') == UNASSIGNED:
                row['sections'] = sections
        explain_rebar_warnings(folder, rows + section_rows)
        for group in (rows, section_rows):
            checked = {r['reviewId'] for r in group if r.get('kind') == 'work'
                       and 'По диаметрам ' in (r.get('customerVolumeSource') or '')}
            for row in group:
                if _copied_bars(row):
                    row['copiedFromVor'] = True
                if row['reviewId'] in checked:
                    row['rebarTotalMismatch'] = True
                if row.get('status') == 'group_composition_difference':
                    row['groupDifference'] = group_difference(row)
                # The group check prevented copying. A missing IFC resource is not established.
                if row.get('kind') == 'resource' and row.get('parentReviewId') in checked:
                    row['parentRebarCheck'] = True
        warnings = section_data.get('warnings', [])
        for row in rows:
            if "Проверьте " not in (row.get("customerVolumeSource") or ""):
                continue
            reason = deviation_reason(row, DEFAULT_TOLERANCES)
            if reason.startswith(('Проверьте поз.', 'Проверьте сумму ресурсов')) and reason not in warnings:
                warnings.append(reason)
        summary = summarize(rows)
        if warnings:
            summary['explanation'] = ' '.join([*warnings, summary['explanation']])
        outline, missing = ([], []) if comparison.get('discipline') == 'ARCH' else template_outline(rows + section_rows)
        cache = folder / formation_cache.CACHE_FILENAME
        _write(folder / SNAPSHOT, {'formationDigest': formation_cache.digest(cache) if cache.is_file() else None,
                                   'summary':summary, 'sectionLabels':section_labels,
                                   'sectionDataAvailable':section_data.get('available', False),
                                   'overallCount':len(rows), 'comparisonRows':rows + section_rows, 'warnings':warnings, 'templateOutline':outline, 'emptyWorks':missing})
        return {'comparisonRows':rows, 'templateOutline':outline, 'emptyWorks':missing, 'summary':summary, 'expertReviews':load(folder),
                'sectionRows': section_rows, 'sectionLabels': section_labels, 'sectionDataAvailable': section_data.get('available', False),
                'reviewReasons':REASONS, 'reviewDecisions':DECISIONS}
