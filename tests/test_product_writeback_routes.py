"""Toegevoegde producten naar de bronbestanden schrijven: de routes.

Een echte instantie uit vier bestanden, echte masterdata, echte herbouw. De
toetsen zijn orakels: het plan na het wegschrijven is het plan van ervoor, het
plan na een herstart is het plan van nu, en de bestanden waar de instantie uit
kwam hebben nog dezelfde bytes.
"""

import copy
import hashlib
import io
import threading
import time
import zipfile
from pathlib import Path

import pytest

from modules import product_writeback
from modules.models import LineType
from modules.product_writeback import plan_differences
from tests.test_forecast_upload import app, calculate, upload  # noqa: F401 - app is a fixture
from tests.test_routes_master_data import store_env  # noqa: F401 - fixture
from tests.test_wizard_integratie import real_replay, restarted
from ui import master_store
from ui.volume_change import apply_volume_change

pytestmark = pytest.mark.no_fixture

DF = LineType.DEMAND_FORECAST.value
NEW = '900000001'
PRODUCT = dict(
    material_number=NEW, name='Nieuw product', product_type='bulk', product_family='Testfamilie',
    volumes={'2026-01': 40.0, '2026-02': 55.5, '2026-03': 0.0},
    starting_stock=12.5, safety_stock=7.0,
    bom_as_parent=[{'component': 'M2', 'qty_per': 0.25}],
    routing=[{'work_center': 'PBA01', 'base_quantity': 100.0, 'standard_time': 3.0}],
    sales_price=310.0, default_inventory_value=120.0)


def _sha(path) -> str:
    return hashlib.sha256(Path(str(path)).read_bytes()).hexdigest()


@pytest.fixture
def shop(app):  # noqa: F811
    """De testapp met de productroutes erbij, rond dezelfde sessies, en één
    doorgerekende instantie uit de vier bestanden."""
    from ui.engine_rebuild import (
        build_candidate_engine,
        build_clean_engine_for_session,
        get_session_config_overrides,
    )
    from ui.routes.products import create_products_blueprint

    def get_active():
        session_id = app.get_active_session_id()
        sess = app.sessions.get(session_id) if session_id else None
        return sess, sess.get('engine') if sess else None

    app.sessions_lock = threading.RLock()

    def save_sessions():                                # zoals _save_sessions_to_disk van de app
        with app.sessions_lock:
            app.save_calls.append('products')

    app.app.register_blueprint(create_products_blueprint(
        get_active, {}, lambda: None, save_sessions,
        lambda sess, params=None: build_clean_engine_for_session(sess, {}, params),
        lambda sess, engine, clear_machine_overrides=True: (
            app.install_hook or (lambda s, e: None))(sess, engine),
        lambda sess, engine: (app.replay_hook or real_replay)(sess, engine),
        lambda engine: (app.payload_hook or (lambda built: {}))(engine), lambda engine: {},
        upload_dir=lambda: app.upload_path,
        get_session_config_overrides=lambda sess: get_session_config_overrides(sess, {}),
        build_candidate_engine=lambda sess, files, master, overrides: build_candidate_engine(
            sess, {}, files, master, overrides),
        sessions_lock=app.sessions_lock))
    app.replay_hook = None
    app.payload_hook = None
    app.install_hook = None
    assert upload(app, app.extracts).status_code == 200
    calculate(app)
    app.sid = app.get_active_session_id()
    app.sess = app.sessions[app.sid]
    return app


def add(shop, **changes):
    response = shop.client.post('/api/products/added', json={**PRODUCT, **changes})
    assert response.status_code == 200, response.get_json()
    return shop.sess['engine']


def write_back(shop, approved=None):
    body = {} if approved is None else {'approved': approved}
    return shop.client.post('/api/products/added/write-back', json=body)


def folders(shop):
    return sorted(p.name for p in Path(shop.upload_path).iterdir())


def master_version():
    return master_store.get_current_master_record()['version']


def products_of(shop):
    return [dict(p) for p in shop.sess['added_products']]


# ---------------------------------------------------------------------------
# Voorvertoning
# ---------------------------------------------------------------------------
def test_the_preview_shows_what_would_be_written_and_stores_nothing(shop):
    add(shop)
    files, before_folders, version = dict(shop.sess['extract_files']), folders(shop), master_version()
    response = write_back(shop)
    body = response.get_json()
    assert response.status_code == 200 and body['preview'] is True and body['digest']
    assert body['differences'] == []
    assert [len(body['files'][key]['rows']) for key in ('bom', 'routing', 'stock', 'forecast')] == [
        1, 1, 1, 1]
    assert body['files']['forecast']['rows'][0]['volumes'] == {
        '2026-01': 40.0, '2026-02': 55.5, '2026-03': 0.0}
    assert body['products'] == [{'material_number': NEW, 'name': 'Nieuw product'}]
    assert folders(shop) == before_folders                      # ook geen tussenmap
    assert master_version() == version
    assert shop.sess['extract_files'] == files and len(shop.sess['added_products']) == 1


def test_the_same_preview_twice_gives_the_same_digest(shop):
    add(shop)
    assert write_back(shop).get_json()['digest'] == write_back(shop).get_json()['digest']


# ---------------------------------------------------------------------------
# Doorvoeren
# ---------------------------------------------------------------------------
def test_confirming_moves_the_product_into_files_and_master_and_the_plan_stays(shop):
    before = add(shop)
    written = products_of(shop)
    old_files = dict(shop.sess['extract_files'])
    old_bytes = {key: _sha(old_files[key]) for key in product_writeback.FILE_KEYS}
    version = master_version()

    digest = write_back(shop).get_json()['digest']
    response = write_back(shop, digest)
    body = response.get_json()
    assert response.status_code == 200 and body['success'], body
    after = shop.sess['engine']

    # Hetzelfde plan, nu uit de bestanden.
    assert plan_differences(before, after, written) == []
    assert shop.sess['added_products'] == [] and body['added_products'] == []
    assert after.config_overrides.get('added_products') in (None, [])
    # Een nieuwe map met een volledige set; de oude bestanden zijn niet aangeraakt.
    new_files = shop.sess['extract_files']
    assert Path(new_files['bom']).parent.name == body['folder'] != Path(old_files['bom']).parent.name
    assert all(Path(new_files[key]).is_file() for key in product_writeback.FILE_KEYS)
    assert {key: _sha(old_files[key]) for key in product_writeback.FILE_KEYS} == old_bytes
    assert not [name for name in folders(shop) if name.startswith('_staging_')]
    # De masterdata kent het product, één versie verder.
    record = master_store.get_current_master_record()
    assert record['version'] == version + 1 == body['master_version']
    assert NEW in {m['material_number'] for m in record['master']['materials']}
    assert record['master']['safety_stock'][NEW]['safety_stock'] == 7.0
    # En het product is geen lege huls in de planning uit de bestanden.
    demand = {row.material_number: row.values for row in after.results[DF]}
    assert demand[NEW]['2026-02'] == 55.5


def test_after_a_restart_the_instance_plans_the_same_from_the_new_files(shop, tmp_path):
    add(shop)
    write_back(shop, write_back(shop).get_json()['digest'])
    live = shop.sess['engine']
    sess, engine = restarted(shop, shop.sid, tmp_path / 'herstart')
    assert sess['added_products'] == []
    assert plan_differences(live, engine, []) == []


def test_an_edit_on_the_products_row_survives_the_move(shop):
    add(shop)
    with shop.app.app_context():
        assert apply_volume_change(shop.sess, shop.sess['engine'], DF, NEW, '2026-02',
                                   70.0).get_json()['success']
    old_files = dict(shop.sess['extract_files'])
    response = write_back(shop, write_back(shop).get_json()['digest'])
    assert response.status_code == 200, response.get_json()
    # Het product komt nu uit de bestanden, niet meer uit de overlay.
    assert shop.sess['added_products'] == []
    assert shop.sess['extract_files']['bom'] != old_files['bom']
    demand = {row.material_number: row.values for row in shop.sess['engine'].results[DF]}
    assert demand[NEW]['2026-02'] == 70.0 and demand[NEW]['2026-01'] == 40.0
    assert shop.sess['pending_edits']


def test_edits_that_would_not_land_the_same_way_refuse_the_move(shop):
    """Met bewerkingen speelt de voorvertoning ze na op beide planningen. Vindt een
    bewerking op de nieuwe bestanden geen plaats, dan wordt er niets geschreven."""
    add(shop)
    with shop.app.app_context():
        assert apply_volume_change(shop.sess, shop.sess['engine'], DF, NEW, '2026-02',
                                   70.0).get_json()['success']
    calls = []

    def loses_an_edit_on_the_new_files(sess, engine):
        calls.append(engine)
        if '_staging_' in str((engine.data.extract_files or {}).get('bom')):
            return ['een bewerking die niet meer past']
        return real_replay(sess, engine)

    shop.replay_hook = loses_an_edit_on_the_new_files
    files, version = dict(shop.sess['extract_files']), master_version()
    response = write_back(shop)
    assert len(calls) == 2
    assert response.status_code == 409
    assert any('bewerking' in line for line in response.get_json()['differences'])
    assert shop.sess['extract_files'] == files and master_version() == version
    assert len(shop.sess['pending_edits']) == 1           # de sessie zelf is niet aangeraakt


def test_writing_again_has_nothing_left_to_write(shop):
    add(shop)
    write_back(shop, write_back(shop).get_json()['digest'])
    again = write_back(shop)
    assert again.status_code == 400 and 'geen toegevoegde producten' in again.get_json()['error']
    # Het nummer is nu van het bronbestand: opnieuw toevoegen wordt geweigerd.
    refused = shop.client.post('/api/products/added', json=PRODUCT)
    assert refused.status_code == 400 and 'bestaat al' in refused.get_json()['error']


# ---------------------------------------------------------------------------
# Weigeren zonder iets te veranderen
# ---------------------------------------------------------------------------
def _nothing_changed(shop, files, version, products):
    assert shop.sess['extract_files'] == files
    assert products_of(shop) == products
    assert master_version() == version
    assert not [name for name in folders(shop) if name.startswith('_staging_')]
    assert len([name for name in folders(shop) if name.startswith('upload_')]) == 1


def test_a_stale_confirmation_writes_nothing(shop):
    add(shop)
    files, version, products = dict(shop.sess['extract_files']), master_version(), products_of(shop)
    digest = write_back(shop).get_json()['digest']
    assert write_back(shop, 'x' * 64).status_code == 409
    _nothing_changed(shop, files, version, products)
    # De producten veranderen na de voorvertoning: de oude vingerafdruk geldt niet meer.
    add(shop, safety_stock=9.0)
    stale = write_back(shop, digest)
    assert stale.status_code == 409 and stale.get_json()['changed'] is True
    assert stale.get_json()['digest'] != digest
    _nothing_changed(shop, files, version, products_of(shop))


def test_a_plan_that_would_differ_is_refused_with_the_differences(shop, monkeypatch):
    add(shop)
    files, version, products = dict(shop.sess['extract_files']), master_version(), products_of(shop)
    real = product_writeback.master_with_products

    def forgets_the_safety_stock(master, items):
        candidate = real(master, items)
        candidate['safety_stock'][NEW]['safety_stock'] = 0.0
        return candidate

    monkeypatch.setattr(product_writeback, 'master_with_products', forgets_the_safety_stock)
    response = write_back(shop)
    body = response.get_json()
    assert response.status_code == 409 and body['differences']
    assert any(NEW in line for line in body['differences'])
    _nothing_changed(shop, files, version, products)


def test_a_master_that_changed_meanwhile_removes_the_new_folder(shop, monkeypatch):
    add(shop)
    files, version, products = dict(shop.sess['extract_files']), master_version(), products_of(shop)
    digest = write_back(shop).get_json()['digest']
    import ui.routes.master_data as master_routes
    monkeypatch.setattr(master_routes, '_save_with_version_check', lambda *a, **k: None)
    assert write_back(shop, digest).status_code == 409
    _nothing_changed(shop, files, version, products)


def test_a_rebuild_that_fails_after_the_master_was_saved_leaves_a_working_instance(shop, monkeypatch):
    """Het ergste moment: de masterdata kent het product al, de instantie is nog
    niet omgezet. Ze houdt haar oude bestanden en de overlay, en rekent verder."""
    add(shop)
    files, products = dict(shop.sess['extract_files']), products_of(shop)
    digest = write_back(shop).get_json()['digest']
    import ui.routes.products as product_routes
    # Maak het nieuwe forecastbestand onleesbaar zodra de toets voorbij is.
    original = product_routes.os.replace

    def replace_and_break(source, target):
        original(source, target)
        if Path(target).is_dir():           # de nieuwe map, niet het opslaan van de masterdata
            (Path(target) / Path(files['forecast']).name).write_bytes(b'geen excel')

    monkeypatch.setattr(product_routes.os, 'replace', replace_and_break)
    response = write_back(shop, digest)
    assert response.status_code == 400
    assert shop.sess['extract_files'] == files and products_of(shop) == products
    # De masterdata heeft het product; de instantie bouwt toch nog (overlay geldt).
    assert NEW in {m['material_number']
                   for m in master_store.get_current_master_record()['master']['materials']}
    from ui.engine_rebuild import build_clean_engine_for_session
    assert NEW in build_clean_engine_for_session(shop.sess, {}).data.materials


def test_a_rebuild_that_fails_late_puts_the_whole_instance_back(shop):
    """Mislukt het opnieuw opbouwen pas na het installeren en het naspelen van de
    bewerkingen, dan staat de instantie daarna precies zoals ervoor: dezelfde
    engine en elke sleutel van de sessie zoals ze was (bestanden, bewerkingen,
    producten, de basisstand voor Reset, de machinegeschiedenis)."""
    add(shop)
    with shop.app.app_context():
        assert apply_volume_change(shop.sess, shop.sess['engine'], DF, NEW, '2026-02',
                                   70.0).get_json()['success']
    shop.sess['reset_baseline'] = {'van': 'de engine van nu'}
    shop.sess['machine_undo'] = [{'machine': 'PBA01', 'oud': 0.8}]
    engine_before = shop.sess['engine']
    before = {key: copy.deepcopy(value) for key, value in shop.sess.items() if key != 'engine'}
    digest = write_back(shop).get_json()['digest']
    calls, saves_before_failure = [], []

    def installs_like_the_real_one(sess, engine):
        # Wat install_clean_engine_baseline in de sessie verandert.
        sess['reset_baseline'] = {'van': 'de nieuwe engine'}
        sess['machine_undo'], sess['machine_redo'] = [], []
        sess['inventory_overrides'], sess['capacity_overrides'] = {}, {}
        # Intussen, in een ander venster: een andere naam (die route rekent niet).
        sess['custom_name'] = 'Hernoemd in een ander venster'

    def breaks_after_the_rebuild(engine):
        calls.append(engine)
        saves_before_failure.append(len(shop.save_calls))
        raise RuntimeError('verbinding weg')

    shop.install_hook = installs_like_the_real_one
    shop.payload_hook = breaks_after_the_rebuild
    response = write_back(shop, digest)
    assert response.status_code == 400 and calls and calls[0] is not engine_before
    assert shop.sess['engine'] is engine_before
    after = copy.deepcopy({key: value for key, value in shop.sess.items() if key != 'engine'})
    # De naam van het andere venster blijft; het spoor zegt wat er half gebeurde.
    assert after.pop('custom_name') == 'Hernoemd in een ander venster'
    before.pop('custom_name', None)
    trail = after['metadata'].pop('write_back_not_converted')
    assert [entry['digest'] for entry in trail] == [digest] and trail[0]['error']
    saved = after['metadata'].pop('write_back_master_saved')         # vastgelegd vóór de herbouw
    assert [entry['digest'] for entry in saved] == [digest]
    assert after == before
    assert len([name for name in folders(shop) if name.startswith('upload_')]) == 1
    # Bewaard na het terugzetten.
    assert len(shop.save_calls) > saves_before_failure[0]
    outcome = shop.client.get('/api/products/added/write-back/outcome',
                              query_string={'digest': digest, 'session_id': shop.sid}).get_json()
    assert (outcome['known'], outcome['written'], outcome['master_saved']) == (True, False, True)
    # De masterdata kent het product al; opnieuw schrijven maakt het af.
    shop.install_hook = None
    shop.payload_hook = None
    again = write_back(shop, write_back(shop).get_json()['digest'])
    assert again.status_code == 200 and shop.sess['added_products'] == []


def test_a_confirmation_for_another_instance_than_the_open_one_is_refused(shop):
    add(shop)
    preview = write_back(shop).get_json()
    assert preview['session_id'] == shop.sid
    files, version = dict(shop.sess['extract_files']), master_version()
    refused = shop.client.post('/api/products/added/write-back',
                               json={'approved': preview['digest'], 'session_id': 'een-andere'})
    assert refused.status_code == 409 and refused.get_json()['session_changed'] is True
    assert shop.sess['extract_files'] == files and master_version() == version
    done = shop.client.post('/api/products/added/write-back',
                            json={'approved': preview['digest'], 'session_id': shop.sid}).get_json()
    assert done['success'] and done['active'] is True and done['session_id'] == shop.sid


def test_choosing_the_forecast_sheet_after_the_preview_needs_a_new_preview(shop):
    add(shop)
    digest = write_back(shop).get_json()['digest']
    shop.sess['extract_files'] = {**shop.sess['extract_files'], 'forecast_sheet': 'Blad1'}
    stale = write_back(shop, digest)
    assert stale.status_code == 409 and stale.get_json()['changed'] is True


def _change_the_master_elsewhere(**safety):
    """Een wijziging in de masterdata vanuit een ander venster: de planning in
    het geheugen van deze instantie wordt niet opnieuw opgebouwd."""
    from ui.routes.master_data import _save_with_version_check
    record = master_store.get_current_master_record()
    candidate = copy.deepcopy(record['master'])
    for number, value in safety.items():
        entry = dict(candidate['safety_stock'].get(number) or {'material_number': number, 'lot_size': 0.0})
        entry['safety_stock'] = value
        candidate['safety_stock'][number] = entry
    assert _save_with_version_check(record, candidate, edited=True) is not None


def test_a_plan_on_screen_from_before_a_master_change_is_not_written(shop):
    """De preview belooft dat de planning niet verandert. Is de planning op het
    scherm van vóór een wijziging in de masterdata, dan zou het doorvoeren haar
    toch veranderen: eerst opnieuw doorrekenen."""
    add(shop)
    _change_the_master_elsewhere(M2=999.0)
    files, version, products = dict(shop.sess['extract_files']), master_version(), products_of(shop)
    response = write_back(shop)
    body = response.get_json()
    assert response.status_code == 409 and body['stale'] is True
    assert 'opnieuw door' in body['error'] and body['differences']
    assert shop.sess['extract_files'] == files and master_version() == version
    assert products_of(shop) == products
    # Na het opnieuw doorrekenen (hier: het product opnieuw opslaan) gaat het wel.
    add(shop)
    assert write_back(shop).status_code == 200


def test_a_rebuild_that_differs_from_the_checked_plan_is_put_back(shop, monkeypatch):
    """Het doorvoeren rekent de instantie opnieuw uit de nieuwe bestanden. Leest
    dat iets anders dan wat getoetst is (hier: een stockbestand dat tussen de
    toets en het doorvoeren verandert), dan gaat alles terug."""
    import openpyxl
    add(shop)
    files, products = dict(shop.sess['extract_files']), products_of(shop)
    engine_before = shop.sess['engine']
    digest = write_back(shop).get_json()['digest']
    import ui.routes.products as product_routes
    original = product_routes.os.replace

    def replace_and_change_the_stock(source, target):
        original(source, target)
        if Path(target).is_dir():
            stock = Path(target) / Path(files['stock']).name
            wb = openpyxl.load_workbook(stock)
            ws = wb['SAPUI5 Export']
            ws.cell(row=2, column=3, value=51.0)          # M1: 50 wordt 51
            ws.cell(row=2, column=5, value=51.0)
            wb.save(stock)

    monkeypatch.setattr(product_routes.os, 'replace', replace_and_change_the_stock)
    response = write_back(shop, digest)
    assert response.status_code == 400 and 'wijkt af van de controle' in response.get_json()['error']
    assert shop.sess['engine'] is engine_before
    assert shop.sess['extract_files'] == files and products_of(shop) == products
    assert len([name for name in folders(shop) if name.startswith('upload_')]) == 1


class _SignalsBeforeWaiting:
    """De vergrendeling van de routes, met een seintje zodra een verzoek uit de
    genoemde thread erop gaat wachten: een toets wacht op dat moment, niet op
    een vaste tijd."""

    def __init__(self, lock, thread_name):
        self.lock, self.thread_name = lock, thread_name
        self.waiting = threading.Event()

    def __enter__(self):
        if threading.current_thread().name == self.thread_name:
            self.waiting.set()
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


def test_the_open_instance_is_read_after_waiting_for_the_lock(shop, monkeypatch):
    """Een bevestiging die op de vergrendeling wacht terwijl een ander venster een
    andere instantie opent, schrijft niets."""
    import ui.routes.products as product_routes
    from ui.locks import engine_rebuild_lock
    add(shop)
    preview = write_back(shop).get_json()
    other = {'id': 'andere', 'engine': shop.sess['engine'], 'added_products': [],
             'parameters': dict(shop.sess['parameters'])}
    files, version = dict(shop.sess['extract_files']), master_version()
    signal = _SignalsBeforeWaiting(engine_rebuild_lock, 'bevestiging')
    monkeypatch.setattr(product_routes, 'engine_rebuild_lock', signal)
    result = {}
    engine_rebuild_lock.acquire()
    try:
        worker = threading.Thread(name='bevestiging', target=lambda: result.setdefault(
            'response', shop.client.post('/api/products/added/write-back', json={
                'approved': preview['digest'], 'session_id': shop.sid})))
        worker.start()
        assert signal.waiting.wait(60)              # het verzoek gaat nu op de vergrendeling wachten
        shop.sessions['andere'] = other
        shop.set_active_session_id('andere')
    finally:
        engine_rebuild_lock.release()
    worker.join(120)
    response = result['response']
    assert response.status_code == 409 and response.get_json()['session_changed'] is True
    assert shop.sess['extract_files'] == files and master_version() == version


def test_a_lost_answer_can_be_asked_after(shop):
    add(shop)
    preview = write_back(shop).get_json()
    before = shop.client.get('/api/products/added/write-back/outcome',
                             query_string={'digest': preview['digest'], 'session_id': shop.sid}).get_json()
    assert before == {'known': True, 'written': False, 'master_saved': False, 'session_id': shop.sid}
    assert write_back(shop, preview['digest']).status_code == 200
    after = shop.client.get('/api/products/added/write-back/outcome',
                            query_string={'digest': preview['digest'], 'session_id': shop.sid}).get_json()
    assert after['known'] is True and after['written'] is True and after['master_saved'] is True
    other = shop.client.get('/api/products/added/write-back/outcome',
                            query_string={'digest': preview['digest'], 'session_id': 'een-andere'}).get_json()
    assert other['known'] is False


def test_an_instance_from_one_workbook_is_refused(shop):
    add(shop)
    shop.sess['extract_files'] = None
    response = write_back(shop)
    assert response.status_code == 400 and 'één werkboek' in response.get_json()['error']
    assert shop.client.get('/api/products/source-files').status_code == 400


def test_without_products_there_is_nothing_to_write(shop):
    response = write_back(shop)
    assert response.status_code == 400 and 'geen toegevoegde producten' in response.get_json()['error']


# ---------------------------------------------------------------------------
# Andere instanties, en de bestanden zelf
# ---------------------------------------------------------------------------
def test_a_duplicate_keeps_its_files_and_its_overlay_and_still_rebuilds(shop):
    """Een gedupliceerde instantie deelt de bestanden en heeft de producten nog
    als overlay. Na het wegschrijven staat het product ook in de masterdata; de
    duplicaat moet blijven rekenen, uit de oude bestanden."""
    from ui.engine_rebuild import build_clean_engine_for_session
    before = add(shop)
    shared = shop.sess['extract_files']
    twin = {'id': 'twin', 'parameters': dict(shop.sess['parameters']),
            'extract_files': shared, 'added_products': products_of(shop),
            'file_path': shop.sess.get('file_path')}
    written = products_of(shop)
    write_back(shop, write_back(shop).get_json()['digest'])
    assert twin['extract_files'] is shared and shop.sess['extract_files'] is not shared
    assert set(shared) == set(product_writeback.FILE_KEYS)       # de gedeelde dict is niet gewijzigd
    rebuilt = build_clean_engine_for_session(twin, {})
    assert plan_differences(before, rebuilt, []) == []
    assert plan_differences(rebuilt, shop.sess['engine'], written) == []


def test_the_download_gives_the_four_files_the_instance_reads(shop):
    add(shop)
    before = shop.client.get('/api/products/source-files')
    assert before.status_code == 200
    names = sorted(Path(shop.sess['extract_files'][key]).name for key in product_writeback.FILE_KEYS)
    assert sorted(zipfile.ZipFile(io.BytesIO(before.data)).namelist()) == names
    write_back(shop, write_back(shop).get_json()['digest'])
    after = zipfile.ZipFile(io.BytesIO(shop.client.get('/api/products/source-files').data))
    for key in product_writeback.FILE_KEYS:
        path = Path(shop.sess['extract_files'][key])
        assert hashlib.sha256(after.read(path.name)).hexdigest() == _sha(path)
    import openpyxl
    stock = openpyxl.load_workbook(io.BytesIO(after.read(Path(shop.sess['extract_files']['stock']).name)))
    assert [row[0].value for row in stock['SAPUI5 Export'].iter_rows(min_row=2)][-1] == NEW


def test_what_the_planner_saw_is_not_shown_again(shop):
    add(shop)
    write_back(shop, write_back(shop).get_json()['digest'])
    engine = shop.sess['engine']
    acknowledged = shop.sess['metadata']['acknowledged']
    assert acknowledged['load_warnings'] == [[w['source'], w['message']]
                                             for w in engine.data.load_warnings]
    record = shop.sess['metadata']['written_products'][-1]
    assert [p['material_number'] for p in record['products']] == [NEW]
    assert record['folder'] == Path(shop.sess['extract_files']['bom']).parent.name
    assert write_back(shop).status_code == 400


# ---------------------------------------------------------------------------
# Welk venster, welke instantie (review-ronde 4)
# ---------------------------------------------------------------------------
def test_a_preview_for_another_instance_than_the_open_one_is_refused(shop):
    """Ook de voorvertoning noemt de instantie die het venster toont. Heeft een
    ander venster intussen een andere geopend, dan komt er geen voorvertoning:
    de bevestiging zou anders die andere instantie beschrijven."""
    add(shop)
    refused = shop.client.post('/api/products/added/write-back', json={'session_id': 'een-andere'})
    body = refused.get_json()
    assert refused.status_code == 409 and body['session_changed'] is True
    assert 'digest' not in body
    shown = shop.client.post('/api/products/added/write-back', json={'session_id': shop.sid})
    assert shown.status_code == 200 and shown.get_json()['session_id'] == shop.sid


def test_the_download_names_the_instance_and_waits_for_a_running_write_back(shop, monkeypatch):
    """De download is van de instantie die het venster toont en wacht op een
    schrijven dat nog loopt. Mislukt dat, dan krijgt ze de bestanden van de
    teruggezette instantie, niet de set die net is weggegooid."""
    import ui.routes.products as product_routes
    from ui.locks import engine_rebuild_lock
    add(shop)
    wrong = shop.client.get('/api/products/source-files', query_string={'session_id': 'een-andere'})
    assert wrong.status_code == 409 and wrong.get_json()['session_changed'] is True
    old = {key: _sha(shop.sess['extract_files'][key]) for key in product_writeback.FILE_KEYS}
    names = {key: Path(shop.sess['extract_files'][key]).name for key in product_writeback.FILE_KEYS}
    digest = write_back(shop).get_json()['digest']
    signal = _SignalsBeforeWaiting(engine_rebuild_lock, 'download')
    monkeypatch.setattr(product_routes, 'engine_rebuild_lock', signal)
    result = {}
    downloader = threading.Thread(name='download', target=lambda: result.setdefault(
        'response', shop.client.get('/api/products/source-files',
                                    query_string={'session_id': shop.sid})))

    def downloads_during_the_rebuild_then_fails(engine):
        downloader.start()
        # De download wacht nu op de vergrendeling (of is, zonder, al klaar).
        while not signal.waiting.is_set() and downloader.is_alive():
            time.sleep(0.01)
        raise RuntimeError('verbinding weg')

    shop.payload_hook = downloads_during_the_rebuild_then_fails
    assert write_back(shop, digest).status_code == 400
    downloader.join(120)
    response = result['response']
    assert response.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(response.data))
    assert {key: hashlib.sha256(archive.read(names[key])).hexdigest()
            for key in product_writeback.FILE_KEYS} == old


def _underway(product_routes, digest, step):
    with product_routes._CONFIRMATIONS_CHANGED:
        count = product_routes._CONFIRMATIONS.get(digest, 0) + step
        if count:
            product_routes._CONFIRMATIONS[digest] = count
        else:
            product_routes._CONFIRMATIONS.pop(digest, None)
        product_routes._CONFIRMATIONS_CHANGED.notify_all()


def test_the_question_after_a_lost_answer_waits_for_a_confirmation_underway(shop):
    """Een bevestiging die binnen is maar nog wacht: de navraag wacht op haar
    uitkomst. Wie het eerst door de vergrendeling mag, ligt niet vast; zonder
    dit kon de navraag 'niets geschreven' zeggen vlak voordat het gebeurde."""
    import ui.routes.products as product_routes
    add(shop)
    digest = write_back(shop).get_json()['digest']
    _underway(product_routes, digest, +1)        # zoals de route zodra de bevestiging binnen is
    result = {}
    asker = threading.Thread(target=lambda: result.setdefault('answer', shop.client.get(
        '/api/products/added/write-back/outcome',
        query_string={'digest': digest, 'session_id': shop.sid}).get_json()))
    try:
        asker.start()
        asker.join(0.5)
        assert asker.is_alive()                              # de navraag wacht
        assert write_back(shop, digest).status_code == 200   # de bevestiging zelf
        assert asker.is_alive()                              # nog altijd: één is nog onderweg
    finally:
        _underway(product_routes, digest, -1)
    asker.join(60)
    assert result['answer'] == {'known': True, 'written': True, 'master_saved': True,
                                'session_id': shop.sid}


def test_a_confirmation_is_underway_while_it_waits_for_the_lock(shop):
    import ui.routes.products as product_routes
    from ui.locks import engine_rebuild_lock
    add(shop)
    digest = write_back(shop).get_json()['digest']
    result = {}
    engine_rebuild_lock.acquire()
    try:
        worker = threading.Thread(target=lambda: result.setdefault('response', shop.client.post(
            '/api/products/added/write-back', json={'approved': digest, 'session_id': shop.sid})))
        worker.start()
        deadline = time.time() + 60
        while digest not in product_routes._CONFIRMATIONS and time.time() < deadline:
            time.sleep(0.01)
        assert digest in product_routes._CONFIRMATIONS
    finally:
        engine_rebuild_lock.release()
    worker.join(120)
    assert result['response'].status_code == 200
    assert digest not in product_routes._CONFIRMATIONS


def test_the_preview_says_what_changes_for_a_product_already_in_the_master(shop):
    """Staat het product al in de masterdata (hier met een andere
    veiligheidsvoorraad, vanuit een andere instantie), dan noemt de voorvertoning
    per veld wat er daar verandert: dat geldt ook voor andere instanties."""
    from modules.product_overlay import validate_added_product
    from ui.routes.master_data import _save_with_version_check
    add(shop)
    record = master_store.get_current_master_record()
    elsewhere = validate_added_product({**PRODUCT, 'safety_stock': 99.0})
    candidate = product_writeback.master_with_products(record['master'], [elsewhere])
    assert _save_with_version_check(record, candidate, edited=True) is not None
    add(shop)                                    # opnieuw doorrekenen met de masterdata van nu
    response = write_back(shop)
    body = response.get_json()
    assert response.status_code == 200, body
    assert body['in_master'] == [NEW]
    assert body['master_changes'] == [f'{NEW}: veiligheidsvoorraad 99 → 7']


# ---------------------------------------------------------------------------
# Vervolgronde: bewaren, navraag
# ---------------------------------------------------------------------------
def test_no_other_request_saves_the_halfway_state(shop):
    """Een ander verzoek dat de sessies bewaart terwijl het doorvoeren loopt (een
    naam, een opmerking), wacht tot de instantie omgezet of teruggezet is. Zo
    komt de tussenstand (de nieuwe map, die bij een mislukking weggaat, zonder de
    producten) nooit op schijf."""
    add(shop)
    files, products = dict(shop.sess['extract_files']), products_of(shop)
    digest = write_back(shop).get_json()['digest']
    seen, about_to_save = {}, threading.Event()

    def autosave():                                     # zoals _save_sessions_to_disk van de app
        about_to_save.set()
        with shop.sessions_lock:
            seen['files'] = dict(shop.sess['extract_files'])
            seen['products'] = products_of(shop)

    saver = threading.Thread(target=autosave)

    def saves_elsewhere_then_fails(engine):
        saver.start()
        assert about_to_save.wait(10)
        saver.join(0.3)                                 # zonder slot is het bewaren nu gebeurd
        raise RuntimeError('verbinding weg')

    shop.payload_hook = saves_elsewhere_then_fails
    assert write_back(shop, digest).status_code == 400
    saver.join(60)
    assert seen == {'files': files, 'products': products}


def test_the_question_gives_up_without_waiting_for_the_lock(shop, monkeypatch):
    """Loopt een bevestiging na de wachttijd nog, dan is de uitkomst onbekend; de
    navraag wacht dan niet ook nog op de vergrendeling die die bevestiging heeft."""
    import ui.routes.products as product_routes
    from ui.locks import engine_rebuild_lock
    add(shop)
    digest = write_back(shop).get_json()['digest']
    monkeypatch.setattr(product_routes, '_OUTCOME_WAIT_SECONDS', 0.2)
    _underway(product_routes, digest, +1)
    result = {}
    engine_rebuild_lock.acquire()
    try:
        asker = threading.Thread(target=lambda: result.setdefault('answer', shop.client.get(
            '/api/products/added/write-back/outcome',
            query_string={'digest': digest, 'session_id': shop.sid}).get_json()))
        asker.start()
        asker.join(30)
        assert not asker.is_alive()
    finally:
        engine_rebuild_lock.release()
        _underway(product_routes, digest, -1)
    assert result['answer']['known'] is False and result['answer']['pending'] is True


def test_the_question_gives_up_on_the_lock_also_without_a_confirmation_underway(shop, monkeypatch):
    """Houdt een herberekening van een ander venster de vergrendeling vast en is er
    geen bevestiging met deze vingerafdruk onderweg, dan wacht de navraag ook niet
    langer dan haar termijn: onbekend, in plaats van onbeperkt wachten."""
    import ui.routes.products as product_routes
    from ui.locks import engine_rebuild_lock
    add(shop)
    digest = write_back(shop).get_json()['digest']
    monkeypatch.setattr(product_routes, '_OUTCOME_WAIT_SECONDS', 0.2)
    result = {}
    engine_rebuild_lock.acquire()
    try:
        asker = threading.Thread(target=lambda: result.setdefault('answer', shop.client.get(
            '/api/products/added/write-back/outcome',
            query_string={'digest': digest, 'session_id': shop.sid}).get_json()))
        asker.start()
        asker.join(10)
        still_waiting = asker.is_alive()
    finally:
        engine_rebuild_lock.release()
    asker.join(30)
    assert not still_waiting
    assert result['answer']['known'] is False and result['answer']['pending'] is True


class _WatchedSession(dict):
    """Een sessie die noteert wie een van de bewaarde sleutels toewijst of
    verwijdert zolang ze 'scherp' staat."""

    def __init__(self, *args, keys=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.keys, self.armed, self.touched = set(keys), False, []

    def _note(self, key):
        if self.armed and key in self.keys:
            self.touched.append(key)

    def __setitem__(self, key, value):
        self._note(key)
        super().__setitem__(key, value)

    def __delitem__(self, key):
        self._note(key)
        super().__delitem__(key)

    def pop(self, key, *default):
        self._note(key)
        return super().pop(key, *default)

    def clear(self):
        for key in list(self):
            self._note(key)
        super().clear()

    def update(self, *args, **kwargs):
        for key in dict(*args, **kwargs):
            self._note(key)
        super().update(*args, **kwargs)

    def setdefault(self, key, default=None):
        if key not in self:
            self._note(key)
        return super().setdefault(key, default)


def test_putting_the_instance_back_never_assigns_what_another_window_may_change(shop):
    """Het terugzetten na een mislukte herbouw raakt de naam, de opmerkingen en de
    materiaalgroepen niet aan: geen toewijzing, geen verwijdering, ook niet even.
    Een hernoemen dat tijdens het terugzetten binnenkomt (en dan op de
    sessievergrendeling wacht om te bewaren), gaat zo niet verloren."""
    import ui.routes.products as product_routes
    add(shop)
    shop.sess['custom_name'] = 'Voor'
    watched = _WatchedSession(shop.sess, keys=product_routes._KEPT_ON_ROLLBACK)
    shop.sessions[shop.sid] = watched
    shop.sess = watched
    digest = write_back(shop).get_json()['digest']

    def breaks_after_the_rebuild(engine):
        watched.armed = True                       # vanaf hier: het terugzetten
        raise RuntimeError('verbinding weg')

    shop.payload_hook = breaks_after_the_rebuild
    try:
        response = write_back(shop, digest)
    finally:
        shop.payload_hook = None
        watched.armed = False
    assert response.status_code == 400
    assert watched.touched == []
    assert watched['custom_name'] == 'Voor'
    trail = watched['metadata']['write_back_not_converted']
    assert [entry['digest'] for entry in trail] == [digest]


class _FirstCheckAddsAName:
    """De bewaarde sleutels, waarbij de eerste vraag 'hoort deze sleutel erbij?'
    de instantie haar eerste naam geeft: een ander venster dat precies tijdens
    het terugzetten hernoemt."""

    def __init__(self, keys, session):
        self.keys, self.session, self.added = tuple(keys), session, False

    def __contains__(self, key):
        if not self.added:
            self.added = True
            self.session['custom_name'] = 'Eerste naam uit een ander venster'
        return key in self.keys

    def __iter__(self):
        return iter(self.keys)


def test_a_first_name_added_while_the_rollback_collects_keys_does_not_abort_it(shop, monkeypatch):
    """Een ander venster geeft de instantie haar eerste naam precies terwijl het
    terugzetten de sleutels van de sessie doorloopt. Liep dat in Python over de
    sessie zelf, dan brak het af ('dictionary changed size') en bleef de
    instantie half omgezet: nieuwe bestanden, lege overlay. Nu staan de sleutels
    al vast voor de eerste vraag; de naam blijft."""
    import ui.routes.products as product_routes
    add(shop)
    shop.sess.pop('custom_name', None)
    files_before = dict(shop.sess['extract_files'])
    digest = write_back(shop).get_json()['digest']
    kept = _FirstCheckAddsAName(product_routes._KEPT_ON_ROLLBACK, shop.sess)

    def breaks_after_the_rebuild(engine):
        monkeypatch.setattr(product_routes, '_KEPT_ON_ROLLBACK', kept)   # vanaf hier: terugzetten
        raise RuntimeError('verbinding weg')

    shop.payload_hook = breaks_after_the_rebuild
    try:
        response = write_back(shop, digest)
    finally:
        shop.payload_hook = None
    assert kept.added
    assert response.status_code == 400
    assert shop.sess['extract_files'] == files_before          # teruggezet, niet half omgezet
    assert shop.sess['added_products'] and shop.sess['added_products'][0]['material_number'] == NEW
    assert shop.sess['custom_name'] == 'Eerste naam uit een ander venster'


def test_putting_back_restores_a_vanished_kept_key_and_drops_a_new_plain_one(shop):
    """Wat het terugzetten doet met sleutels die tijdens de poging verschenen of
    verdwenen: een bewaarde sleutel die verdween, komt terug uit de
    momentopname; een bewaarde sleutel die erbij kwam, blijft; een gewone
    sleutel die erbij kwam, gaat weg."""
    add(shop)
    shop.sess['comments'] = {'een': 'opmerking'}
    shop.sess.pop('active_material_group', None)
    digest = write_back(shop).get_json()['digest']

    def changes_keys_then_breaks(engine):
        shop.sess.pop('comments', None)
        shop.sess['active_material_group'] = 'groep uit een ander venster'
        shop.sess['tijdelijk'] = 'van de poging'
        raise RuntimeError('verbinding weg')

    shop.payload_hook = changes_keys_then_breaks
    try:
        response = write_back(shop, digest)
    finally:
        shop.payload_hook = None
    assert response.status_code == 400
    assert shop.sess['comments'] == {'een': 'opmerking'}
    assert shop.sess['active_material_group'] == 'groep uit een ander venster'
    assert 'tijdelijk' not in shop.sess


class _ItemsBreakOnce(dict):
    """Een sessie waarvan het doorlopen één keer mislukt zodra ze scherp staat:
    een onverwachte fout ná het bewaren van de masterdata."""
    armed = False

    def items(self):
        if self.armed:
            self.armed = False
            raise RuntimeError('dictionary changed size during iteration')
        return super().items()


def test_a_failure_right_after_the_master_was_saved_is_known_as_master_saved(shop, monkeypatch):
    """Gaat er ná het bewaren van de masterdata iets onverwachts mis (buiten de
    herbouw om), dan zegt de navraag 'masterdata bewaard, niet omgezet', niet
    'er is niets geschreven'."""
    import ui.master_mirror as master_mirror
    add(shop)
    session = _ItemsBreakOnce(shop.sess)
    shop.sessions[shop.sid] = session
    shop.sess = session
    digest = write_back(shop).get_json()['digest']
    version = master_version()

    def arms_the_session():
        session.armed = True
        return {}

    monkeypatch.setattr(master_mirror, 'refresh_mirror', arms_the_session)
    with pytest.raises(RuntimeError):
        shop.client.post('/api/products/added/write-back',
                         json={'approved': digest, 'session_id': shop.sid})
    assert master_version() > version                              # de masterdata is bewaard
    outcome = shop.client.get('/api/products/added/write-back/outcome',
                              query_string={'digest': digest, 'session_id': shop.sid}).get_json()
    assert (outcome['known'], outcome['written'], outcome['master_saved']) == (True, False, True)


def test_a_mirror_that_cannot_be_refreshed_does_not_stop_the_write(shop, monkeypatch):
    """De Excel-kopie van de masterdata is een gemak: lukt het bijwerken ervan
    niet, dan gaat het schrijven gewoon door."""
    import ui.master_mirror as master_mirror
    add(shop)
    digest = write_back(shop).get_json()['digest']

    def breaks():
        raise OSError('het werkboek is open')

    monkeypatch.setattr(master_mirror, 'refresh_mirror', breaks)
    response = write_back(shop, digest)
    assert response.status_code == 200 and shop.sess['added_products'] == []


class _ArrivesWhileTheQuestionWaits:
    """De vergrendeling, waarbij precies als de navraag haar krijgt een bevestiging
    binnenkomt (een verzoek dat onderweg vertraagd was) die even later klaar is."""

    def __init__(self, lock, routes, digest):
        self.lock, self.routes, self.digest = lock, routes, digest
        self.arrived = False
        self.done = threading.Event()

    def _arrive(self):
        if threading.current_thread().name == 'navraag' and not self.arrived:
            self.arrived = True
            _underway(self.routes, self.digest, +1)

            def finishes():
                time.sleep(0.3)
                self.done.set()
                _underway(self.routes, self.digest, -1)

            threading.Thread(target=finishes).start()

    def acquire(self, blocking=True, timeout=-1):
        got = self.lock.acquire(blocking, timeout)
        if got:
            self._arrive()
        return got

    def release(self):
        self.lock.release()

    def __enter__(self):
        entered = self.lock.__enter__()
        self._arrive()
        return entered

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


def test_a_confirmation_arriving_while_the_question_waits_for_the_lock_is_awaited(shop, monkeypatch):
    import ui.routes.products as product_routes
    from ui.locks import engine_rebuild_lock
    add(shop)
    digest = write_back(shop).get_json()['digest']
    lock = _ArrivesWhileTheQuestionWaits(engine_rebuild_lock, product_routes, digest)
    monkeypatch.setattr(product_routes, 'engine_rebuild_lock', lock)
    result = {}

    def ask():
        answer = shop.client.get('/api/products/added/write-back/outcome',
                                 query_string={'digest': digest, 'session_id': shop.sid}).get_json()
        result['answer'], result['confirmation_was_done'] = answer, lock.done.is_set()

    asker = threading.Thread(name='navraag', target=ask)
    asker.start()
    asker.join(60)
    assert lock.arrived and result['confirmation_was_done']   # pas geantwoord toen ze klaar was
    assert result['answer']['known'] is True


def test_adding_a_master_material_that_another_added_product_uses(shop):
    """De draaiende instantie heeft de stuklijstregel van het toegevoegde product
    al in haar data. Het materiaal aan de andere kant, dat alleen de masterdata
    kent, is daarmee geen nummer 'uit de bestanden': toevoegen mag."""
    from ui.routes.master_data import _save_with_version_check
    record = master_store.get_current_master_record()
    candidate = copy.deepcopy(record['master'])
    candidate['materials'].append({**candidate['materials'][1], 'material_number': '900000002',
                                   'name': 'Grondstof X', 'product_name': 'Grondstof X'})
    assert _save_with_version_check(record, candidate, edited=True) is not None
    add(shop)                                    # opnieuw doorrekenen met de masterdata van nu
    add(shop, bom_as_parent=[{'component': '900000002', 'qty_per': 0.25}])
    response = shop.client.post('/api/products/added', json={
        'material_number': '900000002', 'name': 'Grondstof X', 'product_type': 'raw',
        'starting_stock': 5.0})
    assert response.status_code == 200, response.get_json()
    assert sorted(p['material_number'] for p in shop.sess['added_products']) == [NEW, '900000002']


@pytest.mark.parametrize('number', ['NA', 'N/A', 'null', 'NULL', 'None', 'nan'])
def test_a_number_excel_reads_as_an_empty_cell_is_refused_when_added_and_never_written(shop, number):
    """Een nummer als 'NA' leest pandas als lege cel. Een aangekocht product met
    alleen een forecast kwam zo in het forecastbestand en de masterdata; in het
    masterwerkboek (exporteren en weer inlezen) raakte het daarna zijn nummer
    kwijt. Toevoegen weigert zo'n nummer; een overlay die er toch een heeft,
    schrijft niets."""
    response = shop.client.post('/api/products/added', json={**PRODUCT, 'material_number': number})
    assert response.status_code == 400
    assert 'lege cel' in response.get_json()['error']
    add(shop)
    shop.sess['added_products'][0]['material_number'] = number      # van vóór deze regel
    folders_before, version = folders(shop), master_version()
    response = write_back(shop)
    assert response.status_code == 400 and 'niets geschreven' in response.get_json()['error']
    assert folders(shop) == folders_before and master_version() == version
