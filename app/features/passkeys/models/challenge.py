"""WebAuthnChallenge: a challenge kept on the server, so it can be used once.

The Flask session is a signed cookie: a challenge kept only there could be replayed by sending the
old cookie again. The session holds only this row's id; ``consumed_at`` is set exactly once.
"""

import uuid

from sqlalchemy import TIMESTAMP, CheckConstraint, Column, ForeignKey, ForeignKeyConstraint, Index, LargeBinary, String
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models import user as _user  # noqa: F401  (FK target, so this module imports alone)
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now

PURPOSES = ("register", "authenticate")


class WebAuthnChallenge(TenantScoped, Base):
    __tablename__ = "webauthn_challenges"
    # Matches the migration: a removed organisation takes its passkeys with it (TenantScoped has no ondelete).
    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True)
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "user_id"],
            ["users.org_id", "users.id"],
            name="fk_webauthn_challenges_org_user",
            ondelete="CASCADE",
        ),
        CheckConstraint("purpose IN ('register', 'authenticate')", name="ck_webauthn_challenges_purpose"),
        Index("ix_webauthn_challenges_org_user", "org_id", "user_id", "purpose"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), nullable=False)
    purpose = Column(String(16), nullable=False)
    challenge = Column(LargeBinary, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=False)
    consumed_at = Column(TIMESTAMP(timezone=True), nullable=True)
