"""The WebAuthn ceremonies, wrapped round py_webauthn. No Flask imports: routes pass in the relying party,
the user and the database session, and turn ``PasskeyError`` into a response.

Decisions (plan ``.agents/plans/passkeys.md`` §5):

- Challenges are 32 random bytes in ``webauthn_challenges``: used once, for 120 seconds, by the user they were
  issued to. The caller keeps only the row id (in the session).
- User verification is *preferred*, user presence required, when a passkey is the second factor after a
  password: it proves possession, and requiring verification would shut out security keys without a PIN.
- Passwordless sign-in (wb AUTH-PASSKEYS-PASSWORDLESS) requires user verification: the passkey is then both
  factors. Its challenge is bound to nobody (``webauthn_login_challenges``); the user comes from the user handle
  the authenticator signed, and the credential must be registered to that same user.
- py_webauthn checks origin, RP ID hash, flags, signature and sign count. A sign count that does not go up is
  refused unless both sides are 0 (synced passkeys always report 0).
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import (
    base64url_to_bytes,
    parse_authentication_credential_json,
    parse_registration_credential_json,
)
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AttestationConveyancePreference,
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    CredentialDeviceType,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.db.models.user import User
from app.core.security.access_policy import access_expired
from app.core.security.tenant_scope import unscoped
from app.features.passkeys.config import RelyingParty
from app.features.passkeys.models.user_passkey import NAME_MAX_LENGTH, UserPasskey
from app.features.passkeys.repositories.challenge_repo import ChallengeRepository
from app.features.passkeys.repositories.login_challenge_repo import LoginChallengeRepository
from app.features.passkeys.repositories.passkey_repo import PasskeyRepository
from app.observability import get_logger

logger = get_logger(__name__)

CHALLENGE_BYTES = 32
CHALLENGE_TTL = timedelta(seconds=120)
# What the browser is told to wait for (it is only a hint); shorter than the challenge's life.
CEREMONY_TIMEOUT_MS = 90_000
REGISTER = "register"
AUTHENTICATE = "authenticate"
# A registration or assertion is a few KB at most; refuse anything absurd before parsing it.
MAX_CREDENTIAL_JSON_BYTES = 64 * 1024


class PasskeyError(Exception):
    """A ceremony that failed. ``code`` is stable for clients; ``message`` is plain English for people."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class PasswordlessRejectedError(PasskeyError):
    """A passwordless assertion that failed. ``user`` is set only when the credential is registered to the user
    its handle names, so the failure counts against that account's lockout (spec PL8); otherwise it is None."""

    def __init__(self, user: User | None = None):
        super().__init__("verification_failed", PASSWORDLESS_REJECTED, 401)
        self.user = user


PASSWORDLESS_REJECTED = "That passkey didn't work. Try again, or sign in with your email and password."


@dataclass(frozen=True)
class Ceremony:
    options: dict  # what navigator.credentials.create/get needs, JSON-ready
    challenge_id: UUID


def _now() -> datetime:
    return datetime.now(UTC)


def _user_handle(user: User) -> bytes:
    # Opaque, stable and not personal data; never shown. Passwordless sign-in reads it back as the user's id
    # (a primary-key lookup, no scan): spec PL-ASSUMPTION 1.
    return user.id.bytes


def _user_id_from_handle(handle: bytes | None) -> UUID | None:
    if not handle or len(handle) != 16:
        return None
    return UUID(bytes=handle)


_TRANSPORTS = {t.value: t for t in AuthenticatorTransport}


def _descriptors(passkeys: list[UserPasskey]) -> list[PublicKeyCredentialDescriptor]:
    descriptors = []
    for p in passkeys:
        transports = [_TRANSPORTS[t] for t in (p.transports or []) if t in _TRANSPORTS]
        descriptors.append(PublicKeyCredentialDescriptor(id=p.credential_id, transports=transports or None))
    return descriptors


def _new_challenge(db: Session, user: User, purpose: str) -> tuple[bytes, UUID]:
    challenge = secrets.token_bytes(CHALLENGE_BYTES)
    now = _now()
    row = ChallengeRepository(db).issue_challenge(user.org_id, user.id, purpose, challenge, now, now + CHALLENGE_TTL)
    return challenge, row.id


def _take_challenge(db: Session, user: User, challenge_id, purpose: str) -> bytes:
    try:
        challenge_uuid = challenge_id if isinstance(challenge_id, UUID) else UUID(str(challenge_id))
    except (TypeError, ValueError):
        challenge_uuid = None
    challenge = (
        ChallengeRepository(db).consume(user.org_id, user.id, challenge_uuid, purpose, _now())
        if challenge_uuid
        else None
    )
    if challenge is None:
        raise PasskeyError("challenge_invalid", "That passkey request has expired. Please try again.", 401)
    return challenge


def _parse_json(credential) -> dict:
    if isinstance(credential, str):
        if len(credential.encode()) > MAX_CREDENTIAL_JSON_BYTES:
            raise PasskeyError("invalid_credential", "That passkey response could not be read.")
        try:
            credential = json.loads(credential)
        except ValueError:
            raise PasskeyError("invalid_credential", "That passkey response could not be read.") from None
    if not isinstance(credential, dict) or len(json.dumps(credential)) > MAX_CREDENTIAL_JSON_BYTES:
        raise PasskeyError("invalid_credential", "That passkey response could not be read.")
    return credential


# --- enrolment -------------------------------------------------------------------------------------------


def registration_options(
    db: Session, rp: RelyingParty, user: User, *, replacing: UserPasskey | None = None
) -> Ceremony:
    """Options for ``navigator.credentials.create()``. ``replacing`` (one of the user's own passkeys, being set up
    again for passwordless sign-in) is left out of ``excludeCredentials`` so the same security key can be used,
    and the new one is asked to be discoverable."""
    existing = [
        p
        for p in PasskeyRepository(db).list_for_user(user.org_id, user.id)
        if replacing is None or p.id != replacing.id
    ]
    challenge, challenge_id = _new_challenge(db, user, REGISTER)
    display = " ".join(part for part in (user.first_name, user.last_name) if part) or user.email
    options = generate_registration_options(
        rp_id=rp.rp_id,
        rp_name=rp.rp_name,
        user_id=_user_handle(user),
        user_name=user.email,
        user_display_name=display,
        challenge=challenge,
        timeout=CEREMONY_TIMEOUT_MS,
        attestation=AttestationConveyancePreference.NONE,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED if replacing else ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
        exclude_credentials=_descriptors(existing),
    )
    data = json.loads(options_to_json(options))
    # Ask the browser to say whether the passkey is discoverable (credProps.rk): the Settings label (spec PL11).
    data["extensions"] = {**data.get("extensions", {}), "credProps": True}
    return Ceremony(options=data, challenge_id=challenge_id)


def clean_name(name: str | None) -> str | None:
    """A person's name for a passkey: trimmed, single-spaced, 1-64 characters. None when empty."""
    if name is None:
        return None
    if not isinstance(name, str):
        raise PasskeyError("invalid_name", "Give the passkey a name of up to 64 characters.")
    cleaned = " ".join(name.split())
    if not cleaned:
        return None
    if len(cleaned) > NAME_MAX_LENGTH or any(ord(ch) < 32 for ch in cleaned):
        raise PasskeyError("invalid_name", "Give the passkey a name of up to 64 characters.")
    return cleaned


def default_name(device_type: str, platform: str | None) -> str:
    base = f"{platform} passkey" if platform else "Passkey"
    return base if device_type == CredentialDeviceType.MULTI_DEVICE.value else f"{base} (this device only)"


def complete_registration(
    db: Session,
    rp: RelyingParty,
    user: User,
    challenge_id,
    credential,
    *,
    name: str | None = None,
    platform: str | None = None,
    discoverable: bool | None = None,
) -> UserPasskey:
    """Verify the browser's ``navigator.credentials.create()`` result and store the passkey (flushed, not
    committed). Raises ``PasskeyError``."""
    challenge = _take_challenge(db, user, challenge_id, REGISTER)
    payload = _parse_json(credential)
    try:
        parsed = parse_registration_credential_json(payload)
        verified = verify_registration_response(
            credential=parsed,
            expected_challenge=challenge,
            expected_rp_id=rp.rp_id,
            expected_origin=list(rp.origins),
            require_user_presence=True,
            require_user_verification=False,
        )
    except WebAuthnException as exc:
        logger.info("passkey_registration_rejected", reason=type(exc).__name__, user_id=str(user.id))
        raise PasskeyError("verification_failed", "That passkey could not be added. Please try again.") from None

    repo = PasskeyRepository(db)
    if repo.credential_in_use(verified.credential_id):
        raise PasskeyError("already_registered", "That passkey is already in use on an account.", 409)

    device_type = verified.credential_device_type.value
    passkey = UserPasskey(
        org_id=user.org_id,
        user_id=user.id,
        credential_id=verified.credential_id,
        public_key=verified.credential_public_key,
        sign_count=verified.sign_count,
        transports=[t.value for t in (parsed.response.transports or [])],
        aaguid=verified.aaguid,
        name=clean_name(name) or default_name(device_type, platform),
        device_type=device_type,
        backup_eligible=device_type == CredentialDeviceType.MULTI_DEVICE.value,
        backed_up=bool(verified.credential_backed_up),
        discoverable=discoverable,
        created_at=_now(),
    )
    try:
        with db.begin_nested():
            repo.store_passkey(passkey)
    except IntegrityError:
        # Lost a race with another enrolment of the same credential: the UNIQUE constraint is the backstop.
        raise PasskeyError("already_registered", "That passkey is already in use on an account.", 409) from None
    return passkey


# --- sign-in (second factor) -----------------------------------------------------------------------------


def authentication_options(db: Session, rp: RelyingParty, user: User) -> Ceremony:
    passkeys = PasskeyRepository(db).list_for_user(user.org_id, user.id)
    if not passkeys:
        raise PasskeyError("no_passkeys", "This account has no passkeys. Use another method.", 400)
    challenge, challenge_id = _new_challenge(db, user, AUTHENTICATE)
    options = generate_authentication_options(
        rp_id=rp.rp_id,
        challenge=challenge,
        timeout=CEREMONY_TIMEOUT_MS,
        allow_credentials=_descriptors(passkeys),
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    return Ceremony(options=json.loads(options_to_json(options)), challenge_id=challenge_id)


def _verify_assertion(
    rp: RelyingParty, parsed, challenge: bytes, passkey: UserPasskey, *, require_user_verification: bool
) -> tuple[bool, str | None]:
    """py_webauthn's checks of one assertion against one stored passkey; on success, records the use on the row
    (flushed by the caller). Returns ``(user_verified, None)``, or ``(False, reason)`` when it is rejected.
    Shared by the second-factor and the passwordless sign-in, so both apply the same sign-count rule."""
    try:
        verified = verify_authentication_response(
            credential=parsed,
            expected_challenge=challenge,
            expected_rp_id=rp.rp_id,
            expected_origin=list(rp.origins),
            credential_public_key=passkey.public_key,
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=require_user_verification,
        )
    except WebAuthnException as exc:
        reason = type(exc).__name__
        if "sign count" in str(exc).lower():
            reason = "sign_count_regression"
            logger.warning("passkey_sign_count_regression", user_id=str(passkey.user_id), passkey_id=str(passkey.id))
        return False, reason

    passkey.sign_count = verified.new_sign_count
    passkey.last_used_at = _now()
    passkey.backed_up = bool(verified.credential_backed_up)
    passkey.device_type = verified.credential_device_type.value
    passkey.backup_eligible = passkey.device_type == CredentialDeviceType.MULTI_DEVICE.value
    return bool(verified.user_verified), None


def verify_authentication(
    db: Session, rp: RelyingParty, user: User, challenge_id, credential
) -> tuple[UserPasskey, bool]:
    """Verify ``navigator.credentials.get()`` for ``user`` and record the use (flushed, not committed).
    The caller holds the account row lock while the credential is checked and updated. Returns the passkey
    and whether the authenticator verified the user (for the audit row).

    The challenge is consumed first, so a failed attempt still burns it. Raises ``PasskeyError`` (401)."""
    challenge = _take_challenge(db, user, challenge_id, AUTHENTICATE)
    payload = _parse_json(credential)
    rejected = PasskeyError("verification_failed", "That passkey didn't work. Try again or use another method.", 401)
    try:
        parsed = parse_authentication_credential_json(payload)
    except WebAuthnException:
        raise rejected from None
    # Only this user's own passkeys, in their own org: another account's credential never matches.
    passkey = PasskeyRepository(db).get_by_credential_for_user(user.org_id, user.id, parsed.raw_id)
    if passkey is None:
        logger.info("passkey_authentication_rejected", reason="unknown_credential", user_id=str(user.id))
        raise rejected
    user_verified, reason = _verify_assertion(rp, parsed, challenge, passkey, require_user_verification=False)
    if reason:
        logger.info("passkey_authentication_rejected", reason=reason, user_id=str(user.id))
        raise rejected
    db.flush()
    return passkey, user_verified


# --- passwordless sign-in (wb AUTH-PASSKEYS-PASSWORDLESS) -------------------------------------------------


def passwordless_options(db: Session, rp: RelyingParty) -> Ceremony:
    """Options for a username-less ``navigator.credentials.get()``: no ``allowCredentials`` (the authenticator
    offers its discoverable passkeys for this site), user verification required. The challenge is bound to nobody."""
    challenge = secrets.token_bytes(CHALLENGE_BYTES)
    now = _now()
    row = LoginChallengeRepository(db).issue_challenge(challenge, now, now + CHALLENGE_TTL)
    options = generate_authentication_options(
        rp_id=rp.rp_id,
        challenge=challenge,
        timeout=CEREMONY_TIMEOUT_MS,
        allow_credentials=[],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return Ceremony(options=json.loads(options_to_json(options)), challenge_id=row.id)


def account_can_sign_in(db: Session, user: User) -> bool:
    """The account checks a passwordless sign-in shares with the password and Google ones (spec PL-ASSUMPTION 5):
    active (a pending invite isn't), not locked, access not expired, organisation active, and 2FA on (a passkey
    sets it; checked so a row that somehow disagrees never skips the second factor)."""
    if not user.is_active or access_expired(user) or not user.two_factor_enabled:
        return False
    locked = user.account_locked_until
    if locked and locked > _now():
        return False
    org = db.query(Organisation).filter(Organisation.id == user.org_id).one_or_none()
    return org is not None and org.status == OrganisationStatus.ACTIVE


def _answers_challenge(parsed, challenge: bytes) -> bool:
    """Whether the signed client data names ``challenge`` (py_webauthn checks it again, with the signature)."""
    try:
        named = json.loads(parsed.response.client_data_json).get("challenge", "")
        return secrets.compare_digest(base64url_to_bytes(named), challenge)
    except (ValueError, TypeError, AttributeError):
        return False


def verify_passwordless(db: Session, rp: RelyingParty, challenge_id, credential) -> tuple[User, UserPasskey, bool]:
    """Verify a username-less assertion and record the use (flushed, not committed). Returns the user (row locked
    for this transaction), the passkey and whether the user was verified (always true here).

    The challenge is consumed first, so any attempt burns it. The credential must be registered to exactly the
    user its signed user handle names, in that user's org; the assertion must carry user verification; the
    account must be able to sign in. Raises ``PasskeyError`` for a bad challenge or unreadable payload, and
    ``PasswordlessRejectedError`` for everything else, with ``user`` set when the failure should count against it."""
    try:
        challenge_uuid = challenge_id if isinstance(challenge_id, UUID) else UUID(str(challenge_id))
    except (TypeError, ValueError):
        challenge_uuid = None
    challenge = LoginChallengeRepository(db).consume(challenge_uuid, _now()) if challenge_uuid else None
    if challenge is None:
        raise PasskeyError("challenge_invalid", "That passkey request has expired. Please try again.", 401)
    payload = _parse_json(credential)
    try:
        parsed = parse_authentication_credential_json(payload)
    except WebAuthnException:
        raise PasswordlessRejectedError() from None

    # An answer to some other challenge (a second tab, a renewed autofill request) isn't a failed attempt on the
    # account: refuse it without counting (security audit, passwordless F1).
    if not _answers_challenge(parsed, challenge):
        logger.info("passkey_passwordless_rejected", reason="other_challenge")
        raise PasswordlessRejectedError()

    user_id = _user_id_from_handle(parsed.response.user_handle)
    passkey = PasskeyRepository(db).find_by_credential(parsed.raw_id) if user_id else None
    if passkey is None or passkey.user_id != user_id:
        # No handle, an unknown credential, or a credential that isn't the handle's user's: nobody has shown they
        # hold anything of an account here, so no account's counter moves (spec PL-ASSUMPTION 6).
        logger.info("passkey_passwordless_rejected", reason="unknown_credential_or_handle")
        raise PasswordlessRejectedError()

    with unscoped():
        user = (
            db.query(User)
            .filter(User.id == passkey.user_id, User.org_id == passkey.org_id)
            .populate_existing()
            .with_for_update(key_share=True)
            .one_or_none()
        )
    if user is None:
        raise PasswordlessRejectedError()
    # The passkey was read before the account was locked: read it again under the lock, so two sign-ins racing
    # with one device-bound key can't both pass the sign-count check against the same stale count.
    with unscoped():
        db.refresh(passkey)
    if not account_can_sign_in(db, user):
        logger.info("passkey_passwordless_rejected", reason="account_unavailable", user_id=str(user.id))
        raise PasswordlessRejectedError()

    user_verified, reason = _verify_assertion(rp, parsed, challenge, passkey, require_user_verification=True)
    if reason:
        logger.info("passkey_passwordless_rejected", reason=reason, user_id=str(user.id))
        raise PasswordlessRejectedError(user)
    # The authenticator just found this passkey with no hint from us, so it is discoverable.
    passkey.discoverable = True
    db.flush()
    return user, passkey, user_verified
