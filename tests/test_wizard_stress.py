"""Concurrency stress of the upload check, unit decisions and applies to an instance.

Several threads at once, from a fixed seed: checks with adjustments, unit
decisions, opening the check of an instance and applying changes to it. The
server must never answer 500, every apply is either stored (200) or refused
(409, 400), and afterwards the instance reads exactly the adjustments of the
last apply that was stored.
"""

import json
import random
import threading

import pytest

from modules.forecast_adjustments import ADJUSTMENTS_KEY
from tests.test_forecast_upload import app, calculate  # noqa: F401 - app is a fixture
from tests.test_routes_master_data import store_env  # noqa: F401 - fixture
from tests.test_upload_check import post, preview
from tests.test_upload_review import committed

pytestmark = pytest.mark.no_fixture

AUDIT = {'by': 'Stress', 'at': '2026-11-21T21:30:00'}


def payload(value):
    return {'version': 1, 'sheet': 'Blad1', 'items': [
        dict(AUDIT, kind='cell', row=2, col=3, value=float(value), reason=f'stress {value}')]}


def test_checks_decisions_and_applies_at_once_never_fail_and_end_consistent(app, monkeypatch, tmp_path):
    from ui import uom_store
    uom_store.set_store_path(tmp_path / 'uom_overrides.json')
    session_id = committed(app)
    calculate(app)
    stored, answers, errors = [], [], []
    lock = threading.Lock()

    def note(kind, status, body=None):
        with lock:
            answers.append((kind, status))
            if status >= 500:
                errors.append((kind, status, body))

    def applier(seed):
        rnd = random.Random(seed)
        for _ in range(4):
            value = rnd.randint(1, 10_000)
            opened = app.client.post('/api/upload/review', json={'session_id': session_id})
            if opened.status_code != 200:
                note('open', opened.status_code, opened.get_json())
                continue
            checked = app.client.post('/api/upload/review', json={
                'session_id': session_id, 'forecast_adjustments': payload(value)})
            if checked.status_code != 200:
                note('check', checked.status_code, checked.get_json())
                continue
            response = app.client.post('/api/upload/review/apply', json={
                'session_id': session_id, 'forecast_adjustments': payload(value),
                'approved': checked.get_json()['preview']['digest'],
                'state': opened.get_json()['review']['state']})
            note('apply', response.status_code, response.get_json())
            if response.status_code == 200:
                with lock:
                    stored.append(value)

    def checker(seed):
        rnd = random.Random(seed)
        for _ in range(4):
            response = post(app, preview='1', forecast_adjustments=json.dumps(payload(rnd.randint(1, 99))))
            note('preview', response.status_code, response.get_json())

    def decider(seed):
        rnd = random.Random(seed)
        for _ in range(4):
            action = rnd.choice(['convert', 'dismiss', 'clear'])
            decision = {'component': 'M2', 'action': action, 'by': 'Stress', 'at': '2026-11-21T21:30:00'}
            if action == 'convert':
                decision['factor'] = rnd.choice([0.001, 1 / 1200])
            # As the decision route writes (ui/routes/config.py): under the rebuild lock.
            from ui.locks import engine_rebuild_lock
            with engine_rebuild_lock:
                uom_store.record_decisions([decision])
            note('decide', 200)

    threads = ([threading.Thread(target=applier, args=(s,)) for s in (1, 2, 3)]
               + [threading.Thread(target=checker, args=(s,)) for s in (11, 12)]
               + [threading.Thread(target=decider, args=(s,)) for s in (21,)])
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(300)

    assert errors == []
    assert all(status in (200, 400, 409) for kind, status in answers if kind == 'apply')
    assert stored, 'no apply went through at all'
    sess = app.sessions[session_id]
    items = sess['extract_files'][ADJUSTMENTS_KEY]['items']
    assert items[0]['value'] in {float(v) for v in stored}
    # The live engine reads what the instance stores: no apply was half-installed.
    from tests.test_forecast_upload import demand
    assert demand(sess['engine'])['M1']['2026-01'] == items[0]['value']
