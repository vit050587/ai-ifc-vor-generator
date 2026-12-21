"""Find source passages potentially relevant to work coefficients."""
from functools import lru_cache
from .project_xml import document_texts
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
    found = [[] for _ in PATTERNS]
    for page_number, text in enumerate(document_texts(path), 1):
        text = re.sub(r'\s+', ' ', text).strip()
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
            path = next((base / (kind + ext) for base in (folder, folder.parent, folder.parent.parent)
                         for ext in ('.pdf', '.xml') if (base / (kind + ext)).is_file()), None)
        if not path:
            continue
        try:
            stat = path.stat()
            result.extend(dict(item, src=label) for item in _read(str(path), stat.st_mtime_ns, stat.st_size))
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning('Не удалось прочитать фрагменты %s: %s', label, exc)
    return result


PAINT = r'(?:окрас\w*|окраш\w*|покрас\w*|лакокрасочн\w*\s+покрыт\w*)'
FACTORY_PAINT = re.compile(
    rf'{PAINT}[^.;]{{0,75}}?(?:заводск\w*\s+услови\w*|на\s+заводе)|заводск\w*\s+{PAINT}', re.I)
NO_PAINT = re.compile(rf'(?:без|нет|не)\s+(?:\w+\s+){{0,3}}{PAINT}|не\s+(?:в\s+заводск|на\s+заводе)', re.I)


def paint_proof(evidence, facts):
    from .architecture.document_context import element_marks, _marks
    name = evidence.get('name') or ''
    text = name + ' ' + (evidence.get('quote') or '')
    marks = element_marks(facts, facts.get('Имя') or facts.get('Name') or '')
    if len(marks) != 1 or _marks(text) != marks or NO_PAINT.search(text):
        return
    # A reference like “решётка для окна Н.ОБ-1” describes a different product.
    mark = re.search(r'(?<![\w.])' + re.escape(next(iter(marks))) + r'(?![\w*])', name, re.I)
    if mark and not re.search(r'\bдля\b', name[:mark.start()], re.I):
        match = FACTORY_PAINT.search(text)
        if match:
            return mark.group(), match.group()


def factory_painted_records(folder, document_paths=None):
    """Extract marked product descriptions that explicitly specify factory paint."""
    from .architecture.document_context import MARK
    header = re.compile(rf'^[ \t]*({MARK})(?=\s|\(|$)', re.I | re.M)
    records = []
    for kind, label in (('pos', 'ПОС'), ('pd', 'ПД'), ('pz', 'ПЗ')):
        if document_paths is not None:
            path = Path(document_paths[kind]) if document_paths.get(kind) else None
        else:
            path = next((p for base in (Path(folder), Path(folder).parent) for ext in ('.pdf', '.xml') for p in base.glob(kind + '*' + ext)), None)
        if not path or not path.is_file():
            continue
        try:
            pending = None
            for page_number, text in enumerate(document_texts(path), 1):
                text = re.sub(r'(?<=[а-яё])-\s*\n\s*(?=[а-яё])', '', text)
                marks = list(header.finditer(text))
                blocks = [(m[1], text[m.start():end.start() if end else None])
                          for m, end in zip(marks, marks[1:] + [None])]
                # A specification heading can be left at the foot of the previous sheet.
                prefix = text[:marks[0].start() if marks else None]
                continuation = re.search(r'(?im)^\s*1\.\s+[а-яё]', prefix)
                if pending and continuation and continuation.start() < 250:
                    blocks.insert(0, (pending, prefix[continuation.start():]))
                pending = None
                if (marks and len(blocks[-1][1].strip()) < 150 and not re.search(r'\b1\.\s', blocks[-1][1])
                        and not FACTORY_PAINT.search(blocks[-1][1])):
                    pending = marks[-1][1]
                for name, block in blocks:
                    quote = ' '.join(block.split())[:1500]
                    if FACTORY_PAINT.search(quote) and not NO_PAINT.search(quote):
                        records.append(dict(source=label, file=path.name, page=page_number,
                                            name=name, quote=quote))
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning('Не удалось прочитать марки в %s: %s', label, exc)
    return records


def attach_opening_hosts(folder, rows):
    """Use every filling in an IFC group, never just the representative door."""
    import json
    from .tsn_coeffs import candidates
    groups = folder / 'final_result_ARCH.json'
    if not groups.is_file():
        return
    selected = [r for r in rows if r.get('code', '').startswith('3.9-') and
                any(item['clause'] == 'Приложение 2, п. 2' for _, item in candidates(r['code']))]
    if not selected:
        return
    try:
        by_id = {}
        for group in json.loads(groups.read_text()).get('elementGroups', []):
            element = group['element']
            ids = element.get('guids') or []
            if ids and len(ids) == element.get('count') and len(set(ids)) == len(ids):
                by_id[ids[0]] = ids
        wanted = {gid for row in selected for gid in by_id.get(row['facts'].get('GlobalId'), [])}
        if not wanted:
            return
        import ifcopenshell
        hosts = {}
        for path in (folder.parent / 'original').glob('*.[iI][fF][cC]'):
            model = ifcopenshell.open(str(path))
            for gid in wanted:
                try:
                    element = model.by_guid(gid)
                except RuntimeError:
                    continue
                names = [rel.RelatingBuildingElement.Name for fill in getattr(element, 'FillsVoids', ())
                         for rel in fill.RelatingOpeningElement.VoidsElements]
                hosts[gid] = names[0] if gid not in hosts and len(names) == 1 else None
            del model
        for row in selected:
            ids = by_id.get(row['facts'].get('GlobalId'))
            if ids:
                row['facts']['Стены проёмов IFC'] = [hosts.get(gid) for gid in ids]
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        logger.warning('Не удалось проверить стены проёмов IFC: %s', exc)


def support_decision(answer, facts):
    walls = facts.get('Стены проёмов IFC') or []
    labels = ', '.join(dict.fromkeys(w for w in walls if w))
    def material(wall):
        text = re.sub(r'[_:]+', ' ', wall or '').lower()
        masonry = re.search(r'\b(?:кладка|кирпич\w*|железобетон\w*|ж/?б)\b', text)
        board = re.search(r'\b(?:гкл\w*|гипсокартон\w*)', text)
        if not re.search(r'облицов|имитац|не\s+кладка', text) and bool(masonry) != bool(board):
            return 'да' if masonry else 'нет'
    values = {material(w) for w in walls}
    if values in ({'да'}, {'нет'}):
        return dict(answer, decision=next(iter(values)), why=f'Стены всех проёмов по связям IFC ({len(walls)} шт.): {labels}')
    return dict(answer, decision='неясно', why='Не подтверждён единый тип опор для всей группы. ' +
                (f'Стены проёмов IFC найдены для {sum(bool(w) for w in walls)} из {len(walls)}. {labels}'
                 if walls else 'Нужно указать материал опор. Материал изделия его не подтверждает.'))
