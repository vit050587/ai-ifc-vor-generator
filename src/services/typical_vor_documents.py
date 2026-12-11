"""Parse optional project documents using the same services as the main pipeline."""
import json
import re
from pathlib import Path


def parse(documents, output, progress=None):
    from src.core.config import load_config
    from . import doc_pdf_parser, pd_full, pd_parser

    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    config = pd_parser.Config(llm_base_url=cfg.ollama_url, llm_model=cfg.model_ollama)

    def report(message):
        if progress:
            progress(message)

    def save(name, value):
        (output / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')

    def full(pos, pz, label):
        failures = []
        result = pd_full.extract(pos, pz,
                                 log=lambda message: failures.append(message) if 'ошибка LLM' in message else None,
                                 progress=lambda i, n, group: report(f'Разбор {label}: {group} ({i}/{n})'))
        if failures:
            raise RuntimeError(f'Не удалось проанализировать {label}: модель разбора документов недоступна. Повторите запуск.')
        return result

    for key, label in (('pos', 'ПОС'), ('pz', 'ПЗ')):
        if key in documents:
            report(f'Разбор {label}: извлечение параметров')
            result = pd_parser.parse_pos_constants(str(documents[key]), use_llm=True, config=config,
                                                   document_label=label, progress=report)
            save(f'{label}_глобальные_константы.json', result)
    if documents.get('pos') or documents.get('pz'):
        report('Разбор ПОС и ПЗ: поиск условий производства работ')
        result = full(str(documents['pos']) if documents.get('pos') else None,
                      str(documents['pz']) if documents.get('pz') else None, 'ПОС и ПЗ')
        save('pd_full.json', result)
    if documents.get('pd'):
        report('Разбор ПД: характеристики конструкций')
        result = doc_pdf_parser.parse_pd(str(documents['pd']), use_llm=True, config=config, progress=report)
        save('ПД_характеристики_элементов.json', result)
        report('Разбор ПД: поиск условий производства работ')
        # The shared extractor has ПОС-only and ПЗ-only parameter groups.
        result = full(str(documents['pd']), str(documents['pd']), 'ПД')
        for item in result:
            if item.get('src') in ('ПОС', 'ПЗ'):
                item['src'] = 'ПД'
        save('ПД_параметры.json', result)


def height_candidates(folder):
    folder = Path(folder)
    heights, labelled = {}, {}
    def is_limit(value, text):
        number = re.escape(str(value).replace(',', '.')).replace(r'\.', '[.,]')
        return bool(re.search(r'(?:не\s+(?:менее|более)|не\s+превыша\w*)\s*' + number + r'(?![\d.,])', str(text), re.I))
    def add(target, value, source, kind='', quote=''):
        value = float(value.replace(',', '.'))
        if 5 <= value < 1000:
            entry = target.setdefault(value, {'value': value, 'sources': [], 'kind': kind, 'quote': quote})
            if source not in entry['sources']:
                entry['sources'].append(source)
    for filename, label in (('ПОС_глобальные_константы.json', 'ПОС'), ('ПЗ_глобальные_константы.json', 'ПЗ')):
        path = folder / filename
        if not path.exists():
            continue
        item = json.loads(path.read_text(encoding='utf-8')).get('constants', {}).get('building_height_m', {})
        for value in item.get('raw_values') or []:
            match = re.fullmatch(r'\s*(\d{1,3}(?:[.,]\d+)?)\s*(?:м(?:етр(?:а|ов)?)?\.?)?\s*', str(value), re.I)
            if match and not is_limit(match[1], item.get('quote') or ''):
                add(heights, match[1], f'{label}, стр. {item.get("page") or "?"}', quote=item.get('quote') or '')
    for filename in ('pd_full.json', 'ПД_параметры.json'):
        path = folder / filename
        if not path.exists():
            continue
        for item in json.loads(path.read_text(encoding='utf-8')):
            if item.get('id') != 'height':
                continue
            source = f'{item.get("src") or "документ"}, стр. {item.get("page") or "?"}'
            value = str(item.get('value') or '')
            match = re.fullmatch(r'\s*(\d{1,3}(?:[.,]\d+)?)\s*(?:м(?:етр(?:а|ов)?)?\.?)?\s*', value, re.I)
            if match and not is_limit(match[1], item.get('quote') or ''):
                add(heights, match[1], source, quote=item.get('quote') or '')
            for match in re.finditer(r'(\d{1,3}(?:[.,]\d+)?)\s*м\s*\(([^)]*высот[^)]*)\)', value, re.I):
                if not is_limit(match[1], value[max(0, match.start()-30):match.end()]) and not is_limit(match[1], item.get('quote') or ''):
                    add(labelled, match[1], source, match[2], item.get('quote') or '')
    # Explicitly described heights avoid unrelated numbers from broad document extraction.
    return list((labelled or heights).values())


def detect(vor, documents, folder):
    """Only prefill values explicitly and unambiguously present in the documents."""
    from .typical_vor_estimate import estimate_period_index
    from .pd_full import pages
    folder = Path(folder)
    candidates = height_candidates(folder)
    heights = {item['value']: item['sources'] for item in candidates}
    indexes = {}
    table_heights = set()
    project_evidence = {}
    addresses = {}
    if Path(vor).suffix.lower() == '.xlsx':
        index = estimate_period_index(vor)
        if index:
            indexes.setdefault(index, []).append('смета на втором листе ВОР')
    pdfs = dict(documents)
    if Path(vor).suffix.lower() == '.pdf':
        pdfs['vor'] = vor
    for label, path in pdfs.items():
        for page, text in enumerate(pages(str(path)), 1):
            if label == 'pz':
                for match in re.finditer(r'(?im)^\s*высота\s+(?:объекта|здания)\s*\n\s*(?:метр|м\.?)\s*\n\s*(\d{1,3}(?:[.,]\d+)?)\s*(?:\n|$)', text):
                    value = float(match[1].replace(',', '.'))
                    if 5 <= value < 1000:
                        table_heights.add(value)
                        source = f'ПЗ, стр. {page}'
                        item = next((candidate for candidate in candidates if candidate['value'] == value), None)
                        if item:
                            if source not in item['sources']:
                                item['sources'].append(source)
                        else:
                            candidates.append({'value': value, 'sources': [source], 'kind': '',
                                               'quote': f'Высота объекта — {match[1]} м (таблица).'})
            text = re.sub(r'\s+', ' ', text)
            if label in ('pos', 'pz', 'pd'):
                source = f"{ {'pos':'ПОС', 'pz':'ПЗ', 'pd':'ПД'}[label] }, стр. {page}"
                if page <= 6:
                    for address in re.finditer(r'по\s+адресу\s*:\s*(г\.?\s*Москва[^»]{10,220})', text, re.I):
                        original = address[1].strip()
                        addresses.setdefault(re.sub(r'\s*-\s*', '-', original), (original, source))
                patterns = {
                    'work_conditions': r'(?:работ\w*\s+(?:производят\w*|выполняют\w*|ведут\w*)\s+в\s+(?:условиях\s+)?стесн[её]н\w*\s+услови\w*|в\s+стесн[её]нных\s+местах)',
                    'budget_funding': r'(?:финансирован\w*\s+(?:осуществляет\w*\s+)?за\s+сч[её]т\s+средств\s+бюджета\s+города\s+Москвы|источник\s+финансирования[^.]{0,180}средства\s+юридических\s+лиц)',
                    'conditions_notice': r'(?:настоящим\s+)?уведомляем\s+об\s+отсутствии\s+(?:усложн[её]нных|стесн[её]нных)\s+условий',
                }
                for key, pattern in patterns.items():
                    match = re.search(pattern, text, re.I)
                    if not match:
                        continue
                    quote = text[max(0, match.start()-100):min(len(text), match.end()+160)].strip()
                    value, inferred = 'yes', False
                    if key == 'work_conditions' and re.search(r'в\s+стесн[её]нных\s+местах', match.group(), re.I):
                        inferred = True
                    elif key == 'budget_funding' and not re.search(r'за\s+сч[её]т\s+средств\s+бюджета\s+города\s+Москвы', match.group(), re.I):
                        inferred = True
                        value = 'yes' if re.search(r'московск\w*\s+фонд\w*\s+реновац', quote, re.I) else 'no'
                    if re.search(r'\b(?:не|без)\s+[^.]{0,40}' + pattern, text[max(0, match.start()-50):match.end()], re.I):
                        continue
                    previous = project_evidence.get(key)
                    if not previous or (previous.get('inferred') and not inferred):
                        project_evidence[key] = {'value': value, 'source': source, 'quote': quote, 'inferred': inferred}
            for match in re.finditer(r'(?:строительств\w*\s*(?:№|номер)\s*(\d+)|(\d+)\s+индекс\b|индекс\w*\s*(?:№|номер)\s*(\d+))', text, re.I):
                value = int(next(v for v in match.groups() if v))
                source_label = {'pos': 'ПОС', 'pz': 'ПЗ', 'pd': 'ПД', 'vor': 'ВОР'}.get(label, label)
                indexes.setdefault(value, []).append(f'{source_label}, стр. {page}')
    for key in ('work_conditions', 'budget_funding', 'conditions_notice'):
        if key not in project_evidence:
            project_evidence[key] = {'value': 'no', 'source': '', 'quote': '', 'inferred': True,
                                     'reason': 'Подтверждение в загруженных документах не найдено; проверьте ответ.'}
    def result(values):
        if len(values) != 1:
            return None, 'Не найдено' if not values else 'Найдены разные значения; уточните вручную'
        value = next(iter(values))
        return value, ', '.join(dict.fromkeys(values[value]))
    if table_heights:
        candidates = [item for item in candidates if item['value'] in table_heights]
    heights = {item['value']: item['sources'] for item in candidates}
    height, height_source = result(heights)
    if len(table_heights) == 1:
        value = next(iter(table_heights))
        height, height_source = value, ', '.join(heights[value])
    if len(candidates) == 1 and candidates[0]['kind']:
        height, height_source = None, 'Найден вариант высоты; проверьте цитату и выберите значение'

    index, index_source = result(indexes)
    if len(addresses) == 1:
        address, source = next(iter(addresses.values()))
        project_evidence['address'] = {'value': address, 'source': source}
    return {'project_evidence':project_evidence, 'evidence_version': 2, 'building_height_m':height, 'height_source':height_source, 'height_from_table':height is not None and height in table_heights, 'height_candidates':candidates, 'period_index':index, 'period_source':index_source}
