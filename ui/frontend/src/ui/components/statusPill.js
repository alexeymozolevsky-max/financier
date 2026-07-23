/**
 * Пилюля статуса позиции или ордера; неизвестный статус получает нейтральное
 * оформление.
 *
 * Status pill for positions and orders (DESIGN.md §6.6).
 * Signature: createStatusPill(status) → HTMLElement.
 * Position statuses: ACCUMULATING, OPEN, TRAILING, CLOSED, LIQUIDATED.
 * Order statuses: PENDING, OPEN, PARTIAL, FILLED, CANCELED, REJECTED, TIMEOUT.
 * An unknown status falls back to the status-pill--unknown class.
 *
 * תגית (pill) של סטטוס פוזיציה או הזמנה; סטטוס לא מוכר מקבל עיצוב נייטרלי.
 */

/** Status → CSS modifier mapping */
const STATUS_CLASS = {
  // Positions
  ACCUMULATING: 'accumulating',
  OPEN:         'open',
  TRAILING:     'trailing',
  CLOSED:       'closed',
  LIQUIDATED:   'liquidated',
  // Orders
  PENDING:      'pending',
  PARTIAL:      'partial',
  FILLED:       'filled',
  CANCELED:     'canceled',
  REJECTED:     'rejected',
  TIMEOUT:      'rejected', // TIMEOUT is grouped with rejected (DESIGN.md)
};

/**
 * @param {string|null} status
 * @returns {HTMLElement}
 */
export function createStatusPill(status) {
  const span = document.createElement('span');
  const key  = status ? status.toUpperCase() : '';
  const mod  = STATUS_CLASS[key] || 'unknown';
  span.className = `status-pill status-pill--${mod}`;
  span.textContent = status ?? '—';
  return span;
}
