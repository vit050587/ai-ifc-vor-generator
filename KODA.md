# KODA.md — проект ai-ifc-vor-generator

Инструкционный контекст для ИИ-агентов и разработчиков, работающих с репозиторием.

> **ВАЖНО (действующие правила разработки):**
>
> **АКТИВНЫЙ РЕЖИМ РАЗРАБОТКИ: `АР`** — метка переключается на `КР` в зависимости
> от того, какой режим нужно разрабатывать. Правила активного режима: АР — §8.1–8.2,
> КР — §8.3–8.4; §8.5 — общие для обоих режимов.
>
> **Терминология режимов (переименование):** режим **КР переименован в «ЦС»
> («Цифровой сборник»)**, режим **АР — в «ИИ» («Искусственный интеллект»)**.
> Дополнительно введён третий режим — **«Архитектура» (публичный код `ARCH`)**,
> обрабатывающий только архитектурные решения. Все режимы обрабатывают одни и
> те же файлы (IFC/PDF), различается набор извлекаемых элементов и пайплайн
> подбора работ. Метки `АР`/`КР` в этом файле сохранены как внутренние
> обозначения тех же режимов: **АР ≡ ИИ**, **КР ≡ ЦС**; режим
> «Архитектура» — самостоятельный режим (подробнее — §1.1).
> **Документация:** обзор и общее описание — [`README.md`](./README.md);
> специализированные `readme_*.md` и `docs/` описывают отдельные режимы и
> функции (раздел 16 «Сопровождение документации»). В README.md входят разделы
> «Режим ЦС (CS)», «Режим ИИ (AI)», «Режим Архитектура (ARCH)», «Проверка ЦИМ
> модели», «Типовые ВОР, сверка и сметная форма», «Сравнение ведомостей
> объёмов работ».
>
> 1. Дальнейшая разработка ведётся **только в активном режиме** (АР/ИИ —
>    архитектурные решения, подбор через LLM; КР/ЦС — конструктивные решения,
>    подбор работ через API ТСН). Изменения
>    **не должны затрагивать неактивный режим** — его код меняется только по явному
>    запросу пользователя.
> 2. После **каждого** изменения, затрагивающего активный режим, обязательно
>    **актуализируется документация** — соответствующий раздел
>    [`README.md`](./README.md), в него вносятся описания внесённых изменений.
>    Документация всегда должна соответствовать текущему состоянию кода.
> 3. **Источник истины по режимам — [`README.md`](./README.md)** (АР — раздел
>    «Режим ИИ (AI)», КР — раздел «Режим ЦС (CS)»). Перед
>    любой правкой пайплайна активного режима нужно свериться с его разделом: он
>    описывает актуальный порядок модулей, создаваемые файлы и используемые
>    справочники `data/`. При расхождении кода и документации расхождение устраняется:
>    приводится в соответствие **документ** (при намеренном изменении поведения)
>    либо **код** (при случайной регрессии).
> 4. Подробные границы области активного режима, перечень затрагиваемых
>    модулей/справочников/артефактов и список «неприкосновенного» кода другого
>    режима — см. **§8 «Правила разработки»**.
> 5. **Типовые ВОР, сверка и сметная форма** — часть основной обработки (вкладка
>    «Обработка»): наряду с перечнем работ формируются типовые ведомости,
>    сверка, расчётная смета и итоговые отчёты. Отдельный API
>    `/api/vor-generation` (пакет
>    [`src/services/vor_generation/`](./src/services/vor_generation)) по-прежнему
>    формирует ВОР по типовому шаблону без подбора работ. Документация —
>    раздел «Типовые ВОР, сверка и сметная форма» [`README.md`](./README.md)
>    (источник истины); после каждого изменения обновляется этот раздел.
>    Правила — **§8.6**.
> 6. **Рабочая директория — это КОПИЯ сервиса, а не основной сервис.**
>    Разработка ведётся на этой копии; после завершения изменения переносятся
>    **вручную** в основной сервис, который работает в контейнере **Docker**
>    (см. §4.1). Учитывать это при любых правках: здесь нет автосинхронизации,
>    деплоя и CI/CD — перенос выполняет разработчик вручную.
> 7. **Режим «Архитектура» (`ARCH`)** — самостоятельный режим сервиса (вкладка
>    «Обработка», вариант «АР — Архитектурные решения»). Обрабатывает те же
>    файлы, что и ИИ, но только архитектурные элементы (без конструктивных
>    решений); использует собственные копии модулей в
>    [`src/services/architecture/`](./src/services/architecture). Его
>    **источник истины — [`README.md`](./README.md)** (раздел «Режим
>    Архитектура (ARCH)»);
>    после каждого изменения режима документ актуализируется. Правила — **§8.7**.

---

## 1. Обзор проекта

**ai-ifc-vor-generator** — веб-сервис, который формирует **ведомость объёмов работ
(ВОР)** и расчётную смету по IFC-моделям или чертежу PDF. Если загрузить ВОР и
смету застройщика, сервис сравнит их с расчётом и покажет расхождения по позициям.

Ключевые особенности:

- **Три режима обработки** (обрабатывают одни и те же файлы IFC/PDF —
  различается набор извлекаемых элементов и пайплайн подбора работ):
  - **ЦС** («Цифровой сборник», публичный код `CS`; ранее — КР/KR,
    «конструктивные решения»; ж/б конструкции: стены, колонны, перекрытия,
    балки и т. д.). Подбор работ выполняется через **внешний API цифрового
    справочника ТСН** (не через LLM).
  - **ИИ** («Искусственный интеллект», публичный код `AI`; ранее — АР/AR,
    «архитектурные решения»; окна, двери, покрытия, кровля, отделка и т. д.).
    Подбор таблиц работ — **детерминированный алгоритм** (`works_table_selector`,
    `data/algorithm.md`); сами работы — цифровой сборник (larix); финальный
    выбор работ по группам — **локальная LLM** (`works_final_selector` /
    `perechen_pipeline`); разбор ПОС/ПЗ/ВОР/ПД — LLM (`pd_parser`,
    `doc_pdf_parser`, `pd_full`); альтернативный подбор работ — по перечню
    сметчиков (`perechen_pipeline`).
  - **Архитектура** (публичный код `ARCH`) — только архитектурные решения
    (окна, двери, витражи, кровля, отделка, перила, мебель и т. п.) без
    конструктивных элементов (стены, колонны, перекрытия, балки, фундаменты,
    сваи, лестницы). Пайплайн подбора работ повторяет ИИ, но использует
    собственные копии модулей в
    [`src/services/architecture/`](./src/services/architecture)
    (см. раздел «Режим Архитектура (ARCH)» [`README.md`](./README.md)).
- **Основная обработка** (вкладка «Обработка»): одна кнопка запускает чтение
  модели, разбор документов, подбор работ, подготовку расчётной сметы
  `Смета_по_сформированному_перечню.xlsx` и доступных сравнений (итоговый отчёт
  по типовым ВОР, итоговый отчёт по сметам); см. §5.6 и раздел 14 `README.md`.
- **Асинхронная обработка**: после загрузки файла сервис сразу возвращает `sessionId`, тяжёлая обработка выполняется в фоновых потоках (`threading.Thread`), а первичная обработка IFC — в отдельном процессе Python (`ifc_worker.py`, `spawn`); пользователь опрашивает статус через API.
- **Два источника данных**: IFC (через `ifcopenshell`; можно загрузить несколько IFC — они собираются в рабочую модель `ifc_bundle.py`) или PDF-чертёж (через пайплайн машинного зрения `ai-blueprint-to-ifc`).
- **Хранилище без СУБД**: состояние сессий — JSON-файл `outputs/sessions.json` (потокобезопасный, атомарная запись); файлы результатов — файловая система `outputs/<session_id>/`.
- **Сравнение ведомостей объёмов работ** (отдельный режим, доступный только через API `/api/comparisons*`, отдельной вкладки нет): несколько моделей/чертежей (ЦС/ИИ) + ВОР заказчика → сопоставление работ и объёмов сформированного ВОР и ВОР заказчика (`comparison_manager`, `works_comparison/`) → отчёт JSON/Excel; см. §5.5.
- **Формирование ВОР по типовому шаблону** (API `/api/vor-generation`, пакет `src/services/vor_generation/`): IFC-модель + документы (ВОР застройщика, ПОС, ПЗ, ПД) → заполненный по типовому шаблону `data/Типовой ВОР по КР.xlsx` файл `Сформированный_ВОР.xlsx` (заполняются только объём и обоснование; подбор работ **не** выполняется); та же логика участвует в основной обработке; см. §5.6 и раздел «Типовые ВОР, сверка и сметная форма» `README.md`.
- **Проверка ЦИМ модели** (пакет `src/services/check_model/`, кнопка «Проверка ЦИМ» на вкладке «Обработка» для IFC; в общей сессии проекта или отдельным вызовом API): IFC-модель → `IFC_исходные_параметры.json/.xlsx` (тот же шаг, что в ЦС) → требуемые параметры КР по `data/kr_cim_attributes_rev5.1.json` сопоставляются с параметрами модели через LLM (`CHECK_MODEL_LLM_MODEL` → `NORMS_LLM_MODEL`) с детерминированным fallback → `Проверка_ЦИМ_модели.json/.xlsx` и отчёт; подбор работ **не** выполняется; см. §5.7 и раздел «Проверка ЦИМ модели» [`README.md`](./README.md).
- **Предпросмотр таблиц IFC кешируется** (`preview_cache.py` → `.ifc-preview.cache` в папке сессии, заголовок `X-Preview-Cache: hit|miss`).
- **Исходные файлы проекта**: `GET /api/session/<id>/download_sources` — ZIP исходников без сжатия по частям (`source_files.py`); доступно в истории и восстановленном проекте.
- **Авторизация** через flask-login (встроенные пользователи) + защита API.
- Развёртывание — **Docker Compose** (`web` + `ollama`), GPU NVIDIA; локальный запуск — Gunicorn (`gunicorn.conf.py`).

### 1.1. Коды режимов: ЦС/ИИ/Архитектура (CS/AI/ARCH) и легаси КР/АР (KR/AR)

Режимы переименованы/дополнены (публичные названия и коды):

| Публичный код | Название | Легаси-код | Бывшее название |
|---|---|---|---|
| `CS` | **ЦС** — Цифровой сборник | `KR` (также русские «КР») | КР — Конструктивные решения |
| `AI` | **ИИ** — Искусственный интеллект | `AR` (также русские «АР») | АР — Архитектурные решения |
| `ARCH` | **Архитектура** — только архитектурные решения | — | — (новый режим) |

Правила использования кодов:

- **Публичные коды `CS`/`AI`/`ARCH`** — в API (поле `processingType` запросов)
  и ответах сервера. Значение по умолчанию — `CS`; при интеграции публичный код
  передаётся явно. В веб-интерфейсе (вкладка «Обработка») переключатели
  «КР — Конструктивные решения» отправляют `processingType=AI`, а
  «АР — Архитектурные решения» — `processingType=ARCH`; изначально выбран КР.
  Старый код `AR` означает `AI`, для архитектуры нужен `ARCH`.
- **Легаси-коды `KR`/`AR`** (в т.ч. русские «КР»/«АР») по-прежнему
  **принимаются на входе** API и нормализуются к `CS`/`AI` — обратная
  совместимость со старыми клиентами и сохранёнными сессиями
  (`outputs/sessions.json`). Для режима «Архитектура» также принимаются
  значения `ARCHITECTURE`, `АРХ`, `АРХИТЕКТУРА`.
- **Внутренние коды пайплайна** — `KR`/`AR` для ЦС/ИИ (модули пайплайна
  `zero_step`, `group_excel`, `works_*`, `ifc_json_builder`,
  `ifc_reference_builder` и др. работают с ними без изменений) и `ARCH` для
  режима «Архитектура» (модули `src/services/architecture/`). Конвертация
  на границе — в `routes.py` через `src/core/modes.py`.
- **Центральный модуль кодов режимов** — [`src/core/modes.py`](./src/core/modes.py):
  `normalize_processing_type()` (вход → `CS`/`AI`/`ARCH`), `to_pipeline_type()`
  (`CS`/`AI`/`ARCH` → `KR`/`AR`/`ARCH` для пайплайна), `to_public_type()`
  (`KR`/`AR`/`ARCH` → `CS`/`AI`/`ARCH` для ответов),
  `public_session()`/`public_runs()` (маппинг `processing_type`
  сессий/запусков в ответах), `is_architecture()`/`is_ai_like()`,
  `MODE_NAMES` (человекочитаемые названия).
- Имена артефактов ЦС/ИИ (`final_result_KR.json`, `final_result_AR.json`,
  `perechen_kr*.xlsx` и др.) **не меняются**;
  для режима «Архитектура» добавляется `final_result_ARCH.json`.

---

## 2. Технологический стек

- **Backend**: Flask 3.1, gunicorn 26, flasgger (Swagger), Flask-Login
- **Валидация**: Pydantic 2 (схемы в `src/schemas.py`, ответы в camelCase)
- **IFC**: ifcopenshell 0.8.5 (парсинг, геометрия, экспорт GLB)
- **Данные/Excel**: pandas 3, openpyxl, PyMuPDF, pdf2image, pillow, opencv
- **LLM**: ollama (py-клиент), langchain/langgraph, промпты в `prompts/`
- **Машинное зрение**: ultralytics (YOLO OBB/layout/legend), supervision,
  DINO (TorchScript), transformers (VLM `GreenMap/qwen3-vl-4b-ru-blueprint-extractor`)
- **Прочее**: pymorphy3, fuzzywuzzy, requests, httpx, tenacity, shapely
- **Инфраструктура**: Docker / docker-compose, Nginx (проксирование `/ifc-vor/`), CUDA 12.9, Python 3.11

Пакеты зафиксированы с точными версиями в `requirements.txt`.

---

## 3. Структура проекта

```
ai-ifc-vor-generator/
├── Dockerfile                 # Образ сервиса (CUDA 12.9, Python 3.11, torch cu126)
├── docker-compose.yml         # Сервисы: ollama (GPU, порт 11450→11434) + web (6001→6000)
├── nginx.conf                 # Проксирование /ifc-vor/ → http://127.0.0.1:6001
├── Makefile                   # make up / down / restart / logs / clean
├── gunicorn.conf.py           # Один рабочий процесс, параметры HTTP и потоков
├── requirements.txt           # Python-зависимости (пиннинг версий)
├── .env                       # Переменные окружения (НЕ коммитить/не выводить в логи)
├── graphify-out/              # Граф проекта, интерактивная карта и отчёт
│
├── src/                       # Основной сервис (Flask)
│   ├── __init__.py            # create_app(): конфиг, LoginManager, blueprint, Swagger
│   ├── wsgi.py                # Точка входа gunicorn (app = create_app())
│   ├── routes.py              # Все HTTP-эндпоинты (REST API)
│   ├── schemas.py             # Pydantic-схемы запросов/ответов (CamelModel)
│   ├── templates/
│   │   └── index.html         # Веб-интерфейс (SPA на JS)
│   ├── static/final_report/   # Интерактивные отчёты по типовым ВОР и сметам
│   ├── core/
│   │   ├── config.py          # Конфигурация из env (пути, модели, API; Dataclass Config)
│   │   ├── logger.py          # setup_logger() — консоль + файловый лог
│   │   ├── modes.py           # Коды режимов CS/AI/ARCH и их конвертация в KR/AR/ARCH
│   │   ├── prompt_manager.py  # Загрузка .txt промптов из prompts/ (works_comparison)
│   │   ├── cache_manager.py   # Обёртка дискового кеша (сравнение ВОР, адреса/OSM)
│   │   └── keycloak.py        # Провайдер Bearer-токена Keycloak (client_credentials)
│   ├── tools/
│   │   └── tsn/               # Подготовка сборников ТСН (CLI: parse_coeffs, parse_norms,
│   │                          #   tech_part, grid, refs, resolve, assemble, build, validate)
│   └── services/              # Бизнес-логика и пайплайн
│       ├── session_manager.py # SessionManager: сессии, runs, фоновые потоки, sessions.json,
│       │                      #   проверка ЦИМ (check_project / process_check_model),
│       │                      #   пересборка final JSON, разбор ПОС/ПЗ, position_links, 3D-GLB
│       ├── ifc_worker.py      # Первичная обработка IFC в отдельном процессе (spawn)
│       ├── ifc_bundle.py      # Сборка рабочей модели из нескольких IFC (Контроль_моделей_IFC.json)
│       ├── ifc_project.py     # Адрес проекта из пространственных сущностей IFC
│       ├── ifc_quantities.py  # Единый выбор физического объёма (Количество::Объём_м3 и др.)
│       ├── preview_cache.py   # Кеш предпросмотра таблиц IFC (.ifc-preview.cache, X-Preview-Cache)
│       ├── source_files.py    # Исходные файлы проекта: имена, ZIP без сжатия
│       ├── final_report.py    # Данные итогового отчёта по типовым ВОР, решения эксперта
│       ├── estimate_export.py # Расчёт сметы по перечню и запись Excel
│       ├── estimate_comparison.py # Сравнение смет и сохранение отчёта
│       ├── estimate_conditions.py # Проверка условий проекта (work_conditions и др.)
│       ├── ifc_estimate.py    # Пересчёт сметы по обмерам IFC без правки перечня
│       ├── moscow_zone.py     # Зоны ТСН Москвы (кольца/улицы, Nominatim/Overpass, кеш)
│       ├── project_xml.py     # Текст проектной документации из XML (вместо PDF)
│       ├── workbook_notes.py  # Лист «Пояснения» вместо плавающих примечаний Excel
│       ├── zero_step.py       # Извлечение элементов из IFC (КР/АР/ARCH), нормализация, XLSX
│       ├── ifc_raw_dump.py    # «Сырой» дамп свойств/QTO/материалов + расчёт по bbox
│       ├── selection_template_builder.py # АР: заполнение шаблона параметров подбора (data/selection_parameters.json + карта соответствия) по каждому элементу → Параметры_подбора_элементов.json
│       ├── ifc_reference_builder.py # JSON-справочники (все элементы / группы); split_leaf_groups_by_part
│       ├── works_table_selector.py  # АР: детерминированный подбор таблиц работ (8 шагов data/algorithm.md)
│       ├── works_fetcher.py        # АР: работы из цифрового сборника (larix): период ТСН → period.json, работы таблиц → Подобранные_работы.json, детальные параметры позиций
│       ├── works_final_selector.py # АР: финальный подбор работ через LLM (v13.2: по каждой таблице — ровно одна работа; предфильтрация/ранжирование, fallback — ближайшая) → Финальный_перечень_работ.json/.xlsx
│       ├── perechen_kb.py     # АР: база знаний перечня сметчиков (data/perechen_kr.xlsx) — подбор работ/расценок + LLM
│       ├── perechen_pipeline.py     # АР: финальный подбор по перечню (WORKS_SELECTOR=perechen) → Финальный_перечень_работ.json/.xlsx + analytic.json
│       ├── local_works.py / local_resources.py # АР: локальный справочник расценок/ресурсов (кеши из price_cost.xlsx)
│       ├── tsn_coeffs.py      # АР: поправочные коэффициенты сборников ТСН (data/tsn/*.json)
│       ├── pd_full.py         # АР: полный разбор ПОС/ПЗ (≈40 параметров) → pd_full.json
│       ├── ifc_features.py    # АР: признаки геометрии IFC (криволинейность/радиус, наклон, отметки, высота этажа)
│       ├── doc_facts.py       # АР: факты из ВОР/ПД (класс бетона B/W/F, класс арматуры, объёмы, сверка) 
│       ├── vor_comparison.py        # АР: сравнение работ/объёмов ВОР заказчика и сформированного перечня → Сравнение_ВОР_и_перечня.xlsx/.json
│       ├── ifc_json_builder.py      # Сборка финального JSON (final_result_AR.json / final_result_KR.json) + enrich_group_levels
│       ├── position_links.py  # Ссылки на позиции цифрового сборника (position_links.json, КР)
│       ├── pd_parser.py       # Разбор PDF ПОС/ПЗ через LLM → ПОС/ПЗ_глобальные_константы.json (+ LLMClient)
│       ├── doc_pdf_parser.py  # Разбор PDF ВОР/ПД через LLM (+ extract_vor_rows, vor_to_xlsx/pd_to_xlsx)
│       ├── works_cost.py      # Расчёт/форматирование стоимости работ финального перечня (КР и АР)
│       ├── group_excel.py     # Группировка элементов (КР: Часть здания→МССК→Материал→Тип→Геометрия; АР: Часть здания→МССК→Материал→Наименование)
│       ├── api_works_lookup.py# Подбор работ через API ТСН (КР)
│       ├── materials_lookup.py# Карта МССК-кодов материалов (АР)
│       ├── mssk_lookup.py     # Карта МССК-кодов элементов
│       ├── pdf_processor.py   # Обёртка пайплайна обработки PDF
│       ├── kb_inspect.py / kb_model.py / kb_etalon.py # Вспомогательные инструменты проверки базы знаний и эталона
│       ├── comparison_manager.py   # Сравнение ВОР: оркестратор comparison-сессий (session_type='comparison')
│       ├── comparison_documents.py # Сравнение ВОР: resolve_constants, material_choices (уточнение МССК-кодов)
│       ├── comparison_vor.py       # Сравнение ВОР: компактный отчёт сравнения (prepare_report, reportVersion=3)
│       ├── vor_parser.py           # Сравнение ВОР: локальный парсер ВОР заказчика (PDF/XLSX) по заголовкам колонок
│       ├── serializer.py      # Экспорт IFC → GLB (3D-модель по запросу)
│       ├── architecture/      # Режим «Архитектура» (ARCH): собственные копии модулей ИИ
│       │                      #   (zero_step с ELEMENT_TYPES_ARCH, group_excel, works_table_selector,
│       │                      #   works_fetcher, works_final_selector, ifc_json_builder, ifc_features,
│       │                      #   selection_template_builder, ifc_reference_builder, works_cost,
│       │                      #   ifc_raw_dump, work_height) + модули архитектурной типовой ВОР:
│       │                      #   typical_vor, typical_reference, area_recovery, rate_constraints,
│       │                      #   table_matching, component_selection, coefficient_selection,
│       │                      #   ai_selection, catalogue_context, document_context, names,
│       │                      #   quantity_fields — см. README.md
│       ├── works_comparison/  # Пакет сравнения позиций смет заказчика с позициями IFC
│           │                  #   (нормализация единиц, группировка, сопоставление по шифру/семантике/
│           │                  #   конструкциям, LLM-валидация через Ollama, промпты prompts/);
│           │                  #   ПОДКЛЮЧЁН к сервису через comparison_manager (режим «Сравнение ВОР»)
│           ├── processor.py        # Оркестратор сравнения: позиции смет ↔ позиции IFC
│           ├── positions_extractor.py / ifc_positions_extractor.py # Извлечение позиций
│           ├── positions_processor.py / ifc_positions_processor.py # Нормализация единиц и группировка
│           ├── compare_positions_groups.py # Сравнение групп по нормализованным ключам
│           ├── semantic_matching.py / construction_matching.py # Сопоставление без шифров (LLM/правила)
│           ├── work_group_validator.py    # LLM-валидация групп (validate_material/validate_work)
│           ├── validation_result_former.py# Формирование результата → debug/ifc_comparison
│           ├── units.py / normalization_functions.py # Единицы измерения и нормализация
│           ├── ollama_service.py / config.py / utils.py и др.
│       └── vor_generation/    # Пакет «Типовые ВОР, сверка и сметная форма» (основная обработка + API
│           │                  #   /api/vor-generation): IFC + документы → типовые ведомости, сверка,
│           │                  #   расчётная смета; подбор работ НЕ выполняется — см. §5.6 и README.md
│           ├── builder.py     # Сборка ВОР из IFC/документов (build_vor)
│           ├── customer_vor.py # Приведение ВОР заказчика к типовой структуре
│           ├── session_typical.py # Сводка/кеш типовых ВОР в сессии (typical_vor?saved=1)
│           ├── template.py, typical_fill.py, mapping.py, elements.py, documents.py
│           ├── quantity.py, rates.py, reconcile.py, allocation.py, source_totals.py
│           ├── source_rebar.py, source_blocks.py, source_auxiliary.py, customer_scope.py
│           ├── stair_assemblies.py, stair_grouping.py, stair_comparison.py, stair_report.py
│           ├── foundation_matching.py, object_layout.py, object_matching.py, group_matching.py,
│           │   group_comparison.py, section_reports.py, model_links.py, saved_comparisons.py
│           ├── estimate_parameters.py, formation_cache.py, precast_quantities.py, thickness.py
│           ├── manager.py     # VorGenerationManager: жизненный цикл задачи API (фон, статусы)
│           └── __init__.py    # Экспорт VorGenerationManager, build_vor
│       └── check_model/       # Пакет «Проверка ЦИМ модели» (вкладка «Обработка», IFC)
│           │                  #   IFC → IFC_исходные_параметры.json/.xlsx → требуемые параметры
│           │                  #   по data/kr_cim_attributes_rev5.1.json → Проверка_ЦИМ_модели.json/.xlsx;
│           │                  #   подбор работ НЕ выполняется — см. §5.7 и README.md
│           ├── requirements.py # Загрузка требований, выбор набора по IFC-классу/МССК/PredefinedType
│           ├── llm_client.py  # Клиент Ollama для сопоставления (CHECK_MODEL_LLM_MODEL → NORMS_LLM_MODEL)
│           ├── mapping.py     # Карта «требуемый RUS_* → колонка + преобразование»: LLM + детерминированный
│           │                  #   fallback, проверка ответа, кеш cache/check_model/mapping_cache.json
│           ├── geometry.py    # По-элементный добор геометрических параметров (QTO/bbox, формулы класса)
│           ├── grouping.py    # Группировка для превью по иерархии типового ВОР (кеш ..._группы.json)
│           ├── formwork.py    # Площадь опалубки по виду конструкции (монолитный ж/б)
│           ├── pipeline.py    # Оркестратор проверки и формирование отчёта
│           └── __init__.py    # Экспорт run_check_model, load_requirements
│
├── ai-blueprint-to-ifc/       # Пайплайн машинного зрения для PDF-чертежей
│   ├── config.py              # Settings (Pydantic BaseSettings), профили YOLO, пороги
│   ├── processor.py           # Оркестратор обработки чертежа (класс Processor)
│   ├── pdf_prcoessor.py       # Конвертация PDF → изображения, тайлы (опечатка в имени)
│   ├── walls_processor.py     # Детекция стен (YOLO OBB)
│   ├── hatching_processor.py  # Анализ штриховок и расшифровка материалов
│   ├── dino_service.py        # DINO-модель (сравнение символов легенды)
│   ├── yolo_service.py        # Обёртка над YOLO/ultralytics
│   ├── transformer_service.py # VLM (GreenMap qwen3-vl) для извлечения данных
│   ├── ollama_service.py      # Обёртка над Ollama (VLM Qwen3-VL)
│   ├── layout_processor.py    # Детекция layout (чертёж/легенда)
│   ├── legend_layout_processor.py # Разбор строк легенды
│   ├── drawing_statistics_analyzer.py # Статистика уверенности обработки
│   ├── result_former.py       # Формирование DataFrame результатов
│   ├── rectangle_utils.py     # Работа с OBB-прямоугольниками
│   ├── draw_geometry.py       # Отрисовка размеченных чертежей
│   ├── dino_train_creator.py  # Подготовка данных для обучения DINO
│   ├── models/                # Веса ML-моделей (yolo_walls_obb.pt, yolo_layout.pt,
│   │                          #   yolo_legend_layout.pt, dino_hatching.pt)
│   ├── prompts/               # Промпты VLM для чертежей (get_scale.txt, get_text_from_image.txt)
│   └── logger.py, utils.py, run.py, debug_manager.py  # Вспомогательные модули
│
├── prompts/                   # Промпты LLM: validate_material.txt, validate_work.txt —
│                              #   пакет works_comparison/ (через src/core/prompt_manager.py);
│                              #   element_analyze.txt — legacy (не используется); промпты
│                              #   основного пайплайна (pd_parser, works_final_selector) встроены в модули
│
├── data/                      # Справочники (только чтение; часть файлов — изменяемый кеш)
│   ├── algorithm.md                          # Спецификация 8-шагового алгоритма подбора работ (АР)
│   ├── perechen_kr.xlsx, perechen_kr_1.xlsx  # Перечни работ (ЦС; perechen_kr — база знаний подбора ИИ)
│   ├── perechen_ar.xlsx                      # Legacy-перечень прежнего 4-этапного пайплайна АР (не используется)
│   ├── koefs.xlsx                            # Нормы расхода (корректировка объёма, ЦС и ИИ)
│   ├── price_cost.xlsx                       # Стоимость расценок (ЦС — fallback; ИИ — локальный справочник)
│   ├── ifc_to_collections.json               # Правила IfcClass (+PredefinedType) → сборники (ИИ/ARCH)
│   ├── msck_elements_compact.json            # Дерево МССК-элементов (ИИ/ARCH, шаг 3 подбора)
│   ├── tree_work_compact.json                # Дерево сборников ГЭСН/ТСН-2001 с таблицами (ИИ/ARCH)
│   ├── works_classification.json             # Классификация сборников + схема 10 констант (ИИ/ARCH)
│   ├── params_registry.json                  # Реестр параметров ПОС/ПЗ для LLM-извлечения (ИИ/ARCH)
│   ├── selection_parameters.json             # Перечень параметров подбора работ — шаблон по элементам
│   ├── selection_parameters_mapping.json     # Карта «параметр шаблона → ключи дампа / слова / константы»
│   ├── tsn/                                  # Разобранные сборники ТСН (поправочные коэффициенты)
│   ├── tsn_supplements/                      # Доп. правила и замены пунктов сборников главы 3
│   ├── tsn_general/<дополнение>.json         # Правила ТСН-2001.12 по редакциям (дополнения 66–83)
│   ├── architecture_vor_reference.json       # Справочник типовой ведомости АР
│   ├── moscow_rings.geojson / moscow_streets.geojson # Границы зон ТСН Москвы (OSM)
│   ├── comparison_vor_template.xlsx          # Шаблон иерархии ВОР для отчёта сравнения
│   ├── kr_cim_attributes_rev5.1.json         # Требования к параметрам ЦИМ по IFC-классам
│   ├── cim_value_rules.json                  # Допустимые значения атрибутов ЦИМ (проверка качества)
│   ├── Типовой ВОР по КР.xlsx                # Типовой шаблон ВОР, лист «ВОР КР_ЖС» (§5.6)
│   ├── Типовой ВОР по КР с расценками.xlsx / Типовой ВОР КР расценки*.json
│   ├── catalog_tsn.json, etalon.xlsx         # Каталог ТСН, эталон проверки качества подбора
│   ├── kb_cache.json, tsn_decisions_cache.json, pd_full_cache_v2.json,
│   │   doc_facts_cache.json, rate_fix_cache.json, tsn_conflicts_cache.json # Кеши LLM-решений
│   ├── local_works.json, local_resources.json, local_norms.json # Кеши локального справочника расценок
│   ├── elements_mssk.xlsx / elements_mssk_nested.json  # МССК-справочник элементов
│   ├── materials_mssk.xlsx / materials_mssk_nested.json # МССК-справочник материалов
│   └── ifc_models/*.ifc                      # Тестовые IFC-модели пяти проектов (проверка ЦИМ)
│
├── cache/                     # Дисковые кеши: check_model/mapping_cache.json,
│                              #   customer_document_imports/, joblib/
├── uploads/                   # Загруженные пользователем файлы (по сессиям)
├── outputs/                   # Результаты обработки
│   ├── sessions.json          # «База» всех сессий (состояние, runs, файлы, сравнения)
│   ├── _doc_cache/            # Кеш разбора ПОС/ПЗ/ВОР/ПД по SHA-256 (служебный)
│   ├── <session_id>/          # Сессия обработки (в т. ч. .ifc-preview.cache, check_model/)
│   │   ├── original/          # Исходные файлы (IFC/PDF, Excel, GLB, разметки)
│   │   ├── run_<NNN>/         # Результаты запуска NNN
│   │   └── ...справочные и промежуточные JSON/XLSX...
│   ├── <comparison_id>/       # Сессия сравнения ВОР (session_type='comparison')
│   │   ├── models.json        # ВОР по каждой модели (final_result_* + sourceFile)
│   │   ├── estimates.json     # Разобранные ВОР заказчика
│   │   └── result.json / result.xlsx  # Отчёт сравнения
│   └── <job_id>/              # Задача формирования ВОР (session_type='vor_generation', §5.6)
│       ├── Сформированный_ВОР.xlsx    # Итоговый заполненный ВОР
│       ├── vor_generation.json        # Статистика сборки
│       └── IFC_исходные_параметры.json/.xlsx  # Сырой дамп модели
│
├── docs/                      # Манифест синхронизации диаграммы (diagram-sync*.json,
│                              #   readme-blocks*.json)
├── KODA.md                    # Настоящий файл (инструкция для агентов)
├── README.md                  # Обзор и общая документация; специализированные readme_*.md
│                              #   и docs/ описывают отдельные режимы/функции (правила §8.2, 8.4, 8.6, 8.7)
├── instruction.md / instruction_ai.md  # Инструкции для пользователя сервиса
├── .venv/                     # Локальное виртуальное окружение Python
└── .gitignore, .gitattributes, ai-ifc-vor-generator.code-workspace
```

Примечания:

- `.env` содержит секреты (токены, пароли Keycloak) — **не** выводить в логи, не коммитить.
- `models/` в `ai-blueprint-to-ifc` — веса ML-моделей, изменение запрещено, только использование.

---

## 4. Сборка и запуск

### 4.1. Docker (основной способ)

Требования: Docker + Docker Compose, GPU NVIDIA (CUDA). Порт наружу — `6001`
(внутри `6000`), Ollama — `11450` (внутри `11434`).

```bash
make up        # собрать и запустить (docker-compose up -d --build + follow логи)
make down      # остановить
make restart   # перезапустить (down + up)
make logs      # логи всех сервисов
make clean     # остановить и удалить volumes (внимание: удаляет ollama_data)
```

Docker запускает один процесс Gunicorn с четырьмя потоками; при запуске из корня
проекта Gunicorn читает `gunicorn.conf.py` (по умолчанию восемь потоков). В обоих
вариантах сервер ждёт следующий HTTP-запрос на соединении 15 секунд.

### 4.2. Локальная разработка вне Docker (рабочая копия сервиса)

> **Это рабочая КОПИЯ сервиса.** Разработка ведётся здесь (локальный Flask),
> а готовые изменения переносятся **вручную** в основной сервис, работающий
> в контейнере Docker (§4.1). Автосинхронизации, деплоя и CI/CD между копией
> и основным сервисом нет — перенос выполняет разработчик вручную.

- Виртуальное окружение `.venv/` (все команды — только через него).
- Запуск из корня: `./.venv/bin/gunicorn -c gunicorn.conf.py src.wsgi:app`
  (по умолчанию `127.0.0.1:6001`; адрес задаётся `GUNICORN_BIND`). Для соседних
  экземпляров задавайте разные `SESSION_COOKIE_NAME`, каталоги данных и
  `SESSIONS_FILE`.
- Установка зависимостей: `./.venv/bin/pip install -r requirements.txt`.
- Запуск скриптов: `./.venv/bin/python <script.py>`.
- Запуск отдельного модуля: `./.venv/bin/python -m <модуль>`.
- Вне Docker Ollama должна быть доступна по `OLLAMA_BASE_URL`; сам Ollama не запускается вручную — только через docker-compose.

### 4.3. Тестирование

Готовая тестовая инфраструктура (директория `tests/`) **отсутствует**. При добавлении новой логики желательно сопровождать её тестами в стиле проекта.

### 4.4. Доступные точки

- Веб-интерфейс: `/ifc-vor/`
- Swagger UI: `/ifc-vor/docs`, спецификация: `/ifc-vor/apispec.json`
- Здоровье: `GET /ifc-vor/api/health`

### 4.5. Выбор LLM-модели по задачам

Без переопределений все задачи используют `yandex/YandexGPT-5-Lite-8B-instruct-GGUF:latest`
(`default_model` в `src/core/config.py`, `NORMS_LLM_MODEL`). Для отдельных задач
задаются переменные `.env`; пустые значения игнорируются (используется общая модель).

| Задача | Поле Config | Переменная |
|---|---|---|
| Общая модель по умолчанию | `default_model` | `NORMS_LLM_MODEL` |
| Подбор работ, таблиц и расценок (в т. ч. типовой ВОР) | `works_model` | `WORKS_LLM_MODEL` |
| Коэффициенты ТСН (включая Архитектуру) | `coefficients_model` | `COEFFICIENTS_LLM_MODEL` |
| Чтение ПОС/ПЗ/ВОР/ПД и извлечение фактов | `documents_model` | `DOCUMENTS_LLM_MODEL` |
| Импорт документов заказчика с ИИ | `customer_documents_model` | `CUSTOMER_DOCUMENTS_LLM_MODEL` |
| Сопоставление ВОР и обоснование расхождений | `comparison_model` | `COMPARISON_LLM_MODEL` |
| Запросы клиента проверки ЦИМ | `check_model` | `CHECK_MODEL_LLM_MODEL` |
| Заключение проверки ЦИМ | `check_summary_model` | `CHECK_SUMMARY_LLM_MODEL` |

### 4.6. Первичная обработка IFC и предпросмотр

- В процессе Gunicorn остаются HTTP и реестр сессий; каждая модель обрабатывается
  временным процессом Python (`spawn`, `ifc_worker.py`), в реестр пишет только
  родитель. Одновременно выполняется до трёх первичных расчётов IFC
  (`IFC_MAX_PARALLEL`, минимум 1), остальные ждут очереди. Передача IFC и
  приложений — буфер 1 МиБ.
- Предпросмотр таблиц IFC кешируется в `.ifc-preview.cache` (папка сессии):
  `GET /api/session/<id>/preview` возвращает заголовок `X-Preview-Cache: hit|miss`.
  Кеш пересчитывается при смене режима/типов конструкций, изменении таблицы,
  выгрузок параметров или справочников; при изменении формата ответа или логики
  расчёта увеличивается `VERSION` в `src/services/preview_cache.py`. Предпросмотр
  PDF не кешируется.

---

## 5. Пайплайн обработки

### 5.1. Уровень сессии/запусков

1. **Загрузка файла** → `POST /api/upload_ifc` (multipart/form-data, `processingType=CS|AI|ARCH`; легаси `KR|AR` принимаются как синонимы; несколько IFC — повтором поля `file`; для PDF — `autoLegend`, `legend`; продолжение после проверки ЦИМ — `checkedSessionId` без файлов). Возвращает `sessionId` + `status`.
2. **Фоновая обработка**: `SessionManager._process_ifc_bg` (для IFC) или `SessionManager._process_pdf_bg` (для PDF); первичная обработка IFC — в отдельном процессе `ifc_worker.calculate`, несколько IFC собираются в рабочую модель `ifc_bundle`.
3. Статус `selecting_rows` — пользователь смотрит превью `ДЛЯ_СМЕТЧИКА_исправленный.xlsx`, указывает части здания/материалы/высоту (по умолчанию выбираются все элементы).
4. **Выбор строк** → `POST /api/session/<id>/select_rows` (или `new_run`) → создаётся `run_<NNN>/` и в фоновом потоке запускается конвейер `_run_processing_pipeline_in_run`. Прерванный расчёт можно продолжить (`POST /api/session/<id>/resume`).
5. Каждый запуск хранит собственные файлы в `run_<NNN>/`; пользователь может переключаться между запусками (`switch_run`).
6. Просмотр/скачивание файлов (`download`, `download_all`), исходники (`download_sources`), для IFC — 3D-модель GLB по запросу; переименование проекта — `PATCH /api/session/<id>`.

### 5.2. Исходный источник: IFC

`zero_step(ifc_path, output_folder=..., processing_type=...)`:
- Извлечение элементов по IFC-классам: КР — `IfcWall`, `IfcFooting`, `IfcSlab`, `IfcColumn`, `IfcBeam`, `IfcStair`, `IfcPile`, `IfcCovering` (изоляция) и др.; АР — расширенный набор: окна, двери, кровля, покрытия, перила, мебель, прокси-элементы и др.; ARCH — только архитектурные классы (`ELEMENT_TYPES_ARCH`).
- Нормализация характеристик, расчёт количеств QTO/по bbox (`ifc_raw_dump._compute_bbox_quantities`, общий выбор объёма `ifc_quantities`).
- Формирование XLSX-таблиц `ДЛЯ_СМЕТЧИКА_исправленный.xlsx`; сырой дамп `IFC_исходные_параметры.xlsx/.json`; JSON-справочники `ifc_elements_output.json`, `ifc_raw_elements_grouped.json`; адрес проекта `ifc_project.extract_address`.

### 5.3. Исходный источник: PDF (машинное зрение)

`src/services/pdf_processor.process_pdf` → конвейер `ai-blueprint-to-ifc/processor.py`:
- Конвертация PDF → изображения/тайлы, детекция стен (YOLO OBB), layout, легенды.
- Анализ штриховок и расшифровка материалов (DINO + VLM Qwen3-VL), масштабы/легенды.
- Результат — те же Excel/JSON, что и для IFC, плюс размеченный чертёж (`blueprint_painted.png`) и условные обозначения (`materials_colors.md`); в интерфейсе доступны «Разметка чертежа» и «Легенда чертежа», если соответствующие файлы созданы.
- Объединение номерных листов (`Данные_N` → `Данные`). `pdf_processor.py` перед импортом процессора задаёт `MODELS_DIR` по умолчанию в `ai-blueprint-to-ifc/models`; Docker Compose монтирует каталог моделей в `/external/models`.

### 5.4. Подбор работ

- **КР**: применение материалов → группировка `group_excel.process_ifc_excel_mssk` (**Часть здания → МССК → Материал → IFC-тип → Геометрия → Материал/Бетон**) → разделение смешанных групп по частям здания (`split_leaf_groups_by_part`) → `ifc_reference_builder.build_reference_output` → `selected_elements_grouped.json` → POST-запросы в API ТСН (`digital-collection/building-elements/positions`; группы сборного ж/б пропускаются) → фильтрация по высоте здания, отбор позиций → формирование `ОБЩИЙ_Финальный_перечень_работ.xlsx` (объём корректируется по `koefs.xlsx`, стоимость — API `works/resources`, fallback `price_cost.xlsx`).
- **АР**: детерминированный алгоритм по `data/algorithm.md` + финальный LLM-подбор:
  1. применение материалов пользователя → `materials.json`, фильтрация выбранных строк → `filtered_elements.xlsx`;
  2. группировка `group_excel.process_ifc_excel_ar` (**Часть здания → МССК → Материал → Наименование**; часть — строго по числовому индикатору «Этажа») → `Дерево_проекта_выбранные_элементы.xlsx`, `filtered_elements_grouped_AR.json`, `Дерево_проекта.xlsx` (всё здание), `ДЛЯ_СМЕТЧИКА_сгруппированный.xlsx`, `building_parts.json`;
  3. `works_table_selector.build_works_tables_json` — 8 шагов алгоритма (нормализация элемента, сборники-кандидаты по `ifc_to_collections.json`, уточнение по МССК, переключатель технологии, выбор таблиц по ключевым словам, правила по сборникам COMPLEX/SEPARATE, 10 констант проекта, объёмы QTO; для ж/б монолита в COMPLEX-режиме дополнительно SEPARATE-пакет отдела 1.2) → `Подобранные_таблицы_работ.json`;
  4. `works_fetcher.fetch_and_save_works` — работы из цифрового сборника (larix): актуальный период ТСН (`baseTypeCode=TSN`, «индекс» в `title`, максимальный `dateStart`) → `period.json` (корень сессии); работы по шифрам подобранных таблиц (`catalog/work-process/list`) → `Подобранные_работы.json` (в `run_<NNN>/`; ошибка API не прерывает запуск);
  5. `works_final_selector.select_final_works` (v13.2) — финальный подбор через LLM: листовые группы (разделённые по частям здания `split_leaf_groups_by_part`, строго по числовому индикатору «Этажа»); работы каждой таблицы элемента-представителя предфильтруются (анти-слова, «семейные» фильтры, часть здания, высота, геометрия) и ранжируются; LLM выбирает **ровно одну работу в каждой таблице**, fallback — ближайшая по толщине; объёмы — по правилам КР из агрегатов группы (объём/площади/длина швов/опалубка/арматура, корректировка `koefs.xlsx`); разбивка стоимости (ЗП/ЭМ/МР) — детальные параметры позиций larix → `Финальный_перечень_работ.json` + `.xlsx` (структура КР);
  6. `ifc_json_builder.build_final_json` → `final_result_AR.json`.
- **Результаты запуска** — перечень работ, расчётная смета `Смета_по_сформированному_перечню.xlsx` и доступные сравнения (типовые ВОР, сравнение смет); в ЦС — `ОБЩИЙ_Финальный_перечень_работ.xlsx`, в ИИ — `Финальный_перечень_работ.xlsx`; остальные артефакты (`selected_elements_grouped.json`, `final_result_*.json`, справочные JSON, промежуточные файлы) остаются на диске (`run_<NNN>/`, корень сессии).
- Опционально (АР): разбор PDF ПОС/ПЗ (`pd_parser.py` через LLM по `data/params_registry.json`) → `ПОС_глобальные_константы.json` / `ПЗ_глобальные_константы.json`; разбор PDF ВОР/ПД (`doc_pdf_parser.py`) → `ВОР_ведомость_объемов_работ.json/.xlsx`, `ПД_характеристики_элементов.json/.xlsx`; полный разбор ПОС/ПЗ (`pd_full.py`) → `pd_full.json`; факты ВОР/ПД (`doc_facts.py`). Константы (схема `works_classification.json` + доп. `floor_height`, `soil_group`, `movement_distance`, `crane_capacity`, `bucket_capacity`, `equipment_power`) подставляются в подбор работ и в шаблоны параметров. Сравнение ВОР заказчика и сформированного перечня (`vor_comparison.py`) → `Сравнение_ВОР_и_перечня.xlsx/.json` — отдельно через API (`/compare_vor`) и CLI; основная обработка готовит отчёт по типовым ведомостям (см. §5.6).
- Альтернативный подбор работ АР — по перечню сметчиков (`WORKS_SELECTOR=perechen`, задан в `.env`; при отсутствии переменной код использует `llm`): `perechen_pipeline.py` + `perechen_kb.py` (база знаний `data/perechen_kr.xlsx`, локальный справочник расценок `price_cost.xlsx` через `local_works.py`/`local_resources.py`, поправки ТСН `tsn_coeffs.py`) → `Финальный_перечень_работ.json/.xlsx` + `analytic.json`.
- На этапе 0 (после `zero_step`) заполняется универсальный шаблон параметров подбора: `selection_template_builder.py` по каждому элементу сырого дампа (`data/selection_parameters.json` + карта `data/selection_parameters_mapping.json`) → `Параметры_подбора_элементов.json` в корне сессии.
- Все артефакты (XLSX, JSON, дампы) сохраняются в `run_<NNN>/` каждого запуска.

### 5.5. Сравнение ведомостей объёмов работ (comparison-сессии)

Отдельный режим сервиса (только API `/api/comparisons*`, отдельной вкладки нет) —
общий для ЦС и ИИ. Оркестратор —
`comparison_manager.ComparisonManager`; состояние сравнения — запись с
`session_type='comparison'` в `outputs/sessions.json`, файлы — в
`outputs/<comparison_id>/`; дочерние сессии моделей ссылаются на сравнение полем
`parent_session_id`. Стадии (поле `stages`): `documents` → `models` →
`estimates` → `comparison`. Статусы: `models_processing` /
`parameters_required` (только ИИ) / `models_ready` / `comparing` /
`input_required` / `completed` / `error`.

1. **`documents`** (только ИИ): разбор загруженных ПОС/ПЗ/ВОР/ПД тем же кодом, что
   в обычной сессии (`pd_parser`, `doc_pdf_parser`, `pd_full`, `doc_facts`).
2. **`models`**: по каждой модели создаётся обычная сессия (`process_ifc` /
   `process_pdf`) и запускается полный конвейер (`select_rows(all_rows=True)`).
   В ИИ сначала формируется превью параметров
   (`comparison_documents.resolve_constants` + `material_choices`) → статус
   `parameters_required` и `POST /api/comparisons/<id>/parameters`
   (`overrides`, `use_documents`, `material_codes`, `use_tsn`). Результат —
   `models.json` (объединённые `final_result_*` + `sourceFile`),
   `model_analytics.json`.
3. **`estimates`**: разбор ВОР заказчика. PDF с текстовым слоем и XLSX —
   локальным парсером `vor_parser.parse_vor` (структура по заголовкам колонок,
   приоритет колонок «стало / после корректировки / по проекту»; при
   неоднозначности — `QuantityColumnRequired`, статус `input_required` и выбор
   столбца в `POST /api/comparisons/<id>/retry`); прочие форматы
   (`.xml/.zip/.gsfx/.gge`) — через внешний сервис разбора смет. Результат —
   `estimates.json`.
4. **`comparison`**: пакет `works_comparison/` (извлечение позиций, нормализация
   единиц, группировка по «нормализованный шифр + единица», сопоставление групп;
   без шифров — `semantic_matching.py` / `construction_matching.py`; LLM-валидация
   `work_group_validator.py` + `ollama_service.py`) → `result.json`; затем
   `comparison_vor.prepare_report` (`reportVersion=3`) по шаблону
   `data/comparison_vor_template.xlsx` → `result.json` / `result.xlsx`,
   диагностика — `semantic_match_diagnostics.jsonl`.

### 5.6. Типовые ВОР, сверка и сметная форма (основная обработка + API)

Часть основной обработки (вкладка «Обработка»): одна кнопка запускает чтение
модели, разбор документов, подбор работ, подготовку сметы и доступных сравнений.
Пакет `src/services/vor_generation/`, оркестратор — `VorGenerationManager`;
отдельный API `/api/vor-generation` создаёт задачу (`session_type='vor_generation'`,
файлы — в `outputs/<job_id>/`) для формирования ВОР по типовому шаблону без
подбора работ. Вход: **IFC-модель** (обязательно) + документы **ВОР застройщика /
ПОС / ПЗ / ПД** (опционально, PDF/XLSX). Выход — `Сформированный_ВОР.xlsx`
(копия `data/Типовой ВОР по КР.xlsx`, лист «ВОР КР_ЖС»; заполняются только
«Объем» (D) и «Обоснование объема работ» (F)), при загруженном ВОР —
`ВОР_заказчика.xlsx`. Статусы задачи: `processing` → `completed` | `error`.

1. **Сырой дамп IFC** (`progress 5`) — `ifc_raw_dump.dump_ifc_elements_raw` →
   `IFC_исходные_параметры.json/.xlsx` (единственный источник геометрии и QTO).
   Дамп обогащается bbox-периметром/толщиной плит
   (`VorGenerationManager._enrich_slab_formwork`) для расчёта опалубки
   фундаментных плит по торцам.
2. **Разбор документов** (`progress 35`) — `documents.load_documents`: ВОР
   застройщика — детерминированно (`doc_pdf_parser.extract_vor_rows`, без LLM;
   извлекается арматура `extract_rebar`), ПОС/ПЗ — `pd_parser.parse_pos_constants`,
   ПД — `doc_pdf_parser.parse_pd`; текст XML-документации — `project_xml`.
   Ошибка разбора документа не прерывает задачу.
3. **Приведение ВОР заказчика к типовому виду** (`progress 55`) — только при
   загруженном PDF ВОР застройщика: `customer_vor.build_customer_vor` →
   `ВОР_заказчика.xlsx` (структура типового ВОР, объёмы заказчика, суммированные
   по блокам/секциям/этажам). Ошибка шага не прерывает задачу.
4. **Сборка ВОР** (`progress 70`) — `builder.build_vor`: `template.parse_template`
   (разбор шаблона), `ElementIndex.from_raw_dump` (индекс элементов), заполнение
   строк (приоритет: модель IFC; арматура — только из ВОР застройщика, ВОР
   застройщика как источник прочих объёмов не используется; бетон — по марке из
   модели; опалубка фундаментных плит — по торцам (периметр × толщина);
   группировка по геометрии),
   `template.render_template` (запись в копию шаблона с сохранением структуры и
   стилей).
5. **Сохранение результата** (`progress 100`) — статистика в `vor_generation.json`
   (включая блок `customer`), статус `completed`.

В основной обработке для КР используются `IFC_исходные_параметры.json` и ВОР
проекта (шаблон `data/Типовой ВОР по КР.xlsx`); для АР — `Финальный_перечень_работ.json`
и `data/architecture_vor_reference.json` (`architecture/typical_vor.py`,
`typical_reference.py`). Результаты: `Сформированный_ВОР_типовой.xlsx`,
`ВОР_заказчика_типовой.xlsx`, `Типовая_ВОР_сверка.xlsx` (листы «По типовому
ВОР», «Типовой ВОР — все строки», «Сформированная ВОР», «ВОР заказчика»,
«Сверка», «Итог» и др.), сводка — `Итоговый_отчёт_данные.json`
(`session_typical.py`, `typical_vor?saved=1`).

**Расчётная смета по перечню** — `Смета_по_сформированному_перечню.xlsx`
(`estimate_export.py`; для IFC с индексом периода — `build_periods`, листы
«Выбранный период» и «Текущий период», иначе один расчётный лист; `ifc_estimate.py`
— пересчёт по обмерам IFC без правки перечня). Период/дополнение определяются
по смете застройщика и документам (`tsn_period.py`, `POST /api/detect-tsn-period`);
расположение объекта в Москве — `moscow_zone.py` (Nominatim/Overpass, кольца/улицы
`data/moscow_rings.geojson`, `moscow_streets.geojson`, кеш `CacheManager`).
Условия проекта — `estimate_conditions.py`.

**Сравнение смет** — `estimate_comparison.py`, `estimate_comparison_report.py`,
`src/static/final_report/`; результат — `.estimate_interactive_report.json`
текущего запуска, решения эксперта — `Сравнение_смет_решения.json`,
`final_report.py` (итоговый отчёт по типовым ВОР, решения эксперта). Ошибка
отдельного сравнения не отменяет готовый перечень и смету.

Обработка — в фоновом потоке (`daemon`), статус опрашивается через API
(`GET /api/vor-generation/<job_id>`). При перезапуске сервиса незавершённые
задачи помечаются `error`. Справочник `data/Типовой ВОР по КР.xlsx` — только
чтение. Подробное описание — раздел «Типовые ВОР, сверка и сметная форма»
[`README.md`](./README.md).

### 5.7. Проверка ЦИМ модели

Не относится к режимам ЦС/ИИ (подбор работ **не** выполняется). Пакет
`src/services/check_model/`. Проверка ЦИМ и основной расчёт используют общий
`sessionId` (кнопка «Проверка ЦИМ» на вкладке «Обработка» для IFC; прогресс и
результат — в `model_check`); отдельный вызов API создаёт самостоятельную сессию
(`session_type='check_model'`, статус `check_model_processing`). В общей сессии
проверку запускает `SessionManager.check_project`, для самостоятельного вызова —
`process_check_model`; оба используют `_process_check_model_bg`. Файлы проверки
в проекте — `outputs/<session_id>/check_model/` (сырые дампы — `ifc_01/`, `ifc_02/`),
при самостоятельной проверке — `outputs/<session_id>/`. Вход — **IFC-модель**
(только `.ifc`, один или несколько файлов).

1. **Сырой дамп IFC** — тот же шаг, что в режиме ЦС:
   `ifc_raw_dump.dump_ifc_elements_raw` → `IFC_исходные_параметры.json/.xlsx`.
   Для проверки ЦИМ дамп формируется с `exclude_classes=()` (включая
   `IfcOpeningElement`), `compute_dimensions=True`, `dimension_classes` (классы
   требований и наследники + прокси) и `opening_ends=True` (расчётные колонки
   торцов стен и проёмов); в ЦС/ИИ поведение по умолчанию не изменилось.
2. **Требования по IFC-классу** — `requirements.load_requirements` читает
   `data/kr_cim_attributes_rev5.1.json`; для класса выбирается набор требований (при
   нескольких записях, например `IfcSlab` В.2/В.3, — по коду МССК,
   `PredefinedType` и наименованию); прокси-элементы сопоставляются по коду МССК
   или полному наименованию (`_infer_proxy_requirement`).
3. **Сопоставление параметров** — `mapping.py`: карта «требуемый параметр →
   колонка модели + преобразование» строится через LLM (`llm_client.py`, модель
   `CHECK_MODEL_LLM_MODEL` → `NORMS_LLM_MODEL`) с детерминированным fallback по
   именам колонок (`MGE_*`, `RUS_*`, `QTO::*`, `QTO_bbox::*`, `Этаж` и т. п.);
   ответ LLM проверяется, кеш — `cache/check_model/mapping_cache.json`
   (`CHECK_MODEL_USE_LLM=0` — только детерминированные правила).
4. **Заполнение и проверки** — `pipeline.run_check_model` дополняет элементы
   требуемыми параметрами (`geometry.py` — по-элементный добор геометрических
   параметров) и сохраняет `Проверка_ЦИМ_модели.json/.xlsx` и
   `Проверка_ЦИМ_модели_отчет.json` (сводка по классам, заполненным/пустым
   значениям, `llm_enabled`/`llm_errors`, `skipped_classes`). `grouping.py`
   группирует элементы по иерархии типового ВОР (кеш `Проверка_ЦИМ_модели_группы.json`),
   `formwork.py` считает площадь опалубки по виду конструкции (только монолитный
   ж/б). `RUS_Standard` и `RUS_SerialNumber` — рекомендательные. Элементы классов,
   отсутствующих в справочнике, в результат не попадают — их количество указано
   в отчёте (`skipped_classes`).

Подробное описание — раздел «Проверка ЦИМ модели»
[`README.md`](./README.md).

---

## 6. Хранилища и справочники

Сервис **не использует классическую СУБД**.

| Хранилище | Описание |
|---|---|
| `outputs/sessions.json` | Метаданные сессий, запусков, файлов, прогресс, а также сравнения (записи `session_type='comparison'`) и задачи формирования ВОР (`session_type='vor_generation'`). Потокобезопасно (`RLock`), атомарная запись через tmp-файл + `os.replace`, резервное копирование при повреждении |
| `outputs/<session_id>/` | Файлы результатов сессии (`original/`, `run_<NNN>/`, справочники; `.ifc-preview.cache`; `check_model/` для проверки ЦИМ) |
| `outputs/<comparison_id>/` | Файлы сравнения ВОР: `models.json`, `estimates.json`, `model_analytics.json`, `result.json`, `result.xlsx`, `semantic_match_diagnostics.jsonl` |
| `outputs/<job_id>/` | Файлы задачи формирования ВОР: `Сформированный_ВОР.xlsx`, `vor_generation.json`, `IFC_исходные_параметры.json/.xlsx`, сохранённые входные файлы |
| `outputs/_doc_cache/` | Кеш разбора ПОС/ПЗ/ВОР/ПД по SHA-256 (служебный) |
| `uploads/<session_id>/` | Загруженные пользователем файлы |
| `cache/` | Дисковые кеши: `check_model/mapping_cache.json`, `customer_document_imports/` (по SHA-256), `joblib/`; также `CacheManager` (адреса/OSM) в `CACHE_PATH` |
| `data/` | Справочники (только чтение; часть файлов — изменяемый кеш): `algorithm.md`, `ifc_to_collections.json`, `msck_elements_compact.json`, `tree_work_compact.json`, `works_classification.json`, `params_registry.json`, `selection_parameters*.json`, `tsn/*.json`, `tsn_supplements/*.json`, `tsn_general/<дополнение>.json` (66–83), `architecture_vor_reference.json`, `moscow_rings.geojson`, `moscow_streets.geojson`, `comparison_vor_template.xlsx`, `Типовой ВОР по КР.xlsx` (§5.6), МССК-справочники `elements_mssk*`/`materials_mssk*`, перечни `perechen_kr*.xlsx`, `koefs.xlsx`, `price_cost.xlsx`, `kr_cim_attributes_rev5.1.json`, `cim_value_rules.json`, `ifc_models/*.ifc`, кеши LLM-решений и локальных расценок (`kb_cache.json`, `tsn_decisions_cache.json`, `pd_full_cache_v2.json`, `doc_facts_cache.json`, `rate_fix_cache.json`, `tsn_conflicts_cache.json`, `local_*.json`) |
| **Ollama** | Локальная LLM: модель по задачам — см. §4.5 (`NORMS_LLM_MODEL`, `WORKS_LLM_MODEL`, `COEFFICIENTS_LLM_MODEL`, `DOCUMENTS_LLM_MODEL`, `COMPARISON_LLM_MODEL`, `CHECK_MODEL_LLM_MODEL`, `CHECK_SUMMARY_LLM_MODEL`, `CUSTOMER_DOCUMENTS_LLM_MODEL`); Qwen3-VL-8B — чертежи (`OLLAMA_MODEL_NAME`) |
| **API ТСН** (`normativ.mgexp.org/...`) | Подбор работ в режиме ЦС; работы таблиц и детальные параметры (larix) в ИИ/ARCH |
| **Keycloak** (`normativ-idm.mgexp.org/...`) | Выдача/обновление Bearer-токена (client_credentials) |
| **Nominatim / Overpass** | Расположение объекта в Москве (`moscow_zone.py`; `NOMINATIM_URL`, `OVERPASS_URL`) |

Основные параметры конфигурации: `src/core/config.py` (Dataclass `Config`, `load_config()`), `ai-blueprint-to-ifc/config.py` (Pydantic `Settings`).

---

## 7. API (кратко)

Префикс: `/ifc-vor`. Все вызовы, кроме авторизации и документации, требуют авторизации (cookie сессии; для `/api/*` без неё — `401 {"detail": "..."}`).

- Здоровье: `GET /api/health`
- Авторизация: `GET/POST /login`, `GET /logout`
- Загрузка: `POST /api/upload_ifc` (поле `file` для IFC или одного PDF, `processingType` `CS|AI|ARCH`, для PDF — `autoLegend`/`legend`; несколько IFC — повтором `file`; продолжение после проверки ЦИМ — `checkedSessionId` без файлов), `POST /api/check_model` (алиас `/api/check-model`; поля `files`/`file`, `project=true` для общей сессии, `sessionId` для уже загруженной модели; ответ 202)
- Проверка ЦИМ модели: `GET /api/check_model/<session_id>` (алиас `/api/check-model/<session_id>`; 202 с прогрессом, 200 с `report` и `files`, 422 при ошибке)
- Период ТСН: `POST /api/detect-tsn-period` (определение периода и дополнения ТСН по документам)
- Сессии: `GET /api/sessions` (`?view=history` — краткий список для вкладки истории), `GET /api/session/<id>`, `GET /api/session/<id>/status`, `POST /api/session/<id>/restore` (включая `sourceFiles`, `checkStatus`, параметры, текущий запуск), `PATCH /api/session/<id>` (название проекта), `POST /api/session/<id>/resume`, `DELETE /api/session/<id>`, `GET /api/session/<id>/download_sources` (ZIP исходников или один файл `?source=`)
- Обработка: `POST /api/session/<id>/select_rows`, `POST /api/session/<id>/new_run`, `GET /api/session/<id>/runs`, `POST /api/session/<id>/switch_run/<run_id>`, `POST /api/session/<id>/filter_height`
- Документы и константы (ИИ и Архитектура): `POST /api/session/<id>/upload_pos`, `POST /api/session/<id>/upload_pz`, `POST /api/session/<id>/upload_vor`, `POST /api/session/<id>/upload_pd`, `GET /api/session/<id>/works_constants` (схема констант + значения из IFC/ПОС/ПЗ), `GET /api/session/<id>/docs_progress`, `GET /api/session/<id>/pd_full`, `GET /api/session/<id>/doc_facts`, `GET /api/session/<id>/analytic`, `GET /api/session/<id>/compare_vor` (`?rebuild=1`), `GET /api/session/<id>/tsn_mode` / `/pd_mode` (`?set=on|off`), `GET /api/tsn/docs` (список сборников ТСН)
- Ссылки на позиции ЦС: `GET /api/session/<id>/position_links`
- Файлы: `GET /api/session/<id>/preview` (заголовок `X-Preview-Cache: hit|miss`), `preview_result/<filename>`, `blueprint_image`, `materials_md`, `download/<filename>`, `download_all`
- Финальный JSON запуска: `POST /api/session/<id>/run/<N>/build_final_json` (пересборка), `GET .../final_json/status`, `GET .../final_json/result` (для `ARCH` — `processingType=ARCH`)
- 3D-модель (только IFC): `POST /api/session/<id>/3d_model`, `GET /api/session/<id>/3d_model/status`, `GET .../3d_model/groups`, `.../document_row`, `.../quantities`, `.../elements/<guid>`
- Типовые ВОР и смета: `GET /api/session/<id>/typical_vor` (`?saved=1`, `?rebuild=1`), `GET /api/session/<id>/final-report`, `POST /api/session/<id>/final-report/review`, `POST /api/session/<id>/final-report/export`, `POST /api/session/<id>/customer-estimate`, `GET /api/session/<id>/estimate-periods`, `GET /api/session/<id>/estimate` (`period_index`, `addition`, условия), `GET/PATCH /api/session/<id>/estimate/compare`
- Сравнение ВОР (только API, общий для ЦС/ИИ): `GET/POST /api/comparisons`, `GET /api/comparisons/<id>`, `POST /api/comparisons/<id>/estimates`, `POST /api/comparisons/<id>/parameters` (ИИ), `POST /api/comparisons/<id>/saved-vor` (ИИ), `POST /api/comparisons/<id>/retry`, `GET /api/comparisons/<id>/files/<filename>` (`?download=1`)
- Формирование ВОР (API, §5.6): `GET/POST /api/vor-generation` (создание — multipart/form-data: `ifc` обязательно; `pos`, `vor`, `pz`, `pd` опционально), `GET /api/vor-generation/<job_id>` (статус), `GET /api/vor-generation/<job_id>/files/<filename>` (`?download=1`), `GET /api/vor-generation/<job_id>/preview/<filename>` (предпросмотр)

Форматы: ответы — JSON в **camelCase** (Pydantic `CamelModel`); ошибки — `{"detail": "..."}` (400/401/404/409/413/422/500); загрузка — multipart/form-data; выбор строк/запуски — JSON-тело.

---

## 8. Правила разработки

Активный режим разработки задаётся меткой в начале файла: **АР** — действуют
§8.1–8.2, **КР** — §8.3–8.4; §8.5 — общие правила для обоих режимов, §8.6 —
правила функционала «Типовые ВОР, сверка и сметная форма» (основная обработка +
API `/api/vor-generation`), §8.7 — режим «Архитектура». При переключении метки
меняется только активный вариант правил.

### 8.1. Область разработки — только режим АР (действует при метке `АР`)

1. Дальнейшая разработка ведётся **исключительно в режиме АР** (архитектурные
   решения). Изменения **не должны затрагивать режим КР** (конструктивные
   решения); код КР меняется только по явному запросу пользователя.
2. **Затрагиваемые АР-модули** (`src/services/`):
   - этап 0: `zero_step.py` (АР-ветка, `ELEMENT_TYPES_AR`), `ifc_raw_dump.py`,
     `ifc_reference_builder.py`, `position_links.py`, `pdf_processor.py`,
     `ifc_quantities.py` (общий выбор объёма), `ifc_project.py` (адрес),
     `ifc_bundle.py` / `ifc_worker.py` (сборка и первичная обработка IFC);
   - этап 0: `selection_template_builder.py` (шаблон параметров подбора →
     `Параметры_подбора_элементов.json`), `ifc_features.py` (признаки геометрии);
   - этап 1: `works_table_selector.py` (ключевой модуль подбора — 8 шагов
     `data/algorithm.md`), `works_fetcher.py` (работы из цифрового сборника
     larix: период ТСН → `period.json`, работы таблиц →
     `Подобранные_работы.json`, детальные параметры позиций
     `catalog/work-process/detail`), `works_final_selector.py` (финальный
     LLM-подбор работ по группам, v13.2), `group_excel.py`
     (`process_ifc_excel_ar` / `group_elements_ar`), `materials_lookup.py`,
     `mssk_lookup.py`, `ifc_json_builder.py`;
   - альтернативный подбор (перечень сметчиков, `WORKS_SELECTOR=perechen`):
     `perechen_pipeline.py`, `perechen_kb.py`, `local_works.py`,
     `local_resources.py`, `tsn_coeffs.py`;
   - документы: `pd_parser.py` (ПОС/ПЗ), `doc_pdf_parser.py` (ВОР/ПД),
     `pd_full.py` (полный разбор ПОС/ПЗ), `doc_facts.py` (факты ВОР/ПД),
     `project_xml.py` (XML документации), `vor_comparison.py` (сравнение ВОР и
     перечня);
   - типовые ВОР и смета (общие для АР/КР): `vor_generation/*`
     (в т. ч. `architecture/typical_vor.py`, `architecture/typical_reference.py`
     для АР), `estimate_export.py`, `ifc_estimate.py`, `estimate_conditions.py`,
     `estimate_comparison.py`, `estimate_comparison_report.py`, `final_report.py`,
     `moscow_zone.py`, `workbook_notes.py`, `src/static/final_report/`;
   - сравнение ВОР (АР-ветка): `comparison_manager.py`, `comparison_documents.py`,
     `comparison_vor.py`, `vor_parser.py`, `works_comparison/*`;
   - оркестрация: `session_manager.py` (АР-ветки `_run_processing_pipeline_in_run`),
     `routes.py` (АР-эндпоинты: `upload_pos`/`upload_pz`/`upload_vor`/`upload_pd`,
     `works_constants`, `compare_vor`, `/api/comparisons*` и т. д.),
     `schemas.py`, `templates/index.html`, `preview_cache.py`, `source_files.py`.
3. **«Неприкосновенное» для КР** (не менять без явного запроса):
   `api_works_lookup.py` (подбор через API ТСН), `works_cost.py` (расчёт/
   форматирование стоимости, выделен из удалённого legacy `fourth_etap`),
   КР-ветки `zero_step.py` (`ELEMENT_TYPES_KR`) и `group_excel.py`
   (`process_ifc_excel`), КР-логика `ifc_json_builder`
   (`selected_elements_grouped.json`, `final_result_KR.json`),
   `serializer.py`, справочники `perechen_kr*.xlsx`. Вне области АР также
   находится отдельный функционал «Формирование ВОР» (`src/services/vor_generation/`,
   §8.6) — не менять без явного запроса. При рефакторинге
   общего кода (`zero_step.py`, `group_excel.py`, `session_manager.py`,
   `routes.py`) поведение режима КР должно оставаться **побайтово
   неизменным** на уровне результатов.
4. **Справочники АР в `data/`** (только чтение): `algorithm.md` (спецификация
    8-шагового алгоритма — «источник истины» для `works_table_selector`),
    `ifc_to_collections.json`, `msck_elements_compact.json`,
    `tree_work_compact.json`, `works_classification.json` (включая схему
    глобальных констант), `params_registry.json`,
    `selection_parameters.json`, `selection_parameters_mapping.json`,
    `elements_mssk_nested.json`, `materials_mssk_nested.json`,
    `tsn/*.json` (поправки сборников ТСН), `tsn_supplements/*.json`,
    `tsn_general/<дополнение>.json` (правила ТСН-2001.12 по редакциям),
    `architecture_vor_reference.json` (справочник типовой ведомости АР),
    `moscow_rings.geojson` / `moscow_streets.geojson` (зоны ТСН Москвы),
    `comparison_vor_template.xlsx` (шаблон иерархии ВОР для сравнения). Файл
    `koefs.xlsx` используется АР (корректировка объёмов финального перечня в
    `works_final_selector` — те же правила, что в КР); `price_cost.xlsx`
    используется как локальный справочник расценок при подборе по перечню
    (`perechen_pipeline`), а также в КР.
5. **Артефакты АР**: новые/изменённые файлы результатов — только в
    `outputs/<session_id>/` и `outputs/<session_id>/run_<NNN>/`
    (`materials.json`, `filtered_elements.xlsx`, `Дерево_проекта*.xlsx`,
    `filtered_elements_grouped_AR.json`, `ДЛЯ_СМЕТЧИКА_сгруппированный.xlsx`,
    `building_parts.json`, `Подобранные_таблицы_работ.json`,
    `Подобранные_работы.json` (larix, в `run_<NNN>/`),
    `Финальный_перечень_работ.json/.xlsx`,
    `Сравнение_ВОР_и_перечня.xlsx/.json` (сравнение работ/объёмов ВОР
    заказчика и сформированного перечня; `vor_comparison.py`),
    `period.json` (корень сессии), `final_result_AR.json`,
    `ПОС_глобальные_константы.json`, `ПЗ_глобальные_константы.json`,
    `ВОР_ведомость_объемов_работ.json/.xlsx`,
    `ПД_характеристики_элементов.json/.xlsx`, `pd_full.json`, `analytic.json`,
    `Параметры_подбора_элементов.json`, `Смета_по_сформированному_перечню.xlsx`,
    `Сформированный_ВОР_типовой.xlsx`, `ВОР_заказчика_типовой.xlsx`,
    `Типовая_ВОР_сверка.xlsx`, `Итоговый_отчёт_данные.json`,
    `Сравнение_смет_решения.json`, `.estimate_interactive_report.json`). Имена
    файлов — на русском, как в существующем конвейере. Отдельный режим
    «Сравнение ВОР» ведёт собственный каталог `outputs/<comparison_id>/`
    (`models.json`, `estimates.json`, `model_analytics.json`, `result.json`,
    `result.xlsx`, `semantic_match_diagnostics.jsonl`) — см. §5.5.

### 8.2. Актуализация документации АР (действует при метке `АР`)

1. После **каждого** изменения, затрагивающего режим АР (код пайплайна,
   эндпоинты, схемы, файлы результатов, справочники, параметры запуска),
   обязательно обновляется раздел «Режим ИИ (AI)» файла
   [`README.md`](./README.md) — в него
   вносятся описания внесённых изменений (новые/изменённые шаги пайплайна,
   создаваемые файлы, используемые справочники).
2. Документация всегда должна соответствовать текущему состоянию кода.
3. **Источник истины по АР — раздел «Режим ИИ (AI)» в `README.md`.** Перед
   любой правкой АР-пайплайна
   нужно свериться с ним: он описывает актуальный порядок модулей, создаваемые
   файлы и используемые справочники `data/`. При расхождении кода и
   документации расхождение устраняется: приводится в соответствие
   **документ** (при намеренном изменении поведения) либо **код**
   (при случайной регрессии).

### 8.3. Область разработки — только режим КР (действует при метке `КР`)

1. Дальнейшая разработка ведётся **исключительно в режиме КР** (конструктивные
   решения: ж/б конструкции, подбор работ через **внешний API ТСН**). Изменения
   **не должны затрагивать режим АР** (архитектурные решения); код АР меняется
   только по явному запросу пользователя.
2. **Затрагиваемые КР-модули** (`src/services/`):
   - этап 0: `zero_step.py` (КР-ветка: `ELEMENT_TYPES_KR`, `classify_storey_type`),
     `ifc_raw_dump.py` (сырой дамп), `ifc_reference_builder.py` (JSON-справочники
     цифрового сборника: `ifc_elements_output.json`, `ifc_raw_elements_grouped.json`,
     `ifc_raw_elements.xlsx`), `position_links.py` (ссылки на позиции цифрового
     сборника → `position_links.json`), `pdf_processor.py`;
   - этап 1: `group_excel.py` (`process_ifc_excel` / `process_ifc_excel_mssk` /
     `group_elements_mssk` — иерархия «Часть здания → Код МССК → Материал →
     IFC-тип → Геометрия → Материал/Бетон»), `api_works_lookup.py` (подбор работ
     через API ТСН: `digital-collection/building-elements/positions` + стоимость
     `works/resources`), `works_cost.py` (корректировка объёмов по `koefs.xlsx`,
     fallback-стоимость по `price_cost.xlsx`, форматирование денег, строка
     «ИТОГО:»), `ifc_json_builder.py` (КР-ветка `KRBuilder`:
     `selected_elements_grouped.json`, `final_result_KR.json`);
   - типовые ВОР и смета (общие для КР/АР): `vor_generation/*` (шаблон
     `data/Типовой ВОР по КР.xlsx`), `estimate_export.py`, `ifc_estimate.py`,
     `estimate_conditions.py`, `estimate_comparison.py`,
     `estimate_comparison_report.py`, `final_report.py`, `moscow_zone.py`,
     `workbook_notes.py`, `src/static/final_report/`;
   - оркестрация: `session_manager.py` (КР-ветки `_process_ifc_bg` /
     `_process_pdf_bg` / `_run_processing_pipeline_in_run` /
     `_start_position_links_bg`), `routes.py` (КР-эндпоинты: `position_links`,
     `filter_height`, `/api/comparisons*`), `schemas.py`, `preview_cache.py`,
     `source_files.py`;
   - сравнение ВОР (КР-ветка): `comparison_manager.py` (модели обрабатываются
     полным конвейером ЦС), `comparison_vor.py`, `vor_parser.py`,
     `works_comparison/*` (общие для ЦС и ИИ, §5.5).
3. **«Неприкосновенное» для АР** (не менять без явного запроса):
   `works_table_selector.py` (детерминированный подбор таблиц — 8 шагов
   `data/algorithm.md`), `works_fetcher.py` (цифровой сборник larix: период ТСН,
   работы таблиц, детальные параметры позиций), `works_final_selector.py`
   (финальный LLM-подбор работ по группам), `selection_template_builder.py`
   (шаблон параметров подбора), `ifc_features.py` (признаки геометрии),
   `perechen_pipeline.py` / `perechen_kb.py` / `local_works.py` /
   `local_resources.py` / `tsn_coeffs.py` (альтернативный подбор по перечню),
   `pd_parser.py` (разбор ПОС/ПЗ через LLM), `doc_pdf_parser.py` (ВОР/ПД),
   `pd_full.py` (полный разбор ПОС/ПЗ), `doc_facts.py` (факты ВОР/ПД),
   `vor_comparison.py` (сравнение ВОР и перечня), `comparison_manager.py` /
   `comparison_documents.py` / `comparison_vor.py` / `vor_parser.py` /
   `works_comparison/*` (режим «Сравнение ВОР»),
   АР-ветки `zero_step.py` (`ELEMENT_TYPES_AR`, `_classify_storey_type_ar`) и
   `group_excel.py` (`process_ifc_excel_ar` / `group_elements_ar`), АР-логика
   `ifc_json_builder` (`filtered_elements_grouped_AR.json`,
   `final_result_AR.json`), справочники `data/algorithm.md`,
   `ifc_to_collections.json`, `msck_elements_compact.json`,
   `tree_work_compact.json`, `works_classification.json`, `params_registry.json`,
   `selection_parameters.json`, `selection_parameters_mapping.json`. Вне области
   КР также находится отдельный функционал «Формирование ВОР»
   (`src/services/vor_generation/`, §8.6) — не менять без явного запроса. При
   рефакторинге общего кода (`zero_step.py`, `group_excel.py`,
   `session_manager.py`, `routes.py`, `ifc_raw_dump.py`, `mssk_lookup.py`,
   `materials_lookup.py`) поведение режима АР должно оставаться **побайтово
   неизменным** на уровне результатов.
4. **Справочники КР в `data/`** (только чтение): `perechen_kr.xlsx`,
   `perechen_kr_1.xlsx` (перечни работ), `koefs.xlsx` (нормы расхода —
   корректировка объёма расценок), `price_cost.xlsx` (стоимость расценок —
   fallback при недоступности API стоимости). Справочники
   `elements_mssk_nested.json` / `materials_mssk_nested.json` — общие для КР и
   АР (группировка по МССК). АР-специфичные справочники (`algorithm.md`,
   `ifc_to_collections.json`, `tree_work_compact.json`,
   `works_classification.json`, `params_registry.json`,
   `selection_parameters*.json`) в КР-конвейере не используются.
   `comparison_vor_template.xlsx` используется общим режимом «Сравнение ВОР»
   (§5.5) в обеих ветках.
5. **Артефакты КР**: новые/изменённые файлы результатов — только в
   `outputs/<session_id>/` и `outputs/<session_id>/run_<NNN>/`
   (`ОБЩИЙ_Финальный_перечень_работ.xlsx`, `selected_elements_grouped.json`,
   `api_works_response.json`, `api_works_cost_response.json`,
    `final_result_KR.json`, а в корне сессии — `ifc_elements_output.json`,
    `ifc_raw_elements_grouped.json`, `ifc_raw_elements.xlsx`,
    `position_links.json`). Имена файлов — на русском, как в существующем
    конвейере. Отдельный режим «Сравнение ВОР» ведёт собственный каталог
    `outputs/<comparison_id>/` (`models.json`, `estimates.json`,
    `model_analytics.json`, `result.json`, `result.xlsx`,
    `semantic_match_diagnostics.jsonl`) — см. §5.5.

### 8.4. Актуализация документации КР

1. После **каждого** изменения, затрагивающего режим КР (код пайплайна,
   эндпоинты, схемы, файлы результатов, справочники, параметры запуска),
   обязательно обновляется раздел «Режим ЦС (CS)» файла
   [`README.md`](./README.md) — в него
   вносятся описания внесённых изменений (новые/изменённые шаги пайплайна,
   создаваемые файлы, используемые справочники).
2. Документация всегда должна соответствовать текущему состоянию кода.
3. **Источник истины по КР — раздел «Режим ЦС (CS)» в `README.md`.** Перед
   любой правкой КР-пайплайна
   нужно свериться с ним: он описывает актуальный порядок модулей, создаваемые
   файлы и используемые справочники `data/`. При расхождении кода и
   документации расхождение устраняется: приводится в соответствие
   **документ** (при намеренном изменении поведения) либо **код**
   (при случайной регрессии).

### 8.5. Общие правила

1. **Виртуальное окружение**: все команды — через `.venv/bin/pip` и `.venv/bin/python`. Системный Python не используется.
2. **Стиль**: PEP8, докстринги для новых функций/классов, комментарии — на русском или английском (как принято в проекте). Имена выходных файлов — **на русском** (`ДЛЯ_СМЕТЧИКА_...`, `Дерево_проекта...`, `ОБЩИЙ_Финальный_перечень_работ.xlsx`).
3. **Обратная совместимость**: при изменении публичных функций сохраняется прежний API. Пример: `element_types = ELEMENT_TYPES_KR` — алиас для внешнего кода.
4. **Режим/тип обработки** — публичный код `CS`/`AI`/`ARCH` (по умолчанию `CS`; при неизвестном значении — тихий fallback на `CS`), внутренний код пайплайна `KR`/`AR`/`ARCH`; конвертация — `src/core/modes.py`.
5. **Логирование** — `from src.core.logger import setup_logger`. В `ai-blueprint-to-ifc` — собственный `logger.py` (аналогичная функция).
6. **Фоновые задачи** — `threading.Thread(daemon=True)` через `SessionManager` (в функционале «Формирование ВОР» — через `VorGenerationManager`); прогресс обновляется через `_update_progress` (0–100). Первичная обработка IFC — отдельным процессом Python (`ifc_worker.py`, `spawn`, `IFC_MAX_PARALLEL`).
7. **Справочники в `data/`** — только чтение; новые/изменённые файлы результатов — в `outputs/<session_id>/run_<NNN>/`. Часть файлов `data/` — изменяемый кеш (`tsn_decisions_cache.json` и его журнал `.jsonl`, `kb_cache.json`, `local_*.json` и т. п.).
8. **Промпты** — текстовые `.txt`: `prompts/` (`validate_material.txt`,
   `validate_work.txt` — пакет `src/services/works_comparison/` через
   `src/core/prompt_manager.py`; `element_analyze.txt` — legacy) и
   `ai-blueprint-to-ifc/prompts/` (для чертежей); редактировать только с
   разрешения. Промпты основного пайплайна (`pd_parser`, `works_final_selector`)
   встроены в модули.
9. **`src/services/works_comparison/`** — пакет сравнения позиций смет
   заказчика с позициями IFC (нормализация единиц, группировка, сопоставление
   по шифру/семантике/конструкциям, LLM-валидация через Ollama). **Подключён к
   сервису** через режим «Сравнение ВОР» (`comparison_manager`, §5.5); результат
   в этом режиме — `outputs/<comparison_id>/result.json` (автономный запуск
   `processor.Processor` по-прежнему пишет в
   `debug/ifc_comparison/comparison_results/result.json`). Менять только по
   явному запросу пользователя.
10. **Секреты** — `.env`, токены Keycloak, `WORKS_API_TOKEN` не выводятся в логи и в ответы.
11. **Тестирование** — тестовая инфраструктура не сформирована; при добавлении новых фич сопровождать код тестами.
12. **Git** — только просмотр статуса/логов; коммит/push — по явному разрешению.
13. **Не запускать** `docker`, `make`, `ollama` без явного запроса пользователя.
14. **Рабочая директория — КОПИЯ сервиса, а не основной сервис.** Здесь работает
    локальная копия (Gunicorn, `gunicorn.conf.py`, по умолчанию
    `127.0.0.1:6001`, §4.2). Основной сервис развёрнут в контейнере **Docker**
    (§4.1). После разработки на копии изменения переносятся в основной сервис
    **вручную** — автосинхронизации, деплоя и CI/CD нет. Учитывать при любых
    правках: правки в копии не попадают в Docker-сервис сами.
15. **LLM-модели по задачам** — переменные `.env` из §4.5 (`NORMS_LLM_MODEL` —
    общая модель; `WORKS_LLM_MODEL`, `COEFFICIENTS_LLM_MODEL`,
    `DOCUMENTS_LLM_MODEL`, `CUSTOMER_DOCUMENTS_LLM_MODEL`, `COMPARISON_LLM_MODEL`,
    `CHECK_MODEL_LLM_MODEL`, `CHECK_SUMMARY_LLM_MODEL`); пустое значение —
    fallback на общую модель. Настройки чертежей (`OLLAMA_MODEL_NAME`) — отдельно.
16. **Внешние сервисы** — Nominatim/Overpass (`moscow_zone.py`) с лимитом
    публичного Nominatim (1 запрос/с) и дисковым кешем; при закрытых данных
    адреса задаются `NOMINATIM_URL`, `OVERPASS_URL`.

### 8.6. Функционал «Типовые ВОР, сверка и сметная форма»

1. Функционал входит в **основную обработку** (вкладка «Обработка»): наряду с
   перечнем работ формируются типовые ведомости, сверка, расчётная смета и
   итоговые отчёты (по типовым ВОР и по сметам). Пакет
   `src/services/vor_generation/` **не относится к пайплайнам подбора работ
   ЦС/ИИ**: подбор работ в нём не выполняется, заполняются только объём и
   обоснование по типовому шаблону. Отдельный API `/api/vor-generation`
   создаёт самостоятельную задачу (`session_type='vor_generation'`). Изменения в
   нём **не должны затрагивать режимы ЦС/ИИ**, и наоборот — пайплайны режимов
   не меняются без явного запроса.
2. **Затрагиваемые модули**:
   - пакет `src/services/vor_generation/`: `builder.py` (`build_vor`),
     `customer_vor.py` (`build_customer_vor`), `session_typical.py`
     (`typical_vor?saved=1`), `template.py`, `typical_fill.py`, `mapping.py`,
     `elements.py`, `documents.py`, `quantity.py`, `rates.py`, `reconcile.py`,
     `allocation.py`, `source_totals.py`, `source_rebar.py`, `source_blocks.py`,
     `source_auxiliary.py`, `customer_scope.py`, `stair_*.py`,
     `foundation_matching.py`, `object_layout.py`, `object_matching.py`,
     `group_matching.py`, `group_comparison.py`, `section_reports.py`,
     `model_links.py`, `saved_comparisons.py`, `estimate_parameters.py`,
     `formation_cache.py`, `precast_quantities.py`, `thickness.py`,
     `manager.py` (`VorGenerationManager`), `__init__.py` (экспорт);
   - смета и отчёты: `estimate_export.py`, `ifc_estimate.py`,
     `estimate_conditions.py`, `estimate_comparison.py`,
     `estimate_comparison_report.py`, `final_report.py`, `moscow_zone.py`,
     `workbook_notes.py`, `project_xml.py`, `src/static/final_report/`;
   - архитектурная типовая ВОР: `architecture/typical_vor.py`,
     `architecture/typical_reference.py`;
   - оркестрация: `routes.py` (эндпоинты `/api/vor-generation*`,
     `final-report*`, `customer-estimate`, `estimate*`, `detect-tsn-period`,
     `_get_vor_generation_manager`), `templates/index.html`, `schemas.py`.
3. **Используемые общие модули** (менять их поведение нельзя — общий код):
   `ifc_raw_dump.py` (сырой дамп), `doc_pdf_parser.py` (`extract_vor_rows`,
   `parse_pd`), `pd_parser.py` (`parse_pos_constants`), `zero_step.py`
   (`classify_storey_type`), `session_manager.py` (реестр сессий
   `outputs/sessions.json`), `tsn_coeffs.py`, `tsn_period.py`.
4. **Справочники `data/`** (только чтение): `Типовой ВОР по КР.xlsx` (лист
   «ВОР КР_ЖС»), `architecture_vor_reference.json` (АР),
   `moscow_rings.geojson` / `moscow_streets.geojson`,
   `tsn_general/<дополнение>.json`, `tsn/*.json`, `tsn_supplements/*.json`.
   Справочники МССК (`elements_mssk*`, `materials_mssk*`,
   `msck_elements_compact.json`) в текущей реализации не используются.
5. **Артефакты**: в `outputs/<session_id>/` и `run_<NNN>/` основной обработки
   (`Сформированный_ВОР_типовой.xlsx`, `ВОР_заказчика_типовой.xlsx`,
   `Типовая_ВОР_сверка.xlsx`, `Смета_по_сформированному_перечню.xlsx`,
   `Итоговый_отчёт_данные.json`, `Сравнение_смет_решения.json`,
   `.estimate_interactive_report.json`); в задаче API — `outputs/<job_id>/`
   (`Сформированный_ВОР.xlsx`, `ВОР_заказчика.xlsx`, `vor_generation.json`,
   `IFC_исходные_параметры.json/.xlsx`, сохранённые входные файлы). Подробности —
   §5.6 и раздел «Типовые ВОР, сверка и сметная форма»
   [`README.md`](./README.md).
6. **Документация**: после **каждого** изменения функционала обязательно
   обновляется раздел «Типовые ВОР, сверка и сметная форма»
   [`README.md`](./README.md) — он **источник истины**.
   Перед правкой нужно свериться с ним; при расхождении кода и документа
   приводится в соответствие **документ** (при намеренном изменении поведения)
    либо **код** (при случайной регрессии).

### 8.7. Режим «Архитектура» (`ARCH`)

1. Режим «Архитектура» — **самостоятельный режим** (третий переключатель вкладки
   «Обработка»). Обрабатывает те же файлы (IFC/PDF, ПОС/ПЗ/ВОР/ПД), что и ИИ, но
   извлекает **только архитектурные элементы** (`ELEMENT_TYPES_ARCH` в
   `src/services/architecture/zero_step.py`) — без стен, колонн, перекрытий,
   балок, фундаментов, свай и лестниц.
2. **Собственные модули** — пакет `src/services/architecture/` (копии модулей
   пайплайна ИИ: `zero_step`, `ifc_raw_dump`, `work_height`, `group_excel`,
   `works_table_selector`, `works_fetcher`, `works_final_selector`, `works_cost`,
   `ifc_reference_builder`, `ifc_json_builder`, `ifc_features`,
   `selection_template_builder`) и модули архитектурной типовой ВОР
   (`typical_vor`, `typical_reference`, `area_recovery`, `rate_constraints`,
   `table_matching`, `component_selection`, `coefficient_selection`,
   `ai_selection`, `catalogue_context`, `document_context`, `names`,
   `quantity_fields`). Изменения логики режима вносятся **в эти копии**;
   одноимённые модули `src/services/*` (ЦС/ИИ) **не меняются**.
3. **Общие модули** (используются без копирования; менять их поведение нельзя):
   `pd_parser`, `doc_pdf_parser`, `pd_full`, `doc_facts`, `materials_lookup`,
   `mssk_lookup`, `serializer`, `cs_final_reader`, `cs_model_members`,
   `estimate_export`, `moscow_zone`, `workbook_notes`.
4. **Точки интеграции** (ветки `ARCH` в общем коде): `src/core/modes.py`,
   `session_manager.py`, `ifc_reference_builder.py`, `routes.py`,
   `templates/index.html`. При правках поведение ЦС/ИИ остаётся **побайтово
   неизменным**.
5. **Артефакты**: те же, что у ИИ (`Финальный_перечень_работ.xlsx`, `Подобранные_*`,
   `Дерево_проекта*.xlsx`, смета и отчёты по типовым ВОР и т. д.), плюс
   `final_result_ARCH.json`; хранятся в `outputs/<session_id>/` и `run_<NNN>/`.
6. **Документация**: после **каждого** изменения режима обновляется
   раздел «Режим Архитектура (ARCH)» [`README.md`](./README.md) —
   **источник истины**;
   при расхождении кода и документа приводится в соответствие документ (намеренное
   изменение) либо код (регрессия).

---

## 9. Частые задачи

- **Проверить статус/ошибку сессии**: `outputs/sessions.json` — поля `status`, `error`, `progress_message`; логи пишутся в консоль и в файлы.
- **Отладка отдельного модуля**: `./.venv/bin/python -m src.services.<модуль> ...` или временный скрипт внутри проекта.
- **Почему элемент не попал в перечень**: режим КР — смотреть `ifc_raw_elements_grouped.json` и `api_works_response.json` (сырые ответы API ТСН); режим АР — поле `note` элемента в `Подобранные_таблицы_работ.json` (причина, если сборники не определены), а также промежуточные файлы `run_<NNN>/`.
- **Отладка сравнения ВОР**: запись сравнения в `outputs/sessions.json` (`session_type='comparison'`, поля `status`, `stages`, `error`); файлы — `outputs/<comparison_id>/` (`models.json` — ВОР по моделям, `estimates.json` — разобранный ВОР заказчика, `result.json`/`result.xlsx` — отчёт, `semantic_match_diagnostics.jsonl` — диагностика семантического сопоставления).
- **Отладка формирования ВОР**: запись задачи в `outputs/sessions.json` (`session_type='vor_generation'`, поля `status`, `progress`, `message`, `error`); файлы — `outputs/<job_id>/` (`IFC_исходные_параметры.json` — сырой дамп модели, `vor_generation.json` — статистика сборки, `Сформированный_ВОР.xlsx` — итог). Подробности правил заполнения — раздел «Типовые ВОР, сверка и сметная форма» [`README.md`](./README.md).
- **Отладка типовых ВОР и сметы**: `typical_vor?saved=1` (`session_typical.py`), `Итоговый_отчёт_данные.json`, `Типовая_ВОР_сверка.xlsx`, `.estimate_interactive_report.json`, `Сравнение_смет_решения.json`, `estimate_export.py` / `ifc_estimate.py` / `estimate_comparison.py`.
- **Отладка проверки ЦИМ**: `outputs/<session_id>/check_model/` (`IFC_исходные_параметры.*`, `Проверка_ЦИМ_модели.*`, `Проверка_ЦИМ_модели_отчет.json`, `Сопоставление_параметров.json`, `Проверка_ЦИМ_модели_группы.json`); кеш карт — `cache/check_model/mapping_cache.json`.
- **Предпросмотр IFC**: `.ifc-preview.cache` в папке сессии; `X-Preview-Cache: hit|miss`; `VERSION` в `src/services/preview_cache.py`.
- **Изменение пайплайна PDF**: править код в `ai-blueprint-to-ifc/`, настройки порогов/моделей — в `ai-blueprint-to-ifc/config.py`.
- **Добавление IFC-класса**: дополнить списки в `zero_step.py` (`ELEMENT_TYPES_KR`, `ELEMENT_TYPES_AR`) и `src/services/architecture/zero_step.py` (`ELEMENT_TYPES_ARCH`); учесть дедупликацию по классу между режимами (при совпадении приоритет у архитектурной метки).

---

## 10. Ограничения и безопасность

- Доступ к файлам — только внутри проекта (относительные пути от корня).
- Не изменять `data/`, `ai-blueprint-to-ifc/models/` и системную конфигурацию (Docker и др.) без явного запроса. Часть файлов `data/` — изменяемый кеш (`tsn_decisions_cache.json` и его журнал `.jsonl`, `kb_cache.json`, `local_*.json` и т. п.); не считать весь каталог неизменяемым.
- Модели ML (YOLO, DINO, веса Qwen3-VL) — только использовать, не обучать/не перезаписывать (`dino_train_creator.py` — подготовка данных, запуск по явному запросу).
- `MAX_UPLOAD_MB` ограничивает размер загрузки (по умолчанию 1024 МБ).
- API требует авторизации; список пользователей зашит в `src/routes.py` (`USERS`).
- Внешние Nominatim/Overpass — лимит публичного Nominatim 1 запрос/с, дисковый кеш; для закрытых данных задаются `NOMINATIM_URL`, `OVERPASS_URL`.
- Не удалять `outputs/`, `.venv` и директории сессий без подтверждения.
