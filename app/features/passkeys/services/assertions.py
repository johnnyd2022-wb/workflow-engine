"""Verify a WebAuthn assertion independently of the account and session models."""

from webauthn import verify_authentication_response
from webauthn.authentication.verify_authentication_response import VerifiedAuthentication
from webauthn.helpers.exceptions import InvalidAuthenticationResponse
from webauthn.helpers.structs import AuthenticationCredential

from app.features.passkeys.config import RelyingParty


def verify_assertion(
    rp: RelyingParty,
    assertion: AuthenticationCredential,
    *,
    challenge: bytes,
    credential_id: bytes,
    public_key: bytes,
    sign_count: int,
    require_user_verification: bool,
) -> VerifiedAuthentication:
    """The caller consumes the challenge, selects the principal's key and persists the updated counter."""
    if assertion.raw_id != credential_id:
        raise InvalidAuthenticationResponse("Unexpected credential ID")
    return verify_authentication_response(
        credential=assertion,
        expected_challenge=challenge,
        expected_rp_id=rp.rp_id,
        expected_origin=list(rp.origins),
        credential_public_key=public_key,
        credential_current_sign_count=sign_count,
        require_user_verification=require_user_verification,
    )
