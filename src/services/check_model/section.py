"""Классификация железобетонных стен и колонн по сечению — только проверка ЦИМ.

Размеры берутся только из габаритов меша (``QTO_bbox::*_мм``); значения
атрибутов элемента (``RUS_Thickness``, ``RUS_Width``, ``RUS_Length``,
``RUS_Height``) не используются.

Роли габаритов меша:

* **толщина (ширина)** — меньшее сечение по горизонтали (``Ширина_мм``);
* **длина** — большее сечение по горизонтали (``Длина_мм``);
* **высота** — сечение по вертикали (``Высота_мм``); критерий ``h/b`` берёт
  высоту самого элемента: колонна проходит на всю высоту этажа, а подоконная
  часть стены — нет, и высота этажа вместо её собственной дала бы колонну.

Габариты меша — это сечение только у элемента с прямоугольным следом. У
изогнутой стены они описывают габарит дуги (в обследованной модели —
7,2 × 23,4 м при толщине 200 мм), поэтому такие элементы не классифицируются.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, Mapping, Optional

LABELS = {"wall": "Стена", "column": "Колонна", "pylon": "Пилон"}

BBOX_LENGTH = "QTO_bbox::Длина_мм"    # больший горизонтальный габарит меша
BBOX_WIDTH = "QTO_bbox::Ширина_мм"    # меньший горизонтальный габарит меша
BBOX_HEIGHT = "QTO_bbox::Высота_мм"
MESH_VOLUME = ("QTO_geom::Объём_м3", "QTO_bbox::Объём_м3")  # объём меша, не габарита
# Отметка смежности (adjacency.mark_adjacent_walls): элемент касается явной стены.
ADJACENT_WALL = "QTO_bbox::Смежная_стена"

WALL_CLASSES = frozenset({"IfcWall", "IfcWallStandardCase", "IfcWallElementedCase"})
COLUMN_CLASSES = frozenset({"IfcColumn", "IfcColumnStandardCase"})

# Критерий рабочей группы: колонна — b/a <= 2,5 или h/b > 3,
# пилон — b/a <= 4, остальное — стена.
COLUMN_RATIO = 2.5
PYLON_RATIO = 4.0
COLUMN_HEIGHT_RATIO = 3.0

# Доля габаритного прямоугольника, которую должен занимать след элемента.
# Изогнутая стена занимает единицы процентов (2,9 % и 1,5 % в обследованной
# модели), прямоугольная стена с проёмами — не меньше 40 %.
FOOTPRINT_SHARE = 0.25
# Меньший габарит тоньше 100 мм — обрезок геометрии, а не сечение (в модели
# есть стена 200 × 50 мм).
MIN_SECTION_MM = 100


def _number(value: Any) -> Optional[float]:
    """Число из значения дампа (в дампе числа бывают строками с запятой)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _size(row: Mapping[str, Any], bbox: str) -> Optional[float]:
    """Габарит меша (мм); ``None`` — колонка пуста."""
    value = _number(row.get(bbox))
    return value if value is not None and value > 0 else None


def _footprint_mm2(row: Mapping[str, Any], height_mm: Optional[float]) -> Optional[float]:
    """Площадь следа элемента в плане (мм²): объём меша / высота.

    Объём берётся по замкнутой геометрии IFC, а не габаритный: габаритный
    объём изогнутой стены равен произведению габаритов и следа не даёт.
    shortcut: без объёма (незамкнутая геометрия) изогнутая стена не
    распознаётся — тогда нужна ось из IFC, когда такой случай появится.
    """
    volume = next(
        (value for value in (_number(row.get(key)) for key in MESH_VOLUME)
         if value is not None),
        None,
    )
    if volume is None or not height_mm:
        return None
    return volume * 1_000_000_000.0 / height_mm


def _adjacent_wall(row: Mapping[str, Any]) -> bool:
    """Элемент касается другой явной стены (отметка из ``adjacency.py``)."""
    return str(row.get(ADJACENT_WALL) or "").strip().lower() in (
        "true", "1", "да", "yes",
    )


def _load_bearing(row: Mapping[str, Any]) -> Optional[bool]:
    """Несущая роль элемента: ``None`` — не подтверждена или противоречива."""
    found = set()
    for key, value in row.items():
        if not re.search(
            r"(?:^|::|_)(?:LoadBearing|Несущая|Несущий|Несущая конструкция)$",
            str(key),
            re.I,
        ):
            continue
        text = str(value).strip().lower()
        if text in ("true", "1", "да", "yes"):
            found.add(True)
        elif text in ("false", "0", "нет", "no"):
            found.add(False)
    return found.pop() if len(found) == 1 else None


_MATERIAL_KEY = re.compile(r"(?:^|::|_)(?:Материал|Material)$", re.I)
_BEARING_MATERIAL = re.compile(r"железобетон|ж/б", re.I)
_NON_BEARING_MATERIAL = re.compile(
    r"гипсокартон|гкл|гвл|перегород|минват|пенополистирол|стекл", re.I
)


def _material_bearing(row: Mapping[str, Any]) -> Optional[bool]:
    """Несущая роль по материалу, если атрибут LoadBearing не заполнен.

    Монолитный железобетон — несущий материал; лёгкие материалы (ГКЛ,
    минвата, стекло) — ненесущие. ``None`` — материал ответа не даёт.
    """
    texts = [
        str(value) for key, value in row.items()
        if value not in (None, "") and _MATERIAL_KEY.search(str(key))
    ]
    joined = " ".join(texts)
    bearing = bool(_BEARING_MATERIAL.search(joined))
    non_bearing = bool(_NON_BEARING_MATERIAL.search(joined))
    return bearing if bearing != non_bearing else None


def check(
    row: Mapping[str, Any],
    values: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Классифицировать стену или колонну по сечению.

    Args:
        row: строка сырого дампа (должна быть дополнена габаритами меша).
        values: значения требуемых атрибутов элемента (наименование, несущая
            роль); размеры сечения из них не берутся.

    Returns:
        Результат проверки (``candidates``, ``status``, ``section_ratio``, ...)
        или ``None``, если элемент вне проверки.
    """
    cls = str(row.get("IfcClass") or row.get("Тип элемента") or "")
    if cls in WALL_CLASSES:
        kind = "wall"
    elif cls in COLUMN_CLASSES:
        kind = "column"
    else:
        return None
    data = {
        **row,
        **{
            key: value
            for key, value in (values or {}).items()
            if value not in (None, "")
        },
    }
    text = " ".join(
        str(data.get(key) or "")
        for key in ("Name", "Имя", "ObjectType", "Элемент_ЦИМ", "RUS_MSSK_Element_Name")
    )
    if re.search(r"парапет|приям|фундамент", text, re.I):
        return None

    result: Dict[str, Any] = {
        "model_kind": kind,
        "candidates": [],
        "status": "unverified",
        "a_mm": None,
        "b_mm": None,
        "section_ratio": None,
        "height_mm": None,
        "height_ratio": None,
        "sources": [],
        "message": "",
    }
    bearing = _load_bearing(data)
    material_bearing = None
    if bearing is None:
        material_bearing = _material_bearing(data)
        bearing = material_bearing
    bearing_note = ""
    if material_bearing is not None:
        bearing_note = (
            "Атрибут несущей роли не заполнен; роль принята по материалу: "
            + ("несущий" if material_bearing else "ненесущий")
        )
    if bearing is False:
        result.update(
            status="not_applicable",
            message="Элемент ненесущий; критерий несущих стен, колонн и пилонов не применяется."
            + (f" {bearing_note}." if bearing_note else ""),
        )
        return result
    if re.search(r"кругл|кругов|оваль|тавров|двутавр|[Ø⌀]", text, re.I):
        result["message"] = (
            "Прямоугольное сечение не подтверждено; проверка по двум размерам неприменима."
        )
        return result

    low = _size(data, BBOX_WIDTH)
    high = _size(data, BBOX_LENGTH)
    height = _size(data, BBOX_HEIGHT)
    if low is None or high is None:
        result["message"] = (
            f"Нет габаритов меша: пусты {BBOX_WIDTH} и {BBOX_LENGTH}."
        )
        return result
    a, b = sorted((low, high))
    if a < MIN_SECTION_MM:
        result["message"] = (
            f"Меньший габарит {a:g} мм — обрезок геометрии, сечение не классифицируется."
        )
        return result
    footprint = _footprint_mm2(data, height)
    if footprint is not None and footprint < FOOTPRINT_SHARE * low * high:
        result["message"] = (
            "След элемента меньше четверти габаритного прямоугольника: стена "
            "изогнута или контур не прямоугольный, проверка по двум размерам неприменима."
        )
        return result
    ratio = b / a
    result.update(
        a_mm=a,
        b_mm=b,
        section_ratio=ratio,
        height_mm=height,
        height_ratio=height / b if height else None,
        sources=[BBOX_WIDTH, BBOX_LENGTH] + ([BBOX_HEIGHT] if height else []),
    )
    notes = [f"b/a = {ratio:g}" + (f"; h/b = {height / b:g}" if height else "")]
    if bearing_note:
        notes.append(bearing_note)
    if ratio <= COLUMN_RATIO or (height is not None and height / b > COLUMN_HEIGHT_RATIO):
        result["candidates"] = ["column"]
    elif ratio <= PYLON_RATIO:
        result["candidates"] = ["pylon"]
    else:
        result["candidates"] = ["wall"]
    # Фрагмент стены (U-образная стена из нескольких элементов, короткий
    # переход) касается явной стены — это стена, а не колонна/пилон.
    # shortcut: сечение с b/a <= 2,5 остаётся колонной даже в стене,
    # уточнять по оси стены, когда такой случай появится.
    if (
        kind == "wall"
        and result["candidates"] != ["wall"]
        and ratio > COLUMN_RATIO
        and _adjacent_wall(data)
    ):
        result["candidates"] = ["wall"]
        notes.append("Касается явной стены: фрагмент стены, а не колонна/пилон")
    expected = "column" if result["candidates"][0] in ("column", "pylon") else "wall"
    # Без высоты элемента критерий h/b > 3 не проверен: вывод делается только
    # там, где он не может изменить результат (b/a <= 2,5 — колонна).
    if height is None:
        notes.append("Высота элемента неизвестна; условие h/b > 3 не проверено")
    if bearing is True and (height is not None or ratio <= COLUMN_RATIO):
        result["status"] = "confirmed" if kind == expected else "conflict"
        if kind != expected:
            notes.append("Класс IFC расходится с геометрией сечения")
    result["message"] = ". ".join(notes)
    return result


if __name__ == "__main__":  # самопроверка: python -m src.services.check_model.section
    _bearing = {"Свойство::RusSet_Identification::RUS_LoadBearing": True}

    def _bbox(short, long, height):
        return {
            "QTO_bbox::Ширина_мм": short,
            "QTO_bbox::Длина_мм": long,
            "QTO_bbox::Высота_мм": height,
        }

    def _mesh(height, volume_m3):
        return {"QTO_bbox::Высота_мм": height, "QTO_geom::Объём_м3": volume_m3}

    # Колонна 500x500x4000 по мешу; атрибуты RUS_* с другими размерами не влияют.
    _column = check(
        {"IfcClass": "IfcColumn", **_bearing, **_bbox(500, 500, 4000), **_mesh(4000, 1.0)},
        {"RUS_Width": 200, "RUS_Height": 2000, "RUS_Length": 8340},
    )
    assert (_column["a_mm"], _column["b_mm"]) == (500, 500), _column
    assert _column["candidates"] == ["column"] and _column["status"] == "confirmed", _column
    assert _column["sources"] == [
        "QTO_bbox::Ширина_мм",
        "QTO_bbox::Длина_мм",
        "QTO_bbox::Высота_мм",
    ], _column
    # 400x1600 по мешу — пилон, хотя RUS_Width = 500.
    _pylon = check(
        {"IfcClass": "IfcColumn", **_bearing, **_bbox(400, 1600, 3000), **_mesh(3000, 1.92)},
        {"RUS_Width": 500, "RUS_Height": 500},
    )
    assert (_pylon["a_mm"], _pylon["b_mm"]) == (400, 1600), _pylon
    assert _pylon["candidates"] == ["pylon"], _pylon
    # Стена 300x63270 по мешу — стена, хотя RUS_Thickness = 200.
    _wall = check(
        {"IfcClass": "IfcWall", **_bearing, **_bbox(300, 63270, 3000), **_mesh(3000, 56.9)},
        {"RUS_Thickness": 200},
    )
    assert _wall["candidates"] == ["wall"] and _wall["status"] == "confirmed", _wall
    # Короткая стена 300x730 при высоте 4800: h/b = 6,6 > 3 — колонна.
    _short = check(
        {"IfcClass": "IfcWall", **_bearing, **_bbox(300, 730, 4800), **_mesh(4800, 1.05)}, {}
    )
    assert _short["candidates"] == ["column"] and _short["status"] == "conflict", _short
    # Фрагмент стены (U-образная стена из трёх элементов) касается явной
    # стены: 300x1800x6350 — стена, а не колонна.
    _fragment = check(
        {"IfcClass": "IfcWall", **_bearing, **_bbox(300, 1800, 6350),
         ADJACENT_WALL: True},
        {},
    )
    assert _fragment["candidates"] == ["wall"] and _fragment["status"] == "confirmed", _fragment
    # Короткий переход стены 250x800x400 (b/a = 3,2) — стена, а не пилон.
    _transition = check(
        {"IfcClass": "IfcWall", **_bearing, **_bbox(250, 800, 400),
         ADJACENT_WALL: True},
        {},
    )
    assert _transition["candidates"] == ["wall"] and _transition["status"] == "confirmed", _transition
    # Колонное сечение b/a <= 2,5 остаётся колонной даже при касании стены.
    _pier = check(
        {"IfcClass": "IfcWall", **_bearing, **_bbox(300, 600, 6350),
         ADJACENT_WALL: True},
        {},
    )
    assert _pier["candidates"] == ["column"] and _pier["status"] == "conflict", _pier
    # Подоконная часть 160x1320 высотой 860 при этаже 4050: высота элемента
    # даёт h/b = 0,65 — это стена, а не колонна.
    _sill = check(
        {"IfcClass": "IfcWall", **_bearing, **_bbox(160, 1320, 860), **_mesh(860, 0.1816)}, {}
    )
    assert _sill["candidates"] == ["wall"] and _sill["status"] == "confirmed", _sill
    # Изогнутая стена: габариты 7253 x 23433 — это габарит дуги, а не сечение
    # (след 4,96 м² = 2,9 % габаритного прямоугольника), b/a = 3,2 не считается.
    _curved = check(
        {"IfcClass": "IfcWall", **_bearing, **_bbox(7252.6, 23432.8, 2110), **_mesh(2110, 10.47)},
        {},
    )
    assert _curved["candidates"] == [] and _curved["status"] == "unverified", _curved
    # Стена-обрезок 200 x 50 мм — не сечение.
    _sliver = check(
        {"IfcClass": "IfcWall", **_bearing, **_bbox(50, 200, 4230), **_mesh(4230, 0.0414)}, {}
    )
    assert _sliver["candidates"] == [] and _sliver["status"] == "unverified", _sliver
    # Без высоты элемента b/a = 1,3 решает без неё, b/a = 6,6 — нет.
    assert check({"IfcClass": "IfcWall", **_bearing, **_bbox(300, 400, None)})["status"] == "conflict"
    assert check({"IfcClass": "IfcWall", **_bearing, **_bbox(200, 1320, None)})["status"] == "unverified"
    # Без габаритов меша элемент не классифицируется, даже если атрибуты заполнены.
    _empty = check(
        {"IfcClass": "IfcColumn", **_bearing}, {"RUS_Width": 500, "RUS_Height": 500}
    )
    assert _empty["candidates"] == [] and _empty["status"] == "unverified", _empty
    # Атрибут несущей роли не заполнен: монолитный железобетон — несущий элемент.
    _concrete = check(
        {"IfcClass": "IfcWall", "Материал": "ADSK_Бетон_Железобетон_В30",
         **_bbox(300, 63270, 3000), **_mesh(3000, 56.9)},
        {},
    )
    assert _concrete["status"] == "confirmed", _concrete
    assert "по материалу" in _concrete["message"], _concrete
    # Короткая ж/б стена без атрибута — расхождение класса IFC с геометрией.
    _concrete_short = check(
        {"IfcClass": "IfcWall",
         "Свойство::ExpCheck_Wall::MGE_Material": "Железобетон монолитный",
         **_bbox(300, 730, 4800), **_mesh(4800, 1.05)},
        {},
    )
    assert _concrete_short["status"] == "conflict", _concrete_short
    # Гипсокартонная перегородка без атрибута — ненесущая, вне критерия.
    _gkl = check(
        {"IfcClass": "IfcWall", "Материал": "ГКЛ", **_bbox(300, 730, 4800),
         **_mesh(4800, 1.05)},
        {},
    )
    assert _gkl["status"] == "not_applicable", _gkl
    print("section.py: ok")
