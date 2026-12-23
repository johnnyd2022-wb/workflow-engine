"""CustomerLink records, and the one place a customer's Xero contact is set (SALES-NX-IDENTITY)."""

from uuid import UUID

from sqlalchemy.orm import Session

from app.features.crm.models.customer_link import LINKED, SEPARATE, CustomerLink
from app.features.crm.models.xero_contact import XeroContact


class CustomerLinkRepository:
    def __init__(self, db: Session):
        self.db = db

    def _linked(self, org_id: UUID):
        return self.db.query(CustomerLink).filter(CustomerLink.org_id == org_id, CustomerLink.status == LINKED)

    def for_contact(self, org_id: UUID, contact_id: UUID, tenant_id: str | None = None) -> list[CustomerLink]:
        query = self._linked(org_id).filter(CustomerLink.contact_id == contact_id)
        if tenant_id is not None:
            query = query.filter(CustomerLink.xero_tenant_id == tenant_id)
        return query.order_by(CustomerLink.decided_at.desc(), CustomerLink.id).all()

    def for_folded(self, org_id: UUID, folded_contact_id: UUID) -> CustomerLink | None:
        return self._linked(org_id).filter(CustomerLink.folded_contact_id == folded_contact_id).one_or_none()

    def customer_by_xero_id(self, org_id: UUID, xero_contact_id: str) -> XeroContact | None:
        """The customer linked to this Xero contact, when its own row names another one now."""
        return (
            self.db.query(XeroContact)
            .join(CustomerLink, (CustomerLink.contact_id == XeroContact.id) & (CustomerLink.org_id == org_id))
            .filter(
                XeroContact.org_id == org_id,
                CustomerLink.status == LINKED,
                CustomerLink.xero_contact_id == xero_contact_id,
            )
            .first()
        )

    def separated(self, org_id: UUID, contact_id: UUID | None = None) -> set[tuple[UUID, str, str]]:
        """``(customer, Xero organisation, Xero contact)`` somebody said are different customers."""
        query = self.db.query(
            CustomerLink.contact_id, CustomerLink.xero_tenant_id, CustomerLink.xero_contact_id
        ).filter(CustomerLink.org_id == org_id, CustomerLink.status == SEPARATE)
        if contact_id is not None:
            query = query.filter(CustomerLink.contact_id == contact_id)
        return {tuple(row) for row in query}


def xero_id_in(db: Session, contact: XeroContact, tenant_id: str | None) -> str | None:
    """The Xero contact this customer is in one Xero organisation, or None if it isn't in it.

    A row with no organisation recorded predates that column, so its Xero id is taken as it is."""
    current = (contact.xero_contact_id or "").strip() or None
    if current and (tenant_id is None or contact.xero_tenant_id in (None, tenant_id)):
        return current
    if tenant_id is None:
        return None
    links = CustomerLinkRepository(db).for_contact(contact.org_id, contact.id, tenant_id)
    return links[0].xero_contact_id if links else None


def set_xero_identity(db: Session, contact: XeroContact, tenant_id: str | None, xero_contact_id: str) -> None:
    """Make ``xero_contact_id`` in ``tenant_id`` the contact this customer is now.

    When that replaces a contact in another Xero organisation, the old one is kept as a link, so its
    invoices and a later reconnection still find this customer. Its credit notes, which readers attach by
    Xero contact id, are attached to the customer itself."""
    from app.features.crm.models.xero_credit_note import XeroCreditNote

    old_tenant, old_id = contact.xero_tenant_id, contact.xero_contact_id
    if old_id and old_tenant and old_tenant != tenant_id:
        known = CustomerLinkRepository(db).for_contact(contact.org_id, contact.id, old_tenant)
        if not known:
            db.add(
                CustomerLink(
                    org_id=contact.org_id,
                    contact_id=contact.id,
                    xero_tenant_id=old_tenant,
                    xero_contact_id=old_id,
                    status=LINKED,
                    evidence={"origin": "earlier_connection"},
                )
            )
        db.query(XeroCreditNote).filter(
            XeroCreditNote.org_id == contact.org_id,
            XeroCreditNote.source == "xero",
            XeroCreditNote.xero_contact_id == old_id,
        ).update({"contact_id": contact.id}, synchronize_session=False)
    contact.xero_tenant_id = tenant_id
    contact.xero_contact_id = xero_contact_id
    db.flush()
