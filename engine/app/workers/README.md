# Background Workers / Фоновые воркеры / ‏workers ברקע

## English

The workers layer contains the engine's long-running background loops: persistence (write-behind flushers with dead-letter protection), position guarding (event-driven stop/take-profit/trailing), account and instrument synchronization, indicator computation and the audit trail. Workers talk to the rest of the system exclusively through the Redis bus ([`../core/redis_bus.py`](../core/redis_bus.py)) and asyncpg/TimescaleDB — never directly to each other.

### Files

| File | Role |
| --- | --- |
| [`db_flusher.py`](db_flusher.py) | `run_tick_flusher` — tick persistence via the **Write-Behind Caching** pattern. Accumulates ticks from `market_data:ticks` into batches (flush at 1000 ticks or 1 s idle) and bulk-inserts them into TimescaleDB via `bulk_save_ticks` ([`../db/repository.py`](../db/repository.py)). A bounded in-memory queue (10 000) sheds excess ticks under overload (OOM protection). When Postgres is down, batches are parked in the Redis dead-letter list `ticks` instead of being lost and re-inserted once the DB recovers; the final batch is preserved the same way on graceful shutdown. |
| [`telemetry_flusher.py`](telemetry_flusher.py) | `run_telemetry_flusher` — margin-telemetry flusher (same write-behind pattern). Listens to `telemetry:margin_audits`, batches raw payloads (50 records / 5 s) and bulk-loads them into `telemetry.margin_audit` via asyncpg `copy_records_to_table`, bypassing the ORM for throughput. Invalid payloads are dropped with a log entry so bad data never blocks valid data; on DB failure the raw payloads go to the Redis dead-letter list `telemetry`. |
| [`position_monitor.py`](position_monitor.py) | `PositionMonitor` — event-driven guardian of open positions. Subscribes to `market_data:ticks` and reacts to every price update without polling: enforces the virtual **stop-loss** (works even without ATR), an optional **take-profit** at an R/R multiple of initial risk, and an ATR-based **trailing stop** (symmetric or asymmetric winner/loser modes from [`../core/strategy_config.py`](../core/strategy_config.py)); supports pyramiding tranches. A background loop refreshes the active-ticker set from `state:position:*` every 2 s so irrelevant ticks are dropped instantly. All per-ticker processing runs under the shared position lock ([`../core/locks.py`](../core/locks.py)), which deduplicates concurrent close attempts — exactly one MARKET close order (flagged `cancel_protective_stop=True`) reaches the gateway. |
| [`account_monitor.py`](account_monitor.py) | `AccountBalanceSyncer` — every 10 s pulls the account state from the broker adapter, writes free margin to the hot key `state:account:free_margin` for the Risk Engine, computes the leverage ratio, flags margin-call risk against a configurable threshold (default 0.80) and publishes the metrics to `telemetry:margin_audits` for write-behind persistence. |
| [`instrument_syncer.py`](instrument_syncer.py) | `InstrumentSyncer` — periodic instrument-specification sync (lot size / tick size). Source of truth is the adapter's `warmup_instrument_cache`, which pulls specs from the exchange and warms `cache:instrument:{TICKER}:lot_size|tick_size`, protecting orders from `LOT_SIZE` / `PRICE_FILTER` rejections. Daily by default, drift-free interval loop, 30 s per-ticker timeout. |
| [`atr_worker.py`](atr_worker.py) | `ATRWorker` — self-contained ATR (Average True Range) computation. Every 10 s fetches 1-minute klines from the public Binance futures endpoint, computes True Range per Wilder's formula, averages with an SMA and refreshes `cache:atr:{TICKER}`, where the Risk Engine and `PositionMonitor` pick it up for volatility discounts, stop placement and trailing. No external indicator microservice needed. |
| [`audit_logger.py`](audit_logger.py) | `AuditLoggerWorker` — asynchronous plain-text audit logger (Event Sourcing). Subscribes to `telemetry:audit_log` and appends a detailed decision trail (timestamp, tag, ticker, indented raw-math dump) to a `.txt` file via non-blocking `aiofiles` writes. `TRAILING_STOP_UPDATE` events are debounced per ticker (`AUDIT_STOP_THROTTLE_SEC`) to suppress micro-move spam. Enabled via `ENABLE_AUDIT_LOGGER`. |

### Redis wiring

| Key / channel | Direction | Worker |
| --- | --- | --- |
| `market_data:ticks` | subscribe | db_flusher (persistence), position_monitor (price triggers) |
| `telemetry:margin_audits` | publish → subscribe | account_monitor → telemetry_flusher |
| `telemetry:audit_log` | subscribe | audit_logger (published by position_monitor, the microstructure service and the decision core) |
| `trading:orders` | publish | position_monitor (close / pyramiding orders consumed by OrderRouter) |
| `state:position:{TICKER}` | read/merge | position_monitor (`get_position_state`, `atomic_merge_position`) |
| `state:account:free_margin` | write | account_monitor (read by the Risk Engine) |
| `cache:atr:{TICKER}` | write / read | atr_worker writes, position_monitor and the Risk Engine read |
| `cache:instrument:{TICKER}:lot_size` / `:tick_size` | write (via adapter) | instrument_syncer |
| dead-letter lists `ticks`, `telemetry` | push / drain | db_flusher, telemetry_flusher (no data loss while the DB is down) |

## Русский

Слой воркеров — долгоживущие фоновые циклы движка: персистентность (write-behind-флашеры с dead-letter-защитой), сопровождение позиций (событийные стоп/тейк-профит/трейлинг), синхронизация счёта и инструментов, расчёт индикаторов и аудит-след. Воркеры общаются с остальной системой исключительно через шину Redis ([`../core/redis_bus.py`](../core/redis_bus.py)) и asyncpg/TimescaleDB — никогда напрямую друг с другом.

### Файлы

| Файл | Роль |
| --- | --- |
| [`db_flusher.py`](db_flusher.py) | `run_tick_flusher` — сохранение тиков по паттерну **Write-Behind Caching**. Накапливает тики из `market_data:ticks` в батчи (сброс при 1000 тиков или простое 1 с) и массово вставляет их в TimescaleDB через `bulk_save_ticks` ([`../db/repository.py`](../db/repository.py)). Ограниченная очередь в памяти (10 000) отбрасывает лишние тики при перегрузке (OOM-защита). При недоступности Postgres батчи не теряются, а откладываются в dead-letter-список Redis `ticks` и вставляются повторно после восстановления БД; финальный батч при graceful shutdown сохраняется так же. |
| [`telemetry_flusher.py`](telemetry_flusher.py) | `run_telemetry_flusher` — флашер маржинальной телеметрии (тот же write-behind-паттерн). Слушает `telemetry:margin_audits`, батчирует сырые payload'ы (50 записей / 5 с) и грузит их в `telemetry.margin_audit` через asyncpg `copy_records_to_table` в обход ORM ради пропускной способности. Невалидные payload'ы отбрасываются с записью в лог — плохие данные не блокируют хорошие; при сбое БД сырые payload'ы уходят в dead-letter-список `telemetry`. |
| [`position_monitor.py`](position_monitor.py) | `PositionMonitor` — событийный страж открытых позиций. Подписан на `market_data:ticks` и реагирует на каждое обновление цены без поллинга: контролирует виртуальный **стоп-лосс** (работает даже без ATR), опциональный **тейк-профит** по R/R-кратному изначальному риску и **трейлинг-стоп** на базе ATR (симметричный или асимметричный режимы winner/loser из [`../core/strategy_config.py`](../core/strategy_config.py)); поддерживает транши пирамидинга. Фоновый цикл раз в 2 с обновляет набор активных тикеров по `state:position:*`, поэтому чужие тики отбрасываются мгновенно. Обработка каждого тикера идёт под общим позиционным локом ([`../core/locks.py`](../core/locks.py)), который дедуплицирует конкурентные закрытия: до шлюза доходит ровно один закрывающий MARKET-ордер (с флагом `cancel_protective_stop=True`). |
| [`account_monitor.py`](account_monitor.py) | `AccountBalanceSyncer` — раз в 10 с забирает состояние счёта у адаптера брокера, пишет свободную маржу в горячий ключ `state:account:free_margin` для Risk Engine, считает плечо, помечает риск маржин-колла по настраиваемому порогу (по умолчанию 0.80) и публикует метрики в `telemetry:margin_audits` для write-behind-персистентности. |
| [`instrument_syncer.py`](instrument_syncer.py) | `InstrumentSyncer` — периодическая синхронизация спецификаций инструментов (lot size / tick size). Источник истины — `warmup_instrument_cache` адаптера: тянет спецификации с биржи и прогревает `cache:instrument:{TICKER}:lot_size|tick_size`, защищая ордера от отклонений по фильтрам `LOT_SIZE` / `PRICE_FILTER`. По умолчанию раз в сутки, цикл без дрейфа интервала, таймаут 30 с на тикер. |
| [`atr_worker.py`](atr_worker.py) | `ATRWorker` — автономный расчёт ATR (Average True Range). Каждые 10 с запрашивает минутные свечи с публичного фьючерсного эндпоинта Binance, считает True Range по классической формуле Уайлдера, усредняет по SMA и обновляет `cache:atr:{TICKER}`, откуда его забирают Risk Engine и `PositionMonitor` для дисконтов волатильности, постановки стопов и трейлинга. Внешний микросервис индикаторов не нужен. |
| [`audit_logger.py`](audit_logger.py) | `AuditLoggerWorker` — асинхронный текстовый аудит-логгер (Event Sourcing). Подписан на `telemetry:audit_log` и дописывает детальный след решений (метка времени, тег, тикер, отформатированный дамп сырой математики) в `.txt`-файл неблокирующими записями `aiofiles`. События `TRAILING_STOP_UPDATE` дебаунсятся по тикеру (`AUDIT_STOP_THROTTLE_SEC`) для подавления спама микро-сдвигов. Включается через `ENABLE_AUDIT_LOGGER`. |

### Связи через Redis

| Ключ / канал | Направление | Воркер |
| --- | --- | --- |
| `market_data:ticks` | подписка | db_flusher (персистентность), position_monitor (ценовые триггеры) |
| `telemetry:margin_audits` | публикация → подписка | account_monitor → telemetry_flusher |
| `telemetry:audit_log` | подписка | audit_logger (публикуют position_monitor, сервис микроструктуры и ядро решений) |
| `trading:orders` | публикация | position_monitor (закрытия/доливки; потребляет OrderRouter) |
| `state:position:{TICKER}` | чтение/merge | position_monitor (`get_position_state`, `atomic_merge_position`) |
| `state:account:free_margin` | запись | account_monitor (читает Risk Engine) |
| `cache:atr:{TICKER}` | запись / чтение | пишет atr_worker; читают position_monitor и Risk Engine |
| `cache:instrument:{TICKER}:lot_size` / `:tick_size` | запись (через адаптер) | instrument_syncer |
| dead-letter-списки `ticks`, `telemetry` | push / drain | db_flusher, telemetry_flusher (нет потери данных при недоступности БД) |

<div dir="rtl">

## עברית

שכבת ה-workers מכילה את לולאות הרקע ארוכות-החיים של המנוע: שמירת נתונים (‏flushers בדפוס write-behind עם הגנת dead-letter), ליווי פוזיציות (stop / take-profit / trailing מונחי-אירועים), סנכרון חשבון ומכשירים, חישוב אינדיקטורים ונתיב ביקורת (audit trail). ה-workers מתקשרים עם שאר המערכת אך ורק דרך אפיק ה-Redis ו-TimescaleDB — לעולם לא ישירות זה עם זה.

### קבצים

| קובץ | תפקיד |
| --- | --- |
| <span dir="ltr">[`db_flusher.py`](db_flusher.py)</span> | <span dir="ltr">`run_tick_flusher`</span> — שמירת טיקים לפי דפוס Write-Behind Caching: צובר טיקים מ-<span dir="ltr">`market_data:ticks`</span> לאצוות (1000 טיקים או שנייה של שקט) וטוען אותן ב-bulk ל-TimescaleDB. כאשר Postgres נופל, האצוות נשמרות ברשימת dead-letter בשם <span dir="ltr">`ticks`</span> ב-Redis ומוכנסות מחדש לאחר ההתאוששות; האצווה האחרונה נשמרת כך גם בכיבוי מסודר. |
| <span dir="ltr">[`telemetry_flusher.py`](telemetry_flusher.py)</span> | <span dir="ltr">`run_telemetry_flusher`</span> — ‏flusher של טלמטריית מרג'ין: מאזין ל-<span dir="ltr">`telemetry:margin_audits`</span>, צובר אצוות (50 רשומות / 5 שניות) וטוען אותן ל-<span dir="ltr">`telemetry.margin_audit`</span> דרך asyncpg <span dir="ltr">`copy_records_to_table`</span> תוך עקיפת ה-ORM. רשומות פגומות נזרקות עם רישום בלוג; בכשל DB ה-payloads הגולמיים נשמרים ב-dead-letter בשם <span dir="ltr">`telemetry`</span>. |
| <span dir="ltr">[`position_monitor.py`](position_monitor.py)</span> | <span dir="ltr">`PositionMonitor`</span> — שומר פוזיציות מונחה-אירועים: מאזין לזרם הטיקים ואוכף ללא polling את ה-stop-loss הווירטואלי (גם ללא ATR), take-profit אופציונלי לפי יחס R/R ו-trailing stop מבוסס ATR (מצב סימטרי או אסימטרי). כל העיבוד רץ תחת מנעול הפוזיציה המשותף, שמבטיח שפקודת סגירה אחת בדיוק מגיעה ל-gateway. |
| <span dir="ltr">[`account_monitor.py`](account_monitor.py)</span> | <span dir="ltr">`AccountBalanceSyncer`</span> — כל 10 שניות מסנכרן את יתרת החשבון מהברוקר אל <span dir="ltr">`state:account:free_margin`</span> עבור ה-Risk Engine, מחשב מינוף, מסמן סיכון margin call ומפרסם מטריקות ל-<span dir="ltr">`telemetry:margin_audits`</span>. |
| <span dir="ltr">[`instrument_syncer.py`](instrument_syncer.py)</span> | <span dir="ltr">`InstrumentSyncer`</span> — סנכרון תקופתי (יומי) של מפרטי מכשירים (lot size / tick size) דרך <span dir="ltr">`warmup_instrument_cache`</span> של המתאם, המגן על פקודות מדחייה לפי הפילטרים <span dir="ltr">`LOT_SIZE` / `PRICE_FILTER`</span>. |
| <span dir="ltr">[`atr_worker.py`](atr_worker.py)</span> | <span dir="ltr">`ATRWorker`</span> — חישוב עצמאי של ATR: כל 10 שניות שולף נרות דקה מהבורסה, מחשב True Range לפי נוסחת Wilder וכותב את התוצאה ל-<span dir="ltr">`cache:atr:{TICKER}`</span> עבור ה-Risk Engine וה-PositionMonitor. |
| <span dir="ltr">[`audit_logger.py`](audit_logger.py)</span> | <span dir="ltr">`AuditLoggerWorker`</span> — לוגר ביקורת טקסטואלי אסינכרוני (Event Sourcing): מאזין ל-<span dir="ltr">`telemetry:audit_log`</span> וכותב תיעוד החלטות מפורט לקובץ טקסט, עם debounce לעדכוני trailing stop. |

### חיווט Redis

| מפתח / ערוץ | כיוון | Worker |
| --- | --- | --- |
| <span dir="ltr">`market_data:ticks`</span> | מנוי | db_flusher, position_monitor |
| <span dir="ltr">`telemetry:margin_audits`</span> | פרסום ← מנוי | מפרסם: account_monitor; מאזין: telemetry_flusher |
| <span dir="ltr">`telemetry:audit_log`</span> | מנוי | audit_logger |
| <span dir="ltr">`trading:orders`</span> | פרסום | position_monitor (נצרך על ידי OrderRouter) |
| <span dir="ltr">`state:position:{TICKER}`</span> | קריאה/מיזוג | position_monitor |
| <span dir="ltr">`state:account:free_margin`</span> | כתיבה | account_monitor |
| <span dir="ltr">`cache:atr:{TICKER}`</span> | כתיבה / קריאה | כותב: atr_worker; קוראים: position_monitor, Risk Engine |
| רשימות dead-letter <span dir="ltr">`ticks`</span>, <span dir="ltr">`telemetry`</span> | push / drain | db_flusher, telemetry_flusher |

</div>

---

*Documentation prepared with the assistance of Claude (Anthropic). / Документация подготовлена при участии Claude (Anthropic). / <span dir="rtl">התיעוד הוכן בסיוע Claude (Anthropic).</span>*
