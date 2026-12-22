"""The root URL uses the same session checks as Home."""

from datetime import UTC, datetime, timedelta

import pytest

from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory, UserFactory


@pytest.fixture
def browser():
    from app.app import app

    client = app.test_client()
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    return client


@pytest.fixture
def signed_in(browser, db):
    user = UserFactory(org_id=OrganisationFactory().id)
    db.commit()
    response = browser.post("/auth/login", json={"email": user.email, "password": DEFAULT_TEST_PASSWORD})
    assert response.status_code == 200
    return browser


def test_root_redirects_signed_in_browser_to_home(signed_in):
    response = signed_in.get("/")
    assert response.status_code == 302
    assert response.location == "/core/dashboard"
    assert response.cache_control.no_store
    assert signed_in.get(response.location).status_code == 200


def test_root_shows_sign_in_when_anonymous(browser):
    response = browser.get("/")
    assert response.status_code == 200
    assert b'id="login-form"' in response.data
    assert response.cache_control.no_store


def test_root_expires_idle_session_before_redirecting(signed_in):
    with signed_in.session_transaction() as session:
        session["session_timeout_minutes"] = 5
        session["last_activity_at"] = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()

    response = signed_in.get("/")
    assert response.status_code == 401
    assert b"Session Expired" in response.data
    with signed_in.session_transaction() as session:
        assert "user_id" not in session
    assert b'id="login-form"' in signed_in.get("/").data


def test_root_rejects_a_session_invalidated_by_password_change(signed_in):
    with signed_in.session_transaction() as session:
        session["auth_stamp"] = "outdated"

    response = signed_in.get("/", follow_redirects=True)
    assert [hop.location for hop in response.history] == ["/"]
    assert b'id="login-form"' in response.data
    with signed_in.session_transaction() as session:
        assert "user_id" not in session
