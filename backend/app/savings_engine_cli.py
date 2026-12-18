
# savings_engine_cli.py
from __future__ import annotations
from dataclasses import dataclass
from typing import List, Dict, Optional, Literal, Callable, Tuple, Union
from datetime import date
from pathlib import Path
import math, json
from formula_builder import HDD, SeasonalCOP, GasRate, ElectricRate, FuelRate, SolarYield, ExportCreditRate, HeatingFraction, ResidentialLoadFactor, LoadFactor, Segment

# -------------------------
# Data Models
# -------------------------

@dataclass
class TariffComponent:
    name: str
    rate: float
    basis: Literal['kW','kWh','fixed']
    applies_months: List[int]
    peak_method: Optional[str] = None  # "", "NCP", "CP", "5CP", etc.
    section: str = "delivery"          # "delivery" | "supply"
    tiers: Optional[List[Dict]] = None # unified tiers: [{"up_to": X, "rate": Y}, {"rate": Z}]
    tier_basis: Optional[str] = None   # "kW" | "kWh" — determines which quantity to look up
    tier_type: Optional[str] = None    # "block" | "threshold"; defaults to "block" for backward compat


def _apply_tiers(tiers: List[Dict], quantity: float) -> float:
    """Cumulative block-rate tiers: first N units at rate1, next M at rate2, remainder at rate3."""
    total = 0.0
    remaining = quantity
    prev = 0.0
    for tier in tiers:
        up_to = tier.get('up_to')
        rate = float(tier['rate'])
        if up_to is None:
            total += remaining * rate
            break
        block = float(up_to) - prev
        used = min(remaining, block)
        total += used * rate
        remaining -= used
        prev = float(up_to)
        if remaining <= 0:
            break
    return total

def _select_tier_rate(tiers: List[Dict], value: float) -> float:
    """Threshold tier lookup: first tier whose 'up_to' exceeds value (or has no 'up_to') wins."""
    for tier in tiers:
        up_to = tier.get('up_to')
        if up_to is None or value < float(up_to):
            return float(tier['rate'])
    return 0.0

def _select_tier(tiers: List[Dict], value: float) -> Dict:
    """Like _select_tier_rate but returns the full tier dict (for per-tier basis support)."""
    for tier in tiers:
        up_to = tier.get('up_to')
        if up_to is None or value < float(up_to):
            return tier
    return tiers[-1] if tiers else {}

@dataclass
class MonthlyLoad:
    month: date        # first of month is fine
    kwh: float         # monthly kWh
    peak_kw: float     # monthly peak kW (NCP proxy)

@dataclass
class Facility:
    id: str
    company: str
    address: str
    utility: str
    rate_class: str
    annual_kwh: int
    peak_kw: float
    monthly: List[MonthlyLoad]
    notes: Optional[str] = None
    facility_state: Optional[str] = None  # NEW
    annual_gas_therms: Optional[float] = None  # CHANGED from annual gas bill dollars
    fuel_type: str = "natural_gas"   # natural_gas, propane, or fuel_oil
    total_kwh_rate: float = 0.0      # ADDED
    total_ncp_rate: float = 0.0      # ADDED
    total_cp_rate: float = 0.0       # ADDED
    segment: Optional[str] = None    # "business" | "residential"
    low_income: bool = False         # customer qualifies for LI programs

TariffLookup = Callable[[str, str], List[TariffComponent]]

# -------------------------
# Tariff Library Loader
# -------------------------

def load_tariff_library(path: Union[str, Path]) -> Dict[Tuple[str,str], List[TariffComponent]]:
    """
    Load Option-1 style tariff JSON and convert to engine components.
    Accepts either `rate_classes[*].components` (flat) or
    `rate_classes[*].delivery.demand_components` / `delivery.energy_components` (nested).
    Normalizes:
      - month strings -> ints
      - basis 'kW-month' -> 'kW'
    Returns: dict keyed by (utility, rate_class) -> List[TariffComponent]
    """
    try:
        data = json.loads(Path(path).read_text())
    except Exception:
        return {}
    out: Dict[Tuple[str,str], List[TariffComponent]] = {}
    for rc in data.get("rate_classes", []):
        key = (rc.get("utility",""), rc.get("rate_class",""))
        comps: List[TariffComponent] = []

        root_components = rc.get("components", [])
        delivery = rc.get("delivery", {}) if isinstance(rc.get("delivery", {}), dict) else {}
        demand_components = delivery.get("demand_components", [])
        energy_components = delivery.get("energy_components", [])
        fixed_components = delivery.get("fixed_components", [])

        for c in root_components + demand_components + energy_components + fixed_components:
            if "name" not in c or "basis" not in c:
                continue
            applies = c.get("applies_months", list(range(1,13)))
            if applies and isinstance(applies[0], str):
                MONTHS = {"Jan":1,"Feb":2,"Mar":3,"Apr":4,"May":5,"Jun":6,"Jul":7,"Aug":8,"Sep":9,"Oct":10,"Nov":11,"Dec":12}
                applies = [MONTHS.get(m, m) if isinstance(m,str) else m for m in applies]
            basis = "kW" if c.get("basis") == "kW-month" else c.get("basis")

            # Migrate legacy threshold_tiers (uses 'max' key) to unified tiers (uses 'up_to')
            threshold_tiers_raw = c.get("threshold_tiers")
            if threshold_tiers_raw:
                tiers = []
                for t in threshold_tiers_raw:
                    entry = dict(t)
                    if 'max' in entry:
                        entry['up_to'] = entry.pop('max')
                    tiers.append(entry)
                tier_type = "threshold"
                tier_basis = c.get("tier_basis") or "kW"
            else:
                tiers = c.get("tiers") or None
                tier_type = c.get("tier_type") or ("block" if tiers else None)
                tier_basis = c.get("tier_basis")

            if tiers:
                rate = 0.0
            else:
                try:
                    rate = float(c["rate"])
                except Exception:
                    continue  # skip components with no rate and no tiers
            comps.append(TariffComponent(
                name=str(c["name"]),
                rate=rate,
                basis=basis,  # type: ignore
                applies_months=list(applies) or list(range(1,13)),
                peak_method=c.get("peak_method"),
                section=c.get("section", "delivery"),
                tiers=tiers,
                tier_basis=tier_basis,
                tier_type=tier_type,
            ))
        out[key] = comps
    return out

def make_placeholder_tariff() -> Dict[Tuple[str,str], List[TariffComponent]]:
    return {
        ("DEMO_UTILITY","DEMO_RC"): [
            TariffComponent(name="Summer Demand", rate=11.8243, basis="kW", applies_months=[6,7,8,9], peak_method="NCP"),
            TariffComponent(name="Annual Demand", rate=2.4453, basis="kW", applies_months=list(range(1,13)), peak_method="NCP"),
            TariffComponent(name="Energy (Supply)", rate=0.0429, basis="kWh", applies_months=list(range(1,13))),
            TariffComponent(name="Ancillary/Admin", rate=0.0060, basis="kWh", applies_months=list(range(1,13))),
            TariffComponent(name="Capacity (Supply)", rate=11.5118, basis="kW", applies_months=list(range(1,13)), peak_method="5CP"),
            TariffComponent(name="Customer", rate=75.0, basis="fixed", applies_months=list(range(1,13))),
        ]
    }

# -------------------------
# Gas Functions
# -------------------------

def load_state_rates(path: Union[str, Path]) -> Dict:
    """Load state rates (gas, electric, COP) from JSON file."""
    try:
        data = json.loads(Path(path).read_text())
        return data
    except Exception as e:
        print(f"Warning: Could not load state rates: {e}")
        return {}  # Return empty dict if file not found


# -------------------------
# Pricing Engine
# -------------------------

class SavingsEngine:
    def __init__(self, lookup: TariffLookup):
        self._lookup = lookup

    def _cp_kw(self, fac: Facility) -> float:
        """CP billing proxy = 80% of peak kW (user-requested)."""
        return 0.8 * float(fac.peak_kw)

    def _rplc_kw(self, fac: Facility) -> float:
        """Estimated residential CP kW from annual kWh and utility load factor.
        load_factor in utilities.json defaults to 0.15 if absent; 0 means 0 (no estimation)."""
        load_factor = ResidentialLoadFactor(fac.utility)
        if load_factor == 0:
            return 0.0
        return fac.annual_kwh / (8760.0 * load_factor)

    def _price_month(self, comps: List[TariffComponent], m: MonthlyLoad, cp_kw: float, rplc_kw: float) -> Dict[str, float]:
        out: Dict[str, float] = {}
        mm = m.month.month
        for c in comps:
            if mm not in c.applies_months:
                continue
            amt = 0.0
            if c.tiers:
                tier_type = c.tier_type or "block"
                if tier_type == "block":
                    if c.basis == "kW":
                        pm = (c.peak_method or "").upper()
                        kw_val = m.peak_kw if pm in ("", "NCP") else (rplc_kw if pm == "RPLC" else cp_kw)
                        amt = _apply_tiers(c.tiers, kw_val)
                    else:
                        tier_basis = c.tier_basis or ("kWh" if c.basis == "kWh" else "kW")
                        tier_val = m.kwh if tier_basis == "kWh" else m.peak_kw
                        if c.basis == "fixed":
                            # Tier selects which bracket; rate is a flat dollar amount, not $/unit
                            amt = _select_tier_rate(c.tiers, tier_val)
                        else:
                            amt = _apply_tiers(c.tiers, tier_val)
                else:  # threshold
                    tier_basis = c.tier_basis or ("kWh" if c.basis == "kWh" else "kW")
                    tier_val = m.kwh if tier_basis == "kWh" else m.peak_kw
                    matched = _select_tier(c.tiers, tier_val)
                    tier_rate = float(matched.get('rate', 0))
                    # Per-tier basis → Tier Basis → component basis
                    effective_basis = matched.get('basis') or c.tier_basis or c.basis
                    if effective_basis == "fixed":
                        amt = tier_rate
                    elif effective_basis == "kWh":
                        amt = tier_rate * m.kwh
                    elif effective_basis == "kW":
                        pm = (c.peak_method or "").upper()
                        if pm in ("", "NCP"):
                            amt = tier_rate * m.peak_kw
                        elif pm == "RPLC":
                            amt = tier_rate * rplc_kw
                        else:
                            amt = tier_rate * cp_kw
            else:
                if c.basis == "kWh":
                    amt = c.rate * m.kwh
                elif c.basis == "fixed":
                    amt = c.rate
                elif c.basis == "kW":
                    pm = (c.peak_method or "").upper()
                    if pm in ("", "NCP"):
                        amt = c.rate * m.peak_kw
                    elif pm == "RPLC":
                        amt = c.rate * rplc_kw
                    else:
                        amt = c.rate * cp_kw
            out[c.name] = out.get(c.name,0.0) + amt
        return out

    def price_yearly(self, fac: Facility) -> Dict[str, float]:
        comps = self._lookup(fac.utility, fac.rate_class)
        yearly: Dict[str, float] = {}
        cp_kw = self._cp_kw(fac)
        rplc_kw = self._rplc_kw(fac)
        for m in fac.monthly:
            mt = self._price_month(comps, m, cp_kw, rplc_kw)
            for k,v in mt.items():
                yearly[k] = yearly.get(k,0.0) + v
        yearly["TOTAL"] = sum(v for k,v in yearly.items())
        supply_names = {c.name for c in comps if c.section == "supply"}
        supply_total = sum(v for k,v in yearly.items() if k in supply_names)
        yearly["SUPPLY_TOTAL"] = supply_total
        yearly["DELIVERY_TOTAL"] = yearly["TOTAL"] - supply_total
        return yearly

    def apply_li_discount(self, fac: Facility, baseline: Dict[str, float],
                          discount_percent: float, applies_to: str = "total") -> Dict[str, float]:
        """Apply LI bill discount to baseline BEFORE bucket_totals/estimate_bill_savings."""
        if not discount_percent or discount_percent <= 0:
            return baseline
        factor = 1.0 - (discount_percent / 100.0)
        comps = self._lookup(fac.utility, fac.rate_class)
        supply_names = {c.name for c in comps if c.section == "supply"}
        result = dict(baseline)
        reserved = {"TOTAL", "DELIVERY_TOTAL", "SUPPLY_TOTAL"}
        for key in list(result.keys()):
            if key in reserved:
                continue
            is_supply = key in supply_names
            if applies_to == "total":
                result[key] = result[key] * factor
            elif applies_to == "delivery_only" and not is_supply:
                result[key] = result[key] * factor
            elif applies_to == "supply_only" and is_supply:
                result[key] = result[key] * factor
        supply_total = sum(v for k,v in result.items() if k in supply_names and k not in reserved)
        all_total = sum(v for k,v in result.items() if k not in reserved)
        result["TOTAL"] = all_total
        result["SUPPLY_TOTAL"] = supply_total
        result["DELIVERY_TOTAL"] = all_total - supply_total
        return result

    def bucket_totals(self, fac: Facility, baseline_totals: Dict[str,float]) -> Dict[str,float]:
        """Split the baseline bill into kWh, NCP kW, CP kW buckets for savings math."""
        comps = {c.name: c for c in self._lookup(fac.utility, fac.rate_class)}
        kwh_total = kw_ncp_total = kw_cp_total = 0.0
        for name, amt in baseline_totals.items():
            if name == "TOTAL":
                continue
            c = comps.get(name)
            if not c:
                continue
            if c.basis == "kWh":
                kwh_total += amt
            elif c.basis == "kW":
                pm = (c.peak_method or "").upper()
                if pm in ("", "NCP"):
                    kw_ncp_total += amt
                else:
                    kw_cp_total += amt
        return {"kwh_total": kwh_total, "kw_ncp_total": kw_ncp_total, "kw_cp_total": kw_cp_total}

    def blended_kw_rate_year(self, fac: Facility, *, method: Literal["NCP","CP"]) -> float:
        """Return the sum of ($/kW * months_applied) across all NCP or CP components."""
        comps = self._lookup(fac.utility, fac.rate_class)
        year_sum = 0.0
        for c in comps:
            if c.basis != "kW":
                continue
            pm = (c.peak_method or "").upper()
            is_ncp = (pm in ("","NCP"))
            if (method == "NCP" and not is_ncp) or (method == "CP" and is_ncp):
                continue
            year_sum += c.rate * len(c.applies_months)
        return year_sum

# -------------------------
# Solution Config + Evaluation
# -------------------------

@dataclass
class EvaluatedSolution:
    name: str
    capacity: float
    capacity_unit: str
    capex: float
    opex: float
    lifetime_years: int
    kwh_reduction_pct: float
    ncp_mode: Literal['percent','kw']
    ncp_value: float
    cp_mode: Literal['percent','kw']
    cp_value: float
    not_applicable: bool = False

class SolutionConfig:
    def __init__(self, data: Dict):
        self.data = data

    @staticmethod
    def _safe_eval(expr: str, allowed: Dict) -> float:
        try:
            return float(eval(expr, {"__builtins__": {}}, allowed))
        except ZeroDivisionError:
            return 0.0

    @staticmethod
    def _between(x: float, lo: float|None, hi: float|None, *, lo_inclusive=True, hi_inclusive=False) -> bool:
        if lo is not None and (x < lo if lo_inclusive else x <= lo): return False
        if hi is not None and (x > hi if hi_inclusive else x >= hi): return False
        return True

    def _eval_capacity(self, spec: Dict, *, annual_kwh: float, peak_kw: float,
                       facility_state: Optional[str] = None, annual_gas_therms: Optional[float] = None,
                       utility: Optional[str] = None,
                       rate_class: Optional[str] = None,
                       fuel_type: str = "natural_gas",
                       fuel_kwh_per_unit: float = 29.307,
                       total_kwh_rate: float = 0.0,
                       total_ncp_rate: float = 0.0,
                       total_cp_rate: float = 0.0,
                       solar_capacity_kw: Optional[float] = None,
                       sheddable_kw: float = 0.0,
                       non_demand_rate_class: bool = False) -> float:
        kind = spec.get("kind")
        if kind == "expr":
            allowed = {
                "annual_kwh": annual_kwh,
                "peak_kw": peak_kw,
                "facility_state": facility_state,
                "annual_gas_therms": annual_gas_therms,
                "utility": utility,
                "rate_class": rate_class,
                "fuel_type": fuel_type,
                "fuel_kwh_per_unit": fuel_kwh_per_unit,
                "total_kwh_rate": total_kwh_rate,
                "total_ncp_rate": total_ncp_rate,
                "total_cp_rate": total_cp_rate,
                "solar_capacity_kw": solar_capacity_kw,
                "sheddable_kw": sheddable_kw,
                "non_demand_rate_class": non_demand_rate_class,
                "min": min,
                "max": max,
                "exp": math.exp,
                "HDD": HDD,
                "Segment": Segment,
                "SeasonalCOP": SeasonalCOP,
                "FuelRate": FuelRate,
                "GasRate": GasRate,
                "ElectricRate": ElectricRate,
                "SolarYield": SolarYield,
                "LoadFactor": LoadFactor,
                "ExportCreditRate": ExportCreditRate,
            }
            return self._safe_eval(spec["expr"], allowed)

    def _eval_capex(self, spec: Dict, *, capacity: float, peak_kw: float, annual_energy_bill: float,
                    facility_state: Optional[str] = None,
                    annual_gas_therms: Optional[float] = None,
                    utility: Optional[str] = None,
                    rate_class: Optional[str] = None,
                    fuel_type: str = "natural_gas",
                    fuel_kwh_per_unit: float = 29.307,
                    total_kwh_rate: float = 0.0,
                    total_ncp_rate: float = 0.0,
                    total_cp_rate: float = 0.0,
                    sheddable_kw: float = 0.0,
                    non_demand_rate_class: bool = False) -> float:
        kind = spec.get("kind")
        if kind == "percent_of_bill_tiered_by_peak":
            for t in spec["tiers"]:
                lo, hi = t.get("min_peak_kw"), t.get("max_peak_kw")
                if self._between(peak_kw, lo, hi, lo_inclusive=True, hi_inclusive=True if hi is not None else False):
                    return annual_energy_bill * float(t["percent"])
            return 0.0
        if kind == "piecewise_rate_per_capacity":
            mult = float(spec.get("broker_multiplier", 1.0))
            for t in spec["tiers"]:
                lo, hi = t.get("min_capacity"), t.get("max_capacity")
                if t.get("not_applicable") and self._between(capacity, None, hi):
                    return None
                if self._between(capacity, lo, hi):
                    return capacity * float(t["rate_per_unit"]) * mult
            return 0.0
        if kind == "per_capacity_peaktier":
            mult = float(spec.get("broker_multiplier", 1.0))
            for t in spec["tiers"]:
                lo, hi = t.get("min_peak_kw"), t.get("max_peak_kw")
                if self._between(peak_kw, lo, hi, lo_inclusive=True, hi_inclusive=False):
                    return capacity * float(t["rate_per_unit"]) * mult
            return capacity * float(spec.get("default_rate_per_unit", 0.0)) * mult
        if kind == "flat_zero":
            return 0.0
        if kind == "expr":
            # Support expression-based capex calculations
            allowed = {
                "capacity": capacity,
                "peak_kw": peak_kw,
                "annual_energy_bill": annual_energy_bill,
                "facility_state": facility_state,
                "annual_gas_therms": annual_gas_therms,  # ADDED THIS
                "utility": utility,
                "rate_class": rate_class,  # ADDED THIS
                "non_demand_rate_class": non_demand_rate_class,
                "sheddable_kw": sheddable_kw,
                "total_kwh_rate": total_kwh_rate,  # ADD
                "total_ncp_rate": total_ncp_rate,  # ADD
                "total_cp_rate": total_cp_rate,  # ADD
                "min": min,  # ADD
                "max": max,  # ADD
                "exp": math.exp,  # ADD
                "HDD": HDD,  # ADD
                "Segment": Segment,
                "SeasonalCOP": SeasonalCOP,
                "GasRate": GasRate,
                "ElectricRate": ElectricRate,
                "SolarYield": SolarYield,
                "LoadFactor": LoadFactor,
                "ExportCreditRate": ExportCreditRate,
            }
            allowed["fuel_type"] = fuel_type
            allowed["fuel_kwh_per_unit"] = fuel_kwh_per_unit
            allowed["FuelRate"] = FuelRate
            return self._safe_eval(spec["expr"], allowed)
        raise ValueError(f"capex.kind not supported: {kind}")

    def _eval_opex(self, spec: Dict, *, capacity: float, peak_kw: float, annual_energy_bill: float, capex_val: float,
                   facility_state: Optional[str] = None,
                   annual_gas_therms: Optional[float] = None,
                   utility: Optional[str] = None,
                   rate_class: Optional[str] = None,
                   fuel_type: str = "natural_gas",
                   fuel_kwh_per_unit: float = 29.307,
                   total_kwh_rate: float = 0.0,
                   total_ncp_rate: float = 0.0,
                   total_cp_rate: float = 0.0,
                   sheddable_kw: float = 0.0,
                   non_demand_rate_class: bool = False) -> float:
        kind = spec.get("kind")
        if kind == "percent_of_bill": return annual_energy_bill * float(spec["percent"])
        if kind == "per_capacity": return capacity * float(spec["rate_per_unit"])
        if kind == "chp_formula": return capacity * 20.0 + capex_val * 0.20
        if kind == "zero": return 0.0
        if kind == "expr":
            # Support expression-based opex calculations
            allowed = {
                "capacity": capacity,
                "peak_kw": peak_kw,
                "annual_energy_bill": annual_energy_bill,
                "capex_val": capex_val,
                "capex": capex_val,  # alias — FormulaBuilder.VARIABLES advertises this name as "capex"
                "facility_state": facility_state,
                "annual_gas_therms": annual_gas_therms,  # ADDED THIS
                "utility": utility,
                "rate_class": rate_class,  # ADDED THIS
                "non_demand_rate_class": non_demand_rate_class,
                "sheddable_kw": sheddable_kw,
                "total_kwh_rate": total_kwh_rate,  # ADD
                "total_ncp_rate": total_ncp_rate,  # ADD
                "total_cp_rate": total_cp_rate,  # ADD
                "min": min,  # ADD
                "max": max,  # ADD
                "exp": math.exp,  # ADD
                "HDD": HDD,  # ADD
                "Segment": Segment,
                "SeasonalCOP": SeasonalCOP,
                "GasRate": GasRate,
                "ElectricRate": ElectricRate,
                "SolarYield": SolarYield,
                "LoadFactor": LoadFactor,
                "ExportCreditRate": ExportCreditRate,
            }
            allowed["fuel_type"] = fuel_type
            allowed["fuel_kwh_per_unit"] = fuel_kwh_per_unit
            allowed["FuelRate"] = FuelRate
            return self._safe_eval(spec["expr"], allowed)
        raise ValueError(f"opex.kind not supported: {kind}")

    def _eval_percent_or_kw(self, spec: Dict, *, ctx: Dict[str, float]) -> Tuple[str, float]:
        kind = spec.get("kind")
        if kind == "percent":
            return "percent", float(spec.get("value", 0.0))
        if kind == "expr":
            allowed = {
                "capacity": ctx["capacity"],
                "peak_kw": ctx["peak_kw"],
                "annual_kwh": ctx["annual_kwh"],
                "kwh_reduction": ctx.get("kwh_reduction", 0.0),
                "annual_gas_therms": ctx.get("annual_gas_therms"),
                "utility": ctx.get("utility"),
                "rate_class": ctx.get("rate_class"),
                "non_demand_rate_class": ctx.get("non_demand_rate_class", False),
                "sheddable_kw": ctx.get("sheddable_kw", 0.0),
                "fuel_type": ctx.get("fuel_type", "natural_gas"),
                "fuel_kwh_per_unit": ctx.get("fuel_kwh_per_unit", 29.307),
                "total_kwh_rate": ctx.get("total_kwh_rate", 0.0),
                "total_ncp_rate": ctx.get("total_ncp_rate", 0.0),
                "total_cp_rate": ctx.get("total_cp_rate", 0.0),
                "min": min,
                "max": max,
                "exp": math.exp,
                "HDD": HDD,
                "Segment": Segment,
                "SeasonalCOP": SeasonalCOP,
                "FuelRate": FuelRate,
                "GasRate": GasRate,
                "ElectricRate": ElectricRate,
                "SolarYield": SolarYield,
                "LoadFactor": LoadFactor,
                "ExportCreditRate": ExportCreditRate,
            }
            #DEBUG:
            print(f"\n🔍 Evaluating expr: {spec['expr'][:80]}...")
            print("Variables:")
            for key, value in allowed.items():
                if not callable(value):  # Only print non-function values
                    print(f"  {key} = {value}")

            # Dynamically evaluate any functions that appear in the expression
            if ctx.get("utility"):
                utility_name = ctx.get("utility")
                print("Function calls:")
                for key, value in allowed.items():
                    if callable(value) and key in spec['expr']:
                        try:
                            # These functions take utility as parameter
                            result = value(utility_name)
                            print(f"  {key}('{utility_name}') = {result}")
                        except Exception as e:
                            print(f"  {key}(...) = ERROR: {e}")

            result = self._safe_eval(spec["expr"], allowed)
            print(f"  → Result: {result}")
            #END DEBUG
            return "percent", result
        if kind == "kw_expr": # not currently a valid pathway; kw_expr is not an allowed input
            allowed = {
                "capacity": ctx["capacity"],
                "peak_kw": ctx["peak_kw"],
                "annual_kwh": ctx["annual_kwh"],
                "annual_gas_therms": ctx.get("annual_gas_therms"),
                "utility": ctx.get("utility"),
                "rate_class": ctx.get("rate_class"),
                "non_demand_rate_class": ctx.get("non_demand_rate_class", False),
                "sheddable_kw": ctx.get("sheddable_kw", 0.0),
                "fuel_type": ctx.get("fuel_type", "natural_gas"),
                "fuel_kwh_per_unit": ctx.get("fuel_kwh_per_unit", 29.307),
                "total_kwh_rate": ctx.get("total_kwh_rate", 0.0),
                "total_ncp_rate": ctx.get("total_ncp_rate", 0.0),
                "total_cp_rate": ctx.get("total_cp_rate", 0.0),
                "min": min,
                "max": max,
                "exp": math.exp,
                "HDD": HDD,
                "Segment": Segment,
                "SeasonalCOP": SeasonalCOP,
                "FuelRate": FuelRate,
                "GasRate": GasRate,
                "ElectricRate": ElectricRate,
                "SolarYield": SolarYield,
                "LoadFactor": LoadFactor,
                "ExportCreditRate": ExportCreditRate,
            }

            return "kw", self._safe_eval(spec["expr"], allowed)
        raise ValueError(f"savings.kind not supported: {kind}")

    def evaluate(self, name: str, *, annual_kwh: float, peak_kw: float,
                annual_energy_bill: float, facility_state: Optional[str] = None,
                annual_gas_therms: Optional[float] = None,
                utility: Optional[str] = None,
                rate_class: Optional[str] = None,
                fuel_type: str = "natural_gas",
                fuel_kwh_per_unit: float = 29.307,
                total_kwh_rate: float = 0.0,
                total_ncp_rate: float = 0.0,
                total_cp_rate: float = 0.0,
                solar_capacity_kw: Optional[float] = None,
                sheddable_kw: float = 0.0,
                non_demand_rate_class: bool = False,
                capacity_override_inputs: Optional[Dict[str, float]] = None) -> EvaluatedSolution:
        s = self.data["solutions"][name]
        # Config-driven capacity override: if the solution defines a capacity_override block
        # and all required inputs are provided with positive values, evaluate its expr and
        # use the result instead of the normal capacity formula.
        capacity = None
        override_block = s.get("capacity_override")
        if override_block and capacity_override_inputs:
            required_keys = [inp["key"] for inp in override_block.get("inputs", [])]
            if required_keys and all((capacity_override_inputs.get(k) or 0) > 0 for k in required_keys):
                ctx = {k: float(capacity_override_inputs[k]) for k in required_keys}
                v = self._safe_eval(override_block["expr"], ctx)
                if v > 0:
                    capacity = v
        if capacity is None:
            capacity = self._eval_capacity(
                s["capacity"],
                annual_kwh=annual_kwh,
                peak_kw=peak_kw,
                facility_state=facility_state,
                utility=utility,
                rate_class=rate_class,
                annual_gas_therms=annual_gas_therms,
                fuel_type=fuel_type,
                fuel_kwh_per_unit=fuel_kwh_per_unit,
                total_kwh_rate=total_kwh_rate,
                total_ncp_rate=total_ncp_rate,
                total_cp_rate=total_cp_rate,
                solar_capacity_kw=solar_capacity_kw,
                sheddable_kw=sheddable_kw,
                non_demand_rate_class=non_demand_rate_class)
        capex_val = self._eval_capex(s["capex"], capacity=capacity, peak_kw=peak_kw, annual_energy_bill=annual_energy_bill,
                              facility_state=facility_state,
                              annual_gas_therms=annual_gas_therms,
                              utility=utility,
                              rate_class=rate_class,
                              fuel_type=fuel_type,
                              fuel_kwh_per_unit=fuel_kwh_per_unit,
                              total_kwh_rate=total_kwh_rate,
                              total_ncp_rate=total_ncp_rate,
                              total_cp_rate=total_cp_rate,
                              sheddable_kw=sheddable_kw,
                              non_demand_rate_class=non_demand_rate_class)
        na = capex_val is None
        capex_val = float("nan") if na else float(capex_val)
        opex_val = 0.0 if na else self._eval_opex(s["opex"], capacity=capacity, peak_kw=peak_kw,
                                                  annual_energy_bill=annual_energy_bill,
                                                  capex_val=capex_val if not math.isnan(capex_val) else 0.0,
                                                  facility_state=facility_state,
                                                  annual_gas_therms=annual_gas_therms,
                                                  utility=utility,
                                                  rate_class=rate_class,
                                                  fuel_type=fuel_type,
                                                  fuel_kwh_per_unit=fuel_kwh_per_unit,
                                                  total_kwh_rate=total_kwh_rate,
                                                  total_ncp_rate=total_ncp_rate,
                                                  total_cp_rate=total_cp_rate,
                                                  sheddable_kw=sheddable_kw,
                                                  non_demand_rate_class=non_demand_rate_class)
        ctx = {"capacity": capacity, "peak_kw": peak_kw, "annual_kwh": annual_kwh, "facility_state": facility_state, "annual_gas_therms": annual_gas_therms, "utility": utility, "rate_class": rate_class, "fuel_type": fuel_type, "fuel_kwh_per_unit": fuel_kwh_per_unit, "total_kwh_rate": total_kwh_rate, "total_ncp_rate": total_ncp_rate, "total_cp_rate": total_cp_rate, "sheddable_kw": sheddable_kw, "non_demand_rate_class": non_demand_rate_class}
        kwh_mode, kwh_pct = self._eval_percent_or_kw(s["savings"]["kwh_reduction"], ctx=ctx)
        if kwh_mode != "percent":
            raise ValueError("kwh_reduction must be percent")
        ctx["kwh_reduction"] = kwh_pct
        ncp_mode, ncp_val = self._eval_percent_or_kw(s["savings"]["ncp_kw_reduction"], ctx=ctx)
        cp_mode,  cp_val  = self._eval_percent_or_kw(s["savings"]["cp_kw_reduction"],  ctx=ctx)
        return EvaluatedSolution(
            name=name,
            capacity=capacity,
            capacity_unit=s.get("capacity_unit",""),
            capex=capex_val,
            opex=opex_val,
            lifetime_years=int(s["lifetime_years"]),
            kwh_reduction_pct=float(kwh_pct),
            ncp_mode=ncp_mode, ncp_value=float(ncp_val),
            cp_mode=cp_mode,   cp_value=float(cp_val),
            not_applicable=na
        )

# -------------------------
# Savings math
# -------------------------

def bill_savings_detail(engine: SavingsEngine, fac: Facility, baseline: Dict[str, float],
                        ev: EvaluatedSolution) -> tuple:
    """Return (kwh_savings, ncp_savings, cp_savings) in dollars."""
    buckets = engine.bucket_totals(fac, baseline)
    kwh_sv = buckets["kwh_total"] * (ev.kwh_reduction_pct / 100.0)
    if ev.ncp_mode == "percent":
        ncp_sv = buckets["kw_ncp_total"] * (ev.ncp_value / 100.0)
    else:
        ncp_rate_yearsum = engine.blended_kw_rate_year(fac, method="NCP")
        ncp_sv = ev.ncp_value * ncp_rate_yearsum
    if hasattr(fac, 'sheddable_kw') and fac.sheddable_kw is not None:
        cp_rate_yearsum = engine.blended_kw_rate_year(fac, method="CP")
        cp_sv = fac.sheddable_kw * cp_rate_yearsum
    else:
        if ev.cp_mode == "percent":
            cp_sv = buckets["kw_cp_total"] * (ev.cp_value / 100.0)
        else:
            cp_rate_yearsum = engine.blended_kw_rate_year(fac, method="CP")
            cp_sv = ev.cp_value * cp_rate_yearsum
    return kwh_sv, ncp_sv, cp_sv

def estimate_bill_savings(engine: SavingsEngine, fac: Facility, baseline: Dict[str, float],
                          ev: EvaluatedSolution) -> float:
    kwh_sv, ncp_sv, cp_sv = bill_savings_detail(engine, fac, baseline, ev)
    return kwh_sv + ncp_sv + cp_sv

def simple_payback(capex: float, annual_net_benefit: float) -> float:
    return math.inf if annual_net_benefit <= 0 else capex / annual_net_benefit

# -------------------------
# Robust IRR (no overflow)
# -------------------------

def irr(cashflows: List[float]) -> Optional[float]:
    """
    Robust IRR via bracketing (bisection).
    Returns None when cashflows don't change sign or IRR can't be bracketed.
    """
    if not cashflows or all((cf is None) for cf in cashflows):
        return None
    if any((cf != cf) for cf in cashflows):  # NaN
        return None
    has_pos = any(cf > 0 for cf in cashflows)
    has_neg = any(cf < 0 for cf in cashflows)
    if not (has_pos and has_neg):
        return None

    def npv(rate: float) -> float:
        # Safe NPV: iterative denominator to avoid pow overflow; clamp near -1
        if rate <= -0.999999999:
            rate = -0.999999999
        total = 0.0
        denom = 1.0
        one_plus = 1.0 + rate
        for t, cf in enumerate(cashflows):
            if t == 0:
                total += cf
            else:
                denom *= one_plus
                if denom == 0.0 or (denom == float('inf')) or (denom == float('-inf')):
                    continue
                total += cf / denom
        return total

    # Bracket search
    low, high = -0.99, 1.0
    f_low, f_high = npv(low), npv(high)

    # Expand high until sign differs or cap out
    attempts = 0
    while f_low * f_high > 0 and attempts < 30:
        high = high * 2.0 + 0.5
        f_high = npv(high)
        attempts += 1

    if f_low * f_high > 0:
        low_try = -0.999
        f_low_try = npv(low_try)
        if f_low_try * f_high <= 0:
            low, f_low = low_try, f_low_try
        else:
            return None  # not bracketed

    # Bisection
    for _ in range(200):
        mid = (low + high) / 2.0
        f_mid = npv(mid)
        if abs(f_mid) < 1e-9 or abs(high - low) < 1e-9:
            return mid
        if f_low * f_mid <= 0:
            high, f_high = mid, f_mid
        else:
            low, f_low = mid, f_mid
    return (low + high) / 2.0

# -------------------------
# CLI Helpers
# -------------------------

def prompt_facility() -> Facility:
    print("Enter facility parameters (press Enter for optional fields).")
    company = input("Company: ").strip()
    address = input("Address (optional): ").strip()
    utility = input("Utility (default DEMO_UTILITY): ").strip() or "DEMO_UTILITY"
    rate_class = input("Rate class (default DEMO_RC): ").strip() or "DEMO_RC"
    annual_kwh = int(input("Annual kWh (integer): ").replace(",","").strip())
    peak_kw = float(input("Peak kW (float): ").strip())

    monthly = [MonthlyLoad(month=date(date.today().year, m, 1), kwh=annual_kwh/12.0, peak_kw=peak_kw) for m in range(1,13)]
    return Facility(
        id=f"{company[:8]}-{utility}-{rate_class}",
        company=company, address=address,
        utility=utility, rate_class=rate_class,
        annual_kwh=annual_kwh, peak_kw=peak_kw, monthly=monthly)

def load_solutions(path: Union[str, Path]) -> Dict:
    p = Path(path)
    if p.exists():
        return json.loads(p.read_text())
    # Fallback to sibling file
    return json.loads(Path(__file__).with_name("solutions_config.json").read_text())

# -------------------------
# Main
# -------------------------

def main():
    tariff = load_tariff_library(Path("tariff_library.json"))
    if not tariff:
        tariff = make_placeholder_tariff()
    lookup: TariffLookup = lambda u, r: tariff.get((u, r), [])
    engine = SavingsEngine(lookup)

    fac = prompt_facility()
    baseline = engine.price_yearly(fac)
    print(f"\nEstimated baseline annual bill: ${baseline.get('TOTAL',0.0):,.0f}")

    try:
        solutions_data = load_solutions("solutions_config.json")
    except Exception as e:
        print("ERROR: Could not load solutions_config.json:", e)
        return
    solver = SolutionConfig(solutions_data)

    names = list(solutions_data.get("solutions", {}).keys())
    results = []

    for name in names:
        ev = solver.evaluate(name, annual_kwh=fac.annual_kwh, peak_kw=fac.peak_kw, annual_energy_bill=baseline.get('TOTAL',0.0))
        if ev.not_applicable or (isinstance(ev.capex, float) and math.isnan(ev.capex)):
            savings = 0.0
            net_benefit = 0.0
            project_irr = None
            payback = math.inf
        else:
            savings = estimate_bill_savings(engine, fac, baseline, ev)
            net_benefit = savings - ev.opex
            cfs = [-ev.capex] + [net_benefit]*ev.lifetime_years
            if ev.capex == 0 and net_benefit > 0:
                project_irr = float('inf')
                payback = 0.0
            elif ev.capex == 0 and net_benefit == 0:
                project_irr = None
                payback = math.inf
            else:
                project_irr = irr(cfs)
                payback = simple_payback(ev.capex, net_benefit)

        results.append({
            "name": name, "ev": ev,
            "savings_min": savings, "savings_max": savings,
            "net_benefit": net_benefit,
            "payback_years": payback,
            "irr": project_irr
        })

    results.sort(key=lambda r: r["savings_max"], reverse=True)

    def money(x):
        if x is None or (isinstance(x,float) and math.isnan(x)): return "N/A"
        if isinstance(x,float) and math.isinf(x): return "∞"
        return f"${x:,.0f}"

    print("\n--- Ranked solutions by upper-end annual savings ---")
    print(f"{'Solution':22s} | {'Savings Range/yr':>20s} | {'CapEx':>12s} | {'OpEx/yr':>10s} | {'Life(y)':>7s} | {'Payback(y)':>10s} | {'IRR':>8s}")
    print("-"*110)
    for r in results:
        ev = r["ev"]
        rng = f"{money(r['savings_min'])} – {money(r['savings_max'])}"
        if r["irr"] is None:
            irr_txt = "N/A"
        elif isinstance(r["irr"], float) and math.isinf(r["irr"]):
            irr_txt = "∞"
        else:
            irr_txt = f"{r['irr']*100:,.1f}%"
        payback_txt = "∞" if (isinstance(r["payback_years"], float) and math.isinf(r["payback_years"])) else f"{r['payback_years']:.2f}"
        print(f"{r['name']:22s} | {rng:>20s} | {money(ev.capex):>12s} | {money(ev.opex):>10s} | {ev.lifetime_years:>7d} | {payback_txt:>10s} | {irr_txt:>8s}")

if __name__ == "__main__":
    main()
