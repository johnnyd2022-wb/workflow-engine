/* CRM Overview Alpine.js component */
function crmOverview() {
  const WIDGET_STORAGE_KEY = 'crm_overview_widgets_v3';
  const SYSTEM_WIDGET_PREFS_KEY = 'crm_overview_system_widget_prefs_v1';

  return {
    // Markup can't reach window globals under the CSP build of Alpine (GL-S03).
    encode(value) { return encodeURIComponent(value); },
    loading: true,
    loadError: false,
    loadErrorStatus: null,
    chartResizeObserver: null,
    chartThemeObserver: null,
    error: null,
    overview: {},
    operators: [],
    boardOperatorFilter: '',
    allMonthlySales: [],
    dateFrom: '',
    dateTo: '',
    dateDraftFrom: '',
    dateDraftTo: '',
    showDateRangeModal: false,
    showMoMModal: false,
    momPeriodMonths: 1,
    momDraftMonths: 1,
    showInvoiceModal: false,
    invoiceModalKind: 'this_month',
    invoiceModalTitle: '',
    invoiceModalLoading: false,
    invoiceModalInvoices: [],
    openModalInvoiceId: null,
    invoiceDownloadId: null,
    chartData: [],
    chartMode: 'bar',
    taskColumns: [
      { status: 'pending', title: 'To Do' },
      { status: 'in_progress', title: 'In Progress' },
    ],
    selectedOverviewTaskLane: 'pending',
    draggedTaskId: null,
    dragSuppressUntil: 0,
    expandedTaskId: null,
    obfuscateSalesFigures: false,

    widgetLayout: [],
    draggingWidgetId: null,
    resizingWidgetId: null,
    _onResizeMove: null,
    _onResizeEnd: null,
    resizeStartX: 0,
    resizeStartSize: 'half',
    showGridGuide: false,
    showWidgetModal: false,
    widgetDraft: {
      title: '',
      entity: 'customers',
      metric: 'revenue',
      direction: 'top',
      limit: 8,
      periodN: 6,
      periodUnit: 'months',
      viewMode: 'table',
    },
    widgetDraftPreview: [],
    widgetDraftNote: '',
    widgetDraftQuery: '',
    rankingNotes: {},
    widgetDraftLoading: false,
    widgetDraftError: null,
    showTopNModal: false,
    topNModalType: '',
    topNDraftValue: 10,
    systemWidgetLimits: {
      top_products: 10,
      top_customers: 10,
    },
    expandedProductName: null,
    canRecordReturns: false,
    pendingReturns: [],
    pendingReturnsLoading: false,
    pendingReturnsError: null,
    pendingReturnsPage: 1,
    pendingReturnsHasMore: false,
    pendingReturnReasons: {},
    pendingReturnNotes: {},
    pendingReturnErrors: {},
    pendingReturnBusyId: null,
    returnForms: {},
    returnPlaces: [],

    async init() {
      this.loading = true;
      this.canRecordReturns = this.$root.dataset.canRecord === 'true';
      this.loadError = false;
      this.error = null;
      if (!this.chartResizeObserver) {
        const widths = new WeakMap();
        this.chartResizeObserver = new ResizeObserver(entries => {
          const changed = entries.some(entry => {
            const width = Math.round(entry.contentRect.width);
            if (widths.get(entry.target) === width) return false;
            widths.set(entry.target, width);
            return true;
          });
          if (!changed) return;
          this.drawSalesChart();
          this.drawAllCustomCharts();
        });
        this.chartResizeObserver.observe(this.$root);
        this.chartThemeObserver = new MutationObserver(() => {
          this.drawSalesChart(); this.drawAllCustomCharts();
        });
        this.chartThemeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-spa-theme'] });
      }
      try {
        const [overview, monthly, users, traceCfg] = await Promise.all([
          CRMAPI.getOverview(),
          CRMAPI.getMonthlySales(24),
          CRMAPI.getOrgUsers(),
          CRMAPI.getTraceabilityConfig(),
        ]);
        this.overview = overview || {};
        this.operators = users?.users || [];
        this.obfuscateSalesFigures = traceCfg?.obfuscate_sales_figures === true;
        this.allMonthlySales = (monthly?.monthly_sales || []).slice().sort((a, b) => String(a.month || '').localeCompare(String(b.month || '')));
        this.setDefaultDateRange();
        this.refreshChart();
        this.loadSystemWidgetPrefs();
        this.loadWidgetLayout();
        await this.refreshCustomWidgets();
        this.loadPendingReturns(true);
        this.loadReturnPlaces();
      } catch (e) {
        this.error = e.message || 'Failed to load Sales overview.';
        this.loadError = true;
        this.loadErrorStatus = e.status;
      } finally {
        this.loading = false;
        await this.$nextTick();
        this.drawSalesChart();
        this.drawAllCustomCharts();
      }
    },

    destroy() {
      this.endWidgetResize();
      this.chartResizeObserver?.disconnect();
      this.chartThemeObserver?.disconnect();
    },

    async loadPendingReturns(reset = false) {
      if (this.pendingReturnsLoading) return;
      this.pendingReturnsLoading = true;
      this.pendingReturnsError = null;
      if (reset) {
        this.pendingReturns = [];
        this.pendingReturnsPage = 1;
        this.pendingReturnsHasMore = false;
      }
      const page = reset ? 1 : this.pendingReturnsPage + 1;
      try {
        const data = await CRMAPI.getPendingReturns(page);
        this.pendingReturns = reset ? (data.items || []) : this.pendingReturns.concat(data.items || []);
        this.pendingReturns.forEach((item) => this.returnForm(item));
        this.pendingReturnsPage = page;
        this.pendingReturnsHasMore = data.has_more === true;
      } catch (e) {
        this.pendingReturnsError = e.message || 'Credit-note return items could not be loaded.';
      } finally {
        this.pendingReturnsLoading = false;
      }
      // Linked to from an approved credit note; the section is hidden until it has something to show.
      const linked = '#sales-returns-pending-title';
      if (reset && window.location.hash === linked && this.pendingReturns.length) {
        this.$nextTick(() => document.querySelector(linked)?.scrollIntoView({ block: 'start' }));
      }
    },

    // GL-P01b: what physically came back. Only this moves stock; the credit note never does.
    // The page runs Alpine's CSP build: templates can't call globals such as Number(), so
    // every figure is worked out here and each form is a plain object the template binds to.
    returnForm(item) {
      // A form marked stale (its return was just recorded) is rebuilt from the reloaded line.
      if (!this.returnForms[item.line_id] || this.returnForms[item.line_id].stale) {
        const left = Math.max(Number(item.units ?? item.quantity ?? 0) - Number(item.returned || 0), 0);
        const today = new Date().toLocaleDateString('en-CA');
        this.returnForms[item.line_id] = { quantity: left ? String(left) : '', condition: 'resaleable', received_on: today, note: '', location_id: '', contact_id: '' };
      }
      return this.returnForms[item.line_id];
    },

    async loadReturnPlaces() {
      try { this.returnPlaces = (await CRMAPI.getReturnPlaces()).places || []; } catch (_) { this.returnPlaces = []; }
    },
    placeLabel(place) { return place.in_bond ? `${place.name} (in bond)` : `${place.name} (duty paid)`; },

    hasReturned(item) { return Number(item.returned || 0) > 0; },
    returnedHint(item) { return `${Number(item.returned || 0)} of ${Number(item.units ?? item.quantity ?? 0)} already back`; },
    creditLineSummary(item) {
      const qty = item.quantity ? ` · Qty ${Number(item.quantity)}` : '';
      return `${item.date || 'Date not recorded'} · ${item.description || item.item_code || 'Credit line'}${qty}`;
    },
    creditLineAmount(item) { return this.formatInvoiceCurrency(Number(item.line_amount || 0), item.currency); },

    async recordReturn(item) {
      const form = this.returnForm(item);
      if (!(Number(form.quantity) > 0)) {
        this.pendingReturnErrors = { ...this.pendingReturnErrors, [item.line_id]: 'Enter how many came back.' };
        return;
      }
      // wb NAMEID-RETURN-CONTACT: when Xero didn't say which customer, a person chooses one.
      if (item.needs_customer && !form.contact_id) {
        this.pendingReturnErrors = { ...this.pendingReturnErrors, [item.line_id]: 'Choose which customer sent this back.' };
        return;
      }
      this.pendingReturnBusyId = item.line_id;
      this.pendingReturnErrors = { ...this.pendingReturnErrors, [item.line_id]: '' };
      try {
        form.idempotencyKey ||= crypto.randomUUID();
        await CRMAPI.recordCustomerReturn({
          credit_note_line_id: item.line_id,
          quantity: form.quantity,
          condition: form.condition,
          received_on: form.received_on,
          note: form.note,
          location_id: form.location_id || null,
          contact_id: item.needs_customer ? form.contact_id : null,
        }, form.idempotencyKey);
        // Not deleted: the template still reads this form until the reloaded list replaces the line.
        this.returnForms[item.line_id].stale = true;
        await this.loadPendingReturns(true);
      } catch (e) {
        if (e.body && e.body.needs_customer) {
          item.needs_customer = true;
          item.customer_choices = e.body.customer_choices || [];
        }
        this.pendingReturnErrors = { ...this.pendingReturnErrors, [item.line_id]: e.message || 'The return could not be saved.' };
      } finally {
        this.pendingReturnBusyId = null;
      }
    },

    clearNoReturnError(lineId) {
      this.pendingReturnErrors = { ...this.pendingReturnErrors, [lineId]: '' };
    },

    setNoReturnDetail(lineId, value) {
      this.pendingReturnNotes = { ...this.pendingReturnNotes, [lineId]: value };
      this.clearNoReturnError(lineId);
    },

    async recordNoReturn(item) {
      const reason = this.pendingReturnReasons[item.line_id];
      const detail = String(this.pendingReturnNotes[item.line_id] || '').trim();
      const labels = {
        retained: 'Customer kept the goods',
        liquidation: 'Customer went into liquidation; goods were not returned',
      };
      if (!labels[reason] && reason !== 'other') {
        this.pendingReturnErrors = { ...this.pendingReturnErrors, [item.line_id]: 'Choose why no goods were returned.' };
        return;
      }
      if (reason === 'other' && !detail) {
        this.pendingReturnErrors = { ...this.pendingReturnErrors, [item.line_id]: 'Add details for the other reason.' };
        return;
      }
      const note = [labels[reason], detail].filter(Boolean).join(' — ');
      this.pendingReturnBusyId = item.line_id;
      this.pendingReturnErrors = { ...this.pendingReturnErrors, [item.line_id]: '' };
      try {
        await CRMAPI.recordCreditNoteLineNoReturn(item.credit_note_id, item.line_id, note);
        await this.loadPendingReturns(true);
      } catch (e) {
        this.pendingReturnErrors = {
          ...this.pendingReturnErrors,
          [item.line_id]: e.message || 'This return decision could not be saved.',
        };
      } finally {
        this.pendingReturnBusyId = null;
      }
    },

    setDefaultDateRange() {
      if (!this.allMonthlySales.length) return;
      const endMonth = this.allMonthlySales[this.allMonthlySales.length - 1]?.month || '';
      const startIndex = Math.max(0, this.allMonthlySales.length - 6);
      const startMonth = this.allMonthlySales[startIndex]?.month || endMonth;
      this.dateFrom = `${startMonth}-01`;
      this.dateTo = this.endOfMonthIso(endMonth);
      this.dateDraftFrom = this.dateFrom;
      this.dateDraftTo = this.dateTo;
    },

    endOfMonthIso(month) {
      if (!month) return '';
      const [y, m] = month.split('-').map((x) => Number(x));
      if (!y || !m) return '';
      const d = new Date(y, m, 0);
      return window.localIsoDate(d);
    },

    openDateRangeModal() {
      this.dateDraftFrom = this.dateFrom;
      this.dateDraftTo = this.dateTo;
      this.showDateRangeModal = true;
    },

    closeDateRangeModal() {
      this.showDateRangeModal = false;
    },

    openMoMModal() {
      this.momDraftMonths = this.momPeriodMonths;
      this.showMoMModal = true;
    },

    closeMoMModal() {
      this.showMoMModal = false;
    },

    applyMoMPeriod() {
      const months = Math.max(1, Math.min(24, Number(this.momDraftMonths || 1)));
      this.momPeriodMonths = months;
      this.showMoMModal = false;
    },

    async openInvoiceModal(kind) {
      this.invoiceModalKind = kind || 'this_month';
      this.invoiceModalTitle = this.invoiceModalKind === 'outstanding' ? 'Outstanding Invoices' : 'This Month Invoices';
      this.showInvoiceModal = true;
      this.invoiceModalLoading = true;
      this.openModalInvoiceId = null;
      try {
        const data = await CRMAPI.getOrgInvoices({ kind: this.invoiceModalKind, page: 1, page_size: 50 });
        this.invoiceModalInvoices = data?.invoices || [];
      } catch (e) {
        this.error = e.message || 'Failed to load invoices.';
      } finally {
        this.invoiceModalLoading = false;
      }
    },

    closeInvoiceModal() {
      this.showInvoiceModal = false;
      this.invoiceModalInvoices = [];
      this.openModalInvoiceId = null;
      this.invoiceDownloadId = null;
    },

    toggleModalInvoice(id) {
      this.openModalInvoiceId = this.openModalInvoiceId === id ? null : id;
    },

    applyDateRange() {
      this.dateFrom = this.dateDraftFrom || this.dateFrom;
      this.dateTo = this.dateDraftTo || this.dateTo;
      this.showDateRangeModal = false;
      this.refreshChart();
    },

    get dateRangeLabel() {
      if (!this.dateFrom || !this.dateTo) return 'All';
      return `${this.prettyDate(this.dateFrom)} - ${this.prettyDate(this.dateTo)}`;
    },

    prettyDate(iso) {
      const d = new Date(`${iso}T00:00:00`);
      if (Number.isNaN(d.getTime())) return iso;
      return d.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: '2-digit' });
    },

    refreshChart() {
      const from = this.dateFrom ? new Date(`${this.dateFrom}T00:00:00`) : null;
      const to = this.dateTo ? new Date(`${this.dateTo}T23:59:59`) : null;
      this.chartData = this.allMonthlySales.filter((row) => {
        const month = String(row.month || '');
        if (!month) return false;
        const rowDate = new Date(`${month}-01T00:00:00`);
        if (from && rowDate < from) return false;
        if (to && rowDate > to) return false;
        return true;
      });
      this.chartMode = this.chartData.length > 6 ? 'line' : 'bar';
      this.$nextTick(() => this.drawSalesChart());
    },

    get monthOnMonthChangePct() {
      const months = Math.max(1, Number(this.momPeriodMonths || 1));
      const rows = this.allMonthlySales || [];
      if (rows.length < months * 2) return null;
      const current = rows.slice(-months).reduce((sum, row) => sum + Number(row.total || 0), 0);
      const previous = rows.slice(-(months * 2), -months).reduce((sum, row) => sum + Number(row.total || 0), 0);
      if (!previous) return null;
      return Math.round(((current - previous) / previous) * 1000) / 10;
    },

    // Open follow-ups before any operator filter: an empty board and a filtered-out board read differently.
    get hasOpenTasks() {
      const lanes = this.taskColumns.map((column) => column.status);
      return (this.overview.overview_tasks || []).some((task) => lanes.includes(task.status));
    },

    tasksFor(status) {
      return (this.overview.overview_tasks || []).filter((task) => {
        if (task.status !== status) return false;
        if (this.boardOperatorFilter && task.assigned_to_user_id !== this.boardOperatorFilter) return false;
        return true;
      });
    },

    isMobileViewport() {
      return window.matchMedia && window.matchMedia('(max-width: 768px)').matches;
    },

    setOverviewTaskLane(status) {
      this.selectedOverviewTaskLane = status;
    },

    toggleTask(task) {
      if (Date.now() < this.dragSuppressUntil) return;
      this.expandedTaskId = this.expandedTaskId === task.id ? null : task.id;
    },

    // Says how far away a due date is, in words. Dates are calendar days in the viewer's own timezone.
    taskDue(task) {
      const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(task?.due_date || '');
      if (!match) return { label: 'No due date', overdue: false };
      const due = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
      const now = new Date();
      const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      const days = Math.round((due - today) / 86400000);
      if (days < 0) return { label: `${-days} day${days === -1 ? '' : 's'} overdue`, overdue: true };
      if (days === 0) return { label: 'Due today', overdue: false };
      if (days === 1) return { label: 'Due tomorrow', overdue: false };
      if (days <= 14) return { label: `Due in ${days} days`, overdue: false };
      return { label: `Due ${due.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short' })}`, overdue: false };
    },

    openTaskInTasksPage(task) {
      if (!task?.id) return;
      CRMAPI.navigate(`/crm/tasks?task_id=${encodeURIComponent(task.id)}`);
    },

    onTaskDragStart(task) {
      this.draggedTaskId = task?.id || null;
      this.dragSuppressUntil = Date.now() + 200;
    },

    onTaskDragEnd() {
      this.draggedTaskId = null;
      this.dragSuppressUntil = Date.now() + 200;
    },

    async onColumnDrop(status) {
      if (!this.draggedTaskId) return;
      const tasks = this.overview.overview_tasks || [];
      const task = tasks.find((t) => t.id === this.draggedTaskId);
      this.draggedTaskId = null;
      if (!task || task.status === status) return;
      const prevStatus = task.status;
      task.status = status;
      try {
        const { task: updated } = await CRMAPI.updateTask(task.id, { status, seen: { status: prevStatus } });
        const idx = tasks.findIndex((t) => t.id === task.id);
        if (idx !== -1) tasks[idx] = updated;
      } catch (e) {
        Object.assign(task, { status: prevStatus }, window.BizeEdits.now(e));
        this.error = e.message || 'Failed to move task.';
      }
    },

    defaultWidgets() {
      return [
        { id: 'sales-trend', kind: 'system', type: 'sales_trend', title: 'Sales Trend', size: 'full', locked: true },
        { id: 'task-board', kind: 'system', type: 'task_board', title: 'Task Board', size: 'full', locked: true },
        { id: 'top-products', kind: 'system', type: 'top_products', title: 'Top Products', size: 'half', locked: true },
        { id: 'top-customers', kind: 'system', type: 'top_customers', title: 'Top Customers', size: 'half', locked: true },
      ];
    },

    loadWidgetLayout() {
      const defaults = this.defaultWidgets();
      try {
        const raw = localStorage.getItem(WIDGET_STORAGE_KEY);
        if (!raw) {
          this.widgetLayout = defaults;
          return;
        }
        const parsed = JSON.parse(raw);
        if (!Array.isArray(parsed)) {
          this.widgetLayout = defaults;
          return;
        }
        const systemById = {};
        defaults.forEach((w) => { systemById[w.id] = w; });
        const next = [];
        parsed.forEach((w) => {
          if (!w || typeof w !== 'object' || !w.id || !w.kind) return;
          if (w.kind === 'system' && systemById[w.id]) {
            next.push({
              ...systemById[w.id],
              size: w.size === 'full' ? 'full' : 'half',
              locked: w.locked !== false,
            });
          } else if (w.kind === 'custom') {
            next.push({
              id: String(w.id),
              kind: 'custom',
              type: 'custom',
              title: String(w.title || 'Custom Widget'),
              size: w.size === 'half' ? 'half' : 'full',
              locked: w.locked === true,
              viewMode: w.viewMode === 'graph' ? 'graph' : 'table',
              config: w.config || {},
              rows: Array.isArray(w.rows) ? w.rows : [],
            });
          }
        });
        defaults.forEach((d) => {
          if (!next.some((x) => x.id === d.id)) next.push(d);
        });
        this.widgetLayout = next;
      } catch (_) {
        this.widgetLayout = defaults;
      }
    },

    persistWidgetLayout() {
      try { localStorage.setItem(WIDGET_STORAGE_KEY, JSON.stringify(this.widgetLayout)); } catch (_) {}
    },

    toggleWidgetLock(widget) {
      widget.locked = !widget.locked;
      this.persistWidgetLayout();
    },

    customerRevenueNote(widget) {
      if (widget.type === 'top_customers') {
        return CRMAPI.customerRevenueNote(this.overview?.ranking_revenue, false, this.obfuscateSalesFigures);
      }
      return widget.kind === 'custom' ? (this.rankingNotes[widget.id] || '') : '';
    },

    periodNote(entity, revenue) {
      return entity === 'products' ? '' : CRMAPI.customerRevenueNote(revenue, true, this.obfuscateSalesFigures);
    },

    widgetSubtitle(widget) {
      if (widget.type === 'sales_trend') return 'Invoice revenue by month, ex GST';
      if (widget.type === 'task_board') return '';
      if (widget.type === 'top_products') return `Revenue ex GST by mapped product; expand to see the invoice items${this.notConvertedNote()}`;
      if (widget.type === 'top_customers') return `By invoice revenue, ex GST${this.notConvertedNote()}`;
      if (widget.kind === 'custom') return this.customWidgetSubtitle(widget);
      return '';
    },

    // Rankings add only base-currency revenue; say how many documents in other currencies they left out.
    notConvertedNote() {
      const count = Number(this.overview?.ranking_revenue?.not_converted || 0);
      if (!count) return '';
      return ` · ${count} ${count === 1 ? 'document' : 'documents'} in another currency not included`;
    },

    customWidgetSubtitle(widget) {
      const c = widget.config || {};
      const label = c.entity === 'products' ? 'Products' : (c.entity === 'customers_by_product' ? 'Customers by product' : 'Customers');
      const dir = c.entity === 'customers_by_product' ? 'Top' : ((c.direction || 'top') === 'bottom' ? 'Bottom' : 'Top');
      return `${dir} ${c.limit || 8} ${label} • Last ${c.periodN || 6} ${c.periodUnit || 'months'}`;
    },

    assigneeName(userId) {
      const user = this.operators.find((x) => x.id === userId);
      return user ? (user.display_name || user.email || 'Assigned') : 'Assigned';
    },

    loadSystemWidgetPrefs() {
      try {
        const raw = localStorage.getItem(SYSTEM_WIDGET_PREFS_KEY);
        if (!raw) return;
        const prefs = JSON.parse(raw) || {};
        const products = Number(prefs.top_products || 10);
        const customers = Number(prefs.top_customers || 10);
        this.systemWidgetLimits.top_products = Math.max(1, products);
        this.systemWidgetLimits.top_customers = Math.max(1, customers);
      } catch (_) {}
    },

    persistSystemWidgetPrefs() {
      try {
        localStorage.setItem(SYSTEM_WIDGET_PREFS_KEY, JSON.stringify(this.systemWidgetLimits));
      } catch (_) {}
    },

    maxSystemRows(type) {
      if (type === 'top_products') return (this.overview.top_products || []).length;
      if (type === 'top_customers') return (this.overview.top_customers || []).length;
      return 0;
    },

    isSystemExpanded(type) {
      const max = this.maxSystemRows(type);
      const limit = Number(this.systemWidgetLimits[type] || 10);
      return max > 10 && limit > 10;
    },

    systemLimitLabel(type) {
      const max = this.maxSystemRows(type);
      const limit = Number(this.systemWidgetLimits[type] || 10);
      if (max > 0 && limit >= max) return 'All';
      return String(limit);
    },

    systemRows(type) {
      const all = type === 'top_products' ? (this.overview.top_products || []) : (this.overview.top_customers || []);
      const max = all.length;
      if (!max) return [];
      const limit = Math.max(1, Number(this.systemWidgetLimits[type] || 10));
      if (limit >= max) return all;
      return all.slice(0, limit);
    },

    openTopNModal(type) {
      this.topNModalType = type;
      this.topNDraftValue = Number(this.systemWidgetLimits[type] || 10);
      this.showTopNModal = true;
    },

    closeTopNModal() {
      this.showTopNModal = false;
      this.topNModalType = '';
    },

    showAllTopN() {
      if (!this.topNModalType) return;
      this.topNDraftValue = this.maxSystemRows(this.topNModalType) || 10;
    },

    applyTopNModal() {
      if (!this.topNModalType) return;
      const max = this.maxSystemRows(this.topNModalType) || 10;
      const val = Math.max(1, Math.min(max, Number(this.topNDraftValue || 10)));
      this.systemWidgetLimits[this.topNModalType] = val;
      this.persistSystemWidgetPrefs();
      this.closeTopNModal();
    },

    collapseSystemRows(type) {
      this.systemWidgetLimits[type] = 10;
      this.persistSystemWidgetPrefs();
    },

    toggleProductDetails(name) {
      this.expandedProductName = this.expandedProductName === name ? null : name;
    },

    startWidgetDrag(widgetId) {
      const widget = this.widgetLayout.find((w) => w.id === widgetId);
      if (!widget || widget.locked) return;
      this.draggingWidgetId = widgetId;
      this.showGridGuide = true;
    },

    endWidgetDrag() {
      this.draggingWidgetId = null;
      this.showGridGuide = false;
    },

    dropWidget(targetId) {
      const srcId = this.draggingWidgetId;
      this.draggingWidgetId = null;
      this.showGridGuide = false;
      if (!srcId || srcId === targetId) return;
      const srcIndex = this.widgetLayout.findIndex((w) => w.id === srcId);
      const targetIndex = this.widgetLayout.findIndex((w) => w.id === targetId);
      if (srcIndex < 0 || targetIndex < 0) return;
      const [moved] = this.widgetLayout.splice(srcIndex, 1);
      this.widgetLayout.splice(targetIndex, 0, moved);
      this.persistWidgetLayout();
      this.$nextTick(() => this.drawAllCustomCharts());
    },

    beginWidgetResize(widgetId, evt) {
      const widget = this.widgetLayout.find((w) => w.id === widgetId);
      if (!widget || widget.locked) return;
      this.resizingWidgetId = widgetId;
      this.resizeStartX = this.pointerClientX(evt);
      this.resizeStartSize = widget.size === 'full' ? 'full' : 'half';
      this.showGridGuide = true;
      this._onResizeMove = this.onWidgetResizeMove.bind(this);
      this._onResizeEnd = this.endWidgetResize.bind(this);
      window.addEventListener('mousemove', this._onResizeMove);
      window.addEventListener('touchmove', this._onResizeMove, { passive: false });
      window.addEventListener('mouseup', this._onResizeEnd);
      window.addEventListener('touchend', this._onResizeEnd);
    },

    pointerClientX(evt) {
      if (evt && evt.touches && evt.touches.length) return evt.touches[0].clientX;
      if (evt && evt.changedTouches && evt.changedTouches.length) return evt.changedTouches[0].clientX;
      return evt?.clientX || 0;
    },

    onWidgetResizeMove(evt) {
      if (!this.resizingWidgetId) return;
      if (evt?.cancelable) evt.preventDefault();
      const widget = this.widgetLayout.find((w) => w.id === this.resizingWidgetId);
      if (!widget) return;
      const delta = this.pointerClientX(evt) - this.resizeStartX;
      if (delta > 32) widget.size = 'full';
      if (delta < -32) widget.size = 'half';
    },

    endWidgetResize() {
      if (!this.resizingWidgetId) return;
      this.resizingWidgetId = null;
      this.showGridGuide = false;
      window.removeEventListener('mousemove', this._onResizeMove);
      window.removeEventListener('touchmove', this._onResizeMove);
      window.removeEventListener('mouseup', this._onResizeEnd);
      window.removeEventListener('touchend', this._onResizeEnd);
      this.persistWidgetLayout();
      this.$nextTick(() => this.drawAllCustomCharts());
    },

    removeWidget(widgetId) {
      delete this.rankingNotes[widgetId];
      this.widgetLayout = this.widgetLayout.filter((w) => w.id !== widgetId);
      this.persistWidgetLayout();
    },

    openWidgetModal() {
      this.widgetDraft = {
        title: '',
        entity: 'customers',
        metric: 'revenue',
        direction: 'top',
        limit: 8,
        periodN: 6,
        periodUnit: 'months',
        viewMode: 'table',
      };
      this.widgetDraftNote = '';
      this.widgetDraftQuery = '';
      this.widgetDraftPreview = [];
      this.widgetDraftError = null;
      this.showWidgetModal = true;
    },

    closeWidgetModal() {
      this.showWidgetModal = false;
      this.widgetDraftLoading = false;
      this.widgetDraftError = null;
    },

    draftParams() {
      return {
        entity: this.widgetDraft.entity,
        direction: this.widgetDraft.entity === 'customers_by_product' ? 'top' : this.widgetDraft.direction,
        limit: this.widgetDraft.limit || 8,
        period_n: this.widgetDraft.periodN || 6,
        period_unit: this.widgetDraft.periodUnit || 'months',
      };
    },

    draftQuery() {
      return JSON.stringify([this.draftParams(), this.widgetDraft.metric]);
    },

    async previewWidget() {
      const query = this.draftQuery();
      this.widgetDraftQuery = '';
      this.widgetDraftPreview = [];
      this.widgetDraftNote = '';
      this.widgetDraftLoading = true;
      this.widgetDraftError = null;
      try {
        const data = await CRMAPI.getRankings(this.draftParams());
        if (query !== this.draftQuery()) return;
        this.widgetDraftQuery = query;
        this.widgetDraftNote = this.periodNote(this.widgetDraft.entity, data?.revenue);
        this.widgetDraftPreview = this.transformRows(this.widgetDraft, data?.rankings || []);
      } catch (e) {
        this.widgetDraftError = e.message || 'Failed to load preview.';
      } finally {
        this.widgetDraftLoading = false;
      }
    },

    transformRows(draft, rows) {
      if (draft.metric !== 'monthly_rate' || draft.entity !== 'customers') return rows;
      const months = draft.periodUnit === 'months' ? Math.max(1, Number(draft.periodN || 1))
        : draft.periodUnit === 'years' ? Math.max(1, Number(draft.periodN || 1) * 12)
          : draft.periodUnit === 'weeks' ? Math.max(1, Number(draft.periodN || 1) / 4.345)
            : Math.max(1, Number(draft.periodN || 1) / 30.4375);
      return rows.map((row) => ({ ...row, monthly_rate: Number(row.total || 0) / months }));
    },

    async createWidgetFromDraft() {
      if (!this.widgetDraft.title.trim()) return;
      if (this.widgetDraftQuery !== this.draftQuery()) await this.previewWidget();
      if (this.widgetDraftQuery !== this.draftQuery()) return;
      const id = `custom-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      const widget = {
        id,
        kind: 'custom',
        type: 'custom',
        title: this.widgetDraft.title.trim(),
        size: 'full',
        locked: false,
        viewMode: this.widgetDraft.viewMode === 'graph' ? 'graph' : 'table',
        config: { ...this.widgetDraft },
        rows: this.widgetDraftPreview.slice(),
      };
      this.rankingNotes[id] = this.widgetDraftNote;
      this.widgetLayout.push(widget);
      this.persistWidgetLayout();
      this.closeWidgetModal();
      await this.$nextTick();
      this.drawCustomChart(widget);
    },

    async refreshCustomWidgets() {
      const customs = this.widgetLayout.filter((w) => w.kind === 'custom');
      await Promise.all(customs.map(async (w) => {
        try {
          const data = await CRMAPI.getRankings({
            entity: w.config?.entity || 'customers',
            direction: (w.config?.entity === 'customers_by_product') ? 'top' : (w.config?.direction || 'top'),
            limit: w.config?.limit || 8,
            period_n: w.config?.periodN || 6,
            period_unit: w.config?.periodUnit || 'months',
          });
          this.rankingNotes[w.id] = this.periodNote(w.config?.entity, data?.revenue);
          w.rows = this.transformRows(w.config || {}, data?.rankings || []);
        } catch (_) {
          delete this.rankingNotes[w.id];
          w.rows = [];
        }
      }));
      this.persistWidgetLayout();
      this.$nextTick(() => this.drawAllCustomCharts());
    },

    drawSalesChart() {
      const canvas = this.$root.querySelector('#crmOverviewSalesChart');
      if (!canvas || !this.chartData.length) return;
      const mode = this.chartMode === 'line' ? 'line' : 'bar';
      this.drawSeriesChart(
        canvas,
        this.chartData.map((row) => ({ xLabel: this.monthLabel(row.month), yValue: Number(row.total || 0) })),
        { mode, showValueLabels: mode === 'bar', maxLabels: 12 },
      );
    },

    drawAllCustomCharts() {
      this.widgetLayout.filter((w) => w.kind === 'custom').forEach((w) => this.drawCustomChart(w));
    },

    drawCustomChart(widget) {
      if (!widget || widget.viewMode !== 'graph' || !widget.rows?.length) return;
      const canvas = this.$root.querySelector(`#${CSS.escape(`customWidgetChart-${widget.id}`)}`);
      if (!canvas) return;
      this.drawSeriesChart(
        canvas,
        widget.rows.map((row) => ({ xLabel: this.customRowLabel(widget, row), yValue: Number(this.customRowValue(widget, row) || 0) })),
        { mode: 'bar', showValueLabels: false, maxLabels: 8 },
      );
    },

    customCol1Label(widget) {
      if (widget.config?.entity === 'products') return 'Product';
      if (widget.config?.entity === 'customers_by_product') return 'Customer · Product';
      return 'Customer';
    },

    customRowLabel(widget, row) {
      const entity = widget.config?.entity;
      if (entity === 'products') return row.description || row.item_code || 'Unknown product';
      if (entity === 'customers_by_product') {
        const product = row.description || row.item_code || 'Unknown product';
        const customer = row.contact_name || 'Unknown customer';
        return `${product} · ${customer}`;
      }
      return row.contact_name || 'Unknown customer';
    },

    customRowCount(widget, row) {
      const entity = widget.config?.entity;
      if (entity === 'products' || entity === 'customers_by_product') return this.formatNumber(row.total_qty || 0);
      return row.invoice_count || 0;
    },

    customRowValue(widget, row) {
      const entity = widget.config?.entity;
      if (widget.config?.metric === 'monthly_rate') return row.monthly_rate || 0;
      if (entity === 'products') return row.total_revenue || 0;
      if (entity === 'customers_by_product') return row.total_revenue || 0;
      return row.total || 0;
    },

    previewRowLabel(row) {
      if (row.contact_name && (row.description || row.item_code)) {
        const product = row.description || row.item_code || 'Product';
        return `${product} · ${row.contact_name}`;
      }
      return row.contact_name || row.description || row.item_code || '—';
    },

    previewRowCount(row) {
      if (row.total_qty != null) return this.formatNumber(row.total_qty);
      return row.invoice_count || 0;
    },

    previewRowValue(row) {
      return row.monthly_rate || row.total_revenue || row.top_customer_revenue || row.total || 0;
    },

    drawSeriesChart(canvas, rows, opts = {}) {
      const dpr = window.devicePixelRatio || 1;
      const rect = canvas.parentElement.getBoundingClientRect();
      if (!this.$root.isConnected) return;
      this.chartResizeObserver?.observe(canvas.parentElement);
      if (!rect.width) return;
      const W = rect.width;
      const H = Number(canvas.style.height?.replace('px', '') || 220);
      canvas.width = W * dpr;
      canvas.height = H * dpr;
      canvas.style.width = `${W}px`;
      canvas.style.height = `${H}px`;

      const ctx = canvas.getContext('2d');
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, W, H);

      const tokens = getComputedStyle(canvas);
      const textColor = tokens.getPropertyValue('--ui-text-muted').trim() || '#6b7280';
      const gridColor = tokens.getPropertyValue('--ui-border').trim() || '#dce4e9';
      const accent = tokens.getPropertyValue('--ui-accent').trim() || '#0f766e';
      const accentLine = accent;
      const pad = { top: 16, right: 16, bottom: 38, left: 58 };
      const chartW = W - pad.left - pad.right;
      const chartH = H - pad.top - pad.bottom;
      const values = rows.map((r) => r.yValue || 0);
      const maxVal = Math.max(...values, 1) * 1.15;

      ctx.font = '11px -apple-system, system-ui, sans-serif';
      ctx.fillStyle = textColor;
      ctx.textAlign = 'right';
      for (let i = 0; i <= 4; i++) {
        const y = pad.top + chartH - (i / 4) * chartH;
        const val = (i / 4) * maxVal;
        ctx.strokeStyle = gridColor;
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(pad.left + chartW, y);
        ctx.stroke();
        ctx.fillText(this.shortCurrency(val), pad.left - 6, y + 4);
      }

      if (opts.mode === 'line') {
        const stepX = rows.length <= 1 ? chartW : (chartW / (rows.length - 1));
        const points = rows.map((row, idx) => ({ x: pad.left + idx * stepX, y: pad.top + chartH - ((row.yValue || 0) / maxVal) * chartH, row }));
        ctx.strokeStyle = accentLine;
        ctx.lineWidth = 2;
        ctx.beginPath();
        points.forEach((pt, idx) => { if (idx === 0) ctx.moveTo(pt.x, pt.y); else ctx.lineTo(pt.x, pt.y); });
        ctx.stroke();
        points.forEach((pt, idx) => {
          ctx.fillStyle = '#ffffff';
          ctx.strokeStyle = accentLine;
          ctx.lineWidth = 2;
          ctx.beginPath();
          ctx.arc(pt.x, pt.y, 3.5, 0, Math.PI * 2);
          ctx.fill();
          ctx.stroke();
          if (idx % Math.ceil(rows.length / (opts.maxLabels || 12)) === 0 || idx === rows.length - 1) {
            ctx.fillStyle = textColor;
            ctx.textAlign = 'center';
            ctx.font = '10px -apple-system, system-ui, sans-serif';
            this.drawWrappedXAxisLabel(ctx, String(pt.row.xLabel || ''), pt.x, pad.top + chartH + 14, Math.max(52, stepX - 4), 10, 2);
          }
        });
        return;
      }

      const gap = rows.length > 8 ? 6 : 10;
      const barW = Math.max(8, (chartW - gap * (rows.length - 1)) / Math.max(rows.length, 1));
      rows.forEach((row, idx) => {
        const barH = ((row.yValue || 0) / maxVal) * chartH;
        const x = pad.left + idx * (barW + gap);
        const y = pad.top + chartH - barH;
        ctx.fillStyle = accent;
        ctx.fillRect(x, y, barW, barH);
        ctx.fillStyle = textColor;
        ctx.textAlign = 'center';
        ctx.font = '10px -apple-system, system-ui, sans-serif';
        this.drawWrappedXAxisLabel(ctx, String(row.xLabel || ''), x + barW / 2, pad.top + chartH + 14, Math.max(56, barW + gap - 2), 10, 3);
        // Narrow bars keep their value in short form ($10.8K) rather than losing it.
        if (opts.showValueLabels && barW >= 34) {
          ctx.fillStyle = tokens.getPropertyValue('--ui-text').trim() || textColor;
          ctx.font = '10px -apple-system, system-ui, sans-serif';
          const label = barW >= 75 ? this.formatCurrency2(row.yValue || 0) : this.formatCurrencyShort(row.yValue || 0);
          ctx.fillText(label, x + barW / 2, Math.max(pad.top + 10, y - 6));
        }
      });
    },

    monthLabel(month) {
      if (!month) return '';
      const [year, monthNumber] = month.split('-');
      const names = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
      return `${names[Number(monthNumber) - 1] || monthNumber} ${year.slice(2)}`;
    },

    shortCurrency(value) {
      if (this.obfuscateSalesFigures) return '*****';
      if (value >= 1000000) return `$${(value / 1000000).toFixed(1)}M`;
      if (value >= 1000) return `$${(value / 1000).toFixed(0)}k`;
      return `$${Number(value || 0).toFixed(0)}`;
    },

    formatCurrencyShort(value) {
      if (this.obfuscateSalesFigures) return '*****';
      return new Intl.NumberFormat('en-NZ', { style: 'currency', currency: 'NZD', notation: 'compact', maximumFractionDigits: 1 }).format(value);
    },

    formatCurrency2(value) {
      if (this.obfuscateSalesFigures) return '*****';
      if (value == null) return '—';
      return new Intl.NumberFormat('en-NZ', { style: 'currency', currency: 'NZD', minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(value);
    },

    formatPercent(value) {
      if (value == null) return '—';
      return `${value > 0 ? '+' : ''}${value}%`;
    },

    formatNumber(value) {
      if (value == null) return '—';
      return new Intl.NumberFormat('en-NZ', { maximumFractionDigits: 2 }).format(value);
    },

    formatInvoiceCurrency(value, code = 'NZD') {
      if (this.obfuscateSalesFigures) return '*****';
      if (value == null) return '—';
      return new Intl.NumberFormat('en-NZ', { style: 'currency', currency: code || 'NZD', minimumFractionDigits: 2 }).format(value);
    },

    formatInvoiceDate(value) {
      if (!value) return '—';
      const dt = new Date(value + (String(value).includes('T') ? '' : 'T00:00:00'));
      if (Number.isNaN(dt.getTime())) return '—';
      return dt.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' });
    },

    notCounted(inv) { return notCountedWords(inv); },
    invoiceBadgeClass(status) {
      const s = String(status || '').toLowerCase();
      return {
        paid: 'crm-badge--paid',
        authorised: 'crm-badge--authorised',
        draft: 'crm-badge--draft',
        voided: 'crm-badge--voided',
        deleted: 'crm-badge--deleted',
      }[s] || 'crm-badge--draft';
    },

    async viewInvoice(inv) {
      if (!inv?.id) return;
      try {
        const data = await CRMAPI.getInvoiceViewUrl(inv.id);
        const url = data?.view_url;
        if (!url) throw new Error('Xero did not return an online invoice URL.');
        window.open(url, '_blank', 'noopener,noreferrer');
      } catch (e) {
        this.error = e.message || 'Failed to open invoice in Xero.';
      }
    },

    async downloadInvoice(inv) {
      if (!inv?.id || this.invoiceDownloadId) return;
      this.invoiceDownloadId = inv.id;
      try {
        const blob = await this.fetchInvoicePdfBlob(inv.id);
        const objectUrl = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = objectUrl;
        a.download = `${inv.invoice_number || inv.id || 'invoice'}.pdf`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(objectUrl);
      } catch (e) {
        this.error = e.message || 'Failed to download invoice PDF.';
      } finally {
        this.invoiceDownloadId = null;
      }
    },

    async fetchInvoicePdfBlob(invoiceId) {
      const res = await fetch(CRMAPI.invoicePdfUrl(invoiceId), { credentials: 'same-origin' });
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
        const data = JSON.parse(await blob.text());
        msg = data?.message || data?.error || msg;
      } catch (_) {}
      throw new Error(msg);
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
      if (lines.length && words.length > 1 && lines.length === maxLines) {
        const idx = lines.length - 1;
        if (ctx.measureText(lines[idx]).width > maxWidth) {
          while (lines[idx].length > 1 && ctx.measureText(`${lines[idx]}…`).width > maxWidth) {
            lines[idx] = lines[idx].slice(0, -1);
          }
          lines[idx] = `${lines[idx]}…`;
        }
      }
      lines.forEach((ln, i) => {
        ctx.fillText(ln, centerX, topY + (i * lineHeight));
      });
    },

    priorityClass(priority) {
      return { high: 'crm-badge--high', medium: 'crm-badge--medium', low: 'crm-badge--low' }[priority] || '';
    },
  };
}
