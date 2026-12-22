"""One customer history across Biz-E and Xero (SALES-NX-IDENTITY): match, link, create in Xero, undo."""

from uuid import UUID

from flask import Blueprint, g, jsonify

from app.core.db import db_session
from app.core.security.permissions import requires_auth
from app.features.crm.routes.crm_payloads import CreateInXeroInput, CustomerLinkInput, CustomerSeparateInput
from app.features.crm.services.customer_identity import (
    CustomerIdentityService,
    IdentityConflictError,
    IdentityError,
    IdentityNotFoundError,
)
from app.utils.request_validation import query_text, read_json

identity_bp = Blueprint("crm_identity", __name__)


def _actor() -> UUID | None:
    return UUID(g.user_id) if getattr(g, "user_id", None) else None


def _customer_id(raw: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError:
        raise IdentityNotFoundError("Customer not found") from None


@identity_bp.errorhandler(IdentityError)
def identity_error(exc: IdentityError):
    db_session().rollback()
    return jsonify(exc.body()), exc.status


def _answer(contact):
    from app.features.crm.services.contact_service import ContactSyncService
    from app.features.crm.services.crm_service import _serialise_contact

    state = ContactSyncService(db_session()).describe(contact)
    return jsonify({"customer": _serialise_contact(contact), "xero_sync": state}), 200


@identity_bp.route("/api/crm/customer-matches", methods=["GET"])
@requires_auth
def review_customer_matches():
    """Every customer that isn't in the connected Xero organisation yet, with its likely matches there."""
    return jsonify(CustomerIdentityService(db_session()).review(g.current_org_id)), 200


@identity_bp.route("/api/crm/customers/<contact_id>/xero-matches", methods=["GET"])
@requires_auth
def get_customer_matches(contact_id: str):
    """The Xero contacts this customer may be, with the reasons. ``?search=`` looks through all of them."""
    search = query_text("search", max_length=200) or None
    service = CustomerIdentityService(db_session())
    return jsonify(service.matches(g.current_org_id, _customer_id(contact_id), search=search)), 200


@identity_bp.route("/api/crm/customers/<contact_id>/xero-link", methods=["POST"])
@requires_auth
def link_customer(contact_id: str):
    """Confirm that a Xero contact is this customer, and keep one history for both."""
    data = read_json(CustomerLinkInput)
    contact = CustomerIdentityService(db_session()).link(
        g.current_org_id,
        _customer_id(contact_id),
        data.xero_customer_id,
        confirm_differences=data.confirm_differences,
        actor_id=_actor(),
    )
    return _answer(contact)


@identity_bp.route("/api/crm/customers/<contact_id>/xero-link", methods=["DELETE"])
@requires_auth
def unlink_customer(contact_id: str):
    """Undo the latest link: the Xero contact becomes a customer of its own again, with its records."""
    contact = CustomerIdentityService(db_session()).unlink(
        g.current_org_id, _customer_id(contact_id), actor_id=_actor()
    )
    return _answer(contact)


@identity_bp.route("/api/crm/customers/<contact_id>/xero-separate", methods=["POST"])
@requires_auth
def keep_customers_separate(contact_id: str):
    """Say that a suggested Xero contact is a different customer, so it isn't suggested again."""
    data = read_json(CustomerSeparateInput)
    CustomerIdentityService(db_session()).keep_separate(
        g.current_org_id, _customer_id(contact_id), data.xero_customer_id, actor_id=_actor()
    )
    return jsonify({"ok": True}), 200


@identity_bp.route("/api/crm/customers/<contact_id>/xero-create", methods=["POST"])
@requires_auth
def create_customer_in_xero(contact_id: str):
    """Create this customer in Xero. Refused (409 ``possible_matches``) while Xero has a contact that may
    be them, unless ``confirm_new`` is true. Sending it again never makes a second contact."""
    from app.features.crm.services.contact_service import ContactSyncService

    data = read_json(CreateInXeroInput)
    customer_id = _customer_id(contact_id)
    found = CustomerIdentityService(db_session()).matches(g.current_org_id, customer_id)
    if not found["xero_connected"]:
        raise IdentityConflictError("Connect Xero first.", "xero_not_connected")
    if found["matches"] and not data.confirm_new and not found["linked"]:
        raise IdentityConflictError(
            "Xero already has a contact that may be this customer. Link them, or create a new one.",
            "possible_matches",
            matches=found["matches"],
        )
    contact, error = ContactSyncService(db_session()).create_in_xero(g.current_org_id, customer_id, actor_id=_actor())
    if error:
        raise IdentityConflictError(error, "xero_create_failed")
    return _answer(contact)
