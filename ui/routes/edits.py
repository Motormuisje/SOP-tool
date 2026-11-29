"""Planning edit routes.

The volume cascade itself stays in ui.app for now and is injected here as
apply_volume_change. This keeps this module as route orchestration only.
"""

import copy
import io
import json
import uuid
from datetime import datetime
from typing import Callable

from flask import Blueprint, jsonify, request, send_file

from ui.serializers import row_payload
from modules.models import LineType
# A malformed, non-finite or overflowing number is refused with a 400.
from modules.numeric import finite_float as _finite_number
from ui.locks import serialized_with_rebuilds
from ui.pending_edits import trim_stack_group_aware
from ui.state_snapshot import snapshot_engine_state
from ui.volume_change import SHIFT_HOURS_LOOKUP_FALLBACK, recalculate_capacity_and_values


# apply_volume_change statuses that mean "this entry can never apply here".
_PERMANENT_REFUSALS = {403, 404}

# Session stores an edit cascade writes to; restored with the engine when a
# bulk undo/redo step fails halfway.
_EDIT_STATE_KEYS = ('pending_edits', 'capacity_overrides', 'inventory_overrides')


def _response_status(response) -> int:
    if isinstance(response, tuple):
        return int(response[1])
    return int(getattr(response, 'status_code', 200))


def _engine_state_response(current_engine, extra: dict | None = None) -> dict:
    """Full results/value_results/consolidation payload built from the engine.
    Shared by bulk edit and group undo/redo so a batch returns one final
    state rather than one response per cell."""
    payload = {
        'success': True,
        'results': {
            lt: [row_payload(r) for r in rows]
            for lt, rows in current_engine.results.items()
        },
        'value_results': {
            lt: [row_payload(r) for r in rows]
            for lt, rows in current_engine.value_results.items()
        },
        'consolidation': [
            row_payload(r)
            for r in current_engine.value_results.get(LineType.CONSOLIDATION.value, [])
        ],
    }
    if extra:
        payload.update(extra)
    return payload


def create_edits_blueprint(
    get_active: Callable[[], tuple],
    value_aux_editable_line_types: set,
    global_config: dict,
    apply_volume_change: Callable[..., object],
    ensure_reset_baseline: Callable[[dict, object], None],
    recalculate_value_results: Callable[[object, dict], None],
    save_sessions_to_disk: Callable[[], None],
    valuation_params_from_config: Callable[[object], object],
    restore_engine_state: Callable[[object, dict], None],
    snapshot_has_manual_edits: Callable[[dict], bool],
    build_clean_engine_for_session: Callable[[dict], object],
    install_clean_engine_baseline: Callable[[dict, object], None],
) -> Blueprint:
    bp = Blueprint('edits', __name__)

    def _valuation_params_dict(engine):
        vp = getattr(getattr(engine, 'data', None), 'valuation_params', None)
        if vp is None:
            return {str(k): float(v) for k, v in (global_config.get('valuation_params') or {}).items()}
        if isinstance(vp, dict):
            return {str(k): float(v) for k, v in vp.items()}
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

    @bp.route('/api/update_volume', methods=['POST'])
    @serialized_with_rebuilds
    def update_volume():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        data = request.get_json()
        if not data:
            return jsonify({'error': 'No JSON body'}), 400

        line_type = data.get('line_type')
        material_number = data.get('material_number')
        period = data.get('period')
        aux_column = str(data.get('aux_column', '') or '')
        new_value = _finite_number(data.get('new_value', 0))
        if new_value is None:
            return jsonify({'error': 'new_value must be a finite number'}), 400

        return apply_volume_change(
            sess,
            current_engine,
            line_type,
            material_number,
            period,
            new_value,
            aux_column=aux_column,
            push_undo=True,
        )

    @bp.route('/api/update_value_aux', methods=['POST'])
    @serialized_with_rebuilds
    def update_value_aux():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        data = request.get_json() or {}
        line_type = data.get('line_type')
        material_number = data.get('material_number')
        new_value = _finite_number(data.get('new_value', 0))
        if new_value is None:                      # ook 'NaN' en 'inf'
            return jsonify({'error': 'Invalid aux value'}), 400

        if line_type not in value_aux_editable_line_types:
            return jsonify({'error': f'Value aux for line type "{line_type}" is not editable'}), 403

        rows = current_engine.value_results.get(line_type, [])
        target_row = next((row for row in rows if row.material_number == material_number), None)
        if target_row is None:
            return jsonify({'error': 'Value row not found'}), 404
        ensure_reset_baseline(sess, current_engine)

        try:
            old_value = float(target_row.aux_column or 0)
        except (TypeError, ValueError):
            return jsonify({'error': 'Current aux value is not numeric'}), 400

        override_key = f'{line_type}||{material_number}'
        overrides = sess.setdefault('value_aux_overrides', {})
        existing = overrides.get(override_key, {})
        original_value = float(existing.get('original', old_value)) if isinstance(existing, dict) else old_value

        if abs(new_value - original_value) < 1e-9:
            overrides.pop(override_key, None)
        else:
            overrides[override_key] = {
                'original': original_value,
                'new_value': new_value,
            }

        recalculate_value_results(current_engine, sess)
        save_sessions_to_disk()

        value_results_dict = {
            line_type_key: [row_payload(row) for row in rows_value]
            for line_type_key, rows_value in current_engine.value_results.items()
        }
        consolidation = [
            row_payload(row)
            for row in current_engine.value_results.get(LineType.CONSOLIDATION.value, [])
        ]
        delta_pct = round((new_value - original_value) / abs(original_value) * 100, 2) if original_value != 0 else 0.0

        return jsonify({
            'success': True,
            'value_results': value_results_dict,
            'consolidation': consolidation,
            'edit_meta': {
                'old_value': old_value,
                'new_value': new_value,
                'original_value': original_value,
                'delta_pct': delta_pct,
            },
            'value_aux_overrides': sess.get('value_aux_overrides', {}),
        })

    @bp.route('/api/reset_value_planning_edits', methods=['POST'])
    @serialized_with_rebuilds
    def reset_value_planning_edits():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        sess['value_aux_overrides'] = {}

        recalculate_value_results(current_engine, sess)
        save_sessions_to_disk()

        value_results_dict = {
            line_type_key: [row_payload(row) for row in rows_value]
            for line_type_key, rows_value in current_engine.value_results.items()
        }
        consolidation = [
            row_payload(row)
            for row in current_engine.value_results.get(LineType.CONSOLIDATION.value, [])
        ]

        resp = {
            'success': True,
            'value_results': value_results_dict,
            'consolidation': consolidation,
            'value_aux_overrides': {},
        }
        return jsonify(resp)

    def _pop_group(from_stack: list) -> list:
        """Pop the last entry and, if it belongs to a bulk group, every further
        contiguous entry sharing its group_id (bulk pushes them together)."""
        entry = from_stack.pop()
        popped = [entry]
        gid = entry.get('group_id')
        if gid:
            while from_stack and from_stack[-1].get('group_id') == gid:
                popped.append(from_stack.pop())
        return popped

    def _apply_entries(sess, current_engine, entries, value_key):
        """Re-apply a batch of undo/redo entries and return one combined
        response. Single edits keep returning apply_volume_change's own
        response (preserving edit_meta for the caller). Grouped entries
        defer the whole-plan capacity+value recalc to one final pass.

        Returns ``(response, refused, other_error)``. ``refused`` are the
        entries apply_volume_change rejected as permanently inapplicable
        (403 line type not editable, 404 row gone after a rebuild or PAP
        change). ``other_error`` is the first response with any other error
        status; it is not evidence that the entry can never apply."""
        if len(entries) == 1:
            e = entries[0]
            response = apply_volume_change(
                sess, current_engine,
                e['line_type'], e['material_number'], e['period'],
                e[value_key], aux_column=e.get('aux_column', ''), push_undo=False,
            )
            status = _response_status(response)
            if status in _PERMANENT_REFUSALS:
                return response, [e], None
            return response, [], (response if status >= 400 else None)
        refused = []
        first_refusal = None
        for e in entries:
            response = apply_volume_change(
                sess, current_engine,
                e['line_type'], e['material_number'], e['period'],
                e[value_key], aux_column=e.get('aux_column', ''), push_undo=False,
                defer_recalc=True,
            )
            status = _response_status(response)
            if status in _PERMANENT_REFUSALS:
                refused.append(e)
                first_refusal = first_refusal or response
            elif status >= 400:
                return response, refused, response
        recalculate_capacity_and_values(current_engine, sess)
        if len(refused) == len(entries):
            return first_refusal, refused, None
        extra = {'group_size': len(entries)}
        if refused:
            extra['skipped'] = len(refused)
        return jsonify(_engine_state_response(current_engine, extra)), refused, None

    def _session_edit_state(sess):
        return {key: copy.deepcopy(sess.get(key)) for key in _EDIT_STATE_KEYS}

    def _restore_session_edit_state(sess, saved):
        for key, value in saved.items():
            if value is None:
                sess.pop(key, None)
            else:
                sess[key] = value

    def _other_instance(sess, wanted):
        """Een verzoek van een pagina die een andere instantie toont dan de open
        (een ander venster wisselde intussen): weigeren, niets doen."""
        if wanted and wanted != (sess or {}).get('id'):
            return jsonify({'error': 'Intussen is in een ander venster een andere instantie '
                                     'geopend. Er is niets gedaan; herlaad de pagina.',
                            'session_changed': True}), 409
        return None

    def _move_group(sess, current_engine, from_stack, to_stack, value_key, forward):
        """Undo or redo one step. The stacks follow the ENGINE: an entry moves
        to the opposite stack only once it has really been applied.

        Before, the entry was moved first and applied second, so a refused
        entry (its row gone after a rebuild) still landed on the opposite
        stack; redo then failed the same way and moved it back, for ever
        (BUGS.md M21). Now:
        - a permanently refused entry (403/404) is dropped, the rest of a bulk
          group is applied and moved;
        - any other failure (an exception, or another error status) rolls a
          bulk group back as a whole: the engine and the session's edit stores
          return to their state before the step and the entries go back on the
          stack they came from. Without that, entries applied before the
          failure stayed in the engine while the history said otherwise.
        The same holds for a single edit: an exception halfway through its
        cascade can leave part of it applied, so every step is snapshotted.
        The snapshot is taken BEFORE the step leaves its stack: if taking it
        fails, nothing has moved yet."""
        snapshot = snapshot_engine_state(current_engine, SHIFT_HOURS_LOOKUP_FALLBACK)
        saved_edit_state = _session_edit_state(sess)
        entries = _pop_group(from_stack)
        ordered = list(reversed(entries)) if forward else entries

        def _roll_back():
            restore_engine_state(current_engine, snapshot)
            _restore_session_edit_state(sess, saved_edit_state)
            from_stack.extend(reversed(entries))

        try:
            response, refused, other_error = _apply_entries(sess, current_engine, ordered, value_key)
        except Exception:
            _roll_back()
            raise
        if other_error is not None:
            _roll_back()
            return other_error
        refused_ids = {id(e) for e in refused}
        to_stack.extend(e for e in entries if id(e) not in refused_ids)
        trim_stack_group_aware(to_stack)
        return response

    @bp.route('/api/undo', methods=['POST'])
    @serialized_with_rebuilds
    def undo_edit():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400
        refused = _other_instance(sess, (request.get_json(silent=True) or {}).get('session_id'))
        if refused is not None:
            return refused
        undo_stack = sess.get('undo_stack', [])
        redo_stack = sess.setdefault('redo_stack', [])
        if not undo_stack:
            if sess.get('pending_edits'):
                # De geschiedenis van ongedaan maken leeft alleen in het geheugen,
                # en een import van bewerkingen zet er niets op; de bewerkingen
                # zelf staan op schijf.
                return jsonify({'error': 'Er is geen geschiedenis om ongedaan te maken: die is er '
                                         'alleen voor bewerkingen in deze sessie van het programma '
                                         '(niet na een herstart of een import). De bewerkingen '
                                         'blijven staan: zet de cel zelf terug of gebruik Reset.'}), 400
            return jsonify({'error': 'Er is niets om ongedaan te maken.'}), 400

        # Reverting applies old_values in stack (reverse) order so cells that
        # share a material unwind to the true pre-bulk state.
        return _move_group(sess, current_engine, undo_stack, redo_stack, 'old_value', forward=False)

    @bp.route('/api/redo', methods=['POST'])
    @serialized_with_rebuilds
    def redo_edit():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400
        refused = _other_instance(sess, (request.get_json(silent=True) or {}).get('session_id'))
        if refused is not None:
            return refused
        undo_stack = sess.setdefault('undo_stack', [])
        redo_stack = sess.get('redo_stack', [])
        if not redo_stack:
            return jsonify({'error': 'Er is niets om opnieuw te doen.'}), 400

        # Reapply in forward (application) order.
        return _move_group(sess, current_engine, redo_stack, undo_stack, 'new_value', forward=True)

    @bp.route('/api/update_volume_bulk', methods=['POST'])
    @serialized_with_rebuilds
    def update_volume_bulk():
        """Apply a batch of cell edits as one undoable group (Fase 1.2).

        Each cell goes through the same apply_volume_change cascade as a single
        edit, so a bulk result is identical to applying the cells one by one.
        The whole batch is one undo step (shared group_id)."""
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        data = request.get_json() or {}
        cells = data.get('cells', [])
        if not isinstance(cells, list) or not cells:
            return jsonify({'error': 'No cells to update'}), 400

        group_id = uuid.uuid4().hex
        undo_stack = sess.setdefault('undo_stack', [])
        applied = 0
        failed = []
        for cell in cells:
            try:
                line_type = cell['line_type']
                material_number = str(cell['material_number'])
                period = cell['period']
                aux_column = str(cell.get('aux_column', '') or '')
                new_value = float(cell['new_value'])
            except (KeyError, TypeError, ValueError):
                failed.append({'cell': cell, 'error': 'invalid cell payload'})
                continue
            resp = apply_volume_change(
                sess, current_engine, line_type, material_number, period,
                new_value, aux_column=aux_column, push_undo=False,
                defer_recalc=True,
            )
            payload = resp.get_json(silent=True) if hasattr(resp, 'get_json') else None
            if getattr(resp, 'status_code', 200) >= 400 or not (isinstance(payload, dict) and payload.get('success')):
                failed.append({'cell': cell, 'error': (payload or {}).get('error', 'apply failed')})
                continue
            if applied == 0:
                # First successful apply: only now is the batch a real edit
                # action, so only now may it invalidate redo history. A batch
                # that fails entirely must leave redo intact.
                sess.setdefault('redo_stack', []).clear()
            em = payload.get('edit_meta', {})
            undo_stack.append({
                'line_type': line_type,
                'material_number': material_number,
                'aux_column': aux_column,
                'period': period,
                'old_value': em.get('old_value', 0.0),
                'new_value': em.get('new_value', new_value),
                'group_id': group_id,
            })
            applied += 1
        trim_stack_group_aware(undo_stack)

        if applied == 0:
            return jsonify({'error': 'No cells could be updated', 'failed': failed}), 400

        # One whole-plan capacity+value recalc for the entire batch (the
        # per-cell volume cascades already ran with defer_recalc=True).
        recalculate_capacity_and_values(current_engine, sess)
        save_sessions_to_disk()
        return jsonify(_engine_state_response(current_engine, {
            'applied': applied,
            'failed': failed,
            'group_id': group_id,
        }))

    @bp.route('/api/edits/export')
    def export_edits():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400
        refused = _other_instance(sess, request.args.get('session_id'))
        if refused is not None:
            return refused

        edits = []
        for _, rows in current_engine.results.items():
            for row in rows:
                if row.manual_edits:
                    for period, edit_data in row.manual_edits.items():
                        original = edit_data.get('original', 0.0)
                        new_value = edit_data.get('new', 0.0)
                        delta_pct = round((new_value - original) / abs(original) * 100, 2) if original != 0 else 0.0
                        edits.append({
                            'line_type': row.line_type,
                            'material_number': row.material_number,
                            'aux_column': getattr(row, 'aux_column', '') or '',
                            'period': period,
                            'original': original,
                            'new': new_value,
                            'delta_pct': delta_pct,
                        })

        value_aux_edits = []
        for key, item in (sess or {}).get('value_aux_overrides', {}).items():
            try:
                line_type, material_number = key.split('||', 1)
                original = float(item.get('original', 0))
                new_value = float(item.get('new_value', original))
            except (AttributeError, TypeError, ValueError):
                continue
            delta_pct = round((new_value - original) / abs(original) * 100, 2) if original != 0 else 0.0
            value_aux_edits.append({
                'line_type': line_type,
                'material_number': material_number,
                'original': original,
                'new': new_value,
                'delta_pct': delta_pct,
            })

        export_data = {
            'exported_at': datetime.now().isoformat(),
            'edits': edits,
            'value_aux_edits': value_aux_edits,
        }
        buf = io.BytesIO(json.dumps(export_data, indent=2).encode('utf-8'))
        buf.seek(0)
        return send_file(buf, mimetype='application/json', as_attachment=True, download_name='edits.json')

    @bp.route('/api/edits/import', methods=['POST'])
    @serialized_with_rebuilds
    def import_edits():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        data = request.get_json(silent=True)
        if not data or not isinstance(data, dict):
            return jsonify({'error': 'No JSON body'}), 400
        edits = data.get('edits', [])
        value_aux_edits = data.get('value_aux_edits', [])
        if not isinstance(edits, list) or not isinstance(value_aux_edits, list):
            return jsonify({'error': 'Ongeldig bestand met bewerkingen.'}), 400
        # Alles of niets: eerst elke regel nakijken, dan toepassen; mislukt er
        # toch een, dan gaan de engine en de sessie terug naar ervoor. Anders
        # bleven de regels vóór de fout toegepast achter een foutmelding.
        parsed = []
        for index, edit in enumerate(edits, start=1):
            value = _finite_number(edit.get('new', 0)) if isinstance(edit, dict) else None
            if value is None:
                return jsonify({'error': f'Bewerking {index} heeft geen geldig getal. '
                                         f'Er is niets geïmporteerd.'}), 400
            parsed.append((edit.get('line_type'), edit.get('material_number'), edit.get('period'),
                           value, str(edit.get('aux_column', '') or '')))
        parsed_aux = []
        for index, edit in enumerate(value_aux_edits, start=1):
            if not isinstance(edit, dict) or edit.get('line_type') not in value_aux_editable_line_types:
                continue
            original = _finite_number(edit.get('original', 0))
            new_value = _finite_number(edit.get('new', edit.get('original', 0)))
            if original is None or new_value is None:
                return jsonify({'error': f'Hulpkolombewerking {index} heeft geen geldig getal. '
                                         f'Er is niets geïmporteerd.'}), 400
            parsed_aux.append((edit.get('line_type'), edit.get('material_number'), original, new_value))

        snapshot = snapshot_engine_state(current_engine, SHIFT_HOURS_LOOKUP_FALLBACK)
        saved_edit_state = _session_edit_state(sess)
        saved_aux = copy.deepcopy(sess.get('value_aux_overrides'))
        touched = []                            # is er al iets toegepast?

        def _roll_back(force=False):
            # Een geweigerde regel verandert niets; alleen wat al toegepast was
            # (of een uitzondering midden in een cascade) gaat terug.
            if not touched and not force:
                return
            restore_engine_state(current_engine, snapshot)
            _restore_session_edit_state(sess, saved_edit_state)
            if saved_aux is None:
                sess.pop('value_aux_overrides', None)
            else:
                sess['value_aux_overrides'] = saved_aux

        try:
            for line_type, material_number, period, new_value, aux_column in parsed:
                resp = apply_volume_change(
                    sess,
                    current_engine,
                    line_type,
                    material_number,
                    period,
                    new_value,
                    aux_column=aux_column,
                    push_undo=False,
                )
                if resp.status_code >= 400:
                    payload = resp.get_json(silent=True) or {}
                    _roll_back()
                    return jsonify({'error': f'Could not import edit: {payload.get("error", "unknown error")}. '
                                             f'Er is niets geïmporteerd.'}), resp.status_code
                touched.append(material_number)

            if parsed_aux:
                touched.append('value_aux_overrides')
                overrides = sess.setdefault('value_aux_overrides', {})
                for line_type, material_number, original, new_value in parsed_aux:
                    key = f'{line_type}||{material_number}'
                    if abs(new_value - original) < 1e-9:
                        overrides.pop(key, None)
                    else:
                        overrides[key] = {
                            'original': original,
                            'new_value': new_value,
                        }

            recalculate_value_results(current_engine, sess)
            save_sessions_to_disk()

            results_dict = {
                line_type_key: [row_payload(row) for row in rows]
                for line_type_key, rows in current_engine.results.items()
            }
            value_results_dict = {
                line_type_key: [row_payload(row) for row in rows]
                for line_type_key, rows in current_engine.value_results.items()
            }
            consolidation = [
                row_payload(row)
                for row in current_engine.value_results.get(LineType.CONSOLIDATION.value, [])
            ]

            return jsonify({
                'success': True,
                'results': results_dict,
                'value_results': value_results_dict,
                'consolidation': consolidation,
                'value_aux_overrides': sess.get('value_aux_overrides', {}),
            })
        except Exception as exc:
            import traceback
            _roll_back(force=True)              # alles of niets, ook bij een uitzondering
            return jsonify({'error': f'{exc}. Er is niets geïmporteerd.',
                            'trace': traceback.format_exc()}), 500

    @bp.route('/api/reset_edits', methods=['POST'])
    @serialized_with_rebuilds
    def reset_edits():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        current_vp = _valuation_params_dict(current_engine)
        baseline = sess.get('reset_baseline')
        baseline_is_clean = (
            isinstance(baseline, dict)
            and baseline.get('results')
            and not snapshot_has_manual_edits(baseline)
        )
        if baseline_is_clean:
            restore_engine_state(current_engine, baseline)
            engine = current_engine
            # The restored rows were calculated with the baseline's PAP. The
            # session field is what every rebuild reads (N1): without this a
            # rebuild brought back the PAP from before the reset.
            if baseline.get('purchased_and_produced') is not None:
                sess['purchased_and_produced'] = global_config.get('purchased_and_produced')
        else:
            engine = build_clean_engine_for_session(sess)
            if engine is None:
                return jsonify({'error': 'No clean reset baseline available. Recalculate this session first.'}), 400
            sess['engine'] = engine

        if getattr(engine, 'data', None) is not None:
            engine.data.valuation_params = valuation_params_from_config(current_vp) if current_vp else None
            global_config['valuation_params'] = current_vp
        sess['pending_edits'] = {}
        sess['value_aux_overrides'] = {}
        sess['undo_stack'] = []
        sess['redo_stack'] = []
        recalculate_value_results(engine, sess)
        install_clean_engine_baseline(sess, engine)
        save_sessions_to_disk()

        results_dict = {
            line_type_key: [row_payload(row) for row in rows]
            for line_type_key, rows in engine.results.items()
        }
        value_results_dict = {
            line_type_key: [row_payload(row) for row in rows]
            for line_type_key, rows in engine.value_results.items()
        }
        consolidation = [
            row_payload(row)
            for row in engine.value_results.get(LineType.CONSOLIDATION.value, [])
        ]

        resp = {
            'success': True,
            'results': results_dict,
            'value_results': value_results_dict,
            'consolidation': consolidation,
        }
        return jsonify(resp)

    return bp
