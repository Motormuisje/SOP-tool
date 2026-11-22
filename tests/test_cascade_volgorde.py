"""A component fed by more than one parent is recalculated after each of them.

Found 2026-11-22 by the inventory-balance invariant on the Winterswijk
workbook: after a plan edit, manganese ore (fed by two parents on different
levels) kept the inventory and purchase plan of the first parent's demand
while its demand rows showed both, 19.8 t apart. The cascade recalculated
every descendant once, on the first path that reached it.
"""

import pytest

from modules.models import LineType as L
from tests.test_rekenkern_invarianten import inventory_balance_breaks, total_demand_breaks
from ui.cascade import cascade_descendants
from ui.volume_change import apply_volume_change

DIAMOND = {'A': ['B', 'C'], 'B': ['D'], 'C': ['B'], 'D': []}      # B is fed by A and by C


def run(children_of, start, root=None, limit=50):
    order = []

    def recalc(material):
        order.append(material)
        return {child: {} for child in children_of[material]}

    cascade_descendants(start, recalc, limit, root=root)
    return order


def test_a_component_is_recalculated_again_after_a_parent_that_comes_later():
    order = run(DIAMOND, DIAMOND['A'], root='A')

    assert order.index('C') < len(order) - 1 - order[::-1].index('B')     # the last B comes after C
    assert order[-1] == 'D' and order.index('D') > order.index('B')        # and D after the last B
    assert order.count('C') == 1


def test_every_material_ends_after_all_its_parents():
    tree = {'R': ['X', 'Y', 'Z'], 'X': ['Q'], 'Y': ['X', 'Q'], 'Z': ['Y'], 'Q': []}

    order = run(tree, tree['R'], root='R')

    last = {material: len(order) - 1 - order[::-1].index(material) for material in set(order)}
    for parent, children in tree.items():
        for child in children:
            if parent != 'R':
                assert last[child] > last[parent], (parent, child, order)


def test_the_edited_material_itself_is_never_recalculated_by_the_cascade():
    loop = {'A': ['B'], 'B': ['A', 'C'], 'C': []}

    assert 'A' not in run(loop, loop['A'], root='A')


def test_a_cycle_in_the_bom_ends():
    loop = {'A': ['B'], 'B': ['C'], 'C': ['B']}

    order = run(loop, loop['A'], root='A', limit=3)

    assert order.count('B') <= 4 and order.count('C') <= 4


def test_nothing_to_cascade_is_nothing_done():
    assert run(DIAMOND, [], root='A') == []


def multi_parent_edits(engine):
    """(material, month) of forecast cells whose BOM subtree holds a component with two parents in it."""
    children = {}
    for item in engine.data.bom:
        children.setdefault(item.parent_material, set()).add(item.component_material)

    def subtree(material):
        seen, todo = set(), [material]
        while todo:
            for child in children.get(todo.pop(), ()):
                if child not in seen:
                    seen.add(child)
                    todo.append(child)
        return seen

    found = []
    for row in engine.results.get(L.DEMAND_FORECAST.value, []):
        inside = subtree(row.material_number) | {row.material_number}
        shared = [c for c in inside if sum(1 for p in inside if c in children.get(p, ())) > 1]
        months = [m for m in engine.data.periods if m in row.values]
        if shared and months:
            found.append((row.material_number, months[0]))
    return found


def test_the_plan_balances_after_an_edit_above_a_component_with_two_parents(edit_route_app):
    sess = edit_route_app.make_session()
    engine = sess['engine']
    targets = multi_parent_edits(engine)
    if not targets:
        pytest.skip('this workbook has no component with two parents under one forecast material')

    with edit_route_app.app.app_context():
        for material, month in targets[:6]:
            apply_volume_change(sess, engine, L.DEMAND_FORECAST.value, material, month, 25_000.0)
            assert inventory_balance_breaks(engine) == [], (material, month)
            assert total_demand_breaks(engine) == [], (material, month)
