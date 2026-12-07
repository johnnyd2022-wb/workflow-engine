/**
 * IMG-COMPLIANT AC10: a Customs stock row shows a photo only when every lot in it has the same one.
 * Spec .agents/specs/img_compliant.md. Run: node --test tests/js/customs-product-image.test.js
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

global.window = {};
require(path.join(__dirname, '..', '..', 'app', 'features', 'compliant', 'frontend', 'static', 'customs-common.js'));
const U = global.window.CustomsUI;

const RED = { url: '/api/core/inventory/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa/product-image?v=1', id: 'img-red' };
const RED_TOO = { url: '/api/core/inventory/bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb/product-image?v=1', id: 'img-red' };
const BLUE = { url: '/api/core/inventory/cccccccc-cccc-cccc-cccc-cccccccccccc/product-image?v=1', id: 'img-blue' };

test('ac10: lots sharing one image show it', () => {
  assert.equal(U.lotGroupImage(['a', 'b'], { a: RED, b: RED_TOO }), RED.url);
});

test('ac10: lots with different images show the placeholder', () => {
  assert.equal(U.lotGroupImage(['a', 'c'], { a: RED, c: BLUE }), '');
});

test('ac10: a lot without an image (or missing from Core\'s list) makes the row a placeholder', () => {
  assert.equal(U.lotGroupImage(['a', 'gone'], { a: RED }), '');
  assert.equal(U.lotGroupImage(['gone', 'a'], { a: RED }), '');
});

test('ac10: an empty group or no images is a placeholder', () => {
  assert.equal(U.lotGroupImage([], { a: RED }), '');
  assert.equal(U.lotGroupImage(['a'], {}), '');
});

test('productImage is a no-op without Core\'s product-image.js', () => {
  assert.equal(U.productImage('/x'), null);
});

test('ac15: colliding stock labels gain their workflow, then a number; others stay as they are', () => {
  const rows = U.disambiguate([
    { label: 'Gin', workflow: 'Harbour' },
    { label: 'gin', workflow: 'Island' },
    { label: 'Rum', workflow: 'Twin' },
    { label: 'Rum', workflow: 'Twin' },
    { label: 'Vodka', workflow: '' },
  ]);
  assert.deepEqual(rows.map((r) => r.shown), [
    'Harbour – Gin', 'Island – gin', 'Twin – Rum · 1', 'Twin – Rum · 2', 'Vodka',
  ]);
  assert.ok(rows.every((r) => !('wider' in r)));
});

test('stock identity survives a display rename and does not depend on photos', () => {
  const original = { id: 'lot-a', process_id: 'gin', source_output_id: 'bottled', stage: 'Finished', unit: 'bottles', name: 'Gin' };
  assert.equal(U.stockProductKey(original), U.stockProductKey({ ...original, id: 'lot-b', name: 'Dry gin' }));
  assert.notEqual(U.stockProductKey(original), U.stockProductKey({ ...original, process_id: 'other gin' }));
  assert.notEqual(U.stockProductKey(original), U.stockProductKey({ ...original, unit: 'litres' }));
  assert.notEqual(
    U.stockProductKey({ ...original, source_output_id: null }),
    U.stockProductKey({ ...original, id: 'lot-b', source_output_id: null }),
  );
});

test('an excise reference displays a human fallback for a UUID and keeps invoice numbers', () => {
  assert.equal(U.displayReference('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'), 'Reference unavailable');
  assert.equal(U.displayReference('tasting-stock:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'), 'Tasting stock');
  assert.equal(U.displayReference('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa dispatch'), 'Reference unavailable');
  assert.equal(U.displayReference('INV-0042'), 'INV-0042');
});

test('stock labels preserve existing numeric suffixes and handle prototype-like product names', () => {
  const rows = ['Gin', 'Gin', 'Gin · 1', 'constructor', 'constructor'].map(label => ({ label }));
  assert.deepEqual(U.disambiguate(rows).map(row => row.shown), ['Gin · 2', 'Gin · 3', 'Gin · 1', 'constructor · 1', 'constructor · 2']);
});
