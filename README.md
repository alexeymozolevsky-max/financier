English | [Русский](README.ru.md) | [עברית](README.he.md)

# financier

**financier** is a research-grade crypto algorithmic trading system: an event-driven engine that fuses order-book microstructure, volume profile, derivatives data and LLM-based news sentiment into a single consensus score, sizes positions through a strict risk engine, and executes them in one of three fully isolated environments — paper trading, live, or deterministic backtest. A web terminal visualizes everything in real time. The entire stack runs locally from a single `docker-compose.yml`.

## What the system does

- **Order-book microstructure radar** — real-time analysis of the trade stream and order book: cumulative volume delta (CVD), order-flow imbalance (OFI) and long-lived limit-order walls, producing a normalized `S_micro` score. Hot state is snapshotted to Redis and survives worker restarts.
- **Volume profile** — aggregates the trade stream into horizontal volume profiles and computes institutional metrics: VWAP, VPOC, VAH/VAL, producing the `S_vol` score. All math in `Decimal`.
- **Derivatives cluster** — funding-rate analysis with selectable modes (off / binary / symmetric Z-score), producing the `S_deriv` score.
- **LLM news sentiment (`S_ai`)** — the news pipeline turns raw headlines into strictly typed sentiment via the `instructor` library (Tool Calling — no regex parsing of model output), works with any OpenAI-compatible endpoint (including local vLLM), and generates text embeddings. A pgvector HNSW index powers the **Time Machine**: semantic search for similar past market events with aggregated winrate statistics.
- **QCS consensus ("traffic light")** — the Data Fusion Hub combines cluster scores into a weighted Quantum Consensus Score (QCS) and gates it into a LONG/SHORT/NEUTRAL state with optional hysteresis. It never trades by itself — it only maintains context for the risk engine.
- **Risk & Position Engine** — event-driven execution loop: fixed-fractional position sizing from the stop distance (risk budget = % of capital), tranche entries, pyramiding, cooldown, Fat Finger protection, cross-instrument portfolio exposure caps and a global kill switch. Position state lives in Redis with OCC (optimistic concurrency control) via Lua scripts.
- **Three isolated environments** — `PAPER` (default; embedded broker simulator with its own matching engine), `LIVE` (real Binance gateway — deliberate opt-in), `BACKTEST` (separate Redis db, real orders impossible).
- **Deterministic backtest** — replays tick history from TimescaleDB through the *real* core logic via direct method calls (no pub/sub, no timers), with matching-realism knobs (slippage, maker/taker fees, fill latency, partial fills). Reports Sharpe, Sortino, max drawdown, winrate, profit factor, expectancy and the equity curve as JSON.
- **Runtime strategy config** — every strategy lever (CVD sign, exits, pyramiding, funding mode, QCS weights and threshold, microstructure thresholds) lives in a single schema-driven Pydantic model, editable from the UI without a restart. Ships with the `phaseA` (default) and `legacy` (baseline) presets.
- **Web terminal** — seven tabs: Terminal, Positions, History, Account, Import, Backtest, Settings. Live updates over WebSocket; kill-switch / flatten commands are feature-gated. Vanilla JS, no build step.
- **Resilience** — every long-lived stream and flusher runs under a task supervisor with backoff restarts and health tracking.

## Data flow

```mermaid
flowchart LR
    BIN["Binance<br/>ticks · order book · funding"] --> MICRO["OrderFlowAnalyzer<br/>CVD · OFI · walls → S_micro"]
    BIN --> PROF["VolumeProfiler<br/>VWAP · VPOC · VAH/VAL → S_vol"]
    BIN --> DERIV["Funding analysis<br/>→ S_deriv"]
    NEWS["News feeds"] --> SAI["LLM sentiment<br/>→ S_ai"]

    MICRO --> BUS[("Redis<br/>pub/sub · hot state")]
    PROF --> BUS
    DERIV --> BUS
    SAI --> BUS

    BUS --> HUB["DataFusionHub<br/>QCS consensus"]
    HUB --> BUS
    BUS --> RISK["RiskEngine<br/>sizing · stops · kill switch"]
    RISK --> ROUTER["OrderRouter"]
    ROUTER --> EXEC["Execution adapter<br/>PAPER simulator / LIVE Binance"]

    BUS --> FLUSH["DB flushers"]
    FLUSH --> TSDB[("TimescaleDB<br/>+ pgvector")]

    BUS --> BFF["BFF<br/>FastAPI :8080"]
    TSDB --> BFF
    BFF --> FE["Web terminal<br/>:8090"]
```

## Monorepo layout

```
financier-public/
├── docker-compose.yml        # full stack: redis, postgres, engine, bff, frontend
├── .env.example              # environment template (copy to .env)
├── .github/workflows/ci.yml  # lint + types + tests
├── engine/                   # trading core — Python 3.12 / FastAPI
│   ├── app/
│   │   ├── adapters/         # Binance (data + LIVE execution), paper broker simulator
│   │   ├── core/             # fusion hub (QCS), risk engine, order router, backtest engine
│   │   ├── services/         # microstructure, volume profiler, news scraper, LLM parser
│   │   ├── workers/          # DB flushers, position monitor, ATR, audit logger
│   │   ├── db/               # SQLAlchemy models, repository
│   │   ├── schemas/          # Pydantic contracts (market / trading / AI)
│   │   ├── scripts/          # backtest CLI, historical importer, embeddings generator
│   │   └── setup_db.py       # idempotent database bootstrap
│   └── tests/                # pytest suite (runs against a real Redis)
├── ui/
│   ├── bff/                  # FastAPI gateway: REST + WebSocket between engine state and frontend
│   └── frontend/             # vanilla JS web terminal, served by nginx
└── docs/                     # architecture deep dive + research notes
```

## Documentation

| Document | Contents |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Deep dive: data flow, signal clusters, environment isolation, storage layers, Redis keyspace, resilience |
| [docs/RESEARCH.md](docs/RESEARCH.md) | Research state: methodology, diagnosis, the `phaseA` fixes, honest negative results, reproducibility |
| [engine/README.md](engine/README.md) | Engine architecture, conventions and the map of `app/` (every subfolder has its own README) |
| [ui/README.md](ui/README.md) | UI stack overview: BFF gateway + web terminal |
| [ui/CONTRACT.md](ui/CONTRACT.md) | The REST/WS contract between the BFF and the frontend |
| [ui/frontend/DESIGN.md](ui/frontend/DESIGN.md) | Web-terminal design system |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to contribute: setup, conventions, PR checklist |
| [SECURITY.md](SECURITY.md) | Security policy and private vulnerability reporting |

## Quickstart

Requirements: Docker with the Compose plugin.

```bash
git clone <this-repo>
cd financier-public

# 1. Configure the environment (defaults run PAPER)
cp .env.example .env

# 2. Build and start the stack: redis, postgres, engine, bff, frontend
docker compose up -d --build

# 3. Initialize the database schema (idempotent — safe to re-run)
docker compose exec engine python -m app.setup_db
```

After startup:

| Service | URL | Purpose |
|---|---|---|
| engine | http://localhost:8000/health | trading core API / health |
| bff | http://localhost:8080 | REST + WebSocket gateway |
| frontend | http://localhost:8090 | web terminal |

Redis (6379) and PostgreSQL (5432) are bound to `127.0.0.1` only.

To run a backtest, first load tick history (the **Import** tab of the terminal, or `app/scripts/historical_importer.py`), then:

```bash
docker compose exec engine python -m app.scripts.run_backtest \
    --ticker BTCUSDT --from 2024-01 --to 2024-03 --capital 10000
```

## Configuration

All settings come from environment variables — see [.env.example](.env.example) for the full annotated list. Key ones:

| Variable | Meaning |
|---|---|
| `ENVIRONMENT` | Environment isolation: `PAPER` (default) / `LIVE` (real orders!) / `BACKTEST` |
| `DATABASE_URL`, `REDIS_URL` | Storage connections as seen from inside the Docker network |
| `BROKER_BASE_URL`, `BROKER_API_KEY`, `BROKER_API_SECRET` | Exchange access |
| `LLM_API_KEY`, `LLM_BASE_URL` | Any OpenAI-compatible endpoint for the `S_ai` news-sentiment signal (empty base URL → api.openai.com) |
| `MAX_CAPITAL_RISK_PCT` | Risk budget per trade, % of capital (fixed-fractional sizing) |
| `MAX_POSITION_SIZE_PCT` | Fat Finger cap: max position value, % of capital |
| `ATR_MULTIPLIER` | Stop distance in ATR units |
| `BFF_ALLOW_COMMANDS` | Accept kill-switch / flatten commands from the web terminal (disable or put auth in front before any public/LIVE deployment) |
| `BFF_ENABLE_REAL_FLATTEN` | Real close-all sits behind this flag and must be enabled deliberately |

The instrument registry (`INSTRUMENTS` in `docker-compose.yml`) is a JSON array of per-ticker configs — the engine trades multiple instruments in PAPER out of the box.

## Tests & CI

The engine test suite (21 modules) covers microstructure, the volume profiler, the fusion hub, risk sizing and guards, position lifecycle / PnL, order-router fills, backtest matching and an end-to-end backtest. Tests run against a **real Redis** on an isolated `db=15` for faithful Lua/OCC semantics.

```bash
cd engine
pip install -r requirements-dev.txt
pytest tests -q          # requires a local Redis on 6379
```

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs `ruff` (lint), `mypy` (types) and `pytest` on every push and pull request.

## Project status

This is an honest research prototype, not a money printer:

- The infrastructure works end-to-end: the PAPER environment trades against live market data, the backtest is deterministic and reuses the real core logic.
- **The strategy is not yet profitable out-of-sample.** Backtest results on in-sample data do not transfer; work on signal quality and cost-awareness is ongoing. See [docs/RESEARCH.md](docs/RESEARCH.md) for the current research state, methodology and known negative results.
- The `legacy` preset intentionally preserves the earlier loss-making behavior as a reproducible baseline for comparison against `phaseA`.

## Disclaimer

This project is for **educational and research purposes only**. Nothing here is financial advice. Cryptocurrency trading carries a substantial risk of loss — automated trading can amplify it. The `LIVE` environment sends real orders to a real exchange; if you enable it, you do so entirely at your own risk. The authors accept no liability for any losses.

## Attribution

All code comments and all documentation in this repository (README files, `docs/`) were generated by the Claude AI assistant (Anthropic) from the codebase.

## License

[MIT](LICENSE) © 2026 Alexey Mozolevsky
