"""A staff admin-site session that has been signed out and must not be accepted again.

Staff are not users of any organisation (they sign in to the admin site with an allow-listed Google
account), so unlike ``RevokedSession`` this row has no org and no user, and isn't ``TenantScoped``.
It holds only the session's random id and two times.
"""

from sqlalchemy import TIMESTAMP, Column, Index, func
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base


class RevokedAdminSession(Base):
    __tablename__ = "revoked_admin_sessions"
    __table_args__ = (Index("ix_revoked_admin_sessions_expires_at", "expires_at"),)

    # The session's own id (the ``sid`` in the ``bize_admin_session`` cookie): random, never shown.
    id = Column(UUID(as_uuid=True), primary_key=True)
    revoked_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    # After this the admin session has expired anyway (SESSION_HOURS), so the row is spent.
    expires_at = Column(TIMESTAMP(timezone=True), nullable=False)
