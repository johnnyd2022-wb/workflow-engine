/* Export biz-e invoices for an accountant (SALES-NX-EXPORT): choose the dates, see the totals and what may
   already be in Xero, download one CSV. Nothing is sent anywhere. Uses the sheet of customer-link.js. */
(function () {
  const opener = document.querySelector('[data-export-invoices]');
  if (!opener || opener.dataset.ready || !window.crmCustomerLink) return;
  opener.dataset.ready = 'true';
  const { el, button, makeSheet } = window.crmCustomerLink.parts;

  const count = (n, one) => `${n} ${one}${n === 1 ? '' : 's'}`;
  function named(numbers) {
    const shown = numbers.slice(0, 5).join(', ').replaceAll('-', '\u2011'); // a number never breaks over two lines
    return numbers.length > 5 ? `${shown} and ${numbers.length - 5} more` : shown;
  }

  function lastMonth() {
    const [year, month] = invoiceToday().split('-').map(Number);
    return [invoiceIsoDate(new Date(year, month - 2, 1)), invoiceIsoDate(new Date(year, month - 1, 0))];
  }

  function totals(sum) {
    const row = (name, value, kind) => el('div', kind ? { class: kind } : {}, el('dt', {}, name), el('dd', {}, invoiceMoney(value, sum.currency)));
    return el('dl', { 'data-export-totals': sum.currency },
      row('Excluding GST', sum.excl_gst), row('GST', sum.gst), row(`Total, ${sum.currency}`, sum.incl_gst, 'ie-sum'));
  }

  function duplicates(found) {
    const parts = [];
    if (found.in_xero.length) parts.push(`Already in Xero: ${named(found.in_xero)}. Don’t enter ${found.in_xero.length === 1 ? 'it' : 'them'} again.`);
    if (found.maybe_in_xero.length) parts.push(`May already be in Xero: ${named(found.maybe_in_xero)}.`);
    if (!parts.length) return null;
    return el('p', { class: 'cl-notice', 'data-export-duplicates': true }, `${parts.join(' ')} The file marks each one. `,
      found.maybe_in_xero.length ? el('a', { href: '/crm/same-sales' }, 'Check them first') : null);
  }

  function describe(found) {
    const documents = found.invoices + found.credit_notes;
    const left = [];
    if (found.drafts) left.push(count(found.drafts, 'draft'));
    if (found.voided.length) left.push(`voided ${named(found.voided)}`);
    return [
      el('p', { 'data-export-count': true }, documents
        ? [count(found.invoices, 'invoice'), found.credit_notes ? count(found.credit_notes, 'credit note') : null].filter(Boolean).join(' and ')
        : 'No approved biz-e invoices in these dates.'),
      ...found.totals.map(totals),
      duplicates(found),
      left.length ? el('p', { class: 'ie-small' }, `Left out: ${left.join('; ')}.`) : null,
      documents ? el('p', { class: 'ie-small' }, 'One row per invoice line, with credit notes as minus amounts. Only invoices issued in biz-e are included, and nothing is sent to Xero. Once they are entered, the totals for these dates should match the ones above.') : null,
    ].filter(Boolean);
  }

  function open() {
    const sheet = makeSheet('Export invoices for your accountant');
    const [first, last] = lastMonth();
    const from = el('input', { type: 'date', value: first, required: true, onchange: preview });
    const to = el('input', { type: 'date', value: last, required: true, onchange: preview });
    const result = el('div', { class: 'ie-result', role: 'status' });
    const problem = el('p', { class: 'cl-notice cl-notice--error', role: 'alert', hidden: true });
    const save = button('Download CSV', 'workspace-button--primary', download);
    let turn = 0;
    sheet.body.append(
      el('div', { class: 'ie-dates' }, el('label', {}, 'First day', from), el('label', {}, 'Last day', to)), problem, result);
    sheet.foot.append(save);

    const query = () => new URLSearchParams({ from: from.value, to: to.value });
    function fail(message) {
      problem.textContent = message || '';
      problem.hidden = !message;
    }

    async function preview() {
      const mine = (turn += 1);
      save.disabled = true;
      result.setAttribute('aria-busy', 'true');
      try {
        const found = await CRMAPI.request(`/invoice-export?${query()}`);
        if (mine !== turn) return;
        fail('');
        result.replaceChildren(...describe(found));
        save.disabled = !(found.invoices + found.credit_notes);
      } catch (error) {
        if (mine !== turn) return;
        result.replaceChildren();
        fail(error.message || 'The invoices could not load.');
      } finally {
        if (mine === turn) result.removeAttribute('aria-busy');
      }
    }

    async function download() {
      save.disabled = true;
      fail('');
      try {
        const reply = await fetch(`/api/crm/invoice-export.csv?${query()}`);
        if (!reply.ok) {
          const body = await reply.json().catch(() => ({}));
          throw new Error(reply.status === 429 ? 'You’ve exported many times in the last hour. Try again later.' : body.error || 'The file could not be made.');
        }
        const url = URL.createObjectURL(await reply.blob());
        const link = el('a', { href: url, download: `biz-e-invoices-${from.value}-to-${to.value}.csv` });
        sheet.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 10000);
      } catch (error) {
        fail(error.message);
      } finally {
        save.disabled = false;
      }
    }

    preview();
  }

  opener.addEventListener('click', open);
})();
