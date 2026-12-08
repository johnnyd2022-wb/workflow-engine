"""``/api/core/passkeys``: a signed-in person's own passkeys. Enrol, list, rename, remove.

Not under ``auth.*``, which ``app_factory`` exempts from CSRF: every write here needs ``X-CSRFToken``.
Every query is the caller's own (``g.current_user``) in their own org; another person's passkey id is a 404.
"""

from __future__ import annotations

from uuid import UUID

from flask import Blueprint, current_app, g, jsonify, request, session

from app.api.routes.auth_routes import limiter
from app.core.db import db_session
from app.core.security.permissions import requires_auth
from app.core.security.two_factor_policy import two_factor_required
from app.core.utils.log_action import log_action
from app.features.passkeys.config import relying_party
from app.features.passkeys.repositories.passkey_repo import PasskeyRepository
from app.features.passkeys.routes import reauth
from app.features.passkeys.routes.payloads import (
    ReauthInput,
    RegisterInput,
    RegistrationOptionsInput,
    RemoveInput,
    RenameInput,
    credential_dict,
)
from app.features.passkeys.services import factors, passkey_service
from app.features.passkeys.services.passkey_service import PasskeyError
from app.features.session_revocation.services.session_ids import end_user_sessions
from app.observability import get_logger
from app.utils.request_validation import InvalidInputError, read_json

logger = get_logger(__name__)

passkeys_bp = Blueprint("passkeys", __name__, url_prefix="/api/core/passkeys", template_folder="../frontend/templates")

_REGISTER_SESSION_KEY = "passkey_register_challenge"
# The passkey being set up again for passwordless sign-in (spec PL12): replaced once the new one is stored.
_REPLACE_SESSION_KEY = "passkey_register_replaces"

DEVICE_LABELS = {"multi_device": "Synced passkey", "single_device": "This device only"}


def passwordless_state(passkey) -> str:
    """Whether a passkey can sign in without a password: "yes", "no" or "unknown" (the browser didn't say)."""
    if passkey.discoverable is None:
        return "unknown"
    return "yes" if passkey.discoverable else "no"


# One bucket for every route here that checks a password (security audit F6).
_reauth_limit = limiter.shared_limit(reauth.REAUTH_RATE_LIMIT, scope=reauth.REAUTH_RATE_SCOPE, key_func=reauth.rate_key)


def _rp_or_404():
    rp = relying_party(current_app.config)
    if rp is None:
        return None, (jsonify({"error": "Passkeys aren't available here.", "code": "passkeys_unavailable"}), 404)
    return rp, None


def _reauth_failed():
    return jsonify({"error": "Confirm your password to continue.", "code": "reauth_required"}), 401


def _platform_from_user_agent() -> str | None:
    agent = request.headers.get("User-Agent", "")
    for needle, label in (
        ("iPhone", "iPhone"),
        ("iPad", "iPad"),
        ("Android", "Android"),
        ("CrOS", "Chromebook"),
        ("Windows", "Windows"),
        ("Macintosh", "Mac"),
        ("Linux", "Linux"),
    ):
        if needle in agent:
            return label
    return None


def serialize(passkey) -> dict:
    """What a person sees about a passkey. The row id is for the API only; no credential id, key or AAGUID."""
    return {
        "id": str(passkey.id),
        "name": passkey.name,
        "device_type": passkey.device_type,
        "device_label": DEVICE_LABELS.get(passkey.device_type, "Passkey"),
        "passwordless": passwordless_state(passkey),
        "created_at": passkey.created_at.isoformat() if passkey.created_at else None,
        "last_used_at": passkey.last_used_at.isoformat() if passkey.last_used_at else None,
    }


def _passkey_id(raw: str) -> UUID | None:
    try:
        return UUID(raw)
    except (TypeError, ValueError):
        return None


def _not_found():
    return jsonify({"error": "Passkey not found."}), 404


@passkeys_bp.route("", methods=["GET"])
@requires_auth
def list_passkeys():
    """List your passkeys, with whether an authenticator app is also on."""
    user = g.current_user
    db = db_session()
    passkeys = PasskeyRepository(db).list_for_user(g.current_org_id, user.id)
    return jsonify(
        {
            "passkeys_enabled": relying_party(current_app.config) is not None,
            "passkeys": [serialize(p) for p in passkeys],
            "totp_enabled": factors.totp_active(user),
            "two_factor_enabled": bool(user.two_factor_enabled),
            "two_factor_required": two_factor_required(user),
        }
    )


@passkeys_bp.route("/reauth", methods=["POST"])
@requires_auth
@_reauth_limit
def confirm_identity():
    """Confirm it's you before changing how you sign in: your password, or a sign-in in the last 10 minutes."""
    try:
        data = read_json(ReauthInput)
    except InvalidInputError as exc:
        return exc.response()
    user = g.current_user
    if not reauth.reauthenticated(user, data.password):
        if data.password:
            log_action("passkey_reauth_failed", "user", user.id, None, user.org_id, user.id)
        return _reauth_failed()
    return jsonify({"confirmed": True})


@passkeys_bp.route("/register/options", methods=["POST"])
@requires_auth
@_reauth_limit
def registration_options():
    """Start adding a passkey. Needs your password, or a sign-in within the last 10 minutes."""
    rp, error = _rp_or_404()
    if error:
        return error
    try:
        data = read_json(RegistrationOptionsInput)
    except InvalidInputError as exc:
        return exc.response()
    user = g.current_user
    db = db_session()
    replacing = None
    if data.replace_passkey_id is not None:
        pid = _passkey_id(data.replace_passkey_id)
        replacing = PasskeyRepository(db).get_for_user(g.current_org_id, user.id, pid) if pid else None
        if replacing is None:
            return _not_found()
    if not reauth.reauthenticated(user, data.password):
        log_action("passkey_reauth_failed", "user", user.id, None, user.org_id, user.id)
        return _reauth_failed()
    try:
        ceremony = passkey_service.registration_options(db, rp, user, replacing=replacing)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("passkey_registration_options_failed")
        return jsonify({"error": "Internal server error"}), 500
    session[_REGISTER_SESSION_KEY] = str(ceremony.challenge_id)
    if replacing is not None:
        session[_REPLACE_SESSION_KEY] = str(replacing.id)
    else:
        session.pop(_REPLACE_SESSION_KEY, None)
    return jsonify({"options": ceremony.options})


@passkeys_bp.route("/register", methods=["POST"])
@requires_auth
@limiter.limit("10 per minute", key_func=reauth.rate_key)
def register_passkey():
    """Finish adding a passkey. If it is your first second factor, backup codes come back once."""
    rp, error = _rp_or_404()
    if error:
        return error
    try:
        data = read_json(RegisterInput)
    except InvalidInputError as exc:
        return exc.response()
    user = g.current_user
    challenge_id = session.pop(_REGISTER_SESSION_KEY, None)
    replaces_id = _passkey_id(session.pop(_REPLACE_SESSION_KEY, None))
    db = db_session()
    replaced = None
    try:
        db.refresh(user, with_for_update={"key_share": True})
        old = PasskeyRepository(db).get_for_user(g.current_org_id, user.id, replaces_id) if replaces_id else None
        passkey = passkey_service.complete_registration(
            db,
            rp,
            user,
            challenge_id,
            credential_dict(data.credential),
            name=data.name or (old.name if old else None),
            platform=_platform_from_user_agent(),
            discoverable=data.credential.discoverable,
        )
        backup_codes = factors.first_factor_added(db, user)
        if old is not None:
            # The new passkey is stored first, so the account is never without it; 2FA and backup codes stay.
            replaced = str(old.id)
            PasskeyRepository(db).delete(old)
        db.commit()
    except PasskeyError as exc:
        db.commit()  # Persist challenge consumption on a rejected ceremony.
        return jsonify({"error": exc.message, "code": exc.code}), exc.status
    except Exception:
        db.rollback()
        logger.exception("passkey_registration_failed")
        return jsonify({"error": "Internal server error"}), 500

    details = {
        "passkey_id": str(passkey.id),
        "device_type": passkey.device_type,
        "first_factor": backup_codes is not None,
        "ip_address": request.remote_addr,
    }
    log_action("passkey_added", "user", user.id, details, user.org_id, user.id)
    if replaced:
        log_action(
            "passkey_removed",
            "user",
            user.id,
            {"passkey_id": replaced, "last_factor": False, "replaced_by": str(passkey.id)},
            user.org_id,
            user.id,
        )
    from app.core.utils.emit_event import emit_event

    emit_event(
        event_type="user.passkey_added",
        entity_type="user",
        entity_id=user.id,
        org_id=user.org_id,
        actor_id=user.id,
        actor_label=user.email,
        payload={"device_type": passkey.device_type},
    )
    return jsonify({"passkey": serialize(passkey), "backup_codes": backup_codes})


@passkeys_bp.route("/<passkey_id>", methods=["PATCH"])
@requires_auth
@limiter.limit("30 per minute", key_func=reauth.rate_key)
def rename_passkey(passkey_id: str):
    """Rename one of your passkeys (1-64 characters)."""
    try:
        data = read_json(RenameInput)
    except InvalidInputError as exc:
        return exc.response()
    pid = _passkey_id(passkey_id)
    user = g.current_user
    db = db_session()
    passkey = PasskeyRepository(db).get_for_user(g.current_org_id, user.id, pid) if pid else None
    if passkey is None:
        return _not_found()
    try:
        name = passkey_service.clean_name(data.name)
    except PasskeyError as exc:
        return jsonify({"error": exc.message, "code": exc.code}), exc.status
    if name is None:
        return jsonify({"error": "Give the passkey a name of up to 64 characters.", "code": "invalid_name"}), 400
    passkey.name = name
    db.commit()
    log_action("passkey_renamed", "user", user.id, {"passkey_id": str(passkey.id)}, user.org_id, user.id)
    return jsonify({"passkey": serialize(passkey)})


@passkeys_bp.route("/<passkey_id>", methods=["DELETE"])
@requires_auth
@_reauth_limit
def remove_passkey(passkey_id: str):
    """Remove one of your passkeys. Removing your last second factor needs your password, and is refused while
    your organisation requires administrators to use two-factor authentication."""
    try:
        data = read_json(RemoveInput) if request.get_data() else RemoveInput()
    except InvalidInputError as exc:
        return exc.response()
    pid = _passkey_id(passkey_id)
    user = g.current_user
    db = db_session()
    # Lock the person's row first, so two removals (or a removal and turning the authenticator app off) can't
    # both see "another factor remains" and leave 2FA on with nothing but backup codes (security audit F3).
    db.refresh(user, with_for_update={"key_share": True})
    passkey = PasskeyRepository(db).get_for_user(g.current_org_id, user.id, pid) if pid else None
    if passkey is None:
        db.rollback()
        return _not_found()

    last_factor = factors.is_last_factor(db, user)
    if last_factor:
        if two_factor_required(user):
            db.rollback()
            return jsonify(
                {
                    "error": "Administrators must keep two-factor authentication on. Add another passkey or an "
                    "authenticator app first.",
                    "code": "two_factor_required",
                }
            ), 403
        # Strictly the password here; only an account without one may lean on a recent sign-in.
        reauthed = reauth.password_ok(user, data.password) or (not user.password_hash and reauth.signed_in_recently())
        if not reauthed:
            db.rollback()
            log_action("passkey_reauth_failed", "user", user.id, None, user.org_id, user.id)
            return _reauth_failed()

    removed_id = str(passkey.id)
    try:
        PasskeyRepository(db).delete(passkey)
        cleared = factors.turn_off_two_factor(db, user) if last_factor else None
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("passkey_removal_failed")
        return jsonify({"error": "Internal server error"}), 500

    # A second factor is gone: the person's other sessions end, this one stays (SESSION-END-ON-ACCOUNT-CHANGE).
    end_user_sessions(db, user, keep_current=True)
    details = {"passkey_id": removed_id, "last_factor": last_factor, **(cleared or {})}
    log_action("passkey_removed", "user", user.id, details, user.org_id, user.id)
    if last_factor:
        log_action("2fa_disabled", "user", user.id, {"via": "passkey_removed", **cleared}, user.org_id, user.id)
    from app.core.utils.emit_event import emit_event

    emit_event(
        event_type="user.passkey_removed",
        entity_type="user",
        entity_id=user.id,
        org_id=user.org_id,
        actor_id=user.id,
        actor_label=user.email,
        payload={"last_factor": last_factor},
    )
    return jsonify({"removed": True, "two_factor_enabled": bool(user.two_factor_enabled)})
