"""Units and additives decided in the upload check (docs/wizard-aanpassingen.md, UE-numbers).

A unit decision is a property of the component, for the whole installation.
Pinned here: a factor other than kg -> ton (an IBC of 1,200 kg, litres of
process water), who decided and why, a decision taken back, the refusal of a
decision that cannot be applied instead of an answer that says 'saved', and
what the check shows the planner to decide with.
"""

import pytest

from modules.models import BOMItem
from modules.uom_guard import analyze_bom
from ui import uom_store, upload_check

pytestmark = pytest.mark.no_fixture


@pytest.fixture(autouse=True)
def store(tmp_path):
    uom_store.set_store_path(tmp_path / 'uom_overrides.json')
    yield
    uom_store.set_store_path(tmp_path / 'gone.json')


def item(parent, component, qty, name='', pv='1'):
    return BOMItem(parent_material=parent, parent_name=f'{parent} naam', component_material=component,
                   component_name=name or f'{component} naam', quantity_per=qty, production_version=pv,
                   plant='NLK1', bill_of_material='1')


# ---------------------------------------------------------------------------
# The store: any factor, with who and why; taken back cleanly
# ---------------------------------------------------------------------------

def test_UE02_an_ibc_of_1200_kg_is_kept_with_its_factor_and_label():
    uom_store.record_decisions([{'component': 'OMNIVAAT', 'action': 'convert', 'factor': 1 / 1200,
                                 'label': 'IBC van 1.200 kg', 'by': 'S. Planner',
                                 'at': '2026-11-21T18:00:00'}])

    assert uom_store.get_confirmed_overrides() == {'OMNIVAAT': pytest.approx(1 / 1200)}
    assert uom_store.get_notes() == {'OMNIVAAT': {'label': 'IBC van 1.200 kg', 'by': 'S. Planner',
                                                  'at': '2026-11-21T18:00:00'}}


def test_the_note_survives_a_restart_and_goes_with_the_decision(tmp_path):
    uom_store.record_decisions([{'component': 'WATER', 'action': 'convert', 'factor': 0.001,
                                 'label': 'liter water naar ton', 'by': 'S. Planner'}])
    uom_store.set_store_path(tmp_path / 'uom_overrides.json')        # a fresh process
    assert uom_store.get_notes()['WATER']['label'] == 'liter water naar ton'

    uom_store.record_decisions([{'component': 'WATER', 'action': 'dismiss', 'by': 'B. Planner'}])
    assert uom_store.get_notes() == {'WATER': {'by': 'B. Planner'}}

    uom_store.record_decisions([{'component': 'WATER', 'action': 'clear'}])
    assert uom_store.get_notes() == {} and uom_store.get_confirmed_overrides() == {}


@pytest.mark.parametrize('decision, message', [
    ({'component': 'A', 'action': 'convert', 'factor': 0}, 'geen getal groter dan 0'),
    ({'component': 'A', 'action': 'convert', 'factor': 1}, 'verschillend van 1'),
    ({'component': 'A', 'action': 'convert', 'factor': float('nan')}, 'groter dan 0'),
    ({'component': 'A', 'action': 'convert', 'factor': 'abc'}, 'groter dan 0'),
    ({'component': '', 'action': 'convert'}, 'component ontbreekt'),
    ({'component': 'A', 'action': 'omrekenen'}, 'onbekende keuze'),
    ({'component': 'A', 'action': 'convert', 'factor': 0.001, 'label': 'x' * 81}, 'label moet tekst'),
    ({'component': 'A', 'action': 'dismiss', 'by': 5}, 'by moet tekst'),
])
def test_UE09_a_decision_that_cannot_be_applied_is_named(decision, message):
    problems = uom_store.decision_problems([decision])

    assert len(problems) == 1 and message in problems[0]


# ---------------------------------------------------------------------------
# What the check shows to decide with
# ---------------------------------------------------------------------------

def test_UE10_a_suspect_names_the_recipes_where_the_same_component_balances():
    bom = [item('SLURRY1', 'POLYMEER', 3.0), item('SLURRY1', 'BASIS', 1.0),        # 3 kg/t as 3
           item('POEDER', 'POLYMEER', 0.002), item('POEDER', 'BASIS2', 1.0)]       # in tons here

    suspects, _warnings = analyze_bom(bom)

    assert [s.component_material for s in suspects] == ['POLYMEER']
    entry = suspects[0].to_dict()
    assert [r['parent_material'] for r in entry['recipes']] == ['SLURRY1']
    assert [(r['parent_material'], r['ratio']) for r in entry['other_recipes']] == [('POEDER', 0.002)]


def test_UE05_a_recipe_warning_carries_its_components_largest_first():
    bom = [item('MIX', 'A', 1.0), item('MIX', 'B', 0.7)]          # 1.7: implausible, no suspect

    suspects, warnings = analyze_bom(bom)

    assert suspects == []
    assert [(c['component_material'], c['ratio']) for c in warnings[0].to_dict()['components']] == [
        ('A', 1.0), ('B', 0.7)]


def test_UE07_the_check_shows_who_decided_what_for_the_components_of_this_bom():
    uom_store.record_decisions([
        {'component': 'OMNIVAAT', 'action': 'convert', 'factor': 1 / 1200, 'label': 'IBC',
         'by': 'S. Planner'},
        {'component': 'WATER', 'action': 'dismiss', 'by': 'B. Planner'},
        {'component': 'ELDERS', 'action': 'convert', 'factor': 0.001, 'by': 'X'},   # not in this BOM
    ])
    suspect_water = type('S', (), {'component_material': 'WATER',
                                   'to_dict': lambda self: {'component_material': 'WATER',
                                                            'recipes': []}})()
    loader = type('L', (), {'uom_suspects': [suspect_water],
                            'uom_overrides_applied': [('OMNIVAAT', 1 / 1200, 3), ('ELDERS', 0.001, 0)],
                            'uom_double_warnings': [], 'uom_recipe_warnings': []})()

    state = upload_check.uom_state(loader, uom_store.get_dismissed(), uom_store.get_notes())

    assert state['open'] == {}
    assert [s['component_material'] for s in state['dismissed']] == ['WATER']
    assert state['applied'] == {'OMNIVAAT': pytest.approx(1 / 1200)}
    assert state['notes'] == {'OMNIVAAT': {'label': 'IBC', 'by': 'S. Planner'},
                              'WATER': {'by': 'B. Planner'}}
    payload = upload_check.uom_payload(state)
    assert payload['dismissed'] == state['dismissed'] and payload['notes'] == state['notes']


def test_UE05_a_recipe_whose_rows_all_carry_a_mass_unit_is_judged_too():
    """Two tonnes of input per tonne of output, every row in TO: no component is
    suspect, but the recipe is implausible and the planner must see it."""
    bom = [item('MIX', 'A', 1.2), item('MIX', 'B', 0.8)]
    for row in bom:
        row.component_uom = 'TO'

    suspects, warnings = analyze_bom(bom)

    assert suspects == []
    assert [(w.parent_material, w.total_ratio) for w in warnings] == [('MIX', pytest.approx(2.0))]


def test_UE10_a_recipe_where_the_component_carries_its_own_mass_unit_is_named_too():
    bom = [item('SLURRY1', 'POLYMEER', 3.0), item('SLURRY1', 'BASIS', 1.0),
           item('POEDER', 'POLYMEER', 0.002), item('POEDER', 'BASIS2', 1.0)]
    for row in bom[2:]:
        row.component_uom = 'TO'

    suspects, _warnings = analyze_bom(bom)

    assert [(r['parent_material'], r['ratio']) for r in suspects[0].to_dict()['other_recipes']] == [
        ('POEDER', 0.002)]


def test_UE05_an_all_tonnes_recipe_warning_carries_its_components():
    bom = [item('MIX', 'A', 1.2), item('MIX', 'B', 0.8)]
    for row in bom:
        row.component_uom = 'TO'

    _suspects, warnings = analyze_bom(bom)

    assert [c['component_material'] for c in warnings[0].to_dict()['components']] == ['A', 'B']
