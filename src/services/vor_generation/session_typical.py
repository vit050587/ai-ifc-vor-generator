"""Build both session VORs with the original IFC/document builders."""
import os
from pathlib import Path

from . import builder, customer_vor, documents, template


def _copy_source(book, path, title, source_sheet=template.DEFAULT_SHEET):
    from copy import copy
    from openpyxl import load_workbook
    from ..comparison_layout import copy_cell_style
    source_book = load_workbook(path)
    from ..workbook_notes import restore_notes
    restore_notes(source_book)
    try:
        if source_sheet == template.DEFAULT_SHEET and 'ВОР АР' in source_book.sheetnames:
            source_sheet = 'ВОР АР'
        if source_sheet not in source_book.sheetnames:
            return
        source = source_book[source_sheet]
        target = book.create_sheet(title)
        for row in source:
            for cell in row:
                destination = target.cell(cell.row, cell.column, cell.value)
                copy_cell_style(cell, destination)
                if cell.comment:
                    destination.comment = copy(cell.comment)
        for area in source.merged_cells.ranges:
            target.merge_cells(str(area))
        for key, dimension in source.column_dimensions.items():
            target.column_dimensions[key] = copy(dimension)
        for key, dimension in source.row_dimensions.items():
            target.row_dimensions[key] = copy(dimension)
        target.sheet_properties = copy(source.sheet_properties)
        target.page_setup = copy(source.page_setup)
        target.print_options = copy(source.print_options)
        if source.print_area:
            target.print_area = str(source.print_area)
    finally:
        source_book.close()


def _compare_sources(generated, customer, output_path, llm, section_context=None, architecture=False):
    from ..comparison_typical import compare_workbooks
    from ..comparison_layout import typical_views
    from . import reconcile
    typical = compare_workbooks(generated, customer)
    def explain(rows):
        if not architecture:
            return reconcile.explain(rows)
        counts = {key: 0 for key in reconcile.VERDICTS}
        for row in rows:
            if row.get('isSeparator'):
                continue
            g, c = row.get('generatedQuantity'), row.get('customerQuantity')
            incomplete = row.get('status') in ('ifc_quantity_incomplete', 'project_quantity_incomplete', 'parameters_missing', 'parameters_mismatch')
            if row.get('section') == 'Раздел 999. Не распределено по типовому ВОР':
                verdict, why = 'unassigned', 'Раздел типовой ВОР или единица измерения не определены по исходным данным.'
            elif row.get('status') in ('only_ifc', 'only_project'):
                verdict, why = 'one_sided', ('Позиция есть только в сформированном перечне.' if row['status'] == 'only_ifc'
                                        else 'Позиция есть только в ВОР заказчика.')
            elif row.get('status') == 'parameters_mismatch':
                from ..estimate_parameter_comparison import explanation
                verdict, why = 'parameters', explanation(row['parameterComparison'])
            elif g is not None and c is not None and not incomplete and abs(g-c) <= max(.005, .03 * max(abs(g), abs(c))):
                verdict, why = 'match', 'Объёмы совпадают в пределах допуска 3%.'
            elif g is not None and c is not None and not incomplete:
                verdict, why = 'difference', f'Объём заказчика отличается от сформированного на {c-g:.2f} {row.get("unit") or ""}.'
            else:
                verdict, why = 'incomplete', 'Для численного сравнения недостаточно исходных данных об объёме.'
            if row.get('isAggregate'):
                why += ' Сопоставлены суммы по типовой работе; объёмы по маркам не распределялись.'
            row.update(verdict=verdict, why=why, ourSource=row.get('generatedVolumeSource', ''))
            counts[verdict] += 1
        return {'counts': counts, 'total': sum(counts.values())}
    summary = explain(typical['rows'])
    if llm is not None:
        from ..comparison_ai_reason import add_ai_reasons
        add_ai_reasons(typical, llm=llm)
    else:
        typical['aiReasonSummary'] = {'requested':0,'completed':0,'failed':0}
    book = typical_views(typical)
    display_rows = [row for row in typical['rows'] if not row.get('sourceOnly') and not row.get('coveredByAggregate')]
    summary = explain(display_rows)
    try:
        from .section_reports import write as write_sections
        section_rows = []
        section_summary = write_sections(book, include_ai='aiReasonVersion' in typical, report_rows=section_rows, **(section_context or {}))
        _copy_source(book, generated, 'Сформированная ВОР')
        _copy_source(book, customer, 'ВОР заказчика')
        if architecture:
            _copy_source(book, generated, 'Источники модели', source_sheet='Источники работ')
            _copy_source(book, customer, 'Источники заказчика', source_sheet='Источники работ')
        from .stair_report import ELEMENTS_TITLE
        _copy_source(book, generated, ELEMENTS_TITLE, source_sheet=ELEMENTS_TITLE)
        from .stair_report import read_records, write_comparison
        stair_generated = read_records(generated)
        stair_customer = read_records(customer)
        if stair_generated is not None:
            write_comparison(book, stair_generated, stair_customer or [])
        reconcile.write_excel(display_rows, summary, str(output_path), workbook=book)
        if architecture:
            # The structural summary includes assumptions about concrete and reinforcement.
            summary_sheet = book['Итог']
            summary_sheet.delete_rows(1, summary_sheet.max_row)
            for line in (f"Сравнено строк: {summary['total']}",
                         f"Совпадает в пределах допуска 3%: {summary['counts']['match']}",
                         f"Различается объём: {summary['counts']['difference']}",
                         f"Различаются материалы или параметры: {summary['counts']['parameters']}",
                         f"Есть только с одной стороны: {summary['counts']['one_sided']}",
                         f"Недостаточно данных об объёме: {summary['counts']['incomplete']}",
                         f"Не определён раздел или единица: {summary['counts']['unassigned']}",
                         'Нераспределённые строки сохранены отдельно; объёмы не перераспределяются.'):
                summary_sheet.append([line])
            from .workbook import save_vor
            save_vor(book, str(output_path))
        from ..final_report import _write, SECTION_SNAPSHOT
        from .formation_cache import digest
        from .source_totals import coverage_warnings
        warnings = []
        if not architecture and section_context and section_context.get('index') and section_context.get('docs'):
            warnings = coverage_warnings(section_context['index'].elements, documents.customer_rows(section_context['docs']))
        _write(Path(output_path).parent / SECTION_SNAPSHOT, {'rows': section_rows, 'warnings': warnings, 'sections': list(section_summary['sections']),
               'sources': [digest(generated), digest(customer)], 'available': bool(section_context and section_context.get('index') and section_context.get('docs'))})
    finally:
        book.close()
    rows = [row for row in typical['rows'] if not row.get('isSeparator')]
    return {'file':str(output_path), 'comparisonApproach':'original_workbooks', 'sectionComparison':section_summary,
            'aiReasonSummary':typical.get('aiReasonSummary', {}),
            'template_rows':len(rows), 'verdicts':dict(summary['counts']),
            'filled_ours':sum(row.get('generatedQuantity') is not None for row in rows),
            'filled_vor':sum(row.get('customerQuantity') is not None for row in rows),
            'filled_both':sum(row.get('generatedQuantity') is not None and row.get('customerQuantity') is not None for row in rows)}


def _build(run_dir, output_path=None, template_path=None, session=None, llm=None, on_file=None):
    from .. import vor_comparison as vc
    from .typical_fill import OUTPUT_FILENAME, GENERATED_FILENAME, CUSTOMER_FILENAME

    root = Path(run_dir)
    raw = vc._find_session_dir(str(root), 'IFC_исходные_параметры.json')
    if not raw:
        raise ValueError('Для формирования типовых ВОР нужны исходные элементы IFC. Повторите обработку модели.')
    session = session or {}
    vor_path = session.get('vor_file_path') or vc._find_vor_pdf(str(root))
    from ..customer_documents import read_vor, populate_documents
    import_report = {}
    if vor_path and Path(vor_path).is_file():
        vor_rows = read_vor(vor_path, report=import_report)
        import json
        (root / 'ВОР_заказчика_разбор.json').write_text(json.dumps(import_report,ensure_ascii=False,indent=2),encoding='utf-8')
    else:
        vor_rows, _ = vc._load_vor_rows(str(root))
    if not vor_rows:
        raise ValueError('ВОР заказчика не разобран: проверьте состояние загруженного документа')
    paths = {kind: session.get(f'{kind}_file_path') for kind in ('pos','pz','pd')}
    docs = documents.load_documents(paths, use_llm=False)
    vor_path = vor_path or 'ВОР заказчика'
    populate_documents(docs, vor_path, raw_rows=vor_rows)

    from .elements import ElementIndex
    index = ElementIndex.from_raw_dump(str(raw), ifc_path=session.get('ifc_file_path'))
    index.apply_vor_foundation_changes(vor_rows)
    prepared_rows = documents.customer_rows(docs)
    prepared_template = template.parse_template(template_path)
    generated, customer = root / GENERATED_FILENAME, root / CUSTOMER_FILENAME
    # Use the original rules: IFC quantities and concrete, document reinforcement,
    # and source rows for joints, waterproofing, and thermal insulation.
    generated_stats = builder.build_vor(str(raw), docs, str(generated), template_path=template_path,
                                        ifc_name=session.get('original_filename') or 'Модель IFC',
                                        prepared_index=index, prepared_template=prepared_template)
    if on_file:
        on_file(generated)
    customer_stats = customer_vor.build_customer_vor(
        str(vor_path), str(customer), template_path=template_path, elements_json_path=str(raw), raw_rows=vor_rows,
        prepared_rows=prepared_rows, prepared_rebar=docs.rebar, prepared_index=index, prepared_template=prepared_template,
        shared_rebar_scopes=generated_stats.get('shared_rebar_scopes', ()))
    # A source total shared on either side must have the same explicit group
    # in both workbooks. It cannot become a different construction by matching.
    if on_file:
        on_file(customer)
    shared = sorted(set(generated_stats.get('shared_rebar_scopes', ())) |
                    set(customer_stats.get('shared_rebar_scopes', ())))
    if set(shared) != set(generated_stats.get('shared_rebar_scopes', ())):
        generated_stats = builder.build_vor(str(raw), docs, str(generated), template_path=template_path,
            ifc_name=session.get('original_filename') or 'Модель IFC', prepared_index=index,
            prepared_template=prepared_template, shared_rebar_scopes=shared)
        if on_file:
            on_file(generated)
    result = _compare_sources(generated, customer, output_path or root / OUTPUT_FILENAME, llm,
        section_context=dict(run_dir=root, index=index, docs=docs, template_path=template_path, prepared_template=prepared_template,
                             vor_path=str(vor_path), ifc_name=session.get('original_filename') or 'Модель IFC'))
    if on_file:
        on_file(result["file"])
    result.update(source_files=[{'kind':'generated','file':str(generated)},
                                {'kind':'customer','file':str(customer)}],
                  generated=generated_stats, customer=customer_stats, formation='ifc_documents',
                  documentImport={**import_report.get('stats', {}),
                                  'status':import_report.get('status','ready'),
                                  'warnings':[dict(location=issue.get('location',''),message=issue.get('message',''))
                                              for issue in import_report.get('issues',[])
                                              if issue['kind'] in ('unparsed_table','unparsed_rows','semantic_fallback_failed')]})
    return result


def build(run_dir, output_path=None, template_path=None, session=None, llm=None, force=False, on_file=None):
    """Original IFC/document formation and workbook comparison, reusing unchanged results."""
    from . import formation_cache
    root = Path(run_dir)
    root.mkdir(parents=True, exist_ok=True)
    architecture = (session or {}).get('processing_type') == 'ARCH'
    if not architecture:
        template_path = template_path or template.DEFAULT_TEMPLATE_PATH
    # Custom clients are intentionally not reused as a persistent model identity.
    use_cache = llm is None and output_path is None
    with formation_cache.vor_lock(root):
        key = formation_cache.fingerprint(root, template_path, session) if use_cache else None
        if use_cache and not force:
            cached = formation_cache.load(root, key)
            if cached is not None:
                return cached
        if architecture:
            from ..architecture import typical_reference, typical_vor
            typical_reference.refresh()
            result = typical_vor.build(root, session, output_path=output_path, llm=llm, on_file=on_file)
        else:
            result = _build(run_dir, output_path=output_path, template_path=template_path, session=session, llm=llm, on_file=on_file)
        result['cacheHit'] = False
        if use_cache:
            formation_cache.save(root, key, result)
        return result
