"""A model-based test of the check of an instance: random sequences of what a planner does.

From fixed seeds, sequences of steps on one instance: open its check, apply a
correction (or take every adjustment away) with the state the check was
opened with, apply from a check opened before a later change, change a plan
edit in "another window", calculate, and restart (the session store written
and read back, the engine rebuilt). A small model says what must be stored;
after every step the stored adjustments, the refusals and the live forecast
must be what the model says.
"""

import random

import pytest

from modules.forecast_adjustments import ADJUSTMENTS_KEY
from tests.test_forecast_upload import app, calculate, demand  # noqa: F401 - app is a fixture
from tests.test_routes_master_data import store_env  # noqa: F401 - fixture
from tests.test_upload_review import committed

pytestmark = pytest.mark.no_fixture

AUDIT = {'by': 'Model', 'at': '2026-11-21T22:10:00'}
FILE_VALUE = 100.0          # M1, 2026-01 in the standard forecast (row 2, column D)


def payload(value):
    if value is None:
        return None
    return {'version': 1, 'sheet': 'Blad1', 'items': [
        dict(AUDIT, kind='cell', row=2, col=3, value=float(value), reason='model')]}


def stored_value(sess):
    stored = (sess.get('extract_files') or {}).get(ADJUSTMENTS_KEY)
    return stored['items'][0]['value'] if stored else None


@pytest.mark.parametrize('seed', range(12))
def test_random_sequences_of_planner_steps_keep_the_instance_as_the_model_says(app, tmp_path, seed):
    from ui.engine_rebuild import build_clean_engine_for_session
    from ui.session_store import load_sessions_from_disk, save_sessions_to_disk

    rnd = random.Random(seed)
    session_id = committed(app)
    model = {'stored': None, 'calculated': False, 'opened': [], 'state_version': 0}
    store = tmp_path / f'sessions_{seed}.json'

    def sess():
        return app.sessions[session_id]

    def open_check():
        body = app.client.post('/api/upload/review', json={'session_id': session_id}).get_json()
        model['opened'].append((body['review']['state'], model['state_version']))
        return body

    for step in range(14):
        action = rnd.choice(['apply', 'apply', 'apply_stale', 'edit', 'restart', 'calculate'])
        if action == 'calculate' and not model['calculated']:
            calculate(app)
            model['calculated'] = True
        elif action == 'apply':
            opened = open_check()
            value = rnd.choice([None, 1.0, 250.0, 9999.5, 0.0])
            checked = app.client.post('/api/upload/review', json={
                'session_id': session_id, 'forecast_adjustments': payload(value)}).get_json()
            response = app.client.post('/api/upload/review/apply', json={
                'session_id': session_id, 'forecast_adjustments': payload(value),
                'approved': checked['preview']['digest'], 'state': opened['review']['state']})
            body = response.get_json()
            assert response.status_code == 200, (seed, step, body)
            assert body['changed'] is (value != model['stored']), (seed, step, value, model['stored'])
            if body['changed']:
                model['stored'] = value
                model['state_version'] += 1
        elif action == 'apply_stale':
            old = [state for state, version in model['opened'] if version < model['state_version']]
            if not old:
                continue
            value = 4242.0
            checked = app.client.post('/api/upload/review', json={
                'session_id': session_id, 'forecast_adjustments': payload(value)}).get_json()
            response = app.client.post('/api/upload/review/apply', json={
                'session_id': session_id, 'forecast_adjustments': payload(value),
                'approved': checked['preview']['digest'], 'state': rnd.choice(old)})
            assert response.status_code == 409, (seed, step, response.get_json())
        elif action == 'edit':
            # Another window changes a plan edit: every check opened before is stale.
            sess()['pending_edits'] = {'01. Demand forecast||M1||||2026-02': {'new_value': float(step)}}
            model['state_version'] += 1
        elif action == 'restart':
            save_sessions_to_disk(app.sessions, session_id, store, lambda s, e: {})
            restored, _active = load_sessions_from_disk(store)
            app.sessions.clear()
            app.sessions.update(restored)
            if model['calculated']:
                sess()['engine'] = build_clean_engine_for_session(sess(), {})

        # The model's invariants, after every step.
        assert stored_value(sess()) == model['stored'], (seed, step, action)
        if model['calculated'] and sess().get('engine') is not None:
            expected = FILE_VALUE if model['stored'] is None else model['stored']
            assert demand(sess()['engine'])['M1']['2026-01'] == expected, (seed, step, action)
