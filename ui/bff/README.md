# `ui/bff/` — BFF gateway (FastAPI)

> EN · [RU](#русский) · [HE](#עברית)

## English

A FastAPI application between the engine state (Redis + TimescaleDB) and the web terminal.
Stack: FastAPI + uvicorn, `redis.asyncio`, `asyncpg` (plain SQL, no ORM). Container: `python:3.12-slim`,
unprivileged user, port **8080**. The single source of truth for every field and edge case is
[`../CONTRACT.md`](../CONTRACT.md).

### REST endpoints (`main.py`)

| Method & path | Purpose | Backing store | Errors / notes |
|---|---|---|---|
| `GET /api/history/prices?ticker=` | Last 1000 ticks for the chart, `[{time, value}]`, unscaled float (`price_scaled / 1e8`) | `market_data.ticks` (TimescaleDB) | `[]` when the DB pool is absent; `503` on DB error |
| `GET /api/positions/open` | Open positions + computed `unrealized_pnl` / `unrealized_pnl_pct` (Decimal arithmetic) | Redis `SCAN state:position:*` + `state:price:{T}` | Filters out `CLOSED`/`LIQUIDATED`; whitelisted fields only; `503` on Redis error |
| `GET /api/history/positions?status&limit&offset` | Position history, `opened_at DESC` | `trading.positions` | NUMERIC → strings; `limit` ≤ 500 |
| `GET /api/history/orders?position_id&limit&offset` | Order history, `created_at ASC` | `trading.orders` | NUMERIC → strings; `limit` ≤ 500 |
| `GET /api/account/balance` | Latest account snapshot + live free margin | `trading.broker_account_state` + Redis `state:account:free_margin` | No rows → all-null amounts, HTTP 200 |
| `GET /api/stats/summary?from&to` | Closed-trade stats: winrate, profit factor, expectancy, avg win/loss | SQL over `trading.positions` (see `stats_queries.sql`) | `400 bad_date_format`; empty range → a fixed all-zero object |
| `GET /api/stats/equity_curve?from&to` | Cumulative equity curve + drawdown + `max_drawdown` | SQL over `trading.positions`; `start_equity` from `broker_account_state` (default `"10000"`) | `400` / `503` |
| `GET /api/consensus?ticker=` | Consensus snapshot, returned verbatim | Redis `state:consensus:{T}` (JSON string) | Missing key → `null`, HTTP 200 |
| `GET /api/macro?ticker=` | Macro metrics hash as-is (string values) | Redis `state:macro:{T}` (hash) | Missing key → `{}`, HTTP 200 |
| `GET /api/microstructure?ticker=` | `cvd`, `ofi_accumulated`, `updated_at` (+ optional `active_walls`) | Redis `state:microstructure:{T}` (JSON string, **not** a hash) | `wall_score` is always `null` (absent from state) |
| `GET /api/config` | Config values + self-describing schema + presets + `commands_enabled` | Redis `config:strategy`, `config:strategy:schema`, `config:strategy:presets` | `503 config_not_initialized` until the engine writes the schema |
| `POST /api/config` | Validate a patch against the schema, merge, publish `config:updated` | Redis | `403 commands_disabled`; `400 validation_failed` |
| `POST /api/config/preset` | Apply a named preset wholesale (`phaseA` / `legacy`) | Redis | `400 unknown_preset` |
| `POST /api/history/import` | Start a background tick import (body: `ticker`, `start_year`, `start_month`, `end_year`, `end_month`) | Binance archives → `market_data.ticks` | `409 import_already_running`; `400` on bad params/ticker/range |
| `GET /api/history/import/{job_id}` | Import job progress | Redis `bff:import:{job_id}` (JSON, TTL ~24 h) | `404 unknown_job`; `400 bad_job_id` |
| `POST /api/history/import/{job_id}/cancel` | Soft-cancel the active import (`_running=False`; the worker finishes the current chunk) | In-memory flag + Redis status | `404 unknown_job` |
| `POST /api/backtest` | Fixed-contract stub: returns `status:"unsupported"` and echoes the `strategy` block | — (writes nothing) | Replay engine is on the roadmap |
| `GET /api/backtest/{job_id}` | Stub job status | — | Always `status:"unsupported"`, `result:null` |
| `WS /ws/stream` | Event stream + inbound commands | Redis Pub/Sub + 1 Hz state poller | See the WS protocol below |

Serialization rules (apply everywhere): NUMERIC/Decimal values are serialized **as strings**
(`json.dumps(default=str)`), never through `float()`; Redis state strings are passed through verbatim;
internal position fields (`hard_stop_idempotency_key`, tranche fields) **never cross the trust boundary**
to the frontend; missing data is HTTP 200 with `[]` / `null` / `{}`, while an unavailable DB is
`503 {"error": "db_unavailable"}`.

### WebSocket protocol — `/ws/stream`

Server → client message types:

| `type` | Content | Cadence |
|---|---|---|
| `pubsub_event` | `{type, channel, data}` — relay of the Redis Pub/Sub channels: `market_data:ticks\|orderbook\|anomalies\|funding\|open_interest\|macro_state`, `ai_context:signals`, `trading:intents\|orders\|executions`, `telemetry:audit_log` | As published |
| `system_state` | `{data: {global_kill_switch: bool, positions, macro_states, live_prices}}` — snapshot of the hot Redis hashes (`state:position:*` with internal fields stripped, `state:macro:*`, `state:price:*`, `state:global_kill_switch`) | 1/s (background poller) |
| `command_ack` | `{action, ok: true, ...}` — successful command | On command |
| `command_error` | `{error: "unknown_action" \| "invalid_value" \| "commands_disabled"}` | On command |

Client → server commands (JSON; gated by `BFF_ALLOW_COMMANDS`, every command is audited to
`telemetry:audit_log`; a command error never drops the connection):

| Command | Payload | Effect |
|---|---|---|
| `SET_KILL_SWITCH` | `{"action": "SET_KILL_SWITCH", "value": true\|false}` | Writes `state:global_kill_switch` = `"1"`/`"0"` |
| `FLATTEN_ALL_POSITIONS` | `{"action": "FLATTEN_ALL_POSITIONS"}` | Currently **escalates the kill switch** — blocks new entries and add-ons but does **not** close open positions. A real close-all sits behind `BFF_ENABLE_REAL_FLATTEN` and is not implemented yet (deliberate stub with a warning) |

### Environment variables

| Variable | Code default | Compose default | Meaning |
|---|---|---|---|
| `REDIS_URL` | `redis://quant_redis:6379` | `redis://redis:6379` | Redis connection |
| `DATABASE_URL` | `postgresql://quant_user:...@quant_postgres:5432/quant_db` | built from `POSTGRES_*` | asyncpg DSN (a `postgresql+asyncpg://` prefix is normalized) |
| `ENVIRONMENT` | `PAPER` | `PAPER` | Environment badge / audit field |
| `BFF_ALLOW_COMMANDS` | `0` | `1` | Master gate for WS commands and config edits. Keep `1` only on a local PAPER setup; set `0` (or add auth) before any LIVE/public deployment |
| `BFF_ENABLE_REAL_FLATTEN` | `0` | `0` | Reserved gate for a real close-all behind `FLATTEN_ALL_POSITIONS` |

### Vendored `historical_importer.py`

A self-contained ETL worker (stdlib + `aiohttp` + `asyncpg` only) that bulk-loads monthly Binance
aggTrades ZIP archives (`data.binance.vision`) into the `market_data.ticks` hypertable: chunked CSV
parsing (100k rows, OOM-safe), BIGINT scaling (×1e8), binary COPY into a TEMP staging table with
`INSERT ... ON CONFLICT DO NOTHING` (idempotent re-imports), and per-month checkpoints in
`market_data.import_checkpoints` for resumable runs.

`main.py` wraps it in `ProgressImporter`, which adds progress reporting to Redis
(`bff:import:{job_id}`, TTL ~24 h, throttled `rows_inserted` updates, terminal statuses
`done`/`error`/`cancelled` are protected from being overwritten). One import at a time,
guarded by an `asyncio.Lock`; a stale Redis record never blocks a new job after a BFF restart.

### `stats_queries.sql`

Reference SQL for the two stats endpoints (`/api/stats/summary`, `/api/stats/equity_curve`) — the
queries are embedded verbatim in `main.py`. The file also documents the partial index
`idx_positions_stats ON trading.positions (status, closed_at) WHERE status IN ('CLOSED','LIQUIDATED')`
and the reasoning behind it (both queries filter only closed trades; the index supports an ordered
scan by `closed_at`).

---

## Русский

FastAPI-приложение между состоянием движка (Redis + TimescaleDB) и веб-терминалом.
Стек: FastAPI + uvicorn, `redis.asyncio`, `asyncpg` (чистый SQL, без ORM). Контейнер: `python:3.12-slim`,
непривилегированный пользователь, порт **8080**. Источник истины по всем полям и краевым случаям —
[`../CONTRACT.md`](../CONTRACT.md).

### REST-эндпоинты (`main.py`)

| Метод и путь | Назначение | Источник данных | Ошибки / примечания |
|---|---|---|---|
| `GET /api/history/prices?ticker=` | Последние 1000 тиков для графика, `[{time, value}]`, unscaled float (`price_scaled / 1e8`) | `market_data.ticks` (TimescaleDB) | `[]` при отсутствии пула БД; `503` при ошибке БД |
| `GET /api/positions/open` | Открытые позиции + расчёт `unrealized_pnl` / `unrealized_pnl_pct` (арифметика на Decimal) | Redis `SCAN state:position:*` + `state:price:{T}` | Отфильтрованы `CLOSED`/`LIQUIDATED`; только whitelist-поля; `503` при ошибке Redis |
| `GET /api/history/positions?status&limit&offset` | История позиций, `opened_at DESC` | `trading.positions` | NUMERIC → строки; `limit` ≤ 500 |
| `GET /api/history/orders?position_id&limit&offset` | История ордеров, `created_at ASC` | `trading.orders` | NUMERIC → строки; `limit` ≤ 500 |
| `GET /api/account/balance` | Последний снапшот счёта + живая свободная маржа | `trading.broker_account_state` + Redis `state:account:free_margin` | Нет строк → null-суммы, HTTP 200 |
| `GET /api/stats/summary?from&to` | Статистика закрытых сделок: winrate, profit factor, expectancy, средние win/loss | SQL по `trading.positions` (см. `stats_queries.sql`) | `400 bad_date_format`; пустой диапазон → фиксированный нулевой объект |
| `GET /api/stats/equity_curve?from&to` | Кумулятивная equity-кривая + drawdown + `max_drawdown` | SQL по `trading.positions`; `start_equity` из `broker_account_state` (дефолт `"10000"`) | `400` / `503` |
| `GET /api/consensus?ticker=` | Снапшот консенсуса, отдаётся как есть | Redis `state:consensus:{T}` (JSON-строка) | Нет ключа → `null`, HTTP 200 |
| `GET /api/macro?ticker=` | Хэш макро-метрик как есть (строковые значения) | Redis `state:macro:{T}` (hash) | Нет ключа → `{}`, HTTP 200 |
| `GET /api/microstructure?ticker=` | `cvd`, `ofi_accumulated`, `updated_at` (+ опц. `active_walls`) | Redis `state:microstructure:{T}` (JSON-строка, **не** hash) | `wall_score` всегда `null` (в состоянии отсутствует) |
| `GET /api/config` | Значения конфига + самоописываемая схема + пресеты + `commands_enabled` | Redis `config:strategy`, `config:strategy:schema`, `config:strategy:presets` | `503 config_not_initialized`, пока движок не записал схему |
| `POST /api/config` | Валидация патча по схеме, merge, публикация `config:updated` | Redis | `403 commands_disabled`; `400 validation_failed` |
| `POST /api/config/preset` | Применить именованный пресет целиком (`phaseA` / `legacy`) | Redis | `400 unknown_preset` |
| `POST /api/history/import` | Запустить фоновый импорт тиков (тело: `ticker`, `start_year`, `start_month`, `end_year`, `end_month`) | Архивы Binance → `market_data.ticks` | `409 import_already_running`; `400` при некорректных параметрах/тикере/диапазоне |
| `GET /api/history/import/{job_id}` | Прогресс задания импорта | Redis `bff:import:{job_id}` (JSON, TTL ~24 ч) | `404 unknown_job`; `400 bad_job_id` |
| `POST /api/history/import/{job_id}/cancel` | Мягкая отмена активного импорта (`_running=False`; воркер дорабатывает текущий чанк) | Флаг в памяти + статус в Redis | `404 unknown_job` |
| `POST /api/backtest` | Заглушка с зафиксированным контрактом: `status:"unsupported"`, эхо блока `strategy` | — (ничего не пишет) | Replay-движок — в roadmap |
| `GET /api/backtest/{job_id}` | Заглушка статуса задания | — | Всегда `status:"unsupported"`, `result:null` |
| `WS /ws/stream` | Поток событий + входящие команды | Redis Pub/Sub + поллер 1 Гц | См. протокол WS ниже |

Правила сериализации (действуют везде): NUMERIC/Decimal сериализуются **строками**
(`json.dumps(default=str)`), никакого `float()`; строки Redis-состояния отдаются как пришли;
внутренние поля позиций (`hard_stop_idempotency_key`, транш-поля) **никогда не пересекают границу
доверия** к фронтенду; отсутствие данных — HTTP 200 с `[]` / `null` / `{}`, недоступная БД —
`503 {"error": "db_unavailable"}`.

### Протокол WebSocket — `/ws/stream`

Сообщения сервер → клиент:

| `type` | Содержимое | Частота |
|---|---|---|
| `pubsub_event` | `{type, channel, data}` — ретрансляция каналов Redis Pub/Sub: `market_data:ticks\|orderbook\|anomalies\|funding\|open_interest\|macro_state`, `ai_context:signals`, `trading:intents\|orders\|executions`, `telemetry:audit_log` | По мере публикации |
| `system_state` | `{data: {global_kill_switch: bool, positions, macro_states, live_prices}}` — снапшот горячих хэшей Redis (`state:position:*` без внутренних полей, `state:macro:*`, `state:price:*`, `state:global_kill_switch`) | 1/с (фоновый поллер) |
| `command_ack` | `{action, ok: true, ...}` — успешная команда | По команде |
| `command_error` | `{error: "unknown_action" \| "invalid_value" \| "commands_disabled"}` | По команде |

Команды клиент → сервер (JSON; закрыты флагом `BFF_ALLOW_COMMANDS`, каждая команда аудируется в
`telemetry:audit_log`; ошибка команды не рвёт соединение):

| Команда | Payload | Эффект |
|---|---|---|
| `SET_KILL_SWITCH` | `{"action": "SET_KILL_SWITCH", "value": true\|false}` | Пишет `state:global_kill_switch` = `"1"`/`"0"` |
| `FLATTEN_ALL_POSITIONS` | `{"action": "FLATTEN_ALL_POSITIONS"}` | Сейчас — **эскалация kill switch**: блокирует новые входы и доливки, но **не** закрывает открытые позиции. Реальный close-all — за флагом `BFF_ENABLE_REAL_FLATTEN` и пока не реализован (осознанная заглушка с предупреждением) |

### Переменные окружения

| Переменная | Дефолт в коде | Дефолт в compose | Смысл |
|---|---|---|---|
| `REDIS_URL` | `redis://quant_redis:6379` | `redis://redis:6379` | Подключение к Redis |
| `DATABASE_URL` | `postgresql://quant_user:...@quant_postgres:5432/quant_db` | собирается из `POSTGRES_*` | DSN для asyncpg (префикс `postgresql+asyncpg://` нормализуется) |
| `ENVIRONMENT` | `PAPER` | `PAPER` | Бейдж окружения / поле аудита |
| `BFF_ALLOW_COMMANDS` | `0` | `1` | Главный гейт WS-команд и правок конфига. `1` — только на локальном PAPER-стенде; перед LIVE/публичным доступом — `0` (или слой аутентификации) |
| `BFF_ENABLE_REAL_FLATTEN` | `0` | `0` | Зарезервированный гейт реального close-all за `FLATTEN_ALL_POSITIONS` |

### Вендоренный `historical_importer.py`

Самодостаточный ETL-воркер (stdlib + `aiohttp` + `asyncpg`), массово загружающий месячные
ZIP-архивы Binance aggTrades (`data.binance.vision`) в гипертаблицу `market_data.ticks`: чанковый
парсинг CSV (100k строк, защита от OOM), BIGINT-масштабирование (×1e8), бинарный COPY во временную
staging-таблицу с `INSERT ... ON CONFLICT DO NOTHING` (идемпотентная перезаливка) и помесячные
чекпойнты в `market_data.import_checkpoints` для возобновляемых запусков.

`main.py` оборачивает его в `ProgressImporter`, добавляющий отчёт о прогрессе в Redis
(`bff:import:{job_id}`, TTL ~24 ч, троттлинг обновлений `rows_inserted`, терминальные статусы
`done`/`error`/`cancelled` защищены от перезаписи). Одновременно — один импорт (под `asyncio.Lock`);
устаревшая запись в Redis не блокирует новый запуск после рестарта BFF.

### `stats_queries.sql`

Эталонный SQL двух статистических эндпоинтов (`/api/stats/summary`, `/api/stats/equity_curve`) —
запросы дословно встроены в `main.py`. Файл также документирует частичный индекс
`idx_positions_stats ON trading.positions (status, closed_at) WHERE status IN ('CLOSED','LIQUIDATED')`
и его обоснование (оба запроса фильтруют только закрытые сделки; индекс даёт упорядоченный скан по
`closed_at`).

---

## עברית

<div dir="rtl">

אפליקציית FastAPI בין מצב המנוע (Redis + TimescaleDB) לבין טרמינל הווב.
סטאק: FastAPI + uvicorn,‏ `redis.asyncio`,‏ `asyncpg` ‏(SQL נקי, ללא ORM). קונטיינר: `python:3.12-slim`,
משתמש לא-מיוחס, פורט **8080**. מקור האמת לכל השדות ומקרי הקצה: [`../CONTRACT.md`](../CONTRACT.md).

### נקודות קצה REST ‏(`main.py`)

| מתודה ונתיב | ייעוד | מקור נתונים | הערות |
|---|---|---|---|
| `GET /api/history/prices?ticker=` | ‏1000 הטיקים האחרונים לגרף (`price_scaled / 1e8`) | `market_data.ticks` | `[]` ללא pool; ‏`503` בשגיאת DB |
| `GET /api/positions/open` | פוזיציות פתוחות + חישוב `unrealized_pnl` ‏(Decimal) | Redis ‏`state:position:*` + `state:price:{T}` | מסנן `CLOSED`/`LIQUIDATED`; שדות whitelist בלבד |
| `GET /api/history/positions` | היסטוריית פוזיציות, `opened_at DESC` | `trading.positions` | NUMERIC → מחרוזות; `limit` ≤ 500 |
| `GET /api/history/orders` | היסטוריית פקודות, `created_at ASC` | `trading.orders` | NUMERIC → מחרוזות |
| `GET /api/account/balance` | snapshot אחרון של החשבון + מרג'ין פנוי חי | `trading.broker_account_state` + Redis | ללא שורות → null, ‏HTTP 200 |
| `GET /api/stats/summary?from&to` | סטטיסטיקת עסקאות סגורות: winrate,‏ profit factor,‏ expectancy | SQL על `trading.positions` | `400 bad_date_format` |
| `GET /api/stats/equity_curve?from&to` | עקומת equity מצטברת + drawdown | SQL על `trading.positions` | `start_equity` ברירת מחדל `"10000"` |
| `GET /api/consensus?ticker=` | ‏snapshot של הקונצנזוס כפי שהוא | Redis ‏`state:consensus:{T}` | חסר → `null`, ‏HTTP 200 |
| `GET /api/macro?ticker=` | ‏hash של מדדי מאקרו | Redis ‏`state:macro:{T}` | חסר → `{}` |
| `GET /api/microstructure?ticker=` | `cvd`,‏ `ofi_accumulated`,‏ `updated_at` | Redis ‏`state:microstructure:{T}` ‏(מחרוזת JSON) | `wall_score` תמיד `null` |
| `GET /api/config` | ערכים + סכמה + פריסטים + `commands_enabled` | Redis ‏`config:strategy*` | `503 config_not_initialized` |
| `POST /api/config` | ולידציה מול הסכמה, מיזוג, פרסום `config:updated` | Redis | `403` / `400` |
| `POST /api/config/preset` | החלת פריסט (`phaseA` / ‏`legacy`) | Redis | `400 unknown_preset` |
| `POST /api/history/import` | הפעלת ייבוא טיקים ברקע | ארכיוני Binance → ‏`market_data.ticks` | `409 import_already_running` |
| `GET /api/history/import/{job_id}` | התקדמות משימת הייבוא | Redis ‏`bff:import:{job_id}` | `404 unknown_job` |
| `POST /api/history/import/{job_id}/cancel` | ביטול רך של הייבוא הפעיל | דגל בזיכרון + Redis | `404 unknown_job` |
| `POST /api/backtest` | ‏stub עם חוזה קבוע: `status:"unsupported"` | — | מנוע replay — ב-roadmap |
| `GET /api/backtest/{job_id}` | ‏stub של סטטוס משימה | — | תמיד `unsupported` |
| `WS /ws/stream` | זרם אירועים + פקודות נכנסות | Redis Pub/Sub + poller ‏1Hz | ראו פרוטוקול WS |

### פרוטוקול WebSocket — ‏`/ws/stream`

שרת → לקוח: `pubsub_event` (ממסר 11 ערוצי Pub/Sub),‏ `system_state` (פעם בשנייה: `global_kill_switch`,
פוזיציות ללא שדות פנימיים, מצבי מאקרו, מחירים חיים), `command_ack`,‏ `command_error`.

לקוח → שרת (מאחורי `BFF_ALLOW_COMMANDS`; כל פקודה נרשמת ב-`telemetry:audit_log`):

- `{"action": "SET_KILL_SWITCH", "value": true|false}` — כותב `state:global_kill_switch`.
- `{"action": "FLATTEN_ALL_POSITIONS"}` — כרגע **מסלים את ה-kill switch** (חוסם כניסות חדשות אך **לא** סוגר
  פוזיציות פתוחות); סגירה אמיתית נמצאת מאחורי `BFF_ENABLE_REAL_FLATTEN` וטרם מומשה.

### משתני סביבה

| משתנה | ברירת מחדל בקוד | ב-compose | משמעות |
|---|---|---|---|
| `REDIS_URL` | `redis://quant_redis:6379` | `redis://redis:6379` | חיבור ל-Redis |
| `DATABASE_URL` | `postgresql://...@quant_postgres:5432/quant_db` | נבנה מ-`POSTGRES_*` | ‏DSN של asyncpg |
| `ENVIRONMENT` | `PAPER` | `PAPER` | תג סביבה / שדה ביקורת |
| `BFF_ALLOW_COMMANDS` | `0` | `1` | השער הראשי לפקודות WS ולעריכת קונפיג; לפני LIVE/גישה ציבורית — `0` |
| `BFF_ENABLE_REAL_FLATTEN` | `0` | `0` | שער שמור לסגירת-הכל אמיתית |

### `historical_importer.py` (vendored)

‏worker ETL עצמאי (stdlib + ‏`aiohttp` + ‏`asyncpg`) הטוען ארכיוני aggTrades חודשיים של Binance
‏(`data.binance.vision`) אל `market_data.ticks`: פרסור CSV בצ'אנקים (100k, מוגן מפני OOM), סקיילינג
BIGINT ‏(×1e8), ‏COPY בינארי דרך טבלת staging עם `ON CONFLICT DO NOTHING` (אידמפוטנטי) ו-checkpoints
חודשיים ב-`market_data.import_checkpoints` לחידוש ריצה. ‏`main.py` עוטף אותו ב-`ProgressImporter`
המדווח התקדמות ל-Redis ‏(`bff:import:{job_id}`, ‏TTL ~24h); ייבוא אחד בכל רגע, תחת `asyncio.Lock`.

### `stats_queries.sql`

‏SQL הייחוס של שתי נקודות הסטטיסטיקה — השאילתות משובצות מילה במילה ב-`main.py`. הקובץ מתעד גם את
האינדקס החלקי `idx_positions_stats` על `trading.positions (status, closed_at)` ואת הנימוקים לו.

</div>
