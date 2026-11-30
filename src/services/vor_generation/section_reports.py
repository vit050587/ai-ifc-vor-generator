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


def section(value, *, code=False):
    text = ''.join(c for c in str(value or '') if unicodedata.category(c) != 'Cf').strip()
    matches = list(_SECTION.finditer(text))
    numbers = {int(m[1]) for m in matches}
    for match in matches:
        if re.match(r'\s*[-–—,и]\s*(?:№|N)?\s*\d', text[match.end():], re.I):
            return None
    if not numbers and code:
        match = re.match(r'^[СC]0*(\d+)(?:[_\s]|$)', text, re.I)
        if match or text.isdigit():
            numbers.add(int(match[1]) if match else int(text))
    return f'Секция {next(iter(numbers))}' if len(numbers) == 1 else None


def model_section(element):
    labels = {section(element.model_section, code=True), section(element.storey, code=True)}
    labels.discard(None)
    return next(iter(labels)) if len(labels) == 1 else None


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
                    note = ('Полный объём секции не определён: у части элементов этой конструкции '
                            'в этой части здания отсутствует секция. Расхождение не рассчитывается.')
                    if cell.column == 4 and isinstance(cell.value, (int, float)):
                        note += f' Частичный объём элементов с указанной секцией: {cell.value:g} {cells[2].value or ""}.'
                    destination.value = None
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
        target.cell(banner + 1, 1, 'При неполном распределении ЦИМ объём секции не определён; частичный расчёт — в комментарии')
    target.page_setup = copy(source.page_setup)
    target.print_options = copy(source.print_options)
    target.sheet_properties.pageSetUpPr = copy(source.sheet_properties.pageSetUpPr)


def write(book, *, index=None, docs=None, template_path=None, prepared_template=None, vor_path='', ifc_name='', include_ai=False):
    from . import builder, customer_vor, documents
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
    labels.discard(None)
    labels = sorted(labels, key=lambda label: int(label.split()[-1]))
    if any(model_section(e) is None for e in index.elements) or any(source_section(r) is None for r in customer_rows + docs.rebar.rows):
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
                ifc_name=ifc_name, prepared_index=local_index, prepared_template=prepared_template)
            customer_stats = customer_vor.build_customer_vor(vor_path or 'ВОР заказчика', str(customer), template_path=template_path,
                raw_rows=local_docs.vor_rows, prepared_rows=local_docs.prepared_customer_rows,
                prepared_rebar=local_docs.rebar, prepared_index=local_index, prepared_template=prepared_template,
                shared_rebar_scopes=stats.get('shared_rebar_scopes', ()))
            shared = set(stats.get('shared_rebar_scopes', ())) | set(customer_stats.get('shared_rebar_scopes', ()))
            if shared != set(stats.get('shared_rebar_scopes', ())):
                builder.build_vor('', local_docs, str(generated), template_path=template_path,
                    ifc_name=ifc_name, prepared_index=local_index, prepared_template=prepared_template,
                    shared_rebar_scopes=shared)
            comparison = compare_workbooks(generated, customer)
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
