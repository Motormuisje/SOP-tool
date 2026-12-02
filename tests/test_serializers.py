from datetime import datetime
from types import SimpleNamespace

import pytest

from modules.models import LineType
from ui.serializers import (
    json_safe,
    moq_warnings_payload,
    planning_value_payload,
    row_payload,
    value_results_payload,
)


pytestmark = pytest.mark.no_fixture


class FakeScalar:
    def __init__(self, value):
        self._value = value

    def item(self):
        return self._value


class BadScalar:
    def item(self):
        raise RuntimeError("not scalarizable")

    def __str__(self):
        return "fallback-value"


class FakeRow:
    def __init__(self, payload):
        self._payload = payload

    def to_dict(self):
        return self._payload


def test_json_safe_normalizes_nested_payloads():
    when = datetime(2026, 4, 22, 7, 0, 0)

    payload = json_safe({
        1: [
            None,
            True,
            float("nan"),
            float("inf"),
            when,
            LineType.DEMAND_FORECAST,
            FakeScalar(12.5),
            BadScalar(),
        ],
    })

    assert payload == {
        "1": [
            None,
            True,
            None,
            None,
            "2026-04-22T07:00:00",
            LineType.DEMAND_FORECAST.value,
            12.5,
            "fallback-value",
        ],
    }


def test_row_payload_converts_to_json_safe_dict():
    payload = row_payload(FakeRow({
        "material_number": "MAT-1",
        "values": {"2025-12": float("-inf")},
    }))

    assert payload == {
        "material_number": "MAT-1",
        "values": {"2025-12": None},
        # row_payload garandeert canonieke aux-strings in elk payload
        "aux_column": "",
        "aux_2_column": "",
    }


def test_payload_builders_return_frontend_shapes():
    planning_row = FakeRow({
        "material_number": "MAT-1",
        "line_type": LineType.DEMAND_FORECAST.value,
        "values": {"2025-12": 10.0},
    })
    consolidation_row = FakeRow({
        "material_number": "ZZZZZZ_REVENUE",
        "line_type": LineType.CONSOLIDATION.value,
        "values": {"2025-12": 100.0},
    })
    engine = SimpleNamespace(
        data=SimpleNamespace(periods=["2025-12"]),
        results={LineType.DEMAND_FORECAST.value: [planning_row]},
        value_results={LineType.CONSOLIDATION.value: [consolidation_row]},
        all_purch_raw_needs={"MAT-RAW": {"2025-12": 3.0}},
    )

    assert moq_warnings_payload(engine) == {"moq_raw_needs": {"MAT-RAW": {"2025-12": 3.0}}}

    value_payload = value_results_payload(engine)
    assert set(value_payload) == {"value_results", "consolidation"}
    assert value_payload["consolidation"][0]["material_number"] == "ZZZZZZ_REVENUE"

    planning_payload = planning_value_payload(engine)
    assert planning_payload["periods"] == ["2025-12"]
    assert planning_payload["results"][LineType.DEMAND_FORECAST.value][0]["material_number"] == "MAT-1"
    assert planning_payload["value_results"][LineType.CONSOLIDATION.value][0]["values"] == {"2025-12": 100.0}
    assert planning_payload["moq_raw_needs"] == {"MAT-RAW": {"2025-12": 3.0}}


def test_row_payload_serializes_aux_as_canonical_string():
    """Aux verlaat de API als string: '0' blijft '0' (falsy-zero-bug) en
    int-achtige floats verliezen '.0' zodat Python-sleutels gelijk zijn aan
    JavaScripts String(150.0) === '150'."""
    from modules.models import PlanningRow
    from ui.serializers import row_payload

    def payload_for(aux, aux2=None):
        return row_payload(PlanningRow(
            material_number="M", material_name="n", product_type="t",
            product_family="f", spc_product="s", product_cluster="c",
            product_name="p", line_type="01. Demand forecast",
            aux_column=aux, aux_2_column=aux2, values={},
        ))

    assert payload_for(0)["aux_column"] == "0"
    assert payload_for(150.0)["aux_column"] == "150"
    assert payload_for(47.07)["aux_column"] == "47.07"
    assert payload_for(None)["aux_column"] == ""
    assert payload_for("tekst")["aux_column"] == "tekst"
    assert payload_for(1, aux2=0.4)["aux_2_column"] == "0.4"


def test_boat_receipts_payload_lists_only_planned_boat_months():
    """De oranje cellen in het raster: per materiaal de maanden uit de
    botenplanning binnen de horizon waarmee deze berekening rekent, en alleen
    voor materialen met een inkoopontvangst. Een hoeveelheid 0 is een
    ingetrokken order en komt mee: het raster markeert ook die maand."""
    from ui.serializers import boat_receipts_payload

    def receipt(material):
        return SimpleNamespace(material_number=material)

    engine = SimpleNamespace(
        data=SimpleNamespace(
            periods=["2026-08", "2026-09", "2026-10"],
            boat_plan={
                "RAW-1": {"2026-09": 4000.0, "2027-02": 4000.0, "2026-10": 0.0},
                "RAW-ZONDER-REGEL": {"2026-08": 100.0},
            },
        ),
        results={LineType.PURCHASE_RECEIPT.value: [receipt("RAW-1"), receipt("RAW-2")]},
    )

    assert boat_receipts_payload(engine) == {
        "boat_receipts": {"RAW-1": {"2026-09": 4000.0, "2026-10": 0.0}}}
    assert boat_receipts_payload(SimpleNamespace(data=None, results=None)) == {"boat_receipts": {}}


def test_stock_flags_mark_negative_and_below_target_months_only():
    """De vlaggen op het machine-inzetbord: rood onder nul, amber onder de
    doelvoorraad, niets erboven, en nooit een fout op een onleesbare waarde."""
    from ui.serializers import stock_flags

    def row(material, values):
        return SimpleNamespace(material_number=material, values=values)

    periods = ["2026-08", "2026-09", "2026-10", "2026-11"]
    engine = SimpleNamespace(
        data=SimpleNamespace(periods=periods),
        results={
            LineType.INVENTORY.value: [
                row("P1", {"2026-08": -159.0, "2026-09": 47.9, "2026-10": 48.0, "2026-11": None}),
                row("P2", {"2026-08": 0.0, "2026-09": float("nan"), "2026-10": "tekst"}),
                row("P3", {"2026-08": -1.0}),
            ],
            LineType.MIN_TARGET_STOCK.value: [row("P1", dict.fromkeys(periods, 48.0))],
        },
    )
    assert stock_flags(engine) == {
        "P1": {"2026-08": {"level": "tekort", "stock": -159.0, "target": 48.0},
               "2026-09": {"level": "onder_doel", "stock": 47.9, "target": 48.0}},
        # Zonder doelvoorraad kan een product alleen onder nul komen.
        "P3": {"2026-08": {"level": "tekort", "stock": -1.0, "target": None}},
    }
    assert stock_flags(engine, ["P3", "ONBEKEND"]) == {"P3": {"2026-08": {"level": "tekort", "stock": -1.0, "target": None}}}
    assert stock_flags(SimpleNamespace(data=None, results=None)) == {}
