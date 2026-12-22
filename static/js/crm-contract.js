/* Shows the terms that go with the kind of contract. The server ignores the others. */
(() => {
  const kind = document.getElementById('id_kind');
  if (!kind) return;
  const parts = document.querySelectorAll('[data-only]');
  function update() {
    for (const part of parts) part.hidden = !part.dataset.only.split(' ').includes(kind.value);
  }
  kind.addEventListener('change', update);
  update();
})();
