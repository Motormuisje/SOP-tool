"""The pop-up a planner approves before an upload becomes an instance.

The page sends the four extracts twice: as a preview (the server reads, stores
nothing and answers with a check) and, after the OK, as a commit that carries
the digest of the check that was on screen. These tests pin what the page does
with the server's answers, which the test serves itself; what the server
answers is pinned in tests/test_upload_check.py, and both together against a
real server in tests/browser/test_pw_upload_check_e2e.py.
"""

import copy
import json
import re

import pytest
from playwright.sync_api import expect

# Selector inventory (ui/templates/index.html):
# - #uploadCheckModal: the pop-up; display:flex while open.
# - #uploadCheckBody: its content, rebuilt for every check.
# - #uploadCheckLead: "Het plan begint in ..."; #uploadCheckMonth: the month input;
#   #uploadCheckMonthOrigin: where the proposed month came from.
# - #uploadCheckSheet: the sheet selector, present when there is a choice.
# - #uploadCheckAck: the tick for planning months without a forecast column.
# - #uploadCheckMonths / #uploadCheckNotPlanned / #uploadCheckFiles: the tables.
# - #uploadCheckOk / #uploadCheckCancel / #uploadCheckHint: the footer.
# - #uploadCheckError: an error of the last request, shown inside the pop-up.
# - [data-uc-refusal]: a reason the set cannot be stored.

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PERIODS = ["2026-10", "2026-11", "2026-12"]
SUMMARY_TEXT = "Forecast: 99 materialen, 36 maanden (2025-10 t/m 2028-09)."

CHECK = {
    "accepted": True,
    "refusals": [],
    "digest": "d" * 64,
    "files": [
        {"role": "bom", "filename": "bom.xlsx", "size": 1, "sha256": "a" * 64},
        {"role": "routing", "filename": "routing.xlsx", "size": 1, "sha256": "b" * 64},
        {"role": "stock", "filename": "stock.xlsx", "size": 1, "sha256": "c" * 64},
        {"role": "forecast", "filename": "forecast.xlsx", "size": 1, "sha256": "e" * 64},
    ],
    "forecast_sheet": None,
    "sheets": [{"name": "Blad1", "hidden": False, "table": True, "problem": "", "materials": 99,
                "months": 36, "first_period": "2025-10", "last_period": "2028-09"}],
    "counts": {"materials": 274, "bom_items": 336, "routing_items": 118, "machines": 24,
               "stock_materials": 1654},
    "planning": {"planning_month": "2026-10", "requested": True,
                 "master_planning_month": "2026-05", "months_actuals": 12, "months_forecast": 3,
                 "periods": PERIODS, "sources": PERIODS, "aligned": True, "uncovered": []},
    "forecast": {
        "summary": {"sheet": "Blad1", "header_row": 6, "material_column": "Product Number Name",
                    "sheet_chosen": False, "months": 36, "first_period": "2025-10",
                    "last_period": "2028-09", "materials": 99, "planned": 91, "unknown": 7,
                    "inactive": 1, "volume_total": 800000.2, "totals_skipped": 1,
                    "text": SUMMARY_TEXT},
        "months": [
            {"period": "2026-10", "source": "2026-10", "in_file": True,
             "total_file": 21000.4, "total_planned": 20900.0},
            {"period": "2026-11", "source": "2026-11", "in_file": True,
             "total_file": 19500.0, "total_planned": 19400.3},
            {"period": "2026-12", "source": "2026-12", "in_file": True,
             "total_file": 15000.0, "total_planned": 14900.0}],
        "not_planned": [
            {"code": "M-0001", "name": "Materiaal A <b>PO</b>", "reason": "unknown",
             "volume_plan": 1250.0, "volume_file": 2700.0},
            {"code": "M-0002", "name": "Materiaal B", "reason": "inactive",
             "volume_plan": 10.0, "volume_file": 20.0}],
        "not_planned_omitted": {"count": 0, "volume_plan": 0.0},
    },
    "warnings": [],
    "consistency": [],
    "replaces": [],
    "master": {"kind": "store", "label": "app-masterdata (v3)", "version": 3},
}


def check(**changes):
    """The standard check with top-level keys replaced; `planning`, `forecast`
    and `summary` take a dict of fields to change."""
    body = copy.deepcopy(CHECK)
    for key, value in changes.items():
        if key == "summary":
            body["forecast"]["summary"].update(value)
        elif key in ("planning", "forecast") and isinstance(value, dict):
            body[key].update(value)
        else:
            body[key] = value
    return body


def accepted(page, **changes):
    body = {
        "success": True, "session_id": page.server["session_id"], "filename": "bom.xlsx",
        "custom_name": "November", "planning_month": "2026-10", "months_actuals": 12,
        "months_forecast": 3, "warnings": [],
        "summary": {"materials": 274, "bom_items": 336, "machines": 24, "periods": 3,
                    "forecast": {"materials": 99, "first_period": "2025-10",
                                 "last_period": "2028-09", "text": SUMMARY_TEXT}},
    }
    body.update(changes)
    return body


class Upload:
    """Answers /api/upload from a list and keeps what the page sent.

    An answer is (status, body), or a function that is given the route (to
    drop the connection, for instance)."""

    def __init__(self, page, answers):
        self.sent = []
        self._answers = list(answers)
        page.route("**/api/upload", self._handle)

    def _handle(self, route):
        self.sent.append(_fields(route.request.post_data_buffer or b""))
        answer = self._answers.pop(0) if self._answers else (500, {"error": "onverwacht verzoek"})
        if callable(answer):
            answer(route)
            return
        status, body = answer
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


def _fields(raw):
    """The text fields and file names of a multipart body."""
    fields = {}
    for name, filename, value in re.findall(
            rb'name="([^"]+)"(?:; filename="([^"]*)")?\r\n(?:Content-Type: [^\r]*\r\n)?\r\n(.*?)\r\n--',
            raw, flags=re.S):
        fields[name.decode()] = filename.decode() if filename else value.decode()
    return fields


def choose_four_extracts(page):
    for field, name in (("multiBomFile", "bom.xlsx"), ("multiRoutingFile", "routing.xlsx"),
                        ("multiStockFile", "stock.xlsx"), ("multiForecastFile", "forecast.xlsx")):
        page.set_input_files(f"#{field}", {"name": name, "mimeType": XLSX, "buffer": b"-"})


def open_check(page, answers, month=None):
    """Choose the files, optionally type a planning month, press the upload button."""
    upload = Upload(page, answers)
    choose_four_extracts(page)
    if month is not None:
        page.fill("#planningMonth", month)
    page.evaluate("uploadMultiFiles()")
    return upload


def test_the_upload_opens_the_check_and_nothing_is_stored_yet(browser_page):
    page = browser_page
    upload = open_check(page, [(200, {"preview": check()})], month="2026-10")

    expect(page.locator("#uploadCheckModal")).to_be_visible()
    expect(page.locator("#uploadCheckLead")).to_have_text(
        "Het plan begint in oktober 2026 en loopt t/m december 2026 (3 maanden).")
    expect(page.locator("#uploadCheckForecast")).to_have_text(
        "99 materialen, 36 maanden (2025-10 t/m 2028-09), som van alle volumes 800.000.")
    expect(page.locator("#uploadCheckForecastFile")).to_have_text("Bestand: forecast.xlsx")
    expect(page.locator("#uploadCheckBody")).to_contain_text(
        "In het plan: 91 materialen. Niet in het plan: 8 (7 niet in de masterdata, 1 inactief).")
    expect(page.locator("#uploadCheckBody")).to_contain_text(
        "Gelezen van blad 'Blad1', kopregel in rij 6, kolom 'Product Number Name'.")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    expect(page.locator("#uploadCheckHint")).to_have_text("")
    assert len(upload.sent) == 1
    sent = upload.sent[0]
    assert sent["preview"] == "1" and "approved" not in sent
    assert (sent["bom_file"], sent["routing_file"], sent["stock_file"], sent["forecast_file"]) == (
        "bom.xlsx", "routing.xlsx", "stock.xlsx", "forecast.xlsx")
    assert sent["planning_month"] == "2026-10"
    assert page.js_errors == []


def test_the_month_table_holds_the_file_total_and_the_planned_total_per_planning_month(browser_page):
    page = browser_page
    open_check(page, [(200, {"preview": check()})], month="2026-10")

    rows = page.locator("#uploadCheckMonths tr")
    expect(rows.nth(0)).to_have_text(re.compile(r"Planningsmaand\s*2026-10\s*2026-11\s*2026-12"))
    expect(rows.nth(1)).to_have_text(re.compile(r"Som in het bestand\s*21\.000\s*19\.500\s*15\.000"))
    expect(rows.nth(2)).to_have_text(re.compile(r"Waarvan gepland\s*20\.900\s*19\.400\s*14\.900"))
    expect(rows).to_have_count(3)          # no "reads column" row while every month reads its own


def test_what_is_not_planned_is_listed_with_reason_and_volume_as_text(browser_page):
    page = browser_page
    open_check(page, [(200, {"preview": check()})], month="2026-10")

    page.locator("#uploadCheckBody details summary").click()

    rows = page.locator("#uploadCheckNotPlanned tbody tr")
    expect(rows).to_have_count(2)
    # A name from the workbook is shown as text, never as markup.
    expect(rows.nth(0)).to_have_text(re.compile(
        r"M-0001\s*Materiaal A <b>PO</b>\s*niet in de masterdata\s*1\.250\s*2\.700"))
    expect(rows.nth(1)).to_have_text(re.compile(r"M-0002\s*Materiaal B\s*inactief in de masterdata\s*10\s*20"))
    assert page.locator("#uploadCheckNotPlanned b").count() == 0


def test_ok_sends_the_digest_that_was_on_screen_and_the_upload_is_finished(browser_page):
    page = browser_page
    upload = open_check(page, [(200, {"preview": check()}), (200, accepted(page))],
                        month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert len(upload.sent) == 2
    commit = upload.sent[1]
    assert commit["approved"] == "d" * 64 and "preview" not in commit
    assert commit["planning_month"] == "2026-10"
    assert (commit["bom_file"], commit["forecast_file"]) == ("bom.xlsx", "forecast.xlsx")
    stats = page.locator("#fileStats")
    expect(stats).to_have_text(
        "274 materials | 336 BOM | 24 machines | forecast: 99 materialen, 2025-10 t/m 2028-09")
    expect(page.locator("#fileName")).to_have_text("November")
    expect(page.locator("#appNotice")).to_contain_text("Actieve instantie: November. Forecast: 99")
    expect(page.locator("#planningMonth")).to_have_value("2026-10")
    # The file inputs are emptied once the instance exists.
    assert page.evaluate("document.getElementById('multiForecastFile').files.length") == 0
    assert page.js_errors == []


def _files_still_chosen(page):
    return page.evaluate(
        "['multiBomFile','multiRoutingFile','multiStockFile','multiForecastFile']"
        ".map(id => document.getElementById(id).files.length)")


def test_cancel_closes_the_check_and_sends_nothing_more(browser_page):
    page = browser_page
    upload = open_check(page, [(200, {"preview": check()})], month="2026-10")
    expect(page.locator("#uploadCheckModal")).to_be_visible()
    banner_before = page.locator("#fileName").inner_text()

    page.locator("#uploadCheckCancel").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_contain_text("Upload geannuleerd. Er is niets opgeslagen.")
    assert len(upload.sent) == 1
    assert page.locator("#fileName").inner_text() == banner_before
    assert _files_still_chosen(page) == [1, 1, 1, 1]       # ready to try again
    assert page.js_errors == []


def test_escape_cancels_like_the_button(browser_page):
    page = browser_page
    upload = open_check(page, [(200, {"preview": check()})], month="2026-10")
    expect(page.locator("#uploadCheckModal")).to_be_visible()

    page.keyboard.press("Escape")

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert len(upload.sent) == 1


def test_a_click_next_to_the_pop_up_does_not_close_it(browser_page):
    """Approving or cancelling is a decision; a stray click is neither."""
    page = browser_page
    open_check(page, [(200, {"preview": check()})], month="2026-10")
    expect(page.locator("#uploadCheckModal")).to_be_visible()

    page.mouse.click(5, 5)

    expect(page.locator("#uploadCheckModal")).to_be_visible()


def test_the_keyboard_stays_in_the_pop_up_and_does_not_reach_the_page_underneath(browser_page):
    """The upload button is still focused underneath when the pop-up opens.
    Enter must not press it again, Tab must not walk out to the page, and the
    undo shortcut must not revert a plan edit behind the pop-up."""
    page = browser_page
    undone = []
    page.route("**/api/undo", lambda route: (undone.append(1), route.fulfill(
        status=200, content_type="application/json", body="{}")))
    upload = Upload(page, [(200, {"preview": check()})])
    choose_four_extracts(page)
    page.fill("#planningMonth", "2026-10")
    page.evaluate("document.querySelector('button[onclick=\"uploadMultiFiles()\"]').focus()")
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckModal")).to_be_visible()

    assert page.evaluate("document.activeElement.id") == "uploadCheckDialog"
    page.keyboard.press("Enter")
    page.keyboard.press("Control+z")
    page.evaluate("uploadMultiFiles()")          # the button itself, pressed again

    inside = "document.getElementById('uploadCheckDialog').contains(document.activeElement)"
    for _ in range(12):                          # more stops than the pop-up has
        page.keyboard.press("Tab")
        assert page.evaluate(inside)
    for _ in range(12):
        page.keyboard.press("Shift+Tab")
        assert page.evaluate(inside)
    expect(page.locator("#uploadCheckModal")).to_be_visible()
    assert len(upload.sent) == 1 and undone == []
    assert page.js_errors == []


def test_a_chosen_sheet_that_is_gone_is_not_shown_as_another_sheet(browser_page):
    """The selector must not display its first option as if it were chosen:
    picking that same option would then send nothing, and the planner is stuck."""
    page = browser_page
    sheets = [
        {"name": "Sheet1", "hidden": False, "table": True, "problem": "", "materials": 99,
         "months": 36, "first_period": "2025-10", "last_period": "2028-09"},
        {"name": "Sheet2", "hidden": False, "table": True, "problem": "", "materials": 9,
         "months": 23, "first_period": "2026-08", "last_period": "2028-06"}]
    ambiguous = {"accepted": False, "digest": "r" * 64, "files": CHECK["files"], "sheets": sheets,
                 "refusals": ["Forecast niet ingelezen. Meer dan één blad bevat een forecasttabel."],
                 "forecast_sheet": None, "warnings": [], "replaces": [], "master": CHECK["master"]}
    gone = dict(ambiguous, digest="g" * 64, forecast_sheet="Sheet2", refusals=[
        "Forecast niet ingelezen. Het gekozen blad 'Sheet2' staat niet in het forecastbestand."],
        sheets=sheets[:1] + [dict(sheets[1], name="Sheet3")])
    upload = open_check(page, [(200, {"preview": ambiguous}), (200, {"preview": gone}),
                               (200, {"preview": check(digest="s" * 64, forecast_sheet="Sheet1",
                                                        sheets=gone["sheets"])})], month="2026-10")
    page.locator("#uploadCheckSheet").select_option("Sheet2")
    expect(page.locator("[data-uc-refusal]")).to_contain_text("staat niet in het forecastbestand")

    select = page.locator("#uploadCheckSheet")
    expect(select).to_have_value("")
    expect(select.locator("option")).to_have_count(3)      # the placeholder and the two sheets

    select.select_option("Sheet1")

    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    assert upload.sent[2]["forecast_sheet"] == "Sheet1"
    assert page.js_errors == []


def test_the_month_changed_in_the_pop_up_gets_its_own_check_and_its_own_digest(browser_page):
    page = browser_page
    november = check(digest="n" * 64, planning={
        "planning_month": "2026-11", "periods": ["2026-11", "2026-12", "2027-01"],
        "sources": ["2026-11", "2026-12", "2027-01"]})
    upload = open_check(page, [(200, {"preview": check()}), (200, {"preview": november}),
                               (200, accepted(page, planning_month="2026-11"))], month="2026-10")
    expect(page.locator("#uploadCheckLead")).to_contain_text("oktober 2026")

    page.fill("#uploadCheckMonth", "2026-11")
    page.dispatch_event("#uploadCheckMonth", "change")

    expect(page.locator("#uploadCheckLead")).to_have_text(
        "Het plan begint in november 2026 en loopt t/m januari 2027 (3 maanden).")
    expect(page.locator("#uploadCheckMonthOrigin")).to_have_text("Hier gekozen.")
    assert upload.sent[1]["preview"] == "1" and upload.sent[1]["planning_month"] == "2026-11"

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert upload.sent[2]["approved"] == "n" * 64
    assert upload.sent[2]["planning_month"] == "2026-11"
    expect(page.locator("#planningMonth")).to_have_value("2026-11")
    assert page.js_errors == []


def test_the_pop_up_says_where_the_planning_month_came_from(browser_page):
    """The month is not in the forecast file. A planner once got a plan that
    started months early because the month on the page was the one of the
    instance that had been open; nothing showed it."""
    page = browser_page
    origin = page.locator("#uploadCheckMonthOrigin")

    # Already on the page (the opened instance filled it in): not typed for this upload.
    assert page.input_value("#planningMonth") != ""
    upload = open_check(page, [(200, {"preview": check()})])
    expect(origin).to_have_text(
        "Stond al ingevuld op de pagina, bijvoorbeeld van de instantie die open stond.")
    assert upload.sent[0]["planning_month"] == page.input_value("#planningMonth")
    page.locator("#uploadCheckCancel").click()
    page.unroute("**/api/upload")

    # Typed by the planner.
    open_check(page, [(200, {"preview": check()})], month="2026-10")
    expect(origin).to_have_text("Zelf ingevuld.")
    page.locator("#uploadCheckCancel").click()
    page.unroute("**/api/upload")

    # Left empty: the server proposes the month of the master data.
    proposal = check(planning={"requested": False, "planning_month": "2026-05",
                               "periods": ["2026-05", "2026-06", "2026-07"],
                               "sources": ["2026-05", "2026-06", "2026-07"]})
    page.evaluate("document.getElementById('planningMonth').value = ''")
    upload = open_check(page, [(200, {"preview": proposal})])
    expect(origin).to_have_text("Voorstel uit de masterdata; er was geen maand ingevuld.")
    expect(page.locator("#uploadCheckLead")).to_contain_text("Het plan begint in mei 2026")
    assert "planning_month" not in upload.sent[0]
    assert page.js_errors == []


def test_the_master_datas_own_proposal_is_shown_next_to_another_month(browser_page):
    page = browser_page
    open_check(page, [(200, {"preview": check()})], month="2026-10")

    expect(page.locator("#uploadCheckBody")).to_contain_text("De masterdata stelt mei 2026 voor.")
    expect(page.locator("#uploadCheckBody")).to_contain_text(
        "Het forecastbestand loopt van oktober 2025 t/m september 2028.")


def test_a_check_that_refuses_shows_why_and_cannot_be_approved(browser_page):
    page = browser_page
    refusal = ("Materiaal M-0001 staat meer dan eens in het forecastbestand met verschillende "
               "volumes (rijen 7, 12). Laat per materiaal één regel staan.")
    upload = open_check(page, [(200, {"preview": check(accepted=False, refusals=[refusal])})],
                        month="2026-10")

    expect(page.locator("[data-uc-refusal]")).to_have_text(refusal)
    expect(page.locator("#uploadCheckOk")).to_be_disabled()
    expect(page.locator("#uploadCheckHint")).to_have_text(
        "Deze upload kan niet worden opgeslagen: zie de melding bovenaan.")

    page.evaluate("confirmUploadCheck()")         # also when the button is bypassed

    assert len(upload.sent) == 1
    expect(page.locator("#uploadCheckModal")).to_be_visible()
    assert page.js_errors == []


def test_a_workbook_the_reader_refused_offers_its_sheets_and_sends_the_choice(browser_page):
    page = browser_page
    sheets = [
        {"name": "Sheet1", "hidden": False, "table": True, "problem": "", "materials": 99,
         "months": 36, "first_period": "2025-10", "last_period": "2028-09"},
        {"name": "Sheet 2 <x>", "hidden": True, "table": True, "problem": "", "materials": 9,
         "months": 23, "first_period": "2026-08", "last_period": "2028-06"},
        {"name": "Notities", "hidden": False, "table": False, "problem": ""}]
    refused = {"accepted": False, "digest": "r" * 64, "files": CHECK["files"],
               "refusals": ["Forecast niet ingelezen. Meer dan één blad bevat een forecasttabel "
                            "('Sheet1', 'Sheet 2 <x>') en geen ervan heet 'Blad1'."],
               "forecast_sheet": None, "sheets": sheets, "warnings": [], "replaces": [],
               "master": CHECK["master"]}
    chosen = check(digest="s" * 64, forecast_sheet="Sheet 2 <x>", sheets=sheets,
                   summary={"sheet": "Sheet 2 <x>", "sheet_chosen": True})
    upload = open_check(page, [(200, {"preview": refused}), (200, {"preview": chosen}),
                               (200, accepted(page))], month="2026-10")

    select = page.locator("#uploadCheckSheet")
    expect(page.locator("[data-uc-refusal]")).to_contain_text("Meer dan één blad bevat een forecasttabel")
    expect(select.locator("option")).to_have_text([
        "- kies een blad -", "Sheet1 (99 materialen, 2025-10 t/m 2028-09)",
        "Sheet 2 <x> (9 materialen, 2026-08 t/m 2028-06, verborgen)"])
    expect(page.locator("#uploadCheckOk")).to_be_disabled()

    select.select_option("Sheet 2 <x>")

    expect(page.locator("#uploadCheckBody")).to_contain_text(
        "Gelezen van blad 'Sheet 2 <x>', kopregel in rij 6, kolom 'Product Number Name' "
        "(blad door jou gekozen).")
    assert upload.sent[1]["preview"] == "1" and upload.sent[1]["forecast_sheet"] == "Sheet 2 <x>"
    expect(page.locator("#uploadCheckSheet")).to_have_value("Sheet 2 <x>")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert upload.sent[2]["approved"] == "s" * 64
    assert upload.sent[2]["forecast_sheet"] == "Sheet 2 <x>"
    assert page.js_errors == []


def test_a_second_table_on_another_sheet_is_shown_although_blad1_was_read(browser_page):
    page = browser_page
    sheets = CHECK["sheets"] + [{"name": "Blad2", "hidden": False, "table": True, "problem": "",
                                 "materials": 9, "months": 23, "first_period": "2026-08",
                                 "last_period": "2028-06"}]
    upload = open_check(page, [(200, {"preview": check(sheets=sheets)})], month="2026-10")

    expect(page.locator("#uploadCheckSheet")).to_have_value("Blad1")
    expect(page.locator("#uploadCheckSheet option")).to_have_count(2)
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    assert "forecast_sheet" not in upload.sent[0]


def test_one_sheet_with_a_table_is_no_choice(browser_page):
    page = browser_page
    open_check(page, [(200, {"preview": check()})], month="2026-10")

    expect(page.locator("#uploadCheckLead")).to_be_visible()
    assert page.locator("#uploadCheckSheet").count() == 0


def test_planning_months_without_a_forecast_column_have_to_be_acknowledged(browser_page):
    page = browser_page
    short = check(
        planning={"uncovered": ["2026-12"]},
        forecast={"months": CHECK["forecast"]["months"][:2] + [
            {"period": "2026-12", "source": "2026-12", "in_file": False,
             "total_file": 0.0, "total_planned": 0.0}]})
    upload = open_check(page, [(200, {"preview": short}), (200, accepted(page))],
                        month="2026-10")

    expect(page.locator("#uploadCheckBody")).to_contain_text(
        "1 planningsmaand heeft geen kolom in het forecastbestand (2026-12). "
        "Die maanden rekenen met forecast 0.")
    expect(page.locator("#uploadCheckMonths tr").nth(1)).to_have_text(
        re.compile(r"Som in het bestand\s*21\.000\s*19\.500\s*geen kolom"))
    expect(page.locator("#uploadCheckOk")).to_be_disabled()
    expect(page.locator("#uploadCheckHint")).to_have_text(
        "Vink eerst aan dat de maanden zonder forecast bekend zijn.")
    page.evaluate("confirmUploadCheck()")
    assert len(upload.sent) == 1

    page.locator("#uploadCheckAck").check()

    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    expect(page.locator("#uploadCheckHint")).to_have_text("")
    page.locator("#uploadCheckOk").click()
    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert upload.sent[1]["approved"] == "d" * 64


def test_reading_by_column_position_shows_which_column_every_month_reads(browser_page):
    """Month alignment switched off in the master data: a planning month reads
    another month's column. The totals alone would look plausible."""
    page = browser_page
    shifted = check(
        planning={"aligned": False, "sources": ["2026-11", "2026-12", "2027-01"]},
        forecast={"months": [
            {"period": "2026-10", "source": "2026-11", "in_file": True,
             "total_file": 19500.0, "total_planned": 19400.3},
            {"period": "2026-11", "source": "2026-12", "in_file": True,
             "total_file": 15000.0, "total_planned": 14900.0},
            {"period": "2026-12", "source": "2027-01", "in_file": True,
             "total_file": 18000.0, "total_planned": 17900.0}]})
    open_check(page, [(200, {"preview": shifted})], month="2026-10")

    expect(page.locator("#uploadCheckBody")).to_contain_text(
        "De forecast wordt op kolompositie gelezen")
    rows = page.locator("#uploadCheckMonths tr")
    expect(rows).to_have_count(4)
    expect(rows.nth(1)).to_have_text(re.compile(r"Leest kolom\s*2026-11\s*2026-12\s*2027-01"))


def test_a_commit_that_is_no_longer_what_was_approved_shows_the_new_check(browser_page):
    page = browser_page
    fresh = check(digest="f" * 64, summary={"materials": 98})
    changed = {"error": "De bestanden, de planningsmaand of de masterdata zijn gewijzigd sinds de "
                        "controle. Er is niets opgeslagen; controleer opnieuw.",
               "error_kind": "preview_changed", "preview": fresh}
    upload = open_check(page, [(200, {"preview": check()}), (409, changed),
                               (200, accepted(page))], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text("gewijzigd sinds de controle")
    expect(page.locator("#uploadCheckModal")).to_be_visible()
    expect(page.locator("#uploadCheckForecast")).to_contain_text("98 materialen")
    assert upload.sent[1]["approved"] == "d" * 64
    assert len(upload.sent) == 2          # the new check is not approved on the planner's behalf

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert upload.sent[2]["approved"] == "f" * 64
    assert page.js_errors == []


def test_a_refused_commit_keeps_the_pop_up_open_with_the_reason(browser_page):
    page = browser_page
    upload = open_check(page, [(200, {"preview": check()}),
                               (400, {"error": "De upload is mislukt (schijf vol)."})],
                        month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_have_text("De upload is mislukt (schijf vol).")
    expect(page.locator("#uploadCheckModal")).to_be_visible()
    expect(page.locator("#uploadCheckLead")).to_be_visible()      # the check is still there
    assert len(upload.sent) == 2


def test_the_load_warnings_and_the_master_data_findings_are_shown(browser_page):
    page = browser_page
    noted = check(
        warnings=[{"source": "Forecast", "message": "3 volumecel(len) bevatten geen getal."}],
        consistency=[{"material": "150000543", "material_name": "Grondstof", "issue": "missing",
                      "referenced_in": ["BOM"]}])
    open_check(page, [(200, {"preview": noted})], month="2026-10")

    body = page.locator("#uploadCheckBody")
    expect(body).to_contain_text("Forecast: 3 volumecel(len) bevatten geen getal.")
    expect(body).to_contain_text(
        "BOM en forecast verwijzen naar 1 materiaal dat niet actief in de masterdata staan.")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()      # shown, not refused


def test_a_request_the_server_cannot_read_stays_an_upload_error_without_pop_up(browser_page):
    page = browser_page
    error = 'Wrong file for BOM field: "x.xlsx" does not look like a BOM file.'
    upload = open_check(page, [(400, {"error": error})], month="2026-10")

    expect(page.locator("#uploadErrorMsg")).to_have_text(error)
    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert len(upload.sent) == 1 and _files_still_chosen(page) == [1, 1, 1, 1]


def test_a_server_that_does_not_know_the_check_is_named_as_such(browser_page):
    """An older server ignores the preview flag and stores the upload at once.
    The page cannot undo that; it says that there was no check."""
    page = browser_page
    upload = open_check(page, [(200, accepted(page))], month="2026-10")

    expect(page.locator("#appNotice")).to_contain_text(
        "De controle vooraf is overgeslagen: de server kent die niet.")
    expect(page.locator("#appNotice")).to_have_class(re.compile("notice-warning"))
    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#fileName")).to_have_text("November")
    assert len(upload.sent) == 1
    assert page.js_errors == []


def _uncalculated(session_id, **metadata):
    """What the server answers when the page switches to an instance that was
    uploaded and never calculated."""
    return {
        "active_session_id": session_id, "filename": "bom.xlsx", "custom_name": "November",
        "calculated": False, "restore_status": "cold", "parameters": {},
        "metadata": dict({"materials": 274, "bom_items": 336, "machines": 24}, **metadata),
        "pending_edits": {}, "value_aux_overrides": {}, "material_groups": [],
    }


class Server:
    """The server's side of a commit, as far as the page asks for it besides
    the upload itself: the id of a commit (POST /api/upload/commit), the last
    word on what became of one (POST /api/upload/commit/<id>/settle), the list
    of instances and a switch."""

    def __init__(self, page, answers, reachable=True):
        self.asked = []                  # the commit ids the page asked after
        self.given = []                  # the commit ids that were given out
        self.methods = set()
        self.gives_ids = True
        self.reachable = reachable       # whether the question after a commit is answered
        self.silent = False              # the question is taken and never answered
        self.hold_list = False           # the list of instances is taken and not answered yet
        self.active_is_new = True        # the instance the commit made is the active one
        self.held = []
        self._answers = list(answers)    # answered in turn; the last one repeats
        self._real = page.server["session_id"]
        self.stored = None               # the id of the instance the lost commit made
        page.route(re.compile(r".*/api/upload/commit$"), self._open)
        page.route(re.compile(r".*/api/upload/commit/[^/]+/settle$"), self._settle)
        page.route(re.compile(r".*/api/sessions$"), self._list)
        page.route("**/api/sessions/switch", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps(_uncalculated(self.stored or self._real, planning_month="2026-10"))))

    def _open(self, route):
        self.methods.add(route.request.method)
        if not self.gives_ids:
            route.abort()
            return
        self.given.append(f"kenmerk-{len(self.given) + 1:04d}")
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"commit_id": self.given[-1]}))

    def _settle(self, route):
        self.asked.append(route.request.url.rsplit("/", 2)[-2])
        self.methods.add(route.request.method)
        if self.silent:
            self.held.append(route)
            return
        if not self.reachable:
            route.abort()
            return
        answer = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        if answer.get("stored"):
            self.stored = answer["upload"]["session_id"]
        route.fulfill(status=200, content_type="application/json", body=json.dumps(answer))

    def _list(self, route):
        if self.hold_list:
            self.held.append(route)
            return
        self.answer_list(route)

    def answer_list(self, route):
        ids = [self._real] + ([self.stored] if self.stored else [])
        route.fulfill(status=200, content_type="application/json", body=json.dumps({
            "active_session_id": ids[-1] if self.active_is_new else self._real,
            "groups": {"2026-10": [{"id": i, "filename": "bom.xlsx", "custom_name": i,
                                    "planning_month": "2026-10"} for i in ids]}}))


NOT_STORED = {"stored": False, "upload": None, "active": False}
UNKNOWN = "Het is niet bekend of de upload is opgeslagen, want de server antwoordt nu niet."
RECOVERED = "De upload is opgeslagen, maar de bevestiging van de server ging verloren."
STALE = {"error": "De bestanden, de planningsmaand of de masterdata zijn gewijzigd sinds de "
                  "controle. Er is niets opgeslagen; controleer opnieuw.",
         "error_kind": "preview_changed"}
TWO_SHEETS = CHECK["sheets"] + [{"name": "Blad2", "hidden": False, "table": True, "problem": "",
                                 "materials": 9, "months": 23, "first_period": "2026-08",
                                 "last_period": "2028-06"}]


def stored(page, active=True, **changes):
    """The server's word that the commit made its instance: the answer of that
    commit again, without its warnings."""
    upload = accepted(page, session_id="nieuw", **changes)
    del upload["warnings"]
    return {"stored": True, "upload": upload, "active": active}


def drop(route):
    """The connection breaks: no answer at all."""
    route.abort()


def test_a_commit_carries_an_id_the_server_gave_out(browser_page):
    page = browser_page
    server = Server(page, [NOT_STORED])
    upload = open_check(page, [(200, {"preview": check()}), (200, accepted(page))], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    assert server.given == []                          # asked for when OK is pressed, not before

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert "commit_id" not in upload.sent[0]
    assert server.given == ["kenmerk-0001"] and upload.sent[1]["commit_id"] == "kenmerk-0001"
    assert server.asked == [] and server.methods == {"POST"}


def test_without_an_id_from_the_server_nothing_is_sent(browser_page):
    page = browser_page
    server = Server(page, [NOT_STORED])
    server.gives_ids = False
    upload = open_check(page, [(200, {"preview": check()}), (200, accepted(page))], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text(
        "De server gaf geen kenmerk voor deze bevestiging. Er is niets verstuurd")
    expect(page.locator("#uploadCheckMonth")).to_be_enabled()      # nothing is in doubt
    expect(page.locator("#uploadCheckUnknown")).to_have_count(0)
    assert len(upload.sent) == 1 and server.asked == []

    page.locator("#uploadCheckCancel").click()

    expect(page.locator("#appNotice")).to_have_text("Upload geannuleerd. Er is niets opgeslagen.")
    assert server.asked == []


def test_an_upload_whose_answer_was_lost_is_found_on_the_server_by_its_id(browser_page):
    """The server stored the upload and the connection broke before its answer
    arrived. The page must not say that nothing was stored and invite a second
    upload: it asks the server after this very commit and shows what it made,
    the way it shows an upload whose answer did arrive."""
    page = browser_page
    server = Server(page, [stored(page)])
    upload = open_check(page, [(200, {"preview": check()}), drop], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_contain_text("Actieve instantie: November.")
    expect(page.locator("#appNotice")).to_contain_text(RECOVERED)
    expect(page.locator("#appNotice")).to_have_class(re.compile("notice-warning"))
    expect(page.locator("#fileName")).to_have_text("November")
    expect(page.locator("#fileStats")).to_have_text(
        "274 materials | 336 BOM | 24 machines | forecast: 99 materialen, 2025-10 t/m 2028-09")
    expect(page.locator("#planningMonth")).to_have_value("2026-10")
    assert server.asked == [upload.sent[1]["commit_id"]] and server.methods == {"POST"}
    assert len(upload.sent) == 2
    assert _files_still_chosen(page) == [0, 0, 0, 0]       # stored: nothing left to send again
    assert page.js_errors == []


def test_a_lost_answer_brings_back_no_warning_they_were_seen_in_the_check(browser_page):
    """The planner saw every warning in the check and approved it. After the
    upload, also after an answer that was lost, the notice does not list
    them again: the planner starts from a clean slate."""
    page = browser_page
    Server(page, [stored(page)])
    noted = check(warnings=[{"source": "Upload", "message": "De naam lijkt geen forecastbestand."},
                            {"source": "Forecast", "message": "Maandkolom 2026-12 ontbreekt."}])
    open_check(page, [(200, {"preview": noted}), drop], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_contain_text(RECOVERED)
    expect(page.locator("#appNotice")).not_to_contain_text("Let op")
    expect(page.locator("#appNotice")).not_to_contain_text("Maandkolom 2026-12")


def test_an_upload_that_was_stored_while_another_instance_became_active_is_not_put_on_screen(
        browser_page):
    """The commit made its instance, but another one is the active one by now
    (another window). The page shows what the server works on: it names the
    new instance and leaves the banner alone."""
    page = browser_page
    server = Server(page, [stored(page, active=False)])
    server.active_is_new = False
    banner = page.locator("#fileName").inner_text()
    open_check(page, [(200, {"preview": check()}), drop], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_have_text(
        RECOVERED + " De instantie 'November' staat in de lijst; een andere instantie is "
                    "intussen de actieve.")
    expect(page.locator("#appNotice")).to_have_class(re.compile("notice-warning"))
    expect(page.locator("#fileName")).to_have_text(banner)
    assert _files_still_chosen(page) == [0, 0, 0, 0]
    assert page.js_errors == []


def test_an_answer_that_cannot_be_read_is_no_proof_that_nothing_was_stored(browser_page):
    """The server answers, but not with something the page can read (an error
    page, half an answer). The commit may have been stored all the same."""
    page = browser_page
    server = Server(page, [stored(page)])
    garbled = lambda route: route.fulfill(status=200, content_type="application/json", body="<html>")  # noqa: E731
    open_check(page, [(200, {"preview": check()}), garbled], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_contain_text(RECOVERED)
    assert len(server.asked) == 1


def test_an_error_of_the_server_is_no_proof_either(browser_page):
    page = browser_page
    server = Server(page, [NOT_STORED])
    open_check(page, [(200, {"preview": check()}), (500, {"error": "Interne fout"})],
               month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text("De upload is niet opgeslagen.")
    assert len(server.asked) == 1


def test_a_refusal_answers_for_one_request_and_the_server_is_asked_about_the_commit(browser_page):
    """A 4xx with a reason says that this request stored nothing. The request
    may have arrived twice, though, and the other one may have been stored:
    what became of the commit is asked by its id, also after a refusal."""
    page = browser_page
    server = Server(page, [NOT_STORED])
    upload = open_check(page, [(200, {"preview": check()}),
                               (400, {"error": "De upload is mislukt (schijf vol)."})],
                        month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_have_text("De upload is mislukt (schijf vol).")
    expect(page.locator("#uploadCheckMonth")).to_be_enabled()
    assert server.asked == [upload.sent[1]["commit_id"]]
    page.locator("#uploadCheckCancel").click()
    expect(page.locator("#appNotice")).to_have_text("Upload geannuleerd. Er is niets opgeslagen.")
    assert len(server.asked) == 1                      # it was settled: nothing left to ask


@pytest.mark.parametrize("refusal", [
    (400, {"error": "Geen masterdata beschikbaar."}),
    (409, {"error": "Deze bevestiging is niet (meer) geldig.", "error_kind": "commit_spent"}),
    (409, dict(STALE, preview=check(digest="f" * 64))),
])
def test_a_refusal_does_not_hide_an_instance_the_same_commit_made(browser_page, refusal):
    """The request arrived twice on the way. The first one was stored; the
    page got the answer to the second one, a refusal. Believed, it would say
    'nothing stored' next to an instance that exists."""
    page = browser_page
    server = Server(page, [stored(page)])
    upload = open_check(page, [(200, {"preview": check()}), refusal], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_contain_text(RECOVERED)
    expect(page.locator("#fileName")).to_have_text("November")
    assert server.asked == [upload.sent[1]["commit_id"]] and len(upload.sent) == 2


def test_a_refusal_followed_by_silence_leaves_the_outcome_unknown(browser_page):
    page = browser_page
    server = Server(page, [NOT_STORED], reachable=False)
    stale = dict(STALE, preview=check(digest="f" * 64, planning={"planning_month": "2026-12"}))
    open_check(page, [(200, {"preview": check()}), (409, stale)], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text("gewijzigd sinds de controle")
    expect(page.locator("#uploadCheckError")).to_contain_text(UNKNOWN)
    expect(page.locator("#uploadCheckMonth")).to_be_disabled()
    # The check on screen stays the one the commit was sent with.
    expect(page.locator("#uploadCheckLead")).to_contain_text("oktober 2026")
    assert len(server.asked) == 1


def test_a_commit_that_was_not_stored_is_followed_by_another_commit(browser_page):
    """Nothing was stored, and the server will not store that commit later
    either. The pop-up says so and stays as it was; OK sends a new commit."""
    page = browser_page
    server = Server(page, [NOT_STORED])
    upload = open_check(page, [(200, {"preview": check()}), drop, (200, accepted(page))],
                        month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text(
        "De upload is niet opgeslagen. Druk opnieuw op Akkoord om het nog eens te proberen.")
    expect(page.locator("#uploadCheckModal")).to_be_visible()
    expect(page.locator("#uploadCheckLead")).to_be_visible()       # the check still stands
    expect(page.locator("#uploadCheckMonth")).to_be_enabled()      # and nothing is in doubt
    expect(page.locator("#uploadCheckUnknown")).to_have_count(0)
    assert len(server.asked) == 1                                  # one answer, and it is final

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert upload.sent[2]["commit_id"] != upload.sent[1]["commit_id"]
    assert upload.sent[2]["approved"] == upload.sent[1]["approved"]
    assert len(server.asked) == 1                                  # nothing left to ask
    expect(page.locator("#appNotice")).to_contain_text("Actieve instantie: November.")
    expect(page.locator("#appNotice")).not_to_contain_text("ging verloren")
    assert page.js_errors == []


def test_cancelling_after_a_commit_that_was_not_stored_says_nothing_was_stored(browser_page):
    page = browser_page
    server = Server(page, [NOT_STORED])
    open_check(page, [(200, {"preview": check()}), drop], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    page.locator("#uploadCheckOk").click()
    expect(page.locator("#uploadCheckError")).to_contain_text("De upload is niet opgeslagen.")

    page.locator("#uploadCheckCancel").click()

    expect(page.locator("#appNotice")).to_have_text("Upload geannuleerd. Er is niets opgeslagen.")
    assert len(server.asked) == 1


def _commit_with_unknown_outcome(page, answers, preview=None):
    """OK is pressed, the commit gets no answer and the server cannot be asked."""
    server = Server(page, answers, reachable=False)
    upload = open_check(page, [(200, {"preview": preview or check()}), drop,
                               (200, accepted(page))], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    page.locator("#uploadCheckOk").click()
    expect(page.locator("#uploadCheckError")).to_contain_text(UNKNOWN)
    return server, upload


def test_while_the_outcome_is_unknown_the_inputs_of_the_check_stand_still(browser_page):
    """No answer to the commit and no answer to the question what became of
    it: the page does not know, and says that instead of 'nothing stored'.
    The check on screen may be what was stored, so its month and its sheet
    cannot be changed until the server has been asked."""
    page = browser_page
    server, upload = _commit_with_unknown_outcome(page, [NOT_STORED], check(sheets=TWO_SHEETS))

    expect(page.locator("#uploadCheckModal")).to_be_visible()
    expect(page.locator("#uploadCheckUnknown")).to_contain_text(
        "staan de planningsmaand en het blad vast")
    expect(page.locator("#uploadCheckMonth")).to_be_disabled()
    expect(page.locator("#uploadCheckSheet")).to_be_disabled()
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    # Not past the disabled controls either.
    page.evaluate("uploadCheckMonthChanged('2026-11'); uploadCheckSheetChanged('Blad2')")
    page.wait_for_timeout(300)
    assert len(upload.sent) == 2                       # no check for other inputs went out
    expect(page.locator("#uploadCheckLead")).to_contain_text("oktober 2026")
    assert server.asked == [upload.sent[1]["commit_id"]]


def test_ok_after_an_unknown_outcome_first_asks_and_then_sends_another_commit(browser_page):
    """The server is back and says that the first commit made no instance (and
    never will). Only then does the next commit go out, under another id."""
    page = browser_page
    server, upload = _commit_with_unknown_outcome(page, [NOT_STORED])
    first = upload.sent[1]["commit_id"]
    server.reachable = True

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert server.asked == [first, first]
    assert len(upload.sent) == 3
    assert server.given == [first, upload.sent[2]["commit_id"]] and upload.sent[2]["commit_id"] != first
    assert upload.sent[2]["approved"] == upload.sent[1]["approved"]
    assert upload.sent[2]["planning_month"] == "2026-10"
    expect(page.locator("#appNotice")).to_contain_text("Actieve instantie: November.")
    assert page.js_errors == []


def test_ok_after_an_unknown_outcome_finds_the_instance_the_first_commit_made(browser_page):
    """The first commit was stored after all. OK must not send a second one."""
    page = browser_page
    server, upload = _commit_with_unknown_outcome(page, [stored(page)])
    server.reachable = True

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_contain_text(RECOVERED)
    expect(page.locator("#fileName")).to_have_text("November")
    assert len(upload.sent) == 2                       # the preview and the one commit
    assert len(server.given) == 1                      # no id was asked for a second one
    assert _files_still_chosen(page) == [0, 0, 0, 0]


def test_ok_while_the_server_still_cannot_be_asked_sends_nothing(browser_page):
    page = browser_page
    server, upload = _commit_with_unknown_outcome(page, [NOT_STORED])

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckOk")).to_be_enabled()         # busy again, then back
    expect(page.locator("#uploadCheckError")).to_contain_text(UNKNOWN)
    expect(page.locator("#uploadCheckMonth")).to_be_disabled()
    assert len(server.asked) == 2 and len(upload.sent) == 2 and len(server.given) == 1


def test_cancelling_while_the_outcome_is_unknown_says_that_it_is_unknown(browser_page):
    page = browser_page
    server, _ = _commit_with_unknown_outcome(page, [NOT_STORED])

    page.locator("#uploadCheckCancel").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_contain_text(
        "Gesloten. Het is niet bekend of de upload is opgeslagen")
    expect(page.locator("#appNotice")).to_have_class(re.compile("notice-warning"))
    assert len(server.asked) == 2                      # Cancel asked once more


def test_cancelling_has_the_server_decide_that_the_commit_is_not_stored_later(browser_page):
    """Cancelled has to mean that nothing is stored afterwards either: the
    server is asked to decide about the commit that got no answer."""
    page = browser_page
    server, upload = _commit_with_unknown_outcome(page, [NOT_STORED])
    server.reachable = True

    page.locator("#uploadCheckCancel").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_have_text("Upload geannuleerd. Er is niets opgeslagen.")
    assert server.asked == [upload.sent[1]["commit_id"]] * 2
    assert _files_still_chosen(page) == [1, 1, 1, 1]


def test_cancelling_too_late_shows_the_instance_that_was_stored(browser_page):
    page = browser_page
    server, upload = _commit_with_unknown_outcome(page, [stored(page)])
    server.reachable = True

    page.locator("#uploadCheckCancel").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_contain_text(
        "Annuleren kwam te laat: de upload was al opgeslagen.")
    expect(page.locator("#appNotice")).to_have_class(re.compile("notice-warning"))
    expect(page.locator("#fileName")).to_have_text("November")
    assert len(upload.sent) == 2 and _files_still_chosen(page) == [0, 0, 0, 0]
    assert page.js_errors == []


def test_a_new_pop_up_starts_without_the_unknown_outcome_of_the_previous_one(browser_page):
    page = browser_page
    _commit_with_unknown_outcome(page, [NOT_STORED])
    expect(page.locator("#uploadCheckMonth")).to_be_disabled()
    page.locator("#uploadCheckCancel").click()
    expect(page.locator("#uploadCheckModal")).to_be_hidden()

    # The third answer of the upload stub is a success; a preview is needed here.
    page.unroute("**/api/upload")
    Upload(page, [(200, {"preview": check()})])
    page.evaluate("uploadMultiFiles()")

    expect(page.locator("#uploadCheckModal")).to_be_visible()
    expect(page.locator("#uploadCheckMonth")).to_be_enabled()
    expect(page.locator("#uploadCheckUnknown")).to_have_count(0)


def test_other_inputs_can_be_chosen_once_the_server_said_that_nothing_was_stored(browser_page):
    page = browser_page
    Server(page, [NOT_STORED])
    november = check(digest="n" * 64, planning={"planning_month": "2026-11"})
    upload = open_check(page, [(200, {"preview": check()}), drop, (200, {"preview": november}),
                               (200, accepted(page, planning_month="2026-11"))], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    page.locator("#uploadCheckOk").click()
    expect(page.locator("#uploadCheckError")).to_contain_text("De upload is niet opgeslagen.")

    page.fill("#uploadCheckMonth", "2026-11")
    page.dispatch_event("#uploadCheckMonth", "change")
    expect(page.locator("#uploadCheckLead")).to_contain_text("november 2026")
    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert upload.sent[3]["approved"] == "n" * 64
    assert upload.sent[3]["commit_id"] != upload.sent[1]["commit_id"]


def test_every_press_of_ok_is_a_commit_of_its_own(browser_page):
    """A refused commit is over. The next OK is another commit under another
    id, so no two requests the page sends ever carry the same one."""
    page = browser_page
    server = Server(page, [NOT_STORED])
    stale = dict(STALE, preview=check(digest="f" * 64))
    upload = open_check(page, [(200, {"preview": check()}), (409, stale), (200, accepted(page))],
                        month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    page.locator("#uploadCheckOk").click()
    expect(page.locator("#uploadCheckError")).to_contain_text("gewijzigd sinds de controle")
    expect(page.locator("#uploadCheckMonth")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert upload.sent[2]["approved"] == "f" * 64
    assert [upload.sent[1]["commit_id"], upload.sent[2]["commit_id"]] == server.given
    assert len(set(server.given)) == 2
    assert server.asked == [server.given[0]]           # the refused one was settled, the stored one not


def test_a_server_that_takes_the_question_and_stays_silent_does_not_hold_the_pop_up(browser_page):
    """The page stops waiting after a while. It then does not know what became
    of the commit, and OK and Cancel work again."""
    page = browser_page
    server = Server(page, [NOT_STORED])
    server.silent = True
    upload = open_check(page, [(200, {"preview": check()}), drop], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    page.evaluate("uploadCheck.settleDeadlineMs = 400")

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text(UNKNOWN)
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    expect(page.locator("#uploadCheckMonth")).to_be_disabled()
    assert len(upload.sent) == 2 and len(server.held) == 1

    server.silent = False
    page.locator("#uploadCheckCancel").click()

    expect(page.locator("#appNotice")).to_have_text("Upload geannuleerd. Er is niets opgeslagen.")


def test_a_commit_that_never_answers_is_given_up_and_asked_after(browser_page):
    """Giving up on the answer says nothing about what the server did with the
    files: the commit is asked after by its id."""
    page = browser_page
    server = Server(page, [stored(page)])
    held = []
    upload = open_check(page, [(200, {"preview": check()}), held.append], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    page.evaluate("uploadCheck.uploadDeadlineMs = 400")

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#appNotice")).to_contain_text(RECOVERED)
    assert len(held) == 1 and server.asked == [upload.sent[1]["commit_id"]]
    assert page.js_errors == []


def test_no_shortcut_reaches_the_page_while_it_takes_the_new_instance_in(browser_page):
    """The pop-up closes before the page is done with the new instance. Undo
    pressed in that moment would revert a plan edit of the instance that was
    open."""
    page = browser_page
    server = Server(page, [NOT_STORED])
    undone = []

    def undo(route):
        undone.append(route.request.method)
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"error": "niets om ongedaan te maken"}))

    page.route("**/api/undo", undo)
    page.keyboard.press("Control+z")
    page.wait_for_timeout(300)
    assert undone == ["POST"]                          # on this page the shortcut is live
    open_check(page, [(200, {"preview": check()}), (200, accepted(page))], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    server.hold_list = True

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    page.wait_for_timeout(200)
    assert len(server.held) == 1                       # the page is waiting for the list
    page.keyboard.press("Control+z")
    page.wait_for_timeout(300)
    assert undone == ["POST"]

    server.hold_list = False
    server.answer_list(server.held.pop())

    expect(page.locator("#appNotice")).to_contain_text("Actieve instantie: November.")
    page.keyboard.press("Control+z")
    page.wait_for_timeout(300)
    assert undone == ["POST", "POST"]                  # and live again afterwards

def _close_without_knowing_and_upload_again(page, answers):
    """Commit X gets no answer, the server cannot be asked, the pop-up is
    closed; then the planner uploads again and the new pop-up is open."""
    server, upload = _commit_with_unknown_outcome(page, answers)
    page.locator("#uploadCheckCancel").click()
    expect(page.locator("#appNotice")).to_contain_text(
        "Het is niet bekend of de upload is opgeslagen")
    page.unroute("**/api/upload")
    again = Upload(page, [(200, {"preview": check()}), (200, accepted(page))])
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    expect(page.locator("#uploadCheckMonth")).to_be_enabled()      # a new pop-up: nothing in doubt in it
    return server, upload.sent[1]["commit_id"], again


def test_a_commit_of_a_closed_pop_up_is_decided_before_the_next_one_goes_out(browser_page):
    """Commit X got no answer and its pop-up was closed without knowing what
    became of it. The planner uploads again. X is decided first: stored after
    the new commit, it would be a second instance of the same upload."""
    page = browser_page
    server, first, again = _close_without_knowing_and_upload_again(page, [NOT_STORED])
    server.reachable = True

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert server.asked == [first, first, first]       # after the commit, at Cancel, before the next commit
    assert again.sent[1]["commit_id"] == server.given[1] != first
    expect(page.locator("#appNotice")).to_contain_text("Actieve instantie: November.")
    assert page.js_errors == []


def test_the_next_commit_waits_when_the_earlier_one_was_stored_after_all(browser_page):
    """The planner is about to store the same files a second time. Told first,
    and asked again."""
    page = browser_page
    server, _first, again = _close_without_knowing_and_upload_again(
        page, [stored(page, custom_name="Eerste poging")])
    server.reachable = True

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text(
        "Een eerdere upload waarvan de uitkomst onbekend was, is toch opgeslagen als instantie "
        "'Eerste poging'")
    expect(page.locator("#uploadCheckModal")).to_be_visible()
    assert len(again.sent) == 1 and len(server.given) == 1         # nothing went out, no id was asked for

    page.locator("#uploadCheckOk").click()             # the planner wants this one as well

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert len(again.sent) == 2 and len(server.asked) == 3


def test_the_next_commit_does_not_go_out_while_the_earlier_one_cannot_be_decided(browser_page):
    page = browser_page
    server, _first, again = _close_without_knowing_and_upload_again(page, [NOT_STORED])

    page.locator("#uploadCheckOk").click()             # the server still cannot be asked

    expect(page.locator("#uploadCheckError")).to_contain_text(
        "De server antwoordt niet. Er is niets verstuurd")
    expect(page.locator("#uploadCheckMonth")).to_be_enabled()
    assert len(again.sent) == 1 and len(server.given) == 1 and len(server.asked) == 3


def test_a_list_of_instances_that_does_not_come_does_not_hold_the_pop_up(browser_page):
    """The earlier upload was stored after all and the page fetches the list
    of instances to show it. A list that never comes must not keep the pop-up
    busy: the notice is shown and OK and Cancel work."""
    page = browser_page
    server, _first, again = _close_without_knowing_and_upload_again(
        page, [stored(page, custom_name="Eerste poging")])
    server.reachable = True
    server.hold_list = True
    page.evaluate("uploadCheck.settleDeadlineMs = 400")

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text(
        "is toch opgeslagen als instantie 'Eerste poging'")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    assert len(again.sent) == 1 and len(server.held) >= 1


def test_a_file_that_can_no_longer_be_read_is_named_when_nothing_was_stored(browser_page):
    """The chosen file was changed or moved: the browser cannot send it again,
    so pressing OK once more will not help. The pop-up says which file."""
    page = browser_page
    Server(page, [NOT_STORED])
    open_check(page, [(200, {"preview": check()}), drop], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    # The browser can no longer read the chosen files.
    page.evaluate("""() => {
        for (const file of Object.values(uploadCheck.input.files)) {
            file.slice = () => ({ arrayBuffer: () => Promise.reject(new Error('NotReadableError')) });
        }
    }""")

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text(
        "De upload is niet opgeslagen: het bestand bom.xlsx is gewijzigd of verplaatst")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()


def test_a_file_that_does_not_answer_does_not_hold_the_pop_up(browser_page):
    """The file sits on a share that stopped answering: reading it never ends.
    The reading only refines a message, so the page stops waiting for it."""
    page = browser_page
    Server(page, [NOT_STORED])
    open_check(page, [(200, {"preview": check()}), drop], month="2026-10")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    page.evaluate("""() => {
        uploadCheck.fileProbeMs = 300;
        for (const file of Object.values(uploadCheck.input.files)) {
            file.slice = () => ({ arrayBuffer: () => new Promise(() => {}) });
        }
    }""")

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text(
        "De upload is niet opgeslagen. Druk opnieuw op Akkoord om het nog eens te proberen.")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()


def test_the_fields_of_an_instance_that_was_never_calculated_come_from_its_upload(browser_page):
    """An instance has no parameters until it is calculated. After a reload,
    or after a switch from another instance, the fields used to keep what they
    held, and the first calculation started in that month instead of the one
    approved at the upload."""
    page = browser_page
    page.route("**/api/sessions/switch", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(_uncalculated(
            "fresh", planning_month="2026-10", months_actuals=12, months_forecast=6))))
    assert page.input_value("#planningMonth") != "2026-10"      # the month of the open instance

    page.evaluate("switchSession('fresh')")

    expect(page.locator("#planningMonth")).to_have_value("2026-10")
    expect(page.locator("#monthsActuals")).to_have_value("12")
    expect(page.locator("#monthsForecast")).to_have_value("6")

    # What the planner types afterwards stays when the same instance is selected again.
    page.fill("#planningMonth", "2026-11")
    page.fill("#monthsForecast", "9")
    page.evaluate("switchSession('fresh')")

    expect(page.locator("#planningMonth")).to_have_value("2026-11")
    expect(page.locator("#monthsForecast")).to_have_value("9")
    assert page.js_errors == []


def test_an_instance_without_kept_parameters_leaves_the_fields_alone(browser_page):
    """Instances from before the parameters were kept: nothing to fill in, and
    a month that is no month ('Unknown') is not put into the field."""
    page = browser_page
    page.route("**/api/sessions/switch", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body=json.dumps(_uncalculated("old", planning_month="Unknown"))))
    before = [page.input_value(f"#{field}") for field in ("planningMonth", "monthsActuals",
                                                           "monthsForecast")]

    page.evaluate("switchSession('old')")

    expect(page.locator("#fileName")).to_have_text("November")
    assert [page.input_value(f"#{field}") for field in ("planningMonth", "monthsActuals",
                                                        "monthsForecast")] == before
    assert page.js_errors == []


def test_the_banner_of_an_instance_without_results_shows_the_summary_kept_with_it(browser_page):
    """Right after an upload the page switches to the new instance, which has
    no results yet. The banner is rebuilt from the instance's metadata: the
    forecast summary must be in it, or it is gone until the first calculation."""
    page = browser_page
    switched = {
        "active_session_id": "fresh", "filename": "bom.xlsx", "custom_name": "November",
        "calculated": False, "restore_status": "cold", "parameters": {},
        "metadata": {"materials": 274, "bom_items": 336, "machines": 24,
                     "forecast": {"materials": 99, "first_period": "2025-10",
                                  "last_period": "2028-09", "text": SUMMARY_TEXT}},
        "pending_edits": {}, "value_aux_overrides": {}, "material_groups": [],
    }
    page.route("**/api/sessions/switch", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(switched)))

    page.evaluate("switchSession('fresh')")

    stats = page.locator("#fileStats")
    expect(stats).to_have_text(
        "274 materials | 336 BOM | 24 machines | forecast: 99 materialen, 2025-10 t/m 2028-09")
    assert stats.get_attribute("title") == SUMMARY_TEXT


# ---------------------------------------------------------------------------
# The forecast sheet as it is in Excel, with the reading drawn over it
# ---------------------------------------------------------------------------

def _sheet(name, rows, last_row, last_col):
    return {"name": name, "hidden": False, "rows": rows, "last_row": last_row, "last_col": last_col,
            "cut_rows": False, "cut_cols": False, "hidden_rows": [], "hidden_cols": []}


BLAD1 = _sheet("Blad1", [
    [1, [[0, "Forecast export", "s"]]],
    [3, [[1, "Product Number Name", "s"], [2, "2026/M8", "s"], [3, "2026/M9", "s"],
         [4, "2026/M10", "s"], [5, "2026/M11", "s"], [6, "2026/M12", "s"]]],
    [4, [[1, "M-0001 - Materiaal A", "s"], [2, 1100, "n"], [3, 1200, "n"], [4, 1250, "n"],
         [5, 1300.5, "n"], [6, 1400, "n"]]],
    [5, [[1, "M-0003 - Materiaal C", "s"], [2, 10, "n"], [3, "veel", "s"], [4, 12, "n"],
         [5, 13, "n"], [6, 14, "n"]]],
    [6, [[1, "M-0002 - Materiaal B", "s"], [2, 1, "n"], [3, 2, "n"], [4, 3, "n"], [5, 4, "n"],
         [6, 5, "n"]]],
    [7, [[1, "Totaal", "s"], [2, 1111, "n"], [3, 1202, "n"], [4, 1265, "n"], [5, 1317.5, "n"],
         [6, 1419, "n"]]],
], 7, 7)

READING = {
    "sheet": "Blad1", "header_row": 3, "material_column": 1, "material_header": "Product Number Name",
    "columns": [{"col": 2, "period": "2026-08", "plan": [], "repeated": False},
                {"col": 3, "period": "2026-09", "plan": [], "repeated": False},
                {"col": 4, "period": "2026-10", "plan": ["2026-10"], "repeated": False},
                {"col": 5, "period": "2026-11", "plan": ["2026-11"], "repeated": False},
                {"col": 6, "period": "2026-12", "plan": ["2026-12"], "repeated": False}],
    "rows": [{"row": 3, "role": "header"},
             {"row": 4, "role": "planned", "code": "M-0001", "name": "Materiaal A"},
             {"row": 5, "role": "unknown", "code": "M-0003", "name": "Materiaal C"},
             {"row": 6, "role": "inactive", "code": "M-0002", "name": "Materiaal B"},
             {"row": 7, "role": "total"}],
    "marks": [[5, 3, "unreadable"]],
}

VIEW = {"grids": [BLAD1], "reading": READING}


def grid_row(page, row):
    return page.locator(f"#uploadCheckGrid tbody tr[data-r='{row}']")


def grid_cell(page, row, col):
    return grid_row(page, row).locator(f"td[data-c='{col}']")


def test_the_forecast_sheet_is_shown_with_what_every_row_and_column_was_taken_for(browser_page):
    page = browser_page
    open_check(page, [(200, {"preview": check(view=VIEW)})], month="2026-10")

    expect(page.locator("#uploadCheckGrid")).to_be_visible()
    letters = page.locator("#uploadCheckGrid thead tr").nth(0).locator("th[data-c]")
    expect(letters).to_have_text(["A", "B", "C", "D", "E", "F", "G"])
    meaning = page.locator("#uploadCheckGrid thead tr.uc-g-meaning th[data-c]")
    expect(meaning).to_have_text(["", "materiaal", "aug 26", "sep 26", "okt 26 ▸", "nov 26 ▸",
                                  "dec 26 ▸"])
    roles = {3: "kopregel", 4: "gepland", 5: "niet in masterdata", 6: "inactief", 7: "totaalregel"}
    for row, label in roles.items():
        expect(grid_row(page, row).locator("td.uc-g-role")).to_have_text(label)
    expect(grid_row(page, 1).locator("td.uc-g-role")).to_have_text("")
    expect(grid_row(page, 1)).to_have_class(re.compile("uc-r-above"))
    expect(grid_row(page, 4)).to_have_class(re.compile("uc-r-planned"))
    expect(grid_row(page, 7)).to_have_class(re.compile("uc-r-skip"))
    # A value as Excel shows it, and where it stands in the reading.
    expect(grid_cell(page, 4, 5)).to_have_text("1.300,5")
    expect(grid_cell(page, 4, 4)).to_have_class(re.compile("uc-c-plan"))
    expect(grid_cell(page, 4, 2)).to_have_class(re.compile("uc-c-month"))
    expect(grid_cell(page, 4, 0)).to_have_class(re.compile("uc-c-unread"))
    expect(grid_cell(page, 5, 3)).to_have_class(re.compile("uc-m-bad"))
    # Under the columns the plan reads: the planned total of that planning month.
    footer = page.locator("#uploadCheckGrid tfoot td[data-c]")
    expect(footer).to_have_text(["", "", "", "", "20.900", "19.400", "14.900"])
    expect(page.locator("#uploadCheckPlanColumns")).to_have_text(
        "Het plan (oktober 2026 t/m december 2026) leest kolom E t/m G van het blad (▸).")
    expect(page.locator("#uploadCheckLegend")).to_be_visible()
    expect(page.locator("#uploadCheckTabs .uc-tab")).to_have_text(["Blad1 · gelezen"])
    expect(page.locator("#uploadCheckReadSheet")).to_have_count(0)
    assert page.js_errors == []


def test_hovering_a_cell_says_how_it_was_read(browser_page):
    page = browser_page
    open_check(page, [(200, {"preview": check(view=VIEW)})], month="2026-10")
    info = page.locator("#uploadCheckCellInfo")
    expect(info).to_have_text("Ga met de muis over een cel om te zien hoe ze gelezen wordt.")

    grid_cell(page, 4, 4).hover()
    expect(info).to_have_text(
        "Cel E4: “1.250”. Materiaal M-0001 Materiaal A. Kolom E: oktober 2026 → "
        "planningsmaand oktober 2026. Gaat het plan in.")

    grid_cell(page, 5, 3).hover()
    expect(info).to_have_text(
        "Cel D5: “veel”. Materiaal M-0003 Materiaal C. Kolom D: september 2026, buiten het "
        "plan. Geen getal: als leeg gelezen. Niet in de masterdata: wordt niet gepland.")

    grid_cell(page, 6, 1).hover()
    expect(info).to_have_text(
        "Cel B6: “M-0002 - Materiaal B”. Materiaal M-0002 Materiaal B. "
        "Inactief in de masterdata: wordt niet gepland.")

    grid_cell(page, 7, 6).hover()
    expect(info).to_have_text("Cel G7: “1.419”. Totaalregel: overgeslagen.")

    grid_cell(page, 1, 0).hover()
    expect(info).to_have_text("Cel A1: “Forecast export”. Boven de kopregel: niet gelezen.")

    grid_cell(page, 3, 4).hover()
    expect(info).to_have_text("Cel E3: “2026/M10”. Kopregel: oktober 2026.")

    page.locator("#uploadCheckGrid thead tr").nth(0).locator("th[data-c='0']").hover()
    expect(info).to_have_text("Kolom A wordt niet gelezen.")

    page.locator("#uploadCheckGrid tfoot td[data-c='4']").hover()
    expect(info).to_have_text(
        "De som van de geplande materialen in kolom E: de forecast van planningsmaand oktober 2026.")
    assert page.js_errors == []


def test_reading_by_column_position_shows_the_planning_month_under_another_month(browser_page):
    page = browser_page
    shifted = copy.deepcopy(READING)
    for column in shifted["columns"]:
        column["plan"] = {"2026-11": ["2026-10"], "2026-12": ["2026-11"]}.get(column["period"], [])
    open_check(page, [(200, {"preview": check(view={"grids": [BLAD1], "reading": shifted})})],
               month="2026-10")

    meaning = page.locator("#uploadCheckGrid thead tr.uc-g-meaning th[data-c]")
    expect(meaning).to_have_text(["", "materiaal", "aug 26", "sep 26", "okt 26",
                                  "nov 26 ▸ okt 26", "dec 26 ▸ nov 26"])
    grid_cell(page, 4, 5).hover()
    expect(page.locator("#uploadCheckCellInfo")).to_contain_text(
        "Kolom F: november 2026 → planningsmaand oktober 2026.")


def test_the_other_sheets_are_tabs_and_a_sheet_with_a_table_can_be_read_instead(browser_page):
    page = browser_page
    blad2 = _sheet("Blad2", [[1, [[0, "Product Number Name", "s"], [1, "2026/M10", "s"]]],
                             [2, [[0, "M-0009 - Materiaal Z", "s"], [1, 5, "n"]]]], 2, 2)
    sheets = CHECK["sheets"] + [{"name": "Blad2", "hidden": False, "table": True, "problem": "",
                                 "materials": 1, "months": 1, "first_period": "2026-10",
                                 "last_period": "2026-10"}]
    upload = open_check(page, [(200, {"preview": check(sheets=sheets, view={"grids": [BLAD1, blad2],
                                                                            "reading": READING})}),
                               (200, {"preview": check()})], month="2026-10")
    tabs = page.locator("#uploadCheckTabs .uc-tab")
    expect(tabs).to_have_text(["Blad1 · gelezen", "Blad2"])

    tabs.nth(1).click()

    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-sheet", "Blad2")
    expect(page.locator("#uploadCheckGrid td.uc-g-role")).to_have_count(0)     # not read: no reading drawn
    expect(page.locator("#uploadCheckCellInfo")).to_have_text("Dit blad is niet als forecast gelezen.")
    expect(tabs.nth(1)).to_have_class(re.compile("uc-tab-on"))
    assert len(upload.sent) == 1                                               # looking sends nothing

    page.locator("#uploadCheckReadSheet").click()

    expect(page.locator("#uploadCheckLead")).to_be_visible()
    assert len(upload.sent) == 2 and upload.sent[1]["forecast_sheet"] == "Blad2"
    assert page.js_errors == []


def test_a_sheet_cannot_be_read_instead_while_the_outcome_of_a_commit_is_unknown(browser_page):
    page = browser_page
    blad2 = _sheet("Blad2", [[1, [[0, "Product Number Name", "s"]]]], 1, 1)
    sheets = CHECK["sheets"] + [{"name": "Blad2", "hidden": False, "table": True, "problem": "",
                                 "materials": 1, "months": 1, "first_period": "2026-10",
                                 "last_period": "2026-10"}]
    _commit_with_unknown_outcome(page, [NOT_STORED], check(
        sheets=sheets, view={"grids": [BLAD1, blad2], "reading": READING}))

    page.locator("#uploadCheckTabs .uc-tab").nth(1).click()

    expect(page.locator("#uploadCheckReadSheet")).to_be_disabled()


def test_a_workbook_the_reader_refused_is_shown_sheet_by_sheet(browser_page):
    """Nothing could be read with certainty: the planner sees the sheets as they
    are, next to the reason, and chooses."""
    page = browser_page
    blad2 = _sheet("Blad2", [[1, [[0, "Product Number Name", "s"], [1, "2026/M10", "s"]]]], 1, 2)
    sheets = [{"name": "Blad1", "hidden": False, "table": True, "problem": "", "materials": 3,
               "months": 5, "first_period": "2026-08", "last_period": "2026-12"},
              {"name": "Blad2", "hidden": False, "table": True, "problem": "", "materials": 1,
               "months": 1, "first_period": "2026-10", "last_period": "2026-10"}]
    refused = check(accepted=False, refusals=["Forecast niet ingelezen. Meer dan één blad."],
                    sheets=sheets, view={"grids": [BLAD1, blad2], "reading": None},
                    planning=None, forecast=None)
    refused["forecast_sheet"] = None
    open_check(page, [(200, {"preview": refused})], month="2026-10")

    expect(page.locator("[data-uc-refusal]")).to_contain_text("Meer dan één blad.")
    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-sheet", "Blad1")
    expect(page.locator("#uploadCheckGrid td.uc-g-role")).to_have_count(0)
    expect(page.locator("#uploadCheckLegend")).to_have_count(0)
    expect(page.locator("#uploadCheckTabs .uc-tab")).to_have_text(["Blad1", "Blad2"])
    expect(page.locator("#uploadCheckReadSheet")).to_be_visible()
    assert page.js_errors == []


def test_a_check_without_a_view_shows_no_sheet(browser_page):
    """An older server sends no view: the pop-up shows what it always showed."""
    page = browser_page
    open_check(page, [(200, {"preview": check()})], month="2026-10")

    expect(page.locator("#uploadCheckLead")).to_be_visible()
    expect(page.locator("#uploadCheckGrid")).to_have_count(0)
    expect(page.locator("#uploadCheckPlanColumns")).to_have_count(0)
    assert page.js_errors == []


# ---------------------------------------------------------------------------
# BOM, routing and stock next to the forecast, and the decisions of the check
# ---------------------------------------------------------------------------

BOM_GRID = _sheet("EXP_BOM", [
    [1, [[0, "Material", "s"], [1, "Component", "s"], [2, "Plant", "s"],
         [3, "BILLOFMATERIALITEMQUANTITY", "s"], [4, "Opmerking", "s"]]],
    [2, [[0, "M-0001", "s"], [1, "M-0002", "s"], [2, "NLX1", "s"], [3, 1, "n"]]],
    [3, [[0, "M-0001", "s"], [1, "M-0099", "s"], [2, "NLX1", "s"], [3, 300, "n"]]],
    [4, [[0, "M-0001", "s"], [1, "M-0002", "s"], [2, "NLX2", "s"], [3, 2, "n"]]],
], 4, 5)

BOM_READING = {
    "sheet": "EXP_BOM", "header_row": 1, "aligned": True,
    "columns": [{"col": 0, "name": "Material", "used": True}, {"col": 1, "name": "Component", "used": True},
                {"col": 2, "name": "Plant", "used": True},
                {"col": 3, "name": "BILLOFMATERIALITEMQUANTITY", "used": True},
                {"col": 4, "name": "Opmerking", "used": False}],
    "rows": [{"row": 2, "role": "read", "parent": "M-0001", "component": "M-0002",
              "parent_status": "active", "component_status": "active"},
             {"row": 3, "role": "read", "parent": "M-0001", "component": "M-0099",
              "parent_status": "active", "component_status": "unknown", "uom": "suspect"},
             {"row": 4, "role": "other_plant", "plant": "NLX2"}],
    "marks": [],
}

STOCK_GRID = _sheet("SAPUI5 Export", [
    [1, [[0, "Material", "s"], [1, "Plant", "s"], [2, "Unrestricted Stock", "s"]]],
    [2, [[0, "M-0001", "s"], [1, "NLX1", "s"], [2, 50, "n"]]],
    [3, [[0, "M-0002", "s"], [1, "NLX1", "s"], [2, "veel", "s"]]],
    [4, [[0, "M-0001", "s"], [1, "NLX1", "s"], [2, 5, "n"]]],
    [5, [[0, "S-0009", "s"], [1, "NLX1", "s"], [2, 7, "n"]]],
], 5, 3)

STOCK_READING = {
    "sheet": "SAPUI5 Export", "header_row": 1, "aligned": True,
    "columns": [{"col": 0, "name": "Material", "used": True}, {"col": 1, "name": "Plant", "used": True},
                {"col": 2, "name": "Unrestricted Stock", "used": True}],
    "rows": [{"row": 2, "role": "read", "material": "M-0001", "material_status": "active"},
             {"row": 3, "role": "read", "material": "M-0002", "material_status": "active"},
             {"row": 4, "role": "read", "material": "M-0001", "material_status": "active", "added_to": 2},
             {"row": 5, "role": "read", "material": "S-0009", "material_status": "unknown"}],
    "marks": [[3, 2, "unreadable"]],
}

EXTRACTS = {"bom": {"grids": [BOM_GRID], "reading": BOM_READING},
            "routing": {"grids": [], "reading": None},
            "stock": {"grids": [STOCK_GRID], "reading": STOCK_READING}}

STOCK_WARNING = {"source": "SAPUI5 Export", "message": "1 getalcel niet leesbaar en als 0 gerekend."}

SUSPECT = {"component_material": "M-0099", "component_name": "Additief", "proposed_factor": 0.001,
           "max_ratio": 300.0,
           "recipes": [{"parent_material": "M-0001", "parent_name": "Materiaal A",
                        "production_version": None, "ratio": 300.0, "converted_ratio": 0.3}]}

OPEN_UNIT = {"open": [SUSPECT], "applied": {}, "double": [], "recipe_warnings": []}


def file_tabs(page):
    return page.locator("#uploadCheckFileTabs .uc-file-tab")


def test_bom_routing_and_stock_are_tabs_next_to_the_forecast(browser_page):
    page = browser_page
    open_check(page, [(200, {"preview": check(view=VIEW, extracts=EXTRACTS, warnings=[STOCK_WARNING])})],
               month="2026-10")

    # The forecast comes first; the badge counts what asks for a look.
    expect(file_tabs(page)).to_have_text(["Forecast 3", "BOM 1", "Routing", "Stock 2"])
    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-sheet", "Blad1")
    # A warning about a file that is shown is with that file, not in the list.
    expect(page.locator("#uploadCheckBody")).not_to_contain_text("1 getalcel niet leesbaar")

    file_tabs(page).nth(1).click()

    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-file", "bom")
    meaning = page.locator("#uploadCheckGrid thead tr.uc-g-meaning th[data-c]")
    expect(meaning).to_have_text(["recept", "component", "plant", "hoeveelheid", ""])
    expect(page.locator("#uploadCheckGrid thead tr").nth(0).locator("th[data-c='4']")).to_have_class(
        re.compile("uc-c-unread"))
    roles = {1: "kopregel", 2: "gelezen", 3: "eenheid?"}
    for row, label in roles.items():
        expect(grid_row(page, row).locator("td.uc-g-role")).to_have_text(label)
    # The rows the loader skipped are hidden until the planner asks for them.
    expect(grid_row(page, 4)).to_have_count(0)
    expect(page.locator("#uploadCheckSkipped")).to_contain_text("1 overgeslagen rij (andere plant, geen materiaal, ...) zijn verborgen.")
    page.locator("#uploadCheckSkipped button").click()
    expect(grid_row(page, 4).locator("td.uc-g-role")).to_have_text("andere plant")
    grid_cell(page, 3, 1).hover()
    expect(page.locator("#uploadCheckCellInfo")).to_have_text(
        "Cel B3: “M-0099”. Recept M-0001, component M-0099. Deze component lijkt in kg ingevoerd "
        "terwijl het recept in ton staat: beslis bovenaan. De component staat niet in de masterdata.")
    grid_cell(page, 4, 0).hover()
    expect(page.locator("#uploadCheckCellInfo")).to_have_text(
        "Cel A4: “M-0001”. Andere plant (NLX2): niet gelezen.")

    file_tabs(page).nth(3).click()

    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-file", "stock")
    expect(page.locator("[data-uc-file-warning='stock']")).to_have_text("1 getalcel niet leesbaar en als 0 gerekend.")
    expect(grid_cell(page, 3, 2)).to_have_class(re.compile("uc-m-bad"))
    expect(grid_row(page, 4).locator("td.uc-g-role")).to_have_text("opgeteld")
    expect(grid_row(page, 5).locator("td.uc-g-role")).to_have_text("alleen voorraad")
    grid_cell(page, 3, 2).hover()
    expect(page.locator("#uploadCheckCellInfo")).to_have_text(
        "Cel C3: “veel”. Voorraad van M-0002. Geen getal: als 0 gelezen. Telt mee in de planning.")
    grid_cell(page, 4, 2).hover()
    expect(page.locator("#uploadCheckCellInfo")).to_contain_text("Opgeteld bij rij 2 (zelfde materiaal).")

    file_tabs(page).nth(2).click()

    expect(page.locator("#uploadCheckSheetView")).to_contain_text("Dit bestand kon niet worden getoond.")
    file_tabs(page).nth(0).click()
    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-sheet", "Blad1")
    assert page.js_errors == []


def test_a_unit_in_doubt_is_decided_in_the_check_before_ok(browser_page):
    """The unit check of the BOM used to ask after the first calculation. Now
    the decision is taken in the check, and OK waits for it."""
    page = browser_page
    decided = []
    page.route("**/api/uom/decisions", lambda route: (
        decided.append(json.loads(route.request.post_data)),
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"success": True}))))
    upload = open_check(page, [(200, {"preview": check(uom=OPEN_UNIT)}), (200, {"preview": check()})],
                        month="2026-10")

    expect(page.locator("#uploadCheckDecisions")).to_contain_text(
        "M-0099 Additief: 1 recept, tot 300 per eenheid van het recept; omgerekend (×0,001) 0,3.")
    expect(page.locator("#uploadCheckOk")).to_be_disabled()
    expect(page.locator("#uploadCheckHint")).to_have_text("Beslis eerst over de eenheid van 1 component (bovenaan).")

    page.locator("#uploadCheckDecisions button[data-action='convert']").click()

    expect(page.locator("#uploadCheckDecisions")).to_have_count(0)
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    # The decision carries the unit's label and who decided when (docs/wizard-aanpassingen.md).
    [sent] = decided
    [decision] = sent["decisions"]
    assert {key: decision[key] for key in ("component", "action", "factor", "label")} == {
        "component": "M-0099", "action": "convert", "factor": 0.001, "label": "kg naar ton"}
    assert decision["by"] and decision["at"]
    assert len(upload.sent) == 2 and upload.sent[1]["preview"] == "1"       # checked again

    page.locator("#uploadCheckCancel").click()

    expect(page.locator("#appNotice")).to_have_text(
        "Upload geannuleerd. Er is niets opgeslagen. Je beslissingen over eenheden en masterdata blijven bewaard.")
    assert page.js_errors == []


def test_a_unit_found_right_is_dismissed_from_the_check(browser_page):
    page = browser_page
    decided = []
    page.route("**/api/uom/decisions", lambda route: (
        decided.append(json.loads(route.request.post_data)),
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"success": True}))))
    open_check(page, [(200, {"preview": check(uom=OPEN_UNIT)}), (200, {"preview": check()})], month="2026-10")

    page.locator("#uploadCheckDecisions button[data-action='dismiss']").click()

    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    [sent] = decided
    [decision] = sent["decisions"]
    assert (decision["component"], decision["action"]) == ("M-0099", "dismiss")
    assert decision["by"] and decision["at"]        # who decided, and when


def test_a_decision_that_could_not_be_kept_says_so_and_checks_nothing_again(browser_page):
    page = browser_page
    # The store could not be written: the server says that nothing was saved.
    page.route("**/api/uom/decisions", lambda route: route.fulfill(
        status=500, content_type="application/json",
        body=json.dumps({"error": "schijf vol", "saved": False})))
    upload = open_check(page, [(200, {"preview": check(uom=OPEN_UNIT)})], month="2026-10")

    page.locator("#uploadCheckDecisions button[data-action='convert']").click()

    expect(page.locator("#uploadCheckError")).to_have_text("Niet bewaard: schijf vol")
    expect(page.locator("#uploadCheckOk")).to_be_disabled()
    assert len(upload.sent) == 1


def test_a_missing_master_record_can_be_added_from_the_check(browser_page):
    page = browser_page
    added = []
    page.route("**/api/master_data/materials/add", lambda route: (
        added.append(json.loads(route.request.post_data)),
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"success": True, "action": "added"}))))
    loose = [{"material": "M-0099", "material_name": "", "issue": "missing", "referenced_in": ["BOM"]},
             {"material": "M-0098", "material_name": "Oud", "issue": "inactive", "referenced_in": ["forecast"]}]
    upload = open_check(page, [(200, {"preview": check(consistency=loose)}), (200, {"preview": check()})],
                        month="2026-10")
    # Only a record that is missing is offered; an inactive one is the master data's to decide.
    expect(page.locator("#uploadCheckAddMaster button")).to_have_count(1)

    page.locator("#uploadCheckAddMaster button").click()

    expect(page.locator("#uploadCheckAddMaster")).to_have_count(0)
    assert added == [{"material": "M-0099"}]
    assert len(upload.sent) == 2
    assert page.js_errors == []


def _lazy(reading):
    """An extract as a check carries it: the reading, the cells to fetch."""
    reading = copy.deepcopy(reading)
    reading.update(aligned=None, key_column="Material", key_field="parent")
    return {"grids": None, "reading": reading}


class Sheets:
    """Answers /api/upload/sheet and keeps the names of the files it was sent."""

    def __init__(self, page, answers):
        self.sent = []
        self._answers = list(answers)
        page.route("**/api/upload/sheet", self._handle)

    def _handle(self, route):
        self.sent.append(_fields(route.request.post_data_buffer or b"").get("file"))
        status, body = self._answers.pop(0) if self._answers else (500, {"error": "onverwacht verzoek"})
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


def test_the_cells_of_an_extract_are_fetched_when_its_tab_is_opened_and_kept(browser_page):
    """The check carries how BOM, routing and stock were read, not their cells:
    those come when the planner opens the tab, once per pop-up."""
    page = browser_page
    sheets = Sheets(page, [(200, {"grids": [BOM_GRID]})])
    extracts = {"bom": _lazy(BOM_READING), "routing": {"grids": [], "reading": None},
                "stock": {"grids": [STOCK_GRID], "reading": STOCK_READING}}
    open_check(page, [(200, {"preview": check(view=VIEW, extracts=extracts)})], month="2026-10")
    assert sheets.sent == []                                    # not before the tab is opened

    file_tabs(page).nth(1).click()

    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-file", "bom")
    expect(grid_row(page, 3).locator("td.uc-g-role")).to_have_text("eenheid?")
    assert sheets.sent == ["bom.xlsx"]
    file_tabs(page).nth(0).click()
    file_tabs(page).nth(1).click()
    expect(grid_row(page, 2).locator("td.uc-g-role")).to_have_text("gelezen")
    assert sheets.sent == ["bom.xlsx"]                          # kept, not fetched again
    assert page.js_errors == []


def test_rows_that_do_not_land_on_their_own_row_of_the_sheet_are_not_drawn(browser_page):
    """The loader read through pandas. When the material of a row is not the
    material in that row of the sheet, the reading is not drawn at all: a
    reading on the wrong row is worse than none."""
    page = browser_page
    elsewhere = _lazy(BOM_READING)
    elsewhere["reading"]["rows"][0]["parent"] = "M-0777"
    Sheets(page, [(200, {"grids": [BOM_GRID]})])
    open_check(page, [(200, {"preview": check(extracts={"bom": elsewhere})})], month="2026-10")

    page.locator("#uploadCheckFileTabs .uc-file-tab[data-file='bom']").click()

    expect(page.locator("#uploadCheckNotPlaced")).to_be_visible()
    expect(page.locator("#uploadCheckGrid td.uc-g-role")).to_have_text([""] * 4)
    expect(page.locator("#uploadCheckGrid thead tr.uc-g-meaning th[data-c]")).to_have_text(
        ["recept", "component", "plant", "hoeveelheid", ""])          # the columns still are
    grid_cell(page, 3, 1).hover()
    expect(page.locator("#uploadCheckCellInfo")).to_have_text(
        "Cel B3: “M-0099”. De regels konden niet aan het blad gekoppeld worden.")


def test_an_extract_that_could_not_be_fetched_says_so_and_can_be_asked_again(browser_page):
    page = browser_page
    sheets = Sheets(page, [(400, {"error": "geen werkboek"}), (200, {"grids": [BOM_GRID]})])
    open_check(page, [(200, {"preview": check(extracts={"bom": _lazy(BOM_READING)})})], month="2026-10")

    page.locator("#uploadCheckFileTabs .uc-file-tab[data-file='bom']").click()

    expect(page.locator("#uploadCheckSheetError")).to_contain_text("Het bestand kon niet worden getoond: geen werkboek")
    page.locator("#uploadCheckSheetError button").click()
    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-file", "bom")
    assert len(sheets.sent) == 2


# ---------------------------------------------------------------------------
# Findings of the handoff review (November 2026)
# ---------------------------------------------------------------------------

def test_a_unit_decision_whose_answer_is_lost_is_not_called_unsaved(browser_page):
    """The server saved the conversion and its answer was lost on the way. The
    pop-up said 'Niet bewaard', while the factor applies to every calculation
    from then on. Now it says that the outcome is not known and checks again."""
    result = browser_page.evaluate("""async () => {
        const check = {
            accepted: true, digest: 'd', files: [],
            uom: {open: [{component_material: 'ADD', proposed_factor: 0.001,
                          max_ratio: 10, recipes: ['P']}]}
        };
        Object.assign(uploadCheck, {open: true, busy: false, unsettled: '',
                                    decided: false, error: '', check});
        let savedFactor = null;
        const originalFetch = window.fetch.bind(window);
        window.fetch = async (url, options) => {
            if (url !== '/api/uom/decisions') return originalFetch(url, options);
            savedFactor = JSON.parse(options.body).decisions[0].factor;   // saved ...
            throw new TypeError('Response connection lost');            // ... answer lost
        };
        _uploadCheckSend = async () => ({ok: true, data: {preview: {...check, uom: {open: []}}}});
        await uploadCheckUomDecide('ADD', 'convert');
        return {savedFactor, message: uploadCheck.error, decided: uploadCheck.decided};
    }""")

    assert result["savedFactor"] == 0.001
    assert "Niet bewaard:" not in result["message"]
    assert "niet zeker" in result["message"] and result["decided"] is True


def test_a_stored_upload_finishes_although_the_session_list_does_not_come(browser_page):
    """After a stored upload the page waited for /api/sessions without a
    deadline: a list that never came kept the page busy for good."""
    page = browser_page
    page.evaluate("""() => {
        const originalFetch = window.fetch.bind(window);
        window.fetch = (url, options) => url === '/api/sessions'
            ? new Promise(() => {})
            : originalFetch(url, options);
        const stored = {success: true, session_id: 'new-session', filename: 'forecast.xlsx',
                        planning_month: '2026-10', months_actuals: 0, months_forecast: 3,
                        summary: {materials: 1, bom_items: 1, machines: 1}};
        Object.assign(uploadCheck, {
            open: true, busy: false, unsettled: '',
            check: {accepted: true, digest: 'approved'},
            settleDeadlineMs: 20,
            onAccepted: (data, note) => _finishMultiUpload(
                data, {name: 'forecast.xlsx'}, {name: 'bom.xlsx'}, note)
        });
        _uploadCheckOpenCommit = async () => 'commit-1';
        _uploadCheckSend = async () => ({ok: true, data: stored});
        window.uploadFinished = false;
        confirmUploadCheck().then(() => { window.uploadFinished = true; });
    }""")

    page.wait_for_function("!uploadCheck.open")
    page.wait_for_function("window.uploadFinished && !uploadCheck.busy && !isBusy()", timeout=3000)


def test_a_sheet_cut_off_at_the_window_keeps_the_reading_on_the_rows_it_shows(browser_page):
    """A stock extract longer than the window: the rows below it were not
    sent, the check found them missing and drew no reading at all."""
    assert browser_page.evaluate("""() => {
        const entries = Array.from({length: 5000}, (_, i) => ({
            row: i + 2, material: String(600000000 + i), role: 'read', material_status: 'active'}));
        const reading = {sheet: 'Stock', header_row: 1, aligned: null,
                         key_column: 'Material', key_field: 'material',
                         columns: [{col: 0, name: 'Material', used: true}],
                         rows: entries, marks: []};
        const grid = {name: 'Stock', last_row: 5000, last_col: 1, cut_rows: true, cut_cols: false,
                      rows: [[1, [[0, 'Material', 's']]],
                             ...entries.slice(0, 4999).map(e => [e.row, [[0, e.material, 's']]])]};
        uploadCheck.showSkipped = false;
        const html = _ucExtractGridHtml('stock', {reading}, grid);
        return html.includes('<tr data-r="2" class="uc-r-planned">');
    }""")


def test_one_kilogram_per_ton_in_a_bom_cell_is_not_shown_as_zero(browser_page):
    assert browser_page.evaluate("() => _ucCellText(0.001, 'n')") == "0,001"
    assert browser_page.evaluate("() => _ucCellText(2906.4, 'n')") == "2.906,4"


@pytest.mark.parametrize("status, uncertain", [(500, True), (409, False)])
def test_a_server_error_on_a_decision_is_no_proof_that_nothing_was_saved(browser_page, status, uncertain):
    """Review round 2, R7: a 500 can come after the decision was saved; only
    a refusal (4xx) saved nothing for certain."""
    result = browser_page.evaluate("""async (status) => {
        const check = {accepted: true, digest: 'd', files: [],
                       uom: {open: [{component_material: 'ADD', proposed_factor: 0.001,
                                     max_ratio: 10, recipes: ['P']}]}};
        Object.assign(uploadCheck, {open: true, busy: false, unsettled: '', decided: false, error: '', check});
        const originalFetch = window.fetch.bind(window);
        window.fetch = async (url, options) => url === '/api/uom/decisions'
            ? new Response(JSON.stringify({error: 'kapot'}), {status, headers: {'Content-Type': 'application/json'}})
            : originalFetch(url, options);
        let rechecked = false;
        _uploadCheckSend = async () => {
            rechecked = true;
            return {ok: true, data: {preview: {...check, uom: {open: []}}}};
        };
        await uploadCheckUomDecide('ADD', 'convert');
        return {message: uploadCheck.error, rechecked};
    }""", status)

    if uncertain:
        assert result["rechecked"] is True
        assert "niet zeker" in result["message"] and "Niet bewaard" not in result["message"]
    else:
        assert result["rechecked"] is False
        assert result["message"] == "Niet bewaard: kapot"


def test_a_decision_saved_before_the_server_failed_says_it_was_kept(browser_page):
    """N49: the server says the decision was saved and the step after it
    failed: the pop-up checks again and says so, not 'Niet bewaard'."""
    result = browser_page.evaluate("""async () => {
        const check = {accepted: true, digest: 'd', files: [],
                       uom: {open: [{component_material: 'ADD', proposed_factor: 0.001,
                                     max_ratio: 10, recipes: ['P']}]}};
        Object.assign(uploadCheck, {open: true, busy: false, unsettled: '', decided: false, error: '', check});
        const originalFetch = window.fetch.bind(window);
        window.fetch = async (url, options) => url === '/api/uom/decisions'
            ? new Response(JSON.stringify({error: 'herberekening mislukt', saved: true}),
                           {status: 400, headers: {'Content-Type': 'application/json'}})
            : originalFetch(url, options);
        let rechecked = false;
        _uploadCheckSend = async () => {
            rechecked = true;
            return {ok: true, data: {preview: {...check, uom: {open: []}}}};
        };
        await uploadCheckUomDecide('ADD', 'convert');
        return {message: uploadCheck.error, rechecked, decided: uploadCheck.decided};
    }""")

    assert result["rechecked"] is True and result["decided"] is True
    assert result["message"] == "Bewaard, maar: herberekening mislukt"
