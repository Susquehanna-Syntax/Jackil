/* The lines of a quote, a contract or an invoice. The sums shown here are a help while typing; the server
   works them out again when it saves. */
(() => {
  const form = document.getElementById('crm-document');
  if (!form) return;
  const lines = document.getElementById('crm-lines');
  const blank = document.getElementById('crm-line');
  const total = form.querySelector('[name=lines-TOTAL_FORMS]');
  const catalog = JSON.parse(document.getElementById('crm-catalog').textContent);

  const field = (line, name) => line.querySelector(`[name$="-${name}"]`);
  // Only a quote has both kinds. The others have one sum, in the second place.
  const monthly = (line) => field(line, 'recurring')?.checked ?? true;

  /* "12.5" with two places is 1250n: whole numbers, so nothing is ever 0.1 + 0.2. */
  function whole(text, places) {
    const match = /^(\d*)(?:\.(\d*))?$/.exec(String(text).trim());
    if (!match || !(match[1] || match[2])) return 0n;
    return BigInt((match[1] || '0') + (match[2] || '').padEnd(places, '0').slice(0, places));
  }

  // Half a cent goes up, as on the server.
  const round = (amount, by) => (amount * 2n + by) / (by * 2n);

  function sums(line) {
    const value = (name, places) => whole(field(line, name).value, places);
    const off = 100000n - value('discount', 3);
    const net = round(value('quantity', 2) * value('unit_price', 2) * off, 10000000n);
    return { net, tax: round(net * value('tax_rate', 3), 100000n) };
  }

  function shown(amount) {
    const text = String(amount).padStart(3, '0');
    return `${text.slice(0, -2).replace(/\B(?=(\d{3})+$)/g, ',')}.${text.slice(-2)}`;
  }

  function update() {
    const totals = { once: 0n, monthly: 0n };
    for (const line of lines.children) {
      if (line.hidden) continue;
      const { net, tax } = sums(line);
      line.querySelector('[data-sum]').textContent = shown(net);
      totals[monthly(line) ? 'monthly' : 'once'] += net + tax;
    }
    for (const [name, amount] of Object.entries(totals)) {
      const place = form.querySelector(`[data-total=${name}]`);
      if (place) place.textContent = shown(amount);
    }
  }

  function add(item) {
    const holder = document.createElement('div');
    holder.innerHTML = blank.innerHTML.replaceAll('__prefix__', total.value);
    const line = holder.firstElementChild;
    total.value = Number(total.value) + 1;
    field(line, 'tax_rate').value = item ? item.tax : form.dataset.tax;
    if (item) {
      if (field(line, 'catalog_item')) field(line, 'catalog_item').value = item.id;
      field(line, 'description').value = item.description;
      field(line, 'unit_price').value = item.price;
      if (field(line, 'recurring')) field(line, 'recurring').checked = item.monthly;
    }
    lines.append(line);
    field(line, item ? 'quantity' : 'description').focus();
    update();
  }

  document.getElementById('crm-add').addEventListener('click', () => add(null));
  document.getElementById('crm-pick')?.addEventListener('change', (event) => {
    const item = catalog.find((one) => String(one.id) === event.target.value);
    event.target.value = '';
    if (item) add(item);
  });
  lines.addEventListener('click', (event) => {
    if (!event.target.closest('[data-remove]')) return;
    const line = event.target.closest('[data-line]');
    // Kept in the form, so the numbers of the others stay in order.
    field(line, 'DELETE').checked = true;
    line.hidden = true;
    line.querySelectorAll('[required]').forEach((input) => input.removeAttribute('required'));
    update();
  });
  lines.addEventListener('input', update);
  update();
})();
