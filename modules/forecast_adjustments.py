"""What the planner adjusted in the reading of a forecast file (docs/wizard-aanpassingen.md).

The forecast file itself is never changed: it stays in the folder of its
upload as it was sent. An adjustment is an explicit instruction on top of it,
made in the upload check: which row is the header, which column names the
materials, where the table ends, which month a column holds, which rows count,
what a row's material is, which duplicate rows are summed, and what a volume
cell should hold. The instructions travel with the session's file paths
(`extract_files[ADJUSTMENTS_KEY]`), so every reading of the file, at the check,
the commit, every rebuild and after a restart, applies the same ones.

This module only validates and normalises. It does not read the file: the
reader (modules/forecast_table.py) applies the instructions and refuses those
that do not fit the file.

Payload, as stored and as the page sends it:

    {"version": 1, "sheet": "Blad1", "file_sha256": "...",
     "items": [{"kind": "cell", "row": 23, "col": 14, "value": 1234.5,
                "reason": "...", "by": "J. Planner", "at": "2026-11-21T18:00:00"}, ...]}

Rows are Excel row numbers (1-based), columns are 0-based like the rest of the
reader. Items are applied in order; a later item on the same target replaces
an earlier one, so the effective set never holds two answers to one question.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from modules.forecast_table import MAX_VOLUME

ADJUSTMENTS_KEY = 'forecast_adjustments'
VERSION = 1

KINDS = ('header_row', 'material_column', 'last_row', 'column_month', 'ignore_row',
         'read_row', 'combine', 'cell')

# Bounds that no real forecast comes near, so that a request cannot make the
# server do unbounded work or store a novel.
MAX_ITEMS = 5000
MAX_ROW = 100_000          # the reader's MAX_ROWS
MAX_COL = 2_000            # the reader's MAX_COLS
MAX_CODE = 64
MAX_REASON = 500
MAX_NAME = 100
MAX_TEXT = 40

# ASCII digits only: \d also takes '２０２６-０１', which int() reads as 2026-01
# while the month would be stored as typed, a key no plan month equals.
_MONTH = re.compile(r'([0-9]{4})-([0-9]{2})')
_SHA = re.compile(r'[0-9a-f]{64}')

_FIELDS = {
    'header_row': {'row'},
    'material_column': {'col'},
    'last_row': {'row'},
    'column_month': {'col', 'month'},
    'ignore_row': {'row'},
    'read_row': {'row', 'code'},
    'combine': {'code'},
    'cell': {'row', 'col', 'value', 'reason'},
}
# 'text' is the line the check shows for an item: sent back, it is ignored (never stored).
_AUDIT = {'kind', 'by', 'at', 'reason', 'text'}


def dutch_number(value: float) -> str:
    """A volume as the planner reads it: 1234.5 -> '1.234,5' (at most six decimals)."""
    text = f'{value:,.6f}'.rstrip('0').rstrip('.')
    return text.replace(',', '_').replace('.', ',').replace('_', '.')


class AdjustmentError(ValueError):
    """An adjustment payload that is not well-formed. The message is user-facing Dutch."""


@dataclass(frozen=True)
class Adjustment:
    kind: str
    row: Optional[int] = None
    col: Optional[int] = None
    month: Optional[str] = None      # column_month: 'YYYY-MM', or None = do not read the column
    code: Optional[str] = None
    value: Optional[float] = None    # cell: the volume, or None = empty
    reason: str = ''
    by: str = ''
    at: str = ''

    @property
    def target(self) -> Tuple:
        """What the item answers; a later item with the same target replaces this one."""
        if self.kind in ('header_row', 'material_column', 'last_row'):
            return (self.kind,)
        if self.kind == 'column_month':
            return (self.kind, self.col)
        if self.kind in ('ignore_row', 'read_row'):
            return ('row', self.row)          # a row is either ignored or read as a material
        if self.kind == 'combine':
            return (self.kind, self.code)
        return (self.kind, self.row, self.col)

    def to_dict(self) -> dict:
        out = {'kind': self.kind}
        for name in sorted(_FIELDS[self.kind]):
            out[name] = getattr(self, name)
        if self.reason and 'reason' not in out:
            out['reason'] = self.reason
        if self.by:
            out['by'] = self.by
        if self.at:
            out['at'] = self.at
        return out

    def describe(self) -> str:
        """One line for the planner, naming what this item does."""
        from modules.forecast_table import _column_letter   # one notation for columns
        if self.kind == 'header_row':
            return f'kopregel in rij {self.row}'
        if self.kind == 'material_column':
            return f'materiaalkolom {_column_letter(self.col)}'
        if self.kind == 'last_row':
            return f'tabel stopt na rij {self.row}'
        if self.kind == 'column_month':
            what = self.month if self.month else 'niet lezen'
            return f'kolom {_column_letter(self.col)}: {what}'
        if self.kind == 'ignore_row':
            return f'rij {self.row} telt niet mee'
        if self.kind == 'read_row':
            return f'rij {self.row} gelezen als materiaal {self.code}'
        if self.kind == 'combine':
            return f'materiaal {self.code}: regels opgeteld'
        shown = 'leeg' if self.value is None else dutch_number(self.value)
        return f'cel {_column_letter(self.col)}{self.row}: {shown}'


@dataclass
class Adjustments:
    """The effective adjustments for one forecast file."""
    sheet: Optional[str] = None
    file_sha256: Optional[str] = None
    items: List[Adjustment] = field(default_factory=list)

    # --- views on the effective items -----------------------------------------
    def _one(self, kind: str) -> Optional[Adjustment]:
        return next((item for item in self.items if item.kind == kind), None)

    @property
    def header_row(self) -> Optional[int]:
        item = self._one('header_row')
        return item.row if item else None

    @property
    def material_column(self) -> Optional[int]:
        item = self._one('material_column')
        return item.col if item else None

    @property
    def last_row(self) -> Optional[int]:
        item = self._one('last_row')
        return item.row if item else None

    @property
    def column_months(self) -> Dict[int, Optional[str]]:
        return {item.col: item.month for item in self.items if item.kind == 'column_month'}

    @property
    def ignored_rows(self) -> Set[int]:
        return {item.row for item in self.items if item.kind == 'ignore_row'}

    @property
    def read_rows(self) -> Dict[int, str]:
        return {item.row: item.code for item in self.items if item.kind == 'read_row'}

    @property
    def combined(self) -> Set[str]:
        return {item.code for item in self.items if item.kind == 'combine'}

    @property
    def cells(self) -> Dict[Tuple[int, int], Optional[float]]:
        return {(item.row, item.col): item.value for item in self.items if item.kind == 'cell'}

    def __bool__(self) -> bool:
        return bool(self.items)

    def for_rows(self, first: int, last: int) -> 'Adjustments':
        """What a candidate header with the rows `first`..`last` (Excel rows) under it is
        judged with: the answers about columns, and those about rows and cells in that span."""
        return Adjustments(sheet=self.sheet, file_sha256=self.file_sha256,
                           items=[item for item in self.items
                                  if item.kind in ('material_column', 'column_month')
                                  or (item.kind in ('ignore_row', 'read_row', 'cell')
                                      and first <= item.row <= last)])

    # --- (de)serialisation ------------------------------------------------------
    def to_payload(self) -> Optional[dict]:
        """The stored form; None when there is nothing to store."""
        if not self.items:
            return None
        return {'version': VERSION, 'sheet': self.sheet, 'file_sha256': self.file_sha256,
                'items': [item.to_dict() for item in self.items]}

    def bound_to(self, sheet: Optional[str], file_sha256: str) -> 'Adjustments':
        """The same items, bound to the file (and sheet) they are applied to."""
        return Adjustments(sheet=self.sheet if self.sheet is not None else sheet,
                           file_sha256=file_sha256, items=list(self.items))


def _int(raw, name: str, low: int, high: int, where: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        if isinstance(raw, float) and raw.is_integer():
            raw = int(raw)
        else:
            raise AdjustmentError(f'{where}: {name} moet een geheel getal zijn.')
    if not low <= raw <= high:
        raise AdjustmentError(f'{where}: {name} {raw} ligt buiten {low} t/m {high}.')
    return raw


def _str(raw, name: str, limit: int, where: str, required: bool = False) -> str:
    if raw is None:
        raw = ''
    if not isinstance(raw, str):
        raise AdjustmentError(f'{where}: {name} moet tekst zijn.')
    text = raw.strip()
    if len(text) > limit:
        raise AdjustmentError(f'{where}: {name} is langer dan {limit} tekens.')
    if required and not text:
        raise AdjustmentError(f'{where}: {name} ontbreekt.')
    return text


def _item(raw, index: int) -> Adjustment:
    where = f'Aanpassing {index + 1}'
    if not isinstance(raw, dict):
        raise AdjustmentError(f'{where} is geen object.')
    kind = raw.get('kind')
    if kind not in KINDS:
        raise AdjustmentError(f'{where}: onbekende soort {kind!r}.')
    extra = set(raw) - _FIELDS[kind] - _AUDIT
    if extra:
        raise AdjustmentError(f'{where} ({kind}): onbekende velden {sorted(extra)}.')
    values = {'kind': kind,
              'by': _str(raw.get('by'), 'naam', MAX_NAME, where, required=True),
              'at': _str(raw.get('at'), 'tijd', MAX_TEXT, where, required=True),
              'reason': _str(raw.get('reason'), 'reden', MAX_REASON, where,
                             required=(kind == 'cell'))}
    if 'row' in _FIELDS[kind]:
        values['row'] = _int(raw.get('row'), 'rij', 1, MAX_ROW, where)
    if 'col' in _FIELDS[kind]:
        values['col'] = _int(raw.get('col'), 'kolom', 0, MAX_COL - 1, where)
    if kind == 'column_month':
        if 'month' not in raw:
            raise AdjustmentError(f'{where}: de maand ontbreekt (een maand, of leeg om de kolom '
                                  f'niet te lezen).')
        month = raw.get('month')
        if month is not None:
            month = _str(month, 'maand', 7, where)
            match = _MONTH.fullmatch(month)
            if not match or not 2000 <= int(match.group(1)) <= 2100 or not 1 <= int(match.group(2)) <= 12:
                raise AdjustmentError(f'{where}: maand {month!r} is geen maand (verwacht JJJJ-MM).')
        values['month'] = month or None
    if 'code' in _FIELDS[kind]:
        code = _str(raw.get('code'), 'materiaalnummer', MAX_CODE, where, required=True)
        if any(ch.isspace() for ch in code):
            raise AdjustmentError(f'{where}: materiaalnummer {code!r} bevat een spatie.')
        values['code'] = code
    if kind == 'cell':
        if 'value' not in raw:
            raise AdjustmentError(f'{where}: de waarde ontbreekt (een getal, of leeg).')
        value = raw.get('value')
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise AdjustmentError(f'{where}: de waarde moet een getal zijn of leeg.')
            try:
                value = float(value)          # an integer of 400 digits is no float
            except OverflowError:
                value = math.inf
            if not abs(value) <= MAX_VOLUME:
                raise AdjustmentError(f'{where}: de waarde moet een getal zijn of leeg, en ligt '
                                      f'tussen -10^15 en 10^15.')
        values['value'] = value
    return Adjustment(**values)


def parse(raw) -> Adjustments:
    """Validate and normalise a payload (dict, or None for none). Raises AdjustmentError."""
    if raw is None or raw == {} or raw == '':
        return Adjustments()
    if not isinstance(raw, dict):
        raise AdjustmentError('De aanpassingen van de forecast zijn geen object.')
    extra = set(raw) - {'version', 'sheet', 'file_sha256', 'items'}
    if extra:
        raise AdjustmentError(f'Onbekende velden in de aanpassingen: {sorted(extra)}.')
    if raw.get('version', VERSION) != VERSION:
        raise AdjustmentError(f"Onbekende versie van de aanpassingen: {raw.get('version')!r}.")
    sheet = raw.get('sheet')
    if sheet is not None and not isinstance(sheet, str):
        raise AdjustmentError('Het blad van de aanpassingen moet tekst zijn.')
    sha = raw.get('file_sha256')
    if sha is not None and (not isinstance(sha, str) or not _SHA.fullmatch(sha)):
        raise AdjustmentError('De vingerafdruk van het bestand in de aanpassingen is ongeldig.')
    items = raw.get('items', [])
    if not isinstance(items, list):
        raise AdjustmentError('De lijst van aanpassingen is geen lijst.')
    if len(items) > MAX_ITEMS:
        raise AdjustmentError(f'Meer dan {MAX_ITEMS} aanpassingen in één forecast.')
    # A later item on the same target replaces the earlier one, at the place of the later one.
    effective: Dict[Tuple, Adjustment] = {}
    for index, entry in enumerate(items):
        item = _item(entry, index)
        effective.pop(item.target, None)
        effective[item.target] = item
    return Adjustments(sheet=sheet, file_sha256=sha, items=list(effective.values()))


def parse_json(text: Optional[str]) -> Adjustments:
    """parse() for the form field the page sends (JSON text, or empty for none)."""
    import json
    if text is None or not str(text).strip():
        return Adjustments()
    if len(text) > 2_000_000:
        raise AdjustmentError('De aanpassingen van de forecast zijn te groot.')
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise AdjustmentError(f'De aanpassingen van de forecast zijn geen geldige JSON ({exc}).') from exc
    except RecursionError as exc:      # thousands of nested brackets
        raise AdjustmentError('De aanpassingen van de forecast zijn te diep genest.') from exc
    return parse(raw)
