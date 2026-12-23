/* <crm-held-sales customer-id>: says how many Xero sales the totals on this page leave out, and how much,
   because Biz-E may already have them (SALES-NX-OVERLAP). Empty when there are none. */
(function () {
  const REVIEW = '/crm/same-sales';

  function money(amounts) {
    return amounts.map(({ currency, total }) =>
      new Intl.NumberFormat('en-NZ', { style: 'currency', currency }).format(total)).join(' and ');
  }

  function words(held) {
    const parts = [];
    if (held.count) {
      parts.push(`${held.count} Xero ${held.count === 1 ? 'sale' : 'sales'} (${money(held.amounts)}) may already be in Biz-E, `
        + `so ${held.count === 1 ? 'it isn’t' : 'they aren’t'} counted yet.`);
    }
    if (held.counted_twice) {
      parts.push(`${held.counted_twice} ${held.counted_twice === 1 ? 'sale' : 'sales'} may be counted twice.`);
    }
    if (held.credit_notes) {
      parts.push(`${held.credit_notes} Xero credit ${held.credit_notes === 1 ? 'note' : 'notes'} may already be in Biz-E, `
        + `so ${held.credit_notes === 1 ? 'it isn’t' : 'they aren’t'} counted yet.`);
    }
    (held.changed || []).forEach(({ source, number, before, after, currency }) => {
      parts.push(`${number || 'An invoice'} in ${source === 'bize' ? 'Biz-E' : 'Xero'} went from ${money([{ currency, total: before }])} `
        + `to ${money([{ currency, total: after }])} after it was matched.`);
    });
    return parts.join(' ');
  }

  class HeldSales extends HTMLElement {
    connectedCallback() {
      this.refresh = () => this.load();
      window.addEventListener('xero-synced', this.refresh);
      // On a full page load this script runs before crm-api.js, which is lower down the page.
      if (window.CRMAPI) this.load(); else document.addEventListener('DOMContentLoaded', this.refresh, { once: true });
    }

    disconnectedCallback() { window.removeEventListener('xero-synced', this.refresh); }

    async load() {
      const customer = this.getAttribute('customer-id');
      let held;
      try {
        held = await CRMAPI.request(`/sale-overlaps/held${customer ? `?contact_id=${encodeURIComponent(customer)}` : ''}`);
      } catch (_) {
        this.show('Couldn’t check whether any Xero sales are left out of these totals.');
        return;
      }
      const text = words(held);
      if (text) this.show(text); else this.replaceChildren();
    }

    show(text) {
      const row = document.createElement('div');
      row.className = 'so-held';
      row.setAttribute('role', 'status');
      const message = document.createElement('span');
      message.textContent = text;
      const link = document.createElement('a');
      link.className = 'workspace-button';
      link.href = REVIEW;
      link.textContent = 'Review';
      row.append(message, link);
      this.replaceChildren(row);
    }
  }

  if (!customElements.get('crm-held-sales')) customElements.define('crm-held-sales', HeldSales);
})();
