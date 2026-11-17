"""What the planner sees of the forecast reader.

After the incident of November 2026 (a forecast workbook that loaded as
nothing, with only "missing required data" on screen) the upload shows what
was read, and a refusal shows the reader's own diagnosis.

The upload answers are served by the test itself: these tests pin what the
page does with them. What the server answers is pinned in
tests/test_forecast_upload.py.
"""

import json
import re

from playwright.sync_api import expect

# Selector inventory (ui/templates/index.html):
# - #fileStats: counts in the file banner; the forecast summary is appended to
#   it and its full sentence is the tooltip.
# - #uploadErrorBanner / #uploadErrorMsg: the upload error box.
# - #multiBomFile, #multiRoutingFile, #multiStockFile, #multiForecastFile:
#   the four inputs of the multi-file upload, sent by uploadMultiFiles().
# - #appNotice: the single notice area filled by notify().

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SUMMARY_TEXT = ("Forecast: 99 materialen, 36 maanden (2025-10 t/m 2028-09), som van alle volumes "
                "838.399 (blad 'Blad1', kolom 'Material name'). Niet gepland: 7 niet in de "
                "masterdata en 1 inactief (samen volume 3.467).")
REFUSAL = ("Forecast niet ingelezen. Op blad 'Blad1' staan maandkolommen (rij 6, 2025-10 t/m "
           "2028-09), maar geen kolom met materiaalnummers. Gevonden kolomkoppen: 'Plant Name', "
           "'Opmerking'. Verwacht een kolom met '<materiaalnummer> - <naam>'; geef die kolom de "
           "kop 'Product Number Name'.")


def _select_four_extracts(page):
    for field, name in (("multiBomFile", "bom.xlsx"), ("multiRoutingFile", "routing.xlsx"),
                        ("multiStockFile", "stock.xlsx"), ("multiForecastFile", "forecast.xlsx")):
        page.set_input_files(f"#{field}", {"name": name, "mimeType": XLSX, "buffer": b"-"})


# The least a check needs to be approved (see tests/browser/test_pw_upload_check.py
# for the pop-up itself).
CHECK = {"accepted": True, "refusals": [], "digest": "d" * 64, "files": [], "sheets": [],
         "forecast_sheet": None, "warnings": [], "replaces": []}


def _answer_upload(page, status, body):
    """Answer the upload with `body`. An upload goes through the check first:
    the preview of an accepted one gets a check, which the test then approves."""
    def answer(route):
        is_preview = b'name="preview"' in (route.request.post_data_buffer or b"")
        reply = {"preview": CHECK} if is_preview and status == 200 else body
        route.fulfill(status=status, content_type="application/json", body=json.dumps(reply))

    page.route("**/api/upload", answer)


def _upload_and_approve(page):
    page.evaluate("uploadMultiFiles()")
    page.locator("#uploadCheckOk").click()
    expect(page.locator("#uploadCheckModal")).to_be_hidden()


def test_the_file_banner_shows_what_the_forecast_reader_took_in(browser_page):
    """After loading the results of the calculated session, also after a
    restart: the summary comes with the results, not only with the upload."""
    stats = browser_page.locator("#fileStats")

    expect(stats).to_contain_text("| forecast: ", timeout=60000)
    expect(stats).to_contain_text("materialen, ")
    assert (stats.get_attribute("title") or "").startswith("Forecast: ")


def test_a_refused_forecast_shows_the_readers_diagnosis(browser_page):
    page = browser_page
    _answer_upload(page, 400, {"error": REFUSAL, "error_kind": "forecast_layout"})
    _select_four_extracts(page)

    page.evaluate("uploadMultiFiles()")

    expect(page.locator("#uploadErrorBanner")).to_be_visible()
    expect(page.locator("#uploadErrorMsg")).to_have_text(REFUSAL)
    assert page.js_errors == []


def test_an_accepted_upload_announces_the_forecast_summary(browser_page):
    page = browser_page
    _answer_upload(page, 200, {
        "success": True, "session_id": page.server["session_id"], "filename": "bom.xlsx",
        "custom_name": "November", "planning_month": "2026-10", "months_actuals": 12,
        "months_forecast": 12, "warnings": [],
        "summary": {"materials": 274, "bom_items": 500, "machines": 40, "periods": 12,
                    "forecast": {"materials": 99, "first_period": "2025-10",
                                 "last_period": "2028-09", "text": SUMMARY_TEXT}},
    })
    _select_four_extracts(page)

    _upload_and_approve(page)

    stats = page.locator("#fileStats")
    expect(stats).to_have_text(
        "274 materials | 500 BOM | 40 machines | forecast: 99 materialen, 2025-10 t/m 2028-09")
    assert stats.get_attribute("title") == SUMMARY_TEXT
    expect(page.locator("#appNotice")).to_have_text("Actieve instantie: November. " + SUMMARY_TEXT)
    expect(page.locator("#appNotice")).to_have_class(re.compile("notice-success"))
    assert page.js_errors == []


def test_warnings_at_upload_are_not_replaced_by_the_active_instance_notice(browser_page):
    """The notice area holds one message. The 'active instance' line used to
    overwrite the upload warnings the moment they appeared."""
    page = browser_page
    warning = "Tussen 2025-10 t/m 2026-03 ontbreken maandkolommen in de forecast (2026-01)."
    _answer_upload(page, 200, {
        "success": True, "session_id": page.server["session_id"], "filename": "bom.xlsx",
        "custom_name": "November", "warnings": [warning],
        "summary": {"materials": 1, "bom_items": 1, "machines": 1, "periods": 1,
                    "forecast": {"materials": 1, "first_period": "2025-10",
                                 "last_period": "2026-03", "text": "Forecast: 1 materiaal."}},
    })
    _select_four_extracts(page)

    _upload_and_approve(page)

    notice = page.locator("#appNotice")
    expect(notice).to_have_text("Actieve instantie: November. Let op: " + warning)
    expect(notice).to_have_class(re.compile("notice-warning"))
