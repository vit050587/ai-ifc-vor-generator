"""Пайплайн проверки ЦИМ модели.

На вход подаётся каталог сессии, в котором уже сформирован сырой дамп IFC
(``IFC_исходные_параметры.json``). Пайплайн:

1. читает требования КР из ``data/kr_cim_attributes_rev5.1.json``;
2. для каждого IFC-класса выбирает набор требований;
3. сопоставляет требуемые параметры с колонками модели детерминированными
   правилами;
4. дополняет каждый элемент требуемыми параметрами (``RUS_*``) и проверяет
   их заполненность и качество значений;
5. сверяет класс IFC железобетонных стен и колонн с геометрией сечения;
6. сохраняет результат и отчёт в каталог сессии.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pandas as pd

from src.core.logger import setup_logger

from .mapping import (
    MappingEntry,
    apply_mapping,
    deterministic_mapping,
    model_columns,
)
from .requirements import (
    Requirement,
    attribute_applies,
    element_mssk_code,
    element_set_names,
    group_by_ifc_class,
    iter_required_attributes,
    load_requirements,
    mssk_code_hint,
    mssk_code_valid,
    row_text,
    select_requirement,
)
from .values import value_issue
from .summary import build_summary
from .section import LABELS, check as check_section

logger = setup_logger(__name__)

RAW_DUMP_JSON = "IFC_исходные_параметры.json"
CHECK_MODEL_RESULT_JSON = "Проверка_ЦИМ_модели.json"
CHECK_MODEL_RESULT_XLSX = "Проверка_ЦИМ_модели.xlsx"
CHECK_MODEL_REPORT_JSON = "Проверка_ЦИМ_модели_отчет.json"

# Фактические IFC-классы, которые наследуются от классов из справочника.
# Проектировщики выгружают как «обычные», так и *StandardCase/*ElementedCase
# варианты, поэтому все они приводятся к классу требований.
_CLASS_ALIASES = {
    "IfcWallStandardCase": "IfcWall",
    "IfcWallElementedCase": "IfcWall",
    "IfcSlabStandardCase": "IfcSlab",
    "IfcSlabElementedCase": "IfcSlab",
    "IfcOpeningStandardCase": "IfcOpeningElement",
    "IfcColumnStandardCase": "IfcColumn",
}

# Классы-«заглушки», которые проектировщики часто используют вместо
# типизированных элементов (например, лестничный марш как
# IfcBuildingElementProxy). Для них требования определяются по коду МССК или
# точному наименованию элемента из справочника.
_PROXY_CLASSES = {"IfcBuildingElementProxy"}

# Параметры заводского изготовления: замечания по ним показываются в
# рекомендациях, но не влияют на вывод о соответствии модели.
ADVISORY_ATTRIBUTES = frozenset({"RUS_Standard", "RUS_SerialNumber"})

# Ожидаемые класс IFC и код МССК для вида конструкции по геометрии сечения.
_KIND_TARGET = {
    "wall": ("IfcWall", "ЭЛ 30 10 15"),
    "column": ("IfcColumn", "ЭЛ 30 16 40"),
    "pylon": ("IfcColumn", "ЭЛ 30 16 50"),
}

# Видовые слова в наименованиях: пилон проверяется раньше колонны, потому что
# «пилон» не содержит «колонн», но порядок всё равно фиксирован.
_KIND_WORDS = (
    ("pylon", ("пилон", "пилястр")),
    ("column", ("колонн", "капител")),
    ("wall", ("стена", "стенк", "перегородк")),
)
_KIND_PLURAL = {"wall": "стены", "column": "колонны", "pylon": "пилоны"}


def _mssk_kind(code: str) -> Optional[str]:
    """Вид конструкции по коду МССК (пилон отличается от колонны)."""
    text = mssk_code_hint(code).lower()
    for kind, words in _KIND_WORDS:
        if any(word in text for word in words):
            return kind
    return None


def _text_kind(text: str) -> Optional[str]:
    """Вид конструкции по наименованию элемента (``None`` — не определить)."""
    lowered = str(text or "").lower()
    for kind, words in _KIND_WORDS:
        if any(word in lowered for word in words):
            return kind
    return None


def _section_attribute_issues(
    row: Dict[str, Any], values: Dict[str, Any], kind: str
) -> Dict[str, str]:
    """Атрибуты элемента, которые расходятся с видом по геометрии сечения.

    Returns:
        Карта «атрибут → что сделать»: ``IfcClass`` (класс IFC не тот),
        ``RUS_MSSK_Element_Code`` и ``RUS_MSSK_Element_Name`` (код/наименование
        элемента МССК другого вида или не заполнены), ``RUS_Name``
        (наименование прямо называет другой вид конструкции).
    """
    expected_class, expected_code = _KIND_TARGET[kind]
    expected_name = LABELS[kind]
    issues = {
        "IfcClass": f"{row.get('IfcClass') or '—'} → {expected_class}",
    }
    code = str(values.get("RUS_MSSK_Element_Code") or "").strip()
    if not code:
        issues["RUS_MSSK_Element_Code"] = f"заполнить {expected_code}"
    elif _mssk_kind(code) != kind:
        issues["RUS_MSSK_Element_Code"] = (
            f"{code} ({mssk_code_hint(code)}) → {expected_code}"
        )
    mssk_name = str(values.get("RUS_MSSK_Element_Name") or "").strip()
    if not mssk_name:
        issues["RUS_MSSK_Element_Name"] = f"заполнить «{expected_name}»"
    elif _text_kind(mssk_name) != kind:
        issues["RUS_MSSK_Element_Name"] = f"«{mssk_name}» → «{expected_name}»"
    name = str(values.get("RUS_Name") or "").strip()
    if name and _text_kind(name) not in (None, kind):
        issues["RUS_Name"] = f"«{name}» → содержит «{expected_name}»"
    return issues

ProgressCallback = Callable[[int, str], None]


def _bbox_row(
    row: Dict[str, Any], bbox_by_element: Dict[Any, Dict[str, Any]]
) -> Dict[str, Any]:
    """Строка элемента вместе с габаритами bbox (в отчётных колонках их нет)."""
    bbox = bbox_by_element.get((row.get("Файл"), row.get("GlobalId"))) or {}
    return {**row, **bbox}


def _geometry_kind(
    values: Dict[str, Any], check: Optional[Dict[str, Any]]
) -> Optional[str]:
    """Вид железобетонного элемента по геометрии сечения (``None`` — не определить).

    Расхождение IFC-класса с геометрией разбирает проверка 5.3, поэтому в
    проверке кода МССК такие элементы не учитываются.
    """
    material = str(values.get("RUS_MSSK_Material_Code") or "")
    if not material.replace(" ", "").upper().startswith("СТ0015"):
        return None
    if not check or check.get("status") != "conflict":
        return None
    return "column" if check["candidates"][0] in ("column", "pylon") else "wall"


def _target_mssk_code(requirement: Requirement) -> str:
    """Код МССК требования с названием элемента: «ЭЛ 30 10 15» для стены."""
    element = requirement.element.strip().casefold()
    for allowed in requirement.mssk_codes:
        if mssk_code_hint(allowed).split(",")[0].strip().casefold() == element:
            return allowed
    return requirement.mssk_codes[0] if requirement.mssk_codes else ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _requirement_class(ifc_class: str, grouped: Dict[str, List[Requirement]]) -> Optional[str]:
    """Определить класс требований с учётом наследников IFC."""
    if ifc_class in grouped:
        return ifc_class
    alias = _CLASS_ALIASES.get(ifc_class)
    if alias and alias in grouped:
        return alias
    return None


def _infer_proxy_requirement(
    row: Dict[str, Any],
    requirements: Dict[str, Requirement],
) -> Optional[Requirement]:
    """Определить требования для класса-заглушки по коду МССК или наименованию.

    Используется только для ``IfcBuildingElementProxy``: такие элементы
    не имеют собственного набора требований, но могут быть лестничным маршем,
    стеной и т. п. Сопоставление консервативное — точный код МССК или полное
    наименование элемента из справочника в тексте элемента. Догадки по
    отдельным словам не принимаются, чтобы не подменить один тип другим.
    """
    text = row_text(row)
    code = element_mssk_code(row).replace(" ", "").upper()
    best: Optional[Requirement] = None
    best_score = 0.0
    for requirement in requirements.values():
        score = 0.0
        if code:
            for mssk in requirement.mssk_codes:
                normalized = mssk.replace(" ", "").upper()
                if code == normalized:
                    score = max(score, 100.0)
                elif code.startswith(normalized):
                    score = max(score, 40.0)
        element = requirement.element.strip().lower()
        if element and element in text:
            score = max(score, 50.0)
        if score > best_score:
            best_score = score
            best = requirement
    return best if best_score >= 50.0 else None


def _read_raw_dump(session_dir: Path) -> List[Dict[str, Any]]:
    path = session_dir / RAW_DUMP_JSON
    if not path.is_file():
        raise RuntimeError(
            f"Не найден сырой дамп IFC: {RAW_DUMP_JSON}. "
            "Сначала выполните выгрузку параметров элементов."
        )
    with open(path, "r", encoding="utf-8") as stream:
        rows = json.load(stream)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError(f"Файл {RAW_DUMP_JSON} должен содержать массив объектов")
    return rows


def _write_json(path: Path, payload: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2, default=str)
    os.replace(temporary, path)


def _write_xlsx(
    path: Path,
    rows: List[Dict[str, Any]],
    columns: List[str],
    *,
    report: Optional[Dict[str, Any]] = None,
) -> None:
    full_rows = [{column: row.get(column, "") for column in columns} for row in rows]
    frame = pd.DataFrame(full_rows, columns=columns)
    if not frame.empty:
        frame = frame.fillna("")
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        frame.to_excel(writer, sheet_name="Проверка_ЦИМ", index=False)
        if report is not None:
            _write_summary_sheets(writer.book, report)
            # «Итог» и «Рекомендации» — первыми: пользователь открывает их
            # сразу, подробные листы остаются следом.
            for title, position in (("Итог", 0), ("Рекомендации", 1)):
                index = writer.book.sheetnames.index(title)
                writer.book.move_sheet(title, offset=position - index)


def _write_summary_sheets(book, report: Dict[str, Any]) -> None:
    """Листы «Итог» и «Рекомендации» — понятный отчёт для пользователя."""
    from openpyxl.styles import Alignment

    summary = book.create_sheet("Итог")
    summary.append(["Проверка ЦИМ модели (КР)"])
    summary.append(["Источник требований", report.get("requirements_source", "")])
    summary.append(["Вывод", report.get("verdict_text", "")])
    # Вывод — многострочный: без переноса Excel покажет его одной строкой.
    summary.cell(row=summary.max_row, column=2).alignment = Alignment(
        wrap_text=True, vertical="top"
    )
    summary.append(["Элементов в моделях", report.get("elements_total", 0)])
    summary.append(["Проверено элементов", report.get("elements_checked", 0)])
    summary.append(["Вне области проверки (элементов)", report.get("elements_skipped", 0)])
    summary.append(["Требуемых значений", report.get("required_values", 0)])
    summary.append(["Заполнено значений", report.get("filled_values", 0)])
    summary.append(["Не заполнено значений", report.get("empty_values", 0)])
    summary.append(["Некорректных значений", report.get("invalid_values", 0)])
    summary.append(["Рекомендательных замечаний (не влияют на вывод)", report.get("advisory_values", 0)])
    summary.append(["Замечаний по наборам атрибутов", len(report.get("set_issues") or [])])
    summary.append(["Замечаний по коду МССК", len(report.get("mssk_issues") or [])])
    summary.append([
        "Замечаний по классу IFC (геометрия сечения)",
        len(report.get("class_issues") or []),
    ])
    for name, count in (report.get("skipped_classes") or {}).items():
        summary.append([f"Класс вне требований КР: {name}", count])
    for item in report.get("source_files") or []:
        summary.append([f"Файл: {item.get('name')}", item.get("elements", 0)])
    summary.column_dimensions["A"].width = 46
    summary.column_dimensions["B"].width = 90

    rec = book.create_sheet("Рекомендации")
    rec.append([
        "Проверка", "Класс IFC", "Требования", "Элемент ЦИМ", "Параметр / набор",
        "Характеристика", "Ед. изм.", "Замечаний", "Проверено",
        "Примеры элементов", "Рекомендация",
    ])
    for item in report.get("recommendations") or []:
        rec.append([
            item.get("check", ""),
            item.get("ifc_class", ""),
            item.get("code", ""),
            item.get("element", ""),
            item.get("parameter", ""),
            item.get("characteristic", ""),
            item.get("unit") or "",
            item.get("missing", 0),
            item.get("applicable", 0),
            ", ".join(
                (example.get("name") or example.get("guid") or "")
                + (
                    f" ({example['guid']})"
                    if example.get("name") and example.get("guid")
                    else ""
                )
                + (f" = {example['value']}" if example.get("value") is not None else "")
                for example in item.get("examples") or []
            ),
            item.get("recommendation", ""),
        ])
    for key, width in (
        ("A", 20), ("B", 22), ("C", 12), ("D", 24), ("E", 32), ("F", 32),
        ("G", 10), ("H", 14), ("I", 12), ("J", 60), ("K", 90),
    ):
        rec.column_dimensions[key].width = width
    rec.freeze_panes = "A2"
    rec.auto_filter.ref = rec.dimensions


def _count_filled(
    requirement: Requirement,
    values_by_row: List[Dict[str, Any]],
) -> tuple[Dict[str, int], Dict[str, int]]:
    """Посчитать заполненные значения и число применимых элементов.

    Возвращает ``(filled, applicable)``: сколько элементов имеют значение и
    сколько элементов параметр вообще требуется (условия справочника
    ограничивают часть параметров по коду материала и способу возведения).
    """
    filled: Dict[str, int] = {}
    applicable: Dict[str, int] = {}
    for attribute in requirement.attributes:
        total = 0
        count = 0
        for values in values_by_row:
            if not attribute_applies(attribute, values):
                continue
            total += 1
            if values.get(attribute.name) not in (None, ""):
                count += 1
        filled[attribute.name] = count
        applicable[attribute.name] = total
    return filled, applicable


def run_check_model(
    session_dir: str,
    *,
    progress: Optional[ProgressCallback] = None,
    class_totals: Optional[Dict[str, int]] = None,
    source_files: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Выполнить проверку ЦИМ модели в каталоге сессии.

    Args:
        session_dir: каталог сессии с ``IFC_исходные_параметры.json``.
        progress: необязательный callback ``(percent, message)``.
        class_totals: необязательная карта «IFC-класс → количество элементов
            этого класса в файле IFC» (считается по открытой модели до
            выгрузки дампа). Если не передана, количество берётся из сырого
            дампа. Нужна, чтобы в отчёте показать «проверено X из Y».
        source_files: необязательная карта «имя файла → элементов в дампе».
            По умолчанию берётся из колонки ``Файл`` сырого дампа.

    Returns:
        Отчёт о проверке (он же сохраняется в
        ``Проверка_ЦИМ_модели_отчет.json``).
    """
    session_path = Path(session_dir)
    session_path.mkdir(parents=True, exist_ok=True)

    def report_progress(percent: int, message: str) -> None:
        if progress:
            try:
                progress(max(0, min(100, percent)), message)
            except Exception:
                logger.debug("Ошибка callback прогресса", exc_info=True)

    report_progress(45, "Чтение параметров элементов IFC...")
    # Габариты bbox — служебные колонки дампа, в отчёт они не нужны, но
    # проверке сечения (5.3) нужен запасной источник размеров.
    dump_rows = _read_raw_dump(session_path)
    raw_rows = [
        {key: value for key, value in row.items() if "bbox" not in str(key).casefold()}
        for row in dump_rows
    ]
    bbox_by_element = {
        (row.get("Файл"), row.get("GlobalId")): {
            key: value for key, value in row.items() if "bbox" in str(key).casefold()
        }
        for row in dump_rows
    }

    requirements = load_requirements()
    grouped = group_by_ifc_class(requirements)
    required_attributes = iter_required_attributes(requirements.values())

    # 1. Распределяем элементы по наборам требований.
    report_progress(50, "Определение требований по IFC-классам...")
    groups: Dict[str, Dict[str, Any]] = {}
    skipped_classes: Dict[str, int] = {}
    dump_class_counts: Dict[str, int] = {}
    for row in raw_rows:
        ifc_class = str(row.get("IfcClass") or "")
        if ifc_class in _PROXY_CLASSES:
            # Класс-заглушка: требования определяются по коду МССК/названию
            # (в т.ч. В.15, где IfcBuildingElementProxy указан вторым классом).
            requirement = _infer_proxy_requirement(row, requirements)
            if requirement is None:
                skipped_classes[ifc_class] = skipped_classes.get(ifc_class, 0) + 1
                continue
        else:
            requirement_class = _requirement_class(ifc_class, grouped)
            if requirement_class:
                requirement = select_requirement(row, grouped[requirement_class])
            else:
                skipped_classes[ifc_class or "—"] = (
                    skipped_classes.get(ifc_class or "—", 0) + 1
                )
                continue
        dump_class_counts[requirement.ifc_class] = (
            dump_class_counts.get(requirement.ifc_class, 0) + 1
        )
        group = groups.setdefault(
            requirement.code,
            {
                "requirement": requirement,
                "rows": [],
            },
        )
        group["rows"].append(row)

    total_groups = max(1, len(groups))
    mappings: Dict[str, Dict[str, MappingEntry]] = {}
    values_by_code: Dict[str, List[Dict[str, Any]]] = {}

    # 2. Строим карту параметров и заполняем значения.
    for index, (code, group) in enumerate(sorted(groups.items()), start=1):
        requirement: Requirement = group["requirement"]
        rows: List[Dict[str, Any]] = group["rows"]
        report_progress(
            50 + int(35 * (index - 1) / total_groups),
            f"Сопоставление параметров: {requirement.ifc_class} / {code} "
            f"({requirement.element})...",
        )

        columns = model_columns(rows, exclude=requirement.attribute_names)
        mappings[code] = deterministic_mapping(requirement, columns)
        values_by_code[code] = [
            apply_mapping(requirement, mappings[code], row) for row in rows
        ]

    # 3. Формируем итоговые строки.
    report_progress(86, "Формирование результата проверки...")
    required_names = [attribute.name for attribute in required_attributes]
    result_rows: List[Dict[str, Any]] = []
    class_stats: Dict[str, Dict[str, Any]] = {}
    requirement_by_class: Dict[str, Requirement] = {}

    for code, group in sorted(groups.items()):
        requirement: Requirement = group["requirement"]
        rows: List[Dict[str, Any]] = group["rows"]
        values_by_row = values_by_code.get(code, [])
        filled, applicable = _count_filled(requirement, values_by_row)

        class_key = requirement.ifc_class
        requirement_by_class[class_key] = requirement
        stats = class_stats.setdefault(
            class_key,
            {
                "ifc_class": requirement.ifc_class,
                "elements": 0,
                "requirements": {},
            },
        )
        stats["elements"] += len(rows)
        stats["requirements"][code] = {
            "code": code,
            "element": requirement.element,
            "section": requirement.section,
            "elements": len(rows),
            "attributes": requirement.attribute_names,
            "filled": filled,
            "applicable": applicable,
            "missing": {
                name: applicable[name] - count for name, count in filled.items()
            },
        }

        for row, values in zip(rows, values_by_row):
            result_row = dict(row)
            result_row["Код_требований_ЦИМ"] = code
            result_row["Элемент_ЦИМ"] = requirement.element
            result_row["Статус_проверки"] = "проверено"
            for name in required_names:
                result_row.setdefault(name, "")
            result_row.update(values)
            from ..ifc_quantities import resolve_volume
            checked_volume = resolve_volume(row)
            result_row['ТСН::Статус_объёма'] = checked_volume.status
            result_row['ТСН::Обоснование_объёма'] = checked_volume.source
            result_rows.append(result_row)

    # Всего элементов каждого IFC-класса в файле: точное значение из открытой
    # модели (``class_totals``), иначе — количество строк класса в сыром дампе.
    # Позволяет показать в интерфейсе «проверено X из Y».
    for class_key, stats in class_stats.items():
        total = None
        if class_totals:
            total = sum(
                int(class_totals.get(item, 0))
                for item in requirement_by_class[class_key].ifc_classes
            ) or None
        if total is None:
            total = dump_class_counts.get(class_key, stats["elements"])
        # Проверенных не может быть больше, чем есть в файле (страховка от
        # расхождений между моделью и дампом).
        stats["elements_total"] = max(int(total), int(stats["elements"]))
        for requirement_stats in stats["requirements"].values():
            requirement_stats["elements_total"] = stats["elements_total"]

    # 4. Колонки результата: исходные (по проверяемым элементам) + служебные
    #    + все требуемые параметры справочника.
    base_columns: List[str] = []
    seen_columns = set()
    for row in result_rows:
        for key in row.keys():
            if key in seen_columns:
                continue
            seen_columns.add(key)
            base_columns.append(key)
    service_columns = ["Код_требований_ЦИМ", "Элемент_ЦИМ", "Статус_проверки"]
    ordered_columns = [
        column
        for column in base_columns
        if column not in service_columns and column not in required_names
    ] + service_columns + required_names

    # 5. Сводка, вердикт и рекомендации для пользователя.
    required_values = 0
    filled_values = 0
    recommendations: List[Dict[str, Any]] = []
    set_issues: List[Dict[str, Any]] = []
    mssk_issues: List[Dict[str, Any]] = []
    class_issues: List[Dict[str, Any]] = []
    value_issues: List[Dict[str, Any]] = []
    advisory_empty = 0
    advisory_required = 0

    def examples_of(rows: List[Dict[str, Any]], predicate) -> List[Dict[str, str]]:
        return [
            {
                "guid": row.get("GlobalId", ""),
                "name": row.get("Name", ""),
                "file": row.get("Файл", ""),
            }
            for row in rows
            if predicate(row)
        ][:5]

    def bad_value_examples(
        items: List[tuple], limit: int = 5
    ) -> List[Dict[str, str]]:
        return [
            {
                "guid": row.get("GlobalId", ""),
                "name": row.get("Name", ""),
                "file": row.get("Файл", ""),
                "value": value,
            }
            for row, value, _reason in items[:limit]
        ]

    for code, group in sorted(groups.items()):
        requirement: Requirement = group["requirement"]
        rows: List[Dict[str, Any]] = group["rows"]
        values_by_row = values_by_code.get(code, [])
        stats = class_stats[requirement.ifc_class]["requirements"][code]
        required_values += sum(stats["applicable"].values())
        filled_values += sum(stats["filled"].values())
        advisory_empty += sum(
            stats["missing"].get(attribute.name, 0)
            for attribute in requirement.attributes
            if attribute.name in ADVISORY_ATTRIBUTES
        )
        advisory_required += sum(
            stats["applicable"].get(attribute.name, 0)
            for attribute in requirement.attributes
            if attribute.name in ADVISORY_ATTRIBUTES
        )

        # 5.1. Наборы атрибутов: требуемые наборы должны быть в модели под
        # своими именами (RusSet_Common, RusSet_Quantities, ...). Набор с
        # условными параметрами (RusSet_Manufacture) требуется только там, где
        # применим хотя бы один его параметр.
        rows_sets = [element_set_names(row) for row in rows]
        set_stats: Dict[str, Dict[str, Any]] = {}
        for item in requirement.sets:
            set_name = item.get("name") or ""
            set_attributes = [
                attribute
                for attribute in (
                    requirement.attribute(name) for name in item.get("attributes") or []
                )
                if attribute is not None
            ]
            applicable_rows = [
                (row, names)
                for row, names, values in zip(rows, rows_sets, values_by_row)
                if not set_attributes
                or any(attribute_applies(attribute, values) for attribute in set_attributes)
            ]
            present = sum(1 for _, names in applicable_rows if set_name in names)
            set_stats[set_name] = {
                "set": set_name,
                "section": item.get("section", ""),
                "present": present,
                "elements": len(applicable_rows),
            }
            if present >= len(applicable_rows):
                continue
            missing_rows = [row for row, names in applicable_rows if set_name not in names]
            issue = {
                "check": "Набор атрибутов",
                "code": code,
                "ifc_class": requirement.ifc_class,
                "element": requirement.element,
                "set": set_name,
                "section": item.get("section", ""),
                "missing": len(missing_rows),
                "applicable": len(applicable_rows),
                # Набор только из рекомендательных параметров не влияет на вывод.
                "advisory": bool(set_attributes)
                and all(
                    attribute.name in ADVISORY_ATTRIBUTES
                    for attribute in set_attributes
                ),
                "examples": examples_of(missing_rows, lambda row: True),
            }
            set_issues.append(issue)
            recommendations.append({
                **issue,
                "parameter": set_name,
                "characteristic": item.get("section", ""),
                "unit": None,
                "recommendation": (
                    f"Создать набор атрибутов «{set_name}» с правильным именем "
                    f"у {issue['missing']} из {len(applicable_rows)} элементов "
                    f"«{requirement.element}» ({requirement.ifc_class})."
                ),
            })
        stats["sets"] = set_stats

        # Геометрия сечения стен и колонн: считается один раз на элемент и
        # используется проверками 5.2 и 5.3.
        section_checks = (
            [
                check_section(_bbox_row(row, bbox_by_element), values)
                for row, values in zip(rows, values_by_row)
            ]
            if requirement.ifc_class in ("IfcWall", "IfcColumn")
            else [None] * len(rows)
        )

        # 5.2. Код МССК элемента должен соответствовать IFC-классу элемента.
        without_code = sum(1 for row in rows if not element_mssk_code(row))
        expected_kind = "column" if requirement.ifc_class == "IfcColumn" else "wall"
        invalid_rows = [
            (row, element_mssk_code(row))
            for row, values, check in zip(rows, values_by_row, section_checks)
            if element_mssk_code(row)
            and not mssk_code_valid(element_mssk_code(row), requirement)
            and _geometry_kind(values, check) in (None, expected_kind)
        ]
        stats["mssk"] = {
            "without_code": without_code,
            "invalid": len(invalid_rows),
            "allowed": requirement.mssk_codes,
        }
        if without_code:
            issue = {
                "check": "Код МССК",
                "code": code,
                "ifc_class": requirement.ifc_class,
                "element": requirement.element,
                "parameter": "RUS_MSSK_Element_Code",
                "characteristic": "Код элемента МССК",
                "unit": None,
                "missing": without_code,
                "applicable": len(rows),
                "examples": examples_of(rows, lambda row: not element_mssk_code(row)),
                "recommendation": (
                    f"Заполнить код элемента МССК у {without_code} из {len(rows)} "
                    f"элементов «{requirement.element}» ({requirement.ifc_class})."
                ),
            }
            mssk_issues.append(issue)
            recommendations.append(issue)
        if invalid_rows:
            target_code = _target_mssk_code(requirement)
            issue = {
                "check": "Код МССК",
                "code": code,
                "ifc_class": requirement.ifc_class,
                "element": requirement.element,
                "parameter": "RUS_MSSK_Element_Code",
                "characteristic": "Код элемента МССК",
                "unit": None,
                "missing": len(invalid_rows),
                "applicable": len(rows),
                "examples": [
                    {
                        "guid": row.get("GlobalId", ""),
                        "name": row.get("Name", ""),
                        "file": row.get("Файл", ""),
                    }
                    for row, _value in invalid_rows[:5]
                ],
                "invalid_codes": sorted({value for _, value in invalid_rows})[:10],
                "recommendation": (
                    f"Исправить код МССК у {len(invalid_rows)} элементов "
                    f"«{requirement.element}» ({requirement.ifc_class}): текущий "
                    + "; ".join(
                        f"{value} — {mssk_code_hint(value)}"
                        for value in sorted({value for _, value in invalid_rows})[:3]
                    )
                    + (
                        f"; требуется {target_code} — {mssk_code_hint(target_code)}"
                        if target_code
                        else ""
                    )
                    + ". Заменить RUS_MSSK_Element_Code и RUS_MSSK_Element_Name."
                ),
            }
            mssk_issues.append(issue)
            recommendations.append(issue)

        # 5.3. Геометрия железобетонных стен и колонн: класс IFC должен
        # соответствовать сечению. Колонна — b/a <= 2,5 или h/b > 3 (h —
        # высота элемента), пилон — b/a <= 4, остальное — стена. Элементы
        # без прямоугольного следа (изогнутые стены) не классифицируются.
        # IfcWall — только стены, IfcColumn — колонны и пилоны (различаются
        # кодом МССК: ЭЛ 30 16 40 — колонна, ЭЛ 30 16 50 — пилон).
        if requirement.ifc_class in ("IfcWall", "IfcColumn"):
            class_rows = []
            rc_rows = 0
            for row, values, check in zip(rows, values_by_row, section_checks):
                material = str(values.get("RUS_MSSK_Material_Code") or "")
                if not material.replace(" ", "").upper().startswith("СТ0015"):
                    continue
                rc_rows += 1
                if not check or check.get("status") != "conflict":
                    continue
                expected = (
                    "column"
                    if check["candidates"][0] in ("column", "pylon")
                    else "wall"
                )
                # Класс IFC разошёлся с геометрией — этот случай ведёт эта
                # проверка, в 5.2 такие элементы не попадают.
                if check.get("model_kind") != expected:
                    class_rows.append(
                        (
                            row,
                            check,
                            _section_attribute_issues(
                                row, values, check["candidates"][0]
                            ),
                        )
                    )
            if class_rows:
                # Разбивка «к какому виду относится по геометрии» и «какие
                # атрибуты исправить» — по всем найденным элементам.
                kind_counts = Counter(
                    check["candidates"][0] for _, check, _ in class_rows
                )
                attribute_counts: Counter = Counter()
                for _, _, attribute_issues in class_rows:
                    attribute_counts.update(attribute_issues.keys())
                parts = []
                for kind, count in kind_counts.items():
                    ifc, mssk = _KIND_TARGET[kind]
                    parts.append(
                        f"{_KIND_PLURAL[kind]} — {count} (класс {ifc}"
                        + (f", код МССК {mssk}" if mssk else "")
                        + ")"
                    )
                # IfcClass уже назван в первой части — в перечне атрибутов он
                # не повторяется.
                attributes_text = "; ".join(
                    f"{name} — {count} шт."
                    for name, count in attribute_counts.most_common()
                    if name != "IfcClass"
                )
                issue = {
                    "check": "Класс IFC по геометрии",
                    "code": code,
                    "ifc_class": requirement.ifc_class,
                    "element": requirement.element,
                    "parameter": "IfcClass",
                    "characteristic": "Класс IFC и код МССК по сечению элемента",
                    "unit": None,
                    "missing": len(class_rows),
                    "applicable": rc_rows,
                    "kinds": dict(kind_counts),
                    "attributes": dict(attribute_counts.most_common()),
                    "examples": [
                        {
                            "guid": row.get("GlobalId", ""),
                            "name": row.get("Name", ""),
                            "file": row.get("Файл", ""),
                            "kind": check["candidates"][0],
                            "attributes": attribute_issues,
                            "value": (
                                f"b/a = {check['section_ratio']:g}; по геометрии — "
                                f"{LABELS[check['candidates'][0]].lower()}"
                                + (
                                    "; исправить: "
                                    + ", ".join(
                                        f"{name} ({action})"
                                        for name, action in attribute_issues.items()
                                    )
                                    if attribute_issues
                                    else ""
                                )
                            ),
                        }
                        for row, check, attribute_issues in class_rows
                    ],
                    "recommendation": (
                        f"Исправить класс IFC у {len(class_rows)} элементов "
                        f"«{requirement.element}» ({requirement.ifc_class}): "
                        f"по геометрии сечения — " + "; ".join(parts)
                        + (
                            f". Кроме IfcClass исправить атрибуты: {attributes_text}"
                            if attributes_text
                            else ""
                        )
                        + ". IfcWall применяется только для стен, IfcColumn — для "
                        "колонн и пилонов (ЭЛ 30 16 40 — колонна, "
                        "ЭЛ 30 16 50 — пилон)."
                    ),
                }
                class_issues.append(issue)
                recommendations.append(issue)

        for attribute in requirement.attributes:
            missing = stats["missing"].get(attribute.name, 0)
            if missing <= 0:
                continue
            empty_guids = {
                row.get("GlobalId")
                for row, values in zip(rows, values_by_row)
                if attribute_applies(attribute, values)
                and values.get(attribute.name) in (None, "")
            }
            unit = f", {attribute.unit}" if attribute.unit else ""
            recommendations.append({
                "check": "Значение параметра",
                "code": code,
                "ifc_class": requirement.ifc_class,
                "element": requirement.element,
                "parameter": attribute.name,
                "characteristic": attribute.characteristic,
                "unit": attribute.unit,
                "missing": missing,
                "applicable": stats["applicable"].get(attribute.name, 0),
                "examples": examples_of(
                    rows, lambda row: row.get("GlobalId") in empty_guids
                ),
                "recommendation": (
                    f"Заполнить {attribute.name} («{attribute.characteristic}»{unit}) "
                    f"у {missing} из {stats['applicable'].get(attribute.name, 0)} "
                    f"элементов «{requirement.element}» ({requirement.ifc_class})."
                ),
            })

        # 5.4. Качество значений: недопустимые значения, заглушки («No»),
        # текст в числовом параметре.
        for attribute in requirement.attributes:
            bad = []
            for row, values in zip(rows, values_by_row):
                if not attribute_applies(attribute, values):
                    continue
                value = values.get(attribute.name)
                if value in (None, ""):
                    continue
                reason = value_issue(attribute, value)
                if reason:
                    bad.append((row, value, reason))
            stats.setdefault("invalid", {})[attribute.name] = len(bad)
            if not bad:
                continue
            reasons = sorted({reason for _, _, reason in bad})
            invalid_values = sorted({str(value) for _, value, _ in bad})
            issue = {
                "check": "Качество значения",
                "code": code,
                "ifc_class": requirement.ifc_class,
                "element": requirement.element,
                "parameter": attribute.name,
                "characteristic": attribute.characteristic,
                "unit": attribute.unit,
                "missing": len(bad),
                "applicable": stats["applicable"].get(attribute.name, 0),
                "invalid_values": invalid_values[:10],
                "examples": bad_value_examples(bad),
                "recommendation": (
                    f"Исправить {attribute.name} («{attribute.characteristic}») "
                    f"у {len(bad)} элементов «{requirement.element}» "
                    f"({requirement.ifc_class}): {reasons[0]}"
                    + (f" и др." if len(reasons) > 1 else "")
                    + "."
                ),
            }
            value_issues.append(issue)
            recommendations.append(issue)
    recommendations.sort(key=lambda item: item["missing"], reverse=True)

    empty_values = required_values - filled_values
    invalid_values = sum(item["missing"] for item in value_issues)
    mssk_issue_elements = sum(item["missing"] for item in mssk_issues)
    class_issue_elements = sum(item["missing"] for item in class_issues)
    # Рекомендательные параметры не влияют на вывод о соответствии модели.
    advisory_invalid = sum(
        item["missing"]
        for item in value_issues
        if item["parameter"] in ADVISORY_ATTRIBUTES
    )
    advisory_sets = sum(
        item["missing"] for item in set_issues if item.get("advisory")
    )
    advisory_values = advisory_empty + advisory_invalid + advisory_sets
    blocking_set_issues = [item for item in set_issues if not item.get("advisory")]
    blocking_value_issues = [
        item for item in value_issues if item["parameter"] not in ADVISORY_ATTRIBUTES
    ]
    blocking_empty = empty_values - advisory_empty
    blocking_invalid = invalid_values - advisory_invalid
    if not result_rows:
        verdict = "not_checked"
        verdict_text = (
            "В загруженных моделях не найдено элементов, к которым применимы "
            "требования КР ЦИМ. Проверьте, что загружена модель конструктивных "
            "решений (КР)."
        )
    elif not (
        blocking_empty
        or blocking_set_issues
        or mssk_issues
        or blocking_value_issues
        or class_issues
    ):
        verdict = "compliant"
        verdict_text = (
            f"Модель соответствует всем требованиям КР ЦИМ: проверено "
            f"{len(result_rows)} элементов, наборы атрибутов названы правильно, "
            f"все {required_values - advisory_required} обязательных значений "
            f"заполнены корректно, коды МССК соответствуют IFC-классам."
        )
        if advisory_values:
            verdict_text += (
                f" Замечания по RUS_Standard и RUS_SerialNumber ({advisory_values}) "
                "не влияют на соответствие и приведены в рекомендациях."
            )
    else:
        verdict = "non_compliant"
        parts = []
        if blocking_set_issues:
            parts.append(
                f"наборы атрибутов — {len(blocking_set_issues)} замечаний "
                f"({sum(item['missing'] for item in blocking_set_issues)} элементов)"
            )
        if blocking_empty:
            parts.append(
                f"незаполненные параметры — {blocking_empty} значений из "
                f"{required_values - advisory_required}"
            )
        if blocking_value_issues:
            parts.append(
                f"некорректные значения параметров — {blocking_invalid} значений"
            )
        if mssk_issues:
            parts.append(
                f"код МССК не соответствует IFC-классу — {mssk_issue_elements} элементов"
            )
        if class_issues:
            parts.append(
                f"класс IFC не соответствует геометрии сечения — "
                f"{class_issue_elements} элементов"
            )
        verdict_text = (
            "Отчет: " + ";\n".join(parts) + ".\n"
            "Рекомендации по исправлению ниже."
        )

    source_files = source_files or dict(
        sorted(Counter(row.get("Файл") for row in raw_rows if row.get("Файл")).items())
    )
    report: Dict[str, Any] = {
        "generated_at": _now_iso(),
        "requirements_source": "data/kr_cim_attributes_rev5.1.json",
        "requirements_scope": "Конструктивные решения (КР)",
        "verdict": verdict,
        "verdict_text": verdict_text,
        "raw_dump": RAW_DUMP_JSON,
        "outputs": {
            "result_json": CHECK_MODEL_RESULT_JSON,
            "result_xlsx": CHECK_MODEL_RESULT_XLSX,
            "report_json": CHECK_MODEL_REPORT_JSON,
        },
        "source_files": [
            {"name": name, "elements": count} for name, count in source_files.items()
        ],
        "elements_total": len(raw_rows),
        "elements_checked": len(result_rows),
        "elements_skipped": len(raw_rows) - len(result_rows),
        "skipped_classes": dict(sorted(skipped_classes.items())),
        "required_attributes": len(required_names),
        "required_values": required_values,
        "filled_values": filled_values,
        "empty_values": empty_values,
        "invalid_values": invalid_values,
        "advisory_values": advisory_values,
        "set_issues": set_issues,
        "mssk_issues": mssk_issues,
        "class_issues": class_issues,
        "value_issues": value_issues,
        "recommendations": recommendations,
        "classes": dict(sorted(class_stats.items())),
    }

    # 6. Заключение ИИ и сохранение файлов.
    report_progress(90, "Формирование заключения ИИ по отчёту...")
    report["llm_summary"] = build_summary(report)
    report_progress(96, "Сохранение результата проверки...")
    result_json_path = session_path / CHECK_MODEL_RESULT_JSON
    result_xlsx_path = session_path / CHECK_MODEL_RESULT_XLSX
    report_path = session_path / CHECK_MODEL_REPORT_JSON

    _write_json(result_json_path, result_rows)
    _write_xlsx(result_xlsx_path, result_rows, ordered_columns, report=report)
    _write_json(report_path, report)
    report_progress(100, "Проверка ЦИМ модели завершена")
    return report


if __name__ == "__main__":  # самопроверка: python -m src.services.check_model.pipeline
    # Стена, которую по сечению надо сделать пилоном: атрибуты МССК
    # перечисляются с текущим значением и требуемым.
    _issues = _section_attribute_issues(
        {"IfcClass": "IfcWall"},
        {
            "RUS_MSSK_Element_Code": "ЭЛ 30 16 40",
            "RUS_MSSK_Element_Name": "Колонна",
            "RUS_Name": "Колонна 400х1600",
        },
        "pylon",
    )
    assert list(_issues) == [
        "IfcClass",
        "RUS_MSSK_Element_Code",
        "RUS_MSSK_Element_Name",
        "RUS_Name",
    ], _issues
    assert _issues["RUS_MSSK_Element_Code"].endswith("→ ЭЛ 30 16 50"), _issues
    # Колонна, у которой атрибуты уже верные, — только класс IFC.
    assert list(
        _section_attribute_issues(
            {"IfcClass": "IfcWall"},
            {
                "RUS_MSSK_Element_Code": "ЭЛ 30 16 40",
                "RUS_MSSK_Element_Name": "Колонна",
                "RUS_Name": "Колонна 500х500",
            },
            "column",
        )
    ) == ["IfcClass"]
    assert _mssk_kind("ЭЛ 30 16 50") == "pylon"
    assert _mssk_kind("ЭЛ 30 16 40") == "column"
    assert _mssk_kind("ЭЛ 30 10 15") == "wall"
    assert _text_kind("Опора колонны") == "column"
    print("pipeline.py: ok")
