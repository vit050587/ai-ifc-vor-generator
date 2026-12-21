"""Keep document-only insulation and joints once, in their declared scope."""
from collections import defaultdict
import re

from .template import OutputRow


def _material_role(name):
    name = name.lower().replace('ё', 'е')
    for role, pattern in (
            ('cold_joint', r'холодн.*шва?|холодн.*шов'),
            ('thermoliner', r'термовкладыш'),
            ('primer', r'праймер|грунтовк'),
            ('protection', r'защитн.*мембран|профилирован.*мембран|плантер|planter|^защита гидроизоляции$'),
            ('pvc', r'пвх|тпо'), ('geotextile', r'геотекст'),
            ('film', r'полиэтилен.*пленк'), ('eps', r'пенополист|экструзионн.*\bппс\b'),
            ('thermal', r'теплоизоляц|утеплен'), ('fillet', r'галтел'),
            ('screed', r'стяжк'), ('roll', r'рулонн|техноэласт|ультранап|битум'),
            ('waterstop', r'гидрошпонк|аквастоп'), ('cord', r'вилатерм|уплотнительн.*шнур'),
            ('sealant', r'герметик'), ('polyurethane_film', r'полиур[еи]танов.*пл[её]нк'),
            ('reinforcement', r'усиливающ.*гидроизоляц')):
        if re.search(pattern, name):
            return role
    return None


def _quantity_for(row, candidate):
    from .customer_vor import _unit_family
    original, target = _unit_family(row.unit), _unit_family(candidate.unit)
    if original == target:
        return row.volume, ''
    role = _material_role(row.name)
    if original == 'm3' and role == 'screed':
        return row.volume, ''
    if original == 'm3' and target == 'm' and role == 'fillet' and re.search('треугольн', row.name, re.I):
        match = re.search(r'(\d+(?:[.,]\d+)?)\s*[*xх×]\s*(\d+(?:[.,]\d+)?)\s*мм', row.name, re.I)
        if match:
            a, b = (float(v.replace(',', '.')) / 1000 for v in match.groups())
            if a > 0 and b > 0:
                return row.volume * (2 / (a * b)), f'Длина галтели = исходный объём / (0,5 × {a:g} × {b:g}) м²; треугольное сечение явно указано в источнике.'
    return None, ''


def _destination(row, sample, template_rows):
    role = _material_role(row.name)
    if not role or (row.kind not in ('insulation', 'seam') and role not in ('cold_joint', 'thermoliner')):
        return None
    matches = []
    for candidate in template_rows:
        if (candidate.kind not in ('work', 'resource') or candidate.parking
                or candidate.part != sample.part or candidate.subsection != sample.subsection
                or _quantity_for(row, candidate)[0] is None
                or _material_role(candidate.name) != role):
            continue
        # Known, contradictory grades/thicknesses cannot become one template item.
        grades = lambda text: set(re.findall(r'\b[МM]\s*(\d+)', text, re.I))
        if role not in ('fillet', 'screed') and grades(row.name) and grades(candidate.name) and grades(row.name) != grades(candidate.name):
            continue
        if role != 'screed' and row.thickness and re.search(r'толщин', candidate.name, re.I):
            from .mapping import parse_thickness
            thickness = parse_thickness(candidate.name)
            if thickness and thickness != row.thickness:
                continue
        matches.append(candidate)
    preferred_kind = 'resource' if role in ('primer', 'roll', 'eps', 'geotextile', 'film') else 'work'
    preferred = [candidate for candidate in matches if candidate.kind == preferred_kind]
    matches = preferred or matches
    return matches[0] if len(matches) == 1 else None


def copy_auxiliary(output, rows, template_rows, reference, *, generated=False):
    if generated:
        return
    from .customer_scope import assign_subsections
    rows = assign_subsections(rows, template_rows)
    by_index = {r.index:r for r in template_rows}
    source = [r for r in rows if (r.kind in ('insulation','seam','thermoliner')
              or _material_role(r.name) == 'cold_joint') and not r.external_scope
              and r.category not in ('concrete','preparation','rebar','formwork')]
    sources = {s for r in source for s in getattr(r.volume,'sources',())}
    contexts = defaultdict(set)
    for row in source:
        contexts[(row.name,row.unit,row.part)].add(row.source_context or row.section)
    for item in output:
        original = by_index[item.src_index]
        if original.element_kind in ('insulation','seam') or sources.intersection(getattr(item.volume,'sources',())):
            item.volume = None
            item.justification = ''
    groups = defaultdict(list)
    matched = defaultdict(list)
    for row in source:
        part = row.part or 'underground'
        role = _material_role(row.name)
        kind = 'insulation' if role == 'cold_joint' else 'slab' if role == 'thermoliner' and row.kind != 'insulation' else row.kind
        candidates = [r for r in template_rows if r.kind == 'work' and not r.parking
                      and r.element_kind == kind and r.part == part]
        if not candidates:
            continue
        def priority(item):
            name = (item.subsection or '').lower()
            orientation = 'горизонтальн' if row.orientation == 'horizontal' else 'вертикальн'
            thermal = bool(re.search('тепло|утеплен|пенополист', row.name, re.I))
            return (bool(row.target_subsection and row.target_subsection == item.subsection),
                    bool(role == 'cold_joint' and 'фундамент' in row.source_context.lower() and 'горизонтальн' in name),
                    bool(row.orientation and orientation in name),
                    bool(thermal and 'теплоизоляц' in name),
                    bool('стен' in row.source_context.lower() and 'подземная часть' in name))
        # Ties choose a canonical template subsection for the *source group*,
        # never a model construction. Each fact is emitted only here.
        sample = max(candidates, key=priority)
        destination = _destination(row, sample, template_rows)
        existing = [item for item in output if destination and item.src_index == destination.index and not item.hidden]
        if existing and role == 'thermoliner':
            matched[(destination.index, 'thermoliner')].append(row)
            continue
        if len(existing) == 1 or (existing and role == 'screed'):
            specification = (row.unit, row.thickness, row.source_context if role == 'screed' else '', row.name if destination.kind == 'resource' or role in ('eps','waterstop','geotextile','screed') else tuple(re.findall(r'\d+(?:[.,]\d+)?', row.name)))
            matched[(destination.index, specification)].append(row)
            continue
        context = ' / '.join(piece.strip() for piece in (row.source_context or row.section).split(' / ')
                             if piece.strip() and piece.strip() != row.name.strip())
        groups[(sample.index, context, part)].append(row)
    for (index, specification), members in matched.items():
        item = next(item for item in output if item.src_index == index and not item.hidden)
        if specification == 'thermoliner':
            # Document quantities replace the model estimate for this operation, never add to it.
            template_indices = set()
            following = False
            for original in template_rows:
                if original.kind == 'work':
                    following = original.part == by_index[index].part and _material_role(original.name) == 'thermoliner'
                elif original.kind not in ('resource', 'variant', 'empty'):
                    following = False
                if following:
                    template_indices.add(original.index)
            for other in output:
                if other.src_index in template_indices:
                    other.volume = None
                    other.justification = ''
            item.name_override = by_index[index].name
            item.volume = sum(row.volume for row in members)
            item.justification = reference + '. Объём по ресурсам ВОР; расчёт модели заменён.'
            resources = defaultdict(list)
            for row in members:
                resources[(row.name, row.unit)].append(row)
            additions = [OutputRow(index, label=f'{by_index[index].number}.{number}', name_override=name,
                                  volume=sum(row.volume for row in values), justification=reference,
                                  extra={3:unit,7:None,8:None})
                         for number, ((name, unit), values) in enumerate(resources.items(), 1)]
            output[output.index(item)+1:output.index(item)+1] = additions
            continue
        if sum(key[0] == index for key in matched) > 1:
            variant = OutputRow(index, label=by_index[index].number,
                                extra={3: by_index[index].unit})
            output.insert(output.index(item) + 1, variant)
            item = variant
        if _material_role(members[0].name) == 'thermoliner':
            item.name_override = 'Устройство термовкладышей: ' + members[0].name
            following = False
            for original in template_rows:
                if original.index == index:
                    following = True
                    continue
                if not following:
                    continue
                if original.kind not in ('resource', 'variant', 'empty'):
                    break
                for child in output:
                    if child.src_index == original.index:
                        child.volume = None
                        child.justification = ''
        if by_index[index].kind == 'resource' and members[0].name != by_index[index].name:
            item.name_override = members[0].name
        elif _material_role(members[0].name) == 'eps' and members[0].name != by_index[index].name:
            item.name_override = by_index[index].name + '; Ресурс: ' + members[0].name
        elif _material_role(members[0].name) in ('waterstop','geotextile'):
            item.name_override = members[0].name
        elif _material_role(members[0].name) == 'fillet':
            grade = re.search(r'\b[МM]\s*\d+\b', members[0].name, re.I)
            item.name_override = re.sub(r'\b[МM]\s*\d+\b', grade[0] if grade else '',
                                        by_index[index].name, flags=re.I).strip()
        elif _material_role(members[0].name) == 'cord':
            diameter = re.search(r'(?:[dдø⌀ф]|диаметр(?:ом|а)?)\s*=?\s*(\d+(?:[.,]\d+)?)\s*мм', members[0].name, re.I)
            if diameter:
                item.name_override = re.sub(r'\bd\s*мм\b', f'd{diameter.group(1)} мм', by_index[index].name, flags=re.I)
        converted = [_quantity_for(row, by_index[index]) for row in members]
        item.volume = sum(value for value, note in converted)
        if _material_role(members[0].name) == 'screed':
            template_name = by_index[index].name
            tokens = re.findall(r'\d+', template_name.split('ГОСТ')[0])
            if sum(key[0] == index for key in matched) > 1 or not all(
                    re.search(r'(?<!\d)' + token + r'(?!\d)', members[0].name) for token in tokens):
                item.name_override = members[0].name + ' · ' + (members[0].source_context or members[0].section)
            item.extra[3] = members[0].unit
        item.justification = reference + '. Исходные позиции объединены один раз: ' + '; '.join(
            dict.fromkeys(' / '.join(filter(None, (row.source_context or row.section, row.name))) for row in members))
        notes = '; '.join(dict.fromkeys(note for value, note in converted if note))
        if notes:
            item.justification += '. ' + notes
    for (index, context, part), members in groups.items():
        sample = by_index[index]
        additions = []
        for level in ('part','section','subsection'):
            header = next((r for r in template_rows if r.kind == level and r.part == part
                           and (level == 'part' or r.section == sample.section)
                           and (level != 'subsection' or r.subsection == sample.subsection)), None)
            if header:
                additions.append(OutputRow(header.index))
        parents = additions
        additions = []
        number = 1 + max((int(str(item.label or by_index[item.src_index].number))
                          for item in output if by_index[item.src_index].subsection == sample.subsection
                          and by_index[item.src_index].part == part
                          and str(item.label or by_index[item.src_index].number).isdigit()), default=0)
        work_name = re.sub(r'^\d+(?:\.\d+)*\.?\s*', '', context.split(' / ')[-1]).strip()
        if not work_name or re.search(r'ведомост|^секци', work_name, re.I):
            work_name = sample.name
        additions.append(OutputRow(index, label=str(number), name_override=work_name,
                                   justification=reference + '. Работа не является типовой', extra={3:'', 7:None, 8:None}))
        quantities = defaultdict(list)
        for row in members:
            quantities[(row.name,row.unit)].append(row)
        for resource_number, ((name,unit), items) in enumerate(quantities.items(),1):
            existing = [item for item in output if by_index[item.src_index].subsection == sample.subsection
                        and by_index[item.src_index].part == part
                        and (item.name_override or by_index[item.src_index].name) == name
                        and (item.extra.get(3) or by_index[item.src_index].unit) == unit]
            if len(existing) == 1 and existing[0].volume is None and len(contexts[(name,unit,items[0].part)]) == 1:
                existing[0].volume = sum(r.volume for r in items)
                existing[0].justification = reference
                continue
            additions.append(OutputRow(index, label=f'{number}.{resource_number}', name_override=name,
                                       volume=None if generated else sum(r.volume for r in items), justification=reference + '. Работа не является типовой',
                                       extra={3:unit,7:None,8:None}))
        if len(additions) > 1:
            from .source_blocks import place_block
            place_block(output, parents, additions, template_rows)
    # The work measures the installed layer; primer and other supporting layers are not added.
    from .customer_vor import _unit_family
    primary_roles = {'roll': 'roll', 'pvc': 'pvc', 'thermal': 'eps'}
    for position, item in enumerate(output):
        work = by_index[item.src_index]
        primary = primary_roles.get(_material_role(work.name))
        if (work.kind != 'work' or work.element_kind != 'insulation'
                or item.hidden or item.volume is not None or not primary):
            continue
        quantities = []
        for child in output[position + 1:]:
            material = by_index[child.src_index]
            if material.kind not in ('resource', 'variant', 'empty'):
                break
            if (not child.hidden and child.volume is not None
                    and _material_role(child.name_override or material.name) == primary
                    and _unit_family(child.extra.get(3, material.unit)) == _unit_family(work.unit)):
                quantities.append(child.volume)
        if quantities:
            item.volume = sum(quantities)
            item.justification = reference + '. Объём основной работы по основному изоляционному материалу; вспомогательные слои не суммируются.'
    return len(source)
