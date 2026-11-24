"""Botenplanning op het golden werkboek: de hele planning, niet één materiaal.

De testen in test_boat_plan.py rekenen één materiaal na met bedachte cijfers.
Hier draait de volledige planning van het golden werkboek, met de boten waar
ze in het programma staan: in de masterdata van de app. Dat bewijst drie dingen
die een test op één materiaal niet kan bewijzen:

- een boot raakt alleen zijn eigen materiaal, en geen cel daarbuiten;
- de behoudswetten van de planning (voorraadbalans, vraagopbouw) blijven gelden;
- wat de planner na een reeks bewerkingen op het scherm ziet, is wat een
  herstart van het programma opnieuw opbouwt.
"""

import contextlib
import copy
import io
import json
import math
import random

import pytest

from modules.data_loader import DataLoader
from modules.inventory_engine import ceiling_multiple
from modules.master_data import serialize_master
from modules.models import LineType as L
from tests.test_rekenkern_invarianten import inventory_balance_breaks, total_demand_breaks
from ui import master_store
from ui.engine_rebuild import build_clean_engine_for_session, install_clean_engine_baseline
from ui.replay import replay_pending_edits
from ui.state_snapshot import apply_machine_overrides
from ui.volume_change import (
    SHIFT_HOURS_LOOKUP_FALLBACK,
    apply_volume_change,
    recalculate_capacity_and_values,
)

PARAMETERS = {'planning_month': '2025-12', 'months_actuals': 11, 'months_forecast': 12}
_CACHE = {}


def _quiet():
    return contextlib.redirect_stdout(io.StringIO())


def _golden_master(golden_fixture_path):
    if 'master' not in _CACHE:
        with _quiet():
            loader = DataLoader(str(golden_fixture_path))
            loader.load_all()
        _CACHE['master'] = json.loads(json.dumps(serialize_master(loader), default=str))
    return copy.deepcopy(_CACHE['master'])


def _session(golden_fixture_path):
    return {
        'id': 'boten', 'file_path': str(golden_fixture_path), 'extract_files': None,
        'filename': golden_fixture_path.name, 'custom_name': 'Boten',
        'parameters': dict(PARAMETERS), 'metadata': {'planning_month': PARAMETERS['planning_month']},
        'pending_edits': {}, 'value_aux_overrides': {}, 'machine_overrides': {},
        'inventory_overrides': {}, 'capacity_overrides': {}, 'undo_stack': [], 'redo_stack': [],
        'added_products': [], 'value_results': {}, 'engine': None,
    }


def _build(golden_fixture_path, tmp_path, boats, sess=None):
    """De instantie zoals het programma haar bouwt, met deze boten in de masterdata."""
    master = _golden_master(golden_fixture_path)
    master['boat_plan'] = boats
    store = tmp_path / 'master_store.json'
    master_store.save_master_store(store, master, source_filename='golden.xlsm')
    master_store.set_store_path(store)
    sess = sess or _session(golden_fixture_path)
    with _quiet():
        engine = build_clean_engine_for_session(sess, {})
    assert engine is not None
    install_clean_engine_baseline(sess, engine, SHIFT_HOURS_LOOKUP_FALLBACK)
    sess['engine'] = engine
    return sess, engine


def _rows(engine):
    out = {}
    for line, rows in engine.results.items():
        for row in rows:
            out[(line, row.material_number, str(row.aux_column))] = row
    return out


def _close(a, b):
    return math.isclose(float(a or 0.0), float(b or 0.0), rel_tol=1e-9, abs_tol=1e-9)


def _differences(left, right, skip_materials=()):
    """(lijn, materiaal, maand, links, rechts) voor elke cel die verschilt."""
    rows_left, rows_right = _rows(left), _rows(right)
    out = []
    for key in sorted(set(rows_left) | set(rows_right)):
        if key[1] in skip_materials:
            continue
        a, b = rows_left.get(key), rows_right.get(key)
        if a is None or b is None:
            out.append((key[0], key[1], 'rij ontbreekt', a is not None, b is not None))
            continue
        if not _close(a.starting_stock, b.starting_stock):
            out.append((key[0], key[1], 'startvoorraad', a.starting_stock, b.starting_stock))
        for month in left.data.periods:
            if not _close(a.values.get(month), b.values.get(month)):
                out.append((key[0], key[1], month, a.values.get(month), b.values.get(month)))
    return out


def _pick_boats(engine):
    """Drie ingekochte materialen met vraag, elk een boot in een andere zone van de horizon."""
    periods = list(engine.data.periods)
    demand = {row.material_number: row for row in engine.results[L.TOTAL_DEMAND.value]}
    candidates = []
    for row in engine.results[L.PURCHASE_RECEIPT.value]:
        material = row.material_number
        if engine.data.is_purchased_and_produced(material):
            continue
        total = sum(float(demand[material].values.get(p, 0.0) or 0.0) for p in periods) if material in demand else 0.0
        if total > 0:
            candidates.append((material, total))
    candidates.sort()
    assert len(candidates) >= 3
    picked = [candidates[0][0], candidates[len(candidates) // 2][0], candidates[-1][0]]
    boats = {}
    for index, (material, months) in enumerate(zip(picked, ((0, 6), (1, 9), (3, 11)))):
        monthly = dict(candidates)[material] / len(periods)
        boats[material] = {periods[m]: round(monthly * (3 + index) + 7.25, 2) for m in months}
    return boats


@pytest.fixture
def plain(golden_fixture_path, tmp_path):
    _sess, engine = _build(golden_fixture_path, tmp_path, {})
    return engine


def test_boats_move_only_their_own_material_and_the_identities_hold(golden_fixture_path, tmp_path, plain):
    boats = _pick_boats(plain)
    _sess, engine = _build(golden_fixture_path, tmp_path, boats)

    receipts = {row.material_number: row for row in engine.results[L.PURCHASE_RECEIPT.value]}
    for material, months in boats.items():
        for month, quantity in months.items():
            assert receipts[material].values[month] == pytest.approx(quantity), (material, month)

    assert _differences(plain, engine, skip_materials=set(boats)) == []
    moved = {(line, material) for line, material, *_ in _differences(plain, engine)}
    assert {material for _line, material in moved} == set(boats)
    assert {line for line, _material in moved} <= {
        L.PURCHASE_RECEIPT.value, L.PURCHASE_PLAN.value, L.INVENTORY.value}

    assert inventory_balance_breaks(engine) == []
    assert total_demand_breaks(engine) == []


def test_an_empty_boat_plan_is_the_plan_without_the_dataset(golden_fixture_path, tmp_path, plain):
    master = _golden_master(golden_fixture_path)
    master.pop('boat_plan', None)
    store = tmp_path / 'zonder.json'
    master_store.save_master_store(store, master, source_filename='golden.xlsm')
    master_store.set_store_path(store)
    sess = _session(golden_fixture_path)
    with _quiet():
        engine = build_clean_engine_for_session(sess, {})
    assert _differences(plain, engine) == []


@pytest.mark.parametrize('seed', range(3))
def test_after_random_edits_the_live_plan_is_what_a_restart_rebuilds(
        golden_fixture_path, tmp_path, plain, edit_route_app, seed):
    boats = _pick_boats(plain)
    sess, engine = _build(golden_fixture_path, tmp_path, boats)
    periods = list(engine.data.periods)
    rnd = random.Random(seed)

    forecast_cells = [(row.material_number, month, row.aux_column)
                      for row in engine.results[L.DEMAND_FORECAST.value]
                      for month in periods if month in row.values]
    receipt_rows = {row.material_number: row for row in engine.results[L.PURCHASE_RECEIPT.value]}
    boat_cells = [(material, month) for material, months in boats.items() for month in months]

    with edit_route_app.app.app_context(), _quiet():
        for step in range(10):
            kind = rnd.random()
            if kind < 0.5:
                material, month, aux = rnd.choice(forecast_cells)
                line, value = L.DEMAND_FORECAST.value, rnd.choice([0.0, 12.5, 500.0, 25_000.0])
            elif kind < 0.8:
                # een bewerking precies op een bootmaand: die gaat voor op de boot
                material, month = rnd.choice(boat_cells)
                line, aux, value = L.PURCHASE_RECEIPT.value, receipt_rows[material].aux_column, rnd.choice([0.0, 33.0, 4_000.0])
            else:
                material = rnd.choice(sorted(boats))
                month = rnd.choice(periods)
                line, aux, value = L.PURCHASE_RECEIPT.value, receipt_rows[material].aux_column, rnd.choice([0.0, 77.0])
            response = apply_volume_change(sess, engine, line, material, month, value, aux_column=aux or '')
            status = getattr(response, 'status_code', None) or (response[1] if isinstance(response, tuple) else 200)
            assert status == 200, (seed, step, line, material, month, value, status)
            if (material, month) in boat_cells and line == L.PURCHASE_RECEIPT.value:
                # in een bootmaand staat nu de bewerking, niet de boot
                live = next(r for r in engine.results[line] if r.material_number == material)
                # (een bewerking in de planningstabel wordt, anders dan een boot,
                # naar boven afgerond op de bestelhoeveelheid)
                expected = ceiling_multiple(value, engine.data.get_purchase_moq(material)) if value > 0 else 0.0
                assert live.values[month] == pytest.approx(expected), (seed, step, material, month, value)
            assert inventory_balance_breaks(engine) == [], (seed, step, line, material, month, value)
            assert total_demand_breaks(engine) == [], (seed, step, line, material, month, value)

    assert sess['pending_edits'], 'de bewerkingen zijn niet in de instantie vastgelegd'

    # Herstart: dezelfde instantie, opnieuw gebouwd uit bestand, masterdata en bewerkingen.
    restarted = {k: copy.deepcopy(v) for k, v in sess.items() if k != 'engine'}
    restarted['engine'] = None
    with _quiet():
        rebuilt = build_clean_engine_for_session(restarted, {})
    install_clean_engine_baseline(restarted, rebuilt, SHIFT_HOURS_LOOKUP_FALLBACK,
                                  clear_machine_overrides=False)
    with edit_route_app.app.app_context(), _quiet():
        skipped = replay_pending_edits(restarted, rebuilt, apply_volume_change,
                                       apply_machine_overrides, recalculate_capacity_and_values)
    assert skipped == []
    assert _differences(engine, rebuilt) == []

    # Wat niet bewerkt is, is nog steeds de boot.
    edited = {(key.split('||')[1], key.split('||')[-1]) for key in sess['pending_edits']
              if key.startswith(L.PURCHASE_RECEIPT.value)} if all('||' in k for k in sess['pending_edits']) else None
    if edited is not None:
        live_receipts = {row.material_number: row for row in engine.results[L.PURCHASE_RECEIPT.value]}
        for material, month in boat_cells:
            if (material, month) not in edited:
                assert live_receipts[material].values[month] == pytest.approx(boats[material][month])


# ---------------------------------------------------------------------------
# De boten overleven elke import van masterdata
# ---------------------------------------------------------------------------

@pytest.fixture
def master_client(golden_fixture_path, tmp_path):
    from flask import Flask
    from ui.routes.master_data import create_master_data_blueprint

    master = _golden_master(golden_fixture_path)
    material = master['materials'][0]['material_number']
    master['boat_plan'] = {material: {'2026-03': 4321.5, '2031-01': 10.0}}
    store = tmp_path / 'master_store.json'
    master_store.save_master_store(store, master, source_filename='golden.xlsm')
    master_store.set_store_path(store)
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(create_master_data_blueprint({}, lambda: tmp_path / 'uploads'))
    return app.test_client(), dict(master['boat_plan'])


def _stored_boats():
    return (master_store.get_current_master_record()['master']).get('boat_plan')


def test_importing_the_customer_workbook_keeps_the_boats(master_client, golden_fixture_path):
    client, boats = master_client
    with open(golden_fixture_path, 'rb') as handle, _quiet():
        response = client.post('/api/master_data/import', data={
            'file': (handle, 'golden.xlsm'), 'confirm': 'true'}, content_type='multipart/form-data')
    assert response.status_code == 200 and response.get_json()['success']
    assert _stored_boats() == boats
    assert response.get_json()['counts']['boat_plan'] == 2


def test_the_master_workbook_round_trip_keeps_the_boats_and_changes_nothing(master_client, tmp_path):
    client, boats = master_client
    version = master_store.get_current_master_record()['version']
    exported = client.get('/api/master_workbook/export')
    assert exported.status_code == 200
    path = tmp_path / 'SOP_Masterdata.xlsx'
    path.write_bytes(exported.data)
    with open(path, 'rb') as handle:
        first = client.post('/api/master_workbook/import', data={'file': (handle, 'SOP_Masterdata.xlsx')},
                            content_type='multipart/form-data').get_json()
    assert first.get('needs_confirm'), first
    assert 'boat_plan' not in first['diff']['datasets_changed']
    with open(path, 'rb') as handle:
        client.post('/api/master_workbook/import', data={'file': (handle, 'SOP_Masterdata.xlsx'),
                                                         'confirm': 'true'}, content_type='multipart/form-data')
    assert _stored_boats() == boats


def test_a_boat_edited_in_the_master_workbook_comes_back(master_client, tmp_path):
    import openpyxl
    client, boats = master_client
    path = tmp_path / 'SOP_Masterdata.xlsx'
    path.write_bytes(client.get('/api/master_workbook/export').data)
    wb = openpyxl.load_workbook(path)
    sheet = wb['Botenplanning']
    assert [c.value for c in sheet[1]] == ['material', 'maand', 'hoeveelheid']
    sheet['C2'] = 5000
    wb.save(path)
    with open(path, 'rb') as handle:
        response = client.post('/api/master_workbook/import', data={
            'file': (handle, 'SOP_Masterdata.xlsx'), 'confirm': 'true'}, content_type='multipart/form-data')
    assert response.status_code == 200, response.get_json()
    material = next(iter(boats))
    assert _stored_boats()[material] == {'2026-03': 5000.0, '2031-01': 10.0}
