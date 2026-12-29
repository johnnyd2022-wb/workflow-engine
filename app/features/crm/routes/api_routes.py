"""CRM JSON API routes — customers, invoices, notes, tasks, analytics, product mappings."""

import json
from datetime import date, timedelta
from io import BytesIO
from uuid import UUID

import requests
from flask import Blueprint, Response, abort, g, jsonify, request, send_file
from urllib3.exceptions import HTTPError as Urllib3HTTPError
from xero_python.exceptions import OpenApiException

from app.core.backend.idempotency import idempotent_write
from app.core.backend.tasks import (
    TaskError,
    assign_task_to_lane,
    create_lane,
    delete_lane,
    list_lanes,
    reorder_lanes,
    update_lane,
)
from app.core.db import db_session
from app.core.security.access_policy import has_permission
from app.core.security.permissions import requires_auth, requires_permission
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.routes.crm_payloads import (
    AssignLaneInput,
    AssignMatchingLineInput,
    BulkMappingsInput,
    ChannelSitesInput,
    ConfirmSitesInput,
    ContactImportInput,
    ContactSyncInput,
    ContactSyncSettingsInput,
    CreateMappingInput,
    CreateTaskInput,
    CreditedSaleInput,
    EditTaskInput,
    LineRefInput,
    NoReturnNoteInput,
    NoteInput,
    ReorderLanesInput,
    ServicePayload,
    TraceabilitySettingsInput,
    UpdateMappingInput,
)
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services.crm_service import CRMService
from app.features.crm.services.mapping_rules import MappingConflictError
from app.features.crm.services.xero_api_client import (
    XeroInsufficientScopeError,
    _extract_exception_error_message,
    _extract_status_code,
)
from app.features.crm.services.xero_oauth_service import XeroConnectionChangedError, XeroTokenExpiredError
from app.observability import get_logger
from app.utils.request_validation import InvalidInputError, query_text, read_json

api_bp = Blueprint("crm_api", __name__)
logger = get_logger(__name__)


def _crm_service() -> CRMService:
    return CRMService(db_session())


def _uuid_or_none(raw: str | None) -> UUID | None:
    """The UUID in a request-supplied string, or None when it is not one (the caller answers 400)."""
    if not isinstance(raw, str):
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def _integer_query(name: str, default: int, *, error_message: str | None = None) -> int:
    raw = query_text(name, default=str(default), max_length=24)
    try:
        return int(raw)
    except ValueError:
        raise InvalidInputError({name: error_message or f"{name} must be an integer"}) from None


def _page_args(default_page_size: int) -> tuple[int, int]:
    error_message = "page and page_size must be integers"
    page = max(1, _integer_query("page", 1, error_message=error_message))
    page_size = min(100, max(1, _integer_query("page_size", default_page_size, error_message=error_message)))
    if page > 20_000_000:
        raise InvalidInputError({"page": "page must be at most 20000000."})
    return page, page_size


@api_bp.errorhandler(InvalidInputError)
def invalid_crm_request(error):
    return error.response()


# ------------------------------------------------------------------
# Customers
# ------------------------------------------------------------------


@api_bp.route("/api/crm/customers/import-template", methods=["GET"])
@requires_auth
def customer_import_template():
    from app.features.crm.services.contact_import import template

    return Response(
        template(),
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="crm-customers-template.csv"'},
    )


@api_bp.route("/api/crm/customers/import", methods=["POST"])
@requires_auth
@requires_permission("sales.record")
def customer_import():
    from app.features.crm.services.contact_import import import_contacts

    if request.content_length and request.content_length > 1_200_000:
        return jsonify({"error": "Import text must be at most 1 MB"}), 413
    data = read_json(ContactImportInput)
    try:
        result = import_contacts(
            db_session(),
            UUID(g.org_id),
            data.text,
            data.format,
            commit=data.commit,
            actor_id=_actor(),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result), 200


@api_bp.route("/api/crm/customers", methods=["GET"])
@requires_auth
def list_customers():
    org_id = UUID(g.org_id)
    search = query_text("q") or None
    status = request.args.get("status") or None
    sort_by = request.args.get("sort_by", "name")
    sort_dir = request.args.get("sort_dir", "asc")
    page, page_size = _page_args(50)

    result = _crm_service().list_customers(
        org_id=org_id,
        search=search,
        status=status,
        sort_by=sort_by,
        sort_dir=sort_dir,
        page=page,
        page_size=page_size,
        missing_contact=request.args.get("missing_contact") == "1",
    )
    return jsonify(result), 200


@api_bp.route("/api/crm/customers/<contact_id>", methods=["GET"])
@requires_auth
def get_customer(contact_id: str):
    org_id = UUID(g.org_id)
    contact_uuid = _uuid_or_none(contact_id)
    if contact_uuid is None:
        return jsonify({"error": "Invalid customer ID"}), 400
    result = _crm_service().get_customer(contact_uuid, org_id)
    if not result:
        return jsonify({"error": "Customer not found"}), 404
    return jsonify(result), 200


# What a call to Xero raises when Xero refuses it or cannot be reached (RuntimeError is
# XeroAPIClient's own "no usable reply"). Anything else is a biz-e bug and stays a 500.
_XERO_CALL_ERRORS = (OpenApiException, requests.RequestException, Urllib3HTTPError, ConnectionError, RuntimeError)


def _xero_failure(exc: Exception, action: str):
    """The answer for a Xero call that failed, in words the page can show."""
    if isinstance(exc, XeroConnectionChangedError):
        return jsonify(
            {
                "error": "This is from a Xero organisation that isn't connected now. Open it in Xero instead.",
                "code": "earlier_xero_organisation",
            }
        ), 409
    if isinstance(exc, XeroInsufficientScopeError):
        return jsonify({"error": "xero_insufficient_scope", "message": str(exc), "action": "reconnect_xero"}), 401
    if isinstance(exc, XeroTokenExpiredError):
        return jsonify(
            {
                "error": "The Xero connection has expired. Reconnect Xero, then try again.",
                "code": "reconnect_required",
                "action": "reconnect_xero",
            }
        ), 401
    if isinstance(exc, ValueError):
        return jsonify({"error": str(exc)}), 400
    if not isinstance(exc, _XERO_CALL_ERRORS):
        raise exc
    refused = _extract_exception_error_message(exc)
    if refused and (_extract_status_code(exc) or 0) >= 500:
        # A 5xx that carries Xero's words is still Xero failing, not Xero refusing the request: the
        # caller can try again, and must not read it as something to correct.
        logger.warning("crm_xero_call_failed", action=action, org_id=g.org_id, error=refused)
        return jsonify({"error": f"Xero had a problem ({refused}). Try again in a moment."}), 502
    if refused:
        logger.warning("crm_xero_call_refused", action=action, org_id=g.org_id, error=refused)
        return jsonify({"error": f"Xero refused this: {refused}"}), 400
    logger.exception("crm_xero_call_failed", action=action, org_id=g.org_id)
    return jsonify({"error": "Xero could not be reached. Try again in a moment."}), 502


def _xero_outcome_unknown():
    return jsonify(
        {
            "error": (
                "This invoice was sent to Xero, but whether Xero made it is unknown, and that Xero "
                "organisation is no longer connected. Reconnect it and try again, or check it for the draft."
            ),
            "code": "xero_outcome_unknown",
        }
    ), 409


def _xero_connection_changed():
    return jsonify(
        {
            "error": "The connected Xero organisation just changed, so nothing was sent. Check it, then try again.",
            "code": "xero_connection_changed",
        }
    ), 409


def _xero_definitely_refused(exc: Exception) -> bool:
    """True only when a failed Xero create provably made nothing: our own checks (or Xero's per-invoice
    validation errors) refused it, or Xero answered with a definite 4xx. A 5xx, a timeout, a dropped
    connection, a 408/409/429 or anything unrecognised leaves the outcome unknown."""
    if isinstance(exc, (json.JSONDecodeError, UnicodeError, requests.RequestException)):
        return False  # ValueErrors too, but raised reading a reply that may describe a draft Xero made
    if isinstance(exc, (ValueError, XeroTokenExpiredError, XeroInsufficientScopeError)):
        return True
    code = _extract_status_code(exc) if isinstance(exc, OpenApiException) else None
    return code is not None and 400 <= code < 500 and code not in (408, 409, 425, 429)


def _contact_sync():
    from app.features.crm.services.contact_service import ContactSyncService

    return ContactSyncService(db_session())


def _actor() -> UUID | None:
    return UUID(g.user_id) if getattr(g, "user_id", None) else None


def _contact_response(contact, xero_state: dict, status: int = 200, **extra):
    from app.features.crm.services.crm_service import _serialise_contact

    return jsonify({"customer": _serialise_contact(contact), "xero_sync": xero_state, **extra}), status


@api_bp.route("/api/crm/customers", methods=["POST"])
@requires_auth
def create_customer():
    """Create a contact in biz-e. It goes to Xero now if its sync (or the Sales default) is on."""
    data = read_json(ServicePayload).model_dump()
    try:
        contact, state = _contact_sync().create_contact(UUID(g.org_id), data, actor_id=_actor())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return _contact_response(contact, state, 201)


@api_bp.route("/api/crm/customers/<contact_id>", methods=["PATCH"])
@requires_auth
def update_customer(contact_id: str):
    """Save edited contact details; a contact that syncs sends the changed ones to Xero."""
    from app.features.crm.services.contact_service import ContactNotFoundError

    contact_uuid = _uuid_or_none(contact_id)
    if contact_uuid is None:
        return jsonify({"error": "Invalid customer ID"}), 400
    data = read_json(ServicePayload).model_dump()
    try:
        contact, state, changed = _contact_sync().update_contact(UUID(g.org_id), contact_uuid, data, actor_id=_actor())
    except ContactNotFoundError:
        return jsonify({"error": "Customer not found"}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return _contact_response(contact, state, changed=sorted(changed))


@api_bp.route("/api/crm/customers/<contact_id>/xero-sync", methods=["PUT"])
@requires_auth
def set_customer_xero_sync(contact_id: str):
    """A biz-e contact's own Xero sync: true, false, or null to follow the Sales default."""
    from app.features.crm.services.contact_service import ContactNotFoundError

    contact_uuid = _uuid_or_none(contact_id)
    if contact_uuid is None:
        raise InvalidInputError({"contact_id": "Enter a valid contact ID."})
    data = read_json(ContactSyncInput)
    try:
        contact, state = _contact_sync().set_contact_sync(
            UUID(g.org_id), contact_uuid, data.sync_to_xero, actor_id=_actor()
        )
    except ContactNotFoundError:
        return jsonify({"error": "Customer not found"}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return _contact_response(contact, state)


@api_bp.route("/api/crm/customers/<contact_id>/xero-sync/retry", methods=["POST"])
@requires_auth
def retry_customer_xero_sync(contact_id: str):
    from app.features.crm.services.contact_service import ContactNotFoundError

    contact_uuid = _uuid_or_none(contact_id)
    if contact_uuid is None:
        return jsonify({"error": "Invalid customer ID"}), 400
    try:
        contact, state = _contact_sync().retry(UUID(g.org_id), contact_uuid, actor_id=_actor())
    except ContactNotFoundError:
        return jsonify({"error": "Customer not found"}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return _contact_response(contact, state)


@api_bp.route("/api/crm/contact-sync-settings", methods=["GET"])
@requires_auth
def get_contact_sync_settings():
    return jsonify(_contact_sync().settings(UUID(g.org_id))), 200


@api_bp.route("/api/crm/contact-sync-settings", methods=["PUT"])
@requires_auth
def update_contact_sync_settings():
    """The Sales default for contacts created in biz-e. Turning it on sends those not yet in Xero."""
    data = read_json(ContactSyncSettingsInput)
    result = _contact_sync().set_sync_default(UUID(g.org_id), data.sync_contacts_to_xero, actor_id=_actor())
    return jsonify(result), 200


# ------------------------------------------------------------------
# Invoices
# ------------------------------------------------------------------


@api_bp.route("/api/crm/customers/<contact_id>/invoices", methods=["GET"])
@requires_auth
def get_customer_invoices(contact_id: str):
    org_id = UUID(g.org_id)
    contact_uuid = _uuid_or_none(contact_id)
    if contact_uuid is None:
        return jsonify({"error": "Invalid customer ID"}), 400
    page, page_size = _page_args(25)
    result = _crm_service().get_customer_invoices(contact_uuid, org_id, page=page, page_size=page_size)
    return jsonify(result), 200


@api_bp.route("/api/crm/invoices", methods=["GET"])
@requires_auth
def get_org_invoices():
    org_id = UUID(g.org_id)
    kind = (request.args.get("kind") or "all").strip().lower()
    if kind not in {"all", "this_month", "outstanding"}:
        return jsonify({"error": "kind must be all, this_month or outstanding"}), 400
    page, page_size = _page_args(50)
    result = _crm_service().get_org_invoices(org_id, kind=kind, page=page, page_size=page_size)
    return jsonify(result), 200


@api_bp.route("/api/crm/returns/pending", methods=["GET"])
@requires_auth
def list_pending_returns():
    """Mapped credit-note lines that still need a physical-return decision."""
    from app.features.crm.services.credit_note_returns import pending

    page, page_size = _page_args(25)
    return jsonify(pending(db_session(), UUID(g.org_id), page=page, page_size=page_size)), 200


@api_bp.route("/api/crm/credit-notes/<credit_note_id>/lines/<line_id>/no-return", methods=["POST"])
@requires_auth
def record_credit_note_line_no_return(credit_note_id: str, line_id: str):
    """Record, without touching inventory, that a credited product did not come back."""
    from app.features.crm.services.credit_note_returns import ReturnDecisionConflictError, record_no_return

    note_uuid = _uuid_or_none(credit_note_id)
    line_uuid = _uuid_or_none(line_id)
    if note_uuid is None or line_uuid is None:
        return jsonify({"error": "Credit note line not found"}), 404
    note = read_json(NoReturnNoteInput).note
    try:
        record_no_return(db_session(), UUID(g.org_id), note_uuid, line_uuid, UUID(g.user_id), note)
        db_session().commit()
        return jsonify({"ok": True, "decision": "no_return"}), 200
    except LookupError as e:
        db_session().rollback()
        return jsonify({"error": str(e)}), 404
    except ReturnDecisionConflictError as e:
        db_session().rollback()
        return jsonify({"error": str(e)}), 409
    except ValueError as e:
        db_session().rollback()
        return jsonify({"error": str(e)}), 400


@api_bp.route("/api/crm/returns", methods=["GET"])
@requires_auth
def list_customer_returns():
    """GL-P01b: goods customers sent back, newest first."""
    from app.features.crm.services.sales_returns import recent, serialise

    contact_id = None
    if request.args.get("contact_id"):
        contact_id = _uuid_or_none(request.args.get("contact_id"))
        if contact_id is None:
            return jsonify({"returns": []}), 200
    rows = recent(db_session(), UUID(g.org_id), contact_id=contact_id)
    return jsonify({"returns": [serialise(r) for r in rows]}), 200


@api_bp.route("/api/crm/returns/places", methods=["GET"])
@requires_auth
def list_return_places():
    """GL-P01b: the stock areas a return can be received into, and whether each is in bond."""
    from app.core.db.models.site import Site
    from app.core.db.models.stock_location import StockLocation

    org_id = UUID(g.org_id)
    sites = {s.id: s.name for s in db_session().query(Site).filter(Site.org_id == org_id).all()}
    rows = (
        db_session()
        .query(StockLocation)
        .filter(StockLocation.org_id == org_id, StockLocation.is_active.is_(True))
        .order_by(StockLocation.name)
        .all()
    )
    places = [
        {
            "id": str(loc.id),
            "name": f"{sites[loc.site_id]} · {loc.name}" if len(sites) > 1 and loc.site_id in sites else loc.name,
            "in_bond": bool(loc.inside_licensed_area),
        }
        for loc in rows
    ]
    return jsonify({"places": places}), 200


@api_bp.route("/api/crm/invoices/search", methods=["GET"])
@requires_auth
def search_invoices():
    """biz-e and Xero sales invoices together, newest first, without their lines (the Invoices page)."""
    from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository

    status = (request.args.get("status") or "").strip().lower() or None
    source = (request.args.get("source") or "").strip().lower() or None
    if status is not None and status not in XeroInvoiceRepository.LIST_STATUSES:
        return jsonify({"error": "status must be draft, awaiting, overdue, paid or void"}), 400
    if source is not None and source not in {"bize", "xero"}:
        return jsonify({"error": "source must be bize or xero"}), 400
    page, page_size = _page_args(50)
    return jsonify(
        _crm_service().search_invoices(
            UUID(g.org_id),
            status=status,
            source=source,
            search=query_text("q") or None,
            page=page,
            page_size=page_size,
        )
    ), 200


@api_bp.route("/api/crm/invoices/<xero_invoice_id>/returnable", methods=["GET"])
@requires_auth
def list_returnable_sale_lines(xero_invoice_id: str):
    """GL-P01b: the sale lines on an invoice that goods could come back from."""
    from app.features.crm.services.sales_returns import returnable_sale_lines

    if not xero_invoice_id or len(xero_invoice_id) > 100:
        return jsonify({"lines": []}), 200
    return jsonify({"lines": returnable_sale_lines(db_session(), UUID(g.org_id), xero_invoice_id)}), 200


@api_bp.route("/api/crm/returns", methods=["POST"])
@requires_auth
@idempotent_write("customer_return")
def record_customer_return():
    """GL-P01b: record what physically came back. Only this moves stock; a credit note never does."""
    from app.features.crm.services.sales_returns import (
        ReturnConflictError,
        ReturnError,
        ReturnNeedsCustomerError,
        record_return,
        serialise,
    )

    data = read_json(ServicePayload).model_dump()
    ids = {}
    for key, missing in (
        ("credit_note_line_id", "Credit note line not found"),
        ("allocation_id", "Sale line not found"),
        ("location_id", "Stock area not found"),
        ("contact_id", "Customer not found"),
    ):
        ids[key] = None
        if data.get(key) not in (None, ""):
            ids[key] = _uuid_or_none(str(data.get(key)))
            if ids[key] is None:
                return jsonify({"error": missing}), 404
    try:
        raw_received_on = data.get("received_on")
        received_on = date.fromisoformat(str(raw_received_on)) if raw_received_on else sales_today()
    except ValueError:
        return jsonify({"error": "Received date must be YYYY-MM-DD"}), 400
    session = db_session()
    try:
        ret = record_return(
            session,
            g.current_org_id,
            UUID(g.user_id),
            condition=str(data.get("condition") or ""),
            quantity=data.get("quantity"),
            received_on=received_on,
            note=data.get("note") if isinstance(data.get("note"), str) else None,
            credit_note_line_id=ids["credit_note_line_id"],
            allocation_id=ids["allocation_id"],
            location_id=ids["location_id"],
            product_name=data.get("product_name") if isinstance(data.get("product_name"), str) else None,
            unit=data.get("unit") if isinstance(data.get("unit"), str) else None,
            contact_id=ids["contact_id"],
        )
        session.commit()
    except LookupError as e:
        session.rollback()
        return jsonify({"error": str(e)}), 404
    except ReturnNeedsCustomerError as e:
        session.rollback()
        return jsonify({"error": str(e), "needs_customer": True, "customer_choices": e.choices}), 409
    except ReturnConflictError as e:
        session.rollback()
        return jsonify({"error": str(e)}), 409
    except ReturnError as e:
        session.rollback()
        return jsonify({"error": str(e)}), 400
    return jsonify({"return": serialise(ret)}), 201


@api_bp.route("/api/crm/invoices/<invoice_id>/trace-items", methods=["GET"])
@requires_auth
def get_invoice_trace_items(invoice_id: str):
    """Resolve every labelled stock lot allocated to one tenant's invoice."""
    if len(invoice_id) > 128:
        return jsonify({"error": "Invalid invoice ID"}), 400
    org_id = UUID(g.org_id)
    session = db_session()
    invoice = (
        session.query(XeroInvoice)
        .filter(XeroInvoice.org_id == org_id, XeroInvoice.xero_invoice_id == invoice_id)
        .first()
    )
    if invoice is None:
        return jsonify({"error": "Invoice not found"}), 404
    allocations = (
        session.query(SalesFifoAllocation.inventory_item_id)
        .filter(SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.xero_invoice_id == invoice_id)
        .distinct()
        .all()
    )
    return jsonify(
        {
            "invoice_number": invoice.invoice_number or invoice.xero_invoice_id,
            "inventory_item_ids": sorted(str(row.inventory_item_id) for row in allocations),
        }
    ), 200


@api_bp.route("/api/crm/customers/<contact_id>/line-item-descriptions", methods=["GET"])
@requires_auth
def get_customer_line_item_descriptions(contact_id: str):
    org_id = UUID(g.org_id)
    contact_uuid = _uuid_or_none(contact_id)
    if contact_uuid is None:
        return jsonify({"error": "Invalid customer ID"}), 400
    options = _crm_service().get_customer_line_item_options(contact_uuid, org_id)
    return jsonify({"line_item_options": options}), 200


@api_bp.route("/api/crm/customers/<contact_id>/line-item-pricing", methods=["GET"])
@requires_auth
def get_customer_line_item_pricing(contact_id: str):
    org_id = UUID(g.org_id)
    contact_uuid = _uuid_or_none(contact_id)
    if contact_uuid is None:
        return jsonify({"error": "Invalid customer ID"}), 400
    description = (request.args.get("description") or "").strip() or None
    item_code = (request.args.get("item_code") or "").strip() or None
    pricing = _crm_service().get_customer_line_item_pricing(
        contact_uuid,
        org_id,
        description=description,
        item_code=item_code,
    )
    return jsonify({"line_item_pricing": pricing}), 200


@api_bp.route("/api/crm/customers/<contact_id>/invoice-defaults", methods=["GET"])
@requires_auth
def get_customer_invoice_defaults(contact_id: str):
    org_id = UUID(g.org_id)
    invoice_date_raw = (request.args.get("invoice_date") or "").strip()
    if not invoice_date_raw:
        return jsonify({"error": "invoice_date is required"}), 400
    try:
        invoice_date = date.fromisoformat(invoice_date_raw)
    except ValueError:
        return jsonify({"error": "invoice_date must be YYYY-MM-DD"}), 400
    try:
        due_date = _crm_service().suggest_invoice_due_date(
            UUID(contact_id), org_id, invoice_date, fetch_from_xero=getattr(g, "auth_via", None) != "mcp"
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"due_date": due_date.isoformat() if due_date else None}), 200


@api_bp.route("/api/crm/line-item-descriptions", methods=["GET"])
@requires_auth
def get_org_line_item_descriptions():
    org_id = UUID(g.org_id)
    options = _crm_service().get_org_line_item_options(org_id)
    return jsonify({"line_item_options": options}), 200


@api_bp.route("/api/crm/customers/<contact_id>/invoices", methods=["POST"])
@requires_auth
@idempotent_write("crm_invoice_create", required=True)
def create_customer_invoice(contact_id: str):
    """Create a draft invoice where the org issues invoices (founder decision 9): biz-e or Xero.

    Send ``destination`` (from ``GET /api/crm/invoice-destination``) so a change since the page opened
    is refused (409 ``invoice_destination_changed``), not issued somewhere unexpected. An org that chose
    to be asked each time must send it (400 ``invoice_destination_required``).

    A keyed Xero create whose outcome is unknown (Xero unreachable, the reply lost) holds its
    ``Idempotency-Key`` to Xero: a retry of it goes to Xero again with the same Xero idempotency key,
    whatever the destination is now, so Xero returns the draft it may already have made. It goes only to
    the Xero organisation it was first sent to: while another one is connected, or none is, the retry is
    409 ``xero_outcome_unknown`` and stays held. It is never
    issued in biz-e instead, and the key can't be reused for a different body. Only a definite refusal
    (our checks, or a Xero 4xx other than 408/409/425/429) releases the key; a Xero 5xx is a 502 to
    retry, never a 400 to correct. The invoice sheet sends one key per opened sheet.

    The ``Idempotency-Key`` header is required (400 ``idempotency_key_required`` without it, before any
    routing): a keyless retry after a lost Xero reply can't be recognised as a retry, so it could be
    issued in biz-e as a second invoice (!848 review, note 4504113618)."""
    from app.core.backend.idempotency import held_context, hold_receipt, receipt_token, release_hold
    from app.features.crm.services import invoice_routing

    org_id = UUID(g.org_id)
    contact_uuid = _uuid_or_none(contact_id)
    if contact_uuid is None:
        return jsonify({"error": "Customer not found"}), 404
    data = read_json(ServicePayload).model_dump()
    expected = data.pop("destination", None)
    held = held_context()
    tenant_id = invoice_routing.connected_tenant_id(db_session(), org_id)
    if held:
        # A retry of a create that may already be in Xero: bound to that Xero organisation, not
        # re-routed. Another organisation can't know about the first draft, so it would make a second.
        if tenant_id is None or tenant_id != held.get("xero_tenant_id"):
            return _xero_outcome_unknown()
        destination = invoice_routing.XERO
    else:
        try:
            destination = invoice_routing.check_create(
                db_session(), org_id, contact_uuid, expected, can_manage=_can_manage_sales()
            )
        except invoice_routing.DestinationError as exc:
            db_session().rollback()
            return jsonify(exc.body()), exc.status
    if destination == invoice_routing.BIZE:
        # Issued in biz-e: no Xero connection, or the org chose biz-e (decision 9).
        return _bize_invoice_call(
            lambda svc: _bize_invoice_body(svc.create_draft(org_id, contact_uuid, data, _actor())), 201
        )
    if tenant_id is None:  # connected between the two reads: not yet known which organisation
        return _xero_connection_changed()
    hold_receipt({"destination": invoice_routing.XERO, "xero_tenant_id": tenant_id})
    try:
        invoice = _crm_service().create_customer_invoice(
            contact_uuid, org_id, data, request_token=receipt_token(), expected_tenant_id=tenant_id
        )
    except XeroConnectionChangedError:
        # Raised before anything is sent, so this attempt made nothing. On a retry the first attempt's
        # outcome is still unknown, and its key stays held.
        release_hold()
        return _xero_outcome_unknown() if held else _xero_connection_changed()
    except Exception as e:  # noqa: BLE001 - every Xero failure gets an answer the page can show
        if _xero_definitely_refused(e):
            # Refused by our checks or by Xero itself: nothing was made, so the key is released.
            release_hold()
        # Anything else (a 5xx, a timeout, a lost reply, an unexpected error, which re-raises) leaves
        # the key held to Xero, and the answer says to try again.
        return _xero_failure(e, "create_invoice")
    return jsonify({"invoice": invoice}), 201


# --- invoices issued in biz-e (spec .agents/specs/sales_without_xero.md) ------------------------


def _bize_invoice_body(invoice) -> dict:
    from app.features.crm.models.xero_contact import XeroContact
    from app.features.crm.services.crm_service import _serialise_invoice
    from app.features.crm.services.mapping_rules import products_off

    session = db_session()
    name = None
    if invoice.contact_id is not None:
        name = (
            session.query(XeroContact.name)
            .filter(XeroContact.org_id == invoice.org_id, XeroContact.id == invoice.contact_id)
            .scalar()
        )
    return {
        "invoice": {
            **_serialise_invoice(invoice, with_line_items=True, db=session),
            "contact_name": name,
            "products_off": products_off(session, invoice),
            "sites_to_choose": _traceability().sites_to_choose(invoice.org_id, invoice)
            if invoice.status == "DRAFT"
            else [],
        }
    }


def _bize_invoice_call(action, status: int = 200):
    """Run one biz-e invoice action; its InvoiceError becomes the answer (404/409/400), rolled back."""
    from app.features.crm.services.bize_invoices import BizeInvoiceService, InvoiceError

    session = db_session()
    try:
        body = action(BizeInvoiceService(session))
    except InvoiceError as exc:
        session.rollback()
        code = getattr(exc, "code", None)
        return jsonify({"error": exc.message, **({"code": code} if code else {})}), exc.status
    except Exception:
        session.rollback()
        raise
    return jsonify(body), status


def _invoice_uuid(invoice_id: str) -> UUID | None:
    return _uuid_or_none(invoice_id)


@api_bp.route("/api/crm/invoices/<invoice_id>", methods=["GET"])
@requires_auth
def get_invoice(invoice_id: str):
    invoice_uuid = _invoice_uuid(invoice_id)
    if invoice_uuid is None:
        return jsonify({"error": "Invoice not found"}), 404
    org_id = UUID(g.org_id)
    invoice = (
        db_session()
        .query(XeroInvoice)
        .filter(XeroInvoice.org_id == org_id, XeroInvoice.id == invoice_uuid)
        .one_or_none()
    )
    if invoice is None:
        logger.warning("access_denied", org_id=str(org_id), ref_kind="invoice_id", ref_id=str(invoice_uuid))
        return jsonify({"error": "Invoice not found"}), 404
    return jsonify(_bize_invoice_body(invoice)), 200


@api_bp.route("/api/crm/invoices/<invoice_id>", methods=["PATCH"])
@requires_auth
@idempotent_write("crm_invoice_update")
def update_invoice(invoice_id: str):
    invoice_uuid = _invoice_uuid(invoice_id)
    if invoice_uuid is None:
        return jsonify({"error": "Invoice not found"}), 404
    data = read_json(ServicePayload).model_dump()
    org_id = UUID(g.org_id)
    can_approve = has_permission(g.current_user, "sales.invoice.approve")

    def action(svc):
        invoice, summary = svc.update(org_id, invoice_uuid, data, _actor(), can_approve=can_approve)
        return {**_bize_invoice_body(invoice), "matching": summary}

    return _bize_invoice_call(action)


@api_bp.route("/api/crm/invoices/<invoice_id>", methods=["DELETE"])
@requires_auth
def delete_invoice(invoice_id: str):
    invoice_uuid = _invoice_uuid(invoice_id)
    if invoice_uuid is None:
        return jsonify({"error": "Invoice not found"}), 404
    org_id = UUID(g.org_id)

    def action(svc):
        svc.delete_draft(org_id, invoice_uuid, _actor())
        return {"ok": True}

    return _bize_invoice_call(action)


@api_bp.route("/api/crm/invoices/<invoice_id>/approve", methods=["POST"])
@requires_auth
@idempotent_write("crm_invoice_approve")
def approve_invoice(invoice_id: str):
    """Number the draft and take its stock (GL-S01: an approved sale takes its stock, as in Xero).
    Needs sales.invoice.approve (founder decision 7)."""
    invoice_uuid = _invoice_uuid(invoice_id)
    if invoice_uuid is None:
        return jsonify({"error": "Invoice not found"}), 404
    # The body is optional: {"shown": {...}}, what the person agreed to (services/shown.py), and
    # {"ship_from": {line key: site id}}, the site each line in the draft's sites_to_choose leaves from.
    data = read_json(ServicePayload).model_dump() if request.get_data() else {}
    org_id = UUID(g.org_id)

    def action(svc):
        invoice, summary = svc.approve(
            org_id, invoice_uuid, _actor(), shown=data.get("shown"), ship_from=data.get("ship_from")
        )
        return {**_bize_invoice_body(invoice), "matching": summary}

    return _bize_invoice_call(action)


@api_bp.route("/api/crm/invoices/<invoice_id>/void", methods=["POST"])
@requires_auth
@idempotent_write("crm_invoice_void")
def void_invoice(invoice_id: str):
    invoice_uuid = _invoice_uuid(invoice_id)
    if invoice_uuid is None:
        return jsonify({"error": "Invoice not found"}), 404
    org_id = UUID(g.org_id)

    def action(svc):
        invoice, summary = svc.void(org_id, invoice_uuid, _actor())
        return {**_bize_invoice_body(invoice), "matching": summary}

    return _bize_invoice_call(action)


@api_bp.route("/api/crm/invoices/<invoice_id>/mark-paid", methods=["POST"])
@requires_auth
@idempotent_write("crm_invoice_mark_paid")
def mark_invoice_paid(invoice_id: str):
    """Founder decision 4: paid is marked by hand, confirmed, and the invoice is read-only after."""
    invoice_uuid = _invoice_uuid(invoice_id)
    if invoice_uuid is None:
        return jsonify({"error": "Invoice not found"}), 404
    data = read_json(ServicePayload).model_dump()
    org_id = UUID(g.org_id)
    return _bize_invoice_call(lambda svc: _bize_invoice_body(svc.mark_paid(org_id, invoice_uuid, data, _actor())))


@api_bp.route("/api/crm/invoice-settings", methods=["GET"])
@requires_auth
def get_invoice_settings():
    from app.features.crm.services.bize_invoices import BizeInvoiceService, serialise_settings

    org_id = UUID(g.org_id)
    return jsonify({"settings": serialise_settings(BizeInvoiceService(db_session()).settings(org_id))}), 200


@api_bp.route("/api/crm/invoice-settings", methods=["PUT"])
@requires_auth
def update_invoice_settings():
    from app.features.crm.services.bize_invoices import serialise_settings

    data = read_json(ServicePayload).model_dump()
    org_id = UUID(g.org_id)
    return _bize_invoice_call(lambda svc: {"settings": serialise_settings(svc.update_settings(org_id, data))})


def _can_manage_sales() -> bool:
    from app.core.security.access_policy import has_permission

    return has_permission(getattr(g, "current_user", None), "sales.manage")


@api_bp.route("/api/crm/invoice-destination", methods=["GET"])
@requires_auth
def get_invoice_destination():
    """Where new invoices are issued (Xero or biz-e), why, and the choices. With ``customer_id``,
    also whether that customer must be linked to a Xero contact first (founder decision 9)."""
    from app.features.crm.services import invoice_routing

    org_id = UUID(g.org_id)
    contact_uuid = None
    raw = (request.args.get("customer_id") or "").strip()
    if raw:
        contact_uuid = _uuid_or_none(raw)
        if contact_uuid is None:
            return jsonify({"error": "Customer not found"}), 404
    state = invoice_routing.describe(db_session(), org_id, contact_id=contact_uuid, can_manage=_can_manage_sales())
    if contact_uuid is not None and state.get("customer") is None:
        return jsonify({"error": "Customer not found"}), 404
    return jsonify({"destination": state}), 200


@api_bp.route("/api/crm/invoice-destination", methods=["PUT"])
@requires_auth
def update_invoice_destination():
    """Choose where new invoices are issued: ``{"issue_invoices_in": "xero" | "bize" | "ask" | null}`` (null is
    the default). Needs sales.manage. Existing invoices are never changed."""
    from app.features.crm.services import invoice_routing

    data = read_json(ServicePayload).model_dump()
    if "issue_invoices_in" not in data:
        return jsonify({"error": "issue_invoices_in is required"}), 400
    org_id = UUID(g.org_id)
    session = db_session()
    try:
        invoice_routing.set_preference(session, org_id, data.get("issue_invoices_in"), _actor())
    except invoice_routing.DestinationError as exc:
        session.rollback()
        return jsonify(exc.body()), exc.status
    return jsonify({"destination": invoice_routing.describe(session, org_id, can_manage=True)}), 200


# --- credit notes issued in biz-e (spec sales_without_xero, SALES-NX-CREDITS) -------------------


def _credit_note_body(note) -> dict:
    from app.features.crm.services.bize_credit_notes import serialise_credit_note

    return {"credit_note": serialise_credit_note(db_session(), note)}


def _credit_note_call(action, status: int = 200):
    """Run one biz-e credit-note action; its InvoiceError becomes the answer (404/409/400), rolled back."""
    from app.features.crm.services.bize_credit_notes import BizeCreditNoteService
    from app.features.crm.services.bize_invoices import InvoiceError

    session = db_session()
    try:
        body = action(BizeCreditNoteService(session))
    except InvoiceError as exc:
        session.rollback()
        code = getattr(exc, "code", None)
        return jsonify({"error": exc.message, **({"code": code} if code else {})}), exc.status
    except Exception:
        session.rollback()
        raise
    return jsonify(body), status


@api_bp.route("/api/crm/invoices/<invoice_id>/credit-notes", methods=["GET"])
@requires_auth
def list_invoice_credit_notes(invoice_id: str):
    from app.features.crm.services.bize_credit_notes import serialise_credit_note

    invoice_uuid = _invoice_uuid(invoice_id)
    if invoice_uuid is None:
        return jsonify({"error": "Invoice not found"}), 404
    org_id = UUID(g.org_id)
    return _credit_note_call(
        lambda svc: {
            "credit_notes": [serialise_credit_note(db_session(), n) for n in svc.for_invoice(org_id, invoice_uuid)]
        }
    )


@api_bp.route("/api/crm/invoices/<invoice_id>/credit-notes", methods=["POST"])
@requires_auth
@idempotent_write("crm_credit_note_create")
def create_invoice_credit_note(invoice_id: str):
    """Draft a credit note against a biz-e invoice. It counts nowhere until approved."""
    invoice_uuid = _invoice_uuid(invoice_id)
    if invoice_uuid is None:
        return jsonify({"error": "Invoice not found"}), 404
    data = read_json(ServicePayload).model_dump()
    org_id = UUID(g.org_id)
    return _credit_note_call(lambda svc: _credit_note_body(svc.create_draft(org_id, invoice_uuid, data, _actor())), 201)


@api_bp.route("/api/crm/credit-notes/<credit_note_id>", methods=["GET"])
@requires_auth
def get_credit_note(credit_note_id: str):
    note_uuid = _uuid_or_none(credit_note_id)
    if note_uuid is None:
        return jsonify({"error": "Credit note not found"}), 404
    org_id = UUID(g.org_id)
    return _credit_note_call(lambda svc: _credit_note_body(svc._note(org_id, note_uuid)))


@api_bp.route("/api/crm/credit-notes/<credit_note_id>", methods=["PATCH"])
@requires_auth
@idempotent_write("crm_credit_note_update")
def update_credit_note(credit_note_id: str):
    note_uuid = _uuid_or_none(credit_note_id)
    if note_uuid is None:
        return jsonify({"error": "Credit note not found"}), 404
    data = read_json(ServicePayload).model_dump()
    org_id = UUID(g.org_id)
    return _credit_note_call(lambda svc: _credit_note_body(svc.update_draft(org_id, note_uuid, data, _actor())))


@api_bp.route("/api/crm/credit-notes/<credit_note_id>", methods=["DELETE"])
@requires_auth
def delete_credit_note(credit_note_id: str):
    note_uuid = _uuid_or_none(credit_note_id)
    if note_uuid is None:
        return jsonify({"error": "Credit note not found"}), 404
    org_id = UUID(g.org_id)

    def action(svc):
        svc.delete_draft(org_id, note_uuid, _actor())
        return {"ok": True}

    return _credit_note_call(action)


@api_bp.route("/api/crm/credit-notes/<credit_note_id>/approve", methods=["POST"])
@requires_auth
@idempotent_write("crm_credit_note_approve")
def approve_credit_note(credit_note_id: str):
    """Number the draft (CN-) and take its credit off revenue; its product lines then wait in pending
    returns. Moves no stock. Needs sales.invoice.approve, as approving an invoice does (decision 7)."""
    note_uuid = _uuid_or_none(credit_note_id)
    if note_uuid is None:
        return jsonify({"error": "Credit note not found"}), 404
    # The body is optional: {"shown": {...}}, what the person agreed to (services/shown.py).
    shown = read_json(ServicePayload).model_dump().get("shown") if request.get_data() else None
    org_id = UUID(g.org_id)
    return _credit_note_call(lambda svc: _credit_note_body(svc.approve(org_id, note_uuid, _actor(), shown=shown)))


@api_bp.route("/api/crm/credit-notes/<credit_note_id>/void", methods=["POST"])
@requires_auth
@idempotent_write("crm_credit_note_void")
def void_credit_note(credit_note_id: str):
    note_uuid = _uuid_or_none(credit_note_id)
    if note_uuid is None:
        return jsonify({"error": "Credit note not found"}), 404
    org_id = UUID(g.org_id)
    return _credit_note_call(lambda svc: _credit_note_body(svc.void(org_id, note_uuid, _actor())))


# --- invoice items (spec sales_without_xero, decision 5, SALES-NX-ITEMS) ---------------------------


def _invoice_item_call(action, status: int = 200):
    """Run one invoice-item action; its InvoiceError becomes the answer (404/409/400), rolled back."""
    from app.features.crm.services.bize_invoices import InvoiceError
    from app.features.crm.services.invoice_items import InvoiceItemService

    session = db_session()
    try:
        body = action(InvoiceItemService(session))
    except InvoiceError as exc:
        session.rollback()
        code = getattr(exc, "code", None)
        return jsonify({"error": exc.message, **({"code": code} if code else {})}), exc.status
    except Exception:
        session.rollback()
        raise
    return jsonify(body), status


@api_bp.route("/api/crm/invoice-items", methods=["GET"])
@requires_auth
def list_invoice_items():
    """The org's invoice items, by code. ``?include_archived=1`` adds the archived ones."""
    include_archived = request.args.get("include_archived", "").lower() in {"1", "true", "yes"}
    org_id = UUID(g.org_id)
    return _invoice_item_call(lambda svc: {"items": svc.list(org_id, include_archived=include_archived)})


@api_bp.route("/api/crm/invoice-items", methods=["POST"])
@requires_auth
@idempotent_write("crm_invoice_item_create")
def create_invoice_item():
    data = read_json(ServicePayload).model_dump()
    org_id = UUID(g.org_id)
    return _invoice_item_call(lambda svc: {"item": svc.serialise(svc.create(org_id, data, _actor()))}, 201)


@api_bp.route("/api/crm/invoice-items/<item_id>", methods=["PATCH"])
@requires_auth
@idempotent_write("crm_invoice_item_update")
def update_invoice_item(item_id: str):
    item_uuid = _uuid_or_none(item_id)
    if item_uuid is None:
        return jsonify({"error": "Item not found"}), 404
    data = read_json(ServicePayload).model_dump()
    org_id = UUID(g.org_id)
    return _invoice_item_call(lambda svc: {"item": svc.serialise(svc.update(org_id, item_uuid, data, _actor()))})


@api_bp.route("/api/crm/invoice-items/<item_id>", methods=["DELETE"])
@requires_auth
def delete_invoice_item(item_id: str):
    """Delete an item no invoice has; an item on an invoice is archived instead (``archived: true``)."""
    item_uuid = _uuid_or_none(item_id)
    if item_uuid is None:
        return jsonify({"error": "Item not found"}), 404
    org_id = UUID(g.org_id)

    def action(svc):
        item, archived = svc.delete(org_id, item_uuid, _actor())
        return {"deleted": not archived, "archived": archived, "item": svc.serialise(item) if item else None}

    return _invoice_item_call(action)


@api_bp.route("/api/crm/invoice-settings/logo", methods=["GET"])
@requires_auth
def get_invoice_logo():
    """The org's invoice logo, served as the type its bytes were sniffed as (never guessed again)."""
    from app.features.crm.services.bize_invoices import BizeInvoiceService

    settings = BizeInvoiceService(db_session()).settings(UUID(g.org_id))
    if settings is None or not settings.logo or settings.logo_mime not in {"image/png", "image/jpeg"}:
        return jsonify({"error": "No logo"}), 404
    response = send_file(BytesIO(settings.logo), mimetype=settings.logo_mime, max_age=0)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Content-Disposition"] = "inline"
    return response


@api_bp.route("/api/crm/invoice-settings/logo", methods=["PUT"])
@requires_auth
def upload_invoice_logo():
    """AC15: PNG or JPEG, 512 KB at most, judged by its bytes. Sent as multipart field ``logo``."""
    from app.features.crm.services.bize_invoices import LOGO_MAX_BYTES, serialise_settings, set_logo

    # Refuse an oversized body before parsing it; the multipart wrapper adds a little on top.
    if request.content_length is not None and request.content_length > LOGO_MAX_BYTES + 16 * 1024:
        return jsonify({"error": "The logo must be 512 KB or smaller"}), 413
    upload = request.files.get("logo")
    if upload is None:
        return jsonify({"error": "Choose a PNG or JPEG file for the logo"}), 400
    content = upload.stream.read(LOGO_MAX_BYTES + 1)
    org_id = UUID(g.org_id)
    return _bize_invoice_call(lambda svc: {"settings": serialise_settings(set_logo(svc.db, org_id, content))})


@api_bp.route("/api/crm/invoice-settings/logo", methods=["DELETE"])
@requires_auth
def delete_invoice_logo():
    from app.features.crm.services.bize_invoices import clear_logo, serialise_settings

    org_id = UUID(g.org_id)
    return _bize_invoice_call(lambda svc: {"settings": serialise_settings(clear_logo(svc.db, org_id))})


def _bize_pdf(build, document_id: UUID, org_id: UUID, inline: bool):
    """One of this org's own documents as a PDF, drawn here (SALES-NX-PRINT); None when it isn't one."""
    from app.features.crm.services.bize_invoices import BizeInvoiceService, InvoiceNotFoundError
    from app.features.crm.services.invoice_pdf import render_invoice_pdf

    session = db_session()
    try:
        document = build(session, org_id, document_id)
    except InvoiceNotFoundError:
        return None
    settings = BizeInvoiceService(session).settings(org_id)
    pdf = render_invoice_pdf(document, settings.logo if settings is not None and document.has_logo else None)
    response = send_file(
        BytesIO(pdf), mimetype="application/pdf", as_attachment=not inline, download_name=document.filename
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _wants_inline() -> bool:
    return str(request.args.get("inline") or "").strip().lower() in {"1", "true", "yes"}


@api_bp.route("/api/crm/credit-notes/<credit_note_id>/pdf", methods=["GET"])
@requires_auth
def get_credit_note_pdf(credit_note_id: str):
    """A biz-e credit note as a PDF. One synced from Xero is Xero's document: 404."""
    from app.features.crm.services.invoice_document import build_credit_note_document

    note_uuid = _uuid_or_none(credit_note_id)
    if note_uuid is not None:
        response = _bize_pdf(build_credit_note_document, note_uuid, UUID(g.org_id), _wants_inline())
        if response is not None:
            return response
    return jsonify({"error": "Credit note not found"}), 404


def _invoice_exists(invoice_uuid: UUID, org_id: UUID) -> bool:
    """AC9: an unknown invoice, or another org's, is not found, never "bad request"."""
    from app.features.crm.models.xero_invoice import XeroInvoice

    found = (
        db_session().query(XeroInvoice.id).filter(XeroInvoice.org_id == org_id, XeroInvoice.id == invoice_uuid).first()
    )
    if found is None:
        logger.warning("access_denied", org_id=str(org_id), ref_kind="invoice_id", ref_id=str(invoice_uuid))
    return found is not None


@api_bp.route("/api/crm/invoices/<invoice_id>/pdf", methods=["GET"])
@requires_auth
def get_invoice_pdf(invoice_id: str):
    invoice_uuid = _invoice_uuid(invoice_id)
    if invoice_uuid is None:
        return jsonify({"error": "Invoice not found"}), 404
    from app.features.crm.services.invoice_document import build_invoice_document

    org_id = UUID(g.org_id)
    inline = _wants_inline()
    local = _bize_pdf(build_invoice_document, invoice_uuid, org_id, inline)
    if local is not None:
        return local
    if not _invoice_exists(invoice_uuid, org_id):
        return jsonify({"error": "Invoice not found"}), 404
    try:
        pdf_bytes, filename = _crm_service().get_invoice_pdf(invoice_uuid, org_id)
    except Exception as e:  # noqa: BLE001 - every Xero failure gets an answer the page can show
        return _xero_failure(e, "invoice_pdf")
    return send_file(
        BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=not inline,
        download_name=filename or "invoice.pdf",
    )


@api_bp.route("/api/crm/invoices/<invoice_id>/view-url", methods=["GET"])
@requires_auth
def get_invoice_view_url(invoice_id: str):
    invoice_uuid = _invoice_uuid(invoice_id)
    if invoice_uuid is None:
        return jsonify({"error": "Invoice not found"}), 404
    org_id = UUID(g.org_id)
    if not _invoice_exists(invoice_uuid, org_id):
        return jsonify({"error": "Invoice not found"}), 404
    try:
        view_url = _crm_service().get_invoice_view_url(invoice_uuid, org_id)
    except Exception as e:  # noqa: BLE001 - every Xero failure gets an answer the page can show
        return _xero_failure(e, "invoice_view_url")
    return jsonify({"view_url": view_url}), 200


@api_bp.route("/api/crm/customers/<contact_id>/analytics", methods=["GET"])
@requires_auth
def get_customer_analytics(contact_id: str):
    org_id = UUID(g.org_id)
    try:
        contact_uuid = UUID(contact_id)
    except ValueError:
        return jsonify({"error": "Invalid customer ID"}), 400
    start_date = None
    end_date = None
    start_raw = (request.args.get("start_date") or "").strip()
    end_raw = (request.args.get("end_date") or "").strip()
    if start_raw:
        try:
            start_date = date.fromisoformat(start_raw)
        except ValueError:
            return jsonify({"error": "start_date must be YYYY-MM-DD"}), 400
    if end_raw:
        try:
            end_date = date.fromisoformat(end_raw) + timedelta(days=1)
        except ValueError:
            return jsonify({"error": "end_date must be YYYY-MM-DD"}), 400
    data = _crm_service().get_customer_analytics(
        contact_uuid,
        org_id,
        start_date=start_date,
        end_date=end_date,
    )
    return jsonify(data), 200


# ------------------------------------------------------------------
# Notes
# ------------------------------------------------------------------


@api_bp.route("/api/crm/customers/<contact_id>/notes", methods=["POST"])
@requires_auth
def create_note(contact_id: str):
    org_id = UUID(g.org_id)
    content = read_json(NoteInput).content

    svc = _crm_service()
    try:
        note = svc.create_note(org_id, UUID(contact_id), content, UUID(g.user_id) if g.user_id else None)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"note": note}), 201


@api_bp.route("/api/crm/notes/<note_id>", methods=["PUT"])
@requires_auth
def update_note(note_id: str):
    org_id = UUID(g.org_id)
    content = read_json(NoteInput).content

    note_uuid = _uuid_or_none(note_id)
    if note_uuid is None:
        return jsonify({"error": "Invalid note ID"}), 400
    note = _crm_service().update_note(note_uuid, org_id, content)
    if not note:
        return jsonify({"error": "Note not found"}), 404
    return jsonify({"note": note}), 200


@api_bp.route("/api/crm/notes/<note_id>", methods=["DELETE"])
@requires_auth
def delete_note(note_id: str):
    org_id = UUID(g.org_id)
    note_uuid = _uuid_or_none(note_id)
    if note_uuid is None:
        return jsonify({"error": "Invalid note ID"}), 400
    ok = _crm_service().delete_note(note_uuid, org_id)
    if not ok:
        return jsonify({"error": "Note not found"}), 404
    return jsonify({"ok": True}), 200


# ------------------------------------------------------------------
# Tasks
# ------------------------------------------------------------------


@api_bp.route("/api/crm/tasks", methods=["GET"])
@requires_auth
def list_tasks():
    org_id = UUID(g.org_id)
    contact_id = request.args.get("contact_id")
    status = request.args.get("status")
    assigned_to = request.args.get("assigned_to")
    contact_uuid = _uuid_or_none(contact_id) if contact_id else None
    if contact_id and contact_uuid is None:
        return jsonify({"error": "contact_id must be a UUID"}), 400
    assigned_uuid = _uuid_or_none(assigned_to) if assigned_to else None
    if assigned_to and assigned_uuid is None:
        return jsonify({"error": "assigned_to must be a UUID"}), 400

    tasks = _crm_service().list_tasks(
        org_id=org_id,
        contact_id=contact_uuid,
        status=status or None,
        assigned_to=assigned_uuid,
    )
    return jsonify({"tasks": tasks}), 200


@api_bp.route("/api/crm/tasks", methods=["POST"])
@requires_auth
def create_task():
    org_id = UUID(g.org_id)
    data = read_json(CreateTaskInput).model_dump(mode="json", exclude_unset=True)
    if data.get("task_type") == "tasting":
        from app.features.compliant.service import nz_alcohol_active
        from app.features.tastings.routes.tasting_routes import _write
        from app.features.tastings.services import tasting_service

        if not nz_alcohol_active(db_session(), org_id):
            abort(404)
        if set(data) != {"task_type", "tasting"}:
            return jsonify(error="Supply tasting details with the task type"), 400
        try:
            response = _write(tasting_service.save_event, data["tasting"])
        except tasting_service.TastingError as exc:
            db_session().rollback()
            return jsonify(error=str(exc)), exc.status
        event = response.get_json()["tasting"]
        from app.features.crm.services.crm_service import _serialise_task

        row = _crm_service().task_repo.get_by_id(UUID(event["task_id"]), org_id)
        return jsonify(task=_serialise_task(row, db=db_session()), tasting=event), 201
    if not data.get("title"):
        raise InvalidInputError({"title": "Enter a task title."})

    try:
        task = _crm_service().create_task(org_id, data, UUID(g.user_id) if g.user_id else None)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"task": task}), 201


@api_bp.route("/api/crm/tasks/<task_id>", methods=["GET"])
@requires_auth
def get_task(task_id: str):
    from app.features.crm.models.crm_task import CRMTask
    from app.features.crm.repositories.crm_task_repo import visible_task_filter
    from app.features.crm.services.crm_service import _serialise_task

    task_uuid = _uuid_or_none(task_id)
    if task_uuid is None:
        return jsonify(error="Invalid task ID"), 400
    db = db_session()
    task = (
        db.query(CRMTask)
        .filter(CRMTask.org_id == g.current_org_id, CRMTask.id == task_uuid, visible_task_filter(db, g.current_org_id))
        .first()
    )
    if task is None:
        abort(404)
    return jsonify(task=_serialise_task(task, db=db))


@api_bp.route("/api/crm/tasks/<task_id>", methods=["PUT"])
@requires_auth
def update_task(task_id: str):
    org_id = UUID(g.org_id)
    data = read_json(EditTaskInput).model_dump(mode="json", exclude_unset=True)
    if "title" in data and data["title"] is None:
        raise InvalidInputError({"title": "This field cannot be null."})
    try:
        task = _crm_service().update_task(UUID(task_id), org_id, data)
    except InvalidInputError:
        raise
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not task:
        return jsonify({"error": "Task not found"}), 404
    return jsonify({"task": task}), 200


@api_bp.route("/api/crm/tasks/<task_id>", methods=["DELETE"])
@requires_auth
def delete_task(task_id: str):
    org_id = UUID(g.org_id)
    task_uuid = _uuid_or_none(task_id)
    if task_uuid is None:
        return jsonify({"error": "Invalid task ID"}), 400
    try:
        ok = _crm_service().delete_task(task_uuid, org_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    if not ok:
        return jsonify({"error": "Task not found"}), 404
    return jsonify({"ok": True}), 200


# ------------------------------------------------------------------
# Durable CRM board lanes
# ------------------------------------------------------------------


@api_bp.route("/api/crm/tasks/lanes", methods=["GET"])
@requires_auth
def list_task_lanes():
    return jsonify({"lanes": list_lanes(db_session(), UUID(g.org_id), "crm")}), 200


@api_bp.route("/api/crm/tasks/lanes", methods=["POST"])
@requires_auth
def create_task_lane():
    data = read_json(ServicePayload).model_dump()
    try:
        lane = create_lane(
            db_session(),
            UUID(g.org_id),
            "crm",
            UUID(g.user_id) if g.user_id else None,
            data,
        )
        return jsonify({"lane": lane}), 201
    except TaskError as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/api/crm/tasks/lanes/<lane_id>", methods=["PUT"])
@requires_auth
def update_task_lane(lane_id: str):
    data = read_json(ServicePayload).model_dump()
    try:
        lane = update_lane(db_session(), UUID(g.org_id), "crm", UUID(lane_id), data)
        if lane is None:
            return jsonify({"error": "Lane not found"}), 404
        return jsonify({"lane": lane}), 200
    except (TaskError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/api/crm/tasks/lanes/order", methods=["PUT"])
@requires_auth
def reorder_task_lanes():
    data = read_json(ReorderLanesInput)
    try:
        lanes = reorder_lanes(db_session(), UUID(g.org_id), "crm", data.lane_ids)
        return jsonify({"lanes": lanes}), 200
    except (TaskError, ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/api/crm/tasks/lanes/<lane_id>", methods=["DELETE"])
@requires_auth
def delete_task_lane(lane_id: str):
    try:
        if not delete_lane(db_session(), UUID(g.org_id), "crm", UUID(lane_id)):
            return jsonify({"error": "Lane not found"}), 404
        return jsonify({"ok": True}), 200
    except ValueError:
        return jsonify({"error": "lane_id must be a UUID"}), 400


@api_bp.route("/api/crm/tasks/<task_id>/lane", methods=["PUT"])
@requires_auth
def assign_task_lane(task_id: str):
    data = read_json(AssignLaneInput)
    try:
        lane_id = data.lane_id if isinstance(data.lane_id, UUID) else None
        task = assign_task_to_lane(db_session(), UUID(g.org_id), "crm", UUID(task_id), lane_id)
        if task is None:
            return jsonify({"error": "Task not found"}), 404
        return jsonify({"task": task}), 200
    except (TaskError, ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


# ------------------------------------------------------------------
# Excise from sales (NZ Alcohol orgs only)
# ------------------------------------------------------------------


def _excise_guard():
    from app.features.compliant.service import nz_alcohol_active

    if not nz_alcohol_active(db_session(), g.org_id):
        return jsonify({"error": "Not found"}), 404
    return None


@api_bp.route("/api/crm/excise/months", methods=["GET"])
@requires_auth
def excise_months():
    from app.features.compliant.modules.nz_alcohol import sales_excise

    if (denied := _excise_guard()) is not None:
        return denied
    org_id = UUID(g.org_id)
    return jsonify(
        {
            "months": sales_excise.months(db_session(), org_id, today=sales_today()),
            "sources": sales_excise._sources(db_session(), org_id),
            "rates_source": sales_excise.rates_source(),
        }
    ), 200


@api_bp.route("/api/crm/excise", methods=["GET"])
@requires_auth
def excise_month():
    from app.features.compliant.modules.nz_alcohol import sales_excise

    if (denied := _excise_guard()) is not None:
        return denied
    today = sales_today()
    try:
        start = sales_excise.parse_month(request.args.get("month") or today.strftime("%Y-%m"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"report": sales_excise.month_report(db_session(), UUID(g.org_id), start, today=today)}), 200


# ------------------------------------------------------------------
# Analytics
# ------------------------------------------------------------------


def _private(response):
    """Per-org data served from be-cache: never stored by Cloudflare or any shared cache (spec
    .agents/specs/be-cache.md, "edge caching"; review L6 of MR !782)."""
    response.headers["Cache-Control"] = "private, no-store"
    return response


@api_bp.route("/api/crm/analytics/monthly-sales", methods=["GET"])
@requires_auth
def monthly_sales():
    org_id = UUID(g.org_id)
    months = min(24, max(1, _integer_query("months", 12)))
    data = _crm_service().monthly_sales(org_id, months=months)
    return _private(jsonify({"monthly_sales": data})), 200


@api_bp.route("/api/crm/analytics/customer-breakdown", methods=["GET"])
@requires_auth
def customer_breakdown():
    org_id = UUID(g.org_id)
    top_n = min(50, max(1, _integer_query("top_n", 20)))
    service = _crm_service()
    data = service.customer_breakdown(org_id, top_n=top_n)
    # Ex GST in the base currency (X1); ``revenue`` counts the documents it couldn't add.
    revenue = service.invoice_repo.revenue_basis(org_id)
    return jsonify({"customer_breakdown": data, "customers": data, "revenue": revenue}), 200


@api_bp.route("/api/crm/analytics/rankings", methods=["GET"])
@requires_auth
def rankings():
    org_id = UUID(g.org_id)
    entity = (request.args.get("entity") or "customers").strip().lower()
    if entity not in {"customers", "products", "customers_by_product"}:
        return jsonify({"error": "entity must be customers, products or customers_by_product"}), 400

    direction = (request.args.get("direction") or "top").strip().lower()
    if direction not in {"top", "bottom"}:
        return jsonify({"error": "direction must be top or bottom"}), 400

    limit = min(50, max(1, _integer_query("limit", 10)))
    months = request.args.get("months")
    period_n = request.args.get("period_n")
    period_unit = query_text("period_unit", default="months", max_length=8).lower()
    if period_unit not in {"days", "weeks", "months", "years"}:
        raise InvalidInputError({"period_unit": "Choose days, weeks, months or years."})
    start_month = (request.args.get("start_month") or "").strip()
    end_month = (request.args.get("end_month") or "").strip()
    start_date_raw = (request.args.get("start_date") or "").strip()
    end_date_raw = (request.args.get("end_date") or "").strip()

    start_date = None
    end_date = None

    if period_n:
        n = min(3650, max(1, _integer_query("period_n", 12)))
        today = sales_today()
        # Inclusive "last n <unit>" window ending today.
        end_date = today + timedelta(days=1)
        if period_unit == "days":
            start_date = today - timedelta(days=n - 1)
        elif period_unit == "weeks":
            start_date = today - timedelta(days=(n * 7) - 1)
        elif period_unit == "years":
            if n * 365 > today.toordinal():
                raise InvalidInputError({"period_n": "The period starts before the earliest date."})
            start_date = today - timedelta(days=(n * 365) - 1)
        else:
            # default: months
            current_month_start = today.replace(day=1)
            y = current_month_start.year
            mm = current_month_start.month - (n - 1)
            while mm <= 0:
                y -= 1
                mm += 12
            start_date = date(y, mm, 1)
            if current_month_start.month == 12:
                end_date = date(current_month_start.year + 1, 1, 1)
            else:
                end_date = date(current_month_start.year, current_month_start.month + 1, 1)
    elif start_date_raw:
        try:
            start_date = date.fromisoformat(start_date_raw)
        except ValueError:
            return jsonify({"error": "start_date must be YYYY-MM-DD"}), 400
        if end_date_raw:
            try:
                end_date = date.fromisoformat(end_date_raw) + timedelta(days=1)
            except (ValueError, OverflowError):
                raise InvalidInputError(
                    {"end_date": "end_date must be a supported date in YYYY-MM-DD format"}
                ) from None
    elif months:
        m = min(36, max(1, _integer_query("months", 12)))
        today = sales_today()
        current_month_start = today.replace(day=1)
        y = current_month_start.year
        mm = current_month_start.month - (m - 1)
        while mm <= 0:
            y -= 1
            mm += 12
        start_date = date(y, mm, 1)
        if current_month_start.month == 12:
            end_date = date(current_month_start.year + 1, 1, 1)
        else:
            end_date = date(current_month_start.year, current_month_start.month + 1, 1)
    elif start_month:
        try:
            y, m = start_month.split("-")
            start_date = date(int(y), int(m), 1)
        except Exception:
            return jsonify({"error": "start_month must be YYYY-MM"}), 400
        if end_month:
            try:
                y2, m2 = end_month.split("-")
                end_base = date(int(y2), int(m2), 1)
                if end_base.month == 12:
                    end_date = date(end_base.year + 1, 1, 1)
                else:
                    end_date = date(end_base.year, end_base.month + 1, 1)
            except Exception:
                return jsonify({"error": "end_month must be YYYY-MM"}), 400

    service = _crm_service()
    data = service.rankings(
        org_id,
        entity=entity,
        direction=direction,
        limit=limit,
        start_date=start_date,
        end_date=end_date,
    )
    # Ex GST in the base currency (X1); ``revenue`` counts the documents the rankings couldn't add.
    revenue = service.invoice_repo.revenue_basis(org_id, start_date, end_date)
    return jsonify({"rankings": data, "revenue": revenue}), 200


@api_bp.route("/api/crm/analytics/product-sales-by-store", methods=["GET"])
@requires_auth
def product_sales_by_store():
    """Mapped product units by customer/store for an inclusive invoice-date window."""
    try:
        start_date = date.fromisoformat(request.args["start_date"])
        end_inclusive = date.fromisoformat(request.args["end_date"])
        end_date = end_inclusive + timedelta(days=1)
    except (KeyError, ValueError, OverflowError):
        return jsonify({"error": "start_date and end_date must be YYYY-MM-DD"}), 400
    if start_date > end_inclusive:
        return jsonify({"error": "start_date must be on or before end_date"}), 400
    data = _crm_service().product_sales_by_store(UUID(g.org_id), start_date, end_date)
    return jsonify(data), 200


@api_bp.route("/api/crm/analytics/churn-risk", methods=["GET"])
@requires_auth
def churn_risk():
    org_id = UUID(g.org_id)
    data = _crm_service().churn_risk(org_id)
    return jsonify({"churn_risk": data, "customers": data}), 200


@api_bp.route("/api/crm/analytics/customer-contact", methods=["GET"])
@requires_auth
def customer_contact():
    return jsonify(_crm_service().customer_contact(UUID(g.org_id))), 200


@api_bp.route("/api/crm/overview", methods=["GET"])
@requires_auth
def crm_overview():
    org_id = UUID(g.org_id)
    return _private(jsonify(_crm_service().get_overview(org_id))), 200


@api_bp.route("/api/crm/traceability-config", methods=["GET"])
@requires_auth
def get_traceability_config():
    org_id = UUID(g.org_id)
    return jsonify(_crm_service().get_traceability_config(org_id)), 200


@api_bp.route("/api/crm/traceability-config", methods=["PUT"])
@requires_auth
def update_traceability_config():
    from app.features.crm.services.crm_service import MatchingModeChangeError

    org_id = UUID(g.org_id)
    data = read_json(TraceabilitySettingsInput).model_dump(mode="json", exclude_unset=True)
    # SALES-PERM: the matching mode decides whether waiting sales take stock. Switching it
    # (say manual -> fifo) makes the next sync consume the whole waiting backlog, the same
    # effect as /matching/run, so changing it needs inventory.adjust beside sales.manage. The
    # service checks it under a lock, in the transaction that writes (no read-then-write race).
    may_change_mode = has_permission(getattr(g, "current_user", None), "inventory.adjust")
    try:
        updated = _crm_service().update_traceability_config(org_id, data, may_change_mode=may_change_mode)
    except MatchingModeChangeError:
        db_session.rollback()
        logger.warning("access_denied", reason="matching_mode_needs_inventory_adjust", path=request.path)
        return jsonify(
            {
                "error": "Changing how sales are matched changes stock, so it needs permission to adjust stock.",
                "code": "permission_denied",
            }
        ), 403
    except ValueError as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 400
    return jsonify(updated), 200


@api_bp.route("/api/crm/channel-sites", methods=["GET"])
@requires_auth
def get_sales_channel_sites():
    """Which site each Xero tracking option ships from (plan 7.1f)."""
    from app.features.crm.services import ship_from

    return jsonify(ship_from.overview(db_session(), UUID(g.org_id))), 200


# Which site a waiting sale takes stock from, so it needs inventory.adjust beside sales.manage, like the matching mode.
@api_bp.route("/api/crm/channel-sites", methods=["PUT"])
@requires_auth
@requires_permission("inventory.adjust")
def update_sales_channel_sites():
    from sqlalchemy.exc import IntegrityError

    from app.core.utils.log_action import log_action
    from app.features.crm.services import ship_from

    data = read_json(ChannelSitesInput)
    org_id = UUID(g.org_id)
    wanted = {channel.option_id: channel.site_id for channel in data.channels}
    try:
        changes = ship_from.save(db_session(), org_id, wanted)
        db_session.commit()
    except (ValueError, IntegrityError) as error:
        db_session.rollback()
        message = "Someone else changed these at the same time. Reload and try again"
        return jsonify({"error": str(error) if isinstance(error, ValueError) else message}), 400
    if changes:
        log_action("sales_channel_sites_changed", "sales_channel_site", metadata={"changes": changes})
    return jsonify(ship_from.overview(db_session(), org_id)), 200


# ------------------------------------------------------------------
# Sales-to-batch matching (plan 1.1): hybrid review and manual assignment
# ------------------------------------------------------------------


def _traceability():
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    return SalesTraceabilityService(db_session)


@api_bp.route("/api/crm/matching", methods=["GET"])
@requires_auth
def get_matching_queue():
    return jsonify(_traceability().review_queue(UUID(g.org_id))), 200


@api_bp.route("/api/crm/matching/candidates", methods=["GET"])
@requires_auth
def get_matching_candidates():
    # Batches of one product in stock, oldest first, for the owner to pick. The product is the
    # workflow output its batches were made from (source_output_id), never a name: two workflows
    # can make products with one name (wb NAMEID-FIFO).
    output_id = _uuid_or_none((request.args.get("source_output_id") or "").strip())
    if output_id is None:
        return jsonify({"error": "source_output_id is required"}), 400
    try:
        # For one sale line, its batches also offer the units choosing again frees (Change batch).
        batches = _traceability().lot_candidates(
            UUID(g.org_id),
            output_id,
            site_id=request.args.get("site_id"),
            invoice_id=(request.args.get("invoice_id") or "").strip() or None,
            line_key=(request.args.get("line_key") or "").strip() or None,
        )
    except ValueError as error:
        db_session.rollback()
        return jsonify({"error": str(error)}), 400
    return jsonify({"batches": batches}), 200


def _line_ref(data):
    invoice_id = str(data.get("invoice_id") or "").strip()
    line_key = str(data.get("line_key") or "").strip()
    if not invoice_id or not line_key:
        raise ValueError("invoice_id and line_key are required")
    return invoice_id, line_key


@api_bp.route("/api/crm/matching/confirm", methods=["POST"])
@requires_auth
def confirm_matching_line():
    data = read_json(LineRefInput)
    try:
        invoice_id, line_key = data.invoice_id, data.line_key
        count = _traceability().confirm_line(UUID(g.org_id), invoice_id, line_key)
        db_session.commit()
    except ValueError as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 400
    return jsonify({"confirmed": count}), 200


# /assign and /run decrement (or put back) finished-product stock, which the policy reserves for
# inventory.adjust; the table can't ask for that beside sales.record, so the routes do.
@api_bp.route("/api/crm/matching/assign", methods=["POST"])
@requires_auth
@requires_permission("inventory.adjust")
def assign_matching_line():
    from app.features.crm.services import bize_invoices
    from app.features.crm.services.sales_traceability_service import ReturnedSaleLineError, SaleLinesChangedError
    from app.features.xero_sync.services.org_lock import take_org_transaction_lock

    data = read_json(AssignMatchingLineInput).model_dump(mode="json", exclude_unset=True)
    # Under the org's sync lock, as approving, editing and voiding a biz-e invoice and a sync's own
    # matching are: the sale can't be voided, edited or re-matched while its batches are chosen.
    if not take_org_transaction_lock(db_session(), UUID(g.org_id), bize_invoices.SYNC_LOCK_WAIT_MS):
        db_session.rollback()
        return jsonify({"error": "A sync is running, try again in a moment"}), 409
    try:
        invoice_id, line_key = _line_ref(data)
        created = _traceability().assign_line(
            UUID(g.org_id), invoice_id, line_key, data.get("picks") or [], site_id=data.get("site_id")
        )
        db_session.commit()
    except (
        ReturnedSaleLineError,
        SaleLinesChangedError,
    ) as e:  # a returned biz-e line, or a line another writer changed meanwhile (retryable)
        db_session.rollback()
        return jsonify({"error": str(e)}), 409
    except ValueError as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 400
    return jsonify({"assigned": len(created), "presold": any(a.presold for a in created)}), 200


# The answer decides what comes off stock, so it needs what choosing a batch does.
@api_bp.route("/api/crm/matching/credited", methods=["POST"])
@requires_auth
@requires_permission("inventory.adjust")
def answer_credited_sale():
    """Say whether a sale credited before it took any stock went out, and match it accordingly."""
    from app.core.utils.log_action import log_action
    from app.features.crm.services import bize_invoices
    from app.features.crm.services.sales_traceability_service import ReturnedSaleLineError, SaleLinesChangedError
    from app.features.xero_sync.services.org_lock import take_org_transaction_lock

    data = read_json(CreditedSaleInput)
    # Under the org's sync lock, as choosing a batch is: a sync can't match the sale meanwhile.
    if not take_org_transaction_lock(db_session(), UUID(g.org_id), bize_invoices.SYNC_LOCK_WAIT_MS):
        db_session.rollback()
        return jsonify({"error": "A sync is running, try again in a moment"}), 409
    try:
        summary = _traceability().answer_credited(
            UUID(g.org_id),
            data.invoice_id,
            data.line_key,
            went_out=data.went_out,
            user_id=UUID(g.user_id) if g.user_id else None,
        )
        db_session.commit()
    except (ReturnedSaleLineError, SaleLinesChangedError) as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 409
    except ValueError as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 400
    log_action(
        "credited_sale_answered",
        "sale_line",
        metadata={"invoice_id": data.invoice_id, "line_key": data.line_key, "went_out": data.went_out},
    )
    return jsonify({"summary": summary}), 200


# Takes stock from the site named, so it needs what choosing a batch does.
@api_bp.route("/api/crm/matching/sites", methods=["POST"])
@requires_auth
@requires_permission("inventory.adjust")
def confirm_matching_sites():
    """Say which site each waiting line of a sale ships from, when more than one has stock, and take it."""
    from app.core.utils.log_action import log_action
    from app.features.crm.services import bize_invoices
    from app.features.crm.services.sales_traceability_service import ReturnedSaleLineError, SaleLinesChangedError
    from app.features.xero_sync.services.org_lock import take_org_transaction_lock

    data = read_json(ConfirmSitesInput)
    chosen = {line.line_key: line.site_id for line in data.lines}
    # Under the org's sync lock, as choosing a batch is: a sync can't match the sale meanwhile.
    if not take_org_transaction_lock(db_session(), UUID(g.org_id), bize_invoices.SYNC_LOCK_WAIT_MS):
        db_session.rollback()
        return jsonify({"error": "A sync is running, try again in a moment"}), 409
    try:
        summary = _traceability().confirm_sites(UUID(g.org_id), data.invoice_id, chosen)
        db_session.commit()
    except (ReturnedSaleLineError, SaleLinesChangedError) as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 409
    except ValueError as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 400
    log_action(
        "sale_sites_confirmed",
        "sale",
        metadata={"invoice_id": data.invoice_id, "sites": {key: str(site) for key, site in chosen.items()}},
    )
    return jsonify({"summary": summary}), 200


@api_bp.route("/api/crm/matching/run", methods=["POST"])
@requires_auth
@requires_permission("inventory.adjust")
def run_matching():
    """Re-run matching now (e.g. after changing the matching mode)."""
    from sqlalchemy.exc import DBAPIError

    from app.core.db import engine
    from app.features.crm.services.sales_traceability_service import what_was_saved
    from app.features.xero_sync.services.org_lock import org_lock

    # Under the org's sync lock, as a sync's own reconcile and a biz-e authorise are: two matching
    # runs must never both see a line as unmatched and take its stock twice. Held for the whole run,
    # which saves each invoice as it goes so nobody else's stock change waits for the rest.
    org_id = UUID(g.org_id)
    db_session.commit()  # no transaction of ours stays open while this waits
    answer = None
    try:
        with org_lock(engine, org_id, wait_ms=5000) as taken:
            if not taken:
                return jsonify({"error": "A sync is running, try again in a moment"}), 409
            matching = _traceability()
            try:
                answer = jsonify({"summary": matching.reconcile_org(org_id, commit=True)}), 200
            except Exception:
                db_session.rollback()
                logger.exception("sales_matching_run_failed", org_id=g.org_id)
                kept = what_was_saved(matching.saved or {})
                error = f"Matching stopped before it finished. {kept}. Re-run matching to do the rest."
                answer = jsonify({"error": error}), 500
    except DBAPIError:
        if answer is None:
            raise
        # What it matched is saved, and the lock went with its connection: only letting go of it failed.
        logger.exception("sales_matching_lock_release_failed", org_id=g.org_id)
    return answer


# ------------------------------------------------------------------
# Product Mappings
# ------------------------------------------------------------------


@api_bp.route("/api/crm/product-mappings", methods=["GET"])
@requires_auth
def list_mappings():
    org_id = UUID(g.org_id)
    mappings = _crm_service().list_mappings(org_id)
    return jsonify({"product_mappings": mappings}), 200


@api_bp.route("/api/crm/product-mappings/suggestions", methods=["GET"])
@requires_auth
def list_mapping_suggestions():
    """Xero codes no mapping matches yet that are also the code of an invoice item, with its product."""
    return jsonify({"suggestions": _crm_service().mapping_suggestions(UUID(g.org_id))}), 200


@api_bp.route("/api/crm/final-products", methods=["GET"])
@requires_auth
def list_final_products():
    org_id = UUID(g.org_id)
    rows = _crm_service().list_final_products(org_id)
    return jsonify({"final_products": rows}), 200


@api_bp.route("/api/crm/product-mappings", methods=["POST"])
@requires_auth
def create_mapping():
    org_id = UUID(g.org_id)
    data = read_json(CreateMappingInput).model_dump(mode="json", exclude_unset=True)

    try:
        mapping = _crm_service().create_mapping(org_id, data, UUID(g.user_id) if g.user_id else None)
        return jsonify({"product_mapping": mapping}), 201
    except MappingConflictError as e:
        db_session().rollback()
        return jsonify({"error": str(e), "code": "mapping_conflict"}), 409
    except ValueError as e:
        if "already exists" in str(e).lower():
            return jsonify({"error": "This mapping already exists"}), 409
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        if "unique" in str(e).lower():
            return jsonify({"error": "This mapping already exists"}), 409
        try:
            db_session().rollback()
        except Exception:
            pass
        raise


@api_bp.route("/api/crm/product-mappings/bulk", methods=["POST"])
@requires_auth
def create_mappings_bulk():
    org_id = UUID(g.org_id)
    data = read_json(BulkMappingsInput).model_dump(mode="json", exclude_unset=True)
    try:
        mappings = _crm_service().create_mappings(org_id, data.get("mappings"), UUID(g.user_id) if g.user_id else None)
        return jsonify({"product_mappings": mappings}), 201
    except MappingConflictError as e:
        db_session().rollback()
        return jsonify({"error": str(e), "code": "mapping_conflict"}), 409
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception:
        try:
            db_session().rollback()
        except Exception:
            pass
        raise


@api_bp.route("/api/crm/product-mappings/<mapping_id>", methods=["PUT"])
@requires_auth
def update_mapping(mapping_id: str):
    org_id = UUID(g.org_id)
    mapping_uuid = _uuid_or_none(mapping_id)
    if mapping_uuid is None:
        return jsonify({"error": "Invalid mapping ID"}), 400
    data = read_json(UpdateMappingInput).model_dump(mode="json", exclude_unset=True)
    if "biz_e_product_name" in data and data["biz_e_product_name"] is None:
        raise InvalidInputError({"biz_e_product_name": "This field cannot be null."})
    if "xero_description_pattern" in data and data["xero_description_pattern"] is None:
        raise InvalidInputError({"xero_description_pattern": "This field cannot be null."})
    try:
        mapping = _crm_service().update_mapping(mapping_uuid, org_id, data)
    except MappingConflictError as e:
        db_session().rollback()
        return jsonify({"error": str(e), "code": "mapping_conflict"}), 409
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not mapping:
        return jsonify({"error": "Mapping not found"}), 404
    return jsonify({"product_mapping": mapping}), 200


@api_bp.route("/api/crm/product-mappings/<mapping_id>", methods=["DELETE"])
@requires_auth
def delete_mapping(mapping_id: str):
    org_id = UUID(g.org_id)
    mapping_uuid = _uuid_or_none(mapping_id)
    if mapping_uuid is None:
        return jsonify({"error": "Invalid mapping ID"}), 400
    from app.features.crm.services.crm_service import MappingInUseError

    try:
        ok = _crm_service().delete_mapping(mapping_uuid, org_id)
    except MappingInUseError:
        db_session.rollback()
        return jsonify(
            {
                "error": "This product is on biz-e invoices or invoice items. Turn it off instead.",
                "code": "mapping_in_use",
            }
        ), 409
    if not ok:
        return jsonify({"error": "Mapping not found"}), 404
    return jsonify({"ok": True}), 200
