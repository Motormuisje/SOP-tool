"""The forecast reader in the application: upload, calculation, restart.

Where tests/test_forecast_table.py pins what the reader reads, this file pins
what the planner gets: a diagnosis instead of an empty plan, a summary of what
was taken in, and a refusal that leaves earlier work untouched.
"""

import pathlib
from types import SimpleNamespace

import openpyxl
import pandas as pd
import pytest
from flask import Flask

from modules.forecast_engine import ForecastEngine
from modules.forecast_table import ForecastLayoutError
from modules.models import LineType
from tests.master_fixtures import write_extract_files
from tests.test_data_loader_errors import _loader
from tests.test_routes_master_data import _seed_store, store_env  # noqa: F401 - fixture
from ui.errors import classify_upload_exception
from ui.routes.read import create_read_blueprint

pytestmark = pytest.mark.no_fixture

STANDARD = [
    ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M02', '2026/M03'],
    ['M1 - Parent', 90.0, 95.0, 100.0, 110.0, 120.0],
]
# The November 2026 incident: the header two rows down, the material column
# under another title, and a second table on another sheet.
INCIDENT = [
    [],
    [None, None, 'Year Month'],
    ['Plant Name', 'Material name ', '  2025/M11', '2025/M12', '2026/M1', '2026/M2', '2026/M3'],
    ['Plant X', 'M1 - Parent', 90.0, 95.0, 100.0, 110.0, 120.0],
    [],
    [None, None, 90.0, 95.0, 100.0, 110.0, 120.0],
]
UNREADABLE = [
    ['Plant Name', 'Opmerking', '2025/M11', '2025/M12', '2026/M01'],
    ['Plant X', 'geen', 1, 2, 3],
]
CONFLICTING = STANDARD + [['M1 - Parent', 1.0, 2.0, 300.0, 4.0, 5.0]]


def forecast_workbook(path, rows, extra_sheets=None):
    workbook = openpyxl.Workbook()
    workbook.active.title = 'Blad1'
    for row in rows:
        workbook.active.append(row)
    for name, sheet_rows in (extra_sheets or {}).items():
        ws = workbook.create_sheet(name)
        for row in sheet_rows:
            ws.append(row)
    workbook.save(str(path))
    return str(path)


def upload(app, extracts, forecast=None):
    """Post the four extracts; `forecast` replaces the standard forecast file
    but is sent under the same file name."""
    paths = dict(extracts, forecast=forecast or extracts['forecast'])
    handles = {key: open(path, 'rb') for key, path in paths.items()}
    try:
        return app.client.post('/api/upload', content_type='multipart/form-data', data={
            f'{key}_file': (handle, f'{key}_extract.xlsx') for key, handle in handles.items()})
    finally:
        for handle in handles.values():
            handle.close()


def calculate(app, months_forecast=3, planning_month=None):
    response = app.client.post('/api/calculate', json={
        'planning_month': planning_month, 'months_actuals': 1, 'months_forecast': months_forecast})
    assert response.status_code == 200, response.get_json()
    return app.sessions[app.get_active_session_id()]['engine']


def demand(engine):
    return {row.material_number: dict(row.values)
            for row in engine.results[LineType.DEMAND_FORECAST.value]}


def forecast_warnings(engine):
    return [w['message'] for w in engine.data.load_warnings if w['source'] == 'Forecast']


@pytest.fixture
def app(flask_test_app, store_env, tmp_path):  # noqa: F811
    _seed_store(store_env)
    flask_test_app.extracts = write_extract_files(tmp_path)
    flask_test_app.tmp = tmp_path
    return flask_test_app


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------

def test_the_incident_workbook_uploads_and_plans_the_same_demand(app):
    reference = upload(app, app.extracts)
    assert reference.status_code == 200, reference.get_json()
    expected = demand(calculate(app))
    incident = forecast_workbook(app.tmp / 'incident.xlsx', INCIDENT, {'Blad2': STANDARD})

    response = upload(app, app.extracts, forecast=incident)

    body = response.get_json()
    assert response.status_code == 200, body
    assert body['warnings'] == []
    engine = calculate(app)
    assert demand(engine) == expected == {'M1': {'2026-01': 100.0, '2026-02': 110.0, '2026-03': 120.0}}
    assert forecast_warnings(engine) == []


def test_the_upload_reports_what_the_forecast_reader_took_in(app):
    incident = forecast_workbook(app.tmp / 'incident.xlsx', INCIDENT)

    body = upload(app, app.extracts, forecast=incident).get_json()

    summary = body['summary']['forecast']
    assert summary['sheet'] == 'Blad1' and summary['material_column'] == 'Material name'
    assert (summary['materials'], summary['planned'], summary['unknown']) == (1, 1, 0)
    assert (summary['months'], summary['first_period'], summary['last_period']) == (5, '2025-11', '2026-03')
    assert summary['volume_total'] == 515.0 and summary['totals_skipped'] == 1
    assert summary['text'].startswith('Forecast: 1 materiaal, 5 maanden (2025-11 t/m 2026-03)')


def test_an_unreadable_forecast_is_refused_with_its_diagnosis(app):
    broken = forecast_workbook(app.tmp / 'broken.xlsx', UNREADABLE)

    response = upload(app, app.extracts, forecast=broken)

    assert response.status_code == 400
    error = response.get_json()['error']
    assert error.startswith('Forecast niet ingelezen.')
    assert "'Plant Name', 'Opmerking'" in error and 'Product Number Name' in error
    assert app.sessions == {}


def test_a_refused_upload_leaves_nothing_behind(app):
    broken = forecast_workbook(app.tmp / 'broken.xlsx', UNREADABLE)

    upload(app, app.extracts, forecast=broken)

    assert list(app.upload_path.iterdir()) == []


def _files_below(folder):
    """Every file below `folder`, by its path relative to it."""
    return {path.relative_to(folder).as_posix(): path.read_bytes()
            for path in sorted(folder.rglob('*')) if path.is_file()}


def test_a_refused_upload_does_not_replace_the_files_of_an_earlier_session(app):
    """A refused upload used to overwrite the same-named forecast that an
    earlier session still reads when it is rebuilt after a restart."""
    assert upload(app, app.extracts).status_code == 200
    (session,) = app.sessions.values()
    stored = _files_below(app.upload_path)
    broken = forecast_workbook(app.tmp / 'broken.xlsx', UNREADABLE)

    assert upload(app, app.extracts, forecast=broken).status_code == 400

    assert _files_below(app.upload_path) == stored
    assert sorted(name.split('/')[-1] for name in stored) == [
        'bom_extract.xlsx', 'forecast_extract.xlsx', 'routing_extract.xlsx', 'stock_extract.xlsx']
    assert all(app.sessions[session['id']]['extract_files'][role] == session['extract_files'][role]
               for role in ('bom', 'routing', 'stock', 'forecast'))
    assert len(app.sessions) == 1


@pytest.mark.parametrize('earlier_upload', [True, False])
def test_an_upload_that_cannot_be_stored_completely_changes_nothing(app, monkeypatch,
                                                                     earlier_upload):
    """The third of the four files cannot be written (open in Excel, say). The
    two files moved before it used to stay: over the files of the earlier
    session, which then rebuilt from a mixed set. Without an earlier upload
    they stayed behind as loose files."""
    import os

    app.upload_path.mkdir(exist_ok=True)
    if earlier_upload:
        assert upload(app, app.extracts).status_code == 200
    stored = _files_below(app.upload_path)
    folders = sorted(p.name for p in app.upload_path.iterdir())
    other = forecast_workbook(app.tmp / 'other.xlsx',
                              [STANDARD[0], ['M1 - Parent', 1.0, 2.0, 3.0, 4.0, 5.0]])
    real_replace = os.replace

    def replace(src, dst):
        if '_staging_' in str(src) and str(dst).endswith('stock_extract.xlsx'):
            raise PermissionError('in gebruik door een ander proces')
        return real_replace(src, dst)

    monkeypatch.setattr(os, 'replace', replace)

    response = upload(app, app.extracts, forecast=other)

    assert response.status_code == 400
    assert _files_below(app.upload_path) == stored
    # Not even the empty folder of the failed upload stays behind.
    assert sorted(p.name for p in app.upload_path.iterdir()) == folders
    assert len(app.sessions) == (1 if earlier_upload else 0)


def test_one_file_chosen_for_two_fields_is_refused(app):
    """The forecast field takes any file name. Given the name of the stock
    file, the two would be stored as one file."""
    names = {'bom': 'bom_extract.xlsx', 'routing': 'routing_extract.xlsx',
             'stock': 'stock_extract.xlsx', 'forecast': 'STOCK_extract.xlsx'}   # same file on Windows
    handles = {key: open(app.extracts['stock' if key == 'forecast' else key], 'rb')
               for key in names}
    try:
        response = app.client.post('/api/upload', content_type='multipart/form-data', data={
            f'{key}_file': (handle, names[key]) for key, handle in handles.items()})
    finally:
        for handle in handles.values():
            handle.close()

    assert response.status_code == 400
    assert 'voor meer dan één veld gekozen' in response.get_json()['error']
    assert list(app.upload_path.iterdir()) == []


def test_an_accepted_upload_is_stored_in_a_folder_of_its_own_under_the_upload_folder(app):
    body = upload(app, app.extracts).get_json()

    stored = app.sessions[body['session_id']]['extract_files']
    folder = app.upload_path / pathlib.Path(stored['forecast']).parent.name
    assert folder.parent == app.upload_path and folder.name.startswith('upload_')
    assert stored['forecast'] == str(folder / 'forecast_extract.xlsx')
    assert all((folder / f'{key}_extract.xlsx').is_file() for key in stored)


def test_a_material_with_two_different_rows_is_refused_at_upload(app):
    conflicting = forecast_workbook(app.tmp / 'conflict.xlsx', CONFLICTING)

    response = upload(app, app.extracts, forecast=conflicting)

    assert response.status_code == 400
    body = response.get_json()
    assert body['error_kind'] == 'forecast_layout'
    assert body['error'].startswith('Forecast niet ingelezen. Materiaal M1 staat meer dan eens')
    assert 'rijen 2, 3' in body['error'] and 'laatste regel' not in body['error']
    assert app.sessions == {}


def test_a_session_that_already_holds_such_a_forecast_still_restores(app, store_env):  # noqa: F811
    """Refusing is for new uploads. A session made before this check existed
    must rebuild after a restart with the numbers it had: the last row."""
    from ui.engine_rebuild import build_clean_engine_for_session

    extracts = dict(app.extracts,
                    forecast=forecast_workbook(app.tmp / 'conflict.xlsx', CONFLICTING))
    session = {
        'id': 'old', 'file_path': '', 'extract_files': extracts,
        'parameters': {'planning_month': None, 'months_actuals': 1, 'months_forecast': 3},
        'pending_edits': {}, 'value_aux_overrides': {}, 'machine_overrides': {},
        'inventory_overrides': {}, 'capacity_overrides': {}, 'engine': None,
    }

    engine = build_clean_engine_for_session(session, {})

    assert demand(engine) == {'M1': {'2026-01': 300.0, '2026-02': 4.0, '2026-03': 5.0}}
    assert any('Materiaal M1 staat meer dan eens' in warning and 'laatste regel' in warning
               for warning in forecast_warnings(engine))


def test_warnings_of_the_forecast_reader_are_shown_at_upload(app):
    gap = forecast_workbook(app.tmp / 'gap.xlsx', [
        ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M03'],
        ['M1 - Parent', 90.0, 95.0, 100.0, 120.0],
    ])

    body = upload(app, app.extracts, forecast=gap).get_json()

    assert any('ontbreken maandkolommen' in warning and '2026-02' in warning
               for warning in body['warnings'])


# ---------------------------------------------------------------------------
# Calculation: months the file does not cover
# ---------------------------------------------------------------------------

def test_planning_months_without_a_forecast_column_are_reported(app):
    assert upload(app, app.extracts).status_code == 200

    covered = calculate(app)                               # 2026-01 t/m 2026-03
    beyond = calculate(app, planning_month='2026-03')      # 2026-03 t/m 2026-05

    assert forecast_warnings(covered) == []
    assert forecast_warnings(beyond) == [
        "Het forecastbestand heeft geen kolom voor 2 van de 3 planningsmaanden (2026-04, "
        "2026-05); het bestand loopt van 2025-11 t/m 2026-03. Voor die maanden "
        "rekent het plan met forecast 0."]
    assert demand(beyond)['M1']['2026-04'] == 0.0


def test_dependent_requirements_add_up_every_bom_of_a_parent_with_several(app):
    """A parent with three BOMs. Decision of the
    supervisor on 27-11-2026: follow the client Excel, which adds up every row
    of every BOM (0.12 per ton). Replaces the test that read only the
    production BOM (N45, 21-11-2026)."""
    from tests.test_upload_check import _multi_bom

    assert upload(app, dict(app.extracts, bom=_multi_bom(app))).status_code == 200
    engine = calculate(app)

    production = next(row for row in engine.results[LineType.PRODUCTION_PLAN.value]
                      if row.material_number == 'M1').values
    requirement = next(row for row in engine.results[LineType.DEPENDENT_REQUIREMENTS.value]
                       if row.material_number == 'M1' and row.aux_column == 'M2')
    assert float(requirement.aux_2_column) == pytest.approx(0.12)
    assert requirement.values == pytest.approx({p: v * 0.12 for p, v in production.items()})
    assert any(v for v in production.values())


def test_a_calculation_takes_the_horizon_a_rebuild_will_take(app):
    """Finding 5: a calculation used the horizon of the request (6) and a
    rebuild after a restart the master data's (3)."""
    assert upload(app, app.extracts).status_code == 200

    engine = calculate(app, months_forecast=6)

    assert len(engine.data.periods) == 3
    assert app.sessions[app.get_active_session_id()]['parameters']['months_forecast'] == 3


def _forecast_engine(periods, columns, first, align, months_actuals=1):
    data = SimpleNamespace(periods=periods, forecasts={}, materials={},
                           forecast_first_period=first, forecast_periods=columns,
                           config=SimpleNamespace(forecast_align_to_month=align))
    return ForecastEngine(data, months_actuals=months_actuals, months_forecast=len(periods))


def test_uncovered_periods_follow_the_month_each_planning_period_reads():
    columns = ['2025-11', '2025-12', '2026-01', '2026-02']
    periods = ['2026-01', '2026-02', '2026-03']

    aligned = _forecast_engine(periods, columns, '2025-11', align=True)
    # Positional mode: period i reads column first + actuals + 1 + i, here
    # 2026-01, 2026-02, 2026-03 with one month of actuals ...
    positional = _forecast_engine(periods, columns, '2025-11', align=False)
    # ... and 2025-12, 2026-01, 2026-02 without actuals: all present.
    positional_covered = _forecast_engine(periods, columns, '2025-11', align=False,
                                          months_actuals=0)

    assert aligned.uncovered_periods() == ['2026-03']
    assert positional.uncovered_periods() == ['2026-03']
    assert positional_covered.uncovered_periods() == []


def test_no_recorded_month_columns_means_nothing_to_report():
    assert _forecast_engine(['2026-01'], [], None, align=True).uncovered_periods() == []
    assert _forecast_engine([], ['2026-01'], '2026-01', align=True).uncovered_periods() == []


# ---------------------------------------------------------------------------
# After calculating, and the error text
# ---------------------------------------------------------------------------

def test_results_payload_carries_the_forecast_summary():
    summary = {'materials': 3, 'text': 'Forecast: 3 materialen'}
    engine = SimpleNamespace(
        data=SimpleNamespace(periods=['2025-01'], master_consistency_warnings=[],
                             load_warnings=[], forecast_summary=summary),
        results={}, value_results={})
    flask_app = Flask(__name__)
    flask_app.register_blueprint(create_read_blueprint(
        lambda: ({'id': 's1'}, engine), lambda row: {}, lambda current_engine: {}))

    payload = flask_app.test_client().get('/api/results').get_json()

    assert payload['forecast_summary'] == summary


def test_a_forecast_refusal_reaches_the_planner_unwrapped():
    message = "Forecast niet ingelezen. Op blad 'Blad1' staan maandkolommen, maar ..."

    payload = classify_upload_exception(ForecastLayoutError(message), 'inlezen extract-bestanden')

    assert payload['error'] == message
    assert payload['error_kind'] == 'forecast_layout'
    assert payload['exception'] == 'ForecastLayoutError'


# ---------------------------------------------------------------------------
# The single-workbook reader: parsing untouched, findings recorded
# ---------------------------------------------------------------------------

def _forecast_sheet(monkeypatch, rows):
    """Serve `rows` (header first) as the workbook's 'Forecast sheet'."""
    def read_excel(*_args, header=0, **_kwargs):
        if header is None:
            return pd.DataFrame(rows)
        return pd.DataFrame(rows[1:], columns=rows[0])
    monkeypatch.setattr(pd, 'read_excel', read_excel)


def test_the_workbook_reader_records_its_summary(monkeypatch):
    loader = _loader()
    _forecast_sheet(monkeypatch, [
        ['Material number', '2025/M11', '2025/M12', '2026/M1'],
        [600000001, 1.0, 2.0, 3.0],
        [600000002, 4.0, 5.0, 6.0],
    ])

    loader._load_forecasts()

    assert loader.forecasts == {'600000001': {'2025-11': 1.0, '2025-12': 2.0, '2026-01': 3.0},
                                '600000002': {'2025-11': 4.0, '2025-12': 5.0, '2026-01': 6.0}}
    assert loader.forecast_periods == ['2025-11', '2025-12', '2026-01']
    summary = loader.forecast_summary
    assert (summary['sheet'], summary['material_column']) == ('Forecast sheet', 'Material number')
    assert (summary['materials'], summary['unknown'], summary['volume_total']) == (2, 2, 21.0)
    assert getattr(loader, 'load_warnings', []) == []


@pytest.mark.parametrize('rows, expected', [
    ([['Material number', 'okt-25', 'nov-25'], [600000001, 1.0, 2.0]], 'geen maandkolommen'),
    ([['Materiaal', '2025/M11', '2025/M12'], [600000001, 1.0, 2.0]], 'geen materiaalregels'),
])
def test_the_workbook_reader_says_why_it_read_no_forecast(monkeypatch, rows, expected):
    loader = _loader()
    _forecast_sheet(monkeypatch, rows)

    loader._load_forecasts()

    messages = [w['message'] for w in loader.load_warnings if w['source'] == 'Forecast']
    assert len(messages) == 1 and expected in messages[0]
