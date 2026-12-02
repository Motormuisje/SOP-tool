"""Botenplanning: een order intrekken en teruggeven, in het scherm.

Een ontvangst die de planning rekent zonder dat er een boot is afgesproken,
is een order van de planning. De planner kan haar intrekken: de ontvangst van
die maand ligt dan vast op nul, voor elke instantie. De rekenregels zelf staan
in tests/test_boat_plan.py; hier gaat het om het scherm en om de hele keten
(invoer, masterdata, herberekening, markering in Planning).
"""

import pytest
import requests
from playwright.sync_api import expect

pytestmark = [pytest.mark.browser]

TIMEOUT = 180


def _ensure_store(server, golden_fixture_path):
    status = requests.get(server["base_url"] + "/api/master_data", timeout=TIMEOUT).json()
    if status.get("exists"):
        return
    with golden_fixture_path.open("rb") as workbook:
        response = requests.post(
            server["base_url"] + "/api/master_data/import",
            files={"file": (golden_fixture_path.name, workbook)},
            data={"confirm": "true"}, timeout=600)
    assert response.ok and response.json().get("success"), response.text


@pytest.fixture
def boats_page(page, own_server, golden_fixture_path):
    _ensure_store(own_server, golden_fixture_path)
    js_errors = []

    def collect(message):
        if message.type == "error" and not message.text.startswith("Failed to load resource:"):
            js_errors.append(message.text)

    page.on("console", collect)
    response = page.goto(own_server["base_url"], wait_until="networkidle")
    assert response is not None and response.ok
    expect(page.locator("#busyOverlay")).to_have_class("hidden", timeout=60000)
    with page.expect_response(lambda r: r.url.endswith("/api/boat_plan") and r.ok):
        page.evaluate("() => window.showTab && window.showTab('boats')")
    page.wait_for_function("() => document.querySelectorAll('#boatsTable tbody tr').length > 0", timeout=30000)
    page.js_errors = js_errors
    page.server = own_server
    return page


def _row(base_url, material):
    view = requests.get(base_url + "/api/boat_plan", timeout=TIMEOUT).json()
    return view, next(r for r in view["rows"] if r["material"] == material)


def _save_and_wait(page, material, period, expected):
    """Opslaan en herberekenen; wachten tot het scherm de nieuwe stand van die maand toont."""
    with page.expect_response(lambda r: r.url.endswith("/api/boat_plan") and r.request.method == "POST" and r.ok):
        page.click("#boatsSaveBtn")
    page.wait_for_function(
        """([material, period, expected]) => {
            const row = ((_boatState.data || {}).rows || []).find(r => r.material === material);
            if (!row || _boatState.saving || _boatHasChanges() || _boatState.data.stale) return false;
            const stored = row.boats[period];
            return expected === null ? stored === undefined : stored === expected;
        }""", arg=[material, period, expected], timeout=240000)
    expect(page.locator("#busyOverlay")).to_have_class("hidden", timeout=60000)


def test_an_order_of_the_planning_can_be_withdrawn_and_given_back(boats_page):
    page = boats_page
    base_url = page.server["base_url"]
    target = page.evaluate(
        """() => {
            const button = document.querySelector('#boatsTable [data-boat-withdraw]');
            if (!button) return null;
            const input = button.closest('td').querySelector('input[data-boat-material]');
            return { material: input.dataset.boatMaterial, period: input.dataset.boatPeriod };
        }""")
    assert target, "geen ontvangst zonder boot in deze fixture"
    material, period = target["material"], target["period"]
    _view, before = _row(base_url, material)
    assert before["receipt"][period] > 0 and period not in before["boats"]
    cell = f'#boatsTable input[data-boat-material="{material}"][data-boat-period="{period}"]'
    try:
        # Intrekken: het veld staat op 0, de maand zegt 'ingetrokken', er is iets op te slaan.
        page.locator(cell).locator("xpath=..").locator("[data-boat-withdraw]").click()
        expect(page.locator(cell)).to_have_value("0")
        expect(page.locator(cell).locator("xpath=..").locator("[data-boat-out]")).to_be_visible()
        expect(page.locator("#boatsSaveBtn")).to_be_enabled()

        _save_and_wait(page, material, period, 0)
        _view, after = _row(base_url, material)
        assert after["boats"][period] == 0.0
        assert after["receipt"][period] == 0.0, "de planning rekent de ingetrokken order nog"
        assert after["stale"] is False
        # Planning markeert de maand als ingetrokken order, niet als boot.
        assert page.evaluate(
            "([m, p]) => [_isBoatOutCell('06. Purchase receipt', m, p, null), _isBoatCell('06. Purchase receipt', m, p, null)]",
            [material, period]) == [True, False]
        expect(page.locator(cell)).to_have_value("0")
        expect(page.locator(cell).locator("xpath=..").locator("[data-boat-withdraw]")).to_have_count(0)

        # Teruggeven: het veld is leeg en de planning rekent de maand weer zelf.
        page.locator(cell).locator("xpath=..").locator("[data-boat-restore]").click()
        expect(page.locator(cell)).to_have_value("")
        _save_and_wait(page, material, period, None)
        _view, back = _row(base_url, material)
        assert period not in back["boats"]
        assert back["receipt"][period] == pytest.approx(before["receipt"][period])
        assert page.evaluate("([m, p]) => _isBoatOutCell('06. Purchase receipt', m, p, null)", [material, period]) is False
    finally:
        view, row = _row(base_url, material)
        if period in row["boats"]:
            requests.post(base_url + "/api/boat_plan", timeout=TIMEOUT,
                          json={"base_version": view["version"], "boats": {material: {period: None}}})
    assert page.js_errors == []


def test_typing_zero_withdraws_and_an_empty_field_gives_the_month_back(boats_page):
    """0 en leeg zijn twee verschillende standen: 0 trekt de order in, leeg
    laat de planning zelf rekenen. Zonder opslaan verandert er niets."""
    page = boats_page
    base_url = page.server["base_url"]
    first = page.locator("#boatsTable input[data-boat-material]").first
    material = first.get_attribute("data-boat-material")
    period = first.get_attribute("data-boat-period")
    version = requests.get(base_url + "/api/boat_plan", timeout=TIMEOUT).json()["version"]
    cell = f'#boatsTable input[data-boat-material="{material}"][data-boat-period="{period}"]'

    page.fill(cell, "0")
    page.locator(cell).press("Tab")
    expect(page.locator(cell)).to_have_value("0")
    assert page.evaluate("([m, p]) => _boatState.boats[m][p]", [material, period]) == 0
    expect(page.locator(cell).locator("xpath=..").locator("[data-boat-out]")).to_be_visible()

    page.fill(cell, "")
    page.locator(cell).press("Tab")
    expect(page.locator(cell)).to_have_value("")
    assert page.evaluate("() => _boatHasChanges()") is False
    expect(page.locator("#boatsSaveBtn")).to_be_disabled()

    page.fill(cell, "-5")
    page.locator(cell).press("Tab")
    assert page.evaluate("() => _boatHasChanges()") is False
    assert requests.get(base_url + "/api/boat_plan", timeout=TIMEOUT).json()["version"] == version
    assert page.js_errors == []
