/* The bar under the ticket list, for changing the checked tickets together. The
   list comes and goes with its tab, so everything listens on the document. */
(function () {
  const checked = () => Array.from(document.querySelectorAll('[form="bulk_form"][name="ids"]:checked'));

  function update() {
    const bar = document.getElementById('bulk_form');
    if (!bar) return;
    const count = checked().length;
    bar.hidden = !count;
    bar.querySelector('[data-bulk-count]').textContent = count;
    bar.querySelector('[data-bulk-merge]').disabled = count < 2;
  }

  document.addEventListener('change', (event) => {
    if (event.target.name === 'ids') update();
  });
  // The filter swaps the rows, and with them what was checked.
  document.addEventListener('jackil:live-updated', update);
  document.addEventListener('click', (event) => {
    if (event.target.closest('#bulk_form [data-bulk-clear]')) {
      checked().forEach((box) => { box.checked = false; });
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
