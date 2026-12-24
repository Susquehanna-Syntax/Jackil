/* Wiki home (moved out of wiki/home.html's inline block). */
// "/" jumps to the wiki search, as on the website docs.
document.addEventListener('keydown', (e) => {
  if (e.key !== '/' || e.target.closest('input, textarea, select, [contenteditable]')) return;
  const box = document.querySelector('[data-wk-search]');
  if (box) { e.preventDefault(); box.focus(); }
});
