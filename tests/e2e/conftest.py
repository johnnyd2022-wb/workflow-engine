"""E2E fixtures: a real browser against a real app over real TLS.

Owned by the e2e-playwright skill; spec at .agents/specs/playwright-e2e.md.

Design decisions worth not re-deriving (spec D1-D5):

- **ENVIRONMENT stays unset for local runs** (-> local.ini, test DB on :8401).
  `ENVIRONMENT=test` points at `host.docker.internal`, which only resolves inside Docker,
  so local runs skip rather than hang. CI sets `E2E_ALLOW_TEST_INPROCESS=1` after mapping
  test.ini to its PostgreSQL service, allowing the same in-process TLS server there.
- **The app under test is `app.app:app`, NOT a bare `create_app()`.** `app/app.py:24`
  calls `create_app()` and then registers `/`, `/dashboard`, `/landing-diagram`,
  `/healthcheck` and `/initialize` on that instance. `create_app()` alone returns a
  blueprint-only app with no landing page, so the login modal the browser needs simply
  isn't there and every navigation 404s.
- **Real TLS, not HTTP.** `SESSION_COOKIE_SECURE` defaults True and HSTS is only set on
  secure requests (app_factory.py:51,337), so an HTTP boot would break auth and make the
  cookie/HSTS security assertions untestable. We serve the same self-signed cert app.py
  uses and tell the browser to ignore it. This is the production shape.
- **Absent dependency is a skip with a reason, never a failure** (D4, suite-warden's rule
  — same shape as the `live_server` gate in tests/conftest.py).
- Rate limits are NOT relaxed here. `USE_RELAXED_AUTH_RATE_LIMITS` is only on when
  CI/GITLAB_CI/ENVIRONMENT=test (auth_routes.py:72), none of which apply locally. That is
  deliberate: the limiter keys on `ip:email` (auth_routes.py:get_rate_limit_key), so
  tests using distinct factory-sequenced emails get their own bucket and never collide.
  Tests that exhaust a bucket on purpose are testing the limiter, which is a real
  security control worth exercising rather than switching off.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import hashlib
import os
import re
import socket
import ssl
import threading
import time
import uuid
from pathlib import Path

import pytest
from playwright.sync_api import expect

REPO_ROOT = Path(__file__).resolve().parents[2]
CERT_FILE = REPO_ROOT / "app" / "tls" / "app_cert.pem"
KEY_FILE = REPO_ROOT / "app" / "tls" / "app_cert.key"

BIND_HOST = "127.0.0.1"
BOOT_TIMEOUT = 20.0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((BIND_HOST, 0))
        return int(sock.getsockname()[1])


def _tcp_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


_CHROMIUM_PROBE = (
    "import sys;"
    "from pathlib import Path;"
    "from playwright.sync_api import sync_playwright;"
    "p=sync_playwright().start();"
    "exe=p.chromium.executable_path;"
    "p.stop();"
    "sys.exit(0 if exe and Path(exe).exists() else 3)"
)


def _chromium_available() -> tuple[bool, str]:
    """True only when the chromium binary actually exists on disk.

    Resolving the real executable path is the only reliable check: a filesystem glob has
    to guess the cache layout, and playwright ships the browser under different directory
    names across versions (`chromium-<rev>` vs `chromium_headless_shell-<rev>`) — CI
    installed the headless shell, which a `chromium-*` glob missed, so the guard passed and
    the launch then failed with 35 errors.

    The resolution runs in a **clean subprocess**, not in-process: pytest-playwright has an
    asyncio loop live by the time any hook or fixture runs, and `sync_playwright()` in that
    loop raises "Sync API inside the asyncio loop". A fresh interpreter has no loop, so the
    probe is reliable there. Cost is one ~1s subprocess, once per session.
    """
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False, "playwright is not installed — run `uv sync --extra dev`"

    import subprocess
    import sys

    try:
        result = subprocess.run([sys.executable, "-c", _CHROMIUM_PROBE], capture_output=True, timeout=30)
    except Exception as exc:
        return False, f"could not probe chromium ({exc}) — run `uv run playwright install chromium`"

    if result.returncode == 0:
        return True, ""
    return False, "chromium is not installed — run `uv run playwright install chromium`"


def _e2e_skip_reason() -> str | None:
    """The one place that decides whether E2E can run. None means go."""
    external_url = os.environ.get("E2E_BASE_URL")

    if (
        not external_url
        and os.getenv("ENVIRONMENT", "").lower() == "test"
        and os.getenv("E2E_ALLOW_TEST_INPROCESS") != "1"
    ):
        return (
            "ENVIRONMENT=test targets host.docker.internal and hangs from a host shell; "
            "run E2E with ENVIRONMENT unset so it resolves to local (spec D1), or set "
            "E2E_BASE_URL to point at an already-running deployment instead of booting one"
        )

    ok, reason = _chromium_available()
    if not ok:
        return reason

    if not external_url and not (CERT_FILE.exists() and KEY_FILE.exists()):
        return f"TLS cert/key missing at {CERT_FILE.parent} — E2E serves the app over HTTPS"

    from app.utils.config_loader import config

    db_host = config.db_host  # honours the sweep's private-server override (config_loader)
    db_port = config.db_port
    if not _tcp_open(db_host, db_port):
        return (
            f"test database is not listening on {db_host}:{db_port} — "
            "start it with `docker-compose -f docker-compose.test.yml up -d`"
        )
    return None


def pytest_collection_modifyitems(config, items) -> None:
    """Skip every E2E test with a stated reason when a dependency is absent (D4).

    This runs at COLLECTION time — before any fixture, and crucially before
    pytest-playwright's `browser` fixture tries to launch chromium. An `e2e_preconditions`
    fixture is too late: pytest-playwright would already have attempted the launch and
    failed hard (that is exactly what broke CI). Deciding here, once, guarantees a missing
    browser is a clean skip and never a failure — the same mechanism the live_server gate
    in tests/conftest.py uses.
    """
    e2e_items = [it for it in items if it.get_closest_marker("e2e")]
    if not e2e_items:
        return
    reason = _e2e_skip_reason()
    if reason is None:
        return
    marker = pytest.mark.skip(reason=reason)
    for item in e2e_items:
        item.add_marker(marker)


@pytest.fixture(scope="session")
def e2e_preconditions() -> None:
    """Belt-and-suspenders: the collection hook above is the real gate, but a test run
    that bypasses collection filtering (e.g. `-p no:cacheprovider` quirks) still stops
    here rather than launching against a missing dependency."""
    reason = _e2e_skip_reason()
    if reason is not None:
        pytest.skip(reason)


def server_tls() -> ssl.SSLContext:
    """TLS for a server a browser test starts: the one certificate Chromium is told to trust.

    The werkzeug dev server closes TLS 1.3 connections with session tickets still unread, which
    Chromium sees as a reset; it retries, then fails a random stylesheet with
    net::ERR_TOO_MANY_RETRIES and the page reports unclean. TLS 1.2 has no such tickets.
    Production runs gunicorn behind its own TLS, so this only concerns test servers.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(CERT_FILE), str(KEY_FILE))
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context


@pytest.fixture(scope="session")
def app_url(e2e_preconditions) -> str:
    """Boot the real app on an ephemeral port over TLS, once per session.

    If E2E_BASE_URL is set, point Playwright at that URL instead of booting anything —
    this is how a CD post-deploy smoke test proves the actually-deployed, registry-pulled
    container works (see the deploy-runner skill), rather than exercising a fresh
    in-process app that never touched the built image at all.
    """
    external_url = os.environ.get("E2E_BASE_URL")
    if external_url:
        yield external_url.rstrip("/")
        return

    from werkzeug.serving import make_server

    # The composed app, not app_factory.create_app() — see the module docstring.
    from app.app import app

    port = _free_port()
    server = make_server(BIND_HOST, port, app, threaded=True, ssl_context=server_tls())
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="e2e-app-server")
    thread.start()

    url = f"https://{BIND_HOST}:{port}"
    deadline = time.monotonic() + BOOT_TIMEOUT
    while time.monotonic() < deadline:
        if _tcp_open(BIND_HOST, port):
            break
        time.sleep(0.05)
    else:  # pragma: no cover - defensive
        server.shutdown()
        pytest.fail(f"E2E app server did not come up on {url} within {BOOT_TIMEOUT}s")

    try:
        yield url
    finally:
        server.shutdown()
        thread.join(timeout=5)


def trust_test_certificate() -> str:
    """The Chromium flag that accepts the test server's own certificate.

    ``ignore_https_errors`` isn't enough. Under it, every new connection still reports a certificate
    error and the request starts again on another one. A busy page can run out of restarts (32), and
    then one stylesheet or API call fails with ERR_TOO_MANY_RETRIES without reaching the server.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    key = x509.load_pem_x509_certificate(CERT_FILE.read_bytes()).public_key()
    digest = hashlib.sha256(key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).digest()
    return f"--ignore-certificate-errors-spki-list={base64.b64encode(digest).decode()}"


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args, browser_name):
    if browser_name != "chromium" or not CERT_FILE.exists():
        return browser_type_launch_args
    return {**browser_type_launch_args, "args": [*browser_type_launch_args.get("args", []), trust_test_certificate()]}


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args, app_url):
    """Trust the test cert and let Playwright's script helpers run under strict app CSP."""
    return {
        **browser_context_args,
        "base_url": app_url,
        "ignore_https_errors": True,
        "bypass_csp": True,
    }


@pytest.fixture(scope="session")
def e2e_user(app_url) -> dict:
    """A committed org+user the browser can genuinely log in as.

    Session-scoped: `logged_in_page` authenticates once and reuses storage state, so the
    suite does not re-click login 40 times (and does not walk into the login limiter).

    Names carry a per-run uuid rather than relying on `factory.Sequence`, which restarts
    at 0 in every process: a crashed run leaves "Test Org 0" behind and every subsequent
    run then dies on a unique-constraint violation before a single test executes.
    """
    from app.core.db import db_session
    from app.core.db.models.organisation import Organisation
    from app.core.db.models.user import User
    from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory, UserFactory

    run_id = uuid.uuid4().hex[:8]
    session = db_session()
    org = OrganisationFactory(name=f"E2E Org {run_id}")
    user = UserFactory(org_id=org.id, email=f"e2e-{run_id}@example.test")
    session.commit()

    record = {
        "email": user.email,
        "password": DEFAULT_TEST_PASSWORD,
        "org_id": str(org.id),
        "org_name": org.name,
        "user_id": str(user.id),
    }

    org_id, user_id = org.id, user.id
    try:
        yield record
    finally:
        session.rollback()
        purge_org(session, org_id, user_id)
        session.query(User).filter(User.id == user_id).delete(synchronize_session=False)
        session.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
        session.commit()
        db_session.remove()


def _row_snapshot(row) -> dict | None:
    from sqlalchemy import inspect

    if row is None:
        return None
    return {c.key: copy.deepcopy(getattr(row, c.key)) for c in inspect(type(row)).column_attrs}


def _row_restore(db, row, saved: dict | None) -> None:
    if row is None:
        return
    if saved is None:
        db.delete(row)
        return
    for key, value in saved.items():
        setattr(row, key, value)


@contextlib.contextmanager
def org_features(org_id, *features: str, profile: dict | None = None):
    """Switch features (and optionally the compliance profile) on for an org, then put every row back.

    `e2e_user`'s org is shared by the whole session. A feature left on changes what later files see:
    the CSV template gains a Total Paid column with "costing", and Home does more work with
    "compliant" on. Rows are restored exactly, even when switching one on fails part-way.
    """
    from app.core.db import db_session
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
    from app.features.compliant.service import ComplianceService

    db = db_session()
    subscriptions, service = FeatureSubscriptionRepository(db), ComplianceService(db)
    saved = {key: _row_snapshot(subscriptions.get(org_id, key)) for key in features}
    saved_profile = _row_snapshot(service.get_profile(org_id)) if profile else None
    try:
        for key in features:
            subscriptions.grant(org_id, key)
        if profile:
            service.upsert_profile(org_id, profile)
        db.commit()
        yield
    finally:
        db = db_session()  # a test may have removed the scoped session meanwhile
        db.rollback()
        subscriptions, service = FeatureSubscriptionRepository(db), ComplianceService(db)
        for key, row in saved.items():
            _row_restore(db, subscriptions.get(org_id, key), row)
        if profile:
            _row_restore(db, service.get_profile(org_id), saved_profile)
        db.commit()


def purge_org(session, org_id, user_id) -> None:
    """Delete everything this run's org/user touched, in FK-safe order.

    Derived from `Base.metadata.sorted_tables` rather than a hand-written table list:
    logging in alone writes an `audit_logs` row referencing the user, so a naive
    `DELETE FROM users` dies on a foreign key — and any test that creates a process,
    execution, or inventory row adds another table to that list. Walking the schema in
    reverse dependency order means a new model is covered the day it is added, instead of
    breaking this teardown and getting "fixed" by someone deleting the cleanup.
    """
    from sqlalchemy import or_, select
    from sqlalchemy.exc import IntegrityError

    from app.core.db.models.models import Base

    statements = []
    for table in reversed(Base.metadata.sorted_tables):
        if table.name in ("organisations", "users"):
            continue
        conditions = []
        if "org_id" in table.c:
            conditions.append(table.c.org_id == org_id)
        if "user_id" in table.c:
            conditions.append(table.c.user_id == user_id)
        # Transitive scope: a child like execution_steps has no org_id of its own — it
        # belongs to the org only through its parent execution. Delete its rows whose FK
        # points at a parent row we are deleting, so the parent delete below does not hit a
        # foreign-key violation. reversed(sorted_tables) already visits children first.
        for fk in table.foreign_keys:
            parent = fk.column.table
            if parent is table:
                continue
            if "org_id" in parent.c:
                conditions.append(
                    table.c[fk.parent.name].in_(select(parent.c[fk.column.name]).where(parent.c.org_id == org_id))
                )
            elif "user_id" in parent.c:
                conditions.append(
                    table.c[fk.parent.name].in_(select(parent.c[fk.column.name]).where(parent.c.user_id == user_id))
                )
        if conditions:
            statements.append((table.name, table.delete().where(or_(*conditions)), table, or_(*conditions)))
    # Some tables now reference each other (inventory_items <-> contract_material_receipts, the site
    # transfer tables), so sorted_tables cannot order them and one pass can hit a foreign key. Postpone
    # a delete the database refuses and retry after the rest; only give up when a pass makes no progress.
    # Two things can leave a pass with no progress. Rows in a cycle point at each other (an item at
    # its site, a site's stock back at the item), so clear the nullable links between the blocked
    # tables. And the in-process server can still be finishing the test's last request, writing a
    # child row after its table's delete already ran; so wait a moment and run every delete again.
    import time

    remaining = list(statements)
    last_errors: dict[str, str] = {}
    for attempt in range(4):
        while remaining:
            postponed = []
            for entry in remaining:
                try:
                    with session.begin_nested():
                        session.execute(entry[1])
                except IntegrityError as exc:
                    last_errors[entry[0]] = str(exc.orig).splitlines()[0]
                    postponed.append(entry)
            if len(postponed) == len(remaining):
                break
            remaining = postponed
        if not remaining:
            break
        if attempt == 3:
            # Name the constraint each table hit, so a new cycle is diagnosable from the CI log alone.
            detail = "; ".join(f"{e[0]}: {last_errors.get(e[0], '?')}" for e in remaining)
            raise RuntimeError(f"purge_org cannot delete in any order; blocked tables: {detail}")
        blocked = {e[2] for e in remaining}
        for _name, _statement, table, condition in remaining:
            columns = {
                fk.parent.name: None
                for fk in table.foreign_keys
                if fk.column.table in blocked and fk.column.table is not table and fk.parent.nullable
            }
            if columns:
                with session.begin_nested():
                    session.execute(table.update().where(condition).values(**columns))
        time.sleep(1)
        remaining = list(statements)
    session.commit()


def csrf_headers(page) -> dict:
    """Headers a mutating core-API call needs, read the way core-api.js reads them.

    The core API enforces CSRF (Flask-WTF; only /auth/* is exempt) with strict HTTPS
    referrer checking. The SPA sends X-CSRFToken from the meta tag on its shell and the
    browser sends Referer automatically; `page.request` does not send Referer, so we add
    both here. Lifting the token from the page keeps CSRF armed and under test rather than
    disabling it. Navigates to a real SPA shell page to read the token.
    """
    if "/core" not in page.url:
        page.goto("/core/dashboard")
    token = page.locator('meta[name="csrf-token"]').get_attribute("content")
    assert token, "no csrf-token meta tag on the SPA shell"
    return {"X-CSRFToken": token, "Referer": page.url}


@pytest.fixture()
def fresh_user(app_url):
    """Mint throwaway users that a test may mutate freely.

    `e2e_user` is session-scoped and backs the shared login state, so a test that enables
    2FA or rotates its password on that user silently breaks every later test. Anything
    destructive takes one of these instead. Distinct emails also keep each test in its own
    `ip:email` rate-limit bucket.
    """
    from app.core.db import db_session
    from app.core.db.models.organisation import Organisation
    from app.core.db.models.user import User, UserRole
    from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory, UserFactory

    session = db_session()
    created: list[tuple] = []

    def _make(role: UserRole = UserRole.MEMBER) -> dict:
        run_id = uuid.uuid4().hex[:8]
        org = OrganisationFactory(name=f"E2E Fresh Org {run_id}")
        user = UserFactory(org_id=org.id, email=f"e2e-fresh-{run_id}@example.test", role=role)
        session.commit()
        created.append((org.id, user.id))
        return {
            "email": user.email,
            "password": DEFAULT_TEST_PASSWORD,
            "org_id": str(org.id),
            "user_id": str(user.id),
        }

    yield _make

    session.rollback()
    for org_id, user_id in created:
        purge_org(session, org_id, user_id)
        session.query(User).filter(User.id == user_id).delete(synchronize_session=False)
        session.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    session.commit()


@pytest.fixture()
def purge_after(app_url):
    """Clean up rows a test created through the app itself (e.g. signup), by email.

    Registered before the action, not after, so the cleanup still runs when the assertion
    in between fails — otherwise a failing signup test poisons the next run.
    """
    from app.core.db import db_session
    from app.core.db.models.organisation import Organisation
    from app.core.db.models.user import User

    session = db_session()
    emails: list[str] = []

    yield emails.append

    session.rollback()
    for email in emails:
        user = session.query(User).filter(User.email == email.lower()).one_or_none()
        if user is None:
            continue
        org_id = user.org_id
        purge_org(session, org_id, user.id)
        session.query(User).filter(User.id == user.id).delete(synchronize_session=False)
        session.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    session.commit()


def login_through_ui(page, email: str, password: str) -> None:
    """Authenticate the way a user does: the landing page's Sign In modal.

    Not a session-cookie shortcut — the point of E2E is that the real flow works.

    No sleep here: `openModal`'s deferred reset now re-asserts display state only and
    leaves field values alone, so filling immediately is safe. The `to_have_value`
    assertions below prove that rather than assume it — if someone reintroduces a
    value-clearing timer, this fails instead of flaking.
    """
    page.goto("/")
    page.get_by_role("button", name="Sign In").first.click()

    email_input = page.locator("#login-email")
    password_input = page.locator("#login-password")
    expect(email_input).to_be_visible()

    email_input.fill(email)
    password_input.fill(password)
    expect(email_input).to_have_value(email)
    expect(password_input).to_have_value(password)

    page.locator("#login-submit-btn").click()
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)


@pytest.fixture(scope="session")
def storage_state_path(tmp_path_factory, browser, e2e_user, app_url) -> str:
    """Log in once per session; every test reuses the resulting cookie state."""
    context = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = context.new_page()
    login_through_ui(page, e2e_user["email"], e2e_user["password"])
    path = tmp_path_factory.mktemp("e2e-auth") / "state.json"
    context.storage_state(path=str(path))
    context.close()
    return str(path)


@pytest.fixture()
def logged_in_page(browser, storage_state_path, app_url):
    """A page already authenticated as `e2e_user`, with a clean-page probe attached."""
    context = browser.new_context(
        base_url=app_url,
        ignore_https_errors=True,
        storage_state=storage_state_path,
        bypass_csp=True,
    )
    page = context.new_page()
    attach_probe(page)
    try:
        yield page
    finally:
        context.close()


@pytest.fixture()
def strict_csp_page(browser, storage_state_path, app_url):
    """Real CSP for the policy walk and security tests; no helper bypass."""
    context = browser.new_context(base_url=app_url, ignore_https_errors=True, storage_state=storage_state_path)
    page = context.new_page()
    attach_probe(page)
    try:
        yield page
    finally:
        context.close()


# ------------------------------------------------------------------------------------
# Deterministic page checks (spec D2, blocking tier)
#
# These are the checks that are allowed to stop a push: they are true or false, with no
# judgement in the middle. Heuristic checks (visual diff, agent screenshot review, tight
# perf budgets) belong in the advisory tier and must never gate — a flaky gate gets
# disabled within a month and then protects nothing.
# ------------------------------------------------------------------------------------


class PageProbe:
    """Collects the signals a broken page emits, for `assert_clean_page`."""

    def __init__(self) -> None:
        self.console_errors: list[str] = []
        self.failed_requests: list[str] = []
        self.server_errors: list[str] = []

    # Chromium logs every non-2xx fetch as a console error ("Failed to load resource: the
    # server responded with a status of 401"). HTTP status is already tracked properly
    # below — 5xx blocks, 4xx doesn't, because a 401/404 is the *assertion* in unhappy-path
    # and cross-tenant tests. Counting it here too would mean any test that deliberately
    # exercises a rejection can never also assert the page is clean. Console errors are for
    # JavaScript faults; status codes have their own channel.
    _RESOURCE_STATUS_NOISE = re.compile(r"Failed to load resource: .*status of \d{3}")

    def _on_console(self, msg) -> None:
        if msg.type == "error" and not self._RESOURCE_STATUS_NOISE.search(msg.text):
            self.console_errors.append(msg.text)
        # Alpine reports a template expression that throws (a CSP build calling a global such as
        # Number(), a typo'd property) as a *warning*, and the part of the page it drives silently
        # stops working. Every page test should fail on it.
        elif msg.type == "warning" and "Alpine Expression Error" in msg.text:
            self.console_errors.append(msg.text)

    def _on_page_error(self, exc) -> None:
        self.console_errors.append(f"uncaught: {exc}")

    # A request the browser cancels because navigation started before it finished reports
    # as net::ERR_ABORTED. That is not a broken resource — it is a background fetch (e.g.
    # /core fires /api/core/system-findings) racing a redirect, and counting it makes any
    # test that navigates after an action flaky. Genuine transport failures
    # (ERR_CONNECTION_REFUSED, ERR_NAME_NOT_RESOLVED, ERR_FAILED, timeouts) still count.
    def _on_request_failed(self, request) -> None:
        failure = request.failure or "unknown failure"
        if "ERR_ABORTED" in failure:
            return
        self.failed_requests.append(f"{request.method} {request.url} — {failure}")

    def _on_response(self, response) -> None:
        # 5xx only. A 4xx is a legitimate outcome in unhappy-path and cross-tenant tests
        # (a 404 is the assertion there), so it cannot be a blanket failure.
        if response.status >= 500:
            self.server_errors.append(f"{response.status} {response.request.method} {response.url}")


def attach_probe(page) -> PageProbe:
    probe = PageProbe()
    page.on("console", probe._on_console)
    page.on("pageerror", probe._on_page_error)
    page.on("requestfailed", probe._on_request_failed)
    page.on("response", probe._on_response)
    page.probe = probe  # type: ignore[attr-defined]
    return probe


def assert_clean_page(page) -> None:
    """Assert the page is not visibly or silently broken.

    Applied to every page-rendering test. Catches the class of bug that a flow assertion
    sails straight past: the row is there, the JS that renders it threw.
    """
    probe: PageProbe | None = getattr(page, "probe", None)
    if probe is None:  # pragma: no cover - defensive
        raise AssertionError("no probe attached to this page; use `logged_in_page` or attach_probe")

    problems: list[str] = []

    if probe.console_errors:
        problems.append("console errors:\n  - " + "\n  - ".join(probe.console_errors))
    if probe.failed_requests:
        problems.append("failed requests:\n  - " + "\n  - ".join(probe.failed_requests))
    if probe.server_errors:
        problems.append("5xx responses:\n  - " + "\n  - ".join(probe.server_errors))

    body_box = page.locator("body").bounding_box()
    if body_box is None or body_box["height"] < 1:
        problems.append("body rendered with zero height — CSS or template breakage")

    if problems:
        raise AssertionError(f"page not clean: {page.url}\n\n" + "\n\n".join(problems))


@pytest.fixture(scope="session")
def perf_instrumentation(app_url):
    """One set of performance listeners shared by every browser test module.

    Registering a session fixture separately in each module attaches the same
    Flask/SQLAlchemy listeners twice when both modules run in a suite.
    """
    from tests.e2e.test_perf_budgets import instrument_performance

    yield from instrument_performance()


@pytest.fixture(scope="session", autouse=True)
def record_page_load_metrics():
    yield
    if os.environ.get("PAGE_LOAD_AUDIT") == "1":
        from tests.e2e.page_load_audit import save_page_load_run

        save_page_load_run()
