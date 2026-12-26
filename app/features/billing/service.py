"""Read a customer's plan and invoices; let staff set them (BILLING-INVOICES; brief: ``wb doc BILLING-INVOICES``).

biz-e bills its customers with its own product: their invoices are ordinary biz-e invoices in biz-e's own
organisation (``[billing] issuer_org_id``), made by ``issue.py`` from each customer's plan. A customer sees the
invoices of the one contact that stands for it there. This is the only place that reads another
organisation's invoices, so every read goes through ``_linked_invoices``: the issuer comes from configuration
and the contact from a column no request can set.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.security.tenant_scope import tenant_scope, unscoped
from app.features.billing.models import PERIODS, OrgBilling, OrgBillingInvoice
from app.observability import get_logger
from app.utils.config_loader import config

logger = get_logger(__name__)

_NZ = ZoneInfo("Pacific/Auckland")
# A draft isn't a bill yet, and a voided invoice no longer is one.
SHOWN = ("AUTHORISED", "PAID")


class BillingError(ValueError):
    """The change can't be made; the message is safe to show staff."""


@dataclass(frozen=True)
class Invoice:
    id: UUID
    number: str
    issued_on: date | None
    due_on: date | None
    total: Decimal
    amount_due: Decimal
    currency: str
    status: str  # overdue | due | paid | credited


def issuer_org_id() -> UUID | None:
    """biz-e's own organisation, or None until it is configured (then nobody has invoices to show)."""
    raw = (config.get("billing", "issuer_org_id", "") or "").strip()
    if not raw:
        return None
    try:
        return UUID(raw)
    except ValueError:
        logger.error("billing_issuer_org_id_invalid")
        return None


def nz_today() -> date:
    return datetime.now(_NZ).date()


def get_billing(db: Session, org_id: UUID) -> OrgBilling | None:
    with tenant_scope(org_id):
        return db.query(OrgBilling).filter(OrgBilling.org_id == org_id).one_or_none()


def _linked_invoices(db: Session, org_id: UUID):
    """(issuer, query for the invoices ``org_id`` may see), or None. Use the query inside the issuer's scope."""
    from app.features.crm.models.xero_contact import XeroContact
    from app.features.crm.models.xero_invoice import XeroInvoice

    issuer, row = issuer_org_id(), get_billing(db, org_id)
    if issuer is None or row is None or row.issuer_contact_id is None:
        return None
    return issuer, (
        db.query(XeroInvoice)
        # Joined, so a link left over from another issuer matches nothing.
        .join(XeroContact, (XeroContact.id == XeroInvoice.contact_id) & (XeroContact.org_id == XeroInvoice.org_id))
        .filter(
            XeroInvoice.org_id == issuer,
            XeroInvoice.contact_id == row.issuer_contact_id,
            XeroInvoice.source == "bize",
            XeroInvoice.status.in_(SHOWN),
        )
    )


def _status(invoice, today: date) -> str:
    due = Decimal(invoice.amount_due or 0)
    if due.is_finite() and due > 0:
        return "overdue" if invoice.due_date is not None and invoice.due_date < today else "due"
    # Nothing left to pay and nothing was paid: a credit note settled it.
    if Decimal(invoice.total or 0) > 0 and invoice.amount_paid is not None and Decimal(invoice.amount_paid) == 0:
        return "credited"
    return "paid"


def list_invoices(db: Session, org_id: UUID, *, today: date | None = None) -> list[Invoice]:
    """Overdue first (oldest due date first: the most urgent), then the rest newest first."""
    linked = _linked_invoices(db, org_id)
    if linked is None:
        return []
    issuer, query = linked
    today = today or nz_today()
    with tenant_scope(issuer):
        invoices = [
            Invoice(
                id=row.id,
                number=row.invoice_number or "Invoice",
                issued_on=row.date,
                due_on=row.due_date,
                total=Decimal(row.total or 0),
                amount_due=Decimal(row.amount_due or 0),
                currency=(row.currency_code or "NZD").upper(),
                status=_status(row, today),
            )
            for row in query.all()
        ]
    overdue = sorted((i for i in invoices if i.status == "overdue"), key=lambda i: (i.due_on, i.number))
    rest = sorted(
        (i for i in invoices if i.status != "overdue"),
        key=lambda i: (i.issued_on or date.min, i.number),
        reverse=True,
    )
    return overdue + rest


def how_to_pay(db: Session, org_id: UUID) -> str | None:
    """The payment instructions biz-e prints on its own invoices. Only for a linked customer."""
    from app.features.crm.models.sales_invoice import SalesInvoiceSettings

    linked = _linked_invoices(db, org_id)
    if linked is None:
        return None
    issuer = linked[0]
    with tenant_scope(issuer):
        text = (
            db.query(SalesInvoiceSettings.payment_instructions).filter(SalesInvoiceSettings.org_id == issuer).scalar()
        )
    return (text or "").strip() or None


def invoice_pdf(db: Session, org_id: UUID, invoice_id: UUID) -> tuple[bytes, str] | None:
    """The PDF and its filename, or None when it isn't one of this customer's invoices."""
    from app.features.crm.models.xero_invoice import XeroInvoice
    from app.features.crm.services.bize_invoices import BizeInvoiceService
    from app.features.crm.services.invoice_document import build_invoice_document
    from app.features.crm.services.invoice_pdf import render_invoice_pdf

    linked = _linked_invoices(db, org_id)
    if linked is None:
        return None
    issuer, query = linked
    with tenant_scope(issuer):
        if query.filter(XeroInvoice.id == invoice_id).one_or_none() is None:
            return None
        document = build_invoice_document(db, issuer, invoice_id)
        settings = BizeInvoiceService(db).settings(issuer)
        logo = settings.logo if settings is not None and document.has_logo else None
        return render_invoice_pdf(document, logo), document.filename


def set_contact(db: Session, org_id: UUID, *, name: str | None, email: str | None) -> OrgBilling:
    row = locked_billing(db, org_id)
    row.contact_name, row.contact_email = name or None, (email or "").lower() or None
    db.commit()
    return row


# --- staff -----------------------------------------------------------------------------------------


def set_plan(
    db: Session,
    org_id: UUID,
    *,
    plan_name: str | None,
    price: Decimal | None,
    period: str,
    next_invoice_on: date | None,
    today: date | None = None,
) -> OrgBilling:
    """Put a customer on a plan. ``next_invoice_on`` starts automatic invoices; leaving it empty stops them."""
    if period not in PERIODS:
        raise BillingError("Choose monthly or yearly.")
    if price is not None and not (0 <= price < 1_000_000 and price == round(price, 2)):
        raise BillingError("Enter a price in dollars and cents.")
    row = locked_billing(db, org_id)
    if next_invoice_on is not None:
        if not plan_name or not price:
            raise BillingError("Choose a plan and a price before setting the next invoice date.")
        if next_invoice_on != row.next_invoice_on:
            if next_invoice_on < (today or nz_today()):
                raise BillingError("The next invoice date can't be in the past.")
            row.billing_day = next_invoice_on.day
            already = (
                db.query(OrgBillingInvoice.period_end)
                .filter(OrgBillingInvoice.org_id == org_id, OrgBillingInvoice.period_end >= next_invoice_on)
                .order_by(OrgBillingInvoice.period_end.desc())
                .first()
            )
            if already is not None:
                raise BillingError(f"They are already invoiced up to {already[0]:%-d %B %Y}. Choose a later date.")
    row.plan_name, row.price, row.period, row.next_invoice_on = plan_name or None, price, period, next_invoice_on
    db.commit()
    return row


def resume_after_suspension(db: Session, org_id: UUID) -> None:
    """Restart overdue plans on the NZ reactivation day, in the status change transaction."""
    with unscoped():
        row = (
            db.query(OrgBilling).filter(OrgBilling.org_id == org_id).populate_existing().with_for_update().one_or_none()
        )
    today = nz_today()
    if row and row.next_invoice_on and row.next_invoice_on < today:
        row.next_invoice_on = today
        row.billing_day = today.day


def locked_billing(db: Session, org_id: UUID) -> OrgBilling:
    """The customer's row, made if missing and held until the caller's transaction ends."""
    from sqlalchemy.dialects.postgresql import insert

    with unscoped():  # by primary key; the caller has established whose row this is
        db.execute(insert(OrgBilling).values(org_id=org_id).on_conflict_do_nothing())
        return db.query(OrgBilling).filter(OrgBilling.org_id == org_id).populate_existing().with_for_update().one()
