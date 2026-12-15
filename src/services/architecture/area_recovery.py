"""Recover face areas for legacy architecture runs that used total mesh surface."""
import json
import math
from pathlib import Path


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) and value > 0 else None
    except (TypeError, ValueError):
        return None


def recover(root, session, entries):
    selection = root / 'Подобранные_таблицы_работ.json'
    if not selection.is_file():
        return {}
    specified = session.get('ifc_file_path')
    candidates = [Path(specified)] if specified and Path(specified).is_file() else list((root.parent / 'original').glob('*.ifc'))
    if len(candidates) != 1 or not candidates[0].is_file():
        return {}
    ifc_path = candidates[0]
    eligible = [(index, entry) for index, entry in enumerate(entries)
                if (entry.get('element') or {}).get('ifc_class') in ('IfcCovering', 'IfcWall', 'IfcWallStandardCase')
                and not (((entry.get('element') or {}).get('row') or {}).get('QTO_geom::Площадь_облицовки_м2') or
                         ((entry.get('element') or {}).get('row') or {}).get('QTO_geom::Площадь_стены_м2'))
                and any((work.get('architecture_operation') or {}).get('quantity_basis') == 'area'
                        or (work.get('source_only') and (work.get('architecture_operation') or {}).get('role') == 'adhesive')
                        for work in entry.get('selected_works') or [])]
    if not eligible:
        return {}
    fingerprint = [str(ifc_path.resolve()), ifc_path.stat().st_size, ifc_path.stat().st_mtime_ns,
                   selection.stat().st_size, selection.stat().st_mtime_ns, 1]
    cache_path = root / 'АР_площади_облицовок.json'
    try:
        cached = json.loads(cache_path.read_text(encoding='utf-8'))
        cached = cached.get('areas', {}) if cached.get('fingerprint') == fingerprint else {}
    except (OSError, ValueError, TypeError):
        cached = {}
    with selection.open(encoding='utf-8') as stream:
        selected = json.load(stream).get('elements') or []
    model = None
    changed = False
    output = {}
    for index, entry in eligible:
        old_sum = new_sum = 0.0
        changed_count = missing_count = 0
        indices = entry.get('source_indices') or []
        if not indices or any(not isinstance(i, int) or i < 0 or i >= len(selected) for i in indices):
            continue
        for i in indices:
            element = selected[i].get('element') or {}
            row = element.get('row') or {}
            old = _number(row.get('Площадь, м2'))
            old_sum += old or 0
            surface = _number(row.get('QTO_bbox::Площадь_поверхности_м2'))
            gid = element.get('global_id')
            if element.get('ifc_class') not in ('IfcCovering', 'IfcWall', 'IfcWallStandardCase') or not gid:
                if old is None:
                    missing_count += 1
                else:
                    new_sum += old
                continue
            if old is not None and (not surface or abs(old - surface) > max(.005, old * 1e-5)):
                new_sum += old
                continue
            if gid not in cached:
                if model is None:
                    import ifcopenshell
                    model = ifcopenshell.open(str(ifc_path))
                from ..ifc_geometry_quantities import compute
                try:
                    values = compute(model.by_guid(gid))
                    cached[gid] = _number(values.get('QTO_geom::Площадь_облицовки_м2') or
                                          values.get('QTO_geom::Площадь_стены_м2'))
                except (RuntimeError, ValueError, TypeError, AttributeError):
                    cached[gid] = None
                changed = True
            if cached[gid] is None:
                missing_count += 1
            else:
                new_sum += cached[gid]
                changed_count += 1
        expected = _number((entry.get('group_quantity') or {}).get('area_m2')) or 0
        if changed_count and (not expected or abs(old_sum - expected) <= max(.05, expected * 1e-4)):
            output[index] = (new_sum, expected, missing_count)
    if changed:
        try:
            cache_path.write_text(json.dumps({'fingerprint': fingerprint, 'areas': cached}, ensure_ascii=False), encoding='utf-8')
        except OSError:
            pass
    return output
