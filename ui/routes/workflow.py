"""Top-level UI, upload, and calculation routes."""

import contextlib
import copy
import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from flask import Blueprint, jsonify, render_template, request
from werkzeug.utils import secure_filename

from modules.data_loader import FORECAST_SHEET_KEY
from modules.forecast_adjustments import ADJUSTMENTS_KEY, AdjustmentError, Adjustments
from modules.forecast_adjustments import parse_json as parse_adjustments
from modules.forecast_adjustments import parse as parse_adjustments_payload
from modules.forecast_table import ForecastLayoutError, forecast_workbook_view, load_sheets
from modules.planning_engine import PlanningEngine
from ui import upload_check
from ui.engine_rebuild import resolve_months_forecast
# Concurrent calculates mutate shared cycle-manager state AND race with the
# other full-rebuild paths (product CRUD, structural config changes, session
# switch restore) on sess['engine']; one shared lock serializes them all.
from ui.locks import engine_rebuild_lock as _calculate_lock
from ui.master_source import (
    NO_MASTER_ERROR,
    resolve_for_new_session,
    resolve_for_session,
)


def create_workflow_blueprint(
    sessions: dict,
    set_active_session_id: Callable[[str], None],
    get_active: Callable[[], tuple],
    upload_dir: Callable[[], object],
    global_config: dict,
    classify_upload_exception: Callable[[Exception, str], dict],
    get_config_overrides: Callable[[], dict],
    cycle_manager: Callable[[], object],
    install_clean_engine_baseline: Callable[[dict, object], None],
    replay_pending_edits: Callable[[dict, object], None],
    save_sessions_to_disk: Callable[[], None],
    app_context: Callable[[], object],
) -> Blueprint:
    bp = Blueprint('workflow', __name__)
    # The ids of upload commits that were given out and are not used or settled
    # yet. Only a commit whose id is in here stores anything (see _decide).
    open_commits = OrderedDict()

    @bp.route('/')
    def index():
        return render_template('index.html')

    @bp.route('/api/upload', methods=['POST'])
    def upload_file():
        out_upload_dir = upload_dir()
        out_upload_dir.mkdir(exist_ok=True)
        requested_name = (request.form.get('custom_name') or '').strip() or None
        requested_planning_month = (request.form.get('planning_month') or '').strip()
        try:
            requested_actuals = int(request.form.get('months_actuals')) if request.form.get('months_actuals') not in (None, '') else None
        except (TypeError, ValueError):
            requested_actuals = None
        try:
            requested_forecast = int(request.form.get('months_forecast')) if request.form.get('months_forecast') not in (None, '') else None
        except (TypeError, ValueError):
            requested_forecast = None

        extract_keys = ['bom_file', 'routing_file', 'stock_file', 'forecast_file']
        is_multi = all(key in request.files for key in extract_keys)

        if is_multi:
            return _upload_multi_file(
                out_upload_dir,
                requested_name,
                requested_planning_month,
                requested_actuals,
                requested_forecast,
                global_config,
                _Services(sessions, set_active_session_id, get_active,
                          classify_upload_exception, get_config_overrides,
                          save_sessions_to_disk, open_commits),
            )

        return _upload_single_file(
            out_upload_dir,
            requested_name,
            requested_planning_month,
            requested_actuals,
            requested_forecast,
            sessions,
            set_active_session_id,
            classify_upload_exception,
            save_sessions_to_disk,
            global_config,
            get_active,
        )

    @bp.route('/api/upload/sheet', methods=['POST'])
    def upload_sheet():
        """The cells of one workbook as the upload check shows them.

        Asked for when the planner opens the tab of BOM, routing or stock:
        the check itself carries how the file was read, not its cells.
        Reads the file it is sent and stores nothing.
        """
        sent = request.files.get('file')
        if sent is None or not sent.filename:
            return jsonify({'error': 'Er is geen bestand meegestuurd.'}), 400
        try:
            sheets = load_sheets(io.BytesIO(sent.read()))
        except Exception as exc:
            return jsonify({'error': f'Het bestand kan niet worden getoond: {exc}'}), 400
        return jsonify({'grids': [upload_check.sheet_grid(sheet, upload_check.VIEW_MAX_CELLS_ALONE)
                                  for sheet in sheets]})

    @bp.route('/api/upload/commit', methods=['POST'])
    def open_upload_commit():
        return jsonify({'commit_id': _open_commit(open_commits)})

    @bp.route('/api/upload/commit/<commit_id>/settle', methods=['POST'])
    def settle_upload_commit(commit_id):
        if not _COMMIT_ID.fullmatch(commit_id):
            return jsonify({'error': 'Ongeldig kenmerk van de upload (commit_id).'}), 400
        return jsonify(_settle_commit(commit_id, open_commits, sessions, get_active))

    @bp.route('/api/upload/review', methods=['POST'])
    def review_upload():
        """The check of an instance that exists, read again from its own files.

        Stores nothing. With `forecast_adjustments` in the request the check
        reads with those (the planner adjusting in the check), otherwise with
        the instance's own (docs/wizard-aanpassingen.md, Controle openen).
        """
        data = _json_object()
        found = _review_session(sessions, data.get('session_id'))
        if not isinstance(found, dict):
            return found
        try:
            upload = _review_upload(found, data, global_config)
            check = _review_check(upload, found, global_config)
        except AdjustmentError as exc:
            return jsonify({'error': str(exc), 'error_kind': 'adjustments'}), 400
        except Exception as exc:
            return jsonify(classify_upload_exception(exc, 'controle van de instantie')), 400
        return jsonify({'preview': check, 'review': _review_info(found)})

    @bp.route('/api/upload/review/sheet', methods=['POST'])
    def review_sheet():
        """The cells of one of the instance's own files, for a tab of its check.

        The review counterpart of /api/upload/sheet: the page has no file of its
        own to send, the instance's stored one is read. Stores nothing.
        """
        role = request.form.get('role') or ''
        if role not in _EXTRACT_ROLES:
            return jsonify({'error': f'Onbekend bestand {role!r}.'}), 400
        found = _review_session(sessions, request.form.get('session_id'))
        if not isinstance(found, dict):
            return found
        try:
            sheets = load_sheets(found['extract_files'][role])
        except Exception as exc:
            return jsonify({'error': f'Het bestand kan niet worden getoond: {exc}'}), 400
        return jsonify({'grids': [upload_check.sheet_grid(sheet, upload_check.VIEW_MAX_CELLS_ALONE)
                                  for sheet in sheets]})

    @bp.route('/api/upload/review/apply', methods=['POST'])
    def apply_review():
        """Store what the planner changed in the check of an instance, all or nothing.

        Goes ahead only when the check of this request is the one approved
        (`approved`) and the instance is as it was when its check was opened
        (`state`). A calculated instance is calculated again with its plan
        edits; the edits that no longer apply are named in the answer.
        """
        data = _json_object()
        from ui import uom_store
        from ui.locks import engine_rebuild_lock
        # One critical section from the state check to the stored result: two
        # applies of the same opened check cannot both pass the check and then
        # overwrite each other.
        with engine_rebuild_lock:
            found = _review_session(sessions, data.get('session_id'))
            if not isinstance(found, dict):
                return found
            if data.get('state') != _review_state(found):
                return jsonify({'error': _REVIEW_CHANGED, 'error_kind': 'instance_changed'}), 409
            generation = uom_store.generation()
            try:
                upload = _review_upload(found, data, global_config)
                check = _review_check(upload, found, global_config)
            except AdjustmentError as exc:
                return jsonify({'error': str(exc), 'error_kind': 'adjustments'}), 400
            except Exception as exc:
                return jsonify(classify_upload_exception(exc, 'controle van de instantie')), 400
            if check['digest'] != (data.get('approved') or ''):
                return jsonify({'error': _PREVIEW_CHANGED, 'error_kind': 'preview_changed',
                                'preview': check}), 409
            if not check['accepted']:
                return jsonify({'error': ' '.join(check['refusals']), 'error_kind': 'refused',
                                'preview': check}), 400
            try:
                outcome = _apply_review(found, upload, global_config, install_clean_engine_baseline,
                                        replay_pending_edits, save_sessions_to_disk, app_context,
                                        lambda: uom_store.generation() != generation)
            except _DependencyChanged:
                return jsonify({'error': _DEPENDENCY_CHANGED, 'error_kind': 'dependency_changed'}), 409
            except Exception as exc:
                import traceback
                print(f'[review-apply] {traceback.format_exc()}')
                return jsonify({'error': f'Niets gewijzigd: de instantie kon niet opnieuw worden '
                                         f'berekend ({exc}).', 'error_kind': 'apply_failed'}), 500
            return jsonify(dict(outcome, success=True, session_id=found['id'],
                                review=_review_info(found)))

    @bp.route('/api/calculate', methods=['POST'])
    def run_calculations():
        sess, _ = get_active()
        if sess is None:
            return jsonify({'error': 'No file uploaded'}), 400

        log_buf = io.StringIO()
        with _calculate_lock:
            try:
                with contextlib.redirect_stdout(log_buf):
                    if request.is_json:
                        req_data = request.get_json() or {}
                    else:
                        req_data = request.form.to_dict() or {}

                    # De pagina noemt de instantie die ze toont. Heeft een ander
                    # venster intussen een andere geopend, dan zou deze berekening
                    # die andere instantie verankeren op de planningsmaand van
                    # deze pagina: weigeren.
                    wanted = req_data.get('session_id')
                    # Opnieuw kijken binnen de vergrendeling: een ander venster
                    # kan een andere instantie geopend hebben terwijl dit
                    # verzoek wachtte.
                    current_sess, _current_engine = get_active()
                    if wanted and wanted != (current_sess or {}).get('id'):
                        return jsonify({
                            'error': 'Intussen is in een ander venster een andere instantie '
                                     'geopend. Er is niets berekend; herlaad de pagina.',
                            'session_changed': True}), 409
                    planning_month = req_data.get('planning_month', None)
                    try:
                        raw_actuals = float(req_data.get('months_actuals', 0) or 0)
                        raw_forecast = float(req_data.get('months_forecast', 12) or 12)
                        months_actuals = int(raw_actuals)
                        months_forecast = int(raw_forecast)
                    except (TypeError, ValueError, OverflowError):
                        return jsonify({'error': 'Ongeldige waarde voor months_actuals/months_forecast.'}), 400
                    if raw_actuals != months_actuals or raw_forecast != months_forecast:
                        # 2,5 maand werd stil 2.
                        return jsonify({'error': 'months_actuals en months_forecast moeten gehele '
                                                 'aantallen maanden zijn.'}), 400
                    # The horizon a rebuild will use (master data first): what
                    # is calculated now is what comes back after a restart.
                    months_forecast = resolve_months_forecast(
                        {'months_forecast': months_forecast}, global_config)

                    print("\nUser Input Parameters:")
                    print(f"  Planning Month: {planning_month}")
                    print(f"  Months of Actuals: {months_actuals}")
                    print(f"  Months of Forecast: {months_forecast}")

                    cm = cycle_manager()
                    existing_engine = sess.get('engine')
                    bootstrap_snapshot = existing_engine is None and not cm.has_previous_cycle()
                    if existing_engine is not None:
                        try:
                            previous_planning_month = (sess.get('parameters') or {}).get('planning_month')
                            cm.save_current_as_previous(
                                existing_engine.to_dataframe(),
                                planning_month=previous_planning_month,
                            )
                            print('[cycle_manager] pre-run: saved existing engine as previous cycle snapshot')
                        except Exception as exc:
                            import traceback
                            print(f'[cycle_manager] pre-run snapshot ERROR (MoM will not work): {exc}\n{traceback.format_exc()}')

                    if not sess.get('file_path') and not sess.get('extract_files'):
                        return jsonify({'error': 'Sessie heeft geen bronbestand of extracts.'}), 400
                    # App-masterdata (indien aanwezig) geldt bij ELKE
                    # berekening: werkboek-vrije sessies rekenen er volledig
                    # uit, werkboek-sessies krijgen de overlay (app = bron
                    # van waarheid). Bronkeuze centraal in ui/master_source.py.
                    src = resolve_for_session(sess)
                    if src is None:
                        return jsonify({'error': NO_MASTER_ERROR}), 400
                    engine = PlanningEngine(
                        src.file_path,
                        planning_month=planning_month,
                        months_actuals=months_actuals,
                        months_forecast=months_forecast,
                        extract_files=sess.get('extract_files'),
                        config_overrides=get_config_overrides(),
                        master_data=src.master_data,
                    )
                    engine.run()
                    # As a rebuild does (engine_rebuild): the engine knows which
                    # master-data version it was calculated from; scenarios record it.
                    engine._resolved_master_source = src
                    src.apply_to_session(sess)
                    install_clean_engine_baseline(sess, engine)
                    with app_context():
                        replay_pending_edits(sess, engine)
                    sess['engine'] = engine
                    sess['parameters'] = {
                        'planning_month': planning_month,
                        'months_actuals': months_actuals,
                        'months_forecast': months_forecast,
                    }
                    if planning_month and sess.get('metadata') is not None:
                        sess['metadata']['planning_month'] = planning_month

                    if bootstrap_snapshot:
                        try:
                            cm.save_current_as_previous(engine.to_dataframe(), planning_month=planning_month)
                            print('[cycle_manager] bootstrap: saved first-ever snapshot')
                        except Exception as exc:
                            import traceback
                            print(f'[cycle_manager] bootstrap snapshot ERROR (MoM will not work): {exc}\n{traceback.format_exc()}')

                    save_sessions_to_disk()
            except Exception as exc:
                import traceback
                return jsonify({'error': str(exc), 'trace': traceback.format_exc()}), 500

            from ui.serializers import uom_suspects_payload
            return jsonify({
                'success': True,
                'summary': engine.get_summary(),
                'log': log_buf.getvalue(),
                # UoM guard: open suspects make the frontend raise the
                # blocking confirmation dialog right after calculating.
                'uom': uom_suspects_payload(engine),
                'parameters': {
                    'planning_month': planning_month,
                    'months_actuals': months_actuals,
                    'months_forecast': months_forecast,
                }
            })

    return bp


_REVIEW_CHANGED = ('De instantie is gewijzigd sinds deze controle werd geopend (bijvoorbeeld in '
                   'een ander venster). Er is niets opgeslagen; open de controle opnieuw.')
_DEPENDENCY_CHANGED = ('Terwijl de instantie opnieuw werd berekend, is een beslissing over eenheden '
                       'gewijzigd. Er is niets opgeslagen; controleer opnieuw en pas dan toe.')
# What a review rests on, besides its files: a change to any of these in
# another window makes an opened check stale.
_REVIEW_STATE_KEYS = ('extract_files', 'parameters', 'pending_edits', 'machine_overrides',
                      'value_aux_overrides')


class _DependencyChanged(Exception):
    """A unit decision changed while an apply was being built."""
_EXTRACT_ROLES = ('bom', 'routing', 'stock', 'forecast')


def _review_session(sessions, session_id):
    """The session to review, or the refusal (a response) when there is none to review."""
    sess = sessions.get(session_id) if isinstance(session_id, str) else None
    if sess is None:
        return jsonify({'error': 'Deze instantie bestaat niet (meer).', 'error_kind': 'unknown_session'}), 404
    extract_files = sess.get('extract_files') or {}
    if not all(extract_files.get(role) for role in _EXTRACT_ROLES):
        return jsonify({'error': ('Deze instantie is gemaakt uit een volledig werkboek (Single File); '
                                  'daarvoor bestaat geen controle.'), 'error_kind': 'no_check'}), 400
    missing = [role for role in _EXTRACT_ROLES if not Path(extract_files[role]).is_file()]
    if missing:
        names = ', '.join(f'{role} ({Path(extract_files[role]).name})' for role in missing)
        return jsonify({'error': f'Bestand(en) van deze instantie ontbreken: {names}. Er is niets '
                                 f'gewijzigd.', 'error_kind': 'files_missing'}), 400
    return sess


def _review_state(sess) -> str:
    """What the instance rests on now: its files, sheet and adjustments, its parameters,
    plan edits and overrides. Another window that changed any of it makes a check stale."""
    canonical = json.dumps({key: sess.get(key) for key in _REVIEW_STATE_KEYS}, sort_keys=True,
                           ensure_ascii=True, default=str)
    return hashlib.sha256(canonical.encode('ascii')).hexdigest()


def _json_object() -> dict:
    """The request's JSON object; {} for none, for malformed JSON and for JSON that is no
    object. Thousands of nested brackets make the json module raise RecursionError, which
    get_json(silent=True) does not catch: that too is no object, not a server error."""
    try:
        data = request.get_json(silent=True)
    except RecursionError:
        return {}
    return data if isinstance(data, dict) else {}


def _review_info(sess) -> dict:
    return {'session_id': sess['id'], 'name': sess.get('custom_name') or sess.get('filename'),
            'calculated': sess.get('parameters') is not None, 'state': _review_state(sess)}


def _review_sheet(extract_files, forecast_path):
    """The sheet an instance's forecast is read from: chosen at upload, the sheet of its
    adjustments, or the one the reader takes by itself. None when it cannot be told."""
    if extract_files.get(FORECAST_SHEET_KEY):
        return extract_files[FORECAST_SHEET_KEY]
    stored = extract_files.get(ADJUSTMENTS_KEY) or {}
    if stored.get('sheet'):
        return stored['sheet']
    try:
        from modules.forecast_table import read_forecast_workbook
        return read_forecast_workbook(forecast_path).sheet
    except Exception:
        return None


def _review_params(sess):
    params = sess.get('parameters') or {}
    meta = sess.get('metadata') or {}
    month = str(params.get('planning_month') or meta.get('planning_month') or '').replace('/', '-')[:7]

    def number(key):
        value = params.get(key, meta.get(key))
        try:
            return int(value) if value not in (None, '') else None
        except (TypeError, ValueError):
            return None
    return month, number('months_actuals'), number('months_forecast')


def _review_upload(sess, data, global_config) -> '_MultiUpload':
    """The instance's own files, read the way an upload of them would be read."""
    from ui.master_source import resolve_for_session
    extract_files = sess['extract_files']
    paths = {role: extract_files[role] for role in _EXTRACT_ROLES}
    folder = Path(paths['forecast']).parent
    if ADJUSTMENTS_KEY in data:
        adjustments = parse_adjustments_payload(data.get(ADJUSTMENTS_KEY))
    else:
        adjustments = parse_adjustments_payload(extract_files.get(ADJUSTMENTS_KEY))
    sheet = extract_files.get(FORECAST_SHEET_KEY) or None
    if adjustments and not adjustments.file_sha256:
        adjustments = adjustments.bound_to(sheet, upload_check.file_sha256(paths['forecast']))
    if adjustments:
        effective = _review_sheet(extract_files, paths['forecast'])
        if effective is None:
            raise AdjustmentError(
                'Het blad waarvan deze instantie haar forecast leest, is niet vast te stellen; '
                'aanpassen kan daarom niet in deze controle. Laad de bestanden opnieuw.')
        if adjustments.sheet not in (None, effective):
            raise AdjustmentError(
                f"In de controle van een instantie staat het blad vast: de forecast komt van blad "
                f"'{effective}', de aanpassingen zijn gemaakt op blad '{adjustments.sheet}'.")
    month, actuals, horizon = _review_params(sess)
    return _MultiUpload(
        staging=folder, out_upload_dir=folder.parent, folder=folder,
        src=resolve_for_session(sess), preview=True, approved='', forecast_sheet=sheet,
        requested_name=None, requested_planning_month=month, requested_actuals=actuals,
        requested_forecast=horizon, staged_paths=dict(paths), saved_paths=dict(paths),
        sent=[(role, Path(path).name, path) for role, path in paths.items()],
        global_config=global_config, adjustments=adjustments)


def _review_check(upload, sess, global_config) -> dict:
    """The check of the instance's files, with the configuration a rebuild of it uses."""
    from modules.data_loader import DataLoader
    from ui.engine_rebuild import get_session_config_overrides
    if upload.src is None:
        raise ValueError(NO_MASTER_ERROR)
    upload.config_overrides = get_session_config_overrides(sess, global_config)
    files = upload_check.describe_files(upload.sent)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            loader = DataLoader(
                excel_file=upload.src.file_path,
                extract_files=upload_check.session_extract_files(
                    upload.staged_paths, upload.forecast_sheet, upload.adjustments_payload),
                config_overrides=upload.config_overrides,
                master_data=upload.src.master_data)
            loader.load_all()
    except ForecastLayoutError as exc:
        sheets, options, _table = _forecast_workbook(upload)
        return upload_check.build_check(
            files=files, refusals=[str(exc)], staging=upload.staging,
            forecast_sheet=upload.forecast_sheet, sheets=options,
            view=upload_check.forecast_view(sheets), master=upload.master_identity(),
            adjustments=upload.adjustments)
    blocking = list(getattr(loader, 'forecast_blocking', None) or [])
    missing = _missing_required_loader_data(loader)
    params = _upload_planning_params(loader, upload.requested_planning_month,
                                     upload.requested_actuals, upload.requested_forecast,
                                     global_config)
    return _build_check(upload, loader, files, blocking, missing, params)


def _session_snapshot(sess) -> dict:
    """A copy of the session that a failed apply restores: deep, except the engine
    objects, which an apply replaces and never changes."""
    snapshot = {}
    for key, value in sess.items():
        if key in ('engine', 'clean_engine'):
            snapshot[key] = value
            continue
        try:
            snapshot[key] = copy.deepcopy(value)
        except Exception:
            snapshot[key] = value
    return snapshot


def _apply_review(sess, upload, global_config, install_clean_engine_baseline,
                  replay_pending_edits, save_sessions_to_disk, app_context,
                  dependency_changed=lambda: False) -> dict:
    """Give the instance the reading of `upload`; calculate it again when it was calculated.

    The new engine is built before the instance changes. What changes after
    that (its files, baseline, plan edits replayed, the store on disk) is
    undone when any of it fails: the instance is then as it was.
    """
    from ui.engine_rebuild import build_clean_engine_for_session
    from ui.locks import engine_rebuild_lock
    new_files = dict(sess['extract_files'])
    new_files.pop(ADJUSTMENTS_KEY, None)
    if upload.adjustments_payload:
        new_files[ADJUSTMENTS_KEY] = upload.adjustments_payload
    if new_files == sess['extract_files']:
        return {'changed': False, 'calculated': sess.get('parameters') is not None,
                'skipped_edits': []}
    with engine_rebuild_lock:
        calculated = sess.get('parameters') is not None
        snapshot = _session_snapshot(sess)
        engine = None
        if calculated:
            # Built from copies: whatever the build touches is not the live session.
            trial = _session_snapshot(sess)
            trial['extract_files'] = new_files
            engine = build_clean_engine_for_session(trial, global_config)
            if engine is None:
                raise ValueError('de instantie heeft geen masterdata of parameters om mee te rekenen')
        if dependency_changed():
            raise _DependencyChanged()
        try:
            # A new dict: a duplicated instance shares the old one and keeps it.
            sess['extract_files'] = new_files
            skipped = []
            if engine is not None:
                install_clean_engine_baseline(sess, engine, clear_machine_overrides=False)
                with app_context():
                    skipped = replay_pending_edits(sess, engine) or []
                sess['engine'] = engine
            save_sessions_to_disk()
        except Exception:
            sess.clear()
            sess.update(snapshot)
            raise
    return {'changed': True, 'calculated': calculated, 'skipped_edits': list(skipped)}


def _session_payload(
    session_id,
    file_path,
    filename,
    requested_name,
    loader,
    planning_month,
    extract_files=None,
    months_actuals=None,
    months_forecast=None,
    upload_commit_id=None,
    acknowledged=None,
):
    payload = {
        'id': session_id,
        # '' = geen basiswerkboek: de sessie rekent vanuit de app-beheerde
        # master-store (+ extracts).
        'file_path': str(file_path) if file_path else '',
        'filename': filename,
        'custom_name': requested_name,
        'engine': None,
        'value_results': {},
        'metadata': {
            'materials': len(loader.materials),
            'bom_items': len(loader.bom),
            'machines': len(loader.machines),
            'periods': len(loader.periods),
            'site': getattr(loader.config, 'site', '') or '',
            'planning_month': planning_month,
            # The actuals months and the horizon proposed or asked for at
            # upload. A session has no parameters until it is calculated; the
            # page fills its fields from here, so that a reload before the
            # first calculation does not lose what was approved.
            'months_actuals': months_actuals,
            'months_forecast': months_forecast,
            # The id of the commit that made this session, when the page gave
            # one: the same commit sent again is answered with this session.
            'upload_commit_id': upload_commit_id,
            # What the planner saw and approved in the check of this upload
            # (ui/upload_check.acknowledged_at_upload): not shown again after.
            'acknowledged': acknowledged,
            # What the forecast reader took in, for the file banner of an
            # instance that has no results yet (None for a loader without one).
            'forecast': getattr(loader, 'forecast_summary', None),
        },
        'uploaded_at': datetime.now().isoformat(),
        'undo_stack': [],
        'redo_stack': [],
        'pending_edits': {},
        'value_aux_overrides': {},
        'machine_overrides': {},
        # Explicit empty list: a FRESH upload must never inherit the previous
        # session's dynamic products via the global-config mirror (None would
        # mean "fall back to the live engine / global" in the override chain).
        'added_products': [],
    }
    if extract_files is not None:
        payload['extract_files'] = extract_files
    return payload


# (form field, role, label, words one of which the file name must contain)
_EXTRACT_FIELDS = (
    ('bom_file', 'bom', 'BOM', ('bom',)),
    ('routing_file', 'routing', 'Routing', ('routing',)),
    ('stock_file', 'stock', 'Stock', ('stock',)),
    ('forecast_file', 'forecast', 'Forecast', ('forecast',)),
)

# Marks a staging folder that an earlier version of this application kept
# because it held the only copy of an earlier file (see _sweep_stale_staging).
_NOT_RESTORED = '_niet_teruggezet.txt'

# One at a time through the part of an upload that changes shared state: the
# files in the upload folder, the sessions and the session store on disk.
_commit_lock = threading.Lock()


def _new_upload_folder(out_upload_dir: Path) -> Path:
    """The folder of its own that the files of one upload are stored in.

    A file is never stored over a file with the same name that an earlier
    session reads again on its next rebuild: that session would then calculate
    with the new file after a restart (N26). Not created here: a preview
    stores nothing.
    """
    return out_upload_dir / f"upload_{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:8]}"

_PREVIEW_CHANGED = ('De bestanden, de planningsmaand of de masterdata zijn gewijzigd sinds de '
                    'controle. Er is niets opgeslagen; controleer opnieuw.')


@dataclass
class _Services:
    """What the upload borrows from the application (see create_workflow_blueprint)."""
    sessions: dict
    set_active_session_id: Callable[[Optional[str]], None]
    get_active: Callable[[], tuple]
    classify_upload_exception: Callable[[Exception, str], dict]
    get_config_overrides: Callable[[], dict]
    save_sessions_to_disk: Callable[[], None]
    open_commits: OrderedDict           # the commit ids that may still store (see _decide)


@dataclass
class _MultiUpload:
    """One upload of the four extracts on its way through the route."""
    staging: Path
    out_upload_dir: Path
    folder: Path                         # where the files go when accepted (_new_upload_folder)
    src: object                          # the resolved master source
    preview: bool
    approved: str                        # the digest the planner approved, '' when none
    forecast_sheet: Optional[str]
    requested_name: Optional[str]
    requested_planning_month: str
    requested_actuals: Optional[int]
    requested_forecast: Optional[int]
    staged_paths: dict = field(default_factory=dict)    # role -> path in the staging folder
    saved_paths: dict = field(default_factory=dict)     # role -> path in `folder`
    sent: list = field(default_factory=list)            # (role, file name as sent, staged path)
    name_warnings: list = field(default_factory=list)   # what the route noticed about the names
    config_overrides: dict = field(default_factory=dict)   # what the loader was given
    global_config: dict = field(default_factory=dict)      # the application's (for the horizon)
    # Names this commit: an id the application gave out, good for one session
    # at most, by which the page can ask what became of it ('' for a client
    # that sends none: such an upload is stored as it always was).
    commit_id: str = ''
    # What the planner adjusted in the reading of the forecast, bound to the
    # staged forecast file once it is there (docs/wizard-aanpassingen.md).
    adjustments: Adjustments = field(default_factory=Adjustments)

    @property
    def adjustments_payload(self) -> Optional[dict]:
        return self.adjustments.to_payload()

    def master_identity(self) -> dict:
        return upload_check.master_identity(self.src, self.config_overrides)

    @property
    def checking(self) -> bool:
        return self.preview or bool(self.approved)


def _flag(value) -> bool:
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _upload_multi_file(out_upload_dir, requested_name, requested_planning_month,
                       requested_actuals, requested_forecast, global_config, services):
    """Upload of the four extracts, in one of three modes.

    preview=1         read everything and answer with the check (ui/upload_check.py);
                      nothing is stored and no session is created.
    approved=<digest> create the session, but only when the check of this very
                      request has the digest the planner approved.
    neither           create the session straight away, as before.
    """
    # Centrale bronkeuze (ui/master_source.py): app-masterstore, anders het
    # legacy masterbestand. Het oude base_file-uploadveld is verwijderd — het
    # was vanuit de UI onbereikbaar; het masterwerkboek (Fase 2b) vervangt
    # die rol via de store-import.
    src = resolve_for_new_session(global_config)
    if src is None:
        return jsonify({'error': NO_MASTER_ERROR}), 400

    preview = _flag(request.form.get('preview'))
    approved = (request.form.get('approved') or '').strip()
    if preview and approved:
        return jsonify({'error': 'Een upload is een controle (preview) of een bevestiging '
                                 '(approved), niet beide.'}), 400
    commit_id = (request.form.get('commit_id') or '').strip()
    if commit_id and not _COMMIT_ID.fullmatch(commit_id):
        return jsonify({'error': 'Ongeldig kenmerk van de upload (commit_id).'}), 400
    try:
        adjustments = parse_adjustments(request.form.get(ADJUSTMENTS_KEY))
    except AdjustmentError as exc:
        return jsonify({'error': str(exc), 'error_kind': 'adjustments'}), 400

    _sweep_stale_staging(out_upload_dir)
    # The four files are read from a staging folder first and only moved into
    # a folder of their own once the set is accepted: a refused upload leaves
    # nothing behind, an accepted one never takes the place of a file that an
    # earlier session reads.
    upload = _MultiUpload(
        staging=out_upload_dir / f'_staging_{uuid.uuid4().hex}',
        out_upload_dir=out_upload_dir,
        folder=_new_upload_folder(out_upload_dir),
        src=src,
        preview=preview,
        approved=approved,
        # Exactly as sent: a sheet name may end in a space and is matched to the letter.
        forecast_sheet=request.form.get(FORECAST_SHEET_KEY) or None,
        requested_name=requested_name,
        requested_planning_month=requested_planning_month,
        requested_actuals=requested_actuals,
        requested_forecast=requested_forecast,
        global_config=global_config,
        commit_id=commit_id,
        adjustments=adjustments,
    )
    with _live_lock:
        _live_staging.add(str(upload.staging))
    try:
        return _read_and_decide(upload, services)
    finally:
        try:
            shutil.rmtree(upload.staging, ignore_errors=True)
        finally:
            # Whatever the cleanup ran into: the request is over.
            with _live_lock:
                _live_staging.discard(str(upload.staging))


# What a commit may call itself: enough for a UUID, nothing that needs escaping.
_COMMIT_ID = re.compile(r'[A-Za-z0-9_-]{8,64}')

_COMMIT_SPENT = ('Deze bevestiging is niet (meer) geldig: haar kenmerk is al gebruikt, is '
                 'ingetrokken of is niet door deze server uitgegeven. Dit verzoek heeft niets '
                 'opgeslagen.')

# How many commit ids may be open at once: far more than ever are. One that is
# pushed out is no longer open, so its commit is refused.
_OPEN_COMMITS_KEPT = 256

# The staging folders of the uploads this process is handling at this moment:
# never swept, however old.
_live_lock = threading.Lock()
_live_staging = set()

# A staging folder older than this was left behind by a request that is gone.
_STALE_STAGING_SECONDS = 3600


def _open_commit(open_commits) -> str:
    """Give out the id for one commit of an upload.

    A commit that carries an id stores only while that id is open: given out
    here, and not used or settled since. Whatever this application does not
    know (an id from before a restart, a made-up one, one that newer ones
    pushed out) is not open. Forgetting can therefore only refuse a commit,
    never let one through.
    """
    commit_id = uuid.uuid4().hex
    with _commit_lock:
        open_commits[commit_id] = True
        while len(open_commits) > _OPEN_COMMITS_KEPT:
            open_commits.popitem(last=False)
    return commit_id


def _settle_commit(commit_id, open_commits, sessions, get_active) -> dict:
    """Decide for good what became of the commit with this id.

    Asked by the page whenever a commit was not answered with "stored". The
    id is closed: a request that carries it and is still on its way, or still
    being read, is refused when it gets to storing (see _decide). When the
    commit did make its session, its answer is given again from what the
    session holds. Decided under the lock a commit stores under: a commit
    that is half-way is waited for, never seen. Nothing else is changed:
    whether that session is the active one is said, not set.
    """
    with _commit_lock:
        open_commits.pop(commit_id, None)
        stored = _session_of_commit(sessions, commit_id)
        if stored is None:
            return {'stored': False, 'upload': None, 'active': False}
        return {
            'stored': True,
            'upload': _stored_commit_answer(stored),
            'active': (get_active()[0] or {}).get('id') == stored['id'],
        }


def _sweep_stale_staging(out_upload_dir):
    """Remove staging folders that an earlier request left behind.

    A request removes its own folder, but a killed process or a file that was
    still open at that moment leaves one, with a copy of the uploaded files in
    it. Never touched: the folder of a request that is running (whatever its
    age), and a folder that an earlier version of this application kept
    because it held an earlier file ('_previous_') or the note about one,
    which may be the only copy.
    """
    try:
        folders = list(out_upload_dir.glob('_staging_*'))
    except OSError:
        return
    for folder in folders:
        with _live_lock:
            if str(folder) in _live_staging:
                continue
        try:
            if not folder.is_dir() or time.time() - folder.stat().st_mtime < _STALE_STAGING_SECONDS:
                continue
            names = [entry.name for entry in folder.iterdir()]
        except OSError:
            continue
        if _NOT_RESTORED in names or any(name.startswith('_previous_') for name in names):
            continue
        shutil.rmtree(folder, ignore_errors=True)


def _read_and_decide(upload, services):
    refused = _stage_files(upload, services)
    if refused is not None:
        return refused
    if upload.adjustments and not upload.adjustments.file_sha256:
        # Bound to the file they are first applied to: the same adjustments are
        # never read against another forecast file (the reader refuses that).
        upload.adjustments = upload.adjustments.bound_to(
            upload.forecast_sheet, upload_check.file_sha256(upload.staged_paths['forecast']))

    try:
        files = upload_check.describe_files(upload.sent) if upload.checking else []
        loader = _load_staged(upload, services)
    except Exception as exc:
        if upload.checking and isinstance(exc, ForecastLayoutError):
            # The reader could not tell which table is the forecast. The check
            # carries its diagnosis and the sheets the planner may choose from.
            sheets, options, _table = _forecast_workbook(upload)
            check = upload_check.build_check(
                files=files, refusals=[str(exc)], staging=upload.staging,
                forecast_sheet=upload.forecast_sheet, sheets=options,
                view=upload_check.forecast_view(sheets),
                master=upload.master_identity(), adjustments=upload.adjustments)
            return _answer_refused_check(check, upload, str(exc), 'forecast_layout')
        import traceback
        print(f'[upload-multi] load error: {traceback.format_exc()}')
        return jsonify(services.classify_upload_exception(exc, 'inlezen extract-bestanden')), 400

    try:
        return _decide(upload, loader, files, services)
    except Exception as exc:
        import traceback
        print(f'[upload-multi] session error: {traceback.format_exc()}')
        return jsonify(services.classify_upload_exception(exc, 'sessie aanmaken (multi)')), 400


def _stage_files(upload, services):
    """Save the four files into the staging folder. Returns the refusal, or None."""
    for form_key, dict_key, label, required_keywords in _EXTRACT_FIELDS:
        sent_file = request.files[form_key]
        if sent_file.filename == '':
            return jsonify({'error': f'No file selected for {form_key}'}), 400
        fname_lower = sent_file.filename.lower()
        if not any(keyword in fname_lower for keyword in required_keywords):
            message = (
                f'Wrong file for {label} field: "{sent_file.filename}" does not look like a {label} file. '
                f'Expected the filename to contain: {", ".join(required_keywords)}.'
            )
            if form_key != 'forecast_file':
                return jsonify({'error': message}), 400
            upload.name_warnings.append(message)
        safe_name = secure_filename(sent_file.filename)
        if not safe_name:
            return jsonify({'error': f'Invalid filename for {form_key}: "{sent_file.filename}"'}), 400
        taken = {os.path.basename(p).casefold() for p in upload.staged_paths.values()}
        if safe_name.casefold() in taken:
            # Two fields with one file name would be stored as one file (the
            # file system does not tell upper from lower case).
            return jsonify({'error': (
                f'Het bestand "{sent_file.filename}" is voor meer dan één veld gekozen. '
                f'Kies voor BOM, Routing, Stock en Forecast vier verschillende bestanden.')}), 400
        destination = upload.folder / safe_name
        try:
            upload.staging.mkdir(parents=True, exist_ok=True)
            sent_file.save(str(upload.staging / safe_name))
        except Exception as exc:
            return jsonify(services.classify_upload_exception(exc, f'opslaan {form_key}')), 400
        upload.staged_paths[dict_key] = str(upload.staging / safe_name)
        upload.saved_paths[dict_key] = str(destination)
        upload.sent.append((dict_key, sent_file.filename, upload.staged_paths[dict_key]))
    return None


def _load_staged(upload, services):
    """Read the staged files the way a calculation will read the stored ones."""
    upload.config_overrides = services.get_config_overrides()
    with contextlib.redirect_stdout(io.StringIO()):
        from modules.data_loader import DataLoader
        # Zelfde loadervorm als calculate/rebuild: basis + eventuele
        # store-overlay. Voorheen ontbrak master_data op het werkboekpad,
        # waardoor de upload-preview (sidebar-metadata) andere aantallen
        # toonde dan de berekening erna.
        loader = DataLoader(
            excel_file=upload.src.file_path,
            extract_files=upload_check.session_extract_files(upload.staged_paths,
                                                             upload.forecast_sheet,
                                                             upload.adjustments_payload),
            config_overrides=upload.config_overrides,
            master_data=upload.src.master_data,
        )
        loader.load_all()
    return loader


def _decide(upload, loader, files, services):
    """Answer with the check, refuse, or store the set as a session."""
    # A forecast that contradicts itself is still read the way it always was
    # (an existing session keeps restoring), but it is no basis for a new one.
    blocking = list(getattr(loader, 'forecast_blocking', None) or [])
    missing = _missing_required_loader_data(loader)
    params = _upload_planning_params(
        loader,
        upload.requested_planning_month,
        upload.requested_actuals,
        upload.requested_forecast,
        upload.global_config,
    )
    if not upload.checking:
        if blocking:
            return jsonify({
                'error': 'Forecast niet ingelezen. ' + ' '.join(blocking),
                'error_kind': 'forecast_layout',
            }), 400
        if missing:
            return jsonify({
                'error': 'The uploaded file is missing required data. Please check that all expected sheets and columns are present.',
                'missing': missing,
            }), 400
    if upload.preview:
        return jsonify({'preview': _build_check(upload, loader, files, blocking, missing, params)})
    with _commit_lock:
        # A commit that carries an id stores only while that id is open. It
        # is no longer open when a commit with it made its session already
        # (the request arrived twice), or when the page asked what became of
        # it and was told: nothing, and nothing will (this request was still
        # on its way, or still being read: see settle_upload_commit). Looked
        # up inside the lock, so that the two cannot pass each other.
        if upload.commit_id and upload.commit_id not in services.open_commits:
            return jsonify({'error': _COMMIT_SPENT, 'error_kind': 'commit_spent'}), 409
        check = None
        if upload.approved:
            check = _build_check(upload, loader, files, blocking, missing, params)
            if check['digest'] != upload.approved or not check['accepted']:
                return _answer_refused_check(check, upload, ' '.join(check['refusals']), 'refused')
        return _commit_multi_file(upload, loader, params, services, check)


def _session_of_commit(sessions, commit_id):
    """The session a commit with this id made, or None."""
    if not commit_id:
        return None
    for sess in list(sessions.values()):  # NOSONAR(S7504) deliberate snapshot
        if (sess.get('metadata') or {}).get('upload_commit_id') == commit_id:
            return sess
    return None


def _stored_commit_answer(stored):
    """The answer of the commit that made `stored`, from what the session holds.

    Without the warnings of that answer: they are not kept with the session.
    The page takes them from the check the planner approved, which is what
    the commit stored (upload_check.answer_warnings).
    """
    metadata = stored.get('metadata') or {}
    return {
        'success': True,
        'session_id': stored['id'],
        'filename': stored.get('filename'),
        'custom_name': stored.get('custom_name'),
        'planning_month': metadata.get('planning_month'),
        'months_actuals': metadata.get('months_actuals'),
        'months_forecast': metadata.get('months_forecast'),
        'summary': {
            'materials': metadata.get('materials'),
            'bom_items': metadata.get('bom_items'),
            'machines': metadata.get('machines'),
            'periods': metadata.get('periods'),
            'forecast': metadata.get('forecast'),
        },
    }


def _forecast_workbook(upload):
    """The forecast workbook as the check shows it: (sheets, sheet options, table).

    Read once more from the staged file, the same way the loader read it (the
    same sheet choice), so that the view shows the reading that was done.
    ([], [], None) when it cannot be read: showing the workbook serves the
    planner only; the reading is judged by the loader, and its outcome stands
    without this view.
    """
    try:
        return forecast_workbook_view(upload.staged_paths['forecast'], upload.forecast_sheet,
                                      upload.adjustments)
    except Exception:
        return [], [], None


def _build_check(upload, loader, files, blocking, missing, params):
    """The check for a set the loader could read (see ui/upload_check.py)."""
    planning_month, months_actuals, months_forecast = params
    refusals = list(blocking)
    extracts, uom = _extract_views(loader)
    if uom['open']:
        # The page waits for every unit decision before OK; so does the server,
        # for whoever approves without the page (a script, an old page).
        names = ', '.join(sorted(uom['open'])[:8])
        refusals.append(f"Beslis eerst over de eenheid van {len(uom['open'])} component(en) in de "
                        f"BOM: {names}.")
    if missing:
        refusals.append(upload_check.missing_data_refusal(missing))
    planning = None
    if getattr(loader, 'config', None) is not None:
        planning, planning_refusals = upload_check.planning_check(
            loader, upload.requested_planning_month, planning_month, months_actuals,
            months_forecast)
        refusals.extend(planning_refusals)
    sheets, options, table = _forecast_workbook(upload)
    return upload_check.build_check(
        files=files, refusals=refusals, staging=upload.staging,
        forecast_sheet=upload.forecast_sheet, sheets=options, loader=loader,
        planning=planning, view=upload_check.forecast_view(sheets, table, loader, planning),
        extracts=extracts, uom=uom,
        warnings=_upload_warnings(upload, loader),
        master=upload.master_identity(), adjustments=upload.adjustments)


def _extract_views(loader):
    """How BOM, routing and stock were read, and the unit check of the BOM.

    The reading only: the page fetches the cells of a workbook when the
    planner opens its tab (/api/upload/sheet). A check therefore neither
    carries nor waits for three workbooks the planner may not look at.
    """
    from ui import uom_store
    uom = upload_check.uom_state(loader, uom_store.get_dismissed(), uom_store.get_notes())
    views = {kind: upload_check.extract_view(kind, None, loader, uom)
             for kind in ('bom', 'routing', 'stock')}
    return views, uom


def _upload_warnings(upload, loader):
    """What the route noticed about the file names, then every load warning."""
    return ([{'source': 'Upload', 'message': message} for message in upload.name_warnings]
            + list(getattr(loader, 'load_warnings', None) or []))


def _answer_refused_check(check, upload, refusal, kind):
    """The answer for a check that does not lead to a session.

    A preview shows it. A commit is refused: with 409 when what was read is no
    longer what the planner approved, with 400 when it was approved although
    it cannot be accepted. Nothing has been stored in either case.
    """
    if upload.preview:
        return jsonify({'preview': check})
    if check['digest'] != upload.approved:
        return jsonify({'error': _PREVIEW_CHANGED, 'error_kind': 'preview_changed',
                        'preview': check}), 409
    return jsonify({'error': refusal, 'error_kind': kind, 'preview': check}), 400


def _commit_multi_file(upload, loader, params, services, check=None):
    """Store the accepted set as a session: files, session and store, or none of them.

    The session is put together before anything moves. The files then go into
    the folder of this upload; when registering or saving the session fails
    after that, the session is taken out again and so are the files, so an
    upload that reports an error has changed nothing.
    """
    planning_month, months_actuals, months_forecast = params
    sessions = services.sessions
    bom_filename = request.files['bom_file'].filename
    # A checked commit: the planner saw every warning in the check and
    # approved it, so the answer carries none and the session keeps them as
    # seen. An upload without the check answers with them, as it always did.
    if check is not None:
        upload_warnings = []
        acknowledged = upload_check.acknowledged_at_upload(
            loader, upload.staging, upload.folder, check.get('planning'))
    else:
        upload_warnings = upload_check.answer_warnings(_upload_warnings(upload, loader),
                                                       upload.staging)
        acknowledged = None
    session_id = str(uuid.uuid4())
    session = _session_payload(
        session_id,
        upload.src.file_path,
        bom_filename,
        upload.requested_name,
        loader,
        planning_month,
        extract_files=upload_check.session_extract_files(upload.saved_paths,
                                                         upload.forecast_sheet,
                                                         upload.adjustments_payload),
        months_actuals=months_actuals,
        months_forecast=months_forecast,
        upload_commit_id=upload.commit_id or None,
        acknowledged=acknowledged,
    )
    upload.src.apply_to_session(session)
    # The answer is put together before anything moves: once the session is
    # stored, nothing may still fail and report an upload that did not happen.
    answer = jsonify({
        'success': True,
        'session_id': session_id,
        'filename': bom_filename,
        'custom_name': upload.requested_name,
        'planning_month': planning_month,
        'months_actuals': months_actuals,
        'months_forecast': months_forecast,
        'summary': _upload_summary(loader),
        'warnings': upload_warnings,
    })
    active_before = (services.get_active()[0] or {}).get('id')

    promotion = _promote_staged_files(upload)
    try:
        sessions[session_id] = session
        services.set_active_session_id(session_id)
        services.save_sessions_to_disk()
    except Exception as failure:
        try:
            sessions.pop(session_id, None)
            services.set_active_session_id(active_before)
        finally:
            # Whatever else fails on the way back, the files are taken out.
            promotion.undo(failure)     # raises its own error when a file cannot be removed
        raise
    # The id has made its session: it is used, whatever becomes of that session.
    services.open_commits.pop(upload.commit_id, None)
    return answer


class _Promotion:
    """The accepted files moved into the folder of their upload, with the way back.

    The folder is new and holds nothing else, so no earlier file is ever
    moved or replaced: the way back only takes the new files out again.
    """

    def __init__(self, upload):
        self.upload = upload
        self.created = False
        self.written = []

    def create_folder(self):
        self.upload.folder.mkdir()          # new: an existing folder is not this upload's
        self.created = True

    def move_in(self, staged, destination):
        os.replace(staged, destination)
        self.written.append(destination)

    def undo(self, failure):
        """Take the new files out again, and their folder with them.

        A new file that cannot be taken out is named in the OSError this
        raises; no session reads it.
        """
        not_removed = []
        for destination in self.written:
            try:
                os.remove(destination)
            except OSError:
                not_removed.append(destination)
        if self.created and not not_removed:
            with contextlib.suppress(OSError):
                self.upload.folder.rmdir()
        if not_removed:
            left = ', '.join(os.path.basename(path) for path in not_removed)
            raise OSError(f"De upload is mislukt ({failure}). Van de mislukte upload kon niet uit "
                          f"de uploadmap worden verwijderd: {left}.") from failure


def _promote_staged_files(upload):
    """Move the accepted files into the folder of this upload: all four, or none.

    When any move fails, for instance because a file is open in Excel, the
    files already moved are taken out again before the error is raised.
    Returns the promotion, whose `undo` takes them out again later.
    """
    promotion = _Promotion(upload)
    try:
        promotion.create_folder()
        for dict_key, staged in upload.staged_paths.items():
            promotion.move_in(staged, upload.saved_paths[dict_key])
    except Exception as failure:
        promotion.undo(failure)
        raise
    return promotion


def _upload_single_file(
    out_upload_dir,
    requested_name,
    requested_planning_month,
    requested_actuals,
    requested_forecast,
    sessions,
    set_active_session_id,
    classify_upload_exception,
    save_sessions_to_disk,
    global_config=None,
    get_active=None,
):
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    upload = request.files['file']
    if upload.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    safe_name = secure_filename(upload.filename)
    if not safe_name:
        return jsonify({'error': f'Invalid filename: "{upload.filename}"'}), 400
    # A folder of its own: the workbook is saved before it is read, and saved
    # over a workbook with the same name it would have replaced the source of
    # an existing session, also when it was then refused.
    folder = _new_upload_folder(out_upload_dir)
    file_path = folder / safe_name
    try:
        folder.mkdir()          # new: an existing folder is not this upload's, and is left alone
    except Exception as exc:
        return jsonify(classify_upload_exception(exc, 'opslaan upload')), 400
    try:
        upload.save(str(file_path))
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify(classify_upload_exception(exc, 'opslaan upload')), 400

    try:
        with contextlib.redirect_stdout(io.StringIO()):
            from modules.data_loader import DataLoader
            loader = DataLoader(str(file_path))
            loader.load_all()
    except Exception as exc:
        import traceback
        print(f'[upload-single] load error: {traceback.format_exc()}')
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify(classify_upload_exception(exc, 'inlezen Excel')), 400

    try:
        missing = _missing_required_loader_data(loader)
        if missing:
            shutil.rmtree(folder, ignore_errors=True)
            return jsonify({
                'error': 'The uploaded file is missing required data. Please check that all expected sheets and columns are present.',
                'missing': missing,
            }), 400

        planning_month, months_actuals, months_forecast = _upload_planning_params(
            loader,
            requested_planning_month,
            requested_actuals,
            requested_forecast,
            global_config,
        )
        session_id = str(uuid.uuid4())
        session = _session_payload(
            session_id,
            file_path,
            upload.filename,
            requested_name,
            loader,
            planning_month,
            months_actuals=months_actuals,
            months_forecast=months_forecast,
        )
        # Put together before anything is registered: once the session is
        # stored, nothing may still fail and report an upload that did not happen.
        answer = jsonify({
            'success': True,
            'session_id': session_id,
            'filename': upload.filename,
            'custom_name': requested_name,
            'planning_month': planning_month,
            'months_actuals': months_actuals,
            'months_forecast': months_forecast,
            'summary': _upload_summary(loader),
        })
        active_before = ((get_active() if get_active else (None, None))[0] or {}).get('id')
        sessions[session_id] = session
        try:
            set_active_session_id(session_id)
            save_sessions_to_disk()
        except Exception:
            # An upload that answers with an error has changed nothing.
            sessions.pop(session_id, None)
            with contextlib.suppress(Exception):
                set_active_session_id(active_before)
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return answer
    except Exception as exc:
        import traceback
        print(f'[upload-single] session error: {traceback.format_exc()}')
        # No session reads the folder: it was not registered, or taken out again.
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify(classify_upload_exception(exc, 'sessie aanmaken')), 400


def _missing_required_loader_data(loader):
    missing = []
    if not getattr(loader, 'materials', None):
        missing.append('materials')
    if not getattr(loader, 'bom', None):
        missing.append('bom')
    if not getattr(loader, 'routing', None):
        missing.append('routing')
    if not getattr(loader, 'machines', None):
        missing.append('machines')
    if not getattr(loader, 'forecasts', None):
        missing.append('forecasts')
    if not getattr(loader, 'periods', None):
        missing.append('periods')
    if getattr(loader, 'config', None) is None:
        missing.append('config')
    return missing


def _upload_planning_params(loader, requested_planning_month, requested_actuals, requested_forecast,
                            global_config=None):
    initial_date = getattr(loader.config, 'initial_date', None)
    planning_month = requested_planning_month or (initial_date.strftime('%Y-%m') if initial_date else '')
    months_actuals = requested_actuals if requested_actuals is not None else getattr(loader, 'forecast_actuals_months', 12)
    months_forecast = requested_forecast if requested_forecast is not None else getattr(loader.config, 'forecast_months', 12)
    # The horizon a calculation and a rebuild will use (master data first), so
    # that the check shows, and the session keeps, what comes back after a restart.
    months_forecast = resolve_months_forecast({'months_forecast': months_forecast}, global_config or {})
    return planning_month, months_actuals, months_forecast


def _upload_summary(loader):
    return {
        'materials': len(loader.materials),
        'bom_items': len(loader.bom),
        'machines': len(loader.machines),
        'periods': len(loader.periods),
        # What the forecast reader took in; None when no forecast was read.
        'forecast': getattr(loader, 'forecast_summary', None),
    }
