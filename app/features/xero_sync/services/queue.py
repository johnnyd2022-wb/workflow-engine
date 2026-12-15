"""What a web request may do about Xero sync: ask for one, and read where it stands.

Nothing here calls Xero or imports the sync code, so a request handler never waits on Xero. The worker
(``services/worker.py``) does the work. ``tests/test_xero_sync_import_guard.py`` holds that line.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.xero_sync.models.heartbeat import XeroSyncHeartbeat
from app.features.xero_sync.models.sync_request import XeroSyncRequest
from app.features.xero_sync.repositories.sync_request_repo import XeroSyncRequestRepository
from app.features.xero_sync.services.settings import xero_sync_settings
from app.observability import get_logger

logger = get_logger(__name__)

WORKER_ALIVE_WITHIN = timedelta(minutes=2)
WEBHOOK_RECEIPT_PREFIX = "xero-webhook:"

# What the page says about a run that didn't finish. Never the exception text: it can carry SQL or Xero data.
ERROR_MESSAGES = {
    "reconnect_required": "Xero needs reconnecting. Reconnect it in Settings › Integrations.",
    "rate_limited": "Xero asked Biz-E to slow down. The sync will carry on by itself shortly.",
    "partial": "The last Xero sync didn't bring everything in. The next sync will try again.",
    "failed": "The last Xero sync didn't finish. It will try again by itself.",
}
DISABLED_MESSAGE = "Xero sync is switched off on this server."
HISTORICAL_MESSAGES = {
    "reconnect_required": "Biz-E needs permission to read purchases. Reconnect Xero in Settings, then try again.",
    "rate_limited": "Xero asked Biz-E to slow down. The purchases will load by themselves shortly.",
    "failed": "Loading purchases from Xero failed. Try again in a minute.",
}


class XeroSyncDisabledError(Exception):
    """The kill switch is off: nothing may be queued."""


class HistoricalRunBusyError(Exception):
    """The org already has a different historical purchases run queued or running."""


def sync_enabled() -> bool:
    return xero_sync_settings().enabled


def enqueue_sync(
    db: Session, org_id: UUID, kind: str, *, triggered_by: str, requested_by: UUID | None = None
) -> tuple[XeroSyncRequest, bool]:
    """Queue an incremental or full sync for ``org_id`` (or return the one already waiting). The caller commits.

    Raises ``XeroSyncDisabledError`` when the kill switch is off.
    """
    if kind not in ("incremental", "full"):
        raise ValueError("kind must be incremental or full")
    if not sync_enabled():
        raise XeroSyncDisabledError(DISABLED_MESSAGE)
    row, created = XeroSyncRequestRepository(db).enqueue(
        org_id, kind, triggered_by=triggered_by, requested_by=requested_by
    )
    logger.info(
        "xero_sync.enqueued" if created else "xero_sync.coalesced",
        org_id=str(org_id),
        request_id=str(row.id),
        kind=row.kind,
        triggered_by=triggered_by,
    )
    return row, created


def enqueue_sync_quietly(db: Session, org_id: UUID, kind: str, *, triggered_by: str) -> XeroSyncRequest | None:
    """For a path where the sync is a follow-up (an invoice was just created): queue it if sync is on,
    never fail the caller. Runs in a savepoint so a failure leaves the caller's transaction usable."""
    if not sync_enabled():
        return None
    try:
        with db.begin_nested():
            row, _ = enqueue_sync(db, org_id, kind, triggered_by=triggered_by)
        return row
    except Exception:
        logger.exception("xero_sync.enqueue_failed", org_id=str(org_id), triggered_by=triggered_by)
        return None


def enqueue_historical_purchases(
    db: Session, org_id: UUID, date_from: date, date_to: date, *, requested_by: UUID | None = None
) -> tuple[XeroSyncRequest, bool]:
    """Queue a costing historical purchases run (live-cogs 8.1c-2). Identical ranges coalesce."""
    if not sync_enabled():
        raise XeroSyncDisabledError(DISABLED_MESSAGE)
    key = f"{date_from.isoformat()}:{date_to.isoformat()}"
    repo = XeroSyncRequestRepository(db)
    repo.lock_history_enqueue(org_id)
    active = repo.active_historical(org_id)
    if active is not None:
        if active.coalesce_key != key:
            raise HistoricalRunBusyError("Purchases from Xero are already loading. Try again when that run finishes.")
        return active, False
    row, created = repo.enqueue(
        org_id,
        "historical_purchases",
        triggered_by="costing_history",
        requested_by=requested_by,
        params={"from": date_from.isoformat(), "to": date_to.isoformat()},
        coalesce_key=key,
    )
    logger.info(
        "xero_sync.enqueued" if created else "xero_sync.coalesced",
        org_id=str(org_id),
        request_id=str(row.id),
        kind=row.kind,
        triggered_by="costing_history",
    )
    return row, created


def request_state(row: XeroSyncRequest) -> dict:
    """A request as the API shows it: ids, status, counts and a plain-words error. Never raw errors."""
    return {
        "request_id": str(row.id),
        "kind": row.kind,
        "status": row.status,
        "requested_at": _iso(row.requested_at),
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
        "result": row.result or None,
        "error_code": row.error_code,
        "error": _message(row),
    }


def _message(row: XeroSyncRequest) -> str | None:
    if not row.error_code:
        return None
    if row.kind == "historical_purchases":
        return HISTORICAL_MESSAGES.get(row.error_code, HISTORICAL_MESSAGES["failed"])
    return ERROR_MESSAGES.get(row.error_code)


def sync_status(
    db: Session, org_id: UUID, *, connected: bool, tenant_id: str | None = None, connected_at: datetime | None = None
) -> dict:
    """Where the org's Xero sync stands, for "Last synced from Xero" and the error state."""
    settings = xero_sync_settings()
    repo = XeroSyncRequestRepository(db)
    active = repo.active_sync(org_id)
    last = repo.latest_finished_sync(org_id, started_after=connected_at)
    last_success_at = _last_success_at(db, org_id, tenant_id)
    now = utc_now()
    stale = bool(connected) and (
        last_success_at is None or now - last_success_at > timedelta(minutes=settings.stale_after_minutes)
    )
    last_error_code = last.error_code if last is not None and last.status == "failed" else None
    return {
        "enabled": settings.enabled,
        "disabled_message": None if settings.enabled else DISABLED_MESSAGE,
        "state": active.status if active is not None else "idle",
        "request_id": str(active.id) if active is not None else None,
        "last_success_at": _iso(last_success_at),
        "last_finished_at": _iso(last.finished_at) if last is not None else None,
        "error_code": last_error_code,
        "error": ERROR_MESSAGES.get(last_error_code) if last_error_code else None,
        "stale": stale,
        "worker_alive": _worker_alive(db, now),
        # How the last run matched sales to batches: counts only (Sales settings' "Sales matched" note).
        "last_result": _match_counts(last.result if last is not None else None),
    }


def _match_counts(result: dict | None) -> dict | None:
    if not result:
        return None
    keys = ("sales_allocated", "sales_unmapped", "sales_insufficient_stock")
    return {key: int(result.get(key) or 0) for key in keys}


def _last_success_at(db: Session, org_id: UUID, tenant_id: str | None):
    from app.features.crm.models.xero_sync_job import XeroSyncJob

    query = db.query(XeroSyncJob.completed_at).filter(XeroSyncJob.org_id == org_id, XeroSyncJob.status == "completed")
    if tenant_id is not None:
        query = query.filter(XeroSyncJob.xero_tenant_id == tenant_id)
    row = query.order_by(XeroSyncJob.completed_at.desc().nulls_last()).first()
    return row[0] if row else None


def _worker_alive(db: Session, now) -> bool:
    newest = db.query(XeroSyncHeartbeat.beat_at).order_by(XeroSyncHeartbeat.beat_at.desc()).first()
    return bool(newest) and now - newest[0] <= WORKER_ALIVE_WITHIN


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None
