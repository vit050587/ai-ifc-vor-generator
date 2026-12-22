"""Reprice measured IFC quantities without editing the saved work list."""
import re
from collections import defaultdict
from itertools import groupby
from math import isclose


def _spec(row):
    values = []
    for field in ('ConcreteGrade', 'WaterResist', 'FreezeDurability'):
        value = row.get('Свойство::ExpCheck_MaterialConcrete::MGE_' + field)
        if not value:
            value = row.get('ExpCheck_MaterialConcrete_MGE_' + field)
        values.append(str(value or '').strip().upper().replace('В', 'B'))
    if all(re.fullmatch(mark + r'\d+(?:[.,]\d+)?', v) for mark, v in zip('BWF', values)):
        return ' '.join(values)


def _basement_slab(row):
    from .estimate_calculation import number
    if row.get('Тип элемента') != 'IfcSlab' or 'перекрыти' not in str(row.get('Имя')).lower():
        return False
    if not re.search(r'(?:^|[_\s])0?1(?:[_\s]|$)', str(row.get('Этаж'))):
        return False
    top, level = (number(row.get(k)) for k in ('Отметка_верха_м', 'Отметка_этажа_м'))
    return top is not None and level is not None and abs(top - level) < .02


def _split_slabs(group, members, rates):
    """Use measured area/volume only when both reconcile to the original group."""
    from .ifc_quantities import number, resolve_volume
    from .works_table_selector import _monolith_base_section_codes
    selected = [_basement_slab(x) for x in members]
    if not any(selected) or any(row['code'].startswith('3.') and not row['code'].startswith('3.6-') for row in group):
        return group
    targets = _monolith_base_section_codes('подземная/цокольная', None)
    mapped = {}
    for row in group:
        match = re.fullmatch(r'3\.6-(\d+)-(\d+)', row['code'])
        if not match or not 78 <= int(match[1]) <= 97:
            continue
        if 'перекрыти' not in row['title'].lower():
            return group
        code = targets[(int(match[1])-78) % 4] + '-' + match[2]
        rate = rates.get(code)
        if not rate or rate.get('unitOfMeasure') != row['unit'].replace('²','2').replace('³','3') or 'перекрыти' not in rate['title'].lower():
            return group
        mapped[row['code']] = rate
    if not mapped:
        return group
    areas = [number(x.get('QTO_Qto_SlabBaseQuantities_Площадь_GrossArea_м2')) for x in members]
    volumes = [resolve_volume(x).value for x in members]
    if any(v is None or v <= 0 for v in areas + volumes):
        return group
    upper, lower = [], []
    for row in group:
        q = row['quantity_exact']
        sub = q
        if q:
            unit = row['unit'].replace('²','2').replace('³','3')
            values = areas if 'м2' in unit else volumes if 'м3' in unit else None
            scale = 100 if unit.startswith('100 ') else 1
            if not values or not isclose(q * scale, sum(values), abs_tol=.011):
                return group
            if not all(selected):
                sub = round(sum(v for v, use in zip(values, selected) if use)/scale, 4)
                if not 0 < sub < q:
                    return group
        for is_lower, result, amount in [(True, lower, sub), (False, upper, q-sub if q else q)]:
            if not is_lower and all(selected):
                continue
            item = dict(row, quantity_exact=amount, work=dict(row['work']), facts=dict(row['facts']))
            if not all(selected):
                item['group'] = item['group'].split('Кол-во:')[0].strip() + f" · элементов {selected.count(is_lower)}"
                item['facts'].pop('height_context', None)
            if not all(selected) and q:
                item['work']['volume_source'] = ('По элементам IFC, перекрытие ' +
                    ('над подвалом' if is_lower else 'надземной части') + f': {amount:g} {unit}')
            if is_lower:
                item['group_id'] = -row['group_id']
                item['group'] = 'Перекрытие над подвалом · ' + item['group']
                item['facts'].update(part='Подземная', work_list_group='Перекрытие над подвалом')
                rate = mapped.get(row['code'])
                if rate:
                    item.update(code=rate['pressmark'], title=rate['title'])
                    item['work'].update(pressmark=item['code'], title=item['title'], work_id=rate['id'])
                    item['estimate_note'] = 'Перекрытие на уровне пола первого этажа отнесено к подвалу по отметкам IFC и разделу ВОР. Проверьте границы подвала.'
            result.append(item)
    return upper + lower


def _crane_group(members, specifications):
    from .vor_generation.elements import matches_crane
    from .vor_generation import mapping
    from .estimate_calculation import number
    if not specifications or not members:
        return False
    for member in members:
        if mapping.detect_kind(member.get('Имя') or '') != 'foundation_slab':
            return False
        def value(field):
            return float(number(member.get(field)) or 0)
        if not matches_crane(specifications, value('Длина_Depth_мм'),
                             value('Площадь_GrossArea_м2'), value('Длина_Perimeter_мм') / 1000):
            return False
    return True


def _vor_facts(folder):
    from .estimate_export import _json
    from .customer_documents import read_vor
    parsed = _json(folder / 'ВОР_заказчика_разбор.json')
    if isinstance(parsed, dict) and parsed.get('facts'):
        return parsed['facts']
    # При первом расчёте смета формируется раньше типовой ВОР.
    for root in (folder, folder.parent, folder.parent / 'original'):
        files = list(root.glob('vor_*.[pP][dD][fF]'))
        if len(files) > 1:
            return []
        if files:
            report = {}
            read_vor(files[0], allow_llm=False, report=report)
            return report.get('facts') or []
    return []


def _model_index(folder, facts):
    from .vor_generation.elements import ElementIndex
    from .vor_generation.customer_vor import collect_rows
    from .vor_generation.stair_grouping import route_landings
    path = folder.parent / 'IFC_исходные_параметры.json'
    if not path.is_file():
        return {}
    index = ElementIndex.from_raw_dump(path)
    if facts:
        index.apply_vor_foundation_changes(facts)
        route_landings(index, collect_rows(facts))
    result = {}
    for el in index.elements:
        if el.guid:
            result[el.guid] = el if el.guid not in result else None
    return result


def _measured_parts(rows, members, model):
    """Split only complete IFC groups, before linking resources and summing rates."""
    from .vor_generation.builder import _formwork_area
    from .vor_generation.elements import aggregate
    if not model or not any(r['code'].startswith('3.6-') and r.get('quantity_exact') for r in rows):
        return [(rows, members)]
    # Several pours or material rows may represent different portions of the group.
    for pattern in (r'^бетонирование', r'^смесь бетон', r'^монтаж опалуб', r'^демонтаж опалуб'):
        if sum(1 for r in rows if r.get('quantity_exact') and re.match(pattern, r['title'], re.I)) > 1:
            return [(rows, members)]
    groups = defaultdict(list)
    for member in members:
        el = model.get(member.get('GlobalId'))
        if not el or el.kind not in ('wall', 'parapet', 'stair', 'slab', 'foundation_slab', 'crane_foundation'):
            return [(rows, members)]
        groups[el.kind, el.component, el.concrete_spec].append((member, el))
    parts = []
    for (kind, component, spec), pairs in groups.items():
        subset, elements = zip(*pairs)
        area = _formwork_area(kind, aggregate(elements), elements)
        volumes = [el.quantities.get('volume') for el in elements]
        volume = sum(volumes) if all(v is not None and v > 0 for v in volumes) else None
        label = {'foundation_slab':'Фундаментная плита', 'crane_foundation':'Фундамент под башенный кран',
                 'wall':'Стены', 'parapet':'Парапеты', 'slab':'Плиты перекрытия',
                 'stair':'Лестничные площадки' if component == 'landing' else 'Лестничные марши'}[kind]
        part = []
        for row in rows:
            unit = row['unit'].replace('²','2').replace('³','3')
            title = row['title'].lower()
            value = None
            if unit in ('м2', '1 м2', '100 м2') and 'опалуб' in title:
                value = area
            elif unit in ('м3', '1 м3', '100 м3') and re.match('бетонирован|уход за бетон|смесь бетон', title):
                value = volume
            if len(groups) > 1 and not row.get('quantity_exact'):
                continue
            if not row.get('quantity_exact') or not value:
                if len(groups) > 1 and row.get('quantity_exact'):
                    return [(rows, members)]
                part.append(row)
                continue
            scale = 100 if unit.startswith('100 ') else 1
            facts = dict(row['facts'])
            if kind in ('parapet','stair') or component == 'landing':
                facts.update(Имя=label, name=label)
            source = f'Модель IFC, {label.lower()}, элементов {len(elements)}. По правилам типовой ВОР: {float(value):.6f} / {scale}'
            item = dict(row, quantity_exact=float(value)/scale, facts=facts,
                        work=dict(row['work'], volume_source=source))
            if len(groups) > 1:
                item.update(group=label, group_id=f"{row['group_id']}:{kind}:{component}:{spec}")
            part.append(item)
        parts.append((part, subset))
    return parts


def _unpriced_elements(model, selected, rows):
    """Retain measured items omitted by the rate selector, without inventing a price."""
    scopes = defaultdict(list)
    for guid in selected:
        el = model.get(guid)
        if el and (el.kind == 'thermoliner' or el.kind == 'precast' and el.component == 'flight'):
            scopes[el.part, el.kind].append(el)
    for (part, kind), elements in scopes.items():
        flight = kind == 'precast'
        title = 'Установка сборных железобетонных лестничных маршей' if flight else 'Устройство термовкладышей'
        pattern = r'сборн.*марш|марш.*сборн' if flight else 'термовкладыш'
        if any(re.search(pattern, row.get('title',''), re.I) and row.get('quantity_exact') for row in rows):
            continue
        amount = len(elements) if flight else sum(e.quantities.get('volume') or 0 for e in elements)
        if not amount or part not in ('above','underground'):
            continue
        label = 'Лестничные марши сборные' if flight else 'Плиты перекрытия'
        code = 'IFC: сборные марши' if flight else 'IFC: термовкладыши'
        unit = 'шт.' if flight else 'м³'
        reason = f'Модель IFC. {title}, элементов {len(elements)}, количество {amount:g} {unit}'
        facts = dict(name=label, part='Подземная' if part == 'underground' else 'Надземная',
                     source_kind=kind, **{'Технология конструкции':'precast' if flight else 'monolithic'})
        rows.append(dict(group_id=f'{part}:{kind}', group=label, source_row=None, code=code, title=title,
                         facts=facts, unit=unit, quantity_exact=amount, source_total=None,
                         amounts=dict.fromkeys(('labor','materials','machines')),
                         work=dict(title=title, pressmark=code, volume_source=reason, unit=unit),
                         estimate_note=f'{title}. Расценка не подобрана, стоимость не учтена.'))


def _restore_confirmed_bars(rows, facts):
    """Old lists skipped a whole section when one steel class had inconsistent totals."""
    from .vor_generation.documents import extract_rebar, rebar_label
    from .vor_generation.source_rebar import shared_heading, source_scope
    from .vor_generation.section_reports import _without_sections
    from .final_quantity_rules import _resource
    from .vor_generation.mapping import rebar_bucket
    by_scope = defaultdict(list)
    for bar in extract_rebar(facts).rows:
        if not bar.external_scope and rebar_bucket(bar.group or bar.name) == 'bars':
            by_scope[shared_heading(bar)].append(bar)
    existing = {row.get('group') for row in rows if row.get('quantity_exact')}
    for heading, bars in by_scope.items():
        if heading in existing or not any(b.discrepancy for b in bars):
            continue
        valid = [b for b in bars if not b.discrepancy and b.volume > 0]
        if not valid:
            continue
        peers = {r['code']:r for r in rows if r.get('quantity_exact') and
                 r.get('work', {}).get('customer_rebar_tonnes') and r.get('code','').startswith('3.6-')
                 and _without_sections(r['group']) == _without_sections(heading)
                 and r['facts'].get('source_kind') == source_scope(valid[0])[0]}
        if len(peers) != 1:
            continue
        peer = next(iter(peers.values()))
        origin = 'ВОР заказчика. ' + heading + ' Учтены только позиции без расхождений по диаметрам.'
        def item(code, title, quantity, unit, work):
            return dict(group_id=heading, group=heading, source_row=None, code=code, title=title,
                        facts=dict(peer['facts'], name=heading), unit=unit, quantity_exact=quantity,
                        source_total=None, amounts=dict.fromkeys(('labor','materials','machines')),
                        work=dict(work, volume_source=origin, customer_rebar_tonnes=quantity))
        rows.append(item(peer['code'], peer['title'], sum(b.volume for b in valid), peer['unit'], peer['work']))
        for bar in valid:
            name = rebar_label(bar.diameter, bar.rebar_class) if bar.diameter else bar.name
            work = _resource(name, bar.volume)
            work['parent_work'] = peer['title']
            rows.append(item(work['pressmark'], name, bar.volume, 'т', work))


def measured_groups(folder):
    from .estimate_export import _json, _metadata, _norm, _rows, source_file
    from .quantity_provenance import normalized_rows
    from .drawing_provenance import load_context
    if not (folder / 'filtered_elements.xlsx').exists() or load_context(folder):
        return None
    data, metadata = _metadata(folder)
    entries = defaultdict(list)
    for entry in data.get('elements', []):
        if entry.get('source_indices') and entry.get('group_header'):
            entries[_norm(entry['group_header'])].append(entry)
    if not entries:
        return None
    source = _rows(source_file(folder), metadata)
    if not any(r.get('code','').startswith(('3.6-', '1.3-1-')) for r in source):
        return None
    elements = normalized_rows(folder)
    output = []
    try:
        facts = _vor_facts(folder)
    except (OSError, ValueError):
        import logging
        logging.getLogger(__name__).exception('Не удалось прочитать ВОР для группировки сметы')
        facts = []
        output.append({'warning_only': True, 'estimate_note':
                       'Не удалось прочитать ВОР. Проверьте разделение фундаментов и перекрытий по IFC.'})
    from .vor_generation.elements import crane_specifications
    model = _model_index(folder, facts)
    specs = {guid: el.concrete_spec.replace('В', 'B').replace(',', '') if el else None
             for guid, el in model.items()}
    cranes, _ = crane_specifications(facts)
    basement = any(re.search('перекрыти.*(?:подземн|подвал)', str(x.get('section')), re.I) for x in facts)
    buildings = {str((e.get('height_context') or {}).get('building_id') or '') for group in entries.values() for e in group}
    basement = basement and len(buildings - {''}) <= 1 and any(re.search(r'(?:^|[_ ])-1(?:[_ ]|$)', str(x.get('Этаж'))) for x in elements)
    rates = {w['pressmark']: w for t in _json(folder/'Подобранные_работы.json').get('tables', [])
             for w in t.get('works', []) if w.get('pressmark') and w.get('id') and not w.get('deleted')}
    for key, items in groupby(source, lambda r:r.get('group_id')):
        group = list(items)
        matches = entries.get(_norm(group[0].get('group','')), [])
        if not key or len(matches) != 1:
            output.extend(group)
            continue
        entry = matches[0]
        ids = entry['source_indices']
        if not all(isinstance(i, int) and 0 <= i < len(elements) for i in ids) or len(set(ids)) != len(ids):
            output.extend(group)
            continue
        members = [elements[i] for i in ids]
        if not members[0].get('GlobalId') or members[0]['GlobalId'] != (entry.get('element') or {}).get('global_id'):
            output.extend(group)
            continue
        if _crane_group(members, cranes):
            for row in group:
                row['facts'] = dict(row['facts'], crane_foundation=True)
                row['group'] = 'Фундамент под башенный кран'
        if basement and entry.get('part') == 'Надземная':
            group = _split_slabs(group, members, rates)
        for gid, subset in groupby(group, lambda row: row['group_id']):
            part = list(subset)
            selected = members if len(part) == len(group) else [
                m for m in members if _basement_slab(m) == (gid < 0)]
            for part, selected in _measured_parts(part, selected, model):
                marks = {specs.get(m.get('GlobalId')) or _spec(m) for m in selected}
                if len(marks) == 1:
                    spec = next(iter(marks))
                    if spec and re.fullmatch(r'B[\d.]+ W\d+ F\d+', spec):
                        _mark_mixes(part, spec)
                    elif model and any(row.get('quantity_exact') and row['title'].lower().startswith('бетонирование') for row in part):
                        _missing_mix(part, spec)
                elif len(marks) > 1:
                    part[0]['estimate_note'] = f"{part[0]['group']}: неоднозначные характеристики бетона IFC. Проверьте смесь."
                output.extend(part)
    if facts and model and any(r.get('work', {}).get('customer_rebar_tonnes') for r in output):
        _restore_confirmed_bars(output, facts)
    if model:
        selected_ids = {elements[i].get('GlobalId') for group in entries.values() for entry in group
                        for i in entry['source_indices'] if isinstance(i, int) and 0 <= i < len(elements)}
        _unpriced_elements(model, selected_ids, output)
    descriptions = ' '.join(r['title'].lower() for r in output if r.get('quantity_exact'))
    names = ' '.join((str(x.get('section') or '')+' '+str(x.get('name') or '')).lower() for x in facts)
    if any(r.get('code','').startswith('3.6-12-') and r.get('quantity_exact') for r in output):
        for row in output:
            if row.get('code') == 'ВОР: стержни' and row['facts'].get('source_kind')=='beam':
                row['estimate_note'] = ('Комплексная расценка устройства балок включает установку арматуры. '
                                        'Проверьте соответствие балок до отдельного начисления монтажа. Материал учитывается отдельно.')
    for pattern, label in [(r'подготовк\w* бетонн|бетонн\w* подготовк', 'Бетонная подготовка'),
                           (r'гидроизоляц', 'Гидроизоляция'), (r'теплоизоляц|утеплен|пенополистирол', 'Теплоизоляция'),
                           (r'стяжк', 'Стяжка'), (r'деформационн\w* шв', 'Деформационные швы')]:
        if re.search(pattern,names) and not re.search(pattern,descriptions):
            output.append({'warning_only':True, 'estimate_note':label + ': указано в ВОР, в смете не найдено позиции с объёмом. Проверьте состав работ и модель IFC.'})
    return output


def _missing_mix(group, spec):
    parents = [r for r in group if re.fullmatch(r'3\.6-(77|81|85|89|93|97|73)-\d+', r['code'])
               and r['title'].lower().startswith('бетонирование') and r.get('quantity_exact')]
    if len(parents) != 1:
        return
    parent = parents[0]
    mixes = [r for r in group if r['code'].startswith('1.3-1-')]
    if len(mixes) > 1:
        return
    if mixes:
        row = mixes[0]
        if not spec or re.search(r'\b' + re.escape(spec) + r'(?![.,]?\d)', row['title'].upper().replace('В','B')):
            return
    else:
        unit = parent['unit'].replace('³', '3')
        if unit not in ('100 м3','1 м3','м3'):
            return
        amount = parent['quantity_exact'] * (100 if unit.startswith('100 ') else 1)
        row = dict(parent, unit='м3', quantity_exact=amount,
                   work={'is_resource': True, 'parent_work': parent['title'],
                         'volume_source': f'По объёму бетонирования IFC, до нормы расхода {amount:g} м³'})
        group.insert(group.index(parent)+1, row)
    row.update(code='Смесь IFC', title=f"Смесь бетонная {spec or '(класс в IFC не указан)'}")
    row['work'] = dict(row['work'], pressmark=row['code'], title=row['title'], work_id=None)
    row['estimate_note'] = f"{row['title']}. Не хватает данных для однозначного выбора цены."


def _mark_mixes(group, spec):
    mixes = [r for r in group if r['code'].startswith('1.3-1-') and 'смесь бетон' in r['title'].lower()]
    if len(mixes) == 1 and not re.search(r'для |добавк|противомороз|с С-', mixes[0]['title'], re.I):
        mixes[0]['mix_spec'] = spec
    elif not mixes and not any(r['code'].startswith('1.3-1-') for r in group):
        _missing_mix(group, spec)
        for i, row in enumerate(group):
            if row['code'] == 'Смесь IFC':
                row['mix_spec'] = spec
                row.pop('estimate_note', None)
                break
            if (row['code'] in ('3.6-12-3','3.6-12-4') and row['unit'].replace('³','3') in ('100 м3', '100 м3 в деле')
                    and row['quantity_exact']):
                group.insert(i+1, dict(row, mix_spec=spec, code='', title='', unit='м3',
                    quantity_exact=row['quantity_exact']*100,
                    work={'is_resource':True, 'parent_work':row['title'],
                          'volume_source':f"Балки IFC, {row['code']}: {row['quantity_exact']:g} × 100 м³"}))
                break


def select_mixes(rows, catalog, period_id):
    from .estimate_calculation import number
    from .typical_vor_estimate import _mix_rank
    choices = [x for x in catalog if str(x.get('periodId')) == str(period_id)
               and x.get('unitOfMeasureValue') == 'м3' and (number(x.get('price')) or 0) > 0
               and (number(x.get('inflRate')) or 0) > 0 and x.get('title')
               and str(x.get('pressmark')).startswith('1.3-1-') and 'тяжелого бетона' in x['title'].lower()
               and not re.search(r'для |добавк|противомороз|с С-', x['title'], re.I)]
    for row in rows:
        spec = row.get('mix_spec')
        if not spec:
            continue
        title = row['title']
        # Retain aggregate and mobility when replacing a saved resource.
        wanted = spec + ' ' + (title or 'гранитный П3')
        grade = re.compile(r'\b' + re.escape(spec.split()[0]) + r'(?![.,]\d)\b')
        ranked = []
        for x in choices:
            if not grade.search(x['title'].upper().replace('В', 'B')):
                continue
            rank = _mix_rank(wanted, x['title'])
            if rank is not None:
                ranked.append((rank, x['pressmark'] != row['code'], x['pressmark'], x))
        if not ranked:
            row['estimate_note'] = f'Для {spec} не найдена подходящая смесь. Проверьте подбор и цену.'
            if not title or not grade.search(title.upper().replace('В', 'B')) or _mix_rank(spec, title) is None:
                if title:
                    row['estimate_note'] += f" Исходная смесь {row['code']} не соответствует параметрам IFC и исключена из стоимости."
                row.update(code='Смесь IFC', title=f'Смесь бетонная {spec} (требуется подбор расценки)')
                row['work'] = dict(row['work'], pressmark=row['code'], title=row['title'])

            continue
        rank, _, code, match = min(ranked, key=lambda x: x[:3])
        row.update(code=code, title=match['title'])
        row['work'].update(pressmark=code,title=match['title'])
        if any(rank) or not title:
            row['estimate_note'] = f"{code}: IFC {spec}. Выбрана смесь {match['title']}. Проверьте применимость аналога."
