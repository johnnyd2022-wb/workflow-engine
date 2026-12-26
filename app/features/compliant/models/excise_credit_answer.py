"""What a person said about one possible duty credit: claimed back from Customs, or not (WB EXCISE-RETURNED-DUTY-PAID)."""

import uuid

from sqlalchemy import TIMESTAMP, Boolean, Column, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class ExciseCreditAnswer(TenantScoped, Base):
    """Answers are only added, never changed: the newest for a credit is the one that counts."""

    __tablename__ = "excise_credit_answers"
    __table_args__ = (Index("ix_excise_credit_answers_org_record", "org_id", "record"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    # The credit it is about: a customer return, a move back into the licensed area, or part of a sale since cut.
    record = Column(String(255), nullable=False)
    # True: Customs gave the duty back, so the bottles owe it again. False: it stays paid.
    claimed = Column(Boolean, nullable=False)
    answered_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    answered_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
