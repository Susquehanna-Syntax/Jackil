/* The sales board. The server draws it; a dropped card is posted and the board is
   drawn again, so the sums in the headings are always the server's. */
(() => {
  // The board comes and goes with its tab, so this listens on the document.
  const board = () => document.getElementById('crm-board');
  let dragging = null;

  const listAt = (event) => event.target.closest?.('#crm-board .bd-list');

  function clearOver() {
    board()?.querySelectorAll('.bd-over').forEach((list) => list.classList.remove('bd-over'));
  }

  async function redraw() {
    const page = await fetch(window.location.href, { credentials: 'same-origin' });
    if (!page.ok) throw new Error('The board could not be loaded again.');
    const fresh = new DOMParser().parseFromString(await page.text(), 'text/html');
    board()?.replaceChildren(...fresh.getElementById('crm-board').children);
  }

  async function drop(card, list) {
    const { moveUrl } = card.dataset;
    const { stage, kind } = list.dataset;
    if (kind === 'lost') {
      // The form asks why.
      window.location.assign(`${moveUrl}?stage=${encodeURIComponent(stage)}`);
      return;
    }
    try {
      await apiJson(moveUrl, { method: 'POST', body: JSON.stringify({ stage, lost_reason: '' }) });
      await redraw();
    } catch (err) {
      showToast(err.message, 'error');
    }
  }

  document.addEventListener('dragstart', (event) => {
    dragging = event.target.closest?.('#crm-board .bd-card');
    if (dragging) event.dataTransfer.setData('text/plain', dragging.dataset.moveUrl);
  });
  document.addEventListener('dragend', () => {
    if (!dragging) return;
    dragging = null;
    clearOver();
  });
  document.addEventListener('dragover', (event) => {
    const list = listAt(event);
    if (!dragging) return;
    clearOver();
    if (!list) return;
    event.preventDefault();
    list.classList.add('bd-over');
  });
  document.addEventListener('drop', (event) => {
    const list = listAt(event);
    if (!list || !dragging) return;
    event.preventDefault();
    if (list !== dragging.parentElement) drop(dragging, list);
  });
})();
