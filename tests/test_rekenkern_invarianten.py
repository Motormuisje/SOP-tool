"""Identities the plan must satisfy in every cell, before and after plan edits.

Measured on the golden fixture (2026-11-21): for every material and month the
inventory is the inventory of the month before plus production and purchase
receipts minus total demand, and total demand is the demand forecast plus
dependent demand (2.387 and 2.604 cells, no exception). These hold as long as
the cascade is right, so they are checked again after random plan edits made
the way the page makes them (ui/volume_change.apply_volume_change), from
fixed seeds.
"""

import random

import pytest

from modules.models import LineType as L
from ui.volume_change import apply_volume_change


def by_material(engine, line):
    out = {}
    for row in engine.results.get(line.value, []):
        out.setdefault(row.material_number, []).append(row)
    return out


def inventory_balance_breaks(engine):
    periods = list(engine.data.periods)
    inventory, production = by_material(engine, L.INVENTORY), by_material(engine, L.PRODUCTION_PLAN)
    receipts, demand = by_material(engine, L.PURCHASE_RECEIPT), by_material(engine, L.TOTAL_DEMAND)
    breaks = []
    for material, rows in inventory.items():
        values = rows[0].values
        for i in range(1, len(periods)):
            month, before = periods[i], periods[i - 1]
            if month not in values or before not in values:
                continue
            inflow = sum(r.values.get(month, 0) or 0 for r in production.get(material, [])) \
                + sum(r.values.get(month, 0) or 0 for r in receipts.get(material, []))
            outflow = sum(r.values.get(month, 0) or 0 for r in demand.get(material, []))
            expected = values[before] + inflow - outflow
            if abs(expected - values[month]) > 1e-6 * max(1.0, abs(values[month])):
                breaks.append((material, month, expected, values[month]))
    return breaks


def total_demand_breaks(engine):
    forecast, dependent = by_material(engine, L.DEMAND_FORECAST), by_material(engine, L.DEPENDENT_DEMAND)
    breaks = []
    for material, rows in by_material(engine, L.TOTAL_DEMAND).items():
        for month, total in rows[0].values.items():
            if month not in engine.data.periods:
                continue
            parts = sum(r.values.get(month, 0) or 0 for r in forecast.get(material, [])) \
                + sum(r.values.get(month, 0) or 0 for r in dependent.get(material, []))
            if abs(parts - total) > 1e-6 * max(1.0, abs(total)):
                breaks.append((material, month, parts, total))
    return breaks


def test_the_plan_of_the_golden_fixture_satisfies_both_identities(planning_engine_result):
    engine = planning_engine_result

    assert inventory_balance_breaks(engine) == []
    assert total_demand_breaks(engine) == []


@pytest.mark.parametrize('seed', range(3))
def test_both_identities_survive_random_plan_edits(edit_route_app, seed):
    rnd = random.Random(seed)
    sess = edit_route_app.make_session()
    engine = sess['engine']
    cells = [(row.material_number, month) for row in engine.results.get(L.DEMAND_FORECAST.value, [])
             for month in engine.data.periods if month in row.values]
    assert cells

    with edit_route_app.app.app_context():
        for _ in range(8):
            material, month = rnd.choice(cells)
            value = rnd.choice([0.0, 1.0, 12.5, 500.0, 25_000.0])
            apply_volume_change(sess, engine, L.DEMAND_FORECAST.value, material, month, value)
            assert inventory_balance_breaks(engine) == [], (seed, material, month, value)
            assert total_demand_breaks(engine) == [], (seed, material, month, value)
