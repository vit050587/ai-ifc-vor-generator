"""Смежные стены для проверки геометрии сечения — только проверка ЦИМ.

Фрагмент стены (U-образная стена, смоделированная несколькими элементами
``IfcWall``, короткий переход стены) касается другой стены в плане на той же
высоте. Такой элемент — часть стены, а не колонна/пилон, даже если его сечение
короткое (``b/a`` маленькое или ``h/b > 3``).

«Явная стена» — элемент ``IfcWall``, который сам по сечению не может быть
колонной/пилоном (``b/a > PYLON_RATIO``): касание явной стены подтверждает,
что короткий элемент — фрагмент стены.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

import numpy as np

from .section import ADJACENT_WALL, BBOX_LENGTH, BBOX_WIDTH, PYLON_RATIO, WALL_CLASSES

# Допуск контакта в плане и по высоте (м): соседние элементы касаются точно,
# триангуляция может расходиться на доли миллиметра.
CONTACT_TOLERANCE_M = 0.01


def _positive(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _wall_ratio(row: Mapping[str, Any]) -> Optional[float]:
    """b/a по габаритам меша из сырого дампа."""
    low = _positive(row.get(BBOX_WIDTH))
    high = _positive(row.get(BBOX_LENGTH))
    if low is None or high is None:
        return None
    return max(low, high) / min(low, high)


def _mesh_footprint(element, settings) -> Optional[Tuple[Any, float, float]]:
    """След элемента в плане (мировые координаты, м) и диапазон по высоте."""
    import ifcopenshell.geom
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    shape = ifcopenshell.geom.create_shape(settings, element)
    vertices = np.asarray(shape.geometry.verts, dtype=float).reshape(-1, 3)
    faces = np.asarray(shape.geometry.faces, dtype=int).reshape(-1, 3)
    if not len(faces):
        return None
    polygons = [Polygon(triangle[:, :2]) for triangle in vertices[faces]]
    polygons = [polygon for polygon in polygons if polygon.area > 1e-9]
    if not polygons:
        return None
    return (
        unary_union(polygons),
        float(vertices[:, 2].min()),
        float(vertices[:, 2].max()),
    )


def _mark_adjacent(walls, geometry, explicit) -> int:
    """Отметить строки стен, касающиеся стены из ``explicit``."""
    if not explicit:
        return 0
    from shapely import STRtree

    tree = STRtree([geometry[guid][0] for guid in explicit])
    marked = 0
    for row in walls:
        guid = str(row["GlobalId"])
        current = geometry.get(guid)
        if current is None:
            continue
        footprint, z_min, z_max = current
        for index in tree.query(
            footprint, predicate="dwithin", distance=CONTACT_TOLERANCE_M
        ):
            other = explicit[index]
            if other == guid:
                continue
            _, other_z_min, other_z_max = geometry[other]
            if min(z_max, other_z_max) - max(z_min, other_z_min) > CONTACT_TOLERANCE_M:
                row[ADJACENT_WALL] = True
                marked += 1
                break
    return marked


def mark_adjacent_walls(model, rows: Iterable[Dict[str, Any]]) -> int:
    """Отметить ``ADJACENT_WALL`` стены, касающиеся явной стены.

    ``rows`` — строки сырого дампа одного файла; отметка пишется в ту же
    строку (``QTO_bbox::Смежная_стена``). Возвращает число отмеченных строк.
    """
    import ifcopenshell.geom

    walls = [
        row for row in rows
        if str(row.get("IfcClass") or "") in WALL_CLASSES and row.get("GlobalId")
    ]
    if len(walls) < 2:
        return 0
    settings = ifcopenshell.geom.settings()
    settings.set(settings.USE_WORLD_COORDS, True)
    geometry = {}
    for row in walls:
        guid = str(row["GlobalId"])
        try:
            element = model.by_guid(guid)
            footprint = _mesh_footprint(element, settings) if element else None
        except Exception:  # элемент без геометрии не отмечаем
            footprint = None
        if footprint is not None:
            geometry[guid] = footprint
    explicit = []
    for row in walls:
        guid = str(row["GlobalId"])
        ratio = _wall_ratio(row)
        if guid in geometry and ratio is not None and ratio > PYLON_RATIO:
            explicit.append(guid)
    return _mark_adjacent(walls, geometry, explicit)


if __name__ == "__main__":  # самопроверка: python -m src.services.check_model.adjacency
    from shapely.geometry import box

    def _row(guid, width, length):
        return {
            "GlobalId": guid,
            "IfcClass": "IfcWall",
            BBOX_WIDTH: width,
            BBOX_LENGTH: length,
        }

    _rows = [_row("short", 300, 1800), _row("long", 300, 6000), _row("far", 300, 600)]
    _geometry = {
        "short": (box(0, 0, 1.8, 0.3), 0.0, 6.0),
        "long": (box(1.8, 0, 7.8, 0.3), 0.0, 6.0),
        "far": (box(20, 0, 20.6, 0.6), 0.0, 6.0),
    }
    assert _mark_adjacent(_rows, _geometry, ["long"]) == 1
    assert _rows[0].get(ADJACENT_WALL) is True and not _rows[2].get(ADJACENT_WALL)
    # Та же стена, но на другой высоте — не смежная.
    _rows[0].pop(ADJACENT_WALL)
    _geometry["long"] = (box(1.8, 0, 7.8, 0.3), 10.0, 16.0)
    assert _mark_adjacent(_rows, _geometry, ["long"]) == 0
    print("adjacency.py: ok")
