"""SaleOverlap: one sale recorded in both Xero and Biz-E, or suspected to be (SALES-NX-OVERLAP).

A pair names a Xero document and a Biz-E one: two invoices, or two credit notes. Whether the Xero document
counts is kept on the document itself (``xero_invoices.overlap``, ``xero_credit_notes.overlap``)."""

from __future__ import annotations

import uuid

from sqlalchemy import TIMESTAMP, CheckConstraint, Column, ForeignKey, Index, Numeric, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID

import app.features.crm.models.xero_credit_note  # noqa: F401 -- registers "xero_credit_notes"
import app.features.crm.models.xero_invoice  # noqa: F401 -- registers "xero_invoices"
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now

PENDING, DUPLICATE, DISTINCT, CLOSED = "pending", "duplicate", "distinct", "closed"
# On a document only, never a pair: dated before its Xero organisation's sales start counting.
EARLIER = "earlier"


def _reference(target):
    return Column(UUID(as_uuid=True), ForeignKey(target, ondelete="CASCADE"), nullable=True)


class SaleOverlap(TenantScoped, Base):
    __tablename__ = "crm_sale_overlaps"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'duplicate', 'distinct', 'closed')", name="ck_crm_sale_overlaps_status"),
        CheckConstraint(
            "(xero_invoice_id IS NOT NULL AND bize_invoice_id IS NOT NULL"
            " AND xero_credit_note_id IS NULL AND bize_credit_note_id IS NULL)"
            " OR (xero_invoice_id IS NULL AND bize_invoice_id IS NULL"
            " AND xero_credit_note_id IS NOT NULL AND bize_credit_note_id IS NOT NULL)",
            name="ck_crm_sale_overlaps_pair",
        ),
        Index("ix_crm_sale_overlaps_org_status", "org_id", "status"),
        # A document is the same sale as one other at most.
        *(
            Index(
                f"uq_crm_sale_overlaps_{column}",
                "org_id",
                column,
                unique=True,
                postgresql_where=text("status IN ('pending', 'duplicate')"),
            )
            for column in ("xero_invoice_id", "bize_invoice_id", "xero_credit_note_id", "bize_credit_note_id")
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    xero_invoice_id = _reference("xero_invoices.id")
    bize_invoice_id = _reference("xero_invoices.id")
    xero_credit_note_id = _reference("xero_credit_notes.id")
    bize_credit_note_id = _reference("xero_credit_notes.id")
    # pending: suspected, nobody has decided. duplicate / distinct: a person decided. closed: no longer alike,
    # or one of the two was voided.
    status = Column(String(10), nullable=False, default=PENDING)
    evidence = Column(JSONB, nullable=False, default=dict)
    # The two totals when somebody said they were one sale. When either changes, the pair waits for a decision
    # again. Set on a pending pair, they mean it was decided once.
    same_xero_total = Column(Numeric(18, 4), nullable=True)
    same_bize_total = Column(Numeric(18, 4), nullable=True)
    found_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    decided_at = Column(TIMESTAMP(timezone=True), nullable=True)
    decided_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
