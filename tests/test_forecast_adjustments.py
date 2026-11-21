"""What the planner adjusts in the reading of a forecast file (docs/wizard-aanpassingen.md).

The file stays as it was sent; an adjustment is an instruction on top of it,
made in the upload check, stored with the session and applied at every reading:
the check, the commit, every rebuild and after a restart. Pinned here: the
validation of the instructions, what each one does to the reading (one test per
failure mode it answers), the refusal of an instruction that does not fit the
file, and the way from the check into a rebuilt session.
"""

import hashlib
import json

import pytest

from modules.forecast_adjustments import (
    ADJUSTMENTS_KEY, MAX_ITEMS, AdjustmentError, Adjustments, parse, parse_json,
)
from modules.forecast_table import (
    ForecastLayoutError, Sheet, read_forecast_table, read_forecast_workbook,
)
from tests.test_forecast_upload import (  # noqa: F401 - app is a fixture
    app, calculate, demand, forecast_workbook,
)
from tests.test_routes_master_data import store_env  # noqa: F401 - fixture
from tests.test_upload_check import MONTHS, TABLE, post, preview

pytestmark = pytest.mark.no_fixture


# Every answer says who gave it and when (the page always sends both).
AUDIT = {'by': 'J. Planner', 'at': '2026-11-21T18:00:00'}


def audited(item):
    return dict(AUDIT, **item)


def adjust(*items, sheet='Blad1', sha=None) -> Adjustments:
    payload = {'version': 1, 'sheet': sheet, 'items': [audited(item) for item in items]}
    if sha:
        payload['file_sha256'] = sha
    return parse(payload)


def read(rows, adjustments=None, name='Blad1', **sheet_kwargs):
    return read_forecast_table([Sheet(name, [list(r) for r in rows], **sheet_kwargs)],
                               adjustments=adjustments)


def values(table):
    return {row.code: dict(row.values) for row in table.rows}


# ---------------------------------------------------------------------------
# Validation of the instructions
# ---------------------------------------------------------------------------

def test_a_later_answer_to_the_same_question_replaces_the_earlier_one():
    result = adjust(
        {'kind': 'header_row', 'row': 2},
        {'kind': 'cell', 'row': 5, 'col': 2, 'value': 1.0, 'reason': 'eerst'},
        {'kind': 'ignore_row', 'row': 7},
        {'kind': 'header_row', 'row': 3},
        {'kind': 'cell', 'row': 5, 'col': 2, 'value': 2.0, 'reason': 'daarna'},
        {'kind': 'read_row', 'row': 7, 'code': 'M9'},      # a row is ignored OR read: the later wins
    )

    assert result.header_row == 3
    assert result.cells == {(5, 2): 2.0}
    assert result.ignored_rows == set() and result.read_rows == {7: 'M9'}
    assert len(result.items) == 3


@pytest.mark.parametrize('item, message', [
    ({'kind': 'teleport'}, 'onbekende soort'),
    ({'kind': 'ignore_row', 'row': 3, 'col': 1}, 'onbekende velden'),
    ({'kind': 'ignore_row', 'row': 0}, 'buiten'),
    ({'kind': 'ignore_row', 'row': 2.5}, 'geheel getal'),
    ({'kind': 'ignore_row', 'row': True}, 'geheel getal'),
    ({'kind': 'material_column', 'col': -1}, 'buiten'),
    ({'kind': 'column_month', 'col': 3, 'month': '2026-13'}, 'geen maand'),
    ({'kind': 'column_month', 'col': 3, 'month': 'okt-26'}, 'geen maand'),
    ({'kind': 'read_row', 'row': 4, 'code': ' '}, 'ontbreekt'),
    ({'kind': 'read_row', 'row': 4, 'code': 'M 1'}, 'spatie'),
    ({'kind': 'cell', 'row': 4, 'col': 2, 'value': 5.0}, 'reden ontbreekt'),
    ({'kind': 'cell', 'row': 4, 'col': 2, 'value': float('nan'), 'reason': 'x'}, 'getal'),
    ({'kind': 'cell', 'row': 4, 'col': 2, 'value': '12', 'reason': 'x'}, 'getal'),
    ({'kind': 'cell', 'row': 4, 'col': 2, 'value': 1.0, 'reason': 'x' * 501}, 'langer'),
])
def test_a_malformed_instruction_is_refused_and_named(item, message):
    with pytest.raises(AdjustmentError, match=message):
        adjust(item)


def test_a_malformed_payload_is_refused():
    with pytest.raises(AdjustmentError, match='versie'):
        parse({'version': 2, 'items': []})
    with pytest.raises(AdjustmentError, match='vingerafdruk'):
        parse({'version': 1, 'file_sha256': 'abc', 'items': []})
    with pytest.raises(AdjustmentError, match='Onbekende velden'):
        parse({'version': 1, 'items': [], 'extra': 1})
    with pytest.raises(AdjustmentError, match=f'Meer dan {MAX_ITEMS}'):
        parse({'version': 1, 'items': [{'kind': 'ignore_row', 'row': 2}] * (MAX_ITEMS + 1)})
    with pytest.raises(AdjustmentError, match='geen geldige JSON'):
        parse_json('{niet')
    assert not parse_json('') and not parse(None)


def test_the_stored_form_reads_back_as_the_same_instructions():
    original = adjust({'kind': 'column_month', 'col': 4, 'month': None},
                      {'kind': 'cell', 'row': 5, 'col': 2, 'value': None, 'reason': '#REF!'},
                      {'kind': 'combine', 'code': 'M1'})

    again = parse(json.loads(json.dumps(original.to_payload())))

    assert again.to_payload() == original.to_payload()
    assert again.column_months == {4: None} and again.cells == {(5, 2): None}


# ---------------------------------------------------------------------------
# The reading, one failure mode at a time (FA-numbers of the design note)
# ---------------------------------------------------------------------------

# A sheet whose month headers the reader does not know: 'okt-26' etc.
NO_MONTHS = [
    ['Forecast oktober'],
    ['Artikel', 'okt-26', 'nov-26', 'dec-26'],
    ['M1 - Parent', 10.0, 11.0, 12.0],
    ['M2 - Child', 1.0, 2.0, 3.0],
]


def test_FA01_a_sheet_without_month_headers_reads_once_the_planner_names_them():
    with pytest.raises(ForecastLayoutError):
        read(NO_MONTHS)

    table = read(NO_MONTHS, adjust({'kind': 'header_row', 'row': 2},
                                   {'kind': 'column_month', 'col': 1, 'month': '2026-10'},
                                   {'kind': 'column_month', 'col': 2, 'month': '2026-11'},
                                   {'kind': 'column_month', 'col': 3, 'month': '2026-12'}))

    assert table.header_row == 2 and table.material_column == 0
    assert values(table) == {'M1': {'2026-10': 10.0, '2026-11': 11.0, '2026-12': 12.0},
                             'M2': {'2026-10': 1.0, '2026-11': 2.0, '2026-12': 3.0}}


TWO_TABLES = [
    ['Product Number Name'] + MONTHS,
    ['M1 - Parent', 90.0, 95.0, 100.0, 110.0, 120.0],
    [],
    ['Product Number Name'] + MONTHS[1:] + ['2026/M04'],
    ['M1 - Parent', 1.0, 2.0, 3.0, 4.0, 5.0],
]


def test_FA04_of_two_tables_the_planner_says_which_one_is_the_forecast():
    # 'Product Number Name' marks the first header: the second table is read
    # with the months of the first, which blocks a new upload.
    assert read(TWO_TABLES).blocking

    first = read(TWO_TABLES, adjust({'kind': 'header_row', 'row': 1},
                                    {'kind': 'last_row', 'row': 3}))
    second = read(TWO_TABLES, adjust({'kind': 'header_row', 'row': 4}))

    assert values(first) == {'M1': dict(zip(['2025-11', '2025-12', '2026-01', '2026-02', '2026-03'],
                                            [90.0, 95.0, 100.0, 110.0, 120.0]))}
    assert values(second)['M1']['2026-04'] == 5.0 and '2025-11' not in values(second)['M1']
    assert first.blocking == [] and second.blocking == []


def test_FA05_a_second_header_under_the_table_is_cut_off_where_the_planner_says():
    rows = TABLE + [['Product Number Name', '2027/M01', '2027/M02', '2027/M03'],
                    ['M2 - Child', 7.0, 8.0, 9.0]]
    assert read(rows).blocking                       # read, but no basis for a new upload

    table = read(rows, adjust({'kind': 'last_row', 'row': 2}))

    assert table.blocking == [] and set(values(table)) == {'M1'}


def test_FA07_the_planner_names_the_material_column_when_two_qualify():
    rows = [['Material', 'Product'] + MONTHS,
            ['M1 - Parent', 'M2 - Child', 1.0, 2.0, 3.0, 4.0, 5.0]]
    with pytest.raises(ForecastLayoutError, match='meer dan één kolom'):
        read(rows)

    table = read(rows, adjust({'kind': 'material_column', 'col': 1}))

    assert set(values(table)) == {'M2'} and table.material_header == 'Product'


def test_FA09_a_month_column_in_another_notation_is_read_once_named():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M03', 'apr-26'],
            ['M1 - Parent', 1.0, 2.0, 3.0, 4.0]]
    plain = read(rows)
    assert any('niet als maand herkend' in w for w in plain.warnings)

    table = read(rows, adjust({'kind': 'column_month', 'col': 4, 'month': '2026-04'}))

    assert values(table)['M1']['2026-04'] == 4.0
    assert not any('niet als maand herkend' in w for w in table.warnings)


def test_FA10_of_a_month_that_stands_twice_the_planner_drops_one_column():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M02'],
            ['M1 - Parent', 1.0, 2.0, 99.0]]
    assert values(read(rows))['M1']['2026-02'] == 99.0       # the later column wins, with a warning

    table = read(rows, adjust({'kind': 'column_month', 'col': 3, 'month': None}))

    assert values(table)['M1']['2026-02'] == 2.0
    assert not any('meer dan eens als kolom' in w for w in table.warnings)


def test_FA11_a_month_with_a_typo_in_the_year_is_corrected():
    rows = [['Product Number Name', '2026/M01', '2025/M02', '2026/M03'],
            ['M1 - Parent', 1.0, 2.0, 3.0]]

    table = read(rows, adjust({'kind': 'column_month', 'col': 2, 'month': '2026-02'}))

    assert table.periods == ['2026-01', '2026-02', '2026-03']


def test_FA12_FA13_a_total_or_a_row_without_material_is_read_as_the_material_named():
    rows = TABLE + [['Totaal', 1.0, 1.0, 1.0, 1.0, 1.0],
                    [None, 5.0, 5.0, 5.0, 5.0, 5.0],
                    ['M3 - Third', 0.0, 0.0, 0.0, 0.0, 0.0]]
    plain = read(rows)
    assert set(values(plain)) == {'M1', 'M3'}

    table = read(rows, adjust({'kind': 'read_row', 'row': 3, 'code': 'M7'},
                              {'kind': 'read_row', 'row': 4, 'code': 'M8'}))

    assert values(table)['M7']['2026-01'] == 1.0 and values(table)['M8']['2026-01'] == 5.0
    assert table.row_roles[3] == table.row_roles[4] == 'material'
    assert not any('geen materiaalnummer' in w for w in table.warnings)


DUPLICATE = TABLE + [['M1 - Parent', 1.0, 2.0, 3.0, 4.0, 5.0]]


def test_FA14_a_material_on_two_rows_is_summed_when_the_planner_says_so():
    assert read(DUPLICATE).blocking                  # two answers: refused for a new upload

    table = read(DUPLICATE, adjust({'kind': 'combine', 'code': 'M1'}))

    assert table.blocking == []
    assert values(table) == {'M1': {'2025-11': 91.0, '2025-12': 97.0, '2026-01': 103.0,
                                    '2026-02': 114.0, '2026-03': 125.0}}


def test_FA14_or_one_of_the_rows_is_taken_and_the_other_does_not_count():
    table = read(DUPLICATE, adjust({'kind': 'ignore_row', 'row': 3}))

    assert table.blocking == [] and values(table)['M1']['2026-01'] == 100.0
    assert table.row_roles[3] == 'ignored'


def test_FA16_the_rows_of_another_plant_do_not_count_once_ignored():
    rows = [['Plant Name', 'Product Number Name'] + MONTHS,
            ['Maastricht', 'M1 - Parent', 1.0, 1.0, 1.0, 1.0, 1.0],
            ['Winterswijk', 'M2 - Child', 9.0, 9.0, 9.0, 9.0, 9.0]]
    assert any('meer dan één plant' in w for w in read(rows).warnings)

    table = read(rows, adjust({'kind': 'ignore_row', 'row': 3}))

    assert set(values(table)) == {'M1'}
    assert not any('meer dan één plant' in w for w in table.warnings)


def test_FA19_FA20_a_cell_without_a_number_takes_the_value_the_planner_gives():
    rows = [['Product Number Name'] + MONTHS,
            ['M1 - Parent', 90.0, '1.234,5', 100.0, '#REF!', 120.0]]
    plain = read(rows)
    assert plain.unreadable_cells == 2 and '2025-12' not in values(plain)['M1']

    table = read(rows, adjust({'kind': 'cell', 'row': 2, 'col': 2, 'value': 1234.5,
                               'reason': 'tekst 1.234,5'},
                              {'kind': 'cell', 'row': 2, 'col': 4, 'value': None,
                               'reason': '#REF! in het bestand: geen forecast'}))

    assert values(table)['M1'] == {'2025-11': 90.0, '2025-12': 1234.5, '2026-01': 100.0,
                                   '2026-03': 120.0}
    assert table.unreadable_cells == 0
    assert table.cell_marks[(2, 2)] == table.cell_marks[(2, 4)] == 'adjusted'
    assert not any('geen getal' in w for w in table.warnings)


def test_FA23_a_wrong_number_is_overwritten_and_the_file_stays_as_it_was():
    grid = [list(r) for r in TABLE]

    table = read_forecast_table([Sheet('Blad1', grid)], adjustments=adjust(
        {'kind': 'cell', 'row': 2, 'col': 3, 'value': 10.0, 'reason': 'factor 10 te hoog'}))

    assert values(table)['M1']['2026-01'] == 10.0
    assert grid == [list(r) for r in TABLE]          # the sheet itself is not touched


def test_the_same_file_with_the_same_adjustments_reads_the_same_every_time():
    adjustments = adjust({'kind': 'combine', 'code': 'M1'},
                         {'kind': 'cell', 'row': 3, 'col': 1, 'value': 5.0, 'reason': 'x'})

    first, second = read(DUPLICATE, adjustments), read(DUPLICATE, adjustments)

    assert values(first) == values(second)
    assert first.row_roles == second.row_roles and first.cell_marks == second.cell_marks


# ---------------------------------------------------------------------------
# Instructions that do not fit the file are refused, never skipped (FP-01, FP-03)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('items, message', [
    ([{'kind': 'ignore_row', 'row': 9}], 'rij 9 .* ligt niet in de tabel'),
    ([{'kind': 'ignore_row', 'row': 1}], 'rij 1 .* ligt niet in de tabel'),
    ([{'kind': 'cell', 'row': 2, 'col': 0, 'value': 1.0, 'reason': 'x'}], 'niet in een maandkolom'),
    ([{'kind': 'cell', 'row': 2, 'col': 9, 'value': 1.0, 'reason': 'x'}], 'niet in een maandkolom'),
    ([{'kind': 'ignore_row', 'row': 2},
      {'kind': 'cell', 'row': 2, 'col': 1, 'value': 1.0, 'reason': 'x'}], 'die niet meetelt'),
    ([{'kind': 'column_month', 'col': 0, 'month': '2026-04'}], 'is de materiaalkolom'),
    ([{'kind': 'material_column', 'col': 1}], 'ook een maandkolom'),
    ([{'kind': 'header_row', 'row': 40}], 'onder de laatste rij'),
    ([{'kind': 'header_row', 'row': 2}, {'kind': 'last_row', 'row': 2}], 'boven of op de kopregel'),
])
def test_an_instruction_that_does_not_fit_refuses_the_file(items, message):
    with pytest.raises(ForecastLayoutError, match=message):
        read(TABLE, adjust(*items))


def test_a_cell_in_a_row_that_is_no_material_row_is_refused():
    rows = TABLE + [['Totaal', 1.0, 1.0, 1.0, 1.0, 1.0]]

    with pytest.raises(ForecastLayoutError, match='geen materiaalregel'):
        read(rows, adjust({'kind': 'cell', 'row': 3, 'col': 1, 'value': 2.0, 'reason': 'x'}))


def test_adjustments_made_on_one_sheet_are_not_read_on_another():
    with pytest.raises(ForecastLayoutError, match="gemaakt op blad 'Blad1'"):
        read_forecast_table([Sheet('Blad1', TABLE), Sheet('Sheet2', TABLE)], sheet='Sheet2',
                            adjustments=adjust({'kind': 'combine', 'code': 'M1'}))
    with pytest.raises(ForecastLayoutError, match='niet op welk blad'):
        read(TABLE, adjust({'kind': 'combine', 'code': 'M1'}, sheet=None))


def test_adjustments_bound_to_another_file_refuse_it(tmp_path):
    path = forecast_workbook(tmp_path / 'forecast.xlsx', TABLE)
    other = hashlib.sha256(b'een ander bestand').hexdigest()

    with pytest.raises(ForecastLayoutError, match='horen bij een ander forecastbestand'):
        read_forecast_workbook(path, adjustments=adjust({'kind': 'combine', 'code': 'M1'},
                                                        sha=other))
    with open(path, 'rb') as handle:
        own = hashlib.sha256(handle.read()).hexdigest()
    table = read_forecast_workbook(path, adjustments=adjust(
        {'kind': 'cell', 'row': 2, 'col': 1, 'value': 1.0, 'reason': 'x'}, sha=own))
    assert values(table)['M1']['2025-11'] == 1.0


# ---------------------------------------------------------------------------
# From the check into the session, and back after a restart (FP-04, FP-06, FP-07)
# ---------------------------------------------------------------------------

CORRECTION = {'kind': 'cell', 'row': 2, 'col': 3, 'value': 1000.0, 'reason': 'januari volgens sales',
              'by': 'J. Planner', 'at': '2026-11-21T18:00:00'}


def payload(*items, sha=None):
    body = {'version': 1, 'sheet': 'Blad1', 'items': [audited(item) for item in items]}
    if sha:
        body['file_sha256'] = sha
    return json.dumps(body)


def test_the_check_shows_the_adjustments_and_reads_with_them(app):
    plain = preview(app)

    check = preview(app, forecast_adjustments=payload(CORRECTION))

    assert check['accepted'] is True
    adjustments = check['forecast_adjustments']
    with open(app.extracts['forecast'], 'rb') as handle:
        assert adjustments['file_sha256'] == hashlib.sha256(handle.read()).hexdigest()
    assert adjustments['sheet'] == 'Blad1'
    assert adjustments['items'] == [dict(CORRECTION, text='cel D2: 1.000')]
    month = {m['period']: m['total_file'] for m in check['forecast']['months']}
    assert month['2026-01'] == 1000.0
    assert check['digest'] != plain['digest']
    assert check['view']['reading']['marks'] == [[2, 3, 'adjusted']]


@pytest.mark.parametrize('change', [{'reason': 'andere reden'}, {'by': 'B. Planner'},
                                    {'at': '2026-11-22T09:00:00'}])
def test_another_reason_or_name_is_another_check(app, change):
    """Who adjusted, when and why are part of what is approved; the volumes are not changed by them."""
    first = preview(app, forecast_adjustments=payload(CORRECTION))
    second = preview(app, forecast_adjustments=payload(dict(CORRECTION, **change)))

    def months(check):
        return {m['period']: m['total_file'] for m in check['forecast']['months']}
    assert first['digest'] != second['digest']
    assert months(first) == months(second)


def test_a_commit_stores_the_adjustments_and_every_later_reading_applies_them(app, tmp_path):
    from ui.engine_rebuild import build_clean_engine_for_session
    from ui.session_store import load_sessions_from_disk, save_sessions_to_disk

    sent = payload(CORRECTION)
    digest = preview(app, forecast_adjustments=sent)['digest']
    body = post(app, forecast_adjustments=sent, approved=digest).get_json()
    assert body['success'] is True, body
    session = app.sessions[body['session_id']]
    stored = session['extract_files'][ADJUSTMENTS_KEY]
    with open(session['extract_files']['forecast'], 'rb') as handle:
        assert stored['file_sha256'] == hashlib.sha256(handle.read()).hexdigest()
    assert stored['items'] == [CORRECTION]

    calculated = demand(calculate(app))
    assert calculated['M1']['2026-01'] == 1000.0

    store = tmp_path / 'sessions_store.json'
    save_sessions_to_disk(app.sessions, body['session_id'], store, lambda sess, engine: {})
    restored, active = load_sessions_from_disk(store)
    assert restored[active]['extract_files'] == session['extract_files']
    assert demand(build_clean_engine_for_session(restored[active], {})) == calculated


def test_a_commit_with_other_adjustments_than_approved_stores_nothing(app):
    digest = preview(app, forecast_adjustments=payload(CORRECTION))['digest']

    response = post(app, forecast_adjustments=payload(dict(CORRECTION, value=2000.0)),
                    approved=digest)

    assert response.status_code == 409 and app.sessions == {}


def test_adjustments_of_another_forecast_file_are_refused_in_the_check(app):
    stale = payload(CORRECTION, sha=hashlib.sha256(b'het bestand van gisteren').hexdigest())

    check = preview(app, forecast_adjustments=stale)

    assert check['accepted'] is False
    assert 'horen bij een ander forecastbestand' in check['refusals'][0]
    assert check['forecast_adjustments']['items'] == [dict(CORRECTION, text='cel D2: 1.000')]


def test_an_adjustment_that_does_not_fit_is_a_refusal_with_the_sheets_to_look_at(app):
    check = preview(app, forecast_adjustments=payload(
        {'kind': 'ignore_row', 'row': 50}))

    assert check['accepted'] is False
    assert 'Aanpassing past niet op dit bestand: rij 50' in check['refusals'][0]
    assert [grid['name'] for grid in check['view']['grids']] == ['Blad1']


def test_malformed_adjustments_are_refused_before_anything_is_read(app):
    response = post(app, preview='1', forecast_adjustments='{"version": 1, "items": [{"kind": "x"}]}')

    assert response.status_code == 400
    assert response.get_json()['error_kind'] == 'adjustments'
    assert 'onbekende soort' in response.get_json()['error']
    assert app.sessions == {}


def test_an_upload_without_adjustments_stores_none(app):
    body = post(app).get_json()

    assert ADJUSTMENTS_KEY not in app.sessions[body['session_id']]['extract_files']
    assert preview(app)['forecast_adjustments'] is None


# ---------------------------------------------------------------------------
# Findings of the design review of 2026-11-21
# ---------------------------------------------------------------------------

SECOND_TABLE = [
    ['Product Number Name', '2025/M11', '2025/M12', '2026/M01'],
    ['M1 - Parent', 10.0, 20.0, 30.0],
    ['Product Number Name', '2026/M02', '2026/M03', '2026/M04'],
    [None, 40.0, 50.0, 60.0],
]


def test_P1_a_row_named_under_the_header_of_another_table_still_blocks():
    """Read with the months of the first header, 40/50/60 would land in
    November-January. Naming the row's material must not hide that."""
    table = read(SECOND_TABLE, adjust({'kind': 'read_row', 'row': 4, 'code': 'M2'}))

    assert any('opnieuw een rij met maandkoppen' in b.problem for b in table.blocking)


def test_P1_ignoring_the_header_of_the_second_table_does_not_merge_it_into_the_first():
    table = read(SECOND_TABLE, adjust({'kind': 'ignore_row', 'row': 3},
                                      {'kind': 'read_row', 'row': 4, 'code': 'M2'}))

    assert any('opnieuw een rij met maandkoppen' in b.problem for b in table.blocking)


def test_P2_confirming_the_header_an_anchor_marks_keeps_its_left_boundary():
    rows = [[None, None, '@'],
            ['2026/M01', None, 'Product Number Name', '2026/M02', '2026/M03'],
            [900.0, None, 'M1 - Parent', 1.0, 2.0]]
    assert read(rows).periods == ['2026-02', '2026-03']

    table = read(rows, adjust({'kind': 'header_row', 'row': 2}))

    assert table.periods == ['2026-02', '2026-03'] and '2026-01' not in values(table)['M1']


def test_P3_a_cell_in_a_column_that_a_later_column_of_the_same_month_overrides_is_refused():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M02'],
            ['M1 - Parent', 1.0, 10.0, 20.0]]

    with pytest.raises(ForecastLayoutError, match='telt niet mee: 2026-02 staat in kolom D'):
        read(rows, adjust({'kind': 'cell', 'row': 2, 'col': 2, 'value': 99.0, 'reason': 'x'}))
    assert values(read(rows, adjust(
        {'kind': 'cell', 'row': 2, 'col': 3, 'value': 99.0, 'reason': 'x'})))['M1']['2026-02'] == 99.0


@pytest.mark.parametrize('items, message', [
    ([{'kind': 'last_row', 'row': 999}], 'heeft 2 rijen'),
    ([{'kind': 'combine', 'code': 'M1'}], 'staat alleen in rij 2'),
    ([{'kind': 'combine', 'code': 'M9'}], 'staat niet in de tabel'),
    ([{'kind': 'column_month', 'col': 40, 'month': '2026-04'}], 'kolom AO is als maand 2026-04 gekozen, maar is leeg'),
    ([{'kind': 'material_column', 'col': 30}], 'als materiaalkolom gekozen, maar is leeg'),
])
def test_P4_an_instruction_that_changes_nothing_is_refused(items, message):
    with pytest.raises(ForecastLayoutError, match=message):
        read(TABLE, adjust(*items))


def test_a_material_named_for_an_empty_row_is_refused_not_dropped():
    rows = TABLE + [[], ['M3 - Third', 1.0, 1.0, 1.0, 1.0, 1.0]]

    with pytest.raises(ForecastLayoutError, match='rij 3 is als materiaal M7 aangewezen, maar is leeg in het bestand'):
        read(rows, adjust({'kind': 'read_row', 'row': 3, 'code': 'M7'}))


@pytest.mark.parametrize('item, message', [
    ({'kind': 'column_month', 'col': 3}, 'de maand ontbreekt'),
    ({'kind': 'cell', 'row': 2, 'col': 1, 'reason': 'x'}, 'de waarde ontbreekt'),
])
def test_an_omitted_answer_is_not_read_as_empty(item, message):
    with pytest.raises(AdjustmentError, match=message):
        adjust(item)


def test_items_that_are_no_list_are_refused_also_when_empty_looking():
    for items in (0, '', False):
        with pytest.raises(AdjustmentError, match='geen lijst'):
            parse({'version': 1, 'items': items})


def test_the_reading_rules_are_part_of_the_digest(app, monkeypatch):
    import ui.upload_check as upload_check_module

    before = preview(app)['digest']
    monkeypatch.setattr(upload_check_module, 'READER_VERSION', 999)

    assert preview(app)['digest'] != before


# ---------------------------------------------------------------------------
# Findings of the implementation review of 2026-11-21
# ---------------------------------------------------------------------------

def test_an_answer_without_a_name_or_a_time_is_refused():
    with pytest.raises(AdjustmentError, match='naam ontbreekt'):
        parse({'version': 1, 'sheet': 'Blad1', 'items': [
            {'kind': 'ignore_row', 'row': 2, 'at': '2026-11-21T18:00:00'}]})
    with pytest.raises(AdjustmentError, match='tijd ontbreekt'):
        parse({'version': 1, 'sheet': 'Blad1', 'items': [{'kind': 'ignore_row', 'row': 2, 'by': 'X'}]})


def test_the_header_of_a_second_table_cannot_be_named_a_material():
    """Naming the second header a material and its row M2 read 40/50/60 as
    November-January, with no blocking at all."""
    with pytest.raises(ForecastLayoutError, match='rij 3 is .*kopregel'):
        read(SECOND_TABLE, adjust({'kind': 'read_row', 'row': 3, 'code': 'M9'},
                                  {'kind': 'read_row', 'row': 4, 'code': 'M2'}))


@pytest.mark.parametrize('items, message', [
    ([{'kind': 'column_month', 'col': 40, 'month': None}], "kolom AO is op 'niet lezen' gezet, maar is leeg"),
    ([{'kind': 'column_month', 'col': 40, 'month': '2026-04'},
      {'kind': 'cell', 'row': 2, 'col': 40, 'value': 5.0, 'reason': 'x'}], 'kolom AO is als maand 2026-04 gekozen, maar is leeg'),
])
def test_a_column_that_is_not_in_the_file_is_refused_whatever_the_planner_fills_in(items, message):
    with pytest.raises(ForecastLayoutError, match=message):
        read(TABLE, adjust(*items))


def test_a_file_whose_material_column_names_nothing_reads_once_the_planner_names_the_rows():
    rows = [['Product Number Name'] + MONTHS, [None, 10.0, 20.0, 30.0, 40.0, 50.0]]
    with pytest.raises(ForecastLayoutError, match='bevat geen materiaalnummers'):
        read(rows)

    table = read(rows, adjust({'kind': 'read_row', 'row': 2, 'code': 'M1'}))

    assert values(table)['M1']['2026-01'] == 30.0 and table.material_header == 'Product Number Name'


def test_D1_cell_corrections_do_not_turn_a_header_into_a_material_row():
    """Zeroes over the month labels of the second header, then that row and the
    next named materials: the header must still be refused (review follow-up)."""
    zeros = [{'kind': 'cell', 'row': 3, 'col': col, 'value': 0.0, 'reason': 'x'} for col in (1, 2, 3)]

    with pytest.raises(ForecastLayoutError, match='rij 3 is in het bestand een kopregel'):
        read(SECOND_TABLE, adjust(*zeros, {'kind': 'read_row', 'row': 3, 'code': 'M9'},
                                  {'kind': 'read_row', 'row': 4, 'code': 'M2'}))
