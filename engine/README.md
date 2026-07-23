# Trading Engine — Quantum Hybrid Trading System

Event-driven trading core of the monorepo. A FastAPI application ([app/main.py](app/main.py)) wires market adapters, per-ticker analyzers, the consensus hub (QCS), the risk engine, the order router and background monitors into a single asyncio event loop (1 uvicorn worker, uvloop).

---

## English

### Event-driven architecture

The engine is a set of loosely coupled components that communicate **only through Redis**: Pub/Sub channels for events and a hot Key-Value/Hash store for state (`state:*`, `cache:*`, `config:*`). There are no direct HTTP calls between components on the hot path. PostgreSQL (TimescaleDB + pgvector) is cold storage fed asynchronously by write-behind flushers with dead-letter recovery. Every long-lived task runs under a supervisor that restarts crashes with exponential backoff and publishes alerts.

### Data flow

```
Binance data adapter (always live Mainnet WS)
 ├─ order book + trades ──► per-ticker analyzers
 │        OrderFlowAnalyzer  (CVD / OFI / walls  → S_micro)
 │        VolumeProfilerWorker (VWAP / VPOC / VA → S_vol)
 │        ATRWorker           (ATR hot cache)
 ├─ funding / open interest ─► S_deriv (pure derivatives math)
 └─ RSS news ─► LLM sentiment pipeline ─► S_ai
          │  Redis Pub/Sub: market_data:*, ai_context:signals
          ▼
 DataFusionHub — weighted Quantum Consensus Score (QCS)
          │  state:consensus:{TICKER}  ("traffic light", context only)
          ▼
 RiskEngine — gates anomalies against consensus, fixed-fractional
   sizing from the stop distance, cooldown / pyramiding /
   portfolio caps / global kill switch
          │  trading:orders
          ▼
 OrderRouter — circuit breaker, broker gateway via adapter,
   fill accounting (OCC merge), protective hard stop
          │  trading:executions
          ▼
 Monitors & persistence — PositionMonitor (virtual SL/TP/trailing),
   AccountBalanceSyncer, tick/telemetry flushers (write-behind +
   dead-letter), AuditLogger — all under TaskSupervisor
```

### Environment isolation: PAPER / LIVE / BACKTEST

- `ENVIRONMENT` is validated **fail-fast** at startup; any value outside `LIVE | PAPER | BACKTEST` blocks the launch.
- The **data adapter** always connects to live Binance Mainnet (clean HFT data, no API key needed). The **execution adapter** is swapped by environment: `LIVE` → signed Binance gateway; `PAPER`/`BACKTEST` → [PaperBrokerAdapter](app/adapters/paper_adapter.py) with an embedded matching engine sharing the backtest cost model (slippage, maker/taker fees).
- Redis databases: `0` — live/paper runtime state, `14` — backtest isolation (`BACKTEST_REDIS_DB`), `15` — tests.
- `BACKTEST` replays history from `market_data.ticks` through the **real core** with virtual time ([app/core/clock.py](app/core/clock.py)) — no pub/sub, no timers, deterministic results.

### Conventions

- **Integer Scaling ×1e8** — hot DB tables store prices/volumes as `BIGINT` scaled by `10^8` (real value = stored / 100 000 000); see [app/db/models.py](app/db/models.py).
- **No ORM for hot streams** — tick and telemetry batches go through raw asyncpg and the native PostgreSQL `COPY` protocol ([app/db/repository.py](app/db/repository.py)); the SQLAlchemy ORM serves only the slow path (config, AI context, account state).
- **OCC (Optimistic Concurrency Control)** — position state lives in Redis with a `version_id`; merges are atomic Lua scripts, writers additionally share a per-ticker asyncio lock ([app/core/locks.py](app/core/locks.py)).
- **Decimal everywhere** — all financial math uses `Decimal`; floats are banned from money paths.
- **Idempotency** — every `Order` carries a mandatory `idempotency_key`; execution reports are deduplicated by `(order_id, exec_id)`.
- **Never block the event loop** — O(1) hot-path reads from in-memory/Redis caches; no DB/REST calls inside signal handling.

### Run & tests (in container)

From the monorepo root ([../docker-compose.yml](../docker-compose.yml) brings up Redis + TimescaleDB + engine + BFF + web terminal):

```bash
docker compose up --build
curl http://localhost:8000/health     # environment, kill switch, task health
```

Tests and linters run inside the engine container (Python 3.12). Tests use the **real Redis** on the isolated db 15 — genuine Lua/OCC semantics, `FLUSHDB` before each test:

```bash
docker compose exec engine python -m pytest
docker compose exec -u root -w /app engine ruff check .
docker compose exec -u root -w /app engine mypy
```

Deterministic backtest CLI (`--from` inclusive, `--to` exclusive; `YYYY-MM` or `YYYY-MM-DD`):

```bash
docker compose exec engine python -m app.scripts.run_backtest \
    --ticker BTCUSDT --from 2024-01 --to 2024-03 --capital 10000
```

### Map of `app/`

| Path | Purpose |
|---|---|
| [app/main.py](app/main.py) | Composition root: adapter wiring, spec warmup, per-ticker components, supervised tasks, lifespan/graceful shutdown, `/health`. |
| [app/config.py](app/config.py) | pydantic-settings: env validation, environment isolation, instrument registry (`INSTRUMENTS`), hard risk limits, backtest realism knobs. |
| [app/core/](app/core/) | The trading core: bus, runtime config, consensus, risk, routing, backtest — see [app/core/README.md](app/core/README.md). |
| [app/adapters/](app/adapters/) | Broker adapters behind one abstract contract: Binance (WS + signed REST), paper simulator with matching engine, Tinkoff Invest gRPC. |
| [app/schemas/](app/schemas/) | Pydantic data contracts: market data, trading domain (`TradeIntent`/`Order`/`Position`/`ExecutionReport`), S_ai sentiment. |
| [app/services/](app/services/) | Stateful analytics: microstructure radar (S_micro), volume profiler (S_vol), news scraper → LLM parser (S_ai), Time Machine (pgvector similarity). |
| [app/workers/](app/workers/) | Background workers: position monitor, tick/telemetry flushers, account syncer, ATR, instrument-spec syncer, audit logger. |
| [app/db/](app/db/) | Storage layer: SQLAlchemy models (TimescaleDB + pgvector), dual connection paths (ORM slow / raw asyncpg hot), COPY repository. |
| [app/scripts/](app/scripts/) | CLI tooling: historical importer (×1e8 scaling), backtest runner, embeddings generator, out-of-sample comparison. |
| [app/setup_db.py](app/setup_db.py) | Idempotent DB bootstrap: extensions, schemas, hypertables, import checkpoints. |
| [tests/](tests/) | Pytest suite on real Redis (isolated db 15). |

---

## Русский

### Событийная архитектура

Движок — набор слабосвязанных блоков, общающихся **только через Redis**: Pub/Sub-каналы для событий и горячее KV-хранилище для стейта. Прямых вызовов между блоками на горячем пути нет. PostgreSQL (TimescaleDB + pgvector) — холодное хранилище, наполняемое write-behind-флашерами с dead-letter-восстановлением. Все долгоживущие задачи работают под супервизором (перезапуск с backoff, алерты).

### Поток данных

Адаптер данных Binance (всегда живой Mainnet) стримит стакан и сделки в per-ticker анализаторы: OrderFlowAnalyzer (CVD/OFI/плиты → S_micro), VolumeProfilerWorker (VWAP/VPOC → S_vol), ATRWorker; funding/open interest дают S_deriv, RSS-новости через LLM-конвейер — S_ai. DataFusionHub взвешивает скоры кластеров в Quantum Consensus Score (QCS) и ведёт «светофор» `state:consensus:{TICKER}`. RiskEngine сверяет каждую аномалию с консенсусом, рассчитывает размер fixed-fractional от дистанции стопа (cooldown, пирамидинг, портфельные лимиты, kill switch) и шлёт ордера в `trading:orders`. OrderRouter (circuit breaker, шлюз брокера, учёт филлов через OCC, защитный hard stop) обрабатывает `trading:executions`; PositionMonitor ведёт виртуальные SL/TP/трейлинг; флашеры и аудит-логгер — под TaskSupervisor.

### Изоляция сред PAPER / LIVE / BACKTEST

- `ENVIRONMENT` валидируется fail-fast: значения вне `LIVE | PAPER | BACKTEST` блокируют запуск.
- Адаптер данных всегда живой Mainnet; адаптер исполнения подменяется: `LIVE` → подписанный шлюз Binance, `PAPER`/`BACKTEST` → симулятор со встроенным matching engine (общая с бэктестом модель издержек).
- Базы Redis: `0` — боевой/paper-стейт, `14` — изоляция бэктеста, `15` — тесты.
- `BACKTEST` воспроизводит историю через **реальное ядро** с виртуальным временем — детерминированно, без pub/sub и таймеров.

### Конвенции

- **Integer Scaling ×1e8** — цены/объёмы в горячих таблицах хранятся как `BIGINT`, умноженный на `10^8`.
- **No-ORM для горячих потоков** — тики и телеметрия пишутся сырым asyncpg через протокол `COPY`; ORM — только медленный путь.
- **OCC** — стейт позиций в Redis с `version_id`, атомарный Lua-merge, общий per-ticker лок для всех писателей.
- **Decimal** — вся финансовая математика на `Decimal`, float в денежных путях запрещён.
- **Идемпотентность** — обязательный `idempotency_key` у ордера; дедупликация исполнений по `(order_id, exec_id)`.
- **Не блокировать event loop** — O(1)-чтения из кэшей на горячем пути.

### Запуск и тесты (в контейнере)

Из корня монорепо: `docker compose up --build`, здоровье — `GET /health` на `:8000`. Тесты — на реальном Redis (изолированная db 15):

```bash
docker compose exec engine python -m pytest
docker compose exec -u root -w /app engine ruff check .
docker compose exec -u root -w /app engine mypy
```

Детерминированный бэктест: `docker compose exec engine python -m app.scripts.run_backtest --ticker BTCUSDT --from 2024-01 --to 2024-03` (`--from` включительно, `--to` исключительно).

### Карта `app/`

| Путь | Назначение |
|---|---|
| [app/main.py](app/main.py) | Корень сборки: адаптеры, прогрев спек, per-ticker компоненты, супервизор, graceful shutdown, `/health`. |
| [app/config.py](app/config.py) | pydantic-settings: валидация env, изоляция сред, реестр инструментов, лимиты риска, реализм бэктеста. |
| [app/core/](app/core/) | Торговое ядро — см. [app/core/README.md](app/core/README.md). |
| [app/adapters/](app/adapters/) | Адаптеры брокеров под единым контрактом: Binance, paper-симулятор, Tinkoff gRPC. |
| [app/schemas/](app/schemas/) | Pydantic-контракты: рыночные данные, торговый домен, сентимент S_ai. |
| [app/services/](app/services/) | Стейтфул-аналитика: микроструктура (S_micro), профиль объёма (S_vol), новости → LLM (S_ai), Time Machine. |
| [app/workers/](app/workers/) | Фоновые воркеры: монитор позиций, флашеры, синхронизаторы, ATR, аудит-лог. |
| [app/db/](app/db/) | Хранилище: ORM-модели, два контура подключений, COPY-репозиторий. |
| [app/scripts/](app/scripts/) | CLI: импорт истории (×1e8), бэктест, эмбеддинги, out-of-sample сравнение. |
| [app/setup_db.py](app/setup_db.py) | Идемпотентная инициализация БД. |
| [tests/](tests/) | Pytest на реальном Redis (db 15). |

---

<div dir="rtl">

## עברית

### ארכיטקטורה מונחית-אירועים

המנוע הוא אוסף רכיבים בצימוד רופף המתקשרים **אך ורק דרך Redis**: ערוצי Pub/Sub לאירועים ומאגר מצב "חם" (KV/Hash). אין קריאות ישירות בין רכיבים בנתיב החם. PostgreSQL‏ (TimescaleDB + pgvector) הוא אחסון "קר" הנטען על ידי flushers בדפוס Write-Behind עם התאוששות dead-letter. כל משימות הרקע רצות תחת supervisor (הפעלה מחדש עם backoff והתראות).

### זרימת הנתונים

אדפטר הנתונים של Binance (תמיד Mainnet חי) מזרים ספר פקודות ועסקאות אל אנלייזרים פר-טיקר: OrderFlowAnalyzer‏ (CVD/OFI/חומות ← S_micro)‏, VolumeProfilerWorker‏ (VWAP/VPOC ← S_vol) ו-ATRWorker; נתוני funding ו-Open Interest מזינים את S_deriv, וחדשות RSS עוברות בצינור LLM ומפיקות את S_ai. ה-DataFusionHub משקלל את ציוני האשכולות ל-Quantum Consensus Score‏ (QCS) ומתחזק "רמזור" קונצנזוס `state:consensus:{TICKER}`. ה-RiskEngine מאמת כל אנומליה מול הקונצנזוס, קובע גודל פוזיציה בשיטת fixed-fractional לפי מרחק הסטופ (cooldown, פירמידינג, מגבלות תיק, kill switch) ושולח פקודות ל-`trading:orders`. ה-OrderRouter (עם Circuit Breaker ו-hard stop הגנתי) מנתב אותן לברוקר דרך האדפטר ומעבד את `trading:executions`; PositionMonitor אוכף SL/TP/trailing וירטואליים — הכול תחת TaskSupervisor.

### הפרדת סביבות PAPER / LIVE / BACKTEST

- `ENVIRONMENT` נבדק ב-fail-fast: כל ערך מחוץ ל-`LIVE | PAPER | BACKTEST` חוסם את העלייה.
- אדפטר הנתונים תמיד חי; אדפטר הביצוע מוחלף לפי הסביבה: `LIVE` — שער Binance חתום; `PAPER`/`BACKTEST` — סימולטור עם matching engine מובנה (מודל עלויות משותף עם ה-backtest).
- בסיסי Redis: ‏`0` — מצב ריצה חי, ‏`14` — בידוד backtest, ‏`15` — בדיקות.
- ב-`BACKTEST` ההיסטוריה מורצת מחדש דרך **הליבה האמיתית** עם זמן וירטואלי — דטרמיניסטי, ללא pub/sub וטיימרים.

### מוסכמות

- **Integer Scaling ×1e8** — מחירים ונפחים בטבלאות החמות נשמרים כ-`BIGINT` מוכפל ב-`10^8`.
- **ללא ORM בזרמים חמים** — טיקים וטלמטריה נכתבים ב-asyncpg גולמי דרך פרוטוקול `COPY`; ה-ORM משרת רק את הנתיב האיטי.
- **OCC** — מצב פוזיציות ב-Redis עם `version_id`, מיזוג אטומי ב-Lua ונעילת per-ticker משותפת לכל הכותבים.
- **Decimal** — כל המתמטיקה הפיננסית ב-`Decimal`; ‏float אסור בנתיבי כסף.
- **אידמפוטנטיות** — `idempotency_key` חובה בכל פקודה; דדופליקציה של ביצועים לפי `(order_id, exec_id)`.
- **לא חוסמים את לולאת האירועים** — קריאות O(1) ממטמונים בנתיב החם.

### הרצה ובדיקות (בתוך קונטיינר)

משורש המונורפו: `docker compose up --build`; בריאות — `GET /health` בפורט 8000. הבדיקות רצות על Redis אמיתי (db ‏15 מבודד): ‏`docker compose exec engine python -m pytest`; לינטרים — ruff ו-mypy בתוך הקונטיינר. ‏backtest דטרמיניסטי: ‏`python -m app.scripts.run_backtest`.

### מפת `app/`

| נתיב | ייעוד |
|---|---|
| [app/main.py](app/main.py) | שורש ההרכבה: אדפטרים, חימום מפרטים, רכיבים פר-טיקר, supervisor, ‏graceful shutdown, ‏`/health`. |
| [app/config.py](app/config.py) | pydantic-settings: ולידציית env, הפרדת סביבות, רישום מכשירים, מגבלות סיכון, ריאליזם backtest. |
| [app/core/](app/core/) | ליבת המסחר — ראו [app/core/README.md](app/core/README.md). |
| [app/adapters/](app/adapters/) | אדפטרי ברוקר תחת חוזה אחיד: Binance, סימולטור paper, ‏Tinkoff gRPC. |
| [app/schemas/](app/schemas/) | חוזי Pydantic: נתוני שוק, תחום המסחר, סנטימנט S_ai. |
| [app/services/](app/services/) | אנליטיקה עם מצב: מיקרו-מבנה (S_micro), פרופיל נפח (S_vol), חדשות ← LLM‏ (S_ai), ‏Time Machine. |
| [app/workers/](app/workers/) | ‏workers ברקע: ניטור פוזיציות, flushers, סנכרון חשבון ומפרטים, ATR, יומן ביקורת. |
| [app/db/](app/db/) | שכבת אחסון: מודלי ORM, שני מסלולי חיבור, מאגר COPY. |
| [app/scripts/](app/scripts/) | כלי CLI: ייבוא היסטוריה (×1e8), הרצת backtest, ‏embeddings, השוואת out-of-sample. |
| [app/setup_db.py](app/setup_db.py) | אתחול אידמפוטנטי של מסד הנתונים. |
| [tests/](tests/) | חבילת pytest על Redis אמיתי (db ‏15). |

</div>

---

### Attribution

Documentation prepared with Claude (Anthropic). · Документация подготовлена с помощью Claude (Anthropic). · <span dir="rtl">התיעוד הוכן בסיוע Claude (Anthropic).</span>
