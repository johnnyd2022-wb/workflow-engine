"""The steps after connecting Xero (SALES-NX-ONBOARD; spec sales_without_xero R8).

Connecting starts the import straight away, and nothing it brings in can count twice meanwhile: a sale that may
already be in biz-e is held (``sale_overlaps``). This says where the import is, what needs a person, and whether
setup is finished. Nothing here is a wizard's own state: every step is read from the records it is about, so the
page can be left at any point, and somebody else can carry on.

Only two things are needed to finish: the import has worked once, and somebody has said where new invoices go.
Undecided customers, sales and products can wait. They stay as they are, and the pages they affect say so.
"""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.utils.time import utc_now
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_tenant import XeroTenant
from app.features.crm.repositories.xero_tenant_repo import XeroTenantRepository
from app.features.crm.services import invoice_routing
from app.features.crm.services.sale_overlaps import ISSUED

CUSTOMERS_SHOWN = 10  # each looks its own match up; the rest show as these are settled
LINES_COUNTED = 100
# Why a sale line has no product: the ones a person can put right by choosing one.
PRODUCT_REASONS = frozenset({"unmapped", "ambiguous", "mapping_off", "needs_product"})


class SetupError(Exception):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.message, self.code = message, code


def _tenant(db: Session, org_id: UUID) -> XeroTenant | None:
    return XeroTenantRepository(db).get_connected(org_id)


def setup_open(db: Session, org_id: UUID) -> bool:
    """Xero is connected and nobody has finished setting it up."""
    tenant = _tenant(db, org_id)
    return tenant is not None and tenant.setup_finished_at is None


def _import(db: Session, org_id: UUID, tenant: XeroTenant, sync: dict) -> dict:
    """``state``: done (it has worked once), running, off (switched off here), failed, or waiting to be started."""
    if sync["last_success_at"] or tenant.last_successful_sync_at:
        state = "done"
    elif sync["state"] != "idle":
        state = "running"
    elif not sync["enabled"]:
        state = "off"
    else:
        state = "failed" if sync["error"] else "waiting"
    customers = db.query(sa.func.count(XeroContact.id)).filter(
        XeroContact.org_id == org_id,
        XeroContact.xero_tenant_id == tenant.xero_tenant_id,
        XeroContact.is_customer.is_(True),
    )
    sales = db.query(sa.func.count(XeroInvoice.id)).filter(
        XeroInvoice.org_id == org_id,
        XeroInvoice.xero_tenant_id == tenant.xero_tenant_id,
        XeroInvoice.source == "xero",
        XeroInvoice.invoice_type == "ACCREC",
        XeroInvoice.status.in_(ISSUED),
    )
    message = {"failed": sync["error"], "off": sync["disabled_message"]}.get(state)
    return {"state": state, "message": message, "customers": customers.scalar(), "sales": sales.scalar()}


def _to_review(db: Session, org_id: UUID) -> dict:
    """What only a person can settle, now that the import is in."""
    from app.features.crm.services.crm_service import CRMService
    from app.features.crm.services.customer_identity import CustomerIdentityService
    from app.features.crm.services.sale_overlaps import SaleOverlapService
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    customers = CustomerIdentityService(db).review(org_id)["customers"]
    held = SaleOverlapService(db).held(org_id)
    lines = SalesTraceabilityService(db)._unmatched_sales_lines(org_id, LINES_COUNTED)
    return {
        "customers": {
            "count": len(customers),
            "items": [{"id": c["id"], "name": c["name"]} for c in customers[:CUSTOMERS_SHOWN]],
        },
        "sales": {key: held[key] for key in ("count", "amounts", "counted_twice", "credit_notes")},
        "products": {
            "suggestions": len(CRMService(db).mapping_suggestions(org_id)),
            "sale_lines": sum(1 for line in lines if line["reason"] in PRODUCT_REASONS),
            "more": len(lines) >= LINES_COUNTED,
        },
    }


def _destination(db: Session, org_id: UUID) -> dict:
    state = invoice_routing.describe(db, org_id, can_manage=True)
    return {"answered": not state["connect_prompt"], "issue_invoices_in": state["issue_invoices_in"]}


def setup_state(db: Session, org_id: UUID) -> dict:
    from app.features.crm.services.crm_service import CRMService

    status = CRMService(db).get_xero_status(org_id)
    tenant = _tenant(db, org_id)
    if tenant is None:
        return {"connected": False}
    imported = _import(db, org_id, tenant, status["sync"])
    destination = _destination(db, org_id)
    reconnect = bool(status.get("reconnect_required"))
    return {
        "connected": True,
        "organisation": tenant.xero_tenant_name,
        "reconnect_required": reconnect,
        "finished": tenant.setup_finished_at is not None,
        "import": imported,
        "review": _to_review(db, org_id) if imported["state"] == "done" else None,
        "destination": destination,
        "can_finish": imported["state"] == "done" and destination["answered"] and not reconnect,
    }


def finish(db: Session, org_id: UUID, *, actor_id: UUID | None = None) -> None:
    """Setup is done. Finishing twice, or two people at once, records it once."""
    tenant = _tenant(db, org_id)
    if tenant is None:
        raise SetupError("Xero isn't connected.", "xero_not_connected")
    tenant_id = tenant.id
    state = setup_state(db, org_id)
    if state.get("finished"):
        return
    if not state["connected"]:
        raise SetupError("Xero isn't connected.", "xero_not_connected")
    if state["reconnect_required"]:
        raise SetupError("Connect Xero again first.", "reconnect_required")
    if state["import"]["state"] != "done":
        raise SetupError("Your customers and sales are still coming in from Xero.", "import_not_done")
    if not state["destination"]["answered"]:
        raise SetupError("Choose where new invoices go first.", "destination_required")
    # Locked only now: reading the state can renew Xero's token, which commits and would let go of the lock.
    tenant = (
        db.query(XeroTenant)
        .filter(XeroTenant.id == tenant_id, XeroTenant.org_id == org_id, XeroTenant.is_connected.is_(True))
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if tenant is None:
        raise SetupError("The Xero connection has changed since. Check this page again.", "xero_changed")
    if tenant.setup_finished_at is not None:
        return
    tenant.setup_finished_at = utc_now()
    review = state["review"]
    EventWriter(db, org_id).emit(
        event_type="crm_xero.setup_finished",
        entity_type="xero_tenant",
        entity_id=tenant.id,
        payload={
            "customers_left": review["customers"]["count"],
            "sales_left": review["sales"]["count"] + review["sales"]["counted_twice"],
        },
        actor_id=actor_id,
    )
    db.commit()
