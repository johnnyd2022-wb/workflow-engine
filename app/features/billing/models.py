"""What a customer organisation pays Biz-E, and where its invoices are.

Staff write everything but the billing contact, which the customer's administrators keep up to date.
"""

from sqlalchemy import (
    TIMESTAMP,
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID

import app.features.crm.models.xero_contact  # noqa: F401 -- registers "xero_contacts" (issuer_contact_id)
import app.features.crm.models.xero_invoice  # noqa: F401 -- registers "xero_invoices" (invoice_id)
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now

PERIODS = ("month", "year")


class OrgBilling(TenantScoped, Base):
    __tablename__ = "org_billing"
    __table_args__ = (
        CheckConstraint("period IN ('month', 'year')", name="ck_org_billing_period"),
        CheckConstraint("price IS NULL OR price >= 0", name="ck_org_billing_price"),
        CheckConstraint("billing_day IS NULL OR billing_day BETWEEN 1 AND 31", name="ck_org_billing_day"),
        # Invoices are only made from a plan with a price.
        CheckConstraint(
            "next_invoice_on IS NULL OR (plan_name IS NOT NULL AND price > 0 AND billing_day IS NOT NULL)",
            name="ck_org_billing_next_needs_plan",
        ),
        # One customer per contact: a second would see the first one's invoices.
        UniqueConstraint("issuer_contact_id", name="uq_org_billing_issuer_contact"),
    )

    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), primary_key=True)
    # The plan and price as agreed with this customer: a later change to the price list doesn't change them.
    plan_name = Column(String(100), nullable=True)
    price = Column(Numeric(12, 2), nullable=True)  # NZD, before GST, for each period
    period = Column(String(10), nullable=False, default="month", server_default="month")
    # The next period's first day and the day its invoice is issued. Empty: nothing is invoiced.
    next_invoice_on = Column(Date, nullable=True)
    # The day of the month billing started on, so the 31st comes back after a shorter month.
    billing_day = Column(Integer, nullable=True)
    contact_name = Column(String(255), nullable=True)
    contact_email = Column(String(255), nullable=True)
    # This customer as a contact in Biz-E's own organisation (config [billing] issuer_org_id), made with its first
    # invoice. A deliberate reference to another organisation's row; service.py checks whose it is on every read.
    issuer_contact_id = Column(UUID(as_uuid=True), ForeignKey("xero_contacts.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class OrgBillingInvoice(TenantScoped, Base):
    """The invoice made for one period. The key is what stops a period being invoiced twice."""

    __tablename__ = "org_billing_invoices"

    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), primary_key=True)
    period_start = Column(Date, primary_key=True)
    period_end = Column(Date, nullable=False)
    invoice_id = Column(UUID(as_uuid=True), ForeignKey("xero_invoices.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
