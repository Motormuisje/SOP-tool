"""Volgordes per maand op het machine-inzetbord: vorm en kopie.

Een machine heeft een basisvolgorde voor de hele horizon
(``sess['changeover_sequences']``, ``{MACHINE: [materiaal, ...]}``) en daarnaast
afwijkingen per maand:

    sess['changeover_month_sequences'] = {'MA': {'2026-08': ['P2', 'P1']}}

Een maand met een eigen lijst draait in die volgorde; een maand zonder volgt de
basis. De afwijkingen staan in een eigen veld, zodat bewaarde sessies en
scenario's van vóór de maandvolgordes zonder omzetting blijven kloppen.

Dit blok kent alleen de vorm. Wat er op een machine draait (en dus wat een
lijst nog mag bevatten) weet ``ui/routes/machine_inzet.py``.
"""

import re
from typing import Dict, List

BASE = '*'

_PERIOD_RE = re.compile(r'^\d{4}-(0[1-9]|1[0-2])$')


def is_period(key) -> bool:
    return isinstance(key, str) and bool(_PERIOD_RE.match(key))


def sequence_error(label: str, sequence) -> str:
    """Leeg als ``sequence`` een lijst materiaalnummers zonder dubbelen is,
    anders de melding voor de gebruiker."""
    if not isinstance(sequence, list) or not all(isinstance(m, str) for m in sequence):
        return f'Volgorde "{label}": verwacht een lijst materiaalnummers.'
    if len(set(sequence)) != len(sequence):
        return f'Volgorde "{label}": een product staat er dubbel in.'
    return ''


def copy_month_sequences(raw) -> Dict[str, Dict[str, List[str]]]:
    """Onafhankelijke kopie van de maandvolgordes.

    Verdraagt alles wat een bewaard bestand kan bevatten: wat geen
    ``{machine: {maand: [tekst, ...]}}`` is, valt weg, net als lege lijsten en
    lege machines. Elke lijst is een nieuwe lijst, zodat een duplicaat of een
    scenario nooit meeverandert met de sessie waar het uit komt.
    """
    out: Dict[str, Dict[str, List[str]]] = {}
    if not isinstance(raw, dict):
        return out
    for machine, months in raw.items():
        if not isinstance(months, dict):
            continue
        kept = {}
        for period, sequence in months.items():
            if not is_period(period) or not isinstance(sequence, list):
                continue
            items = [m for m in sequence if isinstance(m, str)]
            if items and len(set(items)) == len(items):
                kept[period] = items
        if kept:
            out[str(machine)] = kept
    return out
