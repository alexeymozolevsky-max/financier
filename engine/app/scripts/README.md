# `app/scripts` — Offline Tooling (ETL, Embeddings, Backtest CLI)

## English

Standalone entry points that run outside the live trading loop: bulk history import, knowledge-base generation, and the deterministic backtest CLI.

### [`historical_importer.py`](historical_importer.py) — Binance aggTrades ETL

Bulk-loads historical HFT data (monthly aggTrades archives from `data.binance.vision`) directly into the `market_data.ticks` hypertable — no ORM.

- **Streaming pipeline:** async chunked download → ZIP extraction and CSV parsing in worker threads (`asyncio.to_thread`, the event loop stays free) → rows normalized to BIGINT fixed-point (×10^8, matching the [`../db/models.py`](../db/models.py) schema) → chunks of 100 000 rows (OOM guard).
- **Idempotent load:** binary COPY into a `TEMP` staging table, then `INSERT … ON CONFLICT DO NOTHING` — PK duplicates are silently skipped, so any month can be re-imported safely (re-runs, archive data overlapping the live feed).
- **Resume via checkpoints:** fully imported `(ticker, year, month)` combinations are recorded in `market_data.import_checkpoints`; an interrupted run resumes at the right month without re-downloading. A month interrupted mid-way is *not* checkpointed and is reprocessed idempotently.
- Fail-fast warning when launched with `ENVIRONMENT=LIVE` (historical data could mix with the live stream). Configured via the `DATABASE_URL` env var; the `__main__` block imports a ticker range (default `BTCUSDT`).

### [`embeddings_generator.py`](embeddings_generator.py) — historical-pattern knowledge base

Offline worker that builds the retrieval base for historical patterns in pgvector:

1. Slides over the tick history in TimescaleDB via **server-side cursors** (RAM-safe), aggregating ticks into 1-hour buckets on the DB side (`time_bucket`).
2. Simulates QCS macro-states: an impulse candle (>0.5 % move) acts as a strong `S_vol` surrogate (LONG/SHORT); market noise is skipped.
3. Labels each pattern by a **24 h forward look-ahead**: which was hit first — Take Profit 1.5 % (`WIN`) or Stop Loss 1.0 % (`LOSS`); no target within 24 h counts as a time-based `LOSS`.
4. Renders a semantic text description, obtains a **1536-dim embedding** from the OpenAI Embeddings API (`text-embedding-3-small`, batches of 500), and bulk-inserts vectors with metadata into `ai_context.historical_patterns` with an **HNSW index** for real-time cosine-similarity search.

Requires `OPENAI_API_KEY` (fail-fast if missing) and `DATABASE_URL`.

### [`run_backtest.py`](run_backtest.py) — deterministic backtest CLI

Replays history from `market_data.ticks` through the **real trading core** (faithful reuse — no parallel "backtest-only" logic), computes strategy-quality metrics (Sharpe, Sortino, max drawdown, winrate, profit factor, expectancy, equity curve) and writes a JSON report.

The script forces `ENVIRONMENT=BACKTEST` **before** importing the app config: real orders are impossible, state lives in an isolated Redis db, and a fail-fast check (plus an engine-side re-check) guards against running in the live environment.

```bash
docker compose exec engine \
    python -m app.scripts.run_backtest --ticker BTCUSDT --from 2024-01 --to 2024-03 --capital 10000
```

Key arguments:

| Argument | Meaning |
|---|---|
| `--from` / `--to` | Period bounds: `--from` **inclusive**, `--to` **exclusive**. Formats `YYYY-MM` (1st of month, 00:00 UTC) or `YYYY-MM-DD`; `--from 2024-01 --to 2024-03` covers Jan + Feb. |
| `--preset` | Strategy base: `phaseA` (current default fixes) or `legacy` (old behavior, for baseline reproduction). |
| `--config` | Path to a JSON with `StrategyConfig` fields — overrides applied **on top of** the preset. |
| `--capital`, `--out` | Start capital (USD) and report path (default `backtest_<ticker>_<from>_<to>.json`). |
| Realism knobs | `--slippage-bps`, `--taker-fee`, `--maker-fee`, `--lot-size`, `--tick-size`, `--atr-period`, `--cvd-threshold`, `--redis-db`, `--macro-every-sec` (1 = maximum fidelity; higher = faster long runs). |

Prints a human-readable summary (with a warning if an open position remains at period end — unrealized, excluded from metrics) and saves the full JSON report.

### [`_oos_compare.py`](_oos_compare.py) — report comparator

One-off analyzer of backtest JSON reports: prints trades/winrate/expectancy/profit factor/total PnL plus the **realized R/R** (`avg_win / |avg_loss|`) and the **breakeven winrate** implied by it. Used to compare strategy presets (`legacy` vs `phaseA`) on out-of-sample periods.

```bash
python -m app.scripts._oos_compare legacy:report_a.json phaseA:report_b.json
```

---

## Русский

Автономные точки входа вне живого торгового контура: массовый импорт истории, генерация базы знаний и CLI детерминированного бэктеста.

### [`historical_importer.py`](historical_importer.py) — ETL Binance aggTrades

Массовая загрузка исторических HFT-данных (месячные архивы aggTrades с `data.binance.vision`) напрямую в гипертаблицу `market_data.ticks`, без ORM:

- потоковое скачивание; распаковка ZIP и парсинг CSV в worker-потоках (`asyncio.to_thread`) — event loop свободен; нормализация в BIGINT fixed-point (×10^8, строго по схеме [`../db/models.py`](../db/models.py)); чанки по 100 000 строк (защита от OOM);
- **идемпотентная заливка**: бинарный COPY во временную staging-таблицу, затем `INSERT … ON CONFLICT DO NOTHING` — дубликаты PK молча пропускаются, любой месяц можно перезаливать;
- **возобновление через чекпойнты**: полностью залитые месяцы фиксируются в `market_data.import_checkpoints`; прерванный запуск продолжается с нужного месяца без повторного скачивания;
- предупреждение fail-fast при запуске в `ENVIRONMENT=LIVE`.

### [`embeddings_generator.py`](embeddings_generator.py) — база знаний исторических паттернов

Оффлайн-воркер: проходит историю тиков **server-side курсорами**, агрегирует в часовые бакеты на стороне БД, симулирует QCS-состояния (импульсная свеча >0,5 % — суррогат сильного `S_vol`), размечает исход **на горизонте 24 часов вперёд** (Take Profit 1,5 % → `WIN` против Stop Loss 1,0 % → `LOSS`; без цели за 24 ч — `LOSS` по времени), строит семантический текст, получает **1536-мерный эмбеддинг** через OpenAI Embeddings API (`text-embedding-3-small`) и заливает векторы с метаданными в `ai_context.historical_patterns` (**HNSW-индекс** под cosine similarity). Требует `OPENAI_API_KEY` (fail-fast).

### [`run_backtest.py`](run_backtest.py) — CLI детерминированного бэктеста

Воспроизводит историю из `market_data.ticks` через **реальное торговое ядро** (без параллельной «бэктест-логики»), считает метрики (Sharpe/Sortino/maxDD/winrate/profit factor/expectancy/equity curve) и пишет JSON-отчёт. `ENVIRONMENT=BACKTEST` форсируется **до** импорта конфига: реальные ордера невозможны, стейт — в изолированной Redis db.

```bash
docker compose exec engine \
    python -m app.scripts.run_backtest --ticker BTCUSDT --from 2024-01 --to 2024-03 --capital 10000
```

Ключевые аргументы: `--from` (включительно) / `--to` (**исключительно**) в форматах `YYYY-MM` или `YYYY-MM-DD`; `--preset phaseA|legacy` — база стратегии (phaseA — текущие фиксы, дефолт; legacy — старое поведение); `--config` — JSON со `StrategyConfig`, поля применяются поверх пресета; параметры реализма `--slippage-bps`, `--taker-fee`, `--maker-fee`, `--lot-size`, `--tick-size`, `--atr-period`, `--cvd-threshold`, `--redis-db`, `--macro-every-sec`.

### [`_oos_compare.py`](_oos_compare.py) — сравнение отчётов

Разовый анализатор JSON-отчётов: сводные метрики, **реализованный R/R** и вытекающий из него **breakeven-winrate**; служит для сравнения пресетов (`legacy` vs `phaseA`) на out-of-sample периодах. Запуск: `python -m app.scripts._oos_compare <метка>:<путь.json> …`

---

<div dir="rtl">

## עברית

נקודות כניסה עצמאיות מחוץ ללולאת המסחר החיה:

- **[`historical_importer.py`](historical_importer.py)** — כלי ETL לטעינה המונית של נתוני aggTrades היסטוריים מארכיונים חודשיים של Binance ‏(`data.binance.vision`) ישירות אל ההיפר-טבלה `market_data.ticks`, ללא ORM: הורדה בזרימה, פענוח ZIP/CSV ב-worker threads, נרמול ל-BIGINT ‏(×10^8), ‏COPY בינארי לטבלת ביניים ואז `INSERT … ON CONFLICT DO NOTHING` — טעינה אידמפוטנטית של כל חודש. חודשים שהושלמו נרשמים ב-`market_data.import_checkpoints`, כך שריצה שנקטעה ממשיכה מהחודש הנכון ללא הורדה חוזרת.
- **[`embeddings_generator.py`](embeddings_generator.py)** — ‏worker אופליין לבניית בסיס הידע של דפוסים היסטוריים: מעבר על היסטוריית הטיקים בעזרת cursors בצד השרת, אגרגציה ל-buckets של שעה, סימולציית מצבי QCS (נר אימפולס כתחליף ל-`S_vol`), תיוג תוצאה במבט 24 שעות קדימה (‏TP ‏1.5% ‏= ‏WIN מול SL ‏1.0% ‏= ‏LOSS), הפקת embedding של 1536 ממדים דרך OpenAI ‏(`text-embedding-3-small`) וטעינה אל `ai_context.historical_patterns` עם אינדקס HNSW לחיפוש דמיון קוסינוסי.
- **[`run_backtest.py`](run_backtest.py)** — ‏CLI לבקטסט דטרמיניסטי: מריץ מחדש היסטוריה מ-`market_data.ticks` דרך **ליבת המסחר האמיתית**, מחשב מדדים (Sharpe/Sortino/maxDD/winrate/profit factor/expectancy) וכותב דוח JSON. הסביבה נכפית ל-BACKTEST לפני טעינת התצורה — פקודות אמיתיות בלתי אפשריות. פרמטרים עיקריים: ‏`--from` (כולל) ‏/ ‏`--to` (**לא כולל**) בפורמט `YYYY-MM` או `YYYY-MM-DD`; ‏`--preset` לבחירת בסיס האסטרטגיה (`phaseA` או `legacy`); ‏`--config` לדריסת שדות מעל הפריסט; ופרמטרי ריאליזם (slippage, עמלות, tick/lot ועוד).
- **[`_oos_compare.py`](_oos_compare.py)** — מנתח חד-פעמי של דוחות בקטסט: מדדים מסכמים, R/R ממומש ו-breakeven winrate, להשוואת פריסטים על נתוני out-of-sample.

</div>

---

*Attribution: documentation written with the help of Claude (Anthropic). / Документация подготовлена с помощью Claude (Anthropic).*
