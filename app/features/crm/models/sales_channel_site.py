"""Which site a sales channel ships from (plan 7.1f). A channel is one option of a Xero tracking category."""

import uuid

from sqlalchemy import TIMESTAMP, Column, ForeignKeyConstraint, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

import app.core.db.models.site  # noqa: F401 -- registers "sites"
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class SalesChannelSite(TenantScoped, Base):
    __tablename__ = "crm_sales_channel_sites"
    __table_args__ = (
        UniqueConstraint("org_id", "tracking_option_id", name="uq_sales_channel_site_option"),
        ForeignKeyConstraint(
            ["org_id", "site_id"], ["sites.org_id", "sites.id"], name="fk_sales_channel_site", ondelete="CASCADE"
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Xero's id for the option: it survives a rename. The names are only what to show.
    tracking_option_id = Column(String(64), nullable=False)
    category_name = Column(String(255), nullable=False)
    option_name = Column(String(255), nullable=False)
    site_id = Column(UUID(as_uuid=True), nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
