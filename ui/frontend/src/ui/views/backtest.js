/**
 * backtest.js — вью-модуль «Бэктест» (вкладка 6/6): форма параметров, настройки
 * стратегии по схеме, статус-баннер, equity-график и KPI-плейсхолдеры. Пока
 * replay-движок не реализован, POST /api/backtest возвращает
 * status:"unsupported" — вью-модуль честно показывает предупреждение, пустой график
 * и прочерки, без какой-либо имитации данных.
 *
 * backtest.js — the "Backtest" view (tab 6/6). Currently an honest stub:
 * POST /api/backtest returns status:"unsupported", so the view renders a
 * .notice--warn status banner, an empty area chart and KPI placeholders ("—"),
 * strictly driven by the BFF response — no simulated data. The DOM is already
 * shaped for the future replay engine: points
 * (Array<{time,equity,realized_pnl,drawdown}>) go to _equityChart.setData(...),
 * while max_drawdown, start_equity and
 * summary.{winrate,profit_factor,expectancy,total_realized_pnl} fill the
 * [data-kpi="..."] nodes — only the fill logic in _applyResult() will need to
 * change, not the UI. mount/unmount contract: _equityChart and _resizeObs are
 * torn down in unmount().
 *
 * ‎backtest.js — תצוגת ה-Backtest (לשונית 6/6): טופס פרמטרים, הגדרות אסטרטגיה
 * מבוססות סכמה, גרף equity ומדדי KPI. כל עוד מנוע ה-replay אינו ממומש,
 * POST /api/backtest מחזיר status:"unsupported", והתצוגה מציגה באנר אזהרה כן,
 * גרף ריק ומקומות שמורים — ללא הדמיית נתונים; ה-DOM כבר ערוך לקליטת נתונים
 * אמיתיים ללא שינויי UI.
 */

import { postBacktest, getConfig } from '/src/core/api.js';
import { createPriceChart } from '/src/ui/components/chart.js';
import { buildConfigForm } from '/src/ui/components/configForm.js';
// format.js (dash etc.) is used by the commented-out _applyResult() block below
// import { dash } from '/src/core/format.js';
import { toast } from '/src/ui/components/toast.js';

/** Schema-driven strategy form + presets fetched from the engine. */
let _strategyForm = null;
let _strategyHost = null;
let _strategyPresets = null;

// ---------------------------------------------------------------------------
// Module state
// ---------------------------------------------------------------------------

/** @type {{ setData: function, destroy: function }|null} */
let _equityChart = null;

/** @type {ResizeObserver|null} */
let _resizeObs = null;

/** KPI nodes (populated in mount, reset in unmount) */
const _kpiNodes = {};

/** Node for the note field from the BFF response */
let _noteNode = null;

/** Status banner node (visibility is toggled) */
let _statusBannerNode = null;

/** job_id of the last run (for a possible future GET polling endpoint) */
let _lastJobId = null;

/**
 * Mount counter — guard against the setTimeout(0) race.
 * Every _cleanup() call (including the one before unmount) increments the
 * counter, and the setTimeout callback checks it: if seq !== _mountSeq the
 * component has already been unmounted — the chart is not created, no leak.
 */
let _mountSeq = 0;

// ---------------------------------------------------------------------------
// Available strategies (future engine work extends this list without UI edits)
// ---------------------------------------------------------------------------
const STRATEGIES = [
  { value: 'qcs_default', label: 'QCS Default (основная)' },
];

// ---------------------------------------------------------------------------
// KPI placeholder definitions — mirror the backtest response format
// (summary + equity_curve)
// ---------------------------------------------------------------------------
const KPI_DEFS = [
  { key: 'start_equity',        label: 'Начальный капитал',    unit: 'USDT' },
  { key: 'total_realized_pnl',  label: 'Итоговый PnL',         unit: 'USDT', signed: true },
  { key: 'max_drawdown',        label: 'Макс. просадка',        unit: 'USDT', signed: true },
  { key: 'winrate',             label: 'Winrate',               unit: '%',    isPct: true  },
  { key: 'profit_factor',       label: 'Profit Factor',         unit: ''     },
  { key: 'expectancy',          label: 'Expectancy',            unit: 'USDT', signed: true },
  { key: 'total_trades',        label: 'Сделок',                unit: ''     },
];

// ---------------------------------------------------------------------------
// mount
// ---------------------------------------------------------------------------

export function mount(container) {
  _cleanup();
  container.innerHTML = '';

  // --- Heading ---
  const heading = document.createElement('h1');
  heading.className = 't-heading';
  heading.textContent = 'Бэктест';
  container.appendChild(heading);

  // --- Parameter form ---
  container.appendChild(_buildForm());

  // --- Strategy settings: the same knobs as for live trading ---
  _strategyHost = document.createElement('section');
  _strategyHost.className = 'panel';
  _strategyHost.style.marginTop = 'var(--space-5, 1.25rem)';
  container.appendChild(_strategyHost);
  _loadStrategy();

  // --- Status banner (hidden until the first run) ---
  _statusBannerNode = _buildStatusBanner();
  container.appendChild(_statusBannerNode);

  // --- Equity curve and KPI section ---
  const equitySection = _buildEquitySection();
  container.appendChild(equitySection);
}

// ---------------------------------------------------------------------------
// unmount
// ---------------------------------------------------------------------------

export function unmount() {
  _cleanup();
}

// ---------------------------------------------------------------------------
// Internal cleanup
// ---------------------------------------------------------------------------

function _cleanup() {
  // Incrementing the counter invalidates all pending setTimeout(0) callbacks
  _mountSeq++;

  if (_equityChart) {
    _equityChart.destroy();
    _equityChart = null;
  }
  // _resizeObs is not created here — the ResizeObserver lives inside chart.js
  // and is destroyed by _equityChart.destroy(). The field documents intent;
  // no observer is actually created at the view level.
  if (_resizeObs) {
    _resizeObs.disconnect();
    _resizeObs = null;
  }
  // Drop node references
  for (const k of Object.keys(_kpiNodes)) delete _kpiNodes[k];
  _noteNode        = null;
  _statusBannerNode = null;
  _lastJobId       = null;
  _strategyForm    = null;
  _strategyHost    = null;
  _strategyPresets = null;
}

// ---------------------------------------------------------------------------
// Strategy settings section — schema-driven, shared with the Settings tab
// ---------------------------------------------------------------------------

async function _loadStrategy() {
  const host = _strategyHost;
  if (!host) return;

  const head = document.createElement('header');
  head.className = 'panel__head';
  const title = document.createElement('h2');
  title.className = 'panel__title';
  title.textContent = 'Стратегия бэктеста';
  head.appendChild(title);
  host.appendChild(head);

  const body = document.createElement('div');
  body.className = 'panel__body';
  host.appendChild(body);

  const loading = document.createElement('div');
  loading.className = 'empty-state';
  loading.textContent = 'Загрузка схемы стратегии…';
  body.appendChild(loading);

  let data;
  try {
    data = await getConfig();
  } catch (err) {
    body.innerHTML = '';
    const e = document.createElement('div');
    e.className = 'notice notice--warn';
    e.textContent = err.status === 503
      ? 'Движок не инициализировал схему конфига — параметры стратегии недоступны (поднимите trading_engine).'
      : `Не удалось загрузить схему стратегии: ${err.message}`;
    body.appendChild(e);
    return;
  }
  if (host !== _strategyHost) return; // unmounted while the request was in flight

  body.innerHTML = '';
  _strategyPresets = data.presets || {};

  const hint = document.createElement('p');
  hint.className = 't-secondary';
  hint.textContent =
    'По умолчанию — пресет Phase A (фиксы). Соберите параметры и запустите ' +
    'бэктест, либо выгрузите config.json / команду CLI (реальный запуск из UI — Этап B).';
  body.appendChild(hint);

  // Export buttons: config.json + the run_backtest CLI command.
  const actions = document.createElement('div');
  actions.style.display = 'flex';
  actions.style.gap = 'var(--space-3, 0.75rem)';
  actions.style.flexWrap = 'wrap';
  actions.style.margin = 'var(--space-3, 0.75rem) 0';

  const dlBtn = document.createElement('button');
  dlBtn.type = 'button';
  dlBtn.className = 'btn btn--outline btn--sm';
  dlBtn.textContent = 'Скачать config.json';
  dlBtn.addEventListener('click', _downloadConfig);
  actions.appendChild(dlBtn);

  const cliBtn = document.createElement('button');
  cliBtn.type = 'button';
  cliBtn.className = 'btn btn--outline btn--sm';
  cliBtn.textContent = 'Команда CLI';
  cliBtn.addEventListener('click', _showCliCommand);
  actions.appendChild(cliBtn);

  body.appendChild(actions);

  // The form defaults to the phaseA preset (fixed parameter set) when present.
  const initial = (_strategyPresets && _strategyPresets.phaseA) || data.values || {};
  _strategyForm = buildConfigForm(data.schema || [], initial);
  body.appendChild(_strategyForm.element);
}

/** Read period/ticker parameters from the main backtest form. */
function _readBacktestParams() {
  const ticker     = (document.getElementById('bt-ticker')?.value || 'BTCUSDT').trim().toUpperCase() || 'BTCUSDT';
  const startYear  = parseInt(document.getElementById('bt-start-year')?.value, 10)  || (new Date().getFullYear() - 1);
  const startMonth = parseInt(document.getElementById('bt-start-month')?.value, 10) || 1;
  const endYear    = parseInt(document.getElementById('bt-end-year')?.value, 10)    || new Date().getFullYear();
  const endMonth   = parseInt(document.getElementById('bt-end-month')?.value, 10)   || 12;
  return { ticker, startYear, startMonth, endYear, endMonth };
}

function _downloadConfig() {
  if (!_strategyForm) return;
  const values = _strategyForm.collect();
  const blob = new Blob([JSON.stringify(values, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = 'strategy_config.json';
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
  toast.show('config.json сохранён', { type: 'success', detail: 'Передайте его в run_backtest --config' });
}

function _showCliCommand() {
  const { ticker, startYear, startMonth, endYear, endMonth } = _readBacktestParams();
  // run_backtest --to is EXCLUSIVE → use the month right after the period end.
  let toY = endYear, toM = endMonth + 1;
  if (toM > 12) { toM = 1; toY += 1; }
  const pad = (m) => String(m).padStart(2, '0');
  const cmd =
    `docker compose exec trading_engine python -m app.scripts.run_backtest ` +
    `--ticker ${ticker} --from ${startYear}-${pad(startMonth)} --to ${toY}-${pad(toM)} ` +
    `--config strategy_config.json`;

  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(cmd).then(
      () => toast.show('Команда CLI скопирована', { type: 'success', detail: cmd }),
      () => toast.show('Команда CLI', { type: 'info', detail: cmd }),
    );
  } else {
    toast.show('Команда CLI', { type: 'info', detail: cmd });
  }
}

// ---------------------------------------------------------------------------
// Parameter form construction
// ---------------------------------------------------------------------------

function _buildForm() {
  const panel = document.createElement('section');
  panel.className = 'panel';

  const panelHead = document.createElement('header');
  panelHead.className = 'panel__head';
  const panelTitle = document.createElement('h2');
  panelTitle.className = 'panel__title';
  panelTitle.textContent = 'Параметры бэктеста';
  panelHead.appendChild(panelTitle);
  panel.appendChild(panelHead);

  const panelBody = document.createElement('div');
  panelBody.className = 'panel__body';

  // Stub description — static text from our code, not from the BFF response
  const hint = document.createElement('p');
  hint.className = 't-secondary';
  hint.style.marginBottom = 'var(--space-4, 1rem)';
  hint.textContent =
    'Запуск бэктеста отправит запрос на BFF. ' +
    'Сейчас replay-движок ещё не реализован (Этап B дорожной карты) — ' +
    'ответ будет честно показан ниже.';
  panelBody.appendChild(hint);

  // Field grid
  const grid = document.createElement('div');
  grid.className = 'form-grid';

  // Ticker
  grid.appendChild(_buildField('bt-ticker', 'Тикер', 'text', {
    value: 'BTCUSDT',
    placeholder: 'BTCUSDT',
    required: true,
  }));

  // Strategy
  grid.appendChild(_buildSelectField('bt-strategy', 'Стратегия', STRATEGIES));

  // Period start — year
  grid.appendChild(_buildField('bt-start-year', 'Начало: год', 'number', {
    value: new Date().getFullYear() - 1,
    min: 2020,
    max: 2099,
    required: true,
  }));

  // Period start — month
  grid.appendChild(_buildMonthSelect('bt-start-month', 'Начало: месяц', 1));

  // Period end — year
  grid.appendChild(_buildField('bt-end-year', 'Конец: год', 'number', {
    value: new Date().getFullYear(),
    min: 2020,
    max: 2099,
    required: true,
  }));

  // Period end — month
  grid.appendChild(_buildMonthSelect('bt-end-month', 'Конец: месяц', 12));

  panelBody.appendChild(grid);

  // Run button
  const btnRow = document.createElement('div');
  btnRow.style.marginTop = 'var(--space-5, 1.25rem)';
  const submitBtn = document.createElement('button');
  submitBtn.id = 'bt-submit';
  submitBtn.className = 'btn btn--primary btn--md';
  submitBtn.type = 'button';
  submitBtn.textContent = 'Запустить бэктест';
  submitBtn.addEventListener('click', _onSubmit);
  btnRow.appendChild(submitBtn);
  panelBody.appendChild(btnRow);

  panel.appendChild(panelBody);
  return panel;
}

// ---------------------------------------------------------------------------
// Status banner (shown after a request)
// ---------------------------------------------------------------------------

function _buildStatusBanner() {
  const wrapper = document.createElement('div');
  wrapper.hidden = true; // hidden until the first run
  wrapper.style.marginTop = 'var(--space-4, 1rem)';

  // Main .notice--warn banner (filled in _applyUnsupported)
  const notice = document.createElement('div');
  notice.className = 'notice notice--warn';
  notice.id = 'bt-notice';

  // The note caption from the BFF response — textContent only (XSS-safe)
  _noteNode = document.createElement('p');
  _noteNode.className = 't-muted';
  _noteNode.style.marginTop = 'var(--space-2, 0.5rem)';
  _noteNode.style.fontSize = 'var(--text-xs, 0.75rem)';

  wrapper.appendChild(notice);
  wrapper.appendChild(_noteNode);
  return wrapper;
}

// ---------------------------------------------------------------------------
// Equity curve section + KPI placeholders
// ---------------------------------------------------------------------------

function _buildEquitySection() {
  const panel = document.createElement('section');
  panel.className = 'panel';
  panel.style.marginTop = 'var(--space-5, 1.25rem)';

  const panelHead = document.createElement('header');
  panelHead.className = 'panel__head';
  const panelTitle = document.createElement('h2');
  panelTitle.className = 'panel__title';
  panelTitle.textContent = 'Equity-кривая';
  panelHead.appendChild(panelTitle);
  panel.appendChild(panelHead);

  const panelBody = document.createElement('div');
  panelBody.className = 'panel__body';

  // Chart container
  // Future fill: _equityChart.setData(points.map(p => ({ time: Date.parse(p.time)/1000, value: +p.equity })))
  const chartHost = document.createElement('div');
  chartHost.className = 'chart-host';
  chartHost.id = 'bt-chart-host';
  chartHost.style.height = '280px';
  chartHost.setAttribute('aria-label', 'Equity-кривая бэктеста');
  chartHost.setAttribute('role', 'img');

  // empty-state overlay on the chart (removed once real data is filled in)
  const emptyState = document.createElement('div');
  emptyState.className = 'empty-state';
  emptyState.id = 'bt-chart-empty';
  const emptyIcon = document.createElement('div');
  emptyIcon.className = 'empty-state__icon';
  emptyIcon.setAttribute('aria-hidden', 'true');
  emptyIcon.textContent = '◎';
  const emptyText = document.createElement('p');
  emptyText.className = 'empty-state__text';
  emptyText.textContent = 'Здесь появится equity-кривая (Этап B)';
  emptyState.appendChild(emptyIcon);
  emptyState.appendChild(emptyText);
  chartHost.appendChild(emptyState);

  panelBody.appendChild(chartHost);

  // KPI grid
  // The future _applyResult(result) fills the [data-kpi="..."] nodes
  const kpiGrid = document.createElement('div');
  kpiGrid.className = 'kpi-grid';
  kpiGrid.style.marginTop = 'var(--space-4, 1rem)';

  for (const def of KPI_DEFS) {
    const card = document.createElement('article');
    card.className = 'kpi';

    const label = document.createElement('span');
    label.className = 'kpi__label t-label';
    label.textContent = def.label;

    const value = document.createElement('span');
    value.className = 'kpi__value num num-xl num--neutral';
    // data-kpi is the fill anchor: _kpiNodes[def.key].textContent = formatValue(...)
    value.setAttribute('data-kpi', def.key);
    // Stub value "—" (a placeholder, not simulated data)
    const dashSpan = document.createElement('span');
    dashSpan.className = 'dash';
    dashSpan.setAttribute('aria-label', 'нет данных');
    dashSpan.textContent = '—';
    value.appendChild(dashSpan);

    card.appendChild(label);
    card.appendChild(value);
    kpiGrid.appendChild(card);

    // Keep a reference to the node for later fills
    _kpiNodes[def.key] = value;
  }

  panelBody.appendChild(kpiGrid);
  panel.appendChild(panelBody);

  // Initialize the empty area chart after it is attached to the DOM
  // (setTimeout 0 — the node must have dimensions by the time createChart runs).
  // seq guard: if the component is unmounted before the callback fires,
  // _mountSeq has already changed — the chart is not created and nothing leaks.
  const seq = _mountSeq;
  setTimeout(() => {
    if (seq !== _mountSeq) return; // component unmounted — skip
    const host = document.getElementById('bt-chart-host');
    if (!host) return;
    // Initialize the empty chart — the skeleton for future data
    _equityChart = createPriceChart(host, { type: 'area' });
    // Empty data — chart.setData([]) renders an empty axis
    _equityChart.setData([]);
  }, 0);

  return panel;
}

// ---------------------------------------------------------------------------
// "Run backtest" button handler
// ---------------------------------------------------------------------------

async function _onSubmit() {
  const submitBtn = document.getElementById('bt-submit');
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = 'Запуск…';
  }

  // Read form values
  const tickerInput = document.getElementById('bt-ticker');
  const strategySelect = document.getElementById('bt-strategy');
  const startYearInput = document.getElementById('bt-start-year');
  const startMonthSelect = document.getElementById('bt-start-month');
  const endYearInput = document.getElementById('bt-end-year');
  const endMonthSelect = document.getElementById('bt-end-month');

  const ticker     = tickerInput     ? tickerInput.value.trim().toUpperCase() || 'BTCUSDT' : 'BTCUSDT';
  const strategy   = strategySelect  ? strategySelect.value : 'qcs_default';
  const startYear  = startYearInput  ? parseInt(startYearInput.value, 10)  : 2024;
  const startMonth = startMonthSelect ? parseInt(startMonthSelect.value, 10) : 1;
  const endYear    = endYearInput    ? parseInt(endYearInput.value, 10)    : 2025;
  const endMonth   = endMonthSelect  ? parseInt(endMonthSelect.value, 10)  : 12;

  // Client-side date validation
  if (
    isNaN(startYear) || isNaN(startMonth) || isNaN(endYear) || isNaN(endMonth) ||
    startYear * 100 + startMonth > endYear * 100 + endMonth
  ) {
    toast.show('Некорректный период', {
      type: 'error',
      detail: 'Дата начала должна быть раньше или равна дате конца.',
    });
    _restoreSubmitBtn(submitBtn);
    return;
  }

  // Ticker validation — letters and digits only, 2-20 chars (matches importer/BFF rules)
  if (!/^[A-Z0-9]{2,20}$/.test(ticker)) {
    toast.show('Некорректный тикер', { type: 'error', detail: 'Допускаются только буквы и цифры (2–20 символов).' });
    _restoreSubmitBtn(submitBtn);
    return;
  }

  // Request to the BFF; the collected strategy config is attached.
  const strategyConfig = _strategyForm ? _strategyForm.collect() : null;
  let result = null;
  try {
    result = await postBacktest({
      ticker, start_year: startYear, start_month: startMonth, end_year: endYear, end_month: endMonth,
      strategy_name: strategy, strategy: strategyConfig,
    });
  } catch (err) {
    toast.show('Ошибка запроса', { type: 'error', detail: err.message ?? 'Неизвестная ошибка' });
    _restoreSubmitBtn(submitBtn);
    return;
  } finally {
    _restoreSubmitBtn(submitBtn);
  }

  if (!result) {
    toast.show('Пустой ответ BFF', { type: 'error' });
    return;
  }

  _lastJobId = result.job_id ?? null;

  // Handle the response status
  if (result.status === 'unsupported') {
    _applyUnsupported(result);
  } else {
    // Future: result.status === 'completed' / 'running' / ... — _applyResult(result)
    _applyUnsupported(result);
  }
}

// ---------------------------------------------------------------------------
// Honest stub status display (status:"unsupported")
// ---------------------------------------------------------------------------

/**
 * Shows the .notice--warn banner with an honest explanation.
 * The note from the response is rendered via textContent (XSS-safe).
 *
 * @param {{ job_id: string, status: string, note?: string }} result
 */
function _applyUnsupported(result) {
  if (!_statusBannerNode) return;

  // Reveal the wrapper
  _statusBannerNode.hidden = false;

  const notice = document.getElementById('bt-notice');
  if (notice) {
    // Static application text — safe
    notice.innerHTML = '';
    const strong = document.createElement('strong');
    strong.textContent = 'Replay-движок ещё не реализован.';
    const text = document.createTextNode(
      ' Контракт зафиксирован — этот экран наполнится реальными метриками ' +
      'без переделки UI, когда появится replay-движок.'
    );
    notice.appendChild(strong);
    notice.appendChild(text);
  }

  // note from the BFF response — strictly textContent, never innerHTML
  if (_noteNode) {
    const noteText = (result.note != null && result.note !== '') ? String(result.note) : '';
    if (noteText) {
      _noteNode.textContent = `BFF note: ${noteText}`;
    } else {
      _noteNode.textContent = '';
    }
  }

  // KPIs stay at "—" — no fake data is substituted
  // (the _kpiNodes already hold the placeholder from _buildEquitySection)

  // Empty chart — no data
  if (_equityChart) {
    _equityChart.setData([]);
  }
}

// ---------------------------------------------------------------------------
// Real-data fill for the replay engine (FUTURE CODE — skeleton is ready)
// ---------------------------------------------------------------------------
//
// Once the replay engine exists, uncomment / call instead of _applyUnsupported:
//
// function _applyResult(result) {
//   // result = { job_id, status:'completed', result: { points, max_drawdown, start_equity, summary? } }
//   const data = result.result ?? {};
//   const points = Array.isArray(data.points) ? data.points : [];
//
//   // Feed the chart — equity_curve format:
//   // time: ISO8601 → Unix seconds; value: equity (string → Number)
//   if (_equityChart && points.length > 0) {
//     const chartData = points
//       .map(p => ({ time: Math.floor(Date.parse(p.time) / 1000), value: Number(p.equity) }))
//       .filter(p => !isNaN(p.time) && !isNaN(p.value));
//     _equityChart.setData(chartData);
//     // Hide the empty-state
//     const empty = document.getElementById('bt-chart-empty');
//     if (empty) empty.hidden = true;
//   }
//
//   // Fill KPIs from equity_curve + summary into the [data-kpi] nodes
//   const summary = data.summary ?? {};
//   _setKpi('start_equity',       dash(data.start_equity));
//   _setKpi('max_drawdown',       dash(data.max_drawdown));
//   _setKpi('total_realized_pnl', dash(summary.total_realized_pnl));
//   _setKpi('winrate',            dash(summary.winrate));
//   _setKpi('profit_factor',      dash(summary.profit_factor));
//   _setKpi('expectancy',         dash(summary.expectancy));
//   _setKpi('total_trades',       dash(summary.total_trades));
// }
//
// function _setKpi(key, text) {
//   const node = _kpiNodes[key];
//   if (!node) return;
//   node.textContent = text; // textContent — XSS-safe
//   node.className = 'kpi__value num num-xl';
// }

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * Create a form row with a text or number input.
 *
 * @param {string} id
 * @param {string} label
 * @param {'text'|'number'} type
 * @param {{ value?: *, min?: number, max?: number, required?: boolean, placeholder?: string }} attrs
 * @returns {HTMLElement}
 */
function _buildField(id, label, type, attrs = {}) {
  const row = document.createElement('div');
  row.className = 'form-row';

  const lbl = document.createElement('label');
  lbl.className = 't-label';
  lbl.htmlFor = id;
  lbl.textContent = label;

  const input = document.createElement('input');
  input.id = id;
  input.className = type === 'number' ? 'field field--num' : 'field';
  input.type = type;
  if (attrs.value !== undefined) input.value = String(attrs.value);
  if (attrs.min !== undefined)   input.min    = String(attrs.min);
  if (attrs.max !== undefined)   input.max    = String(attrs.max);
  if (attrs.placeholder)         input.placeholder = attrs.placeholder;
  if (attrs.required)            input.required = true;

  row.appendChild(lbl);
  row.appendChild(input);
  return row;
}

/**
 * Create a form row with a select field.
 *
 * @param {string} id
 * @param {string} label
 * @param {Array<{ value: string, label: string }>} options
 * @returns {HTMLElement}
 */
function _buildSelectField(id, label, options) {
  const row = document.createElement('div');
  row.className = 'form-row';

  const lbl = document.createElement('label');
  lbl.className = 't-label';
  lbl.htmlFor = id;
  lbl.textContent = label;

  const select = document.createElement('select');
  select.id = id;
  select.className = 'field';

  for (const opt of options) {
    const option = document.createElement('option');
    option.value = opt.value;
    option.textContent = opt.label;
    select.appendChild(option);
  }

  row.appendChild(lbl);
  row.appendChild(select);
  return row;
}

/**
 * Create a form row with a month select (1-12).
 *
 * @param {string} id
 * @param {string} label
 * @param {number} defaultMonth — month selected by default (1-12)
 * @returns {HTMLElement}
 */
function _buildMonthSelect(id, label, defaultMonth) {
  const MONTHS = [
    'Январь', 'Февраль', 'Март',     'Апрель',  'Май',      'Июнь',
    'Июль',   'Август',   'Сентябрь', 'Октябрь', 'Ноябрь',   'Декабрь',
  ];

  const options = MONTHS.map((name, i) => ({ value: String(i + 1), label: `${i + 1} — ${name}` }));
  const row = _buildSelectField(id, label, options);
  const select = row.querySelector('select');
  if (select) select.value = String(defaultMonth);
  return row;
}

/**
 * Restore the submit button to its initial state.
 * @param {HTMLButtonElement|null} btn
 */
function _restoreSubmitBtn(btn) {
  if (!btn) return;
  btn.disabled = false;
  btn.textContent = 'Запустить бэктест';
}
