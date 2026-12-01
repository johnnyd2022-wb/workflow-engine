// Fixture: the code the rule ui-text-falls-back-to-id must FIRE on.
// The three shapes the AUDIT-NAME-AS-ID sweep found: a name that falls back to a UUID on screen.
function renderOwner(el, data) {
  el.textContent = data.owner_name || data.owner_email || data.owner_id;
}

function renderMeta(meta, row) {
  meta.appendChild(document.createTextNode('Owner: ' + (row.owner_name || row.owner_id)));
}

function processOption(opt, p) {
  opt.textContent = p.name || p.id || '—';
  opt.setAttribute('title', p.label || p.id);
}
