# be-cache candidate audit, 2026-11-30 (follow-up to MR !779)

The founder asked for every place be-cache can be used with no potential for tenant leakage, with tenant
security enforced in the core function, ranked by performance impact, then implemented biggest first.

## Method

1. **Measured** every parameter-free `GET /api/...` route (75 answered 2xx, 50 refused or not
   subscribed, 55 need path params) for a synthetic tenant at 10× Whistlebird Ltd volume:
   `scripts/perf_cache_audit.py` (in-process; app CPU, statements, bytes, tables actually touched).
   The CPU figures in this run are inflated about 2× by a concurrent CI pipeline on the host, so
   compare routes with each other, not with the MR !779 numbers.
2. **Probed** each candidate statically with the CI analyser: `scripts/cache_graph.py --probe
   module:func` analyses a function as if it were cached. It reports every table it can reach, every
   writer, and every unresolved boundary. A runtime trace shows only the branches the synthetic data
   reaches, and twice it hid an inventory dependency (see "Excluded").
3. **Classified** each candidate's leak surface: whether the result varies by user, by permission, by
   site scope, or by time, and whether it is authoritative (stock, compliance, allocation decisions).

## Leak surfaces, and what core now enforces (follow-up MR)

| Surface | Mitigation in `app/core/cache` (enforced for every cached function) |
|---|---|
| Wrong org in a key (bug, collision, copied entry) | Every stored value is **HMAC-signed for its exact key**, which contains the org (MR !779). A value under the wrong key fails verification and is a miss, never a hit |
| A value carrying another org's rows | At fill time, any `org_id` field in the value that differs from the key's org **refuses the store** (`foreign_org` metric) |
| The caller forgot the permission check | `@cached(..., requires=("sales.view",))`: the decorator checks `g.current_user` **before** reading the cache, and raises `CachePermissionError` |
| A result that differs per user or permission set | `scope="permissions"` puts a hash of the user's effective permission set in the key |
| Site-limited staff | A request whose site scope is not "all" never reads or fills the cache (already in !779) |
| Untrusted org argument | `org_id` must equal `g.current_org_id` on every call (already in !779) |
| Shared HTTP caches | Cached endpoints send `private, no-store` |

## Ranked candidates

Impact estimate = cacheable CPU × expected calls per active user-hour × expected hit rate. Call rates are
**estimates** from the front-end code (production traffic is unknown).

| # | Candidate | Cacheable cost (10×) | Calls/user-hour (est.) | Deps (static probe) | Token | Leak surface | Verdict |
|---|---|---|---|---|---|---|---|
| 1 | **Home activity block**: audit log day/week, event series, operator count (`dashboard_routes._dashboard_event_log_period`, `_dashboard_event_counts_by_day`) | ~14 ms CPU, 10 of 41 statements | 60 per visible Home tab (60 s timer), plus one per colleague change | `entity_events` only | `max(seq)` per org: append-only, gap-free, written only by `EventWriter` (NOT NULL, no default), so **no triggers on a hot table** | org data; time (today and week boundaries go in the key) | **Do 1st.** Highest frequency. Hits come from timer polls and from other tabs in the same org. |
| 2 | **Sales monthly trend** (`CRMService.monthly_sales`, `/api/crm/analytics/monthly-sales`) | ~58 ms CPU | 2–4 per Sales user | `xero_invoices`, `xero_credit_notes`, `costing_settings`, **already trigger-covered** | existing generations | org data; clock (`today` goes in the key) | **Do 2nd.** Cheap; no new triggers. |
| 3 | **Sales overview analytics** (the invoice-derived parts of `CRMService.get_overview`: trend, top products and customers, product summary, contact completeness) | ~50 of 72 ms CPU | 3–6 per Sales user | invoices, credit notes, line items, `product_mappings`, `xero_contacts`, `costing_settings`, `crm_sales_traceability_config` | generations: **4 new trigger tables** (all Xero-sync or settings writers) | org data; tasks and compliance profiles stay live | **Do 3rd.** Needs a migration. |
| 4 | OpenAPI narrowed document (`openapi.document.narrow`) | ~43 ms CPU, 300 KB | per MCP session start (unknown, low) | `org_roles` plus the build | generations on `org_roles` | varies by permission set and token type | Later. Needs `scope="permissions"`; MCP traffic unknown. |

## Excluded (unsafe or not worth it), with the evidence

| Candidate | Why not |
|---|---|
| `/api/core/inventory` (5.0 MB, highest CPU) | Quantity-authoritative and write-hot. **Page it instead** (backlog #1). |
| `/api/core/planner/cover` (132 ms CPU, 156 B) | The runtime trace showed only sales tables. The static probe reaches `inventory_items`, `executions`, `lot_holds`, contract orders and planning batches, through 32 functions and 21 unresolved dispatches: an authoritative stock decision. |
| `/api/crm/matching` review queue (110 ms) | Probe reaches `inventory_items` (lot candidates): allocation decisions. |
| `/api/core/system-findings`, compliance checks | Authoritative compliance and sub-day time rules; the DAG slice is already cached in Postgres. |
| `/api/core/executions`, `stock-position`, `final-products`, `out-of-stock`, `hub/overview` | Inventory and execution tables, write-hot; page or slim instead. |
| `/api/crm/invoices` (57 statements) | An N+1 to fix, not to cache. |
| `/api/core/getting-started` | About 10 tables across features, and it disappears once setup is done. |

## Implementation order (follow-up MR, stacked on !779)

1. Core tenant security (table above), plus an `entity_events` sequence token source.
2. Home activity block.
3. Sales monthly trend.
4. Sales overview analytics (migration adding triggers on 4 tables).

Each step comes with reference-equality, isolation, invalidation and analyser coverage. Stop where the
measured benefit no longer pays for the dependency surface.

## Results (implemented in the follow-up MR)

Synthetic 10× tenant, in-process, cache off → on (warm), 60 runs for the summary and 5 for the Sales
endpoints. These compare with each other; they are not production latency.

| Item | Endpoint | p50 | App CPU | Statements |
|---|---|---|---|---|
| 0 + 1 (sales figures + activity) | `/api/core/dashboard/summary` | 60.0 → 30.8 ms (−49%), p95 67.9 → 35.2 | 34.6 → 18.9 ms (−45%) | 41 → 36 |
| 2 | `/api/crm/analytics/monthly-sales` | 29 → 6 ms (−79%) | 23 → 4 ms | 6 → 6 |
| 3 | `/api/crm/overview` | 53 → 8 ms (−85%) | 40 → 5 ms | 21 → 9 |

(Measured on the final core: !779 at `65245f89`, after the Codex review's redesign.)

Item 4 (OpenAPI for MCP) is **deferred**. Its traffic is unknown and probably low, and it needs
permission-scoped keys plus triggers on `org_roles`. Revisit with MCP request metrics.

The analyser earned its keep during this work:
- It found the `entity_events` UPDATE writers in the replay scripts. That is why `cache_generations_002` exists.
- It showed that `planner/cover` and the matching queue reach inventory, so they are excluded.
- It inferred item 3's seven tables through 29 functions before any migration was written.
