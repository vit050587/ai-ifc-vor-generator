"""Compare completed standard VOR workbooks without rebuilding their rows."""
from collections import OrderedDict, defaultdict
from pathlib import Path
import json
import re
import unicodedata
from openpyxl import load_workbook
from .works_comparison.units import normalize_positions
from .vor_generation.quantity import source_summary

VERSION = 35
FILES = ('typical_generated.xlsx', 'typical_customer.xlsx')
NATIVE_FILES = ('Сформированный_ВОР.xlsx', 'ВОР_заказчика.xlsx')


def norm(value):
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', str(value or '')).lower().replace('ё', 'е')).strip()


def read_typical_workbook(path):
    workbook = load_workbook(path, read_only=False, data_only=True)
    try:
        architecture = 'ВОР АР' in workbook.sheetnames
        sheet = workbook['ВОР АР'] if architecture else workbook['ВОР КР_ЖС']
        part = section = subsection = group = parent = parking = component = ''
        result = []
        for index, values in enumerate(sheet.iter_rows(min_row=4, max_col=17 if architecture else 13, values_only=True), 4):
            # Preserved source-audit rows are not additional construction
            # groups. They must not make an otherwise unique match ambiguous.
            if sheet.row_dimensions[index].hidden:
                continue
            number, name, unit, quantity, calculation, reason, parameters, parameter_values = values[:8]
            unit_link = sheet.cell(index, 3).hyperlink
            if unit_link and unit == unit_link.location and unit_link.tooltip == 'Открыть пояснение':
                unit = None
            number = str(number).strip() if number is not None else ''
            name = str(name).strip() if name is not None else ''
            if number and not name:
                heading = norm(number)
                parent = component = ''
                if heading.startswith(('подраздел ', 'подраздел.')):
                    subsection, group = number, ''
                elif heading.startswith(('раздел ', 'раздел.')):
                    section, subsection, group = number, '', ''
                elif heading.startswith(('подземная часть', 'надземная часть')) or heading.startswith('часть здания:') or heading == 'автостоянка':
                    if heading.startswith('часть здания:'):
                        # A standalone source scope after the parking template
                        # is not a construction belonging to that parking area.
                        parking = ''
                    if heading == 'автостоянка':
                        parking = number
                        part, section = number, ''
                    else:
                        part = ' / '.join(filter(None, [parking, number]))
                        if not parking:
                            section = ''
                    subsection = group = ''
                else:
                    group = number
                    if 'лестниц' in norm(subsection):
                        from .vor_generation.mapping import stair_component
                        detected = stair_component(number)
                        component = {'flight':'Лестничные марши','landing':'Лестничные площадки',
                                     'combined':'Лестничные марши и площадки'}.get(detected, '')
                continue
            context = dict(part=part, section=section, subsection=subsection, elementGroup=group)
            if not number and not name and not unit and quantity is None:
                # Preserve separators after the header, including completely empty template rows.
                result.append({**context, 'sourceRow': index, 'isSeparator': True})
                continue
            kind = 'resource' if re.fullmatch(r'\d+[.,]\d+', number) else 'work' if re.fullmatch(r'\d+', number) else 'variant'
            if kind == 'work':
                parent = name
                if 'лестниц' in norm(subsection):
                    from .vor_generation.mapping import stair_component
                    detected = stair_component(name)
                    if detected:
                        component = {'flight':'Лестничные марши','landing':'Лестничные площадки',
                                     'combined':'Лестничные марши и площадки'}[detected]
            if component:
                context['elementGroup'] = ' → '.join(filter(None,[group,component]))
            value = None
            normalized_unit = str(unit or '').strip()
            if quantity is not None and str(quantity).strip() not in ('', '-', '—', '…'):
                if isinstance(quantity, str):
                    quantity = float(quantity.replace('\u00a0', '').replace(' ', '').replace(',', '.'))
                normalized = normalize_positions([{'unit': normalized_unit, 'quantity': quantity}])[0]
                value, normalized_unit = normalized['quantity'], normalized['unit']
            else:
                normalized_unit = normalize_positions([{'unit': normalized_unit, 'quantity': 0}])[0]['unit']
            result.append({**context, 'sourceRow': index, 'code': number, 'work': name,
                           'kind': kind, 'parentWork': parent if kind != 'work' else '',
                           'unit': normalized_unit, 'quantity': value, 'reason': str(reason or ''),
                           'estimateParameters': str(parameters or ''),
                           'estimateParameterValues': str(parameter_values or ''),
                           'quantityStatus': 'partial_data' if 'Неполные данные:' in str(reason or '') else 'estimated' if any(marker in str(reason or '') for marker in ('Оценка', 'не подтверждены проектными данными')) else 'calculated' if value is not None else 'missing_data',
                           'sourceFile': Path(path).name})
            result[-1]['calculation'] = str(calculation or '')
            result[-1]['rates'] = dict(zip(('code', 'title', 'unit', 'quantity', 'source'), values[8:13]))
            if architecture:
                result[-1]['architectureReferenceId'] = values[13]
                result[-1]['architectureGroup'] = values[14]
                result[-1]['architectureVariant'] = values[15]
                result[-1]['volumeSource'] = str(values[16] or '')
                if values[14]:
                    result[-1]['elementGroup'] = str(values[14])
        return result
    finally:
        workbook.close()


def scope(row):
    return tuple(norm(row.get(k)) for k in ('part', 'section', 'subsection', 'elementGroup'))


def _layer_role(work):
    from .vor_generation.mapping import preparation
    name = norm(work)
    if preparation(name):
        return 'керамзитобетон' if 'керамзит' in name else 'подбетонка'
    if 'стяжк' in name and re.search('цпс|цементно.песчан', name):
        grade = re.search(r'\b[мm]\s*(\d{2,3})\b', name)
        if grade:
            return 'стяжка цпс м' + grade[1]
    return None


def identity(row):
    # Resource numbering changes as diameters/grades are inserted; its name and owning work do not.
    def work_key(value):
        value = str(value or '').split('; Ресурс:', 1)[0]
        from .vor_generation.mapping import classify_work, rebar_bucket
        if classify_work(value) == 'rebar':
            return 'армирование:'+rebar_bucket(value)
        return norm(re.sub(r'\bt\s*=\s*(?:\d+(?:[.,]\d+)?|не указана)?\s*мм', 't= мм', str(value or ''), flags=re.I))
    return (row.get('kind', 'work'), work_key(row.get('parentWork')), work_key(row.get('work')), norm(row.get('unit')))


def crane_plate_thickness(group):
    from .vor_generation import mapping
    values = mapping.thickness_values(group)
    if values:
        return values
    found = re.search(r'(?:^|[\s_:])(\d{2,4})\s*мм\b', norm(group))
    return (int(found[1]),) if found else ()


def group_aliases(generated, customer):
    """Match a unique area-labelled slab group within the same subsection.

    Area is a calculated total in the heading, not a slab type or thickness.
    Also pair a unique crane plate with a combined thickness group containing
    that plate's thickness, preserving both source scopes and quantities.
    Never guess when either side contains several groups of this family.
    """
    from .vor_generation.source_rebar import is_shared_group
    generated = [r for r in generated if not is_shared_group(r.get('elementGroup'))]
    customer = [r for r in customer if not is_shared_group(r.get('elementGroup'))]
    families = {'generated': defaultdict(set), 'customer': defaultdict(set)}
    for side, rows in (('generated', generated), ('customer', customer)):
        for row in rows:
            key = scope(row)
            family = re.fullmatch(r'(плита (?:перекрытия|покрытия)) площадью\s+.+?\s*м[2²]', key[-1])
            if family:
                families[side][key[:3] + (family.group(1),)].add(key)
    aliases = {}
    for family, gkeys in families['generated'].items():
        ckeys = families['customer'].get(family, set())
        if len(gkeys) == len(ckeys) == 1:
            aliases[next(iter(ckeys))] = next(iter(gkeys))
    from .vor_generation import mapping
    cranes = {'generated': defaultdict(set), 'customer': defaultdict(set)}
    for side, rows in (('generated', generated), ('customer', customer)):
        for row in rows:
            key = scope(row)
            if mapping.detect_kind(key[-1]) == 'crane_foundation' or re.search(r'(?:фундамент|плит).*кран', key[-1]):
                cranes[side][key[:3]].add(key)
    for parent, gkeys in cranes['generated'].items():
        ckeys = cranes['customer'].get(parent, set())
        if len(gkeys) != 1 or len(ckeys) != 1:
            continue
        gkey, ckey = next(iter(gkeys)), next(iter(ckeys))
        model_thickness = crane_plate_thickness(gkey[-1])
        if len(model_thickness) == 1 and mapping.thickness_values(ckey[-1]) == tuple(model_thickness):
            aliases[ckey] = gkey
            continue
        combined = re.search(r'толщин\w*\s+((?:\d{2,4}\s*[/()]\s*)+\d{2,4})\s*\)?\s*мм', ckey[-1])
        combined_values = set(map(int, re.findall(r'\d+', combined[1]))) if combined else set()
        if len(model_thickness) == 1 and len(combined_values) > 1 and model_thickness[0] in combined_values:
            aliases[ckey] = gkey
    from .vor_generation.thickness import from_row
    from .vor_generation.group_comparison import _family
    exact = {'generated':defaultdict(set),'customer':defaultdict(set)}
    for side,source in (('generated',generated),('customer',customer)):
        for row in source:
            if row.get('isSeparator'): continue
            spec = from_row(row)
            kind = _family(row)
            if spec and spec['mode']=='exact' and kind in ('wall','slab','foundation_slab','crane_foundation'):
                key = scope(row)
                exact[side][key[:3]+(kind,spec['values'][0])].add(key)
    for family,gkeys in exact['generated'].items():
        ckeys = exact['customer'].get(family,set())
        if len(gkeys)==len(ckeys)==1:
            aliases.setdefault(next(iter(ckeys)),next(iter(gkeys)))
    return aliases


def _pair_concrete(pairs):
    """Match only reciprocal, unique candidates within the same parent operation."""
    from .estimate_parameter_comparison import values
    from .vor_generation.mapping import classify_resource
    buckets = defaultdict(lambda: [{}, {}])
    for i, (g, c) in enumerate(pairs):
        if g and c:
            continue
        row = g or c
        if (row.get('kind') != 'resource' or not row.get('parentWork') or row.get('quantity') is None
                or classify_resource(row['work']) != 'concrete'):
            continue
        fields = values('', row['work'])
        spec = {k:fields[k] for k in ('concrete','water','frost') if k in fields}
        if 'concrete' not in spec or any(',' in v for v in spec.values()):
            continue
        key = (scope(row), norm(row['parentWork']), norm(row.get('unit')), str(row.get('code')).split('.')[0])
        buckets[key][int(g is None)][i] = spec
    remove = set()
    for ours, theirs in buckets.values():
        for level in range(3):
            if level == 2 and (len(ours) != 1 or len(theirs) != 1):
                break
            left, right = defaultdict(list), defaultdict(list)
            for i, a in ours.items():
                for j, b in theirs.items():
                    shared = a.keys() & b.keys()
                    rank = (0 if a == b else 3 if a['concrete'] != b['concrete'] else
                            2 if any(a[k] != b[k] for k in shared) else 1)
                    if rank == level:
                        left[i].append(j)
                        right[j].append(i)
            for i, candidates in left.items():
                if len(candidates) == 1 and len(right[candidates[0]]) == 1:
                    j = candidates[0]
                    pairs[i] = (pairs[i][0], pairs[j][1])
                    del ours[i], theirs[j]
                    remove.add(j)
    return [pair for i, pair in enumerate(pairs) if i not in remove]


def compare_rows(generated, customer):
    aliases = group_aliases(generated, customer)
    from .vor_generation.foundation_matching import operation_links, operation_identity
    foundation_links = operation_links(generated, customer)
    from .vor_generation.group_matching import operation_links as group_links
    compatible_links, compatible_bands = group_links(generated, customer)
    from .vor_generation.object_matching import bindings
    object_links, object_bands = bindings(generated, customer, aliases, {**compatible_links, **foundation_links})
    object_targets = set(object_links.values())
    groups = OrderedDict()
    for side, rows in (('generated', generated), ('customer', customer)):
        for row in rows:
            key = scope(row)
            if side == 'generated':
                key = object_links.get(key, key)
            elif id(row) in foundation_links and foundation_links[id(row)] not in object_links:
                # A common formwork group need not own the slab's concrete and its resources.
                key = foundation_links[id(row)]

            groups.setdefault(key, {'generated': [], 'customer': []})[side].append(row)
    tree = OrderedDict()
    for key in groups:
        branch = tree
        for component in key:
            branch = branch.setdefault(component, OrderedDict())
    def ordered_scopes(branch, prefix=()):
        if len(prefix) == 4:
            yield prefix
        else:
            for component, children in branch.items():
                yield from ordered_scopes(children, prefix + (component,))
    result = []
    for key in ordered_scopes(tree):
        members = groups[key]
        lookup = defaultdict(list)
        for index, row in enumerate(members['customer']):
            if not row.get('isSeparator'):
                lookup[identity(row)].append(index)
        display_group = ((members['customer'] or members['generated']) if key in object_targets else (members['generated'] or members['customer']))[0].get('elementGroup', '')
        used = set()
        pairs = []
        for row in members['generated']:
            if row.get('isSeparator'):
                pairs.append((row, None))
                continue
            candidates = lookup[identity(row)]
            equivalent = [item for item in members['generated'] if not item.get('isSeparator') and identity(item)==identity(row)]
            populated = [item for item in equivalent if item.get('quantity') is not None]
            multiple_objects = len({scope(item) for item in populated})>1
            empty_variant = row.get('quantity') is None and bool(populated)
            # Blank template variants must pair with blanks, never consume a measured source row.
            compatible = [i for i in candidates if (members['customer'][i].get('quantity') is None) == (row.get('quantity') is None)]
            index = (compatible[0] if compatible else candidates[0] if candidates and not empty_variant else None) if not multiple_objects else None
            if index is not None:
                candidates.remove(index)
            if index is None and not empty_variant and row.get('quantity') is not None:
                role = _layer_role(row.get('work'))
                if role and row.get('kind') == 'work':
                    def preparations(side):
                        return [i for i, item in enumerate(members[side]) if item.get('kind') == 'work'
                                and item.get('unit') == row.get('unit') and item.get('quantity') is not None
                                and _layer_role(item.get('work')) == role]
                    targets = preparations('customer')
                    if len(targets) == len(preparations('generated')) == 1 and targets[0] not in used:
                        index = targets[0]
                        lookup[identity(members['customer'][index])].remove(index)
            if index is None and not empty_variant:
                fallback = [i for i,candidate in enumerate(members['customer'])
                            if i not in used and (id(candidate) in foundation_links or key in object_targets)
                            and operation_identity(candidate)==operation_identity(row)]
                equivalent_generated = [candidate for candidate in members['generated']
                                        if not candidate.get('isSeparator') and operation_identity(candidate)==operation_identity(row)]
                if len(fallback)==1 and len(equivalent_generated)==1:
                    index=fallback[0]
                    original=lookup[identity(members['customer'][index])]
                    if index in original: original.remove(index)
            if index is None and not empty_variant and 'вилатерм' in norm(row.get('work')):
                def cord_key(item):
                    return re.sub(r'\bd\s*\d+(?:[.,]\d+)?\s*мм', 'd мм', norm(item.get('work')))
                candidates = [i for i, item in enumerate(members['customer']) if i not in used
                              and item.get('kind') == row.get('kind') and item.get('unit') == row.get('unit')
                              and item.get('code') == row.get('code') and cord_key(item) == cord_key(row)
                              and ('d мм' in norm(item.get('work')) or 'd мм' in norm(row.get('work')))]
                peers = [item for item in members['generated'] if item.get('kind') == row.get('kind')
                         and item.get('unit') == row.get('unit') and item.get('code') == row.get('code')
                         and cord_key(item) == cord_key(row)]
                if len(candidates) == len(peers) == 1:
                    index = candidates[0]
                    lookup[identity(members['customer'][index])].remove(index)
            if index is not None:
                used.add(index)
            pairs.append((row, members['customer'][index] if index is not None else None))
        # Insert customer-only rows next to the preceding customer work, not into a different group.
        last = -1
        for index, row in enumerate(members['customer']):
            if index in used:
                last = next(i for i, (_, c) in enumerate(pairs) if c is row)
            elif row.get('isSeparator'):
                if not members['generated']:
                    pairs.insert(last + 1, (None, row)); last += 1
            else:
                pairs.insert(last + 1, (None, row)); last += 1
        for g, c in _pair_concrete(pairs):
            source = g or c
            if source.get('isSeparator'):
                result.append({**source, 'generatedWork': '', 'customerWork': '', 'status': 'separator', 'detail': {}})
                continue
            gv, cv = (g or {}).get('quantity'), (c or {}).get('quantity')
            partial_g = (g or {}).get('quantityStatus') == 'partial_data'
            partial_c = (c or {}).get('quantityStatus') == 'partial_data'
            crane_alias = bool(g and c and scope(g) != scope(c)
                               and 'кран' in norm(g.get('elementGroup')))
            comments = source_summary((c or {}).get('reason', ''))
            foundation_link = bool(g and c and id(c) in foundation_links)
            if foundation_link:
                comments = '. '.join(filter(None,[comments,'Сопоставлена единственная одинаковая работа по фундаментной плите в этой части здания и подразделе. Толщина и марка бетона сравниваются как параметры, объёмы не распределяются.']))
            if crane_alias and not foundation_link:
                comments = '. '.join(filter(None, [comments,
                    'Сравнение единственной группы фундамента башенного крана с объединённой группой заказчика. Объём заказчика не распределён по толщинам']))
            difference = None if gv is None or cv is None or partial_g or partial_c else round(cv - gv, 6)
            status = 'only_project' if g is None else 'only_ifc' if c is None else 'ifc_quantity_incomplete' if partial_g else 'project_quantity_incomplete' if partial_c else 'no_quantity' if gv is None or cv is None else 'matched' if abs(difference) < 1e-6 else 'quantity_mismatch'
            if crane_alias and not foundation_link and status == 'matched':
                status = 'group_composition_difference'
            from .estimate_parameter_comparison import compare as compare_parameters, explanation
            quantity_status = status
            if g and c and gv is not None and cv is not None and any(r.get('quantityStatus') == 'estimated' for r in (g, c)):
                status = 'quantity_estimate'
                quantity_status = status
            parameters = compare_parameters(g, c)
            if foundation_link:
                from .vor_generation.thickness import from_row
                for item,field in ((g,'missingGenerated'),(c,'missingCustomer')):
                    if from_row(item) is None and 'Толщина' not in parameters[field]:
                        parameters[field].append('Толщина')
                if parameters['status']!='mismatch' and (parameters['missingGenerated'] or parameters['missingCustomer']):
                    parameters['status']='missing_data'
            if status == 'matched' and parameters['status'] in ('mismatch', 'missing_data'):
                status = 'parameters_mismatch' if parameters['status'] == 'mismatch' else 'parameters_missing'
            if parameters['status'] in ('mismatch', 'missing_data'):
                comments = '. '.join(filter(None, [comments, explanation(parameters)]))
            result.append({**source, 'elementGroup': display_group,
                           'isDifferent': parameters['status'] in ('mismatch', 'missing_data') or (status != 'matched' and not (g and c and gv is None and cv is None and not partial_g and not partial_c)),
                           'quantityComparisonStatus': quantity_status, 'parameterComparison': parameters,
                           'generatedCalculation': (g or {}).get('calculation', ''),
                           'customerCalculation': (c or {}).get('calculation', ''),
                           'generatedEstimateParameters': (g or {}).get('estimateParameters', ''),
                           'customerEstimateParameters': (c or {}).get('estimateParameters', ''),
                           'generatedEstimateParameterValues': (g or {}).get('estimateParameterValues', ''),
                           'generatedRates': (g or {}).get('rates') or {},
                           'customerRates': (c or {}).get('rates') or {},
                           'customerEstimateParameterValues': (c or {}).get('estimateParameterValues', ''),
                           'generatedElementGroup': (g or {}).get('elementGroup'),
                           'customerElementGroup': (c or {}).get('elementGroup'),
                           'generatedWork': g['work'] if g else '', 'customerWork': c['work'] if c else '',
                           'generatedQuantity': gv, 'customerQuantity': cv, 'difference': difference,
                           'differencePercent': None if difference is None or gv == 0 else difference / abs(gv) * 100,
                           'generatedSourceRow': (g or {}).get('sourceRow'), 'customerSourceRow': (c or {}).get('sourceRow'),
                           'modelReason': source_summary((g or {}).get('reason', '')), 'comments': comments,
                           'generatedVolumeSource': source_summary((g or {}).get('reason', '')),
                           'customerVolumeSource': source_summary((c or {}).get('reason', '')),
                           'status': status, 'comparisonConfidence': 'Единственная одинаковая работа; параметры фундамента сравниваются отдельно' if foundation_link else 'Одинаковая работа; единственная группа фундамента башенного крана' if crane_alias else 'Одинаковая работа в одной группе' if g and c else 'Пара отсутствует', 'detail': {}})
            if g and c and g.get('kind') == 'resource' and g['work'] != c['work']:
                from .vor_generation.mapping import classify_resource
                if classify_resource(g['work']) == classify_resource(c['work']) == 'concrete':
                    result[-1]['work'] = f"{c['work']} (проект), {g['work']} (расчёт)"
            if g and c and (('; Ресурс:' in c['work'] and '; Ресурс:' not in g['work']) or
                    ('вилатерм' in norm(g.get('work')) and re.search(r'\bd\s*мм', norm(g.get('work'))) and re.search(r'\bd\s*\d+(?:[.,]\d+)?\s*мм', norm(c.get('work'))))):
                result[-1]['work'] = c['work']
            if key in object_targets:
                result[-1].update(comparisonObjectKey=key, comparisonObject=display_group,
                                  comparisonConfidence='Работа или ресурс внутри сопоставленного объекта')
            if c and id(c) in compatible_links:
                result[-1]['comparisonConfidence'] = 'Одинаковая работа в совместимой группе толщин' if id(c) in compatible_bands else 'Одинаковая работа и одинаковый компонент лестницы'
            if c and g and (id(c) in compatible_bands or key in object_bands):
                from .vor_generation.group_comparison import _compatible_parameters
                previous_explanation = explanation(parameters)
                _compatible_parameters(result[-1])
                if previous_explanation:
                    result[-1]['comments'] = result[-1]['comments'].replace(previous_explanation, '').strip('. ')
                current_explanation = explanation(result[-1]['parameterComparison'])
                if current_explanation:
                    result[-1]['comments'] = '. '.join(filter(None, [result[-1]['comments'], current_explanation]))
    return result


def compare_workbooks(generated_path, customer_path):
    generated = read_typical_workbook(generated_path)
    customer = read_typical_workbook(customer_path)
    book = load_workbook(generated_path, read_only=True)
    try:
        architecture = 'ВОР АР' in book.sheetnames
    finally:
        book.close()
    if architecture:
        from .architecture.typical_vor import compare_rows as compare_architecture_rows
        rows = compare_architecture_rows(generated, customer)
        return {'version': VERSION, 'status': 'ready', 'rows': rows,
                'discipline': 'ARCH',
                'sourceFiles': [str(generated_path), str(customer_path)],
                'explanation': 'Сопоставлены однозначные позиции типового ВОР АР. Нераспределённые строки сохранены отдельно.'}
    rows = compare_rows(generated, customer)
    from .vor_generation.group_comparison import add_totals
    add_totals(rows, generated, customer)
    from .comparison_similarity import typical_composition_similarity
    result = {'version': VERSION, 'status': 'ready', 'rows': rows,
            'compositionSimilarity': typical_composition_similarity(rows),
            'sourceFiles': [str(generated_path), str(customer_path)],
            'explanation': 'На первой странице показаны только различающиеся строки готовых типовых ВОР. ВОР заказчика и проектный ВОР — один источник. Единственные группы плит одного вида внутри подраздела сопоставляются независимо от площади в заголовке; площадь — итоговый показатель. При нескольких группах неоднозначная пара не назначается. Сравнение: часть здания → раздел → подраздел → группа → работа. Материалы сопоставляются внутри своей работы. Пустое значение не равно нулю. Разность рассчитывается только при наличии обоих полных объёмов.'}

    return result


def template_input(positions, generated=False):
    """Adapt parsed customer input only when a completed customer workbook is unavailable."""
    rows = []
    for index, p in enumerate(normalize_positions(positions)):
        number = p.get('positionNumber')
        if number is None:
            number = p.get('rowNumber')
        rows.append({'pos': str(number if number is not None else index + 1), 'name': p.get('name') or p.get('workAndCostName') or '',
                     'unit': p.get('unit') or '', 'volume_now': p.get('quantity'),
                     'page': (p.get('sourceLocation') or {}).get('page'),
                     'sheet': (p.get('sourceLocation') or {}).get('sheet'),
                     'section': p.get('sectionName') or '', 'block': (p.get('_construction') or {}).get('name') or ''})
    return rows


def build_typical_comparison(folder, models=None, projects=None, raw_paths=(), document_paths=None, ifc_names=(), customer_path=None, ifc_paths=()):
    folder = Path(folder)
    native = [folder / name for name in NATIVE_FILES]
    if all(p.is_file() for p in native):
        return compare_workbooks(*native)
    # Use the same builder as the Formation tab, never reconstruct model quantities from selected rates.
    if not raw_paths and not native[0].is_file():
        raise ValueError('Нет исходных элементов IFC для формирования типового ВОР')
    from .vor_generation import builder, customer_vor, documents
    from .works_comparison.positions_extractor import PositionsExtractor
    records = []
    for index, path in enumerate(raw_paths):
        rows = json.loads(Path(path).read_text(encoding='utf-8'))
        def missing_geometry(row):
            if row.get('IfcClass') not in ('IfcSlab', 'IfcStairFlight', 'IfcWall', 'IfcWallStandardCase', 'IfcBeam', 'IfcColumn'):
                return False
            def positive(*keys):
                for key in keys:
                    try:
                        if float(row.get(key) or 0) > 0:return True
                    except (ValueError, TypeError):pass
                return False
            from .ifc_raw_dump import _is_foundation_plate, _surface_formwork_kind
            if (row.get('IfcClass') in ('IfcSlab', 'IfcStairFlight')
                    and _surface_formwork_kind(row.get('IfcClass'), row.get('Name'), row.get('ObjectType')) in ('slab', 'landing', 'flight')
                    and 'QTO_geom::Горизонтальная_проекция_м2' not in row):
                return True
            if (_surface_formwork_kind(row.get('IfcClass'), row.get('Name'), row.get('ObjectType'))
                    and not positive('QTO_geom::Площадь_опалубки_м2')):
                return True
            if row.get('IfcClass') not in ('IfcSlab', 'IfcStairFlight'):
                return False
            if (_is_foundation_plate(row.get('Name'), row.get('ObjectType'))
                    and not positive('QTO::Qto_SlabBaseQuantities::Perimeter', 'QTO_geom::Внешний_периметр_мм')):
                return True
            return not (positive('QTO::Qto_SlabBaseQuantities::Perimeter', 'QTO_geom::Внешний_периметр_мм', 'QTO_bbox::Периметр_мм')
                        and positive('QTO::Qto_SlabBaseQuantities::Depth', 'QTO_bbox::Толщина_мм'))
        missing = [row for row in rows if row.get('GlobalId') and missing_geometry(row)]
        source = Path(ifc_paths[index]) if index < len(ifc_paths) and ifc_paths[index] else None
        if missing and source and source.suffix.lower() == '.ifc' and source.is_file():
            import ifcopenshell
            from .ifc_raw_dump import enrich_formwork_quantities, warm_formwork_surface_cache
            model = ifcopenshell.open(str(source))
            selected = []
            for row in missing:
                try:
                    element = model.by_guid(row['GlobalId'])
                except RuntimeError:
                    continue
                if element is not None:
                    selected.append((row, element))
            # A legacy row must not trigger rebuilding the entire model.
            warm_formwork_surface_cache(model, [element for _, element in selected])
            for row, element in selected:
                enrich_formwork_quantities(row, element)
            del model
        records.extend(rows)
    raw = folder / 'typical_ifc_elements.json'
    raw.write_text(json.dumps(records, ensure_ascii=False), encoding='utf-8')
    paths = document_paths or {}
    paths = dict(paths)
    if customer_path and Path(customer_path).suffix.lower() == '.pdf':
        paths['vor'] = customer_path
    docs = documents.load_documents({k:v for k,v in paths.items() if k!='vor'}, use_llm=False)
    if paths.get('vor'):
        from .customer_documents import populate_documents
        populate_documents(docs, paths['vor'])
    if not docs.vor_rows and projects:
        docs.vor_rows = template_input(PositionsExtractor(projects).run())
        docs.rebar = documents.extract_rebar(docs.vor_rows)
        docs.file_names['vor'] = Path(customer_path).name if customer_path else 'ВОР заказчика'
    generated_path = native[0] if native[0].is_file() else folder / FILES[0]
    if not native[0].is_file():
        builder.build_vor(str(raw), docs, str(generated_path), ifc_name=', '.join(ifc_names))
    else:
        from shutil import copyfile
        copyfile(generated_path, folder / FILES[0])
    ready_customer = False
    if customer_path and Path(customer_path).suffix.lower() == '.xlsx':
        book = load_workbook(customer_path, read_only=True, data_only=True)
        try:
            ready_customer = 'ВОР КР_ЖС' in book.sheetnames
        finally:
            book.close()
    if native[1].is_file():
        from shutil import copyfile
        copyfile(native[1], folder / FILES[1])
    elif ready_customer:
        from shutil import copyfile
        if Path(customer_path).resolve() != (folder / FILES[1]).resolve():
            copyfile(customer_path, folder / FILES[1])
    elif customer_path and Path(customer_path).suffix.lower() == '.pdf':
        customer_vor.build_customer_vor(customer_path, str(folder / FILES[1]), elements_json_path=str(raw),
                                      raw_rows=docs.vor_rows or None)
    else:
        customer_vor.build_customer_vor(FILES[1], str(folder / FILES[1]), elements_json_path=str(raw),
                                      raw_rows=template_input(PositionsExtractor(projects or []).run()))
    return compare_workbooks(generated_path, native[1] if native[1].is_file() else folder / FILES[1])
