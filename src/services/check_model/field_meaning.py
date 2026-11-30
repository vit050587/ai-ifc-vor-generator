"""Test interpretations against independent quantities; never use guesses as input."""
import math
import re
from collections import defaultdict
from types import SimpleNamespace

from .geometry import resolve_geometry, to_number, _class_group


def name(key):
    return str(key).rsplit('::', 1)[-1].strip().rstrip('*').strip()


def dimension(key):
    text = name(key).lower()
    if 'area' in text or 'площад' in text:
        return 2
    if 'volume' in text or 'объём' in text or 'объем' in text:
        return 3
    if any(word in text for word in ('length', 'width', 'height', 'depth', 'thickness', 'perimeter', 'diameter', 'длина', 'ширина', 'высота', 'глубина', 'толщина', 'периметр', 'диаметр')):
        return 1
    return None


def is_bbox(key):
    return 'bbox' in str(key).casefold()


def nonstandard(key, expected):
    return not is_bbox(key) and name(key) not in expected and (str(key).startswith(('Свойство::', 'QTO::', 'QTO_geom::', 'RUS_', 'MGE_')) or dimension(key))


def _number(value):
    n = to_number(value)
    return n if n is not None and math.isfinite(n) and n > 0 else None


def _scales(key, power):
    text = str(key).lower().replace('²', '2').replace('³', '3')
    if re.search(r'(?:мм|mm)' + (str(power) if power > 1 else r'(?!\d)'), text):
        return [(1000 ** -power, 'мм' + (str(power) if power > 1 else ''))]
    if re.search(r'(?<![а-яa-z])(?:м|m)' + (str(power) if power > 1 else r'(?!\d)'), text):
        return [(1, 'м' + (str(power) if power > 1 else ''))]
    # The unknown field's units are hypotheses too, never an automatic conversion.
    return [(1, 'м' + (str(power) if power > 1 else '')),
            (1000 ** -power, 'мм' + (str(power) if power > 1 else ''))]


_MEANINGS = {'NetSideArea': 'Чистая площадь одной боковой грани',
          'GrossSideArea': 'Площадь одной боковой грани без вычета проёмов',
          'NetFootprintArea': 'Чистая площадь проекции в плане',
          'GrossFootprintArea': 'Площадь проекции в плане без вычетов',
          'NetSurfaceArea': 'Чистая площадь поверхности',
          'GrossSurfaceArea': 'Полная площадь поверхности без вычетов',
          'OuterSurfaceArea': 'Площадь наружной поверхности',
          'CrossSectionArea': 'Площадь поперечного сечения',
          'NetVolume': 'Чистый объём', 'GrossVolume': 'Объём без вычетов',
          'Volume': 'Объём', 'Объём_м3': 'Объём', 'Объем_м3': 'Объём',
          'Thickness': 'Толщина', 'Depth': 'Глубина', 'Diameter': 'Диаметр',
          'NetArea': 'Площадь нетто (вид поверхности не уточнён)',
          'GrossArea': 'Площадь брутто (вид поверхности не уточнён)',
          'Length': 'Длина', 'Width': 'Ширина',
          'Height': 'Высота', 'Perimeter': 'Периметр',
          'Горизонтальная_проекция_м2': 'Площадь горизонтальной проекции',
          'Площадь_опалубки_м2': 'Площадь опалубки'}


def declared_meaning(key, ifc_class):
    leaf = name(key).removeprefix('RUS_')
    if leaf == 'Area' and name(key).startswith('RUS_'):
        return 'Площадь по RUS_Area (вид поверхности не уточнён)'
    if leaf == 'Area' and _class_group(ifc_class) == 'opening':
        return 'Площадь проёма'
    if leaf == 'Width' and re.search(r'^QTO::.*(?:Wall|Slab).*::Width$',str(key),re.I):
        return 'Толщина'
    if leaf in ('NetArea','GrossArea') and _class_group(ifc_class) in ('slab','opening'):
        return ('Чистая площадь грани плиты / проёма' if leaf == 'NetArea'
                else 'Площадь грани плиты / проёма без вычетов')
    return _MEANINGS.get(leaf)


def _references(row, power):
    clean = row
    group = _class_group(row.get('IfcClass'))
    references = []

    def add(meaning, formula, value, inputs):
        if _number(value):
            references.append(dict(meaning=meaning, formula=formula, calculated=float(value), inputs=inputs))

    for key, raw in clean.items():
        label = declared_meaning(key, row.get('IfcClass'))
        if label and dimension(key) == power and _number(raw):
            # QTO dump conventions: lengths in mm, areas in m², volumes in m³.
            scale = 0.001 if power == 1 else _scales(key, power)[0][0]
            add(label, f'Совпадение с {key}', float(_number(raw)) * scale, {key: raw})

    dims, inputs = {}, {}
    for symbol, attribute in [('L','Length'), ('W','Width'), ('H','Height'), ('t','Thickness'), ('P','Perimeter')]:
        trace = {}
        value = resolve_geometry(SimpleNamespace(name='RUS_' + attribute, unit='м'), clean,
                                 row.get('IfcClass'), trace=trace)
        if _number(value) and trace and not any(dimension(k) in (2, 3) for k in trace):
            dims[symbol] = float(value)
            inputs[symbol] = trace

    def formula(label, text, symbols, calculate):
        if all(symbol in dims for symbol in symbols):
            values = {symbol: dims[symbol] for symbol in symbols}
            add(label, text + '; ' + ', '.join(f'{k}={v:g} м' for k,v in values.items()),
                calculate(values), {key: value for symbol in symbols for key,value in inputs[symbol].items()})

    if power == 2:
        if group == 'wall':
            formula('Площадь одной боковой грани без вычета проёмов','L × H','LH',lambda d:d['L']*d['H'])
            formula('Площадь проекции в плане без вычетов','L × t','Lt',lambda d:d['L']*d['t'])
            for key, raw in clean.items():
                if name(key) in ('NetVolume', 'RUS_Volume') and _number(raw) and 't' in dims:
                    add('Чистая площадь одной боковой грани','Vнетто / t; '
                        f'Vнетто={_number(raw):g} м3, t={dims["t"]:g} м',
                        (_number(raw) * _scales(key,3)[0][0])/dims['t'], {key:raw, **inputs['t']})
        elif group in ('slab', 'opening'):
            symbols = 'WH' if group == 'opening' else 'LW'
            formula('Площадь прямоугольной грани / габарита', ' × '.join(symbols),symbols,
                    lambda d:math.prod(d.values()))
            if group == 'slab':
                formula('Площадь торцов плиты по периметру','P × t','Pt',lambda d:d['P']*d['t'])
        elif group == 'beam':
            formula('Площадь прямоугольного сечения','W × H','WH',lambda d:math.prod(d.values()))
    return references


def analyse(raw_rows, expected):
    groups = defaultdict(list)
    for raw in raw_rows:
        row = {key: value for key, value in raw.items() if not is_bbox(key)}
        for key, value in row.items():
            if value not in (None, '') and nonstandard(key, expected):
                groups[(key, row.get('IfcClass') or 'Класс не указан')].append(row)
    results = []
    references = {}
    for (key, cls), rows in sorted(groups.items()):
        power = dimension(key)
        numeric = sum(_number(row[key]) is not None for row in rows)
        candidates = {}
        for row in rows if power else ():
            value = _number(row[key])
            if value is None:
                continue
            cache_key = (id(row),power)
            if cache_key not in references:
                references[cache_key] = _references(row, power)
            refs = [ref for ref in references[cache_key] if key not in ref['inputs']]
            for scale, unit in _scales(key, power):
                by_meaning = defaultdict(list)
                for ref in refs:
                    by_meaning[ref['meaning']].append(ref)
                for meaning, options in by_meaning.items():
                    candidate = candidates.setdefault((meaning,unit),dict(meaning=meaning, unit=unit,
                        matched=0, checked=0, examples=[]))
                    candidate['checked'] += 1
                    best = min(options,key=lambda r:abs(value*scale-r['calculated'])/r['calculated'])
                    error = abs(value*scale-best['calculated'])/best['calculated']
                    if error <= .01:
                        candidate['matched'] += 1
                        if len(candidate['examples']) < 3:
                            candidate['examples'].append(dict(best,guid=row.get('GlobalId',''),
                                raw_value=value, normalized_value=value*scale, error_percent=round(error*100,4)))
        ranked = sorted(candidates.values(), key=lambda c:(-c['matched'], -c['checked'], c['meaning'],c['unit']))
        supported = [c for c in ranked if c['matched']]
        top = supported[0] if supported else None
        tied = [c for c in supported if c['matched']==top['matched'] or
                (c['matched']/numeric >= .9 and top['matched']-c['matched'] <= .05*numeric)] if top else []
        if not top:
            status, meaning = 'unknown', 'Смысл не установлен'
        elif len(tied)>1:
            status, meaning = 'ambiguous', 'Несколько подходящих гипотез'
        elif top['matched'] < 3:
            status, meaning = 'small_sample', 'Предположение: ' + top['meaning']
        elif top['matched']/numeric < .9:
            status, meaning = 'inconsistent', 'Непостоянный смысл: ' + top['meaning']
        else:
            status, meaning = 'probable', 'Вероятно: ' + top['meaning']
        declared = declared_meaning(key,cls)
        if declared:
            status, meaning = 'by_name', declared
        relevant = next((c for c in ranked if c['meaning']==declared and c['matched']), None) if declared else top
        if relevant:
            comparison = f"{relevant['matched']} из {numeric}: {relevant['meaning']}"
            if declared and numeric >= 3 and relevant['matched'] == numeric:
                status = 'verified'
        elif top:
            comparison = (f"{top['matched']} из {numeric}: численно совпадает с «{top['meaning']}»; "
                          f"смысл по имени — «{declared}»")
        else:
            comparison = 'Нет независимого подтверждения указанного смысла'
        reason = ('Проверено по другим исходным полям без bbox; допуск 1%. '
                  'Единицы неизвестного поля также проверяются как гипотеза. '
                  'Совпадение может означать копирование значения и не доказывает формулу автора модели.' if top else
                  'Нет совпавших независимых данных для геометрической интерпретации.' if power else
                  'Геометрический смысл по этому имени и типу данных не установлен.')
        if declared:
            reason = ('Назначение следует из имени поля. Совпадение значений с другим размером '
                      'само по себе не меняет этот смысл. ' + reason)
        results.append(dict(field=key, ifc_class=cls, count=len(rows), numeric=numeric,
            status=status, meaning=meaning, declared_meaning=declared, candidates=ranked,
            comparison=comparison, reason=reason))
    return results


def explanation(item):
    lines = [item['meaning'],item['reason'],f'Числовых положительных значений: {item["numeric"]} из {item["count"]}.']
    for candidate in item['candidates'][:5]:
        lines.append(f'{candidate["meaning"]}; единица поля: {candidate["unit"]}; '
                     f'совпало {candidate["matched"]} из {candidate["checked"]} проверенных.')
        for example in candidate['examples']:
            lines.append(f'GUID {example["guid"]}: {example["formula"]}; расчёт={example["calculated"]:g}; '
                         f'поле={example["raw_value"]:g}; после приведения={example["normalized_value"]:g}; '
                         f'отклонение={example["error_percent"]:g}%. '
                         'Источники: ' + '; '.join(f'{k}={v}' for k,v in example['inputs'].items()))
    return '\n'.join(lines)
