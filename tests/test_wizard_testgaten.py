"""Gaps an independent review of the tests found (2026-11-21).

Each test pins a scenario no other test asserted, with the numbers it must
give. The first group were faults in the reader, found by these tests and
repaired with them:

* cell corrections in the header of a second table erased that table's
  boundary: its volumes were read with the first table's months;
* a material column chosen left of an '@' anchor read codes that belong to no
  row of the table;
* months written in other scripts' digits passed as months the plan does not
  have;
* finite volumes could sum to an infinite one, and a 400-digit integer or
  thousands of nested brackets crashed the validation instead of refusing;
* a repaired cell on a sheet without a marked header was left out of the
  judgement of the header, so the repair never took.
"""

import json

import pytest

from modules.forecast_adjustments import AdjustmentError, parse, parse_json
from modules.forecast_table import MAX_VOLUME, ForecastLayoutError, Sheet, read_forecast_table
from tests.test_forecast_upload import (  # noqa: F401 - app is a fixture
    app, calculate, demand, forecast_workbook,
)
from tests.test_routes_master_data import store_env  # noqa: F401 - fixture
from tests.test_upload_check import post, preview

pytestmark = pytest.mark.no_fixture

AUDIT = {'by': 'J. Planner', 'at': '2026-11-21T23:00:00'}


def adjust(*items, sheet='Blad1'):
    return parse({'version': 1, 'sheet': sheet, 'items': [dict(AUDIT, **item) for item in items]})


def form(*items):
    return json.dumps({'version': 1, 'sheet': 'Blad1', 'items': [dict(AUDIT, **item) for item in items]})


def read(rows, adjustments=None):
    return read_forecast_table([Sheet('Blad1', [list(r) for r in rows])], adjustments=adjustments)


def values(table):
    return {row.code: dict(row.values) for row in table.rows}


def cell(row, col, value, reason='correctie'):
    return {'kind': 'cell', 'row': row, 'col': col, 'value': value, 'reason': reason}


# ---------------------------------------------------------------------------
# 1. Cells cannot erase the header of a second table
# ---------------------------------------------------------------------------

TWO_TABLES = [
    ['Product Number Name', '2025/M11', '2025/M12', '2026/M01'],
    ['M1 - Parent', 10.0, 20.0, 30.0],
    ['Product Number Name', '2026/M02', '2026/M03', '2026/M04'],
    ['M2 - Child', 40.0, 50.0, 60.0],
]


def test_the_two_tables_are_a_blocking_finding_without_adjustments():
    table = read(TWO_TABLES)

    assert 'opnieuw een rij met maandkoppen' in table.blocking[0].problem


def test_cell_only_adjustments_cannot_erase_a_second_header():
    with pytest.raises(ForecastLayoutError, match='cel B3 ligt in rij 3, een kopregel in het bestand'):
        read(TWO_TABLES, adjust(cell(3, 1, 0.0), cell(3, 2, 0.0), cell(3, 3, 0.0)))


def test_one_cell_in_a_header_of_fewer_months_is_refused_too():
    """A header with two months only counts as one by the title of its material column."""
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M03'],
            ['M1 - Parent', 10.0, 20.0, 30.0],
            ['Product Number Name', '2026/M04', '2026/M05', None],
            ['M2 - Child', 40.0, 50.0, None]]

    with pytest.raises(ForecastLayoutError, match='cel D3 ligt in rij 3, een kopregel'):
        read(rows, adjust(cell(3, 3, 7.0)))


def test_a_repeated_header_takes_no_cells_either():
    rows = TWO_TABLES[:2] + [TWO_TABLES[0], ['M2 - Child', 40.0, 50.0, 60.0]]
    assert values(read(rows))['M2'] == {'2025-11': 40.0, '2025-12': 50.0, '2026-01': 60.0}

    with pytest.raises(ForecastLayoutError, match='cel C3 ligt in rij 3, een kopregel'):
        read(rows, adjust(cell(3, 2, 1.0)))


def test_through_the_upload_the_cells_in_a_header_store_nothing(app):
    workbook = forecast_workbook(app.tmp / 'twee_tabellen.xlsx', TWO_TABLES)
    sent = form(cell(3, 1, 0.0), cell(3, 2, 0.0), cell(3, 3, 0.0))

    check = preview(app, files={'forecast': workbook}, forecast_adjustments=sent)
    response = post(app, files={'forecast': workbook}, forecast_adjustments=sent,
                    approved=check.get('digest') or 'x')

    assert check['accepted'] is False
    assert 'een kopregel in het bestand' in check['refusals'][0]
    assert response.status_code >= 400 and app.sessions == {}


# ---------------------------------------------------------------------------
# 2. The material column cannot lie left of an '@' anchor
# ---------------------------------------------------------------------------

ANCHORED = [
    [None, None, '@'],
    ['Material', None, 'Product Number Name', '2026/M01', '2026/M02', '2026/M03'],
    ['M9 - Different', None, 'M1 - Correct', 10.0, 20.0, 30.0],
]


def test_the_anchored_table_reads_its_own_material():
    assert values(read(ANCHORED)) == {'M1': {'2026-01': 10.0, '2026-02': 20.0, '2026-03': 30.0}}


@pytest.mark.parametrize('extra', [[], [{'kind': 'header_row', 'row': 2}]])
def test_forced_material_column_cannot_cross_the_anchor_boundary(extra):
    with pytest.raises(ForecastLayoutError, match="kolom A is als materiaalkolom gekozen, maar ligt "
                                                   "links van de tabel op blad 'Blad1' \\(kopregel in rij 2\\)"):
        read(ANCHORED, adjust({'kind': 'material_column', 'col': 0}, *extra))


def test_the_table_may_stop_at_the_last_row_of_the_sheet():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M03'],
            ['M1 - Parent', 1.0, 2.0, 3.0], ['M2 - Child', 4.0, 5.0, 6.0]]

    table = read(rows, adjust({'kind': 'last_row', 'row': 3}))

    assert set(values(table)) == {'M1', 'M2'}


def test_a_column_filled_in_the_first_row_under_the_header_only_can_be_named():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M03', None],
            ['M1 - Parent', 1.0, 2.0, 3.0, 4.0], ['M2 - Child', 1.0, 2.0, 3.0, None]]

    table = read(rows, adjust({'kind': 'column_month', 'col': 4, 'month': '2026-04'}))

    assert values(table)['M1']['2026-04'] == 4.0


def test_a_code_column_under_a_month_title_is_found_once_the_planner_drops_that_month():
    """'2026/M01' typed above the codes: every column reads as a month and none names
    the materials, until the planner says that column holds no month."""
    rows = [['2026/M01', '2026/M02', '2026/M03', '2026/M04'],
            ['M1 - Parent', 1.0, 2.0, 3.0], ['M2 - Child', 4.0, 5.0, 6.0]]
    with pytest.raises(ForecastLayoutError):
        read(rows)

    table = read(rows, adjust({'kind': 'column_month', 'col': 0, 'month': None}))

    assert values(table) == {'M1': {'2026-02': 1.0, '2026-03': 2.0, '2026-04': 3.0},
                             'M2': {'2026-02': 4.0, '2026-03': 5.0, '2026-04': 6.0}}


def test_a_table_whose_every_material_row_is_taken_out_says_it_has_none():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M03'],
            ['M1 - Parent', 1.0, 2.0, 3.0], ['M2 - Child', 4.0, 5.0, 6.0]]

    with pytest.raises(ForecastLayoutError) as refused:
        read(rows, adjust({'kind': 'ignore_row', 'row': 2}, {'kind': 'ignore_row', 'row': 3}))

    assert str(refused.value) == ("Forecast niet ingelezen. Op blad 'Blad1', kolom 'Product Number Name' "
                                  "staat geen enkele materiaalregel onder de kopregel (rij 1).")


MARKED = [['Product Number Name', '2026/M01', '2026/M02', '2026/M03'],
          ['M1 - Parent', 1.0, 2.0, 3.0], ['M2 - Child', 4.0, 5.0, 6.0]]


def test_a_header_row_just_below_the_sheet_is_refused_by_name():
    with pytest.raises(ForecastLayoutError, match="de kopregel \\(rij 4\\) ligt onder de laatste rij van "
                                                   "blad 'Blad1' \\(rij 3\\)"):
        read(MARKED, adjust({'kind': 'header_row', 'row': 4}))


def test_a_table_cannot_stop_on_its_marked_header_but_can_on_the_row_under_it():
    with pytest.raises(ForecastLayoutError, match='de tabel stopt na rij 1, boven of op de kopregel \\(rij 1\\)'):
        read(MARKED, adjust({'kind': 'last_row', 'row': 1}))

    assert set(values(read(MARKED, adjust({'kind': 'last_row', 'row': 2})))) == {'M1'}


def test_a_table_above_the_marked_header_is_named_with_both_rows():
    rows = [['Artikel', '2025/M01', '2025/M02', '2025/M03'], ['M9 - Oud', 7.0, 8.0, 9.0], []] + MARKED

    table = read(rows)

    assert [(b.problem, b.loaded_as) for b in table.blocking] == [(
        "Op blad 'Blad1' staat boven de kopregel in rij 4 nog een tabel met maandkolommen (kopregel in rij 1).",
        "Alleen de tabel vanaf rij 4 is gelezen; de regels erboven niet.")]


def test_only_a_volume_below_zero_is_marked_negative():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M03'], ['M1 - Parent', 0.0, 0.5, -0.5]]

    table = read(rows)

    assert table.cell_marks == {(2, 3): 'negative'}
    assert any('1 volumecel(len) zijn negatief' in w for w in table.warnings)


def test_the_material_column_of_the_anchored_table_can_still_be_confirmed():
    table = read(ANCHORED, adjust({'kind': 'material_column', 'col': 2}))

    assert values(table) == {'M1': {'2026-01': 10.0, '2026-02': 20.0, '2026-03': 30.0}}


# ---------------------------------------------------------------------------
# 11. Emptying the winning cell of a month that stands twice
# ---------------------------------------------------------------------------

DUPLICATE_MONTH = [['Product Number Name', '2026/M01', '2026/M01', '2026/M02'],
                   ['M1 - Parent', 10.0, 20.0, 5.0]]


@pytest.mark.parametrize('items, january', [
    ([], 20.0),                                            # the last column with a number
    ([cell(2, 2, None)], 10.0),                            # emptied: the earlier one shows
    ([cell(2, 2, None), cell(2, 1, 0.0)], 0.0),
    ([cell(2, 2, None), cell(2, 1, None)], None),          # both empty: no forecast
])
def test_emptying_duplicate_month_cells_obeys_the_numeric_fallback(items, january):
    table = read(DUPLICATE_MONTH, adjust(*items) if items else None)

    assert values(table)['M1'].get('2026-01') == january
    assert values(table)['M1']['2026-02'] == 5.0
    assert any('2026-01 staan meer dan eens als kolom' in w for w in table.warnings)


def test_the_check_shows_the_month_total_the_fallback_gives(app):
    workbook = forecast_workbook(app.tmp / 'dubbele_maand.xlsx', [
        ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M01', '2026/M02'],
        ['M1 - Parent', 90.0, 95.0, 100.0, 300.0, 110.0]])

    plain = preview(app, files={'forecast': workbook})
    emptied = preview(app, files={'forecast': workbook}, forecast_adjustments=form(cell(2, 4, None)))

    def january(check):
        return {m['period']: m['total_file'] for m in check['forecast']['months']}['2026-01']
    assert (january(plain), january(emptied)) == (300.0, 100.0)


# ---------------------------------------------------------------------------
# 13. Months in ASCII digits only
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('month', ['２０２６-０１', '٢٠٢٦-٠١', '२०२६-०१', '2026-０１'])
def test_column_month_requires_ascii_digits(month):
    with pytest.raises(AdjustmentError, match='is geen maand'):
        adjust({'kind': 'column_month', 'col': 1, 'month': month})


def test_column_month_requires_ascii_digits_through_the_route(app):
    response = post(app, preview='1', forecast_adjustments=form(
        {'kind': 'column_month', 'col': 3, 'month': '２０２６-０１'}))

    assert response.status_code == 400 and app.sessions == {}


def test_a_header_in_other_digits_is_no_month_header():
    rows = [['Product Number Name', '２０２６/M01', '２０２６/M02', '２０２６/M03'], ['M1 - P', 1.0, 2.0, 3.0]]

    with pytest.raises(ForecastLayoutError, match='geen kopregel met maanden'):
        read(rows)


def test_such_a_header_reads_once_the_planner_names_the_months():
    rows = [['Product Number Name', '２０２６/M01', '２０２６/M02', '２０２６/M03'], ['M1 - P', 1.0, 2.0, 3.0]]
    items = [{'kind': 'header_row', 'row': 1}] + [
        {'kind': 'column_month', 'col': c, 'month': f'2026-0{c}'} for c in (1, 2, 3)]

    assert values(read(rows, adjust(*items))) == {'M1': {'2026-01': 1.0, '2026-02': 2.0, '2026-03': 3.0}}


# ---------------------------------------------------------------------------
# 14. No volume beyond 10^15, also not as a sum
# ---------------------------------------------------------------------------

def table_of(*volumes):
    return [['Product Number Name', '2026/M01', '2026/M02', '2026/M03']] + [
        ['M1 - Parent', v, 1.0, 1.0] for v in volumes]


@pytest.mark.parametrize('volumes, blocked', [
    ((1e308, 1e308), True),        # each finite, the sum infinite
    ((6e14, 6e14), True),          # the sum just beyond the bound
    ((5e14, 5e14), False),         # the sum on the bound
    ((-6e14, -6e14), True),
])
def test_combining_volumes_cannot_give_a_volume_beyond_the_bound(volumes, blocked):
    table = read(table_of(*volumes), adjust({'kind': 'combine', 'code': 'M1'}))

    found = [b for b in table.blocking if 'groter dan 10^15' in b.problem]
    assert bool(found) is blocked
    if blocked:
        assert 'rij 2, 2026-01' in found[0].problem


@pytest.mark.parametrize('volume, blocked', [(MAX_VOLUME, False), (-MAX_VOLUME, False),
                                             (MAX_VOLUME * 1.0000001, True), (1e308, True)])
def test_a_volume_in_the_file_beyond_the_bound_blocks(volume, blocked):
    table = read(table_of(volume))

    assert any('groter dan 10^15' in b.problem for b in table.blocking) is blocked


def test_a_blocked_volume_is_refused_at_the_upload(app):
    workbook = forecast_workbook(app.tmp / 'te_groot.xlsx', [
        ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M02', '2026/M03'],
        ['M1 - Parent', 90.0, 95.0, 2e15, 110.0, 120.0]])

    check = preview(app, files={'forecast': workbook})

    assert check['accepted'] is False
    assert any('groter dan 10^15' in text for text in check['refusals'])


@pytest.mark.parametrize('value, accepted', [(MAX_VOLUME, True), (-MAX_VOLUME, True), (0.0, True),
                                             (MAX_VOLUME * 1.0000001, False), (1e308, False),
                                             (10 ** 400, False), (-(10 ** 400), False)])
def test_an_adjusted_value_is_bounded(value, accepted):
    item = cell(2, 1, value)
    if accepted:
        assert adjust(item).cells[(2, 1)] == float(value)
    else:
        with pytest.raises(AdjustmentError, match='tussen -10\\^15 en 10\\^15'):
            adjust(item)


# ---------------------------------------------------------------------------
# 15. Malformed input is a refusal, never a crash
# ---------------------------------------------------------------------------

def test_an_integer_of_400_digits_in_the_json_is_an_adjustment_error():
    text = ('{"version": 1, "items": [{"kind": "cell", "row": 2, "col": 1, "value": 1' + '0' * 400
            + ', "reason": "x", "by": "J", "at": "t"}]}')

    with pytest.raises(AdjustmentError, match='tussen -10\\^15 en 10\\^15'):
        parse_json(text)


@pytest.mark.parametrize('depth', [10_000, 200_000])
def test_excessive_json_depth_is_an_adjustment_error(depth):
    text = '{"version": 1, "items": [' + '[' * depth + ']' * depth + ']}'

    with pytest.raises(AdjustmentError):
        parse_json(text)


def test_excessive_json_depth_through_the_upload_stores_nothing(app):
    response = post(app, preview='1', forecast_adjustments='[' * 200_000 + ']' * 200_000)

    assert response.status_code == 400 and app.sessions == {}


def test_a_huge_row_number_is_an_adjustment_error_not_a_crash():
    with pytest.raises(AdjustmentError, match='buiten 1 t/m'):
        adjust({'kind': 'ignore_row', 'row': 10 ** 400})


# ---------------------------------------------------------------------------
# 16. A repaired cell can make a table without a marked header readable
# ---------------------------------------------------------------------------

UNMARKED = [['x', '2026/M01', '2026/M02', '2026/M03'],
            ['M1 - Parent', '#REF!', None, None]]


def test_the_unmarked_table_without_its_repair_has_no_volume():
    with pytest.raises(ForecastLayoutError, match='geen enkel volume'):
        read(UNMARKED)


@pytest.mark.parametrize('extra', [[], [{'kind': 'material_column', 'col': 0}],
                                   [{'kind': 'header_row', 'row': 1}]])
def test_a_cell_repair_can_make_an_unmarked_table_readable(extra):
    table = read(UNMARKED, adjust(cell(2, 1, 10.0), *extra))

    assert values(table) == {'M1': {'2026-01': 10.0}}
    assert table.cell_marks[(2, 1)] == 'adjusted'          # Excel row 2, column B


def test_named_rows_count_for_the_header_they_stand_under():
    """No material column with codes: the rows the planner named make the table."""
    rows = [['Materiaal', '2026/M01', '2026/M02', '2026/M03'], [None, 1.0, 2.0, 3.0]]

    table = read(rows, adjust({'kind': 'read_row', 'row': 2, 'code': 'M1'}))

    assert values(table) == {'M1': {'2026-01': 1.0, '2026-02': 2.0, '2026-03': 3.0}}


def test_a_repair_under_a_repeated_header_is_judged_with_that_part_of_the_table():
    rows = [['x', '2026/M01', '2026/M02', '2026/M03'],
            ['M1 - Parent', 1.0, 2.0, 3.0],
            ['x', '2026/M01', '2026/M02', '2026/M03'],
            ['M2 - Child', '#REF!', None, None]]

    table = read(rows, adjust(cell(4, 1, 10.0)))

    assert values(table) == {'M1': {'2026-01': 1.0, '2026-02': 2.0, '2026-03': 3.0},
                             'M2': {'2026-01': 10.0}}


# ---------------------------------------------------------------------------
# Summed rows say where their volumes went
# ---------------------------------------------------------------------------

def test_a_summed_row_says_which_row_it_was_added_to():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M03'],
            ['M1 - Parent', 10.0, 20.0, 30.0],
            ['M2 - Child', 5.0, 5.0, 5.0],
            ['M1 - Parent', 1.0, 2.0, 3.0],
            ['M1 - Parent', 0.5, None, None]]

    table = read(rows, adjust({'kind': 'combine', 'code': 'M1'}))

    assert values(table)['M1'] == {'2026-01': 11.5, '2026-02': 22.0, '2026-03': 33.0}
    assert table.row_roles == {1: 'header', 2: 'material', 3: 'material', 4: 'combined', 5: 'combined'}
    assert table.combined_rows == {4: 2, 5: 2}


def test_without_summing_no_row_is_combined():
    table = read(DUPLICATE_MONTH)

    assert 'combined' not in table.row_roles.values() and table.combined_rows == {}


def test_the_check_shows_a_summed_row_with_its_material_and_the_row_it_went_to(app):
    workbook = forecast_workbook(app.tmp / 'per_klant.xlsx', [
        ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M02', '2026/M03'],
        ['M1 - Parent', 90.0, 95.0, 100.0, 110.0, 120.0],
        ['M1 - Parent', 1.0, 1.0, 1.0, 1.0, 1.0]])

    check = preview(app, files={'forecast': workbook},
                    forecast_adjustments=form({'kind': 'combine', 'code': 'M1'}))

    rows = {entry['row']: entry for entry in check['view']['reading']['rows']}
    assert rows[3] == {'row': 3, 'role': 'combined', 'code': 'M1', 'name': 'Parent', 'by': 2}
    assert rows[2]['role'] == 'planned'
    assert {m['period']: m['total_file'] for m in check['forecast']['months']}['2026-01'] == 101.0


def test_the_probe_of_a_candidate_takes_only_its_own_rows():
    adjustments = adjust({'kind': 'material_column', 'col': 0}, {'kind': 'column_month', 'col': 2, 'month': None},
                         cell(3, 1, 1.0), cell(9, 1, 1.0), {'kind': 'ignore_row', 'row': 4},
                         {'kind': 'read_row', 'row': 12, 'code': 'M1'}, {'kind': 'combine', 'code': 'M1'},
                         {'kind': 'header_row', 'row': 1}, {'kind': 'last_row', 'row': 20})

    probe = adjustments.for_rows(3, 9)

    assert [(i.kind, i.row, i.col) for i in probe.items] == [
        ('material_column', None, 0), ('column_month', None, 2), ('cell', 3, 1), ('cell', 9, 1),
        ('ignore_row', 4, None)]
