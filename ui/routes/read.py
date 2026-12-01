"""Read-only result and dashboard routes."""

import hashlib
import json
import logging
from typing import Callable

from flask import Blueprint, jsonify

from modules.inventory_quality_engine import InventoryQualityEngine
from ui import master_store, upload_check
from ui.serializers import boat_receipts_payload
from modules.models import LineType
from ui.scoping import (
    group_material_set,
    material_l07_hours_by_machine,
    resolve_active_group,
    scale_utilization,
    scope_inventory_quality,
    scope_trend,
    scoped_financials,
    scoped_marker,
)

logger = logging.getLogger(__name__)


_STORE_HASHES: dict = {}


def _content_hash(master) -> str:
    try:
        canonical = json.dumps(master, sort_keys=True, ensure_ascii=True, separators=(',', ':'),
                               default=str)
    except TypeError:
        canonical = repr(master)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def master_freshness(engine) -> dict:
    """Met welke masterdata deze berekening gemaakt is, en welke er nu is.

    Verouderd: een andere versie, of berekend zonder masterdata van de app
    terwijl die er nu wel is. Bij een gelijk versienummer telt de inhoud: een
    nieuwe import begint weer bij versie 1."""
    source = getattr(engine, '_resolved_master_source', None)
    built = getattr(source, 'version', None)
    record = master_store.get_current_master_record()
    current = record.get('version') if record else None
    if current is None:
        stale = False
    elif built is None or built != current:
        stale = True
    else:
        key = (record.get('version'), record.get('imported_at'), record.get('edited_at'))
        if key not in _STORE_HASHES:
            _STORE_HASHES.clear()
            _STORE_HASHES[key] = _content_hash(record.get('master'))
        built_hash = getattr(engine, '_master_content_hash', None)
        if built_hash is None:
            master = getattr(source, 'master_data', None)
            built_hash = _content_hash(master) if master is not None else None
            try:
                engine._master_content_hash = built_hash
            except AttributeError:
                pass
        stale = built_hash is not None and built_hash != _STORE_HASHES[key]
    return {'built': built, 'current': current, 'stale': stale}


def create_read_blueprint(
    get_active: Callable[[], tuple],
    row_payload: Callable[[object], dict],
    moq_warnings_payload: Callable[[object], dict],
) -> Blueprint:
    bp = Blueprint('read', __name__)

    @bp.route('/api/master_freshness')
    def get_master_freshness():
        """Licht: alleen of de open instantie bij de huidige masterdata hoort
        (de pagina vraagt het als het venster weer de aandacht krijgt)."""
        _sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400
        return jsonify(master_freshness(current_engine))

    @bp.route('/api/results')
    def get_results():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        results = {
            lt: [row_payload(row) for row in rows]
            for lt, rows in current_engine.results.items()
        }

        baseline = sess.get('reset_baseline') if sess else None
        baseline_results = None
        if baseline and baseline.get('results'):
            baseline_results = {
                lt: [
                    {
                        'material_number': row.get('material_number', ''),
                        'aux_column': row.get('aux_column', ''),
                        'values': row.get('values', {}),
                    }
                    for row in rows
                ]
                for lt, rows in baseline['results'].items()
            }

        response = {'periods': current_engine.data.periods, 'results': results}
        # Na een wijziging in de masterdata rekent een andere instantie verder
        # met haar vorige berekening tot iemand Calculate klikt; de pagina zegt
        # dat dan, in plaats van oude cijfers als actueel te tonen.
        response['master_freshness'] = master_freshness(current_engine)
        if baseline_results:
            response['baseline_results'] = baseline_results
        response.update(moq_warnings_payload(current_engine))
        # Bootmaanden: daar ligt de inkoopontvangst vast (botenplanning).
        response.update(boat_receipts_payload(current_engine))
        # What the planner saw and approved in the check of the upload is not
        # shown again (ui/upload_check.py, acknowledged_at_upload): after the
        # upload the planner starts from a clean slate. Anything else, such as
        # a finding after other master data, still is.
        seen = upload_check.acknowledged_of(sess)
        # Master-consistency: transactionele verwijzingen naar materialen
        # zonder (actief) masterrecord — de juni-2026-fout-klasse.
        response['master_consistency'] = [
            w for w in (getattr(current_engine.data, 'master_consistency_warnings', None) or [])
            if (w.get('material'), w.get('issue')) not in seen['master_consistency']]
        # Load warnings: sheets and cells for which the loader fell back to a
        # default. These used to reach the console only.
        response['load_warnings'] = [
            w for w in (getattr(current_engine.data, 'load_warnings', None) or [])
            if (w.get('source'), w.get('message')) not in seen['load_warnings']]
        # What the forecast reader took in (sheet, column, months, volumes).
        response['forecast_summary'] = getattr(current_engine.data, 'forecast_summary', None)
        return jsonify(response)

    @bp.route('/api/value_results')
    def get_value_results():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        if not current_engine.value_results:
            return jsonify({'error': 'No value planning results available'}), 400

        results = {
            lt: [row_payload(row) for row in rows]
            for lt, rows in current_engine.value_results.items()
        }
        consolidation = [
            row_payload(row)
            for row in current_engine.value_results.get(LineType.CONSOLIDATION.value, [])
        ]

        baseline = sess.get('reset_baseline') if sess else None
        baseline_value_results = None
        if baseline and baseline.get('value_results'):
            baseline_value_results = {
                lt: [
                    {
                        'material_number': row.get('material_number', ''),
                        'aux_column': row.get('aux_column', ''),
                        'values': row.get('values', {}),
                    }
                    for row in rows
                ]
                for lt, rows in baseline['value_results'].items()
            }

        response = {
            'periods': current_engine.data.periods,
            'results': results,
            'consolidation': consolidation,
        }
        if baseline_value_results:
            response['baseline_value_results'] = baseline_value_results

        # Material groups (view scoping): add the honest scoped P&L block
        # next to the untouched full payload. No group active → no extra
        # keys, byte-identical response.
        group = resolve_active_group(sess)
        if group is not None:
            mats, _ = group_material_set(group, current_engine.data)
            response['scoped_consolidation'] = scoped_financials(
                current_engine, mats, current_engine.data.periods)
            response['scoped'] = scoped_marker(group, current_engine.data)
        return jsonify(response)

    @bp.route('/api/dashboard')
    def get_dashboard():
        sess, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        periods = current_engine.data.periods
        materials_count = len(current_engine.data.materials)

        util_rows = current_engine.results.get(LineType.UTILIZATION_RATE.value, [])
        all_util_vals = [value * 100 for row in util_rows for value in row.values.values() if value is not None]
        avg_utilization = round(sum(all_util_vals) / len(all_util_vals), 1) if all_util_vals else 0.0

        fte_rows = current_engine.results.get(LineType.FTE_REQUIREMENTS.value, [])
        latest_period = periods[-1] if periods else None
        total_fte = round(
            sum(row.values.get(latest_period, 0.0) for row in fte_rows), 2
        ) if latest_period else 0.0

        utilization_by_machine = [
            {
                'machine': row.material_name,
                'group': row.aux_column or '',
                'values': {period: round(value * 100, 1) for period, value in row.values.items()},
            }
            for row in util_rows
        ]

        fte_by_group = [
            {
                'group': row.material_name,
                'values': {period: round(value, 2) for period, value in row.values.items()},
            }
            for row in fte_rows
        ]

        financials = {}
        for row in current_engine.value_results.get(LineType.CONSOLIDATION.value, []):
            key = row.material_number.replace('ZZZZZZ_', '')
            decimals = 6 if key == 'ROCE' else 0
            financials[key] = {period: round(value, decimals) for period, value in row.values.items()}

        if 'INVENTORY VALUE' in financials:
            inv_starting = sum(
                r.starting_stock
                for r in current_engine.value_results.get(LineType.INVENTORY.value, [])
            )
            financials['INVENTORY VALUE']['Starting stock'] = round(inv_starting, 0)

        inventory_quality: list = []
        top_10_overstocks: list = []
        total_overstock = 0.0
        try:
            current_engine._iq_cache = InventoryQualityEngine(
                current_engine.data,
                current_engine.results,
                current_engine.value_results,
            ).calculate()
            iq_result = current_engine._iq_cache or {}
            inventory_quality = iq_result.get('per_material', [])
            top_10_overstocks = iq_result.get('top_10_overstocks', [])
            total_overstock = iq_result.get('total_overstock', 0.0)
        except Exception:
            logger.exception("InventoryQualityEngine failed; dashboard will show empty quality data")

        # Eerst optellen, dan één keer afronden: na elke optelling afronden
        # liet duizend bijdragen van 0,04 op 0 uitkomen in plaats van 40.
        def _trend(line_type):
            totals = {period: 0.0 for period in periods}
            for row in current_engine.results.get(line_type, []):
                for period in periods:
                    totals[period] += row.values.get(period, 0.0) or 0.0
            return {period: round(value, 1) for period, value in totals.items()}

        demand_trend = _trend(LineType.TOTAL_DEMAND.value)
        inventory_trend = _trend(LineType.INVENTORY.value)
        target_trend = _trend(LineType.MIN_TARGET_STOCK.value)

        payload = {
            'periods': periods,
            'kpis': {
                'materials': materials_count,
                'avg_utilization': avg_utilization,
                'total_fte': total_fte,
                'total_overstock': total_overstock,
            },
            'utilization_by_machine': utilization_by_machine,
            'fte_by_group': fte_by_group,
            'financials': financials,
            'inventory_quality': inventory_quality,
            'top_10_overstocks': top_10_overstocks,
            'demand_trend': demand_trend,
            'inventory_trend': inventory_trend,
            'target_trend': target_trend,
        }

        # Material groups (view scoping, Fase materiaalgroepen): with an
        # active group the per-material aggregates are re-summed over the
        # group; machine utilization becomes the group's SHARE (ratio of
        # material-L07 hours); fixed-cost/derived financials are replaced by
        # the honest scoped block. Without an active group the code above is
        # untouched and the payload stays byte-identical (golden parity).
        group = resolve_active_group(sess)
        if group is not None:
            data = current_engine.data
            mats, _missing = group_material_set(group, data)
            results = current_engine.results
            payload['demand_trend'] = scope_trend(
                results.get(LineType.TOTAL_DEMAND.value, []), mats, periods)
            payload['inventory_trend'] = scope_trend(
                results.get(LineType.INVENTORY.value, []), mats, periods)
            payload['target_trend'] = scope_trend(
                results.get(LineType.MIN_TARGET_STOCK.value, []), mats, periods)

            scoped_iq, scoped_top10, scoped_overstock = scope_inventory_quality(
                inventory_quality, mats)
            payload['inventory_quality'] = scoped_iq
            payload['top_10_overstocks'] = scoped_top10

            payload['financials'] = scoped_financials(current_engine, mats, periods)

            l07_rows = results.get(LineType.CAPACITY_UTILIZATION.value, [])
            full_hours = material_l07_hours_by_machine(l07_rows, None, periods)
            group_hours = material_l07_hours_by_machine(l07_rows, mats, periods)
            scoped_util = []
            scoped_util_vals = []
            for entry in utilization_by_machine:
                mc_code = entry['machine']
                scaled = scale_utilization(
                    entry['values'],
                    group_hours.get(mc_code, {}),
                    full_hours.get(mc_code, {}),
                )
                scoped_util.append({**entry, 'values': scaled})
                scoped_util_vals.extend(v for v in scaled.values() if v is not None)
            payload['utilization_by_machine'] = scoped_util

            payload['kpis'] = {
                'materials': len(mats),
                'avg_utilization': round(
                    sum(scoped_util_vals) / len(scoped_util_vals), 1
                ) if scoped_util_vals else 0.0,
                'total_fte': total_fte,  # niet toerekenbaar; frontend toont "—"
                'total_overstock': scoped_overstock,
            }
            payload['scoped'] = scoped_marker(group, data)
        return jsonify(payload)

    @bp.route('/api/capacity')
    def get_capacity():
        _, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        utilization = []
        for row in current_engine.results.get(LineType.UTILIZATION_RATE.value, []):
            utilization.append({
                'machine': row.material_name,
                'group': row.product_family or '',
                'values': {period: round(value * 100, 1) for period, value in row.values.items()}
            })

        return jsonify({
            'periods': current_engine.data.periods,
            'utilization': utilization
        })

    @bp.route('/api/inventory')
    def get_inventory():
        _, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        inv_rows = current_engine.results.get(LineType.INVENTORY.value, [])
        tgt_rows = current_engine.results.get(LineType.MIN_TARGET_STOCK.value, [])

        target_lookup = {row.material_number: row.values for row in tgt_rows}
        periods = current_engine.data.periods

        data = []
        ok, low, high = 0, 0, 0

        for row in inv_rows:
            target = target_lookup.get(row.material_number, {})
            avg_inv = sum(row.values.get(period, 0) for period in periods) / len(periods) if periods else 0
            avg_tgt = sum(target.get(period, 0) for period in periods) / len(periods) if target and periods else 0

            status = 'OK'
            if avg_inv <= 0:
                status = 'LOW'
                low += 1
            elif avg_tgt > 0:
                if avg_inv < avg_tgt * 0.5:
                    status = 'LOW'
                    low += 1
                elif avg_inv > avg_tgt * 2:
                    status = 'HIGH'
                    high += 1
                else:
                    ok += 1
            else:
                ok += 1

            data.append({
                'material_number': row.material_number,
                'material_name': row.material_name,
                'status': status,
                'values': row.values
            })

        return jsonify({
            'periods': current_engine.data.periods,
            'summary': {'healthy': ok, 'low': low, 'high': high},
            'data': data
        })

    @bp.route('/api/inventory_quality')
    def get_inventory_quality():
        _, current_engine = get_active()
        if current_engine is None:
            return jsonify({'error': 'No calculations run'}), 400

        engine = InventoryQualityEngine(
            current_engine.data,
            current_engine.results,
            current_engine.value_results,
        )
        return jsonify(engine.calculate())

    return bp
