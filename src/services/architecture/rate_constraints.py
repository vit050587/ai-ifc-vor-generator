"""Hard compatibility and explicit, catalogue-linked quantity adjustments."""
import re
from .table_matching import has


def layer_count(text):
    match = re.search(r'(?<!\d)(\d+)\s*(?:[-–]\s*х?\s*)?(?:сло[йя]\b|сло[её]в\b)', text, re.I)
    if match:
        return int(match[1])
    for value, words in ((1, ('один слой', 'однослойн', 'первого слоя', 'первый слой')), (2, ('два слоя', 'двухслойн')),
                         (3, ('три слоя', 'трехслойн', 'трёхслойн')), (4, ('четыре слоя', 'четырехслойн'))):
        if any(word in text.lower() for word in words):
            return value
    return None


def thickness(text):
    match = re.search(r'толщин\w*\s*(?:(?:слоя|подготовки|стяжки)\s+)?(\d+(?:[.,]\d+)?)\s*мм', text, re.I)
    return float(match[1].replace(',', '.')) if match else None


def partition_facts(scope, element):
    text = ' '.join((str(scope.get('evidence') or ''), str(element.get('name') or ''))).lower()
    row = element.get('row') or {}
    opening = None
    if re.search(r'без\s+про[её]м|глух\w*\s+перегород', text):
        opening = False
    elif re.search(r'(?:с|имеет)\s+(?:устройством\s+)?про[её]м', text):
        opening = True
    area = None
    match = re.search(r'площад\w*\s+перегород\w*\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*м[2²]', text)
    if match:
        area = float(match[1].replace(',', '.'))
    for key, value in row.items():
        if str(key).lower().replace('²', '2') in ('площадь перегородки, м2', 'площадь перегородки м2'):
            try:
                area = float(str(value).replace(',', '.'))
            except (TypeError, ValueError):
                pass
    return opening, area if area is not None and 0 < area < float('inf') else None


def is_adjustment(work):
    return bool(re.search(r'^\s*(?:добавлять|добавляется|добавляются|при изменении|исключать|на каждый дополнительн)',
                          str(work.get('title') or ''), re.I))


def linked_adjustments(base, pool):
    code = re.escape(str(base.get('pressmark') or ''))
    result = []
    for work in pool:
        if not is_adjustment(work):
            continue
        title = str(work.get('title') or '')
        references = re.search(r'(?:к норм(?:е|ам)|к позици(?:и|ям))\s+(.+)', title, re.I)
        if references and re.search(r'(?<![\d.-])'+code+r'(?![-\d])', references[1]):
            result.append(work)
    return result



def adjustments(scope, base, pool, element):
    """Return (rate, repetitions, calculation) using explicit source dimensions."""
    source = scope['evidence']
    title = str(base.get('title') or '')
    requested, priced = layer_count(source), layer_count(title)
    linked = linked_adjustments(base, pool)
    if requested and priced and requested > priced:
        candidates = [w for w in linked if re.search(r'(?:дополнительный|последующий) слой', str(w.get('title') or ''), re.I)]
        if has(source, 'битум'):
            candidates = [w for w in candidates if has(str(w.get('title') or ''), 'битум')]
        if len(candidates) == 1:
            return [(candidates[0], requested-priced, f'Слоёв по описанию {requested} − учтено нормой {priced}')]
    field = scope.get('thickness_field') or ''
    try:
        depth = float(str((element.get('row') or {}).get(field)).replace(',', '.'))
    except (TypeError, ValueError):
        depth = None
    included = thickness(title)
    if depth and included and depth > included and (has(source, 'стяжк') or (scope.get('role') == 'adhesive' and has(title, 'кле'))):
        candidates = [(w, re.search(r'на кажд(?:ый|ые)\s+(\d+(?:[.,]\d+)?)\s*мм', str(w.get('title') or ''), re.I)) for w in linked]
        candidates = [(w, float(m[1].replace(',', '.'))) for w, m in candidates if m and float(m[1].replace(',', '.')) > 0]
        if len(candidates) == 1:
            addon, step = candidates[0]
            return [(addon, (depth-included)/step, f'Толщина из {field}: ({depth:g} − {included:g}) / {step:g} мм')]
    return []


def technology_issue(scope, work):
    title = str(work.get('title') or '')
    source = str(scope.get('evidence') or scope.get('name') or '')
    if has(title, 'вакуумирован') and (not has(source, 'вакуумирован') or has(source, 'без вакуумирован')):
        return 'Вакуумирование бетона не подтверждено. Уточнить технологию пола.'
    if re.search(r'треть[ея] шпа[тк]л', title, re.I):
        if scope.get('role') == 'junction' or re.search(r'шпа[тк]л[её]в\w* шв', source, re.I):
            return 'Заделка швов не подтверждает третий сплошной слой. Проверить состав основной работы.'
        if not re.search(r'(?:треть|добавочн|дополнительн)\w* (?:сплошн\w* )?шпа[тк]л|'
                         r'шпа[тк]л[^.;]{0,40}(?:третий|дополнительный|добавочный) слой', source, re.I) and layer_count(source) != 3:
            return 'Не подтверждено дополнительное сплошное шпатлевание. Проверить состав основной отделки.'


def compatible(scope, work, pool, element):
    source, title = scope['evidence'], str(work.get('title') or '')
    if is_adjustment(work):
        return False
    kind = scope.get('kind')
    material = str(element.get('material') or '')
    if element.get('ifc_class') == 'IfcDoor':
        description = source + ' ' + str(element.get('name') or '')
        if any(has(title, word) and not has(description, word) for word in ('шкаф', 'антресол')):
            return False
    if element.get('ifc_class') == 'IfcDoor' and has(title, 'противопожар'):
        ratings = [str(v).strip() for k,v in (element.get('row') or {}).items() if k.endswith('FireRating')]
        if any(re.fullmatch(r'EI?[SW]*\s*0+', value, re.I) for value in ratings):
            return False
    if scope.get('role') == 'plaster' and has(title, 'оштукатуриван'):
        for grade in ('улучшенн', 'высококачественн', 'прост'):
            if has(title, grade) and not has(source, grade):
                if grade != 'прост' or has(source, 'улучшенн', 'высококачественн'):
                    return False
    if has(source, 'керамогранит') and has(material, 'плиточный клей') and has(title, 'на цементном растворе'):
        return False
    if has(source, 'цементно-песчан') and has(title, 'цементно-известков'):
        return False
    if has(title, 'из древесных материалов') and has(source, 'гипсокартон') and not has(source, 'дерев', 'древес', 'мдф', 'дсп'):
        return False
    if technology_issue(scope, work):
        return False
    wall_rate, ceiling_rate = has(title, 'стен'), has(title, 'потолк', 'потолоч')
    if kind == 'wall' and ceiling_rate and not wall_rate:
        return False
    if kind == 'ceiling' and wall_rate and not ceiling_rate:
        return False
    from .table_matching import substrate
    base = scope.get('substrate') or substrate(element)
    if has(title, 'пазогреб') and base != 'pazogreb':
        return False
    if str(work.get('pressmark') or '').startswith('3.8-50-'):
        opening, area = partition_facts(scope, element)
        if opening is not None:
            if opening and has(title, 'глух'): return False
            if not opening and re.search(r'с\s+устройством\s+про[её]м', title, re.I): return False
        if area is not None:
            if re.search(r'площад\w*\s+перегород\w*\s+до\s+5\s*м[2²]', title, re.I) and area > 5: return False
            if re.search(r'площад\w*\s+перегород\w*\s+свыше\s+5\s*м[2²]', title, re.I) and area <= 5: return False
    if has(source, 'бетоноконтакт') and has(title, 'глубок'):
        return False
    if scope.get('role') == 'paint':
        if has(source, 'маслян', 'эмаль') and has(title, 'водно-дисперс'):
            return False
        if base == 'wood' and has(title, 'штукатурк', 'сборн') and not has(title, 'дерев'):
            return False
        plastered = has(str(element.get('material') or ''), 'штукатур')
        if plastered and has(title, 'сборн'):
            return False
        if base == 'gypsum_board' and not plastered and has(title, 'штукатурк'):
            return False
    code = str(work.get('pressmark') or '')
    if scope.get('role') == 'adhesive':
        return False  # Glue is included only with an explicit parent rate.
    if code.startswith(('3.12-31-', '3.12-57-')) and (has(source, 'бронирован') or
            not has(source, 'сталь', 'металл', 'оцинк', 'фальц')):
        return False
    if code.startswith('3.11-26-') and has(source, 'керамзит', 'бетон', 'плитк', 'керамогранит', 'плен', 'плён', 'клей'):
        return False
    if code.startswith(('3.11-18-', '3.11-36-', '3.15-171-')) and has(source, 'керамзит', 'бетон', 'плен', 'плён', 'клей', 'винил', 'линолеум'):
        return False
    if has(source, 'керамзит') and not has(title, 'керамзит', 'засыпн'):
        return False
    if has(source, 'плит', 'матов', 'минераловат', 'базальт') and has(title, 'керамзит', 'засыпн', 'щебн'):
        return False
    if has(source, 'пеноплэкс', 'пенополистирол') and has(title, 'минераловат', 'стекловолок', 'древесноволок'):
        return False
    if (has(source, 'минераловат', 'минеральн') or 'базальт' in source.lower()) and has(title, 'пенопласт', 'полистирол', 'пеностекл', 'древесноволок'):
        return False
    # Select the actual tile size band, rather than a random row of the table.
    tile = re.search(r'(\d+)\s*[xх×]\s*(\d+)(?:\s*[xх×]\s*\d+)?\s*мм', source, re.I)
    if tile and has(source, 'плитк', 'керамогранит'):
        area = int(tile[1]) * int(tile[2]) / 1_000_000
        band = re.search(r'площадь\w*\s+(?:одной\s+)?плитки\s+(?:свыше\s+([\d.,]+)\s*(?:м2)?\s*)?до\s+([\d.,]+)', title, re.I)
        if band and (area > float(band[2].replace(',', '.')) or
                     (band[1] and area <= float(band[1].replace(',', '.')))):
            return False

    if has(source, 'стяжк') and has(source, 'сборн', 'сух', 'лист') and has(title, 'цементно-песчан', 'асфальтобетон', 'раствор'):
        return False
    if has(source, 'стяжк'):
        def grade(text):
            match = re.search(r'(?<![а-яa-z])[мm]\s*(\d{2,3})\b|марки\s+(\d{2,3})\b', text, re.I)
            return int(match[1] or match[2]) if match else None
        if grade(source) and grade(title) and grade(source) != grade(title):
            return False
    requested, priced = layer_count(source), layer_count(title)
    if requested and priced and requested != priced:
        return bool(requested > priced and adjustments(scope, work, pool, element))
    try:
        depth = float(str((element.get('row') or {}).get(scope.get('thickness_field'))).replace(',', '.'))
    except (TypeError, ValueError):
        depth = None
    included = thickness(title)
    if depth and included and has(source, 'стяжк') and depth != included:
        return bool(depth > included and adjustments(scope, work, pool, element))
    return True


def fire_door_rate(element):
    if element.get('ifc_class') != 'IfcDoor' or not has(str(element.get('material') or '').lower(), 'сталь', 'стальн', 'металл'):
        return None
    row = element.get('row') or {}
    if not any(re.fullmatch(r'EI[SW]*\s*[1-9]\d*', str(v).strip(), re.I)
               for k, v in row.items() if k.split('::')[-1] == 'FireRating'):
        return None
    operations = {str(v).upper() for k,v in row.items() if k.endswith('OperationType')}
    if any(v.startswith('SINGLE_SWING_') for v in operations) and not any('DOUBLE' in v for v in operations):
        return '3.9-74-1'


def resolve_fire_doors(entries, payloads, tables):
    from .ai_selection import apply_quantity
    from .works_final_selector import _build_work_row
    table = next((t for t in tables if t.get('code') == '3.9-74'), None)
    if not table:
        return
    for entry in entries:
        indices = entry.get('source_indices') or []
        if not indices or not fire_door_rate(entry['element']):
            continue
        codes = {fire_door_rate(payloads[i]['element']) for i in indices}
        if len(codes) != 1 or None in codes:
            continue
        rate = next((w for w in table['works'] if w['pressmark'] in codes and not w.get('deleted')), None)
        if not rate or any(w.get('pressmark') in codes for w in entry['selected_works']):
            continue
        for work in entry['selected_works']:
            if work.get('pressmark') != '3.9-36-1' or work.get('quantity', {}).get('mass_t'):
                continue
            reason = 'IFC: однопольная металлическая дверь с пределом огнестойкости EI. Измеритель — дверные блоки.'
            payload = payloads[indices[0]]
            op = work['architecture_operation']
            work.update(_build_work_row(payload, table, rate, reason, False, quantity={}))
            op.update(table=table['code'], quantity_basis='count')
            for key in ('_price_detail','_price_period_id','tsn_coeffs','tsn_coefficients_check'):
                work.pop(key, None)
            work.update(assumptions=[], okeiValue=rate.get('okeiValue'))
            apply_quantity(work, payload, entry['group_quantity'], len(indices))
            for decision in entry.get('component_decisions', []):
                if decision.get('component_id') == op.get('id'):
                    decision.update(pressmark=rate['pressmark'], reason=reason, quantity_basis='count', assumptions=[])


def _door_checks(element, records):
    from .document_context import element_marks, _marks
    row = element.get('row') or {}
    name = str(element.get('name') or '')
    marks = element_marks(row, name)
    matched = [r for r in records if marks & _marks(r['name'])]
    possible = False
    if not matched and has(name, 'выход на кровлю', 'люк'):
        matched = [r for r in records if has(r['name'], 'люк выхода на кровлю')]
        if len(matched) != 1:
            return []
        possible = True
    notes = []
    rating = next((str(v) for k,v in row.items() if k.split('::')[-1] == 'FireRating'), '')
    for record in matched:
        text = record['name']
        source = f"{record['source']} стр. {record.get('page') or '—'}"
        if possible:
            source += ' (возможное соответствие, проверить марку люка)'
        size = re.search(r'(?<!\d)(\d{1,2}\s?\d{2,3})\s*[xх×]\s*(\d{1,2}\s?\d{2,3})(?!\d)', text)
        if size and row.get('OverallWidth') and row.get('OverallHeight'):
            try:
                scale = float(row['АР_Масштаб_длины_IFC_в_метры']) * 1000
                actual = [round(float(row[k]) * scale) for k in ('OverallWidth','OverallHeight')]
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
            doc = [int(''.join(n.split())) for n in size.groups()]
            if actual != doc:
                notes.append(f'Сверить габариты изделия и проёма. IFC {actual[0]}×{actual[1]} мм, {source} {doc[0]}×{doc[1]} мм.')
        fire = re.search(r'\bEI[SW]*\s*\d+', text, re.I)
        if fire and rating and fire[0].upper().replace(' ','') != rating.upper().replace(' ',''):
            notes.append(f'Проверить огнестойкость. IFC {rating}, {source} {fire[0]}.')
    return notes


def validate_operations(folder, entries, payloads):
    """Apply the same technology checks when reusing an earlier selection."""
    from pathlib import Path
    from .document_context import load
    from .works_final_selector import _build_work_row
    from .component_selection import unresolved_rows
    records = None
    for entry in entries:
        indices = entry.get('source_indices') or []
        for work in entry.get('selected_works') or []:
            op = work.get('architecture_operation') or {}
            if not work.get('pressmark') or not indices:
                continue
            issue = technology_issue(op, work)
            if issue:
                payload = dict(payloads[indices[0]], architecture_components=[op])
                rows, _ = unresolved_rows(payload, _build_work_row, issue)
                # Preserve the measured finish in the work list, without pricing a third coat.
                if op.get('quantity_basis') == 'area' and (work.get('quantity') or {}).get('area_m2'):
                    from .ai_selection import apply_quantity
                    rows[0]['architecture_operation']['quantity_basis'] = 'area'
                    rows[0]['unit_of_measure'] = 'м2'
                    apply_quantity(rows[0], payload, work['quantity'], len(indices))
                rows[0]['architecture_operation']['table'] = ''
                work.clear()
                work.update(rows[0], quantity_note=issue)
                for decision in entry.get('component_decisions') or []:
                    if decision.get('component_id') == op.get('id'):
                        decision.update(decision='unresolved', pressmark=None, reason=issue, assumptions=[])
                continue
            if work['pressmark'] == '3.9-36-1':
                if records is None:
                    records = load(folder)[0] or load(Path(folder).parent)[0]
                notes = [note for i in indices for note in _door_checks(payloads[i]['element'], records)]
                if notes:
                    work['assumptions'] = list(dict.fromkeys([*(work.get('assumptions') or []), *notes]))
                    work['measurement_warning'] = ' '.join(dict.fromkeys(notes))
            if work['pressmark'] in ('3.11-7-2','3.12-18-1'):
                # Grain size (фракция 20–40 мм) is not a thickness interval.
                text = re.sub(r'фракци\w*\s*\d+\s*[-–—]\s*\d+\s*мм', '', str(op.get('name')), flags=re.I)
                if re.search(r'\d+\s*[-–—]\s*\d+\s*мм', text) and op.get('quantity_basis') != 'element':
                    work.update(quantity={}, quantityStatus='missing_data', export_quantity=None,
                                quantity_note='Переменная толщина засыпки. Требуется объём слоя или распределение толщин.')
                    op['quantity_basis'] = 'unknown'
