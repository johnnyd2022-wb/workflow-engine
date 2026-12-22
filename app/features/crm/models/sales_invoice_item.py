"""Invoice items: the things an org sells on its Biz-E invoices (spec sales_without_xero, decision 5).

Set up under Sales settings: an item code (unique in the org, case ignored), a description, a unit
price (GST exclusive, as invoice lines are), GST or not, and optionally the product it is, by its
``product_mappings`` row, the same link an invoice line carries, so a line picked from the item takes
stock and counts in the reports. An item already on an invoice is archived, never deleted: its lines
keep pointing at it.
"""

import uuid

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID

import app.features.crm.models.product_mapping  # noqa: F401 -- registers the "product_mappings" table
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now

CODE_MAX = 30
DESCRIPTION_MAX = 4000


class SalesInvoiceItem(TenantScoped, Base):
    __tablename__ = "sales_invoice_items"
    __table_args__ = (
        # The target of the composite FK from invoice lines: a line can't name another org's item.
        UniqueConstraint("org_id", "id", name="uq_sales_invoice_items_org_id"),
        ForeignKeyConstraint(
            ["org_id", "product_mapping_id"],
            ["product_mappings.org_id", "product_mappings.id"],
            name="fk_sales_invoice_items_org_mapping",
        ),
        CheckConstraint("unit_price >= 0", name="ck_sales_invoice_items_price"),
        CheckConstraint("length(btrim(code)) > 0", name="ck_sales_invoice_items_code"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    code = Column(String(CODE_MAX), nullable=False)
    description = Column(Text, nullable=False)
    unit_price = Column(Numeric(18, 4), nullable=False)
    gst = Column(Boolean, nullable=False, default=True, server_default="true")
    product_mapping_id = Column(UUID(as_uuid=True), nullable=True)
    archived_at = Column(TIMESTAMP(timezone=True), nullable=True)
    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


# One code per org, "wg700" and "WG700" being the same code. Archived items keep theirs, so a code
# always names one item in the org's history.
Index(
    "uq_sales_invoice_items_org_code",
    SalesInvoiceItem.org_id,
    func.lower(SalesInvoiceItem.code),
    unique=True,
)
