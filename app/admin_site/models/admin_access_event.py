"""Who signed in to the staff admin site, who was refused, and who signed out.

Staff belong to no organisation (they sign in with an allow-listed Google account or a passkey), so
like ``RevokedAdminSession`` this row has no org and isn't ``TenantScoped``. No customer page or
export reads it. It never holds a token, code or passkey response.
"""

import uuid

from sqlalchemy import TIMESTAMP, CheckConstraint, Column, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base


class AdminAccessEvent(Base):
    __tablename__ = "admin_access_events"
    __table_args__ = (
        CheckConstraint("event IN ('signed_in', 'refused', 'signed_out')", name="ck_admin_access_events_event"),
        Index("ix_admin_access_events_last_at", "last_at"),
        Index("uq_admin_access_events_refusal_key", "refusal_key", unique=True),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event = Column(String(16), nullable=False)
    method = Column(String(16), nullable=True)  # google | passkey; None for a sign-out
    reason = Column(String(40), nullable=True)  # why it was refused (access_log.REASONS)
    email = Column(String(255), nullable=True)  # None when nobody was identified
    ip = Column(String(45), nullable=True)
    at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    # The same refusal on the same day is one row with a count, so repeating it can't fill the table.
    last_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    attempts = Column(Integer, nullable=False, server_default="1")
    refusal_key = Column(String(64), nullable=True)
