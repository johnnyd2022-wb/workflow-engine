"""Shared pytest fixtures.

Before this file, every test that needed a DB session or an isolated org/user pair
redefined its own local `db` fixture and hand-rolled the setup/teardown (see
.agents/conventions.md §6). This is the single source going forward; owned by the
test-fixtures skill. Existing per-file `db` fixtures still work (a local fixture shadows
this one), so nothing already passing needed to change.

This file also owns the live-server gate (see the `live_server` marker below), which is
owned by the suite-warden skill.
"""

import base64
import os
import secrets
import socket
import sys
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from app.core.db import db_session
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import User
from tests import midnight
from tests.factories import OrganisationFactory, UserFactory
from tests.lock_order import refuse_out_of_order
from tests.org_purge import created_org_ids, purge_orgs, track_created_orgs

# Record every Organisation this run inserts, so the session-end backstop below can remove
# the ones a test's own teardown left behind (see tests/org_purge.py).
track_created_orgs()

# In-process tests need no deployment secret or KeePassXC database. All app
# instances in this pytest process share one private, ephemeral signing key.
os.environ.setdefault("FLASK_SECRET_KEY", secrets.token_urlsafe(48))
# Likewise the keys that seal Xero tokens and 2FA backup codes: throwaway keys for this run, never
# the KeePassXC ones that guard the real rows in the shared test database.
os.environ.setdefault("XERO_TOKEN_ENCRYPTION_KEY", secrets.token_urlsafe(48))
os.environ.setdefault("BACKUP_CODE_ENCRYPTION_KEY", base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())
# OAuth-enabled app startup needs configuration even when provider verification
# is mocked. Isolated tests must not depend on a customer's live Google client.
os.environ.setdefault("GOOGLE_CLIENT_ID", "pytest.apps.googleusercontent.com")
os.environ.setdefault("GOOGLE_CLIENT_SECRET", "pytest-only-secret")
# be-cache (docs/be-cache.md) stays off for the suite unless a test turns it on against a Valkey it
# owns (tests/test_be_cache.py): a developer's running be-cache-local, or a KeePassXC lookup for its
# password, must not change what an unrelated test sees or how long it takes.
os.environ.setdefault("BIZE_CACHE_ENABLED", "0")
# Real time is off unless a test turns it on (tests/test_realtime.py, tests/e2e/test_pulse_realtime.py):
# local.ini enables it, and a developer's KeePassXC secret must not change CSP headers under test.
os.environ.setdefault("PULSE_ENABLED", "0")

# --------------------------------------------------------------------------------------
# live-server gate (owned by suite-warden)
#
# Some suites drive a real dev server over HTTPS with `requests` instead of exercising
# the app in-process. Without a server they fail with ConnectionRefusedError — a red
# suite that says nothing about the code. That trained everyone to read "30 failed" as
# noise, which is exactly how a real regression gets waved through.
#
# Mark those suites with `pytest.mark.live_server`; they run when a server is listening
# and skip with a stated reason when it isn't. Green then means green.
# --------------------------------------------------------------------------------------

LIVE_SERVER_HOST = "localhost"
LIVE_SERVER_FALLBACK_PORT = 8005


def _live_server_port() -> int:
    """Port the dev server binds, from the active config (falls back to local's 8005)."""
    try:
        from app.utils.config_loader import config

        return int(config.port)
    except Exception:
        return LIVE_SERVER_FALLBACK_PORT


def _live_server_available(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip `live_server` tests when no dev server is listening.

    Probed once per session, not per test: 30 probes of a refused port is 30 timeouts.
    """
    if not any(item.get_closest_marker("live_server") for item in items):
        return

    port = _live_server_port()
    available = _live_server_available(LIVE_SERVER_HOST, port)
    if available:
        return

    skip = pytest.mark.skip(
        reason=(
            f"no dev app server listening on https://{LIVE_SERVER_HOST}:{port} — "
            "start it (uv run workflow start) to run live-server suites"
        )
    )
    for item in items:
        if item.get_closest_marker("live_server"):
            item.add_marker(skip)


_xdist_template: list[str] = []


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    """pytest-xdist controller, before each worker starts: give it its own test database."""
    from tests.xdist_db import clone_for, ensure_template

    if not _xdist_template:
        _xdist_template.append(ensure_template())
    clone_for(node.gateway.id, _xdist_template[0])


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Before the test's fixtures, which may read ``TODAY`` too."""
    midnight.roll()


@pytest.fixture(autouse=True)
def _no_hidden_tenant_refusals(request, monkeypatch):
    """Fail a test in which a request read a tenant's table with no organisation, even if the code hid the error."""
    from app.core.db import tenant_filter

    seen, error = [], tenant_filter.logger.error

    def record(event, **fields):
        if event == "tenant_filter.refused":
            seen.append(fields)
        return error(event, **fields)

    monkeypatch.setattr(tenant_filter.logger, "error", record, raising=False)
    yield
    if not request.node.get_closest_marker("tenant_refusals_expected"):
        assert not seen, f"read with no organisation set: {seen}"


@pytest.fixture(autouse=True)
def _batches_locked_in_one_go(monkeypatch):
    """Fail a test in which something waits for a batch while it holds another: two of those can deadlock."""
    refuse_out_of_order(monkeypatch)


@pytest.fixture(scope="session", autouse=True)
def _purge_orgs_created_by_this_run():
    """Backstop for finding 4ff460ee: leave no organisation of this run in the shared test DB.

    Most test files hand-roll their own teardown and many did not finish the job, so the DB
    collected thousands of "Test Org N-…" rows. Session scope, not per test: a module- or
    class-scoped org is still in use by later tests. A failed purge raises here (an ERROR at
    session teardown) rather than being swallowed.
    """
    yield
    session = db_session()
    try:
        purge_orgs(session, created_org_ids())
    finally:
        session.close()
        db_session.remove()


@pytest.fixture(scope="session", autouse=True)
def _purge_admin_access_events_of_this_run():
    """Leave no staff sign-in of a test in the shared test DB, where the real test admin site's log is.

    Those rows belong to no organisation, so the purge above can't see them. Test clients and in-process
    test servers come from 127.0.0.1; the deployed site sees the tunnel's address.
    """
    started = datetime.now(UTC)
    yield
    if "app.admin_site.access_log" not in sys.modules:
        return
    session = db_session()
    try:
        if session.execute(text("SELECT to_regclass('admin_access_events')")).scalar():
            session.execute(
                text("DELETE FROM admin_access_events WHERE at >= :started AND (ip = '127.0.0.1' OR ip IS NULL)"),
                {"started": started},
            )
            session.commit()
    finally:
        session.close()
        db_session.remove()


@pytest.fixture
def db():
    """Per-test DB session, closed and removed after the test regardless of outcome."""
    session = db_session()
    try:
        yield session
    finally:
        session.close()
        db_session.remove()


@pytest.fixture
def two_org_two_user(db):
    """The seeded two-org/two-user world that tenant-isolation tests need: a hostile
    neighbor org must exist to prove a query can't see across it. security-audit's
    isolation checks and e2e-playwright's cross-tenant probe both assume this shape —
    use this fixture rather than reseeding it per test file.
    """
    org_a = OrganisationFactory()
    org_b = OrganisationFactory()
    user_a = UserFactory(org_id=org_a.id)
    user_b = UserFactory(org_id=org_b.id)
    db.commit()

    yield {"org_a": org_a, "org_b": org_b, "user_a": user_a, "user_b": user_b}

    db.query(User).filter(User.org_id.in_([org_a.id, org_b.id])).delete(synchronize_session=False)
    db.query(Organisation).filter(Organisation.id.in_([org_a.id, org_b.id])).delete(synchronize_session=False)
    db.commit()
