"""Edge cases of adjusting in the upload check that no other test reaches.

Found by measuring which branches of the new code the tests did not run
(coverage, 2026-11-21). Each test pins one branch: what the planner is shown
for every kind of adjustment, every way a payload can be malformed, rows that
repeat a header while ignored, a named row with cells that are no numbers, a
column left of an anchored table, the review routes' refusals, the sheet of an
instance, and the unit store reading what it cannot use.
"""

import json
from pathlib import Path

import pytest

from modules.forecast_adjustments import ADJUSTMENTS_KEY, AdjustmentError, parse, parse_json
from modules.forecast_table import ForecastLayoutError, Sheet, read_forecast_table
from tests.test_forecast_upload import (  # noqa: F401 - app is a fixture
    app, calculate, demand, forecast_workbook,
)
from tests.test_routes_master_data import store_env  # noqa: F401 - fixture
from tests.test_upload_check import OTHER, TABLE
from tests.test_upload_review import CORRECTION, apply, committed, payload, review

pytestmark = pytest.mark.no_fixture

AUDIT = {'by': 'J. Planner', 'at': '2026-11-21T18:00:00'}


def adjust(*items, sheet='Blad1'):
    return parse({'version': 1, 'sheet': sheet, 'items': [dict(AUDIT, **item) for item in items]})


def read(rows, adjustments=None):
    return read_forecast_table([Sheet('Blad1', [list(r) for r in rows])], adjustments=adjustments)


def values(table):
    return {row.code: dict(row.values) for row in table.rows}


# ---------------------------------------------------------------------------
# What the planner reads for each kind of adjustment
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('item, text', [
    ({'kind': 'header_row', 'row': 4}, 'kopregel in rij 4'),
    ({'kind': 'material_column', 'col': 2}, 'materiaalkolom C'),
    ({'kind': 'last_row', 'row': 40}, 'tabel stopt na rij 40'),
    ({'kind': 'column_month', 'col': 27, 'month': '2026-10'}, 'kolom AB: 2026-10'),
    ({'kind': 'column_month', 'col': 27, 'month': None}, 'kolom AB: niet lezen'),
    ({'kind': 'ignore_row', 'row': 7}, 'rij 7 telt niet mee'),
    ({'kind': 'read_row', 'row': 7, 'code': 'M1'}, 'rij 7 gelezen als materiaal M1'),
    ({'kind': 'combine', 'code': 'M1'}, 'materiaal M1: regels opgeteld'),
    ({'kind': 'cell', 'row': 3, 'col': 1, 'value': 1234567.25, 'reason': 'x'}, 'cel B3: 1.234.567,25'),
    ({'kind': 'cell', 'row': 3, 'col': 1, 'value': None, 'reason': 'x'}, 'cel B3: leeg'),
    ({'kind': 'cell', 'row': 3, 'col': 1, 'value': -0.5, 'reason': 'x'}, 'cel B3: -0,5'),
])
def test_every_kind_of_adjustment_reads_as_one_line(item, text):
    assert adjust(item).items[0].describe() == text


def test_a_reason_on_any_kind_is_kept_in_the_stored_form():
    stored = adjust({'kind': 'ignore_row', 'row': 3, 'reason': 'klant B gaat dicht'}).to_payload()

    assert stored['items'][0]['reason'] == 'klant B gaat dicht'


def test_a_row_written_as_a_whole_float_is_a_row():
    assert adjust({'kind': 'ignore_row', 'row': 3.0}).ignored_rows == {3}


# ---------------------------------------------------------------------------
# Every way a payload can be malformed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('raw, message', [
    ([1, 2], 'geen object'),
    ({'version': 1, 'sheet': 5, 'items': []}, 'blad van de aanpassingen moet tekst'),
    ({'version': 1, 'items': ['rij 3']}, 'Aanpassing 1 is geen object'),
    ({'version': 1, 'items': [dict(AUDIT, kind='read_row', row=3, code=5)]}, 'materiaalnummer moet tekst'),
])
def test_a_malformed_payload_is_named(raw, message):
    with pytest.raises(AdjustmentError, match=message):
        parse(raw)


def test_a_payload_too_large_to_be_a_forecast_is_refused_before_it_is_read():
    with pytest.raises(AdjustmentError, match='te groot'):
        parse_json('{"version": 1, "items": [' + ' ' * 2_000_001 + ']}')


# ---------------------------------------------------------------------------
# The reader: the branches the other tests do not reach
# ---------------------------------------------------------------------------

def test_an_ignored_repeat_of_the_header_is_no_second_table():
    rows = TABLE + [list(TABLE[0]), ['M2 - Child', 1.0, 1.0, 1.0, 1.0, 1.0]]

    table = read(rows, adjust({'kind': 'ignore_row', 'row': 3}))

    assert table.blocking == [] and set(values(table)) == {'M1', 'M2'}


def test_an_ignored_repeat_of_a_header_of_two_months_is_no_second_table():
    """A header of two months is a header by the title of its material column only."""
    rows = [['Product Number Name', '2026/M01', '2026/M02'], ['M1 - Parent', 1.0, 2.0],
            ['Product Number Name', '2026/M01', '2026/M02'], ['M2 - Child', 3.0, 4.0]]

    table = read(rows, adjust({'kind': 'ignore_row', 'row': 3}))

    assert table.blocking == [] and set(values(table)) == {'M1', 'M2'}


def test_a_repeat_of_a_header_of_two_months_is_read_as_a_repeat():
    rows = [['Product Number Name', '2026/M01', '2026/M02'], ['M1 - Parent', 1.0, 2.0],
            ['Product Number Name', '2026/M01', '2026/M02'], ['M2 - Child', 3.0, 4.0]]

    table = read(rows)

    assert table.blocking == [] and table.row_roles[3] == 'header_repeat'
    assert values(table) == {'M1': {'2026-01': 1.0, '2026-02': 2.0}, 'M2': {'2026-01': 3.0, '2026-02': 4.0}}


def test_an_ignored_second_header_is_named_by_its_own_row():
    rows = [['Product Number Name', '2025/M11', '2025/M12', '2026/M01'], ['M1 - Parent', 10.0, 20.0, 30.0],
            ['Product Number Name', '2026/M02', '2026/M03', '2026/M04'], [None, 40.0, 50.0, 60.0]]

    table = read(rows, adjust({'kind': 'ignore_row', 'row': 3}, {'kind': 'read_row', 'row': 4, 'code': 'M2'}))

    assert [(b.problem, b.loaded_as) for b in table.blocking] == [(
        "Op blad 'Blad1' staat in rij 3 opnieuw een rij met maandkoppen, anders dan de kopregel in rij 1 "
        "(een tweede tabel?).",
        "De 1 regel(s) vanaf die rij zijn gelezen met de maanden van de kopregel in rij 1.")]


def test_the_plants_warning_leaves_out_exactly_the_rows_that_stopped_counting():
    rows = [['Plant Name', 'Product Number Name', '2026/M01', '2026/M02', '2026/M03'],
            ['Maastricht', 'M1 - Parent', 1.0, 1.0, 1.0],
            ['Winterswijk', 'M2 - Child', 2.0, 2.0, 2.0],
            ['Ankerkade', 'M3 - Third', 3.0, 3.0, 3.0]]

    table = read(rows, adjust({'kind': 'ignore_row', 'row': 3}))

    (plants,) = [w for w in table.warnings if 'meer dan één plant' in w]
    assert 'Maastricht' in plants and 'Ankerkade' in plants and 'Winterswijk' not in plants


def test_a_second_table_whose_rows_all_stopped_counting_is_no_contradiction():
    rows = [['Product Number Name', '2025/M11', '2025/M12', '2026/M01'], ['M1 - Parent', 10.0, 20.0, 30.0],
            ['Product Number Name', '2026/M02', '2026/M03', '2026/M04'], ['M2 - Child', 40.0, 50.0, 60.0]]

    table = read(rows, adjust({'kind': 'ignore_row', 'row': 4}))

    assert table.blocking == [] and set(values(table)) == {'M1'}
    assert table.row_roles[3] == 'other_header'


def test_an_empty_row_in_the_table_has_no_role():
    rows = [list(TABLE[0]), list(TABLE[1]), [], ['M2 - Child', 1.0, 1.0, 1.0, 1.0, 1.0]]

    table = read(rows)

    assert table.row_roles == {1: 'header', 2: 'material', 4: 'material'}


def test_a_second_ignored_header_after_the_first_boundary_changes_nothing():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M03'],
            ['M1 - Parent', 1.0, 2.0, 3.0],
            ['Product Number Name', '2027/M01', '2027/M02', '2027/M03'],
            ['M2 - Child', 4.0, 5.0, 6.0],
            ['Product Number Name', '2028/M01', '2028/M02', '2028/M03'],
            ['M3 - Third', 7.0, 8.0, 9.0]]

    table = read(rows, adjust({'kind': 'ignore_row', 'row': 5}))

    problems = [b.problem for b in table.blocking]
    assert len(problems) == 1 and 'rij 3' in problems[0]


def test_a_named_row_with_cells_that_are_no_numbers_says_so():
    rows = TABLE + [[None, '#REF!', -4.0, 'veel', 2.0, 1.0]]

    table = read(rows, adjust({'kind': 'read_row', 'row': 3, 'code': 'M7'}))

    assert values(table)['M7'] == {'2025-12': -4.0, '2026-02': 2.0, '2026-03': 1.0}
    assert table.cell_marks[(3, 1)] == table.cell_marks[(3, 3)] == 'unreadable'
    assert table.cell_marks[(3, 2)] == 'negative'
    assert table.unreadable_cells == 2


def test_a_month_for_a_column_left_of_an_anchored_table_is_refused():
    rows = [[None, None, '@'],
            ['x', None, 'Product Number Name', '2026/M02', '2026/M03'],
            [5.0, None, 'M1 - Parent', 1.0, 2.0]]

    with pytest.raises(ForecastLayoutError, match='kolom A ligt links van de tabel'):
        read(rows, adjust({'kind': 'column_month', 'col': 0, 'month': '2026-01'}))


def test_rows_named_without_one_titled_column_keep_the_reader_refusing():
    """Two columns titled as a material column, both empty: naming a row does
    not tell which of the two is meant."""
    rows = [['Material', 'Product'] + ['2026/M01', '2026/M02', '2026/M03'],
            [None, None, 1.0, 2.0, 3.0]]

    with pytest.raises(ForecastLayoutError):
        read(rows, adjust({'kind': 'read_row', 'row': 2, 'code': 'M1'}))


def test_a_refused_file_with_the_rows_named_but_no_titled_column_stays_refused():
    rows = [['Omschrijving', '2026/M01', '2026/M02', '2026/M03'],
            [None, 1.0, 2.0, 3.0]]

    with pytest.raises(ForecastLayoutError):
        read(rows, adjust({'kind': 'read_row', 'row': 2, 'code': 'M1'}))


# ---------------------------------------------------------------------------
# The review routes: what they refuse
# ---------------------------------------------------------------------------

def test_the_sheet_of_an_instance_file_is_served_for_its_tab(app):
    session_id = committed(app)

    response = app.client.post('/api/upload/review/sheet', data={'session_id': session_id, 'role': 'stock'})

    body = response.get_json()
    assert response.status_code == 200 and body['grids'][0]['name'] == 'SAPUI5 Export'


@pytest.mark.parametrize('form, status, kind', [
    ({'role': 'begroting'}, 400, None),
    ({'session_id': 'bestaat-niet', 'role': 'bom'}, 404, 'unknown_session'),
])
def test_the_sheet_route_refuses_what_it_cannot_serve(app, form, status, kind):
    response = app.client.post('/api/upload/review/sheet', data=form)

    assert response.status_code == status
    if kind:
        assert response.get_json()['error_kind'] == kind


def test_a_review_of_an_instance_that_does_not_exist_is_refused(app):
    for url in ('/api/upload/review', '/api/upload/review/apply'):
        response = app.client.post(url, json={'session_id': 'bestaat-niet'})
        assert response.status_code == 404 and response.get_json()['error_kind'] == 'unknown_session'


def test_malformed_adjustments_in_an_apply_are_refused_and_change_nothing(app):
    session_id = committed(app)
    opened = review(app, session_id)

    response = app.client.post('/api/upload/review/apply', json={
        'session_id': session_id, 'state': opened['review']['state'], 'approved': 'x',
        'forecast_adjustments': {'version': 1, 'items': [{'kind': 'onzin'}]}})

    assert response.status_code == 400 and response.get_json()['error_kind'] == 'adjustments'
    assert ADJUSTMENTS_KEY not in app.sessions[session_id]['extract_files']


def test_an_error_while_checking_an_apply_is_answered_and_changes_nothing(app, monkeypatch):
    import ui.routes.workflow as workflow

    session_id = committed(app)
    opened = review(app, session_id)

    def broken(*_args, **_kwargs):
        raise RuntimeError('schijf weg')
    monkeypatch.setattr(workflow, '_review_check', broken)

    response = app.client.post('/api/upload/review/apply', json={
        'session_id': session_id, 'state': opened['review']['state'], 'approved': 'x',
        'forecast_adjustments': payload(CORRECTION)})

    assert response.status_code == 400 and 'schijf weg' in response.get_json()['error']
    assert ADJUSTMENTS_KEY not in app.sessions[session_id]['extract_files']


def test_a_unit_decision_taken_while_an_apply_builds_refuses_it(app, monkeypatch):
    """The generation of the unit store changes between the check and the commit:
    the engine was built on the old factors, so nothing is stored (409)."""
    from ui import uom_store

    session_id = committed(app)
    calculate(app)
    sess = app.sessions[session_id]
    engine = sess['engine']
    opened = review(app, session_id)
    counter = {'calls': 0}
    real = uom_store.generation

    def moving():
        counter['calls'] += 1
        return real() + (0 if counter['calls'] == 1 else 1)
    monkeypatch.setattr(uom_store, 'generation', moving)

    response = apply(app, session_id, opened, payload(CORRECTION))

    assert response.status_code == 409 and response.get_json()['error_kind'] == 'dependency_changed'
    assert sess['engine'] is engine and ADJUSTMENTS_KEY not in sess['extract_files']


def test_the_sheet_chosen_at_upload_is_the_sheet_of_the_instance(app):
    two = forecast_workbook(app.tmp / 'twee_bladen.xlsx', TABLE, {'Sheet2': OTHER})
    import openpyxl
    workbook = openpyxl.load_workbook(two)
    workbook['Blad1'].title = 'Sheet1'
    workbook.save(two)
    session_id = committed(app, files={'forecast': two}, forecast_sheet='Sheet2')
    on_sheet2 = {'version': 1, 'sheet': 'Sheet2', 'items': [dict(CORRECTION)]}
    on_sheet1 = {'version': 1, 'sheet': 'Sheet1', 'items': [dict(CORRECTION)]}

    accepted = app.client.post('/api/upload/review', json={'session_id': session_id,
                                                           'forecast_adjustments': on_sheet2})
    refused = app.client.post('/api/upload/review', json={'session_id': session_id,
                                                          'forecast_adjustments': on_sheet1})

    assert accepted.status_code == 200 and accepted.get_json()['preview']['accepted'] is True
    assert refused.status_code == 400 and "blad 'Sheet2'" in refused.get_json()['error']


def test_an_instance_whose_forecast_no_longer_reads_cannot_be_adjusted(app):
    """Without a chosen sheet the instance's sheet is the one the reader takes;
    a file that no longer reads leaves it unknown: no adjustments."""
    session_id = committed(app)
    Path(app.sessions[session_id]['extract_files']['forecast']).write_bytes(b'geen werkboek')

    response = app.client.post('/api/upload/review', json={'session_id': session_id,
                                                           'forecast_adjustments': payload(CORRECTION)})

    assert response.status_code == 400 and 'niet vast te stellen' in response.get_json()['error']


def test_parameters_that_are_no_numbers_do_not_break_the_check_of_an_instance(app):
    session_id = committed(app)
    app.sessions[session_id]['metadata']['months_actuals'] = 'veel'

    response = app.client.post('/api/upload/review', json={'session_id': session_id})

    assert response.status_code == 200


# ---------------------------------------------------------------------------
# The unit store reading what it cannot use
# ---------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    from ui import uom_store
    path = tmp_path / 'uom_overrides.json'
    uom_store.set_store_path(path)
    yield uom_store, path
    uom_store.set_store_path(tmp_path / 'weg.json')


def test_notes_of_undecided_components_and_notes_that_are_no_text_are_not_read(store):
    uom_store, path = store
    path.write_text(json.dumps({
        'overrides': {'A': 0.001, 'B': 'veel'},
        'dismissed': {'C': True},
        'notes': {'A': {'label': 'kg naar ton', 'by': 5}, 'C': 'geen object', 'Z': {'label': 'weg'}},
    }), encoding='utf-8')

    assert uom_store.get_confirmed_overrides() == {'A': 0.001}
    assert uom_store.get_notes() == {'A': {'label': 'kg naar ton'}}


def test_a_store_that_is_no_object_reads_as_empty(store):
    uom_store, path = store
    path.write_text('[1, 2, 3]', encoding='utf-8')

    assert uom_store.get_confirmed_overrides() == {} and uom_store.get_notes() == {}


@pytest.mark.parametrize('decisions, message', [
    ('convert A', 'geen lijst'),
    (['A'], 'is geen object'),
])
def test_decisions_that_are_no_list_of_objects_are_named(store, decisions, message):
    uom_store, _path = store

    assert message in uom_store.decision_problems(decisions)[0]


def test_record_decisions_skips_what_is_no_object(store):
    uom_store, _path = store

    uom_store.record_decisions(['A', {'component': 'B', 'action': 'convert', 'factor': 0.001}])

    assert uom_store.get_confirmed_overrides() == {'B': 0.001}


def test_a_named_row_whose_only_volume_the_planner_empties_is_still_that_material():
    """Found by the differential fuzz (seed 385): the row was refused as empty,
    while only the planner's own correction emptied it."""
    rows = TABLE + [[None, 216.0, None, None, None, None]]

    table = read(rows, adjust({'kind': 'read_row', 'row': 3, 'code': 'M4'},
                              {'kind': 'cell', 'row': 3, 'col': 1, 'value': None, 'reason': 'geen forecast'}))

    assert values(table)['M4'] == {}
    assert table.row_roles[3] == 'material' and table.cell_marks[(3, 1)] == 'adjusted'


# ---------------------------------------------------------------------------
# The bounds of an instruction, exactly (found by mutation testing)
# ---------------------------------------------------------------------------

from modules.forecast_adjustments import MAX_COL, MAX_ROW  # noqa: E402


@pytest.mark.parametrize('item, ok', [
    ({'kind': 'ignore_row', 'row': 1}, True),
    ({'kind': 'ignore_row', 'row': MAX_ROW}, True),
    ({'kind': 'ignore_row', 'row': MAX_ROW + 1}, False),
    ({'kind': 'material_column', 'col': 0}, True),
    ({'kind': 'material_column', 'col': MAX_COL - 1}, True),
    ({'kind': 'material_column', 'col': MAX_COL}, False),
    ({'kind': 'column_month', 'col': 1, 'month': '2000-01'}, True),
    ({'kind': 'column_month', 'col': 1, 'month': '1999-12'}, False),
    ({'kind': 'column_month', 'col': 1, 'month': '2100-12'}, True),
    ({'kind': 'column_month', 'col': 1, 'month': '2101-01'}, False),
    ({'kind': 'column_month', 'col': 1, 'month': '2026-12'}, True),
    ({'kind': 'column_month', 'col': 1, 'month': '2026-00'}, False),
    ({'kind': 'column_month', 'col': 1, 'month': '2026-1'}, False),
])
def test_the_bounds_of_rows_columns_and_months_are_exact(item, ok):
    if ok:
        adjust(item)
    else:
        with pytest.raises(AdjustmentError):
            adjust(item)


def test_a_reason_is_optional_except_for_a_cell():
    assert adjust({'kind': 'ignore_row', 'row': 2}).items[0].reason == ''
    with pytest.raises(AdjustmentError, match='reden ontbreekt'):
        adjust({'kind': 'cell', 'row': 2, 'col': 1, 'value': 1.0})


def test_a_text_field_at_its_limit_is_kept_and_one_over_it_refused():
    from modules.forecast_adjustments import MAX_NAME, MAX_REASON
    adjust({'kind': 'cell', 'row': 2, 'col': 1, 'value': 1.0, 'reason': 'r' * MAX_REASON})
    parse({'version': 1, 'sheet': 'Blad1', 'items': [dict(AUDIT, kind='ignore_row', row=2, by='n' * MAX_NAME)]})
    with pytest.raises(AdjustmentError, match='langer dan'):
        parse({'version': 1, 'sheet': 'Blad1', 'items': [
            dict(AUDIT, kind='ignore_row', row=2, by='n' * (MAX_NAME + 1))]})


# ---------------------------------------------------------------------------
# Gaps found by mutation testing of the review routes and the reader
# ---------------------------------------------------------------------------

def test_the_check_of_an_instance_has_its_own_planning_month_and_actuals(app):
    """A review that ignored the instance's parameters showed the master data's
    month instead (mutation: the parameters read as None survived)."""
    session_id = committed(app, planning_month='2026-02', months_actuals='2')

    planning = review(app, session_id)['preview']['planning']

    assert planning['planning_month'] == '2026-02' and planning['months_actuals'] == 2


def test_the_check_of_an_instance_reads_the_sheet_chosen_at_upload_also_without_adjustments(app):
    two = forecast_workbook(app.tmp / 'twee_bladen_keuze.xlsx', TABLE, {'Sheet2': OTHER})
    import openpyxl
    workbook = openpyxl.load_workbook(two)
    workbook['Blad1'].title = 'Sheet1'
    workbook.save(two)
    session_id = committed(app, files={'forecast': two}, forecast_sheet='Sheet2')

    check = review(app, session_id)['preview']

    assert check['accepted'] is True and check['forecast']['summary']['sheet'] == 'Sheet2'
    assert [m['total_file'] for m in check['forecast']['months']] == [3.0, 4.0, 5.0]


def test_adjustments_of_another_file_are_refused_in_the_check_of_an_instance_too(app):
    session_id = committed(app)
    stale = dict(payload(CORRECTION), file_sha256='0' * 64)

    check = review(app, session_id, forecast_adjustments=stale)['preview']

    assert check['accepted'] is False
    assert 'horen bij een ander forecastbestand' in check['refusals'][0]


def test_the_state_of_an_instance_with_accents_in_its_paths_can_be_told(app):
    session_id = committed(app)
    sess = app.sessions[session_id]
    sess['extract_files'] = dict(sess['extract_files'], forecast_sheet='Prévision')

    from ui.routes.workflow import _review_state
    assert len(_review_state(sess)) == 64


def test_a_row_outside_the_table_is_named_with_the_header_and_the_last_row():
    with pytest.raises(ForecastLayoutError) as refused:
        read(TABLE, adjust({'kind': 'ignore_row', 'row': 9}))

    assert "(kopregel in rij 1, laatste rij 2)" in str(refused.value)


def test_a_month_left_of_an_anchored_table_names_the_header_row():
    rows = [[None, None, '@'],
            ['x', None, 'Product Number Name', '2026/M02', '2026/M03'],
            [5.0, None, 'M1 - Parent', 1.0, 2.0]]

    with pytest.raises(ForecastLayoutError) as refused:
        read(rows, adjust({'kind': 'column_month', 'col': 0, 'month': '2026-01'}))

    assert '(kopregel in rij 2)' in str(refused.value)


def test_exactly_the_maximum_number_of_adjustments_is_accepted():
    from modules.forecast_adjustments import MAX_ITEMS
    items = [dict(AUDIT, kind='ignore_row', row=row) for row in range(1, MAX_ITEMS + 1)]

    assert len(parse({'version': 1, 'sheet': 'Blad1', 'items': items}).items) == MAX_ITEMS


def test_a_payload_of_exactly_the_maximum_size_is_read_and_one_byte_more_refused():
    head, tail = '{"version": 1, "items": []', '}'
    exactly = head + ' ' * (2_000_000 - len(head) - len(tail)) + tail
    assert len(exactly) == 2_000_000

    assert not parse_json(exactly)
    with pytest.raises(AdjustmentError, match='te groot'):
        parse_json(exactly[:-1] + ' }')


def test_an_adjustment_without_a_reason_stores_no_empty_reason():
    stored = adjust({'kind': 'ignore_row', 'row': 3}).to_payload()

    assert 'reason' not in stored['items'][0]


# ---------------------------------------------------------------------------
# Second batch of gaps found by mutation testing
# ---------------------------------------------------------------------------

def test_a_formula_cell_left_empty_on_purpose_is_no_formula_to_explain(tmp_path):
    from tests.test_wizard_excel_corpus import workbook
    from modules.forecast_table import read_forecast_workbook
    months = ['2025/M11', '2025/M12', '2026/M01']
    path = workbook(tmp_path / 'formule_leeg.xlsx', [['Product Number Name'] + months,
                                                    ['M1 - Parent', 10.0, '=B2*2', 30.0]])

    table = read_forecast_workbook(path, adjustments=adjust(
        {'kind': 'cell', 'row': 2, 'col': 2, 'value': None, 'reason': 'geen forecast in december'}))

    assert '2025-12' not in values(table)['M1'] and table.cell_marks[(2, 2)] == 'adjusted'
    assert not any('formule zonder opgeslagen uitkomst' in w for w in table.warnings)


def test_a_row_of_months_without_a_title_cannot_be_named_a_material():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M03'],
            ['M1 - Parent', 1.0, 2.0, 3.0],
            [None, '2027/M01', '2027/M02', '2027/M03'],
            [None, 4.0, 5.0, 6.0]]

    with pytest.raises(ForecastLayoutError, match='rij 3 is in het bestand een kopregel'):
        read(rows, adjust({'kind': 'read_row', 'row': 3, 'code': 'M9'}))


def test_a_named_row_whose_volumes_are_all_text_is_read_not_refused():
    rows = TABLE + [[None, '1.234,5', 'veel', 'n.v.t.', '12 t', '-']]

    table = read(rows, adjust({'kind': 'read_row', 'row': 3, 'code': 'M7'}))

    assert values(table)['M7'] == {} and table.row_roles[3] == 'material'
    assert table.cell_marks[(3, 1)] == 'unreadable'


def test_the_check_of_an_instance_without_master_data_says_so(app, monkeypatch):
    import ui.master_source as master_source
    session_id = committed(app)
    monkeypatch.setattr(master_source, 'resolve_for_session', lambda _sess: None)

    response = app.client.post('/api/upload/review', json={'session_id': session_id})

    assert response.status_code == 400 and 'masterdata' in json.dumps(response.get_json()).lower()


def test_applying_the_adjustments_the_instance_has_changes_nothing(app):
    session_id = committed(app, forecast_adjustments=json.dumps(payload(CORRECTION)))
    calculate(app)
    sess = app.sessions[session_id]
    engine, saves = sess['engine'], len(app.save_calls)
    opened = review(app, session_id)

    body = apply(app, session_id, opened, opened['preview']['forecast_adjustments'] and {
        key: value for key, value in opened['preview']['forecast_adjustments'].items()}).get_json()

    assert body['changed'] is False and body['calculated'] is True and body['skipped_edits'] == []
    assert sess['engine'] is engine and len(app.save_calls) == saves


def test_an_instance_whose_engine_cannot_be_built_is_left_as_it_was(app, monkeypatch):
    import ui.engine_rebuild as engine_rebuild
    session_id = committed(app)
    calculate(app)
    sess = app.sessions[session_id]
    engine, files = sess['engine'], dict(sess['extract_files'])
    opened = review(app, session_id)
    monkeypatch.setattr(engine_rebuild, 'build_clean_engine_for_session', lambda *_a, **_k: None)

    response = apply(app, session_id, opened, payload(CORRECTION))

    assert response.status_code == 500 and response.get_json()['error'].startswith('Niets gewijzigd')
    assert sess['engine'] is engine and sess['extract_files'] == files


def test_the_planners_machine_changes_survive_an_apply(app):
    """Applying a forecast correction must not throw away the planner's machine
    edits (OEE, availability): a configuration change keeps them, and so does this."""
    session_id = committed(app)
    calculate(app)
    sess = app.sessions[session_id]
    sess['machine_overrides'] = {'PBA01': {'oee': 0.5}}
    opened = review(app, session_id)

    response = apply(app, session_id, opened, payload(CORRECTION))

    assert response.status_code == 200
    assert sess['machine_overrides'] == {'PBA01': {'oee': 0.5}}


def test_the_adjustments_a_check_shows_can_be_sent_back_as_they_are():
    shown = adjust({'kind': 'ignore_row', 'row': 3}).to_payload()
    shown['items'][0]['text'] = 'rij 3 telt niet mee'

    again = parse(shown)

    assert again.ignored_rows == {3} and 'text' not in again.to_payload()['items'][0]


# ---------------------------------------------------------------------------
# Third batch from mutation testing of the review routes
# ---------------------------------------------------------------------------

def test_an_error_while_opening_the_check_of_an_instance_is_answered(app, monkeypatch):
    import ui.routes.workflow as workflow
    session_id = committed(app)

    def broken(*_args, **_kwargs):
        raise RuntimeError('netwerkschijf weg')
    monkeypatch.setattr(workflow, '_review_check', broken)

    response = app.client.post('/api/upload/review', json={'session_id': session_id})

    assert response.status_code == 400 and 'netwerkschijf weg' in response.get_json()['error']


def test_an_apply_that_went_through_says_so(app):
    session_id = committed(app)
    opened = review(app, session_id)

    body = apply(app, session_id, opened, payload(CORRECTION)).get_json()

    assert body['success'] is True and body['session_id'] == session_id
    assert body['review']['state'] != opened['review']['state']


def test_an_instance_file_that_cannot_be_shown_is_said_for_its_tab(app):
    session_id = committed(app)
    Path(app.sessions[session_id]['extract_files']['routing']).write_bytes(b'geen werkboek')

    response = app.client.post('/api/upload/review/sheet', data={'session_id': session_id, 'role': 'routing'})

    assert response.status_code == 400 and 'kan niet worden getoond' in response.get_json()['error']


@pytest.mark.parametrize('url', ['/api/upload/review', '/api/upload/review/apply'])
def test_a_request_without_json_is_a_missing_instance_not_a_crash(app, url):
    response = app.client.post(url, data='geen json', content_type='text/plain')

    assert response.status_code == 404 and response.get_json()['error_kind'] == 'unknown_session'


# ---------------------------------------------------------------------------
# Fourth batch from mutation testing of the reader
# ---------------------------------------------------------------------------

def test_an_unreadable_cell_in_a_named_row_is_named_with_its_own_row():
    rows = TABLE + [[None, '#REF!', 1.0, 1.0, 1.0, 1.0]]

    table = read(rows, adjust({'kind': 'read_row', 'row': 3, 'code': 'M7'}))

    assert any("rij 3, 2025-11: '#REF!'" in w for w in table.warnings)


def test_zero_and_small_positive_volumes_of_a_named_row_are_not_negative():
    rows = TABLE + [[None, 0.0, 0.5, -0.5, 1.0, 1.0]]

    table = read(rows, adjust({'kind': 'read_row', 'row': 3, 'code': 'M7'}))

    marks = {col: mark for (row, col), mark in table.cell_marks.items() if row == 3}
    assert marks == {3: 'negative'}


def test_a_total_that_is_right_while_a_row_leaves_a_month_empty_is_not_reported():
    rows = [['Product Number Name', '2026/M01', '2026/M02'],
            ['M1 - Een', 10.0, None],
            ['M2 - Twee', 5.0, 7.0],
            [None, 15.0, 7.0]]

    table = read(rows)

    assert table.totals_skipped == 1 and not any('niet de som' in w for w in table.warnings)


def test_a_total_off_by_half_a_unit_is_reported():
    rows = [['Product Number Name', '2026/M01', '2026/M02'],
            ['M1 - Een', 10.0, 2.0],
            [None, 10.5, 2.0]]

    table = read(rows)

    [warning] = [w for w in table.warnings if 'niet de som' in w]
    assert 'in 1 maand(en)' in warning and '2026-01: 10,5 in de rij, 10,0 opgeteld' in warning
