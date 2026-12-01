"""Omsteltijden per overgang: van product naar product, per machine.

De tabel is masterdata (``modules/changeover_matrix.py``). Het machine-inzetbord
rekent ermee: een wissel met een eigen tijd telt die tijd, elke andere wissel de
omsteltijd van de machine. De planning zelf rekent er niet mee.
"""

import json
from types import SimpleNamespace

import pytest
from flask import Flask

from modules import changeover_matrix
from modules.data_loader import DataLoader
from modules.master_data import hydrate_loader, serialize_master
from modules.master_workbook import (
    MasterWorkbookError,
    export_master_workbook,
    parse_master_workbook,
)
from modules.models import ChangeoverTime, LineType
from tests.master_fixtures import fake_master_loader
from tests.test_state_model_fte import _Engine
from ui import master_store
from ui.routes.machine_inzet import (
    build_machine_inzet,
    build_transition_view,
    create_machine_inzet_blueprint,
)
from ui.routes.master_data import create_master_data_blueprint, keep_changeover_transitions

pytestmark = pytest.mark.no_fixture

PERIOD = '2025-01'


# ---------------------------------------------------------------------------
# De gegevens
# ---------------------------------------------------------------------------
def test_normalise_keeps_times_sorts_and_drops_what_is_empty():
    raw = {' MB ': {'P2': {'P1': 3}},
           'MA': {'P2': {'P1': 0, 'P3': None}, 'P1': {' P2 ': 0.5}, 'P9': {}},
           'MC': {'P1': {'P2': None}}}
    assert changeover_matrix.normalise(raw) == {
        'MA': {'P1': {'P2': 0.5}, 'P2': {'P1': 0.0}},
        'MB': {'P2': {'P1': 3.0}}}
    assert changeover_matrix.normalise(None) == {}
    assert changeover_matrix.count(changeover_matrix.normalise(raw)) == 3


@pytest.mark.parametrize('raw, fragment', [
    ([], 'per machine'),
    ({'': {'P1': {'P2': 1}}}, 'machinecode ontbreekt'),
    ({'MA': []}, 'per product'),
    ({'MA': {'P1': 3}}, 'per product "naar"'),
    ({'MA': {'': {'P2': 1}}}, 'ontbreekt'),
    ({'MA': {'P1': {'': 1}}}, 'ontbreekt'),
    ({'MA': {'P1': {'P1': 1}}}, 'hetzelfde product'),
    ({'MA': {'P1': {'P2': '1'}}}, 'getal'),
    ({'MA': {'P1': {'P2': True}}}, 'getal'),
    ({'MA': {'P1': {'P2': float('nan')}}}, 'geen geldig getal'),
    ({'MA': {'P1': {'P2': float('inf')}}}, 'geen geldig getal'),
    ({'MA': {'P1': {'P2': -0.5}}}, 'negatief'),
    ({'MA': {'P1': {'P2': 745}}}, 'te groot'),
    ({'MA': {'P1': {'P2': 10 ** 400}}}, 'te groot'),
    ({'MA': {'P1': {'P2': 1}}, ' MA': {'P2': {'P1': 1}}}, 'meer dan eens'),
    ({'MA': {'P1': {'P2': 1}, 'P1 ': {'P3': 1}}}, 'meer dan eens'),
    ({'MA': {'P1': {'P2': None, ' P2': 1}}}, 'meer dan eens'),
])
def test_normalise_refuses_what_is_no_table(raw, fragment):
    with pytest.raises(ValueError) as exc:
        changeover_matrix.normalise(raw)
    assert fragment in str(exc.value)


def test_check_warns_for_unknown_machines_and_products():
    error, warnings = changeover_matrix.check(
        {'MA': {'P1': {'P2': 1}}, 'MX': {'P1': {'P9': 1}}}, ['MA'], ['P1', 'P2'])
    assert error is None
    assert any('MX' in w for w in warnings) and any('P9' in w for w in warnings)
    error, _ = changeover_matrix.check({'MA': {'P1': {'P1': 1}}}, ['MA'], ['P1'])
    assert 'hetzelfde product' in error


def test_hours_for_gives_the_own_time_or_nothing():
    matrix = {'MA': {'P1': {'P2': 0.0}}}
    assert changeover_matrix.hours_for(matrix, 'MA', 'P1', 'P2') == 0.0
    assert changeover_matrix.hours_for(matrix, 'MA', 'P2', 'P1') is None   # de richting telt
    assert changeover_matrix.hours_for(matrix, 'MB', 'P1', 'P2') is None
    assert changeover_matrix.hours_for(None, 'MA', 'P1', 'P2') is None


# ---------------------------------------------------------------------------
# Het bord rekent ermee
# ---------------------------------------------------------------------------
def _three_products():
    """MA draait PA (100 u), PB (50 u) en PC (20 u): twee wissels per maand.
    Standaardvolgorde = grootste run eerst: PA, PB, PC."""
    from modules.capacity_engine import CapacityEngine
    from modules.models import MachineGroup
    from tests.test_fte_engine import PERIODS, _data, _demand_rows, _machine, _mat, _routing

    machines = {'MA': _machine('MA', group='ZZ_G1')}
    materials = {'ZZ_G1': _mat('ZZ_G1', packaging_machine_group='1', fte_requirements=1.0),
                 'PA': _mat('PA', name='Product A'), 'PB': _mat('PB', name='Product B'),
                 'PC': _mat('PC', name='Product C')}
    groups = {'ZZ_G1': MachineGroup('ZZ_G1', ['MA'])}
    routings = {m: [_routing('MA')] for m in ('PA', 'PB', 'PC')}
    plan = {'PA': dict.fromkeys(PERIODS, 10000.0), 'PB': dict.fromkeys(PERIODS, 5000.0),
            'PC': dict.fromkeys(PERIODS, 2000.0)}
    data = _data(machines, materials, groups, routings)
    results = CapacityEngine(data, plan, {}).calculate()
    results[LineType.DEMAND_FORECAST.value] = _demand_rows(data, {})
    return _Engine(data, results)


def _board(transitions=None, sess=None, hours=2.0, rate=100.0):
    changeovers = {} if hours is None else {
        'MA': {'hours_per_changeover': hours, 'cost_per_hour': rate, 'description': '', 'origin': ''}}
    out = build_machine_inzet(_three_products(), sess or {}, changeovers, None, transitions)
    return out['machines']['MA'], out


def test_the_default_sequence_is_what_the_test_assumes():
    machine, _ = _board()
    assert machine['sequence'] == ['PA', 'PB', 'PC']
    assert machine['per_period'][PERIOD]['estimate'] == 2


def test_without_own_times_the_board_counts_as_before():
    plain = build_machine_inzet(_three_products(), {}, {
        'MA': {'hours_per_changeover': 2.0, 'cost_per_hour': 100.0}})
    machine, out = _board({})
    cel = machine['per_period'][PERIOD]
    assert cel['changeover_hours'] == 4.0 and cel['cost'] == 400.0 and cel['specific'] == 0
    assert [(p['from'], p['to'], p['hours'], p['specific']) for p in cel['transitions']] == [
        ('PA', 'PB', 2.0, False), ('PB', 'PC', 2.0, False)]
    assert out['totals'] == plain['totals']
    assert machine['total'] == plain['machines']['MA']['total']
    # Eigen tijden van een andere machine of van een overgang die niet voorkomt doen niets.
    other, out2 = _board({'MB': {'PA': {'PB': 9.0}}, 'MA': {'PC': {'PA': 9.0}}})
    assert out2['totals'] == plain['totals'] and other['specific_times'] == 1


def test_an_own_time_replaces_the_machine_time_for_that_transition_only():
    machine, out = _board({'MA': {'PA': {'PB': 0.5}}})
    cel = machine['per_period'][PERIOD]
    assert cel['changeover_hours'] == 2.5            # 0,5 (PA naar PB) + 2 (PB naar PC)
    assert cel['cost'] == 250.0 and cel['changeovers'] == 2 and cel['specific'] == 1
    assert [(p['hours'], p['specific']) for p in cel['transitions']] == [(0.5, True), (2.0, False)]
    periods = out['periods']
    assert machine['total']['changeover_hours'] == pytest.approx(2.5 * len(periods))
    assert out['totals']['horizon']['cost'] == pytest.approx(250.0 * len(periods))


def test_the_direction_counts():
    machine, _ = _board({'MA': {'PB': {'PA': 0.5}}})      # terug, niet heen
    assert machine['per_period'][PERIOD]['changeover_hours'] == 4.0


def test_zero_is_a_time_and_not_an_empty_cell():
    machine, _ = _board({'MA': {'PA': {'PB': 0.0}, 'PB': {'PC': 0.0}}})
    cel = machine['per_period'][PERIOD]
    assert cel['changeover_hours'] == 0.0 and cel['cost'] == 0.0 and cel['changeovers'] == 2


def test_the_sequence_changes_the_hours_once_a_transition_has_its_own_time():
    transitions = {'MA': {'PA': {'PB': 0.5}, 'PC': {'PA': 6.0}}}
    default, _ = _board(transitions)
    assert default['per_period'][PERIOD]['changeover_hours'] == 2.5   # PA-PB 0,5 + PB-PC 2
    moved, _ = _board(transitions, {'changeover_sequences': {'MA': ['PC', 'PA', 'PB']}})
    assert moved['sequence'] == ['PC', 'PA', 'PB']
    assert moved['per_period'][PERIOD]['changeover_hours'] == 6.5     # PC-PA 6 + PA-PB 0,5
    assert moved['per_period'][PERIOD]['changeovers'] == 2            # het aantal blijft


def test_a_manual_count_uses_the_average_time_of_the_months_transitions():
    transitions = {'MA': {'PA': {'PB': 0.5}}}                          # gemiddeld (0,5 + 2) / 2
    sess = {'changeover_overrides': {f'MA|{PERIOD}': 4}}
    machine, _ = _board(transitions, sess)
    cel = machine['per_period'][PERIOD]
    assert cel['is_override'] and cel['changeovers'] == 4
    assert cel['changeover_hours'] == 5.0 and cel['cost'] == 500.0
    zero, _ = _board(transitions, {'changeover_overrides': {f'MA|{PERIOD}': 0}})
    assert zero['per_period'][PERIOD]['changeover_hours'] == 0.0
    # Zonder eigen tijd in die maand: aantal x machinetijd, zoals altijd.
    plain, _ = _board({}, sess)
    assert plain['per_period'][PERIOD]['changeover_hours'] == 8.0


def test_without_a_machine_time_there_are_no_hours():
    machine, _ = _board({'MA': {'PA': {'PB': 0.5}}}, hours=None)
    cel = machine['per_period'][PERIOD]
    assert cel['changeover_hours'] is None and cel['cost'] is None
    assert cel['transitions'] == [] and machine['specific_times'] == 1


# ---------------------------------------------------------------------------
# Opslag
# ---------------------------------------------------------------------------
def _master(transitions=None):
    loader = fake_master_loader()
    if transitions is not None:
        loader.changeover_transitions = transitions
    return json.loads(json.dumps(serialize_master(loader), default=str))


def _a_machine(master):
    return next(str(m['machine_code']) for m in master['machines'] if m.get('machine_code'))


def test_master_round_trip_carries_the_table():
    table = {'MA': {'P1': {'P2': 0.5, 'P3': 0.0}}}
    master = _master(table)
    assert master['changeover_transitions'] == table
    probe = DataLoader(master_data=master)
    hydrate_loader(probe, master)
    assert probe.changeover_transitions == table


def test_a_master_from_before_the_table_loads_without_it():
    master = _master()
    master.pop('changeover_transitions')
    probe = DataLoader(master_data=master)
    hydrate_loader(probe, master)
    assert probe.changeover_transitions == {}


def test_master_workbook_carries_the_table(tmp_path):
    master = _master({'MA': {'100001': {'100002': 0.5}, '100002': {'100001': 0.0}}})
    path = tmp_path / 'SOP_Masterdata_NLX1.xlsx'
    export_master_workbook(master, path, site='NLX1', store_version=3)
    parsed, _meta = parse_master_workbook(path)
    assert parsed['changeover_transitions'] == master['changeover_transitions']


def test_master_workbook_reads_codes_and_hours_as_excel_types_them(tmp_path):
    import openpyxl
    path = tmp_path / 'SOP_Masterdata_NLX1.xlsx'
    export_master_workbook(_master({}), path, site='NLX1', store_version=3)
    wb = openpyxl.load_workbook(path)
    wb['Omsteltijden per overgang'].append(['MA', 100001, 100002.0, '1,5'])
    wb.save(path)
    parsed, _meta = parse_master_workbook(path)
    assert parsed['changeover_transitions'] == {'MA': {'100001': {'100002': 1.5}}}


def test_master_workbook_without_the_sheet_leaves_the_table_alone(tmp_path):
    import openpyxl
    master = _master({'MA': {'P1': {'P2': 0.5}}})
    path = tmp_path / 'SOP_Masterdata_NLX1.xlsx'
    export_master_workbook(master, path, site='NLX1', store_version=3)
    wb = openpyxl.load_workbook(path)
    del wb['Omsteltijden per overgang']
    wb.save(path)
    parsed, _meta = parse_master_workbook(path)
    assert 'changeover_transitions' not in parsed
    keep_changeover_transitions(master, parsed)
    assert parsed['changeover_transitions'] == {'MA': {'P1': {'P2': 0.5}}}


@pytest.mark.parametrize('row, fragment', [
    (['MA', 'P1', 'P2', None], 'omsteltijd ontbreekt'),
    (['MA', 'P1', None, 1], 'alle drie'),
    (['MA', 'P1', 'P2', 1], 'heeft al een tijd'),
    (['MA', 'P3', 'P3', 1], 'hetzelfde product'),
])
def test_master_workbook_refuses_a_row_that_says_nothing(tmp_path, row, fragment):
    import openpyxl
    path = tmp_path / 'SOP_Masterdata_NLX1.xlsx'
    export_master_workbook(_master({'MA': {'P1': {'P2': 0.5}}}), path, site='NLX1', store_version=3)
    wb = openpyxl.load_workbook(path)
    wb['Omsteltijden per overgang'].append(row)
    wb.save(path)
    with pytest.raises(MasterWorkbookError) as exc:
        parse_master_workbook(path)
    assert fragment in str(exc.value)


def test_an_import_that_brings_a_table_replaces_it():
    incoming = {'changeover_transitions': {}}
    keep_changeover_transitions({'changeover_transitions': {'MA': {'P1': {'P2': 1.0}}}}, incoming)
    assert incoming['changeover_transitions'] == {}


def test_the_store_counts_the_transitions(tmp_path):
    previous = master_store.get_store_path()
    path = tmp_path / 'master_store.json'
    try:
        record = master_store.save_master_store(
            path, _master({'MA': {'P1': {'P2': 0.5, 'P3': 1.0}}}), source_filename='seed.xlsm')
        assert master_store.master_counts(record['master'])['changeover_transitions'] == 2
    finally:
        if previous:
            master_store.set_store_path(previous)


# ---------------------------------------------------------------------------
# Het venster
# ---------------------------------------------------------------------------
def test_view_without_instance_shows_machines_and_what_is_filled_in():
    master = _master()
    code = _a_machine(master)
    master['changeover_transitions'] = {code: {'P1': {'P2': 0.5}}}
    master['changeover_times'] = {code: {'machine_code': code, 'hours_per_changeover': 2}}
    view = build_transition_view(master)
    assert view['planned'] is False and view['count'] == 1
    assert view['machines'][code]['hours_per_changeover'] == 2.0
    assert [p['material'] for p in view['machines'][code]['products']] == ['P1', 'P2']
    assert view['machines'][code]['times'] == {'P1': {'P2': 0.5}}


def test_view_with_instance_lists_the_products_that_can_run_on_the_machine():
    engine = _three_products()
    master = {'machines': [{'machine_code': 'MA', 'name': 'Molen A'}],
              'materials': [{'material_number': 'PA', 'name': 'Product A'}],
              'changeover_transitions': {'MA': {'PA': {'OUD': 1.0}}}}
    view = build_transition_view(master, engine)
    products = {p['material']: p for p in view['machines']['MA']['products']}
    assert list(products) == ['OUD', 'PA', 'PB', 'PC']
    assert products['PA']['runs'] and not products['OUD']['runs']
    assert products['PB']['name'] == 'Product B'           # naam uit de instantie
    assert view['machines']['MA']['hours_per_changeover'] is None and view['planned']


@pytest.fixture
def matrix_app(tmp_path):
    previous = master_store.get_store_path()
    path = tmp_path / 'master_store.json'
    master_store.set_store_path(path)
    master_store.save_master_store(path, _master(), source_filename='seed.xlsm')
    master_store.set_store_path(path)
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(create_machine_inzet_blueprint(lambda: (None, None), lambda: None))
    app.register_blueprint(create_master_data_blueprint({}, lambda: tmp_path / 'uploads'))
    client = app.test_client()
    first = client.get('/api/machine_inzet/transitions').get_json()
    yield SimpleNamespace(client=client, path=path, version=first['version'],
                          machine=sorted(first['machines'])[0])
    master_store.set_store_path(previous) if previous else master_store.set_store_path(path)


def _post(env, **body):
    body.setdefault('base_version', env.version)
    body.setdefault('machine', env.machine)
    return env.client.post('/api/machine_inzet/transitions', json=body)


def test_route_saves_the_table_of_one_machine(matrix_app):
    saved = _post(matrix_app, times={'P1': {'P2': 0.5, 'P3': 0}, 'P2': {'P1': None}}).get_json()
    assert saved['success'] and not saved['unchanged']
    assert saved['version'] == matrix_app.version + 1 and saved['count'] == 2
    assert saved['machines'][matrix_app.machine]['times'] == {'P1': {'P2': 0.5, 'P3': 0.0}}
    assert any('P1' in w for w in saved['warnings'])        # onbekende producten: gemeld, niet geweigerd
    stored = master_store.get_current_master_record()
    assert stored['master']['changeover_transitions'] == {
        matrix_app.machine: {'P1': {'P2': 0.5, 'P3': 0.0}}}


def test_route_replaces_one_machine_and_leaves_the_others(matrix_app):
    # Een tweede machine met een tabel, via de algemene route (de testmaster heeft één machine).
    v1 = matrix_app.client.patch('/api/master_data/changeover_transitions', json={
        'value': {'ZZ9': {'P3': {'P4': 2}}}, 'base_version': matrix_app.version}).get_json()['version']
    v2 = _post(matrix_app, base_version=v1, times={'P1': {'P2': 0.5}}).get_json()['version']
    cleared = _post(matrix_app, base_version=v2, times={}).get_json()
    assert cleared['count'] == 1
    assert cleared['machines'][matrix_app.machine]['times'] == {}
    assert cleared['machines']['ZZ9']['times'] == {'P3': {'P4': 2.0}}
    # Een machine die uit de masterdata verdwenen is, kan nog wel leeggemaakt worden.
    gone = _post(matrix_app, machine='ZZ9', base_version=cleared['version'], times={}).get_json()
    assert gone['count'] == 0 and 'ZZ9' not in gone['machines']


def test_route_saving_nothing_new_keeps_the_version(matrix_app):
    v1 = _post(matrix_app, times={'P1': {'P2': 0.5}}).get_json()['version']
    same = _post(matrix_app, base_version=v1, times={'P1': {'P2': 0.5}}).get_json()
    assert same['unchanged'] and same['version'] == v1


def test_route_refuses_a_stale_version_and_bad_input(matrix_app):
    assert _post(matrix_app, base_version=matrix_app.version - 1,
                 times={'P1': {'P2': 1}}).status_code == 409
    assert _post(matrix_app, base_version=None, times={}).status_code == 400
    for body in ({'times': {'P1': {'P2': -1}}}, {'times': {'P1': {'P1': 1}}},
                 {'times': {'P1': {'P2': 'x'}}}, {'times': []}, {'times': {'P1': 3}},
                 {'machine': '', 'times': {}}, {'machine': 5, 'times': {}},
                 {'machine': 'BESTAAT_NIET', 'times': {'P1': {'P2': 1}}}):
        response = _post(matrix_app, **body)
        assert response.status_code == 400, body
        assert response.get_json()['error']
    huge = matrix_app.client.post('/api/machine_inzet/transitions', data=(
        '{"base_version": %d, "machine": "%s", "times": {"P1": {"P2": 1%s}}}'
        % (matrix_app.version, matrix_app.machine, '0' * 400)), content_type='application/json')
    assert huge.status_code == 400
    not_an_object = matrix_app.client.post('/api/machine_inzet/transitions', json=[1])
    assert not_an_object.status_code == 400
    assert master_store.get_current_master_record()['version'] == matrix_app.version


def test_route_saves_a_workplace_of_the_open_instance_that_the_machine_table_lacks(tmp_path):
    """Het venster biedt elke werkplek van de open instantie aan, ook een die
    in het plan draait maar niet in de machinetabel van de masterdata staat.
    Opslaan werd dan geweigerd nadat alles was ingevuld; nu bewaart de route
    wat het venster aanbiedt en meldt ze dat de code niet in de masterdata staat."""
    previous = master_store.get_store_path()
    path = tmp_path / 'master_store.json'
    master_store.set_store_path(path)
    try:
        master = _master()
        assert 'MA' not in {str(m.get('machine_code')) for m in master['machines']}
        master_store.save_master_store(path, master, source_filename='seed.xlsm')
        engine = _three_products()                      # MA draait PA, PB en PC
        app = Flask(__name__)
        app.config['TESTING'] = True
        app.register_blueprint(create_machine_inzet_blueprint(
            lambda: ({'id': 's1'}, engine), lambda: None))
        client = app.test_client()
        view = client.get('/api/machine_inzet/transitions').get_json()
        assert [p['material'] for p in view['machines']['MA']['products']] == ['PA', 'PB', 'PC']

        saved = client.post('/api/machine_inzet/transitions', json={
            'base_version': view['version'], 'machine': 'MA', 'times': {'PA': {'PB': 0.5}}})

        assert saved.status_code == 200, saved.get_json()
        body = saved.get_json()
        assert body['machines']['MA']['times'] == {'PA': {'PB': 0.5}}
        assert any('MA' in w for w in body['warnings'])    # gemeld, niet geweigerd
        assert master_store.get_current_master_record()['master']['changeover_transitions'] == {
            'MA': {'PA': {'PB': 0.5}}}
        # Een code die nergens voorkomt, blijft een tikfout.
        typo = client.post('/api/machine_inzet/transitions', json={
            'base_version': body['version'], 'machine': 'BESTAAT_NIET', 'times': {'PA': {'PB': 1}}})
        assert typo.status_code == 400 and 'BESTAAT_NIET' in typo.get_json()['error']
    finally:
        master_store.set_store_path(previous) if previous else master_store.set_store_path(path)


def test_the_generic_dataset_route_validates_the_table_too(matrix_app):
    bad = matrix_app.client.patch('/api/master_data/changeover_transitions', json={
        'value': {matrix_app.machine: {'P1': {'P1': 1}}}, 'base_version': matrix_app.version})
    assert bad.status_code == 400
    good = matrix_app.client.patch('/api/master_data/changeover_transitions', json={
        'value': {'ONBEKEND': {'P1': {'P2': 1}}}, 'base_version': matrix_app.version}).get_json()
    assert good['success'] and any('ONBEKEND' in w for w in good['warnings'])


def test_the_board_route_reads_the_table_from_the_store(tmp_path):
    previous = master_store.get_store_path()
    path = tmp_path / 'master_store.json'
    master_store.set_store_path(path)
    try:
        master = _master({'MA': {'PA': {'PB': 0.5}}})
        master['changeover_times'] = {'MA': {'machine_code': 'MA', 'hours_per_changeover': 2,
                                              'cost_per_hour': 100}}
        master_store.save_master_store(path, master, source_filename='seed.xlsm')
        engine = _three_products()
        app = Flask(__name__)
        app.config['TESTING'] = True
        app.register_blueprint(create_machine_inzet_blueprint(
            lambda: ({'id': 's1'}, engine), lambda: None))
        board = app.test_client().get('/api/machine_inzet').get_json()
        cel = board['machines']['MA']['per_period'][PERIOD]
        assert cel['changeover_hours'] == 2.5 and cel['specific'] == 1
        # Een store die met de hand onleesbaar is gemaakt: het bord laadt, zonder eigen tijden.
        record = json.loads(path.read_text(encoding='utf-8'))
        record['master']['changeover_transitions'] = {'MA': {'PA': {'PB': 'kapot'}}}
        path.write_text(json.dumps(record), encoding='utf-8')
        master_store.set_store_path(path)
        board = app.test_client().get('/api/machine_inzet').get_json()
        assert board['machines']['MA']['per_period'][PERIOD]['changeover_hours'] == 4.0
    finally:
        master_store.set_store_path(previous) if previous else master_store.set_store_path(path)


def test_changeover_time_model_is_untouched():
    """De tijd per machine blijft wat ze was; de tabel staat ernaast."""
    assert ChangeoverTime(machine_code='MA', hours_per_changeover=2.0).hours_per_changeover == 2.0
