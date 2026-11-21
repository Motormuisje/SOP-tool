"""Edges of the unit check and the unit store that mutation testing found unguarded.

Measured 2026-11-21 (scratchpad mutation_engine.py on ui/uom_store.py and
modules/uom_guard.py): each test below fails for a change of one operator or
constant that every other test let through. Where a mutant changes nothing a
planner can see (a `return None` that already returned None), it is listed
in docs/wizard-aanpassingen.md as equivalent, not tested.
"""

import json
import math

import pytest

from modules.models import BOMItem
from modules.uom_guard import (
    DEFAULT_FACTOR, FLAG_TOTAL, SUSPECT_TOTAL, analyze_bom,
)
from ui import uom_store

pytestmark = pytest.mark.no_fixture


@pytest.fixture(autouse=True)
def store(tmp_path):
    uom_store.set_store_path(tmp_path / 'uom_overrides.json')
    yield tmp_path / 'uom_overrides.json'
    uom_store.set_store_path(tmp_path / 'weg.json')


def item(parent, component, qty, uom=None, pv='1', bom='1', coproduct=False):
    return BOMItem(parent_material=parent, parent_name=f'{parent} naam', component_material=component,
                   component_name=f'{component} naam', quantity_per=qty, production_version=pv,
                   plant='NLK1', bill_of_material=bom, component_uom=uom, is_coproduct=coproduct)


# ---------------------------------------------------------------------------
# The unit check: its bounds, exactly on them
# ---------------------------------------------------------------------------

def test_a_recipe_exactly_on_the_flag_bound_is_warned_about_not_pointed_at():
    suspects, warnings = analyze_bom([item('MIX', 'A', 1.0), item('MIX', 'B', 1.0)])

    assert FLAG_TOTAL == 2.0
    assert suspects == []
    assert [(w.parent_material, w.total_ratio) for w in warnings] == [('MIX', 2.0)]


def test_a_remainder_exactly_on_the_suspect_bound_is_no_warning():
    """1000 kg as tonnes plus 0.5 t: converted, the recipe holds 1.5 t per t."""
    bom = [item('MIX', 'A', 1000.0), item('MIX', 'T', 0.5, uom='TO')]

    suspects, warnings = analyze_bom(bom)

    assert SUSPECT_TOTAL == 1.5 and 1000.0 * DEFAULT_FACTOR + 0.5 == 1.5
    assert [s.component_material for s in suspects] == ['A']
    assert warnings == []


def test_a_recipe_of_one_component_that_stays_implausible_is_named():
    suspects, warnings = analyze_bom([item('MIX', 'A', 10000.0)])

    assert [s.component_material for s in suspects] == ['A']
    assert [(w.parent_name, w.residual_ratio) for w in warnings] == [('MIX naam', pytest.approx(10.0))]


def test_the_other_recipes_of_a_suspect_carry_their_own_production_version():
    bom = [item('SLURRY', 'POLYMEER', 3.0), item('SLURRY', 'BASIS', 1.0),
           item('POEDER', 'POLYMEER', 0.002, pv='2', bom='7'), item('POEDER', 'BASIS2', 1.0, pv='2', bom='7')]

    suspects, _warnings = analyze_bom(bom)

    assert [(r.parent_material, r.production_version) for r in suspects[0].other_recipes] == [('POEDER', '2')]


def test_a_row_of_quantity_zero_is_no_component_of_the_recipe():
    bom = [item('MIX', 'A', 1.2, uom='TO'), item('MIX', 'B', 0.8, uom='TO'), item('MIX', 'Z', 0.0)]

    suspects, warnings = analyze_bom(bom)

    assert suspects == []
    assert [c['component_material'] for c in warnings[0].to_dict()['components']] == ['A', 'B']


def test_a_coproduct_raises_the_output_the_recipe_is_judged_against_by_its_own_quantity():
    """Output 1 + 1 coproduct = 2: 3.5 t of input is implausible (above 1.5 x 2), not suspect."""
    bom = [item('ZEEF', 'A', 3.5), item('ZEEF', 'REST', -1.0, coproduct=True)]

    suspects, warnings = analyze_bom(bom)

    assert suspects == []
    assert [(w.parent_material, w.total_ratio) for w in warnings] == [('ZEEF', 3.5)]


# The greedy pick itself, with bounds that floats hold exactly (upper, lower, factor).
@pytest.mark.parametrize('items, trusted, bounds, flagged, remaining', [
    # stops as soon as the remainder is on the upper bound: B is not converted
    ([('A', 2.0), ('B', 1.0)], 0.0, (2.0, 0.5, 0.5), ['A'], 2.0),
    # a conversion that lands exactly on the lower bound is allowed
    ([('A', 2.0)], 0.0, (0.4, 0.5, 0.25), ['A'], 0.5),
    # ends exactly on the upper bound: nothing is taken back
    ([('A', 1.0)], 0.5, (1.0, 0.25, 0.5), ['A'], 1.0),
    # still too high: a line exactly as large as the upper bound is taken back
    ([('A', 1.0)], 1.0, (1.0, 0.25, 0.5), [], 2.0),
])
def test_the_greedy_pick_on_its_bounds(items, trusted, bounds, flagged, remaining):
    from modules.uom_guard import _flag_recipe
    upper, lower, factor = bounds
    rows = [item('MIX', code, qty) for code, qty in items]

    picked, left = _flag_recipe(rows, trusted, upper, lower, factor)

    assert [i.component_material for i in picked] == flagged
    assert left == remaining


# ---------------------------------------------------------------------------
# The unit store
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('key, limit', [('label', uom_store.MAX_LABEL), ('by', uom_store.MAX_NOTE_TEXT),
                                        ('at', uom_store.MAX_NOTE_TEXT)])
def test_a_note_text_exactly_at_its_limit_is_accepted_one_more_is_not(key, limit):
    decision = {'component': 'A', 'action': 'convert', 'factor': 0.001}

    assert uom_store.decision_problems([dict(decision, **{key: 'x' * limit})]) == []
    assert len(uom_store.decision_problems([dict(decision, **{key: 'x' * (limit + 1)})])) == 1


@pytest.mark.parametrize('batch', [{'component': 'A'}, 'A', None, 5])
def test_a_batch_that_is_no_list_is_one_problem(batch):
    assert uom_store.decision_problems(batch) == ['De beslissingen zijn geen lijst.']


@pytest.mark.parametrize('decision', [{'component': 'A', 'action': 'convert'},
                                      {'component': 'A', 'action': 'convert', 'factor': None}])
def test_a_conversion_without_a_factor_is_kg_to_tonnes(decision):
    """The contract of the earlier page, which sent no factor."""
    stored = uom_store.record_decisions([decision])

    assert stored['overrides'] == {'A': DEFAULT_FACTOR}
    assert uom_store.get_confirmed_overrides() == {'A': DEFAULT_FACTOR}


@pytest.mark.parametrize('factor, kept', [(1, False), (1.0, False), (0, False), (-0.5, False),
                                          (math.nan, False), (math.inf, False), ('abc', False),
                                          (2, True), (0.5, True)])
def test_the_store_itself_skips_a_factor_it_cannot_apply(factor, kept):
    uom_store.record_decisions([{'component': 'A', 'action': 'convert', 'factor': factor}])

    assert uom_store.get_confirmed_overrides() == ({'A': float(factor)} if kept else {})


def test_a_second_batch_keeps_the_notes_of_the_first():
    uom_store.record_decisions([{'component': 'A', 'action': 'convert', 'factor': 0.001,
                                 'label': 'kg naar ton', 'by': 'S. Planner'}])
    uom_store.record_decisions([{'component': 'B', 'action': 'dismiss', 'by': 'B. Planner'}])

    assert uom_store.get_notes() == {'A': {'label': 'kg naar ton', 'by': 'S. Planner'},
                                     'B': {'by': 'B. Planner'}}


def test_a_decision_without_a_name_or_label_leaves_no_empty_note():
    uom_store.record_decisions([{'component': 'A', 'action': 'convert', 'factor': 0.001}])

    assert uom_store.get_notes() == {}
    assert 'A' not in json.loads(uom_store.get_store_path().read_text(encoding='utf-8'))['notes']


def test_record_decisions_answers_with_the_state_it_stored():
    answer = uom_store.record_decisions([
        {'component': 'A', 'action': 'convert', 'factor': 0.25, 'by': 'S'},
        {'component': 'B', 'action': 'dismiss'}])

    assert answer == {'overrides': {'A': 0.25}, 'dismissed': {'B': True}, 'notes': {'A': {'by': 'S'}}}
    assert answer['overrides'] == uom_store.get_confirmed_overrides()
    assert answer['dismissed'] == uom_store.get_dismissed()


def test_reading_a_store_skips_every_factor_that_cannot_apply(store):
    """A store written by an earlier version, or by hand: NaN, 0, a negative number,
    1 and text would each change the BOM wrongly on every rebuild."""
    store.write_text(json.dumps({'overrides': {'NAN': math.nan, 'NUL': 0, 'NEG': -1, 'EEN': 1,
                                               'TEKST': 'x', 'TWEE': 2.0, 'KG': 0.001}}),
                     encoding='utf-8')
    uom_store.set_store_path(store)

    assert uom_store.get_confirmed_overrides() == {'TWEE': 2.0, 'KG': 0.001}


def test_reading_a_store_keeps_only_the_notes_of_decided_components(store):
    store.write_text(json.dumps({
        'overrides': {'KG': 0.001}, 'dismissed': {'LATEN': True},
        'notes': {'KG': {'label': 'kg naar ton', 'by': 'S'}, 'LATEN': {'by': 'B'},
                  'WEG': {'by': 'niemand beslist hierover'}, 'KAPOT': 'geen object'}}), encoding='utf-8')
    uom_store.set_store_path(store)

    assert uom_store.get_notes() == {'KG': {'label': 'kg naar ton', 'by': 'S'}, 'LATEN': {'by': 'B'}}


@pytest.mark.parametrize('content', ['[1, 2]', '{kapot', '"tekst"'])
def test_a_store_that_is_no_object_reads_as_empty(store, content):
    store.write_text(content, encoding='utf-8')

    record = uom_store._read_store(store)

    assert record == {'overrides': {}, 'dismissed': {}, 'notes': {}}
