---
slug: pulse
status: approved-unattended
plan: .agents/plans/pulse-realtime-service.md
wb: PULSE-00
assumptions:
  - A1. Pulse is not a store. "Last-Event-ID resume" replays from an in-memory ring of the most recent events
    (default 1024). An id from another Pulse process (restart) or older than the ring gets one `resync` event,
    and the client refetches from Flask. Hints are idempotent, so a missed hint only costs one fetch.
  - A2. Tickets are single use. Pulse remembers each ticket's `jti` until it expires (plus 5s skew). With N
    instances behind sticky load balancing a ticket could be replayed once per instance within 60s; that is
    documented in the README, and fixed by a shared replay store if we ever run more than one instance.
  - A3. Because tickets are single use, the browser does its own reconnect (fresh ticket, new EventSource, the
    last id in the `last_event_id` query parameter), rather than relying on EventSource's built-in retry, which
    would replay a spent ticket.
  - A4. Core grants `user:<user_id>` to every signed-in user. Features add topics through
    `register_topic_provider(fn)` in `app/core/realtime/topics.py`; core never imports a feature. A client may ask
    for a subset of what it is granted; a topic outside the grant is refused at both ends.
  - A5. The diagnostic `POST /api/realtime/ping` publishes `pulse.ping` to the caller's own `user:` topic. It is
    the publish the e2e test drives and the "is real time working?" check for support. It carries no content.
  - A6. Flask reads `PULSE_TICKET_SECRET` and `PULSE_PUBLIC_URL` from the environment at request time
    (`[realtime] public_url` in the ini is the fallback for the URL; KeePassXC entry
    `workflow-engine/pulse/ticket_secret` is the local fallback for the secret). With either missing, real time
    is off: the ticket endpoint answers 200 `{"enabled": false}` and the client stays on its poll.
  - A7. Metrics are hand-written Prometheus text, not `client_golang`, to keep Pulse's dependencies to `pgx` and
    `coder/websocket`. OpenTelemetry is left out of this MR (not cheap in dependencies); logs carry the fields.
---

# Pulse: the platform's real-time service

## Description

Pulse is a small Go service (`services/pulse/`) that holds many long-lived browser connections and pushes
**hints** down them: `{topic, kind, ids, cursor}`. It never carries content. Flask stays the authority: it
decides which topics a person may hear (a signed 60s ticket), it publishes events with Postgres `NOTIFY`
inside the writing transaction, and the browser fetches the real data from the existing Flask API when a hint
arrives. If Pulse is down, the browser falls back to the caller's poll.

Parts:

1. **Pulse (Go)**: `GET /sse` (Server-Sent Events), `GET /ws` (WebSocket, same hub), `GET /healthz`,
   `GET /readyz`, and `GET /metrics` on a separate internal port. One `LISTEN pulse_events` connection per
   instance feeds an in-memory topic → connections map.
2. **Flask, `app/core/realtime/`**: `publish(topic, kind, ids=(), cursor=None, session=None)`;
   `POST /api/realtime/ticket`; `POST /api/realtime/ping`; the topic registry; CSP `connect-src` gains the Pulse
   origin when real time is configured.
3. **Browser, `app/ui/shared/pulse.js`**: `Pulse.on(topic, kind, fn)`, `Pulse.onStatus(fn)`, reconnect with
   backoff and a fresh ticket, `Pulse.available()`, fallback signalling.
4. **Local wiring**: `uv run workflow pulse start|stop|status`.
5. **CI**: a `pulse_go` job (vet, staticcheck, `go test -race`, govulncheck) on changes under `services/pulse/`.

### Wire formats

Ticket: `v1.<base64url(json claims)>.<base64url(HMAC-SHA256(secret, "v1." + claims_b64))>`. Claims:
`{"v":1,"aud":"pulse","jti":<128-bit random hex>,"sub":<user uuid>,"org":<org uuid>,"topics":[...],"iat":<unix>,"exp":<unix>}`.
`exp - iat` is 60. The secret is at least 32 bytes.

NOTIFY payload on channel `pulse_events` (also the SSE `data:` and the WS message body, with Pulse's `id`):
`{"topic":"user:…","kind":"hub.message","ids":["…"],"cursor":"…"}`. Rules, enforced by both `publish()` and
Pulse: topic matches `^[a-z][a-z0-9_]{0,31}(:[A-Za-z0-9_-]{1,64}){1,4}$`; kind matches
`^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){0,3}$`; at most 50 ids, each matching `^[A-Za-z0-9_-]{1,64}$`;
cursor is absent or matches `^[A-Za-z0-9_.:-]{1,64}$`; no other keys; encoded size ≤ 2048 bytes.

SSE stream: `retry: 0` is not used; each event is `id: <epoch>-<seq>`, `event: <kind>`, `data: <json>`. A
comment line `: hb` every 25s. On a resume id Pulse cannot serve: `event: pulse.resync`. On shutdown:
`event: pulse.shutdown`.

### Ticket request

`POST /api/realtime/ticket` with an optional JSON body `{"topics": [<topic>, ...]}` (at most 32, each a
well-formed topic; strict `JsonInput`, extra keys are 400). No body or no `topics` means every granted topic.
A topic outside the grant is 403 `{"error": "topic_not_granted"}`. No session is 401. A contract-manufacturing
portal principal has no staff session, so it is 401.

### Pulse configuration (environment)

| Variable | Default | Meaning |
|---|---|---|
| `PULSE_TICKET_SECRET` | (required, ≥ 32 bytes) | HMAC key shared with Flask. Rotation: set the new value on both and restart; tickets live 60s, so open streams continue and new ones use the new key. |
| `PULSE_DATABASE_URL` | (required) | Postgres DSN for the one `LISTEN` connection. Read-only use; any role that can `LISTEN` works. |
| `PULSE_ALLOWED_ORIGINS` | (required) | Comma-separated exact origins, e.g. `https://biz-e.app`. |
| `PULSE_ADDR` / `PULSE_METRICS_ADDR` | `:8090` / `127.0.0.1:9090` | Public and internal listeners. |
| `PULSE_HEARTBEAT` | `25s` | SSE comment / WS ping interval. |
| `PULSE_WRITE_TIMEOUT` | `10s` | Deadline on each write to a client. |
| `PULSE_WS_READ_TIMEOUT` | `60s` | A WS client must send something (pong counts) within this. |
| `PULSE_SEND_BUFFER` | `64` | Events queued per connection before it is dropped. |
| `PULSE_RING_SIZE` | `1024` | Recent events kept for `Last-Event-ID` resume. |
| `PULSE_MAX_CONNS_PER_USER` / `PULSE_MAX_CONNS_PER_IP` | `8` / `256` | 429 beyond these. |
| `PULSE_MAX_CONNS` | `20000` | Whole-process cap; 503 beyond it. |
| `PULSE_TRUST_CF_HEADER` | `false` | When true, the client IP is `CF-Connecting-IP`, honoured only if the TCP peer is loopback or a private address (the cloudflared tunnel). Otherwise the TCP peer address. |
| `PULSE_SHUTDOWN_TIMEOUT` | `10s` | AC12's bound. |

AC9's deadlines are `PULSE_WRITE_TIMEOUT` and `PULSE_WS_READ_TIMEOUT`; AC12's bound is `PULSE_SHUTDOWN_TIMEOUT`.
A further AC: AC8b. With `PULSE_TRUST_CF_HEADER=true`, `CF-Connecting-IP` from a loopback peer is the IP used
for the per-IP limit, and the same header from a public peer is ignored.

## Users & permissions

- roles: every signed-in staff user may get a ticket (`SIGNED_IN`) and ping themselves. No permission is
  needed, because the default grant is only the caller's own `user:` topic; a feature that adds org topics
  decides the permission in its provider.
- tenant_scoped: yes. Org-level topics embed the org id (`org:<org_id>:<channel>`) and are granted only by a
  provider for `g.current_org_id`. Pulse delivers an event only to connections whose ticket lists that exact
  topic, so an event for org A never reaches a ticket minted for org B.
- Bearer (MCP) tokens: the ticket and ping routes are POST, so `token_access` already refuses them.
- Contract-manufacturing portal users (a separate principal) get no ticket.

## Acceptance criteria

Pulse (Go, `go test -race ./...`):

- AC1. A ticket with a bad signature, a changed claim, a wrong `aud` or `v`, an expiry in the past, a lifetime
  over 60s, an `iat` more than 5s in the future, or a malformed shape is rejected with 401; the reason is
  logged without the ticket.
- AC2. A ticket used once is rejected (401) on a second use within its life.
- AC3. Asking for a topic the ticket does not grant is rejected with 403, on SSE and on WS.
- AC4. A request whose `Origin` is not on `PULSE_ALLOWED_ORIGINS` is rejected with 403 on SSE and WS, before
  the ticket is spent. A request with no `Origin` is rejected too.
- AC5. An event published to topic T reaches every connection granted T and no connection that isn't.
- AC6. A client whose send buffer (default 64 events) is full is disconnected; the other clients still get the
  event, and publishing never blocks on a slow client.
- AC7. Reconnecting with `Last-Event-ID` (header or `last_event_id` query) replays the events after that id
  for the connection's topics; an id from another epoch or older than the ring yields one `pulse.resync`.
- AC8. A user's connections beyond `PULSE_MAX_CONNS_PER_USER` (default 8) and an IP's beyond
  `PULSE_MAX_CONNS_PER_IP` (default 256) get 429.
- AC9. A WS message larger than 4096 bytes closes the connection (status 1009); reads and writes have
  deadlines.
- AC10. A NOTIFY on a real Postgres reaches an SSE client (integration test, skipped with a reason when no DB
  is configured).
- AC11. A NOTIFY payload that breaks the wire rules (extra key, a body field, oversize, bad topic) is dropped
  and counted, never delivered.
- AC12. SIGTERM sends `pulse.shutdown` to open streams and exits within the shutdown timeout.
- AC13. A heartbeat comment is written at the configured interval (25s by default).
- AC14. `/readyz` is 503 until the LISTEN connection is up, and 503 again when it drops.

Flask (pytest):

- AC15. `publish()` inside a transaction that rolls back delivers nothing to a `LISTEN` session; after commit
  it delivers exactly one payload, equal to `{topic, kind, ids, cursor}`.
- AC16. `publish()` refuses (ValueError) a payload that breaks the wire rules, including any extra field.
- AC17. `POST /api/realtime/ticket` (signed in, CSRF) returns `{enabled, url, ticket, topics, expires_at}`;
  the ticket verifies with the secret, holds the caller's `sub`/`org`, and lists `user:<own id>` plus provider
  topics; asking for a topic outside the grant is 403; no session is 401; a portal user is refused.
- AC18. With no secret or no URL configured, the ticket endpoint answers 200 `{"enabled": false}`.
- AC19. `POST /api/realtime/ping` publishes `pulse.ping` to the caller's own topic only.
- AC20. The CSP `connect-src` contains the Pulse origin when configured, and is unchanged otherwise.
- AC21. The access policy and OpenAPI document cover the new routes (existing coverage tests stay green).

Browser (Playwright, `tests/e2e/test_pulse_realtime.py`):

- AC22. Two browser contexts signed in as the same user: a ping from one is received by the other's
  `Pulse.on('user:<id>', 'pulse.ping', fn)` callback within 1000 ms, measured in the test from the ping
  response to the callback firing.
- AC23. With the Pulse process killed by the test, the page's `Pulse.onStatus` reports `fallback`, a poll
  function the test passes as `fallback` is called at least twice, and the page logs no console errors
  other than Chromium's own network lines for the killed Pulse: `Failed to load resource:
  net::ERR_INCOMPLETE_CHUNKED_ENCODING` (the cut stream) and `…net::ERR_CONNECTION_REFUSED` (refused
  reconnects), and failed requests only as a `GET <pulse>/sse?…` with one of those two errors. No script
  can suppress those lines; anything else, including any error from a script, fails the test. (Amended
  after the MR !778 review: the original "no console errors" was not what the test could honestly assert.)
- AC24. Tenant isolation end to end: two orgs, each with a provider granting `org:<own org>:demo`. Flask grants
  org A's user only A's topic (asking for B's is 403), and in Pulse an event on B's topic reaches B's
  connection and not A's.
- AC25. After Pulse drops a stream, `pulse.js` reconnects with a new ticket (a second `POST /api/realtime/ticket`
  is seen) and sends the last seen id as `last_event_id` (`tests/js/pulse-client.test.js` with a fake
  EventSource and fetch).
- AC26. `/healthz` is 200 `ok` whenever the process is up; `/metrics` is served only on the internal port and
  exposes `pulse_connections`, `pulse_events_received_total`, `pulse_events_dropped_total`,
  `pulse_clients_dropped_total` and `pulse_tickets_rejected_total{reason}`.
- AC27. The "no content" rule: a Go test and a Flask test assert that a payload with any key besides
  `topic`, `kind`, `ids`, `cursor` (e.g. `body`, `text`) is refused, and that a delivered SSE `data:` decodes to
  exactly those keys.

Verified by CI or by hand, not by a test: the `pulse_go` CI job (it runs on the MR), and
`uv run workflow pulse start|stop|status` (exercised by hand and in the e2e fixture's start path).

Load (manual, numbers in the MR): 5,000 concurrent SSE clients on one instance, with RSS and delivery latency
(p50/p99) reported.

## Data model

- changes: none. No tables, no migration. The bus is `LISTEN/NOTIFY` on channel `pulse_events`.
- destructive: no.

## External surfaces

- A new network listener (Pulse, own port and hostname `rt.biz-e.app` / `rt-test.biz-e.app`). Its Cloudflare
  routes are documented in `services/pulse/README.md` and **not** applied here (terraform is off limits).
- Two new Flask routes under `/api/realtime/`.
- CSP `connect-src` widened by exactly the configured Pulse origin.
- Pulse's own Postgres connection (`PULSE_DATABASE_URL`, LISTEN only) and the shared HMAC secret
  (`PULSE_TICKET_SECRET`, ≥ 32 bytes, from KeePassXC locally and env vars in CI/prod, never committed) are new
  trust paths between the two services.
- No third-party calls, no email, no webhooks.

## Hub integration (PULSE-HUB)

A Hub ticket provider grants the signed-in user's own active membership topic only after checking
live eligibility in their organisation. The Hub stream uses content-free hints and retains the
visibility-checked updates endpoint for every read and fallback poll. See producer-hub AC44.

## Out of scope

- Terraform/Cloudflare changes, production deployment, end-to-end encryption.
- A shared replay store or a multi-instance bus (NATS/Redis).
