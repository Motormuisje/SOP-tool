"""S&OP Planning Engine - Flask Web UI"""

from flask import Flask, request, jsonify
from pathlib import Path
import sys
import io
import os
import contextlib
import functools
import threading

from ui.parsers import (
    format_purchased_and_produced as _format_purchased_and_produced,
    parse_purchased_and_produced as _parse_purchased_and_produced,
    valuation_params_from_config as _valuation_params_from_config,
)
from ui.paths import default_app_data_root, default_folders, resource_root
from ui.serializers import (
    moq_warnings_payload as _moq_warnings_payload,
    planning_value_payload as _planning_value_payload,
    row_payload as _row_payload,
    value_results_payload as _value_results_payload,
)
from ui.config_store import (
    apply_folder_config,
    load_global_config,
    save_global_config,
    sync_global_config_from_engine,
)
from ui.cascade import (
    finish_pap_recalc as _finish_pap_recalc_impl,
    recalc_pap_material as _recalc_pap_material_impl,
)
from ui.errors import classify_upload_exception as _classify_upload_exception
from ui.replay import (
    recalculate_value_results,
    replay_pending_edits,
)
from ui.routes.comments import create_comments_blueprint
from ui.routes.config import create_config_blueprint
from ui.routes.financials import create_financials_blueprint
from ui.routes.fte import create_fte_blueprint
from ui.routes.machine_inzet import create_machine_inzet_blueprint
from ui.routes.boat_plan import create_boat_plan_blueprint
from ui.routes.edit_state import create_edit_state_blueprint
from ui.routes.edits import create_edits_blueprint
from ui.routes.exports import create_exports_blueprint
from ui.routes.machines import create_machines_blueprint
from ui.routes.master_data import create_master_data_blueprint
from ui.routes.material_groups import create_material_groups_blueprint
from ui.routes.pap import create_pap_blueprint
from ui.routes.products import create_products_blueprint
from ui.routes.read import create_read_blueprint
from ui.routes.scenarios import create_scenarios_blueprint
from ui.routes.sessions import create_sessions_blueprint
from ui.routes.workflow import create_workflow_blueprint
from ui.engine_rebuild import (
    build_candidate_engine,
    build_clean_engine_for_session,
    get_calculate_config_overrides,
    get_session_config_overrides,
    install_clean_engine_baseline,
)
from ui.session_store import (
    load_scenarios_from_disk,
    load_sessions_from_disk,
    save_scenarios_to_disk,
    save_sessions_to_disk,
)
from ui.state_snapshot import (
    apply_machine_overrides as _apply_machine_overrides,
    build_pending_edits_from_results_snapshot as _build_pending_edits_from_results_snapshot,
    engine_has_manual_edits as _engine_has_manual_edits,
    ensure_reset_baseline,
    machine_overrides_from_engine as _machine_overrides_from_engine,
    planning_row_from_snapshot as _planning_row_from_snapshot,
    rebuild_volume_caches_from_results as _rebuild_volume_caches_from_results,
    restore_engine_state,
    row_key_from_obj as _row_key_from_obj,
    snapshot_has_manual_edits as _snapshot_has_manual_edits,
)
from ui.volume_change import (
    EDITABLE_LINE_TYPES,
    VALUE_AUX_EDITABLE_LINE_TYPES,
    SHIFT_HOURS_LOOKUP_FALLBACK,
    apply_volume_change,
    recalculate_capacity_and_values,
    recalc_one_material,
)

RESOURCE_ROOT = resource_root()
APP_DATA_ROOT = default_app_data_root()
APP_DATA_ROOT.mkdir(parents=True, exist_ok=True)

# Default folder paths â€” overridden by _apply_folder_config() after config loads
APP_UPLOADS_DIR = APP_DATA_ROOT / 'uploads'
APP_EXPORTS_DIR = APP_DATA_ROOT / 'exports'
APP_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
APP_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)

def _default_folders() -> dict:
    return default_folders(APP_DATA_ROOT)

sys.path.insert(0, str(RESOURCE_ROOT))

from modules.planning_engine import PlanningEngine
from modules.models import LineType
from modules.cycle_manager import CycleManager

app = Flask(
    __name__,
    template_folder=str(RESOURCE_ROOT / 'ui' / 'templates'),
    static_folder=str(RESOURCE_ROOT / 'ui' / 'static'),
)
# Allow large Excel uploads (512 MB). Without this, Flask returns a 413 that
# often surfaces on the client as "TypeError: Failed to fetch".
app.config['MAX_CONTENT_LENGTH'] = 512 * 1024 * 1024


@app.errorhandler(413)
def _too_large(e):
    return jsonify({
        'error': 'Bestand is te groot voor upload (limiet 512 MB). Comprimeer of splits het bestand.',
        'error_kind': 'too_large',
    }), 413

sessions: dict = {}           # session_id -> session dict
active_session_id: str = None  # currently selected session
scenarios: dict = {}          # scenario_id -> scenario snapshot

# Shared CycleManager â€” stores previous-cycle snapshots in the writable app-data exports folder
_CYCLE_STORAGE_DIR = APP_EXPORTS_DIR
_cycle_manager = CycleManager(str(_CYCLE_STORAGE_DIR))


SESSIONS_STORE = APP_DATA_ROOT / 'sessions_store.json'
# App-beheerde masterdata (master-config vervanging).
from ui.master_store import MASTER_STORE_FILENAME, set_store_path
set_store_path(APP_DATA_ROOT / MASTER_STORE_FILENAME)
# Bevestigde UoM-conversies (kg-in-ton BOM-regels): installatiebreed,
# gelezen door elke engine-rebuild via engine_rebuild.get_config_overrides.
from ui import uom_store
uom_store.set_store_path(APP_DATA_ROOT / uom_store.UOM_STORE_FILENAME)
# Masterwerkboek-spiegel (SOP_Masterdata_<site>.xlsx): altijd-actuele
# Excel-weergave van de master store, ververst na elke store-mutatie.
from ui import master_mirror
master_mirror.set_mirror_dir(APP_DATA_ROOT)
SCENARIOS_STORE = APP_DATA_ROOT / 'scenarios_store.json'
GLOBAL_CONFIG_FILE = APP_DATA_ROOT / 'global_config.json'

_global_config: dict = {}
_VERBOSE_STARTUP = os.getenv('SOP_VERBOSE_STARTUP', '').strip().lower() in ('1', 'true', 'yes', 'on')
_DISABLE_AUTORUN = os.getenv('SOP_DISABLE_AUTORUN', '').strip().lower() in ('1', 'true', 'yes', 'on')
_session_warmup_lock = threading.Lock()
_session_warmup_events: dict[str, threading.Event] = {}
# Guards mutations of the module-level `sessions` dict (and session status /
# engine-install fields) against concurrent access from background threads
# (warmup, autorun) and Flask request handlers. RLock because
# _save_sessions_to_disk may be called while a worker already holds the lock.
_sessions_lock = threading.RLock()


def _restore_engine_state(engine, snapshot: dict) -> None:
    restore_engine_state(engine, snapshot, _global_config)


def _install_clean_engine_baseline(sess, engine, clear_machine_overrides: bool = True) -> None:
    install_clean_engine_baseline(
        sess,
        engine,
        SHIFT_HOURS_LOOKUP_FALLBACK,
        clear_machine_overrides=clear_machine_overrides,
    )


def _load_global_config():
    global _global_config
    _global_config = load_global_config(GLOBAL_CONFIG_FILE)


def _save_global_config():
    save_global_config(GLOBAL_CONFIG_FILE, _global_config)


def _get_config_overrides() -> dict:
    # /api/calculate builds from the global config, but added_products must be
    # session-first: the global mirror can be stale after a switch to a
    # session without a live engine (sync skipped), and a recalculate must not
    # drop this session's products or inherit another session's.
    sess, _engine = _get_active()
    return get_calculate_config_overrides(sess, _global_config)


def _save_sessions_to_disk():
    try:
        with _sessions_lock:
            save_sessions_to_disk(
                sessions,
                active_session_id,
                SESSIONS_STORE,
                _machine_overrides_from_engine,
            )
    except Exception as exc:
        print(f'[sessions] save error: {exc}')


def _load_sessions_from_disk():
    global sessions, active_session_id
    sessions, active_session_id = load_sessions_from_disk(SESSIONS_STORE)


def _save_scenarios_to_disk():
    try:
        save_scenarios_to_disk(scenarios, SCENARIOS_STORE)
    except Exception as exc:
        print(f'[scenarios] save error: {exc}')


def _load_scenarios_from_disk():
    # Mutate in place: the scenarios dict object is shared by reference with
    # the scenarios blueprint.
    scenarios.clear()
    scenarios.update(load_scenarios_from_disk(SCENARIOS_STORE))


def _build_and_install_session_engine(sess: dict):
    """Bouw buiten de lock; installeer atomair (baseline + replay + engine in
    één gelockte stap) en alleen als (a) de sessie nog geen engine heeft —
    een request-handler die intussen bouwde wint — en (b) de UoM-factoren
    tijdens de build niet wijzigden (anders vult een in-flight build een
    zojuist geïnvalideerde sessie met een engine op oude conversies).
    Voorheen muteerde dit pad baseline/undo/overrides al vóór de guard,
    waardoor een 'geskipte' install alsnog sessiestaat corrumpeerde."""
    from ui import uom_store
    gen0 = uom_store.generation()
    engine = build_clean_engine_for_session(sess, _global_config)
    if engine is None:
        return None
    with _sessions_lock:
        if sess.get('engine') is not None:
            return sess['engine']
        if uom_store.generation() != gen0:
            return None
        if sessions.get(sess.get('id')) is not sess:
            # Sessie is tijdens de build verwijderd/vervangen: niets meer in
            # het wees-dict installeren.
            return None
        _install_clean_engine_baseline(sess, engine, clear_machine_overrides=False)
        with app.app_context():
            _replay_pending_edits(sess, engine)
        sess['engine'] = engine
    return engine


def _start_session_warmup(session_id: str) -> bool:
    with _session_warmup_lock:
        existing = _session_warmup_events.get(session_id)
        if existing is not None and not existing.is_set():
            return True
        event = threading.Event()
        _session_warmup_events[session_id] = event

    def _worker():
        sess = sessions.get(session_id)
        if sess is None:
            event.set()
            return
        label = sess.get('custom_name') or sess.get('filename', session_id)
        with _sessions_lock:
            sess['restore_status'] = 'warming'
            sess['restore_error'] = None
        try:
            # Long-running engine build stays OUTSIDE the lock; only the
            # install of the result into the session dict is locked.
            with contextlib.redirect_stdout(io.StringIO()):
                engine = _build_and_install_session_engine(sess)
            with _sessions_lock:
                if engine is None:
                    sess['restore_status'] = 'cold'
                else:
                    sess['restore_status'] = 'ready'
                    sess['restore_error'] = None
        except Exception as exc:
            with _sessions_lock:
                sess['restore_status'] = 'failed'
                sess['restore_error'] = str(exc)
            import logging
            logging.getLogger(__name__).error(f'session warmup FAIL "{label}": {exc}')
        finally:
            event.set()
            _save_sessions_to_disk()

    threading.Thread(
        target=_worker,
        name=f'session-warmup-{session_id[:8]}',
        daemon=True,
    ).start()
    return True


def _wait_for_session_warmup(session_id: str, timeout_seconds: float) -> bool:
    with _session_warmup_lock:
        event = _session_warmup_events.get(session_id)
    if event is None:
        return False
    return event.wait(timeout_seconds)


def _apply_folder_config():
    """Apply folder paths from _global_config, update globals and CycleManager."""
    global APP_UPLOADS_DIR, APP_EXPORTS_DIR, SESSIONS_STORE, SCENARIOS_STORE, _cycle_manager
    APP_UPLOADS_DIR, APP_EXPORTS_DIR, SESSIONS_STORE = apply_folder_config(
        _global_config,
        _default_folders(),
    )
    SCENARIOS_STORE = SESSIONS_STORE.parent / 'scenarios_store.json'
    _cycle_manager = CycleManager(str(APP_EXPORTS_DIR))


def _apply_folder_paths(uploads_dir: Path, exports_dir: Path, sessions_dir: Path) -> None:
    global APP_UPLOADS_DIR, APP_EXPORTS_DIR, SESSIONS_STORE, SCENARIOS_STORE, _cycle_manager
    APP_UPLOADS_DIR = uploads_dir
    APP_EXPORTS_DIR = exports_dir
    SESSIONS_STORE = sessions_dir / 'sessions_store.json'
    SCENARIOS_STORE = sessions_dir / 'scenarios_store.json'
    _cycle_manager = CycleManager(str(APP_EXPORTS_DIR))


_load_global_config()
_apply_folder_config()
_load_sessions_from_disk()
_load_scenarios_from_disk()
app.register_blueprint(create_config_blueprint(
    _default_folders,
    _global_config,
    _save_global_config,
    _apply_folder_paths,
    lambda: APP_UPLOADS_DIR,
    lambda: _get_active(),
    _parse_purchased_and_produced,
    _valuation_params_from_config,
    lambda sess, engine: ensure_reset_baseline(sess, engine, SHIFT_HOURS_LOOKUP_FALLBACK),
    lambda engine, material_number: _recalc_pap_material(engine, material_number),
    lambda engine: _finish_pap_recalc(engine),
    lambda engine, sess=None: recalculate_value_results(engine, sess),
    lambda sess, params=None: build_clean_engine_for_session(sess, _global_config, params),
    _install_clean_engine_baseline,
    lambda sess, engine: _replay_pending_edits(sess, engine),
    _moq_warnings_payload,
    _value_results_payload,
    all_sessions=sessions,
))
app.register_blueprint(create_read_blueprint(
    lambda: _get_active(),
    _row_payload,
    _moq_warnings_payload,
))
app.register_blueprint(create_machines_blueprint(
    lambda: _get_active(),
    _machine_overrides_from_engine,
    lambda machine, data: SHIFT_HOURS_LOOKUP_FALLBACK(machine, data),
    lambda sess, engine: ensure_reset_baseline(sess, engine, SHIFT_HOURS_LOOKUP_FALLBACK),
    lambda engine, sess: recalculate_capacity_and_values(engine, sess),
    _planning_value_payload,
    _save_sessions_to_disk,
))
app.register_blueprint(create_pap_blueprint(
    lambda: _get_active(),
    _global_config,
    _format_purchased_and_produced,
    lambda sess, engine: ensure_reset_baseline(sess, engine, SHIFT_HOURS_LOOKUP_FALLBACK),
    lambda engine, material_number: _recalc_pap_material(engine, material_number),
    lambda engine: _finish_pap_recalc(engine),
    _save_global_config,
    _moq_warnings_payload,
))
app.register_blueprint(create_material_groups_blueprint(
    lambda: _get_active(),
    _save_sessions_to_disk,
))
app.register_blueprint(create_master_data_blueprint(
    _global_config,
    lambda: APP_UPLOADS_DIR,
))
app.register_blueprint(create_products_blueprint(
    lambda: _get_active(),
    _global_config,
    _save_global_config,
    _save_sessions_to_disk,
    lambda sess, params=None: build_clean_engine_for_session(sess, _global_config, params),
    _install_clean_engine_baseline,
    lambda sess, engine: _replay_pending_edits(sess, engine),
    _moq_warnings_payload,
    _value_results_payload,
    upload_dir=lambda: APP_UPLOADS_DIR,
    get_session_config_overrides=lambda sess: get_session_config_overrides(sess, _global_config),
    build_candidate_engine=lambda sess, files, master, overrides: build_candidate_engine(
        sess, _global_config, files, master, overrides),
    sessions_lock=_sessions_lock,
))
app.register_blueprint(create_sessions_blueprint(
    sessions,
    lambda: active_session_id,
    lambda session_id: _set_active_session_id(session_id),
    lambda: _get_active(),
    _global_config,
    _machine_overrides_from_engine,
    _save_sessions_to_disk,
    lambda engine: sync_global_config_from_engine(engine, _global_config, _format_purchased_and_produced),
    lambda sess, params=None: build_clean_engine_for_session(sess, _global_config, params),
    _install_clean_engine_baseline,
    lambda sess, engine: _replay_pending_edits(sess, engine),
    _snapshot_has_manual_edits,
    _engine_has_manual_edits,
    lambda: app.app_context(),
    _start_session_warmup,
    _wait_for_session_warmup,
))
app.register_blueprint(create_scenarios_blueprint(
    scenarios,
    sessions,
    lambda: active_session_id,
    lambda: _get_active(),
    _global_config,
    lambda: APP_EXPORTS_DIR,
    _build_pending_edits_from_results_snapshot,
    _planning_row_from_snapshot,
    _rebuild_volume_caches_from_results,
    _valuation_params_from_config,
    _parse_purchased_and_produced,
    _format_purchased_and_produced,
    _row_key_from_obj,
))
app.register_blueprint(create_exports_blueprint(
    lambda: _get_active(),
    lambda: APP_EXPORTS_DIR,
    lambda: _cycle_manager,
))
app.register_blueprint(create_edit_state_blueprint(
    sessions,
    EDITABLE_LINE_TYPES,
    _save_sessions_to_disk,
))
app.register_blueprint(create_comments_blueprint(
    lambda: _get_active(),
    _save_sessions_to_disk,
))
app.register_blueprint(create_financials_blueprint(
    lambda: _get_active(),
))
app.register_blueprint(create_fte_blueprint(
    lambda: _get_active(),
    _save_sessions_to_disk,
))
app.register_blueprint(create_machine_inzet_blueprint(
    lambda: _get_active(),
    _save_sessions_to_disk,
))
app.register_blueprint(create_boat_plan_blueprint(
    lambda: _get_active(),
))
app.register_blueprint(create_edits_blueprint(
    lambda: _get_active(),
    VALUE_AUX_EDITABLE_LINE_TYPES,
    _global_config,
    lambda *args, **kwargs: apply_volume_change(*args, **kwargs),
    lambda sess, engine: ensure_reset_baseline(sess, engine, SHIFT_HOURS_LOOKUP_FALLBACK),
    lambda engine, sess: recalculate_value_results(engine, sess),
    _save_sessions_to_disk,
    _valuation_params_from_config,
    _restore_engine_state,
    _snapshot_has_manual_edits,
    lambda sess, params=None: build_clean_engine_for_session(sess, _global_config, params),
    _install_clean_engine_baseline,
))
app.register_blueprint(create_workflow_blueprint(
    sessions,
    lambda session_id: _set_active_session_id(session_id),
    lambda: _get_active(),
    lambda: APP_UPLOADS_DIR,
    _global_config,
    _classify_upload_exception,
    _get_config_overrides,
    lambda: _cycle_manager,
    _install_clean_engine_baseline,
    lambda sess, engine: _replay_pending_edits(sess, engine),
    _save_sessions_to_disk,
    lambda: app.app_context(),
))


def _replay_pending_edits(sess, engine):
    return replay_pending_edits(
        sess,
        engine,
        apply_volume_change,
        _apply_machine_overrides,
        recalculate_capacity_and_values,
    )



def _autorun_sessions():
    """Background thread: re-execute the planning engine for every session that
    was previously run (identified by a non-None 'parameters' field).

    Runs silently and does not block server startup.
    """
    import threading

    def _worker():
        with _sessions_lock:
            items = list(sessions.items())
        # Candidate selection is deliberately loose: _build_and_install_
        # session_engine (the same path as calculate, session switch and
        # config changes) decides whether a usable data source exists —
        # workbook, extracts, or the app master store. Building engines
        # here without the master store made startup engines show workbook
        # values that silently jumped to app master data on the next rebuild.
        candidates = [
            (sid, sess) for sid, sess in items
            if sess.get('parameters') is not None
        ]
        if not candidates:
            return
        for sid, sess in candidates:
            label = sess.get('custom_name') or sess.get('filename', sid)
            try:
                if _VERBOSE_STARTUP:
                    engine = _build_and_install_session_engine(sess)
                else:
                    with contextlib.redirect_stdout(io.StringIO()):
                        engine = _build_and_install_session_engine(sess)
                if engine is None:
                    import logging
                    logging.getLogger(__name__).warning(
                        f'autorun SKIP "{label}": geen bruikbare databron of intussen vervallen')
                    continue
                # Install (incl. baseline/replay) gebeurde atomair in de
                # helper, met verser-werk- en UoM-generatie-guards.
            except Exception as exc:
                import logging
                logging.getLogger(__name__).error(f'autorun FAIL "{label}": {exc}')

    t = threading.Thread(target=_worker, name='autorun-sessions', daemon=True)
    t.start()


if not _DISABLE_AUTORUN:
    _autorun_sessions()


def _get_active():
    """Return (session_dict, engine) for the active session, or (None, None)."""
    sess = sessions.get(active_session_id)
    if not sess:
        return None, None
    return sess, sess.get('engine')


def _set_active_session_id(session_id):
    global active_session_id
    active_session_id = session_id



# ---- Prod/Purch Split endpoints ----

def _recalc_pap_material(current_engine, material_number):
    # A PAP change recalculates the material and its BOM subtree. Edited
    # starting stocks of the session that owns this engine must survive that,
    # like any other recalculation (BUGS.md M18).
    # Only the session that owns this engine: an engine that belongs to no
    # session (detached during a rebuild) recalculates without edited stocks
    # rather than with another session's.
    owner = next((s for s in sessions.values() if s.get('engine') is current_engine), None)
    inventory_overrides = (owner or {}).get('inventory_overrides') or {}
    _recalc_pap_material_impl(
        current_engine,
        material_number,
        functools.partial(recalc_one_material, inventory_overrides=inventory_overrides),
    )

def _finish_pap_recalc(current_engine):
    sess = sessions.get(active_session_id) if active_session_id else None
    _finish_pap_recalc_impl(current_engine, sess, recalculate_capacity_and_values)


_SESSION_SAVE_PATHS = {
    '/api/sessions/rename',
    '/api/sessions/switch',
    '/api/sessions/snapshot',
    '/api/sessions/edits/persist',
    '/api/sessions/edits/sync',
    '/api/upload',
    '/api/calculate',
    '/api/update_volume',
    '/api/undo',
    '/api/redo',
    '/api/reset_edits',
    '/api/reset_value_planning_edits',
    '/api/scenarios/save',
    '/api/scenarios/load',
    '/api/export_db',
    '/api/comments',
    '/api/comments/delete',
    '/api/config/settings',
    '/api/uom/decisions',
    # PAP-editor: schrijft het sessieveld dat elke herbouw leest, dus moet
    # het ook de herstart overleven (zonder deze regel viel de sessie na een
    # herstart terug op de masterdefault uit de store).
    '/api/pap',
}

_SESSION_SAVE_METHODS = {'POST', 'DELETE'}


@app.after_request
def _after_request_save(response):
    """Auto-save sessions (and scenarios) to disk after any mutating request."""
    if request.method in _SESSION_SAVE_METHODS and (
        request.path in _SESSION_SAVE_PATHS
        or (request.method == 'DELETE' and request.path.startswith('/api/sessions/'))
        or (request.method == 'DELETE' and request.path.startswith('/api/scenarios/'))
        or (request.method == 'DELETE' and request.path.startswith('/api/pap/'))
    ):
        if response.status_code < 500:
            _save_sessions_to_disk()
            if request.path.startswith('/api/scenarios'):
                _save_scenarios_to_disk()
    return response


if __name__ == '__main__':
    host = os.getenv('SOP_HOST', '127.0.0.1')
    port = int(os.getenv('SOP_PORT', '5000'))
    app.run(debug=False, host=host, port=port)



