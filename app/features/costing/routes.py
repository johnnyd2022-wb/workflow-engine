"""Costing API (live-cogs 8.1a): lot cost, batch cost, manual / free prices, settings.

Permissions come from ``access_policy.POLICY`` (``costing.*``: GET needs ``costs.view``,
everything else ``costs.manage``), enforced app-wide before this blueprint runs. Every route
also 404s unless the org holds the ``costing`` feature.
"""

from __future__ import annotations

import re
from uuid import UUID

from flask import Blueprint, g, jsonify, request

from app.core.backend.idempotency import idempotent_write
from app.core.db import db_session
from app.core.security.access_policy import has_permission
from app.core.security.entitlements import org_has_feature
from app.core.security.permissions import requires_auth, requires_permission
from app.core.utils.time import utc_now
from app.features.costing import FEATURE_KEY, duty_today, overheads, paid_for, service
from app.features.costing.engine import CostEngine
from app.features.costing.rules import RuleConflictError
from app.features.costing.stock_value import StockValueConflictError
from app.observability import get_logger
from app.utils.request_validation import InvalidInputError, query_text, read_service_json

logger = get_logger(__name__)

costing_bp = Blueprint(
    "costing",
    __name__,
    template_folder="frontend/templates",
    static_folder="frontend/static",
    static_url_path="/static/costing",
)
API = "/api/core/costing"
MAX_BODY_BYTES = 16 * 1024


def _org() -> UUID:
    return UUID(str(g.org_id))


def _user_id():
    raw = getattr(g, "user_id", None)
    try:
        return UUID(str(raw)) if raw else None
    except (ValueError, TypeError):
        return None


@costing_bp.before_request
def _require_costing_feature():
    request.max_content_length = MAX_BODY_BYTES
    if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
        return jsonify({"error": "Request body too large"}), 413
    # No tenant yet: let @requires_auth answer (401) rather than turning it into a 404.
    org_id = getattr(g, "current_org_id", None)
    if not org_id:
        return None
    if request.endpoint == "costing.costing_me":
        return None  # answers "is costing on for me?" itself, on or off
    if not org_has_feature(db_session(), org_id, FEATURE_KEY):
        logger.info("access_denied", reason="org_not_subscribed", feature=FEATURE_KEY, path=request.path)
        return jsonify({"error": "Not found"}), 404
    return None


@costing_bp.errorhandler(service.CostingError)
def _bad_request(error):
    db_session.rollback()
    return jsonify({"error": str(error)}), 400


@costing_bp.errorhandler(service.CostingNotFoundError)
def _not_found(error):
    db_session.rollback()
    return jsonify({"error": str(error)}), 404


@costing_bp.errorhandler(InvalidInputError)
def invalid_input(error):
    db_session.rollback()
    return error.response()


@costing_bp.route(f"{API}/me", methods=["GET"])
@requires_auth
def costing_me():
    """What the signed-in user may see and do with cost here (spec 8.1e-2). Never 403s: pages
    call it to decide whether to show any cost element at all."""
    from app.core.security.access_policy import has_permission

    org = _org()
    user = getattr(g, "current_user", None)
    enabled = org_has_feature(db_session(), org, FEATURE_KEY)
    can_view = bool(enabled and has_permission(user, "costs.view", "costs.manage"))
    can_manage = bool(enabled and has_permission(user, "costs.manage"))
    # "enabled" is effective: someone who can't see cost isn't told costing is on (AC93).
    body = {"enabled": can_view, "can_view": can_view, "can_manage": can_manage}
    if can_view:
        from app.features.costing import actions
        from app.features.crm.repositories.xero_tenant_repo import XeroTenantRepository

        connected = XeroTenantRepository(db_session).get_connected(org) is not None
        body["xero_connected"] = connected
        summary = actions.to_record_summary(db_session, org) if connected else {"count": 0, "newest": None}
        body["purchases_to_record"] = summary["count"]
        body["newest_to_record"] = summary["newest"]
    return jsonify(body)


@costing_bp.route(f"{API}/lots/<item_id>/cost", methods=["GET"])
@requires_auth
def get_lot_cost(item_id):
    return jsonify(CostEngine(db_session, _org()).lot(item_id))


@costing_bp.route(f"{API}/lots/<item_id>/cost", methods=["PUT"])
@requires_auth
@idempotent_write("costing_lot_cost_put")  # a retried save after a lost reply replays, never repeats
def put_lot_cost(item_id):
    data = read_service_json()
    unknown = set(data) - {"kind", "amount", "quantity", "cost_flow_id", "note", "replace"}
    if unknown:
        raise service.CostingError(f"Unknown field(s): {', '.join(sorted(unknown))}")
    service.set_lot_price(
        db_session,
        _org(),
        item_id,
        amount=data.get("amount"),
        quantity=data.get("quantity"),
        kind=data.get("kind") or "manual",
        cost_flow_id=data.get("cost_flow_id"),
        note=data.get("note"),
        user_id=_user_id(),
        replace_all=data.get("replace") == "all",
    )
    db_session.commit()
    return jsonify(CostEngine(db_session, _org()).lot(item_id))


@costing_bp.route(f"{API}/lots/<item_id>/cost/<entry_id>", methods=["DELETE"])
@requires_auth
@idempotent_write("costing_lot_cost_delete")  # a retried save after a lost reply replays, never repeats
def delete_lot_cost(item_id, entry_id):
    service.deactivate_entry(db_session, _org(), item_id, entry_id)
    db_session.commit()
    return jsonify(CostEngine(db_session, _org()).lot(item_id))


# --- who paid for stock (wb LIVE-COGS-PAIDBY) ------------------------------------------------------


@costing_bp.errorhandler(paid_for.PaidForConflictError)
def _paid_for_conflict(error):
    db_session.rollback()
    return jsonify({"error": str(error)}), 409


@costing_bp.route(f"{API}/paid-for-choices", methods=["GET"])
@requires_auth
def list_paid_for_choices():
    return jsonify({"choices": paid_for.choices(db_session, _org())})


@costing_bp.route(f"{API}/paid-for-choices", methods=["POST"])
@requires_auth
@idempotent_write("costing_paid_for_choice_create")
def create_paid_for_choice():
    choice = paid_for.create(db_session, _org(), read_service_json())
    db_session.commit()
    return jsonify(choice), 201


@costing_bp.route(f"{API}/paid-for-choices/<choice_id>", methods=["PUT"])
@requires_auth
@idempotent_write("costing_paid_for_choice_update")
def update_paid_for_choice(choice_id):
    choice = paid_for.update(db_session, _org(), choice_id, read_service_json())
    db_session.commit()
    return jsonify(choice)


@costing_bp.route(f"{API}/lots/<item_id>/receipts/<receipt_id>/paid-for", methods=["PUT"])
@requires_auth
@idempotent_write("costing_receipt_paid_for")
def put_receipt_paid_for(item_id, receipt_id):
    paid_for.set_receipt_payer(db_session, _org(), item_id, receipt_id, read_service_json(), user_id=_user_id())
    db_session.commit()
    return jsonify(CostEngine(db_session, _org()).lot(item_id))


@costing_bp.route(f"{API}/purchases/open", methods=["GET"])
@requires_auth
def list_open_purchases():
    """The purchases a new delivery can be linked to, for the Add Inventory form."""
    return jsonify({"purchases": paid_for.open_purchases(db_session, _org())})


@costing_bp.route(f"{API}/executions/<execution_id>/cost", methods=["GET"])
@requires_auth
def get_execution_cost(execution_id):
    org_id = _org()
    as_of = utc_now()
    result = CostEngine(db_session, org_id).execution(execution_id)
    result["as_of"] = as_of.isoformat()
    result["valuation_basis"] = "live"
    result["duty_today"] = duty_today.attach(db_session, org_id, result)
    return jsonify(result)


@costing_bp.route(f"{API}/settings", methods=["GET"])
@requires_auth
def get_settings():
    return jsonify(service.get_settings(db_session, _org()))


@costing_bp.route(f"{API}/materials", methods=["GET"])
@requires_auth
def list_materials():
    from app.features.costing.price_history import list_materials as fetch_materials

    return jsonify({"materials": fetch_materials(db_session, _org())})


@costing_bp.route(f"{API}/materials/<path:material>/history", methods=["GET"])
@requires_auth
def get_material_history(material):
    from app.features.costing.price_history import material_history

    if len(material) > 255 or "\x00" in material:
        raise InvalidInputError({"material": "Enter a material name up to 255 characters."})
    first, second = query_text("from", max_length=10), query_text("to", max_length=10)
    return jsonify(material_history(db_session, _org(), material, first or None, second or None))


@costing_bp.route(f"{API}/settings", methods=["PUT"])
@requires_auth
def put_settings():
    result = service.set_settings(db_session, _org(), **read_service_json())
    db_session.commit()
    return jsonify(result)


# --- 8.1h: overhead rates (opt-in overheads; spec .agents/specs/live-cogs-overheads.md) ----------


@costing_bp.errorhandler(overheads.OverheadConflictError)
def _overhead_conflict(error):
    db_session.rollback()
    return jsonify({"error": str(error)}), 409


@costing_bp.route(f"{API}/overhead-rates", methods=["GET"])
@requires_auth
def list_overhead_rates():
    return jsonify({"rates": [overheads.as_dict(r) for r in overheads.list_rates(db_session, _org())]})


@costing_bp.route(f"{API}/overhead-rates", methods=["POST"])
@requires_auth
@idempotent_write("costing_overhead_rate_create")  # a retried save after a lost reply replays, never repeats
def create_overhead_rate():
    rate = overheads.create_rate(db_session, _org(), read_service_json(), user_id=_user_id())
    db_session.commit()
    return jsonify(overheads.as_dict(rate)), 201


@costing_bp.route(f"{API}/overhead-rates/<rate_id>", methods=["PUT"])
@requires_auth
@idempotent_write("costing_overhead_rate_update")
def update_overhead_rate(rate_id):
    rate = overheads.update_rate(db_session, _org(), rate_id, read_service_json())
    db_session.commit()
    return jsonify(overheads.as_dict(rate))


@costing_bp.route(f"{API}/overhead-rates/<rate_id>", methods=["DELETE"])
@requires_auth
@idempotent_write("costing_overhead_rate_delete")
def delete_overhead_rate(rate_id):
    overheads.delete_rate(db_session, _org(), rate_id)
    db_session.commit()
    return jsonify({"deleted": True})


# --- 8.1b: account treatments --------------------------------------------------------------


@costing_bp.route(f"{API}/accounts", methods=["GET"])
@requires_auth
def get_accounts():
    from app.features.costing.purchase_sources import list_accounts

    return jsonify({"accounts": list_accounts(db_session, _org())})


@costing_bp.route(f"{API}/accounts/<xero_account_id>", methods=["PUT"])
@requires_auth
def put_account(xero_account_id):
    from app.features.costing.purchase_sources import PurchaseSourceError, list_accounts, set_account_treatment

    data = read_service_json()
    if set(data) != {"treatment"}:
        raise service.CostingError('Send only {"treatment": ...}')
    try:
        set_account_treatment(db_session, _org(), xero_account_id, data["treatment"])
    except PurchaseSourceError as error:
        raise service.CostingError(str(error)) from None
    except LookupError:
        raise service.CostingNotFoundError("Account not found") from None
    db_session.commit()
    row = next((a for a in list_accounts(db_session, _org()) if a["xero_account_id"] == str(xero_account_id)), None)
    return jsonify(row)


# --- 8.1c-1: recording purchases into stock ---------------------------------------------------------


def _purchase_card(line_id):
    from app.features.costing import actions

    line = actions.get_line(db_session, _org(), line_id, for_update=False)
    return jsonify(actions.card(db_session, line, actions._document(db_session, line)))


def _parse_date(raw):
    from datetime import date

    if not raw:
        return None
    if not isinstance(raw, str):
        raise service.CostingError("Dates are YYYY-MM-DD")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise service.CostingError("Dates are YYYY-MM-DD") from None


@costing_bp.route(f"{API}/purchases", methods=["GET"])
@requires_auth
def list_purchases():
    from app.features.costing import actions

    history = query_text("historical", max_length=5)
    if history not in ("", "0", "1", "false", "true"):
        raise InvalidInputError({"historical": "Use true or false."})
    historical = history in ("1", "true")
    date_from = _parse_date(query_text("from", max_length=10))
    date_to = _parse_date(query_text("to", max_length=10))
    if historical and (date_from is None or date_to is None or date_from > date_to):
        raise service.CostingError("Historical lists need from and to (YYYY-MM-DD), from on or before to")
    return jsonify(
        actions.list_purchases(
            db_session,
            _org(),
            query_text("tab", default="to_record", max_length=24),
            date_from,
            date_to,
            historical=historical,
        )
    )


@costing_bp.route(f"{API}/purchases/<line_id>/candidates", methods=["GET"])
@requires_auth
def purchase_candidates(line_id):
    from app.features.costing import actions

    return jsonify({"candidates": actions.candidates(db_session, _org(), line_id)})


@costing_bp.route(f"{API}/purchases/<line_id>/record", methods=["POST"])
@requires_auth
@requires_permission("inventory.adjust")  # creates stock: costs.manage (policy) AND inventory.adjust
@idempotent_write("costing_purchase_record")
def record_purchase(line_id):
    from app.features.costing import actions

    data = read_service_json()
    actions.record(db_session, _org(), line_id, data.get("rows"), data.get("rest"), user_id=_user_id())
    db_session.commit()
    return _purchase_card(line_id)


@costing_bp.route(f"{API}/purchases/<line_id>/link", methods=["POST"])
@requires_auth
@requires_permission("inventory.adjust")
@idempotent_write("costing_purchase_link")
def link_purchase(line_id):
    from app.features.costing import actions

    data = read_service_json()
    actions.link(db_session, _org(), line_id, data.get("lots"), data.get("rest"), user_id=_user_id())
    db_session.commit()
    return _purchase_card(line_id)


@costing_bp.route(f"{API}/purchases/<line_id>/refund", methods=["POST"])
@requires_auth
@idempotent_write("costing_purchase_refund")
def refund_purchase(line_id):
    from app.features.costing import actions

    actions.refund(db_session, _org(), line_id, read_service_json().get("lots"), user_id=_user_id())
    db_session.commit()
    return _purchase_card(line_id)


def _simple(action_name):
    def view(line_id):
        from app.features.costing import actions

        if action_name == "review":
            choice = read_service_json().get("action")
            if choice == "unlink" and not has_permission(g.current_user, "inventory.adjust"):
                return jsonify({"error": "Unlinking a purchase from stock needs inventory.adjust"}), 403
            actions.review(db_session, _org(), line_id, choice)
        elif action_name == "not-stock":
            body = read_service_json() if request.is_json or request.get_data() else {}
            if not isinstance(body, dict) or set(body) - {"always"} or not isinstance(body.get("always", False), bool):
                raise service.CostingError('Send nothing, or {"always": true}')
            line = actions.not_stock(db_session, _org(), line_id)
            if body.get("always"):
                from app.features.costing import rules

                rules.not_stock_rule(db_session, _org(), line, actions._document(db_session, line), user_id=_user_id())
        elif action_name == "freight":
            actions.mark_freight(db_session, _org(), line_id)
        else:
            {"skip": actions.skip, "reopen": actions.reopen}[action_name](db_session, _org(), line_id)
        db_session.commit()
        return _purchase_card(line_id)

    view.__name__ = f"purchase_{action_name.replace('-', '_')}"
    return view


for _action in ("not-stock", "skip", "reopen", "review", "freight"):
    costing_bp.add_url_rule(
        f"{API}/purchases/<line_id>/{_action}",
        endpoint=f"purchase_{_action.replace('-', '_')}",
        view_func=requires_auth(idempotent_write(f"costing_purchase_{_action}")(_simple(_action))),
        methods=["POST"],
    )


@costing_bp.route(f"{API}/purchases/<line_id>/allocations", methods=["PUT"])
@requires_auth
@requires_permission("inventory.adjust")
def edit_purchase_allocations(line_id):
    from app.features.costing import actions

    actions.edit_allocations(db_session, _org(), line_id, read_service_json().get("allocations"))
    db_session.commit()
    return _purchase_card(line_id)


# --- 8.1c-2: rules, remember, bulk, historical runs ---------------------------------------------------


@costing_bp.errorhandler(RuleConflictError)
def _conflict(error):
    db_session.rollback()
    return jsonify({"error": str(error)}), 409


@costing_bp.route(f"{API}/rules", methods=["GET"])
@requires_auth
def list_rules():
    from app.features.costing import rules
    from app.features.costing.models import PurchaseRule

    rows = (
        db_session.query(PurchaseRule)
        .filter(PurchaseRule.org_id == _org())
        .order_by(PurchaseRule.created_at, PurchaseRule.id)
        .all()
    )
    return jsonify({"rules": [rules.as_dict(r) for r in rows]})


@costing_bp.route(f"{API}/rules", methods=["POST"])
@requires_auth
@idempotent_write("costing_rule_create")  # a retried save after a lost reply replays, never repeats
def create_rule():
    from app.features.costing import rules

    data = read_service_json()
    if data.get("auto_record") is True and not has_permission(g.current_user, "inventory.adjust"):
        return jsonify(
            {
                "error": "Only someone who can adjust stock can make a rule record automatically.",
                "code": "permission_denied",
            }
        ), 403
    rule = rules.create(db_session, _org(), data, user_id=_user_id())
    db_session.commit()
    return jsonify(rules.as_dict(rule)), 201


@costing_bp.route(f"{API}/rules/<rule_id>", methods=["PUT"])
@requires_auth
@idempotent_write("costing_rule_update")  # a retried save after a lost reply replays, never repeats
def update_rule(rule_id):
    from app.features.costing import rules

    data = read_service_json()
    current = rules.get_rule(db_session, _org(), rule_id)
    resulting_auto_record = data.get("auto_record", current.auto_record)
    resulting_active = data.get("is_active", current.is_active)
    # Switching automation (or the rule) off is always allowed; keeping it recording stock needs
    # the same permission as recording stock by hand.
    if (
        resulting_auto_record is True
        and resulting_active is not False
        and not has_permission(g.current_user, "inventory.adjust")
    ):
        return jsonify(
            {
                "error": "Only someone who can adjust stock can change a rule that records automatically. "
                "You can switch automatic recording off.",
                "code": "permission_denied",
            }
        ), 403
    rule = rules.update(db_session, _org(), rule_id, data)
    db_session.commit()
    return jsonify(rules.as_dict(rule))


@costing_bp.route(f"{API}/rules/<rule_id>", methods=["DELETE"])
@requires_auth
@idempotent_write("costing_rule_delete")  # a retried save after a lost reply replays, never repeats
def delete_rule(rule_id):
    from app.features.costing import rules

    rules.delete(db_session, _org(), rule_id)
    db_session.commit()
    return jsonify({"deleted": True})


@costing_bp.route(f"{API}/purchases/<line_id>/remember", methods=["POST"])
@requires_auth
@idempotent_write("costing_purchase_remember")
def remember_purchase(line_id):
    from app.features.costing import rules

    rule = rules.remember(db_session, _org(), line_id, user_id=_user_id())
    db_session.commit()
    return jsonify(rules.as_dict(rule)), 201


BULK_ACTIONS = ("skip", "not_stock", "apply_rule")


@costing_bp.route(f"{API}/purchases/bulk", methods=["POST"])
@requires_auth
def bulk_purchases():
    from app.features.costing import actions, rules
    from app.features.costing.purchase_sources import classify_line
    from app.features.crm.models.xero_account import XeroAccount

    data = read_service_json()
    ids, action = data.get("line_ids"), data.get("action")
    if action not in BULK_ACTIONS:
        raise service.CostingError(f"action must be one of {', '.join(BULK_ACTIONS)}")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 200:
        raise service.CostingError("Send 1 to 200 line_ids")
    if len({str(i) for i in ids}) != len(ids):
        raise service.CostingError("Each line can appear only once")
    org = _org()
    active = rules.active_rules(db_session, org) if action == "apply_rule" else None
    results = []
    for raw in ids:
        try:
            with db_session.begin_nested():
                if action == "skip":
                    actions.skip(db_session, org, raw)
                    results.append({"line_id": str(raw), "ok": True})
                elif action == "not_stock":
                    actions.not_stock(db_session, org, raw)
                    results.append({"line_id": str(raw), "ok": True})
                else:
                    line = actions.get_line(db_session, org, raw)
                    doc = actions._document(db_session, line)
                    # A rule may only re-treat a live line nobody has recorded: open/skipped, on an
                    # active document, not superseded, with no active or orphaned allocation.
                    if (
                        doc.status != "active"
                        or line.superseded_at is not None
                        or line.state not in ("open", "skipped")
                        or actions.line_allocations(db_session, line, statuses=("active", "orphaned"))
                    ):
                        raise service.CostingError("Only open or skipped purchases with nothing recorded")
                    account = (
                        # nosemgrep: sqlalchemy-query-in-for-loop — bulk acts per line in its own savepoint (max 200).
                        db_session.query(XeroAccount)
                        .filter(XeroAccount.org_id == org, XeroAccount.id == line.account_id)
                        .one()
                    )
                    before = line.treatment
                    classify_line(line, account, payee=doc.payee_name, rules=active)
                    actions.on_line_treatment_changed(db_session, line, before, line.treatment)
                    db_session.flush()
                    results.append(
                        {"line_id": str(raw), "ok": True, "card": actions.card(db_session, line, doc, rules=active)}
                    )
        except service.CostingNotFoundError:
            results.append({"line_id": str(raw), "ok": False, "error": "not found"})
        except service.CostingError as error:
            results.append({"line_id": str(raw), "ok": False, "error": str(error)})
    db_session.commit()
    return jsonify({"results": results})


@costing_bp.route(f"{API}/purchases/historical-run", methods=["POST"])
@requires_auth
def historical_run():
    """Queue a historical purchases run (live-cogs 8.1c-2) for the Xero sync worker; 202 at once.

    The worker fetches every purchase dated in [from, to]. Follow it on
    ``GET .../purchases/historical-run/<request_id>``. 409 when Xero sync is switched off, or when a different
    range is already loading for this organisation (one at a time; the same range returns the waiting run).
    """
    from app.features.costing.purchase_sources import nz_today
    from app.features.xero_sync.services.queue import (
        HistoricalRunBusyError,
        XeroSyncDisabledError,
        enqueue_historical_purchases,
        request_state,
    )

    data = read_service_json()
    if set(data) - {"from", "to"} or not data.get("from") or not data.get("to"):
        raise service.CostingError("Send from and to (YYYY-MM-DD)")
    date_from, date_to = _parse_date(data["from"]), _parse_date(data["to"])
    if date_from > date_to:
        raise service.CostingError("from is after to")
    if date_to > nz_today():
        raise service.CostingError("to can't be in the future")
    try:
        three_years_on = date_from.replace(year=date_from.year + 3)
    except ValueError:  # 29 Feb
        three_years_on = date_from.replace(year=date_from.year + 3, day=28)
    if date_to >= three_years_on:
        raise service.CostingError("A historical run covers at most 3 years")
    user = getattr(g, "current_user", None)
    try:
        row, created = enqueue_historical_purchases(
            db_session, _org(), date_from, date_to, requested_by=getattr(user, "id", None)
        )
    except XeroSyncDisabledError as error:
        db_session.rollback()
        return jsonify({"error": str(error), "code": "xero_sync_disabled"}), 409
    except HistoricalRunBusyError as error:
        db_session.rollback()
        return jsonify({"error": str(error), "code": "historical_busy"}), 409
    db_session.commit()
    return jsonify({"queued": True, "created": created, **request_state(row)}), 202


@costing_bp.route(f"{API}/purchases/historical-run/<request_id>", methods=["GET"])
@requires_auth
def historical_run_status(request_id: str):
    """Where a queued historical purchases run stands: status, counts once done, a plain-words error."""
    from app.features.xero_sync.repositories.sync_request_repo import XeroSyncRequestRepository
    from app.features.xero_sync.services.queue import request_state

    try:
        rid = UUID(request_id)
    except ValueError:
        return jsonify({"error": "not found"}), 404
    row = XeroSyncRequestRepository(db_session).get_for_org(_org(), rid)
    if row is None or row.kind != "historical_purchases":
        return jsonify({"error": "not found"}), 404
    body = request_state(row)
    if row.status == "failed" and row.error_code == "reconnect_required":
        body["code"] = "needs_reconnect"
    return jsonify(body)


# --- 8.1e-1: readiness --------------------------------------------------------------------------------


@costing_bp.route("/core/costing/margins", methods=["GET"])
@requires_auth
def margins_page():
    from flask import render_template

    if not has_permission(getattr(g, "current_user", None), "sales.view"):
        return jsonify({"error": "Forbidden"}), 403
    return render_template("costing/margins.html", active_page="crm")


@costing_bp.route(f"{API}/margins", methods=["GET"])
@requires_auth
def margins_report():
    """8.1f-2: margin per product per month. Revenue is sales data: costs.view (the policy) and
    sales.view both (AC47)."""
    from datetime import date

    from app.features.costing import margins
    from app.features.costing.purchase_sources import nz_today

    if not has_permission(getattr(g, "current_user", None), "sales.view"):
        return jsonify({"error": "Forbidden"}), 403

    def month(raw, default):
        if raw is None:
            return default
        match = re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", raw)
        if match is None:
            raise service.CostingError("Months are YYYY-MM") from None
        year, mon = (int(part) for part in raw.split("-"))
        if not 1900 <= year <= 9998:  # the report reads up to the month after: keep that a real date
            raise service.CostingError("Months are YYYY-MM between 1900 and 9998")
        try:
            return date(year, mon, 1)
        except ValueError:
            raise service.CostingError("Months are YYYY-MM") from None

    this_month = margins.month_start(nz_today())
    six_back = date(this_month.year - (this_month.month <= 5), (this_month.month - 6) % 12 + 1, 1)
    start = month(query_text("from", max_length=7) if "from" in request.args else None, six_back)
    end = month(query_text("to", max_length=7) if "to" in request.args else None, this_month)
    if start > end:
        raise service.CostingError("from is after to")
    if (end.year - start.year) * 12 + end.month - start.month + 1 > margins.MAX_MONTHS:
        raise service.CostingError(f"At most {margins.MAX_MONTHS} months at a time")
    return jsonify(margins.report(db_session, _org(), start, end))


@costing_bp.route(f"{API}/readiness", methods=["GET"])
@requires_auth
def readiness_list():
    from app.features.costing import readiness

    return jsonify({"products": readiness.list_products(db_session, _org())})


@costing_bp.route(f"{API}/readiness/<path:key>", methods=["GET"])
@requires_auth
def readiness_detail(key):
    from app.features.costing import readiness

    return jsonify(readiness.product_detail(db_session, _org(), key))


# --- 8.1g: stock value, snapshots and the Xero bridge -----------------------------------------------------


def _auto_month_ends(org):
    """The first costing read after a month ends takes its (provisional) month-end snapshot, for an
    org with no Xero (a Xero org's first sync does). The first read on or after the close day closes
    it, with or without Xero (design review L1). Never fails the read.

    A person's read only: an assistant's read-only token (``g.auth_via == "mcp"``) never takes or
    closes a month (design review S2)."""
    from app.features.costing import stock_value
    from app.features.crm.repositories.xero_tenant_repo import XeroTenantRepository

    if getattr(g, "auth_via", None) == "mcp":
        return []
    try:
        if XeroTenantRepository(db_session).get_connected(org) is not None:
            stock_value.close_due_months(db_session, org)
            db_session.commit()
            return []
        made = stock_value.month_end_upkeep(db_session, org, trigger="costing_read")
        db_session.commit()
        return made
    except Exception as error:  # noqa: BLE001
        db_session.rollback()
        logger.exception("month_end_snapshot_failed", org_id=str(org), error_type=type(error).__name__)
        return []


@costing_bp.route(f"{API}/stock-value", methods=["GET"])
@requires_auth
def get_stock_value():
    from app.features.costing import stock_value

    org = _org()
    made = _auto_month_ends(org)
    return jsonify(stock_value.current_payload(db_session, org, auto=made))


@costing_bp.route(f"{API}/stock-value/snapshots", methods=["GET"])
@requires_auth
def list_stock_snapshots():
    from app.features.costing import stock_value

    org = _org()
    _auto_month_ends(org)
    return jsonify({"snapshots": stock_value.headers(db_session, org, stock_value.list_snapshots(db_session, org))})


@costing_bp.route(f"{API}/stock-value/snapshots/<snapshot_id>", methods=["GET"])
@requires_auth
def get_stock_snapshot(snapshot_id):
    from app.features.costing import stock_value

    org = _org()
    _auto_month_ends(org)  # a month whose close day has come reads closed (design review L1)
    snapshot = stock_value.get_snapshot(db_session, org, snapshot_id)
    return jsonify(stock_value.snapshot_payload(db_session, org, snapshot, detail=True))


@costing_bp.route(f"{API}/stock-value/snapshots/<snapshot_id>/export.csv", methods=["GET"])
@requires_auth
def export_stock_snapshot(snapshot_id):
    from flask import Response

    from app.features.costing import stock_value

    org = _org()
    _auto_month_ends(org)
    snapshot = stock_value.get_snapshot(db_session, org, snapshot_id)
    live = stock_value.live_views(db_session, org, snapshot).get(snapshot.id)
    body = stock_value.export_csv(snapshot, stock_value.stored_lines(db_session, org, snapshot.id), live)
    name = f"{'provisional' if live is not None else 'closing'}-stock-{snapshot.as_of_date.isoformat()}.csv"
    return Response(body, mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@costing_bp.route(f"{API}/stock-value/snapshot", methods=["POST"])
@requires_auth
@idempotent_write("costing_stock_snapshot")
def take_stock_snapshot():
    from app.features.costing import stock_value

    org = _org()
    # Take any month end that has passed first, so this one never leaves it uncapturable.
    stock_value.month_end_upkeep(db_session, org, trigger="costing_read")
    snapshot = stock_value.take_snapshot(db_session, org, kind="manual", trigger="manual", user_id=_user_id())
    db_session.commit()
    return jsonify(stock_value.snapshot_payload(db_session, org, snapshot, detail=True)), 201


@costing_bp.errorhandler(StockValueConflictError)
def _stock_value_conflict(error):
    db_session.rollback()
    return jsonify({"error": str(error)}), 409


@costing_bp.route(f"{API}/stock-value/snapshots/<snapshot_id>/close", methods=["POST"])
@requires_auth
@idempotent_write("costing_stock_close")
def close_stock_snapshot(snapshot_id):
    """Close a provisional month: value its frozen quantities at today's costs and hold that fixed.

    Design review L1. ``costs.manage`` (the policy). 409 when it is already closed or an earlier month
    is still provisional (months close oldest first). Audited."""
    from app.features.costing import stock_value

    org = _org()
    snapshot = stock_value.get_snapshot(db_session, org, snapshot_id)
    stock_value.close_snapshot(db_session, org, snapshot, user_id=_user_id())
    db_session.commit()
    return jsonify(stock_value.snapshot_payload(db_session, org, snapshot, detail=True))


@costing_bp.route(f"{API}/bridge", methods=["GET"])
@requires_auth
def get_bridge():
    from app.features.costing import bridge, stock_value

    org = _org()
    _auto_month_ends(org)
    first, second = query_text("from", max_length=38), query_text("to", max_length=38)
    if first or second:
        if not (first and second):
            raise service.CostingError("Send both from and to, or neither")
        opening = stock_value.get_snapshot(db_session, org, first)
        closing = stock_value.get_snapshot(db_session, org, second)
    else:
        latest = stock_value.list_snapshots(db_session, org)[:2]
        closing, opening = (latest[0], latest[1]) if len(latest) == 2 else (None, None)
    # An assistant's token gets the roll-forward but not the live Xero tie-out: each one is a call on
    # the org's Xero rate limit (design review S2).
    xero_allowed = getattr(g, "auth_via", None) != "mcp"
    return jsonify(bridge.build_bridge(db_session, org, opening, closing, xero_allowed=xero_allowed))


# --- 8.1d: the Purchases page -----------------------------------------------------------------------


@costing_bp.route("/core/costing/purchases", methods=["GET"])
@requires_auth
def purchases_page():
    from flask import render_template

    from app.features.crm.repositories.xero_tenant_repo import XeroTenantRepository

    connected = XeroTenantRepository(db_session).get_connected(_org()) is not None
    include_overheads = bool(service.get_settings(db_session, _org()).get("include_overheads"))
    return render_template(
        "costing/purchases.html", active_page="core", xero_connected=connected, include_overheads=include_overheads
    )


@costing_bp.route("/core/costing/rules", methods=["GET"])
@requires_auth
def rules_page():
    from flask import render_template

    return render_template("costing/rules.html", active_page="core")


@costing_bp.route("/core/costing/costs", methods=["GET"])
@requires_auth
def costs_page():
    from flask import render_template

    return render_template("costing/costs.html", active_page="core")


def _register_attention() -> None:
    from app.core.attention import register
    from app.features.costing.attention import purchases_to_record

    register("costing.purchases_to_record", purchases_to_record)


_register_attention()
