/* Civil SSO settings page (moved out of civilsso/settings.html). */
(function () {
  const $ = id => document.getElementById(id);
  function csrf() { return (document.cookie.match(/csrftoken=([^;]+)/) || [])[1] || ''; }
  function render(d) {
    $('url').value = d.url || '';
    $('slug').value = d.app_slug || '';
    $('enabled').checked = !!d.enabled;
    $('env-note').hidden = !d.env_override;
    $('state').textContent = d.active
      ? `Active against ${d.effective_url} — verification key ${d.key_cached ? 'cached' : 'not yet fetched'}.`
      : 'Civil sign-in is off; using local accounts only.';
  }
  async function post(extra) {
    const body = { url: $('url').value.trim(), app_slug: $('slug').value.trim(),
                   enabled: $('enabled').checked, ...(extra || {}) };
    const r = await fetch('/api/v1/civil/settings/', { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
      credentials: 'same-origin', body: JSON.stringify(body) });
    const d = await r.json();
    render(d);
    if (extra && extra.test) showToast(d.test_ok ? 'Reached Civil and fetched its key.' : 'Could not reach Civil.', d.test_ok ? 'success' : 'error');
  }
  fetch('/api/v1/civil/settings/', { credentials: 'same-origin' }).then(r => r.json()).then(render);
  $('save').addEventListener('click', () => post());
  $('test').addEventListener('click', () => post({ test: true, refresh_key: true }));
})();
