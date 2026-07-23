/**
 * terminal.js — вью-модуль «Терминал» (вкладка 1/6): график цены с сигнальным слоем
 * (маркеры, уровни, тултип, пульс), стакан, светофор QCS, метрики CVD/OFI,
 * макро-полоса и лента событий с двусторонней синхронизацией лента↔маркеры.
 *
 * terminal.js — the "Terminal" view (tab 1/6). Blocks: (1) price chart
 * (lightweight-charts) — history + live updates via store.livePrices, plus the
 * Signal Canvas layer: markers (anomalies/exec/orders/intents/ai/consensus),
 * price-lines (VWAP/VPOC/VAH/VAL), consensus tint, tooltip, pulse overlay and
 * legend chips; (2) order book (.ob) fed from the dedicated store key
 * `orderbook` — ws.js routes the market_data:orderbook channel there rather
 * than into the feed, so the high-frequency @depth20@100ms stream does not
 * flood it; the view subscribes via _subscribeOrderBook(); (3) QCS traffic
 * light — api.getConsensus polled every 2 s (ws.js does not project consensus
 * into the store — REST polling only); (4) CVD/OFI metrics —
 * api.getMicrostructure, 2 s polling; (5) macro strip — store.macro[TICKER]
 * (ws system_state + pubsub macro_state); (6) event feed — last 50 items of
 * store.feed, colored by type, with two-way feed↔marker sync: clicking a
 * marker highlights the feed row, clicking a row re-centers the chart and
 * shows a pulse.
 *
 * ‎terminal.js — תצוגת "טרמינל" (לשונית 1/6): גרף מחיר עם שכבת סיגנלים
 * ‎(סמנים, רמות, tooltip, פעימה), ספר פקודות, רמזור QCS, מדדי CVD/OFI,
 * ‎פס מאקרו ולוח אירועים עם סנכרון דו-כיווני בין הלוח לסמנים שעל הגרף.
 */

import { store }             from '/src/core/store.js';
import { DEFAULT_TICKER } from '/src/config.js';
import { createPriceChart }  from '/src/ui/components/chart.js';
import { createTrafficLight } from '/src/ui/components/trafficLight.js';
import { dash, fmtPrice, fmtNum, fmtSignedPnl } from '/src/core/format.js';
import {
  getConsensus,
  getMicrostructure,
  getMacro,
  getPriceHistory,
} from '/src/core/api.js';

// ---------------------------------------------------------------------------
// Module-level state — reset in _cleanup()
// ---------------------------------------------------------------------------

/** Active store.subscribe unsubscribers — released in unmount() */
const _unsubs = [];

/** setInterval timers — cleared in unmount() */
const _timers = [];

/** lightweight-charts instance */
let _chart = null;

/** Traffic-light instance { el, update } */
let _trafficLight = null;

/** References to DOM nodes updated in real time */
let _dom = {};

// ---------------------------------------------------------------------------
// Signal Canvas — signal-layer state
// ---------------------------------------------------------------------------

/** Marker collection (lightweight-charts format), sorted by time on flush */
let _markerColl   = [];

/**
 * Signal registry: feedId → { marker, payload, type }.
 * Backs the tooltip, feed↔chart sync and layer toggling.
 */
let _signalReg    = new Map();

/** Cap on markers shown on the chart (performance) */
const _MARKER_CAP = 150;

/** Deferred-flush flag (rAF coalescing) */
let _markersDirty = false;

/** requestAnimationFrame id (cancelled in cleanup) */
let _rafId        = 0;

/** Timestamp of the last flush (200 ms throttle) */
let _lastFlushTs  = 0;

/** Last consensus direction value (for flip detection) */
let _lastConsensusDir = null;

/** Layer state (on/off) */
let _layers       = null;

/** Cache of resolved color tokens (populated on mount) */
let _colors       = null;

/** Tooltip DOM node (single instance, reused) */
let _tooltipEl    = null;

/** Pulse DOM node (single instance, reused) */
let _pulseEl      = null;

/** Set of already-processed feed entry ids (avoids duplicate markers) */
let _feedSeen     = new Set();

/**
 * Map<markerId, timerId> so each marker's "freshness" expires independently.
 * One timer per marker — a burst of events must not leave earlier markers
 * permanently enlarged, which a single shared timer would cause.
 */
const _freshTimers = new Map();

/** setTimeout id that hides _pulseEl (tracked so it can be cancelled) */
let _pulseTimer = 0;

/** Set of setTimeout ids for row highlighting (cleared on cleanup) */
const _highlightTimers = new Set();

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

/** Ticker used for requests */
const TICKER = DEFAULT_TICKER;

/** Polling interval for consensus / microstructure (ms) */
const POLL_MS = 2000;

/** Maximum order-book rows per side */
const OB_LEVELS = 10;

/** Maximum events shown in the feed */
const FEED_VISIBLE = 50;

/** Feed item type → feed__item CSS modifier */
const FEED_TYPE_MOD = {
  exec:    'feed__item--exec',
  order:   'feed__item--order',
  anomaly: 'feed__item--anomaly',
  ai:      'feed__item--ai',
  audit:   'feed__item--audit',
};

/** Feed item type labels for the tag pill */
const FEED_TYPE_LABEL = {
  exec:    'EXEC',
  order:   'ORDER',
  anomaly: 'ANOMALY',
  ai:      'AI',
  audit:   'AUDIT',
};

/** Feed tag pill type → CSS class */
const FEED_TYPE_PILL_MOD = {
  exec:    'pill--up',
  order:   'pill--solid-up',
  anomaly: 'pill--warn',
  ai:      'pill--info',
  audit:   '',
};

/**
 * Default layer configuration.
 * Markers: anomalies/exec/consensus on; orders/intents/ai off.
 * Levels: vwap/vpoc on; vah/val off.
 */
const _DEFAULT_LAYERS = {
  anomaly:   true,
  exec:      true,
  consensus: true,
  order:     false,
  intent:    false,
  ai:        false,
  vwap:      true,
  vpoc:      true,
  vah:       false,
  val:       false,
};

/** Price-line level configuration */
const _LEVEL_CONFIGS = [
  { key: 'vwap', id: 'lvl:vwap', title: 'VWAP', lineStyle: 0 /*Solid*/,  lineWidth: 2, axisLabel: true  },
  { key: 'vpoc', id: 'lvl:vpoc', title: 'VPOC', lineStyle: 2 /*Dashed*/, lineWidth: 2, axisLabel: true  },
  { key: 'vah',  id: 'lvl:vah',  title: 'VAH',  lineStyle: 1 /*Dotted*/, lineWidth: 1, axisLabel: false },
  { key: 'val',  id: 'lvl:val',  title: 'VAL',  lineStyle: 1 /*Dotted*/, lineWidth: 1, axisLabel: false },
];

/** Legend chip configuration */
const _CHIP_CONFIG = [
  { layer: 'anomaly',   label: 'Аномалии', glyph: 'arrow',  isMarker: true,  defaultOn: true  },
  { layer: 'exec',      label: 'Сделки',   glyph: 'circle', isMarker: true,  defaultOn: true  },
  { layer: 'consensus', label: 'QCS',      glyph: 'arrow',  isMarker: true,  defaultOn: true  },
  { layer: 'order',     label: 'Ордера',   glyph: 'square', isMarker: true,  defaultOn: false },
  { layer: 'intent',    label: 'Интенты',  glyph: 'square', isMarker: true,  defaultOn: false },
  { layer: 'ai',        label: 'AI',       glyph: 'circle', isMarker: true,  defaultOn: false },
  { layer: 'vwap',      label: 'VWAP',     glyph: 'line',   isMarker: false, defaultOn: true  },
  { layer: 'vpoc',      label: 'VPOC',     glyph: 'line',   isMarker: false, defaultOn: true  },
  { layer: 'vah',       label: 'VAH',      glyph: 'line',   isMarker: false, defaultOn: false },
  { layer: 'val',       label: 'VAL',      glyph: 'line',   isMarker: false, defaultOn: false },
];

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * Create a span.dash element for an orphan field or a null value.
 * @returns {HTMLElement}
 */
function _dashEl() {
  const s = document.createElement('span');
  s.className = 'dash';
  s.setAttribute('aria-label', 'нет данных');
  s.textContent = '—';
  return s;
}

/**
 * Set a node's textContent, or replace it with span.dash when the value is empty.
 * @param {HTMLElement} el
 * @param {string} text — result of format.dash() or format.fmtXxx()
 * @param {string} [signClass] — num--up|down|neutral (optional)
 */
function _setText(el, text, signClass) {
  if (text === '—') {
    el.textContent = '';
    el.classList.remove('num--up', 'num--down', 'num--neutral');
    el.appendChild(_dashEl());
  } else {
    el.textContent = text;
    if (signClass) {
      el.classList.remove('num--up', 'num--down', 'num--neutral');
      el.classList.add(signClass);
    }
  }
}

/**
 * Format a unix ms timestamp as HH:MM:SS.
 * @param {number} ts
 * @returns {string}
 */
function _hms(ts) {
  const d = new Date(ts);
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  return `${hh}:${mm}:${ss}`;
}

/**
 * Build a short feed event description from channel data.
 * Safe: strings only, rendered via textContent.
 * @param {string} channel
 * @param {*} data
 * @returns {string}
 */
function _feedMsg(channel, data) {
  if (!data) return channel;

  if (channel === 'trading:executions') {
    const side  = data.side  ?? '?';
    const qty   = dash(fmtNum(data.exec_qty, { decimals: 4 }));
    const price = dash(fmtPrice(data.exec_price));
    return `${side} ${qty} @ ${price}`;
  }

  if (channel === 'trading:orders') {
    const side = data.side ?? '?';
    const qty  = dash(fmtNum(data.target_qty, { decimals: 4 }));
    const st   = data.status ?? '';
    return `${side} ${qty} [${st}]`;
  }

  if (channel === 'trading:intents') {
    const dir = data.direction ?? data.side ?? '?';
    const qcs = data.qcs != null ? ` QCS=${fmtNum(data.qcs, { decimals: 2 })}` : '';
    return `Intent ${dir}${qcs}`;
  }

  if (channel === 'market_data:anomalies') {
    const t = data.anomaly_type ?? data.event_type ?? 'anomaly';
    const sc = data.score != null ? ` sc=${fmtNum(data.score, { decimals: 2 })}` : '';
    return `${t}${sc}`;
  }

  if (channel === 'ai_context:signals') {
    const dir = data.direction ?? data.signal ?? '?';
    const s   = data.sentiment ?? '';
    return s ? `${dir} / ${s}` : String(dir);
  }

  if (channel === 'telemetry:audit_log') {
    return data.message ?? data.tag ?? 'audit';
  }

  if (channel === 'market_data:funding') {
    const ticker = data.ticker ?? '';
    const rate   = data.funding_rate != null
      ? fmtNum(data.funding_rate, { decimals: 4 })
      : '?';
    return ticker ? `${ticker} funding ${rate}` : `funding ${rate}`;
  }

  if (channel === 'market_data:open_interest') {
    const ticker = data.ticker ?? '';
    const oi     = data.open_interest != null
      ? fmtNum(data.open_interest, { decimals: 2 })
      : (data.value != null ? fmtNum(data.value, { decimals: 2 }) : '?');
    return ticker ? `${ticker} OI ${oi}` : `OI ${oi}`;
  }

  // Fallback — first 60 chars of the JSON
  const raw = JSON.stringify(data);
  return raw.length > 60 ? raw.slice(0, 57) + '…' : raw;
}

// ---------------------------------------------------------------------------
// Signal Canvas — helpers
// ---------------------------------------------------------------------------

/**
 * Load layer state from localStorage, merged over the defaults.
 * try/catch guards against private mode / quota errors.
 * @returns {object}
 */
function _loadLayers() {
  try {
    const saved = JSON.parse(localStorage.getItem('fin.terminal.layers') || '{}');
    return { ..._DEFAULT_LAYERS, ...saved };
  } catch {
    return { ..._DEFAULT_LAYERS };
  }
}

/**
 * Persist the current layers to localStorage.
 */
function _saveLayers() {
  try {
    localStorage.setItem('fin.terminal.layers', JSON.stringify(_layers));
  } catch (_) {}
}

/**
 * Map BUY/SELL → marker position and color.
 * @param {string} d
 * @returns {{ position: string, arrow: string, color: string }|null}
 */
function _dirBuySell(d) {
  if (!_colors) return null;
  if (d === 'BUY')  return { position: 'belowBar', arrow: 'arrowUp',   color: _colors.up   };
  if (d === 'SELL') return { position: 'aboveBar', arrow: 'arrowDown', color: _colors.down };
  return null;
}

/**
 * Map LONG/SHORT/NEUTRAL → marker position and color.
 * BOTH/NONE/NEUTRAL return null → no marker is placed.
 * @param {string} d
 * @returns {{ position: string, arrow: string, color: string }|null}
 */
function _dirLongShort(d) {
  if (!_colors) return null;
  if (d === 'LONG')  return { position: 'belowBar', arrow: 'arrowUp',   color: _colors.up   };
  if (d === 'SHORT') return { position: 'aboveBar', arrow: 'arrowDown', color: _colors.down };
  return null;
}

/**
 * Convert a date/time string to unix seconds.
 * On NaN returns the fallback (_chart.lastTime() or 0).
 * @param {string|number|null} ts — ISO string or ms timestamp
 * @returns {number}
 */
function _tsToSec(ts) {
  if (!ts) return _chart ? (_chart.lastTime() ?? 0) : 0;
  const ms = typeof ts === 'number' ? ts : Date.parse(ts);
  if (isNaN(ms) || ms <= 0) return _chart ? (_chart.lastTime() ?? 0) : 0;
  return Math.floor(ms / 1000);
}

/**
 * Extract feedId from a markerId ('prefix:feedId' format).
 * Consensus markers use ids like 'qcs:...' — they are keyed in the registry
 * by the full markerId, not by a feedId, so a fast path returns the whole id
 * instead of splitting at the first colon.
 * @param {string} markerId
 * @returns {string}
 */
function _feedIdFromMarkerId(markerId) {
  if (!markerId) return '';
  // Consensus markers ('qcs:...'): the whole id is the registry key
  if (typeof markerId === 'string' && markerId.startsWith('qcs:')) return markerId;
  // Regular markers: id = 'anom:feedId', 'exec:feedId', ...
  // feedId is the part after the first colon
  const idx = markerId.indexOf(':');
  if (idx < 0) return markerId;
  return markerId.slice(idx + 1);
}

/**
 * Build a marker object from a feed item.
 * Returns { markerId, marker, payload, type } or null when no marker is needed.
 * @param {object} item — store.feed entry
 * @returns {{ markerId: string, marker: object, payload: object, type: string }|null}
 */
function _buildMarker(item) {
  if (!item || !item.data) return null;
  const data    = item.data;
  const channel = item.channel ?? '';
  const lastT   = _chart ? (_chart.lastTime() ?? Math.floor(Date.now() / 1000)) : Math.floor(Date.now() / 1000);

  // -------------------------------------------------------------------------
  // Anomalies: market_data:anomalies
  // -------------------------------------------------------------------------
  if (channel === 'market_data:anomalies') {
    const dir = data.details?.direction ?? data.direction ?? null;
    const m   = _dirBuySell(dir);
    if (!m) return null; // no direction → no marker

    const t = _tsToSec(data.timestamp) || lastT;
    // Clamp to 20 chars (canvas fillText does not truncate long strings)
    const anomType = String(data.anomaly_type ?? data.event_type ?? 'anomaly').slice(0, 20);
    const score    = data.score != null ? fmtNum(data.score, { decimals: 2 }) : '';
    const text     = score ? `${anomType} ${score}` : anomType;
    const markerId = `anom:${item.id}`;

    return {
      markerId,
      marker: {
        time:     t,
        position: m.position,
        shape:    m.arrow,
        color:    m.color,
        size:     1,
        id:       markerId,
        text,
      },
      payload: {
        kind:  'anomaly',
        time:  t,
        dir,
        price: parseFloat(data.details?.trigger_price) || null,
        score: data.score,
        text,
      },
      type: 'anomaly',
    };
  }

  // -------------------------------------------------------------------------
  // Executions: trading:executions
  // -------------------------------------------------------------------------
  if (channel === 'trading:executions') {
    const dir = data.side ?? null;
    const m   = _dirBuySell(dir);
    if (!m) return null;

    const t    = Math.floor(item.ts / 1000) || lastT;
    const qty  = fmtNum(data.exec_qty, { decimals: 4 });
    const text = `FILL ${dir} ${qty}`;
    const markerId = `exec:${item.id}`;

    return {
      markerId,
      marker: {
        time:     t,
        position: m.position,
        shape:    'circle',
        color:    m.color,
        size:     1.3,
        id:       markerId,
        text,
      },
      payload: {
        kind:  'exec',
        time:  t,
        dir,
        price: parseFloat(data.exec_price) || null,
        qty:   data.exec_qty,
        text,
      },
      type: 'exec',
    };
  }

  // -------------------------------------------------------------------------
  // Orders: trading:orders (discriminated by channel, NOT by type!)
  // -------------------------------------------------------------------------
  if (channel === 'trading:orders') {
    const dir = data.side ?? null;
    // Without a side the marker is meaningless
    if (dir !== 'BUY' && dir !== 'SELL') return null;
    const pos = dir === 'BUY' ? 'belowBar' : 'aboveBar';
    const t   = _tsToSec(data.created_at) || Math.floor(item.ts / 1000) || lastT;
    const oType  = data.order_type ?? 'ORDER';
    const status = data.status ?? '';
    const text   = `${oType} ${dir ?? ''} ${status}`.trim();
    const markerId = `order:${item.id}`;

    return {
      markerId,
      marker: {
        time:     t,
        position: pos,
        shape:    'square',
        color:    _colors ? _colors.accent : '#38bdf8',
        size:     1,
        id:       markerId,
        text,
      },
      payload: {
        kind:   'order',
        time:   t,
        dir,
        price:  parseFloat(data.limit_price ?? data.stop_price) || null,
        status: data.status,
        text,
      },
      type: 'order',
    };
  }

  // -------------------------------------------------------------------------
  // Intents: trading:intents — both map to type='order' in ws.js, so
  // discriminate by CHANNEL!
  // -------------------------------------------------------------------------
  if (channel === 'trading:intents') {
    // Intents carry data.action (not side/direction)
    const action = data.action ?? data.direction ?? null;
    // Without a direction the marker is meaningless
    if (action !== 'BUY' && action !== 'SELL' && action !== 'LONG' && action !== 'SHORT') return null;
    const pos    = (action === 'BUY' || action === 'LONG') ? 'belowBar' : 'aboveBar';
    const t      = _tsToSec(data.created_at) || Math.floor(item.ts / 1000) || lastT;
    const qcs    = data.qcs_score ?? data.qcs;
    const qcsStr = qcs != null ? fmtNum(qcs, { decimals: 2 }) : '';
    const text   = qcsStr ? `INTENT ${action} qcs=${qcsStr}` : `INTENT ${action ?? '?'}`;
    const markerId = `intent:${item.id}`;

    return {
      markerId,
      marker: {
        time:     t,
        position: pos,
        shape:    'square',
        color:    _colors ? _colors.warn : '#fbbf24',
        size:     1,
        id:       markerId,
        text,
      },
      payload: {
        kind:  'intent',
        time:  t,
        dir:   action,
        price: parseFloat(data.trigger_price) || null,
        qcs,
        text,
      },
      type: 'intent',
    };
  }

  // -------------------------------------------------------------------------
  // AI signals: ai_context:signals
  // -------------------------------------------------------------------------
  if (channel === 'ai_context:signals') {
    const dir = data.allowed_direction ?? data.direction ?? null;
    const m   = _dirLongShort(dir); // BOTH/NONE/NEUTRAL → null, no marker
    if (!m) return null;

    const t      = Math.floor(item.ts / 1000) || lastT;
    const fscore = data.fundamental_score != null ? fmtNum(data.fundamental_score, { decimals: 2 }) : '';
    const text   = fscore ? `AI ${dir} ${fscore}` : `AI ${dir}`;
    const markerId = `ai:${item.id}`;

    return {
      markerId,
      marker: {
        time:     t,
        position: m.position,
        shape:    'circle',
        color:    m.color,
        size:     1,
        id:       markerId,
        text,
      },
      payload: {
        kind:     'ai',
        time:     t,
        dir,
        score:    data.fundamental_score,
        headline: data.headline ?? null,
        text,
      },
      type: 'ai',
    };
  }

  return null;
}

/**
 * Add a marker to the collection and mark it fresh.
 * The _signalReg write is done by the caller (_projectFeed) exactly ONCE,
 * before this call, so the registry entry and the _markerColl push are never
 * duplicated.
 * @param {{ markerId, marker, payload, type }} built
 */
function _addMarker(built) {
  _markerColl.push(built.marker);
  _markFresh(built.markerId, built.marker);
}

/**
 * Trim markers above the cap (oldest by time are removed).
 * Removes matching entries from _signalReg in lockstep.
 */
function _enforceCap() {
  if (_markerColl.length <= _MARKER_CAP) return;

  // Sort to locate the oldest markers
  _markerColl.sort((a, b) => a.time - b.time);
  const toRemove = _markerColl.splice(0, _markerColl.length - _MARKER_CAP);

  // Drop registry entries whose marker.id matches
  const removeIds = new Set(toRemove.map(m => m.id).filter(Boolean));
  for (const [feedId, reg] of _signalReg.entries()) {
    if (reg.marker && removeIds.has(reg.marker.id)) {
      _signalReg.delete(feedId);
    }
  }
}

/**
 * Mark a marker as "fresh": temporarily grow size by 0.6, revert after 1.2 s.
 * Each marker keeps its own timer in _freshTimers (Map), so a burst of events
 * cannot leave markers 1..N-1 permanently enlarged by overwriting a single
 * shared timer.
 * @param {string} markerId
 * @param {object} marker — reference to the object inside _markerColl
 */
function _markFresh(markerId, marker) {
  if (!marker) return;
  const origSize = marker.size ?? 1;
  marker.size = origSize + 0.6;
  // Cancel the previous timer for THIS marker only
  const prev = _freshTimers.get(markerId);
  if (prev) clearTimeout(prev);
  const tid = setTimeout(() => {
    _freshTimers.delete(markerId);
    // Restore the original size
    marker.size = origSize;
    _scheduleFlush();
  }, 1200);
  _freshTimers.set(markerId, tid);
}

/**
 * Schedule a marker flush via rAF with a 200 ms throttle.
 * Coalescing: multiple calls within a frame produce a single setMarkers.
 */
function _scheduleFlush() {
  _markersDirty = true;
  if (_rafId) return;

  function _flushFrame() {
    _rafId = 0;
    if (!_markersDirty || !_chart) return;
    const now = performance.now();
    if (now - _lastFlushTs < 200) {
      // Reschedule
      _rafId = requestAnimationFrame(_flushFrame);
      return;
    }
    _markersDirty = false;
    _lastFlushTs  = now;
    _markerColl.sort((a, b) => a.time - b.time);
    _chart.setMarkers(_markerColl);
    _updateChipCounts();
  }

  _rafId = requestAnimationFrame(_flushFrame);
}

/**
 * Rebuild the marker collection from the registry honoring current layers.
 * Called on layer toggle.
 */
function _rebuildFromReg() {
  _markerColl = [];
  for (const reg of _signalReg.values()) {
    if (_layers && _layers[reg.type]) {
      _markerColl.push(reg.marker);
    }
  }
  _scheduleFlush();
}

/**
 * Project the feed array onto the marker layer.
 * Iterates from the end backwards (oldest → newest, so Set.has() works
 * correctly).
 * @param {Array} feedItems
 */
function _projectFeed(feedItems) {
  if (!Array.isArray(feedItems) || !_chart || !_layers || !_colors) return;

  // Walk from the tail (oldest entries) to the head (newest)
  for (let i = feedItems.length - 1; i >= 0; i--) {
    const item = feedItems[i];
    if (!item || !item.id) continue;
    if (_feedSeen.has(item.id)) continue;
    _feedSeen.add(item.id);

    const built = _buildMarker(item);
    if (!built) continue;

    // The single registry write (keyed by item.id — the feedId).
    // Always stored, so the tooltip works when the layer is enabled later.
    _signalReg.set(item.id, {
      marker:  built.marker,
      payload: built.payload,
      type:    built.type,
    });

    // Push into the collection (push + markFresh) only when the layer is on
    if (_layers[built.type]) {
      _addMarker(built);
    }
  }

  _enforceCap();
  _scheduleFlush();
}

/**
 * Refresh chip__count counters for marker layers.
 */
function _updateChipCounts() {
  if (!_dom.legendEl) return;
  // Count by type across _signalReg
  const counts = {};
  for (const reg of _signalReg.values()) {
    counts[reg.type] = (counts[reg.type] ?? 0) + 1;
  }
  const chips = _dom.legendEl.querySelectorAll('.chip[data-layer]');
  for (const chip of chips) {
    const layer = chip.dataset.layer;
    const countEl = chip.querySelector('.chip__count');
    if (!countEl) continue;
    const isMarkerLayer = _CHIP_CONFIG.find(c => c.layer === layer)?.isMarker;
    if (isMarkerLayer) {
      countEl.textContent = counts[layer] ?? 0;
    }
  }
}

// ---------------------------------------------------------------------------
// Signal Canvas: apply levels from macro data
// ---------------------------------------------------------------------------

/**
 * Update VWAP/VPOC/VAH/VAL price-lines from macro data.
 * @param {object|null} macroData
 */
function _applyLevels(macroData) {
  if (!_chart || !_layers || !_colors) return;

  for (const L of _LEVEL_CONFIGS) {
    const enabled = _layers[L.key];
    const raw     = macroData ? macroData[L.key] : null;
    const price   = raw != null ? parseFloat(raw) : NaN;

    if (!enabled || !isFinite(price)) {
      _chart.removePriceLine(L.id);
      continue;
    }

    // Color per level key
    let color = _colors.neutral;
    if (L.key === 'vwap') color = _colors.accent;
    if (L.key === 'vpoc') color = _colors.warn;

    _chart.upsertPriceLine(L.id, {
      price,
      color,
      lineWidth:        L.lineWidth,
      lineStyle:        L.lineStyle,
      title:            L.title,
      axisLabelVisible: L.axisLabel,
    });
  }
}

// ---------------------------------------------------------------------------
// Signal Canvas: consensus tint indicator
// ---------------------------------------------------------------------------

/**
 * Set the tint CSS class on .chart-host according to direction.
 * @param {string} dir — LONG|SHORT|NEUTRAL
 */
function _setConsensusTint(dir) {
  const host = _dom.chartHost;
  if (!host) return;
  host.classList.remove('chart-host--long', 'chart-host--short', 'chart-host--neutral');
  if (dir === 'LONG')  host.classList.add('chart-host--long');
  else if (dir === 'SHORT') host.classList.add('chart-host--short');
  else host.classList.add('chart-host--neutral');
}

// ---------------------------------------------------------------------------
// Signal Canvas: tooltip
// ---------------------------------------------------------------------------

/**
 * Hide the tooltip.
 */
function _hideTooltip() {
  if (_tooltipEl) _tooltipEl.hidden = true;
}

/**
 * Show the tooltip at (x, y) with data from the payload.
 * All values go through textContent (XSS protection).
 * @param {object} payload
 * @param {number} x — pixels within .chart-host
 * @param {number} y — pixels within .chart-host
 */
function _renderTooltip(payload, x, y) {
  if (!_tooltipEl || !_dom.chartHost) return;

  // Data rows per payload kind
  const rows = [];

  rows.push({ label: 'Время', val: _hms(payload.time * 1000), cls: '' });

  if (payload.dir) {
    const isBuySell = payload.dir === 'BUY' || payload.dir === 'SELL';
    const isLong    = payload.dir === 'LONG' || payload.dir === 'BUY';
    rows.push({
      label: 'Направление',
      val:   payload.dir,
      cls:   isLong ? 'signal-tooltip__val--up' : 'signal-tooltip__val--down',
    });
  }

  if (payload.price != null && isFinite(payload.price)) {
    rows.push({ label: 'Цена', val: fmtPrice(payload.price), cls: '' });
  }

  if (payload.score != null) {
    rows.push({ label: 'Score', val: fmtNum(payload.score, { decimals: 3 }), cls: '' });
  }

  if (payload.qcs != null) {
    rows.push({ label: 'QCS', val: fmtNum(payload.qcs, { decimals: 3 }), cls: '' });
  }

  if (payload.qty != null) {
    rows.push({ label: 'Qty', val: fmtNum(payload.qty, { decimals: 4 }), cls: '' });
  }

  if (payload.status) {
    rows.push({ label: 'Status', val: payload.status, cls: '' });
  }

  if (payload.headline) {
    rows.push({ label: 'Headline', val: String(payload.headline).slice(0, 60), cls: '' });
  }

  // Rebuild the tooltip DOM
  _tooltipEl.textContent = '';

  const kindEl = document.createElement('div');
  kindEl.className = `signal-tooltip__kind signal-tooltip__kind--${payload.kind}`;
  kindEl.textContent = (payload.kind ?? '').toUpperCase();
  _tooltipEl.appendChild(kindEl);

  for (const row of rows) {
    const rowEl = document.createElement('div');
    rowEl.className = 'signal-tooltip__row';

    const lblEl = document.createElement('span');
    lblEl.className = 'signal-tooltip__label';
    lblEl.textContent = row.label;

    const valEl = document.createElement('span');
    valEl.className = 'signal-tooltip__val' + (row.cls ? ` ${row.cls}` : '');
    valEl.textContent = row.val;

    rowEl.appendChild(lblEl);
    rowEl.appendChild(valEl);
    _tooltipEl.appendChild(rowEl);
  }

  // Position clamped to the host bounds
  const hostW = _dom.chartHost.clientWidth;
  const hostH = _dom.chartHost.clientHeight;
  const ttW   = 240;
  const ttH   = 20 + rows.length * 18;

  const left = Math.min(Math.max(4, x + 12), hostW - ttW - 4);
  const top  = Math.min(Math.max(4, y - ttH / 2), hostH - ttH - 4);

  _tooltipEl.style.left = `${left}px`;
  _tooltipEl.style.top  = `${top}px`;
  _tooltipEl.hidden = false;
}

// ---------------------------------------------------------------------------
// Signal Canvas: pulse DOM overlay
// ---------------------------------------------------------------------------

/**
 * Show a pulse ring at (time, price) on the chart.
 * Skipped when the coordinates fall outside the visible range.
 * @param {number} timeSec — unix seconds
 * @param {number|null} price
 */
function _pulseAt(timeSec, price) {
  if (!_pulseEl || !_dom.chartHost || !_chart) return;
  if (!timeSec) return;

  const x = _chart.timeToX(timeSec);
  // No price — try priceToY, else fall back to mid-chart
  let y = (price != null && isFinite(price)) ? _chart.priceToY(price) : null;
  if (y == null) y = _dom.chartHost.clientHeight / 2;
  if (x == null) return; // outside the visible range — skip

  // Reset the animation (class re-application)
  _pulseEl.style.left = `${x}px`;
  _pulseEl.style.top  = `${y}px`;
  _pulseEl.style.display = 'block';
  // Restart the animation
  _pulseEl.classList.remove('signal-pulse');
  // eslint-disable-next-line no-unused-expressions — force reflow
  void _pulseEl.offsetWidth;
  _pulseEl.classList.add('signal-pulse');

  // Track the hide timer so a repeat call within < 600 ms cancels it,
  // and _cleanup() can clear it
  if (_pulseTimer) clearTimeout(_pulseTimer);
  const rm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  _pulseTimer = setTimeout(() => {
    _pulseTimer = 0;
    if (_pulseEl) _pulseEl.style.display = 'none';
  }, rm ? 600 : 1200);
}

// ---------------------------------------------------------------------------
// Signal Canvas: feed↔marker sync
// ---------------------------------------------------------------------------

/**
 * Highlight a feed row by feedId for 2.5 s.
 * Consensus markers (qcs:...) have no feed row — the lookup is skipped.
 * The matched row is scrolled into view via scrollIntoView.
 * @param {string} feedId
 */
function _highlightFeedRow(feedId) {
  if (!_dom.feedEl || !feedId) return;
  // qcs markers have no feed row — only the chart marker gets highlighted
  if (typeof feedId === 'string' && feedId.startsWith('qcs:')) return;
  const li = _dom.feedEl.querySelector(`[data-id="${CSS.escape(feedId)}"]`);
  if (!li) return;

  li.classList.add('feed__item--active');
  // Scroll to the row
  li.scrollIntoView({
    behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth',
    block: 'nearest',
  });
  const tid = setTimeout(() => {
    li.classList.remove('feed__item--active');
    _highlightTimers.delete(tid);
  }, 2500);
  _highlightTimers.add(tid);
}

/**
 * Jump to a signal: center the chart + show a pulse + highlight the feed row.
 * @param {string} feedId
 */
function _focusSignal(feedId) {
  const reg = _signalReg.get(feedId);
  if (reg) {
    _chart.centerTime(reg.marker.time);
    _pulseAt(reg.marker.time, reg.payload.price);
  }
  // Even if the marker was evicted by the cap — still highlight the row
  // (graceful degradation)
  _highlightFeedRow(feedId);
}

// ---------------------------------------------------------------------------
// Signal Canvas: legend chips
// ---------------------------------------------------------------------------

/**
 * Build and mount the legend chips into the chart panel header.
 * @param {HTMLElement} headEl — .panel__head
 */
function _mountLegend(headEl) {
  const legendEl = document.createElement('div');
  legendEl.className = 'signal-legend';
  legendEl.setAttribute('role', 'group');
  legendEl.setAttribute('aria-label', 'Слои сигналов на графике');

  for (const cfg of _CHIP_CONFIG) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'chip';
    btn.setAttribute('role', 'switch');
    btn.dataset.layer = cfg.layer;

    const isOn = _layers ? _layers[cfg.layer] : cfg.defaultOn;
    btn.setAttribute('aria-checked', isOn ? 'true' : 'false');

    // Glyph
    const glyphEl = document.createElement('i');
    glyphEl.className = `chip__glyph chip__glyph--${cfg.glyph}`;
    glyphEl.setAttribute('aria-hidden', 'true');

    // Label
    const labelNode = document.createTextNode(cfg.label);

    btn.appendChild(glyphEl);
    btn.appendChild(labelNode);

    // Counter for marker layers only
    if (cfg.isMarker) {
      const countEl = document.createElement('span');
      countEl.className = 'chip__count';
      countEl.textContent = '0';
      btn.appendChild(countEl);
    }

    legendEl.appendChild(btn);
  }

  headEl.appendChild(legendEl);
  _dom.legendEl = legendEl;

  // Click handler (delegated)
  function _onChipClick(e) {
    const btn = e.target.closest('.chip[data-layer]');
    if (!btn || !legendEl.contains(btn)) return;
    _toggleLayer(btn.dataset.layer, btn);
  }

  function _onChipKey(e) {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      _onChipClick(e);
    }
  }

  legendEl.addEventListener('click', _onChipClick);
  legendEl.addEventListener('keydown', _onChipKey);
  _unsubs.push(() => {
    legendEl.removeEventListener('click', _onChipClick);
    legendEl.removeEventListener('keydown', _onChipKey);
  });
}

/**
 * Toggle a layer (marker or level).
 * @param {string} key
 * @param {HTMLElement} btn
 */
function _toggleLayer(key, btn) {
  if (!_layers) return;
  _layers[key] = !_layers[key];
  _saveLayers();

  // Update the chip's aria-checked
  btn.setAttribute('aria-checked', _layers[key] ? 'true' : 'false');

  const cfg = _CHIP_CONFIG.find(c => c.layer === key);
  if (!cfg) return;

  if (cfg.isMarker) {
    // Marker layer — rebuild the collection from the registry
    _rebuildFromReg();
  } else {
    // Level (price-line) — apply/remove
    const macro = store.get('macro');
    _applyLevels(macro ? macro[TICKER] : null);
  }
}

// ---------------------------------------------------------------------------
// 1. Price chart + Signal Canvas
// ---------------------------------------------------------------------------

/**
 * Mount the chart block into the panel.
 * @param {HTMLElement} wrap — .panel__body
 * @param {HTMLElement} headEl — .panel__head (for the legend chips)
 */
function _mountChart(wrap, headEl) {
  const host = document.createElement('div');
  host.className = 'chart-host chart-host--neutral';
  host.style.minHeight = '280px';
  // Tooltip and pulse are position:absolute children of .chart-host;
  // enforce position:relative so param.point.x/y positioning is correct
  host.style.position = 'relative';
  wrap.appendChild(host);
  _dom.chartHost = host;

  _chart = createPriceChart(host, { type: 'area' });

  // Resolve colors once via the chart wrapper (no duplicated getComputedStyle)
  _colors = {
    up:      _chart.resolveColor('--up',      '#10b981'),
    down:    _chart.resolveColor('--down',     '#ef4444'),
    accent:  _chart.resolveColor('--accent',   '#38bdf8'),
    warn:    _chart.resolveColor('--warning',  '#fbbf24'),
    info:    _chart.resolveColor('--info',     '#818cf8'),
    neutral: _chart.resolveColor('--neutral',  '#64748b'),
    onUp:    _chart.resolveColor('--text-on-up', '#04130d'),
  };

  // Initialize layers from localStorage
  _layers = _loadLayers();

  // Legend chips in the panel header
  if (headEl) {
    _mountLegend(headEl);
  }

  // Tooltip (single DOM node, reused)
  _tooltipEl = document.createElement('div');
  _tooltipEl.className = 'signal-tooltip';
  _tooltipEl.hidden = true;
  host.appendChild(_tooltipEl);

  // Pulse (single DOM node)
  _pulseEl = document.createElement('div');
  _pulseEl.className = 'signal-pulse';
  _pulseEl.style.display = 'none';
  _pulseEl.setAttribute('aria-hidden', 'true');
  host.appendChild(_pulseEl);

  // Load history
  getPriceHistory(TICKER)
    .then(points => {
      if (Array.isArray(points) && points.length > 0) {
        _chart.setData(points);
        // IMPORTANT: markers do not survive setData — re-flush after loading
        _scheduleFlush();
      }
    })
    .catch(err => {
      console.warn('[terminal] getPriceHistory ошибка:', err.message);
    });

  // Live updates from store.livePrices
  const unsubPrice = store.subscribe('livePrices', (prices) => {
    const priceStr = prices && prices[TICKER];
    if (!priceStr) return;
    const value = Number(priceStr);
    if (isNaN(value)) return;
    const nowSec = Math.floor(Date.now() / 1000);
    _chart.update({ time: nowSec, value });
  });
  _unsubs.push(unsubPrice);

  // Feed subscription → marker projection
  const unsubFeed = store.subscribe('feed', (feedItems) => {
    _projectFeed(feedItems);
  });
  _unsubs.push(unsubFeed);

  // Initial projection of the current feed (before the first WS event)
  _projectFeed(store.get('feed'));

  // Macro subscription → VWAP/VPOC/VAH/VAL price-lines
  const unsubMacro = store.subscribe('macro', (macroMap) => {
    if (macroMap && macroMap[TICKER]) {
      _applyLevels(macroMap[TICKER]);
    }
  });
  _unsubs.push(unsubMacro);

  // Initial level application from the current macro state
  const macro0 = store.get('macro');
  if (macro0 && macro0[TICKER]) {
    _applyLevels(macro0[TICKER]);
  }

  // Tooltip on hover (crosshair)
  const unsubHover = _chart.subscribeHover((param) => {
    if (!param.point || param.time == null) { _hideTooltip(); return; }
    const id = param.hoveredObjectId; // v4 API: hoveredObjectId, NOT hoveredMarkerId
    if (!id) { _hideTooltip(); return; }

    // markerId → feedId
    const feedId = _feedIdFromMarkerId(String(id));
    const reg    = _signalReg.get(feedId) ?? _signalReg.get(String(id));
    if (!reg) { _hideTooltip(); return; }
    _renderTooltip(reg.payload, param.point.x, param.point.y);
  });
  _unsubs.push(unsubHover);

  // Marker click → highlight the feed row
  const unsubClick = _chart.subscribeClick((param) => {
    if (!param.hoveredObjectId) return;
    const feedId = _feedIdFromMarkerId(String(param.hoveredObjectId));
    _highlightFeedRow(feedId);
    // If the feedId itself was not found — try the full markerId as the key
    if (!_signalReg.has(feedId)) {
      _highlightFeedRow(String(param.hoveredObjectId));
    }
  });
  _unsubs.push(unsubClick);
}

// ---------------------------------------------------------------------------
// 2. Order book (.ob)
// ---------------------------------------------------------------------------

/**
 * Create the order-book DOM structure.
 * @returns {{ el: HTMLElement, render: function(bids, asks): void }}
 */
function _createOrderBook() {
  const root = document.createElement('div');
  root.className = 'ob';
  root.setAttribute('aria-label', 'Стакан ордеров');

  // Asks (sells — on top, rendered bottom-up)
  const asksEl = document.createElement('div');
  asksEl.className = 'ob__side ob__side--asks';

  // Middle spread bar
  const spreadEl = document.createElement('div');
  spreadEl.className = 'ob__spread';

  const spreadPrice = document.createElement('span');
  spreadPrice.className = 'num';
  spreadPrice.textContent = '—';

  const spreadPct = document.createElement('span');
  spreadPct.className = 't-muted num';
  spreadPct.textContent = '';

  spreadEl.appendChild(spreadPrice);
  spreadEl.appendChild(spreadPct);

  // Bids (buys — at the bottom)
  const bidsEl = document.createElement('div');
  bidsEl.className = 'ob__side ob__side--bids';

  // Empty state
  const emptyEl = document.createElement('div');
  emptyEl.className = 'ob__empty t-muted';
  emptyEl.textContent = 'Ожидание стакана…';
  root.appendChild(emptyEl);

  root.appendChild(asksEl);
  root.appendChild(spreadEl);
  root.appendChild(bidsEl);

  let _hasData = false;

  /**
   * Render one side's levels.
   * @param {Array<{price: string, quantity: string}>} levels
   * @param {boolean} isAsk
   * @param {number} maxVol — maximum volume used to normalize depth bars
   * @returns {DocumentFragment}
   */
  function _renderLevels(levels, isAsk, maxVol) {
    const frag = document.createDocumentFragment();
    for (const lvl of levels) {
      const row = document.createElement('div');
      row.className = 'ob__row';

      const depthPct = maxVol > 0
        ? Math.min(100, (Number(lvl.quantity) / maxVol) * 100)
        : 0;

      const depth = document.createElement('i');
      depth.className = 'ob__depth';
      depth.style.width = `${depthPct.toFixed(1)}%`;

      const price = document.createElement('span');
      price.className = 'ob__price';
      price.textContent = fmtPrice(lvl.price);

      const qty = document.createElement('span');
      qty.className = 'ob__qty';
      qty.textContent = fmtNum(lvl.quantity, { decimals: 4 });

      row.appendChild(depth);
      row.appendChild(price);
      row.appendChild(qty);
      frag.appendChild(row);
    }
    return frag;
  }

  /**
   * Update the order book from an orderbook event.
   * @param {Array} bids — [{price, quantity}], best bid first
   * @param {Array} asks — [{price, quantity}], best ask first
   */
  function render(bids, asks) {
    if (!Array.isArray(bids) || !Array.isArray(asks)) return;

    if (!_hasData) {
      emptyEl.remove();
      _hasData = true;
    }

    // Take up to OB_LEVELS levels
    const topBids = bids.slice(0, OB_LEVELS);
    const topAsks = asks.slice(0, OB_LEVELS);

    // Maximum volume across both sides for normalization
    const allVols = [...topBids, ...topAsks].map(l => Number(l.quantity)).filter(n => !isNaN(n));
    const maxVol  = allVols.length > 0 ? Math.max(...allVols) : 1;

    // Asks are shown above the spread (higher prices on top, best ask at the
    // bottom near the spread), so sort the asks block by descending price
    const sortedAsks = [...topAsks].sort((a, b) => Number(b.price) - Number(a.price));

    asksEl.textContent = '';
    asksEl.appendChild(_renderLevels(sortedAsks, true, maxVol));

    bidsEl.textContent = '';
    bidsEl.appendChild(_renderLevels(topBids, false, maxVol));

    // Spread
    const bestBid = topBids.length > 0 ? Number(topBids[0].price) : null;
    const bestAsk = topAsks.length > 0 ? Number(topAsks[0].price) : null;

    if (bestBid !== null && bestAsk !== null && !isNaN(bestBid) && !isNaN(bestAsk)) {
      const mid    = (bestBid + bestAsk) / 2;
      const spread = bestAsk - bestBid;
      const pct    = mid > 0 ? (spread / mid) * 100 : 0;
      spreadPrice.textContent = fmtPrice(mid);
      spreadPct.textContent   = `${fmtNum(pct, { decimals: 3 })}%`;
    } else {
      spreadPrice.textContent = '—';
      spreadPct.textContent   = '';
    }
  }

  return { el: root, render };
}

// ---------------------------------------------------------------------------
// 3. Consensus traffic light
// ---------------------------------------------------------------------------

/**
 * Mount the traffic light, make the first request and start polling.
 * @param {HTMLElement} container — where to append .consensus
 */
function _mountConsensus(container) {
  // Initial state — neutral
  const tl = createTrafficLight({
    direction: 'NEUTRAL',
    qcs: '0',
    scores: { s_micro: null, s_vol: null, s_deriv: null, s_ai: null },
  });
  _trafficLight = tl;
  container.appendChild(tl.el);

  /**
   * Apply consensus data to the traffic light and detect flips for the marker.
   * @param {object|null} data
   */
  function _apply(data) {
    if (!data) return;
    _trafficLight.update({
      direction: data.direction ?? 'NEUTRAL',
      qcs:       data.qcs ?? '0',
      scores: {
        s_micro: data.s_micro ?? null,
        s_vol:   data.s_vol   ?? null,
        s_deriv: data.s_deriv ?? null,
        s_ai:    data.s_ai   ?? null,
      },
    });

    // Tint indicator (DOM class on .chart-host)
    const dir = data.direction ?? 'NEUTRAL';
    _setConsensusTint(dir);

    // Consensus flip detection → marker on the chart
    if (
      dir !== _lastConsensusDir &&
      (dir === 'LONG' || dir === 'SHORT') &&
      _chart && _layers && _colors
    ) {
      const m = _dirLongShort(dir);
      if (m && _layers.consensus) {
        const t = _chart.lastTime();
        if (t != null) {
          const markerId = `qcs:${data.updated_at ?? Date.now()}`;
          const qcsVal   = data.qcs ?? 0;
          const qcsStr   = fmtNum(qcsVal, { decimals: 2 });
          const text     = `QCS→${dir} ${qcsStr}`;
          const marker   = {
            time:     t,
            position: m.position,
            shape:    m.arrow,
            color:    m.color,
            size:     1.6,
            id:       markerId,
            text,
          };

          _markerColl.push(marker);
          _signalReg.set(markerId, {
            marker,
            payload: { kind: 'consensus', dir, qcs: qcsVal, time: t },
            type: 'consensus',
          });

          _enforceCap();
          _scheduleFlush();
          _markFresh(markerId, marker);
        }
      }
    }

    _lastConsensusDir = dir;
  }

  // First request
  getConsensus(TICKER).then(_apply).catch(err => {
    console.warn('[terminal] getConsensus ошибка:', err.message);
  });

  // Polling
  const tid = setInterval(() => {
    getConsensus(TICKER).then(_apply).catch(() => {});
  }, POLL_MS);
  _timers.push(tid);
}

// ---------------------------------------------------------------------------
// 4. CVD / OFI (microstructure metrics)
// ---------------------------------------------------------------------------

/**
 * Mount CVD/OFI metrics into the strip and start polling.
 * @param {HTMLElement} strip — .metric-strip DOM node
 */
function _mountMicroMetrics(strip) {
  // CVD
  const cvdMetric = _createMetric('CVD');
  // OFI
  const ofiMetric = _createMetric('OFI');
  // wall_score has no upstream source — always rendered as a dash
  const wallMetric = _createMetric('Wall score');
  const wallValEl  = wallMetric.valEl;
  wallValEl.textContent = '';
  wallValEl.appendChild(_dashEl());

  strip.appendChild(cvdMetric.el);
  strip.appendChild(ofiMetric.el);
  strip.appendChild(wallMetric.el);

  _dom.cvdVal  = cvdMetric.valEl;
  _dom.ofiVal  = ofiMetric.valEl;

  function _applyMicro(data) {
    if (!data) return;
    const cvdResult  = fmtSignedPnl(data.cvd);
    const ofiResult  = fmtSignedPnl(data.ofi_accumulated);
    _setText(_dom.cvdVal, cvdResult.text, cvdResult.className);
    _setText(_dom.ofiVal, ofiResult.text, ofiResult.className);
  }

  // First request
  getMicrostructure(TICKER).then(_applyMicro).catch(err => {
    console.warn('[terminal] getMicrostructure ошибка:', err.message);
  });

  // Polling
  const tid = setInterval(() => {
    getMicrostructure(TICKER).then(_applyMicro).catch(() => {});
  }, POLL_MS);
  _timers.push(tid);
}

/**
 * Create a single metric element (.metric) for the strip.
 * @param {string} label
 * @returns {{ el: HTMLElement, valEl: HTMLElement }}
 */
function _createMetric(label) {
  const el = document.createElement('span');
  el.className = 'metric';

  const lbl = document.createElement('span');
  lbl.className = 'metric__label';
  lbl.textContent = label;

  const val = document.createElement('span');
  val.className = 'metric__val num';
  val.textContent = '—';

  el.appendChild(lbl);
  el.appendChild(val);
  return { el, valEl: val };
}

// ---------------------------------------------------------------------------
// 5. Macro strip (VWAP / VPOC / VAH / VAL / TWAP dev / s_vol / Funding / s_deriv)
// ---------------------------------------------------------------------------

/**
 * Mount macro metrics into the strip.
 * @param {HTMLElement} strip
 */
function _mountMacroMetrics(strip) {
  // Field configuration — [key, label, formatter]
  const MACRO_FIELDS = [
    { key: 'vwap',        label: 'VWAP',        fmt: fmtPrice },
    { key: 'vpoc',        label: 'VPOC',        fmt: fmtPrice },
    { key: 'vah',         label: 'VAH',         fmt: fmtPrice },
    { key: 'val',         label: 'VAL',         fmt: fmtPrice },
    { key: 'twap_dev',    label: 'TWAP dev',    fmt: (v) => fmtNum(v, { decimals: 4 }) },
    { key: 's_vol',       label: 'S_vol',       fmt: (v) => fmtNum(v, { decimals: 2 }) },
    { key: 'funding_rate',label: 'Funding',     fmt: (v) => fmtNum(v, { decimals: 4 }) },
    { key: 's_deriv',     label: 'S_deriv',     fmt: (v) => fmtNum(v, { decimals: 2 }) },
  ];

  // Orphan fields — not provided by the backend, always rendered as a dash
  const ORPHAN_FIELDS = [
    { label: 'OI mom.' },
    { label: 'Basis' },
    { label: 'Liq.cascade' },
    { label: 'GEX' },
  ];

  // Build DOM for live fields
  const valEls = {};
  for (const field of MACRO_FIELDS) {
    const m = _createMetric(field.label);
    strip.appendChild(m.el);
    valEls[field.key] = { el: m.valEl, fmt: field.fmt };
  }

  // Build DOM for orphans
  for (const orphan of ORPHAN_FIELDS) {
    const el = document.createElement('span');
    el.className = 'metric';

    const lbl = document.createElement('span');
    lbl.className = 'metric__label';
    lbl.textContent = orphan.label;

    el.appendChild(lbl);
    el.appendChild(_dashEl());
    strip.appendChild(el);
  }

  /**
   * Apply macro data to the strip.
   * _applyLevels is intentionally NOT called here — it runs from the
   * store.subscribe('macro', ...) in _mountChart, to avoid duplicating it on
   * every macro event.
   * @param {object} macroData
   */
  function _applyMacro(macroData) {
    if (!macroData) return;
    for (const [key, { el, fmt }] of Object.entries(valEls)) {
      const raw = macroData[key];
      const txt = raw != null ? fmt(raw) : '—';
      _setText(el, txt === '' ? '—' : txt);
    }
  }

  // Initial value from the store (may already be populated by system_state)
  const current = store.get('macro');
  if (current && current[TICKER]) {
    _applyMacro(current[TICKER]);
  } else {
    // Fallback: REST request
    getMacro(TICKER).then(data => {
      if (data && Object.keys(data).length > 0) {
        _applyMacro(data);
      }
    }).catch(err => {
      console.warn('[terminal] getMacro ошибка:', err.message);
    });
  }

  // Subscribe to WS updates (system_state.macro_states + pubsub macro_state)
  // Note: _mountChart also subscribes to 'macro' for the price-lines —
  // this one drives the strip metrics. Two independent subscribers, by design.
  const unsub = store.subscribe('macro', (macroMap) => {
    if (macroMap && macroMap[TICKER]) {
      _applyMacro(macroMap[TICKER]);
    }
  });
  _unsubs.push(unsub);
}

// ---------------------------------------------------------------------------
// 6. Event feed (.feed) with two-way sync
// ---------------------------------------------------------------------------

/**
 * Mount the event feed.
 * @param {HTMLElement} container — where to append <ul class="feed">
 */
function _mountFeed(container) {
  const feedEl = document.createElement('ul');
  feedEl.className = 'feed scroll-thin';
  feedEl.setAttribute('aria-label', 'Лента событий');
  feedEl.setAttribute('aria-live', 'polite');
  feedEl.setAttribute('aria-relevant', 'additions');
  container.appendChild(feedEl);

  _dom.feedEl = feedEl;

  /**
   * Render the feed from the current store slice.
   * @param {Array} feedItems
   */
  function _renderFeed(feedItems) {
    if (!Array.isArray(feedItems)) return;

    // Take the last FEED_VISIBLE events
    const slice = feedItems.slice(0, FEED_VISIBLE);

    // Optimization: skip the re-render when nothing changed
    const firstId = slice.length > 0 ? slice[0].id : null;
    const currentFirstId = feedEl.firstElementChild
      ? feedEl.firstElementChild.dataset.id
      : null;
    if (firstId === currentFirstId) return;

    // Build new elements inside a DocumentFragment
    const frag = document.createDocumentFragment();

    for (const item of slice) {
      const li = document.createElement('li');
      li.className = `feed__item ${FEED_TYPE_MOD[item.type] ?? ''}`;
      li.dataset.id = item.id;
      // Accessibility: the row activates on click/Enter/Space
      li.setAttribute('role', 'button');
      li.tabIndex = 0;

      // Time
      const timeEl = document.createElement('span');
      timeEl.className = 'feed__time num';
      timeEl.textContent = _hms(item.ts);

      // Tag pill
      const tagEl = document.createElement('span');
      const pillMod = FEED_TYPE_PILL_MOD[item.type] ?? '';
      tagEl.className = `feed__tag pill ${pillMod}`;
      tagEl.textContent = FEED_TYPE_LABEL[item.type] ?? item.channel ?? '?';

      // Message (textContent only — XSS protection)
      const msgEl = document.createElement('span');
      msgEl.className = 'feed__msg';
      msgEl.textContent = _feedMsg(item.channel, item.data);

      li.appendChild(timeEl);
      li.appendChild(tagEl);
      li.appendChild(msgEl);
      frag.appendChild(li);
    }

    // Replace the content
    feedEl.textContent = '';
    feedEl.appendChild(frag);
  }

  // Initial render
  _renderFeed(store.get('feed'));

  // Subscribe to updates
  const unsub = store.subscribe('feed', _renderFeed);
  _unsubs.push(unsub);

  // Delegated handlers for feed→marker sync
  function _onFeedActivate(e) {
    const li = e.target.closest('.feed__item[data-id]');
    if (!li || !feedEl.contains(li)) return;
    _focusSignal(li.dataset.id);
  }

  function _onFeedKey(e) {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      _onFeedActivate(e);
    }
  }

  feedEl.addEventListener('click', _onFeedActivate);
  feedEl.addEventListener('keydown', _onFeedKey);
  _unsubs.push(() => {
    feedEl.removeEventListener('click', _onFeedActivate);
    feedEl.removeEventListener('keydown', _onFeedKey);
  });
}

// ---------------------------------------------------------------------------
// Terminal DOM skeleton
// ---------------------------------------------------------------------------

/**
 * Build the terminal markup (grid layout: main column + right rail).
 * @param {HTMLElement} container
 * @returns {object} container references for component mounting
 */
function _buildLayout(container) {
  // .terminal-grid
  const grid = document.createElement('div');
  grid.className = 'terminal-grid';

  // --- .terminal-grid__main ---
  const main = document.createElement('section');
  main.className = 'terminal-grid__main';

  // .terminal-top: chart panel + order-book panel
  const top = document.createElement('div');
  top.className = 'terminal-top';

  // Chart panel
  const chartPanel = document.createElement('div');
  chartPanel.className = 'panel';

  const chartHead = document.createElement('header');
  chartHead.className = 'panel__head';
  const chartTitle = document.createElement('h2');
  chartTitle.className = 'panel__title';
  chartTitle.textContent = `${TICKER} — цена`;
  chartHead.appendChild(chartTitle);
  // The legend is added later in _mountChart → _mountLegend(chartHead)

  const chartBody = document.createElement('div');
  chartBody.className = 'panel__body';
  chartPanel.appendChild(chartHead);
  chartPanel.appendChild(chartBody);

  // Order-book panel
  const obPanel = document.createElement('div');
  obPanel.className = 'panel';

  const obHead = document.createElement('header');
  obHead.className = 'panel__head';
  const obTitle = document.createElement('h2');
  obTitle.className = 'panel__title';
  obTitle.textContent = 'Стакан';
  obHead.appendChild(obTitle);

  const obBody = document.createElement('div');
  obBody.className = 'panel__body panel__body--flush';
  obPanel.appendChild(obHead);
  obPanel.appendChild(obBody);

  top.appendChild(chartPanel);
  top.appendChild(obPanel);
  main.appendChild(top);

  // Consensus traffic light — directly in main below top
  const consensusContainer = document.createElement('div');
  main.appendChild(consensusContainer);

  // Metrics strip: CVD/OFI (micro) + macro
  const metricsSection = document.createElement('div');
  metricsSection.className = 'panel';

  const metricsHead = document.createElement('header');
  metricsHead.className = 'panel__head';
  const metricsTitle = document.createElement('h2');
  metricsTitle.className = 'panel__title';
  metricsTitle.textContent = 'Метрики';
  metricsHead.appendChild(metricsTitle);

  const metricsBody = document.createElement('div');
  metricsBody.className = 'panel__body';

  // Microstructure subtitle
  const microLabel = document.createElement('p');
  microLabel.className = 't-label';
  microLabel.textContent = 'Микроструктура';
  metricsBody.appendChild(microLabel);

  const microStrip = document.createElement('div');
  microStrip.className = 'metric-strip';
  metricsBody.appendChild(microStrip);

  // Separator
  const sep = document.createElement('hr');
  sep.className = 'metric-strip__sep';
  sep.setAttribute('aria-hidden', 'true');
  metricsBody.appendChild(sep);

  // Macro subtitle
  const macroLabel = document.createElement('p');
  macroLabel.className = 't-label';
  macroLabel.textContent = 'Макро';
  metricsBody.appendChild(macroLabel);

  const macroStrip = document.createElement('div');
  macroStrip.className = 'metric-strip';
  metricsBody.appendChild(macroStrip);

  metricsSection.appendChild(metricsHead);
  metricsSection.appendChild(metricsBody);
  main.appendChild(metricsSection);

  // --- .terminal-grid__rail (right rail: event feed) ---
  const rail = document.createElement('aside');
  rail.className = 'terminal-grid__rail';

  const feedPanel = document.createElement('section');
  feedPanel.className = 'panel';

  const feedHead = document.createElement('header');
  feedHead.className = 'panel__head';
  const feedTitle = document.createElement('h2');
  feedTitle.className = 'panel__title';
  feedTitle.textContent = 'Лента событий';
  feedHead.appendChild(feedTitle);

  const feedBody = document.createElement('div');
  feedBody.className = 'panel__body panel__body--flush';

  feedPanel.appendChild(feedHead);
  feedPanel.appendChild(feedBody);
  rail.appendChild(feedPanel);

  // Assemble the grid
  grid.appendChild(main);
  grid.appendChild(rail);
  container.appendChild(grid);

  // Return container references for component mounting
  return {
    chartBody,
    chartHead,
    obBody,
    consensusContainer,
    microStrip,
    macroStrip,
    feedBody,
  };
}

// ---------------------------------------------------------------------------
// 7. Order book: store subscription
// ---------------------------------------------------------------------------

/**
 * Connect the order book to the dedicated store key 'orderbook'.
 *
 * ws.js routes the market_data:orderbook channel into
 * store.orderbook = { [ticker]: data } (a separate key, NOT the feed — the
 * @depth20@100ms stream would flood the feed otherwise).
 *
 * @param {{ el: HTMLElement, render: function }} ob
 */
function _subscribeOrderBook(ob) {
  function _apply(obMap) {
    if (!obMap) return;
    const data = obMap[TICKER];
    if (!data || !Array.isArray(data.bids) || !Array.isArray(data.asks)) return;
    ob.render(data.bids, data.asks);
  }

  // Initial render from the current state (if a book has already arrived)
  _apply(store.get('orderbook'));

  const unsub = store.subscribe('orderbook', _apply);
  _unsubs.push(unsub);
}

// ---------------------------------------------------------------------------
// Public view API
// ---------------------------------------------------------------------------

/**
 * Mount the Terminal view into the container.
 * @param {HTMLElement} container
 */
export function mount(container) {
  // Guarantee a clean start (guards against a double mount)
  _cleanup();

  container.innerHTML = '';

  // Hidden heading for a11y (document navigation)
  const heading = document.createElement('h1');
  heading.className = 'sr-only';
  heading.textContent = 'Терминал';
  container.appendChild(heading);

  // Build the skeleton
  const slots = _buildLayout(container);

  // 1. Chart + Signal Canvas (the legend is mounted inside, into chartHead)
  _mountChart(slots.chartBody, slots.chartHead);

  // 2. Order book
  const ob = _createOrderBook();
  slots.obBody.appendChild(ob.el);
  _subscribeOrderBook(ob);

  // 3. Consensus traffic light (flip detector included)
  _mountConsensus(slots.consensusContainer);

  // 4. CVD/OFI metrics
  _mountMicroMetrics(slots.microStrip);

  // 5. Macro strip (also updates price-lines via _applyLevels)
  _mountMacroMetrics(slots.macroStrip);

  // 6. Event feed (feed↔marker sync included)
  _mountFeed(slots.feedBody);
}

/**
 * Unmount the view: release subscriptions, timers, destroy the chart.
 */
export function unmount() {
  _cleanup();
}

// ---------------------------------------------------------------------------
// Resource cleanup
// ---------------------------------------------------------------------------

function _cleanup() {
  // Release all store.subscribe subscriptions
  for (const fn of _unsubs) fn();
  _unsubs.length = 0;

  // Stop all polling timers
  for (const id of _timers) clearInterval(id);
  _timers.length = 0;

  // Cancel the rAF marker flush
  if (_rafId) {
    cancelAnimationFrame(_rafId);
    _rafId = 0;
  }

  // Cancel all per-marker "freshness" timers
  for (const tid of _freshTimers.values()) clearTimeout(tid);
  _freshTimers.clear();

  // Cancel the pulse hide timer
  if (_pulseTimer) {
    clearTimeout(_pulseTimer);
    _pulseTimer = 0;
  }

  // Cancel row-highlight timers
  for (const tid of _highlightTimers) clearTimeout(tid);
  _highlightTimers.clear();

  // Destroy the chart (removes price-lines, subscriptions, ResizeObserver)
  if (_chart) {
    _chart.destroy();
    _chart = null;
  }

  // Remove the tooltip and pulse DOM nodes
  if (_tooltipEl) {
    _tooltipEl.remove();
    _tooltipEl = null;
  }
  if (_pulseEl) {
    _pulseEl.remove();
    _pulseEl = null;
  }

  // Reset Signal Canvas state
  _markerColl.length = 0;
  _signalReg.clear();
  _feedSeen.clear();
  _markersDirty = false;
  _lastFlushTs  = 0;
  _layers       = null;
  _colors       = null;
  _lastConsensusDir = null;

  // Reset DOM references
  _trafficLight = null;
  _dom = {};
}
