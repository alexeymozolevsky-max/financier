/**
 * history.js — вью-модуль «История»: мастер-детейл по позициям. Таблица позиций
 * с фильтром по статусу и пагинацией; клик по строке раскрывает подтаблицу
 * ордеров этой позиции.
 *
 * history.js — the "History" view: a master-detail browser over trading
 * positions. Renders a paginated positions table with a status filter;
 * clicking a row expands an inline sub-table of the position's orders,
 * lazy-loaded and cached per position_id. Follows the view lifecycle
 * contract: mount() builds the DOM and state, unmount() resets all module
 * state and DOM references via _cleanup().
 *
 * history.js — תצוגת "היסטוריה": master-detail של פוזיציות מסחר. טבלת
 * פוזיציות עם סינון לפי סטטוס ועימוד; לחיצה על שורה פותחת תת-טבלה של
 * פקודות (orders) של אותה פוזיציה.
 */

import { getHistoryPositions, getHistoryOrders } from '/src/core/api.js';
import { createDataTable } from '/src/ui/components/dataTable.js';
import { createStatusPill } from '/src/ui/components/statusPill.js';
import { createDirectionPill } from '/src/ui/components/directionPill.js';
import { toast } from '/src/ui/components/toast.js';
import {
  fmtTime,
  fmtPrice,
  fmtSignedPnl,
  fmtNum,
} from '/src/core/format.js';

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

/** Number of positions per page */
const PAGE_LIMIT = 50;

/** Status filter options */
const STATUS_OPTIONS = [
  { value: '', label: 'Все' },
  { value: 'CLOSED', label: 'CLOSED' },
  { value: 'LIQUIDATED', label: 'LIQUIDATED' },
  { value: 'OPEN', label: 'OPEN' },
  { value: 'TRAILING', label: 'TRAILING' },
  { value: 'ACCUMULATING', label: 'ACCUMULATING' },
];

// ---------------------------------------------------------------------------
// View state (reset in _cleanup)
// ---------------------------------------------------------------------------

/** Current pagination offset */
let _offset = 0;
/** Current status filter */
let _statusFilter = '';
/** Last loaded array of positions */
let _rows = [];
/** Whether a positions load is currently in flight */
let _loading = false;
/** Orders cache keyed by position_id: Map<number, Array> */
const _ordersCache = new Map();
/** Set of expanded position_ids */
const _expandedIds = new Set();
/** DOM element references (populated in mount) */
let _btnPrev = null;
let _btnNext = null;
let _pageInfo = null;
let _statusSelect = null;
let _tableInstance = null;
/** Wrapper element holding the table and detail rows */
let _tableContainer = null;

// ---------------------------------------------------------------------------
// Helper components
// ---------------------------------------------------------------------------

/**
 * Create a span color-coded by PnL sign.
 * @param {string|null} v
 * @returns {HTMLElement}
 */
function _makePnlCell(v) {
  const { text, className } = fmtSignedPnl(v);
  const span = document.createElement('span');
  span.className = `num ${className}`;
  span.textContent = text;
  return span;
}

/**
 * Create a numeric span (price/qty).
 * @param {string|null} v
 * @param {function} formatter
 * @returns {HTMLElement}
 */
function _makeNumSpan(v, formatter) {
  const span = document.createElement('span');
  span.className = 'num';
  span.textContent = formatter(v);
  return span;
}

/**
 * Dash span for empty values.
 * @returns {HTMLElement}
 */
function _makeDash() {
  const span = document.createElement('span');
  span.className = 'dash';
  span.setAttribute('aria-label', 'нет данных');
  span.textContent = '—';
  return span;
}

// ---------------------------------------------------------------------------
// Positions table columns
// ---------------------------------------------------------------------------

/** Columns of the master positions table */
const POSITION_COLUMNS = [
  {
    key: 'ticker',
    label: 'Тикер',
    render(v) {
      const span = document.createElement('span');
      span.className = 'fw-semibold';
      span.textContent = v ?? '—';
      return span;
    },
  },
  {
    key: 'direction',
    label: 'Направление',
    render(v) {
      return createDirectionPill(v);
    },
  },
  {
    key: 'status',
    label: 'Статус',
    render(v) {
      return createStatusPill(v);
    },
  },
  {
    key: 'opened_at',
    label: 'Открыта',
    render(v) {
      return _makeNumSpan(v, fmtTime);
    },
  },
  {
    key: 'closed_at',
    label: 'Закрыта',
    render(v) {
      // null/undefined → dash; an empty string '' also counts as missing
      if (v == null || v === '') return _makeDash();
      return _makeNumSpan(v, fmtTime);
    },
  },
  {
    key: 'avg_entry_price',
    label: 'Ср. вход',
    align: 'right',
    render(v) {
      // null/undefined → dash; "0" is a legitimate Decimal value, render as 0.00
      if (v == null) return _makeDash();
      return _makeNumSpan(v, fmtPrice);
    },
  },
  {
    key: 'current_qty',
    label: 'Кол-во',
    align: 'right',
    render(v) {
      return _makeNumSpan(v, (x) => fmtNum(x, { decimals: 4 }));
    },
  },
  {
    key: 'realized_pnl',
    label: 'PnL',
    align: 'right',
    render(v) {
      // null/undefined → dash; "0" is a legitimate realized_pnl of a break-even trade
      if (v == null) return _makeDash();
      return _makePnlCell(v);
    },
  },
];

// ---------------------------------------------------------------------------
// Orders sub-table columns
// ---------------------------------------------------------------------------

/** Columns of the detail orders table */
const ORDER_COLUMNS = [
  {
    key: 'created_at',
    label: 'Время',
    render(v) {
      return _makeNumSpan(v, fmtTime);
    },
  },
  {
    key: 'side',
    label: 'Сторона',
    render(v) {
      return createDirectionPill(v);
    },
  },
  {
    key: 'order_type',
    label: 'Тип',
    render(v) {
      const span = document.createElement('span');
      span.textContent = v ?? '—';
      return span;
    },
  },
  {
    key: 'tranche_tier',
    label: 'Транш',
    align: 'right',
    render(v) {
      if (v === null || v === undefined) return _makeDash();
      const span = document.createElement('span');
      span.className = 'num';
      span.textContent = String(v);
      return span;
    },
  },
  {
    key: 'target_qty',
    label: 'Цель',
    align: 'right',
    render(v) {
      return _makeNumSpan(v, (x) => fmtNum(x, { decimals: 4 }));
    },
  },
  {
    key: 'executed_qty',
    label: 'Исполнено',
    align: 'right',
    render(v) {
      return _makeNumSpan(v, (x) => fmtNum(x, { decimals: 4 }));
    },
  },
  {
    key: 'average_fill_price',
    label: 'Ср. цена',
    align: 'right',
    render(v) {
      // null/undefined → dash; "0" is a legitimate Decimal value
      if (v == null) return _makeDash();
      return _makeNumSpan(v, fmtPrice);
    },
  },
  {
    key: 'commission_paid',
    label: 'Комиссия',
    align: 'right',
    render(v) {
      // null/undefined → dash; "0" is a legitimate zero commission
      if (v == null) return _makeDash();
      return _makeNumSpan(v, (x) => fmtNum(x, { decimals: 6 }));
    },
  },
  {
    key: 'status',
    label: 'Статус',
    render(v) {
      return createStatusPill(v);
    },
  },
];

// ---------------------------------------------------------------------------
// Orders sub-table (detail)
// ---------------------------------------------------------------------------

/**
 * Create a detail row that hosts the orders sub-table.
 * @param {number} positionId
 * @param {number} colSpan
 * @returns {HTMLTableRowElement}
 */
function _createDetailRow(positionId, colSpan) {
  const detailTr = document.createElement('tr');
  detailTr.className = 'dt-detail';
  detailTr.setAttribute('data-detail-for', String(positionId));

  const td = document.createElement('td');
  td.setAttribute('colspan', String(colSpan));

  const inner = document.createElement('div');
  inner.className = 'dt-detail__inner';

  // Show a skeleton while orders are loading
  const skeleton = document.createElement('div');
  skeleton.className = 'dt-empty';
  skeleton.setAttribute('aria-live', 'polite');
  skeleton.setAttribute('aria-busy', 'true');

  const skSpan = document.createElement('span');
  skSpan.className = 'skeleton';
  skSpan.style.display = 'inline-block';
  skSpan.style.width = '200px';
  skSpan.style.height = '1em';
  skeleton.appendChild(skSpan);
  inner.appendChild(skeleton);

  td.appendChild(inner);
  detailTr.appendChild(td);

  return detailTr;
}

/**
 * Render the orders sub-table into the detail row's inner container.
 * @param {HTMLElement} inner
 * @param {Array} orders
 */
function _renderOrdersTable(inner, orders) {
  inner.innerHTML = '';

  if (!orders || orders.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'dt-empty';
    empty.textContent = 'Ордеров нет';
    inner.appendChild(empty);
    return;
  }

  const tableInst = createDataTable({
    columns: ORDER_COLUMNS,
    rows: orders,
    rowKey: 'id',
    emptyText: 'Ордеров нет',
  });
  inner.appendChild(tableInst.el);
}

// ---------------------------------------------------------------------------
// Detail row insertion/removal
// ---------------------------------------------------------------------------

/**
 * Find the <tbody> inside the table wrapper element.
 * @returns {HTMLTableSectionElement|null}
 */
function _getTbody() {
  if (!_tableContainer) return null;
  return _tableContainer.querySelector('table.dt tbody');
}

/**
 * Find the position <tr> in tbody by position_id.
 * dataTable renders rows without a data attribute — locate by index in _rows.
 * @param {number} positionId
 * @returns {{ tr: HTMLTableRowElement, index: number }|null}
 */
function _findPositionTr(positionId) {
  const tbody = _getTbody();
  if (!tbody) return null;
  const idx = _rows.findIndex(r => r.id === positionId);
  if (idx === -1) return null;
  // Detail rows are interleaved with position rows, so filter them out:
  // among rows that are NOT dt-detail, the index matches _rows
  const regularRows = Array.from(tbody.querySelectorAll('tr:not(.dt-detail)'));
  const tr = regularRows[idx] ?? null;
  return tr ? { tr, index: idx } : null;
}

/**
 * Find an existing detail row for the given position.
 * @param {number} positionId
 * @returns {HTMLTableRowElement|null}
 */
function _findDetailRow(positionId) {
  const tbody = _getTbody();
  if (!tbody) return null;
  return tbody.querySelector(`tr.dt-detail[data-detail-for="${positionId}"]`);
}

/**
 * Expand/collapse a position's detail.
 * Caches orders after the first load.
 * @param {object} row  — position object
 */
async function _toggleDetail(row) {
  const posId = row.id;
  const posResult = _findPositionTr(posId);
  if (!posResult) return;

  const { tr } = posResult;

  if (_expandedIds.has(posId)) {
    // --- Collapse ---
    _expandedIds.delete(posId);
    tr.classList.remove('is-expanded');
    tr.setAttribute('aria-expanded', 'false');
    const existingDetail = _findDetailRow(posId);
    if (existingDetail) existingDetail.remove();
    return;
  }

  // --- Expand ---
  _expandedIds.add(posId);
  tr.classList.add('is-expanded');
  tr.setAttribute('aria-expanded', 'true');

  const colSpan = POSITION_COLUMNS.length;
  const detailTr = _createDetailRow(posId, colSpan);
  const inner = detailTr.querySelector('.dt-detail__inner');

  // Insert the detail row right after the position row
  tr.insertAdjacentElement('afterend', detailTr);

  // If orders are already cached, render without a request
  if (_ordersCache.has(posId)) {
    _renderOrdersTable(inner, _ordersCache.get(posId));
    return;
  }

  // Load orders
  try {
    const orders = await getHistoryOrders({ position_id: posId });
    _ordersCache.set(posId, orders ?? []);
    // Make sure the detail was not collapsed while loading
    if (_expandedIds.has(posId)) {
      _renderOrdersTable(inner, _ordersCache.get(posId));
    }
  } catch (err) {
    if (_expandedIds.has(posId)) {
      const errDiv = document.createElement('div');
      errDiv.className = 'dt-empty';
      errDiv.textContent = 'Ошибка загрузки ордеров';
      inner.innerHTML = '';
      inner.appendChild(errDiv);
    }
    toast.show('Ошибка загрузки ордеров', {
      type: 'error',
      detail: err.message,
    });
  }
}

// ---------------------------------------------------------------------------
// Data loading
// ---------------------------------------------------------------------------

/**
 * Load a page of positions and refresh the table + pagination buttons.
 */
async function _loadPage() {
  if (_loading) return;
  _loading = true;
  _setLoadingState(true);

  try {
    const params = { limit: PAGE_LIMIT, offset: _offset };
    if (_statusFilter) params.status = _statusFilter;

    const data = await getHistoryPositions(params);
    _rows = Array.isArray(data) ? data : [];

    // Collapse all details (data changed; position_ids may no longer match)
    _collapseAll();

    // Refresh the table
    if (_tableInstance) {
      _tableInstance.update(_rows);
    }

    // Re-apply aria-expanded and data attributes to rows after render
    _bindRowAriaState();

    // Refresh pagination
    _updatePagination();
  } catch (err) {
    toast.show('Ошибка загрузки истории', {
      type: 'error',
      detail: err.message,
    });
  } finally {
    _loading = false;
    _setLoadingState(false);
  }
}

/**
 * Apply the current aria-expanded state and data-pos-id to clickable rows.
 * dataTable.js renders rows with role="button" but without aria-expanded.
 */
function _bindRowAriaState() {
  const tbody = _getTbody();
  if (!tbody) return;
  const regularRows = Array.from(tbody.querySelectorAll('tr.is-expandable'));
  regularRows.forEach((tr, idx) => {
    const row = _rows[idx];
    if (!row) return;
    const isExp = _expandedIds.has(row.id);
    tr.setAttribute('aria-expanded', isExp ? 'true' : 'false');
    tr.setAttribute('data-pos-id', String(row.id));
  });
}

/**
 * Collapse all open details and clear the expanded set.
 */
function _collapseAll() {
  const tbody = _getTbody();
  if (tbody) {
    tbody.querySelectorAll('tr.dt-detail').forEach(tr => tr.remove());
    tbody.querySelectorAll('tr.is-expanded').forEach(tr => {
      tr.classList.remove('is-expanded');
      tr.setAttribute('aria-expanded', 'false');
    });
  }
  _expandedIds.clear();
}

/**
 * Disable/enable UI controls while loading.
 * @param {boolean} on
 */
function _setLoadingState(on) {
  if (_btnPrev) _btnPrev.disabled = on;
  if (_btnNext) _btnNext.disabled = on;
  if (_statusSelect) _statusSelect.disabled = on;
}

/**
 * Recompute pagination button availability and the range text.
 */
function _updatePagination() {
  const from = _rows.length === 0 ? 0 : _offset + 1;
  const to   = _offset + _rows.length;
  const isLastPage = _rows.length < PAGE_LIMIT;

  if (_pageInfo) {
    _pageInfo.textContent = _rows.length === 0
      ? 'Нет данных'
      : `${from}–${to}`;
  }

  if (_btnPrev) {
    _btnPrev.disabled = _offset === 0 || _loading;
  }
  if (_btnNext) {
    _btnNext.disabled = isLastPage || _loading;
  }
}

// ---------------------------------------------------------------------------
// mount / unmount
// ---------------------------------------------------------------------------

export function mount(container) {
  _cleanup();
  container.innerHTML = '';

  // --- Heading ---
  const heading = document.createElement('h1');
  heading.className = 't-heading';
  heading.textContent = 'История сделок';

  // --- Filter + pagination toolbar ---
  const toolbar = document.createElement('div');
  toolbar.className = 'panel';
  toolbar.style.marginBottom = 'var(--space-3, 12px)';

  const toolbarBody = document.createElement('div');
  toolbarBody.className = 'panel__body';
  toolbarBody.style.display = 'flex';
  toolbarBody.style.alignItems = 'center';
  toolbarBody.style.gap = 'var(--space-3, 12px)';
  toolbarBody.style.flexWrap = 'wrap';

  // Status filter
  const filterLabel = document.createElement('label');
  filterLabel.className = 't-label';
  filterLabel.setAttribute('for', 'history-status-filter');
  filterLabel.textContent = 'Статус:';

  _statusSelect = document.createElement('select');
  _statusSelect.id = 'history-status-filter';
  _statusSelect.className = 'field';
  _statusSelect.setAttribute('aria-label', 'Фильтр по статусу позиции');

  for (const opt of STATUS_OPTIONS) {
    const option = document.createElement('option');
    option.value = opt.value;
    option.textContent = opt.label;
    if (opt.value === _statusFilter) option.selected = true;
    _statusSelect.appendChild(option);
  }

  _statusSelect.addEventListener('change', () => {
    _statusFilter = _statusSelect.value;
    _offset = 0;
    _loadPage();
  });

  // Pagination: range info + buttons
  const paginationWrap = document.createElement('div');
  paginationWrap.style.display = 'flex';
  paginationWrap.style.alignItems = 'center';
  paginationWrap.style.gap = 'var(--space-2, 8px)';
  paginationWrap.style.marginLeft = 'auto';

  _pageInfo = document.createElement('span');
  _pageInfo.className = 'num t-secondary';
  _pageInfo.setAttribute('aria-live', 'polite');
  _pageInfo.setAttribute('aria-atomic', 'true');
  _pageInfo.textContent = '…';

  _btnPrev = document.createElement('button');
  _btnPrev.className = 'btn btn--ghost btn--sm';
  _btnPrev.setAttribute('aria-label', 'Предыдущая страница');
  _btnPrev.textContent = '← Назад';
  _btnPrev.disabled = true;
  _btnPrev.addEventListener('click', () => {
    if (_offset >= PAGE_LIMIT) {
      _offset -= PAGE_LIMIT;
      _loadPage();
    }
  });

  _btnNext = document.createElement('button');
  _btnNext.className = 'btn btn--ghost btn--sm';
  _btnNext.setAttribute('aria-label', 'Следующая страница');
  _btnNext.textContent = 'Вперёд →';
  _btnNext.disabled = true;
  _btnNext.addEventListener('click', () => {
    _offset += PAGE_LIMIT;
    _loadPage();
  });

  paginationWrap.appendChild(_pageInfo);
  paginationWrap.appendChild(_btnPrev);
  paginationWrap.appendChild(_btnNext);

  toolbarBody.appendChild(filterLabel);
  toolbarBody.appendChild(_statusSelect);
  toolbarBody.appendChild(paginationWrap);
  toolbar.appendChild(toolbarBody);

  // --- Table panel ---
  const tablePanel = document.createElement('section');
  tablePanel.className = 'panel';
  tablePanel.setAttribute('aria-label', 'История позиций');

  const tablePanelBody = document.createElement('div');
  tablePanelBody.className = 'panel__body panel__body--flush';

  // Create the dataTable instance
  _tableInstance = createDataTable({
    columns: POSITION_COLUMNS,
    rows: [],
    rowKey: 'id',
    onRowClick: _toggleDetail,
    emptyText: 'История пуста',
  });

  // Keep a wrapper reference for later tbody lookups
  _tableContainer = _tableInstance.el;

  tablePanelBody.appendChild(_tableContainer);
  tablePanel.appendChild(tablePanelBody);

  // --- Assembly ---
  container.appendChild(heading);
  container.appendChild(toolbar);
  container.appendChild(tablePanel);

  // --- Initial load ---
  _loadPage();
}

export function unmount() {
  _cleanup();
}

// ---------------------------------------------------------------------------
// Internal cleanup
// ---------------------------------------------------------------------------

function _cleanup() {
  // Reset state
  _offset       = 0;
  _statusFilter = '';
  _rows         = [];
  _loading      = false;
  _ordersCache.clear();
  _expandedIds.clear();

  // Reset DOM references
  _btnPrev        = null;
  _btnNext        = null;
  _pageInfo       = null;
  _statusSelect   = null;
  _tableInstance  = null;
  _tableContainer = null;
}
