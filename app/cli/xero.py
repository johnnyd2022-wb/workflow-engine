"""``workflow xero worker|health|status|enqueue``: the standalone Xero sync service (spec .agents/specs/xero_sync.md).

``worker`` is the container's entrypoint (``xero-sync-<env>``): the only long-running process that runs Xero
syncs. ``health`` is its Docker health check. The worker never runs migrations.
"""

from __future__ import annotations

import signal
import sys
from datetime import timedelta
from uuid import UUID

import click

HEALTHY_WITHIN = timedelta(minutes=2)


@click.group()
def xero():
    """The Xero sync worker and its operations."""


@xero.command()
@click.option("--once", is_flag=True, help="Run one pass (schedule + drain the queue) and exit.")
def worker(once: bool):
    """Run the Xero sync worker: hourly scheduler, queue, heartbeat."""
    from app.observability import configure_logging, configure_metrics, configure_tracing
    from app.utils.config_loader import config

    configure_logging(config)
    configure_tracing(None, config)
    configure_metrics(config)

    from app.features.xero_sync.services.worker import XeroSyncWorker

    w = XeroSyncWorker()
    if once:
        w.beat()
        w._last_schedule = -1e9
        outcomes = w.tick()
        click.echo(f"{len(outcomes)} request(s) run; enabled={w.settings.enabled}")
        return

    def _stop(signum, _frame):
        click.echo(f"Signal {signum}: finishing the current run, then stopping.", err=True)
        w.stop()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    w.serve_forever()


@xero.command()
def health():
    """Exit 0 when this host's worker beat in the last 2 minutes (the container health check)."""
    from app.features.xero_sync.services.worker import heartbeat_age

    try:
        age = heartbeat_age()
    except Exception as exc:  # noqa: BLE001 - a health probe reports, it doesn't trace
        click.echo(f"unhealthy: {type(exc).__name__}", err=True)
        sys.exit(1)
    if age is None or age > HEALTHY_WITHIN:
        click.echo(f"unhealthy: last heartbeat {age}", err=True)
        sys.exit(1)
    click.echo(f"healthy: last heartbeat {int(age.total_seconds())}s ago")


@xero.command()
@click.option("--org-id", required=True, type=click.UUID)
@click.option("--full", is_flag=True, help="A full sync instead of an incremental one.")
def enqueue(org_id: UUID, full: bool):
    """Queue a sync for one org (the worker runs it)."""
    from app.core.db import SessionLocal
    from app.core.security.tenant_scope import tenant_scope
    from app.features.xero_sync.services.queue import XeroSyncDisabledError, enqueue_sync

    db = SessionLocal()
    try:
        with tenant_scope(org_id):
            row, created = enqueue_sync(db, org_id, "full" if full else "incremental", triggered_by="cli")
            db.commit()
        click.echo(f"{'queued' if created else 'already queued'}: {row.id}")
    except XeroSyncDisabledError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        db.close()


@xero.command()
@click.option("--org-id", required=True, type=click.UUID)
def status(org_id: UUID):
    """Print an org's sync state as the status API sees it."""
    import json

    from app.core.db import SessionLocal
    from app.core.security.tenant_scope import tenant_scope
    from app.features.xero_sync.services.queue import sync_status

    db = SessionLocal()
    try:
        with tenant_scope(org_id):
            click.echo(json.dumps(sync_status(db, org_id, connected=True), indent=2))
    finally:
        db.close()
