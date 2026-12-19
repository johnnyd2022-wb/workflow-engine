"""``/auth/passkey``: a passkey as the second factor, after the password (or Google) at sign-in; and
``/auth/passkey/passwordless``: a user-verified discoverable passkey on its own (wb AUTH-PASSKEYS-PASSWORDLESS).

Public by URL, but every call needs the pending second-factor session ``/auth/login`` (or Google sign-in) set,
checked by the same ``load_pending_two_factor_user`` as ``/auth/verify-2fa``. Its own blueprint, not ``auth.*``,
so CSRF stays on. Failures count against the same per-pending-session cap as wrong codes (F6): the fifth wrong
second factor of either kind ends the pending sign-in.

Passwordless sign-in has no pending session to gate on: its challenge is bound to nobody, its limits are keyed on
the client IP, and a rejected assertion counts against the account its credential belongs to, like a wrong
password (``record_failed_login``). Success goes through ``complete_two_factor_login``, the same as every other
completed sign-in.
"""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request, session
from flask_limiter.util import get_remote_address

from app.api.routes.auth_routes import (
    SECOND_FACTOR_RATE_LIMIT,
    USE_RELAXED_AUTH_RATE_LIMITS,
    _pending_2fa_rate_limit_key,
    complete_two_factor_login,
    limiter,
    load_pending_two_factor_user,
    record_failed_login,
    reject_second_factor,
)
from app.core.db import db_session
from app.core.security.tenant_scope import tenant_scope
from app.features.passkeys.config import relying_party
from app.features.passkeys.routes.payloads import (
    LoginOptionsInput,
    LoginVerifyInput,
    PasswordlessVerifyInput,
    credential_dict,
)
from app.features.passkeys.routes.pending_login import LOGIN_CHALLENGE_KEY, revoke_pending_login
from app.features.passkeys.services import passkey_service
from app.features.passkeys.services.passkey_service import PasskeyError, PasswordlessRejectedError
from app.observability import get_logger, traced
from app.utils.request_validation import InvalidInputError, read_json

logger = get_logger(__name__)

passkey_login_bp = Blueprint(
    "passkey_login",
    __name__,
    url_prefix="/auth/passkey",
    # The browser side (passkeys.js and the Settings card) is served from here: public, like every static file.
    static_folder="../frontend/static",
    static_url_path="/static",
)


def _unavailable():
    return jsonify({"error": "Passkeys aren't available here.", "code": "passkeys_unavailable"}), 404


LOGIN_OPTIONS_RATE_LIMIT = "10 per minute"  # spec AC18


# Second step of sign-in, so no session yet: PUBLIC in POLICY, gated on the pending 2FA sign-in instead.
# nosemgrep: route-missing-requires-auth
@passkey_login_bp.route("/options", methods=["POST"])
@limiter.limit(
    "1000 per minute" if USE_RELAXED_AUTH_RATE_LIMITS else LOGIN_OPTIONS_RATE_LIMIT,
    key_func=_pending_2fa_rate_limit_key,
)
@traced("auth.passkey_options")
def login_options():
    """Ask for a passkey challenge for the sign-in waiting on its second factor."""
    rp = relying_party(current_app.config)
    if rp is None:
        return _unavailable()
    try:
        read_json(LoginOptionsInput)
    except InvalidInputError as exc:
        return exc.response()
    db = db_session()
    try:
        user, _google_subject, _pending, error = load_pending_two_factor_user(db)
        if error is not None:
            return error
        with tenant_scope(user.org_id):
            ceremony = passkey_service.authentication_options(db, rp, user)
        db.commit()
    except PasskeyError as exc:
        db.rollback()
        return jsonify({"error": exc.message, "code": exc.code}), exc.status
    except Exception:
        db.rollback()
        logger.exception("passkey_login_options_failed")
        return jsonify({"error": "Internal server error"}), 500
    session[LOGIN_CHALLENGE_KEY] = str(ceremony.challenge_id)
    return jsonify({"options": ceremony.options})


# Second step of sign-in, so no session yet: PUBLIC in POLICY, gated on the pending 2FA sign-in instead.
# nosemgrep: route-missing-requires-auth
@passkey_login_bp.route("/verify", methods=["POST"])
@limiter.limit(
    "1000 per minute" if USE_RELAXED_AUTH_RATE_LIMITS else SECOND_FACTOR_RATE_LIMIT,
    key_func=_pending_2fa_rate_limit_key,
)
@traced("auth.passkey_verify")
def login_verify():
    """Finish signing in with a passkey."""
    rp = relying_party(current_app.config)
    if rp is None:
        return _unavailable()
    try:
        data = read_json(LoginVerifyInput)
    except InvalidInputError as exc:
        return exc.response()
    challenge_id = session.pop(LOGIN_CHALLENGE_KEY, None)
    db = db_session()
    try:
        user, google_subject, pending, error = load_pending_two_factor_user(db)
        if error is not None:
            return error
        try:
            with tenant_scope(user.org_id):
                passkey, user_verified = passkey_service.verify_authentication(
                    db, rp, user, challenge_id, credential_dict(data.credential)
                )
        except PasskeyError as exc:
            # Keep the consumed challenge consumed: a rejected attempt can't be replayed either.
            return reject_second_factor(db, pending, exc.message, "passkey")
        return complete_two_factor_login(
            db,
            user,
            google_subject,
            pending,
            remember_device=data.remember_device,
            device_fingerprint_data=data.device_fingerprint.model_dump(by_alias=True, exclude_unset=True),
            backup_code_used=False,
            passkey_used={"passkey_id": str(passkey.id), "user_verified": user_verified},
        )
    except Exception:
        db.rollback()
        logger.exception("passkey_login_failed")
        return jsonify({"error": "Internal server error"}), 500


# --- passwordless (wb AUTH-PASSKEYS-PASSWORDLESS) ---------------------------------------------------------------

PASSWORDLESS_CHALLENGE_KEY = "passkey_passwordless_challenge"
# Every opening of the sign-in modal asks for one (the autofill request), so this allows for a shared office address.
PASSWORDLESS_OPTIONS_RATE_LIMIT = "30 per minute"


def _passwordless_rate_limit_key():
    # Nobody is known before the assertion is verified, so the client is the only key there is.
    return f"passwordless:{get_remote_address()}"


# The first step of sign-in, so no session: PUBLIC in POLICY. Issues only a challenge bound to nobody.
# nosemgrep: route-missing-requires-auth
@passkey_login_bp.route("/passwordless/options", methods=["POST"])
@limiter.limit(
    "1000 per minute" if USE_RELAXED_AUTH_RATE_LIMITS else PASSWORDLESS_OPTIONS_RATE_LIMIT,
    key_func=_passwordless_rate_limit_key,
)
@traced("auth.passkey_passwordless_options")
def passwordless_options():
    """Ask for a challenge to sign in with a passkey alone, without an email or password."""
    rp = relying_party(current_app.config)
    if rp is None:
        return _unavailable()
    try:
        read_json(LoginOptionsInput)
    except InvalidInputError as exc:
        return exc.response()
    db = db_session()
    try:
        ceremony = passkey_service.passwordless_options(db, rp)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("passkey_passwordless_options_failed")
        return jsonify({"error": "Internal server error"}), 500
    session[PASSWORDLESS_CHALLENGE_KEY] = str(ceremony.challenge_id)
    return jsonify({"options": ceremony.options})


# The whole of sign-in, so no session: PUBLIC in POLICY. Verifies the passkey, then signs in.
# nosemgrep: route-missing-requires-auth
@passkey_login_bp.route("/passwordless/verify", methods=["POST"])
@limiter.limit(
    "1000 per minute" if USE_RELAXED_AUTH_RATE_LIMITS else SECOND_FACTOR_RATE_LIMIT,
    key_func=_passwordless_rate_limit_key,
    # Only failures count: people signing in successfully from one office address never use the limit up.
    deduct_when=lambda response: response.status_code != 200,
)
@traced("auth.passkey_passwordless_verify")
def passwordless_verify():
    """Sign in with a passkey alone: it must verify you (fingerprint, face, PIN or screen lock)."""
    rp = relying_party(current_app.config)
    if rp is None:
        return _unavailable()
    try:
        data = read_json(PasswordlessVerifyInput)
    except InvalidInputError as exc:
        return exc.response()
    challenge_id = session.pop(PASSWORDLESS_CHALLENGE_KEY, None)
    db = db_session()
    try:
        try:
            user, passkey, user_verified = passkey_service.verify_passwordless(
                db, rp, challenge_id, credential_dict(data.credential)
            )
        except PasswordlessRejectedError as exc:
            failed_user = exc.user
            db.commit()  # keep the challenge used
            if failed_user is not None:
                with tenant_scope(failed_user.org_id):
                    record_failed_login(
                        db,
                        failed_user,
                        get_remote_address(),
                        request.headers.get("User-Agent", "Unknown"),
                        method="passkey",
                    )
            return jsonify({"error": exc.message, "code": exc.code}), exc.status
        except PasskeyError as exc:
            db.commit()
            return jsonify({"error": exc.message, "code": exc.code}), exc.status
        with tenant_scope(user.org_id):
            # A successful sign-in clears the failure count, as a correct password does.
            user.failed_login_attempts = 0
            user.account_locked_until = None
            db.flush()
        # Whatever this browser was part-way through (a password waiting for its second factor) ends now, and
        # only now: a failed passwordless attempt leaves that fallback alone (spec PL-ASSUMPTION 10).
        revoke_pending_login(db)
        with tenant_scope(user.org_id):
            return complete_two_factor_login(
                db,
                user,
                None,
                None,
                remember_device=False,
                device_fingerprint_data={},
                backup_code_used=False,
                passkey_used={"passkey_id": str(passkey.id), "user_verified": user_verified, "passwordless": True},
            )
    except Exception:
        db.rollback()
        logger.exception("passkey_passwordless_failed")
        return jsonify({"error": "Internal server error"}), 500
