"""Capacity & FTE workbench routes (F2-CF).

Read side (`GET /api/fte`) serves the workbench result the engine already
computed as part of the normal cascade — no recalculation on a page view.

Write side is deliberately narrow: the only thing this blueprint mutates is
which machine COMBINATIONS are active. Everything else the workbench shows is
either master data (edited through /api/master_data) or a planning cell
(edited through the existing edit cascade), so there is exactly one owner per
number.

The comparison endpoint runs the FTE engine repeatedly over the SAME planning
results with different combination sets. That is what makes the variants
comparable: only the staffing assumption differs.
"""

from typing import Callable

from flask import Blueprint, jsonify, request

from modules.fte_engine import FteEngine
from modules.numeric import finite_float
from ui import master_store
from ui.workbench_state import SITE_MISMATCH, current_result, master_version, site_mismatch

_NO_ENGINE = 'Nog geen berekening uitgevoerd.'


def _combination_catalog(engine) -> list:
    """Catalogus voor de UI, geïdentificeerd op de DICT-SLEUTEL.

    De motor zoekt combinaties op met hun sleutel (FteEngine.__init__ filtert
    `combos.items()`), dus de checkbox moet diezelfde sleutel terugsturen. Het
    veld combination_id gebruiken ging mis zodra sleutel en veld uiteenliepen:
    twee rijen kregen hetzelfde vinkje en de motor activeerde de verkeerde
    combinatie — met een 200 en zonder waarschuwing. Hydratie dwingt inmiddels
    af dat ze gelijk zijn; hier houden we het sluitend voor het geval dat een
    oudere store nog iets anders bevat.
    """
    combos = getattr(getattr(engine, 'data', None), 'machine_combinations', None) or {}
    return [{
        'combination_id': key,
        'name': combo.name or key,
        'machine_codes': list(combo.machine_codes),
        'operators': combo.operators,
        'throughput_factor': combo.throughput_factor,
        'throughput_factor_by_machine': dict(combo.throughput_factor_by_machine),
        'function_group': combo.function_group,
        'is_active': combo.is_active,
    } for key, combo in sorted(combos.items())]


def create_fte_blueprint(
    get_active: Callable[[], tuple],
    save_sessions_to_disk: Callable[[], None],
) -> Blueprint:
    bp = Blueprint('fte', __name__)

    @bp.route('/api/fte', methods=['GET'])
    def get_fte():
        sess, engine = get_active()
        if engine is None:
            return jsonify({'error': _NO_ENGINE}), 400
        mismatch = site_mismatch(engine)
        if mismatch:
            return jsonify({'error': SITE_MISMATCH.format(**mismatch), **mismatch}), 409
        result = current_result(engine)
        if result is None:
            return jsonify({'error': 'De FTE-werkbank is niet beschikbaar voor deze sessie.'}), 400
        return jsonify({
            'success': True,
            'fte': result.to_dict(),
            'combinations': _combination_catalog(engine),
            'active_combinations': list((sess or {}).get('active_combinations') or []),
            'norm_overrides': dict((sess or {}).get('fte_norm_overrides') or {}),
            'master_version': master_version(engine),
        })

    @bp.route('/api/fte/norm_overrides', methods=['POST'])
    def set_norm_overrides():
        """Wat-als op de bemensingsnormen: rekent DIRECT mee, raakt de
        masterdata niet.

        Sessiestate naast active_combinations: dezelfde zes sync-/rebuild-
        punten, dezelfde reset- en scenario-semantiek. De werkbank stuurt de
        VOLLEDIGE set overrides (leeg = alles terugzetten); de regels dragen
        bron 'wat-als' zodat een experiment nooit voor een vastgelegde norm
        kan doorgaan. Vastleggen gebeurt daarna expliciet via de masterdata-
        PATCH (opslaan) of via een scenario.
        """
        sess, engine = get_active()
        if engine is None:
            return jsonify({'error': _NO_ENGINE}), 400
        mismatch = site_mismatch(engine)
        if mismatch:
            return jsonify({'error': SITE_MISMATCH.format(**mismatch), **mismatch}), 409
        body = request.get_json(silent=True) or {}
        raw = body.get('overrides')
        if not isinstance(raw, dict):
            return jsonify({'error': 'Verwacht een object "overrides".'}), 400
        # De norm die de motor ZONDER wat-als gebruikt: de masterdata waarmee
        # deze engine rekent. Daarmee bepaalt de server zelf wat een wat-als
        # 'was' en of ze nog iets verandert; de pagina kan na een opslag of
        # een verloren antwoord een verouderde basis hebben.
        master_norms = getattr(getattr(engine, 'data', None), 'staffing_norms', None) or {}
        overrides = {}
        for code, spec in raw.items():
            if not isinstance(spec, dict):
                return jsonify({'error': f'Override "{code}" is geen object.'}), 400
            operators = finite_float(spec.get('operators_per_hour'))
            if operators is None:
                return jsonify({'error': f'Override "{code}": operators per uur moet een getal zijn.'}), 400
            if operators < 0:
                return jsonify({'error': f'Override "{code}": operators per uur kan niet negatief zijn.'}), 400
            scope = str(spec.get('scope') or 'group')
            if scope not in ('group', 'machine'):
                return jsonify({'error': f'Override "{code}": onbekend bereik "{scope}".'}), 400
            entry = {'operators_per_hour': operators, 'scope': scope}
            # 'was' is weergave-metadata (oud -> nieuw in het paneel). De motor
            # negeert het. Staat de norm in de masterdata, dan is dat de basis:
            # een wat-als gelijk aan de masterdata verandert niets en vervalt.
            # Zonder masterdata-norm geldt wat de pagina meestuurt; ongeldig =
            # gewoon weglaten, geen 400.
            master = master_norms.get(str(code))
            # Alleen een masterdata-norm met hetzelfde bereik is de basis: een
            # machine-wat-als is niet gelijk aan een groepsnorm met die code.
            if master is not None and str(getattr(master, 'scope', '') or 'group') != scope:
                master = None
            base = finite_float(getattr(master, 'operators_per_hour', None)) if master is not None else None
            if base is None:
                base = finite_float(spec.get('was'))
            if base is not None:
                if abs(operators - base) < 1e-9:
                    continue
                entry['was'] = base
            overrides[str(code)] = entry

        engine.recalculate_fte(norm_overrides=overrides)
        sess['fte_norm_overrides'] = dict(overrides)
        save_sessions_to_disk()
        return jsonify({
            'success': True,
            'fte': engine.fte_results.to_dict(),
            'norm_overrides': dict(overrides),
            'active_combinations': list((sess or {}).get('active_combinations') or []),
            'warnings': engine.fte_results.warnings,
            'master_version': master_version(engine),
        })

    @bp.route('/api/fte/combinations', methods=['POST'])
    def set_combinations():
        """Turn machine combinations on/off for this session and recalculate.

        Session state, not master data: which combinations are ON is a
        what-if, the combinations themselves are master data.
        """
        sess, engine = get_active()
        if engine is None:
            return jsonify({'error': _NO_ENGINE}), 400
        mismatch = site_mismatch(engine)
        if mismatch:
            return jsonify({'error': SITE_MISMATCH.format(**mismatch), **mismatch}), 409
        body = request.get_json(silent=True) or {}
        requested = body.get('active_combinations')
        if not isinstance(requested, list):
            return jsonify({'error': 'Verwacht een lijst "active_combinations".'}), 400
        known = {c['combination_id'] for c in _combination_catalog(engine)}
        unknown = [str(c) for c in requested if str(c) not in known]
        if unknown:
            return jsonify({'error': 'Onbekende combinatie(s): ' + ', '.join(unknown)}), 400

        engine.recalculate_fte([str(c) for c in requested])
        # De motor kan een combinatie weigeren (twee combinaties die dezelfde
        # machine claimen). Antwoorden met de GEVRAAGDE lijst liet het vinkje
        # aan staan voor iets wat niet meerekent, en zette dat ook zo in de
        # sessie — dan zeggen vinkje, sessie en motor drie verschillende
        # dingen. Neem daarom over wat de motor daadwerkelijk heeft toegepast.
        applied = list(engine.fte_results.active_combinations)
        sess['active_combinations'] = applied
        save_sessions_to_disk()
        return jsonify({
            'success': True,
            'fte': engine.fte_results.to_dict(),
            'active_combinations': applied,
            'warnings': engine.fte_results.warnings,
            'master_version': master_version(engine),
        })

    @bp.route('/api/fte/refresh', methods=['POST'])
    def refresh_master():
        """Re-read the F2-CF master datasets into the live engine.

        The workbench edits its norms through the normal master-data PATCH
        (one owner per number), but a running engine holds the datasets it was
        built with. Without this the workbench would keep showing yesterday's
        staffing until the next full recalculation. This is a read-through of
        the store, not new session state: a rebuild re-hydrates from the same
        source, so nothing can drift.
        """
        from modules.master_data import hydrate_fte_datasets

        sess, engine = get_active()
        if engine is None or getattr(engine, 'data', None) is None:
            return jsonify({'error': _NO_ENGINE}), 400
        mismatch = site_mismatch(engine)
        if mismatch:
            return jsonify({'error': SITE_MISMATCH.format(**mismatch), **mismatch}), 409
        record = master_store.get_current_master_record()
        if record is None:
            return jsonify({'error': 'Geen masterdata in de app.'}), 400
        hydrate_fte_datasets(engine.data, record.get('master') or {},
                             store_version=record.get('version'))
        engine.recalculate_fte()
        return jsonify({
            'success': True,
            'fte': engine.fte_results.to_dict(),
            'combinations': _combination_catalog(engine),
            'active_combinations': list((sess or {}).get('active_combinations') or []),
            'master_version': record.get('version'),
        })

    @bp.route('/api/fte/compare', methods=['POST'])
    def compare():
        """Run several combination sets over the same planning results.

        Body: {"variants": [{"label": "...", "active_combinations": [...]}, ...]}
        The session's own set is prepended as the baseline when absent, so the
        comparison always has something to be measured against.
        """
        sess, engine = get_active()
        if engine is None:
            return jsonify({'error': _NO_ENGINE}), 400
        mismatch = site_mismatch(engine)
        if mismatch:
            return jsonify({'error': SITE_MISMATCH.format(**mismatch), **mismatch}), 409
        body = request.get_json(silent=True) or {}
        variants = body.get('variants')
        if not isinstance(variants, list) or not variants:
            return jsonify({'error': 'Verwacht een niet-lege lijst "variants".'}), 400
        known = {c['combination_id'] for c in _combination_catalog(engine)}

        current = sorted((sess or {}).get('active_combinations') or [])
        prepared = []
        for index, variant in enumerate(variants):
            if not isinstance(variant, dict):
                return jsonify({'error': f'Variant {index + 1} is geen object.'}), 400
            combos = variant.get('active_combinations') or []
            if not isinstance(combos, list):
                return jsonify({'error': f'Variant {index + 1}: "active_combinations" moet een lijst zijn.'}), 400
            unknown = [str(c) for c in combos if str(c) not in known]
            if unknown:
                return jsonify({'error': f'Variant {index + 1}: onbekende combinatie(s) '
                                         + ', '.join(unknown)}), 400
            prepared.append({
                'label': str(variant.get('label') or f'Variant {index + 1}'),
                'active_combinations': [str(c) for c in combos],
            })
        if not any(sorted(v['active_combinations']) == current for v in prepared):
            prepared.insert(0, {'label': 'Huidige instelling',
                                'active_combinations': list(current)})

        rows = []
        for variant in prepared:
            # De wat-als-normen van de sessie gelden voor ALLE varianten:
            # alleen de combinatieset verschilt, anders vergelijkt de tabel
            # appels met peren.
            result = FteEngine(engine.data, engine.results,
                               active_combinations=variant['active_combinations'],
                               value_results=engine.value_results,
                               staffing_norm_overrides=getattr(engine, 'fte_norm_overrides', None)).calculate()
            rows.append({
                'label': variant['label'],
                'active_combinations': variant['active_combinations'],
                'summary': result.summary(),
                'warnings': result.warnings,
            })
        baseline = rows[0]['summary']
        for row in rows[1:]:
            row['delta'] = {
                key: (row['summary'][key] - baseline[key])
                for key, value in baseline.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
                and isinstance(row['summary'].get(key), (int, float))
            }
        return jsonify({'success': True, 'variants': rows,
                        'periods': engine.fte_results.periods
                        if getattr(engine, 'fte_results', None) else []})

    return bp
