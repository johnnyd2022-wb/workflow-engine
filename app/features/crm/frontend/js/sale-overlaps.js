/* The review page for sales in both Xero and Biz-E (SALES-NX-OVERLAP): one card per pair, decide, undo, and
   link two invoices by hand. Uses the sheet helpers of customer-link.js. */
(function () {
  const root = document.querySelector('[data-same-sales]');
  if (!root || root.dataset.ready || !window.crmCustomerLink) return;
  root.dataset.ready = 'true';
  const { el, button, makeSheet } = window.crmCustomerLink.parts;
  const canDecide = root.dataset.canDecide === 'true';
  const list = root.querySelector('[data-pairs]');
  const status = root.querySelector('[data-status]');
  const tabs = [...root.querySelectorAll('[data-tab]')];
  const linkButton = root.querySelector('[data-link-sales]');
  let decided = false;

  const money = (value, currency) => new Intl.NumberFormat('en-NZ', { style: 'currency', currency }).format(value);
  const day = (iso) => (iso
    ? new Date(`${iso}T00:00:00`).toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' })
    : 'No date');

  function say(message, { error = false, undo = null } = {}) {
    status.replaceChildren();
    status.hidden = !message;
    if (!message) return;
    status.className = error ? 'cl-notice cl-notice--error' : 'cl-row';
    status.append(el('span', {}, message));
    if (undo) status.append(button('Undo', '', () => act(`/sale-overlaps/${undo}/decision`, { method: 'DELETE' }, () => 'Decision undone.')));
  }

  function lines(doc) {
    if (!doc.lines.length) return null;
    const shown = doc.lines.slice(0, 5);
    return el('ul', { class: 'so-lines' },
      shown.map((line) => el('li', {},
        el('span', {}, `${line.quantity == null ? '' : `${line.quantity} × `}${line.description || 'No description'}`),
        el('span', {}, line.amount == null ? '' : money(line.amount, doc.currency)))),
      doc.lines.length > shown.length
        ? el('li', {}, el('span', {}, `and ${doc.lines.length - shown.length} more`), el('span', {}, '')) : null);
  }

  function documentCard(pair, source) {
    const doc = pair[source];
    const counts = source === 'bize' || !pair.held;
    return el('div', { class: `so-doc${counts ? '' : ' so-doc--held'}` },
      el('div', { class: 'so-doc__source' }, el('span', {}, source === 'bize' ? 'Biz-E' : 'Xero'),
        el('span', { class: `so-tag${counts ? '' : ' so-tag--held'}` }, counts ? 'Counted' : 'Not counted')),
      el('div', { class: 'so-doc__number' }, doc.number || 'No number'),
      el('div', { class: 'so-doc__total' }, money(doc.total, doc.currency)),
      el('div', { class: 'so-doc__meta' }, `${doc.customer || 'No customer'} · ${day(doc.date)}`),
      doc.reference ? el('div', { class: 'so-doc__meta' }, `Reference ${doc.reference}`) : null,
      lines(doc));
  }

  function explain(pair) {
    const what = pair.kind === 'invoice' ? 'sale' : 'credit';
    const amount = money(pair.xero.total, pair.xero.currency);
    if (pair.changed.length && pair.status === 'pending') {
      const list = pair.changed.map(({ source, before, after }) => `the ${source === 'bize' ? 'Biz-E' : 'Xero'} total went from `
        + `${money(before, pair[source].currency)} to ${money(after, pair[source].currency)}`).join(' and ');
      return `You said this was one ${what}. Since then ${list}. Only the Biz-E one counts until you decide again.`;
    }
    if (pair.stock_tied && !pair.held && pair.status === 'pending') {
      return 'Both count, because the Xero sale has a return or was sold at an outing. If they are one sale, void the Biz-E invoice.';
    }
    if (pair.status === 'duplicate') return `One ${what}. Only the Biz-E one counts.`;
    if (pair.status === 'distinct') return `Two ${what}s. Both count.`;
    return pair.kind === 'invoice'
      ? `If they are two sales, ${amount} is added to your sales and its stock is taken.`
      : `If they are two credits, another ${amount} comes off your sales.`;
  }

  function pairCard(pair) {
    const one = pair.kind === 'invoice' ? 'sale' : 'credit';
    const actions = [];
    if (canDecide && pair.status === 'pending') {
      actions.push(button(`Two ${one}s`, '', () => decide(pair, false)));
      if (pair.held) actions.push(button(`Same ${one}`, 'workspace-button--primary', () => decide(pair, true)));
    } else if (canDecide) {
      actions.push(button('Undo', '', () => act(`/sale-overlaps/${pair.id}/decision`, { method: 'DELETE' }, () => 'Decision undone.')));
    }
    return el('article', { class: 'workspace-card so-pair', 'data-pair': pair.status },
      el('div', { class: 'so-pair__top' }, el('h2', {}, pair.bize.customer || pair.xero.customer || 'No customer'),
        el('span', { class: 'cl-reasons' },
          pair.same.map((reason) => el('span', { class: 'cl-reason' }, reason)),
          pair.against.map((reason) => el('span', { class: 'cl-reason cl-reason--against' }, reason)))),
      el('div', { class: 'so-docs' }, documentCard(pair, 'bize'), documentCard(pair, 'xero')),
      pair.paid_in_xero_only
        ? el('p', { class: 'so-note' }, 'Xero says this is paid, and Biz-E doesn’t. If they are one sale, mark the Biz-E invoice as paid.') : null,
      el('div', { class: 'so-actions' }, el('p', { class: 'so-note' }, explain(pair)), actions));
  }

  function empty() {
    return el('div', { class: 'workspace-card so-empty' },
      el('h2', {}, decided ? 'No decisions yet' : 'Nothing to decide'),
      el('p', { class: 'so-note' }, decided
        ? 'Pairs you decide on are listed here, and can be undone.'
        : 'When a sale from Xero looks like one already in Biz-E, it appears here.'));
  }

  async function load() {
    list.setAttribute('aria-busy', 'true');
    try {
      const found = await CRMAPI.request(`/sale-overlaps${decided ? '?decided=true' : ''}`);
      list.replaceChildren(...(found.items.length ? found.items.map(pairCard) : [empty()]));
      if (found.total > found.items.length) {
        list.append(el('p', { class: 'so-note' }, `Showing ${found.items.length} of ${found.total}.`));
      }
    } catch (error) {
      list.replaceChildren(el('div', { class: 'workspace-card so-empty' },
        el('h2', {}, 'This couldn’t load'), el('p', { class: 'so-note' }, error.message), button('Try again', '', load)));
    } finally {
      list.removeAttribute('aria-busy');
    }
  }

  async function act(path, options, message) {
    list.querySelectorAll('button').forEach((node) => { node.disabled = true; });
    try {
      const { overlap } = await CRMAPI.request(path, options);
      say(message(overlap), { undo: ['duplicate', 'distinct'].includes(overlap.status) ? overlap.id : null });
    } catch (error) {
      say(error.message, { error: true });
    }
    await load();
  }

  function decide(pair, same) {
    const what = pair.kind === 'invoice' ? 'sale' : 'credit';
    return act(`/sale-overlaps/${pair.id}/decision`, { method: 'POST', body: { same_sale: same } },
      () => (same ? `Kept as one ${what}.` : `Counted as two ${what}s.`));
  }

  function picker(source, title, onpick) {
    const options = el('fieldset', { class: 'cl-list', 'aria-label': title });
    const search = el('input', {
      type: 'search', class: 'cl-search', placeholder: 'Number, reference or customer', 'aria-label': `Search ${title}`, maxlength: '200',
    });
    let latest = 0;
    async function find() {
      const request = ++latest;
      onpick(null);
      let items;
      try {
        ({ items } = await CRMAPI.request(`/sale-overlaps/invoices?source=${source}&search=${encodeURIComponent(search.value.trim())}`));
      } catch (error) {
        if (request === latest) options.replaceChildren(el('p', { class: 'cl-muted' }, error.message));
        return;
      }
      if (request !== latest) return;
      options.replaceChildren(...items.map((doc) => el('label', { class: 'cl-option' },
        el('input', { type: 'radio', name: `so-${source}`, value: doc.id, onchange: () => onpick(doc.id) }),
        el('span', { class: 'cl-option__text' },
          el('span', { class: 'cl-option__name' }, `${doc.number || 'No number'} · ${money(doc.total, doc.currency)}`),
          el('span', { class: 'cl-option__details' }, `${doc.customer || 'No customer'} · ${day(doc.date)}`)))));
      if (!items.length) options.append(el('p', { class: 'cl-muted' }, 'No approved invoice matches.'));
    }
    let typing = null;
    search.addEventListener('input', () => { clearTimeout(typing); typing = setTimeout(find, 250); });
    find();
    return el('div', { class: 'so-pick' }, el('h3', {}, title), search, options);
  }

  function openLink() {
    const sheet = makeSheet('Link two invoices');
    const chosen = { bize: null, xero: null };
    const notice = el('p', { role: 'alert', class: 'cl-notice cl-notice--error', hidden: true });
    const confirm = button('Link as one sale', 'workspace-button--primary', async () => {
      confirm.disabled = true;
      try {
        const { overlap } = await CRMAPI.request('/sale-overlaps', {
          method: 'POST', body: { xero_invoice_id: chosen.xero, bize_invoice_id: chosen.bize },
        });
        sheet.dialog.close();
        say('Kept as one sale.', { undo: overlap.id });
        load();
      } catch (error) {
        notice.textContent = error.message;
        notice.hidden = false;
        confirm.disabled = false;
      }
    });
    const pick = (source) => (id) => { chosen[source] = id; confirm.disabled = !(chosen.bize && chosen.xero); };
    confirm.disabled = true;
    sheet.body.append(el('p', { class: 'cl-muted' }, 'Pick the same sale on each side. Only the Biz-E invoice will count.'), notice,
      el('div', { class: 'so-picks' }, picker('bize', 'Biz-E invoices', pick('bize')), picker('xero', 'Xero invoices', pick('xero'))));
    sheet.foot.append(confirm);
  }

  tabs.forEach((tab) => tab.addEventListener('click', () => {
    decided = tab.dataset.tab === 'decided';
    tabs.forEach((other) => other.setAttribute('aria-pressed', String(other === tab)));
    say('');
    load();
  }));
  if (linkButton) linkButton.addEventListener('click', openLink);
  // On a full page load this script runs before crm-api.js, which is lower down the page.
  if (window.CRMAPI) load(); else document.addEventListener('DOMContentLoaded', load, { once: true });
})();
