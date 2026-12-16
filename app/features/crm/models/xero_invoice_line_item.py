"""XeroInvoiceLineItem — a single line on a Xero invoice."""

import uuid

from sqlalchemy import (
    TIMESTAMP,
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

import app.features.crm.models.product_mapping  # noqa: F401 -- registers the "product_mappings" table
import app.features.crm.models.xero_invoice  # noqa: F401 -- registers the "xero_invoices" table this model points at
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class XeroInvoiceLineItem(TenantScoped, Base):
    __tablename__ = "xero_invoice_line_items"
    __table_args__ = (
        CheckConstraint("units_per_line >= 1", name="ck_xero_invoice_line_items_units_per_line_positive"),
        # A line can only name its own org's product (spec sales_without_xero, AC9).
        ForeignKeyConstraint(
            ["org_id", "product_mapping_id"],
            ["product_mappings.org_id", "product_mappings.id"],
            name="fk_xero_invoice_line_org_mapping",
        ),
        Index(
            "ix_xero_invoice_line_items_product_mapping_id",
            "product_mapping_id",
            postgresql_where=text("product_mapping_id IS NOT NULL"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    invoice_id = Column(
        UUID(as_uuid=True), ForeignKey("xero_invoices.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Biz-E lines: 'bize:<id>', so their FIFO line key is stable when lines are reordered.
    xero_line_item_id = Column(String(100), nullable=True)
    # The product a Biz-E line sells, picked by the user; matching uses it before any text rule.
    product_mapping_id = Column(UUID(as_uuid=True), nullable=True)
    # Biz-E lines only: stock units in one sold unit (a case of 3 is 3), fixed when the invoice is
    # approved, and again only when an edit matches the line's sale again. A credit of this line
    # inherits it, so editing the mapping's pack size never changes what a credit of an existing
    # sale brings back (!852 review). None on a draft, an unmapped line, or a Xero line.
    units_per_line = Column(Integer, nullable=True)
    description = Column(Text, nullable=True)
    item_code = Column(String(100), nullable=True)
    quantity = Column(Numeric(18, 4), nullable=True)
    unit_amount = Column(Numeric(18, 4), nullable=True)
    line_amount = Column(Numeric(18, 4), nullable=True)
    account_code = Column(String(50), nullable=True)
    tax_type = Column(String(50), nullable=True)
    tax_amount = Column(Numeric(18, 4), nullable=True)
    discount_rate = Column(Numeric(5, 2), nullable=True)
    tracking = Column(JSONB, nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)

    def __repr__(self) -> str:
        return f"<XeroInvoiceLineItem(id={self.id}, invoice_id={self.invoice_id}, desc={self.description!r:.40})>"
