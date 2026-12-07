"""Request schemas for the passkey endpoints. The credential is nested JSON from the browser, so it gets a
closed shape with size caps (conventions §4), before py_webauthn parses it."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field, StringConstraints

from app.api.routes.auth_payloads import DeviceFingerprint
from app.utils.request_validation import JsonInput

_B64URL = r"^[A-Za-z0-9_-]*={0,2}$"


def _b64(max_length: int, min_length: int = 1):
    return Annotated[str, StringConstraints(pattern=_B64URL, min_length=min_length, max_length=max_length)]


Password = Annotated[str, StringConstraints(min_length=1, max_length=1024)]
PasskeyName = Annotated[str, StringConstraints(max_length=200)]
Transport = Annotated[str, StringConstraints(pattern=r"^[a-z-]{1,32}$")]


class _Lenient(JsonInput):
    # Browsers add fields over time (publicKey, publicKeyAlgorithm, ...); ignore what we don't read, but keep
    # strict types on what we do.
    model_config = ConfigDict(extra="ignore")


class AttestationResponse(_Lenient):
    client_data_json: _b64(8192) = Field(alias="clientDataJSON")
    attestation_object: _b64(65536) = Field(alias="attestationObject")
    transports: list[Transport] = Field(default_factory=list, max_length=8)


class AssertionResponse(_Lenient):
    client_data_json: _b64(8192) = Field(alias="clientDataJSON")
    authenticator_data: _b64(8192) = Field(alias="authenticatorData")
    signature: _b64(2048)
    user_handle: _b64(1024, min_length=0) | None = Field(default=None, alias="userHandle")


class _Credential(_Lenient):
    id: _b64(1400)
    raw_id: _b64(1400) = Field(alias="rawId")
    type: Literal["public-key"]
    authenticator_attachment: Annotated[str, StringConstraints(max_length=32)] | None = Field(
        default=None, alias="authenticatorAttachment"
    )


class CredProps(_Lenient):
    rk: bool | None = None


class RegistrationExtensions(_Lenient):
    cred_props: CredProps | None = Field(default=None, alias="credProps")


class RegistrationCredential(_Credential):
    response: AttestationResponse
    # Unsigned and browser-reported: only the Settings label reads it (spec PL11), never an access decision.
    client_extension_results: RegistrationExtensions = Field(
        default_factory=RegistrationExtensions, alias="clientExtensionResults"
    )

    @property
    def discoverable(self) -> bool | None:
        props = self.client_extension_results.cred_props
        return props.rk if props else None


class AuthenticationCredential(_Credential):
    response: AssertionResponse


class ReauthInput(JsonInput):
    password: Password | None = None


class RegistrationOptionsInput(JsonInput):
    password: Password | None = None
    # Set up one of your passkeys again so it works for passwordless sign-in (spec PL12).
    replace_passkey_id: Annotated[str, StringConstraints(max_length=64)] | None = None


class RegisterInput(JsonInput):
    credential: RegistrationCredential
    name: PasskeyName | None = None


class RenameInput(JsonInput):
    name: PasskeyName


class RemoveInput(JsonInput):
    password: Password | None = None


class LoginOptionsInput(JsonInput):
    pass


class LoginVerifyInput(JsonInput):
    credential: AuthenticationCredential
    remember_device: bool = False
    device_fingerprint: DeviceFingerprint = Field(default_factory=DeviceFingerprint)


class PasswordlessVerifyInput(JsonInput):
    credential: AuthenticationCredential


def credential_dict(credential: RegistrationCredential | AuthenticationCredential) -> dict:
    """The WebAuthn JSON py_webauthn parses, rebuilt from the validated fields only."""
    data = credential.model_dump(by_alias=True, exclude_none=True)
    data["clientExtensionResults"] = {}  # read from the validated model where needed, never passed through
    return data
