"""What the planner is shown before an upload becomes a session.

The four extracts are read from a staging folder exactly as an upload reads
them. A *check* is what that reading amounts to: which files, what the
forecast reader took in, in which month the plan starts and which month of the
file every planning month reads, what will not be planned, every load warning
and every reason to refuse the set.

The planner approves a check by its `digest`. A commit builds the check again
from the files it receives and goes ahead only when the digest is the same:
what was approved is what is stored. The digest is a consistency check and not
an authorisation; an upload sent without it is accepted the way it always was.

Nothing here touches Flask or the session store, and nothing here calculates:
the month mapping comes from the forecast engine, the periods from the
planning configuration and the volumes from what the loader read.
"""

import copy
import dataclasses
import hashlib
import json
import math
import os
from datetime import date, datetime, time
from typing import Dict, List, Optional, Sequence, Tuple

from modules.data_loader import FORECAST_SHEET_KEY
from modules.forecast_adjustments import ADJUSTMENTS_KEY
from modules.forecast_engine import ForecastEngine, uncovered_warning
from modules.forecast_table import READER_VERSION, CellError, label_name

# Materials that are not planned are listed up to this many; the rest is
# reported as a count and a volume, never dropped without a word.
MAX_LISTED = 50

_MISSING_LABELS = {
    'materials': 'materialen (masterdata)',
    'bom': 'BOM',
    'routing': 'routing',
    'machines': 'machines (masterdata)',
    'forecasts': 'forecast',
    'periods': 'planningsperioden',
    'config': 'Config',
}


def file_sha256(path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def describe_files(fields: Sequence[Tuple[str, str, str]]) -> List[dict]:
    """One entry per uploaded file. `fields` holds (role, name as sent, staged path)."""
    return [{'role': role, 'filename': filename, 'size': os.path.getsize(path),
             'sha256': file_sha256(path)}
            for role, filename, path in fields]


def parse_planning_month(text) -> Optional[datetime]:
    """The first day of a planning month given as YYYY-MM or YYYY/MM, else None.

    The same two notations the planning engine accepts; anything else makes
    the engine fall back on the master data, which a check refuses instead.
    """
    for pattern in ('%Y/%m', '%Y-%m'):
        try:
            return datetime.strptime(str(text or '').strip(), pattern)
        except ValueError:
            continue
    return None


def planning_check(loader, requested_month: str, planning_month: str, months_actuals,
                   months_forecast) -> Tuple[dict, List[str]]:
    """Where the plan starts and what every planning month reads: (block, refusals).

    `requested_month` is what the request named ('' when it named none, and
    the master data's initial date was taken); `planning_month` is the value
    the session will be created with.
    """
    refusals = []
    master_start = loader.config.initial_date
    start = parse_planning_month(planning_month)
    if start is None:
        refusals.append(
            f"De planningsmaand '{planning_month}' is geen geldige maand (verwacht JJJJ-MM).")
        start = master_start
    # A horizon of zero or less leaves the Config value in place, as in the engine.
    horizon = months_forecast if (months_forecast or 0) > 0 else loader.config.forecast_months
    periods = dataclasses.replace(loader.config, initial_date=start,
                                  forecast_months=horizon).get_periods()
    aligned = bool(getattr(loader.config, 'forecast_align_to_month', True))
    sources = ForecastEngine.source_months(
        periods, aligned, getattr(loader, 'forecast_first_period', None),
        getattr(loader, 'forecast_actuals_months', 0))
    columns = set(getattr(loader, 'forecast_periods', None) or [])
    # Same rule as ForecastEngine.uncovered_periods: nothing to say when the
    # loader recorded no month columns.
    uncovered = ([period for period, source in zip(periods, sources) if source not in columns]
                 if columns else [])
    return {
        'planning_month': start.strftime('%Y-%m'),
        'requested': bool(requested_month),
        'master_planning_month': master_start.strftime('%Y-%m'),
        'months_actuals': months_actuals,
        'months_forecast': horizon,
        'periods': periods,
        'sources': sources,
        'aligned': aligned,
        'uncovered': uncovered,
    }, refusals


def _is_planned(loader, code: str) -> bool:
    material = loader.materials.get(code)
    return material is not None and material.is_active


def forecast_check(loader, periods: Sequence[str], sources: Sequence[str]) -> dict:
    """What the forecast file holds for the planning months, and what is left out.

    Volumes are the values the loader read, per material its last row. A
    planned material is one the master knows and has active; the rest is
    listed with the reason and its volume in the planning months.
    """
    rows: Dict[str, dict] = getattr(loader, 'forecast_file_rows', None) or {}
    columns = set(getattr(loader, 'forecast_periods', None) or [])
    planned = [code for code in rows if _is_planned(loader, code)]
    months = [{
        'period': period,
        'source': source,
        'in_file': source in columns,
        'total_file': round(sum(row['values'].get(source, 0.0) for row in rows.values()), 6),
        'total_planned': round(sum(rows[code]['values'].get(source, 0.0) for code in planned), 6),
    } for period, source in zip(periods, sources)]

    left_out = []
    for code, row in rows.items():
        if _is_planned(loader, code):
            continue
        material = loader.materials.get(code)
        left_out.append({
            'code': code,
            'name': row.get('name') or getattr(material, 'name', '') or '',
            'reason': 'unknown' if material is None else 'inactive',
            'volume_plan': round(sum(row['values'].get(source, 0.0) for source in sources), 6),
            'volume_file': round(sum(row['values'].values()), 6),
        })
    # Largest first by size, so a big negative correction is not at the bottom.
    left_out.sort(key=lambda item: (-abs(item['volume_plan']), -abs(item['volume_file']),
                                    item['code']))
    omitted = left_out[MAX_LISTED:]
    return {
        'summary': dict(getattr(loader, 'forecast_summary', None) or {}),
        'months': months,
        'not_planned': left_out[:MAX_LISTED],
        'not_planned_omitted': {
            'count': len(omitted),
            'volume_plan': round(sum(item['volume_plan'] for item in omitted), 6),
        },
    }


# The window of a sheet that the check shows. Far more than a forecast file
# holds; a sheet that is larger is shown up to here and says so.
VIEW_MAX_ROWS = 5000
VIEW_MAX_COLS = 80
VIEW_MAX_TEXT = 120
# And at most this many cells in all: the forecast sheet comes with every
# check and must not hold it up.
VIEW_MAX_CELLS = 60000
# A workbook asked for on its own (a tab of BOM, routing or stock, opened by
# the planner): a stock dump of a few thousand rows of thirty columns fits.
VIEW_MAX_CELLS_ALONE = 250000


def _view_cell(value) -> list:
    """A cell as [value, kind]: n number, s text, d date, e Excel error, b yes/no."""
    if isinstance(value, CellError):
        return [str(value), 'e']
    if isinstance(value, bool):
        return [value, 'b']
    if isinstance(value, (int, float)):
        # JSON has no NaN or infinity, and the page could not read the check.
        return [value, 'n'] if math.isfinite(value) else [str(value), 's']
    if isinstance(value, datetime):
        shown = '%Y-%m-%d %H:%M' if (value.hour, value.minute) != (0, 0) else '%Y-%m-%d'
        return [value.strftime(shown), 'd']
    if isinstance(value, (date, time)):
        return [value.isoformat(), 'd']
    shown = str(value)
    if len(shown) > VIEW_MAX_TEXT:
        shown = shown[:VIEW_MAX_TEXT] + '\u2026'
    return [shown, 's']


def sheet_grid(sheet, max_cells: Optional[int] = None) -> dict:
    """The cells of a sheet as the planner sees them in Excel, up to the window.

    Rows are [Excel row, [[0-based column, value, kind], ...]] and hold only
    the cells that show something. `max_cells`: the budget, VIEW_MAX_CELLS
    when not given.
    """
    budget = VIEW_MAX_CELLS if max_cells is None else max_cells
    rows, width, sent = [], 0, 0
    cut_cols = cut_rows = False
    for r, line in enumerate(sheet.rows[:VIEW_MAX_ROWS]):
        cells = []
        for c, value in enumerate(line):
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if c >= VIEW_MAX_COLS:
                cut_cols = True
                break
            cells.append([c, *_view_cell(value)])
        if cells:
            if sent + len(cells) > budget:
                cut_rows = True
                break
            sent += len(cells)
            rows.append([r + 1, cells])
            width = max(width, cells[-1][0] + 1)
    cut_rows = cut_rows or any(any(v is not None for v in line) for line in sheet.rows[VIEW_MAX_ROWS:])
    return {
        'name': sheet.name,
        'hidden': bool(sheet.hidden),
        'rows': rows,
        'last_row': rows[-1][0] if rows else 0,
        'last_col': width,
        'cut_rows': cut_rows,
        'cut_cols': cut_cols,
        'hidden_rows': sorted(r + 1 for r in sheet.hidden_rows if r < VIEW_MAX_ROWS),
        'hidden_cols': sorted(c for c in sheet.hidden_cols if c < VIEW_MAX_COLS),
    }


def reading_view(table, loader, planning: Optional[dict]) -> dict:
    """How the reader took the sheet it read, for showing over the sheet itself.

    Per month column: the month it holds and the planning months that read it;
    `repeated` when a later column holds the same month (per row the later
    column with a number counts). Per row what the reader took it for; a
    material row is 'planned', 'unknown' (not in the master data), 'inactive',
    or 'overridden' (the same material further down counts). Per cell what is
    wrong with it. Nothing here is decided anew: the roles are the reader's,
    the status the same test as forecast_check.
    """
    periods = (planning or {}).get('periods') or []
    sources = (planning or {}).get('sources') or []
    read_by: Dict[str, List[str]] = {}
    for period, source in zip(periods, sources):
        read_by.setdefault(source, []).append(period)
    last_col = {key: col for col, key in table.period_columns}
    columns = [{'col': col, 'period': key, 'plan': read_by.get(key, []),
                'repeated': last_col[key] != col} for col, key in table.period_columns]

    by_row = {row.excel_row: row for row in table.rows}
    last_row = {row.code: row.excel_row for row in table.rows}
    rows = []
    combined_into = getattr(table, 'combined_rows', None) or {}
    for excel_row, role in sorted(table.row_roles.items()):
        entry = {'row': excel_row, 'role': role}
        if role == 'combined' and combined_into.get(excel_row) in by_row:
            # Added to the first row of its material: that row names it.
            into = by_row[combined_into[excel_row]]
            entry.update(code=into.code, name=label_name(into.label), by=into.excel_row)
        material = by_row.get(excel_row) if role == 'material' else None
        if material is not None:
            entry.update(code=material.code, name=label_name(material.label))
            if last_row[material.code] != excel_row:
                entry.update(role='overridden', by=last_row[material.code])
            elif material.code not in loader.materials:
                entry['role'] = 'unknown'
            elif not _is_planned(loader, material.code):
                entry['role'] = 'inactive'
            else:
                entry['role'] = 'planned'
        rows.append(entry)
    return {
        'sheet': table.sheet,
        'header_row': table.header_row,
        'material_column': table.material_column,
        'material_header': table.material_header,
        'columns': columns,
        'rows': rows,
        'marks': [[r, c, mark] for (r, c), mark in sorted(table.cell_marks.items())],
    }


def forecast_view(sheets, table=None, loader=None, planning: Optional[dict] = None) -> dict:
    """The forecast workbook as the planner sees it in Excel, and how it was read.

    `grids` holds every sheet; `reading` the reading of the sheet the forecast
    came from, None when the reader refused the workbook. Shown only: it is
    not part of the digest, which binds the file content, the master data and
    the planning months this view follows from.
    """
    reading = None
    if table is not None and loader is not None:
        reading = reading_view(table, loader, planning)
    return {'grids': [sheet_grid(sheet) for sheet in sheets], 'reading': reading}


# The columns each extract loader reads (modules/data_loader.py). The unit
# column of the BOM is found by the loader itself and comes with its rows.
EXTRACT_COLUMNS = {
    'bom': ('Material', 'Component', 'Bill of Material', 'Plant', 'BILLOFMATERIALITEMQUANTITY',
            'BOM Header Quantity in Base UoM', 'Material Name', 'Component Description',
            'Co-product', 'PV', 'Alternative BOM'),
    'routing': ('Material', 'Work Center', 'Plant', 'Base Quantity', 'Standard Value 01',
                'Material Description', 'PV'),
    'stock': ('Material', 'Plant', 'Unrestricted Stock', 'Total Value', 'Total Stock',
              'Value of Unrestricted Stock'),
}
# The column that names the row's material: used to check that a row of the
# loader is the row of the sheet it is drawn on.
_KEY_COLUMN = {'bom': 'Material', 'routing': 'Material', 'stock': 'Material'}
_KEY_FIELD = {'bom': 'parent', 'routing': 'material', 'stock': 'material'}


def _same_text(cell, text) -> bool:
    """A sheet cell and a value the loader read from it (via pandas) are the same text."""
    def norm(value):
        shown = str(value).strip()
        return shown[:-2] if shown.endswith('.0') and shown[:-2].lstrip('-').isdigit() else shown
    return cell is not None and norm(cell) == norm(text)


def _material_status(loader, code) -> str:
    material = loader.materials.get(code) if code else None
    if material is None:
        return 'unknown'
    return 'active' if material.is_active else 'inactive'


def _extract_row(kind, entry, loader, uom) -> dict:
    """One row of an extract as the loader took it, with what follows from the master data."""
    row = {'role': entry['role']}
    # usage / kept_usage: a BOM of the parent other than its production BOM.
    for key in ('plant', 'parent', 'component', 'material', 'work_center', 'unit', 'usage', 'kept_usage'):
        if entry.get(key):
            row[key] = entry[key]
    if entry.get('factor') is not None and entry['factor'] != 1:
        row['factor'] = entry['factor']             # the unit's factor; 1 is no conversion
    if entry.get('coproduct'):
        row['coproduct'] = True
    if entry.get('added_to') is not None:
        row['added_to'] = 2 + entry['added_to']     # the Excel row it was added to
    if entry['role'] != 'read':
        return row
    if kind == 'bom':
        row['parent_status'] = _material_status(loader, entry.get('parent'))
        row['component_status'] = _material_status(loader, entry.get('component'))
        component = entry.get('component')
        if component in uom['open']:
            row['uom'] = 'suspect'
        elif component in uom['applied']:
            row['uom'] = 'converted'
            row['override'] = uom['applied'][component]
        if component in uom['double']:
            row['uom_double'] = True
    elif kind == 'routing':
        row['material_status'] = _material_status(loader, entry.get('material'))
        row['machine_known'] = entry.get('work_center') in (getattr(loader, 'machines', None) or {})
    elif kind == 'stock':
        row['material_status'] = _material_status(loader, entry.get('material'))
    return row


def extract_reading(kind: str, record: Optional[dict], sheets, loader, uom: dict) -> Optional[dict]:
    """How an extract loader read its sheet, to be placed on the sheet itself.

    The loader read through pandas: header in the first row, column j of the
    frame in column j of the sheet, row i under the header in row 2 + i. That
    is checked, not assumed: a header cell that does not hold the column's
    name, or a row whose material is not the one the loader read, and the
    rows are not drawn (`aligned` False; the columns still are). The check
    needs the sheet; without `sheets` (the check does not read the workbook
    again, the page fetches it when the planner opens its tab) `aligned` is
    None and the page makes the same check on the cells it gets: every row
    carries the material it was read with, and `key_column` names its column.
    """
    if not record:
        return None
    aligned = None
    if sheets is not None:
        sheet = next((s for s in sheets if s.name == record['sheet']), None)
        if sheet is None:
            return None
        aligned = _placed_on(sheet, kind, record)
    names = record['columns']
    rows, marks = [], []
    for entry in record['rows']:
        drawn = _extract_row(kind, entry, loader, uom)
        drawn['row'] = 2 + entry['index']
        rows.append(drawn)
        marks.extend([drawn['row'], names.index(name), 'unreadable']
                     for name in entry.get('unreadable') or [] if name in names)
    placed = aligned is not False
    return {
        'sheet': record['sheet'],
        'header_row': 1,
        'columns': _extract_columns(kind, record),
        'key_column': _KEY_COLUMN[kind],
        'key_field': _KEY_FIELD[kind],
        'aligned': aligned,
        'rows': rows if placed else [],
        'marks': marks if placed else [],
    }


def _extract_columns(kind: str, record: dict) -> List[dict]:
    """The columns pandas read, and whether the loader uses them."""
    used = set(EXTRACT_COLUMNS[kind])
    used.update(entry['unit_column'] for entry in record['rows'] if entry.get('unit_column'))
    return [{'col': col, 'name': name, 'used': name in used}
            for col, name in enumerate(record['columns']) if not name.startswith('Unnamed:')]


def _placed_on(sheet, kind: str, record: dict) -> bool:
    """Whether the loader's header and rows are the sheet's: see extract_reading."""
    names = record['columns']
    header = sheet.rows[0] if sheet.rows else []
    for col, name in enumerate(names):
        if not name.startswith('Unnamed:') and not _same_text(header[col] if col < len(header) else None, name):
            return False
    if _KEY_COLUMN[kind] not in names:
        return True
    key_col = names.index(_KEY_COLUMN[kind])
    for entry in record['rows']:
        key = entry.get(_KEY_FIELD[kind])
        if not key:
            continue
        line = sheet.rows[1 + entry['index']] if 1 + entry['index'] < len(sheet.rows) else []
        if not _same_text(line[key_col] if key_col < len(line) else None, key):
            return False
    return True


def uom_state(loader, dismissed, notes: Optional[dict] = None) -> dict:
    """The unit check of the BOM as the planner has to decide it.

    `open`: suspects without a decision, with what converting would do;
    `applied`: confirmed factors that were applied ({component: factor});
    `dismissed`: suspects the planner said were right as they are;
    `notes`: for the decided components of this BOM, the unit's label, who
    decided and when (ui/uom_store.py), so that a decision can be judged and
    taken back in the check (docs/wizard-aanpassingen.md UE-07);
    `double`: components that end up implausibly small after their factor.
    """
    notes = notes or {}
    suspects = [s.to_dict() for s in (getattr(loader, 'uom_suspects', None) or [])]
    open_suspects = [s for s in suspects if not dismissed.get(s['component_material'])]
    dismissed_here = [s for s in suspects if dismissed.get(s['component_material'])]
    applied = {component: factor for component, factor, rows
               in (getattr(loader, 'uom_overrides_applied', None) or []) if rows}
    decided = set(applied) | {s['component_material'] for s in dismissed_here}
    return {
        'open': {s['component_material']: s for s in open_suspects},
        'applied': applied,
        'dismissed': dismissed_here,
        'notes': {component: dict(notes[component]) for component in sorted(decided)
                  if component in notes},
        'double': list(getattr(loader, 'uom_double_warnings', None) or []),
        'recipe_warnings': [w.to_dict() for w in (getattr(loader, 'uom_recipe_warnings', None) or [])],
    }


def extract_view(kind: str, sheets=None, loader=None, uom: Optional[dict] = None) -> dict:
    """An extract as the planner sees it in Excel, and how the loader read it.

    Without `sheets` the view holds the reading only (`grids` None): the page
    fetches the cells when the planner opens the tab (sheet_grid through
    /api/upload/sheet), so that a check does not carry, and does not wait
    for, three workbooks the planner may never look at.
    """
    reading = None
    if loader is not None and uom is not None:
        record = (getattr(loader, 'extract_reading', None) or {}).get(kind)
        reading = extract_reading(kind, record, sheets, loader, uom)
    grids = [sheet_grid(sheet) for sheet in sheets] if sheets is not None else None
    return {'grids': grids, 'reading': reading}


def uom_payload(uom: Optional[dict]) -> Optional[dict]:
    """The unit check as the check carries it: the open suspects as a list."""
    if uom is None:
        return None
    return {'open': list(uom['open'].values()), 'applied': dict(uom['applied']),
            'dismissed': list(uom.get('dismissed') or []), 'notes': dict(uom.get('notes') or {}),
            'double': list(uom['double']), 'recipe_warnings': list(uom['recipe_warnings'])}


def acknowledged_at_upload(loader, staging, upload_folder, planning: Optional[dict]) -> dict:
    """What the planner saw and approved in the check, worded as the application words it later.

    Every load warning of the reading, with the staging folder replaced by
    the upload folder the files are read from from now on; every master data
    finding; and, when planning months without a forecast column were ticked
    off, the warning each calculation gives about them. Kept with the session
    (metadata 'acknowledged'): what is in it is not shown again after the
    upload (acknowledged_of), so the planner starts from a clean slate.
    """
    staging, folder = str(staging), str(upload_folder)
    warnings = [[item['source'], item['message'].replace(staging, folder)]
                for item in (getattr(loader, 'load_warnings', None) or [])]
    file_periods = list(getattr(loader, 'forecast_periods', None) or [])
    if planning and planning.get('uncovered') and file_periods:
        warnings.append(['Forecast', uncovered_warning(planning['uncovered'], len(planning['periods']),
                                                       file_periods)])
    return {
        'load_warnings': warnings,
        'master_consistency': [[item['material'], item['issue']] for item
                               in (getattr(loader, 'master_consistency_warnings', None) or [])],
    }


def acknowledged_of(sess) -> dict:
    """What a session's planner approved at the upload, as sets to look up in."""
    acknowledged = ((sess or {}).get('metadata') or {}).get('acknowledged') or {}
    return {
        'load_warnings': {tuple(item) for item in acknowledged.get('load_warnings') or []},
        'master_consistency': {tuple(item) for item in acknowledged.get('master_consistency') or []},
    }


def counts(loader) -> dict:
    return {
        'materials': len(loader.materials),
        'bom_items': len(loader.bom),
        'routing_items': sum(len(items) for items in loader.routing.values()),
        'machines': len(loader.machines),
        'stock_materials': len(loader.stock_levels),
    }


def missing_data_refusal(missing: Sequence[str]) -> str:
    names = ', '.join(_MISSING_LABELS.get(item, item) for item in missing)
    return (f"De upload mist verplichte gegevens: {names}. Controleer of alle verwachte bladen "
            f"en kolommen aanwezig zijn.")


def _content_hash(value) -> str:
    """sha256 of a JSON-like value, the same for the same content."""
    try:
        canonical = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'),
                               default=str)
    except TypeError:
        # Keys of mixed types cannot be sorted; the order they were built in
        # is the same for the same content within one run of the application.
        canonical = repr(value)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def master_identity(source, config_overrides=None) -> dict:
    """Which master data and settings the check was read against.

    By content and not by version number: a fresh import of master data starts
    counting at 1 again, so two different masters can carry the same number.
    `source` is a MasterSource (ui/master_source.py); `config_overrides` is
    what the loader was given on top of it.
    """
    identity = {'kind': source.kind, 'label': source.label, 'version': source.version,
                'settings': _content_hash(config_overrides or {})}
    if source.master_data is not None:
        identity['content'] = _content_hash(source.master_data)
    if source.file_path and os.path.exists(source.file_path):
        identity['file'] = file_sha256(source.file_path)
    return identity


def without_path(text: str, folder) -> str:
    """`text` with every mention of the staging folder removed.

    The folder has a random name; a message that carried it would differ
    between the preview and the commit and no approval could ever match.
    """
    for spelling in {str(folder), str(folder).replace('\\', '/'), str(folder).replace('/', '\\')}:
        text = text.replace(spelling + os.sep, '').replace(spelling + '/', '').replace(spelling, '')
    return text


# The sources whose warnings the answer to a stored upload carries: the page
# shows those once the instance exists.
ANSWER_WARNING_SOURCES = ('Upload', 'Forecast')


def answer_warnings(warnings: Sequence[dict], staging) -> List[str]:
    """The warnings the answer to a stored upload carries.

    Those of the upload itself and of the forecast, worded as in the check
    (`build_check`). When the answer is lost on the way, the page takes them
    from the check the planner approved: the commit stored what that check
    describes, so they are the same.
    """
    return [without_path(item['message'], staging) for item in warnings
            if item.get('source') in ANSWER_WARNING_SOURCES]


def _fingerprint(check: dict) -> dict:
    """The part of a check an approval is bound to.

    Everything that says what will be stored and how it reads; nothing that is
    only a name on screen (a session can be renamed without the reading
    changing).
    """
    forecast = check.get('forecast') or {}
    master = check.get('master') or {}
    uom = check.get('uom') or {}
    return {
        'reader': READER_VERSION,
        'accepted': check['accepted'],
        'refusals': check['refusals'],
        'files': [[item['role'], item['filename'], item['sha256']] for item in check['files']],
        'sheet': check.get('forecast_sheet'),
        # The planner's adjustments of the forecast, without the lines shown for them.
        'adjustments': _adjustments_fingerprint(check.get('forecast_adjustments')),
        'counts': check.get('counts'),
        'summary': forecast.get('summary'),
        'months': forecast.get('months'),
        'not_planned': forecast.get('not_planned'),
        'not_planned_omitted': forecast.get('not_planned_omitted'),
        'planning': check.get('planning'),
        'warnings': [[item['source'], item['message']] for item in check.get('warnings') or []],
        'consistency': check.get('consistency'),
        # By content: the label and the version number of the master data are
        # bookkeeping, and the same content under another number reads the same.
        'master': [master.get(key) for key in ('kind', 'content', 'file', 'settings')],
        # Which components still wait for a unit decision, and which factors apply.
        'uom': [sorted(item['component_material'] for item in uom.get('open') or []),
                sorted((uom.get('applied') or {}).items())],
    }


def _adjustments_fingerprint(view: Optional[dict]):
    if not view:
        return None
    return {'sheet': view.get('sheet'), 'file_sha256': view.get('file_sha256'),
            'items': [{key: value for key, value in item.items() if key != 'text'}
                      for item in view.get('items') or []]}


def digest_of(check: dict) -> str:
    canonical = json.dumps(_fingerprint(check), sort_keys=True, ensure_ascii=True,
                           separators=(',', ':'), default=str)
    return hashlib.sha256(canonical.encode('ascii')).hexdigest()


def build_check(*, files: List[dict], refusals: List[str], staging, forecast_sheet: Optional[str],
                sheets: Optional[List[dict]] = None, loader=None, planning: Optional[dict] = None,
                warnings: Sequence[dict] = (),
                master: Optional[dict] = None, view: Optional[dict] = None,
                extracts: Optional[dict] = None, uom: Optional[dict] = None,
                adjustments=None) -> dict:
    """Put a check together and stamp it with its digest.

    Without `loader` the reading stopped before it was complete (the forecast
    reader refused the workbook): the check then holds the files, the refusal
    and the sheets to choose from. `view` (forecast_view) is shown with it.
    """
    check = {
        'accepted': not refusals,
        'refusals': [without_path(text, staging) for text in refusals],
        'files': files,
        'forecast_sheet': forecast_sheet,
        'forecast_adjustments': adjustments_view(adjustments),
        'sheets': list(sheets or []),
        'warnings': [{'source': item['source'], 'message': without_path(item['message'], staging)}
                     for item in warnings],
        'master': master,
        'view': view,
        'extracts': dict(extracts or {}),
        'uom': uom_payload(uom),
    }
    if loader is not None:
        check['counts'] = counts(loader)
        check['planning'] = planning
        if planning is not None:
            check['forecast'] = forecast_check(loader, planning['periods'], planning['sources'])
        check['consistency'] = [
            {'material': item.get('material'), 'material_name': item.get('material_name', ''),
             'issue': item.get('issue'), 'referenced_in': list(item.get('referenced_in') or [])}
            for item in (getattr(loader, 'master_consistency_warnings', None) or [])]
    check['digest'] = digest_of(check)
    return check


def session_extract_files(saved_paths: Dict[str, str], forecast_sheet: Optional[str],
                          adjustments: Optional[dict] = None) -> dict:
    """The dict a session stores: the four paths plus the planner's sheet choice and
    the adjustments of the forecast (modules/forecast_adjustments.py), as payload."""
    extract_files = dict(saved_paths)
    if forecast_sheet:
        extract_files[FORECAST_SHEET_KEY] = forecast_sheet
    if adjustments:
        extract_files[ADJUSTMENTS_KEY] = copy.deepcopy(adjustments)
    return extract_files


def adjustments_view(adjustments) -> Optional[dict]:
    """The adjustments as the check carries them: the payload, with one line per item."""
    payload = adjustments.to_payload() if adjustments else None
    if payload is None:
        return None
    for item, entry in zip(adjustments.items, payload['items']):
        entry['text'] = item.describe()
    return payload
