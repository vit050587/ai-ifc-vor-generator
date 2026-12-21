"""Working IFC for one coordinated set. The uploaded originals remain intact."""
import hashlib
import json
from pathlib import Path

import ifcopenshell
import ifcopenshell.geom
import ifcopenshell.util.unit
import numpy as np

REPORT = 'Контроль_моделей_IFC.json'


def _geometry(element, settings):
    if not element.Representation:
        return None
    try:
        shape = ifcopenshell.geom.create_shape(settings, element)
        xyz = np.asarray(shape.geometry.verts).reshape(-1, 3)
        faces = np.asarray(shape.geometry.faces, dtype=int).reshape(-1, 3)
        if not len(faces) or not np.isfinite(xyz).all():
            return None
        # World-space triangle mesh, independent of vertex and triangle numbering.
        points = np.rint(xyz * 1000000).astype('<i8').view('V24').ravel()
        triangles = np.sort(points[faces], axis=1).view('V72').ravel()
        return hashlib.sha256(np.sort(triangles)).hexdigest()
    except (RuntimeError, ValueError, IndexError):
        return None


def combine(items, target, events):
    from ifcopenshell.api.root import remove_product
    from ifcopenshell.util.element import replace_attribute
    settings = ifcopenshell.geom.settings()
    settings.set('use-world-coords', True)
    combined = None
    seen_files, sources, shapes, guids = {}, {}, {}, {}
    report = {'файлы': [], 'дубли': [], 'без проверки геометрии': []}
    for index, item in enumerate(items, 1):
        path, name = Path(item['path']), item['name']
        label = f'{index}. {name}'
        events.send(('progress', (10 + 4 * (index-1) // len(items), f'Сверка IFC {index}/{len(items)} · {name}')))
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024*1024), b''):
                digest.update(block)
        key = digest.hexdigest()
        if key in seen_files:
            report['дубли'].append([label, seen_files[key], 'одинаковые файлы'])
            continue
        seen_files[key] = label
        model = ifcopenshell.open(str(path))
        projects = model.by_type('IfcProject')
        if len(projects) != 1:
            raise ValueError(f'{name}: ожидается один IfcProject')
        units = tuple(ifcopenshell.util.unit.calculate_unit_scale(model, unit)
                      for unit in ('LENGTHUNIT', 'AREAUNIT', 'VOLUMEUNIT'))
        if combined is None:
            schema, scale = model.schema_identifier, units
        elif (schema, scale) != (model.schema_identifier, units):
            raise ValueError(f'{name}: разные схемы IFC или единицы измерения. Нужен согласованный комплект.')
        pending, duplicates, local_ids = {}, [], set()
        for element in model.by_type('IfcElement'):
            if element.is_a('IfcOpeningElement'):
                continue
            guid = element.GlobalId
            if not guid or guid in local_ids:
                raise ValueError(f'{name}: пустой или повторный GlobalId {guid}')
            local_ids.add(guid)
            signature = _geometry(element, settings)
            identity = (element.is_a(), signature)
            if guid in guids and (not signature or guids[guid] != identity):
                raise ValueError(f'{name}: конфликт GlobalId {guid} с {sources[guid]}. Проверьте версии моделей.')
            previous = guid if guid in guids else shapes.get(identity) if signature else None
            if previous:
                report['дубли'].append([label, guid, sources[previous], previous,
                                          'GlobalId и геометрия' if previous == guid else 'одинаковая геометрия и класс'])
                duplicates.append(element)
                continue
            if not signature:
                report['без проверки геометрии'].append([label, guid])
            pending[guid] = identity
        for element in duplicates:
            remove_product(model, product=element)
        for guid, identity in pending.items():
            sources[guid] = label
            guids[guid] = identity
            if identity[1]:
                shapes.setdefault(identity, guid)
        report['файлы'].append({'источник': label, 'учтено': len(pending), 'исключено': len(duplicates)})
        if combined is None:
            combined = model
            project = projects[0]
        else:
            imported = combined.add(projects[0])
            for entity in model.by_type('IfcRoot'):
                if entity != projects[0]:
                    combined.add(entity)
            if imported != project:
                for inverse in combined.get_inverse(imported):
                    replace_attribute(inverse, imported, project)
                combined.remove(imported)
        del model, projects, duplicates
    actual = [e.GlobalId for e in combined.by_type('IfcElement') if not e.is_a('IfcOpeningElement')]
    if len(actual) != len(sources) or set(actual) != set(sources):
        raise ValueError('После объединения IFC не сходится состав элементов')
    combined.write(str(target))
    report['источники'] = sources
    Path(target).with_name(REPORT).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return sources
