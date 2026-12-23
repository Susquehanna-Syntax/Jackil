/* The bar under a list, for changing the ticked rows together: tickets and
   notifications. Its form is #bulk_form; the rows' checkboxes are named ids. The
   list comes and goes with its tab, so everything listens on the document. */
(function () {
  const boxes = () => Array.from(document.querySelectorAll('[form="bulk_form"][name="ids"]'));
  const checked = () => boxes().filter((box) => box.checked);

  function update() {
    const bar = document.getElementById('bulk_form');
    if (!bar) return;
    const count = checked().length;
    bar.hidden = !count;
    bar.querySelector('[data-bulk-count]').textContent = count;
    const merge = bar.querySelector('[data-bulk-merge]');
    if (merge) merge.disabled = count < 2;
  }

  document.addEventListener('change', (event) => {
    if (event.target.name === 'ids') update();
  });
  // The filter swaps the rows, and with them what was checked.
  document.addEventListener('jackil:live-updated', update);
  document.addEventListener('click', (event) => {
    const all = event.target.closest('#bulk_form [data-bulk-all]');
    if (all || event.target.closest('#bulk_form [data-bulk-clear]')) {
      boxes().forEach((box) => { box.checked = Boolean(all); });
      update();
    }
    if (event.target.closest('#bulk_form [data-bulk-merge]')) {
      const query = new URLSearchParams(checked().map((box) => ['ids', box.value]));
      location.href = document.getElementById('bulk_form').dataset.mergeUrl + '?' + query;
    }
  });
  // Going back in the browser brings the checks back.
  window.addEventListener('pageshow', update);
})();
