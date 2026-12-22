# routes.py
import io
import hashlib
import threading
import os
import zipfile
from contextlib import ExitStack
from pathlib import Path
import json
import pandas as pd
from flask_login import LoginManager, UserMixin, login_user, logout_user, current_user
from flask import render_template_string
from flask import (
    Blueprint, current_app, request,
    send_file, render_template,
    jsonify, redirect, Response
)
from src.services.source_files import source_files, open_sources, stream_zip
from src.services.session_manager import (
    SessionManager, SessionBusy,
    POS_CONSTANTS_FILENAME,
    PZ_CONSTANTS_FILENAME,
    VOR_RESULT_JSON,
    PD_RESULT_JSON,
)
from src.services.mssk_lookup import get_mssk_code_map
from src.core.logger import setup_logger
from src.core.config import load_config
from src.core.modes import (
    to_pipeline_type, to_public_type,
    public_runs, public_session, mode_name,
)
from src.schemas import (
    ErrorResponse, SessionFull, SessionListResponse,
    UploadResponse, StatusResponse, DeleteResponse,
    PreviewResponse, RestoreResponse, HealthResponse,
    SelectRowsResponse, FilterHeightResponse, NewRunResponse,
    RunSwitchResponse, RunsListResponse, PositionLinksResponse,
    CheckModelFile, CheckModelResultResponse,
    FinalJsonBuildResponse, FinalJsonStatusResponse, FinalJsonResultResponse,
    WorksConstantsResponse, PosUploadResponse,
)

logger = setup_logger(__name__)

bp = Blueprint("main", __name__, url_prefix="/ifc-vor",
               static_folder="static/final_report", static_url_path="/final-report-assets")

# ---------- Авторизация ----------

USERS = {
    "admin": {
        'password': "admin54321",
        'role': "expert"
    },
    "test": {
        'password': "test",
        'role': "base"
    },
    "test1": {
        'password': "test1",
        'role': "base"
    }
}


class User(UserMixin):
    def __init__(self, username, role):
        self.id = username
        self.username = username
        self.role = role


login_manager = LoginManager()


@login_manager.user_loader
def load_user(username):
    if username in USERS:
        return User(username, USERS[username]['role'])
    return None


def init_login_manager():
    from flask import current_app
    if not hasattr(current_app, 'login_manager'):
        login_manager.init_app(current_app)


@bp.route('/login', methods=['GET', 'POST'])
def login():
    init_login_manager()
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        if username in USERS and USERS[username]['password'] == password:
            login_user(User(username, USERS[username]['role']))
            next_url = request.args.get('next', '/ifc-vor/')
            return f'<meta http-equiv="refresh" content="0; url={next_url}">'
        return '<h2>Неверный логин или пароль</h2><a href="/ifc-vor/login">Попробовать снова</a>'

    return render_template_string('''
    <html><body style="font-family: Arial; max-width: 400px; margin: 50px auto;">
    <h2>Вход в систему</h2>
    <form method="post">
        <input name="username" placeholder="Логин" required
               style="width: 100%; padding: 8px; margin: 5px 0;"><br>
        <input type="password" name="password" placeholder="Пароль" required
               style="width: 100%; padding: 8px; margin: 5px 0;"><br>
        <button type="submit" style="padding: 10px 20px; background: #007bff; color: white;
                border: none; cursor: pointer; width: 100%;">Войти</button>
    </form>
    </body></html>
    ''')


@bp.route('/logout')
def logout():
    logout_user()
    return '<h2>Вы вышли</h2><a href="/ifc-vor/login">Войти снова</a>'


@bp.before_request
def protect():
    if request.endpoint in ('main.login', 'main.logout', 'main.static', 'main.report_asset', 'flasgger.apispec', 'flasgger.static'):
        return None

    init_login_manager()

    if not current_user.is_authenticated:
        if request.path.startswith('/ifc-vor/api/'):
            return jsonify({"detail": "Требуется авторизация"}), 401
        return redirect('/ifc-vor/login?next=' + request.url)


# ---------- Менеджер сессий ----------

_manager: SessionManager | None = None
_manager_init_lock = threading.Lock()


def _get_manager() -> SessionManager:
    global _manager
    with _manager_init_lock:
        if _manager is None:
            cfg = load_config()
            _manager = SessionManager(
                upload_folder=current_app.config["UPLOAD_FOLDER"],
                output_folder=current_app.config["OUTPUT_FOLDER"],
                sessions_file=os.path.abspath(current_app.config["SESSIONS_FILE"]),
                perechen_xlsx=cfg.DOCUMENTS_PATH,
                koefs_xlsx=cfg.KOEFS_PATH
            )
            logger.info("SessionManager инициализирован")
        return _manager


def _ok(schema_instance, status: int = 200) -> Response:
    return Response(
        schema_instance.model_dump_json(exclude_none=False, by_alias=True),
        status=status,
        mimetype="application/json",
    )


def _err(schema_instance, status: int) -> Response:
    return Response(
        schema_instance.model_dump_json(by_alias=True),
        status=status,
        mimetype="application/json",
    )


# Версия общая для страницы, обоих iframe и их относительных ссылок.
_REPORT_VERSION = hashlib.sha256(b''.join(
    path.read_bytes() for path in sorted(Path(bp.static_folder).iterdir())
    if path.suffix in ('.html', '.css', '.js')
)).hexdigest()[:16]


@bp.get('/final-report-assets/<version>/<filename>')
def report_asset(version, filename):
    if version != _REPORT_VERSION:
        return Response(status=404)
    return bp.send_static_file(filename)


# ------- HTML -------

@bp.route("/", methods=["GET"])
def index():
    from flask import make_response
    response = make_response(render_template("index.html", report_version=_REPORT_VERSION))
    response.headers["Cache-Control"] = "no-store"
    return response


# ------- API -------

@bp.route("/api/health", methods=["GET"])
def health_check():
    """
    Проверка работоспособности сервиса.
    ---
    tags:
      - health
    responses:
      200:
        description: Сервис работает
        schema:
          type: object
          properties:
            status:
              type: string
              example: ok
            timestamp:
              type: string
              example: "2026-06-17T12:00:00"
    """
    try:
        if _get_manager().storage_error:
            return _err(ErrorResponse(detail='Ошибка сохранения истории'), 503)
    except (OSError, ValueError):
        logger.exception('Не удалось прочитать реестр сессий')
        return _err(ErrorResponse(detail='История недоступна'), 503)
    return _ok(HealthResponse(
        status="ok",
        timestamp=pd.Timestamp.now().isoformat()
    ))


@bp.route('/api/detect-tsn-period', methods=['POST'])
def detect_tsn_period():
    from src.services.tsn_period import pdf_indexes, estimate_parameters, document_period, catalog_addition, document_role
    if 'index' in request.form:
        import re
        index = request.form['index'].strip()
        if not re.fullmatch(r'[1-9]\d{0,5}', index):
            return jsonify({'detail': 'Некорректный индекс'}), 400
        return jsonify(addition=catalog_addition(int(index)))
    additions = set()
    files = request.files.getlist('documents')
    estimate = request.files.get('estimate')
    if len(files) > 5:
        return jsonify({'detail': 'Слишком много документов'}), 400
    found = set()
    roles = set()
    try:
        parameters = estimate_parameters(estimate.stream, estimate.filename) if estimate and estimate.filename else {}
        if parameters.get('index') or parameters.get('conflict'):
            return jsonify(parameters)
        for document in files:
            if (document.filename or '').lower().endswith('.xml'):
                from src.services.project_xml import xml_pages
                for i, fragment in enumerate(xml_pages(document.stream)):
                    if i == 0:
                        roles.add(document_role(fragment))
                    periods, extra = document_period(fragment)
                    found.update(periods)
                    additions.update(extra)
                continue
            if not (document.filename or '').lower().endswith('.pdf'):
                return jsonify({'detail': 'Поддерживаются PDF и XML'}), 400
            found.update(pdf_indexes(document.stream, additions, roles))
    except Exception:
        logger.exception('Не удалось определить период в документе')
        return jsonify({'detail': 'Не удалось прочитать документы'}), 400
    if parameters.get('addition'):
        additions.add(parameters['addition'])
    return jsonify(role=next(iter(roles)) if len(files) == len(roles) == 1 else None,
                   index=next(iter(found)) if len(found) == 1 else None, conflict=len(found) > 1,
                   addition=next(iter(additions)) if len(additions) == 1 else None,
                   addition_conflict=bool(parameters.get('addition_conflict') or len(additions) > 1))


@bp.route("/api/upload_ifc", methods=["POST"])
def upload_ifc():
    """
    Загрузка файла (IFC или PDF) и запуск фоновой обработки.
    ---
    tags:
      - upload
    consumes:
      - multipart/form-data
    parameters:
      - name: file
        in: formData
        type: file
        required: false
        description: IFC-файл или PDF-чертёж до 500 МБ. Обязателен без checkedSessionId.
      - name: checkedSessionId
        in: formData
        type: string
        description: Продолжить обработку сохранённых IFC в том же проекте без повторной загрузки
      - name: processingType
        in: formData
        type: string
        required: false
        default: "CS"
        description: Режим обработки — CS (ЦС, цифровой сборник; подбор через API ТСН)
          или AI (ИИ, искусственный интеллект; подбор через LLM), или ARCH
          (Архитектура; только архитектурные решения). Легаси-коды
          KR/AR также принимаются и эквивалентны CS/AI
      - name: posFile
        in: formData
        type: file
        required: false
        description: Дополнительный PDF/XML-файл ПОС (только для режима AI/ИИ) — из него
          извлекаются глобальные константы подбора работ
      - name: pzFile
        in: formData
        type: file
        required: false
        description: Дополнительный PDF/XML-файл пояснительной записки (только для
          режима AI/ИИ) — разбирается тем же пайплайном, что и ПОС; из него
          извлекаются глобальные константы, не найденные в IFC и ПОС
      - name: vorFile
        in: formData
        type: file
        required: false
        description: Дополнительный PDF-файл ВОР (ведомость объёмов работ, только
          для режима AI/ИИ) — из него извлекаются группы элементов, объёмы работ
          и единицы измерения
      - name: pdFile
        in: formData
        type: file
        required: false
        description: Дополнительный PDF/XML-файл ПД (проектная документация, только
          для режима AI/ИИ) — разбирается только текстовая часть; извлекаются
          характеристики элементов (класс бетона, прочность, пластичность,
          морозостойкость, водонепроницаемость)
      - name: autoLegend
        in: formData
        type: string
        required: false
        default: "true"
        description: >
          PDF: автоматически определять легенду чертежа. "true" (по умолчанию) —
          легенда определяется пайплайном как раньше; "false" — используется
          ручная легенда из параметра legend
      - name: legend
        in: formData
        type: string
        required: false
        description: >
          PDF, если autoLegend=false: JSON вида
          {"items":[{"label":"...", "image":"data:image/png;base64,...",
          "type":"image|pdf", "filename":"..."}]}. Поле image — data URL
          (base64) картинки или PDF-файла легенды
    responses:
      200:
        description: Файл принят, сессия создана, обработка запущена
        schema:
          type: object
          properties:
            sessionId:
              type: string
              example: "3fa85f64-5717-4562-b3fc-2c963f66afa6"
            status:
              type: string
              example: ifc_processing
            sourceType:
              type: string
              example: "ifc"
            message:
              type: string
              example: "IFC файл принят, начата обработка"
      400:
        description: Ошибка валидации
        schema:
          type: object
          properties:
            detail:
              type: string
      500:
        description: Внутренняя ошибка сервера
        schema:
          type: object
          properties:
            detail:
              type: string
    """
    checked_id = request.form.get('checkedSessionId')
    if checked_id:
        if request.files:
            return _err(ErrorResponse(detail="Для проверенной модели повторная загрузка не требуется"), 400)
        mode = to_pipeline_type(request.form.get("processingType"))
        try:
            result = _get_manager().start_checked_ifc(checked_id, mode, current_user.get_id())
        except ValueError as exc:
            return _err(ErrorResponse(detail=str(exc)), 409)
        return _ok(UploadResponse(**result, source_type='ifc', processing_type=to_public_type(mode)))

    if "file" not in request.files:
        return _err(ErrorResponse(detail="Файл не передан"), 400)

    f = request.files["file"]
    if not f.filename:
        return _err(ErrorResponse(detail="Пустое имя файла"), 400)

    filename_lower = f.filename.lower()
    is_ifc = filename_lower.endswith(".ifc")
    is_pdf = filename_lower.endswith(".pdf")

    if not is_ifc and len(request.files.getlist('file')) > 1:
        return _err(ErrorResponse(detail="Выберите один PDF или комплект IFC"), 400)
    if not is_ifc and not is_pdf:
        return _err(ErrorResponse(detail="Поддерживаются файлы .ifc и .pdf"), 400)

    f.seek(0, 2)
    size = f.tell()
    f.seek(0)

    max_size = 500 * 1024 * 1024
    if size > max_size:
        return _err(ErrorResponse(detail=f"Файл слишком большой. Максимум {max_size // (1024*1024)} МБ"), 413)

    period_text = request.form.get('period_index', '').strip()
    if period_text and (not period_text.isascii() or not period_text.isdigit() or not 1 <= int(period_text) <= 999999):
        return _err(ErrorResponse(detail='Укажите номер индекса периода ТСН целым числом'), 400)
    period_index = int(period_text) if period_text else None

    # Получаем режим обработки (ЦС или ИИ; легаси-коды KR/AR принимаются
    # как синонимы и приводятся к внутренним кодам пайплайна)
    processing_type = to_pipeline_type(request.form.get("processingType"))

    logger.info(
        f"Загрузка файла {f.filename}, режим обработки: "
        f"{mode_name(processing_type)} ({to_public_type(processing_type)})"
    )

    try:
        if is_ifc:
            uploads = request.files.getlist('file')
            if len(uploads) > 1:
                if processing_type == 'ARCH' or any(not (u.filename or '').lower().endswith('.ifc') for u in uploads):
                    return _err(ErrorResponse(detail='Для комплекта КР нужны только IFC в режиме ЦС или ИИ'), 400)
                for upload in uploads[1:]:
                    upload.seek(0, 2)
                    length = upload.tell()
                    upload.seek(0)
                    if not 0 < length <= max_size:
                        return _err(ErrorResponse(detail='Пустой IFC или превышено 500 МБ на файл'), 400)
                result = _get_manager().process_ifc(f, f.filename, processing_type, additional=uploads[1:])
            else:
                result = _get_manager().process_ifc(f, f.filename, processing_type)
            result["source_type"] = "ifc"
        else:
            # PDF: разбираем параметры легенды чертежа.
            # autoLegend="true" (по умолчанию) — легенда определяется
            # пайплайном как раньше. autoLegend="false" — используется
            # ручная легенда из параметра legend (JSON-строка).
            auto_legend = request.form.get("autoLegend", "true").strip().lower() != "false"
            manual_legend = None
            if not auto_legend:
                legend_raw = request.form.get("legend", "")
                if legend_raw:
                    try:
                        manual_legend = json.loads(legend_raw)
                    except json.JSONDecodeError:
                        return _err(ErrorResponse(detail="Некорректный формат легенды (ожидается JSON)"), 400)
                if manual_legend is None:
                    manual_legend = {"items": []}
                if not isinstance(manual_legend, dict):
                    return _err(ErrorResponse(detail="Легенда должна быть объектом"), 400)
                items = manual_legend.get("items")
                if not isinstance(items, list):
                    return _err(ErrorResponse(detail="Поле legend.items должно быть массивом"), 400)
                if not items:
                    return _err(ErrorResponse(detail="Легенда пуста: добавьте хотя бы один элемент или включите авто-определение"), 400)

                for idx, it in enumerate(items):
                    if not isinstance(it, dict):
                        return _err(ErrorResponse(detail=f"Элемент легенды #{idx + 1} должен быть объектом"), 400)
                    label = (it.get("label") or "").strip() if isinstance(it.get("label"), str) else ""
                    image = it.get("image")
                    if not label:
                        return _err(ErrorResponse(detail=f"У элемента легенды #{idx + 1} не указана подпись"), 400)
                    if not image or not isinstance(image, str):
                        return _err(ErrorResponse(detail=f"У элемента легенды #{idx + 1} отсутствует картинка"), 400)
                    if not image.startswith("data:"):
                        return _err(ErrorResponse(detail=f"Картинка элемента легенды #{idx + 1} должна быть data URL (base64)"), 400)
                    it["label"] = label  # нормализовали — убрали пробелы
                logger.info(
                    f"PDF: ручная легенда, элементов: {len(items)}"
                )
            else:
                logger.info("PDF: авто-определение легенды")

            result = _get_manager().process_pdf(
                f, f.filename, processing_type, manual_legend=manual_legend
            )
            result["source_type"] = "pdf"

        _get_manager()._update(result['session_id'], tsn_period_index=period_index, owner=current_user.get_id())

        # Дополнительный файл ПОС (режим ИИ): разбирается в фоне,
        # константы сохраняются в ПОС_глобальные_константы.json
        pos_file = request.files.get("posFile")
        if pos_file and pos_file.filename and processing_type in ("AR", "ARCH"):
            try:
                _get_manager().upload_pos(result["session_id"], pos_file, pos_file.filename)
            except ValueError as e:
                logger.warning(f"Файл ПОС не принят: {e}")
                _get_manager()._update(result["session_id"], pos_status="pos_error", pos_error=str(e), pos_progress_message=f"Файл ПОС не принят: {e}")

        # Дополнительный файл пояснительной записки ПЗ (режим ИИ): разбирается
        # тем же пайплайном, что и ПОС, константы сохраняются в
        # ПЗ_глобальные_константы.json
        pz_file = request.files.get("pzFile")
        if pz_file and pz_file.filename and processing_type in ("AR", "ARCH"):
            try:
                _get_manager().upload_pz(result["session_id"], pz_file, pz_file.filename)
            except ValueError as e:
                logger.warning(f"Файл ПЗ не принят: {e}")
                _get_manager()._update(result["session_id"], pz_status="pz_error", pz_error=str(e), pz_progress_message=f"Файл ПЗ не принят: {e}")

        # Дополнительный файл ВОР (режим ИИ): ведомость объёмов работ,
        # разбирается в фоне (doc_pdf_parser.parse_vor), результат —
        # ВОР_ведомость_объемов_работ.json/.xlsx
        vor_file = request.files.get("vorFile")
        if vor_file and vor_file.filename and processing_type in ("AR", "ARCH"):
            try:
                _get_manager().upload_vor(result["session_id"], vor_file, vor_file.filename)
            except ValueError as e:
                logger.warning(f"Файл ВОР не принят: {e}")
                _get_manager()._update(result["session_id"], vor_status="vor_error", vor_error=str(e), vor_progress_message=f"Файл ВОР не принят: {e}")

        # Дополнительный файл ПД (режим ИИ): проектная документация,
        # разбирается в фоне (doc_pdf_parser.parse_pd) — только текстовая часть,
        # результат — ПД_характеристики_элементов.json/.xlsx
        pd_file = request.files.get("pdFile")
        if pd_file and pd_file.filename and processing_type in ("AR", "ARCH"):
            try:
                _get_manager().upload_pd(result["session_id"], pd_file, pd_file.filename)
            except ValueError as e:
                logger.warning(f"Файл ПД не принят: {e}")
                _get_manager()._update(result["session_id"], pd_status="pd_error", pd_error=str(e), pd_progress_message=f"Файл ПД не принят: {e}")

        # В ответе клиенту отдаём публичный код режима (CS/AI)
        result["processing_type"] = to_public_type(result.get("processing_type", processing_type))
        return _ok(UploadResponse(**result))
    except ValueError as e:
        return _err(ErrorResponse(detail=str(e)), 400)
    except Exception as e:
        logger.error(f"Ошибка загрузки файла: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Внутренняя ошибка: {str(e)}"), 500)


@bp.route("/api/check_model", methods=["POST"])
@bp.route("/api/check-model", methods=["POST"])
def check_model_upload():
    """
    Загрузка IFC-файла и запуск проверки ЦИМ модели.
    ---
    tags:
      - check_model
    consumes:
      - multipart/form-data
    parameters:
      - name: files
        in: formData
        type: array
        items:
          type: file
        required: false
        description: >
          Один или несколько IFC-файлов (.ifc), максимум 500 МБ каждый.
          Поле `file` также принимается (обратная совместимость).
      - name: sessionId
        in: formData
        type: string
        description: Проверить уже загруженные модели проекта без передачи файлов
      - name: project
        in: formData
        type: boolean
        description: Сохранить модели для последующей обработки в той же сессии
      - name: processingType
        in: formData
        type: string
        description: Режим проекта AI, CS или ARCH
    responses:
      202:
        description: Файл принят, проверка запущена
        schema:
          type: object
          properties:
            sessionId:
              type: string
            status:
              type: string
              example: check_model_processing
            sourceType:
              type: string
              example: ifc
            processingType:
              type: string
              example: CS
            message:
              type: string
      400:
        description: Файл отсутствует или имеет неподдерживаемый формат
      413:
        description: Файл превышает допустимый размер
      500:
        description: Внутренняя ошибка сервера
    """
    uploaded_files = request.files.getlist("files") or request.files.getlist("file")
    uploaded_files = [item for item in uploaded_files if item and item.filename]
    project_id = request.form.get("sessionId")
    if not uploaded_files and not project_id:
        return _err(ErrorResponse(detail="Файл не передан"), 400)

    max_size = 500 * 1024 * 1024
    for uploaded_file in uploaded_files:
        extension = os.path.splitext(uploaded_file.filename)[1].lower()
        if extension != ".ifc":
            return _err(
                ErrorResponse(
                    detail=(
                        "Для проверки ЦИМ модели поддерживается только .ifc "
                        f"(получен {uploaded_file.filename})"
                    )
                ),
                400,
            )

        uploaded_file.seek(0, 2)
        size = uploaded_file.tell()
        uploaded_file.seek(0)
        if size > max_size:
            return _err(
                ErrorResponse(
                    detail=(
                        f"Файл {uploaded_file.filename} слишком большой. "
                        f"Максимум {max_size // (1024 * 1024)} МБ"
                    )
                ),
                413,
            )

    try:
        manager = _get_manager()
        if project_id:
            if uploaded_files:
                raise ValueError('Проверка использует сохранённые модели проекта')
            result = manager.check_project(project_id, current_user.get_id())
        elif request.form.get('project') == 'true':
            mode = to_pipeline_type(request.form.get('processingType'))
            if mode == 'ARCH' and len(uploaded_files) > 1:
                raise ValueError('Для АР выберите одну модель IFC')
            result = manager.process_ifc(uploaded_files[0], uploaded_files[0].filename, mode,
                                         additional=uploaded_files[1:], check_only=True, owner=current_user.get_id())
        else:
            result = manager.process_check_model(uploaded_files, [item.filename for item in uploaded_files])
        response = _ok(
            UploadResponse(
                session_id=result["session_id"],
                status=result["status"],
                source_type="ifc",
                processing_type="CS",
                message=result["message"],
            ),
            status=202,
        )
        response.headers["Location"] = (
            f"/ifc-vor/api/check_model/{result['session_id']}"
        )
        response.headers["Retry-After"] = "2"
        return response
    except ValueError as exc:
        return _err(ErrorResponse(detail=str(exc)), 400)
    except Exception as exc:
        logger.error("Ошибка запуска проверки ЦИМ модели: %s", exc, exc_info=True)
        return _err(ErrorResponse(detail=f"Внутренняя ошибка: {exc}"), 500)


@bp.route("/api/check_model/<session_id>", methods=["GET"])
@bp.route("/api/check-model/<session_id>", methods=["GET"])
def check_model_result(session_id: str):
    """
    Результат проверки ЦИМ модели.
    ---
    tags:
      - check_model
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
    responses:
      200:
        description: Проверка завершена
        schema:
          type: object
          properties:
            sessionId:
              type: string
            status:
              type: string
            progress:
              type: integer
            progressMessage:
              type: string
            report:
              type: object
            files:
              type: array
              items:
                type: object
      202:
        description: Проверка ещё выполняется
      404:
        description: Сессия не найдена
      409:
        description: Сессия не относится к проверке ЦИМ
      422:
        description: Ошибка проверки
    """
    if not session_id or len(session_id) < 8:
        return _err(ErrorResponse(detail="Некорректный ID сессии"), 400)

    manager = _get_manager()
    session = manager.get(session_id)
    if not session:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    if session.get('model_check'):
        session = session['model_check']
    elif session.get("session_type") != "check_model":
        return _err(
            ErrorResponse(detail="Сессия не относится к проверке ЦИМ модели"),
            409,
        )
    if session.get("status") == "error":
        return _err(
            ErrorResponse(
                detail=session.get("error") or "Ошибка проверки ЦИМ модели"
            ),
            422,
        )

    if session.get("status") != "completed":
        response = _ok(
            CheckModelResultResponse(
                session_id=session_id,
                status=session.get("status", "check_model_processing"),
                progress=session.get("progress", 0),
                progress_message=session.get("progress_message", ""),
            ),
            status=202,
        )
        response.headers["Retry-After"] = "2"
        return response

    session_dir = os.path.join(manager.output_folder, session_id)
    report = session.get("check_model_report")
    if not isinstance(report, dict):
        if session.get('session_type') != 'check_model':
            session_dir = os.path.join(session_dir, 'check_model')
        report_path = os.path.join(session_dir, "Проверка_ЦИМ_модели_отчет.json")
        if os.path.isfile(report_path):
            try:
                with open(report_path, "r", encoding="utf-8") as stream:
                    report = json.load(stream)
            except (OSError, ValueError):
                report = None

    files = []
    for item in session.get("files", []):
        if not isinstance(item, dict):
            continue
        filename = item.get("filename") or os.path.basename(item.get("path", ""))
        if not filename:
            continue
        files.append(
            CheckModelFile(
                filename=filename,
                size=int(item.get("size") or 0),
                download_url=item.get("download_url")
                or f"/ifc-vor/api/session/{session_id}/download/{filename}",
            )
        )

    return _ok(
        CheckModelResultResponse(
            session_id=session_id,
            status=session.get("status", "completed"),
            progress=session.get("progress", 100),
            progress_message=session.get("progress_message", ""),
            report=report,
            files=files,
        )
    )


def _result_files(session):
    # A recalculation replaces the workbook under the same name, also in old sessions.
    files = list(session.get('files') or [])
    for i, item in enumerate(files):
        if item.get('filename') == 'Смета_по_сформированному_перечню.xlsx' and item.get('path'):
            try:
                stat = os.stat(item['path'])
            except OSError:
                continue
            files[i] = dict(item, modified_at=stat.st_mtime, size=stat.st_size)
    return files


def _session_response(session):
    data = public_session(session)
    data['check_status'] = session.get('model_check', {}).get('status')
    data['files'] = _result_files(session)
    data['source_files'] = {label: name for label, (name, _) in source_files(session).items()}
    return SessionFull(**data)


@bp.route("/api/sessions", methods=["GET"])
def list_sessions():
    """
    Список всех сессий обработки.
    ---
    tags:
      - sessions
    responses:
      200:
        description: Массив сессий
        schema:
          type: object
          properties:
            sessions:
              type: array
              items:
                $ref: '#/definitions/SessionFull'
            total:
              type: integer
    definitions:
      SessionFile:
        type: object
        properties:
          path:
            type: string
          filename:
            type: string
          size:
            type: integer
          downloadUrl:
            type: string
      SessionFull:
        type: object
        properties:
          sessionId:
            type: string
          createdAt:
            type: string
          status:
            type: string
          ifcFileName:
            type: string
          excelFileName:
            type: string
          buildingHeight:
            type: number
          files:
            type: array
            items:
              $ref: '#/definitions/SessionFile'
          progress:
            type: integer
          progressMessage:
            type: string
          hasResults:
            type: boolean
          error:
            type: string
    """
    try:
        manager = _get_manager()
        if request.args.get('view') != 'history' or os.path.isdir(os.path.join(manager.output_folder, 'comparisons')):
            _get_comparison_manager()  # Import legacy comparison sessions before listing history.
        raw = manager.list_sessions()
        if request.args.get('view') == 'history':
            for session in raw:
                session.pop('selected_rows', None)
                session.pop('construction_types', None)
                session['can_resume'] = bool(SessionManager.interrupted_run(session))
                session.pop('runs', None)
        # processing_type сессий и запусков приводим к публичным кодам CS/AI
        sessions = [_session_response(s) for s in raw]
        return _ok(SessionListResponse(sessions=sessions, total=len(sessions)))
    except Exception as e:
        logger.error(f"Ошибка списка сессий: {e}", exc_info=True)
        return _err(ErrorResponse(detail=str(e)), 500)


@bp.route("/api/session/<session_id>/status", methods=["GET"])
def get_status(session_id: str):
    """
    Краткий статус сессии (для поллинга).
    ---
    tags:
      - sessions
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    responses:
      200:
        description: Статус сессии
        schema:
          type: object
          properties:
            sessionId:
              type: string
            status:
              type: string
              enum: [ifc_processing, selecting_rows, processing, completed, error]
            realStatus:
              type: string
            progress:
              type: integer
            progressMessage:
              type: string
            error:
              type: string
            hasResults:
              type: boolean
            files:
              type: array
              items:
                $ref: '#/definitions/SessionFile'
      400:
        description: Некорректный ID сессии
      404:
        description: Сессия не найдена
    """
    if not session_id or len(session_id) < 8:
        return _err(ErrorResponse(detail="Некорректный ID сессии"), 400)

    s = _get_manager().get(session_id)
    if not s:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)

    status_mapping = {
        "ifc_processing": "processing",
        "pdf_processing": "processing",
        "check_model_processing": "processing",
        "reference_processing": "processing",
        "ifc_processed": "selecting_rows",
        "selecting_rows": "selecting_rows",
        "filtering_type": "filtering_type",
        "filtering_height": "filtering_height",
        "processing": "processing",
        "completed": "completed",
        "error": "error",
    }

    return _ok(StatusResponse(
        session_id=s["session_id"],
        status=status_mapping.get(s["status"], s["status"]),
        real_status=s["status"],
        progress=s.get("progress", 0),
        progress_message=s.get("progress_message", ""),
        error=s.get("error"),
        has_results=s.get("has_results", False),
        files=_result_files(s),
    ))


@bp.route("/api/session/<session_id>", methods=["GET"])
def get_session(session_id: str):
    """
    Полные данные сессии.
    ---
    tags:
      - sessions
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    responses:
      200:
        description: Данные сессии
        schema:
          $ref: '#/definitions/SessionFull'
      400:
        description: Некорректный ID
      404:
        description: Сессия не найдена
    """
    if not session_id or len(session_id) < 8:
        return _err(ErrorResponse(detail="Некорректный ID сессии"), 400)

    manager = _get_manager()
    if not manager.get(session_id):
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)

    manager.ensure_project_address(session_id)
    return _ok(_session_response(manager.get(session_id)))


def _ifc_estimate_evidence(session, folder):
    from src.services.typical_vor_documents import detect
    documents = {kind: session[f'{kind}_file_path'] for kind in ('pos', 'pz', 'pd')
                 if session.get(f'{kind}_file_path') and Path(session[f'{kind}_file_path']).is_file()}
    return detect(folder / 'model.ifc', documents, folder)


@bp.route('/api/session/<session_id>/moscow-zone', methods=['POST'])
def moscow_zone(session_id):
    from src.services.moscow_zone import locate
    manager = _get_manager()
    session = manager.get(session_id)
    if not session or (session.get('owner') and session['owner'] != current_user.get_id()):
        return jsonify(detail='Проект не найден'), 404
    address = session.get('project_address')
    if not address and session.get('source_type') == 'ifc':
        manager.ensure_project_address(session_id)
        address = (manager.get(session_id) or {}).get('project_address')
    if not address and session.get('source_type') == 'ifc':
        found = _ifc_estimate_evidence(session, Path(manager.output_folder) / session_id)
        address = found.get('project_evidence', {}).get('address', {}).get('value')
    return jsonify(address=address, **locate(address))


@bp.route("/api/session/<session_id>", methods=["PATCH"])
def rename_session(session_id: str):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {"title"}:
        return _err(ErrorResponse(detail="Передайте поле title с названием проекта"), 400)
    try:
        session = _get_manager().rename(session_id, payload["title"])
    except OSError:
        logger.exception('Не удалось сохранить изменения сессии %s', session_id)
        return _err(ErrorResponse(detail='Не удалось сохранить историю'), 503)
    except ValueError as exc:
        return _err(ErrorResponse(detail=str(exc)), 400)
    except KeyError:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    return _ok(_session_response(session))


@bp.route("/api/session/<session_id>", methods=["DELETE"])
def delete_session(session_id: str):
    """
    Удаление сессии и всех связанных файлов.
    ---
    tags:
      - sessions
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    responses:
      200:
        description: Сессия удалена
        schema:
          type: object
          properties:
            deleted:
              type: boolean
            sessionId:
              type: string
      404:
        description: Сессия не найдена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    try:
        ok = _get_manager().delete(session_id)
    except SessionBusy as e:
        return _err(ErrorResponse(detail=str(e)), 409)
    except OSError:
        logger.exception('Не удалось сохранить удаление сессии %s', session_id)
        return _err(ErrorResponse(detail='Не удалось сохранить историю'), 503)
    if not ok:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)

    return _ok(DeleteResponse(deleted=True, session_id=session_id))


@bp.route("/api/session/<session_id>/restore", methods=["POST"])
def restore_session(session_id: str):
    """
    Восстановить данные сессии для продолжения работы.
    ---
    tags:
      - sessions
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    responses:
      200:
        description: Данные для восстановления интерфейса
        schema:
          type: object
          properties:
            sessionId:
              type: string
            status:
              type: string
            progress:
              type: integer
            progressMessage:
              type: string
            hasResults:
              type: boolean
            buildingHeight:
              type: number
            selectedRowsCount:
              type: integer
            files:
              type: array
              items:
                $ref: '#/definitions/SessionFile'
            processingType:
              type: string
              example: "CS"
      400:
        description: Некорректный ID
      404:
        description: Сессия не найдена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    s = _get_manager().get(session_id)
    if not s:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)

    current_run_id = s.get("current_run_id")
    current_run = next((run for run in s.get("runs", []) if current_run_id and run.get("run_id") == current_run_id), {})
    current_files = _result_files(current_run if current_run.get("files") else s)
    current_run_floor_height = current_run.get("floor_height")

    return _ok(RestoreResponse(
        check_status=s.get('model_check', {}).get('status'),
        source_files={label: name for label, (name, _) in source_files(s).items()},
        session_type=s.get("session_type", "reference" if s.get("is_reference_session") else "processing"),
        session_id=s["session_id"],
        status=s["status"],
        progress=s.get("progress", 0),
        progress_message=s.get("progress_message", ""),
        has_results=s.get("has_results", False),
        files=current_files,
        construction_types=s.get("construction_types", {}),
        building_height=s.get("building_height"),
        tsn_period_index=current_run.get("tsn_period_index", s.get("tsn_period_index")),
        tsn_addition=current_run.get("tsn_addition", s.get("tsn_addition")),
        floor_height=current_run_floor_height,
        selected_rows_count=len(s.get("selected_rows", []) or []),
        source_type=s.get("source_type"),
        runs=public_runs(s.get("runs", [])),
        current_run_id=s.get("current_run_id"),
        processing_type=to_public_type(s.get("processing_type")),
    ))


@bp.route("/api/session/<session_id>/preview", methods=["GET"])
def preview_excel(session_id: str):
    """
    Предпросмотр Excel-таблицы после обработки IFC (для выбора строк).
    ---
    tags:
      - files
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    responses:
      200:
        description: Заголовки и строки таблицы
        schema:
          type: object
          properties:
            headers:
              type: array
              items:
                type: string
            rows:
              type: array
              items:
                type: array
                items:
                  type: string
            totalRows:
              type: integer
            savedTypes:
              type: object
            processingType:
              type: string
      404:
        description: Сессия или файл не найдены
      500:
        description: Ошибка чтения файла
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    s = _get_manager().get(session_id)
    if not s:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)

    # Ищем Excel в original/ директории — ТОЛЬКО исправленный или объединенный
    excel_path = None
    session_dir = os.path.join(_get_manager().output_folder, session_id)
    original_dir = os.path.join(session_dir, 'original')
    search_dir = original_dir if os.path.exists(original_dir) else session_dir

    if os.path.exists(search_dir):
        for f in os.listdir(search_dir):
            if f.endswith('.xlsx'):
                # ПРОПУСКАЕМ сгруппированные и сокращённые
                if 'сгруппированный' in f.lower() or 'сокращенный' in f.lower():
                    continue
                if 'ДЛЯ_СМЕТЧИКА' in f:
                    excel_path = os.path.join(search_dir, f)
                    logger.info(f"Найден Excel для preview: {f}")
                    break

    # Fallback: старый путь из сессии
    if not excel_path or not os.path.exists(excel_path):
        excel_path = s.get("excel_file_path")
        logger.info(f"Использую fallback Excel: {excel_path}")

    if not excel_path or not os.path.exists(excel_path):
        return _err(ErrorResponse(detail="Excel файл не найден"), 404)

    def build():
        return _build_preview(session_id, s, session_dir, search_dir, excel_path)

    if s.get("source_type") != "ifc":
        return build()
    from .services.preview_cache import cached_preview
    return cached_preview(Path(session_dir), Path(excel_path), s, build)


def _build_preview(session_id, s, session_dir, search_dir, excel_path):
    complete = True
    try:
        if excel_path.endswith(".csv"):
            df = pd.read_csv(excel_path)
        else:
            df = pd.read_excel(excel_path)
    except Exception as e:
        return _err(ErrorResponse(detail=f"Ошибка чтения файла: {str(e)}"), 500)

    from .services.column_section import enrich_frame
    df = enrich_frame(df, excel_path)
    headers = df.columns.tolist()
    rows = df.fillna("-").astype(str).values.tolist()
    saved_types = s.get("construction_types", {})

    # Проверяем наличие чертежа и условных обозначений
    has_blueprint_image = False
    has_materials_md = False
    has_ifc_elements_json = False
    has_ifc_grouped_json = False

    source_type = s.get("source_type")

    for f in os.listdir(search_dir) if os.path.exists(search_dir) else []:
        if f.startswith("blueprint_painted") and f.endswith(".png"):
            has_blueprint_image = True
        if f == "materials_colors.md":
            has_materials_md = True

    # JSON/XLSX-справочники лежат в корне директории сессии.
    # Показываем их наличие только для режима ЦС: в ИИ цифровой сборник не
    # используется, справочники не строятся и кнопки не отображаются.
    if os.path.exists(session_dir) and s.get("processing_type", "KR") == "KR":
        has_ifc_elements_json = os.path.exists(os.path.join(session_dir, "ifc_elements_output.json"))
        has_ifc_grouped_json = os.path.exists(os.path.join(session_dir, "ifc_raw_elements_grouped.json"))

    # После чтения основного Excel
    building_height = None
    floor_height = None
    height_sheet = None
    try:
        xls = pd.ExcelFile(excel_path)

        # Ищем лист с высотой
        height_sheet = None
        for sheet_name in xls.sheet_names:
            if 'высота' in sheet_name.lower():
                height_sheet = sheet_name
                break

        if height_sheet:
            df_height = pd.read_excel(excel_path, sheet_name=height_sheet)
            logger.info(f"Лист высоты: {height_sheet}, колонки: {df_height.columns.tolist()}")

            # Ищем значение высоты
            for col in df_height.columns:
                col_lower = str(col).lower()
                if 'значение' in col_lower or 'высота' in col_lower or 'height' in col_lower:
                    for _, row_data in df_height.iterrows():
                        try:
                            val = float(row_data[col])
                            if val > 0:
                                building_height = val
                                logger.info(f"Найдена высота: {building_height} м")
                                break
                        except (ValueError, TypeError):
                            pass
                    if building_height:
                        break

            # Если не нашли по колонкам — ищем в первой строке
            if not building_height:
                for _, row_data in df_height.iterrows():
                    for col in df_height.columns:
                        try:
                            val = float(row_data[col])
                            if 1 < val < 10000:
                                building_height = val
                                logger.info(f"Найдена высота (по значению): {building_height} м")
                                break
                        except (ValueError, TypeError):
                            pass
                    if building_height:
                        break
    except Exception as e:
        complete = False
        logger.warning(f"Не удалось прочитать высоту: {e}")

    # Высота основного этажа (режим ИИ) — строка «Высота основного этажа» листа высот
    if height_sheet:
        try:
            df_floor = pd.read_excel(excel_path, sheet_name=height_sheet)
            for _, row_data in df_floor.iterrows():
                row_values = [str(v).lower() for v in row_data.values]
                if not any("основного этажа" in v for v in row_values):
                    continue
                for v in row_data.values:
                    try:
                        val = float(v)
                    except (ValueError, TypeError):
                        continue
                    if 0 < val < 10000:
                        floor_height = val
                        break
                if floor_height is not None:
                    break
        except Exception as e:
            complete = False
            logger.warning(f"Не удалось прочитать высоту этажа: {e}")

    # Карта материалов для группировки превью по материалу
    materials_group_map = None
    if s.get("processing_type", "KR") in ("AR", "KR", "ARCH"):
        try:
            from src.services.materials_lookup import (
                build_materials_lookup,
                resolve_material_group_with_code,
                material_code_options,
            )
            mat_lookup, _ = build_materials_lookup()
            raw_map = _get_manager()._load_material_layer_map(session_id)
            if raw_map and 'GlobalId' in df.columns:
                materials_group_map = {}
                for gid in df['GlobalId'].dropna().astype(str).unique():
                    raw_val = raw_map.get(gid, '')
                    name, order, code = resolve_material_group_with_code(raw_val, mat_lookup)
                    # Неполный код МССК материала (напр. «СТ 00 15» —
                    # «Железобетон»): в превью строка группы подсвечивается,
                    # пользователь уточняет материал (сборный/монолитный).
                    options = material_code_options(code) if code else []
                    materials_group_map[gid] = {
                        "name": name,
                        "order": order,
                        "code": code,
                        "incomplete": len(options) >= 2,
                        "options": options,
                    }
        except Exception as e:
            complete = False
            logger.warning(f"Не удалось построить карту материалов для превью: {e}", exc_info=True)
            materials_group_map = None

    response = _ok(PreviewResponse(
        headers=headers,
        rows=rows,
        total_rows=len(df),
        saved_types=saved_types,
        building_height=building_height,
        floor_height=floor_height,
        source_type=source_type,
        has_blueprint_image=has_blueprint_image,
        has_materials_md=has_materials_md,
        has_ifc_elements_json=has_ifc_elements_json,
        has_ifc_grouped_json=has_ifc_grouped_json,
        processing_type=to_public_type(s.get("processing_type")),
        mssk_code_map=get_mssk_code_map(),
        materials_group_map=materials_group_map,
    ))
    if not complete:
        response.cache_control.no_store = True
    return response


@bp.route("/api/session/<session_id>/works_constants", methods=["GET"])
def get_works_constants(session_id: str):
    """
    Схема констант подбора работ (режим ИИ (AI), ранее АР) + значения,
    определённые по модели IFC.
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    responses:
      200:
        description: Список констант (name, title, values, default) и
          определённые из IFC значения (высота здания, высота этажа)
        schema:
          type: object
          properties:
            sessionId:
              type: string
            processingType:
              type: string
            constants:
              type: array
              items:
                type: object
            detected:
              type: object
      404:
        description: Сессия не найдена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    s = _get_manager().get(session_id)
    if not s:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)

    if request.args.get('project_evidence') == '1':
        from pathlib import Path
        folder = Path(_get_manager().output_folder) / session_id
        found = _ifc_estimate_evidence(s, folder)
        evidence = found.get('project_evidence', {})
        run_dir = _vor_comparison_run_dir(str(folder), session_id)
        parameters_path = Path(run_dir) / 'Параметры_проекта_ВОР.json' if run_dir else None
        try:
            parameters = json.loads(parameters_path.read_text(encoding='utf-8')) if parameters_path and parameters_path.is_file() else {}
        except (OSError, ValueError):
            parameters = {}
        return _pd_jsonify({'project_evidence': evidence, 'parameters': parameters, 'building_height_m': found.get('building_height_m'), 'height_source': found.get('height_source'), 'height_from_table': found.get('height_from_table', False), 'height_candidates': found.get('height_candidates', [])})

    from src.services.works_table_selector import get_constants_schema

    detected: dict = {}

    # Значения высот из IFC_глобальные_константы.json (формируется zero_step
    # по отметкам элементов IFC; основной источник).
    ifc_constants_path = os.path.join(
        _get_manager().output_folder, session_id, "IFC_глобальные_константы.json"
    )
    if os.path.isfile(ifc_constants_path):
        try:
            with open(ifc_constants_path, "r", encoding="utf-8") as f:
                ifc_data = json.load(f)
            ifc_detected = {
                k: v.get("value")
                for k, v in (ifc_data.get("constants") or {}).items()
                if isinstance(v, dict)
            }
            for key in ("building_height_m", "floor_height", "total_height_m",
                        "top_elevation_m", "min_ground_elevation_m"):
                try:
                    val = float(ifc_detected.get(key))
                    # min_ground_elevation_m может быть 0 (отметка земли)
                    if val > 0 or (key == "min_ground_elevation_m" and val >= 0):
                        # В UI константа высоты этажа называется floor_height_m
                        detected["floor_height_m" if key == "floor_height" else key] = round(val, 3)
                except (TypeError, ValueError):
                    continue
            # Строковая константа «Этажность здания» (одноэтажное/многоэтажное),
            # определённая по колонке «Этаж» IFC — передаётся как есть.
            # Для старых сессий (без константы в IFC_глобальные_константы.json) —
            # fallback по Excel полной модели.
            storeys_type = ifc_detected.get("building_storeys_type")
            if not storeys_type:
                try:
                    from src.services.zero_step import detect_storeys_type_from_session

                    storeys_type = detect_storeys_type_from_session(
                        os.path.join(_get_manager().output_folder, session_id)
                    )
                except Exception as e:
                    logger.warning(f"Не удалось определить этажность здания: {e}")
            if storeys_type:
                detected["building_storeys_type"] = str(storeys_type)
        except Exception as e:
            logger.warning(f"Не удалось прочитать константы IFC: {e}")

    # Fallback: значения высот из листа 'Высота_здания' исходного Excel сессии
    # (для сессий, обработанных до появления IFC_глобальные_константы.json).
    if not detected:
        excel_path = _get_manager()._get_original_excel_path(session_id)
        if excel_path and os.path.exists(excel_path):
            try:
                df_height = pd.read_excel(excel_path, sheet_name="Высота_здания")
                label_col = None
                value_col = None
                for col in df_height.columns:
                    cl = str(col).lower()
                    if label_col is None and "параметр" in cl:
                        label_col = col
                    if value_col is None and "значение_м" in cl and not cl.endswith("_мм"):
                        value_col = col
                if label_col is not None and value_col is not None:
                    labels_map = {
                        "высота надземной части": "building_height_m",
                        "высота основного этажа": "floor_height_m",
                        "общая высота здания": "total_height_m",
                        "максимальная отметка надземной части": "top_elevation_m",
                    }
                    for _, row_data in df_height.iterrows():
                        label = str(row_data.get(label_col, "")).strip().lower()
                        key = labels_map.get(label)
                        if not key:
                            continue
                        try:
                            val = float(row_data.get(value_col))
                            if val > 0:
                                detected[key] = round(val, 3)
                        except (ValueError, TypeError):
                            continue
            except Exception as e:
                logger.warning(f"Не удалось прочитать высоты из Excel: {e}")

    # Значения констант из файла ПОС (ПОС_глобальные_константы.json в сессии)
    pos_detected: dict = {}
    pos_ready = False
    pos_file_name = None
    pos_constants_path = os.path.join(
        _get_manager().output_folder, session_id, POS_CONSTANTS_FILENAME
    )
    if os.path.isfile(pos_constants_path):
        try:
            with open(pos_constants_path, "r", encoding="utf-8") as f:
                pos_data = json.load(f)
            pos_detected = {
                k: v.get("value")
                for k, v in (pos_data.get("constants") or {}).items()
                if isinstance(v, dict) and v.get("value")
            }
            pos_ready = True
            pos_file_name = pos_data.get("file_name")
        except Exception as e:
            logger.warning(f"Не удалось прочитать константы ПОС: {e}")

    # Значения констант из файла пояснительной записки
    # (ПЗ_глобальные_константы.json в сессии)
    pz_detected: dict = {}
    pz_ready = False
    pz_file_name = None
    pz_constants_path = os.path.join(
        _get_manager().output_folder, session_id, PZ_CONSTANTS_FILENAME
    )
    if os.path.isfile(pz_constants_path):
        try:
            with open(pz_constants_path, "r", encoding="utf-8") as f:
                pz_data = json.load(f)
            pz_detected = {
                k: v.get("value")
                for k, v in (pz_data.get("constants") or {}).items()
                if isinstance(v, dict) and v.get("value")
            }
            pz_ready = True
            pz_file_name = pz_data.get("file_name")
        except Exception as e:
            logger.warning(f"Не удалось прочитать константы ПЗ: {e}")

    # Результаты разбора ВОР (ведомость объёмов работ, ВОР_ведомость_объемов_работ.json)
    vor_ready = False
    vor_file_name = None
    vor_count = None
    vor_result_path = os.path.join(
        _get_manager().output_folder, session_id, VOR_RESULT_JSON
    )
    if os.path.isfile(vor_result_path):
        try:
            with open(vor_result_path, "r", encoding="utf-8") as f:
                vor_data = json.load(f)
            vor_ready = True
            vor_file_name = vor_data.get("file_name")
            vor_count = len(vor_data.get("items") or [])
        except Exception as e:
            logger.warning(f"Не удалось прочитать результат ВОР: {e}")

    # Результаты разбора ПД (проектная документация, ПД_характеристики_элементов.json)
    pd_ready = False
    pd_file_name = None
    pd_count = None
    pd_result_path = os.path.join(
        _get_manager().output_folder, session_id, PD_RESULT_JSON
    )
    if os.path.isfile(pd_result_path):
        try:
            with open(pd_result_path, "r", encoding="utf-8") as f:
                pd_data = json.load(f)
            pd_ready = True
            pd_file_name = pd_data.get("file_name")
            pd_count = len(pd_data.get("items") or [])
        except Exception as e:
            logger.warning(f"Не удалось прочитать результат ПД: {e}")

    return _ok(WorksConstantsResponse(
        session_id=session_id,
        processing_type=to_public_type(s.get("processing_type")),
        constants=get_constants_schema(),
        detected=detected,
        pos_detected=pos_detected,
        pos_ready=pos_ready,
        pos_file_name=pos_file_name,
        pos_status=s.get("pos_status"),
        pz_detected=pz_detected,
        pz_ready=pz_ready,
        pz_file_name=pz_file_name,
        pz_status=s.get("pz_status"),
        vor_ready=vor_ready,
        vor_file_name=vor_file_name,
        vor_status=s.get("vor_status"),
        vor_count=vor_count,
        pd_ready=pd_ready,
        pd_file_name=pd_file_name,
        pd_status=s.get("pd_status"),
        pd_count=pd_count,
    ))


@bp.route("/api/session/<session_id>/upload_pos", methods=["POST"])
def upload_pos(session_id: str):
    """
    Загрузка PDF/XML-файла ПОС (проект организации строительства) для сессии
    (режим ИИ (AI), ранее АР).
    ---
    tags:
      - upload
    consumes:
      - multipart/form-data
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
      - name: file
        in: formData
        type: file
        required: true
        description: PDF/XML-файл ПОС, максимум 500 МБ
    responses:
      200:
        description: Файл ПОС принят, фоновый разбор глобальных констант запущен
        schema:
          type: object
          properties:
            sessionId:
              type: string
            status:
              type: string
              example: "pos_processing"
            message:
              type: string
      400:
        description: Ошибка валидации (не PDF/XML, не режим ИИ (AI) и т.п.)
      404:
        description: Сессия не найдена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)
    if "file" not in request.files:
        return _err(ErrorResponse(detail="Файл не передан"), 400)

    f = request.files["file"]
    if not f.filename:
        return _err(ErrorResponse(detail="Пустое имя файла"), 400)
    if not f.filename.lower().endswith((".pdf", ".xml")):
        return _err(ErrorResponse(detail="Файл ПОС должен быть в формате PDF или XML"), 400)

    f.seek(0, 2)
    size = f.tell()
    f.seek(0)
    max_size = 500 * 1024 * 1024
    if size > max_size:
        return _err(ErrorResponse(detail=f"Файл слишком большой. Максимум {max_size // (1024*1024)} МБ"), 413)

    try:
        result = _get_manager().upload_pos(session_id, f, f.filename)
        logger.info(f"Файл ПОС принят для сессии {session_id}: {f.filename}")
        return _ok(PosUploadResponse(**result))
    except ValueError as e:
        status = 404 if "не найдена" in str(e).lower() else 400
        return _err(ErrorResponse(detail=str(e)), status)
    except Exception as e:
        logger.error(f"Ошибка загрузки файла ПОС: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Внутренняя ошибка: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/upload_pz", methods=["POST"])
def upload_pz(session_id: str):
    """
    Загрузка PDF/XML-файла пояснительной записки (ПЗ) для сессии
    (режим ИИ (AI), ранее АР).
    Разбирается тем же пайплайном и той же LLM, что и файл ПОС:
    из документа извлекаются глобальные константы подбора работ
    → ПЗ_глобальные_константы.json.
    ---
    tags:
      - upload
    consumes:
      - multipart/form-data
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
      - name: file
        in: formData
        type: file
        required: true
        description: PDF/XML-файл пояснительной записки, максимум 500 МБ
    responses:
      200:
        description: Файл ПЗ принят, фоновый разбор глобальных констант запущен
        schema:
          type: object
          properties:
            sessionId:
              type: string
            status:
              type: string
              example: "pz_processing"
            message:
              type: string
      400:
        description: Ошибка валидации (не PDF/XML, не режим ИИ (AI) и т.п.)
      404:
        description: Сессия не найдена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)
    if "file" not in request.files:
        return _err(ErrorResponse(detail="Файл не передан"), 400)

    f = request.files["file"]
    if not f.filename:
        return _err(ErrorResponse(detail="Пустое имя файла"), 400)
    if not f.filename.lower().endswith((".pdf", ".xml")):
        return _err(ErrorResponse(detail="Файл пояснительной записки должен быть в формате PDF или XML"), 400)

    f.seek(0, 2)
    size = f.tell()
    f.seek(0)
    max_size = 500 * 1024 * 1024
    if size > max_size:
        return _err(ErrorResponse(detail=f"Файл слишком большой. Максимум {max_size // (1024*1024)} МБ"), 413)

    try:
        result = _get_manager().upload_pz(session_id, f, f.filename)
        logger.info(f"Файл ПЗ принят для сессии {session_id}: {f.filename}")
        return _ok(PosUploadResponse(**result))
    except ValueError as e:
        status = 404 if "не найдена" in str(e).lower() else 400
        return _err(ErrorResponse(detail=str(e)), status)
    except Exception as e:
        logger.error(f"Ошибка загрузки файла ПЗ: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Внутренняя ошибка: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/upload_vor", methods=["POST"])
def upload_vor(session_id: str):
    """
    Загрузка PDF-файла ВОР (ведомость объёмов работ) для сессии
    (режим ИИ (AI), ранее АР).
    Из документа извлекаются группы элементов, их объёмы работ и единицы
    измерения → ВОР_ведомость_объемов_работ.json и .xlsx в папке сессии.
    ---
    tags:
      - upload
    consumes:
      - multipart/form-data
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
      - name: file
        in: formData
        type: file
        required: true
        description: PDF-файл ВОР, максимум 500 МБ
    responses:
      200:
        description: Файл ВОР принят, фоновый разбор запущен
        schema:
          type: object
          properties:
            sessionId:
              type: string
            status:
              type: string
              example: "vor_processing"
            message:
              type: string
      400:
        description: Ошибка валидации (не PDF, не режим ИИ (AI) и т.п.)
      404:
        description: Сессия не найдена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)
    if "file" not in request.files:
        return _err(ErrorResponse(detail="Файл не передан"), 400)

    f = request.files["file"]
    if not f.filename:
        return _err(ErrorResponse(detail="Пустое имя файла"), 400)
    if not f.filename.lower().endswith(".pdf"):
        return _err(ErrorResponse(detail="Файл ВОР должен быть в формате PDF"), 400)

    f.seek(0, 2)
    size = f.tell()
    f.seek(0)
    max_size = 500 * 1024 * 1024
    if size > max_size:
        return _err(ErrorResponse(detail=f"Файл слишком большой. Максимум {max_size // (1024*1024)} МБ"), 413)

    try:
        result = _get_manager().upload_vor(session_id, f, f.filename)
        logger.info(f"Файл ВОР принят для сессии {session_id}: {f.filename}")
        return _ok(PosUploadResponse(**result))
    except ValueError as e:
        status = 404 if "не найдена" in str(e).lower() else 400
        return _err(ErrorResponse(detail=str(e)), status)
    except Exception as e:
        logger.error(f"Ошибка загрузки файла ВОР: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Внутренняя ошибка: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/upload_pd", methods=["POST"])
def upload_pd(session_id: str):
    """
    Загрузка PDF/XML-файла ПД (проектная документация) для сессии
    (режим ИИ (AI), ранее АР).
    Разбирается только текстовая часть (графические/альбомные страницы
    пропускаются): извлекаются характеристики элементов (класс бетона,
    прочность, пластичность, морозостойкость, водонепроницаемость)
    → ПД_характеристики_элементов.json и .xlsx в папке сессии.
    ---
    tags:
      - upload
    consumes:
      - multipart/form-data
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
      - name: file
        in: formData
        type: file
        required: true
        description: PDF/XML-файл проектной документации, максимум 500 МБ
    responses:
      200:
        description: Файл ПД принят, фоновый разбор запущен
        schema:
          type: object
          properties:
            sessionId:
              type: string
            status:
              type: string
              example: "pd_processing"
            message:
              type: string
      400:
        description: Ошибка валидации (не PDF/XML, не режим ИИ (AI) и т.п.)
      404:
        description: Сессия не найдена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)
    if "file" not in request.files:
        return _err(ErrorResponse(detail="Файл не передан"), 400)

    f = request.files["file"]
    if not f.filename:
        return _err(ErrorResponse(detail="Пустое имя файла"), 400)
    if not f.filename.lower().endswith((".pdf", ".xml")):
        return _err(ErrorResponse(detail="Файл ПД должен быть в формате PDF или XML"), 400)

    f.seek(0, 2)
    size = f.tell()
    f.seek(0)
    max_size = 500 * 1024 * 1024
    if size > max_size:
        return _err(ErrorResponse(detail=f"Файл слишком большой. Максимум {max_size // (1024*1024)} МБ"), 413)

    try:
        result = _get_manager().upload_pd(session_id, f, f.filename)
        logger.info(f"Файл ПД принят для сессии {session_id}: {f.filename}")
        return _ok(PosUploadResponse(**result))
    except ValueError as e:
        status = 404 if "не найдена" in str(e).lower() else 400
        return _err(ErrorResponse(detail=str(e)), status)
    except Exception as e:
        logger.error(f"Ошибка загрузки файла ПД: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Внутренняя ошибка: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/position_links", methods=["GET"])
def get_position_links(session_id: str):
    """
    Ссылки на позиции цифрового сборника для групп элементов сессии.
    ---
    tags:
      - sessions
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    responses:
      200:
        description: >
          Карта «имя элемента → список вариантов», вариант содержит
          контекст (part, geo), позиции ({id, name, group}) и reason.
          group — имя группы работ позиции по высоте здания
          («до 57», «более 75 до 105 м» …), параметр ?group= ссылки
          на карточку ЦС; пусто, если работы от высоты не зависят
          или высота здания не определена.
        schema:
          type: object
          properties:
            sessionId:
              type: string
            ready:
              type: boolean
            positionLinks:
              type: object
      404:
        description: Сессия не найдена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    s = _get_manager().get(session_id)
    if not s:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)

    from src.services.position_links import read_position_links

    session_dir = os.path.join(_get_manager().output_folder, session_id)
    raw_links = read_position_links(session_dir)

    # Файл может быть ещё не построен (фоновая задача после обработки IFC/PDF)
    ready = os.path.isfile(os.path.join(session_dir, "position_links.json"))

    return _ok(PositionLinksResponse(
        session_id=session_id,
        ready=ready,
        position_links=raw_links,
    ))


@bp.route("/api/session/<session_id>/preview_result/<path:filename>", methods=["GET"])
def preview_result(session_id: str, filename: str):
    """
    Предпросмотр финального файла результатов (xlsx/csv/json).
    ---
    tags:
      - files
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
      - name: filename
        in: path
        type: string
        required: true
        description: Имя файла
    responses:
      200:
        description: Содержимое файла
        schema:
          type: object
          properties:
            headers:
              type: array
              items:
                type: string
            rows:
              type: array
              items:
                type: array
                items:
                  type: string
            totalRows:
              type: integer
            isPreview:
              type: boolean
      400:
        description: Некорректное имя файла или формат не поддерживается
      404:
        description: Файл не найден
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    if not filename or ".." in filename or "/" in filename or "\\" in filename:
        return _err(ErrorResponse(detail="Некорректное имя файла"), 400)

    path = _get_manager().file_path(session_id, filename)
    if not path or not os.path.exists(path):
        # Fallback: ищем файл в корне директории сессии
        session_dir = os.path.join(_get_manager().output_folder, session_id)
        fallback_path = os.path.join(session_dir, filename)
        if os.path.exists(fallback_path) and os.path.isfile(fallback_path):
            path = fallback_path
    if not path or not os.path.exists(path):
        return _err(ErrorResponse(detail="Файл не найден"), 404)

    try:
        from .services.work_list_view import ensure_current
        ensure_current(path)
        MAX_PREVIEW = 100

        if path.endswith(".csv"):
            df = pd.read_csv(path)
        elif path.endswith(".xlsx"):
            if filename in ("Сформированный_ВОР_типовой.xlsx", "ВОР_заказчика_типовой.xlsx"):
                with pd.ExcelFile(path) as workbook:
                    sheet = "ВОР АР" if "ВОР АР" in workbook.sheet_names else "ВОР КР_ЖС"
                    df = pd.read_excel(workbook, sheet_name=sheet, header=1)
            elif filename == "Смета_по_сформированному_перечню.xlsx":
                from openpyxl import load_workbook
                workbook = load_workbook(path, read_only=True, data_only=True)
                try:
                    sheet = workbook.worksheets[0]
                    header = next((i for i, row in enumerate(sheet.iter_rows(max_row=40, values_only=True))
                                   if "Поправочные коэффициенты" in row), 15)
                finally:
                    workbook.close()
                df = pd.read_excel(path, sheet_name=0, header=header)
            else:
                df = pd.read_excel(path)
        elif path.endswith(".json"):
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)

            # Массив объектов (например, «все элементы» или «группы элементов»)
            if isinstance(data, list):
                if data and isinstance(data[0], dict):
                    headers = list(data[0].keys())
                else:
                    headers = ["№", "Значение"]
                rows = []
                for i, item in enumerate(data[:MAX_PREVIEW], 1):
                    if isinstance(item, dict):
                        rows.append([str(item.get(h, "-")) for h in headers])
                    else:
                        rows.append([str(i), str(item)])
                return _ok(PreviewResponse(
                    headers=headers,
                    rows=rows,
                    total_rows=len(data),
                    preview_rows=min(len(data), MAX_PREVIEW),
                    is_preview=len(data) > MAX_PREVIEW,
                ))

            # Словарь «ключ — значение»
            return _ok(PreviewResponse(
                headers=["Ключ", "Значение"],
                rows=[[str(k), str(v)] for k, v in data.items()],
                total_rows=len(data),
                is_preview=True,
            ))
        else:
            return _err(ErrorResponse(detail="Предпросмотр недоступен для этого типа файла"), 400)

        headers = df.columns.tolist()
        rows = df.fillna("-").astype(str).values.tolist()

        return _ok(PreviewResponse(
            headers=headers,
            rows=rows[:MAX_PREVIEW],
            total_rows=len(df),
            preview_rows=min(len(rows), MAX_PREVIEW),
            is_preview=len(rows) > MAX_PREVIEW,
        ))

    except Exception as e:
        return _err(ErrorResponse(detail=f"Ошибка чтения файла: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/blueprint_image", methods=["GET"])
def get_blueprint_image(session_id: str):
    """
    Получить изображение чертежа с отмеченными элементами (для PDF-сессий).
    ---
    tags:
      - files
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    produces:
      - image/png
    responses:
      200:
        description: PNG-изображение чертежа
      404:
        description: Сессия или изображение не найдены
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    s = _get_manager().get(session_id)
    if not s:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)

    image_path = None

    # Ищем в original/ директории
    session_dir = os.path.join(_get_manager().output_folder, session_id)
    original_dir = os.path.join(session_dir, 'original')

    search_dirs = []
    if os.path.exists(original_dir):
        search_dirs.append(original_dir)
    search_dirs.append(session_dir)

    for search_dir in search_dirs:
        for fname in os.listdir(search_dir):
            if fname.startswith("blueprint_painted") and fname.endswith(".png"):
                image_path = os.path.join(search_dir, fname)
                break
        if image_path:
            break

    if not image_path or not os.path.exists(image_path):
        logger.warning(f"Изображение чертежа не найдено для сессии {session_id}. image_path={image_path}")
        return _err(ErrorResponse(detail="Изображение чертежа не найдено"), 404)

    return send_file(os.path.abspath(image_path), mimetype="image/png")


@bp.route("/api/session/<session_id>/materials_md", methods=["GET"])
def get_materials_md(session_id: str):
    """
    Получить условные обозначения материалов (markdown) для PDF-сессии.
    ---
    tags:
      - files
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    responses:
      200:
        description: Markdown-таблица условных обозначений
        schema:
          type: object
          properties:
            markdown:
              type: string
      404:
        description: Сессия или файл не найдены
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    s = _get_manager().get(session_id)
    if not s:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)

    md_path = _get_manager().file_path(session_id, "materials_colors.md")

    # Fallback: ищем в директории сессии
    if not md_path or not os.path.exists(md_path):
        session_dir = os.path.join(_get_manager().output_folder, session_id)
        original_dir = os.path.join(session_dir, 'original')

        for search_dir in [original_dir, session_dir]:
            if os.path.exists(search_dir):
                fallback_path = os.path.join(search_dir, "materials_colors.md")
                if os.path.exists(fallback_path):
                    md_path = fallback_path
                    break

    if not md_path or not os.path.exists(md_path):
        return _err(ErrorResponse(detail="Условные обозначения не найдены"), 404)

    try:
        with open(md_path, "r", encoding="utf-8") as f:
            content = f.read()
        return jsonify({"markdown": content})
    except Exception as e:
        return _err(ErrorResponse(detail=f"Ошибка чтения файла: {str(e)}"), 500)


def _result_download(path):
    from .services.estimate_export import FILENAME
    from .services.vor_generation.workbook import vor_download
    if Path(path).name == FILENAME:
        from .services.estimate_formulas import estimate_download
        return estimate_download(path)
    return vor_download(path)


@bp.route("/api/session/<session_id>/download/<path:filename>", methods=["GET"])
def download_file(session_id: str, filename: str):
    """
    Скачать конкретный файл результата.
    ---
    tags:
      - files
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
      - name: filename
        in: path
        type: string
        required: true
    produces:
      - application/octet-stream
    responses:
      200:
        description: Файл для скачивания
      400:
        description: Некорректное имя файла
      404:
        description: Файл не найден
    """
    if not filename or ".." in filename:
        return _err(ErrorResponse(detail="Некорректное имя файла"), 400)

    path = _get_manager().file_path(session_id, filename)
    if not path or not os.path.exists(path):
        # Fallback: ищем файл в корне директории сессии
        session_dir = os.path.join(_get_manager().output_folder, session_id)
        fallback_path = os.path.join(session_dir, filename)
        if os.path.exists(fallback_path) and os.path.isfile(fallback_path):
            path = fallback_path
    if not path or not os.path.exists(path):
        return _err(ErrorResponse(detail="Файл не найден"), 404)

    from .services.work_list_view import ensure_current
    ensure_current(path)
    directory, name = os.path.split(path)
    return send_file(_result_download(path), as_attachment=True, download_name=name, mimetype="application/octet-stream")


@bp.route("/api/session/<session_id>/download_sources", methods=["GET"])
def download_sources(session_id):
    manager = _get_manager()
    session = manager.get(session_id)
    if not session:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    items = source_files(session)
    root = Path(manager.output_folder).resolve()
    folder = root / session_id
    if not items or folder.resolve().parent != root or folder.is_symlink():
        return _err(ErrorResponse(detail="Исходные файлы не найдены"), 404)
    label = request.args.get("source")
    if label is not None:
        if label not in items:
            return _err(ErrorResponse(detail="Исходный файл не найден"), 404)
        items = {label: items[label]}
    with ExitStack() as stack:
        try:
            opened = open_sources(stack, folder, items)
        except OSError:
            return _err(ErrorResponse(detail="Часть исходных файлов недоступна на сервере"), 404)
        if label is not None:
            response = send_file(next(iter(opened.values())), as_attachment=True,
                                 download_name=items[label][0], mimetype="application/octet-stream")
            response.headers["Cache-Control"] = "private, no-store"
            stack.pop_all()  # send_file closes the stream with the response.
            return response
        response = Response(stream_zip(opened), mimetype="application/zip")
        response.headers.set("Content-Disposition", "attachment", filename=f"sources_{session_id[:8]}.zip")
        response.headers["Cache-Control"] = "private, no-store"
        response.call_on_close(stack.pop_all().close)
        return response


@bp.route("/api/session/<session_id>/download_all", methods=["GET"])
def download_all(session_id: str):
    """
    Скачать все файлы результатов сессии одним ZIP-архивом.
    ---
    tags:
      - files
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
    produces:
      - application/zip
    responses:
      200:
        description: ZIP-архив со всеми файлами сессии
      404:
        description: Сессия не найдена или нет файлов
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    s = _get_manager().get(session_id)
    if not s:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)

    # Получаем файлы текущего запуска
    files = []
    current_run_id = s.get("current_run_id")
    if current_run_id:
        runs = s.get("runs", [])
        for run in runs:
            if run.get("run_id") == current_run_id:
                files = run.get("files", [])
                break

    if not files:
        files = s.get("files", [])

    if not files:
        return _err(ErrorResponse(detail="Нет файлов для скачивания"), 404)

    import tempfile
    buf = tempfile.TemporaryFile()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            fp = f.get("path")
            fname = f.get("filename", "file")
            if fp and os.path.exists(fp):
                try:
                    from .services.work_list_view import ensure_current
                    ensure_current(fp)
                    source = _result_download(fp)
                    if source is fp:
                        zf.write(fp, arcname=fname)
                    else:
                        zf.writestr(fname, source.getvalue())
                except Exception as e:
                    logger.warning(f"Ошибка добавления файла в архив {fname}: {e}")

    if buf.tell() == 0:
        buf.close()
        return _err(ErrorResponse(detail="Не удалось создать архив"), 500)

    buf.seek(0)
    response = send_file(
        buf,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"session_{session_id[:8]}.zip",
    )
    response.call_on_close(buf.close)
    return response


def _run_period(data):
    if 'tsnPeriodIndex' not in data:
        return None
    period = str(data.get('tsnPeriodIndex') or '').strip()
    addition = str(data.get('tsnAddition') or '').strip()
    if period and (not period.isascii() or not period.isdigit() or not 1 <= int(period) <= 999999):
        raise ValueError('Некорректный индекс периода ТСН')
    if addition and (not addition.isascii() or not addition.isdigit() or not 1 <= int(addition) <= 999):
        raise ValueError('Некорректное дополнение ТСН')
    return dict(tsn_period_index=int(period) if period else None,
                tsn_addition=int(addition) if addition else None)


def _estimate_conditions(data, session_id):
    from src.services.tsn_coeffs import LOCATION_ZONES
    raw = data.get('projectConditions')
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError('Условия проекта должны быть объектом')
    parameters = {key: raw.get(key, '') for key in ('location_zone', 'work_conditions', 'budget_funding', 'conditions_notice')}
    if parameters['location_zone'] not in ('', *LOCATION_ZONES):
        raise ValueError('Выберите корректное расположение объекта')
    if any(parameters[key] not in ('', 'yes', 'no') for key in ('work_conditions', 'budget_funding', 'conditions_notice')):
        raise ValueError('Выберите корректные условия проекта')
    if parameters['work_conditions'] == 'yes' and parameters['conditions_notice'] == 'yes':
        raise ValueError('Усложнённые условия подтверждены, но указано уведомление об их отсутствии')
    from src.services.typical_vor_documents import detect
    from pathlib import Path
    session = _get_manager().get(session_id) or {}
    folder = Path(_get_manager().output_folder) / session_id
    documents = {kind: session.get(f'{kind}_file_path') for kind in ('pos', 'pz', 'pd')
                 if session.get(f'{kind}_file_path') and Path(session[f'{kind}_file_path']).is_file()}
    evidence = detect(folder / 'model.ifc', documents, folder).get('project_evidence', {})
    confirmed = data.get('projectConditionsConfirmed', [])
    if not isinstance(confirmed, list) or any(not isinstance(key, str) or key not in parameters for key in confirmed):
        raise ValueError('Некорректное подтверждение условий проекта')
    parameters['sources'] = {key: evidence[key] for key in ('work_conditions', 'budget_funding', 'conditions_notice')
                             if key not in confirmed and parameters[key] and key in evidence and evidence[key].get('value') == parameters[key]}
    if 'construction_kind' in evidence:
        parameters['sources']['construction_kind'] = evidence['construction_kind']
    return parameters


@bp.route("/api/session/<session_id>/resume", methods=["POST"])
def resume_ifc_run(session_id):
    try:
        _get_manager().resume_run(session_id)
    except (SessionBusy, ValueError) as exc:
        return _err(ErrorResponse(detail=str(exc)), 409)
    return jsonify(status='processing'), 202


@bp.route("/api/session/<session_id>/select_rows", methods=["POST"])
def select_rows(session_id: str):
    """
    Выбор строк и запуск обработки.
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии (должна быть в статусе selecting_rows)
      - name: body
        in: body
        required: true
        schema:
          type: object
          required:
            - rowIndices
          properties:
            rowIndices:
              type: array
              items:
                type: integer
              description: Индексы выбранных строк (0-based)
            allRows:
              type: boolean
              description: Выбрать все строки
              default: false
            rowTypes:
              type: object
              description: "Часть здания для каждой строки: {row_index: 'Надземная'|'Подземная'|'Цоколь'}"
            rowMaterials:
              type: object
              description: "Материал для каждой строки: {row_index: 'Бетон'|'Цемент'|'Кирпич'|'Дерево'|...}"
            rowMaterialCodes:
              type: object
              description: "Уточнение неполных МССК-кодов материала: {row_index: 'СТ 00 15 01'|'СТ 00 15 02'}"
            buildingHeight:
              type: number
              description: Высота здания в метрах (1-10000)
            floorHeight:
              type: number
              description: Высота этажа в метрах (1-10000, режим ИИ (AI))
            groupedData:
              type: object
            processingType:
              type: string
              enum: ["CS", "AI", "ARCH"]
              default: "CS"
              description: Режим обработки (легаси-коды KR/AR также принимаются)
    responses:
      200:
        description: Обработка запущена
      400:
        description: Ошибка валидации
      404:
        description: Сессия не найдена
      500:
        description: Ошибка сервера
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    data = request.get_json()
    if not data:
        return _err(ErrorResponse(detail="Тело запроса должно быть JSON"), 400)

    row_indices = data.get("rowIndices", data.get("row_indices", []))
    all_rows = data.get("allRows", data.get("all_rows", False))
    row_types = data.get("rowTypes", data.get("row_types", {}))
    row_materials = data.get("rowMaterials", data.get("row_materials", {}))
    row_material_codes = data.get("rowMaterialCodes", data.get("row_material_codes", {})) or {}
    building_height = data.get("buildingHeight", data.get("building_height"))
    floor_height = data.get("floorHeight", data.get("floor_height"))
    grouped_data = data.get("groupedData", data.get("grouped_data", {}))
    processing_type = to_pipeline_type(data.get("processingType"))
    global_constants = data.get("globalConstants", data.get("global_constants", {})) or {}

    # Валидация констант проекта (ИИ): словарь {имя константы: значение}
    if not isinstance(global_constants, dict):
        return _err(ErrorResponse(detail="globalConstants должен быть объектом {имя: значение}"), 400)
    global_constants = {
        str(k): str(v).strip()
        for k, v in global_constants.items()
        if v is not None and str(v).strip()
    }

    if not all_rows and (not row_indices or len(row_indices) == 0):
        return _err(ErrorResponse(detail="Выберите хотя бы одну строку"), 400)

    if building_height is not None:
        try:
            building_height = float(building_height)
            if building_height <= 0:
                return _err(ErrorResponse(detail="Высота должна быть положительным числом"), 400)
            if building_height > 10000:
                return _err(ErrorResponse(detail="Слишком большая высота здания"), 400)
        except (ValueError, TypeError):
            return _err(ErrorResponse(detail="Некорректное значение высоты"), 400)

    # Высота этажа (режим ИИ) — необязательный параметр
    if floor_height is not None:
        try:
            floor_height = float(floor_height)
            if floor_height <= 0:
                return _err(ErrorResponse(detail="Высота этажа должна быть положительным числом"), 400)
            if floor_height > 10000:
                return _err(ErrorResponse(detail="Слишком большая высота этажа"), 400)
        except (ValueError, TypeError):
            return _err(ErrorResponse(detail="Некорректное значение высоты этажа"), 400)

    # Валидация материалов
    if row_materials:
        validated_materials = {}
        for key, value in row_materials.items():
            try:
                int_key = int(key)
                if not isinstance(value, str):
                    return _err(ErrorResponse(detail=f"Некорректное значение материала для строки {key}"), 400)
                validated_materials[str(int_key)] = value.strip()
            except (ValueError, TypeError):
                return _err(ErrorResponse(detail=f"Некорректный индекс строки в материалах: {key}"), 400)
        row_materials = validated_materials

    # Валидация частей здания
    if row_types:
        validated_types = {}
        valid_parts = {"Надземная", "Подземная", "Цоколь"}
        for key, value in row_types.items():
            try:
                int_key = int(key)
                if value not in valid_parts:
                    return _err(ErrorResponse(detail=f"Некорректная часть здания для строки {key}: {value}"), 400)
                validated_types[str(int_key)] = value
            except (ValueError, TypeError):
                return _err(ErrorResponse(detail=f"Некорректный индекс строки в частях здания: {key}"), 400)
        row_types = validated_types

    # Валидация уточнений неполных МССК-кодов материала (ИИ и ЦС):
    # {индекс строки: код материала} — «СТ 00 15» → «СТ 00 15 01/02».
    if row_material_codes:
        if not isinstance(row_material_codes, dict):
            return _err(ErrorResponse(detail="rowMaterialCodes должен быть объектом {индекс: код МССК}"), 400)
        validated_codes = {}
        for key, value in row_material_codes.items():
            try:
                int_key = int(key)
            except (ValueError, TypeError):
                return _err(ErrorResponse(detail=f"Некорректный индекс строки в rowMaterialCodes: {key}"), 400)
            if value is None or not str(value).strip():
                continue
            validated_codes[str(int_key)] = str(value).strip()
        row_material_codes = validated_codes

    logger.info(f"select_rows: session={session_id}, строк={len(row_indices)}, тип={processing_type}")

    try:
        period = _run_period(data)
        project_conditions = _estimate_conditions(data, session_id)
        result = _get_manager().select_rows(
            session_id,
            row_indices,
            all_rows,
            row_types,
            row_materials,
            building_height,
            grouped_data,
            processing_type,
            global_constants,
            floor_height,
            row_material_codes,
            project_conditions, period=period
        )
        # В ответе клиенту отдаём публичный код режима (CS/AI)
        if "processing_type" in result:
            result["processing_type"] = to_public_type(result["processing_type"])
        return _ok(SelectRowsResponse(**result))
    except SessionBusy as e:
        return _err(ErrorResponse(detail=str(e)), 409)
    except OSError:
        logger.exception('Не удалось сохранить запуск сессии %s', session_id)
        return _err(ErrorResponse(detail='Не удалось сохранить запуск'), 503)
    except KeyError:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    except ValueError as e:
        return _err(ErrorResponse(detail=str(e)), 400)
    except Exception as e:
        logger.error(f"Ошибка выбора строк: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Ошибка сервера: {str(e)}"), 500)


# ========== ЭНДПОИНТЫ ДЛЯ ПОВТОРНЫХ ЗАПУСКОВ ==========

@bp.route("/api/session/<session_id>/new_run", methods=["POST"])
def new_run(session_id: str):
    """
    Создать новый запуск обработки с другими выбранными строками.
    Исходный IFC/PDF файл не обрабатывается заново.
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
      - name: body
        in: body
        required: true
        schema:
          type: object
          required:
            - rowIndices
          properties:
            rowIndices:
              type: array
              items:
                type: integer
            rowTypes:
              type: object
            rowMaterials:
              type: object
            rowMaterialCodes:
              type: object
              description: "Уточнение неполных МССК-кодов материала: {row_index: 'СТ 00 15 01'|'СТ 00 15 02'}"
            buildingHeight:
              type: number
            floorHeight:
              type: number
              description: Высота этажа в метрах (1-10000, режим ИИ (AI))
            groupedData:
              type: object
            processingType:
              type: string
              enum: ["CS", "AI", "ARCH"]
              default: "CS"
              description: Режим обработки (легаси-коды KR/AR также принимаются)
    responses:
      200:
        description: Новый запуск создан
      400:
        description: Ошибка валидации
      404:
        description: Сессия не найдена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    data = request.get_json()
    if not data:
        return _err(ErrorResponse(detail="Тело запроса должно быть JSON"), 400)

    row_indices = data.get("rowIndices", data.get("row_indices", []))
    row_types = data.get("rowTypes", data.get("row_types", {}))
    row_materials = data.get("rowMaterials", data.get("row_materials", {}))
    row_material_codes = data.get("rowMaterialCodes", data.get("row_material_codes", {})) or {}
    building_height = data.get("buildingHeight", data.get("building_height"))
    floor_height = data.get("floorHeight", data.get("floor_height"))
    grouped_data = data.get("groupedData", data.get("grouped_data", {}))
    processing_type = to_pipeline_type(data.get("processingType"))
    global_constants = data.get("globalConstants", data.get("global_constants", {})) or {}

    if not isinstance(global_constants, dict):
        return _err(ErrorResponse(detail="globalConstants должен быть объектом {имя: значение}"), 400)
    global_constants = {
        str(k): str(v).strip()
        for k, v in global_constants.items()
        if v is not None and str(v).strip()
    }

    if not row_indices or len(row_indices) == 0:
        return _err(ErrorResponse(detail="Выберите хотя бы одну строку"), 400)

    if building_height is not None:
        try:
            building_height = float(building_height)
            if building_height <= 0:
                return _err(ErrorResponse(detail="Высота должна быть положительным числом"), 400)
            if building_height > 10000:
                return _err(ErrorResponse(detail="Слишком большая высота здания"), 400)
        except (ValueError, TypeError):
            return _err(ErrorResponse(detail="Некорректное значение высоты"), 400)

    # Высота этажа (режим ИИ) — необязательный параметр
    if floor_height is not None:
        try:
            floor_height = float(floor_height)
            if floor_height <= 0:
                return _err(ErrorResponse(detail="Высота этажа должна быть положительным числом"), 400)
            if floor_height > 10000:
                return _err(ErrorResponse(detail="Слишком большая высота этажа"), 400)
        except (ValueError, TypeError):
            return _err(ErrorResponse(detail="Некорректное значение высоты этажа"), 400)

    # Валидация уточнений неполных МССК-кодов материала (ИИ и ЦС):
    # {индекс строки: код материала} — «СТ 00 15» → «СТ 00 15 01/02».
    if row_material_codes:
        if not isinstance(row_material_codes, dict):
            return _err(ErrorResponse(detail="rowMaterialCodes должен быть объектом {индекс: код МССК}"), 400)
        validated_codes = {}
        for key, value in row_material_codes.items():
            try:
                int_key = int(key)
            except (ValueError, TypeError):
                return _err(ErrorResponse(detail=f"Некорректный индекс строки в rowMaterialCodes: {key}"), 400)
            if value is None or not str(value).strip():
                continue
            validated_codes[str(int_key)] = str(value).strip()
        row_material_codes = validated_codes

    logger.info(f"new_run: session={session_id}, строк={len(row_indices)}, тип={processing_type}")

    try:
        period = _run_period(data)
        project_conditions = _estimate_conditions(data, session_id)
        result = _get_manager().new_run(
            session_id,
            row_indices,
            row_types or {},
            row_materials or {},
            building_height,
            grouped_data or {},
            processing_type,
            global_constants,
            floor_height,
            row_material_codes,
            project_conditions, period=period
        )
        # В ответе клиенту отдаём публичный код режима (CS/AI)
        if "processing_type" in result:
            result["processing_type"] = to_public_type(result["processing_type"])
        return _ok(NewRunResponse(**result))
    except SessionBusy as e:
        return _err(ErrorResponse(detail=str(e)), 409)
    except OSError:
        logger.exception('Не удалось сохранить запуск сессии %s', session_id)
        return _err(ErrorResponse(detail='Не удалось сохранить запуск'), 503)
    except KeyError:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    except ValueError as e:
        return _err(ErrorResponse(detail=str(e)), 400)
    except Exception as e:
        logger.error(f"Ошибка создания нового запуска: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Ошибка сервера: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/runs", methods=["GET"])
def list_runs(session_id: str):
    """
    Получить список всех запусков сессии.
    ---
    tags:
      - sessions
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
    responses:
      200:
        description: Список запусков
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    runs = _get_manager().list_runs(session_id)
    current_run_id = None

    s = _get_manager().get(session_id)
    if s:
        current_run_id = s.get("current_run_id")

    logger.debug("Runs для сессии %s: всего=%d, current_run_id=%s", session_id, len(runs), current_run_id)

    # processing_type запусков — в публичных кодах CS/AI
    return _ok(RunsListResponse(
        runs=public_runs(runs),
        current_run_id=current_run_id,
        total=len(runs)
    ))


@bp.route("/api/session/<session_id>/switch_run/<run_id>", methods=["POST"])
def switch_run(session_id: str, run_id: str):
    """
    Переключиться на другой запуск.
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
      - name: run_id
        in: path
        type: string
        required: true
    responses:
      200:
        description: Переключение выполнено
      404:
        description: Сессия или запуск не найдены
    """
    if not session_id or not run_id:
        return _err(ErrorResponse(detail="ID сессии и запуска обязательны"), 400)

    try:
        result = _get_manager().switch_run(session_id, run_id)
        # В ответе клиенту отдаём публичный код режима (CS/AI)
        if "processing_type" in result:
            result["processing_type"] = to_public_type(result["processing_type"])
        return _ok(RunSwitchResponse(**result))
    except OSError:
        logger.exception('Не удалось сохранить изменения сессии %s', session_id)
        return _err(ErrorResponse(detail='Не удалось сохранить историю'), 503)
    except KeyError:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    except ValueError as e:
        return _err(ErrorResponse(detail=str(e)), 404)
    except Exception as e:
        logger.error(f"Ошибка переключения запуска: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Ошибка сервера: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/filter_height", methods=["POST"])
def filter_by_height(session_id: str):
    """
    Фильтрация элементов по высоте здания.
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
      - name: body
        in: body
        required: true
        schema:
          type: object
          properties:
            buildingHeight:
              type: number
    responses:
      200:
        description: Фильтрация выполнена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    data = request.get_json()
    if not data:
        return _err(ErrorResponse(detail="Тело запроса должно быть JSON"), 400)

    building_height = data.get("buildingHeight", data.get("building_height"))
    if building_height is None:
        return _err(ErrorResponse(detail="Укажите высоту здания"), 400)

    try:
        height = float(building_height)
        if height <= 0:
            return _err(ErrorResponse(detail="Высота должна быть положительным числом"), 400)
        if height > 10000:
            return _err(ErrorResponse(detail="Слишком большая высота здания"), 400)
    except (ValueError, TypeError):
        return _err(ErrorResponse(detail="Некорректное значение высоты"), 400)

    try:
        result = _get_manager().filter_by_height(session_id, height)
        return _ok(FilterHeightResponse(**result))
    except KeyError:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    except ValueError as e:
        return _err(ErrorResponse(detail=str(e)), 400)
    except Exception as e:
        logger.error(f"Ошибка фильтрации по высоте: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Ошибка сервера: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/3d_model", methods=["POST"])
def create_3d_model(session_id: str):
    """
    Создание 3D модели (GLB) по запросу пользователя.
    Для IFC-сессий возвращает готовую модель или запускает её подготовку.
    ---
    tags:
      - files
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    responses:
      200:
        description: Статус создания 3D модели
        schema:
          type: object
          properties:
            status:
              type: string
              enum: [creating, ready]
            filename:
              type: string
            downloadUrl:
              type: string
      400:
        description: 3D модель недоступна для этой сессии
      404:
        description: Сессия не найдена
      500:
        description: Внутренняя ошибка
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    try:
        result = _get_manager().ensure_3d_model(session_id)
        return jsonify(result), 200
    except KeyError:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    except ValueError as e:
        return _err(ErrorResponse(detail=str(e)), 400)
    except Exception as e:
        logger.error(f"Ошибка создания 3D модели: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Ошибка сервера: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/3d_model/groups", methods=["GET"])
def get_3d_groups(session_id: str):
    """Точный состав групп выбранного запуска для 3D-просмотра."""
    from src.services.model_inspector import model_groups, model_relations

    manager = _get_manager()
    session = manager.get(session_id)
    if not session:
        return jsonify({"detail": "Сессия не найдена"}), 404
    base = os.path.realpath(manager.output_folder)
    folder = os.path.realpath(os.path.join(base, session_id))
    if os.path.dirname(folder) != base:
        return jsonify({"detail": "Сессия не найдена"}), 404
    run_id = request.args.get("run_id") or session.get("current_run_id")
    run = next((run for run in session.get("runs", []) if run.get("run_id") == run_id), None)
    if run_id and not run:
        return jsonify({"detail": "Запуск не найден"}), 404
    try:
        if not run_id:
            return jsonify({"status": "not_ready", "groups": [],
                            "detail": "Группы появятся после запуска обработки",
                            "links": model_relations(os.path.join(folder, "typical_vor"),
                                                     session.get("processing_type", "KR"))})
        number = int(run["run_number"])
        run_folder = os.path.join(folder, f"run_{number:03d}")
        mode = run.get("processing_type", "KR")
        try:
            result = model_groups(run_folder, mode)
        except ValueError as error:
            result = {"status":"error", "groups":[], "detail":str(error)}
        result.update(runId=run_id, runNumber=number, links=model_relations(run_folder, mode))
        return jsonify(result)
    except ValueError as error:
        logger.warning("Не определён состав групп: %s", error)
        return jsonify({"detail": "Не удалось подтвердить точный состав групп этого запуска"}), 409
    except Exception:
        logger.exception("Ошибка чтения групп модели")
        return jsonify({"detail": "Не удалось прочитать группы модели"}), 500


@bp.route("/api/session/<session_id>/3d_model/document_row", methods=["GET"])
def get_3d_document_row(session_id: str):
    """Show a verified linked row from the same run, including rows beyond preview limits."""
    from src.services.model_documents import document_excerpt
    response = current_app.make_response(get_3d_groups(session_id))
    if response.status_code != 200:
        return response
    data = response.get_json()
    group_id = request.args.get("group_id")
    entries = (data.get("links") or {}).get("groups" if group_id else "items", [])
    item = next((item for item in entries
                 if item.get("id") == (group_id or request.args.get("relation_id"))), None)
    if not item:
        return jsonify({"detail":"Связь с документом не найдена"}), 404
    folder = os.path.join(_get_manager().output_folder, session_id,
                          f"run_{int(data['runNumber']):03d}" if data.get('runNumber') is not None else 'typical_vor')
    try:
        return jsonify(document_excerpt(folder, item))
    except (ValueError, KeyError, OSError):
        return jsonify({"detail":"Не удалось открыть связанную строку документа"}), 404


@bp.route("/api/session/<session_id>/3d_model/quantities", methods=["GET"])
def get_3d_quantities(session_id: str):
    from src.services.model_inspector import model_quantities

    manager = _get_manager()
    if not manager.get(session_id):
        return jsonify({"detail": "Сессия не найдена"}), 404
    base = os.path.realpath(manager.output_folder)
    folder = os.path.realpath(os.path.join(base, session_id))
    if os.path.dirname(folder) != base:
        return jsonify({"detail": "Сессия не найдена"}), 404
    try:
        return jsonify({"elements": model_quantities(folder, manager._get_ifc_path(session_id))})
    except Exception:
        logger.exception("Ошибка чтения объёмов модели")
        return jsonify({"detail": "Не удалось прочитать объёмы модели"}), 500


@bp.route("/api/session/<session_id>/3d_model/elements/<guid>", methods=["GET"])
def get_3d_element(session_id: str, guid: str):
    """Параметры выбранного элемента исходной IFC-модели."""
    import re
    from src.services.model_inspector import element_details

    manager = _get_manager()
    if not manager.get(session_id):
        return jsonify({"detail": "Сессия не найдена"}), 404
    if not re.fullmatch(r"[A-Za-z0-9_$]{22}", guid):
        return jsonify({"detail": "Некорректный идентификатор элемента"}), 400
    base = os.path.realpath(manager.output_folder)
    folder = os.path.realpath(os.path.join(base, session_id))
    if os.path.dirname(folder) != base:
        return jsonify({"detail": "Сессия не найдена"}), 404
    try:
        details = element_details(folder, guid, manager._get_ifc_path(session_id))
        if details is None:
            return jsonify({"detail": "Параметры этого элемента не найдены в исходной модели"}), 404
        return jsonify(details)
    except Exception:
        logger.exception("Ошибка чтения параметров элемента %s", guid)
        return jsonify({"detail": "Не удалось прочитать параметры элемента"}), 500


@bp.route("/api/session/<session_id>/3d_model/status", methods=["GET"])
def get_3d_model_status(session_id: str):
    """
    Статус создания 3D модели (GLB).
    ---
    tags:
      - files
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
    responses:
      200:
        description: Статус генерации 3D модели
        schema:
          type: object
          properties:
            status:
              type: string
              enum: [none, creating, ready, error]
            filename:
              type: string
            error:
              type: string
      404:
        description: Сессия не найдена
    """
    if not session_id:
        return _err(ErrorResponse(detail="ID сессии не указан"), 400)

    try:
        result = _get_manager().get_3d_model_status(session_id)
        return jsonify(result), 200
    except KeyError:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    except Exception as e:
        logger.error(f"Ошибка получения статуса 3D модели: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Ошибка сервера: {str(e)}"), 500)


# ========== ЭНДПОИНТЫ ДЛЯ СБОРКИ ФИНАЛЬНОГО JSON (по номеру запуска) ==========

@bp.route("/api/session/<session_id>/run/<int:run_number>/build_final_json", methods=["POST"])
def build_final_json_by_number(session_id: str, run_number: int):
    """
    Запуск сборки финального JSON (режимы ИИ/ЦС) по номеру запуска.
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
        description: ID сессии
      - name: run_number
        in: path
        type: integer
        required: true
        description: Номер запуска (1, 2, 3, ...)
      - name: body
        in: body
        required: true
        schema:
          type: object
          properties:
            processingType:
              type: string
              enum: ["CS", "AI", "ARCH"]
              default: "CS"
              description: Режим обработки (легаси-коды KR/AR также принимаются)
    responses:
      200:
        description: Сборка запущена
      400:
        description: Ошибка валидации
      404:
        description: Сессия или запуск не найдены
      409:
        description: Запуск ещё не завершён
      500:
        description: Внутренняя ошибка
    """
    if not session_id or not run_number:
        return _err(ErrorResponse(detail="ID сессии и номер запуска обязательны"), 400)

    data = request.get_json() or {}
    processing_type = to_pipeline_type(data.get("processingType"))

    logger.info(
        f"build_final_json: session={session_id}, run_number={run_number}, "
        f"режим: {mode_name(processing_type)} ({to_public_type(processing_type)})"
    )

    try:
        result = _get_manager().build_final_json_by_number(session_id, run_number, processing_type)
        # В ответе клиенту отдаём публичный код режима (CS/AI)
        if "processing_type" in result:
            result["processing_type"] = to_public_type(result["processing_type"])
        return _ok(FinalJsonBuildResponse(**result))
    except KeyError:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    except ValueError as e:
        return _err(ErrorResponse(detail=str(e)), 404)
    except RuntimeError as e:
        return _err(ErrorResponse(detail=str(e)), 409)
    except Exception as e:
        logger.error(f"Ошибка запуска сборки финального JSON: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Ошибка сервера: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/run/<int:run_number>/final_json/status", methods=["GET"])
def get_final_json_status_by_number(session_id: str, run_number: int):
    """
    Получение статуса сборки финального JSON по номеру запуска.
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
      - name: run_number
        in: path
        type: integer
        required: true
        description: Номер запуска (1, 2, 3, ...)
    responses:
      200:
        description: Статус сборки
      404:
        description: Сессия или запуск не найдены
    """
    if not session_id or not run_number:
        return _err(ErrorResponse(detail="ID сессии и номер запуска обязательны"), 400)

    try:
        result = _get_manager().get_final_json_status_by_number(session_id, run_number)
        # В ответе клиенту отдаём публичный код режима (CS/AI)
        if "processing_type" in result:
            result["processing_type"] = to_public_type(result["processing_type"])
        return _ok(FinalJsonStatusResponse(**result))
    except KeyError:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    except ValueError as e:
        return _err(ErrorResponse(detail=str(e)), 404)
    except Exception as e:
        logger.error(f"Ошибка получения статуса финального JSON: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Ошибка сервера: {str(e)}"), 500)


@bp.route("/api/session/<session_id>/run/<int:run_number>/final_json/result", methods=["GET"])
def get_final_json_result_by_number(session_id: str, run_number: int):
    """
    Получение результата сборки финального JSON по номеру запуска.
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
      - name: run_number
        in: path
        type: integer
        required: true
        description: Номер запуска (1, 2, 3, ...)
    responses:
      200:
        description: Результат сборки
      202:
        description: Сборка ещё выполняется
      404:
        description: Сессия, запуск или результат не найдены
      409:
        description: Сборка завершилась с ошибкой
    """
    if not session_id or not run_number:
        return _err(ErrorResponse(detail="ID сессии и номер запуска обязательны"), 400)

    try:
        manager = _get_manager()

        # Получаем статус
        status_result = manager.get_final_json_status_by_number(session_id, run_number)

        if status_result['status'] == 'error':
            return _err(
                ErrorResponse(detail=status_result.get('error') or "Ошибка сборки финального JSON"),
                409
            )

        # Получаем результат напрямую
        result = manager.get_final_json_result_by_number(session_id, run_number)

        if result is None:
            # Если статус completed, но результат не найден
            if status_result['status'] == 'completed':
                return _err(ErrorResponse(detail="Результат не найден"), 404)
            # Если сборка ещё выполняется
            response = _ok(
                FinalJsonResultResponse(
                    session_id=session_id,
                    run_id=str(run_number),
                    status=status_result['status'] or 'building',
                    processing_type=to_public_type(status_result.get('processing_type')),
                    result=None
                ),
                status=202
            )
            response.headers["Retry-After"] = "2"
            return response

        return _ok(FinalJsonResultResponse(
            session_id=session_id,
            run_id=str(run_number),
            status="completed",
            # discipline финального JSON («КР»/«АР») и код запуска приводим
            # к публичным кодам режимов CS/AI/ARCH. У режима «Архитектура»
            # discipline = «АР» (структура как у ИИ), поэтому ARCH берём из запуска.
            processing_type=(
                to_public_type(status_result.get('processing_type'))
                if str(status_result.get('processing_type') or '').upper() == 'ARCH'
                else to_public_type(
                    result.get('discipline') or status_result.get('processing_type')
                )
            ),
            result=result
        ))

    except KeyError:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    except ValueError as e:
        return _err(ErrorResponse(detail=str(e)), 404)
    except Exception as e:
        logger.error(f"Ошибка получения результата финального JSON: {e}", exc_info=True)
        return _err(ErrorResponse(detail=f"Ошибка сервера: {str(e)}"), 500)


# ==== PD_FULL: полное извлечение из ПОС/ПЗ (всё, что влияет на подбор работ и объёмы) ====
import threading as _pd_threading
from flask import jsonify as _pd_jsonify
_PD_RUNNING = set()
_PD_PROGRESS = {}   # ход полного разбора ПОС/ПЗ для интерфейса


@bp.route("/api/session/<session_id>/docs_progress", methods=["GET"])
def docs_progress(session_id: str):
    """Какие документы сейчас читает ИИ в фоне (ВОР, ПД, ПОС, ПЗ) — для интерфейса."""
    s = _get_manager().get(session_id)
    if not s:
        return _err(ErrorResponse(detail="Сессия не найдена"), 404)
    labels = {"vor": "ВОР", "pd": "ПД", "pos": "ПОС", "pz": "ПЗ"}
    running = []
    for k, label in labels.items():
        st = str(s.get(f"{k}_status") or "")
        if st.endswith("processing"):
            running.append({"doc": label, "label": label, "message": s.get(f"{k}_progress_message") or f"{label}: чтение…"})
    if session_id in _PD_RUNNING:
        p = _PD_PROGRESS.get(session_id) or {}
        running.append({"doc": "ПОС/ПЗ", "label": "ПОС/ПЗ", "message": f"ПОС/ПЗ: группа параметров {p.get('done', 0) + 1} из {p['total']}" if p.get("total") else "ПОС/ПЗ: чтение…"})
    docs = []
    for k, label in labels.items():
        st = str(s.get(f"{k}_status") or "")
        state = "running" if st.endswith("processing") else "done" if st.endswith("completed") else "error" if st.endswith("error") else ""
        if state:
            msg = str(s.get(f"{k}_progress_message") or "")
            docs.append({"doc": label, "state": state, "message": msg.replace(label + ":", "").strip()})
    return _pd_jsonify({"running": running, "docs": docs})


def _vor_comparison_run_dir(base, session_id):
    """Use the session's selected run, including when restoring older runs."""
    from src.services import vor_comparison
    import re
    session = _get_manager().get(session_id) or {}
    selected = session.get("current_run_id")
    if selected:
        run = next((run for run in session.get("runs", []) if run.get("run_id") == selected), None)
        if run and run.get("run_number") is not None:
            path = os.path.join(base, f"run_{int(run['run_number']):03d}")
            return path if os.path.isdir(path) else None
    if selected and re.fullmatch(r"run_\d+", str(selected)):
        path = os.path.join(base, selected)
        return path if os.path.isdir(path) else None
    if selected:
        return None
    return vor_comparison.latest_run_with_final_works(base)


@bp.get("/api/session/<session_id>/estimate-periods")
def estimate_periods(session_id):
    """Use the original calculation's prices when viewing a saved estimate."""
    from src.services import estimate_export, works_fetcher
    from src.services.estimate_formulas import period_method, period_addition

    manager = _get_manager()
    session = manager.get(session_id)
    if not session or (session.get('owner') and session['owner'] != current_user.get_id()):
        return jsonify(detail='Сессия не найдена'), 404

    def summary(period):
        return dict(index=period_method(period), addition=period_addition(period))

    if request.args.get('saved') == '1':
        folder = _vor_comparison_run_dir(os.path.join(manager.output_folder, session_id), session_id)
        if not folder:
            return jsonify({})
        folder = Path(folder)
        def saved_period(filename):
            return estimate_export._json(folder / filename).get('period')
        current = saved_period('Смета_данные_current.json')
        if not current:
            return jsonify(current=summary(saved_period(estimate_export.DATA_FILENAME)))
        return jsonify(current=summary(current), selected=summary(saved_period('Смета_данные_selected.json')))
    try:
        return jsonify(current=summary(works_fetcher.fetch_actual_period()))
    except (ValueError, RuntimeError, OSError):
        return jsonify(detail='Период ТСН недоступен'), 503


@bp.route("/api/session/<session_id>/estimate", methods=["GET"])
def export_session_estimate(session_id):
    from src.services import estimate_export
    base = os.path.join(_get_manager().output_folder, session_id)
    run_dir = _vor_comparison_run_dir(base, session_id)
    if not run_dir:
        session = _get_manager().get(session_id) or {}
        selected = session.get("current_run_id")
        import re
        if selected and re.fullmatch(r"run_\d+", str(selected)):
            run_dir = os.path.join(base, selected)
    if not run_dir:
        return _pd_jsonify({"status":"none","detail":"Сначала сформируйте перечень работ"})
    try:
        session = _get_manager().get(session_id) or {}
        requested = request.args.get("period_index")
        if requested is not None:
            if requested != "current" and (not requested.isascii() or not requested.isdigit() or not 1 <= int(requested) <= 999999):
                raise ValueError("Укажите корректный индекс периода ТСН")
            period_index = None if requested == "current" else int(requested)
        else:
            period_index = None
        addition_text = request.args.get('addition', '').strip()
        if addition_text and (not addition_text.isascii() or not addition_text.isdigit() or not 1 <= int(addition_text) <= 999):
            raise ValueError('Укажите корректный номер дополнения ТСН')
        if 'location_zone' in request.args:
            from pathlib import Path
            from src.services.tsn_coeffs import LOCATION_ZONES
            from src.services.typical_vor_documents import detect
            parameters = {key: request.args.get(key, '') for key in ('location_zone', 'work_conditions', 'budget_funding', 'conditions_notice')}
            if parameters['location_zone'] and parameters['location_zone'] not in LOCATION_ZONES:
                raise ValueError('Выберите корректное расположение объекта')
            if any(parameters[key] not in ('', 'yes', 'no') for key in ('work_conditions', 'budget_funding', 'conditions_notice')):
                raise ValueError('Выберите корректные условия проекта')
            if parameters['work_conditions'] == 'yes' and parameters['conditions_notice'] == 'yes':
                raise ValueError('Усложнённые условия подтверждены, но указано уведомление об их отсутствии')
            folder = Path(base)
            documents = {kind: session.get(f'{kind}_file_path') for kind in ('pos', 'pz', 'pd')
                         if session.get(f'{kind}_file_path') and Path(session[f'{kind}_file_path']).is_file()}
            evidence = detect(folder / 'model.ifc', documents, folder, analyze_conditions=True)['project_evidence']
            confirmed = request.args.getlist('confirmed')
            if any(key not in parameters for key in confirmed):
                raise ValueError('Некорректное подтверждение условий проекта')
            from src.services.estimate_conditions import apply_conditions
            apply_conditions(parameters, evidence, confirmed)
            (Path(run_dir) / 'Параметры_проекта_ВОР.json').write_text(json.dumps(parameters, ensure_ascii=False), encoding='utf-8')
        result = estimate_export.build_periods(run_dir, period_index, addition=int(addition_text) if addition_text else None,
            project_name=session.get("ifc_file_name") or session.get("original_filename") or "",
            project_address=session.get("project_address") or "",
            document_paths={kind: session.get(f'{kind}_file_path') for kind in ('pos', 'pz', 'pd')})
        result_file = result["file"]
        _get_manager().register_file(session_id, result_file)
        result.update(status="ready",file=os.path.basename(result_file),
            download_url=f"/ifc-vor/api/session/{session_id}/download/{os.path.basename(result_file)}")
        return _pd_jsonify(result)
    except ValueError as exc:
        return _pd_jsonify({"status":"none","detail":str(exc)})
    except Exception as exc:
        logger.error("Сметная форма: %s",exc,exc_info=True)
        return _pd_jsonify({"status":"error","detail":str(exc)}), 500


@bp.route('/api/session/<session_id>/customer-estimate', methods=['POST'])
def upload_customer_estimate(session_id):
    from pathlib import Path
    manager = _get_manager()
    session = manager.get(session_id)
    if not session or session.get('owner') != current_user.get_id():
        return jsonify({'detail':'Сессия не найдена'}), 404
    document = request.files.get('estimate')
    suffix = Path(document.filename or '').suffix.lower() if document else ''
    if suffix not in ('.pdf', '.xlsx'):
        return jsonify({'detail':'Смета должна быть в формате PDF или XLSX'}), 400
    from src.services.tsn_period import estimate_parameters
    try:
        parameters = estimate_parameters(document.stream, document.filename)
        document.stream.seek(0)
        folder = Path(manager.output_folder) / session_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / ('customer_estimate' + suffix)
        document.save(path)
        manager._update(session_id, customer_estimate_path=str(path), customer_estimate_name=document.filename)
        return jsonify(parameters)
    except Exception:
        logger.exception('Не удалось прочитать смету заказчика')
        return jsonify({'detail':'Не удалось прочитать смету заказчика'}), 400


@bp.route('/api/session/<session_id>/estimate/vor', methods=['GET'])
def estimate_project_vor(session_id):
    from pathlib import Path
    manager = _get_manager()
    try:
        session = manager.get(session_id)
    except KeyError:
        session = None
    if not session or session.get('owner') != current_user.get_id():
        return jsonify(detail='Сессия не найдена'), 404
    base = Path(manager.output_folder) / session_id
    path = next((base / name for name in ('vor.xlsx', 'vor.pdf') if (base / name).is_file()), None)
    if path is None:
        candidates = [f for f in base.glob('vor_*.pdf') if f.is_file() and not f.is_symlink()]
        if len(candidates) == 1:
            path = candidates[0]
    if path is None:
        return jsonify(detail='ВОР проекта не найден'), 404
    sheet, row = request.args.get('sheet'), request.args.get('row', type=int)
    if sheet is None and row is None:
        return send_file(path, as_attachment=path.suffix == '.xlsx', download_name=path.name)
    if path.suffix != '.xlsx' or not sheet or row is None or row < 1:
        return jsonify(detail='Некорректная ссылка на строку ВОР'), 400
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet not in book.sheetnames or row > book[sheet].max_row:
            return jsonify(detail='Строка ВОР не найдена'), 404
        values = next(book[sheet].iter_rows(min_row=row, max_row=row, values_only=True))
        return jsonify(sheet=sheet, row=row, values=[str(v) if v is not None else '' for v in values])
    finally:
        book.close()


@bp.route("/api/session/<session_id>/estimate/compare", methods=["GET", "PATCH"])
def compare_session_estimate(session_id):
    """Compare a customer estimate separately from the customer's VOR."""
    from pathlib import Path
    from zipfile import BadZipFile
    from pdfplumber.utils.exceptions import PdfminerException
    from src.services import estimate_comparison
    manager = _get_manager()
    try:
        session = manager.get(session_id)
    except KeyError:
        session = None
    if not session:
        return _pd_jsonify({"status": "error", "detail": "Сессия не найдена"}), 404
    if session.get('owner') and session.get('owner') != current_user.get_id():
        return _pd_jsonify({"status": "error", "detail": "Сессия не найдена"}), 404
    base = Path(manager.output_folder) / session_id
    run_dir = base / 'result' if session.get('session_type') == 'typical_vor_estimate' else _vor_comparison_run_dir(str(base), session_id)
    if not run_dir or not Path(run_dir).is_dir():
        return _pd_jsonify({"status": "none", "detail": "Сначала сформируйте смету"}), 400
    run_dir = Path(run_dir)
    reviews_path = run_dir / 'Сравнение_смет_решения.json'
    try:
        if request.method == 'PATCH':
            import json
            payload = request.get_json(silent=True) or {}
            if not isinstance(payload, dict):
                raise ValueError('Некорректное решение эксперта')
            row_id, decision, comment = payload.get('rowId'), payload.get('decision'), payload.get('comment', '')
            if not isinstance(row_id, str) or not row_id or len(row_id) > 4000 or decision not in ('Не рассмотрено', 'Пройдено', 'Требует корректировки', 'Согласовано', 'Требует уточнения', 'Отклонено') or not isinstance(comment, str) or len(comment) > 10000:
                raise ValueError('Некорректное решение эксперта')
            from src.services.vor_generation.formation_cache import session_lock
            with session_lock(run_dir):
                reviews = json.loads(reviews_path.read_text(encoding='utf-8')) if reviews_path.is_file() else {}
                reviews[row_id] = {'decision': decision, 'comment': comment}
                temp = reviews_path.with_suffix('.tmp')
                temp.write_text(json.dumps(reviews, ensure_ascii=False), encoding='utf-8')
                os.replace(temp, reviews_path)
            return _pd_jsonify({'status': 'ready'})
        customer_path = session.get('customer_estimate_path')
        if not customer_path:
            customer_path = next((str(path) for path in (base/'customer_estimate.xlsx', base/'customer_estimate.pdf', base/'customer_estimate.json') if path.is_file()), None)
        import json
        result = estimate_comparison.interactive_report(run_dir, customer_path, session.get('customer_estimate_name'))
        result['reviews'] = json.loads(reviews_path.read_text(encoding='utf-8')) if reviews_path.is_file() else {}
        result['status'] = 'ready'
        return _pd_jsonify(result)
    except (ValueError, OSError, BadZipFile, PdfminerException) as exc:
        return _pd_jsonify({"status": "error", "detail": str(exc)}), 400
    except Exception:
        logger.exception("Сравнение смет")
        return _pd_jsonify({"status": "error", "detail": "Не удалось прочитать и сравнить сметы"}), 500


@bp.route("/api/session/<session_id>/typical_vor", methods=["GET"])
def typical_vor(session_id: str):
    """Оба типовых ВОР по исходным элементам IFC и документам, плюс общая сверка."""
    from src.services import vor_comparison
    from src.services.vor_generation import typical_fill, saved_comparisons, template as _tpl
    base = os.path.join(_get_manager().output_folder, session_id)
    run_dir = _vor_comparison_run_dir(base, session_id)
    if not run_dir:
        if os.path.isfile(os.path.join(base, "IFC_исходные_параметры.json")):
            run_dir = os.path.join(base, "typical_vor")
            os.makedirs(run_dir, exist_ok=True)
        else:
            return _pd_jsonify({"status":"none", "detail":"Сначала загрузите и обработайте IFC-модель для формирования типовых ВОР."})
    saved_only = request.args.get("saved") == "1"
    session = _get_manager().get(session_id) or {}
    if not saved_only and session.get('processing_type') != 'ARCH' and not os.path.isfile(_tpl.DEFAULT_TEMPLATE_PATH):
        return _pd_jsonify({"status": "none", "detail": "Не найден шаблон «Типовой ВОР по КР.xlsx» в папке data."})
    try:
        if saved_only:
            res = saved_comparisons.load(run_dir)
            if res is None:
                return _pd_jsonify({"status":"none"})
        else:
            res, _ = typical_fill.prepare(run_dir, session,
                force=request.args.get("rebuild", "").lower() in ("1", "true", "yes"),
                on_file=lambda path: _get_manager().register_file(session_id, str(path)))
        _get_manager().register_file(session_id, res["file"])
        labels = {"generated":"Сформированная ВОР в типовой форме", "customer":"ВОР заказчика в типовой форме"}
        files = []
        for item in res.pop("source_files", []):
            _get_manager().register_file(session_id, item["file"])
            filename = os.path.basename(item["file"])
            files.append({"kind":item["kind"], "filename":filename, "label":labels[item["kind"]],
                          "download_url":f"/ifc-vor/api/session/{session_id}/download/{filename}",
                          "preview_url":f"/ifc-vor/api/session/{session_id}/preview_result/{filename}"})
        res["files"] = files
        name = os.path.basename(res["file"])
        res.update(status="ready", file=name, download_url=f"/ifc-vor/api/session/{session_id}/download/{name}")
        return _pd_jsonify(res)
    except Exception as e:
        logger.error(f"typical_vor: {e}", exc_info=True)
        return _pd_jsonify({"status": "error", "detail": str(e)})


@bp.route('/api/session/<session_id>/final-report', methods=['GET'])
@bp.route('/api/session/<session_id>/final-report/review', methods=['POST'])
@bp.route('/api/session/<session_id>/final-report/export', methods=['POST'])
def session_final_report(session_id):
    from pathlib import Path
    from src.services import final_report
    manager = _get_manager()
    session = manager.get(session_id)
    if not session:
        return jsonify(detail='Сессия не найдена'), 404
    base = Path(manager.output_folder) / session_id
    folder = _vor_comparison_run_dir(str(base), session_id)
    if not folder and (base / 'typical_vor').is_dir():
        folder = str(base / 'typical_vor')
    if not folder:
        return jsonify(detail='Сначала сформируйте типовые ВОР для итогового отчёта'), 409
    try:
        if request.method == 'GET':
            from .services.vor_generation import typical_fill
            if typical_fill.can_prepare(folder, session):
                result, report = typical_fill.prepare(folder, session)
                if not result.get('cacheHit'):
                    for item in [*result['source_files'], result]:
                        manager.register_file(session_id, item['file'])
                    report['rebuilt'] = True
                return jsonify(report)
            if not session.get('vor_file_path') and not (Path(folder) / typical_fill.GENERATED_FILENAME).exists() and session.get('source_type'):
                return jsonify(detail='Для сравнения нужна ВОР проекта. Добавьте её в документы проекта.'), 409
            return jsonify(final_report.build(folder))
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(detail='Некорректные данные итогового отчёта'), 400
        if request.path.endswith('/export'):
            output = final_report.export(folder, data.get('rowIds'), data.get('tolerances'), data.get('showEmpty') is True)
            return send_file(output, as_attachment=True, download_name='Итоговый_отчёт.xlsx',
                             mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        if not all(isinstance(data.get(k), str) for k in ('rowId','decision')) or not isinstance(data.get('reason', 'none'), str):
            return jsonify(detail='Укажите строку и решение эксперта'), 400
        return jsonify(final_report.save(folder, data['rowId'], data.get('reason', 'none'), data['decision'], data.get('comment')))
    except ValueError as error:
        return jsonify(detail=str(error)), 400


def _pd_find_docs(session_id):
    """Ищем документы сессии: ПОС и ПЗ."""
    import glob
    mgr = _get_manager()
    dirs = [os.path.join(mgr.output_folder, session_id)]
    up = getattr(mgr, "upload_folder", None)
    if up:
        dirs.append(os.path.join(up, session_id))
    pdfs = []
    for d in dirs:
        pdfs += glob.glob(os.path.join(d, "**", "*.pdf"), recursive=True)
        pdfs += glob.glob(os.path.join(d, "**", "*.PDF"), recursive=True)
        pdfs += glob.glob(os.path.join(d, "**", "*.[xX][mM][lL]"), recursive=True)
    for root in ("/app/uploads", "/app/outputs"):
        for f in glob.glob(os.path.join(root, "**", "*.pdf"), recursive=True):
            if session_id in f and f not in pdfs:
                pdfs.append(f)
    session = mgr.get(session_id) or {}
    pos, pz = session.get('pos_file_path'), session.get('pz_file_path')
    for f in pdfs:
        n = os.path.basename(f).lower()
        if pos is None and ("пос" in n or "pos" in n):
            pos = f
        elif pz is None and ("пз" in n or "pz" in n or "пояснит" in n):
            pz = f
    rest = [f for f in pdfs if f not in (pos, pz) and f.lower().endswith(".pdf")]
    if pz is None and rest:
        pz = rest[0]
    return pos, pz, pdfs


@bp.route("/api/session/<session_id>/pd_full", methods=["GET"])
def get_pd_full(session_id: str):
    """
    Полный разбор ПОС/ПЗ (≈40 параметров со страницами и цитатами) — ленивый
    запуск в фоне, UI опрашивает эндпоинт. Только режим ИИ (AI).
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
    responses:
      200:
        description: Статус разбора (running/ready/none) и найденные параметры
    """
    out = os.path.join(_get_manager().output_folder, session_id)
    fp = os.path.join(out, "pd_full.json")
    if os.path.isfile(fp):
        with open(fp, encoding="utf-8") as f:
            return _pd_jsonify({"status": "ready", "items": json.load(f)})
    if session_id in _PD_RUNNING:
        return _pd_jsonify({"status": "running", **(_PD_PROGRESS.get(session_id) or {})})
    pos, pz, pdfs = _pd_find_docs(session_id)
    if not pos and not pz:
        return _pd_jsonify({"status": "none", "found_pdfs": pdfs})

    def _job():
        try:
            from src.services import pd_full
            res = pd_full.extract(pos, pz, log=lambda m: None,
                                  progress=lambda i, n, g: _PD_PROGRESS.__setitem__(session_id, {"done": i - 1, "total": n, "group": g}))
            os.makedirs(out, exist_ok=True)
            with open(fp, "w", encoding="utf-8") as f:
                json.dump(res, f, ensure_ascii=False, indent=1)
        except Exception as e:
            with open(fp + ".err", "w", encoding="utf-8") as f:
                f.write(str(e))
        finally:
            _PD_RUNNING.discard(session_id)

    _PD_RUNNING.add(session_id)
    _pd_threading.Thread(target=_job, daemon=True).start()
    return _pd_jsonify({"status": "running", "pos": pos and os.path.basename(pos), "pz": pz and os.path.basename(pz)})


# ==== DOC_FACTS: сводка фактов из ВОР и ПД (ведомость объёмов работ, характеристики) ====
@bp.route("/api/session/<session_id>/doc_facts", methods=["GET"])
def get_doc_facts(session_id: str):
    """
    Тезисная сводка фактов из дополнительных документов сессии: ВОР (ведомость
    объёмов работ) и ПД (характеристики конструкций) — наименование, объём,
    класс бетона, страница и цитата. Показывается в блоке «Всё найденное в ВОР
    и ПД» (только режим ИИ). Разбор уже выполнен на этапе 0 (doc_pdf_parser),
    поэтому эндпоинт читает готовые JSON сессии.
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
    responses:
      200:
        description: Сводка (status=ready) либо status=none, если документов нет
    """
    base = os.path.join(_get_manager().output_folder, session_id)
    try:
        from src.services import doc_facts
        return _pd_jsonify(doc_facts.facts_items(base))
    except Exception as e:
        return _pd_jsonify({"status": "none", "items": [], "error": str(e)})


# ==== ANALYTIC: аналитическая справка последнего расчёта ====
@bp.route("/api/session/<session_id>/analytic", methods=["GET"])
def get_analytic(session_id: str):
    """
    Аналитическая справка последнего расчёта (analytic.json): что учтено,
    что требует проверки, что не вошло в перечень, противоречия. Только ИИ (AI).
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
    responses:
      200:
        description: Справка (status=ready) либо status=none
    """
    import glob
    base = os.path.join(_get_manager().output_folder, session_id)
    files = glob.glob(os.path.join(base, "**", "analytic.json"), recursive=True)
    if not files:
        return _pd_jsonify({"status": "none"})
    fp = max(files, key=os.path.getmtime)
    with open(fp, encoding="utf-8") as f:
        d = json.load(f)
    d["status"] = "ready"
    d["mtime"] = os.path.getmtime(fp)
    return _pd_jsonify(d)


# ==== COMPARE_VOR: сравнение работ/объёмов ВОР заказчика и сформированного перечня ====
@bp.route("/api/session/<session_id>/compare_vor", methods=["GET"])
def get_compare_vor(session_id: str):
    """
    Сравнение работ и объёмов ВОР заказчика и сформированного перечня работ
    (``Финальный_перечень_работ.json`` последнего запуска). ВОР — загруженный
    PDF (разбирается детерминированно: разделы, блоки/захватки, объёмы «стало»),
    при его отсутствии — ``ВОР_ведомость_объемов_работ.json``. Единицы
    приводятся к базовым (м2/м3/т/м/шт), работы сопоставляются **по каждой
    группе элементов и каждой работе** (группа — канонический вид конструкции:
    стены, плиты перекрытия, лестничные марши/площадки, балки и т.д.; разбивка
    ВОР по секциям/этажам приводится к части здания; арматура не сравнивается —
    «взято из ВОР»; ресурсы перечня — отдельным листом).
    Результат — ``Сравнение_ВОР_и_перечня.xlsx/.json`` в папке последнего
    запуска. Только режим ИИ (AI). Параметр ``?rebuild=1`` — пересобрать
    сравнение заново.
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
      - name: rebuild
        in: query
        type: boolean
        required: false
    responses:
      200:
        description: Сравнение (status=ready) либо status=none, если нет ВОР/перечня
    """
    from src.services import vor_comparison

    base = os.path.join(_get_manager().output_folder, session_id)
    run_dir = _vor_comparison_run_dir(base, session_id)
    if not run_dir:
        return _pd_jsonify({"status": "none",
                            "detail": "Нет запуска с Финальный_перечень_работ.json"})
    json_path = os.path.join(run_dir, vor_comparison.COMPARE_JSON)
    rebuild = str(request.args.get("rebuild", "")).lower() in ("1", "true", "yes")
    try:
        if request.args.get("saved") == "1" and not os.path.isfile(json_path):
            return _pd_jsonify({"status":"none"})
        if rebuild or not os.path.isfile(json_path):
            result = vor_comparison.run(run_dir)
            if result is None:
                groups = vor_comparison._load_model_groups(run_dir)
                if not groups or not any(group.get("rows") for group in groups):
                    return _pd_jsonify({"status":"none", "reason":"generated_missing",
                        "detail":"Сформированный перечень не содержит работ. Повторите подбор работ; загружать ВОР заказчика заново не нужно."})
                session = _get_manager().get(session_id) or {}
                if str(session.get("vor_status") or "").endswith("processing"):
                    return _pd_jsonify({"status":"processing", "reason":"customer_processing",
                        "detail":"ВОР заказчика загружен и ещё разбирается. Дождитесь завершения чтения и повторите сравнение."})
                uploaded = bool(session.get("vor_file_path") or vor_comparison._find_vor_pdf(run_dir)
                                or vor_comparison._find_session_dir(run_dir, vor_comparison.VOR_JSON))
                return _pd_jsonify({"status":"error" if uploaded else "none",
                    "reason":"customer_unreadable" if uploaded else "customer_missing",
                    "detail": (session.get("vor_error") or "ВОР заказчика загружен, но строки для сравнения не найдены. Проверьте результат разбора документа.")
                              if uploaded else "В этой сессии нет ВОР заказчика. Загрузите его в поле «Файл ВОР»."})
        else:
            with open(json_path, encoding="utf-8") as f:
                result = json.load(f)
        from src.services.comparison_wording import comparison_text
        for row in result.get("rows", []):
            if "why" in row:
                row["why"] = comparison_text(row["why"])
        xlsx_path = os.path.join(run_dir, vor_comparison.COMPARE_XLSX)
        _get_manager().register_file(session_id, xlsx_path)
        result["status"] = "ready"
        result["file"] = vor_comparison.COMPARE_XLSX
        result["download_url"] = (
            f"/ifc-vor/api/session/{session_id}/download/{vor_comparison.COMPARE_XLSX}"
        )
        return _pd_jsonify(result)
    except Exception as e:
        logger.error(f"compare_vor: ошибка сравнения ВОР и перечня: {e}", exc_info=True)
        return _pd_jsonify({"status": "error", "detail": str(e)})


# ==== TSN_MODE: список сборников ТСН и режим «с учётом / без» ====
@bp.route("/api/tsn/docs", methods=["GET"])
def get_tsn_docs():
    """
    Список загруженных сборников ТСН (data/tsn/*.json) для панели UI.
    ---
    tags:
      - processing
    responses:
      200:
        description: Список сборников (код, название, число поправок)
    """
    try:
        from src.services import tsn_coeffs
        return _pd_jsonify({"docs": tsn_coeffs.docs(request.args.get("processing_type"))})
    except Exception as e:
        return _pd_jsonify({"docs": [], "error": str(e)})


@bp.route("/api/session/<session_id>/tsn_mode", methods=["GET"])
def tsn_mode(session_id: str):
    """
    Переключатель «поправки из сборников ТСН: учитывать / не учитывать».
    Значение сохраняется в <сессия>/tsn_mode.json. Только режим ИИ (AI).
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
      - name: set
        in: query
        type: string
        enum: ["on", "off"]
        required: false
    responses:
      200:
        description: Текущий режим {"mode": "on"|"off"}
    """
    from flask import request
    out = os.path.join(_get_manager().output_folder, session_id)
    fp = os.path.join(out, "tsn_mode.json")
    v = request.args.get("set")
    if v in ("on", "off"):
        os.makedirs(out, exist_ok=True)
        with open(fp, "w", encoding="utf-8") as f:
            json.dump({"mode": v}, f)
    mode = "on"
    if os.path.isfile(fp):
        try:
            mode = json.load(open(fp, encoding="utf-8")).get("mode", "on")
        except Exception:
            pass
    return _pd_jsonify({"mode": mode})


# ==== PD_MODE: режим «с учётом ПОС и ПЗ / без» — запоминается на сервере ====
@bp.route("/api/session/<session_id>/pd_mode", methods=["GET"])
def pd_mode(session_id: str):
    """
    Переключатель «с учётом ПОС и ПЗ / без учёта (только модель)».
    Значение сохраняется в <сессия>/pd_mode.json. Только режим ИИ (AI).
    ---
    tags:
      - processing
    parameters:
      - name: session_id
        in: path
        type: string
        required: true
      - name: set
        in: query
        type: string
        enum: ["on", "off"]
        required: false
    responses:
      200:
        description: Текущий режим {"mode": "on"|"off"}
    """
    from flask import request
    out = os.path.join(_get_manager().output_folder, session_id)
    fp = os.path.join(out, "pd_mode.json")
    v = request.args.get("set")
    if v in ("on", "off"):
        os.makedirs(out, exist_ok=True)
        with open(fp, "w", encoding="utf-8") as f:
            json.dump({"mode": v}, f)
    mode = "on"
    if os.path.isfile(fp):
        try:
            mode = json.load(open(fp, encoding="utf-8")).get("mode", "on")
        except Exception:
            pass
    return _pd_jsonify({"mode": mode})

# ---------- Сравнение ведомостей объёмов работ ----------
_comparison_manager = None
_comparison_init_lock = threading.Lock()


def _get_comparison_manager():
    global _comparison_manager
    with _comparison_init_lock:
        if _comparison_manager is None:
            from src.services.comparison_manager import ComparisonManager
            _comparison_manager = ComparisonManager(_get_manager())
    return _comparison_manager


@bp.route('/api/comparisons', methods=['GET', 'POST'])
def comparisons():
    manager = _get_comparison_manager()
    if request.method == 'GET':
        return jsonify(manager.list())
    try:
        mode = to_pipeline_type(request.form.get('processing_type', 'CS'))
        job = manager.create(request.files.getlist('files'), mode, documents={kind: request.files.get(kind) for kind in ('pos', 'pz', 'vor', 'pd')})
        return jsonify(job), 202
    except ValueError as exc:
        return jsonify({'detail': str(exc)}), 400


@bp.route('/api/comparisons/<job_id>', methods=['GET'])
def comparison_status(job_id):
    try:
        return jsonify(_get_comparison_manager().get(job_id))
    except KeyError:
        return jsonify({'detail': 'Сравнение не найдено'}), 404


@bp.route('/api/comparisons/<job_id>/estimates', methods=['POST'])
def comparison_estimates(job_id):
    try:
        return jsonify(_get_comparison_manager().compare(job_id, request.files.getlist('files'))), 202
    except KeyError:
        return jsonify({'detail': 'Сравнение не найдено'}), 404
    except ValueError as exc:
        return jsonify({'detail': str(exc)}), 400


@bp.route('/api/comparisons/<job_id>/files/<filename>', methods=['GET'])
def comparison_download(job_id, filename):
    try:
        path = _get_comparison_manager().artifact(job_id, filename)
        return send_file(path, as_attachment=request.args.get('download') == '1', download_name=filename)
    except KeyError:
        return jsonify({'detail': 'Файл не найден'}), 404
    except ValueError as exc:
        return jsonify({'detail': str(exc)}), 409


@bp.route('/api/comparisons/<job_id>/retry', methods=['POST'])
def comparison_retry(job_id):
    try:
        data = request.get_json(silent=True) or {}
        return jsonify(_get_comparison_manager().retry(job_id, source_index=data.get('sourceIndex'), quantity_column=data.get('quantityColumn'))), 202
    except KeyError:
        return jsonify({'detail': 'Сравнение не найдено'}), 404
    except ValueError as exc:
        return jsonify({'detail': str(exc)}), 400


@bp.route('/api/comparisons/<job_id>/parameters', methods=['POST'])
def comparison_parameters(job_id):
    try:
        data = request.get_json(silent=True) or {}
        return jsonify(_get_comparison_manager().confirm_parameters(job_id, data.get('overrides', {}), data.get('use_documents', True), data.get('material_codes'), data.get('use_tsn', True))), 202
    except KeyError:
        return jsonify({'detail': 'Сравнение не найдено'}), 404
    except ValueError as exc:
        return jsonify({'detail': str(exc)}), 400


@bp.route('/api/comparisons/<job_id>/saved-vor', methods=['POST'])
def comparison_saved_vor(job_id):
    try:
        return jsonify(_get_comparison_manager().compare_saved_vor(job_id)), 202
    except KeyError:
        return jsonify({'detail':'Сравнение не найдено'}), 404
    except ValueError as exc:
        return jsonify({'detail':str(exc)}), 400


# ---------- Формирование ВОР (типовой шаблон) ----------
_vor_generation_manager = None
_vor_generation_init_lock = threading.Lock()


def _get_vor_generation_manager():
    global _vor_generation_manager
    with _vor_generation_init_lock:
        if _vor_generation_manager is None:
            from src.services.vor_generation import VorGenerationManager
            _vor_generation_manager = VorGenerationManager(_get_manager())
    return _vor_generation_manager


@bp.route('/api/vor-generation', methods=['GET', 'POST'])
def vor_generation():
    """Формирование ВОР по типовому шаблону.

    ``GET`` — список задач формирования ВОР. ``POST`` (multipart/form-data) —
    создание задачи: обязательное поле ``ifc`` (модель IFC), необязательные
    ``pos`` (ПОС), ``vor`` (ВОР застройщика), ``pz`` (ПЗ), ``pd`` (ПД).
    Возвращает запись задачи (``202``); результат — файл «Сформированный_ВОР.xlsx»
    (а при загруженном PDF ВОР застройщика — ещё и «ВОР_заказчика.xlsx»:
    ВОР заказчика, приведённый к структуре типового ВОР).
    ---
    tags:
      - vor-generation
    consumes:
      - multipart/form-data
    parameters:
      - name: ifc
        in: formData
        type: file
        required: true
        description: Модель IFC (.ifc)
      - name: vor
        in: formData
        type: file
        required: false
        description: ВОР застройщика (PDF/XLSX)
      - name: pos
        in: formData
        type: file
        required: false
        description: ПОС (PDF/XML/XLSX)
      - name: pz
        in: formData
        type: file
        required: false
        description: ПЗ (PDF/XML/XLSX)
      - name: pd
        in: formData
        type: file
        required: false
        description: ПД (PDF/XML/XLSX)
    responses:
      200:
        description: Список задач формирования ВОР
      202:
        description: Задача создана, обработка выполняется в фоне
      400:
        description: Некорректные входные файлы
    """
    manager = _get_vor_generation_manager()
    if request.method == 'GET':
        return jsonify(manager.list())
    files = {kind: request.files.get(kind) for kind in ('ifc', 'pos', 'vor', 'pz', 'pd')}
    try:
        return jsonify(manager.create(files)), 202
    except ValueError as exc:
        return jsonify({'detail': str(exc)}), 400


@bp.route('/api/vor-generation/<job_id>', methods=['GET'])
def vor_generation_status(job_id):
    """Статус задачи формирования ВОР (поля ``status``, ``progress``, ``message``,
    ``result``, ``has_result``, ``has_customer_vor``)."""
    try:
        return jsonify(_get_vor_generation_manager().get(job_id))
    except KeyError:
        return jsonify({'detail': 'Задача формирования ВОР не найдена'}), 404


@bp.route('/api/vor-generation/<job_id>/files/<filename>', methods=['GET'])
def vor_generation_download(job_id, filename):
    """Скачивание файла задачи формирования ВОР (``Сформированный_ВОР.xlsx``,
    ``ВОР_заказчика.xlsx``, ``vor_generation.json``, ``IFC_исходные_параметры.json``)."""
    try:
        path = _get_vor_generation_manager().artifact(job_id, filename)
        return send_file(path, as_attachment=request.args.get('download') == '1',
                         download_name=filename)
    except KeyError:
        return jsonify({'detail': 'Файл не найден'}), 404
    except ValueError as exc:
        return jsonify({'detail': str(exc)}), 409


@bp.route('/api/vor-generation/<job_id>/preview/<filename>', methods=['GET'])
def vor_generation_preview(job_id, filename):
    """Предпросмотр файла задачи формирования ВОР (``Сформированный_ВОР.xlsx``,
    ``ВОР_заказчика.xlsx``) — таблица до 100 строк для модального окна."""
    try:
        path = _get_vor_generation_manager().artifact(job_id, filename)
    except KeyError:
        return _err(ErrorResponse(detail="Файл не найден"), 404)
    except ValueError as exc:
        return _err(ErrorResponse(detail=str(exc)), 409)

    if not str(path).endswith(".xlsx"):
        return _err(ErrorResponse(detail="Предпросмотр недоступен для этого типа файла"), 400)

    try:
        MAX_PREVIEW = 100
        # Файлы ВОР — лист «ВОР КР_ЖС» типового шаблона (на первом листе
        # служебная сводка), заголовок колонок — во второй строке листа.
        from src.services.vor_generation.template import DEFAULT_SHEET
        try:
            raw = pd.read_excel(path, sheet_name=DEFAULT_SHEET, header=None)
        except ValueError:
            raw = pd.read_excel(path, header=None)
        # Строка заголовка колонок — та, что содержит «Наименование работ».
        header_idx = 1 if len(raw) > 1 else 0
        for i in range(min(len(raw), 10)):
            if any("Наименование работ" in str(v) for v in raw.iloc[i].tolist()):
                header_idx = i
                break
        df = raw.iloc[header_idx + 1:].reset_index(drop=True)
        df.columns = [
            str(v) if str(v) != "nan" else f"Колонка {j + 1}"
            for j, v in enumerate(raw.iloc[header_idx].tolist())
        ]
        headers = df.columns.tolist()
        rows = df.fillna("-").astype(str).values.tolist()
        return _ok(PreviewResponse(
            headers=headers,
            rows=rows[:MAX_PREVIEW],
            total_rows=len(df),
            preview_rows=min(len(rows), MAX_PREVIEW),
            is_preview=len(rows) > MAX_PREVIEW,
        ))
    except Exception as exc:
        logger.exception("Не удалось подготовить предпросмотр ВОР: %s", exc)
        return _err(ErrorResponse(detail="Ошибка чтения файла"), 500)

# ---------- Смета по загруженной типовой ВОР ----------
@bp.route('/api/typical-vor-estimate', methods=['POST'])
def start_typical_vor_estimate():
    import uuid
    from datetime import datetime, timezone
    from pathlib import Path
    upload = request.files.get('vor')
    prepare_only = request.form.get('prepare_only') == '1'
    extension = Path(upload.filename or '').suffix.lower() if upload else ''
    if extension not in ('.pdf', '.xlsx'):
        return jsonify({'detail': 'Загрузите ВОР в формате PDF или XLSX'}), 400
    documents = {}
    customer = request.files.get('estimate')
    if customer and customer.filename and Path(customer.filename).suffix.lower() not in ('.pdf', '.xlsx'):
        return jsonify({'detail':'Смета заказчика должна быть в формате PDF или XLSX'}), 400
    for key, label in (('pos', 'ПОС'), ('pz', 'ПЗ'), ('pd', 'ПД')):
        document = request.files.get(key)
        if document and document.filename:
            if Path(document.filename).suffix.lower() not in ('.pdf', '.xml'):
                return jsonify({'detail': f'Файл {label} должен быть в формате PDF или XML'}), 400
            documents[key] = document
    height_text = request.form.get('building_height_m', '').strip().replace(',', '.')
    try:
        building_height_m = float(height_text) if height_text else None
        if building_height_m is not None and not 0 < building_height_m < 1000:
            raise ValueError
    except ValueError:
        return jsonify({'detail': 'Укажите высоту здания в метрах: число больше 0 и меньше 1000'}), 400
    period_mode = request.form.get('period_mode', '').strip()
    if period_mode not in ('', 'current'):
        return jsonify({'detail': 'Неизвестный режим выбора периода'}), 400
    period_text = request.form.get('period_index', '').strip()
    if period_mode == 'current' and period_text:
        return jsonify({'detail': 'Выберите текущий период или укажите индекс'}), 400
    if period_text and (not period_text.isascii() or not period_text.isdigit() or not 1 <= int(period_text) <= 999999):
        return jsonify({'detail': 'Укажите номер индекса периода ТСН целым числом'}), 400
    period_index = int(period_text) if period_text else None
    if not prepare_only and period_index is None and period_mode != 'current' and extension == '.xlsx':
        from src.services.typical_vor_estimate import estimate_period_index
        try:
            period_index = estimate_period_index(upload.stream)
        except Exception:
            return jsonify({'detail': 'Не удалось прочитать XLSX. Проверьте файл и попробуйте снова'}), 400
        finally:
            upload.stream.seek(0)
    if not prepare_only and period_index is None and period_mode != 'current':
        return jsonify({'detail': 'Не удалось однозначно определить период из сметы. Введите номер индекса ТСН'}), 400
    manager = _get_manager()
    job_id = str(uuid.uuid4())
    folder = Path(manager.output_folder) / job_id
    folder.mkdir(parents=True)
    source = folder / ('vor' + extension)
    upload.save(source)
    customer_path = None
    if customer and customer.filename:
        customer_path = folder / ('customer_estimate' + Path(customer.filename).suffix.lower())
        customer.save(customer_path)
    document_paths = {}
    for key, document in documents.items():
        document_paths[key] = folder / (key + Path(document.filename).suffix.lower())
        document.save(document_paths[key])
    owner = current_user.get_id()
    session = {'session_id': job_id, 'session_type': 'typical_vor_estimate',
               'source_type': 'typical_vor_estimate', 'created_at': datetime.now(timezone.utc).isoformat(),
               'status': 'processing', 'processing_type': 'KR', 'ifc_file_name': upload.filename,
               'title': upload.filename, 'owner': owner, 'files': [], 'has_results': False,
               'progress': 0, 'progress_message': 'Подготовка документов',
               'uploaded_documents': {key: document.filename for key, document in documents.items()},
               'customer_estimate_name': customer.filename if customer_path else None}
    with manager._state_lock:
        manager._sessions[job_id] = session
        manager._save(job_id)

    def run():
        try:
            from src.services.typical_vor_estimate import build
            if document_paths:
                from src.services.typical_vor_documents import parse
                manager._update(job_id, progress=5, progress_message='Разбор проектных документов')
                parse(document_paths, folder, progress=lambda message: manager._update(job_id, progress_message=message))
            if prepare_only:
                from src.services.typical_vor_documents import detect
                manager._update(job_id, progress=90, progress_message='Проверка условий строительства, высоты и периода')
                detected = detect(source, document_paths, folder, analyze_conditions=True)
                if customer_path:
                    from src.services.tsn_period import estimate_parameters
                    with customer_path.open('rb') as stream:
                        parameters = estimate_parameters(stream, customer_path.name)
                    if parameters['index'] or parameters['conflict']:
                        detected.update(period_index=parameters['index'], period_conflict=parameters['conflict'],
                                        period_source='смета заказчика' if parameters['index'] else 'разные индексы в смете',
                                        addition=None, addition_conflict=False)
                    if parameters['addition'] or parameters['addition_conflict']:
                        detected.update(addition=parameters['addition'], addition_conflict=parameters['addition_conflict'])
                if detected.get('period_index') and not detected.get('addition') and not detected.get('addition_conflict'):
                    from src.services.tsn_period import catalog_addition
                    detected['addition'] = catalog_addition(detected['period_index'])
                manager._update(job_id, status='awaiting_input', progress=100,
                                progress_message='Документы обработаны. Проверьте параметры.', detected=detected)
                return
            conditions = {}
            if document_paths:
                from src.services.typical_vor_documents import detect
                from src.services.estimate_conditions import apply_conditions
                detected = detect(source, document_paths, folder, analyze_conditions=True)
                apply_conditions(conditions, detected['project_evidence'])
            result = build(source, folder / 'result', period_index=period_index, project_conditions=conditions,
                           progress=lambda value, message: manager._update(job_id, progress=value, progress_message=message),
                           **({'building_height_m': building_height_m} if building_height_m is not None else {}))
            target = Path(result['file'])
            manager._update(job_id, status='completed', has_results=True, progress=100,
                            progress_message='Смета сформирована', unresolved=result['unresolved'],
                            missing_codes=result['missing_codes'], estimate_warnings=len(result.get('warnings', [])), period=result.get('period'),
                            files=[{'path': str(target), 'filename': target.name, 'size': target.stat().st_size}])
        except Exception as exc:
            logger.exception('Ошибка формирования сметы по типовой ВОР')
            manager._update(job_id, status='error', error=str(exc), progress_message='Ошибка формирования сметы')

    threading.Thread(target=run, daemon=True).start()
    return jsonify({'id': job_id, 'status': 'processing'}), 202


@bp.route('/api/typical-vor-estimate/<job_id>', methods=['GET'])
def typical_vor_estimate_status(job_id):
    from pathlib import Path
    manager = _get_manager()
    job = manager.get(job_id)
    if not job or job.get('session_type') != 'typical_vor_estimate' or job.get('owner') != current_user.get_id():
        return jsonify({'detail': 'Задача не найдена'}), 404
    status = 'ready' if job['status'] == 'completed' else job['status']
    period = job.get('period')
    if isinstance(period, dict):
        period = period.get('title')
    detected = job.get('detected')
    if detected and 'height_candidates' not in detected:
        from src.services.typical_vor_documents import height_candidates
        detected = {**detected, 'height_candidates': height_candidates(Path(manager.output_folder) / job_id)}
    if detected and detected.get('evidence_version') != 5 and status != 'processing':
        folder = Path(manager.output_folder) / job_id
        source = next((path for path in (folder/'vor.xlsx', folder/'vor.pdf') if path.is_file()), None)
        documents = {key: folder / (key + ext) for key in ('pos', 'pz', 'pd') for ext in ('.pdf', '.xml') if (folder / (key + ext)).is_file()}
        if source:
            try:
                from src.services.typical_vor_documents import detect
                refreshed = detect(source, documents, folder)
                detected = {**detected, 'project_evidence': refreshed.get('project_evidence', detected.get('project_evidence', {})), 'evidence_version': 5}
                manager._update(job_id, detected=detected)
            except Exception:
                logger.exception('Не удалось восстановить основания из проектных документов')
    return jsonify({'status': status, 'detail': job.get('error'), 'unresolved': job.get('unresolved', 0),
                    'unpriced': job.get('unpriced', {}),
                    'missing_codes': job.get('missing_codes', []), 'estimate_warnings': job.get('estimate_warnings', 0), 'period': period,
                    'report_error': job.get('report_error'),
                    'progress': job.get('progress', 0), 'progress_message': job.get('progress_message', ''),
                    'detected': detected, 'title': job.get('title'), 'source_name': job.get('ifc_file_name'),
                    'parameters': job.get('estimate_parameters', {}), 'customer_estimate_name': job.get('customer_estimate_name'),
                    'documents': job.get('uploaded_documents') or {key: key.upper() + '.pdf' for key in ('pos', 'pz', 'pd')
                        if (Path(manager.output_folder) / job_id / (key + '.pdf')).is_file()}})


@bp.route('/api/typical-vor-estimate/<job_id>/calculate', methods=['POST'])
def calculate_typical_vor_estimate(job_id):
    from pathlib import Path
    manager = _get_manager()
    job = manager.get(job_id)
    if not job or job.get('session_type') != 'typical_vor_estimate' or job.get('owner') != current_user.get_id():
        return jsonify({'detail':'Задача не найдена'}), 404
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'detail':'Неверные параметры расчёта'}), 400
    try:
        raw_height = str(data.get('building_height_m') or '').strip().replace(',', '.')
        height = float(raw_height) if raw_height else None
        if height is not None and not 0 < height < 1000:
            raise ValueError
    except ValueError:
        return jsonify({'detail':'Укажите высоту здания в метрах: число больше 0 и меньше 1000'}), 400
    from src.services.tsn_coeffs import LOCATION_ZONES
    location_zone = data.get('location_zone') or ''
    if not isinstance(location_zone, str) or (location_zone and location_zone not in LOCATION_ZONES):
        return jsonify({'detail':'Выберите корректное расположение объекта'}), 400
    project_conditions = {key: data.get(key) or '' for key in ('work_conditions', 'budget_funding', 'conditions_notice')}
    if any(not isinstance(value, str) or value not in ('', 'yes', 'no') for value in project_conditions.values()):
        return jsonify({'detail':'Выберите корректные условия проекта'}), 400
    if project_conditions['work_conditions'] == 'yes' and project_conditions['conditions_notice'] == 'yes':
        return jsonify({'detail':'Противоречие: условия подтверждены, но указано уведомление об их отсутствии. Проверьте ответы перед расчётом.'}), 400
    mode = data.get('period_mode') or ''
    raw_index = str(data.get('period_index') or '').strip()
    raw_addition = str(data.get('addition') or '').strip()
    if raw_addition and (not raw_addition.isascii() or not raw_addition.isdigit() or not 1 <= int(raw_addition) <= 999):
        return jsonify({'detail':'Укажите корректный номер дополнения ТСН'}), 400
    if mode not in ('', 'current') or (mode == 'current' and raw_index) or (raw_index and (not raw_index.isascii() or not raw_index.isdigit() or not 1 <= int(raw_index) <= 999999)):
        return jsonify({'detail':'Выберите текущий период или укажите номер индекса ТСН'}), 400
    if not raw_index and mode != 'current':
        return jsonify({'detail':'Укажите номер индекса ТСН или выберите текущий период'}), 400
    with manager._state_lock:
        current = manager._sessions.get(job_id)
        if not current or not (current.get('status') == 'awaiting_input' or
                               (current.get('status') == 'error' and current.get('detected'))):
            return jsonify({'detail':'Документы ещё не обработаны или расчёт уже запущен'}), 409
        current.update(status='processing', progress=20, progress_message='Подготовка сметы', error=None,
                       estimate_parameters={'building_height_m': height, 'period_mode': mode,
                                            'period_index': int(raw_index) if raw_index else None,
                                            'addition': int(raw_addition) if raw_addition else None,
                                            'location_zone': location_zone, **project_conditions})
        saved_parameters = current['estimate_parameters']
        manager._save(job_id)
    evidence = (job.get('detected') or {}).get('project_evidence') or {}
    folder = Path(manager.output_folder) / job_id
    source = next((p for p in (folder/'vor.xlsx', folder/'vor.pdf') if p.is_file()), None)
    def run():
        try:
            from src.services.typical_vor_estimate import build
            if source is None:
                raise ValueError('Исходная ВОР не найдена')
            from src.services.estimate_conditions import apply_conditions
            from src.services.typical_vor_documents import detect
            documents = {key: folder / (key + ext) for key in ('pos', 'pz', 'pd')
                         for ext in ('.pdf', '.xml') if (folder / (key + ext)).is_file()}
            facts = evidence
            project_conditions['sources'] = {k: v for k, v in evidence.items()
                                              if v.get('inferred') and project_conditions.get(k) == v.get('value')}
            if documents:
                manager._update(job_id, progress_message='Проверка условий по ПОС, ПЗ и ПД')
                facts = detect(source, documents, folder, analyze_conditions=True)['project_evidence']
            apply_conditions(project_conditions, facts)
            manager._update(job_id, detected={**(job.get('detected') or {}), 'project_evidence': facts},
                            estimate_parameters={**saved_parameters, **project_conditions})
            result = build(source, folder/'result', period_index=int(raw_index) if raw_index else None,
                           building_height_m=height, location_zone=location_zone, project_conditions=project_conditions,
                           addition=int(raw_addition) if raw_addition else None,
                           progress=lambda value, message: manager._update(job_id, progress=min(75, int(value * 75 / 95)), progress_message=message))
            from src.services import estimate_export, estimate_comparison
            import json
            selected_data = json.loads((folder/'result'/estimate_export.DATA_FILENAME).read_text(encoding='utf-8'))
            combined = estimate_export.build_periods(folder/'result', int(raw_index) if raw_index else None,
                addition=int(raw_addition) if raw_addition else None, project_name=source.stem, selected_data=selected_data,
                progress=lambda step, total, message: manager._update(job_id, progress=75 + int(20 * step / total), progress_message=message))
            result.update(combined)
            manager._update(job_id, progress=97, progress_message='Подготовка итогового отчёта по сметам')
            customer_path = next((p for p in (folder/'customer_estimate.xlsx', folder/'customer_estimate.pdf', folder/'customer_estimate.json') if p.is_file()), None)
            report_error = None
            try:
                estimate_comparison.interactive_report(folder/'result', customer_path, job.get('customer_estimate_name'))
            except Exception:
                logger.exception('Не удалось подготовить итоговый отчёт по сметам')
                report_error = 'Не удалось подготовить итоговый отчёт; попробуйте открыть его повторно.'
            target = Path(result['file'])
            period = result.get('period')
            if isinstance(period, dict):
                period = period.get('title')
            manager._update(job_id, status='completed', has_results=True, progress=100,
                            progress_message='Смета сформирована', unresolved=result['unresolved'],
                            missing_codes=result['missing_codes'], estimate_warnings=len(result.get('warnings', [])),
                            unpriced=result.get('unpriced', {}),
                            report_error=report_error, period=period, files=[{'path':str(target), 'filename':target.name, 'size':target.stat().st_size}])
        except Exception as exc:
            logger.exception('Ошибка формирования сметы по типовой ВОР')
            manager._update(job_id, status='error', error=str(exc), progress_message='Ошибка формирования сметы')
    threading.Thread(target=run, daemon=True).start()
    return jsonify({'id':job_id, 'status':'processing'}), 202


@bp.route('/api/typical-vor-estimate/<job_id>/download', methods=['GET'])
def typical_vor_estimate_download(job_id):
    job = _get_manager().get(job_id)
    if not job or job.get('session_type') != 'typical_vor_estimate' or job.get('owner') != current_user.get_id():
        return jsonify({'detail': 'Задача не найдена'}), 404
    if job['status'] != 'completed' or not job.get('files'):
        return jsonify({'detail': 'Смета ещё не готова'}), 409
    return send_file(_result_download(job['files'][0]['path']), as_attachment=True, download_name='Смета_по_типовой_ВОР.xlsx')
