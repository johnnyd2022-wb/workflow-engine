# The Xero sync worker

wb XERO-BG-SYNC. Spec: `.agents/specs/xero_sync.md`. Plan: `.agents/plans/xero-sync-service.md`.

Every Xero sync runs in one standalone process, `uv run workflow xero worker`, in its own container
`xero-sync-<env>` built from the app's image. No web request runs a sync: "Sync now", the first sync after
connecting Xero, invoice create and authorise, and the costing historical purchases run only add a row to
`xero_sync_requests` and return. `tests/test_xero_sync_import_guard.py` fails if any route can import
`XeroSyncService`.

## What it does

- **Queue.** It claims due rows with `FOR UPDATE SKIP LOCKED`, one org at a time. A second "Sync now" while one
  is waiting gets the same row back (a partial unique index), and a waiting full sync answers an incremental one.
- **Hourly.** Every connected org gets an incremental sync each `interval_minutes` (60), plus a stable per-org
  offset of up to `jitter_minutes` (10), so orgs don't all start together. Regular syncs also keep refresh tokens
  alive, since they lapse after 60 days unused.
- **No overlap.** It holds a session-level Postgres advisory lock per org for the whole run. A second worker
  defers that org's row by 30 s instead of running it alongside.
- **Xero's limits.** It allows 60 calls a minute and 4,900 per rolling 24 hours per Xero tenant. A 429 waits at
  least its `Retry-After`; a longer one requeues the org's row for when Xero allows it.
- **Failures.** One org's failure never reaches another. Transient errors retry after 1 min and then 5 min, three
  attempts in all. A dead connection fails at once with `reconnect_required`. A historical purchases run never
  retries by itself, because someone is waiting on its dialog.
- **Transactions.** Contacts and credit notes commit every 200 records. The invoice phase commits prices,
  lines and FIFO inventory changes together so all three survive or roll back together.
- **Write only changes.** An unchanged record is not written, so an hourly sync with nothing new bumps no be-cache
  generation and adds no event.
- **Crash recovery.** A row left `running` by a worker whose heartbeat is more than 5 min old is requeued (or
  failed, after three attempts). A worker also retries finalizing a claim that it abandoned after a
  database failure. A live org lock prevents recovery from reclaiming an active run.
- **Pulse.** When a run finishes, it publishes `xero.synced` on `org:<org_id>:xero`, if Pulse is on. Pages also
  poll, so they refresh either way.

## Turning it on in production

Production ships with it **off**. Routine imports and web historical purchases pause. Invoice
create/authorise and OAuth connect still perform their user-requested actions and queue no sync. The Xero status
read still refreshes a near-expiry token. The operator command `workflow costing enable --history-from …`
can still import historical purchases under the org lock.

1. Set `enabled = true` under `[xero_sync]` in `app/config/prod.ini` (and `prod.ini.template`), and merge.
2. Deploy as usual (`scripts/run_prod.sh`). The deploy already starts `xero-sync-prod` from the new image.
3. Check it: `docker inspect -f '{{.State.Health.Status}}' xero-sync-prod` shows `healthy`;
   `docker logs xero-sync-prod` shows `xero_sync.worker_started enabled=true`, then `xero_sync.scheduled`.

**Emergency stop without a deploy:** run the container with `BIZE_XERO_SYNC_ENABLED=0`. The environment can only
turn sync off, never on.

**Rollback:** set `enabled = false` and redeploy. Queued rows wait, and nothing else changes.

## Operating it

| | |
|---|---|
| Health | `uv run workflow xero health`: exit 0 if this host's worker beat in the last 2 min. The container's health check. |
| One org's state | `uv run workflow xero status --org-id <uuid>`, or `GET /api/crm/xero/status` → `sync` |
| Queue one | `uv run workflow xero enqueue --org-id <uuid> [--full]` |
| One pass | `uv run workflow xero worker --once` |
| Logs | `xero_sync.enqueued` / `coalesced` / `scheduled` / `run_started` / `run_finished` / `run_failed` / `deferred_org_busy` / `recovered_stuck` / `stale` |
| Spans | `xero_sync.run` (attributes: `org_id`, `request_id`, `kind`), wrapping the existing `xero.sync.*` spans |
| Metrics | `xero_sync.runs{outcome}`, `xero_sync.run_duration_ms{outcome}`, `xero_sync.api_calls`, `xero_sync.rate_limited`, `xero_sync.last_success_age_s{org_id}` |
| Stale | No successful sync for `stale_after_minutes` (180) logs `xero_sync.stale` once an hour per org, and sets `stale: true` in the status API. To alert, use `xero_sync.last_success_age_s > 10800`. |

The worker never runs migrations. A deploy that fails to start it never fails the deploy; the app keeps queueing,
and the next start drains the queue.
