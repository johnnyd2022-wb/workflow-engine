# SPEC: be-cache
status: approved-unattended
name: be-cache: a dedicated Valkey, one tenant-safe cached read (Home sales figures), and a CI cache dependency graph
slug: be-cache
wb: PERF-CACHE (supersedes PERF-SWEEP)
brief: `.agents/tmp/briefs/be-cache-20261130.md` (the founder's brief, verbatim, is the source of truth)
plan: `.agents/plans/be-cache.md`

## Description

Add application caching without rewriting the stack. Three parts ship together:

1. **be-cache**, a Valkey instance that only holds disposable cached values. It is separate from the
   Valkey that already serves rate limiting (`valkey-test` / `valkey-prod`,
   `app/api/ratelimit_store.py`), so cache memory pressure, eviction or an outage never touches sign-in
   limits.
2. **`app/core/cache/`**, a small shared cache API (`@cached`), and exactly one cached use case:
   **Home's sales figures** (`app/features/crm/services/home_sales.py`, read by `CRMService.get_dashboard_overview` / `daily_sales_for_period`), the Xero-derived numbers
   inside `/api/core/dashboard/summary`.
3. **`scripts/cache_graph.py`**, a repo-native AST analyser that builds the dependency graph of every
   `@cached` root, compares inferred reads with declared dependencies, lists every writer of those
   tables and how its write is invalidated, and fails CI on drift. CI job `cache_graph`.

Plus a ranked performance backlog (`.agents/reports/perf/2026-11-backlog.md`). None of the backlog is
implemented here.

## Why this use case (evidence: `scripts/perf_cache_baseline.py`, SYNTHETIC data)

The summary is fetched on every Home load, every 60 s by every visible Home tab (`dashboard.js:622`),
and again by every open Home tab after any colleague's change (`dashboard.js:600`, 500 ms debounce).
Measured in-process (no network, no TLS, one thread, warm Postgres), one synthetic tenant shaped like
Whistlebird Ltd:

| scale | summary p50 / p95 | statements | sales block (overview + daily MTD + config) |
|---|---|---|---|
| 1x (417 invoices) | 40.4 / 45.5 ms | 44 | 7.4 ms |
| 10x (4,170 invoices) | 55.5 / 61.3 ms | 44 | 13.3 ms |

Candidates rejected:

- **Compliance checks** (`compliance.check_results`, 14 ms): authoritative compliance decisions, some
  sub-day time-sensitive; the DAG-heavy slice is already cached in Postgres (`system_findings_cache`).
  Out of scope by the brief's rule.
- **Audit log** (10 ms): `entity_events` changes on every mutation, including logins, and the Home
  refetch is itself triggered by those events, so the hit rate would be near zero exactly when load
  peaks.
- **The whole summary**: depends on permissions, tasks, live compliance, planning and the clock; no
  narrow dependency set.

The sales figures are bounded (two months of invoices + credit notes, one receivables sum, one month of
daily totals), display-only (no allocation, stock or compliance decision reads them), change only when
invoices, credit notes or the costing base currency change (Xero sync, credit-note returns, costing
settings), and grow with invoice history.

## Cached result

`home_sales_figures(session, org_id, today)` returns
`{"current_month_revenue": Decimal, "previous_month_revenue": Decimal, "outstanding_receivables": float,
"daily_mtd": [ {day, total, invoiced_inc_gst, invoice_count, currency, not_converted, ex_gst_unknown} ]}`
— exactly what `CRMService.get_dashboard_overview` and `daily_sales_for_period` computed before, from
the same repository calls. The route converts to floats exactly as before, so the response is
byte-identical. `home_sales_figures.uncached(...)` is the reference implementation.

Not cached (stay live every request): open CRM tasks, the traceability config (baseline target), the
permission check, everything else in the summary.

## Dependency set, key, permission model, freshness

- **Declared dependencies** (tables): `xero_invoices`, `xero_credit_notes`, `costing_settings`.
  The analyser infers the same set from code; the registry and the migration's trigger list must agree.
- **Key**: `bc:1:home_sales_figures:<version>:<fingerprint>:<org_id>:g<generation>:<args-hash>`.
  `org_id` comes from `g.current_org_id` (set by tenant middleware after auth); the decorator refuses a
  call whose `org_id` differs from the request's. Args: `today` (ISO date). `version` is a manual bump;
  `fingerprint` is the analyser's hash of the root's transitive code (`app/core/cache/graph_lock.json`),
  so a code change gets new keys on deploy without anyone remembering to bump.
- **Permission model**: the figures are per organisation, identical for every user allowed to see them.
  The route checks `crm_enabled` and `sales.view` on **every** request **before** the cache is read, so
  a revoked permission takes effect on the next request. Users without `sales.view` never reach the
  cache.
- **Freshness**: exact for every committed write to the three tables (see invalidation). Time: the key
  carries `today`, so month and day boundaries roll over with the date the route already uses.
  TTL 6 h is a backstop, not the correctness mechanism.

## Invalidation design (generation tokens in Postgres)

- New table `cache_generations (org_id, table_name, generation)`; global sequence
  `cache_generation_seq`, started at the migration's epoch-ms so a downgrade/upgrade never reuses a value.
- Statement-level `AFTER INSERT/UPDATE/DELETE` triggers (transition tables) on every declared table bump
  `generation = nextval(...)` for each org whose rows the statement touched (old and new org on update);
  `TRUNCATE` bumps a global row (nil org). Triggers fire for ORM writes, bulk `update()`/`delete()`,
  raw SQL, scripts, cascades and anything outside Python (the future Go service included).
- The bump is in the writer's transaction: it commits or rolls back with the data. **There is no
  commit-to-Valkey window**: nothing has to reach Valkey for a write to invalidate.
- A read takes the token first (`SELECT max(generation) ... WHERE org_id IN (org, nil) AND table_name IN
  deps`), then computes. Read Committed takes a fresh snapshot per statement, so a value is always at
  least as new as its token. A value is stored under its token's key and only ever read under that key:
  an old reader can only write an old-generation key no current reader asks for. Values are immutable
  per key, so there is no fill/invalidate race to lose.
- Valkey empty, restarted, evicted or down: every case is a miss (values only, no version keys in
  Valkey), never a stale hit.

## Failure behaviour

- Valkey errors or timeouts (connect 100 ms, op 100 ms, pool wait 50 ms) fall back to computing from
  Postgres, and open a per-process circuit for 10 s so an outage doesn't add a timeout to every request.
  Fallback load equals today's uncached load; no retries.
- Stampede: `SET lock NX PX 5000` with a random owner token, owner-safe release (compare-and-delete
  script). A loser polls for the value for up to 150 ms, then computes itself (bounded duplicate work,
  never an unbounded wait). Stale serving is not permitted.
- Values above 256 KB are not stored. Serialization is JSON with tagged Decimal/date/datetime/UUID;
  anything else refuses to cache (and is counted). Never pickle.
- Nested `@cached` calls are refused at runtime and flagged by the analyser.

## Flag and rollback

`[cache] enabled` (local true, test true, **prod false**). `BIZE_CACHE_ENABLED=0|1` overrides it.
Disabled, or no `[cache] host`, or no password: every call runs the uncached reference, no Valkey
connection is made. Rollback: set `enabled = false` (or the env var) and restart; nothing else depends
on the cache. Removing it entirely: `alembic downgrade` the migration (drops triggers, table, sequence).

## Acceptance criteria

- AC1 Cold, warm, expired and bypassed reads equal `uncached()` exactly (types included: Decimal stays
  Decimal).
- AC2 Two orgs never see each other's values; a user without `sales.view` gets no sales figures even when
  the cache is warm for the org; revoking `sales.view` hides them on the next request; different `today`
  values get different keys.
- AC3 Insert, update (including an org move), delete, `TRUNCATE` and bulk update on each dependency table
  change the result after commit; a rolled-back write does not change the generation.
- AC4 A reader that took its token before a concurrent write commits cannot make a later reader see its
  value (threaded test against the real DB and Valkey).
- AC5 Valkey down (connection refused), restarted/emptied, keys evicted: results stay equal to the
  reference; the circuit opens and closes.
- AC6 Analyser fixtures: a new transitive read, an uncovered writer, an unresolved call, recursion and a
  nested cache each fail with a useful diagnostic; a covered change passes and is reported. The real
  repo passes and infers `{xero_invoices, xero_credit_notes, costing_settings}` for `home_sales_figures`.
- AC7 Runtime observation: the statements `uncached()` runs touch only declared tables.
- AC8 `/api/core/dashboard/summary` responses are identical with the cache on and off.

## assumptions

- A1 (unattended) Sales figures were chosen over audit log and compliance (evidence above). Rejected
  alternatives are in the MR.
- A2 Org-level shared cache is acceptable because the permission gate runs before every read and the
  figures do not vary by user.
- A3 Generation triggers on three low-write tables cost one row upsert per write statement per org; the
  Xero sync is the heaviest writer. Not proposed for hot tables (inventory) without measuring.
- A4 be-cache runs with no persistence (`save ""`, `appendonly no`), `maxmemory 64mb`,
  `allkeys-lru`, `maxclients 256`. Prod stays off until the founder enables it.
- A5 TLS between app and be-cache is not used: both run on one host's private Docker network with no
  published port, the same boundary the existing Valkey uses. Revisit if they are ever split across hosts.
