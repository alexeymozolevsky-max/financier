/**
 * importer.js — вью-модуль «Загрузка истории»: форма запуска импорта тиков
 * с Binance, прогресс-бар, кнопка отмены и опрос статуса задания по job_id.
 *
 * importer.js — the "History Import" view: a form that launches tick imports
 * from Binance (data.binance.vision archives), a progress bar, a cancel
 * button, and periodic job status polling by job_id. Exports mount()/unmount();
 * unmount() MUST clear the polling interval. The active job_id is persisted
 * in sessionStorage so the view re-attaches to a running job after a tab
 * switch.
 *
 * importer.js — תצוגת "ייבוא היסטוריה": טופס להפעלת ייבוא נתוני טיקים
 * מ-Binance, פס התקדמות, כפתור ביטול ותשאול מחזורי של סטטוס המשימה לפי job_id.
 */

import { postImport, getImportStatus, cancelImport } from '/src/core/api.js';
import { toast } from '/src/ui/components/toast.js';
import { fmtNum, fmtTime } from '/src/core/format.js';
import { DEFAULT_TICKER } from '/src/config.js';

/** Ticker validation regex (the BFF re-validates server-side). */
const TICKER_RE       = /^[A-Z0-9]{2,20}$/;

/** Job status polling interval, ms. */
const POLL_INTERVAL_MS = 1500;

/** sessionStorage key that preserves the active job_id across tab switches. */
const SESSION_KEY = 'importer_job_id';

/** Terminal statuses: stop polling once reached. */
const TERMINAL_STATUSES = new Set(['done', 'error', 'cancelled']);

// ---------------------------------------------------------------------------
// Module state
// ---------------------------------------------------------------------------

/** @type {number|null} — setInterval id for polling */
let _pollTimer = null;

/** @type {string|null} — currently active job_id */
let _jobId = null;

/** @type {HTMLElement|null} — progress block (visible during and after a job) */
let _progressSection = null;

/** @type {HTMLButtonElement|null} */
let _submitBtn = null;

/** @type {HTMLButtonElement|null} */
let _cancelBtn = null;

/** @type {HTMLElement|null} — container passed to mount() */
let _container = null;

// ---------------------------------------------------------------------------
// Lifecycle: mount / unmount
// ---------------------------------------------------------------------------

/**
 * Mount the view into the container.
 * @param {HTMLElement} container
 */
export function mount(container) {
  _cleanup();
  _container = container;
  container.innerHTML = '';

  // Page heading
  const heading = document.createElement('h1');
  heading.className = 't-heading';
  heading.textContent = 'Загрузка истории';

  // Warning notice (.notice--warn)
  const notice = _buildNotice();

  // Form
  const formPanel = _buildFormPanel();

  // Progress section (hidden until a job starts)
  _progressSection = _buildProgressSection();
  _progressSection.hidden = true;

  container.appendChild(heading);
  container.appendChild(notice);
  container.appendChild(formPanel);
  container.appendChild(_progressSection);

  // Restore: re-attach to a saved job_id if one exists
  const savedJobId = sessionStorage.getItem(SESSION_KEY);
  if (savedJobId) {
    _jobId = savedJobId;
    _progressSection.hidden = false;
    _setFormBusy(true);
    _startPolling();
  }
}

/** Unmount: the polling timer MUST be stopped here. */
export function unmount() {
  _cleanup();
}

// ---------------------------------------------------------------------------
// DOM construction: static parts
// ---------------------------------------------------------------------------

/** Warning notice about import specifics. */
function _buildNotice() {
  const notice = document.createElement('div');
  notice.className = 'notice notice--warn';
  notice.setAttribute('role', 'note');

  const strong = document.createElement('strong');
  strong.textContent = 'Важно: ';

  const text = document.createTextNode(
    'Импорт скачивает архивы с data.binance.vision (нужен выход в интернет из контейнера BFF). ' +
    'Данные пишутся в market_data.ticks. ' +
    'Одновременно может работать только один импорт.'
  );

  notice.appendChild(strong);
  notice.appendChild(text);
  return notice;
}

/** Panel holding the launch form. */
function _buildFormPanel() {
  const panel = document.createElement('section');
  panel.className = 'panel';

  const head = document.createElement('header');
  head.className = 'panel__head';

  const title = document.createElement('h2');
  title.className = 'panel__title';
  title.textContent = 'Параметры импорта';

  head.appendChild(title);

  const body = document.createElement('div');
  body.className = 'panel__body';

  const form = _buildForm();
  body.appendChild(form);

  panel.appendChild(head);
  panel.appendChild(body);
  return panel;
}

/** Form with input fields and the submit button. */
function _buildForm() {
  const form = document.createElement('form');
  form.id = 'importer-form';
  form.setAttribute('novalidate', '');
  form.setAttribute('aria-label', 'Параметры импорта тиков');

  const now = new Date();
  const currentYear  = now.getFullYear();
  const currentMonth = now.getMonth() + 1; // 1-12

  // Field grid (.form-grid)
  const grid = document.createElement('div');
  grid.className = 'form-grid';

  // Ticker
  grid.appendChild(_buildFieldRow({
    id:          'imp-ticker',
    label:       'Тикер',
    type:        'text',
    value:       DEFAULT_TICKER,
    placeholder: 'BTCUSDT',
    required:    true,
    maxlength:   20,
    pattern:     TICKER_RE.source,
    hint:        'Латинские буквы и цифры, 2–20 символов',
  }));

  // Start year
  grid.appendChild(_buildYearField('imp-start-year',  'Год начала',  currentYear - 1));

  // Start month
  grid.appendChild(_buildMonthField('imp-start-month', 'Месяц начала', 1));

  // End year
  grid.appendChild(_buildYearField('imp-end-year',    'Год конца',   currentYear));

  // End month
  grid.appendChild(_buildMonthField('imp-end-month',  'Месяц конца', currentMonth));

  // Validation message block
  const validationMsg = document.createElement('p');
  validationMsg.id = 'imp-validation-msg';
  validationMsg.className = 't-caption';
  validationMsg.setAttribute('role', 'alert');
  validationMsg.setAttribute('aria-live', 'polite');
  validationMsg.style.color = 'var(--down)';
  validationMsg.hidden = true;

  // Submit button
  _submitBtn = document.createElement('button');
  _submitBtn.type = 'submit';
  _submitBtn.className = 'btn btn--primary btn--lg';
  _submitBtn.textContent = 'Запустить импорт';

  form.appendChild(grid);
  form.appendChild(validationMsg);
  form.appendChild(_submitBtn);

  form.addEventListener('submit', _handleSubmit);

  return form;
}

/**
 * Build a labeled field row.
 * @param {{ id:string, label:string, type:string, value?:string|number, placeholder?:string,
 *            required?:boolean, maxlength?:number, pattern?:string, hint?:string }} opts
 */
function _buildFieldRow(opts) {
  const row = document.createElement('div');
  row.className = 'form-row';

  const label = document.createElement('label');
  label.className = 't-label';
  label.htmlFor = opts.id;
  label.textContent = opts.label;

  const input = document.createElement('input');
  input.id          = opts.id;
  input.name        = opts.id;
  input.className   = 'field';
  input.type        = opts.type || 'text';
  if (opts.value !== undefined) input.value = String(opts.value);
  if (opts.placeholder)         input.placeholder = opts.placeholder;
  if (opts.required)            input.required = true;
  if (opts.maxlength)           input.maxLength = opts.maxlength;
  if (opts.pattern)             input.pattern = opts.pattern;

  row.appendChild(label);
  row.appendChild(input);

  if (opts.hint) {
    const hint = document.createElement('span');
    hint.className = 't-caption t-muted';
    hint.id        = `${opts.id}-hint`;
    hint.textContent = opts.hint;
    input.setAttribute('aria-describedby', hint.id);
    row.appendChild(hint);
  }

  return row;
}

/**
 * Year field (numeric input).
 * @param {string} id
 * @param {string} labelText
 * @param {number} defaultValue
 */
function _buildYearField(id, labelText, defaultValue) {
  const now = new Date();
  const row = document.createElement('div');
  row.className = 'form-row';

  const label = document.createElement('label');
  label.className = 't-label';
  label.htmlFor = id;
  label.textContent = labelText;

  const input = document.createElement('input');
  input.id        = id;
  input.name      = id;
  input.className = 'field field--num';
  input.type      = 'number';
  input.min       = '2017'; // Binance launched in 2017
  input.max       = String(now.getFullYear());
  input.value     = String(defaultValue);
  input.required  = true;

  row.appendChild(label);
  row.appendChild(input);
  return row;
}

/**
 * Month select.
 * @param {string} id
 * @param {string} labelText
 * @param {number} defaultMonth  1–12
 */
function _buildMonthField(id, labelText, defaultMonth) {
  const MONTH_NAMES = [
    'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
    'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь',
  ];

  const row = document.createElement('div');
  row.className = 'form-row';

  const label = document.createElement('label');
  label.className = 't-label';
  label.htmlFor = id;
  label.textContent = labelText;

  const select = document.createElement('select');
  select.id       = id;
  select.name     = id;
  select.className = 'field';
  select.required  = true;

  for (let m = 1; m <= 12; m++) {
    const opt = document.createElement('option');
    opt.value    = String(m);
    opt.textContent = `${m} — ${MONTH_NAMES[m - 1]}`;
    if (m === defaultMonth) opt.selected = true;
    select.appendChild(opt);
  }

  row.appendChild(label);
  row.appendChild(select);
  return row;
}

// ---------------------------------------------------------------------------
// DOM construction: progress section
// ---------------------------------------------------------------------------

function _buildProgressSection() {
  const panel = document.createElement('section');
  panel.className = 'panel';
  panel.id = 'importer-progress-panel';
  panel.setAttribute('aria-label', 'Прогресс импорта');

  const head = document.createElement('header');
  head.className = 'panel__head';

  const title = document.createElement('h2');
  title.className = 'panel__title';
  title.textContent = 'Прогресс импорта';

  // Cancel button — visible only while the status is "running"
  _cancelBtn = document.createElement('button');
  _cancelBtn.type = 'button';
  _cancelBtn.className = 'btn btn--outline btn--sm';
  _cancelBtn.textContent = 'Отменить';
  _cancelBtn.hidden = true;
  _cancelBtn.setAttribute('aria-label', 'Отменить текущий импорт');
  _cancelBtn.addEventListener('click', _handleCancel);

  const actions = document.createElement('div');
  actions.className = 'panel__actions';
  actions.appendChild(_cancelBtn);

  head.appendChild(title);
  head.appendChild(actions);

  const body = document.createElement('div');
  body.className = 'panel__body';

  // Progress bar
  const progressWrap = document.createElement('div');
  progressWrap.id          = 'imp-progress-bar';
  progressWrap.className   = 'progress progress--indeterminate';
  progressWrap.setAttribute('role', 'progressbar');
  progressWrap.setAttribute('aria-valuemin', '0');
  progressWrap.setAttribute('aria-valuemax', '100');
  progressWrap.setAttribute('aria-valuenow', '0');
  progressWrap.setAttribute('aria-label', 'Прогресс загрузки по месяцам');

  const progressFill = document.createElement('div');
  progressFill.className = 'progress__fill';
  progressFill.id = 'imp-progress-fill';
  progressWrap.appendChild(progressFill);

  // Status metadata (key-value grid)
  const meta = document.createElement('dl');
  meta.className = 'record-card__rows';
  meta.id = 'imp-meta';
  meta.style.marginTop = 'var(--sp-6)';

  // Metadata rows
  const metaFields = [
    { id: 'imp-meta-status',   label: 'Статус' },
    { id: 'imp-meta-ticker',   label: 'Тикер' },
    { id: 'imp-meta-progress', label: 'Месяцев обработано' },
    { id: 'imp-meta-month',    label: 'Текущий месяц' },
    { id: 'imp-meta-rows',     label: 'Загружено строк' },
    { id: 'imp-meta-started',  label: 'Начало' },
    { id: 'imp-meta-updated',  label: 'Обновлено' },
  ];

  for (const f of metaFields) {
    const row = document.createElement('div');
    row.className = 'record-card__row';

    const dt = document.createElement('dt');
    dt.textContent = f.label;

    const dd = document.createElement('dd');
    dd.id = f.id;
    dd.className = 'num';
    dd.textContent = '—';

    row.appendChild(dt);
    row.appendChild(dd);
    meta.appendChild(row);
  }

  // Error message block (hidden until an error occurs)
  const errorBlock = document.createElement('div');
  errorBlock.id = 'imp-error-block';
  errorBlock.className = 'notice notice--warn';
  errorBlock.setAttribute('role', 'alert');
  errorBlock.hidden = true;
  errorBlock.style.marginTop = 'var(--sp-6)';

  const errorLabel = document.createElement('strong');
  errorLabel.textContent = 'Ошибка импорта: ';

  const errorText = document.createElement('span');
  errorText.id = 'imp-error-text';

  errorBlock.appendChild(errorLabel);
  errorBlock.appendChild(errorText);

  // "New import" button — shown once a terminal status is reached
  const restartBtn = document.createElement('button');
  restartBtn.type = 'button';
  restartBtn.id = 'imp-restart-btn';
  restartBtn.className = 'btn btn--outline';
  restartBtn.textContent = 'Запустить новый импорт';
  restartBtn.hidden = true;
  restartBtn.style.marginTop = 'var(--sp-6)';
  restartBtn.addEventListener('click', _handleRestart);

  body.appendChild(progressWrap);
  body.appendChild(meta);
  body.appendChild(errorBlock);
  body.appendChild(restartBtn);

  panel.appendChild(head);
  panel.appendChild(body);
  return panel;
}

// ---------------------------------------------------------------------------
// Event handlers
// ---------------------------------------------------------------------------

/** Form submit: validate and launch the import. */
async function _handleSubmit(e) {
  e.preventDefault();

  const form = /** @type {HTMLFormElement} */ (e.currentTarget);
  const validationMsg = document.getElementById('imp-validation-msg');

  // Read fields
  const ticker     = form.querySelector('#imp-ticker').value.trim().toUpperCase();
  const startYear  = parseInt(form.querySelector('#imp-start-year').value,  10);
  const startMonth = parseInt(form.querySelector('#imp-start-month').value, 10);
  const endYear    = parseInt(form.querySelector('#imp-end-year').value,    10);
  const endMonth   = parseInt(form.querySelector('#imp-end-month').value,   10);

  // Client-side validation
  const error = _validateImportParams(ticker, startYear, startMonth, endYear, endMonth);
  if (error) {
    _showValidationError(error, form, validationMsg);
    return;
  }

  _hideValidationError(form, validationMsg);
  _setFormBusy(true);

  try {
    const result = await postImport({ ticker, start_year: startYear, start_month: startMonth, end_year: endYear, end_month: endMonth });
    _jobId = result.job_id;
    sessionStorage.setItem(SESSION_KEY, _jobId);
    _progressSection.hidden = false;
    _startPolling();
  } catch (err) {
    _setFormBusy(false);

    // 409 — an import is already running; attach to the existing job
    if (err.status === 409 && err.body?.job_id) {
      _jobId = err.body.job_id;
      sessionStorage.setItem(SESSION_KEY, _jobId);
      _progressSection.hidden = false;
      _setFormBusy(true); // keep the form locked: an import is already in flight
      _startPolling();
      toast.show('Импорт уже запущен', {
        type: 'warn',
        detail: `Подключено к активному заданию ${_jobId.slice(0, 8)}…`,
      });
    } else {
      toast.show('Ошибка запуска импорта', {
        type: 'error',
        detail: err.message,
      });
    }
  }
}

/** Cancel the current job. */
async function _handleCancel() {
  if (!_jobId) return;

  _cancelBtn.disabled = true;

  try {
    await cancelImport(_jobId);
    // Keep polling — wait for the server to report the "cancelled" status
    toast.show('Запрос отмены отправлен', { type: 'info' });
  } catch (err) {
    _cancelBtn.disabled = false;
    toast.show('Не удалось отменить импорт', {
      type: 'error',
      detail: err.message,
    });
  }
}

/** "New import" button: reset state and unlock the form. */
function _handleRestart() {
  _stopPolling();
  _jobId = null;
  sessionStorage.removeItem(SESSION_KEY);
  _progressSection.hidden = true;
  _setFormBusy(false);

  // Hide the error block and the restart button
  const errorBlock  = document.getElementById('imp-error-block');
  const restartBtn  = document.getElementById('imp-restart-btn');
  if (errorBlock)  errorBlock.hidden = true;
  if (restartBtn)  restartBtn.hidden = true;
}

// ---------------------------------------------------------------------------
// Polling
// ---------------------------------------------------------------------------

/** Start periodic status polling. */
function _startPolling() {
  _stopPolling(); // guard against a double start
  // Immediate first poll
  _pollOnce();
  _pollTimer = setInterval(_pollOnce, POLL_INTERVAL_MS);
}

/** Stop polling. */
function _stopPolling() {
  if (_pollTimer !== null) {
    clearInterval(_pollTimer);
    _pollTimer = null;
  }
}

/** One polling cycle. */
async function _pollOnce() {
  if (!_jobId) {
    _stopPolling();
    return;
  }

  try {
    const status = await getImportStatus(_jobId);
    _renderProgress(status);

    if (TERMINAL_STATUSES.has(status.status)) {
      _stopPolling();
      _onJobFinished(status);
    }
  } catch (err) {
    // Network error — keep polling, ignore quietly until connectivity recovers
    // (mirrors the resilient subscribe in redis_bus.py)
    console.warn('[importer] Ошибка опроса статуса:', err.message);
  }
}

// ---------------------------------------------------------------------------
// Progress rendering
// ---------------------------------------------------------------------------

/**
 * Update every element of the progress section.
 * @param {object} s — GET /api/history/import/{job_id} response
 */
function _renderProgress(s) {
  const progressBar  = document.getElementById('imp-progress-bar');
  const progressFill = document.getElementById('imp-progress-fill');
  const metaStatus   = document.getElementById('imp-meta-status');
  const metaTicker   = document.getElementById('imp-meta-ticker');
  const metaProgress = document.getElementById('imp-meta-progress');
  const metaMonth    = document.getElementById('imp-meta-month');
  const metaRows     = document.getElementById('imp-meta-rows');
  const metaStarted  = document.getElementById('imp-meta-started');
  const metaUpdated  = document.getElementById('imp-meta-updated');

  if (!progressBar) return; // section not in the DOM yet

  // --- Progress bar ---
  const total = s.months_total;
  const done  = s.months_done ?? 0;

  if (total && total > 0) {
    // Known progress: drop indeterminate, set the real percentage
    const pct = Math.round((done / total) * 100);
    progressBar.classList.remove('progress--indeterminate');
    progressBar.setAttribute('aria-valuenow', String(pct));
    progressFill.style.width = `${pct}%`;
  } else {
    // total unknown yet — indeterminate
    progressBar.classList.add('progress--indeterminate');
    progressBar.setAttribute('aria-valuenow', '0');
    progressFill.style.width = '0%';
  }

  // Bar color by status
  progressBar.classList.remove('progress--up', 'progress--warn', 'progress--down');
  if (s.status === 'done')      progressBar.classList.add('progress--up');
  else if (s.status === 'error') progressBar.classList.add('progress--down');
  else                           progressBar.classList.add('progress--warn');

  // --- Metadata (textContent — XSS-safe) ---
  metaStatus.textContent  = _statusLabel(s.status);
  metaTicker.textContent  = s.ticker ?? '—';
  metaProgress.textContent = (total && total > 0)
    ? `${done} / ${total}`
    : (done > 0 ? String(done) : '—');

  // current_month may be null
  metaMonth.textContent   = s.current_month ?? '—';

  // rows_inserted formatted with digit grouping
  metaRows.textContent    = (s.rows_inserted != null)
    ? fmtNum(s.rows_inserted)
    : '—';

  metaStarted.textContent = s.started_at  ? fmtTime(s.started_at)  : '—';
  metaUpdated.textContent = s.updated_at  ? fmtTime(s.updated_at)  : '—';

  // Cancel button — only while running
  if (_cancelBtn) {
    _cancelBtn.hidden    = (s.status !== 'running');
    _cancelBtn.disabled  = false; // reset after a previous click
  }
}

/**
 * Actions on job completion (done / error / cancelled).
 * @param {object} s
 */
function _onJobFinished(s) {
  // Release sessionStorage
  sessionStorage.removeItem(SESSION_KEY);
  _jobId = null;

  _setFormBusy(false);

  const errorBlock = document.getElementById('imp-error-block');
  const errorText  = document.getElementById('imp-error-text');
  const restartBtn = document.getElementById('imp-restart-btn');

  if (s.status === 'done') {
    const rowsStr = s.rows_inserted != null ? ` (${fmtNum(s.rows_inserted)} строк)` : '';
    toast.show('Импорт завершён', {
      type:   'success',
      detail: `${s.ticker ?? ''} загружен${rowsStr}`,
    });
    if (errorBlock) errorBlock.hidden = true;
  } else if (s.status === 'error') {
    // s.error is a backend-supplied string; injected via textContent (XSS-safe)
    if (errorBlock && errorText) {
      errorText.textContent = s.error ?? 'Неизвестная ошибка';
      errorBlock.hidden = false;
    }
    toast.show('Импорт завершился с ошибкой', {
      type:   'error',
      detail: s.error ?? 'Неизвестная ошибка',
    });
  } else if (s.status === 'cancelled') {
    if (errorBlock) errorBlock.hidden = true;
    toast.show('Импорт отменён', { type: 'info' });
  }

  // Show the "new import" button
  if (restartBtn) restartBtn.hidden = false;
  if (_cancelBtn) _cancelBtn.hidden = true;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * Validate import parameters.
 * @returns {string|null} — error message, or null when everything is valid
 */
function _validateImportParams(ticker, startYear, startMonth, endYear, endMonth) {
  if (!TICKER_RE.test(ticker)) {
    return 'Тикер должен содержать только заглавные латинские буквы и цифры (2–20 символов)';
  }
  if (isNaN(startYear) || isNaN(endYear)) {
    return 'Год должен быть числом';
  }
  if (startMonth < 1 || startMonth > 12 || endMonth < 1 || endMonth > 12) {
    return 'Месяц должен быть в диапазоне 1–12';
  }
  const now = new Date();
  const maxYear = now.getFullYear();
  if (startYear < 2017 || startYear > maxYear || endYear < 2017 || endYear > maxYear) {
    return `Год должен быть в диапазоне 2017–${maxYear}`;
  }
  // start ≤ end
  const startOrd = startYear * 12 + startMonth;
  const endOrd   = endYear   * 12 + endMonth;
  if (startOrd > endOrd) {
    return 'Дата начала должна быть не позже даты конца';
  }
  return null;
}

/**
 * Show a form validation error.
 * @param {string} message
 * @param {HTMLFormElement} form
 * @param {HTMLElement} msgEl
 */
function _showValidationError(message, form, msgEl) {
  if (msgEl) {
    msgEl.textContent = message; // textContent — XSS-safe
    msgEl.hidden = false;
  }
  // Mark the ticker field when the error concerns it
  const tickerInput = form.querySelector('#imp-ticker');
  if (tickerInput && message.toLowerCase().includes('тикер')) {
    tickerInput.classList.add('field--invalid');
    tickerInput.focus();
  }
}

/**
 * Clear the validation error.
 * @param {HTMLFormElement} form
 * @param {HTMLElement} msgEl
 */
function _hideValidationError(form, msgEl) {
  if (msgEl) msgEl.hidden = true;
  const tickerInput = form.querySelector('#imp-ticker');
  if (tickerInput) tickerInput.classList.remove('field--invalid');
}

/**
 * Lock / unlock the form while a job is running.
 * @param {boolean} busy
 */
function _setFormBusy(busy) {
  if (_submitBtn) {
    _submitBtn.disabled       = busy;
    _submitBtn.textContent    = busy ? 'Импорт выполняется…' : 'Запустить импорт';
    _submitBtn.setAttribute('aria-busy', String(busy));
  }

  // Form fields
  if (!_container) return;
  const form = _container.querySelector('#importer-form');
  if (!form) return;
  const fields = form.querySelectorAll('input, select');
  fields.forEach(el => {
    el.disabled = busy;
  });
}

/**
 * Human-readable status label.
 * @param {string|undefined} status
 * @returns {string}
 */
function _statusLabel(status) {
  const MAP = {
    running:   'Выполняется',
    done:      'Завершён',
    error:     'Ошибка',
    cancelled: 'Отменён',
    started:   'Запускается',
  };
  return MAP[status] ?? (status ?? '—');
}

// ---------------------------------------------------------------------------
// Resource cleanup
// ---------------------------------------------------------------------------

function _cleanup() {
  _stopPolling();
  _progressSection = null;
  _submitBtn       = null;
  _cancelBtn       = null;
  _container       = null;
  // _jobId and sessionStorage are intentionally kept: they enable re-attachment
  // to the running job on the next mount() after a tab switch
}
