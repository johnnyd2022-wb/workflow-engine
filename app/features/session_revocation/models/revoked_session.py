"""A signed-in session that has been ended and must not be accepted again."""

from sqlalchemy import TIMESTAMP, Column, ForeignKeyConstraint, Index, func
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped


class RevokedSession(TenantScoped, Base):
    __tablename__ = "revoked_sessions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "user_id"],
            ["users.org_id", "users.id"],
            name="fk_revoked_sessions_org_user",
            ondelete="CASCADE",
        ),
        Index("ix_revoked_sessions_org_expiry", "org_id", "expires_at"),
    )

    # The session's own id (the ``sid`` in the cookie): random, never shown to anyone.
    id = Column(UUID(as_uuid=True), primary_key=True)
    user_id = Column(UUID(as_uuid=True), nullable=False)
    revoked_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    # After this the cookie itself has expired (PERMANENT_SESSION_LIFETIME), so the row is spent.
    expires_at = Column(TIMESTAMP(timezone=True), nullable=False)
