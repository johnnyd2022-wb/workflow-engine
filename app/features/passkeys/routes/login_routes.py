"""``/auth/passkey``: a passkey as the second factor, after the password (or Google) at sign-in.

Public by URL, but every call needs the pending second-factor session ``/auth/login`` (or Google sign-in) set,
checked by the same ``load_pending_two_factor_user`` as ``/auth/verify-2fa``. Its own blueprint, not ``auth.*``,
so CSRF stays on. Failures count against the same per-pending-session cap as wrong codes (F6): the fifth wrong
second factor of either kind ends the pending sign-in.
"""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, session

from app.api.routes.auth_routes import (
    SECOND_FACTOR_RATE_LIMIT,
    USE_RELAXED_AUTH_RATE_LIMITS,
    _pending_2fa_rate_limit_key,
    complete_two_factor_login,
    limiter,
    load_pending_two_factor_user,
    reject_second_factor,
)
from app.core.db import db_session
from app.core.security.tenant_scope import tenant_scope
from app.core.utils.log_action import log_action
from app.features.passkeys.config import relying_party
from app.features.passkeys.routes.payloads import LoginOptionsInput, LoginVerifyInput, credential_dict
from app.features.passkeys.services import passkey_service
from app.features.passkeys.services.passkey_service import PasskeyError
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

_LOGIN_SESSION_KEY = "passkey_login_challenge"


def _unavailable():
    return jsonify({"error": "Passkeys aren't available here.", "code": "passkeys_unavailable"}), 404


# Second step of sign-in, so no session yet: PUBLIC in POLICY, gated on the pending 2FA sign-in instead.
# nosemgrep: route-missing-requires-auth
@passkey_login_bp.route("/options", methods=["POST"])
@limiter.limit(
    "1000 per minute" if USE_RELAXED_AUTH_RATE_LIMITS else "10 per minute", key_func=_pending_2fa_rate_limit_key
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
        user, _google_subject, error = load_pending_two_factor_user(db)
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
    session[_LOGIN_SESSION_KEY] = str(ceremony.challenge_id)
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
    challenge_id = session.pop(_LOGIN_SESSION_KEY, None)
    db = db_session()
    try:
        user, google_subject, error = load_pending_two_factor_user(db)
        if error is not None:
            return error
        user_id, user_org_id = user.id, user.org_id
        try:
            with tenant_scope(user_org_id):
                passkey, user_verified = passkey_service.verify_authentication(
                    db, rp, user, challenge_id, credential_dict(data.credential)
                )
        except PasskeyError as exc:
            # Keep the consumed challenge consumed: a rejected attempt can't be replayed either.
            db.commit()
            return reject_second_factor(user_id, user_org_id, exc.message, "passkey")
        passkey_id = str(passkey.id)
        db.commit()
        log_action(
            "passkey_used",
            "user",
            user_id,
            {"passkey_id": passkey_id, "user_verified": user_verified},
            user_org_id,
            user_id,
        )
        return complete_two_factor_login(
            db,
            user,
            google_subject,
            remember_device=data.remember_device,
            device_fingerprint_data=data.device_fingerprint.model_dump(by_alias=True, exclude_unset=True),
            backup_code_used=False,
            audit_details={"method": "passkey"},
        )
    except Exception:
        db.rollback()
        logger.exception("passkey_login_failed")
        return jsonify({"error": "Internal server error"}), 500
