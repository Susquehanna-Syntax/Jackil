/* The charts of a report: adding, removing and putting them in order. Each chart is a
   row of ordinary fields; the server reads their order from the hidden order fields. */
(() => {
  const parts = (inside) => {
    const step = inside.closest('[data-step]');
    return {
      list: step.querySelector('[data-drag-list]'),
      count: step.querySelector('[data-rb-count]'),
      none: step.querySelector('[data-rb-none]'),
      step,
    };
  };

  function number({ list, none }) {
    const rows = [...list.querySelectorAll('[data-rb-card]')];
    rows.forEach((row, i) => { row.querySelector('[data-rb-order]').value = i; });
    none.hidden = rows.length > 0;
  }

  async function add(button) {
    const at = parts(button);
    const items = JSON.parse(document.getElementById('rb-kinds').textContent);
    const picked = await JackilPick.ask({ title: 'Add charts', items, many: true });
    if (!picked) return;
    picked.forEach(({ id }) => {
      const blank = at.step.querySelector(`template[data-rb-kind="${CSS.escape(id)}"]`);
      // A number no other row has, also not one that was removed.
      const free = Number(at.count.value);
      at.count.value = free + 1;
      at.list.insertAdjacentHTML('beforeend', blank.innerHTML.replaceAll('card-NEW-', `card-${free}-`));
    });
    number(at);
  }

  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-rb-add], [data-rb-remove], [data-rb-up]');
    if (!button) return;
    if ('rbAdd' in button.dataset) { add(button); return; }
    const at = parts(button);
    const row = button.closest('[data-rb-card]');
    if ('rbRemove' in button.dataset) row.remove();
    else if (row.previousElementSibling) row.previousElementSibling.before(row);
    if (row.isConnected) button.focus();
    number(at);
  });

  document.addEventListener('jackil:drop', (event) => {
    if (!event.target.matches('.rb-cards')) return;
    const { item, before } = event.detail;
    if (before) before.before(item);
    else event.target.append(item);
    number(parts(event.target));
  });
})();
