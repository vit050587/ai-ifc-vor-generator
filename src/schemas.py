# schemas.py
from __future__ import annotations
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

# Коды режимов обработки: публичные CS (ЦС — цифровой сборник) и
# AI (ИИ — искусственный интеллект); легаси-коды KR/AR принимаются
# на входе и приводятся к CS/AI (см. src/core/modes.py).


class CamelModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class ErrorResponse(CamelModel):
    detail: str


class SessionFile(CamelModel):
    path: str
    filename: str
    size: int
    modified_at: Optional[float] = None
    download_url: Optional[str] = None


class SessionFull(CamelModel):
    check_status: Optional[str] = None
    source_files: Dict[str, str] = {}
    title: str = ""
    project_address: Optional[str] = None
    project_address_version: int = 0
    session_id: str
    created_at: str
    status: str
    session_type: str = "processing"
    source_type: Optional[str] = None
    processing_type: str = "CS"
    ifc_file_name: Optional[str] = None
    pdf_file_name: Optional[str] = None
    excel_file_name: Optional[str] = None
    selected_rows: Optional[List[int]] = None
    construction_types: Dict[str, str] = {}
    building_height: Optional[float] = None
    tsn_period_index: Optional[int] = None
    tsn_addition: Optional[int] = None
    files: List[SessionFile] = []
    error: Optional[str] = None
    progress: int = 0
    progress_message: str = ""
    has_results: bool = False
    is_reference_session: bool = False
    can_resume: bool = False
    # Поля для поддержки множественных запусков
    runs: Optional[List[Dict[str, Any]]] = None
    current_run_id: Optional[str] = None


class SessionListResponse(CamelModel):
    sessions: List[SessionFull]
    total: int


class UploadResponse(CamelModel):
    session_id: str
    status: str
    source_type: str
    processing_type: str = "CS"
    message: str
    # PDF: была ли принята ручная легенда (autoLegend=false) или
    # используется авто-определение. None — параметр не применялся
    # (IFC-сессия либо ручка не разбирала легенду).
    auto_legend: Optional[bool] = None


class CheckModelFile(CamelModel):
    filename: str
    size: int
    download_url: Optional[str] = None


class CheckModelResultResponse(CamelModel):
    session_id: str
    status: str
    progress: int = 0
    progress_message: str = ""
    report: Optional[Dict[str, Any]] = None
    files: List[CheckModelFile] = []


class SelectRowsRequest(CamelModel):
    row_indices: List[int]
    all_rows: bool = False
    row_types: Dict[str, str] = {}
    row_materials: Dict[str, str] = {}
    # Уточнение неполных МССК-кодов материала (ИИ и ЦС): {индекс строки: код}.
    # Пример: строка с кодом «СТ 00 15» («Железобетон») уточняется до
    # «СТ 00 15 01»/«СТ 00 15 02» (сборный/монолитный) — выбор пользователя
    # в превью. Применяется при группировке по материалу на бэкенде.
    row_material_codes: Dict[str, str] = {}
    building_height: Optional[float] = None
    # Высота этажа (АР): передаётся вместе с building_height в режиме АР
    floor_height: Optional[float] = None
    processing_type: str = "CS"
    # Константы проекта для подбора работ (АР): {имя константы: значение}
    global_constants: Optional[Dict[str, str]] = None


class FilterHeightRequest(CamelModel):
    building_height: float


class StatusResponse(CamelModel):
    session_id: str
    status: str
    real_status: Optional[str] = None
    progress: int = 0
    progress_message: str = ""
    error: Optional[str] = None
    has_results: bool = False
    files: List[SessionFile] = []


class DeleteResponse(CamelModel):
    deleted: bool
    session_id: Optional[str] = None


class PreviewResponse(CamelModel):
    headers: List[str]
    rows: List[List[str]]
    total_rows: int
    saved_types: Optional[Dict[str, str]] = None
    is_preview: Optional[bool] = None
    preview_rows: Optional[int] = None
    building_height: Optional[float] = None
    # Высота основного этажа (АР), определённая по модели IFC
    floor_height: Optional[float] = None
    source_type: Optional[str] = None
    processing_type: str = "CS"
    has_blueprint_image: bool = False
    has_materials_md: bool = False
    has_ifc_elements_json: bool = False
    has_ifc_grouped_json: bool = False
    # Карта MSSK-кодов из data/elements_mssk_nested.json:
    # code → {name, order} (для группировки превью по колонке «Код мсск»)
    mssk_code_map: Optional[Dict[str, Any]] = None
    # Карта материалов: GlobalId → {name, order, code}
    # (имя группы по data/materials_mssk_nested.json из поля
    #  «Свойство::IfcMaterialLayer::Name» / пар MGE_Material*;
    #  «Прочее»/«Многослойные»; code — МССК-код материала для отображения
    #  в скобках). Используется в превью для группировки по материалу:
    #  АР — главный материал (L2), КР — монолитный/сборный ж/б (L3).
    materials_group_map: Optional[Dict[str, Any]] = None


class RestoreResponse(CamelModel):
    check_status: Optional[str] = None
    source_files: Dict[str, str] = {}
    session_type: str = "processing"
    session_id: str
    status: str
    progress: int = 0
    progress_message: str = ""
    has_results: bool = False
    files: List[SessionFile] = []
    construction_types: Dict[str, str] = {}
    building_height: Optional[float] = None
    tsn_period_index: Optional[int] = None
    tsn_addition: Optional[int] = None
    # Высота этажа текущего запуска (АР)
    floor_height: Optional[float] = None
    selected_rows_count: int = 0
    source_type: Optional[str] = None
    processing_type: str = "CS"
    runs: Optional[List[Dict[str, Any]]] = None
    current_run_id: Optional[str] = None


class SelectRowsResponse(CamelModel):
    session_id: str
    status: str
    selected_rows: int
    processing_type: str = "CS"
    message: str


class FilterHeightResponse(CamelModel):
    session_id: str
    status: str
    building_height: float
    message: str


class HealthResponse(CamelModel):
    status: str
    timestamp: str


# ========== СХЕМЫ ДЛЯ РУЧНОЙ ЛЕГЕНДЫ ЧЕРТЕЖА (PDF) ==========
# Используются, когда в UI снят чекбокс «Автоматическое определение легенды»
# (autoLegend=false) и пользователь передал собственный список элементов
# легенды. На бэкенде в upload_ifc легенда принимается как сырой dict
# (JSON-строка в formData), эти схемы — для типизации/переиспользования
# в других ручках и при чтении legend.json.

class LegendItem(CamelModel):
    """Один элемент ручной легенды чертежа.

    Оба поля обязательны:
    - label — подпись (непустая строка);
    - image — data URL (base64) картинки или PDF;
    - type/filename — опциональные подсказки от клиента.
    """
    label: str = Field(..., min_length=1)
    image: str = Field(..., min_length=1)
    type: Optional[str] = None
    filename: Optional[str] = None


class ManualLegend(CamelModel):
    """Ручная легенда чертежа (когда autoLegend=false).

    Совпадает со структурой legend.json, который сохраняет session_manager
    в корне сессии. Минимум один элемент обязателен.
    """
    items: List[LegendItem] = Field(..., min_length=1)


# ========== СХЕМЫ ДЛЯ ПОДДЕРЖКИ МНОЖЕСТВЕННЫХ ЗАПУСКОВ ==========

class RunInfo(CamelModel):
    """Информация об одном запуске обработки"""
    run_id: str
    run_number: int
    status: str
    processing_type: str = "CS"
    selected_rows: Optional[List[int]] = None
    construction_types: Dict[str, str] = {}
    construction_materials: Dict[str, str] = {}
    building_height: Optional[float] = None
    grouped_data: Dict[str, Any] = {}
    files: List[SessionFile] = []
    created_at: str
    error: Optional[str] = None
    final_json_status: Optional[str] = None
    final_json_error: Optional[str] = None


class NewRunRequest(CamelModel):
    """Запрос на создание нового запуска"""
    row_indices: List[int]
    row_types: Dict[str, str] = {}
    row_materials: Dict[str, str] = {}
    building_height: Optional[float] = None
    grouped_data: Optional[Dict[str, Any]] = None
    processing_type: str = "CS"
    # Константы проекта для подбора работ (АР): {имя константы: значение}
    global_constants: Optional[Dict[str, str]] = None


class NewRunResponse(CamelModel):
    """Ответ при создании нового запуска"""
    session_id: str
    run_id: str
    run_number: int
    status: str
    processing_type: str = "CS"
    selected_rows: int
    message: str


class RunSwitchResponse(CamelModel):
    """Ответ при переключении на другой запуск"""
    session_id: str
    run_id: str
    run_number: Optional[int] = None
    processing_type: str = "CS"
    status: Optional[str] = None
    files: List[SessionFile] = []
    building_height: Optional[float] = None
    # Высота этажа запуска (АР)
    floor_height: Optional[float] = None


class RunsListResponse(CamelModel):
    """Список всех запусков сессии"""
    runs: List[RunInfo]
    current_run_id: Optional[str] = None
    total: int


class PositionLinkItem(CamelModel):
    """Позиция цифрового сборника для группы элементов"""
    id: int
    name: str = ""
    # Группа работ позиции по высоте здания («до 57», «более 57 до 75 м»,
    # «более 75 до 105 м» …) — параметр ?group= ссылки на карточку ЦС.
    # Пусто, если работы позиции от высоты не зависят либо высота здания
    # не определена (ссылка отдаётся без параметра).
    group: str = ""


class PositionLinkVariant(CamelModel):
    """Вариант ссылок для группы: контекст (часть здания + геометрия)"""
    part: str = ""
    geo: str = ""
    positions: List[PositionLinkItem] = []
    # Пояснение, почему позиций нет (работы не подходят высоте здания и т.п.)
    reason: str = ""


class PositionLinksResponse(CamelModel):
    """Ссылки на позиции цифрового сборника по группам элементов"""
    session_id: str
    ready: bool = False
    position_links: Dict[str, List[PositionLinkVariant]] = {}


# ========== СХЕМЫ ДЛЯ КОНСТАНТ ПОДБОРА РАБОТ (АР) ==========

class WorkConstantSchema(CamelModel):
    """Описание одной глобальной константы подбора работ
    (из data/works_classification.json)."""
    name: str
    title: str = ""
    values: List[str] = []
    default: Optional[str] = None
    affects: str = ""
    source: str = "constant"


class WorksConstantsResponse(CamelModel):
    """Схема констант подбора работ + значения, определённые по модели IFC
    и из файла ПОС."""
    session_id: str
    processing_type: str = "CS"
    constants: List[WorkConstantSchema] = []
    # Значения, автоматически определённые из IFC/Excel сессии
    detected: Dict[str, Any] = {}
    # Значения констант, найденные в файле ПОС (ПОС_глобальные_константы.json)
    pos_detected: Dict[str, Any] = {}
    # Разбор ПОС завершён (файл констант готов)
    pos_ready: bool = False
    # Имя загруженного файла ПОС
    pos_file_name: Optional[str] = None
    # Статус разбора ПОС: pos_processing / pos_completed / pos_error
    pos_status: Optional[str] = None
    # Значения констант, найденные в файле пояснительной записки
    # (ПЗ_глобальные_константы.json)
    pz_detected: Dict[str, Any] = {}
    # Разбор ПЗ завершён (файл констант готов)
    pz_ready: bool = False
    # Имя загруженного файла пояснительной записки
    pz_file_name: Optional[str] = None
    # Статус разбора ПЗ: pz_processing / pz_completed / pz_error
    pz_status: Optional[str] = None
    # Разбор ВОР (ведомость объёмов работ) завершён
    vor_ready: bool = False
    # Имя загруженного файла ВОР
    vor_file_name: Optional[str] = None
    # Статус разбора ВОР: vor_processing / vor_completed / vor_error
    vor_status: Optional[str] = None
    # Число извлечённых из ВОР записей (работ)
    vor_count: Optional[int] = None
    # Разбор ПД (проектная документация) завершён
    pd_ready: bool = False
    # Имя загруженного файла ПД
    pd_file_name: Optional[str] = None
    # Статус разбора ПД: pd_processing / pd_completed / pd_error
    pd_status: Optional[str] = None
    # Число извлечённых из ПД записей (характеристик элементов)
    pd_count: Optional[int] = None


class PosUploadResponse(CamelModel):
    """Ответ на загрузку файла ПОС."""
    session_id: str
    status: str
    message: str


# ========== СХЕМЫ ДЛЯ СБОРКИ ФИНАЛЬНОГО JSON ==========

# schemas.py - обновленные схемы для финального JSON

class FinalJsonBuildResponse(CamelModel):
    """Ответ при запуске сборки финального JSON"""
    session_id: str
    run_id: Optional[str] = None
    run_number: Optional[int] = None
    status: str
    processing_type: str = "CS"
    message: str


class FinalJsonStatusResponse(CamelModel):
    """Статус сборки финального JSON"""
    session_id: str
    run_id: Optional[str] = None
    run_number: Optional[int] = None
    status: str
    processing_type: str = "CS"
    error: Optional[str] = None


class FinalJsonResultResponse(CamelModel):
    """Результат сборки финального JSON"""
    session_id: str
    run_id: Optional[str] = None
    run_number: Optional[int] = None
    status: str
    processing_type: str = "CS"
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None