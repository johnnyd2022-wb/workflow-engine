/* CRM Configuration page */
// "Sales matched: N; N need a mapping; N waiting for stock" from the last Xero sync the worker ran
// (GET /api/crm/xero/status -> sync.last_result), or null before the first one.
function summariseSync(xero) {
  const counts = xero && xero.sync && xero.sync.last_result;
  if (!counts) return null;
  return {
    allocated: Number(counts.sales_allocated || 0),
    unmapped: Number(counts.sales_unmapped || 0),
    insufficientStock: Number(counts.sales_insufficient_stock || 0),
  };
}

// Product names a person can tell apart: two mappings for one product (a bottle and a case of 6)
// get what differs added. Mirrors invoice_items.product_labels on the server.
function productLabels(mappings) {
  const groups = {};
  mappings.forEach((m) => {
    const key = (m.biz_e_product_name || '').trim().toLowerCase();
    (groups[key] = groups[key] || []).push(m);
  });
  const labels = {};
  Object.values(groups).forEach((group) => {
    group.forEach((m) => {
      let label = (m.biz_e_product_name || '').trim();
      if (group.length > 1) {
        const units = Number(m.units_per_line || 1);
        const sameUnits = group.filter((o) => Number(o.units_per_line || 1) === units).length;
        let extra = units > 1 ? `${units} per line` : 'single';
        if (sameUnits > 1) extra += `, matches “${m.xero_description_pattern}”`;
        label = `${label} (${extra})`;
      }
      labels[m.id] = label;
    });
  });
  return labels;
}

function emptyItemDraft() {
  return { id: null, original_code: '', code: '', description: '', unit_price: '', gst: true, product_key: '', invoice_count: 0 };
}

// What each section's draft starts at, before its saved settings arrive.
function blankDrafts() {
  return {
    invoice: {},
    matching: { mode: 'fifo', review_days: 7, strict: true },
    customers: { sync: false },
    revenue: { target: '', obfuscate: false },
    tasks: { archive_days: 7 },
    routing: { choice: '' },
  };
}

function crmConfiguration() {
  // Section name -> promise of its load: true once its saved settings are in, false when they
  // couldn't be read. Kept out of the Alpine data, as nothing on the page shows it.
  const loads = {};
  return {
    loading: true,
    error: null,
    // Settings that failed to load are not shown, so their defaults can't be saved over the real ones.
    loadFailed: false,
    xero: { connected: false },
    syncSummary: null,
    disconnecting: false,
    showDisconnectModal: false,
    showDeleteMappingModal: false,
    mappingToDelete: null,
    deletingMapping: false,
    deleteMappingError: null,
    togglingId: null,
    mappingNote: '',
    suggestions: [],
    acceptingCode: null,
    mappings: [],
    pendingMappings: [],
    finalProducts: [],
    lineItemOptions: [],
    traceConfig: {
      mode: 'fifo',
      key: 'batch_id',
      review_days: 7,
      strict: true,
      task_done_archive_days: 7,
      revenue_baseline_target_mtd: '',
      obfuscate_sales_figures: false,
    },
    savingMapping: false,
    mappingError: null,
    mappingDraft: {
      product_key: '',
      xero_description_pattern: '',
      match_type: 'exact',
      units_per_line: 1,
      notes: '',
    },

    contactSync: { loaded: false, saving: false, sync_contacts_to_xero: false, xero: { connected: false, can_write_contacts: false }, message: '' },

    // Each settings section edits its own draft and saves only itself, so one section's Save can
    // never carry another section's unsaved edits (all three used to send the whole form).
    draft: blankDrafts(),
    saving: {},
    note: {},
    sectionError: {},
    editing: {},
    showMappingDialog: false,

    // Invoice items (spec sales_without_xero, decision 5).
    items: [],
    itemsFailed: false,
    itemQuery: '',
    showArchived: false,
    showItemDialog: false,
    showDeleteItemModal: false,
    itemDraft: emptyItemDraft(),
    itemShown: null,       // what the form opened with (seen-edits.js): an edit sends only what differs
    itemError: null,
    itemNote: '',
    savingItem: false,
    deletingItem: false,
    restoringId: null,

    // Invoice details (SALES-NX-PRINT): shown only for an org that issues invoices in biz-e.
    routing: {}, // where new invoices are issued (founder decision 9); asked only with Xero connected
    routingEnabled: false,
    invoiceEnabled: false,
    invoiceLoaded: false,
    invoiceSettings: {},
    logoBusy: false,
    logoError: '',
    logoVersion: 0,

    // The page can be used while the settings load: a Save waits for its section's load, and the
    // load never overwrites what was chosen meanwhile.
    async init() {
      this.invoiceEnabled = this.$el.dataset.invoiceDetails === 'true';
      const settings = this.loadSettings();
      ['matching', 'revenue', 'tasks'].forEach((name) => { loads[name] = settings; });
      loads.customers = settings.then(() => this.loadContactSync());
      if (this.invoiceEnabled) loads.invoice = settings.then(() => this.loadInvoiceSettings());
      this.routingEnabled = this.$el.dataset.xeroConnected === 'true';
      if (this.routingEnabled) loads.routing = settings.then(() => this.loadRouting());
      await settings;
      await Promise.all([loads.customers, loads.invoice, loads.routing, this.loadItems()]);
    },

    async loadSettings() {
      this.loading = true;
      this.error = null;
      this.loadFailed = false;
      try {
        const [xero, mappings, finalProducts, lineItems, traceCfg] = await Promise.all([
          CRMAPI.getXeroStatus(),
          CRMAPI.getProductMappings(),
          CRMAPI.getFinalProducts(),
          CRMAPI.getOrgLineItemOptions(),
          CRMAPI.getTraceabilityConfig(),
        ]);
        this.xero = xero || { connected: false };
        this.syncSummary = summariseSync(this.xero);
        this.mappings = mappings?.product_mappings || [];
        this.finalProducts = finalProducts?.final_products || [];
        this.lineItemOptions = lineItems?.line_item_options || [];
        const mapPhrase = new URLSearchParams(window.location.search).get('map');
        if (mapPhrase) {
          this.mappingDraft.xero_description_pattern = mapPhrase;
          if (!this.lineItemOptions.some((option) => (option.description || option.item_code) === mapPhrase)) {
            this.lineItemOptions.push({ description: mapPhrase, display_label: mapPhrase });
          }
        }
        this.traceConfig = {
          mode: traceCfg?.matching_strategy || 'fifo',
          key: traceCfg?.matching_key || 'batch_id',
          review_days: Number(traceCfg?.manual_review_days || 7),
          strict: traceCfg?.strict_mapping !== false,
          task_done_archive_days: Number(traceCfg?.task_done_archive_days || 7),
          revenue_baseline_target_mtd:
            traceCfg?.revenue_baseline_target_mtd == null ? '' : Number(traceCfg.revenue_baseline_target_mtd),
          obfuscate_sales_figures: traceCfg?.obfuscate_sales_figures === true,
        };
        const params = new URLSearchParams(window.location.search);
        const xeroLine = params.get('xero_line');
        if (xeroLine && this.lineItemOptions.some((option) => (option.description || option.item_code) === xeroLine)) {
          this.mappingDraft.xero_description_pattern = xeroLine;
        }
        ['matching', 'revenue', 'tasks'].forEach((name) => this.fillDraft(name));
        // The overview's "Map" link arrives with the Xero line to map: open the form for it.
        if (mapPhrase || xeroLine) this.openMappingDialog();
        return true;
      } catch (e) {
        this.error = e.message || 'Sales settings could not load.';
        this.loadFailed = true;
        return false;
      } finally {
        this.loading = false;
      }
    },

    // Waits until the section's saved settings are in, reading them again if that failed. False
    // means they still couldn't be read, so saving could put defaults over the real ones.
    async ensureLoaded(name) {
      if (!loads[name] || (await loads[name])) return true;
      if (name === 'customers') loads.customers = this.loadContactSync();
      else if (name === 'invoice') loads.invoice = this.loadInvoiceSettings();
      else if (name === 'routing') loads.routing = this.loadRouting();
      return loads[name];
    },

    // --- where new invoices are issued -------------------------------------------------------

    async loadRouting() {
      try {
        this.routing = (await CRMAPI.getInvoiceDestination()).destination || {};
        this.fillDraft('routing');
        return true;
      } catch (e) {
        this.sectionError = { ...this.sectionError, routing: e.message || 'This setting could not load.' };
        return false;
      }
    },

    async saveRouting(choice) {
      try {
        this.routing = (await CRMAPI.setInvoiceDestination(choice)).destination || {};
        // Invoice details are on the page only for an organisation that can issue in biz-e: bring them in.
        if (choice !== 'xero' && !this.invoiceEnabled) window.location.reload();
        return true;
      } catch (e) {
        this.error = e.message || 'Could not save where invoices are issued.';
        return false;
      }
    },

    get openDraftWords() {
      const n = Number(this.routing.open_bize_drafts || 0);
      if (!n || this.draft.routing.choice !== 'xero') return '';
      return `Your ${n === 1 ? 'draft' : `${n} drafts`} in biz-e ${n === 1 ? 'stays' : 'stay'} in biz-e. Finish ${n === 1 ? 'it' : 'them'} from Invoices.`;
    },

    // --- invoice details --------------------------------------------------------------------

    async loadInvoiceSettings() {
      try {
        const data = await CRMAPI.getInvoiceSettings();
        this.invoiceSettings = (data && data.settings) || {};
        this.invoiceLoaded = true;
        this.fillDraft('invoice');
        return true;
      } catch (e) {
        this.sectionError = { ...this.sectionError, invoice: e.message || 'Invoice details could not load.' };
        return false;
      }
    },

    get logoUrl() {
      return `/api/crm/invoice-settings/logo?v=${this.logoVersion}`;
    },

    get nextInvoiceNumber() {
      const draft = this.draft.invoice || {};
      const next = Number(draft.next_number);
      if (!Number.isInteger(next) || next < 1) return this.invoiceSettings.next_invoice_number || '';
      return `${draft.number_prefix || ''}${String(next).padStart(4, '0')}`;
    },

    invoicePayload() {
      const d = this.draft.invoice;
      const saved = this.invoiceSettings;
      const body = {
        legal_name: d.legal_name || null,
        trading_name: d.trading_name || null,
        address: d.address || null,
        email: d.email || null,
        phone: d.phone || null,
        payment_instructions: d.payment_instructions || null,
        footer_note: d.footer_note || null,
        default_due_days: d.default_due_days === '' || d.default_due_days == null ? null : Number(d.default_due_days),
      };
      if (d.gst === 'yes' || d.gst === 'no') body.gst_registered = d.gst === 'yes';
      body.gst_number = d.gst === 'yes' ? (d.gst_number || null) : null;
      // Numbering is sent only when it changed: once an invoice is approved it can't.
      if ((d.number_prefix || '') !== (saved.number_prefix || '')) body.number_prefix = d.number_prefix || '';
      if (Number(d.next_number) !== Number(saved.next_number)) body.next_number = Number(d.next_number);
      return body;
    },

    async saveInvoiceSettings() {
      try {
        const data = await CRMAPI.updateInvoiceSettings(this.invoicePayload());
        this.invoiceSettings = (data && data.settings) || this.invoiceSettings;
        return true;
      } catch (e) {
        this.error = e.message || 'Could not save the invoice details.';
        return false;
      }
    },

    async uploadLogo(event) {
      const input = event.target;
      const file = input.files && input.files[0];
      if (!file) return;
      this.logoError = '';
      if (file.size > 512 * 1024) {
        this.logoError = 'The logo must be 512 KB or smaller.';
        input.value = '';
        return;
      }
      this.logoBusy = true;
      try {
        const data = await CRMAPI.uploadInvoiceLogo(file);
        this.invoiceSettings = { ...this.invoiceSettings, ...((data && data.settings) || {}) };
        this.logoVersion += 1;
      } catch (e) {
        this.logoError = e.message || 'The logo could not be uploaded.';
      } finally {
        this.logoBusy = false;
        input.value = '';
      }
    },

    async removeLogo() {
      this.logoBusy = true;
      this.logoError = '';
      try {
        const data = await CRMAPI.deleteInvoiceLogo();
        this.invoiceSettings = { ...this.invoiceSettings, ...((data && data.settings) || {}), has_logo: false };
      } catch (e) {
        this.logoError = e.message || 'The logo could not be removed.';
      } finally {
        this.logoBusy = false;
      }
    },

    // --- sections -------------------------------------------------------------------------

    savedValues(name) {
      const t = this.traceConfig;
      const inv = this.invoiceSettings || {};
      return {
        invoice: {
          legal_name: inv.legal_name || '',
          trading_name: inv.trading_name || '',
          gst: inv.gst_registered === true ? 'yes' : (inv.gst_registered === false ? 'no' : ''),
          gst_number: inv.gst_number || '',
          address: inv.address || '',
          email: inv.email || '',
          phone: inv.phone || '',
          payment_instructions: inv.payment_instructions || '',
          footer_note: inv.footer_note || '',
          default_due_days: inv.default_due_days == null ? '' : inv.default_due_days,
          number_prefix: inv.number_prefix || '',
          next_number: inv.next_number == null ? 1 : inv.next_number,
        },
        matching: { mode: t.mode, review_days: Number(t.review_days), strict: t.strict },
        customers: { sync: this.contactSync.sync_contacts_to_xero === true },
        revenue: { target: t.revenue_baseline_target_mtd, obfuscate: t.obfuscate_sales_figures === true },
        tasks: { archive_days: Number(t.task_done_archive_days) },
        routing: { choice: this.routing.issue_invoices_in || '' },
      }[name];
    },

    resetDraft(name) {
      this.draft[name] = { ...this.savedValues(name) };
    },

    // The saved settings arrived: show them, except where something was already chosen.
    fillDraft(name) {
      const saved = this.savedValues(name);
      const blank = blankDrafts()[name];
      const draft = this.draft[name];
      const next = {};
      Object.keys(saved).forEach((key) => {
        const untouched = String(draft[key] ?? '') === String(blank[key] ?? '');
        next[key] = untouched ? saved[key] : draft[key];
      });
      this.draft[name] = next;
    },

    isDirty(name) {
      const saved = this.savedValues(name);
      const draft = this.draft[name];
      return Object.keys(saved).some((key) => String(draft[key] ?? '') !== String(saved[key] ?? ''));
    },

    get dirtySections() {
      const names = this.invoiceLoaded ? ['invoice', 'matching', 'customers', 'revenue', 'tasks'] : ['matching', 'customers', 'revenue', 'tasks'];
      if (this.routingEnabled) names.push('routing');
      return names.filter((name) => this.isDirty(name));
    },

    get dirtyWords() {
      const names = { routing: 'where invoices go', invoice: 'invoice details', matching: 'matching', customers: 'customers', revenue: 'revenue', tasks: 'tasks' };
      const list = this.dirtySections.map((name) => names[name]);
      if (list.length <= 1) return list.join('');
      return `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`;
    },

    async saveSection(name) {
      if (this.saving[name]) return false;
      this.saving = { ...this.saving, [name]: true };
      this.sectionError = { ...this.sectionError, [name]: '' };
      this.note = { ...this.note, [name]: '' };
      if (!(await this.ensureLoaded(name))) {
        this.saving = { ...this.saving, [name]: false };
        this.sectionError = {
          ...this.sectionError,
          [name]: 'Nothing was saved, because the current settings could not load. Try again.',
        };
        return false;
      }
      const draft = this.draft[name];
      let ok;
      if (name === 'invoice') {
        ok = await this.saveInvoiceSettings();
      } else if (name === 'routing') {
        ok = await this.saveRouting(draft.choice);
      } else if (name === 'customers') {
        ok = await this.saveContactSyncDefault(draft.sync === true);
      } else {
        const overrides = {
          matching: { mode: draft.mode, review_days: draft.review_days, strict: draft.strict },
          revenue: { revenue_baseline_target_mtd: draft.target, obfuscate_sales_figures: draft.obfuscate === true },
          tasks: { task_done_archive_days: draft.archive_days },
        }[name];
        ok = await this.saveTraceConfig(overrides);
      }
      this.saving = { ...this.saving, [name]: false };
      if (ok) {
        this.resetDraft(name);
        this.editing = { ...this.editing, [name]: false };
        this.note = { ...this.note, [name]: name === 'customers' ? this.contactSync.message : 'Saved.' };
      } else {
        this.sectionError = { ...this.sectionError, [name]: this.error || 'Could not save.' };
        this.error = null;
      }
      return ok;
    },

    async saveAll() {
      for (const name of this.dirtySections) {
        if (!(await this.saveSection(name))) return;
      }
    },

    discard(name) {
      this.resetDraft(name);
      this.sectionError = { ...this.sectionError, [name]: '' };
      this.editing = { ...this.editing, [name]: false };
    },

    discardAll() {
      this.dirtySections.forEach((name) => this.discard(name));
    },

    startEdit(name) {
      this.resetDraft(name);
      this.note = { ...this.note, [name]: '' };
      this.editing = { ...this.editing, [name]: true };
    },

    // Plain words for the read-first layout.
    get matchingWords() {
      return {
        fifo: 'Automatically, oldest batch first',
        manual: 'You choose the batch for each sale',
        hybrid: 'Automatically, then held for review',
      }[this.traceConfig.mode] || this.traceConfig.mode;
    },

    get targetWords() {
      const value = this.traceConfig.revenue_baseline_target_mtd;
      if (value === '' || value == null) return 'Not set';
      return `$${Number(value).toLocaleString('en-NZ')} a month`;
    },

    openMappingDialog() {
      this.mappingError = null;
      this.showMappingDialog = true;
    },

    closeMappingDialog() {
      if (this.savingMapping) return;
      this.showMappingDialog = false;
    },

    async loadContactSync() {
      try {
        const settings = await CRMAPI.getContactSyncSettings();
        Object.assign(this.contactSync, settings, { loaded: true });
        this.fillDraft('customers');
        return true;
      } catch (_) {
        this.contactSync.loaded = true;
        return false;
      }
    },

    async saveContactSyncDefault(enabled) {
      this.contactSync.saving = true;
      this.contactSync.message = '';
      try {
        const saved = await CRMAPI.updateContactSyncSettings(enabled);
        Object.assign(this.contactSync, saved);
        const parts = [enabled ? 'On.' : 'Off. Customers created in biz-e stay in biz-e unless their own page says otherwise.'];
        if (saved.sent) parts.push(`${saved.sent} waiting customer${saved.sent === 1 ? '' : 's'} sent to Xero.`);
        if (saved.failed) parts.push(`${saved.failed} could not be sent; open them to see why and try again.`);
        this.contactSync.message = parts.join(' ');
        return true;
      } catch (e) {
        this.error = e.message || 'Could not save the Xero setting.';
        return false;
      } finally {
        this.contactSync.saving = false;
      }
    },

    get tenantName() {
      return this.xero?.tenant_name || '';
    },

    // The Xero sync worker finished a sync (js/xero-sync-status.js): refresh the connection details.
    async afterXeroSync() {
      try {
        this.xero = (await CRMAPI.getXeroStatus()) || { connected: false };
        this.syncSummary = summariseSync(this.xero);
      } catch (_) {
        /* the sync line shows its own error */
      }
    },

    async doDisconnect() {
      this.disconnecting = true;
      try {
        await CRMAPI.disconnectXero();
        this.xero = { connected: false };
        this.closeDisconnectModal();
      } catch (e) {
        this.error = e.message || 'Disconnect failed.';
      } finally {
        this.disconnecting = false;
      }
    },

    openDisconnectModal() {
      this.showDisconnectModal = true;
    },

    closeDisconnectModal() {
      this.showDisconnectModal = false;
    },

    beginXeroConnect() {
      const fallbackLocal = () => {
        const popup = window.open('/crm/xero/auth', '_blank');
        if (popup && !popup.closed) return;
        window.location.assign('/crm/xero/auth');
        window.setTimeout(() => {
          if (window.location.pathname.startsWith('/crm/configuration')) {
            window.location.replace('/crm/xero/auth');
          }
        }, 120);
      };

      CRMAPI.getXeroAuthUrl()
        .then((data) => {
          const authUrl = data?.auth_url;
          if (!authUrl) {
            fallbackLocal();
            return;
          }
          // Prefer a new tab (mobile/webview friendly). Fallback to top-level nav.
          const popup = window.open(authUrl, '_blank');
          if (popup && !popup.closed) return;
          try {
            window.top.location.href = authUrl;
          } catch (_) {
            window.location.href = authUrl;
          }
        })
        .catch(() => {
          fallbackLocal();
        });
    },

    // Sends the saved settings with ``overrides`` (one section's draft) on top.
    async saveTraceConfig(overrides = {}) {
      if (!(await this.ensureLoaded('matching'))) {
        this.error = 'Nothing was saved, because the current settings could not load. Try again.';
        return false;
      }
      const next = { ...this.traceConfig, ...overrides };
      next.review_days = Math.min(90, Math.max(1, Number(next.review_days || 7)));
      next.task_done_archive_days = Math.min(90, Math.max(1, Number(next.task_done_archive_days || 7)));
      try {
        const saved = await CRMAPI.updateTraceabilityConfig({
          matching_strategy: next.mode,
          manual_review_days: next.review_days,
          strict_mapping: next.strict,
          task_done_archive_days: next.task_done_archive_days,
          revenue_baseline_target_mtd:
            next.revenue_baseline_target_mtd === '' || next.revenue_baseline_target_mtd == null
              ? null
              : Number(next.revenue_baseline_target_mtd),
          obfuscate_sales_figures: next.obfuscate_sales_figures === true,
        });
        Object.assign(this.traceConfig, next);
        this.traceConfig.mode = saved?.matching_strategy || this.traceConfig.mode;
        this.traceConfig.key = saved?.matching_key || 'batch_id';
        this.traceConfig.review_days = Number(saved?.manual_review_days || this.traceConfig.review_days);
        this.traceConfig.strict = saved?.strict_mapping !== false;
        this.traceConfig.task_done_archive_days = Number(saved?.task_done_archive_days || this.traceConfig.task_done_archive_days);
        this.traceConfig.revenue_baseline_target_mtd =
          saved?.revenue_baseline_target_mtd == null ? '' : Number(saved.revenue_baseline_target_mtd);
        this.traceConfig.obfuscate_sales_figures = saved?.obfuscate_sales_figures === true;
        return true;
      } catch (e) {
        this.error = e.message || 'Failed to save traceability settings.';
        return false;
      }
    },

    productOptionLabel(product) {
      const step = product?.source_step_name ? ` • ${product.source_step_name}` : '';
      return `${product?.name || 'Unnamed'}${step}`;
    },

    parseProductKey() {
      const raw = String(this.mappingDraft.product_key || '');
      if (!raw) return { name: '', source_output_id: null };
      const [source, name] = raw.split('||');
      return { name: name || '', source_output_id: source || null };
    },

    get draftIsComplete() {
      return Boolean(this.mappingDraft.product_key && String(this.mappingDraft.xero_description_pattern || '').trim());
    },

    get canSaveMappings() {
      return this.pendingMappings.length > 0 || this.draftIsComplete;
    },

    // Xero phrases match case-insensitively on the server, so duplicates are judged the same way here.
    isDuplicateMapping(payload) {
      const key = (mapping) =>
        `${mapping.biz_e_product_name}\u0000${String(mapping.xero_description_pattern || '').trim().toLocaleLowerCase()}`;
      const wanted = key(payload);
      return this.pendingMappings.concat(this.mappings).some((mapping) => key(mapping) === wanted);
    },

    queueMapping() {
      const product = this.parseProductKey();
      const xero = String(this.mappingDraft.xero_description_pattern || '').trim();
      if (!product.name || !xero) return false;
      const payload = {
        biz_e_product_name: product.name,
        biz_e_source_output_id: product.source_output_id,
        xero_description_pattern: xero,
        match_type: this.mappingDraft.match_type === 'contains' ? 'contains' : 'exact',
        units_per_line: Math.max(1, parseInt(this.mappingDraft.units_per_line, 10) || 1),
        notes: (this.mappingDraft.notes || '').trim() || null,
      };
      if (this.isDuplicateMapping(payload)) {
        this.mappingError = 'That mapping is already saved or in the review list.';
        return false;
      }
      this.mappingError = null;
      this.pendingMappings.push(payload);
      this.mappingDraft = { product_key: '', xero_description_pattern: '', match_type: 'exact', units_per_line: 1, notes: '' };
      return true;
    },

    removePendingMapping(index) {
      this.pendingMappings.splice(index, 1);
    },

    async saveMappings() {
      if (this.savingMapping) return;
      // A completed but un-queued form counts as intent to save: queue it rather than ignore the click.
      if (this.draftIsComplete && !this.queueMapping()) return;
      if (this.pendingMappings.length === 0) return;
      this.savingMapping = true;
      this.mappingError = null;
      try {
        const needsPartialMatching = this.pendingMappings.some((mapping) => mapping.match_type === 'contains');
        if (needsPartialMatching && this.traceConfig.strict) {
          const configured = await this.saveTraceConfig({ strict: false });
          if (!configured) {
            this.mappingError = this.error;
            return;
          }
          this.draft.matching.strict = false;
        }
        const { product_mappings } = await CRMAPI.createProductMappings({ mappings: this.pendingMappings });
        this.mappings = [...(product_mappings || []), ...this.mappings];
        this.loadSuggestions();
        this.pendingMappings = [];
        this.showMappingDialog = false;
      } catch (e) {
        this.mappingError = e.message || 'Failed to save mappings.';
      } finally {
        this.savingMapping = false;
      }
    },

    // --- Xero codes that are also an invoice item's code (SALES-NX-MAPPING). Nothing is applied
    // until someone accepts it, and only sales from Xero are looked at.

    async loadSuggestions() {
      try {
        const data = await CRMAPI.getMappingSuggestions();
        this.suggestions = (data.suggestions || []).map((s) => ({ ...s, units: s.units_per_line, error: '' }));
      } catch (_) {
        /* only a shortcut: the mappings themselves are on the page */
      }
    },

    suggestionWords(suggestion) {
      const count = suggestion.invoice_count;
      const words = suggestion.xero_descriptions.length ? ` as “${suggestion.xero_descriptions[0]}”` : '';
      return `On ${count} Xero invoice${count === 1 ? '' : 's'}${words}`;
    },

    suggestedProduct(suggestion) {
      if (suggestion.status === 'no_product') return `Your item ${suggestion.item_code} isn't linked to a product yet.`;
      if (suggestion.status === 'product_off') return `${suggestion.product_name} is turned off below. Turn it on first.`;
      return suggestion.product_name;
    },

    unitsValid(suggestion) {
      const units = Number(suggestion.units);
      return Number.isInteger(units) && units >= 1 && units <= 1000;
    },

    linkItem(suggestion) {
      const item = this.items.find((i) => i.code.toLowerCase() === suggestion.item_code.toLowerCase());
      if (item) this.openItemDialog(item);
    },

    async acceptSuggestion(suggestion) {
      if (this.acceptingCode || !this.unitsValid(suggestion)) return;
      this.acceptingCode = suggestion.item_code;
      suggestion.error = '';
      this.mappingNote = '';
      try {
        const { product_mapping: mapping } = await CRMAPI.createProductMapping({
          biz_e_product_name: suggestion.product_name,
          biz_e_source_output_id: suggestion.source_output_id,
          xero_description_pattern: suggestion.item_code,
          match_type: 'exact',
          units_per_line: Number(suggestion.units),
          notes: 'From an invoice item',
        });
        this.mappings = [mapping, ...this.mappings];
        this.suggestions = this.suggestions.filter((s) => s !== suggestion);
        this.mappingNote = `Added ${suggestion.item_code}. Its Xero sales are matched on the next sync.`;
      } catch (e) {
        suggestion.error = e.message || 'Could not add the mapping.';
      } finally {
        this.acceptingCode = null;
      }
    },

    mappingState(mapping) {
      if (mapping.is_active === false) return 'Off';
      return mapping.mapping_status === 'stale' ? 'Not seen lately' : 'In use';
    },

    itemsUsing(mapping) {
      const codes = (mapping && mapping.invoice_item_codes) || [];
      if (codes.length <= 3) return codes.join(', ');
      return `${codes.slice(0, 3).join(', ')} and ${codes.length - 3} more`;
    },

    async setMappingActive(mapping, active) {
      if (this.togglingId) return false;
      this.togglingId = mapping.id;
      this.mappingNote = '';
      try {
        await CRMAPI.updateProductMapping(mapping.id, { is_active: active });
        this.mappings = this.mappings.map((m) => (m.id === mapping.id ? { ...m, is_active: active } : m));
        this.mappingNote = `${mapping.biz_e_product_name} is ${active ? 'on' : 'off'}.`;
        this.loadSuggestions();
        return true;
      } catch (e) {
        if (this.showDeleteMappingModal) this.deleteMappingError = e.message;
        else this.error = e.message || 'Could not change the mapping.';
        return false;
      } finally {
        this.togglingId = null;
      }
    },

    // A product on invoices or invoice items can't be deleted, only turned off.
    get mustTurnOff() {
      const mapping = this.mappingToDelete;
      return Boolean(mapping && (mapping.in_use || (mapping.invoice_item_codes || []).length));
    },

    get alreadyOff() {
      return Boolean(this.mappingToDelete && this.mappingToDelete.is_active === false);
    },

    get deleteMappingTitle() {
      if (!this.mustTurnOff) return 'Delete this mapping?';
      return this.alreadyOff ? "This mapping can't be deleted" : 'Turn this mapping off?';
    },

    async turnOffMapping() {
      if (await this.setMappingActive(this.mappingToDelete, false)) this.closeDeleteMappingModal();
    },

    openDeleteMappingModal(mapping) {
      this.deleteMappingError = null;
      this.mappingNote = '';
      this.mappingToDelete = mapping;
      this.showDeleteMappingModal = true;
    },

    closeDeleteMappingModal() {
      if (this.deletingMapping) return;
      this.showDeleteMappingModal = false;
      this.mappingToDelete = null;
    },

    async confirmDeleteMapping() {
      const mapping = this.mappingToDelete;
      if (!mapping || this.deletingMapping) return;
      this.deletingMapping = true;
      try {
        this.deleteMappingError = null;
        await CRMAPI.deleteProductMapping(mapping.id);
        this.loadSuggestions();
        this.mappings = this.mappings.filter((m) => m.id !== mapping.id);
        this.showDeleteMappingModal = false;
        this.mappingToDelete = null;
      } catch (e) {
        if (e.body?.code === 'mapping_in_use') this.mappingToDelete = { ...mapping, in_use: true };
        else this.deleteMappingError = e.message || 'Failed to delete mapping.';
      } finally {
        this.deletingMapping = false;
      }
    },

    // --- invoice items -----------------------------------------------------------------------

    async loadItems() {
      this.itemsFailed = false;
      try {
        const data = await CRMAPI.getInvoiceItems(true);
        this.items = data?.items || [];
        this.loadSuggestions();
      } catch (_) {
        this.itemsFailed = true;
      }
    },

    get activeItems() {
      return this.items.filter((item) => !item.archived);
    },

    get archivedItems() {
      return this.items.filter((item) => item.archived);
    },

    get shownItems() {
      const q = this.itemQuery.trim().toLowerCase();
      if (!q) return this.activeItems;
      return this.activeItems.filter((item) => `${item.code} ${item.description} ${item.product_name || ''}`.toLowerCase().includes(q));
    },

    money(value) {
      const n = Number(value);
      if (!Number.isFinite(n)) return '';
      const places = String(value).includes('.') ? Math.max(2, String(value).split('.')[1].length) : 2;
      return `$${n.toLocaleString('en-NZ', { minimumFractionDigits: 2, maximumFractionDigits: places })}`;
    },

    invoiceWords(count) {
      return `${count} invoice${count === 1 ? '' : 's'}`;
    },

    // Products to pick: the org's active products ("m:<id>"), then final products with no product
    // mapping yet ("o:<output id>"; saving makes one).
    get mappedProducts() {
      const active = this.mappings.filter((m) => m.is_active !== false);
      const labels = productLabels(active);
      return active
        .map((m) => ({ key: `m:${m.id}`, label: labels[m.id] }))
        .sort((a, b) => a.label.localeCompare(b.label));
    },

    get unmappedProducts() {
      const mapped = new Set(this.mappings.filter((m) => m.is_active !== false && m.biz_e_source_output_id).map((m) => m.biz_e_source_output_id));
      const rows = this.finalProducts.filter((p) => p.source_output_id && !mapped.has(p.source_output_id));
      const seen = new Set();
      const unique = rows.filter((p) => (seen.has(p.source_output_id) ? false : seen.add(p.source_output_id)));
      const counts = {};
      unique.forEach((p) => { const k = p.name.toLowerCase(); counts[k] = (counts[k] || 0) + 1; });
      return unique
        .map((p) => ({
          key: `o:${p.source_output_id}`,
          label: counts[p.name.toLowerCase()] > 1 && p.source_step_name ? `${p.name} (${p.source_step_name})` : p.name,
        }))
        .sort((a, b) => a.label.localeCompare(b.label));
    },

    // The product in the item form when neither list above has it: turned off since, or set up only by the case. It
    // stays in the picker, so that what is shown is always what the item has and what a save sends.
    get keptProduct() {
      const key = this.itemDraft.product_key;
      if (!key || [...this.mappedProducts, ...this.unmappedProducts].some((p) => p.key === key)) return [];
      const id = key.slice(2);
      if (key.startsWith('o:')) {
        return [{ key, label: this.finalProducts.find((p) => p.source_output_id === id)?.name || 'A final product' }];
      }
      const name = this.mappings.find((m) => m.id === id)?.biz_e_product_name || this.itemDraft.product_name || 'A product';
      return [{ key, label: this.loading ? name : `${name} (turned off)` }];
    },

    get itemDraftComplete() {
      const d = this.itemDraft;
      return String(d.code).trim() !== '' && String(d.description).trim() !== '' && String(d.unit_price).trim() !== '' && Number(d.unit_price) >= 0;
    },

    openItemDialog(item = null) {
      this.itemError = null;
      this.itemNote = '';
      this.fillItemDialog(item);
      this.showItemDialog = true;
      this.$nextTick(() => document.getElementById(item ? 'ss-item-description' : 'ss-item-code')?.focus());
    },

    fillItemDialog(item) {
      this.itemDraft = item
        ? {
          id: item.id,
          updated_at: item.updated_at,
          original_code: item.code,
          code: item.code,
          description: item.description,
          unit_price: item.unit_price,
          gst: item.gst,
          product_key: item.product_mapping_id ? `m:${item.product_mapping_id}` : '',
          product_name: item.product_name || '',
          invoice_count: item.invoice_count || 0,
        }
        : emptyItemDraft();
      this.itemShown = BizeEdits.open(this.itemValues());
    },

    closeItemDialog() {
      if (this.savingItem) return;
      this.showItemDialog = false;
    },

    // What the form holds.
    itemValues() {
      const d = this.itemDraft;
      return {
        code: String(d.code).trim(),
        description: String(d.description).trim(),
        unit_price: String(d.unit_price).trim(),
        gst: d.gst === true,
        product_key: d.product_key,
      };
    },

    // The names of the fields that differ between two readings of the form.
    itemChanges(before, after) {
      return Object.keys(BizeEdits.changes(before, after) || {}).filter((field) => field !== 'seen');
    },

    // Someone saved this item while it was being edited. The form takes on what they changed, keeps what was changed
    // here, and says both, so that saving again is a choice. As on an invoice (invoice-sheet.js).
    async takeOnTheirItem() {
      const before = this.itemShown;
      await this.loadItems();
      const now = this.items.find((item) => item.id === this.itemDraft.id);
      if (this.itemsFailed || !now) return '';
      await this.reloadMappings();
      const typed = this.itemDraft; // read now: the form could still be typed in while the item loaded
      const touched = this.itemChanges(before, this.itemValues());
      typed.product_key = this.setUpSince(typed.product_key);
      const mine = this.itemValues();
      this.fillItemDialog(now);
      const theirs = this.itemChanges(before, this.itemShown);
      const differs = this.itemChanges(this.itemShown, mine);
      const ours = touched.filter((field) => differs.includes(field)); // both may have chosen the same
      for (const field of ours) this.itemDraft[field] = typed[field];
      const names = { code: 'code', description: 'description', unit_price: 'price', gst: 'GST', product_key: 'product' };
      const say = (fields) => fields.map((field) => names[field]).join(', ').replace(/, ([^,]*)$/, ' and $1');
      const both = ours.filter((field) => theirs.includes(field));
      const words = [`Someone changed ${theirs.length ? `the ${say(theirs)}` : 'this item'} while you had it open. Nothing was saved.`];
      if (both.includes('unit_price')) words.push(`Their price is $${now.unit_price}.`);
      if (now.archived) words.push('It is archived now, so new invoices can’t use it.');
      words.push(both.length ? `Save again to use your ${say(both)}, or cancel to keep theirs.` : 'What you typed is still here. Check the item, then save again.');
      return words.join(' ');
    },

    // A final product picked before it had a mapping, and somebody else has since made one: the product it is now, as the
    // server would use (invoice_items._mapping_for_output).
    setUpSince(key) {
      if (!key.startsWith('o:')) return key;
      const made = this.mappings.find((m) => m.is_active !== false && m.biz_e_source_output_id === key.slice(2) && Number(m.units_per_line || 1) === 1);
      return made ? `m:${made.id}` : key;
    },

    async reloadMappings() {
      const mappings = await CRMAPI.getProductMappings().catch(() => null);
      if (mappings?.product_mappings) this.mappings = mappings.product_mappings;
    },

    productPayload(key) {
      if (!key) return null;
      const [kind, id] = [key.slice(0, 1), key.slice(2)];
      return kind === 'm' ? { product_mapping_id: id } : { source_output_id: id };
    },

    async saveItem() {
      if (this.savingItem || !this.itemDraftComplete) return;
      this.savingItem = true;
      this.itemError = null;
      const d = this.itemDraft;
      const values = this.itemValues();
      const fields = d.id ? this.itemChanges(this.itemShown, values) : Object.keys(values);
      if (!fields.length) {
        this.savingItem = false;
        this.showItemDialog = false;
        return;
      }
      const body = Object.fromEntries(fields.map((field) => (
        field === 'product_key' ? ['product', this.productPayload(d.product_key)] : [field, values[field]]
      )));
      if (d.id) body.seen = { updated_at: d.updated_at };
      try {
        const { item } = d.id ? await CRMAPI.updateInvoiceItem(d.id, body) : await CRMAPI.createInvoiceItem(body);
        const others = this.items.filter((i) => i.id !== item.id);
        this.items = [...others, item].sort((a, b) => a.code.toLowerCase().localeCompare(b.code.toLowerCase()));
        if (body.product && body.product.source_output_id) {
          // A product mapping was made for it: show it with the others.
          await this.reloadMappings();
        }
        this.loadSuggestions();
        this.showItemDialog = false;
        this.itemNote = d.id ? `Saved ${item.code}.` : `Added ${item.code}.`;
      } catch (e) {
        this.itemError = e.message || 'Could not save the item.';
        if (e.body?.code === 'changed_elsewhere') this.itemError = (await this.takeOnTheirItem()) || this.itemError;
      } finally {
        this.savingItem = false;
      }
    },

    openDeleteItemModal() {
      this.showDeleteItemModal = true;
    },

    closeDeleteItemModal() {
      if (this.deletingItem) return;
      this.showDeleteItemModal = false;
    },

    async confirmDeleteItem() {
      const d = this.itemDraft;
      if (!d.id || this.deletingItem) return;
      this.deletingItem = true;
      try {
        const result = await CRMAPI.deleteInvoiceItem(d.id);
        this.items = result.archived
          ? this.items.map((i) => (i.id === d.id ? result.item : i))
          : this.items.filter((i) => i.id !== d.id);
        this.showDeleteItemModal = false;
        this.showItemDialog = false;
        this.itemNote = result.archived ? `Archived ${d.original_code}.` : `Deleted ${d.original_code}.`;
      } catch (e) {
        this.showDeleteItemModal = false;
        this.itemError = e.message || 'Could not remove the item.';
      } finally {
        this.deletingItem = false;
      }
    },

    async restoreItem(item) {
      if (this.restoringId) return;
      this.restoringId = item.id;
      this.itemNote = '';
      try {
        const { item: restored } = await CRMAPI.updateInvoiceItem(item.id, { archived: false });
        this.items = this.items.map((i) => (i.id === item.id ? restored : i));
        this.itemNote = `Restored ${restored.code}.`;
      } catch (e) {
        this.itemNote = e.message || 'Could not restore the item.';
      } finally {
        this.restoringId = null;
      }
    },

    mappingStatusClass(mapping) {
      return mapping?.mapping_status === 'stale' ? 'crm-badge--cancelled' : 'crm-badge--active';
    },
  };
}
