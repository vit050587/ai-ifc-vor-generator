"""Extract verified work-coefficient clauses from one edition of ТСН-2001.12."""
import json
import re
import sys
from pathlib import Path

import fitz


def parse(path, addition):
    with fitz.open(path) as pdf:
        pages = [page.get_text() for page in pdf]
    text = '\n'.join(pages)
    results = []
    for clause, next_clause, coefficients in (
        ('3.4.6', '3.4.7', {'labor_and_wages': 1.15, 'machine_operation': 1.25}),
        ('3.4.16', '3.4.17', {'labor_and_wages': 1.3, 'machine_operation': 1.3}),
        ('3.4.30', '3.5.1', None),
    ):
        pattern = rf'(?m)^\s*{re.escape(clause)}\.\s+(?=[А-Я])'
        match = re.search(pattern, text)
        if not match:
            raise ValueError(f'Не найден пункт {clause}')
        end = re.search(rf'(?m)^\s*{re.escape(next_clause)}\.\s+', text[match.end():])
        if not end:
            raise ValueError(f'Не найден конец пункта {clause}')
        section = re.sub(r'\s+', ' ', text[match.start():match.end()+end.start()]).strip()
        page = next(i for i, t in enumerate(pages, 1) if re.search(pattern, t))
        if clause != '3.4.30':
            for value in coefficients.values():
                # From addition 79 the value is printed in appendix 8 instead.
                appendix = next((p for p in pages if '12.00.01.08.001' in p), '') if clause == '3.4.16' else ''
                if str(value).replace('.', ',') not in section and str(value).replace('.', ',') not in appendix:
                    raise ValueError(f'Не найден коэффициент {value} в пункте {clause}')
            results.append({'clause': clause, 'condition': section, 'coefficients': coefficients, 'source_page': page})
            continue
        matches = list(re.finditer(r'(?<!\w)([абвг])\)\s+для объектов', section))
        if not matches:
            raise ValueError('Не найдены подпункты 3.4.30')
        for i, part in enumerate(matches):
            segment = section[part.start():matches[i+1].start() if i+1 < len(matches) else len(section)]
            value = re.search(r'[–—-]\s*(1[,\.]\d+)', segment)
            if not value:
                raise ValueError(f'Не найден коэффициент подпункта {part[1]}')
            factor = float(value[1].replace(',', '.'))
            results.append({'clause': f'3.4.30.{part[1]}', 'condition': section,
                            'coefficients': {'labor_and_wages': factor, 'machine_operation': factor},
                            'source_page': page})
    return {'document': {'code': 'ТСН-2001.12', 'addition': int(addition),
                         'source': 'https://niac.mos.ru/standards/tsn-2001/collectors-tsn-2001/tsn-2001-12/index.php'},
            'items': results, 'coverage': '3.4.6, 3.4.16, 3.4.30'}


if __name__ == '__main__':
    result = parse(sys.argv[1], int(sys.argv[2]))
    Path(sys.argv[3]).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
