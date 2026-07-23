/**
 * Лёгкий inline-SVG спарклайн без внешних зависимостей: линия с полупрозрачной
 * заливкой; рост или падение определяется сравнением первого и последнего значения.
 *
 * Lightweight inline-SVG sparkline with no external dependencies.
 * Signature: createSparkline(values, { w?, h?, color? }) → SVGElement, where
 * values is an array of at least 2 numbers, w/h are the SVG size in px
 * (default 80×32) and color is the stroke color (default '#38bdf8' = --accent).
 * Renders a line plus a translucent fill (path.spark-line + path.spark-area).
 * The trend is derived from the first vs last value and exposed as is-up /
 * is-down classes on the SVG root for CSS styling (see DESIGN.md).
 * XSS-safe: SVG attributes only, no innerHTML.
 *
 * ספארקליין SVG מוטבע וקל משקל ללא תלויות חיצוניות: קו עם מילוי שקוף למחצה;
 * מגמת עלייה או ירידה נקבעת לפי השוואת הערך הראשון לערך האחרון.
 */

const SVG_NS = 'http://www.w3.org/2000/svg';

/**
 * @param {number[]} values
 * @param {{ w?: number, h?: number, color?: string }} [opts]
 * @returns {SVGElement}
 */
export function createSparkline(values, opts = {}) {
  const { w = 80, h = 32, color = 'var(--accent, #38bdf8)' } = opts;

  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
  svg.setAttribute('width', String(w));
  svg.setAttribute('height', String(h));
  svg.setAttribute('aria-hidden', 'true');
  svg.className.baseVal = 'sparkline';

  // Drop non-numeric entries
  const nums = (values || []).map(Number).filter(v => !isNaN(v));

  if (nums.length < 2) {
    // Not enough data — render a flat line
    const line = document.createElementNS(SVG_NS, 'line');
    line.setAttribute('x1', '0');
    line.setAttribute('y1', String(h / 2));
    line.setAttribute('x2', String(w));
    line.setAttribute('y2', String(h / 2));
    line.setAttribute('stroke', 'var(--text-muted, #64748b)');
    line.setAttribute('stroke-width', '1');
    svg.appendChild(line);
    return svg;
  }

  const min = Math.min(...nums);
  const max = Math.max(...nums);
  const range = max - min || 1; // avoid division by zero

  const pad = 2; // vertical padding from the edges
  const usableH = h - pad * 2;
  const stepX = w / (nums.length - 1);

  /**
   * Map an index/value pair to an SVG point.
   * @param {number} i
   * @param {number} v
   * @returns {[number, number]}
   */
  function point(i, v) {
    const x = i * stepX;
    const y = pad + usableH - ((v - min) / range) * usableH;
    return [x, y];
  }

  // Build the polyline path data
  const pts = nums.map((v, i) => point(i, v));
  const linePath = pts
    .map(([x, y], i) => `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`)
    .join(' ');

  // Build the fill path data (area under the line)
  const [firstX, firstY] = pts[0];
  const [lastX]          = pts[pts.length - 1];
  const areaPath = `${linePath} L${lastX.toFixed(1)},${(h - pad).toFixed(1)} L${firstX.toFixed(1)},${(h - pad).toFixed(1)} Z`;

  // Trend (up/down) from the first vs last value
  const isUp = nums[nums.length - 1] >= nums[0];
  svg.classList.add(isUp ? 'is-up' : 'is-down');

  // Trend-dependent colors via CSS variables from tokens.css
  const lineColor   = isUp ? 'var(--up, #10b981)' : 'var(--down, #ef4444)';
  const areaColor   = isUp ? 'var(--up-soft, rgba(16,185,129,0.12))' : 'var(--down-soft, rgba(239,68,68,0.12))';
  const actualColor = color === 'var(--accent, #38bdf8)' ? lineColor : color;

  // Area fill
  const area = document.createElementNS(SVG_NS, 'path');
  area.setAttribute('d', areaPath);
  area.setAttribute('fill', areaColor);
  area.className.baseVal = 'spark-area';

  // Line
  const line = document.createElementNS(SVG_NS, 'path');
  line.setAttribute('d', linePath);
  line.setAttribute('fill', 'none');
  line.setAttribute('stroke', actualColor);
  line.setAttribute('stroke-width', '1.5');
  line.setAttribute('stroke-linecap', 'round');
  line.setAttribute('stroke-linejoin', 'round');
  line.className.baseVal = 'spark-line';

  svg.appendChild(area);
  svg.appendChild(line);

  return svg;
}
