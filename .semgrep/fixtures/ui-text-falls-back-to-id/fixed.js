// Fixture: the code the rule ui-text-falls-back-to-id must stay SILENT on.
// The fix: fall back to a plain word. The id may still travel in a value or data-* attribute,
// and a code that is a word (a check's slug) is not a UUID.
function renderOwner(el, data) {
  el.textContent = data.owner_name || data.owner_email || 'Unknown owner';
  el.dataset.ownerId = data.owner_id || '';
}

function processOption(opt, p) {
  opt.value = p.id;
  opt.textContent = p.name || 'Untitled workflow';
  opt.setAttribute('data-id', p.name || p.id);
}

function findingText(li, finding) {
  li.textContent = finding.reason || finding.check_id;
}
