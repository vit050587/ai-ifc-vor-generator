"""Public entry point for the current pair of typical VORs and their comparison."""

OUTPUT_FILENAME = "Типовая_ВОР_сверка.xlsx"
GENERATED_FILENAME = "Сформированный_ВОР_типовой.xlsx"
CUSTOMER_FILENAME = "ВОР_заказчика_типовой.xlsx"


def build(run_dir, output_path=None, template_path=None, *, session=None, llm=None, force=False, on_file=None):
    from . import session_typical
    return session_typical.build(run_dir, output_path=output_path, template_path=template_path,
                                 session=session, llm=llm, force=force, on_file=on_file)


def can_prepare(folder, session):
    from .. import vor_comparison as vc
    from pathlib import Path
    root = Path(folder)
    model = vc.FINAL_WORKS_JSON if session.get('processing_type') == 'ARCH' else 'IFC_исходные_параметры.json'
    if not any((d / model).is_file() for d in (root, root.parent)):
        return False
    return bool(session.get('vor_file_path') or any(
        (d / vc.VOR_JSON).is_file() or any(d.glob('vor_*.pdf'))
        for d in (root, root.parent, root.parent / 'original')))


def prepare(folder, session, *, force=False, on_file=None):
    """Keep the workbook pair, saved summary and review snapshot in sync."""
    from .. import final_report
    from . import formation_cache, saved_comparisons
    with formation_cache.vor_lock(folder):
        result = build(folder, session=session, force=force, on_file=on_file)
        report = final_report.prepared_report(folder) if result.get('cacheHit') else None
        if report is None:
            report = final_report.build(folder)
            result['reportSummary'] = report['summary']
            saved_comparisons.save(folder, result)
        else:
            result['reportSummary'] = report['summary']
        return result, report
