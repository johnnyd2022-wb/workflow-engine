"""Customer routes use only a portal principal and published order projections."""

from datetime import UTC, datetime, timedelta
from io import BytesIO
from uuid import UUID

from flask import Blueprint, current_app, g, jsonify, make_response, render_template, request, send_file, session
from flask_limiter.util import get_remote_address

from app.api.routes.auth_routes import limiter
from app.core.db import db_session
from app.core.security.tenant_scope import unscoped
from app.features.contract_manufacturing.models.portal import PortalPrincipal, PortalSession
from app.features.contract_manufacturing.portal_security import COOKIE_NAME, requires_portal
from app.features.contract_manufacturing.routes.orders import handled
from app.features.contract_manufacturing.routes.request_payloads import read_contract_body
from app.features.contract_manufacturing.services.orders import OrderError
from app.features.contract_manufacturing.services.portal_approvals import respond_approval
from app.features.contract_manufacturing.services.portal_auth import (
    SESSION_LIFETIME,
    SIGN_IN_FAILED,
    accept_invite,
    audit,
    authenticate,
    finish_authentication,
    revoke_sessions,
    token_hash,
)
from app.features.contract_manufacturing.services.portal_messages import message_dto, send_customer_message
from app.features.contract_manufacturing.services.portal_reorders import reorder_dto, request_reorder
from app.features.contract_manufacturing.services.portal_sharing import shared_document, shared_order, shared_orders
from app.features.passkeys.models.site_credentials import PortalPasskey
from app.features.passkeys.routes import site_ceremonies as keys
from app.utils.request_validation import query_text

bp = Blueprint(
    "contract_portal",
    __name__,
    url_prefix="/portal",
    template_folder="../frontend/templates",
    static_folder="../frontend/static",
    static_url_path="/static",
)


def signed_in_response(principal, token, *, via_passkey=False):
    # Rotate the Flask CSRF session and remove every staff/pending-2FA key. The opaque
    # portal cookie is authenticated separately; it is never stored as staff user_id.
    previous = request.cookies.get(COOKIE_NAME)
    if previous:
        try:
            digest = token_hash(previous)
        except OrderError:
            digest = None
        if digest:
            with unscoped():
                # The opaque token hash is globally unique; no org is known before lookup.
                db_session().query(PortalSession).filter(
                    PortalSession.token_hash == digest, PortalSession.revoked_at.is_(None)
                ).update({"revoked_at": datetime.now(UTC)}, synchronize_session=False)
            db_session().commit()
    session.clear()
    session.permanent = True
    g.pop("csrf_token", None)
    session["portal_customer_hint"] = str(principal.customer_id)
    if not via_passkey:
        session["portal_password_session"] = token_hash(token)
    response = make_response(jsonify({"redirect": "/portal"}))
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        path="/",
        secure=True,
        httponly=True,
        samesite="Strict",
    )
    return response


@bp.get("/login")  # nosemgrep: route-missing-requires-auth -- public sign-in page
def login_page():
    try:
        raw = query_text("customer", max_length=38) or session.get("portal_customer_hint")
        customer_key = str(UUID(raw)) if raw else None
    except ValueError:
        customer_key = None
    return render_template("portal/login.html", customer_key=customer_key)


@bp.get("/invite")  # nosemgrep: route-missing-requires-auth -- public invitation page
def invite_page():
    return render_template("portal/invite.html")


@bp.post("/api/login")  # nosemgrep: route-missing-requires-auth -- credential exchange
@limiter.limit("10 per minute; 50 per hour", key_func=get_remote_address)
@handled
def login():
    principal, raw = authenticate(db_session(), request.get_json(silent=True))
    db_session().commit()
    return signed_in_response(principal, raw)


@bp.post("/api/accept")  # nosemgrep: route-missing-requires-auth -- invitation exchange
@limiter.limit("10 per minute; 30 per hour", key_func=get_remote_address)
@handled
def accept():
    principal, raw = accept_invite(db_session(), request.get_json(silent=True))
    db_session().commit()
    return signed_in_response(principal, raw)


@bp.post("/api/logout")
@limiter.limit("30 per minute", key_func=get_remote_address)
@requires_portal
@handled
def logout():
    g.portal_session.revoked_at = datetime.now(UTC)
    audit(db_session(), g.portal_principal.org_id, "signed_out", g.portal_principal)
    db_session().commit()
    session.clear()
    session.permanent = True
    g.pop("csrf_token", None)
    session["portal_customer_hint"] = str(g.portal_principal.customer_id)
    response = make_response(jsonify({"redirect": f"/portal/login?customer={g.portal_principal.customer_id}"}))
    response.delete_cookie(COOKIE_NAME, path="/", secure=True, httponly=True, samesite="Strict")
    return response


@bp.get("")
@requires_portal
@handled
def home():
    orders = shared_orders(db_session(), g.portal_principal)
    return render_template(
        "portal/home.html",
        customer_name=g.portal_customer.name,
        portal_keys=_own_keys(db_session(), g.portal_principal).order_by(PortalPasskey.created_at).all()
        if current_app.config.get("PASSKEYS_ENABLED")
        else [],
        fresh_password=_fresh_password(),
        producer_name=orders[0]["producer_name"] if orders else None,
        orders=orders,
    )


@bp.get("/orders/<uuid:order_id>")
@requires_portal
@handled
def order_page(order_id):
    payload = shared_order(db_session(), g.portal_principal, order_id)
    return render_template(
        "portal/order.html",
        customer_name=payload["customer_name"],
        producer_name=payload["producer_name"],
        order=payload,
    )


@bp.get("/api/orders")
@requires_portal
@handled
def list_orders():
    return jsonify({"orders": shared_orders(db_session(), g.portal_principal)})


@bp.get("/api/orders/<uuid:order_id>")
@requires_portal
@handled
def get_order(order_id):
    return jsonify({"order": shared_order(db_session(), g.portal_principal, order_id)})


@bp.post("/api/orders/<uuid:order_id>/messages")
@limiter.limit("20 per minute", key_func=get_remote_address)
@requires_portal
@handled
def send_message(order_id):
    row = send_customer_message(db_session(), g.portal_principal, order_id, read_contract_body())
    db_session().commit()
    return jsonify({"message": message_dto(row)}), 201


@bp.post("/api/orders/<uuid:order_id>/approvals/<uuid:approval_id>")
@limiter.limit("20 per minute", key_func=get_remote_address)
@requires_portal
@handled
def respond_to_approval(order_id, approval_id):
    row = respond_approval(db_session(), g.portal_principal, order_id, approval_id, read_contract_body())
    db_session().commit()
    return jsonify({"approval_id": str(row.id), "decision": row.decision})


@bp.get("/api/orders/<uuid:order_id>/documents/<uuid:document_id>")
@requires_portal
@handled
def download_document(order_id, document_id):
    row = shared_document(db_session(), g.portal_principal, order_id, document_id)
    extensions = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg", "text/plain": "txt"}
    return send_file(
        BytesIO(row.content),
        mimetype=row.content_type,
        as_attachment=True,
        download_name=f"shared-document-{row.id}.{extensions[row.content_type]}",
        conditional=False,
        max_age=0,
    )


@bp.post("/api/orders/<uuid:order_id>/reorder")
@limiter.limit("10 per minute", key_func=get_remote_address)
@requires_portal
@handled
def reorder(order_id):
    row, created = request_reorder(db_session(), g.portal_principal, order_id, read_contract_body())
    db_session().commit()
    return jsonify({"reorder_request": reorder_dto(row)}), 201 if created else 200


_KEY_REALM = "contract_portal"
_HANDLE_PREFIX = b"portal:"


def _own_keys(db, principal):
    return db.query(PortalPasskey).filter_by(
        org_id=principal.org_id, customer_id=principal.customer_id, principal_id=principal.id
    )


def _fresh_password():
    row = g.portal_session
    return session.get("portal_password_session") == row.token_hash and datetime.now(UTC) - row.created_at < timedelta(
        minutes=10
    )


def _locked_owner(db):
    """Recheck after consuming a challenge so access revocation wins the race."""
    p = g.portal_principal
    owner = (
        db.query(PortalPrincipal)
        .filter_by(org_id=p.org_id, customer_id=p.customer_id, id=p.id, is_active=True)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    live = (
        db.query(PortalSession)
        .filter_by(org_id=p.org_id, principal_id=p.id, id=g.portal_session.id, revoked_at=None)
        .with_for_update()
        .one_or_none()
    )
    if owner is None or live is None or not _fresh_password():
        raise OrderError("Sign in with your portal password again to manage passkeys.", 403)
    return owner


# nosemgrep: route-missing-requires-auth -- public passkey challenge, no account lookup
@bp.post("/api/passkeys/<uuid:customer_id>/login/options")
@limiter.limit("30 per minute", key_func=get_remote_address)
@keys.ceremony
def key_login_options(db, rp, customer_id):
    # No customer lookup or credential list before the user identifies themselves.
    return keys.login_options(db, rp, _KEY_REALM, str(customer_id))


@bp.post("/api/passkeys/<uuid:customer_id>/login")  # nosemgrep: route-missing-requires-auth -- credential exchange
@limiter.limit("10 per minute; 50 per hour", key_func=get_remote_address)
@handled
@keys.ceremony
def key_login(db, rp, customer_id):
    parsed, challenge = keys.assertion(db, _KEY_REALM, str(customer_id))
    handle = parsed.response.user_handle
    if not handle.startswith(_HANDLE_PREFIX) or len(handle) != len(_HANDLE_PREFIX) + 16:
        raise OrderError(SIGN_IN_FAILED, 401)
    with unscoped():
        # As for password login, the globally unique customer ID comes from the
        # producer's link. No org exists in this request until the principal is found.
        principal = (
            db.query(PortalPrincipal)
            .filter(
                PortalPrincipal.customer_id == customer_id,
                PortalPrincipal.id == UUID(bytes=handle[len(_HANDLE_PREFIX) :]),
            )
            .with_for_update()
            .one_or_none()
        )
        if principal is None:
            raise OrderError(SIGN_IN_FAILED, 401)
        key = (
            _own_keys(db, principal)
            .filter(PortalPasskey.credential_id == parsed.raw_id)
            .with_for_update()
            .one_or_none()
        )
        if key is None:
            raise OrderError(SIGN_IN_FAILED, 401)
        valid = keys.verified(rp, key, _HANDLE_PREFIX + principal.id.bytes, parsed, challenge)
        principal, raw = finish_authentication(db, principal, valid, datetime.now(UTC))
        db.commit()
    return signed_in_response(principal, raw, via_passkey=True)


@bp.post("/api/passkeys/register/options")
@limiter.limit("10 per minute", key_func=get_remote_address)
@requires_portal
@handled
@keys.ceremony
def key_register_options(db, rp):
    owner = _locked_owner(db)
    return keys.registration_options(
        db,
        rp,
        _KEY_REALM,
        str(g.portal_session.id),
        _HANDLE_PREFIX + owner.id.bytes,
        f"{owner.email} · {g.portal_customer.name} portal",
        _own_keys(db, owner).all(),
    )


@bp.post("/api/passkeys/register")
@limiter.limit("10 per minute", key_func=get_remote_address)
@requires_portal
@handled
@keys.ceremony
def key_register(db, rp):
    fields = keys.registration(db, rp, _KEY_REALM, str(g.portal_session.id))
    owner = _locked_owner(db)
    key = PortalPasskey(org_id=owner.org_id, customer_id=owner.customer_id, principal_id=owner.id, **fields)
    keys.save(db, key)
    audit(db, owner.org_id, "passkey_added", owner)
    db.commit()
    return jsonify(redirect="/portal")


@bp.post("/api/passkeys/remove/<uuid:key_id>")
@limiter.limit("10 per minute", key_func=get_remote_address)
@requires_portal
@handled
@keys.ceremony
def key_remove(db, rp, key_id):
    owner = _locked_owner(db)
    if not _own_keys(db, owner).filter(PortalPasskey.id == key_id).delete(synchronize_session=False):
        raise OrderError("Passkey unavailable", 404)
    revoke_sessions(db, owner, datetime.now(UTC), keep_session_id=g.portal_session.id)
    audit(db, owner.org_id, "passkey_removed", owner)
    db.commit()
    return jsonify(redirect="/portal")
