"""The upload check with the real page and the real server together.

The other browser tests of the check (test_pw_upload_check.py) serve the
server's answers themselves, and the server tests (tests/test_upload_check.py)
never see the page. Here the page sends four real workbooks to a real server
twice, as a preview and as a commit: a field the page names differently from
the server, or an answer shaped differently from what the page reads, fails
here and nowhere else.
"""

import json
import re

import openpyxl
import pytest
import requests
from playwright.sync_api import expect

TIMEOUT = 180
MONTH_NAMES = ['januari', 'februari', 'maart', 'april', 'mei', 'juni', 'juli', 'augustus',
               'september', 'oktober', 'november', 'december']


def add_months(period, count):
    index = int(period[:4]) * 12 + int(period[5:7]) - 1 + count
    return f'{index // 12:04d}-{index % 12 + 1:02d}'


def month_name(period):
    return f'{MONTH_NAMES[int(period[5:7]) - 1]} {period[:4]}'


def _workbook(path, sheets):
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for name, rows in sheets.items():
        sheet = workbook.create_sheet(name)
        for row in rows:
            sheet.append(row)
    workbook.save(str(path))
    return str(path)


@pytest.fixture(scope="module")
def prepared(own_server, golden_fixture_path, tmp_path_factory):
    """A server with master data in its store, and small extracts that fit it."""
    base = own_server["base_url"]
    if not requests.get(base + "/api/master_data", timeout=TIMEOUT).json().get("exists"):
        with golden_fixture_path.open("rb") as workbook:
            response = requests.post(
                base + "/api/master_data/import",
                files={"file": (golden_fixture_path.name, workbook)},
                data={"confirm": "true"}, timeout=600)
        assert response.ok and response.json().get("success"), response.text

    def dataset(name):
        return requests.get(f"{base}/api/master_data/{name}", timeout=TIMEOUT).json()["value"]

    config = dataset("config")
    active = [m for m in dataset("materials") if m.get("is_active", True)]
    product, component = active[0], active[1]
    machine = dataset("machines")[0]["machine_code"]
    # The extract loaders keep a row only when its plant is the site of the master data.
    site = config["site"]
    start = config["initial_date"][:7]
    months = [add_months(start, i) for i in range(int(config["forecast_months"]) + 4)]

    def titles(keys):
        return ["Product Number Name"] + [f"{m[:4]}/M{int(m[5:7])}" for m in keys]

    header = titles(months)
    label = f"{product['material_number']} - {product['name']}"
    volumes = [float(10 * (i + 1)) for i in range(len(months))]
    other_volumes = [float(1000 + i) for i in range(len(months))]

    folder = tmp_path_factory.mktemp("upload_check_extracts")
    files = {
        "bom": _workbook(folder / "bom_extract.xlsx", {"EXP_BOM": [
            ["Material", "Component", "Bill of Material", "Plant", "BILLOFMATERIALITEMQUANTITY",
             "BOM Header Quantity in Base UoM", "Material Name", "Component Description",
             "Co-product", "PV"],
            [product["material_number"], component["material_number"], "1", site, 2.0, 1.0,
             product["name"], component["name"], "", ""]]}),
        "routing": _workbook(folder / "routing_extract.xlsx", {"EXP_ROUTING": [
            ["Material", "Work Center", "Plant", "Base Quantity", "Standard Value 01",
             "Material Description", "PV"],
            [product["material_number"], machine, site, 100.0, 2.0, product["name"], ""]]}),
        "stock": _workbook(folder / "stock_extract.xlsx", {"SAPUI5 Export": [
            ["Material", "Plant", "Unrestricted Stock", "Total Value", "Total Stock",
             "Value of Unrestricted Stock"],
            [product["material_number"], site, 50.0, 500.0, 50.0, 500.0],
            [component["material_number"], site, 20.0, 60.0, 20.0, 60.0]]}),
        "forecast": _workbook(folder / "forecast_one_table.xlsx", {"Blad1": [
            header, [label] + volumes]}),
        # The file of a later cycle: its first column lies after the master data's month.
        "forecast_later": _workbook(folder / "forecast_later_cycle.xlsx", {"Blad1": [
            titles(months[4:]), [label] + volumes[4:]]}),
        "forecast_two_sheets": _workbook(folder / "forecast_two_sheets.xlsx", {
            "Sheet1": [header, [label] + volumes],
            "Sheet2": [header, [label] + other_volumes]}),
    }
    return {"base": base, "data_dir": own_server["app_data_dir"], "files": files,
            "start": start, "horizon": int(config["forecast_months"]),
            "product": product["material_number"], "product_name": product["name"].strip()}


@pytest.fixture
def check_page(page, prepared):
    """The page of the module's own server, with the four extracts chosen."""
    errors = []
    page.on("console", lambda m: errors.append(m.text)
            if m.type == "error" and not m.text.startswith("Failed to load resource:") else None)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    response = page.goto(prepared["base"], wait_until="networkidle")
    assert response is not None and response.ok
    page.js_errors = errors
    return page


def choose(page, prepared, forecast="forecast"):
    files = prepared["files"]
    page.set_input_files("#multiBomFile", files["bom"])
    page.set_input_files("#multiRoutingFile", files["routing"])
    page.set_input_files("#multiStockFile", files["stock"])
    page.set_input_files("#multiForecastFile", files[forecast])


def server_sessions(prepared):
    body = requests.get(prepared["base"] + "/api/sessions", timeout=TIMEOUT).json()
    sessions = [s for group in (body.get("groups") or {}).values() for s in group]
    return {s["id"] for s in sessions}, body.get("active_session_id")


def stored_sessions(prepared):
    store = prepared["data_dir"] / "sessions_store.json"
    return json.loads(store.read_text(encoding="utf-8"))["sessions"] if store.exists() else {}


def uploaded(prepared):
    """The names of the stored files: every accepted upload has a folder of its own."""
    folder = prepared["data_dir"] / "uploads"
    return sorted(p.name for p in folder.rglob("*") if p.is_file()) if folder.exists() else []


def open_instance_month(prepared):
    """The planning month of the instance that is open, as the server has it."""
    body = requests.get(prepared["base"] + "/api/sessions", timeout=TIMEOUT).json()
    active = body.get("active_session_id")
    month = next(s["planning_month"] for group in (body.get("groups") or {}).values()
                 for s in group if s["id"] == active)
    return str(month).replace("/", "-")[:7]


def month_row(page, index, count=3):
    """The label and the first `count` month cells of a row of the month table.

    Cell by cell: the text of a whole row runs its numbers together."""
    cells = page.locator("#uploadCheckMonths tbody tr").nth(index).locator("td")
    return [cells.nth(i).inner_text() for i in range(count + 1)]


def test_a_preview_changes_nothing_on_the_server_and_cancel_leaves_it_so(check_page, prepared):
    page = check_page
    before = (server_sessions(prepared), uploaded(prepared), stored_sessions(prepared))
    choose(page, prepared)
    page.fill("#planningMonth", prepared["start"])

    page.evaluate("uploadMultiFiles()")

    expect(page.locator("#uploadCheckModal")).to_be_visible()
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    assert (server_sessions(prepared), uploaded(prepared), stored_sessions(prepared)) == before

    page.locator("#uploadCheckCancel").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    assert (server_sessions(prepared), uploaded(prepared), stored_sessions(prepared)) == before
    assert page.js_errors == []


def test_the_month_of_the_instance_that_was_open_is_caught_before_anything_is_stored(
        check_page, prepared):
    """The page still holds the planning month of the instance that is open (an
    earlier cycle). Sent along unnoticed it used to become the month of the new
    instance. The check names where the month came from and, because the new
    forecast file has no columns that far back, will not be approved as it is."""
    page = check_page
    stale = page.input_value("#planningMonth")
    # Restored by the page from the open instance: the month it was calculated
    # with (the server of these tests calculates in a fixed month, which need
    # not be the start of the master data of the site's fixture).
    assert stale == open_instance_month(prepared)
    # An earlier cycle: the forecast file below has no columns that far back.
    assert stale < add_months(prepared["start"], 4)
    before = (server_sessions(prepared), uploaded(prepared))
    choose(page, prepared, forecast="forecast_later")

    page.evaluate("uploadMultiFiles()")

    expect(page.locator("#uploadCheckLead")).to_contain_text(f"Het plan begint in {month_name(stale)}")
    expect(page.locator("#uploadCheckMonthOrigin")).to_have_text(
        "Stond al ingevuld op de pagina, bijvoorbeeld van de instantie die open stond.")
    expect(page.locator("#uploadCheckBody")).to_contain_text("geen kolom in het forecastbestand")
    expect(page.locator("#uploadCheckOk")).to_be_disabled()
    assert (server_sessions(prepared), uploaded(prepared)) == before
    page.locator("#uploadCheckCancel").click()
    assert page.js_errors == []


def test_the_month_chosen_in_the_pop_up_is_the_month_of_the_instance(check_page, prepared):
    """The incident this pop-up is for: the plan started in the month that
    happened to be proposed. Here the planner sees the proposal, changes it,
    approves, and the instance that is stored starts in the chosen month."""
    page = check_page
    start, horizon = prepared["start"], prepared["horizon"]
    wanted = add_months(start, 2)
    ids_before, _active = server_sessions(prepared)
    choose(page, prepared)
    page.evaluate("document.getElementById('planningMonth').value = ''")
    page.fill("#uploadSessionName", "Controle e2e")

    page.evaluate("uploadMultiFiles()")

    lead = page.locator("#uploadCheckLead")
    expect(lead).to_have_text(
        f"Het plan begint in {month_name(start)} en loopt t/m "
        f"{month_name(add_months(start, horizon - 1))} ({horizon} maanden).")
    expect(page.locator("#uploadCheckMonthOrigin")).to_have_text(
        "Voorstel uit de masterdata; er was geen maand ingevuld.")
    first_month = page.locator("#uploadCheckMonths thead th").nth(1)
    expect(first_month).to_have_text(start)
    assert month_row(page, 0) == ["Som in het bestand", "10", "20", "30"]

    page.fill("#uploadCheckMonth", wanted)
    page.dispatch_event("#uploadCheckMonth", "change")

    expect(lead).to_contain_text(f"Het plan begint in {month_name(wanted)}")
    expect(page.locator("#uploadCheckMonthOrigin")).to_have_text("Hier gekozen.")
    expect(page.locator("#uploadCheckBody")).to_contain_text(
        f"De masterdata stelt {month_name(start)} voor.")
    # The third column of the file is what the first planning month now reads.
    expect(first_month).to_have_text(wanted)
    assert month_row(page, 0) == ["Som in het bestand", "30", "40", "50"]
    assert month_row(page, 1) == ["Waarvan gepland", "30", "40", "50"]
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    assert server_sessions(prepared)[0] == ids_before

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    expect(page.locator("#fileName")).to_have_text("Controle e2e")
    expect(page.locator("#fileStats")).to_contain_text("| forecast: 1 materialen, ")
    expect(page.locator("#planningMonth")).to_have_value(wanted)
    ids_after, active = server_sessions(prepared)
    created = ids_after - ids_before
    assert len(created) == 1 and active in created
    stored = stored_sessions(prepared)[active]
    assert stored["metadata"]["planning_month"] == wanted
    assert sorted(stored["extract_files"]) == ["bom", "forecast", "routing", "stock"]
    assert "forecast_one_table.xlsx" in uploaded(prepared)
    assert page.js_errors == []


def test_a_reload_before_the_first_calculation_keeps_what_was_approved(check_page, prepared):
    """Approve, reload the page, calculate: the plan starts in the month that
    was approved, over the horizon that was approved. The page used to come
    back with empty fields, and the calculation then started in the month of
    the master data. The horizon is the master data's (N39): a calculation and
    a rebuild take it, so the check shows it, whatever the field says."""
    page = check_page
    wanted = add_months(prepared["start"], 1)
    horizon = prepared["horizon"]
    choose(page, prepared)
    page.fill("#planningMonth", wanted)
    page.fill("#monthsForecast", "6")
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckLead")).to_have_text(
        f"Het plan begint in {month_name(wanted)} en loopt t/m "
        f"{month_name(add_months(wanted, horizon - 1))} ({horizon} maanden).")
    page.locator("#uploadCheckOk").click()
    expect(page.locator("#uploadCheckModal")).to_be_hidden()

    page.reload(wait_until="networkidle")

    expect(page.locator("#planningMonth")).to_have_value(wanted)
    expect(page.locator("#monthsForecast")).to_have_value(str(horizon))
    with page.expect_response(lambda r: r.url.endswith("/api/calculate")) as calculated:
        page.locator("#calcBtn").click()
    assert calculated.value.ok, calculated.value.text()
    results = requests.get(prepared["base"] + "/api/results", timeout=TIMEOUT).json()
    assert results["periods"] == [add_months(wanted, i) for i in range(horizon)]
    assert page.js_errors == []


def _break_the_connection(page, settle_unreachable=False, hold_the_commit=False,
                          answer_with_a_refusal=False):
    """Break the connection for the commit, inside the page.

    The request the page sends is the real one. Normally it reaches the server,
    which does its work, and only then the page is told that the connection
    broke: the answer is lost. With `hold_the_commit` the request does not
    leave yet: it is kept in window.__heldCommit, to be sent later, the way a
    request that was still on its way arrives late. With
    `answer_with_a_refusal` the page gets a refusal instead of no answer, the
    way it would when the request arrived twice and the answer to the second
    one came back. With `settle_unreachable` the question what became of the
    commit fails as well. All of it stops when the page sets
    window.__connectionBack.
    """
    page.evaluate("""([settleUnreachable, holdTheCommit, answerWithARefusal]) => {
        const realFetch = window.fetch.bind(window);
        window.__connectionBack = false;
        window.__heldCommit = null;
        window.fetch = async (url, options) => {
            const body = options && options.body;
            const broken = !window.__connectionBack;
            if (broken && settleUnreachable && String(url).includes('/api/upload/commit/')) {
                throw new TypeError('Failed to fetch');
            }
            if (broken && String(url).endsWith('/api/upload') && body instanceof FormData
                    && body.has('approved')) {
                const send = () => realFetch(url, Object.assign({}, options, { signal: undefined }));
                if (holdTheCommit) {
                    window.__heldCommit = send;
                } else {
                    await send();
                }
                if (answerWithARefusal) {
                    return new Response(JSON.stringify({ error: 'Geen masterdata beschikbaar.' }),
                                        { status: 400, headers: { 'Content-Type': 'application/json' } });
                }
                throw new TypeError('Failed to fetch');
            }
            return realFetch(url, options);
        };
    }""", [settle_unreachable, hold_the_commit, answer_with_a_refusal])


RECOVERED = "De upload is opgeslagen, maar de bevestiging van de server ging verloren."


def test_an_upload_whose_answer_was_lost_is_opened_and_not_made_twice(check_page, prepared):
    """The server stores the upload; the connection breaks before the answer.
    The page asks the server after this commit, finds the instance and shows
    it: one instance, in the approved month, and nothing left to send again."""
    page = check_page
    wanted = add_months(prepared["start"], 1)
    ids_before, _active = server_sessions(prepared)
    choose(page, prepared)
    page.fill("#planningMonth", wanted)
    page.fill("#uploadSessionName", "Antwoord verloren")
    _break_the_connection(page)
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden(timeout=30000)
    expect(page.locator("#appNotice")).to_contain_text(RECOVERED)
    expect(page.locator("#fileName")).to_have_text("Antwoord verloren")
    expect(page.locator("#fileStats")).to_contain_text("| forecast: 1 materialen, ")
    expect(page.locator("#planningMonth")).to_have_value(wanted)
    ids_after, active = server_sessions(prepared)
    assert len(ids_after - ids_before) == 1 and active in ids_after - ids_before
    stored = stored_sessions(prepared)[active]
    assert stored["metadata"]["planning_month"] == wanted
    assert len(stored["metadata"]["upload_commit_id"]) >= 8
    assert page.evaluate(
        "['multiBomFile','multiForecastFile'].map(id => document.getElementById(id).files.length)"
    ) == [0, 0]
    assert page.js_errors == []


def test_a_refusal_that_comes_back_for_a_commit_that_was_stored_is_not_believed(check_page, prepared):
    """The request arrives twice on the way. The first one is stored; what the
    page gets is the refusal of the second one. Taken at its word, the page
    would say 'nothing stored' next to an instance that exists, and Cancel
    would confirm it."""
    page = check_page
    ids_before, _active = server_sessions(prepared)
    choose(page, prepared)
    page.fill("#planningMonth", prepared["start"])
    page.fill("#uploadSessionName", "Dubbel aangekomen")
    _break_the_connection(page, answer_with_a_refusal=True)
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden(timeout=30000)
    expect(page.locator("#appNotice")).to_contain_text(RECOVERED)
    expect(page.locator("#fileName")).to_have_text("Dubbel aangekomen")
    ids_after, active = server_sessions(prepared)
    assert len(ids_after - ids_before) == 1 and active in ids_after - ids_before
    assert page.js_errors == []


def test_ok_pressed_again_after_an_unanswered_commit_makes_no_second_instance(check_page, prepared):
    """The answer is lost and the server cannot be asked either, so the page
    does not know. The planner presses OK again: the page first asks what
    became of the commit, and shows the instance it made instead of sending
    another one."""
    page = check_page
    ids_before, _active = server_sessions(prepared)
    choose(page, prepared)
    page.fill("#planningMonth", prepared["start"])
    page.fill("#uploadSessionName", "Twee keer akkoord")
    _break_the_connection(page, settle_unreachable=True)
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text(
        "Het is niet bekend of de upload is opgeslagen")
    expect(page.locator("#uploadCheckModal")).to_be_visible()
    expect(page.locator("#uploadCheckMonth")).to_be_disabled()
    assert len(server_sessions(prepared)[0] - ids_before) == 1       # it was stored all the same

    page.evaluate("window.__connectionBack = true")
    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden(timeout=30000)
    expect(page.locator("#appNotice")).to_contain_text(RECOVERED)
    expect(page.locator("#fileName")).to_have_text("Twee keer akkoord")
    ids_after, active = server_sessions(prepared)
    assert len(ids_after - ids_before) == 1 and active in ids_after - ids_before
    assert page.js_errors == []


def test_a_commit_that_arrives_after_the_page_gave_up_on_it_stores_nothing(check_page, prepared):
    """The commit is still on its way when the page gives up on its answer and
    asks the server what became of it. 'Not stored' has to stay true: when the
    request arrives after all, the server refuses it. The next OK then makes
    the one instance."""
    page = check_page
    ids_before, _active = server_sessions(prepared)
    files_before = uploaded(prepared)
    choose(page, prepared)
    page.fill("#planningMonth", prepared["start"])
    page.fill("#uploadSessionName", "Te laat aangekomen")
    _break_the_connection(page, hold_the_commit=True)
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckError")).to_contain_text(
        "De upload is niet opgeslagen. Druk opnieuw op Akkoord")
    late = page.evaluate("""async () => {
        const response = await window.__heldCommit();
        return [response.status, (await response.json()).error_kind];
    }""")
    assert late == [409, "commit_spent"]
    assert server_sessions(prepared)[0] == ids_before and uploaded(prepared) == files_before

    page.evaluate("window.__connectionBack = true")
    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden(timeout=30000)
    expect(page.locator("#fileName")).to_have_text("Te laat aangekomen")
    expect(page.locator("#appNotice")).not_to_contain_text("ging verloren")
    ids_after, active = server_sessions(prepared)
    assert len(ids_after - ids_before) == 1 and active in ids_after - ids_before
    assert page.js_errors == []


def test_cancel_after_an_unanswered_commit_keeps_a_late_request_from_storing(check_page, prepared):
    """Cancelled has to mean: not stored later either. Cancel asks the server
    to decide about the commit that got no answer, so a request that was still
    on its way is refused when it arrives."""
    page = check_page
    ids_before, _active = server_sessions(prepared)
    choose(page, prepared)
    page.fill("#planningMonth", prepared["start"])
    _break_the_connection(page, settle_unreachable=True, hold_the_commit=True)
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    page.locator("#uploadCheckOk").click()
    expect(page.locator("#uploadCheckError")).to_contain_text(
        "Het is niet bekend of de upload is opgeslagen")

    page.evaluate("window.__connectionBack = true")
    page.locator("#uploadCheckCancel").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden(timeout=30000)
    expect(page.locator("#appNotice")).to_have_text("Upload geannuleerd. Er is niets opgeslagen.")
    late = page.evaluate("""async () => {
        const response = await window.__heldCommit();
        return [response.status, (await response.json()).error_kind];
    }""")
    assert late == [409, "commit_spent"]
    assert server_sessions(prepared)[0] == ids_before
    assert page.js_errors == []


def test_a_commit_of_a_closed_pop_up_stores_nothing_after_the_next_upload(check_page, prepared):
    """Commit X gets no answer, the server cannot be asked, and the planner
    closes the pop-up and uploads the same files again. X is decided before
    the new commit goes out; when X arrives after all it stores nothing, and
    there is one instance, not two."""
    page = check_page
    ids_before, _active = server_sessions(prepared)
    choose(page, prepared)
    page.fill("#planningMonth", prepared["start"])
    page.fill("#uploadSessionName", "Opnieuw geprobeerd")
    _break_the_connection(page, settle_unreachable=True, hold_the_commit=True)
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    page.locator("#uploadCheckOk").click()
    expect(page.locator("#uploadCheckError")).to_contain_text(
        "Het is niet bekend of de upload is opgeslagen")
    page.locator("#uploadCheckCancel").click()
    expect(page.locator("#uploadCheckModal")).to_be_hidden(timeout=30000)
    expect(page.locator("#appNotice")).to_contain_text("Gesloten. Het is niet bekend")
    assert server_sessions(prepared)[0] == ids_before

    page.evaluate("window.__connectionBack = true")
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckOk")).to_be_enabled()
    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden(timeout=30000)
    expect(page.locator("#fileName")).to_have_text("Opnieuw geprobeerd")
    late = page.evaluate("""async () => {
        const response = await window.__heldCommit();
        return [response.status, (await response.json()).error_kind];
    }""")
    assert late == [409, "commit_spent"]
    ids_after, active = server_sessions(prepared)
    assert len(ids_after - ids_before) == 1 and active in ids_after - ids_before
    assert page.js_errors == []

def test_a_sheet_chosen_in_the_pop_up_is_read_and_stored_with_the_instance(check_page, prepared):
    page = check_page
    ids_before, _active = server_sessions(prepared)
    choose(page, prepared, forecast="forecast_two_sheets")
    page.fill("#planningMonth", prepared["start"])

    page.evaluate("uploadMultiFiles()")

    expect(page.locator("[data-uc-refusal]")).to_contain_text(
        "Meer dan één blad bevat een forecasttabel ('Sheet1', 'Sheet2')")
    expect(page.locator("#uploadCheckOk")).to_be_disabled()
    expect(page.locator("#uploadCheckSheet option")).to_have_count(3)

    page.locator("#uploadCheckSheet").select_option("Sheet2")

    expect(page.locator("#uploadCheckBody")).to_contain_text("Gelezen van blad 'Sheet2'")
    expect(page.locator("#uploadCheckBody")).to_contain_text("(blad door jou gekozen)")
    assert month_row(page, 0) == ["Som in het bestand", "1.000", "1.001", "1.002"]
    expect(page.locator("#uploadCheckOk")).to_be_enabled()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden()
    ids_after, active = server_sessions(prepared)
    assert len(ids_after - ids_before) == 1 and active in ids_after - ids_before
    stored = stored_sessions(prepared)[active]
    assert stored["extract_files"]["forecast_sheet"] == "Sheet2"
    assert stored["extract_files"]["forecast"].endswith("forecast_two_sheets.xlsx")
    assert page.js_errors == []

    # The instance calculates from the sheet that was chosen.
    calculated = requests.post(prepared["base"] + "/api/calculate", timeout=600, json={
        "planning_month": prepared["start"], "months_actuals": 12,
        "months_forecast": prepared["horizon"]})
    assert calculated.ok and calculated.json().get("success"), calculated.text
    results = requests.get(prepared["base"] + "/api/results", timeout=TIMEOUT).json()
    line = next(key for key in results["results"] if key.strip().startswith("01"))
    demand = next(row for row in results["results"][line]
                  if str(row["material_number"]) == prepared["product"])
    assert demand["values"][prepared["start"]] == 1000.0


def test_the_pop_up_shows_the_forecast_file_with_how_the_server_read_it(check_page, prepared):
    """The real reader and the real master data, drawn over the real workbook:
    the header row, the material, the columns the plan reads and what becomes
    of the material row."""
    page = check_page
    wanted = add_months(prepared["start"], 1)
    choose(page, prepared)
    page.fill("#planningMonth", wanted)

    page.evaluate("uploadMultiFiles()")

    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-sheet", "Blad1")
    rows = page.locator("#uploadCheckGrid tbody tr")
    expect(rows.nth(0).locator("td.uc-g-role")).to_have_text("kopregel")
    expect(rows.nth(1).locator("td.uc-g-role")).to_have_text("gepland")
    meaning = page.locator("#uploadCheckGrid thead tr.uc-g-meaning th[data-c]")
    expect(meaning.nth(0)).to_have_text("materiaal")
    # The file starts in the master data's month; the plan one month later.
    expect(meaning.nth(1)).not_to_contain_text("▸")
    expect(meaning.nth(2)).to_contain_text("▸")
    expect(rows.nth(1).locator("td[data-c='2']")).to_have_class(re.compile("uc-c-plan"))
    horizon = prepared["horizon"]
    last = add_months(wanted, horizon - 1)
    expect(page.locator("#uploadCheckPlanColumns")).to_contain_text(
        f"Het plan ({month_name(wanted)} t/m {month_name(last)}) leest kolom C t/m ")

    rows.nth(1).locator("td[data-c='2']").hover()

    expect(page.locator("#uploadCheckCellInfo")).to_have_text(
        f"Cel C2: “20”. Materiaal {prepared['product']} {prepared['product_name']}. "
        f"Kolom C: {month_name(wanted)} → planningsmaand {month_name(wanted)}. Gaat het plan in.")
    page.locator("#uploadCheckCancel").click()
    assert page.js_errors == []


def test_the_bom_and_the_stock_are_shown_with_the_reading_of_the_real_loader(check_page, prepared):
    page = check_page
    choose(page, prepared)
    page.fill("#planningMonth", prepared["start"])

    page.evaluate("uploadMultiFiles()")

    tabs = page.locator("#uploadCheckFileTabs .uc-file-tab")
    expect(tabs).to_have_count(4)
    page.locator("#uploadCheckFileTabs .uc-file-tab[data-file='bom']").click()
    rows = page.locator("#uploadCheckGrid tbody tr")
    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-file", "bom")
    expect(rows.nth(0).locator("td.uc-g-role")).to_have_text("kopregel")
    expect(rows.nth(1).locator("td.uc-g-role")).to_have_text("gelezen")
    page.locator("#uploadCheckFileTabs .uc-file-tab[data-file='stock']").click()
    expect(page.locator("#uploadCheckGrid")).to_have_attribute("data-file", "stock")
    expect(rows.nth(1).locator("td.uc-g-role")).to_have_text("in de planning")
    page.locator("#uploadCheckCancel").click()
    assert page.js_errors == []


def test_after_the_check_the_planner_starts_from_a_clean_slate(check_page, prepared):
    """Planning months without a forecast column are ticked off in the check.
    Every calculation then gives its warning about them, and the results do
    not show it again: the session keeps it as seen."""
    page = check_page
    choose(page, prepared, forecast="forecast_later")
    page.fill("#planningMonth", prepared["start"])
    page.fill("#uploadSessionName", "Schone lei")
    page.evaluate("uploadMultiFiles()")
    expect(page.locator("#uploadCheckAck")).to_be_visible()
    page.locator("#uploadCheckAck").check()

    page.locator("#uploadCheckOk").click()

    expect(page.locator("#uploadCheckModal")).to_be_hidden(timeout=30000)
    expect(page.locator("#appNotice")).not_to_contain_text("Let op")
    active = server_sessions(prepared)[1]
    meta = stored_sessions(prepared)[active]["metadata"]
    calculated = requests.post(prepared["base"] + "/api/calculate", timeout=600, json={
        "planning_month": meta["planning_month"], "months_actuals": meta["months_actuals"],
        "months_forecast": meta["months_forecast"]})
    assert calculated.ok and calculated.json().get("success"), calculated.text
    results = requests.get(prepared["base"] + "/api/results", timeout=TIMEOUT).json()
    assert not any("geen kolom voor" in w["message"] for w in results["load_warnings"])
    seen = stored_sessions(prepared)[active]["metadata"]["acknowledged"]["load_warnings"]
    assert any("geen kolom voor" in message for _source, message in seen)
    assert page.js_errors == []
