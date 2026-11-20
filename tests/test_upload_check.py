"""The check a planner approves before an upload becomes a session.

A planner once got a plan that started in the wrong month: the planning month
is not in the forecast file, it was whatever stood on the page, and nothing
showed it before the session existed. The upload can now be sent as a preview
(read everything, store nothing, answer with what was read) and then as a
commit that only goes ahead when what it reads is what was approved.

Pinned here: the pieces of that check, the three modes of the upload route,
and the one refusal that became a choice (which sheet holds the forecast).
"""

import hashlib
import json
import os
from datetime import datetime
from types import SimpleNamespace

import pytest

from modules.data_loader import FORECAST_SHEET_KEY
from modules.forecast_engine import ForecastEngine
from modules.forecast_table import (
    ForecastLayoutError, Sheet, label_name, read_forecast_table, sheet_options,
)
from modules.models import LineType, Material, PlanningConfig, ProductType
from modules.master_data import serialize_master
from tests.master_fixtures import fake_master_loader
from tests.test_forecast_upload import (  # noqa: F401 - app is a fixture
    CONFLICTING, STANDARD, UNREADABLE, app, calculate, demand, forecast_workbook,
)
from tests.test_routes_master_data import store_env  # noqa: F401 - fixture
from ui import master_store, upload_check

pytestmark = pytest.mark.no_fixture

MONTHS = ['2025/M11', '2025/M12', '2026/M01', '2026/M02', '2026/M03']
TABLE = [['Product Number Name'] + MONTHS, ['M1 - Parent', 90.0, 95.0, 100.0, 110.0, 120.0]]
OTHER = [['Product Number Name'] + MONTHS, ['M1 - Parent', 1.0, 2.0, 3.0, 4.0, 5.0]]
ROLES = ('bom', 'routing', 'stock', 'forecast')


# ---------------------------------------------------------------------------
# The reader: a sheet the planner chose
# ---------------------------------------------------------------------------

def test_two_sheets_with_a_table_and_neither_called_blad1_are_not_ranked():
    with pytest.raises(ForecastLayoutError, match='Meer dan één blad'):
        read_forecast_table([Sheet('Sheet1', TABLE), Sheet('Sheet2', OTHER)])


@pytest.mark.parametrize('chosen, first_value', [('Sheet1', 90.0), ('Sheet2', 1.0)])
def test_the_chosen_sheet_is_read(chosen, first_value):
    table = read_forecast_table([Sheet('Sheet1', TABLE), Sheet('Sheet2', OTHER)], sheet=chosen)

    assert table.sheet == chosen
    assert table.rows[0].values['2025-11'] == first_value
    assert table.warnings == [] and table.blocking == []


def test_a_choice_goes_before_the_sheet_called_blad1():
    table = read_forecast_table([Sheet('Blad1', TABLE), Sheet('Blad2', OTHER)], sheet='Blad2')

    assert table.sheet == 'Blad2' and table.rows[0].values['2026-03'] == 5.0


def test_a_chosen_sheet_that_is_not_in_the_workbook_is_refused_with_the_sheets_there_are():
    with pytest.raises(ForecastLayoutError) as refused:
        read_forecast_table([Sheet('Blad1', TABLE), Sheet('Notities', [['tekst']])], sheet='Blad2')

    message = str(refused.value)
    assert "gekozen blad 'Blad2' staat niet in het forecastbestand" in message
    assert "'Blad1', 'Notities'" in message


@pytest.mark.parametrize('spelling', ['blad2', 'Blad2 ', ' Blad2'])
def test_the_name_of_a_chosen_sheet_is_matched_to_the_letter(spelling):
    """A choice is never guessed at: another spelling is another sheet, and
    reading the table on Blad1 instead would be reading what was not chosen."""
    with pytest.raises(ForecastLayoutError, match='staat niet in het forecastbestand'):
        read_forecast_table([Sheet('Blad1', TABLE), Sheet('Blad2', OTHER)], sheet=spelling)


def test_a_chosen_sheet_without_months_is_refused_and_no_other_sheet_is_read():
    with pytest.raises(ForecastLayoutError) as refused:
        read_forecast_table([Sheet('Blad1', TABLE), Sheet('Notities', [['tekst', 1]])],
                            sheet='Notities')

    assert "gekozen blad 'Notities' bevat geen kopregel met maanden" in str(refused.value)


def test_a_chosen_sheet_whose_table_cannot_be_read_gives_its_own_diagnosis():
    with pytest.raises(ForecastLayoutError) as refused:
        read_forecast_table([Sheet('Blad1', TABLE), Sheet('Kapot', UNREADABLE)], sheet='Kapot')

    assert "Op blad 'Kapot' staan maandkolommen" in str(refused.value)
    assert 'geen kolom met materiaalnummers' in str(refused.value)


def test_reading_a_chosen_sheet_that_is_hidden_is_reported():
    table = read_forecast_table([Sheet('Blad1', TABLE), Sheet('Blad2', OTHER, hidden=True)],
                                sheet='Blad2')

    assert table.warnings == ["De forecast is van het verborgen blad 'Blad2' gelezen."]


def test_a_broken_sheet_next_to_the_chosen_one_does_not_matter():
    table = read_forecast_table([Sheet('Kapot', UNREADABLE), Sheet('Goed', TABLE)], sheet='Goed')

    assert table.sheet == 'Goed' and len(table.rows) == 1


def test_sheet_options_say_what_every_sheet_holds():
    # M2 stands twice with the same volumes: three rows, two materials.
    child = ['M2 - Child', 1.0, 1.0, 1.0, 1.0, 1.0]
    two_rows = TABLE + [child, child]

    options = sheet_options([Sheet('Blad1', two_rows), Sheet('Kapot', UNREADABLE, hidden=True),
                             Sheet('Notities', [['tekst']]), Sheet('Leeg', [])])

    assert options[0] == {'name': 'Blad1', 'hidden': False, 'table': True, 'problem': '',
                          'materials': 2, 'months': 5, 'first_period': '2025-11',
                          'last_period': '2026-03'}
    assert (options[1]['name'], options[1]['hidden'], options[1]['table']) == ('Kapot', True, False)
    assert 'geen kolom met materiaalnummers' in options[1]['problem']
    assert options[2] == {'name': 'Notities', 'hidden': False, 'table': False, 'problem': ''}
    assert options[3] == {'name': 'Leeg', 'hidden': False, 'table': False, 'problem': ''}


def test_a_sheet_offered_as_readable_is_read_when_chosen():
    """The options come from the reader itself: what they offer, the reader reads."""
    sheets = [Sheet('A', TABLE), Sheet('B', UNREADABLE), Sheet('C', OTHER)]

    for option in sheet_options(sheets):
        if option['table']:
            assert read_forecast_table(sheets, sheet=option['name']).sheet == option['name']
        elif option['problem']:
            with pytest.raises(ForecastLayoutError):
                read_forecast_table(sheets, sheet=option['name'])


@pytest.mark.parametrize('label, name', [
    ('M-0001 - Materiaal A', 'Materiaal A'),
    ('ABC#DEF_T-0001XY_0101 - Product X - PO', 'Product X - PO'),
    ('M-0001', ''),
    ('M-0001 -Mat', ''),
])
def test_the_name_in_a_material_label(label, name):
    assert label_name(label) == name


# ---------------------------------------------------------------------------
# The engine: which month of the file a planning month reads
# ---------------------------------------------------------------------------

def _engine(periods, forecasts, first, aligned, months_actuals):
    materials = {code: Material(material_number=code, name=code,
                                product_type=ProductType.BULK_PRODUCT, product_family='FAM')
                 for code in forecasts}
    data = SimpleNamespace(periods=periods, forecasts=forecasts, materials=materials,
                           forecast_first_period=first,
                           forecast_periods=sorted({m for v in forecasts.values() for m in v}),
                           config=SimpleNamespace(forecast_align_to_month=aligned))
    return ForecastEngine(data, months_actuals=months_actuals, months_forecast=len(periods))


@pytest.mark.parametrize('aligned, months_actuals, expected', [
    (True, 1, ['2026-01', '2026-02', '2026-03']),
    (True, 0, ['2026-01', '2026-02', '2026-03']),
    (False, 1, ['2026-01', '2026-02', '2026-03']),     # 2025-11 + 1 + 1
    (False, 0, ['2025-12', '2026-01', '2026-02']),     # 2025-11 + 0 + 1
    (False, 3, ['2026-03', '2026-04', '2026-05']),
])
def test_source_months_are_the_months_the_demand_line_reads(aligned, months_actuals, expected):
    """The check tells the planner which column a planning month reads. That
    must be the column the calculation takes, in both modes."""
    periods = ['2026-01', '2026-02', '2026-03']
    months = ['2025-11', '2025-12', '2026-01', '2026-02', '2026-03', '2026-04', '2026-05']
    forecasts = {'M1': {month: float(index + 1) for index, month in enumerate(months)}}
    engine = _engine(periods, forecasts, '2025-11', aligned, months_actuals)

    sources = ForecastEngine.source_months(periods, aligned, '2025-11', months_actuals)
    row = engine.calculate()[0]

    assert sources == expected
    assert [row.values[period] for period in periods] == [forecasts['M1'][m] for m in sources]


def test_without_a_first_column_the_position_cannot_be_told():
    assert ForecastEngine.source_months(['2026-01'], False, None, 1) == []
    assert ForecastEngine.source_months(['2026-01'], True, None, 1) == ['2026-01']


# ---------------------------------------------------------------------------
# The pieces of a check
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('text, expected', [
    ('2026-10', datetime(2026, 10, 1)), ('2026/10', datetime(2026, 10, 1)),
    (' 2026-01 ', datetime(2026, 1, 1)),
    ('2026-13', None), ('oktober 2026', None), ('', None), (None, None), ('2026', None),
])
def test_a_planning_month_is_read_the_way_the_engine_reads_it(text, expected):
    assert upload_check.parse_planning_month(text) == expected


def _loader(rows=None, columns=None, materials=None, first='2025-11', aligned=True, actuals=1):
    """A stand-in for what the loader holds after reading the forecast."""
    known = {'M1': SimpleNamespace(name='Parent', is_active=True),
             'M2': SimpleNamespace(name='Child', is_active=True)}
    return SimpleNamespace(
        config=PlanningConfig(initial_date=datetime(2026, 1, 1), forecast_months=3,
                              forecast_align_to_month=aligned),
        materials=known if materials is None else materials,
        forecast_file_rows=rows if rows is not None else {
            'M1': {'name': 'Parent', 'values': {'2025-11': 90.0, '2026-01': 100.0, '2026-02': 110.0,
                                                '2026-03': 120.0}}},
        forecast_periods=columns if columns is not None else ['2025-11', '2025-12', '2026-01',
                                                              '2026-02', '2026-03'],
        forecast_first_period=first, forecast_actuals_months=actuals,
        forecast_summary={'materials': 1, 'text': 'Forecast: 1 materiaal'})


def test_the_plan_starts_in_the_month_that_was_asked_for():
    planning, refusals = upload_check.planning_check(_loader(), '2026-02', '2026-02', 12, 2)

    assert refusals == []
    assert planning == {
        'planning_month': '2026-02', 'requested': True, 'master_planning_month': '2026-01',
        'months_actuals': 12, 'months_forecast': 2, 'periods': ['2026-02', '2026-03'],
        'sources': ['2026-02', '2026-03'], 'aligned': True, 'uncovered': []}


def test_without_a_request_the_plan_starts_where_the_master_data_says():
    planning, refusals = upload_check.planning_check(_loader(), '', '2026-01', 1, 3)

    assert refusals == []
    assert (planning['planning_month'], planning['requested']) == ('2026-01', False)
    assert planning['periods'] == ['2026-01', '2026-02', '2026-03']


def test_planning_months_without_a_column_in_the_file_are_named():
    planning, _ = upload_check.planning_check(_loader(), '2026-02', '2026-02', 1, 4)

    assert planning['periods'] == ['2026-02', '2026-03', '2026-04', '2026-05']
    assert planning['uncovered'] == ['2026-04', '2026-05']


def test_without_month_alignment_the_check_shows_the_column_that_is_really_read():
    """Month alignment off: planning month i reads the column actuals + 1 + i
    places after the first. A file that starts a month late shifts every
    month, and its last planning month falls off the end."""
    planning, _ = upload_check.planning_check(
        _loader(first='2025-12', aligned=False, actuals=1), '2026-01', '2026-01', 1, 3)

    assert planning['aligned'] is False
    assert planning['sources'] == ['2026-02', '2026-03', '2026-04']
    assert planning['uncovered'] == ['2026-03']       # reads 2026-04, which has no column


def test_the_position_follows_the_actuals_of_the_master_data_not_those_on_screen():
    """The engine anchors the position on the master data's own number of
    actuals months. The field on the page does not move it, so it must not
    move what the check shows either."""
    planning, _ = upload_check.planning_check(
        _loader(first='2025-11', aligned=False, actuals=1), '2026-01', '2026-01', 12, 3)

    assert planning['months_actuals'] == 12
    assert planning['sources'] == ['2026-01', '2026-02', '2026-03']


def test_no_recorded_columns_gives_nothing_to_report_as_uncovered():
    planning, _ = upload_check.planning_check(_loader(columns=[]), '', '2026-01', 1, 3)

    assert planning['uncovered'] == []


def test_a_planning_month_that_is_no_month_refuses_the_check():
    planning, refusals = upload_check.planning_check(_loader(), '2026-13', '2026-13', 1, 3)

    assert refusals == ["De planningsmaand '2026-13' is geen geldige maand (verwacht JJJJ-MM)."]
    assert planning['planning_month'] == '2026-01'       # shown: what the engine would fall back on


@pytest.mark.parametrize('horizon', [0, None, -2])
def test_a_horizon_of_nothing_keeps_the_horizon_of_the_master_data(horizon):
    planning, _ = upload_check.planning_check(_loader(), '', '2026-01', 1, horizon)

    assert planning['months_forecast'] == 3 and len(planning['periods']) == 3


def test_the_forecast_check_holds_file_totals_planned_totals_and_what_is_left_out():
    rows = {
        'M1': {'name': 'Parent', 'values': {'2026-01': 100.0, '2026-02': 110.0}},
        'M2': {'name': '', 'values': {'2026-01': 5.0}},
        'X9': {'name': 'Nieuw product', 'values': {'2025-12': 50.0, '2026-01': 7.0, '2026-02': 1.0}},
        'OLD': {'name': 'Uit assortiment', 'values': {'2026-02': 2.5}},
    }
    materials = {'M1': SimpleNamespace(name='Parent', is_active=True),
                 'M2': SimpleNamespace(name='Child', is_active=True),
                 'OLD': SimpleNamespace(name='Master name', is_active=False)}
    loader = _loader(rows=rows, materials=materials)

    check = upload_check.forecast_check(loader, ['2026-01', '2026-02', '2026-04'],
                                        ['2026-01', '2026-02', '2026-04'])

    assert check['months'] == [
        {'period': '2026-01', 'source': '2026-01', 'in_file': True,
         'total_file': 112.0, 'total_planned': 105.0},
        {'period': '2026-02', 'source': '2026-02', 'in_file': True,
         'total_file': 113.5, 'total_planned': 110.0},
        {'period': '2026-04', 'source': '2026-04', 'in_file': False,
         'total_file': 0.0, 'total_planned': 0.0}]
    assert check['not_planned'] == [
        {'code': 'X9', 'name': 'Nieuw product', 'reason': 'unknown',
         'volume_plan': 8.0, 'volume_file': 58.0},
        {'code': 'OLD', 'name': 'Uit assortiment', 'reason': 'inactive',
         'volume_plan': 2.5, 'volume_file': 2.5}]
    assert check['not_planned_omitted'] == {'count': 0, 'volume_plan': 0.0}
    assert check['summary'] == loader.forecast_summary
    # What is planned and what is left out add up to the file, month by month.
    for month in check['months']:
        left_out = sum(rows[item['code']]['values'].get(month['source'], 0.0)
                       for item in check['not_planned'])
        assert month['total_file'] == pytest.approx(month['total_planned'] + left_out)


def test_the_totals_of_a_planning_month_are_those_of_the_column_it_reads():
    rows = {'M1': {'name': '', 'values': {'2026-01': 100.0, '2026-02': 7.0}},
            'X9': {'name': '', 'values': {'2026-01': 50.0, '2026-02': 3.0}}}

    check = upload_check.forecast_check(_loader(rows=rows), ['2026-01'], ['2026-02'])

    assert check['months'] == [{'period': '2026-01', 'source': '2026-02', 'in_file': True,
                                'total_file': 10.0, 'total_planned': 7.0}]
    assert check['not_planned'][0]['volume_plan'] == 3.0


def test_counts_are_of_items_not_of_materials():
    loader = SimpleNamespace(materials={'M1': 1, 'M2': 2}, bom=['a', 'b', 'c'],
                             routing={'M1': ['step 1', 'step 2'], 'M2': ['step 1']},
                             machines={'P1': 1}, stock_levels={'M1': 5.0})

    assert upload_check.counts(loader) == {'materials': 2, 'bom_items': 3, 'routing_items': 3,
                                           'machines': 1, 'stock_materials': 1}


def test_what_is_left_out_is_ordered_by_size_and_a_negative_volume_counts_as_large():
    rows = {'A': {'name': '', 'values': {'2026-01': 1.0}},
            'B': {'name': '', 'values': {'2026-01': -40.0}},
            'C': {'name': '', 'values': {'2026-01': 3.0}},
            'D': {'name': '', 'values': {'2025-11': 9.0}}}

    check = upload_check.forecast_check(_loader(rows=rows, materials={}), ['2026-01'], ['2026-01'])

    assert [item['code'] for item in check['not_planned']] == ['B', 'C', 'A', 'D']


def test_a_material_the_master_names_but_the_file_does_not_gets_the_master_name():
    rows = {'OLD': {'name': '', 'values': {'2026-01': 1.0}}}
    materials = {'OLD': SimpleNamespace(name='Master name', is_active=False)}

    check = upload_check.forecast_check(_loader(rows=rows, materials=materials), ['2026-01'],
                                        ['2026-01'])

    assert check['not_planned'][0]['name'] == 'Master name'


def test_a_long_list_of_left_out_materials_is_cut_with_its_count_and_volume(monkeypatch):
    monkeypatch.setattr(upload_check, 'MAX_LISTED', 2)
    rows = {code: {'name': '', 'values': {'2026-01': float(volume)}}
            for code, volume in (('A', 10), ('B', 8), ('C', 3), ('D', 2))}

    check = upload_check.forecast_check(_loader(rows=rows, materials={}), ['2026-01'], ['2026-01'])

    assert [item['code'] for item in check['not_planned']] == ['A', 'B']
    assert check['not_planned_omitted'] == {'count': 2, 'volume_plan': 5.0}


def test_missing_data_is_named_in_the_planners_words():
    text = upload_check.missing_data_refusal(['forecasts', 'machines', 'iets_nieuws'])

    assert text == ("De upload mist verplichte gegevens: forecast, machines (masterdata), "
                    "iets_nieuws. Controleer of alle verwachte bladen en kolommen aanwezig zijn.")


def test_the_staging_folder_is_taken_out_of_a_message(tmp_path):
    folder = tmp_path / '_staging_abc'
    message = f"Bestand {folder}{os.sep}forecast.xlsx en {str(folder).replace(os.sep, '/')}/bom.xlsx"

    assert upload_check.without_path(message, folder) == 'Bestand forecast.xlsx en bom.xlsx'
    assert upload_check.without_path('Niets te doen', folder) == 'Niets te doen'


def _write(path, content):
    path.write_bytes(content)
    return str(path)


def test_replaced_files_are_the_same_named_files_a_session_still_reads(tmp_path):
    upload_dir, staging = tmp_path / 'uploads', tmp_path / 'staging'
    upload_dir.mkdir(), staging.mkdir()
    staged = {role: _write(staging / f'{role}.xlsx', role.encode()) for role in ROLES}
    saved = {role: str(upload_dir / f'{role}.xlsx') for role in ROLES}
    _write(upload_dir / 'bom.xlsx', b'bom')                   # same bytes as the new one
    _write(upload_dir / 'forecast.xlsx', b'older forecast')   # other bytes
    _write(upload_dir / 'stock.xlsx', b'nobody reads this')
    sessions = {
        # The sheet choice is no path: a value that happens to look like one
        # (here the stock file) does not make this session a reader of it.
        's2': {'custom_name': 'Oktober', 'filename': 'bom.xlsx', 'file_path': '',
               'extract_files': {'bom': saved['bom'], 'forecast': saved['forecast'].upper(),
                                 FORECAST_SHEET_KEY: saved['stock']}},
        's1': {'custom_name': None, 'filename': 'kopie.xlsx', 'file_path': '',
               'extract_files': {'forecast': saved['forecast']}},
        's3': {'custom_name': 'Werkboek', 'file_path': str(tmp_path / 'elders.xlsm')},
        # Points at a routing file that is no longer on disk: nothing to replace.
        's4': {'custom_name': 'Weg', 'file_path': '', 'extract_files': {'routing': saved['routing']}},
    }

    replaced = upload_check.replaced_files(staged, saved, sessions)

    assert replaced == [
        {'role': 'bom', 'filename': 'bom.xlsx', 'identical': True,
         'session_ids': ['s2'], 'sessions': ['Oktober']},
        {'role': 'forecast', 'filename': 'forecast.xlsx', 'identical': False,
         'session_ids': ['s1', 's2'], 'sessions': ['kopie.xlsx', 'Oktober']}]


def test_a_workbook_session_reading_the_same_file_counts_as_a_reader(tmp_path):
    staged = {role: _write(tmp_path / f'new_{role}.xlsx', b'new') for role in ROLES}
    saved = {role: _write(tmp_path / f'{role}.xlsx', b'old') for role in ROLES}
    sessions = {'w': {'custom_name': 'Werkboek', 'file_path': saved['stock']}}

    replaced = upload_check.replaced_files(staged, saved, sessions)

    assert [(item['role'], item['session_ids']) for item in replaced] == [('stock', ['w'])]


def _source(master_data, version=1, file_path=None):
    return SimpleNamespace(kind='store', label=f'app-masterdata (v{version})', version=version,
                           master_data=master_data, file_path=file_path)


def test_master_data_is_identified_by_its_content_not_by_its_version_number(tmp_path):
    """A fresh import starts counting at 1 again: two different masters can
    both be 'v1'."""
    first = upload_check.master_identity(_source({'materials': [{'name': 'Parent'}]}))
    same = upload_check.master_identity(_source({'materials': [{'name': 'Parent'}]}))
    other = upload_check.master_identity(_source({'materials': [{'name': 'Renamed'}]}))

    assert first == same and first != other
    assert (first['version'], other['version']) == (1, 1)

    workbook = tmp_path / 'master.xlsm'
    workbook.write_bytes(b'one')
    by_file = upload_check.master_identity(_source(None, file_path=str(workbook)))
    workbook.write_bytes(b'two')
    assert upload_check.master_identity(_source(None, file_path=str(workbook))) != by_file
    assert 'content' not in by_file and 'file' not in first


def test_the_settings_the_loader_was_given_are_part_of_the_identity():
    source = _source({'materials': []})

    plain = upload_check.master_identity(source)
    assert plain == upload_check.master_identity(source, {})
    assert plain != upload_check.master_identity(source, {'forecast_align_to_month': False})
    # Keys that cannot be sorted do not break the check.
    assert upload_check.master_identity(source, {1: 'a', 'b': 2})['settings']


def _check(**changes):
    base = dict(
        files=[{'role': 'forecast', 'filename': 'fc.xlsx', 'size': 3, 'sha256': 'aa'}],
        refusals=[], staging='x', forecast_sheet=None,
        sheets=[{'name': 'Blad1', 'table': True}],
        warnings=[{'source': 'Forecast', 'message': 'let op'}],
        replaces=[{'role': 'forecast', 'filename': 'fc.xlsx', 'identical': False,
                   'session_ids': ['s1'], 'sessions': ['Oktober']}],
        master={'kind': 'store', 'label': 'app-masterdata (v3)', 'version': 3,
                'content': 'c' * 64, 'settings': 's' * 64})
    base.update(changes)
    return upload_check.build_check(**base)


def test_a_check_is_accepted_when_nothing_refuses_it():
    assert _check()['accepted'] is True
    refused = _check(refusals=['Forecast niet ingelezen.'])
    assert refused['accepted'] is False and refused['refusals'] == ['Forecast niet ingelezen.']


def test_the_digest_is_the_sha256_of_what_the_approval_is_bound_to():
    check = _check()

    assert check['digest'] == upload_check.digest_of(check)
    assert len(check['digest']) == 64 and int(check['digest'], 16) >= 0
    assert _check()['digest'] == check['digest']


@pytest.mark.parametrize('change', [
    dict(files=[{'role': 'forecast', 'filename': 'fc.xlsx', 'size': 3, 'sha256': 'bb'}]),
    dict(files=[{'role': 'forecast', 'filename': 'andere.xlsx', 'size': 3, 'sha256': 'aa'}]),
    dict(refusals=['Forecast niet ingelezen.']),
    dict(forecast_sheet='Blad2'),
    dict(warnings=[]),
    dict(warnings=[{'source': 'Forecast', 'message': 'iets anders'}]),
    dict(replaces=[]),
    dict(replaces=[{'role': 'forecast', 'filename': 'fc.xlsx', 'identical': True,
                    'session_ids': ['s1'], 'sessions': ['Oktober']}]),
    dict(replaces=[{'role': 'forecast', 'filename': 'fc.xlsx', 'identical': False,
                    'session_ids': ['s1', 's2'], 'sessions': ['Oktober', 'Kopie']}]),
    # Other master data under the same version number, and other settings.
    dict(master={'kind': 'store', 'label': 'app-masterdata (v3)', 'version': 3,
                 'content': 'd' * 64, 'settings': 's' * 64}),
    dict(master={'kind': 'store', 'label': 'app-masterdata (v3)', 'version': 3,
                 'content': 'c' * 64, 'settings': 't' * 64}),
    dict(master={'kind': 'legacy_file', 'label': 'legacy masterbestand (m.xlsm)', 'version': None,
                 'file': 'f' * 64, 'settings': 's' * 64}),
])
def test_a_change_in_what_is_read_or_stored_changes_the_digest(change):
    assert _check(**change)['digest'] != _check()['digest']


@pytest.mark.parametrize('change', [
    # A session was renamed: the same files are replaced for the same sessions.
    dict(replaces=[{'role': 'forecast', 'filename': 'fc.xlsx', 'identical': False,
                    'session_ids': ['s1'], 'sessions': ['November']}]),
    # The same master data imported again: a new number, the same content.
    dict(master={'kind': 'store', 'label': 'app-masterdata (v4)', 'version': 4,
                 'content': 'c' * 64, 'settings': 's' * 64}),
    # The random name of the staging folder.
    dict(staging='y'),
    # The list of sheets is for choosing only; the choice itself is in the digest.
    dict(sheets=[]),
])
def test_what_is_only_a_name_on_screen_does_not_change_the_digest(change):
    assert _check(**change)['digest'] == _check()['digest']


def _full_check():
    """A check with every part filled in."""
    rows = {'M1': {'name': 'Parent', 'values': {'2026-01': 100.0, '2026-02': 110.0}},
            'X9': {'name': 'Nieuw', 'values': {'2026-01': 7.0}}}
    loader = _loader(rows=rows)
    loader.bom, loader.routing, loader.machines, loader.stock_levels = ['a'], {'M1': ['s']}, {'P': 1}, {'M1': 1.0}
    loader.master_consistency_warnings = [{'material': 'X9', 'material_name': '', 'issue': 'missing',
                                           'referenced_in': ['forecast']}]
    planning, _ = upload_check.planning_check(loader, '2026-01', '2026-01', 1, 2)
    return _check(loader=loader, planning=planning)


def _set(check, path, value):
    target = check
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value


@pytest.mark.parametrize('path', [
    ('accepted',), ('refusals',), ('forecast_sheet',),
    ('files', 0, 'role'), ('files', 0, 'filename'), ('files', 0, 'sha256'),
    ('counts', 'materials'), ('counts', 'bom_items'), ('counts', 'routing_items'),
    ('counts', 'machines'), ('counts', 'stock_materials'),
    ('forecast', 'summary', 'materials'),
    ('forecast', 'months', 0, 'source'), ('forecast', 'months', 0, 'in_file'),
    ('forecast', 'months', 1, 'total_file'), ('forecast', 'months', 1, 'total_planned'),
    ('forecast', 'not_planned', 0, 'code'), ('forecast', 'not_planned', 0, 'volume_plan'),
    ('forecast', 'not_planned_omitted', 'count'),
    ('planning', 'planning_month'), ('planning', 'months_actuals'), ('planning', 'months_forecast'),
    ('planning', 'periods'), ('planning', 'sources'), ('planning', 'aligned'),
    ('planning', 'uncovered'), ('planning', 'requested'),
    ('warnings', 0, 'source'), ('warnings', 0, 'message'),
    ('consistency', 0, 'issue'),
    ('replaces', 0, 'role'), ('replaces', 0, 'filename'), ('replaces', 0, 'identical'),
    ('replaces', 0, 'session_ids'),
    ('master', 'kind'), ('master', 'content'), ('master', 'settings'), ('master', 'file'),
])
def test_every_part_of_what_was_read_is_in_the_digest(path):
    check = _full_check()
    before = upload_check.digest_of(check)

    _set(check, path, 'iets anders')

    assert upload_check.digest_of(check) != before


@pytest.mark.parametrize('path', [('replaces', 0, 'sessions'), ('sheets',), ('files', 0, 'size'),
                                  ('master', 'label'), ('master', 'version')])
def test_what_is_for_the_screen_only_is_not_in_the_digest(path):
    """A session's name, the list of sheets to choose from, the size of a file
    and the label and version number of the master data: none of them says
    what is stored or how it reads. The content of a file and of the master
    data is in the digest through its hash."""
    check = _full_check()
    before = upload_check.digest_of(check)

    _set(check, path, 'iets anders')

    assert upload_check.digest_of(check) == before


def test_a_message_that_names_the_staging_folder_does_not_tie_the_digest_to_it(tmp_path):
    first, second = tmp_path / '_staging_1', tmp_path / '_staging_2'

    def check(folder):
        return _check(staging=folder, warnings=[
            {'source': 'Stock', 'message': f'Onleesbaar: {folder}{os.sep}stock.xlsx'}])

    assert check(first)['warnings'] == [{'source': 'Stock', 'message': 'Onleesbaar: stock.xlsx'}]
    assert check(first)['digest'] == check(second)['digest']


def test_a_refusal_that_names_the_staging_folder_does_not_tie_the_digest_to_it_either(tmp_path):
    first, second = tmp_path / '_staging_1', tmp_path / '_staging_2'

    def check(folder):
        return _check(staging=folder, refusals=[f'Niet leesbaar: {folder}{os.sep}forecast.xlsx'])

    assert check(first)['refusals'] == ['Niet leesbaar: forecast.xlsx']
    assert check(first)['digest'] == check(second)['digest']


def test_the_planning_month_and_the_month_totals_are_part_of_the_digest():
    def check(month, volume=100.0):
        loader = _loader(rows={'M1': {'name': 'Parent', 'values': {'2026-01': volume,
                                                                   '2026-02': 110.0}}})
        loader.bom, loader.routing, loader.machines, loader.stock_levels = [], {}, {}, {}
        planning, _ = upload_check.planning_check(loader, month, month, 1, 1)
        return _check(loader=loader, planning=planning)

    assert check('2026-01')['digest'] == check('2026-01')['digest']
    assert check('2026-01')['digest'] != check('2026-02')['digest']
    assert check('2026-01')['digest'] != check('2026-01', volume=101.0)['digest']


def test_a_session_stores_the_four_paths_and_the_chosen_sheet_only_when_there_is_one():
    paths = {role: f'/uploads/{role}.xlsx' for role in ROLES}

    assert upload_check.session_extract_files(paths, None) == paths
    assert upload_check.session_extract_files(paths, '') == paths
    assert upload_check.session_extract_files(paths, 'Sheet2') == dict(paths, forecast_sheet='Sheet2')
    assert FORECAST_SHEET_KEY not in paths          # the paths given are not changed


# ---------------------------------------------------------------------------
# The upload route: preview, commit, and the upload as it always was
# ---------------------------------------------------------------------------

def post(app, files=None, names=None, **fields):
    """Post the four extracts with extra form fields. `files` replaces paths
    per role, `names` the file names they are sent under."""
    paths = dict(app.extracts, **(files or {}))
    handles = {role: open(path, 'rb') for role, path in paths.items()}
    try:
        data = {f'{role}_file': (handle, (names or {}).get(role, f'{role}_extract.xlsx'))
                for role, handle in handles.items()}
        data.update(fields)
        return app.client.post('/api/upload', content_type='multipart/form-data', data=data)
    finally:
        for handle in handles.values():
            handle.close()


def preview(app, **kwargs):
    response = post(app, preview='1', **kwargs)
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert set(body) == {'preview'}
    return body['preview']


def stored_files(app):
    if not app.upload_path.exists():
        return {}
    return {path.name: path.read_bytes() for path in app.upload_path.iterdir()}


def sha256(path):
    with open(path, 'rb') as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def test_a_preview_answers_with_what_was_read(app):
    check = preview(app)

    assert check['accepted'] is True and check['refusals'] == []
    assert check['files'] == [
        {'role': role, 'filename': f'{role}_extract.xlsx',
         'size': os.path.getsize(app.extracts[role]), 'sha256': sha256(app.extracts[role])}
        for role in ROLES]
    assert check['counts'] == {'materials': 2, 'bom_items': 1, 'routing_items': 1, 'machines': 1,
                               'stock_materials': 2}
    assert check['planning'] == {
        'planning_month': '2026-01', 'requested': False, 'master_planning_month': '2026-01',
        'months_actuals': 1, 'months_forecast': 3,
        'periods': ['2026-01', '2026-02', '2026-03'],
        'sources': ['2026-01', '2026-02', '2026-03'], 'aligned': True, 'uncovered': []}
    summary = check['forecast']['summary']
    assert (summary['sheet'], summary['material_column'], summary['sheet_chosen']) == (
        'Blad1', 'Product Number Name', False)
    assert check['forecast']['months'] == [
        {'period': '2026-01', 'source': '2026-01', 'in_file': True,
         'total_file': 100.0, 'total_planned': 100.0},
        {'period': '2026-02', 'source': '2026-02', 'in_file': True,
         'total_file': 110.0, 'total_planned': 110.0},
        {'period': '2026-03', 'source': '2026-03', 'in_file': True,
         'total_file': 120.0, 'total_planned': 120.0}]
    assert check['forecast']['not_planned'] == []
    assert check['sheets'] == [{'name': 'Blad1', 'hidden': False, 'table': True, 'problem': '',
                                'materials': 1, 'months': 5, 'first_period': '2025-11',
                                'last_period': '2026-03'}]
    assert check['forecast_sheet'] is None
    assert check['warnings'] == [] and check['replaces'] == []
    assert check['master']['kind'] == 'store' and check['master']['version'] == 1
    assert check['digest'] == upload_check.digest_of(check)


def test_a_preview_stores_nothing_and_creates_no_session(app):
    preview(app)

    assert app.sessions == {}
    assert app.get_active_session_id() is None
    assert app.save_calls == []
    assert stored_files(app) == {}


def test_a_preview_next_to_an_existing_session_leaves_it_as_it_was(app, store_env):  # noqa: F811
    assert post(app).status_code == 200
    active, sessions = app.get_active_session_id(), json.dumps(sorted(app.sessions))
    files, saves = stored_files(app), list(app.save_calls)
    store = store_env.path.read_bytes()
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)

    preview(app, files={'forecast': other})

    assert app.get_active_session_id() == active
    assert json.dumps(sorted(app.sessions)) == sessions
    assert stored_files(app) == files and app.save_calls == saves
    assert store_env.path.read_bytes() == store


def test_the_same_files_give_the_same_digest_every_time(app):
    assert preview(app)['digest'] == preview(app)['digest']


def test_the_planning_month_of_the_request_is_the_one_the_check_shows(app):
    check = preview(app, planning_month='2026-02', months_forecast='4')

    planning = check['planning']
    assert (planning['planning_month'], planning['requested']) == ('2026-02', True)
    assert planning['master_planning_month'] == '2026-01'
    assert planning['periods'] == ['2026-02', '2026-03', '2026-04', '2026-05']
    assert planning['uncovered'] == ['2026-04', '2026-05']
    assert [m['in_file'] for m in check['forecast']['months']] == [True, True, False, False]
    assert check['accepted'] is True       # months without a column are shown, not refused


def test_an_approved_check_becomes_the_session_that_was_shown(app):
    check = preview(app, planning_month='2026-02')

    response = post(app, approved=check['digest'], planning_month='2026-02',
                    custom_name='Februari')

    body = response.get_json()
    assert response.status_code == 200, body
    assert body['success'] is True and body['planning_month'] == '2026-02'
    assert body['custom_name'] == 'Februari' and 'preview' not in body
    session = app.sessions[body['session_id']]
    assert app.get_active_session_id() == body['session_id']
    assert session['metadata']['planning_month'] == '2026-02'
    assert session['extract_files'] == {
        role: str(app.upload_path / f'{role}_extract.xlsx') for role in ROLES}
    assert sorted(stored_files(app)) == sorted(f'{role}_extract.xlsx' for role in ROLES)
    assert app.save_calls == [[body['session_id']]]


def test_the_approved_upload_answers_like_the_upload_that_was_never_checked(app):
    direct = post(app).get_json()
    approved = post(app, approved=preview(app)['digest']).get_json()

    for body in (direct, approved):
        body.pop('session_id')
    assert approved == direct


def test_the_month_totals_of_the_check_are_the_demand_that_is_calculated(app):
    more = forecast_workbook(app.tmp / 'more.xlsx', TABLE + [
        ['M2 - Child', 1.0, 2.0, 3.0, 4.0, 5.0], ['X9 - Onbekend', 7.0, 7.0, 7.0, 7.0, 7.0]])
    check = preview(app, files={'forecast': more})
    assert post(app, files={'forecast': more}, approved=check['digest']).status_code == 200

    engine = calculate(app)

    planned = demand(engine)
    for month in check['forecast']['months']:
        calculated = sum(values[month['period']] for values in planned.values())
        assert month['total_planned'] == calculated
        assert month['total_file'] == calculated + 7.0
    assert [item['code'] for item in check['forecast']['not_planned']] == ['X9']
    assert check['forecast']['not_planned'][0] == {
        'code': 'X9', 'name': 'Onbekend', 'reason': 'unknown', 'volume_plan': 21.0,
        'volume_file': 35.0}


def _refused_commit(app, response, kind):
    body = response.get_json()
    assert body['error_kind'] == kind, body
    assert app.sessions == {} and stored_files(app) == {} and app.save_calls == []
    return body


def test_a_file_that_changed_after_the_check_is_not_stored(app):
    digest = preview(app)['digest']
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)

    response = post(app, files={'forecast': other}, approved=digest)

    assert response.status_code == 409
    body = _refused_commit(app, response, 'preview_changed')
    assert 'gewijzigd sinds de controle' in body['error']
    # The fresh check comes along, so the planner can look again without a third upload.
    assert body['preview']['digest'] != digest
    assert body['preview']['forecast']['months'][0]['total_file'] == 3.0
    assert post(app, files={'forecast': other}, approved=body['preview']['digest']).status_code == 200


@pytest.mark.parametrize('fields', [
    dict(planning_month='2026-02'),
    dict(months_forecast='2'),
    dict(months_actuals='7'),
])
def test_other_planning_parameters_than_the_approved_ones_are_not_stored(app, fields):
    digest = preview(app)['digest']

    response = post(app, approved=digest, **fields)

    assert response.status_code == 409
    _refused_commit(app, response, 'preview_changed')


def test_a_file_sent_under_another_name_is_not_what_was_approved(app):
    digest = preview(app)['digest']

    response = post(app, approved=digest, names={'stock': 'stock_november.xlsx'})

    assert response.status_code == 409
    _refused_commit(app, response, 'preview_changed')


def test_master_data_that_changed_after_the_check_is_not_what_was_approved(app, store_env):  # noqa: F811
    digest = preview(app)['digest']
    loader = fake_master_loader()
    loader.materials['M1'].name = 'Parent, renamed'
    master = json.loads(json.dumps(serialize_master(loader), default=str))
    master_store.save_master_store(store_env.path, master, source_filename='seed.xlsm')
    master_store.set_store_path(store_env.path)

    response = post(app, approved=digest)

    assert response.status_code == 409
    _refused_commit(app, response, 'preview_changed')


def test_settings_that_changed_after_the_check_are_not_what_was_approved(app):
    """What the loader is given on top of the master data (site, horizon,
    reading by position, ...) decides how the files read. A setting that
    changed after the check makes the commit another reading, also when no
    number in the check moved."""
    digest = preview(app)['digest']
    app.config_overrides['een_instelling'] = 'gewijzigd'

    response = post(app, approved=digest)

    assert response.status_code == 409
    _refused_commit(app, response, 'preview_changed')
    app.config_overrides.clear()
    assert post(app, approved=digest).status_code == 200


def test_a_session_that_came_to_read_the_same_files_changes_what_was_approved(app):
    """Between the check and the commit another upload stored files under the
    same names. This commit would replace what that session reads: the planner
    has not seen that."""
    digest = preview(app)['digest']
    assert post(app).status_code == 200
    earlier = dict(app.sessions)

    response = post(app, approved=digest)

    assert response.status_code == 409
    body = response.get_json()
    assert body['error_kind'] == 'preview_changed' and app.sessions == earlier
    assert [(item['role'], item['identical']) for item in body['preview']['replaces']] == [
        (role, True) for role in ROLES]


def test_a_request_that_is_both_a_preview_and_a_commit_is_refused(app):
    response = post(app, preview='1', approved=preview(app)['digest'])

    assert response.status_code == 400
    assert 'niet beide' in response.get_json()['error']
    assert app.sessions == {} and stored_files(app) == {}


def test_a_check_with_a_refusal_shows_it_and_cannot_be_committed(app):
    conflicting = forecast_workbook(app.tmp / 'conflict.xlsx', CONFLICTING)

    check = preview(app, files={'forecast': conflicting})

    assert check['accepted'] is False
    assert len(check['refusals']) == 1
    assert check['refusals'][0].startswith('Materiaal M1 staat meer dan eens')
    assert check['counts']['materials'] == 2 and check['planning']['periods']
    response = post(app, files={'forecast': conflicting}, approved=check['digest'])
    assert response.status_code == 400
    body = _refused_commit(app, response, 'refused')
    assert body['error'].startswith('Materiaal M1 staat meer dan eens')
    assert body['preview'] == check          # the planner still sees why


def test_a_set_without_required_data_is_refused_in_the_check_in_the_planners_words(app):
    """Every routing row is of another plant, so none is kept: a plan without
    routing. The upload without a check answers 'missing required data'; the
    check says what is missing."""
    import openpyxl

    other_plant = app.tmp / 'routing_ander_plant.xlsx'
    workbook = openpyxl.Workbook()
    workbook.active.title = 'EXP_ROUTING'
    workbook.active.append(['Material', 'Work Center', 'Plant', 'Base Quantity',
                            'Standard Value 01', 'Material Description', 'PV'])
    workbook.active.append(['M1', 'PBA01', 'XXXX', 100.0, 2.0, 'Parent', ''])
    workbook.save(str(other_plant))

    check = preview(app, files={'routing': str(other_plant)})

    assert check['accepted'] is False
    assert check['refusals'] == [
        "De upload mist verplichte gegevens: routing. Controleer of alle verwachte bladen en "
        "kolommen aanwezig zijn."]
    assert check['counts']['routing_items'] == 0
    response = post(app, files={'routing': str(other_plant)}, approved=check['digest'])
    assert response.status_code == 400
    _refused_commit(app, response, 'refused')
    direct = post(app, files={'routing': str(other_plant)})
    assert direct.status_code == 400 and direct.get_json()['missing'] == ['routing']


def test_a_workbook_that_cannot_be_read_at_all_is_an_error_in_a_preview_too(app):
    """Only the forecast reader's refusal becomes a check, because it has a
    diagnosis and a choice to offer. A BOM workbook without its sheet is an
    upload error, as it was."""
    import openpyxl

    wrong = app.tmp / 'bom_zonder_blad.xlsx'
    workbook = openpyxl.Workbook()
    workbook.active.title = 'Iets anders'
    workbook.save(str(wrong))

    response = post(app, preview='1', files={'bom': str(wrong)})

    assert response.status_code == 400
    body = response.get_json()
    assert 'preview' not in body and 'EXP_BOM' in body['error']
    assert stored_files(app) == {}


def test_the_forecast_summary_is_kept_with_the_session(app):
    """The banner of a session that is not calculated yet has no results to
    take the summary from."""
    body = post(app).get_json()

    kept = app.sessions[body['session_id']]['metadata']['forecast']
    assert kept == body['summary']['forecast']
    assert (kept['materials'], kept['sheet']) == (1, 'Blad1')


def test_a_workbook_the_reader_refuses_gives_a_check_with_its_diagnosis(app):
    broken = forecast_workbook(app.tmp / 'broken.xlsx', UNREADABLE)

    check = preview(app, files={'forecast': broken})

    assert check['accepted'] is False
    assert check['refusals'][0].startswith('Forecast niet ingelezen.')
    assert "'Plant Name', 'Opmerking'" in check['refusals'][0]
    assert [f['role'] for f in check['files']] == list(ROLES)
    assert [(s['name'], s['table']) for s in check['sheets']] == [('Blad1', False)]
    assert 'planning' not in check and 'forecast' not in check
    assert app.sessions == {} and stored_files(app) == {}
    response = post(app, files={'forecast': broken}, approved=check['digest'])
    assert response.status_code == 400
    assert _refused_commit(app, response, 'forecast_layout')['error'] == check['refusals'][0]


def test_an_unreadable_planning_month_is_refused_in_the_check(app):
    check = preview(app, planning_month='2026-13')

    assert check['accepted'] is False
    assert check['refusals'] == [
        "De planningsmaand '2026-13' is geen geldige maand (verwacht JJJJ-MM)."]


def test_a_request_error_is_the_same_error_in_a_preview(app):
    """A file in the wrong field is no reading to check: it is refused the way
    it always was, also when only a preview was asked for."""
    response = post(app, preview='1', names={'bom': 'iets_anders.xlsx'})

    assert response.status_code == 400
    body = response.get_json()
    assert 'preview' not in body and body['error'].startswith('Wrong file for BOM field')
    assert stored_files(app) == {}


def test_a_forecast_file_without_forecast_in_its_name_is_a_warning_in_the_check(app):
    check = preview(app, names={'forecast': 'vraag_november.xlsx'})

    assert check['accepted'] is True
    assert [w['source'] for w in check['warnings']] == ['Upload']
    assert check['warnings'][0]['message'].startswith('Wrong file for Forecast field')
    body = post(app, names={'forecast': 'vraag_november.xlsx'}, approved=check['digest']).get_json()
    # Seen in the check and approved: the answer does not say it again.
    assert body['success'] is True and body['warnings'] == []


def test_load_warnings_are_in_the_check_and_do_not_stand_in_the_way_of_approving(app):
    gap = forecast_workbook(app.tmp / 'gap.xlsx', [
        ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M03'],
        ['M1 - Parent', 90.0, 95.0, 100.0, 120.0]])

    check = preview(app, files={'forecast': gap})

    assert [w['source'] for w in check['warnings']] == ['Forecast']
    assert 'ontbreken maandkolommen' in check['warnings'][0]['message']
    assert check['planning']['uncovered'] == ['2026-02']
    assert post(app, files={'forecast': gap}, approved=check['digest']).status_code == 200


def test_the_check_names_the_session_whose_file_the_upload_replaces(app):
    assert post(app, custom_name='Oktober').status_code == 200
    session_id = app.get_active_session_id()
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)

    check = preview(app, files={'forecast': other})

    assert check['replaces'] == [
        {'role': role, 'filename': f'{role}_extract.xlsx', 'identical': role != 'forecast',
         'session_ids': [session_id], 'sessions': ['Oktober']}
        for role in ROLES]


def test_nothing_of_a_preview_stays_behind_in_the_upload_folder(app):
    broken = forecast_workbook(app.tmp / 'broken.xlsx', UNREADABLE)

    preview(app)
    preview(app, files={'forecast': broken})
    post(app, approved='0' * 64)

    assert stored_files(app) == {}


# ---------------------------------------------------------------------------
# Storing: the files, the session and the store, or none of them
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('earlier_upload', [True, False])
@pytest.mark.parametrize('approving', [True, False])
def test_a_session_that_cannot_be_saved_leaves_files_and_sessions_as_they_were(
        app, earlier_upload, approving):
    """The files are in the upload folder and then the session store cannot be
    written. The upload answers with an error, so nothing of it may remain:
    not the session, not the active session, not the files it put in place of
    the ones an earlier session reads."""
    if earlier_upload:
        assert post(app).status_code == 200
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)
    files, sessions = stored_files(app), dict(app.sessions)
    active, saves = app.get_active_session_id(), list(app.save_calls)
    fields = {'approved': preview(app, files={'forecast': other})['digest']} if approving else {}
    app.failures['save'] = OSError('schijf vol')

    response = post(app, files={'forecast': other}, **fields)

    assert response.status_code == 400
    assert 'schijf vol' in response.get_json()['error']
    assert app.sessions == sessions and app.get_active_session_id() == active
    assert stored_files(app) == files and app.save_calls == saves


def test_an_earlier_file_that_cannot_be_put_back_after_a_failed_save_is_kept_and_named(
        app, monkeypatch):
    """Saving the session fails and, on the way back, the earlier forecast
    cannot be moved into place again. Its only copy is in the staging folder:
    that folder must stay and the error must say where it is."""
    assert post(app).status_code == 200
    earlier = (app.upload_path / 'forecast_extract.xlsx').read_bytes()
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)
    app.failures['save'] = OSError('schijf vol')
    real_replace = os.replace

    def replace(src, dst):
        if os.path.basename(str(src)) == '_previous_3':      # the forecast, fourth of the set
            raise PermissionError('in gebruik door een ander proces')
        return real_replace(src, dst)

    monkeypatch.setattr(os, 'replace', replace)

    response = post(app, files={'forecast': other})

    assert response.status_code == 400
    error = response.get_json()['error']
    assert 'schijf vol' in error and 'kon niet worden teruggezet' in error
    assert 'forecast_extract.xlsx' in error
    kept = [p for p in app.upload_path.iterdir() if p.name.startswith('_staging_')]
    assert len(kept) == 1 and str(kept[0]) in error
    assert (kept[0] / '_previous_3').read_bytes() == earlier
    # The folder carries a note that says what it is, for whoever finds it later.
    assert (kept[0] / '_niet_teruggezet.txt').read_text(encoding='utf-8') == error
    assert len(app.sessions) == 1


def test_the_session_is_only_registered_once_the_files_are_in_place(app, monkeypatch):
    """A file that cannot be moved in: no session may exist, not even for the
    moment before the error is answered."""
    seen = []
    real_replace = os.replace

    def replace(src, dst):
        seen.append(len(app.sessions))
        if str(dst).endswith('stock_extract.xlsx'):
            raise PermissionError('in gebruik door een ander proces')
        return real_replace(src, dst)

    monkeypatch.setattr(os, 'replace', replace)

    response = post(app)

    assert response.status_code == 400
    assert seen and set(seen) == {0}
    assert app.sessions == {} and app.get_active_session_id() is None and app.save_calls == []


def test_the_files_go_back_also_when_the_active_session_cannot_be_restored(app):
    """Making the new session active fails, and so does putting the earlier
    one back. Whatever fails on the way back, the files are put back."""
    assert post(app).status_code == 200
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)
    files, sessions = stored_files(app), dict(app.sessions)
    active = app.get_active_session_id()
    app.failures['activate'] = RuntimeError('actieve instantie niet te zetten')

    response = post(app, files={'forecast': other})

    assert response.status_code == 400
    assert 'actieve instantie niet te zetten' in response.get_json()['error']
    assert stored_files(app) == files and app.sessions == sessions
    assert app.get_active_session_id() == active


def test_the_only_copy_of_an_earlier_file_is_kept_also_when_no_note_can_be_written(app, monkeypatch):
    """Saving fails, the earlier forecast cannot be put back, and the note
    that says so cannot be written either (a full disk). The folder with the
    only copy of that file stays all the same."""
    from pathlib import Path

    assert post(app).status_code == 200
    earlier = (app.upload_path / 'forecast_extract.xlsx').read_bytes()
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)
    app.failures['save'] = OSError('schijf vol')
    real_replace, real_write = os.replace, Path.write_text

    def replace(src, dst):
        if os.path.basename(str(src)) == '_previous_3':
            raise PermissionError('in gebruik door een ander proces')
        return real_replace(src, dst)

    def write_text(self, *args, **kwargs):
        if self.name == '_niet_teruggezet.txt':
            raise OSError('schijf vol')
        return real_write(self, *args, **kwargs)

    monkeypatch.setattr(os, 'replace', replace)
    monkeypatch.setattr(Path, 'write_text', write_text)

    response = post(app, files={'forecast': other})

    assert response.status_code == 400
    kept = [p for p in app.upload_path.iterdir() if p.name.startswith('_staging_')]
    assert len(kept) == 1 and str(kept[0]) in response.get_json()['error']
    assert (kept[0] / '_previous_3').read_bytes() == earlier
    assert not (kept[0] / '_niet_teruggezet.txt').exists()


def test_a_new_file_that_cannot_be_taken_out_again_is_named(app, monkeypatch):
    """The third file cannot be moved in and, on the way back, the first one
    cannot be removed. It stays in the upload folder: the error says so."""
    real_replace, real_remove = os.replace, os.remove

    def replace(src, dst):
        if str(dst).endswith('stock_extract.xlsx'):
            raise PermissionError('in gebruik door een ander proces')
        return real_replace(src, dst)

    def remove(path):
        if str(path).endswith('bom_extract.xlsx'):
            raise PermissionError('in gebruik door een ander proces')
        return real_remove(path)

    monkeypatch.setattr(os, 'replace', replace)
    monkeypatch.setattr(os, 'remove', remove)

    response = post(app)

    assert response.status_code == 400
    error = response.get_json()['error']
    assert 'kon niet uit de uploadmap worden verwijderd: bom_extract.xlsx' in error
    assert 'in gebruik door een ander proces' in error
    assert sorted(stored_files(app)) == ['bom_extract.xlsx']
    assert app.sessions == {}


def test_a_new_file_over_which_the_earlier_one_is_put_back_is_not_called_left_behind(
        app, monkeypatch):
    """The new BOM cannot be removed, but the earlier BOM is moved back over
    it. The upload folder is as it was: there is nothing to report but the
    failure itself."""
    assert post(app).status_code == 200
    files = stored_files(app)
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)
    real_replace, real_remove = os.replace, os.remove

    def replace(src, dst):
        staged = '_staging_' in str(src) and not os.path.basename(str(src)).startswith('_previous_')
        if staged and str(dst).endswith('stock_extract.xlsx'):
            raise PermissionError('in gebruik door een ander proces')
        return real_replace(src, dst)

    def remove(path):
        if str(path).endswith('bom_extract.xlsx'):
            raise PermissionError('nog open')
        return real_remove(path)

    monkeypatch.setattr(os, 'replace', replace)
    monkeypatch.setattr(os, 'remove', remove)

    response = post(app, files={'forecast': other})

    assert response.status_code == 400
    error = response.get_json()['error']
    assert 'in gebruik door een ander proces' in error and 'verwijderd' not in error
    assert stored_files(app) == files and len(app.sessions) == 1


def test_an_answer_that_cannot_be_put_together_fails_before_anything_is_stored(app, monkeypatch):
    """Whatever can fail, fails before the files move: an upload that answers
    with an error has not been stored."""
    import ui.routes.workflow as workflow

    def broken(_loader):
        raise RuntimeError('samenvatting niet te maken')

    monkeypatch.setattr(workflow, '_upload_summary', broken)

    response = post(app)

    assert response.status_code == 400
    assert app.sessions == {} and stored_files(app) == {} and app.save_calls == []


def test_an_extract_named_like_the_master_workbook_is_refused(app, monkeypatch):
    """The master workbook lives in the upload folder. An extract stored under
    its name would replace it: for the session whose reading was just checked
    against it, and for every session that calculates from it."""
    import ui.routes.workflow as workflow
    from ui.master_source import MasterSource

    app.upload_path.mkdir(exist_ok=True)
    master = app.upload_path / 'forecast_extract.xlsx'
    master.write_bytes(b'het masterbestand')
    monkeypatch.setattr(workflow, 'resolve_for_new_session', lambda _config: MasterSource(
        'legacy_file', str(master), None, 'legacy masterbestand (forecast_extract.xlsx)'))

    for fields in ({}, {'preview': '1'}):
        response = post(app, **fields)

        assert response.status_code == 400
        assert 'dezelfde naam als het masterbestand' in response.get_json()['error']
        assert stored_files(app) == {'forecast_extract.xlsx': b'het masterbestand'}
        assert app.sessions == {}


def test_the_planning_parameters_of_the_upload_are_kept_with_the_session(app):
    """A session has no parameters until it is calculated. What was approved
    at upload is kept in its metadata, so that a reload of the page before the
    first calculation can put it back into the fields."""
    digest = preview(app, planning_month='2026-02', months_forecast='2', months_actuals='5')['digest']

    body = post(app, approved=digest, planning_month='2026-02', months_forecast='2',
                months_actuals='5').get_json()

    metadata = app.sessions[body['session_id']]['metadata']
    assert (metadata['planning_month'], metadata['months_actuals'], metadata['months_forecast']) == (
        '2026-02', 5, 2)
    assert (body['planning_month'], body['months_actuals'], body['months_forecast']) == ('2026-02', 5, 2)


def test_staging_folders_left_by_an_earlier_request_are_swept_unless_they_hold_an_earlier_file(app):
    import time

    app.upload_path.mkdir(exist_ok=True)
    long_ago = time.time() - 7200

    def folder(name, *entries, old=True):
        path = app.upload_path / name
        path.mkdir()
        for entry in entries:
            (path / entry).write_bytes(b'x')
        if old:
            os.utime(path, (long_ago, long_ago))
        return path

    abandoned = folder('_staging_abandoned', 'forecast_extract.xlsx')
    holds_earlier = folder('_staging_earlier', '_previous_2', 'forecast_extract.xlsx')
    marked = folder('_staging_marked', '_niet_teruggezet.txt')
    in_use = folder('_staging_in_use', 'forecast_extract.xlsx', old=False)
    unrelated = folder('andere_map', 'forecast_extract.xlsx')

    preview(app)

    assert not abandoned.exists()
    assert holds_earlier.exists() and marked.exists() and in_use.exists() and unrelated.exists()


def test_the_folder_of_a_request_that_is_still_running_is_never_swept(app, monkeypatch):
    """However long a request takes, its staging folder is its own. Another
    request that swept it as abandoned would take the staged files with it,
    and the earlier files too once they have been moved there."""
    import time

    import ui.routes.workflow as workflow

    assert post(app).status_code == 200
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)
    real_summary = workflow._upload_summary

    def summary_while_another_request_sweeps(loader):
        long_ago = time.time() - 7200
        for folder in app.upload_path.glob('_staging_*'):
            os.utime(folder, (long_ago, long_ago))
        workflow._sweep_stale_staging(app.upload_path)
        return real_summary(loader)

    monkeypatch.setattr(workflow, '_upload_summary', summary_while_another_request_sweeps)

    body = post(app, files={'forecast': other}).get_json()

    assert body.get('success') is True, body
    assert len(app.sessions) == 2
    assert not list(app.upload_path.glob('_staging_*'))       # and afterwards it is gone


def test_an_entry_of_the_upload_folder_whose_target_is_gone_is_set_aside_like_a_file(
        app, monkeypatch):
    """A link whose target is gone does not 'exist' when asked, yet it is an
    entry of the folder. A file moved in over it would take its place without
    a copy, and rolling the upload back would leave the folder without it."""
    assert post(app).status_code == 200
    files = stored_files(app)
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)
    real_exists = os.path.exists

    def exists(path):
        stored = str(path).endswith('forecast_extract.xlsx') and '_staging_' not in str(path)
        return False if stored else real_exists(path)

    monkeypatch.setattr(os.path, 'exists', exists)
    app.failures['save'] = OSError('schijf vol')

    response = post(app, files={'forecast': other})

    assert response.status_code == 400
    assert stored_files(app) == files


# ---------------------------------------------------------------------------
# The id of a commit: given out by the server, good for one session at most,
# and the last word on what became of it
# ---------------------------------------------------------------------------

NO_COMMIT = {'stored': False, 'upload': None, 'active': False}
MADE_UP = '0f0f0f0f-aaaa-4bbb-8ccc-121212121212'       # well-formed, never given out


def open_commit(app):
    response = app.client.post('/api/upload/commit')
    assert response.status_code == 200, response.get_json()
    return response.get_json()['commit_id']


def settle(app, commit_id):
    response = app.client.post(f'/api/upload/commit/{commit_id}/settle')
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _spent(app, response):
    """`response` refuses a request whose commit id is not open."""
    body = response.get_json()
    assert response.status_code == 409, body
    assert body['error_kind'] == 'commit_spent'
    assert 'success' not in body and 'session_id' not in body and 'preview' not in body
    assert not list(app.upload_path.glob('_staging_*'))


def test_the_server_gives_out_a_new_id_for_every_commit(app):
    import re

    ids = [open_commit(app) for _ in range(3)]

    assert len(set(ids)) == 3
    assert all(re.fullmatch(r'[A-Za-z0-9_-]{8,64}', commit_id) for commit_id in ids)
    assert app.sessions == {} and app.save_calls == [] and stored_files(app) == {}


def test_the_session_of_a_commit_carries_its_id(app):
    commit_id = open_commit(app)

    body = post(app, commit_id=commit_id).get_json()

    assert app.sessions[body['session_id']]['metadata']['upload_commit_id'] == commit_id


def test_an_id_makes_one_session_and_no_second_one(app):
    """The same commit arrives twice (a request that was sent again on the
    way). The second one stores nothing and says so. Answered as if it had
    made the session, a request with other files under the same id would be
    told that those files were stored."""
    digest, commit_id = preview(app)['digest'], open_commit(app)
    first = post(app, approved=digest, commit_id=commit_id).get_json()
    files, saves, active = stored_files(app), list(app.save_calls), app.get_active_session_id()
    other = forecast_workbook(app.tmp / 'other.xlsx', OTHER)
    app.set_active_session_id(None)             # the planner went elsewhere meanwhile

    for again in (post(app, approved=digest, commit_id=commit_id),
                  post(app, commit_id=commit_id),
                  post(app, files={'forecast': other}, commit_id=commit_id)):
        _spent(app, again)

    assert list(app.sessions) == [first['session_id']] == [active]
    assert stored_files(app) == files and app.save_calls == saves
    assert app.get_active_session_id() is None          # and is not brought back by it


def test_an_id_the_server_did_not_give_out_stores_nothing(app):
    """Only an id that is open lets a commit store. An id the server does not
    know is not open: forgetting an id can refuse a commit, never let it by."""
    _spent(app, post(app, commit_id=MADE_UP))
    _spent(app, post(app, approved=preview(app)['digest'], commit_id=MADE_UP))

    assert app.sessions == {} and stored_files(app) == {} and app.save_calls == []


def test_another_commit_of_the_same_files_is_another_session(app):
    first = post(app, approved=preview(app)['digest'], commit_id=open_commit(app)).get_json()

    second = post(app, approved=preview(app)['digest'], commit_id=open_commit(app)).get_json()

    assert second['success'] is True
    assert second['session_id'] != first['session_id'] and len(app.sessions) == 2


def test_an_upload_without_a_commit_id_is_stored_as_it_always_was(app):
    one, two = post(app).get_json(), post(app).get_json()

    assert one['session_id'] != two['session_id'] and len(app.sessions) == 2
    assert [s['metadata']['upload_commit_id'] for s in app.sessions.values()] == [None, None]


def test_the_id_of_a_commit_is_used_up_also_when_its_session_is_deleted(app):
    """Deleting the session must not bring its commit back to life: a request
    with that id that was still on its way would store its files again, over
    whatever was uploaded since."""
    commit_id = open_commit(app)
    first = post(app, commit_id=commit_id).get_json()
    del app.sessions[first['session_id']]

    _spent(app, post(app, commit_id=commit_id))

    assert app.sessions == {}
    assert settle(app, commit_id) == NO_COMMIT


def test_after_a_restart_no_id_from_before_it_stores_anything(app, tmp_path):
    """The ids that are open live in memory. After a restart none of the
    earlier ones is open, used or not. What became of a commit is still
    known: the session it made carries its id, and the session store keeps it."""
    from ui.session_store import load_sessions_from_disk, save_sessions_to_disk

    unused, used = open_commit(app), open_commit(app)
    first = post(app, commit_id=used).get_json()
    store = tmp_path / 'sessions_store.json'
    save_sessions_to_disk(app.sessions, first['session_id'], store, lambda sess, engine: {})
    restored, _ = load_sessions_from_disk(store)
    app.sessions.clear()
    app.sessions.update(restored)
    app.restart()

    _spent(app, post(app, commit_id=unused))
    _spent(app, post(app, commit_id=used))

    answer = settle(app, used)
    assert answer['stored'] is True and answer['upload']['session_id'] == first['session_id']
    assert settle(app, unused) == NO_COMMIT
    assert list(app.sessions) == [first['session_id']]


def test_an_id_that_newer_ones_pushed_out_is_no_longer_open(app, monkeypatch):
    import ui.routes.workflow as workflow

    monkeypatch.setattr(workflow, '_OPEN_COMMITS_KEPT', 3)
    oldest, *_others, newest = [open_commit(app) for _ in range(4)]

    _spent(app, post(app, commit_id=oldest))

    assert app.sessions == {}
    assert post(app, commit_id=newest).status_code == 200


@pytest.mark.parametrize('bad', ['kort', 'met een spatie erin', '../../../andere_map', 'x' * 65])
def test_a_commit_id_that_is_no_id_is_refused(app, bad):
    response = post(app, commit_id=bad)

    assert response.status_code == 400
    assert 'commit_id' in response.get_json()['error']
    assert app.sessions == {} and stored_files(app) == {}


@pytest.mark.parametrize('bad', ['kort', 'met%20een%20spatie', 'x' * 65])
def test_what_became_of_a_commit_is_not_asked_under_something_that_is_no_id(app, bad):
    response = app.client.post(f'/api/upload/commit/{bad}/settle')

    assert response.status_code == 400
    assert 'commit_id' in response.get_json()['error']


def test_a_commit_that_made_no_session_is_settled_as_not_stored(app):
    assert settle(app, open_commit(app)) == NO_COMMIT
    assert settle(app, MADE_UP) == NO_COMMIT

    assert app.sessions == {} and app.save_calls == [] and app.get_active_session_id() is None
    assert stored_files(app) == {}


def test_a_commit_that_was_settled_as_not_stored_never_stores(app):
    """The page got no answer to its commit, asked, and was told: not stored.
    That has to stay true. A request with that id that arrives afterwards (it
    was still on its way) stores nothing."""
    digest, commit_id = preview(app)['digest'], open_commit(app)
    assert settle(app, commit_id) == NO_COMMIT

    late = post(app, approved=digest, commit_id=commit_id)

    _spent(app, late)
    assert app.sessions == {} and stored_files(app) == {} and app.save_calls == []
    assert settle(app, commit_id) == NO_COMMIT
    # The next press of OK is another commit, and that one is stored.
    assert post(app, approved=digest, commit_id=open_commit(app)).status_code == 200


def test_a_commit_settled_while_its_files_are_still_being_read_does_not_store(app, monkeypatch):
    """The request is on the server, reading the four files, when the page
    gives up on its answer and asks. Reading happens outside the lock and
    takes its time; the request finds its id closed when it gets to storing."""
    import ui.routes.workflow as workflow

    digest, commit_id = preview(app)['digest'], open_commit(app)
    asked = []
    real_missing = workflow._missing_required_loader_data

    def missing_while_the_page_asks(loader):
        asked.append(settle(app, commit_id))
        return real_missing(loader)

    monkeypatch.setattr(workflow, '_missing_required_loader_data', missing_while_the_page_asks)

    late = post(app, approved=digest, commit_id=commit_id)

    assert asked == [NO_COMMIT]
    _spent(app, late)
    assert app.sessions == {} and stored_files(app) == {} and app.save_calls == []


def test_a_commit_whose_answer_was_lost_is_settled_with_the_answer_it_had(app):
    """Asked what became of a commit that did make its session, the server
    gives the answer the page did not get, from what the session holds, and
    changes nothing."""
    digest = preview(app, planning_month='2026-02')['digest']
    commit_id = open_commit(app)
    first = post(app, approved=digest, planning_month='2026-02', commit_id=commit_id,
                 custom_name='Februari').get_json()
    files, saves = stored_files(app), list(app.save_calls)

    answer = settle(app, commit_id)

    assert answer['stored'] is True and answer['active'] is True
    assert first.pop('warnings') == []
    assert answer['upload'] == first            # all of it but the warnings, which the page has
    assert (first['planning_month'], first['custom_name']) == ('2026-02', 'Februari')
    assert list(app.sessions) == [first['session_id']]
    assert stored_files(app) == files and app.save_calls == saves
    assert app.get_active_session_id() == first['session_id']


def test_settling_says_whether_the_session_is_the_active_one_and_does_not_make_it_so(app):
    """Another session became the active one since the commit (another
    window). A question that set the active session would undo that, also
    when it is answered late. The page is told, and shows what is active."""
    commit_id = open_commit(app)
    first = post(app, commit_id=commit_id).get_json()
    other = post(app).get_json()
    saves = list(app.save_calls)
    assert app.get_active_session_id() == other['session_id']

    answer = settle(app, commit_id)

    assert answer['stored'] is True and answer['active'] is False
    assert answer['upload']['session_id'] == first['session_id']
    assert app.get_active_session_id() == other['session_id'] and app.save_calls == saves


def test_what_became_of_a_commit_is_the_same_however_often_it_is_asked(app):
    commit_id, unused = open_commit(app), open_commit(app)
    first = post(app, commit_id=commit_id).get_json()

    assert settle(app, commit_id) == settle(app, commit_id)
    assert settle(app, commit_id)['upload']['session_id'] == first['session_id']
    assert settle(app, unused) == settle(app, unused) == NO_COMMIT
    assert list(app.sessions) == [first['session_id']]


def test_stored_is_said_of_the_session_of_that_very_commit(app):
    one, two = open_commit(app), open_commit(app)
    first = post(app, commit_id=one).get_json()
    second = post(app, commit_id=two).get_json()
    assert first['session_id'] != second['session_id']

    assert settle(app, one)['upload']['session_id'] == first['session_id']
    assert settle(app, two)['upload']['session_id'] == second['session_id']
    assert post(app).status_code == 200            # an upload without an id is nobody's commit
    assert settle(app, open_commit(app)) == NO_COMMIT


def test_a_commit_that_failed_and_was_taken_back_is_settled_as_not_stored(app):
    commit_id = open_commit(app)
    app.failures['save'] = OSError('schijf vol')
    assert post(app, commit_id=commit_id).status_code == 400
    app.failures.clear()

    assert settle(app, commit_id) == NO_COMMIT

    assert app.sessions == {} and stored_files(app) == {}
    _spent(app, post(app, commit_id=commit_id))


class _WatchedLock:
    """Stands in for the commit lock and knows whether it is held."""

    def __init__(self, lock):
        self._lock, self.held = lock, False

    def __enter__(self):
        self._lock.acquire()
        self.held = True
        return self

    def __exit__(self, *exc):
        self.held = False
        self._lock.release()


def test_what_became_of_a_commit_is_decided_under_the_lock_a_commit_stores_under(app, monkeypatch):
    """A commit that is half-way has registered its session and may still take
    it out again (its store could not be written). Seen at that moment it
    would be called stored. The decision waits for the lock instead, and a
    commit looks at its own id, and stores, under the same lock."""
    import ui.routes.workflow as workflow

    lock = _WatchedLock(workflow._commit_lock)
    monkeypatch.setattr(workflow, '_commit_lock', lock)
    held = []
    real_lookup, real_commit = workflow._session_of_commit, workflow._commit_multi_file
    monkeypatch.setattr(workflow, '_session_of_commit',
                        lambda *args: held.append(lock.held) or real_lookup(*args))
    monkeypatch.setattr(workflow, '_commit_multi_file',
                        lambda *args: held.append(lock.held) or real_commit(*args))
    commit_id = open_commit(app)

    settle(app, MADE_UP)

    assert held == [True]
    del held[:]

    assert post(app, commit_id=commit_id).status_code == 200

    assert held == [True]


def test_the_answer_carries_the_warnings_of_the_upload_and_of_the_forecast(tmp_path):
    folder = tmp_path / '_staging_abc'
    warnings = [{'source': 'Upload', 'message': 'naam'},
                {'source': 'Stock', 'message': 'voorraad'},
                {'source': 'Forecast', 'message': f'Onleesbaar: {folder}{os.sep}forecast.xlsx'}]

    assert upload_check.answer_warnings(warnings, folder) == ['naam', 'Onleesbaar: forecast.xlsx']


def test_a_request_is_off_the_list_of_running_requests_whatever_its_cleanup_ran_into(
        app, monkeypatch):
    """Left on that list, the folder of a request that is long gone would
    never be swept."""
    import ui.routes.workflow as workflow

    def rmtree(path, **kwargs):
        raise OSError('map is in gebruik')

    monkeypatch.setattr(workflow.shutil, 'rmtree', rmtree)

    with pytest.raises(OSError, match='in gebruik'):
        post(app, preview='1')

    assert workflow._live_staging == set()


# ---------------------------------------------------------------------------
# The view of the forecast workbook: its cells, and how the reader took them
# ---------------------------------------------------------------------------

ROLE_ROWS = [
    ['Overzicht forecast'],                                         # 1  above the header
    [],                                                             # 2  empty
    ['Product Number Name'] + MONTHS,                               # 3  the header
    ['M1 - Parent', 90.0, 95.0, 100.0, 110.0, 120.0],               # 4  a material
    [None, 1.0, 2.0, 3.0, 4.0, 5.0],                                # 5  volumes, no material, above the last material
    ['M2 - Child', 1.0, 'veel', 'CELL_ERROR', -4.0, None],          # 6  a material with cells that are no number
    ['Product Number Name'] + MONTHS,                               # 7  the header once more
    [None, 'n.v.t.'],                                               # 8  neither a material nor a volume
    ['Totaal', 91.0, 97.0, 103.0, 106.0, 125.0],                    # 9  a total by its label
    [None, 91.0, 97.0, 103.0, 106.0, 125.0],                        # 10 a total: under the last material, no text
]


def _role_rows():
    from modules.forecast_table import CellError

    return [[CellError('#REF!') if value == 'CELL_ERROR' else value for value in row] for row in ROLE_ROWS]


def test_the_reader_records_what_it_took_every_row_and_cell_for():
    table = read_forecast_table([Sheet('Blad1', _role_rows())])

    assert table.row_roles == {3: 'header', 4: 'material', 5: 'orphan', 6: 'material',
                               7: 'header_repeat', 8: 'no_material', 9: 'total', 10: 'total'}
    assert table.cell_marks == {(6, 2): 'unreadable', (6, 3): 'unreadable', (6, 4): 'negative'}
    # What it records is what it read: the two material rows, nothing else.
    assert [(row.code, row.excel_row) for row in table.rows] == [('M1', 4), ('M2', 6)]


def test_a_blank_volume_cell_that_holds_a_formula_is_marked():
    rows = [['Product Number Name'] + MONTHS, ['M1 - Parent', 90.0, None, 100.0, 110.0, 120.0]]

    table = read_forecast_table([Sheet('Blad1', rows)], formula_cells=lambda name: {(1, 2)})

    assert table.cell_marks == {(2, 2): 'uncached'}


def test_a_row_of_other_months_further_down_is_the_header_of_another_table():
    rows = [['Product Number Name'] + MONTHS, ['M1 - Parent', 90.0, 95.0, 100.0, 110.0, 120.0],
            [None, '2027/M01', '2027/M02', '2027/M03']]

    table = read_forecast_table([Sheet('Blad1', rows)])

    assert table.row_roles == {1: 'header', 2: 'material', 3: 'other_header'}
    assert table.blocking == []                     # nothing stands under it


ACTIVE = SimpleNamespace(name='Actief', is_active=True)
INACTIVE = SimpleNamespace(name='Oud', is_active=False)


def test_the_reading_says_per_row_what_becomes_of_it():
    rows = [['Product Number Name'] + MONTHS,
            ['M1 - Parent', 1.0, 2.0, 3.0, 4.0, 5.0],
            ['X9 - Onbekend', 1.0, 2.0, 3.0, 4.0, 5.0],
            ['OLD - Oud', 1.0, 2.0, 3.0, 4.0, 5.0],
            ['M2 - Child', 1.0, 2.0, 3.0, 4.0, 5.0],
            ['M2 - Child', 1.0, 2.0, 3.0, 4.0, 5.0],
            ['Totaal', 4.0, 8.0, 12.0, 16.0, 20.0]]
    table = read_forecast_table([Sheet('Blad1', rows)])
    loader = SimpleNamespace(materials={'M1': ACTIVE, 'M2': ACTIVE, 'OLD': INACTIVE})

    reading = upload_check.reading_view(table, loader, None)

    assert reading['rows'] == [
        {'row': 1, 'role': 'header'},
        {'row': 2, 'role': 'planned', 'code': 'M1', 'name': 'Parent'},
        {'row': 3, 'role': 'unknown', 'code': 'X9', 'name': 'Onbekend'},
        {'row': 4, 'role': 'inactive', 'code': 'OLD', 'name': 'Oud'},
        # The same material further down is the row that counts (the last one).
        {'row': 5, 'role': 'overridden', 'code': 'M2', 'name': 'Child', 'by': 6},
        {'row': 6, 'role': 'planned', 'code': 'M2', 'name': 'Child'},
        {'row': 7, 'role': 'total'}]
    assert (reading['sheet'], reading['header_row'], reading['material_column'],
            reading['material_header']) == ('Blad1', 1, 0, 'Product Number Name')
    assert all(column['plan'] == [] for column in reading['columns'])     # no planning months


def test_the_reading_passes_on_what_the_reader_took_rows_and_cells_for():
    table = read_forecast_table([Sheet('Blad1', _role_rows())])
    loader = SimpleNamespace(materials={'M1': ACTIVE, 'M2': ACTIVE})

    reading = upload_check.reading_view(table, loader, None)

    assert [(entry['row'], entry['role']) for entry in reading['rows']] == [
        (3, 'header'), (4, 'planned'), (5, 'orphan'), (6, 'planned'), (7, 'header_repeat'),
        (8, 'no_material'), (9, 'total'), (10, 'total')]
    assert reading['marks'] == [[6, 2, 'unreadable'], [6, 3, 'unreadable'], [6, 4, 'negative']]


def test_the_reading_says_per_column_which_planning_month_reads_it():
    table = read_forecast_table([Sheet('Blad1', TABLE)])
    loader = SimpleNamespace(materials={'M1': ACTIVE})
    own_month = {'periods': ['2026-01', '2026-02', '2026-03'],
                 'sources': ['2026-01', '2026-02', '2026-03']}
    # Reading by column position: a planning month reads the column after its own.
    by_position = {'periods': ['2026-01', '2026-02'], 'sources': ['2026-02', '2026-03']}

    aligned = upload_check.reading_view(table, loader, own_month)['columns']
    shifted = upload_check.reading_view(table, loader, by_position)['columns']

    assert [(c['col'], c['period'], c['plan']) for c in aligned] == [
        (1, '2025-11', []), (2, '2025-12', []), (3, '2026-01', ['2026-01']),
        (4, '2026-02', ['2026-02']), (5, '2026-03', ['2026-03'])]
    assert [c['plan'] for c in shifted] == [[], [], [], ['2026-01'], ['2026-02']]
    assert not any(c['repeated'] for c in aligned)


def test_a_month_that_stands_in_two_columns_is_marked_where_it_does_not_count():
    rows = [['Product Number Name', '2026/M01', '2026/M02', '2026/M02', '2026/M03'],
            ['M1 - Parent', 1.0, 2.0, 3.0, 4.0]]
    table = read_forecast_table([Sheet('Blad1', rows)])

    columns = upload_check.reading_view(table, SimpleNamespace(materials={}), None)['columns']

    assert [(c['col'], c['repeated']) for c in columns] == [(1, False), (2, True), (3, False), (4, False)]


def test_a_sheet_is_shown_cell_by_cell_as_excel_shows_it():
    from modules.forecast_table import CellError

    sheet = Sheet('Blad1', [['Titel', None, '   '], [],
                            [1.5, True, CellError('#N/A'), datetime(2026, 10, 1), 'x' * 200,
                             float('nan'), datetime(2026, 10, 1, 8, 30)]],
                  hidden_rows={1}, hidden_cols={4})

    grid = upload_check.sheet_grid(sheet)

    assert grid['rows'] == [
        [1, [[0, 'Titel', 's']]],
        [3, [[0, 1.5, 'n'], [1, True, 'b'], [2, '#N/A', 'e'], [3, '2026-10-01', 'd'],
             [4, 'x' * upload_check.VIEW_MAX_TEXT + '…', 's'], [5, 'nan', 's'],
             [6, '2026-10-01 08:30', 'd']]]]
    assert (grid['name'], grid['hidden'], grid['last_row'], grid['last_col']) == ('Blad1', False, 3, 7)
    assert (grid['cut_rows'], grid['cut_cols']) == (False, False)
    assert (grid['hidden_rows'], grid['hidden_cols']) == ([2], [4])
    json.dumps(grid, allow_nan=False)               # what the page cannot read is not sent


def test_a_sheet_larger_than_the_window_is_shown_up_to_it_and_says_so(monkeypatch):
    monkeypatch.setattr(upload_check, 'VIEW_MAX_ROWS', 2)
    monkeypatch.setattr(upload_check, 'VIEW_MAX_COLS', 2)

    grid = upload_check.sheet_grid(Sheet('Blad1', [[1, 2, 3], [4], [5]], hidden_cols={0, 5}))

    assert grid['rows'] == [[1, [[0, 1, 'n'], [1, 2, 'n']]], [2, [[0, 4, 'n']]]]
    assert (grid['cut_rows'], grid['cut_cols']) == (True, True)
    assert grid['hidden_cols'] == [0]


def test_a_sheet_beyond_the_cell_budget_is_cut_off_and_says_so(monkeypatch):
    monkeypatch.setattr(upload_check, 'VIEW_MAX_CELLS', 3)

    grid = upload_check.sheet_grid(Sheet('Blad1', [[1, 2], [3, 4], [5]]))

    assert grid['rows'] == [[1, [[0, 1, 'n'], [1, 2, 'n']]]]
    assert grid['cut_rows'] is True and grid['last_row'] == 1


def test_a_sheet_without_anything_in_it_is_an_empty_grid():
    grid = upload_check.sheet_grid(Sheet('Leeg', []))

    assert (grid['rows'], grid['last_row'], grid['last_col'], grid['cut_rows']) == ([], 0, 0, False)


def test_the_view_is_shown_and_not_part_of_the_digest():
    check = _full_check()
    before = upload_check.digest_of(check)

    check['view'] = {'grids': [{'name': 'Blad1', 'rows': []}], 'reading': None}

    assert upload_check.digest_of(check) == before


def test_a_preview_carries_the_workbook_and_how_it_was_read(app):
    more = forecast_workbook(app.tmp / 'more.xlsx', TABLE + [['X9 - Onbekend', 7.0, 7.0, 7.0, 7.0, 7.0]])

    check = preview(app, files={'forecast': more})

    json.dumps(check, allow_nan=False)
    grids = check['view']['grids']
    assert [grid['name'] for grid in grids] == ['Blad1']
    header, first = grids[0]['rows'][0], grids[0]['rows'][1]
    assert header == [1, [[col, title, 's'] for col, title in enumerate(TABLE[0])]]
    assert first[0] == 2 and [cell[1] for cell in first[1]] == ['M1 - Parent', 90, 95, 100, 110, 120]
    reading = check['view']['reading']
    assert (reading['sheet'], reading['header_row'], reading['material_column']) == ('Blad1', 1, 0)
    assert [c['plan'] for c in reading['columns']] == [[], [], ['2026-01'], ['2026-02'], ['2026-03']]
    assert {r['code']: r['role'] for r in reading['rows'] if 'code' in r} == {'M1': 'planned', 'X9': 'unknown'}
    # The same verdict as the list of what is not planned.
    assert [item['code'] for item in check['forecast']['not_planned']] == ['X9']


def test_the_reading_is_of_the_sheet_that_was_chosen(app, two_sheets):
    check = preview(app, files={'forecast': two_sheets}, forecast_sheet='Sheet2')

    assert [grid['name'] for grid in check['view']['grids']] == ['Sheet1', 'Sheet2']
    assert check['view']['reading']['sheet'] == 'Sheet2'


def test_a_workbook_the_reader_refused_is_shown_sheet_by_sheet_without_a_reading(app, two_sheets):
    check = preview(app, files={'forecast': two_sheets})

    assert check['accepted'] is False
    assert [grid['name'] for grid in check['view']['grids']] == ['Sheet1', 'Sheet2']
    assert check['view']['reading'] is None


def test_a_workbook_that_cannot_be_opened_again_leaves_the_check_without_a_view(app, monkeypatch):
    """Showing the workbook serves the planner; the reading is the loader's to judge."""
    import ui.routes.workflow as workflow

    def broken(path, sheet=None):
        raise OSError('bestand bezet')

    monkeypatch.setattr(workflow, 'forecast_workbook_view', broken)

    check = preview(app)

    assert check['accepted'] is True
    assert check['view'] == {'grids': [], 'reading': None} and check['sheets'] == []


# ---------------------------------------------------------------------------
# BOM, routing and stock as they are, with the loader's reading over them;
# the decisions of the check, and a clean slate after it
# ---------------------------------------------------------------------------

def _extract(path, sheet, header, rows):
    import openpyxl

    workbook = openpyxl.Workbook()
    workbook.active.title = sheet
    workbook.active.append(header)
    for row in rows:
        workbook.active.append(row)
    workbook.save(str(path))
    return str(path)


BOM_HEADER = ['Material', 'Component', 'Bill of Material', 'Plant', 'BILLOFMATERIALITEMQUANTITY',
              'BOM Header Quantity in Base UoM', 'Material Name', 'Component Description', 'Co-product',
              'PV', 'Opmerking', 'Component UoM']
ROUTING_HEADER = ['Material', 'Work Center', 'Plant', 'Base Quantity', 'Standard Value 01',
                  'Material Description', 'PV']
STOCK_HEADER = ['Material', 'Plant', 'Unrestricted Stock', 'Total Value', 'Total Stock',
                'Value of Unrestricted Stock']


@pytest.fixture
def extracts(app):
    """Extracts with a row of every kind the loaders tell apart."""
    return {
        'bom': _extract(app.tmp / 'bom_rijen.xlsx', 'EXP_BOM', BOM_HEADER, [
            ['M1', 'M2', '1', 'NLX1', 1.0, 1.0, 'Parent', 'Child', '', '', 'x', 'TO'],          # 2
            ['M1', 'Z7', '1', 'NLX1', 500.0, 1000.0, 'Parent', 'Onbekend', '', '', '', 'KG'],   # 3
            ['M1', 'M2', '1', 'NLX2', 2.0, 1.0, 'Parent', 'Child', '', '', '', 'TO'],           # 4
            ['M1', 'M2', '1', 'NLX1', 0, 1.0, 'Parent', 'Child', '', '', '', 'TO'],             # 5
            [None, 'M2', '1', 'NLX1', 2.0, 1.0, '', 'Child', '', '', '', 'TO']]),               # 6
        'routing': _extract(app.tmp / 'routing_rijen.xlsx', 'EXP_ROUTING', ROUTING_HEADER, [
            ['M1', 'PBA01', 'NLX1', 100.0, 2.0, 'Parent', ''],                                  # 2
            ['M1', 'ZZ99', 'NLX1', 100.0, 2.0, 'Parent', ''],                                   # 3
            ['M1', 'PBA01', 'NLX2', 100.0, 2.0, 'Parent', ''],                                  # 4
            ['M1', ' ', 'NLX1', 100.0, 2.0, 'Parent', '']]),                                    # 5
        'stock': _extract(app.tmp / 'stock_rijen.xlsx', 'SAPUI5 Export', STOCK_HEADER, [
            ['M1', 'NLX1', 50.0, 500.0, 50.0, 500.0],                                           # 2
            ['M2', 'NLX1', 'veel', 60.0, 20.0, 60.0],                                           # 3
            ['M1', 'NLX1', 5.0, 50.0, 5.0, 50.0],                                               # 4
            ['S9', 'NLX1', 7.0, 70.0, 7.0, 70.0],                                               # 5
            ['M1', 'NLX2', 9.0, 90.0, 9.0, 90.0]]),                                             # 6
    }


def test_the_bom_is_shown_with_what_the_loader_took_every_row_for(app, extracts):
    check = preview(app, files=extracts)

    reading = check['extracts']['bom']['reading']
    # Not placed on the sheet yet: the page fetches the cells when the tab is opened
    # and checks there that every row is the row the loader read.
    assert (reading['sheet'], reading['header_row'], reading['aligned']) == ('EXP_BOM', 1, None)
    assert (reading['key_column'], reading['key_field']) == ('Material', 'parent')
    assert [(c['name'], c['used']) for c in reading['columns']] == [
        (name, name != 'Opmerking') for name in BOM_HEADER]
    assert reading['rows'] == [
        {'row': 2, 'role': 'read', 'parent': 'M1', 'component': 'M2', 'unit': 'TO',
         'parent_status': 'active', 'component_status': 'active'},
        {'row': 3, 'role': 'read', 'parent': 'M1', 'component': 'Z7', 'unit': 'KG', 'factor': 0.001,
         'parent_status': 'active', 'component_status': 'unknown'},
        {'row': 4, 'role': 'other_plant', 'plant': 'NLX2'},
        {'row': 5, 'role': 'no_quantity', 'parent': 'M1', 'component': 'M2'},
        {'row': 6, 'role': 'no_material'}]
    assert check['extracts']['bom']['grids'] is None
    # Only what the loader reads makes a session: two BOM rows did not count.
    assert check['counts']['bom_items'] == 2


def test_the_routing_says_which_work_centre_the_master_data_does_not_know(app, extracts):
    check = preview(app, files=extracts)

    rows = check['extracts']['routing']['reading']['rows']

    assert rows == [
        {'row': 2, 'role': 'read', 'material': 'M1', 'work_center': 'PBA01',
         'material_status': 'active', 'machine_known': True},
        {'row': 3, 'role': 'read', 'material': 'M1', 'work_center': 'ZZ99',
         'material_status': 'active', 'machine_known': False},
        {'row': 4, 'role': 'other_plant', 'plant': 'NLX2'},
        {'row': 5, 'role': 'no_work_center', 'material': 'M1'}]


def test_the_stock_says_what_was_added_up_and_what_is_no_number(app, extracts):
    check = preview(app, files=extracts)

    reading = check['extracts']['stock']['reading']

    assert reading['rows'] == [
        {'row': 2, 'role': 'read', 'material': 'M1', 'material_status': 'active'},
        {'row': 3, 'role': 'read', 'material': 'M2', 'material_status': 'active'},
        {'row': 4, 'role': 'read', 'material': 'M1', 'material_status': 'active', 'added_to': 2},
        {'row': 5, 'role': 'read', 'material': 'S9', 'material_status': 'unknown'},
        {'row': 6, 'role': 'other_plant', 'plant': 'NLX2'}]
    assert reading['marks'] == [[3, 2, 'unreadable']]
    assert [w['source'] for w in check['warnings']] == ['SAPUI5 Export']
    # The warning names the cell as it always did: material and column.
    assert "M2 Unrestricted Stock = 'veel'" in check['warnings'][0]['message']


def test_the_loader_reads_the_same_with_and_without_recording(app, extracts):
    """Recording what a row was taken for changes nothing that is read."""
    from modules.data_loader import DataLoader
    from ui.master_source import resolve_for_new_session

    source = resolve_for_new_session({})

    def read(record):
        loader = DataLoader(excel_file=source.file_path,
                            extract_files=dict(extracts, forecast=app.extracts['forecast']),
                            config_overrides={}, master_data=source.master_data)
        if not record:
            loader._record_extract_row = lambda *args, **kwargs: None
        loader.load_all()
        return (loader.bom, {k: list(v) for k, v in loader.routing.items()}, loader.stock_levels,
                loader.stock, loader.sap_number_warnings, loader.load_warnings)

    assert read(True) == read(False)


def test_the_cells_of_a_workbook_are_sent_when_its_tab_is_opened(app, extracts):
    with open(extracts['stock'], 'rb') as handle:
        response = app.client.post('/api/upload/sheet', content_type='multipart/form-data',
                                   data={'file': (handle, 'stock_rijen.xlsx')})

    body = response.get_json()
    assert response.status_code == 200, body
    assert [grid['name'] for grid in body['grids']] == ['SAPUI5 Export']
    assert body['grids'][0]['rows'][2] == [3, [[0, 'M2', 's'], [1, 'NLX1', 's'], [2, 'veel', 's'], [3, 60, 'n'],
                                               [4, 20, 'n'], [5, 60, 'n']]]
    assert app.sessions == {} and stored_files(app) == {}         # it stores nothing


def test_a_workbook_alone_may_be_larger_than_the_sheet_that_comes_with_every_check(app, extracts, monkeypatch):
    monkeypatch.setattr(upload_check, 'VIEW_MAX_CELLS', 5)
    monkeypatch.setattr(upload_check, 'VIEW_MAX_CELLS_ALONE', 13)
    with open(extracts['stock'], 'rb') as handle:
        body = app.client.post('/api/upload/sheet', content_type='multipart/form-data',
                               data={'file': (handle, 'stock_rijen.xlsx')}).get_json()

    grid = body['grids'][0]
    assert [row[0] for row in grid['rows']] == [1, 2] and grid['cut_rows'] is True


def test_a_tab_without_a_file_or_with_a_file_that_is_no_workbook_is_refused(app):
    assert app.client.post('/api/upload/sheet', content_type='multipart/form-data', data={}).status_code == 400
    garbage = app.tmp / 'kapot.xlsx'
    garbage.write_bytes(b'dit is geen werkboek')
    with open(garbage, 'rb') as handle:
        response = app.client.post('/api/upload/sheet', content_type='multipart/form-data',
                                   data={'file': (handle, 'kapot.xlsx')})
    assert response.status_code == 400
    assert response.get_json()['error'].startswith('Het bestand kan niet worden getoond')


def test_a_reading_without_the_sheet_leaves_the_placing_to_the_page():
    record = {'sheet': 'EXP_ROUTING', 'columns': ROUTING_HEADER,
              'rows': [{'index': 0, 'role': 'read', 'material': 'M1', 'work_center': 'PBA01'}]}
    loader = SimpleNamespace(materials={}, machines={})

    reading = upload_check.extract_reading('routing', record, None, loader, upload_check.uom_state(loader, {}))

    assert reading['aligned'] is None and [row['row'] for row in reading['rows']] == [2]
    assert (reading['key_column'], reading['key_field']) == ('Material', 'material')


def test_rows_that_cannot_be_placed_on_the_sheet_are_not_drawn():
    """The loader read through pandas. When its row is not the row of the sheet
    (a material that differs), no row is drawn: a reading on the wrong row is
    worse than none. The columns still are."""
    sheet = Sheet('EXP_ROUTING', [ROUTING_HEADER, ['M1', 'PBA01', 'NLX1']])
    record = {'sheet': 'EXP_ROUTING', 'columns': ROUTING_HEADER,
              'rows': [{'index': 0, 'role': 'read', 'material': 'ANDER', 'work_center': 'PBA01'}]}
    loader = SimpleNamespace(materials={}, machines={})

    reading = upload_check.extract_reading('routing', record, [sheet], loader, upload_check.uom_state(loader, {}))

    assert reading['aligned'] is False and reading['rows'] == [] and reading['marks'] == []
    assert [c['name'] for c in reading['columns']] == ROUTING_HEADER


def test_a_header_that_is_not_the_one_pandas_read_is_not_drawn_on():
    sheet = Sheet('EXP_ROUTING', [['Iets anders'] + ROUTING_HEADER[1:], ['M1', 'PBA01', 'NLX1']])
    record = {'sheet': 'EXP_ROUTING', 'columns': ROUTING_HEADER,
              'rows': [{'index': 0, 'role': 'read', 'material': 'M1', 'work_center': 'PBA01'}]}
    loader = SimpleNamespace(materials={}, machines={})

    reading = upload_check.extract_reading('routing', record, [sheet], loader, upload_check.uom_state(loader, {}))

    assert reading['aligned'] is False and reading['rows'] == []


def test_a_material_number_that_pandas_read_as_a_decimal_is_the_same_row():
    sheet = Sheet('SAPUI5 Export', [STOCK_HEADER, [600000001, 'NLX1', 1.0, 1.0, 1.0, 1.0]])
    record = {'sheet': 'SAPUI5 Export', 'columns': STOCK_HEADER,
              'rows': [{'index': 0, 'role': 'read', 'material': '600000001.0'}]}
    loader = SimpleNamespace(materials={})

    reading = upload_check.extract_reading('stock', record, [sheet], loader, upload_check.uom_state(loader, {}))

    assert reading['aligned'] is True and reading['rows'][0]['row'] == 2


# Without a unit column: a unit on the row is the source's word and is never doubted.
# 1 t of bulk and 300 'tons' of an additive that is 300 kg: only the additive is suspect.
SUSPECT_HEADER = BOM_HEADER[:10]
SUSPECT_BOM = [['M1', 'Z1', '1', 'NLX1', 1.0, 1.0, 'Parent', 'Bulk', '', ''],
               ['M1', 'M2', '1', 'NLX1', 300.0, 1.0, 'Parent', 'Child', '', '']]


def test_a_component_that_looks_entered_in_kg_waits_for_a_decision_in_the_check(app):
    """The unit check of the BOM used to ask after the first calculation. Now
    the check shows the suspect, on its row and as a decision to take."""
    bom = _extract(app.tmp / 'bom_kg.xlsx', 'EXP_BOM', SUSPECT_HEADER, SUSPECT_BOM)

    check = preview(app, files={'bom': bom})

    assert [s['component_material'] for s in check['uom']['open']] == ['M2']
    assert check['uom']['open'][0]['proposed_factor'] == 0.001
    assert check['extracts']['bom']['reading']['rows'][1]['uom'] == 'suspect'
    assert 'uom' not in check['extracts']['bom']['reading']['rows'][0]      # the bulk is not doubted
    assert check['accepted'] is True        # a decision to take, not a refusal


def test_a_dismissed_suspect_is_no_longer_open(app, monkeypatch):
    from ui import uom_store

    bom = _extract(app.tmp / 'bom_kg.xlsx', 'EXP_BOM', SUSPECT_HEADER, SUSPECT_BOM)
    open_digest = preview(app, files={'bom': bom})['digest']
    monkeypatch.setattr(uom_store, 'get_dismissed', lambda: {'M2': True})

    check = preview(app, files={'bom': bom})

    assert check['uom']['open'] == []
    assert 'uom' not in check['extracts']['bom']['reading']['rows'][1]
    assert check['digest'] != open_digest        # what waits for a decision is part of what is approved


def test_a_confirmed_factor_is_applied_and_shown_on_the_row(app):
    bom = _extract(app.tmp / 'bom_kg.xlsx', 'EXP_BOM', SUSPECT_HEADER, SUSPECT_BOM)
    app.config_overrides['uom_overrides'] = {'M2': 0.001}

    check = preview(app, files={'bom': bom})

    assert check['uom']['open'] == [] and check['uom']['applied'] == {'M2': 0.001}
    row = check['extracts']['bom']['reading']['rows'][1]
    assert (row['uom'], row['override']) == ('converted', 0.001)


def test_what_the_check_showed_is_kept_as_seen_and_not_said_again(app, extracts):
    """After the check the planner starts from a clean slate. The answer to an
    approved commit carries no warnings: they were all in the check. The
    session keeps what was seen, worded as the application words it later,
    so that it is not shown again."""
    from modules.forecast_engine import uncovered_warning

    gap = forecast_workbook(app.tmp / 'gap.xlsx', [
        ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M03'],
        ['M1 - Parent', 90.0, 95.0, 100.0, 120.0]])
    sent = dict(files=dict(extracts, forecast=gap), names={'forecast': 'vraag_november.xlsx'})
    check = preview(app, **sent)

    body = post(app, approved=check['digest'], **sent).get_json()

    assert body['success'] is True and body['warnings'] == []
    assert [w['source'] for w in check['warnings']] == ['Upload', 'Forecast', 'SAPUI5 Export']
    seen = app.sessions[body['session_id']]['metadata']['acknowledged']
    assert seen['load_warnings'] == [
        [w['source'], w['message']] for w in check['warnings'] if w['source'] != 'Upload'
    ] + [['Forecast', uncovered_warning(['2026-02'], 3, ['2025-11', '2025-12', '2026-01', '2026-03'])]]
    assert seen['master_consistency'] == [['Z7', 'missing']]


def test_what_was_seen_is_worded_with_the_upload_folder_the_files_are_read_from(tmp_path):
    staging, folder = tmp_path / '_staging_1', tmp_path
    loader = SimpleNamespace(load_warnings=[{'source': 'X', 'message': f'Kapot: {staging}{os.sep}stock.xlsx'}],
                             master_consistency_warnings=[], forecast_periods=[])

    seen = upload_check.acknowledged_at_upload(loader, staging, folder, None)

    assert seen == {'load_warnings': [['X', f'Kapot: {folder}{os.sep}stock.xlsx']], 'master_consistency': []}


def test_an_upload_without_the_check_answers_with_its_warnings_as_it_always_did(app):
    body = post(app, names={'forecast': 'vraag_november.xlsx'}).get_json()

    assert body['warnings'][0].startswith('Wrong file for Forecast field')
    assert app.sessions[body['session_id']]['metadata']['acknowledged'] is None


def test_the_results_leave_out_what_was_seen_at_the_upload():
    """What the planner saw and approved is not shown again; anything else
    (other master data since, another calculation) still is."""
    from flask import Flask

    from ui.routes.read import create_read_blueprint

    seen, fresh = {'source': 'Forecast', 'message': 'gezien'}, {'source': 'Forecast', 'message': 'nieuw'}
    engine = SimpleNamespace(results={}, data=SimpleNamespace(
        periods=['2026-01'], load_warnings=[seen, fresh],
        master_consistency_warnings=[{'material': 'Z7', 'issue': 'missing'},
                                     {'material': 'Z8', 'issue': 'missing'},
                                     {'material': 'Z7', 'issue': 'inactive'}]))
    session = {'id': 's', 'metadata': {'acknowledged': {
        'load_warnings': [['Forecast', 'gezien']], 'master_consistency': [['Z7', 'missing']]}}}
    flask_app = Flask(__name__)
    flask_app.register_blueprint(create_read_blueprint(lambda: (session, engine), lambda row: {},
                                                       lambda current_engine: {}))

    payload = flask_app.test_client().get('/api/results').get_json()

    assert payload['load_warnings'] == [fresh]
    assert payload['master_consistency'] == [{'material': 'Z8', 'issue': 'missing'},
                                             {'material': 'Z7', 'issue': 'inactive'}]


def test_the_warning_of_a_calculation_about_months_without_a_column_is_worded_once():
    """The upload check writes down, as seen, the very sentence each calculation gives."""
    from modules.forecast_engine import uncovered_warning

    assert uncovered_warning(['2026-02', '2026-03'], 12, ['2025-10', '2026-01']) == (
        "Het forecastbestand heeft geen kolom voor 2 van de 12 planningsmaanden (2026-02, 2026-03); "
        "het bestand loopt van 2025-10 t/m 2026-01. Voor die maanden rekent het plan met forecast 0.")
    assert '...' in uncovered_warning([f'2026-{m:02d}' for m in range(1, 9)], 12, ['2025-10'])


def test_the_calculation_gives_that_warning_for_the_months_the_check_ticked_off(app):
    from modules.forecast_engine import uncovered_warning

    gap = forecast_workbook(app.tmp / 'gap.xlsx', [
        ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M03'],
        ['M1 - Parent', 90.0, 95.0, 100.0, 120.0]])
    check = preview(app, files={'forecast': gap})
    body = post(app, files={'forecast': gap}, approved=check['digest']).get_json()

    engine = calculate(app)

    expected = ['Forecast', uncovered_warning(check['planning']['uncovered'], 3,
                                              ['2025-11', '2025-12', '2026-01', '2026-03'])]
    assert [expected[0], expected[1]] in [[w['source'], w['message']] for w in engine.data.load_warnings]
    assert expected in app.sessions[body['session_id']]['metadata']['acknowledged']['load_warnings']


# ---------------------------------------------------------------------------
# The sheet the planner chose: from the check into every later reading
# ---------------------------------------------------------------------------

@pytest.fixture
def two_sheets(app):
    """A workbook from an English Excel: two sheets with a table, none called Blad1."""
    path = app.tmp / 'two_sheets.xlsx'
    forecast_workbook(path, TABLE, {'Sheet2': OTHER})
    import openpyxl
    workbook = openpyxl.load_workbook(str(path))
    workbook['Blad1'].title = 'Sheet1'
    workbook.save(str(path))
    return str(path)


def test_two_candidate_sheets_are_offered_as_a_choice(app, two_sheets):
    check = preview(app, files={'forecast': two_sheets})

    assert check['accepted'] is False
    assert 'Meer dan één blad bevat een forecasttabel' in check['refusals'][0]
    assert [(s['name'], s['table'], s['materials']) for s in check['sheets']] == [
        ('Sheet1', True, 1), ('Sheet2', True, 1)]
    assert check['forecast_sheet'] is None


def test_the_chosen_sheet_is_what_the_check_shows(app, two_sheets):
    check = preview(app, files={'forecast': two_sheets}, forecast_sheet='Sheet2')

    assert check['accepted'] is True and check['refusals'] == []
    assert check['forecast_sheet'] == 'Sheet2'
    summary = check['forecast']['summary']
    assert (summary['sheet'], summary['sheet_chosen']) == ('Sheet2', True)
    assert [m['total_planned'] for m in check['forecast']['months']] == [3.0, 4.0, 5.0]
    assert check['digest'] != preview(app, files={'forecast': two_sheets},
                                      forecast_sheet='Sheet1')['digest']


def test_the_chosen_sheet_is_read_at_every_later_reading_of_the_session(app, two_sheets, tmp_path):
    """Upload, calculation, the session store on disk and the rebuild after a
    restart: all read the sheet that was chosen, none the other one."""
    from ui.engine_rebuild import build_clean_engine_for_session
    from ui.session_store import load_sessions_from_disk, save_sessions_to_disk

    digest = preview(app, files={'forecast': two_sheets}, forecast_sheet='Sheet2')['digest']
    body = post(app, files={'forecast': two_sheets}, forecast_sheet='Sheet2',
                approved=digest).get_json()
    assert body['success'] is True and body['summary']['forecast']['sheet'] == 'Sheet2'
    session = app.sessions[body['session_id']]
    assert session['extract_files'][FORECAST_SHEET_KEY] == 'Sheet2'
    assert sorted(session['extract_files']) == ['bom', 'forecast', 'forecast_sheet', 'routing', 'stock']

    calculated = demand(calculate(app))
    assert calculated == {'M1': {'2026-01': 3.0, '2026-02': 4.0, '2026-03': 5.0}}

    store = tmp_path / 'sessions_store.json'
    save_sessions_to_disk(app.sessions, body['session_id'], store, lambda sess, engine: {})
    restored, active = load_sessions_from_disk(store)
    assert active == body['session_id']
    assert restored[active]['extract_files'] == session['extract_files']
    assert demand(build_clean_engine_for_session(restored[active], {})) == calculated


def test_a_sheet_name_is_sent_and_matched_with_its_spaces(app):
    """Excel allows a sheet name that ends in a space. Two sheets that differ
    in that space only are two sheets; trimming the choice would read the
    other one."""
    import openpyxl

    path = app.tmp / 'spaces.xlsx'
    workbook = openpyxl.Workbook()
    workbook.active.title = 'Plan'
    for row in TABLE:
        workbook.active.append(row)
    spaced = workbook.create_sheet('Plan ')
    for row in OTHER:
        spaced.append(row)
    workbook.save(str(path))

    check = preview(app, files={'forecast': str(path)}, forecast_sheet='Plan ')

    assert check['accepted'] is True and check['forecast_sheet'] == 'Plan '
    assert check['forecast']['summary']['sheet'] == 'Plan '
    assert [m['total_file'] for m in check['forecast']['months']] == [3.0, 4.0, 5.0]
    body = post(app, files={'forecast': str(path)}, forecast_sheet='Plan ',
                approved=check['digest']).get_json()
    assert app.sessions[body['session_id']]['extract_files'][FORECAST_SHEET_KEY] == 'Plan '


def test_an_upload_without_a_check_takes_the_sheet_choice_as_well(app, two_sheets):
    assert post(app, files={'forecast': two_sheets}).status_code == 400      # still ambiguous

    body = post(app, files={'forecast': two_sheets}, forecast_sheet='Sheet1').get_json()

    assert body['success'] is True and body['summary']['forecast']['sheet'] == 'Sheet1'
    assert app.sessions[body['session_id']]['extract_files'][FORECAST_SHEET_KEY] == 'Sheet1'


def test_an_upload_without_a_choice_stores_no_sheet(app):
    body = post(app).get_json()

    assert FORECAST_SHEET_KEY not in app.sessions[body['session_id']]['extract_files']


def test_a_chosen_sheet_that_the_workbook_does_not_have_is_refused(app, two_sheets):
    check = preview(app, files={'forecast': two_sheets}, forecast_sheet='Blad1')

    assert check['accepted'] is False
    assert "gekozen blad 'Blad1' staat niet in het forecastbestand" in check['refusals'][0]
    assert [s['name'] for s in check['sheets']] == ['Sheet1', 'Sheet2']
    response = post(app, files={'forecast': two_sheets}, forecast_sheet='Blad1')
    assert response.status_code == 400 and app.sessions == {}


def test_a_session_whose_chosen_sheet_is_gone_does_not_fall_back_on_another(app, two_sheets):
    """The file was replaced by one without the chosen sheet. Reading the
    table that happens to be on another sheet would be a silent change of the
    plan: the rebuild refuses instead."""
    from ui.engine_rebuild import build_clean_engine_for_session

    body = post(app, files={'forecast': two_sheets}, forecast_sheet='Sheet2').get_json()
    session = app.sessions[body['session_id']]
    session['parameters'] = {'planning_month': None, 'months_actuals': 1, 'months_forecast': 3}
    forecast_workbook(session['extract_files']['forecast'], TABLE)      # one sheet: Blad1

    with pytest.raises(ForecastLayoutError, match="gekozen blad 'Sheet2' staat niet"):
        build_clean_engine_for_session(session, {})


def test_the_second_table_of_a_workbook_is_shown_next_to_the_one_that_was_read(app):
    """Blad1 is read as before; the check shows that Blad2 holds a table too."""
    both = forecast_workbook(app.tmp / 'both.xlsx', TABLE, {'Blad2': OTHER})

    check = preview(app, files={'forecast': both})

    assert check['accepted'] is True and check['forecast']['summary']['sheet'] == 'Blad1'
    assert [(s['name'], s['table']) for s in check['sheets']] == [('Blad1', True), ('Blad2', True)]
