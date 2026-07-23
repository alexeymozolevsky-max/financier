# `ui/frontend/` — Web terminal frontend (vanilla JS)

> EN · [RU](#русский) · [HE](#עברית)

## English

A static **vanilla JS** interface: native ES modules, **no build step** — no bundler, no npm, no
transpiler. `index.html` links the stylesheets in strict cascade order and loads the UMD vendor bundle
of lightweight-charts *before* `app.js` (it exposes the global `window.LightweightCharts`). In the
container, `nginx:alpine` serves the static files and proxies `/api` and `/ws/stream` to `bff:8080`
(see [`nginx.conf`](nginx.conf)). All imports use root-absolute paths (`/src/...`).

Design-system contract: [`DESIGN.md`](DESIGN.md). Data contract: [`../CONTRACT.md`](../CONTRACT.md).

### Boot sequence (`src/app.js`)

1. Mount the shell (header + tabbar + main + bottomnav) — `ui/layout/shell.js`
2. Initialize tab navigation — `ui/layout/nav.js`
3. Start the **single** WebSocket for the whole app — `core/ws.js`
4. Initialize the hash router (mounts the first view) — `core/router.js`
5. Attach toast listeners for `ws:command_ack` / `ws:command_error`
6. Non-blocking initial `GET /api/account/balance` (environment badge)

### `src/core/` — infrastructure

| Module | Responsibility |
|---|---|
| `config.js` (lives one level up, at `src/config.js`) | Single source of truth for URLs/constants. DEV/PROD auto-detect: `localhost` on a non-nginx port → BFF directly at `:8080`; otherwise relative `/api` + same-origin `/ws/stream`. Exports `API_BASE`, `WS_URL`, `DEFAULT_TICKER`, `FEED_MAX_ITEMS`, `QCS_THRESHOLD` |
| `api.js` | Thin `fetch` wrappers over every REST endpoint; non-2xx → `Error` with `.status`/`.body`; Decimal strings are **not** parsed here |
| `ws.js` | The app's single WebSocket manager: reconnect with exponential backoff + jitter; routes `system_state` into the store; routes `pubsub_event` by channel (ticks → `livePrices`, macro → `macro`, order book → dedicated `orderbook` key; order/execution/anomaly/AI/audit channels → capped event feed); re-emits `command_ack`/`command_error` as window `CustomEvent`s; outbound `ws.send({action, ...})` |
| `store.js` | Proxy-based reactive store: `set` dispatches per-key `CustomEvent`s; views `subscribe()` in `mount()` and unsubscribe in `unmount()`. Keys: `wsStatus`, `killSwitch`, `environment`, `positions`, `livePrices`, `macro`, `consensus`, `microstructure`, `orderbook`, `balance`, `feed` |
| `router.js` | Hash router (`#/terminal` …): dynamic `import()` of view modules, strict `mount(container)` / `unmount()` lifecycle (unmount is mandatory — prevents leaks), unknown routes fall back to `/terminal` |
| `format.js` | Display formatters (numbers, money, %, PnL sign classes, time); empty values render as an em-dash `—` |

### `src/ui/views/` — tabs

Six data tabs plus Settings; each view implements the `mount`/`unmount` contract:

| View | Route | Content |
|---|---|---|
| `terminal.js` | `#/terminal` | Price chart + **Signal Canvas** (see below), order book, QCS traffic light, CVD/OFI metrics, macro strip, event feed with two-way feed ↔ marker sync |
| `positions.js` | `#/positions` | Open-positions table with live Unrealized-PnL recompute from the WS store (1/s) |
| `history.js` | `#/history` | Master-detail: paginated positions table with a status filter; a row expands into a lazy-loaded orders sub-table |
| `account.js` | `#/account` | Balance KPIs, closed-trade stats KPIs, equity curve, from/to period filter |
| `importer.js` | `#/importer` | Tick-import form (Binance archives), progress bar, cancel button, job polling; active `job_id` survives tab switches via `sessionStorage` |
| `backtest.js` | `#/backtest` | Deliberate stub driven by the BFF response (`status:"unsupported"`): warning banner, empty equity chart, KPI placeholders; the DOM is already shaped for the future replay engine. Includes the schema-driven strategy form |
| `settings.js` | `#/settings` | Schema-driven strategy config: fetches `GET /api/config`, saves via `POST /api/config` (applied by the engine without a restart); presets `phaseA` / `legacy`; edit lock + banner when commands are disabled |

### `src/ui/components/` and `src/ui/layout/`

Components: `chart.js` (lightweight-charts v4 wrapper: markers, price-lines, hover/click subs,
pixel-coordinate helpers), `configForm.js` (schema-driven form builder), `dataTable.js`, `kpiCard.js`,
`modal.js` (double-confirm dialogs with a LIVE warning), `sparkline.js`, `statusPill.js`,
`directionPill.js`, `toast.js`, `trafficLight.js` (QCS consensus light).

Layout: `shell.js` (header: brand, live price, WS status, env badge, Kill switch / Flatten buttons
with confirm modals) and `nav.js` (populates both navigation bars).

### `src/styles/` — design tokens and cascade

Loaded in `index.html` strictly in this order: `tokens.css` (CSS variables: palette, typography,
spacing, z-index; dark theme by default, light via `data-theme="light"`), `base.css` (reset, a11y),
`typography.css` (text scale, monospaced `.num` with `tabular-nums`), `components.css`,
`signals.css` (Signal Canvas layer styles), `layout.css` (app shell, grids, responsive).

### `src/vendor/`

`lightweight-charts.standalone.production.js` — vendored UMD build of lightweight-charts **v4.2.3**;
loaded via a `<script>` tag before the module graph, used through `window.LightweightCharts`.

### Signal Canvas

The signal layer on the Terminal price chart: markers for anomalies / executions / orders / intents /
AI signals / consensus flips, horizontal price-lines (VWAP / VPOC / VAH / VAL), consensus background
tint, a tooltip, a pulse overlay and legend chips for toggling layers. Markers are capped (150) and
flushed through `requestAnimationFrame` coalescing with a 200 ms throttle. Clicking a marker
highlights the corresponding feed row; clicking a feed row re-centers the chart and pulses the marker.

### Responsive behavior

Mobile-first `layout.css`: at **≥768px** navigation is the desktop `.tabbar` under the header; at
**<768px** it switches to a fixed bottom navigation (`.bottomnav`) and tables collapse into card mode.

---

## Русский

Статический интерфейс на **vanilla JS**: нативные ES-модули, **без сборки** — ни бандлера, ни npm,
ни транспилятора. `index.html` подключает стили в строгом порядке каскада и загружает вендоренный
UMD-бандл lightweight-charts *до* `app.js` (он даёт глобал `window.LightweightCharts`). В контейнере
статику раздаёт `nginx:alpine`, проксируя `/api` и `/ws/stream` на `bff:8080`
(см. [`nginx.conf`](nginx.conf)). Все импорты — корневые абсолютные пути (`/src/...`).

Контракт дизайн-системы: [`DESIGN.md`](DESIGN.md). Контракт данных: [`../CONTRACT.md`](../CONTRACT.md).

### Порядок старта (`src/app.js`)

1. Монтаж каркаса (шапка + tabbar + main + bottomnav) — `ui/layout/shell.js`
2. Инициализация навигации по вкладкам — `ui/layout/nav.js`
3. Запуск **единственного** WebSocket на всё приложение — `core/ws.js`
4. Инициализация hash-роутера (монтирует первый вью-модуль) — `core/router.js`
5. Подключение toast-слушателей `ws:command_ack` / `ws:command_error`
6. Неблокирующая начальная загрузка `GET /api/account/balance` (бейдж окружения)

### `src/core/` — инфраструктура

| Модуль | Ответственность |
|---|---|
| `config.js` (лежит уровнем выше, в `src/config.js`) | Единственный источник истины для URL/констант. Автодетект DEV/PROD: `localhost` на не-nginx-порту → BFF напрямую на `:8080`; иначе относительный `/api` + `/ws/stream` того же origin. Экспортирует `API_BASE`, `WS_URL`, `DEFAULT_TICKER`, `FEED_MAX_ITEMS`, `QCS_THRESHOLD` |
| `api.js` | Тонкие `fetch`-обёртки над всеми REST-эндпоинтами; не-2xx → `Error` с `.status`/`.body`; Decimal-строки здесь **не** парсятся |
| `ws.js` | Единственный WebSocket-менеджер приложения: реконнект с экспоненциальным backoff и джиттером; `system_state` → стор; `pubsub_event` маршрутизируется по каналу (тики → `livePrices`, макро → `macro`, стакан → отдельный ключ `orderbook`; каналы ордеров/исполнений/аномалий/AI/аудита → ограниченная лента событий); `command_ack`/`command_error` переизлучаются как window `CustomEvent`; исходящие — `ws.send({action, ...})` |
| `store.js` | Реактивный стор на Proxy: запись диспатчит `CustomEvent` по каждому ключу; вью-модули подписываются в `mount()` и отписываются в `unmount()`. Ключи: `wsStatus`, `killSwitch`, `environment`, `positions`, `livePrices`, `macro`, `consensus`, `microstructure`, `orderbook`, `balance`, `feed` |
| `router.js` | Hash-роутер (`#/terminal` …): динамический `import()` вью-модулей, строгий жизненный цикл `mount(container)` / `unmount()` (unmount обязателен — предотвращает утечки), неизвестный маршрут → `/terminal` |
| `format.js` | Форматтеры отображения (числа, деньги, %, классы знака PnL, время); пустые значения — длинное тире `—` |

### `src/ui/views/` — вкладки

Шесть вкладок с данными плюс «Настройки»; каждый вью-модуль реализует контракт `mount`/`unmount`:

| Вью-модуль | Маршрут | Содержимое |
|---|---|---|
| `terminal.js` | `#/terminal` | График цены + **Signal Canvas** (см. ниже), стакан, светофор QCS, метрики CVD/OFI, макро-полоса, лента событий с двусторонней синхронизацией лента ↔ маркеры |
| `positions.js` | `#/positions` | Таблица открытых позиций с живым пересчётом Unrealized PnL из WS-стора (1/с) |
| `history.js` | `#/history` | Мастер-детейл: пагинированная таблица позиций с фильтром по статусу; строка раскрывается в лениво загружаемую подтаблицу ордеров |
| `account.js` | `#/account` | KPI баланса, KPI статистики закрытых сделок, equity-кривая, фильтр периода from/to |
| `importer.js` | `#/importer` | Форма импорта тиков (архивы Binance), прогресс-бар, кнопка отмены, опрос статуса; активный `job_id` переживает смену вкладки через `sessionStorage` |
| `backtest.js` | `#/backtest` | Честная заглушка, ведомая ответом BFF (`status:"unsupported"`): предупреждающий баннер, пустой equity-график, KPI-плейсхолдеры; DOM уже подготовлен под будущий replay-движок. Включает schema-driven форму стратегии |
| `settings.js` | `#/settings` | Schema-driven конфиг стратегии: `GET /api/config`, сохранение через `POST /api/config` (движок применяет без рестарта); пресеты `phaseA` / `legacy`; блокировка правок + баннер при выключенных командах |

### `src/ui/components/` и `src/ui/layout/`

Компоненты: `chart.js` (обёртка lightweight-charts v4: маркеры, price-lines, подписки hover/click,
хелперы пиксельных координат), `configForm.js` (построитель форм по схеме), `dataTable.js`,
`kpiCard.js`, `modal.js` (диалоги двойного подтверждения с LIVE-предупреждением), `sparkline.js`,
`statusPill.js`, `directionPill.js`, `toast.js`, `trafficLight.js` (светофор консенсуса QCS).

Каркас: `shell.js` (шапка: бренд, живая цена, статус WS, бейдж окружения, кнопки Kill switch /
Flatten с модалками подтверждения) и `nav.js` (заполняет обе навигационные панели).

### `src/styles/` — токены и каскад

Подключаются в `index.html` строго в порядке: `tokens.css` (CSS-переменные: палитра, типографика,
отступы, z-index; тёмная тема по умолчанию, светлая через `data-theme="light"`), `base.css` (reset,
a11y), `typography.css` (текстовая шкала, моноширинный `.num` с `tabular-nums`), `components.css`,
`signals.css` (стили слоя Signal Canvas), `layout.css` (каркас, сетки, адаптив).

### `src/vendor/`

`lightweight-charts.standalone.production.js` — вендоренная UMD-сборка lightweight-charts **v4.2.3**;
подключается тегом `<script>` до графа модулей, используется через `window.LightweightCharts`.

### Signal Canvas

Сигнальный слой на графике вкладки «Терминал»: маркеры аномалий / исполнений / ордеров / намерений /
AI-сигналов / смен консенсуса, горизонтальные price-lines (VWAP / VPOC / VAH / VAL), подкраска фона
по консенсусу, тултип, пульс-оверлей и legend-чипы для переключения слоёв. Маркеры ограничены (150)
и сбрасываются через `requestAnimationFrame`-коалесинг с троттлингом 200 мс. Клик по маркеру
подсвечивает строку ленты; клик по строке ленты центрирует график и «пульсирует» маркер.

### Адаптив

Mobile-first `layout.css`: при **≥768px** навигация — десктопный `.tabbar` под шапкой; при
**<768px** она переключается на фиксированную нижнюю навигацию (`.bottomnav`), а таблицы
сворачиваются в карточный режим.

---

## עברית

<div dir="rtl">

ממשק סטטי ב-**vanilla JS**: מודולי ES נטיביים, **ללא שלב בנייה** — בלי bundler, בלי npm, בלי
טרנספיילר. ‏`index.html` מקשר את קובצי הסגנון בסדר קסקדה קפדני וטוען את חבילת ה-UMD של
lightweight-charts ‏*לפני* `app.js` (היא חושפת את הגלובל `window.LightweightCharts`). בקונטיינר,
‏`nginx:alpine` מגיש את הסטטיקה ומפנה את `/api` ואת `/ws/stream` אל `bff:8080`
(ראו [`nginx.conf`](nginx.conf)). כל הייבוא בנתיבים אבסולוטיים מהשורש (`/src/...`).

חוזה מערכת העיצוב: [`DESIGN.md`](DESIGN.md). חוזה הנתונים: [`../CONTRACT.md`](../CONTRACT.md).

### רצף האתחול (`src/app.js`)

1. הרכבת המעטפת (כותרת + tabbar + main + bottomnav) — ‏`ui/layout/shell.js`
2. אתחול הניווט — `ui/layout/nav.js`
3. הפעלת ה-WebSocket **היחיד** של כל האפליקציה — `core/ws.js`
4. אתחול נתב ה-hash (מרכיב את התצוגה הראשונה) — `core/router.js`
5. חיבור מאזיני toast לאירועי `ws:command_ack` / ‏`ws:command_error`
6. טעינה לא-חוסמת של `GET /api/account/balance` (תג הסביבה)

### `src/core/` — תשתית

| מודול | אחריות |
|---|---|
| `config.js` (נמצא רמה אחת מעלה, ב-`src/config.js`) | מקור אמת יחיד ל-URL ולקבועים; זיהוי DEV/PROD אוטומטי; מייצא `API_BASE`,‏ `WS_URL`,‏ `DEFAULT_TICKER`,‏ `FEED_MAX_ITEMS`,‏ `QCS_THRESHOLD` |
| `api.js` | עטיפות `fetch` דקות מעל כל נקודות ה-REST; תגובה שאינה 2xx נזרקת כ-`Error` |
| `ws.js` | מנהל ה-WebSocket היחיד: reconnect עם backoff אקספוננציאלי + jitter; ‏`system_state` אל ה-store; ניתוב `pubsub_event` לפי ערוץ (טיקים, מאקרו, ספר פקודות בנפרד; שאר הערוצים → פיד אירועים מוגבל) |
| `store.js` | ‏store ריאקטיבי מבוסס Proxy: כתיבה מפעילה `CustomEvent` פר-מפתח; תצוגות נרשמות ב-`mount()` ומבטלות ב-`unmount()` |
| `router.js` | נתב hash: ‏`import()` דינמי של מודולי תצוגה, מחזור חיים קפדני `mount`/`unmount`; מסלול לא ידוע → `/terminal` |
| `format.js` | פונקציות עיצוב לתצוגה; ערכים ריקים מוצגים כמקף `—` |

### `src/ui/views/` — לשוניות

שש לשוניות נתונים ועוד "הגדרות"; כל תצוגה מממשת את חוזה `mount`/`unmount`:

| תצוגה | מסלול | תוכן |
|---|---|---|
| `terminal.js` | `#/terminal` | גרף מחיר + **Signal Canvas**, ספר פקודות, רמזור QCS, מדדי CVD/OFI, פס מאקרו, פיד אירועים עם סנכרון דו-כיווני פיד ↔ סמנים |
| `positions.js` | `#/positions` | טבלת פוזיציות פתוחות עם חישוב חי של Unrealized PnL |
| `history.js` | `#/history` | ‏master-detail: טבלת פוזיציות עם עימוד וסינון; שורה נפתחת לתת-טבלת פקודות |
| `account.js` | `#/account` | מדדי יתרה, סטטיסטיקת עסקאות סגורות, עקומת equity, מסנן תקופה |
| `importer.js` | `#/importer` | טופס ייבוא טיקים, פס התקדמות, ביטול, תשאול סטטוס; ‏`job_id` נשמר ב-`sessionStorage` |
| `backtest.js` | `#/backtest` | ‏stub שקוף המונחה על ידי תגובת ה-BFF‏ (`unsupported`): באנר אזהרה, גרף ריק, placeholders; כולל טופס אסטרטגיה מבוסס סכמה |
| `settings.js` | `#/settings` | קונפיגורציית אסטרטגיה מבוססת סכמה; פריסטים `phaseA` / ‏`legacy`; חסימת עריכה כשהפקודות כבויות |

### `src/ui/components/` ו-`src/ui/layout/`

רכיבים: `chart.js` (עטיפת lightweight-charts v4),‏ `configForm.js`,‏ `dataTable.js`,‏ `kpiCard.js`,‏
`modal.js` (אישור כפול עם אזהרת LIVE),‏ `sparkline.js`,‏ `statusPill.js`,‏ `directionPill.js`,‏
`toast.js`,‏ `trafficLight.js` ‏(רמזור QCS).
מעטפת: `shell.js` (כותרת: מותג, מחיר חי, סטטוס WS, תג סביבה, כפתורי Kill switch / Flatten)
ו-`nav.js` (ממלא את שני סרגלי הניווט).

### `src/styles/` — טוקנים וקסקדה

בסדר קפדני: `tokens.css` (משתני CSS; ערכת נושא כהה כברירת מחדל, בהירה דרך `data-theme="light"`),
‏`base.css`,‏ `typography.css` (‏`.num` מונוספייס עם `tabular-nums`),‏ `components.css`,‏
`signals.css` (סגנונות שכבת Signal Canvas),‏ `layout.css` (מעטפת, רשתות, רספונסיביות).

### `src/vendor/`

‏`lightweight-charts.standalone.production.js` — בילד UMD של lightweight-charts ‏**v4.2.3**,
נטען בתגית `<script>` לפני גרף המודולים ונצרך דרך `window.LightweightCharts`.

### Signal Canvas

שכבת הסיגנלים על גרף לשונית הטרמינל: סמנים לאנומליות / ביצועים / פקודות / כוונות / סיגנלים של AI /
היפוכי קונצנזוס, קווי price-line אופקיים (VWAP / VPOC / VAH / VAL), גוון רקע לפי קונצנזוס, tooltip,
אוברליי פעימה וצ'יפים להדלקה/כיבוי של שכבות. הסמנים מוגבלים (150) ומרוקנים דרך coalescing של
`requestAnimationFrame` עם throttling של 200ms. לחיצה על סמן מדגישה את שורת הפיד; לחיצה על שורה
ממרכזת את הגרף ומפעילה פעימה על הסמן.

### רספונסיביות

‏`layout.css` בגישת mobile-first: ב-**‏768px ומעלה** הניווט הוא `.tabbar` שולחני מתחת לכותרת;
ב-**פחות מ-768px** הוא עובר לניווט תחתון קבוע (`.bottomnav`) והטבלאות מתקפלות למצב כרטיסים.

</div>
