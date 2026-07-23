/**
 * Светофор консенсуса QCS: направление, полоса QCS и чипы четырёх кластеров
 * скоров; узел обновляется на месте без пересоздания.
 *
 * QCS consensus traffic light (DESIGN.md §6.9).
 * Signature: createTrafficLight({ direction, qcs, scores? })
 *   → { el: HTMLElement, update(data): void }.
 * direction — 'LONG'|'SHORT'|'NEUTRAL'; qcs — Quantum Consensus Score (0..1);
 * scores — { s_micro, s_vol, s_deriv, s_ai } cluster scores (strings or null).
 * QCS_THRESHOLD = 0.65 is drawn as a dashed marker on the bar via CSS ::after.
 *
 * Anatomy:
 *   .consensus.consensus--{long|short|neutral}
 *     .consensus__dir              — LONG/SHORT/NEUTRAL text
 *     .consensus__qcs
 *       .consensus__bar
 *         span[style="width:X%"]   — fill
 *       .num.consensus__qcs-val    — numeric QCS value
 *     .consensus__scores
 *       .score-chip × 4
 *         .score-chip__label
 *         .score-chip__val.num.num--{up|down|neutral}
 *
 * רמזור קונצנזוס QCS: כיוון, פס QCS וארבעה צ'יפים של אשכולות ניקוד; האלמנט
 * מתעדכן במקום ללא יצירה מחדש.
 */

import { dash, fmtNum } from '/src/core/format.js';

const SCORE_LABELS = {
  s_micro: 'micro',
  s_vol:   'vol',
  s_deriv: 'deriv',
  s_ai:    'ai',
};

/**
 * Map a direction to its CSS modifier.
 * @param {string} dir
 * @returns {string}
 */
function _dirMod(dir) {
  if (!dir) return 'neutral';
  const d = dir.toUpperCase();
  if (d === 'LONG')  return 'long';
  if (d === 'SHORT') return 'short';
  return 'neutral';
}

/**
 * CSS class carrying the sign color for a numeric score.
 * @param {string|number|null} v
 * @returns {string}
 */
function _scoreClass(v) {
  if (v === null || v === undefined || v === '') return 'num--neutral';
  const n = Number(v);
  if (isNaN(n) || n === 0) return 'num--neutral';
  return n > 0 ? 'num--up' : 'num--down';
}

/**
 * Create the consensus traffic light.
 *
 * @param {{ direction?: string, qcs?: string|number, scores?: object }} data
 * @returns {{ el: HTMLElement, update: function({ direction?, qcs?, scores? }): void }}
 */
export function createTrafficLight(data = {}) {
  const { direction = 'NEUTRAL', qcs = 0, scores = {} } = data;

  // Root
  const root = document.createElement('div');
  root.className = `consensus consensus--${_dirMod(direction)}`;

  // Direction
  const dirEl = document.createElement('span');
  dirEl.className = 'consensus__dir';
  dirEl.textContent = direction || 'NEUTRAL';

  // QCS block
  const qcsWrap = document.createElement('div');
  qcsWrap.className = 'consensus__qcs';

  const barWrap = document.createElement('div');
  barWrap.className = 'consensus__bar';

  const barFill = document.createElement('span');
  const pct = Math.min(100, Math.max(0, Number(qcs) * 100));
  barFill.style.width = `${isNaN(pct) ? 0 : pct}%`;

  barWrap.appendChild(barFill);

  const qcsVal = document.createElement('span');
  qcsVal.className = 'num consensus__qcs-val';
  qcsVal.textContent = dash(fmtNum(qcs, { decimals: 2 }));

  qcsWrap.appendChild(barWrap);
  qcsWrap.appendChild(qcsVal);

  // Score cluster chips
  const scoresWrap = document.createElement('div');
  scoresWrap.className = 'consensus__scores';

  const scoreEls = {};
  for (const [key, label] of Object.entries(SCORE_LABELS)) {
    const chip = document.createElement('div');
    chip.className = 'score-chip';

    const chipLabel = document.createElement('span');
    chipLabel.className = 'score-chip__label';
    chipLabel.textContent = label;

    const chipVal = document.createElement('span');
    const rawVal = scores[key] ?? null;
    chipVal.className = `score-chip__val num ${_scoreClass(rawVal)}`;
    chipVal.textContent = dash(rawVal !== null ? fmtNum(rawVal, { decimals: 2, signed: true }) : null);

    chip.appendChild(chipLabel);
    chip.appendChild(chipVal);
    scoresWrap.appendChild(chip);
    scoreEls[key] = chipVal;
  }

  root.appendChild(dirEl);
  root.appendChild(qcsWrap);
  root.appendChild(scoresWrap);

  /**
   * Update the traffic light in place without recreating the node.
   * @param {{ direction?: string, qcs?: string|number, scores?: object }} next
   */
  function update(next = {}) {
    if (next.direction !== undefined) {
      const mod = _dirMod(next.direction);
      root.className = `consensus consensus--${mod}`;
      dirEl.textContent = next.direction || 'NEUTRAL';
    }
    if (next.qcs !== undefined) {
      const p = Math.min(100, Math.max(0, Number(next.qcs) * 100));
      barFill.style.width = `${isNaN(p) ? 0 : p}%`;
      qcsVal.textContent = dash(fmtNum(next.qcs, { decimals: 2 }));
    }
    if (next.scores !== undefined) {
      for (const [key, el] of Object.entries(scoreEls)) {
        const rv = next.scores[key] ?? null;
        el.className = `score-chip__val num ${_scoreClass(rv)}`;
        el.textContent = dash(rv !== null ? fmtNum(rv, { decimals: 2, signed: true }) : null);
      }
    }
  }

  return { el: root, update };
}
