"""Flask routes for the app-managed master store (master-config vervanging).

Import parses a master workbook ONCE with the existing xlsm loaders and
stores the serialized result; afterwards the monthly multi-file run needs no
base workbook. The app is the source of truth: re-import over an existing
store requires an explicit confirmation (diff shown first), and edits bump
the store version. Edits apply at the NEXT calculation — no auto-rebuild.
"""

import math
import contextlib
import io
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable

# Serialiseert alle store-mutaties (import/PATCH/add/werkboek-import):
# twee gelijktijdige read-modify-writes zouden elkaars edit stil wissen en
# hetzelfde versienummer aan verschillende inhoud geven.
_master_mutation_lock = threading.Lock()

from flask import Blueprint, jsonify, request
from werkzeug.utils import secure_filename

from modules import boat_plan, changeover_matrix
from modules.master_data import FTE_DATASETS, hydrate_loader, serialize_master
from ui import master_mirror, master_store

# Datasets exposed for view/edit, with their expected container type.
_DATASETS = {
    'config': dict,
    'fte': dict,
    'materials': list,
    'machines': list,
    'safety_stock': dict,
    'purchase': dict,
    boat_plan.DATASET: dict,
    changeover_matrix.DATASET: dict,
    'sales_prices': dict,
    'material_costs': dict,
    'machine_costs': dict,
    'valuation_params': (dict, type(None)),
    # F2-CF (capaciteit & FTE-werkbank): keyed dicts, zelfde PATCH-contract.
    **dict.fromkeys(FTE_DATASETS, dict),
}


def _status_payload(record) -> dict:
    if record is None:
        return {'exists': False}
    master = record.get('master') or {}
    cfg = master.get('config') or {}
    actuals = (master.get('purchase') or {}).get('actuals') or {}
    return {
        'exists': True,
        'version': record.get('version'),
        'imported_at': record.get('imported_at'),
        'edited_at': record.get('edited_at'),
        'source_filename': record.get('source_filename'),
        'counts': master_store.master_counts(master),
        # Purchase actuals are MONTH data frozen at import: surface how many
        # and from which anchor month, so nobody mistakes them for current.
        'actuals_materials': len(actuals),
        'anchor_month': str(cfg.get('initial_date') or '')[:7],
        'mirror': master_mirror.mirror_status(),
    }


def _workbook_diff(previous: dict, incoming: dict) -> dict:
    """Human-readable diff for the import confirmation dialog.

    Materials get name-level detail (they are the sensitive dataset:
    references, deactivation semantics); other datasets report counts.
    """
    prev_mats = {m['material_number']: m for m in previous.get('materials') or []}
    new_mats = {m['material_number']: m for m in incoming.get('materials') or []}
    added = sorted(set(new_mats) - set(prev_mats))
    removed = sorted(set(prev_mats) - set(new_mats))
    changed = sorted(
        mn for mn in set(prev_mats) & set(new_mats)
        if prev_mats[mn] != new_mats[mn])

    dataset_changes = {}
    for key in ('config', 'fte', 'machines', 'safety_stock', 'purchase', boat_plan.DATASET,
                changeover_matrix.DATASET,
                'sales_prices', 'material_costs', 'machine_costs',
                'valuation_params', *FTE_DATASETS):
        if (previous.get(key) or None) != (incoming.get(key) or None):
            dataset_changes[key] = True
    return {
        'materials_added': [{'material': mn, 'name': new_mats[mn].get('name', '')}
                            for mn in added],
        'materials_removed': [{'material': mn, 'name': prev_mats[mn].get('name', '')}
                              for mn in removed],
        'materials_changed': [{'material': mn, 'name': new_mats[mn].get('name', '')}
                              for mn in changed],
        'datasets_changed': sorted(dataset_changes),
    }


def _save_with_version_check(previous, candidate: dict, *, source_filename: str = '',
                             edited: bool = False):
    """Compare-and-swap-save: binnen de lock her-lezen en alleen opslaan als
    de store nog op de versie staat waarop deze mutatie gebaseerd is.
    Retourneert None bij een conflict (caller antwoordt 409) — twee
    gelijktijdige bewerkingen kunnen elkaars werk niet meer stil wissen."""
    with _master_mutation_lock:
        current = master_store.get_current_master_record()
        if ((current or {}).get('version')) != ((previous or {}).get('version')):
            return None
        return master_store.save_master_store(
            master_store.get_store_path(), candidate,
            source_filename=source_filename, previous=current, edited=edited)


_VERSION_CONFLICT_ERROR = ('De masterdata is intussen door iemand anders gewijzigd. '
                           'Ververs de pagina en probeer het opnieuw.')


def _as_number(value):
    """Eindig getal of None. 'nan'/'inf' passeren float() maar zijn geen
    tarief of omsteltijd: ze zouden als NaN in de store landen en de JSON
    van tab en grid onleesbaar maken."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _number_fields(cls) -> dict:
    """{veld: (geheel getal, mag leeg)} voor de velden van een modelklasse die
    een getal zijn (int, float, of Optional daarvan)."""
    import dataclasses
    import types
    import typing
    unions = (typing.Union, getattr(types, 'UnionType', typing.Union))   # Optional[x] en x | None
    hints = typing.get_type_hints(cls)
    out = {}
    for field in dataclasses.fields(cls):
        hint, optional = hints[field.name], False
        args = typing.get_args(hint)
        if typing.get_origin(hint) in unions and type(None) in args:
            rest = [arg for arg in args if arg is not type(None)]
            if len(rest) == 1:
                hint, optional = rest[0], True
        if hint in (int, float):
            out[field.name] = (hint is int, optional)
    return out


class _NotANumber(ValueError):
    pass


def _number_in(container, field, key, label, integer=False, optional=True, keyed=False):
    """Controleer ``container[field]`` en zet een getal-als-tekst om in een getal.

    Een veld dat ontbreekt, blijft ontbreken (een record van materials/add kent
    niet elk veld). Leeg (None of lege tekst) mag alleen in een veld dat leeg mag
    zijn (Optional in het model) en wordt dan None; in een verplicht getalveld
    wordt het geweigerd, anders loopt de volgende berekening vast op None. In een
    tabel per sleutel (levertijden, actuals, ...) blijft None zoals het was."""
    from ui.parsers import blank_text, parse_locale_number
    if field not in container:
        return
    raw = container[field]
    if raw is None and (optional or keyed):
        return
    if raw is None or blank_text(raw):
        if optional:
            container[field] = None
            return
        raise _NotANumber(f'leeg veld bij {key} ({label}); daar hoort een getal.')
    number = parse_locale_number(raw)
    if number is None:
        raise _NotANumber(f'ongeldig getal bij {key} ({label}).')
    if integer and number != int(number):
        raise _NotANumber(f'geen geheel getal bij {key} ({label}).')
    container[field] = int(number) if integer else number


def _checked_numbers(dataset: str, value):
    """Elk getalveld van een dataset, aan de serverkant gecontroleerd (B-04).

    Het masterdatavenster weigert 'abc' als getal, maar een rechtstreeks
    verzoek werd bewaard: de hydratie controleert geen types. Aanvaard wordt
    een getal, of tekst die het venster ook als getal leest ('12,5',
    '1.234,5'; ui/parsers.parse_locale_number), en die wordt als getal
    bewaard. Geeft (de waarde met omgezette getallen, foutmelding of None)."""
    import copy
    from modules.models import (Machine, MachineCost, Material, RawMaterialCost,
                                SafetyStockConfig, SalesPriceItem, ValuationParameters)

    value = copy.deepcopy(value)

    def record(cls, item, key):
        for field, (integer, optional) in _number_fields(cls).items():
            _number_in(item, field, key, field, integer, optional)

    def table(container, field, where):
        """Een tabel (dict) of niets; tekst of een lijst op die plek weigeren
        in plaats van erover te struikelen (een 500 zonder melding)."""
        inner = container.get(field)
        if inner is not None and not isinstance(inner, dict):
            raise _NotANumber(f'ongeldige vorm bij {where} ({field}): hier hoort een tabel.')
        return inner or {}

    def keyed(mapping, label, integer=False, prefix='', allow_none=True):
        for key in list(mapping):
            _number_in(mapping, key, f'{prefix}{key}', label, integer, optional=False,
                       keyed=allow_none)

    def records(items, where):
        for item in items:
            if not isinstance(item, dict):
                raise _NotANumber(f'ongeldige vorm bij {where}: elke regel is een tabel.')
            yield item

    try:
        if dataset == 'materials' and isinstance(value, list):
            for item in records(value, 'materials'):
                record(Material, item, item.get('material_number'))
        elif dataset == 'machines' and isinstance(value, list):
            for item in records(value, 'machines'):
                record(Machine, item, item.get('machine_code'))
                keyed(table(item, 'availability_by_period', item.get('machine_code')),
                      'availability_by_period', prefix=f"{item.get('machine_code')} ")
        elif dataset in ('safety_stock', 'sales_prices', 'material_costs', 'machine_costs') \
                and isinstance(value, dict):
            cls = {'safety_stock': SafetyStockConfig, 'sales_prices': SalesPriceItem,
                   'material_costs': RawMaterialCost, 'machine_costs': MachineCost}[dataset]
            for key in list(value):
                item = table(value, key, dataset)
                if key in value and value[key] is not None:
                    record(cls, item, key)
        elif dataset == 'purchase' and isinstance(value, dict):
            # Een levertijd null liep pas in de hydratie vast (int(None), een
            # technische melding): als leeg veld weigeren.
            keyed(table(value, 'lead_times', 'purchase'), 'lead_times', integer=True,
                  allow_none=False)
            keyed(table(value, 'moq', 'purchase'), 'moq')
            actuals = table(value, 'actuals', 'purchase')
            for material in list(actuals):
                keyed(table(actuals, material, 'actuals'), 'actuals', prefix=f'{material} ')
        elif dataset == 'valuation_params' and isinstance(value, dict):
            record(ValuationParameters, value, 'valuation_params')
        elif dataset == 'fte' and isinstance(value, dict):
            _number_in(value, 'fte_hours_per_year', 'fte', 'fte_hours_per_year')
            keyed(table(value, 'shift_hours', 'fte'), 'shift_hours')
        elif dataset == 'config' and isinstance(value, dict):
            _number_in(value, 'forecast_months', 'config', 'forecast_months', integer=True)
            _number_in(value, 'forecast_actuals_months', 'config', 'forecast_actuals_months',
                       integer=True)
            keyed(table(value, 'purchased_and_produced', 'config'), 'purchased_and_produced')
    except _NotANumber as refused:
        return value, str(refused)
    return value, None


def _validate_config_values(value: dict, candidate: dict):
    """Waarden die de hydratie STIL zou repareren, hier hard afwijzen.

    Validatie-door-hydratie keurt goed wat hydrate aankan, maar hydrate
    vervangt falsy/onzinnige waarden door defaults (0 uur → 1492, 0 maanden
    → 12, lege site → 'NLX1'). De tabel en het masterwerkboek toonden dan de
    ingevoerde waarde terwijl de berekening met iets anders rekende."""
    warnings = []
    if not str(value.get('site') or '').strip():
        return 'Site (plantcode) mag niet leeg zijn.', warnings
    for field, label in (('forecast_months', 'Forecast horizon'),
                         ('forecast_actuals_months', 'Actuals-maanden')):
        if field in value:
            months = _as_number(value.get(field))
            if months is None or months < 1 or months != int(months):
                return f'{label} moet een geheel getal van minimaal 1 zijn.', warnings
    initial_date = str(value.get('initial_date') or '').strip()
    if not initial_date:
        return 'Startmaand (anker) mag niet leeg zijn.', warnings
    try:
        datetime.fromisoformat(initial_date)
    except ValueError:
        return f'Startmaand "{initial_date}" is geen geldige datum (JJJJ-MM-DD).', warnings
    for mat, fraction in (value.get('purchased_and_produced') or {}).items():
        number = _as_number(fraction)
        if number is None:
            return f'Productiefractie bij {mat} is geen getal.', warnings
        if not 0.0 <= number <= 1.0:
            return (f'Productiefractie bij {mat} moet tussen 0 en 1 liggen '
                    f'(was {number:g}).'), warnings
    # Onbekende machinecodes zijn géén fout: op werkboeksessies komen de
    # machines uit het maandwerkboek en staan ze (nog) niet in de store.
    # Stil negeren mag ook niet — de tabel belooft "nooit bottleneck".
    known = {str(m.get('machine_code')) for m in (candidate.get('machines') or [])}
    if known:
        unknown = [code for code in (value.get('unlimited_capacity_machine') or [])
                   if str(code) not in known]
        if unknown:
            warnings.append(
                'Onbekende machinecode(s) bij unlimited capacity: '
                + ', '.join(map(str, unknown))
                + ' — deze regel doet niets zolang de code niet bestaat.')
    return None, warnings


def _validate_fte_values(value: dict):
    hours = _as_number(value.get('fte_hours_per_year'))
    if hours is None or hours <= 0:
        return 'FTE-uren per jaar moet groter dan 0 zijn.', []
    shift_hours = value.get('shift_hours') or {}
    for shift, shift_value in shift_hours.items():
        number = _as_number(shift_value)
        if number is None or number <= 0:
            return f'Uren/maand bij ploeg "{shift}" moet groter dan 0 zijn.', []
    default_shift = str(value.get('default_shift_name') or '').strip()
    if not default_shift:
        return 'Standaard ploegensysteem mag niet leeg zijn.', []
    # hydrate_loader vult '3-shift system' altijd aan; een andere naam die
    # niet bestaat, viel stil terug op 520 uur in de capaciteitsberekening.
    if default_shift not in set(shift_hours) | {'3-shift system'}:
        return (f'Standaard ploegensysteem "{default_shift}" bestaat niet in '
                f'de ploegenuren.'), []
    return None, []


_STAFFING_SCOPES = ('group', 'machine')
_INDIRECT_DRIVERS = ('fixed', 'per_ton', 'per_truck', 'per_machine')


def _nonneg_error(key, item, field, label):
    """Een AFWEZIG veld is geen fout — de dataclass heeft er een default voor
    en een PATCH mag een deelrecord sturen. Alleen een ingevulde waarde die
    geen getal is, of negatief, wordt geweigerd."""
    if field not in item or item.get(field) is None:
        return None
    number = _as_number(item.get(field))
    if number is None or number < 0:
        return f'{key}: {label} moet een getal van 0 of hoger zijn.'
    return None


def _check_staffing_norm(key, item, _known):
    error = _nonneg_error(key, item, 'operators_per_hour', 'operators per draaiuur')
    if error:
        return error, []
    scope = str(item.get('scope') or 'group').strip()
    if scope not in _STAFFING_SCOPES:
        return (f'{key}: bereik "{scope}" bestaat niet — kies '
                f'{" of ".join(_STAFFING_SCOPES)}.'), []
    return None, []


def _check_labor_rate(key, item, _known):
    return _nonneg_error(key, item, 'cost_per_fte_per_year', 'kost per FTE per jaar'), []


def _check_combination(key, item, known_machines):
    error = _nonneg_error(key, item, 'operators', 'operators')
    if error:
        return error, []
    factors = dict(item.get('throughput_factor_by_machine') or {})
    if item.get('throughput_factor') is not None:
        factors['throughput_factor'] = item['throughput_factor']
    for name, factor in factors.items():
        number = _as_number(factor)
        if number is None or number <= 0:
            return (f'{key}: doorzetfactor bij {name} moet groter dan 0 zijn '
                    f'(1 = geen effect).'), []
    warnings = []
    codes = [str(c) for c in (item.get('machine_codes') or [])]
    if not codes:
        warnings.append(f'Combinatie {key} heeft geen machines en doet niets.')
    unknown = [c for c in codes if known_machines and c not in known_machines]
    if unknown:
        warnings.append(f'Combinatie {key}: onbekende machinecode(s) ' + ', '.join(unknown) + '.')
    return None, warnings


def _check_indirect_activity(key, item, _known):
    driver = str(item.get('driver') or 'fixed').strip()
    if driver not in _INDIRECT_DRIVERS:
        return (f'{key}: driver "{driver}" bestaat niet — kies '
                f'{", ".join(_INDIRECT_DRIVERS)}.'), []
    for field, label in (('hours_per_unit', 'uren per eenheid'),
                         ('tons_per_truck', 'ton per truck'),
                         ('machines_per_fte', 'machines per FTE'),
                         ('fte_per_period', 'FTE per periode'),
                         ('fte_per_shift', 'FTE per ploeg')):
        error = _nonneg_error(key, item, field, label)
        if error:
            return error, []
    # Een driver zonder zijn deler levert geen uren op. Dat is geen fout (de
    # regel kan bewust nog leeg staan) maar mag niet stil blijven.
    warnings = []
    if driver == 'per_truck' and (_as_number(item.get('tons_per_truck')) or 0) <= 0:
        warnings.append(f'Activiteit {key} rekent per truck maar heeft geen ton per '
                        f'truck; er komen geen uren uit.')
    if driver == 'per_machine' and (_as_number(item.get('machines_per_fte')) or 0) <= 0:
        warnings.append(f'Activiteit {key} rekent per machine maar heeft geen machines '
                        f'per FTE; er komt geen FTE uit.')
    return None, warnings


def _check_throughput_override(key, item, _known):
    number = _as_number(item.get('throughput_t_per_hour'))
    if number is None or number <= 0:
        return (f'{key}: doorzet moet groter dan 0 zijn — 0 of negatief zou '
                f'oneindig veel uren betekenen.'), []
    return None, []


def _check_benchmark(key, item, _known):
    for field, label in (('mes_t_per_hour', 'MES-doorzet'),
                         ('peer_t_per_hour', 'PEER-doorzet'),
                         ('mes_oee', 'MES-OEE')):
        error = _nonneg_error(key, item, field, label)
        if error:
            return error, []
    return None, []


def _check_changeover(key, item, known_machines):
    error = (_nonneg_error(key, item, 'hours_per_changeover', 'omsteltijd')
             or _nonneg_error(key, item, 'cost_per_hour', 'tarief per omsteluur'))
    if error:
        return error, []
    warnings = []
    if known_machines and str(key) not in known_machines:
        warnings.append(f'Omsteltijd "{key}": machinecode is onbekend in de '
                        f'masterdata; de regel telt pas mee zodra die machine bestaat.')
    return None, warnings


_FTE_DATASET_CHECKS = {
    'staffing_norms': _check_staffing_norm,
    'labor_rates': _check_labor_rate,
    'machine_combinations': _check_combination,
    'indirect_activities': _check_indirect_activity,
    'throughput_overrides': _check_throughput_override,
    'benchmark_throughput': _check_benchmark,
    'changeover_times': _check_changeover,
}


def _validate_fte_dataset_values(dataset: str, value: dict, candidate: dict):
    """Waardecontrole op de zes F2-CF-datasets.

    Hydratie keurt hier alles goed wat naar het juiste TYPE te casten is, dus
    een bereik 'groep' (Nederlands) of een driver 'per_moon' kwam stil binnen
    en zorgde pas in de werkbank voor een verkeerd of ontbrekend getal. Hard
    afwijzen wat aantoonbaar fout is; waarschuwen bij wat de regel alleen
    uitschakelt.
    """
    check = _FTE_DATASET_CHECKS.get(dataset)
    if check is None:
        return None, []
    known_machines = {str(m.get('machine_code')) for m in (candidate.get('machines') or [])}
    warnings = []
    for key, item in (value or {}).items():
        if not isinstance(item, dict):
            return f'{key}: geen record.', warnings
        error, item_warnings = check(key, item, known_machines)
        if error:
            return error, warnings
        warnings.extend(item_warnings)
    return None, warnings


def _validate_dataset_values(dataset: str, value, candidate: dict):
    """Retourneer (foutmelding|None, waarschuwingen)."""
    if dataset == 'config' and isinstance(value, dict):
        return _validate_config_values(value, candidate)
    if dataset == 'fte' and isinstance(value, dict):
        return _validate_fte_values(value)
    if dataset in FTE_DATASETS and isinstance(value, dict):
        return _validate_fte_dataset_values(dataset, value, candidate)
    if dataset == boat_plan.DATASET:
        return boat_plan.check(
            value, [m.get('material_number') for m in (candidate.get('materials') or [])])
    if dataset == changeover_matrix.DATASET:
        return changeover_matrix.check(
            value,
            [m.get('machine_code') for m in (candidate.get('machines') or [])],
            [m.get('material_number') for m in (candidate.get('materials') or [])])
    return None, []


def keep_boat_plan(previous: dict, incoming: dict) -> None:
    """Neem de botenplanning van de huidige store over in een import.

    Het masterbestand van de klant bevat haar niet, en een masterwerkboek van
    vóór het blad Botenplanning ook niet. Een import vervangt de hele
    masterdata, dus zonder deze stap wist zo'n bestand stil de afgesproken
    boten. Brengt de import zelf een botenplanning mee, dan geldt die.
    """
    if boat_plan.DATASET in (previous or {}) and boat_plan.DATASET not in incoming:
        incoming[boat_plan.DATASET] = previous[boat_plan.DATASET]


def keep_changeover_transitions(previous: dict, incoming: dict) -> None:
    """Zelfde regel voor de omsteltijden per overgang: ze bestaan alleen in de
    app en in het masterwerkboek van de app (blad Omsteltijden per overgang)."""
    key = changeover_matrix.DATASET
    if key in (previous or {}) and key not in incoming:
        incoming[key] = previous[key]


def _restore_derived_machine_fields(previous: dict, incoming: dict) -> None:
    """shift_system is afgeleide staat (finalize_shift_systems herleidt hem
    bij elke load uit de unlimited-lijst) en staat daarom niet in het
    werkboek; neem de opgeslagen waarde over zodat een ongewijzigde
    round-trip geen machine-diff veroorzaakt."""
    prev_by_code = {m.get('machine_code'): m for m in previous.get('machines') or []}
    for machine in incoming.get('machines') or []:
        prev = prev_by_code.get(machine.get('machine_code'))
        if prev is not None and 'shift_system' in prev:
            machine['shift_system'] = prev['shift_system']


def _apply_product_sections(candidate: dict, number: str, name: str, body: dict):
    """Pas de optionele wizard-secties (veiligheidsvoorraad, inkoop, prijs,
    kost) atomair toe op de overige datasets. Retourneert een foutmelding
    (str) of None; de caller valideert daarna alles in één keer door
    hydratie en slaat op via de CAS — één store-mutatie voor het hele
    product."""
    def _num(section, key):
        # Dezelfde regels als het masterdatavenster en PATCH: '12,5' is 12,5;
        # 'nan', 'inf' en true zijn geen getal (float() liet ze door, en een
        # NaN in de store maakt de materialentabel onbewaarbaar).
        from ui.parsers import blank_text, parse_locale_number
        raw = section.get(key)
        if raw is None or blank_text(raw):
            return None
        number = parse_locale_number(raw)
        if number is None:
            raise ValueError(f'{key} is geen getal')
        return number

    site = str(((candidate.get('config') or {}).get('site')) or '')
    try:
        ss = body.get('safety_stock')
        if isinstance(ss, dict):
            entry = dict((candidate.get('safety_stock') or {}).get(number) or {})
            entry.update({
                'material_number': number,
                'safety_stock': _num(ss, 'safety_stock') or 0.0,
                'lot_size': _num(ss, 'lot_size') or 0.0,
                'strategic_stock': _num(ss, 'strategic_stock') or 0.0,
                'target_stock': _num(ss, 'target_stock') or 0.0,
            })
            entry.setdefault('use_moving_average', False)
            candidate['safety_stock'] = {**(candidate.get('safety_stock') or {}),
                                         number: entry}
        pu = body.get('purchase')
        if isinstance(pu, dict):
            purchase = dict(candidate.get('purchase') or {})
            lead_times = dict(purchase.get('lead_times') or {})
            moqs = dict(purchase.get('moq') or {})
            sheet = set(purchase.get('sheet_materials') or [])
            lead = _num(pu, 'lead_time')
            moq = _num(pu, 'moq')
            if lead is not None and lead != int(lead):
                raise ValueError('lead_time moet een geheel getal zijn')    # zoals PATCH
            if lead is not None and lead > 0:
                lead_times[number] = int(lead)
            if moq is not None and moq > 0:
                moqs[number] = moq
                sheet.add(number)
            purchase.update({'lead_times': lead_times, 'moq': moqs,
                             'sheet_materials': sorted(sheet)})
            candidate['purchase'] = purchase
        sp = body.get('sales_price')
        if isinstance(sp, dict):
            price = _num(sp, 'price_per_unit')
            volume = _num(sp, 'volume')
            if price is not None and (volume or 0) > 0:
                candidate['sales_prices'] = {**(candidate.get('sales_prices') or {}), number: {
                    'plant_code': site, 'product_id': number,
                    'volume_2025': volume, 'ex_works_revenue': price * volume}}
        mc = body.get('material_cost')
        if isinstance(mc, dict):
            cost = _num(mc, 'cost_per_unit')
            if cost is not None:
                candidate['material_costs'] = {**(candidate.get('material_costs') or {}), number: {
                    'plant_code': site, 'product_code': number,
                    'product_name': name, 'cost_per_unit': cost}}
    except (TypeError, ValueError) as exc:
        return f'Ongeldig getal in de productgegevens: {exc}'
    return None


def _deactivate_missing_materials(previous: dict, incoming: dict) -> list:
    """Missing rows are never silently deleted: materials present in the
    store but absent from the imported workbook are appended DEACTIVATED
    (all other fields preserved). Returns the affected material numbers."""
    new_nums = {m['material_number'] for m in incoming.get('materials') or []}
    deactivated = []
    for material in previous.get('materials') or []:
        if material['material_number'] not in new_nums:
            kept = dict(material)
            kept['is_active'] = False
            incoming.setdefault('materials', []).append(kept)
            deactivated.append(material['material_number'])
    return deactivated


def _validate_master(master: dict) -> None:
    """Validation by hydration: if a fresh DataLoader accepts the dict, every
    consumer will — no second validation rulebook to keep in sync."""
    from modules.data_loader import DataLoader

    probe = DataLoader(master_data=master)
    with contextlib.redirect_stdout(io.StringIO()):
        hydrate_loader(probe, master)


def create_master_data_blueprint(
    global_config: dict,
    get_upload_dir: Callable[[], Path],
) -> Blueprint:
    bp = Blueprint('master_data', __name__)

    @bp.route('/api/master_data', methods=['GET'])
    def master_status():
        return jsonify(_status_payload(master_store.get_current_master_record()))

    @bp.route('/api/master_data/import', methods=['POST'])
    def import_master():
        """Parse a master workbook once and store the serialized result.

        Source: uploaded 'file' (multipart), else the config-tab master_file.
        Over an existing store a diff is returned first; pass confirm=true
        (form or JSON) to overwrite — the app owns the data.
        """
        store_path = master_store.get_store_path()
        if store_path is None:
            return jsonify({'error': 'Masterdata-opslag is niet geconfigureerd.'}), 500

        source_path = None
        source_name = ''
        if 'file' in request.files and request.files['file'].filename:
            upload = request.files['file']
            if not upload.filename.lower().endswith(('.xlsm', '.xlsx')):
                return jsonify({'error': 'Alleen .xlsm- of .xlsx-bestanden worden geaccepteerd.'}), 400
            safe_name = secure_filename(upload.filename)
            if not safe_name:
                return jsonify({'error': f'Ongeldige bestandsnaam: "{upload.filename}"'}), 400
            upload_dir = get_upload_dir()
            upload_dir.mkdir(parents=True, exist_ok=True)
            source_path = upload_dir / safe_name
            upload.save(str(source_path))
            source_name = upload.filename
        elif global_config.get('master_file') and Path(global_config['master_file']).exists():
            source_path = Path(global_config['master_file'])
            source_name = global_config.get('master_filename') or source_path.name
        else:
            return jsonify({'error': 'Geen bronbestand: upload een masterbestand of configureer er één in de Config-tab.'}), 400

        try:
            from modules.data_loader import DataLoader
            with contextlib.redirect_stdout(io.StringIO()):
                loader = DataLoader(excel_file=str(source_path))
                loader.load_all()
                master = serialize_master(loader)
                _validate_master(master)
        except Exception:
            return jsonify({'error': 'Kon het masterbestand niet inlezen. Controleer of alle vereiste sheets aanwezig zijn.'}), 400

        previous = master_store.get_current_master_record()
        # Sitepoort, gespiegeld aan de masterwerkboek-import hieronder: een
        # bestand van een andere site mag de sitestore niet integraal
        # vervangen. De eerste import bepaalt de site; daarna is een
        # afwijkende site een harde weigering.
        if previous is not None:
            current_site = str((((previous.get('master') or {}).get('config') or {})
                                .get('site')) or '').strip()
            incoming_site = str(((master.get('config') or {}).get('site')) or '').strip()
            if current_site and incoming_site and incoming_site != current_site:
                return jsonify({'error': f'Dit masterbestand is van site {incoming_site}, '
                                         f'maar deze installatie draait op {current_site}. '
                                         'Importeren zou de masterdata van de verkeerde site '
                                         'installeren en is geweigerd.'}), 400
        master.pop(boat_plan.DATASET, None)   # een klantwerkboek kent geen boten
        keep_boat_plan((previous or {}).get('master') or {}, master)
        master.pop(changeover_matrix.DATASET, None)   # en geen tijden per overgang
        keep_changeover_transitions((previous or {}).get('master') or {}, master)
        confirm = str(request.form.get('confirm')
                      or (request.get_json(silent=True) or {}).get('confirm')
                      or '').lower() in ('true', '1', 'yes')
        if previous is not None and not confirm:
            return jsonify({
                'needs_confirm': True,
                'current': _status_payload(previous),
                'incoming': {
                    'source_filename': source_name,
                    'counts': master_store.master_counts(master),
                },
                'message': 'Er is al masterdata in de app (inclusief eventuele bewerkingen). '
                           'Importeren overschrijft die. Bevestig om door te gaan.',
            })

        record = _save_with_version_check(previous, master, source_filename=source_name)
        if record is None:
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409
        master_mirror.refresh_mirror()
        payload = _status_payload(record)
        payload['success'] = True
        return jsonify(payload)

    @bp.route('/api/master_workbook/export', methods=['GET'])
    def export_master_workbook_route():
        """Download het per-site masterwerkboek en ververs meteen de spiegel
        op schijf — de download en de spiegel zijn hetzelfde bestand."""
        record = master_store.get_current_master_record()
        if record is None:
            return jsonify({'error': 'Geen masterdata in de app om te exporteren.'}), 400
        status = master_mirror.refresh_mirror()
        if status.get('stale'):
            return jsonify({'error': status.get('reason') or 'Spiegel kon niet worden geschreven.'}), 409
        from flask import send_file
        return send_file(status['path'], as_attachment=True,
                         download_name=Path(status['path']).name)

    @bp.route('/api/master_workbook/import', methods=['POST'])
    def import_master_workbook_route():
        """Importeer een (bewerkt) masterwerkboek: parse eigen formaat,
        sitecheck, versiecheck, diff + bevestiging, deactiveer-semantiek
        voor ontbrekende materialen, actuals van de huidige store behouden."""
        from modules.master_workbook import MasterWorkbookError, parse_master_workbook

        store_path = master_store.get_store_path()
        if store_path is None:
            return jsonify({'error': 'Masterdata-opslag is niet geconfigureerd.'}), 500
        if 'file' not in request.files or not request.files['file'].filename:
            return jsonify({'error': 'Geen bestand meegestuurd.'}), 400
        upload = request.files['file']
        safe_name = secure_filename(upload.filename)
        if not safe_name or not safe_name.lower().endswith('.xlsx'):
            return jsonify({'error': 'Verwacht een .xlsx-masterwerkboek (uit de export).'}), 400
        upload_dir = get_upload_dir()
        upload_dir.mkdir(parents=True, exist_ok=True)
        source_path = upload_dir / safe_name
        upload.save(str(source_path))

        try:
            incoming, meta = parse_master_workbook(source_path)
        except MasterWorkbookError as exc:
            return jsonify({'error': str(exc)}), 400

        previous_record = master_store.get_current_master_record()
        previous = (previous_record or {}).get('master') or {}

        # Sitevalidatie: een WSK-werkboek hoort in de ANK-app te botsen.
        current_site = str((previous.get('config') or {}).get('site')
                           or global_config.get('site') or '').strip()
        workbook_site = str(meta.get('site') or '').strip()
        if current_site and workbook_site and workbook_site != current_site:
            return jsonify({'error': f'Dit werkboek is van site {workbook_site}, '
                                     f'maar deze installatie draait {current_site}. '
                                     'Import geweigerd.'}), 400

        # Actuals zijn maanddata en staan niet in het werkboek: behouden.
        incoming['purchase']['actuals'] = dict(
            (previous.get('purchase') or {}).get('actuals') or {})
        keep_boat_plan(previous, incoming)
        keep_changeover_transitions(previous, incoming)

        # Werkboeken die vóór de F2-CF-bladen zijn geëxporteerd missen die
        # bladen. De import is een full-replace, dus zonder deze stap wist een
        # oude kopie stilzwijgend de bemensings-, loon- en combinatiedata.
        preserved = set()
        for dataset in FTE_DATASETS:
            if dataset not in incoming and dataset in previous:
                incoming[dataset] = previous[dataset]
                preserved.add(dataset)
        # Zelfde verhaal voor de FTE-parameters: die staan in het FTE-blad als
        # 'params.*'-regels. Een werkboek van vóór die regels leverde een
        # fte-dict zonder 'params', waarmee de bezettingsgraad en de hele
        # bruto→netto-afleiding stilzwijgend naar de defaults terugvielen.
        previous_params = (previous.get('fte') or {}).get('params')
        if previous_params and not (incoming.get('fte') or {}).get('params'):
            incoming.setdefault('fte', {})['params'] = previous_params

        # Excel-precisieverlies ('' vs None, 15-cijferige floats) terugzetten
        # naar de exacte store-waarde: een ongewijzigde round-trip geeft een
        # lege diff en muteert de store niet.
        from modules.master_workbook import absorb_equivalents
        absorb_equivalents(previous, incoming)
        _restore_derived_machine_fields(previous, incoming)

        deactivated = _deactivate_missing_materials(previous, incoming)

        # Dezelfde waardecontrole als de PATCH-route. Zonder deze lus kwam via
        # het werkboek binnen wat het grid weigert: een lege site (hydratie
        # maakt er 'NLX1' van, waarna een NLK1/NLU1-installatie élke
        # extractrij wegfiltert), forecast_months = 0 (wordt stil 12) of een
        # ploegensysteem dat niet in de ploegenuren staat (Line 11 valt terug
        # op 520 u en vervalst de kolom 'Beschikbaar' in de werkbank).
        import_warnings = []
        for dataset in _DATASETS:
            # Alleen wat ECHT uit dit werkboek komt. Datasets die we zojuist
            # uit de store hebben overgenomen (het werkboek miste die bladen)
            # mogen deze import niet tegenhouden: die stonden er al, en de
            # gebruiker kan ze hier niet repareren.
            if dataset not in incoming or dataset in preserved:
                continue
            error, warnings = _validate_dataset_values(dataset, incoming[dataset], incoming)
            if error:
                return jsonify({'error': f'Werkboek geweigerd: {error}'}), 400
            import_warnings.extend(warnings)

        try:
            _validate_master(incoming)
        except Exception as exc:
            return jsonify({'error': f'Werkboek geweigerd bij validatie: {exc}'}), 400

        confirm = str(request.form.get('confirm')
                      or (request.get_json(silent=True) or {}).get('confirm')
                      or '').lower() in ('true', '1', 'yes')
        stale_export = None
        if previous_record is not None:
            try:
                exported_version = int(float(meta.get('store_version') or 0))
            except (TypeError, ValueError):
                exported_version = 0
            if exported_version != int(previous_record.get('version') or 0):
                stale_export = {
                    'exported_from_version': exported_version,
                    'store_version': previous_record.get('version'),
                }
        if previous_record is not None and not confirm:
            return jsonify({
                'needs_confirm': True,
                'diff': _workbook_diff(previous, incoming),
                'deactivated': deactivated,
                'stale_export': stale_export,
                'warnings': import_warnings,
                'message': 'Controleer de wijzigingen en bevestig om door te voeren.',
            })

        record = _save_with_version_check(previous_record, incoming,
                                          source_filename=upload.filename)
        if record is None:
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409
        master_mirror.refresh_mirror()
        payload = _status_payload(record)
        payload.update({'success': True, 'requires_recalculate': True,
                        'deactivated': deactivated, 'warnings': import_warnings})
        return jsonify(payload)

    @bp.route('/api/master_data/materials/add', methods=['POST'])
    def add_material_to_master():
        """Voeg een minimaal materiaal toe aan de store (of heractiveer een
        gedeactiveerd exemplaar). Actieknop bij de consistentiecheck: een
        materiaal dat wél in de extracts staat maar niet (actief) in de
        masterdata — de juni-2026-fout-klasse — is zo direct dichtbaar."""
        record = master_store.get_current_master_record()
        if record is None:
            return jsonify({'error': 'Geen masterdata in de app. Importeer eerst masterdata.'}), 400
        body = request.get_json(force=True, silent=True) or {}
        number = str(body.get('material') or '').strip()
        if not number:
            return jsonify({'error': 'Materiaalnummer ontbreekt.'}), 400

        candidate = dict(record.get('master') or {})
        materials = [dict(m) for m in candidate.get('materials') or []]
        existing = next((m for m in materials if m.get('material_number') == number), None)
        if existing is not None:
            if existing.get('is_active'):
                # Idempotent, maar niet doof: als de aanroep (bv. de
                # productwizard-promotie) velden meestuurt die afwijken,
                # worden die bijgewerkt — stil negeren terwijl de UI
                # 'opgenomen in masterdata' meldt was misleidend.
                updates = {}
                for field_name in ('name', 'product_type', 'product_family'):
                    value = str(body.get(field_name) or '').strip()
                    if value and value != str(existing.get(field_name) or ''):
                        updates[field_name] = value
                if 'product_type' in updates:
                    # De vrachtwagens filteren op de tekst van het producttype;
                    # die volgt het nieuwe type (anders bleef het materiaal bij
                    # de vrachtwagen van zijn oude type).
                    updates['product_type_raw'] = updates['product_type']
                sections_present = any(k in body for k in (
                    'safety_stock', 'purchase', 'sales_price', 'material_cost'))
                if not updates and not sections_present:
                    payload = _status_payload(record)
                    payload.update({'success': True, 'action': 'already_active',
                                    'material': number, 'requires_recalculate': False})
                    return jsonify(payload)
                existing.update(updates)
                action = 'updated'
            else:
                existing['is_active'] = True
                # Heractivering neemt meegestuurde velden ook mee (zelfde
                # eerlijkheid als de update-branch hierboven): de wizard
                # meldt 'opgenomen in masterdata' en dan moeten naam/type/
                # familie niet stil op de oude waarden blijven staan.
                for field_name in ('name', 'product_type', 'product_family'):
                    value = str(body.get(field_name) or '').strip()
                    if value:
                        if field_name == 'product_type' and value != str(existing.get(field_name) or ''):
                            # Alleen een ánder type neemt de tekst mee; hetzelfde
                            # type laat de tekst staan ('Container' bij 'Other'
                            # blijft bij zijn vrachtwagen).
                            existing['product_type_raw'] = value
                        existing[field_name] = value
                action = 'reactivated'
        else:
            new_material = {
                'material_number': number,
                'name': str(body.get('name') or '').strip(),
                'product_type': str(body.get('product_type') or 'Other'),
                'product_family': str(body.get('product_family') or ''),
                'is_active': True,
            }
            for optional_field in ('spc_product', 'product_cluster', 'product_name'):
                value = str(body.get(optional_field) or '').strip()
                if value:
                    new_material[optional_field] = value
            if body.get('default_inventory_value') not in (None, ''):
                from ui.parsers import parse_locale_number
                inventory_value = parse_locale_number(body['default_inventory_value'])
                if inventory_value is None:
                    return jsonify({'error': 'Ongeldige voorraadwaarde per eenheid.'}), 400
                new_material['default_inventory_value'] = inventory_value
            materials.append(new_material)
            action = 'added'
        candidate['materials'] = materials
        section_error = _apply_product_sections(
            candidate, number, str(body.get('name') or '').strip(), body)
        if section_error:
            return jsonify({'error': section_error}), 400
        try:
            _validate_master(candidate)
        except Exception as exc:
            return jsonify({'error': f'Wijziging geweigerd: {exc}'}), 400
        new_record = _save_with_version_check(record, candidate, edited=True)
        if new_record is None:
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409
        master_mirror.refresh_mirror()
        payload = _status_payload(new_record)
        payload.update({'success': True, 'action': action, 'material': number,
                        'requires_recalculate': True})
        return jsonify(payload)

    @bp.route('/api/master_data/<dataset>', methods=['GET'])
    def get_dataset(dataset):
        if dataset not in _DATASETS:
            return jsonify({'error': f'Onbekende dataset "{dataset}".'}), 404
        record = master_store.get_current_master_record()
        if record is None:
            return jsonify({'error': 'Geen masterdata in de app. Importeer eerst een masterbestand.'}), 400
        return jsonify({'dataset': dataset,
                        'value': (record.get('master') or {}).get(dataset),
                        'version': record.get('version')})

    @bp.route('/api/master_data/<dataset>', methods=['PATCH'])
    def patch_dataset(dataset):
        """Full-replace edit of one dataset; validated by hydration, version
        bump. Changes apply at the next calculation."""
        if dataset not in _DATASETS:
            return jsonify({'error': f'Onbekende dataset "{dataset}".'}), 404
        record = master_store.get_current_master_record()
        if record is None:
            return jsonify({'error': 'Geen masterdata in de app. Importeer eerst een masterbestand.'}), 400
        body = request.get_json(force=True, silent=True) or {}
        if 'value' not in body:
            return jsonify({'error': 'Verwacht een "value"-veld met de nieuwe dataset-inhoud.'}), 400
        value = body['value']
        expected = _DATASETS[dataset]
        if not isinstance(value, expected):
            return jsonify({'error': f'Ongeldig type voor "{dataset}".'}), 400
        # De PATCH vervangt de HELE dataset, dus een bewerking die op een
        # oudere versie is gebaseerd zou een tussentijdse wijziging van een
        # ander tabblad volledig terugdraaien — met een 200 en een
        # versiebump, zonder dat iemand het merkt. De client stuurt daarom
        # de versie waarop zijn grid geladen is (oudere clients laten het
        # veld weg en houden het oude gedrag).
        base_version = body.get('base_version')
        if base_version is not None and base_version != record.get('version'):
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409

        # Elk getalveld, aan de serverkant (B-04): het venster weigert 'abc', een
        # rechtstreeks verzoek nu ook. Een getal als tekst ('12,5') wordt een getal.
        value, error = _checked_numbers(dataset, value)
        if error:
            return jsonify({'error': f'Wijziging geweigerd: {error}'}), 400
        # Wat niet veranderde, blijft zoals het bewaard was, zoals bij de
        # import van het masterwerkboek: in de browser is 0.0 gewoon 0 en ''
        # hetzelfde als leeg, dus bewaren zonder te wijzigen maakte van de
        # hele dataset een wijziging (strenge test G-01).
        from modules.master_workbook import absorb_equivalents
        value = absorb_equivalents((record.get('master') or {}).get(dataset), value)
        candidate = dict(record.get('master') or {})
        candidate[dataset] = value
        error, warnings = _validate_dataset_values(dataset, value, candidate)
        if error:
            return jsonify({'error': f'Wijziging geweigerd: {error}'}), 400
        try:
            _validate_master(candidate)
        except Exception as exc:
            return jsonify({'error': f'Wijziging geweigerd: {exc}'}), 400

        new_record = _save_with_version_check(record, candidate, edited=True)
        if new_record is None:
            return jsonify({'error': _VERSION_CONFLICT_ERROR}), 409
        # De spiegel op schijf blijft de actuele stand ("kijk naar de
        # master-Excel"), ook na grid-edits in de app.
        master_mirror.refresh_mirror()
        payload = _status_payload(new_record)
        payload.update({'success': True, 'requires_recalculate': True})
        if warnings:
            payload['warnings'] = warnings
        return jsonify(payload)

    return bp
