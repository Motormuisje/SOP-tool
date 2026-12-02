"""Machine-inzet fase 1 + 1b: omstellingen, volgorde en kosten per machine.

De route leest de planningresultaten (Line 07-materiaalregels dragen hun
machine in aux_column) en schat omstellingen als producten − 1 met
ondergrens 0. De sessie-overrides zijn weergave-wat-als: persistentie via
sessiestore/scenario's/duplicaat, Reset zet ze uit — bewust NIET door
config_overrides/snapshot/replay (geen motor consumeert ze in fase 1).
"""

import json
from types import SimpleNamespace

import pytest
from flask import Flask

from modules.master_data import FTE_DATASETS, serialize_master
from modules.models import ChangeoverTime, LineType
from tests.test_state_model_fte import _Engine, _combo_setup
from ui.engine_rebuild import install_clean_engine_baseline
from ui.routes.machine_inzet import _machine_usage, create_machine_inzet_blueprint
from ui.session_store import load_sessions_from_disk, save_sessions_to_disk

pytestmark = pytest.mark.no_fixture

PERIOD = '2025-01'


def _env():
    data, results = _combo_setup()
    engine = _Engine(data, results)
    engine.recalculate_fte([])
    sess = {'id': 's1', 'engine': engine, 'changeover_overrides': {}}
    saved = []
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(create_machine_inzet_blueprint(
        lambda: (sess, engine), lambda: saved.append(True)))
    return app.test_client(), sess, engine, saved


class TestBerekening:
    def test_producten_uren_en_venster_per_machine(self):
        data, results = _combo_setup()
        engine = _Engine(data, results)
        usage = _machine_usage(engine)

        assert set(usage['machines']) >= {'MA', 'MB'}
        ma = usage['machines']['MA']['per_period'][PERIOD]
        assert ma['products'] == ['PA']          # één product op MA
        assert ma['hours'] == pytest.approx(100.0)
        assert ma['window'] > 0                  # venster van de groep

    def test_schatting_uit_de_route_is_producten_min_een_met_ondergrens_nul(self):
        """Eén product = nul omstellingen, géén product = nul; twee = één. De
        schatting komt uit build_machine_inzet zelf, niet uit de test."""
        from ui.routes.machine_inzet import build_machine_inzet
        data, results = _combo_setup()
        engine = _Engine(data, results)
        out = build_machine_inzet(engine, {}, {})
        ma = out['machines']['MA']['per_period'][PERIOD]
        assert len(ma['products']) == 1 and ma['estimate'] == 0 and ma['changeovers'] == 0
        assert ma['changeover_hours'] is None and ma['cost'] is None   # geen omsteltijd
        data2, results2 = _twee_producten_op_ma()
        out2 = build_machine_inzet(_Engine(data2, results2), {}, {})
        assert out2['machines']['MA']['per_period'][PERIOD]['estimate'] == 1
        mb = out2['machines']['MB']['per_period'][PERIOD]
        assert mb['products'] == [] and mb['estimate'] == 0 and mb['changeovers'] == 0
        assert out2['totals']['by_period'][PERIOD]['changeovers'] == 1   # alleen MA telt

    def test_ruisuren_tellen_niet_als_product(self):
        """Afrondingsruis uit de cascade mag geen omstelling suggereren."""
        data, results = _combo_setup()
        for row in results[LineType.CAPACITY_UTILIZATION.value]:
            if str(row.material_number) == 'PA':
                row.values[PERIOD] = 0.001   # onder de drempel
        engine = _Engine(data, results)
        usage = _machine_usage(engine)
        assert usage['machines']['MA']['per_period'][PERIOD]['products'] == []


class TestRoutes:
    def test_get_geeft_gebruik_omsteltijden_en_overrides(self):
        client, sess, engine, _ = _env()
        engine.data.changeover_times = {
            'MA': ChangeoverTime(machine_code='MA', hours_per_changeover=1.5)}
        sess['changeover_overrides'] = {f'MA|{PERIOD}': 4}

        body = client.get('/api/machine_inzet').get_json()
        assert body['success'] is True
        assert body['machines']['MA']['per_period'][PERIOD]['hours'] == pytest.approx(100.0)
        assert body['changeover_times']['MA']['hours_per_changeover'] == 1.5
        assert body['overrides'] == {f'MA|{PERIOD}': 4}

    def test_post_valideert_en_persisteert(self):
        client, sess, _, saved = _env()
        ok = client.post('/api/machine_inzet/overrides',
                         json={'overrides': {f'MA|{PERIOD}': 3}})
        assert ok.get_json()['overrides'] == {f'MA|{PERIOD}': 3}
        assert sess['changeover_overrides'] == {f'MA|{PERIOD}': 3}
        assert saved, 'sessies zijn niet weggeschreven'

        leeg = client.post('/api/machine_inzet/overrides', json={'overrides': {}})
        assert leeg.get_json()['overrides'] == {}
        assert sess['changeover_overrides'] == {}

        for payload, fragment in [
            ({'overrides': [1]}, 'object'),
            ({'overrides': {'MA': 2}}, 'MACHINE|PERIODE'),
            ({'overrides': {f'MA|{PERIOD}': 'veel'}}, 'getal'),
            ({'overrides': {f'MA|{PERIOD}': 'nan'}}, 'getal'),
            ({'overrides': {f'MA|{PERIOD}': 'inf'}}, 'getal'),
            ({'overrides': {f'MA|{PERIOD}': True}}, 'getal'),
            ({'overrides': {f'MA|{PERIOD}': -1}}, 'geheel getal'),
            ({'overrides': {f'MA|{PERIOD}': 2.5}}, 'geheel getal'),
            # 1e307 × omsteltijd × tarief zou inf in de JSON zetten en het
            # tabblad onlaadbaar maken.
            ({'overrides': {f'MA|{PERIOD}': 1e307}}, 'onrealistisch groot'),
            ({'overrides': {f'MA|{PERIOD}': 10_001}}, 'onrealistisch groot'),
        ]:
            resp = client.post('/api/machine_inzet/overrides', json=payload)
            assert resp.status_code == 400, payload
            assert fragment in resp.get_json()['error'], resp.get_json()

    def test_sitepoort_geldt_ook_hier(self):
        client, _, engine, _ = _env()
        engine.data.master_overlay_skipped = {'store_site': 'NLX1',
                                              'workbook_site': 'NLK1'}
        for call in (lambda: client.get('/api/machine_inzet'),
                     lambda: client.post('/api/machine_inzet/overrides',
                                         json={'overrides': {}}),
                     lambda: client.post('/api/machine_inzet/sequences',
                                         json={'sequences': {}})):
            resp = call()
            assert resp.status_code == 409
            assert 'NLK1' in resp.get_json()['error']


class TestDatasetEnPersistentie:
    def test_changeover_times_reist_door_de_serialisatie(self):
        from tests.master_fixtures import fake_master_loader
        loader = fake_master_loader()
        loader.changeover_times = {
            'PBA01': ChangeoverTime(machine_code='PBA01',
                                    hours_per_changeover=0.75,
                                    description='klantopgave')}
        master = json.loads(json.dumps(serialize_master(loader), default=str))
        assert master['changeover_times']['PBA01']['hours_per_changeover'] == 0.75
        assert 'changeover_times' in FTE_DATASETS

    def test_check_weigert_negatief_en_waarschuwt_onbekende_machine(self):
        from ui.routes.master_data import _check_changeover
        error, _ = _check_changeover('PBA01', {'hours_per_changeover': -1}, {'PBA01'})
        assert error and 'omsteltijd' in error.lower()
        error, warnings = _check_changeover('SPOOK', {'hours_per_changeover': 1.0},
                                            {'PBA01'})
        assert error is None
        assert warnings and 'onbekend' in warnings[0]
        # nan/inf passeren float() maar zijn geen omsteltijd of tarief.
        for slecht in ('nan', 'inf', '-inf', float('nan')):
            error, _ = _check_changeover('PBA01', {'hours_per_changeover': slecht}, {'PBA01'})
            assert error, slecht
            error, _ = _check_changeover('PBA01', {'hours_per_changeover': 1, 'cost_per_hour': slecht}, {'PBA01'})
            assert error, slecht
        # Nul is geldig: sommige wissels kosten geen tijd.
        error, _ = _check_changeover('PBA01', {'hours_per_changeover': 0}, {'PBA01'})
        assert error is None

    def test_overrides_overleven_een_herstart(self, tmp_path):
        data, results = _combo_setup()
        engine = _Engine(data, results)
        sess = {'id': 's1', 'engine': engine,
                'changeover_overrides': {f'MA|{PERIOD}': 5}}
        store = tmp_path / 'sessions_store.json'
        save_sessions_to_disk({'s1': sess}, 's1', store, lambda s, e: {})
        loaded, _ = load_sessions_from_disk(store)
        assert loaded['s1']['changeover_overrides'] == {f'MA|{PERIOD}': 5}

    def test_oude_store_zonder_veld_laadt_als_leeg(self, tmp_path):
        store = tmp_path / 'sessions_store.json'
        store.write_text(json.dumps({
            'active_session_id': 's1',
            'sessions': {'s1': {'id': 's1', 'file_path': '', 'parameters': {}}},
        }), encoding='utf-8')
        loaded, _ = load_sessions_from_disk(store)
        assert loaded['s1']['changeover_overrides'] == {}

    def test_reset_zet_de_overrides_uit(self):
        data, results = _combo_setup()
        engine = _Engine(data, results)
        sess = {'id': 's1', 'engine': engine, 'pending_edits': {},
                'machine_overrides': {},
                'changeover_overrides': {f'MA|{PERIOD}': 5}}
        install_clean_engine_baseline(sess, engine, lambda m, d: 0.0,
                                      clear_machine_overrides=True)
        assert sess['changeover_overrides'] == {}

    def test_configwijziging_laat_ze_staan(self):
        data, results = _combo_setup()
        engine = _Engine(data, results)
        sess = {'id': 's1', 'engine': engine, 'pending_edits': {},
                'machine_overrides': {},
                'changeover_overrides': {f'MA|{PERIOD}': 5}}
        install_clean_engine_baseline(sess, engine, lambda m, d: 0.0,
                                      clear_machine_overrides=False)
        assert sess['changeover_overrides'] == {f'MA|{PERIOD}': 5}


# ── Fase 1b: volgorde, tarief en kosten ──────────────────────────────────────

def _twee_producten_op_ma(machine_costs=None, plan_pb=5000.0):
    """MA draait PA (100 u) én PB (50 u standaard) — dus één omstelling per
    periode; MB staat stil. Optioneel machinekosten voor de tarief-terugval."""
    from modules.capacity_engine import CapacityEngine
    from modules.models import MachineGroup
    from tests.test_fte_engine import PERIODS, _data, _demand_rows, _machine, _mat, _routing

    machines = {'MA': _machine('MA', group='ZZ_G1'), 'MB': _machine('MB', group='ZZ_G2')}
    materials = {
        'ZZ_G1': _mat('ZZ_G1', packaging_machine_group='1', fte_requirements=1.0),
        'ZZ_G2': _mat('ZZ_G2', packaging_machine_group='1', fte_requirements=1.0),
        'PA': _mat('PA', name='Product A'), 'PB': _mat('PB', name='Product B'),
    }
    groups = {'ZZ_G1': MachineGroup('ZZ_G1', ['MA']), 'ZZ_G2': MachineGroup('ZZ_G2', ['MB'])}
    routings = {'PA': [_routing('MA')], 'PB': [_routing('MA')]}
    plan = {'PA': dict.fromkeys(PERIODS, 10000.0), 'PB': dict.fromkeys(PERIODS, plan_pb)}
    extra = {'machine_costs': machine_costs or {}}
    data = _data(machines, materials, groups, routings, **extra)
    results = CapacityEngine(data, plan, {}).calculate()
    results[LineType.DEMAND_FORECAST.value] = _demand_rows(data, {})
    return data, results


def _env2(machine_costs=None, changeovers=None, sess_extra=None):
    from ui.routes.machine_inzet import build_machine_inzet
    data, results = _twee_producten_op_ma(machine_costs)
    engine = _Engine(data, results)
    engine.recalculate_fte([])
    sess = {'id': 's1', 'engine': engine, 'changeover_overrides': {},
            'changeover_sequences': {}}
    sess.update(sess_extra or {})
    return engine, sess, (lambda: build_machine_inzet(engine, sess, changeovers or {}))


class TestTonnen:
    """De tonnen op het bord zijn het productieplan (Line 06) van de producten
    die in die maand op de machine draaien, niet meer en niet minder."""

    @staticmethod
    def _plan(material, values):
        from modules.models import PlanningRow
        return PlanningRow(material_number=material, material_name=material, product_type='',
                           product_family='', spc_product='', product_cluster='', product_name='',
                           line_type=LineType.PRODUCTION_PLAN.value, values=dict(values))

    def test_zonder_productieplan_zijn_de_tonnen_nul(self):
        _, _, build = _env2()
        ma = build()['machines']['MA']
        assert ma['product_tonnes'] == {'PA': {p: 0.0 for p in ma['product_hours']['PA']},
                                        'PB': {p: 0.0 for p in ma['product_hours']['PB']}}
        assert ma['per_period'][PERIOD]['tonnes'] == 0.0 and ma['total']['tonnes'] == 0.0

    def test_tonnen_per_product_per_maand_en_in_totaal(self):
        engine, _, build = _env2()
        periods = list(engine.data.periods)
        engine.results[LineType.PRODUCTION_PLAN.value] = [
            self._plan('PA', dict.fromkeys(periods, 10000.0)),
            self._plan('PB', dict.fromkeys(periods, 5000.5)),
            # Draait niet op MA: telt nergens mee.
            self._plan('PC', dict.fromkeys(periods, 777.0)),
        ]
        out = build()
        ma, mb = out['machines']['MA'], out['machines']['MB']
        assert ma['product_tonnes']['PA'][PERIOD] == pytest.approx(10000.0)
        assert ma['product_tonnes']['PB'][PERIOD] == pytest.approx(5000.5)
        assert 'PC' not in ma['product_tonnes']
        assert ma['per_period'][PERIOD]['tonnes'] == pytest.approx(15000.5)
        assert ma['total']['tonnes'] == pytest.approx(15000.5 * len(periods))
        # Dezelfde maanden als de draaiuren: het bord toont ze bij hetzelfde blok.
        assert {m: set(v) for m, v in ma['product_tonnes'].items()}             == {m: set(v) for m, v in ma['product_hours'].items()}
        assert mb['product_tonnes'] == {} and mb['total']['tonnes'] == 0.0

    def test_onleesbare_of_negatieve_planwaarde_telt_als_nul(self):
        engine, _, build = _env2()
        periods = list(engine.data.periods)
        engine.results[LineType.PRODUCTION_PLAN.value] = [
            self._plan('PA', {**dict.fromkeys(periods, 100.0), PERIOD: float('nan')}),
            self._plan('PB', {**dict.fromkeys(periods, 50.0), PERIOD: -3.0}),
        ]
        ma = build()['machines']['MA']
        assert ma['product_tonnes']['PA'][PERIOD] == 0.0
        assert ma['product_tonnes']['PB'][PERIOD] == 0.0
        assert ma['per_period'][PERIOD]['tonnes'] == 0.0


class TestVolgordePerMaand:
    """Een maand kan een eigen volgorde hebben; de andere maanden volgen de
    basisvolgorde van de machine. De afwijkingen staan in een eigen sessieveld
    (``changeover_month_sequences``), zodat bewaarde sessies en scenario's van
    vóór dit veld zonder omzetting blijven kloppen."""

    @staticmethod
    def _client(sess, engine, saved=None):
        app = Flask(__name__)
        app.config['TESTING'] = True
        app.register_blueprint(create_machine_inzet_blueprint(
            lambda: (sess, engine), lambda: (saved.append(True) if saved is not None else None)))
        return app.test_client()

    def test_een_maandvolgorde_geldt_alleen_voor_die_maand(self):
        engine, sess, build = _env2(sess_extra={'changeover_month_sequences': {'MA': {PERIOD: ['PB', 'PA']}}})
        out = build()
        ma = out['machines']['MA']
        periods = out['periods']
        assert len(periods) > 1
        assert ma['per_period'][PERIOD]['sequence'] == ['PB', 'PA']
        assert ma['per_period'][PERIOD]['sequence_source'] == 'maand'
        for other in periods:
            if other != PERIOD:
                assert ma['per_period'][other]['sequence'] == ['PA', 'PB']
                assert ma['per_period'][other]['sequence_source'] == 'standaard'
        # De basisvolgorde van de machine is niet aangeraakt, maar de machine
        # heet wat-als zodra de planner iets koos.
        assert ma['sequence'] == ['PA', 'PB'] and ma['base_source'] == 'standaard'
        assert ma['sequence_source'] == 'wat-als' and ma['own_months'] == [PERIOD]
        assert out['month_sequences'] == {'MA': {PERIOD: ['PB', 'PA']}} and out['sequences'] == {}
        # Kleur en nummer hangen aan de standaardvolgorde en schuiven niet mee.
        assert ma['identity_order'] == ['PA', 'PB']

    def test_basis_en_maand_samen(self):
        from ui.routes.machine_inzet import _month_sequence
        # Eigen lijst eerst; een product dat nieuw is in de maand hangt er in basisvolgorde achter.
        assert _month_sequence(['PC', 'PA'], ['PB', 'PA', 'PC'], {'PA', 'PB', 'PC'}) == (['PC', 'PA', 'PB'], True)
        # Zonder bruikbare eigen lijst: de basis, beperkt tot wat in de maand draait.
        assert _month_sequence(None, ['PB', 'PA', 'PC'], {'PA', 'PC'}) == (['PA', 'PC'], False)
        assert _month_sequence(['SPOOK'], ['PB', 'PA'], {'PA', 'PB'}) == (['PB', 'PA'], False)
        engine, sess, build = _env2(sess_extra={
            'changeover_sequences': {'MA': ['PB', 'PA']},
            'changeover_month_sequences': {'MA': {PERIOD: ['PA', 'PB']}}})
        ma = build()['machines']['MA']
        assert ma['per_period'][PERIOD]['sequence'] == ['PA', 'PB']
        others = [p for p in ma['per_period'] if p != PERIOD]
        assert all(ma['per_period'][p]['sequence'] == ['PB', 'PA'] for p in others)
        assert all(ma['per_period'][p]['sequence_source'] == 'basis' for p in others)

    def test_snoeien_per_maand(self):
        from ui.routes.machine_inzet import _prune_month_sequences
        engine, _, _ = _env2()
        usage = _machine_usage(engine)
        clean, warnings = _prune_month_sequences({
            'MA': {PERIOD: ['PX', 'PB', 'PA'], '2099-01': ['PA'], 'geen-maand': ['PA']},
            'WEG': {PERIOD: ['PA']},
            'MB': {PERIOD: ['PA']},          # MB staat stil: PA draait er niet
        }, usage)
        assert clean == {'MA': {PERIOD: ['PB', 'PA']}}
        assert any('PX' in w for w in warnings) and any('2099-01' in w for w in warnings)
        assert any('WEG' in w for w in warnings) and any('"MB"' in w for w in warnings)
        # Onleesbare vormen uit een bewaard bestand geven geen fout, alleen niets.
        for rommel in (None, [], 'tekst', {'MA': ['PB', 'PA']}, {'MA': {PERIOD: 'PA'}}, {'MA': {PERIOD: ['PA', 'PA']}}):
            assert _prune_month_sequences(rommel, usage) == ({}, [])

    def test_route_wijzigt_een_ding_per_aanroep(self):
        engine, sess, _ = _env2()
        saved = []
        client = self._client(sess, engine, saved)
        periods = list(engine.data.periods)
        post = lambda body: client.post('/api/machine_inzet/sequences', json=body)

        r = post({'machine': 'MA', 'set': {PERIOD: ['PB', 'PA']}})
        assert r.status_code == 200, r.get_json()
        assert r.get_json()['month_sequences'] == {'MA': {PERIOD: ['PB', 'PA']}}
        assert sess['changeover_month_sequences'] == {'MA': {PERIOD: ['PB', 'PA']}} and saved
        assert sess['changeover_sequences'] == {}

        # Een tweede maand komt erbij; de eerste blijft staan.
        post({'machine': 'MA', 'set': {periods[1]: ['PB', 'PA']}})
        assert set(sess['changeover_month_sequences']['MA']) == {PERIOD, periods[1]}
        # null: die maand volgt weer de basis.
        post({'machine': 'MA', 'set': {PERIOD: None}})
        assert set(sess['changeover_month_sequences']['MA']) == {periods[1]}
        # De basis zetten laat de maandvolgordes staan.
        post({'machine': 'MA', 'set': {'*': ['PB', 'PA']}})
        assert sess['changeover_sequences'] == {'MA': ['PB', 'PA']}
        assert set(sess['changeover_month_sequences']['MA']) == {periods[1]}
        # replace: één vaste volgorde, alle maandvolgordes weg.
        post({'machine': 'MA', 'replace': True, 'set': {'*': ['PA', 'PB']}})
        assert sess['changeover_sequences'] == {'MA': ['PA', 'PB']}
        assert sess['changeover_month_sequences'] == {}
        # replace met niets: terug naar de standaard.
        post({'machine': 'MA', 'set': {PERIOD: ['PB', 'PA']}})
        r = post({'machine': 'MA', 'replace': True, 'set': {}})
        assert r.get_json()['sequences'] == {} and r.get_json()['month_sequences'] == {}
        assert sess['changeover_sequences'] == {} and sess['changeover_month_sequences'] == {}

    def test_route_weigert_wat_geen_volgorde_is_en_snoeit_wat_verouderd_is(self):
        engine, sess, _ = _env2()
        client = self._client(sess, engine)
        for body, fragment in [
            ({'machine': '', 'set': {PERIOD: ['PA']}}, 'machinecode'),
            ({'machine': 'MA'}, '"set"'),
            ({'machine': 'MA', 'set': {'augustus': ['PA']}}, 'geen maand'),
            ({'machine': 'MA', 'set': {PERIOD: 'PA,PB'}}, 'lijst'),
            ({'machine': 'MA', 'set': {PERIOD: ['PA', 'PA']}}, 'dubbel'),
            ({'machine': 'MA', 'set': {'*': [1, 2]}}, 'lijst'),
        ]:
            resp = client.post('/api/machine_inzet/sequences', json=body)
            assert resp.status_code == 400, body
            assert fragment in resp.get_json()['error'], resp.get_json()
        assert not sess.get('changeover_month_sequences') and not sess.get('changeover_sequences')

        resp = client.post('/api/machine_inzet/sequences', json={
            'machine': 'MA', 'set': {PERIOD: ['PX', 'PB', 'PA'], '2099-01': ['PA']}})
        body = resp.get_json()
        assert resp.status_code == 200, body
        assert body['month_sequences'] == {'MA': {PERIOD: ['PB', 'PA']}}
        assert any('PX' in w for w in body['warnings']) and any('2099-01' in w for w in body['warnings'])

    def test_een_wijziging_aan_een_machine_laat_de_andere_staan(self):
        """De pagina stuurt alleen haar ene wijziging; wat er voor andere
        machines bewaard is (ook wat nu niet toepasbaar is op het scherm) mag
        daar niet door verdwijnen of veranderen."""
        engine, sess, _ = _env2(sess_extra={'changeover_sequences': {'MA': ['PB', 'PA']}})
        client = self._client(sess, engine)
        client.post('/api/machine_inzet/sequences', json={'machine': 'MB', 'replace': True, 'set': {}})
        assert sess['changeover_sequences'] == {'MA': ['PB', 'PA']}
        # De oudere volledige-set-vorm vervangt alleen de basisvolgordes.
        sess['changeover_month_sequences'] = {'MA': {PERIOD: ['PA', 'PB']}}
        client.post('/api/machine_inzet/sequences', json={'sequences': {}})
        assert sess['changeover_sequences'] == {}
        assert sess['changeover_month_sequences'] == {'MA': {PERIOD: ['PA', 'PB']}}

    def test_een_wijziging_snoeit_alleen_wat_ze_zelf_zet(self):
        """Wat er voor een andere machine of een andere maand bewaard is, blijft
        letterlijk staan, ook als het nu niet toepasbaar is (een product dat
        even niet draait). Anders wist een versleping op de ene machine een
        keuze op de andere, en komt het product na 'ongedaan maken' van de
        planwijziging achteraan terug in plaats van op zijn plaats."""
        engine, sess, build = _env2()
        client = self._client(sess, engine)
        periods = list(engine.data.periods)
        bewaard_basis = {'MA': ['PX', 'PB', 'PA'], 'WEG': ['PA']}
        bewaard_maanden = {'MA': {PERIOD: ['PX', 'PB', 'PA'], periods[1]: ['PB', 'PX', 'PA']}}
        sess['changeover_sequences'] = {k: list(v) for k, v in bewaard_basis.items()}
        sess['changeover_month_sequences'] = {m: {p: list(s) for p, s in d.items()} for m, d in bewaard_maanden.items()}

        # Een wijziging aan MB: MA blijft staan zoals bewaard, met PX erin.
        r = client.post('/api/machine_inzet/sequences', json={'machine': 'MB', 'replace': True, 'set': {}})
        assert r.status_code == 200 and r.get_json()['warnings'] == []
        assert sess['changeover_sequences'] == bewaard_basis
        assert sess['changeover_month_sequences'] == bewaard_maanden
        # Het antwoord en het bord tonen wel de gesnoeide stand.
        assert r.get_json()['sequences'] == {'MA': ['PB', 'PA']}
        assert r.get_json()['month_sequences'] == {'MA': {PERIOD: ['PB', 'PA'], periods[1]: ['PB', 'PA']}}
        assert build()['machines']['MA']['per_period'][PERIOD]['sequence'] == ['PB', 'PA']

        # Een wijziging aan één maand van MA: de andere maand en de basis blijven letterlijk staan.
        r = client.post('/api/machine_inzet/sequences', json={'machine': 'MA', 'set': {PERIOD: ['PA', 'PB']}})
        assert r.status_code == 200
        assert sess['changeover_month_sequences'] == {'MA': {PERIOD: ['PA', 'PB'], periods[1]: ['PB', 'PX', 'PA']}}
        assert sess['changeover_sequences'] == bewaard_basis

        # De oudere volledige-set-vorm raakt de maandvolgordes niet, ook de niet-toepasbare.
        r = client.post('/api/machine_inzet/sequences', json={'sequences': {'MA': ['PB', 'PA']}})
        assert r.status_code == 200
        assert sess['changeover_sequences'] == {'MA': ['PB', 'PA']}
        assert sess['changeover_month_sequences'] == {'MA': {PERIOD: ['PA', 'PB'], periods[1]: ['PB', 'PX', 'PA']}}

    def test_een_verzoek_van_een_andere_instantie_wordt_geweigerd(self):
        engine, sess, _ = _env2()
        client = self._client(sess, engine)
        r = client.post('/api/machine_inzet/sequences', json={
            'machine': 'MA', 'set': {PERIOD: ['PB', 'PA']}, 'session_id': 'een-andere'})
        assert r.status_code == 409 and r.get_json()['session_changed'] is True
        assert not sess.get('changeover_month_sequences')
        r = client.post('/api/machine_inzet/sequences', json={
            'machine': 'MA', 'set': {PERIOD: ['PB', 'PA']}, 'session_id': 's1'})
        assert r.status_code == 200 and sess['changeover_month_sequences'] == {'MA': {PERIOD: ['PB', 'PA']}}

    def test_maandvolgorde_reist_door_sessiestore_en_reset(self, tmp_path):
        data, results = _twee_producten_op_ma()
        engine = _Engine(data, results)
        months = {'MA': {PERIOD: ['PB', 'PA']}}
        sess = {'id': 's1', 'engine': engine, 'pending_edits': {}, 'machine_overrides': {},
                'changeover_overrides': {}, 'changeover_sequences': {},
                'changeover_month_sequences': months}
        store = tmp_path / 'sessions_store.json'
        save_sessions_to_disk({'s1': sess}, 's1', store, lambda s, e: {})
        loaded, _ = load_sessions_from_disk(store)
        assert loaded['s1']['changeover_month_sequences'] == {'MA': {PERIOD: ['PB', 'PA']}}
        # Een eigen kopie: wat geladen is, verandert niet mee met de sessie.
        months['MA'][PERIOD].append('PX')
        assert loaded['s1']['changeover_month_sequences'] == {'MA': {PERIOD: ['PB', 'PA']}}
        months['MA'][PERIOD].remove('PX')

        # Store van vóór dit veld: leeg, geen KeyError. Een lijst op de plaats
        # van de maanden (een verkeerd gelezen vorm) geeft niets, geen lijst sleutels.
        for bewaard in ({}, {'changeover_month_sequences': {'MA': ['PB', 'PA']}}):
            store.write_text(json.dumps({'active_session_id': 's1', 'sessions': {
                's1': {'id': 's1', 'file_path': '', 'parameters': {}, **bewaard}}}), encoding='utf-8')
            assert load_sessions_from_disk(store)[0]['s1']['changeover_month_sequences'] == {}

        # Reset zet de maandvolgordes uit; een configwijziging laat ze staan.
        install_clean_engine_baseline(sess, engine, lambda m, d: 0.0, clear_machine_overrides=True)
        assert sess['changeover_month_sequences'] == {}
        sess['changeover_month_sequences'] = {'MA': {PERIOD: ['PB', 'PA']}}
        install_clean_engine_baseline(sess, engine, lambda m, d: 0.0, clear_machine_overrides=False)
        assert sess['changeover_month_sequences'] == {'MA': {PERIOD: ['PB', 'PA']}}

    def test_voorraadvlaggen_op_het_bord(self):
        """Een product van de machine waarvan de voorraad tekortschiet, draagt
        een vlag in die maand; een ander product niet."""
        from modules.models import PlanningRow
        engine, _, build = _env2()
        periods = list(engine.data.periods)

        def row(line, material, values):
            return PlanningRow(material_number=material, material_name=material, product_type='',
                               product_family='', spc_product='', product_cluster='', product_name='',
                               line_type=line, values=dict(values))

        engine.results[LineType.INVENTORY.value] = [
            row(LineType.INVENTORY.value, 'PA', {**dict.fromkeys(periods, 50.0), PERIOD: -5.0, periods[1]: 20.0}),
            row(LineType.INVENTORY.value, 'PB', dict.fromkeys(periods, 50.0)),
            row(LineType.INVENTORY.value, 'ELDERS', dict.fromkeys(periods, -9.0)),
        ]
        engine.results[LineType.MIN_TARGET_STOCK.value] = [
            row(LineType.MIN_TARGET_STOCK.value, 'PA', dict.fromkeys(periods, 30.0)),
            row(LineType.MIN_TARGET_STOCK.value, 'PB', dict.fromkeys(periods, 50.0)),
        ]
        flags = build()['machines']['MA']['stock_flags']
        assert flags == {'PA': {PERIOD: {'level': 'tekort', 'stock': -5.0, 'target': 30.0},
                                periods[1]: {'level': 'onder_doel', 'stock': 20.0, 'target': 30.0}}}


class TestVolgorde:
    def test_standaardvolgorde_is_grootste_run_eerst(self):
        _, _, build = _env2()
        ma = build()['machines']['MA']
        assert ma['sequence'] == ['PA', 'PB']            # 100 u vóór 50 u
        assert ma['sequence_source'] == 'standaard'
        assert ma['product_names'] == {'PA': 'Product A', 'PB': 'Product B'}
        assert ma['product_hours']['PA'][PERIOD] == pytest.approx(100.0)
        assert ma['product_hours']['PB'][PERIOD] == pytest.approx(50.0)
        # De telling blijft producten − 1, onafhankelijk van de volgorde.
        assert ma['per_period'][PERIOD]['estimate'] == 1
        assert ma['per_period'][PERIOD]['changeovers'] == 1

    def test_standaardvolgorde_is_deterministisch_bij_gelijke_uren(self):
        from ui.routes.machine_inzet import _default_sequence
        assert _default_sequence({'PB': {PERIOD: 10.0}, 'PA': {PERIOD: 10.0}}) == ['PA', 'PB']

    def test_sessievolgorde_wint_en_overleeft_verdwenen_producten(self):
        from ui.routes.machine_inzet import _effective_sequence
        hours = {'PA': {PERIOD: 100.0}, 'PB': {PERIOD: 50.0}, 'PC': {PERIOD: 10.0}}
        seq, source = _effective_sequence(['PB', 'SPOOK', 'PA'], hours)
        assert seq == ['PB', 'PA', 'PC'] and source == 'wat-als'   # SPOOK weg, PC erachter
        seq, source = _effective_sequence([], hours)
        assert seq == ['PA', 'PB', 'PC'] and source == 'standaard'
        # Blijft er van de keuze niets over, dan is het de standaard — en heet het ook zo.
        seq, source = _effective_sequence(['SPOOK'], hours)
        assert seq == ['PA', 'PB', 'PC'] and source == 'standaard'

    def test_route_valideert_en_persisteert_de_volgorde(self):
        from ui.routes.machine_inzet import create_machine_inzet_blueprint
        engine, sess, _ = _env2()
        saved = []
        app = Flask(__name__)
        app.config['TESTING'] = True
        app.register_blueprint(create_machine_inzet_blueprint(
            lambda: (sess, engine), lambda: saved.append(True)))
        client = app.test_client()

        ok = client.post('/api/machine_inzet/sequences', json={'sequences': {'MA': ['PB', 'PA']}})
        assert ok.status_code == 200, ok.get_json()
        assert sess['changeover_sequences'] == {'MA': ['PB', 'PA']}
        assert saved
        body = client.get('/api/machine_inzet').get_json()
        assert body['machines']['MA']['sequence'] == ['PB', 'PA']
        assert body['machines']['MA']['sequence_source'] == 'wat-als'
        assert body['sequences'] == {'MA': ['PB', 'PA']}

        # Lege lijst = terug naar standaard; machine weglaten ook.
        leeg = client.post('/api/machine_inzet/sequences', json={'sequences': {'MA': []}})
        assert leeg.get_json()['sequences'] == {}
        assert sess['changeover_sequences'] == {}

        # Structurele fouten blijven 400.
        for payload, fragment in [
            ({'sequences': [1]}, 'object'),
            ({'sequences': {'MA': 'PA,PB'}}, 'lijst'),
            ({'sequences': {'MA': [1, 2]}}, 'lijst'),
            ({'sequences': {'MA': ['PA', 'PA']}}, 'dubbel'),
        ]:
            resp = client.post('/api/machine_inzet/sequences', json=payload)
            assert resp.status_code == 400, payload
            assert fragment in resp.get_json()['error'], resp.get_json()

        # Verouderde entries worden gesnoeid mét waarschuwing — nooit een 400
        # die álle andere volgorde-acties blokkeert.
        resp = client.post('/api/machine_inzet/sequences', json={'sequences': {
            'SPOOK': ['PA'], 'MA': ['PX', 'PB', 'PA'], 'MB': ['PA']}})
        body = resp.get_json()
        assert resp.status_code == 200, body
        assert body['sequences'] == {'MA': ['PB', 'PA']}
        assert sess['changeover_sequences'] == {'MA': ['PB', 'PA']}
        assert len(body['warnings']) == 3 and any('SPOOK' in w for w in body['warnings'])
        assert any('PX' in w for w in body['warnings'])

    def test_spookentry_in_de_sessie_blokkeert_geen_andere_machine(self):
        """Een opgeslagen volgorde met een product dat niet meer draait (of een
        machine die weg is) mag de GET niet vervuilen en een POST voor een
        andere machine niet laten falen."""
        from ui.routes.machine_inzet import create_machine_inzet_blueprint
        engine, sess, build = _env2()
        sess['changeover_sequences'] = {'MA': ['PX', 'PB', 'PA'], 'WEG': ['PA'], 'MB': ['PA']}
        out = build()
        assert out['sequences'] == {'MA': ['PB', 'PA']}            # gesnoeid in de payload
        assert out['machines']['MA']['sequence'] == ['PB', 'PA']
        assert out['machines']['MA']['sequence_source'] == 'wat-als'
        app = Flask(__name__)
        app.config['TESTING'] = True
        app.register_blueprint(create_machine_inzet_blueprint(lambda: (sess, engine), lambda: None))
        client = app.test_client()
        # De client echoot wat hij kreeg (gesnoeid) plus zijn wijziging.
        resp = client.post('/api/machine_inzet/sequences', json={'sequences': {'MA': ['PB', 'PA']}})
        assert resp.status_code == 200 and resp.get_json()['warnings'] == []
        assert sess['changeover_sequences'] == {'MA': ['PB', 'PA']}

    def test_volgorde_reist_door_sessiestore_reset_en_duplicaat(self, tmp_path):
        data, results = _twee_producten_op_ma()
        engine = _Engine(data, results)
        sess = {'id': 's1', 'engine': engine, 'pending_edits': {}, 'machine_overrides': {},
                'changeover_overrides': {}, 'changeover_sequences': {'MA': ['PB', 'PA']}}
        store = tmp_path / 'sessions_store.json'
        save_sessions_to_disk({'s1': sess}, 's1', store, lambda s, e: {})
        loaded, _ = load_sessions_from_disk(store)
        assert loaded['s1']['changeover_sequences'] == {'MA': ['PB', 'PA']}

        # Oude store zonder veld: leeg, geen KeyError.
        store.write_text(json.dumps({'active_session_id': 's1', 'sessions': {
            's1': {'id': 's1', 'file_path': '', 'parameters': {}}}}), encoding='utf-8')
        assert load_sessions_from_disk(store)[0]['s1']['changeover_sequences'] == {}

        # Reset zet de volgorde uit; een configwijziging laat hem staan.
        install_clean_engine_baseline(sess, engine, lambda m, d: 0.0, clear_machine_overrides=True)
        assert sess['changeover_sequences'] == {}
        sess['changeover_sequences'] = {'MA': ['PB', 'PA']}
        install_clean_engine_baseline(sess, engine, lambda m, d: 0.0, clear_machine_overrides=False)
        assert sess['changeover_sequences'] == {'MA': ['PB', 'PA']}


class TestKosten:
    def _mc(self, rate):
        from modules.models import MachineCost
        return {'MA': MachineCost(plant_code='NLX1', cost_center='MA', variable_cost_per_hour=rate)}

    def test_zonder_omsteltijd_geen_uren_en_geen_kosten(self):
        _, _, build = _env2(machine_costs=self._mc(80.0))
        ma = build()['machines']['MA']
        assert ma['hours_per_changeover'] is None
        cel = ma['per_period'][PERIOD]
        assert cel['changeovers'] == 1
        assert cel['changeover_hours'] is None and cel['cost'] is None
        assert ma['total']['changeover_hours'] == 0 and ma['total']['cost'] == 0
        # Het tarief is wél al bekend (machinetarief), zodat invullen direct rekent.
        assert ma['rate'] == pytest.approx(80.0) and ma['rate_source'] == 'machinetarief'

    def test_tarief_uit_masterdata_wint_van_machinetarief(self):
        _, _, build = _env2(machine_costs=self._mc(80.0), changeovers={
            'MA': {'hours_per_changeover': 1.5, 'description': '', 'cost_per_hour': 120.0}})
        out = build()
        ma = out['machines']['MA']
        assert ma['rate'] == pytest.approx(120.0) and ma['rate_source'] == 'omsteltijden'
        cel = ma['per_period'][PERIOD]
        assert cel['changeover_hours'] == pytest.approx(1.5)      # 1 × 1,5
        assert cel['cost'] == pytest.approx(180.0)                # 1,5 × 120
        assert cel['window_pct'] == pytest.approx(1.5 / cel['window'] * 100, abs=0.01)   # 2 decimalen
        n = len(out['periods'])
        assert ma['total'] == {'changeovers': n, 'changeover_hours': pytest.approx(1.5 * n),
                               'cost': pytest.approx(180.0 * n),
                               'run_hours': pytest.approx(150.0 * n), 'tonnes': 0.0}
        assert out['totals']['by_period'][PERIOD] == {
            'changeovers': 1, 'changeover_hours': pytest.approx(1.5), 'cost': pytest.approx(180.0)}
        assert out['totals']['horizon']['cost'] == pytest.approx(180.0 * n)

    def test_terugval_op_machinetarief_en_eerlijk_zonder_tarief(self):
        _, _, build = _env2(machine_costs=self._mc(80.0), changeovers={
            'MA': {'hours_per_changeover': 2.0, 'description': '', 'cost_per_hour': None}})
        ma = build()['machines']['MA']
        assert ma['rate_source'] == 'machinetarief'
        assert ma['per_period'][PERIOD]['cost'] == pytest.approx(160.0)   # 2 u × 80

        _, _, build = _env2(changeovers={
            'MA': {'hours_per_changeover': 2.0, 'description': '', 'cost_per_hour': None}})
        ma = build()['machines']['MA']
        assert ma['rate'] == 0 and ma['rate_source'] is None
        assert ma['per_period'][PERIOD]['changeover_hours'] == pytest.approx(2.0)
        assert ma['per_period'][PERIOD]['cost'] == 0      # uren wel, euro's eerlijk nul

    def test_kosten_uit_onafgeronde_uren(self):
        """0,125 u (7,5 min) × € 120 = € 15,00 — niet 0,12 u × 120 = € 14,40.
        Totalen sommeren onafgerond en ronden eenmaal af."""
        _, _, build = _env2(changeovers={
            'MA': {'hours_per_changeover': 0.125, 'description': '', 'cost_per_hour': 120.0}},
            sess_extra={'changeover_overrides': {f'MA|{PERIOD}': 3}})
        out = build()
        ma = out['machines']['MA']
        cel = ma['per_period'][PERIOD]
        assert cel['changeover_hours'] == pytest.approx(0.38)       # 3 × 0,125 = 0,375 → 2 dec.
        assert cel['cost'] == pytest.approx(45.0)                   # 0,375 × 120, niet 0,38 × 120
        andere = [p for p in out['periods'] if p != PERIOD]
        for p in andere:
            assert ma['per_period'][p]['cost'] == pytest.approx(15.0)   # 1 × 0,125 × 120
        n = len(out['periods'])
        assert ma['total']['cost'] == pytest.approx(45.0 + 15.0 * (n - 1))
        assert ma['total']['changeover_hours'] == pytest.approx(round(0.375 + 0.125 * (n - 1), 2))
        assert out['totals']['horizon']['cost'] == pytest.approx(ma['total']['cost'])

    def test_machinetarief_live_uit_de_store_gaat_voor_engine_data(self):
        """De PATCH-route herbouwt niets: een net gewijzigd machinetarief
        moet zonder herberekening zichtbaar zijn."""
        from ui.routes.machine_inzet import build_machine_inzet
        engine, sess, _ = _env2(machine_costs=self._mc(80.0))
        ch = {'MA': {'hours_per_changeover': 1.0, 'description': '', 'cost_per_hour': None}}
        out = build_machine_inzet(engine, sess, ch, machine_costs_live={'MA': 100.0})
        assert out['machines']['MA']['rate'] == pytest.approx(100.0)
        assert out['machines']['MA']['rate_source'] == 'machinetarief'
        assert out['machines']['MA']['per_period'][PERIOD]['cost'] == pytest.approx(100.0)
        # Storeless: engine.data blijft de bron.
        out = build_machine_inzet(engine, sess, ch, machine_costs_live=None)
        assert out['machines']['MA']['rate'] == pytest.approx(80.0)
        # Store zonder deze machine: terugval op engine.data (werkboek-overlay).
        out = build_machine_inzet(engine, sess, ch, machine_costs_live={})
        assert out['machines']['MA']['rate'] == pytest.approx(80.0)

    def test_store_lezen_is_robuust_en_gaat_voor_engine_data(self):
        """Een handbewerkte store met tekst of lege cellen crasht niet; de
        store wint van engine.data; storeless valt terug op engine.data."""
        from ui.routes.machine_inzet import _changeovers_from_store, _machine_costs_from_store
        engine, _, _ = _env2()
        engine.data.changeover_times = {
            'MA': ChangeoverTime(machine_code='MA', hours_per_changeover=1.5, cost_per_hour=95.5)}
        storeless = _changeovers_from_store(engine, master=None)
        assert storeless['MA'] == {'hours_per_changeover': 1.5, 'description': '', 'cost_per_hour': 95.5, 'origin': ''}
        master = {'changeover_times': {
            'MA': {'hours_per_changeover': 9, 'cost_per_hour': ''},
            'MB': {'hours_per_changeover': 'abc', 'cost_per_hour': 'nan', 'description': None},
            'MC': 'kapot'},
            'machine_costs': {'MA': {'variable_cost_per_hour': '51.93'}, 'MB': {'variable_cost_per_hour': 'x'}}}
        uit_store = _changeovers_from_store(engine, master=master)
        assert uit_store['MA'] == {'hours_per_changeover': 9.0, 'description': '', 'cost_per_hour': None, 'origin': ''}
        assert uit_store['MB'] == {'hours_per_changeover': 0.0, 'description': '', 'cost_per_hour': None, 'origin': ''}
        assert 'MC' not in uit_store
        # Negatieve handwaarden zijn geen invoer: uren als 0, tarief als 'geen'.
        master_neg = {'changeover_times': {'MA': {'hours_per_changeover': -1, 'cost_per_hour': -5}},
                      'machine_costs': {'MA': {'variable_cost_per_hour': -50}}}
        neg = _changeovers_from_store(engine, master=master_neg)
        assert neg['MA'] == {'hours_per_changeover': 0.0, 'description': '', 'cost_per_hour': None, 'origin': ''}
        assert _machine_costs_from_store(master_neg) == {}
        assert _machine_costs_from_store(master) == {'MA': 51.93}
        assert _machine_costs_from_store(None) is None

    def test_omsteltijd_nul_en_machine_zonder_uren(self):
        """Omsteltijd 0 is ingevuld (geen gaten, geen euro's, wél 'ingevuld');
        een machine met omsteltijd maar zonder draaiuren telt overal nul."""
        _, _, build = _env2(machine_costs=self._mc(80.0), changeovers={
            'MA': {'hours_per_changeover': 0, 'description': '', 'cost_per_hour': None},
            'MB': {'hours_per_changeover': 1.0, 'description': '', 'cost_per_hour': 50.0}})
        out = build()
        ma, mb = out['machines']['MA'], out['machines']['MB']
        assert ma['hours_per_changeover'] == 0.0
        assert ma['per_period'][PERIOD]['changeover_hours'] == 0.0 and ma['per_period'][PERIOD]['cost'] == 0.0
        assert mb['hours_per_changeover'] == 1.0 and mb['sequence'] == []
        assert mb['total'] == {'changeovers': 0, 'changeover_hours': 0.0, 'cost': 0.0, 'run_hours': 0.0,
                               'tonnes': 0.0}
        assert out['totals']['horizon']['cost'] == 0.0

    def test_negatieve_waarden_rekenen_nooit_positief_door(self):
        """−1 u × −50 €/u mag nooit +€ 50 opleveren: negatieven uit een
        handbewerkte store of engine.data worden geklemd; nergens −0.0."""
        import math
        from modules.models import MachineCost
        _, _, build = _env2(machine_costs={'MA': MachineCost(plant_code='NLX1', cost_center='MA',
                                                             variable_cost_per_hour=-50.0)},
                            changeovers={'MA': {'hours_per_changeover': -1, 'description': '',
                                                'cost_per_hour': None}})
        out = build()
        ma = out['machines']['MA']
        assert ma['hours_per_changeover'] == 0.0
        assert ma['rate'] == 0.0 and ma['rate_source'] is None
        cel = ma['per_period'][PERIOD]
        assert cel['changeover_hours'] == 0.0 and cel['cost'] == 0.0
        for waarde in (cel['changeover_hours'], cel['cost'], ma['total']['cost'],
                       out['totals']['horizon']['cost'], out['totals']['by_period'][PERIOD]['cost']):
            assert waarde >= 0 and math.copysign(1, waarde) == 1, waarde   # geen -0.0

    def test_expliciet_tarief_nul_is_bron_omsteltijden(self):
        _, _, build = _env2(machine_costs=self._mc(80.0), changeovers={
            'MA': {'hours_per_changeover': 1.0, 'description': '', 'cost_per_hour': 0.0}})
        ma = build()['machines']['MA']
        assert ma['rate'] == 0.0 and ma['rate_source'] == 'omsteltijden'
        assert ma['per_period'][PERIOD]['cost'] == 0.0

    def test_override_op_aantal_werkt_door_in_uren_en_kosten(self):
        _, _, build = _env2(machine_costs=self._mc(80.0), changeovers={
            'MA': {'hours_per_changeover': 1.0, 'description': '', 'cost_per_hour': None}},
            sess_extra={'changeover_overrides': {f'MA|{PERIOD}': 4}})
        cel = build()['machines']['MA']['per_period'][PERIOD]
        assert cel['is_override'] and cel['estimate'] == 1 and cel['changeovers'] == 4
        assert cel['changeover_hours'] == pytest.approx(4.0)
        assert cel['cost'] == pytest.approx(320.0)

    def test_tarief_is_masterdata_met_check_en_serialisatie(self):
        from tests.master_fixtures import fake_master_loader
        from ui.routes.master_data import _check_changeover
        error, _ = _check_changeover('PBA01', {'hours_per_changeover': 1, 'cost_per_hour': -5}, {'PBA01'})
        assert error and 'tarief' in error.lower()
        error, _ = _check_changeover('PBA01', {'hours_per_changeover': 1, 'cost_per_hour': None}, {'PBA01'})
        assert error is None

        loader = fake_master_loader()
        loader.changeover_times = {
            'PBA01': ChangeoverTime(machine_code='PBA01', hours_per_changeover=0.75, cost_per_hour=95.5),
            'PBA02': ChangeoverTime(machine_code='PBA02', hours_per_changeover=0.5)}
        master = json.loads(json.dumps(serialize_master(loader), default=str))
        assert master['changeover_times']['PBA01']['cost_per_hour'] == 95.5
        assert master['changeover_times']['PBA02']['cost_per_hour'] is None

        # Een record van vóór dit veld (zonder cost_per_hour) hydrateert als None.
        from modules.master_data import hydrate_fte_datasets
        loader2 = fake_master_loader()
        hydrate_fte_datasets(loader2, {'changeover_times': {
            'PBA03': {'machine_code': 'PBA03', 'hours_per_changeover': 1.0}}})
        assert loader2.changeover_times['PBA03'].cost_per_hour is None


class TestSyncpunten:
    """De omstel-wat-als reist door scenario, duplicaat en sessiestore; Reset
    én een nieuwe berekening zetten hem uit (gedocumenteerd ontwerp)."""

    def test_bereken_zet_de_wat_als_uit_en_configwijziging_niet(self):
        data, results = _twee_producten_op_ma()
        engine = _Engine(data, results)
        sess = {'id': 's1', 'engine': engine, 'pending_edits': {}, 'machine_overrides': {},
                'changeover_overrides': {f'MA|{PERIOD}': 5}, 'changeover_sequences': {'MA': ['PB', 'PA']}}
        install_clean_engine_baseline(sess, engine, lambda m, d: 0.0)   # default = Bereken/Reset
        assert sess['changeover_overrides'] == {} and sess['changeover_sequences'] == {}
        sess['changeover_overrides'] = {f'MA|{PERIOD}': 5}
        sess['changeover_sequences'] = {'MA': ['PB', 'PA']}
        install_clean_engine_baseline(sess, engine, lambda m, d: 0.0, clear_machine_overrides=False)
        assert sess['changeover_overrides'] == {f'MA|{PERIOD}': 5}
        assert sess['changeover_sequences'] == {'MA': ['PB', 'PA']}


class TestWerkboekEnImport:
    def test_werkboek_rondgang_bewaart_leeg_tarief_en_waarde(self, tmp_path):
        """Lege cel → None (terugval op machinetarief), waarde → waarde, en een
        ongewijzigde export→import-rondgang meldt geen wijziging."""
        from tests.master_fixtures import fake_master_loader
        from modules.master_workbook import absorb_equivalents, export_master_workbook, parse_master_workbook
        loader = fake_master_loader()
        loader.changeover_times = {
            'PBA01': ChangeoverTime(machine_code='PBA01', hours_per_changeover=0.75, cost_per_hour=95.5),
            'PBA02': ChangeoverTime(machine_code='PBA02', hours_per_changeover=0.5),
            'PBA03': ChangeoverTime(machine_code='PBA03', hours_per_changeover=0.0, description='geen tijd')}
        master = json.loads(json.dumps(serialize_master(loader), default=str))
        path = tmp_path / 'werkboek.xlsx'
        export_master_workbook(master, path, site='NLX1', store_version=1)
        parsed, _meta = parse_master_workbook(path)
        ct = parsed['changeover_times']
        assert ct['PBA01']['cost_per_hour'] == pytest.approx(95.5)
        assert ct['PBA02']['cost_per_hour'] is None
        assert ct['PBA03']['hours_per_changeover'] == 0.0 and ct['PBA03']['description'] == 'geen tijd'
        assert absorb_equivalents(master['changeover_times'], parsed['changeover_times']) == master['changeover_times']

    def test_record_van_voor_fase_1b_geeft_geen_valse_importdiff(self):
        """Een store-record zonder cost_per_hour vs. het werkboek dat de kolom
        leeg teruggeeft: geen wijziging."""
        from modules.master_workbook import absorb_equivalents
        previous = {'PBA01': {'machine_code': 'PBA01', 'hours_per_changeover': 2.0, 'description': ''}}
        incoming = {'PBA01': {'machine_code': 'PBA01', 'hours_per_changeover': 2.0, 'description': '',
                              'cost_per_hour': None}}
        assert absorb_equivalents(previous, incoming) == previous
        # Een écht ingevuld tarief blijft een wijziging.
        incoming2 = {'PBA01': {'machine_code': 'PBA01', 'hours_per_changeover': 2.0, 'description': '',
                               'cost_per_hour': 12.0}}
        assert absorb_equivalents(previous, incoming2) == incoming2

    def test_nonneg_error_weigert_nan_en_inf(self):
        from ui.routes.master_data import _as_number, _nonneg_error
        assert _as_number('nan') is None and _as_number('inf') is None and _as_number('1e999') is None
        assert _as_number('12,5') is None and _as_number('12.5') == 12.5
        assert _nonneg_error('X', {'v': 'nan'}, 'v', 'tarief')
        assert _nonneg_error('X', {'v': None}, 'v', 'tarief') is None
