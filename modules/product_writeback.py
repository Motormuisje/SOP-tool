"""
S&OP Planning Engine - Toegevoegde producten naar de bronbestanden schrijven.

Een toegevoegd product leeft als overlay in één instantie: het staat niet in de
maandbestanden en niet in de masterdata. Dit blok maakt er een gewoon product
van. Het schrijft:

- de stuklijstregels in een kopie van het BOM-bestand,
- de routingregels in een kopie van het routingbestand,
- de startvoorraad in een kopie van het stockbestand,
- de volumes als regel in een kopie van het forecastbestand,
- het materiaal met zijn veiligheidsvoorraad, inkoopgegevens, prijs en kost in
  een kandidaat voor de masterdata.

De oorspronkelijke bestanden blijven zoals ze zijn (``modules/extract_writer.py``).

Wat hier geschreven wordt, moet precies hetzelfde plan geven als de overlay gaf.
Dat is de toets van de hele actie: ``plan_differences`` vergelijkt de planning
uit de oude bestanden met de overlay met die uit de nieuwe bestanden zonder
overlay. De regels hieronder volgen daarom ``apply_product_overlay`` op de
voet; waar een bestand iets niet kan dragen, weigert het schrijven met een
melding die zegt wat en waarom.
"""

import copy
import math
import shutil
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from modules import forecast_adjustments
from modules.extract_writer import (
    BOM_SHEET,
    NA_TEXTS,
    ROUTING_SHEET,
    STOCK_SHEET,
    ExtractSheet,
    ExtractWriteError,
    write_forecast_rows,
)
from modules.forecast_engine import ForecastEngine
from modules.forecast_table import ForecastLayoutError, read_forecast_workbook
from modules.models import RawMaterialCost, SafetyStockConfig, SalesPriceItem
from modules.product_overlay import material_of
from modules.uom_guard import MASS_UNIT_FACTORS

FILE_KEYS = ('bom', 'routing', 'stock', 'forecast')
FORECAST_SHEET_KEY = 'forecast_sheet'

_UNIT_COLUMNS = ('component uom', 'component unit', 'component base unit', 'meins')
# De eenheidskolom die een BOM-bestand zonder eenheidskolom erbij krijgt (een
# van de koppen die de lader herkent).
UNIT_COLUMN = 'Component UoM'
# De velden van een materiaal die een toegevoegd product zelf kent. Wat het niet
# kent (productielijn, machinegroepen, vrachtwagen-, FTE- en controlekamervelden,
# SPC-product, cluster), laat het schrijven in de masterdata staan.
_MODELED_MATERIAL = ('material_number', 'name', 'product_type', 'product_family',
                     'product_name', 'default_inventory_value', 'is_active', 'product_type_raw')
_RECIPE_COLUMNS = ('Bill of Material', 'BOM Usage', 'Alternative BOM', 'PV')

# Twee uitkomsten die minder dan dit verschillen, zijn dezelfde: het verschil
# van een deling en een vermenigvuldiging met dezelfde factor.
REL_TOL = 1e-12
ABS_TOL = 1e-9


class WriteBackError(ValueError):
    """De producten zijn niet in de bestanden te schrijven; de melding zegt waarom."""


def _close(a, b, strict: bool = False) -> bool:
    """Gelijk op de afronding van een deling en vermenigvuldiging na. ``strict``
    voor ingelezen gegevens: geen absolute marge, want een stuklijsthoeveelheid
    van 1e-7 per ton is iets anders dan 9e-7."""
    a, b = float(a or 0.0), float(b or 0.0)
    if not (math.isfinite(a) and math.isfinite(b)):
        return a == b
    return math.isclose(a, b, rel_tol=REL_TOL, abs_tol=0.0 if strict else ABS_TOL)


def _excel_text(text: str) -> str:
    """Tekst zonder de stuurtekens die een xlsx-bestand niet kan bevatten. Tab en
    regeleinde kan het wel bevatten; die blijven."""
    return ''.join(ch for ch in str(text) if ch in '\t\n\r' or ord(ch) >= 32)


def _already_there(file_label: str, number: str, rows: List[int]) -> WriteBackError:
    return WriteBackError(
        f'Materiaalnummer {number} staat al in het {file_label} (rij {rows[0]}). Schrijven zou '
        f'die regels dubbel maken; verwijder het product of geef het een ander nummer.')


# ---------------------------------------------------------------------------
# BOM
# ---------------------------------------------------------------------------
def _fresh_bill_numbers(sheet: ExtractSheet) -> Iterator[int]:
    """Stuklijstnummers die het bestand nog niet gebruikt."""
    highest = 89_999_999
    for value in sheet.values('Bill of Material'):
        try:
            highest = max(highest, int(float(str(value).strip())))
        except (TypeError, ValueError):
            continue
    number = highest
    while True:
        number += 1
        yield number


def _new_recipe(sheet: ExtractSheet, bill_number: int) -> Dict[str, object]:
    """Het recept van een ouder die het bestand nog niet kent: productiestuklijst
    (verbruik 1), eerste alternatief, een eigen stuklijstnummer. Elke waarde in
    de vorm die de kolom al heeft, zodat de bestaande regels blijven lezen zoals
    ze lazen."""
    recipe: Dict[str, object] = {
        'Bill of Material': (bill_number if sheet.is_numeric('Bill of Material')
                             else str(bill_number).zfill(8))}
    for column in ('BOM Usage', 'Alternative BOM'):
        if sheet.has(column):
            recipe[column] = 1 if sheet.is_numeric(column) else '1'
    if sheet.has('PV') and sheet.is_complete('PV'):
        # Een lege cel zou van de hele kolom kommagetallen maken: pandas leest
        # ook een kolom met cijferteksten ('0001') als getallen.
        recipe['PV'] = sheet.most_common('PV')
    return recipe


def _write_bom(source, target, data, products: List[dict], site: str,
               uom_factors: Dict[str, float]) -> List[dict]:
    if not any(p['bom_as_parent'] or p['bom_as_child'] for p in products):
        shutil.copy2(str(source), str(target))
        return []
    sheet = ExtractSheet(source, BOM_SHEET)
    try:
        sheet.require(['Material', 'Component', 'Bill of Material', 'BILLOFMATERIALITEMQUANTITY'])
        unit_column = sheet.column_like(_UNIT_COLUMNS)
        added_unit_column = unit_column is None
        if added_unit_column:
            # Elke nieuwe regel krijgt een eenheid. Zonder eenheid zou een
            # omrekenfactor die later voor een component wordt bevestigd (of
            # gewijzigd, of ingetrokken) ook deze regel omrekenen, terwijl ze in
            # ton geschreven is; een regel met een eenheid rekent de lader niet
            # om (uom_guard.apply_uom_overrides). De bestaande regels laten de
            # nieuwe kolom leeg en lezen zoals ze lazen.
            unit_column = sheet.add_column(UNIT_COLUMN)
        names = {p['material_number']: p['name'] for p in products}

        def name_of(number: str) -> str:
            if number in names:
                return names[number]
            material = data.materials.get(number)
            return material.name if material else ''

        for p in products:
            number = p['material_number']
            rows = sheet.rows_with('Material', number) or sheet.rows_with('Component', number)
            if rows:
                raise _already_there('BOM-bestand', number, rows)

        # De regel die de lader voor een bestaande ouder las: daar staat het
        # recept waar een nieuwe component bij hoort.
        kept: Dict[str, int] = {}
        reading = ((getattr(data, 'extract_reading', None) or {}).get('bom') or {}).get('rows', [])
        for entry in reading:
            if entry.get('role') == 'read' and entry.get('parent'):
                kept.setdefault(str(entry['parent']), int(entry['index']) + 2)
        fresh = _fresh_bill_numbers(sheet)
        recipes: Dict[str, Dict[str, object]] = {}

        def recipe_of(parent: str) -> Dict[str, object]:
            if parent not in recipes:
                if parent in kept:
                    recipes[parent] = {column: sheet.cell(kept[parent], column)
                                       for column in _RECIPE_COLUMNS if sheet.has(column)}
                else:
                    recipes[parent] = _new_recipe(sheet, next(fresh))
            return recipes[parent]

        report = []
        for p in products:
            number = p['material_number']
            # Zelfde volgorde als de overlay: eerst de componenten van het
            # product, dan de ouders waar het in gaat.
            edges = ([(number, row['component'], row['qty_per']) for row in p['bom_as_parent']]
                     + [(row['parent'], number, row['qty_per']) for row in p['bom_as_child']])
            for parent, component, qty_per in edges:
                quantity, note = float(qty_per), ''
                # De eenheid waarin het bestand deze component al voert; een
                # component die er nog niet in staat (of een nieuwe kolom), in
                # ton. Een stuk (PC, ST) blijft zo een stuk.
                found = sheet.most_common_where(unit_column, 'Component', component)
                unit = str(found).strip() if found is not None else ''
                if not unit or unit in NA_TEXTS or unit.upper() == 'NAN':
                    # Wat de lader als 'geen eenheid' leest, telt niet als eenheid:
                    # ook 'NA', 'N/A', 'NULL', ... leest pandas als lege cel. Zo'n
                    # regel zou een later bevestigde omrekenfactor toch omrekenen.
                    unit = 'TO'
                factor = MASS_UNIT_FACTORS.get(unit.upper(), 1.0)
                if factor != 1:
                    quantity = float(qty_per) / factor
                    note = f'in {unit}, zoals het bestand {component} al voert'
                elif added_unit_column and not report:
                    note = f'in ton; het bestand krijgt daarvoor een kolom {UNIT_COLUMN}'
                row = {
                    'Plant': site,
                    'Material': sheet.code_cell('Material', parent),
                    'Material Name': _excel_text(name_of(parent)),
                    'Component': sheet.code_cell('Component', component),
                    'Component Description': _excel_text(name_of(component)),
                    'BILLOFMATERIALITEMQUANTITY': quantity,
                    'BOM Header Quantity in Base UoM': 1,
                    **recipe_of(parent),
                    unit_column: unit,
                }
                excel_row = sheet.append({c: v for c, v in row.items() if sheet.has(c)})
                report.append({'row': excel_row, 'parent': parent, 'component': component,
                               'quantity': quantity, 'unit': unit, 'new_recipe': parent not in kept,
                               'note': note})
        sheet.save(target)
        return report
    except ExtractWriteError as exc:
        raise WriteBackError(str(exc)) from exc
    finally:
        sheet.close()


# ---------------------------------------------------------------------------
# Routing en stock
# ---------------------------------------------------------------------------
def _write_routing(source, target, products: List[dict], site: str) -> List[dict]:
    if not any(p['routing'] for p in products):
        shutil.copy2(str(source), str(target))
        return []
    sheet = ExtractSheet(source, ROUTING_SHEET)
    try:
        sheet.require(['Material', 'Work Center', 'Base Quantity', 'Standard Value 01'])
        # Zoals bij de BOM: een lege PV zou elke bestaande anders laten lezen.
        version = (sheet.most_common('PV')
                   if sheet.has('PV') and sheet.is_complete('PV') else None)
        report = []
        for p in products:
            number = p['material_number']
            if not p['routing']:
                continue
            rows = sheet.rows_with('Material', number)
            if rows:
                raise _already_there('routingbestand', number, rows)
            for entry in p['routing']:
                row = {
                    'Plant': site,
                    'Material': sheet.code_cell('Material', number),
                    'Material Description': _excel_text(p['name']),
                    'Work Center': sheet.code_cell('Work Center', entry['work_center']),
                    'Base Quantity': float(entry['base_quantity']),
                    'Standard Value 01': float(entry['standard_time']),
                    'PV': version,
                }
                excel_row = sheet.append({c: v for c, v in row.items() if sheet.has(c)})
                report.append({'row': excel_row, 'material': number,
                               'work_center': entry['work_center'],
                               'base_quantity': float(entry['base_quantity']),
                               'standard_time': float(entry['standard_time'])})
        sheet.save(target)
        return report
    except ExtractWriteError as exc:
        raise WriteBackError(str(exc)) from exc
    finally:
        sheet.close()


def _write_stock(source, target, products: List[dict], site: str) -> List[dict]:
    if not any(p['starting_stock'] for p in products):
        shutil.copy2(str(source), str(target))
        return []
    sheet = ExtractSheet(source, STOCK_SHEET)
    try:
        sheet.require(['Material', 'Unrestricted Stock'])
        report = []
        for p in products:
            number = p['material_number']
            if not p['starting_stock']:
                continue
            rows = sheet.rows_with('Material', number)
            if rows:
                raise _already_there('stockbestand', number, rows)
            # De waarde van de voorraad is hoeveelheid x voorraadwaarde per
            # eenheid: zo waardeert de planning hem zoals met het toegevoegde
            # product (waarde / voorraad = voorraadwaarde per eenheid).
            stock = float(p['starting_stock'])
            value = stock * float(p['default_inventory_value'] or 0.0)
            row = {'Plant': site, 'Material': sheet.code_cell('Material', number),
                   'Unrestricted Stock': stock, 'Total Stock': stock,
                   'Total Value': value, 'Value of Unrestricted Stock': value}
            excel_row = sheet.append({c: v for c, v in row.items() if sheet.has(c)})
            report.append({'row': excel_row, 'material': number, 'stock': stock, 'value': value})
        sheet.save(target)
        return report
    except ExtractWriteError as exc:
        raise WriteBackError(str(exc)) from exc
    finally:
        sheet.close()


# ---------------------------------------------------------------------------
# Forecast
# ---------------------------------------------------------------------------
def rebase_adjustments(adjustments, at: int, count: int):
    """De aanpassingen van de planner nadat er ``count`` rijen zijn ingevoegd
    vanaf Excel-rij ``at``: wat naar een rij op of onder die plaats wees, wijst
    nu ``count`` rijen lager. Het einde van de tabel (``last_row``) schuift mee
    zodra het op of onder de laatste materiaalregel lag. De kopregel en alles
    wat een kolom of een materiaal noemt, blijft staan. Niet gebonden aan een
    bestand: dat doet de aanroeper met de vingerafdruk van het nieuwe bestand.
    """
    items = []
    for item in adjustments.items:
        moved = item
        if item.row is not None:
            if item.kind == 'last_row' and item.row >= at - 1:
                moved = replace(item, row=item.row + count)
            elif item.kind in ('ignore_row', 'read_row', 'cell') and item.row >= at:
                moved = replace(item, row=item.row + count)
        items.append(moved)
    return forecast_adjustments.Adjustments(sheet=adjustments.sheet, file_sha256=None, items=items)


def _file_sha256(path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with open(str(path), 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def _months_between(first: str, second: str) -> int:
    y1, m1 = (int(part) for part in str(first)[:7].split('-'))
    y2, m2 = (int(part) for part in str(second)[:7].split('-'))
    return (y2 - y1) * 12 + (m2 - m1)


def _forecast_volumes(p: dict, periods: List[str], months: List[str],
                      column_of: Dict[str, int]) -> Optional[Tuple[Dict[int, float], List[str]]]:
    """({kolom: volume}, maanden met volume die het bestand niet heeft) voor één
    product, of None als het geen forecast heeft.

    In de planningsmaanden dezelfde waarden als de overlay in de planning zet.
    In de maanden van het bestand ná de horizon dezelfde regel (het vaste
    volume, of 0): daar rekent de overlay mee zodra de horizon ze bereikt. De
    maanden vóór de planning blijven leeg.
    """
    volumes = p.get('volumes') or {}
    flat = p.get('flat_volume')
    if not volumes and flat is None:
        return None
    if not months:
        raise WriteBackError(
            'Het forecastbestand wordt op positie gelezen (forecast op kalendermaand staat '
            'uit) en de eerste maandkolom is niet bekend; de volumes zijn daar niet in te '
            'schrijven.')
    cells: Dict[int, float] = {}
    missing = []
    for period, month in zip(periods, months):
        value = float(volumes.get(period, flat if flat is not None else 0.0) or 0.0)
        column = column_of.get(month)
        if column is None:
            if value:
                missing.append(period)
            continue
        cells[column] = value
    if missing:
        shown = ', '.join(missing[:6]) + (' ...' if len(missing) > 6 else '')
        raise WriteBackError(
            f"{p['material_number']}: het forecastbestand heeft geen kolom voor {shown}, terwijl "
            f"het product daar volume heeft. Zet het volume van die maand(en) op 0, of gebruik "
            f"een forecastbestand waar die maanden in staan.")
    # Maand van het bestand + shift = de planningsmaand die ze voedt (0 op
    # kalendermaand; bij lezen op positie de vaste verschuiving).
    shift = _months_between(months[0], periods[0])
    written = set(periods)
    for month, column in sorted(column_of.items()):
        period = ForecastEngine._offset_period(month, shift)
        if column in cells or period < periods[0]:
            continue
        cells[column] = float(volumes.get(period, flat if flat is not None else 0.0) or 0.0)
        written.add(period)
    dropped = sorted(period for period, value in volumes.items()
                     if float(value or 0.0) and period not in written)
    return cells, dropped


def _write_forecast(source, target, extract_files: dict, data, products: List[dict]
                    ) -> Tuple[List[dict], Optional[dict]]:
    """Schrijf de forecastregels; geeft (verslag, aanpassingen voor het nieuwe
    bestand) terug. De aanpassingen zijn None als de planner er geen had."""
    payload = extract_files.get(forecast_adjustments.ADJUSTMENTS_KEY)
    adjustments = forecast_adjustments.parse(payload)
    chosen = extract_files.get(FORECAST_SHEET_KEY) or None
    periods = list(getattr(data, 'periods', None) or [])
    aligned = bool(getattr(getattr(data, 'config', None), 'forecast_align_to_month', True))
    months = ForecastEngine.source_months(
        periods, aligned, getattr(data, 'forecast_first_period', None),
        int(getattr(data, 'forecast_actuals_months', 0) or 0))
    with_forecast = [p for p in products
                     if (p.get('volumes') or {}) or p.get('flat_volume') is not None]
    if not with_forecast:
        shutil.copy2(str(source), str(target))
        return [], copy.deepcopy(payload) if payload else None
    try:
        table = read_forecast_workbook(source, sheet=chosen, adjustments=adjustments)
        column_of: Dict[str, int] = {}
        for column, month in table.period_columns:
            column_of[month] = column        # bij een dubbele maand telt de laatste kolom
        codes = {row.code: row.excel_row for row in table.rows}
        new_rows = []
        notes: Dict[str, List[str]] = {}
        for p in with_forecast:
            number = p['material_number']
            if number in codes:
                raise _already_there('forecastbestand', number, [codes[number]])
            cells, dropped = _forecast_volumes(p, periods, months, column_of)
            if cells:      # geen enkele maand heeft een kolom: er valt niets te schrijven
                new_rows.append((number, f"{number} - {_excel_text(p['name'])}", cells))
                notes[number] = dropped
        if not new_rows:
            shutil.copy2(str(source), str(target))
            return [], copy.deepcopy(payload) if payload else None
        material_rows = sorted(row for row, role in table.row_roles.items()
                               if role in ('material', 'combined'))
        total_rows = sorted(row for row, role in table.row_roles.items() if role == 'total')
        after_row = material_rows[-1]
        written, corrected = write_forecast_rows(
            source, target, table.sheet, after_row,
            [(label, cells) for _number, label, cells in new_rows],
            table.material_column, sorted({column for column, _month in table.period_columns}),
            material_rows, total_rows, adjusted_cells=adjustments.cells)
        if corrected:
            # Een totaal dat de planner in de controle corrigeerde en dat klopte,
            # krijgt de nieuwe volumes erbij in zijn correctie.
            items = [replace(item, value=corrected[(item.row, item.col)],
                             reason=(item.reason + ' (bijgewerkt met de toegevoegde producten)')[:500])
                     if item.kind == 'cell' and (item.row, item.col) in corrected else item
                     for item in adjustments.items]
            adjustments = forecast_adjustments.Adjustments(
                sheet=adjustments.sheet, file_sha256=adjustments.file_sha256, items=items)
        rebased = rebase_adjustments(adjustments, after_row + 1, len(new_rows)) \
            .bound_to(table.sheet, _file_sha256(target))
        month_of = {column: month for month, column in column_of.items()}
        _check_forecast_reading(table, target, chosen, rebased, new_rows, month_of)
    except (ExtractWriteError, ForecastLayoutError, forecast_adjustments.AdjustmentError) as exc:
        raise WriteBackError(str(exc)) from exc
    horizon = {month for month in months}
    report = []
    for excel_row, (number, _label, cells) in zip(written, new_rows):
        shown = {month_of[column]: value for column, value in sorted(cells.items())
                 if month_of[column] in horizon}
        later = sorted((month_of[column], value) for column, value in cells.items()
                       if month_of[column] not in horizon)
        report.append({
            'row': excel_row, 'material': number, 'volumes': shown,
            'later_months': len(later),
            'later_values': sorted({value for _month, value in later}),
            'dropped': notes.get(number) or [],
        })
    return report, rebased.to_payload()


def _check_forecast_reading(before, target, chosen: Optional[str], adjustments,
                            new_rows: List[tuple], month_of: Dict[int, str]) -> None:
    """Lees het nieuwe bestand met de echte lezer: elke regel die er stond leest
    zoals ze las, en elke nieuwe regel leest als het product met zijn volumes."""
    after = read_forecast_workbook(target, sheet=chosen, adjustments=adjustments)
    if after.blocking and len(after.blocking) > len(before.blocking):
        raise WriteBackError('Het forecastbestand zou na het schrijven niet meer aanvaard worden: '
                             + after.blocking[-1].as_refusal())
    new_codes = {number for number, _label, _cells in new_rows}
    old = [(row.code, row.values) for row in before.rows]
    kept = [(row.code, row.values) for row in after.rows if row.code not in new_codes]
    if old != kept:
        raise WriteBackError('De bestaande regels van het forecastbestand zouden na het schrijven '
                             'anders lezen; er is niets geschreven.')
    read = {row.code: row.values for row in after.rows if row.code in new_codes}
    for number, _label, cells in new_rows:
        wanted = {month_of[column]: value for column, value in cells.items()}
        got = read.get(number)
        if got is None or any(not _close(got.get(month, 0.0), value, strict=True)
                              for month, value in wanted.items()):
            raise WriteBackError(f'De nieuwe forecastregel van {number} leest niet terug zoals ze '
                                 f'geschreven is; er is niets geschreven.')


# ---------------------------------------------------------------------------
# De vier bestanden samen
# ---------------------------------------------------------------------------
def write_files(extract_files: dict, folder, data, products: List[dict],
                uom_factors: Optional[Dict[str, float]] = None) -> Tuple[dict, dict]:
    """Schrijf een nieuwe set van de vier bestanden in ``folder``.

    ``data`` is de geladen stand van de OUDE bestanden (de lader legt daarin
    vast welke rij hij waarvoor nam). Geeft (extract_files voor de nieuwe set,
    verslag per bestand) terug. Een bestand waar niets bij komt, wordt
    onveranderd gekopieerd.
    """
    folder = Path(str(folder))
    folder.mkdir(parents=True, exist_ok=True)
    site = str(getattr(getattr(data, 'config', None), 'site', '') or '')
    for key in FILE_KEYS:
        if not extract_files.get(key) or not Path(str(extract_files[key])).is_file():
            raise WriteBackError(f'Het {key}-bestand van deze instantie is niet gevonden.')
    targets = {key: str(folder / Path(str(extract_files[key])).name) for key in FILE_KEYS}
    if len(set(targets.values())) != len(FILE_KEYS):
        raise WriteBackError('Twee bestanden van deze instantie hebben dezelfde naam.')
    report = {
        'bom': _write_bom(extract_files['bom'], targets['bom'], data, products, site,
                          uom_factors or {}),
        'routing': _write_routing(extract_files['routing'], targets['routing'], products, site),
        'stock': _write_stock(extract_files['stock'], targets['stock'], products, site),
    }
    report['forecast'], adjustments = _write_forecast(
        extract_files['forecast'], targets['forecast'], extract_files, data, products)
    new_files = dict(targets)
    if extract_files.get(FORECAST_SHEET_KEY):
        new_files[FORECAST_SHEET_KEY] = extract_files[FORECAST_SHEET_KEY]
    if adjustments:
        new_files[forecast_adjustments.ADJUSTMENTS_KEY] = adjustments
    return new_files, report


# ---------------------------------------------------------------------------
# Masterdata
# ---------------------------------------------------------------------------
def master_with_products(master: dict, products: List[dict]) -> dict:
    """De masterdata met de producten erin, zoals de overlay ze in de planning
    zette. Een product dat er al stond (eerder opgenomen), krijgt de gegevens
    van het toegevoegde product: daar rekende de instantie mee."""
    candidate = copy.deepcopy(master)
    config = candidate.setdefault('config', {})
    site = str(config.get('site') or '')
    materials = list(candidate.get('materials') or [])
    position = {str(item.get('material_number')): index for index, item in enumerate(materials)}
    safety = dict(candidate.get('safety_stock') or {})
    purchase = dict(candidate.get('purchase') or {})
    lead_times = dict(purchase.get('lead_times') or {})
    moq = dict(purchase.get('moq') or {})
    sheet_materials = set(purchase.get('sheet_materials') or [])
    fractions = dict(config.get('purchased_and_produced') or {})
    prices = dict(candidate.get('sales_prices') or {})
    costs = dict(candidate.get('material_costs') or {})
    for p in products:
        number = p['material_number']
        material = material_of(p)
        record = asdict(material)
        record['product_type'] = material.product_type.value
        if number in position:
            # Stond er al: alleen wat het toegevoegde product zelf kent,
            # overschrijft. De rest (productielijn, machinegroepen, ...) blijft;
            # raakt dat de planning van deze instantie, dan ziet de toets het.
            merged = dict(materials[position[number]])
            merged.update({key: record[key] for key in _MODELED_MATERIAL})
            materials[position[number]] = merged
        else:
            position[number] = len(materials)
            materials.append(record)
        if safety.get(number):
            # Idem: strategische voorraad, lotgrootte, ... blijven staan.
            safety[number] = {**safety[number], 'material_number': number,
                              'safety_stock': p['safety_stock']}
        else:
            safety[number] = asdict(SafetyStockConfig(
                material_number=number, safety_stock=p['safety_stock'], lot_size=0.0))
        # Wat het product leeg laat, staat daarna ook niet in de masterdata: een
        # waarde die er van eerder stond, zou anders meetellen (zie
        # apply_product_overlay, een product dat ook in de masterdata staat).
        if p['lead_time']:
            lead_times[number] = int(p['lead_time'])
        else:
            lead_times.pop(number, None)
        if p['moq'] > 0:
            moq[number] = float(p['moq'])
            sheet_materials.add(number)
        else:
            moq.pop(number, None)
            sheet_materials.discard(number)
        if p['pap_fraction'] is not None:
            fractions[number] = float(p['pap_fraction'])
        else:
            fractions.pop(number, None)
        if p['sales_price'] > 0:
            prices[number] = asdict(SalesPriceItem(
                plant_code=site, product_id=number, volume_2025=1.0,
                ex_works_revenue=p['sales_price']))
        else:
            prices.pop(number, None)
        if p['raw_material_cost'] > 0:
            costs[number] = asdict(RawMaterialCost(
                plant_code=site, product_code=number, product_name=p['name'],
                cost_per_unit=p['raw_material_cost']))
        else:
            costs.pop(number, None)
    candidate['materials'] = materials
    candidate['safety_stock'] = safety
    purchase.update({'lead_times': lead_times, 'moq': moq,
                     'sheet_materials': sorted(sheet_materials)})
    candidate['purchase'] = purchase
    config['purchased_and_produced'] = fractions
    candidate['sales_prices'] = prices
    candidate['material_costs'] = costs
    return candidate


_SHOWN_MATERIAL = frozenset({'material_number', 'name', 'product_name', 'product_type',
                             'product_type_raw', 'product_family', 'default_inventory_value',
                             'is_active'})
_PRICE_LABELS = {'ex_works_revenue': 'omzet', 'volume_2025': 'volume', 'plant_code': 'site',
                 'product_id': 'product'}
_COST_LABELS = {'plant_code': 'site', 'product_code': 'product', 'product_name': 'naam'}


def _master_view(master: dict, number: str) -> Dict[Tuple[str, str], object]:
    """De velden van een product in de masterdata die het schrijven kan raken,
    per pad (groep, veld) met hun bewaarde waarde: eerst zoals de planner ze
    kent (groep ''), daarna elk bewaard veld van de records die het schrijven
    vervangt (verkoopprijs, grondstofkost) of aanvult (veiligheidsvoorraad,
    materiaal). Het label komt pas bij het tonen; zo verbergt een gelijke naam
    op het scherm geen verschil."""
    material = next((m for m in master.get('materials') or []
                     if str(m.get('material_number')) == number), None) or {}
    purchase = master.get('purchase') or {}
    price = (master.get('sales_prices') or {}).get(number) or {}
    cost = (master.get('material_costs') or {}).get(number) or {}
    safety = (master.get('safety_stock') or {}).get(number) or {}
    revenue, volume = price.get('ex_works_revenue'), price.get('volume_2025')
    shown = {
        'naam': material.get('name'),
        'productnaam': material.get('product_name'),
        'soort': material.get('product_type'),
        'soort (tekst)': material.get('product_type_raw'),
        'familie': material.get('product_family'),
        'voorraadwaarde': material.get('default_inventory_value'),
        'actief': material.get('is_active') if material else None,
        'veiligheidsvoorraad': safety.get('safety_stock'),
        'levertijd': (purchase.get('lead_times') or {}).get(number),
        'bestelhoeveelheid': (purchase.get('moq') or {}).get(number),
        'op de inkooplijst': (number in set(purchase.get('sheet_materials') or [])) if material else None,
        'verdeling inkoop/productie':
            ((master.get('config') or {}).get('purchased_and_produced') or {}).get(number),
        # Zoals de planning de prijs leest: omzet gedeeld door volume.
        'verkoopprijs per eenheid': (revenue / volume if revenue is not None and volume
                                     else revenue),
        'grondstofkost': cost.get('cost_per_unit'),
    }
    view: Dict[Tuple[str, str], object] = {('', label): value for label, value in shown.items()}
    for key, value in material.items():
        if key not in _SHOWN_MATERIAL:
            view[('materiaal', key)] = value
    for key, value in safety.items():
        if key not in ('material_number', 'safety_stock'):
            view[('veiligheidsvoorraad', key)] = value
    for key, value in price.items():
        view[('verkoopprijs', key)] = value
    for key, value in cost.items():
        if key != 'cost_per_unit':
            view[('grondstofkost', key)] = value
    return view


def _label(path: Tuple[str, str]) -> str:
    group, key = path
    if not group:
        return key
    names = {'verkoopprijs': _PRICE_LABELS, 'grondstofkost': _COST_LABELS}.get(group, {})
    return f'{group}: {names.get(key, key)}'


def master_changes(master: dict, candidate: dict, numbers: Iterable[str]) -> List[str]:
    """Wat er in de masterdata verandert voor producten die er al stonden: het
    toegevoegde product overschrijft wat het zelf kent, ook een leeg veld. Wat
    het niet kent (machinegroepen, strategische voorraad, ...), blijft staan en
    staat hier dus niet bij. Elk bewaard veld dat verandert, staat erbij, ook
    als de planning hetzelfde leest (een prijs als 1000 voor 10 eenheden die 100
    voor 1 wordt) en ook van leeg naar 0. Alleen lege tekst tegen geen waarde
    (allebei 'leeg') staat er niet bij. Zien twee verschillende waarden er kort
    hetzelfde uit (123,4567 en 123,4568; '100' als tekst en 100), dan staan ze er
    exact."""
    def shown(value) -> str:
        if value is None or value == '':
            return 'leeg'
        if isinstance(value, bool):
            return 'ja' if value else 'nee'
        if isinstance(value, float):
            return f'{value:g}'
        return str(value)

    lines = []
    for number in numbers:
        before, after = _master_view(master, number), _master_view(candidate, number)
        paths = list(before) + [path for path in after if path not in before]
        changed = []
        for path in paths:
            old, new = before.get(path), after.get(path)
            if old == new or (old in (None, '') and new in (None, '')):
                continue
            shown_old, shown_new = shown(old), shown(new)
            if shown_old == shown_new:
                shown_old, shown_new = repr(old), repr(new)
            changed.append(f'{_label(path)} {shown_old} → {shown_new}')
        if changed:
            lines.append(f"{number}: {'; '.join(changed)}")
    return lines


# ---------------------------------------------------------------------------
# De toets: hetzelfde plan
# ---------------------------------------------------------------------------
def _by_material(rows) -> Dict[str, list]:
    grouped: Dict[str, list] = {}
    for row in rows or []:
        grouped.setdefault(str(row.material_number), []).append(row)
    for group in grouped.values():
        group.sort(key=lambda row: str(getattr(row, 'aux_column', '')))
    return grouped


def _row_difference(before, after) -> Optional[str]:
    values_a, values_b = before.values or {}, after.values or {}
    for period in sorted(set(values_a) | set(values_b)):
        if not _close(values_a.get(period), values_b.get(period)):
            return (f'{period}: {float(values_a.get(period) or 0.0):g} met de overlay, '
                    f'{float(values_b.get(period) or 0.0):g} uit de bestanden')
    stock_a, stock_b = getattr(before, 'starting_stock', None), getattr(after, 'starting_stock', None)
    if (stock_a is not None or stock_b is not None) and not _close(stock_a, stock_b):
        return f'startvoorraad: {float(stock_a or 0.0):g} tegen {float(stock_b or 0.0):g}'
    aux_a, aux_b = getattr(before, 'aux_column', None), getattr(after, 'aux_column', None)
    try:
        same = _close(aux_a, aux_b)
    except (TypeError, ValueError):
        same = str(aux_a) == str(aux_b)
    if not same:
        return f'hulpkolom: {aux_a} tegen {aux_b}'
    # De tweede hulpkolom staat ook in het plan (Line 01: de gemiddelde forecast).
    aux2_a, aux2_b = getattr(before, 'aux_2_column', None), getattr(after, 'aux_2_column', None)
    try:
        same = _close(aux2_a, aux2_b)
    except (TypeError, ValueError):
        same = str(aux2_a) == str(aux2_b)
    if not same:
        return f'tweede hulpkolom: {aux2_a} tegen {aux2_b}'
    return None


def _unit_cost(data, number: str) -> float:
    """De voorraadwaarde per eenheid zoals de waardeplanning haar bepaalt."""
    stock = (getattr(data, 'stock', None) or {}).get(number)
    if stock and (stock.get('Total Stock') or 0) > 0:
        return float(stock.get('Total Value') or 0.0) / float(stock['Total Stock'])
    material = data.materials.get(number)
    return float(material.default_inventory_value or 0.0) if material else 0.0


def _same_numbers(first: List[tuple], second: List[tuple]) -> bool:
    """Twee gesorteerde lijsten van (sleutel..., getal): zelfde sleutels, getallen gelijk."""
    if len(first) != len(second):
        return False
    return all(a[:-1] == b[:-1] and _close(a[-1], b[-1], strict=True) for a, b in zip(first, second))


def input_differences(reference, candidate, products: Iterable[dict]) -> List[str]:
    """Waar de ingelezen gegevens van de nieuwe bestanden afwijken van wat de
    overlay in de planning zette. Een verschil hier zou het plan pas later
    raken (een stuklijstregel zonder vraag, een levertijd), dus de planning
    alleen vergelijken is niet genoeg."""
    a, b = reference.data, candidate.data
    products = list(products)
    numbers = {p['material_number'] for p in products}
    found: List[str] = []

    def edges(data) -> List[tuple]:
        return sorted((item.parent_material, item.component_material, bool(item.is_coproduct),
                       float(item.quantity_per))
                      for item in data.bom
                      if item.parent_material in numbers or item.component_material in numbers)

    if not _same_numbers(edges(a), edges(b)):
        found.append('de stuklijstregels van de producten lezen anders dan ze zijn ingevoerd')
    if dict(getattr(a, 'bom_levels', None) or {}) != dict(getattr(b, 'bom_levels', None) or {}):
        found.append('de BOM-niveaus wijken af')
    for number in sorted(numbers):
        routes_a = sorted((r.work_center, float(r.base_quantity), float(r.standard_time))
                          for r in (a.routing or {}).get(number, []))
        routes_b = sorted((r.work_center, float(r.base_quantity), float(r.standard_time))
                          for r in (b.routing or {}).get(number, []))
        if len(routes_a) != len(routes_b) or any(
                x[0] != y[0] or not _close(x[1], y[1], strict=True)
                or not _close(x[2], y[2], strict=True)
                for x, y in zip(routes_a, routes_b)):
            found.append(f'{number}: de routing leest anders dan ze is ingevoerd')
        if not _close((a.stock_levels or {}).get(number), (b.stock_levels or {}).get(number),
                      strict=True):
            found.append(f'{number}: de startvoorraad leest anders dan ze is ingevoerd')
        if not _close(_unit_cost(a, number), _unit_cost(b, number), strict=True):
            found.append(f'{number}: de voorraadwaarde per eenheid wijkt af')
        forecast_a = (a.forecasts or {}).get(number) or {}
        forecast_b = (b.forecasts or {}).get(number) or {}
        if any(not _close(value, forecast_b.get(month), strict=True)
               for month, value in forecast_a.items()):
            found.append(f'{number}: de forecast leest anders dan ze is ingevoerd')
    others = [name for name in ('materials',) if
              {k: v for k, v in getattr(a, name).items() if k not in numbers}
              != {k: v for k, v in getattr(b, name).items() if k not in numbers}]
    if others:
        found.append('de andere materialen lezen anders dan voorheen')
    for name, label in (('safety_stock', 'veiligheidsvoorraden'),
                        ('purchase_lead_times', 'levertijden'), ('purchase_moq', 'bestelhoeveelheden'),
                        ('purchase_sheet_materials', 'inkoopmaterialen'),
                        ('purchase_actuals', 'inkoopontvangsten'),
                        ('purchased_and_produced', 'verdeling inkoop en productie'),
                        ('sales_prices', 'verkoopprijzen'), ('material_costs', 'grondstofkosten')):
        if getattr(a, name, None) != getattr(b, name, None):
            found.append(f'de {label} wijken af')
    for name, label in (('bom', 'BOM-bestand'), ('routing', 'routingbestand'),
                        ('stock', 'stockbestand')):
        rows_a = ((getattr(a, 'extract_reading', None) or {}).get(name) or {}).get('rows', [])
        rows_b = ((getattr(b, 'extract_reading', None) or {}).get(name) or {}).get('rows', [])
        # Welke kolom de eenheid heeft, is geen lezing van een regel: een
        # bestand dat een eenheidskolom kreeg, laat haar bij de bestaande regels
        # leeg (eenheid en factor worden wel vergeleken).
        rows_a = [{k: v for k, v in row.items() if k != 'unit_column'} for row in rows_a]
        rows_b = [{k: v for k, v in row.items() if k != 'unit_column'} for row in rows_b]
        if rows_b[:len(rows_a)] != rows_a:
            found.append(f'de bestaande regels van het {label} worden anders gelezen')
    return found


def plan_differences(reference, candidate, products: Iterable[dict] = (),
                     limit: int = 12) -> List[str]:
    """Waar het plan uit de nieuwe bestanden afwijkt van het plan met de overlay.

    ``reference`` is de planning uit de oude bestanden met de overlay,
    ``candidate`` die uit de nieuwe bestanden en de kandidaat-masterdata zonder
    overlay. Leeg betekent: elke lijn, elk materiaal en elke maand is gelijk,
    de waardeplanning ook, het materiaal van elk product is hetzelfde en de
    regels die al in het BOM-bestand stonden lezen zoals ze lazen.
    """
    found: List[str] = []
    for label, before, after in (
            ('', reference.results or {}, candidate.results or {}),
            ('waarde ', getattr(reference, 'value_results', None) or {},
             getattr(candidate, 'value_results', None) or {})):
        for line in sorted(set(before) | set(after)):
            rows_a, rows_b = _by_material(before.get(line)), _by_material(after.get(line))
            for material in sorted(set(rows_a) | set(rows_b)):
                group_a, group_b = rows_a.get(material, []), rows_b.get(material, [])
                if len(group_a) != len(group_b):
                    found.append(f'{label}{line}, {material}: {len(group_a)} regel(s) met de '
                                 f'overlay, {len(group_b)} uit de bestanden')
                    continue
                for row_a, row_b in zip(group_a, group_b):
                    difference = _row_difference(row_a, row_b)
                    if difference:
                        found.append(f'{label}{line}, {material}, {difference}')
                        break
    for p in products:
        number = p['material_number']
        # De velden die het product zelf kent. Wat de masterdata er al bij had
        # (een product dat er al stond), blijft daar; raakt het de planning, dan
        # zien de lijnen hierboven het.
        material_a = reference.data.materials.get(number)
        material_b = candidate.data.materials.get(number)
        if (material_a is None or material_b is None
                or any(getattr(material_a, key) != getattr(material_b, key)
                       for key in _MODELED_MATERIAL)):
            found.append(f'{number}: het materiaal zelf wijkt af van het toegevoegde product')
    edges = sum(len(p['bom_as_parent']) + len(p['bom_as_child']) for p in products)
    from_files = len(reference.data.bom) - edges
    if (len(candidate.data.bom) != len(reference.data.bom)
            or candidate.data.bom[:from_files] != reference.data.bom[:from_files]):
        found.append('de regels die al in het BOM-bestand stonden, lezen anders dan voorheen')
    numbers = {p['material_number'] for p in products}
    found.extend(input_differences(reference, candidate, products))
    for name in ('routing', 'stock_levels', 'stock', 'forecasts'):
        before = {k: v for k, v in (getattr(reference.data, name, None) or {}).items()
                  if str(k) not in numbers}
        after = {k: v for k, v in (getattr(candidate.data, name, None) or {}).items()
                 if str(k) not in numbers}
        if before != after:
            found.append(f'de bestaande gegevens ({name}) lezen anders dan voorheen')
    if len(found) > limit:
        found = found[:limit] + [f'... en nog {len(found) - limit} verschil(len)']
    return found
