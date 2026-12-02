"""Planning session management routes."""

import contextlib
import copy
import io
import uuid
from datetime import datetime
from typing import Callable

from flask import Blueprint, jsonify, request

from ui.changeover_sequences import copy_month_sequences
from ui.locks import serialized_with_rebuilds
from ui.parsers import format_purchased_and_produced


def _valuation_params_dict_from_engine(engine) -> dict | None:
    """Serializable VP dict from a live engine, or None when unavailable."""
    vp = getattr(getattr(engine, 'data', None), 'valuation_params', None)
    if vp is None:
        return None
    return {
        '1': vp.direct_fte_cost_per_month,
        '2': vp.indirect_fte_cost_per_month,
        '3': vp.overhead_cost_per_month,
        '4': vp.sga_cost_per_month,
        '5': vp.depreciation_per_year,
        '6': vp.net_book_value,
        '7': vp.days_sales_outstanding,
        '8': vp.days_payable_outstanding,
    }


def _pap_string_from_engine(engine) -> str | None:
    """Formatted purchased_and_produced string from a live engine, or None."""
    pap = getattr(getattr(engine, 'data', None), 'purchased_and_produced', None)
    if pap is None:
        return None
    return format_purchased_and_produced(pap)


def create_sessions_blueprint(
    sessions: dict,
    get_active_session_id: Callable[[], str | None],
    set_active_session_id: Callable[[str | None], None],
    get_active: Callable[[], tuple],
    global_config: dict,
    machine_overrides_from_engine: Callable[[dict, object], dict],
    save_sessions_to_disk: Callable[[], None],
    sync_global_config_from_engine: Callable[[object], None],
    build_clean_engine_for_session: Callable[..., object],
    install_clean_engine_baseline: Callable[[dict, object], None],
    replay_pending_edits: Callable[[dict, object], None],
    snapshot_has_manual_edits: Callable[[dict], bool],
    engine_has_manual_edits: Callable[[object], bool],
    app_context: Callable[[], contextlib.AbstractContextManager],
    start_session_warmup: Callable[[str], bool] | None = None,
    wait_for_session_warmup: Callable[[str, float], bool] | None = None,
) -> Blueprint:
    bp = Blueprint('sessions', __name__)

    def _session_is_calculated(sess: dict) -> bool:
        return sess.get('engine') is not None or sess.get('parameters') is not None

    def _session_restore_status(sess: dict) -> str:
        if sess.get('engine') is not None:
            return 'ready'
        return sess.get('restore_status') or ('cold' if sess.get('parameters') is not None else 'pending')

    def _session_meta_payload(sid: str, sess: dict, active_session_id: str | None = None) -> dict:
        meta = sess.get('metadata', {})
        site = meta.get('site', 'Unknown')
        planning_month = str(meta.get('planning_month', '')) or 'Unknown'
        return {
            'id': sid,
            'filename': sess.get('filename', ''),
            'custom_name': sess.get('custom_name'),
            'site': site,
            'planning_month': planning_month,
            'uploaded_at': sess.get('uploaded_at', ''),
            'calculated': _session_is_calculated(sess),
            'is_snapshot': sess.get('is_snapshot', False),
            'active': sid == active_session_id,
            'metadata': meta,
            'restore_status': _session_restore_status(sess),
            'restore_error': sess.get('restore_error'),
        }

    def _switch_payload(sid: str, sess: dict) -> dict:
        return {
            'success': True,
            'active_session_id': sid,
            'filename': sess.get('filename', ''),
            'custom_name': sess.get('custom_name'),
            'metadata': sess.get('metadata', {}),
            'calculated': sess.get('engine') is not None,
            'restore_status': _session_restore_status(sess),
            'restore_error': sess.get('restore_error'),
            'pending_edits': sess.get('pending_edits', {}),
            'value_aux_overrides': sess.get('value_aux_overrides', {}),
            'machine_overrides': sess.get('machine_overrides', {}),
            'parameters': sess.get('parameters', {}),
            'valuation_params': global_config.get('valuation_params', {}),
            'purchased_and_produced': global_config.get('purchased_and_produced', ''),
            # Banner/dropdown state for the switched-to session.
            'material_groups': list((sess.get('material_groups') or {}).values()),
            'active_material_group': sess.get('active_material_group'),
        }

    @bp.route('/api/sessions/snapshot', methods=['POST'])
    @serialized_with_rebuilds
    def snapshot_session():
        """Duplicate the active session, including all edits, as a named instance.

        Under the rebuild lock: a rebuild in progress (or a write to the source
        files, docs/producten-naar-bronbestanden.md) can have the session half
        switched, and a failed write removes the folder a copy would point at."""
        req = request.get_json() or {}
        name = req.get('name', '').strip()
        if not name:
            return jsonify({'error': 'Name cannot be empty'}), 400

        sess, _ = get_active()
        if sess is None:
            return jsonify({'error': 'No active session'}), 400

        new_id = str(uuid.uuid4())
        # '' from a live engine means PAP was deliberately cleared — must not
        # fall through to the session's stale pre-clear value; only None (no
        # live engine) falls back.
        live_pap = _pap_string_from_engine(sess.get('engine'))
        new_sess = {
            'id': new_id,
            'file_path': sess.get('file_path', ''),
            'extract_files': sess.get('extract_files'),
            'filename': sess.get('filename', ''),
            'custom_name': name,
            'is_snapshot': True,
            'engine': None,
            'value_results': copy.deepcopy(sess.get('value_results', {})),
            'metadata': copy.deepcopy(sess.get('metadata', {})),
            'uploaded_at': datetime.now().isoformat(),
            'parameters': copy.deepcopy(sess.get('parameters')),
            'pending_edits': copy.deepcopy(sess.get('pending_edits', {})),
            'value_aux_overrides': copy.deepcopy(sess.get('value_aux_overrides', {})),
            # Prefer the LIVE engine values: uploads never set the session
            # fields, so falling back to sess/baseline would silently drop
            # edits made in the current run (same pattern as machine_overrides
            # below).
            'valuation_params': (
                _valuation_params_dict_from_engine(sess.get('engine'))
                or copy.deepcopy(
                    sess.get('valuation_params')
                    or (sess.get('reset_baseline') or {}).get('valuation_params')
                )
            ),
            'purchased_and_produced': (
                live_pap if live_pap is not None else sess.get('purchased_and_produced')
            ),
            'machine_overrides': (
                machine_overrides_from_engine(sess, sess.get('engine'))
                if sess.get('engine') is not None
                else copy.deepcopy(sess.get('machine_overrides', {}))
            ),
            # Actieve machinecombinaties (F2-CF) zijn dezelfde soort
            # wat-als-capaciteitsstaat als machine_overrides. Zonder deze regel
            # startte het duplicaat met een lege set: dezelfde naam, andere FTE,
            # andere loonkosten en een andere EBITDA dan de instantie waarvan
            # het een kopie heet te zijn — zonder melding.
            'active_combinations': list(
                getattr(sess.get('engine'), 'active_combinations', None)
                if sess.get('engine') is not None
                and getattr(sess.get('engine'), 'active_combinations', None) is not None
                else (sess.get('active_combinations') or [])
            ),
            'fte_norm_overrides': dict(
                getattr(sess.get('engine'), 'fte_norm_overrides', None)
                if sess.get('engine') is not None
                and getattr(sess.get('engine'), 'fte_norm_overrides', None) is not None
                else (sess.get('fte_norm_overrides') or {})
            ),
            'changeover_overrides': dict(sess.get('changeover_overrides') or {}),
            'changeover_sequences': {k: list(v) for k, v in (sess.get('changeover_sequences') or {}).items()},
            'changeover_month_sequences': copy_month_sequences(sess.get('changeover_month_sequences')),
            'reset_baseline': copy.deepcopy(sess.get('reset_baseline')),
            'forecast_defaults': copy.deepcopy(
                (getattr(sess.get('engine'), 'config_overrides', None) or {}).get('forecast_defaults')
                or sess.get('forecast_defaults') or {}
            ),
            # Added products (Fase 3) are session config like forecast_defaults:
            # a snapshot without them would rebuild WITHOUT the products and
            # silently skip every copied pending edit that references them.
            'added_products': copy.deepcopy(
                (getattr(sess.get('engine'), 'config_overrides', None) or {}).get('added_products')
                or sess.get('added_products') or []
            ),
            'comments': copy.deepcopy(sess.get('comments', {})),
            # Material groups travel with the instance (independent copies).
            'material_groups': copy.deepcopy(sess.get('material_groups', {})),
            'active_material_group': sess.get('active_material_group'),
            'undo_stack': [],
            'redo_stack': [],
            'restore_status': 'cold',
            'restore_error': None,
        }
        sessions[new_id] = new_sess
        if start_session_warmup is not None and new_sess.get('parameters') is not None:
            new_sess['restore_status'] = 'warming'
            try:
                if not start_session_warmup(new_id):
                    new_sess['restore_status'] = 'cold'
            except Exception as exc:
                new_sess['restore_status'] = 'failed'
                new_sess['restore_error'] = str(exc)
        save_sessions_to_disk()

        session_payload = _session_meta_payload(new_id, new_sess)
        session_payload['custom_name'] = name
        return jsonify({
            'success': True,
            'session': session_payload,
        })

    @bp.route('/api/sessions')
    def list_sessions():
        """Return all sessions grouped by year/month/site."""
        active_session_id = get_active_session_id()
        grouped: dict = {}
        for sid, sess in sessions.items():
            meta = sess.get('metadata', {})
            site = meta.get('site', 'Unknown')
            planning_month = str(meta.get('planning_month', '')) or 'Unknown'
            year = planning_month[:4] if len(planning_month) >= 4 else 'Unknown'
            month = planning_month[5:7] if len(planning_month) >= 7 else 'Unknown'
            key = f'{year}/{month}/{site}'
            grouped.setdefault(key, [])
            grouped[key].append(_session_meta_payload(sid, sess, active_session_id))
        return jsonify({'active_session_id': active_session_id, 'groups': grouped})

    @bp.route('/api/sessions/rename', methods=['POST'])
    def rename_session():
        data = request.get_json() or {}
        session_id = data.get('session_id', '')
        new_name = data.get('name', '').strip()
        if not session_id or session_id not in sessions:
            return jsonify({'error': 'Session not found'}), 404
        if not new_name:
            return jsonify({'error': 'Name cannot be empty'}), 400
        sessions[session_id]['custom_name'] = new_name
        save_sessions_to_disk()
        sess = sessions[session_id]
        return jsonify({
            'success': True,
            'session_id': session_id,
            'custom_name': new_name,
            'session': {
                'id': sess.get('id', session_id),
                'filename': sess.get('filename', ''),
                'custom_name': sess.get('custom_name'),
                'metadata': sess.get('metadata', {}),
                'uploaded_at': sess.get('uploaded_at', ''),
                'planning_month': (sess.get('metadata') or {}).get('planning_month', ''),
                'calculated': _session_is_calculated(sess),
                'restore_status': _session_restore_status(sess),
                'restore_error': sess.get('restore_error'),
            }
        })

    @bp.route('/api/sessions/switch', methods=['POST'])
    def switch_session():
        """Set a different session as active. Returns session metadata."""
        req = request.get_json() or {}
        sid = req.get('session_id')
        if not sid or sid not in sessions:
            return jsonify({'error': 'Session not found'}), 404
        sess = sessions[sid]

        if sess.get('engine') is not None:
            sync_global_config_from_engine(sess.get('engine'))
        if sess.get('engine') is None and _session_restore_status(sess) == 'warming':
            if wait_for_session_warmup is not None:
                wait_for_session_warmup(sid, 0.1)
            if sess.get('engine') is None:
                set_active_session_id(sid)
                return jsonify(_switch_payload(sid, sess))
        if sess.get('engine') is None and sess.get('parameters') is not None:
            try:
                from ui.locks import engine_rebuild_lock
                sess['restore_status'] = 'warming'
                sess['restore_error'] = None
                params = sess['parameters']
                with engine_rebuild_lock, contextlib.redirect_stdout(io.StringIO()):
                    engine = build_clean_engine_for_session(sess, params)
                    if engine is None:
                        # Geen bruikbare databron (store weg/corrupt, geen
                        # extracts): nette melding i.p.v. AttributeError-500.
                        sess['restore_status'] = 'failed'
                        sess['restore_error'] = 'Geen masterdata of extracts beschikbaar voor deze sessie.'
                        return jsonify({'error': 'Kon deze sessie niet herstellen: geen masterdata '
                                                 'of extracts beschikbaar. Importeer masterdata in de '
                                                 'Config-tab en herbereken.'}), 400
                    install_clean_engine_baseline(sess, engine, clear_machine_overrides=False)
                    with app_context():
                        replay_pending_edits(sess, engine)
                sess['engine'] = engine
                sess['restore_status'] = 'ready'
            except Exception as exc:
                sess['restore_status'] = 'failed'
                sess['restore_error'] = str(exc)
                return jsonify({'error': f'Could not restore calculations for this session: {exc}'}), 500
        if sess.get('engine') is not None and (
            sess.get('reset_baseline') is None or snapshot_has_manual_edits(sess.get('reset_baseline'))
        ):
            try:
                clean_engine = build_clean_engine_for_session(sess)
                if clean_engine is not None:
                    install_clean_engine_baseline(sess, clean_engine, clear_machine_overrides=False)
                elif not engine_has_manual_edits(sess['engine']):
                    install_clean_engine_baseline(sess, sess['engine'], clear_machine_overrides=False)
            except Exception:
                pass

        set_active_session_id(sid)
        sync_global_config_from_engine(sess.get('engine'))

        return jsonify(_switch_payload(sid, sess))

    @bp.route('/api/sessions/<session_id>', methods=['DELETE'])
    def delete_session(session_id):
        """Remove a session. Activates the next available session if deleted was active."""
        if session_id not in sessions:
            return jsonify({'error': 'Session not found'}), 404
        del sessions[session_id]
        if get_active_session_id() == session_id:
            set_active_session_id(next(iter(sessions), None))
            # The promoted instance is now active without a switch having run:
            # pull its state into the global mirror, or the Config tab shows and
            # saves the PAP and forecast defaults of the instance just deleted
            # (BUGS.md M14). Without an engine (cold) there is nothing to
            # mirror; the switch on warmup does it.
            promoted = sessions.get(get_active_session_id())
            if promoted is not None:
                sync_global_config_from_engine(promoted.get('engine'))
        save_sessions_to_disk()
        return jsonify({'success': True, 'active_session_id': get_active_session_id()})

    return bp
