"""XeroSyncRequest: one queued (or finished) ask for a Xero sync of one org."""

import uuid

from sqlalchemy import TIMESTAMP, CheckConstraint, Column, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now

# Register the foreign-key target, so this module imports alone (tests/test_model_modules_import_alone.py).
from app.features.crm.models import xero_sync_job as _xero_sync_job  # noqa: F401

KINDS = ("incremental", "full", "historical_purchases")
STATUSES = ("queued", "running", "done", "failed")


class XeroSyncRequest(TenantScoped, Base):
    __tablename__ = "xero_sync_requests"
    __table_args__ = (
        CheckConstraint("kind IN ('incremental', 'full', 'historical_purchases')", name="ck_xero_sync_requests_kind"),
        CheckConstraint("status IN ('queued', 'running', 'done', 'failed')", name="ck_xero_sync_requests_status"),
        Index(
            "uq_xero_sync_requests_queued",
            "org_id",
            "kind",
            "coalesce_key",
            unique=True,
            postgresql_where=text("status = 'queued'"),
        ),
        Index("ix_xero_sync_requests_claim", "not_before", postgresql_where=text("status = 'queued'")),
        Index("ix_xero_sync_requests_org_requested", "org_id", text("requested_at DESC")),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind = Column(String(32), nullable=False)
    # Empty for incremental/full; "<from>:<to>" for a historical purchases run, so only identical ranges coalesce.
    coalesce_key = Column(String(64), nullable=False, default="", server_default="")
    triggered_by = Column(String(50), nullable=False)
    requested_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    requested_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    status = Column(String(16), nullable=False, default="queued")
    not_before = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    attempts = Column(Integer, nullable=False, default=0)
    started_at = Column(TIMESTAMP(timezone=True), nullable=True)
    finished_at = Column(TIMESTAMP(timezone=True), nullable=True)
    sync_job_id = Column(UUID(as_uuid=True), ForeignKey("xero_sync_jobs.id", ondelete="SET NULL"), nullable=True)
    coalesced_into = Column(UUID(as_uuid=True), nullable=True)
    worker_id = Column(String(64), nullable=True)
    params = Column(JSONB, nullable=False, default=dict)
    result = Column(JSONB, nullable=True)
    error_code = Column(String(40), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    def __repr__(self) -> str:
        return f"<XeroSyncRequest(id={self.id}, kind={self.kind!r}, status={self.status!r})>"
