"""Opening the check of an instance that exists, and applying a change to it.

After the upload the planner can open the check again: it is read from the
instance's own files, with its own adjustments and planning month. Changing
something there and applying it gives the instance the new reading, all or
nothing; a calculated instance is calculated again with its plan edits, and an
edit that no longer applies is named (docs/wizard-aanpassingen.md, Controle
openen, FP-11, FP-12).
"""

import json
from pathlib import Path

import pytest

from modules.forecast_adjustments import ADJUSTMENTS_KEY
from tests.test_forecast_upload import (  # noqa: F401 - app is a fixture
    app, calculate, demand, forecast_workbook,
)
from tests.test_routes_master_data import store_env  # noqa: F401 - fixture
from tests.test_upload_check import post, preview

pytestmark = pytest.mark.no_fixture

CORRECTION = {'kind': 'cell', 'row': 2, 'col': 3, 'value': 1000.0, 'reason': 'januari volgens sales',
              'by': 'J. Planner', 'at': '2026-11-21T18:00:00'}


def committed(app, **fields):
    """An instance made the way the page makes one: check, then commit."""
    digest = preview(app, **fields)['digest']
    body = post(app, approved=digest, **fields).get_json()
    assert body['success'] is True, body
    return body['session_id']


def review(app, session_id, **extra):
    response = app.client.post('/api/upload/review', json=dict(session_id=session_id, **extra))
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def apply(app, session_id, opened, adjustments, **extra):
    """Apply `adjustments` (a payload or None) to the instance whose check was `opened`."""
    checked = review(app, session_id, forecast_adjustments=adjustments)
    body = dict(session_id=session_id, forecast_adjustments=adjustments,
                approved=checked['preview']['digest'], state=opened['review']['state'])
    body.update(extra)
    return app.client.post('/api/upload/review/apply', json=body)


def payload(*items):
    audit = {'by': 'J. Planner', 'at': '2026-11-21T18:00:00'}
    return {'version': 1, 'sheet': 'Blad1', 'items': [dict(audit, **item) for item in items]}


def test_the_check_of_an_instance_is_read_from_its_own_files(app):
    session_id = committed(app)
    folder = Path(app.sessions[session_id]['extract_files']['forecast']).parent

    opened = review(app, session_id)

    check = opened['preview']
    assert check['accepted'] is True and check['forecast_adjustments'] is None
    assert [f['filename'] for f in check['files']] == [
        Path(app.sessions[session_id]['extract_files'][role]).name
        for role in ('bom', 'routing', 'stock', 'forecast')]
    assert str(folder) not in json.dumps(check)                 # no local folder in the answer
    assert opened['review'] == {'session_id': session_id, 'name': 'bom_extract.xlsx',
                                'calculated': False, 'state': opened['review']['state']}


def test_looking_and_adjusting_in_the_check_of_an_instance_stores_nothing(app):
    session_id = committed(app)
    before = json.dumps(app.sessions[session_id], default=str, sort_keys=True)
    saves = len(app.save_calls)

    adjusted = review(app, session_id, forecast_adjustments=payload(CORRECTION))

    months = {m['period']: m['total_file'] for m in adjusted['preview']['forecast']['months']}
    assert months['2026-01'] == 1000.0
    assert json.dumps(app.sessions[session_id], default=str, sort_keys=True) == before
    assert len(app.save_calls) == saves


def test_the_check_of_an_instance_reads_with_its_own_adjustments(app):
    session_id = committed(app, forecast_adjustments=json.dumps(payload(CORRECTION)))

    check = review(app, session_id)['preview']

    assert check['forecast_adjustments']['items'][0]['value'] == 1000.0
    assert {m['period']: m['total_file'] for m in check['forecast']['months']}['2026-01'] == 1000.0


def test_applying_to_an_instance_that_was_not_calculated_changes_its_reading_only(app):
    session_id = committed(app)
    opened = review(app, session_id)

    response = apply(app, session_id, opened, payload(CORRECTION))

    body = response.get_json()
    assert response.status_code == 200, body
    assert (body['changed'], body['calculated'], body['skipped_edits']) == (True, False, [])
    stored = app.sessions[session_id]['extract_files'][ADJUSTMENTS_KEY]
    assert stored['items'] == [CORRECTION] and len(stored['file_sha256']) == 64
    assert demand(calculate(app))['M1']['2026-01'] == 1000.0


def test_applying_to_a_calculated_instance_calculates_it_again_and_survives_a_restart(app, tmp_path):
    from ui.engine_rebuild import build_clean_engine_for_session
    from ui.session_store import load_sessions_from_disk, save_sessions_to_disk

    session_id = committed(app)
    assert demand(calculate(app))['M1']['2026-01'] == 100.0
    old_engine = app.sessions[session_id]['engine']
    opened = review(app, session_id)
    assert opened['review']['calculated'] is True

    body = apply(app, session_id, opened, payload(CORRECTION)).get_json()

    assert body['changed'] is True and body['calculated'] is True
    sess = app.sessions[session_id]
    assert sess['engine'] is not old_engine
    live = demand(sess['engine'])
    assert live['M1']['2026-01'] == 1000.0
    store = tmp_path / 'sessions_store.json'
    save_sessions_to_disk(app.sessions, session_id, store, lambda s, e: {})
    restored, active = load_sessions_from_disk(store)
    assert demand(build_clean_engine_for_session(restored[active], {})) == live


def test_removing_every_adjustment_takes_the_instance_back_to_the_file(app):
    session_id = committed(app, forecast_adjustments=json.dumps(payload(CORRECTION)))
    opened = review(app, session_id)

    body = apply(app, session_id, opened, None).get_json()

    assert body['changed'] is True
    assert ADJUSTMENTS_KEY not in app.sessions[session_id]['extract_files']
    assert demand(calculate(app))['M1']['2026-01'] == 100.0


def test_plan_edits_that_no_longer_apply_are_named(app):
    session_id = committed(app)
    calculate(app)
    app.sessions[session_id]['pending_edits'] = {
        '01. Demand forecast||M1||||2026-02': {'new_value': 7.0}}
    app.replay['fn'] = lambda sess, engine: ['01. Demand forecast||M1||||2026-02']
    opened = review(app, session_id)

    body = apply(app, session_id, opened, payload(CORRECTION)).get_json()

    assert body['skipped_edits'] == ['01. Demand forecast||M1||||2026-02']


def test_an_instance_changed_since_its_check_was_opened_is_not_overwritten(app):
    session_id = committed(app)
    opened = review(app, session_id)
    assert apply(app, session_id, opened, payload(CORRECTION)).status_code == 200   # window A
    after_a = json.dumps(app.sessions[session_id]['extract_files'], sort_keys=True)

    other = dict(CORRECTION, value=5.0)
    response = apply(app, session_id, opened, payload(other))                       # window B, stale

    assert response.status_code == 409 and response.get_json()['error_kind'] == 'instance_changed'
    assert json.dumps(app.sessions[session_id]['extract_files'], sort_keys=True) == after_a


def test_a_check_other_than_the_one_approved_is_not_applied(app):
    session_id = committed(app)
    opened = review(app, session_id)

    response = apply(app, session_id, opened, payload(CORRECTION), approved='0' * 64)

    assert response.status_code == 409 and response.get_json()['error_kind'] == 'preview_changed'
    assert ADJUSTMENTS_KEY not in app.sessions[session_id]['extract_files']


def test_an_adjustment_that_does_not_fit_is_refused_and_changes_nothing(app):
    session_id = committed(app)
    opened = review(app, session_id)

    response = apply(app, session_id, opened, payload({'kind': 'ignore_row', 'row': 40}))

    assert response.status_code == 400 and response.get_json()['error_kind'] == 'refused'
    assert ADJUSTMENTS_KEY not in app.sessions[session_id]['extract_files']


def test_a_failure_while_applying_leaves_the_instance_as_it_was(app):
    session_id = committed(app)
    calculate(app)
    sess = app.sessions[session_id]
    engine, files = sess['engine'], dict(sess['extract_files'])
    opened = review(app, session_id)

    def broken(_sess, _engine):
        raise RuntimeError('herhalen mislukt')
    app.replay['fn'] = broken

    response = apply(app, session_id, opened, payload(CORRECTION))

    assert response.status_code == 500 and response.get_json()['error'].startswith('Niets gewijzigd')
    assert sess['engine'] is engine and sess['extract_files'] == files


def test_a_duplicated_instance_keeps_its_own_reading(app):
    session_id = committed(app)
    twin = dict(app.sessions[session_id], id='tweeling')        # shares the extract_files dict
    app.sessions['tweeling'] = twin
    opened = review(app, session_id)

    apply(app, session_id, opened, payload(CORRECTION))

    assert ADJUSTMENTS_KEY in app.sessions[session_id]['extract_files']
    assert ADJUSTMENTS_KEY not in twin['extract_files']


def test_an_instance_from_a_whole_workbook_has_no_check(app):
    app.sessions['werkboek'] = {'id': 'werkboek', 'file_path': 'x.xlsm', 'extract_files': None}

    response = app.client.post('/api/upload/review', json={'session_id': 'werkboek'})

    assert response.status_code == 400 and response.get_json()['error_kind'] == 'no_check'


def test_an_instance_whose_file_is_gone_says_which(app):
    session_id = committed(app)
    Path(app.sessions[session_id]['extract_files']['stock']).unlink()

    response = app.client.post('/api/upload/review', json={'session_id': session_id})

    body = response.get_json()
    assert response.status_code == 400 and body['error_kind'] == 'files_missing'
    assert 'stock (stock_extract.xlsx)' in body['error']


# ---------------------------------------------------------------------------
# Findings of the implementation review of 2026-11-21
# ---------------------------------------------------------------------------

def test_two_applies_of_one_opened_check_cannot_both_go_through(app, monkeypatch):
    """Both requests used to pass the state check before either took the lock;
    the second then overwrote the first."""
    import threading
    import ui.routes.workflow as workflow

    session_id = committed(app)
    opened = review(app, session_id)
    first, second = payload(CORRECTION), payload(dict(CORRECTION, value=5.0))
    approved = {
        id(first): review(app, session_id, forecast_adjustments=first)['preview']['digest'],
        id(second): review(app, session_id, forecast_adjustments=second)['preview']['digest']}
    meet = threading.Barrier(2, timeout=2)
    real = workflow._review_upload

    def slowly(*args, **kwargs):
        try:
            meet.wait()          # both at once, if the lock lets them
        except threading.BrokenBarrierError:
            pass
        return real(*args, **kwargs)
    monkeypatch.setattr(workflow, '_review_upload', slowly)
    answers = []

    def send(body):
        answers.append((app.client.post('/api/upload/review/apply', json={
            'session_id': session_id, 'forecast_adjustments': body, 'approved': approved[id(body)],
            'state': opened['review']['state']}).status_code, body))
    threads = [threading.Thread(target=send, args=(body,)) for body in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert sorted(status for status, _body in answers) == [200, 409]
    # What is stored is all of the one that went through, nothing of the other.
    winner = next(body for status, body in answers if status == 200)
    stored = app.sessions[session_id]['extract_files'][ADJUSTMENTS_KEY]
    assert stored['items'] == winner['items']
    assert demand(calculate(app))['M1']['2026-01'] == winner['items'][0]['value']


def test_a_plan_edit_changed_in_place_by_a_failing_replay_is_restored(app):
    session_id = committed(app)
    calculate(app)
    sess = app.sessions[session_id]
    sess['pending_edits'] = {'01. Demand forecast||M1||||2026-02': {'new_value': 7.0}}
    opened = review(app, session_id)

    def broken(live, _engine):
        live['pending_edits']['01. Demand forecast||M1||||2026-02']['new_value'] = 999.0
        raise RuntimeError('herhalen mislukt')
    app.replay['fn'] = broken

    response = apply(app, session_id, opened, payload(CORRECTION))

    assert response.status_code == 500
    assert sess['pending_edits'] == {'01. Demand forecast||M1||||2026-02': {'new_value': 7.0}}


def test_in_the_check_of_an_instance_the_sheet_stands_still(app):
    """An instance read from Blad1 by itself: answers made on Sheet2 would
    change the sheet it reads, which the check of an instance does not allow."""
    from tests.test_upload_check import OTHER, TABLE
    two = forecast_workbook(app.tmp / 'twee_bladen.xlsx', TABLE, {'Sheet2': OTHER})
    session_id = committed(app, files={'forecast': two})
    opened = review(app, session_id)
    other_sheet = {'version': 1, 'sheet': 'Sheet2', 'items': [dict(CORRECTION)]}

    response = app.client.post('/api/upload/review', json={
        'session_id': session_id, 'forecast_adjustments': other_sheet})
    applied = app.client.post('/api/upload/review/apply', json={
        'session_id': session_id, 'forecast_adjustments': other_sheet, 'approved': 'x' * 64,
        'state': opened['review']['state']})

    assert response.status_code == 400 and 'staat het blad vast' in response.get_json()['error']
    assert applied.status_code == 400
    assert ADJUSTMENTS_KEY not in app.sessions[session_id]['extract_files']


def test_a_unit_question_left_open_refuses_an_apply_too(app):
    """An instance made without a check (an older page, a script) with a
    component in doubt: its check says so, and nothing is applied."""
    from tests.test_upload_check import SUSPECT_BOM, SUSPECT_HEADER, _extract
    bom = _extract(app.tmp / 'bom_kg.xlsx', 'EXP_BOM', SUSPECT_HEADER, SUSPECT_BOM)
    body = post(app, files={'bom': bom}).get_json()           # the upload as it always was
    assert body['success'] is True
    session_id = body['session_id']
    opened = review(app, session_id)
    assert opened['preview']['accepted'] is False

    response = apply(app, session_id, opened, payload(CORRECTION))

    assert response.status_code == 400 and 'eenheid' in response.get_json()['error']
    assert ADJUSTMENTS_KEY not in app.sessions[session_id]['extract_files']


def test_D3_no_adjustments_when_the_sheet_of_the_instance_cannot_be_told(app, monkeypatch):
    import ui.routes.workflow as workflow

    session_id = committed(app)
    monkeypatch.setattr(workflow, '_review_sheet', lambda *_args: None)

    response = app.client.post('/api/upload/review', json={
        'session_id': session_id, 'forecast_adjustments': payload(CORRECTION)})

    assert response.status_code == 400 and 'niet vast te stellen' in response.get_json()['error']
    assert ADJUSTMENTS_KEY not in app.sessions[session_id]['extract_files']
