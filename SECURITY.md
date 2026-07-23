# Security Policy

financier handles exchange API keys and, when explicitly enabled, sends real
orders to a real exchange. Security reports are taken seriously.

## Reporting a vulnerability

Please do **not** open a public issue for security problems.

- Email: **alexeymozolevsky@gmail.com** (subject: `SECURITY: financier`)
- Or use GitHub's private vulnerability reporting ("Report a vulnerability" on
  the repository's Security tab), if enabled.

Include a description of the issue, reproduction steps and the potential
impact. You should receive an acknowledgement within 7 days. Please allow a
reasonable disclosure window before publishing details.

## Supported versions

Only the latest state of the `main` branch is supported. There are no
maintained release branches.

## Scope — what counts as a vulnerability here

Reports of particular interest:

- Leakage of secrets (`BROKER_API_KEY`, `BROKER_API_SECRET`, `LLM_API_KEY`)
  into logs, error messages, the database, the WebSocket stream or the UI.
- Any path that lets the `PAPER` or `BACKTEST` environment reach the real
  exchange, or that weakens the environment isolation.
- Bypasses of the safety flags: `BFF_ALLOW_COMMANDS` (kill-switch/flatten
  commands from the terminal) and `BFF_ENABLE_REAL_FLATTEN` (real close-all).
- Authentication/authorization weaknesses in the BFF REST or WebSocket API
  that would matter in a network-exposed deployment.
- Injection issues (SQL, Redis Lua, command injection) in the engine, BFF or
  import pipeline.

## Deployment expectations (defense in depth)

The stack is designed to run **locally**:

- Redis (6379) and PostgreSQL (5432) are bound to `127.0.0.1` only.
- The default environment is `PAPER`; `LIVE` is a deliberate opt-in.
- `BFF_ALLOW_COMMANDS` should be disabled — or an auth layer placed in
  front of the BFF — before any public or `LIVE` deployment.
- Secrets live only in `.env` (never committed; see `.env.example`).

If you deploy the stack beyond localhost, you are responsible for adding
transport security and authentication in front of it.
