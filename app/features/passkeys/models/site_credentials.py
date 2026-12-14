"""Separate credentials for staff Google subjects and contract portal principals."""

import uuid

from sqlalchemy import BigInteger, Column, DateTime, ForeignKeyConstraint, LargeBinary, String
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class _Credential:
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    credential_id = Column(LargeBinary, nullable=False, unique=True)
    public_key = Column(LargeBinary, nullable=False)
    sign_count = Column(BigInteger, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    last_used_at = Column(DateTime(timezone=True))


class AdminPasskey(_Credential, Base):
    __tablename__ = "admin_passkeys"

    subject = Column(String(255), nullable=False)
    email = Column(String(255), nullable=False)


class PortalPasskey(TenantScoped, _Credential, Base):
    __tablename__ = "contract_portal_passkeys"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "customer_id", "principal_id"],
            [
                "contract_portal_principals.org_id",
                "contract_portal_principals.customer_id",
                "contract_portal_principals.id",
            ],
            ondelete="CASCADE",
        ),
    )
    customer_id = Column(UUID(as_uuid=True), nullable=False)
    principal_id = Column(UUID(as_uuid=True), nullable=False)
