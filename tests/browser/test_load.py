from playwright.sync_api import expect


# Selector inventory:
# - #planTableScroll: stable planning table viewport in ui/templates/index.html.
#   ui/static/sop_planning.js also uses it as a walkthrough fallback target.
# - #planBody: stable planning tbody used by ui/static/sop_planning.js for
#   dependency highlighting and active edit lookups.
# - #planBody tr[data-material][data-linetype]: rows created by
#   renderPlanningTable in ui/templates/index.html; the same data attributes are
#   read by ui/static/sop_planning.js when resolving row/cell dependencies.
# - #planBody td[data-tt="val"][data-period]: period value cells created by
#   renderPlanningTable; ui/static/sop_planning.js reads data-period for
#   dependency highlighting and edit targeting.
# - #planHead th: stable planning header target from renderPlanningTable. Header
#   cells do not carry data-period attributes, so tests compare visible text.
# - #calcBtn: calculate button ID from ui/templates/index.html. Segment 1 uses
#   API pre-seeding in the server fixture, so the test does not click it.
# - #busyOverlay: app-level loading overlay declared in ui/templates/index.html.
#   It is controlled by setBusy() while calculate/load operations run.
# - button.tab-btn[onclick*="showTab('planning'"]: stable Planning tab button
#   from ui/templates/index.html; role/name matching also catches Values Planning.


def _open_planning_tab(page):
    page.locator("button.tab-btn[onclick*=\"showTab('planning'\"]").click()
    expect(page.locator("#planning-tab")).to_be_visible()


def _planning_rows(page):
    return page.locator("#planBody tr[data-material][data-linetype]")


# De walkthroughs, in de volgorde van de keuzelijst: Start en dan één per tabblad.
WALKTHROUGHS = ["start", "dashboard", "planning", "values", "capacity", "fte", "inzet",
                "inventory", "boats", "mom", "log", "config"]

# Wat een stap op het scherm zet: het aangewezen onderdeel en de plaats van het paneel.
_WALKTHROUGH_STATE = """() => {
    const panel = document.getElementById('walkthroughPanel');
    const target = document.querySelector('.walkthrough-target');
    const p = panel.getBoundingClientRect();
    return {
        title: panel.querySelector('.walkthrough-title').textContent.trim(),
        next: panel.querySelector('[data-wt-next]').textContent.trim(),
        target: target ? (target.id || target.tagName.toLowerCase()) : '',
        inside: p.left >= 0 && p.top >= 0 && p.right <= window.innerWidth + 1 && p.bottom <= window.innerHeight + 1,
        tab: _activeTabName,
    };
}"""


def _advance_walkthrough_until(page, title: str, tour: str, *, max_steps: int = 25):
    page.evaluate("(tour) => startWalkthrough(tour)", tour)
    panel = page.locator("#walkthroughPanel")
    title_locator = page.locator("#walkthroughPanel .walkthrough-title")
    expect(panel).to_be_visible()
    for _ in range(max_steps):
        if title_locator.inner_text().strip() == title:
            return
        page.locator("#walkthroughPanel [data-wt-next]").click()
        expect(panel).to_be_visible()
    raise AssertionError(f"Walkthrough did not reach step titled {title!r}")


def test_page_loads_without_errors(browser_page):
    page = browser_page

    # De titel is site-specifiek (hoofdrepo: "Apex Rainier Planning";
    # Winterswijk: "Apex Rainier — Winterswijk (NLK1)", enz.). Het merk is
    # het invariant — zo draait deze suite ook als overlay tegen de
    # site-uitgaven zonder hun bewuste identiteit fout te rekenen.
    import re
    expect(page).to_have_title(re.compile(r"^Apex Rainier"))
    expect(page.locator("#busyOverlay")).to_have_class("hidden")
    _open_planning_tab(page)
    expect(page.locator("#planTableScroll")).to_be_visible()
    expect(_planning_rows(page).nth(0)).to_be_visible(timeout=60000)

    assert page.js_errors == []


def test_walkthrough_edit_step_does_not_cover_planning_edit_button(browser_page):
    page = browser_page
    _advance_walkthrough_until(page, "Bewerken aanzetten", "planning")

    expect(page.locator("#planning-tab")).to_be_visible()
    expect(page.locator("#planning-tab .edit-mode-btn")).to_be_visible()
    page.wait_for_function(
        """() => {
            const panel = document.getElementById('walkthroughPanel');
            const target = document.querySelector('#planning-tab .edit-mode-btn');
            if (!panel || !target) return false;
            return target.classList.contains('walkthrough-target') && panel.dataset.wtFloating === '1';
        }"""
    )
    overlap = page.evaluate(
        """() => {
            const panel = document.getElementById('walkthroughPanel').getBoundingClientRect();
            const button = document.querySelector('#planning-tab .edit-mode-btn').getBoundingClientRect();
            const pad = 6;
            return !(
                panel.right + pad < button.left ||
                panel.left - pad > button.right ||
                panel.bottom + pad < button.top ||
                panel.top - pad > button.bottom
            );
        }"""
    )

    assert overlap is False
    assert page.js_errors == []


def test_walkthrough_reaches_machines_edit_step(browser_page):
    page = browser_page
    _advance_walkthrough_until(page, "Machines bewerken", "capacity")

    expect(page.locator("#capacity-tab")).to_be_visible()
    expect(page.locator("#machEditModeBtn")).to_be_visible()
    assert page.locator("#walkthroughPanel .walkthrough-body").inner_text().startswith("Klik Bewerken om OEE")
    page.wait_for_function("() => document.getElementById('machEditModeBtn').classList.contains('walkthrough-target')")
    assert page.js_errors == []


def test_walkthrough_price_step_targets_visible_editable_value_cell(browser_page):
    page = browser_page
    _advance_walkthrough_until(page, "Prijs aanpassen", "values")

    expect(page.locator("#values-tab")).to_be_visible()
    target = page.locator('#vpBody td.walkthrough-target.editable-cell[data-edit-kind="value-aux"]')
    expect(target).to_be_visible()
    assert target.get_attribute("data-tt") == "aux1"
    assert page.evaluate("document.body.classList.contains('edit-mode')")
    assert page.js_errors == []


def test_walkthrough_button_opens_a_chooser_with_one_walkthrough_per_tab(browser_page):
    """De knop Walkthrough opent een keuzelijst: Start en één walkthrough per
    tabblad, met het tabblad waar je staat gemarkeerd."""
    page = browser_page
    _open_planning_tab(page)
    page.locator('button[onclick="startWalkthrough()"]').click()

    buttons = page.locator("#walkthroughPanel .walkthrough-tours button")
    expect(buttons).to_have_count(len(WALKTHROUGHS))
    assert buttons.evaluate_all("els => els.map(e => e.dataset.wtTour)") == WALKTHROUGHS
    current = page.locator("#walkthroughPanel .walkthrough-tours button.current")
    assert current.evaluate_all("els => els.map(e => e.dataset.wtTour)") == ["planning"]
    # Geen tabblad zonder walkthrough: een nieuw tabblad hoort er een te krijgen.
    tabs = page.evaluate(
        "() => [...document.querySelectorAll('button.tab-btn')].map(b => b.getAttribute('onclick').split(\"'\")[1])")
    assert tabs and set(tabs) <= set(WALKTHROUGHS)

    page.locator('#walkthroughPanel [data-wt-tour="boats"]').click()
    page.wait_for_function(
        "() => (document.querySelector('#walkthroughPanel .walkthrough-kicker')?.textContent || '').includes('Botenplanning')")
    expect(page.locator("#boats-tab")).to_be_visible()
    page.locator("#walkthroughPanel [data-wt-menu]").click()
    expect(page.locator("#walkthroughPanel .walkthrough-tours")).to_be_visible()
    page.locator("#walkthroughPanel [data-wt-close]").click()
    expect(page.locator("#walkthroughPanel")).to_have_count(0)
    assert page.locator(".walkthrough-target").count() == 0
    assert page.js_errors == []


def test_every_walkthrough_step_points_at_something_visible(browser_page):
    """Elke stap van elke walkthrough wijst een zichtbaar onderdeel aan, op het
    eigen tabblad, met het paneel binnen het venster. Een stap die naar iets
    wijst dat niet (meer) bestaat, valt hier door de mand."""
    page = browser_page
    problems, steps = [], 0
    for tour in WALKTHROUGHS:
        page.evaluate("(tour) => startWalkthrough(tour)", tour)
        for index in range(40):
            page.wait_for_selector("#walkthroughPanel .walkthrough-title")
            try:
                page.wait_for_function("() => !!document.querySelector('.walkthrough-target')", timeout=4000)
            except Exception:
                pass                                    # geen doel: hieronder gemeld
            state = page.evaluate(_WALKTHROUGH_STATE)
            steps += 1
            where = f"{tour} {index + 1}. {state['title']}"
            if not state["target"]:
                problems.append(f"{where}: wijst niets aan")
            if not state["inside"]:
                problems.append(f"{where}: paneel buiten het venster")
            if tour != "start" and state["tab"] != tour:
                problems.append(f"{where}: staat op tabblad {state['tab']}")
            if state["next"] != "Volgende":
                break
            page.locator("#walkthroughPanel [data-wt-next]").click()
        else:
            raise AssertionError(f"walkthrough {tour} houdt niet op")
    page.evaluate("() => _wtClose()")

    assert steps >= 80
    assert problems == []
    assert page.js_errors == []


def test_last_step_leads_to_the_next_walkthrough_and_the_very_last_closes(browser_page):
    page = browser_page
    page.evaluate("() => startWalkthrough('log')")
    next_button = page.locator("#walkthroughPanel [data-wt-next]")
    expect(next_button).to_have_text("Volgende: Config")
    next_button.click()
    page.wait_for_function(
        "() => (document.querySelector('#walkthroughPanel .walkthrough-kicker')?.textContent || '').includes('Config')")
    expect(page.locator("#config-tab")).to_be_visible()
    for _ in range(20):
        label = page.locator("#walkthroughPanel [data-wt-next]").inner_text().strip()
        page.locator("#walkthroughPanel [data-wt-next]").click()
        if label == "Klaar":
            break
    else:
        raise AssertionError("de laatste walkthrough eindigt niet op Klaar")
    expect(page.locator("#walkthroughPanel")).to_have_count(0)
    assert page.js_errors == []


def test_calculate_renders_planning_table(browser_page):
    page = browser_page
    _open_planning_tab(page)
    rows = _planning_rows(page)
    demand_rows = page.locator('#planBody tr[data-linetype="01. Demand forecast"]')

    expect(rows.nth(0)).to_be_visible(timeout=60000)
    assert rows.count() > 0
    assert demand_rows.count() > 0
    expect(
        page.locator('#planBody td[data-tt="val"][data-period]').nth(0)
    ).to_be_visible()


def test_period_headers_match_planning_month(browser_page, browser_report):
    page = browser_page
    expected_periods = browser_page.server["expected_periods"]
    _open_planning_tab(page)

    expect(_planning_rows(page).nth(0)).to_be_visible(timeout=60000)
    header_texts = [text.strip() for text in page.locator("#planHead th").all_text_contents()]
    rendered_periods = header_texts[6:]

    browser_report["periods_rendered"] = rendered_periods
    browser_report["periods_expected"] = expected_periods

    assert rendered_periods == expected_periods
