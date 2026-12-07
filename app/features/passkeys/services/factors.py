"""What "two-factor on" means once a passkey can be the second factor.

``users.two_factor_enabled`` is "has at least one second factor": an authenticator app (TOTP) or a passkey.
Keeping that one flag means the admin 2FA policy, ``/auth/me``, Google sign-in's challenge and the staff admin
site need no change. TOTP is on when ``totp_secret`` is set *and* ``two_factor_enabled``; a user who already has
2FA keeps an unconfirmed TOTP secret in their session, never on the row (``auth_routes.enroll_2fa``), so that
rule holds.

Backup codes and remembered devices belong to the account's 2FA, not to one method: they are made with the
first factor and removed with the last.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.db.models.user import User
from app.core.db.repositories.trusted_device_repo import TrustedDeviceRepository
from app.core.security.auth_service import AuthService
from app.features.passkeys.repositories.passkey_repo import PasskeyRepository

BACKUP_CODE_COUNT = 10


def totp_active(user: User) -> bool:
    return bool(user.two_factor_enabled and user.totp_secret)


def passkey_count(db: Session, user: User) -> int:
    return PasskeyRepository(db).count_for_user(user.org_id, user.id)


def second_factor_methods(db: Session, user: User) -> list[str] | None:
    """What the sign-in page offers, best first: ``["passkey", "code"]`` with a passkey (``code`` is an
    authenticator or backup code). None without one, so ``/auth/login``'s body stays exactly as before."""
    return ["passkey", "code"] if passkey_count(db, user) else None


def first_factor_added(db: Session, user: User) -> list[str] | None:
    """Turn 2FA on for ``user`` if a passkey is their first factor. Returns the new backup codes (shown once),
    or None when 2FA was already on. Flushes; the caller commits."""
    if user.two_factor_enabled:
        return None
    auth = AuthService(db)
    # An authenticator-app enrolment that was started and never confirmed must not become a live factor now
    # that two_factor_enabled turns true.
    user.totp_secret = None
    auth.delete_backup_codes(user.id, commit=False)
    codes = auth.generate_backup_codes(user.org_id, user.id, count=BACKUP_CODE_COUNT)
    user.two_factor_enabled = True
    db.flush()
    return codes


def is_last_factor(db: Session, user: User) -> bool:
    """Whether removing one passkey would leave no second factor."""
    return not totp_active(user) and passkey_count(db, user) <= 1


def turn_off_two_factor(db: Session, user: User) -> dict:
    """Remove everything tied to 2FA (the last factor is going): backup codes, remembered devices, the TOTP
    secret and the flag. Passkeys are the caller's to delete. Flushes; the caller commits."""
    codes = AuthService(db).delete_backup_codes(user.id, commit=False)
    devices = TrustedDeviceRepository(db).delete_user_devices(user.id)
    user.totp_secret = None
    user.two_factor_enabled = False
    db.flush()
    return {"backup_codes_deleted": codes, "trusted_devices_deleted": devices}
