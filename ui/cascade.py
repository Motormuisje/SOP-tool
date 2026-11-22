"""Cascade helpers for PAP and planning edits."""


def material_count(current_engine) -> int:
    """How many materials the engine plans: the bound on recalculating one of them."""
    return len(getattr(current_engine.data, 'materials', None) or ())


def cascade_descendants(children, recalc_child, limit, root=None):
    """Recalculate every descendant of a changed material, each after all its parents.

    `children` are the materials whose dependent demand just changed;
    `recalc_child(material)` recalculates one and returns its own children. A
    material that is reached again through another parent is recalculated
    again, after that parent: recalculated once on the first path only (as
    before), a component fed by two parents kept the inventory and purchase
    plan of the first parent's demand while its demand rows showed both, and
    the plan no longer balanced. `limit` bounds how often one material is
    recalculated (the number of materials: more than that is a cycle in the
    BOM, which is then left as it is). `root`, the changed material itself,
    is never recalculated here: it holds the edit.
    """
    queue = [material for material in dict.fromkeys(children) if material != root]
    runs = {}
    while queue:
        material = queue.pop(0)
        runs[material] = runs.get(material, 0) + 1
        if runs[material] > max(1, limit):
            continue
        for child in recalc_child(material):
            if child != root and child not in queue:
                queue.append(child)


def recalc_pap_material(current_engine, material_number, recalc_one_material_fn):
    """Re-run inventory + full BOM cascade for a PAP material change.
    Every child (and grandchild, etc.) gets its inventory recalculated after its
    dependent demand is updated -- not just L02/L03."""
    from modules.inventory_engine import InventoryEngine
    from modules.bom_engine import BOMEngine

    inv_eng = InventoryEngine(current_engine.data)
    bom_eng = BOMEngine(current_engine.data)
    periods_list = current_engine.data.periods

    # Recalculate the PAP material itself (override_forecast keeps the PAP split intact)
    children_demand = recalc_one_material_fn(
        current_engine, material_number, inv_eng, bom_eng, periods_list,
        override_forecast=True,
    )

    cascade_descendants(
        children_demand,
        lambda child_mat: recalc_one_material_fn(
            current_engine, child_mat, inv_eng, bom_eng, periods_list, override_forecast=False),
        material_count(current_engine), root=material_number)


def finish_pap_recalc(current_engine, sess, recalculate_capacity_and_values_fn):
    """Run capacity + value engines after a PAP fraction change."""
    recalculate_capacity_and_values_fn(current_engine, sess)
