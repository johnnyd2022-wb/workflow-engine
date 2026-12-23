/* Setting up a new Xero connection (SALES-NX-ONBOARD). Every step is read from the server, so leaving the page
   loses nothing and it opens where things stand. */
function crmXeroSetup() {
  const CHECK_EVERY = 4000;
  let timer = null;
  let gone = false;
  const count = (n, one, many) => `${n.toLocaleString('en-NZ')} ${n === 1 ? one : many}`;
  const money = (amounts) => amounts.map(({ currency, total }) =>
    new Intl.NumberFormat('en-NZ', { style: 'currency', currency }).format(total)).join(' and ');

  return {
    state: null,
    loading: true,
    saving: false,
    error: '',

    init() { return this.load(); },
    destroy() { gone = true; clearTimeout(timer); },

    async load() {
      clearTimeout(timer);
      this.loading = true;
      try {
        this.state = await CRMAPI.request('/xero/setup');
        this.error = '';
      } catch (e) {
        this.error = e.message || 'Setup could not load.';
      } finally {
        this.loading = false;
      }
      if (!gone && this.state?.import?.state === 'running') timer = setTimeout(() => this.load(), CHECK_EVERY);
    },

    async change(work, problem) {
      if (this.saving) return;
      this.saving = true;
      try {
        await work();
        await this.load();
      } catch (e) {
        this.error = e.message || problem;
      } finally {
        this.saving = false;
      }
    },
    startImport() { return this.change(() => CRMAPI.request('/xero/sync', { method: 'POST' }), 'The import could not start. Try again.'); },
    choose(where) { return this.change(() => CRMAPI.setInvoiceDestination(where), 'Your choice was not saved. Try again.'); },
    finish() { return this.change(() => CRMAPI.request('/xero/setup/finish', { method: 'POST' }), 'Setup could not be finished. Try again.'); },

    get connected() { return this.state?.connected === true; },
    get disconnected() { return this.state?.connected === false; },
    get needsReconnect() { return this.connected && this.state.reconnect_required; },
    get ready() { return this.connected && !this.state.reconnect_required; },
    get firstLoad() { return this.loading && !this.state; },
    get finished() { return this.connected && this.state.finished; },
    get heading() { return this.finished ? 'Xero is set up' : 'Set up Xero'; },
    get intro() {
      const name = this.state?.organisation || 'Your Xero organisation';
      return this.finished ? `${name} is connected.` : `${name} is connected. You can leave this page and come back to it.`;
    },

    get imported() { return this.state?.import?.state === 'done'; },
    get canStart() { return ['failed', 'waiting'].includes(this.state?.import?.state); },
    get startWords() { return this.state?.import?.state === 'failed' ? 'Try again' : 'Start'; },
    get importWords() {
      const from = this.state?.import;
      if (!from) return '';
      const sofar = `${count(from.customers, 'customer', 'customers')} and ${count(from.sales, 'sale', 'sales')}`;
      if (from.state === 'done') return `${sofar} came in. New ones arrive by themselves.`;
      if (from.state === 'running') return from.customers || from.sales ? `Coming in now: ${sofar} so far.` : 'Coming in now. This can take a few minutes.';
      if (from.state === 'waiting') return 'The import hasn’t started yet.';
      return from.message || 'The import didn’t finish.';
    },

    get customerCount() { return this.state?.review?.customers.count || 0; },
    get customers() { return this.state?.review?.customers.items || []; },
    get customersHidden() { return this.customerCount - this.customers.length; },
    get moreCustomers() { return `And ${count(this.customersHidden, 'more', 'more')}. They show here as you go.`; },
    get customerWords() {
      return this.customerCount === 1
        ? 'This one may already be in Xero. Link them and they share one history.'
        : `${count(this.customerCount, 'customer', 'customers')} may already be in Xero. Link them and each keeps one history.`;
    },

    get sales() { return this.state?.review?.sales; },
    get hasSales() { return Boolean(this.sales && (this.sales.count || this.sales.counted_twice || this.sales.credit_notes)); },
    get saleWords() {
      const { count: held, amounts, counted_twice: twice, credit_notes: credits } = this.sales || {};
      const parts = [];
      if (held) parts.push(`${count(held, 'Xero sale', 'Xero sales')} (${money(amounts)}) may already be in biz-e. ${held === 1 ? 'It isn’t' : 'They aren’t'} counted until someone decides.`);
      if (credits) parts.push(`${count(credits, 'Xero credit note', 'Xero credit notes')} may already be in biz-e too.`);
      if (twice) parts.push(`${count(twice, 'sale', 'sales')} may be counted twice.`);
      return parts.join(' ');
    },

    get products() { return this.state?.review?.products; },
    get hasProducts() { return Boolean(this.products && (this.products.suggestions || this.products.sale_lines)); },
    get productWords() {
      const { suggestions, sale_lines: lines, more } = this.products || {};
      const parts = [];
      if (lines) parts.push(`${more ? 'At least ' : ''}${count(lines, 'sale line doesn’t', 'sale lines don’t')} match a product yet, so ${lines === 1 ? 'it takes' : 'they take'} no stock.`);
      if (suggestions) parts.push(`biz-e can suggest a product for ${count(suggestions, 'item code', 'item codes')}.`);
      return parts.join(' ');
    },
    get nothingToReview() { return Boolean(this.state?.review) && !this.customerCount && !this.hasSales && !this.hasProducts; },

    get answered() { return this.state?.destination?.answered === true; },
    chosen(where) { return this.answered && this.state.destination.issue_invoices_in === where ? 'true' : 'false'; },
    get destinationWords() {
      return 'Invoices you’ve already made stay where they are. You can change this in Sales settings.';
    },

    get cannotFinish() { return this.saving || !this.state?.can_finish; },
    get footWords() {
      if (this.finished) return '';
      if (!this.imported) return 'You can finish once your customers and sales are in.';
      if (!this.answered) return 'Choose where new invoices go, then finish.';
      return this.nothingToReview ? '' : 'Anything left to review stays here in Sales until you get to it.';
    },
  };
}
