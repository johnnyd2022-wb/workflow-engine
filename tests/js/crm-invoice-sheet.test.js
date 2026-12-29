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
const { localIsoDate } = require('./local-date.js');

const DIR = path.join(__dirname, '..', '..', 'app', 'features', 'crm', 'frontend', 'js');
const load = (name) => fs.readFileSync(path.join(DIR, name), 'utf8');

function sandbox(api = {}) {
  const events = [];
  const window = {
    location: { search: '', assign: (url) => events.push(['go', url]) },
    dispatchEvent: (e) => events.push([e.type, e.detail]),
    confirm: () => true,
    localIsoDate,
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

// ── an edit saves only what changed (EDIT-FORMS-DRAFT-INVOICES) ──
const SAVED = {
  id: 'i1', source: 'bize', status: 'DRAFT', contact_id: 'c1', contact_name: 'Bar', date: '2026-12-01', due_date: '2026-12-20',
  reference: 'PO 1', total: 23, updated_at: 't1', currency_code: 'NZD',
  line_items: [{ id: 'l1', description: 'Gin', quantity: 2, unit_amount: 10, tax_type: 'OUTPUT2' }],
};

async function editing(now, extra = {}, gst = { registered: true }) {
  const sent = [];
  const refuse = Object.assign(new Error('Someone changed it.'), { status: 409, body: { code: 'changed_elsewhere' } });
  const made = sheet({
    getInvoice: async () => ({ invoice: now }), getInvoiceSettings: async () => ({ settings: { gst_registered: gst.registered } }),
    getInvoiceDestination: async () => ({}), getInvoiceItems: async () => ({ items: [] }),
    updateInvoice: async (id, body) => {
      sent.push(JSON.parse(JSON.stringify(body)));
      if (body.seen.updated_at !== now.updated_at) throw refuse;
      return { invoice: { ...now, updated_at: 'saved' } };
    },
  });
  Object.assign(made.s, { mode: 'view', invoice: SAVED, canRecord: true, canApprove: true }, extra);
  await made.s.startEdit();
  return { ...made, sent };
}

test('an edit sends only the parts that changed, and the invoice it was made on', async () => {
  const { s, sent } = await editing(SAVED);
  s.form.reference = 'PO 2';
  await s.save();
  assert.deepEqual(sent, [{ reference: 'PO 2', seen: { updated_at: 't1', gst_registered: true } }]);
  assert.equal(s.mode, 'view');
  await s.startEdit();
  await s.save();
  assert.equal(sent.length, 1, 'nothing changed, so nothing is sent');
  assert.equal(s.mode, 'view');
});

test('changes to different parts are both kept, once the person has seen theirs', async () => {
  const now = { ...SAVED, updated_at: 't2', total: 57.5, line_items: [{ ...SAVED.line_items[0], quantity: 5 }] };
  const { s, sent } = await editing(now);
  s.form.reference = 'PO 2';
  await s.save();
  assert.equal(s.error, 'Someone changed the lines while you had it open. Nothing was saved. What you typed is still here. Check the invoice, then save again.');
  assert.equal(s.mode, 'edit');
  assert.deepEqual([s.form.reference, s.form.lines[0].quantity, s.total], ['PO 2', '5', 57.5]);
  assert.equal(s.isDirty, true);
  await s.save();
  assert.deepEqual(sent[1], { reference: 'PO 2', seen: { updated_at: 't2', gst_registered: true } });
});

test('lines changed by both are said with their total, and a line they removed is sent as a new one', async () => {
  const now = {
    ...SAVED, updated_at: 't2', status: 'AUTHORISED', due_date: '2026-12-31', total: 115,
    line_items: [{ id: 'l2', description: 'Gin', quantity: 10, unit_amount: 10, tax_type: 'OUTPUT2' }],
  };
  const { s, sent } = await editing(now);
  s.form.lines[0].quantity = '3';
  await s.save();
  assert.equal(s.error, 'Someone changed the due date and lines while you had it open. Nothing was saved. Their lines come to $115.00. '
    + 'It has been approved too, so changing its lines moves stock. Save again to use your lines, or cancel to keep theirs.');
  assert.deepEqual([s.form.due_date, s.form.lines[0].quantity, s.form.lines[0].id], ['2026-12-31', '3', null]);
  await s.save();
  assert.deepEqual(Object.keys(sent[1]), ['line_items', 'seen']);
  assert.equal(sent[1].line_items[0].id, undefined);
});

test('a saved line with an item and no product says so, also when it is put back as a new line', async () => {
  const line = { ...SAVED.line_items[0], invoice_item_id: 'item', product_mapping_id: null };
  const now = { ...SAVED, updated_at: 't2', line_items: [{ ...SAVED.line_items[0], id: 'other', description: 'Freight' }] };
  const { s, sent } = await editing(now, { invoice: { ...SAVED, line_items: [line] } });
  const item = { id: 'item', code: 'GIN', description: 'Gin', unit_price: 10, product_mapping_id: 'linked since' };
  s.form.lines[0].quantity = '3';
  await s.save();
  await s.save();
  const [back] = sent[1].line_items;
  assert.deepEqual([back.id, back.invoice_item_id, back.product_mapping_id, back.no_product], [undefined, 'item', null, true]);
  await s.startEdit();
  s.items = [item];
  await s.pickItem(s.form.lines[0], 'item');
  const [picked] = JSON.parse(JSON.stringify(s.payload())).line_items;
  assert.deepEqual([picked.product_mapping_id, picked.no_product], ['linked since', undefined], 'choosing the item is a fresh choice');
});

test('what is typed while the invoice loads again is kept', async () => {
  const { s, sent, context } = await editing({ ...SAVED, updated_at: 't2' });
  let answer;
  context.CRMAPI.getInvoice = () => new Promise((resolve) => { answer = resolve; });
  s.form.reference = 'PO 2';
  const saving = s.save();
  while (!answer) await new Promise((resolve) => setImmediate(resolve));
  s.form.reference = 'PO 23';
  s.form.due_date = '2026-12-31';
  s.form.lines[0].quantity = '4';
  answer({ invoice: { ...SAVED, updated_at: 't2' } });
  await saving;
  assert.deepEqual([s.form.reference, s.form.due_date, s.form.lines[0].quantity], ['PO 23', '2026-12-31', '4']);
  await s.save();
  assert.deepEqual([sent[1].reference, sent[1].due_date, sent[1].line_items[0].quantity], ['PO 23', '2026-12-31', '4']);
});

test('the total saved is the one on screen after GST registration changed', async () => {
  const draft = { ...SAVED, total: 23, total_tax: 3 };
  const off = await editing(draft, { invoice: draft }, { registered: false });
  assert.equal(off.s.total, 20);
  off.s.form.reference = 'PO 2';
  await off.s.save();
  assert.deepEqual([Object.keys(off.sent[0]), off.sent[0].seen], [['reference', 'line_items', 'seen'], { updated_at: 't1', gst_registered: false }]);

  // Changed after the form opened: the server refuses, and the form shows the new total before saving again.
  const gst = { registered: true };
  const later = await editing(draft, { invoice: draft }, gst);
  const save = later.context.CRMAPI.updateInvoice;
  later.context.CRMAPI.updateInvoice = async (id, body) => {
    if (body.seen.gst_registered !== gst.registered) throw Object.assign(new Error('Refused.'), { body: { code: 'changed_elsewhere' } });
    return save(id, body);
  };
  gst.registered = false;
  later.s.form.reference = 'PO 2';
  await later.s.save();
  assert.equal(later.s.error, 'Your GST registration changed while you had it open. Nothing was saved. You are no longer GST registered, '
    + 'so this invoice comes to $20.00. What you typed is still here. Check the invoice, then save again.');
  await later.s.save();
  assert.deepEqual(Object.keys(later.sent[0]), ['reference', 'line_items', 'seen']);
});

test('an invoice that can no longer be edited goes back to being shown', async () => {
  const { s } = await editing({ ...SAVED, updated_at: 't2', status: 'PAID' });
  s.form.reference = 'PO 2';
  await s.save();
  assert.equal(s.mode, 'view');
  assert.equal(s.error, 'This invoice is now paid, so your changes weren’t saved.');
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

test('an untouched line is left out of what is sent, and biz-e is named as the destination', async () => {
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

const settings = (over) => async () => ({ settings: { ready_to_approve: true, next_invoice_number: 'BZ-0007', ...over } });

test('approving after leaving GST says the amount it will become, from the settings as they are now', async () => {
  let invoice;
  const getInvoice = async () => ({ invoice: { ...invoice } });
  const { s } = sheet({ getInvoice, getInvoiceSettings: settings({ gst_registered: false }) });
  s.mode = 'view';
  s.settings = { ready_to_approve: true, gst_registered: true };
  invoice = { id: 'i', source: 'bize', status: 'DRAFT', sub_total: 100, total_tax: 15, total: 115, currency_code: 'NZD' };
  s.invoice = invoice;
  await s.ask('approve');
  assert.match(s.confirmText, /for \$100\.00\. The \$15\.00 GST comes off/);
  assert.doesNotMatch(s.confirmText, /115/);

  const still = sheet({ getInvoice, getInvoiceSettings: settings({ gst_registered: true }) }).s;
  still.invoice = s.invoice;
  await still.ask('approve');
  assert.match(still.confirmText, /for \$115\.00\. Stock/);
});

const DRAFT = { id: 'i', source: 'bize', status: 'DRAFT', updated_at: 'then', sub_total: 100, total_tax: 15, total: 115, currency_code: 'NZD' };

test('an invoice someone else edited is shown again before anything is asked', async () => {
  const { s } = sheet({
    getInvoice: async () => ({ invoice: { ...DRAFT, updated_at: 'later', total: 345 } }), getInvoiceSettings: settings({ gst_registered: true }),
  });
  s.mode = 'view';
  s.invoice = DRAFT;
  await s.ask('approve');
  assert.equal(s.confirming, '');
  assert.match(s.error, /changed since you opened it/);
  assert.equal(s.invoice.total, 345);
  await s.ask('approve');
  assert.match(s.confirmText, /for \$345\.00/);
});

test('Edit does nothing while Approve is still checking the invoice', async () => {
  let answer;
  const { s } = sheet({
    getInvoice: () => new Promise((done) => { answer = () => done({ invoice: DRAFT }); }), getInvoiceSettings: settings({ gst_registered: true }),
    getInvoiceDestination: async () => ({}), getInvoiceItems: async () => ({}),
  });
  s.mode = 'view';
  s.invoice = DRAFT;
  const asking = s.ask('approve');
  await s.startEdit();
  answer();
  await asking;
  assert.deepEqual([s.mode, s.confirming], ['view', 'approve']);
});

test('approving sends what it showed, a refusal reloads the sheet, and a failed read asks nothing', async () => {
  const sent = [];
  let now = DRAFT;
  const api = {
    getInvoice: async () => ({ invoice: now }), getInvoiceSettings: settings({ gst_registered: true }),
    invoiceAction: async (id, action, body) => { sent.push(body); throw Object.assign(new Error('It changed.'), { status: 409 }); },
  };
  const { s } = sheet(api);
  s.mode = 'view';
  s.invoice = DRAFT;
  await s.ask('approve');
  now = { ...DRAFT, updated_at: 'later', total: 345 };
  await s.confirmAction();
  assert.equal(JSON.stringify(sent), JSON.stringify([{ shown: { updated_at: 'then', gst_registered: true, products_off: [] }, ship_from: {} }]));
  assert.deepEqual([s.confirming, s.error, s.invoice.total, s.saving], ['', 'It changed.', 345, false]);
  api.getInvoice = async () => { throw new Error('No connection'); };
  await s.ask('approve');
  assert.deepEqual([s.confirming, s.error, s.saving], ['', 'No connection', false]);
});

test('a reference Xero can’t take is said before it is dropped', async () => {
  const { s, events, context } = sheet({ getInvoiceDestination: async () => ({ destination: { issue_invoices_in: 'xero', customer: {} } }) });
  s.pageCustomerId = 'c1';
  s.form.reference = 'PO 12';
  let asked = '';
  context.window.confirm = (words) => { asked = words; return false; };
  await s.continueInXero();
  assert.match(asked, /PO 12/);
  assert.equal(s.mode, 'edit');
  assert.deepEqual(events, []);
});

const OFF = (name, lines = 1) => ({ product_mapping_id: `id-${name}-${lines}`, name, lines });

test('the approve question names each product that is turned off, and sends what it named', async () => {
  const sent = [];
  const cases = [
    [[], ''],
    [[OFF('Gin')], 'Gin is turned off, so approving takes no stock for it. To take the stock, turn it on before you approve.'],
    [[OFF('Gin'), OFF('Rum'), OFF('Vodka')], 'Gin, Rum and Vodka are turned off, so approving takes no stock for them. To take the stock, turn them on before you approve.'],
    [[OFF('Gin', 1), OFF('Gin', 2)], 'Gin is turned off, so approving takes no stock for it. To take the stock, turn it on before you approve.'],
  ];
  for (const [products_off, words] of cases) {
    const draft = { ...DRAFT, products_off };
    const { s } = sheet({
      getInvoice: async () => ({ invoice: draft }), getInvoiceSettings: settings({ gst_registered: true }),
      invoiceAction: async (id, action, body) => { sent.push(body.shown.products_off); return { invoice: { ...draft, status: 'AUTHORISED' }, matching: {} }; },
    });
    s.mode = 'view';
    s.invoice = DRAFT;
    assert.equal(s.offWarning, '');
    await s.ask('approve');
    assert.equal(s.offWarning, words);
    s.settings.ready_to_approve = true;
    await s.confirmAction();
  }
  assert.equal(JSON.stringify(sent), JSON.stringify(cases.map(([products]) => products.map((p) => p.product_mapping_id))));
});

test('after approving, a product that is off is not called unmatched', () => {
  const { context } = sandbox();
  const note = (...args) => context.invoiceStockNote(...args);
  assert.equal(note({ unmapped: 1 }, [OFF('Gin')]), '1 line took no stock, because Gin is turned off.');
  assert.equal(note({ unmapped: 3 }, [OFF('Gin', 2)]),
    "2 lines took no stock, because Gin is turned off; 1 line took no stock, because it isn't matched to a product.");
  assert.equal(note({ unmapped: 2 }), "2 lines took no stock, because they aren't matched to a product.");
  assert.equal(note({}, [OFF('Gin')]), '');
});

test('stock a matching Xero sale leaves for the next sync is said', () => {
  const { context } = sandbox();
  const why = "that may be the same as this one hasn't moved yet, because someone was changing it. "
    + 'The next Xero sync does it, or re-run matching now.';
  assert.equal(context.invoiceStockNote({ reversed: 1, left_for_sync: 1 }), `Stock for a Xero sale ${why}`);
  assert.equal(context.invoiceStockNote({ left_for_sync: 2 }), `Stock for 2 Xero sales ${why}`);
});
