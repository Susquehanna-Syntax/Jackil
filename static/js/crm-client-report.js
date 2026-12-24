/* A client report's editor: the client's own contacts, added to the list of addresses. */
document.addEventListener('click', async (event) => {
  const button = event.target.closest('[data-cr-people]');
  if (!button) return;
  const { organization, recipients } = button.form.elements;
  if (!organization.value) {
    showToast('Choose the client first.', 'error');
    return;
  }
  const picked = await JackilPick.ask({
    title: 'Add their contacts',
    url: `${button.dataset.crPeople}?company=${encodeURIComponent(organization.value)}&q=`,
    many: true,
  });
  if (!picked) return;
  const lines = recipients.value.split('\n').map((line) => line.trim()).filter(Boolean);
  // The note is "department · address".
  picked.forEach(({ note }) => { const address = note.split(' · ').at(-1); if (!lines.includes(address)) lines.push(address); });
  recipients.value = lines.join('\n');
});
