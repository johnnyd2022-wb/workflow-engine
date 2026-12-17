# Semgrep performance suppressions vs. runtime data (PERF-SQLPROF-SEMGREP, 2026-12-01)

Design: `.agents/reports/perf/sql-profiling-assessment.md` section 3d. Runtime data: the sweep in
`.agents/reports/perf/sql-sweep-2026-12-01.md`, read from `bize_dev` `metrics.sql_profile` joined to
`metrics.sql_fingerprints` (runs 670/674/675 = fixture dataset, 673/676/677 = 10x dataset). Code at
`67497008` (`origin/main`). No app code changed in this MR.

**Test applied (from the brief):** a suppressed loop whose scope shows `max_per_scope ≥ 5` is a real N+1
that the suppression hides. `max_per_scope` is the most times one normalised statement ran inside one
request or DAG operation.

## Headline

- **39** performance suppressions exist today, not 34: 22 `sqlalchemy-query-in-for-loop`, 7
  `sqlalchemy-all-without-limit`, 7 `orm-relationship-access-in-loop`, 3 `repository-get-in-for-loop`.
  The assessment's count left out the 3 repository-get ones and the two migration lines that suppress
  several rules at once.
- **3 suppressions meet the ≥ 5 test**, all in `CostingEngine.prime` (`app/features/costing/engine.py`).
  They are chunked bulk loads (1,000 ids per query), and the 10x dataset's 4,670 lots make exactly 5
  chunks. They scale with lots ÷ 1,000, not per row. They meet the brief's test, so they are listed below,
  but the suppression comments are accurate. They are not the real problem in that request.
- **The real N+1 in the same request has no suppression, and no rule sees it.** `costing.get_stock_value`
  runs `CostingEngine._info()` (`engine.py:716-733`, two queries per execution) **183 times** on the 10x
  dataset. The bulk path two blocks up (`engine.py:563/572`, suppressed as "one bulk query per 1,000
  execution IDs") **never ran** in the sweep: neither of its statements appears. So the suppression
  describes a batched path while the request falls through to the per-execution one. This needs a fix
  ticket (not in this MR: app code is out of scope).
- 22 suppressions sit on paths the sweep does not reach: 5 CLI, 4 migrations, 3 Xero sync, 1 demo reset,
  and 9 HTTP routes (writes, the reconciliation match route, execution metadata, contract-order APIs).
  Their runtime behaviour is **unmeasured**, not cleared.

## Suppressions that meet `max_per_scope ≥ 5`

| Site | Rule | Scope (10x) | max_per_scope | Statement | Verdict |
|---|---|---|---|---|---|
| `app/features/costing/engine.py:514` | query-in-for-loop | `costing.get_stock_value`, `costing.list_materials` | 5 | `cost_flows … inventory_item_id IN (…)` | Chunked bulk load: 4,670 lots ÷ 1,000 = 5. Grows with lots ÷ 1,000. Suppression is accurate; scaling is linear in chunks. |
| `app/features/costing/engine.py:537` | query-in-for-loop | same | 5 (6 in `list_materials`) | `lot_cost_entries … IN (…)` | Same. The 6th run is a second `prime()` frontier round. |
| `app/features/costing/engine.py:546` | query-in-for-loop | same | 5 | `purchase_allocations … IN (…)` | Same. |

The unsuppressed `_rows_by_id` load (`engine.py:449`, `inventory_items … id IN (…)`) shows the same 5.

## Every other suppression

"Not swept" means no sweep scope reaches the code. The suppression could still be hiding an N+1; there is
no runtime evidence either way.

| Site | Rule | Scope that reaches it | max_per_scope (10x) | Verdict |
|---|---|---|---|---|
| `app/features/costing/engine.py:563` | query-in-for-loop | `costing.get_stock_value` | 0 (never ran) | Bulk path skipped; `_info()` ran 183× instead (see headline). |
| `app/features/costing/engine.py:572` | query-in-for-loop | `costing.get_stock_value` | 0 (never ran) | As above. |
| `app/features/costing/readiness.py:60` | query-in-for-loop | `costing.readiness_list` | 1 | Clear. |
| `app/features/execution/record_step.py:67` | relationship-in-loop | `record_step.get_record_options` | 1 | Clear: `selectinload` holds. |
| `app/features/execution/record_step.py:163` | relationship-in-loop | `record_step.get_record_options` | 1 | Clear. |
| `app/features/execution/execution_routes.py:393` | relationship-in-loop | `core.list_executions` | 1 | Clear: repo `joinedload`s steps. |
| `app/core/backend/backend.py:312` | relationship-in-loop | `core.get_hub_overview` | 1 | Clear. |
| `app/features/traceability/dagtraversal.py:372` | all-without-limit | `dag.traverse` | 2 | Clear (once per traversal level). |
| `app/features/inventory/inventory_routes.py:319` | all-without-limit | `core.list_inventory` | 1 for this statement | Not a loop. Scope max 9 is `compliance_profiles` (see below). |
| `app/features/inventory/inventory_routes.py:322` | all-without-limit | `core.list_inventory` | 1 | As above. |
| `app/features/reconciliation/service.py:161` | all-without-limit | `dag.reconcile_via_execution` | 2 (`execution_steps`) | Clear. Scope max 5 is event emission, not this query. |
| `app/features/compliance_checks/checks/output_ready_date_check.py:317` | all-without-limit | `dag.checks_run_all` | 1 | Clear. |
| `app/features/compliance_checks/checks/expired_materials.py:33` | all-without-limit | `dag.checks_run_all` | 1 | Clear. |
| `app/features/compliance_checks/checks/untracked_items.py:158` | all-without-limit | `dag.checks_run_all` | 1 | Clear. |
| `app/features/reconciliation/service.py:358` | query-in-for-loop | `GET …/untracked` match route, not swept | – | Not swept. Per item, filtered by `process_id`. Likely real; unmeasured. |
| `app/features/execution/execution_routes.py:825` | repository-get-in-for-loop | route `complete_step` (the sweep drives the repository directly) | – | Not swept. Per-input `FOR UPDATE`, bounded by the request's inputs. |
| `app/features/execution/execution_routes.py:1404` | relationship-in-loop | `get_execution_metadata`, not swept | – | Not swept. |
| `app/features/execution/execution_routes.py:1406` | relationship-in-loop | same | – | Not swept. |
| `app/features/contract_manufacturing/services/orders.py:516` | relationship-in-loop | contract-order APIs, not swept | – | Not swept. List path uses `_BATCH_LOADING`. |
| `app/features/wastage/routes/wastage_routes.py:403` | repository-get-in-for-loop | POST, not replayed | – | Not swept. |
| `app/features/costing/routes.py:549` | query-in-for-loop | POST bulk purchases, not replayed | – | Not swept. Bounded at 200 lines. |
| `app/features/costing/actions.py:553` | query-in-for-loop | POST, not replayed | – | Not swept. |
| `app/features/costing/purchase_sources.py:413` | query-in-for-loop | Xero sync, not swept | – | Not swept. A Xero page is ≤ 100 documents. |
| `app/features/costing/purchase_sources.py:526` | query-in-for-loop | Xero sync | – | As above. |
| `app/features/costing/purchase_sources.py:586` | query-in-for-loop | Xero sync | – | As above. |
| `app/core/db/repositories/process_repo.py:538` | query-in-for-loop | step reorder (write) | – | Not swept. One UPDATE per step, by design. |
| `app/features/demo_data/services/resetdb.py:362` | repository-get-in-for-loop | demo reset | – | Not swept. Demo-only. |
| `app/cli/operational_cases.py:51` | query-in-for-loop | CLI | – | Fixed 4-table schema. |
| `app/cli/operational_cases.py:114` | query-in-for-loop | CLI | – | Fixed tables. |
| `app/cli/operational_cases.py:131` | query-in-for-loop | CLI | – | One insert per exported row, on purpose (FK order). |
| `app/cli/operational_cases.py:137` | query-in-for-loop | CLI | – | As above. |
| `app/cli/operational_cases.py:147` | query-in-for-loop | CLI | – | Fixed tables. |
| `app/core/db/migrations/versions/costing_purchases_001.py:147` | query-in-for-loop | migration | – | Fixed tables. |
| `app/core/db/migrations/versions/costing_engine_001.py:180` | query-in-for-loop | migration | – | Fixed tables. |
| `app/core/db/migrations/versions/tenant_org_id_backfill_001.py:50` | query-in-for-loop (+ SQL rules) | migration | – | One UPDATE per table. |
| `app/core/db/migrations/versions/tenant_org_id_backfill_001.py:66` | query-in-for-loop (+ SQL rules) | migration | – | As above. |

One row per suppression comment: 3 above plus 36 here makes the 39.

## N+1s the sweep found that no rule flags or suppresses

These are for DETECT and the fix tickets. Semgrep can't see them because the per-row query sits in a helper
called from a loop in another function, and the rules only look within one function.

| Scope (10x) | max_per_scope | Statement | Where |
|---|---|---|---|
| `dag.sales_reconcile[executions=1000]` | 1,000 | `product_mappings`, `xero_invoice_line_items`, `crm_sales_traceability_config` | `SalesTraceabilityService.reconcile_org`, per invoice |
| `dag.fifo_consume[lots=5000]` | 500 | `lot_holds`, `UPDATE inventory_items`, event writes | FIFO consumption, per lot |
| `costing.get_stock_value` | 183 | `execution_steps … execution_id = ?`, `cost_flows … execution_id = ?` | `CostingEngine._info()`, per execution |
| `compliant…get_excise_position` | 13-15 | `compliance_alcohol_product_profiles`, `excise_rates`, `excise_lodgements`, … | per excise period |
| `core.get_dashboard_summary`, `core.list_inventory`, `core.list_system_findings` | 9-10 | `compliance_profiles … org_id = ?` | once per system check |
| `op.cli.warm_system_findings` | 9 | per-org statements | once per org (expected: it loops over orgs) |

## Candidate rules (assessment 3d): measured on `app/` + `bize_mcp/`

Rule of entry: no more than about one false positive per real hit. "Real" means a query that runs once
per item of a collection that grows with tenant data.

| Rule | Hits on app/ | Real | False positive | Shipped? |
|---|---|---|---|---|
| `sqlalchemy-query-in-comprehension` | 1 before the literal-iterable exclusion, 0 after | 0 | 1 → 0 (`sites/service.py:141`, `any(...)` over a fixed 3-model tuple) | **Yes**, INFO, advisory. Costs nothing today and covers the gap the for-loop rule has (`[repo.get_x(i) for i in ids]`). |
| `sqlalchemy-session-get-in-loop` | 1 | 1: `app/features/hub/services/events.py:163`, `cancel()` runs `db.get(HubMember, …)` once per "going" RSVP | 0 | **Yes**, INFO, advisory. |
| `orm-relationship-access-in-loop`, widened to the 28 lazily loaded relationship and backref names generated from the models | 19 loop sites as first generated; 10 after excluding iterables loaded with `joinedload`/`selectinload`/`subqueryload`/`contains_eager` in the same function, and method calls | 2: `contract_manufacturing/services/orders.py:244` and `:283`, the `lock=True` path (`with_for_update().populate_existing()` with no loader options), touching `row.lines → line.batches → link.execution` per line | 8: 4 on dataclasses whose fields share a relationship name (`Removal.customer` ×1 loop, `SaleLine.batches` ×2), 4 where a repository already eager-loads (`backend.py:389`, `execution_routes.py:434/502/563`); plus `orders.py:552` (list path eager-loaded) | **No**: 4 false positives per real hit. Semgrep can't see eager loading set up in another function, and a generic relationship name collides with dataclass fields. The two real hits should go to a fix ticket. |

Left out, as 3d says: the general lazy-load rule (it needs type information) and widening
`.all()`-without-limit beyond `backend*`.

### Where the new rules live, and why

`semgrep --error` exits 1 on a finding at **any** severity, INFO included (checked on 1.139.0 with an INFO
rule and one hit: exit 1). An INFO rule in `.semgrep/rules/` would therefore block every MR as soon as it
had one finding. The two new rules sit in `.semgrep/advisory/performance.yml` instead:

- `semgrep_perf_advisory` (new, `allow_failure: true`, no `--error`) lists their findings on every MR;
- `semgrep_learned_rules` proves them on fixtures, alongside the learned rules and the five Python rules in
  `performance.yml`.

All three semgrep jobs now use the pinned image `semgrep/semgrep:1.139.0`.

## Follow-ups (not in this MR)

1. `CostingEngine` falls back from the bulk path to `_info()` 183× on `get_stock_value`: find out why
   `prime()`'s execution block never runs (`pending` stays empty?), and fix it.
2. `hub/services/events.py:163`: batch the `HubMember` load in `cancel()`. → fixed by findings-sweep 2026-12-15 (the block check is batched too: `notify_many`).
3. `contract_manufacturing/services/orders.py:244/283`: the `lock=True` order load needs loader options. → fixed by findings-sweep 2026-12-15 (`update_order` and `publish_order`, the two locked loads that walk the lines).
4. Extend the sweep to the 9 unmeasured suppressed paths reachable over HTTP: the reconciliation match
   route, execution metadata, contract-order APIs, step reorder, `complete_step`, and the bulk-purchase,
   allocation-edit and wastage POSTs.
5. Fixtures for the four JavaScript rules in `performance.yml`. `TESTED_RULE_FILES` gates only its Python
   rules today.
