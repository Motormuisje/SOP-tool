"""Volume edit cascade helpers for the Flask UI.

Edit mechanism overview
-----------------------
This module owns the server-side path that applies a single user edit to the
planning model and triggers the appropriate recalculation cascade.

Editable line types (see :data:`EDITABLE_LINE_TYPES`):
  - ``01. Demand forecast``         — forecast volume per period.
  - ``04. Inventory``               — starting stock only (period sentinel
                                      ``'starting_stock'``); period values are
                                      derived and remain read-only.
  - ``05. Minimum target stock``    — target stock per period.
  - ``06. Production plan``         — period production volume.
  - ``06. Purchase receipt``        — period purchase receipt volume.
  - ``07. Capacity utilization``    — group/material hours per period.
  - ``09. Available capacity``      — machine availability per period.
  - ``11. Shift availability``      — shift-system hours per period.
  - ``12. FTE requirements``        — FTE per group/period (leaf for planning,
                                      consumed only by ValuePlanningEngine).

L10 (Utilization rate) is intentionally NOT editable: it is the derived ratio
L7/L9. Inverse-edit is ambiguous — edit L7 or L9 instead.

Session fields written by this module (Phase 3 owns
snapshot/persist/replay for these stores; this module only writes them):

  - ``pending_edits``         — dict keyed per ``line_type||material||aux||period``;
                                used for L01/L05/L06/L07/L09/L11/L12 period edits.
  - ``inventory_overrides``   — ``{material_number: float}``; scalar starting
                                stock per material (L04).
  - ``capacity_overrides``    — ``{line_type: {material_number: {period: float}}}``;
                                period overrides for L07/L09/L11/L12 fed into
                                ``CapacityEngine`` on every recalc.
"""

from flask import jsonify

from ui.serializers import row_payload
from modules.models import LineType
from ui.pending_edits import aux_str, pending_edit_key, trim_stack_group_aware
from ui.replay import recalculate_value_results
from ui.state_snapshot import ensure_reset_baseline


# L10 (Utilization rate) is intentionally NOT editable — it's a derived
# ratio L7/L9. Inverse-edit is ambiguous. Edit L7 or L9 instead.
EDITABLE_LINE_TYPES = {
    '01. Demand forecast',
    '04. Inventory',
    '05. Minimum target stock',
    '06. Production plan',
    '06. Purchase receipt',
    '07. Capacity utilization',
    '09. Available capacity',
    '11. Shift availability',
    '12. FTE requirements',
}

# Editable line types whose aux column is a DISPLAY value (an average, a lot
# size, 'Machine override', ...) that the app may recalculate, so it is not
# part of a cell's identity for pending edits. Not here: Line 07, where the
# aux names the work centre or group and identifies the row.
AUX_IS_DISPLAY_ONLY = {
    '01. Demand forecast',
    '04. Inventory',
    '05. Minimum target stock',
    '06. Production plan',
    '06. Purchase receipt',
    '09. Available capacity',
    '11. Shift availability',
    '12. FTE requirements',
}

# Value-planning rows whose Aux Column acts as the editable financial factor.
VALUE_AUX_EDITABLE_LINE_TYPES = {
    '01. Demand forecast',
    '03. Total demand',
    '04. Inventory',
    '06. Purchase receipt',
    '07. Capacity utilization',
    '12. FTE requirements',
}

def SHIFT_HOURS_LOOKUP_FALLBACK(machine, data):
    """Resolve shift hours for a machine, tolerating minor API drift."""
    if machine is None:
        return 520.0
    sho = getattr(machine, 'shift_hours_override', None)
    if sho is not None:
        return float(sho)
    from modules.models import SHIFT_HOURS, ShiftSystem
    try:
        key = machine.shift_system.value if hasattr(machine.shift_system, 'value') else machine.shift_system
        # shift_hours dict in data_loader uses human-readable keys ('3-shift system' etc.)
        if isinstance(key, str) and key in data.shift_hours:
            return data.shift_hours[key]
    except Exception:
        pass
    return SHIFT_HOURS.get(machine.shift_system, 520.0)

def fixed_manual_values(row):
    if not row or not getattr(row, 'manual_edits', None):
        return {}
    return {
        period: float(edit.get('new', row.values.get(period, 0.0) or 0.0))
        for period, edit in row.manual_edits.items()
    }

def _calc_order(data):
    """Where a full calculation (planning_engine, step 4) puts a material: BOM
    level by level, sorted within a level, then the standalone safety-stock
    materials in their order. The row lists are in this order after a
    calculation and after a restart; the export (Values_Planning sheet) and
    the pages follow it."""
    levels = getattr(data, 'bom_levels', None) or {}
    standalone = {}
    for material in (getattr(data, 'safety_stock', None) or {}):
        if material not in levels:
            standalone.setdefault(material, len(standalone))

    def place(material):
        if material in levels:
            return (0, levels[material], str(material))
        if material in standalone:
            return (1, standalone[material], '')
        return (2, 0, '')
    return place


def _put_rows(current_engine, line_type, drop, new_rows, place):
    """Replace rows of one line type: drop the rows `drop` matches and put
    `new_rows` where a full calculation puts them, after the rows that come
    before or at the same place. Appending them at the end (as before) moved a
    recalculated material, or one that got new rows by a PAP change, to the
    end of its line until a restart put it back (strict test G-04)."""
    rows = [r for r in current_engine.results.get(line_type, []) if not drop(r)]
    for row in new_rows:
        key = place(row)
        low, high = 0, len(rows)          # the lists are in calculation order: binary search
        while low < high:
            middle = (low + high) // 2
            if place(rows[middle]) > key:
                high = middle
            else:
                low = middle + 1
        rows.insert(low, row)
    current_engine.results[line_type] = rows


def _put_inventory_rows(current_engine, mat, inv_line_types, new_rows, order):
    """The material's rows on the inventory lines replaced by `new_rows`, each
    at its place in the calculation order."""
    by_line = {}
    for row in new_rows:
        by_line.setdefault(row.line_type, []).append(row)
    at_material = lambda r: order(r.material_number)  # noqa: E731
    for lt in inv_line_types:
        _put_rows(current_engine, lt, lambda r: r.material_number == mat,
                  by_line.pop(lt, []), at_material)
    for lt, rows in by_line.items():
        if lt in current_engine.results:
            _put_rows(current_engine, lt, lambda r: False, rows, at_material)


def _put_dependency_rows(current_engine, parent, l08_rows, child, l02_rows, order):
    """With `l08_rows`: the parent's L08 rows replaced. With `child` and
    `l02_rows`: the child's L02 row from this parent replaced. A full
    calculation writes L08 per parent in calculation order, and L02 per child
    in calculation order with its parents in calculation order."""
    if l08_rows is not None:
        _put_rows(current_engine, LineType.DEPENDENT_REQUIREMENTS.value,
                  lambda r: r.material_number == parent, l08_rows,
                  lambda r: order(r.material_number))
    if child is not None:
        _put_rows(current_engine, LineType.DEPENDENT_DEMAND.value,
                  lambda r: r.material_number == child and r.aux_column == parent,
                  l02_rows or [],
                  lambda r: (order(r.material_number), order(r.aux_column)))


def _inactive(current_engine, material_number) -> bool:
    """Een materiaal dat in de masterdata staat en inactief is. Een volledige
    doorrekening (planning_engine) slaat het helemaal over: geen regels, en geen
    vraag naar zijn componenten. De cascade na een bewerking doet hetzelfde;
    anders kreeg een inactieve component na een bewerking van zijn ouder toch
    regels (en een andere voorraadwaarde dan na een herstart)."""
    material = current_engine.data.materials.get(material_number)
    return material is not None and not material.is_active


def recalc_one_material(
    current_engine,
    mat,
    inv_eng,
    bom_eng,
    periods_list,
    override_forecast=False,
    override_target_stock=None,
    override_target_stock_values=None,
    override_initial_stock=None,
    preserve_l05=True,
    inventory_overrides=None,
):
    """Recalculate inventory + BOM for one material. Updates results in-place.
    Returns {child_mat: child_period_demand} so the caller can cascade further.

    ``inventory_overrides`` is the session's L4 starting-stock store
    (``{material_number: float}``). A material that carries an edited starting
    stock keeps it through every later recalculation, whatever triggered it:
    its own forecast/target/plan edit, a parent's plan, a PAP change. Without
    it the stock fell back to the workbook value while the cell kept its edit
    marker (BUGS.md M18). An explicit ``override_initial_stock`` still wins;
    that is the L4 edit itself, including its revert."""
    if _inactive(current_engine, mat):
        return {}
    if override_initial_stock is None and inventory_overrides:
        _stored_stock = inventory_overrides.get(mat)
        if _stored_stock is not None:
            override_initial_stock = float(_stored_stock)
    pinned_targets = None
    if (preserve_l05 and override_target_stock is None and override_target_stock_values is None):
        # An edited minimum target (Line 05) is part of the plan, not only of
        # the display. Before, only the L05 edit itself passed it on; a later
        # forecast, stock, parent or PAP recalculation planned against the
        # workbook target while the cell still showed the edit, and a restart
        # (which replays the L05 edit) gave a different plan. Only the EDITED
        # months are pinned: the others are recomputed as usual, so a
        # moving-average target keeps following demand there.
        _l05_row = next(
            (r for r in current_engine.results.get(LineType.MIN_TARGET_STOCK.value, [])
             if r.material_number == mat), None)
        if _l05_row is not None and getattr(_l05_row, 'manual_edits', None):
            pinned_targets = {p: _l05_row.values.get(p) for p in _l05_row.manual_edits
                              if p in _l05_row.values}
    fc_row = next(
        (r for r in current_engine.results.get(LineType.DEMAND_FORECAST.value, [])
         if r.material_number == mat), None
    )
    forecast_vals = dict(fc_row.values) if fc_row else {p: 0.0 for p in periods_list}

    mat_l02 = [r for r in current_engine.results.get(LineType.DEPENDENT_DEMAND.value, [])
               if r.material_number == mat]
    dep_demand_agg = {p: 0.0 for p in periods_list}
    dep_demand_by_parent = {}
    for r in mat_l02:
        parent = r.aux_column
        if parent:
            dep_demand_by_parent[parent] = dict(r.values)
            for p in periods_list:
                dep_demand_agg[p] = dep_demand_agg.get(p, 0.0) + r.values.get(p, 0.0)

    l05_row = next(
        (r for r in current_engine.results.get(LineType.MIN_TARGET_STOCK.value, [])
         if r.material_number == mat), None
    )
    l05_saved_values = dict(l05_row.values) if l05_row else {}
    l05_saved_edits = dict(l05_row.manual_edits) if l05_row else {}

    # Preserve manually edited periods for production plan and purchase receipt so
    # cascade recalculations (demand change, BOM cascade) honour sticky overrides â€”
    # identical to the direct-edit path in apply_volume_change.
    prod_row_pre = next(
        (r for r in current_engine.results.get(LineType.PRODUCTION_PLAN.value, [])
         if r.material_number == mat), None
    )
    purch_row_pre = next(
        (r for r in current_engine.results.get(LineType.PURCHASE_RECEIPT.value, [])
         if r.material_number == mat), None
    )
    prior_prod_edits  = dict(prod_row_pre.manual_edits)  if prod_row_pre  and getattr(prod_row_pre,  'manual_edits', None) else {}
    prior_purch_edits = dict(purch_row_pre.manual_edits) if purch_row_pre and getattr(purch_row_pre, 'manual_edits', None) else {}
    fixed_prod  = fixed_manual_values(prod_row_pre)  or None
    fixed_purch = fixed_manual_values(purch_row_pre) or None

    kwargs = {}
    if override_forecast:
        kwargs['override_forecast'] = forecast_vals
    if override_target_stock_values is not None:
        kwargs['override_target_stock_values'] = override_target_stock_values
    if override_target_stock is not None:
        kwargs['override_target_stock'] = override_target_stock
    if override_initial_stock is not None:
        kwargs['override_initial_stock'] = override_initial_stock
    if fixed_prod:
        kwargs['fixed_production_plan'] = fixed_prod
    if fixed_purch:
        kwargs['fixed_purchase_receipt'] = fixed_purch
    if pinned_targets:
        kwargs['pinned_target_values'] = pinned_targets
    inv_result = inv_eng.calculate_for_material(
        mat, forecast_vals, dep_demand_agg, dep_demand_by_parent, **kwargs
    )

    inv_line_types = [
        LineType.TOTAL_DEMAND.value, LineType.INVENTORY.value,
        LineType.MIN_TARGET_STOCK.value, LineType.PRODUCTION_PLAN.value,
        LineType.PURCHASE_RECEIPT.value, LineType.PURCHASE_PLAN.value,
    ]
    order = _calc_order(current_engine.data)
    _put_inventory_rows(current_engine, mat, inv_line_types, inv_result['rows'], order)

    if inv_result.get('purch_raw_need'):
        current_engine.all_purch_raw_needs[mat] = inv_result['purch_raw_need']
    else:
        current_engine.all_purch_raw_needs.pop(mat, None)

    new_l05 = next(
        (r for r in current_engine.results.get(LineType.MIN_TARGET_STOCK.value, [])
         if r.material_number == mat), None
    )
    if new_l05 and preserve_l05:
        if pinned_targets:
            # The new row already holds the edited months (pinned) and the
            # recomputed others: show what the plan used.
            new_l05.manual_edits = l05_saved_edits
        else:
            new_l05.values = l05_saved_values
            new_l05.manual_edits = l05_saved_edits

    # Restore manual_edits markers on the rebuilt L06 rows so the UI can still
    # tell which periods were manually set (edit indicators, undo stack, etc.).
    new_prod_row = next(
        (r for r in current_engine.results.get(LineType.PRODUCTION_PLAN.value, [])
         if r.material_number == mat), None
    )
    if new_prod_row and prior_prod_edits:
        new_prod_row.manual_edits = prior_prod_edits
    new_purch_row = next(
        (r for r in current_engine.results.get(LineType.PURCHASE_RECEIPT.value, [])
         if r.material_number == mat), None
    )
    if new_purch_row and prior_purch_edits:
        new_purch_row.manual_edits = prior_purch_edits

    if inv_result['production_plan'] is not None:
        current_engine.all_production_plans[mat] = inv_result['production_plan']
    else:
        current_engine.all_production_plans.pop(mat, None)
    if inv_result['purchase_receipt'] is not None:
        current_engine.all_purchase_receipts[mat] = inv_result['purchase_receipt']
    else:
        current_engine.all_purchase_receipts.pop(mat, None)

    # Compute dependent requirements and push updated L02/L03 to children
    children_demand = {}
    dr_rows = []
    if inv_result['production_plan'] is not None:
        children_demand = bom_eng.compute_dependent_requirements(mat, inv_result['production_plan'])
        if children_demand:
            dr_rows = bom_eng.create_dependent_requirements_rows(mat, children_demand)
    _put_dependency_rows(current_engine, mat, dr_rows, None, None, order)

    for child_mat, child_period_demand in children_demand.items():
        if _inactive(current_engine, child_mat):
            continue                  # de ouder houdt zijn L08-regel; de component krijgt niets
        child_l02_new = bom_eng.create_dependent_demand_rows(
            child_mat, {mat: child_period_demand}
        )
        _put_dependency_rows(current_engine, mat, None, child_mat, child_l02_new, order)

        child_l01_row = next(
            (r for r in current_engine.results.get(LineType.DEMAND_FORECAST.value, [])
             if r.material_number == child_mat), None
        )
        child_l03_row = next(
            (r for r in current_engine.results.get(LineType.TOTAL_DEMAND.value, [])
             if r.material_number == child_mat), None
        )
        if child_l03_row:
            child_all_l02 = [
                r for r in current_engine.results.get(LineType.DEPENDENT_DEMAND.value, [])
                if r.material_number == child_mat
            ]
            for p in periods_list:
                fc_val = child_l01_row.values.get(p, 0.0) if child_l01_row else 0.0
                dep_val = sum(r.values.get(p, 0.0) for r in child_all_l02)
                child_l03_row.values[p] = fc_val + dep_val

    return children_demand

def recalc_material_subtree(
    current_engine,
    root_material,
    override_root_forecast=False,
    root_override_target_stock=None,
    root_override_target_stock_values=None,
    override_initial_stock=None,
    preserve_root_l05=True,
    inventory_overrides=None,
):
    """Recalculate one edited material and recursively all impacted descendants.

    ``override_initial_stock`` (scalar) is applied to the ROOT material only.
    Descendants use their own starting stock: the edited one from
    ``inventory_overrides`` when the session has it, else stock_levels.
    """
    from modules.inventory_engine import InventoryEngine
    from modules.bom_engine import BOMEngine

    inv_eng = InventoryEngine(current_engine.data)
    bom_eng = BOMEngine(current_engine.data)
    periods_list = current_engine.data.periods

    root_children = recalc_one_material(
        current_engine,
        root_material,
        inv_eng,
        bom_eng,
        periods_list,
        override_forecast=override_root_forecast,
        override_target_stock=root_override_target_stock,
        override_target_stock_values=root_override_target_stock_values,
        override_initial_stock=override_initial_stock,
        preserve_l05=preserve_root_l05,
        inventory_overrides=inventory_overrides,
    )

    from ui.cascade import cascade_descendants, material_count
    cascade_descendants(
        root_children,
        lambda child_mat: recalc_one_material(
            current_engine, child_mat, inv_eng, bom_eng, periods_list,
            override_forecast=False, preserve_l05=True, inventory_overrides=inventory_overrides),
        material_count(current_engine), root=root_material)


def recalculate_capacity_and_values(current_engine, sess):
    """Run capacity + value planning after volume cascades."""
    from modules.capacity_engine import CapacityEngine

    _all_line_data = {
        lt: {r.material_number: r.values for r in rows}
        for lt, rows in current_engine.results.items() if rows
    }
    capacity_overrides = sess.get('capacity_overrides', {}) if sess else {}
    cap_eng = CapacityEngine(
        current_engine.data,
        current_engine.all_production_plans,
        _all_line_data,
        overrides=capacity_overrides,
    )
    cap_results = cap_eng.calculate()
    for lt, cap_rows in cap_results.items():
        current_engine.results[lt] = cap_rows
    if hasattr(current_engine, 'rebuild_machine_output_caches'):
        current_engine.rebuild_machine_output_caches()
    recalculate_value_results(current_engine, sess)

def restore_manual_edits_from_pending(current_engine, sess):
    """Restore row.manual_edits markers after rows were rebuilt.

    Recalculation can replace rows entirely. ``pending_edits`` is the canonical
    persisted edit list, so use it to reattach visual/export metadata to the
    freshly built rows.
    """
    if not sess:
        return
    for key, edit in (sess.get('pending_edits') or {}).items():
        parts = key.split('||')
        if len(parts) != 4:
            continue
        line_type, material_number, aux_column, period = parts
        rows = current_engine.results.get(line_type, [])
        material_rows = [
            row for row in rows
            if str(getattr(row, 'material_number', '')) == material_number
        ]
        target_row = next(
            (
                row for row in material_rows
                if str(getattr(row, 'aux_column', '') or '').strip() == aux_column
            ),
            None,
        )
        if target_row is None and len(material_rows) == 1:
            target_row = material_rows[0]
        if target_row is None:
            continue
        try:
            original = float(edit.get('original', 0))
            new_value = float(edit.get('new_value', original))
        except (TypeError, ValueError):
            continue
        target_row.manual_edits[period] = {'original': original, 'new': new_value}

def _set_or_pop_capacity_override(sess, line_type, material_number, period, new_value, is_revert):
    """Write a capacity override, or remove it when the edit is a revert.

    On revert the entry must be POPPED (not written back with the original
    value): a leftover override pins the cell against upstream cascades on the
    live engine, while a restart replays from pending_edits (which no longer
    contains the edit) and leaves it unpinned — live and replay would diverge.
    Empty inner dicts are pruned so the store stays clean.
    """
    capacity_overrides = sess.setdefault('capacity_overrides', {})
    if is_revert:
        lt_map = capacity_overrides.get(line_type)
        if lt_map is not None:
            mat_map = lt_map.get(material_number)
            if mat_map is not None:
                mat_map.pop(period, None)
                if not mat_map:
                    del lt_map[material_number]
            if not lt_map:
                del capacity_overrides[line_type]
    else:
        capacity_overrides.setdefault(line_type, {}).setdefault(material_number, {})[period] = float(new_value)


def apply_volume_change(sess, current_engine, line_type, material_number, period, new_value,
                          aux_column='',
                          push_undo=True,
                          defer_recalc=False):
    """Internal helper: apply a volume change + cascade and return jsonify result.

    Used by /api/update_volume (via direct code), /api/undo, /api/redo, and
    the bulk endpoint. With ``defer_recalc=True`` the per-material volume
    cascade still runs, but the (expensive, whole-plan) capacity + value
    recalculation and the full results payload are skipped — the caller must
    run ``recalculate_capacity_and_values`` once after its batch. The end
    state is identical because that recalc is a pure function of the final
    ``engine.results``.
    """
    if line_type not in EDITABLE_LINE_TYPES:
        resp = jsonify({'error': f'Line type "{line_type}" is not editable'})
        resp.status_code = 403
        return resp
    rows = current_engine.results.get(line_type, [])
    material_number = str(material_number)
    aux_column = aux_str(aux_column)
    material_rows = [r for r in rows if str(getattr(r, 'material_number', '')) == material_number]
    target_row = next(
        (r for r in material_rows
         if aux_str(getattr(r, 'aux_column', None)) == aux_column),
        None
    )
    if target_row is None and len(material_rows) == 1:
        # Backward-compatible fallback for older clients and harmless formatting drift.
        target_row = material_rows[0]
    if target_row is None:
        available_aux = sorted({aux_str(getattr(r, 'aux_column', None)) for r in material_rows})
        detail = f'Row not found for {line_type} / {material_number}'
        if aux_column:
            detail += f' / aux "{aux_column}"'
        if available_aux:
            detail += f'. Available aux: {", ".join(available_aux[:6])}'
        resp = jsonify({'error': detail})
        resp.status_code = 404
        return resp
    ensure_reset_baseline(sess, current_engine, SHIFT_HOURS_LOOKUP_FALLBACK)

    # Enforce ceiling rounding for L06 line types so the stored value always
    # respects the configured lot multiple (BOM header qty for production plan,
    # MOQ for purchase receipt). Only applies when new_value > 0; setting to 0
    # is allowed unconditionally (manual clearance).
    if new_value > 0 and line_type in (LineType.PRODUCTION_PLAN.value, LineType.PURCHASE_RECEIPT.value):
        from modules.inventory_engine import ceiling_multiple as _ceil_mult
        if line_type == LineType.PRODUCTION_PLAN.value:
            _multiple = current_engine.data.get_production_ceiling(material_number)
        else:
            _multiple = current_engine.data.get_purchase_moq(material_number)
        if _multiple and _multiple > 0:
            new_value = _ceil_mult(new_value, _multiple)

    # L4 stores starting stock on a dedicated attribute, not in `values`.
    # Use the sentinel period 'starting_stock' to read/write that attribute
    # so the rest of this function (manual_edits, pending_edits, undo) works
    # uniformly across line types.
    is_l4_starting_stock = (
        line_type == LineType.INVENTORY.value and period == 'starting_stock'
    )
    if is_l4_starting_stock:
        old_value = float(getattr(target_row, 'starting_stock', 0.0) or 0.0)
    else:
        old_value = target_row.get_value(period)

    if push_undo:
        undo_stack = sess.setdefault('undo_stack', [])
        sess.setdefault('redo_stack', []).clear()
        undo_stack.append({'line_type': line_type, 'material_number': material_number,
                           'aux_column': aux_str(getattr(target_row, 'aux_column', None)),
                           'period': period, 'old_value': old_value, 'new_value': new_value})
        # Same cap as the bulk endpoint (200) and group-aware, so single edits
        # can no longer erode a bulk group one oldest-entry at a time.
        trim_stack_group_aware(undo_stack)

    # Pending entries of THIS cell. For the line types in
    # AUX_IS_DISPLAY_ONLY the aux column is a value the app shows and
    # recalculates (Line 05: the average target; Line 11: 'Machine override'
    # after a shift edit), not part of the cell's identity: every key with
    # this line type, material and period is the same cell. Matching on the
    # exact aux left a stale key behind on a revert, and a restart brought the
    # edit back. Line 07 is the exception: there the aux names the work centre
    # (material rows) or the group, which identifies the row even when a
    # material happens to have only one.
    _pending = sess.setdefault('pending_edits', {})
    _edit_key = pending_edit_key(line_type, material_number, aux_column, period)
    if line_type in AUX_IS_DISPLAY_ONLY and len(material_rows) == 1:
        _cell_prefix = f'{line_type}||{material_number}||'
        _cell_suffix = f'||{period}'
        _cell_keys = [k for k in _pending
                      if k.startswith(_cell_prefix) and k.endswith(_cell_suffix)
                      and len(k.split('||')) == 4]
    else:
        _cell_keys = [_edit_key] if _edit_key in _pending else []
    _stored_original = next(
        (_pending[k].get('original') for k in _cell_keys
         if isinstance(_pending.get(k), dict) and _pending[k].get('original') is not None),
        None)

    # Update manual_edits tracking. The original is the value before the
    # FIRST edit of this cell: from the pending store when it has one (on
    # replay the fresh engine's value is not that original: an edit that
    # happened to equal it was taken for a revert and dropped), else the
    # value now in the cell.
    if period not in target_row.manual_edits:
        _first_original = float(_stored_original) if _stored_original is not None else old_value
        target_row.manual_edits[period] = {'original': _first_original, 'new': new_value}
    else:
        target_row.manual_edits[period]['new'] = new_value
        if _stored_original is not None:
            # One baseline per cell: the marker follows the pending store,
            # so the revert check below cannot use a different original.
            target_row.manual_edits[period]['original'] = float(_stored_original)
    # If restored to original, remove the edit tracking entry.
    # Tolerance-based comparison (matching update_value_aux in ui/routes/edits.py)
    # so float round-trips still count as a revert. This single decision drives
    # manual_edits removal, pending_edits removal AND the override-store
    # pop below — all three must stay consistent, or live state diverges from
    # what replay_pending_edits rebuilds after a restart.
    original_val = target_row.manual_edits[period].get('original', old_value)
    is_revert = abs(new_value - original_val) < 1e-9
    if is_revert:
        target_row.manual_edits.pop(period, None)

    if is_l4_starting_stock:
        target_row.starting_stock = float(new_value)
    else:
        target_row.set_value(period, new_value)

    # Keep pending_edits in sync server-side so the edit survives a server restart
    # without needing the frontend's separate /api/sessions/edits/persist call.
    # Every key of this cell becomes one entry (or none, on a revert), and the
    # entry keeps the replay position of the cell's first key: replay applies
    # edits in insertion order, and moving a re-edited cell to the end would
    # change that order.
    if is_revert:
        for _k in _cell_keys:
            _pending.pop(_k, None)
    else:
        # The original is the value before the cell's FIRST edit; with
        # several (stale) keys for one cell, the earliest key's original.
        _baseline = _stored_original if _stored_original is not None else original_val
        _entry = {'original': _baseline, 'new_value': new_value}
        if _cell_keys == [_edit_key] or not _cell_keys:
            _pending[_edit_key] = _entry
        else:
            _rebuilt = {}
            for _k, _v in _pending.items():
                if _k in _cell_keys:
                    if _edit_key not in _rebuilt:
                        _rebuilt[_edit_key] = _entry
                    continue
                _rebuilt[_k] = _v
            _pending.clear()
            _pending.update(_rebuilt)

    if line_type == LineType.MIN_TARGET_STOCK.value:
        target_stock_values = dict(target_row.values)
        recalc_material_subtree(
            current_engine,
            material_number,
            override_root_forecast=False,
            root_override_target_stock_values=target_stock_values,
            preserve_root_l05=True,
            inventory_overrides=sess.get('inventory_overrides'),
        )
        if not defer_recalc:
            recalculate_capacity_and_values(current_engine, sess)

    elif line_type == LineType.DEMAND_FORECAST.value:
        recalc_material_subtree(
            current_engine,
            material_number,
            override_root_forecast=True,
            root_override_target_stock=None,
            preserve_root_l05=True,
            inventory_overrides=sess.get('inventory_overrides'),
        )
        if not defer_recalc:
            recalculate_capacity_and_values(current_engine, sess)

    elif line_type in (LineType.PRODUCTION_PLAN.value, LineType.PURCHASE_RECEIPT.value):
        from modules.bom_engine import BOMEngine
        from modules.inventory_engine import InventoryEngine

        periods_list = current_engine.data.periods

        # Gather current rows (target_row already has new_value applied)
        prod_row  = next((r for r in current_engine.results.get(LineType.PRODUCTION_PLAN.value, [])
                          if r.material_number == material_number), None)
        purch_row = next((r for r in current_engine.results.get(LineType.PURCHASE_RECEIPT.value, [])
                          if r.material_number == material_number), None)
        l05_row   = next((r for r in current_engine.results.get(LineType.MIN_TARGET_STOCK.value, [])
                          if r.material_number == material_number), None)

        # Recalculate this material's own inventory and L06/L07 using fixed manual overrides for edited periods.
        # This avoids silently overwriting the user's manual edit while still refreshing later periods.
        inv_eng = InventoryEngine(current_engine.data)
        fc_row = next(
            (r for r in current_engine.results.get(LineType.DEMAND_FORECAST.value, [])
             if r.material_number == material_number), None
        )
        forecast_vals = dict(fc_row.values) if fc_row else {p: 0.0 for p in periods_list}

        mat_l02 = [r for r in current_engine.results.get(LineType.DEPENDENT_DEMAND.value, [])
                   if r.material_number == material_number]
        dep_demand_agg = {p: 0.0 for p in periods_list}
        dep_demand_by_parent = {}
        for r in mat_l02:
            parent = r.aux_column
            if parent:
                dep_demand_by_parent[parent] = dict(r.values)
                for p in periods_list:
                    dep_demand_agg[p] = dep_demand_agg.get(p, 0.0) + r.values.get(p, 0.0)

        _inventory_overrides = sess.get('inventory_overrides') or {}
        _stored_initial_stock = _inventory_overrides.get(material_number)
        if _stored_initial_stock is not None:
            _stored_initial_stock = float(_stored_initial_stock)
        inv_result = inv_eng.calculate_for_material(
            material_number,
            forecast_vals,
            dep_demand_agg,
            dep_demand_by_parent,
            override_target_stock_values=dict(l05_row.values) if l05_row else None,
            fixed_production_plan=fixed_manual_values(prod_row),
            fixed_purchase_receipt=fixed_manual_values(purch_row),
            # An edited starting stock survives a plan edit on the same
            # material (BUGS.md M18); None keeps the workbook stock.
            override_initial_stock=_stored_initial_stock,
        )

        inv_line_types = [
            LineType.TOTAL_DEMAND.value, LineType.INVENTORY.value,
            LineType.MIN_TARGET_STOCK.value, LineType.PRODUCTION_PLAN.value,
            LineType.PURCHASE_RECEIPT.value, LineType.PURCHASE_PLAN.value,
        ]
        # Preserve manual_edits markers for L06/L07 across the rebuild â€” otherwise
        # a subsequent edit would forget prior edited months and recompute them heuristically.
        prior_prod_edits = dict(prod_row.manual_edits) if prod_row and getattr(prod_row, 'manual_edits', None) else {}
        prior_purch_edits = dict(purch_row.manual_edits) if purch_row and getattr(purch_row, 'manual_edits', None) else {}
        for row in inv_result['rows']:
            if row.line_type == LineType.MIN_TARGET_STOCK.value and l05_row:
                row.values = dict(l05_row.values)
                row.manual_edits = dict(l05_row.manual_edits)
            elif row.line_type == LineType.PRODUCTION_PLAN.value and prior_prod_edits:
                row.manual_edits = prior_prod_edits
            elif row.line_type == LineType.PURCHASE_RECEIPT.value and prior_purch_edits:
                row.manual_edits = prior_purch_edits
        order = _calc_order(current_engine.data)
        _put_inventory_rows(current_engine, material_number, inv_line_types, inv_result['rows'], order)

        if inv_result['production_plan'] is not None:
            current_engine.all_production_plans[material_number] = inv_result['production_plan']
        else:
            current_engine.all_production_plans.pop(material_number, None)
        if inv_result['purchase_receipt'] is not None:
            current_engine.all_purchase_receipts[material_number] = inv_result['purchase_receipt']
        else:
            current_engine.all_purchase_receipts.pop(material_number, None)

        # Rebuild L08 dependent requirements from the (now updated) production plan
        bom_eng = BOMEngine(current_engine.data)
        children_demand = {}
        dr_rows = []
        prod_row = next((r for r in current_engine.results.get(LineType.PRODUCTION_PLAN.value, [])
                          if r.material_number == material_number), None)
        if prod_row is not None:
            children_demand = bom_eng.compute_dependent_requirements(
                material_number, dict(prod_row.values)
            )
            if children_demand:
                dr_rows = bom_eng.create_dependent_requirements_rows(material_number, children_demand)
        _put_dependency_rows(current_engine, material_number, dr_rows, None, None, order)

        # Propagate to child materials: refresh direct L02 links from edited parent
        for child_mat, child_period_demand in children_demand.items():
            if _inactive(current_engine, child_mat):
                continue              # zoals een volledige doorrekening: geen regels
            child_l02_new = bom_eng.create_dependent_demand_rows(
                child_mat, {material_number: child_period_demand}
            )
            _put_dependency_rows(current_engine, material_number, None, child_mat, child_l02_new, order)

        # Full downstream cascade: recalculate every affected child (and deeper levels)
        inv_eng = InventoryEngine(current_engine.data)
        from ui.cascade import cascade_descendants, material_count
        cascade_descendants(
            children_demand,
            lambda child_mat: recalc_one_material(
                current_engine, child_mat, inv_eng, bom_eng, periods_list,
                override_forecast=False, inventory_overrides=_inventory_overrides),
            material_count(current_engine), root=material_number)

        if not defer_recalc:
            recalculate_capacity_and_values(current_engine, sess)

    elif line_type == LineType.INVENTORY.value:
        # L4: only the starting stock is editable. Period values are derived.
        if period != 'starting_stock':
            resp = jsonify({
                'error': "Only starting stock is editable for L4 — period must be 'starting_stock'"
            })
            resp.status_code = 403
            return resp
        if is_revert:
            # Pop instead of writing the original back: a leftover override
            # would keep the starting stock pinned on the live engine while a
            # restart (replaying from pending_edits) leaves it unpinned.
            sess.get('inventory_overrides', {}).pop(material_number, None)
        else:
            sess.setdefault('inventory_overrides', {})[material_number] = float(new_value)
        # The value did just change (back); downstream lines must recompute.
        recalc_material_subtree(
            current_engine,
            material_number,
            override_initial_stock=float(new_value),
            preserve_root_l05=True,
            inventory_overrides=sess.get('inventory_overrides'),
        )
        if not defer_recalc:
            recalculate_capacity_and_values(current_engine, sess)

    elif line_type in (
        LineType.CAPACITY_UTILIZATION.value,
        LineType.AVAILABLE_CAPACITY.value,
        LineType.SHIFT_AVAILABILITY.value,
    ):
        _set_or_pop_capacity_override(sess, line_type, material_number, period, new_value, is_revert)
        if not defer_recalc:
            recalculate_capacity_and_values(current_engine, sess)

    elif line_type == LineType.FTE_REQUIREMENTS.value:
        # L12 is a leaf for planning (only ValuePlanningEngine reads it).
        # CapacityEngine._apply_user_overrides re-applies the override on every
        # recalc, so re-running capacity here is safe and ensures all paths funnel
        # through the same recalc — slightly more work, but consistent.
        _set_or_pop_capacity_override(sess, line_type, material_number, period, new_value, is_revert)
        if not defer_recalc:
            recalculate_capacity_and_values(current_engine, sess)

    else:
        if not defer_recalc:
            recalculate_value_results(current_engine, sess)

    restore_manual_edits_from_pending(current_engine, sess)

    delta_pct = round((new_value - original_val) / abs(original_val) * 100, 2) if original_val != 0 else 0.0
    if defer_recalc:
        # Batch path: skip the expensive full-results payload per cell; the
        # caller responds once with the final engine state after its recalc.
        return jsonify({
            'success': True,
            'edit_meta': {
                'old_value': old_value,
                'new_value': new_value,
                'original_value': original_val,
                'delta_pct': delta_pct,
            },
        })
    results_dict = {lt: [row_payload(r) for r in rs] for lt, rs in current_engine.results.items()}
    value_results_dict = {lt: [row_payload(r) for r in rs] for lt, rs in current_engine.value_results.items()}
    consolidation = [row_payload(r) for r in current_engine.value_results.get(LineType.CONSOLIDATION.value, [])]
    return jsonify({
        'success': True,
        'results': results_dict,
        'value_results': value_results_dict,
        'consolidation': consolidation,
        'edit_meta': {
            'old_value': old_value,
            'new_value': new_value,
            'original_value': original_val,
            'delta_pct': delta_pct,
        },
    })
