/* Tabs without a page load. A link in a [data-swap] element, or one that carries
 * data-swap itself, fetches its page and only the content beside the sidebar is
 * replaced. The address, Back and the title work as they always do, and when
 * anything is out of the ordinary the browser simply follows the link.
 *
 * Scripts listen for "jackil:page" to set up what is new on the page.
 */
(() => {
  let last = 0;
  let controller = null;
  let shown = location.pathname + location.search;

  const main = () => document.querySelector('main.main');

  // Asked now: a script that arrives with a page's content is there, but never ran.
  const have = new Set([...document.scripts].map((script) => script.src));

  /** The page's own scripts. One that runs already is not loaded twice. */
  function loadScripts(page) {
    const missing = [...page.querySelectorAll('script[src]')].filter((script) => !have.has(script.src));
    return Promise.all(missing.map((script) => new Promise((done) => {
      have.add(script.src);
      const tag = document.createElement('script');
      tag.src = script.src;
      tag.onload = done;
      tag.onerror = done;
      document.body.append(tag);
    })));
  }

  /** The sidebar stays as it is, folded groups and all. Only its marks move. */
  function markSidebar(page) {
    const fresh = [...page.querySelectorAll('.sidebar a[href]')];
    document.querySelectorAll('.sidebar a[href]').forEach((link) => {
      const same = fresh.find((other) => other.getAttribute('href') === link.getAttribute('href') && other.classList.contains('sb-sub') === link.classList.contains('sb-sub'));
      if (!same) return;
      link.classList.toggle('active', same.classList.contains('active'));
      if (same.hasAttribute('aria-current')) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });
  }

  async function swap(url, { push }) {
    const mine = ++last;
    if (controller) controller.abort();
    controller = new AbortController();
    main().setAttribute('aria-busy', 'true');
    let page;
    let address;
    try {
      const answer = await fetch(url, { credentials: 'same-origin', signal: controller.signal });
      const type = answer.headers.get('Content-Type') || '';
      if (!answer.ok || !type.startsWith('text/html')) throw new Error('Not a page to show here.');
      page = new DOMParser().parseFromString(await answer.text(), 'text/html');
      address = answer.url;
      if (!page.querySelector('main.main')) throw new Error('Not a page of the app.');
    } catch (err) {
      // A newer click took over, or the browser has to deal with it.
      if (mine === last) location.assign(url);
      return;
    }
    if (mine !== last) return;
    const from = document.activeElement?.closest('a')?.getAttribute('href');
    if (push) history.pushState(null, '', address);
    shown = location.pathname + location.search;
    document.title = page.title;
    // A dialog that was open goes with the page it belonged to.
    JackilModal.stack.length = 0;
    const box = main();
    box.classList.add('is-swapped');
    box.replaceChildren(...page.querySelector('main.main').childNodes);
    box.removeAttribute('aria-busy');
    box.scrollTop = 0;
    markSidebar(page);
    // The keyboard stays on the tab it chose.
    const again = from && [...box.querySelectorAll('[data-swap] a, a[data-swap]')].find((link) => link.getAttribute('href') === from);
    if (again) again.focus({ preventScroll: true });
    await loadScripts(page);
    if (mine === last) document.dispatchEvent(new CustomEvent('jackil:page', { detail: { root: box } }));
  }

  document.addEventListener('click', (event) => {
    const link = event.target.closest?.('[data-swap] a[href], a[data-swap]');
    if (!link || link.hasAttribute('data-no-swap') || !main() || event.defaultPrevented) return;
    const plain = event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
    if (!plain || link.target || link.hasAttribute('download') || link.origin !== location.origin) return;
    event.preventDefault();
    swap(link.href, { push: true });
  });

  window.addEventListener('popstate', () => {
    // A jump to an anchor of the same page changes nothing here.
    if (location.pathname + location.search !== shown && main()) swap(location.href, { push: false });
  });
})();
