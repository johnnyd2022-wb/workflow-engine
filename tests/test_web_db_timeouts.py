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


class _DriverError(Exception):
    def __init__(self, pgcode: str):
        super().__init__(pgcode)
        self.pgcode = pgcode


@pytest.fixture
def timing_out_app():
    from app.api.app_factory import create_app
    from app.core.db import db_session

    app = create_app()
    app.config["TESTING"] = True

    def stalls():
        # The same failure the web limit produces, without changing this process's role.
        db_session.execute(text("SET LOCAL statement_timeout = 50"))
        db_session.execute(text("SELECT pg_sleep(1)"))
        return "never"

    def broken():
        # An OperationalError that is not a time limit (a dropped connection).
        raise OperationalError("SELECT 1", {}, _DriverError("08006"))

    app.add_url_rule("/api/test-only/stalls", "test_only_stalls", stalls)
    app.add_url_rule("/test-only/stalls", "test_only_stalls_page", stalls)
    app.add_url_rule("/api/test-only/broken", "test_only_broken", broken)
    return app


def test_a_request_that_hits_the_limit_answers_503_with_a_reference(timing_out_app):
    response = timing_out_app.test_client().get("/api/test-only/stalls", base_url="https://localhost")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    body = response.get_json()
    assert "Nothing was saved" in body["error"] and body["reference"]


def test_a_page_that_hits_the_limit_says_so_in_words(timing_out_app):
    response = timing_out_app.test_client().get(
        "/test-only/stalls", headers={"Accept": "text/html"}, base_url="https://localhost"
    )
    assert response.status_code == 503
    assert "busy right now" in response.get_data(as_text=True)


def test_other_database_errors_are_not_disguised_as_busy(timing_out_app):
    assert not is_time_limit_error(OperationalError("x", {}, _DriverError("08006")))
    assert is_time_limit_error(OperationalError("x", {}, _DriverError("55P03")))  # lock wait
    with pytest.raises(OperationalError):
        timing_out_app.test_client().get("/api/test-only/broken", base_url="https://localhost")
