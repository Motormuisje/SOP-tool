"""JSON-safe payload builders for the Flask UI."""

from datetime import datetime
from enum import Enum

from modules import boat_plan
from modules.models import LineType
from ui.pending_edits import aux_str


def moq_warnings_payload(engine) -> dict:
    """Build moq_raw_needs dict for frontend MOQ warning rendering."""
    return {'moq_raw_needs': getattr(engine, 'all_purch_raw_needs', {}) or {}}


def boat_receipts_payload(engine) -> dict:
    """De cellen waarvan de inkoopontvangst uit de botenplanning komt.

    Per materiaal de maanden met een boot waarmee deze berekening heeft
    gerekend (``engine.data``, niet de masterdata van nu), met de hoeveelheid.
    Een hoeveelheid 0 is een ingetrokken order. Het planningsraster markeert
    die cellen, zodat zichtbaar is dat de ontvangst daar vastligt en niet uit
    de voorraadberekening komt.
    """
    data = getattr(engine, 'data', None)
    periods = list(getattr(data, 'periods', None) or [])
    out = {}
    for row in (getattr(engine, 'results', None) or {}).get(LineType.PURCHASE_RECEIPT.value, []):
        material = str(row.material_number)
        boats = boat_plan.receipts_for(data, material, periods)
        if boats:
            out[material] = boats
    return {'boat_receipts': out}


def stock_flags(engine, materials=None) -> dict:
    """Per product de maanden waarin de voorraad tekortschiet.

    ``{materiaal: {maand: {'level': 'tekort' | 'onder_doel', 'stock': x, 'target': y}}}``
    'tekort' is een voorraad onder nul, 'onder_doel' een voorraad onder de
    doelvoorraad (lijn 05): dezelfde twee grenzen als de tellers bij
    scenario's (``ui/scenario_kpis.py``). Maanden zonder tekort staan er niet
    in. ``materials`` beperkt het antwoord tot die producten.
    """
    data = getattr(engine, 'data', None)
    periods = list(getattr(data, 'periods', None) or [])
    results = getattr(engine, 'results', None) or {}
    wanted = None if materials is None else {str(m) for m in materials}

    def number(value):
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        return value if value == value and value not in (float('inf'), float('-inf')) else None

    targets = {str(row.material_number): (row.values or {})
               for row in results.get(LineType.MIN_TARGET_STOCK.value, [])}
    flags: dict = {}
    for row in results.get(LineType.INVENTORY.value, []):
        material = str(row.material_number)
        if wanted is not None and material not in wanted:
            continue
        target = targets.get(material)
        for period in periods:
            stock = number((row.values or {}).get(period))
            if stock is None:
                continue
            minimum = number(target.get(period)) if target is not None else None
            if stock < 0:
                level = 'tekort'
            elif minimum is not None and stock < minimum - 1e-9:
                level = 'onder_doel'
            else:
                continue
            flags.setdefault(material, {})[period] = {
                'level': level, 'stock': round(stock, 2) + 0.0,
                'target': round(minimum, 2) + 0.0 if minimum is not None else None}
    return flags


def uom_suspects_payload(engine) -> dict:
    """UoM-guard state for the frontend confirmation dialog.

    Suspects/warnings come from the engine's loaded data (modules/uom_guard),
    annotated with the stored installation-wide decisions (ui/uom_store):
    confirmed factors, and dismissals so the dialog never re-asks an
    answered question.
    """
    from ui import uom_store
    data = getattr(engine, 'data', None) if engine is not None else None
    dismissed = uom_store.get_dismissed()
    suspects = []
    for s in (getattr(data, 'uom_suspects', None) or []):
        entry = s.to_dict()
        entry['dismissed'] = bool(dismissed.get(s.component_material))
        suspects.append(entry)
    return {
        'suspects': suspects,
        'open_suspects': sum(1 for s in suspects if not s['dismissed']),
        'recipe_warnings': [w.to_dict() for w in (getattr(data, 'uom_recipe_warnings', None) or [])],
        'applied': [
            {'component': component, 'factor': factor, 'rows': rows}
            for component, factor, rows in (getattr(data, 'uom_overrides_applied', None) or [])
        ],
        'overrides': uom_store.get_confirmed_overrides(),
        'dismissed': sorted(dismissed),
        # Who decided, when, and the label of the unit (docs/wizard-aanpassingen.md).
        'notes': uom_store.get_notes(),
        # Componenten waarvan de dosering na conversie < 0.1 g/ton uitkomt:
        # sterk signaal dat de bron intussen zelf gecorrigeerd is en de
        # opgeslagen factor dubbelop werkt. Console-only was onzichtbaar.
        'double_conversion': list(getattr(data, 'uom_double_warnings', None) or []),
    }


def value_results_payload(engine) -> dict:
    value_results = {
        lt: [row_payload(row) for row in rows]
        for lt, rows in (getattr(engine, 'value_results', {}) or {}).items()
    }
    return {
        'value_results': value_results,
        'consolidation': value_results.get(LineType.CONSOLIDATION.value, []),
    }


def planning_value_payload(engine) -> dict:
    return {
        'periods': list(getattr(engine.data, 'periods', []) or []),
        'results': {
            lt: [row_payload(row) for row in rows]
            for lt, rows in (getattr(engine, 'results', {}) or {}).items()
        },
        **value_results_payload(engine),
        **moq_warnings_payload(engine),
    }


def json_safe(value):
    """Convert row payloads to plain JSON types.

    Some test doubles and optional model fields can contain objects such as
    MagicMock. API responses should stay serializable even when an optional
    display-only field has an unexpected object value.
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')):
            return None
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(json_safe(k)): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(v) for v in value]
    if isinstance(value, Enum):
        return json_safe(value.value)
    try:
        item = value.item
    except AttributeError:
        item = None
    if callable(item):
        try:
            return json_safe(item())
        except Exception:
            pass
    return str(value)


def row_payload(row) -> dict:
    payload = json_safe(row.to_dict())
    # Aux columns leave the API as canonical STRINGS. Numeric aux values
    # (0, 150.0) serialized as JSON numbers before, and every falsy-zero
    # `aux || ''` in the frontend then built a different edit key than the
    # backend ('' vs '0') — an undone edit resurrected after restart.
    payload['aux_column'] = aux_str(payload.get('aux_column'))
    payload['aux_2_column'] = aux_str(payload.get('aux_2_column'))
    return payload
