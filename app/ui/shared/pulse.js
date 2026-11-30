/**
 * Pulse: real-time hints in the browser (spec .agents/specs/pulse.md).
 *
 *   const off = Pulse.on('user:<id>', 'hub.message', (hint) => refetch(hint), {
 *     fallback: refetch,        // the page's existing poll; required for anything that matters
 *     pollMs: 15000,            // how often to poll while Pulse is unavailable
 *     safetyNetMs: 60000,       // how often to poll even while Pulse is live
 *   });
 *
 * A hint is {topic, kind, ids, cursor}, never content: the callback fetches the real data
 * from the existing Flask endpoint. After a gap Pulse can't replay, the callback gets
 * {topic, kind, ids: [], resync: true}; treat it the same way (refetch).
 *
 * Real time is an enhancement. If the ticket endpoint says it is off ({enabled: false}), Pulse is down,
 * or the browser can't connect, the status is 'fallback' and each subscription's poll runs at
 * pollMs. Nothing here logs console errors: a missing Pulse is a normal state.
 *
 * Reconnects back off exponentially (1s doubling to 60s, plus up to 30% jitter), and the backoff
 * resets only after a connection has stayed up for 30s, so a proxy that accepts and then drops
 * every stream can't hold thousands of clients at one reconnect a second. On dropping from live,
 * each subscription's catch-up poll runs at a random point within the current backoff (at most
 * pollMs), not all at once. A stream ends itself with 'pulse.reauth' at its maximum age (or when
 * an operator disconnects it); the client then asks Flask for a fresh ticket, and Flask's refusal
 * (signed out, or real time switched off) ends real time for this page.
 *
 * Statuses: 'idle' (nothing subscribed), 'connecting', 'live', 'fallback'.
 */
(function (root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  } else {
    root.Pulse = api.createPulse({
      fetch: root.fetch.bind(root),
      EventSource: root.EventSource,
      setTimeout: root.setTimeout.bind(root),
      clearTimeout: root.clearTimeout.bind(root),
      csrfToken: function () {
        const meta = root.document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.content : '';
      },
      random: Math.random,
    });
  }
})(typeof window !== 'undefined' ? window : this, function () {
  'use strict';

  const TICKET_URL = '/api/realtime/ticket';
  const CONTROL_KINDS = ['pulse.resync', 'pulse.shutdown', 'pulse.reauth'];
  const BACKOFF_MIN_MS = 1000;
  const BACKOFF_MAX_MS = 60000;
  const DISABLED_RETRY_MS = 5 * 60 * 1000;
  const HEALTHY_MS = 30000; // a connection must stay up this long before the backoff resets

  function createPulse(deps) {
    const subs = new Set();
    const statusFns = new Set();
    let status = 'idle';
    let es = null;
    let granted = [];
    let lastEventId = '';
    let backoff = BACKOFF_MIN_MS;
    let reconnectTimer = null;
    let healthyTimer = null;
    let generation = 0; // bumps on every (re)connect so stale callbacks are ignored
    const listenedKinds = new Set();

    function setStatus(next) {
      if (next === status) return;
      const wasLive = status === 'live';
      status = next;
      subs.forEach(function (sub) {
        // Dropping from live, we may have missed something: catch up soon, but at a random point
        // within the backoff so a mass disconnect doesn't fire every client's polls at once.
        const dropped = wasLive && next === 'fallback' && sub.pollMs;
        schedulePoll(sub, dropped ? Math.floor(deps.random() * Math.min(backoff, sub.pollMs)) : null);
      });
      statusFns.forEach(function (fn) {
        try {
          fn(status);
        } catch (_) {
          /* a status listener's bug must not stop the rest */
        }
      });
    }

    function runFallback(sub) {
      if (!sub.fallback) return;
      try {
        const result = sub.fallback();
        if (result && typeof result.catch === 'function') result.catch(function () {});
      } catch (_) {
        /* the page's own poll reports its own errors */
      }
    }

    function schedulePoll(sub, firstDelay) {
      if (sub.timer) deps.clearTimeout(sub.timer);
      sub.timer = null;
      if (!sub.fallback || status === 'idle' || !subs.has(sub)) return;
      const every = status === 'live' ? sub.safetyNetMs : sub.pollMs;
      if (!every) return;
      sub.timer = deps.setTimeout(
        function tick() {
          sub.timer = null;
          runFallback(sub);
          if (!subs.has(sub) || sub.timer) return; // off() ran inside the fallback, or a status change rescheduled
          const next = status === 'live' ? sub.safetyNetMs : sub.pollMs;
          if (next && status !== 'idle') sub.timer = deps.setTimeout(tick, next);
        },
        firstDelay != null ? firstDelay : every,
      );
    }

    function deliver(hint) {
      subs.forEach(function (sub) {
        if (sub.topic === hint.topic && (sub.kind === hint.kind || hint.resync)) {
          try {
            sub.fn(hint);
          } catch (_) {
            /* one subscriber's bug must not stop the rest */
          }
        }
      });
    }

    function onHint(gen, kind, ev) {
      if (gen !== generation) return;
      if (ev.lastEventId) lastEventId = ev.lastEventId;
      if (kind === 'pulse.resync') {
        // Each subscription refetches once (not once per subscription sharing its topic).
        subs.forEach(function (sub) {
          try {
            sub.fn({ topic: sub.topic, kind: sub.kind, ids: [], resync: true });
          } catch (_) {
            /* one subscriber's bug must not stop the rest */
          }
        });
        return;
      }
      if (kind === 'pulse.shutdown') {
        // This instance is going away: poll meanwhile, and reconnect soon to whichever one is up.
        close();
        setStatus('fallback');
        scheduleReconnect(500 + Math.floor(deps.random() * 1500));
        return;
      }
      if (kind === 'pulse.reauth') {
        // The stream reached its maximum age (or was disconnected): get a fresh ticket. Nothing is
        // missed (the reconnect resumes from lastEventId), so this is 'connecting', not 'fallback'.
        // If Flask refuses (signed out, or real time switched off), connect() falls back from there.
        close();
        setStatus('connecting');
        scheduleReconnect(500 + Math.floor(deps.random() * 1500));
        return;
      }
      let hint;
      try {
        hint = JSON.parse(ev.data);
      } catch (_) {
        return;
      }
      if (hint && typeof hint.topic === 'string' && hint.kind === kind) deliver(hint);
    }

    function listen(kind) {
      if (!es || listenedKinds.has(kind)) return;
      listenedKinds.add(kind);
      const gen = generation;
      es.addEventListener(kind, function (ev) {
        onHint(gen, kind, ev);
      });
    }

    function close() {
      generation += 1;
      if (healthyTimer) deps.clearTimeout(healthyTimer);
      healthyTimer = null;
      if (es) {
        es.close();
        es = null;
      }
      listenedKinds.clear();
    }

    function scheduleReconnect(delay) {
      if (reconnectTimer) deps.clearTimeout(reconnectTimer);
      reconnectTimer = deps.setTimeout(function () {
        reconnectTimer = null;
        connect();
      }, delay);
    }

    function fail(delay) {
      close();
      if (subs.size === 0) return;
      setStatus('fallback');
      const wait = delay != null ? delay : backoff + Math.floor(deps.random() * backoff * 0.3);
      if (delay == null) backoff = Math.min(backoff * 2, BACKOFF_MAX_MS);
      scheduleReconnect(wait);
    }

    function connect() {
      if (subs.size === 0) return;
      if (!deps.EventSource) {
        setStatus('fallback');
        return; // no EventSource in this browser: poll only
      }
      if (status !== 'live') setStatus(status === 'idle' ? 'connecting' : status);
      close();
      const gen = generation;
      deps
        .fetch(TICKET_URL, {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'X-CSRFToken': deps.csrfToken(), Accept: 'application/json' },
        })
        .then(function (resp) {
          if (gen !== generation) return null;
          if (resp.status === 401) {
            close();
            setStatus('fallback'); // signed out: the page will redirect; don't retry
            return null;
          }
          if (!resp.ok) {
            fail();
            return null;
          }
          return resp.json();
        })
        .then(function (body) {
          if (!body || gen !== generation) return;
          if (body.enabled !== true) {
            fail(DISABLED_RETRY_MS); // switched off here: poll, look again much later
            return;
          }
          granted = body.topics || [];
          let url = String(body.url).replace(/\/+$/, '') + '/sse?ticket=' + encodeURIComponent(body.ticket);
          if (lastEventId) url += '&last_event_id=' + encodeURIComponent(lastEventId);
          es = new deps.EventSource(url);
          const myGen = generation;
          es.onopen = function () {
            if (myGen !== generation) return;
            setStatus('live');
            // Reset the backoff only once this connection has proved healthy: a stream that opens
            // and drops at once must keep backing off.
            if (healthyTimer) deps.clearTimeout(healthyTimer);
            healthyTimer = deps.setTimeout(function () {
              healthyTimer = null;
              if (myGen === generation) backoff = BACKOFF_MIN_MS;
            }, HEALTHY_MS);
          };
          es.onerror = function () {
            // A spent ticket can't be retried, so never let EventSource reconnect by itself.
            if (myGen !== generation) return;
            fail();
          };
          CONTROL_KINDS.forEach(listen);
          subs.forEach(function (sub) {
            listen(sub.kind);
          });
        })
        .catch(function () {
          if (gen === generation) fail();
        });
    }

    function on(topic, kind, fn, opts) {
      const o = opts || {};
      const sub = {
        topic: topic,
        kind: kind,
        fn: fn,
        fallback: typeof o.fallback === 'function' ? o.fallback : null,
        pollMs: o.pollMs != null ? o.pollMs : 15000,
        safetyNetMs: o.safetyNetMs != null ? o.safetyNetMs : 60000,
        timer: null,
      };
      subs.add(sub);
      if (status === 'idle') {
        connect();
      } else {
        listen(kind);
      }
      schedulePoll(sub);
      return function off() {
        if (sub.timer) deps.clearTimeout(sub.timer);
        sub.timer = null;
        subs.delete(sub);
        if (subs.size === 0) {
          if (reconnectTimer) deps.clearTimeout(reconnectTimer);
          reconnectTimer = null;
          close();
          setStatus('idle');
        }
      };
    }

    return {
      on: on,
      onStatus: function (fn) {
        statusFns.add(fn);
        try {
          fn(status);
        } catch (_) {
          /* ignore */
        }
        return function () {
          statusFns.delete(fn);
        };
      },
      status: function () {
        return status;
      },
      available: function () {
        return status === 'live';
      },
      granted: function () {
        return granted.slice();
      },
    };
  }

  return { createPulse: createPulse };
});
