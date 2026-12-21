"""Recover face areas for legacy architecture runs that used total mesh surface."""
import json
import math
import re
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


def covering_area(row):
    """Only use a measured solid, never the bounding box volume."""
    volume = _number(row.get('QTO_geom::Объём_м3'))
    depth = _number(row.get('Свойство::IfcMaterialLayer::LayerThickness'))
    scale = _number(row.get('АР_Масштаб_длины_IFC_в_метры'))
    if not (volume and depth and scale):
        return None
    depth *= scale
    # A folded sheet has two skins plus narrow edges. Reject solid proxies.
    surface = _number(row.get('QTO_bbox::Площадь_поверхности_м2'))
    if surface and depth <= .005 and .97 <= 2 * volume / (depth * surface) <= 1.001:
        return volume / depth


def face_area(element, row):
    import ifcopenshell.geom
    import numpy as np
    from shapely import polygons, union_all
    shape = ifcopenshell.geom.create_shape(ifcopenshell.geom.settings(), element)
    vertices = np.asarray(shape.geometry.verts).reshape(-1, 3)
    if row.get('PredefinedType') == 'CLADDING':
        depth = _number(row.get('Свойство::IfcMaterialLayer::LayerThickness'))
        scale = _number(row.get('АР_Масштаб_длины_IFC_в_метры'))
        if not depth or not scale:
            return None
        axes = np.flatnonzero(np.isclose(np.ptp(vertices, axis=0), depth * scale, atol=1e-6))
        if len(axes) != 1:
            return None
        vertices = np.delete(vertices, axes[0], axis=1)
    else:
        vertices = vertices[:, :2]
    triangles = vertices[np.asarray(shape.geometry.faces).reshape(-1, 3)]
    return _number(union_all(polygons(triangles)).area)


def sheet_quantity(members, materials):
    """Measure folded sheets using model thickness, never nominal stock thickness."""
    areas = []
    thickness_warning = False
    if not members or len(members) != len(materials):
        return None, 'Не удалось проверить материалы всех элементов покрытия.'
    for member, material in zip(members, materials):
        row = member['row']
        labels = [str(v) for k, v in row.items() if k.split('::')[-1] in
                  ('MGE_Name', 'MGE_Material', 'MGE_CoveringType', 'Material', 'Материал')]
        text = ' '.join([material, *labels]).lower()
        if 'алюмин' in text:
            return None, 'IFC указывает алюминий. Проверить материал до применения расценки на оцинкованную сталь.'
        if not re.search(r'оцинкованн\w*\s+стал|стал\w*\s+оцинкованн', text) or re.search(
                r'не[ -]?оцинкован|без оцинков', text):
            return None, 'Не подтверждена оцинкованная сталь для каждого элемента. Проверить спецификацию покрытия.'
        area = covering_area(row)
        if not area:
            return None, 'Геометрия не подтверждает площадь листа. Требуется развёртка покрытия.'
        areas.append(area)
        nominal = re.search(r'оцинкованн\w*\s+стал\w*\s+(\d+(?:[.,]\d+)?)\s*мм', text)
        if nominal:
            depth = float(row['Свойство::IfcMaterialLayer::LayerThickness']) * float(row['АР_Масштаб_длины_IFC_в_метры']) * 1000
            thickness_warning |= not math.isclose(float(nominal[1].replace(',', '.')), depth, abs_tol=.001)
    origin = 'Сумма площадей развёртки по элементам IFC (объём / толщина модели)'
    if thickness_warning:
        origin += '. Проверить толщину листа — в названии и геометрии IFC она различается'
    return sum(areas), origin


def _check_sheets(works, members, elements):
    from ifcopenshell.util.element import get_material
    materials = [str(getattr(get_material(el, should_skip_usage=True), 'Name', '') or '') for el in elements]
    area, note = sheet_quantity(members, materials)
    for work in works:
        work.pop('export_quantity', None)
        work.pop('export_quantity_source', None)
        work['quantity'] = {}
        work['architecture_quantity_sources'] = {}
        work['quantityStatus'] = 'missing_data'
        work['quantity_note'] = note
        if area:
            from .ai_selection import apply_quantity
            work['architecture_operation']['quantity_basis'] = 'area'
            apply_quantity(work, {}, {'area_m2': area, '_sources': {'area_m2': note}}, len(members))


def fill_areas(folder, entries, payloads):
    from .ai_selection import apply_quantity
    model = None
    for entry in entries:
        if entry['element'].get('ifc_class') != 'IfcCovering':
            continue
        q = entry.setdefault('group_quantity', {})
        sheets = [w for w in entry['selected_works'] if str(w.get('pressmark')).startswith('3.12-14-')
                  and 'оцинкован' in str(w.get('title')).lower()]
        works = [w for w in entry['selected_works'] if w not in sheets and
                 (w.get('architecture_operation') or {}).get('quantity_basis') in ('area', 'layer_volume')]
        if not sheets and (not works or _number(q.get('area_m2'))):
            continue
        # A supplied plan area is not proof of developed area. Fail closed even on missing IFC.
        if sheets:
            _check_sheets(sheets, [], [])
        indices = entry.get('source_indices') or []
        if not indices or any(i < 0 or i >= len(payloads) for i in indices):
            continue
        members = [payloads[i]['element'] for i in indices]
        ids = {e.get('global_id') for e in members}
        if len(ids) != len(indices) or None in ids or members[0]['global_id'] != entry['element'].get('global_id'):
            continue
        projection = works and not _number(q.get('area_m2')) and all(
            e.get('predefined_type') in ('FLOORING', 'CLADDING') for e in members)
        if not (projection or sheets):
            continue
        paths = list((Path(folder).parent / 'original').glob('*.[iI][fF][cC]'))
        if len(paths) != 1:
            continue
        import ifcopenshell
        from shapely.errors import GEOSException
        try:
            if model is None:
                model = ifcopenshell.open(str(paths[0]))
            elements = [model.by_guid(e['global_id']) for e in members]
            if sheets:
                _check_sheets(sheets, members, elements)
            if not projection:
                continue
            areas = [face_area(el, e['row']) for el, e in zip(elements, members)]
        except (RuntimeError, ValueError, OSError, GEOSException):
            continue
        if not all(areas):
            continue
        q['area_m2'] = sum(areas)
        q.setdefault('_sources', {})['area_m2'] = f'проекция на плоскость покрытия IFC с объединением граней ({len(areas)} эл., {sum(areas):.6f} м²)'
        for work in works:
            apply_quantity(work, payloads[indices[0]], q, len(indices))
