"""Late removals a person left out of an excise entry, with why, who and when (WB EXCISE-LATE-NOT-IN-TOTAL)."""

import uuid

from sqlalchemy import TIMESTAMP, Column, Date, ForeignKey, ForeignKeyConstraint, Index, String
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class ExciseLeftOutRemoval(TenantScoped, Base):
    __tablename__ = "excise_left_out_removals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "licence_id"],
            ["customs_licences.org_id", "customs_licences.id"],
            name="fk_excise_left_out_org_licence",
            ondelete="RESTRICT",
        ),
        Index("ix_excise_left_out_org_licence", "org_id", "licence_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    # The licence whose entry it was left out of; None for a single-site business, as on a lodgement.
    licence_id = Column(UUID(as_uuid=True), nullable=True)
    # The start of the lodged period the removal belongs to.
    belongs_to = Column(Date, nullable=False)
    # The removal as the entry listed it (an ``adjustments`` row): what counts as already dealt with.
    removal = Column(JSONB, nullable=False)
    reason = Column(String(500), nullable=False)
    left_out_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    left_out_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    # Putting it back keeps the row, so both decisions stay on record.
    put_back_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    put_back_at = Column(TIMESTAMP(timezone=True), nullable=True)
