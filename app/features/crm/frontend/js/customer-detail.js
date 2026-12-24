/* Customer detail Alpine.js component */
// The address parts the edit form holds; lines 3 and 4 and "attention to" stay as Xero has them.
var ADDRESS_EDIT_PARTS = ['line1', 'line2', 'city', 'region', 'postal_code', 'country'];
function joinAddress(parts) { return ADDRESS_EDIT_PARTS.map((part) => (parts[part] || '').trim()).filter(Boolean).join(', '); }
// The edit form is in the page (hidden) from the start, so it needs every field it binds to before it opens.
function blankEditForm() {
  const blankAddress = () => Object.fromEntries(ADDRESS_EDIT_PARTS.map((part) => [part, '']));
  return { name: '', first_name: '', last_name: '', email_address: '', phone_number: '', addresses: { POBOX: blankAddress(), STREET: blankAddress() } };
}

// One line on the New invoice sheet. `key` keeps each line's inputs with it when another line is removed.
var invoiceLineSeq = 0;
function blankInvoiceLine() {
  invoiceLineSeq += 1;
  return {
    key: `line-${invoiceLineSeq}`,
    option_key: '',
    description: '',
    item_code: '',
    quantity: null,
    unit_amount: null,
    tax_type: '',
    account_code: '',
    source_invoice_date: '',
  };
}
// Whether Xero charges GST on a line with this tax type; null when the line has none to go on.
function invoiceLineTaxable(taxType) {
  const code = String(taxType || '').toUpperCase();
  if (!code) return null;
  return !['NONE', 'EXEMPT', 'ZERO', 'NO'].some((word) => code.includes(word));
}

function crmCustomerDetail(contactId) {
  return {
    contactId,
    activeTab: 'overview',
    customer: null,
    invoices: [],
    recentInvoices: [],
    invoicePage: 1,
    invoicePageSize: 25,
    invoiceTotal: 0,
    get invoiceRangeLabel() {
      const first = (this.invoicePage - 1) * this.invoicePageSize + 1;
      const last = Math.min(this.invoicePage * this.invoicePageSize, this.invoiceTotal);
      return `Showing ${first}–${last} of ${this.invoiceTotal} invoices`;
    },
    get invoicePageLabel() {
      return `Page ${this.invoicePage} of ${Math.ceil(this.invoiceTotal / this.invoicePageSize)}`;
    },
    invoicesLoaded: false,
    // GL-P01b: goods back from this customer.
    canRecordReturns: false,
    customerReturns: [],
    returnPlaces: [],
    returnInvoiceId: null,
    returnLines: [],
    returnLinesLoading: false,
    returnDraft: { allocation_id: '', quantity: '', condition: 'resaleable', received_on: '', location_id: '', note: '' },
    returnError: '',
    returnSaving: false,
    invoicesLoading: false,
    invoiceError: '',
    openInvoiceId: null,
    notes: [],
    tasks: [],
    operators: [],
    mappings: [],
    allMappings: [],
    lineItemOptions: [],
    repeatLineItemOptions: [],
    allLineItemOptions: [],
    loadingLineItemOptions: false,
    showInvoiceModal: false,
    creatingInvoice: false,
    invoiceKey: '',
    invoiceForm: {
      invoice_date: '',
      due_date: '',
      line_items: [],
    },
    loading: true,
    error: null,

    // Details and their sync to Xero
    xeroSync: {},
    xeroConnection: {},
    editing: false,
    confirming: false,
    editSaving: false,
    editError: '',
    editForm: blankEditForm(),
    pendingChanges: [],
    syncSaving: false,
    syncMessage: '',

    // Notes
    newNoteContent: '',
    addingNote: false,
    editingNoteId: null,
    editNoteContent: '',

    // Tasks (for this contact)
    taskStatusFilter: '',
    showCustomerTaskModal: false,
    creatingCustomerTask: false,
    showTaskEditModal: false,
    savingTaskEdit: false,
    editingTask: null,
    taskEditForm: {
      title: '',
      description: '',
      due_date: '',
      priority: 'medium',
      status: 'pending',
      assigned_to_user_id: '',
    },
    customerTaskForm: {
      title: '',
      description: '',
      due_date: '',
      priority: 'medium',
      assigned_to_user_id: '',
    },

    customerAnalytics: {
      monthly_sales: [],
      top_products: [],
      total_revenue: 0,
      total_invoices: 0,
    },
    // The "Sales to date" card: all time, whatever range the charts below use.
    allTimeSales: { total_revenue: 0, total_invoices: 0, since: '' },
    analyticsDateFrom: '',
    analyticsDateTo: '',
    analyticsDraftFrom: '',
    analyticsDraftTo: '',
    showAnalyticsDateModal: false,

    // New mapping form
    showMappingForm: false,
    newMapping: { biz_e_product_name: '', xero_description_pattern: '', match_type: 'exact', notes: '' },
    savingMapping: false,

    async init() {
      this.canRecordReturns = this.$root.dataset.canRecordReturns === 'true';
      this.loading = true;
      this.error = null;
      try {
        const data = await CRMAPI.getCustomer(this.contactId);
        this.customer = data.customer;
        this.xeroSync = data.xero_sync || {};
        this.xeroConnection = data.xero_connection || {};
        this.recentInvoices = data.recent_invoices || [];
        this.notes    = data.notes || [];
        this.tasks    = data.tasks || [];
        this.allMappings = data.product_mappings || [];
        this.mappings = this.allMappings;
        await this.loadOperators();
        this.resetInvoiceForm();
        this.setDefaultAnalyticsRange();
        await Promise.all([this.loadCustomerAnalytics(), this.loadAllTimeSales()]);
      } catch (e) {
        this.error = e.message || 'Failed to load customer.';
      } finally {
        this.loading = false;
        await this.$nextTick();
        this.drawCustomerAnalyticsCharts();
      }
      // Sent here by the invoice sheet to carry on with this customer's invoice, and what was typed so far.
      const wanted = new URLSearchParams(window.location.search).get('new_invoice');
      if (!this.error && this.canRecordReturns && (wanted === 'xero' || wanted === '1')) {
        window.history.replaceState(window.history.state, '', window.location.pathname);
        const typed = takeInvoiceForCustomerPage(this.contactId);
        if (wanted === 'xero') await this.openInvoiceModal(typed);
        else this.newInvoice(typed || {});
      }
    },

    // ── What the header and facts say ───────────────────────────
    get contactPerson() {
      const name = `${this.customer?.first_name || ''} ${this.customer?.last_name || ''}`.trim();
      return name && name !== this.customer?.name ? name : '';
    },

    get lastOrder() {
      return this.recentInvoices.find((inv) => inv.date && inv.status !== 'VOIDED' && inv.status !== 'DELETED') || null;
    },

    get openTasks() {
      return this.tasks.filter((t) => t.status === 'pending' || t.status === 'in_progress');
    },

    get overdueTasks() {
      return this.openTasks.filter((t) => t.due_date && this.daysUntil(t.due_date) < 0).length;
    },

    get nextTaskWords() {
      if (!this.openTasks.length) return 'Nothing to follow up';
      if (this.overdueTasks) return `${this.overdueTasks} overdue`;
      const next = this.openTasks.filter((t) => t.due_date).sort((a, b) => (a.due_date < b.due_date ? -1 : 1))[0];
      return next ? `Next: ${next.title} · ${this.dueWords(next).toLowerCase()}` : 'None has a due date';
    },

    get allTimeNote() {
      const n = this.allTimeSales.total_invoices || 0;
      if (!n) return 'No invoices yet';
      return `${n} invoice${n === 1 ? '' : 's'}` + (this.allTimeSales.since ? ` since ${this.monthLabel(this.allTimeSales.since)}` : '');
    },

    get rangeWords() {
      if (!this.analyticsDateFrom || !this.analyticsDateTo) return 'Choose dates';
      return `${this.formatDate(this.analyticsDateFrom)} to ${this.formatDate(this.analyticsDateTo)}`;
    },

    daysUntil(iso) {
      const today = new Date(); today.setHours(0, 0, 0, 0);
      return Math.round((new Date(`${String(iso).slice(0, 10)}T00:00:00`) - today) / 86400000);
    },

    agoWords(iso) {
      const n = -this.daysUntil(iso);
      if (n <= 0) return 'Today';
      if (n === 1) return 'Yesterday';
      if (n < 60) return `${n} days ago`;
      return `${Math.round(n / 30)} months ago`;
    },

    dueWords(task) {
      if (!task.due_date) return 'No date';
      if (task.status === 'completed') return 'Done';
      if (task.status === 'cancelled') return 'Cancelled';
      const n = this.daysUntil(task.due_date);
      if (n < 0) return n === -1 ? '1 day overdue' : `${-n} days overdue`;
      if (n === 0) return 'Today';
      if (n === 1) return 'Tomorrow';
      return this.formatDate(task.due_date);
    },

    get hasSalesTerms() {
      return !!this.customer?.payment_terms?.sales;
    },

    // ── Tabs ────────────────────────────────────────────────────
    setTab(tab) {
      this.activeTab = tab;
      if (tab === 'overview') {
        this.$nextTick(() => this.drawCustomerAnalyticsCharts());
      } else if (tab === 'invoices' && !this.invoicesLoaded && !this.invoicesLoading) {
        this.loadInvoices();
        this.loadCustomerReturns();
      }
    },

    // ── Invoices ────────────────────────────────────────────────
    async loadInvoices(page = 1) {
      this.invoicesLoading = true;
      this.invoiceError = '';
      try {
        const data = await CRMAPI.getCustomerInvoices(this.contactId, { page, page_size: this.invoicePageSize });
        this.invoices = data.invoices || [];
        this.invoicePage = data.page || 1;
        this.invoiceTotal = data.total || 0;
        this.invoicesLoaded = true;
        this.openInvoiceId = null;
      } catch (e) {
        this.invoiceError = e.message || 'Failed to load invoices.';
      } finally {
        this.invoicesLoading = false;
      }
    },

    // ── Returns (GL-P01b) ───────────────────────────────────────
    // The page runs Alpine's CSP build: no globals in templates, so labels are built here.
    async loadCustomerReturns() {
      try { this.customerReturns = (await CRMAPI.getCustomerReturns(this.contactId)).returns || []; } catch (_) { this.customerReturns = []; }
    },
    returnSummary(r) { return `${Number(r.quantity)} × ${r.product_name}${r.note ? ` · ${r.note}` : ''}`; },
    returnOutcome(r) {
      if (r.written_off) return 'Destroyed · written off';
      if (r.on_hold) return 'Damaged · on hold';
      return 'Back in stock';
    },
    returnBadgeClass(r) { return r.written_off ? 'crm-badge--voided' : (r.on_hold ? 'crm-badge--draft' : 'crm-badge--paid'); },
    returnLineLabel(line) { return `${line.product_name} · ${line.returnable} of ${line.sold} ${line.unit} can come back`; },
    placeLabel(place) { return place.in_bond ? `${place.name} (in bond)` : `${place.name} (duty paid)`; },
    async openReturn(inv) {
      this.returnInvoiceId = inv.id;
      this.returnError = '';
      this.returnLines = [];
      this.returnLinesLoading = true;
      this.returnDraft = { allocation_id: '', quantity: '', condition: 'resaleable', received_on: new Date().toLocaleDateString('en-CA'), location_id: '', note: '' };
      try {
        const [lines, places] = await Promise.all([
          CRMAPI.getReturnableSaleLines(inv.xero_invoice_id),
          this.returnPlaces.length ? Promise.resolve({ places: this.returnPlaces }) : CRMAPI.getReturnPlaces(),
        ]);
        this.returnLines = (lines.lines || []).filter((l) => Number(l.returnable) > 0);
        this.returnPlaces = places.places || [];
        if (this.returnLines.length) {
          this.returnDraft.allocation_id = this.returnLines[0].allocation_id;
          this.returnDraft.quantity = this.returnLines[0].returnable;
        }
      } catch (e) {
        this.returnError = e.message || 'Could not load what was sold on this invoice.';
      } finally {
        this.returnLinesLoading = false;
      }
    },
    closeReturn() { this.returnInvoiceId = null; this.returnError = ''; },
    async submitReturn(inv) {
      if (!(Number(this.returnDraft.quantity) > 0)) { this.returnError = 'Enter how many came back.'; return; }
      this.returnSaving = true;
      this.returnError = '';
      try {
        await CRMAPI.recordCustomerReturn({ ...this.returnDraft, location_id: this.returnDraft.location_id || null });
        this.closeReturn();
        await this.loadCustomerReturns();
      } catch (e) {
        this.returnError = e.message || 'The return could not be saved.';
      } finally {
        this.returnSaving = false;
      }
    },

    toggleInvoice(id) { this.openInvoiceId = this.openInvoiceId === id ? null : id; },

    invoiceBadgeClass(status) {
      const s = (status || '').toLowerCase();
      return {
        'paid': 'crm-badge--paid',
        'authorised': 'crm-badge--authorised',
        'draft': 'crm-badge--draft',
        'voided': 'crm-badge--voided',
        'deleted': 'crm-badge--deleted',
      }[s] || 'crm-badge--draft';
    },

    formatCurrency(v, code = 'NZD') {
      if (v == null) return '—';
      return new Intl.NumberFormat('en-NZ', { style: 'currency', currency: code || 'NZD', minimumFractionDigits: 2 }).format(v);
    },

    formatQuantity(v) {
      const n = Number(v);
      return Number.isFinite(n) ? n.toLocaleString('en-NZ', { maximumFractionDigits: 4 }) : '—';
    },

    // Xero's NZ tax type codes in words; an unfamiliar code is shown as Xero has it.
    taxTypeLabel(code) {
      if (!code) return '—';
      return {
        OUTPUT2: 'GST 15%',
        INPUT2: 'GST 15%',
        NONE: 'No GST',
        ZERORATEDOUTPUT: 'Zero rated',
        EXEMPTOUTPUT: 'Exempt',
      }[String(code).toUpperCase()] || code;
    },

    // A line on a phone: "24 × $42.50 · HG-700 · GST 15%".
    lineItemSummary(li, currency) {
      const parts = [];
      if (li.quantity != null && li.unit_amount != null) parts.push(`${this.formatQuantity(li.quantity)} × ${this.formatCurrency(li.unit_amount, currency)}`);
      else if (li.quantity != null) parts.push(`Qty ${this.formatQuantity(li.quantity)}`);
      if (li.item_code) parts.push(li.item_code);
      if (li.tax_type) parts.push(this.taxTypeLabel(li.tax_type));
      return parts.join(' · ');
    },

    formatDate(d) {
      if (!d) return '—';
      const dt = new Date(d + (d.includes('T') ? '' : 'T00:00:00'));
      return isNaN(dt) ? '—' : dt.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' });
    },

    async viewInvoice(inv) {
      if (!inv?.id) return;
      try {
        const data = await CRMAPI.getInvoiceViewUrl(inv.id);
        const url = data?.view_url;
        if (!url) throw new Error('Xero did not return an online invoice URL.');
        window.open(url, '_blank', 'noopener,noreferrer');
      } catch (e) {
        alert(e.message || 'Failed to open invoice in Xero.');
      }
    },

    async downloadInvoice(inv) {
      if (!inv?.id) return;
      try {
        const blob = await this.fetchInvoicePdfBlob(inv.id, false);
        const objectUrl = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = objectUrl;
        a.download = `${inv.invoice_number || 'invoice'}.pdf`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        window.setTimeout(() => URL.revokeObjectURL(objectUrl), 10000);
      } catch (e) {
        alert(e.message || 'Failed to download invoice PDF.');
      }
    },

    async fetchInvoicePdfBlob(invoiceId, inline = false) {
      const res = await fetch(CRMAPI.invoicePdfUrl(invoiceId, inline), { credentials: 'same-origin' });
      if (!res.ok) {
        let msg = `Failed to load invoice PDF (HTTP ${res.status}).`;
        try {
          const data = await res.json();
          msg = data?.message || data?.error || msg;
        } catch (_) {}
        throw new Error(msg);
      }
      const contentType = String(res.headers.get('content-type') || '').toLowerCase();
      const blob = await res.blob();
      if (contentType.includes('application/pdf')) return blob;
      let msg = 'Xero did not return a PDF for this invoice.';
      try {
        const text = await blob.text();
        const data = JSON.parse(text);
        msg = data?.message || data?.error || msg;
      } catch (_) {}
      throw new Error(msg);
    },

    // ── Notes ────────────────────────────────────────────────────
    async submitNote() {
      const content = this.newNoteContent.trim();
      if (!content) return;
      this.addingNote = true;
      try {
        const { note } = await CRMAPI.createNote(this.contactId, content);
        this.notes.unshift(note);
        this.newNoteContent = '';
      } catch (e) {
        alert(e.message || 'Failed to add note.');
      } finally {
        this.addingNote = false;
      }
    },

    startEditNote(note) { this.editingNoteId = note.id; this.editNoteContent = note.content; },
    cancelEditNote()    { this.editingNoteId = null; this.editNoteContent = ''; },

    async saveEditNote(note) {
      const content = this.editNoteContent.trim();
      if (!content) return;
      try {
        const { note: updated } = await CRMAPI.updateNote(note.id, content);
        const idx = this.notes.findIndex(n => n.id === note.id);
        if (idx !== -1) this.notes[idx] = updated;
        this.cancelEditNote();
      } catch (e) {
        alert(e.message || 'Failed to update note.');
      }
    },

    async deleteNote(noteId) {
      if (!confirm('Delete this note?')) return;
      try {
        await CRMAPI.deleteNote(noteId);
        this.notes = this.notes.filter(n => n.id !== noteId);
      } catch (e) {
        alert(e.message || 'Failed to delete note.');
      }
    },

    formatNoteDate(d) {
      if (!d) return '';
      const dt = new Date(d);
      return isNaN(dt) ? '' : dt.toLocaleString('en-NZ', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
    },

    // ── Tasks ────────────────────────────────────────────────────
    // Open work first, soonest due first; finished work after it.
    get filteredTasks() {
      const shown = this.taskStatusFilter ? this.tasks.filter(t => t.status === this.taskStatusFilter) : this.tasks;
      const open = (t) => (t.status === 'pending' || t.status === 'in_progress' ? 0 : 1);
      return shown.slice().sort((a, b) => open(a) - open(b) || String(a.due_date || '9999').localeCompare(String(b.due_date || '9999')));
    },

    taskStatusClass(status) {
      return { pending: 'crm-badge--pending', in_progress: 'crm-badge--in_progress', completed: 'crm-badge--completed', cancelled: 'crm-badge--cancelled' }[status] || 'crm-badge--draft';
    },

    priorityClass(p) {
      return { high: 'crm-badge--high', medium: 'crm-badge--medium', low: 'crm-badge--low' }[p] || '';
    },

    async updateTaskStatus(task, newStatus) {
      try {
        const { task: updated } = await CRMAPI.updateTask(task.id, { status: newStatus });
        const idx = this.tasks.findIndex(t => t.id === task.id);
        if (idx !== -1) this.tasks[idx] = updated;
      } catch (e) {
        alert(e.message || 'Failed to update task.');
      }
    },

    async loadOperators() {
      try {
        const data = await CRMAPI.getOrgUsers();
        this.operators = data?.users || [];
      } catch (_) {
        this.operators = [];
      }
    },

    openCustomerTaskModal() {
      this.customerTaskForm = {
        title: '',
        description: '',
        due_date: '',
        priority: 'medium',
        assigned_to_user_id: '',
      };
      this.showCustomerTaskModal = true;
    },

    closeCustomerTaskModal() {
      this.showCustomerTaskModal = false;
    },

    async submitCustomerTask() {
      if (!this.customerTaskForm.title.trim()) return;
      this.creatingCustomerTask = true;
      try {
        const payload = {
          title: this.customerTaskForm.title.trim(),
          description: (this.customerTaskForm.description || '').trim() || null,
          due_date: this.customerTaskForm.due_date || null,
          priority: this.customerTaskForm.priority || 'medium',
          contact_id: this.contactId,
          assigned_to_user_id: this.customerTaskForm.assigned_to_user_id || null,
        };
        if (!payload.due_date) delete payload.due_date;
        if (!payload.assigned_to_user_id) delete payload.assigned_to_user_id;
        const { task } = await CRMAPI.createTask(payload);
        this.tasks.unshift(task);
        this.closeCustomerTaskModal();
        this.activeTab = 'tasks';
      } catch (e) {
        alert(e.message || 'Failed to create task.');
      } finally {
        this.creatingCustomerTask = false;
      }
    },

    assigneeName(userId) {
      const user = this.operators.find((x) => x.id === userId);
      return user ? (user.display_name || user.email || 'Assigned') : 'Assigned';
    },

    openTaskEdit(task) {
      this.editingTask = task;
      this.taskEditForm = {
        title: task.title || '',
        description: task.description || '',
        due_date: task.due_date || '',
        priority: task.priority || 'medium',
        status: task.status || 'pending',
        assigned_to_user_id: task.assigned_to_user_id || '',
      };
      this.showTaskEditModal = true;
    },

    closeTaskEditModal() {
      this.showTaskEditModal = false;
      this.editingTask = null;
    },

    async saveTaskEdit() {
      if (!this.editingTask || !this.taskEditForm.title.trim()) return;
      this.savingTaskEdit = true;
      try {
        const assignedRaw = String(this.taskEditForm.assigned_to_user_id || '').trim().toLowerCase();
        const payload = {
          title: this.taskEditForm.title.trim(),
          description: (this.taskEditForm.description || '').trim() || null,
          due_date: this.taskEditForm.due_date || null,
          priority: this.taskEditForm.priority || 'medium',
          status: this.taskEditForm.status || 'pending',
          assigned_to_user_id: assignedRaw ? this.taskEditForm.assigned_to_user_id : null,
        };
        if (!payload.due_date) delete payload.due_date;
        const { task } = await CRMAPI.updateTask(this.editingTask.id, payload);
        const idx = this.tasks.findIndex((t) => t.id === task.id);
        if (idx !== -1) this.tasks[idx] = task;
        this.closeTaskEditModal();
      } catch (e) {
        alert(e.message || 'Failed to save task.');
      } finally {
        this.savingTaskEdit = false;
      }
    },

    async deleteTask(task) {
      if (!task) return;
      if (!confirm(`Delete task "${task.title}"?`)) return;
      try {
        await CRMAPI.deleteTask(task.id);
        this.tasks = this.tasks.filter((t) => t.id !== task.id);
        if (this.editingTask?.id === task.id) this.closeTaskEditModal();
      } catch (e) {
        alert(e.message || 'Failed to delete task.');
      }
    },

    // ── Product Mappings ─────────────────────────────────────────
    async loadLineItemOptions() {
      this.loadingLineItemOptions = true;
      try {
        const [repeatData, orgData] = await Promise.all([
          CRMAPI.getCustomerLineItemOptions(this.contactId),
          CRMAPI.getOrgLineItemOptions(),
        ]);
        this.repeatLineItemOptions = repeatData?.line_item_options || [];
        const orgOptions = orgData?.line_item_options || [];
        const seen = new Set(this.repeatLineItemOptions.map((opt) => `${opt.description || ''}||${opt.item_code || ''}`.toLowerCase()));
        const extras = orgOptions.filter((opt) => !seen.has(`${opt.description || ''}||${opt.item_code || ''}`.toLowerCase()));
        this.allLineItemOptions = [...this.repeatLineItemOptions, ...extras];
        this.lineItemOptions = this.allLineItemOptions;
      } catch (e) {
        this.error = e.message || 'Failed to load Xero line item descriptions.';
      } finally {
        this.loadingLineItemOptions = false;
      }
    },

    resetInvoiceForm() {
      const today = new Date();
      const iso = today.toISOString().slice(0, 10);
      // One key per opened sheet, kept across resubmits of it: a retry after a lost reply (or a
      // routing switch) is the same request to the server, which never makes a second draft.
      this.invoiceKey = crypto.randomUUID();
      this.invoiceForm = {
        invoice_date: iso,
        due_date: '',
        line_items: [blankInvoiceLine()],
      };
      this.applyInvoiceDueDateDefault(false);
    },

    // The shared sheet asks where this invoice is issued (biz-e or Xero) and shows the biz-e form itself.
    // For Xero it answers with crm-invoice-in-xero, which opens the form below.
    newInvoice(typed = {}) {
      window.dispatchEvent(new CustomEvent('crm-invoice-new', {
        detail: { ...typed, customer: { id: this.contactId, name: this.customer?.name || '' } },
      }));
    },

    openBizeInvoice(inv) {
      window.dispatchEvent(new CustomEvent('crm-invoice-open', { detail: { id: inv.id } }));
    },

    invoiceNumber(inv) { return inv.invoice_number || 'Draft'; },
    invoiceStatus(inv) { return invoiceStatusWords(inv, invoiceToday()); },
    notCounted(inv) { return notCountedWords(inv); },

    // A biz-e invoice was saved, approved, paid, voided or deleted: the list and the figures above follow.
    async afterInvoiceChange() {
      await Promise.all([this.loadInvoices(this.invoicePage || 1), this.loadAllTimeSales(), this.refreshRecentInvoices()]);
    },

    async refreshRecentInvoices() {
      try {
        this.recentInvoices = (await CRMAPI.getCustomer(this.contactId)).recent_invoices || [];
      } catch (_) { /* the figures catch up on the next visit */ }
    },

    async openInvoiceModal(typed = null) {
      this.resetInvoiceForm();
      if (typed?.invoice_date) this.invoiceForm.invoice_date = typed.invoice_date;
      if (typed?.due_date) this.invoiceForm.due_date = typed.due_date;
      if (typed?.lines?.length) {
        this.invoiceForm.line_items = typed.lines.map((line) => ({
          ...blankInvoiceLine(), description: line.description, quantity: line.quantity === '' ? null : Number(line.quantity),
          unit_amount: line.unit_amount === '' ? null : Number(line.unit_amount), tax_type: line.gst ? 'OUTPUT2' : 'NONE',
        }));
      }
      if (!this.lineItemOptions.length) await this.loadLineItemOptions();
      // The invoice sheet hands over to this form as it closes. While that sheet was open this form took no typing
      // (inert); ui/shared/dialog-focus.js lifts that a moment after, so show the form once it can be typed in.
      const form = this.$root.querySelector('.cd-invoice-sheet');
      for (let frame = 0; frame < 30 && form?.closest('[inert]'); frame += 1) await new Promise(requestAnimationFrame);
      this.showInvoiceModal = true;
    },

    closeInvoiceModal() {
      this.showInvoiceModal = false;
    },

    // The Xero sync worker finished a sync (js/xero-sync-status.js): show what it brought in.
    async afterXeroSync() {
      await this.loadInvoices(this.invoicePage || 1);
    },

    async applyInvoiceDueDateDefault(force = false) {
      if (!this.invoiceForm.invoice_date) return;
      let suggested = '';
      try {
        const data = await CRMAPI.getCustomerInvoiceDefaults(this.contactId, { invoice_date: this.invoiceForm.invoice_date });
        suggested = data?.due_date || '';
      } catch (_) {}
      if (!suggested) suggested = this.suggestDueDateFromPaymentTerms(this.invoiceForm.invoice_date);
      const fallback = this.suggestFallbackDueDate(this.invoiceForm.invoice_date);
      const nextDue = suggested || fallback;
      if (!nextDue) return;
      if (force || !this.invoiceForm.due_date) this.invoiceForm.due_date = nextDue;
    },

    suggestFallbackDueDate(invoiceDateIso) {
      if (!invoiceDateIso) return '';
      const base = new Date(invoiceDateIso + 'T00:00:00');
      if (Number.isNaN(base.getTime())) return '';
      base.setDate(base.getDate() + 30);
      return base.toISOString().slice(0, 10);
    },

    suggestDueDateFromPaymentTerms(invoiceDateIso) {
      if (!invoiceDateIso) return '';
      const base = new Date(invoiceDateIso + 'T00:00:00');
      if (Number.isNaN(base.getTime())) return '';
      const terms = this.customer?.payment_terms?.sales;
      if (!terms) return '';

      const day = Number(terms.day || 0) || 0;
      const monthOffsetHint = Number(terms.month || 0) || 0;
      const typeRaw = String(terms.type || '').toUpperCase();
      const result = new Date(base);

      // e.g. DAYSAFTERBILLDATE
      if (typeRaw.includes('DAYSAFTER')) {
        const addDays = Math.max(0, day);
        result.setDate(result.getDate() + addDays);
        return result.toISOString().slice(0, 10);
      }

      // Month-anchored terms such as OFCURRENTMONTH / OFFOLLOWINGMONTH / MONTHSAFTER...
      let monthOffset = 0;
      if (typeRaw.includes('FOLLOWINGMONTH')) monthOffset = 1;
      if (typeRaw.includes('MONTHSAFTER')) monthOffset = monthOffsetHint > 0 ? monthOffsetHint : 1;

      if (typeRaw.includes('MONTH') || monthOffset > 0) {
        const target = new Date(base);
        target.setDate(1);
        target.setMonth(target.getMonth() + monthOffset);
        const dueDay = day > 0 ? day : base.getDate();
        const last = new Date(target.getFullYear(), target.getMonth() + 1, 0).getDate();
        target.setDate(Math.min(dueDay, last));
        return target.toISOString().slice(0, 10);
      }

      // Fallback: if we only have day, use that day in current month; if already passed, next month.
      if (day > 0) {
        const target = new Date(base);
        const last = new Date(target.getFullYear(), target.getMonth() + 1, 0).getDate();
        target.setDate(Math.min(day, last));
        if (target < base) {
          target.setMonth(target.getMonth() + 1);
          const nextLast = new Date(target.getFullYear(), target.getMonth() + 1, 0).getDate();
          target.setDate(Math.min(day, nextLast));
        }
        return target.toISOString().slice(0, 10);
      }
      return '';
    },

    addInvoiceLine() {
      this.invoiceForm.line_items.push(blankInvoiceLine());
      // Bring the new line into view and put the cursor in it, so a long invoice never hides where typing goes.
      const index = this.invoiceForm.line_items.length - 1;
      if (typeof this.$nextTick === 'function') {
        this.$nextTick(() => {
          const line = document.querySelector(`.cd-invoice-line[data-line-index="${index}"]`);
          if (!line) return;
          line.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
          const field = line.querySelector('.cd-invoice-line__desc input');
          if (field) field.focus({ preventScroll: true });
        });
      }
    },

    removeInvoiceLine(idx) {
      this.invoiceForm.line_items.splice(idx, 1);
      if (!this.invoiceForm.line_items.length) this.invoiceForm.line_items.push(blankInvoiceLine());
    },

    invoiceLineAmount(row) {
      const qty = Number(row?.quantity || 0);
      const unit = Number(row?.unit_amount || 0);
      return (qty > 0 ? qty : 0) * (unit || 0);
    },

    invoiceLineTaxLabel(row) {
      const taxable = invoiceLineTaxable(row?.tax_type);
      if (taxable === null) return '';
      return taxable ? '+ GST' : 'No GST';
    },

    get invoiceLineCountLabel() {
      const n = (this.invoiceForm?.line_items || []).length;
      return `${n} line${n === 1 ? '' : 's'}`;
    },

    get invoiceHasUnknownTax() {
      return this.previewInvoiceRows.some((row) => invoiceLineTaxable(row.tax_type) === null);
    },

    async applyLineItemOption(idx) {
      const row = this.invoiceForm.line_items[idx];
      if (!row) return;
      const [description, itemCode] = String(row.option_key || '').split('||');
      row.description = description || '';
      row.item_code = itemCode || '';
      try {
        const data = await CRMAPI.getCustomerLineItemPricing(this.contactId, {
          description: row.description || '',
          item_code: row.item_code || '',
        });
        const pricing = data?.line_item_pricing;
        if (pricing) {
          if (pricing.unit_amount != null) row.unit_amount = Number(pricing.unit_amount);
          row.tax_type = pricing.tax_type || row.tax_type;
          row.account_code = pricing.account_code || row.account_code;
          row.source_invoice_date = pricing.source_invoice_date || '';
        }
      } catch (_) {}
    },

    async applyLineItemText(idx) {
      const row = this.invoiceForm.line_items[idx];
      if (!row) return;
      const desc = String(row.description || '').trim();
      if (!desc) {
        row.option_key = '';
        row.item_code = '';
        row.source_invoice_date = '';
        return;
      }
      const match = this.lineItemOptions.find((opt) => String(opt.description || '').trim().toLowerCase() === desc.toLowerCase());
      if (match) {
        const itemCode = String(match.item_code || '');
        row.option_key = `${match.description || ''}||${itemCode}`;
        row.item_code = itemCode;
      }
      try {
        const data = await CRMAPI.getCustomerLineItemPricing(this.contactId, {
          description: row.description || '',
          item_code: row.item_code || '',
        });
        const pricing = data?.line_item_pricing;
        if (pricing) {
          if (pricing.unit_amount != null) row.unit_amount = Number(pricing.unit_amount);
          row.tax_type = pricing.tax_type || row.tax_type;
          row.account_code = pricing.account_code || row.account_code;
          row.source_invoice_date = pricing.source_invoice_date || '';
        }
      } catch (_) {}
    },

    get previewInvoiceRows() {
      return (this.invoiceForm?.line_items || [])
        .filter((row) => (row.description || '').trim())
        .map((row) => {
          const qty = Number(row.quantity || 0);
          const unit = Number(row.unit_amount || 0);
          const lineTotal = this.invoiceLineAmount(row);
          const gst = invoiceLineTaxable(row.tax_type) ? (lineTotal * 0.15) : 0;
          return {
            description: row.description || '',
            quantity: qty || null,
            unit_amount: unit || 0,
            tax_type: row.tax_type || '',
            line_total: lineTotal,
            gst_total: gst,
          };
        });
    },

    get previewInvoiceTotal() {
      return this.previewInvoiceRows.reduce((sum, row) => sum + Number(row.line_total || 0), 0);
    },

    get previewInvoiceGstTotal() {
      return this.previewInvoiceRows.reduce((sum, row) => sum + Number(row.gst_total || 0), 0);
    },

    get previewInvoiceGrandTotal() {
      return this.previewInvoiceTotal + this.previewInvoiceGstTotal;
    },

    async submitInvoice() {
      if (!this.invoiceForm.invoice_date) {
        alert('Invoice date is required.');
        return;
      }
      const line_items = this.invoiceForm.line_items
        .filter((row) => (row.description || '').trim())
        .map((row) => ({
          description: (row.description || '').trim(),
          item_code: (row.item_code || '').trim() || null,
          quantity: row.quantity,
          unit_amount: row.unit_amount,
          tax_type: (row.tax_type || '').trim() || null,
          account_code: (row.account_code || '').trim() || null,
        }));
      if (!line_items.length) {
        alert('At least one line item is required.');
        return;
      }
      if (line_items.some((row) => !row.quantity || Number(row.quantity) <= 0)) {
        alert('Each line item needs a quantity greater than 0.');
        return;
      }
      if (line_items.some((row) => row.unit_amount == null)) {
        alert('Each line item needs a unit price.');
        return;
      }

      this.creatingInvoice = true;
      try {
        await CRMAPI.createCustomerInvoice(this.contactId, {
          invoice_date: this.invoiceForm.invoice_date,
          due_date: this.invoiceForm.due_date || null,
          line_items,
          destination: 'xero',
        }, this.invoiceKey);
        await this.loadInvoices(1);
        this.closeInvoiceModal();
        // Xero has it; the Xero sync worker brings it into this list (js/xero-sync-status.js follows it).
        window.dispatchEvent(new CustomEvent('xero-sync-queued'));
      } catch (e) {
        if (e.body?.code === 'customer_link_required' && window.crmCustomerLink?.open) {
          // Customer identity (SALES-NX-IDENTITY): link them, then send the same invoice under the same key.
          window.crmCustomerLink.open({
            customerId: this.contactId, customerName: this.customer?.name || '', onDone: () => this.submitInvoice(),
          });
          return;
        }
        alert(e.message || 'Failed to create invoice.');
        if (e.body?.code === 'invoice_destination_changed') {
          // Issued in biz-e now: carry what was typed over to that form.
          this.closeInvoiceModal();
          this.newInvoice({
            invoice_date: this.invoiceForm.invoice_date, due_date: this.invoiceForm.due_date,
            lines: line_items.map((row) => ({
              description: row.description, quantity: String(row.quantity), unit_amount: String(row.unit_amount),
              gst: invoiceLineTaxable(row.tax_type) !== false,
            })),
          });
        }
      } finally {
        this.creatingInvoice = false;
      }
    },

    setDefaultAnalyticsRange() {
      const end = new Date();
      const start = new Date(end);
      start.setMonth(start.getMonth() - 5);
      start.setDate(1);
      this.analyticsDateFrom = start.toISOString().slice(0, 10);
      this.analyticsDateTo = end.toISOString().slice(0, 10);
      this.analyticsDraftFrom = this.analyticsDateFrom;
      this.analyticsDraftTo = this.analyticsDateTo;
    },

    openAnalyticsDateModal() {
      this.analyticsDraftFrom = this.analyticsDateFrom;
      this.analyticsDraftTo = this.analyticsDateTo;
      this.showAnalyticsDateModal = true;
    },

    closeAnalyticsDateModal() {
      this.showAnalyticsDateModal = false;
    },

    async applyAnalyticsDateRange() {
      this.analyticsDateFrom = this.analyticsDraftFrom || this.analyticsDateFrom;
      this.analyticsDateTo = this.analyticsDraftTo || this.analyticsDateTo;
      this.showAnalyticsDateModal = false;
      await this.loadCustomerAnalytics();
    },

    get syncChoice() {
      if (this.xeroSync.sync_to_xero === true) return 'on';
      if (this.xeroSync.sync_to_xero === false) return 'off';
      return 'default';
    },

    startEdit() {
      const c = this.customer;
      this.editForm = { name: c.name || '', first_name: c.first_name || '', last_name: c.last_name || '', email_address: c.email_address || '', phone_number: c.phone_number || '' };
      this.editForm.addresses = { POBOX: this.addressParts('POBOX'), STREET: this.addressParts('STREET') };
      this.editError = '';
      this.confirming = false;
      this.editing = true;
      this.$nextTick(() => document.getElementById('edit-name')?.focus());
    },

    cancelEdit() { this.editing = false; this.confirming = false; this.editError = ''; },

    editedFields() {
      const labels = { name: 'Name', first_name: 'First name', last_name: 'Last name', email_address: 'Email', phone_number: 'Phone' };
      const changes = Object.keys(labels)
        .map((field) => ({ field, label: labels[field], before: this.customer[field] || '', after: (this.editForm[field] || '').trim() }))
        .filter((change) => change.before !== change.after);
      ['POBOX', 'STREET'].forEach((kind) => {
        const before = this.addressParts(kind);
        const after = {};
        ADDRESS_EDIT_PARTS.forEach((part) => { after[part] = (this.editForm.addresses[kind][part] || '').trim(); });
        if (ADDRESS_EDIT_PARTS.some((part) => before[part] !== after[part])) {
          changes.push({ field: 'address:' + kind, kind, parts: after, label: this.addressLabel(kind), before: joinAddress(before), after: joinAddress(after) });
        }
      });
      return changes;
    },

    addressLabel(kind) { return kind === 'POBOX' ? 'Postal address' : 'Street address'; },

    addressParts(kind) {
      const stored = (this.customer?.addresses || []).find((a) => (a.type || '').toUpperCase() === kind) || {};
      const parts = {};
      ADDRESS_EDIT_PARTS.forEach((part) => { parts[part] = stored[part] || ''; });
      return parts;
    },

    addressLine(kind) { return joinAddress(this.addressParts(kind)); },

    copyPostalToStreet() { this.editForm.addresses.STREET = { ...this.editForm.addresses.POBOX }; },

    // Edits to a customer that is in Xero (or about to be) wait for an explicit confirmation.
    reviewEdit() {
      this.editError = '';
      if (!(this.editForm.name || '').trim()) { this.editError = 'A customer needs a name.'; return; }
      this.pendingChanges = this.editedFields();
      if (!this.pendingChanges.length) { this.cancelEdit(); return; }
      if (this.xeroSync.syncs) { this.confirming = true; return; }
      this.saveEdit();
    },

    async saveEdit() {
      this.editSaving = true;
      this.editError = '';
      const body = {};
      this.pendingChanges.forEach((change) => {
        if (change.kind) (body.addresses = body.addresses || []).push({ type: change.kind, ...change.parts });
        else body[change.field] = change.after;
      });
      try {
        const saved = await CRMAPI.updateCustomer(this.contactId, body);
        Object.assign(this.customer, saved.customer);
        this.xeroSync = { ...this.xeroSync, ...saved.xero_sync };
        this.editing = false;
        this.confirming = false;
        const status = saved.xero_sync.push_status;
        if (!this.xeroSync.syncs) this.syncMessage = 'Saved.';
        else if (status === 'synced') this.syncMessage = 'Saved and sent to Xero.';
        else this.syncMessage = 'Saved in biz-e. Xero has not got these changes yet.';
      } catch (e) {
        this.confirming = false;
        this.editError = e.message || 'Could not save the details.';
      } finally {
        this.editSaving = false;
      }
    },

    async setXeroSync(value) {
      const choice = value === 'on' ? true : value === 'off' ? false : null;
      this.syncSaving = true;
      this.syncMessage = '';
      try {
        const saved = await CRMAPI.setCustomerXeroSync(this.contactId, choice);
        Object.assign(this.customer, saved.customer);
        this.xeroSync = { ...this.xeroSync, ...saved.xero_sync };
        if (this.xeroSync.syncs && this.xeroSync.push_status === 'synced') this.syncMessage = 'Sent to Xero. Later edits follow when you save them.';
        else if (!this.xeroSync.syncs && this.xeroSync.in_xero) this.syncMessage = 'Edits now stay in biz-e. The customer is not removed from Xero.';
      } catch (e) {
        this.error = e.message || 'Could not change the Xero setting.';
      } finally {
        this.syncSaving = false;
      }
    },

    async retryXero() {
      this.syncSaving = true;
      try {
        const saved = await CRMAPI.retryCustomerXeroSync(this.contactId);
        Object.assign(this.customer, saved.customer);
        this.xeroSync = { ...this.xeroSync, ...saved.xero_sync };
        this.syncMessage = this.xeroSync.push_status === 'synced' ? 'Sent to Xero.' : '';
      } catch (e) {
        this.error = e.message || 'Could not send to Xero.';
      } finally {
        this.syncSaving = false;
      }
    },

    async loadAllTimeSales() {
      try {
        // No dates: the analytics API totals every invoice for the customer.
        const all = await CRMAPI.getCustomerAnalytics(this.contactId, {});
        const months = (all?.monthly_sales || []).map((row) => String(row.month || '')).filter(Boolean).sort();
        this.allTimeSales = {
          total_revenue: all?.total_revenue || 0,
          total_invoices: all?.total_invoices || 0,
          since: months.length ? months[0].slice(0, 7) : '',
        };
      } catch (_) {}
    },

    async loadCustomerAnalytics() {
      try {
        this.customerAnalytics = await CRMAPI.getCustomerAnalytics(this.contactId, {
          start_date: this.analyticsDateFrom,
          end_date: this.analyticsDateTo,
        });
        await this.$nextTick();
        this.drawCustomerAnalyticsCharts();
      } catch (_) {}
    },

    drawCustomerAnalyticsCharts() {
      // The figures can arrive after an in-app link has replaced this page: draw nothing then, and look only
      // inside this page, as the next customer's page has canvases with the same ids.
      if (!this.$root.isConnected) return;
      this.drawSimpleBars(
        this.$root.querySelector('#crmCustomerRevenueChart'),
        (this.customerAnalytics?.monthly_sales || []).map((row) => ({
          label: this.monthLabel(row.month),
          value: Number(row.total || 0),
        })),
        { showValueLabels: true, maxLabelLines: 2 },
      );
      this.drawSimpleBars(
        this.$root.querySelector('#crmCustomerProductChart'),
        (this.customerAnalytics?.top_products || []).slice(0, 6).map((row) => ({
          label: String(row.description || row.item_code || 'Item'),
          value: Number(row.total_revenue || 0),
        })),
        { showValueLabels: false, maxLabelLines: 3 },
      );
    },

    drawSimpleBars(canvas, rows, opts = {}) {
      if (!canvas || !rows.length) return;
      // Colours from the page's tokens, so the labels stay readable in the dark theme.
      const css = getComputedStyle(canvas);
      const theme = {
        accent: css.getPropertyValue('--ui-accent').trim() || '#0d9488',
        text: css.getPropertyValue('--ui-text').trim() || '#0f172a',
        muted: css.getPropertyValue('--ui-text-muted').trim() || '#6b7280',
      };
      const dpr = window.devicePixelRatio || 1;
      const rect = canvas.parentElement.getBoundingClientRect();
      const W = rect.width || 480;
      const H = Number(canvas.style.height?.replace('px', '') || (opts.maxLabelLines && opts.maxLabelLines > 2 ? 240 : 220));
      canvas.width = W * dpr;
      canvas.height = H * dpr;
      canvas.style.width = `${W}px`;
      canvas.style.height = `${H}px`;
      const ctx = canvas.getContext('2d');
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, W, H);
      const pad = { top: 18, right: 16, bottom: 48, left: 56 };
      const chartW = W - pad.left - pad.right;
      const chartH = H - pad.top - pad.bottom;
      const maxVal = Math.max(...rows.map((x) => x.value), 1) * 1.15;
      const gap = rows.length > 6 ? 6 : 10;
      const barW = Math.max(10, (chartW - gap * (rows.length - 1)) / Math.max(rows.length, 1));
      ctx.font = '11px -apple-system, system-ui, sans-serif';
      ctx.fillStyle = theme.muted;
      ctx.textAlign = 'right';
      for (let i = 0; i <= 4; i++) {
        const y = pad.top + chartH - (i / 4) * chartH;
        const v = (i / 4) * maxVal;
        ctx.strokeStyle = 'rgba(107,114,128,0.18)';
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(pad.left + chartW, y);
        ctx.stroke();
        ctx.fillText(this.shortCurrency(v), pad.left - 6, y + 4);
      }
      rows.forEach((row, idx) => {
        const x = pad.left + idx * (barW + gap);
        const barH = (row.value / maxVal) * chartH;
        const y = pad.top + chartH - barH;
        ctx.fillStyle = theme.accent;
        ctx.fillRect(x, y, barW, barH);
        ctx.fillStyle = theme.text;
        ctx.textAlign = 'center';
        ctx.font = '10px -apple-system, system-ui, sans-serif';
        this.drawWrappedXAxisLabel(
          ctx,
          String(row.label || ''),
          x + (barW / 2),
          pad.top + chartH + 14,
          Math.max(56, barW + gap - 2),
          10,
          Math.max(2, Number(opts.maxLabelLines || 2)),
        );
        if (opts.showValueLabels) {
          ctx.fillStyle = theme.text;
          ctx.font = '10px -apple-system, system-ui, sans-serif';
          ctx.fillText(this.formatCurrency(row.value || 0, 'NZD'), x + (barW / 2), Math.max(pad.top + 10, y - 6));
        }
      });
    },

    monthLabel(month) {
      if (!month) return '';
      const [y, m] = String(month).split('-');
      const names = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
      return `${names[Number(m) - 1] || m} ${String(y).slice(2)}`;
    },

    shortCurrency(value) {
      if (value >= 1000000) return `$${(value / 1000000).toFixed(1)}M`;
      if (value >= 1000) return `$${(value / 1000).toFixed(0)}k`;
      return `$${Number(value || 0).toFixed(0)}`;
    },

    drawWrappedXAxisLabel(ctx, text, centerX, topY, maxWidth, lineHeight, maxLines) {
      const words = String(text || '').split(/\s+/).filter(Boolean);
      if (!words.length) return;
      const lines = [];
      let line = '';
      for (const word of words) {
        const next = line ? `${line} ${word}` : word;
        if (ctx.measureText(next).width <= maxWidth || !line) {
          line = next;
        } else {
          lines.push(line);
          line = word;
        }
        if (lines.length === maxLines) break;
      }
      if (lines.length < maxLines && line) lines.push(line);
      if (lines.length > maxLines) lines.length = maxLines;
      lines.forEach((ln, i) => ctx.fillText(ln, centerX, topY + (i * lineHeight)));
    },

    async submitMapping() {
      if (!this.newMapping.biz_e_product_name || !this.newMapping.xero_description_pattern) return;
      this.savingMapping = true;
      try {
        const { product_mapping } = await CRMAPI.createProductMapping(this.newMapping);
        this.mappings.push(product_mapping);
        this.newMapping = { biz_e_product_name: '', xero_description_pattern: '', match_type: 'exact', notes: '' };
        this.showMappingForm = false;
      } catch (e) {
        alert(e.message || 'Failed to create mapping.');
      } finally {
        this.savingMapping = false;
      }
    },

    async deleteMapping(id) {
      if (!confirm('Delete this product mapping?')) return;
      try {
        await CRMAPI.deleteProductMapping(id);
        this.mappings = this.mappings.filter(m => m.id !== id);
      } catch (e) {
        alert(e.message || 'Failed to delete mapping.');
      }
    },

    // ── Address ──────────────────────────────────────────────────
    get primaryAddress() {
      const addrs = this.customer?.addresses;
      if (!addrs || !addrs.length) return null;
      const street = addrs.find(a => a.type === 'STREET') || addrs[0];
      return [street.line1, street.line2, street.city, street.region, street.postal_code, street.country].filter(Boolean).join(', ');
    },

    get initials() {
      return (this.customer?.name || '?').split(' ').map(w => w[0]).slice(0, 2).join('').toUpperCase();
    },
  };
}
