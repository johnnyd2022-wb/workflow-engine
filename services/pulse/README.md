# Pulse: the platform's real-time service

Pulse holds many cheap, long-lived browser connections (Server-Sent Events, and WebSocket on
the same core) and pushes **hints** down them. A hint is `{topic, kind, ids, cursor}`, never
content. The browser then fetches the real data from the Flask endpoint it already uses, so
authorisation stays in one place. A Pulse bug can't leak content, because Pulse never has any.

Spec: `.agents/specs/pulse.md`. Plan: `.agents/plans/pulse-realtime-service.md`. Where it could be
used next: `.agents/reports/pulse/adoption-candidates.md`.

```
Flask (in the writing transaction)          Pulse (one per instance)                Browser
publish(topic, kind, ids, cursor)  ──NOTIFY pulse_events──▶  LISTEN  ──▶ topic → connections ──SSE──▶  Pulse.on(topic, kind, fn)
POST /api/realtime/ticket  ◀───────────────────────────────────────────────────────────────────  (60s, single use)
                                                                                     fn(hint) ──▶ GET the existing endpoint
```

- **Flask is the authority.** It decides the topics a person may hear (`app/core/realtime/topics.py`)
  and signs a 60-second, single-use ticket with them. Pulse checks the signature, expiry, one-time
  use and `Origin`, then delivers only those topics to that connection.
- **Events fire only on commit.** `publish()` issues `pg_notify` in the caller's transaction; Postgres
  drops it on rollback.
- **Real time is an enhancement.** `pulse.js` falls back to the caller's poll whenever Pulse is off,
  down or unreachable, and keeps a slow safety-net poll even while it is live.

## Endpoints

| Path | Port | What |
|---|---|---|
| `GET /sse?ticket=…[&topics=a,b][&last_event_id=…]` | public | Event stream. `id:` per hint, `: hb` every 25s, `pulse.resync`, `pulse.shutdown` and `pulse.reauth` control events. |
| `GET /ws?ticket=…` | public | The same hints as WebSocket text messages (`{"id":…,"topic":…}`); client messages capped at 4096 bytes. |
| `GET /healthz` | public | 200 while the process is up. |
| `GET /readyz` | public | 200 while the `LISTEN` connection is up, else 503. |
| `GET /metrics` | **internal only** | Prometheus text: connections, hints received/delivered/refused, clients dropped, tickets refused by reason, memory. |

A ticket is at most **4096 bytes** (`MaxTicketBytes` in `internal/auth/ticket.go`, `MAX_TICKET_BYTES`
in `app/core/realtime/tickets.py`; keep the two equal). Flask never mints a longer one.

A stream lives at most `PULSE_MAX_STREAM_AGE` (15 minutes, plus up to 10% jitter). It then gets
`pulse.reauth` and closes, and the browser asks Flask for a fresh ticket. Flask refuses one to a
session it has since revoked, or answers `{"enabled": false}` when real time is switched off, so a
revoked session or the kill switch stops hearing hints within that window. To act at once, send a
`pulse_control` NOTIFY: `uv run workflow pulse disconnect [--user <id>] [--org <id>]`
(`app/core/realtime/control.py`), and every matching open stream gets `pulse.reauth` now.
Logout sends one for the signed-out user. For the next 65 seconds (a ticket's lifetime plus clock
skew) Pulse also refuses a matching stream whose ticket was issued in or before that second
(`ticket_cut_off`), so a ticket minted just before the logout can't open a fresh stream after it.

Refusals are JSON `{"error": "<code>"}`: 401 `ticket_*` (malformed, signature, claims, expired,
not_yet_valid, lifetime, replayed, cut_off), 403 `origin_not_allowed` or `topic_not_granted`, 429
`user_connection_limit` or `ip_connection_limit`, 503 `unavailable` (process cap or shutting down).

## Configuration (environment only)

| Variable | Default | Meaning |
|---|---|---|
| `PULSE_TICKET_SECRET` | required, ≥ 32 bytes | HMAC key shared with Flask. KeePassXC `workflow-engine/pulse/ticket_secret` locally; an env var in CI and prod; never committed. To rotate: set the new value on both and restart. Tickets live 60s, so open streams carry on. |
| `PULSE_DATABASE_URL` | required | Postgres DSN for the one `LISTEN` connection. Any role that can connect can `LISTEN`; it reads no tables. |
| `PULSE_ALLOWED_ORIGINS` | required | Comma-separated exact origins, e.g. `https://biz-e.app`. No wildcards, paths or credentials. |
| `PULSE_ADDR` | `:8090` | Public listener. |
| `PULSE_METRICS_ADDR` | `127.0.0.1:9090` | Internal listener for `/metrics`. |
| `PULSE_HEARTBEAT` | `25s` | SSE comment / WS ping interval. Cloudflare cuts idle streams at about 100s. |
| `PULSE_WRITE_TIMEOUT` | `10s` | Deadline on every write to a client. |
| `PULSE_WS_READ_TIMEOUT` | `60s` | A WS ping must be answered within this. |
| `PULSE_SEND_BUFFER` | `64` | Hints queued per connection; a client that falls this far behind is cut off. |
| `PULSE_RING_SIZE` | `1024` | Recent hints kept for `Last-Event-ID` resume. |
| `PULSE_MAX_CONNS_PER_USER` | `8` | 429 beyond this. |
| `PULSE_MAX_CONNS_PER_IP` | `256` | 429 beyond this. |
| `PULSE_MAX_CONNS` | `20000` | 503 beyond this. |
| `PULSE_TRUST_CF_HEADER` | `false` | Use `CF-Connecting-IP` for the per-IP limit, honoured only from a loopback or private peer (the cloudflared tunnel). Set it to true behind the tunnel. |
| `PULSE_SHUTDOWN_TIMEOUT` | `10s` | SIGTERM: streams get `pulse.shutdown` (WebSockets then close with 1001), the process waits for every stream handler to finish, and exits within this. |
| `PULSE_MAX_STREAM_AGE` | `15m` | A stream then gets `pulse.reauth` and closes, so the browser re-tickets through Flask. Keep it short: it bounds how long a revoked session keeps an open stream. |
| `PULSE_LOG_LEVEL` | `info` | JSON logs in the app's structlog shape (`timestamp`, `level`, `logger`, `event`). |

Flask's side: `[realtime] enabled` (the per-environment kill switch, overridden by `PULSE_ENABLED`),
`[realtime] public_url` (`PULSE_PUBLIC_URL`) and the same `PULSE_TICKET_SECRET`. With any of them
missing, `POST /api/realtime/ticket` answers `{"enabled": false}` and every page polls. When it's on,
the app's CSP `connect-src` gains exactly Pulse's origin.

## Local development

Go isn't a system package here. Install it user-locally, then put it on your PATH:

```bash
curl -sSL https://go.dev/dl/go1.27.4.linux-amd64.tar.gz | tar -xz -C ~/.local   # check the sha256 on go.dev/dl
export PATH=$HOME/.local/go/bin:$HOME/go/bin:$PATH
go install honnef.co/go/tools/cmd/staticcheck@2026.2.2
go install golang.org/x/vuln/cmd/govulncheck@v1.10.0
```

Run it next to `workflow start`. Both read the secret from the KeePassXC entry
`workflow-engine/pulse/ticket_secret`, or from `PULSE_TICKET_SECRET` exported in the shell that
runs both:

```bash
uv run workflow pulse start     # builds into .cache/pulse/, runs on [realtime] public_url (localhost:8090)
uv run workflow pulse status
uv run workflow pulse stop
```

Tests:

```bash
cd services/pulse
go vet ./... && staticcheck ./... && govulncheck ./...
go test -race ./...
# With the NOTIFY integration tests (use a private DB, never a shared one you'd migrate):
PULSE_TEST_DATABASE_URL='postgres://workflow_rw:…@localhost:8401/workflow-engine-test_pulse?sslmode=disable' go test -race ./...
```

The Flask, browser and e2e sides: `tests/test_realtime.py`, `tests/js/pulse-client.test.js` and
`tests/e2e/test_pulse_realtime.py`. The e2e test builds Pulse itself, and skips when Go is missing.

Load test (numbers in the MR that added Pulse):

```bash
PULSE_TICKET_SECRET=… PULSE_MAX_CONNS_PER_IP=20000 … ./pulse &
PULSE_TICKET_SECRET=… go run ./cmd/pulse-loadtest -url http://127.0.0.1:8090 -metrics http://127.0.0.1:9090 \
    -dsn "$PULSE_DATABASE_URL" -clients 5000 -events 50 -pid $!
```

## Container

`services/pulse/Dockerfile` builds a static binary on `gcr.io/distroless/static-debian12:nonroot`,
about 14 MB, with `HEALTHCHECK /pulse -healthcheck`.

```bash
docker build -f services/pulse/Dockerfile -t pulse services/pulse
```

CI builds it in `docker_build_publish` as `$CI_REGISTRY_IMAGE/pulse:test-<sha>` and `:prod-<sha>` (one build,
two tags). `deploy_test` runs the test tag as `pulse-test` through `scripts/deploy_test_simple.sh` (`start_pulse`
in `scripts/deploy_common.sh`; `docs/deploy-registry-cd.md`, "Pulse rides along too"): on `workflow-observability`,
`:8090` inside, published on `127.0.0.1:8091`, read-only with every capability dropped. It starts only once the CI/CD
variables `PULSE_TICKET_SECRET_TEST` and `PULSE_DATABASE_URL_TEST` exist, and it never fails or rolls back the app
deploy. Production deployment (`scripts/run_prod.sh`) is the founder's decision and not wired yet.

## Hosting: Cloudflare routes needed (not applied here)

`terraform/` is out of scope for this MR because a founder apply is pending. The tunnel routes Pulse
needs, for a separate small terraform MR:

| Hostname | Service (tunnel ingress) | Notes |
|---|---|---|
| `rt.biz-e.app` | the prod Pulse container (not deployed yet) | Proxied (orange cloud). |
| `rt-test.biz-e.app` | `http://host.docker.internal:8091` (`pulse-test`'s published port) | Proxied. |

The tunnel reaches the test app, admin and MCP the same way (`host.docker.internal:<port>` in
`terraform/cloudflare/main.tf`); `http://pulse-test:8090` works only from a container on `workflow-observability`.

For each route:

- The ingress rule is placed before the catch-all `http_status:404` rule.
- **No cache:** a Cache Rule that bypasses the cache for the hostname. SSE responses already send
  `Cache-Control: no-store`.
- **No buffering or compression** on the stream. Cloudflare passes `text/event-stream` through
  unbuffered. Don't enable Rocket Loader or any page optimisations for the hostname.
- **WebSockets** enabled on the zone (Network → WebSockets). It's on by default.
- Leave Cloudflare's 100-second idle timeout alone: the 25s heartbeat keeps streams open.
- No Cloudflare Access policy on these hostnames. The ticket is the credential; Access would demand
  a cookie that `EventSource` does not send cross-origin.
- `/metrics` must not be routed. It listens on `PULSE_METRICS_ADDR` inside the container network.
- **Redact the `ticket` query parameter in request-URL logging** at the tunnel and at any proxy or
  log pipeline in front of Pulse (Cloudflare Logpush fields, a reverse proxy's access log). The
  ticket is a bearer credential for up to 60 seconds. Pulse never logs it, but `EventSource` can
  only send it in the URL, so anything upstream that logs full URLs would record it.

Then set, per environment: Pulse `PULSE_ALLOWED_ORIGINS=https://biz-e.app` (or the test app's
origin) and `PULSE_TRUST_CF_HEADER=true`; Flask `[realtime] enabled = true`,
`public_url = https://rt.biz-e.app` (or `rt-test`) and `PULSE_TICKET_SECRET` in both.

## Running more than one instance

Each instance holds its own `LISTEN` and sees every hint, so fan-out works with N instances behind
any load balancer. Two things are per instance today:

- **Replay protection.** Spent ticket ids are remembered per process, so within its 60 seconds a
  ticket could be used once on each instance. Fix this with a shared store (Postgres or Valkey)
  before running more than one instance.
- **Resume.** A `Last-Event-ID` from another instance's epoch gets `pulse.resync`, and the client
  refetches once. This is harmless.

Past that, put NATS or Redis behind the bus: `internal/bus` is the only code that knows about
Postgres.

## Load (one instance, local, 2026-11-29)

These are the MR numbers. The load generator ran on the same machine as Pulse (WSL2).

- 5,000 concurrent SSE clients opened in 0.55s, with none refused.
- 50 hints over real Postgres NOTIFY: 25 broadcast to all 5,000 and 25 to one user each, for 125,025
  deliveries. All of them were received and no client was dropped.
- Latency from NOTIFY to client: p50 6.1 ms, p90 9.8 ms, p99 17.6 ms, max 24.0 ms.
- Memory: RSS 12.7 MB idle, 191.5 MB with 5,000 clients (about 37 KB per connection, mostly net/http's
  per-connection buffers and two goroutine stacks). 10,000 clients would need about 380 MB.
