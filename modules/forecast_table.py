"""Structural reader for the monthly forecast table.

The forecast extract is assembled by hand every month, so its layout drifts:
the sheet is renamed, the header moves a row, a column gets another title.
This module finds the table by what it contains rather than by where it sits
or what its columns are called.

Rules that hold throughout:

* A workbook in the layout the previous reader loaded gives the same rows,
  values and first period here.
* Nothing is read wrongly or emptily in silence. What can be read is read and
  everything suspicious about it is reported.
* The reader never chooses between two possible readings. A workbook with no
  readable table, or with more than one candidate for the sheet, the table or
  the material column, raises ForecastLayoutError with a message the planner
  can act on.
* Input that contradicts itself but could be read before (the same material
  twice with different volumes, a second table under the first) is still read
  the way it always was, and is reported as `blocking`: a new upload is
  refused on it, a session that already exists keeps restoring.
* The master data plays no part: the same workbook is read the same way
  whatever the master holds. What the master knows is for the loader to judge.

`read_forecast_table` is pure (a grid of cell values in, a table out);
`load_sheets` is the only part that touches a file.
"""

from __future__ import annotations

import datetime as _dt
import math
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

EXPECTED_SHEET = 'Blad1'

# Goes up when the reader would read the same file differently. Part of the
# fingerprint of an upload check (ui/upload_check.py): an approval given under
# other reading rules is no approval of this reading.
READER_VERSION = 3
EXPECTED_MATERIAL_HEADER = 'Product Number Name'

# A volume beyond this is no forecast (a code or a date pasted in a volume
# cell, an exponent typed by mistake) and no sum of forecast volumes reaches
# it; beyond it the plan's arithmetic would no longer be exact or finite.
MAX_VOLUME = 1e15

# Other titles the material column is known to carry. Compared after
# lower-casing and collapsing whitespace.
_MATERIAL_ALIASES = frozenset({
    'material name', 'material number name', 'material', 'material number',
    'material no', 'material nr', 'materiaal', 'materiaalnummer', 'materiaalnaam',
    'product', 'product number', 'product name', 'product nr', 'productnummer',
    'artikel', 'artikelnummer',
})

# Without an '@' anchor or a known header label, a row counts as a header only
# when it carries at least this many month cells: one stray date in a title
# row must not turn that row into the header.
MIN_STRUCTURAL_PERIODS = 3

# Cells beyond these bounds are not inspected (a stray value far outside the
# table would otherwise make the grid as large as the sheet).
MAX_ROWS = 100_000
MAX_COLS = 2_000

# Matched against the header text with all whitespace removed. ASCII digits
# only: \d also takes other scripts' digits ('２０２６'), and the year is kept
# as written, so such a header would give months the plan does not have.
_PERIOD_RE = re.compile(r'([0-9]{4})[/-][Mm]?([0-9]{1,2})')
# '<code> - <name>': the code ends at the first dash that has whitespace on
# both sides. A dash inside the code ('TSG06300-0025PS') is part of the code.
# Hyphen, en dash and em dash; \s also matches a non-breaking space.
_SEPARATOR_RE = re.compile('\\s[-' + chr(0x2013) + chr(0x2014) + ']\\s')
_DECIMAL_ZERO_RE = re.compile(r'-?\d+\.0+')

_TOTAL_WORDS = frozenset({
    'totaal', 'eindtotaal', 'totalen', 'subtotaal', 'totaalresultaat', 'resultaat',
    'total', 'grand total', 'totals', 'subtotal', 'overall result', 'result',
    'gesamtergebnis', 'ergebnis', 'som', 'sum',
})
_PLANT_HEADERS = frozenset({'plant name', 'plant', 'plant code', 'site', 'vestiging', 'werk'})

# Text that pandas reads as "no value". The previous reader went through
# pandas, so a cell holding one of these was blank to it and stays blank here.
_NA_TEXT = frozenset({
    '', '#N/A', '#N/A N/A', '#NA', '-1.#IND', '-1.#QNAN', '-NaN', '-nan', '1.#IND',
    '1.#QNAN', '<NA>', 'N/A', 'NA', 'NULL', 'NaN', 'None', 'n/a', 'nan', 'null',
})


class ForecastLayoutError(ValueError):
    """The forecast workbook cannot be read with certainty.

    The message is user-facing Dutch and says what was found, where, and what
    is expected.
    """


class CellError(str):
    """An Excel error value ('#REF!', '#N/A') as read from a cell."""


@dataclass
class Sheet:
    """One worksheet as a ragged grid: rows[r][c], short rows end early."""
    name: str
    rows: List[List[object]]
    hidden: bool = False
    hidden_rows: Set[int] = field(default_factory=set)   # 0-based
    hidden_cols: Set[int] = field(default_factory=set)   # 0-based
    truncated: bool = False


@dataclass
class ForecastRow:
    code: str
    label: str
    values: Dict[str, float]
    excel_row: int


@dataclass
class Blocking:
    """Self-contradicting input: read as before, but no basis for a new upload."""
    problem: str      # what is wrong
    loaded_as: str    # how it was read all the same
    fix: str          # what the planner should do

    def as_warning(self) -> str:
        return f'{self.problem} {self.loaded_as} {self.fix}'

    def as_refusal(self) -> str:
        return f'{self.problem} {self.fix}'


@dataclass
class ForecastTable:
    sheet: str
    header_row: int                          # as Excel numbers it
    material_header: str
    material_column: int                     # 0-based
    period_columns: List[Tuple[int, str]]    # (0-based column, 'YYYY-MM'), sheet order
    rows: List[ForecastRow]
    warnings: List[str] = field(default_factory=list)
    blocking: List[Blocking] = field(default_factory=list)
    totals_skipped: int = 0
    totals_labels: List[str] = field(default_factory=list)   # material cells skipped as totals
    unreadable_cells: int = 0
    # What the reader took every row and cell for, recorded by the pass that
    # reads, so that a view of the sheet can show the reading as it was.
    # Rows: 'header', 'material', 'total', 'orphan' (volumes without a
    # material), 'header_repeat', 'other_header', 'no_material' (text only),
    # 'ignored' and 'combined' (added to the first row of its material, at
    # the planner's word: combined_rows says which).
    # Cells, in material rows: 'unreadable', 'uncached', 'negative', 'adjusted'.
    row_roles: Dict[int, str] = field(default_factory=dict)               # Excel row -> role
    cell_marks: Dict[Tuple[int, int], str] = field(default_factory=dict)  # (Excel row, 0-based column) -> mark
    combined_rows: Dict[int, int] = field(default_factory=dict)           # Excel row -> row it was added to

    @property
    def periods(self) -> List[str]:
        """Distinct months in column order."""
        return list(dict.fromkeys(key for _col, key in self.period_columns))


# ---------------------------------------------------------------------------
# Cell helpers
# ---------------------------------------------------------------------------

def period_key(cell) -> Optional[str]:
    """'YYYY-MM' for a month header cell, else None.

    Accepts the export's own form ('2025/M10', '  2025/M2'), the same without
    the M or with a dash, and a real date cell. Anything else is not a month:
    the previous test ("contains '/' and 'M'") took 'Material/Name' for one.
    """
    if isinstance(cell, (_dt.datetime, _dt.date)):
        # A volume shown in a date format also arrives as a date; those fall in 1900-1999.
        return f'{cell.year:04d}-{cell.month:02d}' if 2000 <= cell.year <= 2100 else None
    if isinstance(cell, str) and not isinstance(cell, CellError):
        match = _PERIOD_RE.fullmatch(''.join(cell.split()))
        if match and 1 <= int(match.group(2)) <= 12:
            return f'{match.group(1)}-{int(match.group(2)):02d}'
    return None


def _cell(row: Sequence[object], col: int):
    return row[col] if col < len(row) else None


def _text(cell) -> str:
    """A label cell as text; '' for blank and for anything that is not a label."""
    if cell is None or isinstance(cell, (bool, CellError, _dt.datetime, _dt.date, _dt.time,
                                         _dt.timedelta)):
        return ''
    if isinstance(cell, float):
        if not math.isfinite(cell):
            return ''
        return str(int(cell)) if cell.is_integer() else str(cell)
    if isinstance(cell, int):
        return str(cell)
    text = str(cell).strip()
    return '' if text in _NA_TEXT else text


def _normalised(cell) -> str:
    return ' '.join(_text(cell).casefold().split())


def _is_material_title(text: str) -> bool:
    return text == EXPECTED_MATERIAL_HEADER.casefold() or text in _MATERIAL_ALIASES


def _code_of(label: str) -> str:
    """The material number in a '<code> - <name>' label, or the whole label."""
    match = _SEPARATOR_RE.search(label)
    code = (label[:match.start()] if match else label).strip()
    if _DECIMAL_ZERO_RE.fullmatch(code):   # a number that was stringified as '600004481.0'
        code = code.split('.')[0]
    return code


def _is_shaped(label: str) -> bool:
    """True for '<code> - <name>' with a code that holds no whitespace."""
    match = _SEPARATOR_RE.search(label)
    if not match:
        return False
    code, name = label[:match.start()].strip(), label[match.end():].strip()
    return bool(code) and bool(name) and not any(ch.isspace() for ch in code)


def _is_total(label: str) -> bool:
    if _SEPARATOR_RE.search(label):
        return False
    text = ' '.join(label.casefold().split())
    return (text in _TOTAL_WORDS or text.startswith(('totaal ', 'total '))
            or text.endswith((' totaal', ' total')))


def _number(cell) -> Tuple[Optional[float], bool]:
    """(value, unreadable). Blank is (None, False); what is no number is (None, True)."""
    if cell is None:
        return None, False
    if isinstance(cell, (bool, CellError)):
        return None, True
    if isinstance(cell, (int, float)):
        value = float(cell)
        return (value, False) if math.isfinite(value) else (None, True)
    if isinstance(cell, str):
        text = cell.strip()
        if text in _NA_TEXT:
            return None, False
        try:
            value = float(text)
        except ValueError:
            return None, True
        return (value, False) if math.isfinite(value) else (None, True)
    return None, True   # dates, times


def _column_letter(col: int) -> str:
    letters = ''
    col += 1
    while col:
        col, rest = divmod(col - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def _quoted(items, limit: int = 4) -> str:
    items = list(items)
    shown = ', '.join(f"'{item}'" for item in items[:limit])
    return shown + (f' en nog {len(items) - limit}' if len(items) > limit else '')


def _listed(numbers, limit: int = 5) -> str:
    numbers = list(numbers)
    return ', '.join(str(n) for n in numbers[:limit]) + (' ...' if len(numbers) > limit else '')


def _span(keys: Sequence[str]) -> str:
    return f'{min(keys)} t/m {max(keys)}' if keys else ''


def _period_cells(row: Sequence[object], min_col: int = 0) -> List[Tuple[int, str]]:
    cells = []
    for col in range(min_col, len(row)):
        key = period_key(row[col])
        if key:
            cells.append((col, key))
    return cells


def _holds_number(row: Sequence[object], min_col: int = 0) -> bool:
    return any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in row[min_col:])


def _header_cells(row: Sequence[object], min_col: int = 0) -> List[Tuple[int, str]]:
    """The month cells of a row that reads as a header on its own, else [].

    Enough month cells and no number next to them: a data row whose volumes
    happen to be shown as dates still carries numbers and a material label.
    """
    cells = _period_cells(row, min_col)
    if len(cells) < MIN_STRUCTURAL_PERIODS or _holds_number(row, min_col):
        return []
    return cells


# ---------------------------------------------------------------------------
# The material column
# ---------------------------------------------------------------------------

@dataclass
class _Column:
    col: int
    header: str
    codes: Dict[int, str]      # body row -> the material its label names
    shaped: int

    @property
    def name(self) -> str:
        return self.header or f'kolom {_column_letter(self.col)}'

    def covers(self, other: '_Column') -> bool:
        """True when this column labels every row the other labels, with the same material."""
        return all(self.codes.get(row) == code for row, code in other.codes.items())


def _label_columns(body: Sequence[Sequence[object]], header: Sequence[object], min_col: int,
                   period_cols: Set[int]) -> List[_Column]:
    """Every column outside the months that holds labels, with the codes it names.

    A totals word and the title of a material column (a repeated header) name
    no material and are left out. Walks the cells each row really has, so the
    cost follows the content of the sheet and not its bounding box: one stray
    cell far to the right does not add a column to visit on every row.
    """
    labels: Dict[int, Dict[int, str]] = {}
    for index, row in enumerate(body):
        for col in range(min_col, len(row)):
            if col in period_cols:
                continue
            text = _text(row[col])
            if (text and not _is_total(text)
                    and not _is_material_title(' '.join(text.casefold().split()))):
                labels.setdefault(col, {})[index] = text
    return [_Column(col=col, header=_text(_cell(header, col)),
                    codes={index: _code_of(label) for index, label in labels[col].items()},
                    shaped=sum(1 for label in labels[col].values() if _is_shaped(label)))
            for col in sorted(labels)]


def _material_column(sheet: Sheet, header_row: int, header: Sequence[object],
                     body: Sequence[Sequence[object]], min_col: int,
                     period_columns: List[Tuple[int, str]]) -> _Column:
    """The column that names the material of each row.

    By title: the expected one, else one of the known aliases. By content (a
    column whose cells read '<code> - <name>') only on a sheet where no column
    carries such a title at all. Of several columns that qualify at the same
    level, one must name every row the others name, with the same material:
    then they are one reading. Otherwise none is chosen.
    """
    period_cols = {c for c, _k in period_columns}
    columns = _label_columns(body, header, min_col, period_cols)
    where = (f"Op blad '{sheet.name}' staan maandkolommen (rij {header_row + 1}, "
             f"{_span([k for _c, k in period_columns])})")
    expected = (f"Verwacht een kolom met '<materiaalnummer> - <naam>'; geef die kolom de kop "
                f"'{EXPECTED_MATERIAL_HEADER}'.")

    def title(text: str) -> str:
        return ' '.join(text.casefold().split())

    titled_headers = [_text(v) for c, v in enumerate(header)
                      if c >= min_col and c not in period_cols
                      and _is_material_title(title(_text(v)))]
    tiers = [
        [c for c in columns if title(c.header) == EXPECTED_MATERIAL_HEADER.casefold()],
        [c for c in columns if title(c.header) in _MATERIAL_ALIASES],
    ]
    if not titled_headers:
        tiers.append([c for c in columns if c.shaped and c.shaped * 2 >= len(c.codes)])
    for tier in tiers:
        if not tier:
            continue
        fullest = max(tier, key=lambda c: len(c.codes))     # the leftmost of the longest
        if any(not fullest.covers(other) for other in tier):
            raise ForecastLayoutError(
                f"Forecast niet ingelezen. {where}, maar meer dan één kolom kan de materiaalkolom "
                f"zijn: {_quoted(c.name for c in tier)}. {expected}")
        return fullest
    if titled_headers:
        # A column titled as the material column that names nothing. Another
        # column is not read in its place: its cells may be something else.
        raise ForecastLayoutError(
            f"Forecast niet ingelezen. {where}, maar de kolom {_quoted(titled_headers)} bevat geen "
            f"materiaalnummers ('<materiaalnummer> - <naam>').")
    headers = [_text(v) for c, v in enumerate(header)
               if c >= min_col and _text(v) and period_key(v) is None]
    found = f' Gevonden kolomkoppen: {_quoted(headers, 8)}.' if headers else ''
    raise ForecastLayoutError(
        f"Forecast niet ingelezen. {where}, maar geen kolom met materiaalnummers.{found} {expected}")


# ---------------------------------------------------------------------------
# Reading the table under a given header row
# ---------------------------------------------------------------------------

@dataclass
class _Scan:
    """What one pass over the rows under the header yields."""
    rows: List[ForecastRow] = field(default_factory=list)
    row_cells: List[Dict[int, float]] = field(default_factory=list)   # per row: column -> value
    unlabelled: List[Tuple[int, Sequence[object]]] = field(default_factory=list)
    unreadable: List[Tuple[int, str, object]] = field(default_factory=list)
    blank_cells: List[Tuple[int, int]] = field(default_factory=list)  # in material rows
    totals_labels: List[str] = field(default_factory=list)
    other_header_row: Optional[int] = None    # a row of months further down that is no repeat
    rows_under_other_header: int = 0
    roles: Dict[int, str] = field(default_factory=dict)               # 0-based row -> role
    marks: Dict[Tuple[int, int], str] = field(default_factory=dict)   # (0-based row, column) -> mark


def _scan_body(body: Sequence[Sequence[object]], first_row: int, min_col: int,
               period_columns: List[Tuple[int, str]], material_col: int,
               material_title: str, forced: Optional[Dict[int, str]] = None,
               ignored: Optional[Set[int]] = None,
               original: Optional[Sequence[Sequence[object]]] = None) -> _Scan:
    """Read every row under the header. `first_row` is the 0-based row of body[0].

    `material_title` is the normalised title of the material column ('' when
    it has none). `forced` maps a 0-based row to the material the planner said
    it holds (forecast_adjustments 'read_row'): such a row is read as that
    material whatever its label says, a total or nothing at all; under the
    header of another table it still counts as a row of that table. `ignored`
    holds the 0-based rows the planner said do not count: they are not read,
    but a header among them still ends the table, so that ignoring the header
    of a second table never reads that table with the months of the first.
    `original` is `body` as the file has it, when `body` holds the planner's
    cells: whether a row is a header is judged on the file, so that cells
    that turn the month labels of a second header into numbers never make it
    a material row and read the table under it with the first one's months.
    """
    scan = _Scan()
    forced = forced or {}
    ignored = ignored or set()
    for offset, row in enumerate(body):
        r = first_row + offset
        if not row and r not in forced:
            continue
        source = original[offset] if original is not None else row
        label = _text(_cell(row, material_col))
        if r in forced:
            folded = ' '.join(label.casefold().split())
            if _header_cells(source, min_col) or (_is_material_title(folded)
                                                  and not _holds_number(source, min_col)):
                raise _misfit(f"rij {r + 1} is een kopregel (maanden of de titel van de "
                              f"materiaalkolom) en kan geen materiaal {forced[r]} zijn.")
            scan.rows_under_other_header += scan.other_header_row is not None
            _scan_forced_row(scan, r, row, label, forced[r], period_columns)
            continue
        in_material_column = ' '.join(label.casefold().split())
        as_header = _header_cells(source, min_col)
        # The title of a material column in the material column names no
        # material: that row is a header, also with fewer months than
        # _header_cells wants (read as a material row, the rows under it got
        # the months of the first header).
        titled = (not as_header and _is_material_title(in_material_column)
                  and not _holds_number(source, min_col))
        if r in ignored:
            if (as_header or titled) and scan.other_header_row is None:
                months = as_header or _period_cells(source, min_col)
                if not (months == period_columns and in_material_column == material_title):
                    scan.other_header_row = r + 1
            scan.roles[r] = 'ignored'
            continue
        if as_header or titled:
            months = as_header or _period_cells(source, min_col)
            if months == period_columns and in_material_column == material_title:
                scan.roles[r] = 'header_repeat'
                continue                      # the header repeated inside the table
            if scan.other_header_row is None:
                scan.other_header_row = r + 1
            if titled or not label or _is_material_title(in_material_column):
                scan.roles[r] = 'other_header'
                continue                      # the header of another table
            # Months in the volume cells of a row that names a material: such a
            # row is never dropped, it is read like any other.
        cells: Dict[int, float] = {}
        bad: List[Tuple[int, str, object]] = []
        bad_cols: List[int] = []
        blanks: List[Tuple[int, int]] = []
        for col, key in period_columns:
            raw = _cell(row, col)
            value, is_unreadable = _number(raw)
            if value is not None:
                cells[col] = value
            elif is_unreadable:
                bad.append((r + 1, key, raw))
                bad_cols.append(col)
            else:
                blanks.append((r, col))
        under_other_header = scan.other_header_row is not None
        if not label:
            if cells:
                # A total or a row whose material is missing: _unlabelled_findings decides.
                scan.unlabelled.append((r + 1, row))
                scan.rows_under_other_header += under_other_header
            else:
                scan.roles[r] = 'no_material'
            continue
        code = _code_of(label)
        if _is_total(label):
            scan.totals_labels.append(label)
            scan.roles[r] = 'total'
            continue
        # Also without a number: its volumes may stand under the other header.
        scan.rows_under_other_header += under_other_header
        # A later column of the same month wins, when it holds a number.
        values = {key: cells[col] for col, key in period_columns if col in cells}
        scan.rows.append(ForecastRow(code=code, label=label, values=values, excel_row=r + 1))
        scan.row_cells.append(cells)
        scan.unreadable.extend(bad)
        scan.blank_cells.extend(blanks)
        scan.roles[r] = 'material'
        for col in bad_cols:
            scan.marks[(r, col)] = 'unreadable'
        for col, value in cells.items():
            if value < 0:
                scan.marks[(r, col)] = 'negative'
    return scan


def _scan_forced_row(scan: _Scan, r: int, row: Sequence[object], label: str, code: str,
                     period_columns: List[Tuple[int, str]]) -> None:
    """A row the planner said holds `code`: read like a material row, no questions asked."""
    cells: Dict[int, float] = {}
    for col, key in period_columns:
        value, is_unreadable = _number(_cell(row, col))
        if value is not None:
            cells[col] = value
        elif is_unreadable:
            scan.unreadable.append((r + 1, key, _cell(row, col)))
            scan.marks[(r, col)] = 'unreadable'
        else:
            scan.blank_cells.append((r, col))
    values = {key: cells[col] for col, key in period_columns if col in cells}
    name = label_name(label)
    scan.rows.append(ForecastRow(code=code, label=f'{code} - {name}' if name else code,
                                 values=values, excel_row=r + 1))
    scan.row_cells.append(cells)
    scan.roles[r] = 'material'
    for col, value in cells.items():
        if value < 0:
            scan.marks[(r, col)] = 'negative'


def _combine_rows(rows: Sequence[ForecastRow], codes: Set[str]) -> List[ForecastRow]:
    """The rows with every material in `codes` summed into its first row.

    Per month the sum of the rows that hold a number; a month no row holds
    stays without forecast. The planner chose this ('combine'), for a file
    that lists one material per customer or per plant.
    """
    out: List[ForecastRow] = []
    first: Dict[str, ForecastRow] = {}
    for row in rows:
        if row.code in codes:
            if row.code in first:
                target = first[row.code]
                for key, value in row.values.items():
                    target.values[key] = target.values.get(key, 0.0) + value
                continue
            row = ForecastRow(code=row.code, label=row.label, values=dict(row.values),
                              excel_row=row.excel_row)
            first[row.code] = row
        out.append(row)
    return out


def _duplicate_findings(rows: Sequence[ForecastRow]) -> Tuple[List[Blocking], List[str]]:
    """The same material on more than one row: (conflicts, warnings)."""
    by_code: Dict[str, List[ForecastRow]] = {}
    for row in rows:
        by_code.setdefault(row.code, []).append(row)
    blocking, identical = [], []
    for code, same in by_code.items():
        if len(same) < 2:
            continue
        if all(row.values == same[0].values for row in same[1:]):
            identical.append(code)
            continue
        blocking.append(Blocking(
            problem=(f"Materiaal {code} staat meer dan eens in het forecastbestand met "
                     f"verschillende volumes (rijen {_listed(row.excel_row for row in same)})."),
            loaded_as=f"De laatste regel (rij {same[-1].excel_row}) is gebruikt.",
            fix="Laat per materiaal één regel staan."))
    warnings = []
    if identical:
        warnings.append(
            f"{len(identical)} materia{'al staat' if len(identical) == 1 else 'len staan'} meer dan "
            f"eens in het forecastbestand met dezelfde volumes ({_quoted(identical)}); per "
            f"materiaal is één regel gebruikt.")
    return blocking, warnings


def _not_adding_up(raw_row: Sequence[object], period_columns: List[Tuple[int, str]], scan: _Scan,
                   excel_row: int) -> List[Tuple[str, float, float]]:
    """The months in which the row is not the sum of the material rows above it:
    (month, value in the row, sum of the rows)."""
    off = []
    for col, key in period_columns:
        value, _bad = _number(_cell(raw_row, col))
        if value is None:
            continue
        total = sum(cells.get(col, 0.0) for row, cells in zip(scan.rows, scan.row_cells)
                    if row.excel_row < excel_row)
        if abs(value - total) > max(1e-6, 1e-9 * abs(total)):
            off.append((key, value, total))
    return off


def _amount(value: float) -> str:
    text = f'{value:,.1f}'
    return text.replace(',', '_').replace('.', ',').replace('_', '.')


def _unlabelled_findings(scan: _Scan, period_columns: List[Tuple[int, str]], material_name: str
                         ) -> Tuple[int, List[str]]:
    """Rows with volumes but no material: (number that are totals, warnings).

    Such a row is a total when another cell says so, or when it stands under
    the last material row and carries no text at all. Anything else is a row
    whose material is missing, and that is reported. A row taken for a total
    only by where it stands and that does not add up like one is reported with
    the months that differ: it may be a row whose material cell is empty (a
    merged cell over two customer rows keeps its value in the first row only),
    or a total that no longer matches its rows. The planner decides
    (docs/wizard-aanpassingen.md); refusing it is a client decision.
    """
    period_cols = {c for c, _k in period_columns}
    last_material_row = scan.rows[-1].excel_row
    totals, orphans = 0, []
    warnings = []
    for excel_row, raw_row in scan.unlabelled:
        texts = [text for text in (_text(v) for c, v in enumerate(raw_row) if c not in period_cols)
                 if text]
        by_text = any(_is_total(text) for text in texts)
        if by_text or (excel_row > last_material_row and not texts):
            totals += 1
            scan.roles[excel_row - 1] = 'total'
            off = [] if by_text else _not_adding_up(raw_row, period_columns, scan, excel_row)
            if off:
                key, value, total = off[0]
                warnings.append(
                    f"Rij {excel_row} is als totaalregel overgeslagen (geen materiaal, onder de laatste "
                    f"materiaalregel), maar is in {len(off)} maand(en) niet de som van de regels erboven "
                    f"(bijvoorbeeld {key}: {_amount(value)} in de rij, {_amount(total)} opgeteld). Hoort "
                    f"de rij bij een materiaal (een samengevoegde cel), wijs het materiaal dan aan; is het "
                    f"een totaal dat niet meer klopt, controleer dan de regels erboven.")
        else:
            orphans.append(excel_row)
            scan.roles[excel_row - 1] = 'orphan'
    if orphans:
        warnings.insert(0, f"{len(orphans)} rij(en) hebben volumes maar geen materiaalnummer in kolom "
                           f"'{material_name}' en zijn niet ingelezen (rij {_listed(orphans)}).")
    return totals, warnings


def _cell_findings(scan: _Scan, uncached: Sequence[Tuple[int, int]]) -> List[str]:
    warnings = []
    if scan.unreadable:
        examples = '; '.join(f'rij {r}, {key}: {str(raw)!r}' for r, key, raw in scan.unreadable[:3])
        warnings.append(
            f"{len(scan.unreadable)} volumecel(len) bevatten geen getal en zijn als leeg gelezen "
            f"({examples}).")
    if uncached:
        example = f'{_column_letter(uncached[0][1])}{uncached[0][0] + 1}'
        warnings.append(
            f"{len(uncached)} volumecel(len) bevatten een formule zonder opgeslagen uitkomst en "
            f"zijn als leeg gelezen (bijvoorbeeld cel {example}). Open het bestand in Excel en "
            f"sla het opnieuw op.")
    negatives = sum(1 for cells in scan.row_cells for value in cells.values() if value < 0)
    if negatives:
        warnings.append(f"{negatives} volumecel(len) zijn negatief; ze zijn zo ingelezen.")
    return warnings


def _month_findings(sheet: Sheet, header: Sequence[object], period_columns: List[Tuple[int, str]],
                    material_col: int, rows: Sequence[ForecastRow]) -> List[str]:
    period_cols = [c for c, _k in period_columns]
    months = [k for _c, k in period_columns]
    warnings = []
    repeated = sorted({k for k in months if months.count(k) > 1})
    if repeated:
        warnings.append(
            f"De maand(en) {', '.join(repeated[:6])} staan meer dan eens als kolom in het "
            f"forecastbestand; per regel is de laatste kolom met een getal gebruikt.")
    distinct = list(dict.fromkeys(months))
    if distinct != sorted(distinct):
        warnings.append(
            "De maandkolommen van de forecast staan niet in oplopende volgorde; de eerste kolom "
            f"({months[0]}) geldt als begin van de reeks.")
    missing = _missing_months(distinct)
    if missing:
        warnings.append(
            f"Tussen {_span(distinct)} ontbreken maandkolommen in de forecast "
            f"({_listed(missing, 6)}); die maanden hebben geen forecast.")

    def holds_numbers(col: int) -> bool:
        return any(_number(_cell(sheet.rows[row.excel_row - 1], col))[0] is not None
                   for row in rows)

    # A column of numbers next to the months under a title that is no month
    # may be a month in another notation. A text column (a remark, a unit) or
    # a totals column is nothing to report.
    stray = [_text(v) for c, v in enumerate(header)
             if c > period_cols[0] and c not in period_cols and c != material_col
             and _text(v) and not _is_total(_text(v)) and holds_numbers(c)]
    if stray:
        warnings.append(
            f"Kolom(men) met getallen rechts van de eerste maand zijn niet als maand herkend en "
            f"niet ingelezen: {_quoted(stray)}.")
    return warnings


def _structure_findings(sheet: Sheet, header: Sequence[object], body: Sequence[Sequence[object]],
                        min_col: int, period_columns: List[Tuple[int, str]], material_col: int,
                        rows: Sequence[ForecastRow]) -> List[str]:
    warnings = []
    hidden_rows = [row.excel_row for row in rows if row.excel_row - 1 in sheet.hidden_rows]
    if hidden_rows:
        warnings.append(
            f"{len(hidden_rows)} materiaalregel(s) van de forecast staan in verborgen of "
            f"weggefilterde rijen en zijn toch ingelezen (bijvoorbeeld rij {hidden_rows[0]}).")
    hidden_months = [key for col, key in period_columns if col in sheet.hidden_cols]
    if hidden_months:
        warnings.append(
            f"{len(hidden_months)} maandkolom(men) van de forecast zijn verborgen en toch "
            f"ingelezen ({', '.join(hidden_months[:6])}).")
    plants = _plants(header, body, min_col, [c for c, _k in period_columns], material_col)
    if len(plants) > 1:
        warnings.append(
            f"Het forecastbestand bevat regels van meer dan één plant ({_quoted(plants)}); ze "
            f"zijn allemaal ingelezen.")
    if sheet.truncated:
        warnings.append(
            f"Blad '{sheet.name}' bevat gegevens buiten rij {MAX_ROWS} of kolom {MAX_COLS}; "
            f"die zijn niet bekeken.")
    return warnings


def _misfit(text: str) -> ForecastLayoutError:
    """The refusal for an adjustment that does not fit the file it is applied to."""
    return ForecastLayoutError(f"Forecast niet ingelezen. Aanpassing past niet op dit bestand: {text}")


def _adjusted_period_columns(header: Sequence[object], min_col: int, adjustments,
                             sheet: Sheet, header_row: int) -> List[Tuple[int, str]]:
    """The month columns of the header, with the planner's column answers applied."""
    columns = dict(_period_cells(header, min_col))
    for col, month in adjustments.column_months.items():
        if col < min_col:
            raise _misfit(f"kolom {_column_letter(col)} ligt links van de tabel op blad "
                          f"'{sheet.name}' (kopregel in rij {header_row + 1}).")
        if month is None:
            columns.pop(col, None)
        else:
            columns[col] = month
    return sorted(columns.items())


def _check_row_targets(adjustments, header_row: int, end: int, sheet: Sheet) -> None:
    """Every row an adjustment names must lie in the table: under the header, up to `end`."""
    targets = ([(row, 'telt niet mee') for row in adjustments.ignored_rows]
               + [(row, 'gelezen als materiaal') for row in adjustments.read_rows]
               + [(row, f'cel {_column_letter(col)}{row}') for row, col in adjustments.cells])
    for row, what in sorted(targets):
        if not header_row + 2 <= row <= end:
            raise _misfit(f"rij {row} ({what}) ligt niet in de tabel op blad '{sheet.name}' "
                          f"(kopregel in rij {header_row + 1}, laatste rij {end}).")
    for row, col in sorted(adjustments.cells):
        if row in adjustments.ignored_rows:
            raise _misfit(f"cel {_column_letter(col)}{row} ligt in rij {row}, die niet meetelt.")


def _forced_material_column(header: Sequence[object], col: int, period_cols: Set[int],
                            sheet: Sheet, min_col: int, header_row: int) -> _Column:
    if col < min_col:
        # Left of an '@' anchor: the codes there belong to no row of this table.
        raise _misfit(f"kolom {_column_letter(col)} is als materiaalkolom gekozen, maar ligt links "
                      f"van de tabel op blad '{sheet.name}' (kopregel in rij {header_row + 1}).")
    if col in period_cols:
        raise _misfit(f"kolom {_column_letter(col)} is als materiaalkolom gekozen, maar is ook "
                      f"een maandkolom op blad '{sheet.name}'.")
    return _Column(col=col, header=_text(_cell(header, col)), codes={}, shaped=0)


def _adjusted_body(sheet: Sheet, header_row: int, end: int, adjustments
                   ) -> List[List[object]]:
    """The rows under the header with the planner's cells filled in.

    A copy: the sheet itself stays as it was in the file (and is shown so).
    Ignored rows stay: they are evidence of where the table ends and which
    column names the materials (_scan_body skips them).
    """
    body = [list(row) for row in sheet.rows[header_row + 1:end]]
    for (row, col), value in adjustments.cells.items():
        line = body[row - header_row - 2]
        if len(line) <= col:
            line.extend([None] * (col + 1 - len(line)))
        line[col] = value
    return body


def _mark_adjusted(scan: _Scan, adjustments, period_columns: List[Tuple[int, str]],
                   header_row: int) -> None:
    """Record the planner's rows and cells in the reading, and refuse what has no effect."""
    for row in sorted(adjustments.read_rows):
        if scan.roles.get(row - 1) != 'material':
            raise _misfit(f"rij {row} is als materiaal {adjustments.read_rows[row]} aangewezen, "
                          f"maar de rij is leeg of ligt buiten de tabel.")
    cells_of = {r.excel_row: cells for r, cells in zip(scan.rows, scan.row_cells)}
    month_of = dict(period_columns)
    adjusted = set()
    for (row, col) in sorted(adjustments.cells):
        role = scan.roles.get(row - 1)
        if role in ('other_header', 'header_repeat'):
            raise _misfit(f"cel {_column_letter(col)}{row} ligt in rij {row}, een kopregel in het "
                          f"bestand: een aangepaste cel maakt er geen materiaalregel van.")
        if role != 'material':
            raise _misfit(f"cel {_column_letter(col)}{row} ligt in rij {row}, die geen "
                          f"materiaalregel is; geef de rij eerst een materiaal of laat de cel staan.")
        # Per row the last column of a month with a number counts: a cell left
        # of such a column would be marked as adjusted and change nothing.
        later = [c for c, k in period_columns
                 if k == month_of.get(col) and c > col and c in cells_of.get(row, {})]
        if later:
            raise _misfit(f"cel {_column_letter(col)}{row} telt niet mee: {month_of[col]} staat in "
                          f"kolom {_column_letter(later[-1])} nog eens, met een getal. Laat een van "
                          f"de twee kolommen niet lezen, of pas die cel aan.")
        scan.marks[(row - 1, col)] = 'adjusted'
        adjusted.add((row - 1, col))
    # A cell the planner left empty on purpose is no blank to explain.
    scan.blank_cells = [cell for cell in scan.blank_cells if cell not in adjusted]


def _check_named_columns(adjustments, header: Sequence[object], body, sheet: Sheet) -> None:
    """A column the planner names (material, month, not to be read) must hold something
    in the table as the file has it: the planner's own cells are no evidence of a column."""
    def empty(col):
        return _cell(header, col) is None and all(_cell(row, col) is None for row in body)

    if adjustments.material_column is not None and empty(adjustments.material_column):
        raise _misfit(f"kolom {_column_letter(adjustments.material_column)} is als materiaalkolom "
                      f"gekozen, maar is leeg op blad '{sheet.name}'.")
    for col, month in sorted(adjustments.column_months.items()):
        if empty(col):
            what = f"als maand {month} gekozen" if month is not None else "op 'niet lezen' gezet"
            raise _misfit(f"kolom {_column_letter(col)} is {what}, maar is leeg op blad "
                          f"'{sheet.name}'.")


def _check_named_rows_are_no_headers(adjustments, sheet: Sheet, min_col: int) -> None:
    """A row named a material must not be a header in the file itself: cell corrections
    that turn its month labels into numbers do not make it a material row."""
    for row in sorted(adjustments.read_rows):
        original = sheet.rows[row - 1] if row - 1 < len(sheet.rows) else []
        if not any(value is not None for value in original):
            raise _misfit(f"rij {row} is als materiaal {adjustments.read_rows[row]} aangewezen, "
                          f"maar is leeg in het bestand.")
        titled = any(_is_material_title(' '.join(_text(v).casefold().split())) for v in original)
        if _header_cells(original, min_col) or (titled and not _holds_number(original, min_col)):
            raise _misfit(f"rij {row} is in het bestand een kopregel (maanden of de titel van de "
                          f"materiaalkolom) en kan geen materiaal {adjustments.read_rows[row]} zijn, "
                          f"ook niet met aangepaste cellen.")


def _check_combined(rows: Sequence[ForecastRow], codes: Set[str]) -> None:
    """Summing a material that stands on one row only is an answer to no question."""
    for code in sorted(codes):
        found = [row.excel_row for row in rows if row.code == code]
        if len(found) < 2:
            where = f'staat alleen in rij {found[0]}' if found else 'staat niet in de tabel'
            raise _misfit(f"materiaal {code} zou worden opgeteld, maar {where}.")


def _read_table(sheet: Sheet, header_row: int, min_col: int, notes: Sequence[str],
                formula_cells: Optional[Callable[[str], Set[Tuple[int, int]]]],
                stop_row: Optional[int] = None, adjustments=None) -> ForecastTable:
    """Read the rows under `header_row` (up to `stop_row`, else to the end).

    `adjustments` (modules/forecast_adjustments.Adjustments) are the planner's
    answers for this file: the month of a column, the material column, rows
    that do not count or that hold a given material, summed materials and
    volume cells. They are applied here, on a copy; one that does not fit the
    table refuses the file.

    Raises ForecastLayoutError when there is no material column, no material
    row, or not a single volume.
    """
    header = sheet.rows[header_row]
    if adjustments and adjustments.last_row is not None and adjustments.last_row > len(sheet.rows):
        raise _misfit(f"de tabel stopt na rij {adjustments.last_row}, maar blad '{sheet.name}' "
                      f"heeft {len(sheet.rows)} rijen.")
    end = len(sheet.rows) if stop_row is None else min(stop_row, len(sheet.rows))
    if adjustments:
        period_columns = _adjusted_period_columns(header, min_col, adjustments, sheet, header_row)
        _check_row_targets(adjustments, header_row, end, sheet)
        _check_named_rows_are_no_headers(adjustments, sheet, min_col)
        body = _adjusted_body(sheet, header_row, end, adjustments)
        forced = {row - 1: code for row, code in adjustments.read_rows.items()}
        ignored = {row - 1 for row in adjustments.ignored_rows}
        _check_named_columns(adjustments, header, sheet.rows[header_row + 1:end], sheet)
    else:
        period_columns = _period_cells(header, min_col)
        body = sheet.rows[header_row + 1:end]
        forced, ignored = {}, set()
    period_cols = {c for c, _k in period_columns}
    if adjustments and adjustments.material_column is not None:
        material = _forced_material_column(header, adjustments.material_column, period_cols, sheet,
                                           min_col, header_row)
    elif adjustments:
        # Judged on the months the header shows itself, less the columns the
        # planner said not to read: a column the planner gave a month stays a
        # candidate, so that naming the material column a month is caught below.
        dropped = {col for col, month in adjustments.column_months.items() if month is None}
        shown = [(c, k) for c, k in _period_cells(header, min_col) if c not in dropped]
        try:
            material = _material_column(sheet, header_row, header, body, min_col, shown)
        except ForecastLayoutError:
            # A column titled as the material column holds no codes, and the
            # planner named the material of rows himself: that column it is.
            titled = [c for c, v in enumerate(header) if c >= min_col and c not in period_cols
                      and _is_material_title(' '.join(_text(v).casefold().split()))]
            if not adjustments.read_rows or len(titled) != 1:
                raise
            material = _forced_material_column(header, titled[0], period_cols, sheet, min_col,
                                               header_row)
    else:
        material = _material_column(sheet, header_row, header, body, min_col, period_columns)
    if adjustments:
        for col, month in adjustments.column_months.items():
            if month is not None and col == material.col:
                raise _misfit(f"kolom {_column_letter(col)} is de materiaalkolom en kan geen "
                              f"maand {month} zijn.")
        for row, col in sorted(adjustments.cells):
            if col not in period_cols:
                raise _misfit(f"cel {_column_letter(col)}{row} ligt niet in een maandkolom.")
    described = f"blad '{sheet.name}', kolom '{material.name}'"
    scan = _scan_body(body, header_row + 1, min_col, period_columns, material.col,
                      ' '.join(material.header.casefold().split()), forced=forced, ignored=ignored,
                      original=sheet.rows[header_row + 1:end] if adjustments else None)
    if adjustments:
        _mark_adjusted(scan, adjustments, period_columns, header_row)

    if not scan.rows:
        raise ForecastLayoutError(
            f"Forecast niet ingelezen. Op {described} staat geen enkele materiaalregel onder de "
            f"kopregel (rij {header_row + 1}).")

    # A formula that was never calculated reads as blank. Looked up only when
    # there are blanks to explain, because it costs a second pass over the file.
    uncached: List[Tuple[int, int]] = []
    if scan.blank_cells and formula_cells is not None:
        formulas = formula_cells(sheet.name)
        uncached = [cell for cell in scan.blank_cells if cell in formulas]
    for cell in uncached:
        scan.marks[cell] = 'uncached'
    scan.roles[header_row] = 'header'

    if not any(scan.row_cells):
        reason = ''
        if uncached:
            reason = (" De cellen bevatten formules zonder opgeslagen uitkomst: open het bestand "
                      "in Excel en sla het opnieuw op.")
        elif scan.unreadable:
            _row, _key, raw = scan.unreadable[0]
            reason = f" De cellen bevatten geen getallen (bijvoorbeeld {str(raw)!r} in rij {_row})."
        raise ForecastLayoutError(
            f"Forecast niet ingelezen. Op {described} staat onder de maandkolommen geen enkel "
            f"volume.{reason}")

    rows = scan.rows
    combined_rows: Dict[int, int] = {}
    if adjustments and adjustments.combined:
        _check_combined(rows, adjustments.combined)
        first: Dict[str, int] = {}
        for row in rows:
            if row.code in adjustments.combined:
                into = first.setdefault(row.code, row.excel_row)
                if into != row.excel_row:
                    combined_rows[row.excel_row] = into
                    scan.roles[row.excel_row - 1] = 'combined'
        rows = _combine_rows(rows, adjustments.combined)
    blocking, duplicate_warnings = _duplicate_findings(rows)
    # After summing: two volumes of 1e308 are each a number, their sum is not.
    huge = [(row.excel_row, key, value) for row in rows for key, value in row.values.items()
            if not abs(value) <= MAX_VOLUME]
    if huge:
        excel_row, key, value = huge[0]
        blocking.append(Blocking(
            problem=(f"{len(huge)} volume(s) in de forecast zijn groter dan 10^15, wat geen forecast is "
                     f"(bijvoorbeeld rij {excel_row}, {key}: {value:.3g})."),
            loaded_as="Ze zijn zo gelezen.",
            fix="Zet het juiste volume in het bestand, of pas de cel aan in de controle."))
    if scan.other_header_row is not None and scan.rows_under_other_header:
        blocking.append(Blocking(
            problem=(f"Op blad '{sheet.name}' staat in rij {scan.other_header_row} opnieuw een rij "
                     f"met maandkoppen, anders dan de kopregel in rij {header_row + 1} (een tweede "
                     f"tabel?)."),
            loaded_as=(f"De {scan.rows_under_other_header} regel(s) vanaf die rij zijn gelezen met "
                       f"de maanden van de kopregel in rij {header_row + 1}."),
            fix="Laat één forecasttabel op het blad staan."))
    unlabelled_totals, unlabelled_warnings = _unlabelled_findings(scan, period_columns, material.name)
    warnings = (list(notes) + duplicate_warnings + unlabelled_warnings
                + _cell_findings(scan, uncached)
                + _month_findings(sheet, header, period_columns, material.col, scan.rows)
                + _structure_findings(sheet, header,
                                      [[] if header_row + 1 + i in ignored else row
                                       for i, row in enumerate(body)],
                                      min_col, period_columns, material.col, scan.rows))
    return ForecastTable(sheet=sheet.name, header_row=header_row + 1, material_header=material.name,
                         material_column=material.col, period_columns=period_columns,
                         rows=rows, warnings=warnings, blocking=blocking,
                         totals_skipped=len(scan.totals_labels) + unlabelled_totals,
                         totals_labels=scan.totals_labels,
                         unreadable_cells=len(scan.unreadable) + len(uncached),
                         row_roles={r + 1: role for r, role in sorted(scan.roles.items())},
                         cell_marks={(r + 1, c): mark for (r, c), mark in sorted(scan.marks.items())},
                         combined_rows=combined_rows)


def _missing_months(keys: Sequence[str]) -> List[str]:
    if not keys:
        return []
    index = sorted(int(k[:4]) * 12 + int(k[5:7]) - 1 for k in keys)
    present = set(index)
    return [f'{i // 12:04d}-{i % 12 + 1:02d}' for i in range(index[0], index[-1] + 1)
            if i not in present]


def _plants(header, body, min_col, period_cols, material_col) -> List[str]:
    names: Dict[str, str] = {}
    for col, cell in enumerate(header):
        if col < min_col or col in period_cols or col == material_col:
            continue
        if _normalised(cell) not in _PLANT_HEADERS:
            continue
        for row in body:
            text = _text(_cell(row, col))
            if text and not _is_total(text):
                names.setdefault(text.casefold(), text)
    return list(names.values())


# ---------------------------------------------------------------------------
# Locating the header on a sheet
# ---------------------------------------------------------------------------

def _marked_header(sheet: Sheet) -> Tuple[Optional[Tuple[int, int]], List[str]]:
    """((header row, first column) or None, notes) by the previous reader's own rules.

    The row below an '@' anchor; else the first row that holds a 'Plant Name'
    cell, else a 'Product Number Name' cell. None when those rules point at no
    row with month cells.
    """
    rows = sheet.rows
    notes: List[str] = []
    for r, row in enumerate(rows):
        anchor_col = next((c for c, v in enumerate(row)
                           if isinstance(v, str) and v.strip() == '@'), None)
        if anchor_col is None:
            continue
        if r + 1 < len(rows) and _period_cells(rows[r + 1], anchor_col):
            return (r + 1, anchor_col), notes
        notes.append(
            f"Het '@'-anker in cel {_column_letter(anchor_col)}{r + 1} van het forecastbestand "
            f"staat niet boven een rij met maandkoppen en is genegeerd.")
        break
    for marker in ('plant name', 'product number name'):
        marked = next((r for r, row in enumerate(rows)
                       if any(_normalised(v) == marker for v in row)), None)
        if marked is not None:
            if _period_cells(rows[marked]):
                return (marked, 0), notes
            break   # the previous reader looked no further either
    return None, notes


def _candidate_headers(rows: Sequence[Sequence[object]], stop: Optional[int] = None) -> List[int]:
    """The rows (above `stop`) that read as a header on their own (_header_cells)."""
    return [r for r, row in enumerate(rows[:stop]) if _header_cells(row)]


def _tables_above(sheet: Sheet, stop: int,
                  formula_cells: Optional[Callable[[str], Set[Tuple[int, int]]]]) -> List[int]:
    """The header rows of tables above row `stop` that can be read on their own.

    A row of months with nothing under it (a title block, an overview) is no
    table: only a header with material rows and volumes under it counts.
    """
    candidates = _candidate_headers(sheet.rows, stop)
    found = []
    for index, header_row in enumerate(candidates):
        end = candidates[index + 1] if index + 1 < len(candidates) else stop
        try:
            _read_table(sheet, header_row, 0, [], formula_cells, stop_row=end)
        except ForecastLayoutError:
            continue
        found.append(header_row)
    return found


def _read_sheet(sheet: Sheet,
                formula_cells: Optional[Callable[[str], Set[Tuple[int, int]]]],
                adjustments=None) -> Optional[ForecastTable]:
    """The forecast table on this sheet; None when the sheet has no month header.

    Raises ForecastLayoutError when the sheet has a month header but no table
    can be read under it with certainty. With `adjustments` that name the
    header row, that row is the header and nothing is searched; `last_row`
    ends the table there.
    """
    last = adjustments.last_row if adjustments else None
    marked, notes = _marked_header(sheet)
    if adjustments and adjustments.header_row is not None:
        header_row = adjustments.header_row - 1
        if header_row >= len(sheet.rows):
            raise _misfit(f"de kopregel (rij {adjustments.header_row}) ligt onder de laatste rij "
                          f"van blad '{sheet.name}' (rij {len(sheet.rows)}).")
        if last is not None and last <= adjustments.header_row:
            raise _misfit(f"de tabel stopt na rij {last}, boven of op de kopregel "
                          f"(rij {adjustments.header_row}).")
        # Confirming the header an '@' anchor marks keeps the anchor's left
        # boundary: columns left of it were never part of the table.
        min_col = marked[1] if marked is not None and marked[0] == header_row else 0
        return _read_table(sheet, header_row, min_col, [], formula_cells, stop_row=last,
                           adjustments=adjustments)
    if marked is not None:
        if last is not None and last <= marked[0] + 1:
            raise _misfit(f"de tabel stopt na rij {last}, boven of op de kopregel "
                          f"(rij {marked[0] + 1}).")
        table = _read_table(sheet, marked[0], marked[1], notes, formula_cells, stop_row=last,
                            adjustments=adjustments)
        above = _tables_above(sheet, marked[0], formula_cells)
        if above:
            # Read as before (an existing session keeps restoring), but no
            # basis for a new one: the rows above the marker were never read.
            table.blocking.append(Blocking(
                problem=(f"Op blad '{sheet.name}' staat boven de kopregel in rij {marked[0] + 1} "
                         f"nog een tabel met maandkolommen (kopregel in rij "
                         f"{_listed(r + 1 for r in above)})."),
                loaded_as=(f"Alleen de tabel vanaf rij {marked[0] + 1} is gelezen; de regels "
                           f"erboven niet."),
                fix="Laat één forecasttabel op het blad staan."))
        return table

    # No marker: every row with enough month cells is a candidate header. Each
    # is judged with the rows down to the next candidate, so a row of months
    # above the real header (an overview, a title block) has nothing under it.
    candidates = _candidate_headers(sheet.rows, last)
    if not candidates:
        return None
    # A row that holds a '<code> - <name>' cell is a material row whose volume
    # cells hold month texts, unless it is the only row of months there is.
    without_material = [r for r in candidates
                        if not any(_is_shaped(_text(v)) for v in sheet.rows[r])]
    candidates = without_material or candidates
    complete: List[Tuple[int, ForecastTable]] = []
    errors: List[ForecastLayoutError] = []
    # Each candidate is judged with the planner's answers about the columns
    # (which one names the materials, which month a column holds) and those
    # about the rows and cells under it: a repaired cell can be the only
    # volume a table has. Answers about rows of another candidate, and the
    # sums, belong to the table that is finally read.
    for index, header_row in enumerate(candidates):
        stop = candidates[index + 1] if index + 1 < len(candidates) else last
        end = len(sheet.rows) if stop is None else min(stop, len(sheet.rows))
        probe = adjustments.for_rows(header_row + 2, end) if adjustments else None
        try:
            complete.append((header_row, _read_table(sheet, header_row, 0, notes, formula_cells,
                                                     stop_row=stop, adjustments=probe)))
        except ForecastLayoutError as exc:
            errors.append(exc)
    if not complete:
        raise errors[-1]
    # A repeat of the header has the same months in the same columns and the
    # same material column. Anything else is a second table.
    if len({(tuple(table.period_columns), table.material_column) for _r, table in complete}) > 1:
        raise ForecastLayoutError(
            f"Forecast niet ingelezen. Blad '{sheet.name}' bevat meer dan één tabel met "
            f"maandkolommen (kopregels in rij {_listed(r + 1 for r, _t in complete)}). Laat één "
            f"forecasttabel op het blad staan.")
    return _read_table(sheet, complete[0][0], 0, notes, formula_cells, stop_row=last,
                       adjustments=adjustments)


# ---------------------------------------------------------------------------
# Choosing the sheet
# ---------------------------------------------------------------------------

def read_forecast_table(sheets: Sequence[Sheet],
                        formula_cells: Optional[Callable[[str], Set[Tuple[int, int]]]] = None,
                        sheet: Optional[str] = None, adjustments=None) -> ForecastTable:
    """Find and read the forecast table in a workbook.

    The sheet named 'Blad1' is the forecast when it holds one. Another sheet is
    read only when 'Blad1' is absent or empty and exactly one sheet qualifies.
    `formula_cells(sheet)` returns the (row, column) positions holding a formula.

    `sheet` is the planner's own choice, made when the workbook was uploaded:
    that sheet is read and no other, whatever the others are called or hold.
    The name must match exactly; a choice is never guessed at.

    `adjustments` (modules/forecast_adjustments.Adjustments) are the planner's
    answers for this file. They were made on one sheet and are applied to that
    sheet only: it is read as if chosen. A sheet choice that names another
    sheet contradicts them and refuses the file.
    """
    if adjustments:
        target = adjustments.sheet if adjustments.sheet is not None else sheet
        if sheet is not None and target != sheet:
            raise _misfit(f"de aanpassingen zijn gemaakt op blad '{target}', maar gekozen is blad "
                          f"'{sheet}'.")
        if target is None:
            raise _misfit("bij de aanpassingen staat niet op welk blad ze gemaakt zijn.")
        return _read_chosen_sheet(sheets, target, formula_cells, adjustments)
    if sheet is not None:
        return _read_chosen_sheet(sheets, sheet, formula_cells)

    outcomes: Dict[str, object] = {}     # sheet name -> ForecastTable | ForecastLayoutError | None

    def outcome(sheet: Sheet):
        if sheet.name not in outcomes:
            try:
                outcomes[sheet.name] = _read_sheet(sheet, formula_cells)
            except ForecastLayoutError as exc:
                outcomes[sheet.name] = exc
        return outcomes[sheet.name]

    expected = next((s for s in sheets
                     if s.name.strip().casefold() == EXPECTED_SHEET.casefold()), None)
    others = [s for s in sheets if s is not expected]
    if expected is not None:
        result = outcome(expected)
        if isinstance(result, ForecastLayoutError):
            raise result
        if result is not None:
            return _note_hidden(result, expected)
        if any(expected.rows):
            elsewhere = [s.name for s in others if isinstance(outcome(s), ForecastTable)]
            hint = (f" Blad {_quoted(elsewhere)} bevat wel een forecasttabel: hernoem dat blad "
                    f"naar '{EXPECTED_SHEET}' als het de juiste is.") if elsewhere else ''
            raise ForecastLayoutError(
                f"Forecast niet ingelezen. Blad '{expected.name}' bevat geen kopregel met maanden "
                f"(verwacht koppen zoals 2025/M10).{hint}")

    with_header = [s for s in others if outcome(s) is not None]
    readable = [s for s in with_header if isinstance(outcome(s), ForecastTable)]
    if len(readable) > 1:
        raise ForecastLayoutError(
            f"Forecast niet ingelezen. Meer dan één blad bevat een forecasttabel "
            f"({_quoted(s.name for s in readable)}) en geen ervan heet '{EXPECTED_SHEET}'. "
            f"Hernoem het juiste blad naar '{EXPECTED_SHEET}'.")
    if readable:
        return _note_hidden(outcome(readable[0]), readable[0])
    if with_header:
        raise outcome(with_header[0])
    viewed = _quoted([s.name for s in sheets], 6) if sheets else 'geen'
    raise ForecastLayoutError(
        f"Forecast niet ingelezen. Geen kopregel met maanden gevonden (bekeken blad(en): "
        f"{viewed}). Verwacht koppen zoals 2025/M10 en een kolom '{EXPECTED_MATERIAL_HEADER}' "
        f"met '<materiaalnummer> - <naam>'.")


def _note_hidden(table: ForecastTable, sheet: Sheet) -> ForecastTable:
    if sheet.hidden:
        table.warnings.insert(0, f"De forecast is van het verborgen blad '{table.sheet}' gelezen.")
    return table


def _read_chosen_sheet(sheets: Sequence[Sheet], name: str,
                       formula_cells: Optional[Callable[[str], Set[Tuple[int, int]]]],
                       adjustments=None) -> ForecastTable:
    """Read the table from the sheet the planner chose, and from no other."""
    chosen = next((s for s in sheets if s.name == name), None)
    if chosen is None:
        present = _quoted([s.name for s in sheets], 6) if sheets else 'geen'
        raise ForecastLayoutError(
            f"Forecast niet ingelezen. Het gekozen blad '{name}' staat niet in het "
            f"forecastbestand (bladen: {present}). Kies het blad opnieuw.")
    table = _read_sheet(chosen, formula_cells, adjustments)     # raises its own diagnosis
    if table is None:
        raise ForecastLayoutError(
            f"Forecast niet ingelezen. Het gekozen blad '{chosen.name}' bevat geen kopregel met "
            f"maanden (verwacht koppen zoals 2025/M10).")
    return _note_hidden(table, chosen)


def sheet_options(sheets: Sequence[Sheet],
                  formula_cells: Optional[Callable[[str], Set[Tuple[int, int]]]] = None
                  ) -> List[dict]:
    """What every sheet of the workbook holds, for the planner to choose from.

    One entry per sheet, in workbook order: `table` says whether a forecast
    table can be read from it (then with its size and months), `problem` holds
    the diagnosis of a sheet that has month headers but no readable table. A
    sheet without month headers has neither.
    """
    options = []
    for sheet in sheets:
        entry = {'name': sheet.name, 'hidden': sheet.hidden, 'table': False, 'problem': ''}
        try:
            table = _read_sheet(sheet, formula_cells)
        except ForecastLayoutError as exc:
            table = None
            entry['problem'] = str(exc)
        if table is not None:
            periods = table.periods
            entry.update(table=True, materials=len({row.code for row in table.rows}),
                         months=len(periods), first_period=min(periods), last_period=max(periods))
        options.append(entry)
    return options


def label_name(label: str) -> str:
    """The name in a '<code> - <name>' label; '' when the label is a code only."""
    match = _SEPARATOR_RE.search(label)
    return label[match.end():].strip() if match else ''


def summary_text(summary: dict) -> str:
    """One line for the planner: what was read, from where, and what is not planned."""
    def amount(value: float) -> str:
        return f'{value:,.0f}'.replace(',', '.')

    if not summary.get('materials') or not summary.get('months'):
        return 'Forecast: niets ingelezen.'
    materials, months = summary['materials'], summary['months']
    where = f"blad '{summary['sheet']}', kolom '{summary['material_column']}'"
    text = (f"Forecast: {materials} materia{'al' if materials == 1 else 'len'}, "
            f"{months} maand{'' if months == 1 else 'en'} "
            f"({summary['first_period']} t/m {summary['last_period']}), som van alle volumes "
            f"{amount(summary['volume_total'])} ({where}).")
    dropped = []
    if summary.get('unknown'):
        dropped.append(f"{summary['unknown']} niet in de masterdata")
    if summary.get('inactive'):
        dropped.append(f"{summary['inactive']} inactief")
    if dropped:
        text += (f" Niet gepland: {' en '.join(dropped)} (samen volume "
                 f"{amount(summary['volume_unplanned'])}).")
    without = summary.get('planned', 0) - summary.get('with_volume', 0)
    if without:
        text += f" Geplande materialen zonder enig volume: {without}."
    if summary.get('totals_skipped'):
        text += f" Totaalregels overgeslagen: {summary['totals_skipped']}."
    return text


# ---------------------------------------------------------------------------
# File access
# ---------------------------------------------------------------------------

def load_sheets(path) -> List[Sheet]:
    """Read every worksheet of an .xlsx/.xlsm into a Sheet.

    openpyxl is read directly instead of through pandas: pandas turns an Excel
    error value into a blank, and blank is what a missing volume looks like.
    """
    import openpyxl
    from openpyxl.utils import column_index_from_string

    workbook = openpyxl.load_workbook(path, data_only=True)
    sheets = []
    for ws in workbook.worksheets:
        # ws._cells holds only the cells the file contains. The public
        # iterators build a cell for every position of the sheet's bounding
        # box, which a single stray value in row 1 000 000 makes enormous.
        filled: Dict[int, Dict[int, object]] = {}
        truncated = False
        for (row, col), cell in ws._cells.items():
            value = cell.value
            if value is None:
                continue
            if row > MAX_ROWS or col > MAX_COLS:
                truncated = True
                continue
            if cell.data_type == 'e':
                value = CellError(str(value))
            filled.setdefault(row - 1, {})[col - 1] = value
        rows: List[List[object]] = [[] for _ in range(max(filled) + 1)] if filled else []
        for r, cells in filled.items():
            line: List[object] = [None] * (max(cells) + 1)
            for c, value in cells.items():
                line[c] = value
            rows[r] = line
        hidden_rows = {index - 1 for index, dim in ws.row_dimensions.items() if dim.hidden}
        hidden_cols: Set[int] = set()
        for dim in ws.column_dimensions.values():
            if not dim.hidden:
                continue
            first = dim.min or column_index_from_string(dim.index)
            last = min(dim.max or first, MAX_COLS)
            hidden_cols.update(range(first - 1, last))
        sheets.append(Sheet(name=ws.title, rows=rows, hidden=ws.sheet_state != 'visible',
                            hidden_rows=hidden_rows, hidden_cols=hidden_cols, truncated=truncated))
    return sheets


def _formula_lookup(path) -> Callable[[str], Set[Tuple[int, int]]]:
    """formula_cells(sheet) for a workbook, loaded on first use and at most once."""
    cache: Dict[str, Set[Tuple[int, int]]] = {}
    loaded = []

    def formula_cells(sheet_name: str) -> Set[Tuple[int, int]]:
        if not loaded:
            loaded.append(True)
            try:
                import openpyxl
                workbook = openpyxl.load_workbook(path, data_only=False)
                for ws in workbook.worksheets:
                    cache[ws.title] = {(row - 1, col - 1) for (row, col), cell in ws._cells.items()
                                       if cell.data_type == 'f'}
            except Exception:
                # Explaining a blank is a courtesy; it must not fail the load.
                cache.clear()
        return cache.get(sheet_name, set())

    return formula_cells


def _check_bound_file(path, adjustments) -> None:
    """Adjustments made on one file are never applied to another."""
    if not adjustments or not adjustments.file_sha256:
        return
    import hashlib
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    if digest.hexdigest() != adjustments.file_sha256:
        import os
        raise ForecastLayoutError(
            f"Forecast niet ingelezen. De aanpassingen horen bij een ander forecastbestand dan "
            f"'{os.path.basename(str(path))}'. Verwijder de aanpassingen, of kies het bestand "
            f"waarop ze gemaakt zijn.")


def read_forecast_workbook(path, sheet: Optional[str] = None, adjustments=None) -> ForecastTable:
    """Read the forecast table from a workbook on disk (`sheet`, `adjustments`: see
    read_forecast_table). Adjustments bound to another file refuse it."""
    _check_bound_file(path, adjustments)
    return read_forecast_table(load_sheets(path), _formula_lookup(path), sheet=sheet,
                               adjustments=adjustments)


def forecast_workbook_sheets(path) -> List[dict]:
    """sheet_options for a workbook on disk."""
    return sheet_options(load_sheets(path), _formula_lookup(path))


def forecast_workbook_view(path, sheet: Optional[str] = None, adjustments=None
                           ) -> Tuple[List[Sheet], List[dict], Optional[ForecastTable]]:
    """What the upload check shows of a forecast workbook, from one reading of the file.

    (sheets, sheet_options, table): every sheet as it is (never with the
    adjustments filled in: the page shows those over the file), what each
    holds, and the table the reader takes from the workbook (`sheet`,
    `adjustments`: see read_forecast_table). The table is None when the reader
    refuses the workbook; the diagnosis is the loader's to give.
    """
    sheets = load_sheets(path)
    formula_cells = _formula_lookup(path)
    options = sheet_options(sheets, formula_cells)
    try:
        _check_bound_file(path, adjustments)
        table = read_forecast_table(sheets, formula_cells, sheet=sheet, adjustments=adjustments)
    except ForecastLayoutError:
        table = None
    return sheets, options, table
