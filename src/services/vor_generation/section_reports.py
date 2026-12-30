"""Roll up section labels and compare only explicitly attributed section quantities."""
from copy import deepcopy, copy
from dataclasses import replace
from pathlib import Path
import re
import unicodedata
from tempfile import TemporaryDirectory

TITLE = 'Сравнение по секциям'
UNASSIGNED = 'Без разбивки по секциям'
_UNASSIGNED_NOTE = ('Секция не определена или исходный объём общий для нескольких секций. '
                    'Расхождение по секции не рассчитывается; общие суммы сравниваются на основном листе.')
_SECTION = re.compile(r'секци[яиюй]\s*(?:№|N)?\s*(\d+)', re.I)
_SECTION_LABEL = re.compile(r'секци[яиюй]\s*(?:№|N)?\s*\d+(?:\s*[-–—,и]\s*(?:№|N)?\s*\d+)*\.?', re.I)


def section(value, *, code=False, bare_number=True):
    text = ''.join(c for c in str(value or '') if unicodedata.category(c) != 'Cf').strip()
    matches = list(_SECTION.finditer(text))
    numbers = {int(m[1]) for m in matches}
    for match in matches:
        if re.match(r'\s*[-–—,и]\s*(?:№|N)?\s*\d', text[match.end():], re.I):
            return None
    if not numbers and code:
        match = re.match(r'^[СC]0*(\d+)(?:[_\s]|$)', text, re.I)
        if match or (bare_number and re.fullmatch(r'\d+(?:[.,]0+)?', text)):
            numbers.add(int(match[1]) if match else int(float(text.replace(',', '.'))))
    return f'Секция {next(iter(numbers))}' if len(numbers) == 1 else None


def model_section(element):
    values = [value for value in (getattr(element, 'model_section_values', ()) or (element.model_section,)) if value]
    labels = {section(value, code=True) for value in values}
    if None in labels:
        return None
    labels.add(section(element.storey, code=True, bare_number=False))
    labels.discard(None)
    return next(iter(labels)) if len(labels) == 1 else None


def model_section_properties(row):
    """Only building-section properties, never cross-section dimensions."""
    names = {'mge_section', 'rus_section', 'section', 'buildingsection', 'building_section',
             'секция', 'номер секции', 'номер_секции'}
    return tuple(str(value).strip() for key, value in row.items()
                 if (str(key).startswith('Свойство::') or '::' not in str(key))
                 and str(key).split('::')[-1].strip().lower() in names
                 and value is not None and str(value).strip().lower() not in ('', '-', '—', 'none', 'не указано', 'n/a')
                 and (str(key).split('::')[-1].strip().lower() not in ('section', 'rus_section')
                      or not re.fullmatch(r'\d+(?:[.,]0+)?', str(value).strip())))


def hydrate_model_groups(index, raw_path, ifc_path=None):
    """Use explicit section labels on IFC groups that contain the element."""
    import logging
    from ..stair_formwork import find_ifc
    source = find_ifc(raw_path, ifc_path)
    if source is None:
        return
    try:
        import ifcopenshell
        model = ifcopenshell.open(str(source))
        labels_by_guid = {}
        for group in model.by_type('IfcGroup'):
            labels = set()
            for name in (getattr(group, 'Name', ''), getattr(group, 'ObjectType', '')):
                text = str(name or '')
                label = section(text)
                if label:
                    labels.add(label)
                for match in re.finditer(r'(?:^|:)\s*[СC]0*(\d+)(?=\s|\(|:|$)', text, re.I):
                    labels.add(f'Секция {int(match[1])}')
            if not labels:
                continue
            for relation in getattr(group, 'IsGroupedBy', ()) or ():
                for item in relation.RelatedObjects or ():
                    guid = getattr(item, 'GlobalId', None)
                    if guid:
                        labels_by_guid.setdefault(guid, set()).update(labels)
        for element in index.elements:
            labels = labels_by_guid.get(element.guid)
            if labels:
                element.model_section_values = (*element.model_section_values, *sorted(labels))
    except (OSError, RuntimeError, ValueError):
        logging.getLogger(__name__).warning('Не удалось прочитать группы секций IFC: %s', source, exc_info=True)


def source_section(row):
    get = row.get if isinstance(row, dict) else lambda key: getattr(row, key, '')
    labels = {section(get(key), code=key in ('section', 'block'))
              for key in ('section', 'block', 'source_context', 'construction')}
    labels.discard(None)
    return next(iter(labels)) if len(labels) == 1 else None


def _without_sections(value):
    if not isinstance(value, str):
        return value
    parts = [_SECTION_LABEL.sub('', part).strip(' .—-') for part in value.split(' / ')]
    return ' / '.join(dict.fromkeys(filter(None, parts))) or 'Все секции'


def rollup_rows(rows):
    return [replace(row, **{key: _without_sections(getattr(row, key))
                            for key in ('section', 'block', 'source_context') if hasattr(row, key)}) for row in rows]


def rollup_documents(docs):
    from .documents import customer_rows
    return replace(docs, rebar=replace(docs.rebar, rows=rollup_rows(docs.rebar.rows)),
                   prepared_customer_rows=rollup_rows(customer_rows(docs)))


def _append(target, source, label, incomplete=()):
    from ..comparison_layout import copy_cell_style
    from openpyxl.styles import Font, PatternFill
    offset = target.max_row if target['A1'].value is not None else 0
    banner = offset + 1
    target.cell(banner, 1, label)
    target.merge_cells(start_row=banner, end_row=banner, start_column=1, end_column=source.max_column)
    target.cell(banner, 1).font = Font(bold=True, color='FFFFFF', size=12)
    target.cell(banner, 1).fill = PatternFill('solid', fgColor='24476B')
    target.row_dimensions[banner].height = 28
    from . import mapping
    from ..quantity_comments import annotate
    part = kind = None
    for cells in source:
        title = str(cells[0].value or '')
        if title and not cells[1].value:
            if title.lower().startswith(('подземная часть', 'надземная часть', 'часть здания:', 'автостоянка')):
                part, kind = mapping.detect_part(title), None
            elif title.lower().startswith(('раздел ', 'подраздел ')):
                kind = mapping.detect_kind(title)
        for cell in cells:
            destination = target.cell(banner + cell.row, cell.column, cell.value)
            if cell.column == 1 and cell.value == 'Парапеты — все секции':
                destination.value = 'Парапеты'
            copy_cell_style(cell, destination)
            if cell.comment:
                destination.comment = copy(cell.comment)
            if label == UNASSIGNED and cell.column in (4, 5) and isinstance(cell.value, (int, float)):
                annotate(destination, _UNASSIGNED_NOTE, warning=True)
            elif label != UNASSIGNED and (part, kind) in incomplete and cells[1].value:
                if cell.column in (4, 6):
                    note = ('Объём секции может быть неполным: у части элементов этой конструкции '
                            'в этой части здания отсутствует секция. Расхождение рассчитано по распределённой части.')
                    if cell.column == 4 and isinstance(cell.value, (int, float)):
                        note += f' Частичный объём элементов с указанной секцией: {cell.value:g} {cells[2].value or ""}.'
                    annotate(destination, note, warning=True)
        dimension = copy(source.row_dimensions[cells[0].row])
        dimension.index = banner + cells[0].row
        target.row_dimensions[dimension.index] = dimension
    for area in source.merged_cells.ranges:
        target.merge_cells(start_row=banner + area.min_row, end_row=banner + area.max_row,
                           start_column=area.min_col, end_column=area.max_col)
    for key, dimension in source.column_dimensions.items():
        target.column_dimensions[key] = copy(dimension)
    if label == UNASSIGNED:
        target.cell(banner + 1, 1, 'Нераспределённые объёмы каждой стороны; между собой не сравниваются')
    elif incomplete:
        target.cell(banner + 1, 1, 'При неполном распределении расхождение рассчитано по частичному объёму')
    target.page_setup = copy(source.page_setup)
    target.print_options = copy(source.print_options)
    target.sheet_properties.pageSetUpPr = copy(source.sheet_properties.pageSetUpPr)


def section_companions(elements, items):
    """A cross-section total has no reliable split. Display it once as unassigned."""
    by_guid = {e.guid: model_section(e) for e in elements if e.guid}
    grouped = {}
    for item in items:
        if item['kind'] in ('flight', 'thermoliner'):
            continue  # These already use the section-local model.
        labels = {by_guid.get(g) for g in item.get('guids', [])}
        label = next(iter(labels)) if len(labels) == 1 else None
        grouped.setdefault(label, []).append(item)
    return grouped


def write(book, *, run_dir=None, index=None, docs=None, template_path=None, prepared_template=None, vor_path='', ifc_name='', include_ai=False, report_rows=None):
    from . import builder, customer_vor, documents, mapping
    from .elements import ElementIndex
    from ..comparison_typical import compare_workbooks
    from ..comparison_layout import typical_views
    if TITLE in book.sheetnames:
        del book[TITLE]
    if index is None or docs is None:
        sheet = book.copy_worksheet(book['Типовой ВОР — все строки'])
        sheet.title = TITLE
        sheet['A1'] = UNASSIGNED + ': для детализации нужны исходная модель и ВОР заказчика'
        from ..quantity_comments import annotate
        for row in sheet.iter_rows(min_row=4):
            if row[1].value:
                row[5].value = None
                for cell in row[3:5]:
                    if isinstance(cell.value, (int, float)):
                        annotate(cell, _UNASSIGNED_NOTE, warning=True)
        sheet.freeze_panes = None
        return {'sections': [], 'unassigned': True}
    customer_rows = documents.customer_rows(docs)
    incomplete = {(e.part, e.kind) for e in index.elements if model_section(e) is None}
    labels = {model_section(e) for e in index.elements} | {source_section(r) for r in customer_rows + docs.rebar.rows}
    from .companion import calculated_items
    companions = section_companions(index.elements, calculated_items(run_dir)) if run_dir else {}
    labels.discard(None)
    labels = sorted(labels, key=lambda label: int(label.split()[-1]))
    if None in companions or any(model_section(e) is None for e in index.elements) or any(source_section(r) is None for r in customer_rows + docs.rebar.rows):
        labels.append(UNASSIGNED)
    target = book.create_sheet(TITLE, 2)
    counts = {}
    with TemporaryDirectory(prefix='vor-sections-') as folder:
        for number, label in enumerate(labels):
            selected = None if label == UNASSIGNED else label
            elements = [e for e in index.elements if model_section(e) == selected]
            local_index = ElementIndex(deepcopy(elements))
            local_docs = replace(docs,
                vor_rows=[r for r in docs.vor_rows if source_section(r) == selected],
                prepared_customer_rows=[r for r in customer_rows if source_section(r) == selected],
                rebar=replace(docs.rebar, rows=[r for r in docs.rebar.rows if source_section(r) == selected],
                              total=sum(r.volume for r in docs.rebar.rows if source_section(r) == selected)),
                rows=docs.rows if selected is None else [])
            generated, customer = Path(folder)/f'{number}-model.xlsx', Path(folder)/f'{number}-customer.xlsx'
            stats = builder.build_vor('', local_docs, str(generated), template_path=template_path,
                companion_items=companions.get(selected, []), run_dir=run_dir,
                ifc_name=ifc_name, prepared_index=local_index, prepared_template=prepared_template)
            customer_stats = customer_vor.build_customer_vor(vor_path or 'ВОР заказчика', str(customer), template_path=template_path,
                raw_rows=local_docs.vor_rows, prepared_rows=local_docs.prepared_customer_rows,
                prepared_rebar=local_docs.rebar, prepared_index=local_index, prepared_template=prepared_template,
                shared_rebar_scopes=stats.get('shared_rebar_scopes', ()))
            shared = set(stats.get('shared_rebar_scopes', ())) | set(customer_stats.get('shared_rebar_scopes', ()))
            if shared != set(stats.get('shared_rebar_scopes', ())):
                builder.build_vor('', local_docs, str(generated), template_path=template_path,
                    companion_items=companions.get(selected, []), run_dir=run_dir,
                    ifc_name=ifc_name, prepared_index=local_index, prepared_template=prepared_template,
                    shared_rebar_scopes=shared)
            comparison = compare_workbooks(generated, customer)
            if report_rows is not None:
                from ..final_report import prepare_rows
                section_rows = deepcopy(comparison['rows'])
                for row in section_rows:
                    row['sections'] = label
                    part, kind = mapping.detect_part(row.get('part')), mapping.detect_kind(row.get('subsection'))
                    if selected is not None and (part, kind) in incomplete and row.get('generatedQuantity') is not None:
                        row['sectionPartial'] = True
                    if selected is None:
                        row['sectionUnassigned'] = True
                report_rows.extend(prepare_rows(section_rows))
            if include_ai:
                comparison['aiReasonVersion'] = 'section-layout'
            if selected is None:
                for row in comparison['rows']:
                    row.update(difference=None, percent=None, differencePercent=None,
                               modelReason='\n'.join(filter(None, [row.get('modelReason'), _UNASSIGNED_NOTE])),
                               quantityComparisonStatus='section_unspecified')
            rendered = typical_views(comparison)
            try:
                _append(target, rendered['Типовой ВОР — все строки'], label, incomplete)
            finally:
                rendered.close()
            counts[label] = {'model_elements': len(elements), 'customer_rows': len(local_docs.prepared_customer_rows)}
    target.freeze_panes = None
    return {'sections': counts, 'unassigned': UNASSIGNED in labels,
            'incomplete_model_scopes': [dict(part=p, kind=k) for p, k in sorted(incomplete, key=str)]}
