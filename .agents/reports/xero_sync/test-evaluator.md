# TEST EVALUATION — 2026-12-01 (xero_sync, HEAD 437dbd50)

batch: every new or changed test in `git diff a8384652..HEAD -- tests/`
- new: tests/test_xero_sync_worker.py (35), tests/test_xero_sync_import_guard.py (3), tests/e2e/test_xero_sync_ui.py (4),
  tests/js/xero-sync-status.test.js (5)
- changed: tests/test_crm.py (TestManualSyncFailures, TestCustomersPageXeroButtons), tests/test_sales_matching.py,
  tests/test_costing_rules.py, tests/test_costing_bills.py, tests/test_costing_auto_record.py, tests/costing_helpers.py
  (run_historical), tests/test_xero_oauth_routes.py (QueuedFirstSync), tests/test_realtime.py (realtime_on),
  tests/test_prod_deploy.py, tests/test_xero_api_client.py, tests/e2e/test_crm_invoice_ui.py,
  tests/e2e/test_mobile_page_audit.py, tests/js/crm-configuration.test.js (doSync tests deleted)

run: private DB `workflow-engine-test_xshots`, `TZ=UTC -p no:randomly`: 354 passed, 3 skipped; node --test 15/15.
The e2e and live-server files were not run (no app server or browser in this grading run). They were graded statically only.

## static
- **Asserts something?** Yes, every test in scope does.
- **Rewritten Python tests kept their guarantee:**
  - TestManualSyncFailures: the outcome is now read from `GET /api/crm/xero/status`. The partial-sync contact count is
    now checked in the DB, which is stronger. The raw-exception assertions (`"Xero is down" in error`) became
    plain-words assertions, which AC7 requires.
  - costing historical-run tests: `run_historical` drives POST, then the worker, then GET.
    - Counts and the idempotent refetch are still asserted.
    - ac85 moved from a sync 409 to `failed` plus `code == needs_reconnect`, which spec G14 sanctions.
    - The r1 rollback test is stronger: `"SECRET" not in str(payload)` checks the whole payload, and the
      settings-unchanged check is kept.
  - oauth routes and mobile audit: the `full_sync` mock assertions became queue-row assertions. They check
    `(org_id, "full", "oauth_connect")` once, and none before the tenant is picked.
  - sales_matching: the 200 became 202. The stock and allocation assertions are kept, after the worker runs.
  - test_r1 three-years: the 200 became 202 (a code change, not a widening).
  - test_crm: `doSync()` became `data-xero-sync-now`, both present and absent.
  - realtime_on: empties the topic providers so core's grant stays pinned. AC11 is tested separately.
- **No widened tolerances, catch-all statuses, or new skips/xfails.**
- **Tautology (minor):** `test_ac6_the_daily_budget_stops_one_tenant_and_not_another` ends with
  `assert client_module._DAILY_LIMIT_CALLS == 120 and client_module.XeroRateLimiter is not None`. That asserts the value
  the test itself monkeypatched. The rest of the test is real.
- **Sense (minor):** the name `test_ac9_a_run_counts_in_the_metrics_and_logs_stale_orgs` claims more than the test
  checks. It asserts the `runs.done` counter and `stale is False`, never the `xero_sync.stale` log. AC9's span and logs,
  the once-per-hour stale log, and "heartbeat beats during a long sync" have no test.
- **Sense (minor):** `test_ac10_a_row_left_running...` checks that `running` becomes `queued` and then that the drain
  reports `done`. It never asserts that the status API stops saying "Syncing…" (`state == "idle"`), which is AC10's final
  clause.

## mutations (each applied in place, run, then restored with `git checkout HEAD -- <file>`)

| Mutation | Test(s) run | Result |
|---|---|---|
| M1 `XeroSyncRequestRepository.get_for_org` loses its `org_id` filter | worker + costing_rules/bills/auto_record (138) | **GREEN: survived** |
| M2 `topics.xero_topics` loses the same-org check | test_ac11 | red |
| M3 `runner.org_lock` always yields True (no advisory lock) | test_ac4 | red |
| M4 `replace_line_items` always rewrites the lines | test_ac5 unchanged | red |
| M5 `BIZE_XERO_SYNC_ENABLED=0` can't force it off | -k ac8 | red (2) |
| M6 `crm_xero.sync_completed` emitted on every sync | test_ac5 unchanged | red |
| M7 `DEAD_AFTER` 5 min becomes 60 min | -k ac10 | red |
| M8 the 429 back-off sleeps `wait / 2` | -k ac6 | red (2) |
| M9 lazy `XeroSyncService` import added inside the costing GET route | import guard | red (2) |

After the probes, `git status --short` shows no modified tracked files. The only untracked files are other stages'
reports (rounds.md, security-audit.md).

## findings

1. **AC2 tenant isolation is untested** (this blocks). The spec's AC2 says
   `GET /api/core/costing/purchases/historical-run/<id>` "another org's (or an unknown) `request_id` answers 404". No test
   in the batch calls that route with another org's id, an unknown UUID, or a non-UUID. Removing the org filter in
   `get_for_org` (M1) leaves all 138 related tests green, so a cross-tenant read of another org's run status and counts
   would ship undetected.
   - Fix: a test where org A queues a historical run and org B's client GETs that `request_id` and gets 404. Also
     assert 404 for an unknown UUID and for a non-UUID.
   - Optionally, also cover a `full`/`incremental` row id, which hits the `kind != historical_purchases` guard.
2. **A deleted assertion with no spec cover** (the JS doSync rewrite). The old
   `tests/js/crm-configuration.test.js` "a sync that only partly finished shows why on the page" asserted two things:
   - the error text: carried over by `xero-sync-status.test.js` ("a sync that did not finish shows why…") and, for the
     partial case, by `test_crm.py::test_a_partly_failed_sync_says_it_did_not_finish`;
   - `page.syncSummary.allocated == 3`, the "Sales matched: N; N need a mapping; N waiting for stock" note on Sales
     configuration: carried over by nothing.

   The note was removed from `configuration.js`/`configuration.html` together with its assertion. Neither
   `.agents/specs/xero_sync.md` nor its Out-of-scope section mentions dropping it. The "clean sync shows no error"
   guarantee is kept.
   - Fix: either record the removal as a spec decision (and in the MR), or carry the counts (they are in
     `request.result`) into the status line with a test.
3. Minor: the tautological trailing assert in `test_ac6_the_daily_budget...`. Drop it.
4. Minor: `test_ac9_..._logs_stale_orgs` doesn't assert the stale log. Either assert `xero_sync.stale` in caplog for a
   stale connected org, or rename the test.
5. Minor: `test_ac10_a_row_left_running...` should assert `sync_status(...)["state"] == "idle"` after the drain
   (AC10's "stops saying Syncing…").
6. Inconclusive part: `tests/e2e/test_xero_sync_ui.py`, `test_crm_invoice_ui.py` and `test_mobile_page_audit.py` were
   reviewed statically only. They look sound (they assert on the queue row and on the visible text; the timeouts are
   only lengthened to cover the 4 s poll). Run them locally with Playwright to confirm.

## verdict

weakened. Finding 1 is a tenant-isolation clause of AC2 with no falsifying test (M1 survived). Finding 2 is an assertion
deleted, together with the UI it guarded, with no spec cover. Every other rewritten test kept or strengthened its
guarantee, and 8 of 9 mutation probes went red.

VERDICT: weakened
