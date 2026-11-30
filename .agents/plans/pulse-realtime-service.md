# Plan: Pulse, the platform's real-time service (SSE and WebSockets)

Status: approved direction from the founder, 2026-11-29. Builder: a Claude worker (`pulse-builder`). Owner of
this plan: Sauron.

## Why

Hub chat currently gets new messages by polling a single `/api/hub/updates` endpoint every 5s, added on MR !777.
The founder wants real time, and we have about 8 weeks before going live, so now is the time to solve it properly
and once. The main app is Flask on gunicorn with a fixed worker pool. Each open SSE or WebSocket connection would
pin a worker, so long-lived connections can't live in the main app. Pulse is a small, separate service whose only
job is holding many cheap connections and pushing events down them. **Hub DMs are the first use case. The service
is generic**, so live inventory, the execution board, notifications and anything else can use it later.

## Decisions

| Decision | Choice | Why |
|---|---|---|
| Language | **Go** (latest stable, 1.2x) | Goroutines make 10k+ idle connections cheap: a few KB each, one static binary, and a fast compile. It's simple enough for agents and the founder to maintain. Rust is faster per byte, but connection fan-out is I/O bound, and Rust costs far more to build and change. |
| Folder | `services/pulse/` | It's the first non-Python service. `services/` is where future services go. |
| Transport | **SSE first**, with WebSocket on the same hub | SSE is plain HTTP: it works through the Cloudflare tunnel, auto-reconnects in the browser, and is one-way, which is all chat notifications need, since sends stay a normal POST to Flask. WebSocket is a second endpoint on the same core for future two-way needs, such as typing indicators. Build it, and test it, but Hub uses SSE. |
| Event bus | **Postgres `LISTEN/NOTIFY`** | No new infrastructure. Flask already writes to Postgres in the same transaction, so `NOTIFY` fires only on commit, which means no events for rolled-back writes. Pulse holds one LISTEN connection per instance: that's the "global watcher". The payload limit is 8000 bytes, which is fine because events are small hints. Swap the bus for NATS or Redis later behind an interface if volume demands it. |
| What an event carries | **Hint, then fetch.** `{topic, kind, ids, cursor}`, never message bodies or anything private | Authorisation stays in one place, Flask. The browser receives "conversation X has news, cursor 123", then calls the existing Flask API (`/api/hub/updates?since=`). A Pulse bug can therefore never leak content. It also reuses the !777 endpoint unchanged. |
| Auth | **A short-lived signed ticket from Flask** | `POST /api/realtime/ticket` (session, CSRF) returns a 60s token holding `user_id`, `org_id`, the allowed topics and an expiry, signed with a shared secret. Pulse verifies it, binds the connection to those topics, and rejects expired, forged or out-of-scope tokens. Use the browser's `EventSource` with the ticket in the query string (EventSource can't set headers), use it once, and keep it short-lived. Pulse also checks `Origin` against an allowlist. |
| Topics | `user:<id>`, `org:<org_id>:<channel>`, `hub:conv:<id>` and so on | Delivery goes per connection, to the topics its ticket grants. The ticket's topic list is computed by Flask, the authority. Hub uses `user:<member_id>`, so one stream per person carries everything for them. |
| Fallback | The !777 `/api/hub/updates` poll stays | If Pulse is down or blocked, the client falls back to the 5s/30s poll automatically. Real time is an enhancement, never a dependency. |
| Hosting | A container next to the app (a `Dockerfile.multi` target, or its own Dockerfile), on its own port, per environment (local, test, prod) | It has its own hostname, `rt.biz-e.app` or `rt-test.biz-e.app`. Cookies aren't used, so the ticket and Origin check cover cross-origin access. |

## The global-check question

The founder asked whether one platform-wide check beats a check per login. With Pulse, the answer is both, in the
right places:

- **Global watch:** a single `LISTEN` per Pulse instance sees every event on the platform. That's the one global
  check, and it costs nothing per user.
- **Per-user delivery:** each event goes only to the connections whose ticket grants its topic. A literal "send
  everyone the platform's new messages" is a security no-go, because every client would receive every org's
  activity. Filtering per user has to happen somewhere, and doing it server-side in Pulse's memory (a map from
  topic to connections) is O(1) per event.
- **Scale:** one Go instance comfortably holds thousands of idle SSE connections, and Postgres NOTIFY handles
  thousands of events a second. That's far beyond the first year. Past that, run N Pulse instances, each LISTENing,
  and put sticky load balancing or a NATS bus in front.

## Scope of the first MR (`feature/pulse`)

1. **`services/pulse/`**: a Go module.
   - `cmd/pulse` (main) and `internal/{hub,auth,bus,sse,ws,config,metrics}`.
   - Config comes from environment variables.
   - Endpoints: `GET /sse`, `GET /ws`, `GET /healthz`, `GET /readyz` and `/metrics` (Prometheus, on a separate
     internal port).
   - Heartbeats every 25s, because Cloudflare cuts idle connections at about 100s.
   - Per-connection send buffers, so a slow client gets dropped rather than blocking others.
   - SSE `id:` and `Last-Event-ID` resume via the cursor, plus a connection limit per user and graceful shutdown.
   - Structured JSON logs, matching the app's structlog fields. Add OpenTelemetry if it's cheap.
   - Tests: `go test ./...` with the race detector, covering ticket verification, fan-out, slow-consumer drop,
     reconnection with `Last-Event-ID`, and a real Postgres NOTIFY to SSE integration test.
   - A small load test, for example 5k concurrent SSE clients, that reports memory and latency in the MR.
2. **The Flask side, generic and not Hub-specific**:
   - `app/core/realtime/`: `publish(topic, kind, ids, cursor)`, which issues `NOTIFY` inside the current
     transaction, and the ticket endpoint with its topic computation.
   - Typed validation, as on !775, an access-policy entry, an OpenAPI entry, and tests.
   - Core must not import any feature. Features call `publish()`.
3. **A browser client** in `app/ui/shared/pulse.js`:
   - Gets a ticket, opens an EventSource, handles reconnect with backoff and ticket refresh, and exposes
     `Pulse.on(topic, kind, fn)`.
   - Falls back to the caller's poll when Pulse is unavailable.
   - No framework (vanilla JS, as the repo does), and it must pass the app's strict CSP. Allow the Pulse origin in
     `connect-src` for the environments that have it.
4. **Local and dev wiring**: a `uv run workflow pulse start|stop|status` CLI or script, or a compose service, so
   `workflow start` plus Pulse runs locally. Document it in `services/pulse/README.md` and in CLAUDE.md's Commands.
5. **CI**: a GitLab job that runs `go vet`, `staticcheck` (or `golangci-lint`), `go test -race` and a
   `govulncheck` gate on changes under `services/pulse/`. Follow the existing ci-gate conventions, and add the job
   to the relevant-test selection.

## Not in the first MR

- **Wiring Hub to Pulse.** That waits for !777 to merge, because a fixer is editing Hub right now and edits must
  not overlap. A follow-up MR publishes `hub.message` and `hub.notification` events from the Hub services, and
  makes the Hub client use `Pulse.on(...)` with the !777 poll as fallback. Queue it on wb as `PULSE-HUB`, depending
  on `PULSE-00` and the Hub MR.
- **Terraform and Cloudflare routes** for `rt.biz-e.app` and `rt-test.biz-e.app`. These go in a separate small MR
  that the founder applies; it's held while the pending glass-route apply is sorted out. Document the exact routes
  needed in the README.
- **Production deployment.** The founder decides.
- **End-to-end encryption.** The founder has deferred it.

## Security checklist (the builder must evidence each item)

- Forged, expired, replayed (one use, within 60s) and wrong-topic tickets are rejected. Test each.
- No content in events: a test asserts that payloads hold only ids, kinds and cursors.
- Origins outside the allowlist are rejected, and both WS and SSE check `Origin`.
- Limits: connections per user and per IP, a message size cap on WS reads, read and write deadlines, and no
  unbounded goroutines or buffers.
- `govulncheck` is clean. Pin dependencies in `go.sum`. Keep dependencies few: the stdlib, `pgx` for LISTEN, and
  one well-maintained WebSocket library (`github.com/coder/websocket`).
- The shared signing secret comes from the environment: KeePassXC locally, environment variables in CI and prod,
  never committed.

## Verification

- `go test -race ./...` and the integration test against the private test DB.
- Flask tests for `publish()` inside a rolled-back transaction (no event) and a committed one (an event), plus
  ticket scope tests.
- A Playwright e2e test, on a demo or test page rather than Hub: two browsers, a publish in one, and the other
  receives the event in under 1s. A second test: with Pulse stopped, the client falls back without errors.
- Load test numbers in the MR description.
- The MR pipeline is green.
