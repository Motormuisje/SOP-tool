"""The check on the real page when the network does not cooperate, and what the planner types.

Test-gap review of 2026-11-21, each on the real page
with the real server:

* an apply the server stored but whose answer never reached the page is
  reported as uncertain; trying again with the old check stores nothing
  else; the check opened again shows what holds;
* while the answer to a check is out, the check can be neither closed nor
  changed again, so no late answer can land in another check;
* a wrong value in the menu sends nothing at all;
* 'only this row' after summing a material leaves answers the reader takes
  (it used to keep the sum, which the reader then refused);
* a cell saved as it opened keeps its exact number (the menu shows six
  decimals);
* '1.234' and '1,234' read two ways (a factor 1,000): the menu says how it
  reads them and saving the same text again confirms it;
* the planner's texts are shown as text, never as markup;
* a new upload starts without the adjustments of the previous one.
"""

import json

import pytest
from playwright.sync_api import expect

from tests.browser.test_pw_upload_check_e2e import (  # noqa: F401 - fixtures
    TIMEOUT, check_page, choose, prepared,
)
from tests.browser.test_pw_wizard_aanpassen import (
    accept_name, active_session_id, first_plan_cell, material_row, open_check, server_session,
)


def committed_instance(page, prepared):
    accept_name(page)
    open_check(page, prepared)
    page.locator('#uploadCheckOk').click()
    expect(page.locator('#uploadCheckModal')).to_be_hidden(timeout=TIMEOUT * 1000)
    return active_session_id(prepared)


def open_menu_and_save(page, value, reason):
    first_plan_cell(page).click()
    expect(page.locator('#ucMenu')).to_be_visible()
    page.fill('#ucMenuValue', value)
    page.fill('#ucMenuReason', reason)
    page.locator('#ucMenu button[data-default]').click()


def test_a_stored_apply_whose_answer_is_lost_is_reported_as_uncertain(check_page, prepared):
    page = check_page
    session_id = committed_instance(page, prepared)
    page.locator('#openCheckBtn').click()
    expect(page.locator('#uploadCheckModal')).to_be_visible()
    open_menu_and_save(page, '77', 'antwoord kwijt')
    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('antwoord kwijt')
    statuses = []

    def store_then_drop(route):
        statuses.append(route.fetch().status)        # the server stores the change ...
        route.abort()                                # ... and the page never hears it

    page.route('**/api/upload/review/apply', store_then_drop)
    page.locator('#uploadCheckOk').click()

    expect(page.locator('#uploadCheckError')).to_contain_text('niet zeker', timeout=TIMEOUT * 1000)
    assert statuses == [200]
    assert page.evaluate('isBusy()') is False and page.evaluate('uploadCheck.busy') is False
    stored = server_session(prepared, session_id)['extract_files']['forecast_adjustments']
    assert [(i['value'], i['reason']) for i in stored['items']] == [(77.0, 'antwoord kwijt')]

    page.unroute('**/api/upload/review/apply')
    expect(page.locator('#uploadCheckOk')).to_be_enabled()
    page.locator('#uploadCheckOk').click()                 # again, with the check opened before

    expect(page.locator('#uploadCheckError')).to_contain_text('gewijzigd sinds deze controle',
                                                              timeout=TIMEOUT * 1000)
    page.locator('#uploadCheckCancel').click()
    expect(page.locator('#uploadCheckModal')).to_be_hidden()
    page.locator('#openCheckBtn').click()                  # what holds now
    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('antwoord kwijt')
    page.locator('#uploadCheckCancel').click()
    assert page.js_errors == []


def test_while_the_answer_to_a_check_is_out_it_can_be_neither_closed_nor_changed(check_page, prepared):
    page = check_page
    session_id = committed_instance(page, prepared)
    page.locator('#openCheckBtn').click()
    expect(page.locator('#uploadCheckModal')).to_be_visible()
    held = []

    def hold_rechecks(route):
        body = route.request.post_data_json or {}
        if body.get('forecast_adjustments'):
            held.append(route)
        else:
            route.continue_()

    page.route('**/api/upload/review', hold_rechecks)
    open_menu_and_save(page, '55', 'onderweg')
    page.wait_for_function('uploadCheck.busy === true')
    assert len(held) == 1

    page.locator('#uploadCheckCancel').click(force=True)   # ignored while the answer is out
    page.keyboard.press('Escape')
    second = page.evaluate("""() => { _ucAdjust({ kind: 'cell', row: 2, col: 3, value: 1, reason: 'tweede' });
                                      return uploadCheck.adjustments.items.map(i => i.reason); }""")
    page.evaluate('openInstanceCheck()')

    expect(page.locator('#uploadCheckModal')).to_be_visible()
    assert second == ['onderweg']
    assert page.evaluate('uploadCheck.review.session_id') == session_id
    held[0].continue_()
    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('onderweg', timeout=TIMEOUT * 1000)
    page.wait_for_function('uploadCheck.busy === false')
    page.unroute('**/api/upload/review')
    page.locator('#uploadCheckCancel').click()
    expect(page.locator('#uploadCheckModal')).to_be_hidden()


def test_a_wrong_value_in_the_menu_sends_no_request_at_all(check_page, prepared):
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    sent = []
    page.on('request', lambda request: sent.append(request.url) if '/api/upload' in request.url else None)
    first_plan_cell(page).click()

    for value, reason, message in (('veel', 'x', 'Geef een getal'), ('12kg', 'x', 'Geef een getal'),
                                   ('1,2,3', 'x', 'Geef een getal'), ('١٢', 'x', 'Geef een getal'),
                                   ('5', '', 'Geef een reden')):
        page.fill('#ucMenuValue', value)
        page.fill('#ucMenuReason', reason)
        page.locator('#ucMenu button[data-default]').click()
        expect(page.locator('#ucMenuError')).to_contain_text(message)
    page.wait_for_timeout(500)

    assert sent == []
    page.keyboard.press('Escape')
    page.locator('#uploadCheckCancel').click()


@pytest.mark.parametrize('typed, read_as, value', [('1.234', 'Gelezen als 1234', 1234.0),
                                                   ('1,234', 'Gelezen als 1,234', 1.234)])
def test_a_number_that_reads_two_ways_is_said_once_and_confirmed_by_saving_again(check_page, prepared,
                                                                                  typed, read_as, value):
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    sent = []
    page.on('request', lambda request: sent.append(request.url) if '/api/upload' in request.url else None)

    open_menu_and_save(page, typed, 'dubbelzinnig')
    expect(page.locator('#ucMenuError')).to_contain_text(read_as)
    page.wait_for_timeout(300)
    assert sent == []
    page.locator('#ucMenu button[data-default]').click()

    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('dubbelzinnig')
    assert page.evaluate('uploadCheck.adjustments.items[0].value') == pytest.approx(value)
    page.locator('#uploadCheckCancel').click()


def test_a_cell_saved_as_it_opened_keeps_its_exact_number(check_page, prepared):
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    cell = first_plan_cell(page)
    row, col = int(material_row(page).get_attribute('data-r')), int(cell.get_attribute('data-c'))
    exact = page.evaluate("""([row, col]) => {
        const grid = _ucShownGrid(uploadCheck.check);
        const line = _ucCellsOf(grid).get(row);
        line.set(col, [1234.56789012, 'n']);            // a number with more decimals than the menu shows
        return line.get(col)[0]; }""", [row, col])

    cell.click()
    assert page.input_value('#ucMenuValue') == '1.234,56789'
    page.fill('#ucMenuReason', 'bevestigd')
    page.locator('#ucMenu button[data-default]').click()

    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('bevestigd')
    assert page.evaluate('uploadCheck.adjustments.items[0].value') == exact
    page.locator('#uploadCheckCancel').click()


def test_only_this_row_after_summing_leaves_answers_the_reader_takes(check_page, prepared):
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    items = page.evaluate("""() => {
        _recheckUpload = async () => {};
        uploadCheck.adjustments = { version: 1, sheet: 'Blad1', file_sha256: null, items: [
            { kind: 'combine', code: 'M1', by: 'J', at: '2026-11-21T18:00:00' },
            { kind: 'combine', code: 'M2', by: 'J', at: '2026-11-21T18:00:00' },
            { kind: 'cell', row: 3, col: 1, value: 5, reason: 'eigen', by: 'J', at: '2026-11-21T18:00:00' },
            { kind: 'cell', row: 2, col: 1, value: 6, reason: 'ander', by: 'J', at: '2026-11-21T18:00:00' }] };
        _ucOnlyThisRow(3, [2, 3], 'M1');
        return uploadCheck.adjustments.items.map(i => [i.kind, i.row || null, i.code || null, i.reason || null]); }""")

    assert sorted(items, key=str) == sorted([['combine', None, 'M2', None], ['cell', 3, None, 'eigen'],
                                             ['ignore_row', 2, None, None]], key=str)


def test_only_this_row_through_the_menu_is_accepted_by_the_server(check_page, prepared, tmp_path):
    import openpyxl
    page = check_page
    accept_name(page)
    product, name, start = prepared['product'], prepared['product_name'], prepared['start']
    from tests.browser.test_pw_upload_check_e2e import add_months
    months = [add_months(start, i) for i in range(3)]
    path = tmp_path / 'forecast_twee_regels.xlsx'
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Blad1'
    ws.append(['Product Number Name'] + [f"{m[:4]}/M{m[5:]}" for m in months])
    ws.append([f'{product} - {name}', 10.0, 20.0, 30.0])
    ws.append([f'{product} - {name}', 1.0, 2.0, 3.0])
    wb.save(str(path))
    page.set_input_files('#multiBomFile', prepared['files']['bom'])
    page.set_input_files('#multiRoutingFile', prepared['files']['routing'])
    page.set_input_files('#multiStockFile', prepared['files']['stock'])
    page.set_input_files('#multiForecastFile', str(path))
    page.fill('#planningMonth', start)
    page.evaluate('uploadMultiFiles()')
    expect(page.locator('#uploadCheckModal')).to_be_visible()

    page.locator('#uploadCheckGrid tbody tr[data-r="2"] td.uc-g-rownum').click()
    page.locator('#ucMenu button', has_text='Optellen').click()
    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('regels opgeteld')
    page.locator('#uploadCheckGrid tbody tr[data-r="3"] td.uc-g-rownum').click()
    page.locator('#ucMenu button', has_text='Alleen deze regel telt').click()

    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('rij 2 telt niet mee')
    expect(page.locator('#uploadCheckAdjustList')).not_to_contain_text('regels opgeteld')
    expect(page.locator('[data-uc-refusal]')).to_have_count(0)
    page.locator('#uploadCheckCancel').click()
    assert page.js_errors == []


def test_the_planners_texts_are_shown_as_text(check_page, prepared):
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    page.evaluate("window.__geinjecteerd = 0")
    reason = '<img src=x onerror="window.__geinjecteerd=1"><b>vet</b>'
    open_menu_and_save(page, '12', reason)

    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('<img src=x onerror=')
    assert page.locator('#uploadCheckAdjustList img, #uploadCheckAdjustList b').count() == 0
    assert page.evaluate('window.__geinjecteerd') == 0
    page.locator('#uploadCheckCancel').click()


def test_a_new_upload_starts_without_the_adjustments_of_the_previous_one(check_page, prepared):
    page = check_page
    accept_name(page)
    open_check(page, prepared)
    open_menu_and_save(page, '12', 'eerste upload')
    expect(page.locator('#uploadCheckAdjustList')).to_contain_text('eerste upload')
    page.locator('#uploadCheckCancel').click()
    expect(page.locator('#uploadCheckModal')).to_be_hidden()

    page.evaluate('uploadMultiFiles()')

    expect(page.locator('#uploadCheckModal')).to_be_visible()
    assert page.evaluate('uploadCheck.adjustments') is None
    expect(page.locator('#uploadCheckAdjustList')).to_have_count(0)
    page.locator('#uploadCheckCancel').click()
