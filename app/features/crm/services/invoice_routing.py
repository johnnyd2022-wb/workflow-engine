"""Where "New invoice" issues an invoice: Xero or Biz-E (founder decision 9, SALES-NX-ROUTING).

Decision 9 (Johnny, 2026-12-16): an org chooses "Issue invoices in: Xero | Biz-E" in Sales settings
(``sales.manage``). With Xero connected the default is Xero (today's Xero-draft flow). With no live
connection it is Biz-E. Switching only affects new invoices.

The rules (WB SALES-NX-ROUTING, transition brief of 2026-12-16):

- The choice is kept as made (``sales_invoice_routing.issue_invoices_in``). ``NULL`` or no row means
  the default.
- Chose Biz-E: Biz-E, whether or not Xero is connected.
- Chose to be asked (founder, 2026-12-22): while Xero is connected each create must say which
  (``destination``), and one that doesn't is refused (``invoice_destination_required``), never
  guessed. With no connection there is nothing to ask: Biz-E.
- Connecting Xero asks once whether to make it the default (``connect_prompt``), unless Xero is
  already the choice. Saving any choice while connected answers it for that Xero organisation, so
  signing in to the same one again doesn't ask twice. Until then the default applies.
- Chose Xero, or no choice, and Xero is connected: Xero. Only a live connection
  (``xero_tenants.is_connected``) counts, and only a deliberate disconnect (in Sales settings, or by
  staff on the admin site) clears it. Then the org issues in Biz-E, and a chosen Xero is kept so it
  applies again once Xero is reconnected.
- Expired credentials and Xero outages never change the destination. The connection stays live, the
  write goes to Xero, and it fails with the reconnect or try-again answer. Nothing is quietly issued
  in Biz-E instead.
- The page sends the destination it showed (``destination`` on create). If the destination has
  changed since, the create is refused with ``invoice_destination_changed`` and the current state,
  so nothing is issued where the person didn't expect it. A retry with the same ``Idempotency-Key``
  replays its first answer whatever the destination is now (``app/core/backend/idempotency.py``).
- A change touches no existing invoice. Biz-E drafts started before a switch to Xero stay editable,
  approvable and deletable in Biz-E (decision 3), and Xero's own drafts stay in Xero.
- A customer that exists only in Biz-E has no Xero contact, so Xero can't take an invoice for them.
  Until somebody links them (``customer_identity``) or creates them there, that is reported up front
  (``link_required``). A create is refused with ``customer_link_required``: never a bare 400 from
  Xero, and never a second customer made in Xero.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.utils.time import utc_now
from app.features.crm.models.sales_invoice_routing import SalesInvoiceRouting
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.observability import get_logger

logger = get_logger(__name__)

XERO = "xero"
BIZE = "bize"
DESTINATIONS = (XERO, BIZE)
ASK = "ask"
CHOICES = (XERO, BIZE, ASK)

DESTINATION_CHANGED = "invoice_destination_changed"
DESTINATION_REQUIRED = "invoice_destination_required"
LINK_REQUIRED = "customer_link_required"
XERO_NOT_CONNECTED = "xero_not_connected"

# Why the destination is what it is (the settings page words each).
REASON_PREFERENCE = "preference"  # the org chose, and the choice applies
REASON_DEFAULT_CONNECTED = "default_connected"  # no choice; Xero is connected
REASON_NOT_CONNECTED = "xero_not_connected"  # no live Xero connection (never, or disconnected)


class DestinationError(Exception):
    status = 400

    def __init__(self, message: str, code: str | None = None, **extra):
        super().__init__(message)
        self.message = message
        self.code = code
        self.extra = extra

    def body(self) -> dict:
        body = {"error": self.message, **self.extra}
        if self.code:
            body["code"] = self.code
        return body


class DestinationConflictError(DestinationError):
    status = 409


def connected_tenant_id(db: Session, org_id: UUID) -> str | None:
    """The connected Xero organisation's id, or None with no live connection."""
    from app.features.crm.repositories.xero_tenant_repo import XeroTenantRepository

    tenant = XeroTenantRepository(db).get_connected(org_id)
    return tenant.xero_tenant_id if tenant is not None else None


def _connected(db: Session, org_id: UUID) -> bool:
    return connected_tenant_id(db, org_id) is not None


def xero_connected(db: Session, org_id: UUID) -> bool:
    """A live Xero connection (only a deliberate disconnect ends it)."""
    return _connected(db, org_id)


def _credentials_valid(db: Session, org_id: UUID) -> bool:
    from app.features.crm.repositories.xero_token_repo import XeroTokenRepository

    return XeroTokenRepository(db).get(org_id) is not None


def _row(db: Session, org_id: UUID, *, lock: bool = False) -> SalesInvoiceRouting | None:
    query = db.query(SalesInvoiceRouting).filter(SalesInvoiceRouting.org_id == org_id)
    if lock:
        query = query.with_for_update()
    return query.one_or_none()


def _locked_row(db: Session, org_id: UUID) -> SalesInvoiceRouting:
    """The org's row, locked for this transaction, made first if there is none.

    ``FOR UPDATE`` can only lock a row that exists. Two first-time saves would both see none and both
    insert, and the second would hit ``uq_sales_invoice_routing_org`` (a 500). Inserting with
    ``ON CONFLICT DO NOTHING`` makes the second wait for the first to commit and then insert nothing,
    so both go on to lock the same row and apply in turn. A row with a NULL choice means the default,
    the same as no row."""
    row = _row(db, org_id, lock=True)
    if row is not None:
        return row
    db.execute(
        insert(SalesInvoiceRouting)
        .values(id=uuid4(), org_id=org_id, issue_invoices_in=None, created_at=utc_now(), updated_at=utc_now())
        .on_conflict_do_nothing(index_elements=[SalesInvoiceRouting.org_id])
    )
    return _row(db, org_id, lock=True)


def preference(db: Session, org_id: UUID) -> str | None:
    row = _row(db, org_id)
    return row.issue_invoices_in if row is not None else None


def _resolve(chosen: str | None, connected: bool) -> tuple[str, str]:
    """(destination, reason) for a choice and a connection state."""
    if chosen == BIZE:
        return BIZE, REASON_PREFERENCE
    if connected:
        if chosen == ASK:
            return ASK, REASON_PREFERENCE
        return XERO, REASON_PREFERENCE if chosen == XERO else REASON_DEFAULT_CONNECTED
    return BIZE, REASON_NOT_CONNECTED


def effective_destination(db: Session, org_id: UUID) -> str:
    """``'xero'``, ``'bize'`` or ``'ask'`` (each invoice says): where "New invoice" issues right now."""
    return _resolve(preference(db, org_id), _connected(db, org_id))[0]


def contact_link_required(db: Session, org_id: UUID, contact_id: UUID) -> bool | None:
    """Whether this customer has no Xero contact (so Xero can't take an invoice for them).

    ``None`` when the customer isn't this org's."""
    contact = db.query(XeroContact).filter(XeroContact.org_id == org_id, XeroContact.id == contact_id).one_or_none()
    if contact is None:
        return None
    from app.features.crm.repositories.customer_link_repo import xero_id_in

    # A contact in another Xero organisation doesn't count: the connected one doesn't know it.
    return not xero_id_in(db, contact, connected_tenant_id(db, org_id))


def _link_required_state(contact_id: UUID, can_manage: bool) -> dict:
    return {
        "link_required": True,
        "code": LINK_REQUIRED,
        "message": (
            "This customer is only in Biz-E, so Xero can't take an invoice for them yet. Link them to "
            "their Xero contact, or issue invoices in Biz-E from Sales settings."
        ),
        "actions": [
            {
                "action": "link_xero_contact",
                "available": True,
                "method": "POST",
                "url": f"/api/crm/customers/{contact_id}/xero-link",
                "matches_url": f"/api/crm/customers/{contact_id}/xero-matches",
                "permission": "sales.record",
            },
            {
                "action": "create_xero_contact",
                "available": True,
                "method": "POST",
                "url": f"/api/crm/customers/{contact_id}/xero-create",
                "permission": "sales.record",
            },
            {
                "action": "issue_in_bize",
                "available": can_manage,
                "method": "PUT",
                "url": "/api/crm/invoice-destination",
                "body": {"issue_invoices_in": BIZE},
                "permission": "sales.manage",
            },
        ],
    }


def describe(db: Session, org_id: UUID, *, contact_id: UUID | None = None, can_manage: bool = False) -> dict:
    """The destination state the Sales pages show, and the create route checks against."""
    tenant_id = connected_tenant_id(db, org_id)
    connected = tenant_id is not None
    row = _row(db, org_id)
    chosen = row.issue_invoices_in if row is not None else None
    answered_for = row.connect_prompt_answered_for if row is not None else None
    effective, reason = _resolve(chosen, connected)
    open_bize_drafts = (
        db.query(func.count(XeroInvoice.id))
        .filter(XeroInvoice.org_id == org_id, XeroInvoice.source == BIZE, XeroInvoice.status == "DRAFT")
        .scalar()
    )
    state: dict = {
        "issue_invoices_in": effective,
        "preference": chosen,
        "default": XERO if connected else BIZE,
        "reason": reason,
        "xero_connected": connected,
        "choices": list(CHOICES) if connected else [BIZE],
        "can_change": bool(can_manage),
        # Xero was connected and nobody has said yet whether it becomes the default. Shown to the
        # people who can answer.
        "connect_prompt": bool(can_manage and connected and chosen != XERO and answered_for != tenant_id),
        # Expired credentials keep Xero as the destination: the page offers to reconnect instead.
        "xero_reconnect_required": bool(effective in (XERO, ASK) and not _credentials_valid(db, org_id)),
        # Biz-E drafts already started stay in Biz-E whatever is chosen (shown next to the switch).
        "open_bize_drafts": int(open_bize_drafts or 0),
    }
    if contact_id is not None:
        link_required = contact_link_required(db, org_id, contact_id)
        if link_required is None:
            state["customer"] = None
        elif effective in (XERO, ASK) and link_required:
            state["customer"] = {"id": str(contact_id), **_link_required_state(contact_id, bool(can_manage))}
        else:
            state["customer"] = {"id": str(contact_id), "link_required": False}
    return state


def check_create(db: Session, org_id: UUID, contact_id: UUID, expected: object, *, can_manage: bool) -> str:
    """Where this create goes, or refuse it before anything is written.

    ``expected`` is the destination the page showed. ``None`` comes from an older client: no recheck,
    but an org that chose to be asked gets asked."""
    effective = effective_destination(db, org_id)
    if expected is not None:
        if expected not in DESTINATIONS:
            raise DestinationError("destination must be 'xero' or 'bize'")
        if expected != effective and effective != ASK:
            where = "Xero" if effective == XERO else "Biz-E"
            raise DestinationConflictError(
                f"Invoices are now issued in {where}. Check the invoice, then create it again.",
                DESTINATION_CHANGED,
                destination=describe(db, org_id, can_manage=can_manage),
            )
    if effective == ASK:
        if expected is None:
            raise DestinationError(
                "Choose where to issue this invoice: Xero or Biz-E.",
                DESTINATION_REQUIRED,
                destination=describe(db, org_id, can_manage=can_manage),
            )
        effective = expected
    if effective == XERO and contact_link_required(db, org_id, contact_id):
        state = _link_required_state(contact_id, can_manage)
        raise DestinationConflictError(state["message"], LINK_REQUIRED, actions=state["actions"])
    return effective


def set_preference(db: Session, org_id: UUID, value: object, actor_id: UUID | None) -> None:
    """Store the org's choice (``None`` returns to the default). Changes no invoice."""
    if value is not None and value not in CHOICES:
        raise DestinationError("issue_invoices_in must be 'xero', 'bize', 'ask' or null")
    tenant_id = connected_tenant_id(db, org_id)
    if value in (XERO, ASK) and tenant_id is None:
        raise DestinationConflictError(
            "Connect Xero before choosing this. Without Xero, invoices are issued in Biz-E.",
            XERO_NOT_CONNECTED,
        )
    row = _locked_row(db, org_id)
    if tenant_id is not None:
        row.connect_prompt_answered_for = tenant_id
    previous = row.issue_invoices_in
    if previous != value:
        row.issue_invoices_in = value
        row.updated_by = actor_id
        row.updated_at = utc_now()
        db.flush()
        EventWriter(db, org_id).emit(
            event_type="crm_invoice_destination.changed",
            entity_type="sales_invoice_routing",
            entity_id=row.id,
            payload={"issue_invoices_in": value, "previous": previous},
            diff={"issue_invoices_in": {"from": previous, "to": value}},
            actor_id=actor_id,
        )
        logger.info("crm_invoice_destination_changed", org_id=str(org_id), previous=previous, chosen=value)
    db.commit()
