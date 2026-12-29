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
const { localIsoDate } = require('./local-date.js');

const DIR = path.join(__dirname, '..', '..', 'app', 'features', 'crm', 'frontend', 'js');
const load = (name) => fs.readFileSync(path.join(DIR, name), 'utf8');

// Lines as the server returns them: with the amounts it worked out.
const cents = (value) => Math.round(Number((value * 100).toFixed(6))) / 100;
function priced(line) {
  const amount = cents(line.quantity * line.unit_amount);
  const taxType = line.tax_type || (line.gst === false ? 'NONE' : 'GST15');
  return { ...line, tax_type: taxType, line_amount: amount, tax_amount: taxType === 'NONE' ? 0 : cents(amount * 0.15) };
}
const LINES = [
  { product_mapping_id: 'm1', description: 'Gin', quantity: 6, unit_amount: 40, tax_type: 'GST15' },
  { product_mapping_id: 'm1', description: 'Gin, extra', quantity: 4, unit_amount: 38, tax_type: 'GST15' },
  { product_mapping_id: null, description: 'Freight', quantity: 1, unit_amount: 18.5, tax_type: 'NONE' },
].map((line, index) => ({ id: `l${index + 1}`, ...priced(line) }));
const INVOICE = { id: 'i', invoice_number: 'BZ-0001', status: 'AUTHORISED', date: '2026-12-01', total: 469.3, amount_due: 469.3, line_items: LINES };

function sheet({ invoice = INVOICE, credits = [], credit = null, settings = { gst_registered: true }, api = {} } = {}) {
  class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } }
  const context = vm.createContext({
    CRMAPI: api, CustomEvent, Intl, setTimeout, clearTimeout, crypto: require('node:crypto').webcrypto,
    window: { dispatchEvent() {}, confirm: () => true, localIsoDate }, document: { activeElement: null },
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
const credited = (status, quantity, line = LINES[0]) => ({ status, total: quantity * line.unit_amount * 1.15, line_items: [priced({ ...line, quantity })] });

test('what is left to credit counts approved credits of a product across its lines, and no drafts', () => {
  const s = sheet({ credits: [credited('AUTHORISED', 7), credited('DRAFT', 2), credited('VOIDED', 1)] });
  assert.deepEqual(rows(s), [['Gin', 0, ''], ['Gin, extra', 3, ''], ['Freight', 1, '']]);
  assert.equal(s.leftToCredit, 147.3);
  // From the second line: only that line's are gone, then the rest come off the first.
  assert.deepEqual(rows(sheet({ credits: [credited('AUTHORISED', 3, LINES[1])] })).map((r) => r[1]), [6, 1, 1]);
  assert.deepEqual(rows(sheet({ credits: [credited('AUTHORISED', 5, LINES[1])] })).map((r) => r[1]), [5, 0, 1]);
  s.creditEverything();
  assert.deepEqual(rows(s).map((r) => r[2]), ['', '3', '1']);
  assert.equal(s.total, 149.6);  // 3 x 38 + GST, and freight with none
  assert.match(s.problem()[0], /^Only \$147\.30 is left/);
});

test('one product sold at two prices is credited from the line it was credited on', () => {
  const lines = [{ ...LINES[0], quantity: 3 }, { ...LINES[0], quantity: 2, unit_amount: 10 }].map(priced);
  const s = sheet({ invoice: { ...INVOICE, total: 161, line_items: lines }, credits: [credited('AUTHORISED', 2, lines[1])] });
  assert.deepEqual(rows(s).map((r) => r[1]), [3, 0]);
  s.creditEverything();
  assert.equal(s.total, 138);
  assert.equal(s.problem(), null);
});

test('an added amount never uses up a line that only shares its words', () => {
  const extra = { product_mapping_id: null, description: 'Freight', quantity: 1, unit_amount: 5 };
  assert.deepEqual(rows(sheet({ credits: [credited('AUTHORISED', 1, extra)] })).map((r) => r[1]), [6, 4, 1]);
  assert.deepEqual(rows(sheet({ credits: [credited('AUTHORISED', 1, LINES[2])] })).map((r) => r[1]), [6, 4, 0]);
});

// What the server answers when the sheet reads the credit note and invoice again.
function serverHas({ invoice = INVOICE, credit, settings = { gst_registered: true }, ...api }) {
  return {
    getInvoice: async () => ({ invoice }), getInvoiceCreditNotes: async () => ({ credit_notes: credit ? [credit] : [] }),
    getInvoiceSettings: async () => ({ settings }), ...api,
  };
}
const DRAFT = { id: 'c', status: 'DRAFT', updated_at: 'then', line_items: [priced({ quantity: 1, unit_amount: 10, gst: true, product_mapping_id: 'm1' })] };

test('approving asks about the invoice as it is now, and sends what it showed', async () => {
  const sent = [];
  const s = sheet({ credit: DRAFT, api: serverHas({
    credit: DRAFT, invoice: { ...INVOICE, status: 'PAID', amount_due: 0 },
    creditNoteAction: async (...args) => { sent.push(args); return { credit_note: { ...DRAFT, status: 'AUTHORISED', number: 'CN-0001' } }; },
  }) });
  await s.ask('approve');
  assert.match(s.confirmText, /already paid, so pay the refund/);
  await s.confirmAction();
  assert.equal(JSON.stringify(sent[0][3]), JSON.stringify({ shown: { updated_at: 'then', invoice_status: 'PAID', amount_due: 0, gst_registered: true, amount: 11.5 } }));
  assert.equal(s.canVoid, false);
});

test('a draft someone else edited is shown again before anything is asked', async () => {
  const edited = { ...DRAFT, updated_at: 'later', line_items: [priced({ quantity: 3, unit_amount: 10, gst: true, product_mapping_id: 'm1' })] };
  const s = sheet({ credit: DRAFT, api: serverHas({ credit: edited }) });
  await s.ask('approve');
  assert.equal(s.confirming, '');
  assert.match(s.error, /changed since you opened it/);
  assert.equal(s.credit.line_items[0].line_amount, 30);
  await s.ask('approve');
  assert.match(s.confirmText, /credits \$34\.50/);
});

test('Edit does nothing while Approve is still checking the credit note', async () => {
  const s = sheet({ credit: DRAFT, api: serverHas({ credit: DRAFT }) });
  const asking = s.ask('approve');
  s.write();
  await asking;
  assert.deepEqual([s.mode, s.confirming], ['view', 'approve']);
});

test('a refusal as it is approved reloads the sheet, and a failed read asks nothing', async () => {
  const api = serverHas({ credit: DRAFT, creditNoteAction: async () => { throw Object.assign(new Error('It changed.'), { status: 409 }); } });
  const s = sheet({ credit: DRAFT, api });
  await s.ask('approve');
  api.getInvoiceCreditNotes = async () => ({ credit_notes: [{ ...DRAFT, updated_at: 'later', reference: 'New' }] });
  await s.confirmAction();
  assert.deepEqual([s.confirming, s.error, s.credit.reference, s.saving], ['', 'It changed.', 'New', false]);
  api.getInvoice = async () => { throw new Error('No connection'); };
  await s.ask('approve');
  assert.deepEqual([s.confirming, s.error, s.saving], ['', 'No connection', false]);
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

// ── an edit saves only what changed, and only on the draft it was made on (EDIT-FORMS-CREDIT-NOTES) ──
const SAVED = {
  id: 'c', status: 'DRAFT', date: '2026-12-05', reference: 'PO 1', total: 46, contact_id: 'k', updated_at: 't1',
  line_items: [{ product_mapping_id: 'm1', description: 'Gin', quantity: 1, unit_amount: 40, tax_type: 'GST15', gst: true }],
};
const SOLD = { ...INVOICE, contact_id: 'k' };
function editing(now, { credit = SAVED, invoice = SOLD } = {}) {
  const sent = [];
  const api = serverHas({ credit: now, invoice, updateCreditNote: async (id, body) => {
    sent.push(JSON.parse(JSON.stringify(body)));
    if (body.seen.updated_at !== now.updated_at) throw Object.assign(new Error('Someone changed it.'), { status: 409, body: { code: 'changed_elsewhere' } });
    return { credit_note: now };
  } });
  const s = sheet({ credit, invoice, api });
  s.write();
  return { s, sent, api };
}

test('an edit sends only the parts that changed, and the draft it was made on', async () => {
  const { s, sent } = editing(SAVED);
  await s.save();
  assert.deepEqual([s.mode, sent], ['view', []], 'nothing changed, so nothing is sent');
  s.write();
  s.form.reference = ' PO 7 ';
  await s.save();
  assert.deepEqual(sent, [{ reference: 'PO 7', seen: { updated_at: 't1', gst_registered: true } }]);
  assert.equal(s.mode, 'view');
});

test('changes to different parts are both kept, once the person has seen theirs', async () => {
  const now = { ...SAVED, updated_at: 't2', total: 92, line_items: [{ ...SAVED.line_items[0], quantity: 2 }] };
  const { s, sent } = editing(now);
  s.form.reference = 'PO 7';
  await s.save();
  assert.equal(s.error, 'Someone changed the lines while you had it open. Nothing was saved. What you typed is still here. Check the credit note, then save again.');
  assert.deepEqual([s.mode, s.form.reference, s.form.rows[0].quantity, s.total, s.isDirty], ['edit', 'PO 7', '2', 92, true]);
  await s.save();
  assert.deepEqual(sent[1], { reference: 'PO 7', seen: { updated_at: 't2', gst_registered: true } });
});

test('lines changed by both are said with their total, and what was typed stays, an added amount too', async () => {
  const now = { ...SAVED, updated_at: 't2', reference: null, total: 92, line_items: [{ ...SAVED.line_items[0], quantity: 2 }] };
  const { s, sent } = editing(now);
  s.form.rows[0].quantity = '3';
  s.addAmount();
  Object.assign(s.form.rows.at(-1), { description: 'Late', unit_amount: '5' });
  await s.save();
  assert.equal(s.error, 'Someone changed the reference and lines while you had it open. Nothing was saved. Their lines come to $92.00. '
    + 'Save again to use your lines, or cancel to keep theirs.');
  assert.deepEqual([s.form.reference, s.form.rows[0].quantity, s.form.rows.at(-1).description, s.credit.total], ['', '3', 'Late', 92]);
  await s.save();
  assert.deepEqual([Object.keys(sent[1]), sent[1].line_items.map((l) => l.quantity)], [['line_items', 'seen'], ['3', '1']]);
});

// Codex on !1097: two identical lines, the first already all credited.
const TWINS = { ...SOLD, total: 600, line_items: ['a', 'b'].map((id) => ({ ...LINES[0], id })).concat({ ...LINES[2], id: 'f' }) };
const freightOnly = { ...SAVED, total: 18.5, line_items: [priced({ product_mapping_id: null, description: 'Freight', quantity: 1, unit_amount: 18.5, gst: false })] };

test('a quantity stays on the line it was typed against, and saving again works', async () => {
  const now = { ...freightOnly, updated_at: 't2', reference: 'Theirs' };
  const { s, sent } = editing(now, { credit: freightOnly, invoice: TWINS });
  const reload = s.reload;
  s.credits = [credited('AUTHORISED', 6)];
  s.reload = async function () { const ok = await reload.call(this); this.credits = [credited('AUTHORISED', 6), now]; return ok; };
  s.write();
  assert.deepEqual(rows(s).map((r) => r.slice(1)), [[0, ''], [6, ''], [1, '1']]);
  s.form.rows[1].quantity = '2';
  await s.save();
  assert.deepEqual([s.form.reference, rows(s).map((r) => r.slice(1))], ['Theirs', [[0, ''], [6, '2'], [1, '1']]]);
  await s.save();
  assert.deepEqual([s.mode, sent.length, sent[1].line_items.map((l) => l.quantity)], ['view', 2, ['2', '1']]);
});

test('a saved draft opens on the one of two identical lines that has that many left', () => {
  const draft = { ...SAVED, line_items: [priced({ ...LINES[0], quantity: 2, gst: true })] };
  const s = sheet({ invoice: TWINS, credits: [credited('AUTHORISED', 6)], credit: draft });
  s.write();
  assert.deepEqual(rows(s).map((r) => r.slice(1)), [[0, ''], [6, '2'], [1, '']]);
  assert.equal(s.problem(), null);
});

// Codex on !1097: an invoice line can keep its id while what it sells changes. The person typed 2 Gin at $40.
for (const [what, change, says] of [
  ['another product', { product_mapping_id: 'm2', description: 'Rum', unit_amount: 60 }, '“Gin” changed on the invoice, so enter how many to credit again.'],
  ['another price', { unit_amount: 60 }, '“Gin” changed on the invoice, so enter how many to credit again.'],
  ['other words', { description: 'Gin, sample' }, '“Gin” changed on the invoice, so enter how many to credit again.'],
  ['no GST', { tax_type: 'NONE' }, '“Gin” changed on the invoice, so enter how many to credit again.'],
  ['nothing: it was removed', null, '“Gin” is no longer on the invoice, so it was taken out.'],
]) {
  test(`a quantity isn’t moved to an invoice line that is now ${what}`, async () => {
    const { s, sent, api } = editing({ ...freightOnly, updated_at: 't2', reference: 'Theirs' }, { credit: freightOnly, invoice: TWINS });
    s.form.rows[1].quantity = '2';
    const [a, b, freight] = TWINS.line_items;
    api.getInvoice = async () => ({ invoice: { ...TWINS, line_items: [a, ...(change ? [priced({ ...b, ...change })] : []), freight] } });
    await s.save();
    assert.equal(s.error, `Someone changed the reference while you had it open. Nothing was saved. ${says} Check the credit note, then save again, or cancel to keep theirs.`);
    assert.deepEqual(s.form.rows.map((r) => [r.line_id, r.quantity]), [['a', ''], ...(change ? [['b', '']] : []), ['f', '1']]);
    if (change) s.form.rows[1].quantity = '1'; // entered again, on what the line is now
    else s.form.rows[0].quantity = '1';
    await s.save();
    const now = { product_mapping_id: 'm1', description: 'Gin', unit_amount: 40, tax_type: 'GST15', ...change };
    assert.deepEqual(sent.at(-1).line_items[0], {
      product_mapping_id: now.product_mapping_id, description: now.description, quantity: '1', unit_amount: String(now.unit_amount), gst: now.tax_type !== 'NONE',
    });
  });
}

test('what is typed while the draft loads again is kept', async () => {
  const { s, api } = editing({ ...SAVED, updated_at: 't2' });
  let answer;
  api.getInvoice = () => new Promise((resolve) => { answer = resolve; });
  s.form.reference = 'PO 2';
  const saving = s.save();
  for (let i = 0; i < 20 && !answer; i += 1) await new Promise((resolve) => setImmediate(resolve));
  assert.ok(answer, 'the draft is loading again');
  s.form.reference = 'PO 23';
  s.form.rows[0].quantity = '4';
  answer({ invoice: SOLD });
  await saving;
  assert.deepEqual([s.form.reference, s.form.rows[0].quantity], ['PO 23', '4']);
});

test('a draft approved meanwhile goes back to being shown', async () => {
  const { s } = editing({ ...SAVED, updated_at: 't2', status: 'AUTHORISED' });
  s.form.reference = 'PO 2';
  await s.save();
  assert.deepEqual([s.mode, s.error], ['view', 'This credit note is now approved, so your changes weren’t saved.']);
});

test('a draft that no longer suits its invoice saves its lines, or moves to its customer, with nothing typed', async () => {
  const seen = { updated_at: 't1', gst_registered: true };
  const other = editing(SAVED, { credit: { ...SAVED, total: 40 } });
  await other.s.save();
  assert.deepEqual(Object.keys(other.sent[0]), ['line_items', 'seen']);
  const moved = editing(SAVED, { invoice: { ...SOLD, contact_id: 'someone else' } });
  await moved.s.save();
  assert.deepEqual(moved.sent, [{ seen }]);
});

test('the approve question uses each line’s GST choice and the registration the invoice was issued under', async () => {
  const credit = { id: 'c', status: 'DRAFT', updated_at: 'then', total: 100, line_items: [
    { description: 'A', quantity: 1, unit_amount: 100, line_amount: 100, tax_type: 'NONE', tax_amount: 0, gst: true },
    { description: 'B', quantity: 1, unit_amount: 10, line_amount: 10, tax_type: 'NONE', tax_amount: 0, gst: false },
  ] };
  const asked = async (invoice, gst_registered) => {
    const held = { invoice: { ...INVOICE, ...invoice }, credit, settings: { gst_registered } };
    const s = sheet({ ...held, api: serverHas(held) });
    await s.ask('approve');
    return [s.confirmText, s.shown.gst_registered];
  };
  const [on, onShown] = await asked({ issuer_gst_registered: true }, false);
  assert.match(on, /credits \$125\.00\. \$344\.30 will be left to pay/);
  assert.equal(onShown, true);
  const [off, offShown] = await asked({ issuer_gst_registered: false }, true);
  assert.match(off, /credits \$110\.00\./);
  assert.equal(offShown, false);
  // From before the registration was kept with the invoice: the settings, or GST it did charge.
  assert.equal((await asked({ issuer_gst_registered: null, total_tax: 0 }, true))[1], true);
  assert.equal((await asked({ issuer_gst_registered: null, total_tax: 15 }, false))[1], true);
  assert.equal((await asked({ issuer_gst_registered: null, total_tax: 0 }, false))[1], false);
});

test('the last unit credits what is left, a cent off what one costs by itself', () => {
  const line = priced({ product_mapping_id: 'm1', description: 'Gin', quantity: 3, unit_amount: 34.78, tax_type: 'GST15' });
  const invoice = { ...INVOICE, total: 119.99, line_items: [line] };
  const one = { status: 'AUTHORISED', total: 40, line_items: [priced({ ...line, quantity: 1 })] };
  const s = sheet({ invoice, credits: [one] });
  s.soldRows[0].quantity = '1';
  assert.equal(s.total, 39.99);
  s.creditEverything();
  assert.equal(s.total, 79.99);
  assert.equal(s.problem(), null);
  const last = sheet({ invoice, credits: [one, { ...one, total: 39.99, line_items: [{ ...one.line_items[0], tax_amount: 5.21 }] }] });
  last.creditEverything();
  assert.equal(last.total, 40);
  assert.equal(last.problem(), null);
});
