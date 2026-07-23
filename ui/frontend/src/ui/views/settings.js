/**
 * settings.js — вью-модуль «Настройки стратегии»: схема-driven форма конфигурации
 * движка. Тянет конфиг с BFF, рендерит контролы и сохраняет правки; движок
 * применяет изменения без рестарта. Доступны пресеты phaseA и legacy.
 *
 * Strategy Settings view, fully schema-driven: fetches GET /api/config
 * (values + self-describing schema + presets), renders controls via
 * configForm and saves edits with POST /api/config (the BFF validates
 * against the schema and publishes config:updated, so the engine applies
 * changes WITHOUT a restart). Toolbar buttons: Save, apply preset phaseA,
 * apply preset legacy (restores the previous behavior). When
 * BFF_ALLOW_COMMANDS=0, edits are blocked and a warning banner is shown.
 * mount/unmount contract: no subscriptions or timers; unmount only clears
 * references.
 *
 * settings.js — תצוגת "הגדרות אסטרטגיה": טופס קונפיגורציה מבוסס-סכמה של
 * המנוע. מושכת את הקונפיג מה-BFF, מרנדרת פקדים ושומרת עריכות; המנוע מחיל
 * את השינויים ללא הפעלה מחדש. זמינים הפריסטים phaseA ו-legacy.
 */

import { getConfig, saveConfig, applyConfigPreset } from '/src/core/api.js';
import { buildConfigForm } from '/src/ui/components/configForm.js';
import { toast } from '/src/ui/components/toast.js';

/** @type {{ element: HTMLElement, collect: () => object }|null} */
let _form = null;
let _host = null;
let _commandsEnabled = false;

export function mount(container) {
  container.innerHTML = '';

  const heading = document.createElement('h1');
  heading.className = 't-heading';
  heading.textContent = 'Настройки стратегии';
  container.appendChild(heading);

  const intro = document.createElement('p');
  intro.className = 't-secondary';
  intro.style.marginBottom = 'var(--space-4, 1rem)';
  intro.textContent =
    'Рычаги стратегии и веса/пороги консенсуса. Изменения ' +
    'применяются движком без рестарта. Дефолты — пресет phaseA; пресет Legacy ' +
    'возвращает прежнее поведение.';
  container.appendChild(intro);

  _host = document.createElement('div');
  _host.id = 'cfg-host';
  container.appendChild(_host);

  _load();
}

export function unmount() {
  _form = null;
  _host = null;
}

async function _load() {
  if (!_host) return;
  _host.innerHTML = '';
  const loading = document.createElement('div');
  loading.className = 'empty-state';
  loading.textContent = 'Загрузка конфигурации…';
  _host.appendChild(loading);

  let data;
  try {
    data = await getConfig();
  } catch (err) {
    _host.innerHTML = '';
    const e = document.createElement('div');
    e.className = 'notice notice--warn';
    e.textContent = err.status === 503
      ? 'Движок ещё не инициализировал конфиг (config_not_initialized). Поднимите trading_engine и обновите страницу.'
      : `Ошибка загрузки конфига: ${err.message}`;
    _host.appendChild(e);
    return;
  }

  _host.innerHTML = '';
  _commandsEnabled = data.commands_enabled === true;

  if (!_commandsEnabled) {
    const warn = document.createElement('div');
    warn.className = 'notice notice--warn';
    const strong = document.createElement('strong');
    strong.textContent = 'Правки заблокированы: ';
    warn.appendChild(strong);
    warn.appendChild(document.createTextNode(
      'BFF запущен с BFF_ALLOW_COMMANDS=0. Сохранение/пресеты вернут 403. ' +
      'Включите BFF_ALLOW_COMMANDS=1 для редактирования живой торговли.'
    ));
    _host.appendChild(warn);
  }

  // Actions toolbar.
  _host.appendChild(_buildToolbar());

  // Schema-driven form.
  _form = buildConfigForm(data.schema || [], data.values || {});
  _host.appendChild(_form.element);
}

function _buildToolbar() {
  const bar = document.createElement('div');
  bar.className = 'cfg-toolbar';
  bar.style.display = 'flex';
  bar.style.gap = 'var(--space-3, 0.75rem)';
  bar.style.flexWrap = 'wrap';
  bar.style.marginBottom = 'var(--space-4, 1rem)';

  const saveBtn = document.createElement('button');
  saveBtn.className = 'btn btn--primary btn--md';
  saveBtn.type = 'button';
  saveBtn.textContent = 'Сохранить';
  saveBtn.addEventListener('click', _onSave);
  bar.appendChild(saveBtn);

  const phaseaBtn = document.createElement('button');
  phaseaBtn.className = 'btn btn--outline btn--md';
  phaseaBtn.type = 'button';
  phaseaBtn.textContent = 'Пресет: Phase A (фиксы)';
  phaseaBtn.addEventListener('click', () => _onPreset('phaseA'));
  bar.appendChild(phaseaBtn);

  const legacyBtn = document.createElement('button');
  legacyBtn.className = 'btn btn--outline btn--md';
  legacyBtn.type = 'button';
  legacyBtn.textContent = 'Пресет: Legacy (старое)';
  legacyBtn.addEventListener('click', () => _onPreset('legacy'));
  bar.appendChild(legacyBtn);

  return bar;
}

async function _onSave() {
  if (!_form) return;
  if (!_commandsEnabled) {
    toast.show('Правки заблокированы', { type: 'error', detail: 'BFF_ALLOW_COMMANDS=0' });
    return;
  }
  const values = _form.collect();
  try {
    const res = await saveConfig(values);
    const n = Array.isArray(res.changed) ? res.changed.length : 0;
    toast.show('Конфиг сохранён', { type: 'success', detail: `Полей обновлено: ${n}` });
  } catch (err) {
    const detail = err.body?.details ? err.body.details.join('; ') : (err.body?.error ?? err.message);
    toast.show('Не удалось сохранить', { type: 'error', detail });
  }
}

async function _onPreset(name) {
  if (!_commandsEnabled) {
    toast.show('Правки заблокированы', { type: 'error', detail: 'BFF_ALLOW_COMMANDS=0' });
    return;
  }
  try {
    await applyConfigPreset(name);
    toast.show(`Пресет «${name}» применён`, { type: 'success' });
    await _load(); // re-render the form with the updated values
  } catch (err) {
    toast.show('Не удалось применить пресет', { type: 'error', detail: err.body?.error ?? err.message });
  }
}
