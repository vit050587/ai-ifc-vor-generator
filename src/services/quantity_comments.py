"""Calculation notes belong to quantity cells; missing quantities stay blank."""
from openpyxl.comments import Comment
from openpyxl.styles import PatternFill


def annotate(cell, *notes, warning=False):
    parts = [cell.comment.text] if cell.comment else []
    parts.extend(str(note).strip() for note in notes if note is not None and str(note).strip())
    text = '\n\n'.join(dict.fromkeys(parts))
    if text:
        cell.comment = Comment(text, 'Расчёт объёма')
        cell.comment.width, cell.comment.height = 600, 320
    if warning:
        cell.fill = PatternFill('solid', fgColor='FFF2CC')


def quantity_note(record):
    sources = record.get('volume_sources') or [record.get('work', {}).get('volume_source')]
    source = '\n'.join(dict.fromkeys(str(s) for s in sources if s and str(s) != 'nan'))
    title = str(record.get('title') or '').lower()
    rule = ''
    if str(record.get('code') or '').startswith('3.6-'):
        if 'опалуб' in title:
            rule = 'п. 2.8: опалубливаемая поверхность фундаментов и колонн; стены без вычета проёмов; перекрытия без вычета отверстий; марши по горизонтальной проекции'
        elif 'арматур' in title or 'закладн' in title:
            rule = 'п. 2.9: масса укладываемых арматурных изделий и закладных деталей, т'
        elif 'уход за бетон' in title:
            rule = 'п. 2.12: количество по единице выбранной расценки — укрываемая поверхность или проектный объём бетона'
        elif 'бетониров' in title:
            rule = 'п. 2.10: проектный объём бетона, м³; соответствие границам проекта проверяется отдельно'
    notes = [source or 'Подробный источник расчёта не сохранён; количество взято из исходного перечня.']
    if rule:
        notes.append('ТСН-2001.3-6, техническая часть, ' + rule + '.')
    return '\n'.join(notes)
