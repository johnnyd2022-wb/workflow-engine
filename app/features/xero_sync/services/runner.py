"""Run one claimed ``xero_sync_requests`` row: the only place outside the CLI that runs ``XeroSyncService``.

The per-org lock is a **session-level** ``pg_try_advisory_lock`` on a connection of its own, held for the
whole run and released in ``finally`` (and by Postgres if the process dies). A transaction-level lock would
not do: the sync commits per phase and every few hundred records, and would let a second sync in at its
first commit (spec .agents/specs/xero_sync.md, round 1 G3).
"""

from __future__ import annotations

import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security.tenant_scope import tenant_scope
from app.core.utils.time import utc_now
from app.features.crm.services.xero_api_client import (
    XeroInsufficientScopeError,
    XeroRateLimitedError,
    worker_call_context,
)
from app.features.crm.services.xero_oauth_service import XeroTokenExpiredError
from app.features.crm.services.xero_sync_service import PurchasesNeedReconnectError, XeroSyncService
from app.features.xero_sync.models.sync_request import XeroSyncRequest
from app.features.xero_sync.repositories.sync_request_repo import (
    QUEUED_UNIQUE_INDEX,
    XeroSyncRequestRepository,
)
from app.features.xero_sync.services import metrics
from app.observability import get_logger, start_span

logger = get_logger(__name__)

MAX_ATTEMPTS = 3
RETRY_BACKOFF = (timedelta(minutes=1), timedelta(minutes=5))
# Lock namespace: the first key of a two-key advisory lock, so it can't collide with other features' locks.
_LOCK_NAMESPACE = 0x58534E43  # "XSNC"


def org_lock_key(org_id: UUID) -> int:
    """The second advisory-lock key for an org: a stable signed 32-bit number."""
    return zlib.crc32(org_id.bytes) - (1 << 31)


@contextmanager
def org_lock(engine, org_id: UUID) -> Iterator[bool]:
    """Try the org's session-level advisory lock on a dedicated connection. Yields whether it was taken."""
    conn = engine.connect()
    params = {"ns": _LOCK_NAMESPACE, "key": org_lock_key(org_id)}
    try:
        try:
            taken = bool(conn.execute(text("SELECT pg_try_advisory_lock(:ns, :key)"), params).scalar())
            conn.commit()
        except Exception:
            # The server may have acquired the lock before the connection reported an error.
            conn.invalidate()
            raise
        try:
            yield taken
        finally:
            if taken:
                try:
                    conn.execute(text("SELECT pg_advisory_unlock(:ns, :key)"), params)
                    conn.commit()
                except Exception:
                    # Discard the physical session so a pooled connection cannot retain the lock.
                    conn.invalidate()
                    raise
    finally:
        conn.close()


@dataclass
class RunOutcome:
    status: str  # done | failed | retry | requeued | deferred | skipped | abandoned
    error_code: str | None = None
    retry_at: object = None
    result: dict | None = None
    stats: dict = field(default_factory=dict)


def run_claimed(
    session_factory, engine, request_id: UUID, org_id: UUID, *, worker_id=None, publish_hint=None
) -> RunOutcome:
    """Run the claimed (``running``) request ``request_id`` of ``org_id`` and record how it ended.

    Every failure stays inside this org: the caller moves on to the next request whatever happens here.
    """
    started = time.monotonic()
    stats: dict = {}
    with org_lock(engine, org_id) as taken:
        if not taken:
            # Another worker is syncing this org right now (AC4): try again shortly, don't run alongside it.
            return _defer(session_factory, org_id, request_id, worker_id=worker_id)
        db: Session = session_factory()
        try:
            with tenant_scope(org_id), worker_call_context(stats):
                repo = XeroSyncRequestRepository(db)
                row = repo.get_for_org(org_id, request_id, lock=True)
                if not _owns_claim(row, worker_id):
                    return RunOutcome("skipped")
                retry_at = repo.cooldown_until(org_id, utc_now())
                if retry_at is not None:
                    _back_to_queue(db, row, retry_at, spend_attempt=False)
                    db.commit()
                    return RunOutcome("deferred")
                kind, params = row.kind, dict(row.params or {})
                db.commit()  # don't hold a snapshot open over the sync
                with start_span(
                    "xero_sync.run",
                    attributes={"org_id": str(org_id), "request_id": str(request_id), "kind": kind},
                ):
                    logger.info("xero_sync.run_started", org_id=str(org_id), request_id=str(request_id), kind=kind)
                    outcome = _execute(db, org_id, request_id, kind, params)
        except Exception as exc:  # noqa: BLE001 - one org's failure never reaches the others
            db.rollback()
            outcome = _classify(exc)
            logger.exception(
                "xero_sync.run_failed",
                org_id=str(org_id),
                request_id=str(request_id),
                error_code=outcome.error_code,
                error_type=type(exc).__name__,
            )
        finally:
            db.close()
        outcome.stats = stats
        _record(session_factory, org_id, request_id, outcome, worker_id=worker_id, publish_hint=publish_hint)
    duration_ms = (time.monotonic() - started) * 1000
    metrics.record_run(org_id, outcome.status, duration_ms, stats)
    logger.info(
        "xero_sync.run_finished",
        org_id=str(org_id),
        request_id=str(request_id),
        status=outcome.status,
        error_code=outcome.error_code,
        duration_ms=round(duration_ms),
        api_calls=stats.get("api_calls", 0),
        rate_limited=stats.get("rate_limited", 0),
    )
    return outcome


def _execute(db: Session, org_id: UUID, request_id: UUID, kind: str, params: dict) -> RunOutcome:
    service = XeroSyncService(db)
    if kind == "historical_purchases":
        stats = service.historical_purchases(
            org_id, date.fromisoformat(params["from"]), date.fromisoformat(params["to"])
        )
        db.commit()
        result = {
            "documents": int(stats.get("documents", 0)),
            "lines": int(stats.get("lines", 0)),
            "auto_recorded": int(stats.get("auto_recorded", 0)),
            "from": params["from"],
            "to": params["to"],
        }
        return RunOutcome("done", result=result)
    if kind == "full":
        result = service.full_sync(org_id, triggered_by=f"worker:{request_id}")
    else:
        result = service.incremental_sync(org_id, triggered_by=f"worker:{request_id}")
    payload = {
        "ok": result.success,
        "contacts_synced": result.contacts_synced,
        "invoices_synced": result.invoices_synced,
        "credit_notes_synced": result.credit_notes_synced,
        "sales_allocated": result.sales_allocated,
        "sales_unmapped": result.sales_unmapped,
        "sales_insufficient_stock": result.sales_insufficient_stock,
        "records_changed": result.records_changed,
        "errors_count": len(result.errors),
    }
    if result.success:
        return RunOutcome("done", result=payload)
    # Partial or failed: the sync already recorded per-record errors on its job; the next sync retries them.
    return RunOutcome("failed", "partial" if result.partial else "failed", result=payload)


def _classify(exc: Exception) -> RunOutcome:
    if isinstance(exc, XeroRateLimitedError):
        return RunOutcome("requeued", "rate_limited", retry_at=utc_now() + timedelta(seconds=exc.retry_after))
    if isinstance(exc, XeroTokenExpiredError | XeroInsufficientScopeError | PurchasesNeedReconnectError):
        return RunOutcome("failed", "reconnect_required")
    if isinstance(exc, ValueError) and "No connected Xero tenant" in str(exc):
        return RunOutcome("failed", "reconnect_required")
    return RunOutcome("retry", "failed")


def _owns_claim(row: XeroSyncRequest | None, worker_id: str | None) -> bool:
    return row is not None and row.status == "running" and (worker_id is None or row.worker_id == worker_id)


def _defer(session_factory, org_id: UUID, request_id: UUID, *, worker_id=None) -> RunOutcome:
    db: Session = session_factory()
    try:
        with tenant_scope(org_id):
            row = XeroSyncRequestRepository(db).get_for_org(org_id, request_id, lock=True)
            if _owns_claim(row, worker_id):
                _back_to_queue(db, row, utc_now() + timedelta(seconds=30), spend_attempt=False)
            db.commit()
    finally:
        db.close()
    logger.info("xero_sync.deferred_org_busy", org_id=str(org_id), request_id=str(request_id))
    return RunOutcome("deferred")


def _back_to_queue(db: Session, row: XeroSyncRequest, not_before, *, spend_attempt: bool) -> None:
    """Keep the original claim and its attempt count when it converges with a newer request."""
    now = utc_now()
    repo = XeroSyncRequestRepository(db)
    while True:
        try:
            with db.begin_nested():
                existing = repo.queued(row.org_id, row.kind, row.coalesce_key, lock=True)
                if existing is not None:
                    not_before = max(not_before, existing.not_before)
                    if existing.error_code == "rate_limited":
                        row.error_code = existing.error_code
                    existing.status = "done"
                    existing.coalesced_into = row.id
                    existing.finished_at = now
                    existing.updated_at = now
                    db.flush()  # Vacate the unique queued slot before moving the original row.
                row.status = "queued"
                row.not_before = not_before
                row.worker_id = None
                if not spend_attempt:
                    row.attempts = max(0, (row.attempts or 1) - 1)
                row.updated_at = now
                db.flush()
            return
        except IntegrityError as exc:
            # An enqueue can win between the lookup and flush. The savepoint leaves the claim usable.
            if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) != QUEUED_UNIQUE_INDEX:
                raise


def _record(
    session_factory, org_id: UUID, request_id: UUID, outcome: RunOutcome, *, worker_id=None, publish_hint=None
) -> None:
    """Write how the run ended, absorb the requests it answered, and send the Pulse hint, in one commit."""
    db: Session = session_factory()
    try:
        with tenant_scope(org_id):
            repo = XeroSyncRequestRepository(db)
            row = repo.get_for_org(org_id, request_id, lock=True)
            if not _owns_claim(row, worker_id):
                return
            now = utc_now()
            code = outcome.error_code
            if outcome.result is not None:
                row.result = outcome.result
            if outcome.status == "requeued":
                row.error_code = code
                _back_to_queue(db, row, outcome.retry_at, spend_attempt=False)
            elif (
                outcome.status == "retry" and row.kind != "historical_purchases" and (row.attempts or 0) < MAX_ATTEMPTS
            ):
                # Background syncs retry by themselves; a historical run has someone watching its dialog, who
                # gets the failure at once and can press again.
                row.error_code = code
                backoff = RETRY_BACKOFF[min((row.attempts or 1) - 1, len(RETRY_BACKOFF) - 1)]
                _back_to_queue(db, row, now + backoff, spend_attempt=True)
            else:
                final = "done" if outcome.status == "done" else "failed"
                outcome.status = final
                row.status = final
                row.error_code = code
                row.error_message = None if final == "done" else code
                row.finished_at = now
                row.updated_at = now
                if final == "done" and row.kind in ("incremental", "full") and row.started_at is not None:
                    repo.absorb_waiting_incrementals(org_id, into=row.id, requested_before=row.started_at)
                if publish_hint is not None:
                    publish_hint(db, org_id, row)
            db.commit()
    finally:
        db.close()
