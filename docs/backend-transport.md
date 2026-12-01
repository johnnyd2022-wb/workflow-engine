# PostgreSQL and be-cache transport

`BE_BACKEND_TRANSPORT=tcp|unix` is read when Python loads its configuration. TCP is the
default. The setting selects both the PostgreSQL endpoint and the dedicated be-cache endpoint.
SQLAlchemy, Alembic and Python jobs using the shared config select the same PostgreSQL
endpoint. The rate-limit Valkey and the MCP service keep their existing TCP settings. Pulse
(!778) is a separate deployment and keeps its PostgreSQL TCP connection. The workload uses
the existing changes endpoint and holds the realtime workload constant (no Pulse processes).

The Flask workers keep their existing per-process pools. Gunicorn starts two gthread
workers with four threads each in this Compose stack, without preloading the application.
Postgres uses the same database, role, pool limits and password. The cache keeps its
existing serializers, DB index, timeouts, retry policy and circuit breaker. A cache outage
can still cause the application to compute the result from Postgres, and the benchmark
records and rejects fallback or unexpected bypass during cache-enabled measurements.

## Single-host Compose

Use Linux and Docker Compose v2. The Compose file is a standalone stack with no published
backend or application ports. Application traffic can reach it through a private Compose
network. Supply the database, cache, rate-limit and Flask secrets with the deployment's
existing secret loader, using `POSTGRES_PASSWORD`, `BE_CACHE_PASSWORD`, `VALKEY_PASSWORD`
and `FLASK_SECRET_KEY`. Supply the existing Google and Xero credentials when configured.
The default is an isolated test environment, with `workflow-engine-test_transport`
as its database. Use a fresh project for rehearsals. For a future application deployment,
set `BE_STACK_ENVIRONMENT=prod` and `BE_STACK_DATABASE=workflow-engine`. Retain the
deployment's reverse proxy, evidence and process-document mounts. Give the app's
non-root UID write access to those app data mounts. When adopting an existing PostgreSQL
volume, map it as the project's `db_data` volume with a Compose override before startup.
Keep the data volume mounted at `/var/lib/postgresql/data`.

```bash
docker compose -p be-transport-dev -f docker-compose.backend-transport.yml build app
docker compose -p be-transport-dev -f docker-compose.backend-transport.yml up -d --wait db be-cache rate-limit
docker compose -p be-transport-dev -f docker-compose.backend-transport.yml \
  run --rm --no-deps runner /app/.venv/bin/alembic upgrade head
BE_BACKEND_TRANSPORT=tcp docker compose -p be-transport-dev -f docker-compose.backend-transport.yml up -d app
```

Change modes by recreating the Python service with the desired environment. Invoke migration
and job containers with the same mode. Persist the value in the project's deployment
environment for subsequent invocations. A regular Compose restart retains the previous
container environment.

```bash
export BE_BACKEND_TRANSPORT=unix
docker compose -p be-transport-dev -f docker-compose.backend-transport.yml \
  up -d --wait --no-deps --force-recreate app
docker compose -p be-transport-dev -f docker-compose.backend-transport.yml \
  exec -T app /app/.venv/bin/python -m scripts.backend_transport_probe

export BE_BACKEND_TRANSPORT=tcp
docker compose -p be-transport-dev -f docker-compose.backend-transport.yml \
  up -d --wait --no-deps --force-recreate app
```

For Python deployments outside this Compose file, set `BE_POSTGRES_SOCKET_DIR` and
`BE_CACHE_SOCKET_PATH` to the endpoints visible to the application. They default to
`/run/be-postgres` and `/run/be-cache/valkey.sock`. Keep both directory mounts aligned
with their respective server listeners. TCP continues to use the INI host and port, with
optional `BE_POSTGRES_HOST` / `BE_POSTGRES_PORT` and `BE_CACHE_HOST` / `BE_CACHE_PORT`
overrides for network aliases. `BIZE_CACHE_ENABLED` retains its existing cache on/off
semantics. The transport selection rejects a conflicting `BIZE_CACHE_URL`
override. Start-up logs `backend.transport` with the selected endpoints and cache state.

The two server socket volumes are distinct from each other and from
`/var/lib/postgresql/data`. Directories are owned by the server user and GID 20000 with
mode `2750`. The servers create group-accessible `0770` sockets and the non-root app
mounts both directories read-only with supplementary GID 20000. Only the app and the
respective server mount each volume. Recreating the socket files during a backend restart
works through the directory mount. Postgres' private bootstrap socket uses the same HBA.
The checked-in HBA requires SCRAM for local and TCP connections, including for already
initialized volumes. A volume with only MD5 password verifiers would need SCRAM enrollment
before running with this HBA. Valkey uses one password-backed default ACL for both
listeners, equivalent to the existing password-protected cache service.

The benchmark stack uses plaintext TCP on a host-local Docker bridge for both backends.
The probe records PostgreSQL's negotiated TLS state. Unix-domain PostgreSQL cannot use
TLS. The app rejects switching to Unix when its PostgreSQL TLS policy requires encryption
or certificate verification. Run an encrypted TCP deployment as a separate comparison
and report the TLS difference.

## Run the comparison

Run this command from a checkout on the development host or the eventual Linux benchmark host.

```bash
python3 scripts/benchmark_backend_transport.py --out /tmp/biz-e-backend-transport
```

The workflow uses a fresh Compose project and private seeded test database. It builds the
application image, creates synthetic credentials, migrates once, alternates mode order
across three pairs, and removes its containers and volumes afterward. It writes host
metadata, per-window JSON Lines and a comparison JSON with medians, run ranges, and
absolute and percentage deltas. Review each run's verification, cache counters, error
counts and achieved write rate before interpreting the latency.

- Components use the same redis-py and SQLAlchemy factories as the application.
  Timings cover 256-byte and 8-KiB pooled GETs, `SELECT 1`, the production generation
  token read, and the production token-plus-cache-hit path including deserialization.
  Pooled cases run sequentially and with four concurrent threads. Connection establishment
  is reported separately, including authentication. SQL counts include cursor statements
  such as savepoints and exclude ping, transaction cleanup and server-internal statements.
  Valkey measurements use server command counts, which also include health-check traffic.
- Application windows reuse the cache MR's in-process Flask test client and synthetic
  fixture. Each uses four reader processes and a writer targeting about five committed
  invoice writes per second. The 60/20/20 mix is Home summary, system findings and changes.
  There are six 3× tenants and a separate 10× tenant scenario. Timed mutations are removed
  between cases and PostgreSQL's real generation triggers advance the tokens.
- The primary closed-loop case starts warm with both backends switched together. Other
  windows cover cache off, a cache cleared after warm-up, a larger tenant, and offered
  loads of 40 and 120 requests/second. Increase or decrease both rates with `--client-rps`
  for a host near saturation. Fixed-rate latency starts at the scheduled arrival
  and includes queuing in the reader. The output reports unserved offered arrivals.
  The default timed application windows are 60 seconds after warm-up.
- Application CPU is reader-process CPU per completed request. Container CPU is CPU
  seconds and mean cores over a timed window. The app container includes the writer
  and Flask test-client overhead, which cannot be separated from Flask request CPU
  with this in-process client. Container memory is measured at window boundaries and
  includes cgroup page cache, where exposed. Pool checkout peaks and cache client counts
  are observations of utilization. Pool wait time is unavailable from this harness.
- Test-client requests measure Flask, cache and DB behavior under contention but
  exclude Gunicorn dispatch, HTTP/TLS request handling, browser latency and the reverse
  proxy. The synthetic write mix stresses cache invalidation. Keep correctness runs,
  CI and other load out of timed windows. Start early enough that all runs finish
  before local midnight, when date-sensitive fixture data and cache keys can change.

Run the stop/start, password and permission probes separately against the disposable
project. This holds the same client pools open across the DB and Valkey restarts.

```bash
python3 scripts/check_backend_transport_stack.py --project be-transport-dev
```

Read the [development results](backend-transport-results/report.md) before changing the
deployment default.
