"""WebAuthnLoginChallenge: the challenge for a passwordless sign-in, kept on the server so it can be used once.

Nobody is known when it is issued (the person hasn't picked a passkey yet), so unlike ``WebAuthnChallenge`` it has
no org and no user, and isn't ``TenantScoped``. It holds no personal data: 32 random bytes and three times. The
session keeps only the row id.
"""

import uuid

from sqlalchemy import TIMESTAMP, Column, Index, LargeBinary
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.utils.time import utc_now


class WebAuthnLoginChallenge(Base):
    __tablename__ = "webauthn_login_challenges"
    __table_args__ = (Index("ix_webauthn_login_challenges_expires_at", "expires_at"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    challenge = Column(LargeBinary, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=False)
    consumed_at = Column(TIMESTAMP(timezone=True), nullable=True)
