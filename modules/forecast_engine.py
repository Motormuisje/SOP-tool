"""
S&OP Planning Engine - Forecast Engine
Calculates Line 01: Demand Forecast

Aux Column 1: Average demand over actuals period (HISTORICAL - before planning month)
Aux Column 2: Average demand over forecast period (FUTURE - planning horizon)
"""

from typing import Dict, List, Sequence
from modules.models import PlanningRow, LineType
from modules.data_loader import DataLoader


def uncovered_warning(uncovered: Sequence[str], periods_count: int,
                      file_periods: Sequence[str]) -> str:
    """The load warning for planning months that have no column in the forecast file.

    One wording for the planning engine, which gives it at every calculation,
    and for the upload check, which records it as seen once the planner has
    ticked those months off.
    """
    shown = ', '.join(uncovered[:6]) + (' ...' if len(uncovered) > 6 else '')
    return (f"Het forecastbestand heeft geen kolom voor {len(uncovered)} van de "
            f"{periods_count} planningsmaanden ({shown}); het bestand loopt van "
            f"{min(file_periods)} t/m {max(file_periods)}. Voor die maanden rekent het plan met "
            f"forecast 0.")


def apply_forecast_defaults(rows, forecasts, config):
    """Overlay configurable default volumes onto Line 01 (opt-in, Fase 1.3).

    ``config`` shape (all optional):
        {'mode': 'fill_empty' | 'add',
         'default': float,                # global default for every forecast material
         'per_material': {mat: float}}    # per-material overrides of the global default

    ``mode='fill_empty'`` sets periods whose forecast is <= 0 to the default;
    ``mode='add'`` adds the default on top of every forecast period. Both the
    Line 01 ``PlanningRow`` values and the ``forecasts`` dict (which feeds the
    downstream cascade) are updated so they stay consistent.

    With an empty/absent config this is a no-op, so baseline numbers are
    unchanged (golden parity holds). Returns the number of periods modified.
    """
    if not config:
        return 0
    mode = str(config.get('mode', 'fill_empty'))
    global_default = config.get('default')
    per_material = config.get('per_material', {}) or {}

    def _default_for(mat):
        if mat in per_material:
            try:
                return float(per_material[mat])
            except (TypeError, ValueError):
                return None
        if global_default in (None, ''):
            return None
        try:
            return float(global_default)
        except (TypeError, ValueError):
            return None

    changed = 0
    for row in rows:
        d = _default_for(row.material_number)
        if d is None:
            continue
        fdict = forecasts.get(row.material_number) if forecasts is not None else None
        for period in list(row.values.keys()):
            current = row.values.get(period, 0.0) or 0.0
            if mode == 'add':
                new_val = current + d
            else:  # fill_empty
                if current > 0:
                    continue
                new_val = d
            if new_val != current:
                row.values[period] = new_val
                if fdict is not None:
                    fdict[period] = new_val
                changed += 1
    return changed


class ForecastEngine:
    def __init__(self, data: DataLoader, months_actuals: int = 12, months_forecast: int = 12):
        self.data = data
        self.periods = data.periods
        self.months_actuals = months_actuals
        self.months_forecast = months_forecast
        self.results: Dict[str, Dict[str, float]] = {}
        self.rows: List[PlanningRow] = []

    def calculate(self) -> List[PlanningRow]:
        print("  [01] Calculating Demand Forecast...")

        for mat_num, forecast_data in self.data.forecasts.items():
            material = self.data.materials.get(mat_num)
            if not material:
                continue  # Skip materials not in material master
            if not material.is_active:
                # Inactief, ook als de masterdata dat pas na de upload zegt (een
                # werkboeksessie leest de forecast vóór de masterdata erover
                # komt): geen vraag en dus geen omzet, zoals de rest van de
                # planning en het klant-Excel. Weer actief: de forecast staat er
                # nog en de rij komt terug.
                continue

            # VBA DemandForecast: copies Forecast sheet column ForecastStartClmn+i
            # (where ForecastStartClmn = ForecastActualStartClmn + ForecastActualsMonths + 1)
            # to Planning column PlanningStartForecast+i.
            # We use key-based lookup anchored to the first period in the Forecast sheet
            # so every material is positioned correctly regardless of how many historical
            # columns it happens to have populated.
            aux_1, aux_2, ordered_vals = self._calculate_aux_columns(mat_num, forecast_data)

            self.results[mat_num] = {period: val for period, val in ordered_vals}

            row = PlanningRow(
                material_number=mat_num,
                material_name=material.name if material else '',
                product_type=material.product_type.value if material else '',
                product_family=material.product_family if material else '',
                spc_product=material.spc_product if material else '',
                product_cluster=material.product_cluster if material else '',
                product_name=material.product_name if material else '',
                line_type=LineType.DEMAND_FORECAST.value,
                aux_column=aux_1,
                aux_2_column=aux_2,
                # starting_stock intentionally omitted: VBA leaves it blank for Line 01
                values=self.results[mat_num].copy()
            )
            self.rows.append(row)

        print(f"       -> {len(self.rows)} materials with forecast")
        return self.rows

    @staticmethod
    def _offset_period(base_period: str, offset: int) -> str:
        """Return YYYY-MM for base_period + offset months."""
        year, month = int(base_period[:4]), int(base_period[5:7])
        total = year * 12 + (month - 1) + offset
        y = total // 12
        m = (total % 12) + 1
        return f"{y}-{str(m).zfill(2)}"

    def _calculate_aux_columns(self, mat_num: str, forecast_data: Dict[str, float]) -> tuple:
        """
        Key-based lookup anchored to data.forecast_first_period:

        first_col_period = forecast_first_period  (e.g. "2024-11")
        aux2_anchor      = first_col_period + (months_actuals + 1) months  (e.g. "2025-12")

        AUX1  = AVERAGE of months_actuals periods starting from first_col_period
                ("2024-11".."2025-10")
        AUX2  = AVERAGE of months_forecast periods starting from aux2_anchor
                ("2025-12".."2026-11")
        vals  = list of (period, value) for each planning period i,
                where value = forecast_data[aux2_anchor + i months]
                i=0 → "2025-12" = 536 for 600010662 → planning column "2026-01" ✓
        """
        if not self.periods:
            return "0", "0", []

        first = getattr(self.data, 'forecast_first_period', None)
        if not first:
            # Fallback: derive from sorted keys
            sorted_keys = sorted(forecast_data.keys())
            first = sorted_keys[0] if sorted_keys else None
        if not first:
            return "0", "0", [(p, 0.0) for p in self.periods]

        # AUX1: average of months_actuals periods starting from first_col_period
        # VBA AVERAGE ignores blank cells — only include periods present in forecast_data
        aux1_values = [
            forecast_data[self._offset_period(first, i)]
            for i in range(self.months_actuals)
            if self._offset_period(first, i) in forecast_data
        ]
        aux_1 = round(sum(aux1_values) / len(aux1_values), 2) if aux1_values else 0.0

        # AUX2: average of months_forecast periods starting from aux2_anchor (months_actuals+1)
        # This is the Config initial_date period onward (e.g. "2025-12".."2026-11")
        aux2_anchor = self._offset_period(first, self.months_actuals + 1)
        aligned = getattr(self.data.config, 'forecast_align_to_month', True)
        if aligned:
            # Average the periods actually shown on the row, so "Avg Forecast"
            # summarises the same months the Line 01 cells carry.
            aux2_values = [forecast_data[p] for p in self.periods if p in forecast_data]
        else:
            aux2_values = [
                forecast_data[self._offset_period(aux2_anchor, i)]
                for i in range(self.months_forecast)
                if self._offset_period(aux2_anchor, i) in forecast_data
            ]
        aux_2 = round(sum(aux2_values) / len(aux2_values), 2) if aux2_values else 0.0

        # Monthly values: planning period i → forecast_data[aux2_anchor + i]
        # aux2_anchor = offset("2024-11", 13) = "2025-12" → sorted[13]
        # So planning "2026-01" (i=0) = forecast_data["2025-12"] = 536 ✓ (matches Excel)
        #
        # With forecast_align_to_month the period is used as its own key, so each
        # planning month carries the forecast of that same calendar month. This
        # deliberately departs from the VBA's positional block copy — see
        # PlanningConfig.forecast_align_to_month.
        if aligned:
            ordered_vals = [(period, forecast_data.get(period, 0.0)) for period in self.periods]
        else:
            ordered_vals = [
                (period, forecast_data.get(self._offset_period(aux2_anchor, i), 0.0))
                for i, period in enumerate(self.periods)
            ]

        # FIX 7: return exact float values; #,##0 formatting applied in Excel writer
        return aux_1, aux_2, ordered_vals

    def uncovered_periods(self) -> List[str]:
        """Planning periods whose forecast month has no column in the loaded file.

        Such a period reads 0 for every material (see _calculate_aux_columns):
        the file is too short or belongs to another month. Empty when the
        loader recorded no month columns.
        """
        columns = set(getattr(self.data, 'forecast_periods', None) or [])
        if not columns or not self.periods:
            return []
        sources = self.source_months(
            self.periods, getattr(self.data.config, 'forecast_align_to_month', True),
            getattr(self.data, 'forecast_first_period', None), self.months_actuals)
        return [period for period, source in zip(self.periods, sources) if source not in columns]

    @classmethod
    def source_months(cls, periods: List[str], aligned: bool, first_period,
                      months_actuals: int) -> List[str]:
        """The month of the forecast file that each planning period reads.

        Mirrors _calculate_aux_columns: with month alignment a period reads its
        own month; without it, period i reads the column months_actuals + 1 + i
        places after the first column of the file. Empty when that position
        cannot be told (no first column recorded).
        """
        if aligned:
            return list(periods)
        if not first_period:
            return []
        anchor = cls._offset_period(first_period, months_actuals + 1)
        return [cls._offset_period(anchor, i) for i in range(len(periods))]

    def get_forecast(self, material: str, period: str) -> float:
        return self.results.get(material, {}).get(period, 0.0)

    def get_all_forecasts(self) -> Dict[str, Dict[str, float]]:
        return self.results
