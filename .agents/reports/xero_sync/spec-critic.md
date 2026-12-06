# spec-critic: xero_sync

Spec: `.agents/specs/xero_sync.md` (status approved-unattended). Graded 2026-12-01 against the plan
(`.agents/plans/xero-sync-service.md`), the brief, and the current code. Round 1.

**Verdict: gaps-found.** 3 high, 8 medium, 6 low.

What the spec gets right: tenant scoping is decided (org_id on the queue, `tenant_scope`/`unscoped()` named);
the data model is additive and reversible; the out-of-scope list is real; most ACs name their assertion
(AC1 import graph, AC2 202 + coalesce, AC4 two-thread overlap, AC6 Retry-After, AC8 409). The gaps below are
places where the code as it stands contradicts an AC, or where the builder would have to guess.

## High

**GAP (high): AC5 contradicts code the spec keeps unchanged.**
- `_finalise_job` → `_emit_sync_event` writes a `crm_xero.sync_completed` row to `entity_events` on every run
  (`xero_sync_service.py:812,830`, EventWriter writes entity_events). So "adds no `entity_events` row" fails on
  every unchanged sync, unless that event is dropped. The spec never says it is.
- For costing orgs, `_run_purchases` sets `costing_settings.purchases_cursor` and `base_currency` on every run
  (`xero_sync_service.py:650-652`). `costing_settings` is a be-cache generation table
  (`cache_generations_001.py:35`), so the generation bumps hourly whatever Xero returns. `sync_accounts`,
  `upsert_bills` and `upsert_bank_transactions` are not in AC5's list either.
- `reconcile_org` re-examines every invoice of the org on every sync (`sales_traceability_service.py:36`). It
  may be write-free when nothing changed, but nothing in the spec says it must be, and "FIFO allocation logic"
  is out of scope.

→ Resolution the spec should state: (a) whether `crm_xero.sync_completed` is emitted only when something changed,
or kept and that clause dropped from AC5; (b) that the purchases cursor/base currency are written only when they
change, or live somewhere that isn't a generation table; (c) whether AC5 covers costing orgs (purchases phase and
accounts) and the reconcile phase, with the test run on a costing-enabled org if so.

**GAP (high): no recovery for a `running` row whose worker died.** `run_prod.sh` restarts the container on every
deploy, so a worker will die mid-run. Nothing reclaims the row. AC3 then skips that org forever ("orgs with a sync
queued or running"), and AC7 shows "Syncing…" forever.
→ Add a lease: a `running` row whose org advisory lock is free (or whose `started_at` is older than N min) is
requeued with `attempts + 1`, or failed after 3. Add an AC that kills a run mid-sync and proves the next tick
recovers it.

**GAP (high): the transaction and advisory-lock boundaries are undecided.** The Description cites "one DB
transaction for the whole sync" as the problem, and the plan prefers a commit per page or batch, but no AC or
assumption says what the worker does. The lock type matters for AC4. The existing code already commits mid-sync
(job row `xero_sync_service.py:180`, token refresh `xero_oauth_service.py:238`). A `pg_advisory_xact_lock`
would release at the first commit and AC4 would pass in a stub test while failing for real.
→ State: a session-level `pg_advisory_lock(hash(org_id))` held on a dedicated connection for the whole run;
the commit granularity (per phase or per page); and that a mid-run failure leaves the committed pages and doesn't
move the resume cursor. Make AC4's stub call `commit()` mid-run, so a transaction-scoped lock fails the test.

## Medium

**GAP (medium): heartbeat vs long syncs, and the worker's concurrency model.** AC9 needs a heartbeat under 2 min
old "every tick". A full sync, or a 3-year historical run, at 60 calls/min easily runs past 2 minutes, so
`workflow xero health` goes red mid-sync. The spec also never says whether the worker runs one org at a time or
several in parallel.
→ State: the heartbeat comes from its own thread (or is written between API pages); the worker runs N orgs
concurrently (1 or a stated pool size). Add an AC: health stays 0 during a stubbed 3-minute sync.

**GAP (medium): kill-switch behaviour is defined only for the button.** AC8 covers `POST /api/crm/xero/sync`.
It doesn't cover the OAuth callback, invoice create/authorise, `POST historical-run`, or the CLI
`enable_costing`. Do they enqueue while disabled? If so, rows pile up and fire as a burst when the switch is
turned on. If historical-run enqueues, the purchases dialog polls forever.
→ State it per trigger. Suggested: no row is enqueued while disabled; historical-run answers
`409 xero_sync_disabled`; the post-invoice sync is skipped silently. Extend AC8.

**GAP (medium): the historical-purchases UI and GET contract are unspecified.** `purchases.js:592` expects a
synchronous `{documents}` and maps `needs_reconnect`. With a 202 it breaks, and no AC covers the dialog
(progress, the success toast's count, the reconnect message from `error_code`). The GET's response shape ("state
and counts") is undefined. Nothing proves `GET …/historical-run/<id>` for another org's id returns 404. That is a
tenant read by id with no AC.
→ Define the GET body (`status`, `documents`, `lines`, `auto_recorded`, `error_code`). Add ACs for the dialog's
poll flow, for the 404 on a cross-org id, and for 403 without `costs.view`.

**GAP (medium): the status API contract is undefined, and it refreshes tokens in-request.** AC7, AC8 and AC9 all
read state from "the status API", but no field is named (last completed at, queued/running, `error_code`,
`stale`, `disabled`). `get_xero_status` calls `get_valid_token` (`crm_service.py:105`), which can POST to Xero's
token endpoint inside a web request. The plan says the worker owns token refresh, and a "Syncing…" poll would hit
this on every tick.
→ Name the `GET /api/crm/xero/status` fields. Decide whether the status read stops refreshing tokens (the worker's
hourly run keeps them alive).

**GAP (medium): where the rate limiter lives, and the web path's 429s.** The web process still calls Xero (invoice
create/authorise, PDF, online URL, contact push) through `XeroAPIClient._call_with_retry`, with the module-global
`_rate_limiter` and 2/5/10 s backoff (`xero_api_client.py:20-139`). So the worker's in-process limiter can't
guarantee 60/min per tenant. If the new Retry-After logic goes into `XeroAPIClient`, a web request can sleep up to
60 s, which is what this feature exists to stop. AC6 says "daily budget" while the assumption says a 4,900 cap.
→ State: the limiter and Retry-After waits live in the worker's path only; web calls keep today's behaviour (or
fail fast on 429); AC6 asserts the 4,900 cap.

**GAP (medium): the Pulse topic grant has no AC.** `tenant_scoped` promises `org:<org_id>:xero` only to same-org
users with `sales.view`, but nothing tests it. A topic provider (`app/core/realtime/topics.py`) that returns it
unconditionally would pass every AC.
→ Add an AC: `granted_topics` includes it for a `sales.view` user of org A, excludes it for a user without
`sales.view`, and never yields org B's topic.

**GAP (medium): existing tests whose contract changes aren't named.** These assert synchronous sync results:
`tests/test_crm.py:2383-2478` (200/502 bodies), `tests/test_sales_matching.py:516` (stock moves after
`POST /sync`), `tests/test_costing_rules.py:470-542` (idempotency, 409 `needs_reconnect`),
`tests/test_costing_bills.py:170`, `tests/test_costing_auto_record.py:291`. Rewriting them to "assert 202" would
weaken gates. CLAUDE.md forbids that.
→ State: each guarantee moves to a worker-level test that drives the runner inline (name the helper, e.g.
`runner.run_once()`), with the same assertions on data and on error codes.

**GAP (medium): invoice create loses its immediate refresh.** `create_invoice` relied on the inline sync so "the new
invoice appears in CRM without waiting" (`crm_service.py:530`). The assumption covers authorise only. After this
change the invoice is missing locally until the worker runs, and permanently while prod's switch is off.
→ State what create returns and what the UI shows until `xero.synced` arrives (for example, a local placeholder
row, or a "Will appear after the next sync" message).

## Low

**GAP (low): coalescing semantics are only half-defined.** `coalesce_key` is never defined per kind (for
historical runs, presumably the date range). `coalesced_into`'s type is unstated (self-FK?). "A queued full
satisfies a later incremental" is application logic outside the partial unique index, and its race isn't covered.
→ Define `coalesce_key` per kind. Add an AC that an incremental requested while a full is queued returns the full's
`request_id`.

**GAP (low): AC3's clock source is ambiguous.** "Last scheduled/finished sync" could mean the latest request
row's `requested_at` or `xero_tenants.last_successful_sync_at`. "Stable per org" jitter isn't defined (hash of
org_id?). The ini keys (`interval_minutes`, `jitter_minutes`, `stale_after_minutes`; enabled on in local/test, off
in prod) already sit in the worktree's ini files, but not in the spec.
→ Name the source column and the jitter function. List the config keys and their per-env defaults.

**GAP (low): External surfaces is incomplete.** It omits the new route `GET /api/costing/purchases/historical-run/<id>`
(needs an access_policy rule, a docstring and an OpenAPI regen), the changed status codes (202/409) on existing
routes, and Xero's token endpoint as a call the worker now makes.
→ List them.

**GAP (low): the plan's "alert" has been silently downgraded.** The plan asks for an alert when an org hasn't
synced in 3 h. AC9 makes it a log line. The brief also says "bottom-sheet dialogs", and the spec names no dialog.
→ Say whether a Grafana alert rule is in or out of scope, and whether any dialog is added.

**GAP (low): the CLI path bypasses the lock and the limiter.** `enable_costing` → `historical_purchases`
(`costing/enable.py:73-77`) runs in the CLI process, without the advisory lock or limiter. It can overlap a worker
sync for the same org, which contradicts AC4's "never".
→ State: the CLI takes the same org advisory lock (or enqueues and waits).

**GAP (low): AC2's < 100 ms timing can flake on CI.** The real proof is that the Xero stub is never called.
→ Assert a stub call count of 0 as the primary check, and keep the timing bound generous or advisory.

## Notes

- AC1's importer list is accurate today: `oauth_routes.py:14`, `crm_service.py:500,549`, `costing/routes.py:573`
  and `costing/enable.py:73` are the only importers, and `enable.py` is reached only from `app/cli/costing.py:64`.
- The worktree already has uncommitted `[xero_sync]` sections in all six ini files, written before this grade.
  That isn't a spec gap, but the spec should carry those defaults (see the AC3 gap above).

---

# Round 2

Regraded the amended spec: the "Round 1 resolutions" G1-G17, plus AC5, AC9, AC10 and AC11. All 17 round-1 gaps now
have a stated decision. Round 2 found 1 new medium gap and 3 low ones.

**Verdict: gaps-found.** 1 medium (new), 3 low.

## Checked and closed

- **G1/AC5:** sound. `sales_fifo_allocations` and the inventory tables carry no generation trigger. The generation
  tables are xero_invoices, xero_credit_notes, costing_settings, xero_invoice_line_items, product_mappings,
  xero_contacts, crm_sales_traceability_config, and entity_events for update/delete only. So the time-based
  `_confirm_due_reviews` writes in `reconcile_org` can't break AC5. The costing cursor rule is testable.
- **G2/G3/AC10:** consistent. A session-level `pg_try_advisory_lock` is released by Postgres when the worker's
  connection dies, so a reclaimed row can't overlap a live run, even if the heartbeat thread stalled while the
  sync thread lived.
- **G7:** names the status fields. **G12/G13/G14/G17:** close their gaps.

## New gap

**GAP (medium, new): G7 removes the only background token refresh.** Until now, `get_xero_status`
(`crm_service.py:105`) was the one caller of `get_valid_token` outside a user's Xero action. The other two are
`xero_api_client.py:149,582`. It ran on every CRM page load, which kept Xero refresh tokens alive. The plan says
those tokens expire after 60 days unused. G7 removes that refresh, and prod ships with the switch off (so there's
no hourly sync). From the merge on, a prod org's token is refreshed only when someone creates or authorises an
invoice, fetches a PDF or pushes a contact. An org that does none of those for 60 days is silently disconnected and
has to reconnect. That consequence is stated nowhere.
→ Pick one:
- (a) While disabled, the worker still refreshes tokens nearing idle expiry. That is a token-only keep-alive, not a sync.
- (b) The status read refreshes only while `[xero_sync] enabled = false`.
- (c) State the risk in the MR's top note, with the date by which the founder must enable the switch.

## Low

**GAP (low): which heartbeat `workflow xero health` reads.** `worker_id` is random per process. The health
command runs as a separate process, so it can't know that id. Each restart also adds a new heartbeat row, and
nothing removes old ones.
→ State that health reads the newest row for its own `hostname` (the container), and that rows older than N days
are pruned on start.

**GAP (low): G5 and G6 decisions are stated but no AC tests them.** These have no criterion:
- historical-run → 409 while disabled;
- the OAuth callback and invoice create/authorise enqueue nothing while disabled;
- `GET …/historical-run/<id>` → 404 for another org's id or an unknown id.

The cross-org 404 is a tenant check.
→ Fold them into AC8 and AC2.

**GAP (low): G6's 10-minute poll cap.** The dialog's behaviour at the cap is undecided. A serial worker
(G4) behind other orgs, running a 3-year history at 60 calls/min, can exceed 10 minutes.
→ State what the dialog shows when polling stops. For example: "Still loading. You can close this; purchases
appear when it finishes."

## Disagreements (decided, not gaps)

- **G8:** accepts that a user action during a sync can push a tenant over 60/min, relying on Xero's 429. I'd have
  shared one limiter through Postgres, but the decision is stated and bounded (web requests wait at most 10 s).
- **G11:** a new invoice stays out of Biz-E lists until the next sync, which in prod (switch off) means never.
  Acceptable only because the MR's top note covers the switch.

## Cosmetic

- The ACs are listed AC1-8, then AC10, AC11, then AC9.
