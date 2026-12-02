"""
Botenplanning: het invoerscherm voor vaste aanvoer per grondstof en maand.

GET  /api/boat_plan   de tijdlijn, de inkoopmaterialen met hun boten, en wat
                      de open instantie er nu van maakt (ontvangst, voorraad).
POST /api/boat_plan   boten, ingetrokken orders en levertijden opslaan in de
                      masterdata, in één versie-stap. De planning verandert
                      bij de volgende herberekening.

De gegevens zelf staan in de masterdata (dataset ``boat_plan`` en
``purchase.lead_times``); deze routes zijn het scherm eromheen.
"""

import math
from datetime import date
from typing import Callable, Dict, List, Optional

from flask import Blueprint, jsonify, request

from modules import boat_plan
from modules.models import LineType
from ui import master_mirror, master_store
from ui.routes.master_data import (
    _VERSION_CONFLICT_ERROR,
    _save_with_version_check,
    _status_payload,
    _validate_master,
)

# Maanden die het scherm voorbij de planningshorizon toont: een boot wordt
# vaak afgesproken voor een maand die de planning nog niet rekent.
EXTRA_MONTHS = 6
MAX_LEAD_TIME = 24

_NO_MASTER = 'Geen masterdata in de app. Importeer eerst een masterbestand (Config, kaart Masterdata).'


def _add_months(period: str, count: int) -> str:
    year, month = int(period[:4]), int(period[5:7])
    index = year * 12 + (month - 1) + count
    return f'{index // 12:04d}-{index % 12 + 1:02d}'


def _fallback_periods(master: dict) -> List[str]:
    """Twaalf maanden vanaf de planningsmaand van de masterdata, zonder instantie."""
    config = master.get('config') or {}
    start = str(config.get('initial_date') or '')[:7]
    if len(start) != 7:
        start = date.today().strftime('%Y-%m')
    try:
        months = max(1, int(config.get('forecast_months') or 12))
    except (TypeError, ValueError):
        months = 12
    return [_add_months(start, i) for i in range(months)]


def _rows_by_material(engine, line_type: str) -> Dict[str, object]:
    return {row.material_number: row
            for row in (getattr(engine, 'results', None) or {}).get(line_type, [])}


def build_boat_plan_view(master: dict, engine=None) -> dict:
    """Wat het scherm toont. ``engine`` is de open instantie, of None."""
    plan = boat_plan.normalise(master.get(boat_plan.DATASET))
    purchase = master.get('purchase') or {}
    lead_times = {str(k): int(v) for k, v in (purchase.get('lead_times') or {}).items()}
    moq = {str(k): float(v) for k, v in (purchase.get('moq') or {}).items()}
    master_materials = {str(m.get('material_number')): m for m in (master.get('materials') or [])}

    engine_data = getattr(engine, 'data', None)
    periods = list(getattr(engine_data, 'periods', None) or [])
    planned = bool(periods)
    if not periods:
        periods = _fallback_periods(master)
    timeline = periods + [_add_months(periods[-1], i + 1) for i in range(EXTRA_MONTHS)]

    receipts = _rows_by_material(engine, LineType.PURCHASE_RECEIPT.value) if planned else {}
    inventory = _rows_by_material(engine, LineType.INVENTORY.value) if planned else {}
    targets = _rows_by_material(engine, LineType.MIN_TARGET_STOCK.value) if planned else {}
    demand = _rows_by_material(engine, LineType.TOTAL_DEMAND.value) if planned else {}
    engine_plan = (getattr(engine_data, boat_plan.DATASET, None) or {}) if planned else {}
    engine_materials = getattr(engine_data, 'materials', None) or {}

    def stale(material: str, boats: dict) -> bool:
        """Rekent de instantie nog met andere boten of een andere levertijd?"""
        if not planned:
            return False
        if dict(engine_plan.get(material) or {}) != boats:
            return True
        # Alleen waar de levertijd de cijfers op het scherm bepaalt.
        return material in receipts and engine_data.get_lead_time(material) != lead_times.get(material, 1)

    if planned:
        listed = set(receipts)
    else:
        listed = set(purchase.get('sheet_materials') or []) | set(lead_times)
    listed |= set(plan)

    def values(row) -> Optional[Dict[str, float]]:
        if row is None:
            return None
        return {p: float((row.values or {}).get(p, 0.0) or 0.0) for p in periods}

    rows = []
    for material in sorted(listed):
        record = master_materials.get(material) or {}
        loaded = engine_materials.get(material)
        name = record.get('name') or (getattr(loaded, 'name', '') if loaded is not None else '')
        product_type = record.get('product_type') or (
            loaded.product_type.value if loaded is not None else '')
        boats = plan.get(material, {})
        inventory_row = inventory.get(material)
        rows.append({
            'material': material,
            'name': name or '',
            'product_type': product_type or '',
            'active': bool(record.get('is_active', True)) if record else False,
            'in_master': bool(record),
            'lead_time': lead_times.get(material, 1),
            'lead_time_set': material in lead_times,
            'moq': moq.get(material),
            # Per maand de hoeveelheid; 0 is een ingetrokken order.
            'boats': boats,
            'boats_before': sum(1 for p, q in boats.items()
                                if p < timeline[0] and not boat_plan.is_withdrawn(q)),
            'boats_after': sum(1 for p, q in boats.items()
                               if p > timeline[-1] and not boat_plan.is_withdrawn(q)),
            # Ingetrokken orders in maanden die het scherm niet toont: ze
            # tellen wel mee zodra de planning die maand bereikt.
            'withdrawn_after': sum(1 for p, q in boats.items()
                                   if p > timeline[-1] and boat_plan.is_withdrawn(q)),
            # Wat de open instantie rekent. None: dit materiaal heeft daar geen
            # inkoopontvangst (niet gepland, of het wordt geproduceerd).
            'receipt': values(receipts.get(material)),
            'inventory': values(inventory_row),
            'starting_stock': float(inventory_row.starting_stock or 0.0) if inventory_row is not None else None,
            'target': values(targets.get(material)),
            'demand': values(demand.get(material)),
            # De instantie rekent nog met een eerdere stand van boten of levertijd.
            'stale': stale(material, boats),
        })
    return {
        'periods': periods,
        'timeline': timeline,
        'planned': planned,
        'rows': rows,
        'stale': any(row['stale'] for row in rows),
        'max_lead_time': MAX_LEAD_TIME,
    }


def _lead_time(material: str, raw) -> int:
    whole = f'{material}: de levertijd moet een heel aantal maanden zijn.'
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(whole)
    try:
        if not math.isfinite(float(raw)) or float(raw) != int(raw):
            raise ValueError(whole)
    except OverflowError:
        raise ValueError(whole) from None
    value = int(raw)
    if value < 0 or value > MAX_LEAD_TIME:
        raise ValueError(f'{material}: de levertijd moet tussen 0 en {MAX_LEAD_TIME} maanden liggen.')
    return value


def apply_boat_plan_changes(master: dict, boats, lead_times) -> dict:
    """Een kopie van de masterdata met de wijzigingen erin; ValueError bij onzin.

    ``boats`` is per materiaal per maand een hoeveelheid. None haalt de maand
    uit de botenplanning (de planning rekent haar weer zelf); 0 trekt de order
    van die maand in (de ontvangst ligt vast op 0). Maanden die niet genoemd
    worden blijven staan, ook die buiten het scherm.
    """
    if boats is not None and not isinstance(boats, dict):
        raise ValueError('Verwacht boten per materiaal.')
    if lead_times is not None and not isinstance(lead_times, dict):
        raise ValueError('Verwacht levertijden per materiaal.')
    candidate = dict(master)
    plan = {material: dict(months)
            for material, months in boat_plan.normalise(master.get(boat_plan.DATASET)).items()}
    seen = set()
    for material_raw, months in (boats or {}).items():
        material = str(material_raw).strip()
        if not material:
            raise ValueError('Een regel in de botenplanning heeft geen materiaalnummer.')
        if material in seen:
            raise ValueError(f'{material} staat meer dan eens in de wijziging.')
        seen.add(material)
        if not isinstance(months, dict):
            raise ValueError(f'{material}: verwacht hoeveelheden per maand.')
        current = plan.setdefault(material, {})
        named = set()
        for period_raw, quantity in months.items():
            period = str(period_raw).strip()
            if period in named:
                raise ValueError(f'{material}: {period} staat meer dan eens in de wijziging.')
            named.add(period)
            if quantity is None:
                current.pop(period, None)
            else:
                current[period] = quantity
    candidate[boat_plan.DATASET] = boat_plan.normalise(plan)

    if lead_times:
        purchase = dict(candidate.get('purchase') or {})
        stored = dict(purchase.get('lead_times') or {})
        seen = set()
        for material_raw, raw in lead_times.items():
            material = str(material_raw).strip()
            if not material:
                raise ValueError('Een levertijd heeft geen materiaalnummer.')
            if material in seen:
                raise ValueError(f'{material} staat meer dan eens in de levertijden.')
            seen.add(material)
            stored[material] = _lead_time(material, raw)
        purchase['lead_times'] = stored
        candidate['purchase'] = purchase
    return candidate


def create_boat_plan_blueprint(get_active: Callable[[], tuple]) -> Blueprint:
    bp = Blueprint('boat_plan', __name__)

    def _engine():
        _sess, engine = get_active()
        if engine is None or getattr(engine, 'data', None) is None:
            return None
        return engine

    @bp.route('/api/boat_plan', methods=['GET'])
    def get_boat_plan():
        record = master_store.get_current_master_record()
        if record is None:
            return jsonify({'error': _NO_MASTER}), 400
        master = record.get('master') or {}
        try:
            view = build_boat_plan_view(master, _engine())
        except ValueError as exc:
            return jsonify({'error': f'De botenplanning in de masterdata is niet leesbaar: {exc}'}), 500
        return jsonify({'success': True, 'version': record.get('version'), **view})

    @bp.route('/api/boat_plan', methods=['POST'])
    def save_boat_plan():
        record = master_store.get_current_master_record()
        if record is None:
            return jsonify({'error': _NO_MASTER}), 400
        body = request.get_json(force=True, silent=True)
        if not isinstance(body, dict):
            return jsonify({'error': 'Verwacht een JSON-object.'}), 400
        if body.get('base_version') != record.get('version'):
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409
        master = record.get('master') or {}
        try:
            candidate = apply_boat_plan_changes(master, body.get('boats'), body.get('lead_times'))
        except ValueError as exc:
            return jsonify({'error': f'Wijziging geweigerd: {exc}'}), 400
        if (candidate.get(boat_plan.DATASET) == boat_plan.normalise(master.get(boat_plan.DATASET))
                and candidate.get('purchase') == master.get('purchase')):
            payload = _status_payload(record)
            payload.update({'success': True, 'unchanged': True, 'requires_recalculate': False})
            return jsonify(payload)
        _error, warnings = boat_plan.check(
            candidate[boat_plan.DATASET],
            [m.get('material_number') for m in (candidate.get('materials') or [])])
        try:
            _validate_master(candidate)
        except Exception as exc:
            return jsonify({'error': f'Wijziging geweigerd: {exc}'}), 400
        new_record = _save_with_version_check(record, candidate, edited=True)
        if new_record is None:
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409
        master_mirror.refresh_mirror()
        payload = _status_payload(new_record)
        payload.update({'success': True, 'requires_recalculate': True})
        if warnings:
            payload['warnings'] = warnings
        return jsonify(payload)

    return bp
