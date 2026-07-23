/**
 * configForm.js — schema-driven рендерер формы рантайм-конфига без фреймворков:
 * строит контролы по самоописываемой схеме, сгруппированные по группам;
 * используется вкладками «Настройки» и «Бэктест» — новый рычаг движка
 * автоматически появляется в обоих местах.
 *
 * configForm.js — schema-driven runtime-config form renderer, framework-free.
 * Builds controls from the self-describing schema (GET /api/config → schema),
 * grouped by the `group` field: bool → toggle checkbox, enum → <select>,
 * int/decimal → number input (min/max/step from the schema),
 * instruments → per-ticker sub-table (item_fields). Shared by the Settings and
 * Backtest tabs — a single renderer, so a new engine lever automatically shows
 * up in both. Exports buildConfigForm(schema, values) → { element, collect() }:
 * element is the form DOM node (insert into a container); collect() returns a
 * {field: value} dict (+ instruments {ticker: {field: value}}); numbers are
 * returned as strings — the BFF validates/coerces them against the schema.
 *
 * configForm.js — רנדרר טופס קונפיגורציית ריצה מבוסס סכימה, ללא frameworks:
 * בונה פקדים לפי סכימה מתארת-עצמה בקיבוץ לפי קבוצות; משמש את לשוניות ההגדרות
 * וה-Backtest — פרמטר חדש במנוע מופיע אוטומטית בשתיהן.
 */

function _row(labelText, controlEl, helpText) {
  const row = document.createElement('div');
  row.className = 'form-row';

  const label = document.createElement('label');
  label.className = 't-label';
  label.textContent = labelText;
  row.appendChild(label);
  row.appendChild(controlEl);

  if (helpText) {
    const hint = document.createElement('span');
    hint.className = 't-caption t-muted';
    hint.textContent = helpText;
    row.appendChild(hint);
  }
  return row;
}

function _control(entry, value) {
  const t = entry.type;

  if (t === 'bool') {
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.className = 'cfg-toggle';
    input.checked = value === true || value === 'true';
    input.dataset.key = entry.key;
    input.dataset.ctype = 'bool';
    return input;
  }

  if (t === 'enum') {
    const select = document.createElement('select');
    select.className = 'field';
    select.dataset.key = entry.key;
    select.dataset.ctype = 'enum';
    for (const ev of (entry.enum || [])) {
      const opt = document.createElement('option');
      opt.value = ev;
      opt.textContent = ev;
      if (String(value) === ev) opt.selected = true;
      select.appendChild(opt);
    }
    return select;
  }

  // int / decimal
  const input = document.createElement('input');
  input.type = 'number';
  input.className = 'field field--num';
  input.dataset.key = entry.key;
  input.dataset.ctype = t;
  if (entry.min !== undefined) input.min = String(entry.min);
  if (entry.max !== undefined) input.max = String(entry.max);
  if (entry.step !== undefined) input.step = String(entry.step);
  input.value = value != null ? String(value) : '';
  return input;
}

function _buildInstrumentsTable(entry, instValues) {
  const wrap = document.createElement('div');
  wrap.className = 'cfg-instr';

  if (entry.help) {
    const caption = document.createElement('p');
    caption.className = 't-caption t-muted';
    caption.textContent = entry.help;
    wrap.appendChild(caption);
  }

  const table = document.createElement('table');
  table.className = 'cfg-instr-table';

  const thead = document.createElement('thead');
  const trh = document.createElement('tr');
  const th0 = document.createElement('th');
  th0.textContent = 'Тикер';
  trh.appendChild(th0);
  for (const f of (entry.item_fields || [])) {
    const th = document.createElement('th');
    th.textContent = f.label;
    trh.appendChild(th);
  }
  thead.appendChild(trh);
  table.appendChild(thead);

  const tbody = document.createElement('tbody');
  for (const ticker of Object.keys(instValues || {})) {
    const tr = document.createElement('tr');
    const td0 = document.createElement('td');
    td0.textContent = ticker;
    tr.appendChild(td0);
    for (const f of (entry.item_fields || [])) {
      const td = document.createElement('td');
      const input = document.createElement('input');
      input.type = 'number';
      input.className = 'field field--num';
      if (f.min !== undefined) input.min = String(f.min);
      if (f.max !== undefined) input.max = String(f.max);
      if (f.step !== undefined) input.step = String(f.step);
      const rowVals = instValues[ticker] || {};
      input.value = rowVals[f.key] != null ? String(rowVals[f.key]) : '';
      input.dataset.instTicker = ticker;
      input.dataset.instField = f.key;
      td.appendChild(input);
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
  return wrap;
}

/**
 * @param {Array} schema — array of schema entries (key, group, label, type, ...)
 * @param {object} values — current values {field: value}
 * @returns {{ element: HTMLElement, collect: () => object }}
 */
export function buildConfigForm(schema, values) {
  const root = document.createElement('div');
  const safeValues = values || {};

  // Group while preserving the order in which groups appear in the schema.
  const groups = {};
  const order = [];
  for (const entry of schema) {
    if (!groups[entry.group]) {
      groups[entry.group] = [];
      order.push(entry.group);
    }
    groups[entry.group].push(entry);
  }

  for (const groupName of order) {
    const panel = document.createElement('section');
    panel.className = 'panel cfg-group';

    const head = document.createElement('header');
    head.className = 'panel__head';
    const title = document.createElement('h2');
    title.className = 'panel__title';
    title.textContent = groupName;
    head.appendChild(title);
    panel.appendChild(head);

    const body = document.createElement('div');
    body.className = 'panel__body';

    const grid = document.createElement('div');
    grid.className = 'form-grid';

    for (const entry of groups[groupName]) {
      if (entry.type === 'instruments') {
        body.appendChild(_buildInstrumentsTable(entry, safeValues[entry.key]));
        continue;
      }
      const control = _control(entry, safeValues[entry.key]);
      grid.appendChild(_row(entry.label, control, entry.help));
    }
    if (grid.children.length) body.insertBefore(grid, body.firstChild);

    panel.appendChild(body);
    root.appendChild(panel);
  }

  function collect() {
    const out = {};
    // Scalar fields (instruments inputs are tagged data-inst-* and excluded here).
    root.querySelectorAll('[data-key]').forEach((el) => {
      const key = el.dataset.key;
      const ct = el.dataset.ctype;
      if (ct === 'bool') out[key] = el.checked;
      else out[key] = el.value; // enum: string; numbers: strings (BFF coerces)
    });
    // Per-ticker thresholds.
    const inst = {};
    root.querySelectorAll('[data-inst-ticker]').forEach((el) => {
      const ticker = el.dataset.instTicker;
      const field = el.dataset.instField;
      if (!inst[ticker]) inst[ticker] = {};
      if (el.value !== '') inst[ticker][field] = el.value;
    });
    if (Object.keys(inst).length) out.instruments = inst;
    return out;
  }

  return { element: root, collect };
}
