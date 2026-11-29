"""De volgorde met de minste omsteltijd, en het verschil ermee op het bord.

``modules/changeover_order.py`` zoekt per machine de volgorde van producten met
de minste omsteluren. Het machine-inzetbord toont hoeveel de gekozen volgorde
daarboven ligt (``ideal`` per machine, ``vs_ideal_hours`` per maand).
"""

import itertools
import random

import pytest

from modules import changeover_order
from tests.test_changeover_matrix import PERIOD, _board

pytestmark = pytest.mark.no_fixture


def _random_case(seed, max_products=6):
    rnd = random.Random(seed)
    products = ['P%d' % i for i in range(rnd.randint(2, max_products))]
    months = [(rnd.choice([1.0, 1.0, 1.0, 0.5, 2.0, 0.0]),
               tuple(rnd.sample(products, rnd.randint(1, len(products)))))
              for _ in range(rnd.randint(1, 5))]
    own = {}
    for _ in range(rnd.randint(0, len(products) * 2)):
        source, target = rnd.sample(products, 2)
        own[(source, target)] = rnd.choice([0.0, 0.25, 0.5, 2.0, 3.0, 4.0])
    return products, months, (lambda source, target: own.get((source, target), 1.0))


@pytest.mark.parametrize('seed', range(80))
def test_best_order_is_the_cheapest_of_all_orders(seed):
    products, months, hours = _random_case(seed)
    order, value, proven = changeover_order.best_order(products, months, hours)
    cheapest = min(changeover_order.order_hours(candidate, months, hours)
                   for candidate in itertools.permutations(products))
    assert proven and sorted(order) == sorted(products)
    assert value == pytest.approx(cheapest, abs=1e-9)
    assert changeover_order.order_hours(order, months, hours) == pytest.approx(value, abs=1e-9)
    # Dezelfde vraag geeft hetzelfde antwoord, ook zonder het geheugen van de vorige keer.
    changeover_order._cache.clear()
    assert changeover_order.best_order(products, months, hours) == (order, value, proven)


def test_best_order_keeps_the_start_order_when_nothing_is_gained():
    months = [(1.0, ('A', 'B', 'C'))]
    flat = lambda source, target: 2.0                                        # noqa: E731
    one_cheap = lambda source, target: 0.5 if (source, target) == ('A', 'B') else 2.0   # noqa: E731
    assert changeover_order.best_order(['C', 'A', 'B'], months, flat) == (['C', 'A', 'B'], 4.0, True)
    assert not changeover_order.order_matters(months, flat)
    assert changeover_order.order_matters(months, one_cheap)
    # Een maand die niet telt (gewicht 0) maakt de volgorde niet belangrijk.
    assert not changeover_order.order_matters([(0.0, ('A', 'B', 'C'))], one_cheap)
    assert changeover_order.best_order(['A'], months, flat) == (['A'], 0.0, True)
    assert changeover_order.best_order([], months, flat) == ([], 0.0, True)


def test_best_order_says_so_when_the_search_was_cut_short():
    found = None
    for seed in range(300):                       # een geval dat niet meteen bewezen is
        products, months, hours = _random_case(seed, max_products=9)
        if len(products) < 8:
            continue
        changeover_order._cache.clear()
        full = changeover_order.best_order(products, months, hours)
        changeover_order._cache.clear()
        short = changeover_order.best_order(products, months, hours, budget=3)
        if full[2] and not short[2]:
            found = (products, months, hours, full, short)
            break
    assert found is not None, 'geen geval gevonden waarin het budget op raakt'
    products, months, hours, full, short = found
    assert sorted(short[0]) == sorted(products)
    assert short[1] >= full[1] - 1e-9             # nooit beter dan het bewezen optimum
    assert changeover_order.order_hours(short[0], months, hours) == pytest.approx(short[1])


def test_a_big_machine_gets_an_answer_within_the_budget():
    """17 producten, 12 maanden, 40 eigen tijden: geen bewijs, wel een volgorde
    die minstens zo goed is als de startvolgorde, en binnen het rekenbudget."""
    import time
    rnd = random.Random(7)
    products = ['P%02d' % i for i in range(17)]
    months = [(1.0, tuple(rnd.sample(products, rnd.randint(11, 17)))) for _ in range(12)]
    own = {}
    while len(own) < 40:
        source, target = rnd.sample(products, 2)
        own[(source, target)] = rnd.choice([0.0, 0.25, 0.5, 3.0, 4.0])
    hours = lambda source, target: own.get((source, target), 1.0)           # noqa: E731
    changeover_order._cache.clear()
    started = time.perf_counter()
    order, value, _proven = changeover_order.best_order(products, months, hours)
    assert time.perf_counter() - started < 20
    assert sorted(order) == products
    assert value <= changeover_order.order_hours(products, months, hours) + 1e-9
    assert changeover_order.order_hours(order, months, hours) == pytest.approx(value)


def test_families_that_change_over_cheaply_are_grouped_and_that_is_proven():
    """Zo vult een planner de tabel: binnen een productfamilie een korte tijd,
    en na één familie een lange (reinigen). 17 producten, 12 maanden. De
    volgorde zet de families bij elkaar en de te reinigen familie achteraan, en
    de ondergrens van de boom bewijst dat het niet beter kan."""
    families = ['ATH'] * 8 + ['Ben'] * 2 + ['Dol'] * 3 + ['BC'] * 2 + ['Ca'] * 2
    products = ['%s%d' % (family, i) for i, family in enumerate(families)]
    family_of = dict(zip(products, families))

    def hours(source, target):
        if family_of[source] == family_of[target]:
            return 0.25
        return 2.0 if family_of[source] == 'Ben' else 1.0

    rnd = random.Random(3)
    months = [(1.0, tuple(rnd.sample(products, rnd.randint(9, 15)))) for _ in range(12)]
    changeover_order._cache.clear()
    order, value, proven = changeover_order.best_order(rnd.sample(products, len(products)), months, hours)
    assert proven
    assert value == pytest.approx(changeover_order._Problem(products, months, hours).floor())
    runs = [family for family, _group in itertools.groupby(family_of[p] for p in order)]
    assert len(runs) == 5 and runs[-1] == 'Ben'        # elke familie aaneengesloten, Bentonite laatst


@pytest.mark.parametrize('seed', range(40))
def test_the_floor_never_exceeds_the_cheapest_order(seed):
    """Een ondergrens die te hoog ligt, zou een volgorde 'ideaal' noemen die het niet is."""
    products, months, hours = _random_case(1000 + seed, max_products=7)
    cheapest = min(changeover_order.order_hours(candidate, months, hours)
                   for candidate in itertools.permutations(products))
    assert changeover_order._Problem(products, months, hours).floor() <= cheapest + 1e-9


def test_the_board_shows_how_far_the_sequence_is_from_the_ideal_one():
    # PA-PB kost 0,5 u, PC-PA kost 6 u, al het andere 2 u (de machinetijd).
    transitions = {'MA': {'PA': {'PB': 0.5}, 'PC': {'PA': 6.0}}}
    default, out = _board(transitions)
    assert default['ideal']['is_ideal'] and default['ideal']['proven']
    assert default['ideal']['sequence'] == ['PA', 'PB', 'PC']
    assert default['ideal']['extra_hours'] == 0.0 and default['ideal']['extra_cost'] == 0.0
    assert out['totals']['horizon']['extra_hours'] == 0.0
    periods = out['periods']

    moved, out2 = _board(transitions, {'changeover_sequences': {'MA': ['PC', 'PA', 'PB']}})
    ideal = moved['ideal']
    assert not ideal['is_ideal'] and ideal['sequence'] == ['PA', 'PB', 'PC']
    assert moved['per_period'][PERIOD]['vs_ideal_hours'] == 4.0           # 6,5 u tegen 2,5 u
    assert ideal['extra_hours'] == pytest.approx(4.0 * len(periods))
    assert ideal['extra_cost'] == pytest.approx(400.0 * len(periods))
    assert ideal['changeover_hours'] == default['total']['changeover_hours']
    assert ideal['cost'] == default['total']['cost']
    assert (moved['total']['changeover_hours'] - ideal['changeover_hours']
            == pytest.approx(ideal['extra_hours']))
    assert out2['totals']['horizon']['extra_hours'] == ideal['extra_hours']
    assert out2['totals']['horizon']['extra_cost'] == ideal['extra_cost']
    # De ideale volgorde toepassen geeft precies het ideaal.
    applied, _ = _board(transitions, {'changeover_sequences': {'MA': ideal['sequence']}})
    assert applied['ideal']['is_ideal'] and applied['total'] == default['total']
    assert set(ideal) == {'sequence', 'proven', 'is_ideal', 'changeover_hours', 'cost',
                          'extra_hours', 'extra_cost'}


def test_no_ideal_when_the_sequence_cannot_matter():
    assert _board({})[0]['ideal'] is None                                  # geen eigen tijden
    assert _board({'MB': {'PA': {'PB': 0.5}}})[0]['ideal'] is None          # andere machine
    assert _board({'MA': {'PA': {'PB': 0.5}}}, hours=None)[0]['ideal'] is None   # geen machinetijd
    assert _board({'MA': {'PA': {'PB': 2.0}}})[0]['ideal'] is None          # eigen tijd = machinetijd
    assert _board({'MA': {'PA': {'OUD': 0.5}}})[0]['ideal'] is None         # product draait niet
    _machine, out = _board({'MA': {'PA': {'PB': 0.5}}})
    nothing_counts = {'changeover_overrides': {f'MA|{period}': 0 for period in out['periods']}}
    machine, out2 = _board({'MA': {'PA': {'PB': 0.5}}}, nothing_counts)
    assert machine['ideal'] is None                                        # elke maand op 0 wissels
    assert out2['totals']['horizon']['extra_hours'] == 0.0


def test_the_ideal_does_not_move_when_the_planner_drags():
    transitions = {'MA': {'PA': {'PB': 0.5}, 'PB': {'PC': 0.25}, 'PC': {'PA': 6.0}}}
    seen = set()
    for sequence in (['PA', 'PB', 'PC'], ['PB', 'PA', 'PC'], ['PC', 'PB', 'PA'], ['PC', 'PA', 'PB']):
        machine, _ = _board(transitions, {'changeover_sequences': {'MA': sequence}})
        ideal = machine['ideal']
        seen.add((tuple(ideal['sequence']), ideal['changeover_hours'], ideal['cost']))
        assert machine['total']['changeover_hours'] >= ideal['changeover_hours']
        assert ideal['extra_hours'] >= 0
    assert len(seen) == 1


def test_a_manual_count_weighs_in_the_ideal_too():
    transitions = {'MA': {'PA': {'PB': 0.5}, 'PC': {'PA': 6.0}}}
    sess = {'changeover_sequences': {'MA': ['PC', 'PA', 'PB']},
            'changeover_overrides': {f'MA|{PERIOD}': 4}}                    # 4 wissels in plaats van 2
    machine, _ = _board(transitions, sess)
    cel = machine['per_period'][PERIOD]
    assert cel['changeover_hours'] == 13.0                                  # 4 x (6 + 0,5) / 2
    assert cel['vs_ideal_hours'] == 8.0                                     # ideaal: 4 x (0,5 + 2) / 2 = 5
