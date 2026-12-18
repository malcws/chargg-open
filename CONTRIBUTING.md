# Contributing to Chargg

Thanks for considering it — contributions of any size are welcome.

## Getting set up

Follow the Quick Start in [README.md](README.md). You don't need real
credentials for anything to run the core engine locally — `data/shared/`
ships with a real tariff library and incentive catalog, and you can create
your own `users_config.json` / `clients_config.json` following
`data/shared/clients_config.example.json`.

## Before opening a PR

- Keep changes focused — a bug fix shouldn't carry unrelated refactoring.
- There's no automated test suite yet (see README's Testing section for the
  manual check). If you're touching the pricing/IRR engine, run that check
  and mention what you verified in the PR description.
- If you add a new lookup function to the formula system (like a new climate
  variable), it needs to be added to both evaluation paths —
  `SolutionConfig._eval_*` (production) and `FormulaBuilder` (the admin
  formula-editor validator) — see the Formula System section in README.md.
- Don't commit anything under `data/shared/clients_config.json`,
  `data/shared/users_config.json`, or `data/energy_analysis.db` — these are
  gitignored for a reason; they hold real credentials/PII once the app is
  actually running.

## Reporting bugs

Open an issue with: what you expected, what happened instead, and the
utility/rate class/solution combination if it's pricing-related — that's
usually enough to reproduce.

## Security issues

Please don't open a public issue — see [SECURITY.md](SECURITY.md).

## License

By contributing, you agree your contributions are licensed under the
project's Apache 2.0 license (see [LICENSE](LICENSE)).
