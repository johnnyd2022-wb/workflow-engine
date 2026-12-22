"""Settings -> Close account, the closed-account page, and reopening (ACCOUNT-CLOSE)."""

from __future__ import annotations

from typing import Annotated
from zoneinfo import ZoneInfo

from flask import Blueprint, current_app, g, jsonify, redirect, render_template, request, session
from pydantic import StringConstraints

from app.api.routes.auth_routes import limiter
from app.core.db import db_session
from app.core.db.models.organisation import OrganisationStatus
from app.core.db.models.user import User
from app.core.security.auth_service import AuthService
from app.core.security.permissions import requires_auth
from app.core.security.tenant_scope import tenant_scope, unscoped
from app.core.security.two_factor_policy import enrollment_required
from app.features.account_closure import service
from app.features.passkeys.config import relying_party
from app.features.passkeys.routes import reauth
from app.features.passkeys.routes.payloads import AuthenticationCredential, credential_dict
from app.features.passkeys.services import passkey_service
from app.features.passkeys.services.passkey_service import PasskeyError
from app.observability import get_logger
from app.utils.request_validation import InvalidInputError, JsonInput, read_json

logger = get_logger(__name__)

bp = Blueprint(
    "account_closure",
    __name__,
    template_folder="templates",
    static_folder="static",
    static_url_path="/static/account-close",
)

CLOSED_PAGE = "/account/closed"
_NZ = ZoneInfo("Pacific/Auckland")
_CHALLENGE_KEY = "account_close_passkey_challenge"

# Endpoints a closing organisation's admin may still reach (spec AC7); everything else is refused.
CLOSING_ALLOWED = frozenset(
    {
        "auth.logout",
        "auth.get_current_user",
        "auth.get_csrf_token",
        "account_closure.closed_page",
        "account_closure.closure_status",
        "account_closure.reopen",
        "data_export.download_records",
    }
)


class CloseInput(JsonInput):
    confirm_name: Annotated[str, StringConstraints(max_length=300)]
    totp_code: Annotated[str, StringConstraints(pattern=r"^\s*\d{6}\s*$")] | None = None
    credential: AuthenticationCredential | None = None


def _second_factor_ok(db, user: User, data: CloseInput) -> bool:
    """A TOTP code from the person's authenticator app, or a passkey assertion against a challenge this
    session asked for. Either is checked now: an earlier sign-in doesn't count."""
    if data.totp_code:
        return AuthService(db).verify_totp(user, data.totp_code.strip())
    if data.credential is not None:
        rp = relying_party(current_app.config)
        challenge_id = session.pop(_CHALLENGE_KEY, None)
        if rp is None or challenge_id is None:
            return False
        try:
            with tenant_scope(user.org_id):
                # verify_authentication expects the account row held while the passkey's counter is checked.
                db.refresh(user, with_for_update={"key_share": True})
                passkey_service.verify_authentication(db, rp, user, challenge_id, credential_dict(data.credential))
            db.flush()
            return True
        except PasskeyError:
            return False
    return False


@bp.post("/api/core/account/close/passkey-options")
@requires_auth
@limiter.shared_limit(reauth.REAUTH_RATE_LIMIT, scope=reauth.REAUTH_RATE_SCOPE, key_func=reauth.rate_key)
def passkey_options():
    user = g.current_user
    if not service.can_close(user):
        return jsonify({"error": "Only an administrator can close the account.", "code": "forbidden"}), 403
    rp = relying_party(current_app.config)
    if rp is None:
        return jsonify({"error": "Passkeys are not available.", "code": "passkeys_unavailable"}), 404
    db = db_session()
    try:
        with tenant_scope(user.org_id):
            ceremony = passkey_service.authentication_options(db, rp, user)
        db.commit()
    except PasskeyError as exc:
        db.rollback()
        return jsonify({"error": exc.message, "code": exc.code}), exc.status
    session[_CHALLENGE_KEY] = str(ceremony.challenge_id)
    return jsonify({"options": ceremony.options})


@bp.post("/api/core/account/close")
@requires_auth
@limiter.shared_limit(reauth.REAUTH_RATE_LIMIT, scope=reauth.REAUTH_RATE_SCOPE, key_func=reauth.rate_key)
def close_account():
    try:
        data = read_json(CloseInput)
    except InvalidInputError as exc:
        return exc.response()
    user = g.current_user
    db = db_session()
    ok = service.can_close(user) and user.two_factor_enabled and _second_factor_ok(db, user, data)
    try:
        result = service.close_org(db, user, confirm_name=data.confirm_name, second_factor_ok=ok)
    except service.ClosureError as exc:
        db.rollback()
        return jsonify(exc.body()), exc.status
    # This browser is signed out too: the admin signs in again to reopen.
    session.clear()  # nosemgrep: bize-session-clear-without-rotate
    session.modified = True
    return jsonify(
        {
            "closed": True,
            "grace_until": result.closure.grace_until.isoformat(),
            "xero_disconnected": result.xero_revoked,
            "assistant_grants_revoked": result.grants_revoked,
        }
    )


@bp.get("/api/core/account/closure")
@requires_auth
def closure_status():
    user, org = g.current_user, g.current_org
    closure = service.open_closure(db_session(), org.id)
    body = {"status": org.status.value, "org_name": org.name, "can_manage": service.can_close(user)}
    if closure is not None:
        body.update(
            closed_at=closure.closed_at.isoformat(),
            grace_until=closure.grace_until.isoformat(),
            closed_by=_closed_by(closure),
        )
    return jsonify(body)


@bp.post("/api/core/account/reopen")
@requires_auth
def reopen():
    db = db_session()
    try:
        closure = service.reopen_org(db, g.current_user)
    except service.ClosureError as exc:
        db.rollback()
        return jsonify(exc.body()), exc.status
    return jsonify({"reopened": True, "reopened_at": closure.reopened_at.isoformat()})


@bp.get(CLOSED_PAGE)
@requires_auth
def closed_page():
    org = g.current_org
    if org.status != OrganisationStatus.CLOSING:
        return redirect("/dashboard")
    closure = service.open_closure(db_session(), org.id)
    return render_template(
        "account_closure/closed.html",
        org_name=org.name,
        closure=closure,
        # The business's own day, not UTC's (NZ only today).
        closed_on=closure.closed_at.astimezone(_NZ).strftime("%-d %B %Y") if closure else None,
        erased_on=closure.grace_until.astimezone(_NZ).strftime("%-d %B %Y") if closure else None,
        closed_by=_closed_by(closure) if closure else None,
        # Until they set up 2FA (after reopening) the policy refuses them the records.
        needs_two_factor=enrollment_required(g.current_user),
    )


def _closed_by(closure) -> str:
    """D5: the other admins see who closed it. A name, never an id."""
    with unscoped():
        person = db_session().query(User).filter(User.id == closure.closed_by_user_id).one_or_none()
    if person is None:
        return "An administrator"
    name = " ".join(p for p in (person.first_name, person.last_name) if p)
    return name or person.email


def closing_gate(user, org):
    """Called by tenant_context for a signed-in session whose organisation is CLOSING.

    Returns None to let the request through, or a response. Raises for a session that must end.
    """
    from flask import abort

    db = db_session()
    closure = service.open_closure(db, org.id)
    if not service.can_close(user) or service.grace_over(closure):
        session.clear()  # nosemgrep: bize-session-clear-without-rotate
        session.modified = True
        abort(401, service.CLOSED_MESSAGE)
    endpoint = request.endpoint or ""
    if (
        endpoint in CLOSING_ALLOWED
        or endpoint == "static"
        or endpoint.endswith(".static")
        or ".serve_" in endpoint
        or endpoint.startswith("serve_")
    ):
        return None
    if (
        request.path.startswith("/api/")
        or request.method != "GET"
        or request.accept_mimetypes.best == "application/json"
    ):
        return jsonify({"error": service.CLOSED_MESSAGE, "code": "account_closed"}), 403
    return redirect(CLOSED_PAGE)


def sign_in_refusal(db, user):
    """For /auth/login after a correct password: a response refusing sign-in to a closed account, or None.

    Only reachable with the right password, so saying why doesn't help anyone enumerate accounts."""
    from app.core.db.models.organisation import Organisation

    with unscoped():
        org = db.query(Organisation).filter(Organisation.id == user.org_id).one_or_none()
    if org is None or org.status != OrganisationStatus.CLOSING:
        return None
    if service.may_reopen(db, user):
        return None
    return jsonify({"error": service.CLOSED_MESSAGE, "code": "account_closed"}), 403
