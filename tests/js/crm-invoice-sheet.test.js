/**
 * Node unit tests for the invoice sheet and the Invoices page (SALES-NX-INVOICE-UI).
 * Run: node --test tests/js/crm-invoice-sheet.test.js
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const vm = require('node:vm');

const DIR = path.join(__dirname, '..', '..', 'app', 'features', 'crm', 'frontend', 'js');
const load = (name) => fs.readFileSync(path.join(DIR, name), 'utf8');

function sandbox(api = {}) {
  const events = [];
  const window = {
    location: { search: '', assign: (url) => events.push(['go', url]) },
    dispatchEvent: (e) => events.push([e.type, e.detail]),
    confirm: () => true,
  };
  class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } }
  const context = vm.createContext({
    CRMAPI: api, window, CustomEvent, URLSearchParams, console, setTimeout, clearTimeout, Intl,
    crypto: require('node:crypto').webcrypto, document: { activeElement: null, body: { style: {} } },
  });
  vm.runInContext(load('invoice-sheet.js') + '\n' + load('invoices.js'), context);
  return { context, events };
}

const LINE = { key: 'a', id: null, item_id: '', description: 'Gin', quantity: '2', unit_amount: '10', gst: true };

function sheet(api) {
  const { context, events } = sandbox(api);
  const s = context.crmInvoiceSheet();
  const focused = [];
  s.$nextTick = (fn) => fn();
  s.$root = { querySelector: (sel) => ({ focus: () => focused.push(sel) }), dataset: {} };
  s.init();
  s.form = { customer: { id: 'c1', name: 'Bar' }, invoice_date: '2026-12-23', due_date: '', reference: '', lines: [{ ...LINE }] };
  s.where = 'bize';
  s.mode = 'edit';
  return { s, focused, events, context };
}

test('money rounds half up to the cent, as the server does', () => {
  const { context } = sandbox();
  assert.equal(context.invoiceCents(1.005), 1.01);
  assert.equal(context.invoiceCents(0.15 * 0.1), 0.02);
  assert.equal(context.invoiceCents(''), 0);
});

test('an unpaid invoice is overdue the day after it was due, not on the day', () => {
  const { context } = sandbox();
  const inv = { status: 'AUTHORISED', due_date: '2026-12-23', amount_due: 5 };
  assert.equal(context.invoiceStatusWords(inv, '2026-12-23'), 'Awaiting payment');
  assert.equal(context.invoiceStatusWords(inv, '2026-12-24'), 'Overdue');
  assert.equal(context.invoiceStatusWords({ ...inv, amount_due: 0 }, '2026-12-24'), 'Awaiting payment');
});

test('a line with something missing is refused, and the cursor goes to it', async () => {
  let sent = 0;
  const { s, focused } = sheet({ createCustomerInvoice: async () => { sent += 1; } });
  s.form.lines.push({ ...LINE, key: 'b', description: ' ' });
  await s.save();
  assert.equal(s.error, 'Line 2 needs a description.');
  assert.deepEqual(focused, ['[data-line="b"] [data-field="desc"]']);
  s.form.lines[1].description = 'Freight';
  s.form.lines[1].quantity = '0';
  await s.save();
  assert.equal(s.error, 'Line 2 needs a quantity above 0.');
  assert.equal(sent, 0);
});

test('an untouched line is left out of what is sent, and Biz-E is named as the destination', async () => {
  const sent = [];
  const { s, events } = sheet({
    createCustomerInvoice: async (id, body) => { sent.push([id, body]); return { invoice: { id: 'i1', status: 'DRAFT' } }; },
  });
  s.form.lines.push({ ...LINE, key: 'b', description: '', unit_amount: '' });
  await s.save();
  assert.equal(sent.length, 1);
  assert.equal(sent[0][0], 'c1');
  assert.equal(sent[0][1].destination, 'bize');
  assert.equal(sent[0][1].line_items.length, 1);
  assert.equal(s.mode, 'view');
  assert.ok(events.some(([type]) => type === 'crm-invoice-changed'));
});

test('the list ignores an answer that a newer search has overtaken', async () => {
  const waiting = [];
  const { context } = sandbox({ searchInvoices: () => new Promise((resolve) => waiting.push(resolve)) });
  const page = context.crmInvoices();
  const old = page.load();
  const fresh = page.load();
  waiting[1]({ invoices: [{ id: 'new' }], total: 1 });
  await fresh;
  waiting[0]({ invoices: [{ id: 'old' }, { id: 'older' }], total: 2 });
  await old;
  assert.deepEqual(Array.from(page.invoices, (i) => i.id), ['new']);
  assert.equal(page.countWords, '1 invoice');
});
