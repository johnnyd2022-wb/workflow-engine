# Pulse adoption candidates: a survey of the platform

Status: survey only. Nothing here is wired up in this MR.
Surveyed: 2026-11-29, worktree `realtime-pulse-20261129` (based on main; MR !777 / Hub is not here).

## Purpose

The founder asked for every place that polls, refreshes on a timer, reads the changes feed,
auto-reloads, or would plainly benefit from live updates. This lists them, estimates their
request load, and ranks them for Pulse adoption.

Headline finding: the platform already has one polling backbone, `LiveSync`
(`app/core/frontend/js/live-sync.js`), which polls `/api/core/changes`. Ten page-level
subscribers sit on it. The cheapest, safest Pulse adoption is to swap that one transport
hint, not to touch each page. There is no `hx-trigger="every ..."` anywhere, no `EventSource`,
no background thread or job queue in `app/`, and no meta-refresh in the admin site.

## The safe pattern (every adoption follows it)

1. Flask writes, then `publish(topic, kind, ids, cursor)` (NOTIFY inside the writing transaction).
2. The browser gets a hint `{topic, kind, ids, cursor}` via `Pulse.on(topic, kind, fn)`. Never content.
3. The handler fetches the endpoint the page already uses. Same auth, same tenant scoping.
4. The existing mechanism stays as the fallback, and also runs as a slow safety-net poll while
   Pulse is connected (suggested: 60s, vs 3-15s today).
5. Kill switch: `[realtime] enabled` in each environment ini (`app/config/*.ini`), plus the client
   falling back to its poll when the ticket endpoint answers `{"enabled": false}`
   (spec assumption A6). Off means today's behaviour exactly.

Proposed org channels (all `org:<org_id>:<channel>`, granted by a feature topic provider):
`inventory`, `executions`, `processes`, `cases`, `crm`, `compliance`. These mirror the entity
types the feed already whitelists (`changes_feed.py:38`) plus the gaps below.

## How load is estimated

Per signed-in user with the tab visible. `LiveSync` pauses while hidden (`live-sync.js:55`).
Calls/user/min = 60 / interval seconds. "Event-driven" means one fetch per debounced burst, with
no timer cost when idle, so the rate depends on how often colleagues change things (unknown).

LiveSync cadence, from `live-sync.js:24-51`: 3s while active (`POLL_VISIBLE_MS`), and after 3
empty polls the interval grows 6s, 9s, 12s and stops at 15s (`POLL_IDLE_MAX_MS`). So:
active = 60/3 = 20/min; quiet steady state = 60/15 = 4/min. A quiet poll sends `If-None-Match`
and gets a 304 (`live-sync.js:67`, `changes_feed.py:~103`), but the server still runs one head
query first (`changes_feed.py:~93`), so a 304 is cheap, not free.

## Area 1: the polling backbone and its subscribers

| Place | file:line | Today (mechanism, interval) | Load (calls/user/min) | Topic -> event | Fallback kept | Benefit | Effort | Score |
|---|---|---|---|---|---|---|---|---|
| LiveSync transport (the one poller) | `app/core/frontend/js/live-sync.js:24-185` (poll `97-130`, `poke` `132`) | GET `/api/core/changes?since=`, 3s active, ramps to 15s idle, ETag 304, backoff 5s-60s (`27-28`) | 4 quiet (60/15), 20 active (60/3), per visible tab | `org:<org>:{inventory,executions,processes,cases}` -> `changed`; handler calls `LiveSync.poke()` | The whole poll, unchanged. Slow it to 60s while connected (1/min) | H | S | 3.0 |
| Feed whitelist | `app/core/backend/changes_feed.py:38` (route `71`) | Server side of the above. Only process, execution, execution_step, step, inventory_item, operational_case | n/a | Same publish call sits next to `EventWriter.emit` (`event_writer.py:139`) | n/a | H | S | 3.0 |

Why the transport swap is low-risk: Pulse tells the client "something changed on this channel".
The client pokes LiveSync, which fetches `/api/core/changes` and runs the existing `match`
functions. Every subscriber below keeps working with no change.

LiveSync subscribers (they gain Pulse speed for free once the transport is swapped; no
per-page work, so their own Effort is S/none):

| Place | file:line | Today | Load (calls/user/min) | Topic -> event | Fallback kept | Benefit | Effort | Score |
|---|---|---|---|---|---|---|---|---|
| Inventory page ("Inventory Live"; browse grid) | `app/features/inventory/frontend/js/inventory-view.js:1151-1156` | LiveSync, key `inventory-view`, refetches `CoreAPI.getInventory()` (`core-api.js:241`, `/inventory`) on any inventory_item or product-image event | Event-driven; 0 idle beyond the shared poll | `org:<org>:inventory` -> `changed` (rides LiveSync poke) | LiveSync poll; `invAdjustOnSave` (`:1146`) for own edits | H | S | 3.0 |
| Live Batches (execution board) | `app/features/execution/frontend/js/batches.js:568-578` | Refetch on `core2:hub-overview` (`:568`) and on `process.product_image_changed` (`:572`); `setInterval(render, 60000)` (`:578`) only re-renders ages, no network | 0 from the tick; refetch per event (unknown rate) | `org:<org>:executions` -> `changed` | LiveSync + hub overview refetch; keep the 60s tick (it is a clock, not a poll) | H | S | 3.0 |
| Hub overview ("Stock" / Overview tab) | `app/core/frontend/js/core2-page.js:2348-2362` (load `2318`; endpoint `/api/core/hub/overview`, `backend.py:342`) | LiveSync key `core2-hub`, 400ms debounce, then `loadCoreHubDashboardData()` | Event-driven | `org:<org>:{inventory,executions,processes}` -> `changed` | LiveSync poll; `htmx:afterOnLoad` own-action refresh (`base_spa.html:868`) | H | S | 3.0 |
| Process page (batches + inventory panels) | `app/features/process_design/frontend/js/flows2-init.js:679-692` (refresh `646-659`) | LiveSync key `flows2:<pid>`, 250ms debounce, refetches only opened panels plus badge count | Event-driven | `org:<org>:{processes,executions,inventory}` -> `changed` (ids carry process_id) | LiveSync poll | M | S | 2.0 |
| Execution step page ("this batch changed" bar) | `app/features/execution/frontend/js/execution-step-page.js:220-231`; bar `205-213` | LiveSync key `exec-step:<id>` shows a Reload bar; the Reload button does `location.reload()` (`:212`) | Event-driven; 0 network until clicked | `org:<org>:executions` -> `changed`, ids=[execution_id] | LiveSync poll | M | S | 2.0 |
| Source map / traceability | `app/features/traceability/frontend/js/sourcemap.js:57-72` | LiveSync key `sourcemap`, 500ms debounce, refetches inventory (compact) + out-of-stock (two calls) | Event-driven, 2 calls per burst | `org:<org>:inventory` -> `changed` | LiveSync poll | M | S | 2.0 |
| Sidebar findings badge | `app/core/frontend/shared/base_spa.html:1161-1172`; refresh also on every htmx load (`:1152`) | LiveSync key `sidebar-findings-badge` -> `refreshBadge()` -> `/api/core/system-findings` (`corechecks.py:276`); client cache TTL 3s (`core-api.js:308`) | Event-driven; the TTL caps it at 20/min | `org:<org>:{inventory,executions,processes}` -> `changed` | LiveSync poll | M | S | 2.0 |
| Notifications page (cases section) | `app/core/frontend/js/system-findings-notifications.js:486-491` | LiveSync key `notifications-cases`, reloads when an operational_case event arrives | Event-driven | `org:<org>:cases` -> `changed` | LiveSync poll | M | S | 2.0 |
| Cases queue | `app/features/operational_cases/frontend/static/queue.js:195-205`; also refetch on tab focus `:210` | LiveSync key `operational-cases-queue`; `visibilitychange` refetch | Event-driven | `org:<org>:cases` -> `changed` | LiveSync poll + focus refetch | M | S | 2.0 |
| Case detail | `app/features/operational_cases/frontend/static/detail.js:481-498`; focus refetch `:503` | LiveSync key per case; dirty form shows a conflict flag instead of overwriting (`:491-494`) | Event-driven | `org:<org>:cases` -> `changed`, ids=[case_id] | LiveSync poll + focus refetch; keep the dirty-form guard | M | S | 2.0 |

## Area 2: timers that are not LiveSync

| Place | file:line | Today | Load (calls/user/min) | Topic -> event | Fallback kept | Benefit | Effort | Score |
|---|---|---|---|---|---|---|---|---|
| Dashboard (wall screen) | `app/core/frontend/js/dashboard.js:622-629` (live subscribe `600`) | `setInterval` 60s, skips when hidden or already loading, quiet refetch of `/api/core/dashboard/summary` (`dashboard_routes.py:1170`); plus LiveSync refetch, 500ms debounce | 1 timer call (60/60) plus event-driven refetches | `org:<org>:{inventory,executions,processes,cases}` -> `changed` | Keep the 60s timer as is. It is already the slow safety net and also covers time-driven changes (`dashboard.js:620-621`: evidence falling due, date rolling over) that no event announces | M | S | 2.0 |
| Session keep-alive | `app/core/frontend/js/settings-controller.js:1549-1615` | GET `/auth/me`: every 45s check (`:1550`), also on activity, throttled to once per 20s (`:1549`) | up to 60/20 = 3 when active; 60/45 = 1.3 idle | none | n/a | L | n/a | not a candidate (see below) |

## Area 3: no polling today, but would plainly benefit

These have no live mechanism. All need a new publish site and, for the changes feed, a whitelist
change, so effort is higher than the swaps above.

| Place | file:line | Today | Load | Topic -> event | Fallback kept | Benefit | Effort | Score |
|---|---|---|---|---|---|---|---|---|
| Xero sync status (CRM Sales settings) | `app/features/crm/frontend/js/integrations.js:36-58` (`load`), `61-77` (`doSync`); `GET /api/crm/xero/status` `oauth_routes.py:264`; `POST .../sync` `:274` | No polling today. Status is read once on load and after your own sync. The sync is one blocking POST (`xero_sync_service.py:90 full_sync`). A colleague's sync or a scheduled one is invisible until reload | 0 | `org:<org>:crm` -> `xero.sync_completed` / `xero.sync_failed`. The service already emits `crm_xero.sync_completed/failed` (`xero_sync_service.py:815-826`) but the feed whitelist excludes `xero_sync_job` (`changes_feed.py:38`) | Reload; the blocking POST result stays | M | S | 2.0 |
| CRM customers, invoices, tasks, notes | `app/features/crm/frontend/js/customers.js`, `customer-detail.js`, `tasks-calendar.js`; events already emitted: `crm_task.*`, `crm_note.*`, `crm_invoice.*`, `crm_contact.imported` | No polling, no LiveSync (grep found none in `app/features/crm`). Entity types not in the feed whitelist | 0 | `org:<org>:crm` -> `changed`, ids=[entity ids] | Reload / existing list fetch | M | M | 1.0 |
| Contract manufacturing orders and portal | `app/features/contract_manufacturing/frontend/static/orders.js:55,69`; `sharing.js:33,40`; `portal.js` | No polling. After a save the page does `location.reload()`. A supplier or customer changing shared steps or ready dates is not seen by the other side until reload. Portal is a separate auth realm (`portal_security.py`), so topic grants differ | 0 | `org:<org>:contracts` (new), plus a portal topic keyed to the portal user -> `changed` | The reloads; manual refresh | M | L | 0.7 |
| Compliance pages (checks, NZ Alcohol, excise, recalls) | `app/features/compliant/frontend/static/*.js`, `app/features/recalls`, `app/features/compliance_checks` | No polling, no LiveSync (none found). Compliance findings arrive through `/api/core/system-findings` and the sidebar badge, which is covered above | 0 | `org:<org>:compliance` -> `changed` | Existing fetch on load | L | M | 0.5 |
| Stocktake, site transfers | `app/features/inventory/frontend/js/stocktake.js`; `app/features/site_transfers` (event `site_transfer.received` exists) | No polling, no LiveSync. Two people counting or receiving at once do not see each other | 0 | `org:<org>:inventory` -> `changed` | Existing fetch on load | M | M | 1.0 |
| Home "Needs attention" / feed items | `app/core/frontend/js/feature-attention.js:14` (`/api/core/attention`, `app/core/attention.py`) | Fetched once when the Notifications page binds. No refresh. Attention items come from feature providers (`attention.py:24-40`) with no event | 0 | `org:<org>:attention` -> `changed`, published by the owning feature | Existing one-shot fetch | M | M | 1.0 |
| Hub DMs (PULSE-HUB) | Not in this tree. MR !777: `/api/hub/updates`, polled every 5s and 30s per the brief. Not surveyed | Polling (per brief) | Per brief 12 and 2 per min, if both timers run. Unknown otherwise | `user:<user_id>` -> `hub.dm` | The existing 5s/30s polls | H | M | 1.5 (planned, tracked separately) |

## Not candidates (look live, but should not use Pulse)

| Place | file:line | Why not |
|---|---|---|
| Batch age clock | `batches.js:578` | `setInterval(render, 60000)` only re-renders text from the clock. No network call. |
| Dashboard time-driven refresh | `dashboard.js:620-629` | Figures change because time passes (evidence due dates, a new day). No write happens, so there is nothing to publish. Keep the timer. |
| Session keep-alive | `settings-controller.js:1549-1615` | It exists to refresh the server-side session. A push cannot do that. Only a real request does. |
| Session expired redirect | `app/ui/templates/session_expired.html:94`; `settings-controller.js:1649`; `session-ended.js:126` | Local countdown and a one-shot `/auth/me` check on tab focus. Not a poll. |
| Progress bar and flash toasts | `common.js:268`, `live-sync.js:206`, `flows2-init.js:673` | Pure animation and display timers. |
| Barcode scanner loop | `inventory-barcode-spa.js:18,440` | Camera frame loop (250-600ms). Local, no server calls. |
| Reloads after the user's own save | `execution-record.js:55`, `costs.js:90`, `core2-page.js:230`, `orders.js:55,69`, `sharing.js:33,40` | Response to the user's own action, not to someone else's change. |
| Xero sync as a job | `oauth_routes.py:274`, `xero_sync_service.py:90` | One synchronous request. There is no background job or progress to stream. Only the status read (Area 3) benefits. |
| CRM contact import | `api_routes.py:107` (`contact_import.py`) | Synchronous POST with a preview step. No job state. |
| Data export ZIP | `app/features/data_export/routes.py:66` (`stream_with_context` `:97`) | One streamed download, rate limited to 3/hour and 10/day. No polling, no job. |
| Admin site (`staff_site`) | `app/admin_site/routes.py:1` (docstring: "Server-rendered forms, no scripts") | Separate Flask app, no scripts, no timers, no org-scoped topic model. Low traffic. |
| MCP server | `bize_mcp/client.py:141` | Request/response tools. The only waiting is a one-off honour of `Retry-After` on 429. The assistant has no live channel to receive hints. |
| Attention and system-findings caches | `core-api.js:308`, `dashboard_routes.py:917` | Caches, not polls. Pulse would only cut their invalidation delay. |
| Findings generation | `app/cli/maintenance.py:9` (`warm-system-findings`) | A CLI warm-up, not a user-facing refresh. |

Other facts worth knowing:
- No background workers exist in `app/` (grep for threads, celery, scheduler found only locks in
  `mcp_oauth/services/rate_limit.py` and `internal_counters.py`). There are no long-running jobs
  with progress to push today.
- `changes_feed.py:38` limits feed events to six entity types. CRM, Xero, tasting, site transfer
  and compliance events are written to `entity_events` but never reach browsers.

## Ranked adoption order

1. **Hub DMs (PULSE-HUB), `user:<user_id>`.** Already planned on MR !777, and the worst poller
   per the brief (5s and 30s). Proves the publish, ticket and `Pulse.on` path end to end.
2. **LiveSync transport swap, `org:<org>:{inventory,executions,processes,cases}`.** One edit
   in `live-sync.js` upgrades ten subscribers (Inventory, Live Batches, Hub overview, process
   page, step page, source map, sidebar badge, notifications, cases queue and detail) and cuts the
   idle poll from 4/min to about 1/min (60s safety net). Highest benefit for the least code.
3. **Dashboard, `org:<org>:*`.** Already rides LiveSync, so it speeds up with #2. Keep the 60s
   timer unchanged. No separate work beyond a check that the debounce still holds.
4. **Xero sync status, `org:<org>:crm`.** The sync event already exists. Needs only a
   publish plus a small client handler on `integrations.js`. Good first non-LiveSync topic.
5. **Hub overview and Live Batches publish coverage.** Confirm every write path that feeds
   `/api/core/hub/overview` publishes (inventory quantity writes, step amendments). A missed
   publish is only a slower page, thanks to the safety net, but it should be checked.
6. **Stocktake and site transfers, `org:<org>:inventory`.** Multi-user concurrency with no live
   mechanism today. Reuses the inventory channel from #2.
7. **Home "Needs attention", `org:<org>:attention`.** Needs each provider to publish, so it is
   spread across features.
8. **CRM customers, invoices, tasks, notes, `org:<org>:crm`.** Events exist; the pages need
   handlers, and the changes-feed whitelist would grow or the pages would fetch their own lists.
9. **Contract manufacturing (orders, portal), `org:<org>:contracts`.** Largest effort: separate
   portal auth realm needs its own topic grant model.
10. **Compliance pages, `org:<org>:compliance`.** Low benefit, as compliance data mostly changes
    slowly and already reaches the badge through #2.

Not adopting: admin site, MCP server, session keep-alive, data export, imports, clocks and
animation timers (see above).

## Unknowns

- Real event rates per org (how many colleagues change things per minute). Event-driven loads
  above are therefore "per event", not per minute.
- Whether `/api/hub/updates` is the only DM endpoint, and how MR !777 splits its 5s and 30s
  timers. Taken from the brief, not read.
- Cost of one `/api/core/changes` call on a large org. Only the query shape was read
  (`changes_feed.py:~93-125`), not measured.
