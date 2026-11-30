"""Where be-cache is and whether to use it. Spec: .agents/specs/be-cache.md ("Flag and rollback").

``[cache]`` in ``app/config/<env>.ini``:

    enabled = true            the flag; prod ships false. BIZE_CACHE_ENABLED=0|1 overrides it.
    host = be-cache-test      the be-cache container on the app's Docker network (no published port)
    port = 6379
    db = 0
    ttl_seconds = 21600       backstop only: a committed write already changes the key

The password is never in an ini: ``BE_CACHE_PASSWORD`` (the deploy scripts pass it to the container),
else for local and test the KeePassXC entry ``workflow-engine/BE_CACHE_PASSWORD_<ENV>``. Enabled with no
host or no password means "uncached": the cache never connects without the password be-cache requires.

``BIZE_CACHE_URL`` (a full ``redis://`` URL) replaces host/port/db/password; tests and the baseline
script use it for a throwaway instance.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import quote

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
    value = (os.getenv("BE_CACHE_PASSWORD") or "").strip()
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
    url = (os.getenv("BIZE_CACHE_URL") or "").strip() or None
    if url is None:
        host = (cfg.get("cache", "host", "") or "").strip()
        if host:
            password = _password(cfg)
            if password:
                port = cfg.getint("cache", "port", DEFAULT_PORT)
                db = cfg.getint("cache", "db", 0)
                url = f"redis://:{quote(password, safe='')}@{host}:{port}/{db}"
    return CacheSettings(enabled=True, url=url, ttl_seconds=ttl, signing_key=_signing_key(cfg) if url else b"")


def describe(settings: CacheSettings) -> dict:
    """Loggable facts about the settings: never the URL (it carries the password)."""
    host = None
    if settings.url:
        host = settings.url.rsplit("@", 1)[-1].split("/", 1)[0]
    return {"enabled": settings.enabled, "store": host, "active": settings.active}
