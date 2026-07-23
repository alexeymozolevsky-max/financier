/**
 * format.js — форматтеры данных для отображения: числа, деньги, проценты,
 * PnL, цены, дата-время и идентификаторы; пустые значения выводятся как «—».
 *
 * format.js — display formatters.
 * Rules:
 *   - null / undefined / '' / 'None' / NaN → '—' (em-dash)
 *   - Decimal strings: Number() conversion for display only; sign is preserved
 *   - Numbers are always monospaced (tabular-nums via the .num CSS class,
 *     applied by the caller)
 *   - PnL sign: > 0 → className 'num--up', < 0 → 'num--down', otherwise 'num--neutral'
 *
 * format.js — פונקציות עיצוב נתונים לתצוגה: מספרים, סכומי כסף, אחוזים,
 * PnL, מחירים, תאריך-שעה ומזהים; ערכים ריקים מוצגים כמקף (—).
 */

// ---------------------------------------------------------------------------
// Null-safe base check
// ---------------------------------------------------------------------------

/**
 * Check whether a value is "empty" (missing).
 * @param {*} v
 * @returns {boolean}
 */
function _isEmpty(v) {
  if (v === null || v === undefined) return true;
  if (typeof v === 'number' && isNaN(v)) return true;
  if (typeof v === 'string' && (v === '' || v === 'None' || v === 'null' || v === 'undefined')) return true;
  return false;
}

/**
 * Return '—' for empty values, otherwise the value itself.
 * Used by components: if (dash(val) === '—') → <span class="dash">
 *
 * @param {*} v
 * @returns {string}
 */
export function dash(v) {
  return _isEmpty(v) ? '—' : v;
}

// ---------------------------------------------------------------------------
// Numbers
// ---------------------------------------------------------------------------

/**
 * Basic number formatting with thousands separators.
 *
 * @param {string|number|null} v
 * @param {{ decimals?: number, signed?: boolean }} [opts]
 *   decimals  — number of fraction digits (default: auto)
 *   signed    — always render the sign (default: false)
 * @returns {string} — '—' when empty
 */
export function fmtNum(v, opts = {}) {
  if (_isEmpty(v)) return '—';
  const n = Number(v);
  if (isNaN(n)) return '—';

  const { decimals, signed = false } = opts;

  const formatted = decimals !== undefined
    ? n.toLocaleString('ru-RU', {
        minimumFractionDigits: decimals,
        maximumFractionDigits: decimals,
        useGrouping: true,
      })
    : n.toLocaleString('ru-RU', { useGrouping: true });

  if (signed && n > 0) return `+${formatted}`;
  return formatted;
}

/**
 * Format as a monetary amount (2 decimals, grouping).
 * @param {string|number|null} v
 * @param {{ signed?: boolean }} [opts]
 * @returns {string}
 */
export function fmtMoney(v, opts = {}) {
  if (_isEmpty(v)) return '—';
  const n = Number(v);
  if (isNaN(n)) return '—';
  const { signed = false } = opts;
  const s = n.toLocaleString('ru-RU', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
    useGrouping: true,
  });
  if (signed && n > 0) return `+${s}`;
  return s;
}

/**
 * Format as a percentage (2 decimals, with % suffix).
 * @param {string|number|null} v   value is already in percent (not a fraction)
 * @param {{ signed?: boolean }} [opts]
 * @returns {string}
 */
export function fmtPct(v, opts = {}) {
  if (_isEmpty(v)) return '—';
  const n = Number(v);
  if (isNaN(n)) return '—';
  const { signed = false } = opts;
  const s = n.toLocaleString('ru-RU', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }) + '%';
  if (signed && n > 0) return `+${s}`;
  return s;
}

/**
 * Format signed PnL: returns an object { text, className }.
 * className: 'num--up' | 'num--down' | 'num--neutral'
 *
 * @param {string|number|null} v
 * @param {{ pct?: boolean }} [opts]  pct — append a % suffix
 * @returns {{ text: string, className: string }}
 */
export function fmtSignedPnl(v, opts = {}) {
  if (_isEmpty(v)) return { text: '—', className: 'num--neutral' };
  const n = Number(v);
  if (isNaN(n)) return { text: '—', className: 'num--neutral' };

  const { pct = false } = opts;

  const abs = Math.abs(n).toLocaleString('ru-RU', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
    useGrouping: true,
  });

  let text, className;
  if (n > 0) {
    text = `+${abs}${pct ? '%' : ''}`;
    className = 'num--up';
  } else if (n < 0) {
    text = `−${abs}${pct ? '%' : ''}`; // U+2212 minus sign
    className = 'num--down';
  } else {
    text = `0.00${pct ? '%' : ''}`;
    className = 'num--neutral';
  }

  return { text, className };
}

/**
 * Format a price (auto precision: <1 → 6 digits, 1–10 → 4 digits, ≥10 → 2 digits).
 * @param {string|number|null} v
 * @returns {string}
 */
export function fmtPrice(v) {
  if (_isEmpty(v)) return '—';
  const n = Number(v);
  if (isNaN(n)) return '—';

  let decimals = 2;
  if (n < 1)    decimals = 6;
  else if (n < 10)   decimals = 4;
  else if (n < 1000) decimals = 2;
  else               decimals = 2;

  return n.toLocaleString('ru-RU', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
    useGrouping: true,
  });
}

/**
 * Format an ISO8601 string or unix timestamp as a readable date-time.
 * @param {string|number|null} v
 * @param {{ date?: boolean, time?: boolean }} [opts]  default: both
 * @returns {string}
 */
export function fmtTime(v, opts = {}) {
  if (_isEmpty(v)) return '—';
  const { date = true, time = true } = opts;

  let d;
  if (typeof v === 'number') {
    // assume Unix timestamp in seconds if < 1e12, milliseconds otherwise
    d = new Date(v < 1e12 ? v * 1000 : v);
  } else {
    d = new Date(v);
  }

  if (isNaN(d.getTime())) return '—';

  const parts = [];
  if (date) {
    parts.push(d.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit', year: 'numeric' }));
  }
  if (time) {
    parts.push(d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit', second: '2-digit' }));
  }
  return parts.join(' ');
}

/**
 * Shorten a long identifier (UUID) to a readable form.
 * @param {string|null} v
 * @param {number} [len] number of characters (default 8)
 * @returns {string}
 */
export function shortId(v, len = 8) {
  if (_isEmpty(v)) return '—';
  const s = String(v).replace(/-/g, '');
  return s.slice(0, len);
}
