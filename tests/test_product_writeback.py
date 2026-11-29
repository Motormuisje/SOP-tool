"""Toegevoegde producten naar de bronbestanden schrijven.

De toets van de hele actie: de planning uit de nieuwe bestanden en de nieuwe
masterdata, zonder overlay, is dezelfde als de planning uit de oude bestanden
met de overlay (``plan_differences`` geeft niets terug). De oorspronkelijke
bestanden blijven byte voor byte zoals ze waren.
"""

import hashlib
import json
import zipfile
from pathlib import Path

import openpyxl
import pytest

from modules import forecast_adjustments
from modules.extract_writer import ExtractSheet, ExtractWriteError, write_forecast_rows
from modules.extract_writer import _save as _save_exact
from modules.forecast_table import read_forecast_workbook
from modules.master_data import serialize_master
from modules.planning_engine import PlanningEngine
from modules.product_overlay import apply_product_overlay, validate_added_product
from modules.product_writeback import (
    WriteBackError,
    master_with_products,
    plan_differences,
    rebase_adjustments,
    write_files,
)
from tests.master_fixtures import fake_master_loader, write_extract_files

pytestmark = pytest.mark.no_fixture

PLANNING = dict(planning_month='2026-01', months_actuals=1, months_forecast=3)
WHO = {'by': 'Planner', 'at': '2026-11-26T10:00:00'}


def _master():
    return json.loads(json.dumps(serialize_master(fake_master_loader()), default=str))


def _sha(path) -> str:
    return hashlib.sha256(Path(str(path)).read_bytes()).hexdigest()


def _engine(master, files, products=None, uom=None):
    overrides = {}
    if products:
        overrides['added_products'] = products
    if uom:
        overrides['uom_overrides'] = uom
    engine = PlanningEngine(None, extract_files=dict(files), config_overrides=overrides,
                            master_data=master, **PLANNING)
    engine.run()
    return engine


def _product(number='900000001', **fields):
    product = dict(material_number=number, name='Nieuw product', product_type='bulk',
                   product_family='Testfamilie', sourcing=None, flat_volume=None, volumes={},
                   starting_stock=0, safety_stock=0, bom_as_parent=[], bom_as_child=[],
                   routing=[], lead_time=0, moq=0, pap_fraction=None, sales_price=0,
                   raw_material_cost=0, default_inventory_value=0)
    product.update(fields)
    return validate_added_product(product)


FULL = dict(
    volumes={'2026-01': 40.0, '2026-02': 55.5, '2026-03': 0.0},
    starting_stock=12.5, safety_stock=7.0,
    bom_as_parent=[{'component': 'M2', 'qty_per': 0.25}],
    routing=[{'work_center': 'PBA01', 'base_quantity': 100.0, 'standard_time': 3.0}],
    sales_price=310.0, default_inventory_value=120.0)


def _written(tmp_path, products, files=None, master=None, uom=None):
    """Schrijf de producten weg; geeft (oude planning, nieuwe planning, nieuwe
    bestanden, verslag, kandidaat-masterdata, oude bestanden)."""
    files = files or write_extract_files(tmp_path)
    master = master or _master()
    reference = _engine(master, files, products, uom)
    new_files, report = write_files(files, tmp_path / 'nieuw', reference.data, products, uom)
    candidate_master = master_with_products(master, products)
    candidate = _engine(candidate_master, new_files, None, uom)
    return reference, candidate, new_files, report, candidate_master, files


# ---------------------------------------------------------------------------
# De toets: hetzelfde plan
# ---------------------------------------------------------------------------
def test_the_fixture_plans_the_months_the_tests_assume(tmp_path):
    engine = _engine(_master(), write_extract_files(tmp_path))
    assert engine.data.periods[:3] == ['2026-01', '2026-02', '2026-03']


def test_a_full_product_plans_the_same_from_the_files_as_from_the_overlay(tmp_path):
    products = [_product(**FULL)]
    reference, candidate, new_files, report, _master_after, old_files = _written(tmp_path, products)
    assert plan_differences(reference, candidate, products) == []
    assert [len(report[key]) for key in ('bom', 'routing', 'stock', 'forecast')] == [1, 1, 1, 1]
    # Het product staat nu echt in de planning uit de bestanden, niet als lege regel.
    line01 = {row.material_number: row.values for row in candidate.results['01. Demand forecast']}
    assert line01['900000001']['2026-02'] == 55.5
    assert set(new_files) == set(old_files)


def test_the_original_files_keep_their_bytes(tmp_path):
    files = write_extract_files(tmp_path)
    before = {key: _sha(path) for key, path in files.items()}
    _written(tmp_path, [_product(**FULL)], files=files)
    assert {key: _sha(path) for key, path in files.items()} == before


def test_a_file_that_gets_no_rows_is_copied_unchanged(tmp_path):
    products = [_product(flat_volume=25.0)]          # alleen forecast
    reference, candidate, new_files, report, _m, old_files = _written(tmp_path, products)
    assert plan_differences(reference, candidate, products) == []
    for key in ('bom', 'routing', 'stock'):
        assert report[key] == [] and _sha(new_files[key]) == _sha(old_files[key])
    assert _sha(new_files['forecast']) != _sha(old_files['forecast'])


def test_a_product_without_forecast_gets_no_forecast_row(tmp_path):
    products = [_product(safety_stock=30.0, starting_stock=4.0)]
    reference, candidate, new_files, report, _m, old_files = _written(tmp_path, products)
    assert plan_differences(reference, candidate, products) == []
    assert report['forecast'] == [] and _sha(new_files['forecast']) == _sha(old_files['forecast'])


def test_a_component_of_an_existing_parent_joins_that_parents_recipe(tmp_path):
    """M1 heeft in het bestand een recept; de nieuwe component krijgt hetzelfde
    stuklijstnummer, anders verdringt ze het recept of valt ze zelf weg."""
    products = [_product(product_type='raw', safety_stock=5.0,
                         bom_as_child=[{'parent': 'M1', 'qty_per': 0.1}])]
    reference, candidate, new_files, report, _m, _old = _written(tmp_path, products)
    assert plan_differences(reference, candidate, products) == []
    sheet = ExtractSheet(new_files['bom'], 'EXP_BOM')
    assert sheet.cell(report['bom'][0]['row'], 'Bill of Material') == sheet.cell(2, 'Bill of Material')
    assert report['bom'][0]['new_recipe'] is False
    components = sorted(item.component_material for item in candidate.data.bom
                        if item.parent_material == 'M1')
    assert components == ['900000001', 'M2']
    sheet.close()


def test_two_products_that_refer_to_each_other(tmp_path):
    products = [
        _product('900000001', flat_volume=10.0,
                 bom_as_parent=[{'component': '900000002', 'qty_per': 0.5}],
                 routing=[{'work_center': 'PBA01', 'base_quantity': 50.0, 'standard_time': 1.0}]),
        _product('900000002', name='Grondstof', product_type='raw', safety_stock=3.0,
                 lead_time=2, moq=20.0, raw_material_cost=45.0),
    ]
    reference, candidate, _new, report, master_after, _old = _written(tmp_path, products)
    assert plan_differences(reference, candidate, products) == []
    assert master_after['purchase']['lead_times']['900000002'] == 2
    assert '900000002' in master_after['purchase']['sheet_materials']
    assert len(report['bom']) == 1 and report['bom'][0]['new_recipe'] is True


def test_a_bought_and_made_product(tmp_path):
    products = [_product(flat_volume=20.0, sourcing='mix', pap_fraction=0.4, lead_time=1, moq=5.0,
                         bom_as_parent=[{'component': 'M2', 'qty_per': 1.5}],
                         routing=[{'work_center': 'PBA01', 'base_quantity': 10.0,
                                   'standard_time': 0.5}])]
    reference, candidate, _new, _report, master_after, _old = _written(tmp_path, products)
    assert plan_differences(reference, candidate, products) == []
    assert master_after['config']['purchased_and_produced'] == {'900000001': 0.4}


def test_plan_differences_sees_a_changed_quantity(tmp_path):
    """De toets is geen formaliteit: één ander getal in het nieuwe BOM-bestand valt op."""
    products = [_product(**FULL)]
    reference, _candidate, new_files, report, master_after, _old = _written(tmp_path, products)
    wb = openpyxl.load_workbook(new_files['bom'])
    ws = wb['EXP_BOM']
    headers = [cell.value for cell in ws[1]]
    ws.cell(row=report['bom'][0]['row'], column=headers.index('BILLOFMATERIALITEMQUANTITY') + 1,
            value=0.26)
    wb.save(new_files['bom'])
    found = plan_differences(reference, _engine(master_after, new_files), products)
    assert found and any('M2' in line or '900000001' in line for line in found)


def test_plan_differences_sees_existing_rows_that_read_differently(tmp_path):
    products = [_product(**FULL)]
    reference, _candidate, new_files, _report, master_after, _old = _written(tmp_path, products)
    wb = openpyxl.load_workbook(new_files['bom'])
    wb['EXP_BOM'].cell(row=2, column=7, value='Andere naam')       # Material Name van de oude regel
    wb.save(new_files['bom'])
    found = plan_differences(reference, _engine(master_after, new_files), products)
    assert any('BOM-bestand' in line for line in found)


# ---------------------------------------------------------------------------
# De valkuilen van de lezers
# ---------------------------------------------------------------------------
def _numeric_files(tmp_path):
    """Bestanden zoals SAP ze geeft: materiaalnummers en stuklijstnummers als getal."""
    def book(name, sheet, headers, rows):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = sheet
        ws.append(headers)
        for row in rows:
            ws.append(row)
        path = tmp_path / name
        wb.save(str(path))
        return str(path)

    return {
        'bom': book('bom_extract.xlsx', 'EXP_BOM',
                    ['Material', 'Component', 'Bill of Material', 'Plant',
                     'BILLOFMATERIALITEMQUANTITY', 'BOM Header Quantity in Base UoM',
                     'Material Name', 'Component Description', 'BOM Usage', 'Alternative BOM', 'PV'],
                    [[600001, 600002, 12345, 'NLX1', 2.0, 1.0, 'Parent', 'Child', 1, 1, 1],
                     [600001, 600003, 12345, 'NLX1', 500.0, 1000.0, 'Parent', 'Additief', 1, 1, 1],
                     [600001, 600002, 777, 'NLX1', 9.0, 1.0, 'Parent', 'Child', 3, 1, 1]]),
        'routing': book('routing_extract.xlsx', 'EXP_ROUTING',
                        ['Material', 'Work Center', 'Plant', 'Base Quantity', 'Standard Value 01',
                         'Material Description', 'PV'],
                        [[600001, 'PBA01', 'NLX1', 100.0, 2.0, 'Parent', 1]]),
        'stock': book('stock_extract.xlsx', 'SAPUI5 Export',
                      ['Material', 'Plant', 'Unrestricted Stock', 'Total Value', 'Total Stock',
                       'Value of Unrestricted Stock'],
                      [[600001, 'NLX1', 50.0, 500.0, 50.0, 500.0],
                       [600002, 'NLX1', '20.5 TO', 60.0, 20.5, 60.0]]),
        'forecast': book('forecast_extract.xlsx', 'Blad1',
                         ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M02',
                          '2026/M03'],
                         [['600001 - Parent', 90.0, 95.0, 100.0, 110.0, 120.0],
                          [None, 90.0, 95.0, 100.0, 110.0, 120.0]]),       # totaalregel
    }


def _numeric_master():
    master = _master()
    template = dict(master['materials'][0])
    master['materials'] = []
    for number, name, kind in ((600001, 'Parent', 'Bulk Product'), (600002, 'Child', 'Raw Material'),
                               (600003, 'Additief', 'Raw Material')):
        master['materials'].append({**template, 'material_number': str(number), 'name': name,
                                    'product_name': name, 'product_type': kind,
                                    'product_type_raw': kind})
    master['safety_stock'] = {}
    return master


def test_codes_are_written_the_way_the_column_holds_them(tmp_path):
    """Een getal in een kolom met getallen. Als tekst zou het ook lezen, maar een
    lege cel of een kommagetal zou van elk bestaand nummer '600001.0' maken."""
    products = [_product(**{**FULL, 'bom_as_parent': [{'component': '600002', 'qty_per': 0.25}],
                            'bom_as_child': [{'parent': '600001', 'qty_per': 0.05}]})]
    reference, candidate, new_files, report, _m, _old = _written(
        tmp_path, products, files=_numeric_files(tmp_path), master=_numeric_master())
    assert plan_differences(reference, candidate, products) == []
    sheet = ExtractSheet(new_files['bom'], 'EXP_BOM')
    own, joined = report['bom'][0]['row'], report['bom'][1]['row']
    assert sheet.cell(own, 'Material') == 900000001 and sheet.cell(own, 'Component') == 600002
    assert isinstance(sheet.cell(own, 'Bill of Material'), int)
    assert sheet.cell(own, 'Bill of Material') not in (12345, 777)
    assert sheet.cell(own, 'BOM Usage') == 1 and sheet.cell(own, 'PV') == 1
    # De nieuwe component van 600001 hoort bij het gebruikte recept (verbruik 1), niet bij verbruik 3.
    assert (sheet.cell(joined, 'Bill of Material'), sheet.cell(joined, 'BOM Usage')) == (12345, 1)
    sheet.close()
    assert {item.parent_material for item in candidate.data.bom} == {'600001', '900000001'}
    assert all('.' not in item.component_material for item in candidate.data.bom)


def test_a_text_code_in_a_column_of_numbers_keeps_the_other_numbers_whole(tmp_path):
    products = [_product('NIEUW-1', flat_volume=5.0, starting_stock=3.0,
                         bom_as_parent=[{'component': '600002', 'qty_per': 1.0}],
                         routing=[{'work_center': 'PBA01', 'base_quantity': 1.0,
                                   'standard_time': 1.0}])]
    reference, candidate, _new, _report, _m, _old = _written(
        tmp_path, products, files=_numeric_files(tmp_path), master=_numeric_master())
    assert plan_differences(reference, candidate, products) == []
    assert '600001' in candidate.data.stock_levels and 'NIEUW-1' in candidate.data.stock_levels


def test_a_component_with_a_unit_decision_is_written_in_tons_with_its_unit(tmp_path):
    """Het bestand heeft geen eenheidskolom en 600003 is als kg beslist (x 0,001).
    De nieuwe regel krijgt een eenheid: 0,25 TO, in een kolom Component UoM die
    de kopie erbij krijgt. Een regel met een eenheid rekent de lader niet om; de
    bestaande regels laten de kolom leeg en lezen zoals ze lazen."""
    uom = {'600003': 0.001}
    products = [_product(flat_volume=8.0, bom_as_parent=[{'component': '600003', 'qty_per': 0.25}],
                         routing=[{'work_center': 'PBA01', 'base_quantity': 1.0,
                                   'standard_time': 1.0}])]
    reference, candidate, new_files, report, _m, _old = _written(
        tmp_path, products, files=_numeric_files(tmp_path), master=_numeric_master(), uom=uom)
    assert plan_differences(reference, candidate, products) == []
    entry = report['bom'][0]
    assert (entry['unit'], entry['quantity']) == ('TO', 0.25) and 'Component UoM' in entry['note']
    sheet = ExtractSheet(new_files['bom'], 'EXP_BOM')
    assert sheet.cell(entry['row'], 'Component UoM') == 'TO'
    assert [sheet.cell(row, 'Component UoM') for row in (2, 3, 4)] == [None, None, None]
    sheet.close()


def test_a_unit_decision_made_after_writing_leaves_the_written_rows_alone(tmp_path):
    """Een omrekenfactor die pas na het schrijven voor een component wordt
    bevestigd (of gewijzigd, of ingetrokken), rekent de geschreven regel niet om:
    die staat in ton, met haar eenheid erbij. Zonder eenheid werd 0,25 ton per
    ton stil 0,00025 zodra M2 als kg werd beslist."""
    products = [_product(flat_volume=100.0, bom_as_parent=[{'component': 'M2', 'qty_per': 0.25}],
                         routing=[{'work_center': 'PBA01', 'base_quantity': 1.0,
                                   'standard_time': 1.0}])]
    reference, candidate, new_files, _report, candidate_master, old_files = _written(tmp_path, products)
    assert plan_differences(reference, candidate, products) == []
    later = {'M2': 0.001}                                                # na het schrijven beslist

    def edge(engine):
        return [item.quantity_per for item in engine.data.bom
                if (item.parent_material, item.component_material) == ('900000001', 'M2')]

    overlay = _engine(_master(), old_files, products, later)
    written = _engine(candidate_master, new_files, None, later)
    assert edge(overlay) == edge(written) == [0.25]


def test_a_number_that_is_already_in_a_file_is_refused(tmp_path):
    files = _numeric_files(tmp_path)
    wb = openpyxl.load_workbook(files['stock'])
    wb['SAPUI5 Export'].append([900000001, 'NLX1', 4.0, 0, 4.0, 0])
    wb.save(files['stock'])
    products = [_product(starting_stock=10.0, flat_volume=1.0)]
    reference = _engine(_numeric_master(), files, products)
    with pytest.raises(WriteBackError) as exc:
        write_files(files, tmp_path / 'nieuw', reference.data, products)
    assert 'staat al in het stockbestand' in str(exc.value)


def test_a_missing_column_is_refused_with_its_name(tmp_path):
    files = write_extract_files(tmp_path)
    wb = openpyxl.load_workbook(files['routing'])
    wb['EXP_ROUTING'].cell(row=1, column=4, value='Iets anders')        # was Base Quantity
    wb.save(files['routing'])
    products = [_product(**FULL)]
    reference = _engine(_master(), files, [_product(flat_volume=1.0)])
    with pytest.raises(WriteBackError) as exc:
        write_files(files, tmp_path / 'nieuw', reference.data, products)
    assert 'Base Quantity' in str(exc.value)


# ---------------------------------------------------------------------------
# Het forecastbestand
# ---------------------------------------------------------------------------
def test_new_rows_go_under_the_last_material_row_and_a_true_total_stays_true(tmp_path):
    files = _numeric_files(tmp_path)
    products = [_product(volumes={'2026-01': 40.0, '2026-02': 55.5})]
    reference, candidate, new_files, report, _m, _old = _written(
        tmp_path, products, files=files, master=_numeric_master())
    assert plan_differences(reference, candidate, products) == []
    assert report['forecast'][0]['row'] == 3
    table = read_forecast_workbook(new_files['forecast'])
    assert table.row_roles[3] == 'material' and table.row_roles[4] == 'total'
    assert not [w for w in table.warnings if 'niet de som' in w]
    ws = openpyxl.load_workbook(new_files['forecast'])['Blad1']
    assert [ws.cell(row=4, column=c).value for c in (2, 3, 4, 5, 6)] == [90.0, 95.0, 140.0, 165.5, 120.0]


def test_a_total_that_did_not_add_up_is_left_alone(tmp_path):
    files = _numeric_files(tmp_path)
    wb = openpyxl.load_workbook(files['forecast'])
    wb['Blad1'].cell(row=3, column=4, value=999.0)                      # 2026/M01 klopt niet meer
    wb.save(files['forecast'])
    products = [_product(volumes={'2026-01': 40.0, '2026-02': 55.5})]
    _ref, _cand, new_files, _report, _m, _old = _written(
        tmp_path, products, files=files, master=_numeric_master())
    ws = openpyxl.load_workbook(new_files['forecast'])['Blad1']
    assert ws.cell(row=4, column=4).value == 999.0 and ws.cell(row=4, column=5).value == 165.5


def test_what_stands_below_the_table_moves_down_with_its_marks(tmp_path):
    files = _numeric_files(tmp_path)
    wb = openpyxl.load_workbook(files['forecast'])
    ws = wb['Blad1']
    ws.cell(row=6, column=8, value='Opmerking van de planner')
    ws.merge_cells('H6:J6')
    ws.row_dimensions[6].hidden = True
    wb.save(files['forecast'])
    products = [_product('900000001', flat_volume=1.0), _product('900000002', flat_volume=2.0)]
    _ref, _cand, new_files, report, _m, _old = _written(
        tmp_path, products, files=files, master=_numeric_master())
    ws = openpyxl.load_workbook(new_files['forecast'])['Blad1']
    assert [entry['row'] for entry in report['forecast']] == [3, 4]
    assert ws.cell(row=8, column=8).value == 'Opmerking van de planner'
    assert [str(rng) for rng in ws.merged_cells.ranges] == ['H8:J8']
    assert ws.row_dimensions[8].hidden and not ws.row_dimensions[6].hidden


def test_a_month_the_file_has_no_column_for_is_refused_when_it_has_volume(tmp_path):
    files = write_extract_files(tmp_path)
    wb = openpyxl.load_workbook(files['forecast'])
    wb['Blad1'].delete_cols(6)                                          # 2026/M03 weg
    wb.save(files['forecast'])
    master = _master()
    with_volume = [_product(flat_volume=10.0)]
    reference = _engine(master, files, with_volume)
    with pytest.raises(WriteBackError) as exc:
        write_files(files, tmp_path / 'nieuw', reference.data, with_volume)
    assert '2026-03' in str(exc.value) and 'geen kolom' in str(exc.value)
    # Zonder volume in die maand past de regel wel, maar de gemiddelde forecast
    # (Line 01, tweede hulpkolom) zou veranderen: de overlay telt de maand als 0
    # mee, het bestand heeft haar niet. Dat is een verschil; er wordt niets
    # geschreven.
    fits = [_product(volumes={'2026-01': 10.0, '2026-02': 10.0})]
    reference, candidate, _new, _report, _m, _old = _written(tmp_path, fits, files=files, master=master)
    differences = plan_differences(reference, candidate, fits)
    assert any('01. Demand forecast' in line and 'tweede hulpkolom' in line
               for line in differences), differences


def test_adjustments_of_the_planner_move_with_the_rows_and_bind_to_the_new_file(tmp_path):
    """Een aanpassing op de totaalregel (rij 3) wijst na het invoegen naar rij 4;
    een aanpassing op de materiaalregel erboven blijft staan."""
    files = _numeric_files(tmp_path)
    items = [{'kind': 'cell', 'row': 2, 'col': 3, 'value': 101.0, 'reason': 'correctie', **WHO},
             {'kind': 'ignore_row', 'row': 3, **WHO},
             {'kind': 'last_row', 'row': 3, **WHO}]
    files['forecast_adjustments'] = forecast_adjustments.parse(
        {'items': items}).bound_to('Blad1', _sha(files['forecast'])).to_payload()
    products = [_product(volumes={'2026-01': 40.0, '2026-02': 55.5})]
    reference, candidate, new_files, _report, _m, _old = _written(
        tmp_path, products, files=files, master=_numeric_master())
    assert plan_differences(reference, candidate, products) == []
    payload = new_files['forecast_adjustments']
    assert payload['file_sha256'] == _sha(new_files['forecast'])
    rows = {item['kind']: item['row'] for item in payload['items']}
    assert rows == {'cell': 2, 'ignore_row': 4, 'last_row': 4}
    line01 = {row.material_number: row.values for row in candidate.results['01. Demand forecast']}
    assert line01['600001']['2026-01'] == 101.0                          # de correctie geldt nog


def test_rebase_leaves_columns_codes_and_the_header_alone():
    adjustments = forecast_adjustments.parse({'items': [
        {'kind': 'header_row', 'row': 1, **WHO}, {'kind': 'material_column', 'col': 0, **WHO},
        {'kind': 'column_month', 'col': 4, 'month': '2026-02', **WHO},
        {'kind': 'combine', 'code': 'X', **WHO},
        {'kind': 'read_row', 'row': 9, 'code': 'Y', **WHO},
        {'kind': 'read_row', 'row': 4, 'code': 'Z', **WHO},
        {'kind': 'last_row', 'row': 20, **WHO}]})
    moved = rebase_adjustments(adjustments, at=6, count=2).to_payload()['items']
    assert [(i['kind'], i.get('row')) for i in moved] == [
        ('header_row', 1), ('material_column', None), ('column_month', None), ('combine', None),
        ('read_row', 11), ('read_row', 4), ('last_row', 22)]


def test_merged_cells_across_the_last_material_row_are_refused(tmp_path):
    files = _numeric_files(tmp_path)
    wb = openpyxl.load_workbook(files['forecast'])
    wb['Blad1'].merge_cells('H2:H5')
    wb.save(files['forecast'])
    with pytest.raises(ExtractWriteError) as exc:
        write_forecast_rows(files['forecast'], tmp_path / 'uit.xlsx', 'Blad1', 2,
                            [('900000001 - Nieuw', {3: 1.0})], 0, [1, 2, 3, 4, 5], [2], [3])
    assert 'samengevoegde cellen' in str(exc.value)


# ---------------------------------------------------------------------------
# Masterdata, en een product dat er al in staat
# ---------------------------------------------------------------------------
def test_master_gets_the_product_as_the_overlay_planned_it(tmp_path):
    product = _product(**FULL, lead_time=3, moq=25.0, raw_material_cost=80.0)
    after = master_with_products(_master(), [product])
    record = next(m for m in after['materials'] if m['material_number'] == '900000001')
    assert (record['name'], record['product_type'], record['product_family'], record['is_active']) == (
        'Nieuw product', 'Bulk Product', 'Testfamilie', True)
    assert record['default_inventory_value'] == 120.0
    assert after['safety_stock']['900000001']['safety_stock'] == 7.0
    assert after['purchase']['lead_times']['900000001'] == 3
    assert after['purchase']['moq']['900000001'] == 25.0
    assert after['sales_prices']['900000001']['ex_works_revenue'] == 310.0
    assert after['material_costs']['900000001']['cost_per_unit'] == 80.0
    # Het origineel is niet aangeraakt, en zonder producten verandert er niets.
    assert master_with_products(_master(), []) == _master()


def test_a_product_that_is_also_in_the_master_still_rebuilds(tmp_path):
    """Het vinkje 'ook opnemen in de masterdata' liet het product in de overlay
    staan; daarna weigerde elke herbouw van de instantie met 'bestaat al'."""
    files = write_extract_files(tmp_path)
    product = _product(**FULL)
    master = _master()
    master['materials'].append({**master['materials'][0], 'material_number': '900000001',
                                'name': 'Nieuw product'})
    engine = _engine(master, files, [product])
    assert '900000001' in engine.data.materials
    assert engine.data.materials['900000001'].product_family == 'Testfamilie'   # de overlay geldt
    # Een NIEUW product onder een bekend nummer blijft geweigerd.
    with pytest.raises(ValueError) as exc:
        validate_added_product(product, engine.data)
    assert 'bestaat al' in str(exc.value)


def test_a_number_the_files_name_still_refuses_the_rebuild(tmp_path):
    files = write_extract_files(tmp_path)
    data = _engine(_master(), files).data
    with pytest.raises(ValueError) as exc:
        apply_product_overlay(data, [_product('M2', flat_volume=1.0)])
    assert 'bestaat al' in str(exc.value)


def test_writing_twice_from_the_new_files_is_refused_not_doubled(tmp_path):
    products = [_product(**FULL)]
    _ref, candidate, new_files, _report, _m, _old = _written(tmp_path, products)
    with pytest.raises(WriteBackError) as exc:
        write_files(new_files, tmp_path / 'nog_eens', candidate.data, products)
    assert 'staat al in het' in str(exc.value)


# ---------------------------------------------------------------------------
# Na de eerste review
# ---------------------------------------------------------------------------
def _longer_forecast(files):
    """Het forecastbestand met twee maanden na de horizon (2026/M04 en M05)."""
    wb = openpyxl.load_workbook(files['forecast'])
    ws = wb['Blad1']
    for column, (title, value) in enumerate((('2026/M04', 130.0), ('2026/M05', 140.0)), start=7):
        ws.cell(row=1, column=column, value=title)
        ws.cell(row=2, column=column, value=value)
    wb.save(files['forecast'])
    return files


def test_the_table_end_set_on_the_last_material_row_takes_the_new_rows_in(tmp_path):
    """De planner zette het einde van de tabel op de laatste materiaalregel. Schuift
    dat einde niet mee, dan vallen de nieuwe regels erbuiten en leest de
    planning het product niet."""
    files = write_extract_files(tmp_path)
    files['forecast_adjustments'] = forecast_adjustments.parse(
        {'items': [{'kind': 'last_row', 'row': 2, **WHO}]}).bound_to(
        'Blad1', _sha(files['forecast'])).to_payload()
    products = [_product(volumes={'2026-01': 40.0, '2026-02': 55.5})]
    reference, candidate, new_files, _report, _m, _old = _written(tmp_path, products, files=files)
    assert plan_differences(reference, candidate, products) == []
    assert new_files['forecast_adjustments']['items'][0]['row'] == 3


def test_a_flat_volume_also_fills_the_later_months_of_the_file(tmp_path):
    """Met een vast volume per maand rekent de overlay ook in een langere horizon
    met dat volume. In het bestand staat het daarom in elke maand na het begin
    van de planning; de maanden ervoor blijven leeg."""
    files = _longer_forecast(write_extract_files(tmp_path))
    products = [_product(flat_volume=25.0)]
    reference, candidate, new_files, report, _m, _old = _written(tmp_path, products, files=files)
    assert plan_differences(reference, candidate, products) == []
    ws = openpyxl.load_workbook(new_files['forecast'])['Blad1']
    row = report['forecast'][0]['row']
    assert [ws.cell(row=row, column=c).value for c in range(2, 9)] == [
        None, None, 25.0, 25.0, 25.0, 25.0, 25.0]
    assert report['forecast'][0]['later_months'] == 2
    assert report['forecast'][0]['later_values'] == [25.0]
    # Met losse maandvolumes krijgen de latere maanden een 0, zoals de overlay ze zou rekenen.
    loose = [_product('900000002', volumes={'2026-01': 7.0})]
    _r, _c, files2, report2, _m2, _o2 = _written(tmp_path / 'los', loose,
                                                 files=_longer_forecast(write_extract_files(
                                                     (tmp_path / 'los').mkdir() or tmp_path / 'los')))
    ws = openpyxl.load_workbook(files2['forecast'])['Blad1']
    assert [ws.cell(row=report2['forecast'][0]['row'], column=c).value for c in range(4, 9)] == [
        7.0, 0.0, 0.0, 0.0, 0.0]


def test_a_forecast_read_by_position_gets_the_volumes_in_the_columns_it_reads(tmp_path):
    """Maastricht leest de forecast op positie (forecast op kalendermaand uit):
    planningsmaand i leest de kolom 'eerste kolom + actuals + 1 + i'. De volumes
    moeten in die kolommen staan, niet in de kolom van de eigen maand."""
    from modules.forecast_engine import ForecastEngine
    master = _master()
    master['config']['forecast_align_to_month'] = False
    files = _longer_forecast(write_extract_files(tmp_path))
    # Het bestand begint een maand later (2025/M12): met 1 actuals-maand leest
    # planningsmaand 2026-01 dan de kolom 2026/M02.
    wb = openpyxl.load_workbook(files['forecast'])
    wb['Blad1'].delete_cols(2)
    wb.save(files['forecast'])
    products = [_product(volumes={'2026-01': 40.0, '2026-02': 55.5, '2026-03': 3.0})]
    reference, candidate, _new, report, _m, _old = _written(tmp_path, products, files=files,
                                                            master=master)
    data = reference.data
    months = ForecastEngine.source_months(data.periods, False, data.forecast_first_period,
                                          data.forecast_actuals_months)
    assert months[:3] != data.periods[:3]                    # er is echt een verschuiving
    assert plan_differences(reference, candidate, products) == []
    written = report['forecast'][0]['volumes']
    assert [written[month] for month in months[:3]] == [40.0, 55.5, 3.0]
    # De kolommen 2025/M12 en 2026/M01 voeden geen planningsmaand (ze liggen vóór
    # het anker) en blijven leeg; 2026/M05 voedt 2026-04 en krijgt een 0.
    ws = openpyxl.load_workbook(_new['forecast'])['Blad1']
    titles = [ws.cell(row=1, column=c).value for c in range(1, 8)]
    row = report['forecast'][0]['row']
    cells = {titles[c - 1]: ws.cell(row=row, column=c).value for c in range(2, 8)}
    assert cells == {'2025/M12': None, '2026/M01': None, '2026/M02': 40.0, '2026/M03': 55.5,
                     '2026/M04': 3.0, '2026/M05': 0.0}
    line01 = {row.material_number: row.values for row in candidate.results['01. Demand forecast']}
    assert [line01['900000001'][p] for p in data.periods[:3]] == [40.0, 55.5, 3.0]


def test_a_component_keeps_the_unit_the_file_already_gives_it(tmp_path):
    """M2 staat in het bestand in KG. De nieuwe regel komt er ook in KG in: 250 KG,
    niet 0,25 'ton' naast regels in kilo."""
    files = write_extract_files(tmp_path)
    wb = openpyxl.load_workbook(files['bom'])
    ws = wb['EXP_BOM']
    ws.cell(row=1, column=11, value='Component UoM')
    ws.cell(row=2, column=11, value='KG')
    ws.cell(row=2, column=5, value=2000.0)                    # 2000 kg = 2 ton, zoals voorheen
    wb.save(files['bom'])
    products = [_product(**{**FULL, 'bom_as_parent': [{'component': 'M2', 'qty_per': 0.25}]})]
    reference, candidate, new_files, report, _m, _old = _written(tmp_path, products, files=files)
    assert plan_differences(reference, candidate, products) == []
    entry = report['bom'][0]
    assert (entry['unit'], entry['quantity']) == ('KG', pytest.approx(250.0))
    sheet = ExtractSheet(new_files['bom'], 'EXP_BOM')
    assert sheet.cell(entry['row'], 'Component UoM') == 'KG'
    sheet.close()


def test_a_wrong_link_without_demand_is_still_caught(tmp_path):
    """Zonder vraag zijn alle planningslijnen van het product 0, ook met een fout
    getal in de stuklijst. De toets kijkt daarom ook naar de ingelezen regels."""
    products = [_product(bom_as_parent=[{'component': 'M2', 'qty_per': 0.25}],
                         routing=[{'work_center': 'PBA01', 'base_quantity': 1.0,
                                   'standard_time': 1.0}])]
    reference, candidate, new_files, report, master_after, _old = _written(tmp_path, products)
    assert plan_differences(reference, candidate, products) == []
    wb = openpyxl.load_workbook(new_files['bom'])
    ws = wb['EXP_BOM']
    headers = [cell.value for cell in ws[1]]
    ws.cell(row=report['bom'][0]['row'], column=headers.index('BILLOFMATERIALITEMQUANTITY') + 1,
            value=0.3)
    wb.save(new_files['bom'])
    wrong = _engine(master_after, new_files)
    planned = {row.material_number for row in wrong.results['01. Demand forecast']
               if any(row.values.values())}
    assert '900000001' not in planned                         # geen vraag: de lijnen zien niets
    assert any('stuklijstregels' in line for line in plan_differences(reference, wrong, products))


def test_every_number_of_a_rewritten_file_keeps_all_its_digits(tmp_path):
    """openpyxl schrijft een kommagetal met 16 cijfers; Excel bewaart er 17. Zonder
    voorzorg verandert een kopie elk bestaand getal in het laatste cijfer (zo
    weigerde het echte forecastbestand eerst: 1234,5678901234567 werd
    1234,567890123457)."""
    precise = [1234.5678901234567, 0.42840710086173783, 190.23999999999998, 1e-05, 123456789.12345679]
    files = write_extract_files(tmp_path)
    for key, sheet, column in (('forecast', 'Blad1', 2), ('bom', 'EXP_BOM', 5), ('stock', 'SAPUI5 Export', 3)):
        wb = openpyxl.load_workbook(files[key])
        ws = wb[sheet]
        ws.cell(row=2, column=column, value=precise[0])
        if key == 'forecast':
            for offset, value in enumerate(precise[1:], start=1):
                ws.cell(row=2, column=column + offset, value=value)
        _save_exact(wb, files[key])         # zoals Excel: met alle cijfers
    products = [_product(**FULL)]
    reference, candidate, new_files, _report, _m, _old = _written(tmp_path, products, files=files)
    assert plan_differences(reference, candidate, products) == []
    row = openpyxl.load_workbook(new_files['forecast'])['Blad1'][2]
    assert [cell.value for cell in row[1:6]] == precise
    assert openpyxl.load_workbook(new_files['bom'])['EXP_BOM'].cell(row=2, column=5).value == precise[0]
    assert openpyxl.load_workbook(new_files['stock'])['SAPUI5 Export'].cell(row=2, column=3).value == precise[0]


def test_a_product_in_the_master_plans_only_with_what_it_says_itself(tmp_path):
    """Een andere instantie schreef het product met levertijd, bestelhoeveelheid,
    verdeling, prijs en kost naar de masterdata; deze instantie heeft het product
    nog als toegevoegd product, zonder die velden. Ze erft ze niet stil."""
    files = write_extract_files(tmp_path)
    twin = _product(flat_volume=10.0)
    elsewhere = _product(flat_volume=10.0, lead_time=3, moq=20.0, sourcing='mix', pap_fraction=0.5,
                         sales_price=99.0, raw_material_cost=7.0)
    master = master_with_products(_master(), [elsewhere])
    data = _engine(master, files, [twin]).data
    assert '900000001' not in data.purchase_lead_times
    assert '900000001' not in data.purchase_moq and '900000001' not in data.purchase_sheet_materials
    assert '900000001' not in data.purchased_and_produced
    assert '900000001' not in data.sales_prices and '900000001' not in data.material_costs
    # Een verdeling die de instantie zelf instelde, blijft gelden.
    engine = PlanningEngine(None, extract_files=dict(files),
                            config_overrides={'added_products': [twin],
                                              'purchased_and_produced': '900000001:0.3'},
                            master_data=master, **PLANNING)
    engine.run()
    assert engine.data.purchased_and_produced.get('900000001') == 0.3


def test_writing_again_clears_what_the_product_leaves_empty(tmp_path):
    """Staat het product al in de masterdata met een levertijd en heeft het
    toegevoegde product er geen, dan staat er na het schrijven ook geen meer."""
    products = [_product(**FULL)]
    master = master_with_products(_master(), [_product(**FULL, lead_time=4, moq=12.0,
                                                       raw_material_cost=3.0)])
    reference, candidate, _new, _report, after, _old = _written(tmp_path, products, master=master)
    assert plan_differences(reference, candidate, products) == []
    assert '900000001' not in after['purchase']['lead_times']
    assert '900000001' not in after['purchase']['moq']
    assert '900000001' not in after['purchase']['sheet_materials']
    assert '900000001' not in after['material_costs']


def test_a_total_is_judged_on_the_values_as_the_reader_sees_them(tmp_path):
    """De planner corrigeerde in de controle een materiaalcel (100 wordt 105); de
    totaalregel zegt 105 en klopt dus met wat de lezer ziet. Na het invoegen telt
    het totaal het product mee. (Een correctie op een totaalregel zelf weigert de
    lezer: een celcorrectie hoort op een materiaalregel.)"""
    files = _numeric_files(tmp_path)
    wb = openpyxl.load_workbook(files['forecast'])
    wb['Blad1'].cell(row=3, column=4, value=105.0)                   # totaal 2026/M01
    wb.save(files['forecast'])
    files['forecast_adjustments'] = forecast_adjustments.parse({'items': [
        {'kind': 'cell', 'row': 2, 'col': 3, 'value': 105.0, 'reason': 'correctie', **WHO}]}
    ).bound_to('Blad1', _sha(files['forecast'])).to_payload()
    products = [_product(volumes={'2026-01': 40.0, '2026-02': 55.5})]
    reference, candidate, new_files, _report, _m, _old = _written(
        tmp_path, products, files=files, master=_numeric_master())
    assert plan_differences(reference, candidate, products) == []
    item = new_files['forecast_adjustments']['items'][0]
    assert (item['row'], item['col'], item['value']) == (2, 3, 105.0)      # boven het invoegpunt
    ws = openpyxl.load_workbook(new_files['forecast'])['Blad1']
    assert ws.cell(row=4, column=4).value == 145.0
    table = read_forecast_workbook(new_files['forecast'], adjustments=forecast_adjustments.parse(
        new_files['forecast_adjustments']))
    assert not [w for w in table.warnings if 'niet de som' in w]


def test_small_quantities_and_large_amounts_are_compared_without_slack():
    """1e-7 per ton is iets anders dan 9e-7 per ton, ook al is het verschil kleiner
    dan een miljoenste; en 500 euro op een biljoen is een verschil."""
    from types import SimpleNamespace
    from modules.product_writeback import _row_difference, _same_numbers
    assert not _same_numbers([('P', 'C', False, 1e-7)], [('P', 'C', False, 9e-7)])
    assert not _same_numbers([('P', 'C', False, 1e-11)], [('P', 'C', False, 9e-11)])
    assert _same_numbers([('P', 'C', False, 0.25)], [('P', 'C', False, (0.25 / 0.001) * 0.001)])
    row = lambda value: SimpleNamespace(values={'2026-01': value}, starting_stock=None,   # noqa: E731
                                        aux_column='')
    assert _row_difference(row(1_000_000_000_000.0), row(1_000_000_000_500.0))
    assert _row_difference(row(10.0), row(10.0 + 1e-13)) is None


def test_text_that_looks_like_a_formula_stays_text(tmp_path):
    products = [_product(name='=1+1', flat_volume=5.0,
                         bom_as_parent=[{'component': 'M2', 'qty_per': 0.5}],
                         routing=[{'work_center': 'PBA01', 'base_quantity': 1.0,
                                   'standard_time': 1.0}])]
    reference, candidate, new_files, report, _m, _old = _written(tmp_path, products)
    assert plan_differences(reference, candidate, products) == []
    for read_values in (True, False):
        sheet = openpyxl.load_workbook(new_files['bom'], data_only=read_values)['EXP_BOM']
        headers = [cell.value for cell in sheet[1]]
        assert sheet.cell(row=report['bom'][0]['row'],
                          column=headers.index('Material Name') + 1).value == '=1+1'
    label = openpyxl.load_workbook(new_files['forecast'], data_only=True)['Blad1'].cell(
        row=report['forecast'][0]['row'], column=1).value
    assert label == '900000001 - =1+1'


def test_an_empty_merged_and_hidden_row_under_the_table_moves_down(tmp_path):
    files = write_extract_files(tmp_path)
    wb = openpyxl.load_workbook(files['forecast'])
    ws = wb['Blad1']
    ws.merge_cells('A3:C3')
    ws.row_dimensions[3].hidden = True
    wb.save(files['forecast'])
    products = [_product(flat_volume=6.0)]
    reference, candidate, new_files, report, _m, _old = _written(tmp_path, products, files=files)
    assert plan_differences(reference, candidate, products) == []
    ws = openpyxl.load_workbook(new_files['forecast'])['Blad1']
    assert report['forecast'][0]['row'] == 3
    assert [str(rng) for rng in ws.merged_cells.ranges] == ['A4:C4']
    assert ws.row_dimensions[4].hidden and not ws.row_dimensions[3].hidden


def test_a_number_with_a_leading_zero_is_refused(tmp_path):
    files = write_extract_files(tmp_path)
    products = [_product('0123', starting_stock=2.0)]
    reference = _engine(_master(), files, [_product(flat_volume=1.0)])
    with pytest.raises(WriteBackError) as exc:
        write_files(files, tmp_path / 'nieuw', reference.data, products)
    assert 'voorloopnul' in str(exc.value)


def test_the_check_builds_on_the_same_sources_as_a_rebuild(monkeypatch):
    """Een instantie met een eigen werkboek rekent met de materialen van dat
    werkboek, met de app-masterdata eroverheen. De toets moet op dezelfde basis
    rekenen, anders vergelijkt ze een andere planning dan die van de instantie."""
    import ui.engine_rebuild as rebuild
    seen = []

    class Recorder:
        def __init__(self, file_path, **kwargs):
            seen.append((file_path, kwargs))

        def run(self):
            return None

    monkeypatch.setattr(rebuild, 'PlanningEngine', Recorder)
    monkeypatch.setattr('ui.master_source._store_master', lambda: ({'versie': 'nu'}, 7))
    sess = {'file_path': 'C:/data/werkboek.xlsm', 'extract_files': {'bom': 'b.xlsx'},
            'parameters': {'planning_month': '2026-01', 'months_actuals': 1, 'months_forecast': 3}}
    rebuild.build_clean_engine_for_session(sess, {})
    rebuild.build_candidate_engine(sess, {}, {'bom': 'nieuw.xlsx'}, {'versie': 'kandidaat'}, {})
    (clean_path, clean), (candidate_path, candidate) = seen
    assert clean_path == candidate_path == 'C:/data/werkboek.xlsm'
    assert candidate['master_data'] == {'versie': 'kandidaat'}
    assert candidate['extract_files'] == {'bom': 'nieuw.xlsx'}
    for key in ('planning_month', 'months_actuals', 'months_forecast'):
        assert candidate[key] == clean[key]


def test_a_code_that_pandas_reads_as_empty_is_refused(tmp_path):
    products = [_product('NA', starting_stock=3.0)]
    reference = _engine(_master(), write_extract_files(tmp_path), [_product(flat_volume=1.0)])
    with pytest.raises(WriteBackError) as exc:
        write_files(write_extract_files(tmp_path), tmp_path / 'nieuw', reference.data, products)
    assert 'als lege cel' in str(exc.value)


def test_a_column_of_numbers_with_empty_cells_is_refused_before_it_changes_old_rows(tmp_path):
    files = _numeric_files(tmp_path)
    wb = openpyxl.load_workbook(files['stock'])
    ws = wb['SAPUI5 Export']
    ws.append([None, 'NLX1', 1.0, 0, 1.0, 0])                  # een regel zonder materiaal
    ws.append([600003, 'NLX1', 2.0, 0, 2.0, 0])
    wb.save(files['stock'])
    products = [_product(starting_stock=5.0)]
    reference = _engine(_numeric_master(), files, products)
    with pytest.raises(WriteBackError) as exc:
        write_files(files, tmp_path / 'nieuw', reference.data, products)
    assert 'lege cellen' in str(exc.value) and "'Material'" in str(exc.value)


def test_an_excel_table_on_the_forecast_sheet_is_refused(tmp_path):
    from openpyxl.worksheet.table import Table
    files = _numeric_files(tmp_path)
    wb = openpyxl.load_workbook(files['forecast'])
    wb['Blad1'].add_table(Table(displayName='Forecast', ref='A1:F3'))
    wb.save(files['forecast'])
    products = [_product(flat_volume=4.0)]
    reference = _engine(_numeric_master(), files, products)
    with pytest.raises(WriteBackError) as exc:
        write_files(files, tmp_path / 'nieuw', reference.data, products)
    assert 'Excel-tabel' in str(exc.value)


def test_a_master_material_with_another_name_is_another_product(tmp_path):
    """Alleen een masterrecord onder dezelfde naam is dit product (het vinkje of
    het wegschrijven zette het er zo in). Onder een andere naam is het een ander
    materiaal: de herbouw weigert dan, met een melding die dat zegt."""
    files = write_extract_files(tmp_path)
    master = _master()
    master['materials'].append({**master['materials'][0], 'material_number': '900000001',
                                'name': 'Iets heel anders'})
    with pytest.raises(ValueError) as exc:
        _engine(master, files, [_product(**FULL)])
    assert 'staat in de masterdata als "Iets heel anders"' in str(exc.value)


def test_a_product_that_is_also_in_the_master_says_so(tmp_path):
    files = write_extract_files(tmp_path)
    master = _master()
    master['materials'].append({**master['materials'][0], 'material_number': '900000001',
                                'name': '  nieuw   PRODUCT '})
    engine = _engine(master, files, [_product(**FULL)])
    messages = [w['message'] for w in engine.data.load_warnings if w['source'] == 'Producten']
    assert messages and '900000001' in messages[0]


def test_a_number_written_as_text_counts_for_the_total_as_the_reader_reads_it(tmp_path):
    """De lezer leest een getal dat als tekst in een cel staat ('100') als getal.
    Het totaal klopte dus en telt het product mee; zonder die lezing leek het
    totaal niet te kloppen en bleef het 100 naast 140 aan materiaalvolume."""
    files = _numeric_files(tmp_path)
    wb = openpyxl.load_workbook(files['forecast'])
    wb['Blad1'].cell(row=2, column=4, value='100')                   # 2026/M01 als tekst
    wb.save(files['forecast'])
    products = [_product(volumes={'2026-01': 40.0, '2026-02': 55.5})]
    reference, candidate, new_files, _report, _m, _old = _written(
        tmp_path, products, files=files, master=_numeric_master())
    assert plan_differences(reference, candidate, products) == []
    ws = openpyxl.load_workbook(new_files['forecast'])['Blad1']
    assert ws.cell(row=2, column=4).value == '100'                   # de cel zelf blijft tekst
    assert [ws.cell(row=4, column=c).value for c in (4, 5)] == [140.0, 165.5]
    table = read_forecast_workbook(new_files['forecast'])
    assert not [w for w in table.warnings if 'niet de som' in w]


def test_line_breaks_and_tabs_in_text_are_kept():
    from modules.product_writeback import _excel_text
    assert _excel_text('Calcium\ncarbonaat\r\n\tfijn\x01\x0b\x1f') == 'Calcium\ncarbonaat\r\n\tfijn'


# ---------------------------------------------------------------------------
# Review-ronde 4, tweede reviewer
# ---------------------------------------------------------------------------
def test_a_product_already_in_the_master_keeps_what_the_added_product_does_not_know():
    """Stond het product al in de masterdata, met gegevens die een toegevoegd
    product niet kent (een machinegroep, een productielijn, een strategische
    voorraad, een lotgrootte), dan blijven die staan; wat het product wel kent,
    overschrijft, ook een leeg veld. De voorvertoning noemt elke wijziging."""
    from modules.product_writeback import master_changes
    master = master_with_products(_master(), [_product(**FULL, lead_time=3)])
    record = next(m for m in master['materials'] if m['material_number'] == '900000001')
    record.update(mill_machine_group='1', production_line='L1', spc_product='SPC')
    master['safety_stock']['900000001'].update(strategic_stock=50.0, lot_size=25.0, safety_stock=9.0)
    after = master_with_products(master, [_product(**FULL)])
    record = next(m for m in after['materials'] if m['material_number'] == '900000001')
    assert (record['mill_machine_group'], record['production_line'], record['spc_product']) == (
        '1', 'L1', 'SPC')
    assert record['name'] == 'Nieuw product'
    safety = after['safety_stock']['900000001']
    assert (safety['strategic_stock'], safety['lot_size'], safety['safety_stock']) == (50.0, 25.0, 7.0)
    assert '900000001' not in after['purchase']['lead_times']           # het product laat ze leeg
    assert master_changes(master, after, ['900000001']) == [
        '900000001: veiligheidsvoorraad 9 → 7; levertijd 3 → leeg']
    assert master_changes(after, after, ['900000001']) == []
    # Ook wat de lijst eerst niet noemde: of het actief is, en de prijs zoals de
    # planning haar leest (omzet gedeeld door volume).
    flipped = json.loads(json.dumps(after))
    next(m for m in flipped['materials'] if m['material_number'] == '900000001')['is_active'] = False
    flipped['sales_prices']['900000001']['volume_2025'] = 31.0               # 310 / 31 = 10 per eenheid
    assert master_changes(flipped, master_with_products(flipped, [_product(**FULL)]), ['900000001']) == [
        '900000001: actief nee → ja; verkoopprijs per eenheid 10 → 310; verkoopprijs: volume 31 → 1']


def test_every_stored_field_that_changes_is_named_also_when_the_plan_reads_the_same(tmp_path):
    """De verkoopprijs en de grondstofkost worden als record vervangen. Leest de
    planning dezelfde prijs (1000 voor 10 eenheden wordt 100 voor 1), dan
    verandert er toch wat er bewaard staat; de voorvertoning noemt het, net als
    een andere site of naam in die records."""
    from modules.product_writeback import master_changes
    product = _product(**FULL, raw_material_cost=4.0)
    master = master_with_products(_master(), [product])
    price = master['sales_prices']['900000001']
    assert price['ex_works_revenue'] == product['sales_price'] and price['volume_2025'] == 1.0
    price.update(ex_works_revenue=product['sales_price'] * 10, volume_2025=10.0, plant_code='ELDERS')
    master['material_costs']['900000001']['product_name'] = 'Oude naam'
    after = master_with_products(master, [product])
    lines = master_changes(master, after, ['900000001'])
    assert len(lines) == 1 and 'verkoopprijs per eenheid' not in lines[0]       # de planning leest hetzelfde
    for part in (f"verkoopprijs: omzet {product['sales_price'] * 10:g} → {product['sales_price']:g}",
                 'verkoopprijs: volume 10 → 1', 'verkoopprijs: site ELDERS →',
                 'grondstofkost: naam Oude naam → '):
        assert part in lines[0], (part, lines[0])


def test_no_change_hides_behind_how_it_is_shown(tmp_path):
    """Leeg naar 0, een extra veld dat op het scherm net zo heet als een ander,
    en twee getallen die er kort hetzelfde uitzien: elk staat in de lijst. Lege
    tekst tegen geen waarde (allebei 'leeg') niet."""
    from modules.product_writeback import master_changes
    product = _product(**{**FULL, 'raw_material_cost': 4.0, 'default_inventory_value': 0.0})
    master = master_with_products(_master(), [product])
    record = next(m for m in master['materials'] if m['material_number'] == '900000001')
    record['default_inventory_value'] = None                   # leeg → 0
    record['product_name'] = ''                                # '' tegen None: niet tonen
    price = master['sales_prices']['900000001']
    price['site'] = 'B'                                        # heet op het scherm als plant_code
    master['material_costs']['900000001']['cost_per_unit'] = 4.0000001
    after = master_with_products(master, [product])
    next(m for m in after['materials'] if m['material_number'] == '900000001')['product_name'] = None
    line = master_changes(master, after, ['900000001'])[0]
    assert 'voorraadwaarde leeg → 0' in line, line
    assert 'verkoopprijs: site B → leeg' in line, line             # het extra veld verdwijnt
    assert 'grondstofkost 4.0000001 → 4.0' in line, line           # exact, want kort allebei '4'
    assert 'productnaam' not in line, line


def test_what_stays_in_the_master_and_changes_the_plan_refuses_the_write(tmp_path):
    """Een strategische voorraad die al in de masterdata stond, blijft staan. De
    instantie rekende er niet mee (het toegevoegde product kent ze niet): de
    planning zou veranderen, dus wordt er niets geschreven."""
    products = [_product(**FULL)]
    master = master_with_products(_master(), products)
    master['safety_stock']['900000001']['strategic_stock'] = 50.0
    reference, candidate, _new, _report, after, _old = _written(tmp_path, products, master=master)
    assert after['safety_stock']['900000001']['strategic_stock'] == 50.0
    assert plan_differences(reference, candidate, products)


def test_labels_that_stay_in_the_master_do_not_block_the_write(tmp_path):
    products = [_product(**FULL)]
    master = master_with_products(_master(), products)
    record = next(m for m in master['materials'] if m['material_number'] == '900000001')
    record.update(spc_product='SPC-1', product_cluster='Cluster A')
    reference, candidate, _new, _report, after, _old = _written(tmp_path, products, master=master)
    assert plan_differences(reference, candidate, products) == []
    record = next(m for m in after['materials'] if m['material_number'] == '900000001')
    assert (record['spc_product'], record['product_cluster']) == ('SPC-1', 'Cluster A')


def _as_xlsm(path) -> str:
    """Een kopie als werkboek met macro's: een xlsm met een vbaProject."""
    target = str(Path(str(path)).with_suffix('.xlsm'))
    with zipfile.ZipFile(str(path)) as source, zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as out:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == '[Content_Types].xml':
                text = data.decode('utf-8').replace(
                    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml',
                    'application/vnd.ms-excel.sheet.macroEnabled.main+xml').replace(
                    '<Default Extension="xml"',
                    '<Default Extension="bin" ContentType="application/vnd.ms-office.vbaProject"/>'
                    '<Default Extension="xml"')
                data = text.encode('utf-8')
            if item.filename == 'xl/_rels/workbook.xml.rels':
                data = data.decode('utf-8').replace(
                    '</Relationships>',
                    '<Relationship Id="rIdVBA" Type="http://schemas.microsoft.com/office/2006/'
                    'relationships/vbaProject" Target="vbaProject.bin"/></Relationships>').encode('utf-8')
            out.writestr(item, data)
        out.writestr('xl/vbaProject.bin', b'macro-project')
    return target


def test_a_workbook_with_macros_keeps_them_and_stays_a_macro_workbook(tmp_path):
    """Zonder voorzorg schreef openpyxl een .xlsm als gewoon werkboek onder de
    naam .xlsm, zonder macro's: zo'n bestand opent Excel niet."""
    files = write_extract_files(tmp_path)
    files['forecast'] = _as_xlsm(files['forecast'])
    products = [_product(flat_volume=25.0)]
    reference, candidate, new_files, report, _m, _old = _written(tmp_path, products, files=files)
    assert plan_differences(reference, candidate, products) == [] and report['forecast']
    assert Path(new_files['forecast']).suffix == '.xlsm'
    with zipfile.ZipFile(new_files['forecast']) as archive:
        assert 'macroEnabled' in archive.read('[Content_Types].xml').decode('utf-8')
        assert archive.read('xl/vbaProject.bin') == b'macro-project'


def test_a_production_version_written_as_text_is_written_in_new_rows_too(tmp_path):
    """PV staat als tekst ('0001') in de bestanden, en pandas leest zo'n kolom als
    getallen. Een lege PV in een nieuwe regel maakte van elke bestaande '1' een
    '1.0' en blokkeerde het schrijven; de nieuwe regel krijgt de PV die het
    bestand het meest heeft."""
    files = _numeric_files(tmp_path)
    for key, sheet, column in (('bom', 'EXP_BOM', 11), ('routing', 'EXP_ROUTING', 7)):
        wb = openpyxl.load_workbook(files[key])
        ws = wb[sheet]
        for row in range(2, ws.max_row + 1):
            ws.cell(row=row, column=column).value = '0001'
        wb.save(files[key])
    products = [_product(flat_volume=5.0, bom_as_parent=[{'component': '600002', 'qty_per': 0.5}],
                         routing=[{'work_center': 'PBA01', 'base_quantity': 1.0,
                                   'standard_time': 1.0}])]
    reference, candidate, new_files, report, _m, _old = _written(
        tmp_path, products, files=files, master=_numeric_master())
    assert plan_differences(reference, candidate, products) == []
    bom, routing = ExtractSheet(new_files['bom'], 'EXP_BOM'), ExtractSheet(new_files['routing'], 'EXP_ROUTING')
    assert bom.cell(report['bom'][0]['row'], 'PV') == '0001'
    assert routing.cell(report['routing'][0]['row'], 'PV') == '0001'
    bom.close()
    routing.close()


def test_a_master_material_that_another_added_product_uses_can_be_added(tmp_path):
    """Het toevoegen toetst tegen de draaiende instantie, waarvan de data de
    stuklijstregels van de andere toegevoegde producten al bevat. Een nummer dat
    alleen de masterdata kent en dat een ander toegevoegd product als component
    gebruikt, staat daarmee niet 'in de bestanden'."""
    master = _master()
    master['materials'].append({**master['materials'][1], 'material_number': '900000002',
                                'name': 'Grondstof X', 'product_name': 'Grondstof X'})
    files = write_extract_files(tmp_path)
    p1 = _product('900000001', flat_volume=10.0,
                  bom_as_parent=[{'component': '900000002', 'qty_per': 0.5}],
                  routing=[{'work_center': 'PBA01', 'base_quantity': 10.0, 'standard_time': 1.0}])
    live = _engine(master, files, [p1])
    p2 = dict(material_number='900000002', name='Grondstof X', product_type='raw', starting_stock=5.0)
    accepted = validate_added_product(p2, live.data, other_added=[p1], allow_numbers={'900000001'},
                                      master_only_ok=True, overlay_numbers={'900000001'})
    assert accepted['material_number'] == '900000002'
    # Een nummer dat wel in een bestand staat, blijft geweigerd.
    in_files = dict(p2, material_number='M2', name=live.data.materials['M2'].name)
    with pytest.raises(ValueError, match='bestaat al in het bronbestand'):
        validate_added_product(in_files, live.data, other_added=[p1], allow_numbers={'900000001'},
                               master_only_ok=True, overlay_numbers={'900000001'})


def test_on_freshly_read_data_every_bom_row_is_a_file_row(tmp_path):
    """Bij een herberekening is elke stuklijstregel een regel uit de bestanden: een
    toegevoegd product dat in zo'n regel staat, blijft geweigerd, ook als aan de
    andere kant een ander toegevoegd product staat (600003 staat alleen in de
    BOM, onder 600001)."""
    data = _engine(_numeric_master(), _numeric_files(tmp_path)).data
    parent = dict(material_number='600001', name='Parent', product_type='bulk')
    additive = dict(material_number='600003', name='Additief', product_type='raw')
    with pytest.raises(ValueError, match='bestaat al in het bronbestand'):
        validate_added_product(additive, data, other_added=[parent], master_only_ok=True)


@pytest.mark.parametrize('text', ['nan', 'NA', 'N/A', 'NULL', '#N/A'])
def test_a_unit_the_loader_reads_as_none_is_not_copied(tmp_path, text):
    """Een eenheidscel met de tekst 'nan' (of 'NA', 'N/A', ...: pandas leest die
    als lege cel) leest de lader als geen eenheid. Die 'eenheid' overnemen zou de
    nieuwe regel weer omrekenbaar maken: ze komt in TO."""
    files = write_extract_files(tmp_path)
    wb = openpyxl.load_workbook(files['bom'])
    ws = wb['EXP_BOM']
    ws.cell(row=1, column=11, value='Component UoM')
    ws.cell(row=2, column=11, value=text)
    wb.save(files['bom'])
    products = [_product(**{**FULL, 'bom_as_parent': [{'component': 'M2', 'qty_per': 0.25}]})]
    reference, candidate, _new, report, _m, _old = _written(tmp_path, products, files=files)
    assert plan_differences(reference, candidate, products) == []
    assert (report['bom'][0]['unit'], report['bom'][0]['quantity']) == ('TO', 0.25)
