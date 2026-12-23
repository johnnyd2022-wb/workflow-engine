"""The Xero sync worker loop (``uv run workflow xero worker``, container ``xero-sync-<env>``).

Each tick, when the kill switch is on:

1. reclaim rows left ``running`` by a worker that stopped beating (a crash or a deploy; AC10);
2. at most once a minute, the hourly scheduler: queue an incremental sync for every connected org whose
   last sync request is older than ``interval_minutes`` plus that org's stable jitter (AC3), and log
   ``xero_sync.stale`` for an org with no successful sync in ``stale_after_minutes`` (once an hour);
3. claim due rows one at a time (``FOR UPDATE SKIP LOCKED``) and run each under the org's advisory lock.

One org at a time, serially. A separate thread beats the heartbeat every 30 s with its own session, so the
health check stays green through a long sync. With the switch off the loop only beats.
"""

from __future__ import annotations

import hashlib
import os
import socket
import threading
import time
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert

from app.core.db.models.api_idempotency_key import ApiIdempotencyKey
from app.core.security.tenant_scope import unscoped
from app.core.utils.time import utc_now
from app.features.xero_sync.models.heartbeat import XeroSyncHeartbeat
from app.features.xero_sync.models.sync_request import XeroSyncRequest
from app.features.xero_sync.repositories.sync_request_repo import XeroSyncRequestRepository
from app.features.xero_sync.services import metrics, runner, topics
from app.features.xero_sync.services.queue import WEBHOOK_RECEIPT_PREFIX
from app.features.xero_sync.services.settings import XeroSyncSettings, xero_sync_settings
from app.observability import get_logger

logger = get_logger(__name__)

HEARTBEAT_EVERY = 30  # seconds
DEAD_AFTER = timedelta(minutes=5)  # a worker whose heartbeat is older than this is gone
PRUNE_HEARTBEATS_AFTER = timedelta(days=1)
SCHEDULE_EVERY = 60  # seconds between scheduler passes
BILLING_EVERY = 3600  # seconds between looks for customer invoices that are due
ERASE_EVERY = 86400  # seconds between looks for closed accounts whose 30 days are up
POLL_EVERY = 2  # seconds between queue polls when idle


def jitter_seconds(org_id: UUID, jitter_minutes: int) -> int:
    """A stable per-org offset in [0, jitter_minutes*60), so orgs don't all sync on the same minute."""
    span = jitter_minutes * 60
    if span <= 0:
        return 0
    return int.from_bytes(hashlib.sha256(org_id.bytes).digest()[:8], "big") % span


class XeroSyncWorker:
    def __init__(self, *, session_factory=None, engine=None, settings: XeroSyncSettings | None = None, worker_id=None):
        if session_factory is None or engine is None:
            from app.core.db import SessionLocal
            from app.core.db import engine as default_engine

            session_factory = session_factory or SessionLocal
            engine = engine or default_engine
        self.session_factory = session_factory
        self.engine = engine
        self._settings = settings
        self.worker_id = worker_id or f"{socket.gethostname()[:40]}-{uuid4().hex[:12]}"
        self.hostname = socket.gethostname()[:255]
        self._stop = threading.Event()
        self._last_schedule = float("-inf")
        self._last_receipt_prune = float("-inf")
        self._last_billing = float("-inf")
        self._last_erase = float("-inf")
        self._abandoned: set[UUID] = set()
        self._stale_logged: dict[str, float] = {}

    @property
    def settings(self) -> XeroSyncSettings:
        return self._settings or xero_sync_settings()

    # --- heartbeat ------------------------------------------------------------------------------

    def beat(self) -> None:
        db = self.session_factory()
        try:
            now = utc_now()
            db.execute(
                insert(XeroSyncHeartbeat.__table__)
                .values(
                    worker_id=self.worker_id,
                    hostname=self.hostname,
                    pid=os.getpid(),
                    enabled=self.settings.enabled,
                    started_at=now,
                    beat_at=now,
                )
                .on_conflict_do_update(
                    index_elements=["worker_id"], set_={"beat_at": now, "enabled": self.settings.enabled}
                )
            )
            db.commit()
        finally:
            db.close()

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_EVERY):
            try:
                self.beat()
            except Exception:
                logger.exception("xero_sync.heartbeat_failed", worker_id=self.worker_id)

    def prune_heartbeats(self) -> None:
        db = self.session_factory()
        try:
            db.execute(delete(XeroSyncHeartbeat).where(XeroSyncHeartbeat.beat_at < utc_now() - PRUNE_HEARTBEATS_AFTER))
            db.commit()
        finally:
            db.close()

    # --- recovery -------------------------------------------------------------------------------

    def recover_stuck(self) -> int:
        """Requeue (or fail, after MAX_ATTEMPTS) rows whose worker has stopped beating."""
        db = self.session_factory()
        recovered_ids = set()
        try:
            with unscoped():  # cross-org by design: the worker serves every org
                now = utc_now()
                alive = {
                    w
                    for (w,) in db.query(XeroSyncHeartbeat.worker_id).filter(
                        XeroSyncHeartbeat.beat_at >= now - DEAD_AFTER
                    )
                }
                rows = (
                    db.query(XeroSyncRequest)
                    .filter(XeroSyncRequest.status == "running")
                    .with_for_update(skip_locked=True)
                    .all()
                )
                for row in rows:
                    if row.worker_id in alive and row.id not in self._abandoned:
                        continue
                    # A paused heartbeat does not mean ownership was lost. Never recover a live org run.
                    with runner.org_lock(self.engine, row.org_id) as taken:
                        if not taken:
                            continue
                        recovered_ids.add(row.id)
                        if (row.attempts or 0) >= runner.MAX_ATTEMPTS:
                            row.status = "failed"
                            row.error_code = "failed"
                            row.finished_at = now
                            row.updated_at = now
                        else:
                            runner._back_to_queue(db, row, now, spend_attempt=True)
                    logger.warning(
                        "xero_sync.recovered_stuck",
                        org_id=str(row.org_id),
                        request_id=str(row.id),
                        dead_worker=row.worker_id,
                        status=row.status,
                    )
            db.commit()
            self._abandoned.difference_update(recovered_ids)
        finally:
            db.close()
        return len(recovered_ids)

    # --- scheduler ------------------------------------------------------------------------------

    def prune_webhook_receipts(self) -> None:
        """Keep 35 days. Xero retries for 24 hours and can replay events for 31 days."""
        db = self.session_factory()
        try:
            with unscoped():  # All orgs, including disconnected ones. Only receipts made by this webhook.
                db.execute(
                    delete(ApiIdempotencyKey).where(
                        ApiIdempotencyKey.key == WEBHOOK_RECEIPT_PREFIX + ApiIdempotencyKey.payload_hash,
                        ApiIdempotencyKey.created_at < utc_now() - timedelta(days=35),
                    )
                )
                db.commit()
        finally:
            db.close()

    def schedule_due(self) -> list[UUID]:
        """Queue an incremental sync for each connected org that is due. Returns the orgs queued."""
        from app.features.crm.models.xero_tenant import XeroTenant

        if time.monotonic() - self._last_receipt_prune >= 86400:
            self._last_receipt_prune = time.monotonic()
            try:
                self.prune_webhook_receipts()
            except Exception:
                logger.exception("xero_sync.receipt_prune_failed")
        settings = self.settings
        interval = timedelta(minutes=settings.interval_minutes)
        db = self.session_factory()
        queued: list[UUID] = []
        try:
            with unscoped():  # every connected org, by design
                org_ids = [
                    o for (o,) in db.query(XeroTenant.org_id).filter(XeroTenant.is_connected.is_(True)).distinct().all()
                ]
                now = utc_now()
                for org_id in org_ids:
                    repo = XeroSyncRequestRepository(db)
                    if repo.active_sync(org_id) is not None:
                        continue
                    last = repo.last_sync_activity(org_id)
                    due_at = (
                        None
                        if last is None
                        else last + interval + timedelta(seconds=jitter_seconds(org_id, settings.jitter_minutes))
                    )
                    if due_at is not None and due_at > now:
                        continue
                    _, created = repo.enqueue(org_id, "incremental", triggered_by="scheduled")
                    if created:
                        queued.append(org_id)
                db.commit()
                self._log_stale(db, org_ids, now, settings)
        finally:
            db.close()
        if queued:
            logger.info("xero_sync.scheduled", orgs=len(queued))
        return queued

    def _log_stale(self, db, org_ids, now, settings) -> None:
        from sqlalchemy import func

        from app.features.crm.models.xero_sync_job import XeroSyncJob

        limit = timedelta(minutes=settings.stale_after_minutes)
        last_success = (
            dict(
                db.query(XeroSyncJob.org_id, func.max(XeroSyncJob.completed_at))
                .filter(XeroSyncJob.org_id.in_(org_ids), XeroSyncJob.status == "completed")
                .group_by(XeroSyncJob.org_id)
                .all()
            )
            if org_ids
            else {}
        )
        for org_id in org_ids:
            when = last_success.get(org_id)
            if when is not None:
                metrics.seed_last_success(org_id, when.timestamp())
            if when is not None and now - when <= limit:
                continue
            key = str(org_id)
            if time.monotonic() - self._stale_logged.get(key, -1e9) < 3600:
                continue
            self._stale_logged[key] = time.monotonic()
            logger.warning(
                "xero_sync.stale",
                org_id=key,
                last_success_at=when.isoformat() if when else None,
                stale_after_minutes=settings.stale_after_minutes,
            )

    # --- the queue ------------------------------------------------------------------------------

    def claim(self, org_ids=None) -> tuple[UUID, UUID] | None:
        db = self.session_factory()
        try:
            with unscoped():  # the oldest due row of any org
                row = XeroSyncRequestRepository(db).claim_next(utc_now(), org_ids)
                if row is None:
                    db.rollback()
                    return None
                row.worker_id = self.worker_id
                claimed = (row.id, row.org_id)
                db.commit()
                return claimed
        finally:
            db.close()

    def run_pending(self, limit: int | None = None, org_ids=None) -> list[runner.RunOutcome]:
        """Claim and run due rows until none is due (or ``limit`` runs), optionally only ``org_ids``'s.
        Does nothing when switched off."""
        outcomes: list[runner.RunOutcome] = []
        if not self.settings.enabled:
            return outcomes
        while limit is None or len(outcomes) < limit:
            if self._stop.is_set():
                break
            claimed = self.claim(org_ids)
            if claimed is None:
                break
            request_id, org_id = claimed
            try:
                outcome = runner.run_claimed(
                    self.session_factory,
                    self.engine,
                    request_id,
                    org_id,
                    worker_id=self.worker_id,
                    publish_hint=topics.publish_synced,
                )
            except Exception:
                # The claim transaction already committed. Recover this row even if our heartbeat stays fresh.
                self._abandoned.add(request_id)
                logger.exception("xero_sync.claim_abandoned", org_id=str(org_id), request_id=str(request_id))
                outcome = runner.RunOutcome("abandoned")
            outcomes.append(outcome)
        return outcomes

    def tick(self, *, limit: int | None = None) -> list[runner.RunOutcome]:
        """One pass. The heartbeat thread beats; ``serve_forever`` starts it."""
        if not self.settings.enabled:
            return []
        self.recover_stuck()
        if time.monotonic() - self._last_schedule >= SCHEDULE_EVERY:
            self._last_schedule = time.monotonic()
            self.schedule_due()
        return self.run_pending(limit=limit)

    def issue_customer_invoices(self) -> None:
        """BILLING-INVOICES: this is the one process that is always running, so it also makes the invoices
        biz-e's customers are due. Its own switch ([billing] issuer_org_id), not the Xero sync's."""
        if time.monotonic() - self._last_billing < BILLING_EVERY:
            return
        self._last_billing = time.monotonic()
        from app.features.billing.issue import issue_due

        db = self.session_factory()
        try:
            issue_due(db)
        except Exception:  # a billing fault never stops the sync; the next look retries
            logger.exception("billing_run_failed")
        finally:
            db.close()

    def erase_closed_accounts(self) -> None:
        """ACCOUNT-CLOSE: once a day, erase the closed accounts that are due. Does nothing unless
        [account_closure] erase_enabled is on; it doesn't depend on the Xero sync's switch."""
        if time.monotonic() - self._last_erase < ERASE_EVERY:
            return
        self._last_erase = time.monotonic()
        from app.features.account_closure.service import erase_due

        db = self.session_factory()
        try:
            erased, failed = erase_due(db)
            if erased or failed:
                logger.info("account_erase_run", erased=erased, failed=failed)
        except Exception:  # never stops the sync; the next look retries
            logger.exception("account_erase_run_failed")
        finally:
            db.close()

    # --- process --------------------------------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()

    def serve_forever(self) -> None:
        logger.info(
            "xero_sync.worker_started",
            worker_id=self.worker_id,
            enabled=self.settings.enabled,
            interval_minutes=self.settings.interval_minutes,
        )
        self.prune_heartbeats()
        self.beat()
        beater = threading.Thread(target=self._heartbeat_loop, name="xero-sync-heartbeat", daemon=True)
        beater.start()
        try:
            while not self._stop.is_set():
                self.issue_customer_invoices()
                self.erase_closed_accounts()
                try:
                    if self.tick(limit=1):
                        continue
                except Exception:  # never let one bad tick end the service
                    logger.exception("xero_sync.tick_failed", worker_id=self.worker_id)
                self._stop.wait(POLL_EVERY)
        finally:
            self._stop.set()
            logger.info("xero_sync.worker_stopped", worker_id=self.worker_id)


def heartbeat_age(session_factory=None, hostname: str | None = None) -> timedelta | None:
    """Age of the newest heartbeat for ``hostname`` (default: this host), or None if there is none."""
    if session_factory is None:
        from app.core.db import SessionLocal

        session_factory = SessionLocal
    db = session_factory()
    try:
        row = (
            db.query(XeroSyncHeartbeat.beat_at)
            .filter(XeroSyncHeartbeat.hostname == (hostname or socket.gethostname()[:255]))
            .order_by(XeroSyncHeartbeat.beat_at.desc())
            .first()
        )
        return None if row is None else utc_now() - row[0]
    finally:
        db.close()
