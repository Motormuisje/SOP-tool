import copy
from types import SimpleNamespace

import pytest
from flask import Flask

from modules.models import LineType, PlanningRow
from ui.parsers import (
    format_purchased_and_produced,
    parse_purchased_and_produced,
    valuation_params_from_config,
)
from ui.routes.scenarios import create_scenarios_blueprint
from ui.state_snapshot import (
    build_pending_edits_from_results_snapshot,
    planning_row_from_snapshot,
    rebuild_volume_caches_from_results,
    row_key_from_obj,
)


pytestmark = pytest.mark.no_fixture


def _row(
    material_number="MAT-1",
    line_type=LineType.TOTAL_DEMAND.value,
    values=None,
    manual_edits=None,
):
    return PlanningRow(
        material_number=material_number,
        material_name=f"Name {material_number}",
        product_type="Bulk Product",
        product_family="Family",
        spc_product="SPC",
        product_cluster="Cluster",
        product_name="Product",
        line_type=line_type,
        values=values or {"2025-12": 10.0, "2026-01": 12.0},
        manual_edits=manual_edits or {},
    )


def _snapshot(row):
    return row.to_dict()


def _scenario(session_id, name, results=None, value_results=None, **overrides):
    scenario = {
        "id": name.lower(),
        "name": name,
        "session_id": session_id,
        "timestamp": f"2026-04-21T12:0{len(name)}:00",
        "edit_count": 0,
        "results": results or {},
        "value_results": value_results or {},
        "pending_edits": {},
        "value_aux_overrides": {},
        "valuation_params": {"1": 1.0},
        "purchased_and_produced": "MAT-1:0.25",
    }
    scenario.update(overrides)
    return scenario


@pytest.fixture
def scenarios_route_app(tmp_path):
    active = {"session_id": "session-a"}
    scenarios = {}
    sessions = {
        "session-a": {
            "id": "session-a",
            "pending_edits": {},
            "value_aux_overrides": {},
            "undo_stack": ["old"],
            "redo_stack": ["old"],
        },
        "session-b": {
            "id": "session-b",
            "pending_edits": {},
            "value_aux_overrides": {},
            "undo_stack": [],
            "redo_stack": [],
        },
    }
    engine = SimpleNamespace(
        results={
            LineType.TOTAL_DEMAND.value: [
                _row(
                    manual_edits={
                        "2025-12": {"original": 9.0, "new": 10.0},
                    }
                )
            ],
            LineType.INVENTORY.value: [_row(line_type=LineType.INVENTORY.value)],
        },
        value_results={
            LineType.CONSOLIDATION.value: [
                _row("ZZZZZZ_REVENUE", LineType.CONSOLIDATION.value, {"2025-12": 100.0})
            ]
        },
        data=SimpleNamespace(
            valuation_params=valuation_params_from_config({"1": 1.0}),
            purchased_and_produced={"MAT-1": 0.25},
        ),
    )

    # As in the app: a session dict carries its engine.
    sessions["session-a"]["engine"] = engine

    def get_active():
        return sessions.get(active["session_id"]), engine

    flask_app = Flask(__name__)
    flask_app.config["TESTING"] = True
    flask_app.register_blueprint(create_scenarios_blueprint(
        scenarios,
        sessions,
        lambda: active["session_id"],
        get_active,
        {"valuation_params": {"1": 1.0}, "purchased_and_produced": "MAT-1:0.25"},
        lambda: tmp_path / "exports",
        build_pending_edits_from_results_snapshot,
        planning_row_from_snapshot,
        rebuild_volume_caches_from_results,
        valuation_params_from_config,
        parse_purchased_and_produced,
        format_purchased_and_produced,
        row_key_from_obj,
    ))

    return SimpleNamespace(
        app=flask_app,
        client=flask_app.test_client(),
        active=active,
        scenarios=scenarios,
        sessions=sessions,
        engine=engine,
        export_dir=tmp_path / "exports",
    )


def test_list_scenarios_returns_only_active_session_sorted(scenarios_route_app):
    scenarios_route_app.scenarios["later"] = _scenario(
        "session-a",
        "Later",
        timestamp="2026-04-21T12:02:00",
    )
    scenarios_route_app.scenarios["earlier"] = _scenario(
        "session-a",
        "Earlier",
        timestamp="2026-04-21T12:01:00",
    )
    scenarios_route_app.scenarios["other"] = _scenario("session-b", "Other")

    response = scenarios_route_app.client.get("/api/scenarios")

    assert response.status_code == 200
    payload = response.get_json()
    assert [item["id"] for item in payload["scenarios"]] == ["earlier", "later"]
    assert [item["name"] for item in payload["scenarios"]] == ["Earlier", "Later"]


def test_save_scenario_snapshots_current_engine(scenarios_route_app):
    response = scenarios_route_app.client.post("/api/scenarios/save", json={"name": "Baseline"})

    assert response.status_code == 200, response.get_json(silent=True) or response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["name"] == "Baseline"
    assert payload["edit_count"] == 1

    saved = scenarios_route_app.scenarios[payload["scenario_id"]]
    assert saved["session_id"] == "session-a"
    assert LineType.TOTAL_DEMAND.value in saved["results"]
    assert LineType.CONSOLIDATION.value in saved["value_results"]
    assert saved["pending_edits"]
    # The engine's own valuation parameters: all eight, not only the keys the
    # global mirror happened to hold.
    assert saved["valuation_params"] == {"1": 1.0, **{str(k): 0.0 for k in range(2, 9)}}
    assert saved["purchased_and_produced"] == "MAT-1:0.25"


def test_save_scenario_takes_vp_and_pap_from_the_engine_not_the_stale_mirror(scenarios_route_app):
    """BUGS.md M14. The global mirror lags after deleting the active instance
    and after upload+calculate; a scenario then stored another instance's VP
    and PAP, and loading it wrote them into this engine."""
    engine_data = scenarios_route_app.engine.data
    engine_data.valuation_params.direct_fte_cost_per_month = 7.0
    engine_data.purchased_and_produced = {"MAT-9": 0.6}

    response = scenarios_route_app.client.post("/api/scenarios/save", json={"name": "Live"})

    assert response.status_code == 200, response.get_json(silent=True)
    saved = scenarios_route_app.scenarios[response.get_json()["scenario_id"]]
    assert saved["valuation_params"]["1"] == 7.0
    assert saved["purchased_and_produced"] == "MAT-9:0.6"


def test_save_scenario_persists_to_scenario_store(scenarios_route_app):
    scenarios_route_app.sessions["session-a"]["pending_edits"] = {
        "03. Total demand||MAT-1||||2025-12": {"original": 9.0, "new_value": 10.0},
    }

    response = scenarios_route_app.client.post("/api/scenarios/save", json={"name": "Stored"})

    assert response.status_code == 200, response.get_json(silent=True)
    scenario_id = response.get_json()["scenario_id"]
    assert scenario_id in scenarios_route_app.scenarios
    stored = scenarios_route_app.scenarios[scenario_id]
    assert stored["name"] == "Stored"
    assert stored["pending_edits"] == {
        "03. Total demand||MAT-1||||2025-12": {"original": 9.0, "new_value": 10.0},
    }


def test_save_scenario_requires_name(scenarios_route_app):
    response = scenarios_route_app.client.post("/api/scenarios/save", json={"name": " "})

    assert response.status_code == 400
    assert response.get_json()["error"] == "Scenario name is required"


def test_load_scenario_restores_snapshots_and_session_state(scenarios_route_app):
    restored_row = _row("MAT-9", LineType.TOTAL_DEMAND.value, {"2025-12": 42.0})
    restored_value = _row("ZZZZZZ_REVENUE", LineType.CONSOLIDATION.value, {"2025-12": 123.0})
    scenarios_route_app.scenarios["scenario-a"] = _scenario(
        "session-a",
        "Loaded",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(restored_row)]},
        value_results={LineType.CONSOLIDATION.value: [_snapshot(restored_value)]},
        pending_edits={"03. Total demand||MAT-9||||2025-12": {"original": 1.0, "new_value": 42.0}},
        value_aux_overrides={"value-key": {"new_value": 12.0}},
        valuation_params={"1": 2.5},
        purchased_and_produced="MAT-9:0.5",
    )

    response = scenarios_route_app.client.post(
        "/api/scenarios/load",
        json={"scenario_id": "scenario-a"},
    )

    assert response.status_code == 200, response.get_json(silent=True) or response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["name"] == "Loaded"
    assert payload["pending_edits"] == {
        "03. Total demand||MAT-9||||2025-12": {"original": 1.0, "new_value": 42.0}
    }
    assert payload["value_aux_overrides"] == {"value-key": {"new_value": 12.0}}
    assert payload["restored_valuation_params"] == {"1": 2.5}

    sess = scenarios_route_app.sessions["session-a"]
    assert sess["undo_stack"] == []
    assert sess["redo_stack"] == []
    assert scenarios_route_app.engine.results[LineType.TOTAL_DEMAND.value][0].material_number == "MAT-9"
    assert scenarios_route_app.engine.all_production_plans == {}
    assert scenarios_route_app.engine.all_purchase_receipts == {}


def test_load_scenario_restores_session_state_with_derived_pending_edits(scenarios_route_app):
    restored_row = _row(
        "MAT-7",
        LineType.TOTAL_DEMAND.value,
        {"2025-12": 33.0},
        manual_edits={"2025-12": {"original": 30.0, "new": 33.0}},
    )
    scenarios_route_app.scenarios["scenario-derived"] = _scenario(
        "session-a",
        "Derived",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(restored_row)]},
        pending_edits={},
        value_aux_overrides={"aux-key": {"original": 1.0, "new_value": 2.0}},
    )

    response = scenarios_route_app.client.post(
        "/api/scenarios/load",
        json={"scenario_id": "scenario-derived"},
    )

    assert response.status_code == 200, response.get_json(silent=True)
    assert scenarios_route_app.sessions["session-a"]["pending_edits"] == {
        "03. Total demand||MAT-7||||2025-12": {"original": 30.0, "new_value": 33.0},
    }
    assert scenarios_route_app.sessions["session-a"]["value_aux_overrides"] == {
        "aux-key": {"original": 1.0, "new_value": 2.0},
    }


def test_load_scenario_returns_404_for_missing_id(scenarios_route_app):
    response = scenarios_route_app.client.post(
        "/api/scenarios/load",
        json={"scenario_id": "missing"},
    )

    assert response.status_code == 404
    assert response.get_json()["error"] == "Scenario not found"


def test_delete_scenario_removes_active_session_scenario(scenarios_route_app):
    scenarios_route_app.scenarios["scenario-a"] = _scenario("session-a", "Delete Me")

    response = scenarios_route_app.client.delete("/api/scenarios/scenario-a")

    assert response.status_code == 200
    assert response.get_json() == {"success": True}
    assert "scenario-a" not in scenarios_route_app.scenarios


def test_delete_scenario_returns_404_for_missing_id(scenarios_route_app):
    response = scenarios_route_app.client.delete("/api/scenarios/missing")

    assert response.status_code == 404
    assert response.get_json()["error"] == "Scenario not found"


def test_compare_scenarios_returns_summary_and_diff_rows(scenarios_route_app):
    row_a = _row("MAT-1", LineType.TOTAL_DEMAND.value, {"2025-12": 10.0, "2026-01": 20.0})
    row_b = _row("MAT-1", LineType.TOTAL_DEMAND.value, {"2025-12": 8.0, "2026-01": 25.0})
    inv_a = _row("MAT-1", LineType.INVENTORY.value, {"2025-12": 4.0})
    inv_b = _row("MAT-1", LineType.INVENTORY.value, {"2025-12": 1.0})
    scenarios_route_app.scenarios["a"] = _scenario(
        "session-a",
        "Scenario A",
        results={
            LineType.TOTAL_DEMAND.value: [_snapshot(row_a)],
            LineType.INVENTORY.value: [_snapshot(inv_a)],
        },
    )
    scenarios_route_app.scenarios["b"] = _scenario(
        "session-a",
        "Scenario B",
        results={
            LineType.TOTAL_DEMAND.value: [_snapshot(row_b)],
            LineType.INVENTORY.value: [_snapshot(inv_b)],
        },
    )

    response = scenarios_route_app.client.post(
        "/api/scenarios/compare",
        json={"scenario_a_id": "a", "scenario_b_id": "b"},
    )

    assert response.status_code == 200, response.get_json(silent=True) or response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["summary"]["scenario_a_name"] == "Scenario A"
    assert payload["summary"]["scenario_b_name"] == "Scenario B"
    assert payload["summary"]["total_demand_diff"] == {"2025-12": 2.0, "2026-01": -5.0}
    assert payload["summary"]["inventory_diff"] == {"2025-12": 3.0}
    assert payload["summary"]["changed_rows"] == 2
    assert len(payload["rows"]) == 2


def test_compare_scenarios_export_returns_xlsx(scenarios_route_app):
    row_a = _row("MAT-1", LineType.TOTAL_DEMAND.value, {"2025-12": 10.0})
    row_b = _row("MAT-1", LineType.TOTAL_DEMAND.value, {"2025-12": 8.0})
    val_a = _row("REV", LineType.CONSOLIDATION.value, {"2025-12": 100.0})
    val_b = _row("REV", LineType.CONSOLIDATION.value, {"2025-12": 75.0})
    scenarios_route_app.scenarios["a"] = _scenario(
        "session-a",
        "Scenario A",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(row_a)]},
        value_results={LineType.CONSOLIDATION.value: [_snapshot(val_a)]},
    )
    scenarios_route_app.scenarios["b"] = _scenario(
        "session-a",
        "Scenario B",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(row_b)]},
        value_results={LineType.CONSOLIDATION.value: [_snapshot(val_b)]},
    )

    response = scenarios_route_app.client.get("/api/scenarios/compare/export?a=a&b=b")

    assert response.status_code == 200, response.get_json(silent=True)
    assert response.headers["Content-Disposition"].startswith("attachment;")
    assert 'filename="Comparison_Scenario A_vs_Scenario B.xlsx"' in response.headers["Content-Disposition"]


def test_compare_scenarios_returns_404_for_missing_id(scenarios_route_app):
    response = scenarios_route_app.client.post(
        "/api/scenarios/compare",
        json={"scenario_a_id": "missing", "scenario_b_id": "also-missing"},
    )

    assert response.status_code == 404
    assert response.get_json()["error"] == "Scenario not found"


def test_scenario_compare_export_writes_file_to_export_dir(scenarios_route_app):
    row_a = _row("MAT-1", LineType.TOTAL_DEMAND.value, {"2025-12": 10.0})
    row_b = _row("MAT-1", LineType.TOTAL_DEMAND.value, {"2025-12": 8.0})
    scenarios_route_app.scenarios["a"] = _scenario(
        "session-a",
        "Scenario A",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(row_a)]},
    )
    scenarios_route_app.scenarios["b"] = _scenario(
        "session-a",
        "Scenario B",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(row_b)]},
    )

    response = scenarios_route_app.client.get("/api/scenarios/compare/export?a=a&b=b")

    assert response.status_code == 200, response.get_json(silent=True)
    export_path = scenarios_route_app.export_dir / "Comparison_Scenario A_vs_Scenario B.xlsx"
    assert export_path.exists()


def test_load_scenario_rejects_other_session(scenarios_route_app):
    scenarios_route_app.scenarios["scenario-b"] = _scenario("session-b", "Other Session")

    response = scenarios_route_app.client.post(
        "/api/scenarios/load",
        json={"scenario_id": "scenario-b"},
    )

    assert response.status_code == 403
    assert response.get_json()["error"] == "Scenario belongs to a different session"
    assert scenarios_route_app.sessions["session-a"]["pending_edits"] == {}


def test_delete_scenario_rejects_other_session(scenarios_route_app):
    scenarios_route_app.scenarios["scenario-b"] = _scenario("session-b", "Keep Me")

    response = scenarios_route_app.client.delete("/api/scenarios/scenario-b")

    assert response.status_code == 403
    assert response.get_json()["error"] == "Scenario belongs to a different session"
    assert "scenario-b" in scenarios_route_app.scenarios


def test_compare_scenarios_rejects_cross_session_selection(scenarios_route_app):
    scenarios_route_app.scenarios["a"] = _scenario(
        "session-a",
        "Scenario A",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(_row("MAT-1"))]},
    )
    scenarios_route_app.scenarios["b"] = _scenario(
        "session-b",
        "Scenario B",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(_row("MAT-1"))]},
    )

    response = scenarios_route_app.client.post(
        "/api/scenarios/compare",
        json={"scenario_a_id": "a", "scenario_b_id": "b"},
    )

    assert response.status_code == 403
    assert response.get_json()["error"] == "Scenarios belong to a different session"


def test_scenario_compare_export_without_selection_returns_404(scenarios_route_app):
    response = scenarios_route_app.client.get("/api/scenarios/compare/export")

    assert response.status_code == 404
    assert response.get_json()["error"] == "Scenario not found"


def test_scenario_compare_export_rejects_cross_session_selection(scenarios_route_app):
    scenarios_route_app.scenarios["a"] = _scenario(
        "session-a",
        "Scenario A",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(_row("MAT-1"))]},
    )
    scenarios_route_app.scenarios["b"] = _scenario(
        "session-b",
        "Scenario B",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(_row("MAT-1"))]},
    )

    response = scenarios_route_app.client.get("/api/scenarios/compare/export?a=a&b=b")

    assert response.status_code == 403
    assert response.get_json()["error"] == "Scenarios belong to a different session"


def test_scenario_compare_export_with_empty_diff_writes_no_diff_sheet(scenarios_route_app):
    row = _row("MAT-1", LineType.TOTAL_DEMAND.value, {"2025-12": 10.0})
    scenarios_route_app.scenarios["a"] = _scenario(
        "session-a",
        "Scenario A",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(row)]},
    )
    scenarios_route_app.scenarios["b"] = _scenario(
        "session-a",
        "Scenario B",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(row)]},
    )

    response = scenarios_route_app.client.get("/api/scenarios/compare/export?a=a&b=b")

    assert response.status_code == 200, response.get_json(silent=True)
    export_path = scenarios_route_app.export_dir / "Comparison_Scenario A_vs_Scenario B.xlsx"
    assert export_path.exists()

    import openpyxl

    workbook = openpyxl.load_workbook(export_path)
    assert workbook["Volume Comparison"]["A1"].value == "No differences found."
    assert workbook["Value Comparison"]["A1"].value == "No differences found."


def test_load_scenario_rederives_override_stores_from_pending_edits(scenarios_route_app):
    """H7: stale capacity/inventory overrides must not survive a scenario load."""
    sess = scenarios_route_app.sessions["session-a"]
    sess["capacity_overrides"] = {
        "07. Capacity utilization": {"STALE-MAT": {"2025-12": 999.0}},
    }
    sess["inventory_overrides"] = {"STALE-MAT": 111.0}

    scenarios_route_app.scenarios["sc1"] = _scenario(
        "session-a",
        "Sc1",
        results={LineType.TOTAL_DEMAND.value: [_snapshot(_row())]},
        pending_edits={
            "07. Capacity utilization||GROUP-X||||2026-01": {"original": 10.0, "new_value": 42.0},
            "04. Inventory||MAT-1||||starting_stock": {"original": 5.0, "new_value": 77.0},
            "01. Demand forecast||MAT-1||||2026-01": {"original": 1.0, "new_value": 2.0},
        },
    )

    response = scenarios_route_app.client.post("/api/scenarios/load", json={"scenario_id": "sc1"})

    assert response.status_code == 200
    assert sess["capacity_overrides"] == {
        "07. Capacity utilization": {"GROUP-X": {"2026-01": 42.0}}
    }
    assert sess["inventory_overrides"] == {"MAT-1": 77.0}


def test_scenarios_persist_round_trip(tmp_path):
    """M13: scenarios must survive a server restart via scenarios_store.json."""
    import json

    from ui.session_store import load_scenarios_from_disk, save_scenarios_to_disk

    store = tmp_path / "scenarios_store.json"
    scenarios = {"sc1": _scenario("session-a", "Sc1")}
    save_scenarios_to_disk(scenarios, store)

    assert store.exists()
    assert not store.with_name("scenarios_store.json.tmp").exists()
    loaded = load_scenarios_from_disk(store)
    assert loaded == json.loads(json.dumps(scenarios))

    store.write_text("{ corrupt", encoding="utf-8")
    assert load_scenarios_from_disk(store) == {}
    assert not store.exists()  # quarantined


# ----------------------------------------------- dynamische producten (Fase 3)

DYN_PRODUCT = {"material_number": "900000001", "name": "Dyn",
               "product_type": "bulk", "flat_volume": 1.0}


def test_save_records_added_products_deep(scenarios_route_app):
    sess = scenarios_route_app.sessions["session-a"]
    sess["added_products"] = [dict(DYN_PRODUCT)]
    response = scenarios_route_app.client.post(
        "/api/scenarios/save", json={"name": "Met product"})
    assert response.status_code == 200
    scenario_id = response.get_json()["scenario_id"]
    saved = scenarios_route_app.scenarios[scenario_id]["added_products"]
    assert saved == [DYN_PRODUCT]
    assert saved is not sess["added_products"]
    assert saved[0] is not sess["added_products"][0]


def test_load_warns_when_scenario_products_missing_from_session(scenarios_route_app):
    """Scenario opgeslagen mét product, product daarna verwijderd: laden moet
    dat expliciet melden (bewerkingen op het product worden geskipt) in
    plaats van stil een kloppend-lijkende toestand te tonen."""
    scenarios_route_app.scenarios["sc1"] = _scenario(
        "session-a", "SC1", added_products=[dict(DYN_PRODUCT)])
    scenarios_route_app.sessions["session-a"]["added_products"] = []

    response = scenarios_route_app.client.post(
        "/api/scenarios/load", json={"scenario_id": "sc1"})
    assert response.status_code == 200
    warnings = response.get_json().get("warnings")
    assert warnings, "verwachtte een waarschuwing over dynamische producten"
    assert "dynamische producten" in warnings[0]
    assert "900000001" in warnings[0]


def test_load_warns_about_products_added_after_save(scenarios_route_app):
    scenarios_route_app.scenarios["sc1"] = _scenario(
        "session-a", "SC1", added_products=[])
    scenarios_route_app.sessions["session-a"]["added_products"] = [dict(DYN_PRODUCT)]

    response = scenarios_route_app.client.post(
        "/api/scenarios/load", json={"scenario_id": "sc1"})
    assert response.status_code == 200
    warnings = response.get_json().get("warnings")
    assert warnings and "niet in het scenario" in warnings[0]


def test_load_does_not_call_products_written_to_the_files_missing(scenarios_route_app):
    """Na 'naar de bronbestanden schrijven' staat het product in de bestanden van
    de instantie en niet meer in haar lijst: het ontbreekt niet."""
    scenarios_route_app.scenarios["sc1"] = _scenario(
        "session-a", "SC1", added_products=[dict(DYN_PRODUCT)])
    sess = scenarios_route_app.sessions["session-a"]
    sess["added_products"] = []
    sess.setdefault("metadata", {})["written_products"] = [
        {"folder": "upload_x", "products": [dict(DYN_PRODUCT)]}]

    response = scenarios_route_app.client.post(
        "/api/scenarios/load", json={"scenario_id": "sc1"})
    assert response.status_code == 200
    assert "warnings" not in response.get_json()


def test_load_is_silent_when_products_match_or_scenario_predates_field(scenarios_route_app):
    scenarios_route_app.scenarios["match"] = _scenario(
        "session-a", "Match", added_products=[dict(DYN_PRODUCT)])
    scenarios_route_app.scenarios["legacy"] = _scenario("session-a", "Legacy")
    scenarios_route_app.sessions["session-a"]["added_products"] = [dict(DYN_PRODUCT)]

    for scenario_id in ("match", "legacy"):
        response = scenarios_route_app.client.post(
            "/api/scenarios/load", json={"scenario_id": scenario_id})
        assert response.status_code == 200
        assert "warnings" not in response.get_json(), scenario_id


def test_scenario_roundtrip_bewaart_omstel_wat_als(scenarios_route_app):
    """Aantal-overrides en productvolgordes van machine-inzet reizen mee in
    een scenario: opslaan, wijzigen, laden → exact hersteld (diepe kopie)."""
    sess = scenarios_route_app.sessions["session-a"]
    sess["changeover_overrides"] = {"MA|2025-12": 4}
    sess["changeover_sequences"] = {"MA": ["PB", "PA"]}
    sess["changeover_month_sequences"] = {"MA": {"2025-12": ["PA", "PB"]}}
    saved = scenarios_route_app.client.post("/api/scenarios/save", json={"name": "Omstel"})
    assert saved.status_code == 200, saved.get_json(silent=True)
    scenario_id = next(i for i, sc in scenarios_route_app.scenarios.items() if sc["name"] == "Omstel")
    sc = scenarios_route_app.scenarios[scenario_id]
    assert sc["changeover_overrides"] == {"MA|2025-12": 4}
    assert sc["changeover_sequences"] == {"MA": ["PB", "PA"]}
    assert sc["changeover_month_sequences"] == {"MA": {"2025-12": ["PA", "PB"]}}

    # Sessie wijzigt daarna; het scenario mag niet meebewegen (diepe kopie).
    sess["changeover_sequences"]["MA"].append("PX")
    sess["changeover_month_sequences"]["MA"]["2025-12"].append("PX")
    sess["changeover_month_sequences"]["MA"]["2026-01"] = ["PB", "PA"]
    sess["changeover_overrides"]["MA|2025-12"] = 9
    assert sc["changeover_sequences"] == {"MA": ["PB", "PA"]}
    assert sc["changeover_month_sequences"] == {"MA": {"2025-12": ["PA", "PB"]}}

    loaded = scenarios_route_app.client.post("/api/scenarios/load", json={"scenario_id": scenario_id})
    assert loaded.status_code == 200, loaded.get_json(silent=True)
    assert sess["changeover_overrides"] == {"MA|2025-12": 4}
    assert sess["changeover_sequences"] == {"MA": ["PB", "PA"]}
    assert sess["changeover_month_sequences"] == {"MA": {"2025-12": ["PA", "PB"]}}
    # Ook hier een eigen kopie: de sessie na het laden deelt niets met het scenario.
    sess["changeover_month_sequences"]["MA"]["2025-12"].append("PY")
    assert sc["changeover_month_sequences"] == {"MA": {"2025-12": ["PA", "PB"]}}


def test_scenario_van_voor_fase_1b_zet_de_omstel_wat_als_leeg(scenarios_route_app):
    """Scenario-laden is volledige vervanging: een scenario zonder de velden
    (opgeslagen vóór fase 1/1b) zet de wat-als op leeg — zoals bij
    fte_norm_overrides en active_combinations."""
    sess = scenarios_route_app.sessions["session-a"]
    sess["changeover_overrides"] = {"MA|2025-12": 4}
    sess["changeover_sequences"] = {"MA": ["PB", "PA"]}
    sess["changeover_month_sequences"] = {"MA": {"2025-12": ["PA", "PB"]}}
    scenarios_route_app.scenarios["legacy"] = _scenario("session-a", "Legacy")
    assert "changeover_sequences" not in scenarios_route_app.scenarios["legacy"]
    loaded = scenarios_route_app.client.post("/api/scenarios/load", json={"scenario_id": "legacy"})
    assert loaded.status_code == 200, loaded.get_json(silent=True)
    assert sess["changeover_overrides"] == {} and sess["changeover_sequences"] == {}
    # Een scenario van vóór de volgorde per maand kent geen maandafwijkingen.
    assert sess["changeover_month_sequences"] == {}


# ── The workbench block a scenario records ───────────────────────────────────


def _attach_workbench(app, hours_per_period=100.0, master_version=3, rate=60000.0):
    """Give the route's stand-in engine a real workbench result (one mill
    group, one machine, a labour rate), on the horizon of that result."""
    from modules.models import LaborRate
    from tests.test_fte_engine import PERIODS, _mill_setup, _run

    rates = {'default': LaborRate(function_group='default', cost_per_fte_per_year=rate)}
    data, plan = _mill_setup(hours_per_period=hours_per_period, labor_rates=rates)
    app.engine.fte_results = _run(data, plan)
    app.engine.data.periods = list(PERIODS)
    app.engine.data.fte_master_version = master_version
    # The workbench's inputs on the engine, as a real engine holds them.
    from modules.master_data import FTE_DATASET_ATTRS
    for attr in FTE_DATASET_ATTRS.values():
        setattr(app.engine.data, attr, getattr(data, attr, None))
    app.engine.data.fte_params = getattr(data, 'fte_params', None)
    return app.engine.fte_results


def test_save_records_what_the_workbench_shows_and_the_scenario_store_keeps_it(scenarios_route_app, tmp_path):
    from ui.scenario_kpis import compare
    from ui.session_store import load_scenarios_from_disk, save_scenarios_to_disk

    app = scenarios_route_app
    shown = _attach_workbench(app).summary()
    assert shown['fte_avg'] > 0 and shown['labor_cost_total'] > 0

    sid = app.client.post("/api/scenarios/save", json={"name": "Met werkbank"}).get_json()["scenario_id"]
    recorded = app.scenarios[sid]["fte_workbench"]
    assert {k: v for k, v in recorded.items() if k != "inputs"} == {"summary": shown, "master_version": 3}
    assert len(recorded["inputs"]) == 64      # what the figures were calculated from, by content

    # The scenario store on disk is what the app reads back at startup.
    save_scenarios_to_disk(app.scenarios, tmp_path / "scenarios_store.json")
    restored = load_scenarios_from_disk(tmp_path / "scenarios_store.json")[sid]
    column = compare([restored])["columns"][0]
    assert column["workbench"] == "vastgelegd"
    assert column["kpis"]["wb_fte_avg"] == pytest.approx(shown["fte_avg"])
    assert column["kpis"]["wb_labor_cost"] == pytest.approx(shown["labor_cost_total"])


def test_a_saved_scenario_keeps_its_workbench_figures_when_the_live_plan_moves_on(scenarios_route_app):
    """The comparison reads the saved figures; it does not recalculate them
    with today's norms. The live column shows today's, and says its master
    data differs."""
    app = scenarios_route_app
    saved_fte = _attach_workbench(app, hours_per_period=100.0, master_version=3).summary()["fte_avg"]
    sid = app.client.post("/api/scenarios/save", json={"name": "Toen"}).get_json()["scenario_id"]
    # Master data moved on: another labour rate (the FTE do not depend on it).
    live_fte = _attach_workbench(app, hours_per_period=200.0, master_version=5,
                                 rate=70000.0).summary()["fte_avg"]
    assert live_fte == pytest.approx(2 * saved_fte)

    body = app.client.post("/api/scenarios/kpis", json={"scenario_ids": [sid], "include_current": True}).get_json()

    base, live = body["columns"]
    assert base["kpis"]["wb_fte_avg"] == pytest.approx(saved_fte)
    assert live["kpis"]["wb_fte_avg"] == pytest.approx(live_fte)
    assert live["deltas"]["wb_fte_avg"] == pytest.approx(saved_fte)
    assert (base["workbench_master_version"], live["workbench_master_version"]) == (3, 5)
    assert live["workbench_master_differs"] is True


@pytest.mark.parametrize("break_it", ["other_horizon", "other_site"])
def test_no_workbench_figures_are_recorded_when_they_would_not_match_the_plan(scenarios_route_app, break_it):
    app = scenarios_route_app
    _attach_workbench(app)
    if break_it == "other_horizon":
        # Totals over other months than the planning rows are not comparable.
        app.engine.data.periods = ["2030-01"]
    else:
        # The workbench is switched off on another site's master data.
        app.engine.data.master_overlay_skipped = {"store_site": "NLX1", "workbook_site": "NLK1"}

    sid = app.client.post("/api/scenarios/save", json={"name": "Zonder"}).get_json()["scenario_id"]

    assert app.scenarios[sid]["fte_workbench"] is None


def test_save_takes_rows_and_inputs_from_one_session(scenarios_route_app):
    """A session switch while the scenario is being saved must not pair this
    session's rows with the other session's edits and workbench inputs."""
    app = scenarios_route_app
    app.sessions["session-a"]["active_combinations"] = ["DUO"]
    app.sessions["session-b"]["active_combinations"] = ["OTHER"]

    class _SwitchesSessionWhenRead(dict):
        def items(self):
            app.active["session_id"] = "session-b"
            return super().items()

    app.engine.results = _SwitchesSessionWhenRead(app.engine.results)

    sid = app.client.post("/api/scenarios/save", json={"name": "Tijdens een wissel"}).get_json()["scenario_id"]

    assert app.scenarios[sid]["session_id"] == "session-a"
    assert app.scenarios[sid]["active_combinations"] == ["DUO"]



def test_a_load_that_fails_halfway_puts_everything_back(scenarios_route_app, monkeypatch):
    """N21: rows, edit stores, history, machines, valuation parameters and PAP
    were replaced step by step. An exception in a later step (here the
    workbench) left the session half restored with nothing to go back to."""
    import ui.routes.scenarios as scenarios_module

    app = scenarios_route_app
    sess = app.sessions["session-a"]
    sess["pending_edits"] = {"03. Total demand||MAT-1||||2025-12": {"original": 9.0, "new_value": 10.0}}
    sess["purchased_and_produced"] = "MAT-1:0.25"
    rows_before = [(r.material_number, dict(r.values)) for r in app.engine.results[LineType.TOTAL_DEMAND.value]]
    session_before = copy.deepcopy({k: v for k, v in sess.items() if k != "engine"})
    restored_row = _row("MAT-9", LineType.TOTAL_DEMAND.value, {"2025-12": 42.0})
    app.scenarios["scenario-a"] = _scenario(
        "session-a", "Loaded", results={LineType.TOTAL_DEMAND.value: [_snapshot(restored_row)]},
        pending_edits={"03. Total demand||MAT-9||||2025-12": {"original": 1.0, "new_value": 42.0}},
        valuation_params={"1": 2.5}, purchased_and_produced="MAT-9:0.5")

    def broken(*_args, **_kwargs):
        raise RuntimeError("werkbank kapot")

    monkeypatch.setattr(scenarios_module, "recalculate_fte_results", broken)

    response = app.client.post("/api/scenarios/load", json={"scenario_id": "scenario-a"})

    assert response.status_code == 500
    assert "teruggezet" in response.get_json()["error"]
    assert [(r.material_number, dict(r.values))
            for r in app.engine.results[LineType.TOTAL_DEMAND.value]] == rows_before
    assert {k: v for k, v in sess.items() if k != "engine"} == session_before
    assert app.engine.data.purchased_and_produced == {"MAT-1": 0.25}
    assert app.engine.data.valuation_params.direct_fte_cost_per_month == 1.0


def test_a_loaded_scenario_also_sets_the_pap_every_rebuild_reads(scenarios_route_app):
    """N1: the scenario's PAP went into the engine but not into the session
    field that every rebuild reads, so a rebuild brought the earlier PAP back."""
    app = scenarios_route_app
    app.sessions["session-a"]["purchased_and_produced"] = "MAT-1:0.25"
    app.scenarios["scenario-a"] = _scenario("session-a", "Loaded", purchased_and_produced="MAT-9:0.5")

    response = app.client.post("/api/scenarios/load", json={"scenario_id": "scenario-a"})

    assert response.status_code == 200, response.get_json()
    assert app.engine.data.purchased_and_produced == {"MAT-9": 0.5}
    assert app.sessions["session-a"]["purchased_and_produced"] == "MAT-9:0.5"


def _scenarios_client(fixture_app, get_active, get_active_session_id):
    """The scenario routes over the fixture's stores, with other session getters."""
    flask_app = Flask(__name__)
    flask_app.config["TESTING"] = True
    flask_app.register_blueprint(create_scenarios_blueprint(
        fixture_app.scenarios, fixture_app.sessions, get_active_session_id, get_active,
        {"valuation_params": {"1": 1.0}, "purchased_and_produced": "MAT-1:0.25"},
        lambda: fixture_app.export_dir, build_pending_edits_from_results_snapshot,
        planning_row_from_snapshot, rebuild_volume_caches_from_results, valuation_params_from_config,
        parse_purchased_and_produced, format_purchased_and_produced, row_key_from_obj))
    return flask_app.test_client()


def test_a_switch_between_two_reads_does_not_load_another_sessions_scenario(scenarios_route_app):
    """Review round 2, R5: the engine and session came from one read of the
    active session, the check which session the scenario belongs to from a
    second one. A switch in between loaded B's scenario into A."""
    app = scenarios_route_app
    sess_a = app.sessions["session-a"]
    before = copy.deepcopy({k: v for k, v in sess_a.items() if k != "engine"})
    rows_before = [(r.material_number, dict(r.values)) for r in app.engine.results[LineType.TOTAL_DEMAND.value]]
    restored_row = _row("MAT-9", LineType.TOTAL_DEMAND.value, {"2025-12": 42.0})
    app.scenarios["of-b"] = _scenario("session-b", "Of B", purchased_and_produced="MAT-9:0.5",
                                      results={LineType.TOTAL_DEMAND.value: [_snapshot(restored_row)]})
    # Session A and its engine were read; then B became active before the second read.
    client = _scenarios_client(app, lambda: (sess_a, app.engine), lambda: "session-b")

    response = client.post("/api/scenarios/load", json={"scenario_id": "of-b"})

    assert response.status_code == 403
    assert {k: v for k, v in sess_a.items() if k != "engine"} == before
    assert [(r.material_number, dict(r.values))
            for r in app.engine.results[LineType.TOTAL_DEMAND.value]] == rows_before


def test_a_load_holds_the_rebuild_lock_while_it_changes_the_session(scenarios_route_app, monkeypatch):
    """Review round 2, R6: a full rebuild (calculate, a session switch that
    restores) swaps the session's engine; one running during a load left the
    session restored against an engine that was no longer its own."""
    import ui.routes.scenarios as scenarios_module

    class RecordingLock:
        depth = 0

        def __enter__(self):
            RecordingLock.depth += 1

        def __exit__(self, *exc):
            RecordingLock.depth -= 1
            return False

    seen = []
    real_row_payload = scenarios_module.row_payload

    def recording(row):
        seen.append(RecordingLock.depth)
        return real_row_payload(row)

    monkeypatch.setattr(scenarios_module, "engine_rebuild_lock", RecordingLock())
    monkeypatch.setattr(scenarios_module, "row_payload", recording)
    restored_row = _row("MAT-9", LineType.TOTAL_DEMAND.value, {"2025-12": 42.0})
    scenarios_route_app.scenarios["scenario-a"] = _scenario(
        "session-a", "Loaded", results={LineType.TOTAL_DEMAND.value: [_snapshot(restored_row)]})

    response = scenarios_route_app.client.post("/api/scenarios/load", json={"scenario_id": "scenario-a"})

    assert response.status_code == 200, response.get_json()
    assert seen and set(seen) == {1} and RecordingLock.depth == 0
