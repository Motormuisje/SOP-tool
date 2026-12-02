"""
S&OP Planning Engine - De volgorde met de minste omsteltijd.

Op het machine-inzetbord draaien de producten van een maand in een volgorde, en
tussen twee opeenvolgende producten zit één wissel. Heeft een overgang een
eigen omsteltijd (``modules/changeover_matrix.py``), dan hangt het totaal van
de volgorde af. Dit blok zoekt de volgorde met het laagste totaal, zodat het
bord kan tonen hoeveel de gekozen volgorde daarboven ligt.

Het bord vraagt de beste volgorde per maand (één maand per aanroep: maanden
staan op zichzelf). De functies hieronder kunnen ook één gemeenschappelijke
volgorde over meerdere maanden zoeken; dat is het algemene vraagstuk.

    maanden = [(1.0, {'A', 'B', 'C'}), (1.0, {'A', 'C'})]
    volgorde, uren, bewezen = best_order(['A', 'B', 'C'], maanden, tijd)

Een maand is (gewicht, producten). Het gewicht is 1, behalve wanneer de planner
het aantal wissels van die maand met de hand heeft gezet: dan telt elke wissel
van die maand voor aantal / (producten - 1).

Het vraagstuk is een handelsreizigersprobleem met een eigen route per maand:
voor veel producten is alle volgordes nalopen onbetaalbaar. De zoektocht
verbetert eerst een paar startvolgordes en bewijst daarna, zolang het
rekenbudget strekt, dat er niets beters bestaat. ``bewezen`` zegt of dat bewijs
rond is; zo niet, dan is het antwoord de beste volgorde die gevonden is.
"""

from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

Month = Tuple[float, Iterable[str]]

# Twee totalen die minder dan dit verschillen, zijn gelijk.
EPSILON = 1e-9

# Aantal vervolgstappen dat de bewijsvoering mag doorrekenen. Ruim genoeg voor
# een machine met een handvol eigen tijden; een machine waar het budget op
# raakt, krijgt "beste gevonden" in plaats van "ideaal".
SEARCH_BUDGET = 120_000

# Aantal volgordes dat één verbeterronde mag doorrekenen, en het aantal
# startvolgordes dat zo'n ronde krijgt naast de standaardvolgorde.
IMPROVE_BUDGET = 30_000
EXTRA_STARTS = 3
# Langste blok producten dat een verbeterronde in één keer verplaatst.
MAX_BLOCK = 8

_cache: Dict[tuple, Tuple[List[str], float, bool]] = {}
# Een bord vraagt per machine en per maand een volgorde; ruim genoeg om een heel
# bord te onthouden, zodat alleen een gewijzigde maand opnieuw gezocht wordt.
_CACHE_SIZE = 1024


def order_hours(order: Sequence[str], months: Iterable[Month],
                hours: Callable[[str, str], float]) -> float:
    """Omsteluren van een volgorde: per maand de wissels tussen de producten
    van die maand, in de gegeven volgorde."""
    total = 0.0
    for weight, running in months:
        running = set(running)
        previous = None
        for product in order:
            if product not in running:
                continue
            if previous is not None:
                total += weight * hours(previous, product)
            previous = product
    return total


def order_matters(months: Iterable[Month], hours: Callable[[str, str], float]) -> bool:
    """Bestaat er een maand waarin niet elke wissel evenveel kost?"""
    for weight, running in months:
        if weight <= 0:
            continue
        running = sorted(set(running))
        seen = None
        for source in running:
            for target in running:
                if source == target:
                    continue
                value = hours(source, target)
                if seen is None:
                    seen = value
                elif abs(value - seen) > EPSILON:
                    return True
    return False


class _Problem:
    """Het vraagstuk in getallen: producten als index, tijden als tabel."""

    def __init__(self, products: Sequence[str], months: Iterable[Month],
                 hours: Callable[[str, str], float]):
        self.products = list(products)
        self.n = len(self.products)
        index = {product: i for i, product in enumerate(self.products)}
        self.cost = [[0.0 if a == b else float(hours(a, b)) for b in self.products]
                     for a in self.products]
        self.weights: List[float] = []
        self.members: List[List[int]] = []          # per maand: haar producten
        for weight, running in months:
            mine = sorted(index[p] for p in set(running) if p in index)
            if weight > 0 and len(mine) > 1:
                self.weights.append(float(weight))
                self.members.append(mine)
        self.months_of: List[List[int]] = [[] for _ in range(self.n)]   # per product: zijn maanden
        for month, mine in enumerate(self.members):
            for product in mine:
                self.months_of[product].append(month)
        # Goedkoopste binnenkomende wissel per maand en product: daar kan geen
        # volgorde onder. Samen geven ze de ondergrens van het bewijs.
        self.cheapest_in: List[Dict[int, float]] = []
        for mine in self.members:
            self.cheapest_in.append({
                target: min(self.cost[source][target] for source in mine if source != target)
                for target in mine})
        self._floor: Optional[float] = None

    def total(self, order: Sequence[int]) -> float:
        last = [-1] * len(self.members)
        total = 0.0
        for product in order:
            for month in self.months_of[product]:
                previous = last[month]
                if previous >= 0:
                    total += self.weights[month] * self.cost[previous][product]
                last[month] = product
        return total

    def floor(self) -> float:
        """Onder dit totaal komt geen enkele volgorde. Per maand de strengste
        van twee ondergrenzen:

        - elk product behalve het eerste van de maand krijgt minstens zijn
          goedkoopste binnenkomende wissel;
        - de wissels van een maand verbinden al haar producten tot één keten,
          en een keten kost minstens zoveel als de goedkoopste boom die ze
          verbindt (per paar de goedkoopste van heen en terug). Die grens ziet
          wat de eerste mist: families die onderling goedkoop wisselen, moeten
          nog aan elkaar met een dure wissel.
        """
        if self._floor is None:
            total = 0.0
            for month, cheapest in enumerate(self.cheapest_in):
                incoming = sum(cheapest.values()) - max(cheapest.values())
                total += self.weights[month] * max(incoming, self._cheapest_tree(self.members[month]))
            self._floor = total
        return self._floor

    def _cheapest_tree(self, mine: List[int]) -> float:
        """Kosten van de goedkoopste boom over de producten van één maand."""
        cost = self.cost
        first = mine[0]
        reach = {product: min(cost[first][product], cost[product][first]) for product in mine[1:]}
        total = 0.0
        while reach:
            nearest = min(reach, key=lambda product: (reach[product], product))
            total += reach.pop(nearest)
            for product in reach:
                link = min(cost[nearest][product], cost[product][nearest])
                if link < reach[product]:
                    reach[product] = link
        return total


def _improve(problem: _Problem, order: List[int],
             budget: int = IMPROVE_BUDGET) -> Tuple[List[int], float]:
    """Verplaats telkens een blok van een of meer opeenvolgende producten naar
    een betere plek, of wissel er twee van plaats, tot dat niets meer oplevert
    of het budget op is.

    Blokken zijn nodig: producten die onderling goedkoop wisselen (een
    productfamilie) horen bij elkaar, en een van hen los verplaatsen maakt het
    eerst slechter.
    """
    best = problem.total(order)
    n = len(order)
    left = budget
    improved = True
    while improved and left > 0:
        improved = False
        for length in range(1, min(MAX_BLOCK, n - 1) + 1):
            for start in range(n - length + 1):
                block = order[start:start + length]
                rest = order[:start] + order[start + length:]
                for target in range(len(rest) + 1):
                    if target == start:
                        continue
                    left -= 1
                    candidate = rest[:target] + block + rest[target:]
                    value = problem.total(candidate)
                    if value < best - EPSILON:
                        order, best, improved = candidate, value, True
                        break
                    if left <= 0:
                        break
                if improved or left <= 0:
                    break
            if improved or left <= 0:
                break
        if improved or left <= 0:
            continue
        for first in range(n):
            for second in range(first + 1, n):
                left -= 1
                candidate = list(order)
                candidate[first], candidate[second] = candidate[second], candidate[first]
                value = problem.total(candidate)
                if value < best - EPSILON:
                    order, best, improved = candidate, value, True
                    break
                if left <= 0:
                    break
            if improved or left <= 0:
                break
    return order, best


def _greedy(problem: _Problem, first: int) -> List[int]:
    """Begin met één product en zet er telkens het goedkoopste achter."""
    order = [first]
    last = [-1] * len(problem.members)
    for month in problem.months_of[first]:
        last[month] = first
    remaining = [p for p in range(problem.n) if p != first]
    while remaining:
        best_product, best_added = remaining[0], None
        for product in remaining:
            added = 0.0
            for month in problem.months_of[product]:
                if last[month] >= 0:
                    added += problem.weights[month] * problem.cost[last[month]][product]
            if best_added is None or added < best_added - EPSILON:
                best_product, best_added = product, added
        order.append(best_product)
        remaining.remove(best_product)
        for month in problem.months_of[best_product]:
            last[month] = best_product
    return order


def _prove(problem: _Problem, order: List[int], best: float,
           budget: int) -> Tuple[List[int], float, bool]:
    """Loop de volgordes na die nog beter kunnen zijn dan ``best``.

    Geeft (volgorde, totaal, bewezen): bewezen is False wanneer het budget op
    was voordat alles was uitgesloten.
    """
    floor = problem.floor()
    if best <= floor + EPSILON:
        return order, best, True
    n = problem.n
    months = len(problem.members)
    weights, cost, months_of, cheapest_in = (
        problem.weights, problem.cost, problem.months_of, problem.cheapest_in)
    last = [-1] * months
    # Per maand: wat de nog niet geplaatste producten minstens kosten.
    open_sum = [sum(cheapest.values()) for cheapest in cheapest_in]
    placed = [False] * n
    prefix: List[int] = []
    state = {'best': best, 'order': list(order), 'left': budget, 'complete': True}

    def bound() -> float:
        total = 0.0
        for month in range(months):
            rest = open_sum[month]
            if last[month] < 0:
                # Het eerste product van de maand heeft geen binnenkomende wissel.
                free = 0.0
                for product, value in cheapest_in[month].items():
                    if not placed[product] and value > free:
                        free = value
                rest -= free
            total += weights[month] * rest
        return total

    def visit(spent: float) -> None:
        if len(prefix) == n:
            if spent < state['best'] - EPSILON:
                state['best'], state['order'] = spent, list(prefix)
            return
        for product in range(n):
            if placed[product]:
                continue
            if state['left'] <= 0:
                state['complete'] = False
                return
            state['left'] -= 1
            added = 0.0
            for month in months_of[product]:
                if last[month] >= 0:
                    added += weights[month] * cost[last[month]][product]
            previous = [last[month] for month in months_of[product]]
            placed[product] = True
            prefix.append(product)
            for month in months_of[product]:
                open_sum[month] -= cheapest_in[month][product]
                last[month] = product
            if spent + added + bound() < state['best'] - EPSILON:
                visit(spent + added)
            prefix.pop()
            placed[product] = False
            for month, was in zip(months_of[product], previous):
                open_sum[month] += cheapest_in[month][product]
                last[month] = was
            if state['best'] <= floor + EPSILON or not state['complete']:
                return

    visit(0.0)
    return state['order'], state['best'], state['complete']


def best_order(start: Sequence[str], months: Iterable[Month],
               hours: Callable[[str, str], float],
               budget: int = SEARCH_BUDGET) -> Tuple[List[str], float, bool]:
    """(volgorde, omsteluren, bewezen) voor de producten in ``start``.

    ``start`` is de volgorde waar de zoektocht van uitgaat; bij gelijke uitkomst
    blijft het antwoord daar zo dicht mogelijk bij. Dezelfde invoer geeft altijd
    hetzelfde antwoord.
    """
    products = list(start)
    months = [(float(weight), tuple(sorted(set(running)))) for weight, running in months]
    if len(products) < 2:
        return products, 0.0, True
    problem = _Problem(products, months, hours)
    key = (tuple(products), tuple(months),
           tuple(tuple(row) for row in problem.cost), int(budget))
    cached = _cache.get(key)
    if cached is not None:
        return list(cached[0]), cached[1], cached[2]

    order = list(range(problem.n))
    best = problem.total(order)
    if problem.members and best > problem.floor() + EPSILON:
        order, best = _improve(problem, order)
        if best > problem.floor() + EPSILON:
            # Nog een paar startpunten: de beste volgordes die ontstaan door
            # telkens het goedkoopste product achteraan te zetten.
            starts = sorted(((problem.total(candidate), first, candidate) for first, candidate in
                             ((first, _greedy(problem, first)) for first in range(problem.n))))
            for _value, _first, candidate in starts[:EXTRA_STARTS]:
                candidate, value = _improve(problem, candidate)
                if value < best - EPSILON:
                    order, best = candidate, value
                if best <= problem.floor() + EPSILON:
                    break
    order, best, proven = _prove(problem, order, best, budget)

    result = ([products[i] for i in order], best, proven)
    while len(_cache) >= _CACHE_SIZE:
        # De oudste eruit; alles wissen zou bij een vol bord elke maand opnieuw laten zoeken.
        _cache.pop(next(iter(_cache)))
    _cache[key] = result
    return list(result[0]), result[1], result[2]
