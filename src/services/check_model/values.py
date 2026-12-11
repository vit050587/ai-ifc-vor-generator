"""Проверка качества заполнения требуемых параметров ЦИМ.

Заполненность проверяется отдельно (пустое значение — незаполненный параметр).
Здесь проверяется смысл значения: допустимые значения из
``data/cim_value_rules.json``, значения-заглушки («No», «н/д», «—») и
числовые параметры, записанные не числом.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from .requirements import RequiredAttribute

# Корень проекта: src/services/check_model/values.py -> parents[3]
RULES_PATH = Path(__file__).resolve().parents[3] / "data" / "cim_value_rules.json"

# Заглушки вместо значения: параметр формально заполнен, но данных не несёт.
PLACEHOLDERS = {
    "no", "n/a", "na", "null", "none", "нет данных", "не задано",
    "отсутствует", "-", "—",
}

_NUMBER_RE = re.compile(r"^-?\d+(?:[.,]\d+)?$")


@lru_cache(maxsize=1)
def load_rules() -> Dict[str, Dict[str, Any]]:
    """Правила допустимых значений ``{параметр: {allowed, hint}}``."""
    try:
        with open(RULES_PATH, "r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        name: rule
        for name, rule in payload.items()
        if isinstance(rule, dict) and rule.get("allowed")
    }


def value_issue(attribute: RequiredAttribute, value: Any) -> Optional[str]:
    """Причина замечания к значению параметра; ``None`` — значение корректно."""
    text = str(value).strip()
    if not text:
        return None
    lowered = text.casefold()
    if lowered in PLACEHOLDERS:
        return f"значение-заглушка «{text}»"
    rule = load_rules().get(attribute.name)
    if rule:
        allowed = [str(item) for item in rule["allowed"]]
        if lowered not in {item.casefold() for item in allowed}:
            expected = " / ".join(allowed)
            hint = rule.get("hint") or attribute.characteristic
            return f"значение «{text}» недопустимо: ожидается {expected} ({hint})"
    if attribute.data_type in ("Вещественный", "Целочисленный") and not _NUMBER_RE.match(
        text.replace(" ", "")
    ):
        return f"значение «{text}» не является числом"
    return None


if __name__ == "__main__":  # самопроверка: python -m src.services.check_model.values
    _doc = RequiredAttribute(
        "RUS_DocumentationPart", "RUS_DocumentationPart", "Раздел (подраздел) ПД",
        "Текстовый", None, "КР, АР", "RusSet_Label", "Маркировка", 14,
    )
    _length = RequiredAttribute(
        "RUS_Length", "RUS_Length", "Длина", "Вещественный", "мм", "2380",
        "RusSet_Quantities", "Количественные параметры", 7,
    )
    assert value_issue(_doc, "С01") is not None
    assert value_issue(_doc, "кр") is None
    assert value_issue(_doc, "") is None
    assert value_issue(_length, "2380 мм") is not None
    assert value_issue(_length, "0,7") is None
    assert value_issue(_length, "No") is not None
    print("values.py: ok")
