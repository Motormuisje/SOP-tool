"""Seeded fuzz and a differential test for adjusting the forecast reading.

Three kinds of evidence, all from fixed seeds so a failure reproduces exactly:

* differential: hundreds of random tables with random *valid* adjustments are
  read by the reader and by a small independent oracle written here from the
  rules in docs/wizard-aanpassingen.md; the volumes must be identical;
* crash fuzz: random adjustments with arbitrary targets on random tables must
  either read or be refused with ForecastLayoutError, never fail otherwise;
* payload fuzz: mangled payloads must either parse or be refused with
  AdjustmentError, never fail otherwise, and the stored form must read back
  as the same instructions.
"""

import copy
import json
import math
import random

import pytest

from modules.forecast_adjustments import AdjustmentError, parse, parse_json
from modules.forecast_table import MAX_VOLUME, ForecastLayoutError, Sheet, read_forecast_table

pytestmark = pytest.mark.no_fixture

AUDIT = {'by': 'Fuzz', 'at': '2026-11-21T20:00:00'}


def month_label(index):
    return f'{2026 + index // 12}/M{index % 12 + 1:02d}'


def month_key(index):
    return f'{2026 + index // 12}-{index % 12 + 1:02d}'


def random_table(rnd):
    """A forecast sheet: title rows, a header, material rows, orphans, a total."""
    months = rnd.randint(1, 7)
    start = rnd.randint(0, 20)
    titles = rnd.randint(0, 2)
    rows = [['Forecast', None] for _ in range(titles)]
    header = ['Product Number Name'] + [month_label(start + m) for m in range(months)]
    rows.append(header)
    codes = [f'M{rnd.randint(1, 6)}' for _ in range(rnd.randint(1, 9))]
    for code in codes:
        kind = rnd.random()
        if kind < 0.12:
            label = None                                  # an orphan row
        elif kind < 0.17:
            label = 'Totaal'
        else:
            label = f'{code} - Naam {code}'
        line = [label]
        for _ in range(months):
            line.append(None if rnd.random() < 0.2 else float(rnd.randint(-5, 500)))
        rows.append(line)
    return rows, titles, months, start


def random_valid_adjustments(rnd, rows, titles, months):
    """Adjustments that fit the table by construction (the oracle's input)."""
    header = titles                                       # 0-based header row
    body = list(range(header + 1, len(rows)))
    items = []
    last = len(rows)
    if body and rnd.random() < 0.3:
        last = rnd.choice(body) + 1                       # Excel row of the last row read
        items.append({'kind': 'last_row', 'row': last})
    in_table = [r for r in body if r < last]
    ignored = set()
    for r in in_table:
        if rnd.random() < 0.15:
            ignored.add(r)
            items.append({'kind': 'ignore_row', 'row': r + 1})
    named = {}
    for r in in_table:
        label = rows[r][0]
        if r in ignored or label is not None:
            continue
        if any(v is not None for v in rows[r]) and rnd.random() < 0.6:
            named[r] = f'M{rnd.randint(1, 6)}'
            items.append({'kind': 'read_row', 'row': r + 1, 'code': named[r]})
    dropped = set()
    if months > 1 and rnd.random() < 0.25:
        col = rnd.randint(1, months)
        dropped.add(col)
        items.append({'kind': 'column_month', 'col': col, 'month': None})
    read_cols = [c for c in range(1, months + 1) if c not in dropped]
    cells = {}
    material_rows = [r for r in in_table if r not in ignored
                     and (r in named or (rows[r][0] not in (None, 'Totaal')))]
    for r in material_rows:
        for c in read_cols:
            if rnd.random() < 0.08:
                value = None if rnd.random() < 0.3 else float(rnd.randint(0, 900))
                cells[(r, c)] = value
                items.append({'kind': 'cell', 'row': r + 1, 'col': c, 'value': value, 'reason': 'fuzz'})
    codes = {}
    for r in material_rows:
        code = named.get(r) or rows[r][0].split(' - ')[0]
        codes.setdefault(code, []).append(r)
    combined = set()
    for code, where in codes.items():
        if len(where) > 1 and rnd.random() < 0.5:
            combined.add(code)
            items.append({'kind': 'combine', 'code': code})
    return items, dict(last=last, ignored=ignored, named=named, dropped=dropped, cells=cells,
                       combined=combined, material_rows=material_rows)


def oracle_findings(rows, months, start, plan):
    """What the rules say about rows: {code: rows read for it}, and the codes that stand on
    more than one row with different volumes (blocking: the file contradicts itself)."""
    per_code = {}
    for r in plan['material_rows']:
        code = plan['named'].get(r) or rows[r][0].split(' - ')[0]
        values = {}
        for c in range(1, months + 1):
            value = plan['cells'][(r, c)] if (r, c) in plan['cells'] else rows[r][c]
            if c not in plan['dropped'] and value is not None:
                values[month_key(start + c - 1)] = value
        per_code.setdefault(code, []).append(values)
    multiplicity = {code: 1 if code in plan['combined'] else len(found) for code, found in per_code.items()}
    blocked = {code for code, found in per_code.items()
               if code not in plan['combined'] and any(v != found[0] for v in found[1:])}
    return multiplicity, blocked


def oracle(rows, titles, months, start, plan):
    """What the rules say the forecast is: {code: {month: volume}}, or None when refused."""
    per_code = {}
    any_number = False
    for r in plan['material_rows']:
        code = plan['named'].get(r) or rows[r][0].split(' - ')[0]
        values = {}
        for c in range(1, months + 1):
            if c in plan['dropped']:
                continue
            value = plan['cells'][(r, c)] if (r, c) in plan['cells'] else rows[r][c]
            if value is not None:
                values[month_key(start + c - 1)] = value
                any_number = True
        per_code.setdefault(code, []).append(values)
    if not per_code or not any_number:
        return None
    result = {}
    for code, found in per_code.items():
        if code in plan['combined']:
            total = {}
            for values in found:
                for key, value in values.items():
                    total[key] = total.get(key, 0.0) + value
            result[code] = total
        else:
            result[code] = found[-1]                      # the last row counts (blocked if they differ)
    return result


def as_table(rows):
    return [Sheet('Blad1', copy.deepcopy(rows))]


@pytest.mark.parametrize('seed', range(400))
def test_the_reader_agrees_with_an_independent_oracle(seed):
    rnd = random.Random(seed)
    rows, titles, months, start = random_table(rnd)
    items, plan = random_valid_adjustments(rnd, rows, titles, months)
    adjustments = parse({'version': 1, 'sheet': 'Blad1', 'items': [dict(AUDIT, **i) for i in items]})
    expected = oracle(rows, titles, months, start, plan)

    try:
        table = read_forecast_table(as_table(rows), adjustments=adjustments)
    except ForecastLayoutError as exc:
        assert expected is None, f'seed {seed}: refused ({exc}) but the oracle reads {expected}'
        return
    assert expected is not None, f'seed {seed}: read although the oracle refuses'
    got = {}
    for row in table.rows:
        got[row.code] = dict(row.values)                  # the last row of a code counts
    assert got == expected, f'seed {seed}: items {items}'
    # Not only the volumes: how many rows each material was read from, and which
    # materials the file contradicts itself on (then no upload is approved).
    multiplicity, blocked = oracle_findings(rows, months, start, plan)
    read_rows = {}
    for row in table.rows:
        read_rows[row.code] = read_rows.get(row.code, 0) + 1
    assert read_rows == multiplicity, f'seed {seed}: items {items}'
    flagged = {b.problem.split()[1] for b in table.blocking if 'meer dan eens' in b.problem}
    assert flagged == blocked, f'seed {seed}: items {items}'


@pytest.mark.parametrize('seed', range(400))
def test_the_same_file_and_adjustments_read_the_same_twice(seed):
    rnd = random.Random(10_000 + seed)
    rows, titles, months, _start = random_table(rnd)
    items, _plan = random_valid_adjustments(rnd, rows, titles, months)
    adjustments = parse({'version': 1, 'sheet': 'Blad1', 'items': [dict(AUDIT, **i) for i in items]})

    def reading():
        try:
            table = read_forecast_table(as_table(rows), adjustments=adjustments)
        except ForecastLayoutError as exc:
            return ('refused', str(exc))
        return ([(r.code, r.values, r.excel_row) for r in table.rows], table.row_roles,
                table.cell_marks, table.warnings, [b.problem for b in table.blocking])

    assert reading() == reading()


KINDS = ['header_row', 'material_column', 'last_row', 'column_month', 'ignore_row', 'read_row',
         'combine', 'cell']


def random_any_adjustment(rnd):
    kind = rnd.choice(KINDS)
    item = dict(AUDIT, kind=kind)
    if kind in ('header_row', 'last_row', 'ignore_row', 'read_row', 'cell'):
        item['row'] = rnd.randint(1, 16)
    if kind in ('material_column', 'column_month', 'cell'):
        item['col'] = rnd.randint(0, 9)
    if kind == 'column_month':
        item['month'] = rnd.choice([None, '2026-01', '2026-05', '2030-12'])
    if kind in ('read_row', 'combine'):
        item['code'] = f'M{rnd.randint(1, 6)}'
    if kind == 'cell':
        item['value'] = rnd.choice([None, 0.0, -1.0, 1e9, 12.5])
        item['reason'] = 'fuzz'
    return item


@pytest.mark.parametrize('seed', range(1500))
def test_random_adjustments_read_or_are_refused_but_never_fail_otherwise(seed):
    rnd = random.Random(50_000 + seed)
    rows, _titles, _months, _start = random_table(rnd)
    items = [random_any_adjustment(rnd) for _ in range(rnd.randint(1, 6))]
    adjustments = parse({'version': 1, 'sheet': 'Blad1', 'items': items})

    try:
        table = read_forecast_table(as_table(rows), adjustments=adjustments)
    except ForecastLayoutError:
        return
    # What reads, reads consistently: every row a role, every volume a finite
    # number within the bound (or the reading says it is beyond it).
    beyond = any('groter dan 10^15' in b.problem for b in table.blocking)
    for row in table.rows:
        assert all(isinstance(v, float) and math.isfinite(v) for v in row.values.values())
        assert beyond or all(abs(v) <= MAX_VOLUME for v in row.values.values())
        assert table.row_roles.get(row.excel_row) == 'material'
    # A row the planner summed into another one is not read on its own.
    for excel_row, into in table.combined_rows.items():
        assert table.row_roles[excel_row] == 'combined' and table.row_roles[into] == 'material'


def mangle(rnd, value):
    """One random change somewhere in a JSON-like value."""
    choices = [None, True, 0, -1, 1.5, 10 ** 12, float('inf'), '', 'x' * 600, [], {}, [1], {'a': 1},
               '2026-13', 'éè', 'M 1']
    if isinstance(value, dict) and value and rnd.random() < 0.7:
        key = rnd.choice(list(value))
        if rnd.random() < 0.2:
            value.pop(key)
        else:
            value[key] = mangle(rnd, value[key]) if rnd.random() < 0.5 else rnd.choice(choices)
        return value
    if isinstance(value, list) and value and rnd.random() < 0.7:
        index = rnd.randrange(len(value))
        value[index] = mangle(rnd, value[index]) if rnd.random() < 0.5 else rnd.choice(choices)
        return value
    return rnd.choice(choices)


VALID = {'version': 1, 'sheet': 'Blad1', 'items': [
    dict(AUDIT, kind='cell', row=2, col=1, value=1.0, reason='x'),
    dict(AUDIT, kind='column_month', col=3, month='2026-04'),
    dict(AUDIT, kind='read_row', row=4, code='M1'),
    dict(AUDIT, kind='combine', code='M1'),
]}


@pytest.mark.parametrize('seed', range(1500))
def test_a_mangled_payload_parses_or_is_refused_but_never_fails_otherwise(seed):
    rnd = random.Random(90_000 + seed)
    raw = copy.deepcopy(VALID)
    for _ in range(rnd.randint(1, 4)):
        raw = mangle(rnd, raw)

    try:
        adjustments = parse(raw)
    except AdjustmentError:
        return
    stored = adjustments.to_payload()
    if stored is not None:
        again = parse(json.loads(json.dumps(stored)))
        assert again.to_payload() == stored


@pytest.mark.parametrize('seed', range(300))
def test_mangled_json_text_parses_or_is_refused(seed):
    rnd = random.Random(120_000 + seed)
    text = json.dumps(VALID)
    position = rnd.randrange(len(text))
    text = text[:position] + rnd.choice(['', '"', '{', ']', ',', '\\', 'null', '1e999']) + text[position + 1:]

    try:
        parse_json(text)
    except AdjustmentError:
        pass
