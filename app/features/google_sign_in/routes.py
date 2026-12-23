"""Google login and password-confirmed account linking in a separate feature slice."""

import hashlib
import hmac
import secrets
import time
from typing import Literal
from uuid import UUID

from flask import Blueprint, current_app, g, jsonify, redirect, render_template, request, session
from flask_limiter.util import get_remote_address

from app.api.routes.auth_payloads import InviteToken, Password
from app.api.routes.auth_routes import limiter, rotate_session
from app.core.db import db_session
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import User
from app.core.db.models.user_identity import UserIdentity
from app.core.security.auth_service import AuthService
from app.core.security.people import PeopleError, validate_new_password
from app.core.security.permissions import requires_auth
from app.core.security.tenant_scope import unscoped
from app.core.security.two_factor_policy import ENROLLMENT_PAGE, enrollment_required
from app.core.utils.log_action import log_action
from app.features.google_sign_in.oidc import callback_state, exchange_verified_identity, google_client
from app.features.google_sign_in.service import (
    PROVIDER,
    GoogleSignInError,
    assert_account_available,
    resolve_identity,
    trusted_second_factor,
    workspace_domain,
)
from app.features.mcp_oauth.services import pending_authorization
from app.features.passkeys.routes import reauth
from app.features.passkeys.routes.pending_login import revoke_pending_login, start_pending_login
from app.features.phone_app.hand_back import mark_state
from app.features.session_revocation.services.session_ids import cut_streams, end_user_sessions
from app.observability import get_logger
from app.utils.request_validation import InvalidInputError, JsonInput, read_form, read_json

logger = get_logger(__name__)
google_auth_bp = Blueprint("google_auth", __name__, url_prefix="/auth/google", template_folder="frontend")
FLOW_SECONDS = 600


class InviteInput(JsonInput):
    token: InviteToken


class ConfirmPasswordInput(JsonInput):
    password: Password


class SecondFactorInput(JsonInput):
    trust: Literal["yes", "no"]
    enforced: Literal["yes"] | None = None
    password: Password | None = None


class NewPasswordInput(ConfirmPasswordInput):
    password_confirm: Password


def _read_payload[Payload: JsonInput](schema: type[Payload]) -> Payload:
    return read_json(schema) if request.is_json else read_form(schema)


def _field_error(error: InvalidInputError):
    if request.is_json:
        return error.response()
    return _error(str(error))


def _password_version(user):
    return hashlib.sha256(user.password_hash.encode()).hexdigest()


def _error(
    message="Google sign-in could not be completed. Use your password or contact your administrator.", status=400
):
    if request.is_json:
        return jsonify({"error": message}), status
    return render_template("google_sign_in.html", error=message), status


def _begin(mode, *, user=None, invite_token=None):
    client = google_client()
    # Keep only one outstanding flow. CSRF protects this POST; Authlib additionally
    # saves and verifies state, nonce, redirect URI and the S256 code verifier.
    for key in list(session):
        if key.startswith("_state_google_"):
            session.pop(key, None)
    state = mark_state(secrets.token_urlsafe(32))
    nonce = secrets.token_urlsafe(32)
    flow = {"mode": mode, "state": state, "nonce": nonce, "created_at": time.time()}
    if user is not None:
        flow.update(user_id=str(user.id), org_id=str(user.org_id), password_version=_password_version(user))
    if invite_token:
        flow["invite_token"] = invite_token
    # Even a login initiated while signed in must never silently switch accounts.
    flow["current_user_id"] = session.get("user_id")
    session["google_flow"] = flow
    response = client.authorize_redirect(
        current_app.config["GOOGLE_REDIRECT_URI"], state=state, nonce=nonce, prompt="select_account"
    )
    response.headers["Cache-Control"] = "no-store"
    return response


# Deliberately public authentication entry point; classified PUBLIC in POLICY.
# nosemgrep: route-missing-requires-auth
@google_auth_bp.route("/start", methods=["POST"])
@limiter.limit("10 per minute")
def start():
    try:
        return _begin("login")
    except GoogleSignInError:
        return _error()


# Deliberately public authentication entry point; classified PUBLIC in POLICY.
# nosemgrep: route-missing-requires-auth
@google_auth_bp.route("/invite", methods=["POST"])
@limiter.limit("10 per minute")
def invite():
    from app.api.routes.auth_routes import _pending_invite_user

    try:
        token = _read_payload(InviteInput).token
    except InvalidInputError as exc:
        return _field_error(exc)
    db = db_session()
    user = _pending_invite_user(db, token)
    if user is None or session.get("user_id"):
        return _error()
    try:
        assert_account_available(db, user, invited=True)
        return _begin("invite", invite_token=token)
    except GoogleSignInError:
        return _error()


@google_auth_bp.route("/link", methods=["POST"])
@requires_auth
@limiter.limit("5 per minute")
def link():
    user = g.current_user
    try:
        password = _read_payload(ConfirmPasswordInput).password
    except InvalidInputError as exc:
        return _field_error(exc)
    if not AuthService.verify_password(password, user.password_hash):
        return _error("Confirm your current password to link Google.", 401)
    try:
        assert_account_available(db_session(), user)
        return _begin("link", user=user)
    except GoogleSignInError:
        return _error()


# Deliberately public authentication entry point; classified PUBLIC in POLICY.
# nosemgrep: route-missing-requires-auth
@google_auth_bp.route("/callback", methods=["GET"])
@limiter.limit("20 per minute")
def callback():
    flow = session.pop("google_flow", None)
    state = callback_state()
    if (
        not isinstance(flow, dict)
        or state is None
        or not hmac.compare_digest(state, flow.get("state", ""))
        or time.time() - flow.get("created_at", 0) > FLOW_SECONDS
        or flow.get("current_user_id") != session.get("user_id")
    ):
        return _error()
    db = db_session()
    try:
        claims = exchange_verified_identity(flow["nonce"])
        linking_user = None
        if flow["mode"] == "link":
            if session.get("user_id") != flow.get("user_id") or session.get("org_id") != flow.get("org_id"):
                raise GoogleSignInError("Account changed during linking")
            linking_user = db.query(User).filter_by(id=UUID(flow["user_id"]), org_id=UUID(flow["org_id"])).one_or_none()
            if linking_user is None or not hmac.compare_digest(
                _password_version(linking_user), flow["password_version"]
            ):
                raise GoogleSignInError("Password changed during linking")
        user = resolve_identity(
            db,
            claims,
            linking_user=linking_user,
            invite_token=flow.get("invite_token"),
            current_user_id=flow.get("current_user_id"),
        )
        user.failed_login_attempts = 0
        user.account_locked_until = None
        db.commit()
        if flow["mode"] == "link":
            log_action("google_identity_linked", "user", user.id, None, user.org_id, user.id)
            return redirect("/core/settings?google=linked")
        if flow["mode"] == "invite":
            log_action("accept_invite_google", "user", user.id, None, user.org_id, user.id)
        revoke_pending_login(db)
        rotate_session()
        trusted = user.two_factor_enabled and trusted_second_factor(db, user, claims)
        if user.two_factor_enabled and not trusted:
            start_pending_login(db, user)
            session["pending_auth_method"] = "google"
            session["pending_google_sub"] = claims["sub"]
            return redirect("/auth/google/challenge")
        session.update(AuthService(db).generate_session(user))
        session["session_timeout_minutes"] = user.session_timeout_minutes
        record_google_session(user, claims["sub"], second_factor="google_workspace" if trusted else None)
        if enrollment_required(user):
            return redirect(ENROLLMENT_PAGE)
        # Signed in for an AI assistant's connection request? Go back to its consent page.
        return redirect(pending_authorization.take_url() or "/dashboard")
    except Exception as exc:
        db.rollback()
        # Provider errors can contain token/code/credentials. Never log their text.
        logger.warning("google_sign_in_rejected", reason=type(exc).__name__)
        return _error()
    finally:
        for key in list(session):
            if key.startswith("_state_google_"):
                session.pop(key, None)


def validate_pending_google(db, user, subject):
    assert_account_available(db, user, signing_in=True)
    identity = (
        db.query(UserIdentity)
        .filter_by(org_id=user.org_id, user_id=user.id, provider=PROVIDER, subject=subject)
        .one_or_none()
    )
    if identity is None:
        raise GoogleSignInError("Google identity was unlinked during sign-in")


def record_google_session(user, subject, *, second_factor=None):
    """Called only after the second-factor gate: a local factor, or ``second_factor`` naming what the
    organisation trusts instead."""
    session["auth_method"] = "google"
    session["google_sub"] = subject
    session["google_authenticated_at"] = time.time()
    log_action(
        "login_google",
        "user",
        user.id,
        {
            "authentication_method": "google",
            **({"second_factor": second_factor} if second_factor else {}),
            "ip_address": get_remote_address(),
            "user_agent": request.headers.get("User-Agent", "")[:200],
        },
        user.org_id,
        user.id,
    )


# Deliberately public authentication entry point; classified PUBLIC in POLICY.
# nosemgrep: route-missing-requires-auth
@google_auth_bp.route("/challenge", methods=["GET"])
def challenge():
    if session.get("pending_auth_method") != "google" or not session.get("pending_2fa_user_id"):
        return redirect("/?login=1")
    return render_template("google_sign_in.html", requires_2fa=True, offer_passkey=_pending_user_has_passkey())


def _pending_user_has_passkey() -> bool:
    """Offer "Use your passkey" first when the person signing in has one (wb AUTH-PASSKEYS)."""
    if not current_app.config.get("PASSKEYS_ENABLED"):
        return False
    from app.features.passkeys.repositories.passkey_repo import PasskeyRepository

    try:
        user_id = UUID(session["pending_2fa_user_id"])
    except (TypeError, ValueError):
        return False
    with unscoped():  # nobody is signed in yet: the pending session names the person, who names the organisation
        user = db_session().query(User).filter_by(id=user_id).one_or_none()
        return bool(user and PasskeyRepository(db_session()).count_for_user(user.org_id, user.id))


@google_auth_bp.route("/methods", methods=["GET"])
@requires_auth
def methods():
    user = g.current_user
    identities = db_session().query(UserIdentity).filter_by(org_id=user.org_id, user_id=user.id).all()
    return jsonify(
        {
            "google_enabled": current_app.config.get("GOOGLE_SIGN_IN_ENABLED", False),
            "password_available": bool(user.password_hash),
            "identities": [{"provider": i.provider, "email": i.email_at_link} for i in identities],
        }
    )


@google_auth_bp.route("/unlink", methods=["POST"])
@requires_auth
@limiter.limit("5 per minute")
def unlink():
    user = g.current_user
    try:
        password = _read_payload(ConfirmPasswordInput).password
    except InvalidInputError as exc:
        return _field_error(exc)
    if not AuthService.verify_password(password, user.password_hash):
        return _error("Confirm your password before unlinking Google. A password must remain available.", 401)
    db = db_session()
    try:
        assert_account_available(db, user)
        db.query(UserIdentity).filter_by(org_id=user.org_id, user_id=user.id, provider=PROVIDER).delete()
        db.commit()
        for key in ("google_sub", "google_authenticated_at"):
            session.pop(key, None)
        # A sign-in method is gone: sessions it signed in on other devices end, this one stays
        # (SESSION-END-ON-ACCOUNT-CHANGE).
        end_user_sessions(db, user, keep_current=True)
        log_action("google_identity_unlinked", "user", user.id, None, user.org_id, user.id)
        return redirect("/core/settings?google=unlinked")
    except GoogleSignInError:
        return _error()


@google_auth_bp.route("/second-factor", methods=["POST"])
@requires_auth
@limiter.shared_limit(reauth.REAUTH_RATE_LIMIT, scope=reauth.REAUTH_RATE_SCOPE, key_func=reauth.rate_key)
def second_factor():
    """An admin says whether Google is enough on its own for the organisation's Workspace domain.

    Google never tells us whether 2-Step Verification was used, so this is the admin's word that their
    Workspace enforces it. The domain is always the one of the admin's own linked Google account."""
    try:
        data = _read_payload(SecondFactorInput)
    except InvalidInputError as exc:
        return _field_error(exc)
    user = g.current_user
    db = db_session()
    org = db.query(Organisation).filter(Organisation.id == user.org_id).with_for_update().one()
    if data.trust == "yes":
        identity = (
            db.query(UserIdentity).filter_by(org_id=user.org_id, user_id=user.id, provider=PROVIDER).one_or_none()
        )
        domain = workspace_domain(identity.email_at_link) if identity else None
        if not current_app.config.get("GOOGLE_SIGN_IN_ENABLED") or domain is None:
            db.rollback()
            return _error("Link your own Google Workspace account first. A personal Gmail account can't be used.")
        if not user.two_factor_enabled:
            db.rollback()
            return _error("Turn on two-factor authentication for your own account first.", 403)
        if data.enforced != "yes":
            db.rollback()
            return _error("Confirm that your Google Workspace enforces 2-Step Verification for everyone.")
        if not (reauth.password_ok(user, data.password) if data.password else reauth.signed_in_recently()):
            db.rollback()
            return _error("Confirm your current password to change this.", 401)
        org.google_second_factor_domain = domain
    else:
        domain, org.google_second_factor_domain = org.google_second_factor_domain, None
    db.commit()
    action = "google_second_factor_trusted" if data.trust == "yes" else "google_second_factor_untrusted"
    log_action(action, "organisation", user.org_id, {"domain": domain}, user.org_id, user.id)
    return redirect("/core/settings?google=second-factor")


@google_auth_bp.route("/password", methods=["POST"])
@requires_auth
@limiter.limit("5 per minute")
def set_password():
    """Google-only invite accounts may add a recovery password after fresh sign-in."""
    user = g.current_user
    db = db_session()
    identity = db.query(UserIdentity).filter_by(org_id=user.org_id, user_id=user.id, provider=PROVIDER).one_or_none()
    if (
        user.password_hash
        or identity is None
        or session.get("auth_method") != "google"
        or session.get("google_sub") != identity.subject
        or time.time() - session.get("google_authenticated_at", 0) > FLOW_SECONDS
    ):
        return _error("Sign in with Google again before adding a password.", 401)
    try:
        data = _read_payload(NewPasswordInput)
    except InvalidInputError as exc:
        return _field_error(exc)
    try:
        assert_account_available(db, user)
        validate_new_password(data.password, data.password_confirm)
        user.password_hash = AuthService.hash_password(data.password)
        db.commit()
        log_action("google_account_password_added", "user", user.id, None, user.org_id, user.id)
        rotate_session()
        session.update(AuthService(db).generate_session(user))
        session["session_timeout_minutes"] = user.session_timeout_minutes
        # The new password ended the other sessions (GL-A02); their Pulse streams end too.
        cut_streams(db, user.id, user.org_id)
        return redirect("/core/settings?google=password-added")
    except (GoogleSignInError, PeopleError):
        return _error("Use a valid password and matching confirmation.")


@google_auth_bp.app_context_processor
def inject_google_account():
    def google_account():
        user = getattr(g, "current_user", None)
        if user is None:
            return {"linked": None, "password_available": False}
        identity = (
            db_session()
            .query(UserIdentity)
            .filter_by(org_id=user.org_id, user_id=user.id, provider=PROVIDER)
            .one_or_none()
        )
        return {
            "linked": identity,
            "password_available": bool(user.password_hash),
            "domain": workspace_domain(identity.email_at_link) if identity else None,
            "trusted_domain": g.current_org.google_second_factor_domain if getattr(g, "current_org", None) else None,
        }

    return {"google_account": google_account}


@google_auth_bp.after_request
def secure_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response
