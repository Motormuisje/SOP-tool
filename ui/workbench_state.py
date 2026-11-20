"""State of the capacity & FTE workbench of one engine.

Shared by the workbench routes (ui/routes/fte.py) and the scenario routes:
both have to answer the same three questions the same way. May the workbench
run for this engine, which master-data version do its numbers come from, and
what does it show right now.
"""

import hashlib
import json

from ui import master_store

# Shown by every route that refuses to run the workbench on another site's
# master data (Dutch: UI copy).
SITE_MISMATCH = ('De FTE-werkbank is uitgeschakeld voor deze sessie: het werkboek '
                 'is van site {workbook_site}, maar de masterdata van deze '
                 'installatie is van site {store_site}. Bemensingsnormen en '
                 'machines van {store_site} op een {workbook_site}-planning '
                 'loslaten zou stil verkeerde cijfers geven.')


def site_mismatch(engine):
    """The workbench only runs on the site of its own master data.

    Two checks, both needed. The overlay flag covers sessions rebuilt with the
    site gate; the live comparison covers sessions restored from an OLDER
    snapshot: those were built before the gate and do not carry the flag, but
    their config.site comes from the workbook and still reveals the mix.
    Without a store (or without a site) there is no site identity to check
    against and the workbench stays available.
    """
    data = getattr(engine, 'data', None)
    if data is None:
        return None
    skipped = getattr(data, 'master_overlay_skipped', None)
    if skipped:
        return skipped
    record = master_store.get_current_master_record()
    if record is None:
        return None
    store_site = str((((record.get('master') or {}).get('config') or {}).get('site')) or '').strip()
    session_site = str(getattr(getattr(data, 'config', None), 'site', '') or '').strip()
    if store_site and session_site and store_site != session_site:
        return {'store_site': store_site, 'workbook_site': session_site}
    return None


def master_version(engine):
    """The store version the SHOWN norms come from, not the current one.

    The workbench edits staffing norms through the ordinary master-data PATCH,
    which refuses a write on an older version with 409. Reporting the current
    store version here would let the dangerous case through: a running engine
    still shows the old norm, the user corrects what they see, and a
    colleague's change in between disappears without a conflict.

    The engine carries the version it was built from; only when there is none
    (workbook session without a store) this is None, and the frontend then
    sends no base_version.
    """
    version = getattr(getattr(engine, 'data', None), 'fte_master_version', None)
    if version is not None:
        return version
    source = getattr(engine, '_resolved_master_source', None)
    return getattr(source, 'version', None)


def _content_hash(value) -> str:
    """sha256 of a JSON-like value, the same for the same content."""
    try:
        canonical = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'),
                               default=str)
    except TypeError:
        # Keys of mixed types cannot be sorted; the order they were built in
        # is the same for the same content within one run of the application.
        canonical = repr(value)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def master_content(engine):
    """A hash of the master data THIS engine was calculated from; None without one.

    A fresh import of master data starts counting at version 1 again, so two
    different masters can carry the same number: the content tells them apart.
    """
    source = getattr(engine, '_resolved_master_source', None)
    master = getattr(source, 'master_data', None)
    return None if master is None else _content_hash(master)


def workbench_inputs(engine):
    """A hash of what the workbench calculates from on this engine.

    Its datasets and parameters as the engine holds them, so norms that were
    read again into a running engine count as well.
    """
    data = getattr(engine, 'data', None)
    if data is None:
        return None
    from modules.master_data import FTE_DATASET_ATTRS
    inputs = {attr: getattr(data, attr, None) for attr in sorted(FTE_DATASET_ATTRS.values())}
    inputs['fte_params'] = getattr(data, 'fte_params', None)
    return _content_hash(inputs)


def current_result(engine):
    """The workbench result of this engine, computed on demand if never built."""
    result = getattr(engine, 'fte_results', None)
    if result is None and hasattr(engine, 'recalculate_fte'):
        engine.recalculate_fte()
        result = engine.fte_results
    return result


def snapshot(engine):
    """What the workbench shows for this engine, in the shape a scenario stores:
    its horizon summary, the master-data version it was calculated from and a
    hash of its inputs (versions can repeat after a fresh import).

    None when the workbench is not available for this engine (other site's
    master data, or an engine without a workbench): a scenario then records
    that there was nothing to record.
    """
    if engine is None or site_mismatch(engine):
        return None
    result = current_result(engine)
    if result is None:
        return None
    # The summary runs over the workbench's own periods; it is only comparable
    # with the planning rows when both cover the same horizon.
    periods = list(getattr(getattr(engine, 'data', None), 'periods', None) or [])
    if list(result.periods) != periods:
        return None
    return {'summary': result.summary(), 'master_version': master_version(engine),
            'inputs': workbench_inputs(engine)}
