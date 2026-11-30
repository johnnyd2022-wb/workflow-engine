#!/usr/bin/env python3
"""Guarded ``EXPLAIN (ANALYZE, BUFFERS)`` for one profiled fingerprint (PERF-SQLPROF-DETECT, assessment 3c).

A developer tool for looking at a hotspot the detector found. It never runs in CI. ``ANALYZE`` executes the
statement, so every guard below refuses before anything reaches the server:

1. **Read-only shapes only.** The normalised text must start with ``SELECT`` or ``WITH``. It may not contain
   ``FOR UPDATE`` / ``FOR SHARE`` / ``FOR [NO] KEY ...``, ``SELECT ... INTO``, a data-modifying CTE
   (``INSERT`` / ``UPDATE`` / ``DELETE`` / ``MERGE``), a second statement, or a function with side effects
   (advisory locks, ``set_config``, ``nextval``/``setval``, ``pg_sleep``, ``dblink``, ...). It may not be
   truncated by the profiler.
2. **Private ``_<worker>`` databases only.** The connection's database must be
   ``workflow-engine-test_<worker>`` for the ``--worker`` given, and must carry the SQL sweep's mark (a
   database the sweep created and seeded). The shared ``workflow-engine-test`` and anything else are refused.
3. **Parameters re-bound from the synthetic seed only.** Every ``?`` is bound to a :class:`SeedValue`, and
   only :class:`SeedPool` makes those, by reading rows from that same private database (the sweep's fixture
   org plus its synthetic ``seed_rows``). A literal typed by the caller is refused. ``LIMIT ?`` / ``OFFSET ?``
   are not data and bind to 100 / 0.
4. **Read-only transaction with a timeout.** ``BEGIN READ ONLY``, ``SET LOCAL statement_timeout = '2s'``, a
   check that ``transaction_read_only`` is on, the ``EXPLAIN``, then always ``ROLLBACK``.

Use (after ``uv run workflow perf sweep --keep-db``, which leaves the private DB and prints its name):

    env -u ENVIRONMENT uv run python scripts/sql_explain.py --worker <worker> --fingerprint <16 hex> \\
        --bind organisations.id --bind inventory_items.id

``--bind table.column`` names, in order, which seed column each ``?`` takes its value from (sampled with
``org_id`` = the seed org, so the value belongs to the synthetic tenant). The plan is printed as JSON.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

STATEMENT_TIMEOUT = "2s"
SEED_ORG_PREFIX = "Perf Cache Synthetic x"  # scripts/perf_cache_baseline.py seed()
SHARED_DB = "workflow-engine-test"
NORMALIZED_MAX_CHARS = 4000  # app/observability/sql_profile.py truncates normalised text here
LIMIT_VALUE, OFFSET_VALUE = 100, 0

_WORKER_RE = re.compile(r"[a-z0-9_]{3,32}")
_IDENT_RE = re.compile(r"[a-z_][a-z0-9_]*")
_QUOTED_RE = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_LOCKING_RE = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?(?:UPDATE|SHARE|KEY\s+SHARE)\b", re.I)
_WRITE_RE = re.compile(r"\b(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|COPY|CREATE|ALTER|DROP|GRANT|REVOKE|CALL|DO)\b", re.I)
_INTO_RE = re.compile(r"\bINTO\b", re.I)
_SIDE_EFFECT_RE = re.compile(
    r"\b(?:pg_advisory\w*|pg_try_advisory\w*|set_config|nextval|setval|pg_sleep\w*|dblink\w*|pg_terminate_backend|"
    r"pg_cancel_backend|pg_reload_conf|lo_\w+|pg_notify|txid_current|pg_current_xact_id)\s*\(",
    re.I,
)
_PLACEHOLDER_RE = re.compile(r"\(\?\.\.\.\)|\?")
_LIMIT_OFFSET_RE = re.compile(r"\b(LIMIT|OFFSET)\s+\?(?!\.\.\.)", re.I)


class GuardError(ValueError):
    """A guard refused: nothing was sent to the server."""


# --------------------------------------------------------------------------------------
# Guard 1: the statement
# --------------------------------------------------------------------------------------


def check_statement(normalized: str) -> str:
    """Return the statement if it is a single read-only SELECT / WITH ... SELECT; raise GuardError otherwise."""
    if not normalized or not normalized.strip():
        raise GuardError("empty statement")
    if len(normalized) >= NORMALIZED_MAX_CHARS:
        raise GuardError("the profiler truncated this statement: its text is not the statement that ran")
    bare = _QUOTED_RE.sub("''", _COMMENT_RE.sub(" ", normalized)).strip().rstrip(";").strip()
    if ";" in bare:
        raise GuardError("more than one statement")
    head = bare.split(None, 1)[0].upper() if bare else ""
    if head not in ("SELECT", "WITH"):
        raise GuardError(f"only SELECT or WITH ... SELECT may be explained, not {head or '?'}")
    if _LOCKING_RE.search(bare):
        raise GuardError("row-locking clause (FOR UPDATE / FOR SHARE)")
    if _WRITE_RE.search(bare):
        raise GuardError("data-modifying or DDL keyword (a writing CTE, or not a plain query)")
    if _INTO_RE.search(bare):
        raise GuardError("SELECT ... INTO creates a table")
    if _SIDE_EFFECT_RE.search(bare):
        raise GuardError("calls a function with side effects (locks, settings, sequences, sleeps, links)")
    return normalized.strip().rstrip(";")


# --------------------------------------------------------------------------------------
# Guard 2: the database
# --------------------------------------------------------------------------------------


def check_database_name(dbname: str, worker: str) -> None:
    """The name half of :func:`check_database`, checked before anything connects."""
    if not _WORKER_RE.fullmatch(worker or "") or re.fullmatch(r"gw\d+", worker or ""):
        raise GuardError(f"--worker {worker!r} is not a sweep worker name")
    if dbname == SHARED_DB or dbname != f"{SHARED_DB}_{worker}":
        raise GuardError(f"database {dbname!r} is not the private copy {SHARED_DB}_{worker}")


def check_database(dbname: str, worker: str, comment: str | None) -> None:
    """Refuse anything but the sweep's own private ``workflow-engine-test_<worker>`` copy."""
    from sql_sweep import SWEEP_DB_MARK  # noqa: PLC0415

    check_database_name(dbname, worker)
    if comment != SWEEP_DB_MARK:
        raise GuardError(f"database {dbname!r} was not created by the SQL sweep, so it holds no synthetic seed")


def check_environment() -> None:
    if os.environ.get("GITLAB_CI") == "true" or os.environ.get("CI"):
        raise GuardError("a developer tool: never run in CI")
    env = os.environ.get("ENVIRONMENT", "")
    if env and env != "local":
        raise GuardError(f"ENVIRONMENT={env!r}: run locally with ENVIRONMENT unset")


# --------------------------------------------------------------------------------------
# Guard 3: parameters from the synthetic seed only
# --------------------------------------------------------------------------------------

_POOL_TOKEN = object()


@dataclass(frozen=True)
class SeedValue:
    """A value read from the private DB's seed. Only :class:`SeedPool` can make one."""

    value: Any
    source: str
    dbname: str
    _token: object = field(repr=False, compare=False, default=None)

    def __post_init__(self) -> None:
        if self._token is not _POOL_TOKEN:
            raise GuardError("parameters come from the synthetic seed only (use SeedPool.pick)")


class SeedPool:
    """Samples bind values from the seeded org of one private database."""

    def __init__(self, conn, dbname: str) -> None:
        self.conn = conn
        self.dbname = dbname
        self.org_id = self._seed_org()

    def _seed_org(self) -> Any:
        """The newest synthetic tenant made by the sweep's seeder (``perf_cache_baseline.seed``, by its name).

        The pages suite deletes its own signed-in org at teardown, so a kept sweep DB has no seed left until
        ``--seed`` makes one. Any other org (a fixture, a real-looking name) is never a source of values.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM organisations WHERE name LIKE %s ORDER BY created_at DESC, id LIMIT 1",
                (SEED_ORG_PREFIX + "%",),
            )
            row = cur.fetchone()
        self.conn.rollback()
        if row is None:
            raise GuardError("no synthetic seed in this database: run with --seed 1 (or 10) to make one")
        return row[0]

    def pick(self, ref: str) -> SeedValue:
        """One value of ``table.column`` from the seed org's rows (``organisations.id`` is the org itself)."""
        table, _, column = ref.partition(".")
        if not (_IDENT_RE.fullmatch(table) and _IDENT_RE.fullmatch(column)):
            raise GuardError(f"--bind {ref!r} must be table.column")
        from psycopg2 import sql  # noqa: PLC0415

        with self.conn.cursor() as cur:
            if table == "organisations":
                query = sql.SQL("SELECT {} FROM organisations WHERE id = %s").format(sql.Identifier(column))
            else:
                query = sql.SQL("SELECT {} FROM {} WHERE org_id = %s AND {} IS NOT NULL LIMIT 1").format(
                    sql.Identifier(column), sql.Identifier(table), sql.Identifier(column)
                )
            cur.execute(query, (self.org_id,))
            row = cur.fetchone()
        self.conn.rollback()
        if row is None:
            raise GuardError(f"the seed has no {ref} for its org")
        return SeedValue(row[0], ref, self.dbname, _POOL_TOKEN)


def bind(normalized: str, values: list[SeedValue], dbname: str) -> tuple[str, list[Any]]:
    """psycopg2 SQL and parameters for ``normalized`` with ``values`` in ``?`` order."""
    text = _LIMIT_OFFSET_RE.sub(
        lambda m: f"{m[1]} {LIMIT_VALUE if m[1].upper() == 'LIMIT' else OFFSET_VALUE}", normalized
    )
    text = text.replace("%", "%%")
    slots = _PLACEHOLDER_RE.findall(text)
    if len(slots) != len(values):
        raise GuardError(f"{len(slots)} parameter(s) in the statement, {len(values)} --bind value(s) given")
    params: list[Any] = []
    for slot, value in zip(slots, values, strict=True):
        if not isinstance(value, SeedValue) or value._token is not _POOL_TOKEN:
            raise GuardError("parameters come from the synthetic seed only (use SeedPool.pick)")
        if value.dbname != dbname:
            raise GuardError(f"{value.source} was sampled from another database")
        params.append((value.value,) if slot == "(?...)" else value.value)
    return _PLACEHOLDER_RE.sub(lambda m: "%s", text), params


# --------------------------------------------------------------------------------------
# Guard 4: the transaction
# --------------------------------------------------------------------------------------


def explain(conn, normalized: str, values: list[SeedValue], *, dbname: str, worker: str, comment: str | None):
    """Every guard, then ``EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`` in a read-only, rolled-back transaction."""
    check_environment()
    statement = check_statement(normalized)
    check_database(dbname, worker, comment)
    query, params = bind(statement, values, dbname)
    if not conn.autocommit:
        conn.rollback()  # close any implicit transaction (catalog reads) so autocommit can be set
    conn.autocommit = True  # so BEGIN READ ONLY below is the transaction, not a nested no-op
    with conn.cursor() as cur:
        cur.execute("BEGIN READ ONLY")
        try:
            cur.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
            cur.execute("SHOW transaction_read_only")
            if cur.fetchone()[0] != "on":
                raise GuardError("the transaction is not read-only")
            cur.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query, params)
            return cur.fetchone()[0]
        finally:
            cur.execute("ROLLBACK")


def _db_comment(conn, dbname: str) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = %s", (dbname,))
        row = cur.fetchone()
    return row[0] if row else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--worker", required=True, help="the sweep's private DB suffix (printed by --keep-db)")
    ap.add_argument("--fingerprint", required=True, help="16-hex fingerprint from the detection report")
    ap.add_argument("--bind", action="append", default=[], help="table.column for each ?, in order")
    ap.add_argument(
        "--seed",
        type=int,
        default=0,
        help="first add a synthetic tenant at this scale with the sweep's seeder (perf_cache_baseline.seed)",
    )
    args = ap.parse_args(argv)
    try:
        check_environment()
        expected = f"{SHARED_DB}_{args.worker}"
        os.environ["PYTEST_XDIST_WORKER"] = args.worker
        import psycopg2  # noqa: PLC0415

        import metrics_db  # noqa: PLC0415
        from app.utils.config_loader import config  # noqa: PLC0415

        with metrics_db.session() as mconn, mconn.cursor() as cur:
            cur.execute("SELECT normalized FROM sql_fingerprints WHERE fingerprint = %s", (args.fingerprint,))
            row = cur.fetchone()
        if row is None:
            raise GuardError(f"unknown fingerprint {args.fingerprint}")
        normalized = row[0]
        check_statement(normalized)  # refuse before connecting to anything
        dbname = config.db_name
        if dbname != expected:
            raise GuardError(f"config resolved {dbname!r}, expected {expected!r}")
        check_database_name(dbname, args.worker)  # before connecting to anything
        try:
            conn = psycopg2.connect(
                host=config.db_host,
                port=config.db_port,
                user=config.db_user,
                password=config.db_password,
                dbname=dbname,
            )
        except psycopg2.OperationalError as exc:
            raise GuardError(f"cannot open {dbname!r} (kept by `workflow perf sweep --keep-db`?): {exc}") from exc
        try:
            check_database(dbname, args.worker, _db_comment(conn, dbname))
            if args.seed:
                from scripts.perf_cache_baseline import seed  # noqa: PLC0415 -- the sweep's own seeder

                seed(args.seed)  # writes through the app's engine, i.e. into this same private DB
            pool = SeedPool(conn, dbname)
            values = [pool.pick(ref) for ref in args.bind]
            plan = explain(
                conn, normalized, values, dbname=dbname, worker=args.worker, comment=_db_comment(conn, dbname)
            )
        finally:
            conn.close()
    except GuardError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(plan, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
