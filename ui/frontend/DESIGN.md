# DESIGN.md — `financier` web-terminal design system

> RU: Дизайн-система веб-терминала `financier`: CSS-токены, классы, анатомия компонентов, правила цветов PnL/статусов, сетки и адаптив.
> EN: Design system of the `financier` web terminal: CSS tokens, class inventory, component anatomy, PnL/status color rules, grids and responsive behavior.
> HE: <span dir="rtl">מערכת העיצוב של טרמינל `financier`: טוקני CSS, מחלקות, אנטומיית קומפוננטות, כללי צבע ל-PnL וסטטוסים, רשתות ורספונסיביות.</span>

This document is the contract between the design and the vanilla-JS frontend.
It describes the CSS classes, component anatomy (which HTML nodes/classes are
expected), PnL/status color rules, grids/breakpoints, and font loading.
**Write markup against these classes** — the CSS is already written; do not add
ad-hoc inline styles (extend by editing the files in `src/styles/`).

Source of truth for the data layer — [`../CONTRACT.md`](../CONTRACT.md)
(REST/WS contracts). The UI has 7 tabs — Terminal, Positions, History,
Balance/Stats, Import, Backtest, Settings — and the design system covers
exactly these.

---

## 1. Files and load order

In `index.html`, strictly in this order (the cascade matters):

```html
<link rel="stylesheet" href="/src/styles/tokens.css" />
<link rel="stylesheet" href="/src/styles/base.css" />
<link rel="stylesheet" href="/src/styles/typography.css" />
<link rel="stylesheet" href="/src/styles/components.css" />
<link rel="stylesheet" href="/src/styles/signals.css" />
<link rel="stylesheet" href="/src/styles/layout.css" />
```

| File | Purpose |
|---|---|
| `tokens.css` | CSS custom properties (`:root`): palette, typography, spacing, radii, shadows, durations, z-indexes, shell sizes, breakpoints (informative). Dark theme is the default; light theme via `data-theme="light"` on `<html>` or `prefers-color-scheme`. |
| `base.css` | reset, box-sizing, body background/color, scrollbars, `focus-visible`, `sr-only`/`skip-link`, `prefers-reduced-motion`, `prefers-contrast`, safe-area. |
| `typography.css` | text scale (`.t-*`), **numeric classes (`.num`, `.col-num`)**, the "—" badge (`.dash`), price flash (`.flash-up`/`.flash-down`). |
| `components.css` | components: buttons, fields, panels, KPI, table, pills, statuses, consensus, feed, order book, progress, toast, modal, dropdown, switch, notice/empty-state, strategy config form. |
| `signals.css` | on-chart signal layer: legend chips, signal tooltip, fresh-signal pulse, consensus tint on the chart host, active feed-row highlight. |
| `layout.css` | app shell (header/tab navigation/bottom navigation), grids, responsive rules (mobile-first), card mode for tables. |

---

## 2. Fonts (no build step — link them in `index.html`)

UI — **Inter**; numbers — **JetBrains Mono** (`tabular-nums`). System fallbacks
are already in `--font-ui`/`--font-mono`, so the terminal stays readable even
without web fonts.

**Option A — CDN** (simple; the browser needs internet access):
```html
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet" />
```

**Option B — self-hosted (recommended for production behind nginx, no external
dependencies):** put the `.woff2` files into `src/assets/fonts/`, uncomment the
`@font-face` block at the end of `typography.css`, and adjust the paths.
`font-display: swap` is already set.

---

## 3. The golden rule: NUMBERS

Every number (price, qty, PnL, %, time, id, score) **must** be monospaced with
`tabular-nums` — otherwise columns "jump" on each tick and digits do not align.

- Inline number: `<span class="num">61 492.10</span>`.
- Numeric table column: class `.col-num` on both `<th>` and `<td>` (right-align + mono + tnum).
- Sizes: `.num-xs .num-sm .num-md .num-lg .num-xl .num-hero`; de-emphasized: `.num--dim`.
- Signed color is set by JS via class: `.num--up` / `.num--down` / `.num--neutral`.

### PnL/change color rule (see `../CONTRACT.md` §7, §9)
| Value | Class | Token |
|---|---|---|
| `> 0` | `.num--up` | `--up` `#10b981` |
| `< 0` | `.num--down` | `--down` `#ef4444` |
| `== 0` / `null` | `.num--neutral` | `--neutral` `#64748b` |

- Signed numbers **always carry an explicit sign**: `+2.41%`, `−18.30`. Use
  U+2212 (`−`) for the displayed minus (aligns better in mono), or a plain `-` —
  either way, be consistent.
- **`null`/empty/orphan field → `—`**, never `undefined`/`NaN`/`0`:
  `<span class="dash" aria-label="no data">—</span>`.
  Orphan fields per the contract: `applied_kelly_fraction`, `wall_score`,
  `oi_momentum`, `spot_perp_basis`, `liq_cascade_intensity`, `options_gex`.

---

## 4. Palette (semantic tokens — use THEM, not raw HEX)

| Role | Token | Value (dark) |
|---|---|---|
| App background | `--bg` | `#0a0e1a` |
| Surface (cards/tables/header) | `--surface` | `#0f172a` |
| Nested/hover surface | `--surface-2` | `#16203a` |
| Raised (modals/popovers/active row) | `--surface-raised` | `#1e293b` |
| Sunken (inputs, order-book background) | `--surface-sunken` | `#070b14` |
| Primary text (off-white) | `--text` | `#f1f5f9` |
| Secondary text | `--text-secondary` | `#94a3b8` |
| Muted text / "—" / placeholder | `--text-muted` | `#64748b` |
| Rise / LONG / BUY / profit | `--up` | `#10b981` |
| Fall / SHORT / SELL / loss | `--down` | `#ef4444` |
| Accent / focus / links / interactive | `--accent` | `#38bdf8` |
| Warning / reconnecting | `--warning` | `#fbbf24` |
| Neutral / zero / NEUTRAL | `--neutral` | `#64748b` |
| Info (intents / AI signals) | `--info` | `#818cf8` |
| Primary border | `--border` | `#334155` |
| Subtle border (rows/cells) | `--border-subtle` | `#16203a` |

"Soft" wash backgrounds for pills/rows: `--up-soft`, `--down-soft`,
`--accent-soft`, `--warning-soft`, `--neutral-soft`. Focus outline:
`--focus-shadow` (applied automatically via `:focus-visible`).

---

## 5. App shell — `layout.css`

```html
<body>
  <a class="skip-link" href="#main">Skip to content</a>

  <header class="app-header">
    <div class="app-header__brand">
      <span class="app-header__logo"><span class="mark">◆</span> financier</span>
      <button class="ticker-select" aria-haspopup="listbox">
        BTCUSDT <span class="caret">▾</span>
      </button>
    </div>
    <div class="app-header__center">
      <span class="num num-hero">61 492.10</span>
      <span class="num num--up">+1.24%</span>
    </div>
    <div class="app-header__actions">
      <span class="ws-status ws-status--connected"><span class="ws-status__dot"></span>Live</span>
      <span class="env-badge env-badge--paper">PAPER</span>
      <button class="btn btn--danger" data-kill>
        <span class="icon">⏻</span><span class="btn-label">Kill switch</span>
      </button>
      <button class="btn btn--warn" data-flatten>
        <span class="icon">✕</span><span class="btn-label">Flatten</span>
      </button>
    </div>
  </header>

  <nav class="tabbar" role="tablist"><!-- 7 tabs (desktop/tablet) --></nav>

  <main id="main" class="app-main"><!-- active view --></main>

  <nav class="bottomnav" role="tablist"><!-- the same 7 tabs (mobile) --></nav>

  <div class="toast-stack" aria-live="polite"></div>
  <!-- modal-overlay is mounted on demand -->
</body>
```

A tab (identical markup in `.tabbar` and `.bottomnav`):
```html
<a class="tab" role="tab" aria-selected="true" href="#/terminal">
  <span class="tab__icon">▤</span><span class="tab__label">Terminal</span>
</a>
```
- Routes: `#/terminal`, `#/positions`, `#/history`, `#/account`, `#/importer`,
  `#/backtest`, `#/settings`.
- Active tab: `aria-selected="true"` (CSS highlights it and draws the indicator).
- Icons — Unicode/inline SVG (no icon libraries).

Layout utilities (`layout.css`): `.stack` / `.stack-sm` (vertical rhythm),
`.row` / `.row-between`, `.spacer`, and the per-view header
`.view-header` (+ `__title`, `__tools`).

---

## 6. Components — anatomy

### 6.1 Buttons `.btn`
Base `.btn` + variant + size. Variants: `--primary --ghost --outline --up --down --danger --warn`.
Sizes: `--sm --md (default) --lg`, plus `--block`, `--icon`.
- Dangerous commands: `.btn--danger` (Kill switch), `.btn--warn` (Flatten). When
  the kill switch is engaged → add `.is-active` (the button "burns" red).
- States (hover/active/disabled/focus-visible) are already in the CSS. Disabled —
  via `disabled` or `aria-disabled="true"`.

### 6.2 Fields `.field`
```html
<div class="form-row">
  <label class="t-label" for="yr">Start year</label>
  <input id="yr" class="field field--num" type="number" />
</div>
```
- Groups: `.form-grid` (responsive field grid).
- Select: `<select class="field">` (custom arrow is already in the CSS).
- Segmented control (history status filter): `.segmented` with `<button aria-pressed>`
  (active segment also gets `.is-active`).
- Validation error: `.field--invalid`.

### 6.3 Panel `.panel`
```html
<section class="panel">
  <header class="panel__head">
    <h2 class="panel__title">Order book</h2>
    <div class="panel__actions"><!-- buttons --></div>
  </header>
  <div class="panel__body"><!-- content --></div>
  <!-- for tables: .panel__body--flush (no padding) -->
</section>
```

### 6.4 KPI card `.kpi`
```html
<article class="kpi kpi--up">
  <span class="kpi__label t-label">Realized PnL</span>
  <span class="kpi__value num num-xl num--up">+1 250.50</span>
  <span class="kpi__delta num num--up">▲ +2.4%</span>
  <div class="kpi__spark"><!-- sparkline SVG --></div>
</article>
```
Card grid: `.kpi-grid`. Signed left-edge strip: `.kpi--up / --down / --accent`.

### 6.5 Dense table `.dt` (Positions/History/Orders)
```html
<div class="table-scroll" tabindex="0" role="region" aria-label="Open positions">
  <table class="dt dt--zebra">
    <thead>
      <tr>
        <th>Ticker</th>
        <th>Side</th>
        <th>Status</th>
        <th class="col-num">Qty</th>
        <th class="col-num">Entry</th>
        <th class="col-num">PnL</th>
      </tr>
    </thead>
    <tbody>
      <tr>
        <td><span class="fw-semibold">BTCUSDT</span></td>
        <td><span class="pill pill--solid-up">LONG</span></td>
        <td><span class="status-pill status-pill--open">OPEN</span></td>
        <td class="col-num">0.0500</td>
        <td class="col-num">61 200.00</td>
        <td class="col-num num--up">+14.60</td>
      </tr>
    </tbody>
  </table>
</div>
```
- **Numeric columns — `.col-num`** on both `<th>` and `<td>` (right-align + mono + tnum).
- `.dt--zebra` — row striping; `.dt--cozy` — taller rows; `.dt--pin-first` —
  pins the first column (ticker) during horizontal scroll; best on narrow screens.
- Sticky header works out of the box (requires the `.table-scroll` scroll container).
- The container gets `tabindex="0"` — keyboard scrolling (a11y), focus is visible.
- Sortable header: `<th class="is-sortable" aria-sort="ascending">…<span class="sort-ind">▲</span></th>`.
- Empty/loading: row `<tr><td colspan="N"><div class="dt-empty">No data</div></td></tr>`;
  skeleton — `<span class="skeleton"></span>` inside cells.

**Master-detail (History: position → its orders).** Clickable row
`.is-expandable`; expanded — `.is-expanded`; detail row:
```html
<tr class="dt-detail"><td colspan="N"><div class="dt-detail__inner">
  <table class="dt"><!-- the position's orders --></table>
</div></td></tr>
```

### 6.6 Direction pills and statuses
- Trade direction (BUY/LONG → up, SELL/SHORT → down):
  `.pill .pill--up` / `.pill--down` (soft) or `.pill--solid-up` / `.pill--solid-down` (prominent).
- **Status pill** (dot + text), class per status:

| Position status | Class |
|---|---|
| ACCUMULATING | `.status-pill--accumulating` |
| OPEN | `.status-pill--open` |
| TRAILING | `.status-pill--trailing` |
| CLOSED | `.status-pill--closed` |
| LIQUIDATED | `.status-pill--liquidated` |

| Order status | Class |
|---|---|
| PENDING / OPEN | `.status-pill--pending` |
| PARTIAL | `.status-pill--partial` |
| FILLED | `.status-pill--filled` |
| CANCELED | `.status-pill--canceled` |
| REJECTED | `.status-pill--rejected` |
| TIMEOUT | `.status-pill--timeout` |

```html
<span class="status-pill status-pill--open">OPEN</span>
```

### 6.7 Environment badge (header) `.env-badge`
`--paper` (accent) / `--backtest` (info) / `--live` (red, pulsing — real money).
JS sets the modifier from `environment` in `/api/account/balance`.

### 6.8 WS status `.ws-status`
`--connected` (green pulsing dot) / `--reconnecting` (yellow blinking) /
`--down` (red). JS switches it based on socket state.
```html
<span class="ws-status ws-status--connected"><span class="ws-status__dot"></span>Live</span>
```

### 6.9 Consensus traffic light (QCS) `.consensus`
```html
<div class="consensus consensus--long">
  <span class="consensus__dir">LONG</span>
  <div class="consensus__qcs">
    <div class="consensus__bar"><span style="width:72%"></span></div>
    <span class="num consensus__qcs-val">0.72</span>
  </div>
  <div class="consensus__scores">
    <div class="score-chip"><span class="score-chip__label">micro</span><span class="score-chip__val num--up">+0.30</span></div>
    <div class="score-chip"><span class="score-chip__label">vol</span><span class="score-chip__val num--up">+0.41</span></div>
    <div class="score-chip"><span class="score-chip__label">deriv</span><span class="score-chip__val num--down">−0.12</span></div>
    <div class="score-chip"><span class="score-chip__label">ai</span><span class="score-chip__val num--neutral">0.00</span></div>
  </div>
</div>
```
- Modifier by `direction`: `.consensus--long` / `--short` / `--neutral`.
- QCS bar: inline `width` (0..100% = qcs 0..1). The scale already carries a tick
  at the activation threshold `QCS_THRESHOLD = 0.65` (65% from the left).
- 4 clusters: `s_micro`, `s_vol`, `s_deriv`, `s_ai` — each with signed color.

### 6.10 Event feed (right rail) `.feed`
```html
<ul class="feed scroll-thin">
  <li class="feed__item feed__item--exec">
    <span class="feed__time num">12:30:05</span>
    <span class="feed__tag pill pill--up">EXEC</span>
    <span class="feed__msg">BUY 0.01 @ 61 480.00</span>
  </li>
</ul>
```
Left-edge strip by type: `--exec` (up), `--order` (accent), `--anomaly` (warn),
`--ai` (info), `--audit` (neutral). New rows appear with an animation.
Channel → type: `trading:executions`→exec, `trading:orders|intents`→order,
`market_data:anomalies`→anomaly, `ai_context:signals`→ai, `telemetry:audit_log`→audit.
A row highlighted from the chart gets `.feed__item--active` (see 6.14).

### 6.11 Order book `.ob`
```html
<div class="ob">
  <div class="ob__side ob__side--asks">
    <div class="ob__row"><i class="ob__depth" style="width:42%"></i><span class="ob__price">61 500.0</span><span class="ob__qty">1.245</span></div>
  </div>
  <div class="ob__spread"><span class="num">61 492.1</span><span class="t-muted num">0.03%</span></div>
  <div class="ob__side ob__side--bids">
    <div class="ob__row"><i class="ob__depth" style="width:30%"></i><span class="ob__price">61 480.0</span><span class="ob__qty">0.870</span></div>
  </div>
</div>
```
Asks are red (rendered bottom-up), bids are green; `width` on `.ob__depth` is
the cumulative-volume share. Source: WS `market_data:orderbook`.

### 6.12 Macro strip `.metric-strip` (VWAP/VPOC/funding)
```html
<div class="metric-strip">
  <span class="metric"><span class="metric__label">VWAP</span><span class="metric__val">61 350.2</span></span>
  <span class="metric"><span class="metric__label">VPOC</span><span class="metric__val">61 100.0</span></span>
  <span class="metric"><span class="metric__label">Funding</span><span class="metric__val num--down">−0.012%</span></span>
  <span class="metric"><span class="metric__label">OI mom.</span><span class="dash">—</span></span>
</div>
```
Orphan fields (`oi_momentum` etc.) — `.dash`.

### 6.13 Sparkline / chart
- Sparkline (KPI/equity preview): SVG with classes `.sparkline`,
  `path.spark-line`, `path.spark-area`; sign — `.is-up`/`.is-down` on the SVG root.
- lightweight-charts (Terminal/Equity): mount inside `<div class="chart-host">`
  (it is `position: relative` — the signal layer anchors to it). Optional legend
  overlay — `.chart-host__overlay`.

### 6.14 On-chart signal layer — `signals.css`
Layer filter legend — chips above the chart:
```html
<div class="signal-legend" role="group" aria-label="Chart layers">
  <button class="chip" role="switch" aria-checked="true" data-layer="anomaly">
    <i class="chip__glyph chip__glyph--arrow"></i>
    Anomalies
    <span class="chip__count">12</span>
  </button>
  <!-- ... -->
</div>
```
- Chip state: `aria-checked="true|false"` (off state can also be forced with `.chip--off`).
- Glyph shapes: `.chip__glyph--arrow / --circle / --square / --line` (the line
  glyph is for price-line layers: VWAP/VPOC/VAH/VAL).
- Glyph color is keyed by `data-layer`: `anomaly`/`intent` → warning,
  `exec` → up, `consensus`/`order`/`vwap` → accent, `ai` → info,
  `vpoc` → warning, `vah`/`val` → neutral.
- Marker count inside the chip: `.chip__count` (mono, tabular).

Signal tooltip (a single reusable node, positioned absolutely inside `.chart-host` by JS):
```html
<div class="signal-tooltip" hidden>
  <div class="signal-tooltip__kind signal-tooltip__kind--anomaly">ANOMALY</div>
  <div class="signal-tooltip__row">
    <span class="signal-tooltip__label">Time</span>
    <span class="signal-tooltip__val">12:30:05</span>
  </div>
</div>
```
Heading color per type: `__kind--anomaly / --exec / --consensus / --order /
--intent / --ai`. Signed values: `.signal-tooltip__val--up / --down`.

- Fresh-signal pulse: `.signal-pulse` — an expanding ring placed by JS at the
  marker's chart coordinates; plays once (`forwards`).
- Consensus direction tint: `.chart-host--long / --short / --neutral` — a 3px
  inset edge strip on the chart host, toggled by JS from the QCS direction.
- Clicking a chart marker highlights the matching feed row via `.feed__item--active`.
- `prefers-reduced-motion` turns the pulse/tint/fade into static states.

### 6.15 Progress bar (import) `.progress`
```html
<div class="progress" role="progressbar" aria-valuenow="42" aria-valuemin="0" aria-valuemax="100">
  <div class="progress__fill" style="width:42%"></div>
</div>
```
Color: `.progress--up/--warn/--down`. While `months_total` is unknown, use
`.progress--indeterminate` (animated stripe).

### 6.16 Toast `.toast` (inside the `.toast-stack` container)
```html
<div class="toast toast--success" role="status">
  <span class="toast__icon">✓</span>
  <div class="toast__body"><strong>Kill switch engaged</strong><span>New entries are blocked</span></div>
  <button class="toast__close" aria-label="Close">×</button>
</div>
```
Variants: `--success --error --warn --info`. The `.toast-stack` container is
`aria-live="polite"` (for errors prefer `role="alert"` on the toast itself).
Dismissal: add `.is-leaving` → remove on `animationend`.

### 6.17 Modal `.modal` (double-confirm for Kill switch / Flatten)
```html
<div class="modal-overlay" data-open>
  <div class="modal" role="dialog" aria-modal="true" aria-labelledby="m-title">
    <!-- ONLY when environment === "LIVE": -->
    <div class="modal__danger-banner"><span class="icon">⚠</span> LIVE TRADING — real money</div>
    <header class="modal__head">
      <h2 id="m-title" class="modal__title">Flatten all positions</h2>
      <button class="modal__close btn btn--icon btn--ghost" aria-label="Close">×</button>
    </header>
    <div class="modal__body">
      <p>In the default safe mode, Flatten <strong>escalates to the Kill switch</strong>:
      it blocks new entries and add-ons but <strong>does not close</strong>
      already-open positions.</p>
    </div>
    <footer class="modal__foot">
      <button class="btn btn--ghost" data-cancel>Cancel</button>
      <button class="btn btn--danger" data-confirm>Confirm</button>
    </footer>
  </div>
</div>
```
- Show: add the `data-open` attribute on `.modal-overlay`.
- Render `.modal__danger-banner` **only** when `environment === "LIVE"`
  (see `../CONTRACT.md` §10).
- A11y (handled by JS): focus trap inside the modal, Esc closes, focus returns
  to the initiating button, background gets `inert`/`aria-hidden`. The command
  is sent ONLY after the second confirmation (double confirm).

### 6.18 Strategy config form (Settings / Backtest tabs)
The runtime-config form for the strategy (the `phaseA` preset is the default
parameter set; the `legacy` preset restores the previous behavior — both are
preset keys in the code, applied via `POST /api/config/preset`):
- `.cfg-group` — a group of fields;
- `.cfg-toggle` — checkbox toggle for boolean fields;
- `.cfg-instr` + `.cfg-instr-table` — per-ticker microstructure threshold table
  (numeric inputs use `.field--num`).

### 6.19 Misc
- `.dropdown` + `.dropdown__menu` + `.dropdown__item` — ticker selector
  (only BTCUSDT is live; other tickers are `disabled`).
- `.switch` (`aria-checked`) — toggle (e.g. table density).
- `.notice` (`--warn/--accent/--danger`) — warning banner (e.g. the backtest
  "replay engine — on the roadmap" notice, the Flatten explanation).
- `.empty-state` — empty data / tab placeholder.

---

## 7. Grids and responsive behavior (mobile-first)

Breakpoints (informative in `tokens.css`, applied as `min-width` in `layout.css`):

| Break | Width | What changes |
|---|---|---|
| base | < 480 | Mobile: bottom navigation, **tables → cards** (`.record-card`), header price hidden, icon-only buttons, KPI 1–2 cols. |
| sm | ≥ 480 | KPI 2–3 cols, cards 3 cols. |
| md | ≥ 768 | Tablet: desktop tab navigation (`.tabbar`), bottom nav hidden, header price shown, **full tables**, buttons with labels. |
| lg | ≥ 1024 | Inside the Terminal, chart and order book side by side (`.terminal-top`). |
| xl | ≥ 1280 | Terminal in 2 columns: content + **right feed rail** (sticky). |
| 2xl | ≥ 1600 | Wider rail, more breathing room. |

### Terminal layout
```html
<div class="terminal-grid">
  <section class="terminal-grid__main">
    <div class="terminal-top">
      <div class="panel"><!-- chart-host --></div>
      <div class="panel"><!-- order book .ob --></div>
    </div>
    <div class="consensus …"></div>
    <div class="metric-strip"></div>
  </section>
  <aside class="terminal-grid__rail">
    <section class="panel"><div class="panel__body--flush"><ul class="feed"></ul></div></section>
  </aside>
</div>
```
Mobile-first: one column (the rail drops below, the feed is height-limited);
at ≥xl — two columns, the rail is sticky at viewport height.

### Table ↔ cards (mobile)
Recommendation: **separate renders** — a `.record-list` of `.record-card` on
mobile, `<table class="dt">` at ≥md. The `.show-mobile` / `.show-desktop`
utilities let you switch without JS measurement if you render both variants.
Card anatomy:
```html
<article class="record-card">
  <header class="record-card__head">
    <span class="record-card__title">BTCUSDT <span class="pill pill--solid-up">LONG</span></span>
    <span class="status-pill status-pill--open">OPEN</span>
  </header>
  <dl class="record-card__rows">
    <div class="record-card__row"><dt>Qty</dt><dd class="num">0.0500</dd></div>
    <div class="record-card__row"><dt>Entry</dt><dd class="num">61 200.00</dd></div>
    <div class="record-card__row"><dt>PnL</dt><dd class="num num--up">+14.60</dd></div>
  </dl>
</article>
```
Card master-detail (mobile counterpart of the expandable table row):
`.record-card--expandable` + a `.record-card__detail` block inside.

### Container queries
`.cq` sets `container-type: inline-size` — the KPI grid and consensus clusters
adapt to the **parent's** width (useful in narrow columns), not the viewport's.

---

## 8. Accessibility (mandatory)

- Text contrast ≥ 4.5:1, UI/borders ≥ 3:1 (the palette is tuned for WCAG 2.2 AA;
  primary text is off-white `#f1f5f9`, not pure white — less glare).
- `:focus-visible` provides a visible outline (`--focus-shadow`) on all
  interactive elements — **never remove** `outline` without a replacement.
- Semantics: `<table>` for tables (not div grids); `role="tablist"/"tab"` for
  navigation; `role="dialog" aria-modal` for modals; `aria-live` for toasts/feed;
  `<button>` for actions.
- Table headers hidden on mobile — via `.sr-only` (clip), not `display:none`.
- Touch targets ≥ 44px (bottom navigation, mobile buttons). Do not block zoom.
- `prefers-reduced-motion` is respected (animations are nearly disabled), as is
  `prefers-contrast`.
- Color is never the only means of conveying information: status pills and direction repeat
  the color in text (OPEN/LONG/…); the consensus shows the direction as text,
  not only as a dot.
- `.skip-link` first in `<body>` (jump to `#main`).

---

## 9. Quick reference

- **Numbers:** always `.num` (inline) / `.col-num` (columns). Signed color — `.num--up/--down/--neutral`. `null` → `.dash`.
- **Shell:** `.app-header` + `.tabbar` (desktop) + `.bottomnav` (mobile) + `.app-main`.
- **Terminal:** `.terminal-grid` (content + right rail), `.terminal-top` (chart | order book), `.consensus`, `.metric-strip`, `.feed`, `.ob`, `.chart-host`.
- **Signal layer:** `.signal-legend`/`.chip` (layer toggles), `.signal-tooltip`, `.signal-pulse`, `.chart-host--long/--short/--neutral`, `.feed__item--active`.
- **Data lists:** `.dt` (desktop table) ↔ `.record-card` (mobile). Statuses — `.status-pill--*`, direction — `.pill--solid-up/down`.
- **Balance/Stats:** `.kpi`/`.kpi-grid` + `.chart-host` (equity).
- **Import:** `.progress` + a `.field` form.
- **Backtest:** `.notice--warn` ("replay engine — on the roadmap") + `.empty-state` + an equity scaffold on the `/api/stats/equity_curve` format.
- **Settings:** strategy config form (`.cfg-group`, `.cfg-toggle`, `.cfg-instr-table`) with the `phaseA` / `legacy` presets.
- **Commands:** `.btn--danger` (Kill switch, `.is-active` when engaged), `.btn--warn` (Flatten) → `.modal` double-confirm (+ `.modal__danger-banner` on LIVE) → `.toast` confirmation.
- **States:** `.env-badge--paper/live/backtest`, `.ws-status--connected/reconnecting/down`.
- Icons — Unicode/inline SVG. Theme — dark (default); the tokens are ready for light as well.

---

## Attribution

For attribution of this document, see the [repository README](../../README.md#attribution).
