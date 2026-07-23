<!-- Thanks for contributing! Please see CONTRIBUTING.md first. -->

## What

<!-- What does this PR change? One logical change per PR, please. -->

## Why

<!-- Motivation / linked issue. Use "Fixes #NNN" where applicable. -->

## How it was verified

- [ ] `pre-commit run --all-files` passes (ruff + hygiene hooks)
- [ ] `pytest tests -q` passes locally (real Redis on 6379, isolated db=15)
- [ ] New behavior is covered by tests / bug fix has a regression test
- [ ] Affected READMEs / docs are updated

## Safety checklist (trading system)

- [ ] Money math stays in `Decimal` (no `float`)
- [ ] `PAPER` / `LIVE` / `BACKTEST` isolation is not weakened
- [ ] No safety flag (`LIVE`, `BFF_ALLOW_COMMANDS`, `BFF_ENABLE_REAL_FLATTEN`) becomes enabled by default
- [ ] No secrets in code, logs or fixtures

## Backtest evidence (only for strategy-affecting changes)

<!-- Period, preset (phaseA/legacy), key metrics before/after — see docs/RESEARCH.md. -->
