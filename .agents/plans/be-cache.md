# Plan: be-cache (wb PERF-CACHE)

Brief: `.agents/tmp/briefs/be-cache-20261130.md`. Spec: `.agents/specs/be-cache.md`. Ops: `docs/be-cache.md`.
Backlog: `.agents/reports/perf/2026-11-backlog.md`. Worktree `be-cache-20261130`, branch `feature/be-cache`,
private DB `workflow-engine-test_cache` (drop it after merge).

## Steps

- [x] Verify the brief's repo facts: an existing Valkey serves rate limiting only (fail-closed store, plus MCP's
      windows); there is no `[redis]` section; Pulse (!778) is unmerged and uses LISTEN/NOTIFY; HTMX is
      `hx-boost` navigation only (128 boosted links, no `hx-get`/`hx-post`); no Cloudflare cache rules in
      `terraform/`.
- [x] Baseline (`scripts/perf_cache_baseline.py`, synthetic, 1x/10x Whistlebird Ltd volumes), per-section
      timing of `/api/core/dashboard/summary`, and selection of the use case (sales figures).
- [x] Spec with ACs, assumptions and rejected alternatives.
- [x] Migration `cache_generations_001`: per-org counter, incarnation, deferred row triggers (revised after the
      MR !779 review; reversible; up/down/up run
      on the private DB).
- [x] `app/core/cache/`: settings, codec, store (pool, timeouts, circuit), generations, `@cached`, metrics, observe.
- [x] The use case: `home_sales_figures`, read by `CRMService.get_dashboard_overview` / `daily_sales_for_period`,
      read once per request (`fn.for_request`). Its one-pass repository read (`home_revenue`) takes the uncached
      summary from 44 to 41 statements and keeps `get_dashboard_overview` at its pinned 5.
- [x] `Cache-Control: private, no-store` on the summary.
- [x] be-cache container: `scripts/run_be_cache.sh`, `resolve_be_cache_password`, optional wiring in
      `run_test.sh` / `run_prod.sh`, `[cache]` in every ini (prod off).
- [x] `scripts/cache_graph.py` + `graph_lock.json` + CI job `cache_graph`.
- [x] Tests: `tests/test_be_cache.py` (ACs 1-5, 7, 8), `tests/test_cache_graph.py` (AC6),
      `tests/test_run_be_cache.py`; mutation spot-checks on both.
- [x] Docs: `docs/be-cache.md`.
- [x] Before/after under load (`scripts/perf_cache_load.py`): off / on / cold / outage, multiple tenants, overlapping writes.
- [x] Ranked backlog (covers PERF-SWEEP's intent).
- [x] Full suite, ruff, semgrep, gitleaks, OpenAPI check; commit chain; MR; green pipeline; wb `in_review`; hc notify.

## Decisions taken unattended (also in the MR)

1. Sales figures over audit log or compliance checks (evidence in the spec).
2. Generation tokens in Postgres, bumped by triggers, instead of Valkey-side version keys or ORM hooks. This
   removes the commit-to-Valkey gap and covers every writer. The cost is one row upsert per write statement on
   the three tables.
3. A separate script (`run_be_cache.sh`) instead of new targets in `run_valkey.sh`, so the rate-limit
   script and its pinned tests stay untouched.
4. Prod deploy starts be-cache only when its KeePassXC entry exists, and never fails the deploy over it.
   `prod_secrets.py` is unchanged, so no new required secret.
5. The suite runs with the cache off (`tests/conftest.py`); cache tests turn it on against a Valkey they own.
6. Core owns every mechanism (including per-request reuse, `fn.for_request`, and shared test support
   `tests/cache_support.py`); a feature owns only its decorated function. The per-table trigger DDL is copied
   into each migration on purpose (migrations never import app code); the analyser and the trigger test check it.
7. After the independent Codex review of !779 (`/tmp/review-mr779.md`): invalidation redesigned to a per-org
   counter bumped at commit by deferred row triggers, private-write bypass, install incarnation, HMAC-signed
   values, review targets traversed by the analyser, test-deploy wiring fixed. Regressions in
   `tests/test_be_cache_review.py`.
