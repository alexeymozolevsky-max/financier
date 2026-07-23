/**
 * router.js — hash-роутер приложения: сопоставляет hash-маршруты
 * с вью-модулями, динамически загружает их и управляет жизненным циклом
 * (mount/unmount) при переходах.
 *
 * router.js — application hash router.
 * Routes: #/terminal, #/positions, #/history, #/account, #/importer, #/backtest
 * Default for an empty or unknown hash: #/terminal
 * View lifecycle contract:
 *   view.mount(container: HTMLElement) → void   — render the view, attach subscriptions
 *   view.unmount()                     → void   — remove all subscriptions/timers/ResizeObserver
 * On route change:
 *   1. currentView.unmount()  — mandatory, prevents leaks
 *   2. dynamic import() of the target view
 *   3. view.mount(mainContainer)
 *   4. update aria-selected / active class in nav
 *
 * router.js — נתב מבוסס hash של האפליקציה: ממפה נתיבי hash למודולי תצוגה,
 * טוען אותם דינמית ומנהל את מחזור החיים (mount/unmount) במעבר בין מסכים
 * כדי למנוע דליפות משאבים.
 */

/** Map: hash path → ES module path of the view */
const ROUTES = {
  '/terminal':  '/src/ui/views/terminal.js',
  '/positions': '/src/ui/views/positions.js',
  '/history':   '/src/ui/views/history.js',
  '/account':   '/src/ui/views/account.js',
  '/importer':  '/src/ui/views/importer.js',
  '/backtest':  '/src/ui/views/backtest.js',
  '/settings':  '/src/ui/views/settings.js',
};

const DEFAULT_ROUTE = '/terminal';

/** Currently mounted view */
let _currentView = null;

/** Container views are mounted into (app-main) */
let _container   = null;

/** Callback updating the active tab in nav (set from nav.js) */
let _onRouteChange = null;

/**
 * Extract the normalized path from the current window.location.hash.
 * @returns {string} — e.g. '/terminal'
 */
function _getPath() {
  const hash = window.location.hash.replace(/^#/, '') || DEFAULT_ROUTE;
  return hash.startsWith('/') ? hash : `/${hash}`;
}

/**
 * Load and mount the view for the given path.
 * @param {string} path
 */
async function _navigate(path) {
  // Normalize: unknown route → default
  const resolvedPath = ROUTES[path] ? path : DEFAULT_ROUTE;
  const modulePath   = ROUTES[resolvedPath];

  // Update the URL without triggering hashchange (avoids a loop)
  if (window.location.hash !== `#${resolvedPath}`) {
    history.replaceState(null, '', `#${resolvedPath}`);
  }

  // Notify nav about the route change
  if (typeof _onRouteChange === 'function') {
    _onRouteChange(resolvedPath);
  }

  // Unmount the previous view — mandatory to avoid leaks
  if (_currentView && typeof _currentView.unmount === 'function') {
    try {
      _currentView.unmount();
    } catch (err) {
      console.error('[router] Ошибка в unmount():', err);
    }
  }
  _currentView = null;

  // Clear the container
  if (_container) {
    _container.innerHTML = '';
  }

  // Dynamically load the view module
  let viewModule;
  try {
    viewModule = await import(modulePath);
  } catch (err) {
    console.error('[router] Не удалось загрузить вьюху:', modulePath, err);
    if (_container) {
      _container.innerHTML = '';
      const notice = document.createElement('div');
      notice.className = 'empty-state';
      notice.textContent = 'Ошибка загрузки вкладки. Попробуйте обновить страницу.';
      _container.appendChild(notice);
    }
    return;
  }

  // Mount the view
  if (_container) {
    try {
      viewModule.mount(_container);
      _currentView = viewModule;
    } catch (err) {
      console.error('[router] Ошибка в mount():', err);
    }
  }
}

/** hashchange event handler */
function _onHashChange() {
  _navigate(_getPath());
}

export const router = {
  /**
   * Initialize the router.
   * @param {HTMLElement} container — <main id="main" class="app-main">
   * @param {function(string): void} [onRouteChange] — route-change callback for nav
   */
  init(container, onRouteChange) {
    _container     = container;
    _onRouteChange = onRouteChange || null;

    window.addEventListener('hashchange', _onHashChange);

    // Mount the initial view
    _navigate(_getPath());
  },

  /**
   * Programmatic navigation to a route.
   * @param {string} path — e.g. '/terminal'
   */
  go(path) {
    window.location.hash = path;
    // hashchange will fire and call _navigate
  },

  /** Get the current active route. */
  currentPath() {
    return _getPath();
  },

  /** List of all routes (for nav). */
  routes: Object.keys(ROUTES),
};
