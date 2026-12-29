/**
 * Node unit tests for the Invoice items section of Sales settings (SALES-NX-ITEMS).
 * Run: node --test tests/js/crm-invoice-items.test.js
 *
 * configuration.js declares a global `crmConfiguration()` Alpine factory; it is loaded into a vm
 * sandbox with a stub CRMAPI that records what the page sends.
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

const SEEN_EDITS = fs.readFileSync(path.join(__dirname, '..', '..', 'app', 'ui', 'shared', 'seen-edits.js'), 'utf8');

function makePage(overrides = {}) {
  const calls = { created: [], updated: [], deleted: [] };
  const CRMAPI = {
    ensureBackButton() {},
    async createInvoiceItem(body) {
      calls.created.push(body);
      return { item: { id: 'new', archived: false, invoice_count: 0, ...body } };
    },
    async updateInvoiceItem(id, body) {
      calls.updated.push([id, body]);
      return { item: { id, code: 'WG700', archived: false, invoice_count: 2, ...body } };
    },
    async deleteInvoiceItem(id) {
      calls.deleted.push(id);
      return overrides.deleteResult || { deleted: true, archived: false, item: null };
    },
    async getProductMappings() {
      return { product_mappings: [] };
    },
    ...overrides.api,
  };
  const context = vm.createContext({ CRMAPI, window: {}, document: { getElementById: () => null }, console });
  vm.runInContext(SEEN_EDITS, context);
  context.BizeEdits = context.window.BizeEdits;
  vm.runInContext(SRC, context);
  const page = context.crmConfiguration();
  page.$nextTick = (fn) => fn();
  return { page, calls };
}

const GIN = {
  id: 'i1',
  code: 'WG700',
  description: 'Wildflower Gin 700ml',
  unit_price: '69.00',
  gst: true,
  product_mapping_id: 'm1',
  product_name: 'Wildflower Gin',
  archived: false,
  invoice_count: 2,
};

test('a new item is sent with its product as a mapping or, for an unmapped final product, its output', async () => {
  const { page, calls } = makePage();
  page.openItemDialog();
  Object.assign(page.itemDraft, { code: ' KG500 ', description: 'Kawakawa Gin', unit_price: '55', gst: false, product_key: 'o:out-9' });
  await page.saveItem();
  assert.deepEqual(JSON.parse(JSON.stringify(calls.created[0])), {
    code: 'KG500',
    description: 'Kawakawa Gin',
    unit_price: '55',
    gst: false,
    product: { source_output_id: 'out-9' },
  });
  assert.equal(page.showItemDialog, false);

  page.openItemDialog();
  Object.assign(page.itemDraft, { code: 'A', description: 'B', unit_price: '1', product_key: 'm:m1' });
  await page.saveItem();
  assert.deepEqual(JSON.parse(JSON.stringify(calls.created[1].product)), { product_mapping_id: 'm1' });

  page.openItemDialog();
  Object.assign(page.itemDraft, { code: 'F', description: 'Freight', unit_price: '12.5', product_key: '' });
  await page.saveItem();
  assert.equal(calls.created[2].product, null, 'no product is an explicit null');
});

test('an edit leaves the product out unless it changed, so a product since turned off is kept', async () => {
  const { page, calls } = makePage();
  page.items = [GIN];
  page.openItemDialog(GIN);
  page.itemDraft.unit_price = '72.00';
  await page.saveItem();
  assert.equal(calls.updated[0][0], 'i1');
  assert.equal('product' in calls.updated[0][1], false);

  page.openItemDialog(GIN);
  page.itemDraft.product_key = '';
  await page.saveItem();
  assert.equal(calls.updated[1][1].product, null);
});

// ── an edit saves only what changed, and only on the item it was made on (EDIT-FORMS-INVOICE-ITEMS) ──
function editing(now) {
  const sent = [];
  const { page } = makePage({ api: {
    async updateInvoiceItem(id, body) {
      sent.push(JSON.parse(JSON.stringify(body)));
      if (body.seen.updated_at !== now.updated_at) throw Object.assign(new Error('Someone changed it.'), { status: 409, body: { code: 'changed_elsewhere' } });
      return { item: now };
    },
    async getInvoiceItems() { return { items: [now] }; },
    async getMappingSuggestions() { return { suggestions: [] }; },
  } });
  page.items = [{ ...GIN, updated_at: 't1' }];
  page.openItemDialog(page.items[0]);
  return { page, sent };
}

test('an edit sends only what changed and the item it was made on, and nothing when nothing did', async () => {
  const now = { ...GIN, updated_at: 't1' };
  const { page, sent } = editing(now);
  await page.saveItem();
  assert.deepEqual([sent.length, page.showItemDialog, page.savingItem], [0, false, false]);
  page.openItemDialog(now);
  Object.assign(page.itemDraft, { gst: false, product_key: 'o:out-9' });
  await page.saveItem();
  assert.deepEqual(sent, [{ gst: false, product: { source_output_id: 'out-9' }, seen: { updated_at: 't1' } }]);
});

test('changes to different fields are both kept, once the person has seen theirs', async () => {
  const { page, sent } = editing({ ...GIN, updated_at: 't2', unit_price: '80.00', gst: false });
  page.itemDraft.description = 'Gin';
  await page.saveItem();
  assert.equal(page.itemError, 'Someone changed the price and GST while you had it open. Nothing was saved. What you typed is still here. Check the item, then save again.');
  assert.deepEqual([page.showItemDialog, page.itemDraft.description, page.itemDraft.unit_price, page.itemDraft.gst], [true, 'Gin', '80.00', false]);
  await page.saveItem();
  assert.deepEqual(sent[1], { description: 'Gin', seen: { updated_at: 't2' } });
  assert.equal(page.showItemDialog, false);
});

test('a price changed by both is said, and so is an item archived meanwhile', async () => {
  const { page, sent } = editing({ ...GIN, updated_at: 't2', unit_price: '80.00', archived: true });
  page.itemDraft.unit_price = '72.00';
  await page.saveItem();
  assert.equal(page.itemError, 'Someone changed the price while you had it open. Nothing was saved. Their price is $80.00. '
    + 'It is archived now, so new invoices can’t use it. Save again to use your price, or cancel to keep theirs.');
  assert.deepEqual([page.itemDraft.unit_price, page.items[0].unit_price], ['72.00', '80.00']);
  await page.saveItem();
  assert.deepEqual(sent[1], { unit_price: '72.00', seen: { updated_at: 't2' } });
});

test('the product in the form is always one the picker shows', async () => {
  const { page } = makePage();
  page.loading = false;
  const shown = () => [...page.keptProduct, ...page.mappedProducts, ...page.unmappedProducts].filter((p) => p.key === page.itemDraft.product_key).map((p) => p.label);
  page.mappings = [{ id: 'm1', biz_e_product_name: 'Gin', is_active: false }, { id: 'm6', biz_e_product_name: 'Rum', biz_e_source_output_id: 'out-9', units_per_line: 6 }];
  page.finalProducts = [{ source_output_id: 'out-9', name: 'Rum' }];
  page.openItemDialog({ ...GIN, product_mapping_id: 'm1' });
  assert.deepEqual(shown(), ['Gin (turned off)']);
  page.itemDraft.product_key = 'o:out-9'; // picked before somebody set it up by the case
  assert.deepEqual([shown(), page.setUpSince('o:out-9')], [['Rum'], 'o:out-9']);
  page.mappings.push({ id: 'm9', biz_e_product_name: 'Rum', biz_e_source_output_id: 'out-9', units_per_line: 1 });
  assert.equal(page.setUpSince('o:out-9'), 'm:m9');
  page.itemDraft.product_key = '';
  assert.deepEqual(page.keptProduct.length, 0);
});

test('an incomplete item cannot be saved', async () => {
  const { page, calls } = makePage();
  page.openItemDialog();
  Object.assign(page.itemDraft, { code: 'X', description: '  ', unit_price: '1' });
  assert.equal(page.itemDraftComplete, false);
  Object.assign(page.itemDraft, { description: 'ok', unit_price: '-1' });
  assert.equal(page.itemDraftComplete, false);
  await page.saveItem();
  assert.equal(calls.created.length, 0);
});

test('removing an item on invoices archives it in the list; an unused one disappears', async () => {
  const archived = { ...GIN, archived: true };
  const { page } = makePage({ deleteResult: { deleted: false, archived: true, item: archived } });
  page.items = [GIN];
  page.openItemDialog(GIN);
  await page.confirmDeleteItem();
  assert.equal(page.activeItems.length, 0);
  assert.equal(page.archivedItems.length, 1);
  assert.match(page.itemNote, /Archived WG700/);

  const second = makePage();
  second.page.items = [{ ...GIN, invoice_count: 0 }];
  second.page.openItemDialog(second.page.items[0]);
  await second.page.confirmDeleteItem();
  assert.equal(second.page.items.length, 0);
});

test('products to pick are told apart and final products already mapped are not offered twice', () => {
  const { page } = makePage();
  page.mappings = [
    { id: 'm1', biz_e_product_name: 'Wildflower Gin', biz_e_source_output_id: 'out-1', units_per_line: 1, is_active: true },
    { id: 'm2', biz_e_product_name: 'Wildflower Gin', biz_e_source_output_id: 'out-1', units_per_line: 6, is_active: true },
    { id: 'm3', biz_e_product_name: 'Old Tom', biz_e_source_output_id: 'out-3', units_per_line: 1, is_active: false },
  ];
  page.finalProducts = [
    { name: 'Wildflower Gin', source_output_id: 'out-1' },
    { name: 'Old Tom', source_output_id: 'out-3' },
    { name: 'Kawakawa Gin', source_output_id: 'out-4', source_step_name: 'Bottling' },
    { name: 'Kawakawa Gin', source_output_id: 'out-5', source_step_name: 'Gift pack' },
    { name: 'No output yet', source_output_id: null },
  ];
  assert.deepEqual(
    JSON.parse(JSON.stringify(page.mappedProducts)),
    [
      { key: 'm:m2', label: 'Wildflower Gin (6 per line)' },
      { key: 'm:m1', label: 'Wildflower Gin (single)' },
    ]
  );
  assert.deepEqual(
    JSON.parse(JSON.stringify(page.unmappedProducts)).map((p) => p.label),
    ['Kawakawa Gin (Bottling)', 'Kawakawa Gin (Gift pack)', 'Old Tom'],
    'an inactive mapping does not hide its product; same names get their step'
  );
});

test('the list filters by code, description or product, and prices show in dollars', () => {
  const { page } = makePage();
  page.items = [GIN, { ...GIN, id: 'i2', code: 'FREIGHT', description: 'Courier', product_name: null }];
  page.itemQuery = 'wildflower';
  assert.deepEqual(page.shownItems.map((i) => i.code), ['WG700']);
  page.itemQuery = 'fre';
  assert.deepEqual(page.shownItems.map((i) => i.code), ['FREIGHT']);
  assert.equal(page.money('69.00'), '$69.00');
  assert.equal(page.money('1234.5'), '$1,234.50');
  assert.equal(page.money('0.0125'), '$0.0125');
  assert.equal(page.invoiceWords(1), '1 invoice');
});
