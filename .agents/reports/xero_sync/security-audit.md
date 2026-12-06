# SECURITY: xero_sync
date: 2026-12-01
invoked_as: chain stage (read-only grader; no code, test or spec edited)
diff: `git diff a8384652..HEAD` (7 commits, 8b2407db..437dbd50; includes the `get` -> `get_for_org` rename and the data_export classification)
verdict: findings-open
scanned: semgrep(1 finding: 0 security), gitleaks(0, 7 commits), uv-audit(0 of 122 packages)
manual_checklist: 7/7 completed, plus the tenant half (repos, routes, Pulse provider, worker scoping, deploy script)

## Scanner layer

- semgrep: `p/python p/flask p/owasp-top-ten .semgrep/` over `app/features/xero_sync`, `app/features/crm`,
  `app/features/costing/routes.py`, `app/cli/xero.py`, the migration and `scripts/deploy_common.sh` (98 files, 255 rules).
  - `sqlalchemy-query-in-for-loop` at `app/features/xero_sync/services/worker.py:204` (`_log_stale`, one query per
    connected org once a minute). **false-positive (for security)**: a performance rule, not a vulnerability.
    Bounded by connected orgs and runs in the worker, not a request. Left for perf-guardrails if it matters.
  - **Scanner gap:** semgrep could not parse `app/features/crm/services/crm_service.py` on this branch
    (`Other syntax error ... Invalid_argument: String.sub / Bytes.sub`; `ast.parse` is fine). The same file on
    `origin/main` parses. No rule ran against that file, so I reviewed its whole diff by hand (see below).
    The Jinja templates parse only partially, which is normal.
- gitleaks (`gitleaks git --log-opts a8384652..HEAD`): no leaks.
- uv audit: 0 vulnerabilities, 0 adverse statuses.
- The finding_history store was not written (read-only stage). The caller should record verdicts.

## Findings

- F1 [fix] **Medium (cross-tenant availability)**. `app/features/crm/services/xero_api_client.py`
  `XeroRateLimiter.wait_if_needed` calls `time.sleep(sleep_for)` (up to ~62 s) **while it holds the one
  process-wide `self._lock`**.
  evidence: `_rate_limiter` is a module singleton. Web processes run gunicorn `gthread`
  (`gunicorn.conf.py:36`), so every request thread shares that singleton. When one Xero tenant reaches 60 calls in
  the minute window, the next thread that calls for that tenant sleeps inside the lock. Until it wakes, every other
  thread in the process blocks on `with self._lock`, whatever its tenant. That covers CRM invoice create/authorise,
  contact push and the OAuth tenant fetch, which still call Xero in requests. One org's burst therefore stalls other
  orgs' Xero calls and ties up gunicorn threads for up to a minute. Before this diff the limiter had no lock: each
  thread slept on its own. This diff adds the problem, together with the per-tenant split, which is meant to stop
  tenants affecting each other. The worker is serial, so the lock is harmless there.
  severity: an attacker needs a sales.manage seat in any org. The impact is degraded service for other tenants,
  not data exposure.
  patch (for the caller): work out the sleep under the lock, release the lock, sleep, then re-check (loop). Or
  reserve the slot under the lock and sleep outside it. Add a test: thread A on tenant X is held at the minute
  limit while thread B on tenant Y gets through at once (a fake clock or a short window).
  rule_added: none. "Sleep inside `with <lock>`" can be detected (`with $L: ... time.sleep(...)`), but as a
  read-only stage I did not add the rule. Recommend `bize-sleep-under-lock` in `.semgrep/rules/learned.yml` with
  this pre-patch code as `vulnerable.py`.

- F2 [fix] **Low (missing tenant-isolation proof)**. `GET /api/core/costing/purchases/historical-run/<request_id>`
  (`app/features/costing/routes.py`, `historical_run_status`) has no test showing that org A gets 404 for org B's
  `request_id`. Spec AC2/R2 says "another org's request_id answers 404". The skill requires such a test for each
  new scoped lookup.
  evidence: the code is correct by reading. `XeroSyncRequestRepository.get_for_org(_org(), rid)` filters
  `org_id` inline, and `XeroSyncRequest` is `TenantScoped`, so the global loader filter also applies. Unknown or
  malformed ids return 404, and so do ids of another kind. But `grep -rn "historical-run/" tests/` finds only
  `tests/costing_helpers.py:229` (same org). Nothing would catch a regression to a bare-id lookup.
  patch (for the caller): add a test using `two_org_two_user` (`tests/conftest.py`). Org B queues a run, org A's
  client GETs `/api/core/costing/purchases/historical-run/<B's id>` and expects 404, with the same body as an
  unknown uuid. It must fail if `get_for_org` is changed to filter by id only, and the tenant filter is bypassed.
  rule_added: none. The class is already covered by the inline-`org_id` convention and the tenant filter. This is
  a missing proof, not a code bug.

- F3 [accepted-risk: recommend, needs human] **Low (noisy neighbour through the serial worker)**.
  `enqueue_historical_purchases` (`app/features/xero_sync/services/queue.py`) only merges identical date ranges
  (`coalesce_key="<from>:<to>"`). There is no limit on how many different ranges one org can have queued, and the
  POST route has no rate limit. The worker is serial (spec G4), and `claim_next` takes rows oldest `not_before`
  first, with no per-org fairness.
  evidence: a user with `costs.manage` can queue many 3-year ranges (each one day apart). They run back to back
  ahead of every other org's hourly sync. The per-tenant daily budget (4,900 calls, about 82 minutes at 60/min)
  eventually requeues them, so the delay to other orgs is bounded at about 80 minutes a day for each such org.
  Data is not exposed.
  recommendation: allow at most one queued or running `historical_purchases` per org (return the existing row,
  as incremental/full already do), or claim round-robin across orgs. The founder decides if it is accepted as-is.
  rule_added: none (design, not a pattern).

- F4 [informational] **least privilege in the worker container**. `start_xero_sync_worker`
  (`scripts/deploy_common.sh:213-227`) and the compose `xero-sync` service reuse the app's whole `APP_ARGS`. The
  worker therefore receives `FLASK_SECRET_KEY`, `BACKUP_CODE_ENCRYPTION_KEY`, `GOOGLE_CLIENT_*`,
  `VALKEY_PASSWORD`, `BE_CACHE_PASSWORD` and the evidence/process-docs volumes, and it needs none of them. It needs
  only `POSTGRES_PASSWORD`, the `XERO_*` secrets and `ENVIRONMENT`. Every secret is passed **by name**
  (`-e NAME`, `run_prod.sh:61-63,98`, `run_test.sh:60-63`), none is on a command line, and the health command is a
  literal. **The requirement the brief named is met.** Trimming the secrets is optional hardening.

## Tenant-isolation walk (the half scanners miss)

| Surface | Scoping | Result |
|---|---|---|
| `XeroSyncRequestRepository.enqueue / get_for_org / queued / active_sync / latest_finished_sync / last_sync_activity / absorb_waiting_incrementals` | `org_id` explicit, filtered inline; the Core `insert` sets `org_id` from the argument | clean |
| `claim_next`, `stuck_running`, `XeroSyncWorker.recover_stuck / schedule_due / claim` | cross-org by design, inside `unscoped()`. They return only `(request_id, org_id)` to the worker and never reach a response. `_back_to_queue` re-queries with `row.org_id` | clean |
| `runner.run_claimed / _defer / _record` | Fresh session per phase, each inside `tenant_scope(org_id)` (the claim's session is closed first, so there is no identity-map carry-over). `get_for_org(org_id, request_id)` | clean |
| `queue.sync_status`, `_last_success_at` | Filtered by `org_id`. `_worker_alive` reads the global heartbeat table and returns only a bool (no host or pid) | clean |
| `CRMService.get_xero_status` | `org_id` from the route. `sync` is org-scoped. `latest_sync.error_message` (raw job text) replaced by `has_error` | clean |
| `POST /api/crm/xero/sync` | `@requires_auth`; policy `crm.crm_oauth.*` -> `sales.manage`; `g.current_org_id`; `mode` allow-listed before enqueue | clean |
| `GET /api/crm/xero/status` | `@requires_auth`; `sales.view`; `UUID(g.org_id)` (old code, unchanged) | clean |
| `_finish_connection` (OAuth callback) | Queues a full sync for the org that completed OAuth. Quietly does nothing when switched off | clean |
| `POST costing .../historical-run` | `@requires_auth`; `costing.*` non-read -> `costs.manage`; staff-site `blocked`; key allow-list `{from,to}`; 3-year cap kept | clean |
| `GET costing .../historical-run/<id>` | `@requires_auth`; `costs.view`; staff-site `blocked`; `get_for_org`; non-UUID / unknown / other kind -> 404 | clean in code; **no cross-org test (F2)** |
| Pulse provider `xero_topics` | Returns `[]` unless `str(user.org_id) == str(org_id)` and `has_permission(user, "sales.view")`. Only `org:<org_id>:xero`. The hint carries only the request id. AC11 test covers same org without permission and a stranger | clean |
| CLI `workflow xero enqueue/status` | Inside `tenant_scope(org_id)`; operator only | clean |
| `enable.py _load_history` | Takes the same per-org advisory lock. Messages go to the CLI only | clean |
| data export | `xero_sync_requests` is exported per tenant. `xero_sync_heartbeats` is classified as non-tenant. `coalesce_key` is whitelisted as non-secret (a date range) | clean |

## Attempted but clean

- **Raw exception text reaching users:** `request_state` and `sync_status` send only `error_code` plus fixed
  plain-words maps (`ERROR_MESSAGES`, `HISTORICAL_MESSAGES`). `row.error_message` is set to the code only. The
  409 bodies are the constant `DISABLED_MESSAGE`. The old `str(e)` leaks in `xero_sync()` (`"message": str(e)`
  on 500 and `ValueError` -> 400) are **removed**. `test_ac7_a_failed_sync_shows_a_plain_words_error_never_the_exception` pins this.
- **XSS:** `xero-sync-status.js` and `_xero_sync.html` render only with `x-text`/`:title`. `data-org-id` is
  autoescaped. `purchases.js` puts the run error into `hError.textContent` (the rest of that path is unchanged).
- **Secrets in logs:** the worker and queue logs carry ids, kinds, codes, counts, `error_type` (class name) and
  `worker_id`/hostname. They carry no tokens or params. `logger.exception("xero_sync.run_failed")` logs a
  traceback, as the removed `xero_manual_sync_failed` did. The xero-python `ApiException` text holds response
  headers and body, not the request's Authorization header. The CLI `health` prints only the exception class.
- **Mass assignment:** no `Model(**request.json)`. The historical run rejects keys other than `from`/`to`, and
  `params` is built server-side.
- **Injection:** the advisory-lock SQL is `text()` with bound `:ns`/`:key`. The partial-index `text("status = 'queued'")` is a constant.
- **Kill switch:** `BIZE_XERO_SYNC_ENABLED` can only force sync off. Prod ships `enabled = false`.
- **Advisory lock:** the two-key namespace `0x58534E43` plus a crc32 of the org. A crc32 collision between two
  orgs would only make one wait for the other (deferral), never run one inside the other's scope.
- **CSRF:** the new POST is under the existing Flask-WTF protection, and the JS uses `CRMAPI.triggerSync` (`X-CSRFToken`). No CORS change.
- **Deploy script:** secrets go by name. `docker stop/rm` work only on the fixed `xero-sync-$DEPLOY_ENV` name.
  `no-new-privileges` is set. The worker runs no migrations.

## not_verified

- F2's cross-org 404 is shown by reading the code, not by running a test (none exists yet).
- semgrep rules did not run on `crm_service.py` (parser error above). It was reviewed by hand only.
- pytest was not run by this stage.
- Scanners catch known patterns and the tenant walk covers the query-logic class. New logic flaws are still possible.

VERDICT: findings-open
