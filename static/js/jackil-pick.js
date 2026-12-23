/* Picking people, forms, spaces, macros: the same searchable list everywhere.
 *
 * In a form it is an ordinary <select> with data-pick, so the server gets what it
 * always got and the page works without this script:
 *
 *   <select multiple data-pick>          a button that says what is chosen and opens the window
 *   <select multiple data-pick="here">   the list itself, for a select inside a window
 *   data-url="…?q="                      finds more on the server while typing ({users: […]})
 *   data-none="Every space"              what the button says while nothing is chosen
 *   data-title="Pin a form"              the window's title, when it is not the field's label
 *   <option data-note data-color>        a second line, and the colour of the initials
 *
 * A script asks with JackilPick.ask({title, items, many}): a promise of the items
 * picked, or null when the window was closed. An item is {id, name, note, color}.
 */
const JackilPick = (() => {
  /** How many rows are drawn at once. The rest is found by typing. */
  const SHOWN = 100;
  const TICK = '<span class="modal-check" aria-hidden="true"><svg viewBox="0 0 24 24"><polyline points="20 6 9 17 4 12"/></svg></span>';

  const initials = (name) => {
    const words = name.split(/\s+/).filter(Boolean);
    return (words.length > 1 ? words[0][0] + words.at(-1)[0] : name.slice(0, 2)).toUpperCase();
  };

  function rowHtml(item, picked) {
    const face = item.color ? `<span class="modal-user-avatar" style="background: var(--${escAttr(item.color)})" aria-hidden="true">${escHtml(initials(item.name))}</span>` : '';
    const note = item.note ? `<span class="modal-user-dept">${escHtml(item.note)}</span>` : '';
    return `<button type="button" class="modal-user-item${picked ? ' selected' : ''}" data-pick-id="${escAttr(item.id)}" aria-pressed="${picked}">`
      + `<span class="modal-user-info">${face}<span class="pick-words"><span class="modal-user-name">${escHtml(item.name)}</span>${note}</span></span>${TICK}</button>`;
  }

  /** What /tickets/api/users/search/ answers, as items. */
  const people = (users) => users.map((user) => ({
    id: String(user.pk),
    name: [user.first_name, user.last_name].filter(Boolean).join(' ') || user.username,
    note: [user.department, user.email].filter(Boolean).join(' · '),
    color: user.avatar_color || 'lavender',
  }));

  /** Draw the search, what is chosen and the list into *box*.
   *  `chosen` is a Map of id to item that this keeps; `changed` hears of every pick. */
  function list(box, { items, url, many, chosen, changed }) {
    box.innerHTML = `<div class="modal-search"><input type="search" placeholder="Search" aria-label="Search" autocomplete="off" data-focus></div>
      <div class="modal-selected-tags" data-pick-chosen></div><div class="modal-body pick-rows" data-pick-rows></div>`;
    const search = box.querySelector('input');
    const rows = box.querySelector('[data-pick-rows]');
    const tags = box.querySelector('[data-pick-chosen]');
    let found = items;
    let newest = 0;
    let timer = 0;

    function draw() {
      const words = search.value.trim().toLowerCase();
      const hits = url ? found : found.filter((item) => `${item.name} ${item.note || ''}`.toLowerCase().includes(words));
      const more = hits.length > SHOWN ? `<div class="modal-empty">${SHOWN} of ${hits.length} shown. Type to find the others.</div>` : '';
      rows.innerHTML = hits.slice(0, SHOWN).map((item) => rowHtml(item, chosen.has(item.id))).join('') + more
        || `<div class="modal-empty">${words ? 'Nothing matches.' : 'Nothing to choose from.'}</div>`;
      tags.innerHTML = !many ? '' : [...chosen.values()].map((item) => `<span class="modal-selected-tag">${escHtml(item.name)}<button type="button" class="modal-selected-tag-remove" data-pick-id="${escAttr(item.id)}" aria-label="Remove ${escAttr(item.name)}">&times;</button></span>`).join('');
    }

    async function find() {
      const mine = ++newest;
      try {
        const data = await apiJson(url + encodeURIComponent(search.value.trim()));
        if (mine !== newest) return;
        found = people(data.users);
        draw();
      } catch (err) {
        if (mine === newest) rows.innerHTML = `<div class="modal-empty">${escHtml(err.message)}</div>`;
      }
    }

    function toggle(id) {
      const item = found.find((one) => one.id === id) || chosen.get(id);
      const had = chosen.delete(id);
      if (!many) chosen.clear();
      if (!had || !many) chosen.set(id, item);
      draw();
      changed(item);
    }

    search.addEventListener('input', (event) => {
      event.stopPropagation();
      clearTimeout(timer);
      if (url) timer = setTimeout(find, 200);
      else draw();
    });
    search.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter') return;
      event.preventDefault();
      const first = rows.querySelector('[data-pick-id]');
      if (first && search.value.trim()) toggle(first.dataset.pickId);
    });
    box.onclick = (event) => {
      const row = event.target.closest('[data-pick-id]');
      if (!row) return;
      const { pickId } = row.dataset;
      toggle(pickId);
      // The row was drawn again; the keyboard stays on it.
      (rows.querySelector(`[data-pick-id="${CSS.escape(pickId)}"]`) || search).focus({ preventScroll: true });
    };
    draw();
    if (url) find();
    return { draw };
  }

  /** The window. @returns {Promise<object[]|null>} */
  function ask({ title, items = [], url = '', many = false, chosen = [], clear = many }) {
    const el = JackilModal._ensureDialog('jm-pick', `<div class="modal-header"><div class="modal-title"></div>
        <button class="modal-close" type="button" data-modal-close aria-label="Close"><svg viewBox="0 0 24 24"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button></div>
      <div class="pick-box" data-pick-box></div>
      <div class="modal-footer"><button type="button" class="btn btn-ghost" data-pick-clear></button>
        <button type="button" class="btn btn-outline" data-modal-close>Cancel</button>
        <button type="button" class="btn btn-mint" data-pick-ok>Use these</button></div>`);
    el.querySelector('.modal-title').textContent = title;
    const picked = new Map(chosen.map((item) => [item.id, item]));
    return new Promise((resolve) => {
      const finish = (answer) => {
        delete JackilModal._cancellers['jm-pick'];
        if (JackilModal.stack.includes(el)) JackilModal.close();
        resolve(answer);
      };
      JackilModal._cancellers['jm-pick'] = () => finish(null);
      const shown = list(el.querySelector('[data-pick-box]'), {
        items, url, many, chosen: picked, changed: (item) => { if (!many) finish([item]); },
      });
      const wipe = el.querySelector('[data-pick-clear]');
      wipe.hidden = !clear;
      wipe.textContent = many ? 'Clear' : 'Choose nobody';
      wipe.onclick = () => { if (many) { picked.clear(); shown.draw(); } else finish([]); };
      const ok = el.querySelector('[data-pick-ok]');
      ok.hidden = !many;
      ok.onclick = () => finish([...picked.values()]);
      JackilModal.open('jm-pick');
    });
  }

  const itemOf = (option) => ({ id: option.value, name: option.textContent.trim(), note: option.dataset.note || '', color: option.dataset.color || '' });
  const itemsOf = (select) => [...select.options].filter((option) => option.value).map(itemOf);
  const chosenOf = (select) => [...select.selectedOptions].filter((option) => option.value).map(itemOf);

  /** Make *select* hold exactly *items*, and tell its form. */
  function put(select, items) {
    const ids = new Set(items.map((item) => item.id));
    items.forEach((item) => {
      if ([...select.options].some((option) => option.value === item.id)) return;
      const option = new Option(item.name, item.id);
      Object.assign(option.dataset, { note: item.note || '', color: item.color || '' });
      select.add(option);
    });
    [...select.options].forEach((option) => { option.selected = option.value ? ids.has(option.value) : !ids.size; });
    select.dispatchEvent(new Event('change', { bubbles: true }));
  }

  /** The list in the page, beside the select it fills. */
  function here(select) {
    const box = document.createElement('div');
    box.className = 'pick-box';
    select.after(box);
    const start = () => {
      const chosen = new Map(chosenOf(select).map((item) => [item.id, item]));
      list(box, { items: itemsOf(select), url: select.dataset.url || '', many: select.multiple, chosen, changed: () => put(select, [...chosen.values()]) });
    };
    start();
    select.form?.addEventListener('reset', () => setTimeout(start));
  }

  /** The button that opens the window. */
  function button(select) {
    const label = select.labels?.[0];
    const title = select.dataset.title || label?.textContent.trim() || select.getAttribute('aria-label') || 'Choose';
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'form-select pick-control';
    open.setAttribute('aria-haspopup', 'dialog');
    if (select.id) {
      open.id = `${select.id}_pick`;
      if (label) label.htmlFor = open.id;
    }
    const say = () => {
      const names = chosenOf(select).map((item) => item.name);
      const empty = select.multiple ? '' : select.selectedOptions[0]?.textContent.trim();
      open.textContent = names.length > 3 ? `${names.length} chosen: ${names.slice(0, 3).join(', ')}…` : names.join(', ') || empty || select.dataset.none || 'Choose';
      open.classList.toggle('is-empty', !names.length);
      if (!label) open.setAttribute('aria-label', `${title}: ${open.textContent}`);
    };
    open.addEventListener('click', async () => {
      const items = await ask({ title, items: itemsOf(select), url: select.dataset.url || '', many: select.multiple, chosen: chosenOf(select), clear: select.multiple || select.options[0]?.value === '' });
      if (items) put(select, items);
      say();
      open.focus();
    });
    select.after(open);
    say();
    select.form?.addEventListener('reset', () => setTimeout(say));
  }

  function init(root) {
    root.querySelectorAll('select[data-pick]:not([data-pick-ready])').forEach((select) => {
      select.dataset.pickReady = '1';
      select.hidden = true;
      if (select.dataset.pick === 'here') here(select);
      else button(select);
    });
  }

  document.addEventListener('DOMContentLoaded', () => init(document));
  document.addEventListener('jackil:page', (event) => init(event.detail.root));
  return { ask };
})();
