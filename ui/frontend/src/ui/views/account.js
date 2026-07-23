/**
 * account.js — вью-модуль «Баланс / Статистика» веб-терминала: KPI баланса счёта,
 * сводная статистика торговли, equity-кривая и фильтр периода (from/to).
 *
 * account.js — the "Balance / Statistics" view of the web terminal.
 * Sections: (1) balance KPIs from /api/account/balance, (2) trading-stats
 * KPIs from /api/stats/summary, (3) equity curve from /api/stats/equity_curve,
 * (4) a period filter (from/to) that re-fetches both summary and equity data.
 * Exports mount(container) / unmount(); repeated mount → unmount → mount
 * cycles are supported, and all resources (chart, timers) are released in
 * unmount.
 *
 * account.js — תצוגת "יתרה / סטטיסטיקה" של טרמינל הווב: מדדי KPI של יתרת
 * החשבון, סטטיסטיקת מסחר מסכמת, עקומת equity ומסנן תקופה.
 */

import { getBalance, getStatsSummary, getEquityCurve } from '/src/core/api.js';
import { fmtMoney, fmtPct, fmtSignedPnl, fmtTime } from '/src/core/format.js';
import { createKpiCard } from '/src/ui/components/kpiCard.js';
import { createPriceChart } from '/src/ui/components/chart.js';
import { toast } from '/src/ui/components/toast.js';
import { store } from '/src/core/store.js';

// ---------------------------------------------------------------------------
// Module-level state (reset in _cleanup)
// ---------------------------------------------------------------------------
const _timers = [];
let _chart   = null;   // createPriceChart instance
let _mounted = false;  // guard against double mounting

/**
 * Refs to the balance KPI cards — created once on the first _loadBalance,
 * then updated in place via .update() without re-creation (prevents flicker).
 */
let _balanceCards = null; // { capitalCard, freeCard, usedCard, usedPctCard, updatedEl }

// ---------------------------------------------------------------------------
// Balance auto-refresh interval, milliseconds
// ---------------------------------------------------------------------------
const BALANCE_POLL_MS = 30_000;

// ===========================================================================
// Entry points (mount/unmount contract)
// ===========================================================================

/**
 * Mount the view into a container.
 * @param {HTMLElement} container — #main or equivalent
 */
export function mount(container) {
  _cleanup();
  _mounted = true;
  container.innerHTML = '';

  // Page heading
  const heading = document.createElement('h1');
  heading.className = 't-heading';
  heading.textContent = 'Баланс и статистика';
  container.appendChild(heading);

  // Root wrapper providing spacing and vertical flow
  const root = document.createElement('div');
  root.className = 'account-view';
  container.appendChild(root);

  // Balance section
  const balanceSection = _buildSection('Баланс счёта', 'balance-section');
  const balanceGrid    = document.createElement('div');
  balanceGrid.className = 'kpi-grid';
  balanceSection.querySelector('.panel__body').appendChild(balanceGrid);
  root.appendChild(balanceSection);

  // Stats section
  const statsSection = _buildSection('Статистика торговли', 'stats-section');
  const statsGrid    = document.createElement('div');
  statsGrid.className = 'kpi-grid';
  statsSection.querySelector('.panel__body').appendChild(statsGrid);
  root.appendChild(statsSection);

  // Equity curve section (panel with filter and chart)
  const equitySection = _buildEquitySection(root);

  // --- Initial load ---
  _loadBalance(balanceGrid);
  _loadStats(statsGrid, {});
  _loadEquity(equitySection, {});

  // --- Auto-refresh the balance every 30 s ---
  const balanceTid = setInterval(() => _loadBalance(balanceGrid), BALANCE_POLL_MS);
  _timers.push(balanceTid);
}

/** Unmount the view — release all resources. */
export function unmount() {
  _cleanup();
}

// ===========================================================================
// Section builders
// ===========================================================================

/**
 * Build a .panel with a title and an empty .panel__body.
 * @param {string} title
 * @param {string} id   — unique section id
 * @returns {HTMLElement}
 */
function _buildSection(title, id) {
  const section = document.createElement('section');
  section.className = 'panel';
  section.id = id;

  const head = document.createElement('header');
  head.className = 'panel__head';

  const h2 = document.createElement('h2');
  h2.className = 'panel__title';
  h2.textContent = title;
  head.appendChild(h2);

  const body = document.createElement('div');
  body.className = 'panel__body';

  section.appendChild(head);
  section.appendChild(body);
  return section;
}

/**
 * Build the equity curve section: period filter + .chart-host + drawdown caption.
 * @param {HTMLElement} root — where to append the section
 * @returns {{ section, chartHost, emptyEl, mdEl, seEl }} DOM node refs for later updates
 */
function _buildEquitySection(root) {
  const section = document.createElement('section');
  section.className = 'panel';
  section.id = 'equity-section';

  // Panel header + filter
  const head = document.createElement('header');
  head.className = 'panel__head';

  const h2 = document.createElement('h2');
  h2.className = 'panel__title';
  h2.textContent = 'Кривая доходности';
  head.appendChild(h2);

  // Period filter (from / to)
  const filterForm = _buildPeriodFilter();
  head.appendChild(filterForm.el);

  section.appendChild(head);

  // Panel body
  const body = document.createElement('div');
  body.className = 'panel__body';

  // Empty state (shown when points = [])
  const emptyEl = document.createElement('div');
  emptyEl.className = 'empty-state';
  emptyEl.id = 'equity-empty';
  emptyEl.setAttribute('aria-live', 'polite');
  emptyEl.hidden = true;

  const emptyIcon = document.createElement('div');
  emptyIcon.className = 'empty-state__icon';
  emptyIcon.setAttribute('aria-hidden', 'true');
  emptyIcon.textContent = '◌';

  const emptyText = document.createElement('p');
  emptyText.className = 'empty-state__text';
  emptyText.textContent = 'Нет закрытых сделок для построения кривой';

  emptyEl.appendChild(emptyIcon);
  emptyEl.appendChild(emptyText);
  body.appendChild(emptyEl);

  // Chart container
  const chartHost = document.createElement('div');
  chartHost.className = 'chart-host';
  chartHost.style.height = '280px';
  chartHost.setAttribute('aria-label', 'График кривой доходности');
  chartHost.setAttribute('role', 'img');
  body.appendChild(chartHost);

  // Metrics below the chart
  const metaRow = document.createElement('div');
  metaRow.className = 'metric-strip';
  metaRow.style.marginTop = 'var(--space-3, 12px)';

  // Max drawdown
  const mdChip = document.createElement('span');
  mdChip.className = 'metric';

  const mdLabel = document.createElement('span');
  mdLabel.className = 'metric__label';
  mdLabel.textContent = 'Макс. просадка';

  const mdEl = document.createElement('span');
  mdEl.className = 'metric__val num num--neutral';
  mdEl.textContent = '—';

  mdChip.appendChild(mdLabel);
  mdChip.appendChild(mdEl);

  // Start equity
  const seChip = document.createElement('span');
  seChip.className = 'metric';

  const seLabel = document.createElement('span');
  seLabel.className = 'metric__label';
  seLabel.textContent = 'Стартовый капитал';

  const seEl = document.createElement('span');
  seEl.className = 'metric__val num';
  seEl.textContent = '—';

  seChip.appendChild(seLabel);
  seChip.appendChild(seEl);

  metaRow.appendChild(mdChip);
  metaRow.appendChild(seChip);
  body.appendChild(metaRow);

  section.appendChild(body);
  root.appendChild(section);

  // Wire up the filter handler
  filterForm.el.addEventListener('submit', (e) => {
    e.preventDefault();
    const params = filterForm.getParams();
    // Re-fetch both the stats and the curve when the period changes
    const statsGrid = document.querySelector('#stats-section .kpi-grid');
    if (statsGrid) _loadStats(statsGrid, params);
    _loadEquity({ section, chartHost, emptyEl, mdEl, seEl }, params);
  });

  return { section, chartHost, emptyEl, mdEl, seEl };
}

/**
 * Build the period filter form (date inputs).
 * @returns {{ el: HTMLFormElement, getParams: () => {from?: string, to?: string} }}
 */
function _buildPeriodFilter() {
  const form = document.createElement('form');
  form.className = 'panel__actions';
  form.setAttribute('aria-label', 'Фильтр периода');
  // Disable native HTML validation; submission itself is intercepted
  // by the submit handler (e.preventDefault) wired up by the caller.
  form.setAttribute('novalidate', '');

  // "From" field
  const fromGroup = document.createElement('div');
  fromGroup.className = 'form-row';
  fromGroup.style.display = 'flex';
  fromGroup.style.alignItems = 'center';
  fromGroup.style.gap = 'var(--space-2, 6px)';

  const fromLabel = document.createElement('label');
  fromLabel.className = 't-label';
  fromLabel.setAttribute('for', 'account-filter-from');
  fromLabel.textContent = 'с';

  const fromInput = document.createElement('input');
  fromInput.id = 'account-filter-from';
  fromInput.className = 'field';
  fromInput.type = 'date';
  fromInput.setAttribute('aria-label', 'Начало периода');

  fromGroup.appendChild(fromLabel);
  fromGroup.appendChild(fromInput);

  // "To" field
  const toGroup = document.createElement('div');
  toGroup.className = 'form-row';
  toGroup.style.display = 'flex';
  toGroup.style.alignItems = 'center';
  toGroup.style.gap = 'var(--space-2, 6px)';

  const toLabel = document.createElement('label');
  toLabel.className = 't-label';
  toLabel.setAttribute('for', 'account-filter-to');
  toLabel.textContent = 'по';

  const toInput = document.createElement('input');
  toInput.id = 'account-filter-to';
  toInput.className = 'field';
  toInput.type = 'date';
  toInput.setAttribute('aria-label', 'Конец периода');

  toGroup.appendChild(toLabel);
  toGroup.appendChild(toInput);

  // Apply button
  const applyBtn = document.createElement('button');
  applyBtn.className = 'btn btn--outline btn--sm';
  applyBtn.type = 'submit';
  applyBtn.textContent = 'Применить';

  // Reset button
  const resetBtn = document.createElement('button');
  resetBtn.className = 'btn btn--ghost btn--sm';
  resetBtn.type = 'button';
  resetBtn.textContent = 'Сбросить';
  resetBtn.addEventListener('click', () => {
    fromInput.value = '';
    toInput.value   = '';
    fromInput.classList.remove('field--invalid');
    toInput.classList.remove('field--invalid');
    // Dispatch submit to refresh with the filter cleared
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  });

  form.appendChild(fromGroup);
  form.appendChild(toGroup);
  form.appendChild(applyBtn);
  form.appendChild(resetBtn);

  /**
   * Validate the fields and return params for the API.
   * On invalid dates: highlight the fields and return {}.
   * @returns {{ from?: string, to?: string }}
   */
  function getParams() {
    const from = fromInput.value;
    const to   = toInput.value;
    let valid = true;

    // Clear error state
    fromInput.classList.remove('field--invalid');
    toInput.classList.remove('field--invalid');

    // Ensure from <= to when both are set
    if (from && to && from > to) {
      fromInput.classList.add('field--invalid');
      toInput.classList.add('field--invalid');
      toast.show('Дата начала не может быть позже даты конца', { type: 'warn' });
      valid = false;
    }

    if (!valid) return {};

    const params = {};
    // Sent as ISO8601 (date inputs already yield YYYY-MM-DD)
    if (from) params.from = from;
    if (to)   params.to   = to;
    return params;
  }

  return { el: form, getParams };
}

// ===========================================================================
// Data loading
// ===========================================================================

/**
 * Load the balance and populate the kpi-grid.
 * The first call creates the cards and inserts them into the grid.
 * Subsequent calls (30 s polling) update values via .update() without
 * re-creating the nodes, which prevents flicker.
 * @param {HTMLElement} grid — .kpi-grid
 */
async function _loadBalance(grid) {
  if (!_mounted) return;

  let data;
  try {
    data = await getBalance();
  } catch (err) {
    toast.show('Ошибка загрузки баланса', { type: 'error', detail: err.message });
    // On network error, keep the data already on screen
    return;
  }

  if (!_mounted) return; // may have unmounted while awaiting the response

  // --- Compute values ---
  const env        = data?.environment ?? null;
  const fmLive     = data?.free_margin_live;
  const fmPg       = data?.free_margin_usd;
  const fmValue    = fmLive ?? fmPg;
  const fmSub      = (fmLive != null && fmPg != null && fmLive !== fmPg)
    ? `PG: ${fmtMoney(fmPg)}`
    : undefined;
  const usedPct    = data?.used_pct;
  const usedPctNum = usedPct != null ? Number(usedPct) : null;
  const usedPctTone = _usedPctTone(usedPctNum);

  if (!_balanceCards) {
    // --- First call: create the cards and insert them into the grid ---

    // KPI 1: capital
    const capitalCard = createKpiCard({
      label: 'Капитал',
      value: fmtMoney(data?.total_capital_usd),
      sub:   env ? _envBadgeText(env) : undefined,
      tone:  'accent',
    });
    grid.appendChild(capitalCard);

    // KPI 2: free margin
    const freeCard = createKpiCard({
      label: 'Свободная маржа',
      value: fmtMoney(fmValue),
      sub:   fmSub,
      tone:  'neutral',
    });
    grid.appendChild(freeCard);

    // KPI 3: used margin
    const usedCard = createKpiCard({
      label: 'Исп. маржа',
      value: fmtMoney(data?.used_margin_usd),
      tone:  'neutral',
    });
    grid.appendChild(usedCard);

    // KPI 4: utilization percentage
    const usedPctCard = createKpiCard({
      label: 'Использовано %',
      value: usedPct != null ? fmtPct(usedPctNum) : '—',
      tone:  usedPctTone,
    });
    grid.appendChild(usedPctCard);

    // "Updated at" line
    const updatedEl = document.createElement('p');
    updatedEl.className = 't-muted';
    updatedEl.style.gridColumn = '1 / -1';
    updatedEl.style.fontSize   = 'var(--font-size-xs, 11px)';
    updatedEl.textContent = data?.updated_at ? `Обновлено: ${fmtTime(data.updated_at)}` : '';
    grid.appendChild(updatedEl);

    _balanceCards = { capitalCard, freeCard, usedCard, usedPctCard, updatedEl };
  } else {
    // --- Subsequent calls: update in place (no flicker) ---
    _balanceCards.capitalCard.update({
      value: fmtMoney(data?.total_capital_usd),
      sub:   env ? _envBadgeText(env) : undefined,
      tone:  'accent',
    });
    _balanceCards.freeCard.update({
      value: fmtMoney(fmValue),
      sub:   fmSub,
      tone:  'neutral',
    });
    _balanceCards.usedCard.update({
      value: fmtMoney(data?.used_margin_usd),
      tone:  'neutral',
    });
    _balanceCards.usedPctCard.update({
      value: usedPct != null ? fmtPct(usedPctNum) : '—',
      tone:  usedPctTone,
    });
    if (data?.updated_at) {
      _balanceCards.updatedEl.textContent = `Обновлено: ${fmtTime(data.updated_at)}`;
    }
  }

  // --- Environment badge: write to the store → shell.js updates .env-badge.
  // The view never mutates that DOM directly (cross-layer concern).
  if (env) {
    store.set('environment', env);
  }
}

/**
 * Load the stats summary and populate the kpi-grid.
 * @param {HTMLElement} grid   — .kpi-grid
 * @param {{ from?: string, to?: string }} params
 */
async function _loadStats(grid, params) {
  if (!_mounted) return;

  let data;
  try {
    data = await getStatsSummary(params);
  } catch (err) {
    toast.show('Ошибка загрузки статистики', { type: 'error', detail: err.message });
    return;
  }

  if (!_mounted) return;
  grid.innerHTML = '';

  // Flag for the no-trades case
  const noTrades = (data?.total_trades ?? 0) === 0;

  // --- KPI: total trades ---
  grid.appendChild(createKpiCard({
    label: 'Всего сделок',
    value: String(data?.total_trades ?? 0),
    tone:  'neutral',
  }));

  // --- KPI: Winrate ---
  const winrateRaw = data?.winrate;        // string in 0..1 ("0.72")
  const winratePct = winrateRaw != null ? Number(winrateRaw) * 100 : null;
  const wrtone     = winratePct == null ? 'neutral'
                   : winratePct >= 50    ? 'up'
                   : 'down';
  grid.appendChild(createKpiCard({
    label: 'Winrate',
    value: winratePct != null ? fmtPct(winratePct) : '—',
    sub:   noTrades ? undefined : `${data?.wins ?? 0}W / ${data?.losses ?? 0}L`,
    tone:  wrtone,
  }));

  // --- KPI: Profit Factor ---
  const pfRaw  = data?.profit_factor; // string | null
  const pfNum  = pfRaw != null ? Number(pfRaw) : null;
  const pftone = pfNum == null ? 'neutral'
               : pfNum >= 1   ? 'up'
               : 'down';

  // null renders as an explicit dash
  const pfEl = createKpiCard({
    label: 'Profit Factor',
    value: pfNum != null ? _fmtFactor(pfNum) : '—',
    tone:  pftone,
  });
  if (pfRaw == null) {
    // Explicit dash markup for accessibility
    const valSpan = pfEl.querySelector('.kpi__value');
    if (valSpan) {
      valSpan.textContent = '';
      const dashSpan = document.createElement('span');
      dashSpan.className = 'dash';
      dashSpan.setAttribute('aria-label', 'нет данных');
      dashSpan.textContent = '—';
      valSpan.appendChild(dashSpan);
    }
  }
  grid.appendChild(pfEl);

  // --- KPI: Total Realized PnL ---
  const pnlSignedObj = fmtSignedPnl(data?.total_realized_pnl);
  grid.appendChild(createKpiCard({
    label: 'Total PnL',
    value: pnlSignedObj.text,
    tone:  pnlSignedObj.className === 'num--up'   ? 'up'
         : pnlSignedObj.className === 'num--down' ? 'down'
         : 'neutral',
  }));

  // --- KPI: Expectancy ---
  const expSignedObj = fmtSignedPnl(data?.expectancy);
  grid.appendChild(createKpiCard({
    label: 'Expectancy',
    value: expSignedObj.text,
    sub:   'за сделку',
    tone:  expSignedObj.className === 'num--up'   ? 'up'
         : expSignedObj.className === 'num--down' ? 'down'
         : 'neutral',
  }));

  // --- KPI: Avg Win ---
  const avgWinObj = fmtSignedPnl(data?.avg_win);
  const avgWinCard = createKpiCard({
    label: 'Avg Win',
    value: avgWinObj.text,
    tone:  data?.avg_win != null ? 'up' : 'neutral',
  });
  if (data?.avg_win == null) _setDashValue(avgWinCard);
  grid.appendChild(avgWinCard);

  // --- KPI: Avg Loss ---
  const avgLossObj = fmtSignedPnl(data?.avg_loss);
  const avgLossCard = createKpiCard({
    label: 'Avg Loss',
    value: avgLossObj.text,
    tone:  data?.avg_loss != null ? 'down' : 'neutral',
  });
  if (data?.avg_loss == null) _setDashValue(avgLossCard);
  grid.appendChild(avgLossCard);

  // --- KPI: Wins / Losses (duplicated as standalone cards for clarity) ---
  grid.appendChild(createKpiCard({
    label: 'Wins',
    value: String(data?.wins ?? 0),
    tone:  (data?.wins ?? 0) > 0 ? 'up' : 'neutral',
  }));

  grid.appendChild(createKpiCard({
    label: 'Losses',
    value: String(data?.losses ?? 0),
    tone:  (data?.losses ?? 0) > 0 ? 'down' : 'neutral',
  }));
}

/**
 * Load the equity curve and render the chart.
 * @param {{ chartHost: HTMLElement, emptyEl: HTMLElement, mdEl: HTMLElement, seEl: HTMLElement }} ctx
 * @param {{ from?: string, to?: string }} params
 */
async function _loadEquity(ctx, params) {
  if (!_mounted) return;

  const { chartHost, emptyEl, mdEl, seEl } = ctx;

  let data;
  try {
    data = await getEquityCurve(params);
  } catch (err) {
    toast.show('Ошибка загрузки equity-кривой', { type: 'error', detail: err.message });
    return;
  }

  if (!_mounted) return;

  const points = data?.points ?? [];

  // --- Empty state: no closed trades ---
  if (points.length === 0) {
    // Hide and destroy the chart if one exists
    if (_chart) {
      _chart.destroy();
      _chart = null;
    }
    chartHost.hidden = true;
    emptyEl.hidden   = false;

    // Metrics: zeros / dash
    _setMetricMd(mdEl, data?.max_drawdown ?? '0');
    _setMetricSe(seEl, data?.start_equity ?? '0');
    return;
  }

  // --- Data available ---
  emptyEl.hidden   = true;
  chartHost.hidden = false;

  // Convert equity points to the lightweight-charts format:
  //   API: time is an ISO8601 string ("2026-01-15T12:30:00Z")
  //   lightweight-charts expects: time as integer unix seconds
  //   equity is a Decimal string → Number for the chart only
  const chartPoints = [];
  for (const p of points) {
    if (!p || !p.time || p.equity == null) continue;
    const unixSec = _isoToUnixSec(p.time);
    if (unixSec == null) continue;
    const value = Number(p.equity);
    if (isNaN(value)) continue;
    chartPoints.push({ time: unixSec, value });
  }

  // Destroy the previous instance before re-creating
  if (_chart) {
    _chart.destroy();
    _chart = null;
  }

  // Create a new chart only when there are valid points
  if (chartPoints.length > 0) {
    _chart = createPriceChart(chartHost, { type: 'area' });
    _chart.setData(chartPoints);
  } else {
    // Points arrived but all are invalid (no parseable ISO time)
    chartHost.hidden = true;
    emptyEl.hidden   = false;
  }

  // --- Metrics below the chart ---
  _setMetricMd(mdEl, data?.max_drawdown ?? '0');
  _setMetricSe(seEl, data?.start_equity ?? '0');
}

// ===========================================================================
// Helpers
// ===========================================================================

/**
 * Convert an ISO8601 string to integer unix seconds.
 * Returns null for a malformed string.
 * @param {string} iso
 * @returns {number|null}
 */
function _isoToUnixSec(iso) {
  if (!iso || typeof iso !== 'string') return null;
  const d = new Date(iso);
  if (isNaN(d.getTime())) return null;
  // Math.floor — lightweight-charts rejects fractional unix seconds
  return Math.floor(d.getTime() / 1000);
}

/**
 * Format a ratio (profit factor) with 2 decimal places.
 * @param {number} n
 * @returns {string}
 */
function _fmtFactor(n) {
  return n.toLocaleString('ru-RU', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
}

/**
 * Pick the tone of the "Used %" KPI based on magnitude.
 * @param {number|null} pct
 * @returns {'up'|'down'|'neutral'}
 */
function _usedPctTone(pct) {
  if (pct == null || isNaN(pct)) return 'neutral';
  if (pct >= 80) return 'down';  // high utilization — warning
  if (pct >= 50) return 'neutral';
  return 'up';
}

/**
 * Return human-readable environment badge text.
 * @param {string} env
 * @returns {string}
 */
function _envBadgeText(env) {
  switch ((env || '').toUpperCase()) {
    case 'LIVE':     return 'LIVE — реальные деньги';
    case 'PAPER':    return 'PAPER — симулятор';
    case 'BACKTEST': return 'BACKTEST';
    default:         return env;
  }
}

/**
 * Replace .kpi__value content with a span.dash "—" for null values.
 * @param {HTMLElement} card — result of createKpiCard
 */
function _setDashValue(card) {
  const valSpan = card.querySelector('.kpi__value');
  if (!valSpan) return;
  valSpan.textContent = '';
  const dashSpan = document.createElement('span');
  dashSpan.className = 'dash';
  dashSpan.setAttribute('aria-label', 'нет данных');
  dashSpan.textContent = '—';
  valSpan.appendChild(dashSpan);
}

/**
 * Update the max drawdown metric.
 * @param {HTMLElement} el
 * @param {string} rawValue — Decimal string ≤ 0
 */
function _setMetricMd(el, rawValue) {
  const pnlObj = fmtSignedPnl(rawValue);
  el.textContent  = pnlObj.text;
  // Drawdown is always ≤ 0 — tone down (or neutral when 0)
  el.className = `metric__val num ${pnlObj.className}`;
}

/**
 * Update the start equity metric.
 * @param {HTMLElement} el
 * @param {string} rawValue
 */
function _setMetricSe(el, rawValue) {
  el.textContent = fmtMoney(rawValue);
  el.className   = 'metric__val num';
}

// ===========================================================================
// Resource cleanup
// ===========================================================================

function _cleanup() {
  _mounted = false;

  // Timers
  _timers.forEach(id => clearInterval(id));
  _timers.length = 0;

  // Chart (ResizeObserver + lightweight-charts DOM)
  if (_chart) {
    _chart.destroy();
    _chart = null;
  }

  // Drop the balance KPI card cache — the next mount re-creates the cards
  _balanceCards = null;
}
