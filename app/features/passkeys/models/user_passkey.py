"""UserPasskey: one WebAuthn credential a person uses as their second factor. Many per user."""

import uuid

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.db.models import user as _user  # noqa: F401  (FK target, so this module imports alone)
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now

DEVICE_TYPES = ("single_device", "multi_device")
NAME_MAX_LENGTH = 64


class UserPasskey(TenantScoped, Base):
    __tablename__ = "user_passkeys"
    # Matches the migration: a removed organisation takes its passkeys with it (TenantScoped has no ondelete).
    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True)
    __table_args__ = (
        # The user must be in the same org as the row: a passkey can never point across tenants.
        ForeignKeyConstraint(
            ["org_id", "user_id"],
            ["users.org_id", "users.id"],
            name="fk_user_passkeys_org_user",
            ondelete="CASCADE",
        ),
        CheckConstraint("device_type IN ('single_device', 'multi_device')", name="ck_user_passkeys_device_type"),
        CheckConstraint("sign_count >= 0", name="ck_user_passkeys_sign_count"),
        CheckConstraint("char_length(name) BETWEEN 1 AND 64", name="ck_user_passkeys_name"),
        UniqueConstraint("credential_id", name="uq_user_passkeys_credential_id"),
        Index("ix_user_passkeys_org_user", "org_id", "user_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), nullable=False)
    # Unique across every account and org: a credential belongs to one account, ever.
    credential_id = Column(LargeBinary, nullable=False)
    public_key = Column(LargeBinary, nullable=False)
    sign_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    transports = Column(JSONB, nullable=False, default=list, server_default="[]")
    aaguid = Column(String(36), nullable=True)
    name = Column(String(NAME_MAX_LENGTH), nullable=False)
    device_type = Column(String(16), nullable=False)
    backup_eligible = Column(Boolean, nullable=False, default=False, server_default="false")
    backed_up = Column(Boolean, nullable=False, default=False, server_default="false")
    # Discoverable ("resident"): usable for passwordless sign-in. From the browser's unsigned credProps.rk, so a
    # label only, never an access decision; null = not reported. A passwordless sign-in proves it true.
    discoverable = Column(Boolean, nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    last_used_at = Column(TIMESTAMP(timezone=True), nullable=True)

    def __repr__(self):
        return f"<UserPasskey(id={self.id}, user_id={self.user_id})>"
