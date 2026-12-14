/* New Ticket page (moved out of the #form_picker onchange in
   tickets/create.html): picking a request type navigates to ?form=<slug>. */
(function () {
  const picker = document.getElementById('form_picker');
  if (!picker) return;
  picker.addEventListener('change', function () {
    window.location.href = picker.value ? '?form=' + picker.value : '?';
  });
})();
