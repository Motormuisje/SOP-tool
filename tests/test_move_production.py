"""Productie van een product naar een andere maand leggen (/api/move_production).

De actie is twee gewone bewerkingen van het productieplan (lijn 06) in één
stap. Deze testen draaien op de echte rekenkern: wat hier telt, is wat de
motor ervan maakt.
"""

import math

import pytest
from flask import Flask

from modules.inventory_engine import ceiling_multiple
from modules.models import LineType
from modules.planning_engine import PlanningEngine
from ui.pending_edits import aux_str
from ui.routes.edits import create_edits_blueprint
from ui.state_snapshot import restore_engine_state
from ui.volume_change import apply_volume_change

L06 = LineType.PRODUCTION_PLAN.value


def _build_engine(golden_fixture_path):
    engine = PlanningEngine(
        str(golden_fixture_path),
        planning_month="2025-12",
        months_actuals=11,
        months_forecast=12,
    )
    engine.run()
    return engine


def _make_app(engine, apply=apply_volume_change):
    sess = {
        "id": "move", "engine": engine, "pending_edits": {},
        "undo_stack": [], "redo_stack": [], "value_aux_overrides": {},
        "capacity_overrides": {}, "inventory_overrides": {},
    }
    saved = []

    def crash(*a, **k):
        raise RuntimeError("unexpected callback in move test")

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(create_edits_blueprint(
        lambda: (sess, engine),
        set(),
        {},
        apply,
        crash,                                   # ensure_reset_baseline
        crash,                                   # recalculate_value_results
        lambda: saved.append(True),              # save_sessions_to_disk
        crash,                                   # valuation_params_from_config
        lambda eng, snap: restore_engine_state(eng, snap, {}),
        crash, crash, crash,
    ))
    return app, sess, saved


@pytest.fixture(scope="module")
def untouched_engine(golden_fixture_path):
    """Eén berekening voor de testen die niets mogen veranderen (en dat ook nagaan)."""
    return _build_engine(golden_fixture_path)


def _row(engine, material, line=L06):
    return next(r for r in engine.results.get(line, []) if str(r.material_number) == material)


def _plan(engine, material):
    return dict(_row(engine, material).values)


def _candidate(engine, gap=1):
    """Een geproduceerd product met productie in twee maanden die ``gap``
    maanden uit elkaar liggen, en met ruimte voor een deelverplaatsing."""
    periods = list(engine.data.periods)
    for row in engine.results.get(L06, []):
        material = str(row.material_number)
        batch = engine.data.get_production_ceiling(material)
        for i in range(len(periods) - gap):
            a, b = row.values.get(periods[i], 0.0), row.values.get(periods[i + gap], 0.0)
            if a > 5 * batch and b > 5 * batch and not row.manual_edits:
                return material, periods[i], periods[i + gap], batch
    pytest.skip("geen geschikt product in de fixture")


def _state(engine, sess):
    # De hulpkolom in haar bewaarde vorm (tekst): terugzetten na een mislukte
    # stap schrijft haar zo terug, en dat is voor het plan hetzelfde.
    # De bewerkingen per maand als eigen kopie: een volgende bewerking van
    # dezelfde cel past dat woordenboek ter plaatse aan, en dan zou de stand
    # 'van ervoor' achteraf mee veranderen.
    return ({lt: [(r.material_number, aux_str(r.aux_column), dict(r.values),
                   {period: dict(edit) for period, edit in r.manual_edits.items()}) for r in rows]
             for lt, rows in engine.results.items()},
            dict(sess["pending_edits"]), list(sess["undo_stack"]), list(sess["redo_stack"]))


def test_moving_later_fixes_both_months_and_is_one_undo_step(golden_fixture_path):
    engine = _build_engine(golden_fixture_path)
    app, sess, saved = _make_app(engine)
    client = app.test_client()
    material, first, second, _batch = _candidate(engine)
    before = _plan(engine, material)

    resp = client.post("/api/move_production", json={
        "material": material, "from_period": first, "to_period": second})
    body = resp.get_json()
    assert resp.status_code == 200, body
    move = body["move"]
    after = _plan(engine, material)
    # Alles uit de eerste maand staat in de tweede; beide liggen vast.
    assert after[first] == 0.0
    assert after[second] == pytest.approx(before[first] + before[second])
    assert set(_row(engine, material).manual_edits) == {first, second}
    assert move["source_fixed"] and move["target_fixed"]
    assert (move["source_before"], move["source_after"]) == (before[first], 0.0)
    assert move["target_after"] == pytest.approx(after[second])
    assert saved
    # De volledige stand komt mee, zoals bij elke bewerking.
    assert {"results", "value_results", "consolidation"} <= set(body)

    # Eén stap terug: het plan van vóór de verplaatsing, en niets meer vast.
    assert len(sess["undo_stack"]) == 2 and len({e["group_id"] for e in sess["undo_stack"]}) == 1
    assert client.post("/api/undo").status_code == 200
    assert _plan(engine, material) == pytest.approx(before)
    assert not _row(engine, material).manual_edits
    assert sess["undo_stack"] == [] and not sess["pending_edits"]
    # En één stap opnieuw.
    assert client.post("/api/redo").status_code == 200
    assert _plan(engine, material) == pytest.approx(after)
    assert set(_row(engine, material).manual_edits) == {first, second}


def test_moving_earlier_fixes_both_months_too(golden_fixture_path):
    """De eerdere maand eerst bewerken zou de motor de latere al laten
    bijsturen; die tweede bewerking 'verandert dan niets' en ligt niet vast.
    Daarom bewerkt de route de latere maand eerst."""
    engine = _build_engine(golden_fixture_path)
    app, sess, _ = _make_app(engine)
    material, first, second, _batch = _candidate(engine)
    before = _plan(engine, material)

    resp = app.test_client().post("/api/move_production", json={
        "material": material, "from_period": second, "to_period": first})
    assert resp.status_code == 200, resp.get_json()
    after = _plan(engine, material)
    assert after[second] == 0.0
    assert after[first] == pytest.approx(before[first] + before[second])
    assert set(_row(engine, material).manual_edits) == {first, second}
    assert resp.get_json()["move"]["source_fixed"] and resp.get_json()["move"]["target_fixed"]


def test_a_part_is_rounded_up_to_the_batch_like_any_edit(golden_fixture_path):
    engine = _build_engine(golden_fixture_path)
    app, _, _ = _make_app(engine)
    material, first, second, batch = _candidate(engine)
    before = _plan(engine, material)
    quantity = 2.5 * batch                       # geen veelvoud van de batch

    resp = app.test_client().post("/api/move_production", json={
        "material": material, "from_period": second, "to_period": first, "quantity": quantity})
    assert resp.status_code == 200, resp.get_json()
    move = resp.get_json()["move"]
    after = _plan(engine, material)
    assert after[second] == pytest.approx(ceiling_multiple(before[second] - quantity, batch))
    assert after[first] == pytest.approx(ceiling_multiple(before[first] + quantity, batch))
    assert move["quantity"] == pytest.approx(quantity) and move["batch"] == batch
    # Wat er in het plan staat, is een veelvoud van de batch.
    for period in (first, second):
        assert math.isclose(after[period] / batch, round(after[period] / batch), abs_tol=1e-6)


def test_the_answer_says_where_the_stock_runs_short(golden_fixture_path):
    """Later leggen haalt de productie weg uit een maand met vraag: de voorraad
    van dat product zakt daar. Het antwoord noemt die maand; er wordt niets
    geweigerd."""
    engine = _build_engine(golden_fixture_path)
    app, _, _ = _make_app(engine)
    material, first, second, _batch = _candidate(engine)
    stock_before = dict(_row(engine, material, LineType.INVENTORY.value).values)

    resp = app.test_client().post("/api/move_production", json={
        "material": material, "from_period": first, "to_period": second})
    assert resp.status_code == 200, resp.get_json()
    flags = resp.get_json()["move"]["stock_flags"]
    stock_after = dict(_row(engine, material, LineType.INVENTORY.value).values)
    assert stock_after[first] < stock_before[first]
    targets = dict(_row(engine, material, LineType.MIN_TARGET_STOCK.value).values)
    for period, stock in stock_after.items():
        expected = "tekort" if stock < 0 else "onder_doel" if stock < targets.get(period, 0.0) - 1e-9 else None
        assert (flags.get(period) or {}).get("level") == expected, period
    assert first in flags                        # de maand waar de productie wegging


def test_free_months_are_recalculated_by_the_engine(golden_fixture_path):
    """Alleen de bron- en de doelmaand liggen vast. Ligt er een maand tussen,
    dan rekent de motor die zelf opnieuw uit: ze vult het tekort aan dat de
    lege bronmaand achterlaat. Wat er daardoor te veel ligt, haalt de motor
    weer weg uit de eerste vrije maand ná de doelmaand, als die er is."""
    engine = _build_engine(golden_fixture_path)
    app, _, _ = _make_app(engine)
    material, first, third, _batch = _candidate(engine, gap=2)
    periods = list(engine.data.periods)
    middle = periods[periods.index(first) + 1]
    before = _plan(engine, material)

    resp = app.test_client().post("/api/move_production", json={
        "material": material, "from_period": first, "to_period": third})
    assert resp.status_code == 200, resp.get_json()
    after = _plan(engine, material)
    row = _row(engine, material)
    assert set(row.manual_edits) == {first, third} and middle not in row.manual_edits
    assert after[first] == 0.0 and after[third] == pytest.approx(before[first] + before[third])
    # De tussenmaand vult het tekort aan dat de lege bronmaand achterlaat.
    assert after[middle] > before[middle]
    # Er verdwijnt nooit productie: het totaal over de horizon blijft minstens gelijk.
    assert sum(after.values()) >= sum(before.values()) - 1e-6


@pytest.mark.parametrize("body, fragment", [
    ({"material": "", "from_period": "A", "to_period": "B"}, "product"),
    ({"material": "M", "from_period": "1999-01", "to_period": "B"}, "horizon"),
    ({"material": "M", "from_period": "A", "to_period": "A"}, "dezelfde maand"),
    ({"material": "BESTAAT-NIET", "from_period": "A", "to_period": "B"}, "geen productieplan"),
    ({"material": "M", "from_period": "A", "to_period": "B", "quantity": "veel"}, "getal"),
    ({"material": "M", "from_period": "A", "to_period": "B", "quantity": True}, "getal"),
    ({"material": "M", "from_period": "A", "to_period": "B", "quantity": float("nan")}, "getal"),
    ({"material": "M", "from_period": "A", "to_period": "B", "quantity": 0}, "groter dan nul"),
    ({"material": "M", "from_period": "A", "to_period": "B", "quantity": -5}, "groter dan nul"),
    ({"material": "M", "from_period": "A", "to_period": "B", "quantity": 1e12}, "meer dan dat"),
    ({"material": "M", "from_period": "A", "to_period": "B", "quantity": 1e-6}, "minder dan één batch"),
])
def test_refusals_change_nothing(untouched_engine, body, fragment):
    engine = untouched_engine
    app, sess, saved = _make_app(engine)
    material, first, second, _batch = _candidate(engine)
    fill = {"M": material, "A": first, "B": second}
    body = {k: fill.get(v, v) if isinstance(v, str) else v for k, v in body.items()}
    before = _state(engine, sess)

    resp = app.test_client().post("/api/move_production", data=__import__("json").dumps(body),
                                  content_type="application/json")
    assert resp.status_code == 400, resp.get_json()
    assert fragment in resp.get_json()["error"], resp.get_json()
    assert _state(engine, sess) == before and not saved


def test_a_month_without_production_cannot_be_the_source(golden_fixture_path):
    engine = _build_engine(golden_fixture_path)
    app, sess, _ = _make_app(engine)
    periods = list(engine.data.periods)
    row = next((r for r in engine.results.get(L06, [])
                if any(r.values.get(p, 0.0) <= 0 for p in periods) and any(r.values.get(p, 0.0) > 0 for p in periods)), None)
    if row is None:
        pytest.skip("elk product produceert elke maand")
    empty = next(p for p in periods if row.values.get(p, 0.0) <= 0)
    other = next(p for p in periods if p != empty)
    resp = app.test_client().post("/api/move_production", json={
        "material": str(row.material_number), "from_period": empty, "to_period": other})
    assert resp.status_code == 400 and "geen productie" in resp.get_json()["error"]
    assert not sess["pending_edits"]


def test_a_failure_halfway_leaves_nothing_behind(golden_fixture_path):
    """De tweede bewerking mislukt: de eerste mag dan niet blijven staan."""
    engine = _build_engine(golden_fixture_path)
    calls = []

    def failing_apply(sess, current_engine, *args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            from flask import jsonify
            resp = jsonify({"error": "kunstmatige weigering"})
            resp.status_code = 409
            return resp
        return apply_volume_change(sess, current_engine, *args, **kwargs)

    app, sess, saved = _make_app(engine, apply=failing_apply)
    material, first, second, _batch = _candidate(engine)
    before = _state(engine, sess)

    resp = app.test_client().post("/api/move_production", json={
        "material": material, "from_period": first, "to_period": second})
    assert resp.status_code == 400
    assert "niets gewijzigd" in resp.get_json()["error"] and len(calls) == 2
    assert _state(engine, sess) == before and not saved

    def crashing_apply(sess, current_engine, *args, **kwargs):
        calls.append(args)
        if len(calls) == 4:
            raise RuntimeError("kunstmatige fout")
        return apply_volume_change(sess, current_engine, *args, **kwargs)

    app, sess, saved = _make_app(engine, apply=crashing_apply)
    app.config["PROPAGATE_EXCEPTIONS"] = False
    resp = app.test_client().post("/api/move_production", json={
        "material": material, "from_period": first, "to_period": second})
    assert resp.status_code == 500
    assert _state(engine, sess) == before and not saved


def test_a_move_equals_the_two_edits_made_by_hand(golden_fixture_path):
    """De actie is niets anders dan twee bewerkingen van lijn 06, de latere
    maand eerst: hetzelfde plan, cel voor cel."""
    moved = _build_engine(golden_fixture_path)
    by_hand = _build_engine(golden_fixture_path)
    app, _, _ = _make_app(moved)
    _, sess_hand, _ = _make_app(by_hand)
    material, first, second, _batch = _candidate(moved)
    before = _plan(moved, material)

    assert app.test_client().post("/api/move_production", json={
        "material": material, "from_period": first, "to_period": second}).status_code == 200

    aux = _row(by_hand, material).aux_column
    with Flask(__name__).test_request_context():
        apply_volume_change(sess_hand, by_hand, L06, material, second, before[first] + before[second],
                            aux_column=aux, push_undo=False)
        apply_volume_change(sess_hand, by_hand, L06, material, first, 0.0, aux_column=aux, push_undo=False)

    for lt in moved.results:
        left = {(r.material_number, r.aux_column): r.values for r in moved.results[lt]}
        right = {(r.material_number, r.aux_column): r.values for r in by_hand.results.get(lt, [])}
        assert left.keys() == right.keys(), lt
        for key in left:
            assert left[key] == pytest.approx(right[key], nan_ok=True), (lt, key)


def test_a_month_that_falls_back_to_its_original_is_refused(golden_fixture_path):
    """De bronmaand had al een handmatige bewerking en komt door de
    verplaatsing precies op haar oorspronkelijke waarde uit. Dat geldt als
    'terug naar het origineel': ze ligt niet meer vast en de motor rekent haar
    opnieuw uit, zodat er meer uit de bron verdwijnt dan er gevraagd is. Dan
    liever niets doen en zeggen waarom."""
    engine = _build_engine(golden_fixture_path)
    app, sess, saved = _make_app(engine)
    material, first, second, batch = _candidate(engine)
    before = _plan(engine, material)
    extra = 3 * batch
    aux = _row(engine, material).aux_column
    with app.test_request_context():
        apply_volume_change(sess, engine, L06, material, second, before[second] + extra, aux_column=aux)
    edited = _state(engine, sess)
    assert _plan(engine, material)[second] == pytest.approx(before[second] + extra)

    # Precies het extra terug naar de eerdere maand: de bron komt op haar origineel.
    resp = app.test_client().post("/api/move_production", json={
        "material": material, "from_period": second, "to_period": first, "quantity": extra})
    assert resp.status_code == 400, resp.get_json()
    assert "oorspronkelijke waarde" in resp.get_json()["error"]
    assert _state(engine, sess) == edited and not saved

    # Een andere hoeveelheid komt niet op het origineel uit en lukt gewoon.
    resp = app.test_client().post("/api/move_production", json={
        "material": material, "from_period": second, "to_period": first, "quantity": 2 * batch})
    assert resp.status_code == 200, resp.get_json()
    after = _plan(engine, material)
    assert after[second] == pytest.approx(before[second] + extra - 2 * batch)
    assert after[first] == pytest.approx(before[first] + 2 * batch)
    assert set(_row(engine, material).manual_edits) == {first, second}


def test_moving_there_and_back_restores_the_plan(golden_fixture_path):
    """Heen en terug komt elke maand op haar origineel uit en ligt er niets
    meer vast: dat is geen weigering, want het plan zegt wat er gevraagd is."""
    engine = _build_engine(golden_fixture_path)
    app, sess, _ = _make_app(engine)
    client = app.test_client()
    material, first, second, _batch = _candidate(engine)
    before = _plan(engine, material)
    assert client.post("/api/move_production", json={
        "material": material, "from_period": first, "to_period": second}).status_code == 200
    back = client.post("/api/move_production", json={
        "material": material, "from_period": second, "to_period": first, "quantity": before[first]})
    assert back.status_code == 200, back.get_json()
    assert _plan(engine, material) == pytest.approx(before)
    assert not _row(engine, material).manual_edits and not sess["pending_edits"]
    assert back.get_json()["move"]["source_fixed"] is False


def test_an_edit_on_a_capacity_line_keeps_its_marker_through_a_move(golden_fixture_path):
    """De herberekening na een groep bouwt de capaciteitsregels opnieuw op.
    Zonder de markeringen terug te hangen, draagt het antwoord geen bewerking
    meer op lijn 09; de pagina bouwt haar lijst uit dat antwoord op en vervangt
    daarmee de bewaarde lijst, en na een herstart is de bewerking weg."""
    engine = _build_engine(golden_fixture_path)
    app, sess, _ = _make_app(engine)
    line = LineType.AVAILABLE_CAPACITY.value
    capacity = next(r for r in engine.results[line] if r.values)
    period = list(engine.data.periods)[0]
    with app.test_request_context():
        resp = apply_volume_change(sess, engine, line, str(capacity.material_number), period,
                                   float(capacity.values[period]) * 0.5, aux_column=capacity.aux_column)
        assert resp.get_json()["success"]
    key = next(k for k in sess["pending_edits"] if k.startswith(line))

    def marker(results=None):
        if results is None:
            rows = engine.results[line]
            return next(dict(r.manual_edits) for r in rows if str(r.material_number) == str(capacity.material_number))
        return next(r["manual_edits"] for r in results[line]
                    if str(r["material_number"]) == str(capacity.material_number))

    assert period in marker()
    material, first, second, _batch = _candidate(engine)
    client = app.test_client()
    moved = client.post("/api/move_production", json={
        "material": material, "from_period": first, "to_period": second})
    assert moved.status_code == 200, moved.get_json()
    assert period in marker() and period in marker(moved.get_json()["results"])
    assert key in sess["pending_edits"]
    # Hetzelfde na ongedaan maken, opnieuw doen en een gewone bulkbewerking.
    for step in ("/api/undo", "/api/redo"):
        body = client.post(step).get_json()
        assert period in marker() and period in marker(body["results"]), step
    demand = next(r for r in engine.results[LineType.DEMAND_FORECAST.value] if r.values.get(period))
    bulk = client.post("/api/update_volume_bulk", json={"cells": [
        {"line_type": LineType.DEMAND_FORECAST.value, "material_number": demand.material_number,
         "aux_column": demand.aux_column or "", "period": period, "new_value": demand.values[period] + 10},
        {"line_type": LineType.DEMAND_FORECAST.value, "material_number": demand.material_number,
         "aux_column": demand.aux_column or "", "period": second, "new_value": demand.values.get(second, 0.0) + 10},
    ]})
    assert bulk.status_code == 200, bulk.get_json()
    assert period in marker(bulk.get_json()["results"])


def test_the_banner_undo_only_undoes_the_move_itself(golden_fixture_path):
    """De knop 'Ongedaan maken' in de melding noemt de groep van de
    verplaatsing. Is er intussen iets anders bewerkt, dan is de verplaatsing
    niet meer de laatste stap en mag de knop niet die andere bewerking
    terugdraaien."""
    engine = _build_engine(golden_fixture_path)
    app, sess, _ = _make_app(engine)
    client = app.test_client()
    material, first, second, _batch = _candidate(engine)
    before = _plan(engine, material)
    moved = client.post("/api/move_production", json={
        "material": material, "from_period": first, "to_period": second}).get_json()
    group = moved["group_id"]
    assert group and all(e["group_id"] == group for e in sess["undo_stack"])

    demand = next(r for r in engine.results[LineType.DEMAND_FORECAST.value] if r.values.get(first))
    with app.test_request_context():
        apply_volume_change(sess, engine, LineType.DEMAND_FORECAST.value, demand.material_number, first,
                            demand.values[first] + 25.0, aux_column=demand.aux_column)
    stack = list(sess["undo_stack"])
    refused = client.post("/api/undo", json={"expect_group_id": group})
    assert refused.status_code == 409 and refused.get_json()["not_last"] is True
    assert sess["undo_stack"] == stack and _plan(engine, material)[first] == 0.0

    # De gewone knop maakt de laatste bewerking ongedaan; daarna is de verplaatsing weer de laatste.
    assert client.post("/api/undo").status_code == 200
    assert client.post("/api/undo", json={"expect_group_id": group}).status_code == 200
    assert _plan(engine, material) == pytest.approx(before)


def test_a_move_from_a_page_showing_another_instance_is_refused(untouched_engine):
    engine = untouched_engine
    app, sess, saved = _make_app(engine)
    material, first, second, _batch = _candidate(engine)
    before = _state(engine, sess)
    resp = app.test_client().post("/api/move_production", json={
        "material": material, "from_period": first, "to_period": second, "session_id": "een-andere"})
    assert resp.status_code == 409 and resp.get_json()["session_changed"] is True
    assert _state(engine, sess) == before and not saved
