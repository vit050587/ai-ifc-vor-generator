"""Formation and comparison of architecture VORs using the AR reference."""
import json
import re
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import typical_reference
from ..works_comparison.units import normalize_positions


def _position(name, unit, value, source, code='', section=''):
    normalized = normalize_positions([{'unit': unit, 'quantity': value}])[0]
    return {'name': str(name or ''), 'code': str(code or ''), 'section': str(section or ''),
            'unit': normalized['unit'], 'quantity': normalized['quantity'], 'source': source,
            'unit_status': normalized['unitStatus'], 'original_unit': str(unit or ''), 'original_quantity': value}


def _ifc_volume_source(work, recovered=None, ifc_class=''):
    text = str(work.get('export_quantity_source') or '')
    if recovered:
        field = 'QTO_geom::Площадь_облицовки_м2' if ifc_class == 'IfcCovering' else 'QTO_geom::Площадь_стены_м2'
        return 'IFC: поле «Площадь, м2»; часть площадей пересчитана по геометрии, поле «' + field + '»'
    match = re.search(r'Сумма по элементам IFC:\s*([^;]+)', text, re.I)
    if match:
        return 'IFC: поле «' + match.group(1).strip() + '»'
    if 'IFC нет измерителя' in text:
        return 'IFC: поле для расчёта объёма не найдено'
    return text.split(';', 1)[0].strip() if text else 'Источник объёма не указан'


def _construction_mark(text):
    text = str(text or '').lower().replace('ё', 'е').replace('_', ' ')
    match = re.search(r'(?<![а-яa-z])о\s*(пл|пт|с)\s*(\d+[а-яa-z]?(?:\.\d+)?[а-яa-z]?)', text)
    if match:
        return 'о' + match.group(1) + match.group(2)
    match = re.search(r'(?<![а-яa-z])((?:дв|дн|ок|н\.?об|об|от|лк|фр)\s*[-–]?\s*\d+(?:\.\d+)?[а-яa-z]?)', text)
    if not match:
        return ''
    mark = re.sub(r'[\s\-–]', '', match.group(1)).replace('н.об', 'ноб')
    direction = re.search(r'\b(правая|левая)\b', text[:match.end() + 30])
    return mark + ('-' + direction.group(1) if direction else '')


def _building_section(*values):
    from ..vor_generation.section_reports import section
    labels = set()
    for value in values:
        text = str(value or '')
        label = section(text, code=True, bare_number=False)
        if re.search(r'секци[яиюй]\s*(?:№|N)?\s*\d', text, re.I) and not label:
            return None
        if label:
            labels.add(label)
    return next(iter(labels)) if len(labels) == 1 else None


def _model_positions(path, session=None):
    from ..quantity_measure import work_unit_label, work_divisor
    data = json.loads(path.read_text(encoding='utf-8'))
    result = []
    entries = data.get('elements') or []
    if session is not None:
        from .area_recovery import recover
        area_corrections = recover(path.parent, session, entries)
    else:
        area_corrections = {}
    included_scopes = []
    selection = path.parent / 'Подобранные_таблицы_работ.json'
    if session is not None and selection.is_file():
        with selection.open(encoding='utf-8') as stream:
            included_scopes = json.load(stream).get('elements') or []
    for element_index, element in enumerate(entries):
        group = element.get('group_header') or (element.get('element') or {}).get('name') or ''
        from ..vor_generation.section_reports import model_section, model_section_properties
        from types import SimpleNamespace
        section_labels = []
        for index in element.get('source_indices') or []:
            if not isinstance(index, int) or not 0 <= index < len(included_scopes):
                section_labels.append(None)
                continue
            data = included_scopes[index].get('element') or {}
            row = data.get('row') or {}
            section_labels.append(model_section(SimpleNamespace(model_section='',
                model_section_values=model_section_properties(row), storey=data.get('storey') or row.get('Этаж', ''))))
        section_name = (section_labels[0] if section_labels and all(label == section_labels[0] for label in section_labels)
                        else None)
        section_name = section_name or (_building_section(group) if not any(section_labels) else None)
        counted_door = False
        for work in element.get('selected_works') or []:
            converted_door = False
            operation = work.get('architecture_operation') or {}
            source = '; '.join(filter(None, [path.name, group, work.get('export_quantity_source'), work.get('reason')]))
            name = operation.get('component') or work.get('title') or ''
            layer_parts = re.split(r'(?<![\d.,])(?:[2-9]|1\d)\.\s*(?=[А-Яа-яЁё])', name)
            name = layer_parts[0].strip()
            if typical_reference._norm(name) in ('<unnamed>', 'unnamed', ''):
                name = 'Элемент модели без наименования: ' + ((element.get('element') or {}).get('name') or group)
            elif re.fullmatch(r'(?:сталь|алюминий|металл)\b.*', name, re.I):
                if work.get('title') and not work.get('source_only'):
                    name = work['title']
                else:
                    name = 'Материал «' + name + '» — ' + ((element.get('element') or {}).get('name') or group)
            unit, quantity = work_unit_label(work), work.get('export_quantity')
            recovered = area_corrections.get(element_index)
            measured_area = operation.get('quantity_basis') == 'area' or (work.get('source_only') and operation.get('role') == 'adhesive')
            if recovered and measured_area and 'м²' in unit and not str(work.get('pressmark')).startswith('3.12-14-'):
                area, previous_area, missing = recovered
                if quantity is None:
                    quantity = area * (work.get('architecture_quantity_factor') or 1) / work_divisor(work) if area > 0 else None
                elif previous_area:
                    quantity = float(quantity) * area / previous_area
                source += '; площадь лицевой стороны пересчитана по геометрии IFC'
                if missing:
                    source += f'; элементов без площади: {missing}'
            material = typical_reference._norm(name)
            count = (element.get('group_quantity') or {}).get('count')
            door_material = ('стальная' if 'сталь' in material else 'алюминиевая' if 'алюмин' in material else
                             'деревянная' if 'дерев' in material else '')
            if (not counted_door and element.get('family') == 'door' and operation.get('role') == 'main'
                    and door_material and isinstance(count, (int, float)) and not isinstance(count, bool) and count > 0):
                name, unit, quantity = 'Дверь ' + door_material, 'шт', count
                source += '; количество дверных элементов из группы IFC'
                counted_door = True
                converted_door = True
            item = _position(name, unit, quantity, source, work.get('pressmark'), group)
            item['volume_source'] = _ifc_volume_source(work, recovered if measured_area else None,
                                                       (element.get('element') or {}).get('ifc_class', ''))
            if recovered and measured_area and 'м²' in unit and recovered[2]:
                item['area_partial'] = True
            if converted_door:
                item['door_count'] = True
            item['rate_title'] = work.get('title') or ''
            item['rate'] = {key: work.get(key) for key in ('pressmark', 'title', 'unit_of_measure', 'table_code', 'table_name') if work.get(key)}
            item['resources'] = {key: value for key, value in work.items()
                                 if ('resource' in key.lower() or 'ресурс' in key.lower()) and value is not None}
            item['group_id'] = ('model', group)
            item['group_title'] = group
            item['building_section'] = section_name
            result.append(item)
            for layer in layer_parts[1:]:
                if operation.get('quantity_basis') != 'area' or not re.match(r'\s*грунтовк', layer, re.I):
                    continue
                if any(other is not work and typical_reference._norm((other.get('architecture_operation') or {}).get('component')) == typical_reference._norm(layer)
                       for other in element.get('selected_works') or []):
                    continue
                extra = _position(layer.strip(), unit, quantity, source + '; слой указан в составе работы, без отдельной расценки', section=group)
                extra.update(group_id=('model', group), group_title=group, rate_title='', building_section=section_name)
                extra['volume_source'] = item['volume_source'] + '; площадь слоя принята по площади конструкции'
                if recovered and recovered[2]:
                    extra['area_partial'] = True
                result.append(extra)
        indices = element.get('source_indices') or []
        if not indices or not included_scopes or not 0 <= indices[0] < len(included_scopes):
            continue
        scopes = {str(scope.get('id')): scope for scope in included_scopes[indices[0]].get('architecture_components') or []}
        represented = {str(layer.get('id')) for work in element.get('selected_works') or []
                       for layer in ((work.get('architecture_operation') or {}).get('source_layers') or
                                     [work.get('architecture_operation') or {}])}
        for decision in element.get('component_decisions') or []:
            component_id = str(decision.get('component_id'))
            scope = scopes.get(component_id) or {}
            if (decision.get('decision') != 'included' or component_id in represented or
                    scope.get('role') not in ('primer', 'paint', 'plaster', 'putty', 'finish', 'adhesive') or
                    scope.get('quantity_basis') != 'area' or not scope.get('name')):
                continue
            recovered = area_corrections.get(element_index)
            raw = (element.get('element') or {}).get('row') or {}
            if not recovered and raw.get('QTO_bbox::Площадь_поверхности_м2') and not (
                    raw.get('QTO_geom::Площадь_облицовки_м2') or raw.get('QTO_geom::Площадь_стены_м2')):
                continue
            area = recovered[0] if recovered else (element.get('group_quantity') or {}).get('area_m2')
            if not area:
                continue
            source = '; '.join([path.name, group, 'Слой включён в расценку ' + str(decision.get('included_in') or ''),
                                'Площадь слоя по геометрии конструкции'])
            item = _position(scope['name'], 'м2', area * (scope.get('component_repetitions') or 1), source, section=group)
            item.update(group_id=('model', group), group_title=group, rate_title='', building_section=section_name)
            item['volume_source'] = 'IFC: площадь конструкции; слой включён в расценку'
            if recovered and recovered[2]:
                item['area_partial'] = True
            result.append(item)
    return result


def _customer_positions(rows, filename):
    result = []
    for row_index, row in enumerate(rows):
        source = row.get('source') or {}
        location = ', '.join(filter(None, [filename,
            f"стр. {row['page']}" if row.get('page') else '',
            f"лист {row['sheet']}" if row.get('sheet') else '',
            source.get('cell', ''), str(row.get('pos') or '')]))
        value = row.get('volume_now')
        if value is None and not row.get('has_current'):
            value = row.get('volume_was')
        name = row.get('name') or ''
        section = row.get('subsection') or row.get('section') or ''
        parts = re.split(r'(?<![\d.,])(?:[1-9]|1\d)\.\s*(?=[А-Яа-яЁё])', name)
        references = [part.strip(' ,;') for part in parts[1:] if re.match(r'^\s*см\.\s', part, re.I)]
        layers = [part for part in parts[1:] if not re.match(r'^\s*см\.\s', part, re.I)]
        if references:
            location += '; ' + '; '.join(references)
        original = _position(name, row.get('unit'), value, location,
                             row.get('pressmark') or row.get('code') or '', section)
        field = 'текущий объём' if row.get('volume_now') is not None else 'предыдущий объём' if value is not None else 'объём не указан'
        original['volume_source'] = 'ВОР заказчика: ' + field + '; ' + ', '.join(filter(None, [
            f"стр. {row['page']}" if row.get('page') else '',
            f"лист {row['sheet']}" if row.get('sheet') else '',
            f"поз. {row['pos']}" if row.get('pos') else '', source.get('cell', '')]))
        is_assembly = bool(layers and original['unit'] == 'м²' and
                           (len(parts) >= 3 or _construction_mark(parts[0]) or
                            re.search(r'\bпирог\b', parts[0], re.I)))
        title = parts[0] if is_assembly else name
        title += ' ' + ' '.join(str(note) for note in row.get('notes', []) if note)[:300]
        original.update(group_id=('customer', row_index), group_title=title,
                        is_assembly=is_assembly, building_section=_building_section(
                            row.get('section'), row.get('subsection'), row.get('source_context'),
                            row.get('construction'), row.get('name'), ' '.join(row.get('notes') or [])))
        result.append(original)
        # A numbered layer in an area-based assembly uses the assembly area;
        # never infer lengths, counts, or material volumes from that area.
        if not is_assembly:
            continue
        for layer in layers:
            layer = layer.strip(' ,;')
            if not layer:
                continue
            item = _position(layer, row.get('unit'), value,
                             location + '; площадь слоя принята по площади конструкции', section=section)
            item.update(group_id=('customer', row_index), group_title=title, is_layer=True,
                        building_section=original['building_section'])
            item['volume_source'] = original['volume_source'] + '; площадь слоя принята по площади конструкции'
            result.append(item)
    return result


def _group_evidence(item):
    name = item['name']
    if re.match(r'каркасн\w*\s+облицовк', typical_reference._norm(name)):
        return name + ' ' + item.get('rate_title', '')
    return name


def _construction_groups(*collections):
    groups = defaultdict(list)
    for positions in collections:
        for item in positions:
            groups[item.get('group_id', ('item', id(item)))].append(item)
    candidates = defaultdict(set)
    brands = defaultdict(set)
    products = defaultdict(set)
    descriptors = []
    for group in groups.values():
        first = group[0]
        subsection = typical_reference.match_group(first['section'], first.get('group_title', ''),
                                                    [_group_evidence(item) for item in group if not item.get('is_assembly')])
        mark = _construction_mark(first.get('group_title', ''))
        text = typical_reference._group_text(first.get('group_title', '')).replace('гипслок', 'gipslock')
        terms = set(re.findall(r'[a-z][a-z0-9]{3,}|\d{3,}', text)) - {'krst', 'type'}
        works = set().union(*(typical_reference._tokens(item['name']) for item in group if not item.get('is_assembly')))
        codes = {typical_reference._norm(item['code']) for item in group if item['code']}
        descriptors.append((first.get('group_id'), mark, terms, works, codes))
        if mark:
            text = first.get('group_title', '') + ' ' + ' '.join(item['name'] for item in group)
            brands[mark].update(set(re.findall(r'[a-z]{4,}', text.casefold())) - {'krst', 'type'})
        if mark and subsection:
            candidates[mark].add(subsection)
        if subsection and subsection.startswith('Подраздел 8.') and 'прочее' not in typical_reference._norm(subsection):
            for item in group:
                if re.search(r'плитк|керамогранит', typical_reference._norm(item['name'])):
                    for brand in set(re.findall(r'[a-z]{4,}', item['name'].casefold())) - {'krst', 'type'}:
                        products[brand].add(subsection)
    result = {}
    for mark, values in candidates.items():
        specific = {value for value in values if 'прочее' not in typical_reference._norm(value)}
        choices = specific or values
        if len(choices) == 1:
            result[mark] = next(iter(choices))
    for mark, words in brands.items():
        if mark in result or mark in candidates or not words:
            continue
        family = mark.split('.')[0]
        related = {subsection for other, subsection in result.items()
                   if other.split('.')[0] == family and words & brands[other]}
        if len(related) == 1:
            result[mark] = related.pop()
    result.update({('floor_tile', brand): next(iter(values)) for brand, values in products.items() if len(values) == 1})
    customer_groups = [(mark, terms, works, codes) for group_id, mark, terms, works, codes in descriptors
                       if group_id and group_id[0] == 'customer' and mark]
    for group_id, mark, terms, works, codes in descriptors:
        if not group_id or group_id[0] != 'model' or mark:
            continue
        scores = defaultdict(int)
        for customer_mark, customer_terms, customer_works, customer_codes in customer_groups:
            common = terms & customer_terms
            if (len(common) >= 3 and any(term.isdigit() for term in common) and
                    any(not term.isdigit() for term in common) and
                    len(works & customer_works) >= 2 and
                    (not codes or not customer_codes or bool(codes & customer_codes)) and
                    ('gipslock' not in terms or 'gipslock' in customer_terms)):
                scores[customer_mark] = max(scores[customer_mark], len(common))
        ranked = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)
        if ranked and (len(ranked) == 1 or ranked[0][1] > ranked[1][1] + 1):
            result[('group_mark', group_id)] = ranked[0][0]
    return result


def _project_variant(item, subsection, reference_rows):
    text = typical_reference._norm(item['name'])
    if (subsection and 'армстронг' in typical_reference._norm(subsection) and item['unit'] == 'м²' and
            'панел' in text and 'минерал' in text):
        anchors = [row for row in reference_rows if row['subsection'] == subsection and
                   'армстронг' in typical_reference._norm(row['name'])]
        if len(anchors) == 1:
            return anchors[0], 'Потолочные панели из минерального волокна'
    if subsection and 'облицовки на металлокаркасе' in typical_reference._norm(subsection) and item['unit'] == 'м²':
        anchors = [row for row in reference_rows if row['subsection'] == subsection and
                   typical_reference._norm(row['name']) == 'облицовки на металлокаркасе']
        if len(anchors) == 1:
            if re.search(r'^облицовк\w*\s+стен\w*\s+панел', text):
                return anchors[0], 'Стеновые панели облицовки'
            if re.search(r'подсистем|каркас', text) and re.search(r'профил|стоеч|металл', text):
                return anchors[0], 'Подсистема стеновой облицовки из профилей'
            if re.search(r'панел', text):
                return anchors[0], 'Стеновые панели облицовки'
    if not subsection or item['unit'] != 'м²' or 'штукатур' not in text:
        return None, ''
    if not re.search(r'цементно[\s-]*песчан|цементн\w*\s+штукатур|штукатур\w*\s+ц\.?\s*п\.?', text):
        return None, ''
    thickness = re.search(r'(\d+(?:[.,]\d+)?)\s*мм\b', text)
    if not thickness:
        return None, ''
    anchors = [row for row in reference_rows if row['subsection'] == subsection and
               re.search(r'штукатур\w*\s+ц\.\s*п\.', typical_reference._norm(row['name'])) and
               'м²' in {normalize_positions([{'unit': part.strip(), 'quantity': 1}])[0]['unit']
                        for part in row.get('unit', '').split('/')}]
    if len(anchors) != 1:
        return None, ''
    return anchors[0], f"Штукатурка цементно-песчаная, {thickness.group(1).replace(',', '.')} мм"


def _allocate(positions, shared_groups=None):
    reference_rows = typical_reference.rows()
    by_identity = {id(row): index for index, row in enumerate(reference_rows)}
    buckets, unresolved = defaultdict(list), []
    groups = defaultdict(list)
    for index, item in enumerate(positions):
        groups[item.get('group_id', ('item', index))].append(item)
    for group in groups.values():
        first = group[0]
        mark = _construction_mark(first.get('group_title', ''))
        mark = mark or (shared_groups or {}).get(('group_mark', first.get('group_id')), '')
        subsection = typical_reference.match_group(first['section'], first.get('group_title', ''),
                                                    [_group_evidence(item) for item in group if not item.get('is_assembly')])
        shared_subsection = (shared_groups or {}).get(mark)
        if not subsection or 'прочее' in typical_reference._norm(subsection):
            subsection = shared_subsection or subsection
        scope = typical_reference._group_text(first['section'] + ' ' + first.get('group_title', ''))
        if (not subsection or 'прочее' in typical_reference._norm(subsection)) and re.search(r'отделка полов|\bпол[ыауе ]|опл\b|о\s*пл\b', scope):
            brands = {brand for item in group if re.search(r'плитк|керамогранит', typical_reference._norm(item['name']))
                      for brand in re.findall(r'[a-z]{4,}', item['name'].casefold())}
            known = {(shared_groups or {}).get(('floor_tile', brand)) for brand in brands}
            known.discard(None)
            if len(known) == 1:
                subsection = known.pop()
        for item in group:
            if item.get('is_assembly'):
                continue
            item_subsection = subsection
            terms = typical_reference._tokens(item['name'])
            if ((subsection and subsection.startswith('Подраздел 4.') or
                 not subsection and re.search(r'кровл|базовая крыша', typical_reference._group_text(first.get('group_title', '')))) and
                    terms & {'праймер', 'пароизоляция', 'теплоизоляция', 'гидроизоляция', 'утеплитель'}):
                roof_groups = {row['subsection'] for row in reference_rows if
                               'устройство кровельного пирога' in typical_reference._norm(row['subsection'])}
                if len(roof_groups) == 1:
                    item_subsection = next(iter(roof_groups))
            target, variant = _project_variant(item, item_subsection, reference_rows)
            if target is None:
                target = typical_reference.match(item['name'], item['code'], item['section'], item['unit'],
                                                 item.get('rate_title', ''), subsection=item_subsection,
                                                 exact_only=not item_subsection and 'group_id' in item)
            if (target is None and item_subsection and item['unit'] == 'м²' and
                    typical_reference._tokens(item['name']) & {'алюминиевый', 'стальной'} and
                    'кассет' in typical_reference._norm(first.get('group_title', ''))):
                targets = [row for row in reference_rows if row['subsection'] == item_subsection and
                           'кассета' in typical_reference._tokens(row['name'])]
                if len(targets) == 1:
                    target = targets[0]
            if target is None and item_subsection and item.get('door_count'):
                targets = [row for row in reference_rows if row['subsection'] == item_subsection and
                           typical_reference._norm(row['name']).startswith('установка дверных блоков')]
                if len(targets) == 1:
                    target = targets[0]
            if (target is None and item_subsection and item['unit'] == 'м²' and
                    'керамогранит' in typical_reference._tokens(item_subsection) and
                    typical_reference._norm(item['name']).startswith('плитка ') and
                    'керамическ' not in typical_reference._norm(item['name'])):
                targets = [row for row in reference_rows if row['subsection'] == item_subsection and
                           {'керамогранит', 'плитка'} <= typical_reference._tokens(row['name'])]
                if len(targets) == 1:
                    target = targets[0]
            if (target is None and item_subsection and item['unit'] == 'м²' and
                    typical_reference._tokens(item['name']) & {'алюминиевый', 'стальной'} and
                    re.search(r'парапетн\w*\s+крышк',
                              typical_reference._group_text(first.get('group_title', '')))):
                targets = [row for row in reference_rows if row['subsection'] == item_subsection and
                           'покрытия парапетов' in typical_reference._norm(row['name']) and
                           'листового металла' in typical_reference._norm(row['name'])]
                if len(targets) == 1:
                    target = targets[0]
            if target is None and item_subsection and item['unit_status'] == 'converted':
                candidates = [row for row in reference_rows if row['subsection'] == item_subsection]
                if candidates:
                    target = candidates[-1]
                    variant = item['name'] + (f" [{item['code']}]" if item['code'] else '')
                    item['group_only'] = True
            if target is None or item['unit_status'] != 'converted':
                unresolved.append(item)
            else:
                if (not item.get('group_only') and typical_reference._norm(item['name']) != typical_reference._norm(target['name']) and
                        typical_reference._norm(item['code']) not in {typical_reference._norm(c) for c in target['codes']}):
                    item['match_note'] = 'Типовая позиция подобрана по группе и виду работы; параметры приведены в источнике.'
                key = (by_identity[id(target)], item['unit'], mark, variant)
                buckets[key].append(item)
    for key, items in list(buckets.items()):
        codes = {typical_reference._norm(item['code']) for item in items if item['code']}
        if len(codes) > 1:
            del buckets[key]
            for item in items:
                rate = item['code'] or 'расценка не указана'
                separated = (*key[:3], (key[3] + ' ' if key[3] else '') + '[' + rate + ']')
                buckets[separated].append(item)
    return buckets, unresolved


def _write_workbook(path, buckets, unresolved, keys):
    book = Workbook()
    sheet = book.active
    sheet.title = 'ВОР АР'
    sheet.append(['Типовая ВОР АР'])
    sheet.append(['№', 'Наименование работ', 'Ед. изм.', 'Объём', 'Расчёт объёма', 'Источник объёма', 'Параметр от ВОР к ТСН', 'Значения параметров'])
    sheet.append(['1', '2', '3', '4', '5', '6', '7', '8'])
    header = PatternFill('solid', fgColor='DCE6F1')
    for cell in sheet[2]:
        cell.font = Font(bold=True)
        cell.fill = header
        cell.alignment = Alignment(wrap_text=True, vertical='center')
    previous_section = previous_subsection = None
    for index, ref in enumerate(typical_reference.rows()):
        if ref['section'] != previous_section:
            sheet.append([ref['section']]); previous_section = ref['section']; previous_subsection = None
        if ref['subsection'] != previous_subsection:
            sheet.append([ref['subsection']]); previous_subsection = ref['subsection']
        variants = sorted((unit, mark, variant) for idx, unit, mark, variant in keys if idx == index)
        nested = len(variants) > 1 or any(mark or variant for _, mark, variant in variants)
        if nested:
            sheet.append([ref['number'], ref['name'], '', None, '', '', '', '',
                          '', '', '', '', '', index + 1, '', ''])
        for unit, mark, variant in variants or [('', '', '')]:
            items = buckets.get((index, unit, mark, variant), [])
            values = [item['quantity'] for item in items]
            complete = bool(items) and all(value is not None and not item.get('area_partial')
                                           for item, value in zip(items, values))
            quantity = sum(value for value in values if value is not None) if any(value is not None for value in values) else None
            calculation = ' + '.join(f"{v:g}" for v in values if v is not None)
            if calculation and quantity is not None:
                calculation += f' = {quantity:g} {unit}'
            source = '\n'.join(f"{item['name']}: {item['source']}" for item in items)
            if any(item.get('group_only') for item in items):
                source = 'Работа добавлена в подраздел без соответствия типовой позиции.\n' + source
            for label, field in (('Расценка', 'rate'), ('Ресурсы', 'resources')):
                for value in dict.fromkeys(json.dumps(item[field], ensure_ascii=False, sort_keys=True)
                                           for item in items if item.get(field)):
                    source += f'\n{label}: {value}'
            if any(item.get('match_note') for item in items):
                source = 'Типовая позиция подобрана по группе и виду работы; параметры приведены в источнике.\n' + source
            if items and mark:
                source = f'Группа конструкции: {mark}\n' + source
            if items and not complete:
                source = 'Неполные данные: исходные объёмы или состав группы указаны не полностью.\n' + source
            descriptions = '\n'.join(dict.fromkeys(item['name'] for item in items))
            rates = {json.dumps(item['rate'], ensure_ascii=False, sort_keys=True)
                     for item in items if item.get('rate')}
            rate = json.loads(next(iter(rates))) if len(rates) == 1 else {}
            sheet.append(['' if nested else ref['number'], variant or ref['name'], unit, quantity, calculation, source, '', descriptions,
                          rate.get('pressmark', ''), rate.get('title', ''), rate.get('unit_of_measure', ''), '',
                          rate.get('table_name', ''), index + 1, mark, variant,
                          '\n'.join(dict.fromkeys(item.get('volume_source', '') for item in items if item.get('volume_source')))])
            if nested:
                sheet.cell(sheet.max_row, 2).alignment = Alignment(
                    indent=0 if any(item.get('group_only') for item in items) else 1,
                    vertical='top', wrap_text=True)
    if unresolved:
        sheet.append(['Раздел 999. Не распределено по типовому ВОР'])
        for index, item in enumerate(unresolved, 1):
            note = 'Раздел типовой ВОР или единица измерения не определены по исходным данным. ' + item['source']
            sheet.append([1000000 + index, item['name'], item['original_unit'], item['original_quantity'], '', note,
                          '', '', '', '', '', '', '', '', '', '', item.get('volume_source', '')])
    for row in sheet.iter_rows(min_row=4):
        if row[0].value and not row[1].value:
            for cell in row:
                cell.fill = PatternFill('solid', fgColor='E8EEF5')
                cell.font = Font(bold=True)
        for cell in row:
            if isinstance(cell.value, str) and cell.value.startswith('='):
                cell.value = "'" + cell.value
            cell.alignment = Alignment(vertical='top', wrap_text=True, indent=cell.alignment.indent or 0)
    for col, width in enumerate((16, 62, 16, 18, 30, 75, 24, 35), 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = 'D4'
    for column in ('I', 'J', 'K', 'L', 'M', 'N', 'O', 'P', 'Q'):
        sheet.column_dimensions[column].hidden = True
    sheet.auto_filter.ref = f'A2:H{sheet.max_row}'
    audit = book.create_sheet('Источники работ')
    audit.append(['Группа', 'Работа', 'Ед. изм.', 'Объём', 'Расценка', 'Ресурсы', 'Источник'])
    for item in [item for entries in buckets.values() for item in entries] + list(unresolved):
        values = [item.get('group_title', ''), item['name'], item['original_unit'], item['original_quantity'],
                  json.dumps(item.get('rate') or {}, ensure_ascii=False),
                  json.dumps(item.get('resources') or {}, ensure_ascii=False), item['source']]
        audit.append(["'" + value if isinstance(value, str) and value.startswith('=') else value for value in values])
    audit.freeze_panes = 'C2'
    audit.auto_filter.ref = f'A1:G{audit.max_row}'
    from ..vor_generation.workbook import save_vor
    save_vor(book, path)
    book.close()


def compare_rows(generated, customer):
    """Pair by reference row and unit; never pair independently unresolved rows."""
    def volume_source(row, customer_side=False):
        if not row:
            return ''
        if row.get('volumeSource'):
            return row['volumeSource']
        reason = row.get('reason') or ''
        fields = list(dict.fromkeys(re.findall(r'Сумма по элементам IFC:\s*([^;\n]+)', reason, re.I)))
        if fields:
            return 'IFC: ' + ', '.join('поле «' + field.strip() + '»' for field in fields)
        pages = sorted(set(re.findall(r'стр\.\s*(\d+)', reason)), key=int)
        if customer_side and (pages or '.pdf' in reason.lower() or '.xlsx' in reason.lower()):
            return 'ВОР заказчика: объём' + ('; стр. ' + ', '.join(pages) if pages else '')
        return 'Источник объёма не указан'

    def compare_one(g, c):
        source = g or c
        gv, cv = (g or {}).get('quantity'), (c or {}).get('quantity')
        partial_g = (g or {}).get('quantityStatus') == 'partial_data'
        partial_c = (c or {}).get('quantityStatus') == 'partial_data'
        difference = None if gv is None or cv is None or partial_g or partial_c else cv - gv
        status = ('only_project' if g is None else 'only_ifc' if c is None else
                  'ifc_quantity_incomplete' if partial_g else 'project_quantity_incomplete' if partial_c else
                  'no_quantity' if difference is None else 'matched' if abs(difference) < 1e-6 else 'quantity_mismatch')
        names_g = (g or {}).get('estimateParameterValues', '')
        names_c = (c or {}).get('estimateParameterValues', '')
        def materials(text):
            text = typical_reference._norm(text)
            return {kind for kind, terms in {
                'гкл': ('гкл', 'гипсокартон'), 'гвл': ('гвл', 'гипсоволокн'),
                'сталь': ('сталь', 'стальн'), 'алюминий': ('алюмин',),
                'акрил': ('акрил',), 'эпоксид': ('эпоксид',),
            }.items() if any(term in text for term in terms)}
        mg, mc = materials(names_g), materials(names_c)
        material_difference = bool(g and c and any(
            mg & family and mc & family and mg & family != mc & family
            for family in ({'гкл', 'гвл'}, {'сталь', 'алюминий'}, {'акрил', 'эпоксид'})))
        def thicknesses(text):
            return set(re.findall(r'(\d+(?:[.,]\d+)?)\s*мм\b', typical_reference._norm(text)))
        tg, tc = thicknesses(names_g), thicknesses(names_c)
        thickness_difference = bool(g and c and tg and tc and tg != tc)
        differences = []
        if material_difference:
            differences.append({'label': 'Материал', 'generated': ', '.join(sorted(mg)), 'customer': ', '.join(sorted(mc))})
        if thickness_difference:
            differences.append({'label': 'Размеры, мм', 'generated': ', '.join(sorted(tg)), 'customer': ', '.join(sorted(tc))})
        def colours(text):
            return set(re.findall(r'(?:ral|рал)\s*[-:]?\s*(\d{4})\b', typical_reference._norm(text)))
        cg, cc = colours(names_g), colours(names_c)
        if g and c and cg and cc and cg != cc:
            differences.append({'label': 'Цвет RAL', 'generated': ', '.join(sorted(cg)), 'customer': ', '.join(sorted(cc))})
        needs_check = bool(differences)
        return {**source, 'architectureComparison': True,
                'generatedWork': (g or {}).get('work', ''), 'customerWork': (c or {}).get('work', ''),
                'generatedQuantity': gv, 'customerQuantity': cv, 'difference': difference,
                'differencePercent': None if difference is None or not gv else difference / abs(gv) * 100,
                'generatedSourceRow': (g or {}).get('sourceRow'), 'customerSourceRow': (c or {}).get('sourceRow'),
                'generatedCalculation': (g or {}).get('calculation', ''), 'customerCalculation': (c or {}).get('calculation', ''),
                'generatedVolumeSource': volume_source(g), 'customerVolumeSource': volume_source(c, True),
                'modelReason': (g or {}).get('reason', ''), 'comments': (c or {}).get('reason', ''),
                'generatedEstimateParameterValues': names_g, 'customerEstimateParameterValues': names_c,
                'parameterComparison': {'status': 'mismatch' if needs_check else 'not_applicable',
                    'differences': differences,
                    'missingGenerated': [], 'missingCustomer': []},
                'generatedRates': (g or {}).get('rates', {}), 'customerRates': (c or {}).get('rates', {}),
                'status': 'parameters_mismatch' if needs_check else status,
                'isDifferent': status != 'matched' or needs_check, 'detail': {},
                'comparisonConfidence': 'Одна позиция типового ВОР АР' if g and c else 'Пара отсутствует'}
    def key(row):
        return (row.get('architectureReferenceId'), row.get('unit'), row.get('architectureGroup') or '',
                row.get('architectureVariant') or '')
    ours = {key(r): r for r in generated if not r.get('isSeparator') and r.get('section') != 'Раздел 999. Не распределено по типовому ВОР'}
    theirs = {key(r): r for r in customer if not r.get('isSeparator') and r.get('section') != 'Раздел 999. Не распределено по типовому ВОР'}
    def present(row):
        return row and (row.get('quantity') is not None or row.get('reason'))
    ours = {k: v for k, v in ours.items() if present(v)}
    theirs = {k: v for k, v in theirs.items() if present(v)}
    result = []
    for k in list(ours):
        if k in theirs:
            result.append(compare_one(ours.pop(k), theirs.pop(k)))

    def operation(row):
        text = typical_reference._norm(row.get('estimateParameterValues') or row.get('work'))
        if re.search(r'грунтовк|праймер', text):
            kind = 'грунтовка глубокого проникновения' if 'глубок' in text else 'грунтовка универсальная' if 'универсальн' in text else ''
        elif re.search(r'шпатл|шпакл', text):
            kind = 'шпаклевка цементная' if 'цементн' in text else ''
        elif re.search(r'краск|окраск|покраск', text):
            kind = 'окраска'
        else:
            return None
        if not kind or not row.get('architectureGroup'):
            return None
        return (row.get('subsection'), row['architectureGroup'], row.get('unit'), kind)

    operations = defaultdict(lambda: [[], []])
    for side, source in enumerate((ours, theirs)):
        for k, row in source.items():
            op = operation(row)
            if op and row.get('quantity') is not None:
                operations[op][side].append((k, row))
    for op, (gs, cs) in operations.items():
        if not gs or not cs:
            continue
        # Compare actual product and colour when both descriptions provide them.
        def features(members):
            text = ' '.join(typical_reference._norm(row.get('estimateParameterValues') or row.get('work')) for _, row in members)
            return (set(re.findall(r'(?<![а-яa-z])[a-z]{4,}(?![а-яa-z])', text)) - {'ral', 'analog'},
                    set(re.findall(r'(?:ral|рал)\s*[-:]?\s*(\d{4})', text)))
        left, right = features(gs), features(cs)
        if any(a and b and a != b for a, b in zip(left, right)):
            continue
        if op[-1] == 'окраска' and (any(len(values) > 1 for values in left + right) or
                not any(a and a == b for a, b in zip(left, right))):
            continue
        def combine(members):
            first = dict(members[0][1])
            first['quantity'] = sum(row['quantity'] for _, row in members)
            first['calculation'] = ' + '.join(f"{row['quantity']:g} [строка {row['sourceRow']}]" for _, row in members if row.get('sourceRow'))
            for field in ('reason', 'estimateParameterValues', 'volumeSource'):
                first[field] = '\n'.join(dict.fromkeys(row.get(field, '') for _, row in members if row.get(field)))
            if any(row.get('quantityStatus') == 'partial_data' for _, row in members):
                first['quantityStatus'] = 'partial_data'
            return first
        comparison = compare_one(combine(gs), combine(cs))
        comparison.update(comparisonConfidence='Один вид работы в одной группе конструкции; исходные строки сохранены.',
                          generatedSourceRows=[row['sourceRow'] for _, row in gs if row.get('sourceRow')],
                          customerSourceRows=[row['sourceRow'] for _, row in cs if row.get('sourceRow')])
        if len(gs) > 1 or len(cs) > 1:
            comparison.update(isAggregate=True, generatedSourceRow=None, customerSourceRow=None)
        for k, _ in gs: ours.pop(k)
        for k, _ in cs: theirs.pop(k)
        result.append(comparison)

    def similarity(a, b):
        if a['unit'] != b['unit'] or a.get('subsection') != b.get('subsection'):
            return 0
        ga, gb = a.get('architectureGroup') or '', b.get('architectureGroup') or ''
        if ga != gb:
            return 0
        same_reference = a.get('architectureReferenceId') == b.get('architectureReferenceId')
        if not same_reference and (not ga or not (a.get('architectureVariant') or b.get('architectureVariant'))):
            return 0
        va, vb = a.get('architectureVariant') or '', b.get('architectureVariant') or ''
        if not va and not vb:
            return 1
        def clean(text):
            text = typical_reference._repair_words(text)
            text = re.sub(r'\bили\s+аналог\b', '', text)
            return re.sub(r'[^а-яa-z0-9]+', '', text)
        left = clean((a.get('estimateParameterValues') if not same_reference else va) or a.get('work', ''))
        right = clean((b.get('estimateParameterValues') if not same_reference else vb) or b.get('work', ''))
        if not left or not right:
            return 0
        return SequenceMatcher(None, left, right, autojunk=False).ratio()

    candidates = [(similarity(g, c), kg, kc) for kg, g in ours.items() for kc, c in theirs.items()
                  if kg[1] == kc[1] and (kg[0] == kc[0] or kg[2] and kg[2] == kc[2])]
    candidates = [candidate for candidate in candidates if candidate[0] >= .84]
    for score, kg, kc in sorted(candidates, reverse=True):
        if kg not in ours or kc not in theirs:
            continue
        alternatives = [s for s, ag, ac in candidates if (ag == kg and ac != kc and ac in theirs) or
                        (ac == kc and ag != kg and ag in ours)]
        if alternatives and score - max(alternatives) < .05:
            continue
        row = compare_one(ours.pop(kg), theirs.pop(kc))
        row['comparisonConfidence'] = 'Совпадение работы по подразделу и описанию; различия описаний сохранены.'
        result.append(row)
    grouped = defaultdict(lambda: [[], []])
    for side, source in enumerate((ours, theirs)):
        for k, row in source.items():
            if (row.get('quantity') is not None and row.get('sourceRow') is not None and
                    row.get('quantityStatus') != 'partial_data'):
                variant = re.sub(r'[^а-яa-z0-9]+', '',
                                 typical_reference._repair_words(row.get('architectureVariant') or ''))
                grouped[(row.get('architectureReferenceId'), row.get('unit'), variant)][side].append((k, row))
    for groups in grouped.values():
        gs, cs = groups
        if not gs or not cs or all(row.get('architectureGroup') for _, row in gs + cs):
            continue
        rate_sets = [{str((row.get('rates') or {}).get('code') or '').strip() for _, row in members} - {''}
                     for members in (gs, cs)]
        if any(len(rates) > 1 for rates in rate_sets) or all(rate_sets) and rate_sets[0] != rate_sets[1]:
            continue
        def total(members):
            first = dict(members[0][1])
            first['quantity'] = sum(row['quantity'] for _, row in members)
            first['calculation'] = ' + '.join(f"{row['quantity']:g} [строка {row['sourceRow']}]" for _, row in members)
            for field in ('reason', 'estimateParameterValues', 'volumeSource'):
                first[field] = '\n'.join(dict.fromkeys(row.get(field, '') for _, row in members if row.get(field)))
            return first
        aggregate = compare_one(total(gs), total(cs))
        aggregate.update(isAggregate=True, generatedSourceRows=sorted(row['sourceRow'] for _, row in gs),
                         customerSourceRows=sorted(row['sourceRow'] for _, row in cs),
                         generatedSourceRow=None, customerSourceRow=None, elementGroup='Сумма по подразделу',
                         comparisonConfidence='Сумма одинаковой типовой работы; распределение по маркам не задано.')
        for side, members in enumerate((gs, cs)):
            for k, row in members:
                (ours if side == 0 else theirs).pop(k)
                member = compare_one(row if side == 0 else None, row if side == 1 else None)
                member.update(coveredByAggregate=True, isDifferent=False, status='group_component')
                result.append(member)
        result.append(aggregate)
    result.extend(compare_one(row, None) for row in ours.values())
    result.extend(compare_one(None, row) for row in theirs.values())
    for side, source in (('generated', generated), ('customer', customer)):
        for row in source:
            if row.get('section') == 'Раздел 999. Не распределено по типовому ВОР' and not row.get('isSeparator'):
                result.append(compare_one(row if side == 'generated' else None, row if side == 'customer' else None))
    result.sort(key=lambda row: (row.get('architectureReferenceId') or float('inf'),
                                 row.get('architectureGroup') or '', row.get('architectureVariant') or ''))
    return result


def _write_section_comparison(output, generated_file, customer_file, generated, customer, shared_groups):
    from tempfile import TemporaryDirectory
    from openpyxl import load_workbook
    from ..comparison_layout import typical_views
    from ..comparison_typical import compare_workbooks, read_typical_workbook
    from ..final_report import SECTION_SNAPSHOT, _write
    from ..vor_generation.formation_cache import digest
    from ..vor_generation.section_reports import TITLE, UNASSIGNED, _append
    labels = sorted({item.get('building_section') for item in generated + customer if item.get('building_section')})
    if not labels:
        return None
    counts, report_rows = {}, []
    book = load_workbook(output)
    try:
        if TITLE in book:
            del book[TITLE]
        target = book.create_sheet(TITLE)
        with TemporaryDirectory(prefix='architecture-sections-') as folder:
            for label in labels + [UNASSIGNED]:
                g = [item for item in generated if (item.get('building_section') or UNASSIGNED) == label]
                c = [item for item in customer if (item.get('building_section') or UNASSIGNED) == label]
                if not g and not c:
                    continue
                gb, gu = _allocate(g, shared_groups)
                cb, cu = _allocate(c, shared_groups)
                gp, cp = Path(folder) / 'model.xlsx', Path(folder) / 'customer.xlsx'
                keys = set(gb) | set(cb)
                _write_workbook(gp, gb, gu, keys)
                _write_workbook(cp, cb, cu, keys)
                comparison = compare_workbooks(gp, cp)
                if label == UNASSIGNED:
                    # Totals without a section cannot be attributed to an individual section.
                    comparison['rows'] = (compare_rows(read_typical_workbook(gp), []) +
                                          compare_rows([], read_typical_workbook(cp)))
                for row in comparison['rows']:
                    row['sections'] = label
                    if label == UNASSIGNED:
                        row.update(sectionUnassigned=True, difference=None, differencePercent=None,
                                   quantityComparisonStatus='section_unspecified')
                    elif ((row.get('status') == 'only_ifc' and any(not item.get('building_section') for item in customer)) or
                          (row.get('status') == 'only_project' and any(not item.get('building_section') for item in generated))):
                        row['sectionCounterpartUnassigned'] = True
                report_rows.extend(row for row in comparison['rows'] if not row.get('isSeparator'))
                view = typical_views(comparison)
                try:
                    _append(target, view['Типовой ВОР — все строки'], label)
                finally:
                    view.close()
                counts[label] = {'model_works': len(g), 'customer_works': len(c)}
        from ..workbook_notes import move_notes
        move_notes(book)
        from ..vor_generation.workbook import save_vor
        save_vor(book, output)
    finally:
        book.close()
    _write(Path(output).parent / SECTION_SNAPSHOT, {'rows': report_rows, 'sections': list(counts),
        'sources': [digest(generated_file), digest(customer_file)], 'available': True})
    return {'sections': counts, 'unassigned': UNASSIGNED in counts}


def build(root, session, output_path=None, llm=None, on_file=None):
    from .. import vor_comparison
    from ..customer_documents import read_vor
    from ..vor_generation.typical_fill import GENERATED_FILENAME, CUSTOMER_FILENAME, OUTPUT_FILENAME
    from ..vor_generation.session_typical import _compare_sources
    final = root / vor_comparison.FINAL_WORKS_JSON
    if not final.is_file():
        raise ValueError('Для типовой ВОР АР нужен сформированный перечень работ выбранного запуска.')
    vor_path = session.get('vor_file_path') or vor_comparison._find_vor_pdf(str(root))
    report = {}
    if vor_path and Path(vor_path).is_file():
        customer_rows = read_vor(vor_path, report=report)
    else:
        customer_rows, _ = vor_comparison._load_vor_rows(str(root))
    if not customer_rows:
        raise ValueError('ВОР застройщика не разобран: проверьте загруженный документ.')
    generated_positions = _model_positions(final, session)
    if not generated_positions:
        raise ValueError('Сформированный перечень не содержит работ.')
    customer_positions = _customer_positions(customer_rows, Path(vor_path or 'ВОР заказчика').name)
    shared_groups = _construction_groups(generated_positions, customer_positions)
    ours, unresolved_ours = _allocate(generated_positions, shared_groups)
    theirs, unresolved_theirs = _allocate(customer_positions, shared_groups)
    keys = set(ours) | set(theirs)
    generated, customer = root / GENERATED_FILENAME, root / CUSTOMER_FILENAME
    _write_workbook(generated, ours, unresolved_ours, keys)
    if on_file: on_file(generated)
    _write_workbook(customer, theirs, unresolved_theirs, keys)
    if on_file: on_file(customer)
    result = _compare_sources(generated, customer, output_path or root / OUTPUT_FILENAME, llm, architecture=True)
    sections = _write_section_comparison(Path(result['file']), generated, customer,
                                         generated_positions, customer_positions, shared_groups)
    if sections:
        result['sectionComparison'] = sections
    if on_file: on_file(result['file'])
    result.update(source_files=[{'kind': 'generated', 'file': str(generated)}, {'kind': 'customer', 'file': str(customer)}],
                  formation='architecture_works', cacheHit=False,
                  generated={'unresolved': len(unresolved_ours)}, customer={'unresolved': len(unresolved_theirs)},
                  documentImport={**report.get('stats', {}), 'status': report.get('status', 'ready'),
                                  'warnings': [dict(location=i.get('location', ''), message=i.get('message', ''))
                                               for i in report.get('issues', []) if i.get('kind') in ('unparsed_table', 'unparsed_rows', 'semantic_fallback_failed')]})
    return result
