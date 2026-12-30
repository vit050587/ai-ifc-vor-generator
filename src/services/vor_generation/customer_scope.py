"""Select one template subsection per source scope, without distributing totals."""
import re
from dataclasses import replace


def scoped_rebar(rebar, rows):
    sources = {s for row in rows for s in getattr(row.volume, 'sources', ())}
    return replace(rebar, rows=[row for row in rebar.rows
                               if not row.normalized_scope or sources.intersection(getattr(row.volume, 'sources', ()))])


def assign_subsections(rows, template_rows):
    candidates = {}
    for item in template_rows:
        if item.parking or item.kind not in ('work', 'resource', 'variant'):
            continue
        candidates.setdefault((item.element_kind, item.part), set()).add(item.subsection)
    result = []
    for row in rows:
        from .customer_vor import _section_kind
        context = row.source_context or row.section or row.block or ''
        context_kind = _section_kind(context)
        kind = 'foundation_slab' if row.kind == 'crane_foundation' else row.kind
        # Ancillary material names describe the resource, not its construction.
        if row.category == 'backfill' or row.kind == 'thermoliner':
            kind = context_kind or ('slab' if row.kind == 'thermoliner' else kind)
        part = row.part
        if not part and (kind in ('foundation_slab', 'pile') or context_kind in ('foundation_slab', 'crane_foundation')
                         or kind == 'seam' and re.search(r'фундамент|\bфп\b|подготовк', context, re.I)):
            part = 'underground'
        row = replace(row, part=part)
        if row.category == 'backfill' and kind != 'backfill':
            row = replace(row, kind=kind)
        names = candidates.get((kind, row.part), set())
        text = context.lower()
        if kind == 'pile':
            from .mapping import driven_pile
            text = 'забивные' if driven_pile(row.name) else text + ' ' + row.name.lower()
        if kind == 'seam':
            from .mapping import detect_kind
            text = next((piece.lower() for piece in reversed(context.split(' / '))
                         if detect_kind(piece) == 'seam'), text)
        scored = []
        for name in names:
            name_text = (name or '').lower()
            score = 0
            if kind == 'seam':
                if 'стен' in text or 'подвал' in text:
                    score += 4 if 'подземная часть' in name_text else -4
                elif 'фундамент' in text or re.search(r'\bфп\b|подготовк', text):
                    score += 4 if 'подземная часть' not in name_text else -4
            for word in ('буронабив', 'забив', 'фундамент', 'горизонтальн', 'вертикальн', 'вент', 'инженерн', 'герметизац'):
                if word in text and word in name_text:
                    score += 1
            if row.orientation and row.orientation in ('horizontal', 'vertical'):
                word = 'горизонтальн' if row.orientation == 'horizontal' else 'вертикальн'
                score += 2 if word in name_text else -2
            scored.append((score, name))
        best = max((s for s, _ in scored), default=None)
        winners = [name for score, name in scored if score == best]
        result.append(replace(row, target_subsection=winners[0] if len(winners) == 1 else ''))
    return result


def _template_analogue(row, template_rows):
    """Route a leftover measure without changing its original scope or units."""
    name = row.name.lower()
    context = (row.external_scope + ' ' + row.source_context + ' ' + row.section).lower()
    parking = 'автостоян' in context or 'паркинг' in context
    from .source_blocks import AUXILIARY
    if parking and re.search(AUXILIARY, row.source_context, re.I):
        return None
    match = None
    foundation = not parking and row.part == 'underground' and re.search(r'фундамент|плит\w* по грунту', context)
    if not parking and 'плита перекрытия' in context and 'гидроизоляционная шпонка' in name:
        return next((r for r in template_rows if r.kind == 'work' and not r.parking and r.part == row.part
                     and 'плиты перекрытия' in r.subsection.lower()), None)
    if foundation and re.search(r'утеплител\w*.*\bxps\b', name):
        match = 'теплоизоляция'
    elif foundation and re.search(r'креплени\w* (?:гидро)?шпонк|ультранеодил|жгут кордон', name):
        return next((r for r in template_rows if r.kind == 'work' and not r.parking
                     and 'фундамент' in r.section.lower() and 'деформацион' in r.subsection.lower()), None)
    elif foundation and re.search(r'бандажн\w* лента|пвх[- ]лента', name):
        match = 'горизонтальной гидроизоляции'
    elif foundation and re.search(r'обмаз\w*.*битум|битум\w*.*обмаз', name):
        # A coating must not be counted as a rolled membrane.
        match = 'вертикальной гидроизоляции' if re.search('торц|вертикальн', name) else 'горизонтальной гидроизоляции'
    elif re.search('блок вентиляцион|вентблок', name) and not re.search('креплен|закладн', name):
        match = 'вентблок'
    elif re.search('герметизац.*стык|вилатерм', name):
        match = 'герметизац'
    elif parking and 'рамп' in name and 'песчан' in name:
        match = 'засыпк'
    elif parking and re.search('опалубк|бетон класса', name) and not re.search('фундамент|подготовк|термовкладыш', name):
        if re.search('пилон|колонн', name):
            match = 'колонн'
        elif 'стен' in name:
            match = 'стены'
        elif re.search('плит.*покрыти|опалубка покрытия', name):
            match = 'плиты перекрытия'
    elif 'засыпк' in name and 'песк' in name and 'лестнич' in context:
        match = 'засыпк'
    if match:
        return next((r for r in template_rows if r.kind == 'work' and r.parking == parking
                     and match in (r.subsection or '').lower() and (not parking or r.part == (row.part or 'underground'))), None)


def preserve_remaining(output, rows, template_rows, reference, *, generated=False):
    """Keep quantities the template cannot express in their original source scope.

    Source references, not equal numerical values, determine coverage. Work and
    its material may legitimately refer to the same physical quantity.
    """
    from .template import OutputRow
    used = {source for item in output if item.volume is not None
            for source in getattr(item.volume, 'sources', ())}
    remaining = [row for row in rows if row.volume != 0
                 and any(source not in used for source in getattr(row.volume, 'sources', ()))]
    samples = {item.index:item for item in template_rows}
    sample = next(item for item in template_rows if item.kind == 'work')
    buckets = {}
    for row in remaining:
        if generated and row.kind in ('insulation', 'seam'):
            continue  # Keep unmatched layers only in the project workbook.
        analogue = _template_analogue(row, template_rows)
        if analogue and not analogue.parking and analogue.element_kind == 'insulation':
            key = (analogue.part, '', analogue.subsection, row.source_context or row.section)
            buckets.setdefault(key, []).append(row)
            continue
        if analogue:
            from .source_totals import insert
            body = OutputRow(analogue.index, label=analogue.number, name_override=row.name,
                             volume=None if generated else row.volume, justification=row.model_reason or reference,
                             extra={3:row.unit,7:None,8:None})
            insert(output, template_rows, analogue, row.source_context or row.section, [body])
            continue
        key = (row.part, row.external_scope, row.target_subsection or '', row.source_context)
        buckets.setdefault(key, []).append(row)
    for (part, external, target, context), members in buckets.items():
        # Insert original measures into their unique target subsection. Unscoped
        # and temporary/retaining works get their own explicit source section.
        additions = []
        parents = []
        target_sample = next((r for r in template_rows if target and r.kind == 'work'
                              and r.part == part and r.subsection == target and not r.parking), None)
        if target_sample is not None and not external:
            for level in ('part', 'section', 'subsection'):
                header = next((r for r in template_rows if r.kind == level and r.part == part
                               and not r.parking and (level == 'part' or r.section == target_sample.section)
                               and (level != 'subsection' or r.subsection == target)), None)
                if header:
                    parents.append(OutputRow(header.index))
        else:
            target_sample = sample
            from .source_blocks import source_parents
            parents = source_parents(template_rows, sample, part, external, context)
        additions.append(OutputRow(target_sample.index, label=context, name_override='', extra={c:None for c in range(3,9)}))
        for number, row in enumerate(members, 1):
            additions.append(OutputRow(target_sample.index, label=str(number), name_override=row.name,
                                        volume=None if generated else row.volume, justification=row.model_reason or reference + '. Работа не является типовой', extra={3:row.unit,7:None,8:None}))
        from .source_blocks import place_block
        place_block(output, parents, additions, template_rows)
    return len(rows)-len(remaining), len(remaining)


def fill_product_counts(output, rows, template_rows, reference):
    """A source total without a panel variant stays one total, with its marks."""
    from .template import OutputRow
    used = {s for item in output if item.volume is not None for s in getattr(item.volume, 'sources', ())}
    groups = {}
    for row in rows:
        if (row.normalized_scope and row.kind and row.kind.startswith('precast')
                and row.category == 'count' and row.target_subsection
                and row.volume != 0 and not used.intersection(getattr(row.volume, 'sources', ()))):
            groups.setdefault((row.kind, row.part, row.target_subsection), []).append(row)
    by_index = {r.index:r for r in template_rows}
    for (kind, part, subsection), members in groups.items():
        samples = [r for r in template_rows if r.subsection == subsection and r.kind == 'work' and not r.parking]
        if not samples:
            continue
        positions = [i for i, item in enumerate(output) if by_index[item.src_index].subsection == subsection
                     and by_index[item.src_index].part == part and not by_index[item.src_index].parking]
        if not positions:
            continue
        sample = samples[0]
        number = str(max((int(r.number) for r in samples if r.number.isdigit()), default=0)+1)
        name = {'precast_panel':'Монтаж сборных железобетонных панелей',
                'precast_vent':'Монтаж сборных вентиляционных блоков',
                'precast':'Монтаж сборных лестничных маршей'}.get(kind, 'Монтаж сборных железобетонных изделий')
        additions = [OutputRow(sample.index, label='Сборные изделия без разделения на варианты', name_override='',
                               extra={c:None for c in range(3,9)}),
                     OutputRow(sample.index, label=number, name_override=name, volume=sum(r.volume for r in members),
                               justification=reference, extra={3:'шт.',7:None,8:None})]
        additions.extend(OutputRow(sample.index, label=f'{number}.{i}', name_override=r.name,
                                    volume=r.volume, justification=reference, extra={3:'шт.',7:None,8:None})
                         for i,r in enumerate(members,1))
        output[positions[-1]+1:positions[-1]+1] = additions


def insert_source_rebar(output, source_rows, template_rows, rebar, reference):
    """Copy source reinforcement once; IFC geometry cannot reduce its total."""
    from . import mapping, customer_vor
    from .template import OutputRow
    from .thickness import label as thickness_label
    rows = assign_subsections(source_rows, template_rows)
    groups = {}
    for row in rows:
        if row.normalized_scope and row.category == 'rebar' and not row.external_scope and row.target_subsection:
            groups.setdefault((row.kind, row.part, row.target_subsection, thickness_label(row.thickness_spec)), []).append(row)
    by_index = {r.index:r for r in template_rows}
    pending = []
    for (kind, part, subsection, geometry), members in groups.items():
        components = {row.component for row in members} if kind in ('stair', 'precast') else {''}
        for component in components:
            pending.append((kind, part, subsection, component, geometry,
                            [row for row in members if row.component == component] if kind in ('stair', 'precast') else members))
    for kind, part, subsection, component, geometry, members in pending:
        children = []
        parent_rebar = False
        template_component = ''
        selected_buckets = set()
        for item in template_rows:
            if item.subsection != subsection or item.part != part or item.parking:
                continue
            if item.kind == 'work':
                template_component = mapping.stair_component(item.name) or template_component
                parent_rebar = mapping.classify_work(item.name) == 'rebar'
                if kind in ('stair', 'precast'):
                    if component in ('flight', 'landing'):
                        parent_rebar = parent_rebar and template_component == component
                    elif parent_rebar:
                        bucket = mapping.rebar_bucket(item.name)
                        parent_rebar = bucket not in selected_buckets
                        selected_buckets.add(bucket)
            elif item.kind not in ('resource', 'variant', 'empty'):
                parent_rebar = False
            if parent_rebar:
                children.append(item)
        if not children:
            continue
        positions = [i for i, item in enumerate(output) if by_index[item.src_index].subsection == subsection
                     and by_index[item.src_index].part == part and not by_index[item.src_index].parking]
        if not positions:
            continue
        title = {'wall':'Стены', 'slab':'Плиты перекрытия', 'foundation_slab':'Фундаментная плита',
                 'crane_foundation':'Фундамент под башенный кран', 'stair':'Лестницы'}.get(kind, subsection)
        if component:
            title += ' ' + {'flight':'лестничные марши', 'landing':'лестничные площадки', 'combined':'марши и площадки'}.get(component, '')
        heading = title+' толщиной '+geometry+' мм — армирование по ВОР заказчика' if geometry else title+' — армирование без распределения по геометрии'
        additions = [OutputRow(children[0].index, label=heading,
                               name_override='', extra={c:None for c in range(3,9)})]
        additions.extend(customer_vor._fill_rows(children, members, [],
                         customer_vor._Context(scoped_rebar(rebar, members), reference), kind, part, 1.0))
        output[positions[-1]+1:positions[-1]+1] = additions


def first_floor_cover_scopes(rows):
    """An explicit underground section takes precedence over floor conventions."""
    declarations = {}
    for row in rows:
        name = str(row.get('construction') or row.get('name') or '')
        if not re.search(r'плит|перекрыти', name, re.I):
            continue
        key = (str(row.get('section') or '').strip(), str(row.get('block') or '').strip())
        if re.search(r'подземн|подвал', key[0], re.I):
            continue
        first = bool(re.search(r'перекрыти\w*\s+(?:подвала|над\s+подвалом)|(?:плит\w*|перекрыти\w*)[^;]*?(?:первого|1[-\s]*го)\s+этажа', name, re.I))
        declarations.setdefault(key, set()).add(first)
    return {key for key, values in declarations.items() if values == {True}}


def copy_embedded(output, source_rows, template_rows, reference):
    """Keep document-only embedded masses in their source geometry on both sides."""
    from . import mapping
    from .template import OutputRow
    from .thickness import label
    by_index = {r.index: r for r in template_rows}
    groups = {}
    prepared = [replace(r, part='above') if not r.part and str(r.kind).startswith('precast') else r for r in source_rows]
    for row in assign_subsections(prepared, template_rows):
        if (row.category != 'embedded' and not (row.category == 'count' and 'закладн' in row.name.lower())) or row.external_scope or row.volume == 0:
            continue
        sample = next((r for r in template_rows if r.kind == 'work' and not r.parking
                       and r.part == row.part and r.subsection == row.target_subsection
                       and mapping.classify_work(r.name) == 'embedded'), None)
        if sample is None:
            sample = next((r for r in template_rows if r.kind == 'work' and not r.parking
                           and r.part == row.part and r.subsection == row.target_subsection), None)
        if sample is not None:
            geometry = row.thickness_label or label(row.thickness_spec)
            groups.setdefault((sample.index, row.kind, geometry), []).append(row)
    targets = {index for index, _, _ in groups}
    kept, removing = [], False
    for item in output:
        source = by_index[item.src_index]
        code = str(item.label if item.label is not None else source.number)
        if item.name_override == '' or source.kind in ('part', 'section', 'subsection', 'block'):
            removing = False
        elif code.isdigit():
            removing = item.src_index in targets and mapping.classify_work(source.name) == 'embedded'
        if not removing:
            kept.append(item)
    output[:] = kept
    for (index, kind, geometry), members in groups.items():
        sample = by_index[index]
        title = {'wall':'Стены', 'slab':'Плиты перекрытия', 'stair':'Лестницы',
                 'column':'Колонны, пилоны', 'foundation_slab':'Фундаментная плита',
                 'crane_foundation':'Фундамент под башенный кран', 'precast_vent':'Вентиляционные блоки'}.get(kind, sample.subsection)
        if geometry:
            title += ' толщиной ' + geometry + ' мм'
        parents = [OutputRow(r.index) for level in ('part', 'section', 'subsection')
                   for r in template_rows if r.kind == level and not r.parking and r.part == sample.part
                   and (level == 'part' or r.section == sample.section)
                   and (level != 'subsection' or r.subsection == sample.subsection)]
        installation = [r for r in members if r.category == 'count'] or members
        unit = 'шт.' if installation[0].category == 'count' else 'т'
        block = [OutputRow(index, label=title, name_override='', extra={c:None for c in range(3,9)}),
                 OutputRow(index, label=sample.number, name_override='Устройство закладных деталей',
                           volume=sum(r.volume for r in installation),
                           justification=reference, extra={3:unit})]
        resources = {}
        for row in members:
            resources.setdefault((row.name, row.unit), []).append(row.volume)
        block.extend(OutputRow(index, label=f'{sample.number}.{number}', name_override=name,
                               volume=sum(values), justification=reference, extra={3:resource_unit,7:None,8:None})
                     for number, ((name, resource_unit), values) in enumerate(resources.items(), 1))
        from .source_blocks import place_block
        place_block(output, parents, block, template_rows)
