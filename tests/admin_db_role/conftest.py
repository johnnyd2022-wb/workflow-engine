"""Run the admin site's requests as its restricted database role (WB ADMIN-DB-ROLE).

The role belongs to the whole Postgres server, so these tests create it only on a server of their
own: CI's, or one named by ``BIZE_PRIVATE_DB_HOST``. On the shared test server they skip.

    docker run -d --name role-pg -e POSTGRES_USER=workflow_rw -e POSTGRES_PASSWORD \\
        -e POSTGRES_DB=workflow-engine-test_role -p 127.0.0.1:55432:5432 postgres:16
    export PYTEST_XDIST_WORKER=role BIZE_PRIVATE_DB_HOST=127.0.0.1 BIZE_PRIVATE_DB_PORT=55432
    env -u ENVIRONMENT uv run alembic upgrade head
    env -u ENVIRONMENT uv run pytest tests/admin_db_role
"""

import fcntl
import hashlib
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

import psycopg2.errors
import pytest
from flask import current_app, has_request_context
from sqlalchemy import event

from app.admin_site.db_role import ROLE, apply_role
from app.core.db import engine
from app.utils.config_loader import config

ADMIN_APP = "app.admin_site.app_factory"


@pytest.fixture(scope="session")
def role_password():
    if not (os.getenv("GITLAB_CI") or os.getenv("BIZE_PRIVATE_DB_HOST")):
        pytest.skip("creates a server-wide role, so it needs its own Postgres (see tests/admin_db_role/conftest.py)")
    # The same in every parallel worker: each has a database of its own, but the server has one role.
    password = hashlib.sha256(f"admin-role:{config.db_password}".encode()).hexdigest()
    with one_worker_at_a_time():
        conn = engine.raw_connection()
        try:
            apply_role(conn.driver_connection, password)
        finally:
            conn.close()
    return password


@contextmanager
def one_worker_at_a_time():
    """Two parallel workers changing the server's one role at once would fail, or see each other's change."""
    with (Path(tempfile.gettempdir()) / "bize-admin-db-role-tests.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@pytest.fixture
def admin_requests_use_the_role(role_password):
    """Every statement an admin-site request sends runs as the role; the test's own run as the owner.

    Set before each statement, not once per transaction: a test and the request it makes share one
    session, so a transaction can begin on one side and carry on on the other. A refusal the site
    catches and logs (the audit write, the stream cut) still fails the test.
    """
    refused, statements = [], []

    def in_admin_request():
        return has_request_context() and current_app.name == ADMIN_APP

    def switch(conn, cursor, statement, parameters, context, executemany):
        wanted = in_admin_request()
        if wanted or conn.info.get("admin_role"):
            with cursor.connection.cursor() as own:
                own.execute(f"SET ROLE {ROLE}" if wanted else "RESET ROLE")
            conn.info["admin_role"] = wanted
        if wanted:
            statements.append(statement)

    def give_back(dbapi_connection, record):
        # A pooled connection must not carry the role to whoever borrows it next.
        if record.info.pop("admin_role", False):
            with dbapi_connection.cursor() as own:
                own.execute("RESET ROLE")
            dbapi_connection.commit()

    def note(context):
        if isinstance(context.original_exception, psycopg2.errors.InsufficientPrivilege):
            refused.append(f"{context.original_exception}".splitlines()[0])

    event.listen(engine, "before_cursor_execute", switch)
    event.listen(engine, "checkin", give_back)
    event.listen(engine, "handle_error", note)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", switch)
        event.remove(engine, "checkin", give_back)
        event.remove(engine, "handle_error", note)
    assert not refused, f"the admin site was refused: {sorted(set(refused))} (add it to app/admin_site/db_role.py)"
