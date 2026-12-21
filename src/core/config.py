import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    ollama_url: str
    DOCUMENTS_PATH: str          # перечень работ для режима КР
    MSSK_EXCEL_PATH: str
    KOEFS_PATH: str
    PRICE_COST_PATH: str
    CACHE_PATH: str
    # API справочника работ ТСН (для режима КР)
    WORKS_API_URL: str
    # Эндпоинт стоимости работ ТСН (curAll — цена за единицу измерения)
    WORKS_RESOURCES_API_URL: str
    # Цифровой сборник (larix): список периодов ТСН (режим АР)
    WORKS_PERIOD_FILTER_URL: str
    # Цифровой сборник (larix): список работ по шифру таблицы за период (режим АР)
    WORKS_WORK_PROCESS_URL: str
    # Цифровой сборник (larix): детальные параметры позиции (разбивка стоимости
    # curSalary/curOperationOfMachines/curCostOfMaterialResources; режим АР)
    WORKS_WORK_PROCESS_DETAIL_URL: str
    WORKS_API_TOKEN: str  # fallback-токен, если Keycloak-клиент не настроен
    # Keycloak для автоматического обновления токена (client_credentials)
    KEYCLOAK_TOKEN_URL: str
    KEYCLOAK_CLIENT_ID: str
    KEYCLOAK_CLIENT_SECRET: str

    # Модели Ollama
    default_model: str
    works_model: str
    coefficients_model: str
    documents_model: str
    customer_documents_model: str
    comparison_model: str
    check_model: str
    check_summary_model: str


def _model(name: str, default: str) -> str:
    return os.getenv(name, "").strip() or default


def load_config() -> Config:
    default = _model("NORMS_LLM_MODEL", "yandex/YandexGPT-5-Lite-8B-instruct-GGUF:latest")
    return Config(
        default_model=default,
        works_model=_model("WORKS_LLM_MODEL", default),
        coefficients_model=_model("COEFFICIENTS_LLM_MODEL", default),
        documents_model=_model("DOCUMENTS_LLM_MODEL", default),
        customer_documents_model=_model("CUSTOMER_DOCUMENTS_LLM_MODEL", default),
        comparison_model=_model("COMPARISON_LLM_MODEL", default),
        check_model=_model("CHECK_MODEL_LLM_MODEL", default),
        check_summary_model=_model("CHECK_SUMMARY_LLM_MODEL", default),
        ollama_url=os.getenv("OLLAMA_BASE_URL", "http://ollama:11434"),
        DOCUMENTS_PATH=os.getenv("DOCUMENTS_PATH", "data/perechen_kr.xlsx"),
        MSSK_EXCEL_PATH=os.getenv("MSSK_EXCEL_PATH", "data/elements_mssk.xlsx"),
        KOEFS_PATH=os.getenv("KOEFS_PATH", "data/koefs.xlsx"),
        PRICE_COST_PATH=os.getenv("PRICE_COST_PATH", "data/price_cost.xlsx"),
        CACHE_PATH=os.getenv("CACHE_PATH", "cache"),
        WORKS_API_URL=os.getenv(
            "WORKS_API_URL",
            # Старый хост normativ.mgexp.org отдаёт 302 на новый домен —
            # используем его напрямую, иначе API возвращает HTML вместо JSON.
            "https://digital-collection.mgexp.org/digital-collection/api/v1/"
            "digital-collection/building-elements/positions",
        ),
        WORKS_RESOURCES_API_URL=os.getenv(
            "WORKS_RESOURCES_API_URL",
            "https://digital-collection.mgexp.org/digital-collection/api/v1/"
            "digital-collection/works/resources",
        ),
        WORKS_PERIOD_FILTER_URL=os.getenv(
            "WORKS_PERIOD_FILTER_URL",
            "https://normativ.mgexp.org/larix/api/v1/catalog/period/filter",
        ),
        WORKS_WORK_PROCESS_URL=os.getenv(
            "WORKS_WORK_PROCESS_URL",
            "https://normativ.mgexp.org/larix/api/v1/catalog/work-process/list",
        ),
        WORKS_WORK_PROCESS_DETAIL_URL=os.getenv(
            "WORKS_WORK_PROCESS_DETAIL_URL",
            "https://normativ.mgexp.org/larix/api/v1/catalog/work-process/detail",
        ),
        WORKS_API_TOKEN=os.getenv("WORKS_API_TOKEN", ""),
        KEYCLOAK_TOKEN_URL=os.getenv(
            "KEYCLOAK_TOKEN_URL",
            "https://normativ-idm.mgexp.org/realms/normativ/protocol/openid-connect/token",
        ),
        KEYCLOAK_CLIENT_ID=os.getenv("KEYCLOAK_CLIENT_ID", ""),
        KEYCLOAK_CLIENT_SECRET=os.getenv("KEYCLOAK_CLIENT_SECRET", ""),
    )
