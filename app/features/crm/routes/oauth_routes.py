"""OAuth2 routes — connect, callback, tenant picker, status, disconnect, manual sync.

No route here runs a Xero sync: "Sync now" and the first sync after connecting are queued for the Xero sync
worker (app/features/xero_sync, spec .agents/specs/xero_sync.md).
"""

from typing import Annotated
from uuid import UUID

from flask import Blueprint, g, jsonify, make_response, redirect, render_template, request, session
from pydantic import StringConstraints

from app.core.db import db_session
from app.core.security.permissions import requires_auth
from app.core.utils.emit_event import emit_event
from app.features.crm.services import xero_setup, xero_switch
from app.features.crm.services.sale_overlaps import OverlapError, SaleOverlapService
from app.features.crm.services.xero_oauth_service import XeroOAuthService
from app.features.phone_app.hand_back import mark_state
from app.features.xero_sync.services.queue import (
    XeroSyncDisabledError,
    enqueue_sync,
    enqueue_sync_quietly,
    request_state,
)
from app.observability import get_logger
from app.utils.config_loader import config
from app.utils.request_validation import CleanName, InvalidInputError, JsonInput, query_text, read_form, read_json

logger = get_logger(__name__)

oauth_bp = Blueprint("crm_oauth", __name__)

_XERO_STATE_SESSION_KEY = "_xero_oauth_state"
_XERO_SELECTION_SESSION_KEY = "_xero_pending_selection"


class XeroTenantInput(JsonInput):
    selection_id: Annotated[CleanName, StringConstraints(max_length=36)]
    tenant_id: Annotated[CleanName, StringConstraints(max_length=128)]
    # A move from another Xero organisation, once reviewed: which one, and the date sales count from.
    switch_from: Annotated[str, StringConstraints(max_length=36)] = ""
    counts_from: Annotated[str, StringConstraints(max_length=10)] = ""


class CountsFromInput(JsonInput):
    counts_from: Annotated[str, StringConstraints(max_length=10)]


@oauth_bp.route("/crm/xero/auth", methods=["GET"])
@requires_auth
def xero_auth():
    """Initiate Xero OAuth2 flow."""
    service = XeroOAuthService(db_session())
    client_id = config.xero_client_id
    redirect_uri = config.xero_redirect_uri
    if not client_id or not redirect_uri:
        logger.error(
            "xero_oauth_config_missing",
            environment=config.environment,
            has_client_id=bool(client_id),
            has_redirect_uri=bool(redirect_uri),
        )
        return redirect("/core/integrations?error=xero_not_configured")

    state = mark_state(XeroOAuthService.generate_state())
    session[_XERO_STATE_SESSION_KEY] = state

    auth_url = service.build_auth_url(state)
    return redirect(auth_url)


@oauth_bp.route("/api/crm/xero/auth-url", methods=["GET"])
@requires_auth
def xero_auth_url():
    """Return the Xero OAuth authorization URL for client-side redirect flows."""
    client_id = config.xero_client_id
    redirect_uri = config.xero_redirect_uri
    if not client_id or not redirect_uri:
        logger.error(
            "xero_auth_url_config_missing",
            environment=config.environment,
            has_client_id=bool(client_id),
            has_redirect_uri=bool(redirect_uri),
        )
        return jsonify(
            {"error": "xero_not_configured", "message": "Xero client_id/redirect_uri is not configured"}
        ), 400

    logger.info(
        "xero_auth_url_requested",
        environment=config.environment,
        client_id_suffix=client_id[-6:] if len(client_id) >= 6 else client_id,
        redirect_uri=redirect_uri,
    )

    state = mark_state(XeroOAuthService.generate_state())
    session[_XERO_STATE_SESSION_KEY] = state

    service = XeroOAuthService(db_session())
    auth_url = service.build_auth_url(state)
    response = make_response(jsonify({"auth_url": auth_url}), 200)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@oauth_bp.route("/crm/xero/callback", methods=["GET"])
@requires_auth
def xero_callback():
    """Handle Xero OAuth2 callback — exchange code, store tokens, run initial sync (or show tenant picker)."""
    org_id = g.current_org_id

    # CSRF validation
    expected_state = session.pop(_XERO_STATE_SESSION_KEY, None)
    try:
        state_param = query_text("state", max_length=128)
    except InvalidInputError:
        return redirect("/core/integrations?error=xero_state_mismatch")
    if not expected_state or state_param != expected_state:
        logger.warning("xero_oauth_state_mismatch", org_id=str(org_id))
        return redirect("/core/integrations?error=xero_state_mismatch")

    try:
        error = query_text("error", max_length=64)
        code = query_text("code", max_length=2048)
    except InvalidInputError:
        return redirect("/core/integrations?error=xero_callback_error")
    if error:
        reason = "xero_access_denied" if error == "access_denied" else "xero_callback_error"
        logger.warning("xero_oauth_callback_error", org_id=str(org_id), reason=reason)
        return redirect(f"/core/integrations?error={reason}")

    if not code:
        return redirect("/core/integrations?error=xero_no_code")

    db = db_session()
    service = XeroOAuthService(db)

    try:
        token_data = service.exchange_code(code)
        connections = service.get_connections(token_data["access_token"])
        if not connections:
            return redirect("/core/integrations?error=xero_no_tenant")

    except Exception:
        logger.exception("xero_oauth_exchange_failed", org_id=str(org_id))
        return redirect("/core/integrations?error=xero_exchange_failed")

    if len(connections) == 1 and xero_switch.review(db, org_id, connections[0]["tenantId"]) is None:
        # One Xero organisation, and not a change of organisation: connect now
        return _complete_connection(org_id, service, token_data, connections[0])

    choices = [
        {
            "id": c.get("id", ""),
            "tenantId": c["tenantId"],
            "tenantName": c.get("tenantName", "Unknown Organisation"),
            "tenantType": c.get("tenantType", "ORGANISATION"),
        }
        for c in connections
    ]
    try:
        selection_id = service.stage_selection(org_id, g.current_user.id, token_data, choices)
    except Exception:
        db.rollback()
        logger.exception("xero_pending_token_store_failed", org_id=str(org_id))
        return redirect("/core/integrations?error=xero_exchange_failed")

    session[_XERO_SELECTION_SESSION_KEY] = str(selection_id)
    return redirect("/crm/xero/select-tenant")


def _selection_id() -> UUID | None:
    raw_id = session.get(_XERO_SELECTION_SESSION_KEY)
    return UUID(raw_id) if raw_id else None


def _render_review(selection_id, connection, *, org_id: UUID, error=None):
    """Moving to a different Xero organisation: what happens, and the date its sales count from."""
    review = xero_switch.review(db_session(), org_id, connection["tenantId"])
    if review is None:  # changed back meanwhile, so there is nothing to review: just confirm it
        return _render_selection(selection_id, [connection], error)
    response = make_response(
        render_template(
            "crm/xero_switch.html",
            selection_id=str(selection_id),
            connection=connection,
            review=review,
            error=error,
        )
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _render_selection(selection_id, connections, error=None):
    response = make_response(
        render_template(
            "crm/select_tenant.html",
            selection_id=str(selection_id),
            connections=connections,
            error=error,
        )
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@oauth_bp.route("/crm/xero/select-tenant", methods=["GET"])
@requires_auth
def xero_select_tenant_page():
    """Show the Xero tenant picker when the user has multiple Xero organisations."""
    selection_id = _selection_id()
    if selection_id:
        service = XeroOAuthService(db_session())
        pending = service.pending_repo.get(g.current_org_id, g.current_user.id, selection_id)
        if pending is not None:
            if len(pending.connections) == 1:  # only here because it is a different one from before
                return _render_review(selection_id, pending.connections[0], org_id=g.current_org_id)
            return _render_selection(selection_id, pending.connections)
    return redirect("/core/integrations")


@oauth_bp.route("/crm/xero/select-tenant", methods=["POST"])
@requires_auth
def xero_select_tenant_submit():
    """Complete the Xero connection with the user-chosen tenant."""
    org_id = g.current_org_id
    selection_id = _selection_id()
    if selection_id is None or request.form.getlist("selection_id") != [str(selection_id)]:
        return redirect("/core/integrations?error=xero_session_expired")

    db = db_session()
    service = XeroOAuthService(db)
    pending = service.pending_repo.get(org_id, g.current_user.id, selection_id, lock=True)
    if pending is None:
        return redirect("/core/integrations?error=xero_session_expired")

    connections = pending.connections
    try:
        data = read_form(XeroTenantInput)
        selected_tenant_id = data.tenant_id
    except InvalidInputError:
        selected_tenant_id = None
    connection = next((c for c in connections if c["tenantId"] == selected_tenant_id), None)
    if not connection:
        return _render_selection(
            selection_id, connections, "Invalid selection — please choose one of the listed organisations."
        )

    try:
        switch = None
        if data.switch_from:
            counts_from = xero_switch.parse_date(data.counts_from) if data.counts_from else None
            switch = {"from_id": data.switch_from, "counts_from": counts_from}
        service.activate_selection(pending, connection, switch=switch)
    except xero_switch.SwitchError as exc:
        db.rollback()
        return _render_review(selection_id, connection, org_id=org_id, error=exc.message)
    except xero_switch.XeroSwitchNeedsReviewError:
        db.rollback()
        changed = "The connected Xero organisation has changed since. Check this again." if data.switch_from else None
        return _render_review(selection_id, connection, org_id=org_id, error=changed)
    except Exception:
        db.rollback()
        logger.exception("xero_tenant_selection_finalize_failed", org_id=str(org_id))
        return _render_selection(
            selection_id, connections, "Something went wrong saving your selection. Please try again."
        )

    session.pop(_XERO_SELECTION_SESSION_KEY, None)
    return _finish_connection(org_id, service, connection)


def _complete_connection(org_id: UUID, service: XeroOAuthService, token_data: dict, connection: dict):
    """Store tokens, emit events, and trigger initial sync for a single-tenant connect."""
    try:
        service.store_tokens(org_id, token_data, connection)
    except Exception:
        service.db.rollback()
        logger.exception("xero_oauth_complete_connection_failed", org_id=str(org_id))
        return redirect("/core/integrations?error=xero_exchange_failed")

    session.pop(_XERO_SELECTION_SESSION_KEY, None)
    return _finish_connection(org_id, service, connection)


def _finish_connection(org_id: UUID, service: XeroOAuthService, connection: dict):
    try:
        emit_event(
            event_type="crm_xero.connected",
            entity_type="xero_tenant",
            entity_id=org_id,
            payload={"tenant_name": connection.get("tenantName"), "org_id": str(org_id)},
            org_id=org_id,
            actor_id=UUID(g.user_id) if g.user_id else None,
            actor_label=g.user_email,
        )
    except Exception:
        logger.exception("xero_connection_event_failed", org_id=str(org_id))

    # The first sync runs in the Xero sync worker; the customers page shows "Syncing…" until it lands.
    if enqueue_sync_quietly(service.db, org_id, "full", triggered_by="oauth_connect") is not None:
        service.db.commit()

    if xero_setup.setup_open(service.db, org_id):
        return redirect("/crm/xero/setup")
    return redirect("/crm/customers?xero_connected=1")


@oauth_bp.route("/crm/xero/setup", methods=["GET"])
@requires_auth
def xero_setup_page():
    """The steps after connecting Xero. It can be left at any point and opened again."""
    return render_template("crm/xero_setup.html", active_page="crm")


@oauth_bp.route("/api/crm/xero/setup", methods=["GET"])
@requires_auth
def xero_setup_state():
    """Where setting up Xero has got to: the import, what needs a person, and where new invoices go."""
    return jsonify(xero_setup.setup_state(db_session(), g.current_org_id)), 200


@oauth_bp.route("/api/crm/xero/setup/finish", methods=["POST"])
@requires_auth
def xero_setup_finish():
    """Finish setting up Xero. Whatever is still undecided stays held, and can be reviewed later."""
    db = db_session()
    try:
        xero_setup.finish(db, g.current_org_id, actor_id=UUID(g.user_id) if g.user_id else None)
    except xero_setup.SetupError as exc:
        db.rollback()
        return jsonify({"error": exc.message, "code": exc.code}), 409
    return jsonify({"finished": True}), 200


@oauth_bp.route("/api/crm/xero/status", methods=["GET"])
@requires_auth
def xero_status():
    from app.features.crm.services.crm_service import CRMService

    org_id = UUID(g.org_id)
    service = CRMService(db_session())
    return jsonify(service.get_xero_status(org_id)), 200


@oauth_bp.route("/api/crm/xero/sync", methods=["POST"])
@requires_auth
def xero_sync():
    """Queue a Xero sync for the Xero sync worker and return at once (202).

    Defaults to a full sync so deleted/missing invoice reconciliation is applied; ``?mode=incremental``
    queues a lighter one. A second request while one is still waiting gets the same ``request_id``.
    Follow progress on ``GET /api/crm/xero/status`` (``sync``). 409 when Xero sync is switched off.
    """
    org_id = g.current_org_id
    db = db_session()
    try:
        mode = query_text("mode", default="full", max_length=16).lower()
        if mode not in {"full", "incremental"}:
            raise InvalidInputError({"mode": "Choose full or incremental sync."})
    except InvalidInputError as exc:
        return exc.response()

    try:
        row, created = enqueue_sync(
            db,
            org_id,
            mode,
            triggered_by="manual_incremental" if mode == "incremental" else "manual_full",
            requested_by=UUID(g.user_id) if g.user_id else None,
        )
        db.commit()
    except XeroSyncDisabledError as exc:
        db.rollback()
        return jsonify({"error": "xero_sync_disabled", "message": str(exc)}), 409
    return jsonify({"queued": True, "created": created, **request_state(row)}), 202


@oauth_bp.route("/api/crm/xero/counts-from", methods=["PUT"])
@requires_auth
def xero_counts_from():
    """Change the date this Xero organisation's sales count from, after a move from another one."""
    db = db_session()
    try:
        counts_from = xero_switch.parse_date(read_json(CountsFromInput).counts_from)
        tenant = xero_switch.set_counts_from(
            db, g.current_org_id, counts_from, actor_id=UUID(g.user_id) if g.user_id else None
        )
    except (xero_switch.SwitchError, OverlapError) as exc:
        db.rollback()
        return jsonify({"error": exc.message, "code": exc.code}), exc.status
    return jsonify(
        {"counts_from": tenant.counts_from.isoformat(), "held": SaleOverlapService(db).held(g.current_org_id)}
    ), 200


@oauth_bp.route("/api/crm/xero/disconnect", methods=["POST"])
@requires_auth
def xero_disconnect():
    org_id = UUID(g.org_id)
    db = db_session()

    try:
        service = XeroOAuthService(db)
        service.disconnect(org_id)

        emit_event(
            event_type="crm_xero.disconnected",
            entity_type="xero_tenant",
            entity_id=org_id,
            payload={"org_id": str(org_id)},
            org_id=org_id,
            actor_id=UUID(g.user_id) if g.user_id else None,
            actor_label=g.user_email,
        )
        return jsonify({"ok": True}), 200
    except Exception:
        db.rollback()
        logger.exception("xero_disconnect_failed", org_id=str(org_id))
        return jsonify({"error": "Xero couldn't be disconnected. Try again."}), 500
