/**
 * Node unit tests for the credit note sheet (SALES-NX-CREDIT-UI).
 * Run: node --test tests/js/crm-credit-note-sheet.test.js
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const vm = require('node:vm');

const DIR = path.join(__dirname, '..', '..', 'app', 'features', 'crm', 'frontend', 'js');
const load = (name) => fs.readFileSync(path.join(DIR, name), 'utf8');

const LINES = [
  { product_mapping_id: 'm1', description: 'Gin', quantity: 6, unit_amount: 40, tax_type: 'GST15' },
  { product_mapping_id: 'm1', description: 'Gin, extra', quantity: 4, unit_amount: 38, tax_type: 'GST15' },
  { product_mapping_id: null, description: 'Freight', quantity: 1, unit_amount: 18.5, tax_type: 'NONE' },
];
const INVOICE = { id: 'i', invoice_number: 'BZ-0001', status: 'AUTHORISED', date: '2026-12-01', total: 469.3, amount_due: 469.3, line_items: LINES };

function sheet({ invoice = INVOICE, credits = [], credit = null, settings = { gst_registered: true }, api = {} } = {}) {
  class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } }
  const context = vm.createContext({
    CRMAPI: api, CustomEvent, Intl, setTimeout, clearTimeout, crypto: require('node:crypto').webcrypto,
    window: { dispatchEvent() {}, confirm: () => true }, document: { activeElement: null },
  });
  vm.runInContext(load('invoice-sheet.js') + '\n' + load('credit-note-sheet.js'), context);
  const s = context.crmCreditNoteSheet();
  s.$nextTick = (fn) => fn();
  s.$root = { dataset: { canRecord: 'true', canApprove: 'true' }, querySelector: () => ({ focus() {} }) };
  s.init();
  s.open({ invoice, credits, settings, credit });
  return s;
}
const rows = (s) => s.form.rows.map((r) => [r.description, r.left, r.quantity]);
const credited = (status, quantity) => ({ status, total: quantity * 46, line_items: [{ product_mapping_id: 'm1', description: 'Gin', quantity }] });

test('what is left to credit counts approved credits of a product across its lines, and no drafts', () => {
  const s = sheet({ credits: [credited('AUTHORISED', 7), credited('DRAFT', 2), credited('VOIDED', 1)] });
  assert.deepEqual(rows(s), [['Gin', 0, ''], ['Gin, extra', 3, ''], ['Freight', 1, '']]);
  assert.equal(s.leftToCredit, 147.3);
  s.creditEverything();
  assert.deepEqual(rows(s).map((r) => r[2]), ['', '3', '1']);
  assert.equal(s.total, 149.6);  // 3 x 38 + GST, and freight with none
  assert.match(s.problem()[0], /^Only \$147\.30 is left/);
});

test('a saved draft opens on the lines it credits, and anything else as its own amount with its quantity', () => {
  const credit = { id: 'c', status: 'DRAFT', date: '2026-12-05', line_items: [
    { product_mapping_id: 'm1', description: 'Gin, extra', quantity: 2, unit_amount: 38, gst: true },
    { product_mapping_id: null, description: 'Broken corks', quantity: 3, unit_amount: 1.5, gst: false },
  ] };
  const s = sheet({ credit });
  assert.equal(s.mode, 'view');
  s.write();
  assert.deepEqual(rows(s).map((r) => r[2]), ['', '2', '', '3']);
  assert.equal(s.extraRows[0].counted, true);
  assert.equal(s.total, 91.9);
});

test('the approve question uses each line’s GST choice and the registration as it is now', async () => {
  const credit = { id: 'c', status: 'DRAFT', total: 100, line_items: [{ line_amount: 100, tax_amount: 0, gst: true }, { line_amount: 10, tax_amount: 0, gst: false }] };
  const now = (gst_registered) => ({ getInvoiceSettings: async () => ({ settings: { gst_registered } }) });
  const on = sheet({ credit, settings: { gst_registered: false }, api: now(true) });
  await on.ask('approve');
  assert.match(on.confirmText, /credits \$125\.00\. \$344\.30 will be left to pay/);
  const off = sheet({ credit, api: now(false) });
  await off.ask('approve');
  assert.match(off.confirmText, /credits \$110\.00\./);
});
