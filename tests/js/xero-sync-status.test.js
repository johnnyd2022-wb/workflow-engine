/**
 * Node unit tests for the shared Xero sync line (app/features/crm/frontend/js/xero-sync-status.js,
 * spec .agents/specs/xero_sync.md AC7/AC8). Run: node --test tests/js/xero-sync-status.test.js
 *
 * These carry the guarantees crm-configuration.test.js held for the old blocking "Sync now": a sync that
 * didn't finish shows why on the page, and a clean one shows no error. "Sync now" now only queues.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const vm = require('node:vm');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', '..', 'app', 'features', 'crm', 'frontend', 'js', 'xero-sync-status.js'),
  'utf8'
);

function makeLine({ statuses, triggerSync } = {}) {
  const replies = (statuses || []).slice();
  const events = [];
  const timers = [];
  const CRMAPI = {
    getXeroStatus: async () => ({ connected: true, sync: replies.length > 1 ? replies.shift() : replies[0] }),
    triggerSync: triggerSync || (async () => ({ queued: true, request_id: 'r1' })),
  };
  const window = {
    dispatchEvent: (e) => events.push(e.type),
    addEventListener() {},
    removeEventListener() {},
  };
  const context = vm.createContext({
    CRMAPI,
    window,
    console,
    Date,
    CustomEvent: function (type) { this.type = type; },
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
    clearTimeout() {},
    setInterval: () => 0,
    clearInterval() {},
  });
  vm.runInContext(SRC, context);
  const line = context.xeroSyncStatus();
  line.$el = { dataset: {} };
  return { line, events, timers };
}

const idle = (extra) => ({ enabled: true, state: 'idle', last_success_at: new Date(Date.now() - 12 * 60000).toISOString(), error: null, stale: false, ...extra });

test('a sync that did not finish shows why, in the words the API gave', async () => {
  const { line } = makeLine({ statuses: [idle({ error_code: 'failed', error: "The last Xero sync didn't finish. It will try again by itself." })] });
  await line.load();
  assert.equal(line.hasError, true);
  assert.equal(line.shownError, "The last Xero sync didn't finish. It will try again by itself.");
  assert.equal(line.dotClass, 'xero-sync__dot--error');
});

test('a clean sync shows no error and says when it was', async () => {
  const { line } = makeLine({ statuses: [idle()] });
  await line.load();
  assert.equal(line.hasError, false);
  assert.equal(line.line, 'Last synced from Xero: 12 min ago');
});

test('Sync now queues, says Syncing… at once, and polls until the worker is done', async () => {
  const { line, events, timers } = makeLine({ statuses: [idle(), idle({ state: 'queued' }), idle()] });
  await line.load();
  await line.syncNow();
  assert.equal(line.buttonLabel, 'Syncing…');
  assert.equal(line.buttonDisabled, true);
  assert.equal(line.line, 'Syncing with Xero…');
  assert.ok(timers.some((t) => t.ms === 4000), 'polls while a sync is queued');
  await line.load(); // still queued
  assert.deepEqual(events, []);
  await line.load(); // the worker finished
  assert.equal(line.buttonLabel, 'Sync now');
  assert.deepEqual(events, ['xero-synced'], 'tells the page to reload its lists');
});

test('no worker running: the line says the service is down, not Syncing…, and re-checks every 30 s', async () => {
  const down = idle({ state: 'queued', worker_alive: false });
  const { line, timers } = makeLine({ statuses: [down, idle({ state: 'queued' })] });
  await line.load();
  assert.equal(line.serviceDown, true);
  assert.equal(line.line, 'Xero sync service is down');
  assert.equal(line.buttonLabel, 'Sync now');
  assert.equal(line.buttonDisabled, true);
  assert.equal(line.buttonHint, 'The Xero sync service is down');
  assert.equal(line.dotClass, 'xero-sync__dot--error');
  assert.ok(timers.some((t) => t.ms === 30000), 're-checks while the service is down');
  await line.load(); // the worker is back
  assert.equal(line.serviceDown, false);
  assert.equal(line.line, 'Syncing with Xero…');
});

test('switched off, the line says so and Sync now cannot be pressed', async () => {
  const off = idle({ enabled: false, disabled_message: 'Xero sync is switched off on this server.' });
  let pressed = 0;
  const { line } = makeLine({ statuses: [off], triggerSync: async () => { pressed += 1; } });
  await line.load();
  await line.syncNow();
  assert.equal(pressed, 0);
  assert.equal(line.line, 'Xero sync is switched off on this server.');
  assert.equal(line.buttonDisabled, true);
  assert.equal(line.buttonHint, 'Xero sync is switched off on this server.');
});

test('a 409 from Sync now (switched off since the page loaded) explains itself', async () => {
  const refused = async () => { const e = new Error('xero_sync_disabled'); e.status = 409; throw e; };
  const { line } = makeLine({ statuses: [idle()], triggerSync: refused });
  await line.load();
  await line.syncNow();
  assert.equal(line.enabled, false);
  assert.equal(line.shownError, 'Xero sync is switched off on this server.');
});

test('an idle page reloads its lists if a scheduled sync completes between status polls', async () => {
  const { line, events } = makeLine({
    statuses: [
      idle({ last_success_at: '2026-01-01T10:00:00Z', last_finished_at: '2026-01-01T10:00:00Z' }),
      idle({ last_success_at: '2026-01-01T11:00:00Z', last_finished_at: '2026-01-01T11:00:00Z' }),
    ],
  });
  await line.load();
  await line.load();
  assert.deepEqual(events, ['xero-synced']);
});
