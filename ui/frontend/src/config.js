/**
 * config.js — единственное место правды для URL и констант приложения:
 * авто-детект окружения (DEV/PROD) и экспорт базовых адресов API и WebSocket.
 *
 * Single source of truth for the app's URLs and constants. Auto-detects the
 * environment: DEV means the page is served from localhost/127.0.0.1 on a
 * port that is NOT a standard/nginx port — then the BFF is addressed
 * explicitly at :8080; PROD (nginx on port 80/443/8090, file://, or a
 * non-local host) uses relative paths with the BFF behind the /api and /ws
 * proxy. So localhost:8090 (the nginx dev proxy) counts as PROD (relative
 * /api, WS on the same origin), while e.g. localhost:3000 is DEV.
 * To switch the environment manually, flip the DEV constant below to
 * true/false. Exports: API_BASE, WS_URL, DEFAULT_TICKER, FEED_MAX_ITEMS,
 * QCS_THRESHOLD.
 *
 * מקור אמת יחיד לכתובות ולקבועים של האפליקציה: זיהוי אוטומטי של הסביבה
 * (DEV/PROD) וייצוא כתובות הבסיס של ה-API ושל ה-WebSocket.
 */

/** Ports treated as "production/nginx" even on localhost */
const _PROD_PORTS = new Set(['', '80', '443', '8090']);

/**
 * DEV = localhost/127.0.0.1 AND the port is not one of the nginx ports.
 * file:// (location.hostname === '') → PROD (relative paths won't work there,
 * but that is an edge case).
 */
const DEV = (
  location.hostname === 'localhost' ||
  location.hostname === '127.0.0.1'
) && !_PROD_PORTS.has(location.port);

/**
 * REST API base URL.
 * DEV  → http://localhost:8080  (BFF directly, CORS enabled on the BFF)
 * PROD → ''                     (empty string — relative path /api/...)
 */
export const API_BASE = DEV ? 'http://localhost:8080' : '';

/**
 * WebSocket stream URL.
 * DEV  → ws://localhost:8080/ws/stream
 * PROD → wss?://current_host/ws/stream (protocol follows the page)
 */
export const WS_URL = DEV
  ? 'ws://localhost:8080/ws/stream'
  : `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/stream`;

/** Default ticker. BTCUSDT is the only live instrument today */
export const DEFAULT_TICKER = 'BTCUSDT';

/** Maximum size of the event feed kept in the store */
export const FEED_MAX_ITEMS = 200;

/** QCS activation threshold — mirrors the engine's default */
export const QCS_THRESHOLD = 0.65;
