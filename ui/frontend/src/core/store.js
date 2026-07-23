/**
 * store.js — реактивный стор приложения. Построен на Proxy: любая запись
 * ключа оповещает подписчиков; вью-модули подписываются в mount() и отписываются
 * в unmount().
 *
 * store.js — reactive application store. Implemented with a Proxy: every
 * set() dispatches a CustomEvent on an internal EventTarget; views subscribe
 * in mount() and unsubscribe in unmount().
 * Store keys (updated from ws.js):
 *   wsStatus       'connecting'|'connected'|'reconnecting'|'down'
 *   killSwitch     boolean  — from system_state.global_kill_switch
 *   environment    string   — from /api/account/balance or system_state
 *   positions      object   — { [ticker]: { ...hash } }  from system_state.positions
 *   livePrices     object   — { [ticker]: "61492.10" }   from system_state.live_prices
 *   macro          object   — { [ticker]: { ...hash } }  from system_state.macro_states
 *   consensus      object   — { [ticker]: { direction, qcs, s_micro, ... } }
 *   microstructure object   — { [ticker]: { cvd, ofi_accumulated, ... } }
 *   balance        object|null — from /api/account/balance
 *   feed           Array    — last N feed events (pubsub_event)
 * Usage:
 *   import { store } from '/src/core/store.js';
 *   const unsub = store.subscribe('wsStatus', (val) => { ... });
 *   unsub(); // unsubscribe in unmount
 *
 * store.js — ‏store ריאקטיבי של האפליקציה, מבוסס Proxy: כל כתיבה למפתח
 * מפעילה אירוע שינוי למנויים; רכיבי התצוגה נרשמים לעדכונים ב-mount()
 * ומבטלים את הרישום ב-unmount().
 */

/** Internal EventTarget for per-key change events */
const _bus = new EventTarget();

/** Initial state */
const _state = {
  wsStatus: 'connecting',
  killSwitch: false,
  environment: null,
  positions: {},
  livePrices: {},
  macro: {},
  consensus: {},
  microstructure: {},
  orderbook: {},
  balance: null,
  feed: [],
};

/**
 * Proxy wrapper: intercepts set → dispatches CustomEvent `store:<key>`
 * with detail { key, value }. Views listen to the keys they need.
 */
const _proxy = new Proxy(_state, {
  set(target, key, value) {
    target[key] = value;
    _bus.dispatchEvent(
      new CustomEvent(`store:${String(key)}`, { detail: { key, value } })
    );
    return true;
  },
});

export const store = {
  /**
   * Set a key's value (notifies subscribers).
   * @param {string} key
   * @param {*} value
   */
  set(key, value) {
    _proxy[key] = value;
  },

  /**
   * Read the current value of a key (no subscription).
   * @param {string} key
   * @returns {*}
   */
  get(key) {
    return _state[key];
  },

  /**
   * Subscribe to changes of a key.
   * Returns an unsubscribe function — call it in unmount().
   *
   * @param {string} key
   * @param {function(*): void} cb — receives the new value
   * @returns {function(): void} unsub
   */
  subscribe(key, cb) {
    const handler = (/** @type {CustomEvent} */ e) => cb(e.detail.value);
    _bus.addEventListener(`store:${key}`, handler);
    return () => _bus.removeEventListener(`store:${key}`, handler);
  },

  /**
   * Partial update of an object key (Object.assign).
   * Convenient for nested objects (positions, macro, etc.).
   *
   * @param {string} key
   * @param {object} partial
   */
  update(key, partial) {
    const current = _state[key];
    if (current !== null && typeof current === 'object' && !Array.isArray(current)) {
      this.set(key, Object.assign({}, current, partial));
    } else {
      this.set(key, partial);
    }
  },
};
