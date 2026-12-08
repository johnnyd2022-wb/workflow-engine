"""Authentication service for user authentication and session management"""

import hashlib
import hmac
import secrets
from uuid import UUID

import bcrypt
import pyotp
from flask import g, session
from sqlalchemy.orm import Session

from app.core.db.models.user import User
from app.core.db.repositories.backup_code_repo import BackupCodeRepository
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.core.db.repositories.user_repo import UserRepository
from app.core.utils.time import utc_now
from app.features.session_revocation.services.session_ids import SESSION_ID_KEY, new_session_id

# CRITICAL: Timing-parity dummy hash for `authenticate()`.
#
# Computed once at import time (bcrypt cost 12, same as a real password hash) so that a
# login attempt against a nonexistent email, an inactive account, or a mismatched org_id
# costs roughly the same wall-clock time as a login attempt against a real account with a
# wrong password. Without this, `bcrypt.checkpw` is only ever invoked on the "user exists"
# path, and its ~100ms+ cost vs. a sub-millisecond early return is a measurable timing
# side-channel an attacker can use to enumerate valid emails (and, when org_id is
# supplied, which org an email belongs to) even though the response body/status code are
# identical. The value itself is never checked against anything; only its bcrypt cost is
# used, so the specific plaintext doesn't matter.
_DUMMY_PASSWORD_HASH = bcrypt.hashpw(secrets.token_bytes(32), bcrypt.gensalt(rounds=12)).decode("utf-8")


def auth_stamp(password_hash: str | None) -> str:
    """A short fingerprint of a password hash, kept in the session (as Django's session auth hash
    is). It reveals nothing usable about the hash, and it changes whenever the password does."""
    return hmac.new(b"bize-session-auth", (password_hash or "").encode(), hashlib.sha256).hexdigest()[:32]


def session_stamp(user) -> str:
    """The stamp a signed-in session must carry: ``auth_stamp`` of the password, plus the user's
    ``session_generation`` (SESSION-END-ON-ACCOUNT-CHANGE). Bumping the generation ends every session
    signed in before, as a password change does. Generation 0 is exactly ``auth_stamp``, so sessions
    from before the generation existed carry on. ``tenant_context`` checks it on every request."""
    password_hash = getattr(user, "password_hash", None) if user is not None else None
    generation = (getattr(user, "session_generation", 0) or 0) if user is not None else 0
    if not generation:
        return auth_stamp(password_hash)
    return auth_stamp(f"{password_hash or ''}\x00generation:{generation}")


class AuthService:
    """Service for authentication and authorization"""

    def __init__(self, db: Session):
        self.db = db
        self.user_repo = UserRepository(db)
        self.org_repo = OrganisationRepository(db)
        self.backup_code_repo = BackupCodeRepository(db)

    @staticmethod
    def hash_password(password: str) -> str:
        """Hash a password using bcrypt (production-ready, secure password hashing)

        CRITICAL: bcrypt is designed for password hashing with:
        - Adaptive work factor (cost factor 12 = 2^12 rounds)
        - Automatic salt generation and storage
        - Protection against rainbow table attacks
        - Resistance to brute force attacks
        """
        # Generate bcrypt hash with cost factor 12 (2^12 = 4096 rounds)
        # bcrypt automatically generates and stores salt in the hash
        password_bytes = password.encode("utf-8")
        hashed = bcrypt.hashpw(password_bytes, bcrypt.gensalt(rounds=12))
        return hashed.decode("utf-8")

    @staticmethod
    def verify_password(password: str, password_hash: str) -> bool:
        """Verify a password against a hash (supports both bcrypt and legacy SHA-256)

        CRITICAL: Automatically rehashes old SHA-256 passwords to bcrypt on successful login
        This ensures all passwords are eventually migrated to secure bcrypt hashing
        """
        if not password or not password_hash:
            return False

        try:
            # Check if this is a bcrypt hash (starts with $2a$, $2b$, or $2y$)
            if password_hash.startswith("$2"):
                # Modern bcrypt hash - verify directly
                password_bytes = password.encode("utf-8")
                hash_bytes = password_hash.encode("utf-8")
                return bcrypt.checkpw(password_bytes, hash_bytes)
            else:
                # Legacy SHA-256 hash - verify and mark for rehashing
                # This allows old passwords to still work while migrating to bcrypt
                try:
                    salt, stored_hash = password_hash.split(":", 1)
                    computed_hash = hashlib.sha256((password + salt).encode()).hexdigest()
                    is_valid = hmac.compare_digest(computed_hash, stored_hash)
                    # Note: Rehashing should be done in the calling code after successful verification
                    return is_valid
                except (ValueError, AttributeError):
                    return False
        except (ValueError, AttributeError, Exception):
            return False

    @staticmethod
    def needs_rehash(password_hash: str) -> bool:
        """Check if a password hash needs to be rehashed (e.g., from SHA-256 to bcrypt)

        Returns True if the hash is not a bcrypt hash (legacy format)
        """
        return not password_hash.startswith("$2")

    def authenticate(self, email: str, password: str, org_id: UUID | None = None) -> User | None:
        """Authenticate a user by email and password

        CRITICAL: Automatically rehashes old SHA-256 passwords to bcrypt on successful login
        This ensures all passwords are eventually migrated to secure bcrypt hashing

        SECURITY: Always performs a bcrypt comparison, even when the account doesn't exist,
        is inactive, or doesn't belong to the supplied org_id. This closes a timing
        side-channel: without it, a nonexistent email (or a real email paired with the
        wrong org_id) would return near-instantly while a real account with a wrong
        password pays bcrypt's cost, letting an attacker enumerate valid emails/org
        membership by measuring response latency alone. See `_DUMMY_PASSWORD_HASH` above.
        """
        user = self.user_repo.get_user_by_email(email, org_id=org_id)
        if not user or not user.is_active:
            # Burn a comparable amount of time to the real-password-check path below.
            self.verify_password(password, _DUMMY_PASSWORD_HASH)
            return None

        if not self.verify_password(password, user.password_hash):
            return None

        # CRITICAL: Rehash old passwords to bcrypt if needed
        # This ensures all passwords are eventually migrated to secure bcrypt hashing
        if self.needs_rehash(user.password_hash):
            try:
                new_hash = self.hash_password(password)
                self.user_repo.update_user(user_id=user.id, org_id=user.org_id, password_hash=new_hash)
                self.db.commit()
            except Exception:
                # Log error but don't fail authentication
                # Password is still valid, just couldn't rehash
                self.db.rollback()
                pass

        return user

    def generate_session(
        self, user: User = None, user_id: UUID = None, user_email: str = None, org_id: UUID = None
    ) -> dict:
        """Generate session data for a user

        Can be called with either a User object or individual values.
        If user object is provided, it will be used. Otherwise, individual values are used.
        """
        # Support both User object and individual parameters
        if user:
            user_id = user.id
            user_email = user.email
            org_id = user.org_id

        if not user_id or not user_email or not org_id:
            raise ValueError("Must provide either user object or all of user_id, user_email, org_id")

        # Load org to get org_name
        org = self.org_repo.get_org_by_id(org_id)
        org_name = org.name if org else None

        if user is None:
            user = self.user_repo.get_user_by_id(user_id)
        session_data = {
            "user_id": str(user_id),
            # GL-A02: ties the session to the password it was signed in with; a password change
            # makes every other session's stamp stale (tenant_context checks it on each request).
            "auth_stamp": session_stamp(user),
            "org_id": str(org_id),
            "user_email": user_email,  # Store as user_email for consistency
            "org_name": org_name,  # Store org_name for lightweight access
            "created_at": utc_now().isoformat(),
            # FLAKE-LOGOUT-E2E: a random id for this signed-in session, so logout can end it on the
            # server too (the cookie is signed, and a copy of it stays valid after it is cleared).
            SESSION_ID_KEY: new_session_id(),
        }
        return session_data

    def get_current_user(self) -> User | None:
        """Get current user from Flask g or session"""
        # First check Flask g (set by middleware)
        if hasattr(g, "current_user") and g.current_user:
            return g.current_user

        # Fallback to session
        if "user_id" in session:
            user_id = UUID(session["user_id"])
            org_id = UUID(session["org_id"]) if "org_id" in session else None
            return self.user_repo.get_user_by_id(user_id, org_id=org_id)

        return None

    def get_current_org_id(self) -> UUID | None:
        """Get current organisation ID from Flask g or session"""
        if hasattr(g, "current_org_id") and g.current_org_id:
            return g.current_org_id

        if "org_id" in session:
            return UUID(session["org_id"])

        return None

    def verify_totp(self, user: User, token: str) -> bool:
        """Verify a TOTP token for a user"""
        if not user.totp_secret:
            return False
        totp = pyotp.TOTP(user.totp_secret)
        return totp.verify(token, valid_window=1)

    def generate_backup_codes(self, org_id: UUID, user_id: UUID, count: int = 10) -> list[str]:
        """Generate backup codes for a user

        Args:
            org_id: Org ID the user belongs to
            user_id: User ID to generate codes for
            count: Number of codes to generate (default 10)

        Returns:
            List of plaintext backup codes (for one-time display to user)
            CRITICAL: These codes should NEVER be logged
        """
        return self.backup_code_repo.generate_and_store_codes(org_id, user_id, count)

    def verify_backup_code(self, user_id: UUID, code: str, *, commit: bool = True) -> bool:
        """Verify a backup code and mark it as consumed if valid

        Args:
            user_id: User ID
            code: Plaintext backup code to verify

        Returns:
            True if code is valid and was consumed, False otherwise
        """
        return self.backup_code_repo.verify_and_consume_code(user_id, code, commit=commit)

    def delete_backup_codes(self, user_id: UUID, commit: bool = False) -> int:
        """Delete all backup codes for a user (used when disabling 2FA)

        Args:
            user_id: User ID
            commit: Whether to commit the transaction (default False, let caller control)

        Returns:
            Number of codes deleted
        """
        return self.backup_code_repo.delete_all_codes_for_user(user_id, commit=commit)
