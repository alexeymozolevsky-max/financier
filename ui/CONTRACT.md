> Контракт API между BFF (`ui/bff`) и фронтендом (`ui/frontend`): REST, WebSocket, форматы данных, краевые случаи.
> API contract between the BFF (`ui/bff`) and the frontend (`ui/frontend`): REST, WebSocket, data formats, edge cases.
> <span dir="rtl">חוזה ה-API בין ה-BFF‏ (`ui/bff`) לפרונטאנד (`ui/frontend`)‏: REST‏, WebSocket‏, פורמטי נתונים ומקרי קצה.</span>

# CONTRACT.md — BFF ↔ Frontend API Contract

> **This document is the source of truth for the API contract between [`ui/bff`](bff/main.py) (FastAPI, port 8080) and [`ui/frontend`](frontend/) (vanilla JS).**
> Every field is verified against the engine code under [`engine/app/`](../engine/app/) — see the file links throughout.
> **Do not add fields beyond those listed here.** Any extension of the contract goes through editing this file first, not ad-hoc in code.

Base serialization rules (apply to ALL endpoints):

- **Integer scaling**: only `market_data.ticks` stores `*_scaled BIGINT = value × 1e8`. The BFF returns **unscaled float** (`price_scaled / 1e8`). See [models.py](../engine/app/db/models.py), [historical_importer.py](../engine/app/scripts/historical_importer.py).
- **NUMERIC/Decimal**: all `trading.*` / `telemetry.*` columns are `NUMERIC`. Serialize **as strings** via `json.dumps(default=str)` or an explicit `str(...)`. Never an early `float()` (it loses precision on money). The frontend parses strings into `Number`/`Decimal` for display only.
- **Redis state** is returned as-is (strings). The BFF does not recompute — it passes raw string values through; the frontend formats them.
- **Pagination**: `limit` (default 50, max 500), `offset` (default 0). A `limit` above the maximum is clamped to 500, never an error.
- **Empty result / missing ticker**: `[]` for lists, `null` fields or `{}` for objects; HTTP 200 (NOT 404) when the endpoint is valid but has no data. 404 is reserved for unknown paths (and unknown import job ids, see §6).
- **Ticker**: query `?ticker=`, default `BTCUSDT`, always `.upper()`. Which tickers are actually live depends on the engine's `INSTRUMENTS` configuration (see [docker-compose.yml](../docker-compose.yml)).

---

## 1. Data map: UI element ← source

| UI element (tab) | Source | Key/table | Note |
|---|---|---|---|
| Price chart (Terminal) | REST + WS | `market_data.ticks` (history) + `market_data:ticks` (live) | live field `price` (unscaled, see `NormalisedTick`) |
| Consensus traffic light | REST/WS | `state:consensus:{T}` (JSON) | direction LONG/SHORT/NEUTRAL + qcs + 4 scores |
| CVD / OFI | REST | `state:microstructure:{T}` (**JSON string**, not a hash) | fields `cvd`, `ofi_accumulated`; `wall_score` is ABSENT → render “—” |
| Macro strip (VWAP/VPOC/funding) | REST/WS | `state:macro:{T}` (hash) | real fields: see §2 `/api/macro` |
| Event feed (right rail) | WS | channels `market_data:anomalies`, `trading:intents\|orders\|executions`, `ai_context:signals`, `telemetry:audit_log` | via `pubsub_event` |
| Order book (Terminal) | WS | `market_data:orderbook` | in the BFF subscription list (§3.3) |
| Open positions | REST | SCAN `state:position:*` (hash) + `state:price:{T}` | UnrealizedPnL formula in §7 |
| Position history | REST | `trading.positions` | NUMERIC → strings |
| Order history (expandable) | REST | `trading.orders` | NUMERIC → strings |
| Balance (KPI) | REST | `trading.broker_account_state` + `state:account:free_margin` | |
| Statistics (winrate/PF) | REST | SQL over `trading.positions` (CLOSED/LIQUIDATED) | dedicated SQL, the engine is untouched |
| Equity curve | REST | cumulative `realized_pnl` over `closed_at` | format §5 (shared with the backtest) |
| Import progress | REST | Redis `bff:import:{job_id}` (JSON) | §6 |
| Strategy config panel | REST | `config:strategy` + schema/presets keys | §2.11; the engine owns the schema |
| Kill switch (badge/button) | WS | `state:global_kill_switch` (`"1"`/`"0"`) | command `SET_KILL_SWITCH` |
| Flatten (button) | WS | see §4 | defaults to kill-switch escalation |

What is NOT a source of truth and why:

- **Open positions live ONLY in Redis** (`state:position:*`). They appear in `trading.positions` through a separate path (write-behind/reconciliation); for “open” positions in the UI the Redis hash is the single source.
- **`state:price:{T}`** = `str(tick.price)` (a plain Decimal string, **NOT scaled**), written by [binance.py](../engine/app/adapters/binance.py).

---

## 2. REST contract

Common error codes: `200` (success/empty), `400` (malformed query/body), `403` (config edits while commands are disabled — §2.11), `404` (unknown path; unknown import job), `409` (an import is already running — §6), `500` (corrupted stored status; unhandled exception, body `{"error": "..."}`), `503` with body `{"error":"db_unavailable"}` (DB/Redis unavailable) or `{"error":"config_not_initialized"}` (§2.11). Legacy exception: `/api/history/prices` returns `[]` when the DB pool was never created (locked-in API behavior), and `503` on query errors.

### 2.1 `GET /api/positions/open`

Source: `SCAN state:position:*` → `HGETALL` each + `state:price:{T}`. Filter: `status ∉ {CLOSED, LIQUIDATED}`.
Hash fields verified against [risk_engine.py](../engine/app/core/risk_engine.py) (initialization); they are also written by `atomic_merge_position` in all code paths.

Response — an array of objects:

| Field | Type | Source | Note |
|---|---|---|---|
| `ticker` | string | key name | |
| `status` | string | hash `status` | ACCUMULATING\|OPEN\|TRAILING |
| `direction` | string | hash `direction` | BUY\|SELL |
| `current_qty` | string (Decimal) | hash | |
| `target_qty` | string (Decimal) | hash | |
| `avg_entry_price` | string (Decimal) | hash | may be `"0"` while the position is still accumulating |
| `total_commission` | string (Decimal) | hash | |
| `initial_stop_loss` | string (Decimal) | hash | |
| `trailing_stop_loss` | string (Decimal) | hash | |
| `max_capital_risk_usd` | string (Decimal) | hash | |
| `catastrophic_stop_price` | string (Decimal) | hash | |
| `hard_stop_placed` | string | hash | `"0"`/`"1"` |
| `version` | string | hash | OCC counter |
| `live_price` | string (Decimal)\|null | `state:price:{T}` | null when absent |
| `unrealized_pnl` | string (Decimal)\|null | **computed by the BFF** (§7) | null when live_price is missing / avg_entry=0 |
| `unrealized_pnl_pct` | string (Decimal)\|null | **computed by the BFF** (§7) | |

Orphan fields are NOT returned: `applied_kelly_fraction` (absent from the hash; it exists only in the Pydantic `Position`, [trading.py](../engine/app/schemas/trading.py)).
Other hash fields (`last_added_qty`, `tranche_1_qty`..`tranche_3_qty`, `current_tranche_active`, `hard_stop_idempotency_key`) are internal; they are NOT included in the response (the UI does not use them). `hard_stop_idempotency_key` must **never be sent to the frontend** (internal broker handle; trust boundary).
Edge cases: a hash without `status` or with an empty `direction` → skipped (not an active position). Empty result → `[]`. Redis error → `503`.

> The BFF could compute `unrealized_pnl` itself OR delegate the computation to the frontend. **Decision: the BFF returns both fields computed (DRY — one source for the formula), and the frontend can also recompute live from WS `system_state` between REST refreshes.** There is a single formula — §7.

### 2.2 `GET /api/history/positions?status=&limit=&offset=`

Source: `trading.positions` ([models.py](../engine/app/db/models.py)). Sort: `opened_at DESC`. The `status` filter is optional (when set: `WHERE status = $`).

| Field | Type | Column |
|---|---|---|
| `id` | int | id |
| `ticker` | string | ticker |
| `direction` | string | direction (BUY/SELL) |
| `status` | string | status (ACCUMULATING\|OPEN\|TRAILING\|CLOSED\|LIQUIDATED) |
| `opened_at` | string (ISO8601) | opened_at |
| `closed_at` | string\|null | closed_at |
| `avg_entry_price` | string\|null | avg_entry_price (NUMERIC) |
| `current_qty` | string | current_qty (NUMERIC) |
| `realized_pnl` | string | realized_pnl (NUMERIC) |
| `initial_stop_loss` | string | initial_stop_loss (NUMERIC) |
| `trailing_stop_loss` | string\|null | trailing_stop_loss (NUMERIC) |

### 2.3 `GET /api/history/orders?position_id=&limit=&offset=`

Source: `trading.orders` ([models.py](../engine/app/db/models.py)). `position_id` is optional (filters when set). Sort: `created_at ASC` (chronology of tranches/fills).

| Field | Type | Column | Note |
|---|---|---|---|
| `id` | int | id | |
| `position_id` | int\|null | position_id | |
| `created_at` | string (ISO8601) | created_at | |
| `side` | string | side | BUY/SELL |
| `order_type` | string | order_type | MARKET/LIMIT/FOK/IOC |
| `tranche_tier` | int\|null | tranche_tier | PG schema CheckConstraint IN (1,2,3) |
| `target_qty` | string | target_qty (NUMERIC) | |
| `executed_qty` | string | executed_qty (NUMERIC) | |
| `average_fill_price` | string\|null | average_fill_price (NUMERIC) | |
| `commission_paid` | string\|null | commission_paid (NUMERIC) | |
| `status` | string | status | PENDING\|OPEN\|PARTIAL\|FILLED\|CANCELED\|REJECTED\|TIMEOUT |

### 2.4 `GET /api/account/balance`

Source: `trading.broker_account_state` (latest row by `updated_at DESC LIMIT 1`) + `state:account:free_margin` (Redis; the engine reads it in [risk_engine.py](../engine/app/core/risk_engine.py)).

| Field | Type | Source | Note |
|---|---|---|---|
| `total_capital_usd` | string\|null | PG total_capital_usd (NUMERIC) | null when no row exists |
| `free_margin_usd` | string\|null | PG free_margin_usd | |
| `used_margin_usd` | string\|null | PG used_margin_usd | |
| `free_margin_live` | string\|null | Redis `state:account:free_margin` | hot value; may diverge from PG |
| `used_pct` | string\|null | computed `used/total*100` | null when total=0/absent |
| `environment` | string | PG environment OR `os.getenv("ENVIRONMENT")` | LIVE\|PAPER\|BACKTEST |
| `updated_at` | string\|null | PG updated_at (ISO8601) | |

Edge case: neither a PG row nor a Redis key → all amounts `null`, `environment` from the BFF env variable. When only the DB pool is down, the BFF still serves the Redis-only subset (`free_margin_live`).

### 2.5 `GET /api/stats/summary?from=&to=`

Source: SQL over `trading.positions WHERE status IN ('CLOSED','LIQUIDATED')` and (optionally) `closed_at` within `[from, to]`. `from`/`to` are ISO8601 (date or datetime; a `Z` suffix and `+HH:MM` offsets are accepted, date-only `YYYY-MM-DD` falls back to UTC midnight); invalid format → `400 {"error":"bad_date_format"}`. The SQL lives in [stats_queries.sql](bff/stats_queries.sql) and is used verbatim by the BFF. win = `realized_pnl > 0`, loss = `realized_pnl < 0` (zeroes are neither win nor loss but count toward total_trades).

| Field | Type | Computation |
|---|---|---|
| `total_trades` | int | COUNT(*) |
| `wins` | int | COUNT WHERE realized_pnl > 0 |
| `losses` | int | COUNT WHERE realized_pnl < 0 |
| `winrate` | string (Decimal) | wins / total_trades (0..1); `"0"` when total=0 |
| `gross_profit` | string | SUM(realized_pnl) WHERE > 0 |
| `gross_loss` | string | SUM(realized_pnl) WHERE < 0 (negative) |
| `profit_factor` | string\|null | gross_profit / abs(gross_loss); null when gross_loss=0 |
| `total_realized_pnl` | string | SUM(realized_pnl) |
| `avg_win` | string\|null | gross_profit / wins; null when wins=0 |
| `avg_loss` | string\|null | gross_loss / losses; null when losses=0 |
| `expectancy` | string | winrate*avg_win + (1-winrate)*avg_loss; `"0"` when total=0 |

Integer counters stay plain ints (not strings); NUMERIC fields → strings.
Edge case: no closed trades → `{total_trades:0, wins:0, losses:0, winrate:"0", gross_profit:"0", gross_loss:"0", profit_factor:null, total_realized_pnl:"0", avg_win:null, avg_loss:null, expectancy:"0"}`.

### 2.6 `GET /api/stats/equity_curve?from=&to=`

Source: cumulative sum of `realized_pnl` ordered by `closed_at ASC` (`status IN CLOSED,LIQUIDATED`). SQL in [stats_queries.sql](bff/stats_queries.sql), used verbatim. **Single format, shared with the backtest (§5).** `from`/`to` validation is identical to §2.5.

```json
{
  "points": [
    { "time": "2026-01-15T12:30:00Z", "equity": "10250.50", "realized_pnl": "250.50", "drawdown": "0" }
  ],
  "max_drawdown": "0",
  "start_equity": "10000"
}
```

| Point field | Type | Computation |
|---|---|---|
| `time` | string (ISO8601) | the trade's closed_at |
| `equity` | string (Decimal) | start_equity + cumulative realized_pnl at that moment |
| `realized_pnl` | string (Decimal) | this trade's realized_pnl |
| `drawdown` | string (Decimal) | equity − running_max(equity) (≤0) |
| `max_drawdown` (root) | string | min(drawdown) over all points (deepest drawdown, ≤0) |
| `start_equity` (root) | string | base capital = `total_capital_usd` from §2.4 at the window start, otherwise `"10000"` (the engine default, [risk_engine.py](../engine/app/core/risk_engine.py)) |

Edge case: no trades → `{points:[], max_drawdown:"0", start_equity:"<base>"}`.

### 2.7 `GET /api/consensus?ticker=`

Source: `state:consensus:{T}` (JSON, [fusion_hub.py](../engine/app/core/fusion_hub.py)). The BFF returns it **verbatim** (`json.loads` and pass through). Exact fields:

```json
{ "ticker":"BTCUSDT", "direction":"NEUTRAL", "qcs":"0.0", "s_micro":"0.0", "s_vol":"0.0", "s_deriv":"0.0", "s_ai":"0.0", "updated_at":"2026-06-11T...Z" }
```

`direction ∈ {LONG, SHORT, NEUTRAL}`. All scores are strings (Decimal). Edge case: missing key (or unparseable value) → **`null`** (HTTP 200).

### 2.8 `GET /api/macro?ticker=`

Source: `state:macro:{T}` (**hash**, `HGETALL`). TWO writers populate it via `set_macro_state` (filters `None`, cumulative HSET):

- volume_profiler ([volume_profiler.py](../engine/app/services/volume_profiler.py)): `ticker, updated_at, vwap, vpoc, vah, val, twap_dev, s_vol`.
- the engine funding consumer ([main.py](../engine/app/main.py)): `ticker, updated_at, funding_rate, s_deriv`.

**Fields ACTUALLY present in the hash** (the union): `ticker, updated_at, vwap, vpoc, vah, val, twap_dev, s_vol, funding_rate, s_deriv`. All strings. The BFF returns the hash as-is (never inventing missing fields).

Orphan fields (present in the Pydantic `MacroState` [market.py](../engine/app/schemas/market.py) but **never written** to Redis → the UI renders “—”, do not rely on them): `oi_momentum, spot_perp_basis, liq_cascade_intensity, options_gex`.
Edge case: missing key → `{}` (HTTP 200). The UI renders “—” for every field.

### 2.9 `GET /api/microstructure?ticker=`

Source: `state:microstructure:{T}` — a **JSON string** (NOT a hash!), written by `redis.set(json, ex=1800)` ([microstructure.py](../engine/app/services/microstructure.py)). The BFF reads `redis.get` + `json.loads`.
Actual fields in the state: `cvd` (string Decimal), `ofi_accumulated` (string Decimal), `active_walls` (dict price→{time,volume,side,published}), `updated_at` (ISO8601).

Response:

```json
{ "cvd":"0", "ofi_accumulated":"0", "updated_at":"...", "wall_score": null }
```

| Field | Type | Source |
|---|---|---|
| `cvd` | string\|null | JSON `cvd` |
| `ofi_accumulated` | string\|null | JSON `ofi_accumulated` |
| `updated_at` | string\|null | JSON `updated_at` |
| `wall_score` | null | **ABSENT from the state** → always `null`, the UI renders “—” |
| `active_walls` | object\|null | optional (reserved for a future order-book overlay); the UI may ignore it |

> Important correction locked in here: `state:microstructure:{T}` is a JSON string, **not** a hash — the BFF must use `get` + `json.loads`; `hgetall` would return empty.

Edge case: missing key / expired TTL (or unparseable value) → `{"cvd":null,"ofi_accumulated":null,"updated_at":null,"wall_score":null}`.

### 2.10 `GET /api/history/prices?ticker=`

Source: `market_data.ticks`, the latest 1000 ticks, `price_scaled/1e8`, format `[{time:unix_int, value:float}]` ([main.py](bff/main.py)). Locked as-is for compatibility with lightweight-charts. When the DB pool was never created → `[]` (legacy behavior, kept deliberately); query errors → `503 {"error":"db_unavailable"}`.

### 2.11 Strategy runtime config — `GET/POST /api/config`, `POST /api/config/preset`

A schema-agnostic gateway. **The engine is the sole owner of the schema and defaults** ([strategy_config.py](../engine/app/core/strategy_config.py)): at bootstrap it writes `config:strategy:schema` (a self-describing field list) and `config:strategy:presets` to Redis. The BFF only validates edits generically AGAINST THE SCHEMA and publishes `config:updated`; the engine hot-reloads from `config:strategy`.

- `GET /api/config` → `{ "values": {...}, "schema": [...], "presets": {...}, "commands_enabled": bool }`. When the engine has not written the schema yet (down or still initializing) → `503 {"error":"config_not_initialized"}`.
- `POST /api/config` — body `{ "values": {patch} }` (or the patch object directly). Gated: while `BFF_ALLOW_COMMANDS != 1` → `403 {"error":"commands_disabled"}`. Validation is generic per the schema entry `type`:
  - `bool` — must be a JSON bool;
  - `enum` — value must be in the schema's `enum` list;
  - `int` — numeric, integral, min/max bounds from the schema;
  - `decimal` — numeric with min/max bounds; stored **as a string** (Decimal-safe for the engine);
  - `instruments` — object of per-ticker rows; ticker keys must match `^[A-Z0-9]{2,20}$`; row fields are validated against the schema's `item_fields` and merged **per-ticker** (deep merge).
  Any violation → `400 {"error":"validation_failed","details":[...]}`; empty/malformed body → `400 {"error":"bad_body"}`. On success: merge into the current config, write `config:strategy`, publish `config:updated`, audit `UPDATE_STRATEGY_CONFIG` to `telemetry:audit_log`; response `{ "values": merged, "changed": [keys] }`.
- `POST /api/config/preset` — body `{ "name": "phaseA" | "legacy" }` (preset keys as written by the engine). Gated identically. Unknown name → `400 {"error":"unknown_preset","available":[...]}`. On success: the preset replaces the config wholesale, `config:updated` is published, audit `APPLY_PRESET:{name}`; response `{ "values": ..., "preset": name }`.

### 2.12 Historical-data import — see §6.

### 2.13 `POST /api/backtest` — see §5.

---

## 3. WS contract `/ws/stream`

### 3.1 Outbound (server → client)

**Message `pubsub_event`** (the Pub/Sub bridge, [main.py](bff/main.py)):

```json
{ "type":"pubsub_event", "channel":"market_data:ticks", "data": { ... } }
```

`data` is the parsed JSON from the channel (when the payload is not valid JSON, the raw string is passed through). Per-channel formats (verified):

- `market_data:ticks` → `NormalisedTick`: `{ticker, time(ISO), exchange_trade_id, price(string Decimal, unscaled), volume, side}` ([market.py](../engine/app/schemas/market.py), published by [main.py](../engine/app/main.py)). The chart's live price = `data.price`.
- `market_data:orderbook` → `NormalisedOrderBook`: `{ticker, time, update_id, bids:[{price,quantity}], asks:[{price,quantity}]}` ([market.py](../engine/app/schemas/market.py), published by [main.py](../engine/app/main.py)).
- `market_data:anomalies` → `{id, ticker, event_type, anomaly_type, score(string), timestamp, details{...}}` ([microstructure.py](../engine/app/services/microstructure.py)).
- `ai_context:signals` → an arbitrary AI-signal dict (the feed shows it as-is).
- `trading:intents` → a TradeIntent dict.
- `trading:orders` → `Order.model_dump_json()`: `{idempotency_key, ticker, tranche_tier, order_type, side, target_qty, status, ...}` ([trading.py](../engine/app/schemas/trading.py)). **`idempotency_key` may be shown truncated in the feed; never use it as a command.**
- `trading:executions` → `ExecutionReport`: `{order_id, ticker, side, exec_price, exec_qty, status, commission, exec_id}`.
- `market_data:funding` → `FundingEvent`, `market_data:open_interest` → `OpenInterestEvent`, `market_data:macro_state` → a macro dict.
- `telemetry:audit_log` → `{tag, message, raw_math{}}` ([redis_bus.py](../engine/app/core/redis_bus.py)).

**Message `system_state`** (a once-per-second poller, [main.py](bff/main.py)):

```json
{ "type":"system_state", "data": {
  "global_kill_switch": false,
  "positions": { "BTCUSDT": { ...the state:position hash... } },
  "macro_states": { "BTCUSDT": { ...the state:macro hash... } },
  "live_prices": { "BTCUSDT": "61492.10" }
}}
```

`positions[T]` — the position hash (string values). `live_prices[T]` — `str` (unscaled). `global_kill_switch` — bool (from `"1"`==true).
> Trust boundary: internal fields (`hard_stop_idempotency_key`, `last_added_qty`, `tranche_1_qty`..`tranche_3_qty`, `current_tranche_active`) are **stripped from `positions[T]` before broadcast** — broker handles and internal counters never reach the frontend.

### 3.2 Inbound commands (client → server)

`websocket_endpoint` parses each inbound text frame as JSON and executes two commands. Unknown `action` or malformed JSON → `{"type":"command_error","error":"unknown_action"}`; the connection is NOT dropped.

**Command 1 — Kill Switch:**

```json
{ "action": "SET_KILL_SWITCH", "value": true }
```

Effect: `redis.set("state:global_kill_switch", "1" if value else "0")` (the same key the engine reads — [risk_engine.py](../engine/app/core/risk_engine.py), [order_router.py](../engine/app/core/order_router.py)).
Safety gate: only when `BFF_ALLOW_COMMANDS=1` (§10). Otherwise — `{"type":"command_error","error":"commands_disabled"}`, no-op.
A non-bool `value` → `{"type":"command_error","error":"invalid_value"}` (a known action with a bad value is not `unknown_action`).
Audit into `telemetry:audit_log`: `publish("telemetry:audit_log", json.dumps({"tag":"UI_COMMAND","message":f"SET_KILL_SWITCH={value}","raw_math":{"source":"BFF_WS","environment":ENV}}))`.
Ack to the client: `{"type":"command_ack","action":"SET_KILL_SWITCH","ok":true,"value":true}`.
The effect becomes visible to the frontend via `system_state.global_kill_switch` (once per second).

**Command 2 — Flatten:**

```json
{ "action": "FLATTEN_ALL_POSITIONS" }
```

Mechanism — §4. Default behavior = set the kill switch to `1` (escalation). Audit into `telemetry:audit_log` with `tag:"UI_COMMAND"`, `message:"FLATTEN_ALL_POSITIONS"`. The ack is `{"type":"command_ack","action":"FLATTEN_ALL_POSITIONS","ok":true,"note":"..."}` where `note` is a human-readable warning that the kill switch was escalated and open positions are NOT closed.

### 3.3 BFF subscription channels

The full subscription list (11 channels, [main.py](bff/main.py)):

```
market_data:ticks, market_data:orderbook, market_data:anomalies,
market_data:funding, market_data:open_interest, market_data:macro_state,
ai_context:signals, trading:intents, trading:orders, trading:executions,
telemetry:audit_log
```

> `trading:order_updates` and `telemetry:margin_audits|alerts` exist in the engine but are NOT subscribed (no tab needs them). They can be added later without breaking the contract.

---

## 4. FLATTEN mechanism — the decision

**Context (verified).** The engine does NOT listen on a “close everything” command channel. The only emergency lever the engine reads is the `state:global_kill_switch` key ([risk_engine.py](../engine/app/core/risk_engine.py), [order_router.py](../engine/app/core/order_router.py)). It **blocks new entries/add-ons** but does **NOT close open positions**. Orders execute like this: a component publishes `Order.model_dump_json()` to the `trading:orders` channel; the OrderRouter is subscribed and executes ([risk_engine.py](../engine/app/core/risk_engine.py), [position_monitor.py](../engine/app/workers/position_monitor.py)).

**DECISION.**

### Default behavior (safe) — `FLATTEN_ALL_POSITIONS` = escalation via the Kill Switch

`FLATTEN_ALL_POSITIONS` → `redis.set("state:global_kill_switch","1")` + an audit-log entry.
The UI must show a clear warning: **“Flatten currently activates the Kill Switch: it blocks NEW entries and add-ons but does NOT close already-open positions. Real close-all is future work.”**
This is reliable (it uses the engine's existing lever), creates no state divergence, and risks no capital on LIVE.

### Optional mechanism (real close-all, planned) — publishing close orders to `trading:orders`

Technically feasible: replicate what `_close_position` does ([position_monitor.py](../engine/app/workers/position_monitor.py)). For every active position (`state:position:*`, status ∈ ACCUMULATING/OPEN/TRAILING):

Required fields of the close `Order` (schema: [trading.py](../engine/app/schemas/trading.py)):

| Field | Value | Requirement |
|---|---|---|
| `ticker` | from the position key | required |
| `side` | **opposite** of `direction`: `SELL` if direction=BUY, else `BUY` | required |
| `order_type` | `"MARKET"` | required |
| `target_qty` | `current_qty` from the hash (Decimal, `> 0`) | required (gt=0; skip when 0) |
| `tranche_tier` | `3` (the formal close marker, as in position_monitor) | required (ge=1, le=99) |
| `cancel_protective_stop` | `true` | **required** — otherwise the broker stop fires on top of the close (double trigger) |
| `idempotency_key` | **never set manually** — generated by the schema (`uuid4`, [trading.py](../engine/app/schemas/trading.py)) | auto |
| `status` | default `PENDING` (auto) | auto |

After the close order is published, the engine (OrderRouter) executes it and PositionMonitor/handle_execution account for the fill. **The BFF must NOT set the position status to LIQUIDATED itself** — the engine does that (direct OCC-merge from the BFF risks state divergence).

**Risks of the optional mechanism (why it is NOT the default):**

- LIVE risk: real market orders closing live positions.
- Double close if PositionMonitor catches a stop at the same moment (the per-ticker lock inside the engine protects fill accounting, but not a duplicate publication from the BFF — the BFF does not hold that lock).
- If `cancel_protective_stop` succeeds but the close itself fails for any reason, the position is left without a broker stop (ghost risk).
- The BFF does not validate lot_size/tick_size; `current_qty` was already quantized by the engine while accumulating — usually fine, but a partially accumulated position may carry a “dust” remainder.

**Conclusion:**

1. **The default is kill-switch escalation.** Double confirm + audit are mandatory.
2. **Real close-all** is locked into this contract as an **option behind the flag** `BFF_ENABLE_REAL_FLATTEN=0` (off by default) with double confirm, a separate prominent LIVE warning, and an audit entry per published close order. On **PAPER**, publishing close orders is safe (the simulator executes them) and may be enabled to exercise the UI; on **LIVE** — only deliberately, with the risk flagged. **Implementation status: planned.** The current BFF, even with the flag set, still only escalates the kill switch and logs a warning ([main.py](bff/main.py)); only the contract above is locked in.
3. A first-class, idempotent “close-all” as a native engine feature (a dedicated `trading:control` command channel + a single close owner inside the engine) is **future work on the engine**. Here we only pin down the contract.

---

## 5. Backtest contract — shared format with equity_curve

`POST /api/backtest`
Request body (specified in advance for the future replay engine):

```json
{ "ticker":"BTCUSDT", "start_year":2024, "start_month":1, "end_year":2025, "end_month":12, "strategy": { ... } }
```

`strategy` is an optional block of StrategyConfig knobs (§2.11 schema). The BFF **echoes it back** in the response: the UI assembles it on the Backtest tab and produces a ready-to-use CLI command / config file. Launching a backtest from the UI is future work; the [run_backtest](../engine/app/scripts/run_backtest.py) CLI already supports `--config`.

Response (an explicit stub; nothing is written to the DB/Redis):

```json
{ "job_id":"<uuid>", "status":"unsupported", "note":"<human-readable: the replay engine is on the roadmap>", "strategy": { ...echo... } }
```

`GET /api/backtest/{job_id}`: `{ "job_id":"...", "status":"unsupported", "result": null }`.

**The planned result format = THE SAME as `/api/stats/equity_curve` (§2.6)**: `{points:[{time,equity,realized_pnl,drawdown}], max_drawdown, start_equity}` plus a `summary` block in the `/api/stats/summary` format (§2.5). This way the UI's equity-curve and KPI components are reused without rework once the replay engine lands. The current frontend builds its skeleton on this format (empty `points`).

---

## 6. Import-progress contract

### Endpoints

- `POST /api/history/import` — body `{ticker, start_year, start_month, end_year, end_month}`. Creates `job_id=uuid4`, starts `asyncio.create_task(...)` around the importer, writes the initial status to Redis. Validation: `ticker` must match `^[A-Z0-9]{2,20}$` (path-traversal protection) → else `400 {"error":"bad_ticker"}`; months 1..12; years 2017..2100; `start ≤ end`; parameter type errors → `400`. **One active import at a time**: if an in-memory job is still running → `409 {"error":"import_already_running","job_id":"<current>"}`. The critical section is guarded by an asyncio lock against concurrent POST races.
  Response: `{ "job_id":"<uuid>", "status":"started" }`.
- `GET /api/history/import/{job_id}` — reads Redis `bff:import:{job_id}` → returns the status JSON (below). `job_id` is validated as a UUID (`400 bad_job_id` otherwise); missing key → `404 {"error":"unknown_job"}`; an unparseable stored value → `500 {"error":"corrupted_status"}`.
- `POST /api/history/import/{job_id}/cancel` — sets `importer._running = False` (the soft-cancel flag; [historical_importer.py](../engine/app/scripts/historical_importer.py) checks it in its loops) and immediately marks the Redis status `cancelled`. Response `{ "job_id":"...", "status":"cancelled" }`. If the job is not the active one, its current status is returned from Redis (`{"job_id":..., "status": <stored or "unknown">}`); an unknown id → `404`.

Restart behavior: the single-active-import gate lives in BFF process memory. After a BFF restart the in-memory task is gone, so a stale `status=running` record in Redis never blocks a new import — the stale key is either overwritten by the new job or expires by TTL.

### Redis key `bff:import:{job_id}` (a JSON string, TTL ~24h)

```json
{
  "job_id": "uuid",
  "status": "running",
  "ticker": "BTCUSDT",
  "months_total": 24,
  "months_done": 5,
  "rows_inserted": 12500000,
  "current_month": "2024-05",
  "error": null,
  "started_at": "ISO8601",
  "updated_at": "ISO8601"
}
```

`status ∈ running | done | error | cancelled`; `error` is a string when `status=error`, otherwise `null`.

### How progress reporting hooks in (WITHOUT rewriting the ETL)

The importer itself only logs progress. The BFF adds a thin progress layer **without touching the ETL business logic** — implemented as the `ProgressImporter` subclass in [main.py](bff/main.py) over the vendored ETL worker [historical_importer.py](bff/historical_importer.py) (a self-contained copy of the engine's [historical_importer.py](../engine/app/scripts/historical_importer.py): stdlib + aiohttp + asyncpg only):

1. **`months_total`** is computed by the BFF from the request parameters before the run (the inclusive number of months in the range). `started_at` and the initial `status=running` are written at `POST` time.
2. **`current_month` + `months_done`** — the subclass overrides `_process_month(year, month)`: it writes `current_month=f"{year}-{month:02d}"` before delegating to `super()`, and increments `months_done` after the month completes. The ETL logic itself is untouched.
3. **`rows_inserted`** — the subclass overrides `_insert_chunk_to_db`: after `await super()._insert_chunk_to_db(records)` it adds `len(records)` to the counter. Redis writes are throttled (once per ~5 chunks) to avoid hammering Redis on every batch.
4. **Final status** — `run()` has no completion hook, so a BFF wrapper around `await importer.run()` owns the status machine: normal completion → `status=done`; an exception → `status=error, error=str(e)`; cancellation (the flag flipped → loops exit, or the asyncio task is cancelled) → `status=cancelled`. Progress updates use read→patch→write and **never overwrite a terminal status** (`done|error|cancelled`) back to `running`; the importer stays untouched apart from the two overridden methods.

> The ETL opens its own asyncpg pool, writes temp files under `/tmp/quant_importer`, and downloads archives from `data.binance.vision` (the BFF container needs outbound internet). The importer takes `DATABASE_URL` from the environment — it must point at the stack network (§8).

---

## 7. UnrealizedPnL formula (computed by both the BFF and the frontend — one formula)

For an open position (`state:position:{T}` + `live_price` from `state:price:{T}`):

```
sign      = +1 if direction == "BUY"  (LONG)
            -1 if direction == "SELL" (SHORT)
unrealized_pnl     = current_qty * (live_price - avg_entry_price) * sign - total_commission
unrealized_pnl_pct = (unrealized_pnl / (avg_entry_price * current_qty)) * 100      ; denominator = entry notional
```

Conditions:

- If `live_price` is absent OR `avg_entry_price == 0` OR `current_qty == 0` → `unrealized_pnl = null`, `unrealized_pnl_pct = null` (the position is not yet accumulated).
- A malformed `direction` (anything other than `BUY`/`SELL`) → `null` as well; it must never silently default to a sign.
- All arithmetic in Decimal (BFF: `decimal.Decimal`; the frontend handles strings/Number carefully for display, never losing the sign).
- `total_commission` is always subtracted (commission already paid is a real drag on the unrealized result).
- The sign strictly follows `direction` (BUY=+1, SELL=−1). The formula's semantics follow [risk_engine.py](../engine/app/core/risk_engine.py).
- Frontend color: `pnl > 0` → up `#10b981`, `< 0` → down `#ef4444`, `== 0`/null → neutral.

---

## 8. Deployment / networking

The full stack is defined in [docker-compose.yml](../docker-compose.yml): `redis`, `postgres` (TimescaleDB), `engine`, `bff`, `frontend`. Service DNS names `redis`/`postgres` resolve inside the compose network.

**BFF environment** (see the compose file):

- `REDIS_URL=redis://redis:6379`.
- `DATABASE_URL=postgresql://quant_user:quant_password@postgres:5432/quant_db` (plain `postgresql://` scheme — the BFF talks to Postgres via plain asyncpg, no SQLAlchemy).
- `ENVIRONMENT=PAPER` (feeds the `/api/account/balance` badge; must match the engine's environment).
- `BFF_ALLOW_COMMANDS` (default `1` on a local PAPER setup; set `0` — or put an auth layer in front — before any LIVE or publicly reachable deployment — §10).
- `BFF_ENABLE_REAL_FLATTEN=0` (real close-all disabled — §4).

**Frontend (nginx)** — [nginx.conf](frontend/nginx.conf), `nginx:alpine`-based image serving the static files without a build step:

- SPA fallback (the hash router works without it, but direct URL navigation must still return `index.html`).
- gzip for js/css/json/svg.
- proxy `/api` → `http://bff:8080`; `/ws` → `http://bff:8080` with `Upgrade`/`Connection` headers (WebSocket) and long `proxy_read_timeout` so long-lived WS connections are not dropped.
- The single origin removes CORS/mixed-content concerns (frontend and API behind one host).
- Published port: `8090:80` (no conflict with the engine's :8000 or the BFF's :8080).

> CORS in the BFF is `allow_origins=["*"]` with `allow_credentials=False` — fine for dev; in production behind the nginx proxy CORS is not needed (one origin).

---

## 9. Orphan fields (render “—”; do NOT compute, do NOT use in formulas)

| Field | Where it was “expected” | Reality |
|---|---|---|
| `applied_kelly_fraction` | Pydantic `Position` [trading.py](../engine/app/schemas/trading.py) | **NOT in the `state:position` hash** — the engine never writes it to Redis. Not returned by `/api/positions/open`. |
| `wall_score` | microstructure design docs | **NOT in `state:microstructure`** — only `cvd`, `ofi_accumulated`, `active_walls` are written. UI → “—”. |
| `oi_momentum` | Pydantic `MacroState` [market.py](../engine/app/schemas/market.py) | Never written to `state:macro`. “—”. |
| `spot_perp_basis` | `MacroState` | Not written. “—”. |
| `liq_cascade_intensity` | `MacroState` | Not written. “—”. |
| `options_gex` | `MacroState` | Not written. “—”. |
| `vah` / `val` in the funding update | — | the funding writer only sets `funding_rate, s_deriv`; `vah/val` come from volume_profiler. Present in the hash (the union). NOT orphans, but they appear only once the profile has been computed. |

UI rule: any field missing from a response / `null` / empty → render `—` (em-dash), never `undefined`/`NaN`/a default `0`.

---

## 10. Command safety

- **`BFF_ALLOW_COMMANDS`** (env): while `!=1`, the WS commands `SET_KILL_SWITCH`/`FLATTEN_ALL_POSITIONS` are a **no-op + `{"type":"command_error","error":"commands_disabled"}`**, and the config-edit endpoints (§2.11) return `403 {"error":"commands_disabled"}`. Enable deliberately.
- **`BFF_ENABLE_REAL_FLATTEN`** (env, default `0`): while `!=1`, FLATTEN = kill-switch escalation only (§4). At `=1` — the optional real close-all (§4; planned) with the additional guarantees below.
- **Double-confirm** on the frontend: a confirmation modal for both commands (especially Flatten). The command is sent only after the second confirmation.
- **LIVE warning**: when `environment == "LIVE"` (from `/api/account/balance`), the modal shows a large red warning: “LIVE environment — real money”.
- **Audit**: every accepted command → `publish("telemetry:audit_log", {tag:"UI_COMMAND", message, raw_math:{source:"BFF_WS", environment, value}})`. Visible in the Terminal feed and in the engine logs. Config edits are audited the same way (`source:"BFF"`).
- **Trust boundary**: the browser never talks to Redis/PG — only through the BFF. Never expose to the frontend: `hard_stop_idempotency_key`, raw broker handles (stripped from both `/api/positions/open` and WS `system_state`). Proper BFF authentication is **mandatory before any public exposure** (currently CORS `*`, no auth); this is a production-release blocker. There is no manual order entry in this UI.

---

## Design notes / verified assumptions

1. **`state:microstructure` is a JSON string, not a hash.** The BFF must use `get`+`json.loads`. Confirmed in [microstructure.py](../engine/app/services/microstructure.py).
2. **`state:macro` is a cumulative hash with TWO writers** (volume_profiler + the engine funding consumer). Actual fields: `ticker, updated_at, vwap, vpoc, vah, val, twap_dev, s_vol, funding_rate, s_deriv`. The derivative fields `oi_momentum/spot_perp_basis/liq_cascade_intensity/options_gex` are never written (orphans).
3. **`state:price:{T}` is NOT scaled** (`str(tick.price)`, a plain Decimal string), [binance.py](../engine/app/adapters/binance.py). Only `market_data.ticks.*_scaled` is scaled.
4. **`applied_kelly_fraction` is an orphan field** (present in Pydantic, absent from the Redis hash). Confirmed.
5. **FLATTEN: the engine has no close-all command channel.** The default is kill-switch escalation. Real close-all is an option behind `BFF_ENABLE_REAL_FLATTEN` (implementation planned); the close-`Order` fields are specified in §4. Assumption: on PAPER, publishing close orders is safe; on LIVE it is a deliberate risk — a dedicated engine-side mechanism (a `trading:control` channel) is the recommended future work.
6. **`trading.orders.tranche_tier` in PG is constrained by CheckConstraint IN (1,2,3)** ([models.py](../engine/app/db/models.py)), while the Redis `Order` allows tiers 1..99 (close=3, add-on=4/90, hard-stop=99). In `/api/history/orders`, `tranche_tier` may be `null` or 1..3 — the UI renders it as-is. The Redis↔PG divergence is intentional (different layers) and noted here.
7. **Open positions exist only in Redis.** Writing to `trading.positions` happens via a separate path (write-behind/reconciliation); the moment of appearance in PG is not guaranteed to be synchronous. `/api/positions/open` reads ONLY Redis; `/api/history/positions` reads ONLY PG. This split is deliberate.
8. **`start_equity` for the equity curve** — assumption: base capital comes from the latest `broker_account_state.total_capital_usd`, otherwise the default `"10000"` ([risk_engine.py](../engine/app/core/risk_engine.py)). If an explicit start-capital setting appears later, it should supersede this default (future work).
9. **The `/api/stats/*` SQL** lives in [stats_queries.sql](bff/stats_queries.sql) and is used verbatim by the BFF; this contract fixes only the response field names/types and the win/loss definitions (realized_pnl >0 / <0; zeroes count toward total but are neither). An index on `trading.positions(status, closed_at)` is recommended.
10. **The `from`/`to` format** for stats is ISO8601 (date or datetime); the BFF validates it and passes it into SQL as `timestamptz`. When absent — no time filter.
11. **`hard_stop_idempotency_key` in `system_state.positions`** — the poller strips internal fields before broadcast (the trust boundary is enforced in code, see §3.1).
