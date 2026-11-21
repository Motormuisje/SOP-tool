"""Metamorphic relations of the forecast reading with adjustments, from fixed seeds.

Where no oracle says what the answer is, a relation between two readings
still must hold: shuffling the material rows changes nothing per material;
multiplying every volume and every corrected value by k multiplies the
forecast by k; an extra row the planner ignores changes nothing; correcting a
cell to the value it already has changes nothing but the mark; the order of
the rows that are summed does not matter. Each relation runs on random tables
with random valid adjustments (the generator of tests/test_wizard_fuzz.py).
"""

import copy
import random

import pytest

from modules.forecast_adjustments import parse
from modules.forecast_table import ForecastLayoutError, Sheet, read_forecast_table
from tests.test_wizard_fuzz import AUDIT, random_table, random_valid_adjustments

pytestmark = pytest.mark.no_fixture


def reading(rows, items):
    adjustments = parse({'version': 1, 'sheet': 'Blad1', 'items': [dict(AUDIT, **i) for i in items]})
    try:
        table = read_forecast_table([Sheet('Blad1', copy.deepcopy(rows))], adjustments=adjustments)
    except ForecastLayoutError:
        # A refusal stays a refusal; its diagnosis may name another first problem.
        return ('refused',)
    out = {}
    for row in table.rows:
        out[row.code] = dict(row.values)
    return out


def case(seed):
    rnd = random.Random(seed)
    rows, titles, months, start = random_table(rnd)
    items, plan = random_valid_adjustments(rnd, rows, titles, months)
    return rnd, rows, titles, items, plan


def scaled(value, k):
    return value * k if isinstance(value, float) else value


@pytest.mark.parametrize('seed', range(200))
def test_multiplying_every_volume_and_correction_by_k_multiplies_the_forecast(seed):
    _rnd, rows, titles, items, _plan = case(200_000 + seed)
    k = 3.0
    rows_k = [row if i <= titles else [row[0]] + [scaled(v, k) for v in row[1:]] for i, row in enumerate(rows)]
    items_k = [dict(i, value=scaled(i['value'], k)) if i['kind'] == 'cell' else i for i in items]

    base, times_k = reading(rows, items), reading(rows_k, items_k)

    if isinstance(base, tuple):
        assert isinstance(times_k, tuple)
        return
    assert times_k == {code: {m: v * k for m, v in values.items()} for code, values in base.items()}


@pytest.mark.parametrize('seed', range(200))
def test_an_extra_row_the_planner_ignores_changes_nothing(seed):
    rnd, rows, titles, items, plan = case(300_000 + seed)
    at = rnd.randint(titles + 1, len(rows))               # 0-based index of the new row
    if at >= plan['last'] and any(i['kind'] == 'last_row' for i in items):
        return                                            # past the end of the table: nothing to show
    extra = ['X9 - Extra'] + [float(rnd.randint(0, 99)) for _ in rows[titles][1:]]
    rows_x = rows[:at] + [extra] + rows[at:]

    def shifted(item):
        item = dict(item)
        if 'row' in item and item['row'] - 1 >= at:
            item['row'] += 1
        return item
    items_x = [shifted(i) for i in items] + [{'kind': 'ignore_row', 'row': at + 1}]

    assert reading(rows_x, items_x) == reading(rows, items)


@pytest.mark.parametrize('seed', range(200))
def test_correcting_a_cell_to_the_value_it_has_changes_nothing(seed):
    rnd, rows, titles, items, plan = case(400_000 + seed)
    candidates = [(r, c) for r in plan['material_rows'] for c in range(1, len(rows[titles]))
                  if c not in plan['dropped'] and (r, c) not in plan['cells']]
    if not candidates:
        return
    r, c = rnd.choice(candidates)
    same = {'kind': 'cell', 'row': r + 1, 'col': c, 'value': rows[r][c], 'reason': 'zelfde waarde'}

    assert reading(rows, items + [same]) == reading(rows, items)


@pytest.mark.parametrize('seed', range(200))
def test_the_order_of_summed_rows_does_not_matter(seed):
    rnd, rows, titles, items, plan = case(500_000 + seed)
    combined = [i['code'] for i in items if i['kind'] == 'combine']
    if not combined:
        return
    code = combined[0]
    where = [r for r in plan['material_rows']
             if (plan['named'].get(r) or (rows[r][0] or '').split(' - ')[0]) == code]
    if len(where) < 2 or any(r in plan['named'] for r in where):
        return
    a, b = where[0], where[1]
    rows_s = copy.deepcopy(rows)
    rows_s[a], rows_s[b] = rows_s[b], rows_s[a]

    def swapped(item):
        item = dict(item)
        if item['kind'] not in ('ignore_row', 'read_row', 'cell'):
            return item                                   # a boundary, not a row of its own
        if item.get('row') == a + 1:
            item['row'] = b + 1
        elif item.get('row') == b + 1:
            item['row'] = a + 1
        return item

    assert reading(rows_s, [swapped(i) for i in items]) == reading(rows, items)


@pytest.mark.parametrize('seed', range(200))
def test_shuffling_rows_of_distinct_materials_changes_nothing_per_material(seed):
    rnd = random.Random(600_000 + seed)
    months = rnd.randint(1, 6)
    header = ['Product Number Name'] + [f'2026/M{m + 1:02d}' for m in range(months)]
    body = [[f'M{i} - Naam'] + [float(rnd.randint(0, 99)) for _ in range(months)] for i in range(rnd.randint(1, 8))]
    cells = [{'kind': 'cell', 'row': 2 + i, 'col': 1, 'value': float(i), 'reason': 'x'}
             for i in range(len(body)) if rnd.random() < 0.3]
    order = list(range(len(body)))
    rnd.shuffle(order)
    shuffled = [body[i] for i in order]
    moved = [dict(c, row=2 + order.index(c['row'] - 2)) for c in cells]

    assert reading([header] + shuffled, moved) == reading([header] + body, cells)
