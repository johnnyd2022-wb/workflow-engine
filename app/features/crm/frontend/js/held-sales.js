/* <crm-held-sales customer-id>: says how many Xero sales the totals on this page leave out, and how much,
   because biz-e may already have them (SALES-NX-OVERLAP). Empty when there are none. */
(function () {
  const REVIEW = '/crm/same-sales';

  function money(amounts) {
    return amounts.map(({ currency, total }) =>
      new Intl.NumberFormat('en-NZ', { style: 'currency', currency }).format(total)).join(' and ');
  }

  function words(held) {
    const parts = [];
    if (held.count) {
      parts.push(`${held.count} Xero ${held.count === 1 ? 'sale' : 'sales'} (${money(held.amounts)}) may already be in biz-e, `
        + `so ${held.count === 1 ? 'it isn’t' : 'they aren’t'} counted yet.`);
    }
    if (held.stock_to_put_back) {
      parts.push(`${held.stock_to_put_back} held ${held.stock_to_put_back === 1 ? 'Xero sale still has stock taken for it.' : 'Xero sales still have stock taken for them.'} `
        + 'The next Xero sync puts it back, or re-run matching now.');
    }
    if (held.counted_twice) {
      parts.push(`${held.counted_twice} ${held.counted_twice === 1 ? 'sale' : 'sales'} may be counted twice.`);
    }
    if (held.credit_notes) {
      parts.push(`${held.credit_notes} Xero credit ${held.credit_notes === 1 ? 'note' : 'notes'} may already be in biz-e, `
        + `so ${held.credit_notes === 1 ? 'it isn’t' : 'they aren’t'} counted yet.`);
    }
    (held.changed || []).forEach(({ source, number, before, after, currency }) => {
      parts.push(`${number || 'An invoice'} in ${source === 'bize' ? 'biz-e' : 'Xero'} went from ${money([{ currency, total: before }])} `
        + `to ${money([{ currency, total: after }])} after it was matched.`);
    });
    return parts.join(' ');
  }

  // Sales dated before the day a new Xero organisation starts counting (SALES-NX-CONNECT).
  function earlierWords(rows) {
    return rows.map(({ organisation, from, count, currency, total }) => {
      const day = from ? new Date(`${from}T00:00:00`).toLocaleDateString('en-NZ', { day: 'numeric', month: 'long', year: 'numeric' }) : '';
      return `${count} ${count === 1 ? 'sale' : 'sales'} (${money([{ currency, total }])}) from ${organisation || 'Xero'} `
        + `${count === 1 ? 'is' : 'are'} dated before ${day}, so ${count === 1 ? 'it isn’t' : 'they aren’t'} counted.`;
    }).join(' ');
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
        this.replaceChildren();
        this.show('Couldn’t check whether any Xero sales are left out of these totals.');
        return;
      }
      const text = words(held);
      const earlier = earlierWords(held.earlier || []);
      this.replaceChildren();
      if (text) this.show(text);
      if (earlier) this.show(earlier, '/core/integrations', 'Change the date');
    }

    show(text, href = REVIEW, label = 'Review') {
      const row = document.createElement('div');
      row.className = 'so-held';
      row.setAttribute('role', 'status');
      const message = document.createElement('span');
      message.textContent = text;
      const link = document.createElement('a');
      link.className = 'workspace-button';
      link.href = href;
      link.textContent = label;
      row.append(message, link);
      this.append(row);
    }
  }

  if (!customElements.get('crm-held-sales')) customElements.define('crm-held-sales', HeldSales);
})();
