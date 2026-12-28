"""Authentication routes"""

import io
import os
import re
from datetime import UTC, datetime
from uuid import UUID

import pyotp
import qrcode
from flask import Blueprint, current_app, g, jsonify, make_response, request, session
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

from app.api.middleware.session_security import (
    DEFAULT_SESSION_TIMEOUT_MINUTES,
    MAX_SESSION_TIMEOUT_MINUTES,
    MIN_SESSION_TIMEOUT_MINUTES,
)
from app.api.routes.auth_payloads import (
    INVITE_TOKEN_PATTERN,
    AcceptInviteInput,
    ChangePasswordInput,
    EnableTwoFactorInput,
    LoginInput,
    PasswordPolicyInput,
    SessionTimeoutInput,
    SignupInput,
    UserSettingsInput,
    VerifyTwoFactorInput,
)
from app.core.db import db_session
from app.core.db.models.trusted_device import TrustedDevice
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.core.db.repositories.trusted_device_repo import TrustedDeviceRepository
from app.core.db.repositories.user_repo import EmailConflictError, UserRepository
from app.core.security import org_access
from app.core.security.access_policy import access_expired, role_label_for
from app.core.security.auth_service import AuthService
from app.core.security.org_manager import OrgManager
from app.core.security.people import (
    PeopleError,
    hash_invite_token,
    permission_list,
    validate_email,
    validate_new_password,
)
from app.core.security.permissions import requires_auth
from app.core.security.tenant_scope import tenant_scope, unscoped
from app.core.security.two_factor_policy import ENROLLMENT_PAGE, enrollment_required, two_factor_required
from app.core.utils.log_action import log_action
from app.features.mcp_oauth.services import pending_authorization
from app.features.passkeys.repositories.pending_login_repo import PendingLoginRepository
from app.features.passkeys.routes import reauth
from app.features.passkeys.routes.payloads import RemoveInput
from app.features.passkeys.routes.pending_login import (
    clear_pending_login,
    pending_login_ids,
    revoke_pending_login,
    start_pending_login,
)
from app.features.passkeys.services.factors import passkey_count
from app.features.session_revocation.services.session_ids import (
    cut_streams,
    end_user_sessions,
    revoke_current_session,
)
from app.observability import get_logger, start_span, traced
from app.ui.legal import TERMS_VERSION
from app.utils.request_validation import InvalidInputError, read_json

logger = get_logger(__name__)

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")


# Relaxed limits: CI jobs (GitLab sets CI / GITLAB_CI) and any process running with
# ENVIRONMENT=test (integration tests start Flask with ENVIRONMENT=test; CI vars may not
# always be visible to the server subprocess). Without this, signup/login fall back to
# 5/minute keyed by IP when email is not parsed — the full pytest suite exceeds that.
#
# SECURITY: this is gated on an ALLOWLIST of environments, not a denylist of production.
# The CI/GITLAB_CI variables are ambient and attacker-irrelevant but operator-fallible —
# anything from a build container that also serves traffic to a stray `export CI=true` in
# a deploy script would, under a plain `if CI: relax`, silently raise the login limit to
# 1000/minute and disable brute-force protection with no error and no log line. Requiring
# ENVIRONMENT to be explicitly one of the non-production environments makes the dangerous
# case fail closed: an unset, misspelled, or unexpected ENVIRONMENT keeps the strict
# limits, and no combination of CI variables can relax them in production.
_RELAXABLE_ENVIRONMENTS = frozenset({"local", "test"})
_ENVIRONMENT = os.getenv("ENVIRONMENT", "local").strip().lower()

USE_RELAXED_AUTH_RATE_LIMITS = _ENVIRONMENT in _RELAXABLE_ENVIRONMENTS and (
    os.getenv("CI", "").lower() == "true" or os.getenv("GITLAB_CI", "").lower() == "true" or _ENVIRONMENT == "test"
)

if USE_RELAXED_AUTH_RATE_LIMITS:
    # Loud on purpose: if this ever appears in a production log, the gate above was
    # misconfigured and auth brute-force protection is effectively off.
    logger.warning(
        "auth_rate_limits_relaxed",
        environment=_ENVIRONMENT,
        reason="non-production environment with CI/test markers set",
    )


# CRITICAL: Custom rate limiting key function that combines IP + email/account
# This prevents attackers from bypassing rate limits by using different IPs
def get_rate_limit_key():
    """Generate rate limit key combining IP address and email/account identifier

    CRITICAL: Combines IP + email to prevent distributed brute force attacks
    This ensures rate limits apply per account, not just per IP
    """
    ip = get_remote_address()
    # Try to get email from request body (for login/signup endpoints)
    try:
        data = None
        if request.is_json:
            data = request.get_json(silent=True) or {}
        else:
            # Some clients send JSON with a Content-Type Flask does not treat as is_json
            ct = (request.content_type or "").lower()
            if "application/json" in ct or ct.endswith("+json"):
                data = request.get_json(silent=True) or {}
        if data:
            email = (data.get("email") or "").lower().strip()
            if email:
                # False positive (see nosemgrep below): this is a rate-limiter *key*
                # (Flask-Limiter's key_func), never sent to the client as a response body,
                # so there is no XSS/injection surface here — unlike an f-string returned
                # directly from a Flask view.
                return f"{ip}:{email}"  # nosemgrep: directly-returned-format-string
    except Exception:
        pass
    # Fallback to IP-only if email not available
    return ip


# Create a limiter instance with custom key function (will be initialized with app in app_factory)
# No default limits: rate limiting is applied only to routes carrying an explicit
# @limiter.limit (login, signup, accept-invite, verify-2fa, some CM portal routes, telemetry).
limiter = Limiter(key_func=get_rate_limit_key)

# F6 (.agents/reports/auth/security-audit.md): /auth/verify-2fa had no brute-force
# throttle, so anyone holding a password could guess codes without limit. Two layers:
# a rate limit keyed on the account being verified (not the IP, which an attacker can
# rotate; not the email, which this request doesn't carry), and a cap on wrong codes per
# pending session, after which the password has to be entered again. The account key
# matters because /auth/login resets the account's failure counter on every correct
# password, so a per-session cap alone could be sidestepped by logging in again.
MAX_2FA_FAILURES_PER_PENDING_SESSION = 5


def _pending_2fa_rate_limit_key():
    pending = session.get("pending_2fa_user_id")
    return f"2fa:{pending}" if pending else f"2fa-ip:{get_remote_address()}"


# The second-factor limit for /auth/verify-2fa and /auth/passkey/verify. Same rate and key, but Flask-Limiter counts
# each route on its own; what the two do share is MAX_2FA_FAILURES_PER_PENDING_SESSION, which ends the pending
# sign-in after five failures of either kind (F6), so the pair still allows only five guesses per sign-in.
SECOND_FACTOR_RATE_LIMIT = "5 per minute;20 per hour"


TOTP_MANAGEMENT_RATE_LIMIT = "10 per minute"


def _totp_reauth_failed(db):
    db.rollback()
    return jsonify({"error": "Confirm your password to continue.", "code": "reauth_required"}), 401


def _add_return_target(body: dict, must_enroll_2fa: bool = False) -> None:
    """Add ``next``: the OAuth authorization request this sign-in was started for, if any.

    Built from the session (``pending_authorization``), never from anything the browser sends now.
    Held back while the person still has to enrol in 2FA; ``/auth/me`` hands it over after that.
    """
    if must_enroll_2fa:
        return
    target = pending_authorization.take_url()
    if target:
        body["next"] = target


def rotate_session():
    """Rotate session ID to prevent session fixation attacks

    This function clears the current session and creates a new one
    by copying non-auth data (if any) and marking as permanent.
    """
    # Store any non-auth session data we want to preserve
    # (Currently we don't preserve anything, but this is extensible)
    # A pending OAuth authorization request (public MCP 8.2h) is the one thing that must survive
    # sign-in: it holds no credentials, only the request the person is signing in for.
    preserved_data = pending_authorization.carry_over()

    # Clear the session (this invalidates the old session ID)
    session.clear()

    # Mark as permanent for cookie security
    session.permanent = True

    # Restore preserved data if needed
    session.update(preserved_data)


@auth_bp.route("/signup", methods=["POST"])
@limiter.limit("1000 per minute" if USE_RELAXED_AUTH_RATE_LIMITS else "5 per 1 minute")
@traced("auth.signup")
def signup():
    """Create a new organisation with an admin user. Rate limited to prevent abuse."""
    try:
        data = read_json(SignupInput)
    except InvalidInputError as exc:
        return exc.response()

    org_name = data.org_name
    email = data.email
    password = data.password
    password_confirm = data.password_confirm
    phone_number = data.phone_number

    # Normalize email to lowercase at write time (before validation and DB operations)
    email = email.lower().strip()

    # Validate email format
    is_valid, error_msg = validate_email(email)
    if not is_valid:
        return InvalidInputError({"email": error_msg}).response()

    if password != password_confirm:
        return InvalidInputError({"password_confirm": "Passwords do not match"}).response()
    try:
        validate_new_password(password)
    except PeopleError as err:
        return InvalidInputError({"password": str(err)}).response()

    # Normalize phone number if provided (reusable function for consistency)
    from app.core.utils.phone_normalization import normalize_phone_number

    try:
        phone_number = normalize_phone_number(phone_number)
    except ValueError as e:
        return InvalidInputError({"phone_number": str(e)}).response()

    db = db_session()
    try:
        org_manager = OrgManager(db)
        org, user = org_manager.create_org_with_admin_user(org_name, email, password, phone_number)

        # Create session - stores user_id, org_id, user_email, org_name
        auth_service = AuthService(db)
        session_data = auth_service.generate_session(user)
        rotate_session()
        pending_authorization.clear()  # a new account is not signing in for an assistant's request
        session.update(session_data)

        # Extract values before any potential session issues
        org_id = str(org.id)
        org_name_val = org.name
        org_status = org.status.value
        user_id = str(user.id)
        user_email = user.email
        user_role = user.role.value

        # Log signup
        log_action(
            "signup", "organisation", org.id, {"org_name": org_name, "terms_version": TERMS_VERSION}, org.id, user.id
        )

        from app.core.utils.emit_event import emit_event

        emit_event(
            event_type="user.created",
            entity_type="user",
            entity_id=user.id,
            org_id=org.id,
            actor_id=user.id,
            actor_label=user.email,
            payload={"email": user.email, "role": user.role.value, "org_id": str(org.id)},
        )

        return jsonify(
            {
                "message": "Organisation and admin user created successfully",
                "organisation": {"id": org_id, "name": org_name_val, "status": org_status},
                "user": {"id": user_id, "email": user_email, "role": user_role},
            }
        ), 201

    except ValueError as e:
        error_msg = str(e)
        # CRITICAL: Normalize error messages to prevent user enumeration
        # Always return the same generic message regardless of specific error
        # This prevents attackers from determining if an email or org name exists
        if "already exists" in error_msg.lower():
            # Generic message that doesn't reveal whether email or org exists
            return jsonify({"error": "Cannot complete request. Check credentials or contact support."}), 400
        # For other validation errors, still use generic message
        return jsonify({"error": "Cannot complete request. Check credentials or contact support."}), 400
    except Exception:
        db.rollback()
        logger.exception("Failed to create organisation")
        return jsonify({"error": "Internal server error"}), 500
    # Don't close session here - let middleware teardown handle it


def record_failed_login(db, user, ip_address, user_agent, method=None):
    """Count a failed sign-in against ``user``: five in a row lock the account for a minute. Used by the password
    login and by a rejected passwordless passkey (wb AUTH-PASSKEYS-PASSWORDLESS), which then also says ``method``
    in the audit rows. Commits."""
    user_repo = UserRepository(db)
    # Extract user ID and org ID before any commits to avoid DetachedInstanceError
    user_id = user.id
    user_org_id = user.org_id

    # Increment failed login attempts
    user_repo.increment_failed_login_attempts(user_id)
    db.commit()

    # Refresh user to get updated failed_login_attempts count
    db.refresh(user)
    failed_attempts = user.failed_login_attempts

    # Lock account after 5 failed attempts for 1 minute
    if failed_attempts >= 5:
        with start_span(
            "auth.account_lock",
            attributes={
                "org_id": str(user_org_id),
                "user_id": str(user_id),
                "failed_attempts": int(failed_attempts),
            },
        ):
            user_repo.lock_account(user_id, lockout_duration_minutes=1)
        db.commit()

        # Log account lockout event with IP and User-Agent
        log_action(
            "account_locked",
            "user",
            user_id,
            {
                "ip_address": ip_address,
                "user_agent": user_agent,
                "failed_attempts": failed_attempts,
            },
            user_org_id,
            user_id,
        )
        logger.warning(
            f"Account locked for user {user_id} after 5 failed login attempts "
            f"from IP {ip_address} (User-Agent: {user_agent[:50]})"
        )

    # Log failed login attempt with IP and User-Agent
    log_action(
        "login_failure",
        "user",
        user_id,
        {
            "ip_address": ip_address,
            "user_agent": user_agent,
            "failed_attempts": failed_attempts,
            **({"method": method} if method else {}),
        },
        user_org_id,
        user_id,
    )
    from app.core.utils.emit_event import emit_event

    emit_event(
        event_type="user.login_failed",
        entity_type="user",
        entity_id=user_id,
        org_id=user_org_id,
        actor_type="system",
        payload={"ip": ip_address, "user_agent": user_agent[:200], "failed_attempts": failed_attempts},
    )


@auth_bp.route("/login", methods=["POST"])
@limiter.limit(
    "1000 per minute" if USE_RELAXED_AUTH_RATE_LIMITS else "5 per 1 minute"
)  # Allow 5 attempts to trigger account lockout, then 6th attempt gets rate limited (higher limit for CI)
@traced("auth.login")
def login():
    """Login with email and password

    Rate limited: 5 attempts per 1 minute (allows 5 attempts to trigger account lockout)
    Account lockout: 5 failed attempts → 1 minute lockout
    """
    try:
        data = read_json(LoginInput)
    except InvalidInputError as exc:
        return exc.response()

    email = data.email.lower()
    password = data.password

    # CRITICAL: Clear ALL authentication-related session data before starting new login
    # This ensures no stale partial authentication state persists
    # Only keep non-auth session data (if any)
    session.pop("user_id", None)  # Ensure no user_id exists
    session.pop("org_id", None)  # Ensure no org_id exists
    session.pop("user_email", None)
    session.pop("org_name", None)
    session.pop("_user_cache", None)  # Clear any cached user data

    db = db_session()
    try:
        revoke_pending_login(db)
        # CRITICAL: Account Lockout - Check if account is locked before authentication
        # Get IP address and User-Agent for logging and security tracking
        ip_address = get_remote_address()
        user_agent = request.headers.get("User-Agent", "Unknown")

        auth_service = AuthService(db)

        # Try to get user by email first to check lockout status
        # This is done before authentication to check lockout status
        # Email is already normalized above
        user_repo = UserRepository(db)
        user_by_email = user_repo.get_user_by_email(email)

        # CRITICAL: Timing side-channel fix — always run the password check FIRST, before
        # branching on lockout state, so the lockout early-return doesn't skip bcrypt.
        # Without this, a locked account would respond near-instantly (no bcrypt call)
        # while an unlocked account with a wrong password pays bcrypt's cost, letting an
        # attacker distinguish "this account is locked" from "wrong password" purely by
        # response latency even though the returned message/status are identical.
        # AuthService.authenticate() itself pays the same bcrypt cost for a nonexistent
        # or inactive user (see its `_DUMMY_PASSWORD_HASH` comparison), so this single
        # call also equalizes timing across all cases: no such user, inactive user,
        # wrong password, and locked account.
        user = auth_service.authenticate(email, password)

        # CRITICAL: Account Lockout Logic
        # If the account is locked, block login. Nothing the caller sends can skip this (GL-A03):
        # only the lock expiring, or a verified recovery, clears it.
        if user_by_email:
            if user_repo.is_account_locked(user_by_email.id):
                # Calculate remaining lockout time
                remaining_seconds = int((user_by_email.account_locked_until - datetime.now(UTC)).total_seconds())
                remaining_minutes = max(0, remaining_seconds // 60)

                # Log account lockout attempt with IP and User-Agent
                log_action(
                    "account_locked_login_attempt",
                    "user",
                    user_by_email.id,
                    {
                        "ip_address": ip_address,
                        "user_agent": user_agent,
                        "remaining_lockout_minutes": remaining_minutes,
                    },
                    user_by_email.org_id,
                    user_by_email.id,
                )
                logger.warning(
                    f"Login attempt blocked - account locked for user {user_by_email.id} "
                    f"from IP {ip_address} (User-Agent: {user_agent[:50]})"
                )
                # Return same error message as other login failures to prevent user enumeration
                # Account lockout is logged server-side for security tracking
                return jsonify({"error": "Cannot complete request. Check credentials or contact support."}), 401

        # Normalize authentication to prevent user enumeration
        # Always perform the same operations regardless of whether user exists
        # (authenticate() was already called above, before the lockout check, for timing parity)

        # CRITICAL: Account Lockout - Handle failed login attempts
        # If authentication failed and user exists, increment failed attempts
        if not user:
            # Log failed login attempt with IP and User-Agent
            # CRITICAL: Never log passwords or sensitive data
            logger.warning(f"Failed login attempt from IP {ip_address} (User-Agent: {user_agent[:50]})")

            # If user exists, track failed attempts for account lockout
            if user_by_email:
                record_failed_login(db, user_by_email, ip_address, user_agent)

            # Always return the same error message to prevent user enumeration
            return jsonify({"error": "Cannot complete request. Check credentials or contact support."}), 401

        # Reset failed login attempts on successful authentication
        user_repo.reset_failed_login_attempts(user.id)
        db.commit()

        # Plan 0.4: time-limited access (e.g. an Auditor) that has ended. Only reachable
        # with the right password, so saying why doesn't help anyone enumerate accounts.
        if access_expired(user):
            log_action("login_access_expired", "user", user.id, {"ip_address": ip_address}, user.org_id, user.id)
            return jsonify({"error": "Your access to this organisation has ended.", "code": "access_expired"}), 401

        # Right password, but the organisation is suspended or closing (org_access has the rules).
        refusal = org_access.sign_in_refusal(db, user)
        if refusal is not None:
            closed = refusal[0].get_json()["code"] == "account_closed"
            action = "login_account_closed" if closed else "login_org_suspended"
            log_action(action, "user", user.id, {"ip_address": ip_address}, user.org_id, user.id)
            return refusal

        # Check if 2FA is enabled
        if user.two_factor_enabled:
            # Check for trusted device - following Google/AWS/Azure patterns
            # Verify BOTH token (from cookie) AND fingerprint match
            trusted_device_repo = TrustedDeviceRepository(db)
            device_token = request.cookies.get("trusted_device_token")
            device_fingerprint_data = data.device_fingerprint.model_dump(by_alias=True, exclude_unset=True)

            # Debug logging
            logger.debug(
                f"Trusted device check - token present: {bool(device_token)}, fingerprint data present: {bool(device_fingerprint_data)}"
            )

            # CRITICAL: Generate fingerprint from browser characteristics + IP address
            # This combines User-Agent + IP + hashed device ID for robust fingerprinting
            device_fingerprint = None
            if device_fingerprint_data:
                ip_address = get_remote_address()
                device_fingerprint = trusted_device_repo.generate_device_fingerprint(
                    device_fingerprint_data, ip_address
                )
                logger.debug(f"Generated device fingerprint: {device_fingerprint[:16]}...")

            # Verify trusted device: must have BOTH token and fingerprint match
            trusted_device = None
            if device_token and device_fingerprint:
                # Get device by token (hashed)
                trusted_device = trusted_device_repo.get_trusted_device_by_token(device_token)
                logger.debug(f"Found trusted device by token: {bool(trusted_device)}")

                # Verify: token exists, belongs to user, fingerprint matches, not expired
                if trusted_device:
                    logger.debug(
                        f"Verifying device - user_id match: {trusted_device.user_id == user.id}, "
                        f"fingerprint match: {trusted_device.device_fingerprint == device_fingerprint}, "
                        f"expired: {trusted_device.is_expired()}"
                    )
                    if (
                        trusted_device.user_id != user.id
                        or trusted_device.device_fingerprint != device_fingerprint
                        or trusted_device.is_expired()
                    ):
                        # Token or fingerprint mismatch, or expired - don't trust
                        logger.debug("Trusted device verification failed - mismatch or expired")
                        trusted_device = None
                    else:
                        logger.info(f"Trusted device verified for user {user.id} - skipping 2FA")
            elif not device_token:
                logger.debug("No trusted device token in cookie")
            elif not device_fingerprint:
                logger.debug("No device fingerprint data provided")

            if trusted_device:
                # Trusted device verified (both token and fingerprint match) - skip 2FA
                # Extract ALL values while user is still bound to session
                user_id = user.id
                user_org_id = user.org_id
                user_email = user.email
                user_role = user.role.value
                user_session_timeout = getattr(user, "session_timeout_minutes", None)

                trusted_device_repo.update_last_used(trusted_device)
                db.commit()

                # Rotate session ID on successful login (session fixation protection)
                rotate_session()

                # Create session - stores user_id, org_id, user_email, org_name
                session_data = auth_service.generate_session(user_id=user_id, user_email=user_email, org_id=user_org_id)
                session.update(session_data)

                # Get user's session timeout preference
                if user_session_timeout:
                    session["session_timeout_minutes"] = user_session_timeout

                # Log login (with trusted device bypass) - use extracted values
                # CRITICAL: Include IP address and User-Agent for security auditing
                log_action(
                    "login",
                    "user",
                    user_id,
                    {"trusted_device": True, "ip_address": ip_address, "user_agent": user_agent},
                    user_org_id,
                    user_id,
                )

                trusted_body = {
                    "message": "Login successful",
                    "user": {
                        "id": str(user_id),
                        "email": user_email,
                        "role": user_role,
                        "org_id": str(user_org_id),
                    },
                }
                _add_return_target(trusted_body)
                return jsonify(trusted_body), 200

            # No trusted device or expired - require 2FA
            # Do NOT log in yet — return partial auth state
            # CRITICAL: Only set pending_2fa_user_id, NOT user_id
            # User is NOT authenticated until 2FA is verified
            # Explicitly ensure NO authentication session data exists
            session.pop("user_id", None)
            session.pop("org_id", None)
            session.pop("user_email", None)
            session.pop("org_name", None)
            session.pop("_user_cache", None)
            start_pending_login(db, user)
            body = {"requires_2fa": True}
            # Passkeys (wb AUTH-PASSKEYS): offered first when the person has one. Left out otherwise, so the
            # body for everyone else is unchanged.
            from app.features.passkeys.services.factors import second_factor_methods

            methods = second_factor_methods(db, user) if current_app.config["PASSKEYS_ENABLED"] else None
            if methods:
                body["methods"] = methods
            return jsonify(body), 200

        # Rotate session ID on successful login (session fixation protection)
        rotate_session()

        # Create session - stores user_id, org_id, user_email, org_name
        session_data = auth_service.generate_session(user)
        session.update(session_data)

        # Extract values before any potential session issues
        user_id = str(user.id)
        user_email = user.email
        user_role = user.role.value
        user_org_id = str(user.org_id)
        # Plan 0.2: an admin without 2FA gets a session that can only reach enrolment.
        must_enroll_2fa = enrollment_required(user)

        # Get user's session timeout preference
        if hasattr(user, "session_timeout_minutes") and user.session_timeout_minutes:
            session["session_timeout_minutes"] = user.session_timeout_minutes

        # Log login
        # CRITICAL: Include IP address and User-Agent for security auditing
        log_action("login", "user", user.id, {"ip_address": ip_address, "user_agent": user_agent}, user.org_id, user.id)

        from app.core.utils.emit_event import emit_event

        emit_event(
            event_type="user.login",
            entity_type="user",
            entity_id=user.id,
            org_id=user.org_id,
            actor_id=user.id,
            actor_label=user.email,
            payload={"ip": ip_address, "user_agent": user_agent[:200], "2fa_used": False},
        )

        body = {
            "message": "Login successful",
            "user": {"id": user_id, "email": user_email, "role": user_role, "org_id": user_org_id},
        }
        if must_enroll_2fa:
            body["requires_2fa_enrollment"] = True
            body["action"] = ENROLLMENT_PAGE
        else:
            _add_return_target(body)
        return jsonify(body), 200

    except ValueError:
        # Kept as a guard even though the client-supplied org_id that used to be parsed
        # here (UUID(org_id)) is gone: a ValueError from anything else in this handler
        # should still be a 400 with a fixed message, not an unhandled 500.
        logger.warning("login_value_error")
        return jsonify({"error": "Invalid request"}), 400
    except Exception:
        logger.exception("Login failed")
        return jsonify({"error": "Internal server error"}), 500
    # Don't close session here - let middleware teardown handle it


@auth_bp.route("/accept-invite", methods=["POST"])
@limiter.limit("1000 per minute" if USE_RELAXED_AUTH_RATE_LIMITS else "10 per 1 minute")
@traced("auth.accept_invite")
def accept_invite():
    """Set a password from an admin's invite link and activate the account (plan 0.4)."""
    try:
        data = read_json(AcceptInviteInput)
    except InvalidInputError as exc:
        return exc.response()

    token = data.token
    db = db_session()
    try:
        user = _pending_invite_user(db, token)
        if user is None:
            return jsonify({"error": "This invite link isn't valid or has expired. Ask your admin for a new one."}), 400
        try:
            validate_new_password(data.password, data.password_confirm)
        except PeopleError as e:
            return InvalidInputError({"password": str(e)}).response()

        user.password_hash = AuthService.hash_password(data.password)
        user.is_active = True
        user.invite_token_hash = None
        user.invite_expires_at = None
        for field in ("first_name", "last_name"):
            value = getattr(data, field)
            if value:
                setattr(user, field, value)
        db.commit()
        log_action("accept_invite", "user", user.id, None, user.org_id, user.id)
        return jsonify({"message": "Your account is ready. Sign in to continue.", "email": user.email}), 200
    except Exception:
        db.rollback()
        logger.exception("accept_invite_failed")
        return jsonify({"error": "Internal server error"}), 500


def _pending_invite_user(db, token: str):
    """The not-yet-active user this token invites, or None if unknown or expired."""
    from app.core.db.models.user import User

    if not re.fullmatch(INVITE_TOKEN_PATTERN, token):
        return None
    with unscoped():
        user = db.query(User).filter(User.invite_token_hash == hash_invite_token(token)).one_or_none()
    if user is None or user.is_active or not user.invite_expires_at:
        return None
    if user.invite_expires_at <= datetime.now(UTC):
        return None
    return user


invite_bp = Blueprint("invite", __name__)


@invite_bp.route("/invite/<token>", methods=["GET"])
def accept_invite_page(token: str):
    """The page an invite link opens: shows who it's for and asks for a password."""
    from flask import render_template

    db = db_session()
    user = _pending_invite_user(db, token)
    context = {"valid": user is not None}
    if user is not None:
        context["token"] = token
        with unscoped():
            org = OrganisationRepository(db).get_org_by_id(user.org_id)
        context.update(
            email=user.email,
            org_name=org.name if org else "",
            role_label=role_label_for(user),
            first_name=user.first_name or "",
            last_name=user.last_name or "",
        )
    return render_template("invite.html", **context), (200 if user is not None else 404)


@auth_bp.route("/logout", methods=["POST"])
def logout():
    """Logout and clear session

    CRITICAL: session.clear() ensures all authentication state is removed
    This prevents session fixation and ensures clean logout

    Note: Trusted device cookies are NOT cleared on logout.
    They persist for 30 days to allow users to skip 2FA on trusted devices.
    Cookies are only cleared when:
    - Device is explicitly revoked by user
    - Device expires (30 days)
    - Password is changed
    - 2FA is disabled
    """
    user_id = session.get("user_id")
    org_id = session.get("org_id")

    # Log logout before clearing session
    if user_id and org_id:
        try:
            log_action("logout", "user", UUID(user_id), None, UUID(org_id), UUID(user_id))
        except Exception:
            pass  # Don't fail logout if logging fails

    # CRITICAL: Clear ALL session data on logout to prevent session fixation
    # False positive (bize-session-clear-without-rotate): logout intentionally ends the
    # session with nothing re-established afterward (AC9) — there's no "session.permanent"
    # to preserve because no new authenticated session data is written back.
    revoke_pending_login(db_session())
    # Clearing the cookie is not enough on its own: it is signed, so any copy taken before now
    # (a request still in flight writes one back as it finishes) would still sign the person in.
    revoke_current_session(db_session())
    session.clear()  # nosemgrep: bize-session-clear-without-rotate
    session.modified = True  # Explicitly mark session as modified to ensure cookie is cleared

    # Do NOT clear trusted device cookie - it should persist across logout/login
    # This allows "Remember this device" to work as expected
    return jsonify({"message": "Logout successful"}), 200


@auth_bp.route("/csrf-token", methods=["GET"])
@requires_auth
def get_csrf_token():
    """A fresh CSRF token for an open page whose token went stale (GL-U03).

    Signing in again in another tab rotates the session and its CSRF secret, so a form left
    open in the first tab can no longer save. app/ui/shared/session-ended.js fetches this and
    updates the page's meta tag; only a signed-in session can get one.
    """
    from flask_wtf.csrf import generate_csrf

    return jsonify({"csrf_token": generate_csrf()}), 200


@auth_bp.route("/me", methods=["GET"])
def get_current_user():
    """
    Public endpoint.
    Returns authenticated user/org context if logged in.
    Returns user: null when logged out.
    Always HTTP 200.
    """
    from flask import g, jsonify

    # Log user info for debugging (optional: remove or mask IDs in production)
    if g.user_id:
        logger.debug(f"/auth/me called by user_id={g.user_id}, org_id={g.org_id}")

    # Logged-out state
    if not g.user_id:
        return jsonify({"user": None, "organisation": None}), 200

    # Logged-in state
    user = {
        "id": g.user_id,
        "email": g.user_email,
        "first_name": (getattr(g.current_user, "first_name", None) if g.current_user else None) or "",
        "last_name": (getattr(g.current_user, "last_name", None) if g.current_user else None) or "",
        "role": g.user_role,
        "org_id": g.org_id,
        "is_active": g.current_user.is_active if g.current_user else True,
        "two_factor_enabled": g.current_user.two_factor_enabled if g.current_user else False,
        "two_factor_required": two_factor_required(g.current_user),
        "two_factor_enrollment_required": enrollment_required(g.current_user),
        # Where first-time 2FA enrolment goes next: the OAuth request the person signed in for.
        "return_to": pending_authorization.peek_url() if enrollment_required(g.current_user) else None,
        "role_label": role_label_for(g.current_user) if g.current_user else None,
        "permissions": permission_list(g.current_user) if g.current_user else [],
        "access_expires_at": (
            g.current_user.access_expires_at.isoformat()
            if g.current_user is not None and g.current_user.access_expires_at
            else None
        ),
    }

    org = (
        {
            "id": g.org_id,
            "name": g.org_name,
            "status": g.org_status,
        }
        if g.org_id
        else None
    )

    return jsonify({"user": user, "organisation": org}), 200


def load_pending_two_factor_user(db):
    """Lock the account and its live pending sign-in for the current transaction."""
    ids = pending_login_ids()
    if ids is None:
        clear_pending_login()
        return None, None, None, (jsonify({"error": "No pending 2FA session. Please login again."}), 401)

    org_id, user_id, login_id = ids
    with tenant_scope(org_id):
        user = UserRepository(db).get_user_by_id(user_id, org_id)
        if user is not None:
            db.refresh(user, with_for_update={"key_share": True})
        pending = PendingLoginRepository(db).for_verification(org_id, user_id, login_id)
    if (
        pending is None
        or pending.expires_at <= datetime.now(UTC)
        or not user
        or not user.two_factor_enabled
        or not user.is_active
        or access_expired(user)
        or org_access.sign_in_refusal(db, user) is not None
    ):
        db.rollback()
        clear_pending_login()
        return None, None, None, (jsonify({"error": "2FA session expired. Please log in again."}), 401)

    google_subject = None
    if session.get("pending_auth_method") == "google":
        from app.features.google_sign_in.routes import validate_pending_google
        from app.features.google_sign_in.service import GoogleSignInError

        google_subject = session.get("pending_google_sub")
        try:
            if not google_subject:
                raise GoogleSignInError("Google subject missing")
            validate_pending_google(db, user, google_subject)
        except GoogleSignInError:
            db.delete(pending)
            db.commit()
            rotate_session()
            return None, None, None, (jsonify({"error": "Account unavailable. Sign in again."}), 401)

    return user, google_subject, pending, None


def reject_second_factor(db, pending, message="Invalid 2FA token or backup code", method="code"):
    """Count a failure across both verification methods and retire the fifth attempt."""
    user_id, org_id = pending.user_id, pending.org_id
    pending.failures += 1
    exhausted = pending.failures >= MAX_2FA_FAILURES_PER_PENDING_SESSION
    if exhausted:
        db.delete(pending)
        clear_pending_login()
    db.commit()
    log_action("2fa_failure", "user", user_id, {"method": method} if method != "code" else None, org_id, user_id)
    if exhausted:
        return jsonify({"error": "Too many incorrect codes. Please sign in again."}), 401
    return jsonify({"error": message}), 401


def complete_two_factor_login(
    db,
    user,
    google_subject,
    pending,
    *,
    remember_device: bool,
    device_fingerprint_data: dict,
    backup_code_used: bool,
    passkey_used: dict | None = None,
):
    """Finish a sign-in whose second factor has just been verified: rotate the session, sign in, remember the
    device if asked (never after a backup code), audit, and answer with the OAuth return target if any."""
    # Extract ALL values while user is still bound to session
    user_id = user.id
    user_org_id = user.org_id
    user_email = user.email
    user_role = user.role.value
    auth_service = AuthService(db)
    # Extract session_timeout_minutes before any operations that might detach the user object
    user_session_timeout = getattr(user, "session_timeout_minutes", None)

    # If user wants to remember this device, create a trusted device token
    # Following Google/AWS/Azure patterns: store token in HttpOnly cookie + hash in DB
    # CRITICAL: Include IP address in fingerprint for robust device identification
    # SECURITY: Do NOT allow trusted device creation when using backup codes (one-time use recovery)
    device_token = None
    if remember_device and device_fingerprint_data and not backup_code_used:
        trusted_device_repo = TrustedDeviceRepository(db)
        ip_address = get_remote_address()
        device_fingerprint = trusted_device_repo.generate_device_fingerprint(device_fingerprint_data, ip_address)

        # Check if device already exists (update it) or create new one
        existing_device = trusted_device_repo.get_trusted_device_by_fingerprint(user_id, device_fingerprint)

        if existing_device:
            # Update existing device - extend expiration and update last used
            existing_device.expires_at = TrustedDevice.get_expiration_date()
            existing_device.last_used_at = datetime.now(UTC)
            # Get the original token (we need to send it in cookie)
            # Since we store hashed, we need to generate a new token or retrieve from somewhere
            # For now, generate new token and update hash
            device_token = trusted_device_repo.generate_device_token()
            existing_device.device_token = trusted_device_repo.hash_device_token(device_token)
        else:
            # Create new trusted device
            device_token = trusted_device_repo.generate_device_token()
            hashed_token = trusted_device_repo.hash_device_token(device_token)
            expires_at = TrustedDevice.get_expiration_date()
            trusted_device_repo.create_trusted_device(
                user_org_id, user_id, hashed_token, device_fingerprint, expires_at
            )

    if pending is not None:  # None for a passwordless passkey sign-in, which never had a pending step
        db.delete(pending)
    db.commit()

    # Rotate session ID on successful 2FA verification (session fixation protection)
    # Rotate session (clears everything)
    rotate_session()

    # Now set the authenticated session data
    session_data = auth_service.generate_session(user_id=user_id, user_email=user_email, org_id=user_org_id)
    session.update(session_data)

    # Get user's session timeout preference (use extracted value to avoid detached instance error)
    if user_session_timeout:
        session["session_timeout_minutes"] = user_session_timeout

    if google_subject:
        from app.features.google_sign_in.routes import record_google_session

        record_google_session(user, google_subject)

    if passkey_used:
        log_action("passkey_used", "user", user_id, passkey_used, user_org_id, user_id)
    if backup_code_used:
        log_action("2fa_backup_code_used", "user", user_id, None, user_org_id, user_id)

    # Log successful 2FA verification - use extracted values
    # CRITICAL: Never log the actual token or code
    log_action(
        "2fa_success",
        "user",
        user_id,
        {
            "remember_device": remember_device,
            **({"method": "passkey"} if passkey_used else {}),
            **({"passwordless": True} if passkey_used and passkey_used.get("passwordless") else {}),
        },
        user_org_id,
        user_id,
    )
    log_action("login", "user", user_id, None, user_org_id, user_id)

    from app.core.utils.emit_event import emit_event

    emit_event(
        event_type="user.login",
        entity_type="user",
        entity_id=user_id,
        org_id=user_org_id,
        actor_id=user_id,
        actor_label=user_email,
        payload={
            "ip": get_remote_address(),
            "user_agent": request.headers.get("User-Agent", "")[:200],
            "2fa_used": True,
            **({"passwordless": True} if passkey_used and passkey_used.get("passwordless") else {}),
        },
    )

    # Create response
    response_data = {
        "message": "Login successful",
        "user": {"id": str(user_id), "email": user_email, "role": user_role, "org_id": str(user_org_id)},
    }

    _add_return_target(response_data)

    # Set trusted device cookie if device was remembered
    # Following Google/AWS/Azure patterns: HttpOnly, Secure, SameSite
    response = make_response(jsonify(response_data), 200)

    if device_token:
        # CRITICAL: Set secure HttpOnly cookie with device token (30 days)
        # Following Google/AWS/Azure patterns: Secure, HttpOnly, SameSite=Lax, Path=/
        # Always use Secure=True (HTTPS is used in both local dev and production)
        is_https = request.is_secure or request.headers.get("X-Forwarded-Proto") == "https"
        secure_cookie = is_https  # Always secure when HTTPS is detected

        # CRITICAL: Never log the actual token (even partially)
        logger.info(f"Setting trusted device cookie for user {user_id}")
        response.set_cookie(
            "trusted_device_token",
            device_token,
            max_age=30 * 24 * 60 * 60,  # 30 days in seconds
            httponly=True,  # Prevent XSS attacks
            secure=secure_cookie,  # Always secure in production
            samesite="Lax",  # Balance security and usability
            path="/",  # Explicitly set path
        )

    return response


@auth_bp.route("/verify-2fa", methods=["POST"])
@limiter.limit(
    "1000 per minute" if USE_RELAXED_AUTH_RATE_LIMITS else SECOND_FACTOR_RATE_LIMIT,
    key_func=_pending_2fa_rate_limit_key,
)
@traced("auth.verify_2fa")
def verify_two_factor():
    """Verify TOTP token during login.

    IMPORTANT: This endpoint requires a valid pending_2fa_user_id in the session.
    The pending session is set by /auth/login after successful email/password verification.
    If the pending session doesn't exist, the user must start the login process again.
    Session lifecycle: session clear/invalidation (e.g. logout, expiry) forces full re-login
    and 2FA again when enabled; no "skip 2FA" state is persisted in the session.
    """
    try:
        data = read_json(VerifyTwoFactorInput)
    except InvalidInputError as exc:
        return exc.response()

    token = data.token
    remember_device = data.remember_device
    device_fingerprint_data = data.device_fingerprint.model_dump(by_alias=True, exclude_unset=True)
    is_totp_code = len(token) == 6
    is_backup_code = len(token) == 8

    db = db_session()
    try:
        user, google_subject, pending, error = load_pending_two_factor_user(db)
        if error is not None:
            return error

        auth_service = AuthService(db)
        user_id = user.id

        # Track if backup code was used (for security: don't allow trusted device with backup codes)
        backup_code_used = False

        # Try appropriate verification based on code format
        if is_totp_code:
            # Try TOTP verification for 6-digit codes
            if not auth_service.verify_totp(user, token):
                return reject_second_factor(db, pending)
        elif is_backup_code:
            # For 8-character codes, try backup code directly
            backup_code_valid = auth_service.verify_backup_code(user_id, token, commit=False)
            if backup_code_valid:
                backup_code_used = True
            else:
                return reject_second_factor(db, pending)
        else:
            # Should not reach here due to validation above, but safety check
            return reject_second_factor(db, pending)

        return complete_two_factor_login(
            db,
            user,
            google_subject,
            pending,
            remember_device=remember_device,
            device_fingerprint_data=device_fingerprint_data,
            backup_code_used=backup_code_used,
        )

    except ValueError as e:
        # False positive (bize-verbose-error-to-client): {e} only reaches the server-side
        # log line; the jsonify() response below is a fixed generic string.
        logger.warning(f"Invalid user_id in 2FA verification: {e}")  # nosemgrep: bize-verbose-error-to-client
        return jsonify({"error": "Invalid request"}), 400
    except Exception:
        logger.exception("2FA verification failed")
        return jsonify({"error": "Internal server error"}), 500
    # Don't close session here - let middleware teardown handle it


# A passkey-only user adding an authenticator app (wb AUTH-PASSKEYS): the unconfirmed secret waits in the
# session, never on the user row, for at most PENDING_TOTP_SECRET_MINUTES. The session is a signed, not encrypted,
# cookie, so the secret is Fernet-encrypted under a key derived from SECRET_KEY: a copied cookie can't be read for
# working codes. Fernet's timestamp carries the expiry.
_PENDING_TOTP_SECRET_KEY = "pending_totp_secret"
PENDING_TOTP_SECRET_MINUTES = 10


def _pending_totp_fernet():
    import base64
    import hashlib

    from cryptography.fernet import Fernet

    secret_key = current_app.config["SECRET_KEY"]
    if isinstance(secret_key, str):
        secret_key = secret_key.encode()
    digest = hashlib.sha256(b"bize:pending-totp-secret:" + secret_key).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _store_pending_totp_secret(secret: str) -> None:
    session[_PENDING_TOTP_SECRET_KEY] = _pending_totp_fernet().encrypt(secret.encode()).decode()


def _clear_pending_totp_secret() -> None:
    session.pop(_PENDING_TOTP_SECRET_KEY, None)


def _pending_totp_secret() -> str | None:
    from cryptography.fernet import InvalidToken

    token = session.get(_PENDING_TOTP_SECRET_KEY)
    if not isinstance(token, str):
        _clear_pending_totp_secret()
        return None
    try:
        return _pending_totp_fernet().decrypt(token.encode(), ttl=PENDING_TOTP_SECRET_MINUTES * 60).decode()
    except (InvalidToken, ValueError):
        _clear_pending_totp_secret()
        return None


def _totp_enrolment_body(user, secret: str) -> dict:
    import base64

    provisioning_uri = pyotp.TOTP(secret).provisioning_uri(name=user.email, issuer_name="WorkflowEngine")
    qr = qrcode.QRCode(version=1, box_size=10, border=4, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(provisioning_uri)
    qr.make(fit=True)
    img_buffer = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(img_buffer, format="PNG")
    qr_code = "data:image/png;base64," + base64.b64encode(img_buffer.getvalue()).decode("utf-8")
    return {"secret": secret, "provisioning_uri": provisioning_uri, "qr_code": qr_code}


def _enable_totp_alongside_passkey(db, user, token1: str, token2: str):
    """Confirm the session-held secret with two codes and add it. Backup codes are kept, not reissued."""
    if not reauth.signed_in_recently():
        return _totp_reauth_failed(db)
    secret = _pending_totp_secret()
    if not secret:
        db.rollback()
        return jsonify({"error": "Start setting up the authenticator app again."}), 400
    totp = pyotp.TOTP(secret)
    for reason, token in (("invalid_first_token", token1), ("invalid_second_token", token2)):
        if not totp.verify(token, valid_window=1):
            db.rollback()
            log_action("2fa_enable_failure", "user", user.id, {"reason": reason}, user.org_id, user.id)
            label = "first" if reason == "invalid_first_token" else "second"
            return jsonify({"error": f"Invalid {label} token"}), 400
    user.totp_secret = secret
    db.commit()
    _clear_pending_totp_secret()
    log_action(
        "2fa_enabled",
        "user",
        user.id,
        {"ip_address": get_remote_address(), "alongside": "passkey"},
        user.org_id,
        user.id,
    )
    return jsonify({"enabled": True, "backup_codes": None}), 200


def _disable_totp_keep_passkeys(user):
    db = db_session()
    try:
        user.totp_secret = None
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to disable TOTP alongside passkeys")
        return jsonify({"error": "Internal server error"}), 500
    # A second factor is gone: the person's other sessions end, this one stays (SESSION-END-ON-ACCOUNT-CHANGE).
    end_user_sessions(db, user, keep_current=True)
    _clear_pending_totp_secret()
    reauth.clear_totp_setup()
    log_action(
        "2fa_totp_removed",
        "user",
        user.id,
        {"ip_address": get_remote_address(), "passkeys_remain": True},
        user.org_id,
        user.id,
    )
    return jsonify({"disabled": True, "two_factor_enabled": True}), 200


@auth_bp.route("/2fa/enroll", methods=["POST"])
@requires_auth
@limiter.limit(TOTP_MANAGEMENT_RATE_LIMIT, key_func=reauth.rate_key)
def enroll_2fa():
    """Generate a new TOTP secret and QR code image for enrollment"""
    user = g.current_user

    db = db_session()
    try:
        user_repo = UserRepository(db)

        # CRITICAL: Check if 2FA is already enabled
        # Refresh user to get latest state from database
        db.refresh(user, with_for_update={"key_share": True})
        if user.two_factor_enabled and user.totp_secret:
            db.rollback()
            return jsonify({"error": "2FA is already enabled. Disable it first to re-enroll."}), 400

        if user.two_factor_enabled:
            # Adding a second way in to an account a passkey protects needs the same fresh proof as adding a
            # passkey (security audit F4): the Settings card confirms it through /api/core/passkeys/reauth first.
            if not reauth.signed_in_recently():
                return _totp_reauth_failed(db)
            # 2FA is on through a passkey only (wb AUTH-PASSKEYS). The new secret waits in the session until two
            # codes confirm it: on the user row, two_factor_enabled + totp_secret would already count as a
            # working authenticator app.
            pending = _pending_totp_secret()
            new_secret = pending or pyotp.random_base32()
            db.commit()
            if not pending:
                _store_pending_totp_secret(new_secret)
                log_action("2fa_enrolled", "user", user.id, {"alongside": "passkey"}, user.org_id, user.id)
            return jsonify(_totp_enrolment_body(user, new_secret)), 200

        # CRITICAL: Check if enrollment is in progress (has secret but not enabled)
        # If so, return existing secret instead of creating new one
        if user.totp_secret:
            db.commit()
            # Enrollment in progress - return existing secret
            totp = pyotp.TOTP(user.totp_secret)
            provisioning_uri = totp.provisioning_uri(name=user.email, issuer_name="WorkflowEngine")

            # Generate QR code from existing secret
            qr = qrcode.QRCode(version=1, box_size=10, border=4, error_correction=qrcode.constants.ERROR_CORRECT_M)
            qr.add_data(provisioning_uri)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            img_buffer = io.BytesIO()
            img.save(img_buffer, format="PNG")
            img_buffer.seek(0)
            import base64

            img_base64 = base64.b64encode(img_buffer.getvalue()).decode("utf-8")
            qr_code_data_url = f"data:image/png;base64,{img_base64}"

            return jsonify(
                {"secret": user.totp_secret, "provisioning_uri": provisioning_uri, "qr_code": qr_code_data_url}
            ), 200

        new_secret = pyotp.random_base32()
        user_repo.set_totp_secret(user.id, new_secret)

        totp = pyotp.TOTP(new_secret)
        provisioning_uri = totp.provisioning_uri(name=user.email, issuer_name="WorkflowEngine")

        # Generate QR code image
        qr = qrcode.QRCode(version=1, box_size=10, border=4, error_correction=qrcode.constants.ERROR_CORRECT_M)
        qr.add_data(provisioning_uri)
        qr.make(fit=True)

        # Create image
        img = qr.make_image(fill_color="black", back_color="white")

        # Convert to base64
        img_buffer = io.BytesIO()
        img.save(img_buffer, format="PNG")
        img_buffer.seek(0)
        import base64

        img_base64 = base64.b64encode(img_buffer.getvalue()).decode("utf-8")
        qr_code_data_url = f"data:image/png;base64,{img_base64}"

        # Log enrollment
        # CRITICAL: Never log the secret or QR code data
        log_action("2fa_enrolled", "user", user.id, None, user.org_id, user.id)

        return jsonify({"secret": new_secret, "provisioning_uri": provisioning_uri, "qr_code": qr_code_data_url}), 200

    except Exception:
        logger.exception("Failed to enroll 2FA")
        return jsonify({"error": "Internal server error"}), 500
    # Don't close session here - let middleware teardown handle it


@auth_bp.route("/2fa/enable", methods=["POST"])
@requires_auth
@limiter.limit(TOTP_MANAGEMENT_RATE_LIMIT, key_func=reauth.rate_key)
def enable_2fa():
    """Enable two-factor authentication after verifying two consecutive tokens

    Requires two valid TOTP tokens to ensure:
    1. The authenticator app is properly configured
    2. The device clock is synchronized
    3. The user can successfully generate codes
    """
    try:
        data = read_json(EnableTwoFactorInput)
    except InvalidInputError as exc:
        return exc.response()

    token1 = data.token1
    token2 = data.token2

    # Ensure tokens are different
    if token1 == token2:
        return InvalidInputError({"token2": "Second token must be different from the first"}).response()

    user = g.current_user

    db = db_session()
    try:
        auth_service = AuthService(db)

        # CRITICAL: Idempotency check - prevent duplicate enrollment
        # Refresh user to get latest state from database
        db.refresh(user, with_for_update={"key_share": True})
        if user.two_factor_enabled and user.totp_secret:
            db.rollback()
            return jsonify({"error": "2FA is already enabled. Disable it first to re-enroll."}), 400

        if user.two_factor_enabled:
            return _enable_totp_alongside_passkey(db, user, token1, token2)

        # CRITICAL: Check for existing backup codes and clean them up
        # This handles cases where enrollment was started but not completed
        existing_codes = auth_service.backup_code_repo.get_all_codes_for_user(user.id)
        if existing_codes:
            # Clean up any orphaned backup codes from incomplete enrollment
            # No commit - will be part of the main transaction
            auth_service.delete_backup_codes(user.id, commit=False)

        # Verify first token
        if not auth_service.verify_totp(user, token1):
            # CRITICAL: Never log the actual token
            log_action("2fa_enable_failure", "user", user.id, {"reason": "invalid_first_token"}, user.org_id, user.id)
            db.rollback()
            return jsonify({"error": "Invalid first token"}), 400

        # Verify second token
        if not auth_service.verify_totp(user, token2):
            # CRITICAL: Never log the actual token
            log_action("2fa_enable_failure", "user", user.id, {"reason": "invalid_second_token"}, user.org_id, user.id)
            db.rollback()
            return jsonify({"error": "Invalid second token"}), 400

        # CRITICAL: Wrap enable and code generation in transaction
        # Both operations must succeed together or both must fail
        try:
            # Both tokens verified - enable 2FA
            user.two_factor_enabled = True

            # Generate backup codes (10 codes, 8 characters each)
            # CRITICAL: Never log the backup codes
            backup_codes = auth_service.generate_backup_codes(user.org_id, user.id, count=10)

            # Commit transaction atomically
            db.commit()

            reauth.record_totp_setup()
            # Log enablement (after successful commit)
            # CRITICAL: Never log tokens, secrets, or backup codes
            # CRITICAL: Include IP address and User-Agent for security auditing
            ip_address = get_remote_address()
            user_agent = request.headers.get("User-Agent", "Unknown")
            log_action(
                "2fa_enabled",
                "user",
                user.id,
                {"ip_address": ip_address, "user_agent": user_agent},
                user.org_id,
                user.id,
            )

            from app.core.utils.emit_event import emit_event

            emit_event(
                event_type="user.2fa_enabled",
                entity_type="user",
                entity_id=user.id,
                org_id=user.org_id,
                actor_id=user.id,
                actor_label=user.email,
                payload={"ip": ip_address},
            )

            # Return backup codes to user (one-time display)
            # CRITICAL: These codes should be displayed once and never logged
            return jsonify({"enabled": True, "backup_codes": backup_codes}), 200

        except Exception:
            # Rollback on any error during enable/code generation
            db.rollback()
            logger.exception("Failed to enable 2FA or generate backup codes")
            raise

    except Exception:
        db.rollback()
        logger.exception("Failed to enable 2FA")
        return jsonify({"error": "Internal server error"}), 500
    # Don't close session here - let middleware teardown handle it


@auth_bp.route("/2fa/disable", methods=["POST"])
@requires_auth
@limiter.shared_limit(reauth.REAUTH_RATE_LIMIT, scope=reauth.REAUTH_RATE_SCOPE, key_func=reauth.rate_key)
def disable_2fa():
    """Disable two-factor authentication

    CRITICAL: This operation is idempotent and atomic.
    If 2FA is already disabled, returns success without error.
    All operations (delete codes, disable 2FA) are wrapped in a transaction.
    """
    user = g.current_user
    db = db_session()
    try:
        data = read_json(RemoveInput) if request.get_data() else RemoveInput()
    except InvalidInputError as exc:
        return exc.response()

    try:
        db.refresh(user, with_for_update={"key_share": True})
        has_passkeys = bool(passkey_count(db, user))
        if not has_passkeys and two_factor_required(user):
            db.rollback()
            return jsonify(
                {"error": "Administrators must keep two-factor authentication on.", "code": "two_factor_required"}
            ), 403

        if not user.two_factor_enabled or not user.totp_secret:
            db.rollback()
            return jsonify({"disabled": True, "already_disabled": True}), 200

        if not reauth.reauthenticated(user, data.password) and not reauth.totp_setup_recently():
            return _totp_reauth_failed(db)
        if has_passkeys:
            return _disable_totp_keep_passkeys(user)

        auth_service = AuthService(db)
        # CRITICAL: Wrap disable and code deletion in transaction for atomicity
        # Both operations must succeed together or both must fail
        try:
            # Delete all backup codes for this user (no commit - transaction controlled by caller)
            deleted_count = auth_service.backup_code_repo.delete_all_codes_for_user(user.id, commit=False)

            # SECURITY: Also invalidate all trusted-device ("remember this device") tokens.
            # Those tokens exist to skip 2FA, tied to the 2FA enrollment that created them.
            # If they survive a disable, a later re-enroll (new TOTP secret, new backup
            # codes) can still be bypassed by an old device_token+fingerprint pair minted
            # under the *previous* enrollment — silently defeating the point of
            # re-enrolling. Mirrors change_password(), which invalidates trusted devices
            # for the same reason.
            trusted_device_repo = TrustedDeviceRepository(db)
            trusted_devices_deleted = trusted_device_repo.delete_user_devices(user.id)

            # Disable 2FA
            user.totp_secret = None
            user.two_factor_enabled = False

            # Commit transaction atomically
            db.commit()
            # 2FA is off: the person's other sessions end, this one stays (SESSION-END-ON-ACCOUNT-CHANGE).
            end_user_sessions(db, user, keep_current=True)
            reauth.clear_totp_setup()
            _clear_pending_totp_secret()

            # Log disablement (after successful commit)
            # CRITICAL: Never log sensitive data
            # CRITICAL: Include IP address and User-Agent for security auditing
            ip_address = get_remote_address()
            user_agent = request.headers.get("User-Agent", "Unknown")
            log_action(
                "2fa_disabled",
                "user",
                user.id,
                {
                    "ip_address": ip_address,
                    "user_agent": user_agent,
                    "backup_codes_deleted": deleted_count,
                    "trusted_devices_deleted": trusted_devices_deleted,
                },
                user.org_id,
                user.id,
            )

            from app.core.utils.emit_event import emit_event

            emit_event(
                event_type="user.2fa_disabled",
                entity_type="user",
                entity_id=user.id,
                org_id=user.org_id,
                actor_id=user.id,
                actor_label=user.email,
                payload={"ip": ip_address},
            )

            return jsonify({"disabled": True}), 200

        except Exception:
            # Rollback on any error during disable/code deletion
            db.rollback()
            logger.exception("Failed to disable 2FA or delete backup codes")
            raise

    except Exception:
        db.rollback()
        logger.exception("Failed to disable 2FA")
        return jsonify({"error": "Internal server error"}), 500
    # Don't close session here - let middleware teardown handle it


@auth_bp.route("/2fa/cancel", methods=["POST"])
def cancel_2fa():
    """Cancel pending 2FA verification and clear the session

    CRITICAL: session.clear() ensures all authentication state is removed
    This prevents session fixation and ensures clean cancellation

    This endpoint clears any pending_2fa_user_id from the session.
    After calling this, the user must complete the full login flow again
    (email/password + 2FA if enabled).

    The sign-in page sends ``X-Keep-Cookie: 1``: end the attempt on the server and set no cookie. It sends this as the
    form closes or the page goes, so the answer can arrive after somebody else has signed in, or while Google's
    sign-in is keeping its state in the same cookie, and must not wipe either.
    """
    # CRITICAL: Clear ALL authentication-related session data
    # Use session.clear() instead of individual pops for complete cleanup
    # False positive (bize-session-clear-without-rotate): cancel_2fa intentionally ends the
    # session with nothing re-established afterward (AC17) — same reasoning as logout().
    had_pending = "pending_2fa_user_id" in session
    revoke_pending_login(db_session())
    session.clear()  # nosemgrep: bize-session-clear-without-rotate
    # Modified and empty clears the cookie; unmodified and empty sends no Set-Cookie at all.
    session.modified = request.headers.get("X-Keep-Cookie") != "1"

    return jsonify({"cancelled": True, "had_pending": had_pending}), 200


@auth_bp.route("/session-timeout", methods=["GET", "PUT"])
@requires_auth
def manage_session_timeout():
    """Get or update user's session timeout preference.

    Default is conservative (24h); long sessions (e.g. 30 days) are only available
    via explicit user choice in settings (not applied by default).
    GET: Returns current session timeout in minutes, plus min/max bounds.
    PUT: Updates session timeout (min/max from session_security constants).
    """
    user = g.current_user
    if not user:
        return jsonify({"error": "Not authenticated"}), 401

    db = db_session()
    try:
        user_repo = UserRepository(db)

        if request.method == "GET":
            # Get current timeout
            timeout = getattr(user, "session_timeout_minutes", DEFAULT_SESSION_TIMEOUT_MINUTES)
            return jsonify(
                {
                    "session_timeout_minutes": timeout,
                    "min_session_timeout_minutes": MIN_SESSION_TIMEOUT_MINUTES,
                    "max_session_timeout_minutes": MAX_SESSION_TIMEOUT_MINUTES,
                }
            ), 200

        elif request.method == "PUT":
            # Update timeout
            try:
                timeout_minutes = read_json(SessionTimeoutInput).session_timeout_minutes
            except InvalidInputError as exc:
                return exc.response()

            # Update user's session timeout
            updated_user = user_repo.update_session_timeout(user.id, timeout_minutes)
            if not updated_user:
                return jsonify({"error": "Failed to update session timeout"}), 500

            # Update session with new timeout
            session["session_timeout_minutes"] = timeout_minutes

            return jsonify({"session_timeout_minutes": timeout_minutes}), 200

    except Exception:
        logger.exception("Failed to manage session timeout")
        return jsonify({"error": "Internal server error"}), 500
    # Don't close session here - let middleware teardown handle it


@auth_bp.route("/password-policy-check", methods=["POST"])
def check_password_policy():
    """Check password against policy and return warnings (does not block)

    This endpoint provides password policy warnings to help users create stronger passwords.
    It does NOT block users from proceeding - it only provides warnings.
    """
    try:
        password = read_json(PasswordPolicyInput).password
    except InvalidInputError as exc:
        return exc.response()

    if not password:
        return jsonify({"warnings": [], "is_valid": True}), 200

    warnings = []

    # Check password length (warn if < 8 characters)
    if len(password) < 8:
        warnings.append("Password should be at least 8 characters long")

    # Check for uppercase letter
    if not any(c.isupper() for c in password):
        warnings.append("Password should contain at least one uppercase letter")

    # Check for lowercase letter
    if not any(c.islower() for c in password):
        warnings.append("Password should contain at least one lowercase letter")

    # Check for number
    if not any(c.isdigit() for c in password):
        warnings.append("Password should contain at least one number")

    # Check for special character
    special_chars = "!@#$%^&*()_+-=[]{}|;:,.<>?"
    if not any(c in special_chars for c in password):
        warnings.append("Password should contain at least one special character (!@#$%^&*()_+-=[]{}|;:,.<>?)")

    # Return warnings (user can still proceed)
    return jsonify({"warnings": warnings, "is_valid": len(warnings) == 0}), 200


@auth_bp.route("/change-password", methods=["POST"])
@requires_auth
def change_password():
    """Change user password. Requires authentication and current password verification."""
    from flask_wtf.csrf import generate_csrf

    try:
        data = read_json(ChangePasswordInput)
    except InvalidInputError as exc:
        return exc.response()

    current_password = data.current_password
    new_password = data.new_password
    new_password_confirm = data.new_password_confirm

    # Validate passwords match
    if new_password != new_password_confirm:
        return InvalidInputError({"new_password_confirm": "New passwords do not match"}).response()

    try:
        validate_new_password(new_password)
    except PeopleError as err:
        return InvalidInputError({"new_password": str(err)}).response()

    # Ensure new password is different from current
    if current_password == new_password:
        return InvalidInputError({"new_password": "New password must be different from current password"}).response()

    user = g.current_user
    if not user:
        return jsonify({"error": "Not authenticated"}), 401

    db = db_session()
    try:
        auth_service = AuthService(db)
        user_repo = UserRepository(db)

        # Verify current password (return 400 so user stays logged in and sees the error)
        if not auth_service.verify_password(current_password, user.password_hash):
            logger.warning(f"Failed password change attempt for user {user.id}")
            return jsonify({"error": "Current password is incorrect. Please try again."}), 400

        # Hash new password using bcrypt (production-ready)
        new_password_hash = auth_service.hash_password(new_password)

        # Update user password
        updated_user = user_repo.update_user(user_id=user.id, org_id=user.org_id, password_hash=new_password_hash)

        if not updated_user:
            return jsonify({"error": "Failed to update password"}), 500

        # Invalidate trusted devices on other machines; current session stays valid (no logout)
        trusted_device_repo = TrustedDeviceRepository(db)
        trusted_device_repo.delete_user_devices(user.id)
        db.commit()

        # Log password change
        # CRITICAL: Never log passwords
        # CRITICAL: Include IP address and User-Agent for security auditing
        ip_address = get_remote_address()
        user_agent = request.headers.get("User-Agent", "Unknown")
        log_action(
            "password_change",
            "user",
            user.id,
            {"ip_address": ip_address, "user_agent": user_agent},
            user.org_id,
            user.id,
        )

        # Rotate session ID on password change: clear and re-establish so the cookie gets a new
        # identifier. Prevents session fixation; user stays logged in on this device; other devices
        # were already invalidated via trusted_device cleanup above. Intentional UX + security
        # balance; matches industry best practice. Session regeneration does not bypass 2FA
        # (2FA is enforced at login only; this session carries no "skip 2FA" state).
        # CRITICAL: Use the shared rotate_session() helper (same as login/signup/verify-2fa)
        # rather than a hand-rolled session.clear(), so `session.permanent` (itself stored
        # as a session key) is reliably re-set to True. A bare session.clear() + manual
        # key-by-key restore silently drops it, downgrading the post-password-change cookie
        # from a persistent session back to a browser-session-only cookie.
        new_session_data = auth_service.generate_session(updated_user)
        rotate_session()
        session.update(new_session_data)
        session["last_activity_at"] = datetime.now(UTC).isoformat()
        session["session_timeout_minutes"] = (
            getattr(updated_user, "session_timeout_minutes", None) or DEFAULT_SESSION_TIMEOUT_MINUTES
        )
        session.modified = True  # Single write flag at end of mutation
        # The new password already ended the other sessions (GL-A02); their open Pulse streams end too
        # (SESSION-END-ON-ACCOUNT-CHANGE). This device's stream re-tickets on the new session.
        cut_streams(db, updated_user.id, updated_user.org_id)

        # The page that asked still holds the ended session's CSRF token; hand it this one's. In the answer, not left to
        # /auth/csrf-token: the two-factor gate refuses that to an administrator who hasn't set two-factor up yet.
        return jsonify({"message": "Password updated successfully", "csrf_token": generate_csrf()}), 200

    except Exception:
        logger.exception("Failed to change password")
        return jsonify({"error": "Internal server error"}), 500
    # Don't close session here - let middleware teardown handle it


@auth_bp.route("/settings", methods=["GET", "PUT"])
@requires_auth
def manage_user_settings():
    """Get or update user settings (first/last name, email, phone_number)

    GET: Returns current user settings including org_name, first_name/last_name, email, and phone_number
    PUT: Updates first_name/last_name, email, and phone_number (org_name is not editable)
    """
    user = g.current_user
    if not user:
        return jsonify({"error": "Not authenticated"}), 401

    db = db_session()
    try:
        user_repo = UserRepository(db)

        if request.method == "GET":
            # Get current settings
            # Use g.org_name from middleware (safe primitive) instead of g.current_org.name (may be detached)
            return jsonify(
                {
                    "org_name": getattr(g, "org_name", None),
                    "first_name": user.first_name or "",
                    "last_name": user.last_name or "",
                    "email": user.email,
                    "phone_number": user.phone_number or "",
                }
            ), 200

        elif request.method == "PUT":
            # Update settings
            try:
                data = read_json(UserSettingsInput)
                if not data.model_fields_set:
                    raise InvalidInputError({"_body": "Include a profile field to update."})
            except InvalidInputError as exc:
                return exc.response()

            email = data.email
            first_name = data.first_name
            last_name = data.last_name
            phone_number = data.phone_number

            if email is not None:
                is_valid, error_msg = validate_email(email)
                if not is_valid:
                    return InvalidInputError({"email": error_msg}).response()

            # Normalize phone number if provided (reusable function for consistency)
            from app.core.utils.phone_normalization import normalize_phone_number

            if phone_number is not None:
                try:
                    # Empty string means clear the phone number
                    phone_number = normalize_phone_number(phone_number) if phone_number else None
                except ValueError as e:
                    return InvalidInputError({"phone_number": str(e)}).response()

            # Update user
            try:
                updated_user = user_repo.update_user(
                    user_id=user.id,
                    org_id=user.org_id,
                    email=email,
                    phone_number=phone_number,
                    first_name=first_name,
                    last_name=last_name,
                )
            except EmailConflictError as e:
                # Email conflict - return 409 Conflict
                return jsonify({"error": str(e)}), 409

            if not updated_user:
                return jsonify({"error": "Failed to update settings"}), 500

            # Extract values immediately after update (before object might become detached)
            # Use updated values if provided, otherwise use original values
            final_email = email if email is not None else user.email
            final_phone = phone_number if phone_number is not None else (user.phone_number or "")
            final_first_name = first_name if first_name is not None else (user.first_name or "")
            final_last_name = last_name if last_name is not None else (user.last_name or "")

            # Update session email if it changed
            if email and email != user.email:
                session["user_email"] = email

            # Log settings update
            log_action(
                "update",
                "user_settings",
                user.id,
                {
                    "email_updated": email is not None,
                    "phone_updated": phone_number is not None,
                    "first_name_updated": first_name is not None,
                    "last_name_updated": last_name is not None,
                },
                user.org_id,
                user.id,
            )

            return jsonify(
                {
                    "message": "Settings updated successfully",
                    "org_name": getattr(g, "org_name", None),
                    "first_name": final_first_name,
                    "last_name": final_last_name,
                    "email": final_email,
                    "phone_number": final_phone,
                }
            ), 200

    except Exception:
        db.rollback()
        logger.exception("Failed to manage user settings")
        return jsonify({"error": "Internal server error"}), 500
    # Don't close session here - let middleware teardown handle it
