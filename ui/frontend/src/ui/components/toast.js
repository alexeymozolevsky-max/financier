/**
 * toast.js — система всплывающих уведомлений (тостов): статусные сообщения
 * о результатах команд и событиях терминала.
 *
 * toast.js — toast notification system (DESIGN.md §6.16). Renders
 * <div class="toast toast--{type}" role="status"> with an icon, a body
 * (title + optional detail) and a close button into the #toast-stack
 * container (aria-live="polite", declared in index.html); error toasts use
 * role="alert" instead of "status". Usage:
 *   import { toast } from '/src/ui/components/toast.js';
 *   toast.show('Kill switch включён', { type: 'success', detail: 'Новые входы заблокированы' });
 * initWsListeners() subscribes to the ws:command_ack / ws:command_error events
 * dispatched by ws.js. Exports `toast` with { show, initWsListeners }.
 *
 * toast.js — מערכת התראות קופצות (toasts): הודעות סטטוס על תוצאות פקודות
 * ואירועים בטרמינל.
 */

const ICONS = {
  success: '✓',
  error:   '✕',
  warn:    '⚠',
  info:    'ℹ',
};

const AUTO_HIDE_MS = 4000;

/** Resolve the toast container element. */
function _getStack() {
  return document.getElementById('toast-stack');
}

/**
 * Show a toast.
 *
 * @param {string} message  main text
 * @param {{ type?: 'success'|'error'|'warn'|'info', detail?: string, duration?: number }} [opts]
 */
function show(message, opts = {}) {
  const { type = 'info', detail, duration = AUTO_HIDE_MS } = opts;
  const stack = _getStack();
  if (!stack) return;

  const toast = document.createElement('div');
  toast.className = `toast toast--${type}`;
  // error uses role="alert" (assertive); other types use "status" (polite)
  toast.setAttribute('role', type === 'error' ? 'alert' : 'status');

  const icon = document.createElement('span');
  icon.className = 'toast__icon';
  icon.textContent = ICONS[type] ?? 'ℹ';
  icon.setAttribute('aria-hidden', 'true');

  const body = document.createElement('div');
  body.className = 'toast__body';

  const strong = document.createElement('strong');
  strong.textContent = message; // textContent guards against XSS

  body.appendChild(strong);

  if (detail) {
    const sub = document.createElement('span');
    sub.textContent = detail;
    body.appendChild(sub);
  }

  const closeBtn = document.createElement('button');
  closeBtn.className = 'toast__close btn btn--icon btn--ghost';
  closeBtn.setAttribute('aria-label', 'Закрыть уведомление');
  closeBtn.textContent = '×';

  toast.appendChild(icon);
  toast.appendChild(body);
  toast.appendChild(closeBtn);

  stack.appendChild(toast);

  // Dismiss with exit animation
  const dismiss = () => {
    toast.classList.add('is-leaving');
    toast.addEventListener('animationend', () => toast.remove(), { once: true });
    // Fallback: remove after 400ms if the animation never fires
    setTimeout(() => toast.isConnected && toast.remove(), 400);
  };

  closeBtn.addEventListener('click', dismiss);

  // Auto-hide
  if (duration > 0) {
    setTimeout(dismiss, duration);
  }
}

/**
 * Install WS event listeners for command results (command_ack / command_error).
 * Call once from app.js.
 */
function initWsListeners() {
  window.addEventListener('ws:command_ack', (/** @type {CustomEvent} */ e) => {
    const { action, value } = e.detail ?? {};
    let msg = 'Команда выполнена';
    if (action === 'SET_KILL_SWITCH') {
      msg = value ? 'Kill switch включён' : 'Kill switch снят';
    } else if (action === 'FLATTEN_ALL_POSITIONS') {
      msg = 'Flatten: kill switch активирован';
    }
    show(msg, { type: 'success' });
  });

  window.addEventListener('ws:command_error', (/** @type {CustomEvent} */ e) => {
    const { error } = e.detail ?? {};
    let detail = '';
    if (error === 'commands_disabled') detail = 'Команды отключены (BFF_ALLOW_COMMANDS=0)';
    else if (error === 'unknown_action') detail = 'Неизвестная команда';
    show('Ошибка команды', { type: 'error', detail });
  });
}

export const toast = { show, initWsListeners };
