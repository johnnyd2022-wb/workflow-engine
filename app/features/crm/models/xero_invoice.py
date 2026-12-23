"""XeroInvoice — a sales invoice: synced in from Xero, or issued in Biz-E (spec sales_without_xero)."""

import uuid

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class XeroInvoice(TenantScoped, Base):
    __tablename__ = "xero_invoices"
    __table_args__ = (
        UniqueConstraint("org_id", "xero_invoice_id", name="uq_xero_invoices_org_xero"),
        Index("ix_xero_invoices_contact_id", "contact_id"),
        Index("ix_xero_invoices_org_status", "org_id", "status"),
        Index("ix_xero_invoices_org_date", "org_id", "date"),
        CheckConstraint("source IN ('xero', 'bize')", name="ck_xero_invoices_source"),
        CheckConstraint(
            "overlap IS NULL OR (source = 'xero' AND overlap IN ('pending', 'duplicate', 'earlier'))",
            name="ck_xero_invoices_overlap",
        ),
        # Only an invoice issued in Biz-E may have no Xero connection.
        CheckConstraint("source = 'bize' OR xero_tenant_id IS NOT NULL", name="ck_xero_invoices_tenant_unless_bize"),
        # Biz-E numbers are unique per org (AC6); Xero's own numbers are Xero's business.
        Index(
            "uq_xero_invoices_org_bize_number",
            "org_id",
            "invoice_number",
            unique=True,
            postgresql_where=text("source = 'bize' AND invoice_number IS NOT NULL"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # The internal sale key every allocation, return and trace joins on. A Biz-E invoice's is
    # 'bize:<id>', set at creation and never changed.
    xero_invoice_id = Column(String(100), nullable=False)
    xero_tenant_id = Column(String(100), nullable=True)
    # "xero": synced in from Xero; the Xero sync reads and writes only these. "bize": issued in Biz-E,
    # never sent to Xero and never touched by a sync (founder decision 1, 2026-12-16).
    source = Column(String(10), nullable=False, default="xero", server_default="xero")
    # Set while this Xero invoice is held out of sales, balances and stock because Biz-E has the same one:
    # "pending" until somebody decides, "duplicate" once they confirm it. "earlier": dated before
    # its Xero organisation's sales start counting. NULL counts (sale_overlaps.py).
    overlap = Column(String(10), nullable=True)
    authorised_at = Column(TIMESTAMP(timezone=True), nullable=True)
    authorised_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    voided_at = Column(TIMESTAMP(timezone=True), nullable=True)
    # The issuer's GST registration and number as they were when the invoice was approved, so a
    # reprint says what the issued invoice said. NULL until approved (and on Xero invoices).
    issuer_gst_registered = Column(Boolean, nullable=True)
    issuer_gst_number = Column(String(20), nullable=True)
    # Marked paid by hand (founder decision 4); the invoice is read-only after.
    paid_marked_at = Column(TIMESTAMP(timezone=True), nullable=True)
    paid_marked_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # FK to our xero_contacts table (nullable — contact may not be synced yet)
    contact_id = Column(UUID(as_uuid=True), ForeignKey("xero_contacts.id", ondelete="SET NULL"), nullable=True)
    xero_contact_id = Column(String(100), nullable=True)
    invoice_number = Column(String(100), nullable=True)
    reference = Column(String(255), nullable=True)
    invoice_type = Column(String(20), nullable=True)  # ACCREC | ACCPAY
    status = Column(String(50), nullable=True)  # DRAFT | AUTHORISED | PAID | VOIDED | DELETED
    sub_total = Column(Numeric(18, 4), nullable=True)
    total_tax = Column(Numeric(18, 4), nullable=True)
    total = Column(Numeric(18, 4), nullable=True)
    amount_due = Column(Numeric(18, 4), nullable=True)
    amount_paid = Column(Numeric(18, 4), nullable=True)
    currency_code = Column(String(3), nullable=True, default="NZD")
    date = Column(Date, nullable=True)
    due_date = Column(Date, nullable=True)
    fully_paid_on_date = Column(Date, nullable=True)
    xero_updated_at = Column(TIMESTAMP(timezone=True), nullable=True)
    last_synced_at = Column(TIMESTAMP(timezone=True), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    def __repr__(self) -> str:
        return f"<XeroInvoice(id={self.id}, number={self.invoice_number!r}, status={self.status!r})>"
