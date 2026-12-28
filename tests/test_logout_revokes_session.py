"""Logout ends the session on the server, not just in the browser (wb FLAKE-LOGOUT-E2E).

The session is a signed cookie. Before this fix logout only cleared the browser's copy, so any
copy taken before logout still signed the person in. That is exactly what made
``tests/e2e/test_auth_flows.py::test_logout_ends_the_session`` fail about half the time: the
dashboard's own requests were still in flight at logout, and each response re-set the old
cookie (``update_session_activity`` re-saves the session on every signed-in response). These
tests replay a pre-logout cookie deterministically, the way that race does.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pyotp
import pytest

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import User
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from app.features.session_revocation.models.revoked_session import RevokedSession
from app.features.session_revocation.repositories.revoked_session_repo import RevokedSessionRepository
from app.features.session_revocation.services.session_ids import SESSION_ID_KEY
from tests.factories import OrganisationFactory

PASSWORD = "TestPass123!"
# A route that needs a signed-in session and nothing else.
SIGNED_IN_ONLY = "/auth/csrf-token"


@pytest.fixture
def app_and_org(db):
    org = OrganisationFactory()
    db.commit()
    org_id = org.id

    from app.api.app_factory import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False

    yield flask_app, org_id

    db.rollback()
    db.query(RevokedSession).filter(RevokedSession.org_id == org_id).delete(synchronize_session=False)
    db.query(AuditLog).filter(AuditLog.org_id == org_id).delete(synchronize_session=False)
    db.query(User).filter(User.org_id == org_id).delete(synchronize_session=False)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


def _client(flask_app):
    c = flask_app.test_client()
    c.environ_base["wsgi.url_scheme"] = "https"
    c.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    return c


def _signed_in(flask_app, db, org_id):
    email = f"user_{uuid4()}@test.com"
    UserRepository(db).create_user(
        org_id=org_id, email=email, password_hash=AuthService.hash_password(PASSWORD), is_active=True
    )
    db.commit()
    client = _client(flask_app)
    resp = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    assert resp.status_code == 200, resp.data
    assert client.get(SIGNED_IN_ONLY).status_code == 200
    return client


def _session_cookie(client, flask_app):
    return client.get_cookie(flask_app.config.get("SESSION_COOKIE_NAME", "session")).value


def _put_back(client, flask_app, value):
    client.set_cookie(flask_app.config.get("SESSION_COOKIE_NAME", "session"), value, domain="localhost")


def test_a_cookie_copied_before_logout_no_longer_signs_in(app_and_org, db):
    flask_app, org_id = app_and_org
    client = _signed_in(flask_app, db, org_id)
    before_logout = _session_cookie(client, flask_app)

    assert client.post("/auth/logout").status_code == 200
    # What a request in flight at logout does: it puts the pre-logout cookie back.
    _put_back(client, flask_app, before_logout)

    assert client.get(SIGNED_IN_ONLY).status_code == 401
    assert client.get("/auth/me").get_json()["user"] is None
    # A page sends the person back to sign in, rather than showing the dashboard.
    page = client.get("/core/dashboard", headers={"Accept": "text/html"})
    assert page.status_code == 302 and page.headers["Location"].endswith("/")


def test_replaying_a_signed_out_cookie_clears_it_rather_than_renewing_it(app_and_org, db):
    flask_app, org_id = app_and_org
    client = _signed_in(flask_app, db, org_id)
    before_logout = _session_cookie(client, flask_app)
    client.post("/auth/logout")
    _put_back(client, flask_app, before_logout)

    resp = client.get(SIGNED_IN_ONLY)

    assert resp.status_code == 401
    cookies = resp.headers.getlist("Set-Cookie")
    assert any(c.startswith("session=;") for c in cookies), cookies


def test_logout_ends_only_its_own_session(app_and_org, db):
    flask_app, org_id = app_and_org
    laptop = _signed_in(flask_app, db, org_id)
    email = laptop.get("/auth/me").get_json()["user"]["email"]
    phone = _client(flask_app)
    assert phone.post("/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200

    laptop.post("/auth/logout")

    assert phone.get(SIGNED_IN_ONLY).status_code == 200


def test_a_new_sign_in_after_logout_works(app_and_org, db):
    flask_app, org_id = app_and_org
    client = _signed_in(flask_app, db, org_id)
    email = client.get("/auth/me").get_json()["user"]["email"]
    client.post("/auth/logout")

    assert client.post("/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    assert client.get(SIGNED_IN_ONLY).status_code == 200


def test_a_session_from_before_session_ids_is_signed_out(app_and_org, db):
    """Cookies issued before this change have no id, so nothing on the server could ever sign them
    out: a copy taken before deploy would keep signing in after logout. They end instead, and the
    cookie is cleared (deploying this signs everyone out once, as GL-A02 did)."""
    flask_app, org_id = app_and_org
    client = _signed_in(flask_app, db, org_id)
    with client.session_transaction() as sess:
        sess.pop(SESSION_ID_KEY)
    from_before_deploy = _session_cookie(client, flask_app)

    resp = client.get(SIGNED_IN_ONLY)

    assert resp.status_code == 401
    assert any(c.startswith("session=;") for c in resp.headers.getlist("Set-Cookie"))
    # The copy from before deploy, replayed after the person signs in again and out: still refused.
    email = db.query(User.email).filter(User.org_id == org_id).scalar()
    assert client.post("/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    client.post("/auth/logout")
    _put_back(client, flask_app, from_before_deploy)
    assert client.get(SIGNED_IN_ONLY).status_code == 401


def test_each_sign_in_gets_its_own_session_id(app_and_org, db):
    flask_app, org_id = app_and_org
    client = _signed_in(flask_app, db, org_id)
    with client.session_transaction() as sess:
        first = sess[SESSION_ID_KEY]
    email = client.get("/auth/me").get_json()["user"]["email"]
    client.post("/auth/login", json={"email": email, "password": PASSWORD})
    with client.session_transaction() as sess:
        assert sess[SESSION_ID_KEY] != first


def test_revoking_drops_spent_rows_and_stays_inside_the_org(app_and_org, db):
    flask_app, org_id = app_and_org
    _signed_in(flask_app, db, org_id)
    user_id = db.query(User.id).filter(User.org_id == org_id).scalar()
    other_org = OrganisationFactory()
    db.commit()
    repo = RevokedSessionRepository(db)
    now = datetime.now(UTC)
    spent, live, fresh = uuid4(), uuid4(), uuid4()
    try:
        repo.revoke(org_id, user_id, spent, now - timedelta(days=40), now - timedelta(days=10))
        repo.revoke(org_id, user_id, live, now - timedelta(days=1), now + timedelta(days=29))
        repo.revoke(org_id, user_id, fresh, now, now + timedelta(days=30))
        # Signing the same session out twice (two tabs) is not an error.
        repo.revoke(org_id, user_id, fresh, now, now + timedelta(days=30))
        db.commit()

        assert db.get(RevokedSession, spent) is None
        assert repo.is_revoked(org_id, user_id, live)
        assert repo.is_revoked(org_id, user_id, fresh)
        assert not repo.is_revoked(other_org.id, user_id, fresh)
        assert not repo.is_revoked(org_id, uuid4(), fresh)
    finally:
        db.rollback()
        db.query(Organisation).filter(Organisation.id == other_org.id).delete(synchronize_session=False)
        db.commit()


# --------------------------------------------------------------------------------------
# Open Pulse streams (wb PULSE-LOGOUT-REVOKE). A stream is opened with a ticket, not the
# cookie, so refusing the cookie alone left an open stream delivering hints for up to
# PULSE_MAX_STREAM_AGE (15 minutes). Logout now tells Pulse to cut it, the way the kill
# switch does (app/core/realtime/control.py). The browser then asks for a fresh ticket, which
# the revoked session can't get. tests/e2e/test_pulse_realtime.py proves it against real Pulse.
# --------------------------------------------------------------------------------------


@pytest.fixture
def pulse_control():
    """Every pulse_control NOTIFY that commits while the test runs (a raw LISTEN connection)."""
    import json
    import select
    import time

    from app.core.db import engine

    raw = engine.raw_connection()
    conn = raw.driver_connection
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("LISTEN pulse_control")

    def drain(timeout: float = 0.5) -> list[dict]:
        deadline = time.monotonic() + timeout
        out = []
        while (remaining := deadline - time.monotonic()) > 0:
            if select.select([conn], [], [], remaining) == ([], [], []):
                break
            conn.poll()
            while conn.notifies:
                note = conn.notifies.pop(0)
                if note.channel == "pulse_control":
                    out.append(json.loads(note.payload))
        return out

    yield drain
    with conn.cursor() as cur:
        cur.execute("UNLISTEN *")
    raw.invalidate()


def _ids(client):
    with client.session_transaction() as sess:
        return sess["user_id"], sess["org_id"]


def test_logout_cuts_the_persons_open_pulse_streams(app_and_org, db, pulse_control):
    flask_app, org_id = app_and_org
    client = _signed_in(flask_app, db, org_id)
    user_id, session_org = _ids(client)
    pulse_control()  # nothing from signing in counts

    assert client.post("/auth/logout").status_code == 200

    assert pulse_control() == [{"action": "disconnect", "user": user_id, "org": session_org}]


def test_logout_cuts_only_that_persons_streams(app_and_org, db, pulse_control):
    """Never everyone's: a disconnect with no user and no org ends every stream on the server."""
    flask_app, org_id = app_and_org
    mine = _signed_in(flask_app, db, org_id)
    theirs = _signed_in(flask_app, db, org_id)
    my_id, _ = _ids(mine)
    their_id, _ = _ids(theirs)
    pulse_control()

    mine.post("/auth/logout")

    sent = pulse_control()
    assert [c.get("user") for c in sent] == [my_id], sent
    assert their_id not in {c.get("user") for c in sent}
    assert theirs.get(SIGNED_IN_ONLY).status_code == 200


def test_a_logout_that_ends_nothing_cuts_no_streams(app_and_org, db, pulse_control):
    """Replaying a signed-out cookie at /auth/logout is refused before logout runs; nothing is sent."""
    flask_app, org_id = app_and_org
    client = _signed_in(flask_app, db, org_id)
    before_logout = _session_cookie(client, flask_app)
    client.post("/auth/logout")
    pulse_control()
    _put_back(client, flask_app, before_logout)

    client.post("/auth/logout")
    _client(flask_app).post("/auth/logout")

    assert pulse_control() == []


def test_a_cookie_copied_before_logout_gets_no_new_pulse_ticket(app_and_org, db, monkeypatch):
    """What a cut stream does next is ask for a ticket. With a copy of the signed-out cookie (another
    tab's in-flight request, or a stolen copy) it is refused, so the stream stays closed."""
    monkeypatch.setenv("PULSE_ENABLED", "1")
    monkeypatch.setenv("PULSE_PUBLIC_URL", "https://rt.example.test")
    monkeypatch.setenv("PULSE_TICKET_SECRET", "x" * 64)
    flask_app, org_id = app_and_org
    client = _signed_in(flask_app, db, org_id)
    assert client.post("/api/realtime/ticket").get_json()["enabled"] is True
    before_logout = _session_cookie(client, flask_app)

    client.post("/auth/logout")
    _put_back(client, flask_app, before_logout)

    assert client.post("/api/realtime/ticket").status_code == 401


def test_logout_still_ends_the_session_when_the_pulse_disconnect_fails(app_and_org, db, monkeypatch):
    """The disconnect is best effort: a failed NOTIFY (raised, or refused at commit when Pulse's queue is
    full) must not roll back the revocation or fail the logout. Both used to share one commit."""
    from app.features.session_revocation.services import session_ids

    def refused(**_):
        raise RuntimeError("too many notifications in the NOTIFY queue")

    monkeypatch.setattr(session_ids, "disconnect_streams", refused)
    flask_app, org_id = app_and_org
    client = _signed_in(flask_app, db, org_id)
    before_logout = _session_cookie(client, flask_app)

    assert client.post("/auth/logout").status_code == 200

    _put_back(client, flask_app, before_logout)
    assert client.get(SIGNED_IN_ONLY).status_code == 401


def test_cancelling_the_code_can_keep_the_cookie_and_still_ends_that_attempt(app_and_org, db):
    flask_app, org_id = app_and_org
    client = _signed_in(flask_app, db, org_id)
    email = client.get("/auth/me").get_json()["user"]["email"]
    secret = pyotp.random_base32()
    user = db.query(User).filter(User.org_id == org_id, User.email == email).one()
    user.totp_secret, user.two_factor_enabled = secret, True
    db.commit()
    client = _client(flask_app)
    assert client.post("/auth/login", json={"email": email, "password": PASSWORD}).get_json()["requires_2fa"]
    with client.session_transaction() as session:
        session["google_flow"] = {"state": "kept"}

    answer = client.post("/auth/2fa/cancel", headers={"X-Keep-Cookie": "1"})

    assert answer.get_json() == {"cancelled": True, "had_pending": True}
    assert answer.headers.getlist("Set-Cookie") == []
    with client.session_transaction() as session:
        assert session["google_flow"] == {"state": "kept"}
    late = client.post("/auth/verify-2fa", json={"token": pyotp.TOTP(secret).now()})
    assert late.status_code == 401, "the code still finished the sign-in"
