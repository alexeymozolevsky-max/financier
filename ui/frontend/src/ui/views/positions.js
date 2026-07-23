/**
 * positions.js — вкладка «Позиции»: таблица открытых позиций с живым
 * пересчётом Unrealized PnL по данным WebSocket-стора.
 *
 * "Positions" view (tab 2/6): renders the open-positions table from
 * GET /api/positions/open and live-updates Unrealized PnL from
 * store.positions / store.livePrices. Store keys used:
 * positions — { [ticker]: { ...position hash } } (system_state WS, 1/sec);
 * livePrices — { [ticker]: "61492.10" } (system_state WS, 1/sec).
 * Mount/unmount contract: every subscription/timer registered in
 * _unsubs/_timers is torn down in unmount().
 *
 * תצוגת "פוזיציות": טבלת הפוזיציות הפתוחות עם חישוב חי של Unrealized PnL
 * לפי נתוני ה-store המגיעים דרך WebSocket.
 */

import { store }               from '/src/core/store.js';
import { getOpenPositions }    from '/src/core/api.js';
import { createDataTable }     from '/src/ui/components/dataTable.js';
import { createStatusPill }    from '/src/ui/components/statusPill.js';
import { createDirectionPill } from '/src/ui/components/directionPill.js';
import { createKpiCard }       from '/src/ui/components/kpiCard.js';
import {
  fmtPrice,
  fmtSignedPnl,
  fmtNum,
} from '/src/core/format.js';

// ---------------------------------------------------------------------------
// Module-level state (reset on every unmount/mount)
// ---------------------------------------------------------------------------

/** @type {Array<function(): void>} */
const _unsubs = [];
/** @type {Array<number>} */
const _timers = [];

/** Latest REST payload (array of position objects) */
let _restRows = [];

/** dataTable instance — kept to call .update() */
let _table = null;

/** KPI card showing the total PnL */
let _kpiCard = null;

// ---------------------------------------------------------------------------
// UnrealizedPnL formula
// ---------------------------------------------------------------------------

/**
 * Compute UnrealizedPnL for a single position.
 * Number() conversion is for display only; the sign strictly follows direction.
 *
 * @param {object} pos — position object (Decimal fields as strings)
 * @param {string|null} livePriceStr — live price string or null
 * @returns {{ pnl: number|null, pct: number|null }}
 */
function _calcPnl(pos, livePriceStr) {
  const livePrice  = livePriceStr  != null ? Number(livePriceStr)         : null;
  const avgEntry   = pos.avg_entry_price != null ? Number(pos.avg_entry_price) : null;
  const qty        = pos.current_qty     != null ? Number(pos.current_qty)     : null;
  const commission = pos.total_commission != null ? Number(pos.total_commission) : 0;

  // Null guards: missing or zero inputs mean PnL cannot be computed
  if (
    livePrice  === null || isNaN(livePrice)  ||
    avgEntry   === null || isNaN(avgEntry)   || avgEntry === 0 ||
    qty        === null || isNaN(qty)        || qty === 0
  ) {
    return { pnl: null, pct: null };
  }

  const dir  = pos.direction ? pos.direction.toUpperCase() : '';
  const sign = dir === 'BUY' ? 1 : (dir === 'SELL' ? -1 : 0);

  if (sign === 0) {
    // Unknown direction — skip the calculation
    return { pnl: null, pct: null };
  }

  const pnl = qty * (livePrice - avgEntry) * sign - commission;
  // Denominator is the entry notional
  const notional = avgEntry * qty;
  const pct = notional !== 0 ? (pnl / notional) * 100 : null;

  return { pnl, pct };
}

// ---------------------------------------------------------------------------
// Build table rows from REST data + live store prices
// ---------------------------------------------------------------------------

/**
 * Merge REST data with the current store state:
 * - If store.positions has the ticker, prefer it (fresher WS data, 1/sec).
 * - The price for PnL recalculation comes from store.livePrices.
 * - Original REST fields (entry, stop, etc.) come from _restRows (BFF source).
 *
 * @returns {Array<object>} — rows for dataTable
 */
function _buildRows() {
  const storePositions  = store.get('positions')  || {};
  const storeLivePrices = store.get('livePrices') || {};

  return _restRows.map(restPos => {
    const ticker = restPos.ticker;

    // Prefer fresh fields from the store (WS updates 1/sec), fall back to REST
    const storePos = storePositions[ticker];

    // Merge: WS data over REST for the mutable position fields
    const pos = storePos
      ? Object.assign({}, restPos, storePos, { ticker })
      : restPos;

    // Live price: store.livePrices first, REST field as fallback
    const livePrice = storeLivePrices[ticker] ?? pos.live_price ?? null;

    // Recompute PnL from the live price
    const { pnl, pct } = _calcPnl(pos, livePrice);

    // Stop: trailing_stop_loss takes priority over initial_stop_loss.
    // Use != null instead of || so a legitimate "0" stop is not hidden.
    const stop = pos.trailing_stop_loss != null
      ? pos.trailing_stop_loss
      : (pos.initial_stop_loss != null ? pos.initial_stop_loss : null);

    return {
      ticker,
      direction:    pos.direction  != null ? pos.direction  : null,
      status:       pos.status     != null ? pos.status     : null,
      // Rendered as "current / target" in the Qty cell
      _current_qty: pos.current_qty  != null ? pos.current_qty  : null,
      _target_qty:  pos.target_qty   != null ? pos.target_qty   : null,
      avg_entry_price: pos.avg_entry_price != null ? pos.avg_entry_price : null,
      live_price:   livePrice,
      _pnl:         pnl,
      _pct:         pct,
      _stop:        stop,
    };
  });
}

// ---------------------------------------------------------------------------
// Table columns
// ---------------------------------------------------------------------------

/**
 * Render the Qty cell as "current / target" in a single cell.
 * @param {*} _ — unused (column value by key)
 * @param {object} row
 * @returns {HTMLElement}
 */
function _renderQty(_, row) {
  const wrap = document.createElement('span');
  wrap.className = 'num';

  const cur  = fmtNum(row._current_qty, { decimals: 4 });
  const tgt  = fmtNum(row._target_qty,  { decimals: 4 });

  if (cur === '—' && tgt === '—') {
    wrap.textContent = '—';
    return wrap;
  }

  const curSpan = document.createElement('span');
  curSpan.textContent = cur;

  const sep = document.createTextNode(' / ');

  const tgtSpan = document.createElement('span');
  tgtSpan.className = 'num--neutral';
  tgtSpan.textContent = tgt;

  wrap.appendChild(curSpan);
  wrap.appendChild(sep);
  wrap.appendChild(tgtSpan);
  return wrap;
}

/**
 * Render the UnrealizedPnL cell as "+14.60 (+0.02%)" in a single cell.
 * @param {*} _ — column value by key (unused; reads _pnl/_pct from row)
 * @param {object} row
 * @returns {HTMLElement}
 */
function _renderPnl(_, row) {
  const wrap = document.createElement('span');

  const { pnl, pct } = { pnl: row._pnl, pct: row._pct };

  if (pnl === null) {
    wrap.className = 'num num--neutral dash';
    wrap.setAttribute('aria-label', 'нет данных');
    wrap.textContent = '—';
    return wrap;
  }

  const { text: pnlText, className: pnlClass } = fmtSignedPnl(pnl);
  const { text: pctText }                       = fmtSignedPnl(pct, { pct: true });

  wrap.className = `num ${pnlClass}`;

  const pnlSpan = document.createElement('span');
  pnlSpan.textContent = pnlText;

  // Percentage color matches the PnL color
  const pctSpan = document.createElement('span');
  pctSpan.className = pnlClass;
  pctSpan.style.fontSize = '0.8em';
  pctSpan.style.marginLeft = '0.35em';
  pctSpan.textContent = `(${pctText})`;

  wrap.appendChild(pnlSpan);
  wrap.appendChild(pctSpan);
  return wrap;
}

/** Table column definitions */
const COLUMNS = [
  {
    key:   'ticker',
    label: 'Тикер',
    render(v) {
      const span = document.createElement('span');
      span.className = 'fw-semibold';
      span.textContent = v ?? '—';
      return span;
    },
  },
  {
    key:   'direction',
    label: 'Направление',
    render(v) {
      return createDirectionPill(v);
    },
  },
  {
    key:   'status',
    label: 'Статус',
    render(v) {
      return createStatusPill(v);
    },
  },
  {
    key:    '_current_qty',
    label:  'Qty',
    align:  'right',
    render: _renderQty,
  },
  {
    key:   'avg_entry_price',
    label: 'Вход',
    align: 'right',
    render(v) {
      // Show "—" for "0" or null (entry price may stay "0" until the position is filled)
      if (v === null || v === undefined || Number(v) === 0) {
        const span = document.createElement('span');
        span.className = 'dash num--neutral';
        span.setAttribute('aria-label', 'нет данных');
        span.textContent = '—';
        return span;
      }
      const span = document.createElement('span');
      span.className = 'num';
      span.textContent = fmtPrice(v);
      return span;
    },
  },
  {
    key:   'live_price',
    label: 'Live',
    align: 'right',
    render(v) {
      const span = document.createElement('span');
      span.className = 'num';
      span.textContent = fmtPrice(v);
      return span;
    },
  },
  {
    key:    '_pnl',
    label:  'Unrealized PnL',
    align:  'right',
    render: _renderPnl,
  },
  {
    key:   '_stop',
    label: 'Стоп',
    align: 'right',
    render(v) {
      const span = document.createElement('span');
      span.className = 'num';
      span.textContent = fmtPrice(v);
      return span;
    },
  },
];

// ---------------------------------------------------------------------------
// KPI: total UnrealizedPnL
// ---------------------------------------------------------------------------

/**
 * Recompute the total PnL across all rows and update the KPI card.
 * @param {Array<object>} rows
 */
function _updateKpi(rows) {
  if (!_kpiCard) return;

  // Sum only positions with a non-null pnl
  let total = null;
  for (const row of rows) {
    if (row._pnl !== null) {
      total = (total ?? 0) + row._pnl;
    }
  }

  if (total === null) {
    _kpiCard.update({ value: '—', sub: '', tone: 'neutral' });
    return;
  }

  const { text, className } = fmtSignedPnl(total);
  // className like 'num--up' → tone = 'up'
  const tone = className.replace('num--', '') || 'neutral';
  _kpiCard.update({ value: text, sub: 'суммарный нереализованный PnL', tone });
}

// ---------------------------------------------------------------------------
// Table refresh (single entry point)
// ---------------------------------------------------------------------------

/**
 * Rebuild the rows and update the table + KPI.
 */
function _refresh() {
  if (!_table) return;
  const rows = _buildRows();
  _table.update(rows);
  _updateKpi(rows);
}

// ---------------------------------------------------------------------------
// REST data loading
// ---------------------------------------------------------------------------

/**
 * Initial load. Shows the skeleton/error state, merges with the store.
 * @param {HTMLElement} loadingEl — loading indicator element
 * @param {HTMLElement} errorEl   — error element
 */
async function _loadRest(loadingEl, errorEl) {
  loadingEl.hidden = false;
  errorEl.hidden   = true;

  try {
    const data = await getOpenPositions();

    /** @type {Array<object>} */
    const list = Array.isArray(data) ? data : [];

    // Defensive filter in case the BFF returns CLOSED/LIQUIDATED entries
    const CLOSED_STATUSES = new Set(['CLOSED', 'LIQUIDATED']);
    _restRows = list.filter(p => {
      const s = p.status ? p.status.toUpperCase() : '';
      return !CLOSED_STATUSES.has(s);
    });

    _refresh();
  } catch (err) {
    // Show the error without breaking the rest of the UI
    errorEl.hidden = false;
    const msgEl = errorEl.querySelector('.positions-error__msg');
    if (msgEl) {
      // textContent guards against XSS
      msgEl.textContent = `Не удалось загрузить позиции: ${err.message ?? 'неизвестная ошибка'}`;
    }
  } finally {
    loadingEl.hidden = true;
  }
}

// ---------------------------------------------------------------------------
// mount / unmount
// ---------------------------------------------------------------------------

/**
 * Mount the view into container.
 * @param {HTMLElement} container
 */
export function mount(container) {
  _cleanup();
  container.innerHTML = '';

  // --- Heading ---
  const heading = document.createElement('h1');
  heading.className = 't-heading';
  heading.textContent = 'Открытые позиции';
  container.appendChild(heading);

  // --- KPI: total PnL ---
  _kpiCard = createKpiCard({
    label: 'Суммарный Unrealized PnL',
    value: '—',
    tone:  'neutral',
  });
  const kpiGrid = document.createElement('div');
  kpiGrid.className = 'kpi-grid';
  kpiGrid.appendChild(_kpiCard);
  container.appendChild(kpiGrid);

  // --- Loading indicator ---
  const loadingEl = document.createElement('div');
  loadingEl.className = 'empty-state';
  loadingEl.setAttribute('aria-live', 'polite');
  loadingEl.setAttribute('aria-busy', 'true');

  const loadIcon = document.createElement('div');
  loadIcon.className = 'empty-state__icon';
  loadIcon.setAttribute('aria-hidden', 'true');
  loadIcon.textContent = '⟳';

  const loadText = document.createElement('p');
  loadText.className = 'empty-state__text';
  loadText.textContent = 'Загрузка позиций…';

  loadingEl.appendChild(loadIcon);
  loadingEl.appendChild(loadText);
  loadingEl.hidden = true;
  container.appendChild(loadingEl);

  // --- Error block (hidden by default) ---
  const errorEl = document.createElement('div');
  errorEl.className = 'notice notice--warn';
  errorEl.setAttribute('role', 'alert');

  const errorMsg = document.createElement('span');
  errorMsg.className = 'positions-error__msg';
  errorEl.appendChild(errorMsg);
  errorEl.hidden = true;
  container.appendChild(errorEl);

  // --- Table panel ---
  const panel = document.createElement('section');
  panel.className = 'panel';

  const panelHead = document.createElement('header');
  panelHead.className = 'panel__head';

  const panelTitle = document.createElement('h2');
  panelTitle.className = 'panel__title';
  panelTitle.textContent = 'Открытые позиции';

  panelHead.appendChild(panelTitle);
  panel.appendChild(panelHead);

  const panelBody = document.createElement('div');
  panelBody.className = 'panel__body panel__body--flush';

  // Create the table with empty rows — populated after the load completes
  _table = createDataTable({
    columns:   COLUMNS,
    rows:      [],
    rowKey:    'ticker',
    emptyText: 'Открытых позиций нет',
  });

  panelBody.appendChild(_table.el);
  panel.appendChild(panelBody);
  container.appendChild(panel);

  // --- Initial REST load ---
  _loadRest(loadingEl, errorEl);

  // --- Subscribe to store.positions (system_state WS, 1/sec) ---
  const unsubPositions = store.subscribe('positions', () => {
    // On a positions update, rebuild the rows.
    // _restRows stays the source of the list/metadata; the store adds live data.
    _refresh();
  });
  _unsubs.push(unsubPositions);

  // --- Subscribe to store.livePrices (system_state WS, 1/sec) ---
  const unsubPrices = store.subscribe('livePrices', () => {
    // On a new price, recompute PnL for all positions
    _refresh();
  });
  _unsubs.push(unsubPrices);
}

/**
 * Unmount the view — tear down all subscriptions.
 */
export function unmount() {
  _cleanup();
}

// ---------------------------------------------------------------------------
// Internal cleanup
// ---------------------------------------------------------------------------

function _cleanup() {
  _unsubs.forEach(fn => fn());
  _unsubs.length = 0;

  _timers.forEach(id => clearInterval(id));
  _timers.length = 0;

  // Reset module-level state
  _restRows  = [];
  _table     = null;
  _kpiCard   = null;
}
