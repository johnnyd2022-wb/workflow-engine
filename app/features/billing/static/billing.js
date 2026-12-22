/* BILLING-INVOICES: Settings > Billing. Text goes in with textContent only. */
(function () {
  'use strict';
  const STATUS = { overdue: 'Overdue', due: 'Due', paid: 'Paid', credited: 'Credited' };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  // A plain date, never through a time zone.
  function day(iso) {
    if (!iso) return '';
    const parts = iso.split('-').map(Number);
    return new Date(Date.UTC(parts[0], parts[1] - 1, parts[2])).toLocaleDateString('en-NZ',
      { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' });
  }
  function money(amount, currency) {
    const text = Number(amount).toLocaleString('en-NZ', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return currency && currency !== 'NZD' ? currency + ' ' + text : '$' + text;
  }

  window.bize.onPage('[data-billing]', function (root) {
    const find = selector => root.querySelector(selector);
    const status = find('[data-bl-status]');
    const retry = find('[data-bl-retry]');
    const form = find('[data-bl-contact]');
    const message = find('[data-bl-contact-message]');
    let gone = false;

    function showPlan(plan) {
      const box = find('[data-bl-plan]');
      box.replaceChildren();
      if (!plan) {
        box.append(el('p', 'bl-muted', "You're not on a paid plan yet, so there is nothing to pay."));
        return;
      }
      const row = el('div', 'bl-plan');
      row.append(el('p', 'bl-plan__name', plan.name));
      if (plan.price !== null) {
        const price = el('p', 'bl-plan__price', money(plan.price) + ' ');
        price.append(el('small', '', '+ GST a ' + plan.period));
        row.append(price);
      }
      if (plan.next_invoice_on) row.append(el('p', 'bl-plan__next', 'Next invoice on ' + day(plan.next_invoice_on)));
      box.append(row);
    }

    function invoiceRow(invoice) {
      const row = el('li', 'bl-invoice');
      const about = el('div');
      about.append(el('span', 'bl-invoice__number', invoice.number));
      const dates = ['Issued ' + day(invoice.issued_on)];
      if (invoice.due_on && (invoice.status === 'due' || invoice.status === 'overdue')) dates.push('due ' + day(invoice.due_on));
      about.append(el('span', 'bl-invoice__dates', dates.join(', ')));
      const link = el('a', 'workspace-button', 'Download');
      link.href = '/api/core/billing/invoices/' + encodeURIComponent(invoice.id) + '/pdf';
      link.setAttribute('hx-boost', 'false');
      link.setAttribute('aria-label', 'Download invoice ' + invoice.number);
      row.append(about, el('span', 'bl-invoice__total', money(invoice.total, invoice.currency)),
        el('span', 'bl-chip bl-chip--' + invoice.status, STATUS[invoice.status] || ''), link);
      return row;
    }

    function show(data) {
      showPlan(data.plan);
      find('[data-bl-invoices]').replaceChildren(...data.invoices.map(invoiceRow));
      find('[data-bl-none]').hidden = data.invoices.length > 0;
      const late = data.invoices.filter(invoice => invoice.status === 'overdue');
      const notice = find('[data-bl-overdue]');
      notice.hidden = late.length === 0;
      notice.textContent = late.length === 1
        ? 'Invoice ' + late[0].number + ' was due on ' + day(late[0].due_on) + '. If you have already paid it, thank you.'
        : late.length + ' invoices are past their due date. If you have already paid them, thank you.';
      const owing = data.invoices.some(invoice => invoice.status === 'due' || invoice.status === 'overdue');
      find('[data-bl-pay]').hidden = !(owing && data.how_to_pay);
      find('[data-bl-pay-text]').textContent = data.how_to_pay || '';
      form.elements.name.value = data.contact.name || '';
      form.elements.email.value = data.contact.email || '';
      root.querySelectorAll('[data-bl-loaded]').forEach(card => { card.hidden = false; });
    }

    async function load() {
      status.hidden = false;
      status.textContent = 'Loading billing…';
      retry.hidden = true;
      try {
        const response = await fetch('/api/core/billing', { credentials: 'same-origin' });
        if (!response.ok) throw new Error('billing');
        const data = await response.json();
        if (gone) return;
        show(data);
        status.hidden = true;
      } catch (error) {
        if (gone) return;
        status.textContent = "Billing couldn't be loaded.";
        retry.hidden = false;
      }
    }

    async function save(event) {
      event.preventDefault();
      const button = form.querySelector('[type="submit"]');
      const token = document.querySelector('meta[name="csrf-token"]');
      button.disabled = true;
      message.textContent = '';
      delete message.dataset.error;
      let text = "Your changes weren't saved. Please try again.";
      let saved = false;
      try {
        const response = await fetch('/api/core/billing/contact', {
          method: 'PUT',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': token ? token.content : '' },
          body: JSON.stringify({ name: form.elements.name.value, email: form.elements.email.value.trim() }),
        });
        saved = response.ok;
        if (saved) text = 'Saved.';
        else if (response.status === 400) text = 'Enter a valid email address, or leave it empty.';
      } catch (error) { /* the message already says it wasn't saved */ }
      if (gone) return;
      message.textContent = text;
      if (!saved) message.dataset.error = '';
      button.disabled = false;
    }

    retry.addEventListener('click', load);
    form.addEventListener('submit', save);
    load();
    return function () { gone = true; };
  });
})();
