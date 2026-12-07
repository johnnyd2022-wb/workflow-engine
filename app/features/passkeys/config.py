"""The relying party: which site passkeys belong to, and which origins may use them.

Read from the ini's ``[passkeys]`` section, overridden by ``PASSKEY_RP_ID`` / ``PASSKEY_ORIGINS`` for a
deployment that shares an ini but has its own hostname. **Never from the request's Host header**: behind
the Cloudflare tunnel the app sees an internal host, and a Host header is the caller's to forge.

Fail closed: a missing or invalid setting switches passkeys off for this process (logged loudly), so
the option disappears and authenticator-app codes carry on working.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.observability import get_logger

logger = get_logger(__name__)

DEFAULT_RP_NAME = "Biz-E"


class PasskeyConfigError(ValueError):
    pass


@dataclass(frozen=True)
class RelyingParty:
    rp_id: str
    rp_name: str
    origins: tuple[str, ...]


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def validate(rp_id: str, origins: list[str] | tuple[str, ...], rp_name: str = DEFAULT_RP_NAME) -> RelyingParty:
    """A checked relying party, or ``PasskeyConfigError`` saying what is wrong."""
    rp_id = (rp_id or "").strip().lower()
    if not rp_id:
        raise PasskeyConfigError("no RP ID")
    if _is_ip(rp_id) or "/" in rp_id or ":" in rp_id or rp_id.startswith(".") or rp_id.endswith("."):
        raise PasskeyConfigError("the RP ID must be a domain name")
    cleaned: list[str] = []
    for raw in origins:
        origin = (raw or "").strip().rstrip("/")
        if not origin:
            continue
        try:
            parts = urlsplit(origin)
            host = parts.hostname or ""
            _ = parts.port  # Reject invalid or out-of-range ports.
        except ValueError:
            raise PasskeyConfigError(f"{origin!r} is not an origin") from None
        if parts.path or parts.query or parts.fragment or not host or parts.username is not None:
            raise PasskeyConfigError(f"{origin!r} is not an origin")
        if parts.scheme != "https" and not (parts.scheme == "http" and host == "localhost"):
            raise PasskeyConfigError(f"{origin!r} must use https")
        if host != rp_id and not host.endswith("." + rp_id):
            raise PasskeyConfigError(f"{origin!r} is not on {rp_id}")
        cleaned.append(f"{parts.scheme}://{parts.netloc.lower()}")
    if not cleaned:
        raise PasskeyConfigError("no origins")
    return RelyingParty(
        rp_id=rp_id, rp_name=(rp_name or DEFAULT_RP_NAME).strip() or DEFAULT_RP_NAME, origins=tuple(cleaned)
    )


def setup_passkeys(app, config) -> None:
    """Set ``PASSKEYS_ENABLED`` and, when on, ``PASSKEY_RP_ID`` / ``PASSKEY_RP_NAME`` / ``PASSKEY_ORIGINS``."""
    rp_id = os.getenv("PASSKEY_RP_ID") or config.get("passkeys", "rp_id", "")
    origins_raw = os.getenv("PASSKEY_ORIGINS") or config.get("passkeys", "origins", "")
    rp_name = config.get("passkeys", "rp_name", DEFAULT_RP_NAME)
    app.config["PASSKEYS_ENABLED"] = False
    if not (rp_id or origins_raw):
        logger.warning("passkeys_disabled", reason="no [passkeys] rp_id/origins and no PASSKEY_RP_ID/PASSKEY_ORIGINS")
        return
    try:
        rp = validate(rp_id, (origins_raw or "").split(","), rp_name)
    except PasskeyConfigError as exc:
        logger.error("passkeys_disabled", reason=str(exc))
        return
    apply(app.config, rp)


def apply(app_config, rp: RelyingParty) -> None:
    app_config["PASSKEYS_ENABLED"] = True
    app_config["PASSKEY_RP_ID"] = rp.rp_id
    app_config["PASSKEY_RP_NAME"] = rp.rp_name
    app_config["PASSKEY_ORIGINS"] = rp.origins


def relying_party(app_config) -> RelyingParty | None:
    """The live relying party, or None when passkeys are off."""
    if not app_config.get("PASSKEYS_ENABLED"):
        return None
    return RelyingParty(
        rp_id=app_config["PASSKEY_RP_ID"],
        rp_name=app_config.get("PASSKEY_RP_NAME", DEFAULT_RP_NAME),
        origins=tuple(app_config["PASSKEY_ORIGINS"]),
    )
