"""Accounts-receivable credit notes: synced in from Xero, or issued in biz-e (spec sales_without_xero,
SALES-NX-CREDITS)."""

import uuid

from sqlalchemy import (
    TIMESTAMP,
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
from sqlalchemy.dialects.postgresql import JSONB, UUID

import app.core.db.models.user  # noqa: F401 -- registers the actor FK target
import app.features.crm.models.xero_contact  # noqa: F401 -- registers the customer FK target
import app.features.crm.models.xero_invoice  # noqa: F401 -- registers the credited invoice FK target
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class XeroCreditNote(TenantScoped, Base):
    __tablename__ = "xero_credit_notes"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_xero_credit_notes_org_id"),
        UniqueConstraint("org_id", "xero_credit_note_id", name="uq_xero_credit_notes_org_xero"),
        CheckConstraint("source IN ('xero', 'bize')", name="ck_xero_credit_notes_source"),
        CheckConstraint(
            "overlap IS NULL OR (source = 'xero' AND overlap IN ('pending', 'duplicate', 'earlier'))",
            name="ck_xero_credit_notes_overlap",
        ),
        # Only a credit note issued in biz-e may have no Xero connection.
        CheckConstraint(
            "source = 'bize' OR xero_tenant_id IS NOT NULL", name="ck_xero_credit_notes_tenant_unless_bize"
        ),
        # biz-e numbers are unique per org (F2); Xero's own numbers are Xero's business.
        Index(
            "uq_xero_credit_notes_org_bize_number",
            "org_id",
            "number",
            unique=True,
            postgresql_where=text("source = 'bize' AND number IS NOT NULL"),
        ),
        Index("ix_xero_credit_notes_invoice_id", "invoice_id", postgresql_where=text("invoice_id IS NOT NULL")),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    xero_credit_note_id = Column(String(100), nullable=False)
    xero_tenant_id = Column(String(100), nullable=True)
    # "xero": synced in from Xero; the Xero sync reads and writes only these. "bize": issued in biz-e,
    # never sent to Xero and never touched by a sync (founder decision 1, 2026-12-16). A biz-e note's
    # ``xero_credit_note_id`` is its permanent key 'bize:<id>'.
    source = Column(String(10), nullable=False, default="xero", server_default="xero")
    # A biz-e note's customer and the biz-e invoice it credits (a Xero note has neither: its customer is
    # ``xero_contact_id`` and its invoices ``allocated_invoice_ids``). ``allocated_invoice_ids`` of a
    # biz-e note holds that invoice's sale key, so customer returns find the sale line as for Xero's.
    contact_id = Column(UUID(as_uuid=True), ForeignKey("xero_contacts.id", ondelete="SET NULL"), nullable=True)
    invoice_id = Column(UUID(as_uuid=True), ForeignKey("xero_invoices.id"), nullable=True)
    reference = Column(String(255), nullable=True)
    # Set while this Xero credit note is held out of sales, balances and stock because biz-e has the same one:
    # "pending" until somebody decides, "duplicate" once they confirm it. "earlier": dated before
    # its Xero organisation's sales start counting. NULL counts (sale_overlaps.py).
    overlap = Column(String(10), nullable=True)
    authorised_at = Column(TIMESTAMP(timezone=True), nullable=True)
    authorised_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    voided_at = Column(TIMESTAMP(timezone=True), nullable=True)
    number = Column(String(100), nullable=True)
    # Display only. The customer is ``xero_contact_id`` (Xero's ContactID), never this name.
    contact = Column(String(255), nullable=True)
    xero_contact_id = Column(String(100), nullable=True)
    date = Column(Date, nullable=True)
    status = Column(String(50), nullable=False)
    total = Column(Numeric(18, 4), nullable=False, default=0)
    currency = Column(String(3), nullable=False, default="NZD")
    allocated_invoice_ids = Column(JSONB, nullable=False, default=list)
    raw_fields = Column(JSONB, nullable=False, default=dict)
    xero_updated_at = Column(TIMESTAMP(timezone=True), nullable=True)
    last_synced_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
