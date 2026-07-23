# `app/db` — Database Layer

## English

This package is the single entry point of the engine into the TimescaleDB + pgvector storage. It contains two deliberately separated access paths — an ORM path for "slow" data and a raw asyncpg path for high-frequency streams — plus the canonical table definitions.

### [`connection.py`](connection.py) — two access paths

| Path | Objects | Purpose |
|---|---|---|
| **Async ORM engine** (SQLAlchemy) | `engine`, `AsyncSessionLocal`, `get_db_session()` | Slow path: configuration reads, AI-context validation, OCC updates of trading-account state. Pool 10 (+20 overflow), `pool_pre_ping=True`, sessions auto-rollback on errors. |
| **Raw asyncpg pool** | `get_raw_pool()`, `reset_raw_pool()`, `close_raw_pool()` | Hot path: worker batch inserts of ticks and order-book snapshots via the native PostgreSQL COPY protocol (strict **"No ORM for Data Streams"** rule). Pool 5–30 connections. |

The raw pool is **self-healing**: asyncpg reconnects individual connections on its own after transient Postgres drops, so `get_raw_pool()` recreates the pool only when the pool object itself has degraded (missing / closing / broken). Workers call `reset_raw_pool()` on persistent `asyncpg.InterfaceError` to force a rebuild; the old pool is closed best-effort.

### [`models.py`](models.py) — canonical ORM models

Declarative SQLAlchemy models split across **four schemas**:

- **`market_data`** — the Fast Data Engine. `Tick` and `OrderBookSnapshot` are HFT tables with composite PKs; all prices/volumes/metrics (OFI, cumulative delta) are stored as **BIGINT scaled by 10^8** to eliminate NUMERIC overhead. `OrderBookRaw` is cold JSONB storage of full L2 snapshots (no GIN index by design), `MicroAnomaly` is the registry of order-book microstructure anomalies (ICEBERG, SPOOFING, OFI_IMBALANCE, …).
- **`ai_context`** — the Slow Data Engine. `MarketEvent` (LLM-extracted facts, fundamental/sentiment scores), `EventEmbedding` (**pgvector `Vector(4096)`** with an **HNSW** index — stable under dynamic backtesting, no index rebuilds), `GlobalKillSwitchState` (singleton enforced by a `CHECK (id = 1)` constraint), `AssetPermission` (per-asset allowed trade direction).
- **`trading`** — routing, risk, positions. `BrokerAccountState` and `Position` use **optimistic concurrency control (OCC)** via `version_id` (`__mapper_args__ = {"version_id_col": ...}`); `TradeIntent` links a micro-anomaly and a macro context to a decision; `Order` carries broker refs and gets `fillfactor=90` for cheap status-transition UPDATEs.
- **`telemetry`** — `SystemMetric` and `MarginAudit` time series for logging and risk audit.

`init_async_db()` runs at application startup and idempotently creates extensions (`timescaledb`, `vector`), schemas, ENUM types, tables, and **TimescaleDB hypertable + compression policies** (ticks: 4 h chunks / compress after 7 days; order books: 1 h chunks / 1 day; telemetry: 1 day chunks).

### [`repository.py`](repository.py) — hot write repository

- `bulk_save_ticks(pool, ticks_batch)` — high-throughput batch insert into `market_data.ticks` via `copy_records_to_table` (COPY protocol) inside a single transaction. Encodes `Decimal` price/volume into scaled BIGINT (8 decimal places). Strictly no ORM.
- `insert_closed_position(pool, row)` — the **single writer** of closed trades into `trading.positions` (raw single-row INSERT with explicit enum casts). Without it the stats endpoints and backtest metrics would compute over an empty table. `row` is produced by `app.core.pnl.build_closed_position_row`.

### [`../setup_db.py`](../setup_db.py) — one-shot bootstrap

An idempotent CLI script (`python -m app.setup_db`) that performs the initial database setup: extensions → schemas → ENUM types created up front (avoids dependency conflicts during ORM `create_all`) → ORM tables → the raw `telemetry.margin_audit` table → `market_data.import_checkpoints` (resumable history imports) → hypertable conversion. Every step tolerates already-existing objects, so re-running is always safe.

---

## Русский

Пакет — единая точка входа движка в хранилище TimescaleDB + pgvector: два намеренно разделённых контура доступа (ORM для «медленных» данных и сырой asyncpg для высокочастотных потоков) плюс канонические определения таблиц.

### [`connection.py`](connection.py) — два контура доступа

- **Асинхронный ORM-движок SQLAlchemy** (`engine`, `AsyncSessionLocal`, `get_db_session()`) — медленный контур: чтение конфигураций, валидация AI-контекста, OCC-обновления состояния торговых счетов. Пул 10 (+20 overflow), `pool_pre_ping`, автоматический rollback при ошибках в сессии.
- **Сырой пул asyncpg** (`get_raw_pool()` / `reset_raw_pool()` / `close_raw_pool()`) — горячий контур: батч-вставки тиков и снимков стакана воркерами через нативный протокол COPY, в обход ORM (строгое правило **«No ORM for Data Streams»**). Пул 5–30 соединений.

Сырой пул — **самовосстанавливающийся**: отдельные соединения asyncpg переподключаются сами после кратких сбоев Postgres, поэтому пул пересоздаётся только когда деградировал сам объект пула. При устойчивых `asyncpg.InterfaceError` воркеры вызывают `reset_raw_pool()` — принудительное пересоздание с best-effort закрытием старого пула.

### [`models.py`](models.py) — канонические ORM-модели

Четыре схемы:

- **`market_data`** — быстрый контур: `Tick` и `OrderBookSnapshot` (композитные PK; цены/объёмы/метрики хранятся как **BIGINT × 10^8**, без NUMERIC-накладных расходов), `OrderBookRaw` (холодный JSONB полных L2-снимков, без GIN по дизайну), `MicroAnomaly` (реестр аномалий микроструктуры).
- **`ai_context`** — медленный контур: `MarketEvent` (факты и оценки из LLM-пайплайна), `EventEmbedding` (**pgvector `Vector(4096)`**, индекс **HNSW** — стабилен при динамическом бэктесте, без перестроений), `GlobalKillSwitchState` (singleton через `CHECK (id = 1)`), `AssetPermission` (разрешённое направление сделок по активу).
- **`trading`** — роутинг, риск, позиции: `BrokerAccountState` и `Position` под **оптимистичной блокировкой (OCC)** через `version_id`; `TradeIntent` связывает микро-аномалию и макро-контекст; `Order` с `fillfactor=90` для дешёвых UPDATE при смене статусов.
- **`telemetry`** — временные ряды `SystemMetric` и `MarginAudit` (логирование и риск-аудит).

`init_async_db()` при старте приложения идемпотентно создаёт расширения, схемы, ENUM-типы, таблицы и **гипертаблицы TimescaleDB с политиками сжатия** (тики: чанк 4 ч / сжатие через 7 дней; стаканы: 1 ч / 1 день; телеметрия: 1 день).

### [`repository.py`](repository.py) — репозиторий «горячих» записей

- `bulk_save_ticks` — батч-вставка в `market_data.ticks` протоколом COPY одной транзакцией; `Decimal` → масштабированный BIGINT (8 знаков). Строго без ORM.
- `insert_closed_position` — **единственный писатель** закрытых сделок в `trading.positions` (сырой INSERT с явными кастами enum); питает stats-эндпоинты и метрики бэктеста. Вход — результат `app.core.pnl.build_closed_position_row`.

### [`../setup_db.py`](../setup_db.py) — первичная инициализация

Идемпотентный CLI-скрипт (`python -m app.setup_db`): расширения → схемы → ENUM-типы заранее (обход конфликта зависимостей в `create_all`) → ORM-таблицы → сырая `telemetry.margin_audit` → `market_data.import_checkpoints` (возобновляемые импорты истории) → гипертаблицы. Повторный запуск всегда безопасен.

---

<div dir="rtl">

## עברית

חבילה זו היא נקודת הכניסה היחידה של המנוע אל מאגר TimescaleDB + pgvector, עם שני מסלולי גישה נפרדים בכוונה:

- **[`connection.py`](connection.py)** — מנוע ORM אסינכרוני של SQLAlchemy לנתונים "איטיים" (תצורה, הקשר AI, עדכוני OCC של חשבונות מסחר), לצד **pool גולמי של asyncpg** להכנסות batch מהירות של טיקים וספרי פקודות בפרוטוקול COPY, תוך עקיפת ה-ORM (כלל "No ORM for Data Streams"). ה-pool הגולמי **מתקן את עצמו**: הוא נבנה מחדש רק כאשר אובייקט ה-pool עצמו ניזוק; `reset_raw_pool()` מאפשר בנייה מחדש כפויה אחרי `InterfaceError` מתמשך.
- **[`models.py`](models.py)** — מודלי ORM קנוניים בארבע סכמות: `market_data` (טיקים וספרי פקודות עם ערכים בקנה מידה BIGINT ‏× 10^8, אחסון קר של L2, אנומליות מיקרו-מבנה), `ai_context` (אירועי שוק מה-LLM, ‏embeddings של `Vector(4096)` עם אינדקס **HNSW**, ‏kill switch גלובלי כ-singleton, הרשאות כיוון לכל נכס), `trading` (מצב חשבון, כוונות, פוזיציות ופקודות עם **OCC** דרך `version_id`), `telemetry` (מדדים וביקורת מרג'ין). הפונקציה `init_async_db()` יוצרת הרחבות, סכמות, טבלאות ו-hypertables של TimescaleDB עם מדיניות דחיסה — באופן אידמפוטנטי בעת עליית האפליקציה.
- **[`repository.py`](repository.py)** — ‏`bulk_save_ticks`: הכנסת batch של טיקים אל `market_data.ticks` בפרוטוקול COPY; ‏`insert_closed_position`: הכותב היחיד של עסקאות סגורות אל `trading.positions`.
- **[`../setup_db.py`](../setup_db.py)** — סקריפט אתחול חד-פעמי ואידמפוטנטי: הרחבות, סכמות, טיפוסי ENUM, טבלאות, טבלת checkpoints לייבוא היסטוריה ו-hypertables. בטוח להרצה חוזרת.

</div>

---

*Attribution: documentation written with the help of Claude (Anthropic). / Документация подготовлена с помощью Claude (Anthropic).*
