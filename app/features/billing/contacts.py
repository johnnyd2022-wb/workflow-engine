"""Keep a billed customer pointing at its contact when Sales joins or separates two contacts.

``org_billing.issuer_contact_id`` names a contact in biz-e's own organisation, but the row belongs to the
customer's organisation. So, unlike everything else that names a contact, it is found across organisations
and written in its own organisation's scope (SALES-NX-IDENTITY). Only rows naming one of ``issuer``'s own
contacts are ever found. The caller commits.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from app.core.security.tenant_scope import tenant_scope, unscoped
from app.features.billing.models import OrgBilling, OrgBillingInvoice


def lock_billed(db: Session, issuer: UUID, contact_ids) -> dict[UUID, UUID]:
    """``{contact: customer organisation}`` for those of ``issuer``'s contacts that are billed, locked.

    Call it before taking ``issuer``'s Xero sync lock: issuing an invoice takes the two in that order."""
    from app.features.crm.models.xero_contact import XeroContact

    with unscoped():  # which customer organisation has this contact isn't known until it is found
        rows = (
            db.query(OrgBilling)
            .join(XeroContact, XeroContact.id == OrgBilling.issuer_contact_id)
            .filter(XeroContact.org_id == issuer, XeroContact.id.in_(list(contact_ids)))
            .order_by(OrgBilling.org_id)
            .with_for_update(of=OrgBilling)
            .populate_existing()
            .all()
        )
        return {row.issuer_contact_id: row.org_id for row in rows}


def point_at(db: Session, org_id: UUID, source: UUID, target: UUID) -> bool:
    """Make ``org_id``'s billing name ``target`` where it named ``source``."""
    db.flush()  # anything waiting belongs to the issuer's scope
    with tenant_scope(org_id):
        moved = (
            db.query(OrgBilling)
            .filter(OrgBilling.org_id == org_id, OrgBilling.issuer_contact_id == source)
            .update({"issuer_contact_id": target}, synchronize_session=False)
        )
    db.expire_all()
    return bool(moved)


def invoice_ids(db: Session, org_id: UUID) -> list[UUID]:
    """The invoices made for ``org_id``'s plan."""
    with tenant_scope(org_id):
        rows = db.query(OrgBillingInvoice.invoice_id).filter(
            OrgBillingInvoice.org_id == org_id, OrgBillingInvoice.invoice_id.isnot(None)
        )
        return [invoice_id for (invoice_id,) in rows]
