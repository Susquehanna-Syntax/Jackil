/* New Ticket page (moved out of the #form_picker onchange in
   tickets/create.html): picking a request type navigates to ?form=<slug>. */
(function () {
  const picker = document.getElementById('form_picker');
  if (!picker) return;
  picker.addEventListener('change', function () {
    window.location.href = picker.value ? '?form=' + picker.value : '?';
  });
})();

/* Leaving the title asks for open tickets of the same person that look alike.
   A hint only: the form is sent either way. */
(function () {
  const title = document.getElementById('id_title');
  const hint = document.getElementById('duplicate_hint');
  if (!title || !hint) return;
  const requester = document.getElementById('id_requester');

  function show(tickets) {
    hint.hidden = !tickets.length;
    hint.textContent = hint.dataset.text + ' ';
    tickets.forEach(function (ticket, index) {
      const link = document.createElement('a');
      link.href = ticket.url;
      link.target = '_blank';
      link.rel = 'noopener';
      link.textContent = ticket.key + ' ' + ticket.title;
      hint.append(index ? ', ' : '', link);
    });
  }

  function look() {
    const query = new URLSearchParams({ title: title.value, requester: requester ? requester.value : '' });
    fetch(title.dataset.duplicatesUrl + '?' + query, { credentials: 'same-origin' })
      .then(function (response) { return response.ok ? response.json() : { tickets: [] }; })
      .then(function (data) { show(data.tickets); })
      .catch(function () {});
  }

  title.addEventListener('change', look);
  if (requester) requester.addEventListener('change', look);
})();
