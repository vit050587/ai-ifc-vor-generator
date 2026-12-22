"""Separate NIAC estimate from catalog base prices, factors and period indices.

The original final workbook is never changed. Quantity corrections and current
price totals already included upstream are retained as control references only.
"""
import hashlib
import json
import logging
import os
import re
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, Side, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.page import PageMargins

from .estimate_calculation import is_resource_code, money, number, sum_known

logger = logging.getLogger(__name__)
FILENAME = 'Смета_по_сформированному_перечню.xlsx'
DATA_FILENAME = 'Смета_по_перечню_данные.json'
STATUS = {'unchanged':'без дополнительных множителей','applied':'добавлены только неучтённые множители',
          'already_applied':'коэффициенты уже учтены ранее; повторно не применяются',
          'unverified_prior_factors':'не удалось проверить ранее учтённые множители; исходная сумма сохранена',
          'missing_amount':'исходная сумма отсутствует','invalid_factor':'некорректный коэффициент; исходная сумма сохранена'}
HEADERS = ['№ п/п','Шифр расценки и коды ресурсов','Наименование работ и затрат','Ед. изм.',
           'Кол-во единиц','Цена на ед. изм., руб.','Поправочные коэффициенты',
           'Коэффициенты зимних удорожаний','Всего в базисных ценах, руб.',
           'Индексы пересчёта, нормы НР и СП','Всего в текущем уровне цен, руб.']


def _json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def source_file(folder):
    folder = Path(folder)
    for name in ('Финальный_перечень_работ.xlsx','ОБЩИЙ_Финальный_перечень_работ.xlsx'):
        if (folder / name).is_file():
            return folder / name
    raise ValueError('Нет готового Excel со сформированным перечнем работ')


def _norm(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip().casefold()


def public_group_name(header):
    """Remove calculation height bands and band counts from a source group."""
    header = re.sub(r'\s*\[(?:Высота от земли:|Этажи:).*\]\s*$', '', str(header or ''))
    return re.sub(r'\s*Кол-во:\s*\d+', '', header).strip()


def _metadata(folder):
    data = _json(folder / 'Финальный_перечень_работ.json')
    from .quantity_provenance import restore_metadata_sources
    restore_metadata_sources(folder, data)
    records = []
    for group in data.get('groups', []):
        header = group.get('element', '') + (f" ({group['material']})" if group.get('material') else '') + f"  Кол-во: {group.get('count')}"
        if group.get('subsection'):
            header += f"  [{group['subsection']}]"
        if group.get('height_context'):
            from .work_height import label
            header += '  [' + label(group['height_context']) + ']'
        for work in group.get('rows', []):
            records.append((header, work, {'name':group.get('element'),
                           'part':group.get('part'), 'path':group.get('path') or [],
                           **(group.get('el') or {}),
                           'height_context':group.get('height_context'),
                           'work_list_group':public_group_name(header), **(group.get('quantity') or {})}))
    for entry in data.get('elements', []):
        el = entry.get('element') or {}
        facts = dict(el.get('row') or {}, **{k:v for k,v in el.items() if k != 'row'})
        facts['part'] = entry.get('part')
        facts['path'] = entry.get('group_path') or (entry.get('group') or {}).get('path') or []
        facts['height_context'] = entry.get('height_context')
        facts['work_list_group'] = public_group_name(entry.get('group_header') or el.get('name'))
        for work in entry.get('selected_works', []):
            records.append((entry.get('group_header') or el.get('name'), work, facts))
    return data, records


def _period(folder, metadata):
    saved = _json(folder / 'Подобранные_работы.json')
    candidates = ([saved, metadata] if saved.get('force_period_prices') else [metadata, saved]) + [
                  _json(folder / 'period.json'), _json(folder.parent / 'period.json')]
    for data in candidates:
        identifier = data.get('period_id') or data.get('id')
        if identifier:
            return {'id':identifier, 'title':data.get('period') or data.get('title') or str(identifier)}
    return {'id':None, 'title':'Не указан в сохранённых данных перечня'}


def _rows(path, metadata):
    from .drawing_provenance import load_context, quantity_source
    drawing_context = load_context(Path(path).parent)
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = book['Данные'] if 'Данные' in book.sheetnames else book.active
        header = [str(c or '').strip() for c in next(sheet.iter_rows(values_only=True))]
        required = ['Шифр ТСН','Наименование расценки/ресурса','Ед. изм.','Объём работ','ЗП','ЭМ','МР','Стоимость']
        if not all(name in header for name in required):
            raise ValueError('Не распознаны столбцы сформированного перечня')
        group = ''
        part = ''
        group_id = 0
        rows = []
        source_rows = list(sheet.iter_rows(min_row=2, values_only=True))
        # Repeated resource codes/titles can belong to different operations.
        # Use metadata order only when the entire group's row identities agree.
        metadata_groups = {}
        for heading, work, facts in metadata:
            metadata_groups.setdefault(_norm(heading), []).append((work, facts))
        source_groups, current = {}, None
        for source_row, row in enumerate(source_rows, 2):
            code = str(row[header.index('Шифр ТСН')] or '').strip()
            title = str(row[header.index('Наименование расценки/ресурса')] or '').strip()
            if not code and title and not title.upper().startswith('ИТОГО'):
                current = source_row
                source_groups[current] = (_norm(title), [])
            elif code and current is not None:
                source_groups[current][1].append((code, _norm(title)))
        aligned = {}
        # The AR exporter preserves order within a building part. Repeated
        # headings may describe different marks, including left/right doors.
        blocks = {}
        for key, (heading, signatures) in source_groups.items():
            if signatures:
                blocks.setdefault(heading, []).append((key, signatures))
        for heading, group_blocks in blocks.items():
            candidates = metadata_groups.get(heading, [])
            if len(group_blocks) > 1 and (len({f.get('part') for _, f in candidates}) != 1
                                          or not all(w.get('architecture_operation') for w, _ in candidates)):
                continue
            signatures = [sig for _, block in group_blocks for sig in block]
            if signatures == [(str(w.get('pressmark') or '').strip(), _norm(w.get('title'))) for w, _ in candidates]:
                ordered = iter(candidates)
                for key, block in group_blocks:
                    aligned[key] = iter([next(ordered) for _ in block])
        for source_row, row in enumerate(source_rows, 2):
            d = {name: row[header.index(name)] for name in required}
            code, title = str(d['Шифр ТСН'] or '').strip(), str(d['Наименование расценки/ресурса'] or '').strip()
            if not code:
                if title and not title.upper().startswith('ИТОГО'):
                    if re.fullmatch(r'(?:ПОДЗЕМНАЯ|НАДЗЕМНАЯ|ЦОКОЛЬНАЯ|ЦОКОЛЬ)\s*(?:ЧАСТЬ)?', title.upper()):
                        part = title
                    group = title
                    group_id = source_row
                    rows.append({'heading':title})
                continue
            matches = [(w,f) for h,w,f in metadata if str(w.get('pressmark') or '') == code and _norm(h) == _norm(group)]
            if len(matches) > 1:
                matches = [(w,f) for w,f in matches if _norm(w.get('title')) == _norm(title)]
            work, facts = matches[0] if len(matches) == 1 else ({}, {'name':group})
            if group_id in aligned:
                work, facts = next(aligned[group_id])
            elif matches:
                # An ambiguous resource still retains facts shared by all
                # candidates, without assigning it an invented operation.
                facts = {key: value for key, value in matches[0][1].items()
                         if all(other.get(key) == value for _, other in matches)}
            work = dict(work)
            if 'Источник объёма' in header:
                from .quantity_provenance import text
                source = text(row[header.index('Источник объёма')])
                if source:
                    work['volume_source'] = source
            from .quantity_provenance import text
            if not text(work.get('volume_source')) and work.get('_replayed_quantity') is not None:
                import math
                saved = number(d['Объём работ'])
                if saved is not None and math.isclose(float(saved), work['_replayed_quantity'], abs_tol=1e-8, rel_tol=1e-9):
                    work['volume_source'] = work.get('_replayed_source')
            if drawing_context:
                value = number(d['Объём работ'])
                work['volume_source'] = quantity_source(
                    drawing_context, value, title, work.get('volume_source', ''),
                    dict(facts, name=facts.get('name') or group), code)
            facts = dict(facts)
            if not facts.get('part'):
                facts['part'] = part
            rows.append({'code':code,'title':title,'unit':d['Ед. изм.'],
                         'quantity_exact':float(number(d['Объём работ'])) if number(d['Объём работ']) is not None else None,
                         'amounts':{k:money(number(d[c])) for k,c in [('labor','ЗП'),('machines','ЭМ'),('materials','МР')]},
                         'source_total':money(number(d['Стоимость'])), 'group':group,'group_id':group_id,'source_row':source_row,
                         'work':work,'facts':facts})
        if any(row.get('code') == 'ВОР: стержни' for row in rows):
            _restore_bar_rates(rows, Path(path).parent)
        return rows
    finally:
        book.close()


def _restore_bar_rates(rows, folder):
    """Reprice saved IFC lists without rewriting their source Excel."""
    from .works_final_selector import _price_shared_bars, _get_building_height
    groups = {}
    for row in rows:
        if 'work' in row:
            groups.setdefault(row['group_id'], []).append(row['work'])
    entries = []
    for row in rows:
        if row.get('code') != 'ВОР: стержни' or not row['work'].get('source_only'):
            continue
        entries.append(dict(source_only=True, element=row['facts'], part=row['facts'].get('part'),
                            selected_works=groups[row['group_id']]))
    tables = _json(folder / 'Подобранные_работы.json').get('tables', [])
    height = _get_building_height(folder)
    _price_shared_bars(entries, tables, height)
    for row in rows:
        if row.get('code') == 'ВОР: стержни' and str(row['work'].get('pressmark')).startswith('3.'):
            work = row['work']
            row.update(code=work['pressmark'], title=work['title'], unit=work['unit_of_measure'])


def _details(folder, rows, period):
    """Fetch base prices and indices strictly for the saved selected period."""
    details = {}
    rates = _json(folder / 'Подобранные_работы.json')
    if str(rates.get('period_id')) == str(period['id']):
        details.update({code: detail for code, detail in (rates.get('resources') or {}).items()
                        if detail.get('pressmark') == code and str(detail.get('period_id')) == str(period['id'])})
    ids = {str(w.get('pressmark')):w.get('id') for table in rates.get('tables', []) for w in table.get('works', [])}
    for row in rows:
        if 'code' not in row:
            continue
        work = row['work']
        if work.get('_price_detail') and str(work.get('_price_period_id')) == str(period['id']):
            details[row['code']] = work['_price_detail']
        ids[row['code']] = ids.get(row['code']) or (None if rates.get('force_period_prices') else work.get('work_id'))
    cache_path = folder / '.estimate_rate_details.json'
    cached = _json(cache_path)
    if str(cached.get('period_id')) == str(period['id']):
        for code,detail in (cached.get('details') or {}).items():
            if code not in details and (not cached.get('ids') or str(cached['ids'].get(code)) == str(ids.get(code))):
                details[code]=detail
    wanted = {row['code']:ids.get(row['code']) for row in rows if 'code' in row and row['code'] not in details}
    if period['id'] and any(wanted.values()):
        from .works_fetcher import fetch_work_details
        fetched = fetch_work_details(sorted({int(v) for v in wanted.values() if v}), int(period['id']))
        for code, wid in wanted.items():
            detail = fetched.get(int(wid)) if wid else None
            if detail and str(detail.get('pressmark') or code) == code:
                details[code] = detail
        cache_path.write_text(json.dumps({'period_id':period['id'],'details':details,'ids':ids},ensure_ascii=False),encoding='utf-8')
    return details


def _extra(folder, document_paths=None):
    result = {}
    from .architecture.document_context import load as load_architecture_documents
    result['_architecture_document_records'] = load_architecture_documents(folder)[0] or load_architecture_documents(folder.parent)[0]
    from .coefficient_evidence import factory_painted_records
    result['_architecture_document_records'].extend(factory_painted_records(folder, document_paths))
    selection = _json(folder / 'Подобранные_таблицы_работ.json')
    resolved = selection.get('global_constants') or {}
    applied = [item.get('applied_constants') or {} for item in selection.get('elements', [])]
    common = {}
    for key in {key for values in applied for key in values}:
        values = [values.get(key) for values in applied]
        if values and values[0] is not None and all(value == values[0] for value in values):
            common[key] = values[0]
    if common or resolved:
        result['Параметры расчёта модели и документов'] = dict(common,**resolved)
    for name in ('works_constants.json','IFC_глобальные_константы.json','ПОС_глобальные_константы.json','ПЗ_глобальные_константы.json','pd_full.json','ПД_характеристики_элементов.json','ПД_параметры.json'):
        path = folder / name
        if not path.exists():
            path = folder.parent / name
        value = _json(path)
        if value:
            result[name] = value
    parameters = _json(folder / 'Параметры_проекта_ВОР.json')
    for key in ('location_zone', 'work_conditions', 'budget_funding', 'conditions_notice'):
        if parameters.get(key):
            result['_' + key] = parameters[key]
    if parameters.get('sources'):
        result['_project_fact_sources'] = parameters['sources']
    from .coefficient_evidence import document_excerpts
    excerpts = document_excerpts(folder, document_paths)
    if excerpts:
        result['Фрагменты проектных документов'] = excerpts
    return result


def _coefficients(row, extra, model_state=None):
    from . import tsn_coeffs
    match = re.match(r'^3\.(\d+)-',row['code'])
    if match and not any(str(doc.get('code','')).endswith('-'+match[1]) for doc in tsn_coeffs.docs()):
        raise ValueError('Не загружен сборник ТСН для проверки поправок этой расценки')
    facts = dict(row['facts'], **(row['work'].get('vor_facts') or {}))
    saved = row['work'].get('tsn_coeffs') or []
    existing = {(item.get('doc'), str(item.get('clause')), item.get('resource'), item.get('condition')) for item in saved}
    collection = tsn_coeffs.candidates(row['code'])
    covered = bool(saved and row['work'].get('tsn_coefficients_check') in ('checked', 'needs_data')) and all(
        (doc, str(item.get('clause')), item.get('applies_to_resource'), item.get('condition')) in existing
        for doc, item in collection)
    model_extra = {key: value for key, value in extra.items() if key != '_architecture_document_records'}
    generated = tsn_coeffs.decide(row['code'], row['title'], facts, row['work'].get('quantity') or {}, model_extra, model_state=model_state, exclude_location=bool(extra.get('_location_zone')),
                                  skip_collection=covered, work_context=row.get('work')) if not saved or extra.get('_tsn_addition') or not covered else []
    decisions = list(saved)
    decisions.extend(item for item in generated if (item.get('doc'), str(item.get('clause')), item.get('resource'), item.get('condition')) not in existing)
    canonical = {(doc,str(item.get('clause')),item.get('applies_to_resource')):item for doc,item in
                 collection + tsn_coeffs.general_candidates(row['code'],extra.get('_tsn_addition'),row['title'])}
    out = []
    zone = tsn_coeffs.LOCATION_ZONES.get(extra.get('_location_zone'))
    for decision in decisions:
        item = canonical.get((decision.get('doc'),str(decision.get('clause')),decision.get('resource')))
        if item:
            from .architecture.coefficient_selection import _room_height_guard
            decision = _room_height_guard(tsn_coeffs.guard_missing_evidence(dict(decision)), item.get('condition') or '', row['title'], facts)
            work = dict(row.get('work') or {})
            if extra.get('_architecture_document_records') and (decision.get('decision') == 'да' or
                    decision.get('doc') == 'ТСН-2001.3-9' and str(decision.get('clause')) == 'Приложение 2, п. 4'):
                from .architecture.document_context import enrich
                element = {'name': facts.get('Имя') or facts.get('Name') or '', 'material': facts.get('Материал') or '',
                           'ifc_class': facts.get('IfcClass') or facts.get('Тип элемента') or '', 'row': facts}
                evidence = enrich(element, extra['_architecture_document_records']).get('document_evidence') or []
                work['document_evidence'] = [*(work.get('document_evidence') or []), *evidence]
            matched = sorted((e for e in work.get('document_evidence') or [] if e.get('match_strength') == 'exact_type'),
                             key=lambda e: e.get('source') == 'ВОР')
            if matched:
                decision['matched_evidence'] = matched
            decision = tsn_coeffs.guard_work_condition(decision, row['title'], facts, work)
            is_geographic = decision.get('doc') == 'ТСН-2001.12' and str(decision.get('clause', '')).startswith('3.4.30.')
            if is_geographic and zone:
                if str(decision['clause']).split('.')[-1] != zone[0]:
                    decision.update(decision='нет', why='Расположение по параметрам расчёта: ' + zone[1])
                else:
                    decision['why'] = str(decision.get('why') or '') + '; расположение по параметрам расчёта: ' + zone[1]
            budget_required = is_geographic and bool(re.search(r'с привлечением средств бюджета города Москвы', item.get('condition') or '', re.I))
            if is_geographic and (not zone or str(decision['clause']).split('.')[-1] == zone[0]):
                conditions = extra.get('_work_conditions')
                funding = extra.get('_budget_funding')
                notice = extra.get('_conditions_notice')
                if conditions == 'yes' and notice == 'yes':
                    decision.update(decision='неясно', why='Ответы пользователя противоречат друг другу: условия подтверждены, но указано уведомление об их отсутствии')
                elif conditions == 'no' or notice == 'yes' or (budget_required and funding == 'no'):
                    decision.update(decision='нет', why='Пользователь указал отсутствие усложнённых условий, уведомление об их отсутствии или отсутствие бюджетного финансирования')
                else:
                    if zone and decision.get('decision') != 'да':
                        decision['why'] = 'Расположение по параметрам расчёта: ' + zone[1] + '; применимость коэффициента к работе требует проверки'
                    sources = extra.get('_project_fact_sources') or {}
                    if conditions == 'yes':
                        decision['why'] = str(decision.get('why') or '') + ('; усложнённые условия предположительны, проверьте' if (sources.get('work_conditions') or {}).get('inferred') else '; усложнённые условия подтверждены пользователем')
                    if budget_required and funding == 'yes':
                        decision['why'] = str(decision.get('why') or '') + ('; бюджетное финансирование предполагается, проверьте' if (sources.get('budget_funding') or {}).get('inferred') else '; бюджетное финансирование подтверждено пользователем')
            if decision.get('doc') == 'ТСН-2001.12' and decision.get('decision') == 'да':
                # Require literal project evidence; the model cannot invent a source or condition.
                why = str(decision.get('why') or '')
                quotes = re.findall(r'«([^»]{5,})»', why)
                sources = {(source.upper(), page) for source, page in re.findall(
                    r'(ПОС|ПЗ|ПД)\s*[,;:]?\s*(?:стр\.?|страниц\w*)\s*(\d+)', why, re.I)}
                enough = 0 if is_geographic and zone and extra.get('_work_conditions') == 'yes' else 2 if is_geographic and not zone else 1
                def evidence(value):
                    if isinstance(value, dict):
                        if (str(value.get('src') or '').upper(), str(value.get('page') or '')) in sources:
                            yield re.sub(r'\s+', ' ', str(value.get('quote') or '')).casefold()
                        for child in value.values():
                            yield from evidence(child)
                    elif isinstance(value, list):
                        for child in value:
                            yield from evidence(child)
                excerpts = list(evidence(extra))
                valid_quotes = len(quotes) >= enough and all(
                    any(re.sub(r'\s+', ' ', quote).casefold() in excerpt for excerpt in excerpts) for quote in quotes)
                if valid_quotes and str(decision.get('clause', '')).startswith('3.4.30.'):
                    quoted = ' '.join(quotes)
                    valid_quotes = bool((zone or re.search(r'МКАД|ТТК|Садов\w*\s+кольц|Треть\w*\s+транспортн\w*\s+кольц', quoted, re.I))
                                        and (extra.get('_work_conditions') == 'yes' or re.search(r'стесн|усложн|огранич|складирован|логист|действующ\w*\s+(?:технологическ\w*\s+)?оборудован|движени\w*\s+технологическ\w*\s+транспорт', quoted, re.I)))
                    if budget_required:
                        valid_quotes = valid_quotes and bool(extra.get('_budget_funding') == 'yes' or re.search(r'бюджет\w*\s+(?:города\s+)?москв', quoted, re.I))
                if (quotes and not sources) or not valid_quotes:
                    decision.update(decision='неясно', why='Не найдены точные подтверждающие цитаты из проекта с указанием документа и страницы')
            if decision.get('height_check') and facts.get('источник_данных') == 'типовая ВОР' and 'В IFC отсутствуют' in decision.get('why', ''):
                decision['why'] = 'В ВОР нет подтверждённых отметок работ и земли; высота здания не определяет высоту работ'
            condition = str(item.get('condition') or '').lower()
            if decision.get('decision') == 'да' and re.search(r'\bс\s+(?:строительных\s+)?(?:лесов|лестниц)|лесов\s+или\s+лестниц', condition):
                evidence = ' '.join(str(v) for v in facts.values() if isinstance(v, (str, int, float)))
                affirmative = re.search(r'\bс\s+(?:строительных\s+)?(?:лесов|лестниц)', evidence, re.I)
                negated = re.search(r'\b(?:без|не|исключается)\b[^.;]{0,40}\bс\s+(?:строительных\s+)?(?:лесов|лестниц)', evidence, re.I)
                if not affirmative or negated:
                    decision.update(decision='неясно', why='Нет подтверждения работы с лесов или лестниц в исходных данных')
            ambiguous = item.get('manual_review') or (item.get('from_text') and len(set(tsn_coeffs._COEF_RE.findall(item.get('condition') or ''))) > 1)
            if decision.get('doc') == 'ТСН-2001.12':
                decision['condition'] = f"Редакция с дополнением {extra.get('_tsn_addition')}. " + str(item.get('condition') or '')
            out.append(dict(decision, coefficients=item.get('coefficients') or {}, ambiguous=bool(ambiguous),
                            resource=item.get('applies_to_resource'), source_page=item.get('source_page'), exclusive_group=item.get('exclusive_group')))
    confirmed_zones = [item for item in out if item.get('doc') == 'ТСН-2001.12' and str(item.get('clause', '')).startswith('3.4.30.') and item.get('decision') == 'да']
    if len(confirmed_zones) > 1:
        for item in confirmed_zones:
            item.update(decision='неясно', why='Неоднозначно определено расположение объекта относительно транспортных колец')
    return out


def _resource_links():
    """Read explicit work/resource relationships, never infer from row proximity."""
    import pandas as pd
    from src.core.config import load_config
    try:
        table = pd.read_excel(load_config().KOEFS_PATH)
        required = {'Шифр ТСН','Шифр\nресурса'}
        if not required.issubset(table.columns):
            return set()
        return {(str(parent).strip(),str(resource).strip())
                for parent,resource in table[['Шифр ТСН','Шифр\nресурса']].itertuples(index=False,name=None)
                if pd.notna(parent) and pd.notna(resource)}
    except (OSError,ValueError):
        logger.warning('Не удалось прочитать связи работ и ресурсов из справочника')
        return set()


def _resource_matches_work(resource, work):
    """Recognize specific material/operation pairs, not generic shared words."""
    material, operation = _norm(resource['title']), _norm(work['title'])
    if re.search(r'\bсва[йияе]', material) and re.search(r'погружени\w*.*сва[йияе]', operation):
        return True
    if re.search(r'смес[ьи]\s+бетон|бетон\w*\s+смес',material):
        return bool(re.match(r'бетонирование(?:\s|$)|устройство\s+бетонн\w*\s+подготов',operation))
    if 'арматур' in material and re.search(r'заготов|сталь|каркас|сетк',material):
        if not re.match(r'установка\s+.*(?:арматур|отдельн\w*\s+стержн)',operation):
            return False
        # Loose bars must not be charged to installing assembled cages/meshes.
        if re.search(r'не\s+собран\w*\s+в\s+каркас',material):
            return bool(re.search(r'отдельн\w*\s+стержн',operation))
        return True
    if re.match(r'марши\s+лестничные',material):
        return operation.startswith('установка лестничных маршей')
    if 'плиты из минеральной ваты' in material:
        return operation.startswith('теплоизоляция ')
    return False


def _position_groups(rows, *, resource_links=None):
    """Resolve catalog links first, then unambiguous material/operation pairs."""
    if any('estimate_id' in row for row in rows):
        children = {}
        for row in rows:
            if row.get('estimate_parent_id') is not None:
                children.setdefault(row['estimate_parent_id'], []).append(row)
        return [(row, children.get(row.get('estimate_id'), [])) for row in rows
                if row.get('estimate_parent_id') is None]
    links = _resource_links() if resource_links is None else resource_links
    groups = []
    section = []

    def finish():
        entries = [(record,[]) for record in section]
        attached = set()
        for resource,_ in entries:
            if not is_resource_code(resource['code']):
                continue
            resource.pop('resource_parent_basis',None)
            resource.pop('resource_parent_issue',None)
            works = [(parent,children) for parent,children in entries
                     if not is_resource_code(parent['code'])
                     and parent.get('group_id',parent.get('group')) == resource.get('group_id',resource.get('group'))]
            declared_parent = (resource.get('work') or {}).get('parent_work')
            candidates = [(parent,children) for parent,children in works
                          if _norm(parent['title']) == _norm(declared_parent)] if declared_parent else [
                              (parent,children) for parent,children in works if (parent['code'],resource['code']) in links]
            basis = ('Работа ресурса сохранена в исходном перечне.' if declared_parent else
                     'Связь работы и ресурса указана в справочнике.')
            if not candidates and not declared_parent:
                candidates = [(parent,children) for parent,children in works
                              if _resource_matches_work(resource,parent)]
                basis = 'Ресурс отнесён к единственной подходящей работе этой группы по назначению материала и виду операции.'
            if len(candidates) == 1:
                resource['resource_parent_basis'] = basis
                candidates[0][1].append(resource)
                attached.add(id(resource))
            elif len(candidates) > 1:
                resource['resource_parent_issue'] = 'Подходят несколько работ этой группы: '+', '.join(parent['code'] for parent,_ in candidates)+'. Уточните, как распределить количество ресурса между ними.'
        groups.extend(entry for entry in entries if id(entry[0]) not in attached)
        section.clear()

    for record in rows:
        if 'heading' in record:
            finish()
            groups.append((record,[]))
        else:
            section.append(record)
    finish()
    return groups


def _confirmed_structural_zone(row, extra):
    """Apply a confirmed project-wide zone to clearly identified structural works."""
    from . import tsn_coeffs
    zone = tsn_coeffs.LOCATION_ZONES.get(extra.get('_location_zone'))
    sources = extra.get('_project_fact_sources') or {}
    if not zone or extra.get('_work_conditions') != 'yes' or extra.get('_conditions_notice') == 'yes':
        return None
    if not re.match(r'^3\.\d+-', row['code']):
        return None
    facts = row.get('facts') or {}
    context = ' '.join([str(row.get('title') or ''), str(row.get('group') or ''),
                        *(str(part) for part in (facts.get('path') or []))])
    if re.search(r'железнодорожн\w*[^.;]{0,80}тоннел|автодорожн\w*[^.;]{0,80}тоннел|гидротехническ\w*[^.;]{0,80}тоннел|подземн\w*\s+транспортн\w*\s+развяз|подземн\w*[^.;]{0,30}метрополитен', context, re.I):
        return None
    if extra.get('_tsn_addition') == 77:
        if re.search(r'сантех|электротех|отделочн', context, re.I):
            return None
        if re.search(r'внутренн\w*\s+(?:гидроизоляц|работ)', context, re.I):
            return None
        structural = re.match(r'^3\.(?:5|6)-', row['code']) and re.search(r'бетон|опалуб|арматур|сва[йияе]', row['title'], re.I)
        waterproofing = (re.match(r'^3\.8-', row['code']) and re.search(r'гидроизоляц', row['title'], re.I)
                         and re.search(r'стен|фундамент', row['title'], re.I))
        if not (structural or waterproofing or re.search(r'наружн|внешн|под\s+фундамент', context, re.I)):
            return None
    candidate = next((item for doc, item in tsn_coeffs.general_candidates(row['code'], extra.get('_tsn_addition'), row['title'])
                      if doc == 'ТСН-2001.12' and str(item.get('clause')) == '3.4.30.' + zone[0]), None)
    if not candidate:
        return None
    condition_source = sources.get('work_conditions') or {}
    if condition_source.get('rule') == 'appendix_requirement':
        appendix = candidate.get('appendix', '')
        if not appendix or not any(ref in condition_source['quote'] for ref in re.findall(r'12\.00\.01\.11\.00[123]|8\.[345]', appendix)):
            return None
    needs_budget = bool(re.search(r'с привлечением средств бюджета города Москвы', candidate.get('condition') or '', re.I))
    if (sources.get('work_conditions') or {}).get('inferred'):
        return None
    if needs_budget and (extra.get('_budget_funding') != 'yes' or (sources.get('budget_funding') or {}).get('inferred')):
        return None
    def confirmation(key, label):
        item = sources.get(key) or {}
        if item.get('rule'):
            return f"{item['reason']} {item['source']}: «{item['quote']}»"
        return label + ((' предположительно по документу ' if item.get('inferred') else ' по документу ') + item['source'] + ': «' + item['quote'] + '»' if item.get('source') and item.get('quote') else (' предположительно, прямого подтверждения нет' if item.get('inferred') else (' подтверждено пользователем' if key == 'budget_funding' else ' подтверждены пользователем')))
    why = 'расположение по параметрам расчёта: ' + zone[1] + '; ' + confirmation('work_conditions', 'усложнённые условия')
    if candidate.get('appendix'):
        why = candidate['appendix'] + '; ' + why
    if needs_budget:
        why += '; ' + confirmation('budget_funding', 'бюджетное финансирование')
    return {'doc':'ТСН-2001.12', 'clause':candidate['clause'],
            'condition':f"Редакция с дополнением {extra.get('_tsn_addition')}. " + candidate['condition'],
            'coefficients':candidate['coefficients'], 'coef':tsn_coeffs.coef_text(candidate),
            'decision':'да', 'why':why, 'source_page':candidate.get('source_page')}


def _row_decisions(rows, extra, provider, model_state, warnings, progress=None):
    if (extra.get('_tsn_addition') == 81 and extra.get('_location_zone') == 'outside'
            and any(str(row.get('code', '')).startswith('3.') for row in rows)):
        source = (extra.get('_project_fact_sources') or {}).get('work_conditions') or {}
        evidence = ''
        if (extra.get('_work_conditions') == 'yes' and source.get('source')
                and not source.get('inferred') and extra.get('_conditions_notice') != 'yes'):
            evidence = f" Условия работ — {source['source']}."
        warnings.append('ТСН-2001.12, доп. 81, п. 3.4.30 «в», приложение 8, п. 8.5 (12.00.01.11.003). '
                        'Коэффициент 1,1 не применён. Объект за МКАД, зона применения — между ТТК и МКАД.' + evidence)
    decisions={}
    by_input={}
    for index,row in enumerate(rows):
        if 'code' not in row or is_resource_code(row['code']):
            continue
        if progress:
            progress(index, len(rows), row['code'])
        try:
            if provider:
                found = provider(row, extra)
            else:
                key = json.dumps([row['code'], row['title'], row['facts'], row['work']], ensure_ascii=False, sort_keys=True, default=str)
                if key not in by_input:
                    by_input[key] = _coefficients(row, extra, model_state)
                found = [dict(item) for item in by_input[key]]
                if any(item.get('model_error') for item in found):
                    warnings.append(f"{row['code']}: ответ модели неполный. Повторите проверку неподтверждённых поправок.")
        except Exception as exc:
            logger.warning('Поиск поправок %s: %s',row['code'],exc)
            found=[]
            warnings.append(f"{row['code']}: не удалось завершить проверку поправочных коэффициентов. Повторите поиск; до проверки возможные дополнительные поправки не учтены.")
        if not provider:
            from . import tsn_coeffs
            from .work_height import height_decisions
            found = height_decisions(row['code'],row['title'],row['facts'],tsn_coeffs.candidates(row['code']),found)
            confirmed = _confirmed_structural_zone(row, extra)
            from .tsn_coeffs import LOCATION_ZONES, general_candidates
            zone = LOCATION_ZONES.get(extra.get('_location_zone'))
            clause = '3.4.30.' + zone[0] if zone else None
            candidate = next((item for doc, item in general_candidates(row['code'], extra.get('_tsn_addition'), row['title'])
                              if doc == 'ТСН-2001.12' and item.get('clause') == clause), None)
            if zone:
                found = [d for d in found if not (d.get('doc') == 'ТСН-2001.12' and str(d.get('clause', '')).startswith('3.4.30.'))]
            if candidate:
                if confirmed:
                    found.append(confirmed)
                elif (extra.get('_work_conditions') != 'no' or ((extra.get('_project_fact_sources') or {}).get('work_conditions') or {}).get('inferred')) and extra.get('_conditions_notice') != 'yes':
                    reason = 'Расположение указано, но условия или применимость коэффициента к этой работе требуют проверки'
                    if (extra.get('_work_conditions') == 'yes' and not extra.get('_budget_funding')
                            and 'с привлечением средств бюджета города Москвы' in candidate['condition']):
                        reason = 'Усложнённые условия подтверждены. Для этой редакции требуется подтверждение участия бюджета Москвы.'
                    found.append({'doc':'ТСН-2001.12', 'clause':clause, 'decision':'неясно',
                                  'why':reason,
                                  'condition':candidate.get('condition'), 'coefficients':candidate.get('coefficients') or {},
                                  'source_page':candidate.get('source_page')})
        decisions[index]=found
    parents = {}
    for parent, resources in _position_groups(rows):
        if 'code' in parent:
            for resource in resources:
                parents[id(resource)] = parent
    indices = {id(row):index for index,row in enumerate(rows)}
    for index,row in enumerate(rows):
        if 'code' not in row or not is_resource_code(row['code']):
            continue
        parent = parents.get(id(row))
        found = decisions.get(indices[id(parent)],[]) if parent is not None else []
        decisions[index]=[dict(d,coefficients={'material_consumption':d.get('coefficients',{}).get('material_consumption')})
                          for d in found if d.get('resource') and _norm(d['resource']) in _norm(row['title'])]
    return decisions


def _corrections(decisions, row):
    products = {k:Decimal(1) for k in ('labor','machines','materials')}
    notes = {k:[] for k in products}
    applied = {k:[] for k in products}
    def short(text, limit=180):
        text = re.sub(r'\s+', ' ', str(text or '')).strip()
        return text if len(text) <= limit else text[:limit].rstrip() + '…'
    fields = {'labor_and_wages':'labor','machine_operation':'machines','material_consumption':'materials'}
    seen = set()
    groups = {}
    for d in decisions:
        group = d.get('exclusive_group')
        if d.get('doc') == 'ТСН-2001.12' and str(d.get('clause', '')).startswith('3.4.30.'):
            group = 'location'
        if group and d.get('decision') == 'да':
            groups.setdefault((d.get('doc'), group), set()).add((d.get('clause'), d.get('resource')))
    for d in decisions:
        from .tsn_coeffs import guard_work_condition
        d = guard_work_condition(d, row.get('title'), row.get('facts'), row.get('work'))
        group = d.get('exclusive_group') or ('location' if d.get('doc') == 'ТСН-2001.12' and str(d.get('clause', '')).startswith('3.4.30.') else None)
        conflict = group and len(groups.get((d.get('doc'), group), ())) > 1
        identity = (d.get('doc'),d.get('clause'),d.get('resource'))
        if identity in seen:
            continue
        seen.add(identity)
        if d.get('decision') == 'нет':
            continue
        for field,key in fields.items():
            factor = number(d.get('coefficients', {}).get(field))
            if factor is None:
                continue
            why = d.get('why') or 'Условие не подтверждено исходными данными'
            if d.get('height_check'):
                parts = why.replace('IFC','модели здания').split(';')
                if len(parts) > 1 and re.search(r'[A-Za-z_]',parts[1]):
                    parts[1] = ' отметки взяты из модели здания'
                why = ';'.join(parts)
            factor_text = str(factor).replace('.',',')
            text = f"Коэффициент: {factor_text}. Сборник: {d.get('doc')}, пункт {d.get('clause')}" + (f", стр. {d['source_page']}" if d.get('source_page') else '')
            why = re.sub(r'«([^»]+)»', lambda match: '«' + short(match.group(1), 120) + '»', why)
            text += f". Условие: {short(d.get('condition'))}. Основание: {why}."
            eligible = d.get('decision') == 'да' and bool(d.get('why')) and factor > 0 and not d.get('ambiguous')
            if conflict:
                eligible = False
                text += ' Одновременно подтверждены взаимоисключающие условия; требуется проверка.'
            if d.get('ambiguous'):
                text += ' Условие или значение коэффициента требует ручной проверки по сборнику.'
            is_resource=is_resource_code(row['code']) or bool((row.get('work') or {}).get('is_resource'))
            if key == 'materials' and d.get('resource') and (not is_resource or _norm(d['resource']) not in _norm(row['title'])):
                eligible = False
                text += ' Поправка относится к отдельному ресурсу; к общей сумме МР не применяется.'
            text += (' Применено по предполагаемым условиям; проверьте.' if re.search(r'предполож|предполага', why, re.I) else ' Условие подтверждено.') if eligible else ' Не применяется автоматически: условие не подтверждено.'
            if d.get('customer_comparison') and eligible:
                notes[key].insert(0, why)
            else:
                notes[key].append(text)
            if eligible:
                products[key] *= factor
                applied[key].append(factor_text)
    for key, factors in applied.items():
        if len(factors) > 1:
            notes[key].insert(0, 'Итоговый коэффициент: ' + ' × '.join(factors) + ' = ' + str(products[key]).replace('.', ',') + '.')
    return products, notes


def _summarize_correction_notes(notes):
    groups, output = {}, []
    for note in dict.fromkeys(notes):
        prefix, separator, reason = str(note).partition('. Основание: ')
        if not separator or not prefix.startswith('Коэффициент: '):
            output.append(note)
            continue
        state = ('not_applied' if 'Коэффициент не применён' in reason or 'Не применяется автоматически' in reason
                 else 'assumed' if 'Применено по предполагаемым' in reason else 'applied')
        key = (prefix, state)
        if key not in groups:
            groups[key] = [len(output), 1]
            output.append(note)
        else:
            groups[key][1] += 1
    for index, count in groups.values():
        if count > 1:
            output[index] = output[index].replace('. Основание: ', '. Пример основания: ', 1)
            output[index] += f' Разных обоснований для объединённых строк: {count}; подробности сохранены в данных сметы.'
    return output


def _unit_rate(row, detail, key):
    fields = {'labor':('cur_salary','curSalary'), 'machines':('cur_operation_of_machines','curOperationOfMachines'),
              'materials':('cur_cost_of_material_resources','curCostOfMaterialResources')}
    snake, camel = fields[key]
    if row['work'].get(snake) is not None:
        return row['work'][snake]
    return detail.get(camel)


def _customer_comparison_220(result, folder):
    """Standing customer instruction for the structural IFC estimate at this site only."""
    from .estimate_formulas import period_method, period_addition
    from .vor_generation.formation_cache import digest

    if (result.get('processing_type') not in ('AR', 'KR') or result.get('typical_vor_estimate')
            or period_method(result['period']) != 220 or period_addition(result['period']) != 81):
        return
    models = list((folder.parent / 'original').glob('*.[iI][fF][cC]'))
    if not models:
        return
    address = re.sub(r'[\s.,]+', '', (result.get('project_address') or '').casefold())
    if address:
        if not re.fullmatch(r'(?:г?москва)?(?:ул(?:ица)?)?главмосстроя(?:ул(?:ица)?)?(?:влд?|владение|д|дом)1', address):
            return
    elif len(models) != 1 or digest(models[0]) != 'f7583f18163c20ea971c6280768d3fb91f6f3aed7e681d2cc876f891af7c7d71':
        return

    reason = ('Коэффициент 1,1 принят для сопоставления из исходной сметы заказчика '
              '«Смета Главмосстроя», индекс 220, доп. 81 (86 позиций, пример — строки 22–27). '
              'Основание в смете заказчика — гл. 12, прил. 8, п. 8.5 (12.00.01.11.003). '
              'Применимость по расположению объекта за МКАД не подтверждена.')
    applied = False
    for row in result['rows']:
        if not row.get('code', '').startswith('3.') or not row.get('quantity_exact') or row['work'].get('is_resource'):
            continue
        decisions = row['decisions']
        if any(d.get('decision') == 'да' and (d.get('customer_comparison') or
               str(d.get('clause', '')).startswith('3.4.30') or d.get('exclusive_group') == 'location')
               for d in decisions):
            continue
        decisions.append(dict(doc='Смета заказчика', clause='8.5 приложения 8 главы 12 (12.00.01.11.003)',
                              customer_comparison=True, decision='да', why=reason,
                              condition='Сопоставление на условиях сметы заказчика',
                              coefficients={'labor_and_wages': 1.1, 'machine_operation': 1.1}))
        for key in ('labor', 'machines'):
            component = row['components'][key]
            component['correction'] = float(number(component['correction']) * Decimal('1.1'))
            component['notes'].insert(0, reason)
        if row.get('driver_correction') is not None:
            row['driver_correction'] = float(number(row['driver_correction']) * Decimal('1.1'))
        applied = True
    if applied:
        result['warnings'] = [w for w in result['warnings'] if not w.startswith('ТСН-2001.12, доп. 81, п. 3.4.30 «в», приложение 8, п. 8.5')] + [reason]
        result['estimate_source_description'] = (result.get('estimate_source_description') or 'Основание: перечень работ по модели IFC и документам') + '. К = 1,1 из сметы заказчика для сопоставления.'


def prepare(folder, *, project_name='', project_address='', detail_provider=None, coefficient_provider=None, progress=None, document_paths=None, ifc_run=None, source_rows=None):
    folder = Path(folder)
    source = source_file(folder)
    data, metadata = _metadata(folder)
    period = _period(folder, data)
    if source_rows is None:
        source_rows = _rows(source, metadata)
    from .coefficient_evidence import attach_opening_hosts
    attach_opening_hosts(ifc_run or folder, source_rows)
    saved_rates = _json(folder / 'Подобранные_работы.json')
    if saved_rates.get('force_period_prices'):
        from .vor_generation.rates import rate_quantity
        units = {str(work.get('pressmark')): work.get('unitOfMeasure')
                 for table in saved_rates.get('tables', []) for work in table.get('works', [])}
        units.update({code: detail.get('unitOfMeasure') for code, detail in saved_rates.get('resources', {}).items()})
        for row in source_rows:
            if 'code' not in row:
                continue
            actual = units.get(row['code'])
            if actual and row['unit'] != actual:
                row['quantity_exact'] = rate_quantity(row['quantity_exact'], row['unit'], actual)
                row['unit'] = actual
            row['amounts'] = {key: None for key in row['amounts']}
            row['source_total'] = None
            for key in ('cur_salary', 'cur_operation_of_machines', 'cur_cost_of_material_resources', '_price_detail', '_price_period_id'):
                row['work'].pop(key, None)
    _apply_mix_allowance(source_rows)
    if not any('code' in row for row in source_rows):
        raise ValueError('Сформированный перечень пока не содержит работ для сметной формы')
    details = (detail_provider or _details)(folder, source_rows, period)
    group_winters = {}
    for row in source_rows:
        if not str(row.get('code', '')).startswith('3.'):
            continue
        detail = details.get(row['code']) or {}
        for key in ('baseWinterRisePriceMat', 'winterRisePriceMat'):
            value = number(detail.get(key))
            if value is not None and value > 0:
                group_winters.setdefault((row['group_id'], key), set()).add(value)
    extra = _extra(folder, document_paths)
    from . import tsn_coeffs
    kind = (extra.get('_project_fact_sources') or {}).get('construction_kind', {}).get('value')
    extra['_repair_project_mentions'] = (kind != 'new' if kind else bool(tsn_coeffs._REPAIR_TERMS.search(
        json.dumps([project_name, extra], ensure_ascii=False, default=str))))
    from .estimate_formulas import period_addition
    extra['_tsn_addition'] = period_addition(period)
    records = []
    warnings = []
    if any(re.match(r'^3\.(?:1|4|5|7|8|9|10|11|12|13|15|26)-', str(row.get('code', ''))) for row in source_rows):
        warnings.append('Для ряда сборников главы 3 загружена только часть поправочных коэффициентов; остальные положения необходимо проверить по исходным сборникам ТСН.')
    for name in ('ПОС_глобальные_константы.json', 'ПЗ_глобальные_константы.json', 'ПД_характеристики_элементов.json'):
        document = extra.get(name) or {}
        if isinstance(document, dict):
            warnings.extend(f'{name}: {message}' for message in document.get('warnings', []) if message)
    from . import tsn_coeffs
    if not tsn_coeffs.general_candidates('3.6-1-1', extra['_tsn_addition']):
        warnings.append('Редакция общих указаний ТСН-2001.12 для выбранного периода не загружена; поправки главы 12 требуют ручной проверки.')
    else:
        warnings.append('Из общих указаний ТСН-2001.12 проверяются пункты 3.4.6, 3.4.16 и 3.4.30; остальные пункты требуют ручной проверки.')
    for row in source_rows:
        if row.get('code') == 'ВОР: стержни':
            warnings.append(f"{row['group']}: нет однозначной расценки на установку стержней ({row['quantity_exact']} т).")
        elif 'Аналог по ' in str((row.get('work') or {}).get('reason')):
            warnings.append(f"{row['code']}: {row['work']['reason']}")
        if row.get('estimate_note'):
            warnings.append(row['estimate_note'])
    source_rows = [row for row in source_rows if not row.get('warning_only')]
    model_state = {}
    decisions_by_row=_row_decisions(source_rows,extra,coefficient_provider,model_state,warnings,progress)
    for row_index,row in enumerate(source_rows):
        if 'code' not in row:
            records.append(row)
            continue
        detail = dict(details.get(row['code']) or {})
        if is_resource_code(row['code']):
            for key in ('baseWinterRisePriceMat', 'winterRisePriceMat'):
                values = group_winters.get((row['group_id'], key), set())
                if number(detail.get(key)) is None and len(values) == 1:
                    if (number(detail.get('costOfMaterialResources')) is None or
                            key == 'winterRisePriceMat' and (number(detail.get('materialInflRate')) or 0) <= 0):
                        if key == 'winterRisePriceMat':
                            warnings.append(f"{row['code']}: индивидуальная индексация недоступна. Зимняя поправка работы не перенесена на готовую стоимость ресурса.")
                        continue
                    detail[key] = float(next(iter(values)))
                    detail['winter_source'] = 'расценка работы в той же группе'
        if row['code'].startswith('3.6-98-'):
            detail = dict(detail, **{key: 1 for key in ('winterRisePrice', 'winterRisePriceMat',
                           'baseWinterRisePrice', 'baseWinterRisePriceMat')})
        decisions=decisions_by_row.get(row_index,[])
        factors, notes = _corrections(decisions, row)
        if any(d.get('decision') == 'неясно' for d in decisions):
            warnings.append(f"{row['code']}: есть поправки с неподтверждёнными условиями; они не применены")
        calculated = {}
        resource = is_resource_code(row['code'])
        for key in factors:
            winter_key = 'winterRisePriceMat' if key == 'materials' else 'winterRisePrice'
            winter = detail.get(winter_key)
            winter = winter if number(winter) is not None and number(winter) > 0 else 1
            amount = 0 if resource and key != 'materials' else row['amounts'][key]
            result = {'value':amount,'status':'unchanged','applied':[]}
            result.update(correction=float(factors[key]), winter=float(winter), notes=notes[key], source_amount=amount,
                          winter_source=number(detail.get(winter_key)) is not None and number(detail.get(winter_key)) > 0)
            calculated[key] = result
        row.update(components=calculated, drivers=None, overhead=None, profit=None,
                   overhead_rate=detail.get('rateOverhead'), profit_rate=detail.get('rateProfit'),
                   decisions=decisions, catalog_detail=detail,
                   unit_rates={key:_unit_rate(row,detail,key) for key in factors},
                   driver_unit_rate=0 if resource else detail.get('curSalaryDrivers'))
        records.append(row)
    from .estimate_consolidation import consolidate
    if not data.get('typical_vor_estimate') and (Path(ifc_run or folder) / 'filtered_elements.xlsx').exists():
        records = consolidate(records, omitted=warnings)
    else:
        records = consolidate(records)
    if not project_address:
        from .pd_parser import _trim_address
        for name in ('ПЗ_глобальные_константы.json', 'ПОС_глобальные_константы.json'):
            document = extra.get(name) or {}
            obj = str((document.get('document') or {}).get('object') or '') if isinstance(document, dict) else ''
            match = re.search(r'по адресу\s*:?\s*(.+)', obj, re.I)
            if match:
                project_address = _trim_address(match.group(1))
                break
    result = {'source':str(source),'project_name':project_name,'project_address':project_address,
              'processing_type':data.get('processing_type'), 'period':period,'rows':records,
              'warnings':list(dict.fromkeys(warnings))}
    if data.get('estimate_source_description'):
        result['estimate_source_description'] = data['estimate_source_description']
    if data.get('typical_vor_estimate'):
        result['typical_vor_estimate'] = True
        review_book = load_workbook(source, read_only=True, data_only=True)
        try:
            if 'Проверка ВОР' in review_book.sheetnames:
                result['vor_review'] = list(review_book['Проверка ВОР'].values)
        finally:
            review_book.close()
    from .vor_comparison import _find_session_dir
    raw = _find_session_dir(str(folder), 'IFC_исходные_параметры.json')
    if raw:
        from .vor_generation.elements import ElementIndex
        from .vor_generation.stair_report import records as stair_records, element_records, completeness
        index = ElementIndex.from_raw_dump(raw)
        result['stairs'] = stair_records(index)
        result['stair_elements'] = element_records(index)
        result['stair_control'] = completeness(result['stairs'])
    from .estimate_formulas import round_costs
    _customer_comparison_220(result, Path(ifc_run or folder))
    round_costs(result)
    return result


def _comment(cell, text):
    if text:
        cell.comment = Comment(text, 'Пояснение')
        cell.comment.width,cell.comment.height = 550,240


def write_workbook(data, path, *, reference_format=False, book=None, sheet_name=None, include_auxiliary=True):
    """Use the application's Excel engine and add editable native Excel formulas."""
    from .estimate_formulas import round_costs
    round_costs(data)
    own_book = book is None
    book = book or Workbook()
    sheet = book.active if own_book else book.create_sheet()
    sheet.title = sheet_name or 'Смета по перечню'
    sheet.sheet_view.showGridLines = False
    sheet.sheet_format.defaultRowHeight = 12.75
    mode = str(data.get('processing_type') or '').strip().upper()
    work_title = ('Архитектурные решения' if mode == 'ARCH' else
                  'Конструктивные решения' if mode in ('AI', 'AR', 'CS', 'KR') else 'Смета по сформированному перечню работ')
    for row, text in (
        (3, ('Адрес объекта: ' + data['project_address']) if data.get('project_address') else (data['project_name'] or 'Наименование объекта не указано')),
        (4, '(наименование стройки и/или объекта)'),
        (6, 'ЛОКАЛЬНАЯ СМЕТА'),
        (8, work_title),
        (9, '(наименование работ и затрат)'),
        (11, data.get('estimate_source_description') or 'Основание: перечень работ по модели IFC и документам'),
        (20, 'Расчёт и итоги приведены по известным суммам; неполные позиции отмечены в пояснениях.'),
        (21, 'Цены за единицу сохраняют исходную точность; денежные суммы округляются до копеек.'),
        (22, 'Исходные значения доступны для изменения; неполные данные отмечены в пояснениях.'),
        (24, 'Составлена по ТСН-2001 с учётом выбранного периода'),
        (25, 'Период сборника коэффициентов (индексов) пересчёта: ' + str(data['period']['title'])),
    ):
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=11)
        cell = sheet.cell(row, 1, text)
        cell.font = Font(name='Arial', size=10 if row not in (3, 6, 8) else 11, bold=row in (3, 6, 8), italic=row in (4, 9))
        cell.alignment = Alignment(wrap_text=True, vertical='center', horizontal='center' if row in (3, 4, 6, 8, 9) else 'left')
        sheet.row_dimensions[row].height = 24 if row in (3, 8, 11, 25) else 16
        if row in (3, 6, 8, 11):
            for column in range(1, 12):
                sheet.cell(row, column).border = Border(bottom=Side(style='thin', color='000000'))
    if data.get('project_address'):
        sheet.row_dimensions[3].height = 42
    sheet.merge_cells('J2:K2')
    sheet['J2'] = 'Форма № 4б'
    sheet['J2'].font = Font(name='Arial', size=10)
    sheet['J2'].alignment = Alignment(horizontal='right')
    sheet['I13'], sheet['J13'] = 'В базисном уровне цен', 'В текущем уровне цен'
    for cell in (sheet['I13'], sheet['J13']):
        cell.font = Font(name='Arial', size=9, bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    sheet.row_dimensions[13].height = 30
    for row, title in ((14, 'Сметная стоимость'), (15, 'Подземная часть'),
                       (16, 'Надземная часть'), (17, 'Автостоянка')):
        sheet.merge_cells(start_row=row, start_column=5, end_row=row, end_column=8)
        sheet.cell(row, 5, title).font = Font(name='Arial', size=10, bold=row == 14)
        sheet.cell(row, 11, 'тыс. руб.').font = Font(name='Arial', size=9)
        sheet.row_dimensions[row].height = 18
    for c, title in enumerate(HEADERS, 1):
        cell = sheet.cell(26, c, title)
        cell.font = Font(name='Arial', size=9, bold=True)
        cell.alignment = Alignment(wrap_text=True, vertical='center', horizontal='center')
        cell.border = Border(*([Side(style='thin', color='444444')] * 4))
        sheet.cell(27, c, c)
    sheet.row_dimensions[26].height = 88
    incomplete_count = sum(r.get('incomplete', r['total'] is None) for r in data['rows'] if 'code' in r)
    i,position=29,0
    totals=[]
    section_totals=[]
    def finish_section():
        nonlocal i
        if section_totals:
            sheet.merge_cells(start_row=i,start_column=1,end_row=i,end_column=8)
            sheet.cell(i,1,'Итого по разделу:' if not any(partial for _,partial in section_totals) else 'Итого по разделу (по известным суммам): есть неполные позиции')
            sheet.cell(i,11,sum_known(value for value,_ in section_totals))
            if any(partial for _,partial in section_totals):
                _comment(sheet.cell(i,11),'Сумма всех известных затрат раздела, включая неполные позиции. Отсутствующие затраты не включены.')
            sheet.cell(i,1).font=Font(name='Arial',size=10,bold=True)
            i+=2
            section_totals.clear()
    layout = []
    from .estimate_formulas import separate_driver_charges
    legacy = separate_driver_charges(data.get('period'))
    from .work_sections import sectioned_positions
    for record, resources in sectioned_positions(_position_groups(data['rows']), show_groups=False, estimate_groups=True):
        if 'heading' in record:
            level = record.get('heading_level', 'source')
            if level != 'group':
                finish_section()
            sheet.merge_cells(start_row=i,start_column=1,end_row=i,end_column=11)
            title = record['heading'] if level in ('part', 'section', 'subsection', 'subgroup', 'group') else 'Раздел: '+record['heading']
            sheet.cell(i,1,title).font=Font(name='Arial',size=10 if level == 'group' else 11,bold=True)
            sheet.cell(i,1).alignment=Alignment(wrap_text=True,vertical='center',horizontal='center')
            sheet.row_dimensions[i].height=22
            i+=1
            continue
        position+=1
        parent_row = i
        record['estimate_row'] = i
        from .quantity_comments import annotate, quantity_note
        annotate(sheet.cell(i,5), quantity_note(record),
                 'Объём не определён; позиция не имеет подтверждённого количества.' if record['quantity_exact'] is None else None)
        if is_resource_code(record['code']):
            for column,value in enumerate([position,record['code'],record['title'],record['unit'],record['quantity_exact']],1):
                sheet.cell(i,column,value)
            sheet.row_dimensions[i].height=max(18,12*(len(record['title'])//40+1),12*(len(record['unit'] or '')//9+1))
            layout.append({'record':record,'row':i,'resources':[],'parent':None})
            _comment(sheet.cell(i,2),'Ресурс указан отдельно. '+record.get('resource_parent_issue','Не удалось определить подходящую работу этой группы по справочнику или назначению материала.')+' По соседству строк ресурс не присоединяется. Стоимость включена в итог раздела один раз.')
            totals.append(record['total']);section_totals.append((record['total'],record['incomplete']))
            i+=2
            continue
        entry = {'record':record,'row':i,'resources':[],'parent':None}
        layout.append(entry)
        for column,value in enumerate([position,record['code'],record['title'],record['unit'],record['quantity_exact']],1):
            sheet.cell(i,column,value)
        sheet.row_dimensions[i].height=max(18,12*(len(record['title'])//40+1),12*(len(record['unit'] or '')//9+1))
        annotate(sheet.cell(i,5),
                 f"Количество уже приведено к единице расценки в исходном перечне, строка {record['source_row']}. Повторное умножение на объём и норму расхода не выполняется.",
                 'Объём не определён; позиция не имеет подтверждённого количества.' if record['quantity_exact'] is None else None)
        i+=1
        checked_factors,comment_notes=_corrections(record.get('decisions',[]),record)
        for key in comment_notes:
            stored = number(record['components'][key].get('correction'))
            if record.get('decisions') and stored is not None and stored != checked_factors[key]:
                comment_notes[key] = [f'В сохранённой смете учтён коэффициент {stored}; по текущей проверке — {checked_factors[key]}. Для исправления необходим пересчёт сметы.']
            else:
                comment_notes[key] = _summarize_correction_notes([*comment_notes[key], *record['components'][key].get('notes', [])])
        for key,label in [('labor','ЗП'),('machines','ЭМ'),('materials','МР')]:
            item=record['components'][key]
            sheet.cell(i,3,label)
            sheet.cell(i,7,item['correction'] if item['correction'] != 1 else 'См. комментарий' if comment_notes[key] else None)
            sheet.cell(i,8,item['winter'] if item['winter'] != 1 else None)
            sheet.cell(i,11,item['value'])
            explanation='\n\n'.join(comment_notes[key])
            _comment(sheet.cell(i,7),explanation)
            winter_note=(f"Зимнее удорожание из параметров расценки {record['code']} за выбранный период {data['period']['title']}. {STATUS[item['status']]}."
                         if item.get('winter_source',item['winter'] != 1) else 'Данные зимнего удорожания выбранного периода не предоставлены. Зимний коэффициент не применялся.')
            if record['code'].startswith('3.6-98-'):
                winter_note = 'Уход за бетоном в летний период по правилу проекта; зимнее удорожание не применяется.'
            _comment(sheet.cell(i,8),winter_note)
            added=', '.join({'correction':'поправочный коэффициент','winter':'зимний коэффициент'}[key] for key in item['applied']) or 'нет'
            _comment(sheet.cell(i,11),f"Исходная сумма из текущего перечня: {item['source_amount']}; поправка: {item['correction']}; зимний коэффициент: {item['winter']}. {STATUS[item['status']]}. Добавленные множители: {added}.\n{explanation}")
            i+=1
            if key=='machines':
                sheet.cell(i,3,'в т.ч. ЗПМ');sheet.cell(i,11,record['drivers'])
                _comment(sheet.cell(i,11),'Зарплата машинистов уже входит в ЭМ; повторно в итог не суммируется.')
                i+=1
        for resource_number,resource in enumerate(resources,1):
            for column,value in enumerate([f'{position}.{resource_number}',resource['code'],resource['title'],resource['unit'],resource['quantity_exact']],1):
                sheet.cell(i,column,value)
            annotate(sheet.cell(i,5), quantity_note(resource),
                     'Количество ресурса не определено.' if resource['quantity_exact'] is None else None)
            sheet.row_dimensions[i].height=max(18,12*(len(resource['title'])//40+1))
            _,resource_notes=_corrections(resource.get('decisions',[]),resource)
            resource_notes['materials'] = _summarize_correction_notes([
                *resource_notes['materials'], *resource['components']['materials'].get('notes', [])])
            _comment(sheet.cell(i,7),'\n\n'.join(resource_notes['materials']))
            _comment(sheet.cell(i,2),'Отдельно учтённый ресурс работы «'+record['title']+'». '+resource.get('resource_parent_basis','')+' Включён в общий итог этой работы один раз; накладные расходы и сметная прибыль на стоимость ресурса не начисляются.')
            resource['estimate_row'] = i
            child={'record':resource,'row':i,'resources':[],'parent':entry}
            layout.append(child);entry['resources'].append(child)
            i+=1
        entry['footer'] = i
        if resources and record['components']['materials']['value'] == 0 and record['base']['components']['materials'] == 0:
            sheet.row_dimensions[parent_row+4].hidden=True
        for label,field in ([('НР от ЗП','overhead'),('СП от ЗП','profit')] if legacy else
                            [('НР от ФОТ','overhead'),('СП от ФОТ','profit')]):
            sheet.cell(i,3,label);sheet.cell(i,4,'%');sheet.cell(i,5,record[field+'_rate']);sheet.cell(i,10,record[field+'_rate']);sheet.cell(i,11,record[field])
            if record[field] is None:
                _comment(sheet.cell(i,11),'Нет подтверждённых норм НР/СП или зарплаты машинистов выбранного периода. Значение не заменяется нулём.')
            else:
                _comment(sheet.cell(i,11),f"(ЗП {record['components']['labor']['value']} + ЗПМ {record['drivers']}) × {record[field+'_rate']} / 100. Норма из параметров расценки за период {data['period']['title']}. ЗПМ уже входит в ЭМ и в прямые затраты повторно не добавляется.")
            i+=1
        if legacy:
            sheet.cell(i,3,'НР и СП от ЗПМ');sheet.cell(i,4,'%');i+=1
        sheet.cell(i,3,'ЗТР');sheet.cell(i,4,'чел.-ч');i+=1
        sheet.cell(i,3,'ИТОГО прямых затрат по позиции:');sheet.cell(i,11,record['direct']);i+=1
        sheet.cell(i,3,'ВСЕГО по позиции:' if not record.get('incomplete',record['total'] is None) else 'ВСЕГО по позиции (по известным суммам):')
        sheet.cell(i,11,record['total'])
        if record.get('incomplete',record['total'] is None):
            _comment(sheet.cell(i,11),'Позиция неполная. Суммированы известные ЗП, ЭМ, МР, НР и СП; отсутствующие значения не включены. ЗПМ повторно не добавляется.')
        sheet.cell(i,3).font=sheet.cell(i,11).font=Font(name='Arial',size=10,bold=True)
        combined=sum_known([record['total'],*[r['total'] for r in resources]])
        totals.append(combined);section_totals.append((combined,any(r.get('incomplete',r['total'] is None) for r in [record,*resources])));i+=2
    finish_section()
    sheet.merge_cells(start_row=i,start_column=1,end_row=i,end_column=8)
    sheet.cell(i,1,'ИТОГО ПО СМЕТЕ:' if not incomplete_count else 'ИТОГО ПО СМЕТЕ (по известным суммам): есть неполные позиции')
    sheet.cell(i,11,sum_known(totals));sheet.cell(i,1).font=Font(name='Arial',size=11,bold=True)
    if incomplete_count:
        _comment(sheet.cell(i,11),f'Неполных позиций: {incomplete_count}. Включены все известные суммы всех разделов. Недостающие затраты требуют уточнения.')
    for warning in data['warnings']:
        i+=1;sheet.merge_cells(start_row=i,start_column=1,end_row=i,end_column=11)
        sheet.cell(i,1,'При формировании: '+warning).alignment=Alignment(wrap_text=True,vertical='center');sheet.row_dimensions[i].height=28
    for column,width in enumerate([5.71,11.71,40.71,11.71,11.28,14.57,11.71,14.28,14.28,14.28,14.28],1):
        sheet.column_dimensions[get_column_letter(column)].width=width
    for cells in sheet.iter_rows(min_row=28,max_row=i):
        for cell in cells:
            if not cell.has_style:
                cell.font=Font(name='Arial',size=10)
            heading = cell.column == 1 and isinstance(cell.value, str) and not cell.value.lower().startswith(('итого', 'при формировании'))
            cell.alignment=Alignment(wrap_text=True,vertical='top',horizontal='center' if heading else 'right' if isinstance(cell.value,(int,float)) else 'left')
            if cell.column in (5,7,8) and isinstance(cell.value,(int,float)):
                places=max(0,-number(cell.value).normalize().as_tuple().exponent)
                cell.number_format='#,##0'+('.'+'0'*min(places,8) if places else '')
            if cell.column in (6,9,11):cell.number_format='#,##0.00'
        if cells[2].value and len(str(cells[2].value)) > 60:
            sheet.row_dimensions[cells[0].row].height=max(sheet.row_dimensions[cells[0].row].height or 15,28)
    for cells in sheet.iter_rows(min_row=1,max_row=27):
        for cell in cells:
            if cell.font.name == 'Calibri':
                cell.font=Font(name='Arial',size=10)
    for cells in sheet:
        for cell in cells:
            if isinstance(cell.value,str):
                cell.data_type='s'
    sheet.print_title_rows='26:27'
    sheet.print_area=f'A1:K{i}'
    sheet.page_setup.orientation='portrait';sheet.page_setup.paperSize=sheet.PAPERSIZE_A4
    sheet.page_margins = PageMargins(left=0.4, right=0.2, top=0.2, bottom=0.4, header=0.2, footer=0.2)
    sheet.oddFooter.right.text = '&P'
    sheet.page_setup.fitToWidth=1;sheet.page_setup.fitToHeight=0
    sheet.sheet_properties.pageSetUpPr.fitToPage=True
    from .estimate_formulas import apply, cache_results
    formula_cache = apply(book,data,layout,sheet.title)
    from .vor_generation.mapping import detect_part
    for row_number, part in ((15, 'underground'), (16, 'above'), (17, 'parking')):
        entries = [entry for entry in layout if entry['parent'] is None and
                   detect_part(' '.join(str(v) for v in ((entry['record'].get('section_path') or []) + [entry['record'].get('facts', {}).get('part') or '', entry['record'].get('group') or '']))) == part]
        for col, source_col in (('I', 'I'), ('J', 'K')):
            refs = [f'{source_col}{entry["footer"] + 4 + int(legacy) if "footer" in entry else entry["row"]}' for entry in entries]
            values = [value for entry in entries for item in [entry, *entry['resources']]
                      if (value := (item['record']['base']['total'] if col == 'I' else item['record']['total'])) is not None]
            value = sum_known(values)
            cell = sheet[f'{col}{row_number}']
            if refs:
                cell.value = f'=IF(COUNT({",".join(refs)})=0,"",ROUND(SUM({",".join(refs)})/1000,2))'
                formula_cache[sheet.title][cell.coordinate] = money(number(value) / 1000) if value is not None else None
            cell.number_format = '#,##0.00'
            _comment(cell, 'Сумма только известных затрат; незаполненные позиции не включены.')
    if include_auxiliary and data.get('vor_review'):
        review = book.create_sheet('Проверка ВОР')
        for values in data['vor_review']:
            review.append(list(values))
        review.freeze_panes = 'A2'
        review.auto_filter.ref = review.dimensions
        for column, width in enumerate((30, 60, 14, 14, 38, 75), 1):
            review.column_dimensions[get_column_letter(column)].width = width
        for cell in review[1]:
            cell.font = Font(name='Arial', bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='274B6D')
        for row in review.iter_rows():
            for cell in row:
                cell.alignment = Alignment(wrap_text=True, vertical='top')
    if not own_book:
        return formula_cache
    from .workbook_notes import move_notes
    move_notes(book)
    try:
        book.save(path)
    finally:
        book.close()
    cache_results(path,formula_cache)


def _fingerprint(folder, project_name, project_address=''):
    from . import tsn_coeffs
    names = ('final_result_ARCH.json','Финальный_перечень_работ.json','Подобранные_работы.json','Подобранные_таблицы_работ.json','period.json',
             'works_constants.json','IFC_глобальные_константы.json','ПОС_глобальные_константы.json',
             'ПЗ_глобальные_константы.json','pd_full.json','ПД_характеристики_элементов.json',
             'ПД_параметры.json','Параметры_проекта_ВОР.json','ВОР_ведомость_объемов_работ.json','.estimate_rate_details.json')
    from .work_sections import template
    paths = {source_file(folder),Path(__file__),Path(__file__).with_name('estimate_calculation.py'),Path(__file__).with_name('estimate_formulas.py'),Path(__file__).with_name('work_height.py'),Path(tsn_coeffs.__file__),
             Path(__file__).with_name('work_sections.py'),Path(__file__).with_name('estimate_consolidation.py'),Path(__file__).with_name('quantity_provenance.py'),Path(__file__).with_name('construction_method.py'),Path(template.DEFAULT_TEMPLATE_PATH)}
    paths.update(p/name for p in (folder,folder.parent) for name in names if (p/name).is_file())
    paths.update(Path(tsn_coeffs.TSN_DIR).glob('*.json'))
    paths.update((Path(__file__).parents[2] / 'data' / 'tsn_general').glob('*.json'))
    paths.update((Path(__file__).parents[2] / 'data' / 'tsn_supplements').glob('*.json'))
    paths.add(Path(__file__).with_name('ifc_estimate.py'))
    paths.update(Path(__file__).parent / 'vor_generation' / name for name in ('elements.py', 'source_totals.py', 'mapping.py'))
    if (folder / 'ВОР_заказчика_разбор.json').is_file():
        paths.add(folder / 'ВОР_заказчика_разбор.json')
    paths.add(Path(__file__).with_name('works_final_selector.py'))
    paths.add(Path(__file__).with_name('coefficient_evidence.py'))
    paths.add(Path(__file__).parent / 'architecture' / 'document_context.py')
    paths.update(base / (kind + ext) for base in (folder, folder.parent, folder.parent.parent)
                 for kind in ('pos', 'pz', 'pd') for ext in ('.pdf', '.xml') if (base / (kind + ext)).is_file())
    paths.add(Path(__file__).parent / 'vor_generation' / 'stair_report.py')
    paths.add(Path(__file__).with_name('quantity_comments.py'))
    paths.add(Path(__file__).with_name('workbook_notes.py'))
    from .vor_comparison import _find_session_dir
    raw = _find_session_dir(str(folder), 'IFC_исходные_параметры.json')
    if raw:
        paths.add(Path(raw))
    from src.core.config import load_config
    resource_catalog = Path(load_config().KOEFS_PATH)
    if resource_catalog.is_file():
        paths.add(resource_catalog)
    digests = [(str(p), p.stat().st_size, p.stat().st_mtime_ns)
               for p in sorted((folder.parent / 'original').glob('*.[iI][fF][cC]'))]
    for path in sorted(paths):
        with path.open('rb') as stream:
            digests.append((str(path),hashlib.file_digest(stream,'sha256').hexdigest()))
    return hashlib.sha256(json.dumps([project_name,project_address,digests],ensure_ascii=False).encode()).hexdigest()


def build(folder, *, project_name='', project_address='', detail_provider=None, coefficient_provider=None, force=False, progress=None):
    from .vor_generation.formation_cache import session_lock
    folder=Path(folder)
    with session_lock(folder):
        target=folder/FILENAME
        manifest=folder/'.estimate_export_cache.json'
        use_cache=detail_provider is None and coefficient_provider is None
        if use_cache and not force and target.is_file():
            cached=_json(manifest)
            if cached.get('key') == _fingerprint(folder,project_name,project_address):
                with target.open('rb') as stream:
                    if cached.get('output_digest') == hashlib.file_digest(stream,'sha256').hexdigest():
                        return dict(cached['result'],cacheHit=True)
        data=prepare(folder,project_name=project_name,project_address=project_address,detail_provider=detail_provider,coefficient_provider=coefficient_provider,progress=progress)
        temporary=folder/(FILENAME+'.tmp.xlsx')
        try:
            write_workbook(data,temporary,reference_format=data.get('typical_vor_estimate', False))
            os.replace(temporary,target)
        finally:
            temporary.unlink(missing_ok=True)
        (folder/DATA_FILENAME).write_text(json.dumps(data,ensure_ascii=False,default=str),encoding='utf-8')
        result={'file':str(target),'positions':sum('code' in r for r in data['rows']), 'warnings':data['warnings'],'period':data['period'],'cacheHit':False}
        if use_cache and all(w.startswith(('Из общих указаний ТСН-2001.12 проверяются пункты ', 'Для ряда сборников главы 3 загружена только часть ')) for w in data['warnings']):
            with target.open('rb') as stream:
                digest=hashlib.file_digest(stream,'sha256').hexdigest()
            manifest.write_text(json.dumps({'key':_fingerprint(folder,project_name,project_address),'output_digest':digest,'result':result},ensure_ascii=False),encoding='utf-8')
        else:
            manifest.unlink(missing_ok=True)
        return result


def build_periods(folder, period_index, *, addition=None, project_name='', project_address='', progress=None, document_paths=None, selected_data=None):
    """Reprice the same selected works in isolated folders for two periods."""
    import shutil
    from tempfile import TemporaryDirectory
    from . import works_fetcher
    from .estimate_formulas import cache_results, period_addition

    folder = Path(folder)
    target = folder / FILENAME
    periods = [('current', None, 'Текущий период')]
    if period_index is not None:
        periods.insert(0, ('selected', period_index, 'Выбранный период'))
    results = []
    from .ifc_estimate import measured_groups
    from copy import deepcopy
    measured = measured_groups(folder) if selected_data is None else None
    with TemporaryDirectory(prefix='estimate_periods_', dir=folder.parent) as temp:
        root = Path(temp)
        for label, index, sheet in periods:
            if not results and selected_data is not None:
                period = selected_data.get('period') or {}
                title = str(period.get('title') or '')
                if not period.get('id') or (index is not None and not re.search(rf'(?<!\d){index}\s+индекс\b', title, re.I)):
                    raise ValueError('Готовый расчёт не соответствует выбранному периоду')
                if addition is not None and period_addition(period) != addition:
                    raise ValueError(f'Дополнение {addition} не соответствует периоду цифрового сборника: {title}')
                if progress and period_index is not None:
                    progress(1, 4, 'Выбранный период рассчитан, подготовка текущего периода')
                results.append(dict(selected_data, project_address=project_address or selected_data.get('project_address', '')))
                continue
            work = root / label
            work.mkdir()
            for path in folder.glob('*.json'):
                shutil.copy2(path, work / path.name)
            for path in folder.parent.glob('*.json'):
                if not (work / path.name).exists():
                    shutil.copy2(path, work / path.name)
            shutil.copy2(source_file(folder), work / source_file(folder).name)
            if progress:
                progress(1 if label == 'selected' else 2, 4, ('Выбранный' if label == 'selected' else 'Текущий') + ' период: получение цен из сборника')
            inputs = {'source_rows': deepcopy(measured)} if measured else {}
            period = works_fetcher.prepare_estimate_period(work, work, index, **inputs)
            actual_addition = period_addition({'title':period['title']})
            if label == 'selected' and addition is not None and actual_addition != addition:
                raise ValueError(f'Дополнение {addition} не соответствует периоду цифрового сборника: {period["title"]}')
            if progress:
                progress(2 if label == 'selected' else 3, 4, ('Выбранный' if label == 'selected' else 'Текущий') + ' период: подбор коэффициентов')
            options = {'progress': lambda i, n, code: progress(2 if label == 'selected' else 3, 4,
                f'{"Выбранный" if label == "selected" else "Текущий"} период: подбор коэффициентов {code} ({i + 1}/{n})')} if progress else {}
            results.append(prepare(work, ifc_run=folder, project_name=project_name, project_address=project_address, document_paths=document_paths, **inputs, **options))
        if progress:
            progress(4, 4, 'Формирование файла сметы')
        book = Workbook()
        book.remove(book.active)
        caches = {}
        for data, (_, _, name) in zip(results, periods):
            data['estimate_sheet'] = name
            caches.update(write_workbook(data, None, reference_format=data.get('typical_vor_estimate', False),
                                         book=book, sheet_name=name, include_auxiliary=data is results[0]))
        from .workbook_notes import move_notes
        move_notes(book)
        temporary = root / 'combined.xlsx'
        try:
            book.save(temporary)
        finally:
            book.close()
        cache_results(temporary, {sheet: caches.get(sheet, {}) for sheet in book.sheetnames})
        os.replace(temporary, target)
        for data, (label, _, _) in zip(results, periods):
            temporary_data = root / f'{label}.json'
            temporary_data.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding='utf-8')
            if data is results[0]:
                shutil.copyfile(temporary_data, root / DATA_FILENAME)
                os.replace(root / DATA_FILENAME, folder / DATA_FILENAME)
            os.replace(temporary_data, folder / f'Смета_данные_{label}.json')
        if period_index is None:
            (folder / 'Смета_данные_selected.json').unlink(missing_ok=True)
    return {'file':str(target), 'positions':sum('code' in r for r in results[0]['rows']),
            'warnings':list(dict.fromkeys(w for data in results for w in data['warnings'])),
            'unpriced': {sheet: sorted({r['code'] for r in data['rows'] if r.get('code') and r.get('total') is None})
                         for data, (_, _, sheet) in zip(results, periods)},
            'period':results[0]['period'], 'current_period':results[-1]['period']}


def _apply_mix_allowance(rows):
    """Consumption allowance belongs to estimates; work lists retain design volume."""
    import pandas as pd
    from .works_cost import _get_corrected_volume
    measured = [r for r in rows if 'code' in r]
    if not any(is_resource_code(r['code']) and re.search(r'смесь бетон|^бетон', r['title'], re.I) for r in measured):
        return
    frame = pd.DataFrame([{'Шифр ТСН':r['code'], 'Наименование расценки/ресурса':r['title'],
                           'Объём работ':r['quantity_exact'], '_norm_group':r['group_id'],
                           'Источник объёма':r['work'].get('volume_source', '')} for r in measured])
    corrected = _get_corrected_volume(frame)
    for row, (_, value) in zip(measured, corrected.iterrows()):
        if not is_resource_code(row['code']) or not re.search(r'смесь бетон|^бетон', row['title'], re.I):
            continue
        before, after = row['quantity_exact'], number(value['Объём работ'])
        if before is None or after is None or before == float(after):
            continue
        row['quantity_exact'] = float(after)
        row['work'] = dict(row['work'], volume_source=value['Источник объёма'])
        if before:
            ratio = after / number(before)
            row['amounts'] = {key: money(number(amount) * ratio) if amount is not None else None
                              for key, amount in row['amounts'].items()}
            if row['source_total'] is not None:
                row['source_total'] = money(number(row['source_total']) * ratio)
