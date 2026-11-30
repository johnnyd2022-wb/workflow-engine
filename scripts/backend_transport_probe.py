"""Probe the selected endpoints using the application pools."""

import json

from sqlalchemy import text

from app.core.cache.settings import load
from app.core.cache.store import Store
from app.core.db import engine
from app.utils.config_loader import config


def verify(store):
    from redis.connection import UnixDomainSocketConnection

    mode = config.backend_transport.mode
    with engine.connect() as connection:
        row = (
            connection.execute(
                text(
                    "SELECT inet_client_addr() IS NULL AS unix, current_user AS role, "
                    "current_database() AS database, version(), "
                    "(SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()) AS tls"
                )
            )
            .mappings()
            .one()
        )
    if row["unix"] != (mode == "unix"):
        raise RuntimeError("PostgreSQL transport verification failed")
    cache = {"active": store is not None}
    if store is not None:
        cache_unix = issubclass(store._pool.connection_class, UnixDomainSocketConnection)
        if cache_unix != (mode == "unix") or not store.ping():
            raise RuntimeError("be-cache transport verification failed")
        cache |= {
            "connection_class": store._pool.connection_class.__name__,
            "version": store._client.info("server")["valkey_version"],
        }
    return {"mode": mode, "postgres": dict(row), "valkey": cache}


if __name__ == "__main__":
    settings = load()
    store = Store(settings) if settings.active else None
    try:
        print(json.dumps(verify(store)))
    finally:
        if store is not None:
            store.close()
