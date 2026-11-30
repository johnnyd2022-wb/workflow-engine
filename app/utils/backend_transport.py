"""Resolve the deployment transport once per Config instance."""

import os
from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class BackendTransport:
    mode: str
    postgres_directory: str | None = None
    cache_path: str | None = None
    explicit: bool = False

    @classmethod
    def from_environment(cls):
        mode = os.getenv("BE_BACKEND_TRANSPORT")
        if mode is None:
            return cls("tcp")
        if mode == "tcp":
            return cls(mode, explicit=True)
        if mode != "unix":
            raise ValueError("BE_BACKEND_TRANSPORT must be tcp or unix")
        directory = _socket_path("BE_POSTGRES_SOCKET_DIR", "/run/be-postgres").rstrip("/")
        if len(os.fsencode(directory + "/.s.PGSQL.65535")) >= 108:
            raise ValueError("BE_POSTGRES_SOCKET_DIR is too long for a PostgreSQL socket")
        return cls(
            mode,
            directory,
            _socket_path("BE_CACHE_SOCKET_PATH", "/run/be-cache/valkey.sock"),
            explicit=True,
        )

    def postgres_host(self, host: str) -> str:
        if self.postgres_directory is not None:
            return self.postgres_directory
        if not host.strip() or "/" in host or "," in host:
            raise ValueError("TCP PostgreSQL requires a single hostname or IP")
        return host


def _socket_path(name: str, default: str) -> str:
    path = os.getenv(name, default)
    parts = PurePosixPath(path).parts
    if (
        not path.startswith("/")
        or len(parts) < 2
        or ".." in parts
        or "," in path
        or len(os.fsencode(path)) >= 108
        or any(ord(char) < 32 for char in path)
    ):
        raise ValueError(f"{name} must be an absolute socket path")
    return path


def postgres_options(cfg):
    """Preserve TCP TLS policy. Unix-domain PostgreSQL connections cannot negotiate TLS."""
    mode = cfg.get("database", "sslmode", fallback="prefer")
    if cfg.backend_transport.mode == "unix":
        if mode not in ("disable", "allow", "prefer"):
            raise ValueError("Unix PostgreSQL is incompatible with the configured TLS requirement")
        # An inherited libpq PGHOSTADDR or service definition must not override
        # the selected local socket with an IP address.
        return {"sslmode": "disable", "hostaddr": ""}
    if not mode:
        return {}
    options = {"sslmode": mode}
    if mode != "disable":
        for key, setting in (("sslcert", "ssl_cert"), ("sslkey", "ssl_key"), ("sslrootcert", "ssl_root_cert")):
            value = cfg.get("database", setting, fallback=None)
            if value:
                options[key] = value
    return options


def postgres_url(cfg):
    from sqlalchemy.engine import URL

    host = cfg.backend_transport.postgres_host(cfg.db_host)
    return URL.create(
        "postgresql",
        username=cfg.db_user,
        password=cfg.db_password,
        host=host if cfg.backend_transport.mode == "tcp" else None,
        port=cfg.db_port,
        database=cfg.db_name,
        query={"host": host} if cfg.backend_transport.mode == "unix" else {},
    )
