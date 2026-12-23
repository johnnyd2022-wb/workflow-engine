/* The Invoices page: every sales invoice, from biz-e and Xero. The invoice itself opens in js/invoice-sheet.js. */
function crmInvoices() {
  let turn = 0;
  let timer = null;
  return {
    invoices: [],
    total: 0,
    page: 1,
    pageSize: 50,
    loading: true,
    error: '',
    search: '',
    status: '',
    source: '',

    async init() {
      const params = new URLSearchParams(window.location.search);
      if (['draft', 'awaiting', 'overdue', 'paid', 'void'].includes(params.get('status'))) this.status = params.get('status');
      await this.load();
      if (params.get('invoice')) this.open(params.get('invoice'));
      else if (params.get('new') === '1') this.newInvoice();
    },

    async load() {
      const mine = (turn += 1);
      this.loading = true;
      this.error = '';
      try {
        const params = { page: this.page, page_size: this.pageSize };
        if (this.status) params.status = this.status;
        if (this.source) params.source = this.source;
        if (this.search.trim()) params.q = this.search.trim();
        const data = await CRMAPI.searchInvoices(params);
        if (mine !== turn) return;
        this.invoices = data.invoices || [];
        this.total = data.total || 0;
        // The last invoice on the last page went: show the page before it.
        if (!this.invoices.length && this.page > 1) { this.page -= 1; await this.load(); }
      } catch (e) {
        if (mine === turn) this.error = e.message || 'Invoices could not load.';
      } finally {
        if (mine === turn) this.loading = false;
      }
    },

    onSearch() {
      clearTimeout(timer);
      timer = setTimeout(() => this.filter(), 300);
    },
    filter() { this.page = 1; return this.load(); },
    setStatus(status) { this.status = status; return this.filter(); },
    clearFilters() {
      clearTimeout(timer);
      Object.assign(this, { search: '', status: '', source: '' });
      return this.filter();
    },

    get filtered() { return Boolean(this.search.trim() || this.status || this.source); },
    get firstLoad() { return this.loading && !this.invoices.length; },
    get isEmpty() { return !this.loading && !this.error && !this.invoices.length; },
    get pages() { return Math.max(1, Math.ceil(this.total / this.pageSize)); },
    get countWords() { return `${this.total} invoice${this.total === 1 ? '' : 's'}`; },
    get rangeWords() {
      const from = (this.page - 1) * this.pageSize + 1;
      return `${from}–${Math.min(this.total, from + this.invoices.length - 1)} of ${this.total}`;
    },
    turnPage(by) {
      this.page = Math.min(this.pages, Math.max(1, this.page + by));
      return this.load();
    },

    number(inv) { return inv.invoice_number || 'Draft'; },
    statusWords(inv) { return invoiceStatusWords(inv, invoiceToday()); },
    statusClass(inv) { return invoiceStatusClass(inv, invoiceToday()); },
    notCounted(inv) { return notCountedWords(inv); },
    money(value, code) { return invoiceMoney(value, code); },
    date(value) { return invoiceDate(value); },
    rowLabel(inv) { return `Open ${inv.invoice_number || 'draft'} for ${inv.contact_name || 'no customer'}${inv.overlap ? `. ${notCountedWords(inv)}` : ''}`; },

    open(id) { window.dispatchEvent(new CustomEvent('crm-invoice-open', { detail: { id } })); },
    newInvoice() { window.dispatchEvent(new CustomEvent('crm-invoice-new', { detail: { customer: null } })); },
  };
}
