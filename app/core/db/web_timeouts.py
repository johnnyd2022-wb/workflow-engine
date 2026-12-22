"""Database time limits for web requests (WB GOLIVE-HARDENING, statement-timeout).

A slow or blocked query used to hold a request thread and a pooled connection until gunicorn's own
60-second timeout killed the whole worker, taking every other request on it down too. Web processes
(gunicorn in the test and production images, and ``workflow start``/``serve`` locally) now open their
connections with Postgres limits:

- ``statement_timeout``: one statement may run ``[database] web_statement_timeout_ms`` (30 s);
- ``lock_timeout``: a wait for a row or table lock may last ``web_lock_timeout_ms`` (10 s);
- ``idle_in_transaction_session_timeout``: ``web_idle_in_transaction_timeout_ms`` (120 s). This is longer
  than gunicorn's timeout, so it never cuts a live request short; it ends sessions a crashed request
  left open inside a transaction, still holding its locks.

0 turns a limit off. The limits ride on the connection's startup ``options``, so they cost no query.
Processes that do not declare themselves web (the Xero sync worker, the CLI, migrations, backups,
pytest) get no limits. A request that hits one answers 503 with a reference (app/api/error_pages.py).
"""

from __future__ import annotations

import os

from sqlalchemy import event

PROCESS_ROLE_ENV = "BIZE_PROCESS_ROLE"
WEB_ROLE = "web"

# (ini setting under [database], Postgres parameter, default in milliseconds)
_LIMITS = (
    ("web_statement_timeout_ms", "statement_timeout", 30_000),
    ("web_lock_timeout_ms", "lock_timeout", 10_000),
    ("web_idle_in_transaction_timeout_ms", "idle_in_transaction_session_timeout", 120_000),
)

# SQLSTATEs Postgres raises when one of these limits ends a statement.
QUERY_CANCELED = "57014"
LOCK_NOT_AVAILABLE = "55P03"
TIME_LIMIT_SQLSTATES = frozenset({QUERY_CANCELED, LOCK_NOT_AVAILABLE})


def mark_web_process() -> None:
    """Declare this process a web server: connections it opens from now on carry the web limits."""
    os.environ[PROCESS_ROLE_ENV] = WEB_ROLE


def is_web_process() -> bool:
    return os.environ.get(PROCESS_ROLE_ENV) == WEB_ROLE


def web_connection_options(cfg) -> str:
    """The libpq ``options`` string for a web connection, e.g. ``-c statement_timeout=30000 ...``."""
    parts = []
    for setting, parameter, default in _LIMITS:
        milliseconds = cfg.getint("database", setting, fallback=default)
        if milliseconds > 0:
            parts.append(f"-c {parameter}={milliseconds}")
    return " ".join(parts)


def register_web_timeouts(engine, cfg) -> None:
    """Add the web limits to every new connection a web process opens (decided per connection)."""

    @event.listens_for(engine, "do_connect")
    def _web_limits(dialect, connection_record, cargs, cparams):
        if not is_web_process():
            return None
        options = web_connection_options(cfg)
        if options:
            existing = cparams.get("options")
            cparams["options"] = f"{existing} {options}" if existing else options
        return None


def is_time_limit_error(error: BaseException) -> bool:
    """True for a SQLAlchemy error whose driver error is a statement or lock time limit."""
    return getattr(getattr(error, "orig", None), "pgcode", None) in TIME_LIMIT_SQLSTATES
