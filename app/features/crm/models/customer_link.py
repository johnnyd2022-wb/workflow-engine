"""CustomerLink: which Xero contact a Sales customer is, per Xero organisation (SALES-NX-IDENTITY).

A customer keeps one id for life (``xero_contacts.id``). The Xero contact it is *now* sits in that row's
``xero_contact_id`` and ``xero_tenant_id``. This table holds what that row can't:

- ``linked``: somebody confirmed that a Xero contact is this customer. The row the Xero sync had made for
  that contact was folded into the customer. ``snapshot`` and ``moved`` hold what is needed to undo it.
  A row with no ``folded_contact_id`` is a contact the customer was in an earlier Xero organisation.
- ``separate``: somebody said they are two different customers, so the match isn't suggested again.
- ``unlinked``: a link that was undone. Kept as history.
"""

import uuid

from sqlalchemy import TIMESTAMP, CheckConstraint, Column, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now

LINKED = "linked"
SEPARATE = "separate"
UNLINKED = "unlinked"

_LINKED = text("status = 'linked'")


class CustomerLink(TenantScoped, Base):
    __tablename__ = "crm_customer_links"
    __table_args__ = (
        CheckConstraint("status IN ('linked', 'separate', 'unlinked')", name="ck_crm_customer_links_status"),
        # One Xero contact is one customer, and one customer is one contact in each Xero organisation.
        Index(
            "uq_crm_customer_links_xero",
            "org_id",
            "xero_tenant_id",
            "xero_contact_id",
            unique=True,
            postgresql_where=_LINKED,
        ),
        Index(
            "uq_crm_customer_links_contact",
            "org_id",
            "contact_id",
            "xero_tenant_id",
            unique=True,
            postgresql_where=_LINKED,
        ),
        Index("ix_crm_customer_links_folded", "org_id", "folded_contact_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    contact_id = Column(
        UUID(as_uuid=True), ForeignKey("xero_contacts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    xero_tenant_id = Column(String(100), nullable=False)
    xero_contact_id = Column(String(100), nullable=False)
    status = Column(String(10), nullable=False, default=LINKED)
    # The id the synced copy had before it was folded in. Old addresses and an undo use it.
    folded_contact_id = Column(UUID(as_uuid=True), nullable=True)
    # {"folded": the synced row, "before": the customer's details, "after": as the link left them}
    snapshot = Column(JSONB, nullable=True)
    # {table: [ids]} of the records moved from the synced copy to the customer.
    moved = Column(JSONB, nullable=True)
    evidence = Column(JSONB, nullable=True)
    decided_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    undone_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    undone_at = Column(TIMESTAMP(timezone=True), nullable=True)
