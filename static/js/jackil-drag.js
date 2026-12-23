/* Dragging cards between lists and within them, with a mouse or a finger.
 *
 *   [data-drag-area]            everything that belongs together
 *     [data-drag-zone]          where a card may be let go: a whole column, not just its cards
 *       [data-drag-list]        the element that holds the cards (it can be the zone itself)
 *         [data-drag-item]      a card
 *
 * data-drag-area="own"          a card stays in its own list; only the order changes
 * data-drag-area="unsorted"     only the list counts, not the place in it
 * data-drag-strip               a row of lists that scrolls sideways, when it is not the area itself
 *
 * This only shows where the card would land. Letting go sends "jackil:drop" from the
 * list, with the card and the one it goes above (or null): {item, before}. The page does
 * the rest. With a mouse a drag starts after a few pixels, so clicking still works; with
 * a finger after a short hold, so scrolling still works. Escape puts the card back.
 */
(() => {
  const FEW_PIXELS = 5;
  const HOLD_MS = 280;
  const EDGE = 60;

  /** The drag going on, or the press that may become one. */
  let drag = null;

  const zones = (area) => [...area.querySelectorAll('[data-drag-zone]')];
  const listIn = (zone) => (zone.matches('[data-drag-list]') ? zone : zone.querySelector('[data-drag-list]'));

  function press(event) {
    if (event.button !== 0 || drag) return;
    const item = event.target.closest('[data-drag-item]');
    const area = item && item.closest('[data-drag-area]');
    if (!area || event.target.closest('button, input, select, textarea')) return;
    drag = { item, area, x: event.clientX, y: event.clientY, on: false, id: event.pointerId };
    if (event.pointerType !== 'mouse') drag.hold = setTimeout(lift, HOLD_MS);
  }

  /** The card leaves its place: a copy follows the pointer, a gap shows where it lands. */
  function lift() {
    const { item } = drag;
    const box = item.getBoundingClientRect();
    const ghost = item.cloneNode(true);
    ghost.removeAttribute('data-drag-item');
    ghost.classList.add('drag-ghost');
    ghost.style.width = `${box.width}px`;
    const gap = document.createElement(item.tagName === 'LI' ? 'li' : 'div');
    gap.className = 'drag-gap';
    gap.style.height = `${box.height}px`;
    Object.assign(drag, { on: true, ghost, gap, dx: drag.x - box.left, dy: drag.y - box.top });
    document.body.append(ghost);
    document.body.classList.add('is-dragging');
    item.classList.add('drag-from');
    follow();
    scroll();
  }

  /** The card the dragged one goes above, or null for the end of the list. */
  function cardBelow(list) {
    const cards = [...list.querySelectorAll('[data-drag-item]')].filter((card) => card !== drag.item);
    const boxes = cards.map((card) => card.getBoundingClientRect());
    // With two cards only one is left to compare, so the dragged one counts too.
    const tops = [...list.querySelectorAll('[data-drag-item]')].map((card) => card.getBoundingClientRect().top);
    const sideBySide = tops.some((top, i) => i && Math.abs(top - tops[i - 1]) < 4);
    return cards.find((_card, i) => {
      const box = boxes[i];
      if (!sideBySide) return drag.y < box.top + box.height / 2;
      return drag.y < box.top || (drag.y < box.bottom && drag.x < box.left + box.width / 2);
    }) || null;
  }

  function zoneAt() {
    const own = drag.area.dataset.dragArea === 'own' ? drag.item.closest('[data-drag-zone]') : null;
    return zones(drag.area).find((zone) => {
      const box = zone.getBoundingClientRect();
      // Beside a column counts by its width: under a short one is still that one.
      const across = drag.x >= box.left && drag.x <= box.right;
      const down = drag.y >= box.top && (drag.y <= box.bottom || zone.hasAttribute('data-drag-below'));
      return across && down && (!own || zone === own);
    });
  }

  function follow() {
    drag.ghost.style.transform = `translate(${drag.x - drag.dx}px, ${drag.y - drag.dy}px)`;
    const zone = zoneAt();
    zones(drag.area).forEach((other) => other.classList.toggle('drag-over', other === zone));
    drag.list = zone ? listIn(zone) : null;
    if (!drag.list) { drag.gap.remove(); return; }
    const home = drag.item.closest('[data-drag-list]') === drag.list;
    const unsorted = drag.area.dataset.dragArea === 'unsorted';
    drag.before = unsorted ? null : cardBelow(drag.list);
    const next = drag.item.nextElementSibling === drag.gap ? drag.gap.nextElementSibling : drag.item.nextElementSibling;
    drag.same = home && (unsorted || drag.before === next);
    if (drag.same) { drag.gap.remove(); return; }
    // Under the last card, but above whatever else ends the list.
    if (drag.before) drag.before.before(drag.gap);
    else if (unsorted) drag.list.prepend(drag.gap);
    else drag.list.append(drag.gap);
  }

  /** Near an edge the page, or the row of columns, moves along. */
  function scroll() {
    if (!drag || !drag.on) return;
    const step = (at, from, to) => (at < from + EDGE ? -12 : at > to - EDGE ? 12 : 0);
    const page = document.querySelector('main.main') || document.scrollingElement;
    const strip = (drag.list && drag.list.closest('[data-drag-strip]')) || drag.area;
    const box = strip.getBoundingClientRect();
    const down = step(drag.y, 0, window.innerHeight);
    const across = step(drag.x, Math.max(0, box.left), Math.min(window.innerWidth, box.right));
    if (down) { page.scrollBy(0, down); window.scrollBy(0, down); }
    if (across) strip.scrollBy(across, 0);
    if (down || across) follow();
    requestAnimationFrame(scroll);
  }

  function move(event) {
    if (!drag || event.pointerId !== drag.id) return;
    const far = Math.hypot(event.clientX - drag.x, event.clientY - drag.y);
    if (!drag.on) {
      if (far < FEW_PIXELS) return;
      // A finger that moves at once is scrolling.
      if (drag.hold) { stop(); return; }
      lift();
    }
    drag.x = event.clientX;
    drag.y = event.clientY;
    follow();
  }

  function stop() {
    if (!drag) return null;
    const done = drag;
    clearTimeout(done.hold);
    drag = null;
    if (!done.on) return null;
    done.ghost.remove();
    done.gap.remove();
    done.item.classList.remove('drag-from');
    document.body.classList.remove('is-dragging');
    zones(done.area).forEach((zone) => zone.classList.remove('drag-over'));
    // The click that ends a drag does not open the card.
    const quiet = (click) => { click.preventDefault(); click.stopPropagation(); };
    document.addEventListener('click', quiet, { capture: true, once: true });
    setTimeout(() => document.removeEventListener('click', quiet, true), 50);
    return done;
  }

  function release(event) {
    if (!drag || event.pointerId !== drag.id) return;
    const done = stop();
    if (!done || !done.list || done.same) return;
    done.list.dispatchEvent(new CustomEvent('jackil:drop', { bubbles: true, detail: { item: done.item, before: done.before } }));
  }

  document.addEventListener('pointerdown', press);
  document.addEventListener('pointermove', move);
  document.addEventListener('pointerup', release);
  document.addEventListener('pointercancel', stop);
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && drag && drag.on) { event.preventDefault(); event.stopPropagation(); stop(); }
  }, true);
  document.addEventListener('touchmove', (event) => { if (drag && drag.on) event.preventDefault(); }, { passive: false });
  document.addEventListener('contextmenu', (event) => { if (drag && drag.hold) event.preventDefault(); });
  // The browser's own dragging of links and pictures would take over.
  document.addEventListener('dragstart', (event) => { if (event.target.closest?.('[data-drag-area] [data-drag-item]')) event.preventDefault(); });
})();
