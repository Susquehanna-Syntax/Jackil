/* Automation rule form (moved out of console/rule_form.html): the condition
   and action rows are cloned from the <template> blocks in the page. */
function ruleFormPage() {
  if (!document.getElementById('rule_form')) return;
  // An action row holds the inputs of every type; only its own are shown.
  function showInputs(row) {
    const type = row.querySelector('[name="act_type"]').value;
    const own = row.querySelector(`[data-for="${type}"]`) || row.querySelector('[data-for="other"]');
    row.querySelectorAll('[data-for]').forEach((part) => { part.hidden = part !== own; });
  }
  function add(tplId, containerId) {
    const tpl = document.getElementById(tplId);
    const container = document.getElementById(containerId);
    container.appendChild(tpl.content.cloneNode(true));
    if (tplId === 'act_tpl') showInputs(container.lastElementChild);
  }
  document.getElementById('add_cond').addEventListener('click', () => add('cond_tpl', 'cond_rows'));
  document.getElementById('add_act').addEventListener('click', () => add('act_tpl', 'act_rows'));
  document.getElementById('rule_form').addEventListener('click', function (e) {
    if (e.target.classList.contains('rule-row-remove')) e.target.closest('.rule-row').remove();
  });
  document.getElementById('act_rows').addEventListener('change', function (e) {
    if (e.target.name === 'act_type') showInputs(e.target.closest('.rule-row'));
  });
  document.querySelectorAll('#act_rows .rule-row').forEach(showInputs);
  // start with one empty row each if none exist
  if (!document.querySelector('#cond_rows .rule-row')) add('cond_tpl', 'cond_rows');
  if (!document.querySelector('#act_rows .rule-row')) add('act_tpl', 'act_rows');
}

document.addEventListener('DOMContentLoaded', ruleFormPage);
document.addEventListener('jackil:page', ruleFormPage);
