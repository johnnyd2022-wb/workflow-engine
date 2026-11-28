"""Short-lived tickets that let a browser open a Pulse stream.

``v1.<base64url(claims)>.<base64url(HMAC-SHA256(secret, "v1." + base64url(claims)))>``.
Pulse verifies it in ``services/pulse/internal/auth/ticket.go``; keep the two in step.
A ticket lives 60 seconds and Pulse accepts it once.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from uuid import UUID

LIFETIME_SECONDS = 60
MAX_TOPICS = 32
MIN_SECRET_BYTES = 32
_PREFIX = "v1."


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def mint_ticket(
    secret: bytes, *, user_id: UUID, org_id: UUID, topics: list[str], now: float | None = None
) -> tuple[str, dict]:
    """Sign a ticket granting ``topics``. Returns the ticket and its claims."""
    if len(secret) < MIN_SECRET_BYTES:
        raise ValueError("ticket secret too short")
    if not topics or len(topics) > MAX_TOPICS:
        raise ValueError("a ticket grants 1 to 32 topics")
    issued = int(now if now is not None else time.time())
    claims = {
        "v": 1,
        "aud": "pulse",
        "jti": secrets.token_hex(16),
        "sub": str(user_id),
        "org": str(org_id),
        "topics": list(topics),
        "iat": issued,
        "exp": issued + LIFETIME_SECONDS,
    }
    payload = _PREFIX + _b64(json.dumps(claims, separators=(",", ":")).encode())
    signature = hmac.new(secret, payload.encode(), hashlib.sha256).digest()
    return f"{payload}.{_b64(signature)}", claims


def read_ticket(secret: bytes, ticket: str) -> dict:
    """Check a ticket's signature and return its claims. Pulse does the real verification;
    this exists so the Flask tests can prove what the endpoint signed."""
    payload, _, signature = ticket.rpartition(".")
    expected = hmac.new(secret, payload.encode(), hashlib.sha256).digest()
    if not payload.startswith(_PREFIX) or not hmac.compare_digest(_unb64(signature), expected):
        raise ValueError("bad signature")
    return json.loads(_unb64(payload[len(_PREFIX) :]))
