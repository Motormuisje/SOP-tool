"""Adjusting in the check, on the real page with the real server (docs/wizard-aanpassingen.md).

The planner corrects a volume cell and takes a row out in the check before
approving it; after the upload opens the check of the instance again
(Controle openen) and applies a change there; and gives a component another
unit (an IBC of 1,200 kg). Every step goes through the page's own buttons and
is checked on the server: what the page shows must be what is stored.
"""

import json
import re

import pytest
import requests
from playwright.sync_api import expect

from tests.browser.test_pw_upload_check_e2e import (  # noqa: F401 - fixtures
    TIMEOUT, check_page, choose, prepared,
)


def accept_name(page):
    """The page asks a name once for what the planner adjusts (as for comments)."""
    page.on('dialog', lambda dialog: dialog.accept('J. Planner') if dialog.type == 'prompt'
            else dialog.accept())


def open_check(page, prepared):
    choose(page, prepared)
    page.fill('#planningMonth', prepared['start'])
    page.evaluate('uploadMultiFiles()')
    expect(page.locator('#uploadCheckModal')).to_be_visible()
    expect(page.locator('#uploadCheckGrid')).to_be_visible()


def material_row(page):
    return page.locator('#uploadCheckGrid tbody tr.uc-r-planned').first


def first_plan_cell(page):
    """The first volume cell of the planned material that the plan reads."""
    return material_row(page).locator('td.uc-c-plan').first


def server_session(prepared, session_id):
    store = prepared['data_dir'] / 'sessions_store.json'
    return json.loads(store.read_text(encoding='utf-8'))['sessions'][session_id]


def active_session_id(prepared):
    return requests.get(prepared['base'] + '/api/sessions', timeout=TIMEOUT).json()['active_session_id']


def test_a_volume_corrected_in_the_check_is_what_the_instance_stores(check_page, prepared):
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    cell = first_plan_cell(page)
    column = cell.get_attribute('data-c')

    cell.click()
    expect(page.locator('#ucMenu')).to_be_visible()
    page.fill('#ucMenuValue', '1.234,5')
    page.fill('#ucMenuReason', 'januari volgens sales')
    page.locator('#ucMenu button[data-default]').click()

    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('1.234,5')
    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('januari volgens sales')
    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('J. Planner')
    adjusted = material_row(page).locator(f'td[data-c="{column}"]')
    expect(adjusted).to_have_class(re.compile('uc-m-adjusted'))
    expect(adjusted).to_contain_text('1.234,5')
    expect(page.locator('#uploadCheckOk')).to_be_enabled()

    page.locator('#uploadCheckOk').click()

    expect(page.locator('#uploadCheckModal')).to_be_hidden(timeout=TIMEOUT * 1000)
    stored = server_session(prepared, active_session_id(prepared))['extract_files']['forecast_adjustments']
    assert [(i['kind'], i['value'], i['reason'], i['by']) for i in stored['items']] == [
        ('cell', 1234.5, 'januari volgens sales', 'J. Planner')]
    assert page.js_errors == []


def test_a_row_taken_out_and_put_back_in_the_check(check_page, prepared):
    """The file has one material row: without it there is no forecast, which
    the check refuses (and says why). Undoing the adjustment brings it back."""
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    row = material_row(page)
    number = row.get_attribute('data-r')

    row.locator('td.uc-g-rownum').click()
    page.locator('#ucMenu button', has_text='Telt niet mee').click()

    expect(page.locator('#uploadCheckAdjustList')).to_contain_text(f'rij {number} telt niet mee')
    expect(page.locator('[data-uc-refusal]').first).to_contain_text('geen enkele materiaalregel')
    expect(page.locator('#uploadCheckOk')).to_be_disabled()

    page.locator('#uploadCheckAdjustList button', has_text='Ongedaan').click()

    expect(page.locator('#uploadCheckAdjustList')).to_have_count(0)
    expect(page.locator(f'#uploadCheckGrid tbody tr[data-r="{number}"] td.uc-g-role')).to_have_text('gepland')
    page.locator('#uploadCheckCancel').click()
    assert page.js_errors == []


def test_a_wrong_value_in_the_menu_is_said_there_and_nothing_is_sent(check_page, prepared):
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    digest = page.evaluate('uploadCheck.check.digest')

    first_plan_cell(page).click()
    page.fill('#ucMenuValue', 'veel')
    page.fill('#ucMenuReason', 'x')
    page.locator('#ucMenu button[data-default]').click()

    expect(page.locator('#ucMenuError')).to_have_text('Geef een getal, bijvoorbeeld 1.234,5.')
    page.fill('#ucMenuValue', '5')
    page.fill('#ucMenuReason', '')
    page.locator('#ucMenu button[data-default]').click()
    expect(page.locator('#ucMenuError')).to_have_text('Geef een reden voor de aanpassing.')
    page.keyboard.press('Escape')                       # closes the menu, not the check
    expect(page.locator('#ucMenu')).to_have_count(0)
    expect(page.locator('#uploadCheckModal')).to_be_visible()
    assert page.evaluate('uploadCheck.check.digest') == digest
    page.locator('#uploadCheckCancel').click()


def test_the_check_of_an_instance_opens_again_and_a_change_is_applied(check_page, prepared):
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    page.locator('#uploadCheckOk').click()
    expect(page.locator('#uploadCheckModal')).to_be_hidden(timeout=TIMEOUT * 1000)
    session_id = active_session_id(prepared)

    page.locator('#openCheckBtn').click()

    expect(page.locator('#uploadCheckModal')).to_be_visible()
    expect(page.locator('#uploadCheckTitle')).to_contain_text('Controle van de instantie')
    expect(page.locator('#uploadCheckOk')).to_have_text('Toepassen op deze instantie')
    expect(page.locator('#uploadCheckOk')).to_be_disabled()               # nothing changed yet
    expect(page.locator('#uploadCheckMonth')).to_be_disabled()
    first_plan_cell(page).click()
    page.fill('#ucMenuValue', '77')
    page.fill('#ucMenuReason', 'na overleg')
    page.locator('#ucMenu button[data-default]').click()
    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('77')
    expect(page.locator('#uploadCheckOk')).to_be_enabled()

    page.locator('#uploadCheckOk').click()

    expect(page.locator('#uploadCheckModal')).to_be_hidden(timeout=TIMEOUT * 1000)
    stored = server_session(prepared, session_id)['extract_files']['forecast_adjustments']
    assert [(i['value'], i['reason']) for i in stored['items']] == [(77.0, 'na overleg')]
    page.locator('#openCheckBtn').click()
    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('na overleg')
    page.locator('#uploadCheckCancel').click()
    expect(page.locator('#uploadCheckModal')).to_be_hidden()
    assert page.js_errors == []


def test_a_component_gets_another_unit_with_its_label(check_page, prepared):
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    component = page.evaluate("""() => {
        const rows = (uploadCheck.check.extracts.bom.reading || {}).rows || [];
        const read = rows.find(r => r.role === 'read' && r.component);
        return read ? read.component : null; }""")
    assert component

    page.fill('#uploadCheckUnitComponent', component)
    page.locator('#uploadCheckUnits button', has_text='Eenheid').last.click()
    page.select_option('#ucUnitKind', 'own')
    page.fill('#ucUnitDivisor', '1.200')
    page.fill('#ucUnitLabel', 'IBC van 1.200 kg')
    page.locator('#ucMenu button[data-default]').click()
    # '1.200' reads two ways (1200 in Dutch, 1.2 in English): said once, confirmed by saving again.
    expect(page.locator('#ucMenuError')).to_contain_text('Gelezen als deler 1200')
    page.locator('#ucMenu button[data-default]').click()

    decided = page.locator(f'#uploadCheckUnitDecided tr[data-component="{component}"]')
    expect(decided).to_contain_text('gedeeld door 1.200')
    expect(decided).to_contain_text('IBC van 1.200 kg')
    store = json.loads((prepared['data_dir'] / 'uom_overrides.json').read_text(encoding='utf-8'))
    assert store['overrides'][component] == pytest.approx(1 / 1200)
    assert store['notes'][component]['label'] == 'IBC van 1.200 kg'

    decided.locator('button', has_text='Intrekken').click()
    expect(page.locator(f'#uploadCheckUnitDecided tr[data-component="{component}"]')).to_have_count(0)
    store = json.loads((prepared['data_dir'] / 'uom_overrides.json').read_text(encoding='utf-8'))
    assert component not in store['overrides']
    page.locator('#uploadCheckCancel').click()
    assert page.js_errors == []


def test_only_this_row_keeps_the_material_the_planner_gave_that_row(check_page, prepared):
    """Row 3 was named M1; 'only this row' on it must keep that and ignore row 2
    (review: the selected row's own read_row used to be dropped)."""
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    items = page.evaluate("""() => {
        _recheckUpload = async () => {};                  // the server's answer is not the point here
        uploadCheck.adjustments = { version: 1, sheet: 'Blad1', file_sha256: null, items: [
            { kind: 'read_row', row: 3, code: 'M1', by: 'J. Planner', at: '2026-11-21T18:00:00' },
            { kind: 'cell', row: 2, col: 1, value: 5, reason: 'x', by: 'J. Planner', at: '2026-11-21T18:00:00' }] };
        _ucOnlyThisRow(3, [2, 3]);
        return uploadCheck.adjustments.items.map(i => [i.kind, i.row, i.code || null]); }""")

    assert sorted(items, key=str) == sorted([['read_row', 3, 'M1'], ['ignore_row', 2, None]], key=str)


def test_a_review_whose_answer_never_comes_leaves_the_page_usable(check_page, prepared):
    page = check_page
    open_check(page, prepared)
    page.locator('#uploadCheckOk').click()
    expect(page.locator('#uploadCheckModal')).to_be_hidden(timeout=TIMEOUT * 1000)
    page.route('**/api/upload/review', lambda route: None)        # taken, never answered
    page.evaluate('uploadCheck.uploadDeadlineMs = 800')

    page.locator('#openCheckBtn').click()

    expect(page.locator('#appNotice')).to_contain_text('De controle kon niet worden geopend', timeout=10000)
    assert page.evaluate('isBusy()') is False
    expect(page.locator('#uploadCheckModal')).to_be_hidden()


def test_D5_an_answer_whose_body_does_not_come_in_time_is_no_answer(check_page, prepared):
    page = check_page
    answer = page.evaluate("""async () => {
        const real = window.fetch;
        window.fetch = (url, opts) => Promise.resolve({ ok: true, status: 200,
            json: () => new Promise((resolve, reject) => opts.signal.addEventListener('abort',
                () => reject(new DOMException('aborted', 'AbortError')))) });
        try { return await _ucReviewPost('/api/upload/review', {}, 300); }
        finally { window.fetch = real; } }""")

    assert answer['ok'] is False and answer['failure']


def test_two_windows_on_one_instance_cannot_overwrite_each_other(check_page, prepared):
    """Window A applies; window B, opened on the same check before that, is
    told the instance changed and stores nothing (review: apply race)."""
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    page.locator('#uploadCheckOk').click()
    expect(page.locator('#uploadCheckModal')).to_be_hidden(timeout=TIMEOUT * 1000)
    session_id = active_session_id(prepared)
    other = page.context.new_page()
    other.on('dialog', lambda dialog: dialog.accept('B. Planner') if dialog.type == 'prompt' else dialog.accept())
    other.goto(prepared['base'], wait_until='networkidle')
    for window in (page, other):
        window.locator('#openCheckBtn').click()
        expect(window.locator('#uploadCheckModal')).to_be_visible()

    for window, value in ((page, '11'), (other, '22')):
        first_plan_cell(window).click()
        window.fill('#ucMenuValue', value)
        window.fill('#ucMenuReason', f'venster {value}')
        window.locator('#ucMenu button[data-default]').click()
        expect(window.locator('#uploadCheckOk')).to_be_enabled()
    page.locator('#uploadCheckOk').click()
    expect(page.locator('#uploadCheckModal')).to_be_hidden(timeout=TIMEOUT * 1000)
    other.locator('#uploadCheckOk').click()

    expect(other.locator('#uploadCheckError')).to_contain_text('gewijzigd sinds deze controle', timeout=TIMEOUT * 1000)
    stored = server_session(prepared, session_id)['extract_files']['forecast_adjustments']
    assert [i['value'] for i in stored['items']] == [11.0]
    other.close()


def test_a_forecast_the_reader_refuses_is_repaired_through_the_page(check_page, prepared, tmp_path):
    """Month headers the reader does not know ('okt-26'): refused. The planner
    names the header row and the month of every column by clicking, and the
    check accepts the file without it being changed."""
    import openpyxl
    from tests.browser.test_pw_upload_check_e2e import add_months
    start = prepared['start']
    months = [add_months(start, i) for i in range(3)]
    path = tmp_path / 'forecast_eigen_koppen.xlsx'
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Blad1'
    ws.append(['Artikel'] + [f'm{i + 1}' for i in range(3)])
    ws.append([f"{prepared['product']} - {prepared['product_name']}", 10.0, 20.0, 30.0])
    wb.save(str(path))
    page = check_page
    accept_name(page)
    page.set_input_files('#multiBomFile', prepared['files']['bom'])
    page.set_input_files('#multiRoutingFile', prepared['files']['routing'])
    page.set_input_files('#multiStockFile', prepared['files']['stock'])
    page.set_input_files('#multiForecastFile', str(path))
    page.fill('#planningMonth', start)
    page.evaluate('uploadMultiFiles()')
    expect(page.locator('#uploadCheckModal')).to_be_visible()
    expect(page.locator('[data-uc-refusal]').first).to_contain_text('Forecast niet ingelezen')
    expect(page.locator('#uploadCheckOk')).to_be_disabled()

    page.locator('#uploadCheckGrid tbody tr[data-r="1"] td.uc-g-rownum').click()
    page.locator('#ucMenu button', has_text='Dit is de kopregel').click()
    for col, month in zip((1, 2, 3), months):
        page.locator(f'#uploadCheckGrid thead th[data-c="{col}"]').first.click()
        page.fill('#ucMenuMonth', month)
        page.locator('#ucMenu button[data-default]').click()
        expect(page.locator('#uploadCheckAdjustList')).to_contain_text(f'{month}')

    expect(page.locator('#uploadCheckGrid tbody tr[data-r="2"] td.uc-g-role')).to_have_text('gepland')
    expect(page.locator('[data-uc-refusal]')).to_have_count(0)
    # Three months in the file, a longer horizon: the months without a forecast are acknowledged.
    expect(page.locator('#uploadCheckHint')).to_contain_text('maanden zonder forecast')
    page.locator('#uploadCheckAck').check()
    expect(page.locator('#uploadCheckOk')).to_be_enabled()
    page.locator('#uploadCheckOk').click()
    expect(page.locator('#uploadCheckModal')).to_be_hidden(timeout=TIMEOUT * 1000)
    stored = server_session(prepared, active_session_id(prepared))['extract_files']['forecast_adjustments']
    assert sorted(i['kind'] for i in stored['items']) == ['column_month', 'column_month', 'column_month', 'header_row']
    assert page.js_errors == []
