"""Construction method is independent of material, IFC class and geometry."""
import re

FIELD = 'Технология конструкции'
LABELS = {'precast': 'Сборные конструкции', 'monolithic': 'Монолитные конструкции',
          'unknown': 'Технология не указана', 'conflicting': 'Противоречивые признаки технологии'}


def construction_method(row):
    explicit = set()
    for key, value in row.items():
        if 'constructionmethod' in re.sub(r'[_\s]', '', str(key).lower()) or key == FIELD:
            text = re.sub(r'[\s_-]', '', str(value).lower())
            if text in ('precast', 'prefabricated', 'сборный', 'сборная', 'сборные', 'сборныеконструкции'):
                explicit.add('precast')
            elif text in ('insitu', 'castinsitu', 'castinplace', 'monolithic', 'монолитный', 'монолитная', 'монолитныеконструкции'):
                explicit.add('monolithic')
            elif text == 'conflicting':
                return 'conflicting'
    if explicit:
        return next(iter(explicit)) if len(explicit) == 1 else 'conflicting'
    fields = ('Name', 'Имя', 'ObjectType', 'Материал', 'material', 'name')
    values = [row.get(key) for key in fields]
    values.extend(value for key, value in row.items() if str(key).lower().endswith(('mge_name', 'mge_material')))
    text = ' '.join(str(value or '') for value in values)
    precast = bool(re.search(r'сборн|\bprecast\b|\bprefabricated\b', text, re.I))
    monolithic = bool(re.search(r'монолит|\bcast[ _-]?in[ _-]?(?:situ|place)\b', text, re.I))
    return 'conflicting' if precast and monolithic else 'precast' if precast else 'monolithic' if monolithic else 'unknown'


def is_monolithic_work(title, code=''):
    """Factory-made concrete is not poured, formed or reinforced on site."""
    return str(code or '').startswith('3.6-') or bool(re.search(
        r'опалуб|бетониров|армирован|установк[^.;]*арматур|уход[^.;]*бетон', str(title or ''), re.I))
