"""Persistence for confirmed UoM conversion decisions (uom_overrides.json).

A UoM conversion is a property of the MATERIAL (its SAP base unit), not of a
planning session: once the user confirms that a component is kg-entered in
ton-based recipes, that holds for every workbook and extract this
installation loads. The store therefore lives next to global_config.json in
the app data root (one per site installation) rather than in
sessions_store.json — engine rebuilds read it fresh via the mtime-cached
accessor, so all six state-sync paths see the same factors without carrying
per-session copies.

Shape:
{
  "overrides": {"200003726": 0.001, ...},   confirmed conversion factors
  "dismissed": {"400000482": true, ...},    explicit "leave as-is" answers
  "notes": {"200003726": {"label": "IBC van 1.200 kg", "by": "J. Planner",
                          "at": "2026-11-21T18:00:00"}, ...},   who decided, when, why
  "updated": "2026-07-27T..."
}

A note goes with a conversion or a dismissal and goes when it is cleared. A
factor need not be kg -> ton: an additive in IBCs of 1,200 kg converts with
1/1200, process water in litres with 1/1000 (docs/wizard-aanpassingen.md).

Dismissed components are remembered so the confirmation dialog never re-asks
a question the user already answered; they stay visible in the suspects
response, marked as dismissed, and can be cleared to re-decide.
"""

import json
import math
import os
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

UOM_STORE_FILENAME = 'uom_overrides.json'

_store_path: Optional[Path] = None
_cache = {'mtime': None, 'record': None}
# Generatieteller: opgehoogd bij elke besluitenronde. Achtergrondbouwers
# (warmup) vergelijken de generatie van vóór hun build met die van erna en
# gooien hun engine weg als er intussen factoren zijn gewijzigd — anders
# vult een in-flight build de zojuist geïnvalideerde sessie weer met een
# engine op oude conversies.
_generation = 0


def generation() -> int:
    return _generation

_EMPTY = {'overrides': {}, 'dismissed': {}, 'notes': {}}

# Bounds on what a decision may carry.
MAX_LABEL = 80
MAX_NOTE_TEXT = 100


def set_store_path(path) -> None:
    global _store_path
    _store_path = Path(path)
    _cache['mtime'] = None
    _cache['record'] = None


def get_store_path() -> Optional[Path]:
    return _store_path


def _load_record() -> dict:
    if _store_path is None:
        return dict(_EMPTY)
    try:
        mtime = _store_path.stat().st_mtime
    except OSError:
        _cache['mtime'] = None
        _cache['record'] = None
        return dict(_EMPTY)
    if _cache['mtime'] != mtime:
        _cache['record'] = _read_store(_store_path)
        _cache['mtime'] = mtime
    return _cache['record'] or dict(_EMPTY)


def _read_store(store_path: Path) -> dict:
    try:
        with open(store_path, 'r', encoding='utf-8') as f:
            store = json.load(f)
        if not isinstance(store, dict):
            return dict(_EMPTY)
        def _valid_factor(v):
            # Ook bij LEZEN filteren: een legacy-NaN die de pre-fix code ooit
            # wegschreef zou anders elke rebuild opnieuw de BOM vergiftigen.
            try:
                f = float(v)
            except (TypeError, ValueError):
                return False
            return math.isfinite(f) and f > 0 and f != 1
        overrides = {str(k): float(v) for k, v in (store.get('overrides') or {}).items()
                     if _valid_factor(v)}
        dismissed = {str(k): True for k in (store.get('dismissed') or {})}
        notes = {}
        for k, note in (store.get('notes') or {}).items():
            if (str(k) in overrides or str(k) in dismissed) and isinstance(note, dict):
                notes[str(k)] = {key: note[key][:MAX_NOTE_TEXT] for key in ('label', 'by', 'at')
                                 if isinstance(note.get(key), str) and note[key]}
        return {'overrides': overrides, 'dismissed': dismissed, 'notes': notes}
    except Exception as exc:
        print(f'[uom_store] load error: {exc}')
        return dict(_EMPTY)


def _save_record(record: dict) -> None:
    if _store_path is None:
        return
    payload = {
        'overrides': record.get('overrides') or {},
        'dismissed': record.get('dismissed') or {},
        'notes': record.get('notes') or {},
        'updated': datetime.now().isoformat(timespec='seconds'),
    }
    # Atomic write (same pattern as config_store/session_store): a crash
    # mid-write must not corrupt confirmed conversion factors.
    tmp_path = _store_path.with_name(f'{_store_path.name}.tmp')
    try:
        _store_path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, _store_path)
        _cache['mtime'] = None
        _cache['record'] = None
    except Exception as exc:
        print(f'[uom_store] save error: {exc}')
        try:
            tmp_path.unlink()
        except OSError:
            pass
        # Raised, not swallowed: the caller must not report a decision as
        # saved that is not on disk (it would be gone after a restart).
        raise


def get_confirmed_overrides() -> Dict[str, float]:
    """Confirmed conversion factors, {component -> factor}. Read by
    engine_rebuild.get_config_overrides on every rebuild path."""
    return dict(_load_record().get('overrides') or {})


def get_dismissed() -> Dict[str, bool]:
    return dict(_load_record().get('dismissed') or {})


def get_notes() -> Dict[str, dict]:
    """Per decided component: the label of its unit, who decided and when."""
    return {k: dict(v) for k, v in (_load_record().get('notes') or {}).items()}


def _factor_of(decision):
    """The factor of a 'convert' decision (0.001, kg to tonnes, when it names none), or
    None when it is no number greater than 0 and other than 1. isfinite: NaN passes a
    `<= 0` test (NaN <= 0 is False) and would poison every plan through quantity_per."""
    raw = decision.get('factor', 0.001)
    try:
        factor = float(raw if raw is not None else 0.001)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(factor) or factor <= 0 or factor == 1:
        return None
    return factor


def decision_problems(decisions) -> list:
    """What is wrong with a batch of decisions, one line per problem (Dutch).

    record_decisions skips what it cannot apply; a caller that tells the
    planner what was saved checks first, so that nothing is reported as
    saved that was skipped (docs/wizard-aanpassingen.md UE-09).
    """
    if not isinstance(decisions, list):
        return ['De beslissingen zijn geen lijst.']
    problems = []
    for index, decision in enumerate(decisions):
        where = f'Beslissing {index + 1}'
        if not isinstance(decision, dict):
            problems.append(f'{where} is geen object.')
            continue
        component = str(decision.get('component') or '').strip()
        action = decision.get('action')
        if not component:
            problems.append(f'{where}: de component ontbreekt.')
        if action not in ('convert', 'dismiss', 'clear'):
            problems.append(f'{where} ({component}): onbekende keuze {action!r}.')
        elif action == 'convert' and _factor_of(decision) is None:
            problems.append(f"{where} ({component}): de factor {decision.get('factor')!r} is geen "
                            f"getal groter dan 0 en verschillend van 1.")
        for key, limit in (('label', MAX_LABEL), ('by', MAX_NOTE_TEXT), ('at', MAX_NOTE_TEXT)):
            value = decision.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > limit):
                problems.append(f'{where} ({component}): {key} moet tekst zijn van hoogstens '
                                f'{limit} tekens.')
    return problems


def _note_of(decision) -> dict:
    return {key: decision[key].strip() for key in ('label', 'by', 'at')
            if isinstance(decision.get(key), str) and decision[key].strip()}


def record_decisions(decisions) -> dict:
    """Apply a batch of user decisions and persist.

    Each decision: {'component': str, 'action': 'convert'|'dismiss'|'clear',
    'factor': float (convert only, defaults to 0.001)}.
    'clear' forgets both a stored override and a dismissal, so the component
    is judged afresh on the next load. Returns the new store state.
    """
    record = _load_record()
    overrides = dict(record.get('overrides') or {})
    dismissed = dict(record.get('dismissed') or {})
    notes = {k: dict(v) for k, v in (record.get('notes') or {}).items()}
    for decision in decisions or []:
        if not isinstance(decision, dict):
            continue
        component = str(decision.get('component') or '').strip()
        action = decision.get('action')
        if not component or action not in ('convert', 'dismiss', 'clear'):
            continue
        if action == 'convert':
            # Valideer VOOR er iets gemuteerd wordt: een expliciet
            # meegegeven 0/negatief/1/NaN mag geen bestaande override stil
            # verwijderen en al helemaal niet stil 0.001 worden. Eén regel
            # met decision_problems (_factor_of): wat die weigert, slaat dit over.
            factor = _factor_of(decision)
            if factor is None:
                continue
            overrides.pop(component, None)
            dismissed.pop(component, None)
            overrides[component] = factor
            notes[component] = _note_of(decision)
        elif action == 'dismiss':
            overrides.pop(component, None)
            dismissed.pop(component, None)
            dismissed[component] = True
            notes[component] = _note_of(decision)
        else:  # clear
            overrides.pop(component, None)
            dismissed.pop(component, None)
            notes.pop(component, None)
    notes = {k: v for k, v in notes.items() if v and (k in overrides or k in dismissed)}
    new_record = {'overrides': overrides, 'dismissed': dismissed, 'notes': notes}
    _save_record(new_record)
    # Generatie pas NA de voltooide save ophogen: een achtergrondbouwer die
    # de nieuwe generatie sampelt maar het oude bestand nog las, zou anders
    # de guard passeren met een engine op oude factoren.
    global _generation
    _generation += 1
    return new_record
