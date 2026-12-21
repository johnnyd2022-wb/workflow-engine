"""Web requests run under Postgres statement and lock time limits; other processes do not.

WB GOLIVE-HARDENING (statement-timeout), go-live assessment GOLIVE-2026-12-21: no statement timeout
existed outside the Xero webhook, so a slow or blocked query held a request thread and a pooled
connection until gunicorn killed the whole worker.
"""

from __future__ import annotations

import configparser
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from app.core.db import DATABASE_URL
from app.core.db.web_timeouts import (
    PROCESS_ROLE_ENV,
    QUERY_CANCELED,
    is_time_limit_error,
    register_web_timeouts,
    web_connection_options,
)
from app.utils.backend_transport import postgres_options
from app.utils.config_loader import config

ROOT = Path(__file__).resolve().parents[1]


def _cfg(**database) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    cfg.read_dict({"database": {k: str(v) for k, v in database.items()}})
    return cfg


@pytest.fixture
def engine_for():
    """A private engine with the web limits registered, disposed after the test."""
    engines = []

    def make(cfg):
        engine = create_engine(DATABASE_URL, connect_args=postgres_options(config))
        register_web_timeouts(engine, cfg)
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        engine.dispose()


def test_default_limits():
    assert web_connection_options(_cfg()) == (
        "-c statement_timeout=30000 -c lock_timeout=10000 -c idle_in_transaction_session_timeout=120000"
    )


def test_a_limit_can_be_changed_or_turned_off_in_the_ini():
    options = web_connection_options(_cfg(web_statement_timeout_ms=5000, web_lock_timeout_ms=0))
    assert options == "-c statement_timeout=5000 -c idle_in_transaction_session_timeout=120000"


def test_a_web_connection_carries_the_limits(engine_for, monkeypatch):
    monkeypatch.setenv(PROCESS_ROLE_ENV, "web")
    with engine_for(_cfg()).connect() as conn:
        assert conn.execute(text("SHOW statement_timeout")).scalar() == "30s"
        assert conn.execute(text("SHOW lock_timeout")).scalar() == "10s"
        assert conn.execute(text("SHOW idle_in_transaction_session_timeout")).scalar() == "2min"


def test_a_slow_statement_in_a_web_process_is_cancelled(engine_for, monkeypatch):
    monkeypatch.setenv(PROCESS_ROLE_ENV, "web")
    with engine_for(_cfg(web_statement_timeout_ms=100)).connect() as conn:
        with pytest.raises(OperationalError) as caught:
            conn.execute(text("SELECT pg_sleep(1)"))
    assert caught.value.orig.pgcode == QUERY_CANCELED
    assert is_time_limit_error(caught.value)


def test_other_processes_get_no_limits(engine_for, monkeypatch):
    """The Xero worker, the CLI, migrations and pytest declare no web role."""
    monkeypatch.delenv(PROCESS_ROLE_ENV, raising=False)
    with engine_for(_cfg(web_statement_timeout_ms=100)).connect() as conn:
        assert conn.execute(text("SHOW statement_timeout")).scalar() == "0"
        conn.execute(text("SELECT pg_sleep(0.3)"))  # longer than the web limit, and fine


def test_gunicorn_declares_its_workers_web():
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, runpy; runpy.run_path('gunicorn.conf.py'); print(os.environ.get('BIZE_PROCESS_ROLE'))",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env={k: v for k, v in __import__("os").environ.items() if k not in ("ENVIRONMENT", PROCESS_ROLE_ENV)},
    )
    assert out.stdout.strip().splitlines()[-1] == "web", out.stderr[-2000:]


def _time_out(*_args, **_kwargs):
    """The same failure the web limit produces, without changing this process's role."""
    from app.core.db import db_session

    db_session.execute(text("SET LOCAL statement_timeout = 50"))
    db_session.execute(text("SELECT pg_sleep(1)"))


class _DriverError(Exception):
    def __init__(self, pgcode: str):
        super().__init__(pgcode)
        self.pgcode = pgcode


def _add_test_routes(app):
    from app.core.db import db_session

    def stalls():
        _time_out()
        return "never"

    def saves_then_stalls():
        db_session.execute(text("SELECT 1"))
        db_session.commit()  # earlier work in the same request is already saved
        _time_out()
        return "never"

    def broken():
        # An OperationalError that is not a time limit (a dropped connection).
        raise OperationalError("SELECT 1", {}, _DriverError("08006"))

    app.add_url_rule("/api/test-only/saves-then-stalls", "test_only_saves", saves_then_stalls, methods=["POST"])
    app.add_url_rule("/api/test-only/stalls", "test_only_stalls", stalls)
    app.add_url_rule("/test-only/stalls", "test_only_stalls_page", stalls)
    app.add_url_rule("/api/test-only/broken", "test_only_broken", broken)


def _allow_test_routes(monkeypatch):
    """Test-only routes have no role rule, and a signed-in request to an unclassified one is refused."""
    from app.core.security import access_policy

    monkeypatch.setattr(access_policy, "allows", lambda *_args: True)


@pytest.fixture
def timing_out_app():
    from app.api.app_factory import create_app

    app = create_app()
    app.config["TESTING"] = True
    _add_test_routes(app)
    return app


def test_a_read_that_hits_the_limit_answers_503_and_may_be_retried(timing_out_app):
    response = timing_out_app.test_client().get("/api/test-only/stalls", base_url="https://localhost")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    body = response.get_json()
    assert body["error"] == "The server took too long to answer. Try again in a moment." and body["reference"]


def test_a_change_that_hits_the_limit_after_saving_does_not_claim_nothing_was_saved(signed_in, monkeypatch):
    _allow_test_routes(monkeypatch)
    response = signed_in.post("/api/test-only/saves-then-stalls")
    assert response.status_code == 503
    assert "Retry-After" not in response.headers  # not safe to repeat blindly
    body = response.get_json()
    assert "Check whether the change was saved" in body["error"] and body["reference"]
    assert "Nothing was saved" not in body["error"]


def test_a_page_that_hits_the_limit_says_so_in_words(timing_out_app):
    response = timing_out_app.test_client().get(
        "/test-only/stalls", headers={"Accept": "text/html"}, base_url="https://localhost"
    )
    assert response.status_code == 503
    page = response.get_data(as_text=True)
    assert "took too long on our side" in page and "check whether it went through" in page


def test_other_database_errors_are_not_disguised_as_busy(timing_out_app):
    assert not is_time_limit_error(OperationalError("x", {}, _DriverError("08006")))
    assert is_time_limit_error(OperationalError("x", {}, _DriverError("55P03")))  # lock wait
    with pytest.raises(OperationalError):
        timing_out_app.test_client().get("/api/test-only/broken", base_url="https://localhost")


# Time limits hit while the middleware loads who is asking answer 503 too (Codex review of !876): the
# middleware's own catch-alls used to turn them into a 500, or carry on inside an aborted transaction.


@pytest.fixture
def signed_in(db):
    from app.api.app_factory import create_app
    from app.core.db.models.audit_log import AuditLog
    from app.core.db.models.organisation import Organisation
    from app.core.db.models.user import User
    from app.core.db.repositories.user_repo import UserRepository
    from app.core.security.auth_service import AuthService
    from app.features.session_revocation.models.revoked_session import RevokedSession
    from tests.factories import OrganisationFactory

    org = OrganisationFactory()
    db.commit()
    org_id = org.id
    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    _add_test_routes(app)
    email = f"timeout_{uuid4()}@test.com"
    UserRepository(db).create_user(
        org_id=org_id, email=email, password_hash=AuthService.hash_password("TestPass123!"), is_active=True
    )
    db.commit()
    client = app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    assert client.post("/auth/login", json={"email": email, "password": "TestPass123!"}).status_code == 200
    assert client.get(SIGNED_IN_ONLY).status_code == 200
    yield client
    db.rollback()
    for model in (RevokedSession, AuditLog, User):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


SIGNED_IN_ONLY = "/auth/csrf-token"


def test_a_signed_in_request_whose_organisation_lookup_times_out_answers_503(signed_in, monkeypatch):
    from app.core.db.repositories.organisation_repo import OrganisationRepository

    monkeypatch.setattr(OrganisationRepository, "get_org_by_id", _time_out)
    response = signed_in.get(SIGNED_IN_ONLY, headers={"Accept": "application/json"})
    assert response.status_code == 503, response.data
    assert response.get_json()["reference"]


def test_a_signed_in_request_whose_user_lookup_times_out_answers_503(signed_in, monkeypatch):
    from app.api.middleware import tenant_context

    monkeypatch.setattr(tenant_context, "load_session_user", _time_out)
    assert signed_in.get(SIGNED_IN_ONLY, headers={"Accept": "application/json"}).status_code == 503


def test_an_assistant_request_whose_token_lookup_times_out_answers_503(timing_out_app, monkeypatch):
    from app.features.mcp_oauth.services import bearer_auth
    from app.features.mcp_oauth.services.bearer_auth import ACCESS_PREFIX

    monkeypatch.setattr(bearer_auth, "authenticate", _time_out)
    response = timing_out_app.test_client().get(
        "/api/core/processes",
        headers={"Authorization": f"Bearer {ACCESS_PREFIX}not-a-real-token"},
        base_url="https://localhost",
    )
    assert response.status_code == 503, response.data


def test_a_signed_in_page_that_hits_the_limit_still_renders_its_error_page(signed_in, monkeypatch):
    """The error page is rendered after Postgres aborted the transaction; it must not query inside it."""
    _allow_test_routes(monkeypatch)
    response = signed_in.get("/test-only/stalls", headers={"Accept": "text/html"})
    assert response.status_code == 503
    assert "took too long on our side" in response.get_data(as_text=True)


def test_a_signed_in_api_read_that_hits_the_limit_answers_503(signed_in, monkeypatch):
    _allow_test_routes(monkeypatch)
    response = signed_in.get("/api/test-only/stalls", headers={"Accept": "application/json"})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
