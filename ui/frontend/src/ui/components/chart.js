/**
 * chart.js — обёртка над lightweight-charts v4.2.3: ценовой график (area/line)
 * с тёмной темой, маркерами, горизонтальными price-lines, подписками на
 * hover/click и хелперами координат для веб-терминала.
 *
 * chart.js — wrapper around lightweight-charts v4.2.3.
 * Signature: createPriceChart(container, { type? }) → { setData, update, resize,
 * destroy, setMarkers, clearMarkers, upsertPriceLine, removePriceLine,
 * subscribeHover, subscribeClick, series, lastTime, resolveColor,
 * timeToX, priceToY, centerTime }.
 * Parameters: container {HTMLElement} — DOM node with the .chart-host class;
 * type {'area'|'line'} — series type (default: 'area').
 * Returned API: setData(points) — full data replacement
 * [{time: unix_sec, value: number}]; update(point) — append/update the last
 * point {time, value}; resize() — recompute dimensions (call when the container
 * changes); destroy() — disconnect the ResizeObserver and remove the chart.
 * Markers (v4 series.setMarkers): setMarkers(list) — full marker replacement
 * (sorts by time internally); clearMarkers() — remove all markers.
 * Horizontal levels: upsertPriceLine(id, opts) — create or update a price-line
 * by string id (idempotent); removePriceLine(id) — remove by id.
 * Interaction: subscribeHover(cb) / subscribeClick(cb) — subscribe to
 * crosshair-move / click; each returns an unsub function.
 * Helpers for terminal.js: series — direct ISeriesApi access
 * (for param.seriesData.get(series)); lastTime() — unix sec of the last point
 * added to the series (or null); resolveColor(varName, fallback) — resolves a
 * CSS variable to a concrete color; timeToX(t) / priceToY(p) — pixel
 * coordinates (may be null); centerTime(t) — shift the visible range around t.
 * A ResizeObserver auto-fits the chart when the container resizes. Dark theme:
 * transparent background (matches --surface), grid from --border-subtle,
 * up/down colors from --up / --down.
 * Dependency: window.LightweightCharts (UMD, loaded in index.html BEFORE app.js).
 *
 * chart.js — עטיפה סביב lightweight-charts v4.2.3: גרף מחיר (area/line) עם
 * ערכת נושא כהה, markers, קווי price-line אופקיים, מנויים לאירועי hover/click
 * ופונקציות עזר לקואורדינטות עבור טרמינל ה-Web.
 */

/** Dark theme — lightweight-charts options (v4 API) */
const DARK_THEME_OPTIONS = {
  layout: {
    background: { type: 'solid', color: 'transparent' },
    textColor:  'rgba(148, 163, 184, 0.9)', // --text-secondary
    fontSize:   11,
  },
  grid: {
    vertLines:   { color: 'rgba(22, 32, 58, 0.6)', style: 1 },  // --border-subtle
    horzLines:   { color: 'rgba(22, 32, 58, 0.6)', style: 1 },
  },
  crosshair: {
    vertLine: { color: 'rgba(56, 189, 248, 0.4)', labelBackgroundColor: '#0f172a' },
    horzLine: { color: 'rgba(56, 189, 248, 0.4)', labelBackgroundColor: '#0f172a' },
  },
  timeScale: {
    borderColor:       'rgba(51, 65, 85, 0.6)', // --border
    timeVisible:       true,
    secondsVisible:    false,
  },
  rightPriceScale: {
    borderColor: 'rgba(51, 65, 85, 0.6)',
  },
};

/**
 * Resolves a CSS variable to a concrete color value.
 * lightweight-charts draws on canvas and does NOT understand CSS var() — it
 * needs a real color.
 * @param {string} varName  variable name without var(), e.g. '--up'
 * @param {string} fallback default hex/rgba
 * @returns {string}
 */
function _resolveColor(varName, fallback) {
  try {
    const v = getComputedStyle(document.documentElement).getPropertyValue(varName).trim();
    return v || fallback;
  } catch {
    return fallback;
  }
}

/** Area series options (colors resolved in createPriceChart) */
const AREA_SERIES_OPTIONS = {
  topColor:         'rgba(16, 185, 129, 0.15)',
  bottomColor:      'rgba(16, 185, 129, 0.00)',
  lineWidth:        2,
  priceLineVisible: false,
  lastValueVisible: true,
  crosshairMarkerVisible: true,
};

/** Line series options (color resolved in createPriceChart) */
const LINE_SERIES_OPTIONS = {
  lineWidth:        2,
  priceLineVisible: false,
  lastValueVisible: true,
};

/**
 * @param {HTMLElement} container
 * @param {{ type?: 'area'|'line' }} [opts]
 * @returns {object} public chart API (setData, update, resize, destroy,
 *   setMarkers, clearMarkers, upsertPriceLine, removePriceLine,
 *   subscribeHover, subscribeClick, series, lastTime, resolveColor,
 *   timeToX, priceToY, centerTime)
 */
export function createPriceChart(container, opts = {}) {
  const { type = 'area' } = opts;

  // Check that the UMD global is available
  if (!window.LightweightCharts) {
    console.error('[chart] window.LightweightCharts не доступен. Проверь подключение vendor/.');
    return {
      setData() {}, update() {}, resize() {}, destroy() {},
      setMarkers() {}, clearMarkers() {},
      upsertPriceLine() { return null; }, removePriceLine() {},
      subscribeHover() { return () => {}; }, subscribeClick() { return () => {}; },
      series: null, lastTime() { return null; },
      resolveColor: _resolveColor,
      timeToX() { return null; }, priceToY() { return null; }, centerTime() {},
    };
  }

  const LC = window.LightweightCharts;

  // Create the chart
  const chart = LC.createChart(container, {
    ...DARK_THEME_OPTIONS,
    width:  container.clientWidth  || 400,
    height: container.clientHeight || 300,
    handleScroll: { mouseWheel: true, pressedMouseMove: true },
    handleScale:  { axisPressedMouseMove: true, mouseWheel: true, pinch: true },
  });

  // Add a series of the requested type. Colors are resolved from CSS tokens
  // into concrete values (lightweight-charts does not understand var()).
  const series = type === 'area'
    ? chart.addAreaSeries({ ...AREA_SERIES_OPTIONS, lineColor: _resolveColor('--up', '#10b981') })
    : chart.addLineSeries({ ...LINE_SERIES_OPTIONS, color: _resolveColor('--accent', '#38bdf8') });

  // ResizeObserver for responsive sizing
  let _observer = null;
  if (typeof ResizeObserver !== 'undefined') {
    _observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const { width, height } = entry.contentRect;
        if (width > 0 && height > 0) {
          chart.resize(width, height);
        }
      }
    });
    _observer.observe(container);
  }

  // Time of the last series point — lightweight-charts requires strictly
  // increasing, UNIQUE time. Tick data arrives in seconds with duplicates
  // (multiple ticks per second), so setData dedupes by time and update
  // never moves backwards.
  let _lastTime = null;

  // Registries for markers and price-lines (id → object)
  const _priceLines = new Map();

  // Subscription handlers (for explicit removal in destroy)
  const _hoverHandlers = new Set();
  const _clickHandlers = new Set();

  return {
    /**
     * Fully replace the series data. Dedupes points with equal time
     * (keeps the LAST value within a second) and sorts them into the
     * ascending order lightweight-charts requires.
     * @param {Array<{ time: number, value: number }>} points
     */
    setData(points) {
      if (!Array.isArray(points) || points.length === 0) {
        series.setData([]);
        _lastTime = null;
        return;
      }
      // Collapse duplicates by time: keep the last valid price for each second.
      const byTime = new Map();
      for (const p of points) {
        const v = Number(p && p.value);
        if (!p || typeof p.time !== 'number' || !isFinite(v)) continue;
        byTime.set(p.time, { time: p.time, value: v }); // last one in the second wins
      }
      const clean = Array.from(byTime.values()).sort((a, b) => a.time - b.time);
      series.setData(clean);
      _lastTime = clean.length ? clean[clean.length - 1].time : null;
      chart.timeScale().fitContent();
      // IMPORTANT: markers do NOT survive setData — the caller (terminal.js)
      // must re-apply setMarkers after setData.
    },

    /**
     * Append or update the last point (live tick).
     * Never lets time go backwards (otherwise lightweight-charts throws
     * "Cannot update oldest data").
     * @param {{ time: number, value: number }} point
     */
    update(point) {
      if (!point || typeof point.time !== 'number') return;
      const v = Number(point.value);
      if (!isFinite(v)) return;
      // Never go back in time: on equal/older time, update the last point instead.
      const t = (_lastTime != null && point.time < _lastTime) ? _lastTime : point.time;
      series.update({ time: t, value: v });
      _lastTime = t;
      // update() does not touch markers — no need to re-apply setMarkers.
    },

    /** Force a size recalculation (call on layout changes). */
    resize() {
      const w = container.clientWidth;
      const h = container.clientHeight;
      if (w > 0 && h > 0) chart.resize(w, h);
    },

    /** Disconnect the ResizeObserver, remove price-lines and destroy the chart. */
    destroy() {
      // Remove all price-lines before destroying the chart
      for (const line of _priceLines.values()) {
        try { series.removePriceLine(line); } catch (_) {}
      }
      _priceLines.clear();
      // Explicitly detach handlers (chart.remove() also does — this is a safety net)
      for (const cb of _hoverHandlers) {
        try { chart.unsubscribeCrosshairMove(cb); } catch (_) {}
      }
      for (const cb of _clickHandlers) {
        try { chart.unsubscribeClick(cb); } catch (_) {}
      }
      _hoverHandlers.clear();
      _clickHandlers.clear();

      if (_observer) {
        _observer.disconnect();
        _observer = null;
      }
      chart.remove();
    },

    // -------------------------------------------------------------------------
    // Markers (v4: series.setMarkers)
    // -------------------------------------------------------------------------

    /**
     * Full replacement of the marker set.
     * Sorts by time internally (guards against unsorted input).
     * @param {Array} list — array of SeriesMarker
     */
    setMarkers(list) {
      if (!Array.isArray(list)) return;
      const arr = list
        .filter(m => m && typeof m.time === 'number')
        .sort((a, b) => a.time - b.time);
      series.setMarkers(arr);
    },

    /** Clear all markers. */
    clearMarkers() {
      series.setMarkers([]);
    },

    // -------------------------------------------------------------------------
    // Horizontal levels (price-lines keyed by string id, idempotent)
    // -------------------------------------------------------------------------

    /**
     * Create or update a price-line by string id.
     * If a line with this id already exists, applyOptions is called (cheap).
     * @param {string} id       — arbitrary string key
     * @param {object} opts     — PriceLineOptions (price is required)
     * @returns {object|null}   — IPriceLine, or null on error
     */
    upsertPriceLine(id, opts) {
      try {
        const existing = _priceLines.get(id);
        if (existing) {
          existing.applyOptions(opts);
          return existing;
        }
        const line = series.createPriceLine(opts);
        _priceLines.set(id, line);
        return line;
      } catch (err) {
        console.warn('[chart] upsertPriceLine ошибка:', err);
        return null;
      }
    },

    /**
     * Remove a price-line by id.
     * @param {string} id
     */
    removePriceLine(id) {
      const line = _priceLines.get(id);
      if (!line) return;
      try { series.removePriceLine(line); } catch (_) {}
      _priceLines.delete(id);
    },

    // -------------------------------------------------------------------------
    // Interaction (crosshair / click)
    // -------------------------------------------------------------------------

    /**
     * Subscribe to crosshair movement.
     * @param {function} cb — receives MouseEventParams (v4)
     * @returns {function} unsub
     */
    subscribeHover(cb) {
      chart.subscribeCrosshairMove(cb);
      _hoverHandlers.add(cb);
      return () => {
        chart.unsubscribeCrosshairMove(cb);
        _hoverHandlers.delete(cb);
      };
    },

    /**
     * Subscribe to chart clicks.
     * @param {function} cb — receives MouseEventParams (v4)
     * @returns {function} unsub
     */
    subscribeClick(cb) {
      chart.subscribeClick(cb);
      _clickHandlers.add(cb);
      return () => {
        chart.unsubscribeClick(cb);
        _clickHandlers.delete(cb);
      };
    },

    // -------------------------------------------------------------------------
    // Helpers for terminal.js
    // -------------------------------------------------------------------------

    /** Direct access to ISeriesApi (for param.seriesData.get(series) in handlers). */
    series,

    /** Unix sec of the last point added to the series (or null). */
    lastTime: () => _lastTime,

    /**
     * Resolves a CSS variable to a concrete color.
     * Reused by terminal.js — avoids duplicating getComputedStyle.
     * @param {string} varName — e.g. '--up'
     * @param {string} fallback
     * @returns {string}
     */
    resolveColor: _resolveColor,

    /**
     * Pixel X coordinate of a unix-sec time within the container.
     * May return null if the time is outside the visible range.
     * @param {number} t — unix sec
     * @returns {number|null}
     */
    timeToX(t) {
      try {
        return chart.timeScale().timeToCoordinate(t);
      } catch (_) {
        return null;
      }
    },

    /**
     * Pixel Y coordinate of a price within the container.
     * May return null if the price is off scale.
     * @param {number} p — price
     * @returns {number|null}
     */
    priceToY(p) {
      try {
        return series.priceToCoordinate(p);
      } catch (_) {
        return null;
      }
    },

    /**
     * Gently shift the visible range around time t.
     * Falls back to fitContent() when t is out of range.
     * @param {number} t — unix sec
     */
    centerTime(t) {
      try {
        const x = chart.timeScale().timeToCoordinate(t);
        if (x == null) {
          chart.timeScale().fitContent();
          return;
        }
        const logical = chart.timeScale().coordinateToLogical(x);
        if (logical == null) return;
        chart.timeScale().setVisibleLogicalRange({
          from: logical - 40,
          to:   logical + 40,
        });
      } catch (_) {
        try { chart.timeScale().fitContent(); } catch (__) {}
      }
    },
  };
}
