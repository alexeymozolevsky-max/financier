# Analytics Services / Аналитические сервисы / שירותי אנליטיקה

## English

The services layer turns raw market data and news into normalized signal scores consumed by the fusion/decision core. Two speed classes coexist here: the **Fast Data Engine** (tick/order-book microstructure and volume profiling, producing `S_micro` and `S_vol`) and the **Slow Data Engine** (LLM-driven news analysis producing `S_ai`, enriched with historical expectancy from vector search). All hot state is snapshotted to Redis, so workers survive restarts without losing context.

### Files

| File | Role |
| --- | --- |
| [`microstructure.py`](microstructure.py) | `OrderFlowAnalyzer` — real-time microstructure radar. Tracks cumulative volume delta (**CVD**) from ticks, order-flow imbalance (**OFI**) from best bid/ask dynamics, and long-lived limit-order **walls** (levels above a volume threshold standing ≥ 5 s). Emits a normalized `S_micro` score in [-1.0, +1.0]. Signal signs (momentum / contrarian / regime-dependent via fast/slow price EWMAs) and per-instrument thresholds are re-read from [`../core/strategy_config.py`](../core/strategy_config.py) on every evaluation, so UI edits apply without a restart. Hot state (CVD, OFI, active walls) is snapshotted to Redis every 2 s (TTL 30 min) and restored on start. |
| [`volume_profiler.py`](volume_profiler.py) | `VolumeProfilerWorker` — Volume Profile & Space layer. Aggregates the tick stream into a horizontal volume profile (prices quantized to tick size) and computes institutional metrics: **VWAP**, **VPOC** (highest-volume level), **VAH/VAL** (value-area bounds, classic TPO expansion around the VPOC up to `value_area_pct`, default 70%). Once per second publishes a macro state with a normalized `S_vol` score in [-1.0, +1.0] (+/-0.3 for VWAP side, +/-0.3 for VPOC side, +/-0.4 for a value-area breakout). The per-level volume delta is flushed to Redis in batches (`HINCRBYFLOAT`), so a restart resumes the profile without data loss. All math in `Decimal`. |
| [`news_scraper.py`](news_scraper.py) | `NewsScraperWorker` — async RSS monitoring loop. Polls a feed on a fixed interval, deduplicates articles via a Redis seen-cache (`seen_news:*`, TTL 2 days, restart-safe), runs each new headline through `AIContextEngine`, enriches material events with historical expectancy from `TimeMachine`, and publishes the merged payload when `is_material` is true. On an LLM failure the seen-mark is rolled back so the article is retried on the next cycle. |
| [`llm_parser.py`](llm_parser.py) | `AIContextEngine` — the LLM stage of the `S_ai` pipeline (Zero-Emotion: extract facts and numbers, ignore clickbait and emotional coloring). Uses the `instructor` library in Tool Calling mode to force the LLM into a strictly typed `MarketSentiment` Pydantic model ([`../schemas/ai.py`](../schemas/ai.py)) — no regex parsing of model output, `temperature=0.0`. Works against local inference (vLLM / Llama-3, selected via `LLM_BASE_URL`) or an external OpenAI-compatible API, and also produces text embeddings for semantic search. |
| [`time_machine.py`](time_machine.py) | `TimeMachine` — Historical Pattern Engine. Semantic search for similar past market events over pgvector: raw SQL with the HNSW cosine-distance operator `<=>` against `ai_context.event_embeddings` (embedding dimension 4096), filtered by a similarity threshold (default 0.85, top-K 50). Aggregates matches into expectancy stats: mean `hist_winrate`, `sample_size`, `closest_event_id`, `max_similarity`. |

### Redis wiring

| Key / channel | Direction | Purpose |
| --- | --- | --- |
| `market_data:ticks` | subscribe (volume_profiler); ticks are also fed to `OrderFlowAnalyzer.process_tick` by the engine loop in [`../main.py`](../main.py) | Live tick stream — input for CVD and the volume profile. |
| `market_data:anomalies` | publish (microstructure, via `redis_bus.publish_anomaly`) | `MICRO_ANOMALY` events carrying the `S_micro` score (CVD spike, OFI imbalance, wall detected). |
| `market_data:macro_state` | publish (volume_profiler) | Per-second macro state: VWAP/VPOC/VAH/VAL, VWAP deviation, `S_vol`. |
| `ai_context:signals` | publish (news_scraper) | Material news events: `MarketSentiment` payload + TimeMachine expectancy (`S_ai` input for the fusion core). |
| `telemetry:audit_log` | publish (microstructure) | Raw-math audit trail of every signal decision (`MICRO_CVD`, `MICRO_OFI`, `MICRO_WALL`). |
| `state:microstructure:{TICKER}` | read/write (microstructure) | Crash-safe snapshot of CVD, OFI and active walls. |
| `state:volume_profile:{TICKER}`, `state:volume_totals:{TICKER}` | read/write (volume_profiler) | Volume-profile histogram (hash) and VWAP running totals. |
| `seen_news:{guid}` | read/write (news_scraper) | Distributed article dedup cache with TTL. |

## Русский

Слой сервисов превращает сырые рыночные данные и новости в нормализованные скоры сигналов для ядра консенсуса и принятия решений. Здесь сосуществуют два скоростных класса: **Fast Data Engine** (микроструктура тиков/стакана и профиль объёма — `S_micro` и `S_vol`) и **Slow Data Engine** (LLM-анализ новостей — `S_ai`, обогащённый исторической статистикой из векторного поиска). Всё горячее состояние снапшотится в Redis, поэтому воркеры переживают рестарты без потери контекста.

### Файлы

| Файл | Роль |
| --- | --- |
| [`microstructure.py`](microstructure.py) | `OrderFlowAnalyzer` — микроструктурный радар реального времени. Считает накопленную дельту объёма (**CVD**) по тикам, дисбаланс потока ордеров (**OFI**) по динамике лучших bid/ask и долгоживущие лимитные **плиты** (уровни выше порога объёма, простоявшие ≥ 5 с). Выдаёт нормализованный скор `S_micro` в [-1.0, +1.0]. Знаки сигналов (momentum / contrarian / зависящие от режима через быструю/медленную EWMA цены) и пороги по инструментам перечитываются из [`../core/strategy_config.py`](../core/strategy_config.py) при каждой оценке — правки из UI применяются без рестарта. Горячее состояние (CVD, OFI, активные плиты) снапшотится в Redis каждые 2 с (TTL 30 мин) и восстанавливается на старте. |
| [`volume_profiler.py`](volume_profiler.py) | `VolumeProfilerWorker` — слой Volume Profile & Space. Агрегирует поток тиков в горизонтальный профиль объёма (цены квантуются к tick size) и считает институциональные метрики: **VWAP**, **VPOC** (уровень максимального объёма), **VAH/VAL** (границы value area, классическое TPO-расширение вокруг VPOC до `value_area_pct`, по умолчанию 70%). Раз в секунду публикует макро-состояние с нормализованным скором `S_vol` в [-1.0, +1.0] (+/-0.3 за сторону от VWAP, +/-0.3 за сторону от VPOC, +/-0.4 за пробой value area). Дельта объёма по уровням сбрасывается в Redis батчами (`HINCRBYFLOAT`), рестарт продолжает профиль без потерь. Вся математика в `Decimal`. |
| [`news_scraper.py`](news_scraper.py) | `NewsScraperWorker` — асинхронный цикл мониторинга RSS. Опрашивает ленту с фиксированным интервалом, дедуплицирует статьи через Redis-кэш (`seen_news:*`, TTL 2 дня, переживает рестарты), прогоняет каждый новый заголовок через `AIContextEngine`, обогащает значимые события исторической статистикой из `TimeMachine` и публикует объединённый payload при `is_material == True`. При сбое LLM отметка «прочитано» откатывается — статья будет обработана в следующем цикле. |
| [`llm_parser.py`](llm_parser.py) | `AIContextEngine` — LLM-этап конвейера `S_ai` (Zero-Emotion: извлекать факты и цифры, игнорировать кликбейт и эмоциональную окраску). Использует библиотеку `instructor` в режиме Tool Calling, принуждая LLM к строго типизированной Pydantic-модели `MarketSentiment` ([`../schemas/ai.py`](../schemas/ai.py)) — без regex-парсинга ответа модели, `temperature=0.0`. Работает и с локальным инференсом (vLLM / Llama-3, выбирается через `LLM_BASE_URL`), и с внешним OpenAI-совместимым API; также генерирует текстовые эмбеддинги для семантического поиска. |
| [`time_machine.py`](time_machine.py) | `TimeMachine` — Historical Pattern Engine. Семантический поиск похожих рыночных событий прошлого через pgvector: raw SQL с HNSW-оператором косинусной дистанции `<=>` по `ai_context.event_embeddings` (размерность эмбеддинга 4096), фильтр по порогу сходства (по умолчанию 0.85, top-K 50). Агрегирует совпадения в статистику ожиданий: средний `hist_winrate`, `sample_size`, `closest_event_id`, `max_similarity`. |

### Связи через Redis

| Ключ / канал | Направление | Назначение |
| --- | --- | --- |
| `market_data:ticks` | подписка (volume_profiler); в `OrderFlowAnalyzer.process_tick` тики также подаёт цикл движка в [`../main.py`](../main.py) | Живой поток тиков — вход для CVD и профиля объёма. |
| `market_data:anomalies` | публикация (microstructure, через `redis_bus.publish_anomaly`) | События `MICRO_ANOMALY` со скором `S_micro` (всплеск CVD, дисбаланс OFI, обнаруженная плита). |
| `market_data:macro_state` | публикация (volume_profiler) | Ежесекундное макро-состояние: VWAP/VPOC/VAH/VAL, отклонение от VWAP, `S_vol`. |
| `ai_context:signals` | публикация (news_scraper) | Значимые новостные события: payload `MarketSentiment` + статистика TimeMachine (вход `S_ai` для ядра консенсуса). |
| `telemetry:audit_log` | публикация (microstructure) | Аудит-след каждого сигнального решения с сырой математикой (`MICRO_CVD`, `MICRO_OFI`, `MICRO_WALL`). |
| `state:microstructure:{TICKER}` | чтение/запись (microstructure) | Отказоустойчивый снапшот CVD, OFI и активных плит. |
| `state:volume_profile:{TICKER}`, `state:volume_totals:{TICKER}` | чтение/запись (volume_profiler) | Гистограмма профиля объёма (hash) и накопительные счётчики VWAP. |
| `seen_news:{guid}` | чтение/запись (news_scraper) | Распределённый кэш дедупликации статей с TTL. |

<div dir="rtl">

## עברית

שכבת השירותים הופכת נתוני שוק גולמיים וחדשות לציוני אותות מנורמלים עבור ליבת ההחלטות. שני מסלולי מהירות מתקיימים כאן זה לצד זה: <span dir="ltr">**Fast Data Engine**</span> (מיקרו-מבנה של טיקים וספר פקודות ופרופיל נפח — <span dir="ltr">`S_micro`</span> ו-<span dir="ltr">`S_vol`</span>) ו-<span dir="ltr">**Slow Data Engine**</span> (ניתוח חדשות מבוסס LLM — <span dir="ltr">`S_ai`</span>, מועשר בסטטיסטיקה היסטורית מחיפוש וקטורי). כל המצב החם נשמר ב-Redis, כך שה-workers שורדים הפעלות מחדש.

### קבצים

| קובץ | תפקיד |
| --- | --- |
| <span dir="ltr">[`microstructure.py`](microstructure.py)</span> | <span dir="ltr">`OrderFlowAnalyzer`</span> — רדאר מיקרו-מבנה בזמן אמת: דלתא מצטברת (CVD) מהטיקים, חוסר איזון בזרם הפקודות (OFI) מדינמיקת ה-bid/ask הטובים ביותר, וחומות לימיט ארוכות-חיים. מפיק ציון <span dir="ltr">`S_micro`</span> מנורמל בטווח <span dir="ltr">[-1.0, +1.0]</span>. סימני האותות והספים נקראים מחדש מ-<span dir="ltr">`strategy_config`</span> בכל הערכה — עריכות מה-UI חלות ללא הפעלה מחדש. המצב החם נשמר ל-Redis כל 2 שניות ומשוחזר באתחול. |
| <span dir="ltr">[`volume_profiler.py`](volume_profiler.py)</span> | <span dir="ltr">`VolumeProfilerWorker`</span> — צובר את זרם הטיקים לפרופיל נפח אופקי ומחשב מדדים מוסדיים: VWAP, VPOC, VAH/VAL. פעם בשנייה מפרסם מצב מאקרו עם ציון <span dir="ltr">`S_vol`</span> מנורמל. דלתא הנפח לכל רמה נכתבת ל-Redis באצוות (<span dir="ltr">`HINCRBYFLOAT`</span>) — הפעלה מחדש ממשיכה את הפרופיל ללא אובדן. כל החישוב ב-<span dir="ltr">`Decimal`</span>. |
| <span dir="ltr">[`news_scraper.py`](news_scraper.py)</span> | <span dir="ltr">`NewsScraperWorker`</span> — לולאת ניטור RSS אסינכרונית: דה-דופליקציה דרך Redis (עם TTL), הרצת כל כותרת חדשה דרך <span dir="ltr">`AIContextEngine`</span>, העשרה בסטטיסטיקה מ-<span dir="ltr">`TimeMachine`</span> ופרסום אירועים מהותיים בלבד. |
| <span dir="ltr">[`llm_parser.py`](llm_parser.py)</span> | <span dir="ltr">`AIContextEngine`</span> — שלב ה-LLM של צינור <span dir="ltr">`S_ai`</span> (Zero-Emotion): ספריית <span dir="ltr">`instructor`</span> במצב Tool Calling כופה על ה-LLM מודל Pydantic עם טיפוסים קשיחים (<span dir="ltr">`MarketSentiment`</span>), ללא regex, עם <span dir="ltr">`temperature=0.0`</span>. תומך באינפרנס מקומי (vLLM / Llama-3) או ב-API חיצוני תואם OpenAI, ומפיק גם embeddings לחיפוש סמנטי. |
| <span dir="ltr">[`time_machine.py`](time_machine.py)</span> | <span dir="ltr">`TimeMachine`</span> — חיפוש סמנטי של אירועי שוק דומים מהעבר באמצעות pgvector: אופרטור המרחק הקוסינוסי <span dir="ltr">`<=>`</span> עם אינדקס HNSW, סף דמיון 0.85 ו-top-K 50, עם אגרגציה לסטטיסטיקת ציפיות (WinRate, גודל מדגם, האירוע הקרוב ביותר). |

### חיווט Redis

| מפתח / ערוץ | כיוון | מטרה |
| --- | --- | --- |
| <span dir="ltr">`market_data:ticks`</span> | מנוי (volume_profiler) | זרם הטיקים החי — קלט ל-CVD ולפרופיל הנפח. |
| <span dir="ltr">`market_data:anomalies`</span> | פרסום (microstructure) | אירועי <span dir="ltr">`MICRO_ANOMALY`</span> עם ציון <span dir="ltr">`S_micro`</span>. |
| <span dir="ltr">`market_data:macro_state`</span> | פרסום (volume_profiler) | מצב מאקרו מדי שנייה: VWAP/VPOC/VAH/VAL ו-<span dir="ltr">`S_vol`</span>. |
| <span dir="ltr">`ai_context:signals`</span> | פרסום (news_scraper) | אירועי חדשות מהותיים — קלט <span dir="ltr">`S_ai`</span> לליבת ההחלטות. |
| <span dir="ltr">`telemetry:audit_log`</span> | פרסום (microstructure) | נתיב ביקורת (audit trail) של כל החלטת אות עם החישוב הגולמי. |
| <span dir="ltr">`state:microstructure:{TICKER}`</span>, <span dir="ltr">`state:volume_profile:{TICKER}`</span> | קריאה/כתיבה | תמונות מצב עמידות-קריסה של האנליזרים. |

</div>

---

*Documentation prepared with the assistance of Claude (Anthropic). / Документация подготовлена при участии Claude (Anthropic). / <span dir="rtl">התיעוד הוכן בסיוע Claude (Anthropic).</span>*
