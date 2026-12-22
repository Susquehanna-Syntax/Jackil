/* The bar under the ticket list, for changing the checked tickets together. */
(function () {
  const bar = document.getElementById('bulk_form');
  const checked = () => Array.from(document.querySelectorAll('[form="bulk_form"][name="ids"]:checked'));

  function update() {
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
  bar.querySelector('[data-bulk-clear]').addEventListener('click', () => {
    checked().forEach((box) => { box.checked = false; });
    update();
  });
  bar.querySelector('[data-bulk-merge]').addEventListener('click', () => {
    const query = new URLSearchParams(checked().map((box) => ['ids', box.value]));
    location.href = bar.dataset.mergeUrl + '?' + query;
  });
  // Going back in the browser brings the checks back.
  window.addEventListener('pageshow', update);
})();
