# `ui/` — Web terminal (BFF + frontend)

> EN · [RU](#русский) · [HE](#עברית)

## English

The `ui/` folder contains the web terminal of the trading stack — two services wired into the root
[`docker-compose.yml`](../docker-compose.yml) next to the core containers (`redis`, `postgres`, `engine`):

| Service | Folder | What it is |
|---|---|---|
| `bff` | [`ui/bff/`](bff/) | FastAPI gateway on **:8080**. Reads the engine's hot state from **Redis** and cold history from **TimescaleDB (PostgreSQL)**; bridges Redis **Pub/Sub** channels into the WebSocket `/ws/stream`; polls hot hashes once a second and broadcasts `system_state` snapshots; accepts gated control commands; runs background historical-data imports. Details: [`bff/README.md`](bff/README.md). |
| `frontend` | [`ui/frontend/`](frontend/) | **Vanilla JS** interface (native ES modules, **no build step**) served by **nginx on :8090**. nginx proxies `/api` and `/ws/stream` to `bff:8080`, so the browser talks to a single origin. Details: [`frontend/README.md`](frontend/README.md). |

```
browser ──> nginx :8090 (frontend) ──/api, /ws/stream──> bff :8080 ──> Redis + PostgreSQL <── engine
```

### Terminal tabs and their data sources

Six data tabs plus a Settings tab (strategy runtime config):

| Tab | Route | Data sources |
|---|---|---|
| Terminal | `#/terminal` | Chart: `GET /api/history/prices` + live WS ticks; QCS traffic light: `GET /api/consensus` (2 s poll); CVD/OFI: `GET /api/microstructure`; macro strip: WS `system_state` + `market_data:macro_state`; order book: WS `market_data:orderbook`; event feed: WS Pub/Sub channels (orders, executions, anomalies, AI signals incl. `S_ai`, audit log) |
| Positions | `#/positions` | `GET /api/positions/open` + live Unrealized-PnL recompute from WS `system_state` (`positions`, `live_prices`, 1/s) |
| History | `#/history` | `GET /api/history/positions` (master) + `GET /api/history/orders` (detail per position) |
| Balance / Stats | `#/account` | `GET /api/account/balance`, `GET /api/stats/summary`, `GET /api/stats/equity_curve` |
| Import | `#/importer` | `POST /api/history/import` + job-status polling `GET /api/history/import/{job_id}` |
| Backtest | `#/backtest` | `POST /api/backtest` — fixed-contract stub (`status: "unsupported"` until the replay engine ships); strategy form from `GET /api/config` |
| Settings | `#/settings` | `GET/POST /api/config` — schema-driven strategy config; presets `phaseA` / `legacy` via `POST /api/config/preset` |

### Running

From the **repo root** (starts the whole stack: `redis`, `postgres`, `engine`, `bff`, `frontend`):

```bash
docker compose up -d --build
```

- Terminal: http://localhost:8090
- BFF (REST/WS directly): http://localhost:8080

### Security — read before exposing anything

The UI stack is built for a **local PAPER setup** and currently has:

- **no authentication** on either the BFF or the frontend;
- **CORS `allow_origins=["*"]`** on the BFF;
- control commands (kill switch / flatten / config edits) gated only by the env var **`BFF_ALLOW_COMMANDS`**, which compose enables by default (`1`).

This is a **blocker before any publicly reachable or LIVE deployment**: set `BFF_ALLOW_COMMANDS=0` or put an
authentication layer / reverse proxy in front, and keep `BFF_ENABLE_REAL_FLATTEN=0`.

### More documentation

- [`CONTRACT.md`](CONTRACT.md) — the REST/WS contract between the BFF and the frontend (source of truth for fields and edge cases).
- [`frontend/DESIGN.md`](frontend/DESIGN.md) — the terminal's design system (CSS classes, component anatomy, breakpoints).

### Attribution

The code and documentation in this folder were developed with the assistance of **Claude** (Anthropic).

---

## Русский

Папка `ui/` — веб-терминал торгового стека: два сервиса, подключённые в корневой
[`docker-compose.yml`](../docker-compose.yml) рядом с контейнерами ядра (`redis`, `postgres`, `engine`):

| Сервис | Папка | Что это |
|---|---|---|
| `bff` | [`ui/bff/`](bff/) | FastAPI-шлюз на **:8080**. Читает горячее состояние движка из **Redis** и холодную историю из **TimescaleDB (PostgreSQL)**; транслирует каналы Redis **Pub/Sub** в WebSocket `/ws/stream`; раз в секунду опрашивает горячие хэши и рассылает снапшоты `system_state`; принимает защищённые флагом команды управления; выполняет фоновый импорт исторических данных. Подробнее: [`bff/README.md`](bff/README.md). |
| `frontend` | [`ui/frontend/`](frontend/) | Интерфейс на **vanilla JS** (нативные ES-модули, **без сборки**), который раздаёт **nginx на :8090**. nginx проксирует `/api` и `/ws/stream` на `bff:8080` — браузер работает с одним origin. Подробнее: [`frontend/README.md`](frontend/README.md). |

```
браузер ──> nginx :8090 (frontend) ──/api, /ws/stream──> bff :8080 ──> Redis + PostgreSQL <── engine
```

### Вкладки терминала и их источники данных

Шесть вкладок с данными плюс вкладка «Настройки» (рантайм-конфиг стратегии):

| Вкладка | Маршрут | Источники данных |
|---|---|---|
| Терминал | `#/terminal` | График: `GET /api/history/prices` + живые тики по WS; светофор QCS: `GET /api/consensus` (опрос 2 с); CVD/OFI: `GET /api/microstructure`; макро-полоса: WS `system_state` + `market_data:macro_state`; стакан: WS `market_data:orderbook`; лента событий: каналы Pub/Sub (ордера, исполнения, аномалии, AI-сигналы, включая `S_ai`, аудит-лог) |
| Позиции | `#/positions` | `GET /api/positions/open` + живой пересчёт Unrealized PnL из WS `system_state` (`positions`, `live_prices`, 1/с) |
| История | `#/history` | `GET /api/history/positions` (мастер) + `GET /api/history/orders` (детали по позиции) |
| Баланс / Статистика | `#/account` | `GET /api/account/balance`, `GET /api/stats/summary`, `GET /api/stats/equity_curve` |
| Импорт | `#/importer` | `POST /api/history/import` + опрос статуса `GET /api/history/import/{job_id}` |
| Бэктест | `#/backtest` | `POST /api/backtest` — честная заглушка с зафиксированным контрактом (`status: "unsupported"`, пока не готов replay-движок); форма стратегии из `GET /api/config` |
| Настройки | `#/settings` | `GET/POST /api/config` — schema-driven конфиг стратегии; пресеты `phaseA` / `legacy` через `POST /api/config/preset` |

### Запуск

Из **корня репозитория** (поднимает весь стек: `redis`, `postgres`, `engine`, `bff`, `frontend`):

```bash
docker compose up -d --build
```

- Терминал: http://localhost:8090
- BFF (REST/WS напрямую): http://localhost:8080

### Безопасность — прочитайте до публикации

UI-стек рассчитан на **локальный PAPER-стенд** и на текущий момент имеет:

- **отсутствие аутентификации** и на BFF, и на фронтенде;
- **CORS `allow_origins=["*"]`** на BFF;
- команды управления (kill switch / flatten / правки конфига), закрытые только переменной **`BFF_ALLOW_COMMANDS`**, которая в compose включена по умолчанию (`1`).

Это **блокер перед любым публично доступным или LIVE-развёртыванием**: выставьте `BFF_ALLOW_COMMANDS=0`
или поставьте перед стеком слой аутентификации / reverse proxy, а `BFF_ENABLE_REAL_FLATTEN` держите в `0`.

### Дополнительная документация

- [`CONTRACT.md`](CONTRACT.md) — контракт REST/WS между BFF и фронтендом (источник истины по полям и краевым случаям).
- [`frontend/DESIGN.md`](frontend/DESIGN.md) — дизайн-система терминала (CSS-классы, анатомия компонентов, брейкпоинты).

### Атрибуция

Код и документация этой папки разработаны при содействии **Claude** (Anthropic).

---

## עברית

<div dir="rtl">

התיקייה `ui/` מכילה את טרמינל הווב של סטאק המסחר — שני שירותים המחוברים אל
[`docker-compose.yml`](../docker-compose.yml) שבשורש הריפו, לצד קונטיינרי הליבה (`redis`,‏ `postgres`,‏ `engine`):

| שירות | תיקייה | מה זה |
|---|---|---|
| `bff` | [`ui/bff/`](bff/) | שער FastAPI על **:8080**. קורא את המצב החם של המנוע מ-**Redis** ואת ההיסטוריה הקרה מ-**TimescaleDB (PostgreSQL)**; מגשר ערוצי **Pub/Sub** של Redis אל ה-WebSocket ‏`/ws/stream`; מתשאל את ה-hashes החמים פעם בשנייה ומשדר snapshot של `system_state`; מקבל פקודות שליטה מאחורי דגל; ומריץ ייבוא רקע של נתונים היסטוריים. פירוט: [`bff/README.md`](bff/README.md). |
| `frontend` | [`ui/frontend/`](frontend/) | ממשק **vanilla JS** (מודולי ES נטיביים, **ללא שלב בנייה**) המוגש על ידי **nginx על :8090**. ‏nginx מפנה את `/api` ואת `/ws/stream` אל `bff:8080`, כך שהדפדפן עובד מול origin יחיד. פירוט: [`frontend/README.md`](frontend/README.md). |

### לשוניות הטרמינל ומקורות הנתונים שלהן

שש לשוניות נתונים ועוד לשונית "הגדרות" (קונפיגורציית ריצה של האסטרטגיה):

| לשונית | מסלול | מקורות נתונים |
|---|---|---|
| טרמינל | `#/terminal` | גרף: `GET /api/history/prices` + טיקים חיים ב-WS; רמזור QCS: ‏`GET /api/consensus`; ‏CVD/OFI: ‏`GET /api/microstructure`; פס מאקרו: WS ‏`system_state` + `market_data:macro_state`; ספר פקודות: WS ‏`market_data:orderbook`; פיד אירועים: ערוצי Pub/Sub (פקודות, ביצועים, אנומליות, סיגנלים של AI כולל `S_ai`, יומן ביקורת) |
| פוזיציות | `#/positions` | `GET /api/positions/open` + חישוב חי של Unrealized PnL מתוך WS ‏`system_state` |
| היסטוריה | `#/history` | `GET /api/history/positions` (מאסטר) + `GET /api/history/orders` (פירוט לפי פוזיציה) |
| יתרה / סטטיסטיקה | `#/account` | `GET /api/account/balance`,‏ `GET /api/stats/summary`,‏ `GET /api/stats/equity_curve` |
| ייבוא | `#/importer` | `POST /api/history/import` + תשאול סטטוס `GET /api/history/import/{job_id}` |
| בקטסט | `#/backtest` | `POST /api/backtest` — stub עם חוזה קבוע (`status: "unsupported"` עד שמנוע ה-replay יהיה מוכן); טופס אסטרטגיה מ-`GET /api/config` |
| הגדרות | `#/settings` | `GET/POST /api/config` — קונפיגורציה מבוססת סכמה; פריסטים `phaseA` / ‏`legacy` דרך `POST /api/config/preset` |

### הרצה

מ**שורש הריפו** (מרים את כל הסטאק: `redis`,‏ `postgres`,‏ `engine`,‏ `bff`,‏ `frontend`):

</div>

```bash
docker compose up -d --build
```

<div dir="rtl">

- טרמינל: http://localhost:8090
- ‏BFF (‏REST/WS ישירות): http://localhost:8080

### אבטחה — לקרוא לפני חשיפה כלשהי

סטאק ה-UI בנוי ל**סביבת PAPER מקומית** וכיום כולל:

- **ללא אימות** — לא ב-BFF ולא בפרונטאנד;
- **CORS ‏`allow_origins=["*"]`** ב-BFF;
- פקודות שליטה (kill switch / flatten / עריכת קונפיג) חסומות רק על ידי משתנה הסביבה **`BFF_ALLOW_COMMANDS`**, המופעל כברירת מחדל ב-compose‏ (`1`).

זהו **בלוקר לפני כל פריסה ציבורית או LIVE**: יש לקבוע `BFF_ALLOW_COMMANDS=0` או להציב שכבת אימות /
reverse proxy לפני הסטאק, ולהשאיר `BFF_ENABLE_REAL_FLATTEN=0`.

### תיעוד נוסף

- [`CONTRACT.md`](CONTRACT.md) — חוזה ה-REST/WS בין ה-BFF לפרונטאנד (מקור האמת לשדות ולמקרי קצה).
- [`frontend/DESIGN.md`](frontend/DESIGN.md) — מערכת העיצוב של הטרמינל.

### קרדיט

הקוד והתיעוד בתיקייה זו פותחו בסיוע **Claude** (Anthropic).

</div>
