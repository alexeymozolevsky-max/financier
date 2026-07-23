# `engine/tests` — Test Suite

## English

### How the tests are built

- **pytest + pytest-asyncio**, `asyncio_mode = auto` (see [`../pytest.ini`](../pytest.ini)) — async tests need no decorators.
- **Real Redis, isolated db=15.** The suite runs against the same Redis instance the application uses, but on database 15 ([`conftest.py`](conftest.py)): this gives **genuine Lua-script semantics** (OCC merge with `expected_version`, Circuit Breaker) instead of an emulator, while staying fully isolated from live application state (db=0). The `redis_client` fixture flushes db=15 before and after every test, wires the client into the global `redis_bus`, and resets the per-ticker lock registry (an `asyncio.Lock` cannot cross event loops between tests).
- **Config isolation.** An autouse fixture resets the global `strategy_config` singleton to defaults before and after each test, so config set by one test never leaks into the next.
- **No Postgres in unit tests** (project convention): persistence calls are mocked; the real `INSERT` into `trading.positions` is exercised by live runs on history, not by units. CI provides only a dummy `DATABASE_URL`.
- **Production-path philosophy.** Instead of duplicating formulas, tests drive the *real* code paths — `RiskEngine._process_intent`, `DataFusionHub._evaluate_and_gate`, `OrderRouter._apply_fill` / `handle_execution_report`, `PositionMonitor._process_position` — and pin settings with `monkeypatch` so expected numbers do not depend on `.env`. Pure math (metrics, volatility, volume profile, matching) is tested directly with hand-verified numbers.

### Map of test files by theme

| Theme | Files | What is covered |
|---|---|---|
| Infrastructure & resilience | [`test_infra.py`](test_infra.py), [`test_resilience.py`](test_resilience.py) | Realized volatility, OCC merge Lua (version conflict → -1, blind merge), execution dedup, price ring buffer; exponential backoff, Pub/Sub resubscription, dead-letter buffers, `TaskSupervisor`. |
| QCS consensus | [`test_fusion_hub.py`](test_fusion_hub.py), [`test_fusion_config.py`](test_fusion_config.py) | Weight normalization over active clusters, LONG/SHORT/NEUTRAL gate around the 0.65 threshold; score clipping, custom weights, gate hysteresis (anti-whipsaw). |
| Microstructure signals | [`test_microstructure.py`](test_microstructure.py), [`test_strategy_signals.py`](test_strategy_signals.py) | CVD accumulation/threshold, OFI for all three price cases, wall detection, S_micro signs; configurable sign modes (MOMENTUM/CONTRARIAN/REGIME), OFI/wall polarity, per-ticker thresholds. |
| Volume profile | [`test_volume_profiler.py`](test_volume_profiler.py) | VWAP, VPOC, VAH/VAL, the S_vol score, tick-size quantization (pure math). |
| Derivatives | [`test_funding_deriv.py`](test_funding_deriv.py) | The funding-rate S_deriv signal in all three modes (OFF / BINARY_SHORT / SYMMETRIC_Z). |
| Risk engine | [`test_risk_sizing.py`](test_risk_sizing.py), [`test_risk_guards.py`](test_risk_guards.py), [`test_portfolio_risk.py`](test_portfolio_risk.py), [`test_cost_floor.py`](test_cost_floor.py) | Sizing from the stop, volatility discount, Fat Finger, tick/lot quantization; ATR-fallback (PAPER wide stop vs LIVE fail-safe block); per-ticker capital slices, concurrent-position and portfolio-exposure caps; cost-based stop floor and cost-aware entry gates. |
| Exits & position management | [`test_exits.py`](test_exits.py) | Counter-signal modes (HOLD/CASHOUT), pyramiding gate, asymmetric/symmetric trailing, take-profit. |
| Order execution | [`test_order_router_fills.py`](test_order_router_fills.py), [`test_execution_defects.py`](test_execution_defects.py), [`test_position_lifecycle_pnl.py`](test_position_lifecycle_pnl.py) | VWAP fill accounting, ACCUMULATING→OPEN transition; defect classes: ghost-stop, ExecutionReport idempotency, double close, state races; realized-PnL math and the reduce/close branch. |
| Backtest | [`test_backtest_matching.py`](test_backtest_matching.py), [`test_backtest_e2e.py`](test_backtest_e2e.py), [`test_metrics.py`](test_metrics.py) | Slippage/commissions, STOP_MARKET triggers, single-shot stop on a gap; E2E determinism on an injected tick series (two runs → identical metrics, a real closed trade); pure metric functions with hand-verified numbers. |
| Configuration | [`test_strategy_config.py`](test_strategy_config.py), [`test_instrument_registry.py`](test_instrument_registry.py) | Defaults = the `phaseA` preset, `legacy` preset deltas, self-describing schema completeness, forward-compatible merge, Redis bootstrap; instrument registry defaults and capital allocation. |
| Shared helpers | [`_helpers.py`](_helpers.py) | `RecordingAdapter` (records execute/cancel order, simulates failures and hangs), `base_position_state` (position-hash template with the OCC version field). |

### How to run

**In the container** (Redis and env vars already wired by [`../../docker-compose.yml`](../../docker-compose.yml)):

```bash
docker compose exec engine python -m pytest
```

**Locally:** Python 3.12, `pip install -r requirements-dev.txt`, a reachable Redis, and the env vars required by `Settings` at import time (`ENVIRONMENT`, `REDIS_URL`, `DATABASE_URL`, `BROKER_API_KEY`, `MARKET_DATA_URL` — Postgres/broker values may be dummies), then `pytest tests -q`.

**In CI** ([`../../.github/workflows/ci.yml`](../../.github/workflows/ci.yml)): a `redis:7-alpine` service container with a healthcheck, dummy env vars, then the quality gate — `ruff check app tests` → `mypy` → `pytest tests -q` on Python 3.12.

---

## Русский

### Как устроены тесты

- **pytest + pytest-asyncio**, `asyncio_mode = auto` ([`../pytest.ini`](../pytest.ini)) — async-тестам не нужны декораторы.
- **Реальный Redis на изолированной db=15** ([`conftest.py`](conftest.py)): честная семантика Lua-скриптов (OCC-merge с `expected_version`, Circuit Breaker), а не эмулятор; полная изоляция от боевого стейта (db=0); `FLUSHDB` до и после каждого теста; фикстура `redis_client` подменяет клиент в глобальном `redis_bus` и сбрасывает реестр локов по тикерам (`asyncio.Lock` нельзя переносить между event loop-ами).
- **Изоляция конфига**: autouse-фикстура сбрасывает глобальный singleton `strategy_config` к дефолтам до и после каждого теста.
- **Юнит-тесты не трогают Postgres** (конвенция проекта): персистенция мокается, реальный `INSERT` в `trading.positions` проверяется живым прогоном на истории. В CI `DATABASE_URL` — заглушка.
- **Философия боевого пути**: вместо дублирования формул тесты гоняют реальный код (`RiskEngine._process_intent`, `DataFusionHub._evaluate_and_gate`, `OrderRouter._apply_fill`, `PositionMonitor._process_position`) с зафиксированными через `monkeypatch` настройками, чтобы контрольные числа не зависели от `.env`. Чистая математика (метрики, волатильность, объёмный профиль, матчер) тестируется напрямую, числа сверены вручную.

### Карта тестовых файлов по темам

- **Инфраструктура и устойчивость** — `test_infra.py`, `test_resilience.py`: волатильность, OCC-merge, дедупликация исполнений, кольцевой буфер; backoff, переподписка Pub/Sub, dead-letter, супервизор задач.
- **Консенсус QCS** — `test_fusion_hub.py`, `test_fusion_config.py`: нормализация весов, вентиль LONG/SHORT/NEUTRAL у порога 0.65, клиппинг, кастомные веса, гистерезис.
- **Сигналы микроструктуры** — `test_microstructure.py`, `test_strategy_signals.py`: CVD, OFI, плиты, знаки S_micro и конфигурируемые режимы/пороги.
- **Объёмный профиль** — `test_volume_profiler.py`: VWAP, VPOC, VAH/VAL, S_vol (чистая математика).
- **Деривативы** — `test_funding_deriv.py`: S_deriv из funding во всех трёх режимах.
- **Риск-движок** — `test_risk_sizing.py`, `test_risk_guards.py`, `test_portfolio_risk.py`, `test_cost_floor.py`: сайзинг от стопа, дисконт волатильности, Fat Finger, ATR-fallback (PAPER/LIVE), портфельные лимиты, пол стопа от издержек.
- **Выходы** — `test_exits.py`: HOLD/CASHOUT, пирамидинг, асимметричный/симметричный трейлинг, take-profit.
- **Исполнение** — `test_order_router_fills.py`, `test_execution_defects.py`, `test_position_lifecycle_pnl.py`: VWAP-учёт филлов, ghost-stop, идемпотентность, двойное закрытие, гонки стейта, realized PnL.
- **Бэктест** — `test_backtest_matching.py`, `test_backtest_e2e.py`, `test_metrics.py`: матчер (проскальзывание/комиссии/стопы/гэпы), E2E-детерминизм на инжектированной серии тиков, чистые метрики.
- **Конфигурация** — `test_strategy_config.py`, `test_instrument_registry.py`: дефолты = пресет `phaseA`, дельты пресета `legacy`, полнота схемы, форвард-совместимый merge, реестр инструментов.
- **Хелперы** — `_helpers.py`: `RecordingAdapter`, `base_position_state`.

### Как запускать

- **В контейнере**: `docker compose exec engine python -m pytest` (Redis и переменные окружения уже настроены compose-файлом).
- **Локально**: Python 3.12, `pip install -r requirements-dev.txt`, доступный Redis и переменные `ENVIRONMENT`, `REDIS_URL`, `DATABASE_URL`, `BROKER_API_KEY`, `MARKET_DATA_URL` (значения для Postgres/брокера могут быть заглушками), затем `pytest tests -q`.
- **В CI** ([`../../.github/workflows/ci.yml`](../../.github/workflows/ci.yml)): сервис-контейнер `redis:7-alpine` с healthcheck, заглушки env, quality gate: `ruff` → `mypy` → `pytest` на Python 3.12.

---

<div dir="rtl">

## עברית

### איך הבדיקות בנויות

- ‏**pytest + pytest-asyncio** במצב `asyncio_mode = auto` ‏([`../pytest.ini`](../pytest.ini)).
- ‏**Redis אמיתי על בסיס נתונים מבודד db=15** ‏([`conftest.py`](conftest.py)): סמנטיקת Lua אמיתית (OCC-merge, ‏Circuit Breaker) ולא אמולטור; בידוד מלא ממצב האפליקציה החיה (db=0); ‏`FLUSHDB` לפני ואחרי כל בדיקה; ה-fixture ‏`redis_client` מחליף את הלקוח ב-`redis_bus` הגלובלי ומאפס את רישום הנעילות.
- ‏fixture אוטומטי מאפס את קונפיגורציית האסטרטגיה הגלובלית בין בדיקות; בדיקות יחידה **אינן נוגעות ב-Postgres** (מוסכמת הפרויקט) — שמירת הנתונים מוחלפת ב-mock, וה-INSERT האמיתי נבדק בהרצה חיה על היסטוריה.
- הפילוסופיה: במקום לשכפל נוסחאות, הבדיקות מריצות את **קוד הפרודקשן האמיתי** (`_process_intent`, ‏`_evaluate_and_gate`, ‏`_apply_fill` ועוד) עם הגדרות מקובעות, ומתמטיקה טהורה נבדקת ישירות עם ערכים שאומתו ידנית.

### מפת קבצי הבדיקות לפי נושא

תשתית ועמידות (`test_infra.py`, ‏`test_resilience.py`); קונצנזוס QCS ‏(`test_fusion_hub.py`, ‏`test_fusion_config.py`); אותות מיקרו-מבנה (`test_microstructure.py`, ‏`test_strategy_signals.py`); פרופיל נפח (`test_volume_profiler.py`); נגזרים (`test_funding_deriv.py`); מנוע סיכון (`test_risk_sizing.py`, ‏`test_risk_guards.py`, ‏`test_portfolio_risk.py`, ‏`test_cost_floor.py`); יציאות (`test_exits.py`); ביצוע פקודות (`test_order_router_fills.py`, ‏`test_execution_defects.py`, ‏`test_position_lifecycle_pnl.py`); בקטסט (`test_backtest_matching.py`, ‏`test_backtest_e2e.py`, ‏`test_metrics.py`); תצורה (`test_strategy_config.py`, ‏`test_instrument_registry.py`); עזרי בדיקה (`_helpers.py`).

### איך מריצים

- **בתוך הקונטיינר**: ‏`docker compose exec engine python -m pytest`.
- **מקומית**: ‏Python 3.12, ‏`pip install -r requirements-dev.txt`, ‏Redis זמין ומשתני הסביבה הנדרשים (`ENVIRONMENT`, ‏`REDIS_URL`, ‏`DATABASE_URL`, ‏`BROKER_API_KEY`, ‏`MARKET_DATA_URL` — ערכי Postgres/ברוקר יכולים להיות דמה), ואז `pytest tests -q`.
- **ב-CI** ‏([`../../.github/workflows/ci.yml`](../../.github/workflows/ci.yml)): קונטיינר שירות `redis:7-alpine`, משתני דמה, ושער איכות: ‏`ruff` ← ‏`mypy` ← ‏`pytest` על Python 3.12.

</div>

---

*Attribution: documentation written with the help of Claude (Anthropic). / Документация подготовлена с помощью Claude (Anthropic).*
