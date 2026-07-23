/**
 * dataTable.js — универсальный компонент таблицы данных с адаптивным
 * мобильным представлением в виде карточек.
 *
 * dataTable.js — generic data table with a mobile card view (DESIGN.md §6.5, §7).
 * Signature: createDataTable({ columns, rows, rowKey?, onRowClick?, emptyText? })
 * → { el: HTMLElement, update(rows): void }. Column spec: { key, label, align?,
 * render? } — align 'right' adds .col-num; render(value, row) may return a
 * string (inserted via textContent) or an HTMLElement (appendChild). Responsive:
 * desktop (≥768px) renders <table class="dt dt--zebra">, mobile (<768px) renders
 * a .record-list of .record-card; both are always built and CSS
 * .show-mobile / .show-desktop toggles visibility. XSS safety: row data is
 * inserted ONLY via textContent or appendChild — innerHTML is never used for
 * backend data.
 *
 * dataTable.js — רכיב טבלת נתונים גנרי עם תצוגת כרטיסים רספונסיבית למובייל;
 * הכנסת נתונים בטוחה בלבד (ללא innerHTML לנתוני backend).
 */

import { dash } from '/src/core/format.js';

/**
 * @param {{
 *   columns: Array<{ key: string, label: string, align?: string, render?: function }>,
 *   rows: Array<object>,
 *   rowKey?: string,
 *   onRowClick?: function(object): void,
 *   emptyText?: string
 * }} opts
 * @returns {{ el: HTMLElement, update: function(Array<object>): void }}
 */
export function createDataTable({ columns, rows = [], rowKey, onRowClick, emptyText = 'Нет данных' }) {
  const wrapper = document.createElement('div');
  wrapper.className = 'data-table-wrapper';

  // --- Desktop table ---
  const tableScroll = document.createElement('div');
  tableScroll.className = 'table-scroll show-desktop';
  tableScroll.setAttribute('tabindex', '0');
  tableScroll.setAttribute('role', 'region');
  tableScroll.setAttribute('aria-label', 'Таблица данных');

  const table = document.createElement('table');
  table.className = 'dt dt--zebra';

  const thead = document.createElement('thead');
  const headerRow = document.createElement('tr');
  for (const col of columns) {
    const th = document.createElement('th');
    if (col.align === 'right') th.className = 'col-num';
    if (col.align === 'right') th.setAttribute('aria-label', col.label);
    th.textContent = col.label;
    headerRow.appendChild(th);
  }
  thead.appendChild(headerRow);
  table.appendChild(thead);

  const tbody = document.createElement('tbody');
  table.appendChild(tbody);
  tableScroll.appendChild(table);

  // --- Mobile card list ---
  const mobileList = document.createElement('div');
  mobileList.className = 'record-list show-mobile';

  wrapper.appendChild(tableScroll);
  wrapper.appendChild(mobileList);

  // --- Safe cell renderer ---
  /**
   * @param {*} value  raw cell value
   * @param {object} row  full data row
   * @param {{ key: string, render?: function }} col
   * @returns {HTMLElement}
   */
  function _renderCell(value, row, col) {
    if (typeof col.render === 'function') {
      const result = col.render(value, row);
      if (result instanceof HTMLElement || result instanceof SVGElement) {
        const td = document.createElement('td');
        if (col.align === 'right') td.className = 'col-num';
        td.appendChild(result);
        return td;
      }
      // String result goes through textContent
      const td = document.createElement('td');
      if (col.align === 'right') td.className = 'col-num';
      td.textContent = String(result ?? '—');
      return td;
    }
    const td = document.createElement('td');
    if (col.align === 'right') td.className = 'col-num';
    td.textContent = dash(value);
    return td;
  }

  // --- Render all rows ---
  function _renderRows(data) {
    tbody.innerHTML = '';
    mobileList.innerHTML = '';

    if (!data || data.length === 0) {
      // Empty state — table
      const emptyRow = document.createElement('tr');
      const emptyTd  = document.createElement('td');
      emptyTd.setAttribute('colspan', String(columns.length));
      const emptyDiv = document.createElement('div');
      emptyDiv.className = 'dt-empty';
      emptyDiv.textContent = emptyText;
      emptyTd.appendChild(emptyDiv);
      emptyRow.appendChild(emptyTd);
      tbody.appendChild(emptyRow);

      // Empty state — mobile
      const emptyCard = document.createElement('div');
      emptyCard.className = 'empty-state';
      emptyCard.textContent = emptyText;
      mobileList.appendChild(emptyCard);
      return;
    }

    for (const row of data) {
      // --- Table row ---
      const tr = document.createElement('tr');
      if (typeof onRowClick === 'function') {
        tr.className = 'is-expandable';
        tr.setAttribute('tabindex', '0');
        tr.setAttribute('role', 'button');
        const key = rowKey && row[rowKey] != null ? String(row[rowKey]) : '';
        if (key) tr.setAttribute('aria-label', `Строка ${key}`);
        const handleClick = () => onRowClick(row);
        tr.addEventListener('click', handleClick);
        tr.addEventListener('keydown', (e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            onRowClick(row);
          }
        });
      }

      for (const col of columns) {
        const value = row[col.key];
        tr.appendChild(_renderCell(value, row, col));
      }
      tbody.appendChild(tr);

      // --- Mobile card ---
      const card = document.createElement('article');
      card.className = 'record-card';
      if (typeof onRowClick === 'function') {
        card.addEventListener('click', () => onRowClick(row));
        card.style.cursor = 'pointer';
      }

      // Card header: first two columns
      const cardHead = document.createElement('header');
      cardHead.className = 'record-card__head';

      const titleSpan = document.createElement('span');
      titleSpan.className = 'record-card__title';
      // First column serves as the card title
      const firstCol = columns[0];
      const firstVal = row[firstCol?.key];
      if (firstVal != null) {
        if (typeof firstCol.render === 'function') {
          const r = firstCol.render(firstVal, row);
          if (r instanceof HTMLElement || r instanceof SVGElement) {
            titleSpan.appendChild(r);
          } else {
            titleSpan.textContent = String(r ?? '—');
          }
        } else {
          titleSpan.textContent = dash(firstVal);
        }
      }
      cardHead.appendChild(titleSpan);

      // Second column — status/pill in the card header (if any)
      if (columns.length > 1) {
        const secondCol = columns[1];
        const secondVal = row[secondCol?.key];
        if (secondVal != null && typeof secondCol.render === 'function') {
          const r = secondCol.render(secondVal, row);
          if (r instanceof HTMLElement || r instanceof SVGElement) {
            cardHead.appendChild(r);
          }
        }
      }
      card.appendChild(cardHead);

      // Remaining columns — a dl list
      const dl = document.createElement('dl');
      dl.className = 'record-card__rows';
      for (const col of columns.slice(2)) {
        const rowDiv = document.createElement('div');
        rowDiv.className = 'record-card__row';

        const dt = document.createElement('dt');
        dt.textContent = col.label;

        const dd = document.createElement('dd');
        if (col.align === 'right') dd.className = 'num';
        const val = row[col.key];
        if (typeof col.render === 'function') {
          const r = col.render(val, row);
          if (r instanceof HTMLElement || r instanceof SVGElement) {
            dd.appendChild(r);
          } else {
            dd.textContent = String(r ?? '—');
          }
        } else {
          dd.textContent = dash(val);
        }

        rowDiv.appendChild(dt);
        rowDiv.appendChild(dd);
        dl.appendChild(rowDiv);
      }
      card.appendChild(dl);
      mobileList.appendChild(card);
    }
  }

  _renderRows(rows);

  return {
    el: wrapper,
    /**
     * Re-render the table with new data.
     * @param {Array<object>} newRows
     */
    update(newRows) {
      _renderRows(newRows);
    },
  };
}
