"""Top-level UI, upload, and calculation routes."""

import contextlib
import io
import os
import shutil
import uuid
from datetime import datetime
from typing import Callable

from flask import Blueprint, jsonify, render_template, request
from werkzeug.utils import secure_filename

from modules.planning_engine import PlanningEngine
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
                sessions,
                set_active_session_id,
                global_config,
                classify_upload_exception,
                get_config_overrides,
                save_sessions_to_disk,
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
        )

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

                    planning_month = req_data.get('planning_month', None)
                    try:
                        months_actuals = int(float(req_data.get('months_actuals', 0) or 0))
                        months_forecast = int(float(req_data.get('months_forecast', 12) or 12))
                    except (TypeError, ValueError, OverflowError):
                        return jsonify({'error': 'Ongeldige waarde voor months_actuals/months_forecast.'}), 400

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


def _session_payload(
    session_id,
    file_path,
    filename,
    requested_name,
    loader,
    planning_month,
    extract_files=None,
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


def _upload_multi_file(
    out_upload_dir,
    requested_name,
    requested_planning_month,
    requested_actuals,
    requested_forecast,
    sessions,
    set_active_session_id,
    global_config,
    classify_upload_exception,
    get_config_overrides,
    save_sessions_to_disk,
):
    # Centrale bronkeuze (ui/master_source.py): app-masterstore, anders het
    # legacy masterbestand. Het oude base_file-uploadveld is verwijderd — het
    # was vanuit de UI onbereikbaar; het masterwerkboek (Fase 2b) vervangt
    # die rol via de store-import.
    src = resolve_for_new_session(global_config)
    if src is None:
        return jsonify({'error': NO_MASTER_ERROR}), 400

    filename_keywords = {
        'bom_file': ['bom'],
        'routing_file': ['routing'],
        'stock_file': ['stock'],
        'forecast_file': ['forecast'],
    }
    field_labels = {
        'bom_file': 'BOM',
        'routing_file': 'Routing',
        'stock_file': 'Stock',
        'forecast_file': 'Forecast',
    }
    key_map = {
        'bom_file': 'bom',
        'routing_file': 'routing',
        'stock_file': 'stock',
        'forecast_file': 'forecast',
    }
    # The four files are read from a staging folder first and only moved into
    # the upload folder once the set is accepted. A refused upload used to
    # stay behind there, over the same-named file an existing session still
    # reads on its next rebuild.
    staging = out_upload_dir / f'_staging_{uuid.uuid4().hex}'
    try:
        return _stage_and_accept_multi_file(
            staging, out_upload_dir, key_map, filename_keywords, field_labels,
            src, requested_name, requested_planning_month, requested_actuals,
            requested_forecast, sessions, set_active_session_id,
            classify_upload_exception, get_config_overrides, save_sessions_to_disk,
        )
    finally:
        # Kept only when it holds earlier files that could not be put back.
        if not (staging / _NOT_RESTORED).exists():
            shutil.rmtree(staging, ignore_errors=True)


def _stage_and_accept_multi_file(
    staging,
    out_upload_dir,
    key_map,
    filename_keywords,
    field_labels,
    src,
    requested_name,
    requested_planning_month,
    requested_actuals,
    requested_forecast,
    sessions,
    set_active_session_id,
    classify_upload_exception,
    get_config_overrides,
    save_sessions_to_disk,
):
    staged_paths = {}
    saved_paths = {}
    upload_warnings = []
    for form_key, dict_key in key_map.items():
        upload = request.files[form_key]
        if upload.filename == '':
            return jsonify({'error': f'No file selected for {form_key}'}), 400
        fname_lower = upload.filename.lower()
        required_keywords = filename_keywords[form_key]
        if not any(keyword in fname_lower for keyword in required_keywords):
            label = field_labels[form_key]
            message = (
                f'Wrong file for {label} field: "{upload.filename}" does not look like a {label} file. '
                f'Expected the filename to contain: {", ".join(required_keywords)}.'
            )
            if form_key == 'forecast_file':
                upload_warnings.append(message)
            else:
                return jsonify({'error': message}), 400
        safe_name = secure_filename(upload.filename)
        if not safe_name:
            return jsonify({'error': f'Invalid filename for {form_key}: "{upload.filename}"'}), 400
        if safe_name.casefold() in {os.path.basename(p).casefold() for p in staged_paths.values()}:
            # Two fields with one file name would be stored as one file (the
            # file system does not tell upper from lower case).
            return jsonify({'error': (
                f'Het bestand "{upload.filename}" is voor meer dan één veld gekozen. '
                f'Kies voor BOM, Routing, Stock en Forecast vier verschillende bestanden.')}), 400
        try:
            staging.mkdir(parents=True, exist_ok=True)
            upload.save(str(staging / safe_name))
        except Exception as exc:
            return jsonify(classify_upload_exception(exc, f'opslaan {form_key}')), 400
        staged_paths[dict_key] = str(staging / safe_name)
        saved_paths[dict_key] = str(out_upload_dir / safe_name)

    try:
        with contextlib.redirect_stdout(io.StringIO()):
            from modules.data_loader import DataLoader
            # Zelfde loadervorm als calculate/rebuild: basis + eventuele
            # store-overlay. Voorheen ontbrak master_data op het werkboekpad,
            # waardoor de upload-preview (sidebar-metadata) andere aantallen
            # toonde dan de berekening erna.
            loader = DataLoader(
                excel_file=src.file_path,
                extract_files=staged_paths,
                config_overrides=get_config_overrides(),
                master_data=src.master_data,
            )
            loader.load_all()
    except Exception as exc:
        import traceback
        print(f'[upload-multi] load error: {traceback.format_exc()}')
        return jsonify(classify_upload_exception(exc, 'inlezen extract-bestanden')), 400

    # A forecast that contradicts itself is still read the way it always was
    # (an existing session keeps restoring), but it is no basis for a new one.
    blocking = getattr(loader, 'forecast_blocking', None) or []
    if blocking:
        return jsonify({
            'error': 'Forecast niet ingelezen. ' + ' '.join(blocking),
            'error_kind': 'forecast_layout',
        }), 400

    try:
        missing = _missing_required_loader_data(loader)
        if missing:
            return jsonify({
                'error': 'The uploaded file is missing required data. Please check that all expected sheets and columns are present.',
                'missing': missing,
            }), 400

        _promote_staged_files(staged_paths, saved_paths, staging)
        upload_warnings.extend(
            w['message'] for w in (getattr(loader, 'load_warnings', None) or [])
            if w.get('source') == 'Forecast')

        planning_month, months_actuals, months_forecast = _upload_planning_params(
            loader,
            requested_planning_month,
            requested_actuals,
            requested_forecast,
        )
        bom_filename = request.files['bom_file'].filename
        session_id = str(uuid.uuid4())
        sessions[session_id] = _session_payload(
            session_id,
            src.file_path,
            bom_filename,
            requested_name,
            loader,
            planning_month,
            extract_files=saved_paths,
        )
        src.apply_to_session(sessions[session_id])
        set_active_session_id(session_id)
        save_sessions_to_disk()

        return jsonify({
            'success': True,
            'session_id': session_id,
            'filename': bom_filename,
            'custom_name': requested_name,
            'planning_month': planning_month,
            'months_actuals': months_actuals,
            'months_forecast': months_forecast,
            'summary': _upload_summary(loader),
            'warnings': upload_warnings,
        })
    except Exception as exc:
        import traceback
        print(f'[upload-multi] session error: {traceback.format_exc()}')
        return jsonify(classify_upload_exception(exc, 'sessie aanmaken (multi)')), 400


# Marks a staging folder that still holds the only copy of an earlier file.
_NOT_RESTORED = '_niet_teruggezet.txt'


def _promote_staged_files(staged_paths, saved_paths, staging):
    """Move the accepted files into the upload folder: all four, or none.

    A file that is already there under the same name (an earlier upload) is
    moved aside first. When any move fails, for instance because a file is
    open in Excel, everything is put back as it was before the error is
    raised. An earlier file that cannot be put back either stays in the
    staging folder, which is then kept and named in the error.
    """
    set_aside = {}   # destination -> where its previous content went
    written = []
    try:
        for index, (dict_key, staged) in enumerate(staged_paths.items()):
            destination = saved_paths[dict_key]
            if os.path.exists(destination):
                previous = str(staging / f'_previous_{index}')
                os.replace(destination, previous)
                set_aside[destination] = previous
            os.replace(staged, destination)
            written.append(destination)
    except Exception as failure:
        for destination in written:
            with contextlib.suppress(OSError):
                os.remove(destination)
        stranded = []
        for destination, previous in set_aside.items():
            try:
                os.replace(previous, destination)
            except OSError:
                stranded.append(f'{os.path.basename(destination)} (nu {os.path.basename(previous)})')
        if stranded:
            message = (f"De upload is mislukt ({failure}) en de vorige versie van "
                       f"{', '.join(stranded)} kon niet worden teruggezet. Die staat nog in de "
                       f"map {staging}.")
            with contextlib.suppress(OSError):
                (staging / _NOT_RESTORED).write_text(message, encoding='utf-8')
            raise OSError(message) from failure
        raise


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
):
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    upload = request.files['file']
    if upload.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    safe_name = secure_filename(upload.filename)
    if not safe_name:
        return jsonify({'error': f'Invalid filename: "{upload.filename}"'}), 400
    file_path = out_upload_dir / safe_name
    try:
        upload.save(str(file_path))
    except Exception as exc:
        return jsonify(classify_upload_exception(exc, 'opslaan upload')), 400

    try:
        with contextlib.redirect_stdout(io.StringIO()):
            from modules.data_loader import DataLoader
            loader = DataLoader(str(file_path))
            loader.load_all()
    except Exception as exc:
        import traceback
        print(f'[upload-single] load error: {traceback.format_exc()}')
        return jsonify(classify_upload_exception(exc, 'inlezen Excel')), 400

    try:
        missing = _missing_required_loader_data(loader)
        if missing:
            return jsonify({
                'error': 'The uploaded file is missing required data. Please check that all expected sheets and columns are present.',
                'missing': missing,
            }), 400

        planning_month, months_actuals, months_forecast = _upload_planning_params(
            loader,
            requested_planning_month,
            requested_actuals,
            requested_forecast,
        )
        session_id = str(uuid.uuid4())
        sessions[session_id] = _session_payload(
            session_id,
            file_path,
            upload.filename,
            requested_name,
            loader,
            planning_month,
        )
        set_active_session_id(session_id)
        save_sessions_to_disk()

        return jsonify({
            'success': True,
            'session_id': session_id,
            'filename': upload.filename,
            'custom_name': requested_name,
            'planning_month': planning_month,
            'months_actuals': months_actuals,
            'months_forecast': months_forecast,
            'summary': _upload_summary(loader),
        })
    except Exception as exc:
        import traceback
        print(f'[upload-single] session error: {traceback.format_exc()}')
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


def _upload_planning_params(loader, requested_planning_month, requested_actuals, requested_forecast):
    initial_date = getattr(loader.config, 'initial_date', None)
    planning_month = requested_planning_month or (initial_date.strftime('%Y-%m') if initial_date else '')
    months_actuals = requested_actuals if requested_actuals is not None else getattr(loader, 'forecast_actuals_months', 12)
    months_forecast = requested_forecast if requested_forecast is not None else getattr(loader.config, 'forecast_months', 12)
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
