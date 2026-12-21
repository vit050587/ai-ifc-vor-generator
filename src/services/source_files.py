"""Имена загруженных файлов из сессии и потоковая выгрузка оригиналов."""
import re
import zipfile
from pathlib import Path

from werkzeug.utils import secure_filename


def source_files(session):
    """Пары имён для интерфейса и хранилища. История не обращается к диску."""
    items = {}

    def add(label, name, stored):
        if not name or not stored:
            return
        name = name.replace('\\', '/').split('/')[-1].replace('\x00', '')
        if name not in ('', '.', '..'):
            items[label] = (name, Path(stored).name)

    kind = session.get('session_type')
    model = session.get('ifc_file_name')
    job = session.get('comparison') or session.get('vor_generation') or {}
    docs = job.get('documents') or {}
    if kind == 'typical_vor_estimate':
        if model:
            add('ВОР', model, 'vor' + Path(model).suffix.lower())
        docs = {key: {'name': name, 'path': key + Path(name).suffix.lower()}
                for key, name in (session.get('uploaded_documents') or {}).items()}
    elif kind == 'check_model' or session.get('uploaded_models'):
        models = session.get('uploaded_models')
        if not models and model:
            # Старые проверки сохраняли имена одной строкой.
            names = re.split(r'(?<=\.ifc), ', model, flags=re.I)
            models = [{'name': name, 'path': session.get('ifc_file_path') if i == 1
                       else f'{i:02d}_{secure_filename(name)}'} for i, name in enumerate(names, 1)]
        for i, item in enumerate(models or [], 1):
            add(f'IFC {i}', item['name'], item['path'])
    elif job:
        sources = job.get('sources') or [job.get('ifc') or {}]
        for i, item in enumerate(sources, 1):
            add(f'Модель {i}', item.get('name'), item.get('path'))
        for i, item in enumerate(job.get('estimates') or [], 1):
            add(f'Смета {i}', item.get('name'), item.get('path'))
    else:
        add('IFC', model, session.get('ifc_file_path'))
        add('PDF', session.get('pdf_file_name'), session.get('pdf_file_path'))

    for key, label in [('pos', 'ПОС'), ('pz', 'ПЗ'), ('pd', 'ПД'), ('vor', 'ВОР')]:
        doc = docs.get(key) or {}
        add(label, doc.get('name') or session.get(key + '_file_name'),
            doc.get('path') or session.get(key + '_file_path'))
    estimate = session.get('customer_estimate_name')
    if estimate:
        add('Смета', estimate, session.get('customer_estimate_path') or
            'customer_estimate' + Path(estimate).suffix.lower())
    return items


def open_sources(stack, folder, items):
    """Открыть все файлы до отправки HTTP 200, включая перемещённые в original/."""
    opened = {}
    for label, (name, stored) in items.items():
        path = folder / stored
        if not path.is_file():
            path = folder / 'original' / stored
        if not path.resolve().is_relative_to(folder) or not path.is_file():
            raise FileNotFoundError(stored)
        opened[f'{label}/{name}'] = stack.enter_context(path.open('rb'))
    return opened


class _ZipStream:
    """Непозиционируемый выход zipfile, сохраняющий только текущую порцию."""
    def __init__(self):
        self.chunks = []

    def write(self, data):
        if data:
            self.chunks.append(data)
        return len(data)

    def flush(self):
        pass


def stream_zip(opened):
    stream = _ZipStream()
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_STORED) as archive:
        for name, file in opened.items():
            with archive.open(name, 'w', force_zip64=True) as entry:
                while data := file.read(1024 * 1024):
                    entry.write(data)
                    yield from stream.chunks
                    stream.chunks.clear()
    yield from stream.chunks
