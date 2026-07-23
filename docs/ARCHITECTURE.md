# Architecture — Quantum Hybrid Trading System

> Event-driven hybrid crypto-trading engine: order-book microstructure ("fast eyes") fused with
> macro and AI context ("slow eyes") into a single consensus score — QCS — with fixed-fractional
> risk management, a paper-trading simulator, a deterministic backtester and a web terminal.

**Краткое резюме.** Событийная гибридная система алготрейдинга по крипте (Binance, спот/фьючерсы).
Четыре кластера сигналов — микроструктура стакана, объёмный профиль, деривативы и LLM-сентимент
новостей — сводятся в единый консенсус-скор **QCS**; RiskEngine сайзит позиции fixed-fractional
от дистанции стопа (риск-бюджет = % капитала), OrderRouter исполняет ордера через Circuit Breaker,
PositionMonitor ведёт стопы.
Три жёстко изолированных контура: PAPER (симулятор, дефолт), LIVE (боевой Binance), BACKTEST
(детерминированный реплей). Хранилища: TimescaleDB + pgvector (холодные данные) и Redis
(шина Pub/Sub + горячий стейт). Все рычаги стратегии меняются из UI без рестарта.

<div dir="rtl">

**תקציר.** מערכת מסחר אלגוריתמי היברידית מונחית-אירועים בקריפטו (Binance, ספוט/חוזים).
ארבעה אשכולות אותות — מיקרו-מבנה של ספר הפקודות, פרופיל נפח, נגזרים וסנטימנט חדשות מבוסס LLM —
מתמזגים לציון קונצנזוס אחד (**QCS**); מנוע הסיכונים קובע גודל פוזיציה בשיטת fixed-fractional
לפי מרחק הסטופ (תקציב סיכון = אחוז מההון), נתב הפקודות מבצע דרך Circuit Breaker, ומוניטור הפוזיציות מנהל את הסטופים.
שלוש סביבות מבודדות: PAPER (סימולטור, ברירת מחדל), LIVE (מסחר אמיתי), BACKTEST (שחזור דטרמיניסטי).
אחסון: TimescaleDB + pgvector לנתונים קרים ו-Redis כאפיק הודעות ומצב חם.
כל מנופי האסטרטגיה ניתנים לשינוי מה-UI ללא הפעלה מחדש.

</div>

---

## 1. System overview

The system is a single-process asyncio application (FastAPI + uvicorn/uvloop, one worker) whose
components communicate **only** through Redis — Pub/Sub channels for events and key/value/hash state
for hot data. No component calls another over REST; nothing blocks the event loop.

| Layer | Technology |
|---|---|
| Runtime | Python 3.12 (Docker), FastAPI + uvicorn with uvloop, single worker, pure asyncio |
| Cold storage | PostgreSQL 16 — `timescale/timescaledb-ha:pg16` (TimescaleDB hypertables + pgvector HNSW) |
| Hot state / bus | Redis 7 — Pub/Sub message bus + in-memory state, caches, OCC |
| DB access | Two-layer: SQLAlchemy 2.0 async (slow path) + raw asyncpg with COPY (hot path) |
| AI context | OpenAI-compatible LLM via `instructor` (structured output) — news sentiment → `S_ai` |
| Orchestration | docker-compose: `redis`, `postgres`, `engine`, `bff`, `frontend` |

Repository layout:

- [`engine/`](../engine/) — the trading engine (`app/core`, `app/adapters`, `app/services`,
  `app/workers`, `app/db`, `app/schemas`, `app/scripts`) plus its test suite.
- [`ui/`](../ui/) — the web terminal: a FastAPI BFF gateway and a vanilla-JS frontend
  (see [ui/README.md](../ui/README.md)).
- [`docker-compose.yml`](../docker-compose.yml) — the full five-service stack.

## 2. Data flow

```mermaid
flowchart TB
    subgraph EX["Binance — always Mainnet for market data"]
        WS["Public WS: depth20@100ms / aggTrade / markPrice / open interest"]
        PRIV["Private execution stream (LIVE only)"]
    end

    WS --> BA["BinanceAdapter (data adapter)"]

    BA -- "ticks + order book" --> OFA["OrderFlowAnalyzer<br/>CVD / OFI / walls → S_micro"]
    BA -- "ticks" --> VP["VolumeProfilerWorker<br/>VWAP / VPOC / VAH / VAL → S_vol"]
    BA -- "funding / OI" --> DER["Funding consumer<br/>compute_funding_s_deriv → S_deriv"]
    NEWS["NewsScraper → AIContextEngine (LLM)<br/>news sentiment → S_ai"]

    OFA -- "market_data:anomalies" --> HUB
    VP -- "market_data:macro_state" --> HUB
    DER -- "market_data:macro_state" --> HUB
    NEWS -- "ai_context:signals" --> HUB

    HUB["DataFusionHub — consensus core<br/>QCS = Σ(Si·Wi) / Σ(active Wi)<br/>gate abs(QCS) ≥ threshold → LONG / SHORT / NEUTRAL"]
    HUB -- "state:consensus:TICKER" --> RE

    RE["RiskEngine<br/>consensus gate → fixed-fractional sizing → tranches"]
    RE -- "trading:orders" --> OR["OrderRouter<br/>circuit breaker · hard stop · fill accounting"]

    OR --> EA["Execution adapter<br/>LIVE: Binance gateway / PAPER + BACKTEST: PaperBrokerAdapter"]
    EA -- "trading:executions" --> OR
    PRIV -- "trading:executions (LIVE)" --> OR
    OR -- "OCC merge → state:position:TICKER" --> RS[("Redis hot state")]

    BA -- "market_data:ticks" --> PM["PositionMonitor<br/>virtual stop / take-profit / trailing"]
    PM -- "trading:orders" --> OR
```

Key properties of the flow:

- The **data adapter is always live Binance Mainnet**, even in PAPER — quotes are real; only
  *execution* is swapped per environment ([`engine/app/main.py`](../engine/app/main.py)).
- `DataFusionHub` **never emits orders** — it only maintains `state:consensus:{TICKER}` in Redis.
  The RiskEngine is triggered by micro-anomaly events and *reads* the consensus as a gate.
- The PositionMonitor reacts to every tick without polling: virtual stop-loss, optional
  R/R take-profit and an ATR trailing stop (symmetric or asymmetric winner/loser modes).

## 3. Signal clusters and the QCS

Computed in [`engine/app/core/fusion_hub.py`](../engine/app/core/fusion_hub.py). Each cluster
produces a normalized score in `[-1.0, +1.0]`:

| Cluster | Source | What it measures | Default weight |
|---|---|---|---|
| `S_micro` | [`services/microstructure.py`](../engine/app/services/microstructure.py) | CVD, order-flow imbalance (OFI), long-lived limit-order walls | **0.25** |
| `S_vol` | [`services/volume_profiler.py`](../engine/app/services/volume_profiler.py) | Horizontal volume profile: VWAP, VPOC, VAH/VAL | **0.35** |
| `S_deriv` | [`core/derivatives.py`](../engine/app/core/derivatives.py) | Funding rate (OFF / binary / symmetric Z-score modes) | **0.30** |
| `S_ai` | [`services/llm_parser.py`](../engine/app/services/llm_parser.py) + [`services/news_scraper.py`](../engine/app/services/news_scraper.py) | LLM-extracted news sentiment / fundamentals | **0.10** |

- `QCS = Σ(Sᵢ·Wᵢ) / Σ(Wᵢ over active clusters)` — the weight sum is **normalized over active
  (non-zero) clusters only**, so a missing feed does not dilute the score.
- Activation threshold `qcs_threshold = 0.65` (default), with optional hysteresis: entering a
  direction requires `|QCS| ≥ threshold`, leaving it requires falling below
  `threshold − hysteresis` (anti-whipsaw). Gate output: **LONG / SHORT / NEUTRAL** ("traffic light").
- Cluster snapshots are cached under `hub:{prefix}:{TICKER}` with a millisecond TTL (`PEXPIRE`,
  `tolerance_ms`, default 1500 ms) — the joint validity window of the clusters.
- Each `Sᵢ` is clipped to `[-1, 1]` before fusion (fail-safe for normalization and sizing).
- Weights, threshold, hysteresis, clip and window are **runtime-configurable** (section 8) —
  UI edits apply without a restart.

## 4. Execution environments: PAPER / LIVE / BACKTEST

`ENVIRONMENT ∈ {LIVE, PAPER, BACKTEST}` is validated twice: as a `Literal` in
[`engine/app/config.py`](../engine/app/config.py) and again with a **fail-fast `sys.exit(1)`**
at startup in [`engine/app/main.py`](../engine/app/main.py) — an invalid environment blocks
launch to protect capital.

| | PAPER (default) | LIVE | BACKTEST |
|---|---|---|---|
| Market data | Binance Mainnet WS | Binance Mainnet WS | History from `market_data.ticks` |
| Execution | `PaperBrokerAdapter` — built-in matching engine | Binance signed REST gateway | `BacktestEngine` matching (same cost model) |
| Executions feed | Simulator publishes to Redis | Private user-data stream | Direct in-loop routing |
| Redis | db 0 | db 0 | isolated db (`BACKTEST_REDIS_DB`, default 14; tests use db 15) |
| Time | real UTC | real UTC | virtual clock of replayed ticks ([`core/clock.py`](../engine/app/core/clock.py)) |

The paper simulator ([`adapters/paper_adapter.py`](../engine/app/adapters/paper_adapter.py)) fills
MARKET orders at the latest cached price and rests STOP/LIMIT orders in an internal book matched
against the live tick stream, with the **same slippage/fee model as the backtest**
(`BACKTEST_*` settings) — paper, backtest and live share one pricing path.

The backtester ([`core/backtest_engine.py`](../engine/app/core/backtest_engine.py),
CLI [`scripts/run_backtest.py`](../engine/app/scripts/run_backtest.py)) is built on *faithful
reuse*: it drives the real core logic (microstructure, volume profile, QCS gate, sizing, fills,
trailing) through direct method calls in one deterministic async loop — no pub/sub, no timers —
and reports which clusters were active for the replayed data depth. `run_backtest` forces
`ENVIRONMENT=BACKTEST` before importing the config, so a backtest can never touch live state.

## 5. Storage: two-layer database access

[`engine/app/db/connection.py`](../engine/app/db/connection.py) deliberately exposes two paths:

1. **SQLAlchemy 2.0 async** (`engine`, `AsyncSessionLocal`) — the *slow path*: configuration
   reads, AI-context validation, OCC trading-account/position updates.
2. **Raw asyncpg pool** (`get_raw_pool` / `reset_raw_pool`) — the *hot path*: worker batch inserts
   of ticks and order-book snapshots via the native PostgreSQL **COPY** protocol, bypassing ORM
   overhead entirely (strict **"No ORM for Data Streams"** rule — see
   [`db/repository.py`](../engine/app/db/repository.py), `bulk_save_ticks`).

The raw pool is self-healing: asyncpg reconnects individual connections on its own, and the pool
object is recreated automatically if it degrades (`reset_raw_pool`).

## 6. Database schema

Four PostgreSQL schemas (namespaces), created idempotently by
[`engine/app/setup_db.py`](../engine/app/setup_db.py); canonical ORM models live in
[`engine/app/db/models.py`](../engine/app/db/models.py).

| Schema | Tables | Notes |
|---|---|---|
| `market_data` | `ticks`, `order_book_snapshots`, `order_book_raw`, `micro_anomalies`, `import_checkpoints` | `ticks` and `order_book_snapshots` are **TimescaleDB hypertables**; hot tables store prices/volumes as `BIGINT = value × 10^8` (Integer Scaling); `import_checkpoints` makes history imports resumable |
| `ai_context` | `market_events`, `event_embeddings`, `global_kill_switch_state`, `asset_permissions` | `event_embeddings.embedding` is `vector(4096)`; similarity search uses a **pgvector HNSW index** (cosine `<=>`); the kill-switch row is a singleton (`CHECK id = 1`) |
| `trading` | `broker_account_state`, `trade_intents`, `positions`, `orders` | `broker_account_state` and `positions` use **OCC** via `version_id`; `orders` carries broker refs, tranche tier, fill accounting |
| `telemetry` | `system_metrics`, `margin_audit` | `margin_audit` is a hypertable fed by the write-behind telemetry flusher |

The Time Machine ([`services/time_machine.py`](../engine/app/services/time_machine.py)) performs
semantic search over past market events via the HNSW index and aggregates their historical
winrate; [`scripts/embeddings_generator.py`](../engine/app/scripts/embeddings_generator.py)
builds the vector store (`ai_context.historical_patterns`, `USING hnsw ... vector_cosine_ops`).

## 7. Redis: channels and keys

Single manager: [`engine/app/core/redis_bus.py`](../engine/app/core/redis_bus.py) (global
singleton `redis_bus`). Names follow a strict `namespace:topic` convention.

### 7.1 Pub/Sub channels

| Channel | Payload | Publishers | Subscribers |
|---|---|---|---|
| `market_data:ticks` | `NormalisedTick` | data streams (per ticker) | tick flusher, PositionMonitor, VolumeProfiler, paper matching engine, BFF |
| `market_data:orderbook` | `NormalisedOrderBook` | data streams | BFF (order-book widget) |
| `market_data:anomalies` | micro-anomaly event with `S_micro` score | OrderFlowAnalyzer | DataFusionHub, RiskEngine, BFF |
| `market_data:macro_state` | macro snapshot (`s_vol`, `s_deriv`, VWAP/VPOC/…) | VolumeProfiler; funding consumer | DataFusionHub, BFF |
| `market_data:funding` | `FundingEvent` | macro streams | BFF |
| `market_data:open_interest` | `OpenInterestEvent` | macro streams | BFF |
| `ai_context:signals` | LLM sentiment payload (`S_ai`) | NewsScraperWorker | DataFusionHub, BFF |
| `trading:intents` | `TradeIntent` | reserved helper (`publish_trade_intent`) | BFF (event feed) |
| `trading:orders` | `Order` JSON | RiskEngine, PositionMonitor | OrderRouter |
| `trading:executions` | `ExecutionReport` | PaperBrokerAdapter (PAPER) / private Binance stream (LIVE) | OrderRouter, BFF |
| `trading:order_updates` | order status transitions | OrderRouter | monitoring consumers |
| `telemetry:margin_audits` | margin snapshot | AccountBalanceSyncer | telemetry flusher |
| `telemetry:audit_log` | `{tag, message, raw_math}` decision trail | all components via `publish_audit`; BFF commands | AuditLoggerWorker, BFF |
| `telemetry:alerts` | supervised-task death/exhaustion alerts | TaskSupervisor | ops/monitoring consumers |
| `config:updated` | config-invalidation ping | BFF (on strategy-config edit) | `strategy_config.run_refresher` (hot reload) |

### 7.2 State and cache keys

| Key | Type | Purpose |
|---|---|---|
| `state:position:{TICKER}` | hash | Hot open-position state; field `version` is the OCC counter, mutated only via an atomic Lua merge |
| `state:macro:{TICKER}` | hash | Macro metrics — two writers (profiler: `vwap, vpoc, vah, val, twap_dev, s_vol`; funding consumer: `funding_rate, s_deriv`) |
| `state:consensus:{TICKER}` | JSON string | QCS, per-cluster scores, gated direction |
| `state:price:{TICKER}` | string | Last trade price (plain Decimal string, **not** scaled) |
| `state:microstructure:{TICKER}` | JSON string (TTL 30 min) | CVD / OFI / active walls snapshot (restart-safe) |
| `state:volume_profile:{TICKER}` | hash | Per-price-level accumulated volume (batched `HINCRBYFLOAT`) |
| `state:volume_totals:{TICKER}` | hash | Profiler totals used to restore state after a restart |
| `state:global_kill_switch` | string `"0"/"1"` | Global emergency stop, read by RiskEngine and OrderRouter |
| `state:account:free_margin` | string | Hot free-margin value for sizing |
| `config:strategy` | JSON | Runtime strategy config (source: engine bootstrap + BFF edits) |
| `config:strategy:schema` | JSON | Self-describing config schema for UI/BFF |
| `config:strategy:presets` | JSON | Presets `phaseA` (defaults) and `legacy` |
| `hub:anomaly:{TICKER}`, `hub:ai:{TICKER}` | string (PEXPIRE `tolerance_ms`) | Fusion-hub cluster caches inside the alignment window |
| `cache:instrument:{TICKER}:lot_size\|tick_size` | string | Exchange specification hot cache (warmup + daily sync) |
| `cache:atr:{TICKER}` | string | ATR value refreshed every 10 s by ATRWorker |
| `cache:candle:{TICKER}:{tf}` | capped list | Hot candle cache for ATR computation |
| `cache:recent_prices:{TICKER}` | capped list (240) | Ring buffer for realized-volatility fallback stops |
| `cache:funding_hist:{TICKER}` | capped list | Funding-rate buffer for the symmetric `S_deriv` Z-score |
| `dedup:exec:{order_id}:{exec_id}` | string, `SET NX`, TTL 24 h | Execution-report deduplication (exactly-once fill accounting) |
| `deadletter:{stream}` | capped list | Parked batches while Postgres is down (streams: `ticks`, `telemetry`); drained on recovery |
| `cb:is_open` / `cb:opened_at` / `cb:failures` | strings | Circuit-breaker state machine (Lua-scripted) |
| `bff:import:{job_id}` | JSON string (TTL ~24 h) | Historical-import job progress (BFF) |

## 8. Runtime strategy configuration

[`engine/app/core/strategy_config.py`](../engine/app/core/strategy_config.py) collects **every
strategy lever** — signal sign modes (CVD momentum/contrarian/regime), QCS weights/threshold/
hysteresis/window, funding mode, risk & sizing, pyramiding, exit policy (counter-signal
HOLD/SCALE_OUT/CASHOUT, trailing modes, take-profit), cost-aware entry gates, entry order type,
and per-ticker microstructure thresholds — into one Pydantic model, `StrategyConfig`.

- Consumers read `strategy_config.current()` **on the hot path with no I/O** (in-memory cache).
- On startup, `bootstrap()` writes the **self-describing schema** (`config:strategy:schema`) and
  presets (`config:strategy:presets`) to Redis. The BFF validates edits generically against that
  schema, and the UI renders its settings form from it — adding a lever is one model field plus
  one `FIELD_META` entry.
- **Hot reload:** the BFF writes `config:strategy` and publishes `config:updated`; the engine's
  supervised `run_refresher()` re-reads and swaps the in-memory config — no restart.
- **Presets:** `phaseA` = the model defaults; `legacy` = a small override set reproducing the
  previous behavior for baseline backtest comparison. Backtests bypass pub/sub and install a
  config directly via `strategy_config.set()` for bitwise determinism (CLI `--config/--preset`).

## 9. Engineering conventions

- **Integer Scaling.** Hot-path tables store prices/volumes as `BIGINT = value × 10^8`
  (`*_scaled` columns). No `NUMERIC` on the hot path.
- **No ORM for data streams.** Market data is written only in batches through raw asyncpg COPY
  (`bulk_save_ticks`) — never `session.add(...)` per row.
- **Hard environment isolation.** Invalid `ENVIRONMENT` → `sys.exit(1)` at startup.
- **OCC everywhere.** `trading.positions` and `trading.broker_account_state` use `version_id`
  (optimistic locking); the Redis position hash carries a `version` counter mutated by an atomic
  Lua compare-and-set merge. In-process writers additionally share a per-ticker asyncio lock
  ([`core/locks.py`](../engine/app/core/locks.py)).
- **Idempotency.** Every `Order` carries a UUID `idempotency_key` (the broker client-order id,
  used for submission and cancel); execution reports are deduplicated by
  `(order_id, exec_id)` via `SET NX`.
- **Never block the event loop.** No synchronous REST between components — only Redis Pub/Sub and hot
  caches (ATR, instrument specs, balance are cache reads).
- **Decimal everywhere** in financial math; floats never touch money
  (pure-math modules: [`core/pnl.py`](../engine/app/core/pnl.py),
  [`core/volatility.py`](../engine/app/core/volatility.py),
  [`core/metrics.py`](../engine/app/core/metrics.py)).

## 10. Resilience

The engine assumes its dependencies *will* fail and is built to degrade and recover:

- **TaskSupervisor** ([`core/supervisor.py`](../engine/app/core/supervisor.py)) — every long-lived
  stream/flusher runs under a named coroutine factory; on abnormal death it logs, publishes an
  alert to `telemetry:alerts` and restarts with exponential backoff (a long-stable task resets its
  backoff). Task health is exposed at `GET /health` → `background_tasks`.
- **Resilient subscribe** (`redis_bus.subscribe`) — a dropped Redis connection re-subscribes with
  backoff instead of silently killing every consumer; the command client adds health-check pings,
  TCP keepalive and automatic retry of transient errors.
- **Dead-letter buffers** — when Postgres is down, tick/telemetry flushers park batches in
  `deadletter:{stream}` (capped, FIFO, loud when trimming) and back-fill them once the DB recovers;
  the final batch is preserved the same way on graceful shutdown.
- **Circuit Breaker** ([`core/order_router.py`](../engine/app/core/order_router.py)) — a
  race-free state machine in atomic Redis Lua scripts (check / fail / success) with half-open
  probing after a recovery window, plus a broker-side catastrophic hard stop that is replaced
  atomically, new order first.
- **Exponential backoff with jitter** ([`core/backoff.py`](../engine/app/core/backoff.py)) — one
  pure function feeds all reconnect loops (Redis, Binance WS, supervisor restarts); jitter breaks
  reconnect thundering herds.
- **Self-healing DB pool** — the raw asyncpg pool is recreated automatically when the pool object
  degrades (`get_raw_pool` / `reset_raw_pool`).
- **Safety valves** — global kill switch (blocks new entries), Fat Finger position cap,
  portfolio-wide exposure caps and concurrent-position limits, realized-volatility fallback stops
  when ATR is cold (PAPER enters with a conservatively wide stop; LIVE refuses to enter).

## 11. UI layer

The web terminal lives in [`ui/`](../ui/) — details in [ui/README.md](../ui/README.md), wire
contract in [ui/CONTRACT.md](../ui/CONTRACT.md).

- **BFF gateway** ([`ui/bff/main.py`](../ui/bff/main.py), FastAPI, port 8080) — the only process
  the browser talks to. REST: open positions, trade/order history, balance, closed-trade stats
  (summary, equity curve), consensus/macro/microstructure snapshots, schema-driven strategy
  config (`/api/config`, `/api/config/preset`), historical-data import jobs, backtest endpoints.
  WebSocket `/ws/stream` relays the Redis Pub/Sub channels plus polled hot state, and accepts
  gated commands (`SET_KILL_SWITCH`, `FLATTEN_ALL_POSITIONS` — behind `BFF_ALLOW_COMMANDS`, with
  real close-all additionally behind `BFF_ENABLE_REAL_FLATTEN`). `NUMERIC` values are serialized
  as strings; internal position fields never cross the trust boundary to the frontend.
- **Frontend** ([`ui/frontend/`](../ui/frontend/), vanilla JS behind nginx, port 8090) — terminal
  (price chart, consensus traffic light, order book, event feed), positions, history, account,
  backtest, settings (rendered from the self-describing config schema) and import views.

The BFF reads Redis/Postgres directly (plain asyncpg, no SQLAlchemy) and **never** mutates core
trading state except through the documented command surface.

---

## Attribution

For attribution of this document, see the [repository README](../README.md#attribution).
