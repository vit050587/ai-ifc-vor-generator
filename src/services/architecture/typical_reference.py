"""Architecture VOR reference derived from the standard work breakdown."""
import json
import re
from functools import lru_cache
from pathlib import Path
from collections import Counter
import math

REFERENCE = Path(__file__).resolve().parents[3] / 'data' / 'architecture_vor_reference.json'


def refresh():
    """A changed reference invalidates both rows and their derived matching indexes."""
    for cached in (rows, _vocabulary, _repair_words, _tokens, _index):
        cached.cache_clear()


def _norm(value):
    return re.sub(r'\s+', ' ', str(value or '').casefold().replace('ё', 'е')).strip()


@lru_cache(maxsize=1)
def rows():
    return json.loads(REFERENCE.read_text(encoding='utf-8'))['rows']


@lru_cache(maxsize=1)
def _morph():
    import pymorphy3
    return pymorphy3.MorphAnalyzer()


@lru_cache(maxsize=1)
def _vocabulary():
    return {word for row in rows() for word in re.findall(r'[а-яa-z]{4,}',
            _norm(row['name'] + ' ' + row['subsection']))}


@lru_cache(maxsize=16384)
def _repair_words(text):
    """Repair split PDF words only when the joined word occurs in the reference."""
    text = _norm(text)
    words = list(re.finditer(r'[а-яa-z]+', text))
    vocabulary = _vocabulary()
    edits, i = [], 0
    while i < len(words):
        for size in (3, 2):
            chunk = words[i:i + size]
            if len(chunk) != size or any(not text[a.end():b.start()].isspace() for a, b in zip(chunk, chunk[1:])):
                continue
            fragments = [match.group() for match in chunk]
            joined = ''.join(fragments)
            if joined in vocabulary and all(fragment not in vocabulary for fragment in fragments):
                edits.append((chunk[0].start(), chunk[-1].end(), joined))
                i += size
                break
        else:
            i += 1
    for start, end, value in reversed(edits):
        text = text[:start] + value + text[end:]
    return text


@lru_cache(maxsize=16384)
def _tokens(text):
    aliases = {'окраска': 'покраска', 'окрашивание': 'покраска', 'шпатлевка': 'шпаклевка',
               'керамогранитный': 'керамогранит', 'керамогранитная': 'керамогранит',
               'armstrong': 'армстронг', 'грильято': 'грильято',
               'дверной': 'дверь', 'оконный': 'окно', 'сталь': 'стальной', 'алюминий': 'алюминиевый', 'дерево': 'деревянный',
               'ультрапраймер': 'праймер'}
    words = re.findall(r'[а-яa-z]{4,}', _repair_words(text).replace('_', ' '))
    stop = {'аналог', 'слой', 'состав', 'толщина', 'размер', 'изделие', 'тип', 'основной',
            'устройство', 'монтаж', 'установка', 'работа', 'проект', 'этаж', 'количество'}
    normalized = ('керамогранит' if word.startswith('керамогранит') else
                  'кассета' if 'кассет' in word else
                  'праймер' if 'праймер' in word else _morph().parse(word)[0].normal_form
                  for word in words)
    return frozenset(aliases.get(word, word) for word in normalized if word not in stop)


@lru_cache(maxsize=1)
def _index():
    terms = [(_tokens(r['name']), _tokens(r['section'] + ' ' + r['subsection'])) for r in rows()]
    frequencies = Counter(token for name, _ in terms for token in name)
    weights = {token: 1 + math.log((len(terms) + 1) / (count + 1)) for token, count in frequencies.items()}
    return terms, weights


def _group_text(text):
    text = _norm(text).replace('_', ' ')
    text = re.sub(r'\bгкл[воу]?\b', 'гипсокартон', text)
    text = re.sub(r'\bгсп\b', 'гипсокартон', text)
    return text.replace('armstrong', 'армстронг')


def match_group(section, title, components=()):
    """Choose a template subsection from the entire construction and its layers."""
    scope = _group_text(section + ' ' + title)
    primary = _repair_words(_group_text(title))
    section_text = _repair_words(_group_text(section))
    # The named construction takes precedence over its location in the source document.
    target = ''
    if re.search(r'^(?:лк\s*[-–]?\s*\d|люк|лючк)', primary):
        target = 'люки'
    elif re.search(r'откос', section_text) or re.match(r'^откос', primary):
        target = 'отделка откосов'
    elif re.search(r'^(?:монтаж\s+)?облицовк', primary) and re.search(r'профил|каркас', primary):
        target = 'облицовки на металлокаркасе'
    elif any(re.search(r'облицовк', _group_text(component)) and re.search(r'металлическ\w*\s+каркас', _group_text(component))
             for component in components):
        target = 'облицовки на металлокаркасе'
    elif re.search(r'^(?:монтаж\s+)?перегородк', primary) and re.search(r'гипсов|гипсокартон|гсп', primary):
        target = 'перегородки'
    elif re.search(r'плинтус\w*\s+из\s+керамогранит', primary):
        target = 'устройство керамогранитной плитки'
    elif (re.search(r'^(?:дв|дн)\s*[-–]?\s*\d|^двер', primary) and
          re.search(r'стальн|стальная|сталь', primary)):
        target = 'двери стальные'
    elif re.search(r'(?:фасадн\w*\s+решетк|решетк\w*\s+вентиляционн)', primary):
        target = 'прочие элементы фасада'
    elif re.search(r'^наружн\w*\s+огражден', primary):
        target = 'ограждения'
    if target:
        candidates = {row['subsection'] for row in rows() if _norm(row['subsection']).endswith(target)
                      and (target != 'ограждения' or _norm(row['section']).startswith('раздел 3.'))}
        if len(candidates) == 1:
            return candidates.pop()
    if re.search(r'водосточн\w*\s+труб|труб\w*\s+водосточн|парапетн\w*\s+воронк|воронк\w*\s+парапетн', scope):
        candidates = [row['subsection'] for row in rows() if
                      'устройство водостока' in _norm(row['subsection'])]
        return candidates[0] if len(set(candidates)) == 1 else None
    details = _group_text(scope + ' ' + ' '.join(components))
    if re.search(r'окон|окн|витраж', scope) and not re.search(r'балкон|лоджи', scope):
        window_type = 'алюминиевых профилей' if 'алюмин' in scope else 'пвх-профилей' if 'пвх' in scope else ''
        candidates = [row['subsection'] for row in rows() if window_type and
                      _norm(row['subsection']).endswith('окна из ' + window_type)]
        if len(set(candidates)) == 1:
            return candidates[0]
    if (re.search(r'кладк', scope) and re.search(r'\bвн\b|внутрен', scope) and
            not re.search(r'отделк|изоляц|\bос\s*\d', scope)):
        candidates = [row['subsection'] for row in rows() if _norm(row['subsection']).endswith('стены внутренние')]
        if len(set(candidates)) == 1:
            return candidates[0]
    if re.search(r'базовая стена.*перегородк|^перегородк', scope) and not re.search(r'отделк|облицов|креплен', scope):
        candidates = [row['subsection'] for row in rows() if _norm(row['subsection']).endswith('перегородки')]
        if len(set(candidates)) == 1:
            return candidates[0]
    if (re.search(r'стен|\bос\s*\d', scope) and not re.search(r'фасад|многослойный потолок|кровл', scope) and
            'панел' in details and re.search(r'подсистем|каркас', details) and
            re.search(r'металл|профил|стоеч', details)):
        candidates = [row['subsection'] for row in rows() if
                      'облицовки на металлокаркасе' in _norm(row['subsection'])]
        if len(set(candidates)) == 1:
            return candidates[0]
    if re.search(r'парапетн\w*\s+крышк', scope):
        candidates = [row['subsection'] for row in rows() if
                      'покрытия парапетов' in _norm(row['name']) and 'листового металла' in _norm(row['name'])]
        return candidates[0] if len(set(candidates)) == 1 else None
    if 'многослойный потолок' in scope:
        family = '9'
    elif 'базовая крыша' in scope:
        family = '4'
    elif 'базовая стена' in scope:
        family = '1' if re.search(r'кладк|перегородк', scope) and not re.search(r'отделк|облицов', scope) else '10'
    elif re.search(r'\bпотолок|опт\b|о\s*пт\b', scope):
        family = '9'
    elif re.search(r'кровл', scope):
        family = '4'
    elif re.search(r'отделка полов|\bпол[ыауе ]|опл\b|о\s*пл\b', scope):
        family = '8'
    elif re.search(r'фасад|цокол|приям', scope) or ('кассет' in scope and 'входн' in scope):
        family = '3'
    elif re.search(r'двер', scope):
        family = '6'
    elif re.search(r'окон|окн|витраж', scope):
        family = '5'
    elif re.search(r'перегородк|кладк', scope) and not re.search(r'отделк|облицов', scope):
        family = '1'
    elif re.search(r'базовая стена|стен[аыуе]|отделка помещени|\bос\s*\d', scope):
        family = '10'
    else:
        return None
    title_tokens = _tokens(scope)
    evidence = _tokens(_group_text(' '.join(components)))
    ignored = {'отделка', 'стена', 'потолок', 'подвесной', 'пол', 'покрытие',
               'элемент', 'прочий', 'система', 'материал', 'фасад', 'наружный', 'внутренний'}
    options = {}
    for row in rows():
        if not _norm(row['section']).startswith('раздел ' + family + '.'):
            continue
        sub = row['subsection']
        if sub in options:
            continue
        subtext = _norm(sub)
        # These are construction types, not generic synonyms for their parts.
        distinctive = (('3d', r'\b3\s*d\b|\b3д\b'), ('балкон', r'балкон'),
                       ('дверные приборы', r'доводчик|замок|петл|прибор'),
                       ('наличники, доборы', r'наличник|добор|ограничител'))
        if any(marker in subtext and not re.search(pattern, scope) for marker, pattern in distinctive):
            continue
        if ('бетонной плитки' in subtext and not any(re.search(
                r'бетонн\w*\s+плитк|плитк\w*\s+бетонн', _group_text(text))
                for text in (title, *components))):
            continue
        if family == '8' and 'керамогранитной плитки' in subtext and 'керамогранит' not in title_tokens | evidence:
            continue
        if family in ('5', '6') and ('прибор' in subtext or 'наличники, доборы' in subtext):
            if not re.search(r'^(?:[^а-яa-z]{0,20})(?:доводчик|замок|петл|прибор|наличник|добор|ограничител)', _group_text(title)):
                continue
        keywords = _tokens(_group_text(sub)) - ignored
        direct = keywords & title_tokens
        supporting = keywords & evidence
        options[sub] = 3 * len(direct) + len(supporting)
    # A characteristic component can identify the construction even when its
    # project heading names only its location (for example, the plinth).
    distinctive_materials = {'кассета', 'пеностекло'} if family == '3' else set()
    for row in rows():
        sub = row['subsection']
        if sub not in options:
            continue
        shared = _tokens(_group_text(row['name'])) & title_tokens & distinctive_materials
        if shared:
            options[sub] = max(options[sub], 6 + len(shared))
    ranked = sorted(options.items(), key=lambda pair: pair[1], reverse=True)
    if not ranked or not ranked[0][1] or len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        if family in ('3', '8', '9'):
            fallback = [sub for sub in options if 'проч' in _norm(sub)]
            if len(fallback) == 1:
                return fallback[0]
        if family == '4' and (re.search(r'тип\s*[-–]?\s*\d', scope) or
                              'базовая крыша' in scope and len(components) >= 2):
            fallback = [sub for sub in options if 'устройство кровельного пирога' in _norm(sub)]
            if len(fallback) == 1:
                return fallback[0]
        return None
    return ranked[0][0]


def match(name='', code='', section='', unit='', context='', subsection='', exact_only=False):
    """Return a unique reference row; ambiguous references remain unresolved."""
    from ..works_comparison.units import unit_and_factor
    name, code, section = _norm(name), _norm(code), _norm(section)
    reference = [row for row in rows() if (not subsection or row['subsection'] == subsection) and
                 (not unit or not row.get('unit') or
                  unit in {unit_and_factor(part.strip())[0] for part in row['unit'].split('/')})]
    matches = [row for row in reference if code and code in map(_norm, row['codes'])]
    if not matches and name:
        matches = [row for row in reference if _norm(row['name']) == name]
    if section and len(matches) > 1:
        contextual = [row for row in matches if section in (
            _norm(row['subsection']), _norm(row['section']))]
        if contextual:
            matches = contextual
    if len(matches) == 1:
        return matches[0]
    if exact_only:
        return None
    if matches and not (section or context):
        return None
    # Descriptions often list fittings and other layers after the actual item.
    primary = re.sub(r'\([^)]{0,80}\)', ' ', name[:160])
    primary = re.split(r'\s[–—]\s|\b(?:для|по|поверх|под)\b', primary, maxsplit=1)[0]
    name_terms = _tokens(primary)
    context_terms = _tokens((section + ' ' + context)[:600])
    if not name_terms:
        return None
    terms, weights = _index()
    candidates = []
    for row, (row_name, row_context) in zip(rows(), terms):
        if subsection and row['subsection'] != subsection:
            continue
        if matches and row not in matches:
            continue
        if unit and row.get('unit'):
            accepted = {unit_and_factor(part.strip())[0] for part in row['unit'].split('/')}
            if unit not in accepted:
                continue
        shared = name_terms & row_name
        generic = {'лист', 'плита', 'блок', 'панель'}
        if not shared - generic:
            continue
        if (row_name - generic) - name_terms:
            continue
        if (row_name & generic and not shared & generic and
                all(word.endswith(('ый', 'ий', 'ой')) for word in row_name - generic)):
            continue
        scope = _norm(section)
        allowed = None
        if re.search(r'потол|перекрыти[ея].*отделк', scope):
            allowed = {'9'}
        elif re.search(r'кровл|крыш', scope):
            allowed = {'4'}
        elif re.search(r'фасад|цокол|приям|наружн.*облицов', scope):
            allowed = {'3', '7'}
        elif re.search(r'стена|стен[ыауе]|перегород', scope):
            allowed = {'1', '10'}
        elif re.search(r'двер', scope):
            allowed = {'6'}
        elif re.search(r'окон', scope):
            allowed = {'5'}
        elif re.search(r'пол[ыауе ]|покрыти[ея] пола', scope):
            allowed = {'8'}
        section_number = re.match(r'раздел\s+(\d+)', _norm(row['section']))
        if allowed and section_number and section_number.group(1) not in allowed:
            continue
        if (section and allowed is None and row_name & generic and
                not context_terms & row_context and not shared & {'пеностекло'}):
            continue
        source_mm = set(re.findall(r'(\d+(?:[.,]\d+)?)\s*мм\b', name[:120]))
        row_mm = set(re.findall(r'(\d+(?:[.,]\d+)?)\s*мм\b', row['name']))
        if source_mm and row_mm and source_mm.isdisjoint(row_mm):
            continue
        overlap = sum(weights.get(t, 1) for t in shared)
        total = sum(weights.get(t, 1) for t in row_name) or 1
        score = overlap / total
        score += .22 * len(context_terms & row_context) / max(1, len(row_context))
        if score >= .48:
            candidates.append((score, row))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    if candidates and (len(candidates) == 1 or candidates[0][0] - candidates[1][0] >= .025):
        return candidates[0][1]
    if not subsection:
        return None
    # A specific construction is already selected. Use its unique operation
    # for the same material, without inferring an unmentioned layer or unit.
    operation = {'керамогранит', 'покраска', 'грунтовка', 'шпаклевка', 'пароизоляция',
                 'гидроизоляция', 'пеностекло', 'армстронг', 'грильято', 'праймер'} & name_terms
    if len(operation) != 1:
        return None
    possible = []
    for row in reference:
        tokens = _tokens(row['name'])
        if not operation <= tokens:
            continue
        source_mm = set(re.findall(r'(\d+(?:[.,]\d+)?)\s*мм\b', name[:120]))
        target_mm = set(re.findall(r'(\d+(?:[.,]\d+)?)\s*мм\b', _norm(row['name'])))
        if source_mm and target_mm and source_mm.isdisjoint(target_mm):
            continue
        possible.append(row)
    if len(possible) == 1:
        return possible[0]
    if operation == {'праймер'}:
        material = [row for row in possible if _norm(row['name']).startswith('праймер')]
        if len(material) == 1:
            return material[0]
    if operation == {'покраска'} and not re.search(r'прост|улучш|высококачествен', name):
        simple = [row for row in possible if _norm(row['name']) == 'покраска простая']
        return simple[0] if len(simple) == 1 else None
    return None
