"""Требования к параметрам ЦИМ-элементов из ``data/kr_cim_attributes_rev5.1.json``.

Справочник содержит требования только по разделу «Конструктивные решения» (КР)
и описывает наборы требуемых параметров (``наборы_атрибутов``) для каждого вида
элемента ЦИМ. Один IFC-класс может встречаться в нескольких записях (например,
``IfcSlab`` — перекрытие и фундаментная плита), поэтому дополнительно
реализован выбор подходящей записи по коду МССК, типу ``PredefinedType`` и
наименованию элемента.

В rev5.1 условия применения параметров машиночитаемы: у каждого параметра есть
блок условий (``условие``: общее / железобетон / сталь / кроме_стали /
заводское_изготовление), а правила блоков описаны в ``блоки_по_условиям``
(параметр, оператор, значения).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# Корень проекта: src/services/check_model/requirements.py -> parents[3]
_PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_REQUIREMENTS_PATH = _PROJECT_ROOT / "data" / "kr_cim_attributes_rev5.1.json"
MSSK_ELEMENTS_PATH = _PROJECT_ROOT / "data" / "elements_mssk_nested.json"

# Служебные колонки результата (не являются параметрами модели).
SERVICE_COLUMNS = ("Код_требований_ЦИМ", "Элемент_ЦИМ", "Статус_проверки")

# Правила блоков условий. В rev5.1 они лежат в самом справочнике
# (``блоки_по_условиям``); здесь — запасной вариант для справочника rev5.0,
# где условия были только в тексте примечаний.
_DEFAULT_CONDITIONS: Dict[str, Dict[str, Any]] = {
    "общие": {"параметр": None, "оператор": "всегда", "значения": []},
    "железобетон": {
        "параметр": "RUS_MSSK_Material_Code",
        "оператор": "входит_в",
        "значения": ["СТ 00 15", "СТ 00 15 01", "СТ 00 15 02"],
    },
    "сталь": {
        "параметр": "RUS_MSSK_Material_Code",
        "оператор": "равно",
        "значения": ["СТ 00 60"],
    },
    "кроме_стали": {
        "параметр": "RUS_MSSK_Material_Code",
        "оператор": "не_равно",
        "значения": ["СТ 00 60"],
    },
    "заводское_изготовление": {
        "параметр": "RUS_ConstructionMethod",
        "оператор": "равно",
        "значения": ["Precast"],
    },
}


_ATTR_SUFFIX_RE = re.compile(r"\s*\*+\s*$")
_STOREY_PREFIX_RE = re.compile(r"^([A-Za-zА-Яа-я]{1,6}\d{1,6})[_\-\s]+(.+)$")
# Невидимые управляющие символы, которые некоторые CAD-системы добавляют в
# имена этажей (LTR/RTL-марки, BOM). Из-за них префикс этажа не распознавался.
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
# Префикс номера объекта (корпуса) и подобъекта (секции) в имени этажа.
_OBJECT_PREFIX_RE = re.compile(r"^[КK]")
_OBJECT_SUB_PREFIX_RE = re.compile(r"^[СC]")
_CONCRETE_GRADE_RE = re.compile(r"[BВ]\s?(\d{1,3}(?:[.,]\d+)?)", re.IGNORECASE)
_STEEL_GRADE_RE = re.compile(
    r"\b([AАCС]\s?\d{3}(?:[.,]\d+)?(?:\s?[CС])?(?:-\d+)?)\b", re.IGNORECASE
)
# Марка по водонепроницаемости: латинская W (W6, W 8). Кириллическая «В»
# совпадает по начертанию с классом бетона (В30), поэтому она учитывается
# только при явном упоминании водонепроницаемости в тексте.
_WATER_RESIST_LATIN_RE = re.compile(
    r"(?<![A-Za-zА-Яа-я])W\s?(\d{1,3}(?:[.,]\d+)?)", re.IGNORECASE
)
_WATER_RESIST_CYRILLIC_RE = re.compile(
    r"(?<![A-Za-zА-Яа-я])В\s?(\d{1,3}(?:[.,]\d+)?)", re.IGNORECASE
)
# Марка по морозостойкости: F150 (встречается и кириллическая «Ф»).
_FREEZE_DURABILITY_RE = re.compile(
    r"(?<![A-Za-zА-Яа-я])[FФ]\s?(\d{1,3}(?:[.,]\d+)?)", re.IGNORECASE
)


@dataclass(frozen=True)
class RequiredAttribute:
    """Один требуемый параметр элемента ЦИМ."""

    name: str                 # нормализованное имя колонки (RUS_*)
    raw_name: str             # имя как в справочнике (может содержать «*»)
    characteristic: str       # характеристика элемента
    data_type: str            # тип данных
    unit: Optional[str]       # единица измерения
    example: str              # пример значения
    set_name: str             # набор атрибутов (RusSet_*)
    section: str              # раздел набора
    number: Optional[int]     # № в справочнике
    condition: str = "общие"  # блок условий: общие / железобетон / сталь / ...
    condition_param: Optional[str] = None    # параметр условия (RUS_*)
    condition_operator: str = "всегда"       # оператор условия
    condition_values: Tuple[str, ...] = ()   # значения условия


@dataclass
class Requirement:
    """Требования к одному виду элемента ЦИМ."""

    code: str
    ifc_class: str
    element: str
    section: str
    object_kind: str
    mssk_codes: List[str] = field(default_factory=list)
    attributes: List[RequiredAttribute] = field(default_factory=list)
    sets: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def attribute_names(self) -> List[str]:
        """Уникальные нормализованные имена требуемых параметров."""
        result: List[str] = []
        for attr in self.attributes:
            if attr.name not in result:
                result.append(attr.name)
        return result

    @property
    def ifc_classes(self) -> List[str]:
        """IFC-классы требования (в справочнике бывает «A / B»)."""
        return [item.strip() for item in self.ifc_class.split("/") if item.strip()]

    def attribute(self, name: str) -> Optional[RequiredAttribute]:
        for attr in self.attributes:
            if attr.name == name:
                return attr
        return None


def normalize_attribute_name(name: Optional[str]) -> str:
    """Нормализовать имя атрибута: убрать пробелы и звёздочки-маркеры."""
    if not name:
        return ""
    return _ATTR_SUFFIX_RE.sub("", str(name)).strip()


def _condition_from_note(note: Any) -> str:
    """Блок условий по тексту примечания (справочник rev5.0 без поля «условие»)."""
    text = str(note or "").lower()
    if "заводск" in text:
        return "заводское_изготовление"
    if "кроме" in text and "ст 00 60" in text:
        return "кроме_стали"
    if "ст 00 60" in text:
        return "сталь"
    if "ст 00 15" in text:
        return "железобетон"
    return "общие"


def _parse_requirement(code: str, payload: Dict[str, Any]) -> Requirement:
    meta = payload.get("метаданные") or {}
    # Правила блоков условий: «железобетон» → {параметр, оператор, значения}.
    rules = {
        str(name): block.get("условие") or {}
        for name, block in (payload.get("блоки_по_условиям") or {}).items()
        if isinstance(block, dict)
    }
    attributes: List[RequiredAttribute] = []
    sets: List[Dict[str, Any]] = []
    set_attributes: Dict[str, List[str]] = {}
    for attribute_set in payload.get("наборы_атрибутов") or []:
        set_name = str(attribute_set.get("набор") or "")
        section = str(attribute_set.get("раздел") or "")
        sets.append({"name": set_name, "section": section})
        for attr in attribute_set.get("атрибуты") or []:
            raw_name = str(attr.get("наименование_атрибута") or "")
            name = normalize_attribute_name(raw_name)
            if not name:
                continue
            condition = str(attr.get("условие") or _condition_from_note(attr.get("примечание")))
            rule = rules.get(condition) or _DEFAULT_CONDITIONS.get(condition) or {}
            attributes.append(
                RequiredAttribute(
                    name=name,
                    raw_name=raw_name,
                    characteristic=str(attr.get("характеристика_элемента") or ""),
                    data_type=str(attr.get("тип_данных") or ""),
                    unit=(str(attr["ед_изм"]) if attr.get("ед_изм") else None),
                    example=str(attr.get("пример") or ""),
                    set_name=set_name,
                    section=section,
                    number=attr.get("№"),
                    condition=condition,
                    condition_param=(
                        str(rule["параметр"]) if rule.get("параметр") else None
                    ),
                    condition_operator=str(rule.get("оператор") or "всегда"),
                    condition_values=tuple(
                        str(value) for value in rule.get("значения") or []
                    ),
                )
            )
            set_attributes.setdefault(set_name, []).append(name)
    # Набор требуется только там, где применим хотя бы один его параметр
    # (RusSet_Manufacture — только для изделий заводского изготовления).
    for item in sets:
        item["attributes"] = set_attributes.get(item["name"], [])
    return Requirement(
        code=str(meta.get("код") or code),
        ifc_class=str(meta.get("класс_IFC") or ""),
        element=str(meta.get("элемент") or ""),
        section=str(meta.get("раздел_ЦИМ") or ""),
        object_kind=str(meta.get("вид_объекта") or ""),
        mssk_codes=[str(item) for item in (meta.get("код_МССК") or [])],
        attributes=attributes,
        sets=sets,
    )


def load_requirements(path: Optional[str] = None) -> Dict[str, Requirement]:
    """Загрузить справочник требований.

    Args:
        path: необязательный путь к JSON. По умолчанию
            ``data/kr_cim_attributes_rev5.1.json``.

    Returns:
        Словарь ``{код_требований: Requirement}``.
    """
    requirements_path = Path(path) if path else DEFAULT_REQUIREMENTS_PATH
    with open(requirements_path, "r", encoding="utf-8") as stream:
        payload = json.load(stream)
    if not isinstance(payload, dict):
        raise ValueError("kr_cim_attributes_rev5.1.json должен содержать объект")

    result: Dict[str, Requirement] = {}
    for code, item in payload.items():
        if not isinstance(item, dict):
            continue
        requirement = _parse_requirement(code, item)
        if requirement.ifc_classes:
            result[requirement.code] = requirement
    return result


def group_by_ifc_class(
    requirements: Dict[str, Requirement]
) -> Dict[str, List[Requirement]]:
    """Сгруппировать требования по IFC-классу."""
    grouped: Dict[str, List[Requirement]] = {}
    for requirement in requirements.values():
        for ifc_class in requirement.ifc_classes:
            grouped.setdefault(ifc_class, []).append(requirement)
    for items in grouped.values():
        items.sort(key=lambda req: req.code)
    return grouped


def row_text(row: Dict[str, Any]) -> str:
    """Склеить текстовые поля элемента для эвристик выбора требований."""
    keys = (
        "Name",
        "ObjectType",
        "Description",
        "Материал",
        "Этаж",
        "PredefinedType",
        "Tag",
    )
    parts = []
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            parts.append(str(value))
    # Коды и наименования МССК из любых свойств (в разных моделях они могут
    # называться MGE_* или RUS_*).
    for key, value in row.items():
        if value in (None, ""):
            continue
        name = str(key)
        if name.endswith(
            (
                "::MGE_ElementCode",
                "::RUS_MSSK_Element_Code",
                "::MGE_Name",
                "::RUS_MSSK_Element_Name",
                "::RUS_Name",
            )
        ):
            parts.append(str(value))
    return " ".join(parts).lower()


def element_mssk_code(row: Dict[str, Any]) -> str:
    """Найти код элемента МССК в строке сырого дампа.

    Поддерживаются оба варианта имени свойства: ``MGE_ElementCode``
    (модели с наборами ``ExpCheck_*``) и ``RUS_MSSK_Element_Code``
    (модели с наборами ``RusSet_*``).
    """
    for key, value in row.items():
        if value in (None, ""):
            continue
        name = str(key)
        if name.endswith(("::MGE_ElementCode", "::RUS_MSSK_Element_Code")) or name in (
            "MGE_ElementCode",
            "RUS_MSSK_Element_Code",
        ):
            return str(value).strip()
    return ""


def element_set_names(row: Dict[str, Any]) -> set:
    """Наборы атрибутов (Pset), присутствующие у элемента в сыром дампе."""
    names = set()
    for key in row:
        name = str(key)
        if name.startswith("Свойство::"):
            parts = name.split("::")
            if len(parts) >= 3:
                names.add(parts[1])
    return names


def mssk_code_valid(code: str, requirement: Requirement) -> bool:
    """Соответствует ли код МССК элемента IFC-классу требования.

    Код сверяется со списком ``код_МССК`` требования (с учётом дочерних
    кодов: «ЭЛ 30 16 63 25 01» относится к «ЭЛ 30 16 63 25»).
    """
    normalized = code.replace(" ", "").upper()
    if not normalized:
        return False
    return any(
        normalized == allowed.replace(" ", "").upper()
        or normalized.startswith(allowed.replace(" ", "").upper())
        for allowed in requirement.mssk_codes
    )


@lru_cache(maxsize=1)
def _mssk_classes() -> Dict[str, Tuple[str, str]]:
    """Карта «код МССК → (наименование, IFC-класс)» по справочнику элементов."""
    try:
        with open(MSSK_ELEMENTS_PATH, "r", encoding="utf-8") as stream:
            categories = json.load(stream)
    except (OSError, ValueError):
        return {}
    if not isinstance(categories, list):
        return {}
    result: Dict[str, Tuple[str, str]] = {}
    for category in categories:
        if not isinstance(category, dict):
            continue
        for purpose in category.get("purposes") or []:
            if not isinstance(purpose, dict):
                continue
            for cls in purpose.get("classes") or []:
                if not isinstance(cls, dict):
                    continue
                for node in cls.get("subclasses") or [cls]:
                    if not isinstance(node, dict):
                        continue
                    code = str(node.get("code") or node.get("code_class") or "").strip()
                    if code:
                        result[code] = (
                            str(node.get("subclass_RU") or node.get("class_RU") or ""),
                            str(node.get("ifc_class") or ""),
                        )
    return result


def mssk_code_hint(code: str) -> str:
    """Описание кода МССК по справочнику: «Пилон, IfcColumn»."""
    classes = _mssk_classes()
    title, ifc_class = classes.get(code.strip(), ("", ""))
    if not title:
        normalized = code.replace(" ", "").upper()
        for known, value in classes.items():
            if normalized.startswith(known.replace(" ", "").upper()):
                title, ifc_class = value
                break
    if not title and not ifc_class:
        return "код не найден в справочнике МССК"
    return ", ".join(item for item in (title, ifc_class) if item)


# Правила «наименование подкласса МССК → вид конструкции». Порядок важен:
# более специфичные правила идут раньше (площадка — до перекрытия, свая — до
# фундамента, парапет — до стены).
_MSSK_TITLE_RULES: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"свая[^.]*(бур|набивн)"), "pile_bored"),
    (re.compile(r"\bсвая|\bшпунт"), "pile_driven"),
    (
        re.compile(
            r"фундаментная плита|ростверк плитный|подливка фундамента|"
            r"бетонная подготовка|отмостка|фундаментный блок|кесонный фундамент|"
            r"фундамент (ленточный|столбчатый)|фундаментная балка|"
            r"стакан опорный|плита перекрытия фундамента|\bприямок"
        ),
        "foundation_slab",
    ),
    (re.compile(r"лестничн\w* площадк|горизонтальная площадка (пандуса|рампы)"), "stair"),
    (
        re.compile(
            r"лестничн\w* марш|\bлестница|лестница-трап|\bкосоур|"
            r"пандус|\bрампа|подъем (пандуса|рампы)"
        ),
        "stair",
    ),
    (
        re.compile(
            r"плита перекрытия|\bперекрытие|плита (балкона|лоджии|козырька)|"
            r"ортотропная плита"
        ),
        "slab",
    ),
    (re.compile(r"парапет"), "parapet"),
    (re.compile(r"термовкладыш"), "thermoliner"),
    (re.compile(r"деформационный шов|шов стыка"), "seam"),
    (re.compile(r"гидроизоляц|теплоизоляц|пароизоляц|\bизоляция"), "insulation"),
    (re.compile(r"засыпка|\bнасыпь|грунтовая подушка"), "backfill"),
    (re.compile(r"колонн|пилон|пилястр|капитель|база колонны|фахверк"), "column"),
    (
        re.compile(
            r"балка|ригель|перемычка|\bпояс\b|подкрановая|\bрельс|монорельс|"
            r"оголовок опоры|подферменник"
        ),
        "beam",
    ),
    (re.compile(r"стеновая панель|блок угловой стеновых панелей"), "precast_panel"),
    (re.compile(r"шахт\w* лифт"), "precast_shaft"),
    (re.compile(r"вентиляционный блок|вентблок"), "precast_vent"),
    (re.compile(r"инженерных коммуникаций"), "precast_engineering"),
    (re.compile(r"сантехкабин"), "precast_bathroom"),
    (re.compile(r"\bстена|\bперегородка|\bстенка|открылок"), "wall"),
)


def _kind_from_mssk_title(title: str) -> Optional[str]:
    """Вид конструкции по наименованию подкласса МССК."""
    text = title.strip().lower()
    if not text:
        return None
    for pattern, kind in _MSSK_TITLE_RULES:
        if pattern.search(text):
            return kind
    return None


@lru_cache(maxsize=1)
def mssk_kinds() -> Dict[str, str]:
    """Карта «код МССК → вид конструкции» по справочнику элементов МССК."""
    kinds: Dict[str, str] = {}
    for code, (title, _ifc_class) in _mssk_classes().items():
        kind = _kind_from_mssk_title(title)
        if kind:
            kinds[code] = kind
    return kinds


def attribute_applies(attribute: RequiredAttribute, values: Dict[str, Any]) -> bool:
    """Применим ли параметр к элементу по условию справочника.

    Условие берётся из ``блоки_по_условиям`` rev5.1: параметр, оператор и
    значения (код материала МССК или способ возведения). Например, класс
    бетона требуется только для железобетона, а стандарт и заводской номер —
    только при ``RUS_ConstructionMethod = Precast``.

    Args:
        attribute: требуемый параметр.
        values: уже сопоставленные значения параметров элемента (``RUS_*``).
    """
    if not attribute.condition_param:
        return True
    value = str(values.get(attribute.condition_param) or "").strip()
    if not value:
        # Значение условия неизвестно (например, не заполнен код материала):
        # параметр пока не требуем, иначе получилась бы ложная рекомендация
        # (класс бетона у стальной балки). Пользователь сначала заполнит код
        # материала, и следующий прогон проверит остальное.
        return False
    normalized = value.replace(" ", "").casefold()
    allowed = {
        str(item).replace(" ", "").casefold() for item in attribute.condition_values
    }
    if attribute.condition_operator == "не_равно":
        return normalized not in allowed
    return normalized in allowed


def _tokenize(text: str) -> List[str]:
    return [token for token in re.split(r"[^0-9a-zа-яё]+", text.lower()) if token]


def _score_requirement(row: Dict[str, Any], requirement: Requirement) -> float:
    """Эвристическая оценка соответствия элемента требованиям."""
    score = 0.0

    # Код МССК — самый надёжный признак.
    code = element_mssk_code(row)
    if code:
        normalized_code = code.replace(" ", "").upper()
        if any(
            normalized_code == mssk.replace(" ", "").upper()
            for mssk in requirement.mssk_codes
        ):
            score += 100.0
        elif any(
            normalized_code.startswith(mssk.replace(" ", "").upper())
            for mssk in requirement.mssk_codes
        ):
            score += 40.0

    text = row_text(row)
    element_tokens = _tokenize(requirement.element)
    if element_tokens:
        hits = sum(1 for token in element_tokens if token in text)
        score += 10.0 * hits / len(element_tokens)

    # Уточнение по PredefinedType для плит.
    predefined = str(row.get("PredefinedType") or "").upper()
    element_lower = requirement.element.lower()
    # Точное наименование элемента в тексте — сильный признак (например,
    # «Лестничный марш», «Фундаментная плита»).
    if element_lower and element_lower in text:
        score += 30.0
    if "фундамент" in element_lower and predefined in ("BASESLAB", "FOUNDATION"):
        score += 25.0
    if "перекрыт" in element_lower and predefined in ("FLOOR", "ROOF", "LANDING"):
        score += 25.0
    if "фундамент" in element_lower and any(
        word in text
        for word in (
            "фундамент",
            "ростверк",
            "подготовк",
            "foundation",
            "raft",
            "base slab",
            "baseslab",
        )
    ):
        score += 30.0
    if "перекрыт" in element_lower and any(
        word in text
        for word in ("перекрыт", "покрыт", "floor", "roof", "ceiling")
    ):
        score += 20.0

    return score


def select_requirement(
    row: Dict[str, Any],
    candidates: List[Requirement],
) -> Requirement:
    """Выбрать требования для элемента из нескольких вариантов одного класса.

    Если для IFC-класса есть только одни требования — возвращаются они.
    Иначе используется эвристика по коду МССК, ``PredefinedType`` и
    наименованию. При полном отсутствии признаков — первые требования.
    """
    if not candidates:
        raise ValueError("Не переданы требования для выбора")
    if len(candidates) == 1:
        return candidates[0]

    scored = sorted(
        ((_score_requirement(row, requirement), requirement) for requirement in candidates),
        key=lambda item: item[0],
        reverse=True,
    )
    best_score, best = scored[0]
    if best_score > 0:
        return best
    return candidates[0]


def storey_parts(row: Dict[str, Any]) -> Dict[str, str]:
    """Разобрать этаж на номер объекта, подобъекта и уровень.

    В разных моделях префикс этажа обозначает либо корпус (``К01``), либо
    секцию (``С01``). Поэтому префикс раскладывается по смыслу:

    * ``К01_1_этаж_основной`` → ``{"object": "К01",
      "object_sub": "", "level": "1_этаж_основной"}``;
    * ``С02_1_этаж_основной`` → ``{"object": "",
      "object_sub": "С02", "level": "1_этаж_основной"}``.

    Невидимые управляющие символы (LTR/RTL-марки, BOM) удаляются: некоторые
    CAD-системы добавляют их в начало имени этажа.
    """
    storey = _INVISIBLE_RE.sub("", str(row.get("Этаж") or "")).strip()
    if not storey:
        return {"object": "", "object_sub": "", "level": ""}
    match = _STOREY_PREFIX_RE.match(storey)
    if match:
        prefix = match.group(1).strip()
        level = match.group(2).strip()
        if _OBJECT_PREFIX_RE.match(prefix):
            return {"object": prefix, "object_sub": "", "level": level}
        if _OBJECT_SUB_PREFIX_RE.match(prefix):
            return {"object": "", "object_sub": prefix, "level": level}
        # Неизвестный префикс — сохраняем прежнее поведение (подобъект).
        return {"object": "", "object_sub": prefix, "level": level}
    return {"object": "", "object_sub": "", "level": storey}


def extract_concrete_grade(value: Any) -> str:
    """Извлечь класс бетона (B30, В25) из строки."""
    if value in (None, ""):
        return ""
    match = _CONCRETE_GRADE_RE.search(str(value))
    return match.group(1).replace(",", ".") if match else ""


def extract_steel_grade(value: Any) -> str:
    """Извлечь класс арматурной стали (А500С, A400) из строки."""
    if value in (None, ""):
        return ""
    match = _STEEL_GRADE_RE.search(str(value))
    return re.sub(r"\s+", "", match.group(1)) if match else ""


def _canonical_grade(prefix: str, number: str) -> str:
    """Привести марку к каноническому виду: ``W6``, ``F150``."""
    try:
        numeric = float(str(number).replace(",", "."))
    except (TypeError, ValueError):
        return ""
    if numeric == int(numeric):
        return f"{prefix}{int(numeric)}"
    return f"{prefix}{numeric}"


def extract_water_resist(value: Any) -> str:
    """Извлечь марку по водонепроницаемости (W4, W6) из строки."""
    if value in (None, ""):
        return ""
    text = str(value)
    match = _WATER_RESIST_LATIN_RE.search(text)
    if not match and "водонепрониц" in text.lower():
        match = _WATER_RESIST_CYRILLIC_RE.search(text)
    return _canonical_grade("W", match.group(1)) if match else ""


def extract_freeze_durability(value: Any) -> str:
    """Извлечь марку по морозостойкости (F75, F150) из строки."""
    if value in (None, ""):
        return ""
    match = _FREEZE_DURABILITY_RE.search(str(value))
    return _canonical_grade("F", match.group(1)) if match else ""


def first_number(value: Any) -> Any:
    """Вернуть первое число из строки (или исходное значение)."""
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        return value
    match = re.search(r"-?\d+(?:[.,]\d+)?", str(value))
    if not match:
        return value
    number = match.group(0).replace(",", ".")
    try:
        return float(number)
    except ValueError:
        return value


def iter_required_attributes(
    requirements: Iterable[Requirement],
) -> List[RequiredAttribute]:
    """Уникальные требуемые атрибуты по списку требований (в порядке появления)."""
    result: List[RequiredAttribute] = []
    seen = set()
    for requirement in requirements:
        for attr in requirement.attributes:
            if attr.name in seen:
                continue
            seen.add(attr.name)
            result.append(attr)
    return result


if __name__ == "__main__":  # самопроверка: python -m src.services.check_model.requirements
    _wall = load_requirements()["В.1"]
    _strength = _wall.attribute("RUS_StrengthClass")
    _standard = _wall.attribute("RUS_Standard")
    _material = _wall.attribute("RUS_MSSK_Material_Code")
    _concrete = {"RUS_MSSK_Material_Code": "СТ 00 15 01", "RUS_ConstructionMethod": "In-situ"}
    _steel = {"RUS_MSSK_Material_Code": "СТ 00 60", "RUS_ConstructionMethod": "in-situ"}
    _precast = {"RUS_MSSK_Material_Code": "СТ 00 15", "RUS_ConstructionMethod": "precast"}
    assert attribute_applies(_material, {})
    assert attribute_applies(_strength, _concrete)
    assert not attribute_applies(_strength, _steel)
    assert not attribute_applies(_strength, {})
    assert not attribute_applies(_standard, _concrete)
    assert attribute_applies(_standard, _precast)
    assert _wall.sets[-1]["name"] == "RusSet_Manufacture"
    assert _wall.sets[-1]["attributes"] == ["RUS_SerialNumber"]
    print("requirements.py: ok")

