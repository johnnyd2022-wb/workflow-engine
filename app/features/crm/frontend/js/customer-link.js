/* One customer across biz-e and Xero (SALES-NX-IDENTITY).

   window.crmCustomerLink.open({ customerId, customerName, onDone }) opens a bottom sheet to link the
   customer to its Xero contact, or create it in Xero. onDone({ customer }) runs once it is in Xero, so the
   page that asked can carry on where it stopped.
   <crm-customer-link customer-id customer-name can-link can-undo> is the row on the customer page. It
   fires a bubbling "customer-linked" event when something changed. */
(function () {
  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([key, value]) => {
      if (value === false || value == null) return;
      if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? '' : value);
    });
    children.flat().forEach((child) => { if (child != null) node.append(child); });
    return node;
  }

  function button(label, kind, onclick) {
    return el('button', { type: 'button', class: `workspace-button ${kind}`.trim(), onclick }, label);
  }

  function url(customerId, action) {
    return `/customers/${encodeURIComponent(customerId)}/${action}`;
  }

  function send(customerId, action, method, body) {
    return CRMAPI.request(url(customerId, action), { method, body });
  }

  function makeSheet(title) {
    const heading = el('h2', { id: 'cl-title' }, title);
    const body = el('div', { class: 'cl-body' });
    const foot = el('div', { class: 'cl-foot' });
    const dialog = el('dialog', { class: 'cl-sheet', 'aria-labelledby': 'cl-title' },
      el('div', { class: 'cl-grip', 'aria-hidden': 'true' }),
      el('div', { class: 'cl-head' }, heading,
        el('button', { type: 'button', class: 'cl-close', 'aria-label': 'Close', onclick: () => dialog.close() }, '×')),
      body, foot);
    dialog.addEventListener('click', (event) => { if (event.target === dialog) dialog.close(); });
    dialog.addEventListener('close', () => dialog.remove());
    (document.getElementById('page-content') || document.body).append(dialog);
    dialog.showModal();
    return { dialog, heading, body, foot };
  }

  function option(match, chosen, onpick) {
    const details = [match.email_address, match.phone_number, match.account_number && `Account ${match.account_number}`];
    const radio = el('input', { type: 'radio', name: 'cl-match', value: match.id, checked: chosen, onchange: onpick });
    return el('label', { class: 'cl-option' }, radio,
      el('span', { class: 'cl-option__text' },
        el('span', { class: 'cl-option__name' }, match.name),
        el('span', { class: 'cl-option__details' }, details.filter(Boolean).join(' · ') || 'No contact details in Xero'),
        match.same.length || match.against.length
          ? el('span', { class: 'cl-reasons' },
            match.same.map((reason) => el('span', { class: 'cl-reason' }, reason)),
            match.against.map((reason) => el('span', { class: 'cl-reason cl-reason--against' }, reason)))
          : null));
  }

  function open({ customerId, customerName, onDone }) {
    const name = customerName || 'this customer';
    const sheet = makeSheet(`Find ${name} in Xero`);
    const state = { matches: [], chosen: null, search: '', confirmNew: false, confirmDifferences: false, busy: false };
    const intro = el('p', { class: 'cl-muted' });
    const notice = el('p', { role: 'alert', hidden: true });
    const list = el('fieldset', { class: 'cl-list', 'aria-label': 'Xero contacts' });
    const search = el('input', {
      type: 'search', class: 'cl-search', placeholder: 'Search Xero contacts', 'aria-label': 'Search Xero contacts', maxlength: '200',
    });
    const createButton = button('Create in Xero', 'cl-foot__aside', create);
    const linkButton = button('Link', 'workspace-button--primary', link);
    sheet.body.append(intro, notice, search, list);
    sheet.foot.append(createButton, linkButton);

    function say(message, error) {
      notice.textContent = message || '';
      notice.hidden = !message;
      notice.className = `cl-notice${error ? ' cl-notice--error' : ''}`;
    }

    function render() {
      list.replaceChildren(...state.matches.map((match) => option(match, match.id === state.chosen, () => {
        state.chosen = match.id;
        state.confirmDifferences = false;
        say('');
        render();
        const picked = list.querySelector('input:checked');
        if (picked) picked.focus();
      })));
      if (!state.matches.length && state.search) list.append(el('p', { class: 'cl-muted' }, 'No Xero contact matches that search.'));
      linkButton.disabled = state.busy || !state.chosen;
      createButton.disabled = state.busy;
      linkButton.textContent = state.confirmDifferences ? 'Link anyway' : 'Link';
      createButton.textContent = state.confirmNew ? 'Create a new contact' : 'Create in Xero';
    }

    let latest = 0;
    async function load() {
      const request = ++latest;
      list.setAttribute('aria-busy', 'true');
      try {
        const query = state.search ? `?search=${encodeURIComponent(state.search)}` : '';
        const found = await CRMAPI.request(url(customerId, `xero-matches${query}`));
        if (request !== latest) return;
        if (found.linked) return finish(found);
        if (!found.xero_connected) {
          intro.textContent = 'Xero isn’t connected.';
          search.hidden = createButton.hidden = linkButton.hidden = true;
          return;
        }
        state.matches = found.matches;
        if (!state.matches.some((match) => match.id === state.chosen)) state.chosen = null;
        const only = state.matches.length === 1 && state.matches[0].strength === 'strong';
        if (!state.search) {
          if (only) state.chosen = state.matches[0].id;
          intro.textContent = state.matches.length
            ? 'Pick the Xero contact that is the same business, and keep one history for both.'
            : `Nothing in Xero looks like ${name}. Search for the contact, or create it in Xero.`;
        }
        render();
      } catch (error) {
        if (request === latest) say(error.message, true);
      } finally {
        list.removeAttribute('aria-busy');
      }
    }

    function finish(result) {
      sheet.dialog.close();
      if (onDone) onDone(result);
    }

    async function run(action) {
      state.busy = true;
      say('');
      render();
      try {
        finish(await action());
      } catch (error) {
        const body = error.body || {};
        if (body.code === 'details_differ') {
          state.confirmDifferences = true;
          say(error.message);
        } else if (body.code === 'possible_matches') {
          state.confirmNew = true;
          state.search = search.value = '';
          state.matches = body.matches;
          say('Xero already has a contact that may be this customer. Link it if it is the same business.');
        } else {
          say(error.message, true);
        }
      } finally {
        state.busy = false;
        render();
      }
    }

    function link() {
      run(() => send(customerId, 'xero-link', 'POST', {
        xero_customer_id: state.chosen, confirm_differences: state.confirmDifferences,
      }));
    }

    function create() {
      run(() => send(customerId, 'xero-create', 'POST', { confirm_new: state.confirmNew }));
    }

    let typing = null;
    search.addEventListener('input', () => {
      clearTimeout(typing);
      typing = setTimeout(() => { state.search = search.value.trim(); load(); }, 250);
    });
    render();
    return load();
  }

  function undo({ customerId, customerName, onDone }) {
    const sheet = makeSheet(`Undo the Xero link for ${customerName}?`);
    const notice = el('p', { role: 'alert', class: 'cl-notice cl-notice--error', hidden: true });
    sheet.body.append(
      el('p', {}, 'The Xero contact becomes a customer of its own again, with its Xero invoices, credits and returns.'),
      el('p', { class: 'cl-muted' }, 'Invoices made in biz-e, and notes and tasks added since the link, stay with this customer.'),
      notice);
    const confirm = button('Undo the link', 'workspace-button--primary', async () => {
      confirm.disabled = true;
      try {
        const result = await send(customerId, 'xero-link', 'DELETE');
        sheet.dialog.close();
        if (onDone) onDone(result);
      } catch (error) {
        notice.textContent = error.message;
        notice.hidden = false;
        confirm.disabled = false;
      }
    });
    sheet.foot.append(button('Keep it linked', '', () => sheet.dialog.close()), confirm);
  }

  class CustomerLinkRow extends HTMLElement {
    static get observedAttributes() { return ['customer-id']; }

    connectedCallback() { this.load(); }

    attributeChangedCallback() { if (this.isConnected) this.load(); }

    async load() {
      const customerId = this.getAttribute('customer-id');
      if (!customerId || typeof CRMAPI === 'undefined') return;
      let found;
      try { found = await CRMAPI.request(url(customerId, 'xero-matches')); } catch (_) { return; }
      if (customerId !== this.getAttribute('customer-id')) return;
      this.replaceChildren(...this.row(customerId, found));
    }

    row(customerId, found) {
      const options = {
        customerId,
        customerName: this.getAttribute('customer-name') || found.customer.name,
        onDone: () => {
          this.load();
          this.dispatchEvent(new CustomEvent('customer-linked', { bubbles: true }));
        },
      };
      if (found.xero_connected && !found.linked && this.getAttribute('can-link') === 'true') {
        const likely = found.matches.length;
        return [el('div', { class: 'cl-row' },
          el('span', {}, likely ? 'Xero may already have this customer.' : 'This customer isn’t in the connected Xero organisation.'),
          button(likely ? 'Check the match' : 'Find in Xero', '', () => open(options)))];
      }
      if (found.can_undo && this.getAttribute('can-undo') === 'true') {
        return [el('div', { class: 'cl-row' }, el('span', {}, 'Linked to a Xero contact by your team.'),
          button('Undo the link', '', () => undo(options)))];
      }
      return [];
    }
  }

  window.crmCustomerLink = { open, undo, parts: { el, button, makeSheet } };
  if (!customElements.get('crm-customer-link')) customElements.define('crm-customer-link', CustomerLinkRow);
})();
