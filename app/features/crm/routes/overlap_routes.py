"""The same sale in Xero and biz-e (SALES-NX-OVERLAP): what is waiting, decide, undo, link by hand."""

from uuid import UUID

from flask import Blueprint, g, jsonify, request

from app.core.db import db_session
from app.core.security.permissions import requires_auth
from app.features.crm.routes.crm_payloads import LinkSalesInput, OverlapDecisionInput
from app.features.crm.services.sale_overlaps import OverlapError, OverlapNotFoundError, SaleOverlapService
from app.utils.request_validation import query_text, read_json

overlaps_bp = Blueprint("crm_overlaps", __name__)


def _actor() -> UUID | None:
    return UUID(g.user_id) if getattr(g, "user_id", None) else None


def _overlap_id(raw: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError:
        raise OverlapNotFoundError("Match not found") from None


@overlaps_bp.errorhandler(OverlapError)
def overlap_error(exc: OverlapError):
    db_session().rollback()
    return jsonify(exc.body()), exc.status


def _answer(service: SaleOverlapService, pair):
    org_id = g.current_org_id
    return jsonify({"overlap": service.describe(org_id, [pair])[0], "held": service.held(org_id)}), 200


@overlaps_bp.route("/api/crm/sale-overlaps", methods=["GET"])
@requires_auth
def review_overlaps():
    """Sales that may be in both Xero and biz-e, and what is held meanwhile. ``?decided=true``: past decisions."""
    decided = request.args.get("decided") == "true"
    return jsonify(SaleOverlapService(db_session()).review(g.current_org_id, decided=decided)), 200


@overlaps_bp.route("/api/crm/sale-overlaps/held", methods=["GET"])
@requires_auth
def held_sales():
    """How many Xero sales the totals leave out, and how much, for all customers or ``?contact_id=``."""
    raw = request.args.get("contact_id")
    try:
        contact_id = UUID(raw) if raw else None
    except ValueError:
        raise OverlapNotFoundError("Customer not found") from None
    return jsonify(SaleOverlapService(db_session()).held(g.current_org_id, contact_id)), 200


@overlaps_bp.route("/api/crm/sale-overlaps/invoices", methods=["GET"])
@requires_auth
def find_invoices():
    """Approved invoices of one ``source`` (xero or bize) that aren't in a pair yet, to link by hand."""
    source = request.args.get("source")
    if source not in ("xero", "bize"):
        raise OverlapError("source must be xero or bize")
    items = SaleOverlapService(db_session()).linkable(g.current_org_id, source, query_text("search", max_length=200))
    return jsonify({"items": items}), 200


@overlaps_bp.route("/api/crm/sale-overlaps", methods=["POST"])
@requires_auth
def link_sales():
    """Say that a Xero invoice and a biz-e invoice nothing suspected are the same sale."""
    data = read_json(LinkSalesInput)
    service = SaleOverlapService(db_session())
    pair = service.link(g.current_org_id, data.xero_invoice_id, data.bize_invoice_id, actor_id=_actor())
    return _answer(service, pair)


@overlaps_bp.route("/api/crm/sale-overlaps/<overlap_id>/decision", methods=["POST"])
@requires_auth
def decide_overlap(overlap_id: str):
    """One sale (the Xero document stays out of the figures) or two (both count)."""
    data = read_json(OverlapDecisionInput)
    service = SaleOverlapService(db_session())
    pair = service.decide(g.current_org_id, _overlap_id(overlap_id), data.same_sale, actor_id=_actor())
    return _answer(service, pair)


@overlaps_bp.route("/api/crm/sale-overlaps/<overlap_id>/decision", methods=["DELETE"])
@requires_auth
def undo_overlap_decision(overlap_id: str):
    """Take a decision back: the two are suspected again, or left as two sales."""
    service = SaleOverlapService(db_session())
    return _answer(service, service.undo(g.current_org_id, _overlap_id(overlap_id), actor_id=_actor()))
