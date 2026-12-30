"""Place source-only groups inside their declared template hierarchy."""
import re


AUXILIARY = r'рамп|\bКПП\b|помещени\w* охран'


def parking_parents(template, part):
    from .template import OutputRow
    return [OutputRow(r.index) for r in template if r.parking and (
        r.kind == 'part' and r.part in ('parking', part) or r.kind == 'section' and r.part == 'parking')]


def source_parents(template, sample, part, scope, context=''):
    """External constructions are groups, not building parts."""
    from .template import OutputRow
    def title(text):
        return OutputRow(sample.index, label=text, name_override='', extra=dict.fromkeys(range(3, 9)))

    if re.search('автостоян|паркинг', scope, re.I):
        level = 'above' if re.search('надземн', scope, re.I) else 'underground'
        parents = parking_parents(template, level)
        if parents:
            name = 'Прочие работы автостоянки'
            if re.search(r'фундамент|подземная подготовка', context, re.I):
                name = 'Фундаменты автостоянки'
            elif re.search(AUXILIARY, context, re.I):
                name = 'Рампа и примыкающие конструкции' if 'рамп' in context.lower() else 'Контрольно-пропускной пункт'
            elif re.search('плита покрытия|плиты перекрытия', context, re.I):
                slab = next((r for r in template if r.parking and r.part == level and r.kind == 'subsection'
                             and 'плиты перекрытия' in r.number.lower()), None)
                if slab:
                    return [*parents, OutputRow(slab.index)]
            return [*parents, title('Подраздел. ' + name)]
    stairs = re.search(r'металлическ\w*\s+лестниц|ограждени\w*\s+лестниц', scope, re.I)
    section = 'Лестницы металлические и ограждения' if stairs else 'Прочие работы по ВОР проекта'
    if re.search(r'перекрыти.*профнастил', scope, re.I):
        from .mapping import detect_part
        part = detect_part(scope) or part
        slab = next((r for r in template if not r.parking and r.kind == 'subsection'
                     and r.part == part and 'плиты перекрытия' in r.number.lower()), None)
        if slab:
            return [OutputRow(r.index) for r in template if not r.parking and r.part == part and (
                r.kind == 'part' or r.kind == 'section' and r.section == slab.section or r.index == slab.index)]
    if re.search('металлоконструкци', scope, re.I):
        section = 'Металлоконструкции'
    if scope.startswith(('Конструкция кровли ·', 'Перекрытие ·')):
        section = 'Подготовительные слои кровли и перекрытий'
    if 'ограждение территории' in scope.lower():
        part = None
    header = next((r for r in template if r.kind == 'part' and not r.parking and r.part == part and part), None)
    parent = OutputRow(header.index) if header else title('Часть здания: не указана в исходном ВОР')
    return [parent, title('Раздел. ' + section)]


def heading_level(item, originals):
    original = originals[item.src_index]
    if item.hidden:
        return None
    if original.kind not in ('part', 'section', 'subsection', 'block') and not (item.name_override == '' and item.label):
        return None
    text = item.label or original.number or original.name
    # In the parking template section 5 precedes its underground/above-ground split.
    if original.parking and original.kind == 'part' and original.part in ('underground', 'above'):
        return 1.5
    if re.match(r'(?:подземная часть|надземная часть|автостоянка|часть здания:)', text, re.I):
        return 0
    if re.match(r'раздел(?:\s|\.)', text, re.I):
        return 1
    if re.match(r'подраздел(?:\s|\.)', text, re.I):
        return 2
    return 3


def place_block(output, parents, block, template_rows):
    """Reuse existing ancestors and insert before the next peer section.

    Only row order and repeated ancestor headings change. Construction groups,
    resource specifications, quantities and provenance remain untouched.
    """
    if not block:
        return
    originals = {r.index: r for r in template_rows}
    if not parents:
        output.extend(block)
        return
    parent_levels = [(heading_level(p, originals), p) for p in parents]
    wanted = {level:(p.label or originals[p.src_index].number or originals[p.src_index].name).strip()
              for level, p in parent_levels if level is not None}
    headings = []
    active = {}
    best = None
    for at, item in enumerate(output):
        level = heading_level(item, originals)
        if level is None:
            continue
        headings.append((at, level))
        text = (item.label or originals[item.src_index].number or originals[item.src_index].name).strip()
        active = {k:v for k,v in active.items() if k < level}
        active[level] = text
        if level in wanted and all(active.get(i) == text for i, text in wanted.items() if i <= level):
            if best is None or level > best[1]:
                best = (at, level)
    if best is None:
        output.extend([*parents, *block])
        return
    at, level = best
    end = next((i for i, depth in headings if i > at and depth <= level), len(output))
    output[end:end] = [*(p for depth, p in parent_levels if depth > level), *block]
