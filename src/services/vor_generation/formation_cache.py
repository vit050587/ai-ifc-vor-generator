"""Content-validated cache and per-session locking for completed typical VORs."""
import hashlib
import json
import os
import threading
import uuid
from pathlib import Path

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()
CACHE_FILENAME = '.typical_formation_cache.json'
VERSION = 5


def session_lock(folder):
    key = str(Path(folder).resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def vor_lock(folder):
    # The estimate can take minutes and writes independent outputs.
    return session_lock(Path(folder) / CACHE_FILENAME)


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def fingerprint(folder, template_path, session):
    from .. import vor_comparison as vc
    from .. import perechen_kb as kb
    from src.core.config import load_config
    cfg = load_config()
    folder = Path(folder)
    inputs = [template_path, vc._find_session_dir(str(folder), 'IFC_исходные_параметры.json'),
              vc._find_session_dir(str(folder), vc.VOR_JSON), vc._find_vor_pdf(str(folder))]
    from .rates import CATALOG_PATH, EXPERT_84, VERIFIED_223
    inputs.append(CATALOG_PATH)
    if (session or {}).get('processing_type') != 'ARCH':
        inputs.extend((EXPERT_84, VERIFIED_223, folder / 'Смета_данные_current.json', folder / 'Смета_данные_selected.json'))
    inputs.extend((session or {}).get(f'{kind}_file_path') for kind in ('vor','pos','pz','pd'))
    final_works = vc._find_session_dir(str(folder), vc.FINAL_WORKS_JSON)
    if final_works:
        inputs.extend((final_works, str(Path(final_works).with_suffix('.xlsx'))))
    # Changes to calculation/rendering code must also invalidate the result.
    package = Path(__file__).parent
    if (session or {}).get('processing_type') == 'ARCH':
        from ..architecture.typical_reference import REFERENCE
        inputs.extend([REFERENCE, folder / 'Подобранные_таблицы_работ.json'])
        inputs.extend(package.parent / 'architecture' / name for name in
                      ('typical_reference.py', 'typical_vor.py', 'area_recovery.py'))
    inputs.extend(package.glob('*.py'))
    inputs.extend((package.parent / 'customer_documents').glob('*.py'))
    inputs.extend(package.parent / name for name in (
        'works_comparison/units.py','final_report.py','comparison_typical.py','comparison_layout.py','comparison_ai_reason.py','comparison_wording.py','quantity_comments.py','workbook_notes.py',
        'doc_pdf_parser.py','vor_parser.py','vor_comparison.py','pd_parser.py','ifc_quantities.py','construction_method.py',
        'estimate_parameter_comparison.py','stair_formwork.py','wall_formwork.py','tsn_quantity_rules.py',
        'ifc_raw_dump.py','ifc_geometry_quantities.py','group_excel.py','contact_formwork.py',
        'structural_classification.py','final_quantity_rules.py','quantity_measure.py','ifc_reference_builder.py','works_final_selector.py','perechen_kb.py'))
    from ..stair_formwork import find_ifc
    raw = vc._find_session_dir(str(folder), 'IFC_исходные_параметры.json')
    if raw:
        inputs.append(find_ifc(raw, (session or {}).get('ifc_file_path')))
    records = []
    for path in sorted({str(Path(p).resolve()) for p in inputs if p and Path(p).is_file()}):
        records.append((path, digest(path)))
    payload = {'version':VERSION, 'files':records, 'session':{
        'architecture':(session or {}).get('processing_type') == 'ARCH',
        'original_filename':(session or {}).get('original_filename')},
        'llm':{'server':kb.OLLAMA_URL,'model':kb.KB_MODEL,
               'documents':cfg.documents_model,
               'customer':kb.CUSTOMER_DOCUMENTS_MODEL, 'comparison':cfg.comparison_model,
               'coefficients':cfg.coefficients_model,
               'temperature':0,'num_predict':kb.KB_NUM_PREDICT,'timeout':kb.KB_TIMEOUT,'think':False}}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def load(folder, key):
    try:
        cached = json.loads((Path(folder) / CACHE_FILENAME).read_text())
        if cached['key'] != key:
            return None
        for path, expected in cached['artifacts'].items():
            if not Path(path).is_file() or digest(path) != expected:
                return None
        result = cached['result']
        result['cacheHit'] = True
        return result
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save(folder, key, result):
    # A failed model explanation remains retryable on the next request.
    if result.get('aiReasonSummary', {}).get('failed', 0) or result.get('documentImport',{}).get('status')=='partial':
        return
    paths = [result['file'], *[item['file'] for item in result['source_files']]]
    from ..final_report import SECTION_SNAPSHOT
    section_file = Path(folder) / SECTION_SNAPSHOT
    if section_file.is_file():
        paths.append(str(section_file))
    paths.extend(str(Path(path).with_suffix('.model-links.json')) for path in list(paths)
                 if Path(path).with_suffix('.model-links.json').is_file())
    payload = {'key':key,'result':result,'artifacts':{str(path):digest(path) for path in paths}}
    target = Path(folder) / CACHE_FILENAME
    temporary = target.with_name(target.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
