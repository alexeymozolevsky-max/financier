/**
 * api.js — тонкие fetch-обёртки над REST BFF веб-терминала: позиции, история,
 * баланс, статистика, рыночное состояние, импорт истории, бэктест и
 * рантайм-конфиг стратегии.
 *
 * Thin fetch wrappers over the terminal's REST BFF: positions, history,
 * balance, stats, market state, history import, backtest and the strategy
 * runtime config. Every function returns a Promise resolving to the parsed
 * response. A non-2xx status throws an Error carrying .status and .body (the
 * parsed response body). Decimal strings are NOT parsed to float here —
 * formatting lives in format.js. Null fields and empty arrays are returned
 * exactly as sent by the server.
 *
 * עטיפות fetch דקות מעל ה-REST BFF של טרמינל הווב: פוזיציות, היסטוריה, יתרה,
 * סטטיסטיקה, מצב שוק, ייבוא היסטוריה, backtest ותצורת ריצה של האסטרטגיה. כל
 * פונקציה מחזירה Promise עם הנתונים; תגובה שאינה 2xx נזרקת כ-Error.
 */

import { API_BASE } from '/src/config.js';

/**
 * Internal fetch with HTTP status checking.
 * @param {string} path — path starting with /
 * @param {RequestInit} [opts]
 * @returns {Promise<*>} parsed JSON, or null on 204
 */
async function _fetch(path, opts = {}) {
  const url = `${API_BASE}${path}`;
  let response;
  try {
    response = await fetch(url, {
      headers: { 'Accept': 'application/json', ...opts.headers },
      ...opts,
    });
  } catch (netErr) {
    const err = new Error(`Сетевая ошибка: ${netErr.message}`);
    err.body = null;
    throw err;
  }

  if (response.status === 204) return null;

  let body;
  try {
    body = await response.json();
  } catch {
    body = null;
  }

  if (!response.ok) {
    const err = new Error(
      `HTTP ${response.status} на ${path}: ${body?.error ?? response.statusText}`
    );
    err.status = response.status;
    err.body   = body;
    throw err;
  }

  return body;
}

// ---------------------------------------------------------------------------
// Open positions (from Redis state:position:*)
// ---------------------------------------------------------------------------
/**
 * GET /api/positions/open
 * @returns {Promise<Array>} array of position objects
 */
export function getOpenPositions() {
  return _fetch('/api/positions/open');
}

// ---------------------------------------------------------------------------
// Position history (from trading.positions)
// ---------------------------------------------------------------------------
/**
 * GET /api/history/positions
 * @param {{ status?: string, limit?: number, offset?: number }} [params]
 * @returns {Promise<Array>} array of positions
 */
export function getHistoryPositions(params = {}) {
  const q = _buildQuery(params);
  return _fetch(`/api/history/positions${q}`);
}

// ---------------------------------------------------------------------------
// Order history (from trading.orders)
// ---------------------------------------------------------------------------
/**
 * GET /api/history/orders
 * @param {{ position_id?: number, limit?: number, offset?: number }} [params]
 * @returns {Promise<Array>} array of orders
 */
export function getHistoryOrders(params = {}) {
  const q = _buildQuery(params);
  return _fetch(`/api/history/orders${q}`);
}

// ---------------------------------------------------------------------------
// Account balance
// ---------------------------------------------------------------------------
/**
 * GET /api/account/balance
 * @returns {Promise<object>} balance object
 */
export function getBalance() {
  return _fetch('/api/account/balance');
}

// ---------------------------------------------------------------------------
// Summary statistics
// ---------------------------------------------------------------------------
/**
 * GET /api/stats/summary
 * @param {{ from?: string, to?: string }} [params]
 * @returns {Promise<object>} summary object
 */
export function getStatsSummary(params = {}) {
  const q = _buildQuery(params);
  return _fetch(`/api/stats/summary${q}`);
}

// ---------------------------------------------------------------------------
// Equity curve
// ---------------------------------------------------------------------------
/**
 * GET /api/stats/equity_curve
 * @param {{ from?: string, to?: string }} [params]
 * @returns {Promise<{ points: Array, max_drawdown: string, start_equity: string }>}
 */
export function getEquityCurve(params = {}) {
  const q = _buildQuery(params);
  return _fetch(`/api/stats/equity_curve${q}`);
}

// ---------------------------------------------------------------------------
// Consensus (state:consensus:{ticker})
// ---------------------------------------------------------------------------
/**
 * GET /api/consensus
 * @param {string} [ticker] default BTCUSDT
 * @returns {Promise<object|null>} consensus object, or null
 */
export function getConsensus(ticker) {
  const q = ticker ? `?ticker=${encodeURIComponent(ticker)}` : '';
  return _fetch(`/api/consensus${q}`);
}

// ---------------------------------------------------------------------------
// Macro state (state:macro:{ticker})
// ---------------------------------------------------------------------------
/**
 * GET /api/macro
 * @param {string} [ticker]
 * @returns {Promise<object>} hash object, or {}
 */
export function getMacro(ticker) {
  const q = ticker ? `?ticker=${encodeURIComponent(ticker)}` : '';
  return _fetch(`/api/macro${q}`);
}

// ---------------------------------------------------------------------------
// Microstructure (state:microstructure:{ticker})
// ---------------------------------------------------------------------------
/**
 * GET /api/microstructure
 * @param {string} [ticker]
 * @returns {Promise<{ cvd: string|null, ofi_accumulated: string|null, updated_at: string|null, wall_score: null }>}
 */
export function getMicrostructure(ticker) {
  const q = ticker ? `?ticker=${encodeURIComponent(ticker)}` : '';
  return _fetch(`/api/microstructure${q}`);
}

// ---------------------------------------------------------------------------
// Price history (ticks for the chart)
// ---------------------------------------------------------------------------
/**
 * GET /api/history/prices
 * @param {string} [ticker]
 * @returns {Promise<Array<{ time: number, value: number }>>}
 */
export function getPriceHistory(ticker) {
  const q = ticker ? `?ticker=${encodeURIComponent(ticker)}` : '';
  return _fetch(`/api/history/prices${q}`);
}

// ---------------------------------------------------------------------------
// History import
// ---------------------------------------------------------------------------
/**
 * POST /api/history/import
 * @param {{ ticker: string, start_year: number, start_month: number, end_year: number, end_month: number }} body
 * @returns {Promise<{ job_id: string, status: string }>}
 */
export function postImport(body) {
  return _fetch('/api/history/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/**
 * GET /api/history/import/{job_id}
 * @param {string} jobId
 * @returns {Promise<object>} import job status
 */
export function getImportStatus(jobId) {
  return _fetch(`/api/history/import/${encodeURIComponent(jobId)}`);
}

/**
 * POST /api/history/import/{job_id}/cancel
 * @param {string} jobId
 * @returns {Promise<{ job_id: string, status: string }>}
 */
export function cancelImport(jobId) {
  return _fetch(`/api/history/import/${encodeURIComponent(jobId)}/cancel`, {
    method: 'POST',
  });
}

// ---------------------------------------------------------------------------
// Backtest
// ---------------------------------------------------------------------------
/**
 * POST /api/backtest
 * @param {{ ticker: string, start_year: number, start_month: number, end_year: number, end_month: number, strategy: string }} body
 * @returns {Promise<{ job_id: string, status: string, note: string }>}
 */
export function postBacktest(body) {
  return _fetch('/api/backtest', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

// ---------------------------------------------------------------------------
// Strategy runtime config
// ---------------------------------------------------------------------------
/**
 * GET /api/config — values + self-describing schema + presets.
 * @returns {Promise<{ values: object, schema: Array, presets: object, commands_enabled: boolean }>}
 */
export function getConfig() {
  return _fetch('/api/config');
}

/**
 * POST /api/config — apply edits (validated against the schema on the BFF).
 * @param {object} values — {field: value} dict (+ instruments {ticker:{...}})
 * @returns {Promise<{ values: object, changed: Array<string> }>}
 */
export function saveConfig(values) {
  return _fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ values }),
  });
}

/**
 * POST /api/config/preset — apply a named preset (phaseA / legacy).
 * @param {string} name
 * @returns {Promise<{ values: object, preset: string }>}
 */
export function applyConfigPreset(name) {
  return _fetch('/api/config/preset', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  });
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
/**
 * Build a query string from a params object.
 * Skips undefined/null/empty-string values.
 * @param {object} params
 * @returns {string} — '' or '?key=val&...'
 */
function _buildQuery(params) {
  const entries = Object.entries(params).filter(
    ([, v]) => v !== undefined && v !== null && v !== ''
  );
  if (entries.length === 0) return '';
  const qs = entries
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`)
    .join('&');
  return `?${qs}`;
}
