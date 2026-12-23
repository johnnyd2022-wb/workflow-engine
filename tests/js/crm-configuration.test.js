/**
 * Node unit tests for the CRM configuration page's Product Mappings form.
 * Run: node --test tests/js/crm-configuration.test.js
 *
 * configuration.js declares a global `crmConfiguration()` Alpine factory, so it is loaded into a
 * vm sandbox with a stub CRMAPI. Bug under test: "Save mappings" appeared to do nothing when the
 * user had typed a phrase but not clicked "Add to review" first (the button was disabled until a
 * mapping was queued), and failures surfaced in a banner at the top of the page, out of view.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const vm = require('node:vm');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', '..', 'app', 'features', 'crm', 'frontend', 'js', 'configuration.js'),
  'utf8'
);

function makePage({ createProductMappings, updateTraceabilityConfig } = {}) {
  const calls = { created: [], traceConfig: [] };
  const CRMAPI = {
    ensureBackButton() {},
    createProductMappings:
      createProductMappings ||
      (async (body) => {
        calls.created.push(body);
        return { product_mappings: body.mappings.map((m, i) => ({ id: `m${i}`, ...m })) };
      }),
    updateTraceabilityConfig:
      updateTraceabilityConfig ||
      (async (body) => {
        calls.traceConfig.push(body);
        return { matching_strategy: 'fifo', matching_key: 'batch_id', manual_review_days: 7, ...body };
      }),
  };
  const context = vm.createContext({ CRMAPI, window: {}, console });
  vm.runInContext(SRC, context);
  const page = context.crmConfiguration();
  page.finalProducts = [{ name: 'Wildflower - final product', source_output_id: 'out-1' }];
  return { page, calls };
}

function fillDraft(page, overrides = {}) {
  page.mappingDraft = {
    product_key: 'out-1||Wildflower - final product',
    xero_description_pattern: 'Wildflower',
    match_type: 'contains',
    notes: '',
    ...overrides,
  };
}

test('Save mappings with a completed draft and nothing queued saves the draft instead of doing nothing', async () => {
  const { page, calls } = makePage();
  fillDraft(page);

  await page.saveMappings();

  assert.equal(calls.created.length, 1, 'the draft mapping must be posted');
  assert.equal(calls.created[0].mappings[0].xero_description_pattern, 'Wildflower');
  assert.equal(calls.created[0].mappings[0].match_type, 'contains');
  assert.equal(page.mappings.length, 1);
  assert.equal(page.pendingMappings.length, 0);
  assert.equal(page.mappingDraft.xero_description_pattern, '', 'form is cleared after a save');
});

test('Save mappings is enabled for a complete draft or a non-empty review list, and only then', () => {
  const { page } = makePage();
  assert.equal(page.canSaveMappings, false, 'empty form has nothing to save');

  fillDraft(page, { xero_description_pattern: '   ' });
  assert.equal(page.canSaveMappings, false, 'a blank phrase is not saveable');

  fillDraft(page);
  assert.equal(page.canSaveMappings, true);

  page.mappingDraft = { product_key: '', xero_description_pattern: '', match_type: 'exact', notes: '' };
  page.pendingMappings = [{ biz_e_product_name: 'x', xero_description_pattern: 'y', match_type: 'exact' }];
  assert.equal(page.canSaveMappings, true, 'queued mappings alone are saveable');
});

test('a phrase differing only in case is treated as a duplicate and reported next to the form', () => {
  const { page } = makePage();
  fillDraft(page, { xero_description_pattern: 'Wildflower' });
  page.queueMapping();
  fillDraft(page, { xero_description_pattern: 'wildflower' });
  page.queueMapping();

  assert.equal(page.pendingMappings.length, 1, 'the server rejects case-insensitive duplicates, so the UI must too');
  assert.match(page.mappingError, /already/i);
});

test('a duplicate draft blocks Save mappings without posting anything', async () => {
  const { page, calls } = makePage();
  page.mappings = [
    { id: 'existing', biz_e_product_name: 'Wildflower - final product', xero_description_pattern: 'Wildflower' },
  ];
  fillDraft(page, { xero_description_pattern: 'WILDFLOWER' });

  await page.saveMappings();

  assert.equal(calls.created.length, 0);
  assert.match(page.mappingError, /already/i);
});

test('a failed save is reported next to the form and keeps the draft so it can be retried', async () => {
  const { page } = makePage({
    createProductMappings: async () => {
      throw new Error('This mapping already exists');
    },
  });
  fillDraft(page);

  await page.saveMappings();

  assert.equal(page.mappingError, 'This mapping already exists');
  assert.equal(page.savingMapping, false);
  assert.equal(page.pendingMappings.length, 1, 'the queued mapping is kept for a retry');
});

test('saving a partial-match mapping turns off exact-only matching first', async () => {
  const { page, calls } = makePage();
  page.traceConfig.strict = true;
  fillDraft(page);

  await page.saveMappings();

  assert.equal(calls.traceConfig.length, 1);
  assert.equal(calls.traceConfig[0].strict_mapping, false);
  assert.equal(calls.created.length, 1);
});

test('a successful save clears any earlier mapping error', async () => {
  const { page } = makePage();
  page.mappingError = 'stale';
  fillDraft(page);

  await page.saveMappings();

  assert.equal(page.mappingError, null);
});

test('saving configuration sends the tenant sales-figure obfuscation preference', async () => {
  const { page, calls } = makePage();
  page.traceConfig.obfuscate_sales_figures = true;

  await page.saveTraceConfig();

  assert.equal(calls.traceConfig.length, 1);
  assert.equal(calls.traceConfig[0].obfuscate_sales_figures, true);
  assert.equal(page.traceConfig.obfuscate_sales_figures, true);
});

// The sync route answers 200 with ok:false when part of a sync failed (the rest is kept); the
// page used to read only the counts, so a sync that half-failed looked like a clean one.
// "Sync now" and what a failed sync says moved to the shared Xero sync line (XERO-BG-SYNC):
// tests/js/xero-sync-status.test.js keeps those guarantees. The "Sales matched" note stays here, read
// from the last sync the worker ran.
function makeStatusPage(status) {
  const CRMAPI = {
    ensureBackButton() {},
    getXeroStatus: async () => status,
  };
  const context = vm.createContext({ CRMAPI, window: {}, console });
  vm.runInContext(SRC, context);
  return context.crmConfiguration();
}

test('the last sync\'s matching counts show as "Sales matched" and refresh when a sync lands', async () => {
  const page = makeStatusPage({
    connected: true,
    sync: { last_result: { sales_allocated: 3, sales_unmapped: 2, sales_insufficient_stock: 1 } },
  });
  await page.afterXeroSync();
  assert.equal(page.syncSummary.allocated, 3);
  assert.equal(page.syncSummary.unmapped, 2);
  assert.equal(page.syncSummary.insufficientStock, 1);
});

test('before any sync there is no "Sales matched" note', async () => {
  const page = makeStatusPage({ connected: true, sync: { last_result: null } });
  await page.afterXeroSync();
  assert.equal(page.syncSummary, null);
});

// Each Save on Sales settings used to send the whole form; one section's Save now sends the saved
// settings with only that section's draft on top.
test('saving one section leaves another section\'s unsaved draft out of the request', async () => {
  const { page, calls } = makePage();
  ['matching', 'revenue', 'tasks'].forEach((name) => page.resetDraft(name));
  page.draft.revenue.target = '42000';
  page.draft.tasks.archive_days = 14;

  assert.equal(await page.saveSection('tasks'), true);

  assert.equal(calls.traceConfig.length, 1);
  assert.equal(calls.traceConfig[0].task_done_archive_days, 14);
  assert.equal(calls.traceConfig[0].revenue_baseline_target_mtd, null);
  assert.equal(page.draft.revenue.target, '42000');
  assert.deepEqual([...page.dirtySections], ['revenue']);
});

test('discarding a section puts its draft back to what is saved', () => {
  const { page } = makePage();
  page.resetDraft('tasks');
  page.draft.tasks.archive_days = 30;
  assert.equal(page.isDirty('tasks'), true);
  page.discard('tasks');
  assert.equal(page.isDirty('tasks'), false);
  assert.equal(page.draft.tasks.archive_days, 7);
});

// The page can be used before its settings arrive. A tick made while they load used to be
// overwritten by the answer, and Save then sent the opposite of what the person chose.
function deferred() {
  const d = {};
  d.promise = new Promise((resolve, reject) => Object.assign(d, { resolve, reject }));
  return d;
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

function makeLoadingPage({ invoiceDetails = false, ...overrides } = {}) {
  const sent = { contactSync: [], traceConfig: [], invoice: [] };
  const CRMAPI = {
    getXeroStatus: async () => ({ connected: true }),
    getProductMappings: async () => ({ product_mappings: [] }),
    getFinalProducts: async () => ({ final_products: [] }),
    getOrgLineItemOptions: async () => ({ line_item_options: [] }),
    getInvoiceItems: async () => ({ items: [] }),
    getTraceabilityConfig: async () => ({
      matching_strategy: 'manual', manual_review_days: 21, strict_mapping: false,
      task_done_archive_days: 30, revenue_baseline_target_mtd: 5000, obfuscate_sales_figures: true,
    }),
    getContactSyncSettings: async () => ({ sync_contacts_to_xero: false }),
    getInvoiceSettings: async () => ({ settings: { legal_name: 'Saved Ltd', gst_registered: false, number_prefix: 'BZ-', next_number: 4 } }),
    updateContactSyncSettings: async (on) => { sent.contactSync.push(on); return { sync_contacts_to_xero: on }; },
    updateTraceabilityConfig: async (body) => { sent.traceConfig.push(body); return body; },
    updateInvoiceSettings: async (body) => { sent.invoice.push(body); return { settings: body }; },
    ...overrides,
  };
  const context = vm.createContext({
    CRMAPI, console, URLSearchParams, window: { location: { search: '' } },
  });
  vm.runInContext(SRC, context);
  const page = context.crmConfiguration();
  page.$el = { dataset: { invoiceDetails: String(invoiceDetails) } };
  return { page, sent };
}

for (const when of ['before', 'after']) {
  test(`a customer-sync tick made while loading is what Save sends, pressed ${when} the answer arrives`, async () => {
    const answer = deferred();
    const { page, sent } = makeLoadingPage({ getContactSyncSettings: () => answer.promise });
    const loaded = page.init();
    await settle();
    page.draft.customers.sync = true;

    let saved;
    if (when === 'before') {
      saved = page.saveSection('customers');
      await settle();
      assert.deepEqual(sent.contactSync, [], 'nothing is sent until the saved setting is known');
    }
    answer.resolve({ sync_contacts_to_xero: false });
    await loaded;
    if (when === 'after') saved = page.saveSection('customers');

    assert.equal(await saved, true);
    assert.deepEqual(sent.contactSync, [true]);
    assert.equal(page.draft.customers.sync, true);
  });
}

test('sales settings saved while loading keep every saved value the person did not change', async () => {
  const answer = deferred();
  const { page, sent } = makeLoadingPage({ getTraceabilityConfig: () => answer.promise });
  const loaded = page.init();
  await settle();
  page.draft.tasks.archive_days = 14;
  const saved = page.saveSection('tasks');
  await settle();
  assert.deepEqual(sent.traceConfig, []);
  answer.resolve({
    matching_strategy: 'manual', manual_review_days: 21, strict_mapping: false,
    task_done_archive_days: 30, revenue_baseline_target_mtd: 5000, obfuscate_sales_figures: true,
  });
  await loaded;

  assert.equal(await saved, true);
  const [body] = sent.traceConfig;
  assert.equal(body.task_done_archive_days, 14);
  assert.equal(body.matching_strategy, 'manual');
  assert.equal(body.manual_review_days, 21);
  assert.equal(body.strict_mapping, false);
  assert.equal(body.revenue_baseline_target_mtd, 5000);
  assert.equal(body.obfuscate_sales_figures, true);
  assert.equal(page.draft.matching.mode, 'manual', 'untouched sections show what is saved');
});

test('invoice details typed while loading are kept and the rest filled in', async () => {
  const answer = deferred();
  const { page, sent } = makeLoadingPage({ invoiceDetails: true, getInvoiceSettings: () => answer.promise });
  const loaded = page.init();
  await settle();
  page.draft.invoice.phone = '03 555 0100';
  const saved = page.saveSection('invoice');
  await settle();
  assert.deepEqual(sent.invoice, []);
  answer.resolve({ settings: { legal_name: 'Saved Ltd', gst_registered: false, number_prefix: 'BZ-', next_number: 4 } });
  await loaded;

  assert.equal(await saved, true);
  assert.equal(sent.invoice[0].phone, '03 555 0100');
  assert.equal(sent.invoice[0].legal_name, 'Saved Ltd', 'a saved detail is never blanked');
  assert.equal('next_number' in sent.invoice[0], false);
});

test('a section whose settings could not load is not saved over, and saves once they load', async () => {
  let down = true;
  const { page, sent } = makeLoadingPage({
    getContactSyncSettings: async () => {
      if (down) throw new Error('503');
      return { sync_contacts_to_xero: true };
    },
  });
  await page.init();
  assert.equal(await page.saveSection('customers'), false);
  assert.deepEqual(sent.contactSync, []);
  assert.match(page.sectionError.customers, /Nothing was saved/);
  assert.equal(page.saving.customers, false);

  down = false;
  assert.equal(await page.saveSection('customers'), true);
  assert.deepEqual(sent.contactSync, [true], 'the untouched box takes the saved setting, never the default');
});

// --- Xero codes that are also an invoice item's code (SALES-NX-MAPPING) ---

function suggestion(overrides = {}) {
  return {
    item_code: 'WG700', item_description: 'Gin', archived: false, xero_descriptions: ['Gin, case'], invoice_count: 2,
    status: 'ready', product_mapping_id: 'm1', product_name: 'Wildflower', source_output_id: 'out-1', units_per_line: 6,
    ...overrides,
  };
}

function makeMappingPage(api = {}) {
  const context = vm.createContext({
    CRMAPI: { getMappingSuggestions: async () => ({ suggestions: [suggestion()] }), ...api }, window: {}, console,
  });
  vm.runInContext(SRC, context);
  return context.crmConfiguration();
}

test('accepting a suggestion adds an exact mapping for the code at the bottles shown', async () => {
  const sent = [];
  const page = makeMappingPage({
    createProductMapping: async (body) => { sent.push(body); return { product_mapping: { id: 'new', ...body } }; },
  });
  await page.loadSuggestions();
  const [row] = page.suggestions;
  row.units = '';
  await page.acceptSuggestion(row);
  assert.equal(sent.length, 0, 'no bottles, nothing sent');
  row.units = '12';
  await page.acceptSuggestion(row);
  assert.equal(sent[0].xero_description_pattern, 'WG700');
  assert.equal(sent[0].match_type, 'exact');
  assert.equal(sent[0].biz_e_source_output_id, 'out-1');
  assert.equal(sent[0].units_per_line, 12);
  assert.equal(page.suggestions.length, 0);
  assert.equal(page.mappings[0].id, 'new');
});

test('a refused suggestion stays with the reason beside it', async () => {
  const page = makeMappingPage({ createProductMapping: async () => { throw new Error('Already matched to Vodka.'); } });
  await page.loadSuggestions();
  await page.acceptSuggestion(page.suggestions[0]);
  assert.equal(page.suggestions[0].error, 'Already matched to Vodka.');
  assert.equal(page.acceptingCode, null);
});

test('a mapping that is on invoices offers turning off instead of deleting', async () => {
  const inUse = Object.assign(new Error('in use'), { body: { code: 'mapping_in_use' } });
  const sent = [];
  const page = makeMappingPage({
    deleteProductMapping: async () => { throw inUse; },
    updateProductMapping: async (id, body) => { sent.push([id, body.is_active]); return {}; },
  });
  page.mappings = [{ id: 'm1', biz_e_product_name: 'Wildflower', is_active: true, invoice_item_codes: [] }];
  page.openDeleteMappingModal(page.mappings[0]);
  assert.equal(page.mustTurnOff, false);
  await page.confirmDeleteMapping();
  assert.equal(page.showDeleteMappingModal, true);
  assert.equal(page.mustTurnOff, true);
  await page.turnOffMapping();
  assert.deepEqual(sent, [['m1', false]]);
  assert.equal(page.showDeleteMappingModal, false);
  assert.equal(page.mappingState(page.mappings[0]), 'Off');
});
