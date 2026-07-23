# Contributing to financier

Thank you for your interest in the project. financier is a research prototype;
contributions that improve correctness, test coverage, documentation or research
methodology are all welcome.

## Before you start

- For anything non-trivial, please open an issue first and describe what you
  want to change and why. This avoids wasted work on changes that conflict with
  the project's research direction (see [docs/RESEARCH.md](docs/RESEARCH.md)).
- Security problems must NOT be reported via public issues — see
  [SECURITY.md](SECURITY.md).

## Development setup

Requirements: Docker with the Compose plugin, Python 3.12 for local tooling.

```bash
git clone <this-repo>
cd financier-public
cp .env.example .env          # defaults run the safe PAPER environment
docker compose up -d --build
docker compose exec engine python -m app.setup_db
```

Install the git hooks once:

```bash
pip install pre-commit
pre-commit install
```

The hooks run `ruff` (with autofix) plus basic hygiene checks
(YAML/TOML validity, merge conflicts, large files, private keys).
`mypy` and `pytest` need the full application dependencies and run in CI.

## Running the tests

The engine suite runs against a **real Redis** (isolated `db=15`) to keep the
Lua/OCC semantics faithful:

```bash
cd engine
pip install -r requirements-dev.txt
pytest tests -q               # requires a local Redis on 6379
```

CI (`.github/workflows/ci.yml`) runs `ruff`, `mypy` and `pytest` on every push
and pull request. A green CI run is required for merge.

## Project conventions

- **Money math is `Decimal`, never `float`.** This is a hard rule across the
  engine.
- **Environment isolation is sacred.** Nothing may blur the boundaries between
  `PAPER`, `LIVE` and `BACKTEST`; the backtest must stay deterministic and must
  keep reusing the real core logic via direct calls.
- **Safety flags stay opt-in.** `LIVE` mode, `BFF_ALLOW_COMMANDS` and
  `BFF_ENABLE_REAL_FLATTEN` must never become enabled by default.
- Every `engine/app/` subpackage has its own README — update it when you change
  the behavior it describes.
- Frontend is vanilla JS with no build step; keep it that way.
- New behavior needs tests; bug fixes need a regression test.

## Pull requests

1. Fork, create a topic branch from `main`.
2. Keep the diff focused: one logical change per PR.
3. Make sure `pre-commit run --all-files` and the test suite pass.
4. Describe **what** changed and **why**; for strategy-affecting changes,
   include backtest evidence (period, preset, metrics) as described in
   [docs/RESEARCH.md](docs/RESEARCH.md).
5. Documentation and comment changes are held to the same review bar as code.

## License

By contributing you agree that your contributions are licensed under the
[MIT License](LICENSE) that covers the project.
