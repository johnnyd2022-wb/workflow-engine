"""Re-authentication for changes to how someone signs in (wb AUTH-PASSKEYS).

Adding a passkey, adding an authenticator app to an account a passkey already protects, and removing the last
second factor all need fresh proof that the person at the keyboard owns the account. That proof is the password,
or a sign-in (password or Google) within ``REAUTH_WINDOW_SECONDS``. A password confirmed through
``POST /api/core/passkeys/reauth`` counts for the same window, so the authenticator-app set-up (whose own requests
carry no password) can follow it.

Every route that checks a password here shares one rate-limit bucket per signed-in person (``REAUTH_RATE_LIMIT``),
so the routes together allow five guesses a minute and twenty an hour, not five each.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from flask import request, session

from app.core.security.auth_service import AuthService

# A sign-in this recent counts as re-authentication. Matches Google sign-in's window for adding a password.
REAUTH_WINDOW_SECONDS = 600
REAUTH_RATE_LIMIT = "5 per minute;20 per hour"
REAUTH_RATE_SCOPE = "passkeys-reauth"
_REAUTH_AT_KEY = "reauth_at"


def rate_key() -> str:
    return f"passkeys:{session.get('user_id') or request.remote_addr}"


def password_ok(user, password: str | None) -> bool:
    return bool(password and user.password_hash and AuthService.verify_password(password, user.password_hash))


def _within_window(started_at: float) -> bool:
    return 0 <= time.time() - started_at <= REAUTH_WINDOW_SECONDS


def signed_in_recently() -> bool:
    """A sign-in, or a password confirmed through /reauth, within the window."""
    created = session.get("created_at")
    if created:
        try:
            signed_in_at = datetime.fromisoformat(created)
        except (TypeError, ValueError):
            signed_in_at = None
        if signed_in_at is not None:
            if signed_in_at.tzinfo is None:
                signed_in_at = signed_in_at.replace(tzinfo=UTC)
            if _within_window(signed_in_at.timestamp()):
                return True
    for key in ("google_authenticated_at", _REAUTH_AT_KEY):
        try:
            if _within_window(float(session.get(key, 0) or 0)):
                return True
        except (TypeError, ValueError):
            continue
    return False


def reauthenticated(user, password: str | None) -> bool:
    """True with a correct password (which also opens the window) or inside the window."""
    if password_ok(user, password):
        session[_REAUTH_AT_KEY] = time.time()
        return True
    return signed_in_recently()


def record_totp_setup() -> None:
    """Allow the setup dialog to undo the TOTP factor it just enabled."""
    session["totp_setup_at"] = time.time()


def totp_setup_recently() -> bool:
    return _within_window(session.get("totp_setup_at", 0))


def clear_totp_setup() -> None:
    session.pop("totp_setup_at", None)
