# Chargg

An open-source platform for commercial and residential energy-savings
analysis. Chargg takes a facility's energy profile (utility, rate class,
annual kWh, peak kW, gas usage), prices the baseline bill against a tariff
library, and ranks a configured set of energy solutions (solar, storage, EV
charging, heat pumps, and more) by annual savings, payback, and IRR —
applying whatever utility and government incentives the facility actually
qualifies for along the way.

Users flow through: energy data entry → solution matching → optional
follow-up questions → quote request → quotes delivered to installers.

This repository ships with a real, current tariff library and incentive
catalog — not placeholder data — so you can run a meaningful analysis out of
the box. It also includes a partner-facing API (`/v1/*`) for integrating the
engine into a third party's own site without exposing pricing formulas,
margins, or installer identity.

## Quick start

```bash
cd backend
pip install -r requirements.txt
cd app
uvicorn api_server:app --reload
```

Then open `frontend/index.html` in a browser (or serve the `frontend/`
directory with any static file server).

Copy `.env.example` to `.env` and fill in only what you need — most features
(AI bill parsing, email notifications, GitHub-backed data backups) are
optional and the app runs without them. `DATA_DIR` defaults to `./data`
relative to `backend/app/`.

## Project layout

```
backend/app/         FastAPI application (the backend)
  api_server.py       Main app — all routes live here
  savings_engine_cli.py  Core pricing + IRR engine
  formula_builder.py     Safe formula evaluator (AST-based)
  client_manager.py      Multi-tenant client loading + auth
  auth_middleware.py     FastAPI deps: get_current_client, verify_utility_access
  partner_api.py         /v1/* partner-facing API (opaque: no formulas, no margins)
  storage_config.py      Storage factory (SQLite or JSON)
  installer_routes.py    Installer-specific endpoints

frontend/             Static HTML + vanilla JS (no build step)
  index.html          Landing / data entry
  match.html          Solution matching results (business)
  resi-match.html / resi-results.html   Residential flow
  admin-dashboard.html + *-admin.html   Admin panels
  partner-starter/     Reference integration for partners using the /v1/* API

data/
  clients/<name>/     Per-client config: solutions_config.json,
                       solution-questions.json, quotes.json
  shared/              Cross-client: tariff_library.json, utilities.json,
                       state_rates.json, incentives_config.json
```

## Storage

Two backends coexist:

| What | Backend | Location |
|---|---|---|
| Energy analysis / match records | SQLite (default) or JSON | `data/energy_analysis.db` |
| Solutions config, tariffs, incentives, quotes | JSON files | `data/clients/` + `data/shared/` |

Set `STORAGE_TYPE=json` to use the JSON adapter for match records instead of
SQLite. The config files (tariffs, incentives, solutions, etc.) are always
JSON regardless of this setting.

## Authentication

Two layers:

1. **User auth** (`/api/login`, `/api/auth/verify`) — username/password →
   API key. Users live in `data/shared/users_config.json` (gitignored —
   you'll create your own on first run).
2. **Client auth** (`auth_middleware.py`) — `X-API-Key` header identifies
   which tenant is calling. Clients defined in `data/shared/clients_config.json`
   (also gitignored, same reason). See `data/shared/clients_config.example.json`
   for the expected shape.

Both files are intentionally excluded from this repo since they hold real
credentials once you're running — there's nothing to reconstruct them from
here.

## Core engine (`savings_engine_cli.py`)

- `SavingsEngine` — prices a `Facility` against a tariff, producing a yearly
  cost breakdown bucketed into kWh / NCP kW / CP kW charges.
- `SolutionConfig` — evaluates a named solution from `solutions_config.json`,
  producing capacity, capex, opex, and savings percentages.
- `irr()` — robust bisection-based IRR (no numpy dependency).

## Formula system (`formula_builder.py`)

Solutions config uses `"kind": "expr"` fields where capacity, capex, opex,
and savings reductions are Python expressions evaluated at runtime, through
an AST-based validator rather than a raw `eval()` of untrusted input.
Available variables: `annual_kwh`, `peak_kw`, `capacity`, `annual_gas_therms`,
`utility`, `rate_class`, `total_kwh_rate`, `total_ncp_rate`, `total_cp_rate`,
`kwh_reduction`. Available functions: `min`, `max`, `exp`, `HDD(utility)`,
`SeasonalCOP(utility)`, `GasRate(utility)`, `ElectricRate(utility)`.

## Partner API (`partner_api.py`)

`/v1/*` is a separate, deliberately opaque surface for integrating this
engine into a partner's own site: it returns named, valued line items only —
no formulas, no margins, no installer identity, ever. See
`frontend/partner-starter/` for a reference frontend (`resi-starter.html`)
and backend proxy (`example-backend-proxy.py`) that a partner can fork as
their own starting point.

## Multi-tenancy

Each client gets a directory under `data/clients/<client_id>/` containing
its own `solutions_config.json`, `solution-questions.json`, and
`quotes.json`. Shared reference data (tariffs, utilities, incentives) lives
in `data/shared/`.

## Testing

No automated test suite yet (contributions welcome — see CONTRIBUTING.md).
When verifying engine changes by hand: submit a facility with a known
utility/rate class, confirm the baseline bill price, and spot-check at least
one solution's savings, payback, and IRR against a hand calculation.

## License

Apache 2.0 — see [LICENSE](LICENSE).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Security issues: see
[SECURITY.md](SECURITY.md) rather than opening a public issue.
