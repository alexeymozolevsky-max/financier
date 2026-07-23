/**
 * ws.js — единственный WebSocket-менеджер приложения. Один инстанс на всё
 * приложение, запускается из app.js; вью-модули сокеты не создают — только читают
 * store и подписываются на него.
 *
 * The application's single WebSocket manager: one instance app-wide, started
 * from app.js; views never create sockets — they only read and subscribe to
 * the store. Incoming 'system_state' snapshots hydrate the store (killSwitch
 * from global_kill_switch, positions, macro from macro_states, livePrices
 * from live_prices). Incoming 'pubsub_event' messages are routed by channel:
 * market_data:ticks updates livePrices, market_data:macro_state updates
 * macro, market_data:orderbook updates the dedicated orderbook key (all three
 * bypass the feed); trading:intents/orders ('order'),
 * trading:executions ('exec'), market_data:anomalies ('anomaly'),
 * ai_context:signals ('ai') and telemetry:audit_log ('audit') go into the
 * capped event feed. 'command_ack'/'command_error' messages are re-emitted as
 * window CustomEvents 'ws:command_ack'/'ws:command_error'. Outgoing commands:
 * ws.send({ action: 'SET_KILL_SWITCH', value: true|false }) and
 * ws.send({ action: 'FLATTEN_ALL_POSITIONS' }). Reconnects with exponential
 * backoff and jitter.
 *
 * מנהל ה-WebSocket היחיד של האפליקציה: מופע אחד לכל האפליקציה, מופעל מ-app.js;
 * ה-views לא יוצרים sockets — הם רק קוראים מה-store ונרשמים אליו. הודעות
 * נכנסות מנותבות ל-store ולפיד האירועים, ופקודות יוצאות נשלחות דרך ws.send.
 */

import { store } from '/src/core/store.js';
import { FEED_MAX_ITEMS } from '/src/config.js';

/** Exponential backoff: start 500 ms, cap 15000 ms, reset on success */
const BACKOFF_BASE_MS  = 500;
const BACKOFF_MAX_MS   = 15_000;
const BACKOFF_FACTOR   = 2;

/** Channel → feed event type mapping */
const CHANNEL_TO_FEED_TYPE = {
  'trading:executions':     'exec',
  'trading:orders':         'order',
  'trading:intents':        'order',
  'market_data:anomalies':  'anomaly',
  'ai_context:signals':     'ai',
  'telemetry:audit_log':    'audit',
};

let _socket    = null;
let _backoff   = BACKOFF_BASE_MS;
let _destroyed = false;   // explicit-destroy flag (HMR or dev re-creation)
/** Whether at least one connect ever succeeded — distinguishes 'connecting' from 'reconnecting' */
let _hasEverConnected = false;

/**
 * Append an entry to the event feed (capped at FEED_MAX_ITEMS).
 * @param {string} type   one of: exec|order|anomaly|ai|audit
 * @param {string} channel WS channel
 * @param {*}      data   event payload
 */
function _pushFeed(type, channel, data) {
  const feed = store.get('feed');
  const entry = {
    id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
    type,
    channel,
    data,
    ts: Date.now(),
  };
  // prepend + cap: newest on top
  const next = [entry, ...feed];
  if (next.length > FEED_MAX_ITEMS) next.length = FEED_MAX_ITEMS;
  store.set('feed', next);
}

/**
 * Handle an incoming message with type==='pubsub_event'.
 * @param {string} channel
 * @param {*}      data
 */
function _handlePubsub(channel, data) {
  // Live price update from ticks
  if (channel === 'market_data:ticks' && data && data.ticker && data.price != null) {
    const prices = store.get('livePrices');
    store.set('livePrices', Object.assign({}, prices, { [data.ticker]: data.price }));
    // ticks are very frequent — kept out of the feed (noise)
    return;
  }

  // Macro state update
  if (channel === 'market_data:macro_state' && data && data.ticker) {
    const macro = store.get('macro');
    store.set('macro', Object.assign({}, macro, { [data.ticker]: data }));
    // not added to the feed — too high-frequency
    return;
  }

  // Order book: high-frequency stream (@depth20@100ms) — goes into a DEDICATED
  // store key, NOT the feed (it would flood the feed and evict real events).
  if (channel === 'market_data:orderbook' && data && data.ticker) {
    const ob = store.get('orderbook');
    store.set('orderbook', Object.assign({}, ob, { [data.ticker]: data }));
    return;
  }

  // Channels routed to the feed
  const feedType = CHANNEL_TO_FEED_TYPE[channel];
  if (feedType) {
    _pushFeed(feedType, channel, data);
  }
}

/**
 * Handle an incoming message with type==='system_state'.
 * @param {{ global_kill_switch: boolean, positions: object, macro_states: object, live_prices: object }} data
 */
function _handleSystemState(data) {
  if (data == null) return;

  if (typeof data.global_kill_switch === 'boolean') {
    store.set('killSwitch', data.global_kill_switch);
  }
  if (data.positions != null) {
    store.set('positions', data.positions);
  }
  if (data.macro_states != null) {
    store.set('macro', data.macro_states);
  }
  if (data.live_prices != null) {
    store.set('livePrices', data.live_prices);
  }
}

/** Connect (or reconnect) to the WS. Called recursively on connection loss. */
function _connect(wsUrl) {
  if (_destroyed) return;

  // After the first successful connect show 'reconnecting' instead of
  // 'connecting' so the user can tell an initial connect from a repeat one.
  store.set('wsStatus', _hasEverConnected ? 'reconnecting' : 'connecting');

  let socket;
  try {
    socket = new WebSocket(wsUrl);
  } catch (err) {
    console.error('[ws] Ошибка создания WebSocket:', err);
    _scheduleReconnect(wsUrl);
    return;
  }
  _socket = socket;

  socket.addEventListener('open', () => {
    if (_destroyed || socket !== _socket) return;
    console.info('[ws] Соединение установлено');
    _hasEverConnected = true;
    store.set('wsStatus', 'connected');
    _backoff = BACKOFF_BASE_MS; // reset backoff on success
  });

  socket.addEventListener('message', (/** @type {MessageEvent} */ event) => {
    if (_destroyed || socket !== _socket) return;
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      console.warn('[ws] Не удалось распарсить сообщение:', event.data);
      return;
    }

    if (!msg || typeof msg.type !== 'string') return;

    switch (msg.type) {
      case 'system_state':
        _handleSystemState(msg.data);
        break;

      case 'pubsub_event':
        _handlePubsub(msg.channel, msg.data);
        break;

      case 'command_ack':
        window.dispatchEvent(new CustomEvent('ws:command_ack', { detail: msg }));
        break;

      case 'command_error':
        window.dispatchEvent(new CustomEvent('ws:command_error', { detail: msg }));
        break;

      default:
        // unknown type — silently ignored (forward-compat)
    }
  });

  socket.addEventListener('close', (event) => {
    if (_destroyed) return;
    if (socket !== _socket) return; // stale socket — ignore
    console.warn('[ws] Соединение закрыто:', event.code, event.reason);
    store.set('wsStatus', 'reconnecting');
    _scheduleReconnect(wsUrl);
  });

  socket.addEventListener('error', () => {
    // 'close' always follows 'error' — reconnection happens there
    console.warn('[ws] Ошибка сокета');
    store.set('wsStatus', 'down');
  });
}

/** Schedule a reconnect with exponential backoff plus a small jitter */
function _scheduleReconnect(wsUrl) {
  if (_destroyed) return;
  const jitter  = Math.random() * 300; // up to 300 ms of jitter
  const delay   = Math.min(_backoff + jitter, BACKOFF_MAX_MS);
  _backoff = Math.min(_backoff * BACKOFF_FACTOR, BACKOFF_MAX_MS);
  console.info(`[ws] Реконнект через ${Math.round(delay)}мс...`);
  setTimeout(() => _connect(wsUrl), delay);
}

/** Public API of the WebSocket manager */
export const ws = {
  /**
   * Initialize and start the single WebSocket.
   * Call ONCE from app.js.
   * @param {string} wsUrl — from config.WS_URL
   */
  start(wsUrl) {
    _destroyed        = false;
    _backoff          = BACKOFF_BASE_MS;
    _hasEverConnected = false;
    _connect(wsUrl);
  },

  /**
   * Send a command to the server.
   * If the socket is not open the command is silently dropped (safe: the UI is
   * blocked by a modal).
   * @param {object} payload — { action: '...', ...params }
   */
  send(payload) {
    if (_socket && _socket.readyState === WebSocket.OPEN) {
      try {
        _socket.send(JSON.stringify(payload));
      } catch (err) {
        console.error('[ws] Ошибка отправки команды:', err);
      }
    } else {
      console.warn('[ws] send(): сокет не открыт, команда отброшена', payload);
    }
  },

  /** Explicitly close the socket (tests/dev). */
  destroy() {
    _destroyed = true;
    if (_socket) {
      _socket.close();
      _socket = null;
    }
  },
};
