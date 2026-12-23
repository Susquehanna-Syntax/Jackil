/* Ticket page (templates/tickets/detail.html). URLs come from data-*
   attributes on #macro_btn; who is picked where is jackil-pick.js. */
(function () {
  document.addEventListener('DOMContentLoaded', function() {
    const stars = document.querySelectorAll('#csat_stars .csat-star');
    const scoreInput = document.getElementById('csat_score');
    stars.forEach(function(star) {
      star.addEventListener('click', function() {
        const s = parseInt(star.dataset.score);
        scoreInput.value = s;
        stars.forEach(x => x.classList.toggle('on', parseInt(x.dataset.score) <= s));
      });
    });
  });

  /* ---- Suggested articles: "Insert link" writes a Markdown link into the reply.
     A textarea holds plain text, so nothing is HTML-escaped here; only the
     brackets that would end the link text early are. ---- */
  (function () {
    const composer = document.getElementById('composer');
    const input = composer ? composer.querySelector('.composer-input') : null;

    function mdLinkText(value) {
      return String(value).replace(/([\\\[\]])/g, '\\$1');
    }

    document.querySelectorAll('[data-insert-article]').forEach(function (card) {
      const title = mdLinkText(card.getAttribute('data-article-title') || '');
      const url = card.getAttribute('data-article-url') || '';
      card.addEventListener('click', function () {
        if (!input) return;
        const link = `[${title}](${url})`;
        const caret = input.selectionEnd === null ? input.value.length : input.selectionEnd;
        const before = input.value.slice(0, caret);
        const after = input.value.slice(caret);
        const glue = before.length && !/\s$/.test(before) ? ' ' : '';
        input.value = before + glue + link + after;
        input.focus();
        const end = before.length + glue.length + link.length;
        input.setSelectionRange(end, end);
      });
    });
  })();

  document.addEventListener('DOMContentLoaded', function() {
    // Both ways in open the window as the server drew it, whatever was picked and cancelled before.
    ['assign_trigger', 'manage_trigger'].forEach(function(id) {
      const trigger = document.getElementById(id);
      if (!trigger) return;
      trigger.addEventListener('click', function() {
        document.querySelector('#manage_modal form').reset();
        JackilModal.open('manage_modal', trigger);
      });
    });

    // ── Composer: reply/note tabs + attachment filenames ──
    const composer = document.getElementById('composer');
    if (composer) {
      const tabs = composer.querySelectorAll('.composer-tab');
      const input = composer.querySelector('.composer-input');
      const send = document.getElementById('composer_send');
      tabs.forEach(function(tab) {
        tab.addEventListener('click', function() {
          tabs.forEach(t => t.classList.remove('active'));
          tab.classList.add('active');
          tab.querySelector('input[type=radio]').checked = true;
          const isNote = tab.dataset.kind === 'note';
          composer.classList.toggle('note-mode', isNote);
          input.placeholder = isNote ? 'Write an internal note (only staff can see this)…' : 'Write a reply…';
          send.textContent = isNote ? 'Add Note' : 'Send Reply';
          send.classList.toggle('btn-lav', !isNote);
          send.classList.toggle('btn-peach', isNote);
        });
      });
      const fileInput = document.getElementById('composer_files');
      const fileNames = document.getElementById('composer_filenames');
      if (fileInput) {
        fileInput.addEventListener('change', function() {
          const names = Array.from(fileInput.files).map(f => f.name);
          fileNames.textContent = names.length ? names.join(', ') : '';
        });
      }

      const addCopied = document.getElementById('add_copied');
      if (addCopied) {
        addCopied.addEventListener('click', function() {
          const cc = addCopied.form.elements.cc;
          cc.value = [cc.value, addCopied.dataset.addresses].filter(Boolean).join(', ');
          document.getElementById('copied_only').remove();
          cc.focus();
        });
      }

      // Macros: pick one, and its text goes into the reply.
      const macroBtn = document.getElementById('macro_btn');
      if (macroBtn) {
        const { macroListUrl, macroRenderUrl, ticketId } = macroBtn.dataset;
        macroBtn.addEventListener('click', async function() {
          try {
            const { macros } = await apiJson(macroListUrl);
            const items = macros.map((m) => ({ id: String(m.id), name: m.name, note: m.body }));
            const picked = await JackilPick.ask({ title: 'Use a macro', items });
            if (!picked) return;
            const [{ id }] = picked;
            const macro = await apiJson(`${macroRenderUrl}?macro=${encodeURIComponent(id)}&ticket=${encodeURIComponent(ticketId)}`);
            input.value = input.value ? input.value + '\n\n' + macro.body : macro.body;
            input.focus();
            if (macro.does) willDo(id, macro.does);
            if (macro.unknown.length) showToast('Not filled in, please check: ' + macro.unknown.join(', '), 'error');
          } catch (err) {
            showToast('The macro could not be loaded. Try again.', 'error');
          }
        });
        // What the macro will do to the ticket, with its id for the form. Taking
        // it off leaves the text.
        const does = document.getElementById('composer_does');
        function willDo(id, text) {
          if (does.querySelector('input[value="' + CSS.escape(id) + '"]')) return;
          const chip = document.createElement('button');
          const field = document.createElement('input');
          chip.type = 'button';
          chip.className = 'attachment-chip';
          chip.title = 'Leave this out';
          chip.textContent = 'Also: ' + text + ' ×';
          field.type = 'hidden'; field.name = 'macro'; field.value = id;
          chip.append(field);
          chip.addEventListener('click', () => { chip.remove(); input.focus(); });
          does.append(chip);
        }
      }
    }
  });
})();

/* Who else has this ticket open: say so, and ask, every 30 seconds. */
(function () {
  const line = document.getElementById('ticket_viewers');
  if (!line) return;
  const token = document.querySelector('[name=csrfmiddlewaretoken]').value;

  function ask() {
    if (document.hidden) return;
    fetch(line.dataset.url, { method: 'POST', credentials: 'same-origin', headers: { 'X-CSRFToken': token } })
      .then(function (response) { return response.ok ? response.json() : { viewers: [] }; })
      .then(function (data) {
        const names = data.viewers;
        const text = names.length === 1 ? line.dataset.one : line.dataset.many;
        line.textContent = text.replace('{names}', names.join(', '));
        line.hidden = !names.length;
      })
      .catch(function () {});
  }

  ask();
  setInterval(ask, 30000);
  document.addEventListener('visibilitychange', ask);
})();
