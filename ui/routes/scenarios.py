"""Scenario save/load/compare routes."""

import copy
import json
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Callable

from flask import Blueprint, jsonify, request, send_file

from ui.changeover_sequences import copy_month_sequences
from ui.serializers import row_payload
from modules.models import LineType
from ui.replay import recalculate_fte_results
from ui.state_snapshot import (
    apply_machine_overrides,
    restore_engine_state,
    restore_machines_from_snapshot,
    snapshot_engine_state,
)
from ui.locks import engine_rebuild_lock
from ui.volume_change import SHIFT_HOURS_LOOKUP_FALLBACK
from ui.workbench_state import master_content as engine_master_content
from ui.workbench_state import snapshot as workbench_snapshot

# Line types whose pending edits live in sess['capacity_overrides'] —
# must match the branches in ui.volume_change.apply_volume_change.
_CAPACITY_OVERRIDE_LINE_TYPES = {
    LineType.CAPACITY_UTILIZATION.value,
    LineType.AVAILABLE_CAPACITY.value,
    LineType.SHIFT_AVAILABILITY.value,
    LineType.FTE_REQUIREMENTS.value,
}


def derive_override_stores(pending_edits: dict) -> tuple[dict, dict]:
    """Re-derive capacity_overrides / inventory_overrides from pending_edits.

    Scenario load replaces pending_edits wholesale; the override stores must
    follow, or the next recalc resurrects edits the scenario doesn't contain
    (and live state diverges from what replay produces after a restart).
    """
    capacity: dict = {}
    inventory: dict = {}
    for key, edit in (pending_edits or {}).items():
        parts = key.split('||')
        if len(parts) != 4:
            continue
        lt, mat, _aux, period = parts
        try:
            val = float(edit.get('new_value', 0))
        except (TypeError, ValueError):
            continue
        if lt in _CAPACITY_OVERRIDE_LINE_TYPES:
            capacity.setdefault(lt, {}).setdefault(mat, {})[period] = val
        elif lt == LineType.INVENTORY.value and period == 'starting_stock':
            inventory[mat] = val
    return capacity, inventory


def _scenario_valuation_params(current_engine, global_config: dict) -> dict:
    """Valuation parameters of the engine a scenario is saved from; the
    global mirror only when the engine carries none."""
    vp = getattr(getattr(current_engine, 'data', None), 'valuation_params', None)
    if vp is None:
        return {str(k): float(v) for k, v in (global_config.get('valuation_params') or {}).items()}
    return {
        '1': float(vp.direct_fte_cost_per_month),
        '2': float(vp.indirect_fte_cost_per_month),
        '3': float(vp.overhead_cost_per_month),
        '4': float(vp.sga_cost_per_month),
        '5': float(vp.depreciation_per_year),
        '6': float(vp.net_book_value),
        '7': float(vp.days_sales_outstanding),
        '8': float(vp.days_payable_outstanding),
    }


def _scenario_pap(current_engine, global_config: dict, format_pap) -> str:
    """PAP split of the engine a scenario is saved from, in the config-string
    form scenarios store; the global mirror only when the engine has none."""
    pap = getattr(getattr(current_engine, 'data', None), 'purchased_and_produced', None)
    if not isinstance(pap, dict):
        return global_config.get('purchased_and_produced', '')
    return format_pap(pap)


def _row_snapshot(row, with_edits: bool) -> dict:
    return {
        'material_number': row.material_number,
        'material_name': row.material_name,
        'product_type': row.product_type,
        'product_family': row.product_family,
        'spc_product': row.spc_product,
        'product_cluster': row.product_cluster,
        'product_name': row.product_name,
        'line_type': row.line_type,
        'aux_column': row.aux_column,
        'aux_2_column': row.aux_2_column,
        'starting_stock': row.starting_stock,
        'values': dict(row.values),
        'manual_edits': ({period: dict(edit) for period, edit in row.manual_edits.items()}
                         if with_edits else {}),
    }


def snapshot_engine_results(engine) -> tuple:
    """(results, value_results, manual edit count) of an engine, in the shape
    a saved scenario stores. Used for saving and for the live column of the
    scenario comparison, so both are read the same way."""
    results = {lt: [_row_snapshot(r, True) for r in rows] for lt, rows in engine.results.items()}
    values = {lt: [_row_snapshot(r, False) for r in rows]
              for lt, rows in (engine.value_results or {}).items()}
    edits = sum(len(r.manual_edits) for rows in engine.results.values() for r in rows)
    return results, values, edits


def _engine_master_version(engine):
    """The master-data version THIS engine was calculated from (not the one
    in the store now). None without app master data, or for an engine built
    before this was recorded."""
    source = getattr(engine, '_resolved_master_source', None)
    return getattr(source, 'version', None)


def _engine_unlimited_machines(engine) -> list:
    """Machines with unlimited capacity (Config MachineUnlimitedCapacity):
    their utilization is always 1.0 and does not belong in the ranking."""
    config = getattr(getattr(engine, 'data', None), 'config', None)
    return sorted(str(m) for m in (getattr(config, 'unlimited_capacity_machine', None) or []))


# A comparison shows at most this many columns, the live plan included.
MAX_COMPARE_COLUMNS = 4


def _added_products_warnings(sc: dict, sess: dict) -> list:
    """Dutch warnings when a scenario's dynamic products no longer match the
    session's. Loading does not restore products (that would be a structural
    rebuild); edits on missing products are skipped at replay, so say so
    instead of failing silently. Scenarios saved before this field existed
    (None) yield no warning."""
    saved = sc.get('added_products')
    if saved is None:
        return []
    saved_numbers = {str(p.get('material_number')) for p in saved}
    current_numbers = {str(p.get('material_number'))
                       for p in (sess.get('added_products') or [])}
    # Naar de bronbestanden geschreven producten staan niet meer in de lijst van
    # de instantie, maar wel in haar bestanden: die ontbreken niet
    # (docs/producten-naar-bronbestanden.md).
    written = {str(p.get('material_number'))
               for record in ((sess.get('metadata') or {}).get('written_products') or [])
               for p in (record.get('products') or [])}
    missing = sorted(saved_numbers - current_numbers - written)
    extra = sorted(current_numbers - saved_numbers)
    if not missing and not extra:
        return []
    parts = []
    if missing:
        parts.append(f"ontbreekt in de sessie: {', '.join(missing)}")
    if extra:
        parts.append(f"niet in het scenario: {', '.join(extra)}")
    return [
        'Dit scenario is opgeslagen met andere dynamische producten ('
        + '; '.join(parts) + '). Bewerkingen op ontbrekende producten worden '
        'overgeslagen; voeg de producten toe of verwijder ze om de planning '
        'kloppend te maken.'
    ]


# What loading a scenario changes on the session (see load_scenario).
_LOAD_SESSION_KEYS = (
    'pending_edits', 'value_aux_overrides', 'capacity_overrides', 'inventory_overrides',
    'undo_stack', 'redo_stack', 'machine_undo', 'machine_redo', 'machine_overrides',
    'active_combinations', 'fte_norm_overrides', 'changeover_overrides', 'changeover_sequences',
    'changeover_month_sequences', 'purchased_and_produced',
)


def create_scenarios_blueprint(
    scenarios: dict,
    sessions: dict,
    get_active_session_id: Callable[[], str | None],
    get_active: Callable[[], tuple],
    global_config: dict,
    export_dir: Callable[[], object],
    build_pending_edits_from_results_snapshot: Callable[[dict], dict],
    planning_row_from_snapshot: Callable[..., object],
    rebuild_volume_caches_from_results: Callable[[object], None],
    valuation_params_from_config: Callable[[object], object],
    parse_purchased_and_produced: Callable[[object], dict],
    format_purchased_and_produced: Callable[[dict], str],
    row_key_from_obj: Callable[[object], tuple],
) -> Blueprint:
    bp = Blueprint('scenarios', __name__)

    @bp.route('/api/scenarios', methods=['GET'])
    def list_scenarios():
        """List saved scenarios for the active session."""
        active_session_id = get_active_session_id()
        result = [
            {
                'id': sid,
                'name': sc['name'],
                'session_id': sc['session_id'],
                'timestamp': sc['timestamp'],
                'edit_count': sc['edit_count'],
            }
            for sid, sc in scenarios.items()
            if sc['session_id'] == active_session_id
        ]
        result.sort(key=lambda x: x['timestamp'])
        return jsonify({'scenarios': result})

    @bp.route('/api/scenarios/save', methods=['POST'])
    def save_scenario():
        """Deep-copy current volumes + cascaded values into a named scenario."""
        # One session for the whole request: asking "which session is active?"
        # a second time could pair this engine's rows with the edits and
        # workbench inputs of a session switched to in between.
        active_session_id = get_active_session_id()
        active_session = sessions.get(active_session_id) if active_session_id else None
        current_engine = (active_session or {}).get('engine')
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        req = request.get_json() or {}
        name = req.get('name', '').strip()
        if not name:
            return jsonify({'error': 'Scenario name is required'}), 400

        results_snapshot, value_snapshot, total_edits = snapshot_engine_results(current_engine)

        pending_snapshot = json.loads(json.dumps(active_session.get('pending_edits', {})))
        if not pending_snapshot:
            pending_snapshot = build_pending_edits_from_results_snapshot(results_snapshot)

        scenario_id = str(uuid.uuid4())
        scenarios[scenario_id] = {
            'id': scenario_id,
            'name': name,
            'session_id': active_session_id,
            'timestamp': datetime.now().isoformat(),
            'edit_count': total_edits,
            # Horizon and master-data version this scenario was calculated on:
            # the comparison shows deltas only for the same horizon, and can
            # say whether a scenario rests on older master data.
            'periods': list(getattr(getattr(current_engine, 'data', None), 'periods', None) or []),
            'master_version': _engine_master_version(current_engine),
            'master_content': engine_master_content(current_engine),
            'unlimited_machines': _engine_unlimited_machines(current_engine),
            'results': results_snapshot,
            'value_results': value_snapshot,
            'pending_edits': pending_snapshot,
            'value_aux_overrides': json.loads(json.dumps(active_session.get('value_aux_overrides', {}))),
            # VP and PAP from the ENGINE whose results are recorded above, not
            # from the global mirror: the mirror lags after deleting the active
            # instance and after upload+calculate, and the scenario then stored
            # another instance's VP/PAP (loading wrote them into this engine;
            # BUGS.md M14).
            'valuation_params': _scenario_valuation_params(current_engine, global_config),
            'purchased_and_produced': _scenario_pap(
                current_engine, global_config, format_purchased_and_produced),
            # Machine-overrides (OEE, beschikbaarheid, ploeguren) horen bij de
            # scenario-staat: zonder dit veld gaven twee scenario's na een
            # herbouw dezelfde capaciteit, want de overrides bleven van de
            # sessie. Combinaties (F2-CF) zijn om dezelfde reden scenario-staat.
            'machine_overrides': json.loads(json.dumps(
                active_session.get('machine_overrides') or {})),
            'active_combinations': list(active_session.get('active_combinations') or []),
            'fte_norm_overrides': dict(active_session.get('fte_norm_overrides') or {}),
            # What the workbench shows for these rows, with the staffing norms
            # and labour rates of this moment: the comparison reads it and
            # recalculates nothing. None when the workbench cannot run here.
            'fte_workbench': workbench_snapshot(current_engine),
            'changeover_overrides': dict(active_session.get('changeover_overrides') or {}),
            'changeover_sequences': {k: list(v) for k, v in (active_session.get('changeover_sequences') or {}).items()},
            'changeover_month_sequences': copy_month_sequences(active_session.get('changeover_month_sequences')),
            # Dynamic products active at save time (Fase 3). Loading does NOT
            # restore them (that would be a structural rebuild) — the list is
            # recorded so load can WARN when it no longer matches the session.
            'added_products': json.loads(json.dumps(
                active_session.get('added_products') or [])),
        }
        return jsonify({'success': True, 'scenario_id': scenario_id, 'name': name, 'edit_count': total_edits})

    @bp.route('/api/scenarios/load', methods=['POST'])
    def load_scenario():
        """Restore a saved scenario into the active engine: all of it, or nothing."""
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        req = request.get_json() or {}
        scenario_id = req.get('scenario_id', '')
        if not scenario_id or scenario_id not in scenarios:
            return jsonify({'error': 'Scenario not found'}), 404

        sc = scenarios[scenario_id]
        # The session of the engine read above, not a second question which
        # session is active: a switch in between would load another session's
        # scenario into this one (review round 2, R5).
        if sc['session_id'] != (sess or {}).get('id'):
            return jsonify({'error': 'Scenario belongs to a different session'}), 403

        # Loading changes the engine, the session and the shared config step
        # by step. A failure in a later step (valuation parameters, machines,
        # the workbench) left the session half restored with nothing to go
        # back to (N21): now everything is put back as it was.
        # Under the lock of every full rebuild: a rebuild in between would swap
        # the session's engine while this one is being restored (R6).
        with engine_rebuild_lock:
            engine_before = snapshot_engine_state(current_engine, SHIFT_HOURS_LOOKUP_FALLBACK)
            session_before = {key: copy.deepcopy(sess[key]) for key in _LOAD_SESSION_KEYS if key in sess}
            global_before = {key: copy.deepcopy(global_config.get(key))
                             for key in ('valuation_params', 'purchased_and_produced')}
            # The workbench recalculation assigns new objects (it never edits
            # them in place), so the references are what there is to put back.
            fte_before = (getattr(current_engine, 'fte_results', None),
                          getattr(current_engine, 'fte_engine', None))
            try:
                return _load_scenario_into(sess, current_engine, sc, scenario_id)
            except Exception as exc:
                restore_engine_state(current_engine, engine_before, global_config)
                for key in _LOAD_SESSION_KEYS:
                    sess.pop(key, None)
                sess.update(session_before)
                for key, value in global_before.items():
                    if value is None:
                        global_config.pop(key, None)
                    else:
                        global_config[key] = value
                current_engine.fte_results, current_engine.fte_engine = fte_before
                return jsonify({'error': ('Laden mislukt; de stand van voor het laden is teruggezet. '
                                          f'({exc})')}), 500

    def _load_scenario_into(sess, current_engine, sc, scenario_id):
        restored_results = {}
        for line_type, snap_rows in (sc.get('results') or {}).items():
            restored_results[line_type] = [
                planning_row_from_snapshot(snap, fallback_line_type=line_type)
                for snap in (snap_rows or [])
            ]
        for line_type in current_engine.results.keys():
            restored_results.setdefault(line_type, [])
        current_engine.results = restored_results

        restored_value_results = {}
        for line_type, snap_rows in (sc.get('value_results') or {}).items():
            restored_value_results[line_type] = [
                planning_row_from_snapshot(snap, fallback_line_type=line_type)
                for snap in (snap_rows or [])
            ]
        for line_type in current_engine.value_results.keys():
            restored_value_results.setdefault(line_type, [])
        current_engine.value_results = restored_value_results

        restored_pending = json.loads(json.dumps(sc.get('pending_edits', {})))
        if not restored_pending:
            restored_pending = build_pending_edits_from_results_snapshot(sc.get('results', {}))
        sess['pending_edits'] = restored_pending
        sess['value_aux_overrides'] = json.loads(json.dumps(sc.get('value_aux_overrides', {})))
        # The override stores must track the restored pending_edits, or stale
        # entries from pre-load edits get re-applied on the next recalc.
        sess['capacity_overrides'], sess['inventory_overrides'] = derive_override_stores(restored_pending)
        sess['undo_stack'] = []
        sess['redo_stack'] = []
        # Ook de MACHINE-historie: die verwijst naar waarden van vóór het
        # laden. Eén klik op machine-undo zette anders een OEE terug die het
        # geladen scenario juist niet heeft — dezelfde regel die
        # /api/machines/reset en install_clean_engine_baseline al hanteren.
        sess['machine_undo'] = []
        sess['machine_redo'] = []
        rebuild_volume_caches_from_results(current_engine)

        # Machine-overrides en actieve combinaties horen bij het scenario.
        # Een scenario van vóór dit veld weet het niet: die overrides dan
        # WISSEN zou stil capaciteit veranderen bij de eerstvolgende herbouw,
        # dus behouden we ze en zeggen we het erbij.
        legacy_scenario_warning = None
        if 'machine_overrides' in sc:
            sess['machine_overrides'] = json.loads(json.dumps(sc.get('machine_overrides') or {}))
            # EERST terug naar de schone baseline, dan pas de set van het
            # scenario toepassen. apply_machine_overrides raakt alleen de
            # machines die IN de set zitten, dus zonder deze stap bleef een
            # live verlaagde OEE staan bij een scenario dat 'geen overrides'
            # zegt — met een sessie die dat ook beweert, en een save die de
            # oude waarde daarna weer als override wegschrijft.
            restore_machines_from_snapshot(current_engine, sess.get('reset_baseline') or {})
            apply_machine_overrides(current_engine, sess['machine_overrides'])
        elif sess.get('machine_overrides'):
            legacy_scenario_warning = (
                'Dit scenario is opgeslagen voordat machine-overrides werden '
                'meegeschreven. De huidige overrides (OEE, beschikbaarheid, '
                'ploeguren) blijven actief en kunnen afwijken van het scenario.')
        sess['active_combinations'] = list(sc.get('active_combinations') or [])
        sess['fte_norm_overrides'] = dict(sc.get('fte_norm_overrides') or {})
        sess['changeover_overrides'] = dict(sc.get('changeover_overrides') or {})
        sess['changeover_sequences'] = {k: list(v) for k, v in (sc.get('changeover_sequences') or {}).items()}
        # Een scenario van vóór de volgorde per maand heeft het veld niet:
        # dan gelden er geen maandafwijkingen, zoals toen het bewaard werd.
        sess['changeover_month_sequences'] = copy_month_sequences(sc.get('changeover_month_sequences'))

        sc_vp = sc.get('valuation_params')
        restored_vp = None
        if sc_vp and getattr(current_engine, 'data', None) is not None:
            current_engine.data.valuation_params = valuation_params_from_config(sc_vp)
            global_config['valuation_params'] = {str(k): float(v) for k, v in sc_vp.items()}
            restored_vp = sc_vp

        sc_pap = sc.get('purchased_and_produced')
        if sc_pap is not None and getattr(current_engine, 'data', None) is not None:
            pap_dict = parse_purchased_and_produced(sc_pap) if isinstance(sc_pap, str) else dict(sc_pap)
            current_engine.data.purchased_and_produced = pap_dict
            global_config['purchased_and_produced'] = format_purchased_and_produced(pap_dict)
            # The session field is what every rebuild reads (N1): without it a
            # rebuild brought back the PAP from before the load.
            sess['purchased_and_produced'] = global_config['purchased_and_produced']

        # De werkbank leest de (nu herstelde) regels; zonder deze herberekening
        # bleef het tabblad Capaciteit & FTE op de vorige scenario-stand staan.
        recalculate_fte_results(current_engine, sess)

        results_dict = {
            line_type: [row_payload(row) for row in rows]
            for line_type, rows in current_engine.results.items()
        }
        value_results_dict = {
            line_type: [row_payload(row) for row in rows]
            for line_type, rows in current_engine.value_results.items()
        }
        consolidation = [
            row_payload(row)
            for row in current_engine.value_results.get(LineType.CONSOLIDATION.value, [])
        ]

        baseline = sess.get('reset_baseline')
        baseline_results = None
        baseline_value_results = None
        if baseline:
            if baseline.get('results'):
                baseline_results = {
                    line_type: [{
                        'material_number': row.get('material_number', ''),
                        'aux_column': row.get('aux_column', ''),
                        'values': row.get('values', {}),
                    } for row in rows]
                    for line_type, rows in baseline['results'].items()
                }
            if baseline.get('value_results'):
                baseline_value_results = {
                    line_type: [{
                        'material_number': row.get('material_number', ''),
                        'aux_column': row.get('aux_column', ''),
                        'values': row.get('values', {}),
                    } for row in rows]
                    for line_type, rows in baseline['value_results'].items()
                }

        resp = {
            'success': True,
            'scenario_id': scenario_id,
            'name': sc['name'],
            'results': results_dict,
            'value_results': value_results_dict,
            'consolidation': consolidation,
            'pending_edits': sess.get('pending_edits', {}),
            'value_aux_overrides': sess.get('value_aux_overrides', {}),
        }
        warnings = _added_products_warnings(sc, sess)
        if legacy_scenario_warning:
            warnings.append(legacy_scenario_warning)
        if warnings:
            resp['warnings'] = warnings
        if restored_vp is not None:
            resp['restored_valuation_params'] = restored_vp
        if baseline_results:
            resp['baseline_results'] = baseline_results
        if baseline_value_results:
            resp['baseline_value_results'] = baseline_value_results
        return jsonify(resp)

    @bp.route('/api/scenarios/<scenario_id>', methods=['DELETE'])
    def delete_scenario(scenario_id):
        if scenario_id not in scenarios:
            return jsonify({'error': 'Scenario not found'}), 404
        if scenarios[scenario_id]['session_id'] != get_active_session_id():
            return jsonify({'error': 'Scenario belongs to a different session'}), 403
        del scenarios[scenario_id]
        return jsonify({'success': True})

    @bp.route('/api/scenarios/compare', methods=['POST'])
    def compare_scenarios():
        req = request.get_json() or {}
        id_a = req.get('scenario_a_id', '')
        id_b = req.get('scenario_b_id', '')
        if id_a not in scenarios or id_b not in scenarios:
            return jsonify({'error': 'Scenario not found'}), 404
        sc_a = scenarios[id_a]
        sc_b = scenarios[id_b]
        if sc_a['session_id'] != get_active_session_id() or sc_b['session_id'] != get_active_session_id():
            return jsonify({'error': 'Scenarios belong to a different session'}), 403

        diff_rows = _build_diff_rows(sc_a['results'], sc_b['results'], row_key_from_obj)

        def _sum_diff(line_type):
            rows = [row for row in diff_rows if row['line_type'] == line_type]
            first = sc_a['results'].get(line_type, [])
            periods = list(first[0].get('values', {}).keys()) if first else []
            return {period: round(sum(row['diff'].get(period, 0) for row in rows), 2) for period in periods}

        summary = {
            'scenario_a_name': sc_a['name'],
            'scenario_b_name': sc_b['name'],
            'total_demand_diff': _sum_diff('03. Total demand'),
            'inventory_diff': _sum_diff('04. Inventory'),
            'changed_rows': len(diff_rows),
        }
        return jsonify({'summary': summary, 'rows': diff_rows})

    @bp.route('/api/scenarios/kpis', methods=['POST'])
    def scenario_kpis():
        """Key figures of up to four columns side by side: saved scenarios of
        the active session and/or its current plan. The first column is the
        base."""
        from ui.locks import engine_rebuild_lock
        from ui.scenario_kpis import compare

        req = request.get_json(silent=True)
        if not isinstance(req, dict):
            return jsonify({'error': 'Verwacht een JSON-object.'}), 400
        ids = req.get('scenario_ids', [])
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return jsonify({'error': 'scenario_ids moet een lijst zijn.'}), 400
        include_current = req.get('include_current', False)
        if not isinstance(include_current, bool):
            return jsonify({'error': 'include_current moet true of false zijn.'}), 400
        base = req.get('base')
        if base is not None and base != 'current':
            return jsonify({'error': 'base mag alleen "current" zijn; anders is het eerste scenario de basis.'}), 400
        if base == 'current' and not include_current:
            return jsonify({'error': 'base "current" vraagt include_current: true.'}), 400
        current_first = base == 'current'
        if len(ids) + (1 if include_current else 0) < 2:
            return jsonify({'error': 'Kies minstens twee kolommen om te vergelijken.'}), 400
        if len(ids) + (1 if include_current else 0) > MAX_COMPARE_COLUMNS:
            return jsonify({'error': f'Maximaal {MAX_COMPARE_COLUMNS} kolommen, de huidige stand meegeteld.'}), 400
        if len(set(ids)) != len(ids):
            return jsonify({'error': 'Elk scenario mag maar één keer voorkomen.'}), 400
        # One session for the whole request. A session switch does not take
        # the rebuild lock, so asking "which session is active?" again later
        # could pair this session's scenarios with another session's live
        # plan. The session is read once and addressed directly from here on.
        active_session_id = get_active_session_id()
        sess = sessions.get(active_session_id) if active_session_id else None
        columns = []
        for sid in ids:
            sc = scenarios.get(sid)
            if sc is None:
                return jsonify({'error': 'Scenario not found'}), 404
            if sc.get('session_id') != active_session_id:
                return jsonify({'error': 'Scenarios belong to a different session'}), 403
            columns.append({**sc, 'id': sid})
        engine_now = (sess or {}).get('engine')
        if include_current:
            # Under the rebuild lock: a rebuild of this session cannot swap its
            # engine while the rows and inputs are read.
            with engine_rebuild_lock:
                current_engine = (sess or {}).get('engine')
                engine_now = current_engine
                if current_engine is None:
                    return jsonify({'error': 'De huidige stand is nog niet doorgerekend.'}), 400
                results, values, edits = snapshot_engine_results(current_engine)
                live = {
                    'id': 'current', 'name': 'Huidige stand', 'is_current': True,
                    'timestamp': datetime.now().isoformat(timespec='seconds'),
                    'edit_count': edits,
                    'periods': list(getattr(current_engine.data, 'periods', None) or []),
                    'master_version': _engine_master_version(current_engine),
                    'master_content': engine_master_content(current_engine),
                    'unlimited_machines': _engine_unlimited_machines(current_engine),
                    'results': results, 'value_results': values,
                    'pending_edits': json.loads(json.dumps((sess or {}).get('pending_edits') or {})),
                    'machine_overrides': json.loads(json.dumps((sess or {}).get('machine_overrides') or {})),
                    'active_combinations': list((sess or {}).get('active_combinations') or []),
                    'fte_norm_overrides': dict((sess or {}).get('fte_norm_overrides') or {}),
                    'fte_workbench': workbench_snapshot(current_engine),
                    'valuation_params': _scenario_valuation_params(current_engine, global_config),
                    'purchased_and_produced': _scenario_pap(
                        current_engine, global_config, format_purchased_and_produced),
                }
            if current_first:
                columns.insert(0, live)
            else:
                columns.append(live)
        # Scenarios saved before the unlimited-capacity machines were recorded:
        # this session's current list is the best available (it rarely
        # changes); without an engine there is none.
        fallback_unlimited = _engine_unlimited_machines(engine_now) if engine_now is not None else []
        for column in columns:
            if 'unlimited_machines' not in column:
                column['unlimited_machines'] = fallback_unlimited
                column['unlimited_assumed'] = True
        return jsonify(compare(columns))

    @bp.route('/api/scenarios/compare/export')
    def export_scenario_comparison():
        id_a = request.args.get('a', '')
        id_b = request.args.get('b', '')
        if id_a not in scenarios or id_b not in scenarios:
            return jsonify({'error': 'Scenario not found'}), 404
        sc_a = scenarios[id_a]
        sc_b = scenarios[id_b]
        if sc_a['session_id'] != get_active_session_id() or sc_b['session_id'] != get_active_session_id():
            return jsonify({'error': 'Scenarios belong to a different session'}), 403

        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        green_fill = PatternFill(start_color='C6EFCE', end_color='C6EFCE', fill_type='solid')
        red_fill = PatternFill(start_color='FFC7CE', end_color='FFC7CE', fill_type='solid')
        grey_fill = PatternFill(start_color='D9D9D9', end_color='D9D9D9', fill_type='solid')
        header_fill = PatternFill(start_color='1F3864', end_color='1F3864', fill_type='solid')
        row_a_fill = PatternFill(start_color='EBF3FB', end_color='EBF3FB', fill_type='solid')
        row_b_fill = PatternFill(start_color='FEF9EE', end_color='FEF9EE', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')
        bold_font = Font(bold=True)

        def _write_sheet(ws, diff_rows):
            if not diff_rows:
                ws.append(['No differences found.'])
                return
            periods = list(diff_rows[0]['values_a'].keys())
            headers = ['Material Number', 'Material Name', 'Line Type', 'Row'] + periods + ['Total Diff']
            ws.append(headers)
            for cell in ws[1]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal='center')

            for diff_row in diff_rows:
                mat = diff_row['material_number']
                name = diff_row['material_name']
                line_type = diff_row['line_type']
                values_a = diff_row['values_a']
                values_b = diff_row['values_b']
                diff = diff_row['diff']

                row_a_data = [mat, name, line_type, sc_a['name']]
                row_a_data += [values_a.get(period, 0) for period in periods]
                row_a_data += [round(sum(values_a.get(period, 0) for period in periods), 2)]
                ws.append(row_a_data)
                for cell in ws[ws.max_row]:
                    cell.fill = row_a_fill

                row_b_data = [mat, name, line_type, sc_b['name']]
                row_b_data += [values_b.get(period, 0) for period in periods]
                row_b_data += [round(sum(values_b.get(period, 0) for period in periods), 2)]
                ws.append(row_b_data)
                for cell in ws[ws.max_row]:
                    cell.fill = row_b_fill

                total_diff = round(sum(diff.get(period, 0) for period in periods), 2)
                diff_data = [mat, name, line_type, 'Diff (A-B)']
                diff_data += [diff.get(period, 0) for period in periods]
                diff_data += [total_diff]
                ws.append(diff_data)
                diff_excel_row = ws.max_row
                for col_idx, period in enumerate(periods, start=5):
                    cell = ws.cell(row=diff_excel_row, column=col_idx)
                    cell.font = bold_font
                    value = diff.get(period, 0)
                    if value > 0.01:
                        cell.fill = green_fill
                    elif value < -0.01:
                        cell.fill = red_fill

                total_cell = ws.cell(row=diff_excel_row, column=len(headers))
                total_cell.font = bold_font
                if total_diff > 0.01:
                    total_cell.fill = green_fill
                elif total_diff < -0.01:
                    total_cell.fill = red_fill

                ws.append([''] * len(headers))
                for cell in ws[ws.max_row]:
                    cell.fill = grey_fill

            for col_idx in range(1, 5):
                max_len = max(
                    (len(str(ws.cell(row_idx, col_idx).value or '')) for row_idx in range(1, ws.max_row + 1)),
                    default=10,
                )
                ws.column_dimensions[get_column_letter(col_idx)].width = min(max_len + 2, 40)

        wb = openpyxl.Workbook()
        ws_vol = wb.active
        ws_vol.title = 'Volume Comparison'
        vol_diff = _build_diff_rows(sc_a['results'], sc_b['results'], row_key_from_obj, include_name=True)
        _write_sheet(ws_vol, vol_diff)

        ws_val = wb.create_sheet('Value Comparison')
        val_diff = _build_diff_rows(
            sc_a.get('value_results', {}),
            sc_b.get('value_results', {}),
            row_key_from_obj,
            include_name=True,
        )
        _write_sheet(ws_val, val_diff)

        out_dir = export_dir()
        out_dir.mkdir(exist_ok=True)
        safe_a = ''.join(c for c in sc_a['name'] if c.isalnum() or c in ' _-')[:30]
        safe_b = ''.join(c for c in sc_b['name'] if c.isalnum() or c in ' _-')[:30]
        filename = f'Comparison_{safe_a}_vs_{safe_b}.xlsx'
        export_path = out_dir / filename
        wb.save(str(export_path))
        return send_file(str(export_path), as_attachment=True, download_name=filename)

    return bp


def _build_diff_rows(res_a, res_b, row_key_from_obj, include_name=False):
    rows = []
    for line_type, rows_a in res_a.items():
        rows_b_map = defaultdict(list)
        for row in res_b.get(line_type, []):
            rows_b_map[row_key_from_obj(row)].append(row)
        for row_a in rows_a:
            key = row_key_from_obj(row_a)
            bucket = rows_b_map.get(key, [])
            row_b = bucket.pop(0) if bucket else None
            if not row_b:
                continue
            diff = {
                period: round(row_a['values'].get(period, 0) - row_b['values'].get(period, 0), 4)
                for period in row_a['values']
            }
            if any(abs(value) > 0.01 for value in diff.values()):
                row = {
                    'material_number': row_a['material_number'],
                    'line_type': line_type,
                    'values_a': row_a['values'],
                    'values_b': row_b['values'],
                    'diff': diff,
                }
                if include_name:
                    row['material_name'] = row_a.get('material_name', '')
                rows.append(row)
    return rows
