"""Where be-cache is and whether to use it. Spec: .agents/specs/be-cache.md ("Flag and rollback").

``[cache]`` in ``app/config/<env>.ini``:

    enabled = true            the flag; prod ships false. BIZE_CACHE_ENABLED=0|1 overrides it.
    host = be-cache-test      the be-cache container on the app's Docker network (no published port)
    port = 6379
    db = 0
    ttl_seconds = 21600       backstop only: a committed write already changes the key

The password is never in an ini: ``BE_CACHE_PASSWORD`` (the deploy scripts pass it to the container),
else for local and test the KeePassXC entry ``workflow-engine/BE_CACHE_PASSWORD_<ENV>``. Enabled with no
host or password stays uncached in legacy deployments. An explicit transport requires both
endpoints when caching is enabled.

``BIZE_CACHE_URL`` (a full ``redis://`` URL) replaces host/port/db/password; tests and the baseline
script use it for a throwaway instance.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, urlencode, urlsplit

DEFAULT_PORT = 6379


@dataclass(frozen=True)
class CacheSettings:
    enabled: bool
    url: str | None  # None: no store; every read computes
    ttl_seconds: int = 21600
    connect_timeout: float = 0.1
    op_timeout: float = 0.1
    pool_max_connections: int = 8
    pool_wait_timeout: float = 0.05
    circuit_open_seconds: float = 10.0
    lock_ttl_ms: int = 5000
    lock_wait_ms: int = 150
    max_value_bytes: int = 256 * 1024
    signing_key: bytes = b""  # HMAC key for stored values, derived from the app's session secret

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.url) and bool(self.signing_key)


def _env_flag(name: str) -> bool | None:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return None
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _password(cfg) -> str:
    value = os.getenv("BE_CACHE_PASSWORD") or ""
    if not cfg.backend_transport.explicit:
        value = value.strip()
    if value or cfg.environment not in {"local", "test"}:
        return value
    entry_name = cfg.get(
        "cache", "keepass_password_entry", f"workflow-engine/BE_CACHE_PASSWORD_{cfg.environment.upper()}"
    )
    try:
        from scripts.local_secrets import get_keepass_entry

        entry = get_keepass_entry(entry_name=entry_name) or {}
    except Exception:
        entry = {}
    value = (entry.get("Password") or "").strip()
    return "" if value == "PROTECTED" else value


def _signing_key(cfg) -> bytes:
    """A key only this deployment holds, so be-cache can tell its own values from anything else stored
    under a key (review M5 of MR !779). Derived from the session secret: no new secret to manage."""
    import hashlib

    try:
        secret = cfg.session_secret_key
    except Exception:
        return b""
    if not secret:
        return b""
    return hashlib.sha256(b"be-cache/values/v1\0" + str(secret).encode()).digest()


def load(cfg=None) -> CacheSettings:
    if cfg is None:
        from app.utils.config_loader import config as cfg

    enabled = _env_flag("BIZE_CACHE_ENABLED")
    if enabled is None:
        enabled = cfg.getboolean("cache", "enabled", False)
    ttl = cfg.getint("cache", "ttl_seconds", 21600)
    if not enabled:
        return CacheSettings(enabled=False, url=None, ttl_seconds=ttl)
    transport = cfg.backend_transport
    url = (os.getenv("BIZE_CACHE_URL") or "").strip() or None
    if url:
        endpoint = urlsplit(url)
        if endpoint.scheme not in ({"unix"} if transport.mode == "unix" else {"redis", "rediss"}):
            raise ValueError("BIZE_CACHE_URL conflicts with BE_BACKEND_TRANSPORT")
        if (endpoint.scheme == "unix" and not endpoint.path.startswith("/")) or (
            endpoint.scheme != "unix" and not endpoint.hostname
        ):
            raise ValueError("BIZE_CACHE_URL must identify the selected endpoint")
        if transport.explicit and not (endpoint.password or parse_qs(endpoint.query).get("password")):
            raise ValueError("BIZE_CACHE_URL must supply credentials for the selected endpoint")
        return CacheSettings(enabled=True, url=url, ttl_seconds=ttl, signing_key=_signing_key(cfg))

    host = os.getenv("BE_CACHE_HOST", cfg.get("cache", "host", "") or "").strip()
    password = _password(cfg) if transport.explicit or host else ""
    db = cfg.getint("cache", "db", 0)
    if transport.mode == "unix" and password:
        path = quote(transport.cache_path, safe="/")
        options = urlencode({"db": db, "password": password})
        url = f"unix://{path}?{options}"
    elif host and password:
        port = int(os.getenv("BE_CACHE_PORT", cfg.getint("cache", "port", DEFAULT_PORT)))
        url = f"redis://:{quote(password, safe='')}@{host}:{port}/{db}"
    if transport.explicit and not url:
        raise ValueError("Enabled be-cache requires an endpoint and BE_CACHE_PASSWORD")
    return CacheSettings(enabled=True, url=url, ttl_seconds=ttl, signing_key=_signing_key(cfg) if url else b"")


def describe(settings: CacheSettings) -> dict:
    """Log the endpoint without URL userinfo or query parameters."""
    endpoint = None
    if settings.url:
        url = urlsplit(settings.url)
        endpoint = url.path if url.scheme == "unix" else f"{url.hostname}:{url.port or DEFAULT_PORT}"
    return {"enabled": settings.enabled, "store": endpoint, "active": settings.active}
