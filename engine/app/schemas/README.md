# `app/schemas` — Pydantic Data Contracts

## English

Pydantic models shared by every component of the engine — the common data vocabulary of the pipeline. All monetary/quantitative fields are `Decimal` (never float), and every `datetime` field is normalized to UTC by `ensure_utc` validators (naive timestamps are assumed UTC, aware ones are converted).

### [`market.py`](market.py) — market data

| Model | Role |
|---|---|
| `PriceLevel` | A single price/quantity level of the order book. |
| `NormalisedOrderBook` | Normalized order-book snapshot from the high-frequency WS channel (`update_id`, bid/ask ladders). |
| `NormalisedTick` | Normalized anonymized trade (tick / aggregated trade); feeds CVD delta computation and volume profiles. |
| `FundingEvent` | Funding-rate event of a futures contract (REST poller or dedicated WS channel). |
| `OpenInterestEvent` | Open-interest change event; base input for OI Momentum in the derivatives cluster. |
| `MacroState` | Consolidated per-ticker macro snapshot, stateless and synchronized via Redis: the volume-profile cluster (VWAP, VPOC, VAH/VAL, TWAP deviation → `S_vol`) and the derivatives cluster (funding rate, OI momentum, spot-perp basis, liquidation cascade intensity, options GEX → `S_deriv`). Consumed by the DataFusionHub within a single event-loop tick. |

### [`trading.py`](trading.py) — trading domain

| Model | Role |
|---|---|
| `TradeIntent` | Output of the Data Fusion Hub. Carries the QCS consensus matrix: composite `qcs_score` plus per-cluster components `s_micro` / `s_vol` / `s_deriv` / `s_ai`, all clamped to `[-1.0, 1.0]`; references to the confirming micro-anomaly and macro context; `hist_winrate_prediction` as a probability input reserved for future Kelly-style sizing (the current Risk Engine sizes fixed-fractionally and does not consume it). Position sizing itself is delegated to the Risk Engine. |
| `Order` | Broker-gateway payload (order routing). Always carries an **idempotency key** (UUID by default); `cancel_protective_stop` marks a closing order that must first synchronously cancel the broker-side catastrophic stop, ruling out a double trigger of stop + close. |
| `Position` | Risk & Position Engine state, enriched with sizing telemetry: `applied_kelly_fraction`, `volatility_discount`, `max_capital_risk_usd`, initial/trailing stop-loss levels, `realized_pnl`. |
| `ExecutionReport` | Broker fill report; deduplicated by the `(order_id, exec_id)` pair to prevent double-counting on retries. |

Shared enums (`TradingEnvironment` LIVE/PAPER/BACKTEST, `OrderSide`, `OrderType`, `OrderStatus`, `PositionStatus`) mirror the DB-level types.

### [`ai.py`](ai.py) — sentiment signals (the S_ai component)

- `ExtractedFact` — a single fact stripped of emotional coloring (`metric_name` + `metric_value`).
- `MarketSentiment` — the structured LLM response with the news assessment: the list of zero-emotion facts, `fundamental_score` and `sentiment_score` in `[-1.0, 1.0]`, the `is_material` materiality flag, `macro_regime_tags` (e.g. `high_inflation`, `risk_on`) and the recommended `allowed_direction` (LONG/SHORT/BOTH/NONE). Must be validated through the `instructor` library — parsing free-form LLM text with regex is forbidden.

---

## Русский

Pydantic-модели, общие для всех компонентов движка — единый словарь данных конвейера. Все денежные/количественные поля — `Decimal` (никогда float), все `datetime` нормализуются к UTC валидаторами `ensure_utc`.

### [`market.py`](market.py) — рыночные данные

- `PriceLevel` — уровень цены/объёма в стакане.
- `NormalisedOrderBook` — нормализованный снимок стакана из высокочастотного WS-канала.
- `NormalisedTick` — нормализованная обезличенная сделка (тик / aggregated trade); питает расчёт CVD и объёмные профили.
- `FundingEvent` / `OpenInterestEvent` — метрики деривативов (funding rate, открытый интерес; вход для OI Momentum).
- `MacroState` — консолидированное макросостояние по тикеру, stateless, синхронизируется через Redis: кластер пространства и объёма (VWAP, VPOC, VAH/VAL, отклонение от TWAP → `S_vol`) и кластер деривативов (funding, OI momentum, базис спот-фьючерс, интенсивность каскадных ликвидаций, Options GEX → `S_deriv`). Используется DataFusionHub внутри одного тика Event Loop.

### [`trading.py`](trading.py) — торговый домен

- `TradeIntent` — выход Data Fusion Hub: композитный `qcs_score` и покластерные компоненты `s_micro` / `s_vol` / `s_deriv` / `s_ai` в диапазоне `[-1.0, 1.0]`, ссылки на подтверждающую микро-аномалию и макро-контекст, `hist_winrate_prediction` — вероятностный вход, зарезервированный под будущий Kelly-сайзинг (текущий Risk Engine сайзит fixed-fractional и это поле не использует; сам сайзинг делегирован Risk Engine).
- `Order` — полезная нагрузка для шлюза брокера: обязательный **ключ идемпотентности** (UUID), флаг `cancel_protective_stop` — закрывающий ордер сначала синхронно снимает брокерский катастрофический стоп, исключая двойное срабатывание «стоп + закрытие».
- `Position` — состояние Risk & Position Engine с телеметрией сайзинга (`applied_kelly_fraction`, `volatility_discount`, риск в USD, стартовый и трейлинг стоп-лосс, `realized_pnl`).
- `ExecutionReport` — отчёт брокера об исполнении; дедупликация по паре `(order_id, exec_id)` защищает от двойного учёта при ретраях.

Общие enum-ы (`TradingEnvironment`, `OrderSide`, `OrderType`, `OrderStatus`, `PositionStatus`) зеркалируют типы уровня БД.

### [`ai.py`](ai.py) — сигналы сентимента (компонент S_ai)

- `ExtractedFact` — один факт без эмоциональной окраски.
- `MarketSentiment` — структурированный ответ LLM: список «сухих» фактов, `fundamental_score` и `sentiment_score` в `[-1.0, 1.0]`, флаг значимости `is_material`, теги макро-режима и рекомендуемое направление `allowed_direction`. Валидация строго через библиотеку `instructor`; парсинг свободного текста регэкспами запрещён.

---

<div dir="rtl">

## עברית

מודלי Pydantic המשותפים לכל רכיבי המנוע — אוצר המילים האחיד של צינור הנתונים. כל השדות הכספיים הם `Decimal`, וכל שדות הזמן מנורמלים ל-UTC באמצעות ולידטורים.

- **[`market.py`](market.py)** — נתוני שוק: `NormalisedOrderBook` (תמונת ספר פקודות מערוץ WS), ‏`NormalisedTick` (עסקה מנורמלת המזינה CVD ופרופילי נפח), `FundingEvent` ו-`OpenInterestEvent` (מדדי נגזרים), ו-`MacroState` — תמונת מאקרו מאוחדת לכל טיקר, המסונכרנת דרך Redis, שממנה DataFusionHub גוזר את הציונים `S_vol` ו-`S_deriv`.
- **[`trading.py`](trading.py)** — תחום המסחר: `TradeIntent` (פלט ה-Data Fusion Hub עם מטריצת הקונצנזוס QCS: ‏`qcs_score` ורכיבי האשכולות `s_micro`/`s_vol`/`s_deriv`/`s_ai`), ‏`Order` (‏payload לשער הברוקר עם **מפתח אידמפוטנטיות** חובה ודגל `cancel_protective_stop` למניעת סגירה כפולה), `Position` (מצב מנוע הסיכון עם טלמטריית sizing לפי Kelly) ו-`ExecutionReport` (דוח ביצוע עם דה-דופליקציה לפי `(order_id, exec_id)`).
- **[`ai.py`](ai.py)** — אותות סנטימנט (רכיב `S_ai`): ‏`ExtractedFact` (עובדה בודדת ללא גוון רגשי) ו-`MarketSentiment` — תשובת LLM מובנית עם ציוני יסוד וסנטימנט בטווח `[-1.0, 1.0]`, דגל מהותיות, תגי משטר מאקרו וכיוון מסחר מומלץ. הוולידציה נעשית אך ורק דרך ספריית `instructor`.

</div>

---

*Attribution: documentation written with the help of Claude (Anthropic). / Документация подготовлена с помощью Claude (Anthropic).*
