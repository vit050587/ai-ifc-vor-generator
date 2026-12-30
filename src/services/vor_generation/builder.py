"""Сборка ВОР по типовому шаблону.

Алгоритм:

1. Разбираем типовой шаблон (:mod:`template`) — получаем строки с контекстом
   (часть здания, раздел, подраздел, тип конструкции, геометрия).
2. Строим индекс элементов IFC из сырого дампа (:mod:`elements`).
3. Извлекаем данные из документов (:mod:`documents`): из ВОР застройщика —
   арматуру и прочие ресурсы, из ПОС/ПЗ/ПД — дополнительные сведения.
4. Заполняем строки:

   * **целочисленные** строки-работы — объёмом из модели IFC
     (опалубка → площадь, бетонирование → объём и т. д.); объём арматуры
     («Устройство арматурных стержней»/«каркасов») — **только из ВОР
     застройщика**;
   * **дробные** строки-ресурсы — объёмом соответствующего ресурса:
     марка бетона — из модели IFC, арматура (диаметр/класс) — из ВОР
     застройщика, прочие материалы — из документов (ВОР/ПОС/ПЗ/ПД);

   Приоритет источников объёма: модель IFC → документы.
5. Группируем элементы по геометрии, если в начале подраздела стоит заголовок
   «Плита толщиной … мм» / «Стены толщиной … мм» / «Колонны сечением ахb мм»
   и т. п.: для каждого значения формируется свой блок строк.
6. Рендерим заполненный файл в копию шаблона (:func:`template.render_template`).

Строки, для которых данных нет, остаются с прочерком (пустой столбец «Объем»).
"""

import os
import re
from typing import Callable, Dict, List, Optional, Tuple

from src.core.logger import setup_logger
from . import documents, mapping, template
from .documents import Documents
from .source_blocks import AUXILIARY
from .elements import Element, ElementIndex, aggregate, wall_insert
from .quantity import Quantity

logger = setup_logger(__name__)

Progress = Optional[Callable[[str], None]]

_DASH = "—"

# Источник, объёмы которого не переносятся в типовой ВОР: из ВОР застройщика
# берётся только арматура (§4.3), остальные работы/ресурсы ВОР не подставляются.
_VOR_SOURCE = "ВОР"

# Виды заголовков, после которых начинается новый блок/раздел.
_HEADER_KINDS = ("part", "section", "subsection", "block")


def _say(progress: Progress, message: str) -> None:
    if progress is not None:
        try:
            progress(message)
        except Exception:  # pragma: no cover
            pass


# =====================================================================
#  Форматирование заголовков геометрических блоков
# =====================================================================

def _block_text(row: template.TemplateRow) -> str:
    """Текст блочного/геометрического заголовка шаблона.

    У строк-заголовков шаблона текст записан в колонке A (``number``), а не в
    колонке B (``name``), поэтому для заголовков используется ``number``.
    """
    return row.number or row.name


def _format_header(text: str, param: Optional[str], label: Optional[str]) -> str:
    """Подставляет фактическое значение геометрии в заголовок блока.

    Если данных для группировки нет (``label`` пуст), заполнитель заменяется
    прочерком — структура шаблона сохраняется, а отсутствие данных видно.
    """
    if param == 'area':
        return 'Плиты перекрытия площадью до 10 м2, свыше 10 до 20 м2 и более 20 м2 (вместе)'
    label = label or _DASH
    if param == "section":
        # «Колонны сечением ахb мм» → «Колонны сечением 400х400 мм»
        replaced = re.sub(r"а\s*х\s*b|a\s*[xх×]\s*b", label, text, flags=re.IGNORECASE)
        return replaced if replaced != text else f"{text} {label}".strip()
    # «…» или «...» — заполнитель значения.
    if "…" in text:
        return text.replace("…", label)
    if "..." in text:
        return text.replace("...", label)
    return f"{text} {label}".strip()


def _geometry_int(label: Optional[str]) -> Optional[int]:
    """Числовое значение геометрической подписи («1400» → 1400)."""
    if not label:
        return None
    m = re.match(r"\d+", label)
    return int(m.group(0)) if m else None


def _dominant_group_name(elements: List[Element]) -> str:
    """Преобладающее наименование группы элементов модели (``ObjectType``)."""
    counts: Dict[str, int] = {}
    for el in elements:
        name = ElementIndex.group_label(el)
        if name:
            counts[name] = counts.get(name, 0) + 1
    if not counts:
        return ""
    return max(counts.items(), key=lambda item: item[1])[0]


def _group_header(elements: List[Element], param: Optional[str], label: Optional[str],
                  fallback_text: str) -> str:
    """Заголовок геометрического блока ВОР.

    Для групп, выделенных по геометрии, вместо текста шаблона («Плита толщиной
    … мм») подставляется наименование группы элементов модели
    (``Фундаментная плита:ADSK_Бетон В30_1000 мм``); при отсутствии данных —
    текст шаблона с фактическим значением геометрии.
    """
    from .elements import foundation_pit
    if any(foundation_pit(el) for el in elements):
        return 'Фундаментная плита' + (f' · IFC {label}' if label else '')
    if param == 'area':
        return _format_header(fallback_text, param, label)
    name = _dominant_group_name(elements)
    if name:
        if param == 'section' and label:
            return name + f' (сечение: {label})'
        if param == "thickness" and label:
            from .thickness import parse
            named = parse(name,bare=True)
            if not named or named["mode"]!="exact" or abs(named["values"][0]-float(label))>.01:
                return name+f" (толщина по IFC: {label} мм)"
        return name
    return _format_header(fallback_text, param, label)


# =====================================================================
#  Расчёт объёмов
# =====================================================================

def _model_quantity(el, value, expression=None):
    source = ', '.join(filter(None, [el.guid, el.storey,
                                    el.quantity_sources.get('volume')]))
    return Quantity(value, expression or f'{value:g}', (source,), (el.guid,))


def _foundation_formwork_area(elements: List[Element]) -> Optional[float]:
    """Площадь опалубки фундаментной плиты — только торцы (периметр × толщина).

    Фундаментная плита бетонируется на бетонную подготовку, поэтому опалубка
    устраивается только по боковой поверхности (торцам): периметр контура ×
    толщину плиты. Площади нижней и верхней поверхностей в опалубку не входят.
    Периметр берётся из QTO или внешнего контура IFC; bbox остаётся явно
    обозначенной оценкой, если геометрию контура получить не удалось.
    """
    from .elements import foundation_pit
    values = []
    for el in elements:
        if foundation_pit(el):
            continue
        if 'contact_formwork_area' in el.quantities:
            values.append(_model_quantity(el, el.quantity('contact_formwork_area'), el.quantity_sources.get('contact_formwork_area')))
            continue
        if 'formwork_area' in el.quantities:
            values.append(_model_quantity(el, el.quantity('formwork_area'),
                          'Площадь контакта по IFC; примыкания требуют проверки по проекту'))
            continue
        perimeter = el.quantity("perimeter")       # мм
        thickness = el.geometry.get("thickness")   # мм
        if perimeter > 0 and thickness and thickness > 0:
            values.append(_model_quantity(el, perimeter * thickness / 1e6,
                          f'({perimeter:g} / 1000 × {thickness:g} / 1000)'))
    return sum(values) if values else None


def _formwork_area(kind: Optional[str], agg: Dict[str, object],
                   elements: List[Element]) -> Optional[float]:
    """Площадь опалубки по агрегатам группы элементов."""
    if kind in ("foundation_slab", "crane_foundation"):
        # Опалубка фундаментной плиты — только торцы (периметр × толщина).
        return _foundation_formwork_area(elements)
    def measured(el):
        if kind == 'stair' or el.component in ('flight', 'landing') and kind == 'slab':
            # TSN 2001.3-6 §2.8 uses horizontal projection, not skin area.
            key = 'gross_projection_area' if el.component == 'landing' else 'projection_area'
            if key in el.quantities:
                return el.quantity(key)
            if 'projection_fallback' in el.quantities:
                return el.quantity('projection_fallback')
            if 'area' in el.quantities:
                el.quantity_sources['projection_fallback'] = 'Оценка горизонтальной проекции по площади элемента; контур требует проверки'
                return el.quantity('area')
            return None
        if kind in ('wall', 'parapet'):
            if 'wall_projection_area' in el.quantities:
                return el.quantity('wall_projection_area')
            from ..wall_formwork import wall_projection
            proxy = {}
            for source, target in (('side_area', 'RUS_NetSideArea'), ('volume', 'RUS_Volume'),
                                   ('length', 'RUS_Length'), ('height', 'RUS_Height')):
                if source in el.quantities:
                    proxy[target] = el.quantity(source)
            if el.geometry.get('thickness'):
                proxy['RUS_Thickness'] = el.geometry['thickness']
            value, source = wall_projection(proxy)
            if source:
                el.quantity_sources['wall_projection_area'] = source
            return value
        if kind == 'slab':
            for key in ('gross_projection_area', 'gross_area', 'projection_fallback'):
                if key in el.quantities:
                    return el.quantity(key)
            if 'area' in el.quantities:
                el.quantity_sources['projection_fallback'] = 'Оценка горизонтальной проекции по площади элемента; отверстия требуют проверки'
                return el.quantity('area')
            return None
        if kind in ('column', 'beam') and 'contact_formwork_area' in el.quantities:
            return el.quantity('contact_formwork_area')
        if 'formwork_area' in el.quantities and not (kind in ('wall', 'parapet') and el.quantity_sources.get('formwork_area') == 'QTO_geom::Площадь_опалубки_м2'):
            return el.quantity('formwork_area')
        side, area, surface = (el.quantity(key) for key in ('side_area', 'area', 'surface_area'))
        if kind == "beam":
            return el.quantity('formwork_area') if 'formwork_area' in el.quantities else None
        if kind == "column":
            return surface or side if any(key in el.quantities for key in ("side_area", "surface_area")) else None
        return side or surface or area if any(key in el.quantities for key in ("side_area", "surface_area", "area")) else None
    values = [measured(el) for el in elements]
    known = [_model_quantity(el, value,
              (f'{value:g} (горизонтальная проекция, ТСН-2001.3-6 п. 2.8)'
               if el.component in ('flight', 'landing') and kind in ('stair', 'slab') else
               f'{value:g} (одна вертикальная проекция без вычета проёмов; {el.quantity_sources.get("wall_projection_area", "")})' if kind in ('wall', 'parapet') else
               f'{value:g} (горизонтальная проекция без вычета отверстий, ТСН-2001.3-6 п. 2.8)' if kind == 'slab' else
               f'{el.quantity("underside_area"):g} + {el.quantity("edge_area"):g}'
               if 'underside_area' in el.quantities and 'edge_area' in el.quantities else
               f'{value:g} ({", ".join(el.quantity_sources.values())})'))
             for el, value in zip(elements, values) if value is not None and value >= 0]
    return sum(known) if known else None



def _norm_grade(grade: Optional[str]) -> Optional[str]:
    if not grade:
        return None
    return grade.upper().replace("В", "B").replace(" ", "")


def _concrete_volume(elements: List[Element], grade: Optional[str]) -> Optional[float]:
    """Объём бетона группы (при указании марки — только элементов этой марки)."""
    if not elements:
        return None
    if grade:
        target = _norm_grade(grade)
        matched = [el for el in elements if _norm_grade(el.concrete_grade) == target]
        if not matched:
            return None
        return sum(_model_quantity(el, el.quantity('volume')) for el in matched)
    return sum(_model_quantity(el, el.quantity('volume')) for el in elements)


_THERMO_THICKNESS_RE = re.compile(r"(\d{2,3})\s*мм")


def _thermoliner_volume(elements: List[Element]) -> Optional[float]:
    """Объём термовкладышей по IFC, при отсутствии объёма — по площади и толщине."""
    if not elements:
        return None
    total = 0.0
    for el in elements:
        if el.quantities.get("volume") is not None:
            total += el.quantity("volume")
            continue
        area = el.quantity("area")
        if not area:
            continue
        m = _THERMO_THICKNESS_RE.search(el.name or "")
        thickness_m = float(m.group(1)) / 1000.0 if m else 0.2
        total += area * thickness_m
    return total


# =====================================================================
#  Заполнение строк
# =====================================================================

class _Context:
    """Общий контекст заполнения (ссылки на источники, индекс, документы)."""

    def __init__(self, index: ElementIndex, docs: Documents, ifc_name: str):
        self.index = index
        self.docs = docs
        self.ifc_name = ifc_name
        self.vor_name = docs.file_names.get("vor")
        self.ref_ifc = f"Модель IFC: {ifc_name}" if ifc_name else "Модель IFC"
        self.ref_vor = f"ВОР застройщика: {self.vor_name}" if self.vor_name else "ВОР застройщика"

    def ref_doc(self, source: str, file_name: str = "") -> str:
        label = {"ВОР": "ВОР застройщика", "ПОС": "ПОС", "ПЗ": "ПЗ", "ПД": "ПД"}.get(source, source)
        return f"{label}: {file_name}" if file_name else label


def _fill_work(row, elements, agg, ctx, share=1.0, thickness=None, component=""):
    value, reason = _calculate_work(row, elements, agg, ctx, share, thickness, component)
    if reason and row.element_kind in ('foundation_slab', 'crane_foundation'):
        rule = {
            'formwork': 'п. 2.8: площадь опалубливаемой поверхности, м²; условия контакта подтверждаются проектом',
            'concrete': 'п. 2.10: объём бетона по проекту, м³',
            'rebar': 'п. 2.9: масса укладываемых арматурных изделий, т',
        }.get(mapping.classify_work(row.name))
        if rule:
            reason += '. ТСН-2001.3-6, техническая часть, ' + rule + '.'
    return value, reason


def _calculate_work(row: template.TemplateRow, elements: List[Element],
               agg: Dict[str, object], ctx: _Context,
               share: float = 1.0,
               thickness: Optional[int] = None,
               component: str = "") -> Tuple[Optional[float], Optional[str]]:
    """Вычисляет объём и обоснование для строки-работы (целочисленной).

    Приоритет источников: модель IFC → документы (ВОР/ПОС/ПЗ/ПД). Если данных
    нет ни в модели, ни в документах — объём не заполняется (прочерк).
    ``share`` — доля группы в общем объёме конструкций (при разбивке по
    геометрии); применяется к объёмам, распределяемым по разделу (арматура).
    ``thickness`` — толщина конструкции блока (мм) для точного отбора арматуры.
    ``component`` — подтип лестницы (``flight``/``landing``) для разделения
    работ маршей и площадок.
    """
    qk = mapping.classify_work(row.name)
    if qk == 'formwork' and row.element_kind == 'foundation_slab':
        from .elements import foundation_pit
        elements = [el for el in elements if not foundation_pit(el)]
        if not elements:
            return None, None
        agg = aggregate(elements)
    from .precast_quantities import count_factor
    if count_factor(row.unit) is not None and row.element_kind and row.element_kind.startswith('precast'):
        qk = 'count'
        from .precast_quantities import select_variant
        elements = select_variant(elements, row.name)
        agg = aggregate(elements)
    unit = (row.unit or "").lower()
    result: Tuple[Optional[float], Optional[str]] = (None, None)

    if qk == "rebar":
        # Арматура — исключительно из ВОР застройщика (по разделу ВОР).
        if ctx.vor_name:
            t = documents.rebar_thickness(ctx.docs.rebar, row.element_kind, row.part, thickness)
            total = ctx.docs.rebar.section_total(row.element_kind, row.part, t, component)
            if total > 0:
                return round(total, 2), ctx.ref_vor
        return None, None

    if elements:
        if qk == "formwork":
            area = _formwork_area(row.element_kind, agg, elements)
            missing = sum(_formwork_area(row.element_kind, aggregate([el]), [el]) is None for el in elements)
            if missing:
                note = 'Показана известная часть площади.' if area is not None else 'Площадь не рассчитана.'
                return (round(area, 2) if area is not None else None), f"{ctx.ref_ifc}. Неполные данные: нет площади у {missing} из {len(elements)} элементов. {note}"
            if area is not None and area >= 0:
                wall_note = '. ТСН-2001.3-6, п. 2.8: вертикальная проекция одной стороны без вычета проёмов; торцы и откосы не добавляются.' if row.element_kind in ('wall', 'parapet') else ''
                foundation_note = '. Оценка площади контакта: условия опирания и примыкания должны быть подтверждены проектом.'
                if row.element_kind in ('foundation_slab', 'crane_foundation'):
                    if all(el.kind == 'ground_slab' and 'formwork_area' not in el.quantities for el in elements):
                        foundation_note += ' Только торцы по периметру и толщине, без нижней поверхности.'
                    if any(el.quantity_sources.get('perimeter', '').startswith('QTO_bbox') for el in elements):
                        foundation_note += '. Периметр оценён по габаритам IFC (bbox); площадь опалубки является оценкой.'
                    elif any(el.quantity_sources.get('perimeter', '').startswith('QTO_geom') for el in elements):
                        foundation_note += '. По внешнему контуру плит × толщина.'
                geometry_note = ''
                if row.element_kind not in ('wall', 'parapet') and any(el.quantity_sources.get('formwork_area') == 'QTO_geom::Площадь_опалубки_м2' for el in elements):
                    geometry_note = '. Оценка площади контакта по граням IFC: стороны, торцы, откосы и низ перемычек; основание исключено.' if row.element_kind in ('wall', 'parapet') else '. Оценка площади контакта по вертикальным граням IFC; примыкания требуют проекта.' if row.element_kind == 'column' else '. По геометрии IFC: нижняя поверхность и вертикальные торцы.'
                if row.element_kind == 'slab':
                    geometry_note = '. ТСН-2001.3-6, п. 2.8: горизонтальная проекция перекрытий без вычета отверстий; боковые грани не добавляются.'
                stair_note = ''
                if row.element_kind == 'stair':
                    geometry_note = '. ТСН-2001.3-6, п. 2.8: горизонтальная проекция маршей; для площадок — проекция перекрытий без вычета отверстий. Вертикальные грани и наклонная площадь низа не прибавляются.'
                beam_note = ''
                if row.element_kind == 'beam' and any(el.quantity_sources.get('formwork_area') == 'QTO_geom::Площадь_опалубки_м2' for el in elements):
                    beam_note = '. Оценка площади поверхностей балки: низ и все вертикальные грани, включая торцы. Примыкания к стенам, плитам и опорам не исключены; это не подтверждённая площадь контакта с опалубкой.'
                    geometry_note = ''
                substitute_notes = '; '.join(dict.fromkeys(source for el in elements for key, source in el.quantity_sources.items() if key in ('projection_fallback', 'wall_projection_area', 'contact_formwork_area') and 'Оценка' in source))
                if substitute_notes:
                    geometry_note += '. ' + substitute_notes
                result = (round(area, 2), ctx.ref_ifc + wall_note + foundation_note + geometry_note + stair_note + beam_note)
        elif qk == "concrete":
            volume = _concrete_volume(elements, None)
            from .elements import foundation_pit
            ref = ctx.ref_ifc
            if row.element_kind == 'foundation_slab' and any(foundation_pit(el) and el.quantities.get('volume') for el in elements):
                ref += '. В объём фундаментной плиты включён объём приямков'
            missing = sum('volume' not in el.quantities for el in elements)
            if missing:
                note = 'Показана известная часть объёма.' if volume else 'Объём не рассчитан.'
                return (round(volume, 2) if volume else None), f"{ref}. Неполные данные: нет объёма у {missing} из {len(elements)} элементов. {note}"
            if volume is not None:
                notes = '; '.join(dict.fromkeys(el.quantity_sources.get('volume', '') for el in elements
                                               if el.quantity_sources.get('volume_status') == 'estimated'))
                result = (round(volume, 2), ref + ('. Оценка: ' + notes if notes else ''))
        elif qk == "thermoliner":
            if row.element_kind == "slab":
                part = row.part if row.part in ("underground", "above") else None
                volume = _thermoliner_volume([e for e in ctx.index.select("thermoliner", part) if not wall_insert(e)])
                if volume:
                    result = (round(volume, 2), ctx.ref_ifc)
        elif qk == "volume":
            if not unit.strip():
                return None, None  # A structural caption without a unit is not a measurable operation.
            volume = float(agg.get("volume") or 0.0)
            if volume:
                key = "volume" if agg.get("volume") else "gross_volume"
                traced = Quantity(volume, element_guids=[el.guid for el in elements if el.quantity(key)])
                result = (round(traced, 2), ctx.ref_ifc)
        elif qk == "hydro_area":
            # A covering area alone cannot establish the membrane, orientation or insulation volume.
            key = {'м2':'area', 'м²':'area', 'м3':'volume', 'м³':'volume'}.get(unit.strip().lower())
            exact = [e for e in elements if key and e.mge_name.strip().casefold() == row.name.strip().casefold()
                     and e.quantity(key)]
            if exact:
                result = (round(sum(_model_quantity(e, e.quantity(key)) for e in exact), 2), ctx.ref_ifc)
        elif qk == "count" and count_factor(row.unit) is not None and row.element_kind and row.element_kind != 'pile':
            # Штучный объём — количество элементов конкретного типа конструкции;
            # без распознанного типа конструкции брать все элементы части здания
            # нельзя (иначе штучная работа получила бы число всех элементов).
            from .precast_quantities import count
            result = (count(elements, row.unit), ctx.ref_ifc + '. Подсчёт экземпляров изделий в модели.')

    if result[0] is not None:
        if row.element_kind == 'stair':
            flights = sum(el.component == 'flight' for el in elements)
            landings = sum(el.component == 'landing' for el in elements)
            result = (result[0], result[1] + f'. Состав выборки IFC: маршей {flights}, площадок {landings}. Родительские сборки не суммируются повторно.')
        return result

    # Данных модели нет (или работа не покрывается моделью) — ищем в документах.
    # ВОР застройщика в качестве источника объёмов не используется (из него
    # берётся только арматура) — см. §4.3.
    doc = ctx.docs.lookup(row.name, row.unit, exclude_sources=(_VOR_SOURCE,))
    if doc and doc.volume:
        return doc.volume, ctx.ref_doc(doc.source, doc.file_name)
    return None, None


def _fill_resource(row: template.TemplateRow, elements: List[Element],
                   agg: Dict[str, object], ctx: _Context,
                   share: float = 1.0,
                   thickness: Optional[int] = None,
                   component: str = "") -> Tuple[Optional[float], Optional[str]]:
    """Вычисляет объём и обоснование для строки-ресурса (дробной).

    Бетон — только из модели IFC (по марке); арматура — только из ВОР
    застройщика (по разделу и диаметру/классу); прочие материалы — из
    документов, кроме ВОР застройщика (из него берётся только арматура).
    ``component`` — подтип лестницы (``flight``/``landing``).
    """
    category = mapping.classify_resource(row.name)
    if elements and row.element_kind and row.element_kind.startswith('precast'):
        from .precast_quantities import select_variant, count, count_factor
        members = select_variant(elements, row.name)
        if count_factor(row.unit) is not None:
            return (count(members, row.unit), ctx.ref_ifc + '. Подсчёт экземпляров изделий в модели.') if members else (None, None)
        if row.unit.replace('³', '3').replace(' ', '').rstrip('.') == 'м3' and mapping.detect_kind(row.name) == row.element_kind:
            volume = _concrete_volume(members, None)
            return (round(volume, 2), ctx.ref_ifc) if volume is not None else (None, None)

    if category == "concrete":
        grade = mapping.parse_concrete_grade(row.name)
        volume = _concrete_volume(elements, grade)
        if volume:
            return round(volume, 2), ctx.ref_ifc
        return None, None

    if category == "rebar":
        # Арматура — исключительно из ВОР застройщика (по разделу ВОР).
        if not ctx.vor_name:
            return None, None
        diameter, rebar_class = mapping.parse_rebar_spec(row.name)
        t = documents.rebar_thickness(ctx.docs.rebar, row.element_kind, row.part, thickness)
        volume = ctx.docs.rebar.diameter_class(diameter, rebar_class,
                                               kind=row.element_kind, part=row.part,
                                               thickness=t, component=component)
        if volume <= 0 and diameter is None and rebar_class:
            volume = ctx.docs.rebar.diameter_class(None, rebar_class,
                                                   kind=row.element_kind, part=row.part,
                                                   thickness=t, component=component)
        if volume <= 0:
            return None, None
        return round(volume, 2), ctx.ref_vor

    # Прочие материалы — из документов, кроме ВОР застройщика (из него берётся
    # только арматура) — см. §4.3.
    doc = ctx.docs.lookup(row.name, row.unit, exclude_sources=(_VOR_SOURCE,))
    if doc and doc.volume:
        return doc.volume, ctx.ref_doc(doc.source, doc.file_name)
    return None, None


# =====================================================================
#  Динамические строки-ресурсы (арматура и бетон по фактическим данным)
# =====================================================================

def _concrete_specs(elements: List[Element]) -> List[Tuple[str, float]]:
    """Марки бетона элементов модели: ``[(«В30, W8, F150», объём), …]``.

    Порядок — по убыванию объёма (первой идёт преобладающая марка).
    """
    totals: Dict[str, float] = {}
    for el in elements:
        spec = el.concrete_spec or '(марка в IFC не указана)'
        totals[spec] = totals.get(spec, 0.0) + _model_quantity(el, el.quantity('volume'))
    return sorted(((spec, volume) for spec, volume in totals.items() if volume > 0),
                  key=lambda item: -item[1])


def _resource_sample(rows: List[template.TemplateRow], category: str) -> Optional[int]:
    """Строка-образец ресурса (для стилей динамических строк)."""
    for row in rows:
        if row.kind == "resource" and mapping.classify_resource(row.name) == category:
            return row.index
    for row in rows:
        if row.kind == "resource":
            return row.index
    return None


def _output_row(row: template.TemplateRow,
                fills: Dict[int, Tuple[Optional[float], Optional[str]]],
                label: Optional[str] = None) -> template.OutputRow:
    """Строка итогового ВОР по рассчитанным значениям."""
    volume, justification = fills.get(row.index, (None, None))
    return template.OutputRow(src_index=row.index, label=label,
                              volume=volume, justification=justification,
                              name_override=row.name if mapping.stair_component(row.name) == 'combined' else None)


def _fill_rows(rows: List[template.TemplateRow], elements: List[Element],
               ctx: _Context, kind: Optional[str] = None,
               part: Optional[str] = None, share: float = 1.0,
               thickness: Optional[int] = None) -> List[template.OutputRow]:
    """Заполняет строки (работы + ресурсы) одного блока/подраздела.

    Строки-работы арматуры («…стержней» / «…каркасов») и бетонирования получают
    **динамические** строки-ресурсы по фактическим данным: арматура — диаметры и
    классы из ВОР застройщика («Арматура класса …» → стержни, «Арматурные
    выпуски …» → отдельная работа выпусков), бетон — марки из модели IFC. Статические строки
    шаблона под этими работами заменяются; остальные строки заполняются как
    прежде (модель IFC → документы).

    Для лестничных подразделов (``stair``/``precast``) работы и ресурсы маршей
    и площадок заполняются **раздельно**: подтип строки (``flight``/``landing``)
    определяется по наименованию и наследуется последующими строками блока
    (работы арматуры после «опалубки маршей» относятся к маршам).

    ``share`` — доля группы в общем объёме конструкций (при разбивке по
    геометрии); ``thickness`` — толщина конструкции блока (мм).
    """
    agg = aggregate(elements)
    buckets = documents.rebar_buckets(ctx.docs.rebar, kind, part, thickness, share)
    rows = template.with_release_work(rows, buckets)
    # Подтип лестницы для каждой строки блока (с наследованием в пределах блока).
    row_component: Dict[int, str] = {}
    if kind in ("stair", "precast"):
        current = ""
        for row in rows:
            comp = mapping.stair_component(row.name)
            if comp:
                current = comp
            row_component[row.index] = current

    def component_of(row: template.TemplateRow) -> str:
        return row_component.get(row.index, "")

    # Подмножества элементов по подтипу лестницы (кэш на блок).
    subsets: Dict[str, Tuple[List[Element], Dict[str, object]]] = {"": (elements, agg)}

    def subset(component: str) -> Tuple[List[Element], Dict[str, object]]:
        if component == 'combined':
            return elements, agg
        if component not in subsets:
            if any(el.component for el in elements):
                sub = [el for el in elements if el.component == component]
            else:
                sub = []  # An unidentified assembly cannot be both a flight and a landing.
            subsets[component] = (sub, aggregate(sub))
        return subsets[component]

    rebar_works = [r for r in rows if r.kind == "work" and mapping.classify_work(r.name) == "rebar"]
    has_bars_work = any(mapping.rebar_bucket(r.name) == "bars" for r in rebar_works)
    has_frames_work = any(mapping.rebar_bucket(r.name) == "frames" for r in rebar_works)

    fills: Dict[int, Tuple[Optional[float], Optional[str]]] = {}
    for row in rows:
        component = component_of(row)
        sub_elements, sub_agg = subset(component)
        if row.kind == "empty":
            fills[row.index] = (None, None)
        elif row.kind == "resource":
            fills[row.index] = _fill_resource(row, sub_elements, sub_agg, ctx, share,
                                              thickness, component)
        else:
            fills[row.index] = _fill_work(row, sub_elements, sub_agg, ctx, share,
                                          thickness, component)

    # Бетон — только из модели: объём марки заполняется в первую строку этой
    # марки, повторные строки той же марки остаются с прочерком.
    # Неизвестная марка не подставляется под произвольный бетон шаблона.
    concrete_rows = [r for r in rows
                     if r.kind == "resource" and mapping.classify_resource(r.name) == "concrete"]
    used_grades = set()
    any_filled = False
    for r in concrete_rows:
        grade = _norm_grade(mapping.parse_concrete_grade(r.name))
        if grade and grade in used_grades:
            fills[r.index] = (None, None)
            continue
        sub_elements, sub_agg = subset(component_of(r))
        volume = _concrete_volume(sub_elements, grade)
        if volume:
            fills[r.index] = (round(volume, 2), ctx.ref_ifc)
            used_grades.add(grade)
            any_filled = True
        else:
            fills[r.index] = (None, None)

    # Арматура: целочисленная строка = полный тоннаж раздела из ВОР
    # застройщика (в доле группы при разбивке по геометрии); если разрез
    # раздела пуст — сумма найденных ресурсов арматуры соответствующей работы.
    rebar_work = [r for r in rows
                  if r.kind == "work" and mapping.classify_work(r.name) == "rebar"]
    rebar_resources = [r for r in rows
                       if r.kind == "resource" and mapping.classify_resource(r.name) == "rebar"]
    for work in rebar_work:
        if fills[work.index][0]:
            continue
        prefix = str(work.number).strip() + "."
        related = [r for r in rebar_resources if str(r.number).strip().startswith(prefix)]
        resource_sum = sum(fills[r.index][0] or 0.0 for r in related)
        if resource_sum > 0:
            fills[work.index] = (round(resource_sum, 2), ctx.ref_vor)

    # Строки-ресурсы арматуры, не относящиеся к работам армирования («Устройство
    # закладных деталей» и т. п.), не заполняются из общего тоннажа раздела —
    # иначе объём арматуры удваивался бы с работами «…стержней»/«…каркасов».
    work_by_number = {str(r.number).strip(): r for r in rows if r.kind == "work"}
    for r in rebar_resources:
        parent = work_by_number.get(str(r.number).strip().split(".", 1)[0])
        if parent is None or mapping.classify_work(parent.name) != "rebar":
            fills[r.index] = (None, None)

    # --- Эмиссия строк: подмена статических строк-ресурсов динамическими ---
    output: List[template.OutputRow] = []
    i = 0
    total_rows = len(rows)
    while i < total_rows:
        row = rows[i]
        children: List[template.TemplateRow] = []
        j = i + 1
        while j < total_rows and rows[j].kind in ("resource", "variant", "empty"):
            children.append(rows[j])
            j += 1

        items: Dict = {}
        category = ""
        dynamic = False
        if row.kind == "work":
            qk = mapping.classify_work(row.name)
            component = component_of(row)
            row_buckets = documents.rebar_buckets(ctx.docs.rebar, kind, part, thickness,
                                                  share, component) if component else buckets
            if qk == "rebar" and any(row_buckets.values()):
                items = documents.rebar_work_items(row_buckets, row.name,
                                                   has_bars_work, has_frames_work)
                category = "rebar"
                dynamic = True
            elif qk == "concrete":
                concrete_specs = _concrete_specs(subset(component)[0])
                if concrete_specs:
                    items = dict(concrete_specs)
                    category = "concrete"
                    dynamic = True

        if not dynamic:
            output.append(_output_row(row, fills))
            i += 1
            continue

        ref = fills[row.index][1] or (ctx.ref_vor if category == "rebar" else ctx.ref_ifc)
        if category == 'concrete':
            members = subset(component)[0]
            notes = dict.fromkeys(e.concrete_note for e in members if e.concrete_note)
            if any(e.kind == 'parapet' and e.storey_type == 'Кровля' and 'парапет' not in e.name.lower() for e in members):
                notes['Предположительно парапет по уровню кровли и высоте до 2 м. Проверить назначение стены'] = None
            if any(e.quantity_sources.get('thickness') for e in members):
                notes['Толщина при отсутствии QTO определена по локальному сечению стены IFC'] = None
            if notes:
                ref = (ref or '') + '. ' + '. '.join(notes)
        output.append(template.OutputRow(src_index=row.index,
                                         label=row.number if mapping.rebar_bucket(row.name) == 'releases' else None,
                                         name_override=row.name if mapping.stair_component(row.name) == 'combined' or mapping.rebar_bucket(row.name) == 'releases' else None,
                                         volume=round(sum(items.values()), 5 if category == "embedded" else 2) if items else None,
                                         justification=ref if items else None,
                                         extra={3:"т"} if category == "embedded" else {}))
        sample = _resource_sample(children, category) or row.index
        ordered = sorted(items.items(), key=documents.rebar_sort_key) if category == "rebar" \
            else list(items.items())
        number = 0
        for key, volume in ordered:
            number += 1
            name = documents.rebar_label(*key) if category == "rebar" else key if category == "embedded" \
                else mapping.concrete_label(key)
            resource_ref = ref
            if category == 'concrete' and key == '(марка в IFC не указана)':
                candidates = ctx.docs.concrete_candidates(kind, part, thickness, component)
                if candidates:
                    evidence = list(dict.fromkeys(f"{item['spec']} — {item['source']}: «{item['quote']}»" for item in candidates))
                    resource_ref += '. Возможная марка бетона по проектным документам (требуется проверка привязки): ' + '; '.join(evidence)
                elif ctx.docs.concrete_searched:
                    resource_ref += '. Марка бетона для этой конструкции не найдена в доступном тексте: ' + ', '.join(ctx.docs.concrete_searched)
                else:
                    resource_ref += '. Марка бетона не установлена: доступный текст ПОС, ПД и ПЗ для поиска отсутствует'
            output.append(template.OutputRow(
                src_index=sample, label=f"{row.number}.{number}", name_override=name,
                volume=round(volume, 5 if category == "embedded" else 2), justification=resource_ref,
                extra={3:"т"} if category == "embedded" else {}))
        for child in children:
            if child.kind == "resource" and (mapping.classify_resource(child.name) == category or category == "embedded"):
                continue  # заменена динамической строкой
            label = None
            if child.kind == "resource":
                number += 1
                label = f"{row.number}.{number}"
            output.append(_output_row(child, fills, label))
        i = j

    # Keep a measured assembly total once when the model does not identify
    # its flights and landings. Never copy that volume into both operations.
    if kind == 'stair':
        unidentified = [el for el in elements if not el.component]
        concrete = next((row for row in rows if row.kind == 'work'
                         and mapping.classify_work(row.name) == 'concrete'), None)
        if unidentified and concrete and any(el.quantity('volume') for el in unidentified):
            value, reference = _fill_work(concrete, unidentified, aggregate(unidentified), ctx, share, thickness, 'combined')
            output.append(template.OutputRow(
                src_index=concrete.index, label=concrete.number,
                name_override='Бетонирование монолитных железобетонных конструкций лестничных маршей и площадок',
                volume=value, justification=(reference or ctx.ref_ifc) + '. В IFC нет разделения объёма на марши и площадки; показан общий объём без распределения.'))
    from .stair_grouping import mixed_rows
    output.extend(mixed_rows(rows, documents.customer_rows(ctx.docs), kind, part, ctx.ref_ifc, generated=True))
    from .estimate_parameters import fill
    fill(output, rows, elements)
    from .thickness import fill_work_names
    fill_work_names(output, rows, thickness)
    return output


# =====================================================================
#  Группировка по геометрии
# =====================================================================

def _geometry_groups(elements: List[Element], param: str,
                     index: ElementIndex) -> List[Tuple[str, List[Element]]]:
    """Группирует элементы по геометрическому параметру (толщина/сечение/площадь)."""
    from .elements import foundation_pit
    # The project report includes pit concrete in the foundation, without a thickness allocation.
    if any(foundation_pit(el) for el in elements):
        by_model = {}
        for element in elements:
            by_model.setdefault(element.source_model, []).append(element)
        if len(by_model) > 1 and all(any(not foundation_pit(e) for e in members) for members in by_model.values()):
            return list(by_model.items())
        return [('', elements)]
    groups: Dict[str, List[Element]] = {}
    for el in elements:
        label = index.geometry_label(el, param) or ""
        groups.setdefault(label, []).append(el)

    def sort_key(item):
        label = item[0]
        if not label:
            return (1, 0.0, "")
        m = re.match(r"\d+(?:[.,]\d+)?", label)
        return (0, float(m.group(0).replace(",", ".")), label) if m else (0, 0.0, label)

    return sorted(groups.items(), key=sort_key)


# =====================================================================
#  Основная сборка
# =====================================================================

def _preparation_labels(element):
    # An exported generic MGE label may cover screed, lightweight fill and concrete.
    text = (element.name + ' ' + element.material).lower().replace('_', ' ')
    if re.search(r'\bцпс\b|стяжк|цементно.песчан', text):
        grade = re.search(r'\b[мm]\s*(\d{2,3})\b', text)
        label = 'Стяжка' + (' ЦПС' if 'цпс' in text else '') + (' М' + grade[1] if grade else '')
    elif 'керамзитобетон' in text:
        label = 'Керамзитобетонная подготовка'
    else:
        label = element.mge_name or 'Бетонная подготовка'
        if element.concrete_spec:
            label += ' — ' + element.concrete_spec
    top = getattr(element, 'top_elevation', None)
    if top is not None and top <= 0 and mapping.preparation(element.mge_name or ''):
        # Sloped sub-base layers can be exported using a roof family.
        heading = 'Фундаментная плита'
        if re.search('крыш|кровл', text) and not element.material:
            heading = f'Подземная подготовка · проверить назначение, верх {top:g} м'
    elif re.search('крыш|кровл', text):
        heading = 'Конструкция кровли'
    elif getattr(element, 'part', None) == 'above' and 'перекрыти' in text and 'фундамент' not in text:
        heading = 'Перекрытие'
    else:
        heading = 'Фундаментная плита'
    if label.startswith('Стяжка'):
        heading += ' · стяжка'
    else:
        heading += ' · бетонная подготовка'
    return heading, label


def parking_source(elements, rows):
    """Infer a separate parking model only from independent, unique structural matches."""
    from collections import defaultdict
    sources = {e.source_model for e in elements}
    if len(sources) < 2 or '' in sources:
        return None
    def signature(r):
        return r.kind, r.grade, r.thickness
    structural = [r for r in rows if r.category == 'concrete' and r.unit_family == 'm3'
                  and r.kind in ('foundation_slab', 'slab', 'wall') and r.grade]
    external = [r for r in structural if re.search('автостоян|паркинг', r.external_scope, re.I)]
    anchors = defaultdict(set)
    for row in external:
        if not row.thickness or sum(signature(r) == signature(row) for r in structural) != 1:
            continue
        candidates = {e.source_model for e in elements if e.kind == row.kind
                      and e.geometry.get('thickness') == row.thickness
                      and mapping.parse_concrete_grade(e.concrete_spec) == row.grade}
        if len(candidates) == 1:
            anchors[next(iter(candidates))].add(row.kind)
    if len(anchors) != 1:
        return None
    source, kinds = next(iter(anchors.items()))
    if 'foundation_slab' not in kinds or len(kinds) < 2:
        return None
    return source


def _parking_details(elements, rows, source):
    """Reserve distinct auxiliary parts before the catch-all foundation group."""
    from dataclasses import replace
    moved, measured = set(), []
    parking = [r for r in rows if re.search('автостоян|паркинг', r.external_scope, re.I)]
    pool = [e for e in elements if e.source_model == source and e.guid and e.quantity('volume')]
    def add(row, members, note):
        moved.update(e.guid for e in members)
        volume = sum(_model_quantity(e, e.quantity('volume')) for e in members)
        measured.append(replace(row, volume=round(volume,2), model_reason=note))
    def form(context, pattern, area, note):
        forms = [r for r in parking if r.source_context == context and r.category == 'formwork'
                 and r.unit_family == 'm2' and re.search(pattern,r.name,re.I)]
        if len(forms) == 1 and area:
            measured.append(replace(forms[0], volume=round(area,2), model_reason=note))
    columns = [r for r in parking if r.kind == 'column' and r.category == 'concrete' and r.unit_family == 'm3']
    for row in columns:
        size = re.search(r'пилон\w*\s*[-–—:]?\s*(\d+)\s*[xх×]\s*(\d+)',row.name,re.I)
        if not size or len(columns) != 1:
            continue
        width, length = sorted(map(int,size.groups()))
        members = [e for e in pool if e.kind == 'wall' and e.part == row.part and e.concrete_spec
                   and e.concrete_spec == mapping.parse_concrete_spec(row.name)
                   and e.geometry.get('thickness') == width and e.quantity('height')
                   and abs(round(e.quantity('length')) - length) <= min(50, .04*length)]
        if not any(abs(e.quantity('length') - length) < 1 for e in members):
            continue
        sizes = sorted({round(e.quantity('length')) for e in members})
        note = f'IFC {source}. Пилоны по сечению из ВОР, {len(members)} шт. Сечения IFC ' + ', '.join(f'{width}×{l} мм' for l in sizes)
        if len(sizes)>1:
            note += f'. Проверить отличие от {width}×{length} мм по ВОР.'
        add(row,members,note)
        area = sum(Quantity(2*(width+e.quantity('length'))*e.quantity('height')/1e6,
                            f"2 × ({width} + {e.quantity('length'):g}) × {e.quantity('height'):g} / 1000000",
                            (e.guid + ', периметр × высота',), (e.guid,)) for e in members)
        form(row.source_context,'пилон',area,note+' Опалубка по периметру сечения и высоте.')
    aux = [r for r in parking if r.category == 'concrete' and r.unit_family == 'm3' and r.thickness
           and re.search(AUXILIARY,r.source_context,re.I)]
    if len({r.source_context for r in aux}) != 1:
        return moved, measured
    from .elements import _group_thickness
    for kind, pattern, form_pattern in [('foundation_slab','^фундамент','фундамент'),
                                        ('slab','^плита покрытия','покрыти'),
                                        ('wall','^вертикальн','стен')]:
        matched = []
        for row in aux:
            if not re.search(pattern,row.name,re.I):
                continue
            spec = mapping.parse_concrete_spec(row.name)
            if not spec or sum(mapping.parse_concrete_spec(r.name)==spec and r.thickness==row.thickness
                               and bool(re.search(pattern,r.name,re.I)) for r in aux)!=1:
                continue
            members = []
            for e in pool:
                if e.guid in moved or e.kind!=kind or e.concrete_spec!=spec or e.component:
                    continue
                if kind=='foundation_slab':
                    # The bounding box height of a sloping foundation includes the ramp rise.
                    if not re.search('фундамент|рамп',e.name,re.I) or not e.quantity('area'):
                        continue
                    if abs(1000*e.quantity('volume')/e.quantity('area')-row.thickness)> .02*row.thickness:
                        continue
                elif e.part != 'above':
                    continue
                elif e.geometry.get('thickness') != row.thickness:
                    # Curved walls can lack a local rectangular section. Require independent peers.
                    if (kind != 'wall' or e.geometry.get('thickness') or _group_thickness(e.group_name) != row.thickness
                            or {p.geometry['thickness'] for p in pool if p.kind == kind and p.group_name == e.group_name
                                and p.part == e.part and p.geometry.get('thickness')} != {row.thickness}):
                        continue
                if any(r not in aux and r.kind==kind and r.thickness==row.thickness
                       and mapping.parse_concrete_spec(r.name)==spec for r in parking):
                    continue
                if kind == 'wall' and not e.geometry.get('thickness'):
                    e.geometry['thickness'] = row.thickness
                    e.quantity_sources['thickness'] = 'По типу стены IFC, сечению аналогов и ВОР'
                members.append(e)
            if members:
                note = f'IFC {source}. Предполагаемая принадлежность к группе «{row.source_context}» по конструкции, бетону и толщине {row.thickness} мм. Проверить границы.'
                if any(el.quantity_sources.get('thickness', '').startswith('По типу стены') for el in members):
                    note += ' Для стен без сечения толщина оценена по типу IFC, аналогам и ВОР.'
                add(row,members,note)
                matched.extend(members)
        if matched:
            note = f'IFC {source}. Опалубка по {len(matched)} эл. группы «{aux[0].source_context}». Проверить границы и примыкания.'
            form(aux[0].source_context, form_pattern, _formwork_area(kind, aggregate(matched), matched), note)
    return moved, measured


def _parking_measures(index, rows):
    from dataclasses import replace
    source = parking_source(index.elements, rows)
    if not source:
        return index, []
    external = [r for r in rows if r.category == 'concrete' and r.unit_family == 'm3'
                and r.kind in ('foundation_slab', 'slab', 'wall') and r.grade
                and re.search('автостоян|паркинг', r.external_scope, re.I)]
    external = [r for r in external if not re.search(AUXILIARY, r.source_context, re.I)]
    moved, measured = _parking_details(index.elements, rows, source)
    for row in external:
        spec = mapping.parse_concrete_spec(row.name)
        if not spec or sum(r.kind == row.kind and r.grade == row.grade and r.thickness == row.thickness
                           for r in external) != 1:
            continue
        thickness = row.thickness
        if row.kind == 'wall' and not thickness:
            width = re.search(r'стен[аы]?\s*[-–—:]\s*(\d+)\s*мм', row.name, re.I)
            if not width:
                continue
            thickness = int(width[1])
        members = [e for e in index.elements if e.source_model == source and e.kind == row.kind
                   and e.concrete_spec == spec and e.quantity('volume') and not e.component
                   and e.guid and thickness and e.geometry.get('thickness') == thickness
                   and (row.kind != 'wall' or e.part == row.part)]
        if not members or any(e.guid in moved for e in members):
            continue
        area = _formwork_area(row.kind, aggregate(members), members)
        related = [r for r in rows if r.category == 'formwork' and r.kind == row.kind
                   and r.source_context == row.source_context and r.external_scope == row.external_scope and r.unit_family == 'm2']
        if len(related) != 1 or area is None or any(r is not row and r.kind == row.kind
                and r.source_context == row.source_context for r in external):
            continue
        volume = sum(_model_quantity(e, e.quantity('volume')) for e in members)
        note = f'Модель IFC: {source}. Предполагаемая автостоянка по классу и толщине фундамента и покрытия. Проверить границы.'
        for item, value in ((row, volume), (related[0], area)):
            measured.append(replace(item, volume=round(value, 2), model_reason=note))
        moved.update(e.guid for e in members)
        if row.kind == 'foundation_slab' and sum(r.kind == row.kind for r in external) == 1:
            # Keep nonstandard sections and pits out of the matched slab thickness.
            extra = [e for e in index.elements if e.source_model == source and e.kind == row.kind
                     and e.part == 'underground' and e.guid and e.guid not in moved and e.quantity('volume')
                     and e.concrete_spec == spec and not e.component]
            if extra:
                from .elements import foundation_pit
                context = 'Фундаментная плита автостоянки · дополнительные участки'
                total = sum(_model_quantity(e, e.quantity('volume')) for e in extra)
                suffix = ' В объём включены приямки.' if any(foundation_pit(e) for e in extra) else ''
                measured.append(replace(row, name='Бетонирование дополнительных участков фундаментной плиты, ' + spec,
                                        source_context=context, thickness=None, volume=round(total, 2),
                                        model_reason=note + suffix))
                area = _foundation_formwork_area(extra)
                if area:
                    measured.append(replace(related[0], source_context=context, thickness=None,
                                            volume=round(area, 2), model_reason=note))
                moved.update(e.guid for e in extra)
    if not moved:
        return index, []
    # Parking has no separate preparation block in the typical template.
    foundations = [r for r in external if r.kind == 'foundation_slab']
    if len(foundations) == 1:
        layers = {}
        for e in index.elements:
            if e.source_model == source and e.kind == 'preparation' and e.quantity('volume') and e.guid:
                heading, label = _preparation_labels(e)
                if heading.startswith('Подземная подготовка'):
                    measured.append(replace(foundations[0], name=label, source_context=heading,
                                            volume=round(_model_quantity(e, e.quantity('volume')), 2),
                                            model_reason=f'{note} IFC: {e.name}, верх {e.top_elevation:g} м. Проверить назначение слоя.',
                                            category='preparation', thickness=None, grade=None))
                    moved.add(e.guid)
                elif heading.startswith('Фундаментная плита'):
                    layers.setdefault(label, []).append(_model_quantity(e, e.quantity('volume')))
                    moved.add(e.guid)
        for label, values in layers.items():
            measured.append(replace(foundations[0], name=label, volume=round(sum(values), 2),
                                    model_reason=note, category='preparation', thickness=None, grade=None))
    return ElementIndex([e for e in index.elements if e.guid not in moved]), measured


def build_vor(elements_json_path: str, docs: Documents, output_path: str,
              template_path: str = None, sheet_name: str = template.DEFAULT_SHEET,
              ifc_name: str = "", progress: Progress = None,
              prepared_index=None, prepared_template=None, shared_rebar_scopes=(), companion_items=None, run_dir=None) -> Dict[str, object]:
    """Собирает заполненный ВОР по типовому шаблону.

    Возвращает словарь со статистикой сборки (число строк, заполненных объёмов
    и т. п.) — для отображения в интерфейсе.
    """
    template_path = template_path or template.DEFAULT_TEMPLATE_PATH
    from .section_reports import rollup_documents
    docs = rollup_documents(docs)
    _say(progress, "Разбор типового шаблона ВОР")
    rows = prepared_template if prepared_template is not None else template.parse_template(template_path, sheet_name)
    _say(progress, "Индексация элементов модели IFC")
    index = prepared_index
    if index is None:
        index = ElementIndex.from_raw_dump(elements_json_path)
        index.apply_vor_foundation_changes(docs.vor_rows)
    from .stair_grouping import adapt_template, route_landings
    source_rows = documents.customer_rows(docs)
    from .source_totals import wall_band, wall_order
    inserts = [e for e in index.elements if wall_insert(e)]
    parking = parking_source(index.elements, source_rows) if inserts else None
    index, parking_rows = _parking_measures(index, source_rows)
    route_landings(index, source_rows)
    rows = adapt_template(rows, source_rows)
    from dataclasses import replace
    calculation_docs = replace(docs, rebar=documents.RebarData())
    ctx = _Context(index, calculation_docs, ifc_name)

    by_index = {r.index: r for r in rows}
    pos_by_index = {r.index: k for k, r in enumerate(rows)}

    # Заголовки и диапазоны блоков (блок = строки после геометрического заголовка
    # до следующего заголовка любого уровня).
    header_indices = [r.index for r in rows if r.kind in _HEADER_KINDS]
    block_headers = [r for r in rows if r.kind == "block"]
    block_rows: Dict[int, List[template.TemplateRow]] = {}
    block_end: Dict[int, int] = {}
    for header in block_headers:
        later = [i for i in header_indices if i > header.index]
        end = (later[0] - 1) if later else rows[-1].index
        block_end[header.index] = end
        block_rows[header.index] = [by_index[i] for i in range(header.index + 1, end + 1)
                                    if i in by_index and by_index[i].kind in ("work", "resource", "variant", "empty")]

    output: List[template.OutputRow] = []
    filled = 0
    i = 0
    total_rows = len(rows)

    while i < total_rows:
        row = rows[i]

        if row.parking:
            # Часть «Автостоянка»: строки раздела всегда переносятся в ВОР,
            # но не заполняются — если в проекте автостоянки нет, раздел
            # остаётся пустым (объёмы по нему не рассчитываются).
            output.append(template.OutputRow(src_index=row.index))
            i += 1
            continue

        if row.kind == "block":
            part = row.part if row.part in ("underground", "above") else None
            elements = index.select(row.element_kind, part)
            children = block_rows.get(row.index, [])
            # Slab area bands are intentionally combined in one labelled block.
            if elements and row.element_kind != 'parapet' and (row.geometry in ("thickness", "section") or row.element_kind == 'foundation_slab'):
                vertical = row.element_kind == 'wall' and row.geometry == 'thickness'
                if vertical:
                    by_band = {}
                    for element in elements:
                        by_band.setdefault(wall_band(element.geometry.get('thickness')), []).append(element)
                    groups = sorted(by_band.items(), key=lambda item: wall_order(item[0]))
                else:
                    groups = _geometry_groups(elements, row.geometry, index)
                total_volume = sum(el.quantity("volume") for el in elements)
                for label, group_elements in groups:
                    header_label = label if vertical else _group_header(group_elements, row.geometry, label,
                                                 _block_text(row))
                    group_volume = sum(el.quantity("volume") for el in group_elements)
                    share = (group_volume / total_volume) if total_volume > 0 else 1.0
                    thickness = _geometry_int(label) if not vertical and row.geometry == "thickness" else None
                    output.append(template.OutputRow(src_index=row.index, label=header_label))
                    for out_row in _fill_rows(children, group_elements, ctx,
                                              row.element_kind, part, share, thickness):
                        if out_row.volume is not None:
                            filled += 1
                        output.append(out_row)
            else:
                label = None
                header_label = _format_header(_block_text(row), row.geometry, label) \
                    if row.geometry else _block_text(row)
                if row.element_kind == 'parapet':
                    header_label = 'Парапеты — все секции'
                output.append(template.OutputRow(src_index=row.index, label=header_label))
                for out_row in _fill_rows(children, elements, ctx, row.element_kind, part):
                    if out_row.volume is not None:
                        filled += 1
                    output.append(out_row)
            if row.element_kind == 'foundation_slab':
                for label, members in _geometry_groups(index.select('ground_slab', part), 'thickness', index):
                    heading = 'Плита по грунту' + (f' толщиной {label} мм' if label else '')
                    output.append(template.OutputRow(row.index, label=heading))
                    for item in _fill_rows(children, members, ctx, 'foundation_slab', part, 1.0, _geometry_int(label)):
                        if item.volume is not None:
                            item.justification = (item.justification or '') + '. Возможная плита по грунту по отметкам и толщине IFC. Проверить состав.'
                        output.append(item)
                crane_elements = index.select('crane_foundation', part)
                crane_groups = _geometry_groups(crane_elements, 'thickness', index)
                total = sum(el.quantity('volume') for el in crane_elements)
                for label, members in crane_groups:
                    heading = _group_header(members, 'thickness', label, 'Фундамент под башенный кран толщиной … мм')
                    if 'кран' not in heading.lower():
                        heading = 'Фундамент башенного крана: ' + heading
                    output.append(template.OutputRow(src_index=row.index,
                        label=heading))
                    share = sum(el.quantity('volume') for el in members) / total if total else 1.0
                    added = _fill_rows(template.with_kind(children, 'crane_foundation'), members, ctx,
                                       'crane_foundation', part, share, _geometry_int(label))
                    filled += sum(r.volume is not None for r in added)
                    output.extend(added)
            i = pos_by_index[block_end[row.index]] + 1
            continue

        if row.kind in ("work", "resource", "variant"):
            # Группа подряд идущих строк (работы + ресурсы) одного подраздела
            # заполняется вместе: целочисленные строки получают сумму своих
            # ресурсов, объёмы не дублируются между строками подраздела.
            group = []
            while i < total_rows and rows[i].kind in ("work", "resource", "variant"):
                group.append(rows[i])
                i += 1
            part = group[0].part if group[0].part in ("underground", "above") else None
            elements = index.select(group[0].element_kind, part)
            if group[0].element_kind == 'pile':
                driven = [el for el in elements + index.select('precast_pile', part) if mapping.driven_pile(el.name)]
                if 'забивн' in group[0].subsection.lower():
                    if driven:
                        output.append(template.OutputRow(group[0].index, label='3', name_override='Сваи забивные железобетонные',
                            volume=Quantity(len(driven), element_guids=[el.guid for el in driven]),
                            justification=ctx.ref_ifc + '. Подсчёт экземпляров забивных свай. ' + mapping.pile_marks(e.name for e in driven), extra={3:'шт.', 7:None, 8:None}))
                    elements = []
                else:
                    elements = [el for el in elements if not mapping.driven_pile(el.name)]
            if group[0].element_kind == 'beam' and elements:
                for label, members in _geometry_groups(elements,'section',index):
                    output.append(template.OutputRow(group[0].index,
                        label='Балки сечением '+label.removesuffix(' мм')+' мм' if label else 'Балки: сечение в IFC не указано',
                        name_override='', extra={c:None for c in range(3,9)}))
                    output.extend(_fill_rows(group,members,ctx,'beam',part))
                continue
            from .elements import foundation_pit
            if group[0].element_kind == 'foundation_slab' and any(foundation_pit(el) for el in elements):
                for label, members in _geometry_groups(elements, None, index):
                    output.append(template.OutputRow(group[0].index,
                        label=_group_header(members, None, label, 'Фундаментная плита'),
                        name_override='', extra={c:None for c in range(3,9)}))
                    output.extend(_fill_rows(group, members, ctx, 'foundation_slab', part))
                continue
            for out_row in _fill_rows(group, elements, ctx, group[0].element_kind, part):
                if out_row.volume is not None:
                    filled += 1
                output.append(out_row)
            continue

        # Части здания, разделы, подразделы, пустые строки — копируем как есть.
        output.append(template.OutputRow(src_index=row.index))
        i += 1

    from .source_totals import insert
    sample = next((r for r in rows if r.kind == 'work' and r.element_kind == 'foundation_slab'
                   and not r.parking and mapping.preparation(r.name)), None)
    if sample:
        preparations = {}
        for element in index.elements:
            if element.kind == 'preparation' and element.quantity('volume'):
                heading, label = _preparation_labels(element)
                preparations.setdefault((heading, label), []).append(_model_quantity(element, element.quantity('volume')))
        for (heading, label), amounts in preparations.items():
            work = template.OutputRow(sample.index, label=sample.number, name_override=label,
                                      volume=round(sum(amounts), 2), justification=ctx.ref_ifc)
            if heading.startswith(('Конструкция кровли', 'Перекрытие')):
                from .source_blocks import source_parents, place_block
                title = template.OutputRow(sample.index, label=heading, name_override='', extra=dict.fromkeys(range(3, 9)))
                place_block(output, source_parents(rows, sample, 'above', heading), [title, work], rows)
            else:
                insert(output, rows, sample, heading, [work])
    from .source_rebar import copy_rebar, shared_key
    pending_rebar = copy_rebar(output, rows, docs.rebar, ctx.ref_vor, shared_scopes=shared_rebar_scopes, generated=True)
    from .customer_scope import assign_subsections, preserve_remaining
    extras = assign_subsections([r for r in source_rows if r.category not in
                                ('concrete', 'preparation', 'formwork', 'rebar', 'count', 'embedded')], rows)
    if inserts:
        from .customer_vor import CustomerRow
        groups = {}
        for e in inserts:
            groups.setdefault((bool(parking and e.source_model == parking), e.part), []).append(e)
        for (garage, part), members in groups.items():
            candidates = [r for r in extras if 'термовкладыш' in r.name.lower() and 'стен' in r.name.lower()
                          and r.unit_family == 'm3' and (re.search('автостоян|паркинг', r.external_scope, re.I)
                                                       if garage else not r.external_scope and r.part == part)]
            target = candidates[0] if len(candidates) == 1 else CustomerRow(
                name='Термовкладыши в стенах', unit='м³', unit_family='m3', part=part,
                external_scope='Автостоянка' if garage else '', source_context='Стены')
            amount = sum(_model_quantity(e, _thermoliner_volume([e])) for e in members)
            if amount:
                if len(candidates) == 1:
                    extras.remove(target)
                parking_rows.append(replace(target, volume=round(amount, 2),
                                            model_reason=f'IFC. Стеновые термовкладыши, {len(members)} эл.'))
    preserve_remaining(output, extras, rows, ctx.ref_vor, generated=True)
    if parking_rows:
        preserve_remaining(output, parking_rows, rows, ctx.ref_ifc)
    from .companion import fill
    fill(output, rows, os.path.dirname(output_path), companion_items, source_rows)
    filled = sum(item.volume is not None for item in output)
    _say(progress, "Запись заполненного ВОР")
    from .stair_report import records as stair_records, completeness, element_records
    stair_rows = stair_records(index)
    stair_control = completeness(stair_rows, docs.rebar)
    template.render_template(output, path=template_path, sheet_name=sheet_name,
                             output_path=output_path, stair_rows=stair_rows,
                             stair_control=stair_control, stair_elements=element_records(index))
    from .rates import enrich
    enrich(output_path, run_dir=run_dir)

    stats = {
        "stair_completeness": stair_control,
        "shared_rebar_scopes": sorted({shared_key(r) for r in pending_rebar}),
        "rows": len(output),
        "filled": filled,
        "elements": len(index.elements),
        "rebar_total": round(docs.rebar.total, 2),
        "rebar_rows": len(docs.rebar.rows),
        "documents": docs.file_names,
        "output": os.path.basename(output_path),
    }
    logger.info("ВОР сформирован: строк %d, заполнено объёмов %d", len(output), filled)
    return stats
