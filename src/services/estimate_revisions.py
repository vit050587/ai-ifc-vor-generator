"""Recognize explicit before/after columns without using project-specific offsets."""
import re


def norm(value):
    return re.sub(r'\s+', ' ', str(value or '').casefold().replace('ё', 'е')).strip()


def schema(parent, child):
    """Select the final state of a two-row comparative estimate header.

    Numeric values never fall back to old values or change columns. Only blank
    repeated code/name cells can reuse their declared before-change counterpart.
    """
    result = {}
    starts = [i for i, text in enumerate(parent) if norm(text)]
    for pos, start in enumerate(starts):
        text = norm(parent[start])
        end = starts[pos + 1] if pos + 1 < len(starts) else len(parent)
        field = ('code' if 'шифр' in text and not any(v in text for v in ('ссылк', 'документац')) else 'name' if 'наименован' in text else
                 'unit' if 'ед' in text and 'изм' in text else
                 'quantity' if 'объем' in text or 'колич' in text else
                 'total' if 'стоимост' in text and not any(v in text for v in ('разниц', 'единиц', 'увеличен', 'снижен')) else None)
        if field is None or field in result:
            continue
        if field == 'unit':
            result[field] = start
            continue
        final = next((i for i in range(start, min(end, len(child))) if re.search(r'(?:с учетом|после) изменен', norm(child[i]))), None)
        before = next((i for i in range(start, min(end, len(child))) if 'до изменен' in norm(child[i])), None)
        if final is not None:
            result[field] = final
            if before is not None:
                result[field + '_before'] = before
                if field in ('quantity', 'total'):
                    result[field + '_changes'] = list(range(before + 1, final))
                    for i in result[field + '_changes']:
                        label = norm(child[i])
                        if label == '+' or label.startswith('увеличение') and '/' not in label:
                            result[field + '_increase'] = i
                        if label in ('-', '−') or label.startswith(('снижени', 'уменьшени')):
                            result[field + '_decrease'] = i
            if field == 'total':
                result['priceLevel'] = 'current' if 'текущ' in text else 'unspecified'
    if 'quantity_before' in result and 'total_before' in result:
        result['revision'] = True
        result['number'] = next((i for i, v in enumerate(parent) if 'смете' in norm(v) and 'п/п' in norm(v)), None)
    return result if all(key in result for key in ('code', 'name', 'unit', 'quantity', 'total')) else None


def describe(schema, row, number, factor):
    """Keep the original amounts for audit. Only an explicit increase proves an addition."""
    def value(key):
        index = schema.get(key)
        return row[index] if index is not None and index < len(row) else None

    previous = {}
    changed = added = False
    for field in ('quantity', 'total'):
        final = number(value(field))
        old = number(value(field + '_before'))
        delta = any(number(row[i]) for i in schema[field + '_changes'] if i < len(row))
        if old is None:
            if delta and final:
                added = True
            else:
                old = final
        if final is not None and old is not None and abs(final - old) > (0.005 if field == 'total' else 1e-8):
            changed = True
        previous[field] = old * factor if field == 'quantity' and old is not None else old
    for field in ('code', 'name'):
        old, final = value(field + '_before'), value(field)
        previous[field] = old or (None if added else final)
        changed |= bool(old and final and norm(old) != norm(final))
    if number(value('quantity')) == 0 and previous['quantity'] and number(value('total')) == 0:
        state = 'removed'
    elif added:
        state = 'added'
    elif number(value('quantity')) is None or number(value('total')) is None:
        state = 'incomplete'
    else:
        state = 'changed' if changed else 'unchanged'
    result = {'state': state, 'before': previous, 'number': value('number')}
    for key in ('increase', 'decrease'):
        qty, amount = (number(value(field + '_' + key)) for field in ('quantity', 'total'))
        if qty or amount:
            result[key] = {'quantity': qty * factor if qty is not None else None, 'total': amount}
    return result


def price_check(positions):
    """Compare project unit prices without assigning a period to a price."""
    from decimal import Decimal, ROUND_HALF_UP
    from .estimate_comparison import number

    groups = {}
    revised = False
    for parent in positions:
        for item in (parent, *parent.get('resources', [])):
            unit = item.get('unit')
            revision = item.get('revision')
            if not unit or not item.get('code'):
                continue
            if revision:
                revised = True
                if norm(revision['before'].get('code')) not in ('', norm(item['code'])):
                    continue
                # The final total blends the original and changed quantities.
                parts = [('before', revision['before']), ('decrease', revision.get('decrease')),
                         ('increase', revision.get('increase'))]
            else:
                parts = [('position', item)]
            for label, part in parts:
                if not part:
                    continue
                qty, amount = number(part.get('quantity')), number(part.get('total'))
                if not qty or not amount or part.get('incomplete'):
                    continue
                if part.get('resources'):
                    # The printed footer includes separately listed resources.
                    if not part.get('hasFooter'):
                        continue
                    costs = [number(r.get('total')) for r in part['resources']]
                    if None in costs:
                        continue
                    amount -= sum(costs)
                if amount / qty <= 0:
                    continue
                code = str(part.get('code') or item['code']).strip()
                source = item.get('source') or {}
                price = (amount / qty).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                # A printed base component is rounded to kopecks before indexation.
                factors = part.get('factors') or {}
                rounding = Decimal(1)
                for component, values in factors.items():
                    if not isinstance(values, dict):
                        continue
                    index = abs(number(values.get('index')) or 0)
                    if component == 'labor':
                        # Overhead and profit are also calculated on rounded wages.
                        rates = sum(number(factors.get(k)) or 0 for k in ('overhead_rate', 'profit_rate'))
                        index *= 1 + Decimal(rates) / 100
                    rounding += index
                error = Decimal('0.005') * rounding / abs(qty)
                groups.setdefault((norm(code), unit), []).append((
                    amount / qty, error, dict(row=source.get('row'), sheet=source.get('sheet'),
                                              label=label, price=price, code=code)))

    checked, examples = 0, []
    for (_, unit), entries in groups.items():
        if len(entries) < 2:
            continue
        checked += 1
        low = min(entries, key=lambda x: x[0] + x[1])
        high = max(entries, key=lambda x: x[0] - x[1])
        if high[0] - high[1] > low[0] + low[1] and high[2]['price'] != low[2]['price']:
            examples.append(dict(code=low[2]['code'], unit=unit, low=low[2], high=high[2]))
    return dict(checked=checked, examples=examples) if checked or revised else None
