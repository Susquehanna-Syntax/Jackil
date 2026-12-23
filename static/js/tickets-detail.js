/* Ticket page (templates/tickets/detail.html). URLs come from data-*
   attributes on #manage_modal and #macro_btn. */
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

  // Names, departments and macro text are user-controlled: escape before innerHTML.
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function(c) {
      return {"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}[c];
    });
  }
  document.addEventListener('DOMContentLoaded', function() {
    const modal = document.getElementById('manage_modal');
    const trigger = document.getElementById('assign_trigger');
    const manageTrigger = document.getElementById('manage_trigger');
    const closeBtn = document.getElementById('manage_close');
    const cancelBtn = document.getElementById('manage_cancel');
    const searchInput = document.getElementById('modal_search');
    const resultsEl = document.getElementById('search_results');
    const tagsEl = document.getElementById('selected_tags');
    const hiddenInput = document.getElementById('assigned_users_input');
    // Rendered by the server; read once, since choosing people rewrites it.
    const assignedIds = hiddenInput.value.split(',').filter(Boolean).map(Number);

    let selectedIds = new Set();
    let allUsers = [];

    function openManage(triggerEl) {
      selectedIds.clear();
      assignedIds.forEach(function(id) { selectedIds.add(id); });
      updateTags();
      updateHiddenInput();
      searchInput.value = '';
      JackilModal.open('manage_modal', triggerEl || document.activeElement);
      searchInput.focus();
      fetchUsers('');
    }

    function closeManage() {
      JackilModal.close();
    }

    function updateTags() {
      if (selectedIds.size === 0) {
        tagsEl.innerHTML = '';
        return;
      }
      let html = '';
      selectedIds.forEach(function(id) {
        const user = allUsers.find(u => u.pk === id);
        if (user) {
          const name = user.first_name || user.last_name || user.username;
          html += '<span class="modal-selected-tag">' +
            esc(name) +
            '<button type="button" class="modal-selected-tag-remove" data-id="' + id + '">&times;</button>' +
            '</span>';
        }
      });
      tagsEl.innerHTML = html;
    }


    function updateHiddenInput() {
      hiddenInput.value = Array.from(selectedIds).join(',');
    }

    function fetchUsers(query) {
      fetch(modal.dataset.userSearchUrl + '?q=' + encodeURIComponent(query))
        .then(function(r) { return r.json(); })
        .then(function(data) {
          allUsers = data.users || [];
          renderResults();
        });
    }

    function renderResults() {
      if (allUsers.length === 0) {
        resultsEl.innerHTML = '<div class="modal-empty">No team members found.</div>';
        return;
      }
      let html = '';
      allUsers.forEach(function(user) {
        const name = [user.first_name, user.last_name].filter(Boolean).join(' ') || user.username;
        const isSelected = selectedIds.has(user.pk);
        const dept = user.department ? ' · ' + user.department : '';
        html += '<div class="modal-user-item' + (isSelected ? ' selected' : '') + '" data-id="' + user.pk + '">' +
          '<div class="modal-user-info">' +
            '<div class="modal-user-avatar" style="background: var(--' + esc(user.avatar_color || 'lavender') + ');">' +
              esc(getInitials(name)) +
            '</div>' +
            '<div>' +
              '<div class="modal-user-name">' + esc(name) + '</div>' +
              '<div class="modal-user-dept">' + esc((user.department || 'Support') + dept) + '</div>' +
            '</div>' +
          '</div>' +
          '<div class="modal-check">' +
            '<svg viewBox="0 0 24 24"><polyline points="20 6 9 17"/></svg>' +
          '</div>' +
        '</div>';
      });
      resultsEl.innerHTML = html;
    }

    function getInitials(name) {
      if (!name) return '?';
      const parts = name.split(' ');
      if (parts.length >= 2) return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
      return name.substring(0, 2).toUpperCase();
    }

    function toggleUser(id) {
      if (selectedIds.has(id)) {
        selectedIds.delete(id);
      } else {
        selectedIds.add(id);
      }
      updateTags();
      updateHiddenInput();
      renderResults();
    }

    if (trigger) trigger.addEventListener('click', (e) => openManage(e.currentTarget));
    if (manageTrigger) manageTrigger.addEventListener('click', (e) => openManage(e.currentTarget));
    if (closeBtn) closeBtn.addEventListener('click', closeManage);
    if (cancelBtn) cancelBtn.addEventListener('click', closeManage);

    searchInput.addEventListener('input', function() {
      fetchUsers(searchInput.value);
    });

    resultsEl.addEventListener('click', function(e) {
      const item = e.target.closest('.modal-user-item');
      if (item) {
        toggleUser(parseInt(item.dataset.id));
      }
    });

    tagsEl.addEventListener('click', function(e) {
      const removeBtn = e.target.closest('.modal-selected-tag-remove');
      if (removeBtn) {
        toggleUser(parseInt(removeBtn.dataset.id));
      }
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

      // Macro picker
      const macroBtn = document.getElementById('macro_btn');
      const macroMenu = document.getElementById('macro_menu');
      if (macroBtn) {
        let loaded = false;
        macroBtn.addEventListener('click', function(e) {
          e.stopPropagation();
          macroMenu.hidden = !macroMenu.hidden;
          if (!loaded) {
            fetch(macroBtn.dataset.macroListUrl).then(r => r.json()).then(data => {
              loaded = true;
              if (!data.macros.length) { macroMenu.innerHTML = '<div class="macro-empty">No macros yet</div>'; return; }
              macroMenu.innerHTML = data.macros.map(m =>
                '<button type="button" class="macro-item" data-macro-id="' + esc(m.id) + '">' + esc(m.name) + '</button>'
              ).join('');
            });
          }
        });
        macroMenu.addEventListener('click', function(e) {
          const item = e.target.closest('.macro-item');
          if (item) {
            const query = '?macro=' + encodeURIComponent(item.dataset.macroId) +
              '&ticket=' + encodeURIComponent(macroBtn.dataset.ticketId);
            macroMenu.hidden = true;
            fetch(macroBtn.dataset.macroRenderUrl + query)
              .then(r => r.ok ? r.json() : Promise.reject(new Error(r.status)))
              .then(function(data) {
                input.value = input.value ? input.value + '\n\n' + data.body : data.body;
                input.focus();
                if (data.does) willDo(item.dataset.macroId, data.does);
                if (data.unknown.length) showToast('Not filled in, please check: ' + data.unknown.join(', '), 'error');
              })
              .catch(() => showToast('The macro could not be loaded. Try again.', 'error'));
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
        document.addEventListener('click', () => { macroMenu.hidden = true; });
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
