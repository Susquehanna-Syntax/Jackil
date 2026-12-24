/* Automation rule form (moved out of console/rule_form.html): the condition
   and action rows are cloned from the <template> blocks in the page. */
document.addEventListener('DOMContentLoaded', function () {
  function add(tplId, containerId) {
    const tpl = document.getElementById(tplId);
    document.getElementById(containerId).appendChild(tpl.content.cloneNode(true));
  }
  document.getElementById('add_cond').addEventListener('click', () => add('cond_tpl', 'cond_rows'));
  document.getElementById('add_act').addEventListener('click', () => add('act_tpl', 'act_rows'));
  document.getElementById('rule_form').addEventListener('click', function (e) {
    if (e.target.classList.contains('rule-row-remove')) e.target.closest('.rule-row').remove();
  });
  // start with one empty row each if none exist
  if (!document.querySelector('#cond_rows .rule-row')) add('cond_tpl', 'cond_rows');
  if (!document.querySelector('#act_rows .rule-row')) add('act_tpl', 'act_rows');
});
