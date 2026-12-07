"""Server-side lifecycle of a sign-in waiting for its second factor."""

from uuid import uuid4

from sqlalchemy import TIMESTAMP, Column, ForeignKey, ForeignKeyConstraint, Index, Integer
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped


class PendingTwoFactorLogin(TenantScoped, Base):
    __tablename__ = "pending_two_factor_logins"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "user_id"],
            ["users.org_id", "users.id"],
            name="fk_pending_two_factor_logins_org_user",
            ondelete="CASCADE",
        ),
        Index("ix_pending_two_factor_logins_org_expiry", "org_id", "expires_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(UUID(as_uuid=True), nullable=False)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=False)
    failures = Column(Integer, nullable=False, default=0, server_default="0")
