# Broker Adapters / Брокерские адаптеры / מתאמי ברוקר

## English

The adapters layer is the engine's only boundary with external brokers and exchanges. Every adapter inherits from the abstract contract [`BaseMarketAdapter`](base_market.py) and exposes **only normalized schemas** (see [`../schemas/market.py`](../schemas/market.py) and [`../schemas/trading.py`](../schemas/trading.py)): `NormalisedOrderBook` / `NormalisedTick` for market data, `ExecutionReport` for the private execution stream, `FundingEvent` / `OpenInterestEvent` for derivatives macro data. Order submission returns only the broker's acknowledgement — actual fills are tracked exclusively via `stream_executions`.

### Files

| File | Role |
| --- | --- |
| [`base_market.py`](base_market.py) | Abstract contract (ABC). Declares `connect` / `close`, market streams (`stream_orderbook`, `stream_trades`), the private `stream_executions`, derivatives streams (`stream_funding`, `stream_open_interest`), order execution (`execute_order`, `cancel_order`) and `get_account_state`. `warmup_instrument_cache` is deliberately **non-abstract** (no-op by default) so simulators and stubs are not forced to implement it. |
| [`binance.py`](binance.py) | Production Binance adapter — the engine's single integration point with the exchange. Detects Mainnet vs Testnet from the configured base URL. Market data over WebSocket: full top-20 order-book snapshots (`@depth20@100ms`, self-resyncing on reconnect), aggregated trades (`@aggTrade`), funding (`@markPrice`) and Open Interest (combined futures stream, valued in USD via mark price). Orders via signed REST (HMAC SHA256); private `ExecutionReport` events via the userDataStream WS API v3 on Mainnet or REST polling of `/api/v3/myTrades` on Testnet. All streams reconnect with exponential backoff ([`../core/backoff.py`](../core/backoff.py)). On cold start warms the Redis instrument cache (tick size / lot size). |
| [`paper_adapter.py`](paper_adapter.py) | Broker simulator for paper trading with a built-in matching engine. MARKET orders fill immediately at the latest price cached in Redis; STOP and LIMIT orders rest in an internal book matched against the live tick stream. The cost model mirrors the backtest: MARKET/STOP fill as **taker** (adverse slippage + taker fee), LIMIT fills as **maker** at the limit price with no slippage (maker fee). Fees/slippage default to `settings.BACKTEST_*`, so backtest and paper share a single pricing path. |
| [`tinkoff.py`](tinkoff.py) | Tinkoff Invest integration groundwork over gRPC. Implements L2 order-book and trade streams, the private trades stream (each fill is tagged `PARTIALLY_FILLED` so OrderRouter can accumulate volume and compute VWAP), `PostOrder` / `CancelOrder` with strict idempotency, and fail-fast environment isolation (the configured `TINKOFF_ACCOUNT_ID` must match an available account). The derivatives streams (`stream_funding`, `stream_open_interest`) are **not implemented yet**, so the class does not satisfy the full ABC contract and is not wired into the live engine. |

### Redis wiring

| Key / channel | Direction | Purpose |
| --- | --- | --- |
| `state:price:{TICKER}` | write (binance) | Latest trade price; read by the paper matching engine for MARKET fills. |
| `cache:recent_prices:{TICKER}` | write (binance) | Ring buffer of price samples for realized-volatility estimation (fallback stop when ATR is unavailable). |
| `cache:instrument:{TICKER}:tick_size` / `:lot_size` | write (binance) | Instrument specs warmed by `warmup_instrument_cache`; consumed by order sizing/validation. |
| `market_data:ticks` | subscribe (paper) | Live tick stream driving the internal matching engine (STOP/LIMIT triggers). |
| `trading:executions` | publish (paper) | Simulated fills as `ExecutionReport`, processed by OrderRouter exactly like live fills. Live fills from `stream_executions` are published to the same channel by the engine loop in [`../main.py`](../main.py). |

## Русский

Слой адаптеров — единственная граница движка с внешними брокерами и биржами. Каждый адаптер наследует абстрактный контракт [`BaseMarketAdapter`](base_market.py) и отдаёт наружу **только нормализованные схемы** (см. [`../schemas/market.py`](../schemas/market.py) и [`../schemas/trading.py`](../schemas/trading.py)): `NormalisedOrderBook` / `NormalisedTick` для рыночных данных, `ExecutionReport` для приватного потока исполнений, `FundingEvent` / `OpenInterestEvent` для макро-данных деривативов. Отправка ордера возвращает только подтверждение брокера — фактические исполнения отслеживаются исключительно через `stream_executions`.

### Файлы

| Файл | Роль |
| --- | --- |
| [`base_market.py`](base_market.py) | Абстрактный контракт (ABC). Объявляет `connect` / `close`, рыночные потоки (`stream_orderbook`, `stream_trades`), приватный `stream_executions`, потоки деривативов (`stream_funding`, `stream_open_interest`), исполнение ордеров (`execute_order`, `cancel_order`) и `get_account_state`. `warmup_instrument_cache` намеренно **не абстрактен** (no-op по умолчанию), чтобы симуляторы и заглушки не были обязаны его реализовывать. |
| [`binance.py`](binance.py) | Боевой адаптер Binance — единая точка подключения движка к бирже. Определяет среду (Mainnet / Testnet) по настроенному URL. Рыночные данные по WebSocket: полные снимки топ-20 стакана (`@depth20@100ms`, самовосстановление после реконнекта), агрегированные сделки (`@aggTrade`), funding (`@markPrice`) и Open Interest (комбинированный фьючерсный поток, оценка в USD через mark price). Ордера — через подписанный REST (HMAC SHA256); приватные `ExecutionReport` — через userDataStream WS API v3 на Mainnet или REST-поллинг `/api/v3/myTrades` на Testnet. Все потоки переподключаются с экспоненциальным backoff ([`../core/backoff.py`](../core/backoff.py)). На холодном старте прогревает кэш спецификаций инструментов в Redis (tick size / lot size). |
| [`paper_adapter.py`](paper_adapter.py) | Симулятор брокера для paper trading со встроенным matching engine. MARKET-ордера исполняются немедленно по последней цене из кэша Redis; STOP и LIMIT лежат во внутреннем стакане и сводятся по живому потоку тиков. Модель издержек повторяет бэктест: MARKET/STOP исполняются как **taker** (неблагоприятное проскальзывание + taker-комиссия), LIMIT — как **maker** по лимитной цене без проскальзывания (maker-комиссия). Комиссии/проскальзывание по умолчанию берутся из `settings.BACKTEST_*` — единый ценовой путь бэктеста и paper-режима. |
| [`tinkoff.py`](tinkoff.py) | Заготовка интеграции с Tinkoff Invest поверх gRPC. Реализованы потоки стакана L2 и сделок, приватный поток исполнений (каждое исполнение помечается `PARTIALLY_FILLED`, чтобы OrderRouter мог накапливать объём и считать VWAP), `PostOrder` / `CancelOrder` со строгой идемпотентностью и fail-fast изоляция сред (настроенный `TINKOFF_ACCOUNT_ID` должен совпасть с доступным счётом). Потоки деривативов (`stream_funding`, `stream_open_interest`) **пока не реализованы**, поэтому класс не закрывает полный контракт ABC и не подключён к боевому движку. |

### Связи через Redis

| Ключ / канал | Направление | Назначение |
| --- | --- | --- |
| `state:price:{TICKER}` | запись (binance) | Последняя цена сделки; читается matching engine paper-режима для исполнения MARKET. |
| `cache:recent_prices:{TICKER}` | запись (binance) | Кольцевой буфер цен для оценки реализованной волатильности (fallback-стоп при отсутствии ATR). |
| `cache:instrument:{TICKER}:tick_size` / `:lot_size` | запись (binance) | Спецификации инструмента из `warmup_instrument_cache`; используются при сайзинге/валидации ордеров. |
| `market_data:ticks` | подписка (paper) | Живой поток тиков, питающий внутренний matching engine (триггеры STOP/LIMIT). |
| `trading:executions` | публикация (paper) | Симулированные исполнения в виде `ExecutionReport`; OrderRouter обрабатывает их точно как боевые. Боевые исполнения из `stream_executions` публикует в тот же канал цикл движка в [`../main.py`](../main.py). |

<div dir="rtl">

## עברית

שכבת המתאמים היא הגבול היחיד של המנוע מול ברוקרים ובורסות חיצוניים. כל מתאם יורש מהחוזה המופשט <span dir="ltr">[`BaseMarketAdapter`](base_market.py)</span> ומחזיר כלפי חוץ **סכמות מנורמלות בלבד**: <span dir="ltr">`NormalisedOrderBook` / `NormalisedTick`</span> לנתוני שוק, <span dir="ltr">`ExecutionReport`</span> לזרם הביצועים הפרטי, <span dir="ltr">`FundingEvent` / `OpenInterestEvent`</span> לנתוני מאקרו של נגזרים. שליחת פקודה מחזירה רק אישור קבלה מהברוקר — ביצועים בפועל נעקבים אך ורק דרך <span dir="ltr">`stream_executions`</span>.

### קבצים

| קובץ | תפקיד |
| --- | --- |
| <span dir="ltr">[`base_market.py`](base_market.py)</span> | חוזה מופשט (ABC): חיבור/סגירה, זרמי שוק, זרם ביצועים פרטי, זרמי נגזרים, ביצוע וביטול פקודות ומצב חשבון. <span dir="ltr">`warmup_instrument_cache`</span> אינו מופשט בכוונה (no-op כברירת מחדל), כדי שסימולטורים לא יחויבו לממש אותו. |
| <span dir="ltr">[`binance.py`](binance.py)</span> | מתאם Binance ייצורי — נקודת החיבור היחידה של המנוע לבורסה. מזהה Mainnet / Testnet לפי ה-URL. נתוני שוק ב-WebSocket: ספר פקודות (<span dir="ltr">`@depth20@100ms`</span>), עסקאות (<span dir="ltr">`@aggTrade`</span>), funding ו-Open Interest. פקודות דרך REST חתום (HMAC SHA256); דוחות ביצוע פרטיים דרך userDataStream WS API v3 ב-Mainnet או REST polling ב-Testnet. כל הזרמים מתחברים מחדש עם backoff אקספוננציאלי, ובאתחול קר הוא מחמם את מטמון מפרטי המכשירים ב-Redis. |
| <span dir="ltr">[`paper_adapter.py`](paper_adapter.py)</span> | סימולטור ברוקר ל-paper trading עם matching engine מובנה: פקודות MARKET מתמלאות מיד לפי המחיר האחרון מ-Redis; פקודות STOP ו-LIMIT נשמרות בספר פנימי ומותאמות מול זרם הטיקים החי. מודל העלויות זהה לבקטסט: MARKET/STOP כ-taker (עם slippage לרעת העסקה ועמלת taker), LIMIT כ-maker במחיר הלימיט ללא slippage (עמלת maker). ברירות המחדל מגיעות מ-<span dir="ltr">`settings.BACKTEST_*`</span> — נתיב תמחור אחד לבקטסט ול-paper. |
| <span dir="ltr">[`tinkoff.py`](tinkoff.py)</span> | תשתית אינטגרציה ראשונית ל-Tinkoff Invest מעל gRPC: זרמי ספר פקודות ועסקאות, זרם ביצועים פרטי (כל ביצוע מתויג <span dir="ltr">`PARTIALLY_FILLED`</span>), שליחה/ביטול פקודות עם אידמפוטנטיות ובידוד סביבות fail-fast. זרמי הנגזרים **טרם מומשו**, ולכן המחלקה אינה סוגרת את חוזה ה-ABC המלא ואינה מחוברת למנוע החי. |

### חיווט Redis

| מפתח / ערוץ | כיוון | מטרה |
| --- | --- | --- |
| <span dir="ltr">`state:price:{TICKER}`</span> | כתיבה (binance) | מחיר עסקה אחרון; נקרא על ידי ה-matching engine של paper לביצוע MARKET. |
| <span dir="ltr">`cache:recent_prices:{TICKER}`</span> | כתיבה (binance) | באפר מעגלי של מחירים להערכת תנודתיות ממומשת. |
| <span dir="ltr">`cache:instrument:{TICKER}:tick_size` / `:lot_size`</span> | כתיבה (binance) | מפרטי מכשירים מחוממים על ידי <span dir="ltr">`warmup_instrument_cache`</span>. |
| <span dir="ltr">`market_data:ticks`</span> | מנוי (paper) | זרם הטיקים החי שמזין את ה-matching engine הפנימי. |
| <span dir="ltr">`trading:executions`</span> | פרסום (paper) | ביצועים מדומים כ-<span dir="ltr">`ExecutionReport`</span>; מעובדים על ידי OrderRouter בדיוק כמו ביצועים חיים. |

</div>

---

*Documentation prepared with the assistance of Claude (Anthropic). / Документация подготовлена при участии Claude (Anthropic). / <span dir="rtl">התיעוד הוכן בסיוע Claude (Anthropic).</span>*
