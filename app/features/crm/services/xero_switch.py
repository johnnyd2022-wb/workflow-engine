"""Moving to a different Xero organisation (SALES-NX-CONNECT; spec sales_without_xero R7).

Connecting the same Xero organisation again just carries on. A different one, when an earlier one already left
records here, waits for somebody to review it (``XeroOAuthService.store_tokens`` refuses otherwise), and:

- Nothing from the earlier organisation is changed, linked to the new one or asked of it.
- The new organisation's sales count from a date (``xero_tenants.counts_from``), the day after the last sale
  that came from the earlier one unless they choose another. Books moved to a new Xero organisation usually
  bring old invoices along, and counting both copies would double the revenue and take the stock twice. The
  earlier sales in it are kept and held (``overlap = 'earlier'``, ``sale_overlaps.stage``), and the pages that
  show a total say so.
- Going back to an organisation that was connected before keeps the date it had, or none.
"""

from __future__ import annotations

from datetime import date, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_tenant import XeroTenant
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services.sale_overlaps import ISSUED, SaleOverlapService

RECORDS = (XeroInvoice, XeroCreditNote, XeroContact)


class SwitchError(Exception):
    def __init__(self, message: str, code: str, status: int = 409):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


class XeroSwitchNeedsReviewError(Exception):
    """A different Xero organisation, and nobody has confirmed the change from the one that is current."""


def _has_records(db: Session, org_id: UUID, tenant_id: str) -> bool:
    return any(
        db.query(model.id).filter(model.org_id == org_id, model.xero_tenant_id == tenant_id).first() is not None
        for model in RECORDS
    )


def _tenants(db: Session, org_id: UUID, *, lock: bool = False) -> list[XeroTenant]:
    """Every Xero organisation this one was ever connected to, the current or latest first."""
    query = (
        db.query(XeroTenant)
        .filter(XeroTenant.org_id == org_id)
        .order_by(XeroTenant.is_connected.desc(), XeroTenant.disconnected_at.desc().nulls_last(), XeroTenant.id)
    )
    return (query.with_for_update().populate_existing() if lock else query).all()


def review(db: Session, org_id: UUID, tenant_id: str, *, lock: bool = False) -> dict | None:
    """What somebody must confirm before ``tenant_id`` is connected, or None when there is nothing to: a first
    connection, the same organisation again, or earlier ones that left no records."""
    tenants = _tenants(db, org_id, lock=lock)
    if not tenants or tenants[0].xero_tenant_id == tenant_id:
        return None
    others = [t for t in tenants if t.xero_tenant_id != tenant_id and _has_records(db, org_id, t.xero_tenant_id)]
    if not others:
        return None
    returning = any(t.xero_tenant_id == tenant_id for t in tenants) and _has_records(db, org_id, tenant_id)
    ids = [t.xero_tenant_id for t in others]
    counted = XeroInvoice.overlap.is_(None)
    sales = db.query(
        sa.func.count().filter(counted),
        sa.func.max(XeroInvoice.date),  # a held copy of a Biz-E sale too: the new organisation may have it as well
        sa.func.count().filter(counted, XeroInvoice.amount_due > 0),
    ).filter(
        XeroInvoice.org_id == org_id,
        XeroInvoice.xero_tenant_id.in_(ids),
        XeroInvoice.source == "xero",
        XeroInvoice.invoice_type == "ACCREC",
        XeroInvoice.status.in_(ISSUED),
    )
    count, last, unpaid = sales.one()
    return {
        "from_id": str(others[0].id),
        "from_names": [t.xero_tenant_name or "An earlier Xero organisation" for t in others],
        "sales": count,
        "last_sale": last,
        "unpaid": unpaid,
        "customers": db.query(sa.func.count(XeroContact.id))
        .filter(
            XeroContact.org_id == org_id,
            XeroContact.xero_tenant_id.in_(ids),
            XeroContact.is_customer.is_(True),
        )
        .scalar(),
        "returning": returning,
        "counts_from": None if returning else _suggested(last),
        "latest_date": latest_date(),
    }


def latest_date() -> date:
    """The latest date sales can count from. Tomorrow, for a business that sold in both today."""
    return sales_today() + timedelta(days=1)


def _suggested(last_sale: date | None) -> date:
    return min(last_sale + timedelta(days=1), latest_date()) if last_sale else sales_today()


def parse_date(raw: str) -> date:
    try:
        value = date.fromisoformat((raw or "").strip())
    except ValueError:
        raise SwitchError("Choose a date.", "invalid_date", 400) from None
    if value > latest_date():
        raise SwitchError("Choose tomorrow or an earlier date.", "date_in_future", 400)
    return value


def set_counts_from(db: Session, org_id: UUID, counts_from: date, *, actor_id: UUID | None = None) -> XeroTenant:
    """Change the date the connected organisation's sales count from, and put their stock right. Only for one
    that was moved to: any other counts everything, and always has."""
    SaleOverlapService(db)._lock(org_id)
    tenant = next((t for t in _tenants(db, org_id, lock=True) if t.is_connected), None)
    if tenant is None or tenant.counts_from is None:
        raise SwitchError("All sales from this Xero organisation count, so there is no date to change.", "no_date")
    before = tenant.counts_from
    if before != counts_from:
        tenant.counts_from = counts_from
        SaleOverlapService(db).settle(org_id)
        EventWriter(db, org_id).emit(
            event_type="crm_xero.counts_from_changed",
            entity_type="xero_tenant",
            entity_id=tenant.id,
            payload={"before": before.isoformat(), "after": counts_from.isoformat()},
            actor_id=actor_id,
        )
    db.commit()
    return tenant
