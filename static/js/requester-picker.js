/* The requester picker (templates/tickets/_requester.html): what is typed in
   its search box fills the list below with the people who match. */
(function () {
  const picker = document.querySelector('[data-requester-picker]');
  if (!picker) return;
  const search = picker.querySelector('input');
  const select = picker.querySelector('select');
  let newest = 0;
  let timer = 0;

  function show(users) {
    const chosen = select.selectedOptions[0];
    // The empty choice and the one made stay, whatever the search finds.
    Array.from(select.options).slice(1).forEach(function (option) {
      if (option !== chosen) option.remove();
    });
    users.forEach(function (user) {
      if (String(user.pk) === select.value) return;
      const name = [user.first_name, user.last_name].filter(Boolean).join(' ') || user.username;
      select.add(new Option(user.email ? name + ' (' + user.email + ')' : name, user.pk));
    });
  }

  function find() {
    const mine = ++newest;
    fetch(picker.dataset.url + encodeURIComponent(search.value.trim()), { credentials: 'same-origin' })
      .then(function (response) { return response.ok ? response.json() : { users: [] }; })
      .then(function (data) { if (mine === newest) show(data.users); })
      .catch(function () {});
  }

  search.addEventListener('focus', find, { once: true });
  search.addEventListener('input', function () {
    clearTimeout(timer);
    timer = setTimeout(find, 200);
  });
})();
