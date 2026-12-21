"""Moscow TSN zones, in longitude/latitude order (WGS84)."""
import json
import logging
import os
import re
import threading
import time
from functools import cache
from pathlib import Path

import requests
from shapely.errors import ShapelyError
from shapely.geometry import MultiLineString, Point, shape

from src.core.cache_manager import CacheManager
from .tsn_coeffs import LOCATION_ZONES

_DATA = Path(__file__).resolve().parents[2] / 'data'
_HEADERS = {'User-Agent': 'AI-IFC-VOR-Generator/1.0 (Moscow estimate zones)'}
_ERRORS = (requests.RequestException, ShapelyError, ValueError, LookupError, TypeError, AttributeError, OSError)
_street_lock = threading.Lock()
_lock = threading.Lock()
_next_request = 0


@CacheManager.memory.cache
def _fetch(url, query, polygon):
    global _next_request
    time.sleep(max(0, _next_request - time.monotonic()))
    params = dict(q='Москва, ' + query, format='jsonv2', countrycodes='ru', addressdetails=1, limit=3)
    if polygon:
        params.update(polygon_geojson=1, polygon_threshold=0.00005)
    try:
        response = requests.get(url, params=params, timeout=(3, 7),
                                headers=_HEADERS)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError('Invalid Nominatim result')
        return rows
    finally:
        _next_request = time.monotonic() + 1.1


def search(query, polygon=False):
    url = os.getenv('NOMINATIM_URL', 'https://nominatim.openstreetmap.org/search')
    with _lock:
        return _fetch(url, query, polygon)


@cache
def _rings():
    path = _DATA / 'moscow_rings.geojson'
    return {(f['properties']['zone'], f['properties']['edge']): shape(f['geometry'])
            for f in json.loads(path.read_text(encoding='utf-8'))['features']}


def zones(geometry):
    # The carriageways enclose a strip shared by both adjacent zones.
    possible = []
    for key in ('garden', 'ttk', 'mkad'):
        if geometry.intersects(_rings()[key, 'outer']):
            possible.append(key)
        if _rings()[key, 'inner'].contains_properly(geometry):
            return possible
    return possible + ['outside']


def _key(value):
    return re.sub(r'[^а-яa-z0-9/-]', '', value.casefold().replace('ё', 'е'))


def _district(value):
    return _key(value).replace('район', '')


@cache
def _local_streets():
    data = json.loads((_DATA / 'moscow_streets.geojson').read_text(encoding='utf-8'))
    return {_key(f['properties']['name']): shape(f['geometry']) for f in data['features']}


@CacheManager.memory.cache
def _fetch_street(url, street):
    names = (street, street + ' (дублёр)', street + ' (дублер)')
    ways = ''.join(f'way["name"={json.dumps(name, ensure_ascii=False)}];' for name in names)
    query = ('[out:json][timeout:15];area["ISO3166-2"="RU-MOW"]["boundary"="administrative"]->.city;'
             f'({ways});way._["highway"](area.city);out geom;')
    response = requests.get(url, params={'data': query}, headers=_HEADERS, timeout=(3, 20))
    response.raise_for_status()
    data = response.json()
    # Overpass can return partial results with HTTP 200 on timeout.
    if data.get('remark') or not isinstance(data.get('elements'), list):
        raise ValueError('Incomplete Overpass response')
    lines = []
    for way in data['elements']:
        if way['type'] != 'way' or way['tags']['name'] not in names:
            raise ValueError('Unexpected street in Overpass response')
        lines.append([(point['lon'], point['lat']) for point in way['geometry']])
    if lines:
        geometry = MultiLineString(lines)
        if not geometry.is_valid:
            raise ValueError('Invalid street geometry')
        return geometry


def _street_geometry(street):
    local = _local_streets().get(_key(street))
    if local is not None:
        return local
    url = os.getenv('OVERPASS_URL', 'https://maps.mail.ru/osm/tools/overpass/api/interpreter')
    with _street_lock:
        return _fetch_street(url, street)


def _district_geometry(district):
    for row in search(district, True):
        if (row.get('type') == 'administrative' and _district(row['name']) == _district(district)
                and row['address'].get('state') == 'Москва'):
            border = shape(row['geojson'])
            if border.geom_type in ('Polygon', 'MultiPolygon') and border.is_valid and not border.is_empty:
                return border


def _parts(address):
    text = address.split('(')[0]
    text = re.sub(r'\bул\.', 'улица', text, flags=re.I)
    text = re.sub(r'\bш\.', 'шоссе', text, flags=re.I)
    district = re.search(r'\b(?:р-н|район|муниципальное образование)\s+([а-яё-]+)', text, re.I)
    area = district[1] if district else ''
    if re.search(r'\bВороновское\b', text, re.I):
        area = 'Вороново'
    if district and 'муниципальное' in district[0].lower() and area.endswith('ское'):
        area = area[:-2] + 'ий'
    if area:
        area = area + ' район' if area.endswith(('ий', 'ый')) else 'район ' + area
    road = re.search(r'\b(?:улица|шоссе|проспект|проезд|переулок|бульвар|набережная|площадь|аллея|тупик)\b', text, re.I)
    if not road:
        return '', '', area
    name = re.split(r',|\bМосква\b', text[:road.start()], flags=re.I)[-1].strip()
    tail = text[road.end():].strip()
    if not name:
        parts = re.split(r',|\s+(?=\d+(?![\d-])|д\.)', tail, maxsplit=1)
        name, tail = parts[0], parts[1] if len(parts) > 1 else ''
    if not re.fullmatch(r'[а-яё0-9 .-]{1,65}', name, re.I):
        return '', '', area
    prefix = road[0].lower() == 'проспект' or (road[0].lower() == 'улица' and not name.endswith(('ая', 'яя')))
    street = f'{road[0]} {name}' if prefix else f'{name} {road[0]}'
    number = re.match(r'[, ]*(?:(?:земельный участок|владение|влд?|домовл|дом|д)\.?\s*)?'
                      r'(\d+(?:/\d+)?[а-яё]?(?:,?\s*(?:корп(?:ус)?|к|стр|с)\.?\s*\d+)*)', tail, re.I)
    km = re.match(r'[, ]*(\d+(?:-й)? км),\s*домовл\.?\s*(\d+)', tail, re.I)
    if km:
        return f'{street}, {km[1]}, {km[2]}', '', area
    return street, number[1] if number else '', area


def _result(message, possible=None, basis=None):
    possible = possible or list(LOCATION_ZONES)
    zone = possible[0] if basis and len(possible) == 1 else None
    labels = ' / '.join(LOCATION_ZONES[key][1] for key in possible)
    message += (' Зона: ' if zone else ' Возможные зоны: ') + labels + '.'
    if not zone:
        message += ' Укажите зону вручную.'
    return dict(zone=zone, possible_zones=possible, basis=basis, message=message)


def locate(address):
    street, number, area = _parts(address or '')
    query = ', '.join(filter(None, (street, number)))
    if not street and not area:
        return _result('Не удалось выделить улицу или район из адреса.' if address else 'Адрес объекта не найден.')
    try:
        matches, nearby, suburbs = [], set(), set()
        if ' км,' in query and area:
            query += ', ' + area.removeprefix('район ')
        rows = search(query) if street else []
        for row in rows:
            addr = row.get('address') or {}
            if addr.get('state') != 'Москва' or _key((addr.get('road') or '').split('(')[0]) != _key(street):
                continue
            suburb = addr.get('suburb', '')
            if area and _district(area) != _district(suburb):
                continue
            point = Point(float(row['lon']), float(row['lat']))
            if not (36 < point.x < 39 and 54 < point.y < 57):
                continue
            if number and _key(addr.get('house_number', '')) == _key(number):
                matches.append(point)
            else:
                nearby.update(zones(point))
                if 'район' in suburb:
                    suburbs.add(suburb)
        if matches:
            found = {zone for point in matches for zone in zones(point)}
            possible = [key for key in LOCATION_ZONES if key in found]
            p = matches[0]
            if len(matches) == 1:
                message = f'Найден адрес {query} ({p.y:.6f}, {p.x:.6f}).'
                if len(possible) > 1:
                    message += ' Точка попала на кольцевую дорогу.'
            else:
                message = f'Для {query} найдено несколько точек. Точное расположение не уточнено.'
                if len(possible) == 1:
                    message += ' Все найденные точки находятся в одной зоне.'
            return _result(message, possible, 'house' if len(matches) == 1 else 'matches')

    except _ERRORS:
        logging.getLogger(__name__).warning('Не удалось проверить адрес через Nominatim', exc_info=True)
        missing = f'Не удалось проверить точный адрес «{query}» через Nominatim.'
    else:
        missing = f'Не найден точный адрес «{query or address}».'
        if not number and ' км,' not in query:
            missing = 'Не удалось определить улицу и номер дома.' if not street else f'Не найден номер дома для «{street}».'

    name = street.split(',')[0]
    road = None
    if name:
        try:
            road = _street_geometry(name)
        except _ERRORS:
            logging.getLogger(__name__).warning('Не удалось загрузить геометрию улицы', exc_info=True)
        if road is not None:
            possible = zones(road)
            if len(possible) == 1:
                return _result(f'{missing} Проверена вся улица по данным OpenStreetMap.', possible, 'street')
            missing += ' Улица проходит через несколько зон.'
        else:
            missing += ' Не удалось получить полную геометрию улицы.'

    district = area or (next(iter(suburbs)) if len(suburbs) == 1 and road is None else '')
    if district:
        try:
            border = _district_geometry(district)
        except _ERRORS:
            logging.getLogger(__name__).warning('Не удалось получить границы района', exc_info=True)
            border = None
        if border is not None:
            if road is not None:
                section = road.intersection(border)
                if section.length == 0:
                    return _result(f'{missing} Не найден участок улицы в границах «{district}».', possible)
                section_zones = zones(section)
                return _result(f'{missing} Проверен участок улицы в границах района ({district}).',
                               section_zones, 'street_district')
            if area:
                return _result(f'{missing} Проверены границы района целиком ({district}).', zones(border), 'district')
            return _result(f'{missing} По соседним домам предполагается {district}.', zones(border))
        missing += f' Границы «{district}» не найдены.'
    if road is not None:
        return _result(missing, possible)
    if nearby:
        return _result(f'{missing} Найдены только отдельные точки улицы.',
                       [key for key in LOCATION_ZONES if key in nearby])
    return _result(missing)
