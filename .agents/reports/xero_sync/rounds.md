# xero_sync patch rounds

## Round 1 (2026-12-01)

| Stage | Finding | Fix | Proof |
|---|---|---|---|
| spec-critic r1 | 17 gaps (3 high) | ASSUMPTION lines, "Round 1 resolutions" in the spec | spec-critic r2 closed all of them |
| spec-critic r2 | token refresh while switched off, health host match, untested G5/G6, dialog cap | "Round 2 resolutions"; AC2/AC8 widened | — |
| full suite | model module import-alone (FK target), data-export classification, `doSync()` page assertions, JS tests on removed `doSync`, cache_graph reviewed keys moved by a new `.get` candidate | FK target imported; heartbeat table and `coalesce_key` classified; assertions moved to `data-xero-sync-now`; JS guarantees moved to `tests/js/xero-sync-status.test.js`; repo `get` renamed `get_for_org` | all re-run green |
| semgrep | `sqlalchemy-query-in-for-loop` in `worker._log_stale` | one grouped query | semgrep clean; new stale-log test |
| security-audit F1 (medium) | limiter slept holding the process-wide lock: one tenant's wait blocked others | decide under the lock, sleep outside | `test_ac6_one_tenant_waiting_out_its_minute_never_holds_up_another` (red on the old limiter) |
| security-audit F2 (low) | no cross-org 404 proof for the run status GET | — (code already correct) | `test_historical_run_status_is_404_for_another_orgs_run` |
| security-audit F3 (low) | one org could stack historical ranges ahead of everyone's hourly sync | one queued/running historical run per org (409 `historical_busy`) | `test_historical_runs_one_range_at_a_time_per_org`, `test_a_second_historical_range_while_one_loads_is_409` |
| security-audit F4 (info) | worker gets the app's full APP_ARGS | not changed: same secrets by name, same trust boundary; noted in the MR | — |
| pre-existing | `tests/mcp_server/test_list_totals.py::test_m2_a_trace_with_60_nodes...` | not ours: fails identically on a clean origin/main worktree (http vs https base URL) | — |

## Round 2 (test-evaluator: weakened)

| Finding | Fix | Proof |
|---|---|---|
| 1. AC2 cross-org 404 untested; mutation M1 (no `org_id` in `get_for_org`) survived | 404 test for another org's id, an unknown UUID, a non-UUID and a Sales sync id; plus a repository-level test | `test_a_request_is_found_only_under_its_own_org` is red under M1 (the route-level 404 alone stays green, because the request's tenant filter also hides the row) |
| M1 leaked into a fixup commit (the grader's in-place mutation was in the tree when `app/features/xero_sync` was staged) | explicit `org_id` filter restored; the other eight mutations checked absent from HEAD | grep of each mutated site |
| 2. "Sales matched" note dropped with its assertion | restored: the status API carries `sync.last_result` (counts only) and Sales settings shows the note from the last worker run | `tests/js/crm-configuration.test.js` (two tests), `test_ac7_status_shows_syncing_then_last_synced` asserts `last_result` |
| 3–5. tautological assert; over-named AC9 test; AC10 never asserted idle | removed; renamed; idle asserted | — |
