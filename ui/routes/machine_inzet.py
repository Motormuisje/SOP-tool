"""Machine-inzet: omstellingen per machine per periode (fase 1 + 1b).

De planning is de bron — dit tabblad bezit geen productiegetallen. Het leest
de Line 07-materiaalregels (die dragen hun machine in ``aux_column``) en
beantwoordt per machine per periode: welke producten draaien er, in welke
volgorde, hoeveel omstellingen kost dat naar schatting, hoeveel uren gaan
daaraan op en wat kosten die uren.

De schatting is eerlijk over wat ze weet: het aantal omstellingen is (aantal
producten met uren) − 1, ondergrens 0. De VOLGORDE is een planningskeuze
per machine (sessie-wat-als): zonder keuze staan de producten op draaiuren
over de horizon (grootste run eerst). De volgorde verandert het aantal niet,
maar wel de uren zodra een overgang een eigen tijd heeft
(``modules/changeover_matrix.py``): elke wissel tussen twee opeenvolgende
producten rekent met de tijd van die overgang, en anders met de omsteltijd van
de machine.

Kosten (fase 1b): omsteluren × tarief, gerekend op de ONafgeronde uren en
pas bij de uitvoer afgerond (0,125 u × € 120 = € 15,00, niet 0,12 u × 120).
Het tarief komt uit de omsteltijd-masterdata (``cost_per_hour``) en valt
terug op het machinetarief uit ``machine_costs`` — dezelfde SAP-bron als de
waardeplanning (zonder de sessie-AUX-override van het waardetabblad) —
zodat elke machine met een omsteltijd direct een kostprijs laat zien, met
de herkomst erbij. Omsteltijden, tarieven én machinetarieven komen LIVE
uit de masterstore, zodat een zojuist opgeslagen waarde meteen zichtbaar
is zonder herberekening.

Het beschikbaarheidsvenster (``window``) is de Line 11-waarde van de
machinegroep — dezelfde conventie als de FTE-werkbank; ``window_pct`` is
dus het aandeel in het groepsvenster.

Fase 1 rekent bewust nergens in door: de omsteluren verlagen het
beschikbaarheidsvenster pas in fase 2 (rekenkern, met additiviteitsbewijs).
De sessie-overrides (aantal, volgorde) zijn daarom WEERGAVE-wat-als: ze
persisteren (sessiestore, scenario's, duplicaat) en worden — net als de
machine-overrides, actieve combinaties en normen-wat-als — gewist door
Reset én door een nieuwe berekening (``/api/calculate``); een
edit-herberekening (replay) en een configwijziging laten ze staan. Ze
reizen niet door config_overrides/snapshot/replay — er is geen motor die
ze consumeert. Zodra fase 2 ze laat meerekenen, verhuizen ze naar de
volledige zes-syncpuntenmal, net als fte_norm_overrides.

Volgordes worden tolerant opgeschoond: producten die niet meer op de
machine draaien vallen weg, nieuwe hangen er in standaardvolgorde achter,
en een POST met een verouderde entry (machine of product weg) wordt niet
geweigerd maar gesnoeid, met een waarschuwing in het antwoord — één
spookproduct mag nooit alle volgorde-acties blokkeren.

Volgorde per maand: naast de basisvolgorde van een machine
(``changeover_sequences``) kan elke maand een eigen volgorde hebben
(``changeover_month_sequences``, zie ``ui/changeover_sequences.py``). Een maand
met een eigen lijst draait in die volgorde, een maand zonder volgt de basis.
Maanden staan op zichzelf (geen wissel over de maandgrens), dus de ideale
volgorde wordt per maand gezocht en het ideaal van de machine is de som
daarvan.

Het bord toont per blok ook waar de voorraad van dat product tekortschiet
(onder nul, of onder de doelvoorraad): dat leest het uit lijn 04 en 05 van het
plan. Een blok naar een andere maand slepen is geen weergave maar een
wijziging van het productieplan; die loopt via ``/api/move_production``
(``ui/routes/edits.py``).
"""

import math
from typing import Callable, Dict, List, Optional, Tuple

from flask import Blueprint, jsonify, request

from modules import changeover_matrix, changeover_order
from ui.changeover_sequences import BASE, copy_month_sequences, is_period, sequence_error
from ui.serializers import stock_flags as _stock_flags
from modules.models import LineType
from modules.placeholder_data import (
    apply_placeholders,
    confirm_placeholders,
    origin_state,
    placeholder_status,
    remove_placeholders,
)
from ui.workbench_state import SITE_MISMATCH, site_mismatch

_NO_ENGINE = 'Nog geen berekening uitgevoerd.'

# Uren onder deze drempel tellen niet als 'product draait op deze machine':
# afrondingsruis uit de cascade mag geen omstelling suggereren.
_MIN_HOURS = 0.01


def _num(value) -> Optional[float]:
    """Eindig getal of None: '' / None / tekst / nan / inf worden None."""
    if value is None or value == '':
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _machine_usage(engine) -> dict:
    """Per machine per periode: producten, uren en venster, uit de resultaten.

    ``per_period[p].products`` blijft een gesorteerde set (determinisme-
    contract); de draaiuren per product staan apart in ``product_hours`` zodat
    de volgorde daar bovenop gelegd kan worden zonder de telling te raken.

    ``product_tonnes`` is het productieplan (Line 06) van elk product in de
    maanden waarin het op de machine draait: de draaiuren zijn dat plan gedeeld
    door de doorzet van de machine, dus dit zijn de tonnen achter de uren.
    ``per_period[p].tonnes`` telt ze per maand op.
    """
    periods = list(getattr(engine.data, 'periods', []) or [])
    machines = getattr(engine.data, 'machines', None) or {}
    materials = getattr(engine.data, 'materials', None) or {}

    # Line 07-materiaalregels per machine (aux_column = machinecode).
    products = {}        # machine -> period -> set(material)
    hours = {}           # machine -> period -> uren
    product_hours = {}   # machine -> material -> period -> uren
    for row in (engine.results or {}).get(LineType.CAPACITY_UTILIZATION.value, []):
        if getattr(row, 'product_type', None) in ('Machine', 'Machine Group'):
            continue
        machine_code = str(getattr(row, 'aux_column', '') or '')
        if not machine_code:
            continue
        material = str(row.material_number)
        for period in periods:
            value = float((row.values or {}).get(period, 0.0) or 0.0)
            if value <= _MIN_HOURS:
                continue
            products.setdefault(machine_code, {}).setdefault(period, set()).add(material)
            hours.setdefault(machine_code, {})[period] = \
                hours.get(machine_code, {}).get(period, 0.0) + value
            per_mat = product_hours.setdefault(machine_code, {}).setdefault(material, {})
            per_mat[period] = per_mat.get(period, 0.0) + value

    # Productieplan per product (Line 06): de tonnen achter de draaiuren.
    plan = {}
    for row in (engine.results or {}).get(LineType.PRODUCTION_PLAN.value, []):
        plan[str(row.material_number)] = row.values or {}

    def tonnes(material: str, period: str) -> float:
        value = _num((plan.get(material) or {}).get(period))
        return value if value is not None and value > 0 else 0.0

    # Beschikbaarheidsvenster: Line 11 per groep; machines erven hun groep.
    window_by_group = {}
    for row in (engine.results or {}).get(LineType.SHIFT_AVAILABILITY.value, []):
        window_by_group[str(row.material_number)] = dict(row.values or {})

    out = {}
    for code in sorted(set(products) | set(machines)):
        machine = machines.get(code)
        group = str(getattr(machine, 'machine_group', '') or '')
        window = window_by_group.get(group, {})
        mats = product_hours.get(code, {})
        out[code] = {
            'name': str(getattr(machine, 'name', '') or ''),
            'machine_group': group,
            'per_period': {
                p: {
                    'products': sorted(products.get(code, {}).get(p, set())),
                    'hours': round(hours.get(code, {}).get(p, 0.0), 2),
                    'tonnes': round(sum(tonnes(m, p) for m in products.get(code, {}).get(p, ())), 2) + 0.0,
                    'window': round(float(window.get(p, 0.0) or 0.0), 2),
                } for p in periods
            },
            # Eén afronding per product×periode (niet per accumulatiestap),
            # zodat de blokken op het bord optellen tot de balk.
            'product_hours': {m: {p: round(h, 2) for p, h in mats[m].items()}
                              for m in sorted(mats)},
            'product_tonnes': {m: {p: round(tonnes(m, p), 2) for p in mats[m]}
                               for m in sorted(mats)},
            'product_names': {
                m: str(getattr(materials.get(m), 'name', '') or '') for m in sorted(mats)},
        }
    return {'periods': periods, 'machines': out}


def _default_sequence(product_hours: Dict[str, Dict[str, float]]) -> List[str]:
    """Standaardvolgorde: grootste run over de horizon eerst, dan op code —
    deterministisch, en de meest gangbare planningsreflex (lange runs vooraan,
    kleine partijen erachteraan)."""
    return sorted(product_hours,
                  key=lambda m: (-round(sum(product_hours[m].values()), 6), m))


def _effective_sequence(saved: Optional[List[str]],
                        product_hours: Dict[str, Dict[str, float]]) -> Tuple[List[str], str]:
    """Sessievolgorde toegepast op wat er NU draait: producten uit de wat-als
    die niet meer draaien vallen weg, nieuwe producten hangen er in
    standaardvolgorde achter. Blijft er van de keuze niets over, dan is de
    volgorde de standaard en heet ze ook zo — een badge 'wat-als' op een
    keuze die op niets meer slaat zou liegen."""
    default = _default_sequence(product_hours)
    kept = [m for m in (saved or []) if m in product_hours]
    if not kept:
        return default, 'standaard'
    rest = [m for m in default if m not in kept]
    return kept + rest, 'wat-als'


def _prune_sequences(sequences: dict, usage: dict) -> Tuple[Dict[str, List[str]], List[str]]:
    """Opgeslagen volgordes snoeien tegen wat er nu draait.

    Verouderde entries (machine weg, product niet meer op de machine) vallen
    weg met een leesbare waarschuwing; een lege lijst valt stil weg — dat is
    het gedocumenteerde 'terug naar de standaardvolgorde' van de POST. Dit is dezelfde regel
    als ``_effective_sequence``, zodat GET en POST hetzelfde contract hebben
    en de client nooit spookproducten terugkrijgt die hij daarna zou echoën.
    """
    clean: Dict[str, List[str]] = {}
    warnings: List[str] = []
    machines = usage.get('machines') or {}
    for machine, seq in (sequences or {}).items():
        code = str(machine)
        info = machines.get(code)
        if info is None:
            warnings.append(f'Volgorde "{code}": machinecode bestaat niet (meer) in de masterdata — weggelaten.')
            continue
        known = set(info.get('product_hours') or {})
        kept, gone = [], []
        for m in list(seq or []):
            (kept if m in known else gone).append(str(m))
        if gone:
            warnings.append(f'Volgorde "{code}": {", ".join(gone)} draait niet (meer) op deze machine — weggelaten.')
        if kept:
            clean[code] = kept
    return clean, warnings


def _prune_month_sequences(month_sequences: dict, usage: dict
                           ) -> Tuple[Dict[str, Dict[str, List[str]]], List[str]]:
    """Maandvolgordes snoeien tegen wat er in die maand draait.

    Een maandlijst mag alleen producten bevatten die in die maand op de
    machine draaien; de rest valt weg met een waarschuwing. Een maand buiten
    de horizon, een onbekende machine en een leeggesnoeide lijst vallen weg:
    die maand volgt dan weer de basisvolgorde.
    """
    clean: Dict[str, Dict[str, List[str]]] = {}
    warnings: List[str] = []
    machines = usage.get('machines') or {}
    periods = set(usage.get('periods') or [])
    for code, months in copy_month_sequences(month_sequences).items():
        info = machines.get(code)
        if info is None:
            warnings.append(f'Volgorde "{code}": machinecode bestaat niet (meer) in de masterdata — weggelaten.')
            continue
        kept_months = {}
        for period, sequence in months.items():
            if period not in periods:
                warnings.append(f'Volgorde "{code}", {period}: die maand ligt buiten de horizon — weggelaten.')
                continue
            running = set(info['per_period'][period]['products'])
            kept = [m for m in sequence if m in running]
            gone = [m for m in sequence if m not in running]
            if gone:
                warnings.append(f'Volgorde "{code}", {period}: {", ".join(gone)} draait in die maand '
                                f'niet (meer) op deze machine — weggelaten.')
            if kept:
                kept_months[period] = kept
        if kept_months:
            clean[code] = kept_months
    return clean, warnings


def _month_sequence(own: Optional[List[str]], base: List[str], running: set) -> Tuple[List[str], bool]:
    """(volgorde van de maand, heeft de maand een eigen volgorde?).

    De eigen lijst van de maand eerst; producten die er niet in staan (nieuw
    in de maand) hangen er in basisvolgorde achter. Zonder eigen lijst is het
    de basisvolgorde, beperkt tot wat in de maand draait.
    """
    kept = [m for m in (own or []) if m in running]
    if not kept:
        return [m for m in base if m in running], False
    return kept + [m for m in base if m in running and m not in kept], True


def _changeover_rates(engine, changeovers: dict,
                      machine_costs_live: Optional[Dict[str, float]] = None) -> Dict[str, dict]:
    """Tarief per machine: omsteltijd-masterdata wint, anders machinetarief.

    ``machine_costs_live`` (uit de masterstore) gaat vóór ``engine.data``:
    de PATCH-route herbouwt niets, dus een net gewijzigd machinetarief zou
    anders tot de volgende berekening met het oude bedrag rekenen."""
    machine_costs = getattr(engine.data, 'machine_costs', None) or {}
    rates = {}
    for code in set(changeovers) | set(getattr(engine.data, 'machines', None) or {}):
        item = changeovers.get(code) or {}
        own = _num(item.get('cost_per_hour'))
        if own is not None and own >= 0:
            rates[code] = {'rate': own, 'source': 'omsteltijden'}
            continue
        if machine_costs_live is not None and code in machine_costs_live:
            rate = _num(machine_costs_live.get(code)) or 0.0
        else:
            mc = machine_costs.get(code)
            rate = _num(getattr(mc, 'variable_cost_per_hour', None)) or 0.0 if mc else 0.0
        rate = max(rate, 0.0)   # negatief machinetarief = geen tarief
        rates[code] = {'rate': rate, 'source': 'machinetarief' if rate > 0 else None}
    return rates


def _ideal_months(code: str, default: List[str], months: dict,
                  hours_per: Optional[float], transitions: Optional[dict]) -> Optional[dict]:
    """De volgorde met de minste omsteluren, per maand, of None wanneer de
    volgorde er nergens toe doet (geen machinetijd, geen eigen tijden, of in
    geen enkele maand een wissel die meer of minder kost dan een andere).

    ``months`` is ``{periode: (gewicht, volgorde van die maand)}``. Maanden
    staan op zichzelf, dus elke maand is een eigen, klein vraagstuk over
    alleen de producten van die maand; het ideaal van de machine is de som.
    De zoektocht vertrekt van de standaardvolgorde en hangt niet af van de
    volgorde die nu op het bord staat: slepen verandert het ideaal dus niet.
    Het gewicht (een handmatig aantal wissels) schaalt de uren van de maand
    en verandert haar beste volgorde niet.
    """
    if hours_per is None or not months or not (transitions or {}).get(code):
        return None

    def hours(source: str, target: str) -> float:
        own = changeover_matrix.hours_for(transitions, code, source, target)
        return own if own is not None else hours_per

    best_by_period, extra_by_period = {}, {}
    proven_all = True
    for period, (weight, ordered) in months.items():
        month = [(1.0, ordered)]
        if weight <= 0 or not changeover_order.order_matters(month, hours):
            continue        # nul wissels, of elke volgorde kost evenveel
        start = [m for m in default if m in set(ordered)]
        best, best_hours, proven = changeover_order.best_order(start, month, hours)
        current_hours = changeover_order.order_hours(list(ordered), month, hours)
        if current_hours < best_hours - changeover_order.EPSILON:
            # Alleen mogelijk wanneer de zoektocht is afgebroken: dan is de
            # volgorde op het bord de beste die bekend is.
            best, best_hours = list(ordered), current_hours
        extra = weight * max(0.0, current_hours - best_hours)
        best_by_period[period] = best
        extra_by_period[period] = extra if extra > changeover_order.EPSILON else 0.0
        proven_all = proven_all and proven
    if not best_by_period:
        return None
    total = sum(extra_by_period.values())
    return {
        'months': best_by_period,
        'proven': proven_all,
        'is_ideal': total <= changeover_order.EPSILON,
        'extra_raw': total if total > changeover_order.EPSILON else 0.0,
        'by_period': extra_by_period,
    }


def build_machine_inzet(engine, sess: dict, changeovers: dict,
                        machine_costs_live: Optional[Dict[str, float]] = None,
                        transitions: Optional[dict] = None) -> dict:
    """Het volledige tabbladpayload: gebruik + volgorde + telling + kosten.

    ``transitions`` zijn de omsteltijden per overgang. Heeft in een maand geen
    enkele wissel een eigen tijd, dan zijn de uren aantal x machinetijd, zoals
    altijd. Anders zijn ze de som over de wissels in de volgorde van die maand.
    Met een handmatig aantal rekent de maand met de gemiddelde tijd van haar
    wissels: welke wissels erbij komen of wegvallen is dan niet bekend.

    Elke maand draait in haar eigen volgorde als ze er een heeft
    (``changeover_month_sequences``), anders in de basisvolgorde van de
    machine; ``per_period[p].sequence`` is de volgorde die geldt en
    ``sequence_source`` zegt waar ze vandaan komt ('maand', 'basis' of
    'standaard'). ``identity_order`` is de standaardvolgorde: daar hangen
    kleur en nummer van een product aan, zodat die niet meeschuiven.

    Hangt het totaal van de volgorde af, dan staat per machine onder ``ideal``
    per maand de volgorde met de minste omsteluren
    (``modules/changeover_order.py``) en hoeveel de getoonde volgordes daar
    samen boven liggen; per maand staat het verschil in ``vs_ideal_hours``.

    Alle rekenwerk staat hier (niet in de browser) zodat de getallen die de
    klant ziet in een unittest vast te pinnen zijn. Kosten en venster-aandeel
    komen uit de onafgeronde omsteluren; totalen sommeren de onafgeronde
    waarden en ronden eenmaal af (exact, tot op de cent).
    """
    usage = _machine_usage(engine)
    periods = usage['periods']
    overrides = dict((sess or {}).get('changeover_overrides') or {})
    sequences, _ = _prune_sequences((sess or {}).get('changeover_sequences') or {}, usage)
    month_sequences, _ = _prune_month_sequences(
        (sess or {}).get('changeover_month_sequences') or {}, usage)
    rates = _changeover_rates(engine, changeovers, machine_costs_live)
    stock_flags = _stock_flags(engine)

    totals_by_period = {p: {'changeovers': 0, 'changeover_hours': 0.0, 'cost': 0.0}
                        for p in periods}
    grand = {'changeovers': 0, 'changeover_hours': 0.0, 'cost': 0.0, 'run_hours': 0.0,
             'extra_hours': 0.0, 'extra_cost': 0.0}
    machines_out = {}
    for code, info in usage['machines'].items():
        changeover = changeovers.get(code)
        hours_per = _num(changeover.get('hours_per_changeover')) if changeover else None
        if changeover and (hours_per is None or hours_per < 0):
            hours_per = 0.0
        rate = rates.get(code, {'rate': 0.0, 'source': None})
        sequence, seq_source = _effective_sequence(sequences.get(code), info['product_hours'])
        own_months = month_sequences.get(code) or {}
        default = _default_sequence(info['product_hours'])
        per_period = {}
        machine_total = {'changeovers': 0, 'changeover_hours': 0.0, 'cost': 0.0,
                         'run_hours': 0.0, 'tonnes': 0.0}
        months = {}      # periode -> (gewicht, producten): wat de volgorde kan veranderen
        for p in periods:
            cel = info['per_period'][p]
            estimate = max(0, len(cel['products']) - 1)
            key = f'{code}|{p}'
            is_override = key in overrides
            count = int(overrides[key]) if is_override else estimate
            running = set(cel['products'])
            ordered, own_order = _month_sequence(own_months.get(p), sequence, running)
            pairs = []
            if hours_per is not None:
                for source, target in zip(ordered, ordered[1:]):
                    own = changeover_matrix.hours_for(transitions, code, source, target)
                    pairs.append({'from': source, 'to': target,
                                  'hours': own if own is not None else hours_per,
                                  'specific': own is not None})
            specific = sum(1 for pair in pairs if pair['specific'])
            if pairs:
                months[p] = (max(0, count) / len(pairs) if is_override else 1.0, tuple(ordered))
            if hours_per is None:
                raw_hours = None
            elif not specific:
                raw_hours = count * hours_per
            else:
                pair_hours = sum(pair['hours'] for pair in pairs)
                raw_hours = count * (pair_hours / len(pairs)) if is_override else pair_hours
            raw_cost = raw_hours * rate['rate'] if raw_hours is not None else None
            pct = (round(raw_hours / cel['window'] * 100, 2)
                   if raw_hours is not None and cel['window'] > 0 else None)
            per_period[p] = {
                **cel,
                'estimate': estimate,
                'changeovers': count,
                'is_override': is_override,
                'sequence': ordered,
                'sequence_source': ('maand' if own_order
                                    else 'basis' if seq_source == 'wat-als' else 'standaard'),
                'transitions': pairs,
                'specific': specific,
                'vs_ideal_hours': 0.0,
                'changeover_hours': round(raw_hours, 2) + 0.0 if raw_hours is not None else None,
                'cost': round(raw_cost, 2) + 0.0 if raw_cost is not None else None,
                'window_pct': pct,
            }
            machine_total['changeovers'] += count
            machine_total['run_hours'] += cel['hours']
            machine_total['tonnes'] += cel['tonnes']
            totals_by_period[p]['changeovers'] += count
            if raw_hours is not None:
                machine_total['changeover_hours'] += raw_hours
                totals_by_period[p]['changeover_hours'] += raw_hours
            if raw_cost is not None:
                machine_total['cost'] += raw_cost
                totals_by_period[p]['cost'] += raw_cost
        ideal = _ideal_months(code, default, months, hours_per, transitions)
        if ideal is not None:
            extra = ideal.pop('extra_raw')
            for p, delta in ideal.pop('by_period').items():
                per_period[p]['vs_ideal_hours'] = round(delta, 2) + 0.0
            ideal.update({
                'changeover_hours': round(machine_total['changeover_hours'] - extra, 2) + 0.0,
                'cost': round(machine_total['cost'] - extra * rate['rate'], 2) + 0.0,
                'extra_hours': round(extra, 2) + 0.0,
                'extra_cost': round(extra * rate['rate'], 2) + 0.0,
            })
            grand['extra_hours'] += extra
            grand['extra_cost'] += extra * rate['rate']
        grand['changeovers'] += machine_total['changeovers']
        grand['changeover_hours'] += machine_total['changeover_hours']
        grand['cost'] += machine_total['cost']
        grand['run_hours'] += machine_total['run_hours']
        for k in ('changeover_hours', 'cost', 'run_hours', 'tonnes'):
            machine_total[k] = round(machine_total[k], 2) + 0.0
        machines_out[code] = {
            'name': info['name'],
            'machine_group': info['machine_group'],
            'hours_per_changeover': hours_per,
            'hours_origin': (changeover or {}).get('origin', '') if changeover else None,
            'rate': rate['rate'],
            'rate_source': rate['source'],
            'sequence': sequence,
            # 'wat-als' zodra de planner iets koos: een basisvolgorde of een
            # maand met een eigen volgorde.
            'sequence_source': 'wat-als' if (seq_source == 'wat-als' or own_months) else 'standaard',
            'base_source': seq_source,
            'own_months': sorted(own_months),
            'identity_order': default,
            'stock_flags': {m: stock_flags[m] for m in info['product_hours'] if m in stock_flags},
            'specific_times': changeover_matrix.count({code: (transitions or {}).get(code)}),
            'ideal': ideal,
            'product_hours': info['product_hours'],
            'product_tonnes': info['product_tonnes'],
            'product_names': info['product_names'],
            'per_period': per_period,
            'total': machine_total,
        }
    # `+ 0.0` maakt van een negatieve nul (-0.0, uit afronding van een
    # minieme negatieve som) een gewone nul — JS zou anders '-0' tonen.
    for p in periods:
        for k in ('changeover_hours', 'cost'):
            totals_by_period[p][k] = round(totals_by_period[p][k], 2) + 0.0
    for k in ('changeover_hours', 'cost', 'run_hours', 'extra_hours', 'extra_cost'):
        grand[k] = round(grand[k], 2) + 0.0
    return {
        'periods': periods,
        'machines': machines_out,
        'totals': {'by_period': totals_by_period, 'horizon': grand},
        'changeover_times': changeovers,
        'overrides': overrides,
        'sequences': sequences,
        'month_sequences': month_sequences,
    }


# Sites for which the tool may generate changeover assumptions: the three
# sites the programme is delivered to. Winterswijk and Ankerkade got the full
# programme on 2026-12-01; before that Machine-inzet was Maastricht only. A
# store of an unknown site (or without a site) is still refused.
PLACEHOLDER_SITES = {'NLX1', 'NLK1', 'NLU1'}


def _current_master() -> Optional[dict]:
    from ui import master_store
    record = master_store.get_current_master_record()
    return (record.get('master') or {}) if record is not None else None


def _changeovers_from_store(engine, master: Optional[dict] = None) -> dict:
    """Omsteltijden LIVE uit de store: de motor consumeert ze in fase 1 niet,
    dus de store is de eerlijke bron — engine.data zou een zojuist opgeslagen
    omsteltijd pas na een herberekening tonen. Storeless sessies vallen terug
    op wat de engine (via hydratie) meekreeg. Onleesbare of negatieve uren in
    een handbewerkte store worden als 0 gelezen (een record = ingevuld, nooit
    een crash); een onleesbaar of negatief tarief als 'geen eigen tarief'."""
    def _norm(hours, description, cost, record=None):
        h = _num(hours)
        c = _num(cost)
        return {
            # Provenance: '' client/user, 'aanname', 'aangepast', 'bevestigd'.
            'origin': origin_state(record) if isinstance(record, dict) else '',
            # Een record = ingevuld; onleesbare of negatieve uren tellen als 0.
            'hours_per_changeover': h if h is not None and h >= 0 else 0.0,
            'description': str(description or ''),
            # Een negatief tarief is geen tarief: terugval op het machinetarief.
            'cost_per_hour': c if c is not None and c >= 0 else None,
        }

    if master is None:
        master = _current_master()
    if master is not None:
        raw = master.get('changeover_times') or {}
        return {str(code): _norm(item.get('hours_per_changeover'), item.get('description'),
                                 item.get('cost_per_hour'), item)
                for code, item in raw.items() if isinstance(item, dict)}
    return {str(code): _norm(item.hours_per_changeover, item.description,
                             getattr(item, 'cost_per_hour', None),
                             {'origin': getattr(item, 'origin', ''),
                              'origin_value': getattr(item, 'origin_value', None),
                              'hours_per_changeover': item.hours_per_changeover,
                              'cost_per_hour': getattr(item, 'cost_per_hour', None)})
            for code, item in (getattr(engine.data, 'changeover_times', None) or {}).items()}


def _transitions_from_store(engine, master: Optional[dict] = None) -> dict:
    """Omsteltijden per overgang, live uit de store zoals de omsteltijden zelf.
    Een store die met de hand onleesbaar is gemaakt, geeft geen eigen tijden in
    plaats van een tabblad dat niet laadt."""
    if master is None:
        master = _current_master()
    raw = (master.get(changeover_matrix.DATASET) if master is not None
           else getattr(getattr(engine, 'data', None), 'changeover_transitions', None))
    try:
        return changeover_matrix.normalise(raw)
    except ValueError:
        return {}


def build_transition_view(master: dict, engine=None) -> dict:
    """Wat het venster 'Omsteltijden per overgang' toont: per machine haar
    omsteltijd, de producten die erop kunnen draaien en de eigen tijden.

    De producten komen uit de open instantie (routing en draaiuren) en uit de
    tabel zelf; zonder instantie blijft over wat al is ingevuld.
    """
    matrix = _transitions_from_store(engine, master)
    changeovers = master.get('changeover_times') or {}
    names = {str(m.get('material_number')): str(m.get('name') or '')
             for m in (master.get('materials') or []) if isinstance(m, dict)}
    machine_names = {str(m.get('machine_code')): str(m.get('name') or '')
                     for m in (master.get('machines') or [])
                     if isinstance(m, dict) and m.get('machine_code')}

    routed: Dict[str, set] = {}
    running: Dict[str, set] = {}
    if engine is not None and getattr(engine, 'data', None) is not None:
        for material, items in (getattr(engine.data, 'routing', None) or {}).items():
            for item in items or []:
                code = str(getattr(item, 'work_center', '') or '')
                if code:
                    routed.setdefault(code, set()).add(str(material))
        for code, info in _machine_usage(engine)['machines'].items():
            running[code] = set(info.get('product_hours') or {})
            for material, name in (info.get('product_names') or {}).items():
                names.setdefault(material, name)
        for material, item in (getattr(engine.data, 'materials', None) or {}).items():
            names.setdefault(str(material), str(getattr(item, 'name', '') or ''))

    machines = {}
    for code in sorted(set(machine_names) | set(matrix) | set(running)):
        rows = matrix.get(code) or {}
        listed = set(rows)
        for targets in rows.values():
            listed.update(targets)
        record = changeovers.get(code) if isinstance(changeovers.get(code), dict) else None
        hours = _num(record.get('hours_per_changeover')) if record else None
        products = sorted(listed | routed.get(code, set()) | running.get(code, set()))
        machines[code] = {
            'name': machine_names.get(code, ''),
            'hours_per_changeover': hours if hours is not None and hours >= 0 else None,
            'products': [{'material': m, 'name': names.get(m, ''),
                          'runs': m in running.get(code, set())} for m in products],
            'times': rows,
        }
    return {'machines': machines, 'count': changeover_matrix.count(matrix),
            'planned': engine is not None and getattr(engine, 'data', None) is not None}


def _machine_costs_from_store(master: Optional[dict]) -> Optional[Dict[str, float]]:
    """Machinetarieven live uit de store (None = storeless: engine.data)."""
    if master is None:
        return None
    raw = master.get('machine_costs') or {}
    out = {}
    for code, item in raw.items():
        if isinstance(item, dict):
            rate = _num(item.get('variable_cost_per_hour'))
            if rate is not None and rate >= 0:
                out[str(code)] = rate
    return out


def create_machine_inzet_blueprint(
    get_active: Callable[[], tuple],
    save_sessions_to_disk: Callable[[], None],
) -> Blueprint:
    bp = Blueprint('machine_inzet', __name__)

    def _guard():
        sess, engine = get_active()
        if engine is None or getattr(engine, 'data', None) is None:
            return None, None, (jsonify({'error': _NO_ENGINE}), 400)
        mismatch = site_mismatch(engine)
        if mismatch:
            return None, None, (jsonify({'error': SITE_MISMATCH.format(**mismatch),
                                         **mismatch}), 409)
        return sess, engine, None

    @bp.route('/api/machine_inzet', methods=['GET'])
    def get_machine_inzet():
        sess, engine, err = _guard()
        if err:
            return err
        master = _current_master()
        payload = build_machine_inzet(engine, sess, _changeovers_from_store(engine, master),
                                      _machine_costs_from_store(master),
                                      _transitions_from_store(engine, master))
        return jsonify({'success': True, **payload})

    @bp.route('/api/machine_inzet/overrides', methods=['POST'])
    def set_overrides():
        """Weergave-wat-als op het AANTAL omstellingen per machine|periode.

        Volledige set per POST (leeg = alles terug naar de schatting), zelfde
        contract als de norm-overrides. Persisteert in de sessie; geen
        herberekening — fase 1 rekent nergens mee. Sleutels buiten de huidige
        horizon blijven bewust staan (een configwijziging laat de wat-als
        staan, zie engine_rebuild).
        """
        sess, _engine, err = _guard()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        raw = body.get('overrides')
        if not isinstance(raw, dict):
            return jsonify({'error': 'Verwacht een object "overrides".'}), 400
        overrides = {}
        for key, count in raw.items():
            if '|' not in str(key):
                return jsonify({'error': f'Override "{key}": sleutel moet MACHINE|PERIODE zijn.'}), 400
            if isinstance(count, bool):
                return jsonify({'error': f'Override "{key}": aantal moet een getal zijn.'}), 400
            parsed = _num(count)
            if parsed is None:
                return jsonify({'error': f'Override "{key}": aantal moet een getal zijn.'}), 400
            if parsed < 0 or parsed != int(parsed):
                return jsonify({'error': f'Override "{key}": aantal omstellingen is een geheel getal ≥ 0.'}), 400
            if parsed > 10_000:
                # Een absurde override zou via count × tarief tot inf in de
                # JSON leiden en het tabblad onlaadbaar maken.
                return jsonify({'error': f'Override "{key}": aantal omstellingen is onrealistisch groot (maximaal 10.000).'}), 400
            overrides[str(key)] = int(parsed)
        sess['changeover_overrides'] = dict(overrides)
        save_sessions_to_disk()
        return jsonify({'success': True, 'overrides': dict(overrides)})

    @bp.route('/api/machine_inzet/sequences', methods=['POST'])
    def set_sequences():
        """Weergave-wat-als op de PRODUCTVOLGORDE per machine, en per maand.

        Eén wijziging aan één machine:

            {"machine": "MA", "set": {"2026-08": ["P2", "P1"]}}       die maand
            {"machine": "MA", "set": {"2026-08": null}}               maand volgt weer de basis
            {"machine": "MA", "set": {"*": ["P2", "P1"]}}             de basisvolgorde
            {"machine": "MA", "replace": true, "set": {"*": [...]}}   vaste volgorde: alle maanden
            {"machine": "MA", "replace": true, "set": {}}             terug naar de standaard

        ``set`` wordt samengevoegd met wat er staat; ``replace`` wist eerst de
        basis en alle maandvolgordes van die machine. Alleen wat in ``set``
        staat, wordt gesnoeid en bewaard: wat er voor andere machines en
        andere maanden bewaard is, blijft letterlijk staan, ook als het nu
        niet toepasbaar is (een product dat even niet draait). Het bord snoeit
        dat bij het tonen; komt het product terug, dan staat de keuze er nog.

        De oudere vorm ``{"sequences": {MACHINE: [materiaal, ...]}}`` blijft
        gelden en vervangt de basisvolgordes van ALLE machines (een machine
        weglaten of een lege lijst = standaardvolgorde); maandvolgordes raakt
        ze niet. Een verzoek met een ``session_id`` van een andere instantie
        dan de open wordt geweigerd (een ander venster wisselde intussen).

        Structurele fouten (geen lijst, geen tekst, dubbel product, geen
        maand) geven 400; verouderde entries (machine of product draait niet
        meer) worden gesnoeid en gemeld in ``warnings`` — zo kan één
        spookproduct nooit alle andere volgorde-acties blokkeren.
        """
        sess, engine, err = _guard()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        wanted = body.get('session_id')
        if wanted and wanted != (sess or {}).get('id'):
            return jsonify({'error': 'Intussen is in een ander venster een andere instantie '
                                     'geopend. Er is niets gedaan; herlaad de pagina.',
                            'session_changed': True}), 409
        usage = _machine_usage(engine)
        base = {k: list(v) for k, v in (sess.get('changeover_sequences') or {}).items()}
        months = copy_month_sequences(sess.get('changeover_month_sequences'))
        warnings: List[str] = []

        if 'machine' in body:
            code = body.get('machine')
            change = body.get('set')
            if not isinstance(code, str) or not code:
                return jsonify({'error': 'Verwacht een machinecode in "machine".'}), 400
            if not isinstance(change, dict):
                return jsonify({'error': 'Verwacht een object "set".'}), 400
            for key, seq in change.items():
                if key != BASE and not is_period(key):
                    return jsonify({'error': f'Volgorde "{code}": "{key}" is geen maand (verwacht jjjj-mm of "*").'}), 400
                if seq is not None:
                    problem = sequence_error(code if key == BASE else f'{code}, {key}', seq)
                    if problem:
                        return jsonify({'error': problem}), 400
            if body.get('replace'):
                base.pop(code, None)
                months.pop(code, None)
            for key, seq in change.items():
                if key == BASE:
                    kept, notes = _prune_sequences({code: list(seq)}, usage) if seq else ({}, [])
                    warnings += notes
                    if kept.get(code):
                        base[code] = kept[code]
                    else:
                        base.pop(code, None)
                else:
                    kept, notes = (_prune_month_sequences({code: {key: list(seq)}}, usage)
                                   if seq else ({}, []))
                    warnings += notes
                    own = (kept.get(code) or {}).get(key)
                    if own:
                        months.setdefault(code, {})[key] = own
                    elif code in months:
                        months[code].pop(key, None)
                        if not months[code]:
                            del months[code]
            sess['changeover_month_sequences'] = months
        else:
            raw = body.get('sequences')
            if not isinstance(raw, dict):
                return jsonify({'error': 'Verwacht een object "sequences".'}), 400
            for machine, seq in raw.items():
                problem = sequence_error(str(machine), seq)
                if problem:
                    return jsonify({'error': problem}), 400
            base, warnings = _prune_sequences(raw, usage)

        sess['changeover_sequences'] = base
        save_sessions_to_disk()
        # Het antwoord toont wat het bord toont: gesnoeid tegen wat er nu draait.
        return jsonify({'success': True,
                        'sequences': _prune_sequences(base, usage)[0],
                        'month_sequences': _prune_month_sequences(months, usage)[0],
                        'warnings': warnings})

    # -- Omsteltijden per overgang (van product naar product) ----------------
    # Masterdata: geen instantie nodig om ze te bekijken of te bewaren.

    def _transition_context():
        from ui import master_store
        record = master_store.get_current_master_record()
        if record is None:
            return None, None, (jsonify({'error': 'Geen masterdata in de app. Importeer eerst een masterbestand.'}), 400)
        _sess, engine = get_active()
        if engine is not None and getattr(engine, 'data', None) is not None:
            mismatch = site_mismatch(engine)
            if mismatch:
                return None, None, (jsonify({'error': SITE_MISMATCH.format(**mismatch),
                                             **mismatch}), 409)
        else:
            engine = None
        return record, engine, None

    @bp.route('/api/machine_inzet/transitions', methods=['GET'])
    def get_transitions():
        record, engine, err = _transition_context()
        if err:
            return err
        return jsonify({'success': True, 'version': record.get('version'),
                        **build_transition_view(record.get('master') or {}, engine)})

    @bp.route('/api/machine_inzet/transitions', methods=['POST'])
    def save_transitions():
        """Bewaar de tabel van één machine: {machine, times: {van: {naar: uren}}}.

        De tabel vervangt wat er voor die machine stond; een lege tabel haalt
        haar eigen tijden weg. Altijd tegen de versie die de planner zag.
        """
        from ui import master_mirror
        from ui.routes.master_data import (
            _VERSION_CONFLICT_ERROR,
            _save_with_version_check,
            _validate_dataset_values,
            _validate_master,
        )

        record, engine, err = _transition_context()
        if err:
            return err
        body = request.get_json(force=True, silent=True)
        if not isinstance(body, dict):
            return jsonify({'error': 'Verwacht een object met machine en times.'}), 400
        base_version = body.get('base_version')
        if base_version is None:
            return jsonify({'error': 'base_version ontbreekt: open het venster opnieuw.'}), 400
        if base_version != record.get('version'):
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409
        machine = body.get('machine')
        if not isinstance(machine, str) or not machine.strip():
            return jsonify({'error': 'De machinecode ontbreekt.'}), 400
        machine = machine.strip()
        times = body.get('times')
        if not isinstance(times, dict):
            return jsonify({'error': 'Verwacht "times": per product de overgangen.'}), 400

        master = record.get('master') or {}
        try:
            current = changeover_matrix.normalise(master.get(changeover_matrix.DATASET))
            mine = changeover_matrix.normalise({machine: times})
        except (ValueError, RecursionError) as exc:
            return jsonify({'error': str(exc) or 'De tabel is niet leesbaar.'}), 400
        known = {str(m.get('machine_code')) for m in (master.get('machines') or [])
                 if isinstance(m, dict)}
        # Het venster biedt ook de werkplekken van de open instantie aan: een
        # machine die in het plan draait maar niet in de machinetabel staat.
        # Wat het venster laat invullen, bewaart de route ook (de opslag meldt
        # dat de code niet in de masterdata staat). Een code die nergens
        # voorkomt, blijft een tikfout.
        in_plan = set(_machine_usage(engine)['machines']) if engine is not None else set()
        if mine and machine not in known and machine not in current and machine not in in_plan:
            return jsonify({'error': f'Machine {machine} staat niet in de masterdata en draait niet '
                                     f'in de open instantie.'}), 400
        dataset = {code: rows for code, rows in current.items() if code != machine}
        dataset.update(mine)
        dataset = dict(sorted(dataset.items()))
        if dataset == current:
            return jsonify({'success': True, 'unchanged': True, 'version': record.get('version'),
                            'warnings': [], **build_transition_view(master, engine)})
        candidate = dict(master)
        candidate[changeover_matrix.DATASET] = dataset
        error, warnings = _validate_dataset_values(changeover_matrix.DATASET, dataset, candidate)
        if error:
            return jsonify({'error': error}), 400
        try:
            _validate_master(candidate)
        except Exception as exc:
            return jsonify({'error': f'Wijziging geweigerd: {exc}'}), 400
        new_record = _save_with_version_check(record, candidate, edited=True)
        if new_record is None:
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409
        master_mirror.refresh_mirror()
        return jsonify({'success': True, 'unchanged': False,
                        'version': new_record.get('version'), 'warnings': warnings,
                        **build_transition_view(new_record.get('master') or {}, engine)})

    # -- Assumptions for missing changeover times ----------------------------
    # Only for the sites in PLACEHOLDER_SITES: the route itself refuses, not
    # just the UI.

    def _placeholder_record():
        from ui import master_store
        record = master_store.get_current_master_record()
        if record is None:
            return None, (jsonify({'error': 'Geen masterdata in de app. Importeer eerst een masterbestand.'}), 400)
        site = str(((record.get('master') or {}).get('config') or {}).get('site') or '').strip().upper()
        if site not in PLACEHOLDER_SITES:
            label = site or 'onbekend'
            return None, (jsonify({'error': f'Aannames voor omsteltijden zijn niet beschikbaar voor site {label}.'}), 403)
        return record, None

    @bp.route('/api/machine_inzet/placeholders', methods=['GET'])
    def get_placeholders():
        record, err = _placeholder_record()
        if err:
            return err
        return jsonify({'success': True, 'version': record.get('version'),
                        **placeholder_status(record.get('master') or {})})

    @bp.route('/api/machine_inzet/placeholders', methods=['POST'])
    def change_placeholders():
        """apply: fill missing changeover times with an assumption. remove:
        take out the UNCHANGED assumptions. confirm: mark unchanged assumptions
        (all, or `keys`) as confirmed. Always against the version the client
        looked at."""
        from ui import master_mirror
        from ui.routes.master_data import (
            _VERSION_CONFLICT_ERROR,
            _save_with_version_check,
            _validate_dataset_values,
            _validate_master,
        )

        record, err = _placeholder_record()
        if err:
            return err
        body = request.get_json(force=True, silent=True) or {}
        action = body.get('action')
        base_version = body.get('base_version')
        if base_version is None:
            return jsonify({'error': 'base_version ontbreekt: ververs het tabblad en probeer opnieuw.'}), 400
        if base_version != record.get('version'):
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409
        master = record.get('master') or {}
        if action == 'apply':
            candidate, keys = apply_placeholders(master)
        elif action == 'remove':
            candidate, keys = remove_placeholders(master)
        elif action == 'confirm':
            requested = body.get('keys')
            if requested is not None and not isinstance(requested, list):
                return jsonify({'error': '"keys" moet een lijst machinecodes zijn.'}), 400
            candidate, keys = confirm_placeholders(master, requested)
        else:
            return jsonify({'error': 'action moet apply, remove of confirm zijn.'}), 400
        if not keys:
            return jsonify({'success': True, 'changed': [], 'version': record.get('version'),
                            **placeholder_status(master)})
        error, _warnings = _validate_dataset_values(
            'changeover_times', candidate['changeover_times'], candidate)
        if error:
            return jsonify({'error': f'Wijziging geweigerd: {error}'}), 400
        try:
            _validate_master(candidate)
        except Exception as exc:
            return jsonify({'error': f'Wijziging geweigerd: {exc}'}), 400
        new_record = _save_with_version_check(record, candidate, edited=True)
        if new_record is None:
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409
        master_mirror.refresh_mirror()
        return jsonify({'success': True, 'changed': keys, 'version': new_record.get('version'),
                        **placeholder_status(new_record.get('master') or {})})

    return bp
