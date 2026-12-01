"""The standalone Xero sync service (wb XERO-BG-SYNC, spec .agents/specs/xero_sync.md).

Web requests never run a Xero sync. They call ``services.queue.enqueue`` and return; the worker process
(``uv run workflow xero worker``, container ``xero-sync-<env>``) is the only thing that runs
``XeroSyncService``. ``tests/test_xero_sync_import_guard.py`` keeps it that way.

- ``services/queue.py``     enqueue + per-org status, imported by request handlers (no Xero code)
- ``services/runner.py``    runs one claimed request under the org's advisory lock (imports the sync)
- ``services/worker.py``    the loop: heartbeat, hourly scheduler, claim, run, stale detection
- ``services/rate_limit.py`` per-Xero-tenant limits (60/min, 5,000/day) and ``Retry-After``
"""
