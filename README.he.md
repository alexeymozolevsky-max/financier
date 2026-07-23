[English](README.md) | [Русский](README.ru.md) | עברית

<div dir="rtl">

# financier

**financier** היא מערכת מחקרית למסחר אלגוריתמי בקריפטו: מנוע מונחה-אירועים שממזג מיקרו-מבנה של ספר הפקודות, פרופיל נפח, נתוני נגזרים וניתוח סנטימנט חדשות מבוסס LLM לציון קונצנזוס אחד, קובע גודל פוזיציה דרך מנוע סיכונים קפדני ומבצע עסקאות באחד משלושה מעגלים מבודדים לחלוטין — מסחר סימולציה (Paper), מסחר חי (Live) או backtest דטרמיניסטי. טרמינל ווב מציג את הכול בזמן אמת. כל הסטאק רץ מקומית מקובץ `docker-compose.yml` אחד.

## מה המערכת יודעת לעשות

- **רדאר מיקרו-מבנה של ספר הפקודות** — ניתוח בזמן אמת של זרם העסקאות וספר הפקודות: דלתא מצטברת של נפח (CVD), חוסר איזון בזרימת פקודות (OFI) וחומות לימיט ארוכות-חיים; הפלט הוא ציון מנורמל `S_micro`. המצב החם נשמר ב-Redis ושורד הפעלה מחדש של ה-worker.
- **פרופיל נפח** — צובר את זרם העסקאות לפרופילי נפח אופקיים ומחשב מדדים מוסדיים: VWAP, VPOC, VAH/VAL; הפלט הוא הציון `S_vol`. כל החישובים ב-`Decimal`.
- **אשכול נגזרים** — ניתוח funding rate עם מצבים לבחירה (כבוי / בינארי / Z-score סימטרי); הפלט הוא הציון `S_deriv`.
- **סנטימנט חדשות מבוסס LLM‏ (`S_ai`)** — צינור החדשות ממיר כותרות גולמיות לסנטימנט עם טיפוסים קשיחים באמצעות ספריית `instructor`‏ (Tool Calling — ללא ניתוח regex של פלט המודל), עובד מול כל endpoint תואם-OpenAI (כולל vLLM מקומי) ומפיק embeddings טקסטואליים. אינדקס HNSW של pgvector מפעיל את ה-**Time Machine** — חיפוש סמנטי של אירועי שוק דומים מהעבר עם סטטיסטיקת WinRate מצטברת.
- **קונצנזוס QCS ("רמזור")** — ה-Data Fusion Hub ממזג את ציוני האשכולות ל-Quantum Consensus Score‏ (QCS) משוקלל וממפה אותו למצב LONG/SHORT/NEUTRAL עם היסטרזיס אופציונלי. הוא אינו סוחר בעצמו — רק מספק הקשר למנוע הסיכונים.
- **מנוע סיכונים ופוזיציות (Risk & Position Engine)** — לולאת ביצוע מונחית-אירועים: קביעת גודל פוזיציה בשיטת fixed-fractional לפי מרחק הסטופ (תקציב סיכון = אחוז מההון), כניסה בטראנשים, פירמידה, cooldown, הגנת Fat Finger, מגבלות חשיפה ברמת התיק חוצות-מכשירים ומתג Kill Switch גלובלי. מצב הפוזיציות חי ב-Redis עם OCC (בקרת מקביליות אופטימית) על סקריפטי Lua.
- **שלושה מעגלים מבודדים** — `PAPER` (ברירת המחדל; סימולטור ברוקר מובנה עם מנוע matching משלו), `LIVE` (שער Binance אמיתי — הפעלה מודעת בלבד), `BACKTEST` (מסד Redis נפרד, פקודות אמיתיות בלתי אפשריות).
- **Backtest דטרמיניסטי** — מריץ מחדש היסטוריית טיקים מ-TimescaleDB דרך לוגיקת הליבה *האמיתית* בקריאות מתודה ישירות (ללא pub/sub וללא טיימרים), עם פרמטרים של ריאליזם matching‏ (slippage, עמלות maker/taker, השהיית מילוי, מילויים חלקיים). הדוח: Sharpe‏, Sortino, ירידה מקסימלית (max drawdown)‏, winrate‏, profit factor, תוחלת ועקומת הון ב-JSON.
- **תצורת אסטרטגיה בזמן ריצה** — כל מנופי האסטרטגיה (סימן CVD, יציאות, פירמידה, מצב funding, משקלים וסף QCS, ספי מיקרו-מבנה) מרוכזים במודל Pydantic יחיד מבוסס-סכמה; עריכות מה-UI נכנסות לתוקף ללא הפעלה מחדש. כולל את הפריסטים `phaseA` (ברירת מחדל) ו-`legacy` (קו בסיס).
- **טרמינל ווב** — שבע לשוניות: טרמינל, פוזיציות, היסטוריה, יתרה, ייבוא, בקטסט, הגדרות. עדכונים חיים דרך WebSocket; פקודות kill switch / flatten מוגנות בדגלים. Vanilla JS, ללא שלב build.
- **עמידות** — כל stream ו-flusher ארוך-חיים רץ תחת supervisor משימות עם הפעלות מחדש ב-backoff ומעקב תקינות.

## זרימת הנתונים

</div>

```mermaid
flowchart LR
    BIN["Binance<br/>ticks · order book · funding"] --> MICRO["OrderFlowAnalyzer<br/>CVD · OFI · walls → S_micro"]
    BIN --> PROF["VolumeProfiler<br/>VWAP · VPOC · VAH/VAL → S_vol"]
    BIN --> DERIV["Funding analysis<br/>→ S_deriv"]
    NEWS["News feeds"] --> SAI["LLM sentiment<br/>→ S_ai"]

    MICRO --> BUS[("Redis<br/>pub/sub · hot state")]
    PROF --> BUS
    DERIV --> BUS
    SAI --> BUS

    BUS --> HUB["DataFusionHub<br/>QCS consensus"]
    HUB --> BUS
    BUS --> RISK["RiskEngine<br/>sizing · stops · kill switch"]
    RISK --> ROUTER["OrderRouter"]
    ROUTER --> EXEC["Execution adapter<br/>PAPER simulator / LIVE Binance"]

    BUS --> FLUSH["DB flushers"]
    FLUSH --> TSDB[("TimescaleDB<br/>+ pgvector")]

    BUS --> BFF["BFF<br/>FastAPI :8080"]
    TSDB --> BFF
    BFF --> FE["Web terminal<br/>:8090"]
```

<div dir="rtl">

## מבנה המונורפו

</div>

```
financier-public/
├── docker-compose.yml        # full stack: redis, postgres, engine, bff, frontend
├── .env.example              # environment template (copy to .env)
├── .github/workflows/ci.yml  # lint + types + tests
├── engine/                   # trading core — Python 3.12 / FastAPI
│   ├── app/
│   │   ├── adapters/         # Binance (data + LIVE execution), paper broker simulator
│   │   ├── core/             # fusion hub (QCS), risk engine, order router, backtest engine
│   │   ├── services/         # microstructure, volume profiler, news scraper, LLM parser
│   │   ├── workers/          # DB flushers, position monitor, ATR, audit logger
│   │   ├── db/               # SQLAlchemy models, repository
│   │   ├── schemas/          # Pydantic contracts (market / trading / AI)
│   │   ├── scripts/          # backtest CLI, historical importer, embeddings generator
│   │   └── setup_db.py       # idempotent database bootstrap
│   └── tests/                # pytest suite (runs against a real Redis)
├── ui/
│   ├── bff/                  # FastAPI gateway: REST + WebSocket
│   └── frontend/             # vanilla JS web terminal, served by nginx
└── docs/                     # architecture deep dive + research notes
```

<div dir="rtl">

## תיעוד

| מסמך | תוכן |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | צלילה לעומק: זרימת נתונים, אשכולות סיגנלים, הפרדת סביבות, שכבות אחסון, מפתחות Redis, עמידות |
| [docs/RESEARCH.md](docs/RESEARCH.md) | מצב המחקר: מתודולוגיה, אבחון, תיקוני `phaseA`, תוצאות שליליות כנות, שחזוריות |
| [engine/README.md](engine/README.md) | ארכיטקטורת המנוע, מוסכמות ומפת `app/` (לכל תת-תיקייה README משלה) |
| [ui/README.md](ui/README.md) | סקירת שכבת ה-UI: שער BFF + טרמינל ווב |
| [ui/CONTRACT.md](ui/CONTRACT.md) | חוזה ה-REST/WS בין ה-BFF לפרונטאנד |
| [ui/frontend/DESIGN.md](ui/frontend/DESIGN.md) | מערכת העיצוב של טרמינל הווב |
| [CONTRIBUTING.md](CONTRIBUTING.md) | איך לתרום: הקמת סביבה, מוסכמות, רשימת בדיקה ל-PR (באנגלית) |
| [SECURITY.md](SECURITY.md) | מדיניות אבטחה ודיווח פרטי על פגיעויות (באנגלית) |

## התחלה מהירה

דרישות: Docker עם תוסף Compose.

</div>

```bash
git clone <this-repo>
cd financier-public

# 1. Configure the environment (defaults run PAPER)
cp .env.example .env

# 2. Build and start the stack: redis, postgres, engine, bff, frontend
docker compose up -d --build

# 3. Initialize the database schema (idempotent — safe to re-run)
docker compose exec engine python -m app.setup_db
```

<div dir="rtl">

לאחר העלייה:

| שירות | כתובת | ייעוד |
|---|---|---|
| engine | http://localhost:8000/health | ‏API של ליבת המסחר / health |
| bff | http://localhost:8080 | שער REST + WebSocket |
| frontend | http://localhost:8090 | טרמינל הווב |

‏Redis‏ (6379) ו-PostgreSQL‏ (5432) קשורים ל-`127.0.0.1` בלבד.

להרצת backtest יש לטעון תחילה היסטוריית טיקים (לשונית **ייבוא** בטרמינל או `app/scripts/historical_importer.py`), ואז:

</div>

```bash
docker compose exec engine python -m app.scripts.run_backtest \
    --ticker BTCUSDT --from 2024-01 --to 2024-03 --capital 10000
```

<div dir="rtl">

## תצורה

כל ההגדרות מגיעות ממשתני סביבה — הרשימה המלאה והמוערת נמצאת ב-[.env.example](.env.example). העיקריות:

| משתנה | משמעות |
|---|---|
| `ENVIRONMENT` | בידוד מעגלים: `PAPER` (ברירת מחדל) / `LIVE` (פקודות אמיתיות!) / `BACKTEST` |
| `DATABASE_URL`, `REDIS_URL` | חיבורי אחסון כפי שהם נראים מתוך רשת ה-Docker |
| `BROKER_BASE_URL`, `BROKER_API_KEY`, `BROKER_API_SECRET` | גישה לבורסה |
| `LLM_API_KEY`, `LLM_BASE_URL` | כל endpoint תואם-OpenAI עבור סיגנל סנטימנט החדשות `S_ai` (‏base URL ריק ← api.openai.com) |
| `MAX_CAPITAL_RISK_PCT` | תקציב סיכון לעסקה, אחוז מההון (fixed-fractional) |
| `MAX_POSITION_SIZE_PCT` | תקרת Fat Finger: שווי פוזיציה מקסימלי, אחוז מההון |
| `ATR_MULTIPLIER` | מרחק הסטופ ביחידות ATR |
| `BFF_ALLOW_COMMANDS` | קבלת פקודות kill switch / flatten מטרמינל הווב (יש לכבות או להוסיף שכבת אימות לפני כל פריסה ציבורית או LIVE) |
| `BFF_ENABLE_REAL_FLATTEN` | סגירה אמיתית של כל הפוזיציות חבויה מאחורי הדגל הזה ומופעלת רק במודע |

רישום המכשירים (`INSTRUMENTS` ב-`docker-compose.yml`) הוא מערך JSON של תצורות פר-טיקר; במעגל PAPER המנוע סוחר בכמה מכשירים במקביל כבר כברירת מחדל.

## בדיקות ו-CI

חבילת הבדיקות של המנוע (21 מודולים) מכסה מיקרו-מבנה, פרופיל נפח, fusion hub, קביעת גודל והגנות של מנוע הסיכונים, מחזור חיי פוזיציה / PnL, מילויי order router, ‏matching של הבקטסט ובקטסט מקצה לקצה (e2e). הבדיקות רצות מול **Redis אמיתי** על `db=15` מבודד — סמנטיקת Lua/OCC אמיתית, לא אמולציה.

</div>

```bash
cd engine
pip install -r requirements-dev.txt
pytest tests -q          # requires a local Redis on 6379
```

<div dir="rtl">

‏CI‏ ([.github/workflows/ci.yml](.github/workflows/ci.yml)) מריץ `ruff` (לינט), `mypy` (טיפוסים) ו-`pytest` על כל push ו-pull request.

## סטטוס הפרויקט

זהו אב-טיפוס מחקרי המוצג בכנות — לא מכונת כסף:

- התשתית עובדת מקצה לקצה: מעגל ה-PAPER סוחר על נתוני שוק חיים, וה-backtest דטרמיניסטי ועושה שימוש חוזר בלוגיקת הליבה האמיתית.
- **האסטרטגיה עדיין אינה רווחית out-of-sample.** תוצאות בקטסט על נתוני in-sample אינן מכלילות מחוץ למדגם; העבודה על איכות הסיגנלים ועל מודעות לעלויות נמשכת. מצב המחקר הנוכחי, המתודולוגיה והתוצאות השליליות הידועות מתוארים ב-[docs/RESEARCH.md](docs/RESEARCH.md).
- הפריסט `legacy` משמר בכוונה את ההתנהגות המפסידה הקודמת כקו בסיס בר-שחזור להשוואה מול `phaseA`.

## כתב ויתור

הפרויקט מיועד **למטרות לימוד ומחקר בלבד**. שום דבר כאן אינו ייעוץ פיננסי. מסחר במטבעות קריפטו כרוך בסיכון ממשי להפסד — מסחר אוטומטי עלול להגביר אותו. מעגל ה-`LIVE` שולח פקודות אמיתיות לבורסה אמיתית; הפעלתו היא על אחריותכם הבלעדית. המחברים אינם נושאים באחריות להפסדים כלשהם.

## ייחוס

כל ההערות בקוד וכל התיעוד ברפוזיטורי הזה (קובצי README, ‏`docs/`) נוצרו על ידי עוזר הבינה המלאכותית Claude‏ (Anthropic) על בסיס קוד המקור.

## רישיון

[MIT](LICENSE) © 2026 Alexey Mozolevsky

</div>
