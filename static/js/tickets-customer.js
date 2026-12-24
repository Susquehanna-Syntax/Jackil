/* My Tickets filter bar (moved out of tickets/customer_tickets.html): the
   search box and status select rewrite the query string. */
(function () {
  function applyFilters() {
    const params = new URLSearchParams();
    const search = document.getElementById('search_input').value;
    const status = document.getElementById('status_filter').value;
    if (search) params.set('search', search);
    if (status) params.set('status', status);
    window.location.search = params.toString();
  }

  document.getElementById('status_filter').addEventListener('change', applyFilters);
  document.getElementById('search_input').addEventListener('keypress', function (e) {
    if (e.key === 'Enter') applyFilters();
  });
})();
