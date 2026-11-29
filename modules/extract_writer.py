"""
S&OP Planning Engine - Regels toevoegen aan een kopie van een maandbestand.

De vier maandbestanden (BOM, routing, stock, forecast) worden nooit gewijzigd:
een instantie rekent bij elke herbouw opnieuw uit haar eigen bestanden. Wie er
regels aan wil toevoegen, schrijft een nieuwe kopie met die regels erin. Dit
blok doet het schrijven en weet niets van producten; wat er geschreven wordt,
bepaalt ``modules/product_writeback.py``.

De kopie bevat waarden, geen formules. openpyxl kan van een cel niet zowel de
formule als haar opgeslagen uitkomst bewaren, en een formule zonder opgeslagen
uitkomst leest als leeg. De lezers lazen de uitkomst al; die blijft dus staan.

Waar de lezers gevoelig voor zijn, en wat het schrijven daarom doet:

- De pandas-lezers maken van een kolom met gehele getallen een kolom met
  kommagetallen zodra er één lege cel in staat; een materiaalnummer leest dan
  als '600001.0'. Een nieuwe regel komt daarom direct onder de laatste gevulde
  regel, en een code wordt geschreven zoals de kolom haar codes al heeft: als
  getal in een kolom met getallen, anders als tekst.
- In het forecastbestand bepaalt de plaats van een regel wat ze is: een regel
  met getallen onder de laatste materiaalregel is een totaal. Nieuwe
  materiaalregels komen daarom direct onder de laatste materiaalregel; wat
  eronder staat, schuift mee naar beneden.
- openpyxl schrijft een kommagetal met 16 cijfers ('%.16g'); Excel bewaart er
  17. Een kopie zou zo elk bestaand getal in het laatste cijfer veranderen
  (1234,5678901234567 wordt 1234,567890123457). Bij het opslaan van een kopie
  schrijft dit blok een kommagetal daarom in de kortste vorm die exact
  hetzelfde getal teruggeeft.
"""

import copy
import math
import re
import threading
from collections import Counter
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import openpyxl
import openpyxl.cell._writer as _cell_writer
from openpyxl.cell.cell import MergedCell
from openpyxl.compat.strings import safe_string as _openpyxl_safe_string

# Hoe de forecastlezer een cel als getal leest (ook '100' als tekst): een totaal
# wordt beoordeeld op de waarden zoals de lezer ze ziet.
from modules.forecast_table import _number as _reader_number

BOM_SHEET = 'EXP_BOM'
ROUTING_SHEET = 'EXP_ROUTING'
STOCK_SHEET = 'SAPUI5 Export'

# Een code van alleen cijfers, zonder voorloopnul en kort genoeg om als getal
# geen cijfers te verliezen.
_NUMBER_CODE = re.compile(r'[1-9][0-9]{0,14}')

# Tekst die pandas bij het inlezen als lege cel neemt (read_excel, standaard
# na_values): een code die zo heet, verdwijnt bij het lezen.
NA_TEXTS = frozenset({
    '', '#N/A', '#N/A N/A', '#NA', '-1.#IND', '-1.#QNAN', '-NaN', '-nan', '1.#IND', '1.#QNAN',
    '<NA>', 'N/A', 'NA', 'NULL', 'NaN', 'None', 'n/a', 'nan', 'null'})


class ExtractWriteError(ValueError):
    """Het bestand kan de regel niet dragen; de melding zegt waarom."""


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _open(path, sheet: str):
    name = Path(str(path)).name
    try:
        # Een werkboek met macro's (.xlsm) houdt ze. Zonder keep_vba schrijft
        # openpyxl het als gewoon werkboek onder de naam .xlsm, en zo'n bestand
        # opent Excel niet.
        workbook = openpyxl.load_workbook(str(path), data_only=True,
                                          keep_vba=Path(str(path)).suffix.lower() == '.xlsm')
    except Exception as exc:
        raise ExtractWriteError(f'{name} is niet te openen als Excel-bestand ({exc}).') from exc
    if sheet not in workbook.sheetnames:
        raise ExtractWriteError(f"{name} heeft geen blad '{sheet}'.")
    return workbook, workbook[sheet]


def _last_filled_row(ws) -> int:
    for row in range(ws.max_row, 0, -1):
        if any(not _blank(cell.value) for cell in ws[row]):
            return row
    return 0


_SAVE_LOCK = threading.Lock()


def _exact_string(value):
    """Als openpyxl, maar een kommagetal met al zijn cijfers."""
    if isinstance(value, float) and math.isfinite(value):
        # float(): een numpy-getal (subklasse van float) gaf in numpy 2 'np.float64(1.5)'.
        return repr(float(value))
    return _openpyxl_safe_string(value)


def _put(ws, row: int, column: int, value, where: str):
    """Zet één waarde in een cel (kolom telt vanaf 1). Tekst blijft tekst: openpyxl
    maakt van '=1+1' anders een formule zonder uitkomst (leest als leeg) en van
    '#N/A' een foutcel."""
    cell = ws.cell(row=row, column=column)
    if isinstance(cell, MergedCell):
        raise ExtractWriteError(
            f"{where}: cel {cell.coordinate} hoort bij samengevoegde cellen; daar is geen "
            f"regel in te schrijven.")
    cell.value = value
    if isinstance(value, str):
        cell.data_type = 's'
    return cell


def _save(workbook, target) -> None:
    target = Path(str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    # Alleen tijdens dit opslaan; een ander opslaan dat intussen loopt, schrijft
    # hooguit preciezer dan het anders zou doen.
    with _SAVE_LOCK:
        original = _cell_writer.safe_string
        _cell_writer.safe_string = _exact_string
        try:
            workbook.save(str(target))
        finally:
            _cell_writer.safe_string = original
    workbook.close()


class ExtractSheet:
    """Eén blad van een BOM-, routing- of stockbestand: kopregel in rij 1,
    gegevens eronder, zoals de pandas-lezers het lezen."""

    def __init__(self, path, sheet: str):
        self.path = Path(str(path))
        self.sheet = sheet
        self._workbook, self._ws = _open(path, sheet)
        self.columns: Dict[str, int] = {}
        for col in range(1, self._ws.max_column + 1):
            title = self._ws.cell(row=1, column=col).value
            if not _blank(title):
                # pandas houdt bij een herhaalde kop de eerste kolom onder die naam.
                self.columns.setdefault(str(title), col)
        self.last_row = _last_filled_row(self._ws)
        self._added = 0

    def has(self, column: str) -> bool:
        return column in self.columns

    def add_column(self, title: str) -> str:
        """Een kolom achteraan, met alleen een kop: de bestaande regels laten haar
        leeg, en pandas leest dat als een lege cel. Geeft de kop terug."""
        # ws._cells: alleen de cellen die het bestand heeft (een opgemaakte maar
        # lege kolom ver naar rechts telt niet mee).
        used = [col for (_row, col), cell in self._ws._cells.items() if not _blank(cell.value)]
        col = max(used, default=0) + 1
        cell = _put(self._ws, 1, col, title, f"{self.path.name}, blad '{self.sheet}'")
        model = self._ws.cell(row=1, column=col - 1) if col > 1 else None
        if model is not None and model.has_style:
            cell._style = copy.copy(model._style)
        self.columns[title] = col
        return title

    def column_like(self, names: Iterable[str]) -> Optional[str]:
        """De kolom waarvan de kop, in kleine letters, in ``names`` staat."""
        wanted = {name.lower() for name in names}
        return next((title for title in self.columns if title.strip().lower() in wanted), None)

    def require(self, columns: Sequence[str]) -> None:
        missing = [column for column in columns if column not in self.columns]
        if missing:
            raise ExtractWriteError(
                f"{self.path.name}, blad '{self.sheet}': de kolom(men) {', '.join(missing)} "
                f"ontbreken; de regels zijn daar niet in te schrijven.")

    def cell(self, excel_row: int, column: str):
        if column not in self.columns:
            return None
        return self._ws.cell(row=excel_row, column=self.columns[column]).value

    def values(self, column: str) -> List[object]:
        """De gevulde cellen van een kolom onder de kopregel, zoals het bestand ze heeft."""
        if column not in self.columns:
            return []
        col = self.columns[column]
        return [value for value in (self._ws.cell(row=row, column=col).value
                                    for row in range(2, self.last_row + 1)) if not _blank(value)]

    def rows_with(self, column: str, code: str) -> List[int]:
        """Excel-rijen waarin ``column`` deze code heeft (getal of tekst)."""
        if column not in self.columns:
            return []
        col = self.columns[column]
        return [row for row in range(2, self.last_row + 1)
                if _same_code(self._ws.cell(row=row, column=col).value, code)]

    def is_numeric(self, column: str) -> bool:
        """Elke gevulde cel van de kolom is een getal (en er is er minstens één)."""
        values = self.values(column)
        return bool(values) and all(_is_number(value) for value in values)

    def is_complete(self, column: str) -> bool:
        """Geen enkele gegevensregel heeft deze kolom leeg."""
        return len(self.values(column)) == max(0, self.last_row - 1)

    def most_common(self, column: str):
        values = self.values(column)
        if not values:
            return None
        # Bij gelijke stand de waarde die het eerst voorkomt: altijd hetzelfde antwoord.
        return Counter(values).most_common(1)[0][0]

    def code_cell(self, column: str, code: str):
        """Een code zoals de kolom haar codes heeft: als getal in een kolom met
        getallen, anders als tekst.

        Geweigerd: een code die pandas als lege cel leest ('NA', 'null', ...),
        en een kolom met getallen waarin cellen leeg zijn. pandas leest zo'n
        kolom als kommagetallen ('600001.0'); een nieuwe regel kan daar niet
        bij zonder de lezing van de bestaande regels te veranderen."""
        code = str(code)
        if code.strip() in NA_TEXTS:
            raise ExtractWriteError(
                f"{self.path.name}: de code '{code}' wordt bij het inlezen als lege cel gelezen; "
                f"geef het product een ander nummer.")
        if code.isdigit() and (code.startswith('0') and len(code) > 1 or len(code) > 15):
            # pandas maakt van een kolom met cijferteksten getallen: '000123' leest
            # als '123', en meer dan 15 cijfers verliest cijfers.
            raise ExtractWriteError(
                f"{self.path.name}: het nummer '{code}' leest de lader niet zoals het is "
                f"(voorloopnul of meer dan 15 cijfers); geef het product een ander nummer.")
        if self.is_numeric(column):
            if not self.is_complete(column):
                raise ExtractWriteError(
                    f"{self.path.name}, blad '{self.sheet}': in kolom '{column}' staan lege cellen "
                    f"tussen de nummers. De nummers worden daardoor als kommagetal gelezen "
                    f"('600001.0'); een nieuwe regel zou de lezing van de bestaande regels "
                    f"veranderen. Vul of verwijder de lege cellen in het bestand.")
            if _NUMBER_CODE.fullmatch(code):
                return int(code)
        return code

    def most_common_where(self, column: str, key_column: str, code: str):
        """De meest voorkomende gevulde waarde van ``column`` in de regels waar
        ``key_column`` deze code heeft, of None."""
        if column not in self.columns:
            return None
        values = [self.cell(row, column) for row in self.rows_with(key_column, code)]
        values = [value for value in values if not _blank(value)]
        if not values:
            return None
        return Counter(values).most_common(1)[0][0]

    def append(self, row: Dict[str, object]) -> int:
        """Schrijf een regel direct onder de laatste; geeft de Excel-rij terug.
        ``row`` is {kop: waarde}; een lege waarde laat de cel leeg."""
        unknown = [column for column, value in row.items()
                   if column not in self.columns and not _blank(value)]
        if unknown:
            raise ExtractWriteError(
                f"{self.path.name}, blad '{self.sheet}': kolom(men) {', '.join(unknown)} ontbreken.")
        self._added += 1
        excel_row = self.last_row + self._added
        where = f"{self.path.name}, blad '{self.sheet}'"
        for column, value in row.items():
            if not _blank(value):
                _put(self._ws, excel_row, self.columns[column], value, where)
        return excel_row

    def save(self, target) -> None:
        _save(self._workbook, target)

    def close(self) -> None:
        self._workbook.close()


def _same_code(value, code: str) -> bool:
    if _blank(value):
        return False
    text = str(value).strip()
    if re.fullmatch(r'-?\d+\.0+', text):
        text = text.split('.')[0]
    return text == str(code).strip()


# ---------------------------------------------------------------------------
# Forecast
# ---------------------------------------------------------------------------
def _shift_rows_down(ws, at: int, count: int, name: str) -> None:
    """Maak ``count`` lege rijen vrij vanaf rij ``at``; wat daar stond en
    eronder, schuift mee, met zijn samengevoegde cellen en rijkenmerken
    (verborgen, hoogte). openpyxl verschuift zelf alleen de cellen."""
    for merged in list(ws.merged_cells.ranges):
        if merged.min_row < at <= merged.max_row:
            raise ExtractWriteError(
                f"{name}, blad '{ws.title}': de samengevoegde cellen {merged.coord} lopen over "
                f"de laatste materiaalregel heen; daar is geen regel tussen te voegen.")
    below = [merged for merged in list(ws.merged_cells.ranges) if merged.min_row >= at]
    for merged in below:
        ws.merged_cells.remove(merged)
    dimensions = {row: ws.row_dimensions[row] for row in list(ws.row_dimensions.keys())
                  if row >= at}
    for row in dimensions:
        del ws.row_dimensions[row]
    ws.insert_rows(at, amount=count)
    for row, dimension in sorted(dimensions.items()):
        dimension.index = row + count
        ws.row_dimensions[row + count] = dimension
    for merged in below:
        merged.shift(row_shift=count)
        ws.merged_cells.add(merged)


def write_forecast_rows(source, target, sheet: str, after_row: int,
                        rows: Sequence[Tuple[str, Dict[int, float]]],
                        material_column: int, period_columns: Sequence[int],
                        material_rows: Sequence[int], total_rows: Sequence[int],
                        adjusted_cells: Optional[Dict[Tuple[int, int], Optional[float]]] = None
                        ) -> Tuple[List[int], Dict[Tuple[int, int], float]]:
    """Schrijf materiaalregels direct onder rij ``after_row`` van het forecastblad.

    ``rows`` zijn (tekst voor de materiaalkolom, {kolom: volume}); kolommen
    tellen vanaf 0, rijen zoals Excel ze nummert. Wat onder ``after_row``
    staat, schuift naar beneden (ook lege samengevoegde of verborgen rijen).
    ``total_rows`` zijn de totaalregels van het blad en ``material_rows`` de
    materiaalregels: een totaal dat in een maand precies de som van de
    materiaalregels was, blijft dat, de nieuwe volumes komen erbij. Een totaal
    dat niet klopte, blijft zoals het is.

    ``adjusted_cells`` zijn de cellen die de planner in de controle een andere
    waarde gaf ({(rij, kolom): waarde}): die waarde telt, niet de cel. Een
    gecorrigeerd totaal dat klopte, wordt niet in de cel bijgewerkt maar
    teruggegeven, zodat de aanroeper de correctie bijwerkt.

    Geeft (de Excel-rijen van de nieuwe regels, {(rij vóór het invoegen,
    kolom): nieuwe waarde} van gecorrigeerde totalen) terug.
    """
    name = Path(str(source)).name
    workbook, ws = _open(source, sheet)
    if ws.tables:
        workbook.close()
        raise ExtractWriteError(
            f"{name}, blad '{sheet}': het blad bevat een Excel-tabel ({', '.join(ws.tables)}). "
            f"Regels tussenvoegen zou het bereik van die tabel niet meenemen; zet de tabel om "
            f"naar een gewoon bereik of voeg de producten in Excel toe.")
    count = len(rows)
    at = after_row + 1
    adjusted = dict(adjusted_cells or {})

    def effective(row: int, column: int) -> Optional[float]:
        """De waarde zoals de lezer ze ziet: een correctie van de planner telt, en
        een getal dat als tekst in de cel staat ('100') is een getal."""
        if (row, column) in adjusted:
            value = adjusted[(row, column)]
        else:
            value = ws.cell(row=row, column=column + 1).value
        return _reader_number(value)[0]

    # Vóór het verschuiven: welke totalen kloppen, per maandkolom, met de
    # waarden zoals de lezer ze ziet.
    true_totals: List[Tuple[int, int, float]] = []       # (rij, kolom, waarde)
    for total_row in total_rows:
        if total_row < at:
            continue
        for column in period_columns:
            total = effective(total_row, column)
            if total is None:
                continue
            summed = math.fsum(value for value in (effective(row, column) for row in material_rows)
                               if value is not None)
            if math.isclose(total, summed, rel_tol=1e-9, abs_tol=1e-6):
                true_totals.append((total_row, column, total))
    # Altijd verschuiven: ook een lege maar samengevoegde of verborgen rij onder
    # de tabel moet mee, anders landt de nieuwe regel erin.
    _shift_rows_down(ws, at, count, name)
    written = []
    where = f"{name}, blad '{sheet}'"
    for offset, (label, volumes) in enumerate(rows):
        excel_row = at + offset
        # De opmaak van de laatste materiaalregel, zodat de regel er in Excel
        # uitziet als de regels erboven.
        for column in range(1, ws.max_column + 1):
            model = ws.cell(row=after_row, column=column)
            target_cell = ws.cell(row=excel_row, column=column)
            if model.has_style and not isinstance(target_cell, MergedCell):
                target_cell._style = copy.copy(model._style)
        _put(ws, excel_row, material_column + 1, label, where)
        for column, volume in sorted(volumes.items()):
            _put(ws, excel_row, column + 1, float(volume), where)
        written.append(excel_row)
    corrected: Dict[Tuple[int, int], float] = {}
    for total_row, column, total in true_totals:
        added = math.fsum(float(volumes.get(column, 0.0) or 0.0) for _label, volumes in rows)
        if (total_row, column) in adjusted:
            corrected[(total_row, column)] = total + added
        else:
            _put(ws, total_row + count, column + 1, total + added, where)
    _save(workbook, target)
    return written, corrected
