"""Botenplanning: vaste aanvoer per grondstof en maand.

Drie lagen: de gegevens zelf (modules/boat_plan.py), de rekenkern (een boot is
de inkoopontvangst van zijn maand) en de opslag (masterdata, die een import en
een maandupload overleeft).
"""

import json
from types import SimpleNamespace

import pytest
from flask import Flask

from modules import boat_plan
from modules.data_loader import DataLoader
from modules.inventory_engine import InventoryEngine
from modules.master_data import hydrate_loader, serialize_master
from modules.master_workbook import export_master_workbook, parse_master_workbook
from modules.models import LineType, ProductType
from tests.master_fixtures import fake_master_loader
from tests.test_inventory_engine import _make_data
from ui import master_store
from ui.routes.boat_plan import (
    apply_boat_plan_changes,
    build_boat_plan_view,
    create_boat_plan_blueprint,
)
from ui.routes.master_data import create_master_data_blueprint, keep_boat_plan

pytestmark = pytest.mark.no_fixture

PERIODS = ['2025-01', '2025-02', '2025-03', '2025-04', '2025-05', '2025-06']


# ---------------------------------------------------------------------------
# De gegevens
# ---------------------------------------------------------------------------

def test_normalise_keeps_boats_and_withdrawn_orders_and_drops_empty_materials():
    """Een hoeveelheid 0 is een ingetrokken order en blijft staan; alleen een
    materiaal zonder maanden valt weg."""
    plan = boat_plan.normalise({' M2 ': {'2025-03': 4000, '2025-01': 0, '2025-02': 1500.5},
                                'M9': {}, 'M7': {'2025-01': -0.0}})
    assert plan == {'M2': {'2025-01': 0.0, '2025-02': 1500.5, '2025-03': 4000.0},
                    'M7': {'2025-01': 0.0}}
    assert str(plan['M7']['2025-01']) == '0.0'           # geen min nul in de opslag
    assert boat_plan.is_withdrawn(plan['M2']['2025-01'])
    assert not boat_plan.is_withdrawn(plan['M2']['2025-02'])
    assert not boat_plan.is_withdrawn(None)


@pytest.mark.parametrize('raw, fragment', [
    ([], 'per materiaal'),
    ({'M2': [1, 2]}, 'per maand'),
    ({'M2': {'2025-13': 10}}, 'geen maand'),
    ({'M2': {'maart': 10}}, 'geen maand'),
    ({'M2': {'2025-03': 'veel'}}, 'getal'),
    ({'M2': {'2025-03': True}}, 'getal'),
    ({'M2': {'2025-03': -1}}, 'negatief'),
    ({'M2': {'2025-03': float('nan')}}, 'geldig getal'),
    ({'M2': {'2025-03': float('inf')}}, 'geldig getal'),
    ({'M2': {'2025-03': 1e12}}, 'te groot'),
    ({'M2': {'2025-03': 10 ** 400}}, 'te groot'),
    ({'': {'2025-03': 10}}, 'geen materiaalnummer'),
    ({'M2': {'2025-03': 1}, ' M2': {'2025-04': 1}}, 'meer dan eens'),
    ({'M2': {}, ' M2': {'2025-04': 1}}, 'meer dan eens'),
    ({'M2': {'2025-03': 0, ' 2025-03': 5}}, 'meer dan eens'),
])
def test_normalise_refuses_what_is_no_boat(raw, fragment):
    with pytest.raises(ValueError) as exc:
        boat_plan.normalise(raw)
    assert fragment in str(exc.value)


def test_check_warns_for_a_material_the_master_does_not_know():
    error, warnings = boat_plan.check({'M2': {'2025-03': 10}, 'X': {'2025-03': 5}}, ['M1', 'M2'])
    assert error is None
    assert len(warnings) == 1 and 'X' in warnings[0]


# ---------------------------------------------------------------------------
# De rekenkern
# ---------------------------------------------------------------------------

def _raw(lead_time=1, moq=1.0, boats=None, actuals=None, initial_stock=0.0, **extra):
    data = _make_data(
        mat_num='M2', periods=PERIODS, product_type=ProductType.RAW_MATERIAL,
        is_bom_parent=False, has_routing=False, in_purchase_sheet=True,
        purchase_moq=moq, safety_stock=0.0, initial_stock=initial_stock,
        lead_time=lead_time, purchase_actuals=actuals, **extra)
    if boats is not None:
        data.boat_plan = {'M2': boats}
    return data


def _calc(data, demand=100.0, **kwargs):
    return InventoryEngine(data).calculate_for_material(
        'M2', forecast={p: demand for p in data.periods},
        dependent_demand_agg={p: 0.0 for p in data.periods},
        dependent_demand_by_parent={}, **kwargs)


def _stock_closes(result, initial_stock=0.0, demand=100.0):
    stock = initial_stock
    for period in PERIODS:
        stock = stock - demand + result['purchase_receipt'][period]
        assert result['inventory'][period] == pytest.approx(stock)


def test_without_boats_the_plan_is_what_it_was():
    plain = _calc(_raw())
    empty = _calc(_raw(boats={}))
    absent_material = _raw()
    absent_material.boat_plan = {'ANDER': {'2025-03': 999.0}}
    assert empty['purchase_receipt'] == plain['purchase_receipt']
    assert _calc(absent_material)['purchase_receipt'] == plain['purchase_receipt']


def test_a_boat_is_the_receipt_of_its_month_and_the_rest_follows():
    # Vraag 100 per maand, levertijd 1. Boot van 450 in maart: de voorraad
    # daarna dekt april, mei en juni, dus daar hoeft niets meer te komen.
    result = _calc(_raw(boats={'2025-03': 450.0}))
    receipt = result['purchase_receipt']
    assert receipt['2025-01'] == 0.0                      # bevroren maand, geen boot
    assert receipt['2025-02'] == pytest.approx(200.0)     # tekort van jan en feb
    assert receipt['2025-03'] == pytest.approx(450.0)     # de boot, niet de behoefte van 100
    assert receipt['2025-04'] == 0.0
    assert receipt['2025-05'] == 0.0
    assert receipt['2025-06'] == 0.0
    _stock_closes(result)
    assert result['inventory']['2025-06'] == pytest.approx(50.0)


def test_a_boat_is_not_rounded_to_the_moq():
    result = _calc(_raw(moq=500.0, boats={'2025-03': 430.0}))
    assert result['purchase_receipt']['2025-03'] == pytest.approx(430.0)
    assert '2025-03' not in result['purch_raw_need']


def test_a_boat_also_arrives_inside_the_frozen_months():
    result = _calc(_raw(lead_time=3, boats={'2025-02': 800.0}))
    receipt = result['purchase_receipt']
    assert receipt['2025-01'] == 0.0
    assert receipt['2025-02'] == pytest.approx(800.0)
    assert receipt['2025-03'] == 0.0
    _stock_closes(result)


def test_a_boat_goes_before_the_po_quantity_of_the_purchase_sheet():
    actuals = {'M2': {'2025-01': 120.0, '2025-02': 70.0, '2025-03': 60.0}}
    plain = _calc(_raw(lead_time=2, actuals=actuals))
    assert plain['purchase_receipt']['2025-01'] == pytest.approx(120.0)
    assert plain['purchase_receipt']['2025-02'] == pytest.approx(70.0)
    assert plain['purchase_receipt']['2025-03'] == pytest.approx(60.0)

    frozen = _calc(_raw(lead_time=2, actuals=actuals, boats={'2025-02': 900.0}))
    assert frozen['purchase_receipt']['2025-01'] == pytest.approx(120.0)   # PO blijft
    assert frozen['purchase_receipt']['2025-02'] == pytest.approx(900.0)   # boot gaat voor
    assert frozen['purchase_receipt']['2025-03'] == pytest.approx(60.0)
    _stock_closes(frozen)

    first_flexible = _calc(_raw(lead_time=2, actuals=actuals, boats={'2025-03': 900.0}))
    assert first_flexible['purchase_receipt']['2025-03'] == pytest.approx(900.0)
    _stock_closes(first_flexible)

    later = _calc(_raw(lead_time=2, actuals=actuals, boats={'2025-05': 900.0}))
    assert later['purchase_receipt']['2025-05'] == pytest.approx(900.0)
    assert later['purchase_receipt']['2025-06'] == 0.0
    _stock_closes(later)


def test_an_edit_in_the_instance_goes_before_the_boat():
    result = _calc(_raw(boats={'2025-03': 450.0, '2025-05': 300.0}),
                   fixed_purchase_receipt={'2025-03': 25.0})
    assert result['purchase_receipt']['2025-03'] == pytest.approx(25.0)
    assert result['purchase_receipt']['2025-05'] == pytest.approx(300.0)
    _stock_closes(result)


@pytest.mark.parametrize('month', ['2025-02', '2025-03', '2025-05'])   # bevroren, eerste vrije, later
@pytest.mark.parametrize('actuals', [None, {'M2': {}}, {'M2': {'2025-01': 120.0, '2025-02': 70.0, '2025-03': 60.0}}])
@pytest.mark.parametrize('manual', [0.0, 25.0])
def test_an_edit_in_a_boat_month_also_goes_before_the_po_quantity(month, actuals, manual):
    result = _calc(_raw(lead_time=2, actuals=actuals, boats={month: 900.0}),
                   fixed_purchase_receipt={month: manual})
    assert result['purchase_receipt'][month] == pytest.approx(manual)
    _stock_closes(result)


# Een ingetrokken order: de ontvangst van die maand ligt vast op 0.

def test_a_withdrawn_order_keeps_the_receipt_of_its_month_at_zero():
    # Vraag 100 per maand, levertijd 1: zonder botenplanning komt er in
    # februari 200 en daarna elke maand 100.
    plain = _calc(_raw())
    assert plain['purchase_receipt']['2025-03'] == pytest.approx(100.0)

    result = _calc(_raw(boats={'2025-03': 0.0}))
    receipt = result['purchase_receipt']
    assert receipt['2025-02'] == pytest.approx(200.0)
    assert receipt['2025-03'] == 0.0                      # ingetrokken
    assert receipt['2025-04'] == pytest.approx(200.0)     # het tekort van maart komt in april
    assert receipt['2025-05'] == pytest.approx(100.0)
    assert result['inventory']['2025-03'] == pytest.approx(-100.0)
    assert '2025-03' not in result['purch_raw_need']      # geen MOQ-waarschuwing op een vaste maand
    assert result['purchase_plan']['2025-02'] == 0.0      # en dus ook geen bestelling een levertijd eerder
    _stock_closes(result)


def test_an_empty_month_is_not_a_withdrawn_order():
    """Leeg en 0 zijn niet hetzelfde: zonder afspraak rekent de planning zelf."""
    plain = _calc(_raw())
    elsewhere = _calc(_raw(boats={'2025-06': 0.0}))
    for period in PERIODS[:5]:
        assert elsewhere['purchase_receipt'][period] == plain['purchase_receipt'][period]
    assert plain['purchase_receipt']['2025-06'] == pytest.approx(100.0)
    assert elsewhere['purchase_receipt']['2025-06'] == 0.0


def test_a_withdrawn_order_is_not_rounded_up_to_the_moq():
    result = _calc(_raw(moq=500.0, boats={'2025-03': 0.0}))
    assert result['purchase_receipt']['2025-03'] == 0.0


def test_a_withdrawn_order_goes_before_the_po_quantity_of_the_purchase_sheet():
    actuals = {'M2': {'2025-01': 120.0, '2025-02': 70.0, '2025-03': 60.0}}
    frozen = _calc(_raw(lead_time=2, actuals=actuals, boats={'2025-02': 0.0}))
    assert frozen['purchase_receipt']['2025-01'] == pytest.approx(120.0)   # PO blijft
    assert frozen['purchase_receipt']['2025-02'] == 0.0                    # ingetrokken, ook al staat er een PO
    assert frozen['purchase_receipt']['2025-03'] == pytest.approx(60.0)
    _stock_closes(frozen)

    first_flexible = _calc(_raw(lead_time=2, actuals=actuals, boats={'2025-03': 0.0}))
    assert first_flexible['purchase_receipt']['2025-02'] == pytest.approx(70.0)
    assert first_flexible['purchase_receipt']['2025-03'] == 0.0
    _stock_closes(first_flexible)

    later = _calc(_raw(lead_time=2, actuals=actuals, boats={'2025-05': 0.0}))
    assert later['purchase_receipt']['2025-05'] == 0.0
    _stock_closes(later)


def test_an_edit_in_the_instance_goes_before_a_withdrawn_order():
    result = _calc(_raw(boats={'2025-03': 0.0}), fixed_purchase_receipt={'2025-03': 25.0})
    assert result['purchase_receipt']['2025-03'] == pytest.approx(25.0)
    _stock_closes(result)


def test_a_material_that_is_bought_and_made_takes_the_withdrawn_order_too():
    data = _raw(boats={'2025-03': 0.0}, is_pap=True, pap_fraction=0.5,
                production_ceiling=1.0, lot_size=1.0)
    result = _calc(data)
    assert result['purchase_receipt']['2025-03'] == 0.0
    stock = 0.0
    for period in PERIODS:
        stock = stock - 100.0 + result['purchase_receipt'][period] + result['production_plan'][period]
        assert result['inventory'][period] == pytest.approx(stock)


def test_boats_outside_the_horizon_do_nothing():
    plain = _calc(_raw())
    result = _calc(_raw(boats={'2024-12': 5000.0, '2025-07': 5000.0}))
    assert result['purchase_receipt'] == plain['purchase_receipt']
    withdrawn = _calc(_raw(boats={'2024-12': 0.0, '2025-07': 0.0}))
    assert withdrawn['purchase_receipt'] == plain['purchase_receipt']


def test_a_produced_material_ignores_a_boat():
    data = _make_data(mat_num='M2', periods=PERIODS, safety_stock=0.0)
    plain = InventoryEngine(data).calculate_for_material(
        'M2', forecast={p: 100.0 for p in PERIODS},
        dependent_demand_agg={p: 0.0 for p in PERIODS}, dependent_demand_by_parent={})
    data.boat_plan = {'M2': {'2025-03': 450.0}}
    boated = InventoryEngine(data).calculate_for_material(
        'M2', forecast={p: 100.0 for p in PERIODS},
        dependent_demand_agg={p: 0.0 for p in PERIODS}, dependent_demand_by_parent={})
    assert boated['purchase_receipt'] is None
    assert boated['production_plan'] == plain['production_plan']


def test_purchase_plan_orders_the_boat_one_lead_time_earlier():
    result = _calc(_raw(lead_time=2, boats={'2025-05': 900.0}))
    assert result['purchase_plan']['2025-03'] == pytest.approx(900.0)


def test_a_material_that_is_bought_and_made_takes_the_boat_too():
    data = _raw(boats={'2025-03': 450.0}, is_pap=True, pap_fraction=0.5,
                production_ceiling=1.0, lot_size=1.0)
    result = _calc(data)
    assert result['purchase_receipt']['2025-03'] == pytest.approx(450.0)
    stock = 0.0
    for period in PERIODS:
        stock = stock - 100.0 + result['purchase_receipt'][period] + result['production_plan'][period]
        assert result['inventory'][period] == pytest.approx(stock)


# ---------------------------------------------------------------------------
# De opslag
# ---------------------------------------------------------------------------

def _master(boats=None):
    loader = fake_master_loader()
    if boats is not None:
        loader.boat_plan = boats
    return json.loads(json.dumps(serialize_master(loader), default=str))


def test_master_round_trip_carries_the_boats():
    master = _master({'M2': {'2026-03': 4000.0}})
    assert master['boat_plan'] == {'M2': {'2026-03': 4000.0}}
    probe = DataLoader(master_data=master)
    hydrate_loader(probe, master)
    assert probe.boat_plan == {'M2': {'2026-03': 4000.0}}


def test_master_and_workbook_carry_a_withdrawn_order(tmp_path):
    """Een ingetrokken order (hoeveelheid 0) overleeft opslaan, inlezen en het
    masterwerkboek: anders zou de planning de order na een herstart of een
    import stil weer bestellen."""
    boats = {'M2': {'2026-03': 4000.0, '2026-04': 0.0}}
    master = _master(boats)
    assert master['boat_plan'] == boats
    probe = DataLoader(master_data=master)
    hydrate_loader(probe, master)
    assert probe.boat_plan == boats
    path = tmp_path / 'SOP_Masterdata_NLX1.xlsx'
    export_master_workbook(master, path, site='NLX1', store_version=3)
    parsed, _meta = parse_master_workbook(path)
    assert parsed['boat_plan'] == boats


def test_a_master_from_before_the_boats_loads_without_them():
    master = _master()
    master.pop('boat_plan')
    probe = DataLoader(master_data=master)
    hydrate_loader(probe, master)
    assert probe.boat_plan == {}


def test_master_workbook_carries_the_boats(tmp_path):
    master = _master({'M2': {'2026-03': 4000.0, '2026-07': 1250.5}})
    path = tmp_path / 'SOP_Masterdata_NLX1.xlsx'
    export_master_workbook(master, path, site='NLX1', store_version=3)
    parsed, _meta = parse_master_workbook(path)
    assert parsed['boat_plan'] == master['boat_plan']


def test_master_workbook_without_the_sheet_leaves_the_boats_alone(tmp_path):
    import openpyxl
    master = _master({'M2': {'2026-03': 4000.0}})
    path = tmp_path / 'SOP_Masterdata_NLX1.xlsx'
    export_master_workbook(master, path, site='NLX1', store_version=3)
    wb = openpyxl.load_workbook(path)
    del wb['Botenplanning']
    wb.save(path)
    parsed, _meta = parse_master_workbook(path)
    assert 'boat_plan' not in parsed
    keep_boat_plan(master, parsed)
    assert parsed['boat_plan'] == {'M2': {'2026-03': 4000.0}}


def test_master_workbook_row_without_quantity_is_refused_not_read_as_no_boats(tmp_path):
    import openpyxl
    from modules.master_workbook import MasterWorkbookError
    master = _master({'M2': {'2026-03': 4000.0}})
    path = tmp_path / 'SOP_Masterdata_NLX1.xlsx'
    export_master_workbook(master, path, site='NLX1', store_version=3)
    wb = openpyxl.load_workbook(path)
    wb['Botenplanning']['C2'] = None
    wb.save(path)
    with pytest.raises(MasterWorkbookError) as exc:
        parse_master_workbook(path)
    assert 'hoeveelheid ontbreekt' in str(exc.value)


def test_master_workbook_reads_a_month_typed_as_a_date(tmp_path):
    import datetime
    import openpyxl
    master = _master({'M2': {'2026-03': 4000.0}})
    path = tmp_path / 'SOP_Masterdata_NLX1.xlsx'
    export_master_workbook(master, path, site='NLX1', store_version=3)
    wb = openpyxl.load_workbook(path)
    wb['Botenplanning']['B2'] = datetime.datetime(2026, 4, 1)
    wb.save(path)
    parsed, _meta = parse_master_workbook(path)
    assert parsed['boat_plan'] == {'M2': {'2026-04': 4000.0}}


def test_an_import_that_brings_boats_replaces_them():
    incoming = {'boat_plan': {}}
    keep_boat_plan({'boat_plan': {'M2': {'2026-03': 4000.0}}}, incoming)
    assert incoming['boat_plan'] == {}


# ---------------------------------------------------------------------------
# Het scherm
# ---------------------------------------------------------------------------

def test_apply_changes_sets_removes_and_keeps_what_is_not_named():
    master = _master({'M2': {'2025-11': 100.0, '2026-03': 4000.0, '2026-04': 500.0}})
    candidate = apply_boat_plan_changes(
        master, {'M2': {'2026-03': 4200, '2026-04': None, '2026-06': 800}}, {'M2': 3})
    assert candidate['boat_plan'] == {'M2': {'2025-11': 100.0, '2026-03': 4200.0, '2026-06': 800.0}}
    assert candidate['purchase']['lead_times']['M2'] == 3
    assert master['boat_plan']['M2']['2026-03'] == 4000.0          # het origineel blijft


def test_apply_changes_withdraws_with_zero_and_gives_the_month_back_with_none():
    """0 trekt de order van een maand in; None geeft de maand terug aan de planning."""
    master = _master({'M2': {'2026-03': 4000.0, '2026-04': 0.0}})
    candidate = apply_boat_plan_changes(
        master, {'M2': {'2026-03': 0, '2026-04': None, '2026-05': 0.0}}, None)
    assert candidate['boat_plan'] == {'M2': {'2026-03': 0.0, '2026-05': 0.0}}
    back = apply_boat_plan_changes(candidate, {'M2': {'2026-03': None, '2026-05': None}}, None)
    assert back['boat_plan'] == {}


@pytest.mark.parametrize('boats, lead_times', [
    ({'M2': {'2026-03': -5}}, None),
    ({'M2': {'2026-3': 5}}, None),
    ({'M2': 5}, None),
    (None, {'M2': 1.5}),
    (None, {'M2': -1}),
    (None, {'M2': 99}),
    (None, {'M2': 'twee'}),
    (None, {'M2': float('inf')}),
    (None, {'M2': 10 ** 400}),
    ({'M2': {'2026-03': 1}, ' M2 ': {'2026-03': 2}}, None),
    ({'M2': {'2026-03': 1, ' 2026-03': 2}}, None),
    (None, {'M2': 1, ' M2': 2}),
])
def test_apply_changes_refuses_nonsense(boats, lead_times):
    with pytest.raises(ValueError):
        apply_boat_plan_changes(_master(), boats, lead_times)


def test_view_without_instance_lists_purchase_materials_and_a_timeline():
    view = build_boat_plan_view(_master({'M2': {'2026-02': 4000.0, '2030-01': 1.0}}))
    assert view['planned'] is False
    assert view['periods'] == ['2026-01', '2026-02', '2026-03']
    assert view['timeline'][-1] == '2026-09'
    row = next(r for r in view['rows'] if r['material'] == 'M2')
    assert row['boats'] == {'2026-02': 4000.0, '2030-01': 1.0}
    assert row['boats_after'] == 1 and row['boats_before'] == 0
    assert row['withdrawn_after'] == 0
    assert row['receipt'] is None


def test_view_shows_withdrawn_orders_and_counts_them_apart_from_boats():
    view = build_boat_plan_view(_master({'M2': {'2026-02': 0.0, '2030-01': 0.0, '2030-02': 5.0}}))
    row = next(r for r in view['rows'] if r['material'] == 'M2')
    assert row['boats'] == {'2026-02': 0.0, '2030-01': 0.0, '2030-02': 5.0}
    assert row['boats_after'] == 1 and row['withdrawn_after'] == 1


def _instance(boats, lead_time, receipt_materials=('M2',)):
    """Een open instantie zoals het scherm haar ziet: periodes, boten, levertijd, lijn 06."""
    periods = ['2026-01', '2026-02', '2026-03']
    row = lambda material: SimpleNamespace(material_number=material, starting_stock=0.0,
                                           values={p: 0.0 for p in periods})
    data = SimpleNamespace(periods=periods, boat_plan=boats, materials={},
                           get_lead_time=lambda material: lead_time)
    return SimpleNamespace(data=data, results={
        LineType.PURCHASE_RECEIPT.value: [row(m) for m in receipt_materials]})


def test_view_marks_an_instance_that_still_counts_with_other_boats_or_lead_time():
    master = _master({'M2': {'2026-02': 4000.0}})
    master['purchase']['lead_times']['M2'] = 2
    current = build_boat_plan_view(master, _instance({'M2': {'2026-02': 4000.0}}, 2))
    assert current['planned'] is True and current['stale'] is False
    other_boats = build_boat_plan_view(master, _instance({}, 2))
    assert next(r for r in other_boats['rows'] if r['material'] == 'M2')['stale'] is True
    other_lead_time = build_boat_plan_view(master, _instance({'M2': {'2026-02': 4000.0}}, 1))
    assert other_lead_time['stale'] is True
    # Een ingetrokken order waar de instantie nog niet mee rekent, telt ook.
    withdrawn = _master({'M2': {'2026-02': 0.0}})
    withdrawn['purchase']['lead_times']['M2'] = 2
    assert build_boat_plan_view(withdrawn, _instance({}, 2))['stale'] is True
    assert build_boat_plan_view(withdrawn, _instance({'M2': {'2026-02': 0.0}}, 2))['stale'] is False


@pytest.fixture
def boat_app(tmp_path):
    previous = master_store.get_store_path()
    path = tmp_path / 'master_store.json'
    master_store.set_store_path(path)
    master_store.save_master_store(path, _master(), source_filename='seed.xlsm')
    master_store.set_store_path(path)
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(create_boat_plan_blueprint(lambda: (None, None)))
    app.register_blueprint(create_master_data_blueprint({}, lambda: tmp_path / 'uploads'))
    yield SimpleNamespace(client=app.test_client(), path=path)
    master_store.set_store_path(previous) if previous else master_store.set_store_path(path)


def test_route_saves_boats_and_lead_time_in_one_version(boat_app):
    first = boat_app.client.get('/api/boat_plan').get_json()
    saved = boat_app.client.post('/api/boat_plan', json={
        'base_version': first['version'],
        'boats': {'M2': {'2026-02': 4000}}, 'lead_times': {'M2': 2}}).get_json()
    assert saved['success'] and saved['requires_recalculate']
    assert saved['version'] == first['version'] + 1
    assert saved['counts']['boat_plan'] == 1
    again = boat_app.client.get('/api/boat_plan').get_json()
    row = next(r for r in again['rows'] if r['material'] == 'M2')
    assert row['boats'] == {'2026-02': 4000.0} and row['lead_time'] == 2


def test_route_saves_a_withdrawn_order_and_gives_the_month_back(boat_app):
    first = boat_app.client.get('/api/boat_plan').get_json()
    saved = boat_app.client.post('/api/boat_plan', json={
        'base_version': first['version'], 'boats': {'M2': {'2026-02': 0}}}).get_json()
    assert saved['success'] and saved['requires_recalculate']
    shown = boat_app.client.get('/api/boat_plan').get_json()
    assert next(r for r in shown['rows'] if r['material'] == 'M2')['boats'] == {'2026-02': 0.0}
    # Dezelfde stand nog eens opslaan is geen wijziging.
    same = boat_app.client.post('/api/boat_plan', json={
        'base_version': saved['version'], 'boats': {'M2': {'2026-02': 0}}}).get_json()
    assert same['unchanged'] and same['version'] == saved['version']
    back = boat_app.client.post('/api/boat_plan', json={
        'base_version': saved['version'], 'boats': {'M2': {'2026-02': None}}}).get_json()
    assert back['success'] and back['requires_recalculate']
    again = boat_app.client.get('/api/boat_plan').get_json()
    assert next(r for r in again['rows'] if r['material'] == 'M2')['boats'] == {}


def test_route_refuses_a_stale_version_and_bad_input(boat_app):
    version = boat_app.client.get('/api/boat_plan').get_json()['version']
    stale = boat_app.client.post('/api/boat_plan', json={
        'base_version': version - 1, 'boats': {'M2': {'2026-02': 1}}})
    assert stale.status_code == 409
    bad = boat_app.client.post('/api/boat_plan', json={
        'base_version': version, 'boats': {'M2': {'2026-02': -1}}})
    assert bad.status_code == 400 and 'negatief' in bad.get_json()['error']
    # Getallen die geen float meer zijn: een nette weigering, geen fout 500.
    huge = boat_app.client.post('/api/boat_plan', data=(
        '{"base_version": %d, "boats": {"M2": {"2026-02": 1%s}}, "lead_times": {"M2": 1e309}}'
        % (version, '0' * 400)), content_type='application/json')
    assert huge.status_code == 400
    assert boat_app.client.get('/api/boat_plan').get_json()['version'] == version


def test_route_saving_nothing_new_keeps_the_version(boat_app):
    version = boat_app.client.get('/api/boat_plan').get_json()['version']
    same = boat_app.client.post('/api/boat_plan', json={'base_version': version, 'boats': {}}).get_json()
    assert same['unchanged'] and same['version'] == version


def test_the_generic_dataset_route_validates_boats_too(boat_app):
    version = boat_app.client.get('/api/boat_plan').get_json()['version']
    bad = boat_app.client.patch('/api/master_data/boat_plan', json={
        'value': {'M2': {'2026-99': 1}}, 'base_version': version})
    assert bad.status_code == 400
    good = boat_app.client.patch('/api/master_data/boat_plan', json={
        'value': {'M2': {'2026-02': 10}, 'ONBEKEND': {'2026-02': 5}}, 'base_version': version}).get_json()
    assert good['success'] and any('ONBEKEND' in w for w in good['warnings'])
