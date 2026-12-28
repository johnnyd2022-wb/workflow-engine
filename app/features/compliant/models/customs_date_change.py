"""Every correction to a Customs licence's or area's dates: who, when, why, and both sets of dates
(WB CCA-LICENCE-FIX-DATES). ``excise.Places`` also reads it to know what a licence covered when an entry was lodged."""

import uuid

from sqlalchemy import TIMESTAMP, Column, Date, ForeignKey, ForeignKeyConstraint, Index, String
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class CustomsDateChange(TenantScoped, Base):
    __tablename__ = "customs_date_changes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "licence_id"],
            ["customs_licences.org_id", "customs_licences.id"],
            name="fk_customs_date_change_licence",
            ondelete="RESTRICT",
        ),
        Index("ix_customs_date_changes_org_licence", "org_id", "licence_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    licence_id = Column(UUID(as_uuid=True), nullable=False)
    # The area whose dates changed; None when it was the licence itself.
    coverage_id = Column(UUID(as_uuid=True), ForeignKey("customs_coverage.id", ondelete="RESTRICT"), nullable=True)
    old_from = Column(Date, nullable=False)
    old_until = Column(Date, nullable=True)
    new_from = Column(Date, nullable=False)
    new_until = Column(Date, nullable=True)
    reason = Column(String(500), nullable=False)
    changed_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    changed_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
