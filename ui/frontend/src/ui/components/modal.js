/**
 * modal.js — модальное окно с двойным подтверждением критических действий:
 * ловушка фокуса, закрытие по Esc, возврат фокуса на элемент-инициатор.
 *
 * modal.js — confirmation modal with a two-step confirm flow (DESIGN.md §6.17,
 * CONTRACT §10). Anatomy: .modal-overlay[data-open] > .modal[role=dialog][aria-modal=true]
 * containing .modal__danger-banner (liveWarning only), .modal__head, .modal__body
 * and .modal__foot. The first click on the confirm button switches it into a
 * "confirm again" state; the second click invokes onConfirm(). A11y: Tab/Shift+Tab
 * focus trap inside the dialog, Esc closes, focus moves to the first interactive
 * element on open and returns to the initiating element on close; the background
 * gets aria-hidden on #app-shell-root (inert is unavailable in older browsers).
 * Exports `modal` with { openConfirm, close }.
 *
 * modal.js — חלון מודאלי עם אישור דו-שלבי לפעולות קריטיות: מלכודת פוקוס,
 * סגירה ב-Esc והחזרת הפוקוס לאלמנט שפתח את החלון.
 */

let _activeOverlay   = null;
let _focusReturnEl   = null;
let _escHandler      = null;
let _focusTrapHandler = null;

/** Collect focusable elements inside the container. */
function _getFocusable(container) {
  return Array.from(
    container.querySelectorAll(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )
  ).filter(el => !el.closest('[aria-hidden="true"]'));
}

/** Dismiss the active modal without invoking onConfirm. */
function _close() {
  if (!_activeOverlay) return;

  const overlay = _activeOverlay;
  _activeOverlay = null;

  // Detach handlers
  if (_escHandler)       window.removeEventListener('keydown', _escHandler);
  if (_focusTrapHandler) overlay.removeEventListener('keydown', _focusTrapHandler);
  _escHandler = null;
  _focusTrapHandler = null;

  // Unhide the main content for screen readers
  const appRoot = document.getElementById('app-shell-root');
  if (appRoot) appRoot.removeAttribute('aria-hidden');

  // Animate out, then remove the overlay from the DOM
  overlay.classList.add('is-leaving');
  overlay.addEventListener('animationend', () => overlay.remove(), { once: true });
  setTimeout(() => overlay.isConnected && overlay.remove(), 300);

  // Restore focus to the initiating element
  if (_focusReturnEl && typeof _focusReturnEl.focus === 'function') {
    _focusReturnEl.focus();
  }
  _focusReturnEl = null;
}

/**
 * Open a confirmation modal with a two-step confirm flow.
 *
 * @param {{
 *   title: string,
 *   body: string|HTMLElement,
 *   danger?: boolean,
 *   liveWarning?: boolean,
 *   confirmText?: string,
 *   onConfirm: function(): void
 * }} opts
 *
 * opts.liveWarning — show the red LIVE-trading banner (real-money warning; CONTRACT §10, DESIGN.md §6.17)
 * opts.danger      — confirm button uses .btn--danger (otherwise .btn--warn)
 *
 * IMPORTANT: opts.body must be trusted static HTML from application code ONLY.
 * NEVER pass backend data or user input here — a string body is injected via
 * innerHTML (to support <strong>, <p>, etc.). An HTMLElement body is inserted
 * with appendChild (safe).
 */
function openConfirm(opts) {
  const {
    title,
    body,
    danger      = false,
    liveWarning = false,
    confirmText = 'Подтвердить',
    onConfirm,
  } = opts;

  // Close the previous modal, if any
  if (_activeOverlay) _close();

  // Remember the element to restore focus to
  _focusReturnEl = document.activeElement;

  // --- Build the markup ---
  const overlay = document.createElement('div');
  overlay.className = 'modal-overlay';
  overlay.setAttribute('data-open', '');

  const dialog = document.createElement('div');
  dialog.className = 'modal';
  dialog.setAttribute('role', 'dialog');
  dialog.setAttribute('aria-modal', 'true');
  dialog.setAttribute('aria-labelledby', 'modal-title');

  // LIVE-trading danger banner (real money)
  if (liveWarning) {
    const banner = document.createElement('div');
    banner.className = 'modal__danger-banner';
    const icon = document.createElement('span');
    icon.className = 'icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = '⚠';
    banner.appendChild(icon);
    banner.append(' БОЕВОЙ КОНТУР — реальные деньги');
    dialog.appendChild(banner);
  }

  // Header
  const head = document.createElement('header');
  head.className = 'modal__head';

  const titleEl = document.createElement('h2');
  titleEl.id = 'modal-title';
  titleEl.className = 'modal__title';
  titleEl.textContent = title; // textContent guards against XSS

  const closeBtn = document.createElement('button');
  closeBtn.className = 'modal__close btn btn--icon btn--ghost';
  closeBtn.setAttribute('aria-label', 'Закрыть');
  closeBtn.textContent = '×';
  closeBtn.addEventListener('click', _close);

  head.appendChild(titleEl);
  head.appendChild(closeBtn);

  // Body
  const bodyEl = document.createElement('div');
  bodyEl.className = 'modal__body';
  // An HTMLElement body is inserted with appendChild (XSS-safe).
  // A string body goes through innerHTML, which is acceptable ONLY for
  // static application markup (never backend data or user input).
  if (body instanceof HTMLElement) {
    bodyEl.appendChild(body);
  } else {
    bodyEl.innerHTML = body;
  }

  // Footer: Cancel + Confirm (two-step confirm)
  const foot = document.createElement('footer');
  foot.className = 'modal__foot';

  const cancelBtn = document.createElement('button');
  cancelBtn.className = 'btn btn--ghost';
  cancelBtn.textContent = 'Отмена';
  cancelBtn.addEventListener('click', _close);

  const confirmBtnClass = danger ? 'btn btn--danger' : 'btn btn--warn';
  const confirmBtn = document.createElement('button');
  confirmBtn.className = confirmBtnClass;
  confirmBtn.textContent = confirmText;

  // Two-step confirmation counter
  let _confirmStep = 0;
  confirmBtn.addEventListener('click', () => {
    _confirmStep++;
    if (_confirmStep === 1) {
      // First click — warn
      confirmBtn.textContent = 'Нажмите ещё раз для подтверждения';
      confirmBtn.classList.add('is-pending-confirm');
      // Reset after 5s if the second click never comes
      setTimeout(() => {
        if (_confirmStep === 1) {
          _confirmStep = 0;
          confirmBtn.textContent = confirmText;
          confirmBtn.classList.remove('is-pending-confirm');
        }
      }, 5000);
    } else {
      // Second click — execute
      _close();
      try {
        onConfirm();
      } catch (err) {
        console.error('[modal] Ошибка в onConfirm:', err);
      }
    }
  });

  foot.appendChild(cancelBtn);
  foot.appendChild(confirmBtn);

  dialog.appendChild(head);
  dialog.appendChild(bodyEl);
  dialog.appendChild(foot);

  // Click on the overlay outside the modal closes it
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) _close();
  });

  overlay.appendChild(dialog);
  document.body.appendChild(overlay);
  _activeOverlay = overlay;

  // Hide the main content from screen readers
  const appRoot = document.getElementById('app-shell-root');
  if (appRoot) appRoot.setAttribute('aria-hidden', 'true');

  // Esc closes the modal
  _escHandler = (e) => {
    if (e.key === 'Escape') _close();
  };
  window.addEventListener('keydown', _escHandler);

  // Focus trap: Tab / Shift+Tab cycles within the dialog
  _focusTrapHandler = (e) => {
    if (e.key !== 'Tab') return;
    const focusable = _getFocusable(dialog);
    if (focusable.length === 0) { e.preventDefault(); return; }
    const first = focusable[0];
    const last  = focusable[focusable.length - 1];
    if (e.shiftKey) {
      if (document.activeElement === first) { e.preventDefault(); last.focus(); }
    } else {
      if (document.activeElement === last)  { e.preventDefault(); first.focus(); }
    }
  };
  overlay.addEventListener('keydown', _focusTrapHandler);

  // Move focus to the first interactive element of the modal
  requestAnimationFrame(() => {
    const focusable = _getFocusable(dialog);
    if (focusable.length > 0) focusable[0].focus();
  });
}

export const modal = { openConfirm, close: _close };
