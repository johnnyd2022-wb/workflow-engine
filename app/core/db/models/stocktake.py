"""Stocktakes (plan 2.6): counts, differences, and how each difference was resolved."""

import uuid

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Boolean,
    Column,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class Stocktake(TenantScoped, Base):
    __tablename__ = "stocktakes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "site_id"], ["sites.org_id", "sites.id"], name="fk_stocktakes_org_site", ondelete="RESTRICT"
        ),
        Index("ix_stocktakes_org_site", "org_id", "site_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # The site it counted. NULL counted the whole business: multiple sites were off.
    site_id = Column(UUID(as_uuid=True), nullable=True)
    counted_on = Column(Date, nullable=False)
    kind = Column(String(20), nullable=False, default="scheduled", server_default="scheduled")
    status = Column(String(20), nullable=False, default="counting", server_default="counting")
    note = Column(String(500), nullable=True)
    created_by_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    completed_at = Column(TIMESTAMP(timezone=True), nullable=True)


class StocktakeLine(TenantScoped, Base):
    __tablename__ = "stocktake_lines"
    __table_args__ = (UniqueConstraint("stocktake_id", "inventory_item_id", name="uq_stocktake_lines_item"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    stocktake_id = Column(UUID(as_uuid=True), ForeignKey("stocktakes.id", ondelete="CASCADE"), nullable=False)
    inventory_item_id = Column(
        UUID(as_uuid=True), ForeignKey("inventory_items.id", ondelete="RESTRICT"), nullable=False
    )
    expected_quantity = Column(Numeric(18, 4), nullable=False)
    counted_quantity = Column(Numeric(18, 4), nullable=True)
    unit = Column(String(50), nullable=False)
    status = Column(String(20), nullable=False, default="open", server_default="open")
    investigate_until = Column(Date, nullable=True)
    # The business's last stock event (EntityEvent.seq) when this was counted: a correction after it changed what
    # was counted. NULL: not counted, or counted before this was kept.
    counted_after_seq = Column(BigInteger, nullable=True)
    # The lot's counts, in any stocktake, numbered in order. It says which is the latest, and an answer names the one
    # it is for. 0: not counted, or counted before counts were numbered.
    count_number = Column(Integer, nullable=False, default=0, server_default="0")


class StocktakeResolution(TenantScoped, Base):
    __tablename__ = "stocktake_resolutions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    line_id = Column(UUID(as_uuid=True), ForeignKey("stocktake_lines.id", ondelete="CASCADE"), nullable=False)
    reason = Column(String(40), nullable=False)
    quantity = Column(Numeric(18, 4), nullable=False)
    location_id = Column(UUID(as_uuid=True), ForeignKey("stock_locations.id"), nullable=True)
    occurred_on = Column(Date, nullable=True)
    note = Column(String(500), nullable=True)
    dutiable = Column(Boolean, nullable=False, default=False, server_default="false")
    raise_with_customs = Column(Boolean, nullable=False, default=False, server_default="false")
    # What it wrote, as "move:<stock transfer id>" or "wastage:<id>", so a reconciliation can tell
    # this correction from stock that really left. NULL: written before these were kept.
    stock_records = Column(ARRAY(Text), nullable=True)
    # Wastage recorded after the count that the person said was a separate loss. NULL: they weren't asked.
    different_wastage_ids = Column(ARRAY(UUID(as_uuid=True)), nullable=True)
    # The line was counted again after this, so its expected quantity already has this correction in it.
    before_recount = Column(Boolean, nullable=False, default=False, server_default="false")
    created_by_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
