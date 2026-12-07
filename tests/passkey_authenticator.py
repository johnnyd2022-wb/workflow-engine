"""A software WebAuthn authenticator for tests: real P-256 keys, real CBOR, real signatures.

It answers ``navigator.credentials.create/get`` options (the JSON our endpoints return) with the JSON a browser
would send, so the real py_webauthn verification runs end to end. Every knob a test needs to forge a bad
response is a keyword: origin, RP ID, challenge, sign count, flags.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
from dataclasses import dataclass, field

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

UP, UV, BE, BS, AT = 0x01, 0x04, 0x08, 0x10, 0x40


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass
class SoftCredential:
    credential_id: bytes
    private_key: ec.EllipticCurvePrivateKey
    rp_id: str
    sign_count: int = 0
    synced: bool = True
    user_handle: bytes | None = None  # the user.id the server put in the registration options

    def cose_public_key(self) -> bytes:
        numbers = self.private_key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")})


@dataclass
class SoftAuthenticator:
    """``synced=True`` behaves like an iCloud/Google passkey (backup eligible and backed up, counter always 0);
    ``synced=False`` like a security key (device-bound, counter goes up by one per use)."""

    origin: str
    rp_id: str
    synced: bool = True
    user_verified: bool = True
    # What the browser reports as credProps.rk at registration: True/False, or None to leave the extension out.
    report_rk: bool | None = None
    credentials: list[SoftCredential] = field(default_factory=list)

    def _flags(self, extra: int = 0) -> int:
        flags = UP | extra
        if self.user_verified:
            flags |= UV
        if self.synced:
            flags |= BE | BS
        return flags

    @staticmethod
    def _client_data(kind: str, challenge: str, origin: str) -> bytes:
        return json.dumps(
            {"type": kind, "challenge": challenge, "origin": origin, "crossOrigin": False}, separators=(",", ":")
        ).encode()

    def create(
        self, options: dict, *, origin: str | None = None, rp_id: str | None = None, credential_id: bytes | None = None
    ) -> dict:
        """Answer registration options. ``credential_id`` lets a test reuse an id (uniqueness checks)."""
        rp_id = rp_id or options["rp"]["id"]
        cred = SoftCredential(
            credential_id=credential_id or os.urandom(32),
            private_key=ec.generate_private_key(ec.SECP256R1()),
            rp_id=rp_id,
            synced=self.synced,
            user_handle=unb64url(options["user"]["id"]) if options.get("user", {}).get("id") else None,
        )
        cose = cred.cose_public_key()
        attested = bytes(16) + struct.pack(">H", len(cred.credential_id)) + cred.credential_id + cose
        auth_data = hashlib.sha256(rp_id.encode()).digest() + bytes([self._flags(AT)]) + struct.pack(">I", 0) + attested
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        client_data = self._client_data("webauthn.create", options["challenge"], origin or self.origin)
        self.credentials.append(cred)
        out = {
            "id": b64url(cred.credential_id),
            "rawId": b64url(cred.credential_id),
            "type": "public-key",
            "authenticatorAttachment": "platform",
            "response": {
                "clientDataJSON": b64url(client_data),
                "attestationObject": b64url(attestation),
                "transports": ["internal", "hybrid"],
            },
        }
        if self.report_rk is not None:
            out["clientExtensionResults"] = {"credProps": {"rk": self.report_rk}}
        return out

    def get(
        self,
        options: dict,
        *,
        credential: SoftCredential | None = None,
        origin: str | None = None,
        rp_id: str | None = None,
        sign_count: int | None = None,
        challenge: str | None = None,
        user_handle: bytes | None | str = "stored",
    ) -> dict:
        """Answer authentication options with the first allowed credential this authenticator holds. With an empty
        ``allowCredentials`` (passwordless sign-in) it answers with its first credential, discoverable-style, and
        sends that credential's user handle. ``user_handle`` overrides it (None leaves it out)."""
        discoverable = not options.get("allowCredentials")
        if credential is None:
            if discoverable:
                credential = self.credentials[0] if self.credentials else None
            else:
                allowed = {unb64url(c["id"]) for c in options.get("allowCredentials", [])}
                credential = next((c for c in self.credentials if c.credential_id in allowed), None)
            if credential is None:
                raise LookupError("no allowed credential on this authenticator")
        if user_handle == "stored":
            user_handle = credential.user_handle if discoverable else None
        if sign_count is None:
            if not credential.synced:
                credential.sign_count += 1
            sign_count = credential.sign_count
        rp = rp_id or options.get("rpId") or credential.rp_id
        auth_data = hashlib.sha256(rp.encode()).digest() + bytes([self._flags()]) + struct.pack(">I", sign_count)
        client_data = self._client_data("webauthn.get", challenge or options["challenge"], origin or self.origin)
        signature = credential.private_key.sign(
            auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256())
        )
        return {
            "id": b64url(credential.credential_id),
            "rawId": b64url(credential.credential_id),
            "type": "public-key",
            "authenticatorAttachment": "platform",
            "response": {
                "clientDataJSON": b64url(client_data),
                "authenticatorData": b64url(auth_data),
                "signature": b64url(signature),
                "userHandle": b64url(user_handle) if user_handle is not None else None,
            },
        }
