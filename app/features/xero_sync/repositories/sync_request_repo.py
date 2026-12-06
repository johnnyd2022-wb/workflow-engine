"""Queries on ``xero_sync_requests``.

Per-org methods take ``org_id`` explicitly and filter inline, as every repository here does. The claim and
recovery methods are cross-org by design (the worker serves every org); callers run them inside
``unscoped()`` and they never return data to a request.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import exists, func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, aliased

from app.core.utils.time import utc_now
from app.features.xero_sync.models.sync_request import XeroSyncRequest

SYNC_KINDS = ("incremental", "full")
QUEUED_UNIQUE_INDEX = "uq_xero_sync_requests_queued"
_HISTORY_ENQUEUE_LOCK_NAMESPACE = 0x58485351


class XeroSyncRequestRepository:
    def __init__(self, db: Session):
        self.db = db

    # --- per org (request handlers and the worker) ---------------------------------------------

    def enqueue(
        self,
        org_id: UUID,
        kind: str,
        *,
        triggered_by: str,
        requested_by: UUID | None = None,
        params: dict | None = None,
        coalesce_key: str = "",
        not_before: datetime | None = None,
    ) -> tuple[XeroSyncRequest, bool]:
        """Queue a request, or return the one already waiting. ``(row, created)``.

        Race-safe: the partial unique index allows one queued row per (org, kind, coalesce_key), and the
        insert does nothing on conflict. A queued full sync also answers an incremental request, since it
        pulls everything an incremental would.
        """
        if kind == "incremental":
            waiting_full = self.queued(org_id, "full")
            if waiting_full is not None:
                return waiting_full, False
        now = utc_now()
        new_id = uuid4()
        stmt = (
            insert(XeroSyncRequest.__table__)
            .values(
                id=new_id,
                org_id=org_id,
                kind=kind,
                coalesce_key=coalesce_key,
                triggered_by=triggered_by,
                requested_by=requested_by,
                requested_at=now,
                status="queued",
                not_before=not_before or now,
                attempts=0,
                params=params or {},
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=["org_id", "kind", "coalesce_key"], index_where=text("status = 'queued'")
            )
            .returning(XeroSyncRequest.__table__.c.id)
        )
        inserted = self.db.execute(stmt).scalar()
        if inserted is not None:
            return self.get_for_org(org_id, inserted), True
        existing = self.queued(org_id, kind, coalesce_key)
        if existing is None:  # the waiting row was claimed between our insert and this read: queue again
            return self.enqueue(
                org_id,
                kind,
                triggered_by=triggered_by,
                requested_by=requested_by,
                params=params,
                coalesce_key=coalesce_key,
                not_before=not_before,
            )
        return existing, False

    def get_for_org(self, org_id: UUID, request_id: UUID, *, lock=False) -> XeroSyncRequest | None:
        query = self.db.query(XeroSyncRequest).filter(
            XeroSyncRequest.org_id == org_id, XeroSyncRequest.id == request_id
        )
        return (query.with_for_update() if lock else query).one_or_none()

    def queued(self, org_id: UUID, kind: str, coalesce_key: str = "", *, lock=False) -> XeroSyncRequest | None:
        query = self.db.query(XeroSyncRequest).filter(
            XeroSyncRequest.org_id == org_id,
            XeroSyncRequest.kind == kind,
            XeroSyncRequest.coalesce_key == coalesce_key,
            XeroSyncRequest.status == "queued",
        )
        return (query.with_for_update() if lock else query).one_or_none()

    def cooldown_until(self, org_id: UUID, now: datetime) -> datetime | None:
        return (
            self.db.query(func.max(XeroSyncRequest.not_before))
            .filter(
                XeroSyncRequest.org_id == org_id,
                XeroSyncRequest.status == "queued",
                XeroSyncRequest.error_code == "rate_limited",
                XeroSyncRequest.not_before > now,
            )
            .scalar()
        )

    def active_sync(self, org_id: UUID) -> XeroSyncRequest | None:
        """The org's queued or running incremental/full sync, running first."""
        return (
            self.db.query(XeroSyncRequest)
            .filter(
                XeroSyncRequest.org_id == org_id,
                XeroSyncRequest.kind.in_(SYNC_KINDS),
                XeroSyncRequest.status.in_(("queued", "running")),
            )
            .order_by(XeroSyncRequest.status.desc(), XeroSyncRequest.requested_at.asc())
            .first()
        )

    def lock_history_enqueue(self, org_id: UUID) -> None:
        """Hold a short transaction lock across the active-range check and enqueue."""
        self.db.execute(
            text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:org_id))"),
            {"namespace": _HISTORY_ENQUEUE_LOCK_NAMESPACE, "org_id": str(org_id)},
        )

    def active_historical(self, org_id: UUID) -> XeroSyncRequest | None:
        """The org's queued or running historical purchases run, if any."""
        return (
            self.db.query(XeroSyncRequest)
            .filter(
                XeroSyncRequest.org_id == org_id,
                XeroSyncRequest.kind == "historical_purchases",
                XeroSyncRequest.status.in_(("queued", "running")),
            )
            .order_by(XeroSyncRequest.requested_at.asc())
            .first()
        )

    def latest_finished_sync(self, org_id: UUID, *, started_after: datetime | None = None) -> XeroSyncRequest | None:
        query = self.db.query(XeroSyncRequest).filter(
            XeroSyncRequest.org_id == org_id,
            XeroSyncRequest.kind.in_(SYNC_KINDS),
            XeroSyncRequest.status.in_(("done", "failed")),
            XeroSyncRequest.coalesced_into.is_(None),
        )
        if started_after is not None:
            query = query.filter(XeroSyncRequest.started_at >= started_after)
        return query.order_by(XeroSyncRequest.finished_at.desc().nulls_last()).first()

    def last_sync_activity(self, org_id: UUID) -> datetime | None:
        """When the org's newest incremental/full request was asked for (any status): the scheduler's clock."""
        row = (
            self.db.query(XeroSyncRequest.requested_at)
            .filter(XeroSyncRequest.org_id == org_id, XeroSyncRequest.kind.in_(SYNC_KINDS))
            .order_by(XeroSyncRequest.requested_at.desc())
            .first()
        )
        return row[0] if row else None

    def absorb_waiting_incrementals(self, org_id: UUID, *, into: UUID, requested_before: datetime) -> int:
        """A finished sync answers every incremental request made before it started."""
        now = utc_now()
        return (
            self.db.query(XeroSyncRequest)
            .filter(
                XeroSyncRequest.org_id == org_id,
                XeroSyncRequest.kind == "incremental",
                XeroSyncRequest.status == "queued",
                XeroSyncRequest.requested_at <= requested_before,
                XeroSyncRequest.id != into,
            )
            .update(
                {
                    XeroSyncRequest.status: "done",
                    XeroSyncRequest.coalesced_into: into,
                    XeroSyncRequest.finished_at: now,
                    XeroSyncRequest.updated_at: now,
                },
                synchronize_session=False,
            )
        )

    # --- cross-org (the worker only; callers wrap these in unscoped()) --------------------------

    def claim_next(self, now: datetime, org_ids=None) -> XeroSyncRequest | None:
        """Lock the oldest due queued row (``SKIP LOCKED``, so two workers never take the same row) and
        mark it running. ``org_ids`` narrows it (an operator's one-org run, and tests). The caller commits."""
        cooldown = aliased(XeroSyncRequest)
        blocked = exists().where(
            cooldown.org_id == XeroSyncRequest.org_id,
            cooldown.status == "queued",
            cooldown.error_code == "rate_limited",
            cooldown.not_before > now,
        )
        query = self.db.query(XeroSyncRequest).filter(
            XeroSyncRequest.status == "queued", XeroSyncRequest.not_before <= now, ~blocked
        )
        if org_ids is not None:
            query = query.filter(XeroSyncRequest.org_id.in_(list(org_ids)))
        row = (
            query.order_by(XeroSyncRequest.not_before.asc(), XeroSyncRequest.requested_at.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
            .one_or_none()
        )
        if row is None:
            return None
        row.status = "running"
        row.started_at = now
        row.attempts = (row.attempts or 0) + 1
        row.updated_at = now
        self.db.flush()
        return row

    def stuck_running(self, older_than: datetime) -> list[XeroSyncRequest]:
        """Rows still ``running`` long after they started: their worker died mid-run."""
        return (
            self.db.query(XeroSyncRequest)
            .filter(XeroSyncRequest.status == "running", XeroSyncRequest.started_at < older_than)
            .with_for_update(skip_locked=True)
            .all()
        )
