/**
 * Node unit test for CRMAPI.createCustomerInvoice and the Idempotency-Key the create route requires
 * (!848 review, note 4504113618). Run: node --test tests/js/crm-api-invoice-key.test.js
 *
 * crm-api.js is loaded into a vm sandbox with a stub fetch that records each request.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const vm = require('node:vm');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', '..', 'app', 'features', 'crm', 'frontend', 'js', 'crm-api.js'),
  'utf8'
);

function load() {
  const sent = [];
  const window = {};
  const context = vm.createContext({
    window,
    document: { querySelector: () => ({ getAttribute: () => 'csrf' }) },
    fetch: async (url, options) => {
      sent.push({ url, options });
      return { ok: true, status: 201, json: async () => ({ invoice: { id: 'i1' } }) };
    },
    console,
    FormData,
  });
  vm.runInContext(SRC, context);
  return { api: window.CRMAPI, sent };
}

test('a create sends the key it is given, the same on a retry', async () => {
  const { api, sent } = load();
  await api.createCustomerInvoice('c1', { line_items: [] }, 'sheet-key-1');
  await api.createCustomerInvoice('c1', { line_items: [] }, 'sheet-key-1');
  assert.equal(sent.length, 2);
  for (const { url, options } of sent) {
    assert.equal(url, '/api/crm/customers/c1/invoices');
    assert.equal(options.method, 'POST');
    assert.equal(options.headers['Idempotency-Key'], 'sheet-key-1');
  }
});

test('a create without a key is stopped before any request', async () => {
  const { api, sent } = load();
  for (const key of [undefined, null, '']) {
    await assert.rejects(() => api.createCustomerInvoice('c1', { line_items: [] }, key), /idempotency key/);
  }
  assert.equal(sent.length, 0);
});
