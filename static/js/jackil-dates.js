/* A calendar and clock of our own for date and time fields.
 *
 * The field stays the browser's: it can be typed in, and its value, limits and
 * checks work as always. Only what opens from it is ours, for every
 * input[type=date], [type=time] and [type=datetime-local], also ones added later.
 */
(() => {
  const FIELD = 'input[type="date"], input[type="time"], input[type="datetime-local"]';
  const pad = (number) => String(number).padStart(2, '0');
  const isoDay = (day) => `${day.getFullYear()}-${pad(day.getMonth() + 1)}-${pad(day.getDate())}`;
  const lang = document.documentElement.lang || undefined;

  let box = null; // what is open
  let field = null; // the field it belongs to
  let month = null; // the first day of the month on show
  let day = ''; // the chosen day, 2026-12-23
  let time = ''; // the chosen time, 14:30

  const hasDay = () => field.type !== 'time';
  const hasTime = () => field.type !== 'date';

  /** The first day of a week here: 0 for Sunday, 1 for Monday. */
  function weekStart() {
    try {
      const locale = new Intl.Locale(navigator.language);
      const week = locale.getWeekInfo ? locale.getWeekInfo() : locale.weekInfo;
      return week.firstDay % 7;
    } catch (err) {
      return 1;
    }
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    if (tag === 'button') node.type = 'button';
    return node;
  }

  /** Whether the field takes *iso*, a day, going by its min and max. */
  function allowed(iso) {
    const from = field.min.slice(0, 10);
    const to = field.max.slice(0, 10);
    return (!from || iso >= from) && (!to || iso <= to);
  }

  function write() {
    let value = day;
    if (field.type === 'time') value = time;
    else if (hasTime()) value = day && `${day}T${time || '09:00'}`;
    if (field.value === value) return;
    field.value = value;
    field.dispatchEvent(new Event('input', { bubbles: true }));
    field.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function calendar() {
    const part = el('div', 'dp-calendar');
    const head = el('div', 'dp-head');
    const back = el('button', 'dp-step', '‹');
    const next = el('button', 'dp-step', '›');
    back.setAttribute('aria-label', 'Previous month');
    next.setAttribute('aria-label', 'Next month');
    back.dataset.dpMonth = '-1';
    next.dataset.dpMonth = '1';
    const name = el('b', '', month.toLocaleDateString(lang, { month: 'long', year: 'numeric' }));
    name.setAttribute('aria-live', 'polite');
    head.append(back, name, next);

    const grid = el('div', 'dp-days');
    const first = weekStart();
    const lead = (month.getDay() - first + 7) % 7;
    for (let i = 0; i < 7; i += 1) {
      // 1 January 2023 was a Sunday.
      grid.append(el('span', 'dp-week', new Date(2023, 0, 1 + first + i).toLocaleDateString(lang, { weekday: 'short' })));
    }
    const today = isoDay(new Date());
    for (let i = 0; i < 42; i += 1) {
      const date = new Date(month.getFullYear(), month.getMonth(), 1 - lead + i);
      if (i >= 35 && i % 7 === 0 && date.getMonth() !== month.getMonth()) break;
      const iso = isoDay(date);
      const button = el('button', 'dp-day', date.getDate());
      button.dataset.dpDay = iso;
      button.setAttribute('aria-label', date.toLocaleDateString(lang, { dateStyle: 'full' }));
      button.classList.toggle('is-other', date.getMonth() !== month.getMonth());
      button.classList.toggle('is-today', iso === today);
      if (iso === day) button.setAttribute('aria-pressed', 'true');
      button.disabled = !allowed(iso);
      button.tabIndex = -1;
      grid.append(button);
    }
    part.append(head, grid);
    return part;
  }

  function clock() {
    const part = el('div', 'dp-clock');
    part.setAttribute('role', 'listbox');
    part.setAttribute('aria-label', 'Time');
    const times = [];
    for (let minutes = 0; minutes < 24 * 60; minutes += 30) times.push(`${pad(Math.floor(minutes / 60))}:${pad(minutes % 60)}`);
    // One that was typed, 09:10, has its place in the list as well.
    if (time && !times.includes(time)) times.push(time);
    times.sort().forEach((value) => {
      const [hours, minutes] = value.split(':');
      const words = new Date(2023, 0, 1, hours, minutes).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
      const button = el('button', 'dp-time', words);
      button.dataset.dpTime = value;
      button.setAttribute('role', 'option');
      button.setAttribute('aria-selected', String(value === time));
      button.tabIndex = -1;
      part.append(button);
    });
    return part;
  }

  function foot() {
    const part = el('div', 'dp-foot');
    if (!field.required) {
      const clear = el('button', 'btn btn-ghost btn-sm', 'Clear');
      clear.dataset.dpClear = '';
      part.append(clear);
    }
    if (hasDay() && allowed(isoDay(new Date()))) {
      const today = el('button', 'btn btn-outline btn-sm', 'Today');
      today.dataset.dpDay = isoDay(new Date());
      part.append(today);
    }
    if (hasDay() && hasTime()) {
      const done = el('button', 'btn btn-mint btn-sm', 'Done');
      done.dataset.dpDone = '';
      part.append(done);
    }
    return part;
  }

  /** Draw it, and give the keyboard the day or time it should start from. */
  function draw(focusDay) {
    const scrolled = box.querySelector('.dp-clock')?.scrollTop;
    const parts = el('div', 'dp-parts');
    if (hasDay()) parts.append(calendar());
    if (hasTime()) parts.append(clock());
    const end = foot();
    box.replaceChildren(parts, ...(end.children.length ? [end] : []));
    const list = box.querySelector('.dp-clock');
    if (list) {
      const start = list.querySelector('[aria-selected="true"]') || list.querySelector('[data-dp-time="09:00"]');
      start.tabIndex = 0;
      list.scrollTop = scrolled ?? start.offsetTop - list.clientHeight / 2;
    }
    if (hasDay()) {
      const start = box.querySelector(`.dp-day[data-dp-day="${focusDay || day || isoDay(new Date())}"]`) || box.querySelector('.dp-day:not(.is-other)');
      start.tabIndex = 0;
      if (focusDay) start.focus();
    }
  }

  function place() {
    const at = field.getBoundingClientRect();
    const size = box.getBoundingClientRect();
    const below = at.bottom + 6 + size.height <= innerHeight || at.top < size.height + 6;
    box.style.top = `${Math.max(8, below ? Math.min(at.bottom + 6, innerHeight - size.height - 8) : at.top - size.height - 6)}px`;
    box.style.left = `${Math.max(8, Math.min(at.left, innerWidth - size.width - 8))}px`;
  }

  function close(back) {
    if (!box) return;
    const from = field;
    const open = box;
    box = null;
    field = null;
    open.remove();
    if (back) from.focus();
  }

  function open(input, keyboard) {
    close();
    field = input;
    day = input.type === 'time' ? '' : input.value.slice(0, 10);
    time = input.type === 'date' ? '' : input.value.slice(-5);
    const start = day ? new Date(`${day}T00:00`) : new Date();
    month = new Date(start.getFullYear(), start.getMonth(), 1);
    box = el('div', 'dp');
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-label', hasDay() ? 'Choose a date' : 'Choose a time');
    // Beside the field, so an open dialog still has it inside; on top of everything.
    box.popover = 'manual';
    input.after(box);
    box.showPopover();
    draw();
    place();
    if (keyboard) box.querySelector('[tabindex="0"]').focus();
  }

  function choose(button) {
    const data = button.dataset;
    if ('dpMonth' in data) {
      month = new Date(month.getFullYear(), month.getMonth() + Number(data.dpMonth), 1);
      draw();
      box.querySelector(`[data-dp-month="${data.dpMonth}"]`).focus();
      return;
    }
    if ('dpClear' in data) {
      day = '';
      time = '';
      write();
      close(true);
      return;
    }
    if (data.dpDay) {
      day = data.dpDay;
      month = new Date(`${day.slice(0, 7)}-01T00:00`);
      if (hasTime() && !time) time = '09:00';
    }
    if (data.dpTime) {
      time = data.dpTime;
      if (hasDay() && !day) day = isoDay(new Date());
    }
    write();
    // With a day and a time there may be more to choose.
    if ('dpDone' in data || !(hasDay() && hasTime())) close(true);
    else draw(data.dpDay);
  }

  const DAY_KEYS = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 };

  function boxKey(event) {
    if (event.key === 'Escape') {
      event.preventDefault();
      // A dialog around the field stays open.
      event.stopPropagation();
      close(true);
      return;
    }
    const step = DAY_KEYS[event.key];
    const at = event.target;
    if (at.dataset.dpTime && (event.key === 'ArrowUp' || event.key === 'ArrowDown')) {
      event.preventDefault();
      (event.key === 'ArrowUp' ? at.previousElementSibling : at.nextElementSibling)?.focus();
      return;
    }
    if (!at.classList.contains('dp-day') || !(step || event.key === 'PageUp' || event.key === 'PageDown')) return;
    event.preventDefault();
    const to = new Date(`${at.dataset.dpDay}T00:00`);
    if (step) to.setDate(to.getDate() + step);
    else to.setMonth(to.getMonth() + (event.key === 'PageUp' ? -1 : 1));
    if (!allowed(isoDay(to))) return;
    month = new Date(to.getFullYear(), to.getMonth(), 1);
    draw(isoDay(to));
  }

  // The browser's own calendar opens from a click, a space or alt+down: ours does instead.
  document.addEventListener('click', (event) => {
    if (box && box.contains(event.target)) {
      const button = event.target.closest('button');
      if (button) choose(button);
      return;
    }
    const input = event.target.closest?.(FIELD);
    if (!input || input.disabled || input.readOnly) {
      close();
      return;
    }
    event.preventDefault();
    if (field !== input) open(input);
  });
  document.addEventListener('keydown', (event) => {
    if (box && box.contains(event.target)) {
      boxKey(event);
      return;
    }
    const input = event.target.closest?.(FIELD);
    if (!input || input.disabled || input.readOnly) return;
    if (event.key === ' ' || event.key === 'F4' || (event.altKey && event.key === 'ArrowDown')) {
      event.preventDefault();
      open(input, true);
    } else if (event.key === 'Escape' && box) {
      event.stopPropagation();
      close();
    } else if (box) {
      close(); // typing instead
    }
  }, true);
  document.addEventListener('focusin', (event) => {
    if (box && !box.contains(event.target) && event.target !== field) close();
  });
  addEventListener('resize', () => close());
  document.addEventListener('scroll', (event) => { if (box && !box.contains(event.target)) close(); }, true);
  document.addEventListener('jackil:page', () => { box = null; field = null; });
})();
