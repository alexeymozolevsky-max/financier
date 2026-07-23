/**
 * KPI-карточка терминала: подпись, отформатированное значение, опциональная
 * дельта, тональность и спарклайн; узел обновляется на месте без пересоздания.
 *
 * KPI card component (.kpi, DESIGN.md §6.4).
 * Signature: createKpiCard({ label, value, sub?, tone?, spark? }) → HTMLElement.
 * label — caption (e.g. 'Realized PnL'); value — the main figure, pre-formatted
 * via format.js; sub — optional delta/caption below the value; tone — one of
 * 'up'|'down'|'accent'|'neutral', drives the left accent stripe and value color;
 * spark — optional sparkline SVG mounted into .kpi__spark. The returned element
 * exposes update() for in-place refresh of value/sub/tone.
 *
 * כרטיס KPI של הטרמינל: תווית, ערך מעוצב, דלתא אופציונלית, גוון וספארקליין;
 * האלמנט מתעדכן במקום ללא יצירה מחדש.
 */

/**
 * @param {{ label: string, value: string, sub?: string, tone?: string, spark?: SVGElement|null }} opts
 * @returns {HTMLElement}
 */
export function createKpiCard({ label, value, sub, tone, spark }) {
  const article = document.createElement('article');
  article.className = `kpi${tone ? ` kpi--${tone}` : ''}`;

  const labelEl = document.createElement('span');
  labelEl.className = 'kpi__label t-label';
  labelEl.textContent = label;

  const valueEl = document.createElement('span');
  // Tone modifier: num--up / num--down / num--neutral; 'accent' adds none
  const numMod = tone && tone !== 'accent' ? ` num--${tone}` : '';
  valueEl.className = `kpi__value num num-xl${numMod}`;
  valueEl.textContent = value;

  article.appendChild(labelEl);
  article.appendChild(valueEl);

  if (sub) {
    const subEl = document.createElement('span');
    subEl.className = `kpi__delta num${numMod}`;
    subEl.textContent = sub;
    article.appendChild(subEl);
  }

  if (spark) {
    const sparkWrap = document.createElement('div');
    sparkWrap.className = 'kpi__spark';
    sparkWrap.appendChild(spark);
    article.appendChild(sparkWrap);
  }

  /**
   * Update the value, caption, and tone in place without recreating the node.
   * @param {{ value?: string, sub?: string, tone?: string }} next
   */
  article.update = function({ value: nextVal, sub: nextSub, tone: nextTone } = {}) {
    if (nextVal !== undefined) {
      const mod = nextTone && nextTone !== 'accent' ? ` num--${nextTone}` : '';
      valueEl.className = `kpi__value num num-xl${mod}`;
      valueEl.textContent = nextVal;
    }
    if (nextSub !== undefined) {
      const existingSub = article.querySelector('.kpi__delta');
      if (existingSub) {
        existingSub.textContent = nextSub;
      }
    }
    if (nextTone !== undefined) {
      article.className = `kpi kpi--${nextTone}`;
    }
  };

  return article;
}
