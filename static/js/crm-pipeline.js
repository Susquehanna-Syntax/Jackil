/* The sales board. The server draws it; a dropped card is posted and the board is
   drawn again, so the sums in the headings are always the server's. */
(() => {
  // The board comes and goes with its tab, so this listens on the document.
  const board = () => document.getElementById('crm-board');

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
    } catch (err) {
      showToast(err.message, 'error');
    }
    await redraw().catch((err) => showToast(err.message, 'error'));
  }

  document.addEventListener('jackil:drop', (event) => {
    if (!event.target.closest('#crm-board')) return;
    const { item } = event.detail;
    event.target.prepend(item);
    drop(item, event.target);
  });
})();
