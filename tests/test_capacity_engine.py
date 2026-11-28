"""Unit tests for CapacityEngine.

All tests use synthetic stubs — no golden fixture needed.
"""

from types import SimpleNamespace

import pytest

from modules.capacity_engine import CapacityEngine
from modules.models import (
    Material, ProductType, Machine, MachineGroup,
    ShiftSystem, LineType, SafetyStockConfig
)

pytestmark = pytest.mark.no_fixture

PERIODS = ["2025-01", "2025-02", "2025-03"]


# ---------------------------------------------------------------------------
# Stub factories
# ---------------------------------------------------------------------------

def _mat(mat_num, name="Mat", product_type=ProductType.BULK_PRODUCT,
         grouped_production_line=None, production_line=None,
         mill_machine_group=None, packaging_machine_group=None,
         fte_requirements=1.0):
    return Material(
        material_number=mat_num, name=name, product_type=product_type,
        product_family="FAM", spc_product="", product_cluster="", product_name="",
        grouped_production_line=grouped_production_line, production_line=production_line,
        mill_machine_group=mill_machine_group, packaging_machine_group=packaging_machine_group,
        fte_requirements=fte_requirements,
    )


def _machine(code, oee=1.0, group="ZZ_GROUP01", shift=ShiftSystem.THREE_SHIFT,
             availability=None):
    avail = availability or {p: 1.0 for p in PERIODS}
    return Machine(
        machine_id=f"Z_MACH_{code}", machine_code=code, name=f"Machine {code}",
        oee=oee, machine_group=group, availability_by_period=avail, shift_system=shift,
    )


def _routing(work_center, base_qty=100.0, std_time=1.0):
    return SimpleNamespace(work_center=work_center, base_quantity=base_qty, standard_time=std_time)


def _make_data(
    machines, groups, materials, production_plan, routings_map,
    periods=None, shift_hours=None, fte_hours_per_year=1492,
    config=None, bom=None,
):
    return SimpleNamespace(
        periods=periods or PERIODS,
        machines=machines,
        machine_groups=groups,
        materials=materials,
        config=config,
        bom=bom or [],
        shift_hours=shift_hours or {
            "2-shift system": 347.0,
            "3-shift system": 520.0,
            "24/7 production": 730.0,
        },
        fte_hours_per_year=fte_hours_per_year,
        get_all_routings=lambda m: routings_map.get(m, []),
        default_shift_name="3-shift system",
    )


def _minimal_setup(
    oee=1.0, availability=None, shift=ShiftSystem.THREE_SHIFT,
    production_plan=None, std_time=1.0, base_qty=100.0,
):
    """Single machine, single material, single group."""
    mc = _machine("MC1", oee=oee, group="ZZ_GROUP01", shift=shift,
                  availability=availability or {p: 1.0 for p in PERIODS})
    grp = MachineGroup("ZZ_GROUP01", ["MC1"])
    mat = _mat("ZZ_GROUP01", name="Group Material", fte_requirements=1.0)
    prod_mat = _mat("MAT-1")
    machines = {"MC1": mc}
    materials = {"ZZ_GROUP01": mat, "MAT-1": prod_mat}
    groups = {"ZZ_GROUP01": grp}
    plan = production_plan or {"MAT-1": {p: 100.0 for p in PERIODS}}
    routings = {"MAT-1": [_routing("MC1", base_qty=base_qty, std_time=std_time)]}
    data = _make_data(machines, groups, materials, plan, routings)
    return data, plan


# ---------------------------------------------------------------------------
# _calculate_capacity_utilization
# ---------------------------------------------------------------------------

class TestCapacityUtilization:
    def test_hours_computed_from_production_and_routing(self):
        # AUX2 = base_qty / std_time = 100/2 = 50. Hours = prod_qty / AUX2 = 100/50 = 2
        data, plan = _minimal_setup(base_qty=100.0, std_time=2.0)
        eng = CapacityEngine(data, plan)
        eng._calculate_capacity_utilization()
        # Find the machine-level row for MC1
        mc_rows = [r for r in eng.rows_07_cap if r.material_name == "MC1"]
        assert mc_rows, "No machine-level row for MC1"
        assert mc_rows[0].values["2025-01"] == pytest.approx(2.0)

    def test_zero_production_gives_zero_hours(self):
        data, _ = _minimal_setup()
        plan = {"MAT-1": {p: 0.0 for p in PERIODS}}
        eng = CapacityEngine(data, plan)
        eng._calculate_capacity_utilization()
        mc_rows = [r for r in eng.rows_07_cap if r.material_name == "MC1"]
        assert mc_rows[0].values["2025-01"] == pytest.approx(0.0)

    def test_oee_divides_raw_hours(self):
        # OEE=0.8: machine uses raw_hours / 0.8 more time
        data, plan = _minimal_setup(oee=0.8, base_qty=100.0, std_time=1.0)
        eng = CapacityEngine(data, plan)
        eng._calculate_capacity_utilization()
        mc_rows = [r for r in eng.rows_07_cap if r.material_name == "MC1"]
        # raw_hours = 100/100 = 1; machine_hours = 1 / 0.8 = 1.25
        assert mc_rows[0].values["2025-01"] == pytest.approx(1.25)

    def test_group_row_emitted(self):
        data, plan = _minimal_setup()
        eng = CapacityEngine(data, plan)
        eng._calculate_capacity_utilization()
        group_rows = [r for r in eng.rows_07_cap if r.material_number == "ZZ_GROUP01"]
        assert group_rows, "No group-level row"

    def test_material_without_routing_skipped(self):
        data, _ = _minimal_setup()
        plan = {"GHOST": {p: 100.0 for p in PERIODS}}  # no routing
        data.get_all_routings = lambda m: []
        eng = CapacityEngine(data, plan)
        eng._calculate_capacity_utilization()
        mat_rows = [r for r in eng.rows_07_cap if r.material_number == "GHOST"]
        assert mat_rows == []


# ---------------------------------------------------------------------------
# _calculate_utilization_rate
# ---------------------------------------------------------------------------

class TestUtilizationRate:
    def test_utilization_rate_computed(self):
        # shift_hours=520, availability=1.0, machine hours=2 → rate = 2/520
        data, plan = _minimal_setup(base_qty=100.0, std_time=0.5)
        # AUX2 = 100/0.5 = 200, hours = 100/200 = 0.5 per period
        eng = CapacityEngine(data, plan)
        results = eng.calculate()
        util_rows = results[LineType.UTILIZATION_RATE.value]
        assert util_rows, "No utilization rate rows"
        rate = util_rows[0].values["2025-01"]
        # rate = 0.5 / (520 * 1.0) ≈ 0.000962
        assert 0.0 <= rate <= 1.0

    def test_unlimited_machine_has_rate_one(self):
        mc = _machine("UNLIMITED", oee=1.0, group="ZZ_GROUP01",
                      shift=ShiftSystem.UNLIMITED)
        grp = MachineGroup("ZZ_GROUP01", ["UNLIMITED"])
        mat = _mat("ZZ_GROUP01", fte_requirements=1.0)
        prod_mat = _mat("MAT-1")
        data = _make_data(
            machines={"UNLIMITED": mc}, groups={"ZZ_GROUP01": grp},
            materials={"ZZ_GROUP01": mat, "MAT-1": prod_mat},
            production_plan={"MAT-1": {p: 100.0 for p in PERIODS}},
            routings_map={"MAT-1": [_routing("UNLIMITED")]},
        )
        eng = CapacityEngine(data, {"MAT-1": {p: 100.0 for p in PERIODS}})
        results = eng.calculate()
        util_rows = results[LineType.UTILIZATION_RATE.value]
        assert util_rows[0].values["2025-01"] == pytest.approx(1.0)

    def test_zero_availability_gives_zero_rate(self):
        data, plan = _minimal_setup(
            availability={p: 0.0 for p in PERIODS},
        )
        eng = CapacityEngine(data, plan)
        results = eng.calculate()
        util_rows = results[LineType.UTILIZATION_RATE.value]
        assert util_rows[0].values["2025-01"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# _calculate_fte_requirements
# ---------------------------------------------------------------------------

class TestFTERequirements:
    def test_fte_row_emitted_per_group(self):
        data, plan = _minimal_setup()
        eng = CapacityEngine(data, plan)
        results = eng.calculate()
        fte_rows = results[LineType.FTE_REQUIREMENTS.value]
        group_fte = [r for r in fte_rows if r.material_number == "ZZ_GROUP01"]
        assert group_fte, "No FTE row for ZZ_GROUP01"

    def test_fte_calculated_as_hours_per_monthly_fte(self):
        # With known hours and FTE hours, verify the ratio
        data, plan = _minimal_setup(base_qty=100.0, std_time=1.0)
        # hours = 100/100 = 1 per period per machine (OEE=1)
        # FTE = hours / (1492/12)
        eng = CapacityEngine(data, plan)
        results = eng.calculate()
        fte_rows = results[LineType.FTE_REQUIREMENTS.value]
        group_fte = [r for r in fte_rows if r.material_number == "ZZ_GROUP01"]
        fte_val = group_fte[0].values["2025-01"]
        expected = 1.0 / (1492 / 12)
        assert fte_val == pytest.approx(expected, rel=0.01)

    def test_zero_production_gives_zero_fte(self):
        data, _ = _minimal_setup()
        plan = {"MAT-1": {p: 0.0 for p in PERIODS}}
        eng = CapacityEngine(data, plan)
        results = eng.calculate()
        fte_rows = results[LineType.FTE_REQUIREMENTS.value]
        group_fte = [r for r in fte_rows if r.material_number == "ZZ_GROUP01"]
        assert group_fte[0].values["2025-01"] == pytest.approx(0.0)

    def test_a_group_with_fte_requirements_zero_needs_no_fte(self):
        """Ankerkade ZZ_GROUP03 (PDS01): FTE requirements 0 in de Material master.
        Het klant-Excel rekent met 0; het programma gaf 1 FTE per groep."""
        data, plan = _minimal_setup()
        data.materials["ZZ_GROUP01"] = _mat("ZZ_GROUP01", name="Group Material",
                                            fte_requirements=0.0)
        results = CapacityEngine(data, plan).calculate()
        row = next(r for r in results[LineType.FTE_REQUIREMENTS.value]
                   if r.material_number == "ZZ_GROUP01")
        assert all(value == 0.0 for value in row.values.values())
        assert float(row.aux_column) == 0.0

    def test_a_group_without_master_record_keeps_the_fallback_of_one_fte(self):
        """Groepen komen uit de Material master; valt het record na het opbouwen
        weg, dan blijft de terugval naar 1 FTE (het oude resultaat)."""
        data, plan = _minimal_setup()
        eng = CapacityEngine(data, plan)
        del data.materials["ZZ_GROUP01"]
        results = eng.calculate()
        row = next(r for r in results[LineType.FTE_REQUIREMENTS.value]
                   if r.material_number == "ZZ_GROUP01")
        assert row.values["2025-01"] == pytest.approx(1.0 / (1492 / 12), rel=0.01)
        assert float(row.aux_column) == 1.0

    def test_a_truck_counts_the_materials_whose_type_text_is_its_name(self):
        """Winterswijk ZZZZ_TRUCK03 'Container': vier materialen met producttype
        'Container' in de Material master, omgezet naar 'Other'. Het klant-Excel
        vergelijkt de tekst van kolom C van de Planning sheet; het programma
        vergeleek de omgezette soort en gaf 0 uur."""
        data, plan = _minimal_setup()
        container = _mat("C1", product_type=ProductType.OTHER)
        container.product_type_raw = "Container"
        bulk = _mat("B1", product_type=ProductType.BULK_PRODUCT)
        bulk.product_type_raw = "Bulk Product"
        unnamed = _mat("B2", product_type=ProductType.BULK_PRODUCT)
        unnamed.product_type_raw = "nan"                 # geen tekst: de omgezette soort telt
        truck = _mat("ZZZZ_TRUCK03", name="Container", product_type=ProductType.OTHER)
        truck.ton_per_truck, truck.time_per_truck = 22.0, 1.2
        truck.product_type_raw = "01. Demand forecast"
        bulk_truck = _mat("ZZZZ_TRUCK01", name="Bulk Product", product_type=ProductType.OTHER)
        bulk_truck.ton_per_truck, bulk_truck.time_per_truck = 25.0, 1.0
        bulk_truck.product_type_raw = "01. Demand forecast"
        data.materials.update({"C1": container, "B1": bulk, "B2": unnamed,
                               "ZZZZ_TRUCK03": truck, "ZZZZ_TRUCK01": bulk_truck})
        demand = {"C1": {p: 220.0 for p in PERIODS}, "B1": {p: 100.0 for p in PERIODS},
                  "B2": {p: 50.0 for p in PERIODS}}
        eng = CapacityEngine(data, plan, all_line_data={LineType.DEMAND_FORECAST.value: demand})
        hours = eng._compute_truck_hours()
        assert hours["ZZZZ_TRUCK03"]["2025-01"] == pytest.approx(220.0 / 22.0 * 1.2)
        assert hours["ZZZZ_TRUCK01"]["2025-01"] == pytest.approx(150.0 / 25.0)

    @pytest.mark.parametrize("type_text, truck_name", [
        ("bulk product", "Bulk Product"),      # SUMIFS kijkt niet naar hoofdletters
        ("Container", "Container "),           # een spatie achter de naam van de vrachtwagen
        (" Container", "container"),
    ])
    def test_a_truck_matches_its_type_text_like_the_workbook(self, type_text, truck_name):
        """Het klant-Excel vergelijkt met SUMIFS: hoofdletters tellen niet. Een
        spatie ervoor of erachter telt hier aan geen van beide kanten (een
        tikfout, geen andere vrachtwagen). Vóór de vergelijking op de tekst gaf
        'bulk product' via de omgezette soort wel uren; dat blijft zo."""
        data, plan = _minimal_setup()
        material = _mat("M1", product_type=ProductType.BULK_PRODUCT)
        material.product_type_raw = type_text
        truck = _mat("ZZZZ_TRUCK01", name=truck_name, product_type=ProductType.OTHER)
        truck.ton_per_truck, truck.time_per_truck = 22.0, 1.2
        truck.product_type_raw = "01. Demand forecast"
        data.materials.update({"M1": material, "ZZZZ_TRUCK01": truck})
        demand = {"M1": {p: 220.0 for p in PERIODS}}
        eng = CapacityEngine(data, plan, all_line_data={LineType.DEMAND_FORECAST.value: demand})
        assert eng._compute_truck_hours()["ZZZZ_TRUCK01"]["2025-01"] == pytest.approx(12.0)

    def test_a_truck_on_a_line_type_without_rows_has_no_hours(self):
        """Een vrachtwagen op lijn 06 terwijl er geen productieplan is: SUMIFS over
        geen regels is 0, niet de vraag van lijn 01. Alleen een lijntype dat niet
        bestaat (leeg, 'Other') valt terug op lijn 01."""
        data, plan = _minimal_setup()
        material = _mat("M1", product_type=ProductType.BULK_PRODUCT)
        material.product_type_raw = "Container"
        on_production = _mat("ZZZZ_TRUCK06", name="Container", product_type=ProductType.OTHER)
        on_production.ton_per_truck, on_production.time_per_truck = 22.0, 1.2
        on_production.product_type_raw = LineType.PRODUCTION_PLAN.value
        unknown = _mat("ZZZZ_TRUCK99", name="Container", product_type=ProductType.OTHER)
        unknown.ton_per_truck, unknown.time_per_truck = 22.0, 1.2
        unknown.product_type_raw = "Other"
        data.materials.update({"M1": material, "ZZZZ_TRUCK06": on_production, "ZZZZ_TRUCK99": unknown})
        demand = {"M1": {p: 220.0 for p in PERIODS}}
        eng = CapacityEngine(data, plan, all_line_data={LineType.DEMAND_FORECAST.value: demand,
                                                        LineType.PRODUCTION_PLAN.value: {}})
        hours = eng._compute_truck_hours()
        assert hours["ZZZZ_TRUCK06"]["2025-01"] == 0.0
        assert hours["ZZZZ_TRUCK99"]["2025-01"] == pytest.approx(12.0)

    def test_trucks_follow_the_same_rule(self):
        """Een vrachtwagenregel met FTE requirements 0 heeft geen FTE nodig; zonder
        masterrecord blijft de terugval naar 1."""
        data, plan = _minimal_setup()
        data.materials["ZZ_TRUCK"] = _mat("ZZ_TRUCK", name="Trucks", fte_requirements=0.0)
        eng = CapacityEngine(data, plan)
        eng._truck_hours_cache = {"ZZ_TRUCK": {p: 10.0 for p in PERIODS},
                                  "ZZ_TRUCK_ZONDER_RECORD": {p: 10.0 for p in PERIODS}}
        eng.rows_12 = []
        eng._calculate_truck_fte()
        rows = {r.material_number: r for r in eng.rows_12}
        assert all(value == 0.0 for value in rows["ZZ_TRUCK"].values.values())
        assert rows["ZZ_TRUCK_ZONDER_RECORD"].values["2025-01"] == pytest.approx(10.0 / (1492 / 12))


# ---------------------------------------------------------------------------
# _calculate_shift_availability (Line 11)
# ---------------------------------------------------------------------------

class TestShiftAvailability:
    def test_shift_availability_row_emitted_per_group(self):
        data, plan = _minimal_setup()
        eng = CapacityEngine(data, plan)
        results = eng.calculate()
        avail_rows = results[LineType.SHIFT_AVAILABILITY.value]
        assert any(r.material_number == "ZZ_GROUP01" for r in avail_rows)

    def test_shift_hours_value_matches_default(self):
        data, plan = _minimal_setup()
        eng = CapacityEngine(data, plan)
        results = eng.calculate()
        avail_rows = results[LineType.SHIFT_AVAILABILITY.value]
        grp_row = next(r for r in avail_rows if r.material_number == "ZZ_GROUP01")
        # Default is 3-shift = 520 hours/month
        assert grp_row.values["2025-01"] == pytest.approx(520.0)

    def test_machine_shift_hours_override_updates_group_shift_availability(self):
        data, plan = _minimal_setup()
        data.machines["MC1"].shift_hours_override = 640.0

        eng = CapacityEngine(data, plan)
        results = eng.calculate()

        avail_rows = results[LineType.SHIFT_AVAILABILITY.value]
        grp_row = next(r for r in avail_rows if r.material_number == "ZZ_GROUP01")
        assert grp_row.values["2025-01"] == pytest.approx(640.0)
        assert grp_row.aux_2_column == "7680"


# ---------------------------------------------------------------------------
# Full calculate() output structure
# ---------------------------------------------------------------------------

class TestCalculateOutputStructure:
    def test_all_expected_line_types_returned(self):
        data, plan = _minimal_setup()
        eng = CapacityEngine(data, plan)
        results = eng.calculate()
        expected = {
            LineType.CAPACITY_UTILIZATION.value,
            LineType.AVAILABLE_CAPACITY.value,
            LineType.UTILIZATION_RATE.value,
            LineType.SHIFT_AVAILABILITY.value,
            LineType.FTE_REQUIREMENTS.value,
        }
        assert set(results.keys()) == expected

    def test_all_result_lists_are_lists(self):
        data, plan = _minimal_setup()
        eng = CapacityEngine(data, plan)
        results = eng.calculate()
        for key, rows in results.items():
            assert isinstance(rows, list), f"{key} is not a list"
