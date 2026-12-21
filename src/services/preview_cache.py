"""One atomically replaced, validated IFC preview per session."""
import hashlib
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from flask import Response

from . import materials_lookup, mssk_lookup
from .vor_generation.formation_cache import session_lock

logger = logging.getLogger(__name__)
CACHE_NAME = '.ifc-preview.cache'
VERSION = 1
_catalogs = None


def _stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return str(path), info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _key(folder, excel, session):
    global _catalogs
    catalogs = (_stamp(Path(materials_lookup._DEFAULT_MATERIALS_PATH)),
                _stamp(Path(mssk_lookup._DEFAULT_DATA_PATH)))
    if catalogs != _catalogs:
        materials_lookup.build_materials_lookup.cache_clear()
        materials_lookup.build_material_children_map.cache_clear()
        mssk_lookup.build_mssk_lookup.cache_clear()
        _catalogs = catalogs
    paths = [excel, folder / 'IFC_исходные_параметры.xlsx',
             folder / 'ifc_elements_output.json', folder / 'ifc_raw_elements_grouped.json']
    # enrich_frame may also use a dump beside a legacy workbook.
    paths.extend(parent / 'IFC_исходные_параметры.json'
                 for parent in dict.fromkeys([folder, *excel.parents[:3]]))
    directory = folder / 'original' if (folder / 'original').is_dir() else folder
    flags = [any(directory.glob('blueprint_painted*.png')), (directory / 'materials_colors.md').exists()]
    inputs = [VERSION, catalogs, flags, [_stamp(p) for p in paths], session.get('processing_type'),
              session.get('construction_types', {})]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).digest()


def _read(path, key):
    try:
        with path.open('rb') as file:
            if file.read(32) != key:
                return None
            checksum = file.read(32)
            data = file.read()
        if hashlib.sha256(data).digest() == checksum:
            return data
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning('Не удалось прочитать кеш предпросмотра %s', path, exc_info=True)


def _write(path, key, data):
    file = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with file:
            file.write(key)
            file.write(hashlib.sha256(data).digest())
            file.write(data)
        os.replace(file.name, path)
    finally:
        Path(file.name).unlink(missing_ok=True)


def cached_preview(folder, excel, session, build):
    path = folder / CACHE_NAME
    with session_lock(path):
        try:
            key = _key(folder, excel, session)
        except OSError:
            return build()
        data = _read(path, key)
        if data is not None:
            return Response(data, mimetype='application/json', headers={'X-Preview-Cache': 'hit'})

        response = build()
        response.headers['X-Preview-Cache'] = 'miss'
        if response.status_code == 200 and not response.cache_control.no_store:
            try:
                if key == _key(folder, excel, session):
                    _write(path, key, response.get_data())
            except OSError:
                logger.warning('Не удалось сохранить кеш предпросмотра %s', path, exc_info=True)
        return response
