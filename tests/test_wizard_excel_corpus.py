"""Real Excel files with what hand-made forecasts contain, read and repaired.

Every workbook here is written with openpyxl and read from disk by the same
code that reads an upload (load_sheets, the reader, the adjustments): merged
cells, hidden rows, columns and sheets, formulas without a stored result,
dates as month headers, numbers as text, Excel error values, odd sheet names,
a header far down and columns past Z, numeric and zero-padded codes, and a
large file. Some go through the whole upload route and a rebuild.
"""

import datetime as dt
import hashlib
import json
import time

import openpyxl
import pytest

from modules.forecast_adjustments import ADJUSTMENTS_KEY, parse
from modules.forecast_table import read_forecast_workbook
from tests.test_forecast_upload import (  # noqa: F401 - app is a fixture
    app, calculate, demand,
)
from tests.test_routes_master_data import store_env  # noqa: F401 - fixture
from tests.test_upload_check import post, preview

pytestmark = pytest.mark.no_fixture

AUDIT = {'by': 'J. Planner', 'at': '2026-11-21T18:00:00'}
MONTHS = ['2025/M11', '2025/M12', '2026/M01', '2026/M02', '2026/M03']
KEYS = ['2025-11', '2025-12', '2026-01', '2026-02', '2026-03']


def workbook(path, rows, title='Blad1', build=None):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title
    for row in rows:
        ws.append(row)
    if build:
        build(wb, ws)
    wb.save(str(path))
    return str(path)


def adjust(*items, sheet='Blad1', path=None):
    raw = {'version': 1, 'sheet': sheet, 'items': [dict(AUDIT, **item) for item in items]}
    if path:
        with open(path, 'rb') as handle:
            raw['file_sha256'] = hashlib.sha256(handle.read()).hexdigest()
    return parse(raw)


def values(table):
    return {row.code: dict(row.values) for row in table.rows}


def test_a_material_cell_merged_over_two_customer_rows_is_repaired_and_summed(tmp_path):
    """Excel keeps a merged value in the top-left cell only: the second customer
    row has no material and its 60 was dropped with a warning."""
    def merge(_wb, ws):
        ws.merge_cells('A2:A3')
    path = workbook(tmp_path / 'merged.xlsx', [['Product Number Name'] + MONTHS,
                                               ['M1 - Parent', 40.0, 40.0, 40.0, 40.0, 40.0],
                                               [None, 60.0, 60.0, 60.0, 60.0, 60.0]], build=merge)
    plain = read_forecast_workbook(path)
    assert values(plain)['M1']['2026-01'] == 40.0
    # Under the last material row and without text, but not the sum above it:
    # reported with the months that differ, for the planner to decide.
    [warning] = [w for w in plain.warnings if 'niet de som van de regels erboven' in w]
    assert warning.startswith('Rij 3 is als totaalregel overgeslagen')
    assert 'in 5 maand(en)' in warning and '2025-11: 60,0 in de rij, 40,0 opgeteld' in warning

    table = read_forecast_workbook(path, adjustments=adjust(
        {'kind': 'read_row', 'row': 3, 'code': 'M1'}, {'kind': 'combine', 'code': 'M1'}, path=path))

    assert values(table)['M1'] == dict.fromkeys(KEYS, 100.0)
    assert table.blocking == [] and not any('niet de som' in w for w in table.warnings)


def test_a_hidden_row_is_reported_and_can_be_taken_out(tmp_path):
    def hide(_wb, ws):
        ws.row_dimensions[3].hidden = True
    path = workbook(tmp_path / 'hidden.xlsx', [['Product Number Name'] + MONTHS,
                                               ['M1 - Parent', 1.0, 1.0, 1.0, 1.0, 1.0],
                                               ['M2 - Oud', 9.0, 9.0, 9.0, 9.0, 9.0]], build=hide)
    assert any('verborgen' in w for w in read_forecast_workbook(path).warnings)

    table = read_forecast_workbook(path, adjustments=adjust({'kind': 'ignore_row', 'row': 3}))

    assert set(values(table)) == {'M1'} and not any('verborgen of weggefilterde' in w for w in table.warnings)


def test_a_hidden_month_column_is_reported_and_can_be_left_unread(tmp_path):
    def hide(_wb, ws):
        ws.column_dimensions['F'].hidden = True
    path = workbook(tmp_path / 'hidden_col.xlsx', [['Product Number Name'] + MONTHS,
                                                   ['M1 - Parent', 1.0, 2.0, 3.0, 4.0, 5.0]], build=hide)
    assert any('verborgen en toch' in w for w in read_forecast_workbook(path).warnings)

    table = read_forecast_workbook(path, adjustments=adjust({'kind': 'column_month', 'col': 5, 'month': None}))

    assert '2026-03' not in values(table)['M1'] and not any('verborgen en toch' in w for w in table.warnings)


def test_a_formula_without_a_stored_result_is_reported_and_its_value_given(tmp_path):
    """openpyxl writes the formula only, as a workbook never opened in Excel has it."""
    path = workbook(tmp_path / 'formula.xlsx', [['Product Number Name'] + MONTHS,
                                                ['M1 - Parent', 10.0, '=B2*2', 30.0, 40.0, 50.0]])
    plain = read_forecast_workbook(path)
    assert '2025-12' not in values(plain)['M1']
    assert any('formule zonder opgeslagen uitkomst' in w for w in plain.warnings)

    table = read_forecast_workbook(path, adjustments=adjust(
        {'kind': 'cell', 'row': 2, 'col': 2, 'value': 20.0, 'reason': 'uitkomst van =B2*2'}))

    assert values(table)['M1']['2025-12'] == 20.0
    assert not any('formule zonder opgeslagen uitkomst' in w for w in table.warnings)


def test_an_excel_error_value_is_unreadable_until_the_planner_gives_a_value(tmp_path):
    def error(_wb, ws):
        ws['C2'].value = '#REF!'
        ws['C2'].data_type = 'e'
    path = workbook(tmp_path / 'error.xlsx', [['Product Number Name'] + MONTHS,
                                              ['M1 - Parent', 1.0, 0.0, 3.0, 4.0, 5.0]], build=error)
    plain = read_forecast_workbook(path)
    assert plain.unreadable_cells == 1 and '2025-12' not in values(plain)['M1']

    table = read_forecast_workbook(path, adjustments=adjust(
        {'kind': 'cell', 'row': 2, 'col': 2, 'value': 2.0, 'reason': '#REF! in het bestand'}))

    assert values(table)['M1']['2025-12'] == 2.0 and table.unreadable_cells == 0


def test_dates_as_month_headers_and_numbers_stored_as_text(tmp_path):
    headers = ['Product Number Name'] + [dt.datetime(2026, m, 1) for m in (1, 2, 3)]
    path = workbook(tmp_path / 'dates.xlsx', [headers, ['M1 - Parent', '1234.5', '1.234,5', 7.0]])

    plain = read_forecast_workbook(path)

    assert plain.periods == ['2026-01', '2026-02', '2026-03']
    assert values(plain)['M1'] == {'2026-01': 1234.5, '2026-03': 7.0}      # '1.234,5' is no number
    table = read_forecast_workbook(path, adjustments=adjust(
        {'kind': 'cell', 'row': 2, 'col': 2, 'value': 1234.5, 'reason': 'tekst 1.234,5'}))
    assert values(table)['M1']['2026-02'] == 1234.5


def test_a_sheet_name_with_quotes_spaces_and_accents_is_matched_exactly(tmp_path):
    name = "Forecast 'nov' é "
    path = workbook(tmp_path / 'name.xlsx', [['Product Number Name'] + MONTHS,
                                             ['M1 - Parent', 1.0, 2.0, 3.0, 4.0, 5.0]], title=name)

    table = read_forecast_workbook(path, adjustments=adjust(
        {'kind': 'cell', 'row': 2, 'col': 1, 'value': 9.0, 'reason': 'x'}, sheet=name))

    assert table.sheet == name and values(table)['M1']['2025-11'] == 9.0


def test_a_table_on_a_hidden_sheet_is_read_with_a_warning(tmp_path):
    def build(wb, _ws):
        hidden = wb.create_sheet('Verborgen')
        for row in [['Product Number Name'] + MONTHS, ['M1 - Parent', 1.0, 2.0, 3.0, 4.0, 5.0]]:
            hidden.append(row)
        hidden.sheet_state = 'hidden'
    path = workbook(tmp_path / 'hidden_sheet.xlsx', [['Leeg blad']], title='Overzicht', build=build)

    table = read_forecast_workbook(path)

    assert table.sheet == 'Verborgen' and any('verborgen blad' in w for w in table.warnings)


def test_a_header_far_down_and_months_past_column_z(tmp_path):
    def build(_wb, ws):
        ws.cell(row=300, column=27, value='Product Number Name')        # AA300
        for i, month in enumerate(MONTHS):
            ws.cell(row=300, column=28 + i, value=month)
        ws.cell(row=301, column=27, value='M1 - Parent')
        for i in range(5):
            ws.cell(row=301, column=28 + i, value=float(i + 1))
    path = workbook(tmp_path / 'far.xlsx', [['Titel']], build=build)

    table = read_forecast_workbook(path, adjustments=adjust(
        {'kind': 'cell', 'row': 301, 'col': 28, 'value': 20.0, 'reason': 'x'}))

    assert table.header_row == 300 and table.material_column == 26
    assert values(table)['M1'] == {'2025-11': 1.0, '2025-12': 20.0, '2026-01': 3.0, '2026-02': 4.0,
                                   '2026-03': 5.0}


def test_numeric_and_zero_padded_codes_keep_their_identity(tmp_path):
    path = workbook(tmp_path / 'codes.xlsx', [['Product Number Name'] + MONTHS,
                                              [600004440, 1.0, 1.0, 1.0, 1.0, 1.0],
                                              ['000123 – Gepad', 2.0, 2.0, 2.0, 2.0, 2.0],
                                              ['SKR#SKR_TSG06300-0025PS_0202 - ATH SG63', 3.0, 3.0, 3.0, 3.0, 3.0]])

    table = read_forecast_workbook(path)

    assert set(values(table)) == {'600004440', '000123', 'SKR#SKR_TSG06300-0025PS_0202'}


def test_a_large_forecast_with_many_corrections_reads_in_time(tmp_path):
    months = [f'{2026 + m // 12}/M{m % 12 + 1:02d}' for m in range(36)]
    rows = [['Product Number Name'] + months]
    rows += [[f'M{i} - Product {i}'] + [float(i + m) for m in range(36)] for i in range(3000)]
    path = workbook(tmp_path / 'large.xlsx', rows)
    items = [{'kind': 'cell', 'row': 2 + i * 6, 'col': 1 + i % 36, 'value': 1.0 + i, 'reason': 'x'}
             for i in range(500)]
    adjustments = adjust(*items, path=path)

    started = time.perf_counter()
    table = read_forecast_workbook(path, adjustments=adjustments)
    seconds = time.perf_counter() - started

    assert len(table.rows) == 3000
    assert sum(1 for mark in table.cell_marks.values() if mark == 'adjusted') == 500
    assert seconds < 30, f'{seconds:.1f} s'
    # Every corrected cell holds its correction, every other cell the file's value.
    by_code = values(table)
    for i in range(500):
        product, month = (2 + i * 6) - 2, i % 36
        assert by_code[f'M{product}'][months[month].replace('/M', '-')] == 1.0 + i
    total = sum(sum(v.values()) for v in by_code.values())
    file_total = sum(float(p + m) for p in range(3000) for m in range(36))
    delta = sum((1.0 + i) - float((i * 6) + i % 36) for i in range(500))
    assert total == pytest.approx(file_total + delta)


# ---------------------------------------------------------------------------
# Through the whole upload route, a commit and a rebuild
# ---------------------------------------------------------------------------

def test_a_merged_customer_file_repaired_in_the_check_plans_the_sum_after_a_restart(app, tmp_path):
    from ui.engine_rebuild import build_clean_engine_for_session
    from ui.session_store import load_sessions_from_disk, save_sessions_to_disk

    def merge(_wb, ws):
        ws.merge_cells('A2:A3')
    path = workbook(app.tmp / 'forecast_merged.xlsx', [['Product Number Name'] + MONTHS,
                                                       ['M1 - Parent', 40.0, 40.0, 40.0, 40.0, 40.0],
                                                       [None, 60.0, 60.0, 60.0, 60.0, 60.0]], build=merge)
    sent = json.dumps({'version': 1, 'sheet': 'Blad1', 'items': [
        dict(AUDIT, kind='read_row', row=3, code='M1'), dict(AUDIT, kind='combine', code='M1')]})

    check = preview(app, files={'forecast': path}, forecast_adjustments=sent)
    assert check['accepted'] is True
    assert {m['period']: m['total_planned'] for m in check['forecast']['months']}['2026-01'] == 100.0
    body = post(app, files={'forecast': path}, forecast_adjustments=sent,
                approved=check['digest']).get_json()
    session = app.sessions[body['session_id']]
    assert len(session['extract_files'][ADJUSTMENTS_KEY]['items']) == 2

    live = demand(calculate(app))
    store = tmp_path / 'sessions_store.json'
    save_sessions_to_disk(app.sessions, body['session_id'], store, lambda s, e: {})
    restored, active = load_sessions_from_disk(store)

    assert live['M1'] == {'2026-01': 100.0, '2026-02': 100.0, '2026-03': 100.0}
    assert demand(build_clean_engine_for_session(restored[active], {})) == live
