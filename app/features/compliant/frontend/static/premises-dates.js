// Correct a Customs licence's or area's dates (CCA-LICENCE-FIX-DATES). First what the change does to the excise
// entries, then Save. The server works out both, and refuses if what it does has changed in between.
(function () {
  'use strict';
  // premises.js loads after this and shares its helpers: ``bind`` picks them up when the page starts.
  var U, el, fmt, plural;

  function money(v) { return '$' + Number(v).toLocaleString('en-NZ', { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  // Only the end that moved: "starts 1 Jan 2026 (was 15 Nov 2026)".
  function moves(c) {
    var parts = [];
    if (c.old_from !== c.new_from) parts.push('starts ' + fmt(c.new_from) + ' (was ' + fmt(c.old_from) + ')');
    if (c.old_until !== c.new_until) parts.push(c.new_until ? 'ends ' + fmt(c.new_until) + ' (' + (c.old_until ? 'was ' + fmt(c.old_until) : 'had no end date') + ')' : 'has no end date (was ' + fmt(c.old_until) + ')');
    return parts.join(' and ');
  }

  // Under a licence or one of its areas: who changed the dates, when, from what to what, and why.
  function history(changes) {
    if (!changes.length) return null;
    var list = el('ul', { className: 'prem-history__list' }, changes.map(function (c) {
      return el('li', {}, [
        el('strong', { text: (c.name ? c.name + ' ' : '') + moves(c) }),
        el('span', { text: '“' + c.reason + '” ' + (c.changed_by || 'Someone no longer here') + ', ' + new Date(c.changed_at).toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' }) })
      ]);
    }));
    return el('details', { className: 'prem-history' }, [el('summary', { text: plural(changes.length, 'date correction', 'date corrections') }), list]);
  }

  function moving(group, title, note) {
    if (!group.count) return null;
    var duty = group.unknown === group.count ? 'Duty can’t be worked out yet.' : money(group.duty) + ' duty' + (group.unknown ? ', and some can’t be worked out yet.' : '.');
    var rows = el('ul', { className: 'prem-effect__rows' }, group.rows.map(function (r) {
      return el('li', { text: [r.reference, fmt(r.date), r.product, r.quantity + ' ' + (r.unit || ''), r.duty != null ? money(r.duty) : 'duty not known'].join(' · ') });
    }));
    var more = group.count - group.rows.length;
    return el('div', { className: 'prem-effect__part' }, [
      el('strong', { text: plural(group.count, 'removal', 'removals') + ' ' + title }),
      el('p', { text: duty + ' ' + note }),
      el('details', {}, [el('summary', { text: 'Show ' + (group.count === 1 ? 'it' : 'them') }), rows, more > 0 ? el('p', { text: 'And ' + more + ' more.' }) : null])
    ]);
  }

  function entryLine(e) {
    var name = e.label + (e.open ? ' (so far)' : '');
    if (e.removed) return name + ': no longer one to lodge' + (Number(e.before) ? ', was ' + money(e.before) : '');
    var total = e.after === null ? 'total not known yet' : money(e.after);
    if (e.added) return name + ': new entry to lodge, ' + total;
    return name + ': ' + (e.before === null ? 'total not known' : money(e.before)) + ' becomes ' + total;
  }

  function effectView(effect) {
    var parts = [el('h3', { text: 'What this changes' })];
    parts.push(el('ul', { className: 'prem-effect__dates' }, effect.changes.map(function (c) {
      return el('li', { text: c.name + ' ' + moves(c) });
    })));
    var late = effect.covered.rows.filter(function (r) { return r.late; }).length;
    parts.push(moving(effect.covered, effect.covered.count === 1 ? 'comes under a licence' : 'come under a licence',
      late ? 'Any from a period already lodged go on the next entry as late.' : 'Each goes on the entry for its own period.'));
    parts.push(moving(effect.uncovered, effect.uncovered.count === 1 ? 'is no longer covered' : 'are no longer covered',
      'No excise entry will have ' + (effect.uncovered.count === 1 ? 'it' : 'them') + '. Ask Customs how to pay any duty owed.'));
    if (effect.entries.length) {
      parts.push(el('div', { className: 'prem-effect__part' }, [el('strong', { text: 'Your excise entries' }),
        el('ul', { className: 'prem-effect__rows' }, effect.entries.map(function (e) { return el('li', { text: entryLine(e) }); }))]));
    }
    if (!effect.entries.length && !effect.covered.count && !effect.uncovered.count) parts.push(el('p', { text: 'None of your excise entries change.' }));
    parts.push(el('p', { className: 'prem-effect__lodged', text: 'Entries you have already lodged stay as they are.' }));
    return parts;
  }

  // ``open(kind, row, title)`` shows the dialog for one licence or area; ``done`` runs after saving.
  function bind(root, done) {
    U = window.bizePremises; el = U.el; fmt = U.fmt; plural = U.plural;
    var form = root.querySelector('[data-dates-form]');
    if (!form) return function () {};
    var effectBox = form.querySelector('[data-dates-effect]');
    var error = form.querySelector('[data-form-error]');
    var submit = form.querySelector('button[type="submit"]');
    var target, effectId;

    function show(effect) {
      effectId = effect ? effect.effect_id : null;
      effectBox.hidden = !effect;
      effectBox.replaceChildren.apply(effectBox, effect ? effectView(effect).filter(Boolean) : []);
      submit.textContent = effect ? 'Save these dates' : 'See what this changes';
      if (effect) effectBox.scrollIntoView({ block: 'nearest' });
    }
    function fail(message) { error.textContent = message || ''; error.hidden = !message; }
    // What was shown is for the dates that were typed: another date needs another look.
    form.addEventListener('input', function (event) { if (event.target.name !== 'reason' && effectId) show(null); });

    form.addEventListener('submit', async function (event) {
      event.preventDefault(); fail('');
      submit.disabled = true;
      var values = new FormData(form);
      var saving = Boolean(effectId);
      try {
        var answer = await U.api('/api/compliant/nz-alcohol/' + (target.kind === 'licence' ? 'cca-licences/' : 'cca-coverage/') + target.row.id + '/dates', {
          valid_from: values.get('valid_from'), valid_until: values.get('valid_until') || null, reason: values.get('reason'),
          seen: { valid_from: target.row.valid_from, valid_until: target.row.valid_until }, effect: effectId });
        if (!saving) { show(answer.effect); return; }
        U.closeDialog(form.closest('dialog'));
        await done();
      } catch (err) {
        show(err.data && err.data.effect ? err.data.effect : null);
        fail(err.message);
        error.scrollIntoView({ block: 'nearest' });
      } finally { submit.disabled = false; }
    });

    return function (kind, row, name) {
      target = { kind: kind, row: row };
      form.reset(); fail(''); show(null);
      form.querySelector('[data-dates-what]').textContent = name;
      form.querySelector('[data-dates-follow]').hidden = kind !== 'licence';
      form.elements.valid_from.value = row.valid_from;
      form.elements.valid_until.value = row.valid_until || '';
      U.openDialog(form.closest('dialog'));
    };
  }

  window.bizePremisesDates = { bind: bind, history: history };
}());
