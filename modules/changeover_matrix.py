"""
S&OP Planning Engine - Omsteltijden per overgang (van product naar product).

De omsteltijd van een machine (``changeover_times``) is één getal: zoveel uur
per omstelling, welke producten er ook wisselen. Waar dat te grof is, legt deze
tabel per machine een eigen tijd vast voor een bepaalde overgang:

    {'PML01': {'100001': {'100002': 0.5}, '100002': {'100001': 3.0}}}

Lees: op PML01 kost de wissel van 100001 naar 100002 een half uur, en de weg
terug drie uur. De richting telt. Elke overgang die hier niet staat, rekent met
de omsteltijd van de machine. Een tijd van 0 is een geldige waarde: die
overgang kost geen omsteltijd.

De gegevens zijn masterdata van de app. Ze worden gelezen door het
machine-inzetbord (``ui/routes/machine_inzet.py``); de planning zelf rekent er
niet mee.
"""

import math
from typing import Dict, Iterable, List, Optional, Tuple

DATASET = 'changeover_transitions'

# Een omstelling die langer duurt dan een maand is een tikfout.
MAX_HOURS = 744.0

Matrix = Dict[str, Dict[str, Dict[str, float]]]


def _key(raw, what: str, where: str, seen: set) -> str:
    key = str(raw if raw is not None else '').strip()
    if not key:
        raise ValueError(f'{where}: {what} ontbreekt.')
    if key in seen:
        raise ValueError(f'{where}: {what} {key} staat er meer dan eens.')
    seen.add(key)
    return key


def _hours(where: str, raw) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f'{where}: de omsteltijd moet een getal zijn.')
    try:
        value = float(raw)
    except OverflowError:
        raise ValueError(f'{where}: de omsteltijd is te groot.') from None
    if not math.isfinite(value):
        raise ValueError(f'{where}: de omsteltijd is geen geldig getal.')
    if value < 0:
        raise ValueError(f'{where}: de omsteltijd mag niet negatief zijn.')
    if value > MAX_HOURS:
        raise ValueError(f'{where}: de omsteltijd is te groot (maximaal {MAX_HOURS:g} uur).')
    return value


def normalise(raw) -> Matrix:
    """Controleer de tabel en geef haar gesorteerd terug, zonder lege takken.

    ``None`` als tijd betekent "geen eigen tijd" en valt weg; 0 blijft staan.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError('De omsteltijden per overgang moeten per machine een tabel zijn.')
    out: Matrix = {}
    machines: set = set()
    for machine_raw, rows in raw.items():
        machine = _key(machine_raw, 'de machinecode', 'Omsteltijden per overgang', machines)
        if not isinstance(rows, dict):
            raise ValueError(f'{machine}: verwacht per product de overgangen.')
        kept_rows: Dict[str, Dict[str, float]] = {}
        sources: set = set()
        for source_raw, targets in rows.items():
            source = _key(source_raw, 'het product "van"', machine, sources)
            if not isinstance(targets, dict):
                raise ValueError(f'{machine}, van {source}: verwacht tijden per product "naar".')
            kept: Dict[str, float] = {}
            seen: set = set()
            for target_raw, hours_raw in targets.items():
                target = _key(target_raw, 'het product "naar"', f'{machine}, van {source}', seen)
                where = f'{machine}, {source} naar {target}'
                if target == source:
                    raise ValueError(f'{where}: van en naar zijn hetzelfde product.')
                if hours_raw is None:
                    continue
                kept[target] = _hours(where, hours_raw)
            if kept:
                kept_rows[source] = dict(sorted(kept.items()))
        if kept_rows:
            out[machine] = dict(sorted(kept_rows.items()))
    return dict(sorted(out.items()))


def count(matrix) -> int:
    """Aantal overgangen met een eigen tijd."""
    return sum(len(targets or {}) for rows in (matrix or {}).values()
               for targets in (rows or {}).values())


def check(raw, known_machines: Optional[Iterable[str]] = None,
          known_materials: Optional[Iterable[str]] = None) -> Tuple[Optional[str], List[str]]:
    """(foutmelding of None, waarschuwingen) voor de opslagroutes."""
    try:
        matrix = normalise(raw)
    except ValueError as exc:
        return str(exc), []
    warnings: List[str] = []

    def listed(items: List[str]) -> str:
        return ', '.join(items[:5]) + (' ...' if len(items) > 5 else '')

    if known_machines is not None:
        known = {str(m) for m in known_machines}
        unknown = [machine for machine in matrix if machine not in known]
        if unknown:
            warnings.append(
                f'Omsteltijden per overgang: {len(unknown)} machinecode(s) staan niet in de '
                f'masterdata ({listed(unknown)}).')
    if known_materials is not None:
        known = {str(m) for m in known_materials}
        used = set()
        for rows in matrix.values():
            for source, targets in rows.items():
                used.add(source)
                used.update(targets)
        unknown = sorted(used - known)
        if unknown:
            warnings.append(
                f'Omsteltijden per overgang: {len(unknown)} product(en) staan niet in de '
                f'masterdata ({listed(unknown)}).')
    return None, warnings


def hours_for(matrix, machine: str, source: str, target: str) -> Optional[float]:
    """De eigen tijd van één overgang, of None als de machinetijd geldt."""
    value = (((matrix or {}).get(machine) or {}).get(source) or {}).get(target)
    return float(value) if value is not None else None
