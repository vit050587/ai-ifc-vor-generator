"""Section dimensions for column/pylon grouping, including wall-based exports."""
import re
from .ifc_quantities import number


def enrich(row):
    text = ' '.join(str(row.get(k) or '') for k in ('Имя','Name','Тип элемента','IfcClass','Тип (RU)'))
    code = re.sub(r'\D','',str(row.get('Код мсск') or row.get('RUS_MSSK_Element_Code') or ''))
    if not (code.startswith(('301640','301650')) or re.search(r'пилон|колонн|IfcColumn',text,re.I)):
        return row

    def first(keys):
        for key in keys:
            value = number(row.get(key))
            if value is not None and value > 0:
                return value
        return None

    wall = 'Wall' in str(row.get('Тип элемента') or row.get('IfcClass') or '')
    width = first(('QTO_Qto_WallBaseQuantities_Длина_Width_мм','QTO::Qto_WallBaseQuantities::Width',
                   'Длина_Width_мм','Толщина, мм','Ширина_сечения_мм','Ширина, мм'))
    # Wall length is the second section side; a column's vertical Length is not.
    length = first(('QTO_Qto_WallBaseQuantities_Длина_Length_мм','QTO::Qto_WallBaseQuantities::Length'))
    if length is None and wall:
        length = first(('Длина, мм','Длина_Length_мм'))
    if length is None and not wall:
        length = first(('Глубина_сечения_мм','Длина_Depth_мм','QTO::Qto_ColumnBaseQuantities::Depth'))
    result = dict(row)
    if width and length and not re.search(r'кругл|оваль|тавров|двутавр|криволин|радиус|[Ø⌀]',text,re.I):
        result['Ширина, мм'] = min(width,length)
        result['Сечение, мм2'] = first(('Сечение, мм2',)) or width*length
        if not first(('Периметр, мм',)):
            result['Периметр, мм'] = 2*(width+length)
    elif width:
        result['Ширина, мм'] = width
    return result


def enrich_frame(frame):
    """Keep one calculation for previews, legacy workbooks and new exports."""
    import pandas as pd
    return pd.DataFrame([enrich(row) for row in frame.to_dict('records')],index=frame.index) if len(frame) else frame
