"""Flask routes for dynamic products (Fase 3 — per-session product overlay).

Every mutation is a STRUCTURAL change (the BOM topology shifts), so add/edit/
delete rebuilds the engine via the same flow as a structural config change
(build clean engine → install baseline → replay pending edits).
"""

import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Callable, Optional

from flask import Blueprint, current_app, jsonify, request, send_file

from ui.serializers import row_payload
from modules import product_writeback
from modules.extract_writer import NA_TEXTS
from modules.forecast_adjustments import ADJUSTMENTS_KEY
from modules.product_overlay import normalize_material_number, validate_added_product
from ui.locks import engine_rebuild_lock

_ERR_NO_SESSION = 'Geen actieve sessie'
_ERR_NO_ENGINE = 'Geen actieve berekening — voer eerst een berekening uit.'
_ERR_OTHER_SESSION = ('Intussen is een andere instantie geopend. Er is niets geschreven; '
                      'open de voorvertoning opnieuw.')

# Bevestigingen van het schrijven naar de bronbestanden die binnen zijn en nog
# op de vergrendeling wachten of lopen, per vingerafdruk. De navraag na een
# verloren antwoord wacht erop: wie het eerst door de vergrendeling mag, ligt
# niet vast, dus anders kon ze 'niets geschreven' zeggen vlak voordat het
# gebeurde (zie write_back_outcome).
_CONFIRMATIONS: dict = {}
_CONFIRMATIONS_CHANGED = threading.Condition()
_OUTCOME_WAIT_SECONDS = 900

# Wat een ander verzoek aan een sessie wijzigt terwijl het doorvoeren loopt, en
# dat het doorvoeren zelf nooit raakt: blijft staan als het doorvoeren de sessie
# terugzet.
_KEPT_ON_ROLLBACK = ('custom_name', 'comments', 'material_groups', 'active_material_group')


def _unreadable_number(number: str) -> str:
    # Een nummer als 'NA' of 'null' leest pandas als lege cel: in het
    # masterwerkboek (exporteren en weer inlezen) of een bronbestand zou het
    # product zijn nummer kwijtraken.
    return (f"Het materiaalnummer '{number}' wordt bij het inlezen van een Excel-bestand als "
            f"lege cel gelezen; geef het product een ander nummer.")


def _current_products(sess, engine) -> list:
    """The session's added products; live engine overrides are the fallback
    (same authority rule as get_session_config_overrides)."""
    ap = sess.get('added_products')
    if ap is None and engine is not None:
        ap = (getattr(engine, 'config_overrides', None) or {}).get('added_products')
    return list(ap or [])


def prune_material_state(sess: dict, material_number: str) -> None:
    """Drop all per-material edit state for a removed product (TP3-05).

    pending_edits keys are 'lt||mat||aux||period' (aux can reference the
    material on L02 rows of other materials); value_aux_overrides keys are
    'lt||mat'. Undo/redo stacks are cleared entirely: their entries point at
    rows whose identity changes with the BOM topology.
    """
    mn = str(material_number)
    pending = sess.get('pending_edits') or {}
    sess['pending_edits'] = {
        key: edit for key, edit in pending.items()
        if mn not in key.split('||')[1:3]
    }
    aux_overrides = sess.get('value_aux_overrides') or {}
    sess['value_aux_overrides'] = {
        key: val for key, val in aux_overrides.items()
        if not (len(key.split('||')) > 1 and key.split('||')[1] == mn)
    }
    (sess.get('inventory_overrides') or {}).pop(mn, None)
    for per_lt in (sess.get('capacity_overrides') or {}).values():
        if isinstance(per_lt, dict):
            per_lt.pop(mn, None)
    # Material groups referencing the removed product would silently filter
    # on a ghost; drop the member (the group itself stays).
    from ui.routes.material_groups import prune_material_from_groups
    prune_material_from_groups(sess, mn)
    sess['undo_stack'] = []
    sess['redo_stack'] = []


def create_products_blueprint(
    get_active: Callable[[], tuple],
    global_config: dict,
    save_global_config: Callable[[], None],
    save_sessions_to_disk: Callable[[], None],
    build_clean_engine_for_session: Callable[[dict], object],
    install_clean_engine_baseline: Callable[..., None],
    replay_pending_edits: Callable[[dict, object], None],
    moq_warnings_payload: Callable[[object], dict],
    value_results_payload: Callable[[object], dict],
    upload_dir: Optional[Callable[[], object]] = None,
    get_session_config_overrides: Optional[Callable[[dict], dict]] = None,
    build_candidate_engine: Optional[Callable[..., object]] = None,
    sessions_lock=None,
) -> Blueprint:
    """``sessions_lock`` is het slot waaronder de app de sessies bewaart: het
    doorvoeren van het schrijven naar de bronbestanden houdt het vast tot de
    instantie omgezet of teruggezet is."""
    bp = Blueprint('products', __name__)

    def _persisting():
        return sessions_lock if sessions_lock is not None else contextlib.nullcontext()

    def _rebuild_and_payload(sess):
        """Structural rebuild (config.py flow) + full refresh payload.

        Returns (engine, payload) on success or (None, (response, status))
        on failure — the caller rolls the product list back in that case.
        """
        try:
            rebuilt = build_clean_engine_for_session(sess)
        except ValueError as exc:
            # apply_product_overlay rejected the overlay (e.g. a BOM cycle
            # only detectable against fresh workbook data).
            return None, (jsonify({'error': str(exc)}), 400)
        if rebuilt is None:
            return None, (jsonify({
                'error': 'Kon de sessie niet herberekenen. '
                         'Voer eerst een berekening uit.'}), 400)
        install_clean_engine_baseline(sess, rebuilt, clear_machine_overrides=False)
        with current_app.app_context():
            replay_pending_edits(sess, rebuilt)
        sess['engine'] = rebuilt
        payload = {
            'success': True,
            'added_products': _current_products(sess, rebuilt),
            'periods': list(getattr(rebuilt.data, 'periods', []) or []),
            'results': {
                lt: [row_payload(row) for row in rows]
                for lt, rows in (getattr(rebuilt, 'results', {}) or {}).items()
            },
        }
        payload.update(moq_warnings_payload(rebuilt))
        payload.update(value_results_payload(rebuilt))
        return rebuilt, payload

    def _set_products(sess, products: list) -> None:
        sess['added_products'] = products
        engine = sess.get('engine')
        if engine is not None and getattr(engine, 'config_overrides', None) is not None:
            engine.config_overrides['added_products'] = products
        global_config['added_products'] = list(products)

    @bp.route('/api/products/added', methods=['GET'])
    def list_added_products():
        sess, engine = get_active()
        if sess is None:
            return jsonify({'error': _ERR_NO_SESSION}), 400
        if engine is None or getattr(engine, 'data', None) is None:
            return jsonify({'error': _ERR_NO_ENGINE}), 400
        added = _current_products(sess, engine)
        added_numbers = {str(p.get('material_number')) for p in added}
        return jsonify({
            'added_products': added,
            'machines': sorted(engine.data.machines.keys()),
            # Include the already-added products too: a new product must be
            # able to reference an earlier one as a BOM component/parent.
            # validate_added_product allows other_added references and rejects
            # only self-links, so the datalist should offer them (marked so
            # they are recognizable). Excluding them made an added material
            # invisible when building the next product on top of it.
            'materials': [
                {'number': mn,
                 'name': (f'{mat.name} (toegevoegd)' if mn in added_numbers
                          else mat.name),
                 'added': mn in added_numbers}
                for mn, mat in sorted(engine.data.materials.items())
            ],
            'periods': list(engine.data.periods or []),
        })

    @bp.route('/api/products/added', methods=['POST'])
    def upsert_added_product():
        sess, engine = get_active()
        if sess is None:
            return jsonify({'error': _ERR_NO_SESSION}), 400
        if engine is None or getattr(engine, 'data', None) is None:
            return jsonify({'error': _ERR_NO_ENGINE}), 400

        product = request.get_json(force=True, silent=True) or {}
        # Serialize against every other full-rebuild path: a concurrent
        # calculate/product mutation would race on sess['engine'] and the
        # baseline/override stores.
        with engine_rebuild_lock:
            old_products = _current_products(sess, engine)
            old_numbers = {str(p.get('material_number')) for p in old_products}
            mn = normalize_material_number(product.get('material_number'))
            if mn and mn in NA_TEXTS:
                return jsonify({'error': _unreadable_number(mn)}), 400
            try:
                sanitized = validate_added_product(
                    product,
                    engine.data,
                    other_added=[p for p in old_products
                                 if str(p.get('material_number')) != mn],
                    # The live engine's data already contains the current
                    # overlay; an edit of an existing added product is not a
                    # collision.
                    allow_numbers=old_numbers,
                    # Dezelfde regel als bij elke herberekening: een nummer dat
                    # alleen de masterdata kent, onder dezelfde naam, is dit
                    # product (bv. vanuit een andere instantie naar de
                    # bronbestanden geschreven). Zonder dit hing de uitkomst
                    # ervan af of de planning in het geheugen ouder was dan de
                    # laatste wijziging van de masterdata.
                    master_only_ok=True,
                    # De data van de draaiende instantie bevat de overlay al: de
                    # stuklijstregels van de toegevoegde producten staan erin,
                    # niet in de bestanden.
                    overlay_numbers=old_numbers,
                )
            except ValueError as exc:
                return jsonify({'error': str(exc)}), 400

            new_products = [p for p in old_products
                            if str(p.get('material_number')) != mn]
            new_products.append(sanitized)
            _set_products(sess, new_products)

            rebuilt, payload = _rebuild_and_payload(sess)
            if rebuilt is None:
                _set_products(sess, old_products)  # rollback: rebuild refused
                return payload
            save_global_config()
            save_sessions_to_disk()
        return jsonify(payload)

    @bp.route('/api/products/added/<material_number>', methods=['DELETE'])
    def delete_added_product(material_number):
        sess, engine = get_active()
        if sess is None:
            return jsonify({'error': _ERR_NO_SESSION}), 400
        if engine is None or getattr(engine, 'data', None) is None:
            return jsonify({'error': _ERR_NO_ENGINE}), 400

        mn = normalize_material_number(material_number)
        with engine_rebuild_lock:
            old_products = _current_products(sess, engine)
            new_products = [p for p in old_products
                            if str(p.get('material_number')) != mn]
            if len(new_products) == len(old_products):
                return jsonify({'error': f'Product {mn} is niet gevonden.'}), 404

            prune_material_state(sess, mn)
            _set_products(sess, new_products)

            rebuilt, payload = _rebuild_and_payload(sess)
            if rebuilt is None:
                _set_products(sess, old_products)  # rollback: rebuild refused
                return payload
            save_global_config()
            save_sessions_to_disk()
        return jsonify(payload)

    # -- Toegevoegde producten naar de bronbestanden schrijven -----------------
    # docs/producten-naar-bronbestanden.md. De vier bestanden van de instantie
    # worden nooit gewijzigd: er komt een nieuwe set naast, en de instantie
    # leest voortaan die. Voorvertoning en bevestiging doen hetzelfde werk; de
    # bevestiging voert het alleen door als wat de planner zag nog klopt.

    def _files_of(sess) -> Optional[dict]:
        files = sess.get('extract_files') or {}
        if all(files.get(key) for key in product_writeback.FILE_KEYS):
            return files
        return None

    def _sha256(path) -> str:
        digest = hashlib.sha256()
        with open(str(path), 'rb') as handle:
            for block in iter(lambda: handle.read(1 << 20), b''):
                digest.update(block)
        return digest.hexdigest()

    def _open_warnings(sess, engine, folders) -> list:
        """Meldingen van deze planning die de planner nog niet gezien heeft. De
        map van de bestanden staat in sommige meldingen; die telt niet mee."""
        def plain(text):
            for folder in folders:
                text = str(text).replace(str(folder), '')
            return text
        acknowledged = ((sess.get('metadata') or {}).get('acknowledged') or {})
        seen = {(source, plain(message))
                for source, message in acknowledged.get('load_warnings') or []}
        return [f"{w.get('source')}: {plain(w.get('message'))}"
                for w in (getattr(engine.data, 'load_warnings', None) or [])
                if (w.get('source'), plain(w.get('message'))) not in seen]

    def _copied(value):
        try:
            return copy.deepcopy(value)
        except Exception:
            return value          # iets dat niet te kopiëren is, wordt ook niet beschreven

    def _has_edits(sess) -> bool:
        return bool(sess.get('pending_edits') or sess.get('machine_overrides')
                    or sess.get('value_aux_overrides'))

    def _replayed_differences(sess, reference, candidate, products) -> list:
        """De bewerkingen van de planner op beide planningen, elk op een kopie van
        de sessie (het naspelen schrijft in de sessie): ook daarna moet het plan
        hetzelfde zijn, en elke bewerking moet op beide een plaats vinden."""
        skipped = []
        for built in (reference, candidate):
            shadow = {key: _copied(value) for key, value in sess.items() if key != 'engine'}
            shadow['engine'] = built
            skipped.append(sorted(replay_pending_edits(shadow, built) or []))
        found = product_writeback.plan_differences(reference, candidate, products)
        if skipped[0] != skipped[1]:
            found.insert(0, 'niet elke bewerking van de planner valt na het schrijven op '
                            'dezelfde plaats')
        return found

    def _write_back(sess, engine, approved: Optional[str]):
        """Voorvertoning (approved is None) of bevestiging. Geeft (payload, status)."""
        from ui import master_mirror, master_store
        from ui.routes.master_data import (
            _VERSION_CONFLICT_ERROR,
            _save_with_version_check,
            _validate_master,
        )

        if upload_dir is None or get_session_config_overrides is None or build_candidate_engine is None:
            return {'error': 'Schrijven naar de bronbestanden is hier niet beschikbaar.'}, 400
        try:
            products = [validate_added_product(p) for p in _current_products(sess, engine)]
        except ValueError as exc:
            return {'error': str(exc)}, 400
        if not products:
            return {'error': 'Deze instantie heeft geen toegevoegde producten.'}, 400
        unreadable = [p['material_number'] for p in products if p['material_number'] in NA_TEXTS]
        if unreadable:
            return {'error': _unreadable_number(unreadable[0]) + ' Er is niets geschreven.'}, 400
        files = _files_of(sess)
        if files is None:
            return {'error': 'Deze instantie is uit één werkboek gemaakt. Schrijven naar de '
                             'bronbestanden kan alleen bij een instantie uit de vier '
                             'maandbestanden (BOM, routing, stock en forecast).'}, 400
        record = master_store.get_current_master_record()
        if record is None:
            return {'error': 'Geen masterdata in de app. Importeer eerst masterdata.'}, 400

        overrides = dict(get_session_config_overrides(sess))
        staging = Path(str(upload_dir())) / f'_staging_{uuid.uuid4().hex}'
        old_folder = Path(str(files['bom'])).parent
        try:
            if not (sess.get('parameters') or {}):
                return {'error': 'Kon de sessie niet herberekenen. Voer eerst een berekening uit.'}, 400
            try:
                # Beide planningen uit dezelfde stand van de masterdata; wat er
                # intussen in de masterdata wijzigt, vangt het opslaan af.
                reference = build_candidate_engine(sess, dict(files), record['master'], overrides)
            except Exception as exc:
                return {'error': f'De instantie is nu niet door te rekenen: {exc}'}, 400
            try:
                new_files, report = product_writeback.write_files(
                    files, staging, reference.data, products, overrides.get('uom_overrides') or {})
                candidate_master = product_writeback.master_with_products(record['master'], products)
                _validate_master(candidate_master)
            except product_writeback.WriteBackError as exc:
                return {'error': str(exc)}, 400
            except Exception as exc:
                return {'error': f'Schrijven geweigerd: {exc}'}, 400

            candidate_overrides = dict(overrides)
            candidate_overrides.pop('added_products', None)
            # Een inkoop/productie-verdeling die de planner voor deze instantie
            # heeft ingesteld, vervangt die van de masterdata: de fractie van
            # het product moet dan ook daar staan.
            fractions = sess.get('purchased_and_produced')
            if fractions is not None:
                parsed = {}
                for entry in str(fractions or '').split(','):
                    parts = entry.strip().split(':')
                    if len(parts) == 2:
                        parsed[parts[0].strip()] = parts[1].strip()
                for p in products:
                    if p['pap_fraction'] is not None:
                        parsed[p['material_number']] = repr(float(p['pap_fraction']))
                fractions = ', '.join(f'{m}:{f}' for m, f in sorted(parsed.items()))
                candidate_overrides['purchased_and_produced'] = fractions
            try:
                candidate = build_candidate_engine(sess, new_files, candidate_master,
                                                   candidate_overrides)
            except Exception as exc:
                return {'error': f'De nieuwe bestanden zijn niet door te rekenen: {exc}'}, 400
            differences = product_writeback.plan_differences(reference, candidate, products)
            if not differences and _has_edits(sess):
                differences = _replayed_differences(sess, reference, candidate, products)
            stale = []
            if not differences:
                # 'De planning verandert niet' gaat over de planning op het
                # scherm. Is die van vóór een wijziging in de masterdata of de
                # eenheden, dan zou het doorvoeren haar toch veranderen: eerst
                # opnieuw doorrekenen.
                stale = product_writeback.plan_differences(engine, reference, [])
                if stale:
                    differences = ['De planning op het scherm is niet meer die van de huidige '
                                   'bestanden en masterdata.'] + stale
            warnings = _open_warnings(sess, candidate, [staging, old_folder])
            rewritten = [key for key in product_writeback.FILE_KEYS if report[key]]
            in_master = sorted(
                p['material_number'] for p in products
                if any(str(m.get('material_number')) == p['material_number']
                       for m in (record['master'].get('materials') or [])))
            preview = {
                'products': [{'material_number': p['material_number'], 'name': p['name']}
                             for p in products],
                'files': {key: {'name': Path(str(files[key])).name, 'rows': report[key]}
                          for key in product_writeback.FILE_KEYS},
                'rewritten': rewritten,
                'master_version': record.get('version'),
                'in_master': in_master,
                # Een product dat er al stond: wat er per veld verandert.
                'master_changes': product_writeback.master_changes(
                    record['master'], candidate_master, in_master),
                'master': [{key: p[key] for key in (
                    'material_number', 'name', 'product_type', 'product_family', 'safety_stock',
                    'lead_time', 'moq', 'pap_fraction', 'sales_price', 'raw_material_cost',
                    'default_inventory_value')} for p in products],
                'warnings': warnings,
                'differences': differences,
            }
            canonical = json.dumps({
                'session': sess.get('id'), 'preview': preview, 'products': products,
                'old': {key: _sha256(files[key]) for key in product_writeback.FILE_KEYS},
                'adjustments': files.get(ADJUSTMENTS_KEY),
                'sheet': files.get('forecast_sheet'),
                'parameters': sess.get('parameters'),
            }, sort_keys=True, default=str)
            preview['digest'] = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
            if stale:
                return {'error': 'Reken de instantie eerst opnieuw door: de planning op het '
                                 'scherm is van vóór een wijziging (bijvoorbeeld in de '
                                 'masterdata). Er is niets geschreven.',
                        'stale': True, **preview}, 409
            if differences:
                return {'error': 'De planning uit de nieuwe bestanden is niet dezelfde als de '
                                 'planning met de toegevoegde producten. Er is niets geschreven.',
                        **preview}, 409
            if approved is None:
                return {'success': True, 'preview': True, **preview}, 200
            if approved != preview['digest']:
                return {'error': 'De producten, de bestanden of de masterdata zijn gewijzigd '
                                 'sinds de voorvertoning. Er is niets geschreven; bekijk de '
                                 'voorvertoning opnieuw.', 'changed': True, **preview}, 409

            # -- Doorvoeren: eerst de bestanden, dan de masterdata, dan de instantie.
            folder = (Path(str(upload_dir()))
                      / f"upload_{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:8]}")
            os.replace(str(staging), str(folder))
            final_files = dict(new_files)
            for key in product_writeback.FILE_KEYS:
                final_files[key] = str(folder / Path(str(new_files[key])).name)
            new_record = _save_with_version_check(record, candidate_master, edited=True)
            if new_record is None:
                shutil.rmtree(str(folder), ignore_errors=True)
                return {'error': _VERSION_CONFLICT_ERROR}, 409
            # Vanaf hier kent de masterdata de producten. Meteen vastleggen, vóór
            # alles wat nog kan mislukken: de navraag na een verloren antwoord zegt
            # dan 'masterdata bewaard', ook als er hierna iets onverwachts misgaat.
            sess.setdefault('metadata', {}).setdefault('write_back_master_saved', []).append({
                'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
                'digest': preview['digest'],
                'master_version': new_record.get('version'),
            })
            try:
                master_mirror.refresh_mirror()
            except Exception as exc:                 # de kopie in Excel is een gemak
                print(f'[write-back] masterkopie niet bijgewerkt: {exc}')

            # Tot de instantie omgezet of teruggezet is, bewaart geen ander
            # verzoek de sessies. Dat bewaart ze allemaal, en zou zo de
            # tussenstand vastleggen: de nieuwe map (die bij een mislukking
            # weggaat) zonder de toegevoegde producten.
            with _persisting():
                # De sessie zoals ze was, om ze volledig terug te zetten als de
                # herbouw mislukt: ook na het installeren en het naspelen van de
                # bewerkingen.
                # list(): een ander verzoek dat intussen een sleutel toevoegt (een
                # eerste naam), laat het doorlopen niet mislukken.
                snapshot = {key: _copied(value) for key, value in list(sess.items()) if key != 'engine'}
                engine_before = sess.get('engine')
                sess['extract_files'] = final_files
                if fractions is not None:
                    sess['purchased_and_produced'] = fractions
                _set_products(sess, [])
                failure = None
                try:
                    rebuilt, payload = _rebuild_and_payload(sess)
                    if rebuilt is not None:
                        # Wat de instantie nu rekent, moet de planning zijn die getoetst is.
                        drift = product_writeback.plan_differences(candidate, rebuilt, [])
                        if drift:
                            raise ValueError('de herberekening wijkt af van de controle '
                                             f'({drift[0]})')
                except Exception as exc:
                    # Niet alleen een weigering van de overlay: ook een bestand dat
                    # na het schrijven onleesbaar blijkt, mag de instantie niet
                    # halverwege laten staan.
                    failure = str(exc)
                    rebuilt, payload = None, (jsonify({
                        'error': f'De instantie is niet uit de nieuwe bestanden te herbouwen '
                                 f'({exc}). Ze rekent verder met haar eigen bestanden en de '
                                 f'toegevoegde producten.'}), 400)
                if rebuilt is None:
                    # De masterdata heeft de producten al; de instantie rekent
                    # verder met haar oude bestanden en de producten als overlay
                    # (een product dat ook in de masterdata staat, blijft rekenen:
                    # modules/product_overlay.py). Een naam, opmerking of
                    # materiaalgroep die een ander verzoek intussen wijzigde, blijft:
                    # het terugzetten wijst die sleutels nooit toe en verwijdert ze
                    # nooit, ook niet even. Een hernoemen dat tijdens het terugzetten
                    # binnenkomt, gaat zo niet verloren. list(sess) neemt de
                    # sleutels in één stap (zonder Python-code tussen twee
                    # sleutels): een ander verzoek dat intussen een eerste naam
                    # toevoegt, kan het terugzetten zo niet laten afbreken.
                    for key in list(sess):
                        if key not in _KEPT_ON_ROLLBACK:
                            del sess[key]
                    for key, value in snapshot.items():
                        if key not in _KEPT_ON_ROLLBACK:
                            sess[key] = value
                        else:
                            sess.setdefault(key, value)      # alleen als ze intussen ontbrak
                    sess['engine'] = engine_before
                    _set_products(sess, products)
                    response, status = payload
                    if failure is None:
                        failure = (response.get_json() or {}).get('error', '')
                    # Voor de navraag na een verloren antwoord: de masterdata is
                    # gewijzigd, de instantie niet omgezet.
                    sess.setdefault('metadata', {}).setdefault('write_back_not_converted', []).append({
                        'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
                        'digest': preview['digest'],
                        'master_version': new_record.get('version'),
                        'error': failure,
                    })
                    for save in (save_global_config, save_sessions_to_disk):
                        try:
                            save()
                        except Exception as save_error:      # de stand in het geheugen klopt
                            print(f'[write-back] bewaren na het terugzetten mislukt: {save_error}')
                    # Pas na het bewaren weggooien.
                    shutil.rmtree(str(folder), ignore_errors=True)
                    return response.get_json(), status
                metadata = sess.setdefault('metadata', {})
                # De planner heeft de open meldingen in de voorvertoning gezien; de
                # nieuwe map staat in hun tekst. De masterdatacheck kent geen map
                # en blijft zoals hij was.
                acknowledged = dict(metadata.get('acknowledged') or {})
                acknowledged['load_warnings'] = [
                    [w.get('source'), w.get('message')]
                    for w in (getattr(rebuilt.data, 'load_warnings', None) or [])]
                metadata['acknowledged'] = acknowledged
                # Wat er geschreven is, met de producten zoals ze waren: de overlay
                # zelf is weg, dit is het spoor.
                metadata.setdefault('written_products', []).append({
                    'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
                    'folder': folder.name,
                    'from_files': {key: str(files[key]) for key in product_writeback.FILE_KEYS},
                    'master_version': new_record.get('version'),
                    'digest': preview['digest'],
                    'products': copy.deepcopy(products),
                })
                save_global_config()
                save_sessions_to_disk()
                payload.update({'written': preview['files'], 'products_written': preview['products'],
                                'master_version': new_record.get('version'), 'folder': folder.name})
                return payload, 200
        finally:
            shutil.rmtree(str(staging), ignore_errors=True)

    def _write_back_for(wanted, approved):
        """Voorvertoning of bevestiging voor de instantie ``wanted`` (de id die het
        venster noemt; None: de open instantie). Geeft (payload, status)."""
        with engine_rebuild_lock:
            # Pas ná het wachten op de vergrendeling kijken welke instantie open
            # staat: intussen kan een ander venster een andere hebben geopend.
            sess, engine = get_active()
            if sess is None:
                return {'error': _ERR_NO_SESSION}, 400
            if engine is None or getattr(engine, 'data', None) is None:
                return {'error': _ERR_NO_ENGINE}, 400
            if wanted is not None and wanted != sess.get('id'):
                return {'error': _ERR_OTHER_SESSION, 'session_changed': True}, 409
            payload, status = _write_back(sess, engine, approved)
            if status == 200 and approved is not None:
                # Een ander venster kan intussen een andere instantie hebben
                # geopend: dan hoort deze planning niet meer op het scherm.
                active, _active_engine = get_active()
                payload['active'] = active is sess
            payload['session_id'] = sess.get('id')
            return payload, status

    @bp.route('/api/products/added/write-back', methods=['POST'])
    def write_added_products_to_files():
        """Zonder ``approved``: de voorvertoning (er wordt niets bewaard). Met
        ``approved`` = de vingerafdruk van de voorvertoning: doorvoeren. Met
        ``session_id`` alleen voor die instantie: het venster noemt de instantie
        die het toont (voorvertoning) of die van de voorvertoning (bevestiging);
        zo beschrijft een venster nooit een instantie die een ander venster
        intussen opende."""
        body = request.get_json(force=True, silent=True)
        if not isinstance(body, dict):
            body = {}
        approved = body.get('approved')
        if approved is not None and not isinstance(approved, str):
            return jsonify({'error': 'Ongeldige bevestiging.'}), 400
        wanted = body.get('session_id')
        if approved is None:
            payload, status = _write_back_for(wanted, None)
            return jsonify(payload), status
        # Onderweg zodra ze binnen is, ook terwijl ze nog op de vergrendeling wacht.
        with _CONFIRMATIONS_CHANGED:
            _CONFIRMATIONS[approved] = _CONFIRMATIONS.get(approved, 0) + 1
        try:
            payload, status = _write_back_for(wanted, approved)
        finally:
            with _CONFIRMATIONS_CHANGED:
                _CONFIRMATIONS[approved] -= 1
                if not _CONFIRMATIONS[approved]:
                    del _CONFIRMATIONS[approved]
                _CONFIRMATIONS_CHANGED.notify_all()
        return jsonify(payload), status

    @bp.route('/api/products/added/write-back/outcome', methods=['GET'])
    def write_back_outcome():
        """Is de bevestiging met deze vingerafdruk doorgevoerd? Voor een pagina
        waarvan het antwoord niet aankwam. Wacht op een bevestiging die nog
        loopt (zelfde vergrendeling) en antwoordt alleen over de instantie die
        bevestigd werd."""
        digest = str(request.args.get('digest') or '')
        wanted = str(request.args.get('session_id') or '')
        deadline = time.monotonic() + _OUTCOME_WAIT_SECONDS
        while True:
            with _CONFIRMATIONS_CHANGED:
                # Een bevestiging met deze vingerafdruk die nog wacht of loopt:
                # eerst haar uitkomst. Alleen op de vergrendeling wachten volstaat
                # niet.
                settled = _CONFIRMATIONS_CHANGED.wait_for(
                    lambda: digest not in _CONFIRMATIONS,
                    timeout=max(0.0, deadline - time.monotonic()))
            if not settled:
                # Nog altijd onderweg: onbekend, zonder op de vergrendeling te wachten.
                return jsonify({'known': False, 'pending': True, 'session_id': None})
            # Ook het wachten op de vergrendeling (een herberekening van een ander
            # venster) valt binnen dezelfde termijn.
            if not engine_rebuild_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                return jsonify({'known': False, 'pending': True, 'session_id': None})
            try:
                with _CONFIRMATIONS_CHANGED:
                    arrived = digest in _CONFIRMATIONS
                if arrived:
                    # Intussen binnengekomen; ze wacht nu op deze vergrendeling.
                    # Loslaten en op haar uitkomst wachten.
                    continue
                sess, _engine = get_active()
                if sess is None or (wanted and sess.get('id') != wanted):
                    return jsonify({'known': False,
                                    'session_id': sess.get('id') if sess else None})
                metadata = sess.get('metadata') or {}

                def recorded(name):
                    return bool(digest) and any(record.get('digest') == digest
                                                for record in metadata.get(name) or [])

                written = recorded('written_products')
                # 'master_saved' zonder 'written': de masterdata kent de producten,
                # de instantie is niet omgezet (opnieuw schrijven maakt het af).
                # Geen spoor van deze vingerafdruk: tot nu toe is er niets
                # geschreven. Een bevestiging die toch nog aankomt, schrijft niet
                # dubbel: de vingerafdruk past dan niet meer bij wat er staat.
                return jsonify({'known': True, 'session_id': sess.get('id'), 'written': written,
                                'master_saved': (written or recorded('write_back_not_converted')
                                                 or recorded('write_back_master_saved'))})
            finally:
                engine_rebuild_lock.release()

    @bp.route('/api/products/source-files', methods=['GET'])
    def download_source_files():
        """De vier maandbestanden waar de open instantie uit rekent, als zip. Met
        ``session_id`` alleen voor die instantie (die het venster toont).

        Onder de vergrendeling: een schrijven naar de bronbestanden dat nog
        loopt, zet de bestanden van de instantie even om en kan ze terugzetten
        (en de nieuwe map weggooien). De download wacht daarop."""
        wanted = request.args.get('session_id') or None
        with engine_rebuild_lock:
            sess, _engine = get_active()
            if sess is None:
                return jsonify({'error': _ERR_NO_SESSION}), 400
            if wanted is not None and wanted != sess.get('id'):
                return jsonify({'error': 'Intussen is een andere instantie geopend; download '
                                         'opnieuw vanuit die instantie.',
                                'session_changed': True}), 409
            files = _files_of(sess)
            if files is None:
                return jsonify({'error': 'Deze instantie is uit één werkboek gemaakt; er zijn '
                                         'geen vier maandbestanden om te downloaden.'}), 400
            missing = [key for key in product_writeback.FILE_KEYS
                       if not Path(str(files[key])).is_file()]
            if missing:
                return jsonify({'error': f"Niet gevonden: het {', '.join(missing)}-bestand van "
                                         f"deze instantie."}), 404
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
                for key in product_writeback.FILE_KEYS:
                    archive.write(str(files[key]), arcname=Path(str(files[key])).name)
            label = ''.join(ch if ch.isalnum() or ch in ' -_' else '_'
                            for ch in str(sess.get('custom_name') or sess.get('filename')
                                          or 'instantie'))
        buffer.seek(0)
        return send_file(buffer, mimetype='application/zip', as_attachment=True,
                         download_name=f'Bronbestanden {label.strip()[:60]}.zip')

    return bp
