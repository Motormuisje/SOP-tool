"""Masterdata-routes + werkboek-vrije upload/calculate-flow."""

import json
from types import SimpleNamespace

import pytest
from flask import Flask

from modules.master_data import serialize_master
from tests.master_fixtures import fake_master_loader, write_extract_files
from ui import master_store
from ui.routes.master_data import create_master_data_blueprint

pytestmark = pytest.mark.no_fixture


@pytest.fixture
def store_env(tmp_path):
    """Eigen store-pad per test; module-global netjes herstellen."""
    previous = master_store.get_store_path()
    path = tmp_path / 'master_store.json'
    master_store.set_store_path(path)
    yield SimpleNamespace(path=path, tmp=tmp_path)
    master_store.set_store_path(previous) if previous else master_store.set_store_path(path)


def _seed_store(store_env):
    master = json.loads(json.dumps(serialize_master(fake_master_loader()), default=str))
    master_store.save_master_store(store_env.path, master, source_filename='seed.xlsm')
    master_store.set_store_path(store_env.path)  # cache verversen
    return master


@pytest.fixture
def md_app(store_env):
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(create_master_data_blueprint(
        {}, lambda: store_env.tmp / 'uploads'))
    return SimpleNamespace(app=app, client=app.test_client(), store=store_env)


def test_status_reports_absence_and_presence(md_app):
    assert md_app.client.get('/api/master_data').get_json() == {'exists': False}
    _seed_store(md_app.store)
    body = md_app.client.get('/api/master_data').get_json()
    assert body['exists'] and body['version'] == 1
    assert body['counts']['materials'] == 2 and body['counts']['machines'] == 1


def test_get_dataset_and_unknown(md_app):
    assert md_app.client.get('/api/master_data/materials').status_code == 400  # geen store
    _seed_store(md_app.store)
    body = md_app.client.get('/api/master_data/materials').get_json()
    assert [m['material_number'] for m in body['value']] == ['M1', 'M2']
    assert md_app.client.get('/api/master_data/nonsense').status_code == 404


def test_patch_validates_by_hydration_and_bumps_version(md_app):
    master = _seed_store(md_app.store)

    # Geldige bewerking: naam aanpassen.
    materials = [dict(m) for m in master['materials']]
    materials[0]['name'] = 'Parent (hernoemd)'
    resp = md_app.client.patch('/api/master_data/materials',
                               json={'value': materials})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['version'] == 2 and body['requires_recalculate'] is True
    stored = master_store.load_master_store(md_app.store.path)
    assert stored['master']['materials'][0]['name'] == 'Parent (hernoemd)'
    assert stored['edited_at'] and stored['source_filename'] == 'seed.xlsm'

    # Verkeerd type → 400; hydratie-fout (kapot record) → 400 met reden.
    assert md_app.client.patch('/api/master_data/materials',
                               json={'value': {'nope': 1}}).status_code == 400
    broken = [dict(materials[0])]
    broken[0].pop('product_type')
    resp = md_app.client.patch('/api/master_data/materials', json={'value': broken})
    assert resp.status_code == 400
    assert 'Wijziging geweigerd' in resp.get_json()['error']
    # Mislukte patch mag de versie niet ophogen.
    assert master_store.load_master_store(md_app.store.path)['version'] == 2


def test_import_requires_source_and_confirm_flow(md_app, tmp_path):
    # Geen upload en geen geconfigureerd master_file → 400.
    resp = md_app.client.post('/api/master_data/import', data={})
    assert resp.status_code == 400
    assert 'Geen bronbestand' in resp.get_json()['error']


def test_workbook_free_upload_and_calculate(flask_test_app, store_env, tmp_path):
    """Multi-upload zonder basisbestand: master-store + 4 extracts → sessie
    zonder file_path; /api/calculate rekent vanuit de store."""
    _seed_store(store_env)
    extracts = write_extract_files(tmp_path)

    files = {}
    for form_key, dict_key in [('bom_file', 'bom'), ('routing_file', 'routing'),
                               ('stock_file', 'stock'), ('forecast_file', 'forecast')]:
        files[form_key] = (open(extracts[dict_key], 'rb'),
                          f'{dict_key}_extract.xlsx')
    resp = flask_test_app.client.post(
        '/api/upload', data={**files, 'custom_name': 'Werkboek-vrij'},
        content_type='multipart/form-data')
    body = resp.get_json()
    assert resp.status_code == 200 and body.get('success'), body
    session_id = body['session_id']
    sess = flask_test_app.sessions[session_id]
    assert sess['file_path'] == ''  # geen basiswerkboek
    assert set(sess['extract_files']) == {'bom', 'routing', 'stock', 'forecast'}

    calc = flask_test_app.client.post('/api/calculate', json={
        'planning_month': None, 'months_actuals': 1, 'months_forecast': 3})
    calc_body = calc.get_json()
    assert calc.status_code == 200 and calc_body.get('success'), calc_body
    engine = sess['engine']
    assert engine is not None
    assert engine.data.periods == ['2026-01', '2026-02', '2026-03']
    assert 'M1' in engine.data.materials and 'PBA01' in engine.data.machines


def test_workbook_free_session_rebuild_uses_latest_store(store_env, tmp_path):
    """Herstart-/rebuild-pad: build_clean_engine_for_session bouwt een sessie
    zonder file_path vanuit de LAATSTE master-store; zonder store faalt hij
    netjes (None) in plaats van te crashen."""
    from ui.engine_rebuild import build_clean_engine_for_session

    extracts = write_extract_files(tmp_path)
    sess = {
        'id': 'wf', 'file_path': '', 'extract_files': extracts,
        'parameters': {'planning_month': None, 'months_actuals': 1,
                       'months_forecast': 3},
        'pending_edits': {}, 'value_aux_overrides': {}, 'machine_overrides': {},
        'inventory_overrides': {}, 'capacity_overrides': {}, 'engine': None,
    }
    # Zonder store: nette weigering.
    assert build_clean_engine_for_session(sess, {}) is None

    _seed_store(store_env)
    import contextlib
    import io as _io
    with contextlib.redirect_stdout(_io.StringIO()):
        engine = build_clean_engine_for_session(sess, {})
    assert engine is not None
    assert engine.data.periods == ['2026-01', '2026-02', '2026-03']
    assert 'M1' in engine.data.materials


# ------------------------------------------------------- masterwerkboek-routes


def _export_workbook(md_app):
    res = md_app.client.get('/api/master_workbook/export')
    assert res.status_code == 200
    path = md_app.store.tmp / 'export.xlsx'
    path.write_bytes(res.data)
    return path


def test_workbook_export_then_import_is_a_noop_diff(md_app):
    _seed_store(md_app.store)
    path = _export_workbook(md_app)

    with open(path, 'rb') as f:
        res = md_app.client.post('/api/master_workbook/import',
                                 data={'file': (f, 'SOP_Masterdata_NLX1.xlsx')},
                                 content_type='multipart/form-data')
    body = res.get_json()
    assert body['needs_confirm'] is True
    assert body['stale_export'] is None  # zelfde versie
    d = body['diff']
    assert d['materials_added'] == [] and d['materials_removed'] == []
    assert d['materials_changed'] == [] and d['datasets_changed'] == []


def test_workbook_import_applies_edits_and_deactivates_missing(md_app):
    _seed_store(md_app.store)
    path = _export_workbook(md_app)

    import openpyxl
    wb = openpyxl.load_workbook(str(path))
    ws = wb['Materialen']
    headers = [c.value for c in ws[1]]
    # M1 hernoemen, M2-rij verwijderen (→ moet gedeactiveerd worden, niet weg)
    ws.cell(row=2, column=headers.index('name') + 1, value='HERNOEMD')
    assert ws.cell(row=3, column=headers.index('material_number') + 1).value == 'M2'
    ws.delete_rows(3)
    wb.save(str(path))

    with open(path, 'rb') as f:
        res = md_app.client.post('/api/master_workbook/import',
                                 data={'file': (f, 'wb.xlsx'), 'confirm': 'true'},
                                 content_type='multipart/form-data')
    body = res.get_json()
    assert body['success'] is True
    assert body['deactivated'] == ['M2']

    stored = master_store.get_current_master_record()['master']
    by_num = {m['material_number']: m for m in stored['materials']}
    assert by_num['M1']['name'] == 'HERNOEMD'
    assert by_num['M2']['is_active'] is False        # gedeactiveerd, niet verwijderd
    assert by_num['M2']['name'] == 'Child'           # overige velden behouden


def test_workbook_import_refuses_other_site(md_app):
    _seed_store(md_app.store)  # site NLX1
    path = _export_workbook(md_app)

    import openpyxl
    wb = openpyxl.load_workbook(str(path))
    ws = wb['_Meta']
    for row in ws.iter_rows():
        if row[0].value == 'site':
            row[1].value = 'NLK1'
    wb.save(str(path))

    with open(path, 'rb') as f:
        res = md_app.client.post('/api/master_workbook/import',
                                 data={'file': (f, 'wb.xlsx'), 'confirm': 'true'},
                                 content_type='multipart/form-data')
    assert res.status_code == 400
    assert 'NLK1' in res.get_json()['error']


def test_workbook_import_flags_stale_export(md_app):
    _seed_store(md_app.store)
    path = _export_workbook(md_app)
    # Store muteren ná de export: versie loopt op.
    record = master_store.get_current_master_record()
    master_store.save_master_store(md_app.store.path, record['master'],
                                   previous=record, edited=True)

    with open(path, 'rb') as f:
        res = md_app.client.post('/api/master_workbook/import',
                                 data={'file': (f, 'wb.xlsx')},
                                 content_type='multipart/form-data')
    body = res.get_json()
    assert body['needs_confirm'] is True
    assert body['stale_export'] == {'exported_from_version': 1, 'store_version': 2}


def test_workbook_import_preserves_store_actuals(md_app):
    master = _seed_store(md_app.store)
    master['purchase']['actuals'] = {'M2': {'2026-01': 7.0}}
    record = master_store.get_current_master_record()
    master_store.save_master_store(md_app.store.path, master, previous=record)
    path = _export_workbook(md_app)

    with open(path, 'rb') as f:
        res = md_app.client.post('/api/master_workbook/import',
                                 data={'file': (f, 'wb.xlsx'), 'confirm': 'true'},
                                 content_type='multipart/form-data')
    assert res.get_json()['success'] is True
    stored = master_store.get_current_master_record()['master']
    assert stored['purchase']['actuals'] == {'M2': {'2026-01': 7.0}}


def test_workbook_export_without_store_is_400(md_app):
    assert md_app.client.get('/api/master_workbook/export').status_code == 400


def test_patch_refreshes_mirror(md_app, tmp_path):
    from ui import master_mirror
    _seed_store(md_app.store)
    body = md_app.client.get('/api/master_data/materials').get_json()
    value = body['value']
    value[0]['name'] = 'VIA GRID'
    res = md_app.client.patch('/api/master_data/materials', json={'value': value})
    assert res.get_json()['success'] is True
    status = master_mirror.mirror_status()
    assert status['stale'] is False
    assert status['path'].endswith('SOP_Masterdata_NLX1.xlsx')
    import openpyxl
    wb = openpyxl.load_workbook(status['path'], read_only=True)
    ws = wb['Materialen']
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    assert any('VIA GRID' in [str(v) for v in row] for row in rows[1:])


def test_add_missing_material_and_reactivate(md_app):
    master = _seed_store(md_app.store)

    # Nieuw materiaal (consistentiebanner-actie)
    res = md_app.client.post('/api/master_data/materials/add',
                             json={'material': 'M9', 'name': 'Uit extract'})
    body = res.get_json()
    assert body['success'] and body['action'] == 'added'
    stored = master_store.get_current_master_record()['master']
    by_num = {m['material_number']: m for m in stored['materials']}
    assert by_num['M9']['is_active'] is True
    assert by_num['M9']['product_type'] == 'Other'

    # Gedeactiveerd exemplaar wordt geheractiveerd, niet gedupliceerd
    value = [dict(m) for m in stored['materials']]
    next(m for m in value if m['material_number'] == 'M2')['is_active'] = False
    md_app.client.patch('/api/master_data/materials', json={'value': value})
    res = md_app.client.post('/api/master_data/materials/add', json={'material': 'M2'})
    assert res.get_json()['action'] == 'reactivated'
    stored = master_store.get_current_master_record()['master']
    assert sum(1 for m in stored['materials'] if m['material_number'] == 'M2') == 1

    # Al actief → idempotent succes (promote-flow / dubbelklik op de
    # banner-knop mag geen rode foutmelding geven)
    res = md_app.client.post('/api/master_data/materials/add', json={'material': 'M1'})
    body = res.get_json()
    assert res.status_code == 200 and body['action'] == 'already_active'
    assert body['requires_recalculate'] is False


def test_full_product_wizard_add_lands_in_all_datasets(md_app):
    """Masterdata-productwizard: één POST zet het product atomair in alle
    relevante datasets (materiaal, veiligheidsvoorraad, inkoop, prijs,
    kost) — de tabellen zijn de enige bron van waarheid."""
    _seed_store(md_app.store)
    res = md_app.client.post('/api/master_data/materials/add', json={
        'material': 'M9', 'name': 'Wizardproduct',
        'product_type': 'Raw Material', 'product_family': 'FAM',
        'spc_product': 'SPC9', 'default_inventory_value': 12.5,
        'safety_stock': {'safety_stock': 40, 'lot_size': 10},
        'purchase': {'lead_time': 2, 'moq': 25},
        'sales_price': {'price_per_unit': 80, 'volume': 1200},
        'material_cost': {'cost_per_unit': 55.5},
    })
    body = res.get_json()
    assert body['success'] and body['action'] == 'added', body

    m = master_store.get_current_master_record()['master']
    mat = next(x for x in m['materials'] if x['material_number'] == 'M9')
    assert mat['product_type'] == 'Raw Material'
    assert mat['spc_product'] == 'SPC9'
    assert mat['default_inventory_value'] == 12.5
    assert m['safety_stock']['M9']['safety_stock'] == 40.0
    assert m['safety_stock']['M9']['lot_size'] == 10.0
    assert m['purchase']['lead_times']['M9'] == 2
    assert m['purchase']['moq']['M9'] == 25.0
    assert 'M9' in m['purchase']['sheet_materials']
    assert m['sales_prices']['M9']['ex_works_revenue'] == 80 * 1200
    assert m['sales_prices']['M9']['volume_2025'] == 1200.0
    assert m['material_costs']['M9']['cost_per_unit'] == 55.5
    assert m['material_costs']['M9']['plant_code'] == m['config']['site']

    # Ongeldig getal → nette 400, niets gemuteerd
    v_before = master_store.get_current_master_record()['version']
    res = md_app.client.post('/api/master_data/materials/add', json={
        'material': 'M10', 'name': 'X', 'purchase': {'lead_time': 'abc'}})
    assert res.status_code == 400
    assert master_store.get_current_master_record()['version'] == v_before

    # Secties op een al-actief materiaal → update, geen already_active
    res = md_app.client.post('/api/master_data/materials/add', json={
        'material': 'M9', 'safety_stock': {'safety_stock': 60, 'lot_size': 10}})
    assert res.get_json()['action'] == 'updated'
    m = master_store.get_current_master_record()['master']
    assert m['safety_stock']['M9']['safety_stock'] == 60.0


def test_patch_rejects_stale_base_version(md_app):
    """Twee tabbladen op dezelfde versie: de tweede opslag vervangt de hele
    dataset en zou de eerste stil terugdraaien. Met de basisversie erbij
    krijgt de tweede een 409 in plaats van een geruisloze overschrijving."""
    _seed_store(md_app.store)
    fte = md_app.client.get('/api/master_data/fte').get_json()
    base = fte['version']
    value_a = dict(fte['value'])
    value_a['fte_hours_per_year'] = 1500.0
    first = md_app.client.patch('/api/master_data/fte',
                                json={'value': value_a, 'base_version': base})
    assert first.status_code == 200, first.get_json()

    value_b = dict(fte['value'])  # nog op de OUDE stand geladen
    value_b['default_shift_name'] = '3-shift system'
    second = md_app.client.patch('/api/master_data/fte',
                                 json={'value': value_b, 'base_version': base})
    assert second.status_code == 409
    after = md_app.client.get('/api/master_data/fte').get_json()['value']
    assert after['fte_hours_per_year'] == 1500.0  # eerste bewerking staat er nog


def test_patch_config_rejects_values_hydrate_would_silently_repair(md_app):
    """Waarden die hydrate stil naar een default zou repareren, worden
    afgewezen: anders toont de tabel iets anders dan de berekening doet."""
    _seed_store(md_app.store)
    cfg = md_app.client.get('/api/master_data/config').get_json()['value']
    for field, bad in (('site', ''), ('forecast_months', 0),
                       ('forecast_actuals_months', 0), ('initial_date', '')):
        payload = dict(cfg)
        payload[field] = bad
        res = md_app.client.patch('/api/master_data/config', json={'value': payload})
        assert res.status_code == 400, (field, res.get_json())
    bad_pap = dict(cfg)
    bad_pap['purchased_and_produced'] = {'MAT-1': 1.5}
    res = md_app.client.patch('/api/master_data/config', json={'value': bad_pap})
    assert res.status_code == 400
    assert 'tussen 0 en 1' in res.get_json()['error']


def test_patch_fte_rejects_zero_hours_and_unknown_default_shift(md_app):
    _seed_store(md_app.store)
    fte = md_app.client.get('/api/master_data/fte').get_json()['value']
    zero = dict(fte); zero['fte_hours_per_year'] = 0
    res = md_app.client.patch('/api/master_data/fte', json={'value': zero})
    assert res.status_code == 400 and 'groter dan 0' in res.get_json()['error']

    typo = dict(fte); typo['default_shift_name'] = '3-shift systeem'
    res = md_app.client.patch('/api/master_data/fte', json={'value': typo})
    assert res.status_code == 400 and 'bestaat niet' in res.get_json()['error']


def test_patch_config_warns_about_unknown_unlimited_machine(md_app):
    """Onbekende machinecode is geen fout (werkboekmachines bestaan niet in
    de store), maar mag ook niet stil niets doen."""
    _seed_store(md_app.store)
    cfg = md_app.client.get('/api/master_data/config').get_json()['value']
    payload = dict(cfg)
    payload['unlimited_capacity_machine'] = ['ZZZ-BESTAAT-NIET']
    res = md_app.client.patch('/api/master_data/config', json={'value': payload})
    body = res.get_json()
    assert res.status_code == 200, body
    machines = md_app.client.get('/api/master_data/machines').get_json()['value']
    if machines:  # zonder machines in de store is er niets om tegen te toetsen
        assert any('ZZZ-BESTAAT-NIET' in w for w in body.get('warnings', []))



# ---------------------------------------------------------------------------
# Tekst in een getalveld (B-04, beide sites)
# ---------------------------------------------------------------------------
def _invalid_number_cases(master):
    """Per dataset die via PATCH bewerkt kan worden: een waarde met 'abc' in een
    getalveld, en het veld dat de melding moet noemen."""
    def with_change(dataset, change):
        value = json.loads(json.dumps(master[dataset]))
        change(value)
        return value

    return [
        ('safety_stock', with_change('safety_stock', lambda v: v['M1'].update(safety_stock='abc')),
         'M1 (safety_stock)'),
        ('materials', with_change('materials', lambda v: v[0].update(fte_requirements='abc')),
         'M1 (fte_requirements)'),
        ('machines', with_change('machines', lambda v: v[0].update(oee='abc')), 'PBA01 (oee)'),
        ('machines', with_change('machines', lambda v: v[0]['availability_by_period'].update(
            {'2026-01': 'veel'})), 'PBA01 2026-01 (availability_by_period)'),
        ('purchase', with_change('purchase', lambda v: v['moq'].update(M2='abc')), 'M2 (moq)'),
        ('purchase', with_change('purchase', lambda v: v['lead_times'].update(M2='twee')),
         'M2 (lead_times)'),
        ('sales_prices', with_change('sales_prices', lambda v: v['M1'].update(
            ex_works_revenue='abc')), 'M1 (ex_works_revenue)'),
        ('material_costs', {'M2': {'plant_code': 'NLX1', 'product_code': 'M2',
                                   'product_name': 'Child', 'cost_per_unit': 'abc'}},
         'M2 (cost_per_unit)'),
        ('machine_costs', {'PBA01': {'plant_code': 'NLX1', 'cost_center': 'PBA01',
                                     'variable_cost_per_hour': 'abc'}},
         'PBA01 (variable_cost_per_hour)'),
        ('fte', with_change('fte', lambda v: v.update(fte_hours_per_year='abc')),
         'fte (fte_hours_per_year)'),
        ('valuation_params', with_change('valuation_params', lambda v: v.update(
            direct_fte_cost_per_month='abc')), 'valuation_params (direct_fte_cost_per_month)'),
        ('config', with_change('config', lambda v: v.update(forecast_months='abc')),
         'config (forecast_months)'),
    ]


def test_patch_refuses_text_in_a_number_field_of_every_dataset(md_app):
    """Het masterdatavenster weigert 'abc' als getal. Een rechtstreeks PATCH-verzoek
    werd bewaard (200, versie omhoog); nu 400 met een melding die sleutel en veld
    noemt, en versie en inhoud blijven gelijk."""
    master = _seed_store(md_app.store)
    for dataset, value, where in _invalid_number_cases(master):
        before = master_store.load_master_store(md_app.store.path)
        res = md_app.client.patch(f'/api/master_data/{dataset}', json={'value': value})
        assert res.status_code == 400, (dataset, res.get_json())
        assert res.get_json()['error'] == f'Wijziging geweigerd: ongeldig getal bij {where}.'
        after = master_store.load_master_store(md_app.store.path)
        assert after['version'] == before['version'] and after['master'] == before['master'], dataset


def test_patch_accepts_numbers_and_numbers_written_as_the_screen_reads_them(md_app):
    master = _seed_store(md_app.store)
    safety = json.loads(json.dumps(master['safety_stock']))
    safety['M1']['safety_stock'] = 12.5
    res = md_app.client.patch('/api/master_data/safety_stock', json={'value': safety})
    assert res.status_code == 200 and res.get_json()['version'] == 2
    # Een getal als tekst, zoals het venster het aanvaardt, wordt als getal bewaard.
    safety['M1'].update(safety_stock='1.234,5', lot_size='2,5')
    res = md_app.client.patch('/api/master_data/safety_stock', json={'value': safety})
    assert res.status_code == 200
    stored = master_store.load_master_store(md_app.store.path)['master']['safety_stock']['M1']
    assert (stored['safety_stock'], stored['lot_size']) == (1234.5, 2.5)
    # Geen geheel getal waar de dataset er een vraagt.
    purchase = json.loads(json.dumps(master['purchase']))
    purchase['lead_times']['M2'] = 1.5
    res = md_app.client.patch('/api/master_data/purchase', json={'value': purchase})
    assert res.status_code == 400 and 'M2 (lead_times)' in res.get_json()['error']


def test_patch_refuses_a_malformed_shape_or_a_number_too_large_with_400(md_app):
    """Tekst of een lijst waar een tabel hoort, of een geheel getal dat geen
    float kan worden: een duidelijke 400 en niets bewaard, geen 500."""
    master = _seed_store(md_app.store)

    def changed(dataset, change):
        value = json.loads(json.dumps(master[dataset]))
        change(value)
        return value

    cases = [
        ('purchase', changed('purchase', lambda v: v.update(actuals='abc')), 'ongeldige vorm'),
        ('purchase', changed('purchase', lambda v: v.update(actuals={'M1': 'abc'})), 'ongeldige vorm'),
        ('purchase', changed('purchase', lambda v: v.update(lead_times=['M2', 3])), 'ongeldige vorm'),
        ('machines', changed('machines', lambda v: v[0].update(availability_by_period='abc')),
         'ongeldige vorm'),
        ('machines', changed('machines', lambda v: v.append('PBA02')), 'ongeldige vorm'),
        ('safety_stock', changed('safety_stock', lambda v: v.update(M1='abc')), 'ongeldige vorm'),
        ('fte', changed('fte', lambda v: v.update(shift_hours='veel')), 'ongeldige vorm'),
    ]
    for dataset, value, words in cases:
        before = master_store.load_master_store(md_app.store.path)
        res = md_app.client.patch(f'/api/master_data/{dataset}', json={'value': value})
        assert res.status_code == 400, (dataset, res.status_code)
        assert words in res.get_json()['error'], (dataset, res.get_json())
        assert master_store.load_master_store(md_app.store.path)['version'] == before['version']
    huge = '{"value": {"lead_times": {}, "moq": {"M2": 1' + '0' * 400 + '}}}'
    res = md_app.client.patch('/api/master_data/purchase', data=huge, content_type='application/json')
    assert res.status_code == 400 and 'ongeldig getal bij M2 (moq)' in res.get_json()['error']


def test_patch_refuses_empty_in_a_required_number_field_but_allows_a_missing_one(md_app):
    """null in een verplicht getalveld (geen Optional in het model) werd bewaard;
    de volgende berekening liep vast op None. Een veld dat ontbreekt (een record
    van materials/add) blijft mogen; een veld dat leeg mag zijn, wordt None."""
    master = _seed_store(md_app.store)
    materials = json.loads(json.dumps(master['materials']))
    materials[0]['default_inventory_value'] = None
    res = md_app.client.patch('/api/master_data/materials', json={'value': materials})
    assert res.status_code == 400
    assert res.get_json()['error'] == ('Wijziging geweigerd: leeg veld bij M1 '
                                       '(default_inventory_value); daar hoort een getal.')
    machines = json.loads(json.dumps(master['machines']))
    machines[0]['oee'] = None
    res = md_app.client.patch('/api/master_data/machines', json={'value': machines})
    assert res.status_code == 400 and 'leeg veld bij PBA01 (oee)' in res.get_json()['error']
    machines[0]['oee'] = master['machines'][0]['oee']
    machines[0]['shift_hours_override'] = ''                  # mag leeg: wordt None
    assert md_app.client.patch('/api/master_data/machines', json={'value': machines}).status_code == 200
    stored = master_store.load_master_store(md_app.store.path)['master']['machines'][0]
    assert stored['shift_hours_override'] is None
    materials = json.loads(json.dumps(master['materials']))
    materials[0].pop('default_inventory_value')               # ontbreekt: geen weigering
    assert md_app.client.patch('/api/master_data/materials', json={'value': materials}).status_code == 200


def test_patch_says_when_a_whole_number_is_needed(md_app):
    """'30,5' dagen in een geheel-getalveld: de melding zegt dat het een geheel
    getal moet zijn, niet alleen 'ongeldig getal'."""
    master = _seed_store(md_app.store)
    params = json.loads(json.dumps(master['valuation_params']))
    params['days_sales_outstanding'] = '30,5'
    res = md_app.client.patch('/api/master_data/valuation_params', json={'value': params})
    assert res.status_code == 400
    assert res.get_json()['error'] == ('Wijziging geweigerd: geen geheel getal bij '
                                       'valuation_params (days_sales_outstanding).')


def test_adding_a_material_reads_numbers_like_the_screen_and_refuses_nan(md_app):
    """materials/add las getallen met float(): 'nan' en 'inf' kwamen in de store
    (en maakten de materialentabel daarna onbewaarbaar), '12,5' werd geweigerd en
    een levertijd 1,5 werd stil 1."""
    _seed_store(md_app.store)
    for body in ({'material': 'M9', 'default_inventory_value': 'nan'},
                 {'material': 'M9', 'default_inventory_value': True},
                 {'material': 'M9', 'safety_stock': {'safety_stock': 'inf'}},
                 {'material': 'M9', 'purchase': {'lead_time': '1,5'}}):
        res = md_app.client.post('/api/master_data/materials/add', json=body)
        assert res.status_code == 400, body
    stored = master_store.get_current_master_record()['master']
    assert 'M9' not in {m['material_number'] for m in stored['materials']}
    res = md_app.client.post('/api/master_data/materials/add', json={
        'material': 'M9', 'default_inventory_value': '12,5',
        'safety_stock': {'safety_stock': '1.234,5'}, 'purchase': {'lead_time': '3'}})
    assert res.status_code == 200, res.get_json()
    stored = master_store.get_current_master_record()['master']
    by_num = {m['material_number']: m for m in stored['materials']}
    assert by_num['M9']['default_inventory_value'] == 12.5
    assert stored['safety_stock']['M9']['safety_stock'] == 1234.5
    assert stored['purchase']['lead_times']['M9'] == 3


def test_retyping_a_material_in_the_app_moves_its_type_text_along(md_app):
    """De vrachtwagens filteren op de tekst van het producttype. Zet de app een
    ander type (wizard, heractiveren), dan volgt die tekst; anders bleef het
    materiaal bij de vrachtwagen van zijn oude type."""
    master = _seed_store(md_app.store)
    materials = json.loads(json.dumps(master['materials']))
    materials[0]['product_type_raw'] = 'Container'
    assert md_app.client.patch('/api/master_data/materials', json={'value': materials}).status_code == 200
    res = md_app.client.post('/api/master_data/materials/add',
                             json={'material': 'M1', 'product_type': 'Packaged Product'})
    assert res.get_json()['action'] == 'updated'
    stored = {m['material_number']: m for m in master_store.get_current_master_record()['master']['materials']}
    assert (stored['M1']['product_type'], stored['M1']['product_type_raw']) == (
        'Packaged Product', 'Packaged Product')
    # Heractiveren met een type: idem.
    materials = [dict(m) for m in master_store.get_current_master_record()['master']['materials']]
    target = next(m for m in materials if m['material_number'] == 'M2')
    target.update(is_active=False, product_type_raw='Container')
    md_app.client.patch('/api/master_data/materials', json={'value': materials})
    res = md_app.client.post('/api/master_data/materials/add',
                             json={'material': 'M2', 'product_type': 'Bulk Product'})
    assert res.get_json()['action'] == 'reactivated'
    stored = {m['material_number']: m for m in master_store.get_current_master_record()['master']['materials']}
    assert stored['M2']['product_type_raw'] == 'Bulk Product'
    # Heractiveren met HETZELFDE type laat de tekst staan: 'Container' bij
    # 'Other' blijft bij de vrachtwagen 'Container'.
    materials = [dict(m) for m in master_store.get_current_master_record()['master']['materials']]
    target = next(m for m in materials if m['material_number'] == 'M2')
    target.update(is_active=False, product_type='Other', product_type_raw='Container')
    md_app.client.patch('/api/master_data/materials', json={'value': materials})
    res = md_app.client.post('/api/master_data/materials/add',
                             json={'material': 'M2', 'product_type': 'Other'})
    assert res.get_json()['action'] == 'reactivated'
    stored = {m['material_number']: m for m in master_store.get_current_master_record()['master']['materials']}
    assert (stored['M2']['product_type'], stored['M2']['product_type_raw']) == ('Other', 'Container')


def test_blank_means_what_the_screen_trims(md_app):
    """Leeg is wat trim() in JavaScript leeg laat. U+0085 is dat niet: geen stille
    0 als veiligheidsvoorraad. Alleen U+FEFF in een veld dat leeg mag zijn: leeg."""
    master = _seed_store(md_app.store)
    res = md_app.client.post('/api/master_data/materials/add', json={
        'material': 'M9', 'safety_stock': {'safety_stock': '\u0085'}})
    assert res.status_code == 400
    machines = json.loads(json.dumps(master['machines']))
    machines[0]['shift_hours_override'] = '﻿'
    assert md_app.client.patch('/api/master_data/machines', json={'value': machines}).status_code == 200
    stored = master_store.load_master_store(md_app.store.path)['master']['machines'][0]
    assert stored['shift_hours_override'] is None


def test_parse_locale_number_follows_the_screen():
    """Zelfde regels als parseLocaleNumber in ui/static/sop_planning.js."""
    from ui.parsers import parse_locale_number
    for text, number in (('12,5', 12.5), ('2.5', 2.5), ('1.234,5', 1234.5), ('1,234.5', 1234.5),
                         ('1.234.567', 1234567.0), ('1,234,567', 1234567.0), ('-3', -3.0),
                         ('+4,25', 4.25), ('1e3', 1000.0), (7, 7.0), (0.5, 0.5)):
        assert parse_locale_number(text) == number, text
    for text in ('abc', '12abc', '3000,5,6', '1,2.3,4', '', '  ', None, True, float('nan'),
                 '1.23.4', '٣'):
        assert parse_locale_number(text) is None, text
    # String.prototype.trim(): U+FEFF en NBSP eromheen weg, U+0085 niet; een
    # geheel getal dat geen float kan worden, is geen getal (geen OverflowError).
    assert parse_locale_number('﻿12,5﻿') == 12.5
    assert parse_locale_number('\xa012\xa0') == 12.0
    assert parse_locale_number('12,5\x85') is None
    assert parse_locale_number(10 ** 400) is None


def test_a_lead_time_null_is_refused_as_an_empty_field(md_app):
    """Een levertijd null gaf een technische melding uit de hydratie
    (int() ... 'NoneType'); nu dezelfde weigering als een leeg verplicht veld."""
    master = _seed_store(md_app.store)
    purchase = json.loads(json.dumps(master['purchase']))
    target = sorted(purchase['lead_times'])[0]
    purchase['lead_times'][target] = None
    res = md_app.client.patch('/api/master_data/purchase', json={'value': purchase})
    assert res.status_code == 400
    assert f'leeg veld bij {target} (lead_times)' in res.get_json()['error']


def test_saving_an_unchanged_dataset_keeps_every_value_as_it_was(md_app):
    """Strenge test G-01: bewaren zonder iets te wijzigen maakte van de hele
    dataset een wijziging. In de browser is 0.0 gewoon 0 en een lege cel '',
    dus wat terugkomt is gelijk maar niet identiek. Wat gelijk is aan de
    bewaarde waarde, blijft de bewaarde waarde (met haar type); een echte
    wijziging landt."""
    master = json.loads(json.dumps(serialize_master(fake_master_loader()), default=str))
    master['materials'][0]['fte_requirements'] = 1            # een geheel getal in de store
    master['materials'][1]['fte_requirements'] = 0.0
    master['machines'][0]['machine_group'] = None
    master_store.save_master_store(md_app.store.path, master, source_filename='seed.xlsm')
    master_store.set_store_path(md_app.store.path)

    def stored(name):
        return master_store.load_master_store(md_app.store.path)['master'][name]

    before = json.dumps(stored('materials'), sort_keys=True)
    as_the_browser_sends = json.loads(json.dumps(stored('materials')).replace('0.0', '0'))
    as_the_browser_sends[0]['fte_requirements'] = 1.0
    assert md_app.client.patch('/api/master_data/materials',
                               json={'value': as_the_browser_sends}).status_code == 200
    assert json.dumps(stored('materials'), sort_keys=True) == before
    assert type(stored('materials')[0]['fte_requirements']) is int
    assert type(stored('materials')[1]['fte_requirements']) is float

    machines = json.loads(json.dumps(stored('machines')))
    machines[0]['machine_group'] = ''                         # leeg zoals het scherm het leest
    assert md_app.client.patch('/api/master_data/machines', json={'value': machines}).status_code == 200
    assert stored('machines')[0]['machine_group'] is None

    changed = json.loads(json.dumps(stored('materials')))
    changed[1]['fte_requirements'] = 0.5                      # een echte wijziging landt
    assert md_app.client.patch('/api/master_data/materials', json={'value': changed}).status_code == 200
    assert stored('materials')[1]['fte_requirements'] == 0.5
