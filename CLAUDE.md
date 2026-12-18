# SavingsEngine — CLAUDE.md

## What this project is

A multi-tenant SaaS platform for commercial energy savings analysis. It takes a facility's energy profile (utility, rate class, annual kWh, peak kW, gas usage), prices the baseline bill against a tariff library, and ranks a configured set of energy solutions (solar, storage, EV charging, heat pumps, etc.) by annual savings, payback, and IRR.

Users flow through: energy data entry → solution matching → optional Next Steps questions → quote request → quotes delivered to installers.

---

## Running locally

```bash
cd backend/app
uvicorn api_server:app --reload
```

`DATA_DIR` defaults to `../../data` (relative to `backend/app/`). The `.env` file at the project root can override it and other env vars.

`main.py` is legacy — do not use it. The live entrypoint is `api_server.py`.

---

## Project layout

```
backend/app/         FastAPI application (the backend)
  api_server.py      Main app — all routes live here
  savings_engine_cli.py  Core pricing + IRR engine
  formula_builder.py     Safe formula evaluator (AST-based)
  client_manager.py      Multi-tenant client loading + auth
  auth_middleware.py     FastAPI deps: get_current_client, verify_utility_access
  storage_config.py      Storage factory (SQLite or JSON)
  sqlite_storage.py / json_storage.py / storage_adapter.py
  installer_routes.py    Installer-specific endpoints
  config.py              DATA_DIR + ALLOWED_ORIGINS from env
  data_store.py          Low-level JSON r/w helpers

frontend/            Static HTML + vanilla JS (no build step)
  index.html         Landing / data entry
  match.html         Solution matching results
  admin-dashboard.html + *-admin.html  Admin panels
  auth-core.js       Auth helpers (API key storage, login flow)
  formula-builder.js Frontend formula editor
  nav.js             Shared nav

data/
  clients/<name>/    Per-client config: solutions_config.json,
                     solution-questions.json, quotes.json
  shared/            Cross-client: users_config.json, tariff_library.json,
                     utilities.json, state_rates.json, incentives_config.json,
                     installers.json, clients_config.json
  energy_analysis.db SQLite database for match/analysis records
```

---

## Storage

Two backends coexist:

| What | Backend | Location |
|---|---|---|
| Energy analysis / match records | **SQLite** | `data/energy_analysis.db` |
| Solutions config, tariffs, users, incentives, installers, quotes | **JSON files** | `data/clients/` + `data/shared/` |

`STORAGE_TYPE` env var (`sqlite` or `json`) controls the storage adapter for match records; defaults to `sqlite`. The JSON config files are always JSON regardless of this setting.

The JSON-vs-SQLite split works well now but may need revisiting as volume grows.

---

## Authentication

Two layers:

1. **User auth** (`main.py` routes `/api/login`, `/api/auth/verify`) — username/password → API key. Users live in `data/shared/users_config.json`. Passwords stored as `sha256:<hex>` or `plain:<pw>` (dev only).

2. **Client auth** (`auth_middleware.py`) — `X-API-Key` header identifies which tenant (client) is calling. Clients defined in `data/shared/clients_config.json`. Use `get_current_client` FastAPI dependency to gate endpoints; `get_current_client_optional` returns `dev_local` as fallback for local dev.

---

## Core engine (`savings_engine_cli.py`)

Key classes/functions:

- `SavingsEngine` — prices a `Facility` against a tariff, produces yearly cost breakdown bucketed into kWh / NCP kW / CP kW charges.
- `SolutionConfig` — evaluates a named solution from `solutions_config.json`, producing capacity, capex, opex, and savings percentages.
- `estimate_bill_savings()` — applies savings percentages to the cost buckets.
- `irr()` — robust bisection-based IRR (no numpy dependency).
- `simple_payback()` — capex / net_annual_benefit.

CP billing: uses 80% of peak kW as a PLC proxy — this is hardcoded in `SavingsEngine._cp_kw()`.

---

## Formula system (`formula_builder.py`)

Solutions config uses `"kind": "expr"` fields where capacity, capex, opex, and savings reductions are Python expressions evaluated at runtime.

**Available variables in expressions:**
`annual_kwh`, `peak_kw`, `capacity`, `peak_kw`, `annual_gas_therms`, `utility`, `rate_class`, `total_kwh_rate`, `total_ncp_rate`, `total_cp_rate`, `kwh_reduction`

**Available functions in expressions:**
`min`, `max`, `exp`, `HDD(utility)`, `SeasonalCOP(utility)`, `GasRate(utility)`, `ElectricRate(utility)`

`HDD`, `SeasonalCOP` look up `data/shared/utilities.json`. `GasRate`, `ElectricRate` look up `data/shared/state_rates.json`.

There are two evaluation paths:
- `SolutionConfig._eval_*` — uses `eval()` with restricted builtins (fast, used in production pricing)
- `FormulaBuilder` class — full AST validator (used for the admin formula editor UI to validate before saving)

When adding a new lookup function (like a new climate variable), add it to both paths.

---

## Multi-tenancy

Each client gets a directory under `data/clients/<client_id>/` containing their own `solutions_config.json`, `solution-questions.json`, and `quotes.json`. Shared data (tariffs, utilities, incentives) lives in `data/shared/`.

Client onboarding via `setup_new_client.py` — procedure not yet fully defined; a task list exists offline.

---

## AI bill parsing

`POST /api/parse-bill` in `api_server.py` accepts an uploaded image (PNG, PDF, etc.) of a utility bill and uses the Anthropic SDK to extract structured energy data fields (utility, rate class, kWh, peak kW, etc.) to pre-fill the data entry form in `match.html`.

---

## Deployment

Deployed on Render.com as the `chargg-api` service (Starter), configured in the Render dashboard. `render.yaml` mirrors those settings for reference only; do not apply it as a Blueprint (see the warning at its top).
- Build: `pip install -r backend/requirements.txt`
- Start: copies tracked files in `data/` onto the disk (`cp -r data/. "$DATA_DIR/"`), then `cd backend/app && uvicorn api_server:app --host 0.0.0.0 --port $PORT`
- Persistent disk: 1 GB mounted at `/data`; `DATA_DIR=/data`, `ALLOWED_ORIGINS=*`
- `tariff_library.json`, `incentives_config.json` and `utilities.json` are edited live in the admin UIs and exist only on the disk (gitignored on main). After every save, `github_backup.py` commits them to `backups/shared/` on the `data-backup` branch (requires `GITHUB_BACKUP_TOKEN`). Never move these files into tracked `data/`: the start command would overwrite live edits on each deploy.

---

## Testing

Tests are currently manual (no automated test suite). When verifying engine changes, test the golden path: submit a facility with a known utility/rate class, confirm the baseline bill price, and spot-check at least one solution's savings, payback, and IRR against a hand calculation.

---

## Key data schemas

**`solutions_config.json`** structure (per client):
```json
{
  "solutions": {
    "SolutionName": {
      "capacity": { "kind": "expr", "expr": "..." },
      "capacity_unit": "kW",
      "capex": { "kind": "expr|piecewise_rate_per_capacity|...", ... },
      "opex": { "kind": "per_capacity|percent_of_bill|expr|...", ... },
      "lifetime_years": 20,
      "savings": {
        "kwh_reduction": { "kind": "percent|expr", "value": 0 },
        "ncp_kw_reduction": { "kind": "percent|expr", "value": 0 },
        "cp_kw_reduction":  { "kind": "percent|expr", "value": 0 }
      }
    }
  }
}
```

**`tariff_library.json`** keyed by `(utility, rate_class)`. Components have `basis: "kWh" | "kW" | "fixed"` and `peak_method: "" | "NCP" | "CP" | "5CP"`.
