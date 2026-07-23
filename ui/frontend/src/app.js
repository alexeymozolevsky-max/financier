/**
 * app.js — точка входа приложения: монтирует layout, запускает единый
 * WebSocket, инициализирует роутер и toast-слушатели; далее вью-модули управляют
 * своим контентом сами через стор.
 *
 * app.js — application entry point.
 * Initialization order:
 *   1. Mount the layout (shell: header + tabbar + main + bottomnav)
 *   2. Initialize navigation (nav.js)
 *   3. Start the single WebSocket (ws.js) — ONE instance for the whole app
 *   4. Initialize router.js (mounts the first view)
 *   5. Initialize toast listeners for WS events (toast.js)
 *   6. Initial balance load (environment for the env badge)
 * After initialization views manage their own content through the store.
 *
 * app.js — נקודת הכניסה של האפליקציה: מרכיבה את ה-layout, מפעילה חיבור
 * WebSocket יחיד, מאתחלת את הנתב ואת מאזיני ה-toast; לאחר האתחול כל תצוגה
 * מנהלת את התוכן שלה בעצמה דרך ה-store.
 */

import { WS_URL }     from '/src/config.js';
import { store }      from '/src/core/store.js';
import { ws }         from '/src/core/ws.js';
import { router }     from '/src/core/router.js';
import { getBalance } from '/src/core/api.js';
import { mountShell } from '/src/ui/layout/shell.js';
import { initNav, setActive } from '/src/ui/layout/nav.js';
import { toast }      from '/src/ui/components/toast.js';

/**
 * Bootstrap: everything is synchronous except the balance load (does not
 * block startup).
 */
function bootstrap() {
  const shellRoot = document.getElementById('app-shell-root');
  if (!shellRoot) {
    console.error('[app] #app-shell-root не найден в DOM');
    return;
  }

  // 1. Mount layout + nav
  const { mainEl } = mountShell(shellRoot, (tabbarEl, bottomnavEl) => {
    // Initialize navigation with the current route (default /terminal)
    const currentPath = window.location.hash.replace(/^#/, '') || '/terminal';
    initNav(tabbarEl, bottomnavEl, currentPath);
  });

  // 2. Start the single WebSocket (ONCE; views never create sockets)
  ws.start(WS_URL);

  // 3. Initialize the router — it mounts the first view into mainEl
  router.init(mainEl, (newPath) => {
    // Fired on every route change — update the active tab
    setActive(newPath);
  });

  // 4. Initialize toast listeners for ws:command_ack / ws:command_error events
  toast.initWsListeners();

  // 5. Load the initial balance (environment for the env badge and live warnings)
  //    Non-blocking — runs asynchronously after startup
  _loadInitialBalance();
}

/**
 * Load /api/account/balance and update store.environment + store.balance.
 * Errors are non-critical — the terminal works without REST data (WS is fresher).
 */
async function _loadInitialBalance() {
  try {
    const data = await getBalance();
    if (data) {
      if (data.environment) {
        store.set('environment', data.environment);
      }
      store.set('balance', data);
    }
  } catch (err) {
    // No toast here — the BFF may not be ready yet at startup
    console.warn('[app] Не удалось загрузить баланс:', err.message);
  }
}

// Start after the DOM is loaded
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', bootstrap);
} else {
  // DOMContentLoaded already fired (script type="module" is deferred by default)
  bootstrap();
}
