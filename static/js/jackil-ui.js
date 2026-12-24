const THEMES = ['dark', 'classic', 'light', 'river', 'ink'];
const THEME_LABELS = { dark: 'Dark', classic: 'Light', light: 'Paper', river: 'River', ink: 'Ink' };

function getCsrf() {
  const m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
  if (m) return decodeURIComponent(m[1]);
  // A fetch-only page sets no csrftoken cookie, and a sign-in flow may not have
  // left one; base.html carries the token in this meta tag for that case.
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.content : '';
}

function escHtml(str) {
  const d = document.createElement('div');
  d.textContent = str == null ? '' : String(str);
  return d.innerHTML;
}

function escAttr(str) {
  return String(str == null ? '' : str)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

async function apiJson(url, opts) {
  const resp = await fetch(url, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrf() },
    ...opts,
  });
  const body = resp.status === 204 ? {} : await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const err = new Error(body.detail || body.error || 'Request failed');
    err.status = resp.status;
    err.body = body;
    throw err;
  }
  return body;
}

function showToast(message, type) {
  let container = document.getElementById('toast-container');
  if (!container) {
    container = document.createElement('div');
    container.id = 'toast-container';
    container.className = 'toast-container';
    container.setAttribute('aria-live', 'polite');
    document.body.appendChild(container);
  }
  const toast = document.createElement('div');
  toast.className = 'toast ' + (type || '');
  toast.textContent = message;
  container.appendChild(toast);
  setTimeout(() => toast.remove(), 4000);
}

function _resolvedTheme(mode) {
  if (mode === 'system') {
    return matchMedia('(prefers-color-scheme: light)').matches ? 'classic' : 'dark';
  }
  return THEMES.includes(mode) ? mode : 'dark';
}

function setTheme(mode) {
  if (mode !== 'system' && !THEMES.includes(mode)) mode = 'dark';
  const resolved = _resolvedTheme(mode);
  document.documentElement.setAttribute('data-theme', resolved);
  try { localStorage.setItem('sqsy-theme', mode); } catch (e) {}
  const toggle = document.getElementById('theme-toggle');
  if (toggle) toggle.dataset.tip = 'Theme: ' + THEME_LABELS[resolved];
  document.querySelectorAll('[data-theme-set]').forEach((btn) => {
    btn.setAttribute('aria-pressed', btn.dataset.themeSet === resolved ? 'true' : 'false');
  });
  const followSystem = document.getElementById('follow-system');
  if (followSystem) followSystem.setAttribute('aria-checked', mode === 'system' ? 'true' : 'false');
  document.dispatchEvent(new CustomEvent('jackil:theme', { detail: { theme: resolved } }));
}

function storedThemeMode() {
  try { return localStorage.getItem('sqsy-theme') || 'dark'; } catch (e) { return 'dark'; }
}

function setReduceMotion(on) {
  document.documentElement.classList.toggle('rm-sim', on);
  try {
    if (on) localStorage.setItem('jackil-reduce-motion', '1');
    else localStorage.removeItem('jackil-reduce-motion');
  } catch (e) {}
  document.querySelectorAll('[data-rm-toggle]').forEach((btn) => {
    btn.setAttribute('aria-checked', on ? 'true' : 'false');
  });
}

function toggleTheme() {
  const current = document.documentElement.getAttribute('data-theme') || 'dark';
  const i = THEMES.indexOf(current);
  setTheme(THEMES[(i + 1) % THEMES.length]);
}

function _sidebarLabels() {
  document.querySelectorAll('.sidebar .sidebar-icon[data-tip]').forEach((icon) => {
    if (icon.querySelector('.sidebar-label')) return;
    const label = document.createElement('span');
    label.className = 'sidebar-label';
    label.textContent = icon.dataset.tip.replace(/\s*\(.*\)\s*$/, '').replace(/:.*$/, '');
    icon.appendChild(label);
  });
}

function _applySidebarToggle(expanded) {
  const btn = document.getElementById('sidebar-toggle');
  if (!btn) return;
  const words = expanded ? 'Hide page names' : 'Show page names';
  btn.setAttribute('aria-expanded', expanded ? 'true' : 'false');
  btn.setAttribute('aria-label', words);
  btn.dataset.tip = words;
  const label = btn.querySelector('.sidebar-label');
  if (label) label.textContent = expanded ? 'Collapse' : 'Expand';
}

function toggleSidebar() {
  const expanded = document.documentElement.getAttribute('data-sidebar') !== 'expanded';
  if (expanded) document.documentElement.setAttribute('data-sidebar', 'expanded');
  else document.documentElement.removeAttribute('data-sidebar');
  try { localStorage.setItem('jackil-sidebar', expanded ? 'expanded' : 'collapsed'); } catch (e) {}
  _applySidebarToggle(expanded);
}

/* Times arrive as labelled UTC inside <time data-local>; show them in the
   reader's own zone, keeping the UTC text as the hover title. */
const _LOCAL_TIME_FORMATS = {
  datetime: { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' },
  short: { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' },
};

function localTimes(root) {
  (root || document).querySelectorAll('time[data-local]').forEach((el) => {
    const when = new Date(el.getAttribute('datetime'));
    if (Number.isNaN(when.getTime())) return;
    const format = _LOCAL_TIME_FORMATS[el.dataset.local] || _LOCAL_TIME_FORMATS.datetime;
    if (!el.title) el.title = el.textContent;
    el.textContent = when.toLocaleString(undefined, format);
  });
}

document.addEventListener('DOMContentLoaded', () => {
  localTimes(document);
  const expanded = document.documentElement.getAttribute('data-sidebar') === 'expanded';
  _sidebarLabels();
  _applySidebarToggle(expanded);

  const themeToggle = document.getElementById('theme-toggle');
  if (themeToggle) {
    themeToggle.dataset.tip =
      'Theme: ' + THEME_LABELS[document.documentElement.getAttribute('data-theme') || 'dark'];
  }

  const bind = (el, fn) => {
    if (!el) return;
    el.addEventListener('click', fn);
    el.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        fn();
      }
    });
  };
  bind(document.getElementById('sidebar-toggle'), toggleSidebar);
  bind(themeToggle, toggleTheme);

  document.querySelectorAll('[data-theme-set]').forEach((btn) => {
    btn.addEventListener('click', () => setTheme(btn.dataset.themeSet));
  });

  const followSystem = document.getElementById('follow-system');
  if (followSystem) {
    followSystem.addEventListener('click', () => {
      const following = followSystem.getAttribute('aria-checked') === 'true';
      setTheme(following ? _resolvedTheme(storedThemeMode()) : 'system');
    });
  }

  document.querySelectorAll('[data-rm-toggle]').forEach((btn) => {
    btn.addEventListener('click', () => {
      setReduceMotion(!document.documentElement.classList.contains('rm-sim'));
    });
  });

  // Any [data-copy] button copies its value: a portal's link, for one.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-copy]');
    if (!btn || !navigator.clipboard) return;
    navigator.clipboard.writeText(btn.dataset.copy).then(
      () => showToast('Link copied', 'success'),
      () => showToast('Could not copy the link', 'error'),
    );
  });

  const mode = storedThemeMode();
  setTheme(mode);
  if (mode === 'system') {
    matchMedia('(prefers-color-scheme: light)').addEventListener('change', () => {
      setTheme(storedThemeMode());
    });
  }
});


/* ── Sidebar groups (2026.4) ─────────────────────────────────────────────
   A group folds from its heading in the expanded sidebar, and stays folded
   on every page (localStorage). The group of the page you are on colours it
   (data-group on <html>) and always opens to show where you are. */
const SB_FOLDED_KEY = 'jackil-sb-folded';

function _sbFolded() {
  try { return new Set(JSON.parse(localStorage.getItem(SB_FOLDED_KEY) || '[]')); } catch (e) { return new Set(); }
}

function _sbSetFolded(group, folded) {
  const box = document.querySelector(`.sb-group[data-group="${group}"]`);
  if (!box) return;
  box.classList.toggle('is-folded', folded);
  const head = box.querySelector('.sb-group-head');
  if (head) head.setAttribute('aria-expanded', String(!folded));
}

document.addEventListener('DOMContentLoaded', () => {
  const active = document.querySelector('.sidebar .sidebar-icon.active');
  const here = active ? active.closest('.sb-group') : null;
  if (here) document.documentElement.dataset.group = here.dataset.group;
  _sbFolded().forEach((g) => { if (!here || here.dataset.group !== g) _sbSetFolded(g, true); });
});

document.addEventListener('click', (ev) => {
  const head = ev.target.closest && ev.target.closest('[data-sb-group-toggle]');
  if (!head) return;
  const group = head.dataset.sbGroupToggle;
  const folded = !head.closest('.sb-group').classList.contains('is-folded');
  _sbSetFolded(group, folded);
  const set = _sbFolded();
  if (folded) set.add(group); else set.delete(group);
  try { localStorage.setItem(SB_FOLDED_KEY, JSON.stringify([...set])); } catch (e) {}
});


/* The sections under an area's name. The area you are in shows its own; another's
   stay open when you opened them yourself. */
const SB_OPEN_KEY = 'jackil-sb-open';

function _sbOpen() {
  try { return new Set(JSON.parse(localStorage.getItem(SB_OPEN_KEY) || '[]')); } catch (e) { return new Set(); }
}

function _sbShowSections(toggle, open) {
  toggle.setAttribute('aria-expanded', String(open));
  document.getElementById(toggle.getAttribute('aria-controls')).hidden = !open;
}

document.addEventListener('DOMContentLoaded', () => {
  const open = _sbOpen();
  document.querySelectorAll('[data-sb-sub-toggle]').forEach((toggle) => {
    if (open.has(toggle.dataset.sbSubToggle)) _sbShowSections(toggle, true);
  });
});

document.addEventListener('click', (ev) => {
  const toggle = ev.target.closest && ev.target.closest('[data-sb-sub-toggle]');
  if (!toggle) return;
  const open = toggle.getAttribute('aria-expanded') !== 'true';
  _sbShowSections(toggle, open);
  const set = _sbOpen();
  if (open) set.add(toggle.dataset.sbSubToggle); else set.delete(toggle.dataset.sbSubToggle);
  try { localStorage.setItem(SB_OPEN_KEY, JSON.stringify([...set])); } catch (e) {}
});


/* ── Confirm guards (2027.1, issue #28) ───────────────────────────────────
   [data-confirm] asks before the element acts: a form when it is sent, a
   button or link on its click. "Delete it? It cannot be undone." has its
   question as the title and the rest below. The answer button says what the
   pressed one said; data-danger makes it the colour of what cannot be undone. */
const _confirmed = new WeakSet();

function _askFirst(ev, el, pressed, act) {
  // The same click or send again, after the yes.
  if (_confirmed.delete(el)) return;
  ev.preventDefault();
  ev.stopImmediatePropagation();
  const [, question, rest] = el.dataset.confirm.match(/^([^?]*\??)\s*(.*)$/s);
  JackilModal.confirm(question, {
    body: rest,
    confirmText: (pressed && pressed.textContent.trim()) || 'OK',
    danger: 'danger' in el.dataset,
  }).then((yes) => {
    if (!yes) return;
    _confirmed.add(el);
    act();
    _confirmed.delete(el);
  });
}

// Capturing, so nothing else acts on the click or the form before the answer.
document.addEventListener('click', (ev) => {
  const el = ev.target.closest && ev.target.closest('[data-confirm]');
  if (el && el.tagName !== 'FORM') _askFirst(ev, el, el, () => el.click());
}, true);

document.addEventListener('submit', (ev) => {
  const form = ev.target;
  if (form.dataset.confirm) _askFirst(ev, form, ev.submitter, () => form.requestSubmit(ev.submitter));
}, true);

document.addEventListener('jackil:page', (ev) => localTimes(ev.detail.root));
