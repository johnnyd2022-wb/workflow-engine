'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../app/features/crm/frontend/js/matching.js'), 'utf8');
function page(request) {
  const context = { CRMAPI: { request }, URLSearchParams };
  vm.runInNewContext(source, context);
  const ui = context.crmMatching();
  ui.loading = false;
  return ui;
}

const sale = { invoice_id: 'invoice', line_key: 'one', source_output_id: 'gin', quantity: '5' };
const held = { ...sale, reason: 'returned_conflict', conflict: 'pick_batches', returned: '2', to_pick: '3' };
const batches = [
  { inventory_item_id: 'a', counted: true, available: '2.5' },
  { inventory_item_id: 'b', counted: true, available: '6' },
];

test('a shortage keeps its manual picker, a held edit supersedes review, and search respects the filter', () => {
  const ui = page();
  ui.mode = 'manual';
  const other = { ...sale, line_key: 'two', description: 'Native gin' };
  ui.rows = ui.feed({
    to_assign: [other],
    pending_review: [{ ...sale, batches: [] }],
    unmatched: [{ ...other, reason: 'no_stock', available: '2' }, held],
  });
  assert.equal(ui.rows.length, 2);
  assert.equal(ui.subset('review').length, 0);
  assert.equal(ui.needed(ui.subset('pick')[0]), 3);
  ui.search = 'NATIVE';
  assert.equal(ui.results.length, 1);
  assert.equal(ui.canChoose(ui.subset('fix')[0]), true);
  assert.equal(ui.subset('pick').length, 0);
});

test('a waiting sale shows the words the server sent, which its alert uses too, and never a code', () => {
  const ui = page();
  const shown = line => ui.statusLabel(ui.feed({ unmatched: [{ ...sale, ...line }] })[0]);
  assert.equal(shown({ reason: 'no_stock', status_label: 'Short on stock' }), 'Short on stock');
  assert.equal(shown({ ...held, status_label: 'Edited after return' }), 'Edited after return');
  assert.equal(shown({ reason: 'brand_new' }), 'Needs attention');
  assert.equal(ui.statusLabel(ui.feed({ to_assign: [sale] })[0]), 'Ready to match');
});

test('assign only the unreturned balance, with whole bottles and no double submission', async () => {
  const writes = [];
  const ui = page(async (url, options) => {
    if (url.startsWith('/matching/candidates')) {
      assert.match(url, /invoice_id=invoice&line_key=one/);
      return { batches };
    }
    if (options) writes.push(options.body);
    return {};
  });
  await ui.openPicker(ui.feed({ unmatched: [held] })[0]);
  const [a, b] = ui.picker.batches;
  assert.deepEqual([a.pick, b.pick], [2, 1]);
  a.pick = '1.5';
  b.pick = '1.5';
  await ui.savePicker();
  assert.equal(writes.length, 0);
  a.pick = '3';
  b.pick = '';
  assert.ok(ui.balance);
  ui.useBatch(b);
  await Promise.all([ui.savePicker(), ui.savePicker()]);
  assert.equal(writes.length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(writes[0].picks)), [{ inventory_item_id: 'b', quantity: '3' }]);
  assert.equal(ui.picker, null);
});

test('decimal stock splits balance and a rejected save keeps the picks visible', async () => {
  const ui = page(async (url) => {
    if (url === '/matching/assign') throw new Error('Stock changed');
    return { batches: [{ available: '0.1' }, { available: '0.2' }] };
  });
  const [line] = ui.feed({ pending_review: [{ ...sale, quantity: undefined, batches: [{ quantity: '0.3' }] }] });
  await ui.openPicker(line);
  assert.equal(ui.balance, '');
  await ui.savePicker();
  assert.equal(ui.picker.error, 'Stock changed');
  assert.equal(ui.picker.batches[1].pick, 0.2);
});

for (const { returned, quantities, expected } of [
  { returned: '0', quantities: ['1.1', '2.2'], expected: ['1.1', '2.2'] },
  { returned: '2', quantities: ['1.1', '1.1'], expected: ['0.1', '0.1'] },
]) {
  test(`a fractional review split saves exactly with ${returned} units returned`, async () => {
    const writes = [];
    const ui = page(async (url, options) => {
      if (url.startsWith('/matching/candidates')) {
        return { batches: expected.map((available, i) => ({ available, inventory_item_id: String(i) })) };
      }
      if (options) writes.push(options.body);
      return {};
    });
    const [line] = ui.feed({ pending_review: [{
      ...sale, quantity: undefined, returned, batches: quantities.map(quantity => ({ quantity })),
    }] });
    assert.equal(line.quantity, returned === '0' ? 3.3 : 2.2);
    await ui.openPicker(line);
    assert.equal(ui.balance, '');
    await ui.savePicker();
    assert.equal(writes.length, 1);
    assert.deepEqual(Array.from(writes[0].picks, pick => pick.quantity), expected);
  });
}

test('batch availability identifies the units that reassignment releases', () => {
  const ui = page();
  const batch = { counted: true, unit: 'each', limit: 4 };
  assert.equal(ui.availableLabel({ ...batch, available_from_sale: '4' }), '4 each available from this sale');
  assert.equal(ui.availableLabel({ ...batch, available_from_sale: '2' }), '4 each (2 from this sale)');
  assert.equal(ui.availableLabel({ ...batch, available_from_sale: '0' }), '4 each');
});

test('a credited sale asks what went out, and its answer stays off the main list', async () => {
  const writes = [];
  const ui = page(async (url, options) => {
    if (options) writes.push([url, options.body]);
    return { summary: { never_sent: 1 } };
  });
  const credited = { ...sale, quantity: '100', credited: '40', reason: 'credited' };
  ui.rows = ui.feed({ unmatched: [credited], answered_credits: [{ ...credited, reason: undefined, line_key: 'two', not_sent: '40' }] });
  assert.deepEqual(Array.from(ui.subset('all'), (row) => row.group), ['fix']);
  const [line] = ui.subset('fix');
  assert.deepEqual([ui.stayedLabel(line), ui.wentOutLabel(line)], ['Only 60 went out', 'All 100 went out']);
  assert.equal(ui.stayedLabel({ quantity: '1', credited: '1' }), 'None went out');
  assert.equal(ui.statusLabel(ui.subset('answered')[0]), 'Only 60 went out');
  await ui.answerCredit(line, false);
  assert.deepEqual(JSON.parse(JSON.stringify(writes)), [['/matching/credited', { invoice_id: 'invoice', line_key: 'one', went_out: false }]]);
});

test('a run that stops part way shows why, and the sales that are left', async () => {
  let left = [sale, { ...sale, line_key: 'two' }];
  const ui = page(async (url) => {
    if (url !== '/matching/run') return { unmatched: left.map((line) => ({ ...line, reason: 'awaiting_replay' })) };
    left = left.slice(1);
    throw Object.assign(new Error('Matching stopped before it finished.'), { body: {} });
  });
  await ui.load();
  assert.equal(ui.rows.length, 2);
  await ui.runNow();
  assert.deepEqual([ui.error, ui.notice, ui.busy], ['Matching stopped before it finished.', null, false]);
  assert.deepEqual(Array.from(ui.rows, (row) => row.line_key), ['two']);
});

test('a run whose answer never arrives is not called finished or failed', async () => {
  const ui = page(async (url) => {
    if (url === '/matching/run') throw new Error('Failed to fetch');
    return { unmatched: [] };
  });
  await ui.runNow();
  assert.match(ui.error, /may still be going. What it has matched is saved/);
});
