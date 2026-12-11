"""Заключение по отчёту проверки ЦИМ для проектировщика.

Локальная LLM получает сжатый дайджест отчёта — те же данные, что попадают
в листы «Итог» и «Рекомендации» файла ``Проверка_ЦИМ_модели.xlsx``, поэтому
сам xlsx повторно не читается. Если модель недоступна, возвращается дайджест:
он уже читается человеком (вывод, счётчики, топ замечаний).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict

from src.core.config import load_config

logger = logging.getLogger(__name__)

_cfg = load_config()
OLLAMA_URL = os.getenv("OLLAMA_BASE_URL", _cfg.ollama_url)
LLM_MODEL = os.getenv("KB_LLM_MODEL", os.getenv("LLM_MODEL", _cfg.model_ollama))
LLM_TIMEOUT = int(os.getenv("CHECK_MODEL_LLM_TIMEOUT", "300"))
LLM_NUM_PREDICT = int(os.getenv("CHECK_MODEL_LLM_NUM_PREDICT", "800"))

# Сколько замечаний отдаём модели: остальные в отчёте однотипны.
MAX_ITEMS = 40
# Обрезка длинной рекомендации в строке дайджеста.
MAX_RECOMMENDATION_CHARS = 200

PROMPT = """Ты — эксперт по ЦИМ-стандарту и требованиям КР. Ниже итог \
автоматической проверки IFC-модели.
Напиши проектировщику заключение на русском языке, не более 200 слов:
- первая строка: соответствует ли модель требованиям и краткий итог;
- далее нумерованный список из 3-7 пунктов: что исправить, начиная с самых \
массовых замечаний, с числами и названиями параметров и IFC-классов;
- последняя строка: с чего начать.
Только факты из отчёта, без выдуманных цифр. Без markdown и заголовков.

ОТЧЁТ:
{digest}"""


def _digest(report: Dict[str, Any]) -> str:
    """Сжатый текст отчёта: вывод, счётчики и топ замечаний."""
    lines = [
        f"Вывод: {report.get('verdict_text', '')}",
        "Элементов в моделях: {0}, проверено: {1}".format(
            report.get("elements_total", 0), report.get("elements_checked", 0)
        ),
        "Требуемых значений: {0}, заполнено: {1}, пусто: {2}, некорректно: {3}".format(
            report.get("required_values", 0),
            report.get("filled_values", 0),
            report.get("empty_values", 0),
            report.get("invalid_values", 0),
        ),
        "Замечаний по наборам атрибутов: {0}, по коду МССК: {1}, по классу IFC: {2}".format(
            len(report.get("set_issues") or []),
            len(report.get("mssk_issues") or []),
            len(report.get("class_issues") or []),
        ),
        "",
        "Замечания (проверка | IFC-класс | элемент | параметр | замечаний | что сделать):",
    ]
    for index, item in enumerate(
        (report.get("recommendations") or [])[:MAX_ITEMS], start=1
    ):
        recommendation = (item.get("recommendation") or "")[:MAX_RECOMMENDATION_CHARS]
        lines.append(
            "{0}. {1} | {2} | {3} | {4} | {5} из {6} | {7}".format(
                index,
                item.get("check", ""),
                item.get("ifc_class", ""),
                item.get("element", ""),
                item.get("parameter", ""),
                item.get("missing", 0),
                item.get("applicable", 0),
                recommendation,
            )
        )
    return "\n".join(lines)


def _ask_llm(prompt: str) -> str:
    import ollama

    client = ollama.Client(host=OLLAMA_URL, timeout=LLM_TIMEOUT)
    kwargs = dict(
        model=LLM_MODEL,
        messages=[{"role": "user", "content": prompt}],
        options={"temperature": 0, "num_predict": LLM_NUM_PREDICT},
    )
    try:
        response = client.chat(think=False, **kwargs)
    except TypeError:
        # Старая версия ollama без параметра think.
        response = client.chat(**kwargs)
    return ((response.get("message") or {}).get("content") or "").strip()


def build_summary(report: Dict[str, Any]) -> str:
    """Короткое заключение по отчёту: LLM или дайджест, если LLM недоступна."""
    digest = _digest(report)
    if report.get("verdict") != "non_compliant":
        # Соответствие или отсутствие проверяемых элементов пересказывать нечего.
        return digest
    try:
        text = _ask_llm(PROMPT.format(digest=digest))
        if len(text) >= 40:
            return text
        logger.warning("LLM вернула слишком короткое заключение: %r", text)
    except Exception:
        logger.warning("Не удалось получить заключение LLM", exc_info=True)
    return digest
