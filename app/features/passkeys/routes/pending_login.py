"""Bind a signed session to a live second-factor sign-in on the server."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from flask import session

from app.core.security.tenant_scope import tenant_scope
from app.features.passkeys.repositories.pending_login_repo import PendingLoginRepository

PENDING_2FA_EXPIRY_MINUTES = 5
LOGIN_CHALLENGE_KEY = "passkey_login_challenge"
_KEYS = ("pending_2fa_org_id", "pending_2fa_user_id", "pending_2fa_id")


def pending_login_ids():
    try:
        return tuple(UUID(session[key]) for key in _KEYS)
    except (KeyError, TypeError, ValueError):
        return None


def clear_pending_login():
    for key in (*_KEYS, LOGIN_CHALLENGE_KEY, "pending_auth_method", "pending_google_sub"):
        session.pop(key, None)


def revoke_pending_login(db):
    ids = pending_login_ids()
    if ids:
        with tenant_scope(ids[0]):
            PendingLoginRepository(db).revoke(*ids)
        db.commit()
    clear_pending_login()


def start_pending_login(db, user):
    now = datetime.now(UTC)
    with tenant_scope(user.org_id):
        pending = PendingLoginRepository(db).issue(
            user.org_id, user.id, now, now + timedelta(minutes=PENDING_2FA_EXPIRY_MINUTES)
        )
    db.commit()
    clear_pending_login()
    session.update(zip(_KEYS, map(str, (user.org_id, user.id, pending.id)), strict=True))
