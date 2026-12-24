/**
 * Node unit tests for the CRM customer page's Edit details form.
 * Run: node --test tests/js/crm-customer-detail.test.js
 *
 * customer-detail.js declares a global `crmCustomerDetail()` Alpine factory, loaded here into a
 * vm sandbox with a stub CRMAPI. Bug under test: the edit form is in the page from the start
 * (hidden with x-show), so Alpine evaluates `editForm.addresses[kind].line1` for both address
 * types on load. The initial form was `{}`, so every customer page threw "Cannot read properties
 * of undefined (reading 'POBOX')" -- the same fault MR !538 fixes on the customers list.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const vm = require('node:vm');
const { localIsoDate } = require('./local-date.js');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', '..', 'app', 'features', 'crm', 'frontend', 'js', 'customer-detail.js'),
  'utf8'
);
const TEMPLATE = fs.readFileSync(
  path.join(__dirname, '..', '..', 'app', 'features', 'crm', 'frontend', 'templates', 'crm', 'customer_detail.html'),
  'utf8'
);

function makePage() {
  const context = vm.createContext({ CRMAPI: {}, document: { getElementById: () => null }, window: { localIsoDate }, console });
  vm.runInContext(SRC, context);
  const page = context.crmCustomerDetail('contact-1');
  page.$nextTick = (fn) => fn && fn();
  return page;
}

test('every field the hidden edit form binds to exists before Edit details is pressed', () => {
  const page = makePage();
  // Read the bindings from the template itself, so a field added there is checked too.
  const bindings = [...TEMPLATE.matchAll(/x-model="(editForm\.[^"]+)"/g)].map((m) => m[1]);
  assert.ok(bindings.length >= 10, 'expected the edit form bindings in the template');
  for (const kind of ['POBOX', 'STREET']) {
    for (const binding of bindings) {
      const expr = binding.replace('[kind]', `.${kind}`);
      const value = vm.runInNewContext(expr, { editForm: page.editForm });
      assert.equal(value, '', expr);
    }
  }
});

test('Edit details still fills the form from the customer', () => {
  const page = makePage();
  page.customer = {
    name: 'Harbour Spirits Co.',
    email_address: 'orders@harbour.example',
    addresses: [{ type: 'STREET', line1: '1 Quay St', city: 'Wellington' }],
  };
  page.startEdit();
  assert.equal(page.editForm.name, 'Harbour Spirits Co.');
  assert.equal(page.editForm.addresses.STREET.line1, '1 Quay St');
  assert.equal(page.editForm.addresses.POBOX.line1, '');
});

test('Invoices tab fetches paginated history instead of stopping at five recent invoices', async () => {
  const calls = [];
  const invoices = Array.from({ length: 25 }, (_, i) => ({ id: `invoice-${i + 1}` }));
  const context = vm.createContext({ CRMAPI: {
    getCustomerInvoices: async (_id, params) => {
      calls.push(params);
      return { invoices: params.page === 1 ? invoices : [{ id: 'invoice-26' }], page: params.page, total: 26 };
    },
  }, document: { getElementById: () => null }, window: { localIsoDate }, console });
  vm.runInContext(SRC, context);
  const detail = context.crmCustomerDetail('contact-1');
  detail.$nextTick = (fn) => fn && fn();
  detail.recentInvoices = [{ id: 'recent-1', date: '2025-01-01', status: 'PAID' }];
  detail.setTab('invoices');
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(detail.invoiceTotal, 26);
  assert.equal(detail.invoices.length, 25);
  assert.equal(detail.lastOrder.id, 'recent-1');
  await detail.loadInvoices(2);
  assert.equal(detail.invoices[0].id, 'invoice-26');
  assert.equal(detail.lastOrder.id, 'recent-1');
  assert.equal(calls.length, 2);
  assert.equal(calls[0].page_size, 25);
  assert.equal(detail.invoiceRangeLabel, 'Showing 26–26 of 26 invoices');
  assert.equal(detail.invoicePageLabel, 'Page 2 of 2');
  assert.match(TEMPLATE, /x-text="invoiceRangeLabel"/);
  assert.match(TEMPLATE, /x-text="invoicePageLabel"/);
});

// --- CRM-INVOICE-UX (founder, 2026-12-08): the New invoice sheet is draft only and always shows its totals ---

function makeInvoicePage({ fail = [], alert = null } = {}) {
  const sent = [];
  let uuids = 0;
  const context = vm.createContext({
    CRMAPI: {
      createCustomerInvoice: async (id, body, key) => {
        sent.push({ id, body, key });
        const error = fail.shift();
        if (error) throw error;
        return {};
      },
    },
    crypto: { randomUUID: () => `uuid-${++uuids}` },
    document: { getElementById: () => null, querySelector: () => null },
    window: { dispatchEvent: () => {}, localIsoDate },
    CustomEvent: class { constructor(name) { this.type = name; } },
    alert: alert || ((message) => { throw new Error(`unexpected alert: ${message}`); }),
    console,
  });
  vm.runInContext(SRC, context);
  const page = context.crmCustomerDetail('contact-1');
  page.$nextTick = (fn) => fn && fn();
  page.$root = { querySelector: () => null }; // the sheet's own elements: none in these tests
  page.applyInvoiceDueDateDefault = async () => {};
  page.loadInvoices = async () => {};
  return { page, sent };
}

test('the invoice sent to Xero carries no status: biz-e only ever creates drafts', async () => {
  const { page, sent } = makeInvoicePage();
  page.resetInvoiceForm();
  Object.assign(page.invoiceForm.line_items[0], { description: 'Harbour Gin 700 mL', quantity: 2, unit_amount: 42.5 });

  await page.submitInvoice();

  assert.equal(sent.length, 1);
  assert.equal('invoice_status' in sent[0].body, false);
  assert.equal(
    JSON.stringify(sent[0].body.line_items.map((l) => [l.description, l.quantity, l.unit_amount])),
    JSON.stringify([['Harbour Gin 700 mL', 2, 42.5]]),
  );
  // The sheet offers no status choice, and its button says what happens.
  assert.doesNotMatch(TEMPLATE, /invoice_status|Create & Authorise|value="AUTHORISED"/);
  assert.match(TEMPLATE, /'Save draft'/);
});

test('the sheet totals every line as it is typed, with GST only where the tax rate is known', () => {
  const { page } = makeInvoicePage();
  page.resetInvoiceForm();
  page.addInvoiceLine();
  page.addInvoiceLine();
  const [gin, freight, stand] = page.invoiceForm.line_items;
  Object.assign(gin, { description: 'Harbour Gin', quantity: 24, unit_amount: 42.5, tax_type: 'OUTPUT2' });
  Object.assign(freight, { description: 'Freight', quantity: 1, unit_amount: 35, tax_type: 'NONE' });
  Object.assign(stand, { description: 'Tasting stand', quantity: 1, unit_amount: 120 });

  assert.equal(page.invoiceLineAmount(gin), 1020);
  assert.equal(page.invoiceLineTaxLabel(gin), '+ GST');
  assert.equal(page.invoiceLineTaxLabel(freight), 'No GST');
  assert.equal(page.invoiceLineTaxLabel(stand), '');
  assert.equal(page.previewInvoiceTotal, 1175);
  assert.equal(page.previewInvoiceGstTotal, 153);
  assert.equal(page.previewInvoiceGrandTotal, 1328);
  assert.equal(page.invoiceHasUnknownTax, true); // the stand has no rate here: the note says Xero decides
  assert.equal(page.invoiceLineCountLabel, '3 lines');
});

test('removing a line keeps the other lines with their own keys and values', () => {
  const { page } = makeInvoicePage();
  page.resetInvoiceForm();
  page.addInvoiceLine();
  page.addInvoiceLine();
  page.invoiceForm.line_items.forEach((row, n) => { row.description = `Line ${n + 1}`; });
  const keys = page.invoiceForm.line_items.map((row) => row.key);
  assert.equal(new Set(keys).size, 3);

  page.removeInvoiceLine(1);

  assert.equal(
    JSON.stringify(page.invoiceForm.line_items.map((row) => [row.key, row.description])),
    JSON.stringify([[keys[0], 'Line 1'], [keys[2], 'Line 3']]),
  );
  page.removeInvoiceLine(0);
  page.removeInvoiceLine(0);
  assert.equal(page.invoiceForm.line_items.length, 1, 'the last line is replaced by a blank one, never none');
  assert.equal(page.invoiceForm.line_items[0].description, '');
});

test('there is no way to authorise an invoice from the customer page', () => {
  const { page } = makeInvoicePage();
  assert.equal(typeof page.authoriseInvoice, 'undefined');
  assert.equal(typeof page.canAuthoriseInvoice, 'undefined');
  assert.doesNotMatch(TEMPLATE, /authoriseInvoice|canAuthoriseInvoice/);
});

test('an open invoice line reads as one sentence on a phone', () => {
  const { page } = makeInvoicePage();
  assert.equal(
    page.lineItemSummary({ quantity: '24.0000', unit_amount: 42.5, item_code: 'HG-700', tax_type: 'OUTPUT2' }, 'NZD'),
    '24 × $42.50 · HG-700 · GST 15%',
  );
  assert.equal(page.taxTypeLabel('SOMETHINGNEW'), 'SOMETHINGNEW');
  assert.equal(page.taxTypeLabel(null), '—');
});

// --- !848 review: a resubmit after a lost reply must reach the server as the same request ---

test('every submit of one opened invoice sheet sends the same Idempotency-Key; a new sheet gets a new one', async () => {
  const alerts = [];
  const lost = new Error('Xero could not be reached. Try again in a moment.');
  const { page, sent } = makeInvoicePage({ fail: [lost], alert: (m) => alerts.push(m) });
  page.lineItemOptions = [{ description: 'Harbour Gin 700 mL' }];
  await page.openInvoiceModal();
  Object.assign(page.invoiceForm.line_items[0], { description: 'Harbour Gin 700 mL', quantity: 2, unit_amount: 42.5 });

  await page.submitInvoice(); // the reply is lost: the sheet stays open with the same form
  assert.deepEqual(alerts, [lost.message]);
  assert.equal(page.showInvoiceModal, true);
  await page.submitInvoice(); // the person presses Save draft again
  assert.equal(sent.length, 2);
  assert.ok(sent[0].key, 'the create carries an Idempotency-Key');
  assert.equal(sent[1].key, sent[0].key, 'a resubmit of the same sheet is the same request');
  assert.equal(page.showInvoiceModal, false);

  await page.openInvoiceModal();
  Object.assign(page.invoiceForm.line_items[0], { description: 'Harbour Gin 700 mL', quantity: 1, unit_amount: 42.5 });
  await page.submitInvoice();
  assert.equal(sent.length, 3);
  assert.notEqual(sent[2].key, sent[0].key, 'a newly opened sheet is a new invoice');
});
