"""Staff admin sign-out ends the session on the server, not just in the browser (wb ADMIN-LOGOUT-REVOKE).

The admin site's session is a signed cookie (``bize_admin_session``), so clearing it on sign-out
only deleted the browser's copy: any copy taken before sign-out kept the admin signed in until the
idle or absolute limit. These tests replay a pre-sign-out cookie, the way a stolen copy or a request
still in flight at sign-out would. Real PostgreSQL.
"""

import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.admin_site.settings import IDLE_MINUTES, SESSION_HOURS
from app.features.session_revocation.models import RevokedAdminSession
from app.features.session_revocation.repositories.revoked_session_repo import RevokedAdminSessionRepository
from app.features.session_revocation.services.session_ids import SESSION_ID_KEY
from tests.test_admin_site import JOHNNY, _app, _browser, _claims, _google_sign_in

COOKIE = "bize_admin_session"
SIGNED_IN_ONLY = "/organisations"


@pytest.fixture
def site(db):
    app = _app()
    browser = _browser(app)
    yield app, browser
    db.rollback()
    ids = [UUID(str(sid)) for sid in getattr(browser, "revoked_sids", []) if sid]
    if ids:
        db.query(RevokedAdminSession).filter(RevokedAdminSession.id.in_(ids)).delete(synchronize_session=False)
        db.commit()


def _sid(browser):
    with browser.session_transaction() as session:
        return session.get(SESSION_ID_KEY)


def _track(browser, sid):
    browser.revoked_sids = [*getattr(browser, "revoked_sids", []), sid]


def _cookie(browser):
    return browser.get_cookie(COOKIE).value


def _put_back(browser, value):
    browser.set_cookie(COOKIE, value, domain="localhost")


def _signed_in_with_google(browser, monkeypatch):
    response = _google_sign_in(browser, _claims(JOHNNY, sub="admin-sign-out-tests"), monkeypatch)
    assert response.status_code == 302 and response.location.endswith("/organisations")
    assert browser.get(SIGNED_IN_ONLY).status_code == 200
    _track(browser, _sid(browser))


def _shut_out(browser):
    response = browser.get(SIGNED_IN_ONLY)
    return response.status_code == 302 and response.location.endswith("/sign-in")


def test_a_cookie_copied_before_sign_out_no_longer_signs_in(site, monkeypatch):
    _, browser = site
    _signed_in_with_google(browser, monkeypatch)
    copied = _cookie(browser)
    assert browser.post("/sign-out").status_code == 302
    _put_back(browser, copied)
    assert _shut_out(browser)


def test_a_replayed_cookie_cannot_post_either(site, monkeypatch):
    _, browser = site
    _signed_in_with_google(browser, monkeypatch)
    copied = _cookie(browser)
    browser.post("/sign-out")
    _put_back(browser, copied)
    assert browser.post("/sign-out").status_code == 401
    # The POST above must not have revived anything: a write route refuses with 401.
    _put_back(browser, copied)
    assert browser.post(f"/organisations/{uuid4()}/notes", data={"body": "x"}).status_code == 401


def test_sign_out_records_the_session_until_it_would_have_expired(site, db, monkeypatch):
    _, browser = site
    _signed_in_with_google(browser, monkeypatch)
    sid = _sid(browser)
    before = datetime.now(UTC)
    browser.post("/sign-out")
    row = db.get(RevokedAdminSession, UUID(sid))
    assert row is not None
    assert row.expires_at >= before + timedelta(hours=SESSION_HOURS)


def test_signing_out_twice_is_not_an_error(site, monkeypatch):
    _, browser = site
    _signed_in_with_google(browser, monkeypatch)
    copied = _cookie(browser)
    assert browser.post("/sign-out").status_code == 302
    _put_back(browser, copied)
    # A second tab signing the same session out: the session is already over, so it is refused, not a 500.
    assert browser.post("/sign-out").status_code == 401


def test_each_sign_in_gets_its_own_session_id(site, monkeypatch):
    _, browser = site
    _signed_in_with_google(browser, monkeypatch)
    first = _sid(browser)
    browser.post("/sign-out")
    _signed_in_with_google(browser, monkeypatch)
    second = _sid(browser)
    assert first and second and first != second
    # Signing out of the first session does not end the second.
    assert browser.get(SIGNED_IN_ONLY).status_code == 200


def test_signing_in_again_ends_the_previous_session(site, monkeypatch):
    """A fresh sign-in replaces the cookie; the copy from the session it replaced must not live on."""
    _, browser = site
    _signed_in_with_google(browser, monkeypatch)
    copied = _cookie(browser)
    _signed_in_with_google(browser, monkeypatch)
    current = _cookie(browser)
    _put_back(browser, copied)
    assert _shut_out(browser)
    _put_back(browser, current)
    assert browser.get(SIGNED_IN_ONLY).status_code == 200


def test_a_refused_sign_in_attempt_ends_the_session_it_replaced(site, monkeypatch):
    """The callback clears the cookie when a sign-in fails; the session that was there is over too."""
    _, browser = site
    _signed_in_with_google(browser, monkeypatch)
    copied = _cookie(browser)
    assert _google_sign_in(browser, _claims("someone.else@whistlebird.co.nz"), monkeypatch).status_code == 403
    _put_back(browser, copied)
    assert _shut_out(browser)


def test_a_session_that_timed_out_ends_every_copy_of_it(site, monkeypatch):
    """A copy kept alive elsewhere dies when the admin's own copy is refused for being idle.

    Each copy carries its own last-seen time, so a stolen copy in use stays inside the idle limit
    after the admin's browser has gone quiet. When the admin comes back and their copy is refused,
    that refusal ends the session on the server, and the copy in use with it.
    """
    _, browser = site
    _signed_in_with_google(browser, monkeypatch)
    kept_alive = _cookie(browser)
    with browser.session_transaction() as session:
        session["last_seen_at"] = time.time() - IDLE_MINUTES * 60 - 1
    assert _shut_out(browser)
    _put_back(browser, kept_alive)
    assert _shut_out(browser)


def test_a_session_from_before_session_ids_is_signed_out(site, monkeypatch):
    """A cookie with no sid predates this change and could never be signed out, so it ends (as in !811)."""
    _, browser = site
    _signed_in_with_google(browser, monkeypatch)
    with browser.session_transaction() as session:
        session.pop(SESSION_ID_KEY)
    assert _shut_out(browser)
    with browser.session_transaction() as session:
        assert "admin_email" not in session


def test_another_session_for_same_admin_is_untouched_by_a_sign_out(site, monkeypatch):
    app, browser = site
    other = _browser(app)
    _signed_in_with_google(other, monkeypatch)
    _signed_in_with_google(browser, monkeypatch)
    _track(browser, _sid(other))
    browser.post("/sign-out")
    assert other.get(SIGNED_IN_ONLY).status_code == 200


def test_rows_past_their_expiry_are_pruned_on_sign_out(site, db, monkeypatch):
    _, browser = site
    spent = uuid4()
    now = datetime.now(UTC)
    RevokedAdminSessionRepository(db).revoke(spent, now - timedelta(hours=1), now - timedelta(minutes=1))
    db.commit()
    _track(browser, str(spent))
    _signed_in_with_google(browser, monkeypatch)
    browser.post("/sign-out")
    db.expire_all()
    assert db.get(RevokedAdminSession, spent) is None
