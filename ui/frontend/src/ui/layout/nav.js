/**
 * nav.js — навигация по вкладкам: заполняет десктопный tabbar и мобильный
 * bottomnav, подсвечивает активную вкладку при смене маршрута.
 *
 * nav.js — tab navigation (see DESIGN.md §5). Populates TWO nav containers:
 * .tabbar (desktop/tablet, ≥768px) and .bottomnav (mobile, <768px, fixed to
 * the bottom). Tab anatomy: <a class="tab" role="tab"
 * aria-selected="true|false" href="#/path"> containing
 * <span class="tab__icon"> and <span class="tab__label">. Icons are plain
 * Unicode glyphs — no icon libraries by design. The active tab carries
 * aria-selected="true"; CSS handles the highlight and indicator. Exports:
 * initNav(tabbarEl, bottomnavEl, initialPath) and setActive(path) — updates
 * the active tab from router.js.
 *
 * ‎nav.js — ניווט בין לשוניות: ממלא את ה-tabbar לדסקטופ ואת ה-bottomnav
 * למובייל, ומדגיש את הלשונית הפעילה בעת שינוי מסלול.
 */

/** Tab definitions. */
const TABS = [
  { path: '/terminal',  label: 'Терминал',   icon: '▤' },
  { path: '/positions', label: 'Позиции',    icon: '⊞' },
  { path: '/history',   label: 'История',    icon: '⏱' },
  { path: '/account',   label: 'Баланс',     icon: '◎' },
  { path: '/importer',  label: 'Импорт',     icon: '⬇' },
  { path: '/backtest',  label: 'Бэктест',    icon: '⟳' },
  { path: '/settings',  label: 'Настройки',  icon: '⚙' },
];

/** DOM references for each tab (tabbar + bottomnav element per path). */
const _tabEls = {}; // path → [tabbarEl, bottomnavEl]

/**
 * Create the DOM element for a single tab.
 * @param {{ path: string, label: string, icon: string }} tab
 * @param {boolean} isActive
 * @returns {HTMLElement}
 */
function _createTabEl(tab, isActive) {
  const a = document.createElement('a');
  a.className = 'tab';
  a.setAttribute('role', 'tab');
  a.setAttribute('href', `#${tab.path}`);
  a.setAttribute('aria-selected', isActive ? 'true' : 'false');

  const iconSpan = document.createElement('span');
  iconSpan.className = 'tab__icon';
  iconSpan.setAttribute('aria-hidden', 'true');
  iconSpan.textContent = tab.icon;

  const labelSpan = document.createElement('span');
  labelSpan.className = 'tab__label';
  labelSpan.textContent = tab.label;

  a.appendChild(iconSpan);
  a.appendChild(labelSpan);

  return a;
}

/**
 * Initialize navigation.
 *
 * @param {HTMLElement} tabbarEl    — .tabbar (desktop)
 * @param {HTMLElement} bottomnavEl — .bottomnav (mobile)
 * @param {string}      [initialPath]  — current active route
 */
export function initNav(tabbarEl, bottomnavEl, initialPath = '/terminal') {
  tabbarEl.innerHTML   = '';
  bottomnavEl.innerHTML = '';

  for (const tab of TABS) {
    const isActive = tab.path === initialPath;

    const tabbarTab    = _createTabEl(tab, isActive);
    const bottomnavTab = _createTabEl(tab, isActive);

    tabbarEl.appendChild(tabbarTab);
    bottomnavEl.appendChild(bottomnavTab);

    _tabEls[tab.path] = [tabbarTab, bottomnavTab];
  }
}

/**
 * Update the active tab on route change.
 * Invoked from router.js via callback.
 *
 * @param {string} path — active path, e.g. '/terminal'
 */
export function setActive(path) {
  for (const [tabPath, [tabbarEl, bottomnavEl]] of Object.entries(_tabEls)) {
    const isActive = tabPath === path;
    tabbarEl.setAttribute('aria-selected',    isActive ? 'true' : 'false');
    bottomnavEl.setAttribute('aria-selected', isActive ? 'true' : 'false');
  }
}
