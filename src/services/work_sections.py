"""Shared customer-template hierarchy for estimate and model presentation.

Every sheet contributes examples. The compact VOR sheet supplies preferred
headings; other sheets supply additional construction types and parameters.
Unknown objects keep their original group instead of inventing a classification.
Source quantities and resource ownership remain intact; pit formwork is omitted.
"""
import re
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from openpyxl import load_workbook

from .construction_method import construction_method
from .vor_generation import mapping, template


def norm(value):
    return re.sub(r'\s+', ' ', str(value or '').lower().replace('ё', 'е')).strip()


def heading_key(value):
    return re.sub(r'^(?:подраздел|раздел)\s+\d+[.]?\s*', '', norm(value))


@dataclass(frozen=True)
class Section:
    path: tuple
    kind: str | None
    part: str | None
    method: str
    order: int
    sheet: str


def pit_scope(facts, source_path=()):
    text = ' '.join(str(facts.get(k) or '') for k in ('Name', 'Имя', 'ObjectType', 'name', 'typeName'))
    return bool(re.search(r'приям', norm(text)) or
                any(re.match(r'^приям', norm(value)) for value in source_path))


class SectionCatalog:
    def __init__(self, sections):
        self.sections = sections

    def resolve(self, facts, source_path=(), title=''):
        facts = dict(facts or {})
        source_path = tuple(str(v) for v in source_path if v)
        text = ' '.join(str(facts.get(k) or '') for k in ('Name', 'Имя', 'ObjectType', 'name', 'typeName'))
        text = text or title or ' '.join(source_path)
        if facts.get('source_kind'):
            # A source heading can mention several structures after the component name.
            text = text.split(' — общий объём армирования', 1)[0]
        context = ' '.join(source_path)
        pit = pit_scope(facts, source_path)
        part_text = str(facts.get('part') or facts.get('Тип_этажа') or facts.get('levelType') or '')
        part = mapping.detect_part(part_text) or mapping.detect_part(context)
        if not part:
            storey = str(facts.get('Этаж') or facts.get('level') or '')
            if storey:
                from .vor_generation.elements import _storey_part
                _, resolved = _storey_part(storey, facts.get('Отметка_этажа', ''))
                part = resolved
        kind = 'crane_foundation' if facts.get('crane_foundation') else mapping.detect_kind(text)
        if re.search(r'лестничн.*(?:площад|клетк)|(?:площад|клетк).*лестничн', norm(text)):
            kind = 'stair'
        if pit:
            kind = 'foundation_slab'
        if not kind:
            cls = facts.get('IfcClass') or facts.get('Тип элемента') or facts.get('ifc_class') or facts.get('ifcClass')
            kind = {'IfcWall': 'wall', 'IfcWallStandardCase': 'wall', 'IfcSlab': 'slab',
                    'IfcColumn': 'column', 'IfcBeam': 'beam', 'IfcStair': 'stair',
                    'IfcStairFlight': 'stair', 'IfcFooting': 'foundation_slab', 'IfcPile': 'pile'}.get(cls)
        kind = kind or mapping.detect_kind(context) or mapping.detect_kind(title)
        method = construction_method(facts)
        if method == 'unknown':
            method = construction_method({'Name': context})
        if method == 'precast':
            kind = {'wall': 'precast_panel', 'stair': 'precast', 'parapet': 'precast_parapet'}.get(kind, kind)
        if not kind or not part or method == 'conflicting':
            return None
        section_kind = 'foundation_slab' if kind == 'crane_foundation' else kind
        candidates = [s for s in self.sections if s.kind == section_kind and s.part == part
                      and (method == 'unknown' or s.method in ('unknown', method))]
        if not candidates:
            return None
        # Explicit source hierarchy and specific construction words outrank the
        # preferred sheet. Stable workbook order resolves equivalent examples.
        source_keys = {heading_key(v) for v in source_path}
        tokens = set(re.findall(r'[а-яa-z]{4,}', norm(text)))

        def score(section):
            exact = sum(heading_key(v) in source_keys for v in section.path)
            specific = len(tokens & set(re.findall(r'[а-яa-z]{4,}', norm(section.path[-1]))))
            return (-exact, -specific, section.order)

        selected = min(candidates, key=score)
        prefix = re.match(r'Подраздел\s+\d+[.]?\s*', selected.path[-1], re.I)
        prefix = prefix.group(0) if prefix else ''
        if kind in ('foundation_slab', 'crane_foundation'):
            path = (*selected.path[:-1], prefix + 'Фундаментная плита')
            if kind == 'crane_foundation':
                path += ('Фундамент под башенный кран',)
            return replace(selected, path=path)
        if kind in ('stair', 'precast'):
            path = (*selected.path[:-1], prefix + 'Лестницы')
            cls = facts.get('ifc_class') or facts.get('IfcClass') or facts.get('ifcClass')
            if re.search(r'марш|\brun\b', norm(text)) or cls == 'IfcStairFlight':
                path += ('Лестничные марши',)
            elif re.search(r'площад|клетк|\blanding\b', norm(text)) or cls == 'IfcSlab':
                path += ('Лестничные площадки',)
            return replace(selected, path=path)
        return selected


@lru_cache(maxsize=4)
def _load(path, modified, size):
    book = load_workbook(path, read_only=True, data_only=True)
    sections, seen = [], set()
    try:
        names = sorted(book.sheetnames, key=lambda name: name != template.DEFAULT_SHEET)
        for sheet_name in names:
            part_text = section = subsection = ''
            part = None
            for values in book[sheet_name].iter_rows(min_row=4, max_col=3, values_only=True):
                a, b, c = (str(v or '').strip() for v in values)
                if not a or b or c:
                    continue
                if a.startswith('Подраздел '):
                    subsection = a
                elif a.startswith('Раздел '):
                    section, subsection = a, ''
                    continue
                elif mapping.detect_part(a):
                    part_text, part, section, subsection = a, mapping.detect_part(a), '', ''
                    continue
                else:
                    continue
                path_parts = (part_text, section, subsection)
                key = tuple(heading_key(v) for v in path_parts)
                if key in seen:
                    continue
                seen.add(key)
                kind = mapping.detect_kind(subsection)
                method = construction_method({'Name': section + ' ' + subsection})
                sections.append(Section(path_parts, kind, part, method, len(sections), sheet_name))
        return SectionCatalog(sections)
    finally:
        book.close()


def catalog(path=None):
    source = Path(path or template.DEFAULT_TEMPLATE_PATH)
    stamp = source.stat()
    return _load(str(source), stamp.st_mtime_ns, stamp.st_size)


def group_facts(rows):
    """Do not classify a mixed group from its first element alone."""
    methods = {construction_method(row) for row in rows}
    facts = dict(rows[0]) if rows else {}
    if len(methods) > 1:
        facts['Технология конструкции'] = 'conflicting'
    return facts


def _estimate_group(section, facts):
    """Use confirmed IFC dimensions or the original reinforcement heading."""
    from .estimate_calculation import number
    from .vor_generation.source_totals import wall_band
    kind = section.kind
    name = str(facts.get('Имя') or facts.get('name') or '').split(' — общий объём')[0]
    if kind == 'wall':
        width = number(facts.get('Длина_Width_мм')) or number(facts.get('Ширина, мм'))
        widths = mapping.thickness_values(name)
        return wall_band(width or (widths[0] if len(widths) == 1 else None))
    if kind == 'beam':
        pair = re.search(r'(\d+)\s*[xх×]\s*(\d+)\s*мм', name, re.I)
        if pair:
            a, b = map(int, pair.groups())
            return f'Балки сечением {a}х{b}; периметр {2*(a+b)} мм'
        return 'Балки без указания полного сечения'
    return {'foundation_slab': 'Фундаментная плита', 'slab': 'Плиты перекрытия',
            'parapet': 'Парапеты', 'column': 'Колонны и пилоны'}.get(kind)


def sectioned_positions(positions, section_catalog=None, *, show_groups=True, estimate_groups=False):
    """Apply the project hierarchy and omit pit formwork without recalculating amounts."""
    section_catalog = section_catalog or catalog()
    blocks, heading, used = [], '', True
    def retain_empty():
        if heading and not used and not re.fullmatch(r'(?:подземная|надземная|цокольная|цоколь)\s*(?:часть)?', norm(heading)):
            blocks.append((None, heading, None, []))
    for record, resources in positions:
        if 'heading' in record:
            retain_empty()
            heading = record['heading']
            used = False
            continue
        used = True
        facts = record.get('facts') or {}
        source_path = facts.get('path') or ([facts['part']] if facts.get('part') else [])
        from .quantity_measure import is_formwork
        pit = pit_scope(facts, source_path)
        if pit and is_formwork(record):
            continue
        explicit_path = facts.get('source_vor_path')
        section = (Section(tuple(explicit_path), None, mapping.detect_part(explicit_path[0]),
                           'unknown', facts.get('source_vor_order', 0), 'source')
                   if explicit_path else section_catalog.resolve(facts, source_path, record.get('title') or heading))
        if estimate_groups and section and not explicit_path:
            if len(section.path) == 3 and (facts.get('Тип элемента') or facts.get('source_kind')):
                group = _estimate_group(section, facts)
                if group:
                    section = replace(section, path=(*section.path, group))
            if len(section.path) == 4:
                record['estimate_group'] = section.path[-1]
        record['section_path'] = list(section.path) if section else []
        for resource in resources:
            resource['section_path'] = list(record['section_path'])
        blocks.append((section, 'Приямки' if pit and section else heading, record, resources))
    retain_empty()
    # Unclassified source groups retain their original order and heading.
    part_order = {'underground': 0, 'above': 1, 'parking': 2}
    def order(block):
        section, heading, record, _ = block
        if not section:
            return 4, len(section_catalog.sections), ()
        group = (record or {}).get('estimate_group')
        rank = 0
        if group:
            from .vor_generation.source_totals import wall_order
            if group == 'Фундамент под башенный кран':
                rank = 1
            elif group.startswith('Стены '):
                rank = wall_order(group)
        return (part_order.get(section.part, 3), section.order, rank, section.path,
                pit_scope((record or {}).get('facts') or {}, [heading]))
    blocks.sort(key=order)
    previous_path, previous_group = (), None
    for section, heading, record, resources in blocks:
        path = section.path if section else ()
        if path != previous_path:
            common = 0
            while common < min(len(path), len(previous_path)) and path[common] == previous_path[common]:
                common += 1
            for level in range(common, len(path)):
                yield {'heading': path[level], 'heading_level': ('part', 'section', 'subsection', 'subgroup')[min(level, 3)]}, []
            previous_group = None
        group_key = (path, (record or {}).get('group_id'), heading)
        if heading and (show_groups or not section) and (group_key != previous_group or record is None):
            yield {'heading': heading,
                   'heading_level': 'group' if section else 'source'}, []
        if record is not None:
            yield record, resources
        previous_path, previous_group = path, group_key
