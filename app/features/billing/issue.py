"""Make each customer's invoice from its plan when the period starts (BILLING-INVOICES; Johnny, 2026-12-23).

Runs hourly in the background worker and by hand (``workflow issue-customer-invoices``). For a customer, one
transaction makes the invoice in Biz-E's own organisation, numbers it, records the period and moves the next
date on: a crash leaves all of it or none, and ``org_billing_invoices``' key refuses a second invoice for a
period. Invoices are for the period ahead. A run that was missed is caught up, one invoice for each period.

- Suspended: not billed for the periods that start while it is, since nobody can use the account.
- Closing: waits. If it is reopened, billing carries on from the same date.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.security.tenant_scope import tenant_scope, unscoped
from app.features.billing.models import OrgBilling, OrgBillingInvoice
from app.features.billing.service import get_billing, issuer_org_id, locked_billing, nz_today
from app.observability import get_logger

logger = get_logger(__name__)

# More periods than this behind means a wrong date, not a missed run: stop and let staff look.
MAX_CATCH_UP = 3


@dataclass
class RunResult:
    issued: list[UUID] = field(default_factory=list)
    failed: list[UUID] = field(default_factory=list)


def next_period(start: date, period: str, billing_day: int) -> date:
    """The first day of the period after the one starting on ``start``."""
    months = start.month + (12 if period == "year" else 1)
    year, month = start.year + (months - 1) // 12, (months - 1) % 12 + 1
    return date(year, month, min(billing_day, calendar.monthrange(year, month)[1]))


def due_date(issued: date, due_days: int | None) -> date:
    """Biz-E's own invoice terms, else the 20th of the following month."""
    if due_days is not None:
        return issued + timedelta(days=due_days)
    return next_period(issued, "month", 20)


def _contact(db: Session, issuer: UUID, org: Organisation, row: OrgBilling):
    """The customer as a contact in Biz-E's organisation, named and addressed as it is now."""
    from app.core.db.models.user import User, UserRole
    from app.features.crm.models.xero_contact import XeroContact

    email = row.contact_email
    if not email:
        with tenant_scope(org.id):
            email = (
                db.query(User.email)
                .filter(User.org_id == org.id, User.role == UserRole.ADMIN, User.is_active.is_(True))
                .order_by(User.created_at, User.id)
                .limit(1)
                .scalar()
            )
    contact = None
    with tenant_scope(issuer):
        if row.issuer_contact_id is not None:
            contact = (
                db.query(XeroContact)
                .filter(XeroContact.org_id == issuer, XeroContact.id == row.issuer_contact_id)
                .one_or_none()
            )
        if contact is None:
            contact = XeroContact(org_id=issuer, source="bize", sync_to_xero=False, name=org.name)
            db.add(contact)
        contact.name, contact.email_address = org.name, email
        db.flush()
    with tenant_scope(org.id):  # each organisation's rows are written in its own scope (tenant_flush_guard)
        row.issuer_contact_id = contact.id
        db.flush()
    return contact


def _issue_one(db: Session, issuer: UUID, org_id: UUID, today: date) -> UUID | None:
    """One period for one customer, committed. None when there is nothing (more) to do."""
    from app.features.crm.services.bize_invoices import BizeInvoiceService

    row = locked_billing(db, org_id)
    with unscoped():
        org = db.query(Organisation).filter(Organisation.id == org_id).populate_existing().one()
    start = row.next_invoice_on
    if start is None or start > today or org.status == OrganisationStatus.CLOSING:
        db.rollback()
        return None
    following = next_period(start, row.period, row.billing_day)
    if org.status != OrganisationStatus.ACTIVE:
        while row.next_invoice_on <= today:
            row.next_invoice_on = next_period(row.next_invoice_on, row.period, row.billing_day)
        db.commit()
        logger.info("billing_skipped_not_active", org_id=str(org_id), next_invoice_on=row.next_invoice_on.isoformat())
        return None

    record = OrgBillingInvoice(org_id=org_id, period_start=start, period_end=following - timedelta(days=1))
    with tenant_scope(org_id):
        db.add(record)
        db.flush()  # a second invoice for this period stops here
    contact = _contact(db, issuer, org, row)
    with tenant_scope(issuer):
        invoices = BizeInvoiceService(db)
        settings = invoices.settings(issuer)
        draft = invoices.create_draft(
            issuer,
            contact.id,
            {
                "invoice_date": today.isoformat(),
                "due_date": due_date(today, settings.default_due_days if settings else None).isoformat(),
                "line_items": [
                    {
                        "description": f"{row.plan_name}, {start:%-d %B %Y} to {record.period_end:%-d %B %Y}",
                        "quantity": "1",
                        "unit_amount": str(row.price),
                        "gst": True,
                    }
                ],
            },
            None,
            commit=False,
        )
        invoice, _ = invoices.approve(issuer, draft.id, None, commit=False)
        number, invoice_id = invoice.invoice_number, invoice.id
        db.flush()
    with tenant_scope(org_id):
        record.invoice_id, row.next_invoice_on = invoice_id, following
        db.commit()
    logger.info("billing_invoice_issued", org_id=str(org_id), invoice_number=number, period_start=start.isoformat())
    return invoice_id


def _periods_behind(db: Session, org_id: UUID, today: date) -> int:
    row, behind = get_billing(db, org_id), 0
    start = row.next_invoice_on
    while start is not None and start <= today:
        behind, start = behind + 1, next_period(start, row.period, row.billing_day)
    return behind


def issue_due(db: Session, today: date | None = None) -> RunResult:
    """Every invoice due by ``today`` (New Zealand's date). One customer's failure never stops the rest."""
    result = RunResult()
    issuer = issuer_org_id()
    if issuer is None:
        return result
    today = today or nz_today()
    with unscoped():  # every customer, by design
        due = [
            org_id
            for (org_id,) in db.query(OrgBilling.org_id)
            .filter(OrgBilling.next_invoice_on <= today, OrgBilling.org_id != issuer)
            .order_by(OrgBilling.next_invoice_on, OrgBilling.org_id)
            .all()
        ]
    db.rollback()
    for org_id in due:
        try:
            if _periods_behind(db, org_id, today) > MAX_CATCH_UP:
                logger.error("billing_too_far_behind", org_id=str(org_id))
                result.failed.append(org_id)
                continue
            while (invoice_id := _issue_one(db, issuer, org_id, today)) is not None:
                result.issued.append(invoice_id)
        except Exception as exc:  # noqa: BLE001 -- nothing of this customer's invoice was kept; the next run retries
            db.rollback()
            logger.error("billing_invoice_failed", org_id=str(org_id), reason=type(exc).__name__, exc_info=True)
            result.failed.append(org_id)
    return result
