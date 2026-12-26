"""The closure record: the one row about a closed organisation that outlives its erase.

Deliberately not tenant-scoped and with no foreign keys: the organisation and its users are deleted at
erase, and this row stays as the evidence that it happened. It holds ids, times, a status, who acted
(a user id, ``scheduled``, or a staff email) and per-table row counts: never names or business data.
"""

import uuid

from sqlalchemy import CheckConstraint, Column, DateTime, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now

CLOSURE_STATUSES = ("closing", "reopened", "cancelled", "erased")


class OrgClosure(TenantScoped, Base):
    __tablename__ = "org_closures"
    __table_args__ = (
        CheckConstraint("status IN ('closing', 'reopened', 'cancelled', 'erased')", name="ck_org_closures_status"),
        # At most one open closure per organisation.
        Index("uq_org_closures_open", "org_id", unique=True, postgresql_where=text("status = 'closing'")),
        Index("ix_org_closures_due", "status", "grace_until"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id = Column(UUID(as_uuid=True), nullable=False, index=True)  # no FK: outlives the organisation
    status = Column(String(16), nullable=False, default="closing")
    closed_by_user_id = Column(UUID(as_uuid=True), nullable=False)
    closed_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    grace_until = Column(DateTime(timezone=True), nullable=False)
    reopened_at = Column(DateTime(timezone=True), nullable=True)
    reopened_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(String(255), nullable=True)  # staff email
    erased_at = Column(DateTime(timezone=True), nullable=True)
    uploads_removed_at = Column(DateTime(timezone=True), nullable=True)
    # "scheduled", or the staff email that asked for it early (set then, while erased_at is still empty).
    erased_by = Column(String(255), nullable=True)
    row_counts = Column(JSONB, nullable=True)  # {table name: rows deleted}
