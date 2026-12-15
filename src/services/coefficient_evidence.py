"""Find source passages potentially relevant to work coefficients."""
from functools import lru_cache
import logging
from pathlib import Path
import re

logger = logging.getLogger(__name__)
PATTERNS = (
    r'стесн[её]н|усложн[её]нн\w*\s+услов|ограниченн\w*\s+(?:пространств|территор)|3\s*\.\s*4\s*\.\s*30',
    r'(?:действующ\w*|существующ\w*)\s+подземн\w*\s+коммуникац|(?:запреща\w*|ограничива\w*)[^.]{0,100}коммуникац|(?:складировани\w*|подъезд\w*)[^.]{0,80}(?:невозмож|ограничен|стесн)',
    r'адрес\w*\s+объект|(?:строительн\w*\s+)?адрес|местоположени\w*\s+объект|МКАД|Треть\w*\s+транспортн\w*\s+кольц|Садов\w*\s+кольц',
    r'строительн\w*\s+лес[ао]|\bс\s+лесов\b|\bс\s+лестниц|подмост|вышк\w*[- ]тур',
    r'источник\w*\s+(?:и\s+размер\w*\s+)?финансирован|средств\w*\s+(?:юридическ\w*\s+лиц|бюджет\w*)|бюджет\w*\s+(?:города\s+)?москв',
)


@lru_cache(maxsize=24)
def _read(path, modified, size):
    import fitz
    found = [[] for _ in PATTERNS]
    with fitz.open(path) as document:
        for page_number, page in enumerate(document, 1):
            text = re.sub(r'\s+', ' ', page.get_text()).strip()
            for index, pattern in enumerate(PATTERNS):
                if len(found[index]) >= 4:
                    continue
                match = re.search(pattern, text, re.I)
                if match:
                    quote = text[max(0, match.start()-100):min(len(text), match.end()+180)].strip()
                    found[index].append({'page':page_number, 'quote':quote})
    return tuple(item for group in found for item in group)


def document_excerpts(folder, document_paths=None):
    folder = Path(folder)
    result = []
    for kind, label in (('pos', 'ПОС'), ('pz', 'ПЗ'), ('pd', 'ПД')):
        if document_paths is not None:
            path = Path(document_paths[kind]) if document_paths.get(kind) else None
        else:
            path = next((base / f'{kind}.pdf' for base in (folder, folder.parent, folder.parent.parent)
                         if (base / f'{kind}.pdf').is_file()), None)
        if not path:
            continue
        try:
            stat = path.stat()
            result.extend(dict(item, src=label) for item in _read(str(path), stat.st_mtime_ns, stat.st_size))
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning('Не удалось прочитать фрагменты %s: %s', label, exc)
    return result


def factory_painted_records(folder, document_paths=None):
    """Extract marked product descriptions that explicitly specify factory paint."""
    records = []
    for kind, label in (('pos', 'ПОС'), ('pd', 'ПД'), ('pz', 'ПЗ')):
        if document_paths is not None:
            path = Path(document_paths[kind]) if document_paths.get(kind) else None
        else:
            path = next((p for base in (Path(folder), Path(folder).parent) for p in base.glob(kind + '*.pdf')), None)
        if not path or not path.is_file():
            continue
        try:
            import fitz
            with fitz.open(path) as document:
                for page_number, page in enumerate(document, 1):
                    text = page.get_text()
                    marks = list(re.finditer(r'(?im)^\s*([а-яёa-z]{1,5}[-_.]\d+(?:[.-]\d+)*[а-яёa-z]?)(?=\s|\()', text))
                    for i, mark in enumerate(marks):
                        block = text[mark.start():marks[i + 1].start() if i + 1 < len(marks) else len(text)]
                        if re.search(r'(?:окрас\w*|окраш\w*|покрас\w*)[^.;]{0,100}(?:заводск\w*|на\s+заводе)', block, re.I):
                            records.append(dict(source=label, file=path.name, page=page_number,
                                                name=mark.group(1), quote=' '.join(block.split())[:1500]))
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning('Не удалось прочитать марки в %s: %s', label, exc)
    return records
