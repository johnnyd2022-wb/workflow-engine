"""Whether real time is on here, where Pulse is, and the ticket secret.

Read on each request, so the kill switch and the e2e tests can change it without a restart:

- ``PULSE_ENABLED`` (env) or ``[realtime] enabled`` (ini): the per-environment kill switch.
  Off means the ticket endpoint answers {"enabled": false} and every page stays on its poll.
- ``PULSE_PUBLIC_URL`` (env) or ``[realtime] public_url`` (ini): the browser-facing origin,
  e.g. ``https://rt.biz-e.app``.
- ``PULSE_TICKET_SECRET`` (env), or locally the KeePassXC entry ``[realtime] keepass_secret_entry``
  (default ``workflow-engine/pulse/ticket_secret``). Never in an ini file.

All three must be present for real time to be on. The URL is parsed once here: one with
userinfo, a bad host or port, a query or a fragment turns real time off with a logged warning,
so nothing later (the CSP hook runs on every response) has to parse it again or can fail on it.
"""

from __future__ import annotations

import functools
import ipaddress
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.observability import get_logger
from app.utils.config_loader import config

logger = get_logger(__name__)

DEFAULT_KEEPASS_ENTRY = "workflow-engine/pulse/ticket_secret"
MIN_SECRET_BYTES = 32
_TRUE = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class RealtimeSettings:
    enabled: bool
    public_url: str | None
    secret: bytes | None
    pulse_origin: str | None = None  # parsed once in realtime_settings()

    @property
    def origin(self) -> str | None:
        """``scheme://host[:port]`` of Pulse, for CSP ``connect-src``."""
        return self.pulse_origin if self.enabled else None


@functools.cache
def _keepass_secret(entry_name: str) -> str:
    """Looked up once per process; an empty string when KeePassXC has no such entry."""
    try:
        from scripts.local_secrets import get_keepass_entry

        entry = get_keepass_entry(entry_name=entry_name)
        value = (entry or {}).get("Password", "").strip()
        return "" if value == "PROTECTED" else value
    except Exception:
        logger.info("keepass_pulse_secret_unavailable")
        return ""


_HOST_RE = re.compile(
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def _parse_origin(url: str) -> str | None:
    """Pulse's ``scheme://host[:port]``, or None when ``url`` is not a plain http(s) URL."""
    try:
        parts = urlsplit(url)
        port = parts.port  # raises on a port that isn't a number in range
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in {"https", "http"} or parts.query or parts.fragment or not host:
        return None
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return None
    if ":" in host:  # IPv6
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None
        host = f"[{host}]"
    elif not _HOST_RE.match(host):
        return None
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def realtime_settings() -> RealtimeSettings:
    raw_enabled = os.getenv("PULSE_ENABLED")
    if raw_enabled is not None and raw_enabled.strip():
        switched_on = raw_enabled.strip().lower() in _TRUE
    else:
        switched_on = config.getboolean("realtime", "enabled", False)
    if not switched_on:
        return RealtimeSettings(False, None, None)

    url = (os.getenv("PULSE_PUBLIC_URL") or config.get("realtime", "public_url", "") or "").strip().rstrip("/")
    secret = os.getenv("PULSE_TICKET_SECRET") or ""
    if not secret and config.environment == "local":
        secret = _keepass_secret(config.get("realtime", "keepass_secret_entry", DEFAULT_KEEPASS_ENTRY))
    secret_bytes = secret.encode()
    origin = _parse_origin(url) if url else None
    if url and origin is None:
        logger.warning("realtime_public_url_invalid")  # the URL itself is not logged: it may hold credentials
    if origin is None or len(secret_bytes) < MIN_SECRET_BYTES:
        return RealtimeSettings(False, None, None)
    return RealtimeSettings(True, url, secret_bytes, origin)
