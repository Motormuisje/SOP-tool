"""
S&OP Planning Engine - Data Loader
Reads ONLY raw input sheets (not the Planning sheet).
"""

import re

import pandas as pd
import numpy as np
from datetime import datetime
from typing import Dict, List, Optional, Tuple, Set
from pathlib import Path
from collections import defaultdict

from modules.models import (
    Material, BOMItem, RoutingItem, Machine, MachineGroup,
    SafetyStockConfig, PlanningConfig, ProductType, ShiftSystem,
    ValuationParameters, SalesPriceItem, RawMaterialCost, MachineCost,
    BenchmarkThroughput, FTE_PARAM_DEFAULTS, IndirectActivity, LaborRate,
    MachineCombination, StaffingNorm, ThroughputOverride,
)

# Some sites paste their SAP stock export as raw text, so numeric cells arrive
# carrying a unit or currency and thousands separators:
#   '2833.768 TO' | '15999 PC' | '27.00 M' | '2,895,386.20    EUR' | '- 93.72    EUR'
# The minus sign may stand apart from the digits. The whitespace before the unit
# is mandatory in this pattern: it keeps codes like '054C' (storage location) and
# dates like '28.01.2027' from being read as numbers.
# The number is taken from the groups, not by stripping letters from the text:
# a unit may contain a digit ('10 M3'), which stripping glued onto the number.
_SAP_NUMBER_RE = re.compile(
    r"^\s*(-?)\s*([\d,]+(?:\.\d+)?)(?:\s+[A-Za-z][A-Za-z0-9]{0,4})?\s*$")

# `extract_files` maps 'bom', 'routing', 'stock' and 'forecast' to file paths.
# It may carry one entry that is not a path: the name of the sheet the planner
# chose for the forecast when the files were uploaded. It lives in this dict,
# and not beside it, because the dict is what a session stores and what every
# calculation and rebuild hands to the loader as a whole: a reading choice
# kept anywhere else could be left behind on one of those paths.
FORECAST_SHEET_KEY = 'forecast_sheet'
EXTRACT_FILE_KEYS = ('bom', 'routing', 'stock', 'forecast')


def _sap_code(value) -> Optional[str]:
    """A SAP code cell as text ('1' for 1, 1.0 and '1'); None when blank."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip()
    if re.fullmatch(r'-?\d+\.0+', text):
        text = text.split('.')[0]
    return text or None


def _recipe_identity(item: BOMItem) -> Tuple[str, str, str]:
    # Normalised: a column with blanks reaches pandas as float ('2.0'), and
    # '10.0' would sort before '2.0' as text.
    return tuple(_sap_code(value) or '' for value in
                 (item.bom_usage, item.bill_of_material, item.alternative_bom))


def _recipe_rank(identity: Tuple[str, str, str]):
    """Production BOM (usage 1) first, then the lowest usage, alternative, BOM number."""
    usage, bill, alternative = identity

    def number(text):
        return (0, int(text), '') if text.isdigit() else (1, 0, text)

    return (usage != '1', number(usage), number(alternative), bill)


def _recipe_label(identity: Tuple[str, str, str]) -> str:
    usage, bill, alternative = identity
    return f"verbruik {usage or '?'} (stuklijst {bill or '?'}, alternatief {alternative or '?'})"


class DataLoader:
    def __init__(self, excel_file=None, extract_files=None, config_overrides=None,
                 master_data=None):
        if excel_file is None and extract_files is None and master_data is None:
            raise ValueError(
                "Either excel_file, extract_files or master_data must be provided.")

        self.config_overrides = config_overrides or {}
        # App-managed master store (master-config vervanging): serialized
        # POST-PARSE master structures that replace the base workbook. Only
        # consulted when no workbook is given — the xlsm path is untouched.
        self.master_data = master_data

        self.extract_files = extract_files

        if excel_file is not None:
            self.file_path = Path(excel_file)
            if not self.file_path.exists():
                raise FileNotFoundError(f"File not found: {excel_file}")
            self.excel_file = pd.ExcelFile(excel_file)
        else:
            self.file_path = None
            self.excel_file = None

        self.config: Optional[PlanningConfig] = None
        self.materials: Dict[str, Material] = {}
        self.bom: List[BOMItem] = []
        self.routing: Dict[str, List[RoutingItem]] = {}
        self.machines: Dict[str, Machine] = {}
        self.machine_groups: Dict[str, MachineGroup] = {}
        self.forecasts: Dict[str, Dict[str, float]] = {}
        self.forecast_first_period: Optional[str] = None  # earliest period key in Forecast sheet
        # What the forecast reader found: the months that have a column, a
        # summary for the planner, and input that contradicts itself (read the
        # way it always was, but no basis for a new upload).
        self.forecast_periods: List[str] = []
        self.forecast_summary: Optional[dict] = None
        self.forecast_blocking: List[str] = []
        # material -> {'name', 'values'} for every material the forecast file
        # holds, also the ones the master does not plan.
        self.forecast_file_rows: Dict[str, dict] = {}
        self.stock_levels: Dict[str, float] = {}
        self.stock: Dict[str, Dict[str, float]] = {}  # NEW: includes both qty and value
        self.safety_stock: Dict[str, SafetyStockConfig] = {}
        self.periods: List[str] = []

        self.fte_hours_per_year: float = 1492
        self.shift_hours: Dict[str, float] = {}
        self.default_shift_name: str = '3-shift system'  # VBA default: FTE sheet row 4 (second dropdown option)
        # F2-CF master data. Empty on the xlsm path (the legacy workbook has no
        # sheets for them); filled by the app-managed master store. The FTE
        # engine is the only consumer, so an empty set means "no workbench
        # numbers", never a changed planning number.
        self.fte_params: Dict[str, float] = dict(FTE_PARAM_DEFAULTS)
        self.staffing_norms: Dict[str, StaffingNorm] = {}
        self.labor_rates: Dict[str, LaborRate] = {}
        self.machine_combinations: Dict[str, MachineCombination] = {}
        self.indirect_activities: Dict[str, IndirectActivity] = {}
        self.throughput_overrides: Dict[str, ThroughputOverride] = {}
        self.benchmark_throughput: Dict[str, BenchmarkThroughput] = {}
        # Storeversie waaruit de F2-CF-datasets hierboven komen (None op het
        # werkboekpad). De werkbank gebruikt hem als base_version bij opslaan.
        self.fte_master_version = None
        self.purchase_lead_times: Dict[str, int] = {}
        self.purchase_moq: Dict[str, float] = {}
        self.purchase_actuals: Dict[str, Dict[str, float]] = {}
        self.purchase_sheet_materials: Set[str] = set()
        # Botenplanning (modules/boat_plan.py): vaste aanvoer per materiaal en
        # maand uit de masterdata van de app. Een werkboek kent ze niet.
        self.boat_plan: Dict[str, Dict[str, float]] = {}
        # Omsteltijden per overgang (modules/changeover_matrix.py): per machine
        # van product naar product, uit de masterdata van de app.
        self.changeover_transitions: Dict[str, Dict[str, Dict[str, float]]] = {}
        self.purchased_and_produced: Dict[str, float] = {}
        self.bom_levels: Dict[str, int] = {}
        # BOM cycles found in the workbook (BUGS.md M6): detected and warned
        # about, never auto-fixed — cascade numbers stay untouched.
        self.bom_cycle_warnings: List[List[str]] = []
        # Numeric cells that could not be parsed (see _parse_sap_number). Surfaced
        # rather than silently defaulted, because a silent 0 is silently wrong stock.
        self.sap_number_warnings: List[Tuple[str, str]] = []
        # UoM guard (modules/uom_guard.py): kg-in-ton suspects found in the
        # loaded BOM, the confirmed conversion factors that were applied, and
        # recipes whose mass balance stays implausible. Populated by
        # _apply_uom_guard() on every load, after the BOM is parsed.
        self.uom_suspects: list = []
        self.uom_recipe_warnings: list = []
        self.uom_overrides_applied: List[Tuple[str, float, int]] = []
        self.uom_double_warnings: List[str] = []
        # Master-consistency: transactional references (BOM/forecast/stock)
        # to materials the master does not (actively) know. Populated by
        # _check_master_consistency() on every load.
        self.master_consistency_warnings: List[dict] = []
        # Data-quality findings from loading that used to reach the console
        # only: a sheet that could not be read, a cell that fell back to a
        # default. Recording them changes no number; the planner now sees on
        # which assumptions the run rests (BUGS.md L4).
        self.load_warnings: List[dict] = []

        # Financial data (NEW)
        self.sales_prices: Dict[str, SalesPriceItem] = {}
        self.material_costs: Dict[str, RawMaterialCost] = {}
        self.machine_costs: Dict[str, MachineCost] = {}
        self.valuation_params: Optional[ValuationParameters] = None

    def load_all(self) -> 'DataLoader':
        if self.file_path is not None:
            print(f"Loading raw data from: {self.file_path.name}")
        else:
            print("Loading raw data from extract files")
        print("-" * 60)

        # Master store path: hydrate every master structure from the app-
        # managed store instead of the base workbook. The store holds the
        # OUTPUT of the xlsm loaders (serialized once at import), so this is
        # deserialization, not a second parser. Transactional data still
        # comes from the monthly extracts below.
        if self.master_data is not None and self.excel_file is None:
            from modules.master_data import finalize_shift_systems, hydrate_loader
            hydrate_loader(self, self.master_data)
            # pap_replace: de store levert de masterdefault, de sessie-
            # override is de volledige PAP-set van deze sessie (zie
            # _apply_pap_override) — mergen zou verwijderingen negeren.
            self._apply_config_overrides(pap_replace=True)
            finalize_shift_systems(self)
            self._apply_valuation_overrides()
            self._extend_machine_availability_to_periods()
            print(f"  Master store: {len(self.materials)} materials, "
                  f"{len(self.machines)} machines (schema v{self.master_data.get('schema_version')})")

        # Always load config/materials/machines from xlsm when available
        if self.excel_file is not None:
            self._load_config()
            self._apply_config_overrides()
            self._load_fte_config()
            self._load_materials()

        # BOM: extract file takes priority, else xlsm
        if self.extract_files:
            self._load_bom_from_extract()
        else:
            self._load_bom()

        if self.excel_file is not None:
            self._load_machines()

        # Routing: extract file takes priority, else xlsm
        if self.extract_files:
            self._load_routing_from_extract()
        else:
            self._load_routing()

        # Forecast: extract file takes priority, else xlsm
        if self.extract_files:
            self._load_forecast_from_extract()
        else:
            self._load_forecasts()

        # Stock: extract file takes priority, else xlsm
        if self.extract_files:
            self._load_stock_from_extract()
        else:
            self._load_stock_levels()

        if self.excel_file is not None:
            self._load_safety_stock()
            self._load_purchase_sheet()
            self._load_purchase_actuals()

        self._calculate_bom_levels()
        self._warn_on_bom_cycles()

        if self.excel_file is not None:
            self._load_avg_sales_price()
            self._load_cost_raw_material()
            self._load_cost_machine_hour()
            self._load_valuation_params()
            # App-managed master data overlays the workbook (the app is the
            # source of truth once a master store exists): store entries
            # replace matching workbook entries and add app-only ones, while
            # the workbook keeps supplying Config anchors, transactional
            # sheets and purchase actuals. Without a store this is a no-op.
            if self.master_data is not None:
                from modules.master_data import overlay_master_data
                overlay_master_data(self, self.master_data)
                if getattr(self, 'master_overlay_skipped', None) is None:
                    print(f"  Master store overlay: {len(self.master_data.get('materials') or [])} "
                          f"materialen (app is bron van waarheid)")
            self._apply_valuation_overrides()

        # UoM-guard en masterdata-consistentie draaien op de DEFINITIEVE
        # master, dus ná de store-overlay: eerder oordeelden ze over
        # werkboekdata die daarna nog door de app-masterdata werd vervangen
        # (materiaal in de app toegevoegd → warning bleef; in de app
        # gedeactiveerd → warning ontbrak; store-only verpakking → valse
        # UoM-verdachten).
        self._apply_uom_guard()
        self._check_master_consistency()

        print("-" * 60)
        print(f"  Materials: {len(self.materials)}, BOM: {len(self.bom)}, Routings: {sum(len(v) for v in self.routing.values())}")
        print(f"  Machines: {len(self.machines)}, Groups: {len(self.machine_groups)}")
        print(f"  Forecasts: {len(self.forecasts)}, Stock: {len(self.stock_levels)}, Safety: {len(self.safety_stock)}")
        ml = max(self.bom_levels.values()) if self.bom_levels else 0
        print(f"  BOM levels: {ml+1} (0..{ml})")
        return self

    def _safe_float(self, value, default=0.0):
        if pd.isna(value):
            return default
        try:
            return float(value)
        except (ValueError, TypeError):
            return default

    @staticmethod
    def _norm_material(value) -> str:
        """Normalise a material number so it keys consistently across sheets.

        Sheets differ in whether they store material numbers as text or as
        numbers. When a sheet stores them numerically, pandas hands back
        600004481.0, and `str()` turns that into '600004481.0' — which matches
        nothing in the material master ('600004481'), so the row silently joins
        to nothing. Whole numbers are therefore rendered in integral form.
        """
        if value is None:
            return ""
        if isinstance(value, bool):
            return str(value)
        if isinstance(value, (int, np.integer)):
            return str(int(value))
        if isinstance(value, (float, np.floating)):
            if pd.isna(value):
                return ""
            return str(int(value)) if float(value).is_integer() else str(value)
        text = str(value).strip()
        if re.fullmatch(r"-?\d+\.0+", text):  # already stringified as '600004481.0'
            text = text.split(".")[0]
        return text

    def _parse_sap_number(self, value, default: float = 0.0, context: str = "") -> float:
        """Read a numeric cell that may carry SAP unit/currency formatting.

        Real numbers pass straight through, so workbooks that already store
        numerics (NLX1, Winterswijk) parse exactly as before. Text that does not
        match the SAP number shape is recorded in `sap_number_warnings` instead of
        quietly becoming `default`: unlike `_safe_float`, this must never turn an
        unreadable stock figure into a silent 0.
        """
        if value is None:
            return default
        if pd.api.types.is_scalar(value) and pd.isna(value):
            return default
        if isinstance(value, bool):
            return default
        if isinstance(value, (int, float, np.integer, np.floating)):
            return float(value)

        text = str(value).strip()
        if not text or text.lower() == "nan":
            return default
        try:
            return float(text)  # plain numeric string
        except ValueError:
            pass
        match = _SAP_NUMBER_RE.match(text)
        if not match:
            self.sap_number_warnings.append((context, text))
            return default
        sign, digits = match.groups()
        try:
            return float(sign + digits.replace(",", ""))  # comma = thousands
        except ValueError:
            self.sap_number_warnings.append((context, text))
            return default

    def _warn_load(self, source: str, message: str, echo: bool = True) -> None:
        """Record a load warning for the UI and echo it to the console.

        `source` names the sheet or dataset, `message` is user-facing Dutch.
        Recording never changes a number: every caller keeps the fallback it
        already had.
        """
        # getattr: loaders built without __init__ (store hydration, tests)
        # must not fail on the very path that reports a problem.
        warnings = getattr(self, 'load_warnings', None)
        if warnings is None:
            warnings = self.load_warnings = []
        entry = {'source': source, 'message': message}
        if entry not in warnings:
            warnings.append(entry)
        if echo:
            print(f"  >> WAARSCHUWING [{source}]: {message}")

    def _record_extract_row(self, extract: str, sheet: str, columns, index, role: str,
                            **details) -> None:
        """What an extract loader took one row of its sheet for.

        For the upload check, which draws it over the sheet. `index` is the
        row's position under the header row (the pandas index), `columns` the
        header as pandas read it. Recording never changes what is read.
        """
        # getattr: loaders built without __init__ (store hydration, tests).
        reading = getattr(self, 'extract_reading', None)
        if reading is None:
            reading = self.extract_reading = {}
        entry = reading.setdefault(extract, {'sheet': sheet, 'columns': [str(c) for c in columns],
                                             'rows': []})
        entry['rows'].append(dict(index=int(index), role=role, **details))

    def _report_sap_number_warnings(self, where: str):
        if not self.sap_number_warnings:
            return
        print(f"  WARNING: {len(self.sap_number_warnings)} unreadable numeric cell(s) in {where}; "
              f"treated as 0 — check the export formatting:")
        for ctx, raw in self.sap_number_warnings[:5]:
            print(f"    {ctx}: {raw!r}")
        examples = ', '.join(f"{ctx} = {raw!r}" for ctx, raw in self.sap_number_warnings[:3])
        self._warn_load(where, (
            f"{len(self.sap_number_warnings)} getalcel(len) niet leesbaar en als 0 gerekend "
            f"(bijv. {examples}). Controleer de opmaak van de export."))

    def _load_config(self):
        try:
            df = pd.read_excel(self.excel_file, sheet_name='Config')
            initial_date = datetime(2025, 12, 1)
            forecast_months = 12
            forecast_actuals_months = 12
            site = "NLX1"
            unlimited_machine = ["PBA99"]
            align_to_month = True  # Line 01 carries the forecast of its own month

            for col in df.columns:
                if isinstance(col, datetime):
                    initial_date = col
                    break

            for _, row in df.iterrows():
                param = str(row.iloc[0]) if pd.notna(row.iloc[0]) else ""
                value = row.iloc[1] if len(row) > 1 and pd.notna(row.iloc[1]) else None
                if param == "ForecastMonths" and value:
                    forecast_months = int(value)
                elif param == "ForecastActualsMonths" and value:
                    forecast_actuals_months = int(value)
                elif param == "Site" and value:
                    site = str(value)
                elif param == "MachineUnlimitedCapacity" and value:
                    unlimited_machine = [m.strip() for m in str(value).split(',') if m.strip()]
                elif param == "ForecastAlignToMonth" and value is not None:
                    align_to_month = str(value).strip().lower() in ('1', 'true', 'yes', 'ja', 'x')
                elif param == "PurchasedAndProducedMaterials" and value:
                    for entry in str(value).split(','):
                        parts = entry.strip().split(':')
                        if len(parts) == 2:
                            self.purchased_and_produced[parts[0].strip()] = float(parts[1].strip())

            self.config = PlanningConfig(
                initial_date=initial_date, forecast_months=forecast_months,
                site=site, unlimited_capacity_machine=unlimited_machine,
                forecast_align_to_month=align_to_month,
            )
            self.forecast_actuals_months = forecast_actuals_months
            self.periods = self.config.get_periods()
            print(f"  Config: {forecast_months}mo from {initial_date.strftime('%Y-%m')}, site={site}")
            print(f"  ForecastActualsMonths: {forecast_actuals_months}")
            if self.purchased_and_produced:
                print(f"  PurchasedAndProduced: {self.purchased_and_produced}")
        except Exception as e:
            # The Config sheet fixes the site, the start month and the forecast
            # anchor. The old fallback (December 2025, NLX1) never produced a
            # run on this path anyway: it left forecast_actuals_months unset
            # and the engine died on an AttributeError (BUGS.md M2). Say what
            # is wrong instead of planning on invented anchors.
            raise ValueError(
                "Config-sheet ontbreekt of is onleesbaar; zonder site, startmaand en "
                f"ForecastActualsMonths kan er niet gerekend worden ({type(e).__name__}: {e})"
            ) from e

    def _apply_config_overrides(self, pap_replace: bool = False):
        """Apply global config overrides on top of what was read from the xlsm Config sheet."""
        ov = self.config_overrides
        if not ov or self.config is None:
            return
        if ov.get('site'):
            self.config.site = ov['site']
        if ov.get('forecast_months'):
            self.config.forecast_months = int(ov['forecast_months'])
            self.periods = self.config.get_periods()
        if ov.get('unlimited_machines'):
            machines = [m.strip() for m in str(ov['unlimited_machines']).split(',') if m.strip()]
            if machines:
                self.config.unlimited_capacity_machine = machines
        if ov.get('forecast_align_to_month') is not None:
            self.config.forecast_align_to_month = bool(ov['forecast_align_to_month'])
        self._apply_pap_override(replace=pap_replace)
        if ov.get('site'):
            print(f"  [config override] site={self.config.site}, unlimited={self.config.unlimited_capacity_machine}")

    def _apply_pap_override(self, replace: bool = False):
        """Pas de sessie-PAP-override (wat-als) toe op de huidige basis.

        Apart aanroepbaar omdat de master-store-overlay de basis LATER kan
        vervangen (masterdefault); de sessie-override moet daarna opnieuw
        winnen.

        De override-string is een VOLLEDIGE opgave van de PAP-set van deze
        sessie (de editor schrijft altijd de hele lijst weg), geen delta.
        Met de masterstore als basis vervangt hij die basis daarom
        (``replace=True``): anders kon een via de editor VERWIJDERDE split
        nooit verdwijnen — de masterdefault zette hem bij elke herbouw stil
        terug. Op het werkboekpad blijft het een merge over de
        werkboekbasis (historisch gedrag, golden-relevant). Een lege string
        betekent BEWUST leeg en is dus iets anders dan 'geen override'."""
        ov = self.config_overrides or {}
        if 'purchased_and_produced' not in ov:
            return
        parsed = {}
        for entry in str(ov.get('purchased_and_produced') or '').split(','):
            parts = entry.strip().split(':')
            if len(parts) == 2:
                try:
                    parsed[parts[0].strip()] = float(parts[1].strip())
                except ValueError:
                    pass
        if replace:
            self.purchased_and_produced = parsed
        else:
            self.purchased_and_produced.update(parsed)

    def _apply_valuation_overrides(self):
        """Override valuation parameters with values from global config."""
        ov = self.config_overrides.get('valuation_params')
        if not ov:
            return
        self.valuation_params = ValuationParameters(
            direct_fte_cost_per_month=float(ov.get('1', 0) or 0),
            indirect_fte_cost_per_month=float(ov.get('2', 0) or 0),
            overhead_cost_per_month=float(ov.get('3', 0) or 0),
            sga_cost_per_month=float(ov.get('4', 0) or 0),
            depreciation_per_year=float(ov.get('5', 0) or 0),
            net_book_value=float(ov.get('6', 0) or 0),
            days_sales_outstanding=int(float(ov.get('7', 0) or 0)),
            days_payable_outstanding=int(float(ov.get('8', 0) or 0)),
        )
        print("  [config override] valuation_params applied")

    def _load_fte_config(self):
        try:
            df = pd.read_excel(self.excel_file, sheet_name='FTE sheet')
            shift_entries_ordered = []
            for _, row in df.iterrows():
                type_val = str(row.get('Type', '')).strip()
                hours = row.get('Hours per year')
                if pd.notna(hours):
                    if type_val == 'FTE':
                        self.fte_hours_per_year = float(hours)
                    elif '2-shift' in type_val.lower():
                        self.shift_hours['2-shift system'] = float(hours) / 12
                        shift_entries_ordered.append('2-shift system')
                    elif '3-shift' in type_val.lower():
                        self.shift_hours['3-shift system'] = float(hours) / 12
                        shift_entries_ordered.append('3-shift system')
                    elif '24/7' in type_val.lower():
                        self.shift_hours['24/7 production'] = float(hours) / 12
                        shift_entries_ordered.append('24/7 production')
            # VBA MachineGroupShiftAvailability: default AUX1 = FTE sheet row 4 = second dropdown option
            # (dropdown lists shift entries starting from row 3; row 4 is index 1 = second shift entry)
            if len(shift_entries_ordered) >= 2:
                self.default_shift_name = shift_entries_ordered[1]
            elif len(shift_entries_ordered) == 1:
                self.default_shift_name = shift_entries_ordered[0]
            if '3-shift system' not in self.shift_hours:
                self.shift_hours['3-shift system'] = 520
            print(f"  FTE config: {self.fte_hours_per_year} hours/year, default shift: {self.default_shift_name}")
        except Exception as e:
            print(f"  FTE config warning: {e}")
            self.shift_hours = {'3-shift system': 520}
            self._warn_load('FTE', (
                "FTE-sheet niet (volledig) gelezen; ploeguren rekenen met de standaard van "
                f"520 uur per maand in 3-ploegendienst. Oorzaak: {type(e).__name__}: {e}"))

    def _load_materials(self):
        df = pd.read_excel(self.excel_file, sheet_name='Material master')
        for _, row in df.iterrows():
            mat_num = str(row.get('Material number (SKU)', '')).strip()
            if not mat_num or mat_num == 'nan':
                continue
            product_type_str = str(row.get(
                'Product type (packaged material/bulk material/raw material/packaging goods/other)', ''))
            self.materials[mat_num] = Material(
                material_number=mat_num,
                name=str(row.get('Material name (SKU)', '')),
                product_type=ProductType.from_string(product_type_str),
                product_family=str(row.get('Product family', '') or ''),
                spc_product=str(row.get('SPC product', '') or '') if pd.notna(row.get('SPC product')) else '',
                product_cluster=str(row.get('Product cluster', '') or '') if pd.notna(row.get('Product cluster')) else '',
                product_name=str(row.get('Product name', '') or '') if pd.notna(row.get('Product name')) else '',
                production_line=str(row.get('Production line', '') or '') if pd.notna(row.get('Production line')) else None,
                grouped_production_line=str(row.get('Grouped production line', '') or '') if pd.notna(row.get('Grouped production line')) else None,
                mill_machine_group=str(row.get('Mill machine group', '') or '') if pd.notna(row.get('Mill machine group')) else None,
                packaging_machine_group=str(row.get('Packaging machine group', '') or '') if pd.notna(row.get('Packaging machine group')) else None,
                truck_operation=int(row.get('Truck operation', 0)) if pd.notna(row.get('Truck operation')) else 0,
                fte_requirements=float(row.get('FTE requirements', 0)) if pd.notna(row.get('FTE requirements')) else 0,
                ton_per_truck=float(row.get('Ton per truck')) if pd.notna(row.get('Ton per truck')) else None,
                time_per_truck=float(row.get('Time per truck')) if pd.notna(row.get('Time per truck')) else None,
                control_room=int(row.get('Control Room', 0)) if pd.notna(row.get('Control Room')) else 0,
                default_inventory_value=self._safe_float(row.get('Default inventory value', 0)),
                is_active=(row.get('Active', 1) if pd.notna(row.get('Active', 1)) else 1) == 1,
                product_type_raw=product_type_str,
            )
        print(f"  Materials: {len(self.materials)}")

    # Recognized names for an optional component-UoM column in the BOM
    # sheet/extract. Today's SAP export lacks the column; when it appears,
    # units become authoritative and the heuristic guard steps back.
    _BOM_UOM_COLUMNS = {'component uom', 'component unit', 'component base unit', 'meins'}

    @classmethod
    def _find_bom_uom_column(cls, df) -> Optional[str]:
        for col in df.columns:
            if str(col).strip().lower() in cls._BOM_UOM_COLUMNS:
                return col
        return None

    @staticmethod
    def _component_uom_and_factor(row, uom_col) -> Tuple[Optional[str], float]:
        """Read the component unit (if any) and the mass factor to tons.

        Non-mass units (PC, ST, PAL, ...) return factor 1.0: piece goods are
        not converted, only marked so the UoM guard excludes them from the
        mass balance.
        """
        from modules.uom_guard import MASS_UNIT_FACTORS
        if uom_col is None:
            return None, 1.0
        unit = str(row.get(uom_col, '') or '').strip().upper()
        if not unit or unit == 'NAN':
            return None, 1.0
        return unit, MASS_UNIT_FACTORS.get(unit, 1.0)

    def _apply_uom_guard(self):
        """Apply confirmed UoM conversions, then scan the BOM for suspects.

        Runs on every load, directly after the BOM is parsed and before any
        engine consumes it. Overrides arrive via config_overrides
        ('uom_overrides': {component -> factor}) so every rebuild path applies
        them identically. Detection runs AFTER application, which makes the
        pass idempotent: converted components have plausible ratios and are
        not re-flagged. Detection never mutates anything — suspects are
        surfaced for the user to confirm, and only confirmed factors are
        ever applied.
        """
        from modules.uom_guard import analyze_bom, apply_uom_overrides

        overrides = self.config_overrides.get('uom_overrides') or {}
        self.uom_overrides_applied = apply_uom_overrides(self.bom, overrides)
        self.uom_double_warnings = []
        for component, factor, rows in self.uom_overrides_applied:
            if rows:
                print(f"  [uom] conversion applied to {component}: x{factor} ({rows} BOM rows)")
                self._warn_if_double_converted(component)

        # Packaging goods (big bags, pallets) legitimately ride along at 1-2
        # pieces per ton: the material master knows their type, so they stay
        # outside the mass balance instead of tripping it.
        piece_components = {
            num for num, mat in self.materials.items()
            if mat.product_type == ProductType.PACKAGING_GOODS
        }
        self.uom_suspects, self.uom_recipe_warnings = analyze_bom(
            self.bom, piece_components=piece_components)
        if self.uom_suspects:
            names = ', '.join(s.component_material for s in self.uom_suspects)
            print(f"  [uom] WARNING: {len(self.uom_suspects)} component(s) look kg-entered "
                  f"in ton recipes: {names} — user confirmation required")
        for w in self.uom_recipe_warnings:
            print(f"  [uom] WARNING: recipe {w.parent_material} (PV {w.production_version}) "
                  f"mass balance {w.total_ratio:.2f} stays implausible after reclassification")

    def _check_master_consistency(self):
        """Flag transactional references to materials the master does not
        (actively) know.

        This is the June-2026 failure class: a component appears in the BOM
        extract while its master record is missing or deactivated, and every
        downstream number silently degrades (no product family, no price, no
        safety stock). Detection only — nothing is mutated; the warnings ride
        along to the UI next to the UoM guard.
        """
        if not self.materials:
            return
        refs: Dict[str, set] = {}

        def ref(material, where):
            m = str(material).strip()
            if m and m.lower() != 'nan':
                refs.setdefault(m, set()).add(where)

        # Only BOM and forecast references create planning numbers; the stock
        # sheet is a full SAP dump (spares, consignment, packaging variants)
        # that legitimately exceeds the planning master — judging it would
        # bury the real signal in hundreds of stock-only rows.
        for b in self.bom:
            ref(b.parent_material, 'BOM')
            ref(b.component_material, 'BOM')
        for m in self.forecasts:
            ref(m, 'forecast')

        self.master_consistency_warnings = []
        for m, wheres in sorted(refs.items()):
            mat = self.materials.get(m)
            if mat is None:
                issue = 'missing'
            elif not mat.is_active:
                issue = 'inactive'
            else:
                continue
            self.master_consistency_warnings.append({
                'material': m,
                'material_name': getattr(mat, 'name', '') if mat else '',
                'issue': issue,
                'referenced_in': sorted(wheres),
            })
        if self.master_consistency_warnings:
            missing = sum(1 for w in self.master_consistency_warnings if w['issue'] == 'missing')
            inactive = len(self.master_consistency_warnings) - missing
            print(f"  [master] WARNING: {missing} material(s) referenced in transactional "
                  f"data without master record, {inactive} deactivated but still referenced")

    def _warn_if_double_converted(self, component: str):
        """Warn when an applied override leaves doses below 0.1 g per ton.

        That signals the source BOM was meanwhile fixed at the origin (SAP or
        a hand-edited workbook) while the stored factor still applies — the
        dose got converted twice and is now silently ~1000x too small.
        """
        ratios = [i.quantity_per for i in self.bom
                  if i.component_material == component and i.quantity_per > 0]
        if ratios and max(ratios) < 1e-4:
            print(f"  [uom] WARNING: {component} ends up below 0.1 g/ton after conversion — "
                  f"source data may already be converted; review the stored factor")
            # Surfaced to the UI (config card + guard dialog): a console-only
            # warning never reaches the planner who must act on it.
            self.uom_double_warnings.append(component)

    def _keep_one_bom_per_parent(self, source: str) -> Dict[int, Tuple[Tuple[str, str, str], Tuple[str, str, str]]]:
        """Keep one recipe per parent: the production BOM.

        SAP can hold several BOMs for one material: BOM usage 1 (production),
        2 (engineering), 3 (universal), ..., or alternatives. The engine takes
        one quantity per parent and component, so with several BOMs the last
        row of the file silently won while the row label showed the first
        (Winterswijk 600007770: three BOMs in usage 1, 2 and 3; planned with
        the last one). The production BOM (usage 1) is kept, else the
        lowest usage; within it the lowest alternative. Every parent where a
        choice was made is named in a load warning.

        Returns, for each dropped item (by id), (its recipe, the kept recipe).
        """
        groups: Dict[Tuple[str, str], List[BOMItem]] = defaultdict(list)
        for item in self.bom:
            groups[(item.plant, item.parent_material)].append(item)
        dropped = {}
        for (_plant, parent), items in groups.items():
            recipes = sorted({_recipe_identity(item) for item in items}, key=_recipe_rank)
            if len(recipes) < 2:
                continue
            kept = recipes[0]
            for item in items:
                identity = _recipe_identity(item)
                if identity != kept:
                    dropped[id(item)] = (identity, kept)
            name = items[0].parent_name or ''
            which = ('de productiestuklijst' if kept[0] == '1'
                     else 'de stuklijst met het laagste verbruik (er is geen productiestuklijst, verbruik 1)')
            self._warn_load(source, (
                f"Materiaal {parent}{f' ({name})' if name else ''} heeft {len(recipes)} stuklijsten; "
                f"gerekend wordt met {which}, {_recipe_label(kept)}. Niet gebruikt: "
                f"{'; '.join(_recipe_label(r) for r in recipes[1:])}."))
        if dropped:
            self.bom = [item for item in self.bom if id(item) not in dropped]
        return dropped

    def _load_bom(self):
        df = pd.read_excel(self.excel_file, sheet_name='BOM')
        print(f"  BOM columns: {list(df.columns)}")
        uom_col = self._find_bom_uom_column(df)
        for _, row in df.iterrows():
            parent = str(row.get('Material', '')).strip()
            component = str(row.get('Component', '')).strip()
            if not parent or not component or parent == 'nan' or component == 'nan':
                continue
            plant = str(row.get('Plant', '')).strip()
            if self.config and self.config.site and plant and plant != self.config.site:
                continue
            qty = row.get('BILLOFMATERIALITEMQUANTITY', 0)
            if pd.isna(qty) or qty == 0:
                continue
            header_qty = row.get('BOM Header Quantity in Base UoM', 1)
            if pd.isna(header_qty) or header_qty == 0:
                header_qty = 1
            component_uom, uom_factor = self._component_uom_and_factor(row, uom_col)
            qty_per = float(qty) / float(header_qty) * uom_factor
            is_coproduct = row.get('Co-product', '') == 'X' or float(qty) < 0
            self.bom.append(BOMItem(
                plant=str(row.get('Plant', '')),
                parent_material=parent, parent_name=str(row.get('Material Name', '')),
                component_material=component, component_name=str(row.get('Component Description', '')),
                quantity_per=qty_per, bom_header_quantity=float(header_qty),
                is_coproduct=is_coproduct,
                production_version=str(row.get('PV', '')) if pd.notna(row.get('PV')) else None,
                component_uom=component_uom,
                bill_of_material=str(row.get('Bill of Material', '')) if pd.notna(row.get('Bill of Material')) else None,
                alternative_bom=str(row.get('Alternative BOM', '')) if pd.notna(row.get('Alternative BOM')) else None,
                bom_usage=_sap_code(row.get('BOM Usage')),
            ))
        self._keep_one_bom_per_parent('BOM')
        print(f"  BOM: {len(self.bom)} items")

    def _load_machines(self):
        df = pd.read_excel(self.excel_file, sheet_name='OEE + Machine groups')
        period_columns = []
        for col in df.columns:
            if isinstance(col, datetime):
                ps = col.strftime('%Y-%m')
                if ps in self.periods:
                    period_columns.append((col, ps))
        groups: Dict[str, List[str]] = {}
        for _, row in df.iterrows():
            mc = str(row.get('Machine code', '')).strip()
            if not mc or mc == 'nan':
                continue
            avail = {}
            for col, ps in period_columns:
                val = row.get(col)
                if not pd.notna(val):
                    continue
                raw_avail = float(val)
                avail[ps] = raw_avail if raw_avail <= 2.0 else raw_avail / 100.0
                if len(avail) == 1:   # first period for this machine
                    print(f"  OEE avail sample ({mc}): raw={raw_avail} -> stored={avail.get(ps, raw_avail)}")
            if self.periods:
                first_avail = next(iter(avail.values()), 1.0)
                last_avail = first_avail
                for ps in self.periods:
                    if ps in avail:
                        last_avail = avail[ps]
                    else:
                        avail[ps] = last_avail
            oee_raw = row.get('OEE (%)', 0.8)
            if pd.notna(oee_raw):
                oee = float(oee_raw)
            else:
                # A blank cell used to load as NaN. Every capacity formula
                # guards with `oee > 0`, so the hours were already computed as
                # if OEE were 100% — but the NaN itself reached the machines
                # JSON (not valid JSON) and the reset baseline. Keep the
                # numbers, drop the NaN, and tell the planner (BUGS.md M3).
                oee = 1.0
                self._warn_load('OEE + Machine groups', (
                    f"OEE ontbreekt voor machine {mc}; gerekend met 100%."))
            if oee > 1:
                oee = oee / 100
            mg = str(row.get('Machine group', '')) if pd.notna(row.get('Machine group')) else None
            ss = ShiftSystem.THREE_SHIFT
            if mc in self.config.unlimited_capacity_machine:
                ss = ShiftSystem.UNLIMITED
            mid = str(row.get('MachineID', mc))
            if mc in self.machines:
                # Detection only (BUGS.md L5): the last row still wins for the
                # machine itself and the group still lists the code once per
                # row, exactly as before. Whether a double row should count
                # once is a question for the source workbook, not the loader.
                self._warn_load('OEE + Machine groups', (
                    f"Machine {mc} staat meer dan één keer in de sheet; de laatste rij "
                    "bepaalt OEE en beschikbaarheid en de machine telt per rij mee in "
                    "haar groep. Verwijder de dubbele rij in de bron."))
            self.machines[mc] = Machine(
                machine_id=mid, machine_code=mc, name=str(row.get('Machine name', mc)),
                oee=oee, machine_group=mg if mg != 'nan' else None,
                availability_by_period=avail, shift_system=ss
            )
            if mg and mg != 'nan':
                groups.setdefault(mg, []).append(mc)
        self._extend_machine_availability_to_periods()
        for gid, mcs in groups.items():
            self.machine_groups[gid] = MachineGroup(group_id=gid, machine_codes=mcs, shift_system=ShiftSystem.THREE_SHIFT)
        print(f"  Machines: {len(self.machines)}, Groups: {len(self.machine_groups)}")

    def _extend_machine_availability_to_periods(self):
        for machine in self.machines.values():
            avail = dict(getattr(machine, 'availability_by_period', {}) or {})
            if not self.periods:
                machine.availability_by_period = avail
                continue
            known = sorted(avail.items())
            if not known:
                machine.availability_by_period = {ps: 1.0 for ps in self.periods}
                continue
            known_idx = 0
            last_avail = known[0][1]
            for ps in self.periods:
                while known_idx < len(known) and known[known_idx][0] <= ps:
                    last_avail = known[known_idx][1]
                    known_idx += 1
                if ps not in avail:
                    avail[ps] = last_avail
            machine.availability_by_period = avail

    def _load_routing(self):
        df = pd.read_excel(self.excel_file, sheet_name='Routing')
        for _, row in df.iterrows():
            mat = str(row.get('Material', '')).strip()
            if not mat or mat == 'nan':
                continue
            wc = str(row.get('Work Center', '')).strip()
            if not wc:
                continue
            plant = str(row.get('Plant', '')).strip()
            if self.config and self.config.site and plant and plant != self.config.site:
                continue
            ri = RoutingItem(
                plant=str(row.get('Plant', '')), material=mat,
                material_description=str(row.get('Material Description', '')),
                work_center=wc,
                base_quantity=float(row.get('Base Quantity', 1)) if pd.notna(row.get('Base Quantity')) else 1,
                standard_time=float(row.get('Standard Value 01', 0)) if pd.notna(row.get('Standard Value 01')) else 0,
                production_version=str(row.get('PV', '')) if pd.notna(row.get('PV')) else None
            )
            self.routing.setdefault(mat, []).append(ri)
        print(f"  Routing: {sum(len(v) for v in self.routing.values())} items")

    @staticmethod
    def _find_anchor(df_raw: pd.DataFrame):
        """Zoek de cel met '@' — anker linksboven van de tabel.
        Geeft (row_pos, col_pos) terug als integer positie-indices, of None als niet gevonden."""
        for r_pos in range(len(df_raw)):
            for c_pos in range(len(df_raw.columns)):
                val = df_raw.iloc[r_pos, c_pos]
                if str(val).strip() == '@':
                    return (r_pos, c_pos)
        return None

    @staticmethod
    def _find_header_row(df_raw: pd.DataFrame, keyword: str) -> Optional[int]:
        """Zoek de eerste rij waarin een cel exact gelijk is aan keyword (trimmed, case-insensitief).
        Exact match voorkomt false positives op data rijen die het woord toevallig bevatten."""
        kw = keyword.strip().lower()
        for r_pos in range(len(df_raw)):
            for c_pos in range(len(df_raw.columns)):
                if str(df_raw.iloc[r_pos, c_pos]).strip().lower() == kw:
                    return r_pos
        return None

    def _load_forecasts(self):
        df_raw = pd.read_excel(self.excel_file, sheet_name='Forecast sheet', header=None)
        anchor = self._find_anchor(df_raw)
        if anchor:
            r, c = anchor
            # @ is een markering: de rij erna bevat de echte headers, twee rijen erna de data
            headers = [str(h).strip() for h in df_raw.iloc[r + 1, c:].tolist()]
            df = df_raw.iloc[r + 2:, c:].copy()
            df.columns = headers
            df = df.reset_index(drop=True)
        else:
            df = pd.read_excel(self.excel_file, sheet_name='Forecast sheet')
        period_columns = []
        for col in df.columns:
            cs = str(col).strip()
            if '/' in cs and 'M' in cs:
                try:
                    parts = cs.replace(' ', '').split('/')
                    ps = f"{parts[0]}-{parts[1].replace('M', '').zfill(2)}"
                    period_columns.append((col, ps))
                except Exception:
                    pass
        # Record first period in the Forecast sheet for positional anchoring in ForecastEngine
        if period_columns:
            self.forecast_first_period = period_columns[0][1]
        unmatched = []
        read_rows = []
        for _, row in df.iterrows():
            mn = self._norm_material(row.get('Material number', ''))
            if not mn or mn == 'nan':
                continue
            fd = {}
            for col, ps in period_columns:
                val = row.get(col)
                # Store ALL values including zeros - Excel AVERAGE counts zeros, only ignores blanks
                if pd.notna(val):
                    try:
                        fd[ps] = float(val)
                    except (ValueError, TypeError):
                        # Non-numeric (e.g. stray header row mistakenly in data) — skip
                        pass
            read_rows.append((mn, fd))
            # Include material if it's in material master (even if all zeros for active ones)
            mat = self.materials.get(mn)
            if mat and not mat.is_active:
                continue  # Always skip inactive materials
            if mat is None:
                # Stored anyway (unchanged behaviour), but a forecast that joins to
                # no material is never planned — surface it instead of losing it quietly.
                unmatched.append(mn)
            if mat and fd is not None:
                self.forecasts[mn] = fd if fd else {}
            elif fd:
                self.forecasts[mn] = fd
        print(f"  Forecasts: {len(self.forecasts)} materials")
        if unmatched:
            print(f"  WARNING: {len(unmatched)} forecast row(s) match no material in the material "
                  f"master — that demand is NOT planned: {unmatched[:5]}")
        # Reported, not refused: this reader's parsing is deliberately left as it is.
        if not period_columns:
            self._warn_load('Forecast', (
                "Blad 'Forecast sheet' heeft geen maandkolommen (koppen zoals 2025/M10); "
                "het plan heeft daardoor geen vraag."))
        elif not read_rows:
            self._warn_load('Forecast', (
                "Blad 'Forecast sheet' heeft geen materiaalregels onder de kolom "
                "'Material number'; het plan heeft daardoor geen vraag."))
        self._record_forecast_summary('Forecast sheet', None, 'Material number',
                                      [ps for _col, ps in period_columns], read_rows)

    def _load_stock_levels(self):
        df = pd.read_excel(self.excel_file, sheet_name='Stock level sheet')
        for _, row in df.iterrows():
            mat = str(row.get('Material', '')).strip()
            if not mat or mat == 'nan':
                continue
            plant = str(row.get('Plant', '')).strip() if pd.notna(row.get('Plant')) else ''
            if self.config and self.config.site and plant and plant != self.config.site:
                continue
            # VBA uses Unrestricted Stock only (not Total Stock which includes blocked)
            total_qty = self._parse_sap_number(row.get('Unrestricted Stock'), 0, f"{mat} Unrestricted Stock")
            total_value = self._parse_sap_number(row.get('Total Value'), 0, f"{mat} Total Value")
            total_stock_qty = self._parse_sap_number(row.get('Total Stock'), 0, f"{mat} Total Stock")
            # VBA ValueStartStockLevel uses column 17 = "Value of Unrestricted Stock"
            value_unrestricted = self._parse_sap_number(row.get('Value of Unrestricted Stock'), 0,
                                                       f"{mat} Value of Unrestricted Stock")
            
            self.stock_levels[mat] = self.stock_levels.get(mat, 0) + total_qty
            
            # Store both quantity and value for inventory valuation
            if mat not in self.stock:
                self.stock[mat] = {'Total Stock': 0, 'Total Value': 0, 'Value Unrestricted': 0}
            self.stock[mat]['Total Stock'] += total_stock_qty
            self.stock[mat]['Total Value'] += total_value
            self.stock[mat]['Value Unrestricted'] += value_unrestricted
            
        print(f"  Stock levels: {len(self.stock_levels)}")
        self._report_sap_number_warnings("Stock level sheet")

    # ===== Extract-file loaders (multi-file upload mode) =====

    def _load_bom_from_extract(self):
        """Load BOM data from extract file (S_OP_GTB_BOM_Extract), sheet 'EXP_BOM'.

        Column headers are identical to the 'BOM' tab in the xlsm.
        Applies the same filtering and transformation logic as _load_bom().
        """
        df = pd.read_excel(self.extract_files['bom'], sheet_name='EXP_BOM', header=0)
        df['Material'] = df['Material'].astype(str)
        df['Component'] = df['Component'].astype(str)
        df['Bill of Material'] = df['Bill of Material'].astype(str).str.zfill(8)
        print(f"  BOM (extract) columns: {list(df.columns)}")
        uom_col = self._find_bom_uom_column(df)

        def record(index, role, **details):
            self._record_extract_row('bom', 'EXP_BOM', df.columns, index, role, **details)

        read_rows = {}     # id(item) -> its row index, to mark a recipe that is not used
        for index, row in df.iterrows():
            parent = str(row.get('Material', '')).strip()
            component = str(row.get('Component', '')).strip()
            if not parent or not component or parent == 'nan' or component == 'nan':
                record(index, 'no_material')
                continue
            plant = str(row.get('Plant', '')).strip()
            if self.config and self.config.site and plant and plant != self.config.site:
                record(index, 'other_plant', plant=plant)
                continue
            qty = row.get('BILLOFMATERIALITEMQUANTITY', 0)
            if pd.isna(qty) or qty == 0:
                record(index, 'no_quantity', parent=parent, component=component)
                continue
            header_qty = row.get('BOM Header Quantity in Base UoM', 1)
            if pd.isna(header_qty) or header_qty == 0:
                header_qty = 1
            component_uom, uom_factor = self._component_uom_and_factor(row, uom_col)
            qty_per = float(qty) / float(header_qty) * uom_factor
            is_coproduct = row.get('Co-product', '') == 'X' or float(qty) < 0
            self.bom.append(BOMItem(
                plant=str(row.get('Plant', '')),
                parent_material=parent, parent_name=str(row.get('Material Name', '')),
                component_material=component, component_name=str(row.get('Component Description', '')),
                quantity_per=qty_per, bom_header_quantity=float(header_qty),
                is_coproduct=is_coproduct,
                production_version=str(row.get('PV', '')) if pd.notna(row.get('PV')) else None,
                component_uom=component_uom,
                bill_of_material=str(row.get('Bill of Material', '')) if pd.notna(row.get('Bill of Material')) else None,
                alternative_bom=str(row.get('Alternative BOM', '')) if pd.notna(row.get('Alternative BOM')) else None,
                bom_usage=_sap_code(row.get('BOM Usage')),
            ))
            record(index, 'read', parent=parent, component=component, unit=component_uom,
                   factor=uom_factor, coproduct=bool(is_coproduct),
                   unit_column=str(uom_col) if uom_col is not None else None)
            read_rows[id(self.bom[-1])] = int(index)
        not_used = {read_rows[item_id]: (identity, kept)
                    for item_id, (identity, kept) in self._keep_one_bom_per_parent('BOM').items()
                    if item_id in read_rows}
        # Recorded for the upload check only; reading does not depend on it.
        for entry in ((getattr(self, 'extract_reading', None) or {}).get('bom') or {}).get('rows', []):
            if entry.get('index') in not_used:
                identity, kept = not_used[entry['index']]
                entry.update(role='other_bom', usage=identity[0] or None, kept_usage=kept[0] or None)
        print(f"  BOM (extract): {len(self.bom)} items")

    def _load_routing_from_extract(self):
        """Load routing data from extract file (S_OP_GTB_ROUTING_Extract), sheet 'EXP_ROUTING'.

        Column headers are identical to the 'Routing' tab in the xlsm.
        Applies the same filtering and transformation logic as _load_routing().
        """
        df = pd.read_excel(self.extract_files['routing'], sheet_name='EXP_ROUTING', header=0)
        df['Material'] = df['Material'].astype(str)

        def record(index, role, **details):
            self._record_extract_row('routing', 'EXP_ROUTING', df.columns, index, role, **details)

        for index, row in df.iterrows():
            mat = str(row.get('Material', '')).strip()
            if not mat or mat == 'nan':
                record(index, 'no_material')
                continue
            wc = str(row.get('Work Center', '')).strip()
            if not wc:
                record(index, 'no_work_center', material=mat)
                continue
            plant = str(row.get('Plant', '')).strip()
            if self.config and self.config.site and plant and plant != self.config.site:
                record(index, 'other_plant', plant=plant)
                continue
            ri = RoutingItem(
                plant=str(row.get('Plant', '')), material=mat,
                material_description=str(row.get('Material Description', '')),
                work_center=wc,
                base_quantity=float(row.get('Base Quantity', 1)) if pd.notna(row.get('Base Quantity')) else 1,
                standard_time=float(row.get('Standard Value 01', 0)) if pd.notna(row.get('Standard Value 01')) else 0,
                production_version=str(row.get('PV', '')) if pd.notna(row.get('PV')) else None
            )
            self.routing.setdefault(mat, []).append(ri)
            record(index, 'read', material=mat, work_center=wc)
        print(f"  Routing (extract): {sum(len(v) for v in self.routing.values())} items")

    def _load_stock_from_extract(self):
        """Load stock data from extract file (S_OP_Stock_Extract), sheet 'SAPUI5 Export'.

        Column headers are identical to the 'Stock level sheet' tab in the xlsm.
        Applies the same filtering and transformation logic as _load_stock_levels().
        """
        df = pd.read_excel(self.extract_files['stock'], sheet_name='SAPUI5 Export', header=0)
        df['Material'] = df['Material'].astype(str)

        def record(index, role, **details):
            self._record_extract_row('stock', 'SAPUI5 Export', df.columns, index, role, **details)

        first_row: Dict[str, int] = {}
        for index, row in df.iterrows():
            mat = str(row.get('Material', '')).strip()
            if not mat or mat == 'nan':
                record(index, 'no_material')
                continue
            plant = str(row.get('Plant', '')).strip() if pd.notna(row.get('Plant')) else ''
            if self.config and self.config.site and plant and plant != self.config.site:
                record(index, 'other_plant', plant=plant)
                continue
            unreadable: List[str] = []

            def number(column, row=row, mat=mat, unreadable=unreadable):
                before = len(self.sap_number_warnings)
                value = self._parse_sap_number(row.get(column), 0, f"{mat} {column}")
                if len(self.sap_number_warnings) > before:
                    unreadable.append(column)
                return value

            total_qty = number('Unrestricted Stock')
            total_value = number('Total Value')
            total_stock_qty = number('Total Stock')
            value_unrestricted = number('Value of Unrestricted Stock')
            record(index, 'read', material=mat, unreadable=unreadable,
                   added_to=first_row.get(mat))
            first_row.setdefault(mat, int(index))

            self.stock_levels[mat] = self.stock_levels.get(mat, 0) + total_qty

            if mat not in self.stock:
                self.stock[mat] = {'Total Stock': 0, 'Total Value': 0, 'Value Unrestricted': 0}
            self.stock[mat]['Total Stock'] += total_stock_qty
            self.stock[mat]['Total Value'] += total_value
            self.stock[mat]['Value Unrestricted'] += value_unrestricted

        print(f"  Stock levels (extract): {len(self.stock_levels)}")
        self._report_sap_number_warnings("SAPUI5 Export")

    def _load_forecast_from_extract(self):
        """Load the forecast from the monthly extract workbook.

        The table is found by its content (modules/forecast_table.py): the
        sheet, the header row and the material column may move or be renamed.
        A workbook without a readable table raises ForecastLayoutError instead
        of yielding an empty forecast. The rows are applied exactly as before:
        an inactive material is skipped and a later row for the same material
        replaces the earlier one.
        """
        from modules.forecast_adjustments import ADJUSTMENTS_KEY, AdjustmentError, parse
        from modules.forecast_table import ForecastLayoutError, label_name, read_forecast_workbook
        # A sheet the planner chose at upload travels with the file paths, so
        # every rebuild of the session reads the same sheet again; so do the
        # adjustments the planner made in the check (docs/wizard-aanpassingen.md).
        chosen_sheet = self.extract_files.get(FORECAST_SHEET_KEY) or None
        try:
            adjustments = parse(self.extract_files.get(ADJUSTMENTS_KEY))
        except AdjustmentError as exc:
            raise ForecastLayoutError(f'Forecast niet ingelezen. {exc}') from exc
        self.forecast_adjustments = adjustments
        table = read_forecast_workbook(self.extract_files['forecast'], sheet=chosen_sheet,
                                       adjustments=adjustments)
        period_columns = table.period_columns
        if period_columns:
            self.forecast_first_period = period_columns[0][1]
        if not hasattr(self, 'forecast_actuals_months'):
            self.forecast_actuals_months = len(period_columns)
        for row in table.rows:
            mn, fd = row.code, row.values
            mat = self.materials.get(mn)
            if mat and not mat.is_active:
                continue
            if mat and fd is not None:
                self.forecasts[mn] = fd if fd else {}
            elif fd:
                self.forecasts[mn] = fd
        print(f"  Forecasts (extract): {len(self.forecasts)} materials")

        for message in table.warnings:
            self._warn_load('Forecast', message)
        # The reader does not know the master; a row it left out as a total
        # may be a material here.
        for label in table.totals_labels:
            if label in self.materials:
                self._warn_load('Forecast', (
                    f"De regel '{label}' is als totaalregel overgeslagen, maar {label} is ook "
                    f"een materiaalnummer in de masterdata. Schrijf een materiaal als "
                    f"'<materiaalnummer> - <naam>'."))
        # What the reader refuses in the file itself, apart from what depends on
        # the master (that is decided again when the app master comes over a
        # workbook: _refresh_forecast_blocking).
        self._forecast_file_blocking = [(item.as_refusal(), item.as_warning())
                                        for item in table.blocking]
        self._forecast_examples = [row.code for row in table.rows[:3]]
        self._record_forecast_summary(
            table.sheet, table.header_row, table.material_header, table.periods,
            [(row.code, row.values) for row in table.rows],
            totals_skipped=table.totals_skipped, unreadable_cells=table.unreadable_cells,
            sheet_chosen=chosen_sheet is not None,
            names={row.code: label_name(row.label) for row in table.rows})
        for _refusal, warning in self._forecast_file_blocking:
            self._warn_load('Forecast', warning)
        self._refresh_forecast_blocking()

    def _refresh_forecast_blocking(self) -> None:
        """The refusal that depends on the master: no material from the forecast
        file is known, active and has a volume. Only for the extract reader (the
        workbook reader refuses nothing). Its warning is taken back when the
        master that comes later makes it untrue, and added when it makes it true."""
        file_blocking = getattr(self, '_forecast_file_blocking', None)
        if file_blocking is None:
            return
        warnings = getattr(self, 'load_warnings', None) or []
        previous = getattr(self, '_forecast_master_warning', None)
        if previous is not None and {'source': 'Forecast', 'message': previous} in warnings:
            warnings.remove({'source': 'Forecast', 'message': previous})
        summary = getattr(self, 'forecast_summary', None) or {}
        refusal = warning = None
        if self.materials and not summary.get('with_volume'):
            examples = ', '.join(f"'{code}'" for code in getattr(self, '_forecast_examples', []))
            problem = (f"Geen enkel materiaal uit het forecastbestand is bekend en actief in de "
                       f"masterdata én heeft een volume ({summary.get('materials', 0)} materialen "
                       f"in het bestand, bijvoorbeeld {examples}).")
            fix = "Controleer of dit het forecastbestand van deze site is."
            refusal = f"{problem} {fix}"
            warning = f"{problem} Het plan heeft daardoor geen vraag. {fix}"
            self._warn_load('Forecast', warning)
        self._forecast_master_warning = warning
        self.forecast_blocking = ([item_refusal for item_refusal, _warning in file_blocking]
                                  + ([refusal] if refusal else []))

    def refresh_forecast_after_master(self) -> None:
        """When the app master comes over a workbook (overlay_master_data), the
        forecast follows it. A material the reader did not see as known and
        active (inactive: left out; unknown: its last non-empty row kept) gets,
        once active in the app, what a known material gets: the file's last row,
        also when that is empty. A material that became inactive keeps its
        forecast: the forecast engine skips it. The summary and the refusal that
        depends on the master are counted again."""
        rows = getattr(self, 'forecast_file_rows', None)
        forecasts = getattr(self, 'forecasts', None)
        active_at_read = getattr(self, '_forecast_active_at_read', set())
        if rows is not None and isinstance(forecasts, dict):
            for code, entry in rows.items():
                material = self.materials.get(code)
                values = entry.get('values')
                if (material is not None and material.is_active and code not in active_at_read
                        and values is not None):
                    forecasts[code] = dict(values) if values else {}
        self.refresh_forecast_summary()
        self._refresh_forecast_blocking()

    def _record_forecast_summary(self, sheet, header_row, material_column, periods, read_rows,
                                 totals_skipped=0, unreadable_cells=0, sheet_chosen=False,
                                 names=None) -> dict:
        """Summarise what the forecast reader took in, for the planner.

        `read_rows` are the (material, values) pairs in file order, before the
        master decided what is planned. Counts are per distinct material; a
        material that occurs twice counts with its last row, as it is loaded.
        `names` gives the name the file itself carries per material, if any.
        """
        last = {}
        for code, values in read_rows:
            last[code] = values
        # Every material the file holds, planned or not: what the upload check
        # shows the planner before a session exists.
        # Een kopie: wat later met de forecast gebeurt, verandert niet wat het
        # bestand gaf (refresh_forecast_after_master leest het terug).
        self.forecast_file_rows = {code: {'name': (names or {}).get(code, ''),
                                          'values': dict(values) if values is not None else None}
                                   for code, values in last.items()}
        # Wie de lezer als bekend en actief zag: alleen voor die materialen gold
        # 'de laatste regel telt, ook leeg'. Een onbekend materiaal hield zijn
        # laatste niet-lege regel; inactief liet hij weg.
        self._forecast_active_at_read = {c for c in last
                                         if c in self.materials and self.materials[c].is_active}
        volume = {c: sum(values.values()) for c, values in last.items()}
        distinct = list(dict.fromkeys(periods))
        self.forecast_periods = distinct
        self.forecast_summary = {
            'sheet': sheet,
            'header_row': header_row,
            'material_column': material_column,
            'months': len(distinct),
            'first_period': min(distinct) if distinct else None,
            'last_period': max(distinct) if distinct else None,
            'materials': len(last),
            'volume_total': sum(volume.values()),
            'totals_skipped': totals_skipped,
            'unreadable_cells': unreadable_cells,
            # True when the planner named the sheet instead of the reader finding it.
            'sheet_chosen': bool(sheet_chosen),
        }
        self.refresh_forecast_summary()
        return self.forecast_summary

    def refresh_forecast_summary(self) -> None:
        """What the master decides about the forecast file's materials: planned,
        unknown, inactive. Again after the app master comes over a workbook
        (overlay_master_data): a material made inactive there was still counted
        as planned, next to an empty Line 01."""
        summary = getattr(self, 'forecast_summary', None)
        rows = getattr(self, 'forecast_file_rows', None)
        if not summary or rows is None:
            return
        last = {code: entry['values'] for code, entry in rows.items()}
        unknown = [c for c in last if c not in self.materials]
        inactive = [c for c in last if c in self.materials and not self.materials[c].is_active]
        planned = [c for c in last if c in self.materials and self.materials[c].is_active]
        volume = {c: sum(values.values()) for c, values in last.items()}
        summary.update({
            'planned': len(planned),
            'with_volume': sum(1 for c in planned if last[c]),
            'unknown': len(unknown),
            'inactive': len(inactive),
            'volume_unplanned': sum(volume[c] for c in unknown + inactive),
        })
        from modules.forecast_table import summary_text
        summary['text'] = summary_text(summary)

    def _load_safety_stock(self):
        df = pd.read_excel(self.excel_file, sheet_name='Safety stock')
        print(f"  Safety stock columns: {list(df.columns)}")
        for _, row in df.iterrows():
            mn = str(row.get('Material number', '')).strip()
            if not mn or mn == 'nan':
                continue
            # VBA: 'Moving average' column flags materials using CreateTargetStock_MovingAverage
            _ma_raw = row.get('Moving average', row.get('Target stock method', 0))
            try:
                _use_ma = bool(int(float(_ma_raw))) if pd.notna(_ma_raw) else False
            except (ValueError, TypeError):
                _use_ma = False
            # Excel column is misspelled as 'Final stafety stock' — try both spellings
            _ss_val = row.get('Final stafety stock', row.get('Final safety stock', None))
            self.safety_stock[mn] = SafetyStockConfig(
                material_number=mn,
                safety_stock=float(_ss_val) if pd.notna(_ss_val) else 0,
                lot_size=float(row.get('Lot size', 0)) if pd.notna(row.get('Lot size')) else 0.0,
                strategic_stock=float(row.get('Strategic stock', 0)) if pd.notna(row.get('Strategic stock')) else 0,
                target_stock=float(row.get('Target stock', 0)) if pd.notna(row.get('Target stock')) else 0,
                use_moving_average=_use_ma,
            )
        print(f"  Safety stock: {len(self.safety_stock)} configs")

    def _load_purchase_sheet(self):
        unreadable: List[str] = []
        try:
            df = pd.read_excel(self.excel_file, sheet_name='Purchase sheet', header=None)
            for i in range(1, len(df)):
                mn = str(df.iloc[i, 0]).strip()
                if not mn or mn == 'nan' or mn == 'Material number':
                    continue
                lt = df.iloc[i, 3]
                try:
                    lt_val = int(float(lt)) if pd.notna(lt) else 1
                except (ValueError, TypeError):
                    lt_val = 1
                    unreadable.append(f"levertijd {mn} = {lt!r}")
                self.purchase_lead_times[mn] = lt_val
                self.purchase_sheet_materials.add(mn)
                moq = df.iloc[i, 7]
                try:
                    moq_val = float(moq) if pd.notna(moq) and float(moq) > 0 else 1.0
                except (ValueError, TypeError):
                    moq_val = 1.0
                    unreadable.append(f"MOQ {mn} = {moq!r}")
                self.purchase_moq[mn] = moq_val
            print(f"  Purchase sheet: {len(self.purchase_lead_times)} lead times")
            if unreadable:
                self._warn_load('Purchase sheet', (
                    f"{len(unreadable)} waarde(n) niet leesbaar en op 1 gezet "
                    f"(bijv. {', '.join(unreadable[:3])})."))
        except Exception as e:
            print(f"  Purchase sheet warning: {e}")
            self._warn_load('Purchase sheet', (
                "Sheet niet (volledig) gelezen; ontbrekende levertijden en MOQ-waarden "
                f"rekenen met de standaardwaarde. Oorzaak: {type(e).__name__}: {e}"))

    def get_purchase_moq(self, mat_num: str) -> float:
        return self.purchase_moq.get(mat_num, 1.0)

    def _load_purchase_actuals(self):
        """Load actual PO quantities from Purchase sheet date columns (col 8+, row 1 headers)."""
        try:
            df = pd.read_excel(self.excel_file, sheet_name='Purchase sheet', header=None)
            if len(df) < 2:
                return
            # Identify date columns in row 1 (index 1), starting from col 8
            period_cols: List[tuple] = []  # (col_index, period_str)
            for col_idx in range(8, df.shape[1]):
                cell = df.iloc[1, col_idx]
                if pd.isna(cell):
                    continue
                try:
                    if isinstance(cell, datetime):
                        dt = cell
                    else:
                        dt = pd.to_datetime(cell)
                    ps = dt.strftime('%Y-%m')
                    if ps in self.periods:
                        period_cols.append((col_idx, ps))
                except Exception:
                    continue
            if not period_cols:
                return
            # Read data rows (row 2+ = index 2+)
            for i in range(2, len(df)):
                mn = str(df.iloc[i, 0]).strip()
                if not mn or mn == 'nan':
                    continue
                actuals: Dict[str, float] = {}
                for col_idx, ps in period_cols:
                    cell = df.iloc[i, col_idx]
                    try:
                        qty = float(cell) if pd.notna(cell) else 0.0
                    except (ValueError, TypeError):
                        qty = 0.0
                    actuals[ps] = qty
                if actuals:
                    self.purchase_actuals[mn] = actuals
            print(f"  Purchase actuals: {len(self.purchase_actuals)} materials, {len(period_cols)} periods")
        except Exception as e:
            print(f"  Purchase actuals warning: {e}")
            self._warn_load('Purchase sheet', (
                "Inkoop-actuals niet (volledig) gelezen; bevroren maanden zonder actual "
                f"rekenen met 0. Oorzaak: {type(e).__name__}: {e}"))

    def _calculate_bom_levels(self):
        parent_to_children = defaultdict(set)
        child_to_parents = defaultdict(set)
        all_mats = set()
        for b in self.bom:
            # Include ALL BOM entries (including coproducts) for level calculation
            # Coproducts are children too — they need a level to receive dependent demand
            parent_to_children[b.parent_material].add(b.component_material)
            child_to_parents[b.component_material].add(b.parent_material)
            all_mats.add(b.parent_material)
            all_mats.add(b.component_material)

        roots = set()
        for m in all_mats:
            if m not in child_to_parents:
                roots.add(m)
        for m in self.forecasts:
            if m in all_mats:
                roots.add(m)

        levels = {}
        def assign(mat, level, visited):
            if mat in visited:
                return
            visited.add(mat)
            if mat not in levels or level > levels[mat]:
                levels[mat] = level
            # DETERMINISM FIX: sort children to guarantee stable traversal order
            for c in sorted(parent_to_children.get(mat, set())):
                assign(c, level + 1, visited.copy())

        # DETERMINISM FIX: sort roots for stable traversal order
        for r in sorted(roots):
            assign(r, 0, set())
        # DETERMINISM FIX: sort all_mats for stable fallback order
        for m in sorted(all_mats):
            if m not in levels:
                levels[m] = 0
        self.bom_levels = levels

    def _warn_on_bom_cycles(self):
        """Detect BOM cycles in the workbook (BUGS.md M6) and warn loudly.

        Detection only: existing level assignment and cascade numbers are
        deliberately left untouched (projectregel — no silent numeric
        changes). The UI/overlay layer uses ``bom_cycle_warnings`` to inform
        users and to distinguish pre-existing cycles from overlay-introduced
        ones (which are hard errors in modules/product_overlay.py).
        """
        from modules.product_overlay import find_bom_cycle
        parent_to_children = defaultdict(set)
        for b in self.bom:
            parent_to_children[b.parent_material].add(b.component_material)
        cycle = find_bom_cycle(parent_to_children)
        if cycle:
            self.bom_cycle_warnings.append(cycle)
            print(f"  >> WAARSCHUWING: BOM-cyclus in werkboek: {' -> '.join(cycle)} "
                  f"— afhankelijke vraag kan onvolledig doorrekenen.")
            # Via the class: this method is also called on duck-typed data
            # objects (overlay tests, store hydration) that are not DataLoaders.
            DataLoader._warn_load(self, 'BOM', (
                f"BOM-cyclus in het werkboek: {' -> '.join(cycle)}. De afhankelijke vraag "
                "kan onvolledig doorrekenen; herstel de stuklijst in de bron."), echo=False)

    def get_materials_at_level(self, level):
        # DETERMINISM FIX: sort to guarantee stable iteration across runs
        return sorted(m for m, l in self.bom_levels.items() if l == level)

    def get_max_bom_level(self):
        return max(self.bom_levels.values()) if self.bom_levels else 0

    def _load_avg_sales_price(self):
        """Load average sales price data.
        
        VBA logic: For each material, SUM volume and ExWorksRevenue across ALL rows
        where material AND site match, then price = totalRevenue / totalVolume.
        """
        sheet_name = 'Average sales price'
        if sheet_name not in self.excel_file.sheet_names:
            print(f"  Warning: '{sheet_name}' sheet not found")
            return
        
        df = pd.read_excel(self.excel_file, sheet_name=sheet_name)
        site = self.config.site if self.config else None
        if len(df) and 'Volume 2025' not in df.columns:
            # The VBA reads this column by name. A sheet that names it after
            # another year yields no prices and therefore zero revenue; the
            # numbers stay as they are, but the planner has to know (BUGS N14).
            volume_like = [str(c) for c in df.columns if str(c).lower().startswith('volume')]
            found = f" Gevonden: {', '.join(volume_like)}." if volume_like else ""
            self._warn_load(sheet_name, (
                "Kolom 'Volume 2025' ontbreekt; zonder volume rekent de tool geen "
                f"verkoopprijs en wordt de omzet 0.{found}"))

        # Accumulate volume and revenue per product
        accum = {}  # product_id -> {volume, revenue, plant_code}
        for _, row in df.iterrows():
            product_id = str(row.get('ProductId', '')).strip()
            plant_code = str(row.get('PlantCode', '')).strip() if pd.notna(row.get('PlantCode')) else ''
            if not product_id or product_id == 'nan':
                continue
            if site and plant_code and plant_code != site:
                continue
            vol = float(row.get('Volume 2025', 0)) if pd.notna(row.get('Volume 2025')) else 0
            rev = float(row.get('ExWorks Revenue', 0)) if pd.notna(row.get('ExWorks Revenue')) else 0
            if product_id not in accum:
                accum[product_id] = {'volume': 0, 'revenue': 0, 'plant_code': plant_code}
            accum[product_id]['volume'] += vol
            accum[product_id]['revenue'] += rev
        
        for product_id, data in accum.items():
            if data['volume'] > 0:
                self.sales_prices[product_id] = SalesPriceItem(
                    plant_code=data['plant_code'],
                    product_id=product_id,
                    volume_2025=data['volume'],
                    ex_works_revenue=data['revenue']
                )
        
        print(f"  Loaded {len(self.sales_prices)} sales price items")

    def _load_cost_raw_material(self):
        """Load raw material costs, filtered by site."""
        sheet_name = 'Cost raw material'
        if sheet_name not in self.excel_file.sheet_names:
            print(f"  Warning: '{sheet_name}' sheet not found")
            return
        
        df = pd.read_excel(self.excel_file, sheet_name=sheet_name)
        site = self.config.site if self.config else None
        
        for _, row in df.iterrows():
            material = str(row.get('Product Code', '')).strip()
            plant_code = str(row.get('Plant Code', '')).strip() if pd.notna(row.get('Plant Code')) else ''
            if site and plant_code and plant_code != site:
                continue
            if material and pd.notna(row.get('Cost Per Unit')):
                self.material_costs[material] = RawMaterialCost(
                    plant_code=plant_code,
                    product_code=material,
                    product_name=str(row.get('Product Name', '')),
                    cost_per_unit=float(row.get('Cost Per Unit', 0))
                )
        
        print(f"  Loaded {len(self.material_costs)} raw material costs")

    def _load_cost_machine_hour(self):
        """Load machine hour costs (Fixed price for Activity Type 'Machine Variable').
        
        VBA logic: CostMHClmn = 7 (Fxd Prices in OCrcy), CostMHActType = 6 (Act. type short text),
        matches where Act. type short text = 'Machine Variable' AND site matches.
        Key = first 5 chars of Cost Center (e.g. 'PBA11' from 'PBA11-NLX1').
        """
        sheet_name = 'Cost machine hour'
        if sheet_name not in self.excel_file.sheet_names:
            print(f"  Warning: '{sheet_name}' sheet not found")
            return
        
        df = pd.read_excel(self.excel_file, sheet_name=sheet_name)
        
        site = self.config.site if self.config else None
        
        for _, row in df.iterrows():
            act_type_text = str(row.get('Act. type short text', '')).strip()
            plant_code = str(row.get('Plant Code', '')).strip() if pd.notna(row.get('Plant Code')) else ''
            
            # VBA: CostMHActType checks "Machine Variable" string
            if act_type_text == 'Machine Variable':
                if site and plant_code and plant_code != site:
                    continue
                cost_center_full = str(row.get('Cost Center', '')).strip()
                cost_center = cost_center_full[:5]  # First 5 chars (e.g. PBA11)
                # VBA: CostMHClmn = 7 = "Fxd Prices in OCrcy"
                fxd_price = float(row.get('Fxd Prices in OCrcy', 0)) if pd.notna(row.get('Fxd Prices in OCrcy')) else 0
                if cost_center and fxd_price != 0:
                    self.machine_costs[cost_center] = MachineCost(
                        plant_code=plant_code,
                        cost_center=cost_center,
                        variable_cost_per_hour=fxd_price  # Actually fixed price per VBA
                    )
        
        print(f"  Loaded {len(self.machine_costs)} machine costs")

    def _load_valuation_params(self):
        """Load valuation parameters for financial calculations."""
        sheet_name = 'Valuation parameters'
        if sheet_name not in self.excel_file.sheet_names:
            print(f"  Warning: '{sheet_name}' sheet not found")
            return
        
        df = pd.read_excel(self.excel_file, sheet_name=sheet_name)
        
        # Extract values by cost number
        params = {}
        for _, row in df.iterrows():
            cost_num = row.get('Cost number')
            value = row.get('Value')
            if pd.notna(cost_num) and pd.notna(value):
                params[int(cost_num)] = float(value)
        
        if len(params) < 8:
            print(f"  Warning: Only {len(params)}/8 valuation parameters loaded")
            return
        
        self.valuation_params = ValuationParameters(
            direct_fte_cost_per_month=params.get(1, 0),
            indirect_fte_cost_per_month=params.get(2, 0),
            overhead_cost_per_month=params.get(3, 0),
            sga_cost_per_month=params.get(4, 0),
            depreciation_per_year=params.get(5, 0),
            net_book_value=params.get(6, 0),
            days_sales_outstanding=int(params.get(7, 0)),
            days_payable_outstanding=int(params.get(8, 0))
        )
        
        print(f"  Loaded valuation parameters")

    # === Helper methods ===
    def is_purchased_and_produced(self, mat_num):
        return mat_num in self.purchased_and_produced

    def get_purchase_fraction(self, mat_num):
        """Config fraction (e.g. 0.2) = PRODUCTION fraction."""
        return self.purchased_and_produced.get(mat_num, 0.0)

    def get_production_ceiling(self, mat_num):
        """BOM header qty = ceiling multiple for production plan."""
        children = self.get_bom_for_parent(mat_num)
        if children:
            return children[0].bom_header_quantity
        return 1.0

    def get_lead_time(self, mat_num):
        if mat_num in self.purchase_lead_times:
            return self.purchase_lead_times[mat_num]
        return 1  # VBA IFERROR default: Purchase Plan aux formula returns 1 when material not in Purchase sheet

    def get_bom_for_parent(self, parent):
        return [b for b in self.bom if b.parent_material == parent and not b.is_coproduct]

    def get_primary_routing(self, material):
        r = self.routing.get(material, [])
        return r[0] if r else None

    def get_all_routings(self, material):
        return self.routing.get(material, [])
