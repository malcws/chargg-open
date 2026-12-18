#!/usr/bin/env python3
"""
Update rate data in state_rates.json from EIA APIs.

Electric rates (monthly):       python update_electric_rates.py
Electric + gas rates (annual):  python update_electric_rates.py --gas

Electric rates come from EIA Electric Power Monthly (Table 5.6.a equivalent).
Gas rates (commercial $/therm) come from EIA Natural Gas Summary.

Requires EIA_API_KEY in .env or environment. Free key at https://www.eia.gov/opendata/
"""

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

import requests

# ── Config ────────────────────────────────────────────────────────────────────

def _load_env():
    env_path = Path(__file__).parent / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip().lstrip("export ")
            if "=" in line and not line.startswith("#"):
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())

_load_env()

EIA_API_KEY       = os.environ.get("EIA_API_KEY", "")
STATE_RATES       = Path(__file__).parent / "data" / "shared" / "state_rates.json"
EIA_ELEC_ENDPOINT = "https://api.eia.gov/v2/electricity/retail-sales/data/"
EIA_GAS_ENDPOINT  = "https://api.eia.gov/v2/natural-gas/pri/sum/data/"
EIA_ENDPOINT      = EIA_ELEC_ENDPOINT   # legacy alias used below
SECTORS = {
    "residential": "RES",
    "commercial":  "COM",
    "industrial":  "IND",
}

# States we expect (50 + DC). Used to warn on missing data.
ALL_STATES = {
    "AL","AK","AZ","AR","CA","CO","CT","DE","FL","GA",
    "HI","ID","IL","IN","IA","KS","KY","LA","ME","MD",
    "MA","MI","MN","MS","MO","MT","NE","NV","NH","NJ",
    "NM","NY","NC","ND","OH","OK","OR","PA","RI","SC",
    "SD","TN","TX","UT","VT","VA","WA","WV","WI","WY","DC",
}


# ── API fetch ─────────────────────────────────────────────────────────────────

def fetch_sector(sector: str) -> tuple[dict[str, float], str]:
    """
    Return ({state: $/kWh}, period_string) for the most recent month available.
    Price from EIA is in cents/kWh; we divide by 100.
    If the most recent period is missing states, falls back to the prior month.
    """
    params = {
        "api_key":             EIA_API_KEY,
        "frequency":           "monthly",
        "data[0]":             "price",
        "facets[sectorid][]":  SECTORS[sector],
        "sort[0][column]":     "period",
        "sort[0][direction]":  "desc",
        "length":              200,   # covers 2+ months × 51 states comfortably
        "offset":              0,
    }
    try:
        resp = requests.get(EIA_ENDPOINT, params=params, timeout=30)
        resp.raise_for_status()
        payload = resp.json()
    except requests.HTTPError as e:
        sys.exit(f"HTTP {e.response.status_code} fetching {sector} rates: {e}")
    except requests.RequestException as e:
        sys.exit(f"Network error fetching {sector} rates: {e}")

    rows = payload.get("response", {}).get("data", [])
    if not rows:
        sys.exit(f"EIA API returned no data for sector '{sector}'")

    # Collect periods in descending order and pick the first with ≥ 48 states
    from collections import defaultdict
    by_period: dict[str, dict[str, float]] = defaultdict(dict)
    for row in rows:
        sid = row.get("stateid", "")
        if sid in ("US", "") or sid not in ALL_STATES:
            continue
        price = row.get("price")
        if price is None:
            continue
        try:
            by_period[row["period"]][sid] = round(float(price) / 100, 4)
        except (TypeError, ValueError):
            pass

    for period in sorted(by_period.keys(), reverse=True):
        rates = by_period[period]
        if len(rates) >= 48:
            missing = ALL_STATES - set(rates)
            if missing:
                print(f"  [{sector}] {period}: {len(rates)} states "
                      f"(missing: {', '.join(sorted(missing))})")
            return rates, period
        print(f"  [{sector}] skipping {period} — only {len(rates)} states")

    sys.exit(f"No period with sufficient state coverage found for '{sector}'")


# ── Gas rates ─────────────────────────────────────────────────────────────────

def _duoarea_to_state(code: str) -> str | None:
    """EIA natural-gas duoarea codes are 'S' + 2-letter state (e.g. 'SIL' → 'IL')."""
    if len(code) == 3 and code.startswith("S"):
        return code[1:]
    return None


def fetch_gas_rates() -> tuple[dict[str, float], str]:
    """
    Return ({state: $/therm}, period_string) for most recent annual data.
    EIA Natural Gas Summary reports in $/MCF; divide by 10 → $/therm.
    Uses Commercial (PCS) sector to match existing gas_rates data.
    """
    params = {
        "api_key":            EIA_API_KEY,
        "frequency":          "annual",
        "data[0]":            "value",
        "facets[process][]":  "PCS",
        "sort[0][column]":    "period",
        "sort[0][direction]": "desc",
        "length":             300,
        "offset":             0,
    }
    try:
        resp = requests.get(EIA_GAS_ENDPOINT, params=params, timeout=30)
        resp.raise_for_status()
        payload = resp.json()
    except requests.HTTPError as e:
        sys.exit(f"HTTP {e.response.status_code} fetching gas rates: {e}")
    except requests.RequestException as e:
        sys.exit(f"Network error fetching gas rates: {e}")

    rows = payload.get("response", {}).get("data", [])
    if not rows:
        sys.exit("EIA API returned no data for natural gas rates")

    from collections import defaultdict
    by_period: dict[str, dict[str, float]] = defaultdict(dict)
    for row in rows:
        state = _duoarea_to_state(row.get("duoarea", ""))
        if not state or state not in ALL_STATES:
            continue
        value = row.get("value")
        if value is None:
            continue
        try:
            by_period[row["period"]][state] = round(float(value) / 10, 4)
        except (TypeError, ValueError):
            pass

    for period in sorted(by_period.keys(), reverse=True):
        rates = by_period[period]
        if len(rates) >= 40:   # gas has fewer states than electric (some states lack gas)
            missing = ALL_STATES - set(rates)
            if missing:
                print(f"  [gas] {period}: {len(rates)} states "
                      f"(no data for: {', '.join(sorted(missing))} — keep existing values)")
            return rates, period
        print(f"  [gas] skipping {period} — only {len(rates)} states")

    sys.exit("No period with sufficient state coverage found for gas rates")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Update rate data in state_rates.json from EIA APIs")
    parser.add_argument("--gas", action="store_true",
                        help="Also update natural gas rates (annual EIA data; run once/year)")
    args = parser.parse_args()

    if not EIA_API_KEY:
        sys.exit("EIA_API_KEY not set. Add it to .env or export it in your shell.")
    if not STATE_RATES.exists():
        sys.exit(f"state_rates.json not found at {STATE_RATES}")

    state_rates = json.loads(STATE_RATES.read_text())

    results: dict[str, dict[str, float]] = {}
    periods: list[str] = []

    for sector in SECTORS.keys():
        print(f"Fetching {sector}...", end=" ", flush=True)
        rates, period = fetch_sector(sector)
        results[sector] = rates
        periods.append(period)
        print(f"{len(rates)} states  [{period}]")

    # Warn if sectors landed on different periods (shouldn't happen but possible
    # for preliminary data)
    if len(set(periods)) > 1:
        print(f"  Warning: sectors returned different periods: {set(periods)}")

    data_period = max(periods)   # use the most recent

    # Write sector-specific keys
    state_rates["electric_rates_residential"] = dict(sorted(results["residential"].items()))
    state_rates["electric_rates_commercial"]  = dict(sorted(results["commercial"].items()))
    state_rates["electric_rates_industrial"]  = dict(sorted(results["industrial"].items()))

    # Legacy electric_rates = mean of all three sectors for each state
    all_states = sorted(set(results["residential"]) | set(results["commercial"]) | set(results["industrial"]))
    state_rates["electric_rates"] = {
        st: round(sum(results[s].get(st, 0) for s in ("residential", "commercial", "industrial")) /
                  sum(1 for s in ("residential", "commercial", "industrial") if results[s].get(st) is not None), 4)
        for st in all_states
    }

    # Update source metadata
    state_rates.setdefault("sources", {})["electric_rates"] = {
        "source":       "EIA Electric Power Monthly (Table 5.6.A equivalent)",
        "source_url":   "https://www.eia.gov/electricity/monthly/epm_table_grapher.php?t=epmt_5_6_a",
        "api_endpoint": EIA_ELEC_ENDPOINT,
        "sectors":      list(SECTORS.keys()),
        "data_period":  data_period,
        "last_updated": date.today().isoformat(),
        "units":        "dollars_per_kwh",
        "notes":        "Residential, commercial, and industrial sector rates. "
                        "Legacy electric_rates key mirrors commercial for backward compatibility.",
    }

    # ── Optional gas rate update ───────────────────────────────────────────────
    if args.gas:
        print(f"\nFetching gas rates...", end=" ", flush=True)
        gas_rates, gas_period = fetch_gas_rates()
        print(f"{len(gas_rates)} states  [{gas_period}]")

        # Merge: EIA covers ~47 states; preserve existing values for missing ones
        existing_gas = state_rates.get("gas_rates", {})
        merged_gas = {**existing_gas, **gas_rates}   # API result wins on overlap
        state_rates["gas_rates"] = dict(sorted(merged_gas.items()))

        state_rates.setdefault("sources", {})["gas_rates"] = {
            "source":       "EIA Natural Gas Summary, Commercial Sector",
            "source_url":   "https://www.eia.gov/dnav/ng/ng_pri_sum_a_EPG0_PCS_DMcf_a.htm",
            "api_endpoint": EIA_GAS_ENDPOINT,
            "sector":       "Commercial ($/therm, converted from $/MCF ÷ 10)",
            "data_year":    gas_period,
            "last_updated": date.today().isoformat(),
            "notes":        "EIA covers ~47 states; states with no pipeline gas (e.g. HI) "
                            "retain prior estimated values.",
        }

        # Recalculate national average gas rate from updated data
        all_gas = list(state_rates["gas_rates"].values())
        state_rates.setdefault("national_averages", {})["gas_rate"] = round(
            sum(all_gas) / len(all_gas), 4
        )

    STATE_RATES.write_text(json.dumps(state_rates, indent=2))
    print(f"\nWrote {STATE_RATES.name}  (period: {data_period})")

    # Summary table
    print(f"\n{'State':<6} {'Residential':>12} {'Commercial':>12} {'Industrial':>12}")
    print("-" * 46)
    for state in sorted(ALL_STATES):
        r = results["residential"].get(state, "—")
        c = results["commercial"].get(state, "—")
        i = results["industrial"].get(state, "—")
        fmt = lambda v: f"${v:.4f}" if isinstance(v, float) else v
        print(f"{state:<6} {fmt(r):>12} {fmt(c):>12} {fmt(i):>12}")


if __name__ == "__main__":
    main()
