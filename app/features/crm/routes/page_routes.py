"""CRM page routes — serve HTML SPA pages."""

from flask import Blueprint, abort, g, make_response, redirect, render_template, url_for

from app.core.security.permissions import requires_auth
from app.observability import get_logger

logger = get_logger(__name__)

page_bp = Blueprint("crm_pages", __name__, template_folder="../frontend/templates")


def _xero_connected() -> bool:
    """Whether the page shows its Xero controls and wording (spec AC11a: decided here, not in the browser)."""
    from uuid import UUID

    from app.core.db import db_session
    from app.features.crm.services.invoice_routing import xero_connected

    org_id = getattr(g, "org_id", None)
    return bool(org_id) and xero_connected(db_session(), UUID(str(org_id)))


@page_bp.route("/crm", methods=["GET"])
@requires_auth
def crm_index():
    from app.core.db import db_session
    from app.features.crm.services.xero_setup import setup_open

    return render_template(
        "crm/overview.html",
        active_page="crm",
        xero_connected=_xero_connected(),
        xero_setup_open=setup_open(db_session(), g.current_org_id),
    )


@page_bp.route("/crm/invoices", methods=["GET"])
@requires_auth
def crm_invoices():
    """Every sales invoice, from Biz-E and Xero, and where Biz-E invoices are made (SALES-NX-INVOICE-UI)."""
    from uuid import UUID

    from app.core.db import db_session
    from app.features.crm.models.xero_invoice import XeroInvoice

    connected = _xero_connected()
    has_xero = connected
    if not connected and getattr(g, "org_id", None):
        # Invoices from an earlier connection are still listed, so they can still be told apart.
        has_xero = (
            db_session()
            .query(XeroInvoice.id)
            .filter(XeroInvoice.org_id == UUID(str(g.org_id)), XeroInvoice.source == "xero")
            .first()
            is not None
        )
    return render_template("crm/invoices.html", active_page="crm", xero_connected=connected, has_xero_invoices=has_xero)


@page_bp.route("/crm/customers", methods=["GET"])
@requires_auth
def crm_customers():
    return render_template("crm/customers.html", active_page="crm", xero_connected=_xero_connected())


@page_bp.route("/crm/customers/<contact_id>", methods=["GET"])
@requires_auth
def crm_customer_detail(contact_id: str):
    from uuid import UUID

    from app.core.db import db_session
    from app.features.crm.services.customer_identity import CustomerIdentityService

    try:
        current = CustomerIdentityService(db_session()).current_id(g.current_org_id, UUID(contact_id))
    except ValueError:
        current = None
    if current is not None:  # linked to another customer since this address was saved
        return redirect(url_for("crm.crm_pages.crm_customer_detail", contact_id=current))
    return render_template(
        "crm/customer_detail.html", active_page="crm", contact_id=contact_id, xero_connected=_xero_connected()
    )


@page_bp.route("/crm/tasks", methods=["GET"])
@requires_auth
def crm_tasks():
    from app.core.db import db_session
    from app.features.compliant.service import nz_alcohol_active

    return render_template(
        "crm/tasks.html", active_page="crm", tastings_enabled=nz_alcohol_active(db_session(), g.current_org_id)
    )


@page_bp.route("/crm/same-sales", methods=["GET"])
@requires_auth
def crm_same_sales():
    """Sales that are in both Xero and Biz-E (SALES-NX-OVERLAP)."""
    return render_template("crm/same_sales.html", active_page="crm")


@page_bp.route("/crm/analytics", methods=["GET"])
@requires_auth
def crm_analytics():
    return render_template("crm/analytics.html", active_page="crm", xero_connected=_xero_connected())


@page_bp.route("/crm/configuration", methods=["GET"])
@requires_auth
def crm_configuration():
    # Live cost: purchase rules sit beside the product mappings for people who can see cost.
    from uuid import UUID

    from flask import g

    from app.core.db import db_session
    from app.core.security.access_policy import has_permission
    from app.core.security.entitlements import org_has_feature

    show_rules = bool(
        getattr(g, "org_id", None)
        and has_permission(getattr(g, "current_user", None), "costs.view", "costs.manage")
        and org_has_feature(db_session, UUID(str(g.org_id)), "costing")
    )
    # Invoice details (SALES-NX-PRINT): for an org that can issue invoices in Biz-E, or has set them up.
    show_invoice_details = show_ship_from = False
    if getattr(g, "org_id", None):
        from app.core.db.site_entitlement import sites_on
        from app.features.crm.models.sales_invoice import SalesInvoiceSettings
        from app.features.crm.services.invoice_routing import XERO, effective_destination

        org_id = UUID(str(g.org_id))
        session = db_session()
        show_ship_from = sites_on(session, org_id, g.current_org.multiple_sites_enabled)
        show_invoice_details = effective_destination(session, org_id) != XERO or (
            session.query(SalesInvoiceSettings.id).filter(SalesInvoiceSettings.org_id == org_id).first() is not None
        )
    return render_template(
        "crm/configuration.html",
        active_page="crm",
        show_purchase_rules=show_rules,
        show_invoice_details=show_invoice_details,
        show_ship_from=show_ship_from,
        xero_connected=_xero_connected(),
    )


@page_bp.route("/crm/matching", methods=["GET"])
@requires_auth
def crm_matching():
    """Sales-to-batch matching: hybrid review and manual assignment (plan 1.1)."""
    return render_template("crm/matching.html", active_page="crm")


@page_bp.route("/crm/excise", methods=["GET"])
@requires_auth
def crm_excise():
    from app.core.db import db_session
    from app.features.compliant.service import nz_alcohol_active

    if not nz_alcohol_active(db_session(), getattr(g, "org_id", None)):
        abort(404)
    return render_template("crm/excise.html", active_page="crm", crm_heading="Excise", xero_connected=_xero_connected())


def _print_page(build, model, document_id: str, pdf_url: str):
    """One of this org's own documents as a printable A4 page: the same document as its PDF."""
    from uuid import UUID

    from app.core.db import db_session
    from app.features.crm.services.bize_invoices import InvoiceNotFoundError
    from app.features.crm.services.invoice_document import money_with_symbol

    try:
        document_uuid = UUID(document_id)
    except ValueError:
        abort(404)
    org_id = UUID(str(g.org_id))
    session = db_session()
    try:
        document = build(session, org_id, document_uuid)
    except InvoiceNotFoundError:
        abort(404)
    contact_id = session.query(model.contact_id).filter(model.org_id == org_id, model.id == document_uuid).scalar()
    response = make_response(
        render_template(
            "crm/invoice_print.html",
            doc=document,
            pdf_url=pdf_url.format(document_uuid),
            back_url=f"/crm/customers/{contact_id}" if contact_id else "/crm/customers",
            money=money_with_symbol,
        )
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@page_bp.route("/crm/invoices/<invoice_id>/print", methods=["GET"])
@requires_auth
def print_invoice(invoice_id: str):
    """A Biz-E invoice as a printable A4 page (SALES-NX-PRINT)."""
    from app.features.crm.models.xero_invoice import XeroInvoice
    from app.features.crm.services.invoice_document import build_invoice_document

    return _print_page(build_invoice_document, XeroInvoice, invoice_id, "/api/crm/invoices/{}/pdf")


@page_bp.route("/crm/credit-notes/<credit_note_id>/print", methods=["GET"])
@requires_auth
def print_credit_note(credit_note_id: str):
    """A Biz-E credit note as a printable A4 page (SALES-NX-CREDIT-PRINT)."""
    from app.features.crm.models.xero_credit_note import XeroCreditNote
    from app.features.crm.services.invoice_document import build_credit_note_document

    return _print_page(build_credit_note_document, XeroCreditNote, credit_note_id, "/api/crm/credit-notes/{}/pdf")
