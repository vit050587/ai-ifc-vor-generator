"""Проверка ЦИМ модели.

Функционал выгружает параметры элементов IFC тем же шагом, что и режим ЦС
(``IFC_исходные_параметры.json/.xlsx``), затем проверяет только геометрию
сечения стен, колонн и пилонов (``section.py``): класс IFC (``IfcWall`` /
``IfcColumn``) должен соответствовать форме сечения. Наименования атрибутов
и заполненность значений не проверяются.

Пакет не относится к режимам ЦС/ИИ/Архитектура: он использует только сырой
дамп IFC и не выполняет подбор работ.
"""

from .pipeline import (
    CHECK_MODEL_REPORT_JSON,
    CHECK_MODEL_RESULT_JSON,
    CHECK_MODEL_RESULT_XLSX,
    run_check_model,
)
from .requirements import load_requirements

__all__ = [
    "CHECK_MODEL_REPORT_JSON",
    "CHECK_MODEL_RESULT_JSON",
    "CHECK_MODEL_RESULT_XLSX",
    "load_requirements",
    "run_check_model",
]
