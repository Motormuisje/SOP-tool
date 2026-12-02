"""
S&OP Planning Engine - Botenplanning (vaste aanvoer per grondstof en maand).

Een grondstof die per schip komt, wordt niet besteld wanneer de voorraad het
vraagt: de boot is maanden vooruit afgesproken, met een vaste hoeveelheid. De
botenplanning legt die afspraken vast als masterdata, per materiaal en per
kalendermaand:

    {'150000543': {'2026-11': 4000.0, '2027-02': 4000.0}}

De planning neemt een boot over als de inkoopontvangst (lijn 06) van die maand,
waar in de horizon die maand ook ligt. In de maanden zonder boot rekent de
planning zoals altijd; een ontvangst die daar verschijnt, is aanvoer die nog
niet is afgesproken.

Een hoeveelheid 0 is een ingetrokken order: voor die maand is afgesproken dat
er niets binnenkomt.

    {'150000543': {'2026-11': 4000.0, '2026-12': 0.0}}

De planning houdt de ontvangst van zo'n maand op 0, ook waar ze zelf een
bestelling zou voorstellen en ook waar het Purchase sheet een PO-hoeveelheid
kent. Een maand die niet in de botenplanning staat, rekent de planning zelf;
"leeg" en "0" zijn dus niet hetzelfde.

De gegevens staan in de masterdata van de app en horen dus niet bij één
instantie of één upload: een nieuwe maandupload laat ze staan, en een maand die
uit de horizon schuift, blijft bewaard.
"""

import math
import re
from typing import Dict, Iterable, List, Optional, Tuple

DATASET = 'boat_plan'

_PERIOD_RE = re.compile(r'^\d{4}-(0[1-9]|1[0-2])$')

# Ruim boven elke scheepslading, ruim onder waar een float zijn cijfers verliest.
MAX_QUANTITY = 1e9


def _quantity(material: str, period: str, raw) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f'{material}, {period}: de hoeveelheid moet een getal zijn.')
    try:
        value = float(raw)
    except OverflowError:
        raise ValueError(f'{material}, {period}: de hoeveelheid is te groot.') from None
    if not math.isfinite(value):
        raise ValueError(f'{material}, {period}: de hoeveelheid is geen geldig getal.')
    if value < 0:
        raise ValueError(f'{material}, {period}: de hoeveelheid mag niet negatief zijn.')
    if value > MAX_QUANTITY:
        raise ValueError(f'{material}, {period}: de hoeveelheid is te groot.')
    return value


def normalise(raw) -> Dict[str, Dict[str, float]]:
    """Controleer een botenplanning en geef haar terug zonder lege regels.

    Een materiaal zonder maanden valt weg. Een hoeveelheid 0 blijft staan: dat
    is een ingetrokken order (zie de kop van dit bestand). Alles wat geen maand
    of geen hoeveelheid is, wordt geweigerd met een melding die zegt waar het
    staat.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError('De botenplanning moet per materiaal een lijst van maanden zijn.')
    out: Dict[str, Dict[str, float]] = {}
    materials = set()      # ook wat wegvalt telt: ' M2' naast 'M2' is dubbel, wat er ook in staat
    for material_raw, months in raw.items():
        material = str(material_raw).strip()
        if not material:
            raise ValueError('Een regel in de botenplanning heeft geen materiaalnummer.')
        if material in materials:
            raise ValueError(f'{material} staat meer dan eens in de botenplanning.')
        materials.add(material)
        if not isinstance(months, dict):
            raise ValueError(f'{material}: verwacht hoeveelheden per maand.')
        kept: Dict[str, float] = {}
        periods = set()
        for period_raw, quantity_raw in months.items():
            period = str(period_raw).strip()
            if not _PERIOD_RE.match(period):
                raise ValueError(f'{material}: "{period_raw}" is geen maand (verwacht jjjj-mm).')
            if period in periods:
                raise ValueError(f'{material}: {period} staat meer dan eens in de botenplanning.')
            periods.add(period)
            # 'or 0.0': een min nul is gewoon nul.
            kept[period] = _quantity(material, period, quantity_raw) or 0.0
        if kept:
            out[material] = dict(sorted(kept.items()))
    return dict(sorted(out.items()))


def check(raw, known_materials: Optional[Iterable[str]] = None) -> Tuple[Optional[str], List[str]]:
    """(foutmelding of None, waarschuwingen) voor de opslagroutes."""
    try:
        plan = normalise(raw)
    except ValueError as exc:
        return str(exc), []
    warnings: List[str] = []
    if known_materials is not None:
        known = {str(m) for m in known_materials}
        unknown = [material for material in plan if material not in known]
        if unknown:
            shown = ', '.join(unknown[:5]) + (' ...' if len(unknown) > 5 else '')
            warnings.append(
                f'Botenplanning: {len(unknown)} materiaal/materialen staan niet in de '
                f'masterdata en worden niet gepland ({shown}).')
    return None, warnings


def is_withdrawn(quantity) -> bool:
    """Is dit een ingetrokken order: een vaste ontvangst van 0?"""
    return quantity is not None and float(quantity) == 0.0


def receipts_for(data, material: str, periods: Iterable[str]) -> Dict[str, float]:
    """De vaste ontvangsten van één materiaal binnen de planningsmaanden: de
    boten, en 0 voor een maand waarvan de order is ingetrokken."""
    plan = (getattr(data, DATASET, None) or {}).get(material)
    if not plan:
        return {}
    return {period: float(plan[period] or 0.0) for period in periods
            if plan.get(period) is not None}
