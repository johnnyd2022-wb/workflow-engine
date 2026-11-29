# be-cache: application caching

wb PERF-CACHE. Spec: `.agents/specs/be-cache.md`. Code: `app/core/cache/`. CI audit: `scripts/cache_graph.py`.

be-cache is a Valkey instance that holds **only disposable cached values**. Today it serves one thing:
Home's Xero sales figures (`app/features/crm/services/home_sales.py`). Prod ships with it **off**.

## What is where

| Piece | Where |
|---|---|
| Container | `scripts/run_be_cache.sh [test\|prod\|local]` → `be-cache-test`, `be-cache-prod`, `be-cache-local` |
| Config | `[cache]` in `app/config/{local,test,prod}.ini` (`enabled`, `host`, `port`, `db`, `ttl_seconds`) |
| Secret | `BE_CACHE_PASSWORD`; KeePassXC `workflow-engine/BE_CACHE_PASSWORD_{LOCAL,TEST,PROD}` |
| Overrides | `BIZE_CACHE_ENABLED=0\|1`, `BIZE_CACHE_URL=redis://...` (tests, scripts) |
| Invalidation | table `cache_generations`, sequence `cache_generation_seq`, triggers `cache_gen_{ins,upd,del,trunc}` (migration `cache_generations_001`) |
| API | `@cached(name, depends_on=(tables...), version=N)` in `app/core/cache/readthrough.py` |
| Graph lock | `app/core/cache/graph_lock.json` (fingerprints + reviewed boundaries) |
| CI | job `cache_graph` (artifacts `cache-graph.{json,md,dot}`) |
| Measurements | `scripts/perf_cache_baseline.py`, `scripts/perf_cache_load.py` (synthetic, private DB only) |

## Adding a cached read to a feature

The split: **core owns all the machinery** (`app/core/cache/`: keys, tenant check, codec, store,
circuit, stampede lock, generation tokens, metrics, per-request reuse). **A feature owns only its
function**, in its own package (`app/features/<slug>/services/...`), and never calls Valkey or
invalidates anything itself.

1. Write the computation as a plain function in the feature, `(session, org_id, *, <result-changing
   args>)`, returning JSON-able data (Decimal, date, datetime, UUID, tuple allowed). Decorate it:

   ```python
   from app.core.cache import cached

   @cached("sales_overview", depends_on=("xero_invoices", "xero_invoice_line_items"), version=1)
   def sales_overview(session, org_id, *, month: date) -> dict: ...
   ```

   Callers check permissions first, then call it with `g.current_org_id`. If two callers in one read-only
   request need the same value, both use `sales_overview.for_request(...)` (computed once per request).
   `sales_overview.uncached(...)` is the reference.
2. Run `python3 scripts/cache_graph.py`. It infers what the code reads. Any table not yet trigger-covered
   is reported as `Uncovered writer`, together with its writers.
3. For each new table, add a migration that installs the four triggers and lists the table in
   `CACHE_GENERATION_TABLES_ADDED`. Copy the per-table `CREATE TRIGGER` block from `cache_generations_001`;
   the trigger *functions* already exist. This is the one deliberate copy: migrations in this repo never
   import app code, so history can't change under them. The analyser and
   `tests/test_be_cache.py::test_every_dependency_table_carries_all_four_triggers` check that the copy is right.
4. Review any `Unresolved` items, then `--write` the fingerprint into `graph_lock.json`.
5. Tests: import `be_cache` and `assert_reads_within_declaration` from `tests/cache_support.py`. Write a
   reference-equality test (cold, warm, off), a write-then-read test per dependency table, and an isolation
   test. The registry-wide checks (triggers, analyser, fingerprints) already cover the new cache.

What core deliberately does **not** do: global (non-tenant) caches, per-user caches, and stale-while-
revalidate. Each would add a key or a freshness mode that the one use case doesn't need. Add one when a
measured use case does, in `readthrough.py`, not in the feature.

## Why a separate Valkey

The existing Valkey (`valkey-test` / `valkey-prod`, `scripts/run_valkey.sh`) holds rate-limit counts,
and its store fails closed: if it is unavailable, rate-limited routes return 503
(`app/api/ratelimit_store.py`). A key prefix or a different logical database inside that instance would
still share its memory, eviction and failures, so cache pressure could evict sign-in counters, and a cache
problem could take sign-in down. be-cache is its own container with its own password, memory cap and eviction policy.
Rate limiting is unchanged.

Same conventions as the rate-limit Valkey: the pinned image `valkey/valkey:9.1.3`, the password passed by
name (`REDISCLI_AUTH`) and written into the server config on stdin (never on a command line),
`--user valkey`, `no-new-privileges`, a PING health check, idempotent start (a healthy container is left
alone; nothing is ever removed). Differences, because nothing in it needs keeping:

- no persistence (`save ""`, `appendonly no`) and no volume: a restart starts empty;
- `maxmemory 64mb` (`BE_CACHE_MAXMEMORY`), `maxmemory-policy allkeys-lru`; container `--memory 128m`;
- `maxclients 256`; each app process opens at most 8 connections (`BlockingConnectionPool`);
- test and prod: no published port, only the app's Docker network. Local publishes `127.0.0.1:6390` only.

**Client compatibility.** The app uses `redis==8.1.0` (already locked, for rate limiting). The cache
uses GET, SET with EX/PX/NX, and EVALSHA/EVAL for the owner-safe unlock. All of these are in Valkey 7.2+
over RESP2, and the tests run against the same 9.1.3 image. No migration was needed: nothing existing
moves to be-cache.

**Transport.** No TLS: app and be-cache share one host's private Docker network with no published
port, the same boundary as the rate-limit Valkey and Postgres. If they ever run on different hosts, use
`rediss://` with Valkey's TLS port, or keep them on one private network.

## How a read works

```
route (auth + tenant middleware ran) -> permission check (sales.view) -> home_sales_figures(session, g.current_org_id, today=...)
  1. token  = SELECT max(generation) FROM cache_generations WHERE org_id IN (org, nil) AND table_name IN deps   [Postgres, own session]
  2. key    = bc:1:home_sales_figures:<version>:<fingerprint>:<org>:g<token>:<hash(today)>
  3. GET key                     -> hit: decode (JSON, tagged Decimal/date/datetime/UUID) and return
  4. SET key:lock NX PX 5000     -> won: compute from Postgres, SET key EX ttl, release lock (compare-and-delete)
                                  -> lost: poll GET for 150 ms, else compute (bounded duplicate work)
  any be-cache error/timeout (100 ms) -> compute from Postgres, open the circuit for 10 s
```

- **Tenant.** `org_id` must equal `g.current_org_id` inside a request (`UntrustedTenantError`
  otherwise). It is part of every key.
- **Permissions.** The figures are the same for every user in the organisation who may see them. The
  caller checks `crm_enabled` and `sales.view` on every request *before* the call. A user without
  permission never reaches the cache, and revoking permission takes effect on the next request.
- **Site scope.** A request whose staff site scope is not "all sites" (`g.staff_site_scope`) never reads
  or fills the cache: it computes. Today such users are refused before any handler runs; this keeps an
  org-level value from crossing site scopes once selected-site roles are switched on.
- **Key inputs.** Every keyword argument, canonicalised (sorted, codec-encoded, hashed). `today` is the
  only one, which is why month and day boundaries need no special expiry.
- **Nesting.** A cached function calling another raises `NestedCacheError`, and the analyser flags it.

## Invalidation and freshness

Triggers on `xero_invoices`, `xero_credit_notes` and `costing_settings` bump the org's generation (from
one global, never-reused sequence) in the **writer's own transaction**. So:

- **There is no gap between commit and invalidation.** Nothing has to reach Valkey for a write to
  take effect, so there is no lost invalidation, outbox or replay. The next reader's token is new, so
  its key is new.
- **Rollback.** A rolled-back bump is never visible, and nobody else ever asks for that key. A
  request that has written and not yet committed sees its own bump and keys its value privately.
- **Every writer is covered**, including the ORM, bulk `query.update()`, raw SQL, scripts, cascades and
  the future Go service: the triggers are in Postgres. `TRUNCATE` bumps a nil-org row that every token
  read includes.
- **Races.** A value is stored under the token read *before* computing (Read Committed takes a fresh
  snapshot per statement, so the value is at least that new). An old reader can only fill an
  old-generation key that no current reader asks for. Values are immutable per key.
- **After an outage, restart or eviction**, Valkey holds only values, never tokens. Empty means a miss,
  never a stale hit. There is no recovery procedure.
- **Freshness contract:** exact for committed writes to the three tables. `ttl_seconds` (6 h) is only a
  memory backstop. The Xero sync's own timing (how stale the local copy of Xero is) is unchanged.

Writers today (from `cache_graph.py`): the Xero sync (`XeroInvoiceRepository.upsert_invoice`,
`mark_missing_as_deleted`, `XeroCreditNoteRepository.upsert/mark_missing_as_deleted/...`), costing
settings (`set_settings`, `enable_costing`), and seed scripts (`ui_shots.py`, `demo_orgs.py`). Org
purges and test cleanups delete rows with dynamic SQL, which the triggers also see.

**Cost of the triggers.** Each write statement on those tables upserts one `cache_generations` row per
org it touched, taking that row's lock until commit. Two transactions writing the same org's invoices
serialise on that row. The Xero sync is the only bulk writer and runs per org. Do not put these triggers
on hot tables (inventory, events) without measuring: use a cheaper token there, such as
`entity_events.seq`.

## Eviction

`allkeys-lru` evicts values and locks. A lost value means a miss and a recompute. A lost lock (unlikely:
5 s TTL) means two fillers compute the same generation's value, which is harmless. No version keys or
invalidation metadata live in Valkey, so eviction can never make anything stale.

## Observability

OpenTelemetry (meter `workflow-engine.cache`), with labels limited to the cache name and a fixed outcome
set; never an org, key or value:

- `cache.requests{cache, outcome}`. Outcomes: `hit`, `miss` (computed and stored), `bypass` (off,
  inactive or circuit open), `fallback` (be-cache failed during the read), `generation_error`,
  `uncacheable`, `lock_wait`, `lock_wait_timeout`, `decode_error`.
- `cache.fill_duration_ms{cache}`: compute time on a miss.
- `cache.store_errors{kind}`: Valkey failures by exception type.
- Log events: `cache.store_unavailable` (once per outage per process), `cache.generation_unavailable`,
  `cache.uncacheable`, `cache.value_too_large`, `cache.generations_missing`.

**Invalidation lag** is zero by construction, so it isn't a metric. Invalidation volume is visible in
Postgres: `SELECT table_name, count(*), max(changed_at) FROM cache_generations GROUP BY 1`.
**Fallback load** is `bypass` + `fallback` + `generation_error`, each of which is one uncached compute:
today's load, never more.

## Turning it on in production (founder)

1. Create the KeePassXC entry `workflow-engine/BE_CACHE_PASSWORD_PROD` (URL-safe characters only, for
   example `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`).
2. Deploy as usual. `run_prod.sh` starts `be-cache-prod` and passes `BE_CACHE_PASSWORD` to the app when
   the password resolves, and never fails the deploy over it. The migration `cache_generations_001`
   runs with the others; the triggers are active even while the cache is off, and cost one row upsert
   per write statement.
3. Set `[cache] enabled = true` in `app/config/prod.ini` (a reviewed MR), deploy, and watch
   `cache.requests` and Home latency.

## Rollback

- **Fast:** set `BIZE_CACHE_ENABLED=0` in the app container's environment, or `enabled = false` in the
  ini, then restart. Every read computes from Postgres exactly as before. No data to clean up.
- **be-cache misbehaving:** `docker stop be-cache-prod`. The circuit opens and reads compute (one 100 ms
  timeout per process per 10 s).
- **Full removal:** `alembic downgrade` past `cache_generations_001` drops the triggers, table and
  sequence. The cache must be off first, or it logs `cache.generations_missing` and computes.

## Rotating the password

Its contents are disposable. Update the KeePassXC entry, `docker rm -f be-cache-<env>` (no volume to
lose), and redeploy (or `scripts/run_be_cache.sh <env>`, then restart the app).

## The CI graph

`python3 scripts/cache_graph.py [--base <ref>] [--json f] [--report f] [--dot f] [--write]`

For each `@cached` root, it walks the call graph from the source: modules, methods, `self.x`, imports
(including function-level ones), local types from constructors and annotated returns, and properties on
`self`. It uses a visited set, so recursion terminates. It infers table reads from ORM model references
and constant `text()` SQL, and finds writers across `app/`, `scripts/` and `bize_mcp/`. It fails on:

| Diagnostic | Meaning | Fix |
|---|---|---|
| `Missing declared dependency: <t>` | code on the root's paths reads `<t>`; the chain is printed | add it to `depends_on` and install triggers on it in a migration |
| `Uncovered writer: <fn> -> <op> <t>` | `<t>` has no generation triggers | add `<t>` to `CACHE_GENERATION_TABLES_ADDED` in a new migration |
| `Unresolved: <kind>: ... @ <fn>` | a dynamic call, reflection, dynamic SQL, external I/O, clock or config read | make it resolvable, or review it and record why under `reviewed` in `graph_lock.json` |
| `Nested cache` | a root reaches another root | call `.uncached()` or merge them |
| `Fingerprint drift` | the root's transitive code changed | review, then `--write`. The fingerprint is in the key, so new code gets new keys on deploy. Bump `version` when only the data's meaning changed |

`--base` reports new and removed reads, changed chains, new writers, new unresolved calls and changed
functions against the merge target. These are informational: a covered change needs no approval.

**Supported constructs and blind spots.** It follows plain calls, methods, `self`/`cls`, typed
attributes and locals, `from`/relative/function-level imports, properties on `self`, and method calls on
unknown receivers when every app method of that name is data-free. It does not see ORM relationship lazy
loads, `__getattr__`, behaviour-changing decorators, callables passed in from callers, or SQL assembled at
runtime. Those become `Unresolved` items where it can tell, and are invisible where it can't (lazy
loads). It cannot prove that semantics are unchanged. **False positives:** a method name shared by a data-touching
repository method and a library method (for example `.add` on a local object) is reported as unresolved,
which is why the sales root carries two reviewed entries. The runtime check
(`app/core/cache/observe.py`, used by `tests/test_be_cache.py`) asserts that the statements the
reference implementation actually runs touch only declared tables. It covers the paths the test data
reaches, not all paths.
