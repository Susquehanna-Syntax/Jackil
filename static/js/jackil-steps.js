/* A long form as a few short steps.
 *
 *   <form data-steps="new">          or "edit": every step and Save can be reached at once
 *     <section data-step="Client" data-step-note="Who is it for?"> … </section>
 *     <div data-step-nav> …the submit button… </div>
 *
 * Without this script it is the ordinary form, all of it under each other. A field the
 * browser or the server refuses brings back its own step.
 */
(() => {
  function start(form) {
    const steps = [...form.querySelectorAll('[data-step]')];
    const nav = form.querySelector('[data-step-nav]');
    const save = nav.querySelector('[type="submit"]:not([form])');
    const any = form.dataset.steps === 'edit';
    let now = 0;
    let furthest = any ? steps.length - 1 : 0;

    const path = document.createElement('ol');
    path.className = 'steps-path';
    path.innerHTML = steps.map((step, i) => `<li><button type="button" data-go="${i}">${i + 1}. ${escHtml(step.dataset.step)}<span>${escHtml(step.dataset.stepNote || '')}</span></button></li>`).join('');
    steps[0].before(path);
    const back = Object.assign(document.createElement('button'), { type: 'button', className: 'btn btn-ghost', textContent: 'Back' });
    const next = Object.assign(document.createElement('button'), { type: 'button', className: 'btn btn-lav', textContent: 'Next' });
    nav.prepend(back);
    save.before(next);

    function show(i, focus) {
      now = i;
      furthest = Math.max(furthest, i);
      const last = i === steps.length - 1;
      steps.forEach((step, at) => { step.hidden = at !== i; });
      path.querySelectorAll('button').forEach((button, at) => {
        button.disabled = at > furthest;
        if (at === i) button.setAttribute('aria-current', 'step');
        else button.removeAttribute('aria-current');
      });
      back.hidden = !i;
      next.hidden = last;
      save.hidden = !last && !any;
      // Two buttons of the same weight would both look like the way on.
      save.classList.toggle('btn-lav', last);
      save.classList.toggle('btn-outline', !last);
      if (focus) path.querySelector('[aria-current]').focus({ preventScroll: true });
      form.dispatchEvent(new CustomEvent('jackil:step', { bubbles: true, detail: { step: steps[i] } }));
    }

    /** Whether the open step is filled in; the browser says what is missing. */
    function fine() {
      const field = [...steps[now].querySelectorAll('input, select, textarea')].find((one) => !one.checkValidity());
      if (!field) return true;
      // The browser cannot point at a select that shows as a button (jackil-pick.js).
      const button = field.hidden && document.getElementById(`${field.id}_pick`);
      if (button) {
        button.focus();
        showToast(field.options?.[0]?.textContent.trim() || 'Choose one first.', 'error');
      } else field.reportValidity();
      return false;
    }

    function go(i) {
      if (i > now && !fine()) return;
      show(i, true);
      window.scrollTo({ top: 0, behavior: 'auto' });
    }

    path.addEventListener('click', (event) => {
      const button = event.target.closest('[data-go]');
      if (button) go(Number(button.dataset.go));
    });
    back.addEventListener('click', () => go(now - 1));
    next.addEventListener('click', () => go(now + 1));
    form.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' || next.hidden || !event.target.matches('input')) return;
      event.preventDefault();
      go(now + 1);
    });
    form.addEventListener('submit', (event) => {
      const wrong = steps.findIndex((step) => step.querySelector(':invalid'));
      if (wrong < 0) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      show(wrong, false);
      fine();
    });
    show(Math.max(0, steps.findIndex((step) => step.querySelector('.field-error'))), false);
  }

  const init = (root) => root.querySelectorAll('form[data-steps]:not([data-steps-ready])').forEach((form) => {
    form.dataset.stepsReady = '1';
    start(form);
  });
  document.addEventListener('DOMContentLoaded', () => init(document));
  document.addEventListener('jackil:page', (event) => init(event.detail.root));
})();
