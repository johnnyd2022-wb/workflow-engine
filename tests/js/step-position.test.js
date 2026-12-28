/**
 * Steps are put in order by their exact position.
 * Run: node --test tests/js/step-position.test.js
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

global.window = {};
require(path.join(__dirname, '..', '..', 'app', 'features', 'process_design', 'frontend', 'js', 'step-position.js'));
const { value, compare } = global.window.StepPosition;

function order(steps) {
  return [...steps].sort(compare).map((step) => step.name).join(' ');
}

test('positions are compared as numbers, not as text', () => {
  assert.equal(order([{ name: 'tenth', position: '10000.000' }, { name: 'second', position: '2000.000' }]), 'second tenth');
});

test('positions a Number would round together keep their order, whatever the step numbers say', () => {
  const pairs = [
    ['100000000000000000000.00000000000000000000', '100000000000000001000.00000000000000000000'],
    ['999999999999999999999999998000', '999999999999999999999999999000'],
    ['1000.00000000000000000001', '1000.00000000000000000002'],
  ];
  pairs.forEach(([low, high]) => {
    assert.equal(Number(low), Number(high));
    const steps = [{ name: 'high', position: high, step_number: 1 }, { name: 'low', position: low, step_number: 2 }];
    assert.equal(order(steps), 'low high');
    assert.equal(order(steps.reverse()), 'low high');
  });
});

test('the same position written another way is equal, so the step number decides', () => {
  ['1000', '1000.000', '1E+3', 1000].forEach((position) => assert.equal(value(position), value('1000.0')));
  assert.equal(value('0E-20'), value('0'));
  assert.equal(order([{ name: 'b', position: '1E+3', step_number: 2 }, { name: 'a', position: '1000', step_number: 1 }]), 'a b');
});

test('a step with no position yet comes after the saved ones, by step number', () => {
  const steps = [{ name: 'new2', step_number: 9 }, { name: 'new1', position: '', step_number: 8 }, { name: 'saved', position: '5000', step_number: 10 }];
  assert.equal(order(steps), 'saved new1 new2');
  [null, undefined, '', 'abc', NaN, Infinity].forEach((position) => assert.equal(value(position), null));
});
