/**
 * shell.js — каркас приложения: шапка, навигация и точка монтирования вью-модулей.
 * Подписывается на стор (WS-статус, kill switch, окружение, живая цена) и
 * отправляет команды Kill switch / Flatten с двойным подтверждением.
 *
 * shell.js — application shell (.app-header, see DESIGN.md §5). Mounts into
 * #app-shell-root: <header class="app-header"> (brand, live price, WS status,
 * env badge, action buttons), <nav class="tabbar"> (desktop/tablet nav),
 * <main id="main" class="app-main"> (view mount point), and
 * <nav class="bottomnav"> (mobile nav). Store subscriptions: wsStatus →
 * .ws-status, killSwitch → kill button (.is-active), environment → .env-badge,
 * livePrices → header price. Commands (double-confirm via modal.js):
 * Kill switch → ws.send({ action: 'SET_KILL_SWITCH', value: !current }),
 * Flatten → ws.send({ action: 'FLATTEN_ALL_POSITIONS' }). Returns
 * { mainEl, cleanup }; cleanup removes all store subscriptions.
 *
 * ‎shell.js — מעטפת האפליקציה: כותרת עליונה, ניווט ונקודת העגינה של התצוגות.
 * נרשם ל-store (סטטוס WS, ‏kill switch, סביבה, מחיר חי) ושולח פקודות
 * Kill switch / Flatten עם אישור כפול.
 */

import { store }  from '/src/core/store.js';
import { ws }     from '/src/core/ws.js';
import { modal }  from '/src/ui/components/modal.js';
import { toast }  from '/src/ui/components/toast.js';
import { fmtPrice, dash } from '/src/core/format.js';
import { DEFAULT_TICKER } from '/src/config.js';

/** wsStatus → CSS modifier and label text. */
const WS_STATUS_META = {
  connecting:   { mod: 'reconnecting', label: 'Подключение…' },
  connected:    { mod: 'connected',    label: 'Live' },
  reconnecting: { mod: 'reconnecting', label: 'Переподключение…' },
  down:         { mod: 'down',         label: 'Нет связи' },
};

/**
 * Mount the shell and return the view mount point.
 *
 * @param {HTMLElement} shellRoot — #app-shell-root
 * @param {function(HTMLElement, HTMLElement): void} initNav
 *   — function from nav.js, receives (tabbarEl, bottomnavEl)
 * @returns {{ mainEl: HTMLElement, cleanup: function(): void }}
 */
export function mountShell(shellRoot, initNav) {
  const unsubs = []; // unsubscribe callbacks

  // ======================== HEADER ========================
  const header = document.createElement('header');
  header.className = 'app-header';

  // Brand
  const brand = document.createElement('div');
  brand.className = 'app-header__brand';

  const logo = document.createElement('span');
  logo.className = 'app-header__logo';
  logo.innerHTML = '<span class="mark" aria-hidden="true">◆</span> financier';

  brand.appendChild(logo);
  header.appendChild(brand);

  // Center — live price
  const center = document.createElement('div');
  center.className = 'app-header__center';

  const priceEl = document.createElement('span');
  priceEl.className = 'num num-hero';
  priceEl.setAttribute('aria-label', `Цена ${DEFAULT_TICKER}`);
  priceEl.textContent = '—';

  center.appendChild(priceEl);
  header.appendChild(center);

  // Right panel — WS status, env badge, action buttons
  const actions = document.createElement('div');
  actions.className = 'app-header__actions';

  // WS status
  const wsStatusEl = document.createElement('span');
  wsStatusEl.className = 'ws-status ws-status--reconnecting';
  const wsDot = document.createElement('span');
  wsDot.className = 'ws-status__dot';
  wsDot.setAttribute('aria-hidden', 'true');
  const wsLabel = document.createElement('span');
  wsLabel.textContent = 'Подключение…';
  wsStatusEl.appendChild(wsDot);
  wsStatusEl.appendChild(wsLabel);

  // Env badge
  const envBadge = document.createElement('span');
  envBadge.className = 'env-badge env-badge--paper';
  envBadge.textContent = 'PAPER';

  // Kill switch
  const killBtn = document.createElement('button');
  killBtn.className = 'btn btn--danger';
  killBtn.setAttribute('data-kill', '');
  killBtn.setAttribute('aria-pressed', 'false');
  killBtn.innerHTML = '<span class="icon" aria-hidden="true">⏻</span><span class="btn-label">Kill switch</span>';

  // Flatten
  const flattenBtn = document.createElement('button');
  flattenBtn.className = 'btn btn--warn';
  flattenBtn.setAttribute('data-flatten', '');
  flattenBtn.innerHTML = '<span class="icon" aria-hidden="true">✕</span><span class="btn-label">Flatten</span>';

  actions.appendChild(wsStatusEl);
  actions.appendChild(envBadge);
  actions.appendChild(killBtn);
  actions.appendChild(flattenBtn);
  header.appendChild(actions);

  // ======================== TABBAR (desktop) ========================
  const tabbar = document.createElement('nav');
  tabbar.className = 'tabbar';
  tabbar.setAttribute('role', 'tablist');
  tabbar.setAttribute('aria-label', 'Основная навигация');

  // ======================== MAIN ========================
  const main = document.createElement('main');
  main.id = 'main';
  main.className = 'app-main';

  // ======================== BOTTOMNAV (mobile) ========================
  const bottomnav = document.createElement('nav');
  bottomnav.className = 'bottomnav';
  bottomnav.setAttribute('role', 'tablist');
  bottomnav.setAttribute('aria-label', 'Мобайл навигация');

  // Mount into the DOM
  shellRoot.appendChild(header);
  shellRoot.appendChild(tabbar);
  shellRoot.appendChild(main);
  shellRoot.appendChild(bottomnav);

  // Initialize navigation (nav.js populates tabbar and bottomnav)
  if (typeof initNav === 'function') {
    initNav(tabbar, bottomnav);
  }

  // ======================== STORE SUBSCRIPTIONS ========================

  // WS status
  unsubs.push(store.subscribe('wsStatus', (status) => {
    const meta = WS_STATUS_META[status] || WS_STATUS_META.down;
    wsStatusEl.className = `ws-status ws-status--${meta.mod}`;
    wsLabel.textContent = meta.label;
    wsStatusEl.setAttribute('aria-label', `Статус WebSocket: ${meta.label}`);
  }));

  // Kill switch — button state
  unsubs.push(store.subscribe('killSwitch', (active) => {
    if (active) {
      killBtn.classList.add('is-active');
      killBtn.setAttribute('aria-pressed', 'true');
    } else {
      killBtn.classList.remove('is-active');
      killBtn.setAttribute('aria-pressed', 'false');
    }
  }));

  // Environment badge
  unsubs.push(store.subscribe('environment', (env) => {
    if (!env) return;
    const mod = (env || 'paper').toLowerCase();
    envBadge.className = `env-badge env-badge--${mod}`;
    envBadge.textContent = (env || 'PAPER').toUpperCase();
  }));

  // Live price
  unsubs.push(store.subscribe('livePrices', (prices) => {
    const price = prices && prices[DEFAULT_TICKER];
    priceEl.textContent = price ? fmtPrice(price) : '—';
  }));

  // ======================== BUTTON HANDLERS ========================

  /**
   * Check WS status before sending a command.
   * If the socket is not open, show a toast and return false.
   * @returns {boolean} — true if the command may be sent
   */
  function _checkWsBeforeSend() {
    if (store.get('wsStatus') !== 'connected') {
      toast.show('Нет связи с сервером — команда не отправлена', { type: 'error' });
      return false;
    }
    return true;
  }

  killBtn.addEventListener('click', () => {
    const current  = store.get('killSwitch');
    const env      = store.get('environment') || '';
    const isLive   = env.toUpperCase() === 'LIVE';
    const nextVal  = !current;

    modal.openConfirm({
      title:       nextVal ? 'Включить Kill switch' : 'Снять Kill switch',
      body:        nextVal
        ? '<p>Kill switch <strong>заблокирует новые входы и доливки</strong>. Открытые позиции останутся до штатного закрытия.</p>'
        : '<p>Kill switch будет <strong>снят</strong>. Торговый движок возобновит новые входы по сигналам.</p>',
      danger:      nextVal,
      liveWarning: isLive,
      confirmText: nextVal ? 'Включить Kill switch' : 'Снять Kill switch',
      onConfirm() {
        if (!_checkWsBeforeSend()) return;
        ws.send({ action: 'SET_KILL_SWITCH', value: nextVal });
      },
    });
  });

  flattenBtn.addEventListener('click', () => {
    const env    = store.get('environment') || '';
    const isLive = env.toUpperCase() === 'LIVE';

    modal.openConfirm({
      title: 'Flatten all positions',
      body:  `<p>Flatten в Этапе A <strong>активирует Kill switch</strong>: блокирует новые входы и доливки, но <strong>не закрывает</strong> уже открытые позиции.</p>
              <p class="t-secondary">Реальное закрытие позиций — на следующей итерации ядра.</p>`,
      danger:      true,
      liveWarning: isLive,
      confirmText: 'Flatten (Kill switch)',
      onConfirm() {
        if (!_checkWsBeforeSend()) return;
        ws.send({ action: 'FLATTEN_ALL_POSITIONS' });
      },
    });
  });

  // ======================== INIT ========================
  // Apply current store values (they may already be set if WS responded quickly)
  const initWsStatus = store.get('wsStatus');
  const initMeta = WS_STATUS_META[initWsStatus] || WS_STATUS_META.connecting;
  wsStatusEl.className = `ws-status ws-status--${initMeta.mod}`;
  wsLabel.textContent  = initMeta.label;

  return {
    mainEl: main,
    cleanup() {
      unsubs.forEach(fn => fn());
    },
  };
}
