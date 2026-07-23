/**
 * Пилюля направления сделки: BUY/LONG — зелёная, SELL/SHORT — красная,
 * иначе нейтральная.
 *
 * Trade direction pill (DESIGN.md §6.6).
 * Signature: createDirectionPill(direction) → HTMLElement.
 * BUY/LONG → .pill--solid-up (green); SELL/SHORT → .pill--solid-down (red);
 * anything else → plain neutral .pill.
 *
 * תגית (pill) של כיוון העסקה: BUY/LONG בירוק, SELL/SHORT באדום, וכל ערך אחר
 * נייטרלי.
 */

const UP_VALUES   = new Set(['BUY', 'LONG']);
const DOWN_VALUES = new Set(['SELL', 'SHORT']);

/**
 * @param {string|null} direction
 * @returns {HTMLElement}
 */
export function createDirectionPill(direction) {
  const span = document.createElement('span');
  const key  = direction ? direction.toUpperCase() : '';
  let mod = '';
  if (UP_VALUES.has(key))   mod = 'solid-up';
  else if (DOWN_VALUES.has(key)) mod = 'solid-down';

  span.className = `pill${mod ? ` pill--${mod}` : ''}`;
  span.textContent = direction ?? '—';
  return span;
}
