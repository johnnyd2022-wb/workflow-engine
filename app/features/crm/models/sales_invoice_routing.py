"""Where an org's new invoices are issued: Xero or Biz-E (founder decision 9, SALES-NX-ROUTING).

One row per org, written only when someone with ``sales.manage`` chooses. No row (or a NULL choice)
means the default: Xero while Xero is connected, Biz-E otherwise. ``services/invoice_routing.py``
resolves it. Existing invoices never read this table. It is a table of its own, not a column on
``sales_invoice_settings``: making a choice must not make the invoice identity look "configured".
"""

import uuid

from sqlalchemy import TIMESTAMP, CheckConstraint, Column, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class SalesInvoiceRouting(TenantScoped, Base):
    __tablename__ = "sales_invoice_routing"
    __table_args__ = (
        UniqueConstraint("org_id", name="uq_sales_invoice_routing_org"),
        CheckConstraint(
            "issue_invoices_in IS NULL OR issue_invoices_in IN ('xero', 'bize', 'ask')",
            name="ck_sales_invoice_routing_issue_in",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # NULL: the default (Xero when connected, Biz-E when not).
    issue_invoices_in = Column(String(10), nullable=True)
    # The Xero organisation someone answered "make Xero the default?" for; another one asks again.
    connect_prompt_answered_for = Column(String(100), nullable=True)
    updated_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
