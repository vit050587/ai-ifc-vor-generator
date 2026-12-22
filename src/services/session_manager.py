# session_manager.py
import json
import multiprocessing
import os
import shutil
import threading
import tempfile
import time
import uuid
import re
from datetime import datetime
from typing import Dict, List, Optional, Any
from collections import Counter
import pandas as pd
from werkzeug.utils import secure_filename
from src.core.logger import setup_logger
from src.services import ifc_worker
from src.services.pdf_processor import process_pdf
from src.services.ifc_project import ADDRESS_VERSION, extract_address, session_title
from src.services.serializer import _make_glb_file
from src.services.group_excel import process_ifc_excel_ar, process_ifc_excel_mssk

from openpyxl import load_workbook

logger = setup_logger(__name__)

_IFC_SLOTS = threading.BoundedSemaphore(max(1, int(os.getenv("IFC_MAX_PARALLEL", "3"))))
_UPLOAD_BUFFER = 1024 * 1024

# Имя JSON-файла с глобальными константами, найденными в файле ПОС
# (сохраняется в корень сессии)
POS_CONSTANTS_FILENAME = "ПОС_глобальные_константы.json"

# Имя JSON-файла с глобальными константами, найденными в файле
# пояснительной записки ПЗ (сохраняется в корень сессии)
PZ_CONSTANTS_FILENAME = "ПЗ_глобальные_константы.json"

# Имя JSON-файла с ручной легендой чертежа (PDF) — сохраняется в корень
# сессии, если пользователь отключил авто-определение легенды.
LEGEND_FILENAME = "legend.json"

# Параметры разбора PDF-документов с глобальными константами (ПОС / ПЗ).
# Один и тот же пайплайн pd_parser.parse_pos_constants используется и для
# ПОС, и для пояснительной записки — отличаются только имена файлов и
# префиксы полей состояния сессии (pos_* / pz_*).
_DOC_CONSTANTS_CONFIG = {
    "pos": {
        "label": "ПОС",
        "constants_filename": POS_CONSTANTS_FILENAME,
        "saved_prefix": "pos_",
        "status_prefix": "pos",
        "thread_prefix": "POS-Processing",
    },
    "pz": {
        "label": "ПЗ",
        "constants_filename": PZ_CONSTANTS_FILENAME,
        "saved_prefix": "pz_",
        "status_prefix": "pz",
        "thread_prefix": "PZ-Processing",
    },
}

# Имена JSON/XLSX результатов разбора ВОР (ведомость объёмов работ) —
# сохраняются в корень сессии.
VOR_RESULT_JSON = "ВОР_ведомость_объемов_работ.json"
VOR_RESULT_XLSX = "ВОР_ведомость_объемов_работ.xlsx"

# Имена JSON/XLSX результатов разбора ПД (проектная документация) —
# сохраняются в корень сессии.
PD_RESULT_JSON = "ПД_характеристики_элементов.json"
PD_RESULT_XLSX = "ПД_характеристики_элементов.xlsx"

# Параметры разбора PDF-документов режима ИИ, которые разбираются модулем
# doc_pdf_parser (в отличие от ПОС/ПЗ — там извлекаются глобальные константы):
# ВОР (ведомость объёмов работ) и ПД (проектная документация). Отличаются
# только именами файлов, префиксами полей состояния (vor_* / pd_*) и функцией
# разбора/экспорта.
_DOC_PARSE_CONFIG = {
    "vor": {
        "label": "ВОР",
        "json_filename": VOR_RESULT_JSON,
        "xlsx_filename": VOR_RESULT_XLSX,
        "saved_prefix": "vor_",
        "status_prefix": "vor",
        "thread_prefix": "VOR-Parsing",
        "parser": "parse_vor",
        "xlsx_fn": "vor_to_xlsx",
    },
    "pd": {
        "label": "ПД",
        "json_filename": PD_RESULT_JSON,
        "xlsx_filename": PD_RESULT_XLSX,
        "saved_prefix": "pd_",
        "status_prefix": "pd",
        "thread_prefix": "PD-Parsing",
        "parser": "parse_pd",
        "xlsx_fn": "pd_to_xlsx",
    },
}


class _StateLock:
    def __init__(self, flush):
        self._lock = threading.RLock()
        self._local = threading.local()
        self._flush = flush

    def __enter__(self):
        self._lock.acquire()
        self._local.depth = getattr(self._local, 'depth', 0) + 1
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._local.depth -= 1
        flush = self._local.depth == 0 and getattr(self._local, 'pending', False)
        if flush:
            self._local.pending = False
        self._lock.release()
        if flush:
            self._flush()

    def defer_save(self):
        if getattr(self._local, 'depth', 0):
            self._local.pending = True
            return True
        return False


class SessionBusy(RuntimeError):
    pass


def _document_name(name, kind, label):
    from src.services.project_xml import stored_name
    extensions = (".pdf",) if kind == "vor" else (".pdf", ".xml")
    if os.path.splitext(name)[1].lower() not in extensions:
        formats = "PDF" if kind == "vor" else "PDF или XML"
        raise ValueError(f"Файл {label} должен быть в формате {formats}")
    return stored_name(name, kind)


class SessionManager:
    """Управление сессиями обработки IFC файлов"""
    
    def __init__(self, upload_folder: str, output_folder: str, sessions_file: str, perechen_xlsx: str = None, koefs_xlsx: str = None):
        self.upload_folder = os.path.abspath(upload_folder)
        self.output_folder = os.path.abspath(output_folder)
        self.sessions_file = sessions_file
        self.perechen_xlsx = perechen_xlsx
        self.koefs_xlsx = koefs_xlsx
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._state_lock = _StateLock(self._flush_sessions)
        self._save_lock = threading.Lock()
        self._reserved = set()
        self._progress_saved_at = {}
        self._glb_threads: Dict[str, threading.Thread] = {}
        self._load()
        self._encoded = {sid: self._encode(sid, session)
                         for sid, session in self._sessions.items()}
        self._pending_write = False
        self.storage_error = False
        interrupted = []
        for session in self._sessions.values():
            if session.get('source_type') == 'ifc' and self._recover_ifc(session):
                interrupted.append(session['session_id'])
            if session.get('session_type') == 'comparison' and session.get('status') in ('models_processing', 'comparing'):
                message = 'Обработка прервана перезапуском сервиса. Создайте новое сравнение.'
                session.update(status='error', error='Сервис перезапущен', progress_message=message)
                if isinstance(session.get('comparison'), dict):
                    session['comparison'].update(status='error', error='Сервис перезапущен', message=message)
                interrupted.append(session['session_id'])
            if session.get('session_type') == 'typical_vor_estimate' and session.get('status') == 'processing':
                session.update(status='error', error='Обработка прервана перезапуском сервиса',
                               progress_message='Обработка прервана; восстановите сессию и повторите расчёт' if session.get('detected') else 'Обработка прервана; загрузите ВОР заново')
                interrupted.append(session['session_id'])
        if interrupted:
            self._save(*interrupted)
        
        os.makedirs(upload_folder, exist_ok=True)
        os.makedirs(output_folder, exist_ok=True)
        os.makedirs(os.path.dirname(sessions_file) or ".", exist_ok=True)
    
    # =====================================================================
    #  БАЗОВЫЕ МЕТОДЫ (load/save/update/get/delete)
    # =====================================================================
    
    @staticmethod
    def _recover_ifc(session):
        message = 'Обработка прервана перезапуском сервиса'
        changed = False
        if session.get('status') in ('ifc_processing', 'check_model_processing', 'processing'):
            session.update(status='error', error=message, progress_message=message)
            changed = True
        check = session.get('model_check')
        if check and check['status'] == 'check_model_processing':
            check.update(status='error', error=message, progress_message=message)
            changed = True
        if session.get('glb_status') == 'creating':
            session.update(glb_status='error', glb_error=message)
            changed = True
        for run in session.get('runs') or []:
            if run.get('status') == 'processing':
                run.update(status='error', error=message)
                changed = True
            if run.get('final_json_status') == 'building':
                run.update(final_json_status='error', final_json_error=message)
                changed = True
        for prefix in ('pos', 'pz', 'vor', 'pd'):
            if session.get(f'{prefix}_status') == f'{prefix}_processing':
                session[f'{prefix}_status'] = f'{prefix}_error'
                session[f'{prefix}_error'] = session[f'{prefix}_progress_message'] = message
                changed = True
        return changed

    def _load(self) -> None:
        try:
            stream = open(self.sessions_file, encoding='utf-8')
        except FileNotFoundError:
            return
        with stream:
            data = json.load(stream)
        if not isinstance(data, dict) or any(
            not sid or sid in ('.', '..') or os.path.basename(sid) != sid
            or not isinstance(row, dict) or row.get('session_id') != sid
            for sid, row in data.items()
        ):
            raise ValueError('Некорректный реестр сессий. Проверьте sessions.json')
        self._sessions = data

    @staticmethod
    def _encode(sid, session):
        # Immutable JSON members can be shared by concurrent snapshots.
        return json.dumps({sid: session}, ensure_ascii=False, separators=(',', ':'), default=str)[1:-1].encode()

    def _save(self, *changed) -> bool:
        with self._state_lock:
            if not changed:
                self._encoded.clear()
            for sid in changed:
                self._encoded.pop(sid, None)
            self._pending_write = True
            return self._state_lock.defer_save()

    def _write_snapshot(self, snapshot):
        temp_file = f"{self.sessions_file}.tmp"
        with open(temp_file, "wb") as stream:
            stream.write(b'{')
            for index, member in enumerate(snapshot):
                if index:
                    stream.write(b',')
                stream.write(member)
            stream.write(b'}')
        os.replace(temp_file, self.sessions_file)

    def _snapshot(self):
        for sid, session in self._sessions.items():
            if sid not in self._encoded:
                self._encoded[sid] = self._encode(sid, session)
        return {sid: self._encoded[sid] for sid in self._sessions}

    def _persist(self, snapshot):
        try:
            self._write_snapshot(snapshot.values())
        except OSError:
            self.storage_error = True
            raise
        self.storage_error = False

    def _commit(self, session_id, fields=None, *, remove=()):
        """Publish critical changes only after replacing the registry on disk."""
        with self._save_lock:
            with self._state_lock:
                if session_id not in self._sessions and (not fields or fields.get('session_id') != session_id):
                    raise KeyError('Сессия не найдена')
                staged = self._snapshot()
                for sid in remove:
                    staged.pop(sid, None)
                if fields is not None:
                    staged[session_id] = self._encode(session_id, {
                        **self._sessions.get(session_id, {}), **fields})
            self._persist(staged)
            with self._state_lock:
                for sid in remove:
                    self._sessions.pop(sid, None)
                    self._encoded.pop(sid, None)
                    self._progress_saved_at.pop(sid, None)
                if fields is not None:
                    # Concurrent progress updates may have invalidated this entry.
                    self._sessions.setdefault(session_id, {}).update(fields)
                    self._encoded.pop(session_id, None)

    def _flush_sessions(self) -> bool:
        with self._save_lock:
            try:
                with self._state_lock:
                    if not self._pending_write:
                        return True
                    snapshot = self._snapshot()
                    self._pending_write = False
                self._persist(snapshot)
                return True
            except Exception as e:
                logger.error(f"Ошибка сохранения sessions.json: {e}")
                with self._state_lock:
                    self._pending_write = True
                    self._progress_saved_at.clear()
                return False

    def _update(self, session_id: str, **fields) -> None:
        with self._state_lock:
            if session_id in self._sessions:
                protected_fields = {'session_id', 'created_at', 'ifc_file_path', 'pdf_file_path'}
                fields = {k: v for k, v in fields.items() if k not in protected_fields or k not in self._sessions[session_id]}
                self._sessions[session_id].update(fields)
                self._save(session_id)
    
    def _update_progress(self, session_id: str, progress: int, message: str) -> None:
        progress = max(0, min(100, progress))
        with self._state_lock:
            if session_id in self._sessions:
                self._sessions[session_id]["progress"] = progress
                self._sessions[session_id]["progress_message"] = message
                now = time.monotonic()
                if progress == 100 or now - self._progress_saved_at.get(session_id, float('-inf')) >= 5:
                    if self._save(session_id):
                        self._progress_saved_at[session_id] = now
    
    def get(self, session_id: str) -> Optional[Dict[str, Any]]:
        if not session_id or not isinstance(session_id, str):
            return None
            
        with self._state_lock:
            s = self._sessions.get(session_id)
            if not s:
                return None
            s = dict(s)
            
            # Если есть runs, подставляем файлы текущего запуска
            current_run_id = s.get("current_run_id")
            if current_run_id:
                runs = s.get("runs", [])
                for run in runs:
                    if run.get("run_id") == current_run_id:
                        s["files"] = run.get("files", [])
                        break
            
            self._decorate_files(s)
            return s
    
    def rename(self, session_id: str, title: str):
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 200:
            raise ValueError("Название должно содержать от 1 до 200 символов")
        self._commit(session_id, dict(title=title.strip()))
        return self.get(session_id)

    def _set_project_address(self, session_id, model):
        try:
            self._update(session_id, project_address=extract_address(model), project_address_version=ADDRESS_VERSION)
        except Exception:
            logger.warning("Не удалось извлечь адрес IFC для %s", session_id, exc_info=True)

    def ensure_project_address(self, session_id):
        session = self.get(session_id)
        if not session or session.get('source_type') != 'ifc':
            return
        if session.get('project_address_version') == ADDRESS_VERSION:
            return
        if session.get('status') in ('ifc_processing', 'check_model_processing'):
            return
        path = self._get_ifc_path(session_id)
        if path:
            try:
                import ifcopenshell
                self._set_project_address(session_id, ifcopenshell.open(path))
            except Exception:
                logger.warning("Не удалось прочитать адрес старой сессии %s", session_id, exc_info=True)

    def list_sessions(self) -> List[Dict[str, Any]]:
        with self._state_lock:
            items = [dict(s) for s in self._sessions.values() if not s.get("parent_session_id")]
        
        items.sort(key=lambda s: s.get("created_at", ""), reverse=True)
        
        for s in items:
            self._decorate_files(s)
        return items
    
    def delete(self, session_id: str) -> bool:
        if not session_id or not isinstance(session_id, str):
            return False
            
        with self._state_lock:
            if session_id not in self._sessions:
                return False
            ids = {session_id}
            while True:
                children = {sid for sid, s in self._sessions.items()
                            if s.get('parent_session_id') in ids} - ids
                if not children:
                    break
                ids.update(children)
            for sid in ids:
                s = self._sessions[sid]
                if sid in self._reserved or (s.get('source_type') == 'ifc' and (
                    s.get('status') in ('ifc_processing', 'check_model_processing', 'processing')
                    or any(s.get(f'{k}_status') == f'{k}_processing' for k in ('pos', 'pz', 'pd', 'vor'))
                    or any(r.get('final_json_status') == 'building' for r in s.get('runs') or [])
                    or s.get('model_check', {}).get('status') == 'check_model_processing'
                    or s.get('glb_status') == 'creating'
                )):
                    raise SessionBusy('Дождитесь завершения обработки проекта')
            self._reserved.update(ids)
        try:
            self._commit(session_id, remove=ids)
            for sid in ids:
                for folder in (self.output_folder, self.upload_folder):
                    try:
                        shutil.rmtree(os.path.join(folder, sid))
                    except FileNotFoundError:
                        pass
                    except OSError:
                        logger.exception('Не удалось удалить каталог сессии %s', sid)
            return True
        finally:
            with self._state_lock:
                self._reserved.difference_update(ids)

    def _decorate_files(self, session: Dict[str, Any]) -> None:
        sid = session.get("session_id")
        if session.get("project_address_version", 0) < ADDRESS_VERSION:
            session["project_address"] = None
        if session.get('session_type') == 'typical_vor_estimate':
            detected = session.get('detected') or {}
            evidence = detected.get('project_evidence') or {}
            address = evidence.get('address')
            if not address and session.get('status') in ('completed', 'awaiting_input'):
                from src.services.typical_vor_documents import vor_address
                address = vor_address(os.path.join(self.output_folder, sid))
                if address and detected:
                    session['detected'] = {**detected, 'project_evidence': {**evidence, 'address': address}}
            if address:
                session['project_address'] = address['value']
                if session.get('title') == session.get('ifc_file_name'):
                    session['title'] = None
        session["title"] = session_title(session)
        
        current_run_id = session.get("current_run_id")
        if current_run_id:
            runs = session.get("runs", [])
            for run in runs:
                if run.get("run_id") == current_run_id:
                    for f in run.get("files", []):
                        if isinstance(f, dict):
                            f["download_url"] = f"/ifc-vor/api/session/{sid}/download/{f.get('filename', '')}"
        
        for f in session.get("files", []):
            if isinstance(f, dict):
                f["download_url"] = f"/ifc-vor/api/session/{sid}/download/{f.get('filename', '')}"
    
    def file_path(self, session_id: str, filename: str) -> Optional[str]:
        if not filename or '..' in filename or '/' in filename or '\\' in filename:
            return None
            
        s = self.get(session_id)
        if not s:
            return None
        
        current_run_id = s.get("current_run_id")
        if current_run_id:
            runs = s.get("runs", [])
            for run in runs:
                if run.get("run_id") == current_run_id:
                    for f in run.get("files", []):
                        if f.get("filename") == filename:
                            return f.get("path")
        
        for f in s.get("files", []) + s.get("model_check", {}).get("files", []):
            if f.get("filename") == filename:
                return f.get("path")
        return None

    def register_file(self, session_id: str, path: str, filename: Optional[str] = None) -> None:
        """Регистрирует файл результата в списке файлов сессии (для скачивания).

        Используется эндпоинтами, создающими дополнительные артефакты после
        завершения запуска (напр. сравнение ВОР заказчика и перечня работ).
        """
        if not path or not os.path.isfile(path):
            return
        name = filename or os.path.basename(path)
        with self._state_lock:
            s = self._sessions.get(session_id)
            if not s:
                return
            entry = {"path": path, "filename": name, "size": os.path.getsize(path)}
            def keep(file):
                previous = file.get('filename', '')
                return previous != name and not (name == 'Смета_по_сформированному_перечню.xlsx'
                                                and previous.startswith('Смета_периоды_') and previous.endswith('.xlsx'))
            files = [f for f in s.get("files", []) if keep(f)]
            files.append(dict(entry))
            s["files"] = files
            # Файлы текущего запуска перекрывают файлы сессии в get()/file_path(),
            # поэтому регистрируем и в запуске (иначе файл не скачивается).
            current = s.get("current_run_id")
            for run in s.get("runs", []):
                if run.get("run_id") == current:
                    run_files = [f for f in run.get("files", [])
                                 if keep(f)]
                    run_files.append(dict(entry))
                    run["files"] = run_files
                    break
            self._save(session_id)
    
    def _prepare_original_dir(self, session_dir: str) -> str:
        """Перемещает исходные файлы в original/ поддиректорию"""
        original_dir = os.path.join(session_dir, 'original')
        os.makedirs(original_dir, exist_ok=True)
        
        patterns_to_move = [
            r'^original_.*\.(ifc|pdf)$',
            r'^ДЛЯ_СМЕТЧИКА_.*\.xlsx$',
            r'^IFC_ВСЕ_ДАННЫЕ_.*\.xlsx$',
            r'^.*\.glb$',
            r'^blueprint_painted.*\.png$',
            r'^materials_colors\.md$',
        ]
        
        for f in os.listdir(session_dir):
            fpath = os.path.join(session_dir, f)
            if not os.path.isfile(fpath):
                continue
            
            should_move = any(re.match(p, f) for p in patterns_to_move)
            
            if should_move:
                dst = os.path.join(original_dir, f)
                shutil.move(fpath, dst)
                logger.info(f"Перемещён в original/: {f}")
        
        return original_dir
    
    def _get_original_excel_path(self, session_id: str) -> Optional[str]:
        """Находит путь к исходному Excel файлу в original/ директории"""
        s = self.get(session_id)
        if not s:
            return None
        
        session_dir = os.path.join(self.output_folder, session_id)
        original_dir = os.path.join(session_dir, 'original')
        
        if not os.path.exists(original_dir):
            return s.get("excel_file_path")
        
        # Приоритет: исправленный (имеет лист 'Данные')
        for f in os.listdir(original_dir):
            if 'ДЛЯ_СМЕТЧИКА' in f and 'исправленный' in f and f.endswith('.xlsx'):
                return os.path.join(original_dir, f)
        
        # Затем любой ДЛЯ_СМЕТЧИКА (кроме сокращенного)
        for f in os.listdir(original_dir):
            if 'ДЛЯ_СМЕТЧИКА' in f and 'сокращенный' not in f.lower() and f.endswith('.xlsx'):
                return os.path.join(original_dir, f)
        
        # Затем любой Excel (кроме сокращенного)
        for f in os.listdir(original_dir):
            if 'сокращенный' not in f.lower() and f.endswith('.xlsx'):
                return os.path.join(original_dir, f)
        
        # Last resort
        for f in os.listdir(original_dir):
            if f.endswith('.xlsx'):
                return os.path.join(original_dir, f)
        
        return s.get("excel_file_path")
    
    # =====================================================================
    #  ОБРАБОТКА IFC
    # =====================================================================
    
    def process_ifc(self, file, original_name: str, processing_type: str = "KR", *, additional=(), check_only=False, owner=None) -> Dict[str, Any]:
        if not file or not original_name:
            raise ValueError("Отсутствует файл или имя файла")
        
        processing_type = processing_type.upper()
        if processing_type not in ("KR", "AR", "ARCH"):
            processing_type = "KR"
        
        safe_name = secure_filename(original_name)
        if not safe_name:
            safe_name = "uploaded_file.ifc"
        
        session_id = str(uuid.uuid4())
        session_dir = os.path.join(self.output_folder, session_id)
        os.makedirs(session_dir, exist_ok=True)
        
        ifc_filename = f"original_{safe_name}"
        ifc_path = os.path.join(session_dir, ifc_filename)
        
        models = []
        if additional:
            ifc_path = os.path.join(session_dir, 'original_combined.ifc')
        try:
            for i, upload in enumerate((file, *additional), 1):
                # Only the working model should be discovered by legacy *.ifc readers.
                path = os.path.join(session_dir, f'model_{i:03d}.ifc.source') if additional else ifc_path
                upload.save(path, buffer_size=_UPLOAD_BUFFER)
                if not os.path.getsize(path):
                    raise ValueError("Ошибка сохранения файла")
                models.append(dict(path=path, name=original_name if i == 1 else upload.filename))
            original_name = ', '.join(m['name'] for m in models)
        except Exception as e:
            logger.error(f"Ошибка сохранения IFC файла: {e}")
            raise
        
        session = {
            "session_id": session_id,
            "created_at": datetime.utcnow().isoformat() + "Z",
            "source_type": "ifc",
            "status": "ifc_processing",
            "processing_type": processing_type,
            "ifc_file_name": original_name,
            "ifc_file_path": ifc_path,
            "uploaded_models": models if additional else [],
            "excel_file_name": None,
            "excel_file_path": None,
            "selected_rows": None,
            "construction_types": {},
            "construction_materials": {},
            "grouped_data": {},
            "building_height": None,
            "files": [],
            "runs": [],
            "current_run_id": None,
            "error": None,
            "progress": 0,
            "progress_message": f"Начало обработки IFC ({processing_type})...",
            "has_results": False,
        }
        
        if check_only:
            session.update(status='awaiting_input', progress_message='Ожидает запуска обработки', owner=owner)
        self._commit(session_id, session)
        if check_only:
            return self.check_project(session_id, owner)
        return self._start_ifc(session_id, ifc_path, processing_type)

    def start_checked_ifc(self, session_id, processing_type, owner):
        with self._state_lock:
            project = self._sessions.get(session_id)
            if (not project or project.get('owner') != owner or not project.get('model_check')
                    or project['status'] != 'awaiting_input' or session_id in self._reserved):
                raise ValueError('Проект недоступен или обработка уже запущена')
            if processing_type == 'ARCH' and project.get('uploaded_models'):
                raise ValueError('Для АР выберите одну модель IFC')
            project.update(status='ifc_processing', processing_type=processing_type,
                           progress_message='Начало обработки IFC')
            self._save(session_id)
        return self._start_ifc(session_id, project['ifc_file_path'], processing_type)

    def _start_ifc(self, session_id, ifc_path, processing_type):
        thread = threading.Thread(
            target=self._process_ifc_bg,
            args=(session_id, ifc_path, processing_type),
            daemon=True,
            name=f"IFC-Processing-{session_id[:8]}"
        )
        thread.start()
        
        return {
            "session_id": session_id,
            "status": "ifc_processing",
            "message": f"IFC файл принят, начата обработка ({processing_type})",
        }
    
    def _run_ifc_worker(self, session_id, ifc_path, processing_type):
        # Never fork a threaded Gunicorn worker or send the model over IPC.
        ctx = multiprocessing.get_context("spawn")
        reader, writer = ctx.Pipe(duplex=False)
        models = (self.get(session_id) or {}).get('uploaded_models')
        args = (ifc_path, processing_type, writer) + ((models,) if models else ())
        process = ctx.Process(target=ifc_worker.run, args=args,
                              name=f"IFC-{session_id[:8]}", daemon=True)
        with reader:
            with writer:
                process.start()
            try:
                while True:
                    try:
                        event, value = reader.recv()
                    except EOFError:
                        process.join()
                        raise RuntimeError(f"Процесс IFC прерван, код {process.exitcode}") from None
                    if event == 'done':
                        break
                    if event == 'error':
                        raise RuntimeError(value)
                    if event == 'progress':
                        self._update_progress(session_id, *value)
                    elif event == 'address':
                        self._update(session_id, project_address=value, project_address_version=ADDRESS_VERSION)
                    elif event == 'files':
                        with self._state_lock:
                            for name, label in value:
                                self.register_file(session_id, os.path.join(self.output_folder, session_id, name), label)
            finally:
                process.join()
                process.close()

    def _process_ifc_bg(self, session_id: str, ifc_path: str, processing_type: str = "KR") -> None:
        try:
            self._update_progress(session_id, 5, "Файл сохранён. Ожидание обработки IFC...")
            
            if not os.path.exists(ifc_path) and not (self.get(session_id) or {}).get('uploaded_models'):
                raise FileNotFoundError(f"IFC файл не найден: {ifc_path}")
            
            session_dir = os.path.join(self.output_folder, session_id)
            
            with _IFC_SLOTS:
                self._update_progress(session_id, 10, f"Обработка IFC файла ({processing_type})...")
                self._run_ifc_worker(session_id, ifc_path, processing_type)

            self._update_progress(session_id, 80, "Проверка результатов...")
            
            excel_for_smetchik = os.path.join(session_dir, 'ДЛЯ_СМЕТЧИКА_исправленный.xlsx')
            
            if not os.path.exists(excel_for_smetchik):
                excel_files = [f for f in os.listdir(session_dir) if f.endswith(('.xlsx', '.xls'))]
                if excel_files:
                    excel_for_smetchik = os.path.join(session_dir, excel_files[0])
                else:
                    raise RuntimeError("Не удалось найти созданный Excel файл")
            
            # Перемещаем исходные файлы в original/
            original_dir = self._prepare_original_dir(session_dir)
            
            # Находим Excel в original/
            excel_path = None
            for f in os.listdir(original_dir):
                if 'ДЛЯ_СМЕТЧИКА' in f and f.endswith('.xlsx'):
                    excel_path = os.path.join(original_dir, f)
                    excel_filename = f
                    break
            
            if not excel_path:
                for f in os.listdir(original_dir):
                    if f.endswith('.xlsx'):
                        excel_path = os.path.join(original_dir, f)
                        excel_filename = f
                        break
            
            if not excel_path:
                raise RuntimeError("Не удалось сохранить Excel файл")
            
            with self._state_lock:
                if session_id in self._sessions:
                    self._sessions[session_id]["excel_file_name"] = excel_filename
                    self._sessions[session_id]["excel_file_path"] = excel_path
                    self._sessions[session_id]["status"] = "ifc_processed"
                    self._sessions[session_id]["progress"] = 100
                    self._sessions[session_id]["progress_message"] = f"Обработка завершена ({processing_type}). Выберите строки."
                    self._save(session_id)

            # В фоне строим ссылки на позиции цифрового сборника
            # (position_links.json) — чтобы кликабельные иконки 📎 в группах
            # предпросмотра были доступны сразу, до «Запустить обработку».
            # Только для КР: в АР цифровой сборник не используется.
            if processing_type == "KR":
                self._start_position_links_bg(session_id)
            # Запускаем после сборки IFC и перемещения оригиналов.
            self._start_3d_model_bg(session_id)

        except Exception as e:
            import traceback
            error_msg = f"{type(e).__name__}: {str(e)}"
            logger.error(f"Ошибка обработки IFC для сессии {session_id}:\n{traceback.format_exc()}")
            self._update(session_id, status="error", error=error_msg)
    
    # =====================================================================
    #  ПРОВЕРКА ЦИМ МОДЕЛИ
    # =====================================================================

    def check_project(self, session_id, owner):
        with self._state_lock:
            project = self._sessions.get(session_id)
            if (not project or project.get('source_type') != 'ifc' or session_id in self._reserved
                    or project.get('session_type', 'processing') != 'processing'
                    or project.get('owner') not in (None, owner)):
                raise ValueError('Проект IFC недоступен')
            if project.get('model_check', {}).get('status') in ('check_model_processing', 'completed'):
                raise ValueError('Проверка уже запущена')
            models = project.get('uploaded_models') or [
                dict(path=self._get_ifc_path(session_id), name=project['ifc_file_name'])]
            if not all(m['path'] and os.path.isfile(m['path']) for m in models):
                raise ValueError('Исходные модели IFC недоступны')
            project['model_check'] = dict(status='check_model_processing', progress=0,
                                          progress_message='Начало проверки ЦИМ')
            self._save(session_id)
        return self._start_check(session_id, models)

    def process_check_model(self, files, original_names: List[str]) -> Dict[str, Any]:
        """Принять один или несколько IFC-файлов и запустить проверку ЦИМ.

        Пайплайн: для каждого файла выгружается сырой дамп IFC тем же шагом,
        что и в режиме ЦС (``IFC_исходные_параметры.json/.xlsx``), дампы
        объединяются, затем элементы проверяются по требованиям
        ``data/kr_cim_attributes_rev5.1.json`` и формируются
        ``Проверка_ЦИМ_модели.json/.xlsx`` с выводами и рекомендациями.
        """
        if not files or not original_names or len(files) != len(original_names):
            raise ValueError("Отсутствуют файлы или имена файлов")

        ifc_items = []
        for index, (file, original_name) in enumerate(
            zip(files, original_names), start=1
        ):
            extension = os.path.splitext(original_name or "")[1].lower()
            if extension != ".ifc":
                raise ValueError(
                    "Для проверки ЦИМ модели поддерживается только IFC-файл (.ifc)"
                )
            ifc_items.append({"file": file, "name": original_name, "index": index})

        session_id = str(uuid.uuid4())
        session_dir = os.path.join(self.output_folder, session_id)
        os.makedirs(session_dir, exist_ok=True)

        saved_items = []
        for item in ifc_items:
            safe_name = secure_filename(item["name"]) or f"model_{item['index']:02d}.ifc"
            ifc_path = os.path.join(session_dir, f"{item['index']:02d}_{safe_name}")
            try:
                item["file"].save(ifc_path, buffer_size=_UPLOAD_BUFFER)
                if not os.path.exists(ifc_path) or os.path.getsize(ifc_path) == 0:
                    raise ValueError("Ошибка сохранения файла")
            except Exception:
                logger.error(
                    "Ошибка сохранения IFC файла для проверки ЦИМ", exc_info=True
                )
                raise
            saved_items.append({"path": ifc_path, "name": item["name"]})

        session = {
            "session_id": session_id,
            "created_at": datetime.utcnow().isoformat() + "Z",
            "session_type": "check_model",
            "source_type": "ifc",
            "status": "check_model_processing",
            "processing_type": "KR",
            "ifc_file_name": ", ".join(item["name"] for item in saved_items),
            "ifc_file_path": saved_items[0]["path"],
            "uploaded_models": saved_items,
            "excel_file_name": None,
            "excel_file_path": None,
            "selected_rows": None,
            "construction_types": {},
            "construction_materials": {},
            "grouped_data": {},
            "building_height": None,
            "files": [],
            "runs": [],
            "current_run_id": None,
            "error": None,
            "progress": 0,
            "progress_message": "Начало проверки ЦИМ модели...",
            "has_results": False,
        }

        self._commit(session_id, session)

        return self._start_check(session_id, saved_items)

    def _start_check(self, session_id, saved_items):
        thread = threading.Thread(
            target=self._process_check_model_bg,
            args=(session_id, saved_items),
            daemon=True,
            name=f"Check-Model-{session_id[:8]}",
        )
        thread.start()

        return {
            "session_id": session_id,
            "status": "check_model_processing",
            "message": (
                f"Принято файлов: {len(saved_items)}. Проверка ЦИМ модели запущена"
            ),
        }

    def _process_check_model_bg(self, session_id: str, ifc_items: List[Dict[str, str]]) -> None:
        embedded = 'model_check' in (self.get(session_id) or {})
        session_dir = os.path.join(self.output_folder, session_id)
        files = []

        def update(**fields):
            with self._state_lock:
                session = self._sessions.get(session_id)
                if session:
                    session.get('model_check', session).update(fields)
                    if 'status' in fields:
                        self._save(session_id)

        def progress(percent, message):
            if embedded:
                update(progress=max(0, min(100, percent)), progress_message=message)
            else:
                self._update_progress(session_id, percent, message)

        def register(path, filename):
            files.append(dict(path=path, filename=filename, size=os.path.getsize(path)))

        try:
            if embedded:
                session_dir = os.path.join(session_dir, 'check_model')
                os.makedirs(session_dir, exist_ok=True)
            progress(5, "Проверка IFC файлов...")

            import ifcopenshell
            from src.services.ifc_raw_dump import (
                dump_ifc_elements_raw,
                RAW_DUMP_JSON_FILENAME,
            )
            from src.services.check_model.requirements import (
                group_by_ifc_class,
                load_requirements,
            )
            requirement_groups = group_by_ifc_class(load_requirements())
            # Для проверки ЦИМ габариты нужны и там, где QTO содержит объём и
            # площадь, но не содержит размеров сечения (балки, пластины,
            # колонны). Наследники IFC-классов добавляются явно: element.is_a()
            # в дампе возвращает конкретный класс.
            dimension_classes = set(requirement_groups) | {
                "IfcWallStandardCase",
                "IfcWallElementedCase",
                "IfcSlabStandardCase",
                "IfcSlabElementedCase",
                "IfcOpeningStandardCase",
                # Прокси-элементы могут быть сопоставлены требованиям по
                # коду МССК/наименованию (например, лестничный марш).
                "IfcBuildingElementProxy",
            }

            merged_rows: List[Dict[str, Any]] = []
            source_files: Dict[str, int] = {}
            file_class_totals: Dict[str, int] = {}

            for index, item in enumerate(ifc_items, start=1):
                ifc_path = item["path"]
                original_name = item["name"]
                if embedded and not os.path.exists(ifc_path) and len(ifc_items) == 1:
                    ifc_path = self._get_ifc_path(session_id) or ifc_path
                if not os.path.exists(ifc_path):
                    raise FileNotFoundError(f"IFC файл не найден: {ifc_path}")

                progress(5 + int(25 * (index - 1) / len(ifc_items)),
                         f"Выгрузка параметров элементов IFC: {original_name}...")
                ifc_model = ifcopenshell.open(ifc_path)
                if index == 1:
                    self._set_project_address(session_id, ifc_model)

                dump_dir = os.path.join(session_dir, f"ifc_{index:02d}")
                raw_path = dump_ifc_elements_raw(
                    ifc_path,
                    dump_dir,
                    model=ifc_model,
                    exclude_classes=(),
                    compute_dimensions=True,
                    dimension_classes=dimension_classes,
                    formwork=False,
                )

                # Количество элементов каждого IFC-класса в самом файле — для
                # отображения «проверено X из Y» в отчёте. by_type() учитывает
                # и наследников (например, IfcWallStandardCase для IfcWall).
                for ifc_class in requirement_groups:
                    try:
                        file_class_totals[ifc_class] = file_class_totals.get(
                            ifc_class, 0
                        ) + len(ifc_model.by_type(ifc_class))
                    except Exception:
                        logger.debug(
                            "Не удалось посчитать элементы класса %s",
                            ifc_class,
                            exc_info=True,
                        )

                if not raw_path or not os.path.exists(raw_path):
                    raise RuntimeError(
                        f"Не удалось выгрузить параметры элементов IFC: {original_name}"
                    )

                raw_json_path = os.path.join(dump_dir, RAW_DUMP_JSON_FILENAME)
                if not os.path.isfile(raw_json_path):
                    raise RuntimeError(
                        f"Не сформирован {RAW_DUMP_JSON_FILENAME} для {original_name} — "
                        "проверка ЦИМ невозможна"
                    )
                with open(raw_json_path, "r", encoding="utf-8") as stream:
                    rows = json.load(stream)
                # Фрагмент стены (U-образная стена, короткий переход) касается
                # явной стены — проверке сечения нужна эта отметка.
                from src.services.check_model.adjacency import mark_adjacent_walls
                try:
                    mark_adjacent_walls(ifc_model, rows)
                except Exception:
                    logger.warning("Не удалось отметить смежные стены", exc_info=True)
                del ifc_model
                for row in rows:
                    row["Файл"] = original_name
                merged_rows.extend(rows)
                source_files[original_name] = source_files.get(original_name, 0) + len(rows)

                # Дамп каждого файла доступен для скачивания под своим именем.
                stem = os.path.splitext(original_name)[0] or f"model_{index:02d}"
                register(raw_path, f"{stem}_IFC_исходные_параметры.xlsx")
                register(raw_json_path, f"{stem}_IFC_исходные_параметры.json")

            # Объединённый дамп всех файлов — вход пайплайна проверки.
            merged_json_path = os.path.join(session_dir, RAW_DUMP_JSON_FILENAME)
            with open(merged_json_path, "w", encoding="utf-8") as stream:
                json.dump(merged_rows, stream, ensure_ascii=False)
            if not embedded:
                register(merged_json_path, RAW_DUMP_JSON_FILENAME)

            progress(40, "Параметры выгружены. Определение требований ЦИМ и заполнение...")

            from src.services.check_model.pipeline import (
                CHECK_MODEL_REPORT_JSON,
                CHECK_MODEL_RESULT_JSON,
                CHECK_MODEL_RESULT_XLSX,
                run_check_model,
            )
            report = run_check_model(
                session_dir,
                progress=progress,
                class_totals=file_class_totals,
                source_files=source_files,
            )

            for filename in (
                CHECK_MODEL_RESULT_XLSX,
                CHECK_MODEL_RESULT_JSON,
                CHECK_MODEL_REPORT_JSON,
            ):
                path = os.path.join(session_dir, filename)
                if os.path.isfile(path):
                    register(path, filename)

            update(status='completed', progress=100, progress_message='Проверка ЦИМ модели завершена',
                   has_results=True, error=None, check_model_report=report, files=files)
            if len(ifc_items) == 1:
                self._start_3d_model_bg(session_id)
        except Exception as exc:
            import traceback
            error_msg = f"{type(exc).__name__}: {exc}"
            logger.error(
                "Ошибка проверки ЦИМ модели для сессии %s:\n%s",
                session_id,
                traceback.format_exc(),
            )
            update(
                status="error",
                error=error_msg,
                progress_message="Ошибка проверки ЦИМ модели",
            )

    # =====================================================================
    #  ОБРАБОТКА PDF
    # =====================================================================
    
    def process_pdf(self, file, original_name: str, processing_type: str = "KR",
                    manual_legend: dict = None) -> Dict[str, Any]:
        """
        Приём PDF-чертежа и запуск фоновой обработки.

        manual_legend — необязательная ручная легенда чертежа (словарь вида
        {"items": [{"label": "...", "image": "data:...;base64,...", ...}, ...]}).
        Если задана, авто-определение легенды не используется, а файл
        legend.json сохраняется в корне сессии. Иначе (manual_legend=None)
        пайплайн работает как раньше (авто-определение).
        """
        if not file or not original_name:
            raise ValueError("Отсутствует файл или имя файла")
        
        processing_type = processing_type.upper()
        if processing_type not in ("KR", "AR", "ARCH"):
            processing_type = "KR"
        
        safe_name = secure_filename(original_name)
        if not safe_name:
            safe_name = "uploaded_file.pdf"
        
        session_id = str(uuid.uuid4())
        session_dir = os.path.join(self.output_folder, session_id)
        os.makedirs(session_dir, exist_ok=True)
        
        pdf_filename = f"original_{safe_name}"
        pdf_path = os.path.join(session_dir, pdf_filename)
        
        try:
            file.save(pdf_path)
            if not os.path.exists(pdf_path) or os.path.getsize(pdf_path) == 0:
                raise ValueError("Ошибка сохранения файла")
        except Exception as e:
            logger.error(f"Ошибка сохранения PDF файла: {e}")
            raise
        
        session = {
            "session_id": session_id,
            "created_at": datetime.utcnow().isoformat() + "Z",
            "source_type": "pdf",
            "status": "pdf_processing",
            "processing_type": processing_type,
            "pdf_file_name": original_name,
            "pdf_file_path": pdf_path,
            "ifc_file_name": None,
            "ifc_file_path": None,
            "excel_file_name": None,
            "excel_file_path": None,
            "selected_rows": None,
            "construction_types": {},
            "construction_materials": {},
            "grouped_data": {},
            "building_height": None,
            "files": [],
            "runs": [],
            "current_run_id": None,
            "error": None,
            "progress": 0,
            "progress_message": f"Начало обработки PDF ({processing_type})...",
            "has_results": False,
            # Легенда чертежа: auto_legend=True означает авто-определение,
            # manual_legend=None — ручная легенда не задана.
            "auto_legend": manual_legend is None,
            "manual_legend": manual_legend,
        }
    
        with self._state_lock:
            self._sessions[session_id] = session
            self._save(session_id)
        
        thread = threading.Thread(
            target=self._process_pdf_bg,
            args=(session_id, pdf_path, processing_type, manual_legend),
            daemon=True,
            name=f"PDF-Processing-{session_id[:8]}"
        )
        thread.start()
        
        return {
            "session_id": session_id,
            "status": "pdf_processing",
            "message": f"PDF файл принят, начата обработка ({processing_type})",
        }
    
    def _process_pdf_bg(self, session_id: str, pdf_path: str, processing_type: str = "KR",
                        manual_legend: dict = None) -> None:
        try:
            if not os.path.exists(pdf_path):
                raise FileNotFoundError(f"PDF файл не найден: {pdf_path}")
            
            session_dir = os.path.join(self.output_folder, session_id)

            # Ручная легенда: сохраняем legend.json в корень сессии и
            # регистрируем в списке файлов. Сам пайплайн process_pdf получает
            # её отдельным аргументом (см. вызов ниже).
            if manual_legend is not None:
                legend_path = os.path.join(session_dir, LEGEND_FILENAME)
                try:
                    with open(legend_path, "w", encoding="utf-8") as fh:
                        json.dump(manual_legend, fh, ensure_ascii=False, indent=2)
                    with self._state_lock:
                        if session_id in self._sessions:
                            files = [
                                f for f in self._sessions[session_id].get("files", [])
                                if f.get("filename") != LEGEND_FILENAME
                            ]
                            files.append({
                                "path": legend_path,
                                "filename": LEGEND_FILENAME,
                                "size": os.path.getsize(legend_path),
                            })
                            self._sessions[session_id]["files"] = files
                            self._save(session_id)
                    logger.info(
                        f"Ручная легенда сохранена в {legend_path} "
                        f"(элементов: {len((manual_legend or {}).get('items', []) or [])})"
                    )
                except Exception as e:
                    logger.warning(f"Не удалось сохранить {LEGEND_FILENAME}: {e}", exc_info=True)

            self._update_progress(session_id, 20, "Извлечение элементов из чертежа...")
            result = self._process_pdf_with_progress(
                session_id, pdf_path, session_dir, manual_legend=manual_legend,
                processing_type=processing_type
            )
            
            self._update_progress(session_id, 90, "Проверка результатов...")
            
            excel_for_smetchik = result["excel_smetchik_path"]
            excel_all_data = result["excel_all_data_path"]
            
            excel_for_smetchik, excel_all_data = self._check_and_merge_sheets(
                excel_for_smetchik, excel_all_data
            )

            if not os.path.exists(excel_for_smetchik):
                raise RuntimeError("Не удалось найти созданный Excel файл")

            # Заполняем универсальный шаблон параметров подбора работ, если
            # пайплайн PDF сформировал сырой дамп параметров
            # (IFC_исходные_параметры.json). Аддитивный шаг.
            self._build_selection_parameters_templates(session_id, session_dir)
            
            original_dir = self._prepare_original_dir(session_dir)
            
            excel_path = None
            for f in os.listdir(original_dir):
                if 'ДЛЯ_СМЕТЧИКА' in f and f.endswith('.xlsx'):
                    excel_path = os.path.join(original_dir, f)
                    excel_filename = f
                    break
            
            if not excel_path:
                for f in os.listdir(original_dir):
                    if f.endswith('.xlsx'):
                        excel_path = os.path.join(original_dir, f)
                        excel_filename = f
                        break
            
            if not excel_path:
                raise RuntimeError("Не удалось найти Excel файл в original/")
            
            with self._state_lock:
                if session_id in self._sessions:
                    self._sessions[session_id]["excel_file_name"] = excel_filename
                    self._sessions[session_id]["excel_file_path"] = excel_path
                    self._sessions[session_id]["status"] = "ifc_processed"
                    self._sessions[session_id]["progress"] = 100
                    self._sessions[session_id]["progress_message"] = f"Обработка завершена ({processing_type}). Выберите строки."
                    self._save(session_id)

            # В фоне строим ссылки на позиции цифрового сборника
            # (position_links.json). Только для КР: в АР цифровой сборник
            # не используется.
            if processing_type == "KR":
                self._start_position_links_bg(session_id)

        except Exception as e:
            import traceback
            error_msg = f"{type(e).__name__}: {str(e)}"
            logger.error(f"Ошибка обработки PDF для сессии {session_id}:\n{traceback.format_exc()}")
            self._update(session_id, status="error", error=error_msg)
    
    def _check_and_merge_sheets(self, excel_for_smetchik, excel_all_data):
        def get_numbered_sheets(filepath):
            wb = load_workbook(filepath, read_only=True)
            sheet_names = wb.sheetnames
            wb.close()
            pattern = re.compile(r'^Данные_\d+$')
            return [name for name in sheet_names if pattern.match(name)]
        
        def merge_sheets_to_file(source_filepath, output_filename):
            numbered_sheets = get_numbered_sheets(source_filepath)
            if not numbered_sheets:
                return source_filepath
            all_data = []
            for sheet_name in numbered_sheets:
                df = pd.read_excel(source_filepath, sheet_name=sheet_name)
                df['Источник_лист'] = sheet_name
                all_data.append(df)
            merged_df = pd.concat(all_data, ignore_index=True)
            output_path = os.path.join(os.path.dirname(source_filepath), output_filename)
            merged_df.to_excel(output_path, sheet_name='Данные', index=False)
            return output_path
        
        return (
            merge_sheets_to_file(excel_for_smetchik, 'ДЛЯ_СМЕТЧИКА_объединенный.xlsx'),
            merge_sheets_to_file(excel_all_data, 'IFC_ВСЕ_ДАННЫЕ_объединенный.xlsx'),
        )

    def _build_selection_parameters_templates(self, session_id: str, session_dir: str) -> None:
        """Заполнение шаблона параметров подбора (Параметры_подбора_элементов.json).

        Обёртка над selection_template_builder.build_selection_parameters:
        строит файл по каждому элементу сырого дампа и регистрирует его в
        списке файлов сессии. Ошибки не прерывают обработку — файл
        вспомогательный (аддитивный шаг, на подбор работ не влияет).
        """
        try:
            # Режим «Архитектура» использует собственную копию модуля
            # (он опирается на архитектурный works_table_selector).
            proc_type = str(
                self._sessions.get(session_id, {}).get("processing_type", "KR")
            ).upper()
            if proc_type == "ARCH":
                from src.services.architecture.selection_template_builder import (
                    build_selection_parameters,
                    OUTPUT_FILENAME,
                )
            else:
                from src.services.selection_template_builder import (
                    build_selection_parameters,
                    OUTPUT_FILENAME,
                )
            output_path = build_selection_parameters(session_dir)
            if output_path and os.path.isfile(output_path):
                with self._state_lock:
                    if session_id in self._sessions:
                        files = [
                            f for f in self._sessions[session_id].get("files", [])
                            if f.get("filename") != OUTPUT_FILENAME
                        ]
                        files.append({
                            "path": output_path,
                            "filename": OUTPUT_FILENAME,
                            "size": os.path.getsize(output_path),
                        })
                        self._sessions[session_id]["files"] = files
                        self._save(session_id)
                logger.info(
                    f"Сохранён файл шаблонов параметров подбора в корень сессии: {output_path}"
                )
        except Exception as e:
            import traceback
            logger.warning(
                f"Не удалось заполнить шаблоны параметров подбора "
                f"для сессии {session_id}: {e}",
            )
            logger.debug(traceback.format_exc())

    def _update_selection_parameters_constants(self, session_id: str, session_dir: str) -> None:
        """Точечное обновление констант в Параметры_подбора_элементов.json.

        Обёртка над selection_template_builder.update_selection_parameters_constants:
        после разбора ПОС/ПЗ пересчитывает только раздел ``constants`` и
        параметры-константы элементов, не перечитывая сырой дамп и не
        пересобирая файл целиком (экономия чтения 63 МБ + записи 70 МБ).
        Ошибки не прерывают обработку — шаг вспомогательный.
        """
        try:
            proc_type = str(
                self._sessions.get(session_id, {}).get("processing_type", "KR")
            ).upper()
            if proc_type == "ARCH":
                from src.services.architecture.selection_template_builder import (
                    update_selection_parameters_constants,
                )
            else:
                from src.services.selection_template_builder import (
                    update_selection_parameters_constants,
                )
            output_path = update_selection_parameters_constants(session_dir)
            if output_path and os.path.isfile(output_path):
                logger.info(
                    f"Обновлены константы шаблона параметров подбора в корне сессии: {output_path}"
                )
        except Exception as e:
            import traceback
            logger.warning(
                f"Не удалось обновить константы шаблона параметров подбора "
                f"для сессии {session_id}: {e}",
            )
            logger.debug(traceback.format_exc())
    
    def _process_pdf_with_progress(self, session_id: str, pdf_path: str,
                                   session_dir: str, manual_legend: dict = None,
                                   processing_type: str = "KR") -> Dict[str, str]:
        last_update_time = [0]
        min_interval = 2.0
        
        def progress_callback(stage_name: str, progress_percent: int):
            import time
            current_time = time.time()
            if current_time - last_update_time[0] < min_interval and progress_percent < 100:
                return
            last_update_time[0] = current_time
            self._update_progress(session_id, progress_percent, stage_name)
        
        # manual_legend пробрасывается в сервис только если он задан —
        # чтобы не ломать вызовы, где сервис ещё не поддерживает легенду.
        extra_kwargs = {}
        if manual_legend is not None:
            extra_kwargs["manual_legend"] = manual_legend

        result = process_pdf(pdf_path, output_folder=session_dir,
                             progress_callback=progress_callback,
                             processing_type=processing_type, **extra_kwargs)
        self._update_progress(session_id, 90, "Проверка результатов...")
        return result

    # =====================================================================
    #  ФАЙЛЫ ПОС / ПЗ: ГЛОБАЛЬНЫЕ КОНСТАНТЫ ПОДБОРА РАБОТ (АР)
    # =====================================================================

    def upload_pos(self, session_id: str, file, original_name: str) -> Dict[str, Any]:
        """Приём PDF/XML-файла ПОС (проект организации строительства) для сессии.

        Файл сохраняется в папку сессии, запускается фоновый разбор глобальных
        констант (pd_parser.parse_pos_constants). Результат сохраняется в
        ПОС_глобальные_константы.json в корне сессии.
        """
        return self._upload_doc_constants(session_id, file, original_name, "pos")

    def upload_pz(self, session_id: str, file, original_name: str) -> Dict[str, Any]:
        """Приём PDF/XML-файла пояснительной записки (ПЗ) для сессии.

        Разбирается тем же пайплайном, что и ПОС (pd_parser.parse_pos_constants,
        та же LLM): из документа извлекаются глобальные константы подбора работ.
        Результат сохраняется в ПЗ_глобальные_константы.json в корне сессии.
        """
        return self._upload_doc_constants(session_id, file, original_name, "pz")

    def _upload_doc_constants(self, session_id: str, file, original_name: str,
                              doc: str) -> Dict[str, Any]:
        """Общий приём документа (ПОС/ПЗ) с глобальными константами (АР)."""
        cfg = _DOC_CONSTANTS_CONFIG[doc]
        label = cfg["label"]
        prefix = cfg["status_prefix"]
        s = self.get(session_id)
        if not s:
            raise ValueError("Сессия не найдена")
        if s.get("processing_type", "KR").upper() not in ("AR", "ARCH"):
            raise ValueError(
                f"Файл {label} поддерживается только в режимах ИИ и Архитектура"
            )
        if not file or not original_name:
            raise ValueError("Отсутствует файл или имя файла")
        safe_name = _document_name(original_name, doc, label)
        session_dir = os.path.join(self.output_folder, session_id)
        os.makedirs(session_dir, exist_ok=True)
        doc_path = os.path.join(session_dir, f"{cfg['saved_prefix']}{safe_name}")

        try:
            file.save(doc_path, buffer_size=_UPLOAD_BUFFER)
            if not os.path.exists(doc_path) or os.path.getsize(doc_path) == 0:
                raise ValueError(f"Ошибка сохранения файла {label}")
        except Exception as e:
            logger.error(f"Ошибка сохранения файла {label}: {e}")
            raise

        # Сбрасываем предыдущий результат разбора
        old_result = os.path.join(session_dir, cfg["constants_filename"])
        if os.path.exists(old_result):
            try:
                os.remove(old_result)
            except OSError:
                pass

        self._update(
            session_id,
            **{
                f"{prefix}_file_name": original_name,
                f"{prefix}_file_path": doc_path,
                f"{prefix}_status": f"{prefix}_processing",
                f"{prefix}_error": None,
                f"{prefix}_progress_message": f"Разбор файла {label}...",
            },
        )

        thread = threading.Thread(
            target=self._process_doc_constants_bg,
            args=(session_id, doc_path, original_name, doc),
            daemon=True,
            name=f"{cfg['thread_prefix']}-{session_id[:8]}",
        )
        thread.start()

        return {
            "session_id": session_id,
            "status": f"{prefix}_processing",
            "message": f"Файл {label} принят, начат разбор глобальных констант",
        }

    def _process_pos_bg(self, session_id: str, pos_path: str, original_name: str) -> None:
        """Фоновый разбор ПОС: извлечение глобальных констант и сохранение JSON."""
        self._process_doc_constants_bg(session_id, pos_path, original_name, "pos")

    def _process_pz_bg(self, session_id: str, pz_path: str, original_name: str) -> None:
        """Фоновый разбор ПЗ: извлечение глобальных констант и сохранение JSON."""
        self._process_doc_constants_bg(session_id, pz_path, original_name, "pz")

    def _process_doc_constants_bg(self, session_id: str, doc_path: str,
                                  original_name: str, doc: str) -> None:
        """Фоновый разбор документа (ПОС/ПЗ): глобальные константы → JSON."""
        cfg = _DOC_CONSTANTS_CONFIG[doc]
        label = cfg["label"]
        prefix = cfg["status_prefix"]
        try:
            from src.core.config import load_config
            from src.services import pd_parser

            app_cfg = load_config()
            parser_config = pd_parser.Config(
                llm_base_url=app_cfg.ollama_url,
                llm_model=app_cfg.documents_model,
            )

            def _progress(message: str) -> None:
                self._update(session_id, **{f"{prefix}_progress_message": message})

            result = pd_parser.parse_pos_constants(
                doc_path, use_llm=True, config=parser_config, progress=_progress,
                document_label=label,
            )
            result["file_name"] = original_name
            result["generated_at"] = datetime.utcnow().isoformat() + "Z"

            session_dir = os.path.join(self.output_folder, session_id)
            out_path = os.path.join(session_dir, cfg["constants_filename"])
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)

            # Регистрируем файл в списке файлов сессии (доступен для скачивания)
            with self._state_lock:
                if session_id in self._sessions:
                    files = [
                        f for f in self._sessions[session_id].get("files", [])
                        if f.get("filename") != cfg["constants_filename"]
                    ]
                    files.append({
                        "path": out_path,
                        "filename": cfg["constants_filename"],
                        "size": os.path.getsize(out_path),
                    })
                    self._sessions[session_id]["files"] = files
                    self._save(session_id)

            # Обновляем константы шаблона параметров подбора: в раздел constants
            # Параметры_подбора_элементов.json должны попасть константы,
            # найденные из документа (первоначальный файл строится на этапе 0,
            # до разбора документа). Пересчитываются только константы — сырой
            # дамп не перечитывается (экономия на больших сессиях).
            self._update_selection_parameters_constants(session_id, session_dir)

            detected = {
                k: v.get("value")
                for k, v in (result.get("constants") or {}).items()
                if isinstance(v, dict) and v.get("value")
            }
            found = len(detected)
            self._update(
                session_id,
                **{
                    f"{prefix}_status": f"{prefix}_completed",
                    f"{prefix}_error": None,
                    f"{prefix}_constants_detected": detected,
                    f"{prefix}_progress_message": f"Разбор {label} завершён: найдено констант - {found}",
                },
            )
            logger.info(
                f"Разбор {label} для сессии {session_id} завершён, "
                f"констант найдено: {found} -> {out_path}"
            )
        except Exception as e:
            import traceback
            error_msg = f"{type(e).__name__}: {str(e)}"
            logger.error(
                f"Ошибка разбора {label} для сессии {session_id}:\n"
                f"{traceback.format_exc()}"
            )
            self._update(
                session_id,
                **{
                    f"{prefix}_status": f"{prefix}_error",
                    f"{prefix}_error": error_msg,
                    f"{prefix}_progress_message": f"Ошибка разбора {label}: {error_msg}",
                },
            )

    # =====================================================================
    #  ФАЙЛЫ ВОР / ПД: РАЗБОР ТЕКСТА И ТАБЛИЦ (АР)
    # =====================================================================

    def upload_vor(self, session_id: str, file, original_name: str) -> Dict[str, Any]:
        """Приём PDF-файла ВОР (ведомость объёмов работ) для сессии.

        Файл сохраняется в папку сессии, запускается фоновый разбор
        (doc_pdf_parser.parse_vor): извлекаются группы элементов, их объёмы и
        единицы измерения. Результаты — ВОР_ведомость_объемов_работ.json/.xlsx
        в корне сессии.
        """
        return self._upload_parsed_doc(session_id, file, original_name, "vor")

    def upload_pd(self, session_id: str, file, original_name: str) -> Dict[str, Any]:
        """Приём PDF/XML-файла ПД (проектная документация) для сессии.

        Разбирается только текстовая часть (графические/альбомные страницы
        пропускаются): извлекаются характеристики элементов (класс бетона,
        прочность, пластичность, морозостойкость, водонепроницаемость).
        Результаты — ПД_характеристики_элементов.json/.xlsx в корне сессии.
        """
        return self._upload_parsed_doc(session_id, file, original_name, "pd")

    def _upload_parsed_doc(self, session_id: str, file, original_name: str,
                           doc: str) -> Dict[str, Any]:
        """Общий приём документа ВОР/ПД (АР) с фоновым разбором текста/таблиц."""
        cfg = _DOC_PARSE_CONFIG[doc]
        label = cfg["label"]
        prefix = cfg["status_prefix"]
        s = self.get(session_id)
        if not s:
            raise ValueError("Сессия не найдена")
        if s.get("processing_type", "KR").upper() not in ("AR", "ARCH"):
            raise ValueError(
                f"Файл {label} поддерживается только в режимах ИИ и Архитектура"
            )
        if not file or not original_name:
            raise ValueError("Отсутствует файл или имя файла")
        safe_name = _document_name(original_name, doc, label)
        session_dir = os.path.join(self.output_folder, session_id)
        os.makedirs(session_dir, exist_ok=True)
        doc_path = os.path.join(session_dir, f"{cfg['saved_prefix']}{safe_name}")

        try:
            file.save(doc_path, buffer_size=_UPLOAD_BUFFER)
            if not os.path.exists(doc_path) or os.path.getsize(doc_path) == 0:
                raise ValueError(f"Ошибка сохранения файла {label}")
        except Exception as e:
            logger.error(f"Ошибка сохранения файла {label}: {e}")
            raise

        # Сбрасываем предыдущие результаты разбора
        for filename in (cfg["json_filename"], cfg["xlsx_filename"]):
            old_result = os.path.join(session_dir, filename)
            if os.path.exists(old_result):
                try:
                    os.remove(old_result)
                except OSError:
                    pass

        self._update(
            session_id,
            **{
                f"{prefix}_file_name": original_name,
                f"{prefix}_file_path": doc_path,
                f"{prefix}_status": f"{prefix}_processing",
                f"{prefix}_error": None,
                f"{prefix}_count": None,
                f"{prefix}_progress_message": f"Разбор файла {label}...",
            },
        )

        thread = threading.Thread(
            target=self._process_parsed_doc_bg,
            args=(session_id, doc_path, original_name, doc),
            daemon=True,
            name=f"{cfg['thread_prefix']}-{session_id[:8]}",
        )
        thread.start()

        return {
            "session_id": session_id,
            "status": f"{prefix}_processing",
            "message": f"Файл {label} принят, начат разбор",
        }

    def _process_parsed_doc_bg(self, session_id: str, doc_path: str,
                               original_name: str, doc: str) -> None:
        """Фоновый разбор ВОР/ПД: текст/таблицы → JSON и XLSX в сессии."""
        cfg = _DOC_PARSE_CONFIG[doc]
        label = cfg["label"]
        prefix = cfg["status_prefix"]
        try:
            from src.core.config import load_config
            from src.services import doc_pdf_parser
            from src.services import pd_parser

            app_cfg = load_config()
            parser_config = pd_parser.Config(
                llm_base_url=app_cfg.ollama_url,
                llm_model=app_cfg.documents_model,
            )

            def _progress(message: str) -> None:
                self._update(session_id, **{f"{prefix}_progress_message": message})

            parse_fn = getattr(doc_pdf_parser, cfg["parser"])
            result = parse_fn(
                doc_path, use_llm=True, config=parser_config, progress=_progress,
            )
            result["file_name"] = original_name
            result["generated_at"] = datetime.utcnow().isoformat() + "Z"

            session_dir = os.path.join(self.output_folder, session_id)
            out_json = os.path.join(session_dir, cfg["json_filename"])
            with open(out_json, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)

            out_xlsx = os.path.join(session_dir, cfg["xlsx_filename"])
            getattr(doc_pdf_parser, cfg["xlsx_fn"])(result.get("items") or [], out_xlsx)

            # Регистрируем оба файла в списке файлов сессии (доступны для скачивания)
            with self._state_lock:
                if session_id in self._sessions:
                    files = [
                        f for f in self._sessions[session_id].get("files", [])
                        if f.get("filename") not in (cfg["json_filename"], cfg["xlsx_filename"])
                    ]
                    for path in (out_json, out_xlsx):
                        if os.path.exists(path):
                            files.append({
                                "path": path,
                                "filename": os.path.basename(path),
                                "size": os.path.getsize(path),
                            })
                    self._sessions[session_id]["files"] = files
                    self._save(session_id)

            count = len(result.get("items") or [])
            self._update(
                session_id,
                **{
                    f"{prefix}_status": f"{prefix}_completed",
                    f"{prefix}_error": None,
                    f"{prefix}_count": count,
                    f"{prefix}_progress_message": f"Разбор {label} завершён: извлечено записей - {count}",
                },
            )
            logger.info(
                f"Разбор {label} для сессии {session_id} завершён, "
                f"записей: {count} -> {out_json}"
            )
        except Exception as e:
            import traceback
            error_msg = f"{type(e).__name__}: {str(e)}"
            logger.error(
                f"Ошибка разбора {label} для сессии {session_id}:\n"
                f"{traceback.format_exc()}"
            )
            self._update(
                session_id,
                **{
                    f"{prefix}_status": f"{prefix}_error",
                    f"{prefix}_error": error_msg,
                    f"{prefix}_progress_message": f"Ошибка разбора {label}: {error_msg}",
                },
            )

    # =====================================================================
    #  ССЫЛКИ НА ПОЗИЦИИ ЦИФРОВОГО СБОРНИКА (position_links.json)
    # =====================================================================

    def _start_position_links_bg(self, session_id: str, building_height=None) -> None:
        """Запускает фоновое построение ссылок на позиции сборника.

        Ссылки (position_links.json) нужны фронтенду для кликабельных
        иконок 📎 в заголовках групп предпросмотра. Ошибки не влияют
        на статус сессии — только логируются.

        building_height — высота здания, м (None — из записи сессии,
        затем из файлов сессии); влияет на отбор позиций (позиции без
        работ для этой высоты не получают ссылку).
        """
        # Не запускаем параллельную пересборку для той же сессии:
        # предыдущий поток ещё пишет position_links.json — дождёмся его
        # (следующее изменение высоты запустит пересборку заново)
        thread = getattr(self, "_position_links_thread", None)
        if thread is not None and thread.is_alive():
            logger.info(
                f"position_links: пересборка для сессии {session_id} "
                f"отложена — предыдущая ещё выполняется"
            )
            return
        thread = threading.Thread(
            target=self._build_position_links_bg,
            args=(session_id, building_height),
            daemon=True,
            name=f"PositionLinks-{session_id[:8]}",
        )
        self._position_links_thread = thread
        try:
            thread.start()
        except Exception as exc:
            logger.warning(
                f"Не удалось запустить построение ссылок позиций для "
                f"сессии {session_id}: {exc}"
            )

    def _build_position_links_bg(self, session_id: str, building_height=None) -> None:
        try:
            from src.services.position_links import build_position_links

            session_dir = os.path.join(self.output_folder, session_id)
            if not os.path.isdir(session_dir):
                return

            elements_path = os.path.join(session_dir, "ifc_elements_output.json")
            if not os.path.isfile(elements_path):
                logger.info(
                    f"position_links: в сессии {session_id} нет "
                    f"ifc_elements_output.json — построение ссылок пропущено"
                )
                return

            # Высота здания: явная → из записи сессии (filter_height) →
            # из файлов сессии (внутри build_position_links)
            if building_height is None:
                s = self.get(session_id) or {}
                building_height = s.get("building_height")

            build_position_links(session_dir, building_height=building_height)
        except Exception as exc:
            logger.warning(
                f"Ошибка построения ссылок позиций для сессии {session_id}: {exc}"
            )
    
    # =====================================================================
    #  ЗАПУСКИ (runs)
    # =====================================================================

    def _load_material_layer_map(self, session_id: str) -> Dict[str, str]:
        """Загружает карту GlobalId → строка материалов элемента.

        Источник — JSON-дамп сырых параметров IFC (IFC_исходные_параметры.json)
        в корне сессии. При отсуствии JSON читает XLSX-дамп (`IFC_исходные_параметры.xlsx`).
        Используется для группировки элементов в режиме АР по главному материалу.

        В ЦС/ARCH значение строится прежней extract_material_value: слои,
        затем пары MGE_MaterialCode/MGE_Material. Только в ИИ используется
        extract_material_value_ai с уточнением железобетона по свойствам
        конкретного элемента, в том числе для ранее созданных сессий.
        """
        from src.services.ifc_raw_dump import RAW_DUMP_JSON_FILENAME, RAW_DUMP_FILENAME
        from src.services.materials_lookup import (
            extract_material_value, extract_material_value_ai,
        )

        session = self.get(session_id) or {}
        is_ai = str(session.get('processing_type', 'KR')).upper() in ('AR', 'AI')
        extractor = extract_material_value_ai if is_ai else extract_material_value
        session_dir = os.path.join(self.output_folder, session_id)
        json_path = os.path.join(session_dir, RAW_DUMP_JSON_FILENAME)
        xlsx_path = os.path.join(session_dir, RAW_DUMP_FILENAME)

        rows = None
        has_material_col = False

        if os.path.isfile(json_path):
            try:
                with open(json_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, list) and data:
                    has_material_col = any(
                        "IfcMaterialLayer::Name" in str(k) for k in data[0].keys()
                    )
                    rows = data
            except Exception as exc:
                logger.warning(f"Не удалось прочитать JSON-дамп материалов {json_path}: {exc}")
                rows = None

        if rows is None and os.path.isfile(xlsx_path):
            try:
                df_dump = pd.read_excel(xlsx_path)
                has_material_col = any(
                    "IfcMaterialLayer::Name" in str(c) for c in df_dump.columns
                )
                rows = df_dump.to_dict("records")
            except Exception as exc:
                logger.warning(f"Не удалось прочитать XLSX-дамп материалов {xlsx_path}: {exc}")
                rows = None

        if not rows:
            return {}

        # Если нет ни IfcMaterialLayer::Name, ни MGE-колонок — карта бесполезна.
        has_any_source = has_material_col or any(
            "MGE_Material" in str(k) for k in rows[0].keys()
        )
        if not has_any_source and not is_ai:
            return {}

        material_map = {}
        for row in rows:
            gid = row.get("GlobalId")
            if gid is None:
                continue
            material_map[str(gid)] = extractor(row)
        logger.info(f"Карта материалов: {len(material_map)} элементов")
        return material_map

    def _apply_material_code_overrides(self, df_filtered,
                                       overrides_by_pos: Dict[int, str]) -> None:
        """Проставляет уточнённый пользователем полный МССК-код материала в DataFrame.

        Заменяет в строках `filtered_elements`:
          * колонку «Материал» — на имя группы материала из справочника
            (напр. «Железобетон сборный» вместо неполного «Железобетон»);
          * код материала в «Свойство::IfcMaterialLayer::Name» — на полный
            (напр. «(СТ 00 15)» → «(СТ 00 15 01)»).

        Без этого признак «сборный/монолитный» терялся: из `filtered_elements`
        строится и подбор таблиц (`works_table_selector`), и подбор работ по
        перечню (`perechen_pipeline`), и сборный ж/б обрабатывался как монолитный.
        """
        from src.services.materials_lookup import build_materials_lookup

        lookup, _ = build_materials_lookup()
        mat_col = "Материал" if "Материал" in df_filtered.columns else None
        layer_cols = [c for c in df_filtered.columns if "IfcMaterialLayer::Name" in str(c)]

        for pos, full_code in overrides_by_pos.items():
            if pos not in df_filtered.index:
                continue
            code = str(full_code).strip()
            info = lookup.get(code)
            if mat_col and info:
                df_filtered.at[pos, mat_col] = info["name"]
            for col in layer_cols:
                val = df_filtered.at[pos, col]
                if isinstance(val, str) and val.strip():
                    df_filtered.at[pos, col] = re.sub(r"\(СТ\s*[\d\s]+\)", f"({code})", val)
        logger.info(
            f"Уточнённый материал проставлен в filtered_elements: "
            f"{len(overrides_by_pos)} строк"
        )

    @staticmethod
    def _failed_ifc_run(s):
        if not s or s.get('source_type') != 'ifc' or s.get('status') != 'error':
            return None
        return next((r for r in s.get('runs') or [] if r.get('run_id') == s.get('current_run_id')
                     and r.get('status') == 'error' and r.get('selected_rows')), None)

    @staticmethod
    def interrupted_run(s):
        run = SessionManager._failed_ifc_run(s)
        return run if run and run.get('error') == 'Обработка прервана перезапуском сервиса' else None

    def resume_run(self, session_id):
        with self._state_lock:
            if session_id in self._reserved:
                raise SessionBusy('Проект занят')
            self._reserved.add(session_id)
        try:
            s = self.get(session_id)
            previous = self.interrupted_run(s)
            if not previous:
                raise SessionBusy('Нет прерванного запуска IFC')
            run = dict(previous, status='processing', error=None)
            number = run['run_number']
            folder = os.path.join(self.output_folder, session_id, f'run_{number:03d}')
            path = self._get_original_excel_path(session_id) or s.get('excel_file_path')
            if not path or not os.path.isfile(path) or not os.path.isdir(folder):
                raise ValueError('Не найден исходный Excel или каталог запуска')
            stage = s.get('progress', 0)
            checkpoint = None
            if run['processing_type'] == 'AR' and stage >= 75:
                from src.services.works_table_selector import WORKS_TABLES_JSON_FILENAME
                from src.services.works_fetcher import WORKS_JSON_FILENAME
                paths = [os.path.join(folder, f) for f in (WORKS_TABLES_JSON_FILENAME, WORKS_JSON_FILENAME,
                                                         'filtered_elements.xlsx', 'filtered_elements_grouped_AR.json')]
                if all(os.path.isfile(f) and os.path.getsize(f) for f in paths):
                    checkpoint = paths[0]
            excel = os.path.join(folder, os.path.basename(path))
            if not checkpoint:
                shutil.copy2(path, excel)
            worker = threading.Thread(target=self._run_processing_pipeline_in_run, daemon=True,
                args=(session_id, run['run_id'], number, folder, excel, run['selected_rows'],
                      run.get('construction_types'), run.get('construction_materials'), run.get('building_height'),
                      run['processing_type'], run.get('global_constants'), run.get('material_code_overrides')),
                kwargs={'checkpoint': checkpoint, 'resume_stage': stage})
            runs = [run if r is previous else r for r in s['runs']]
            self._commit(session_id, dict(status='processing', runs=runs, error=None,
                         progress=stage if checkpoint else 0, progress_message=f'Возобновление запуска {number}'))
            try:
                worker.start()
            except Exception:
                self._commit(session_id, {k:s.get(k) for k in ('status','runs','error','progress','progress_message')})
                raise
        finally:
            with self._state_lock:
                self._reserved.discard(session_id)

    def new_run(self, session_id: str, row_indices: List[int], *args, **kwargs):
        with self._state_lock:
            if session_id in self._reserved:
                raise SessionBusy('Проект занят')
            self._reserved.add(session_id)
        try:
            return self._start_run(session_id, row_indices, *args, **kwargs)
        finally:
            with self._state_lock:
                self._reserved.discard(session_id)

    def _start_run(self, session_id: str, row_indices: List[int],
                construction_types: Dict[int, str] = None,
                construction_materials: Dict[int, str] = None,
                building_height: float = None, 
                grouped_data: Dict[str, Any] = None,
                processing_type: str = "KR",
                global_constants: Dict[str, str] = None,
                floor_height: float = None,
                material_code_overrides: Dict[int, str] = None,
                project_conditions: Dict[str, Any] = None,
                period: Optional[dict] = None) -> Dict[str, Any]:
        
        s = self.get(session_id)
        if not s:
            raise KeyError("Сессия не найдена")
        
        processing_type = processing_type.upper()
        if processing_type not in ("KR", "AR", "ARCH"):
            processing_type = "KR"
        
        if s["status"] not in ("ifc_processed", "selecting_rows", "completed") and not self._failed_ifc_run(s):
            raise SessionBusy(f"Неверный статус сессии: {s['status']}")
        
        if not row_indices:
            raise ValueError("Необходимо выбрать хотя бы одну строку")
        
        row_indices = [int(i) for i in row_indices if isinstance(i, (int, float)) and i >= 0]
        if not row_indices:
            raise ValueError("Некорректные индексы строк")
        
        excel_path = self._get_original_excel_path(session_id)
        
        if not excel_path or not os.path.exists(excel_path):
            logger.warning(f"original/ не найден, использую excel_file_path из сессии")
            excel_path = s.get("excel_file_path")
        
        if not excel_path or not os.path.exists(excel_path):
            raise RuntimeError(f"Исходный Excel файл не найден")
        
        logger.info(f"Новый запуск: сессия={session_id}, Excel={excel_path}, строк={len(row_indices)}, тип={processing_type}")
        
        run_id = str(uuid.uuid4())
        period = {k: (s if period is None else period).get(k) for k in ('tsn_period_index', 'tsn_addition')}
        runs = s.get('runs') or []
        run_number = max((r.get('run_number', 0) for r in runs), default=0) + 1
        session_dir = os.path.join(self.output_folder, session_id)
        run_dir = os.path.join(session_dir, f'run_{run_number:03d}')
        while os.path.exists(run_dir):
            run_number += 1
            run_dir = os.path.join(session_dir, f'run_{run_number:03d}')
        os.makedirs(run_dir, exist_ok=False)
        try:
            run_excel_path = self._prepare_run_files(s, session_dir, run_dir, excel_path, project_conditions)
            run = {
                **period,
                "run_id": run_id,
                "run_number": run_number,
                "processing_type": processing_type,
                "status": "processing",
                "selected_rows": row_indices,
                "construction_types": construction_types or {},
                "construction_materials": construction_materials or {},
                "building_height": building_height,
                "floor_height": floor_height,
                "grouped_data": grouped_data or {},
                "global_constants": global_constants or {},
                "material_code_overrides": material_code_overrides or {},
                "files": [],
                "created_at": datetime.utcnow().isoformat() + "Z",
                "final_json_status": None,
                "final_json_error": None,
                "final_json_processing_type": None,
            }

            self._commit(session_id, dict(
                current_run_id=run_id, runs=[*runs, run], status="processing",
                progress=0, error=None, **period,
                progress_message=f"Запуск {run_number} ({processing_type}): выбрано {len(row_indices)} строк"
            ))
        except Exception:
            shutil.rmtree(run_dir, ignore_errors=True)
            raise

        thread = threading.Thread(
            target=self._run_processing_pipeline_in_run,
            args=(session_id, run_id, run_number, run_dir, run_excel_path,
                row_indices, construction_types or {}, construction_materials or {},
                building_height, processing_type, global_constants or {},
                material_code_overrides or {}),
            daemon=True,
            name=f"Pipeline-Run{run_number}-{session_id[:8]}"
        )
        try:
            thread.start()
        except Exception as exc:
            with self._state_lock:
                run.update(status='error', error=str(exc))
                self._update(session_id, status=s['status'], error=str(exc),
                             current_run_id=s.get('current_run_id'),
                             **{k: s.get(k) for k in period})
            raise

        return {
            "session_id": session_id,
            "run_id": run_id,
            "run_number": run_number,
            "processing_type": processing_type,
            "status": "processing",
            "selected_rows": len(row_indices),
            "message": f"Запуск {run_number} ({processing_type}): выбрано {len(row_indices)} строк, начата обработка"
        }

    @staticmethod
    def _prepare_run_files(s, session_dir, run_dir, excel_path, project_conditions):
        if project_conditions is not None:
            with open(os.path.join(run_dir, "Параметры_проекта_ВОР.json"), "w", encoding="utf-8") as stream:
                json.dump(project_conditions, stream, ensure_ascii=False)
        
        run_excel_name = os.path.basename(excel_path)
        run_excel_path = os.path.join(run_dir, run_excel_name)
        shutil.copy2(excel_path, run_excel_path)
        
        # Копируем IFC_ВСЕ_ДАННЫЕ и GLB
        # Примечание: IFC_ВСЕ_ДАННЫЕ_исправленный.xlsx может отсутствовать
        # (write_full_data=False в zero_step для экономии времени).
        # В этом случае Дерево_проекта.xlsx не будет сформировано — это нормально.
        original_dir = os.path.join(session_dir, 'original')
        search_dir = original_dir if os.path.exists(original_dir) else session_dir
        
        for f in os.listdir(search_dir):
            if 'IFC_ВСЕ_ДАННЫЕ' in f and f.endswith('.xlsx'):
                shutil.copy2(os.path.join(search_dir, f), os.path.join(run_dir, f))
                break
        
        for f in os.listdir(search_dir):
            if f.endswith('.glb'):
                shutil.copy2(os.path.join(search_dir, f), os.path.join(run_dir, f))
                break
        
        for f in os.listdir(search_dir):
            if 'сокращенный' in f.lower() and f.endswith('.xlsx'):
                shutil.copy2(os.path.join(search_dir, f), os.path.join(run_dir, f))
                break
        
        # Preserve the height actually used by the drawing calculator.
        if s.get("source_type") == "pdf":
            from .drawing_provenance import FILENAME as drawing_context_file
            for directory in (search_dir, session_dir):
                context_path = os.path.join(directory, drawing_context_file)
                if os.path.isfile(context_path):
                    shutil.copy2(context_path, os.path.join(run_dir, drawing_context_file))
                    break

        return run_excel_path

    def switch_run(self, session_id: str, run_id: str) -> Dict[str, Any]:
        s = self.get(session_id)
        if not s:
            raise KeyError("Сессия не найдена")
        
        runs = s.get('runs', [])
        target_run = next((r for r in runs if r.get('run_id') == run_id), None)
        
        if not target_run:
            raise ValueError(f"Запуск {run_id} не найден")
        
        self._commit(session_id, dict(current_run_id=run_id))
        
        return {
            "session_id": session_id,
            "run_id": run_id,
            "run_number": target_run.get('run_number'),
            "processing_type": target_run.get('processing_type', 'KR'),
            "status": target_run.get('status'),
            "files": target_run.get('files', []),
            "building_height": target_run.get('building_height'),
            "floor_height": target_run.get('floor_height'),
        }
    
    def get_run(self, session_id: str, run_id: str) -> Optional[Dict[str, Any]]:
        s = self.get(session_id)
        if not s:
            return None
        runs = s.get('runs', [])
        for run in runs:
            if run.get('run_id') == run_id:
                return dict(run)
        return None
    
    def list_runs(self, session_id: str) -> List[Dict[str, Any]]:
        s = self.get(session_id)
        if not s:
            return []
        return s.get('runs', [])
    
    def select_rows(self, session_id: str, row_indices: List[int], 
                    all_rows: bool = False, row_types: Dict[int, str] = None,
                    row_materials: Dict[int, str] = None,
                    building_height: float = None, grouped_data: Dict[str, Any] = None,
                    processing_type: str = "KR",
                    global_constants: Dict[str, str] = None,
                    floor_height: float = None,
                    material_code_overrides: Dict[int, str] = None,
                    project_conditions: Dict[str, Any] = None,
                    period: Optional[dict] = None) -> Dict[str, Any]:
        s = self.get(session_id)
        if not s:
            raise KeyError("Сессия не найдена")
        
        if s["status"] not in ("ifc_processed", "selecting_rows") and not self._failed_ifc_run(s):
            raise SessionBusy(f"Неверный статус сессии: {s['status']}")
        
        if not all_rows and not row_indices:
            raise ValueError("Необходимо выбрать хотя бы одну строку")
        
        if not all_rows:
            row_indices = [int(i) for i in row_indices if isinstance(i, (int, float)) and i >= 0]
            if not row_indices:
                raise ValueError("Некорректные индексы строк")
        
        if all_rows:
            excel_path = self._get_original_excel_path(session_id)
            if not excel_path or not os.path.exists(excel_path):
                raise RuntimeError("Excel файл не найден")
            try:
                with pd.ExcelFile(excel_path) as workbook:
                    sheet = 'Данные' if 'Данные' in workbook.sheet_names else workbook.sheet_names[0]
                    df = pd.read_excel(workbook, sheet_name=sheet)
                if df.empty:
                    raise ValueError('В таблице «Данные» нет элементов для обработки. Для IFC проверьте коды МССК: текущий фильтр оставляет только коды, начинающиеся с «ЭЛ».')
                row_indices = list(range(len(df)))
            except Exception as e:
                raise RuntimeError(f"Ошибка чтения Excel файла: {str(e)}")
        
        return self.new_run(
            session_id, row_indices, 
            row_types or {}, row_materials or {},
            building_height, grouped_data or {},
            processing_type, global_constants or {},
            floor_height, material_code_overrides or {}, project_conditions, period
        )
    
    def _run_processing_pipeline_in_run(self, session_id: str, run_id: str, 
                                         run_number: int, run_dir: str,
                                         excel_path: str, row_indices: List[int],
                                         construction_types: Dict[int, str],
                                         construction_materials: Dict[int, str],
                                         building_height: float = None,
                                         processing_type: str = "KR",
                                         global_constants: Dict[str, str] = None,
                                         material_code_overrides: Dict[int, str] = None,
                                         checkpoint=None, resume_stage=0) -> None:
        processing_type = processing_type.upper()
        if processing_type not in ("KR", "AR", "ARCH"):
            processing_type = "KR"

        with self._state_lock:
            session = self._sessions.get(session_id, {})
            run_config = next((r for r in session.get('runs', []) if r.get('run_id') == run_id), {})
            period_index = run_config.get('tsn_period_index', session.get('tsn_period_index'))
            period_addition = run_config.get('tsn_addition', session.get('tsn_addition'))

        def prepare(excel_path, row_indices, global_constants):
            
            logger.info(f"Запуск пайплайна: run={run_number}, тип={processing_type}")
            
            # Применяем материалы
            if construction_materials:
                try:
                    wb = load_workbook(excel_path)
                    ws = wb['Данные']
                    
                    material_col = None
                    for col_idx, cell in enumerate(ws[1], 1):
                        if cell.value == 'Материал':
                            material_col = col_idx
                            break
                    
                    if material_col:
                        updated_count = 0
                        for row_idx in range(2, ws.max_row + 1):
                            data_idx = row_idx - 2
                            if str(data_idx) in construction_materials:
                                material = construction_materials[str(data_idx)]
                                if material and material != '-':
                                    ws.cell(row=row_idx, column=material_col).value = material
                                    updated_count += 1
                        
                        if updated_count > 0:
                            wb.save(excel_path)
                            logger.info(f"Excel обновлён: {updated_count} материалов изменено")
                    
                    wb.close()
                    
                    with open(os.path.join(run_dir, 'materials.json'), 'w', encoding='utf-8') as f:
                        json.dump(construction_materials, f, ensure_ascii=False, indent=2)
                except Exception as e:
                    logger.error(f"Ошибка при применении материалов к Excel: {e}")
            
            # Фильтрация
            self._update_progress(session_id, 5, f"Запуск {run_number}: Фильтрация элементов...")
            
            df_original = pd.read_excel(excel_path, sheet_name='Данные')
            unique_indices = sorted(set(row_indices))
            df_filtered = df_original.iloc[unique_indices].reset_index(drop=True)

            # Подмешиваем колонку с материалами
            if processing_type in ("AR", "KR", "ARCH"):
                try:
                    mat_map = self._load_material_layer_map(session_id)
                    if mat_map and 'GlobalId' in df_filtered.columns:
                        df_filtered['Свойство::IfcMaterialLayer::Name'] = (
                            df_filtered['GlobalId'].astype(str).map(mat_map).fillna('')
                        )
                        if processing_type == 'AR':
                            from .materials_lookup import resolve_material_group_with_code
                            for idx, material_value in df_filtered[
                                    'Свойство::IfcMaterialLayer::Name'].items():
                                name, _, code = resolve_material_group_with_code(material_value)
                                if code in ('СТ 00 15 01', 'СТ 00 15 02'):
                                    df_filtered.at[idx, 'Материал'] = name
                except Exception as e:
                    logger.warning(f"Не удалось подмешать материалы слоёв ({processing_type}): {e}", exc_info=True)

            # Уточнение неполных МССК-кодов материала, выбранное пользователем
            # в превью (напр. «СТ 00 15» — «Железобетон» → «СТ 00 15 01»/
            # «СТ 00 15 02» — сборный/монолитный). Карта приходит по исходным
            # индексам строк Excel; пересчитываем её в позиции отфильтрованного
            # DataFrame (df_filtered) — именно так индексирует строки группировка.
            material_code_overrides_by_pos: Dict[int, str] = {}
            if material_code_overrides:
                orig_to_pos = {orig: pos for pos, orig in enumerate(unique_indices)}
                for key, value in material_code_overrides.items():
                    try:
                        orig = int(key)
                    except (TypeError, ValueError):
                        continue
                    pos = orig_to_pos.get(orig)
                    if pos is not None and value and str(value).strip():
                        material_code_overrides_by_pos[pos] = str(value).strip()
                logger.info(
                    f"Уточнения МССК-кодов материала: {len(material_code_overrides_by_pos)} строк"
                )

            # Уточнённый материал применяем не только к группировке, но и к
            # самому filtered_elements.xlsx: из него строится подбор таблиц
            # (works_table_selector) и подбор работ по перечню (perechen_pipeline).
            # Без этого признак «сборный/монолитный» (напр. «Железобетон сборный»
            # вместо неполного «Железобетон») терялся, и сборный ж/б подбирался
            # как монолитный.
            if material_code_overrides_by_pos:
                self._apply_material_code_overrides(df_filtered, material_code_overrides_by_pos)

            # Old sessions may have cached element tables without work elevations.
            # Read only height evidence from their original IFC; retain quantities.
            try:
                from .work_height import enrich_frame
                df_filtered = enrich_frame(df_filtered, self._get_ifc_path(session_id))
            except Exception as exc:
                logger.warning('Не удалось дополнить отметки из IFC: %s', exc)

            filtered_path = os.path.join(run_dir, 'filtered_elements.xlsx')
            with pd.ExcelWriter(filtered_path, engine='openpyxl') as writer:
                df_filtered.to_excel(writer, sheet_name='Данные', index=False)
            
            logger.info(f"Отфильтровано {len(df_filtered)} элементов из {len(df_original)}")
            
            # Группировка (разная для КР и АР)
            self._update_progress(session_id, 10, f"Запуск {run_number}: Группировка элементов ({processing_type})...")
            
            if processing_type == "ARCH":
                # Режим «Архитектура»: группировка по правилам АР
                # собственной копией group_excel из пакета architecture.
                from src.services.architecture.group_excel import (
                    process_ifc_excel_ar as process_ifc_excel_arch,
                )
                group_result = process_ifc_excel_arch(
                    filtered_path, run_dir,
                    material_code_overrides=material_code_overrides_by_pos)
            elif processing_type == "AR":
                group_result = process_ifc_excel_ar(
                    filtered_path, run_dir,
                    material_code_overrides=material_code_overrides_by_pos)
            else:
                group_result = process_ifc_excel_mssk(
                    filtered_path, run_dir,
                    material_code_overrides=material_code_overrides_by_pos)
            
            # Кешируем дерево проекта в original/
            session_dir = os.path.join(self.output_folder, session_id)
            original_dir = os.path.join(session_dir, 'original')
            all_data_path = None
            
            if os.path.exists(original_dir):
                for f in os.listdir(original_dir):
                    if 'IFC_ВСЕ_ДАННЫЕ' in f and f.endswith('.xlsx'):
                        all_data_path = os.path.join(original_dir, f)
                        break
            
            if all_data_path and os.path.exists(all_data_path):
                os.makedirs(original_dir, exist_ok=True)
                
                if processing_type == "ARCH":
                    from src.services.architecture.group_excel import (
                        process_ifc_excel_ar as process_ifc_excel_arch,
                    )
                    all_project_tree = process_ifc_excel_arch(all_data_path, original_dir)
                elif processing_type == "AR":
                    all_project_tree = process_ifc_excel_ar(all_data_path, original_dir)
                else:
                    all_project_tree = process_ifc_excel_mssk(all_data_path, original_dir)
                
                whole_tree_src = all_project_tree['excel']
                whole_tree_dst = os.path.join(run_dir, 'Дерево_проекта.xlsx')
                if os.path.exists(whole_tree_src):
                    shutil.copy2(whole_tree_src, whole_tree_dst)
                    logger.info(f"Дерево проекта скопировано из кеша в {whole_tree_dst}")
            
            tree_excel_src = group_result['excel']
            tree_excel_dst = os.path.join(run_dir, 'Дерево_проекта_выбранные_элементы.xlsx')
            if os.path.exists(tree_excel_src) and tree_excel_src != tree_excel_dst:
                if os.path.exists(tree_excel_dst):
                    os.remove(tree_excel_dst)
                os.rename(tree_excel_src, tree_excel_dst)
            
            # Загружаем JSON с группами
            with open(group_result['json'], 'r', encoding='utf-8') as f:
                groups = json.load(f)
            
            # Собираем листовые группы
            self._update_progress(session_id, 15, f"Запуск {run_number}: Формирование групп для сметчика...")
            
            def collect_leaf_groups(groups_list, result=None, path=None):
                if result is None:
                    result = []
                if path is None:
                    path = []
                for group in groups_list:
                    current_path = path + [group.get('name', '')]
                    if group.get('children') and len(group['children']) > 0:
                        collect_leaf_groups(group['children'], result, current_path)
                    else:
                        group['path'] = current_path
                        result.append(group)
                return result
            
            leaf_groups = collect_leaf_groups(groups)
            
            smetchik_rows = []
            for group in leaf_groups:
                first_element = dict(group.get('first_element', {}))
                row_data = first_element.copy()
                
                row_data['Объём_NetVolume_м3_grouped'] = group.get('total_volume', 0)
                row_data['Количество_в_группе_grouped'] = group.get('count', 1)
                
                for area_name, area_value in group.get('total_areas', {}).items():
                    key = area_name if area_name.endswith('_grouped') else f'{area_name}_grouped'
                    row_data[key] = area_value
                
                row_data['Название_группы'] = group.get('name', '')
                row_data['Уровень_группы'] = group.get('level', 0)
                row_data['Индексы_элементов'] = ', '.join(str(i + 1) for i in group.get('indices', []))
                
                smetchik_rows.append(row_data)
            
            df_smetchik = pd.DataFrame(smetchik_rows)
            smetchik_path = os.path.join(run_dir, 'ДЛЯ_СМЕТЧИКА_сгруппированный.xlsx')
            
            grouped_cols = [c for c in df_smetchik.columns if c.endswith('_grouped')]
            info_cols = ['Название_группы', 'Уровень_группы', 'Индексы_элементов']
            other_cols = [c for c in df_smetchik.columns if c not in grouped_cols and c not in info_cols]
            
            for col in info_cols + grouped_cols:
                if col not in df_smetchik.columns:
                    df_smetchik[col] = ''
            
            existing_other = [c for c in other_cols if c in df_smetchik.columns]
            existing_grouped = [c for c in grouped_cols if c in df_smetchik.columns]
            existing_info = [c for c in info_cols if c in df_smetchik.columns]
            df_smetchik = df_smetchik[existing_other + existing_grouped + existing_info]
            
            with pd.ExcelWriter(smetchik_path, engine='openpyxl') as writer:
                df_smetchik.to_excel(writer, sheet_name='Данные', index=False)
            
            # Определяем часть здания для каждой группы
            new_construction_types = {}
            for i, group in enumerate(leaf_groups):
                indices = group.get('indices', [])
                parts_in_group = []
                for idx in indices:
                    part = construction_types.get(str(idx), construction_types.get(idx, None))
                    if part:
                        parts_in_group.append(part)
                
                if parts_in_group:
                    part_counts = Counter(parts_in_group)
                    new_construction_types[str(i)] = part_counts.most_common(1)[0][0]
                else:
                    new_construction_types[str(i)] = 'Надземная'
            
            with open(os.path.join(run_dir, 'building_parts.json'), 'w', encoding='utf-8') as f:
                json.dump(new_construction_types, f, ensure_ascii=False, indent=2)
            
            # Обновляем пути для этапов
            excel_path = smetchik_path
            row_indices = list(range(len(df_smetchik)))

            # ---- Подбор работ ----
            # КР: работы подбираются через API справочника ТСН —
            # группы выбранных элементов (в формате ifc_raw_elements_grouped.json)
            # отправляются POST-запросом на эндпоинт, из ответа формируется
            # финальный перечень работ (этапы 1-4 не выполняются).
            # АР: сохраняется прежний пайплайн LLM (этапы 1-4).
            if processing_type == "KR":
                from src.services.ifc_reference_builder import (
                    build_reference_output,
                    split_leaf_groups_by_part,
                    split_leaf_groups_by_name,
                )
                from src.services.api_works_lookup import (
                    fetch_works_from_api,
                    build_final_works_from_api,
                )

                self._update_progress(
                    session_id, 20,
                    f"Запуск {run_number}: Подготовка групп элементов для API подбора работ..."
                )

                # Разделение смешанных групп по частям здания
                # (надземная/подземная/цокольная): в группе могут быть
                # элементы разных частей здания, а параметры запроса к API
                # берутся по первому элементу группы. Каждая часть
                # отправляется отдельным запросом со своим объёмом
                # (сумма объёмов подгрупп = объём исходной группы).
                elements_rows = pd.read_excel(
                    filtered_path, sheet_name='Данные'
                ).to_dict('records')
                api_leaf_groups = split_leaf_groups_by_part(leaf_groups, elements_rows)

                # Разделение групп по типу элемента (имя без № экземпляра) —
                # группировка итогового перечня КР приводится к виду режима ИИ
                # (perechen_pipeline): элементы одного типоразмера образуют
                # отдельную группу, поэтому «Кол-во», объёмы и работы считаются
                # по конкретному типоразмеру, а не по геометрическому диапазону
                # целиком. Сумма показателей подгрупп равна показателям
                # исходной группы (объёмы не меняются).
                api_leaf_groups = split_leaf_groups_by_name(api_leaf_groups, elements_rows)

                # Преобразуем листовые группы в формат ifc_raw_elements_grouped.json
                api_groups = build_reference_output(api_leaf_groups, groups)
                if not api_groups:
                    raise RuntimeError(
                        "Не удалось сформировать группы элементов для API подбора работ"
                    )

                # Сохраняем группы выбранных элементов как JSON
                api_request_path = os.path.join(run_dir, 'selected_elements_grouped.json')
                with open(api_request_path, 'w', encoding='utf-8') as f:
                    json.dump(api_groups, f, ensure_ascii=False, indent=2)
                logger.info(
                    f"Сохранены группы выбранных элементов: {api_request_path} "
                    f"({len(api_groups)} групп)"
                )

                self._update_progress(
                    session_id, 40,
                    f"Запуск {run_number}: Запрос работ к API справочника ТСН..."
                )
                api_results = fetch_works_from_api(api_groups, building_height)

                self._update_progress(
                    session_id, 80,
                    f"Запуск {run_number}: Формирование финального перечня работ..."
                )
                build_final_works_from_api(api_results, run_dir)
                if period_index is not None:
                    from src.services.works_fetcher import prepare_estimate_period
                    prepare_estimate_period(run_dir, session_dir, period_index)

                self._update_progress(session_id, 95, f"Запуск {run_number}: Сохранение результатов...")
            else:
                # АР / Архитектура: подбор таблиц работ по алгоритму
                # data/algorithm.md (детерминированный подбор сборников/таблиц
                # ГЭСН/ТСН-2001 по типу элемента, МССК, материалу и константам
                # проекта). Режим «Архитектура» использует собственные копии
                # модулей из src/services/architecture.
                mode_label = "АРХ" if processing_type == "ARCH" else "АР"
                if processing_type == "ARCH":
                    from src.services.architecture.works_table_selector import (
                        build_works_tables_json,
                        WORKS_TABLES_JSON_FILENAME,
                    )
                else:
                    from src.services.works_table_selector import (
                        build_works_tables_json,
                        WORKS_TABLES_JSON_FILENAME,
                    )

                self._update_progress(
                    session_id, 30,
                    f"Запуск {run_number}: Подбор таблиц работ по алгоритму ({mode_label})..."
                )

                raw_dump_json = os.path.join(session_dir, 'IFC_исходные_параметры.json')

                # Этажность здания (building_storeys_type): если не задана в UI —
                # подставляем из файлов сессии (IFC_глобальные_константы.json,
                # fallback — Excel полной модели; zero_step.detect_storeys_type_from_session).
                # Влияет на выбор таблиц Сб. 7 (одноэтажные vs многоэтажные здания).
                if not (global_constants or {}).get("building_storeys_type"):
                    try:
                        if processing_type == "ARCH":
                            from src.services.architecture.zero_step import (
                                detect_storeys_type_from_session,
                            )
                        else:
                            from src.services.zero_step import detect_storeys_type_from_session

                        storeys_type = detect_storeys_type_from_session(session_dir)
                        if storeys_type:
                            global_constants = dict(global_constants or {})
                            global_constants["building_storeys_type"] = storeys_type
                            logger.info(
                                f"Этажность здания подставлена из сессии: {storeys_type}"
                            )
                    except Exception as exc:
                        logger.warning(f"Не удалось определить этажность здания: {exc}")

                # Всё по очереди: подбор ждёт, пока ИИ дочитает документы (ВОР, ПД, ПОС/ПЗ)
                import time as _wt
                def _docs_busy():
                    s_ = self._sessions.get(session_id, {})
                    busy = [f"{lab} — {s_.get(k + '_progress_message') or 'чтение…'}"
                            for k, lab in (("vor", "ВОР"), ("pd", "ПД"), ("pos", "ПОС"), ("pz", "ПЗ"))
                            if str(s_.get(k + "_status") or "").endswith("processing")]
                    try:
                        from src import routes as _rt
                        if session_id in getattr(_rt, "_PD_RUNNING", set()):
                            busy.append("ПОС/ПЗ — полный разбор")
                    except Exception:
                        pass
                    return busy
                _w0 = _wt.time()
                while _wt.time() - _w0 < 3600:
                    _b = _docs_busy()
                    if not _b:
                        break
                    self._update_progress(session_id, 74, f"Запуск {run_number}: Ждём, пока ИИ дочитает документы: " + "; ".join(_b))
                    _wt.sleep(3)
                if _docs_busy():
                    raise TimeoutError("Документы не разобраны за час; повторите подбор после завершения чтения")

                works_json_path = os.path.join(run_dir, WORKS_TABLES_JSON_FILENAME)
                build_works_tables_json(
                    excel_path=filtered_path,
                    output_path=works_json_path,
                    global_constants=global_constants or {},
                    raw_dump_json_path=raw_dump_json if os.path.isfile(raw_dump_json) else None,
                )

                # АР: получение работ из цифрового сборника (larix) по шифрам
                # подобранных таблиц: актуальный период ТСН → period.json
                # (корень сессии), работы таблиц → Подобранные_работы.json
                # (в папку запуска run_<NNN>/).
                self._update_progress(
                    session_id, 60,
                    f"Запуск {run_number}: Получение работ из цифрового сборника (АР)..."
                )
                works_fetch_error = None
                try:
                    if processing_type == "ARCH":
                        from src.services.architecture.works_fetcher import (
                            fetch_and_save_works,
                        )
                    else:
                        from src.services.works_fetcher import fetch_and_save_works

                    fetch_and_save_works(works_json_path, session_dir, run_dir, **({'period_index': period_index} if period_index is not None else {}))
                except Exception as exc:
                    # The local selector may continue without this API; the
                    # digital-collection selector requires its output below.
                    works_fetch_error = str(exc)
                    logger.error(
                        f"Не удалось получить работы из цифрового сборника: {exc}",
                        exc_info=True,
                    )

                return works_json_path, works_fetch_error

        try:
            session_dir = os.path.join(self.output_folder, session_id)
            prepared = (checkpoint, None) if checkpoint else prepare(excel_path, row_indices, global_constants)
            finished = checkpoint and resume_stage >= 95 and all(
                os.path.isfile(os.path.join(run_dir, 'Финальный_перечень_работ.' + ext))
                for ext in ('json', 'xlsx'))
            if processing_type in ('AR', 'ARCH') and not finished:
                works_json_path, works_fetch_error = prepared
                # АР: финальный подбор подходящих работ через LLM —
                # для каждой группы элементов из работ-кандидатов цифрового
                # сборника (Подобранные_работы.json) LLM выбирает нужные
                # работы → Финальный_перечень_работ.json/.xlsx
                # (в папке запуска run_<NNN>/).
                self._update_progress(
                    session_id, 75,
                    f"Запуск {run_number}: Подбор подходящих работ через LLM (АР)..."
                )
                try:
                    if processing_type == "ARCH":
                        from src.services.architecture.works_fetcher import (
                            WORKS_JSON_FILENAME,
                        )
                        from src.services.architecture.works_final_selector import (
                            FINAL_WORKS_JSON_FILENAME,
                            FINAL_WORKS_XLSX_FILENAME,
                            select_final_works,
                        )
                    else:
                        from src.services.works_fetcher import WORKS_JSON_FILENAME
                        from src.services.works_final_selector import (
                            FINAL_WORKS_JSON_FILENAME,
                            FINAL_WORKS_XLSX_FILENAME,
                            select_final_works,
                        )

                    works_fetcher_path = os.path.join(run_dir, WORKS_JSON_FILENAME)
                    final_json_path = os.path.join(run_dir, FINAL_WORKS_JSON_FILENAME)
                    final_xlsx_path = os.path.join(run_dir, FINAL_WORKS_XLSX_FILENAME)
                    # Удаляем результаты прошлой попытки (при повторном запуске
                    # в той же папке), чтобы не отдавать устаревшие файлы
                    for stale_path in (final_json_path, final_xlsx_path):
                        if os.path.isfile(stale_path):
                            os.remove(stale_path)

                    if processing_type != "ARCH" and os.getenv("WORKS_SELECTOR", "llm").strip().lower() == "perechen":
                        # Подбор по перечню сметчиков (data/perechen_kr.xlsx) +
                        # локальная LLM (perechen_kb) вместо works_final_selector:
                        # Финальный_перечень_работ.json/.xlsx + analytic.json.
                        from src.services.perechen_pipeline import build_final_from_perechen
                        build_final_from_perechen(
                            kr_session=self.get(session_id),
                            tables_json_path=works_json_path,
                            run_dir=run_dir,
                            progress=lambda m, f=None: self._update_progress(
                                session_id, 75 + int(18 * (f or 0)), f"Запуск {run_number}: {m}"),
                        )
                    else:
                        if not os.path.isfile(works_fetcher_path):
                            reason = works_fetch_error or 'Для выбранных элементов не получены расценки ТСН'
                            raise RuntimeError(f'Не удалось получить работы из цифрового сборника: {reason}')
                        select_final_works(
                            **({"kr_session": self.get(session_id)} if processing_type == "AR" else {}),
                            tables_json_path=works_json_path,
                            works_json_path=works_fetcher_path,
                            run_dir=run_dir,
                            **({'progress': lambda i, total: self._update_progress(
                                session_id, 75 + 19*i//total,
                                f"Запуск {run_number}: Подбор работ, группа {i+1} из {total}" if i < total else
                                (f"Запуск {run_number}: Проверка коэффициентов АР и формирование перечня" if processing_type == 'ARCH' else
                                f"Запуск {run_number}: Сохранение результатов. Расчёт объёмов и формирование Excel и JSON")
                            )} if processing_type in ('AR', 'ARCH') else {}),
                        )
                    missing = [os.path.basename(path) for path in (final_json_path, final_xlsx_path)
                               if not os.path.isfile(path) or os.path.getsize(path) == 0]
                    if missing:
                        raise RuntimeError('Подбор не создал обязательные результаты: ' + ', '.join(missing))
                except TimeoutError:
                    raise
                except Exception as exc:
                    raise RuntimeError(f'Финальный перечень работ не сформирован: {exc}') from exc


                self._update_progress(session_id, 95, f"Запуск {run_number}: Сохранение результатов...")
            
            result_name = 'ОБЩИЙ_Финальный_перечень_работ.xlsx' if processing_type == 'KR' else 'Финальный_перечень_работ.xlsx'
            self.register_file(session_id, os.path.join(run_dir, result_name))

            # =====================================================================
            #  АВТОМАТИЧЕСКАЯ СБОРКА ФИНАЛЬНОГО JSON (ДО сбора файлов)
            # =====================================================================
            self._update_progress(session_id, 97, f"Запуск {run_number}: Сборка финального JSON ({processing_type})...")
            
            ifc_file_name = self._sessions.get(session_id, {}).get("ifc_file_name", "")
            if not ifc_file_name:
                ifc_file_name = self._sessions.get(session_id, {}).get("pdf_file_name", "source.pdf")
            
            try:
                if processing_type == "ARCH":
                    # Режим «Архитектура»: собственный сборщик JSON
                    # (ARBuilder + код дисциплины ARCH → final_result_ARCH.json).
                    from src.services.architecture.ifc_json_builder import (
                        build_final_json,
                    )
                else:
                    from src.services.ifc_json_builder import build_final_json
                
                output_filename = f"final_result_{processing_type}.json"
                result = build_final_json(
                    input_folder=run_dir,
                    source_file=ifc_file_name,
                    discipline=processing_type,
                    output_filename=output_filename
                )
                logger.info(f"Финальный JSON сформирован: {output_filename}")
                    
            except Exception as e:
                logger.error(f"Ошибка при сборке финального JSON: {e}", exc_info=True)
            
            # Separate estimate export: source quantities and current-price totals are immutable.
            estimate_warning = ''
            try:
                from src.services.estimate_export import build as build_estimate
                self._update_progress(session_id, 98, f"Запуск {run_number}: Сметная форма и проверка коэффициентов...")
                import time
                last_progress = [0.0]
                def estimate_progress(index, total, code):
                    now = time.monotonic()
                    if now - last_progress[0] >= 15:
                        last_progress[0] = now
                        self._update_progress(session_id, 98, f"Запуск {run_number}: Сметная форма и проверка коэффициентов: строка {index + 1} из {total}, {code}")
                session = self.get(session_id) or {}
                if session.get('source_type') == 'ifc':
                    from pathlib import Path
                    from src.services.typical_vor_documents import detect
                    from src.services.estimate_conditions import apply_conditions
                    documents = {k: session[k + '_file_path'] for k in ('pos', 'pz', 'pd')
                                 if session.get(k + '_file_path') and Path(session[k + '_file_path']).is_file()}
                    if documents:
                        path = Path(run_dir) / 'Параметры_проекта_ВОР.json'
                        params = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
                        found = detect(Path(session_dir) / 'model.ifc', documents, session_dir, analyze_conditions=True)
                        explicit = [k for k, v in params.items() if v and k not in params.get('sources', {})]
                        apply_conditions(params, found['project_evidence'], explicit)
                        path.write_text(json.dumps(params, ensure_ascii=False), encoding='utf-8')
                    from src.services.estimate_export import build_periods
                    estimate = build_periods(
                        run_dir, period_index, addition=period_addition, project_name=ifc_file_name,
                        project_address=session.get('project_address') or '', document_paths=documents,
                        progress=lambda step, total, message: self._update_progress(session_id, 99, message))
                else:
                    estimate = build_estimate(run_dir, project_name=ifc_file_name,
                                              project_address=session.get('project_address') or '', progress=estimate_progress)
                if estimate['warnings']:
                    logger.warning("Сметная форма: %s предупреждений", len(estimate['warnings']))
            except Exception as exc:
                estimate_warning = '. Не удалось сформировать смету за оба периода' if period_index is not None and session.get('source_type') == 'ifc' else '. Не удалось сформировать смету'
                logger.error("Не удалось сформировать сметную форму: %s", exc, exc_info=True)

            # =====================================================================
            #  ТЕПЕРЬ СОБИРАЕМ ФИНАЛЬНЫЕ ФАЙЛЫ (включая final_result_*.json)
            # =====================================================================
            final_files = []
            skip_patterns = {'filtered_elements.xlsx', 'building_parts.json', 'materials.json'}
            # JSON с подбором таблиц работ (АР) сохраняется в итоговые файлы
            allowed_json = {
                'Подобранные_таблицы_работ.json', 'Подобранные_работы.json',
                'Финальный_перечень_работ.json',
            }
            # Финальный перечень работ АР (JSON + XLSX, works_final_selector)
            allowed_final_works = {
                'Финальный_перечень_работ.json', 'Финальный_перечень_работ.xlsx',
            }
            
            for f in os.listdir(run_dir):
                fpath = os.path.join(run_dir, f)
                if os.path.isfile(fpath):
                    if f in skip_patterns:
                        continue
                    # Исключаем промежуточные JSON, но оставляем final_result_*.json,
                    # selected_elements_grouped.json и Подобранные_таблицы_работ.json
                    if f.endswith('.json') and not f.startswith('final_result_') \
                            and f != 'selected_elements_grouped.json' and f not in allowed_json:
                        continue
                    if f.startswith('Нормализованные_данные_элемента_') or f.endswith('.ifc'):
                        continue
                    if any(f.startswith(p) for p in ['Промежуточные_работы_', 'height', 'Финальный', 'Все_найденные']) \
                            and f not in allowed_json and f not in allowed_final_works:
                        continue
                    
                    final_files.append({
                        "path": fpath,
                        "filename": f,
                        "size": os.path.getsize(fpath)
                    })
            
            final_files.sort(key=lambda x: x['filename'])

            # Для КР: включаем группы выбранных элементов
            if processing_type == "KR":
                api_request_path = os.path.join(run_dir, 'selected_elements_grouped.json')
                if os.path.isfile(api_request_path):
                    # Проверяем, не добавлен ли уже этот файл
                    if not any(f['path'] == api_request_path for f in final_files):
                        final_files.append({
                            "path": api_request_path,
                            "filename": "группы выбранных элементов.json",
                            "size": os.path.getsize(api_request_path),
                        })
            
            # Добавляем справочные JSON из корня сессии (только КР:
            # в АР цифровой сборник не используется и справочники не строятся)
            if processing_type == "KR":
                for src_name, display_name in [
                    ("ifc_elements_output.json", "все элементы.json"),
                    ("ifc_raw_elements_grouped.json", "группы элементов.json"),
                ]:
                    src_path = os.path.join(session_dir, src_name)
                    if os.path.isfile(src_path):
                        final_files.append({
                            "path": src_path,
                            "filename": display_name,
                            "size": os.path.getsize(src_path),
                        })

            # Включаем файлы с исходными параметрами
            from src.services.ifc_raw_dump import RAW_DUMP_FILENAME, RAW_DUMP_JSON_FILENAME
            for dump_name in (RAW_DUMP_FILENAME, RAW_DUMP_JSON_FILENAME):
                raw_dump_path = os.path.join(session_dir, dump_name)
                if os.path.isfile(raw_dump_path):
                    final_files.append({
                        "path": raw_dump_path,
                        "filename": dump_name,
                        "size": os.path.getsize(raw_dump_path),
                    })

            # АР / Архитектура: период ТСН из цифрового сборника (larix) —
            # общий для запусков, хранится в корне сессии;
            # Подобранные_работы.json пишется в run_<NNN>/ и попадает в
            # итоговые файлы через allowed_json выше
            if processing_type in ("AR", "ARCH"):
                from src.services.works_fetcher import PERIOD_JSON_FILENAME
                ar_path = os.path.join(session_dir, PERIOD_JSON_FILENAME)
                if os.path.isfile(ar_path):
                    final_files.append({
                        "path": ar_path,
                        "filename": PERIOD_JSON_FILENAME,
                        "size": os.path.getsize(ar_path),
                    })

                # АР: в итоговую выдачу запуска входит только финальная таблица
                # работ (структура как в КР: шифры, объёмы, стоимость, ИТОГО);
                # остальные артефакты (Подобранные_таблицы_работ.json,
                # Подобранные_работы.json, Финальный_перечень_работ.json,
                # final_result_AR.json и промежуточные файлы) остаются в
                # run_<NNN>/ на диске (доступны для отладки), но не отдаются
                # как результаты запуска
                ar_final_files = {
                    'Финальный_перечень_работ.xlsx',
                    'Смета_по_сформированному_перечню.xlsx',
                    # Сравнение работ/объёмов ВОР заказчика и перечня (если ВОР загружен)
                    'Сравнение_ВОР_и_перечня.xlsx',
                }
                final_files = [f for f in final_files if f['filename'] in ar_final_files]

            # КР: в итоговую выдачу запуска входит только финальный
            # перечень работ (ОБЩИЙ_Финальный_перечень_работ.xlsx);
            # остальные артефакты (final_result_KR.json,
            # selected_elements_grouped.json, ДЛЯ_СМЕТЧИКА_*.xlsx,
            # Дерево_проекта_*.xlsx, справочные JSON, IFC_исходные_параметры.*)
            # остаются в run_<NNN>/ и корне сессии на диске (доступны для
            # отладки), но не отдаются как результаты запуска
            if processing_type == "KR":
                kr_final_files = {
                    'ОБЩИЙ_Финальный_перечень_работ.xlsx',
                    'Смета_по_сформированному_перечню.xlsx',
                }
                final_files = [f for f in final_files if f['filename'] in kr_final_files]

            estimate_ready = not estimate_warning
            # Publish the prepared VORs with this run, even if the user switches runs.
            from .vor_generation import typical_fill
            session = dict(self.get(session_id) or {}, processing_type=processing_type)
            if typical_fill.can_prepare(run_dir, session):
                self._update_progress(session_id, 99, 'Разложение типовых ВОР и формирование итогового отчёта')
                try:
                    comparison, _ = typical_fill.prepare(run_dir, session)
                    for item in [*comparison['source_files'], comparison]:
                        path = item['file']
                        final_files.append(dict(path=path, filename=os.path.basename(path), size=os.path.getsize(path)))
                except Exception:
                    logger.exception('Не удалось подготовить типовые ВОР для запуска %s', run_id)
                    estimate_warning += '. Не удалось подготовить отчёт по типовым ВОР'

            customer_path = session.get('customer_estimate_path')
            if estimate_ready and customer_path:
                self._update_progress(session_id, 99, 'Сравнение смет и формирование итогового отчёта')
                try:
                    from .estimate_comparison import interactive_report
                    interactive_report(run_dir, customer_path, session.get('customer_estimate_name'))
                except Exception:
                    logger.exception('Не удалось подготовить отчёт по сметам для запуска %s', run_id)
                    estimate_warning += '. Не удалось подготовить отчёт по сметам'

            # Обновляем run
            with self._state_lock:
                if session_id in self._sessions:
                    runs = self._sessions[session_id].get('runs', [])
                    for run in runs:
                        if run['run_id'] == run_id:
                            run['status'] = 'completed'
                            run['files'] = final_files
                            run['building_height'] = building_height
                            run['final_json_status'] = 'completed'
                            run['final_json_processing_type'] = processing_type
                            break
                    
                    self._sessions[session_id]['runs'] = runs
                    self._sessions[session_id]['status'] = 'completed'
                    self._sessions[session_id]['error'] = None
                    self._sessions[session_id]['has_results'] = True
                    self._sessions[session_id]['progress'] = 100
                    self._sessions[session_id]['progress_message'] = f"Запуск {run_number} ({processing_type}) завершён{estimate_warning}"
                    self._save(session_id)
            
        except Exception as e:
            import traceback
            error_msg = f"{type(e).__name__}: {str(e)}"
            logger.error(f"Ошибка пайплайна для запуска {run_id}:\n{traceback.format_exc()}")
            
            with self._state_lock:
                if session_id in self._sessions:
                    runs = self._sessions[session_id].get('runs', [])
                    for run in runs:
                        if run['run_id'] == run_id:
                            run['status'] = 'error'
                            run['error'] = error_msg
                            break
                    self._sessions[session_id]['runs'] = runs
                    self._sessions[session_id]['status'] = 'error'
                    self._sessions[session_id]['error'] = error_msg
                    self._sessions[session_id]['progress_message'] = f'Запуск {run_number}: {error_msg}'
                    self._save(session_id)
    
    # =====================================================================
    #  СБОРКА ФИНАЛЬНОГО JSON (по номеру запуска)
    # =====================================================================

    def _find_run_by_number(self, session_id: str, run_number: int) -> Optional[Dict[str, Any]]:
        """
        Находит запуск по его номеру.
        
        Args:
            session_id: ID сессии
            run_number: Номер запуска (1, 2, 3, ...)
            
        Returns:
            Словарь с данными запуска или None
        """
        s = self.get(session_id)
        if not s:
            return None
        
        for run in s.get('runs', []):
            if run.get('run_number') == run_number:
                return run
        
        return None
    
    def _get_run_dir_by_number(self, session_id: str, run_number: int) -> str:
        """
        Возвращает путь к директории запуска по номеру.
        
        Args:
            session_id: ID сессии
            run_number: Номер запуска (1, 2, 3, ...)
            
        Returns:
            Путь к директории запуска
        """
        session_dir = os.path.join(self.output_folder, session_id)
        return os.path.join(session_dir, f'run_{run_number:03d}')
    
    def build_final_json_by_number(self, session_id: str, run_number: int, processing_type: str = "KR") -> Dict[str, Any]:
        """
        Запуск сборки финального JSON по номеру запуска.
        
        Args:
            session_id: ID сессии
            run_number: Номер запуска (1, 2, 3, ...)
            processing_type: "KR" или "AR"
            
        Returns:
            Dict с информацией о запущенной сборке
        """
        s = self.get(session_id)
        if not s:
            raise KeyError("Сессия не найдена")
        
        # Находим запуск по номеру
        target_run = self._find_run_by_number(session_id, run_number)
        if not target_run:
            raise ValueError(f"Запуск с номером {run_number} не найден")
        
        if target_run.get('status') != 'completed':
            raise RuntimeError(f"Запуск {run_number} ещё не завершён (статус: {target_run.get('status')})")
        
        processing_type = processing_type.upper()
        if processing_type not in ("KR", "AR", "ARCH"):
            processing_type = "KR"
        
        # Определяем директорию запуска
        run_dir = self._get_run_dir_by_number(session_id, run_number)
        
        if not os.path.isdir(run_dir):
            raise RuntimeError(f"Директория запуска не найдена: {run_dir}")
        
        # Исходный IFC-файл
        ifc_file_name = s.get("ifc_file_name", "")
        if not ifc_file_name:
            ifc_file_name = s.get("pdf_file_name", "source.pdf")
        
        run_id = target_run.get('run_id')
        
        # Обновляем статус запуска
        with self._state_lock:
            if session_id in self._sessions:
                runs = self._sessions[session_id].get('runs', [])
                for run in runs:
                    if run.get('run_number') == run_number:
                        run['final_json_status'] = 'building'
                        run['final_json_error'] = None
                        run['final_json_processing_type'] = processing_type
                        break
                self._sessions[session_id]['runs'] = runs
                self._save(session_id)
        
        # Запускаем сборку в фоне
        thread = threading.Thread(
            target=self._build_final_json_bg,
            args=(session_id, run_id, run_dir, ifc_file_name, processing_type),
            daemon=True,
            name=f"FinalJSON-{processing_type}-{session_id[:8]}-Run{run_number}"
        )
        thread.start()
        
        return {
            "session_id": session_id,
            "run_id": run_id,
            "run_number": run_number,
            "status": "building",
            "processing_type": processing_type,
            "message": f"Сборка финального JSON ({processing_type}) для запуска {run_number} запущена"
        }
    
    def get_final_json_status_by_number(self, session_id: str, run_number: int) -> Dict[str, Any]:
        """
        Получение статуса сборки финального JSON по номеру запуска.
        
        Args:
            session_id: ID сессии
            run_number: Номер запуска (1, 2, 3, ...)
            
        Returns:
            Dict со статусом сборки
        """
        s = self.get(session_id)
        if not s:
            raise KeyError("Сессия не найдена")
        
        target_run = self._find_run_by_number(session_id, run_number)
        if not target_run:
            raise ValueError(f"Запуск с номером {run_number} не найден")
        
        status = target_run.get('final_json_status', 'none')
        error = target_run.get('final_json_error')
        processing_type = target_run.get('final_json_processing_type', target_run.get('processing_type', 'KR'))
        
        return {
            "session_id": session_id,
            "run_id": target_run.get('run_id'),
            "run_number": run_number,
            "status": status,
            "processing_type": processing_type,
            "error": error
        }
    
    def get_final_json_result_by_number(self, session_id: str, run_number: int) -> Optional[Dict[str, Any]]:
        """
        Получение результата сборки финального JSON по номеру запуска.
        Ищет файл напрямую в директории запуска.
        
        Args:
            session_id: ID сессии
            run_number: Номер запуска (1, 2, 3, ...)
            
        Returns:
            Собранный JSON или None, если не найден
        """
        s = self.get(session_id)
        if not s:
            raise KeyError("Сессия не найдена")
        
        target_run = self._find_run_by_number(session_id, run_number)
        if not target_run:
            raise ValueError(f"Запуск с номером {run_number} не найден")
        
        run_dir = self._get_run_dir_by_number(session_id, run_number)
        
        logger.info(f"Поиск final_result в: {run_dir}")
        
        # 1. Ищем в директории запуска
        if os.path.isdir(run_dir):
            for fname in os.listdir(run_dir):
                if fname.startswith('final_result_') and fname.endswith('.json'):
                    path = os.path.join(run_dir, fname)
                    logger.info(f"Найден файл: {fname}")
                    with open(path, 'r', encoding='utf-8') as fh:
                        return json.load(fh)
        
        # 2. Ищем в списке файлов запуска
        for f in target_run.get('files', []):
            if f.get('filename', '').startswith('final_result_') and f.get('filename', '').endswith('.json'):
                path = f.get('path')
                if path and os.path.isfile(path):
                    logger.info(f"Найден файл в списке: {f.get('filename')}")
                    with open(path, 'r', encoding='utf-8') as fh:
                        return json.load(fh)
        
        # 3. Ищем в корне сессии
        session_dir = os.path.join(self.output_folder, session_id)
        if os.path.isdir(session_dir):
            for fname in os.listdir(session_dir):
                if fname.startswith('final_result_') and fname.endswith('.json'):
                    path = os.path.join(session_dir, fname)
                    logger.info(f"Найден файл в корне сессии: {fname}")
                    with open(path, 'r', encoding='utf-8') as fh:
                        return json.load(fh)
        
        logger.warning(f"Финальный JSON не найден для запуска {run_number}")
        return None
    
    # =====================================================================
    #  ФИЛЬТРАЦИЯ ПО ВЫСОТЕ
    # =====================================================================
    
    def filter_by_height(self, session_id: str, building_height: float) -> Dict[str, Any]:
        s = self.get(session_id)
        if not s:
            raise KeyError("Сессия не найдена")
        
        # 'ifc_processed'/'selecting_rows' — пользователь меняет высоту на
        # этапе предпросмотра (до запуска обработки)
        if s["status"] not in ("ifc_processed", "selecting_rows", "filtering_height",
                               "filtering_type", "processing", "completed"):
            raise RuntimeError(f"Неверный статус: {s['status']}")
        
        if not isinstance(building_height, (int, float)) or building_height <= 0:
            raise ValueError("Высота здания должна быть положительным числом")
        
        if building_height > 10000:
            raise ValueError("Слишком большая высота здания")
        
        self._update(session_id, building_height=building_height)
        
        # КР: пересборка ссылок на позиции с новой высотой — позиции без
        # работ для этой высоты должны потерять иконку в предпросмотре.
        # Файл удаляется сразу: фронтенд по ready=false дожидается
        # пересборки и подхватывает обновлённые ссылки.
        if s.get("processing_type", "KR") == "KR":
            session_dir = os.path.join(self.output_folder, session_id)
            links_path = os.path.join(session_dir, "position_links.json")
            try:
                if os.path.isfile(links_path):
                    os.remove(links_path)
            except OSError as exc:
                logger.warning(f"position_links: не удался сброс {links_path}: {exc}")
            self._start_position_links_bg(session_id, building_height)
        
        return {
            "session_id": session_id,
            "status": "processing",
            "building_height": building_height,
            "message": f"Высота обновлена: {building_height}м"
        }

    # =====================================================================
    #  3D МОДЕЛЬ (GLB) ПО ЗАПРОСУ
    # =====================================================================

    def _get_ifc_path(self, session_id: str) -> Optional[str]:
        """Находит путь к исходному IFC файлу сессии."""
        s = self.get(session_id)
        if not s:
            return None

        # 1. Путь, сохранённый в сессии
        ifc_path = s.get("ifc_file_path")
        if ifc_path and os.path.exists(ifc_path) and os.path.isfile(ifc_path):
            return ifc_path

        session_dir = os.path.join(self.output_folder, session_id)
        original_dir = os.path.join(session_dir, 'original')

        # 2. Ищем в original/
        if os.path.isdir(original_dir):
            for f in os.listdir(original_dir):
                if f.startswith('original_') and f.endswith('.ifc'):
                    p = os.path.join(original_dir, f)
                    if os.path.isfile(p):
                        return p

        # 3. Ищем в корне сессии
        if os.path.isdir(session_dir):
            for f in os.listdir(session_dir):
                if f.startswith('original_') and f.endswith('.ifc'):
                    p = os.path.join(session_dir, f)
                    if os.path.isfile(p):
                        return p

        return None

    def _find_glb_path(self, session_id: str) -> Optional[str]:
        """Ищет уже созданный GLB файл в директории сессии."""
        session_dir = os.path.join(self.output_folder, session_id)
        original_dir = os.path.join(session_dir, 'original')

        for d in (session_dir, original_dir):
            if os.path.isdir(d):
                p = os.path.join(d, '3Dmodel.glb')
                if os.path.isfile(p) and os.path.getsize(p) > 0:
                    return p
        return None

    def _start_3d_model_bg(self, session_id: str) -> None:
        """Фоновая генерация GLB при старте обработки/проверки; ошибка не прерывает основной процесс."""
        try:
            self.ensure_3d_model(session_id)
        except Exception as e:
            logger.info(f"3D модель не запущена в фоне для сессии {session_id}: {e}")

    def ensure_3d_model(self, session_id: str) -> Dict[str, Any]:
        """Запускает генерацию GLB по запросу (только для IFC-сессий).

        Если файл уже существует — возвращает ready.
        Если генерация уже идёт — возвращает creating.
        Иначе запускает фоновый поток и возвращает creating.
        """
        s = self.get(session_id)
        if not s:
            raise KeyError("Сессия не найдена")

        if s.get("source_type") != "ifc":
            raise ValueError("3D модель доступна только для IFC файлов")

        with self._state_lock:
            thread = self._glb_threads.get(session_id)
            if thread is not None and thread.is_alive():
                return {"status": "creating", "filename": "3Dmodel.glb"}

            existing = self._find_glb_path(session_id)
            if existing:
                return {
                    "status": "ready",
                    "filename": "3Dmodel.glb",
                    "size": os.path.getsize(existing),
                    "download_url": f"/ifc-vor/api/session/{session_id}/download/3Dmodel.glb",
                }

            ifc_path = self._get_ifc_path(session_id)
            if not ifc_path:
                raise RuntimeError("Исходный IFC файл не найден")

            session_dir = os.path.join(self.output_folder, session_id)
            os.makedirs(session_dir, exist_ok=True)

            self._update(session_id, glb_status="creating", glb_error=None)

            bg_thread = threading.Thread(
                target=self._generate_3d_model_bg,
                args=(session_id, ifc_path, session_dir),
                daemon=True,
                name=f"GLB-Generation-{session_id[:8]}"
            )
            self._glb_threads[session_id] = bg_thread
            bg_thread.start()

        return {"status": "creating", "filename": "3Dmodel.glb"}

    def get_3d_model_status(self, session_id: str) -> Dict[str, Any]:
        """Возвращает текущий статус генерации GLB."""
        s = self.get(session_id)
        if not s:
            raise KeyError("Сессия не найдена")

        with self._state_lock:
            thread = self._glb_threads.get(session_id)
            if thread is not None and thread.is_alive():
                return {"status": "creating", "filename": "3Dmodel.glb"}

        existing = self._find_glb_path(session_id)
        if existing:
            return {
                "status": "ready",
                "filename": "3Dmodel.glb",
                "size": os.path.getsize(existing),
                "download_url": f"/ifc-vor/api/session/{session_id}/download/3Dmodel.glb",
            }

        status = s.get("glb_status")
        if status == "error":
            return {
                "status": "error",
                "error": s.get("glb_error") or "Ошибка создания 3D модели",
            }
        if status == "creating":
            return {"status": "creating", "filename": "3Dmodel.glb"}
        return {"status": "none", "filename": "3Dmodel.glb"}

    def _generate_3d_model_bg(self, session_id: str, ifc_path: str, session_dir: str) -> None:
        """Фоновая генерация GLB-модели из IFC."""
        try:
            glb_path = os.path.join(session_dir, '3Dmodel.glb')
            # Публикуем только готовый файл, в том числе при одновременном переносе в original/.
            with tempfile.TemporaryDirectory(dir=session_dir) as folder:
                _make_glb_file(ifc_path, folder)
                os.replace(os.path.join(folder, '3Dmodel.glb'), glb_path)

            with self._state_lock:
                if session_id in self._sessions:
                    files = self._sessions[session_id].get("files", [])
                    files = [f for f in files if f.get("filename") != "3Dmodel.glb"]
                    files.append({
                        "path": glb_path,
                        "filename": "3Dmodel.glb",
                        "size": os.path.getsize(glb_path),
                    })
                    self._sessions[session_id]["files"] = files
                    self._sessions[session_id]["glb_status"] = "ready"
                    self._sessions[session_id]["glb_error"] = None
                    self._save(session_id)
            logger.info(f"3D модель успешно создана для сессии {session_id}")
        except Exception as e:
            import traceback
            logger.error(
                f"Ошибка создания 3D модели для сессии {session_id}:\n{traceback.format_exc()}"
            )
            self._update(session_id, glb_status="error", glb_error=str(e))
        finally:
            with self._state_lock:
                self._glb_threads.pop(session_id, None)
