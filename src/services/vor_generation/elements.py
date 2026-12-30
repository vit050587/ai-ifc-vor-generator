"""Индексация элементов IFC из «сырого» дампа и агрегация объёмов.

Источник данных — ``IFC_исходные_параметры.json`` (сырой дамп всех элементов
IFC, формируется :mod:`src.services.ifc_raw_dump`). Каждый элемент содержит
прямые атрибуты, свойства (``Свойство::…``), количественные характеристики
(``QTO::…``), материал и этаж.

Модуль приводит элементы к нормализованному виду (:class:`Element`),
определяет тип конструкции (в терминах типового ВОР), часть здания
(подземная/надземная) и агрегирует количественные характеристики по группам
элементов — для заполнения столбца «Объем» типового ВОР.
"""

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from src.core.logger import setup_logger
from . import mapping
from ..ifc_quantities import resolve_volume
from ..construction_method import construction_method

logger = setup_logger(__name__)

# «Пустые» значения ячеек сырого дампа.
_EMPTY = ("", "-", "nan", "none", "nat", "null", "не указано")

# Ключи QTO по видам количественных характеристик (значения — в СИ:
# объёмы м3, площади м2, длины мм).
_QUANTITY_KEYS = {
    "volume": (
        "QTO::Qto_WallBaseQuantities::NetVolume",
        "QTO::Qto_SlabBaseQuantities::NetVolume",
        "QTO::Qto_BeamBaseQuantities::NetVolume",
        "QTO::Qto_StairFlightBaseQuantities::NetVolume",
        "QTO::Qto_ColumnBaseQuantities::NetVolume",
    ),
    "gross_volume": (
        "QTO::Qto_WallBaseQuantities::GrossVolume",
        "QTO::Qto_SlabBaseQuantities::GrossVolume",
        "QTO::Qto_BeamBaseQuantities::GrossVolume",
        "QTO::Qto_StairFlightBaseQuantities::GrossVolume",
        "QTO::Qto_ColumnBaseQuantities::GrossVolume",
    ),
    "area": (
        "QTO::Qto_SlabBaseQuantities::NetArea",
        "QTO::Qto_SlabBaseQuantities::GrossArea",
        "QTO::Qto_CoveringBaseQuantities::NetArea",
        "QTO::Qto_CoveringBaseQuantities::GrossArea",
    ),
    "external_area": ("QTO::Qto_WallBaseQuantities::NetSideArea",),
    "mass_t": ("Количество::Масса_т",),
    "gross_area": ("QTO::Qto_SlabBaseQuantities::GrossArea",),
    "side_area": (
        "QTO::Qto_WallBaseQuantities::GrossSideArea",
        "QTO::Qto_WallBaseQuantities::NetSideArea",
    ),
    # Высота стены (мм) — используется для отделения парапетов (низкие стены
    # кровли) от стен кровельных технических помещений.
    "height": (
        "QTO::Qto_WallBaseQuantities::Height",
    ),
    "formwork_area": (
        "QTO::Qto_BeamBaseQuantities::FormworkArea",
        "QTO::Qto_ColumnBaseQuantities::FormworkArea",
        "Свойство::Formwork::Area",
        "QTO_geom::Площадь_опалубки_м2",
    ),
    "projection_area": ("QTO_geom::Горизонтальная_проекция_м2",),
    "gross_projection_area": ("QTO_geom::Горизонтальная_проекция_без_отверстий_м2",),
    "underside_area": ("QTO_geom::Площадь_низа_м2",),
    "edge_area": ("QTO_geom::Площадь_торцов_м2",),
    "surface_area": (
        "QTO::Qto_BeamBaseQuantities::NetSurfaceArea",
        "QTO::Qto_BeamBaseQuantities::GrossSurfaceArea",
        "QTO::Qto_BeamBaseQuantities::OuterSurfaceArea",
        "QTO::Qto_ColumnBaseQuantities::OuterSurfaceArea",
        "QTO::Qto_ColumnBaseQuantities::NetSurfaceArea",
        "QTO::Qto_ColumnBaseQuantities::GrossSurfaceArea",
    ),
    "length": (
        "QTO::Qto_BeamBaseQuantities::Length",
        "QTO::Qto_WallBaseQuantities::Length",
        "QTO::Qto_StairFlightBaseQuantities::Length",
    ),
    # Периметр контура плиты (мм) — для расчёта опалубки фундаментных плит
    # (площадь только с торцов: периметр × толщина). Если QTO-периметра нет,
    # используется bbox-оценка, добавляемая в сырой дамп менеджером задачи
    # формирования ВОР (колонка ``QTO_bbox::Периметр_мм``).
    "perimeter": (
        "QTO::Qto_SlabBaseQuantities::Perimeter",
        "QTO_geom::Внешний_периметр_мм",
        "QTO_bbox::Периметр_мм",
    ),
}

# Геометрические параметры по видам (для группировки по «…толщиной/сечением»).
_GEOMETRY_KEYS = {
    "thickness": (
        "QTO::Qto_WallBaseQuantities::Width",
        "QTO::Qto_SlabBaseQuantities::Depth",
        # bbox-оценка толщины (добавляется в сырой дамп для плит с неполным QTO).
        "QTO_bbox::Толщина_мм",
    ),
}

_SECTION_NAME_RE = re.compile(r"(\d+)\s*[xх×*]\s*(\d+)")
# Толщина в наименовании группы элементов («ADSK_Бетон В30_200 мм», «…1400мм»).
_GROUP_THICKNESS_RE = re.compile(r"(?<!\d)(\d{2,4})\s*мм")

# Типы конструкций, для которых толщина берётся из наименования группы
# элементов, если количественные характеристики её не содержат.
_THICKNESS_KINDS = ("wall", "slab", "foundation_slab", "crane_foundation", "parapet")

# Максимальная высота стены (мм), считающейся парапетом: стены на кровле ниже
# этого значения относятся к парапетам, более высокие — к стенам кровельных
# технических помещений.
_PARAPET_MAX_HEIGHT = 2000.0

# Номер родительской лестницы в наименовании марша
# («Монолитная лестница:Лестница:1659390 Run 1»).
_STAIR_ID_RE = re.compile(r":(\d+)(?:\s|$)")


def _num(value) -> Optional[float]:
    """Приводит значение QTO к float (или None для пустых)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", ".")
    if not s or s.lower() in _EMPTY:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def _text(value) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    return "" if s.lower() in _EMPTY else s


def _first_key(row: dict, suffix: str) -> str:
    """Возвращает первое непустое значение свойства с заданным суффиксом."""
    for key in row:
        if str(key).endswith(suffix):
            value = _text(row.get(key))
            if value:
                return value
    return ""


@dataclass
class Element:
    """Нормализованный элемент IFC."""

    ifc_class: str
    kind: Optional[str]
    part: str                      # underground|above|unknown
    storey_type: str
    storey: str
    mssk_code: str
    mge_name: str
    material: str
    material_code: str
    concrete_grade: str
    quantities: Dict[str, float] = field(default_factory=dict)
    geometry: Dict[str, float] = field(default_factory=dict)
    name: str = ""
    group_name: str = ""           # наименование группы элементов (ObjectType)
    concrete_spec: str = ""        # марка бетона с показателями («В30, W8, F150»)
    component: str = ""            # подтип лестницы: flight (марш)|landing (площадка)
    quantity_sources: Dict[str, str] = field(default_factory=dict)
    guid: str = ""
    construction_method: str = 'unknown'
    landing_role: str = 'unknown'
    model_section: str = ''
    model_section_values: tuple = ()
    classification_check: dict = field(default_factory=dict)
    top_elevation: Optional[float] = None
    concrete_note: str = ""
    source_model: str = ""
    external_wall: bool = False
    storey_elevation: Optional[float] = None

    def quantity(self, name: str) -> float:
        return float(self.quantities.get(name) or 0.0)


def foundation_pit(element):
    """Identify pit geometry for inclusion in foundation concrete without formwork."""
    return element.kind == 'foundation_slab' and bool(re.search(
        'приям', ' '.join((element.name, element.group_name, element.mge_name)), re.I))


def _concrete_spec(grade: str, water: str, freeze: str) -> str:
    """Собирает подпись марки бетона: «В30, W8, F150»."""
    parts = []
    if grade:
        parts.append("В" + grade.lstrip("ВBвb"))
    if water:
        parts.append("W" + water.lstrip("Ww"))
    if freeze:
        parts.append("F" + freeze.lstrip("Ff"))
    return ", ".join(parts)


def _material_spec(row, group, mge):
    """Не дополняем одну марку показателями другой марки."""
    def parse(text):
        text = _text(text).replace('_', ' ')
        match = re.search(r'(?<!\w)[ВB]\s*\d', text)
        return mapping.parse_concrete_spec(text[match.start():]) if match else None

    material = parse(row.get('Материал'))
    typed = parse(group)
    specs = {name: value for name, value in (
        ('материал', material), ('MGE', mge), ('тип', typed)) if value}
    if not specs:
        return '', ''
    selected = next(iter(specs.values()))
    def fields(spec):
        return {v[0]: v for v in spec.split(', ')}
    conflicts = False
    for value in specs.values():
        current, other = fields(selected), fields(value)
        if any(current[k] != other[k] for k in current.keys() & other.keys()):
            conflicts = True
        elif current.items() < other.items():
            selected = value
    note = ''
    if conflicts:
        note = 'Проверить расхождение свойств IFC (' + ', '.join(
            f'{key} — {value}' for key, value in specs.items()) + f'). Принято {selected}'
    return selected, note


def _wall_widths(elements, raw_path, ifc_path):
    """Восстанавливаем толщину только у стен с однозначным местным сечением."""
    missing = [e for e in elements if e.kind == 'wall' and e.guid and not e.geometry.get('thickness')]
    if not missing:
        return
    from ..stair_formwork import find_ifc
    source = find_ifc(raw_path, ifc_path)
    if not source:
        return
    import ifcopenshell.geom
    try:
        model = ifcopenshell.open(str(source))
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning('Недоступна локальная геометрия стен: %s', exc)
        return
    settings = ifcopenshell.geom.settings()
    settings.set('use-world-coords', False)
    for element in missing:
        try:
            shape = ifcopenshell.geom.create_shape(settings, model.by_guid(element.guid))
            vertices = shape.geometry.verts
            x, y = vertices[::3], vertices[1::3]
            low, high = min(y), max(y)
            width = (high - low) * 1000
            nominal = _group_thickness(element.group_name)
            if (30 <= width <= 3000 and max(x) - min(x) > width / 1000
                    and (not nominal or abs(nominal - width) <= 1)
                    and (nominal or all(min(abs(v - low), abs(v - high)) <= 0.001 for v in y))):
                element.geometry['thickness'] = round(width, 3)
                element.quantity_sources['thickness'] = 'Локальное сечение стены IFC'
        except (ValueError, RuntimeError, AttributeError, TypeError):
            continue


def _group_thickness(group_name: str) -> Optional[int]:
    """Толщина конструкции (мм) из наименования группы элементов."""
    m = _GROUP_THICKNESS_RE.search(group_name or "") or re.search(r"_(\d{2,4})$", group_name or "")
    if not m:
        return None
    value = int(m.group(1))
    return value if 30 <= value <= 3000 else None


def _element_kind(ifc_class: str, mge_name: str, name: str = "",
                  group_name: str = "", storey_type: str = "",
                  height: Optional[float] = None) -> Optional[str]:
    """Определяет тип конструкции элемента (в терминах типового ВОР).

    Дополнительно к IFC-классу учитываются наименование элемента, тип этажа и
    высота:

    * стены с признаком «парапет» в наименовании, а также **низкие** стены
      кровли (``storey_type == 'Кровля'`` и высота ≤ 2 м) относятся к парапетам
      (``parapet``) — так объёмы парапетов попадают в свой подраздел, а стены
      кровельных технических помещений остаются в подразделе стен;
    * **сборные** лестничные марши (признак «сборн» в наименовании) относятся
      к сборным конструкциям (``precast``), а не к монолитным лестницам.
    """
    n = (mge_name or "").lower()
    name_low = f"{(name or '').lower()} {(group_name or '').lower()}"
    text = f"{n} {name_low}"
    if ifc_class in ('IfcSlab', 'IfcCovering') and re.search('термовкладыш|пенополист[ие]рол', text):
        return 'thermoliner' if 'термовкладыш' in text else 'insulation'
    if ifc_class == 'IfcBuildingElementProxy' and 'сборн' in text and 'марш' in text:
        return 'precast'
    if ifc_class in ('IfcSlab', 'IfcFooting', 'IfcCovering') and mapping.preparation(text):
        return 'preparation'
    if ifc_class in ('IfcSlab', 'IfcFooting', 'IfcWall', 'IfcWallStandardCase') and 'приям' in text:
        return 'foundation_slab'
    if mapping.detect_kind(text) == "crane_foundation":
        return "crane_foundation"
    if ifc_class in ("IfcWall", "IfcWallStandardCase"):
        if re.search(r'(?<![а-я])пилон(?:[аы]?)(?![а-я])', f'{n} {name.lower()}'):
            return "column"
        if "парапет" in text:
            return "parapet"
        if (storey_type == "Кровля" and height and 0 < height <= _PARAPET_MAX_HEIGHT
                and not re.search('шахт|выход|лестнич|машинн|венткам|надстройк', text)):
            return "parapet"
        return "wall"
    if ifc_class in ("IfcStair", "IfcStairFlight"):
        return "precast" if "сборн" in text else "stair"
    if ifc_class == "IfcBeam":
        return "beam"
    if ifc_class == "IfcColumn":
        return "column"
    if ifc_class == "IfcPile":
        return "pile"
    if ifc_class == "IfcRamp":
        return "foundation_slab"
    if ifc_class == "IfcFooting":
        return "equipment_foundation" if "оборудован" in name_low else "foundation_slab"
    if ifc_class == "IfcSlab":
        if "фундамент" in name_low or "рамп" in name_low or "фундаментная плита" in n:
            return "foundation_slab"
        # Лестничная площадка в модели — это плита (``IfcSlab``) с типом
        # «Монолитная площадка» и наименованием родительской лестницы
        # («Монолитная лестница:Лестница:<номер> Landing N»); относится к
        # подразделу лестниц, а не к плитам перекрытий.
        if (re.search(r'лестничн\w*\s+площад|\blanding\b', text)
                or 'площадк' in name_low and 'лестниц' in name_low):
            return "precast" if "сборн" in text else "stair"
        return "slab"
    if ifc_class == "IfcCovering":
        if "термовкладыш" in name_low:
            return "thermoliner"
        return "insulation"
    if ifc_class in ('IfcBuildingElementProxy', 'IfcBuildingElementPart', 'IfcMember', 'IfcPlate'):
        return mapping.detect_kind(text)
    return None


def _element_component(ifc_class: str, name: str, group_name: str) -> str:
    """Подтип лестничного элемента: ``flight`` (марш) или ``landing`` (площадка).

    Определяется по наименованию элемента/группы («Марш сборный …»,
    «Лестничная площадка …»); для полётов лестницы (``IfcStairFlight``) без
    явного указания подтипа по умолчанию принимается марш. Для прочих
    элементов возвращается пустая строка.
    """
    text = f"{(name or '').lower()} {(group_name or '').lower()}"
    if ifc_class == "IfcStairFlight":
        return "flight"
    return mapping.stair_component(text) or ''


def _storey_part(storey: str, elevation) -> tuple:
    """Определяет тип этажа и часть здания (подземная/надземная)."""
    from src.services.zero_step import classify_storey_type

    elevation = elevation if str(elevation).strip() not in ("", "nan", "None") else "-"
    storey_type = classify_storey_type(storey, elevation)
    if re.search(r'(?:^|[\W_])(?:крыш[аи]|кровл[яие]|roof)(?:$|[\W_])', storey, re.I):
        storey_type = 'Кровля'
    part = "underground" if storey_type in ("Подземный", "Цокольный") else "above"
    return storey_type, part


def _stair_id(name: str) -> str:
    """Номер родительской лестницы из наименования марша (``…:1659390 Run 1``)."""
    m = _STAIR_ID_RE.search(name or "")
    return m.group(1) if m else ""


def _stair_parent_storeys(raw: List[dict]) -> Dict[str, Tuple[str, str]]:
    """Этажи родительских лестниц: ``{номер лестницы: (этаж, отметка)}``.

    Нужен для маршей (``IfcStairFlight``), у которых в сыром дампе не заполнен
    этаж: номер родительской лестницы указан в наименовании марша
    (``Монолитная лестница:Лестница:1659390 Run 1``).
    """
    result: Dict[str, Tuple[str, str]] = {}
    for row in raw:
        if not isinstance(row, dict) or _text(row.get("IfcClass")) != "IfcStair":
            continue
        storey = _text(row.get("Этаж"))
        elevation = _text(row.get("Отметка_этажа"))
        keys = [_stair_id(_text(row.get("Name"))), _text(row.get("Tag"))]
        for key in keys:
            if key:
                result[key] = (storey, elevation)
    return result


def crane_specifications(rows):
    active, removed = [], []
    for row in rows:
        name = str(row.get('name') or '')
        context = ' '.join(str(row.get(key) or '') for key in ('section', 'block', 'name'))
        if mapping.detect_kind(context) != 'crane_foundation' or not re.search(r'плит|фундамент', name, re.I):
            continue
        thicknesses = mapping.thickness_values(name)
        pairs = re.findall(r'(\d+(?:[.,]\d+)?)\s*[*xх×]\s*(\d+(?:[.,]\d+)?)', name)
        footprints = []
        for a, b in pairs:
            a, b = float(a.replace(',', '.')), float(b.replace(',', '.'))
            if max(a, b) > 100:
                a, b = a / 1000, b / 1000
            footprints.append((a * b, 2 * (a + b)))
        if not thicknesses or not footprints:
            continue
        current, previous = row.get('volume_now'), row.get('volume_was')
        if current is not None and current > 0:
            active.append((thicknesses, footprints))
        elif current == 0 and previous is not None and previous > 0:
            removed.append((thicknesses, footprints))

    return active, removed


def matches_crane(specifications, depth, area, perimeter):
    # IFC depth in mm, area in m² and perimeter in m.
    return any(any(abs(depth - t) < 1 for t in thicknesses)
               and any(abs(area - a) < .02 and abs(perimeter - p) < .02 for a, p in footprints)
               for thicknesses, footprints in specifications)


def wall_insert(element):
    return element.kind == 'thermoliner' and bool(re.search(
        r'(?<![а-я])стен(?:а|ы|е|овой|овая|овые)?(?![а-я])|(?<![a-z])wall(?![a-z])',
        getattr(element, 'name', '') or '', re.I))


class ElementIndex:
    """Индекс элементов IFC: выборка и агрегация по группам."""

    def __init__(self, elements: List[Element]):
        self.elements = elements
        self._names_cache: Dict[bool, Dict[Tuple[str, str, str], str]] = {}

    # -----------------------------------------------------------------
    @classmethod
    def from_raw_dump(cls, path: str, *, ifc_path=None) -> "ElementIndex":
        """Строит индекс из файла сырого дампа IFC."""
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Не найден сырой дамп IFC: {path}")
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, list):
            raise ValueError("Некорректный формат сырого дампа IFC")

        elements: List[Element] = []
        from .stair_grouping import landing_role
        from ..structural_classification import assess as assess_classification
        levels_by_building = {}
        for raw_row in raw:
            elevation = raw_row.get('Отметка_этажа_м')
            if isinstance(elevation, (float, int)):
                levels_by_building.setdefault(raw_row.get('Здание_IFC_ID', ''), set()).add(elevation)
        stair_parents = _stair_parent_storeys(raw)
        # Legacy dumps without IFC relations can still identify a flight by its exact parent name.
        flight_parents = {re.sub(r'\s+Run\s+\d+$', '', _text(r.get('Name')), flags=re.I)
                          for r in raw if not ifc_path and not r.get('GlobalId') and r.get('IfcClass') == 'IfcStairFlight'
                          and re.search(r':\d+\s+Run\s+\d+$', _text(r.get('Name')), re.I)}
        for row in raw:
            if not isinstance(row, dict):
                continue
            ifc_class = _text(row.get("IfcClass"))
            mge_name = _first_key(row, "MGE_Name")
            name = _text(row.get("Name"))
            if ifc_class == 'IfcStair' and not row.get('GlobalId') and name in flight_parents:
                continue
            group_name = _text(row.get("ObjectType")) or re.sub(r":\d+$", "", name)
            storey = _text(row.get("Этаж"))
            elevation = _text(row.get("Отметка_этажа"))
            # У маршей-«полётов» (IfcStairFlight) и лестничных площадок
            # (IfcSlab «…Landing N») этаж в дампе может быть не заполнен —
            # берём его у родительской лестницы (IfcStair), на которую
            # ссылается номер в наименовании элемента.
            if not storey and (ifc_class == "IfcStairFlight"
                               or (ifc_class == "IfcSlab"
                                   and "landing" in name.lower())):
                parent = stair_parents.get(_stair_id(name))
                if parent:
                    storey, elevation = parent
            storey_type, part = _storey_part(storey, elevation)
            bottom, top = _num(row.get('Отметка_низа_м')), _num(row.get('Отметка_верха_м'))
            height = _num(row.get("QTO::Qto_WallBaseQuantities::Height"))
            if not height and bottom is not None and top is not None:
                height = (top - bottom) * 1000
            kind = _element_kind(
                ifc_class, mge_name, name=name, group_name=group_name,
                storey_type=storey_type,
                height=height,
            )
            if ifc_class == 'IfcBuildingElementProxy' and row.get('Признак марша IFC'):
                mge_name = row['Признак марша IFC']
                kind = 'precast' if 'Сборный' in mge_name else 'unresolved_stair'
            if kind == 'insulation' and 'термовкладыш' in _text(row.get('Материал')).lower():
                kind = 'thermoliner'
            if kind is None:
                continue
            classification_check = None if kind == 'parapet' else assess_classification(row, kind)
            if kind != 'preparation' and classification_check and classification_check['basis'] in ('geometry', 'mssk'):
                kind = classification_check['effective_kind']
            from ..structural_classification import quantity_row
            measured_row = quantity_row(row, classification_check)
            method = construction_method(row)
            if method == 'precast' and not kind.startswith('precast'):
                kind = {'stair': 'precast', 'wall': 'precast_panel',
                        'parapet': 'precast_parapet'}.get(kind, 'precast_' + kind)
            elif method == 'monolithic' and kind == 'precast':
                kind = 'stair'
            elif method == 'conflicting':
                kind = 'unresolved_' + kind

            quantities: Dict[str, float] = {}
            quantity_sources = {}
            for qname, keys in _QUANTITY_KEYS.items():
                if qname == 'volume':
                    resolved = resolve_volume(row)
                    if resolved.value is not None:
                        quantities[qname] = resolved.value
                    quantity_sources[qname] = resolved.source
                    quantity_sources['volume_status'] = resolved.status
                    continue
                for key in keys:
                    value = _num(row.get(key))
                    if value is not None and (qname != 'perimeter' or value > 0):
                        quantities[qname] = value
                        quantity_sources[qname] = key
                        break

            if kind in ('wall', 'parapet'):
                from ..wall_formwork import wall_projection
                projection, source = wall_projection(measured_row)
                if projection is not None:
                    quantities['wall_projection_area'] = projection
                    quantity_sources['wall_projection_area'] = source

            if kind in ('column', 'beam', 'foundation_slab', 'crane_foundation'):
                from ..contact_formwork import contact_area
                contact, source = contact_area(measured_row, kind=kind)
                if contact is not None:
                    quantities['contact_formwork_area'] = contact
                    quantity_sources['contact_formwork_area'] = source

            if kind in ('slab', 'stair'):
                from ..stair_formwork import floor_projection, flight_projection
                fallback, source = (flight_projection(row) if kind == 'stair' else floor_projection(row))
                if fallback is not None:
                    quantities['projection_fallback'] = fallback
                    quantity_sources['projection_fallback'] = source

            geometry: Dict[str, float] = {}
            for gname, keys in _GEOMETRY_KEYS.items():
                for key in keys:
                    value = _num(row.get(key))
                    if value is not None and value > 0:
                        geometry[gname] = value
                        break
            if classification_check and classification_check.get('a_mm') and classification_check.get('b_mm'):
                if kind == 'column':
                    geometry['section_w'] = classification_check['a_mm']
                    geometry['section_h'] = classification_check['b_mm']
                elif kind == 'wall':
                    geometry['thickness'] = classification_check['a_mm']
            if kind == "column" or kind == "beam":
                prefix = 'Column' if kind == 'column' else 'Beam'
                width = _num(row.get(f'QTO::Qto_{prefix}BaseQuantities::Width'))
                depth = _num(row.get(f'QTO::Qto_{prefix}BaseQuantities::Depth'))
                if width and depth:
                    geometry.setdefault('section_w', min(width, depth))
                    geometry.setdefault('section_h', max(width, depth))
                section = _first_key(row, "MGE_Section")
                area = _num(row.get("QTO::Qto_BeamBaseQuantities::CrossSectionArea"))
                if section:
                    geometry["section_label"] = section
                elif area:
                    geometry["section_area"] = area
                m = _SECTION_NAME_RE.search(_text(row.get("Name")))
                if m:
                    geometry.setdefault("section_w", float(m.group(1)))
                    geometry.setdefault("section_h", float(m.group(2)))
            if kind == "slab" or kind == "foundation_slab":
                area = _num(row.get("QTO::Qto_SlabBaseQuantities::NetArea"))
                if area:
                    geometry["area"] = area

            group_name = _text(row.get("ObjectType")) or re.sub(r":\d+$", "", _text(row.get("Name")))
            if "thickness" not in geometry and kind in _THICKNESS_KINDS:
                from .thickness import parse
                candidates = [parse(row.get(key),bare=True) for key in ("ObjectType","Name")]
                thickness = next((spec["values"][0] for spec in candidates if spec and spec["mode"]=="exact"),None)
                if thickness:
                    geometry["thickness"] = float(thickness)

            if kind == 'stair' and bottom is not None and top is not None and bottom < top:
                if top <= 0:
                    part = 'underground'
                elif bottom >= 0:
                    part = 'above'
            grade = _text(row.get("Свойство::ExpCheck_MaterialConcrete::MGE_ConcreteGrade"))
            spec = _concrete_spec(grade,
                _text(row.get("Свойство::ExpCheck_MaterialConcrete::MGE_WaterResist")),
                _text(row.get("Свойство::ExpCheck_MaterialConcrete::MGE_FreezeDurability")))
            note = ''
            if kind in ('wall', 'column', 'beam', 'stair', 'slab', 'foundation_slab', 'equipment_foundation'):
                spec, note = _material_spec(row, group_name, spec)
                selected = mapping.parse_concrete_grade(spec)
                if selected and selected != mapping.parse_concrete_grade('B' + grade.lstrip('BВ')):
                    grade = selected
            from .section_reports import model_section_properties
            section_values = model_section_properties(row)
            elements.append(Element(
                guid=_text(row.get("GlobalId")),
                external_wall=kind == 'wall' and (
                    str(row.get("Свойство::Pset_WallCommon::IsExternal")).lower() in ('true','да','1')
                    or bool(re.search(r'наружн\w* стен|стена наружн', name, re.I))),
                source_model=_text(row.get("Исходный IFC")),
                top_elevation=_num(row.get('Отметка_верха_м')),
                storey_elevation=_num(row.get('Отметка_этажа_м')),
                ifc_class=ifc_class,
                kind=kind,
                part='underground' if kind in ('pile', 'precast_pile', 'foundation_slab') else part,
                storey_type=storey_type,
                storey=storey,
                mssk_code=_first_key(row, "MGE_ElementCode"),
                mge_name=mge_name,
                material=_text(row.get("Материал")),
                material_code=_first_key(row, "MGE_MaterialCode"),
                concrete_grade=grade,
                quantities=quantities,
                quantity_sources=quantity_sources,
                construction_method=method,
                landing_role=landing_role(row, levels_by_building.get(row.get('Здание_IFC_ID', ''), set()))
                if kind in ('stair', 'precast') else 'unknown',
                model_section=section_values[0] if section_values else '',
                model_section_values=section_values,
                classification_check=classification_check or {},
                geometry=geometry,
                name=name,
                group_name=group_name,
                concrete_spec=spec,
                concrete_note=note,
                component=_element_component(ifc_class, name + ' ' + mge_name, group_name)
                if kind in ("stair", "precast") else "",
            ))

        logger.info("Индекс элементов IFC построен: элементов %d", len(elements))
        _wall_widths(elements, path, ifc_path)
        index = cls(elements)
        from .section_reports import hydrate_model_groups
        hydrate_model_groups(index, path, ifc_path)
        from .stair_assemblies import hydrate_index as hydrate_assemblies
        hydrate_assemblies(index, path, ifc_path)
        from ..stair_formwork import hydrate_index
        hydrate_index(index, path, ifc_path)
        return index

    # -----------------------------------------------------------------
    @staticmethod
    def group_label(element: Element) -> str:
        """Наименование группы элементов модели (``ObjectType``)."""
        return element.group_name or element.mge_name or ""

    def group_names_by_geometry(self, ignore_part: bool = False) -> Dict[Tuple[str, str, str], str]:
        """Карта «(тип конструкции, часть здания, геометрия) → группа элементов».

        Используется для подстановки наименований групп элементов модели в
        заголовки геометрических блоков ВОР (``builder``, ``customer_vor``).
        При ``ignore_part=True`` часть здания в ключе пустая (``""``) — для
        случаев, когда часть здания блока ВОР не определена.
        """
        if ignore_part in self._names_cache:
            return self._names_cache[ignore_part]
        result: Dict[Tuple[str, str, str], str] = {}
        for element in self.elements:
            name = self.group_label(element)
            if not name:
                continue
            for param in ("thickness", "section"):
                label = self.geometry_label(element, param)
                if label:
                    kind = 'pit' if foundation_pit(element) else element.kind or ''
                    key = (kind, "" if ignore_part else element.part, label)
                    result.setdefault(key, name)
        self._names_cache[ignore_part] = result
        return result

    def geometry_group_name(self, kind: Optional[str], part: Optional[str],
                            label: Optional[str]) -> Optional[str]:
        """Наименование группы элементов модели по типу, части здания и геометрии."""
        if not label:
            return None
        name = self.group_names_by_geometry().get((kind or "", part, label))
        if name:
            return name
        return self.group_names_by_geometry(ignore_part=True).get((kind or "", "", label))

    # -----------------------------------------------------------------
    def apply_vor_foundation_changes(self, rows):
        """Remove superseded crane plates by thickness AND footprint, not thickness alone."""
        from .customer_vor import collect_rows
        from .section_reports import model_section, source_section
        from .stair_report import floor_number
        basement = [r for r in collect_rows(rows) if r.kind == 'slab' and r.part == 'underground'
                    and r.unit_family == 'm3' and r.volume]
        covers = {(source_section(r), r.thickness) for r in basement
                  if r.thickness and source_section(r) and re.search(r'перекрыти\w*\s+(?:подвала|над подвалом)', r.name, re.I)}
        ground = set()
        for row in rows:
            name = str(row.get('name') or '')
            context = ' '.join(str(row.get(key) or '') for key in ('section', 'block', 'name'))
            if ('по грунту' in (context + ' ' + str(row.get('construction') or '')).lower()
                    and 'плит' in name.lower() and 'бетон' in name.lower() and not mapping.preparation(name) and 'м3' in str(row.get('unit')).lower().replace('³', '3')
                    and (row.get('volume_now') or 0) > 0):
                ground.update(mapping.thickness_values(name))
        active, removed = crane_specifications(rows)

        def matches(element, specifications):
            return matches_crane(specifications, element.geometry.get('thickness') or 0,
                                 element.quantity('area'), element.quantity('perimeter') / 1000)

        def ground_depth(element):
            depth = element.geometry.get('thickness')
            if depth in ground:
                return True
            # A sloped slab's reported depth can be its span. Check nominal depth against volume/area.
            area = element.quantity('area')
            nominal = _group_thickness(element.group_name)
            return bool(area and nominal in ground and abs(element.quantity('volume') * 1000 / area - nominal) < nominal * .05)

        kept = []
        for element in self.elements:
            if (element.kind == 'slab' and element.part == 'above' and element.top_elevation is not None
                    and element.top_elevation < 0 and ground and ground_depth(element)):
                element.kind, element.part = 'ground_slab', 'underground'
                # Геометрия обычного перекрытия включает низ. Для плиты по грунту остаются торцы.
                if element.quantity_sources.get('formwork_area') == 'QTO_geom::Площадь_опалубки_м2':
                    element.quantities.pop('formwork_area', None)
                    element.quantity_sources.pop('formwork_area')
                if element.geometry.get('thickness') not in ground:
                    element.geometry['thickness'] = _group_thickness(element.group_name)
            elif (element.kind == 'slab' and element.part == 'above' and element.top_elevation is not None
                  and element.top_elevation <= 0 and re.search(r'перекрыти\w*\s*(?:на отм\.?\s*)?[±+]?0[.,]00+(?!\d)',
                                                               getattr(element, 'name', ''), re.I)
                  and basement):
                element.part = 'underground'
            # The basement roof can be hosted on the first storey at its local datum.
            elif (covers and element.kind == 'slab' and element.part == 'above'
                  and floor_number(element.storey) == 1 and element.top_elevation is not None
                  and element.storey_elevation is not None
                  and abs(element.top_elevation - element.storey_elevation) < .001
                  and (model_section(element), element.geometry.get('thickness')) in covers):
                element.part = 'underground'
            if element.kind in ('foundation_slab', 'crane_foundation') and not foundation_pit(element):
                if matches(element, active):
                    element.kind = 'crane_foundation'
                elif matches(element, removed):
                    continue
            kept.append(element)
        self.elements = kept
        self._names_cache.clear()

    def select(self, kind: Optional[str], part: Optional[str] = None) -> List[Element]:
        """Выбирает элементы по типу конструкции и части здания."""
        result = []
        for el in self.elements:
            if kind and el.kind != kind:
                continue
            if part in ("underground", "above") and el.part != part:
                continue
            result.append(el)
        return result

    # -----------------------------------------------------------------
    def geometry_value(self, element: Element, param: Optional[str]):
        """Возвращает числовое значение геометрического параметра элемента."""
        if not param:
            return None
        if param == "thickness":
            return element.geometry.get("thickness")
        if param == "section":
            return element.geometry.get("section_w") or element.geometry.get("section_area")
        if param == "area":
            return element.geometry.get("area")
        return None

    def geometry_label(self, element: Element, param: Optional[str]) -> Optional[str]:
        """Возвращает подпись геометрической группы элемента (для заголовка)."""
        if not param:
            return None
        if param == "thickness":
            value = element.geometry.get("thickness")
            if value:
                return f"{int(round(value))}"
            return None
        if param == "section":
            w = element.geometry.get("section_w")
            h = element.geometry.get("section_h")
            if w and h:
                a, b = sorted((w, h))
                return f"{a:g}х{b:g}; периметр {2 * (a + b):g} мм"
            return element.geometry.get("section_label")
        if param == "area":
            value = element.geometry.get("area")
            if value:
                return f"{round(value, 2)}"
            return None
        return None


def aggregate(elements: List[Element]) -> Dict[str, object]:
    """Агрегирует количественные характеристики группы элементов."""
    total = {
        "count": len(elements),
        "volume": 0.0,
        "gross_volume": 0.0,
        "area": 0.0,
        "side_area": 0.0,
        "surface_area": 0.0,
        "length": 0.0,
    }
    grades: Counter = Counter()
    for el in elements:
        total["volume"] += el.quantity("volume")
        total["gross_volume"] += el.quantity("gross_volume")
        total["area"] += el.quantity("area")
        total["side_area"] += el.quantity("side_area")
        total["surface_area"] += el.quantity("surface_area")
        # Длины в сыром дампе — в мм, переводим в метры.
        total["length"] += el.quantity("length") / 1000.0
        if el.concrete_grade:
            grades[el.concrete_grade] += el.quantity("volume")
    total["grades"] = grades
    return total
