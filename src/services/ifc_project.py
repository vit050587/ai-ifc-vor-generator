"""Project address from spatial IFC entities, without reopening the model."""
import re

from ifcopenshell.util.element import get_psets

ADDRESS_VERSION = 2


def _address_value(value):
    if not isinstance(value, str):
        return None
    value = ' '.join(value.split()).strip(' ,;')
    if value.casefold() in {'', '-', 'адрес проекта', 'укажите адрес', 'адрес объекта',
                             'project address', 'enter address'}:
        return None
    return value


def extract_address(model):
    entities = model.by_type('IfcBuilding') + model.by_type('IfcSite')
    # Exporters often leave the postal address at its template default.
    for entity in entities + model.by_type('IfcProject'):
        for properties in get_psets(entity).values():
            for name, value in properties.items():
                key = re.sub(r'[\W_]+', '', name).casefold()
                key = re.sub(r'^(mge|rus)', '', key)
                if key in {'address', 'projectaddress', 'buildingaddress', 'siteaddress',
                           'адрес', 'адресобъекта', 'адресстроительства', 'адресздания'}:
                    address = _address_value(value)
                    if address:
                        return address
    for entity in entities:
        address = getattr(entity, 'BuildingAddress', None) or getattr(entity, 'SiteAddress', None)
        if address is None:
            continue
        country = (getattr(address, 'Country', None) or '').strip().casefold()
        if country and country not in {'россия', 'российская федерация', 'рф', 'russia',
                                       'russian federation', 'ru', 'rus'}:
            continue
        lines = getattr(address, 'AddressLines', None) or ()
        if any(line.strip() and (not _address_value(line) or 'yankee division' in line.casefold()) for line in lines):
            continue
        parts = list(lines)
        parts.extend(getattr(address, key, None) for key in
                     ('Town', 'Region', 'PostalCode', 'Country'))
        parts = list(dict.fromkeys(str(part).strip() for part in parts if part and str(part).strip()))
        if parts:
            return ', '.join(parts)
    return None


def session_title(session):
    if session.get('title'):
        return session['title']
    if session.get('source_type') == 'ifc':
        return session.get('project_address') or 'Россия, адрес объекта не указан'
    return (session.get('project_address') or session.get('pdf_file_name')
            or session.get('original_filename') or 'Проект ' + session['session_id'][:8])
