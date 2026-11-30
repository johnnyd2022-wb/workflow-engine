/**
 * Node unit tests for app/ui/shared/pulse.js (spec .agents/specs/pulse.md, AC25).
 * Run: node --test tests/js/pulse-client.test.js
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const { createPulse } = require(path.join(__dirname, '..', '..', 'app', 'ui', 'shared', 'pulse.js'));

function flush() {
  return new Promise((resolve) => setImmediate(resolve));
}

/** A controllable world: fake timers, a scripted ticket endpoint and a fake EventSource. */
function world(ticketResponses, opts = {}) {
  let now = 0;
  let timers = [];
  let nextId = 1;
  const sources = [];
  const ticketCalls = [];
  const responses = ticketResponses.slice();

  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.listeners = {};
      this.closed = false;
      sources.push(this);
    }
    addEventListener(kind, fn) {
      (this.listeners[kind] = this.listeners[kind] || []).push(fn);
    }
    close() {
      this.closed = true;
    }
    open() {
      this.onopen && this.onopen();
    }
    emit(kind, data, id) {
      (this.listeners[kind] || []).forEach((fn) => fn({ data: JSON.stringify(data), lastEventId: id || '' }));
    }
    error() {
      this.onerror && this.onerror();
    }
  }

  const deps = {
    fetch(url, init) {
      ticketCalls.push({ url, init });
      const r = responses.length ? responses.shift() : { status: 200 };
      const n = ticketCalls.length;
      const body = r.body || { url: 'https://rt.test/', ticket: 'tk' + n, topics: ['user:u1'], enabled: true };
      return Promise.resolve({
        status: r.status,
        ok: r.status >= 200 && r.status < 300,
        json: () => Promise.resolve(body),
      });
    },
    EventSource: FakeEventSource,
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.push({ id, at: now + ms, fn });
      return id;
    },
    clearTimeout(id) {
      timers = timers.filter((t) => t.id !== id);
    },
    csrfToken: () => 'csrf-1',
    random: opts.random || (() => 0),
  };

  async function advance(ms) {
    const end = now + ms;
    for (;;) {
      timers.sort((a, b) => a.at - b.at);
      const t = timers[0];
      if (!t || t.at > end) break;
      timers.shift();
      now = t.at;
      t.fn();
      await flush();
    }
    now = end;
    await flush();
  }

  return { pulse: createPulse(deps), sources, ticketCalls, advance, now: () => now };
}

test('a hint reaches the matching subscription only, and the ticket call carries CSRF', async () => {
  const w = world([]);
  const got = [];
  w.pulse.on('user:u1', 'hub.message', (h) => got.push(h));
  w.pulse.on('user:u1', 'other.kind', () => got.push('wrong kind'));
  await flush();
  assert.equal(w.ticketCalls.length, 1);
  assert.equal(w.ticketCalls[0].init.method, 'POST');
  assert.equal(w.ticketCalls[0].init.headers['X-CSRFToken'], 'csrf-1');
  assert.equal(w.sources[0].url, 'https://rt.test/sse?ticket=tk1');
  w.sources[0].open();
  assert.equal(w.pulse.status(), 'live');
  w.sources[0].emit('hub.message', { topic: 'user:u1', kind: 'hub.message', ids: ['c1'], cursor: '5' }, 'e-1');
  w.sources[0].emit('hub.message', { topic: 'user:someone', kind: 'hub.message', ids: [] }, 'e-2');
  assert.deepEqual(got, [{ topic: 'user:u1', kind: 'hub.message', ids: ['c1'], cursor: '5' }]);
});

test('AC25: after a drop it gets a new ticket and resumes from the last id', async () => {
  const w = world([]);
  w.pulse.on('user:u1', 'hub.message', () => {});
  await flush();
  w.sources[0].open();
  w.sources[0].emit('hub.message', { topic: 'user:u1', kind: 'hub.message', ids: [] }, 'abc-7');
  w.sources[0].error();
  assert.equal(w.sources[0].closed, true, 'never let EventSource retry a spent ticket');
  assert.equal(w.pulse.status(), 'fallback');
  await w.advance(999);
  assert.equal(w.ticketCalls.length, 1, 'waits for the backoff');
  await w.advance(2);
  assert.equal(w.ticketCalls.length, 2, 'a second ticket is fetched');
  assert.equal(w.sources[1].url, 'https://rt.test/sse?ticket=tk2&last_event_id=abc-7');
  w.sources[1].open();
  assert.equal(w.pulse.status(), 'live');
});

test('backoff doubles on repeated failures and resets once a connection has stayed up 30s', async () => {
  const w = world([{ status: 500 }, { status: 500 }, { status: 500 }]);
  w.pulse.on('user:u1', 'hub.message', () => {});
  await flush();
  assert.equal(w.ticketCalls.length, 1);
  await w.advance(1000);
  assert.equal(w.ticketCalls.length, 2);
  await w.advance(1999);
  assert.equal(w.ticketCalls.length, 2);
  await w.advance(1);
  assert.equal(w.ticketCalls.length, 3);
  await w.advance(4000);
  assert.equal(w.ticketCalls.length, 4);
  w.sources[0].open();
  await w.advance(30000);
  w.sources[0].error();
  await w.advance(1000);
  assert.equal(w.ticketCalls.length, 5, 'back to the shortest wait after a connection that stayed up');
});

test('with real time off ({enabled: false}) it polls the fallback and asks again only much later', async () => {
  const w = world([{ status: 200, body: { enabled: false } }]);
  let polls = 0;
  const statuses = [];
  w.pulse.onStatus((s) => statuses.push(s));
  w.pulse.on('user:u1', 'hub.message', () => {}, { fallback: () => polls++, pollMs: 5000 });
  await flush();
  assert.equal(w.pulse.status(), 'fallback');
  assert.equal(w.pulse.available(), false);
  await w.advance(15000);
  assert.equal(polls, 3);
  assert.equal(w.ticketCalls.length, 1);
  assert.deepEqual(statuses, ['idle', 'connecting', 'fallback']);
  assert.equal(w.sources.length, 0, 'no stream is opened when real time is off');
  await w.advance(5 * 60 * 1000);
  assert.equal(w.ticketCalls.length, 2);
});

test('while live the fallback runs only as a slow safety net, and once on dropping', async () => {
  const w = world([]);
  let polls = 0;
  w.pulse.on('user:u1', 'hub.message', () => {}, { fallback: () => polls++, pollMs: 5000, safetyNetMs: 60000 });
  await flush();
  w.sources[0].open();
  await w.advance(59000);
  assert.equal(polls, 0);
  await w.advance(1000);
  assert.equal(polls, 1);
  w.sources[0].error();
  await w.advance(0);
  assert.equal(polls, 2, 'refetch when the stream drops (here with zero jitter)');
});

test('resync asks every subscription to refetch', async () => {
  const w = world([]);
  const got = [];
  w.pulse.on('user:u1', 'hub.message', (h) => got.push(h));
  await flush();
  w.sources[0].open();
  w.sources[0].emit('pulse.resync', {});
  assert.deepEqual(got, [{ topic: 'user:u1', kind: 'hub.message', ids: [], resync: true }]);
});

test('shutdown reconnects quickly with a fresh ticket', async () => {
  const w = world([]);
  w.pulse.on('user:u1', 'hub.message', () => {});
  await flush();
  w.sources[0].open();
  w.sources[0].emit('pulse.shutdown', {});
  assert.equal(w.sources[0].closed, true);
  await w.advance(500);
  assert.equal(w.ticketCalls.length, 2);
});

test('a subscriber added while connected is listened for, and the last off() closes the stream', async () => {
  const w = world([]);
  const offA = w.pulse.on('user:u1', 'hub.message', () => {});
  await flush();
  w.sources[0].open();
  const got = [];
  const offB = w.pulse.on('user:u1', 'later.kind', (h) => got.push(h.kind));
  w.sources[0].emit('later.kind', { topic: 'user:u1', kind: 'later.kind', ids: [] });
  assert.deepEqual(got, ['later.kind']);
  offA();
  assert.equal(w.sources[0].closed, false);
  offB();
  assert.equal(w.sources[0].closed, true);
  assert.equal(w.pulse.status(), 'idle');
});

test('a throwing subscriber does not stop the others', async () => {
  const w = world([]);
  let ok = 0;
  w.pulse.on('user:u1', 'k', () => {
    throw new Error('bug');
  });
  w.pulse.on('user:u1', 'k', () => ok++);
  await flush();
  w.sources[0].open();
  w.sources[0].emit('k', { topic: 'user:u1', kind: 'k', ids: [] });
  assert.equal(ok, 1);
});

// --- review of MR !778 (findings 2 and 5) ---------------------------------------------------

test('a stream that opens and drops at once still backs off (no reconnect storm)', async () => {
  const w = world([]);
  w.pulse.on('user:u1', 'pulse.ping', () => {});
  await flush();
  w.sources[0].open();
  w.sources[0].error();
  await w.advance(1000);
  assert.equal(w.ticketCalls.length, 2);
  w.sources[1].open();
  w.sources[1].error();
  await w.advance(1000);
  assert.equal(w.ticketCalls.length, 2, 'the second drop waits longer than the first');
  await w.advance(1000);
  assert.equal(w.ticketCalls.length, 3);
  w.sources[2].open();
  w.sources[2].error();
  await w.advance(3999);
  assert.equal(w.ticketCalls.length, 3, 'and the third longer again');
  await w.advance(1);
  assert.equal(w.ticketCalls.length, 4);
});

test('the backoff is capped at 60s', async () => {
  const w = world(Array.from({ length: 12 }, () => ({ status: 500 })));
  w.pulse.on('user:u1', 'pulse.ping', () => {});
  await flush();
  await w.advance(1000 + 2000 + 4000 + 8000 + 16000 + 32000);
  assert.equal(w.ticketCalls.length, 7);
  await w.advance(59999);
  assert.equal(w.ticketCalls.length, 7);
  await w.advance(1);
  assert.equal(w.ticketCalls.length, 8, 'never more than 60s');
  await w.advance(60000);
  assert.equal(w.ticketCalls.length, 9);
});

test('on dropping, the catch-up polls are spread out, not fired together', async () => {
  const rolls = [0.1, 0.9, 0.5];
  const w = world([], { random: () => (rolls.length ? rolls.shift() : 0) });
  const at = [];
  for (const kind of ['a', 'b', 'c']) {
    w.pulse.on('user:u1', kind, () => {}, { fallback: () => at.push([kind, w.now()]), pollMs: 10000 });
  }
  await flush();
  w.sources[0].open();
  rolls.push(0.1, 0.9, 0.5);
  const dropAt = w.now();
  w.sources[0].error();
  assert.deepEqual(at, [], 'nothing fires synchronously on the drop');
  await w.advance(1000);
  const offsets = at.map(([k, t]) => [k, t - dropAt]);
  assert.deepEqual(offsets, [
    ['a', 100],
    ['c', 500],
    ['b', 900],
  ]);
});

test('after a clean shutdown the status leaves live while it reconnects', async () => {
  const w = world([]);
  w.pulse.on('user:u1', 'pulse.ping', () => {});
  await flush();
  w.sources[0].open();
  w.sources[0].emit('pulse.shutdown', {});
  assert.equal(w.pulse.status(), 'fallback');
  assert.equal(w.pulse.available(), false);
});

test('one resync calls each subscription exactly once', async () => {
  const w = world([]);
  const got = [];
  w.pulse.on('user:u1', 'pulse.ping', (h) => got.push(h.kind));
  w.pulse.on('user:u1', 'hub.message', (h) => got.push(h.kind));
  await flush();
  w.sources[0].open();
  w.sources[0].emit('pulse.resync', {});
  assert.deepEqual(got.sort(), ['hub.message', 'pulse.ping']);
});

test('off() called from inside its own fallback stops the polling', async () => {
  const w = world([{ status: 200, body: { enabled: false } }]);
  let count = 0;
  const off = w.pulse.on('user:u1', 'pulse.ping', () => {}, {
    pollMs: 100,
    fallback: () => {
      count += 1;
      off();
    },
  });
  await flush();
  await w.advance(500);
  assert.equal(count, 1);
});

test('off() from inside a fallback leaves the other subscriptions polling', async () => {
  const w = world([{ status: 200, body: { enabled: false } }]);
  let mine = 0;
  let other = 0;
  const off = w.pulse.on('user:u1', 'a', () => {}, { pollMs: 100, fallback: () => { mine += 1; off(); } });
  w.pulse.on('user:u1', 'b', () => {}, { pollMs: 100, fallback: () => { other += 1; } });
  await flush();
  await w.advance(500);
  assert.equal(mine, 1);
  assert.equal(other, 5);
});

test('pulse.reauth re-tickets quickly, and a refusal (401) ends it', async () => {
  const w = world([{ status: 200 }, { status: 401 }]);
  w.pulse.on('user:u1', 'hub.message', () => {});
  await flush();
  w.sources[0].open();
  w.sources[0].emit('hub.message', { topic: 'user:u1', kind: 'hub.message', ids: [] }, 'ep-3');
  w.sources[0].emit('pulse.reauth', {});
  assert.equal(w.sources[0].closed, true);
  assert.notEqual(w.pulse.status(), 'live');
  await w.advance(2000);
  assert.equal(w.ticketCalls.length, 2, 'a fresh ticket from Flask');
  assert.equal(w.pulse.status(), 'fallback', 'Flask refused it: polling only');
  await w.advance(10 * 60 * 1000);
  assert.equal(w.ticketCalls.length, 2, 'a refused session never retries');
});

test('pulse.reauth with real time switched off falls back and asks only much later', async () => {
  const w = world([{ status: 200 }, { status: 200, body: { enabled: false } }]);
  w.pulse.on('user:u1', 'hub.message', () => {});
  await flush();
  w.sources[0].open();
  w.sources[0].emit('pulse.reauth', {});
  await w.advance(2000);
  assert.equal(w.ticketCalls.length, 2);
  assert.equal(w.pulse.status(), 'fallback');
  assert.equal(w.sources.length, 1, 'no new stream while switched off');
});
