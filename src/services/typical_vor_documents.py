"""Parse optional project documents using the same services as the main pipeline."""
import json
import logging
import re
from contextlib import closing
from functools import lru_cache
from itertools import islice
from pathlib import Path


@lru_cache(maxsize=512)
def vor_address(folder):
    """Each upload has its own immutable session directory."""
    from openpyxl import load_workbook
    from .project_xml import document_texts
    from .pd_parser import _trim_address

    path = Path(folder) / 'vor.xlsx'
    excel = path.is_file()

    def headers():
        if excel:
            with closing(load_workbook(path, read_only=True, data_only=True)) as book:
                for row in book.worksheets[0].iter_rows(max_row=10):
                    for cell in row:
                        if isinstance(cell.value, str):
                            yield cell.value, f'ВОР, {cell.coordinate}'
        elif path.with_suffix('.pdf').is_file():
            with closing(document_texts(str(path.with_suffix('.pdf')))) as pages:
                for number, text in enumerate(islice(pages, 6), 1):
                    yield text, f'ВОР, стр. {number}'

    addresses = {}
    try:
        for text, source in headers():
            for match in re.finditer(r'(?:по адресу|адрес объекта)\s*:\s*((?:г\.?\s*)?Москва\b[^»"]{10,220})',
                                     ' '.join(text.split()), re.I):
                value = match[1].strip() if excel else _trim_address(match[1])
                addresses.setdefault(value, source)
    except Exception:
        logging.getLogger(__name__).warning("Не удалось прочитать адрес ВОР %s", folder, exc_info=True)
        return None
    if len(addresses) == 1:
        value, source = next(iter(addresses.items()))
        return {'value': value, 'source': source}


def parse(documents, output, progress=None):
    from src.core.config import load_config
    from . import doc_pdf_parser, pd_full, pd_parser

    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    config = pd_parser.Config(llm_base_url=cfg.ollama_url, llm_model=cfg.documents_model)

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


def detect(vor, documents, folder, *, analyze_conditions=False):
    """Only prefill values explicitly and unambiguously present in the documents."""
    from .typical_vor_estimate import estimate_period_index
    from .pd_full import pages
    folder = Path(folder)
    candidates = height_candidates(folder)
    heights = {item['value']: item['sources'] for item in candidates}
    from .tsn_period import document_period
    indexes = {}
    additions = set()
    table_heights = set()
    from .estimate_conditions import analyze, passages, FUND_SOURCE, NO_CITY_BUDGET, project_requirements, APPENDIX_REQUIREMENT
    requirements = []
    fund = exclusion = None
    fragments = []
    rebar_shop = {}
    project_evidence = {}
    addresses = {}
    if Path(vor).suffix.lower() == '.xlsx':
        index = estimate_period_index(vor, additions)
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
                fragments.extend(passages(text, source))
                if re.search(r'арматурн\w* (?:заготовк\w*|издели\w*) (?:только )?заводского изготовления|(?:арматурный цех|(?:гибк\w*|резк\w*|изготовление) арматуры) (?:на (?:строительной )?площадке )?не предусмотрен', text, re.I):
                    rebar_shop['conflict'] = source
                if label == 'pos':
                    if re.search(r'\bарматурный цех\b', text, re.I):
                        rebar_shop.setdefault('shop', source)
                    if re.search(r'стан(?:ок|ки) для гибки (?:и резки )?арматуры', text, re.I) and re.search(r'стан(?:ок|ки) для (?:гибки и )?резки арматуры', text, re.I):
                        rebar_shop.setdefault('machines', source)
                if re.search(r'3\.4\.30\b|адресн\w+ инвестиционн', text, re.I) or APPENDIX_REQUIREMENT.search(text):
                    requirements.append((source, text))
                if match := NO_CITY_BUDGET.search(text):
                    exclusion = dict(value='', source=source, quote=match.group(), inferred=True,
                                     reason='В документах указано исключение бюджетных средств. Проверьте финансирование.')
                if match := FUND_SOURCE.search(text):
                    if not re.search(r'\b(?:не|без)\s+[^.;]{0,35}$', text[max(0, match.start()-40):match.start()], re.I):
                        fund = dict(value='yes', source=source, quote=match.group(), inferred=False,
                                    rule='renovation_fund', reason='По правилу расчёта финансирование через Московский фонд реновации учитывается как привлечение средств бюджета Москвы.')
                if page <= 6:
                    for address in re.finditer(r'по\s+адресу\s*:\s*(г\.?\s*Москва[^»]{10,220})', text, re.I):
                        original = address[1].strip()
                        addresses.setdefault(re.sub(r'\s*-\s*', '-', original), (original, source))
                for kind in re.finditer(r'\bвид\s+(?:работ|строительства)\s*:\s*((?:новое\s+)?строительство|реконструкция|(?:капитальный\s+)?ремонт)\b(?!\s*(?:[,/]|и\b)\s*(?:реконструкц|ремонт|капитальн))', text, re.I):
                    value = 'new' if 'строительство' in kind[1].lower() else 'repair'
                    previous = project_evidence.get('construction_kind')
                    if previous and previous['value'] != value:
                        value = 'conflict'
                    project_evidence['construction_kind'] = {'value': value, 'source': source, 'quote': kind.group()}
                patterns = {
                    'work_conditions': r'(?:в связи со?\s+стесн[её]нностью\s+(?:строительной\s+)?площадки|работ\w*\s+(?:производят\w*|выполняют\w*|ведут\w*)\s+в\s+(?:условиях\s+)?стесн[её]н\w*\s+услови\w*|в\s+стесн[её]нных\s+местах)',
                    'budget_funding': r'(?:финансирован\w*\s+(?:осуществляет\w*\s+)?за\s+сч[её]т\s+средств\s+бюджета\s+города\s+Москвы|источник\s+финансирования(?:\s+строительства)?(?:\s+объекта)?\s*[:—–-]?\s*средства\s+бюджета\s+города\s+Москвы|источник\s+финансирования[^.]{0,180}средства\s+юридических\s+лиц)',
                    'conditions_notice': r'(?:настоящим\s+)?уведомляем\s+об\s+отсутствии\s+(?:усложн[её]нных|стесн[её]нных)\s+условий',
                }
                for key, pattern in patterns.items():
                    match = re.search(pattern, text, re.I)
                    if not match:
                        continue
                    quote = text[max(0, match.start()-100):min(len(text), match.end()+160)].strip()
                    value, inferred = 'yes', False
                    if key == 'work_conditions' and re.search(r'в\s+стесн[её]нных\s+местах', match.group(), re.I):
                        value, inferred = '', True
                    elif key == 'budget_funding' and 'юридических' in match.group().lower():
                        value, inferred = '', True
                    if re.search(r'\b(?:не|без)\s+[^.]{0,40}' + pattern, text[max(0, match.start()-50):match.end()], re.I):
                        continue
                    previous = project_evidence.get(key)
                    if not previous or (previous.get('inferred') and not inferred):
                        project_evidence[key] = {'value': value, 'source': source, 'quote': quote, 'inferred': inferred}
            periods, extra = document_period(text)
            additions.update(extra)
            for value in periods:
                source_label = {'pos': 'ПОС', 'pz': 'ПЗ', 'pd': 'ПД', 'vor': 'ВОР'}.get(label, label)
                indexes.setdefault(value, []).append(f'{source_label}, стр. {page}')
    if set(rebar_shop) == {'shop', 'machines'}:
        project_evidence['rebar_shop'] = dict(value='site', inferred=True, source=(
            f"Станки для резки и гибки арматуры ({rebar_shop['machines']}), арматурный цех ({rebar_shop['shop']})"))
    rules = project_requirements(requirements)
    if fund:
        rules['budget_funding'] = fund
    project_evidence.update(rules)
    for key, item in analyze(folder, fragments, allow_request=analyze_conditions).items():
        previous = project_evidence.get(key)
        if not previous or previous.get('inferred'):
            project_evidence[key] = item
        elif not (item.get('inferred') and item.get('quote')) and previous['value'] != item['value']:
            project_evidence[key] = dict(value='', source='', quote='', inferred=True,
                                         reason=f"Противоречие в документах: {previous['source']} и {item['source']}.")
    if exclusion and 'budget_funding' in rules:
        project_evidence['budget_funding'] = exclusion
    for key in ('work_conditions', 'budget_funding', 'conditions_notice'):
        if key not in project_evidence:
            project_evidence[key] = {'value': 'no' if key == 'conditions_notice' else '', 'source': '', 'quote': '', 'inferred': True,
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
    return {'project_evidence':project_evidence, 'evidence_version': 5, 'building_height_m':height, 'height_source':height_source, 'height_from_table':height is not None and height in table_heights, 'height_candidates':candidates, 'period_index':index, 'period_source':index_source,
            'period_conflict':len(indexes) > 1, 'addition':next(iter(additions)) if len(additions) == 1 else None,
            'addition_conflict':len(additions) > 1}
