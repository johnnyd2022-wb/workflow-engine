"""Repository for XeroTenant records."""

from datetime import datetime
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.crm.models.xero_tenant import XeroTenant


class XeroTenantRepository:
    def __init__(self, db: Session):
        self.db = db

    def upsert(
        self,
        org_id: UUID,
        xero_tenant_id: str,
        xero_tenant_name: str | None,
        xero_tenant_type: str | None,
        xero_connection_id: str | None = None,
    ) -> XeroTenant:
        tenant = (
            self.db.query(XeroTenant)
            .filter(
                XeroTenant.org_id == org_id,
                XeroTenant.xero_tenant_id == xero_tenant_id,
            )
            .first()
        )

        if tenant:
            tenant.xero_tenant_name = xero_tenant_name
            tenant.xero_tenant_type = xero_tenant_type
            tenant.xero_connection_id = xero_connection_id
            tenant.is_connected = True
            tenant.connected_at = utc_now()
            tenant.disconnected_at = None
            tenant.updated_at = utc_now()
        else:
            tenant = XeroTenant(
                org_id=org_id,
                xero_tenant_id=xero_tenant_id,
                xero_connection_id=xero_connection_id,
                xero_tenant_name=xero_tenant_name,
                xero_tenant_type=xero_tenant_type,
                is_connected=True,
                connected_at=utc_now(),
            )
            self.db.add(tenant)

        return tenant

    def for_tenant(self, org_id: UUID, tenant_id: str) -> XeroTenant | None:
        return (
            self.db.query(XeroTenant)
            .filter(XeroTenant.org_id == org_id, XeroTenant.xero_tenant_id == tenant_id)
            .one_or_none()
        )

    def get_connected(self, org_id: UUID) -> XeroTenant | None:
        return (
            self.db.query(XeroTenant)
            .filter(
                XeroTenant.org_id == org_id,
                XeroTenant.is_connected == True,  # noqa: E712
            )
            .first()
        )

    def latest(self, org_id: UUID) -> XeroTenant | None:
        """The connected Xero organisation, else the one disconnected last."""
        return (
            self.db.query(XeroTenant)
            .filter(XeroTenant.org_id == org_id)
            .order_by(XeroTenant.is_connected.desc(), XeroTenant.disconnected_at.desc().nulls_last(), XeroTenant.id)
            .first()
        )

    def mark_disconnected(self, org_id: UUID, *, keep_tenant_id: str | None = None) -> None:
        query = self.db.query(XeroTenant).filter(XeroTenant.org_id == org_id, XeroTenant.is_connected.is_(True))
        if keep_tenant_id is not None:
            query = query.filter(XeroTenant.xero_tenant_id != keep_tenant_id)
        now = utc_now()
        query.update({"is_connected": False, "disconnected_at": now, "updated_at": now})

    def update_last_sync(self, org_id: UUID, tenant_id: str, synced_at: datetime) -> None:
        self.db.query(XeroTenant).filter(
            XeroTenant.org_id == org_id,
            XeroTenant.xero_tenant_id == tenant_id,
            XeroTenant.is_connected == True,  # noqa: E712
        ).update({"last_successful_sync_at": synced_at, "updated_at": utc_now()})
