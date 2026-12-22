"""Разбор и рендер типового шаблона ВОР.

Шаблон — ``data/Типовой ВОР по КР.xlsx``, лист ``ВОР КР_ЖС``. Структура листа:

* колонки: ``A`` — № п/п, ``B`` — Наименование работ, ``C`` — Ед. изм.,
  ``D`` — Объем, ``E`` — Расчет объема, ``F`` — Обоснование объема работ;
* строки-заголовки: часть здания (``Подземная часть здания …``), раздел
  (``Раздел N. …``), подраздел (``Подраздел N. …``), геометрический/блочный
  заголовок (``Стены толщиной … мм``, ``Плита рампы`` и т. п.);
* строки-работы — целочисленный № п/п (``1``, ``2``, …);
* строки-ресурсы — дробный № п/п (``1.1``, ``2.3``, …);
* строки-варианты — без номера, но с наименованием (``-объемом до 5 м3``).

Модуль предоставляет:

* :func:`parse_template` — разбор листа в список :class:`TemplateRow`
  с восстановленным контекстом (часть/раздел/подраздел/тип конструкции);
* :func:`render_template` — запись заполненного ВОР в копию шаблона
  с сохранением структуры и форматирования.
"""

import copy
import os
import re
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Tuple

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from src.core.logger import setup_logger
from . import mapping
from .quantity import Quantity, source_summary

logger = setup_logger(__name__)

# Имя типового шаблона (в каталоге data/).
TEMPLATE_FILENAME = "Типовой ВОР по КР.xlsx"
DEFAULT_SHEET = "ВОР КР_ЖС"

# Каталог data/ относительно корня проекта.
_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    "data",
)


def resolve_template_path(data_dir: str = None, filename: str = TEMPLATE_FILENAME) -> str:
    """Находит файл типового шаблона в каталоге ``data/``.

    Имя файла на диске может быть записано в разной Unicode-форме (NFC/NFD),
    поэтому сравнение выполняется после нормализации.
    """
    import unicodedata

    data_dir = data_dir or _DATA_DIR
    target = unicodedata.normalize("NFC", filename)
    try:
        for name in os.listdir(data_dir):
            if unicodedata.normalize("NFC", name) == target:
                return os.path.join(data_dir, name)
    except FileNotFoundError:
        pass
    if filename == TEMPLATE_FILENAME:
        bundled = os.path.join(data_dir, "comparison_vor_template.xlsx")
        if os.path.isfile(bundled):
            return bundled
    return os.path.join(data_dir, filename)


# Путь к типовому шаблону по умолчанию.
DEFAULT_TEMPLATE_PATH = resolve_template_path()

# Количество колонок итогового ВОР (A..H).
COLUMNS = 8
# Первая строка с данными (строки 1–3 — шапка таблицы).
FIRST_DATA_ROW = 4

_INT_RE = re.compile(r"^\d+$")
_DEC_RE = re.compile(r"^\d+[.,]\d+$")


@dataclass
class TemplateRow:
    """Строка типового шаблона с восстановленным контекстом."""

    index: int                       # 1-based номер строки в листе
    kind: str                        # part|section|subsection|block|work|resource|variant|empty
    number: str = ""                 # значение колонки A
    name: str = ""                   # значение колонки B
    unit: str = ""                   # значение колонки C
    part_text: Optional[str] = None  # текст текущей части здания
    part: Optional[str] = None       # underground|above|parking
    section: Optional[str] = None    # текст текущего раздела
    subsection: Optional[str] = None  # текст текущего подраздела
    element_kind: Optional[str] = None  # тип конструкции (mapping.detect_kind)
    geometry: Optional[str] = None   # толщина/сечение/площадь текущего блока
    block_index: Optional[int] = None  # индекс строки-заголовка блока
    parking: bool = False            # строка относится к части «Автостоянка»


def _cell(ws, row: int, col: int):
    return ws.cell(row=row, column=col).value


def _text(value) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _classify(a: str, b: str, c: str) -> str:
    """Классифицирует строку шаблона по значениям колонок A/B/C."""
    if not a and not b and not c:
        return "empty"
    if a.startswith("Раздел "):
        return "section"
    if a.startswith("Подраздел "):
        return "subsection"
    if _INT_RE.match(a):
        return "work"
    if _DEC_RE.match(a):
        return "resource"
    if a and not b and not c:
        # Заголовок без номера и наименования — часть здания или блок.
        return "part" if mapping.detect_part(a) else "block"
    if not a and b:
        return "variant"
    return "other"


def _numbering_row(values):
    """The revised template includes a printed column-number row below headers."""
    return tuple(_text(value) for value in values[:5]) == ('1', '2', '3', '4', '5')


def _prepare_render_layout(ws):
    """Map the revised source columns into the existing calculated VOR output.

    Source E contains justification and F contains estimate requirements. Keep
    the source asset unchanged; output E/F/G/H remain calculation, justification,
    requirements and actual parameters, as expected by comparison and viewers.
    """
    compact = 'обоснован' in _text(ws.cell(2, 5).value).lower()
    if not compact:
        return
    merges = list(ws.merged_cells.ranges)
    for area in merges:
        ws.unmerge_cells(str(area))
    for row in range(1, ws.max_row + 1):
        for target, source in ((8, 7), (7, 6), (6, 5)):
            original, destination = ws.cell(row, source), ws.cell(row, target)
            destination.value = original.value
            destination._style = copy.copy(original._style)
            if original.comment:
                destination.comment = copy.copy(original.comment)
        ws.cell(row, 5).value = None
    for area in merges:
        if area.min_col >= 5:
            ws.merge_cells(start_row=area.min_row, end_row=area.max_row,
                           start_column=area.min_col + 1, end_column=area.max_col + 1)
        elif area.min_row == area.max_row == 1:
            ws.merge_cells(start_row=1, end_row=1, start_column=1, end_column=COLUMNS)
        else:
            ws.merge_cells(str(area))
    ws.cell(2, 5, 'Расчёт объёма')
    ws.cell(2, 5)._style = copy.copy(ws.cell(2, 6)._style)
    ws.merge_cells('E2:E3')
    ws.cell(3, 7).value = None
    ws.cell(3, 8).value = None
    ws.column_dimensions['E'].width = 60
    ws.column_dimensions['F'].width = 60


def parse_template(path: str = None, sheet_name: str = DEFAULT_SHEET) -> List[TemplateRow]:
    """Разбирает лист типового шаблона в список :class:`TemplateRow`."""
    path = path or DEFAULT_TEMPLATE_PATH
    wb = load_workbook(path, data_only=False)
    if sheet_name not in wb.sheetnames:
        raise ValueError(f"В шаблоне нет листа «{sheet_name}»")
    ws = wb[sheet_name]

    rows: List[TemplateRow] = []
    part_text = part = None
    section = subsection = None
    element_kind = None
    geometry = None
    block_index = None
    # Признак части «Автостоянка»: в шаблоне её подразделы озаглавлены как
    # «Подземная/Надземная часть», поэтому признак запоминается до конца листа
    # (автостоянка — последний раздел шаблона) и переносится во все строки.
    parking = False

    for r in range(FIRST_DATA_ROW, ws.max_row + 1):
        if r <= 4 and _numbering_row([_cell(ws, r, c) for c in range(1, 6)]):
            continue
        a = _text(_cell(ws, r, 1))
        b = _text(_cell(ws, r, 2))
        c = _text(_cell(ws, r, 3))
        kind = _classify(a, b, c)

        if kind == "empty":
            rows.append(TemplateRow(index=r, kind="empty", parking=parking))
            continue

        if kind == "part":
            part_text = a
            part = mapping.detect_part(a)
            section = subsection = None
            element_kind = mapping.detect_kind(a)
            geometry = None
            block_index = None
            if part == "parking":
                parking = True
        elif kind == "section":
            section = a
            subsection = None
            element_kind = mapping.detect_kind(a) or element_kind
            geometry = None
            block_index = None
        elif kind == "subsection":
            subsection = a
            element_kind = mapping.detect_kind(a) or element_kind
            geometry = None
            block_index = None
        elif kind == "block":
            block_index = r
            geometry = mapping.detect_geometry(a)
            block_kind = mapping.detect_kind(a)
            if block_kind:
                element_kind = block_kind

        rows.append(TemplateRow(
            index=r, kind=kind, number=a, name=b, unit=c,
            part_text=part_text, part=part, section=section,
            subsection=subsection, element_kind=element_kind,
            geometry=geometry if kind in ("block", "work", "resource", "variant") else None,
            block_index=block_index, parking=parking,
        ))

    logger.info("Шаблон ВОР разобран: строк %d (лист «%s»)", len(rows), sheet_name)
    return rows


# =====================================================================
#  Рендер заполненного ВОР
# =====================================================================

@dataclass
class OutputRow:
    """Строка итогового файла ВОР.

    ``src_index`` — номер строки-образца в шаблоне (для копирования стилей и
    текстов). ``volume``/``justification`` переопределяют значения колонок
    ``D``/``F`` (``None`` — оставить значение шаблона/пусто).
    """

    src_index: int
    label: Optional[str] = None          # переопределение колонки A (заголовок блока)
    volume: Optional[float] = None
    justification: Optional[str] = None
    name_override: Optional[str] = None  # переопределение колонки B
    extra: Dict[int, object] = field(default_factory=dict)
    hidden: bool = False


def with_release_work(rows, buckets):
    """Give starter bars their own work instead of folding them into cages."""
    if not buckets.get('releases') or any(mapping.rebar_bucket(r.name) == 'releases' for r in rows if r.kind == 'work'):
        return rows
    sample = next((r for r in rows if r.kind == 'work' and mapping.classify_work(r.name) == 'rebar'), None)
    if sample is None:
        return rows
    number = max(int(r.number) for r in rows if r.kind == 'work') + 1
    return [*rows, replace(sample, number=str(number), name='Устройство арматурных выпусков', unit='т')]


def with_kind(rows, kind):
    return [replace(row, element_kind=kind) for row in rows]


def render_template(output_rows: List[OutputRow], path: str = None,
                    sheet_name: str = DEFAULT_SHEET, output_path: str = None, stair_rows=None,
                    stair_control=None, stair_elements=None, allocation_rows=None) -> str:
    """Записывает заполненный ВОР в копию шаблона.

    Структура листа (заголовки, порядок разделов, форматирование) сохраняется:
    строки-заголовки копируются из шаблона, а строки работ/ресурсов получают
    заполненные столбцы «Объем» и «Обоснование объема работ». Дополнительные
    строки (при группировке по геометрии) копируют стиль строки-образца.
    """
    path = path or DEFAULT_TEMPLATE_PATH
    if not output_path:
        raise ValueError("Не задан путь для сохранения ВОР")

    # Шаблон-источник стилей/текстов (только чтение).
    src = load_workbook(path, data_only=False)
    out = src
    ws = out[sheet_name]
    _prepare_render_layout(ws)
    src_ws = out.copy_worksheet(ws)

    def write_text(target, column, value):
        if len(value) <= 30000:
            ws.cell(target, column).value = value
            return
        title = 'Расчёты объёмов'
        details = out[title] if title in out.sheetnames else out.create_sheet(title)
        if details.max_row == 1 and details.cell(1, 1).value is None:
            details.append(['Строка ВОР', 'Поле', 'Продолжение расчёта / источников'])
            details.column_dimensions['C'].width = 100
        start = details.max_row + 1
        for offset in range(0, len(value), 30000):
            details.append([target, 'Расчёт' if column == 5 else 'Источник', value[offset:offset + 30000]])
        ws.cell(target, column).value = f'{title}, строки {start}–{details.max_row}'

    max_row = ws.max_row
    if max_row >= FIRST_DATA_ROW:
        ws.delete_rows(FIRST_DATA_ROW, max_row - FIRST_DATA_ROW + 1)

    template_rows = parse_template(path, sheet_name)
    by_index = {item.index: item for item in template_rows}
    output_rows = [item for item in output_rows if not (
        by_index[item.src_index].kind == 'resource' and item.name_override is None
        and item.volume is None and not item.hidden)]
    output_rows = compact_resources(output_rows, template_rows)
    model_links = []
    for offset, row in enumerate(output_rows):
        target = FIRST_DATA_ROW + offset
        sample = src_ws[row.src_index]

        # Переносим стили строки-образца (и высоту строки).
        for col in range(1, COLUMNS + 1):
            src_cell = src_ws.cell(row=row.src_index, column=col)
            dst_cell = ws.cell(row=target, column=col)
            dst_cell._style = copy.copy(src_cell._style)
        ws.row_dimensions[target].height = src_ws.row_dimensions[row.src_index].height
        ws.row_dimensions[target].hidden = row.hidden

        # Значения колонок A/B/C берём из строки-образца.
        ws.cell(row=target, column=1).value = _cell(src_ws, row.src_index, 1)
        ws.cell(row=target, column=2).value = _cell(src_ws, row.src_index, 2)
        ws.cell(row=target, column=3).value = _cell(src_ws, row.src_index, 3)
        ws.cell(row=target, column=5).value = _cell(src_ws, row.src_index, 5)
        ws.cell(row=target, column=7).value = _cell(src_ws, row.src_index, 7)

        if row.label is not None:
            ws.cell(row=target, column=1).value = row.label
        if row.name_override is not None:
            ws.cell(row=target, column=2).value = row.name_override
        from .mapping import classify_work
        name = ws.cell(row=target, column=2).value
        if by_index[row.src_index].kind == 'work' and classify_work(name) == 'concrete':
            ws.cell(row=target, column=2).value = re.sub(
                r',\s*бетон\s+[ВB]\s*\d+(?:[.,]\d+)?(?:\s*,\s*[WFВФ]\s*\d+)*(?:\s+ГОСТ\s*[\d-]+)?',
                '', str(name or ''), flags=re.I)
        if row.volume is not None:
            cell = ws.cell(row=target, column=4)
            cell.value = float(row.volume)
            unit = str(row.extra.get(3,ws.cell(target,3).value) or "").strip().lower().rstrip(".")
            cell.number_format = "0.000" if unit in ("т","тонн","тонна","тн") else "0.00"
        if row.justification is not None:
            ws.cell(row=target, column=6).value = row.justification
        if isinstance(row.volume, Quantity):
            write_text(target, 5, row.volume.calculation)
            write_text(target, 6, source_summary(row.justification, row.volume.sources))
        for col, value in row.extra.items():
            ws.cell(row=target, column=col).value = value
        if row.volume is not None or row.justification:
            from ..quantity_comments import annotate
            reason = row.justification or ''
            count = len(row.volume.element_guids) if isinstance(row.volume, Quantity) else 0
            group_note = f'В расчёте {count} элементов IFC. Состав группы сохранён в связи строки с моделью.' if count > 1 else None
            annotate(ws.cell(target, 4), ws.cell(target, 5).value, reason, group_note,
                     warning=row.volume is None or any(word in reason.lower() for word in ('неполны', 'оценка', 'противореч')))
        from .stair_grouping import BAND_NAMES
        if row.name_override == '' and row.label:
            from openpyxl.styles import Alignment
            ws.merge_cells(start_row=target, end_row=target, start_column=1, end_column=COLUMNS)
            heading = ws.cell(target, 1)
            font = copy.copy(heading.font)
            font.bold = True
            heading.font = font
            heading.alignment = Alignment(wrap_text=True, vertical='center', horizontal='left')
            ws.row_dimensions[target].height = max(28, 18*((len(row.label)+119)//120))
        guids = getattr(row.volume, 'element_guids', ())
        if guids:
            model_links.append({'row': target, 'number': str(ws.cell(target, 1).value or ''),
                                'name': str(ws.cell(target, 2).value or ''),
                                'unit': str(ws.cell(target, 3).value or ''),
                                'quantity': float(row.volume), 'guids': list(guids),
                                'relation': 'quantity_contribution'})

    ws.cell(2, 7, 'Параметр\nот ВОР к ТСН')
    ws.cell(2, 8, 'Значения параметров')
    for column in (7, 8):
        ws.cell(2, column)._style = copy.copy(ws.cell(2, 6)._style)
    ws.column_dimensions['G'].width = 28
    ws.column_dimensions['H'].width = 55
    from openpyxl.styles import Alignment
    for cells in ws.iter_rows(min_row=2, min_col=7, max_col=8):
        for cell in cells:
            cell.alignment = Alignment(wrap_text=True, vertical='top')
            if cell.value:
                width = 28 if cell.column == 7 else 55
                lines = sum(max(1, (len(line) + width - 1) // width) for line in str(cell.value).splitlines())
                ws.row_dimensions[cell.row].height = max(ws.row_dimensions[cell.row].height or 15, lines * 15)
    ws.freeze_panes = None
    ws.print_area = f'A1:H{ws.max_row}'
    os.makedirs(os.path.dirname(os.path.abspath(output_path)) or ".", exist_ok=True)
    out.remove(src_ws)
    if stair_rows is not None:
        from .stair_report import write as write_stairs
        write_stairs(out, stair_rows)
    if stair_elements is not None:
        from .stair_report import write_elements
        write_elements(out, stair_elements)
    if allocation_rows is not None:
        from .allocation import write_control
        write_control(out, ws, allocation_rows, output_rows, FIRST_DATA_ROW)
    from ..workbook_notes import move_notes
    move_notes(out, volume_warnings=True)
    from .workbook import save_vor
    save_vor(out, output_path)
    out.close()
    from .model_links import save as save_model_links
    save_model_links(output_path, sheet_name, model_links)
    logger.info("ВОР сохранён: %s (строк %d)", output_path, len(output_rows))
    return output_path


def compact_resources(output, rows):
    """Inline a sole measured resource; retain multiple specifications as children."""
    from dataclasses import replace
    by_index = {r.index: r for r in rows}
    result = []
    for item in output:
        source = by_index[item.src_index]
        label = str(item.label if item.label is not None else source.number)
        is_resource = bool(re.fullmatch(r'\d+[.,]\d+', label))
        if is_resource and result:
            result[-1][1].append(item)
        else:
            result.append((item, []))
    from .mapping import classify_work, parse_concrete_spec
    flattened = []
    for parent, children in result:
        filled = [r for r in children if r.volume is not None and not r.hidden]
        if (len(filled) == 1 and parent.volume is not None and not parent.hidden
                and classify_work(by_index[parent.src_index].name) not in ("concrete", "embedded", "rebar", "thermoliner")
                and by_index[parent.src_index].element_kind not in ("insulation", "seam")):
            child = filled[0]
            source = by_index[child.src_index]
            name = child.name_override or source.name
            parent_source = by_index[parent.src_index]
            work_spec = parse_concrete_spec(parent.name_override or parent_source.name)
            resource_spec = parse_concrete_spec(name)
            if (classify_work(parent_source.name) == 'concrete' and work_spec and resource_spec
                    and work_spec != resource_spec):
                flattened.extend([parent, *children])
                continue
            unit = child.extra.get(3, source.unit)
            same = unit == parent.extra.get(3, parent_source.unit) and abs(float(parent.volume)-float(child.volume)) < 1e-8
            detail = name if same else f'{name} ({float(child.volume):g} {unit})'
            parent = replace(parent, name_override=(parent.name_override or parent_source.name) + '; Ресурс: ' + detail,
                             justification='; '.join(dict.fromkeys(filter(None, [parent.justification, child.justification]))))
            # Keep material provenance even when the work itself lacks model links.
            if same and isinstance(child.volume, Quantity) and not isinstance(parent.volume, Quantity):
                parent.volume = child.volume
            children = [r for r in children if r.hidden]
        flattened.extend([parent, *children])
    return flattened
