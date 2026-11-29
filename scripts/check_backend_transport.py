"""Exercise authentication and existing pools while a disposable Compose stack is restarted.

Run the pool probe as the non-root app user, then send commands over stdin.
"""

import json
import select
import sys
import time

import psycopg2
import redis
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.core.cache.settings import load
from app.core.cache.store import Store, StoreUnavailableError
from app.core.db import engine
from app.utils.backend_transport import postgres_options
from app.utils.config_loader import config
from scripts.backend_transport_probe import verify

MISSING_SOCKET_DIR = "/run/be-transport-no-such-directory"


def check_rejected_connections(store):
    _, kwargs = engine.dialect.create_connect_args(engine.url)
    kwargs.update(postgres_options(config), connect_timeout=2)
    for password in (None, "intentional-wrong-password"):
        try:
            psycopg2.connect(**(kwargs | {"password": password, "passfile": MISSING_SOCKET_DIR + "/pgpass"})).close()
        except psycopg2.OperationalError as exc:
            if "password" not in str(exc):
                raise
        else:
            raise AssertionError("Postgres accepted wrong or absent credentials")
        options = store._pool.connection_kwargs | {"password": password}
        invalid = store._pool.connection_class(**options)
        try:
            invalid.connect()
            invalid.send_command("GET", "backend-transport-check")
            invalid.read_response()
        except redis.exceptions.AuthenticationError:
            pass
        else:
            raise AssertionError("Valkey accepted wrong or absent credentials")
        finally:
            invalid.disconnect()


def check_missing_sockets(store):
    _, kwargs = engine.dialect.create_connect_args(engine.url)
    try:
        psycopg2.connect(**(kwargs | {"host": MISSING_SOCKET_DIR, "sslmode": "disable"})).close()
    except psycopg2.OperationalError as exc:
        if "No such file or directory" not in str(exc):
            raise
    else:
        raise AssertionError("Unexpected PostgreSQL connection with missing socket")

    from dataclasses import replace

    missing = Store(replace(store.settings, url=f"unix://{MISSING_SOCKET_DIR}/valkey.sock"))
    try:
        missing.ping()
    except StoreUnavailableError:
        assert not missing.available()
    else:
        raise AssertionError("Unexpected Valkey connection with missing socket")
    finally:
        missing.close()


def postgres_identity():
    with engine.connect() as connection:
        return connection.execute(text("SELECT pg_postmaster_start_time()")).scalar_one()


def main():
    store = Store(load())
    print("CHECK ready " + json.dumps(verify(store)), flush=True)
    check_rejected_connections(store)
    print("CHECK authentication", flush=True)
    if config.backend_transport.mode == "unix":
        check_missing_sockets(store)
        print("CHECK missing-sockets", flush=True)
    original = postgres_identity()
    while select.select([sys.stdin], [], [], 120)[0]:
        command = sys.stdin.readline().strip()
        if command == "stop":
            break
        if command == "db-down":
            try:
                postgres_identity()
            except OperationalError:
                pass
            else:
                raise AssertionError("Postgres remained reachable")
        elif command == "db-up":
            assert postgres_identity() != original
        elif command == "cache-down":
            try:
                store.ping()
            except StoreUnavailableError:
                assert not store.available()
            else:
                raise AssertionError("be-cache remained reachable")
        elif command == "cache-up":
            deadline = time.monotonic() + store.settings.circuit_open_seconds + 3
            while not store.available() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert store.ping()
        elif command == "verify":
            verify(store)
        else:
            raise AssertionError(f"Unexpected command {command}")
        print(f"CHECK {command}", flush=True)
    store.close()


if __name__ == "__main__":
    main()
