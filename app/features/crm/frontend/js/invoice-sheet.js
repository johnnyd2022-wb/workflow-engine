/* The biz-e invoice sheet (SALES-NX-INVOICE-UI): see an invoice, write one, approve it, mark it paid,
   void or delete it. One component, on the Invoices page and on a customer's page. A page opens it with
   a window event:

     crm-invoice-new      detail {customer: {id, name} | null, lines: [], invoice_date, due_date, reference}
     crm-invoice-open     detail {id}

   and hears back:

     crm-invoice-changed  something was saved, so lists reload
     crm-invoice-in-xero  detail {customer, typed}: the invoice is issued in Xero, so the customer page's own
                          Xero form takes over with what was typed (another page goes to the customer first)
*/

// `var`, not `const`: an in-app visit runs this file again in the same window, where `const` throws.
var INVOICE_GST_RATE = 0.15;

// Half up to the cent, as the server rounds each line. toFixed(6) first drops binary noise (1.005 * 100).
function invoiceCents(value) {
  return Math.round(Number((Number(value || 0) * 100).toFixed(6))) / 100;
}

// Download a PDF, or throw the reason it couldn't be made. The credit note sheet uses this too.
async function saveInvoicePdf(address, name) {
  const res = await fetch(address, { credentials: 'same-origin' });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.message || body.error || 'The PDF could not be made. Try again.');
  }
  const url = URL.createObjectURL(await res.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = `${name}.pdf`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

function invoiceStatusWords(inv, today) {
  const status = String(inv?.status || 'DRAFT').toUpperCase();
  if (status === 'AUTHORISED') {
    return inv.due_date && inv.due_date < today && Number(inv.amount_due) > 0 ? 'Overdue' : 'Awaiting payment';
  }
  return { DRAFT: 'Draft', SUBMITTED: 'Waiting for approval', PAID: 'Paid', VOIDED: 'Void', DELETED: 'Deleted' }[status] || status;
}

function invoiceStatusClass(inv, today) {
  return {
    Draft: 'crm-badge--draft', Overdue: 'crm-badge--high', 'Awaiting payment': 'crm-badge--authorised',
    Paid: 'crm-badge--paid', Void: 'crm-badge--archived', Deleted: 'crm-badge--archived',
  }[invoiceStatusWords(inv, today)] || 'crm-badge--draft';
}

function creditStatusWords(credit) {
  return { DRAFT: 'Draft', AUTHORISED: 'Approved', PAID: 'Approved', VOIDED: 'Void' }[credit?.status] || credit?.status || '';
}

function creditStatusClass(credit) {
  return { DRAFT: 'crm-badge--draft', AUTHORISED: 'crm-badge--paid', PAID: 'crm-badge--paid' }[credit?.status] || 'crm-badge--archived';
}

function invoiceToday() { return window.localIsoDate(); }

function invoiceIsoDate(d) { return window.localIsoDate(d); }

function invoiceMoney(value, code) {
  if (value == null || value === '') return '—';
  return new Intl.NumberFormat('en-NZ', { style: 'currency', currency: code || 'NZD', minimumFractionDigits: 2 }).format(value);
}

function invoiceDate(value) {
  if (!value) return '—';
  const d = new Date(`${String(value).slice(0, 10)}T00:00:00`);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' });
}

function newInvoiceLine(values = {}) {
  return {
    key: crypto.randomUUID(), id: null, item_id: '', product_mapping_id: null,
    no_product: false,     // the saved line has an item and takes no stock: say so, or the item's product is filled in
    description: '', quantity: '1', unit_amount: '', gst: true, last_price: null, last_date: '',
    ...values,
  };
}

// What was typed, handed to the customer's page when the invoice carries on there. Read once.
var INVOICE_CARRY_KEY = 'crm-invoice-carry';

function keepInvoiceForCustomerPage(typed) {
  try { window.sessionStorage.setItem(INVOICE_CARRY_KEY, JSON.stringify(typed)); return true; } catch (_) { return false; }
}

function takeInvoiceForCustomerPage(customerId) {
  try {
    const typed = JSON.parse(window.sessionStorage.getItem(INVOICE_CARRY_KEY) || 'null');
    window.sessionStorage.removeItem(INVOICE_CARRY_KEY);
    return typed?.customer_id === customerId ? typed : null;
  } catch (_) { return null; }
}

function blankInvoiceForm() {
  return { customer: null, invoice_date: invoiceToday(), due_date: '', reference: '', lines: [newInvoiceLine()] };
}

// "Gin is turned off", or "Gin, Rum and Vodka are turned off". Two products can share a name.
function invoiceProductsOff(products) {
  const names = [...new Set((products || []).map((p) => p.name))];
  if (!names.length) return '';
  const listed = names.length > 1 ? `${names.slice(0, -1).join(', ')} and ${names.at(-1)}` : names[0];
  return `${listed} ${names.length > 1 ? 'are' : 'is'} turned off`;
}

// What an approval or edit did with the stock, only where a person has something left to do.
// productsOff: the turned-off products among the lines it matched.
function invoiceStockNote(summary, productsOff = []) {
  const s = { ...summary };
  const lines = (n) => `${n} line${n === 1 ? '' : 's'}`;
  const parts = [];
  const off = Math.min(s.unmapped || 0, productsOff.reduce((n, p) => n + p.lines, 0));
  if (off) {
    parts.push(`${lines(off)} took no stock, because ${invoiceProductsOff(productsOff)}`);
    s.unmapped -= off;
  }
  if (s.unmapped) parts.push(`${lines(s.unmapped)} took no stock, because ${s.unmapped === 1 ? "it isn't" : "they aren't"} matched to a product`);
  if (s.needs_product) parts.push(`${lines(s.needs_product)} need a product chosen`);
  if (s.insufficient_stock) parts.push(`${lines(s.insufficient_stock)} ${s.insufficient_stock === 1 ? 'is' : 'are'} waiting for stock`);
  if (s.site_to_choose) parts.push(`${lines(s.site_to_choose)} ${s.site_to_choose === 1 ? 'is' : 'are'} waiting for you to choose a site`);
  if (s.awaiting_assignment) parts.push(`${lines(s.awaiting_assignment)} ${s.awaiting_assignment === 1 ? 'is' : 'are'} waiting for you to choose a batch`);
  if (s.credited_unanswered) parts.push(`${lines(s.credited_unanswered)} ${s.credited_unanswered === 1 ? 'was' : 'were'} credited, so Batch matching asks whether the goods went out`);
  if (s.deferred || s.returned_needs_review || s.fractional_quantity || s.invalid_quantity || s.size_unknown) parts.push('some stock needs checking');
  if (s.left_for_sync) {
    parts.push(`stock for ${s.left_for_sync === 1 ? 'a Xero sale' : `${s.left_for_sync} Xero sales`} that may be the same as this one hasn't moved yet, `
      + 'because someone was changing it. The next Xero sync does it, or re-run matching now');
  }
  return parts.length ? `${parts.join('; ')}.`.replace(/^./, (c) => c.toUpperCase()) : '';
}

// The parts of an invoice an edit is saved in, and what to call them.
var INVOICE_PARTS = { contact_id: 'customer', invoice_date: 'invoice date', due_date: 'due date', reference: 'reference', line_items: 'lines' };

// The parts that differ between two payloads.
function invoicePartsChanged(before, after, names = INVOICE_PARTS) {
  return Object.keys(names).filter((part) => JSON.stringify(before[part]) !== JSON.stringify(after[part]));
}

function invoicePartWords(parts, names = INVOICE_PARTS) {
  const words = parts.map((part) => names[part]);
  return words.length > 1 ? `${words.slice(0, -1).join(', ')} and ${words.at(-1)}` : words[0];
}

function crmInvoiceSheet() {
  // Kept out of the Alpine data: nothing on the page shows them.
  let requestKey = '';     // one per opened form or confirmation, the same on every retry of it
  let openedAs = '';       // the form as it was opened, to know if anything was typed
  let editing = null;      // the saved invoice as the edit form showed it: an edit sends only what differs
  let root = null;         // $root is lost once the button that was clicked leaves the page
  let openedFrom = null;   // what had the cursor before the sheet, to put it back
  let badField = null;     // the line field problem() refused, to put the cursor there
  let searchTurn = 0;
  let openTurn = 0;
  let searchTimer = null;
  return {
    mode: '',              // '', 'view' or 'edit'
    loading: false,
    loadError: '',
    error: '',
    notice: '',
    stockNote: '',
    saving: false,
    invoice: null,         // the invoice being seen or edited; null for a new one
    credits: [],           // credit notes against it
    creditsError: '',
    confirming: '',        // '', 'approve', 'mark-paid', 'void' or 'delete'
    paidOn: '',
    shipFrom: {},          // the site each line in the draft's sites_to_choose ships from
    destination: {},
    where: '',             // where a new invoice goes: 'bize', 'xero', or '' until it's chosen
    linkMessage: '',
    settings: {},
    items: [],
    form: blankInvoiceForm(),
    dueTyped: false,
    customerQuery: '',
    customerResults: [],
    customerSearching: false,
    customerSearched: false,
    customerError: '',
    newCustomer: { open: false, name: '', email: '', saving: false },
    pageCustomerId: '',
    pageHasXero: false,    // the server put the Xero choices and form on this page
    canRecord: false,
    canApprove: false,
    canManage: false,
    retry: null,

    init() {
      root = this.$root;
      const d = root.dataset;
      this.canRecord = d.canRecord === 'true';
      this.canApprove = d.canApprove === 'true';
      this.canManage = d.canManage === 'true';
      this.pageCustomerId = d.customerId || '';
      this.pageHasXero = d.xeroConnected === 'true';
    },

    // ── opening and closing ──────────────────────────────────────
    async openNew(detail) {
      if (!this.canRecord) return;
      const customer = detail?.customer || null;
      const lines = (detail?.lines || []).map((line) => newInvoiceLine(line));
      const turn = this.reset('edit');
      this.retry = () => this.openNew(detail);
      this.form = { ...blankInvoiceForm(), customer };
      if (lines.length) this.form.lines = lines;
      for (const field of ['invoice_date', 'due_date', 'reference']) if (detail?.[field]) this.form[field] = detail[field];
      this.dueTyped = Boolean(detail?.due_date);
      try {
        await this.loadFormData(customer?.id);
        if (turn !== openTurn) return;
        const issued = this.destination.issue_invoices_in;
        this.where = issued === 'ask' ? '' : issued;
        if (issued === 'xero' && customer && !this.pageIsStale) {
          await this.continueInXero();
          return;
        }
      } catch (e) {
        if (turn === openTurn) this.loadError = e.message || 'The invoice form could not load.';
      } finally {
        if (turn === openTurn) this.loading = false;
      }
      if (turn !== openTurn) return;
      openedAs = this.snapshot();
      if (customer) await this.suggestDueDate();
      // Lines carried in from another form aren't saved anywhere, so closing asks first.
      openedAs = lines.length ? 'carried' : this.snapshot();
    },

    async openInvoice(detail) {
      const id = detail?.id;
      if (!id) return;
      const turn = this.reset('view');
      this.retry = () => this.openInvoice(detail);
      try {
        const data = await CRMAPI.getInvoice(id);
        if (turn !== openTurn) return;
        this.invoice = data.invoice;
        if (this.isBize && (this.canRecord || this.canApprove)) {
          const settings = await CRMAPI.getInvoiceSettings();
          if (turn === openTurn) this.settings = settings.settings || {};
        }
        await this.loadCredits();
      } catch (e) {
        if (turn === openTurn) this.loadError = e.message || 'This invoice could not load.';
      } finally {
        if (turn === openTurn) this.loading = false;
      }
    },

    reset(mode) {
      openTurn += 1;
      if (!this.isOpen) openedFrom = document.activeElement;
      this.$nextTick(() => root.querySelector('[role="dialog"]')?.focus({ preventScroll: true }));
      requestKey = crypto.randomUUID();
      openedAs = '';
      Object.assign(this, {
        mode, loading: true, loadError: '', error: '', notice: '', stockNote: '', saving: false, invoice: null,
        credits: [], creditsError: '', confirming: '', destination: {}, where: '', linkMessage: '', dueTyped: false,
      });
      this.resetCustomerSearch();
      return openTurn;
    },

    async loadFormData(customerId) {
      const [destination, settings, items] = await Promise.all([
        CRMAPI.getInvoiceDestination(customerId), CRMAPI.getInvoiceSettings(), CRMAPI.getInvoiceItems(),
      ]);
      this.destination = destination.destination || {};
      this.settings = settings.settings || {};
      this.items = items.items || [];
    },

    snapshot() {
      return JSON.stringify([this.form.customer?.id, this.form.invoice_date, this.form.due_date, this.form.reference,
        this.form.lines.map((l) => [l.item_id, l.description, l.quantity, l.unit_amount, l.gst])]);
    },

    get isOpen() { return this.mode !== ''; },
    get isDirty() { return this.mode === 'edit' && openedAs !== '' && this.snapshot() !== openedAs; },

    close() {
      if (this.saving) return;
      if (this.isDirty && !window.confirm('Close without saving? What you typed will be lost.')) return;
      openTurn += 1;
      this.mode = '';
      this.confirming = '';
      if (openedFrom?.isConnected) openedFrom.focus({ preventScroll: true });
    },

    // Another sheet can be open on top of this one (a credit note, linking a customer to Xero): Escape is that one's.
    onEscape() {
      const onTop = [...document.querySelectorAll('[role="dialog"][aria-modal="true"]')].some((d) => !root.contains(d) && d.getClientRects().length > 0);
      if (!this.isOpen || onTop) return;
      if (this.confirming) { if (!this.saving) this.confirming = ''; return; }
      this.close();
    },

    // Leaving the form: back to the invoice it came from, or out.
    cancelEdit() {
      if (this.saving) return;
      if (!this.invoice) { this.close(); return; }
      if (this.isDirty && !window.confirm('Leave without saving? Your changes will be lost.')) return;
      this.error = '';
      this.mode = 'view';
    },

    get title() {
      if (this.mode === 'view') return this.invoice ? this.invoiceName(this.invoice) : 'Invoice';
      if (!this.invoice) return 'New invoice';
      return this.invoice.invoice_number ? `Edit ${this.invoice.invoice_number}` : 'Edit draft';
    },

    invoiceName(inv) { return inv?.invoice_number ? `Invoice ${inv.invoice_number}` : 'Draft invoice'; },
    statusWords(inv) { return invoiceStatusWords(inv, invoiceToday()); },
    statusClass(inv) { return invoiceStatusClass(inv, invoiceToday()); },
    money(value, code) { return invoiceMoney(value, code); },
    date(value) { return invoiceDate(value); },
    quantity(value) { return Number(value || 0).toLocaleString('en-NZ', { maximumFractionDigits: 4 }); },

    // ── what this person can do with this invoice ────────────────
    get isBize() { return this.invoice?.source === 'bize'; },
    get isDraft() { return this.isBize && this.invoice.status === 'DRAFT'; },
    get isApproved() { return this.isBize && this.invoice.status === 'AUTHORISED'; },
    get canEdit() { return (this.isDraft && this.canRecord) || (this.isApproved && this.canRecord && this.canApprove); },
    get canApproveThis() { return this.isDraft && this.canApprove; },
    get canMarkPaid() { return this.isApproved && this.canRecord; },
    get canVoid() { return this.isApproved && this.canApprove; },
    get canDelete() { return this.isDraft && this.canRecord; },
    get waitingForApprover() { return this.isDraft && !this.canApprove; },
    get readyToApprove() { return this.settings.ready_to_approve === true; },
    get printUrl() { return this.invoice ? `/crm/invoices/${encodeURIComponent(this.invoice.id)}/print` : '#'; },
    get showsGst() { return Number(this.invoice?.total_tax) > 0 || !this.isBize; },
    lineTax(line) { return Number(line.tax_amount) > 0 ? ' + GST' : ' · No GST'; },
    lineSummary(line) {
      return `${this.quantity(line.quantity)} × ${this.money(line.unit_amount, this.invoice?.currency_code)}${line.item_code ? ' · ' + line.item_code : ''}${this.lineTax(line)}`;
    },

    // ── credit notes ─────────────────────────────────────────────
    get canCredit() { return this.isBize && ['AUTHORISED', 'PAID'].includes(this.invoice.status) && this.canRecord; },
    creditWords(credit) { return creditStatusWords(credit); },
    creditClass(credit) { return creditStatusClass(credit); },

    async loadCredits() {
      const turn = openTurn;
      if (!this.isBize || this.invoice.status === 'DRAFT') return;
      this.creditsError = '';
      try {
        const data = await CRMAPI.getInvoiceCreditNotes(this.invoice.id);
        if (turn === openTurn) this.credits = data.credit_notes || [];
      } catch (_) {
        if (turn === openTurn) this.creditsError = 'Credit notes could not load.';
      }
    },

    openCredit(credit) {
      window.dispatchEvent(new CustomEvent('crm-credit-open', {
        detail: { invoice: this.invoice, credits: this.credits, settings: this.settings, credit },
      }));
    },

    // A credit note was saved, approved, voided or deleted: what is owed here follows.
    async afterCredit(detail) {
      if (!this.invoice || detail?.invoice_id !== this.invoice.id) return;
      const turn = openTurn;
      this.notice = '';
      this.changed();
      try {
        const data = await CRMAPI.getInvoice(this.invoice.id);
        if (turn !== openTurn) return;
        this.invoice = data.invoice;
        await this.loadCredits();
        window.dispatchEvent(new CustomEvent('crm-invoice-reloaded', { detail: { invoice: this.invoice, credits: this.credits } }));
      } catch (e) {
        if (turn === openTurn) this.error = e.message || 'The invoice could not reload.';
      }
    },

    // ── confirmations ────────────────────────────────────────────
    async ask(action) {
      if (this.saving) return;
      this.error = '';
      this.notice = '';
      this.stockNote = '';
      requestKey = crypto.randomUUID();
      this.paidOn = invoiceToday();
      if (action !== 'delete') {
        const before = this.invoice;
        this.saving = true;
        try {
          if (!(await this.reload())) return;
        } catch (e) {
          this.error = e.message || 'This invoice could not be checked. Try again.';
          return;
        } finally {
          this.saving = false;
        }
        // Changed by someone else since it was opened: show it as it is now before asking anything.
        if (this.invoice.updated_at !== before.updated_at || this.invoice.status !== before.status) {
          this.error = 'This invoice changed since you opened it. Check it, then try again.';
          this.changed();
          return;
        }
      }
      this.shipFrom = Object.fromEntries((this.invoice.sites_to_choose || [])
        .filter((line) => line.suggested_site_id).map((line) => [line.line_key, line.suggested_site_id]));
      this.confirming = action;
    },

    // The invoice and settings as they are now. False when the sheet moved on to something else meanwhile.
    async reload() {
      const turn = openTurn;
      const [data, settings] = await Promise.all([CRMAPI.getInvoice(this.invoice.id), CRMAPI.getInvoiceSettings()]);
      if (turn !== openTurn) return false;
      this.invoice = data.invoice;
      this.settings = settings.settings || {};
      return true;
    },

    // What the approve question is built from. The server refuses if any of it has changed.
    get shown() {
      return {
        updated_at: this.invoice.updated_at,
        gst_registered: this.settings.gst_registered === true,
        products_off: (this.invoice.products_off || []).map((p) => p.product_mapping_id),
      };
    },

    // Said before approving: these lines sell, but nothing comes off the shelf for them.
    get offWarning() {
      const products = this.invoice?.products_off || [];
      if (this.confirming !== 'approve' || !products.length) return '';
      const one = new Set(products.map((p) => p.name)).size === 1;
      return `${invoiceProductsOff(products)}, so approving takes no stock for ${one ? 'it' : 'them'}. To take the stock, turn ${one ? 'it' : 'them'} on before you approve.`;
    },

    // Lines whose stock is at more than one site: approving asks which each ships from.
    get siteQuestions() { return this.confirming === 'approve' ? this.invoice?.sites_to_choose || [] : []; },
    siteLabel(site) { return `${site.name} (${site.enough ? '' : 'only '}${site.available} in stock)`; },

    splitNote(line) {
      const held = line.sites.map((site) => `${site.available} at ${site.name}`).join(', ');
      return `${held}. No one site has enough, so approve it, then choose its batches in Batch matching.`;
    },

    // Approving takes GST off a draft written while the business was registered, if it no longer is.
    get losesGst() { return this.settings.gst_registered === false && Number(this.invoice?.total_tax) > 0; },
    get approvedTotal() { return this.losesGst ? this.invoice.sub_total : this.invoice?.total; },

    get confirmTitle() {
      return {
        approve: 'Approve this invoice?', 'mark-paid': 'Has this been paid in full?',
        void: `Void ${this.invoice?.invoice_number || 'this invoice'}?`, delete: 'Delete this draft?',
      }[this.confirming] || '';
    },

    get confirmText() {
      const inv = this.invoice;
      return {
        approve: `It becomes ${this.settings.next_invoice_number || 'the next number'} for ${this.money(this.approvedTotal, inv?.currency_code)}.${this.losesGst ? ` The ${this.money(inv?.total_tax, inv?.currency_code)} GST comes off, because you aren’t GST registered.` : ''} Stock comes off for products that are matched to your batches.`,
        'mark-paid': `Mark ${this.money(inv?.amount_due, inv?.currency_code)} from ${inv?.contact_name || 'this customer'} as received. Once it is paid, the invoice can't be edited or voided.`,
        void: 'It stays in your records as void, nothing is owed on it, and its stock goes back to the batches it came from. This can’t be undone.',
        delete: 'It has no number yet, so nothing is kept. This can’t be undone.',
      }[this.confirming] || '';
    },

    get confirmButton() {
      if (this.saving) return 'Working…';
      return { approve: 'Approve invoice', 'mark-paid': 'Mark as paid', void: 'Void invoice', delete: 'Delete draft' }[this.confirming] || '';
    },
    get confirmIsDanger() { return this.confirming === 'void' || this.confirming === 'delete'; },
    get confirmBlocked() { return this.saving || (this.confirming === 'approve' && !this.readyToApprove); },

    async confirmAction() {
      const action = this.confirming;
      if (!action || this.confirmBlocked) return;
      this.saving = true;
      this.error = '';
      try {
        if (action === 'delete') {
          await CRMAPI.deleteInvoice(this.invoice.id);
          this.saving = false;
          this.changed();
          this.confirming = '';
          this.mode = '';
          return;
        }
        const body = { approve: { shown: this.shown, ship_from: this.shipFrom }, 'mark-paid': { confirm: true, paid_on: this.paidOn || null } }[action] || {};
        const data = await CRMAPI.invoiceAction(this.invoice.id, action, body, requestKey);
        this.invoice = data.invoice;
        this.stockNote = invoiceStockNote(data.matching, action === 'approve' ? data.invoice.products_off : []);
        this.notice = {
          approve: `Approved as ${data.invoice.invoice_number}. Print or download it to send to your customer.`,
          'mark-paid': 'Marked as paid.', void: 'This invoice is void.',
        }[action];
        this.confirming = '';
        this.changed();
      } catch (e) {
        this.error = e.message || 'That did not work. Try again.';
        if (e.status === 409) {
          this.confirming = '';
          try { await this.reload(); } catch (_) { /* the reason is already on screen */ }
          this.changed();
        }
      } finally {
        this.saving = false;
      }
    },

    changed() { window.dispatchEvent(new CustomEvent('crm-invoice-changed')); },

    async viewInXero() {
      this.error = '';
      try {
        const data = await CRMAPI.getInvoiceViewUrl(this.invoice.id);
        if (!data?.view_url) throw new Error('Xero did not return a link to this invoice.');
        window.open(data.view_url, '_blank', 'noopener,noreferrer');
      } catch (e) {
        this.error = e.message || 'This invoice could not open in Xero.';
      }
    },

    async download() {
      this.error = '';
      try {
        await saveInvoicePdf(CRMAPI.invoicePdfUrl(this.invoice.id), this.invoice.invoice_number || 'draft-invoice');
      } catch (e) {
        this.error = e.message || 'The PDF could not be made. Try again.';
      }
    },

    // ── the form ─────────────────────────────────────────────────
    async startEdit() {
      if (this.saving) return; // the approve question is still being checked
      const inv = this.invoice;
      this.error = '';
      this.notice = '';
      this.stockNote = '';
      this.loading = true;
      const turn = openTurn;
      try {
        await this.loadFormData(inv.contact_id);
      } catch (e) {
        if (turn === openTurn) this.error = e.message || 'The invoice form could not load.';
        return;
      } finally {
        if (turn === openTurn) this.loading = false;
      }
      if (turn !== openTurn) return;
      requestKey = crypto.randomUUID();
      this.where = 'bize';
      this.dueTyped = true;
      this.resetCustomerSearch();
      this.form = this.formOf(inv);
      this.keepArchivedItems(inv);
      this.mode = 'edit';
      openedAs = this.snapshot();
      editing = this.payload();
    },

    formOf(inv) {
      return {
        customer: { id: inv.contact_id, name: inv.contact_name },
        invoice_date: inv.date || '', due_date: inv.due_date || '', reference: inv.reference || '',
        lines: (inv.line_items || []).map((l) => newInvoiceLine({
          id: l.id, item_id: l.invoice_item_id || '', product_mapping_id: l.product_mapping_id,
          no_product: Boolean(l.invoice_item_id && !l.product_mapping_id), description: l.description || '',
          quantity: String(l.quantity ?? ''), unit_amount: String(l.unit_amount ?? ''), gst: l.tax_type !== 'NONE',
        })),
      };
    },

    keepArchivedItems(inv) {
      // An item archived since is still on its line, so the picker keeps showing it there.
      (inv.line_items || []).forEach((l) => {
        if (l.invoice_item_id && !this.items.some((item) => item.id === l.invoice_item_id)) {
          this.items.push({ id: l.invoice_item_id, code: l.item_code || l.description, description: l.description, archived: true });
        }
      });
    },

    // Someone saved this invoice while it was being edited. The form takes on what they changed, keeps what was
    // changed here, and says both, so that saving again is a choice.
    async takeOnTheirChanges() {
      const [before, wasDraft, hadGst] = [editing, this.isDraft, this.gstRegistered];
      if (!(await this.reload())) return '';
      const mine = this.payload(); // read now: the form could still be typed in while the invoice loaded
      if (!this.canEdit) {
        this.mode = 'view';
        return `This invoice is now ${this.statusWords(this.invoice).toLowerCase()}, so your changes weren’t saved.`;
      }
      const typed = this.form;
      this.form = this.formOf(this.invoice);
      this.keepArchivedItems(this.invoice);
      openedAs = this.snapshot();
      editing = this.payload();
      const theirs = invoicePartsChanged(before, editing);
      const ours = invoicePartsChanged(before, mine);
      const both = ours.filter((part) => theirs.includes(part));
      if (ours.includes('contact_id')) this.form.customer = typed.customer;
      for (const part of ['invoice_date', 'due_date', 'reference']) if (ours.includes(part)) this.form[part] = typed[part];
      if (ours.includes('line_items')) {
        const saved = this.form.lines.map((line) => line.id);
        this.form.lines = typed.lines.map((line) => (saved.includes(line.id) ? line : { ...line, id: null }));
      }
      const gstMoved = wasDraft && this.isDraft && hadGst !== this.gstRegistered;
      const what = theirs.length || !gstMoved ? `Someone changed ${theirs.length ? `the ${invoicePartWords(theirs)}` : 'this invoice'}` : 'Your GST registration changed';
      const words = [`${what} while you had it open. Nothing was saved.`];
      if (gstMoved) words.push(`You ${this.gstRegistered ? 'are now' : 'are no longer'} GST registered, so this invoice comes to ${this.money(this.total, this.formCurrency)}.`);
      if (both.includes('line_items')) words.push(`Their lines come to ${this.money(this.invoice.total, this.invoice.currency_code)}.`);
      if (wasDraft && !this.isDraft) words.push('It has been approved too, so changing its lines moves stock.');
      words.push(both.length ? `Save again to use your ${invoicePartWords(both)}, or cancel to keep theirs.` : 'What you typed is still here. Check the invoice, then save again.');
      return words.join(' ');
    },

    get gstRegistered() {
      if (this.isApproved) {
        if (typeof this.invoice.issuer_gst_registered === 'boolean') return this.invoice.issuer_gst_registered;
        return Number(this.invoice.total_tax) > 0;
      }
      return this.settings.gst_registered !== false;
    },

    // Xero was connected after this page was made, so its Xero choices and form aren't here.
    get pageIsStale() {
      const issued = this.destination.issue_invoices_in;
      return this.mode === 'edit' && !this.invoice && !this.pageHasXero && Boolean(issued) && issued !== 'bize';
    },
    get staleMessage() {
      if (!this.pageIsStale) return '';
      const kept = this.filledLines().length ? ' What you typed comes with you.' : '';
      return `Xero has been connected since you opened this page. Reload it to choose where this invoice goes.${kept}`;
    },

    get isXero() { return !this.invoice && this.where === 'xero'; },
    get asksWhere() { return !this.invoice && this.destination.issue_invoices_in === 'ask'; },
    get showLines() { return this.where === 'bize'; },
    itemLabel(item) { return `${item.code} · ${item.description}`; },
    pickableItems(line) { return this.items.filter((item) => !item.archived || item.id === line.item_id); },

    addLine() {
      const line = newInvoiceLine();
      this.form.lines.push(line);
      this.$nextTick(() => {
        const row = root.querySelector(`[data-line="${line.key}"]`);
        if (!row) return;
        row.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        row.querySelector('select, input')?.focus({ preventScroll: true });
      });
    },

    removeLine(index) {
      this.form.lines.splice(index, 1);
      if (!this.form.lines.length) this.form.lines.push(newInvoiceLine());
    },

    async pickItem(line, itemId) {
      line.item_id = itemId;
      line.last_price = null;
      const item = this.items.find((it) => it.id === itemId);
      line.product_mapping_id = item ? item.product_mapping_id || null : null;
      line.no_product = false;
      if (!item) return;
      line.description = item.description;
      line.unit_amount = String(item.unit_price ?? '');
      line.gst = item.gst !== false;
      await this.findLastPrice(line);
    },

    // What this customer paid last time, offered beside the price rather than put in its place.
    async findLastPrice(line) {
      const customer = this.form.customer;
      const item = this.items.find((it) => it.id === line.item_id);
      line.last_price = null;
      if (!customer || !item) return;
      try {
        const data = await CRMAPI.getCustomerLineItemPricing(customer.id, { description: item.description, item_code: item.code });
        const last = data?.line_item_pricing;
        if (line.item_id !== item.id || this.form.customer?.id !== customer.id) return;
        if (last?.unit_amount == null) return;
        line.last_price = Number(last.unit_amount);
        line.last_date = last.source_invoice_date || '';
      } catch (_) { /* a suggestion only */ }
    },

    showLastPrice(line) { return line.last_price != null && Number(line.unit_amount) !== line.last_price; },
    useLastPrice(line) { line.unit_amount = String(line.last_price); },
    lastPriceWords(line) { return `Last charged ${this.money(line.last_price)}${line.last_date ? ' on ' + this.date(line.last_date) : ''}`; },

    lineAmount(line) { return invoiceCents(Number(line.quantity || 0) * Number(line.unit_amount || 0)); },
    get subtotal() { return invoiceCents(this.form.lines.reduce((sum, l) => sum + this.lineAmount(l), 0)); },
    get gstTotal() {
      if (!this.gstRegistered) return 0;
      return invoiceCents(this.form.lines.reduce((sum, l) => sum + (l.gst ? invoiceCents(this.lineAmount(l) * INVOICE_GST_RATE) : 0), 0));
    },
    get total() { return invoiceCents(this.subtotal + this.gstTotal); },
    get formCurrency() { return this.invoice?.currency_code || 'NZD'; },

    async suggestDueDate() {
      if (this.dueTyped || !this.form.invoice_date || !this.form.customer) return;
      const asked = this.form.invoice_date;
      const customerId = this.form.customer.id;
      let due = '';
      try {
        due = (await CRMAPI.getCustomerInvoiceDefaults(customerId, { invoice_date: asked }))?.due_date || '';
      } catch (_) { /* a suggestion only */ }
      if (!due && this.settings.default_due_days != null) {
        const d = new Date(`${asked}T00:00:00`);
        d.setDate(d.getDate() + Number(this.settings.default_due_days));
        due = invoiceIsoDate(d);
      }
      if (!this.dueTyped && this.form.invoice_date === asked && this.form.customer?.id === customerId) this.form.due_date = due;
    },

    // ── the customer ─────────────────────────────────────────────
    resetCustomerSearch() {
      clearTimeout(searchTimer);
      searchTurn += 1;
      Object.assign(this, { customerQuery: '', customerResults: [], customerSearching: false, customerSearched: false, customerError: '' });
      this.newCustomer = { open: false, name: '', email: '', saving: false };
    },

    onCustomerInput() {
      clearTimeout(searchTimer);
      searchTurn += 1;
      this.customerSearched = false;
      this.customerError = '';
      if (!this.customerQuery.trim()) { this.customerResults = []; this.customerSearching = false; return; }
      this.customerSearching = true;
      searchTimer = setTimeout(() => this.searchCustomers(), 250);
    },

    async searchCustomers() {
      const q = this.customerQuery.trim();
      const turn = (searchTurn += 1);
      if (!q) return;
      try {
        const data = await CRMAPI.getCustomers({ q, page_size: 8 });
        if (turn !== searchTurn) return;
        this.customerResults = (data.customers || []).filter((c) => c.contact_status !== 'ARCHIVED');
        this.customerSearched = true;
      } catch (e) {
        if (turn === searchTurn) this.customerError = e.message || 'Customers could not load. Try again.';
      } finally {
        if (turn === searchTurn) this.customerSearching = false;
      }
    },

    async chooseCustomer(customer) {
      this.form.customer = { id: customer.id, name: customer.name };
      this.linkMessage = '';
      this.error = '';
      this.resetCustomerSearch();
      await Promise.all([this.suggestDueDate(), ...this.form.lines.map((line) => this.findLastPrice(line))]);
    },

    changeCustomer() {
      this.form.customer = null;
      this.linkMessage = '';
      this.$nextTick(() => root.querySelector('[data-invoice-customer-search]')?.focus());
    },

    startNewCustomer() {
      this.newCustomer = { open: true, name: this.customerQuery.trim(), email: '', saving: false };
      this.customerError = '';
      this.$nextTick(() => root.querySelector('[data-invoice-new-customer-name]')?.focus());
    },

    async saveNewCustomer() {
      const name = this.newCustomer.name.trim();
      if (!name) { this.customerError = 'Enter the customer’s name.'; return; }
      if (this.newCustomer.saving) return;
      this.newCustomer.saving = true;
      this.customerError = '';
      try {
        const data = await CRMAPI.createCustomer({ name, email_address: this.newCustomer.email.trim() || null });
        await this.chooseCustomer(data.customer);
      } catch (e) {
        this.customerError = e.message || 'The customer could not be saved.';
      } finally {
        this.newCustomer.saving = false;
      }
    },

    // ── an invoice that goes to Xero ─────────────────────────────
    async continueInXero() {
      const customer = this.form.customer;
      this.error = '';
      this.linkMessage = '';
      if (!customer) { this.error = 'Choose a customer first.'; return; }
      this.saving = true;
      try {
        const state = (await CRMAPI.getInvoiceDestination(customer.id)).destination || {};
        this.destination = state;
        if (state.customer?.link_required) {
          // Customer identity (SALES-NX-IDENTITY) links them, then this carries on.
          if (window.crmCustomerLink?.open) {
            window.crmCustomerLink.open({ customerId: customer.id, customerName: customer.name, onDone: () => this.continueInXero() });
          } else {
            this.linkMessage = state.customer.message;
          }
          return;
        }
      } catch (e) {
        this.error = e.message || 'That did not work. Try again.';
        return;
      } finally {
        this.saving = false;
      }
      const reference = this.form.reference.trim();
      if (reference && !window.confirm(`Invoices made here for Xero have no reference, so “${reference}” won’t be carried over. Everything else will. Continue?`)) return;
      const typed = this.typed();
      if (this.pageCustomerId === customer.id) {
        this.mode = '';
        window.dispatchEvent(new CustomEvent('crm-invoice-in-xero', { detail: { customer, typed } }));
      } else {
        this.goToCustomer('xero');
      }
    },

    typed() {
      const f = this.form;
      return {
        customer_id: f.customer?.id, invoice_date: f.invoice_date, due_date: this.dueTyped ? f.due_date : '', reference: f.reference.trim(),
        lines: this.filledLines().map((l) => ({
          item_id: l.item_id, product_mapping_id: l.product_mapping_id, description: l.description.trim(),
          quantity: String(l.quantity), unit_amount: String(l.unit_amount), gst: this.gstRegistered && l.gst === true,
        })),
      };
    },

    // The customer's page picks the invoice up: 'xero' for its Xero form, '1' to ask where it goes.
    goToCustomer(how) {
      if (!keepInvoiceForCustomerPage(this.typed()) && this.filledLines().length) {
        this.error = 'What you typed can’t be carried over in this browser. Copy it before you go on.';
        return;
      }
      window.location.assign(`/crm/customers/${encodeURIComponent(this.form.customer.id)}?new_invoice=${how}`);
    },

    reloadPage() {
      if (this.form.customer) this.goToCustomer('1');
      else window.location.reload();
    },

    // ── saving ───────────────────────────────────────────────────
    problem() {
      badField = null;
      const f = this.form;
      if (!f.customer) return 'Choose a customer.';
      if (!f.invoice_date) return 'Enter the invoice date.';
      if (f.due_date && f.due_date < f.invoice_date) return 'The due date can’t be before the invoice date.';
      if (this.isApproved && !f.due_date) return 'An approved invoice needs a due date.';
      const lines = this.filledLines();
      if (!lines.length) return 'Add at least one line.';
      const wrong = (line, field) => { badField = { line: line.key, field }; };
      for (const line of lines) {
        const name = `Line ${f.lines.indexOf(line) + 1}`;
        if (!line.description.trim()) { wrong(line, 'desc'); return `${name} needs a description.`; }
        if (!(Number(line.quantity) > 0)) { wrong(line, 'quantity'); return `${name} needs a quantity above 0.`; }
        if (line.unit_amount === '' || !(Number(line.unit_amount) >= 0)) { wrong(line, 'price'); return `${name} needs a unit price.`; }
      }
      return '';
    },

    // A line nobody touched is left out, not refused.
    filledLines() {
      return this.form.lines.filter((l) => l.id || l.item_id || l.description.trim() || String(l.unit_amount).trim());
    },

    payload() {
      const f = this.form;
      return {
        contact_id: f.customer?.id || null,
        invoice_date: f.invoice_date,
        due_date: f.due_date || null,
        reference: f.reference.trim() || null,
        line_items: this.filledLines().map((l) => ({
          ...(l.id ? { id: l.id } : {}),
          invoice_item_id: l.item_id || null,
          product_mapping_id: l.product_mapping_id || null,
          ...(l.no_product ? { no_product: true } : {}),
          description: l.description.trim(),
          quantity: String(l.quantity),
          unit_amount: String(l.unit_amount),
          gst: l.gst === true,
        })),
      };
    },

    async save() {
      if (this.saving) return;
      this.error = this.problem();
      if (this.error) {
        if (badField) root.querySelector(`[data-line="${badField.line}"] [data-field="${badField.field}"]`)?.focus();
        return;
      }
      const { contact_id: customerId, ...written } = this.payload();
      let changes = null;
      if (this.invoice) {
        const parts = invoicePartsChanged(editing, this.payload());
        if (!parts.length) { this.mode = 'view'; return; }
        // The total on screen has no GST, and the saved lines still charge it: save the lines too, so it is what's saved.
        if (this.isDraft && !this.gstRegistered && Number(this.invoice.total_tax) > 0 && !parts.includes('line_items')) parts.push('line_items');
        changes = Object.fromEntries(parts.map((part) => [part, this.payload()[part]]));
        changes.seen = { updated_at: this.invoice.updated_at, ...(this.isDraft ? { gst_registered: this.gstRegistered } : {}) };
      }
      this.saving = true;
      try {
        const data = changes
          ? await CRMAPI.updateInvoice(this.invoice.id, changes, requestKey)
          : await CRMAPI.createCustomerInvoice(customerId, { ...written, destination: 'bize' }, requestKey);
        const edited = Boolean(this.invoice);
        this.invoice = data.invoice;
        this.stockNote = invoiceStockNote(data.matching);
        this.notice = edited ? 'Changes saved.' : 'Draft saved.';
        this.mode = 'view';
        this.changed();
      } catch (e) {
        this.error = e.message || 'The invoice could not be saved. Try again.';
        if (e.body?.code === 'changed_elsewhere') {
          try { this.error = (await this.takeOnTheirChanges()) || this.error; } catch (_) { /* the reason is already on screen */ }
          this.changed();
        }
        if (e.body?.code === 'invoice_destination_changed') {
          this.destination = e.body.destination || this.destination;
          this.where = this.destination.issue_invoices_in === 'xero' ? 'xero' : this.where;
        }
      } finally {
        this.saving = false;
      }
    },
  };
}

/* Xero was just connected: should new invoices go there? (founder decision, 2026-12-22). Shown until answered. */
function crmInvoiceDestinationPrompt() {
  return {
    show: false,
    saving: false,
    error: '',
    async init() {
      try {
        this.show = (await CRMAPI.getInvoiceDestination()).destination?.connect_prompt === true;
      } catch (_) { /* asked again on the next visit */ }
    },
    async choose(choice) {
      if (this.saving) return;
      this.saving = true;
      this.error = '';
      try {
        await CRMAPI.setInvoiceDestination(choice);
        this.show = false;
      } catch (e) {
        this.error = e.message || 'Your choice was not saved. Try again.';
      } finally {
        this.saving = false;
      }
    },
  };
}
