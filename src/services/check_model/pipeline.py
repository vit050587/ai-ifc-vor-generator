"""Пайплайн проверки ЦИМ модели: геометрия сечения стен, колонн и пилонов.

На вход подаётся каталог сессии с сырым дампом IFC
(``IFC_исходные_параметры.json``). Проверяется только геометрия сечения
элементов классов ``IfcWall`` / ``IfcColumn`` (``section.check``): класс IFC
должен соответствовать форме сечения (стена, колонна, пилон). Наименования
атрибутов и заполненность значений не проверяются.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

from src.core.logger import setup_logger

from .section import (
    COLUMN_CLASSES,
    COLUMN_HEIGHT_RATIO,
    COLUMN_RATIO,
    LABELS,
    WALL_CLASSES,
    check as check_section,
)
from .summary import build_summary

logger = setup_logger(__name__)

RAW_DUMP_JSON = "IFC_исходные_параметры.json"
CHECK_MODEL_RESULT_JSON = "Проверка_ЦИМ_модели.json"
CHECK_MODEL_RESULT_XLSX = "Проверка_ЦИМ_модели.xlsx"
CHECK_MODEL_REPORT_JSON = "Проверка_ЦИМ_модели_отчет.json"

# Ожидаемые класс IFC и код МССК для вида конструкции по геометрии сечения.
_KIND_TARGET = {
    "wall": ("IfcWall", "ЭЛ 30 10 15"),
    "column": ("IfcColumn", "ЭЛ 30 16 40"),
    "pylon": ("IfcColumn", "ЭЛ 30 16 50"),
}
_KIND_PLURAL = {"wall": "стены", "column": "колонны", "pylon": "пилоны"}

STATUS_OK = "соответствует"
STATUS_CONFLICT = "не соответствует"
STATUS_UNVERIFIED = "не проверено"
SERVICE_COLUMNS = [
    "Статус_проверки",
    "Вид_по_геометрии",
    "Сечение_b/a",
    "Высота_h/b",
    "Комментарий_проверки",
]

ProgressCallback = Callable[[int, str], None]


def _element_status(check: Optional[Dict[str, Any]]) -> Tuple[str, Optional[str]]:
    """Статус проверки элемента и вид конструкции по геометрии."""
    if not check:
        return STATUS_UNVERIFIED, None
    candidates = check.get("candidates") or []
    kind = candidates[0] if candidates else None
    if check.get("status") == "conflict":
        return STATUS_CONFLICT, kind
    if check.get("status") == "confirmed":
        return STATUS_OK, kind
    return STATUS_UNVERIFIED, kind


def _issue_reason(check: Dict[str, Any]) -> str:
    """Причина вывода по геометрии: тот критерий, который сработал."""
    kind = check["candidates"][0]
    ratio = check.get("section_ratio")
    height_ratio = check.get("height_ratio")
    if kind == "column" and ratio and ratio > COLUMN_RATIO and height_ratio:
        height, b = check.get("height_mm"), check.get("b_mm")
        sizes = f" ({height:g} / {b:g} мм)" if height and b else ""
        criterion = f"h/b = {height_ratio:g}{sizes}"
    elif ratio:
        criterion = f"b/a = {ratio:g}"
    else:
        criterion = ""
    return f"{criterion}; по геометрии — {LABELS[kind].lower()}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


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
    summary.append(["Проверка ЦИМ модели (КР): геометрия сечения стен, колонн и пилонов"])
    summary.append(["Источник проверки", report.get("requirements_source", "")])
    summary.append(["Вывод", report.get("verdict_text", "")])
    # Вывод — многострочный: без переноса Excel покажет его одной строкой.
    summary.cell(row=summary.max_row, column=2).alignment = Alignment(
        wrap_text=True, vertical="top"
    )
    summary.append(["Элементов в моделях", report.get("elements_total", 0)])
    summary.append(["Проверено стен, колонн и пилонов", report.get("elements_checked", 0)])
    summary.append(["Вне проверки (элементов)", report.get("elements_skipped", 0)])
    summary.append([
        "Замечаний по классу IFC (геометрия сечения)",
        len(report.get("class_issues") or []),
    ])
    for name, stats in (report.get("classes") or {}).items():
        summary.append([
            f"Класс {name}: соответствует / не соответствует / не проверено",
            f"{stats.get('confirmed', 0)} / {stats.get('conflict', 0)} / "
            f"{stats.get('unverified', 0)}",
        ])
    for name, count in (report.get("skipped_classes") or {}).items():
        summary.append([f"Класс вне проверки геометрии: {name}", count])
    for item in report.get("source_files") or []:
        summary.append([f"Файл: {item.get('name')}", item.get("elements", 0)])
    summary.column_dimensions["A"].width = 58
    summary.column_dimensions["B"].width = 90

    rec = book.create_sheet("Рекомендации")
    rec.append([
        "Проверка", "Класс IFC", "Элемент ЦИМ", "Параметр / набор",
        "Характеристика", "Замечаний", "Проверено",
        "Примеры элементов", "Рекомендация",
    ])
    for item in report.get("recommendations") or []:
        rec.append([
            item.get("check", ""),
            item.get("ifc_class", ""),
            item.get("element", ""),
            item.get("parameter", ""),
            item.get("characteristic", ""),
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
        ("A", 20), ("B", 16), ("C", 14), ("D", 22), ("E", 32),
        ("F", 12), ("G", 12), ("H", 60), ("I", 90),
    ):
        rec.column_dimensions[key].width = width
    rec.freeze_panes = "A2"
    rec.auto_filter.ref = rec.dimensions


def run_check_model(
    session_dir: str,
    *,
    progress: Optional[ProgressCallback] = None,
    source_files: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Проверить геометрию сечения стен, колонн и пилонов в каталоге сессии.

    Args:
        session_dir: каталог сессии с ``IFC_исходные_параметры.json``.
        progress: необязательный callback ``(percent, message)``.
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
    # Габариты bbox — служебные колонки дампа: проверке сечения нужны
    # отдельно, в отчётные строки они не попадают.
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

    report_progress(60, "Проверка геометрии стен, колонн и пилонов...")
    result_rows: List[Dict[str, Any]] = []
    skipped_classes: Counter = Counter()
    class_stats: Dict[str, Dict[str, Any]] = {}
    conflicts: Dict[str, List[Tuple[Dict[str, Any], Dict[str, Any]]]] = {}

    for row in raw_rows:
        ifc_class = str(row.get("IfcClass") or "")
        if ifc_class not in WALL_CLASSES and ifc_class not in COLUMN_CLASSES:
            skipped_classes[ifc_class or "—"] += 1
            continue
        bbox = bbox_by_element.get((row.get("Файл"), row.get("GlobalId"))) or {}
        check = check_section({**row, **bbox})
        status_text, kind = _element_status(check)
        stats = class_stats.setdefault(
            ifc_class,
            {
                "ifc_class": ifc_class,
                "elements": 0,
                "confirmed": 0,
                "conflict": 0,
                "unverified": 0,
            },
        )
        stats["elements"] += 1
        if status_text == STATUS_CONFLICT:
            stats["conflict"] += 1
            conflicts.setdefault(ifc_class, []).append((row, check))
        elif status_text == STATUS_OK:
            stats["confirmed"] += 1
        else:
            stats["unverified"] += 1
        result_row = dict(row)
        result_row["Статус_проверки"] = status_text
        result_row["Вид_по_геометрии"] = LABELS[kind] if kind else ""
        result_row["Сечение_b/a"] = (check or {}).get("section_ratio") or ""
        result_row["Высота_h/b"] = (check or {}).get("height_ratio") or ""
        result_row["Комментарий_проверки"] = (check or {}).get("message", "")
        result_rows.append(result_row)

    # Колонки результата: исходные + служебные.
    base_columns: List[str] = []
    seen_columns = set()
    for row in result_rows:
        for key in row.keys():
            if key in seen_columns:
                continue
            seen_columns.add(key)
            base_columns.append(key)
    ordered_columns = [
        column for column in base_columns if column not in SERVICE_COLUMNS
    ] + SERVICE_COLUMNS

    class_issues: List[Dict[str, Any]] = []
    recommendations: List[Dict[str, Any]] = []
    for ifc_class, items in sorted(conflicts.items()):
        kind_counts = Counter(check["candidates"][0] for _, check in items)
        element = "Стена" if ifc_class in WALL_CLASSES else "Колонна"
        parts = []
        for kind, count in kind_counts.items():
            target_ifc, target_code = _KIND_TARGET[kind]
            parts.append(
                f"{_KIND_PLURAL[kind]} — {count} (класс {target_ifc}, "
                f"код МССК {target_code})"
            )
        issue = {
            "check": "Класс IFC по геометрии",
            "ifc_class": ifc_class,
            "element": element,
            "parameter": "IfcClass",
            "characteristic": "Класс IFC по сечению элемента",
            "unit": None,
            "missing": len(items),
            "applicable": class_stats[ifc_class]["elements"],
            "kinds": dict(kind_counts),
            "examples": [
                {
                    "guid": row.get("GlobalId", ""),
                    "name": row.get("Name", ""),
                    "file": row.get("Файл", ""),
                    "kind": check["candidates"][0],
                    "value": _issue_reason(check),
                }
                for row, check in items
            ],
            "recommendation": (
                f"Исправить класс IFC у {len(items)} элементов «{element.lower()}» "
                f"({ifc_class}): по геометрии сечения — " + "; ".join(parts)
                + ". IfcWall применяется только для стен, IfcColumn — для "
                "колонн и пилонов (ЭЛ 30 16 40 — колонна, ЭЛ 30 16 50 — пилон)."
            ),
        }
        class_issues.append(issue)
        recommendations.append(issue)
    recommendations.sort(key=lambda item: item["missing"], reverse=True)

    checked = len(result_rows)
    unverified = sum(stats["unverified"] for stats in class_stats.values())
    class_issue_elements = sum(item["missing"] for item in class_issues)
    if not result_rows:
        verdict = "not_checked"
        verdict_text = (
            "В загруженных моделях не найдено стен, колонн и пилонов "
            "(IfcWall, IfcColumn) для проверки геометрии сечения."
        )
    elif not class_issues:
        verdict = "compliant"
        verdict_text = (
            f"Модель соответствует требованиям по геометрии сечения: проверено "
            f"{checked} элементов (стены, колонны, пилоны), расхождений класса "
            f"IFC с геометрией нет."
        )
        if unverified:
            verdict_text += (
                f" Не удалось проверить по геометрии {unverified} элементов "
                "(нет габаритов меша, несущая роль не подтверждена или сечение "
                "не прямоугольное)."
            )
    else:
        verdict = "non_compliant"
        verdict_text = (
            f"Отчет: класс IFC не соответствует геометрии сечения — "
            f"{class_issue_elements} элементов.\n"
            "Рекомендации по исправлению ниже."
        )

    source_files = source_files or dict(
        sorted(Counter(row.get("Файл") for row in raw_rows if row.get("Файл")).items())
    )
    report: Dict[str, Any] = {
        "generated_at": _now_iso(),
        "requirements_source": "Геометрия сечения (src/services/check_model/section.py)",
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
        "elements_checked": checked,
        "elements_skipped": len(raw_rows) - checked,
        "skipped_classes": dict(sorted(skipped_classes.items())),
        "class_issues": class_issues,
        "recommendations": recommendations,
        "classes": dict(sorted(class_stats.items())),
    }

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
    assert _element_status(None) == (STATUS_UNVERIFIED, None)
    assert _element_status({"status": "confirmed", "candidates": ["wall"]}) == (
        STATUS_OK, "wall",
    )
    assert _element_status({"status": "conflict", "candidates": ["pylon"]}) == (
        STATUS_CONFLICT, "pylon",
    )
    assert _element_status({"status": "unverified", "candidates": []}) == (
        STATUS_UNVERIFIED, None,
    )
    # Колонна по высоте (h/b > 3) — в причине именно h/b, а не b/a.
    assert _issue_reason({
        "candidates": ["column"], "section_ratio": 8.1, "height_ratio": 3.24,
        "height_mm": 5250, "b_mm": 1620,
    }) == "h/b = 3.24 (5250 / 1620 мм); по геометрии — колонна"
    # Колонна по сечению — b/a.
    assert _issue_reason({
        "candidates": ["column"], "section_ratio": 1.5, "height_ratio": 4.0,
    }) == "b/a = 1.5; по геометрии — колонна"
    # Пилон и стена — по сечению.
    assert _issue_reason({
        "candidates": ["pylon"], "section_ratio": 3.0, "height_ratio": 2.0,
    }) == "b/a = 3; по геометрии — пилон"
    print("pipeline.py: ok")
