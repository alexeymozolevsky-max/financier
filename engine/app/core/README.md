# `app/core` — Trading Core Modules

The heart of the engine: consensus, risk, routing, backtest and the shared infrastructure they stand on. See the [engine overview](../../README.md) for the full data flow.

---

## English

| Module | Purpose |
|---|---|
| [redis_bus.py](redis_bus.py) | Unified Redis manager: the Pub/Sub bus between components plus the hot state store. Resilient re-subscribe with backoff, atomic OCC merge of `state:position:*` via Lua, dead-letter buffers for failed Postgres batches, ring buffers for realized-vol and funding Z-score. Exports the `redis_bus` singleton. |
| [strategy_config.py](strategy_config.py) | Runtime strategy config: every lever (CVD sign, exits, pyramiding, funding mode, QCS weights/threshold, microstructure thresholds) in one Pydantic model read from an in-memory cache — UI edits apply without a restart via the `config:updated` channel. Publishes a self-describing schema and presets to Redis; defaults = preset `phaseA`, the previous behavior is preserved as preset `legacy`. |
| [fusion_hub.py](fusion_hub.py) | Consensus core ("traffic light"): aggregates cluster scores (S_micro / S_vol / S_deriv / S_ai) from Redis with a millisecond alignment TTL, computes the weighted QCS with hysteresis, and maintains `state:consensus:{TICKER}`. Never emits trade intents itself. |
| [risk_engine.py](risk_engine.py) | Event-driven execution loop: gates order-book anomalies against the cached consensus, sizes entries fixed-fractionally from the stop distance (risk budget = % of capital), dispatches tranche orders to `trading:orders`. Cooldown, pyramiding, Fat Finger protection, cross-instrument exposure caps, global kill switch. |
| [order_router.py](order_router.py) | Order routing and broker gateway: consumes `trading:orders`, forwards via the market adapter, processes fills from `trading:executions` (VWAP entry, realized PnL). Lua-scripted Circuit Breaker, execution dedup by `(order_id, exec_id)`, OCC position merges under the shared lock, atomic new-first hard-stop replacement, persistence of closed positions. |
| [backtest_engine.py](backtest_engine.py) | Deterministic "fast" backtest: drives the real core logic through direct method calls in one async loop (no pub/sub, no timers), isolated Redis db, orders intercepted into the real `OrderRouter`. Inactive clusters (no order book / funding / news in tick-only data) are flagged and QCS is renormalized. |
| [supervisor.py](supervisor.py) | Background-task supervisor: runs coroutine factories by name, restarts crashes with exponential backoff, publishes alerts to `telemetry:alerts`, keeps an alive/restarts/last-error registry, cooperative `cancel_all()` on shutdown. |
| [metrics.py](metrics.py) | Pure backtest performance metrics (Decimal, no I/O): winrate, profit factor, expectancy, per-trade Sharpe/Sortino (not annualized), max drawdown, equity curve, and the final report in the stats-API format. |
| [pnl.py](pnl.py) | Pure position-lifecycle math: realized PnL of the closed portion (entry-commission share and exit commission deducted) and assembly of the `trading.positions` DB row. |
| [volatility.py](volatility.py) | Realized-volatility fallback when ATR is missing from cache: PAPER — build a conservatively wide stop and enter; LIVE — do not enter (fail-safe). Pure functions. |
| [derivatives.py](derivatives.py) | Pure S_deriv math from the funding rate: modes `OFF`, `BINARY_SHORT` (previous behavior with a built-in SHORT bias) and `SYMMETRIC_Z` (symmetric Z-score, no bias). |
| [locks.py](locks.py) | Process-wide registry of shared per-ticker `asyncio.Lock`s for all position-state writers (RiskEngine, OrderRouter, PositionMonitor); cross-process safety comes from the OCC `version_id` in Redis. |
| [clock.py](clock.py) | The single source of "now": real UTC in LIVE/PAPER, virtual replay time in BACKTEST (`set_virtual` / `reset`) so timestamps follow history, not the wall clock. |
| [backoff.py](backoff.py) | Pure exponential backoff with jitter (`compute_delay`): reconnect pauses for `redis_bus`, Binance WS streams and the supervisor. Deterministic with `jitter=0`. |
| [instrument_registry.py](instrument_registry.py) | Thin layer over `settings.INSTRUMENTS`: the single source of truth for traded tickers and per-ticker parameters (thresholds, tick size, capital weight). O(1) reads, no I/O on the hot path. |

**Key interconnections**

- `redis_bus` is the shared fabric: every stateful module publishes/reads through it; its Lua scripts implement the OCC merge that `order_router` and `risk_engine` apply while holding the shared lock from `locks`.
- `fusion_hub` writes `state:consensus:{T}` → `risk_engine` reads it and emits to `trading:orders` → `order_router` executes and accounts fills; all three read `strategy_config` on the fly (hot reload over `config:updated`).
- `backtest_engine` reuses `fusion_hub`, `risk_engine`, `order_router` and `metrics` directly, pins virtual time via `clock`, and isolates state in a dedicated Redis db.
- `backoff` feeds retry delays to `redis_bus`, the supervisor and the Binance adapter; `supervisor` reports task health surfaced by `/health`.
- `instrument_registry`, `pnl`, `volatility`, `derivatives`, `metrics`, `clock`, `backoff` are pure/thin modules under strict mypy typing and direct unit tests.

---

## Русский

| Модуль | Назначение |
|---|---|
| [redis_bus.py](redis_bus.py) | Единый менеджер Redis: Pub/Sub-шина между блоками и горячее хранилище стейта. Отказоустойчивая переподписка, атомарный OCC-merge `state:position:*` через Lua, dead-letter-буферы при недоступности Postgres, кольцевые буферы для realized-vol и funding Z-score. Синглтон `redis_bus`. |
| [strategy_config.py](strategy_config.py) | Рантайм-конфиг стратегии: все рычаги в одной Pydantic-модели, чтение из памяти на горячем пути, hot-reload через `config:updated`. Публикует самоописываемую схему и пресеты; дефолты = пресет `phaseA`, прежнее поведение — пресет `legacy`. |
| [fusion_hub.py](fusion_hub.py) | Ядро консенсуса («светофор»): собирает скоры кластеров (S_micro/S_vol/S_deriv/S_ai) с миллисекундным TTL-выравниванием, считает взвешенный QCS с гистерезисом, ведёт `state:consensus:{TICKER}`. Сам торговых намерений не шлёт. |
| [risk_engine.py](risk_engine.py) | Событийный исполнительный контур: сверяет аномалии стакана с консенсусом, fixed-fractional сайзинг от дистанции стопа (риск-бюджет = % капитала), транши в `trading:orders`. Cooldown, пирамидинг, Fat Finger, портфельные лимиты, kill switch. |
| [order_router.py](order_router.py) | Маршрутизация ордеров и шлюз брокера: приём из `trading:orders`, отправка через адаптер, учёт филлов из `trading:executions` (VWAP, realized PnL). Lua Circuit Breaker, дедуп по `(order_id, exec_id)`, OCC-merge под общим локом, атомарная замена hard stop, запись закрытых позиций. |
| [backtest_engine.py](backtest_engine.py) | Детерминированный «fast»-бэктест: реальная логика ядра прямыми вызовами в одном async-цикле, изолированная Redis db, перехват ордеров в реальный `OrderRouter`; неактивные кластеры помечаются, QCS нормируется. |
| [supervisor.py](supervisor.py) | Супервизор фоновых задач: фабрики корутин по именам, перезапуск с экспоненциальным backoff, алерты в `telemetry:alerts`, реестр состояния, кооперативный `cancel_all()`. |
| [metrics.py](metrics.py) | Чистые метрики бэктеста (Decimal, без I/O): winrate, profit factor, expectancy, Sharpe/Sortino по сделкам, max drawdown, кривая капитала, итоговый отчёт под API статистики. |
| [pnl.py](pnl.py) | Чистая математика жизненного цикла позиции: realized PnL закрываемой части (с вычетом комиссий) и сборка строки для `trading.positions`. |
| [volatility.py](volatility.py) | Fallback по реализованной волатильности при отсутствии ATR: PAPER — широкий стоп и вход; LIVE — не входить (fail-safe). Чистые функции. |
| [derivatives.py](derivatives.py) | Чистая математика S_deriv из funding rate: режимы `OFF`, `BINARY_SHORT` (прежнее поведение с SHORT-смещением) и `SYMMETRIC_Z` (симметричный Z-score). |
| [locks.py](locks.py) | Процессный реестр общих per-ticker `asyncio.Lock` для всех писателей стейта позиции; межпроцессная защита — OCC `version_id` в Redis. |
| [clock.py](clock.py) | Единый источник «сейчас»: реальное UTC в LIVE/PAPER, виртуальное время реплея в BACKTEST (`set_virtual`/`reset`). |
| [backoff.py](backoff.py) | Чистый экспоненциальный backoff с джиттером (`compute_delay`): паузы реконнектов для `redis_bus`, WS Binance и супервизора. |
| [instrument_registry.py](instrument_registry.py) | Тонкий слой над `settings.INSTRUMENTS`: единый источник истины о тикерах и per-ticker параметрах, O(1)-чтение без I/O. |

**Ключевые взаимосвязи:** `redis_bus` — общая ткань системы (Lua-OCC-merge применяют `order_router` и `risk_engine` под локом из `locks`); цепочка `fusion_hub` → `state:consensus:{T}` → `risk_engine` → `trading:orders` → `order_router`; все трое на лету читают `strategy_config`. `backtest_engine` переиспользует `fusion_hub`/`risk_engine`/`order_router`/`metrics` напрямую и фиксирует время через `clock`. `backoff` питает `redis_bus`, супервизор и адаптер Binance; здоровье задач супервизора отдаётся в `/health`.

---

<div dir="rtl">

## עברית

| מודול | ייעוד |
|---|---|
| [redis_bus.py](redis_bus.py) | מנהל Redis מאוחד: אפיק Pub/Sub בין הרכיבים ומאגר מצב חם. הרשמה עמידה לערוצים, מיזוג OCC אטומי של `state:position:*` ב-Lua, מאגרי dead-letter כש-Postgres נופל, ומאגרים מעגליים ל-realized-vol ול-Z-score של funding. סינגלטון `redis_bus`. |
| [strategy_config.py](strategy_config.py) | קונפיגורציית ריצה של האסטרטגיה: כל המנופים במודל Pydantic אחד, קריאה ממטמון בזיכרון, טעינה חמה דרך `config:updated`. מפרסם סכמה מתארת-עצמה ופריסטים; ברירות מחדל = פריסט `phaseA`, ההתנהגות הקודמת — פריסט `legacy`. |
| [fusion_hub.py](fusion_hub.py) | ליבת הקונצנזוס ("רמזור"): אוסף ציוני אשכולות (S_micro/S_vol/S_deriv/S_ai) עם יישור TTL במילישניות, מחשב QCS משוקלל עם היסטרזיס ומתחזק את `state:consensus:{TICKER}`. אינו שולח כוונות מסחר בעצמו. |
| [risk_engine.py](risk_engine.py) | לולאת ביצוע מונחית-אירועים: אימות אנומליות מול הקונצנזוס, קביעת גודל בשיטת fixed-fractional לפי מרחק הסטופ, טראנשים ל-`trading:orders`. ‏Cooldown, פירמידינג, הגנת Fat Finger, מגבלות תיק, kill switch. |
| [order_router.py](order_router.py) | ניתוב פקודות ושער לברוקר: קבלה מ-`trading:orders`, שליחה דרך האדפטר, עיבוד fills מ-`trading:executions`‏ (VWAP, ‏PnL ממומש). ‏Circuit Breaker ב-Lua, דדופליקציה לפי `(order_id, exec_id)`, מיזוגי OCC תחת הנעילה המשותפת, החלפת hard stop אטומית ושמירת פוזיציות סגורות. |
| [backtest_engine.py](backtest_engine.py) | ‏backtest דטרמיניסטי ("fast"): לוגיקת הליבה האמיתית בקריאות ישירות בלולאת async אחת, ‏Redis db מבודד, יירוט פקודות אל `OrderRouter` האמיתי; אשכולות לא פעילים מסומנים וה-QCS מנורמל. |
| [supervisor.py](supervisor.py) | מפקח משימות רקע: הרצת factories של קורוטינות לפי שם, הפעלה מחדש עם backoff אקספוננציאלי, התראות ל-`telemetry:alerts`, מרשם מצב ו-`cancel_all()` קואופרטיבי. |
| [metrics.py](metrics.py) | מטריקות backtest טהורות (Decimal, ללא I/O): ‏winrate, ‏profit factor, ‏expectancy, ‏Sharpe/Sortino פר-עסקה, ‏max drawdown, עקומת הון ודוח סופי בפורמט ה-API. |
| [pnl.py](pnl.py) | מתמטיקה טהורה של מחזור חיי הפוזיציה: PnL ממומש של החלק הנסגר (בניכוי עמלות) ובניית שורת `trading.positions`. |
| [volatility.py](volatility.py) | ‏fallback של תנודתיות ממומשת כשה-ATR חסר במטמון: PAPER — סטופ רחב וכניסה; LIVE — אין כניסה (fail-safe). פונקציות טהורות. |
| [derivatives.py](derivatives.py) | מתמטיקה טהורה של S_deriv מ-funding rate: מצבים `OFF`, ‏`BINARY_SHORT` (ההתנהגות הקודמת עם הטיית SHORT) ו-`SYMMETRIC_Z` (‏Z-score סימטרי). |
| [locks.py](locks.py) | מרשם תהליכי של נעילות `asyncio.Lock` משותפות פר-טיקר לכל כותבי מצב הפוזיציה; הגנה בין-תהליכית — `version_id` של OCC ב-Redis. |
| [clock.py](clock.py) | מקור יחיד ל"עכשיו": UTC אמיתי ב-LIVE/PAPER, זמן וירטואלי של השחזור ב-BACKTEST‏ (`set_virtual`/`reset`). |
| [backoff.py](backoff.py) | ‏backoff אקספוננציאלי טהור עם jitter‏ (`compute_delay`): השהיות reconnect עבור `redis_bus`, זרמי WS של Binance וה-supervisor. |
| [instrument_registry.py](instrument_registry.py) | שכבה דקה מעל `settings.INSTRUMENTS`: מקור אמת יחיד לטיקרים ולפרמטרים פר-טיקר, קריאת O(1) ללא I/O בנתיב החם. |

**קשרים מרכזיים:** ‏`redis_bus` הוא המארג המשותף (את מיזוג ה-OCC ב-Lua מפעילים `order_router` ו-`risk_engine` תחת הנעילה מ-`locks`); השרשרת: `fusion_hub` ← ‏`state:consensus:{T}` ← ‏`risk_engine` ← ‏`trading:orders` ← ‏`order_router`; שלושתם קוראים את `strategy_config` בזמן ריצה. ‏`backtest_engine` עושה שימוש חוזר ישיר ב-`fusion_hub`/`risk_engine`/`order_router`/`metrics` ומקבע זמן דרך `clock`. ‏`backoff` מזין את `redis_bus`, את ה-supervisor ואת אדפטר Binance; בריאות המשימות נחשפת ב-`/health`.

</div>

---

### Attribution

Documentation prepared with Claude (Anthropic). · Документация подготовлена с помощью Claude (Anthropic). · <span dir="rtl">התיעוד הוכן בסיוע Claude (Anthropic).</span>
