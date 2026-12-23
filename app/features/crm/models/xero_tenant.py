"""XeroTenant — tracks a connected Xero organisation per biz-e org."""

import uuid

from sqlalchemy import TIMESTAMP, Boolean, Column, Date, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class XeroTenant(TenantScoped, Base):
    __tablename__ = "xero_tenants"
    __table_args__ = (UniqueConstraint("org_id", "xero_tenant_id", name="uq_xero_tenants_org_xero"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    xero_tenant_id = Column(String(100), nullable=False)
    xero_connection_id = Column(String(100), nullable=True)
    xero_tenant_name = Column(String(255), nullable=True)
    xero_tenant_type = Column(String(50), nullable=True)
    is_connected = Column(Boolean, nullable=False, default=True)
    connected_at = Column(TIMESTAMP(timezone=True), nullable=True)
    disconnected_at = Column(TIMESTAMP(timezone=True), nullable=True)
    last_successful_sync_at = Column(TIMESTAMP(timezone=True), nullable=True)
    # Sales in it dated earlier are held. Set only when the business moved here from another Xero
    # organisation (xero_switch.py); NULL counts them all.
    counts_from = Column(Date, nullable=True)
    # When somebody finished the steps after connecting (xero_setup.py); NULL until then.
    setup_finished_at = Column(TIMESTAMP(timezone=True), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    def __repr__(self) -> str:
        return f"<XeroTenant(id={self.id}, org_id={self.org_id}, name={self.xero_tenant_name!r})>"
