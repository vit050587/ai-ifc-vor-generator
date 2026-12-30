"""Preserve source hierarchies which cannot be inferred from template row numbers."""
from collections import defaultdict
import re

from . import mapping
from .source_blocks import place_block
from .template import OutputRow


def insert(output, template, sample, heading, body):
    from .source_blocks import parking_parents
    parents = parking_parents(template, sample.part) if sample.parking else []
    for level in ('subsection',) if parents else ('part', 'section', 'subsection'):
        header = next((r for r in template if r.kind == level and r.part == sample.part
                       and r.parking == sample.parking and (level == 'part' or r.section == sample.section)
                       and (level != 'subsection' or r.subsection == sample.subsection)), None)
        if header:
            parents.append(OutputRow(header.index))
    title = OutputRow(sample.index, label=heading, name_override='', extra=dict.fromkeys(range(3, 9)))
    place_block(output, parents, [title, *body], template)


def preparation_groups(rows):
    groups = defaultdict(list)
    for row in rows:
        if row.category != 'preparation' or row.unit_family != 'm3' or row.external_scope:
            continue
        if row.kind not in (None, 'foundation_slab', 'crane_foundation', 'insulation') or row.part == 'above':
            continue
        context = row.source_context.lower()
        heading = ('Фундамент под башенный кран' if row.kind == 'crane_foundation' or 'кран' in context
                   else 'Плита по грунту' if 'по грунту' in context else 'Фундаментная плита')
        groups[heading, row.name].append(row)
    return groups


def source_groups(rows):
    """Match unnumbered details to a measured parent, never across constructions."""
    groups = defaultdict(list)
    for i, row in enumerate(rows):
        if not row.position or not re.search(r'в том числе', row.name, re.I):
            continue
        children = []
        for child in rows[i+1:]:
            if child.position or (child.section, child.block, child.part, child.unit_family) != (
                    row.section, row.block, row.part, row.unit_family):
                break
            if child.category == 'rebar':
                break
            children.append(child)
        if not children:
            continue
        wall = ('вертикальн' in row.section.lower() and 'конструкц' in row.section.lower()
                and row.unit_family == 'm3' and 'бетонирован' in row.name.lower()
                and not row.external_scope and all('вертикальн' in r.name.lower() for r in children))
        if wall:
            label = re.sub(r'^\d+\.\s*', '', mapping.common_heading(row.section))
            groups[row.part, label, 'Бетонирование вертикальных несущих конструкций'].append((row, children))
        elif row.unit_family == 't' and 'металлоконструкц' in row.name.lower():
            groups[row.part, row.section, row.name].append((row, children))
    return groups


def wall_band(mm):
    if not mm or mm <= 0:
        return 'Стены без подтверждённой толщины'
    for limit in (100, 150, 200, 300):
        if mm <= limit:
            return f'Стены толщиной до {limit} мм'
    return 'Стены толщиной более 300 мм'


def wall_order(title):
    match = re.search(r'до (\d+) мм', title)
    return int(match[1]) if match else 301 if 'более' in title else 302


def grouped_vertical(row):
    return ('вертикальн' in row.section.lower() and 'конструкц' in row.section.lower()
            and not row.external_scope and not re.search('кровл|техническ|автостоянк', row.section, re.I))


def split(rows, template):
    prep = next((r for r in template if r.kind == 'work' and not r.parking
                 and r.element_kind == 'foundation_slab' and mapping.preparation(r.name)), None)
    preparations = preparation_groups(rows) if prep else {}
    groups = source_groups(rows)
    selected = {id(r) for members in preparations.values() for r in members}
    selected.update(id(r) for items in groups.values() for parent, children in items for r in [parent, *children])
    return [r for r in rows if not r.missing_total and id(r) not in selected], (prep, preparations, groups)


def parapet_target(template, items):
    if not all(any('парапет' in c.name.lower() for c in children)
               and any('стен' in c.name.lower() for c in children)
               and all(re.search('парапет|стен', c.name, re.I) for c in children) for _, children in items):
        return None
    return next((r for r in template if r.kind == 'work' and r.part == items[0][0].part and not r.parking
                 and r.element_kind == 'parapet' and mapping.classify_work(r.name) == 'concrete'), None)


def write(output, template, batches, reference):
    prep, preparations, groups = batches
    for (heading, name), members in preparations.items():
        insert(output, template, prep, heading + ' · бетонная подготовка', [OutputRow(prep.index, label=prep.number,
               name_override=name, volume=sum(r.volume for r in members), justification=reference)])
    for serial, ((part, heading, name), items) in enumerate(groups.items(), 1):
        sample = next((r for r in template if r.kind == 'work' and not r.parking and r.part == part
                       and r.element_kind == 'wall' and mapping.classify_work(r.name) == 'concrete'), None)
        wall = items[0][0].unit_family == 'm3'
        if not sample or not wall:
            sample = next(r for r in template if r.kind == 'work')
        number = sample.number if wall else str(serial)
        if wall and grouped_vertical(items[0][0]) and sample.element_kind == 'wall':
            bands = defaultdict(list)
            for parent, children in items:
                for child in children:
                    bands[wall_band(mapping.parse_thickness(child.name))].append(child)
            for title, members in sorted(bands.items(), key=lambda item: wall_order(item[0])):
                details = defaultdict(list)
                for child in members:
                    # Толщина уже выбрана группой. Объединяем только одну и ту же марку.
                    spec = mapping.parse_concrete_spec(child.name)
                    multiple = any(len(set(re.findall(prefix+r'\s*(\d+)', child.name, re.I))) > 1
                                   for prefix in ('[ВB]', 'W', 'F'))
                    label = mapping.concrete_label(spec) if spec and not multiple else child.name
                    details[label].append(child.volume)
                note = reference + '. Вертикальные несущие конструкции по детализации ВОР. Проверить включение пилонов и колонн.'
                body = [OutputRow(sample.index, label=number, name_override=sample.name,
                                  volume=sum(c.volume for c in members), justification=note)]
                for i, (resource, values) in enumerate(details.items(), 1):
                    body.append(OutputRow(sample.index, label=f'{number}.{i}', name_override=resource,
                                          volume=sum(values), justification=reference, extra={3:members[0].unit,7:None,8:None}))
                insert(output, template, sample, title, body)
            continue
        parapet = parapet_target(template, items) if wall else None
        if parapet:
            for parent, children in items:
                delta = parent.volume - sum(c.volume for c in children)
                note = reference + (f'. Проверьте сумму ресурсов, разница {delta:g}' if abs(delta) > .005 else '')
                for target, is_parapet in ((sample, False), (parapet, True)):
                    members = [c for c in children if ('парапет' in c.name.lower()) == is_parapet]
                    title = 'Парапеты — все секции' if is_parapet else heading + ' · стены'
                    body = [OutputRow(target.index, label=target.number, name_override=target.name,
                                      volume=sum(c.volume for c in members), justification=note)]
                    body.extend(OutputRow(target.index, label=f'{target.number}.{i}', name_override=c.name,
                                          volume=c.volume, justification=reference, extra={3:c.unit,7:None,8:None})
                                for i,c in enumerate(members,1))
                    insert(output, template, target, title, body)
            continue
        details = defaultdict(list)
        for parent, children in items:
            for child in children:
                details[child.name].append(child.volume)
        total = sum(sum(c.volume for c in children) if parent.missing_total else parent.volume
                    for parent, children in items)
        delta = total - sum(sum(values) for values in details.values())
        note = reference + (f'. Проверьте сумму ресурсов, разница {delta:g}' if abs(delta) > .005 else '')
        if any(parent.missing_total for parent, _ in items):
            note += '. Текущий итог не указан, рассчитан по детализации'
        body = [OutputRow(sample.index, label=number, name_override=name, volume=total,
                          justification=note, extra={3:items[0][0].unit,7:None,8:None})]
        for i, (resource, values) in enumerate(details.items(), 1):
            body.append(OutputRow(sample.index, label=f'{number}.{i}', name_override=resource,
                                  volume=sum(values), justification=reference, extra={3:items[0][0].unit,7:None,8:None}))
        if wall and sample.element_kind == 'wall':
            insert(output, template, sample, heading, body)
        else:
            from .source_blocks import source_parents
            # Each steel assembly owns its own breakdown, even if source numbers repeat.
            group = re.split(r',?\s+в том числе', name, flags=re.I)[0].strip(' :') if not wall else heading
            title = OutputRow(sample.index, label=group, name_override='', extra=dict.fromkeys(range(3, 9)))
            place_block(output, source_parents(template, sample, part, heading), [title, *body], template)


def coverage_warnings(elements, rows):
    warnings = []
    levels = [int(n) for row in rows for pair in re.findall(
        r'(?<![\d−-])(\d{1,3})(?:\s*[-–]\s*(\d{1,3}))?(?:-го)?\s+этаж', row.section.split('(')[0], re.I)
        for n in pair if n]
    model = [int(m[1]) for e in elements if (m := re.match(r'^\s*(\d{1,3})(?:[_\s-]|$)', e.storey or ''))]
    if levels and model and max(levels) > max(model):
        warnings.append(f'Проверьте охват IFC. В ВОР указан этаж {max(levels)}, в IFC распознан максимум {max(model)}.')
    if any(r.category == 'preparation' for r in rows) and not any(e.kind == 'preparation' for e in elements):
        warnings.append('Бетонная подготовка указана в ВОР, в IFC не распознана.')
    source = mapping.pile_marks(r.name for r in rows if mapping.driven_pile(r.name))
    actual = mapping.pile_marks(e.name for e in elements if e.ifc_class == 'IfcPile' or e.kind == 'pile')
    if source and actual and source != actual:
        warnings.append(f'Марки свай различаются. ВОР — {source}, IFC — {actual}.')
    conflicts = sum(1 for e in elements if e.concrete_grade and
                    (grade := mapping.parse_concrete_grade(e.name)) and grade != e.concrete_grade)
    if conflicts:
        warnings.append(f'У {conflicts} элементов IFC класс бетона в имени и свойствах различается.')
    return warnings
