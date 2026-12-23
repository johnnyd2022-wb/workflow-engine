/* CRM API Client — mirrors CoreAPI conventions */
window.CRMAPI = (function () {

  function csrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.getAttribute('content') || '';
  }

  function requestBody(body) {
    if (body == null) return undefined;
    if (typeof body === 'string' || body instanceof FormData) return body;
    return JSON.stringify(body);
  }

  async function request(endpoint, options = {}) {
    const method = (options.method || 'GET').toUpperCase();
    const mutating = ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method);
    // A FormData body (a file upload) lets the browser set the multipart Content-Type and boundary.
    const multipart = options.body instanceof FormData;
    const headers = { ...(multipart ? {} : { 'Content-Type': 'application/json' }), ...(options.headers || {}) };
    if (mutating) headers['X-CSRFToken'] = csrfToken();

    const res = await fetch(`/api/crm${endpoint}`, {
      ...options,
      method,
      headers,
      body: requestBody(options.body),
    });

    if (!res.ok) {
      let errMsg = `HTTP ${res.status}`;
      let body = null;
      try { body = await res.json(); errMsg = body.error || body.message || errMsg; } catch (_) {}
      const err = new Error(errMsg);
      err.status = res.status;
      err.body = body;
      throw err;
    }

    return res.json();
  }

  async function orgRequest(endpoint, options = {}) {
    const method = (options.method || 'GET').toUpperCase();
    const mutating = ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method);
    const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
    if (mutating) headers['X-CSRFToken'] = csrfToken();

    const res = await fetch(`/org${endpoint}`, {
      ...options,
      method,
      headers,
      body: options.body != null ? (typeof options.body === 'string' ? options.body : JSON.stringify(options.body)) : undefined,
    });

    if (!res.ok) {
      let errMsg = `HTTP ${res.status}`;
      try { const e = await res.json(); errMsg = e.error || e.message || errMsg; } catch (_) {}
      const err = new Error(errMsg);
      err.status = res.status;
      throw err;
    }

    return res.json();
  }

  function navigate(path) {
    if (window.htmx && typeof window.htmx.ajax === 'function') {
      window.htmx.ajax('GET', path, {
        target: '#page-content',
        swap: 'innerHTML',
        select: '#page-content',
        pushURL: true,
      });
      return;
    }
    window.location.href = path;
  }

  // ── Xero ──────────────────────────────────────────────────────
  async function getXeroStatus() { return request('/xero/status'); }
  async function getXeroAuthUrl() {
    const nonce = `t=${Date.now()}`;
    return request(`/xero/auth-url?${nonce}`, { cache: 'no-store' });
  }
  async function triggerSync()   { return request('/xero/sync', { method: 'POST', body: {} }); }
  async function disconnectXero(){ return request('/xero/disconnect', { method: 'POST', body: {} }); }

  // ── Customers ─────────────────────────────────────────────────
  async function getCustomers(params = {}) {
    const qs = new URLSearchParams(params).toString();
    return request(`/customers${qs ? '?' + qs : ''}`);
  }
  async function getCustomer(id) { return request(`/customers/${id}`); }
  // Contacts created and edited in Biz-E, and their sync to Xero.
  async function createCustomer(data) { return request('/customers', { method: 'POST', body: data }); }
  async function importCustomers(text, format, commit = false) {
    return request('/customers/import', { method: 'POST', body: { text, format, commit } });
  }
  async function updateCustomer(id, data) { return request(`/customers/${id}`, { method: 'PATCH', body: data }); }
  async function setCustomerXeroSync(id, choice) { return request(`/customers/${id}/xero-sync`, { method: 'PUT', body: { sync_to_xero: choice } }); }
  async function retryCustomerXeroSync(id) { return request(`/customers/${id}/xero-sync/retry`, { method: 'POST' }); }
  async function getContactSyncSettings() { return request('/contact-sync-settings'); }
  async function updateContactSyncSettings(enabled) { return request('/contact-sync-settings', { method: 'PUT', body: { sync_contacts_to_xero: enabled } }); }
  async function getCustomerInvoices(contactId, params = {}) {
    const qs = new URLSearchParams(params).toString();
    return request(`/customers/${contactId}/invoices${qs ? '?' + qs : ''}`);
  }
  async function getOrgInvoices(params = {}) {
    const qs = new URLSearchParams(params).toString();
    return request(`/invoices${qs ? '?' + qs : ''}`);
  }
  async function getCustomerLineItemOptions(contactId) {
    return request(`/customers/${contactId}/line-item-descriptions`);
  }
  async function getOrgLineItemOptions() {
    return request('/line-item-descriptions');
  }
  async function getCustomerLineItemPricing(contactId, params = {}) {
    const qs = new URLSearchParams(params).toString();
    return request(`/customers/${contactId}/line-item-pricing${qs ? '?' + qs : ''}`);
  }
  async function getCustomerInvoiceDefaults(contactId, params = {}) {
    const qs = new URLSearchParams(params).toString();
    return request(`/customers/${contactId}/invoice-defaults${qs ? '?' + qs : ''}`);
  }
  async function getCustomerAnalytics(contactId, params = {}) {
    const qs = new URLSearchParams(params).toString();
    return request(`/customers/${contactId}/analytics${qs ? '?' + qs : ''}`);
  }
  // idempotencyKey is required by the server: one per invoice, the same on every retry of it.
  async function createCustomerInvoice(contactId, data, idempotencyKey) {
    if (!idempotencyKey) throw new Error('createCustomerInvoice needs an idempotency key');
    return request(`/customers/${contactId}/invoices`, {
      method: 'POST', body: data, headers: { 'Idempotency-Key': idempotencyKey },
    });
  }
  // ── Biz-E invoices, and where new ones are issued ─────────────
  async function searchInvoices(params = {}) {
    const qs = new URLSearchParams(params).toString();
    return request(`/invoices/search${qs ? '?' + qs : ''}`);
  }
  async function getInvoice(invoiceId) { return request(`/invoices/${invoiceId}`); }
  async function updateInvoice(invoiceId, data, idempotencyKey) {
    return request(`/invoices/${invoiceId}`, { method: 'PATCH', body: data, headers: { 'Idempotency-Key': idempotencyKey } });
  }
  async function deleteInvoice(invoiceId) { return request(`/invoices/${invoiceId}`, { method: 'DELETE' }); }
  // action: 'approve', 'void' or 'mark-paid'
  async function invoiceAction(invoiceId, action, data, idempotencyKey) {
    return request(`/invoices/${invoiceId}/${action}`, { method: 'POST', body: data || {}, headers: { 'Idempotency-Key': idempotencyKey } });
  }
  // Credit notes against a Biz-E invoice. action: 'approve' or 'void'
  async function getInvoiceCreditNotes(invoiceId) { return request(`/invoices/${invoiceId}/credit-notes`); }
  async function createCreditNote(invoiceId, data, idempotencyKey) {
    return request(`/invoices/${invoiceId}/credit-notes`, { method: 'POST', body: data, headers: { 'Idempotency-Key': idempotencyKey } });
  }
  async function updateCreditNote(noteId, data, idempotencyKey) {
    return request(`/credit-notes/${noteId}`, { method: 'PATCH', body: data, headers: { 'Idempotency-Key': idempotencyKey } });
  }
  async function deleteCreditNote(noteId) { return request(`/credit-notes/${noteId}`, { method: 'DELETE' }); }
  // `data` can carry {shown}: what the approve question was built from, refused (409) if it has changed.
  async function creditNoteAction(noteId, action, idempotencyKey, data = {}) {
    return request(`/credit-notes/${noteId}/${action}`, { method: 'POST', body: data, headers: { 'Idempotency-Key': idempotencyKey } });
  }
  async function getInvoiceDestination(customerId) {
    return request(`/invoice-destination${customerId ? '?customer_id=' + encodeURIComponent(customerId) : ''}`);
  }
  async function setInvoiceDestination(choice) {
    return request('/invoice-destination', { method: 'PUT', body: { issue_invoices_in: choice } });
  }
  async function getInvoiceViewUrl(invoiceId) {
    return request(`/invoices/${invoiceId}/view-url`);
  }
  function creditNotePdfUrl(creditNoteId) {
    return `/api/crm/credit-notes/${encodeURIComponent(creditNoteId)}/pdf`;
  }
  function invoicePdfUrl(invoiceId, inline = false) {
    const qs = inline ? '?inline=1' : '';
    return `/api/crm/invoices/${encodeURIComponent(invoiceId)}/pdf${qs}`;
  }

  // ── Invoice details (who Biz-E invoices are from) ─────────────
  async function getInvoiceSettings() { return request('/invoice-settings'); }
  async function updateInvoiceSettings(data) { return request('/invoice-settings', { method: 'PUT', body: data }); }
  // The logo goes as multipart: request() leaves the Content-Type to the browser for FormData.
  async function uploadInvoiceLogo(file) {
    const form = new FormData();
    form.append('logo', file);
    return request('/invoice-settings/logo', { method: 'PUT', body: form });
  }
  async function deleteInvoiceLogo() { return request('/invoice-settings/logo', { method: 'DELETE' }); }

  // ── Notes ─────────────────────────────────────────────────────
  async function createNote(contactId, content) {
    return request(`/customers/${contactId}/notes`, { method: 'POST', body: { content } });
  }
  async function updateNote(noteId, content) {
    return request(`/notes/${noteId}`, { method: 'PUT', body: { content } });
  }
  async function deleteNote(noteId) {
    return request(`/notes/${noteId}`, { method: 'DELETE' });
  }

  // ── Tasks ─────────────────────────────────────────────────────
  async function getTasks(params = {}) {
    const qs = new URLSearchParams(params).toString();
    return request(`/tasks${qs ? '?' + qs : ''}`);
  }
  async function createTask(data)       { return request('/tasks', { method: 'POST', body: data }); }
  async function updateTask(id, data)   { return request(`/tasks/${id}`, { method: 'PUT', body: data }); }
  async function deleteTask(id)         { return request(`/tasks/${id}`, { method: 'DELETE' }); }
  async function getTaskLanes()         { return request('/tasks/lanes'); }
  async function createTaskLane(data)   { return request('/tasks/lanes', { method: 'POST', body: data }); }
  async function updateTaskLane(id, data) { return request(`/tasks/lanes/${id}`, { method: 'PUT', body: data }); }
  async function reorderTaskLanes(laneIds) { return request('/tasks/lanes/order', { method: 'PUT', body: { lane_ids: laneIds } }); }
  async function deleteTaskLane(id)     { return request(`/tasks/lanes/${id}`, { method: 'DELETE' }); }
  async function assignTaskLane(id, laneId) { return request(`/tasks/${id}/lane`, { method: 'PUT', body: { lane_id: laneId } }); }

  // ── Analytics ─────────────────────────────────────────────────
  // A signed net amount, including credits. It is never a customer or a ranked row.
  function customerRevenueNote(revenue, period = false, masked = false) {
    const unmatched = revenue?.without_customer;
    const total = Number(unmatched?.total);
    if (!Number.isFinite(total)) return '';
    const missing = Number(unmatched.not_converted || 0) + Number(unmatched.ex_gst_unknown || 0);
    const scope = period ? 'this period' : 'all time';
    const omitted = missing > 0
      ? `No matching customer for ${missing} ${missing === 1 ? 'document' : 'documents'} omitted from totals (${scope}).`
      : '';
    if (total === 0) return omitted;
    const currency = unmatched.currency || revenue.currency || 'NZD';
    const amount = masked ? '*****' : new Intl.NumberFormat('en-NZ', {
      style: 'currency', currency, minimumFractionDigits: 2, maximumFractionDigits: 2,
    }).format(total);
    const kind = masked ? 'sales and credits' : total < 0 ? 'net credits' : 'sales';
    const note = `Rankings exclude ${amount} ex GST in ${kind} with no matching customer (${scope}).`;
    return omitted ? `${note} ${omitted}` : note;
  }

  async function getMonthlySales(months = 12) { return request(`/analytics/monthly-sales?months=${months}`); }
  async function getCustomerBreakdown(topN = 20) { return request(`/analytics/customer-breakdown?top_n=${topN}`); }
  async function getProductSalesByStore(startDate, endDate) {
    const qs = new URLSearchParams({ start_date: startDate, end_date: endDate });
    return request(`/analytics/product-sales-by-store?${qs}`);
  }
  async function getRankings(params = {}) {
    const qs = new URLSearchParams(params).toString();
    return request(`/analytics/rankings${qs ? '?' + qs : ''}`);
  }
  async function getChurnRisk() { return request('/analytics/churn-risk'); }
  async function getCustomerContact() { return request('/analytics/customer-contact'); }
  async function getOverview() { return request('/overview'); }
  async function getPendingReturns(page = 1) { return request(`/returns/pending?page=${page}&page_size=25`); }
  async function recordCreditNoteLineNoReturn(creditNoteId, lineId, note) {
    return request(`/credit-notes/${encodeURIComponent(creditNoteId)}/lines/${encodeURIComponent(lineId)}/no-return`, {
      method: 'POST', body: { note },
    });
  }
  async function recordCustomerReturn(data, idempotencyKey) {
    const headers = idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {};
    return request('/returns', { method: 'POST', body: data, headers });
  }
  async function getReturnPlaces() { return request('/returns/places'); }
  async function getCustomerReturns(contactId) { return request(`/returns?contact_id=${encodeURIComponent(contactId)}`); }
  async function getReturnableSaleLines(xeroInvoiceId) { return request(`/invoices/${encodeURIComponent(xeroInvoiceId)}/returnable`); }
  async function getTraceabilityConfig() { return request('/traceability-config'); }
  async function updateTraceabilityConfig(data) { return request('/traceability-config', { method: 'PUT', body: data }); }
  async function getOrgUsers() { return orgRequest('/users'); }

  // ── Product Mappings ──────────────────────────────────────────
  async function getProductMappings()         { return request('/product-mappings'); }
  async function getFinalProducts()           { return request('/final-products'); }
  async function getMappingSuggestions()      { return request('/product-mappings/suggestions'); }
  async function createProductMapping(data)   { return request('/product-mappings', { method: 'POST', body: data }); }
  async function createProductMappings(data)  { return request('/product-mappings/bulk', { method: 'POST', body: data }); }
  async function updateProductMapping(id, data){ return request(`/product-mappings/${id}`, { method: 'PUT', body: data }); }
  async function deleteProductMapping(id)     { return request(`/product-mappings/${id}`, { method: 'DELETE' }); }
  // Invoice items (Sales settings): code, description, unit price, GST, optional product.
  async function getInvoiceItems(includeArchived = false) { return request(`/invoice-items${includeArchived ? '?include_archived=1' : ''}`); }
  async function createInvoiceItem(data)      { return request('/invoice-items', { method: 'POST', body: data }); }
  async function updateInvoiceItem(id, data)  { return request(`/invoice-items/${id}`, { method: 'PATCH', body: data }); }
  async function deleteInvoiceItem(id)        { return request(`/invoice-items/${id}`, { method: 'DELETE' }); }

  return {
    request, csrfToken, navigate,
    getXeroStatus, getXeroAuthUrl, triggerSync, disconnectXero,
    getCustomers, getCustomer, createCustomer, importCustomers, updateCustomer, setCustomerXeroSync, retryCustomerXeroSync, getContactSyncSettings, updateContactSyncSettings, getCustomerInvoices, getOrgInvoices, getCustomerLineItemOptions, getOrgLineItemOptions, getCustomerLineItemPricing, getCustomerInvoiceDefaults, getCustomerAnalytics, createCustomerInvoice, getInvoiceViewUrl, invoicePdfUrl,
    searchInvoices, getInvoice, updateInvoice, deleteInvoice, invoiceAction, getInvoiceDestination, setInvoiceDestination,
    getInvoiceCreditNotes, createCreditNote, updateCreditNote, deleteCreditNote, creditNoteAction, creditNotePdfUrl,
    getInvoiceSettings, updateInvoiceSettings, uploadInvoiceLogo, deleteInvoiceLogo,
    createNote, updateNote, deleteNote,
    getTasks, createTask, updateTask, deleteTask, getTaskLanes, createTaskLane, updateTaskLane, reorderTaskLanes, deleteTaskLane, assignTaskLane,
    customerRevenueNote, getMonthlySales, getCustomerBreakdown, getProductSalesByStore, getRankings, getChurnRisk, getCustomerContact, getOverview, getPendingReturns, recordCreditNoteLineNoReturn, recordCustomerReturn, getReturnPlaces, getCustomerReturns, getReturnableSaleLines, getTraceabilityConfig, updateTraceabilityConfig, getOrgUsers,
    getProductMappings, getMappingSuggestions, getFinalProducts, createProductMapping, createProductMappings, updateProductMapping, deleteProductMapping,
    getInvoiceItems, createInvoiceItem, updateInvoiceItem, deleteInvoiceItem,
  };
})();

/* Why the totals leave a Xero sale out (its `overlap`). Empty when it counts. */
function notCountedWords(sale) {
  return {
    pending: 'Not counted: may be in biz-e',
    duplicate: 'Not counted: also in biz-e',
    earlier: 'Not counted: before the start date',
  }[sale?.overlap] || '';
}
