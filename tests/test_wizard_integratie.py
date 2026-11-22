"""The check of an instance in the whole application: numbers, not just stored payloads.

Gaps an independent review of the tests found on
2026-11-21, each pinned with the numbers it must give:

* a unit factor reaches the component's dependent demand exactly once, on
  every way an engine is built (calculate, again, restart, apply);
* the apply replays the real plan edits (ui/replay.py), keeps a plan edit on
  a corrected cell (edits are absolute) and names an edit that no longer
  applies;
* the check and the apply of an instance read that instance's files, also
  when another instance with the same file names is the active one;
* a plan edit sent while an apply builds its engine waits for it and is
  neither lost nor left out of the new engine (it was, before the edit
  routes took the rebuild lock);
* a store that cannot be written restores the whole instance, and a crash
  while the store is written leaves one complete version on disk;
* a new upload inherits nothing; a duplicate made by the real route keeps its
  own adjustments;
* an explicit 0 stays 0 (and what the standard forecast does with it);
* the uploaded file is the same bytes after every step; the planner's texts
  come back as text;
* a request body that is no JSON object, or thousands of nested brackets, is
  a refusal, not a server error.
"""

import hashlib
import json
import subprocess
import sys
import threading
from pathlib import Path

import openpyxl
import pytest

from modules.forecast_adjustments import ADJUSTMENTS_KEY
from modules.models import LineType
from tests.test_forecast_upload import (  # noqa: F401 - app is a fixture
    app, calculate, demand, forecast_workbook,
)
from tests.test_routes_master_data import store_env  # noqa: F401 - fixture
from tests.test_upload_check import post, preview
from tests.test_upload_review import CORRECTION, apply, committed, payload, review
from ui import uom_store
from ui.pending_edits import pending_edit_key
from ui.replay import replay_pending_edits
from ui.state_snapshot import apply_machine_overrides
from ui.volume_change import apply_volume_change, recalculate_capacity_and_values

pytestmark = pytest.mark.no_fixture

DF = LineType.DEMAND_FORECAST.value
FEB = pending_edit_key(DF, 'M1', '', '2026-02')
HEADER = ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M02', '2026/M03']
REPO = Path(__file__).resolve().parents[1]


def real_replay(sess, engine):
    """The application's replay of plan edits (ui/app.py _replay_pending_edits)."""
    return replay_pending_edits(sess, engine, apply_volume_change, apply_machine_overrides,
                                recalculate_capacity_and_values)


def edit(app, session_id, period, value):
    """A plan edit made the way /api/update_volume makes it."""
    sess = app.sessions[session_id]
    with app.app.app_context():
        response = apply_volume_change(sess, sess['engine'], DF, 'M1', period, value)
    assert response.get_json()['success'] is True


def restarted(app, session_id, tmp_path):
    """The instance after the store was written and read back and its engine rebuilt."""
    from ui.engine_rebuild import build_clean_engine_for_session
    from ui.session_store import load_sessions_from_disk, save_sessions_to_disk
    tmp_path.mkdir(parents=True, exist_ok=True)
    store = tmp_path / 'sessions_store.json'
    save_sessions_to_disk(app.sessions, session_id, store, lambda s, e: {})
    restored, _active = load_sessions_from_disk(store)
    sess = restored[session_id]
    engine = build_clean_engine_for_session(sess, {})
    with app.app.app_context():
        real_replay(sess, engine)
    return sess, engine


def calculate_as_the_app(app):
    """/api/calculate with the overrides the application gives it (ui/app.py
    _get_config_overrides): the unit store and the session's own settings."""
    from ui.engine_rebuild import get_calculate_config_overrides
    sess = app.sessions[app.get_active_session_id()]
    app.config_overrides.clear()
    app.config_overrides.update(get_calculate_config_overrides(sess, {}))
    return calculate(app)


def dependent(engine, material):
    rows = [r for r in engine.results[LineType.DEPENDENT_DEMAND.value] if r.material_number == material]
    return {k: v for k, v in rows[0].values.items() if k in engine.data.periods} if rows else {}


def ratios(engine, parent, component):
    return [i.quantity_per for i in engine.data.bom
            if i.parent_material == parent and i.component_material == component]


@pytest.fixture
def units(tmp_path):
    uom_store.set_store_path(tmp_path / 'uom_overrides.json')
    yield uom_store
    uom_store.set_store_path(tmp_path / 'weg.json')


def add_routes(app, *, edits=False, sessions=False):
    """Register the application's edit and session routes on the test app (before its
    first request), around the same sessions."""
    from ui.engine_rebuild import build_clean_engine_for_session

    def get_active():
        session_id = app.get_active_session_id()
        sess = app.sessions.get(session_id) if session_id else None
        return sess, sess.get('engine') if sess else None

    def unexpected(*args, **kwargs):
        raise AssertionError('not expected in this test')

    if edits:
        from ui.routes.edits import create_edits_blueprint
        app.app.register_blueprint(create_edits_blueprint(
            get_active, set(), {}, apply_volume_change, unexpected, unexpected, lambda: None,
            unexpected, unexpected, unexpected, unexpected, unexpected))
    if sessions:
        from ui.routes.sessions import create_sessions_blueprint
        from ui.state_snapshot import (
            engine_has_manual_edits, machine_overrides_from_engine, snapshot_has_manual_edits,
        )
        app.app.register_blueprint(create_sessions_blueprint(
            app.sessions, app.get_active_session_id, app.set_active_session_id, get_active, {},
            machine_overrides_from_engine, lambda: None, lambda engine: None,
            lambda sess, params=None: build_clean_engine_for_session(sess, {}),
            lambda sess, engine, clear_machine_overrides=True: None, real_replay,
            snapshot_has_manual_edits, engine_has_manual_edits, lambda: app.app.app_context(),
            lambda session_id: False, lambda session_id, timeout: False))


# ---------------------------------------------------------------------------
# 3. A unit factor reaches the component's numbers exactly once
# ---------------------------------------------------------------------------

def test_a_custom_factor_reaches_the_dependent_demand_of_the_component_exactly_once(app, units, tmp_path):
    session_id = committed(app)
    plain = calculate_as_the_app(app)
    assert ratios(plain, 'M1', 'M2') == [2.0]
    before = dependent(plain, 'M2')
    assert any(before.values())

    units.record_decisions([{'component': 'M2', 'action': 'convert', 'factor': 1e-6,
                             'label': 'gram naar ton', 'by': 'T. Planner', 'at': '2026-11-21T23:30:00'}])

    expected = {month: value * 1e-6 for month, value in before.items()}
    converted = calculate_as_the_app(app)
    assert ratios(converted, 'M1', 'M2') == [pytest.approx(2e-6, rel=1e-12)]
    assert dependent(converted, 'M2') == pytest.approx(expected, rel=1e-12, abs=1e-18)
    again = calculate_as_the_app(app)                               # not a second time
    assert dependent(again, 'M2') == pytest.approx(expected, rel=1e-12, abs=1e-18)
    _sess, rebuilt = restarted(app, session_id, tmp_path)           # nor after a restart
    assert ratios(rebuilt, 'M1', 'M2') == [pytest.approx(2e-6, rel=1e-12)]
    assert dependent(rebuilt, 'M2') == pytest.approx(expected, rel=1e-12, abs=1e-18)
    opened = review(app, session_id)                                # nor by an apply
    assert apply(app, session_id, opened, payload(CORRECTION)).get_json()['changed'] is True
    assert ratios(app.sessions[session_id]['engine'], 'M1', 'M2') == [pytest.approx(2e-6, rel=1e-12)]


def test_taking_the_factor_back_gives_the_numbers_of_the_file_again(app, units):
    committed(app)
    before = dependent(calculate_as_the_app(app), 'M2')
    units.record_decisions([{'component': 'M2', 'action': 'convert', 'factor': 1 / 1200, 'by': 'T'}])
    assert dependent(calculate_as_the_app(app), 'M2') == pytest.approx(
        {month: value / 1200 for month, value in before.items()}, rel=1e-12)
    units.record_decisions([{'component': 'M2', 'action': 'clear', 'by': 'T'}])

    assert dependent(calculate_as_the_app(app), 'M2') == pytest.approx(before, rel=1e-12)


# ---------------------------------------------------------------------------
# 4. The apply replays the real plan edits
# ---------------------------------------------------------------------------

def test_apply_replays_real_plan_edits_and_names_the_one_that_no_longer_applies(app, tmp_path):
    app.replay['fn'] = real_replay
    session_id = committed(app)
    calculate(app)
    edit(app, session_id, '2026-02', 7.0)
    ghost = pending_edit_key(DF, 'GEEN-MATERIAAL', '', '2026-02')
    app.sessions[session_id]['pending_edits'][ghost] = {'new_value': 5.0}
    opened = review(app, session_id)

    body = apply(app, session_id, opened, payload(CORRECTION)).get_json()

    assert body['success'] is True and body['skipped_edits'] == [ghost]
    sess = app.sessions[session_id]
    assert {k: demand(sess['engine'])['M1'][k] for k in ('2026-01', '2026-02')} == {
        '2026-01': 1000.0, '2026-02': 7.0}
    assert set(sess['pending_edits']) == {FEB, ghost}           # the skipped one is kept
    _restored, rebuilt = restarted(app, session_id, tmp_path)
    assert {k: demand(rebuilt)['M1'][k] for k in ('2026-01', '2026-02')} == {
        '2026-01': 1000.0, '2026-02': 7.0}


def test_a_plan_edit_on_the_corrected_cell_stays_the_plan(app):
    """Plan edits are absolute (docs/wizard-aanpassingen.md, open decision: say so)."""
    app.replay['fn'] = real_replay
    session_id = committed(app)
    calculate(app)
    edit(app, session_id, '2026-01', 7.0)
    opened = review(app, session_id)

    body = apply(app, session_id, opened, payload(CORRECTION)).get_json()

    assert body['skipped_edits'] == []
    assert demand(app.sessions[session_id]['engine'])['M1']['2026-01'] == 7.0
    assert app.sessions[session_id]['extract_files'][ADJUSTMENTS_KEY]['items'][0]['value'] == 1000.0


# ---------------------------------------------------------------------------
# 5. The instance's own files, while another one is active
# ---------------------------------------------------------------------------

def stock_workbook(path, m1_stock):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'SAPUI5 Export'
    ws.append(['Material', 'Plant', 'Unrestricted Stock', 'Total Value', 'Total Stock',
               'Value of Unrestricted Stock'])
    ws.append(['M1', 'NLX1', m1_stock, 500.0, m1_stock, 500.0])
    ws.append(['M2', 'NLX1', 20.0, 60.0, 20.0, 60.0])
    wb.save(str(path))
    return str(path)


def test_review_and_apply_use_the_target_instance_when_another_with_the_same_names_is_active(app):
    a = committed(app)
    calculate(app)
    other = forecast_workbook(app.tmp / 'ander_forecast.xlsx',
                              [HEADER, ['M1 - Parent', 90.0, 95.0, 900.0, 110.0, 120.0]])
    b = committed(app, files={'forecast': other, 'stock': stock_workbook(app.tmp / 'ander_stock.xlsx', 777.0)})
    calculate(app)
    assert app.get_active_session_id() == b
    assert ({role: Path(path).name for role, path in app.sessions[a]['extract_files'].items()}
            == {role: Path(path).name for role, path in app.sessions[b]['extract_files'].items()})
    opened = review(app, a)

    months = {m['period']: m['total_file'] for m in opened['preview']['forecast']['months']}
    stock = app.client.post('/api/upload/review/sheet', data={'session_id': a, 'role': 'stock'}).get_json()
    body = apply(app, a, opened, payload(dict(CORRECTION, value=200.0))).get_json()

    assert months['2026-01'] == 100.0
    assert '777' not in json.dumps(stock) and '50' in json.dumps(stock)
    assert body['success'] is True and body['session_id'] == a
    assert demand(app.sessions[a]['engine'])['M1']['2026-01'] == 200.0
    assert demand(app.sessions[b]['engine'])['M1']['2026-01'] == 900.0
    assert ADJUSTMENTS_KEY not in app.sessions[b]['extract_files']


# ---------------------------------------------------------------------------
# 6. A plan edit while an apply builds: waits, and is neither lost nor left out
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('store_fails', [False, True])
def test_a_plan_edit_during_an_apply_waits_and_is_neither_lost_nor_left_out(app, store_fails):
    add_routes(app, edits=True)
    session_id = committed(app)
    calculate(app)
    paused, release = threading.Event(), threading.Event()

    def replay_then_pause(sess, engine):
        skipped = real_replay(sess, engine)
        paused.set()                      # the new engine is replayed, not yet installed
        assert release.wait(60)
        if store_fails:
            app.failures['save'] = OSError('schijf vol')
        return skipped

    opened = review(app, session_id)
    checked = review(app, session_id, forecast_adjustments=payload(CORRECTION))
    app.replay['fn'] = replay_then_pause
    out = {}

    def go_apply():
        out['apply'] = app.app.test_client().post('/api/upload/review/apply', json={
            'session_id': session_id, 'forecast_adjustments': payload(CORRECTION),
            'approved': checked['preview']['digest'], 'state': opened['review']['state']})

    def go_edit():
        out['edit'] = app.app.test_client().post('/api/update_volume', json={
            'line_type': DF, 'material_number': 'M1', 'period': '2026-02', 'new_value': 9.0})

    applying = threading.Thread(target=go_apply)
    applying.start()
    assert paused.wait(60)
    editing = threading.Thread(target=go_edit)
    editing.start()
    editing.join(0.5)
    waited = editing.is_alive()
    app.replay['fn'] = real_replay
    release.set()
    applying.join(60)
    editing.join(60)
    app.failures.pop('save', None)

    assert waited, 'the edit did not wait for the apply'
    assert out['edit'].status_code == 200
    assert out['apply'].status_code == (500 if store_fails else 200)
    sess = app.sessions[session_id]
    live = demand(sess['engine'])
    assert live['M1']['2026-02'] == 9.0
    assert sess['pending_edits'][FEB]['new_value'] == 9.0
    assert live['M1']['2026-01'] == (100.0 if store_fails else 1000.0)


@pytest.mark.parametrize('seed', range(3))
def test_after_any_mix_of_edits_and_applies_the_live_engine_is_what_a_rebuild_gives(app, seed):
    """Threads edit plan cells and apply corrections at once, from fixed seeds. Every
    write is serialised with every build, so whatever order they took, the live plan
    must be the plan a rebuild from what is stored gives (and every edit answered 200
    is in what is stored). A consistency check only: it also passed before the edit
    routes took the rebuild lock (the window is too narrow to hit by chance); the
    test above, which holds the apply in that window, is the one that fails then."""
    import copy
    import random
    import time
    from ui.engine_rebuild import build_clean_engine_for_session
    add_routes(app, edits=True)

    def slow_replay(sess, engine):
        skipped = real_replay(sess, engine)
        time.sleep(0.05)
        return skipped
    app.replay['fn'] = slow_replay
    session_id = committed(app)
    calculate(app)
    answers = []

    def worker(index):
        rnd = random.Random(seed * 100 + index)
        client = app.app.test_client()
        for _ in range(5):
            if rnd.random() < 0.6:
                month, value = rnd.choice(['2026-02', '2026-03']), float(rnd.randint(1, 900))
                status = client.post('/api/update_volume', json={
                    'line_type': DF, 'material_number': 'M1', 'period': month, 'new_value': value}).status_code
                answers.append(('edit', month, value, status))
            else:
                body = payload(dict(CORRECTION, value=float(rnd.randint(1, 900))))
                opened = client.post('/api/upload/review', json={'session_id': session_id}).get_json()
                checked = client.post('/api/upload/review', json={
                    'session_id': session_id, 'forecast_adjustments': body}).get_json()
                status = client.post('/api/upload/review/apply', json={
                    'session_id': session_id, 'forecast_adjustments': body,
                    'approved': checked['preview']['digest'], 'state': opened['review']['state']}).status_code
                answers.append(('apply', None, body['items'][0]['value'], status))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(300)

    assert all(status in (200, 409) for *_rest, status in answers), answers
    assert all(status == 200 for kind, *_rest, status in answers if kind == 'edit'), answers
    sess = app.sessions[session_id]
    copied = copy.deepcopy({k: v for k, v in sess.items() if k not in ('engine', 'clean_engine')})
    rebuilt = build_clean_engine_for_session(copied, {})
    with app.app.app_context():
        real_replay(copied, rebuilt)
    assert demand(sess['engine']) == demand(rebuilt), (seed, answers)
    edited = {month for kind, month, _value, status in answers if kind == 'edit' and status == 200}
    for month in edited:
        assert pending_edit_key(DF, 'M1', '', month) in sess['pending_edits'], (seed, month)


def test_a_calculate_during_an_apply_waits_and_calculates_with_the_applied_reading(app):
    session_id = committed(app)
    calculate(app)
    paused, release = threading.Event(), threading.Event()

    def pause(sess, engine):
        paused.set()
        assert release.wait(60)

    opened = review(app, session_id)
    checked = review(app, session_id, forecast_adjustments=payload(CORRECTION))
    app.replay['fn'] = pause
    out = {}
    applying = threading.Thread(target=lambda: out.setdefault('apply', app.app.test_client().post(
        '/api/upload/review/apply', json={'session_id': session_id, 'forecast_adjustments': payload(CORRECTION),
                                          'approved': checked['preview']['digest'],
                                          'state': opened['review']['state']})))
    applying.start()
    assert paused.wait(60)
    calculating = threading.Thread(target=lambda: out.setdefault('calc', app.app.test_client().post(
        '/api/calculate', json={'planning_month': None, 'months_actuals': 1, 'months_forecast': 3})))
    calculating.start()
    calculating.join(0.5)
    waited = calculating.is_alive()
    app.replay['fn'] = None
    release.set()
    applying.join(60)
    calculating.join(60)

    assert waited and out['apply'].status_code == 200 and out['calc'].status_code == 200
    assert demand(app.sessions[session_id]['engine'])['M1']['2026-01'] == 1000.0


# ---------------------------------------------------------------------------
# 7. A store that cannot be written, a crash while it is written
# ---------------------------------------------------------------------------

def session_state(sess):
    return {key: json.dumps(value, default=str, sort_keys=True) for key, value in sess.items()
            if key not in ('engine', 'clean_engine')}


def test_an_apply_whose_store_fails_restores_the_complete_instance(app):
    app.replay['fn'] = real_replay
    session_id = committed(app)
    engine = calculate(app)
    edit(app, session_id, '2026-02', 7.0)
    sess = app.sessions[session_id]
    before, numbers = session_state(sess), demand(engine)
    opened = review(app, session_id)
    app.failures['save'] = OSError('schijf vol')

    response = apply(app, session_id, opened, payload(CORRECTION))

    assert response.status_code == 500 and response.get_json()['error'].startswith('Niets gewijzigd')
    assert sess['engine'] is engine and demand(sess['engine']) == numbers
    assert session_state(sess) == before
    app.failures.pop('save')
    body = apply(app, session_id, opened, payload(CORRECTION)).get_json()     # the same check, again
    assert body['success'] is True
    assert {k: demand(sess['engine'])['M1'][k] for k in ('2026-01', '2026-02')} == {
        '2026-01': 1000.0, '2026-02': 7.0}


def stored_session(value, edit_value):
    return {'id': 's1', 'extract_files': {'forecast': 'f.xlsx', ADJUSTMENTS_KEY: {
        'version': 1, 'sheet': 'Blad1', 'file_sha256': '0' * 64,
        'items': [dict(CORRECTION, value=value)]}},
        'parameters': {'planning_month': '2026-01'},
        'pending_edits': {FEB: {'new_value': edit_value}}}


def test_a_crash_between_writing_and_replacing_the_store_leaves_the_previous_version(tmp_path):
    from ui.session_store import load_sessions_from_disk, save_sessions_to_disk
    store = tmp_path / 'sessions_store.json'
    save_sessions_to_disk({'s1': stored_session(1000.0, 7.0)}, 's1', store, lambda s, e: {})
    child = tmp_path / 'crash.py'
    child.write_text(
        'import json, os, sys\n'
        f'sys.path.insert(0, {str(REPO)!r})\n'
        'from pathlib import Path\n'
        'import ui.session_store as store\n'
        'os.replace = lambda *a, **k: os._exit(3)   # the process dies before the swap\n'
        f'session = json.loads({json.dumps(json.dumps(stored_session(2000.0, 9.0)))})\n'
        f'store.save_sessions_to_disk({{"s1": session}}, "s1", Path({str(store)!r}), lambda s, e: {{}})\n'
        'os._exit(0)\n', encoding='utf-8')

    result = subprocess.run([sys.executable, str(child)], capture_output=True, timeout=60)

    assert result.returncode == 3, result.stderr
    restored, active = load_sessions_from_disk(store)
    assert active == 's1'
    sess = restored['s1']
    assert sess['extract_files'][ADJUSTMENTS_KEY]['items'][0]['value'] == 1000.0
    assert sess['pending_edits'][FEB]['new_value'] == 7.0       # one version, not a mix


# ---------------------------------------------------------------------------
# 10. A new upload inherits nothing; a real duplicate keeps its own
# ---------------------------------------------------------------------------

def test_the_next_upload_does_not_inherit_the_adjustments_of_the_previous_one(app):
    first = committed(app, forecast_adjustments=json.dumps(payload(CORRECTION)))
    new_file = forecast_workbook(app.tmp / 'volgende.xlsx', [HEADER, ['M1 - Parent', 90.0, 95.0, 150.0, 110.0, 120.0]])

    check = preview(app, files={'forecast': new_file})
    second = committed(app, files={'forecast': new_file})

    assert check['forecast_adjustments'] is None
    assert {m['period']: m['total_file'] for m in check['forecast']['months']}['2026-01'] == 150.0
    assert ADJUSTMENTS_KEY not in app.sessions[second]['extract_files']
    assert demand(calculate(app))['M1']['2026-01'] == 150.0
    assert app.sessions[first]['extract_files'][ADJUSTMENTS_KEY]['items'][0]['value'] == 1000.0


def test_a_duplicate_made_by_the_real_route_keeps_its_own_adjustments(app, tmp_path):
    add_routes(app, sessions=True)
    original_id = committed(app, forecast_adjustments=json.dumps(payload(CORRECTION)))
    calculate(app)

    response = app.client.post('/api/sessions/snapshot', json={'name': 'kopie'})
    twin_id = response.get_json()['session']['id']
    from ui.engine_rebuild import build_clean_engine_for_session
    twin = app.sessions[twin_id]
    twin['engine'] = build_clean_engine_for_session(twin, {})
    assert demand(twin['engine'])['M1']['2026-01'] == 1000.0
    opened = review(app, twin_id)
    body = apply(app, twin_id, opened, payload(dict(CORRECTION, value=77.0))).get_json()

    original = app.sessions[original_id]
    assert body['success'] is True
    assert demand(twin['engine'])['M1']['2026-01'] == 77.0
    assert original['extract_files'][ADJUSTMENTS_KEY]['items'][0]['value'] == 1000.0
    assert demand(original['engine'])['M1']['2026-01'] == 1000.0
    _o, original_engine = restarted(app, original_id, tmp_path / 'a')
    _t, twin_engine = restarted(app, twin_id, tmp_path / 'b')
    assert (demand(original_engine)['M1']['2026-01'], demand(twin_engine)['M1']['2026-01']) == (1000.0, 77.0)


# ---------------------------------------------------------------------------
# 12. An explicit 0
# ---------------------------------------------------------------------------

def test_an_explicit_zero_stays_zero_through_commit_store_and_rebuild(app, tmp_path):
    zero = payload(dict(CORRECTION, value=0.0))
    check = preview(app, forecast_adjustments=json.dumps(zero))
    session_id = committed(app, forecast_adjustments=json.dumps(zero))

    assert {m['period']: m['total_file'] for m in check['forecast']['months']}['2026-01'] == 0.0
    stored = app.sessions[session_id]['extract_files'][ADJUSTMENTS_KEY]['items'][0]
    assert stored['value'] == 0.0 and stored['value'] is not None
    assert demand(calculate(app))['M1']['2026-01'] == 0.0
    _sess, rebuilt = restarted(app, session_id, tmp_path)
    assert demand(rebuilt)['M1']['2026-01'] == 0.0
    assert review(app, session_id)['preview']['forecast_adjustments']['items'][0]['value'] == 0.0


def test_the_standard_forecast_fills_an_explicit_zero_as_it_fills_a_zero_in_the_file(app):
    """forecast_defaults 'fill_empty' fills every month at or below 0: also the 0 the
    planner typed. Pinned so that a change of that rule is a decision (open point)."""
    session_id = committed(app, forecast_adjustments=json.dumps(payload(dict(CORRECTION, value=0.0))))
    assert demand(calculate_as_the_app(app))['M1']['2026-01'] == 0.0
    app.sessions[session_id]['forecast_defaults'] = {'mode': 'fill_empty', 'default': 17.0}

    assert demand(calculate_as_the_app(app))['M1']['2026-01'] == 17.0


# ---------------------------------------------------------------------------
# 18. The file is the same bytes after every step; the planner's texts stay text
# ---------------------------------------------------------------------------

def test_the_uploaded_forecast_is_the_same_bytes_after_every_step(app):
    sent = Path(app.extracts['forecast']).read_bytes()
    original = hashlib.sha256(sent).hexdigest()
    session_id = committed(app, forecast_adjustments=json.dumps(payload(CORRECTION)))
    stored = Path(app.sessions[session_id]['extract_files']['forecast'])

    def unchanged():
        return hashlib.sha256(stored.read_bytes()).hexdigest() == original == hashlib.sha256(
            Path(app.extracts['forecast']).read_bytes()).hexdigest()

    assert unchanged()
    calculate(app)
    assert unchanged()
    opened = review(app, session_id)
    assert unchanged()
    apply(app, session_id, opened, payload(dict(CORRECTION, value=2000.0)))
    assert unchanged()
    opened = review(app, session_id)
    apply(app, session_id, opened, None)                      # every adjustment taken away
    assert unchanged()
    assert app.sessions[session_id]['extract_files']['forecast'] == str(stored)


def test_the_planners_texts_come_back_as_the_text_they_typed(app):
    reason = '<img src=x onerror="alert(1)"> =HYPERLINK("http://x") & "quote"'
    name = '=1+1 <b>Planner</b>'
    sent = payload(dict(CORRECTION, reason=reason, by=name))

    check = preview(app, forecast_adjustments=json.dumps(sent))

    item = check['forecast_adjustments']['items'][0]
    assert (item['reason'], item['by']) == (reason, name)


# ---------------------------------------------------------------------------
# 15. A body that is no JSON object is a refusal, not a server error
# ---------------------------------------------------------------------------

BODIES = {'lijst': '[1, 2]', 'tekst': '"tekst"', 'diep': '[' * 200_000 + ']' * 200_000, 'kapot': '{kapot'}


@pytest.mark.parametrize('route', ['/api/upload/review', '/api/upload/review/apply'])
@pytest.mark.parametrize('body', list(BODIES.values()), ids=list(BODIES))
def test_a_review_request_that_is_no_json_object_is_refused(app, route, body):
    committed(app)

    response = app.client.post(route, data=body, content_type='application/json')

    assert 400 <= response.status_code < 500


@pytest.mark.parametrize('body', list(BODIES.values()), ids=list(BODIES))
def test_a_unit_decision_request_that_is_no_json_object_saves_nothing(units, tmp_path, body):
    from flask import Flask

    from ui.routes.config import create_config_blueprint

    def unexpected(*args, **kwargs):
        raise AssertionError('not expected in this test')

    flask_app = Flask(__name__)
    flask_app.config['TESTING'] = True
    flask_app.register_blueprint(create_config_blueprint(
        lambda: {}, {}, lambda: None, unexpected, lambda: tmp_path / 'uploads',
        lambda: (None, None), unexpected, unexpected, unexpected, unexpected, unexpected,
        unexpected, unexpected, unexpected, unexpected, unexpected, unexpected, {}))

    response = flask_app.test_client().post('/api/uom/decisions', data=body, content_type='application/json')

    assert response.status_code == 400 and response.get_json()['saved'] is False
    assert units.get_confirmed_overrides() == {}
