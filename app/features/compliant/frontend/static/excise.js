// Customs page: the excise entry for each period (plan 2.1). The server builds every figure
// from recorded removals and validates every change; this script lays them out and posts
// the owner's actions. The entry lines follow Trade Single Window's column order so they
// can be copied across. Setup lives on Customs → Settings, stock on Customs → Stock.
(function () {
  'use strict';

  var TSW_LOGIN = 'https://www.tsw.govt.nz/external/application/login/app.html';
  var SETTINGS = '/compliant/nz-alcohol/customs/settings';
  var TRANSFERS = '/compliant/nz-alcohol/customs/transfers';
  var MATCHING = '/crm/matching';
  var PREMISES = '/compliant/nz-alcohol/premises';
  var WINDOW = 3; // periods shown before "Earlier": the current one and the two before it

  // The SPA shell can swap page content in with HTMX, replacing this section after the
  // script has run; bind whichever copy is on the page now, once.
  function init() {
  var root = document.querySelector('[data-excise-root]');
  if (!root || root.dataset.bound === '1' || !window.CustomsUI) return;
  root.dataset.bound = '1';
  var page = root.closest('[data-compliant-root]') || document.body;
  var U = window.CustomsUI;
  var el = U.el, api = U.api, fmtDate = U.fmtDate, shortDate = U.shortDate, money = U.money, num = U.num;
  var fail = U.failer(page);
  var periodsEl = root.querySelector('[data-excise-periods]');
  var ccasEl = root.querySelector('[data-excise-ccas]');
  var draftEl = root.querySelector('[data-excise-draft]');
  var positionEl = page.querySelector('[data-customs-position]');

  // With several sites each CCA licence has its own entries (GL-P07 A5); cca is the one shown.
  var state = { cca: new URLSearchParams(window.location.search).get('cca'), period: null, periods: [], choices: [], draft: null, frequency: 'monthly', remindersFrom: null, showAll: false, showUntracked: false, position: null };

  function rateText(l) {
    if (!l.rate) return 'no rate';
    return '$' + l.rate + (l.basis === 'per_litre' ? ' /L' : ' /LAL');
  }

  // A period's status in words: never colour alone.
  function periodStatus(p) {
    if (p.status === 'lodged') return { key: 'lodged', text: p.nil_return ? 'Nil return lodged ' + shortDate(p.lodged_on) : 'Lodged ' + shortDate(p.lodged_on) };
    if (p.open) return { key: 'open', text: 'In progress' };
    // Before reminders began: nobody was asked to lodge it here, so it isn't "overdue".
    if (state.remindersFrom && p.period_end && p.period_end < state.remindersFrom) return { key: 'untracked', text: 'Not tracked' };
    var days = U.daysUntil(p.due);
    if (days < 0) return { key: 'overdue', text: 'Overdue · was due ' + shortDate(p.due), short: 'Overdue' };
    if (days === 0) return { key: 'due', text: 'Due today' };
    return { key: 'due', text: 'Due ' + shortDate(p.due) + ' · ' + U.plural(days, 'day') + ' left', short: 'Due ' + shortDate(p.due) };
  }
  function shortLabel(p) {
    // "October 2026" -> "Oct 2026"; six- and twelve-monthly labels are already short ranges.
    return state.frequency === 'monthly' ? p.label.replace(/^(\w{3})\w* /, '$1 ') : p.label;
  }

  function periodButton(p) {
    var st = periodStatus(p);
    var active = p.period_start === state.period;
    var chip = el('button', { type: 'button', role: 'listitem', className: 'excise-period excise-period--' + st.key + (active ? ' excise-period--active' : ''), 'data-period': p.period_start, 'data-period-status': st.key, 'aria-current': active ? 'true' : 'false' });
    chip.append(el('strong', { className: 'excise-period__label', text: shortLabel(p) }), el('span', { className: 'excise-period__status', text: st.short || st.text }));
    chip.addEventListener('click', function () { loadDraft(p.period_start); });
    return chip;
  }

  function renderPeriods() {
    periodsEl.replaceChildren();
    if (!state.periods.length) return;
    var untracked = function (p) { return periodStatus(p).key === 'untracked' && p.period_start !== state.period; };
    var recent = state.periods.slice(0, WINDOW);
    var older = state.periods.slice(WINDOW);
    var shown = state.showAll ? state.periods : recent;
    shown.forEach(function (p) {
      if (untracked(p) && !state.showUntracked) return;
      periodsEl.append(periodButton(p));
    });
    if (state.showAll) {
      var notTracked = older.filter(untracked);
      if (notTracked.length) {
        var nt = el('button', { type: 'button', className: 'excise-period excise-period--more excise-period--untracked-toggle', 'aria-expanded': String(state.showUntracked) });
        nt.append(el('strong', { text: state.showUntracked ? 'Hide months not tracked' : U.plural(notTracked.length, 'earlier month') }), el('span', { text: 'Not tracked' }));
        nt.addEventListener('click', function () { state.showUntracked = !state.showUntracked; renderPeriods(); });
        periodsEl.append(nt);
      }
    }
    if (older.length) {
      // Older periods fold into one control that says what is waiting in there. When the
      // period on screen is one of them, the control stands in for it, so three boxes stay three.
      var waiting = older.filter(function (p) { var k = periodStatus(p).key; return k === 'overdue' || k === 'due'; }).length;
      var picked = !state.showAll && older.find(function (p) { return p.period_start === state.period; });
      var more = el('button', { type: 'button', className: 'excise-period excise-period--more' + (picked ? ' excise-period--active excise-period--' + periodStatus(picked).key : ''), 'data-periods-earlier': '', 'aria-expanded': String(state.showAll) });
      var moreLabel = state.showAll ? 'Fewer' : (picked ? shortLabel(picked) : 'Earlier');
      var moreNote = state.showAll ? 'Back to the last ' + WINDOW : (picked ? 'Earlier · ' + (periodStatus(picked).short || periodStatus(picked).text) : (waiting ? U.plural(waiting, 'to lodge', 'to lodge') : older.length + ' more'));
      more.append(el('strong', { text: moreLabel }), el('span', { className: !state.showAll && waiting ? 'excise-period__waiting' : '', text: moreNote }));
      more.addEventListener('click', function () { state.showAll = !state.showAll; renderPeriods(); });
      periodsEl.append(more);
    }
  }

  async function loadPeriods() {
    var data = await api('GET', '/api/compliant/nz-alcohol/excise/periods' + (state.cca ? '?cca=' + encodeURIComponent(state.cca) : ''));
    var s = data.settings || {};
    state.frequency = s.frequency || 'monthly';
    state.remindersFrom = s.reminders_from || null;
    state.periods = data.periods || [];
    state.choices = data.ccas || [];
    var wanted = !state.period && new URLSearchParams(window.location.search).get('period');
    // A linked entry can be older than the picker, or start elsewhere after a frequency change.
    if (wanted) {
      await loadDraft(wanted);
      if (state.cca && state.cca !== data.cca) await loadPeriods();
      return;
    }
    state.cca = data.cca || state.cca;
    if (!state.period && state.periods.length) {
      // Land on what needs doing: the oldest finished period not yet lodged, else the latest finished one.
      var todo = state.periods.filter(function (p) { return !p.open && p.status !== 'lodged' && periodStatus(p).key !== 'untracked'; });
      var pick = todo[todo.length - 1] || state.periods.find(function (p) { return !p.open; }) || state.periods[0];
      if (periodStatus(pick).key === 'untracked') state.showUntracked = true;
      await loadDraft(pick.period_start);
    } else {
      renderPeriods();
    }
  }

  async function loadDraft(start) {
    state.period = start;
    renderPeriods();
    var data = await api('GET', '/api/compliant/nz-alcohol/excise?period=' + encodeURIComponent(start) + (state.cca ? '&cca=' + encodeURIComponent(state.cca) : ''));
    if (state.period !== start) return;
    state.draft = data.draft;
    // The whole business's entry is no licence's: then every licence's button opens its own again.
    state.cca = data.draft.cca ? data.draft.cca.id : null;
    // Another CCA's entry can start on a different day, when they last lodged at different times.
    if (data.draft.period_start !== start) { state.period = data.draft.period_start; renderPeriods(); }
    renderCcas(data.draft);
    renderDraft(data.draft);
  }

  // One tab per CCA licence, each saying whether its entry for this period is lodged.
  function renderCcas(d) {
    if (!ccasEl) return;
    ccasEl.replaceChildren();
    var tabs = (d.ccas || []).slice();
    state.choices.forEach(function (choice) {
      if (!tabs.some(function (c) { return c.id === choice.id; })) tabs.push(choice);
    });
    ccasEl.hidden = !tabs.length;
    tabs.forEach(function (c) {
      var active = d.cca && d.cca.id === c.id;
      var tab = el('button', { type: 'button', className: 'excise-cca' + (active ? ' excise-cca--active' : ''), 'aria-pressed': active ? 'true' : 'false', 'data-cca': c.id });
      tab.append(el('strong', { text: c.number }), el('span', { className: 'excise-cca__name', text: c.name }),
        el('span', { className: 'excise-cca__state excise-cca__state--' + (c.lodged ? 'lodged' : 'todo'), text: c.period_start ? 'Open ' + fmtDate(c.period_start) : c.lodged ? 'Lodged' : (d.open ? 'In progress' : 'To lodge') }));
      tab.addEventListener('click', async function () {
        if (state.cca === c.id) return;
        state.cca = c.id;
        try { await loadPeriods(); await loadDraft(c.period_start || state.period); } catch (err) { fail(err.message); }
      });
      ccasEl.append(tab);
    });
  }

  // --- the pieces the entry is built from ----------------------------------------------

  // Not while a sale is to check: if its duty is owed, what is lodged is no nil return.
  function isNil(d) { return !(d.lines || []).length && !(d.adjustments || []).length && !(d.to_check || []).length; }

  function headPiece(d) {
    var st = d.status === 'lodged' ? periodStatus({ status: 'lodged', lodged_on: d.lodged_on, nil_return: d.nil_return }) : periodStatus({ open: d.open, due: d.due, status: d.status, period_end: d.period_end });
    var head = el('div', { className: 'customs-entry-head' });
    var title = el('h3', { text: d.label + (d.open ? ' so far' : '') });
    var pill = el('span', { className: 'customs-status customs-status--' + st.key, text: st.text });
    var sub;
    if (d.status === 'lodged') sub = 'Recorded as lodged' + (d.entry_reference ? ' (entry ' + d.entry_reference + ')' : '') + '.' + (d.whole_business ? ' It covers the whole business, because you lodged it as one site.' : '') + ' These figures are locked.';
    else if (d.open) sub = 'Still running: the figures change as stock leaves the licensed area. Lodge after ' + fmtDate(d.period_end) + '.';
    else sub = 'Lodge by ' + fmtDate(d.due) + ' (15th working day). Pay by the last working day of that month.';
    // GL-P05: this is the filing draft (removals); Sales → Excise is only an estimate from invoices.
    var kind = el('span', { className: 'customs-kind', title: 'Built from stock that left the licensed area. This is what you lodge.', text: d.status === 'lodged' ? 'Lodged return' : 'Filing draft' });
    head.append(el('div', { className: 'customs-entry-head__title' }, [title, kind, pill]), el('p', { className: 'excise-hint', text: sub }));
    if (st.key === 'overdue') {
      head.append(el('p', { className: 'customs-late', text: 'Customs adds 1% to unpaid duty the day after it is due, and another 4% after 7 days. Lodge and pay as soon as you can.' }));
    }
    return head;
  }

  function problemsPiece(d) {
    var items = [];
    if (d.rates_guide && d.rates_guide.out_of_date) {
      items.push({ text: 'Duty rates: Customs sets new rates every 1 July, and the built-in ones only cover removals before ' + fmtDate(d.rates_guide.next_review) + '. Check this period\'s rates against Customs\' table, or add them.', href: SETTINGS + '#customs-rates-title', link: 'Check rates' });
    }
    (d.problems || []).forEach(function (p) {
      if (p.link === 'transfers') {
        items.push({ text: U.plural(p.removals, 'sale') + ' to another CCA: ' + p.reason.charAt(0).toLowerCase() + p.reason.slice(1) + '.', href: TRANSFERS, link: 'Record the movement' });
        return;
      }
      items.push({ text: p.product + ': ' + p.reason + (p.removals ? ' (' + U.plural(p.removals, 'removal') + ' left out)' : ''), href: SETTINGS + (p.profile_id ? '?profile=' + encodeURIComponent(p.profile_id) : p.output_id ? '?output=' + encodeURIComponent(p.output_id) : ''), ask: p.can_mark_not_alcohol ? { name: p.product, output_id: p.output_id } : null });
    });
    if (!items.length) return null;
    var box = el('div', { className: 'customs-attention', role: 'note' });
    box.append(el('strong', { text: d.entry ? 'Fix before lodging' : 'Nothing to lodge yet' }));
    var ul = el('ul');
    items.forEach(function (t) {
      var li = el('li', { text: t.text + ' ' });
      if (t.href) li.append(el('a', { href: t.href, text: t.link || 'Fix in Settings' }));
      if (t.ask) {
        var ask = el('button', { type: 'button', className: 'customs-link-button', text: 'Not alcohol?', 'aria-label': 'Mark ' + t.ask.name + ' as not alcohol' });
        ask.addEventListener('click', function () {
          U.askNotAlcohol(page, t.ask, async function () {
            try { await loadPeriods(); await loadDraft(d.period_start); loadPosition(); } catch (err) { fail(err.message); }
          });
        });
        li.append(' or ', ask);
      }
      ul.append(li);
    });
    box.append(ul);
    return box;
  }

  // Drinks too weak to be dutiable, with no tariff item: in no total, and listed with why.
  function weakPiece(d) {
    var rows = (d.not_alcohol || []).filter(function (p) { return p.reason === 'low_strength'; });
    if (!rows.length) return null;
    var box = el('div', { className: 'customs-note customs-late-sales', 'data-excise-low-strength': '' });
    box.append(el('strong', { text: 'Too weak for excise, so left out' }), el('p', { text: 'Drinks at 1.15% ABV or less with no tariff item owe no excise.' }));
    var ul = el('ul');
    rows.forEach(function (p) {
      ul.append(el('li', {}, [
        el('span', { text: p.product + ' · ' + p.abv_percent + '% ABV · ' + U.amount(p.quantity, p.unit) }),
        el('a', { href: SETTINGS + '?output=' + encodeURIComponent(p.output_id), text: 'Change', 'aria-label': 'Change ' + p.product + ' in Settings' }),
      ].concat(setupNotes(p))));
    });
    box.append(ul);
    return box;
  }

  // Products somebody marked "Not alcohol": in no total, but named, so a wrong mark is noticed.
  function notAlcoholPiece(d) {
    var rows = (d.not_alcohol || []).filter(function (p) { return p.reason !== 'low_strength'; });
    if (!rows.length) return null;
    var named = rows.map(function (p) { return p.product + ' (' + U.amount(p.quantity, p.unit) + ')'; }).join(', ');
    return el('p', { className: 'customs-note', 'data-excise-not-alcohol': '' }, [
      document.createTextNode('Left out as not alcohol: ' + named + '. '),
      el('a', { href: SETTINGS + '?output=' + encodeURIComponent(rows[0].output_id), text: 'Change in Settings' }),
    ].concat(rows.reduce(function (all, p) {
      return all.concat(setupNotes(p).map(function (note) { note.prepend(p.product + ': '); return note; }));
    }, [])));
  }

  // Credited sales that took no stock are in no entry yet, though their goods left or may have
  // (CRM-MATCH-CREDITED-SALE). A warning, not a block: one matched later goes on the next entry.
  function creditedPiece(d) {
    var waiting = d.credited_waiting || [];
    if (!waiting.length) return null;
    var box = el('div', { className: 'customs-attention', role: 'note', 'data-excise-credited': '' });
    var next = waiting.some(function (w) { return !w.reason; }) ? 'Duty is owed on alcohol that went out. ' : '';
    next += d.status === 'lodged' ? 'Once a sale is matched to a batch, your next entry lists it as late.' : 'Settle ' + (waiting.length === 1 ? 'it' : 'them') + ' on Batch matching before you lodge.';
    box.append(el('strong', { text: U.plural(waiting.length, 'credited sale') + (waiting.length === 1 ? ' isn’t' : ' aren’t') + ' in these totals' }), el('p', { text: next + ((d.ccas || []).length > 1 ? ' Each licence’s entry shows this until then, because the stock hasn’t been matched to a licence.' : '') }));
    var ul = el('ul');
    waiting.forEach(function (w) {
      var state = w.went_out == null ? 'Nobody has said whether the goods went out.' : U.qty(w.went_out) + ' went out, but no batch is matched.';
      ul.append(el('li', { text: w.reference + ' on ' + fmtDate(w.date) + ' · ' + w.product + ' · ' + U.qty(w.units) + ' sold, ' + U.qty(w.credited) + ' credited. ' + state + (w.reason ? ' ' + w.reason + ', so no duty is shown as owed.' : '') }));
    });
    box.append(ul, el('a', { href: MATCHING, text: 'Open Batch matching' }));
    return box;
  }

  // Sales no licence covered the stock for that day: on no entry at all, so the duty would go unpaid unnoticed
  // (EXCISE-SALE-BEFORE-LICENCE). A warning, not a block: only a person can say which licence answers for them.
  function noEntryWhat(rows) {
    return U.plural(rows.length, rows.every(function (r) { return r.kind === 'sale'; }) ? 'sale' : 'removal');
  }

  function noEntryDuty(rows) {
    var known = rows.filter(function (r) { return r.duty != null; });
    if (!known.length) return 'The duty can’t be worked out yet.';
    return money(known.reduce(function (n, r) { return n + Number(r.duty); }, 0)) + ' duty isn’t in these totals' + (known.length < rows.length ? ', and some can’t be worked out yet.' : '.');
  }

  function noEntryPiece(d) {
    var rows = d.on_no_entry || [];
    if (!rows.length) return null;
    var one = rows.length === 1;
    var box = el('div', { className: 'customs-attention customs-attention--duty', role: 'note', 'data-excise-no-entry': '' });
    box.append(el('strong', { text: noEntryWhat(rows) + (one ? ' is' : ' are') + ' on no excise entry' }),
      el('p', { text: 'No CCA licence covered the stock on the day it left. ' + noEntryDuty(rows) + ((d.ccas || []).length > 1 ? ' Every licence’s entry shows this, because biz-e can’t tell which one it belongs to.' : '') }));
    var ul = el('ul');
    rows.forEach(function (r) {
      ul.append(el('li', { text: U.displayReference(r.reference) + ' on ' + fmtDate(r.date) + ' · ' + r.product + ' · ' + U.amount(r.quantity, r.unit) + (r.site ? ' · ' + r.site : '') + ' · ' + (r.duty != null ? money(r.duty) + ' duty' : r.reason) }));
    });
    box.append(ul,
      el('p', { text: 'If a licence did cover ' + (one ? 'it' : 'them') + ', add that licence or its area with the right dates, and the duty then goes on an entry by itself. (Dates already on the register can’t be changed in biz-e yet.) If the duty was paid another way, there is nothing to do. Otherwise, ask Customs how to pay it before you lodge.' }),
      el('a', { href: PREMISES, text: 'Open licences and areas' }));
    return box;
  }

  function creditedLodgeText(waiting) {
    var gone = waiting.filter(function (w) { return w.went_out != null; }).length;
    var asked = waiting.length - gone;
    var text = '';
    if (asked) text += U.plural(asked, 'credited sale') + (asked === 1 ? ' isn’t' : ' aren’t') + ' in this entry: nobody has said whether the goods went out. ';
    if (gone) text += U.plural(gone, 'credited sale') + ' went out with no batch matched, so ' + (gone === 1 ? 'it isn’t' : 'they aren’t') + ' in this entry. ';
    return text + 'If you lodge now, your next entry lists any that are matched later. ';
  }

  function copyButton(value, label) {
    var b = el('button', { type: 'button', className: 'customs-copy', 'aria-label': 'Copy ' + label, title: 'Copy', text: 'Copy' });
    b.addEventListener('click', function () {
      var done = function () { b.textContent = 'Copied'; setTimeout(function () { b.textContent = 'Copy'; }, 1400); };
      try { navigator.clipboard.writeText(String(value)).then(done, function () {}); } catch (_) {}
    });
    return b;
  }

  function figures(d) {
    var e = d.entry;
    if (!e || !e.lines.length) return null;
    return [
      { key: 'duty', label: 'Excise duty', value: e.total_duty },
      { key: 'levy', label: 'Alcohol levy', value: e.total_levy },
      { key: 'gst', label: 'GST on the levy', value: e.total_gst },
      { key: 'total', label: 'Total to pay Customs', value: e.total },
    ];
  }

  function tilesPiece(d) {
    var f = figures(d);
    if (!f) return null;
    var wrap = el('div', { className: 'customs-tiles' });
    f.forEach(function (x) {
      var tile = el('div', { className: 'customs-tile customs-tile--' + x.key });
      tile.append(el('span', { className: 'customs-tile__label', text: x.label }), el('span', { className: 'customs-tile__value', text: money(x.value) }));
      tile.append(copyButton(Number(x.value).toFixed(2), x.label));
      wrap.append(tile);
    });
    return wrap;
  }

  function summaryListPiece(d) {
    var f = figures(d);
    if (!f) return null;
    var dl = el('dl', { className: 'customs-summary' });
    f.forEach(function (x) {
      var row = el('div', { className: 'customs-summary__row customs-summary__row--' + x.key });
      row.append(el('dt', { text: x.label }), el('dd', { text: money(x.value) }), copyButton(Number(x.value).toFixed(2), x.label));
      dl.append(row);
    });
    return dl;
  }

  // Lodged before the entry lines existed: show the saved per-product lines as they were.
  function savedLinesPiece(d) {
    var table = el('table', { className: 'customs-entry-table' });
    table.append(el('caption', { text: 'As lodged (recorded before levy and GST were shown here)' }));
    var hr = el('tr');
    [['Excise item', ''], ['Product', ''], ['Units', 'num'], ['Litres', 'num'], ['LAL', 'num'], ['Rate', 'num'], ['Duty', 'num']].forEach(function (h) { hr.append(el('th', { scope: 'col', className: h[1], text: h[0] })); });
    table.append(el('thead', {}, [hr]));
    var body = el('tbody');
    d.lines.forEach(function (l) {
      var row = el('tr');
      [[l.tariff_item, 'mono', 'Excise item'], [l.product, '', 'Product'], [U.qty(l.units) + ' ' + l.unit, 'num', 'Units'], [num(l.litres, 3), 'num', 'Litres'], [num(l.lal, 3), 'num', 'LAL'], [rateText(l), 'num', 'Rate'], [money(l.duty), 'num', 'Duty']].forEach(function (c) {
        if (c[2] === 'Product') {
          row.append(el('td', { 'data-label': c[2] }, [el('span', { className: 'product-image-heading customs-product-cell' }, [U.productImage(l.product_image_url), el('span', { text: String(c[0]) })])]));
          return;
        }
        row.append(el('td', { className: c[1], text: String(c[0]), 'data-label': c[2] }));
      });
      body.append(row);
    });
    table.append(body);
    return el('div', { className: 'customs-table-wrap customs-table-wrap--saved' }, [table]);
  }

  // The latest change to a line's product setup since the period began, and a link to the rest: why its duty may
  // have moved.
  function setupNotes(row) {
    var changes = (U.setupChange && row.setup_changes) || [];
    var notes = changes.slice(0, 1).map(function (change) {
      return el('span', { className: 'customs-late-tag', 'data-setup-change': '', text: 'Setup changed ' + U.setupChange(change) });
    });
    if (changes.length > 1) {
      notes.push(el('a', { className: 'customs-late-tag', href: SETTINGS + '?output=' + encodeURIComponent(row.output_id), text: U.plural(changes.length - 1, 'earlier change') + ' in Settings' }));
    }
    return notes;
  }

  function entryTablePiece(d) {
    var e = d.entry;
    if (!e && (d.lines || []).length) return savedLinesPiece(d);
    if (!e || !e.lines.length) {
      if (!d.entry) return null;
      if (d.open) return el('p', { className: 'customs-empty', text: 'Nothing has left the licensed area yet this period.' });
      // Late removals are listed below, so this isn't a nil return.
      if ((d.adjustments || []).length) return el('p', { className: 'customs-empty', text: 'Nothing was removed this period.' });
      // Something did leave, on no licence's entry (noEntryPiece): not the time to suggest a nil return.
      if ((d.on_no_entry || []).some(function (r) { return r.date >= d.period_start; })) {
        return el('p', { className: 'customs-empty', text: 'Nothing is on this entry. Stock did leave this period: settle the warning above before you lodge a nil return.' });
      }
      if ((d.to_check || []).length) return el('p', { className: 'customs-empty', text: 'Nothing else was removed this period. Check the ' + (d.to_check.length === 1 ? 'sale' : 'sales') + ' below before you lodge: if duty is owed, this isn’t a nil return.' });
      return el('div', { className: 'customs-empty customs-empty--nil' }, [
        el('strong', { text: 'Nothing was removed this period.' }),
        el('span', { text: ' Customs still needs a nil return: lodge 0.000 against your usual excise item, then record it here.' }),
      ]);
    }
    var cols = [
      ['Line', '', function (l) { return l.line; }],
      ['Excise item', 'mono', function (l) { return l.excise_item; }],
      ['Description', 'desc', function (l) { return l.description; }],
      ['Units sold', 'num', function (l) { return l.units != null ? U.amount(l.units, l.unit) : '—'; }],
      ['Litres', 'num', function (l) { return num(l.supplementary_litres, 3); }],
      ['LAL', 'num', function (l) { return num(l.statistical_lal, 3); }],
      ['Rate', 'num', function (l) { return rateText(l); }],
      ['Duty', 'num', function (l) { return money(l.duty); }],
      ['Levy', 'num', function (l) { return money(l.levy); }],
      ['GST on levy', 'num', function (l) { return money(l.gst_on_levy); }],
    ];
    var table = el('table', { className: 'customs-entry-table' });
    table.append(el('caption', { text: 'Entry lines, in Trade Single Window order' }));
    var hr = el('tr');
    cols.forEach(function (c) { hr.append(el('th', { scope: 'col', className: c[1], text: c[0] })); });
    table.append(el('thead', {}, [hr]));
    var body = el('tbody');
    e.lines.forEach(function (l) {
      var row = el('tr');
      cols.forEach(function (c) {
        var cell = el('td', { className: c[1], text: String(c[2](l)), 'data-label': c[0] });
        if (c[1] === 'desc' && l.late) cell.append(el('span', { className: 'customs-late-tag', text: 'Late: ' + U.displayReference(l.late.reference) + ', ' + fmtDate(l.late.date) }));
        if (c[1] === 'desc') cell.append.apply(cell, setupNotes(l));
        row.append(cell);
      });
      body.append(row);
    });
    table.append(body);
    return el('div', { className: 'customs-table-wrap' }, [table]);
  }

  // GL-P08: sales to another business's CCA are transfers, not removals: say what was left out.
  function transfersPiece(d) {
    var moved = d.cca_transfers || [];
    if (!moved.length) return null;
    var sales = {};
    moved.forEach(function (t) { sales[t.reference] = true; });
    var lal = moved.reduce(function (n, t) { return n + Number(t.lal || 0); }, 0);
    var p = el('p', { className: 'customs-note', 'data-excise-transfers': '' }, [
      document.createTextNode('Left out of duty: ' + U.plural(Object.keys(sales).length, 'sale') + ' to another CCA' + (lal ? ' (' + num(lal, 3) + ' LAL)' : '') + ', moved excise-unpaid. '),
      el('a', { href: TRANSFERS, text: 'Transfers →' }),
    ]);
    return p;
  }

  // A late removal has its own line and its duty in the totals. One with no duty was only listed, by an entry
  // lodged before late sales were added up; one that still needs setup is a problem above, not listed here.
  function lateInTotal(a) { return Boolean(a.entry || a.frozen_basis); }

  function lateOutsideTotal(d) {
    return (d.adjustments || []).filter(function (a) { return !a.unresolved && !lateInTotal(a); });
  }

  function lateNoun(rows) { return rows.every(function (a) { return a.kind === 'sale'; }) ? 'late sale' : 'late removal'; }

  function lateLine(a) {
    return a.product + ' · ' + (a.unit ? U.amount(a.quantity, a.unit) : U.qty(a.quantity)) + ' · ' + U.displayReference(a.reference) + ' on ' + fmtDate(a.date) + (a.duty != null ? ' · ' + money(a.duty) + ' duty' : '');
  }

  function stampDay(at) { return new Date(at).toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' }); }

  // An earlier entry still to lodge shows the same late sales: whichever is lodged first carries them.
  function alsoOn(d, late) {
    var from = late.map(function (a) { return a.belongs_to; }).sort()[0];
    return state.periods.filter(function (p) {
      return p.status !== 'lodged' && periodStatus(p).key !== 'untracked' && p.period_start > from && p.period_start < d.period_start;
    }).pop();
  }

  async function refresh(d) {
    // Answered on the summary, the entry being looked at may show the sale now.
    await loadPeriods(); await loadDraft(d ? d.period_start : state.period); loadPosition();
  }

  function listedOnlyPiece(d) {
    var late = lateOutsideTotal(d);
    if (!late.length) return null;
    var lal = late.reduce(function (n, a) { return n + Number(a.lal || 0); }, 0);
    return el('p', { className: 'customs-note', 'data-excise-listed-only': '', text: 'Not in these totals: ' + U.plural(late.length, 'removal') + ' (' + num(lal, 3) + ' LAL) from ' + (late.length === 1 ? 'a period' : 'periods') + ' already lodged. ' +
      (late.length === 1 ? 'It is' : 'They are') + ' listed under “Carried in from lodged periods” below.' });
  }

  function latePiece(d) {
    var late = (d.adjustments || []).filter(lateInTotal);
    if (!late.length) return null;
    var one = late.length === 1;
    var duty = late.reduce(function (n, a) { return n + Number(a.duty || (a.frozen_basis || {}).duty || 0); }, 0);
    var box = el('div', { className: 'customs-note customs-late-sales', 'data-excise-late': '' });
    box.append(el('strong', { text: 'These totals include ' + U.plural(late.length, lateNoun(late)) }),
      el('p', { text: (one ? 'It was' : 'They were') + ' recorded, or given ' + (one ? 'its' : 'their') + ' date, after ' + (one ? 'its' : 'their') + ' own period was lodged, so ' + (one ? 'its ' : 'their ') + money(duty) + ' of duty is owed here.' }));
    var other = d.status === 'lodged' ? null : alsoOn(d, late);
    if (other) box.append(el('p', { text: other.label + ' isn’t lodged yet and may show the same ones. Whichever entry you lodge first carries them.' }));
    var ul = el('ul');
    late.forEach(function (a) {
      var li = el('li', {}, [el('span', { text: lateLine(a) + (a.listed_on ? '. The ' + a.listed_on + ' entry listed it, but left its duty out of the total.' : '') })]);
      if (d.status !== 'lodged') {
        var out = el('button', { type: 'button', className: 'customs-link-button', text: 'Leave out', 'aria-label': 'Leave out ' + U.displayReference(a.reference) + ', ' + a.product });
        out.addEventListener('click', function () { askLeaveOut(d, a); });
        li.append(out);
      }
      ul.append(li);
    });
    box.append(ul);
    return box;
  }

  function askLeaveOut(d, a) {
    var warning = el('p', { className: 'customs-sheet__warning', role: 'alert', hidden: '' });
    var reason = el('textarea', { id: 'late-reason', rows: '2', maxlength: '500', required: '', placeholder: 'For example: amended the entry with Customs on 3 December' });
    var yes = el('button', { type: 'submit', className: 'workspace-button workspace-button--primary', text: d ? 'Leave it out' : 'Yes, it was paid' });
    var no = el('button', { type: 'button', className: 'workspace-button', text: 'Cancel' });
    var form = el('form', {}, [
      el('h2', { id: 'late-sheet-title', text: d ? 'Leave ' + U.displayReference(a.reference) + ' out of this entry?' : 'Was the duty on ' + U.displayReference(a.reference) + ' paid another way?' }),
      el('p', { text: lateLine(a) }),
      el('p', { text: 'Do this only if its duty has been paid another way, such as by amending the ' + a.belongs_to_label + ' entry. biz-e then treats it as declared' + (d ? '. You can put it back.' : ' and stops listing it.') }),
      el('p', {}, [document.createTextNode('If the sale itself is wrong, correct the invoice, or its batch in '), el('a', { href: MATCHING, text: 'Batch matching' }), document.createTextNode(d ? '. This entry follows.' : '. This list follows.')]),
      el('label', { className: 'customs-sheet__field', for: 'late-reason' }, [document.createTextNode('Why?'), reason]),
      warning,
      el('div', { className: 'customs-sheet__actions' }, [no, yes]),
    ]);
    var sheet = el('dialog', { className: 'customs-sheet', 'aria-labelledby': 'late-sheet-title' }, [form]);
    no.addEventListener('click', function () { sheet.close(); });
    sheet.addEventListener('close', function () { sheet.remove(); });
    form.addEventListener('submit', async function (e) {
      e.preventDefault(); warning.hidden = true; yes.disabled = true;
      try {
        var body = { period_start: d ? d.period_start : null, record: a.record, belongs_to: a.belongs_to, quantity: a.quantity, reason: reason.value };
        if (d && d.cca) body.cca = d.cca.id;
        await api('POST', '/api/compliant/nz-alcohol/excise/left-out', body);
      } catch (err) { warning.textContent = err.message; warning.hidden = false; yes.disabled = false; return; }
      sheet.close();
      try { await refresh(d); } catch (err) { fail(err.message); }
    });
    page.append(sheet);
    sheet.showModal();
  }

  // Late sales somebody left out: in no total, but named with the reason, and able to be put back.
  function leftOutPiece(d) {
    var rows = d.left_out || [];
    if (!rows.length) return null;
    var box = el('div', { className: 'customs-note customs-late-sales', 'data-excise-left-out': '' });
    box.append(el('strong', { text: 'Left out of these totals: ' + U.plural(rows.length, lateNoun(rows)) }));
    var ul = el('ul');
    rows.forEach(function (a) {
      var who = 'Left out' + (a.left_out_by ? ' by ' + a.left_out_by : '') + ' on ' + stampDay(a.left_out_at) + ': ' + a.reason;
      var li = el('li', {}, [el('span', {}, [document.createTextNode(lateLine(a)), el('span', { className: 'customs-late-sales__why', text: who })])]);
      if (a.put_back_at) {
        li.append(el('span', { text: 'Put back ' + stampDay(a.put_back_at) }));
      } else {
        var back = el('button', { type: 'button', className: 'customs-link-button', text: 'Put back', 'aria-label': 'Put back ' + U.displayReference(a.reference) + ', ' + a.product });
        back.addEventListener('click', async function () {
          fail(''); back.disabled = true;
          try { await api('DELETE', '/api/compliant/nz-alcohol/excise/left-out/' + encodeURIComponent(a.id)); await refresh(d); }
          catch (err) { fail(err.message); back.disabled = false; }
        });
        li.append(back);
      }
      ul.append(li);
    });
    box.append(ul);
    if (d.status === 'lodged') box.append(el('p', { text: 'This entry is locked. Anything put back goes on your next entry.' }));
    return box;
  }

  // Sales an entry from before entries kept each invoice's own id may have under another number: in no total.
  function toCheckPiece(d) {
    var rows = d.to_check || [];
    if (!rows.length) return null;
    var one = rows.length === 1;
    var known = rows.filter(function (a) { return a.duty != null; });
    var duty = known.reduce(function (n, a) { return n + Number(a.duty); }, 0);
    var box = el('div', { className: 'customs-note customs-late-sales customs-to-check', 'data-excise-to-check': '' });
    box.append(el('strong', { text: 'Check ' + U.plural(rows.length, 'sale') + ': ' + (known.length ? money(duty) + ' duty is' : 'the duty is') + ' not in these totals' }),
      el('p', { text: (one ? 'It' : 'Each') + ' may already be on an entry you lodged, under an invoice number that has changed since. biz-e can’t tell, so it hasn’t charged for ' + (one ? 'it' : 'them') + '.' }));
    var ul = el('ul');
    rows.forEach(function (a) {
      var li = el('li', {}, [el('span', { text: lateLine(a) + '. Look for it on your ' + a.belongs_to_label + ' entry.' })]);
      if (d.status !== 'lodged') {
        var ask = el('button', { type: 'button', className: 'customs-link-button', text: 'I’ve checked', 'aria-label': 'I’ve checked ' + U.displayReference(a.reference) + ', ' + a.product });
        ask.addEventListener('click', function () { askChecked(d, a); });
        li.append(ask);
      }
      ul.append(li);
    });
    box.append(ul);
    return box;
  }

  function askChecked(d, a) {
    var name = U.displayReference(a.reference);
    var warning = el('p', { className: 'customs-sheet__warning', role: 'alert', hidden: '' });
    var there = el('button', { type: 'button', className: 'workspace-button workspace-button--primary', text: 'Yes, it’s there' });
    var owed = el('button', { type: 'button', className: 'workspace-button', text: 'No, charge for it' });
    var no = el('button', { type: 'button', className: 'workspace-button', text: 'Cancel' });
    var sheet = el('dialog', { className: 'customs-sheet', 'aria-labelledby': 'check-sheet-title' }, [
      el('h2', { id: 'check-sheet-title', text: 'Is ' + name + ' on your ' + a.belongs_to_label + ' entry?' }),
      el('p', { text: lateLine(a) }),
      el('p', { text: 'It may be there under another number. Look for the same product and quantity.' }),
      el('p', { text: 'If it’s there, nothing more is owed. If not, its duty ' + (d ? 'goes on the entry for its date, or your next one if that is lodged.' : 'is still owed. If no entry is left for it to go on, it stays listed here as owed.') }),
      warning,
      el('div', { className: 'customs-sheet__actions' }, [no, owed, there]),
    ]);
    async function answer(isOwed) {
      warning.hidden = true; there.disabled = owed.disabled = true;
      try {
        var body = { period_start: d ? d.period_start : null, record: a.record, belongs_to: a.belongs_to, quantity: a.quantity, owed: isOwed,
          reason: (isOwed ? 'Not on the ' : 'Already on the ') + a.belongs_to_label + ' entry' };
        if (d && d.cca) body.cca = d.cca.id;
        await api('POST', '/api/compliant/nz-alcohol/excise/left-out', body);
      } catch (err) { warning.textContent = err.message; warning.hidden = false; there.disabled = owed.disabled = false; return; }
      sheet.close();
      try { await refresh(d); } catch (err) { fail(err.message); }
    }
    there.addEventListener('click', function () { answer(false); });
    owed.addEventListener('click', function () { answer(true); });
    no.addEventListener('click', function () { sheet.close(); });
    sheet.addEventListener('close', function () { sheet.remove(); });
    page.append(sheet);
    sheet.showModal();
  }

  function declaredElsewherePiece(d) {
    var rows = d.declared_elsewhere || [];
    if (!rows.length) return null;
    return el('p', { className: 'customs-note', 'data-excise-elsewhere': '', text: 'Not counted again: ' + rows.map(lateLine).join('; ') + '. ' + (rows.length === 1 ? 'It was' : 'They were') + ' already declared on another entry, or left out.' });
  }

  function lateText(a) {
    var text = a.product + ': ' + a.quantity + ' on ' + fmtDate(a.date) + ' (' + U.displayReference(a.reference) + ')' + (a.lal != null ? ', ' + a.lal + ' LAL' : '') +
      ', belongs to ' + a.belongs_to_label + (a.was_not_alcohol ? ' but was left out as not alcohol. ' : a.was_low_strength ? ' but was left out as too weak for excise. ' : ' but was recorded, or given that date, after it was lodged. ') +
      (a.already_declared ? 'This is only the extra: ' + U.qty(a.already_declared) + ' of this sale ' + (Number(a.already_declared) === 1 ? 'was' : 'were') + ' already declared. ' : '');
    if (a.unresolved) return text + 'Not in the totals: ' + a.reason.charAt(0).toLowerCase() + a.reason.slice(1) + '.';
    return text + (lateInTotal(a) ? 'Included in the totals.' : 'Not in the totals.');
  }

  // Bottles that came back with their duty paid, and have left again: in no total, and why.
  function dutyPaidPiece(d) {
    var rows = d.duty_paid || [];
    if (!rows.length) return null;
    var box = el('div', { className: 'customs-note customs-late-sales', 'data-excise-duty-paid': '' });
    var lal = rows.reduce(function (n, r) { return n + Number(r.lal || 0); }, 0);
    box.append(el('strong', { text: 'Duty already paid, so not charged again' }),
      el('p', { text: 'These came back into stock after their duty was paid, then left again. Their ' + num(lal, 3) + ' LAL isn’t in the totals.' }));
    var ul = el('ul');
    rows.forEach(function (r) {
      var c = r.credit || {};
      var from = c.kind === 'sale_reduced'
        ? 'From ' + U.displayReference(c.reference) + ', which got smaller after ' + c.belongs_to_label + ' was lodged'
        : 'Back in stock on ' + fmtDate(c.date) + (c.reference ? ': ' + U.displayReference(c.reference) : '');
      ul.append(el('li', {}, [el('span', {}, [document.createTextNode(lateLine(r)), el('span', { className: 'customs-late-sales__why', text: from })])]));
    });
    box.append(ul);
    return box;
  }

  // Customs rarely refunds duty, so "no" until someone says otherwise. Can be changed at any time, on a lodged entry too.
  function creditAnswer(d, r) {
    if (!r.duty) return null;
    if (r.duty === 'unpaid') return el('span', { className: 'customs-returns__meta', text: 'No duty was paid on these, so they owe duty when they next leave.' });
    var asks = Boolean(r.no_sale);
    var question = asks ? 'Was duty already paid on these?' : 'Did you claim this duty back from Customs?';
    var choices = asks ? [['Yes, paid', false], ['No', true]] : [['No, not claimed', false], ['Yes, claimed', true]];
    var now = { paid: false, claimed: true }[r.duty];
    var group = el('span', { className: 'customs-answer', role: 'group', 'aria-label': question + ' ' + r.product + (r.reference ? ', ' + U.displayReference(r.reference) : '') });
    choices.forEach(function (c) {
      var b = el('button', { type: 'button', className: 'customs-answer__choice', 'aria-pressed': String(now === c[1]), text: c[0] });
      b.addEventListener('click', async function () {
        if (now === c[1]) return;
        fail(''); group.querySelectorAll('button').forEach(function (x) { x.disabled = true; });
        try { await api('POST', '/api/compliant/nz-alcohol/excise/credits', { record: r.record, claimed: c[1] }); await refresh(d); }
        catch (err) { fail(err.message); group.querySelectorAll('button').forEach(function (x) { x.disabled = false; }); }
      });
      group.append(b);
    });
    var some = r.duty_was_paid_on ? 'Duty was only paid on ' + U.qty(r.duty_was_paid_on) + ' of them. ' : '';
    var means = some + (r.duty === 'paid' ? 'They owe no duty when they next leave.' : r.duty === 'claimed' ? 'They owe duty when they next leave.' : 'biz-e has no sale for these. They owe duty when they next leave, unless you say it was paid.');
    return el('span', { className: 'customs-returns__ask' }, [el('span', { text: question }), group, el('span', { className: 'customs-returns__meta', text: means })]);
  }

  function creditNote(d, rows, intro, meta, attr) {
    if (!rows.length) return null;
    var list = el('ul', { className: 'customs-returns' });
    list.setAttribute(attr, '');
    rows.forEach(function (r) {
      list.append(el('li', { className: 'product-image-heading' }, [
        U.productImage(r.product_image_url),
        el('span', {}, [
          el('strong', { text: r.product }),
          el('span', { className: 'customs-returns__meta', text: meta(r) }),
          creditAnswer(d, r),
        ].filter(Boolean)),
      ]));
    });
    return el('div', { className: 'customs-note' }, [el('p', { text: intro }), list]);
  }

  // Never taken off the totals: stock that came back, and sales now smaller than their entry declared.
  function creditPiece(d) {
    var smaller = (d.returns || []).filter(function (r) { return r.kind === 'sale_reduced'; });
    var back = (d.returns || []).filter(function (r) { return r.kind !== 'sale_reduced'; });
    var notes = [
      creditNote(d, back, 'This stock came back into the licensed area. Nothing has been taken off this entry’s totals. If you claim its duty back, Trade Single Window has a separate Duty credit field.', function (r) {
        return U.qty(r.quantity) + ' ' + r.unit + ' · ' + fmtDate(r.date) + (r.reference ? ' · ' + U.displayReference(r.reference) : '');
      }, 'data-excise-returns'),
      creditNote(d, smaller, (smaller.length === 1 ? 'This sale is' : 'These sales are') + ' smaller now than when declared. Nothing has been taken off this entry’s totals.', function (r) {
        return U.qty(r.quantity) + (r.unit ? ' ' + r.unit : '') + ' fewer than the ' + U.qty(r.declared) + ' declared · ' + r.lal + ' LAL · ' + U.displayReference(r.reference) + ' on ' + fmtDate(r.date) + ' · declared for ' + r.belongs_to_label;
      }, 'data-excise-smaller-sales'),
    ].filter(Boolean);
    return notes.length ? el('div', { className: 'customs-credits' }, notes) : null;
  }

  function breakdownPiece(d) {
    if (!(d.lines || []).length && !(d.adjustments || []).length) return null;
    var det = el('details', { className: 'customs-breakdown' });
    var count = (d.lines || []).reduce(function (n, l) { return n + l.removals.length; }, 0) + (d.adjustments || []).filter(lateInTotal).length;
    det.append(el('summary', { text: 'Where these figures come from · ' + U.plural(count, 'removal') }));
    var kinds = { sale: 'Sold', moved_out: 'Moved out', contract_dispatch: 'Contract dispatch' };
    (d.lines || []).forEach(function (l) {
      det.append(el('h4', { className: 'product-image-heading' }, [U.productImage(l.product_image_url), el('span', { text: l.product + ' · ' + U.amount(l.units, l.unit) + ' · ' + l.lal + ' LAL' })]));
      var ul = el('ul');
      // Lots from different workflows share a line's name but not its photo: then each removal
      // shows its own lot's photo (or the placeholder) instead of one for the line.
      var perLot = !l.product_image_url && l.removals.some(function (r) { return r.product_image_url; });
      if (perLot) ul.className = 'customs-breakdown__lots';
      l.removals.forEach(function (r) {
        var text = fmtDate(r.date) + ' · ' + (kinds[r.kind] || r.kind) + ' · ' + r.quantity + (r.batch ? ' from ' + r.batch : '') + ' at ' + r.abv_percent + '% · ' + U.displayReference(r.reference) + (r.customer ? ' · ' + r.customer : '') + ' · ' + r.lal + ' LAL';
        ul.append(perLot
          ? el('li', { className: 'product-image-heading' }, [U.productImage(r.product_image_url), el('span', { text: text })])
          : el('li', { text: text }));
      });
      det.append(ul);
    });
    if ((d.adjustments || []).length) {
      det.append(el('h4', { text: 'Carried in from lodged periods' }));
      var adj = el('ul');
      d.adjustments.forEach(function (a) { adj.append(el('li', { text: lateText(a) })); });
      det.append(adj);
    }
    return det;
  }

  function linksPiece(d) {
    var box = el('div', { className: 'customs-links-box' });
    var wrap = el('p', { className: 'customs-links' });
    wrap.append(el('a', { href: TSW_LOGIN, target: '_blank', rel: 'noopener', 'data-tsw-link': '', text: 'Open Trade Single Window ↗' }));
    box.append(wrap);
    // The estimate is one month's: a longer entry has none to compare with.
    if (d.period_start.slice(0, 7) === d.period_end.slice(0, 7)) {
      wrap.append(document.createTextNode(' · '), el('a', {
        href: '/crm/excise?month=' + d.period_start.slice(0, 7),
        'aria-describedby': 'excise-estimate-why',
        text: 'Compare with the sales estimate for ' + d.label,
      }));
      // GL-P05: visible text, not a tooltip, so phone and keyboard users see it too.
      box.append(el('p', { id: 'excise-estimate-why', className: 'excise-hint', text: 'The sales estimate comes from invoices, so it can differ from this filing draft: stock poured at tastings, samples and moves under bond leave without an invoice, and an invoice can be dated before or after the stock left.' }));
    }
    return box;
  }

  function lodgePiece(d) {
    if (d.status === 'lodged' || d.open || !d.entry) return null;
    var nil = isNil(d);
    var form = el('form', { className: 'customs-lodge' });
    var ref = el('input', { name: 'entry_reference', id: 'excise-entry-ref', placeholder: 'Customs entry number (optional)', maxlength: '100', 'aria-label': 'Customs entry number' });
    var on = el('input', { name: 'lodged_on', id: 'excise-lodged-on', type: 'date', 'aria-label': 'Lodged on' });
    on.value = U.todayIso();
    var forCca = d.cca ? ' for ' + d.cca.number : '';
    var btn = el('button', { type: 'submit', className: 'workspace-button workspace-button--primary', text: (nil ? 'Record nil return as lodged' : 'Record as lodged') + forCca });
    if ((d.credited_waiting || []).length) {
      form.append(el('p', { className: 'customs-lodge__warning', 'data-excise-credited-lodge': '' }, [
        document.createTextNode(creditedLodgeText(d.credited_waiting)),
        el('a', { href: MATCHING, text: 'Open Batch matching' }),
      ]));
    }
    if ((d.on_no_entry || []).length) {
      form.append(el('p', { className: 'customs-lodge__warning', 'data-excise-no-entry-lodge': '', text: noEntryWhat(d.on_no_entry) + (d.on_no_entry.length === 1 ? ' isn’t' : ' aren’t') + ' on this entry or any other. ' + noEntryDuty(d.on_no_entry) + ' See the warning at the top.' }));
    }
    form.append(ref, on, btn);
    form.addEventListener('submit', async function (e) {
      e.preventDefault(); fail(''); btn.disabled = true;
      try {
        var body = { period_start: d.period_start, period_end: d.period_end, lodged_on: on.value, entry_reference: ref.value };
        if (d.cca) body.cca = d.cca.id;
        var res = await api('POST', '/api/compliant/nz-alcohol/excise/lodge', body);
        state.draft = res.draft; await loadPeriods(); renderCcas(res.draft); renderDraft(res.draft); loadPosition();
        page.dispatchEvent(new CustomEvent('customs:lodged'));
      } catch (err) { fail(err.message); btn.disabled = false; }
    });
    return form;
  }

  function renderDraft(d) {
    draftEl.replaceChildren();
    // The entry sheet: the four figures to copy (tiles when wide, a list on a phone), the lines, then record it.
    [headPiece(d), noEntryPiece(d), problemsPiece(d), creditedPiece(d), tilesPiece(d), summaryListPiece(d), entryTablePiece(d), latePiece(d), toCheckPiece(d), dutyPaidPiece(d), listedOnlyPiece(d), leftOutPiece(d), declaredElsewherePiece(d), weakPiece(d), notAlcoholPiece(d), transfersPiece(d), creditPiece(d), lodgePiece(d), linksPiece(d), breakdownPiece(d)].forEach(function (p) { if (p) draftEl.append(p); });
  }

  // --- where things stand -----------------------------------------------------------------

  function renderPosition(p) {
    if (!positionEl) return;
    positionEl.replaceChildren();
    var y = p.year || {}; var st = p.stocktake || {}; var setup = p.setup || {};
    var toLodge = p.unlodged_periods || 0;
    var lodgeFact = toLodge
      ? U.fact('To lodge', U.plural(toLodge, 'entry', 'entries'), p.overdue_periods ? p.overdue_periods + ' overdue' : 'Next due ' + shortDate((state.periods.find(function (x) { return !x.open && x.status !== 'lodged'; }) || {}).due), p.overdue_periods ? 'bad' : 'warn')
      : U.fact('To lodge', 'All lodged', 'Next: ' + (p.this_period || {}).label + ' after it ends', 'good');
    var thisPeriod = p.this_period || {};
    var periodFact = U.fact(thisPeriod.label ? thisPeriod.label + ' so far' + (thisPeriod.ccas > 1 ? ', ' + thisPeriod.ccas + ' CCAs' : '') : 'This period', thisPeriod.estimate != null ? money(thisPeriod.estimate) : num(thisPeriod.total_lal || 0, 3) + ' LAL', thisPeriod.estimate != null ? num(thisPeriod.total_lal || 0, 3) + ' LAL removed' : 'Estimate once every product is set up');
    var stockFact = st.open_differences
      ? U.fact('Stocktake', U.plural(st.open_differences, 'difference') + ' open', money(st.open_duty) + ' duty if removed', 'warn')
      : U.fact('Stocktake', st.next_due ? (st.overdue ? 'Overdue' : 'Due ' + U.dayMonth(st.next_due)) : 'Not scheduled', (st.last_completed_on ? 'Last counted ' + fmtDate(st.last_completed_on) : 'No stocktake yet') + ((st.sites || []).length > 1 ? ' at ' + st.site : ''), st.overdue ? 'bad' : '');
    var yearFact = U.fact('Duty, last 12 months', U.wholeMoney(y.duty), y.estimated_duty && Number(y.estimated_duty) ? U.wholeMoney(y.lodged_duty) + ' lodged + ' + U.wholeMoney(y.estimated_duty) + ' to lodge' : U.plural(y.lodged_periods || 0, 'entry', 'entries') + ' lodged');
    var facts = el('div', { className: 'customs-position__facts' }, [lodgeFact, periodFact, yearFact, stockFact]);
    if ((setup.incomplete || []).length) facts.append(U.fact('Setup', U.plural(setup.incomplete.length, 'product') + ' to finish', setup.incomplete.slice(0, 2).join(', '), 'warn'));

    positionEl.append(facts);
    var nowhere = nowherePiece(p.on_no_entry || []);
    if (nowhere) positionEl.append(nowhere);
  }

  // What is still to charge or to check that no entry can show, such as when its licence has ended.
  function nowherePiece(rows) {
    if (!rows.length) return null;
    var one = rows.length === 1;
    var box = el('div', { className: 'customs-attention customs-nowhere', role: 'note', 'data-excise-nowhere': '' });
    box.append(el('strong', { text: U.plural(rows.length, 'sale') + (one ? ' is' : ' are') + ' on no excise entry' }),
      el('p', { text: 'No entry left to lodge can show ' + (one ? 'it' : 'them') + '. If duty is owed, sort it out with Customs directly.' }));
    var ul = el('ul');
    rows.forEach(function (a) {
      var li = el('li', {}, [el('span', { text: lateLine(a) + (a.licence ? ' · ' + a.licence : '') + (a.still === 'no_licence'
        ? (a.duty == null && a.reason ? ' · ' + a.reason : '') + '. No CCA licence covered it that day: add the licence or area that did, or correct its dates.'
        : a.still === 'to_check'
        ? '. It may already be on your ' + a.belongs_to_label + ' entry under an older invoice number: look for it there.'
        : '. It belongs to ' + a.belongs_to_label + ', and its duty is still owed.') })]);
      if (a.still !== 'no_licence') {
        var check = a.still === 'to_check';
        var ask = el('button', { type: 'button', className: 'customs-link-button', text: check ? 'I’ve checked' : 'Paid another way',
          'aria-label': (check ? 'I’ve checked ' : 'Paid another way: ') + U.displayReference(a.reference) + ', ' + a.product });
        ask.addEventListener('click', function () { (check ? askChecked : askLeaveOut)(null, a); });
        li.append(' ', ask);
      }
      ul.append(li);
    });
    box.append(ul);
    return box;
  }

  async function loadPosition() {
    try { state.position = await api('GET', '/api/compliant/nz-alcohol/excise/position'); renderPosition(state.position); }
    catch (err) { fail(err.message); }
  }

  // The one line about Records for Customs: how many of its checks have current proof.
  async function loadRecordsHint() {
    var hint = page.querySelector('[data-customs-records-hint]');
    if (!hint) return;
    var overview = await api('GET', '/api/compliant/overview');
    var fw = (overview.frameworks || []).find(function (f) { return f.slug === 'customs-alcohol'; });
    if (!fw) return;
    var current = fw.controls.filter(function (c) { return c.state === 'compliant'; }).length;
    hint.textContent = current + ' of ' + fw.controls.length + ' checks have current proof';
  }

  Promise.all([loadPeriods(), loadPosition(), loadRecordsHint()]).catch(function (err) { fail(err.message); }).finally(function () {
    // The "next due" fact reads the periods, which may land after the position.
    if (state.position) renderPosition(state.position);
    page.setAttribute('aria-busy', 'false');
  });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
  document.addEventListener('htmx:afterSwap', init);
})();
