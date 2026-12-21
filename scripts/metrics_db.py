#!/usr/bin/env python3
"""Biz-E development metrics database: connection, storage helpers and admin CLI.

Skill-run ledger and perf results used to live in repo files (.agents/metrics/*.jsonl,
.agents/reports/perf/last-run.json) that every MR rewrote, so they conflicted constantly.
They now live in the `bize_dev` database on the Terraform state-db container
(terraform/compose.yml), schema `metrics`, created from metrics_db/schema.sql.

Connection, in order:
  1. $BIZE_METRICS_HOST / _PORT / _DB / _USER / _PASSWORD  (CI: project CI/CD variables;
     job containers reach the host-published port as host.docker.internal:8402)
  2. KeePassXC entry workflow-engine/bize-dev-db-rw on 127.0.0.1:8402, only when
     $KEEPASS_PASSWORD is set -- an unattended skill must never block on a password prompt.
Skill ledger writes use a local spool when the database is unavailable. Regular
performance budget runs report unavailable storage and still enforce their test budgets.
Opt-in browser audits report a storage failure when they cannot record their samples.

Admin (local only, drives the container via `docker exec`; needs $KEEPASS_PASSWORD):
    python3 scripts/metrics_db.py setup            # create db + roles + schema + grants
    python3 scripts/metrics_db.py migrate          # re-apply schema.sql + grants.sql
    python3 scripts/metrics_db.py status           # connectivity + row counts
    python3 scripts/metrics_db.py check            # CI: exit 0 if reachable-and-sane, or skipped
    python3 scripts/metrics_db.py prune --dry-run  # sql_profile retention: main 180 days, other runs 30
    python3 scripts/metrics_db.py import-legacy    # load the old JSONL / last-run.json files
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from math import ceil
from pathlib import Path
from statistics import median
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_SQL = REPO_ROOT / "metrics_db" / "schema.sql"
GRANTS_SQL = REPO_ROOT / "metrics_db" / "grants.sql"

CONTAINER = "workflow-engine-terraform-state-db-1"
DATABASE = "bize_dev"
SCHEMA = "metrics"
ADMIN_ROLE = "bize_dev_admin"
RW_ROLE = "bize_dev_rw"
ADMIN_ENTRY = "workflow-engine/bize-dev-db-admin"
RW_ENTRY = "workflow-engine/bize-dev-db-rw"
LOCAL_HOST, LOCAL_PORT = "127.0.0.1", "8402"
CONNECT_TIMEOUT_S = 3


class MetricsDBUnavailableError(RuntimeError):
    """No credentials, driver or server -- callers degrade (spool / skip), never crash."""


class IndicatorConflictError(RuntimeError):
    """An existing report/metric pair has different data; preserve the original row."""


# --------------------------------------------------------------------------------------
# Credentials and connection
# --------------------------------------------------------------------------------------


def _keepass_password(entry: str) -> str | None:
    """The entry's Password field, but only without prompting: needs $KEEPASS_PASSWORD."""
    if not os.environ.get("KEEPASS_PASSWORD") or not shutil.which("keepassxc-cli"):
        return None
    sys.path.insert(0, str(REPO_ROOT / "terraform"))
    try:
        from tf import Secrets  # noqa: PLC0415

        return Secrets().read(entry, "Password")
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return None
    finally:
        sys.path.pop(0)


def connection_params() -> dict[str, str]:
    env = os.environ
    if env.get("BIZE_METRICS_PASSWORD"):
        return {
            "host": env.get("BIZE_METRICS_HOST", LOCAL_HOST),
            "port": env.get("BIZE_METRICS_PORT", LOCAL_PORT),
            "dbname": env.get("BIZE_METRICS_DB", DATABASE),
            "user": env.get("BIZE_METRICS_USER", RW_ROLE),
            "password": env["BIZE_METRICS_PASSWORD"],
        }
    password = _keepass_password(RW_ENTRY)
    if password is None:
        raise MetricsDBUnavailableError("no BIZE_METRICS_PASSWORD and KeePassXC is not unlocked ($KEEPASS_PASSWORD)")
    return {"host": LOCAL_HOST, "port": LOCAL_PORT, "dbname": DATABASE, "user": RW_ROLE, "password": password}


def connect():
    """A psycopg2 connection with search_path set, or MetricsDBUnavailableError."""
    try:
        import psycopg2  # noqa: PLC0415
    except ImportError as e:
        raise MetricsDBUnavailableError("psycopg2 is not installed (uv sync --extra dev)") from e
    params = connection_params()
    schema = os.environ.get("BIZE_METRICS_SCHEMA", SCHEMA)
    try:
        return psycopg2.connect(
            connect_timeout=CONNECT_TIMEOUT_S,
            options=f"-c search_path={schema} -c statement_timeout=15000",
            **params,
        )
    except psycopg2.OperationalError as e:
        # Deliberately not echoing e: libpq errors can carry the host/user, never the password,
        # but there is nothing useful to add beyond "unreachable".
        raise MetricsDBUnavailableError(f"cannot reach {params['host']}:{params['port']}/{params['dbname']}") from e


@contextlib.contextmanager
def session() -> Iterator[Any]:
    conn = connect()
    try:
        with conn:  # commit on success, roll back on error
            yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------------------
# Spool: where writes wait while the DB is unreachable
# --------------------------------------------------------------------------------------


def spool_path() -> Path:
    override = os.environ.get("BIZE_METRICS_SPOOL")
    return Path(override) if override else Path.home() / ".local" / "state" / "bize-metrics" / "spool.jsonl"


def indicator_spool_path() -> Path:
    """Separate spool so older worktrees never read an indicator kind they do not know."""
    base = spool_path()
    return base.with_name(f"{base.name}.indicators")


def spool_append(kind: str, record: dict[str, Any], *, path: Path | None = None) -> None:
    path = path or spool_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": kind, "record": record}, sort_keys=True) + "\n")


def spool_read(*, path: Path | None = None) -> list[dict[str, Any]]:
    path = path or spool_path()
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            with contextlib.suppress(json.JSONDecodeError):
                out.append(json.loads(line))
    return out


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _adopt_orphaned_claims(path: Path) -> None:
    """Return a dead flusher's claimed lines to the spool.

    A flush that dies between claiming the spool and unlinking its claim leaves
    `spool.jsonl.<pid>.<ns>.flushing` behind, which nothing else would read. A claim whose pid
    is gone is renamed to this process's own name first (only one adopter wins the rename),
    then appended back. Re-inserting lines that did reach the DB is safe: inserts are idempotent."""
    for orphan in path.parent.glob(f"{path.name}.*.flushing"):
        parts = orphan.name[len(path.name) + 1 :].split(".")
        if len(parts) != 3 or not parts[0].isdigit() or _pid_alive(int(parts[0])):
            continue
        mine = orphan.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.adopting")
        try:
            os.replace(orphan, mine)
        except FileNotFoundError:
            continue  # another flusher adopted it
        with path.open("a", encoding="utf-8") as fh:
            fh.write(mine.read_text(encoding="utf-8"))
        mine.unlink(missing_ok=True)


def spool_flush(conn, *, path: Path | None = None) -> int:
    """Insert spooled records (idempotent via the identity indexes), then drop them.

    Several agents append to the spool. Claim it first by renaming it to a private name, so a
    line appended between the read and the unlink lands in a fresh spool instead of being
    deleted unflushed. A failed insert puts the claimed lines back for the next flush."""
    path = path or spool_path()
    _adopt_orphaned_claims(path)
    claimed = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.flushing")
    try:
        os.replace(path, claimed)
    except FileNotFoundError:
        return 0
    entries = []
    for line in claimed.read_text(encoding="utf-8").splitlines():
        if line.strip():
            with contextlib.suppress(json.JSONDecodeError):
                entries.append(json.loads(line))
    rejected: list[dict[str, Any]] = []
    try:
        for entry in entries:
            try:
                _insert(conn, entry["kind"], entry["record"])
            except IndicatorConflictError:
                if entry["kind"] != "indicator":
                    raise
                rejected.append(entry)
        if rejected:
            rejected_path = path.with_name(f"{path.name}.rejected")
            with rejected_path.open("a", encoding="utf-8") as fh:
                for entry in rejected:
                    fh.write(json.dumps(entry, sort_keys=True) + "\n")
            print(
                f"WARNING: {len(rejected)} conflicting indicator observations quarantined to {rejected_path}",
                file=sys.stderr,
            )
    except Exception:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(claimed.read_text(encoding="utf-8"))
        claimed.unlink(missing_ok=True)
        raise
    claimed.unlink(missing_ok=True)
    return len(entries) - len(rejected)


# --------------------------------------------------------------------------------------
# Provenance: tie every row to the commit / MR / pipeline that produced it
# --------------------------------------------------------------------------------------


def _git(*args: str) -> str | None:
    try:
        out = subprocess.run(["git", *args], capture_output=True, text=True, cwd=REPO_ROOT, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def _int_env(name: str) -> int | None:
    value = os.environ.get(name, "")
    return int(value) if value.isdecimal() else None


def provenance() -> dict[str, Any]:
    env = os.environ
    branch = env.get("CI_COMMIT_REF_NAME") or _git("rev-parse", "--abbrev-ref", "HEAD")
    is_ci = env.get("GITLAB_CI") == "true"
    default_branch = env.get("CI_DEFAULT_BRANCH", "main")
    return {
        "commit_sha": env.get("CI_COMMIT_SHA") or _git("rev-parse", "HEAD"),
        "branch": branch,
        "is_main": bool(is_ci and branch == default_branch and not env.get("CI_MERGE_REQUEST_IID")),
        "mr_iid": _int_env("CI_MERGE_REQUEST_IID"),
        "pipeline_id": _int_env("CI_PIPELINE_ID"),
        "job_id": _int_env("CI_JOB_ID"),
        "source": "ci" if is_ci else "local",
    }


# --------------------------------------------------------------------------------------
# Skill ledger
# --------------------------------------------------------------------------------------

_RUN_COLS = ("ts", "skill", "run_type", "scope", "findings", "verdict", "ref", "duration_s", "notes")
_RUN_PROV = ("commit_sha", "mr_iid", "pipeline_id")
_OUTCOME_COLS = ("ts", "ref", "outcome", "skill", "notes")
_INDICATOR_COLS = (
    "scope_key",
    "report_path",
    "metric_key",
    "measured_on",
    "period_start",
    "period_end",
    "value",
    "lower_bound",
    "upper_bound",
    "unit",
    "geography",
    "segment",
    "source_ref",
    "source_published_on",
    "confidence",
    "method",
    "refresh_cadence",
    "threshold_operator",
    "threshold_value",
)


_INSERT_SQL = {
    "run": (
        "INSERT INTO skill_runs (ts, skill, run_type, scope, findings, verdict, ref, duration_s, notes, "
        "commit_sha, mr_iid, pipeline_id) VALUES (COALESCE(%s, now()), %s, %s, %s, COALESCE(%s, 0), %s, %s, "
        "%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING"
    ),
    "outcome": (
        "INSERT INTO skill_outcomes (ts, ref, outcome, skill, notes) "
        "VALUES (COALESCE(%s, now()), %s, %s, %s, %s) ON CONFLICT DO NOTHING"
    ),
    "indicator": (
        "INSERT INTO market_indicators (" + ", ".join(_INDICATOR_COLS) + ") "
        "VALUES (" + ", ".join(["%s"] * len(_INDICATOR_COLS)) + ") ON CONFLICT DO NOTHING RETURNING id"
    ),
}
_SELECT_SQL = {
    "run": "SELECT ts, skill, run_type, scope, findings, verdict, ref, duration_s, notes FROM skill_runs ORDER BY ts, id",
    "outcome": "SELECT ts, ref, outcome, skill, notes FROM skill_outcomes ORDER BY ts, id",
    "indicator": "SELECT " + ", ".join(_INDICATOR_COLS) + " FROM market_indicators ORDER BY measured_on, id",
}


_INDICATOR_NUMBERS = {"value", "lower_bound", "upper_bound", "threshold_value"}
_INDICATOR_DATES = {"measured_on", "period_start", "period_end", "source_published_on"}


def _indicator_normalized(field: str, value: Any) -> Any:
    if value is None:
        return None
    if field in _INDICATOR_NUMBERS:
        return Decimal(str(value))
    if field in _INDICATOR_DATES:
        return date.fromisoformat(str(value))
    return value


def _insert(conn, kind: str, record: dict[str, Any]) -> str | None:
    cols = {"run": _RUN_COLS + _RUN_PROV, "outcome": _OUTCOME_COLS, "indicator": _INDICATOR_COLS}[kind]
    with conn.cursor() as cur:
        cur.execute(_INSERT_SQL[kind], [record.get(c) for c in cols])
        if kind != "indicator":
            return None
        if cur.fetchone() is not None:
            return "inserted"
        cur.execute(
            "SELECT scope_key, report_path, metric_key, measured_on, period_start, period_end, "
            "value, lower_bound, upper_bound, unit, geography, segment, source_ref, "
            "source_published_on, confidence, method, refresh_cadence, threshold_operator, "
            "threshold_value FROM market_indicators WHERE report_path = %s AND metric_key = %s",
            (record["report_path"], record["metric_key"]),
        )
        existing = cur.fetchone()
        if existing is None:
            raise IndicatorConflictError("indicator insert conflicted with an unexpected constraint")
        differing = [
            field
            for field, old in zip(cols, existing, strict=True)
            if _indicator_normalized(field, old) != _indicator_normalized(field, record.get(field))
        ]
        if differing:
            raise IndicatorConflictError(
                f"{record['metric_key']} already recorded for {record['report_path']} with different "
                f"fields ({', '.join(differing)}); use a new dated report"
            )
        return "already-present"


def store(kind: str, record: dict[str, Any]) -> str:
    """Insert a record; indicators distinguish inserted, already-present and spooled."""
    if kind == "run":
        prov = provenance()
        record = {**{k: prov[k] for k in _RUN_PROV}, **record}
    path = indicator_spool_path() if kind == "indicator" else spool_path()
    try:
        with session() as conn:
            spool_flush(conn, path=path)
        with session() as conn:
            result = _insert(conn, kind, record)
        return result or "db"
    except MetricsDBUnavailableError:
        spool_append(kind, record, path=path)
        return "spooled"


def _iso(value: Any) -> Any:
    return value.astimezone(UTC).isoformat(timespec="seconds") if isinstance(value, datetime) else value


def fetch(kind: str) -> list[dict[str, Any]]:
    """All runs or outcomes in append order, plus anything still spooled locally. Raises
    MetricsDBUnavailableError when the DB is down -- the caller decides how to degrade."""
    cols = {"run": _RUN_COLS, "outcome": _OUTCOME_COLS, "indicator": _INDICATOR_COLS}[kind]
    with session() as conn:
        spool_flush(conn, path=indicator_spool_path() if kind == "indicator" else spool_path())
        with conn.cursor() as cur:
            cur.execute(_SELECT_SQL[kind])
            return [{c: _iso(v) for c, v in zip(cols, row, strict=True)} for row in cur.fetchall()]


def market_indicator_history(scope_key: str) -> list[dict[str, Any]]:
    """All dated observations for one market scope, flushing any pending spool first."""
    with session() as conn:
        spool_flush(conn, path=indicator_spool_path())
        with conn.cursor() as cur:
            cur.execute(
                "SELECT scope_key, report_path, metric_key, measured_on, period_start, period_end, "
                "value, lower_bound, upper_bound, unit, geography, segment, source_ref, "
                "source_published_on, confidence, method, refresh_cadence, threshold_operator, "
                "threshold_value FROM market_indicators WHERE scope_key = %s ORDER BY measured_on, id",
                (scope_key,),
            )
            return [{c: _iso(v) for c, v in zip(_INDICATOR_COLS, row, strict=True)} for row in cur.fetchall()]


# --------------------------------------------------------------------------------------
# Perf results
# --------------------------------------------------------------------------------------


def record_perf(results: list[dict[str, Any]], *, sql_profile: dict[str, Any] | None = None) -> str:
    """Store one perf run (the list perf tests build: route/kind/metrics/over_*).

    ``sql_profile`` is an ``app.observability.sql_profile.snapshot()``; its per-fingerprint rows hang off the
    same run. They are written under a savepoint, so a database whose schema predates PERF-SQLPROF-CORE
    (no ``sql_profile`` table yet) still records the perf results and reports ``db (sql_profile skipped)``.
    """
    prov = provenance()
    rows = []
    for r in results:
        for metric, value in r["metrics"].items():
            if value is None:
                continue
            flagged = lambda lst, m=metric: any(item.startswith(f"{m}=") for item in lst)  # noqa: E731
            rows.append(
                (r["route"], r["kind"], metric, float(value), flagged(r["over_budget"]), flagged(r["over_ceiling"]))
            )
    # Built before anything is written: a malformed snapshot raises here, never mid-transaction.
    profile_rows = sql_profile_rows(sql_profile) if sql_profile and sql_profile.get("scopes") else None
    try:
        with session() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO perf_runs (commit_sha, branch, is_main, mr_iid, pipeline_id, job_id, source) "
                "VALUES (%(commit_sha)s, %(branch)s, %(is_main)s, %(mr_iid)s, %(pipeline_id)s, %(job_id)s, %(source)s) "
                "RETURNING id",
                prov,
            )
            run_id = cur.fetchone()[0]
            cur.executemany(
                "INSERT INTO perf_results (run_id, route, kind, metric, value, over_budget, over_ceiling) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                [(run_id, *row) for row in rows],
            )
            if profile_rows is None:
                return "db"
            import psycopg2  # noqa: PLC0415 -- connect() already proved it is installed
            from psycopg2 import errors  # noqa: PLC0415

            cur.execute("SAVEPOINT sql_profile")
            try:
                stored = _insert_sql_profile_rows(cur, run_id, *profile_rows)
            except (errors.UndefinedTable, errors.UndefinedColumn) as e:
                cur.execute("ROLLBACK TO SAVEPOINT sql_profile")
                return f"db (sql_profile skipped: {type(e).__name__}; run metrics_db.py migrate)"
            except psycopg2.Error as e:
                # The perf results still count; the profile is the optional part of this run.
                cur.execute("ROLLBACK TO SAVEPOINT sql_profile")
                return f"db (sql_profile skipped: {type(e).__name__})"
            return f"db ({stored} sql_profile rows)"
    except MetricsDBUnavailableError:
        return "unavailable"


# --------------------------------------------------------------------------------------
# SQL profile (PERF-SQLPROF-CORE): aggregates from app/observability/sql_profile.py
# --------------------------------------------------------------------------------------

# A percentile is written only with enough samples behind it; below that it is noise.
PERCENTILE_MIN_SAMPLES = {50: 1, 90: 10, 95: 20, 99: 100}
SQL_PROFILE_KINDS = ("api", "page", "dag", "op")
RUN_CONTEXT_DEFAULTS = {
    "suite": "perf_budgets",
    "dataset": "fixture",
    "dataset_rows": None,
    "concurrency": 1,
    "cache_state": "absent",
    "db_transport": "tcp",
    "config": None,
}


def percentile(values: list[float], pct: int) -> float | None:
    """Nearest-rank percentile, or None when there are too few samples for it to mean anything."""
    if len(values) < PERCENTILE_MIN_SAMPLES.get(pct, 1) or not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-pct * len(ordered) // 100))  # ceil(pct/100 * n)
    return float(ordered[rank - 1])


def sql_profile_rows(snapshot: dict[str, Any]) -> tuple[list[tuple], list[tuple]]:
    """(fingerprint rows, per-(scope, fingerprint) rows) for a snapshot. Pure, so it is unit-tested."""
    normalized = snapshot.get("normalized", {})
    fingerprints: dict[str, str] = {}
    profile = []
    for scope, data in snapshot.get("scopes", {}).items():
        kind = data["kind"] if data["kind"] in SQL_PROFILE_KINDS else "op"
        for fp, stats in data.get("fingerprints", {}).items():
            text = normalized.get(fp)
            if not text:
                continue  # never invent a statement text; a row without one is skipped
            fingerprints[fp] = text
            durations = stats.get("durations_ms", [])
            profile.append(
                (
                    scope,
                    kind,
                    fp,
                    int(stats.get("scopes", 0)),
                    int(stats["calls"]),
                    int(stats.get("max_per_scope", 0)),
                    float(stats.get("total_ms", 0.0)),
                    percentile(durations, 50),
                    percentile(durations, 95),
                    max(durations) if durations else None,
                )
            )
    return sorted(fingerprints.items()), profile


def scope_metrics(data: dict[str, Any]) -> dict[str, float]:
    """perf_results metrics for one profiled scope (requests: http_p*; operations: op_p*)."""
    seen = max(int(data.get("scopes_seen", 0)), 1)
    durations = data.get("durations_ms", [])
    sql_durations = data.get("sql_durations_ms", [])
    prefix = "http" if data.get("kind") in ("api", "page") else "op"
    metrics: dict[str, float | None] = {
        "queries": float(data.get("max_per_scope", 0)),
        "sql_ms": percentile(sql_durations, 50),
        "pool_wait_ms": float(data.get("pool_wait_ms", 0.0)) / seen,
        "repeat_max": float(
            max((fp.get("max_per_scope", 0) for fp in data.get("fingerprints", {}).values()), default=0)
        ),
    }
    for pct in (50, 90, 95, 99):
        metrics[f"{prefix}_p{pct}_ms"] = percentile(durations, pct)
        metrics[f"sql_p{pct}_ms"] = percentile(sql_durations, pct)
    return {name: value for name, value in metrics.items() if value is not None}


def _insert_sql_profile(cur, run_id: int, snapshot: dict[str, Any]) -> int:
    return _insert_sql_profile_rows(cur, run_id, *sql_profile_rows(snapshot))


def _insert_sql_profile_rows(cur, run_id: int, fingerprints: list[tuple], profile: list[tuple]) -> int:
    cur.executemany(
        "INSERT INTO sql_fingerprints (fingerprint, normalized) VALUES (%s, %s) ON CONFLICT (fingerprint) DO NOTHING",
        fingerprints,
    )
    cur.executemany(
        "INSERT INTO sql_profile (run_id, scope, kind, fingerprint, scopes_seen, calls, max_per_scope, total_ms, "
        "p50_ms, p95_ms, max_ms) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        [(run_id, *row) for row in profile],
    )
    return len(profile)


def record_sql_profile(
    snapshot: dict[str, Any],
    *,
    run_provenance: dict[str, Any] | None = None,
    **context: Any,
) -> int:
    """Store a profiling run (sweep, DAG scale, load) with its run context; returns the perf_runs id.

    ``context`` sets the equivalence keys (suite, dataset, dataset_rows, concurrency, cache_state,
    db_transport, config); a run is only ever compared with runs that match them. ``suite`` is required
    and must not be ``perf_budgets``, which is test_perf_budgets' own and feeds the perf_baseline view.
    """
    unknown = set(context) - set(RUN_CONTEXT_DEFAULTS)
    if unknown:
        raise ValueError(f"unknown run context: {sorted(unknown)}")
    if not context.get("suite") or context["suite"] == "perf_budgets":
        raise ValueError("record_sql_profile needs its own suite name (perf_budgets belongs to test_perf_budgets)")
    run = {**RUN_CONTEXT_DEFAULTS, **context}
    for key in ("dataset_rows", "config"):
        run[key] = json.dumps(run[key]) if run[key] is not None else None
    prov = provenance() if run_provenance is None else run_provenance
    results = [
        (scope, data["kind"] if data["kind"] in SQL_PROFILE_KINDS else "op", metric, value)
        for scope, data in snapshot.get("scopes", {}).items()
        for metric, value in scope_metrics(data).items()
    ]
    with session() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO perf_runs (commit_sha, branch, is_main, mr_iid, pipeline_id, job_id, source, "
            "suite, dataset, dataset_rows, concurrency, cache_state, db_transport, config) "
            "VALUES (%(commit_sha)s, %(branch)s, %(is_main)s, %(mr_iid)s, %(pipeline_id)s, %(job_id)s, %(source)s, "
            "%(suite)s, %(dataset)s, %(dataset_rows)s::jsonb, %(concurrency)s, %(cache_state)s, %(db_transport)s, "
            "%(config)s::jsonb) RETURNING id",
            {**prov, **run},
        )
        run_id = cur.fetchone()[0]
        cur.executemany(
            "INSERT INTO perf_results (run_id, route, kind, metric, value) VALUES (%s, %s, %s, %s, %s)",
            [(run_id, *row) for row in results],
        )
        _insert_sql_profile(cur, run_id, snapshot)
    return run_id


# Retention (assessment 3a / founder brief section 3): sql_profile rows only. perf_runs and
# perf_results are small and kept; fingerprints are tiny and kept, which also means a prune can
# never race a writer that is about to reference one.
PRUNE_MAIN_DAYS = 180
PRUNE_OTHER_DAYS = 30


def prune_sql(*, main_days: int = PRUNE_MAIN_DAYS, other_days: int = PRUNE_OTHER_DAYS, dry_run: bool) -> str:
    """One statement returning (class, rows) for main and other runs; deletes them unless dry_run."""
    if main_days < 1 or other_days < 1:
        raise ValueError("retention windows must be at least one day")
    doomed = (
        "SELECT p.run_id, p.scope, p.fingerprint, r.is_main FROM metrics.sql_profile p "
        "JOIN metrics.perf_runs r ON r.id = p.run_id "
        f"WHERE (r.is_main AND r.measured_at < now() - make_interval(days => {int(main_days)})) "
        f"OR (NOT r.is_main AND r.measured_at < now() - make_interval(days => {int(other_days)}))"
    )
    if dry_run:
        affected = "SELECT is_main FROM doomed"
    else:
        affected = (
            "gone AS (DELETE FROM metrics.sql_profile p USING doomed d "
            "WHERE p.run_id = d.run_id AND p.scope = d.scope AND p.fingerprint = d.fingerprint "
            "RETURNING d.is_main)"
        )
    # A data-modifying CTE must sit at the top level, so both forms share one WITH.
    ctes = f"WITH doomed AS ({doomed})" + ("" if dry_run else f", {affected}")
    counted = affected if dry_run else "SELECT is_main FROM gone"
    return (
        f"{ctes} SELECT c.label, coalesce(t.n, 0) FROM (VALUES ('main', true), ('other', false)) AS c(label, is_main) "
        f"LEFT JOIN (SELECT is_main, count(*) AS n FROM ({counted}) s GROUP BY is_main) t USING (is_main) "
        "ORDER BY c.label"
    )


def record_page_load(
    samples: list[dict[str, Any]],
    *,
    label: str | None = None,
    run_provenance: dict[str, Any] | None = None,
) -> int:
    """Write a browser audit atomically, preserving each cold and warm navigation."""
    if not samples:
        raise ValueError("a page load run requires at least one sample")
    prov = provenance() if run_provenance is None else run_provenance
    rows = []
    for sample in samples:
        metrics = {key: value for key, value in sample.items() if key not in ("route", "cache", "sample")}
        rows.append((sample["route"], sample["cache"], sample["sample"], json.dumps(metrics)))
    with session() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO page_load_runs (commit_sha, branch, mr_iid, pipeline_id, job_id, source, label) "
            "VALUES (%(commit_sha)s, %(branch)s, %(mr_iid)s, %(pipeline_id)s, %(job_id)s, %(source)s, %(label)s) "
            "RETURNING id",
            {**prov, "label": label},
        )
        run_id = cur.fetchone()[0]
        cur.executemany(
            "INSERT INTO page_load_samples (run_id, route, cache, sample, metrics) VALUES (%s, %s, %s, %s, %s::jsonb)",
            [(run_id, *row) for row in rows],
        )
    return run_id


def page_load_runs() -> list[dict[str, Any]]:
    with session() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, recorded_at, commit_sha, branch, mr_iid, pipeline_id, job_id, source, label, "
            "(SELECT count(*) FROM page_load_samples WHERE run_id = page_load_runs.id) AS samples "
            "FROM page_load_runs ORDER BY recorded_at DESC, id DESC LIMIT 50"
        )
        columns = [column.name for column in cur.description]
        return [{name: _iso(value) for name, value in zip(columns, row, strict=True)} for row in cur.fetchall()]


def page_load_samples(run_id: int) -> list[dict[str, Any]]:
    with session() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT route, cache, sample, metrics FROM page_load_samples "
            "WHERE run_id = %s ORDER BY route, sample, cache",
            (run_id,),
        )
        return [
            {"route": route, "cache": cache, "sample": sample, **metrics}
            for route, cache, sample, metrics in cur.fetchall()
        ]


def _readiness_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Nearest-rank tails. A failed or pre-TTU run is never a fast sample."""
    status = Counter(row.get("ttu_status", "unmeasured") for row in rows)
    times = sorted(row["ttu_ms"] for row in rows if row.get("ttu_status") == "ready" and row.get("ttu_ms") is not None)
    return {
        "ttu_status_counts": dict(status),
        "ttu_ms": median(times) if times else None,
        "ttu_p75_ms": times[ceil(0.75 * len(times)) - 1] if times else None,
        "ttu_p95_ms": times[ceil(0.95 * len(times)) - 1] if times else None,
        "ttu_over_2s": sum(t > 2000 for t in times),
    }


def summarize_page_load(samples: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for sample in samples:
        groups.setdefault((sample["route"], sample["cache"]), []).append(sample)
    measures = ("ttfb_ms", "lcp_ms", "load_ms", "transferred_bytes", "requests", "cached_resources", "document_queries")
    return {
        group: {
            "sample_count": len(rows),
            **_readiness_summary(rows),
            **{
                metric: median(values)
                if (values := [row[metric] for row in rows if row.get(metric) is not None])
                else None
                for metric in measures
            },
        }
        for group, rows in groups.items()
    }


def latest_perf_run(branch: str | None = None) -> dict[str, Any] | None:
    """The most recent budget run (test_perf_budgets) in the shape perf_triage used to read from last-run.json.

    Only ``perf_budgets``: sweep and DAG-scale runs share perf_runs but carry no budget verdicts, so reading
    one of them would empty the triage's over-budget list.
    """
    with session() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, measured_at, commit_sha, branch FROM perf_runs "
            "WHERE suite = 'perf_budgets' AND (%s::text IS NULL OR branch = %s) "
            "ORDER BY measured_at DESC, id DESC LIMIT 1",
            (branch, branch),
        )
        head = cur.fetchone()
        if head is None:
            return None
        cur.execute(
            "SELECT route, kind, metric, value, over_budget, over_ceiling FROM perf_results "
            "WHERE run_id = %s ORDER BY route, metric",
            (head[0],),
        )
        by_route: dict[str, dict[str, Any]] = {}
        for route, kind, metric, value, over_budget, over_ceiling in cur.fetchall():
            entry = by_route.setdefault(
                route, {"route": route, "kind": kind, "metrics": {}, "over_budget": [], "over_ceiling": []}
            )
            entry["metrics"][metric] = round(value, 1)
            if over_budget:
                entry["over_budget"].append(metric)
            if over_ceiling:
                entry["over_ceiling"].append(metric)
    return {
        "generated": _iso(head[1]),
        "commit_sha": head[2],
        "branch": head[3],
        "results": sorted(by_route.values(), key=lambda r: r["route"]),
    }


BASELINE_RUNS = 20

# The perf_baseline view's query, partitioned (PERF-SQLPROF-DETECT, assessment 3c): the same last-20-main-runs
# median, but only over runs of one (suite, dataset, cache_state), so a 10x or cache-on run can never move a
# fixture baseline. The view itself is unchanged (no bize_dev schema change); while every perf_budgets run is
# fixture/absent, which is all of them today, the default partition returns exactly what the view returns.
_BASELINE_SQL = (
    "WITH recent AS (SELECT id FROM perf_runs WHERE is_main AND suite = %s AND dataset = %s AND cache_state = %s "
    "ORDER BY measured_at DESC, id DESC LIMIT %s) "
    "SELECT r.route, r.metric, percentile_cont(0.5) WITHIN GROUP (ORDER BY r.value) AS median, count(*) AS samples "
    "FROM perf_results r JOIN recent ON recent.id = r.run_id GROUP BY r.route, r.metric"
)


def perf_baseline(
    *, suite: str = "perf_budgets", dataset: str = "fixture", cache_state: str = "absent"
) -> dict[tuple[str, str], tuple[float, int]]:
    """{(route, metric): (median, samples)} over the last 20 main-branch runs of one partition.

    The defaults are test_perf_budgets' own partition (what ``record_perf`` writes), so the MR gate's
    semantics are unchanged: last 20 main runs, median, MRs only, 25% / +2 statements.
    """
    with session() as conn, conn.cursor() as cur:
        cur.execute(_BASELINE_SQL, (suite, dataset, cache_state, BASELINE_RUNS))
        return {(route, metric): (float(median), int(n)) for route, metric, median, n in cur.fetchall()}


# --------------------------------------------------------------------------------------
# Readers for detection (scripts/sql_detect.py, scripts/perf_triage.py --sql). Read-only.
# --------------------------------------------------------------------------------------

_RUN_READ_COLS = (
    "id",
    "measured_at",
    "commit_sha",
    "branch",
    "is_main",
    "source",
    "suite",
    "dataset",
    "dataset_rows",
    "concurrency",
    "cache_state",
    "db_transport",
    "config",
)


def perf_runs_for(suites: list[str], *, per_partition: int = 60) -> list[dict[str, Any]]:
    """The most recent ``per_partition`` runs of each (suite, dataset, cache_state), newest first."""
    cols = ", ".join(_RUN_READ_COLS)
    with session() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {cols} FROM (SELECT {cols}, row_number() OVER (PARTITION BY suite, dataset, cache_state "  # noqa: S608
            "ORDER BY measured_at DESC, id DESC) AS rn FROM perf_runs WHERE suite = ANY(%s)) t "
            "WHERE rn <= %s ORDER BY measured_at DESC, id DESC",
            (list(suites), per_partition),
        )
        return [
            {name: (_iso(v) if name == "measured_at" else v) for name, v in zip(_RUN_READ_COLS, row, strict=True)}
            for row in cur.fetchall()
        ]


def perf_results_for(run_ids: list[int]) -> list[dict[str, Any]]:
    with session() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT run_id, route, kind, metric, value FROM perf_results WHERE run_id = ANY(%s)", (list(run_ids),)
        )
        return [
            {"run_id": r, "scope": route, "kind": kind, "metric": metric, "value": float(value)}
            for r, route, kind, metric, value in cur.fetchall()
        ]


_PROFILE_READ_COLS = (
    "run_id",
    "scope",
    "kind",
    "fingerprint",
    "scopes_seen",
    "calls",
    "max_per_scope",
    "total_ms",
    "p50_ms",
    "p95_ms",
    "max_ms",
)


def sql_profile_for(run_ids: list[int]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """(per-(run, scope, fingerprint) rows, {fingerprint: normalised text}) for the given runs."""
    cols = ", ".join(f"p.{c}" for c in _PROFILE_READ_COLS)
    with session() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {cols} FROM sql_profile p WHERE p.run_id = ANY(%s)", (list(run_ids),))  # noqa: S608
        rows = [dict(zip(_PROFILE_READ_COLS, row, strict=True)) for row in cur.fetchall()]
        fps = sorted({r["fingerprint"] for r in rows})
        cur.execute("SELECT fingerprint, normalized FROM sql_fingerprints WHERE fingerprint = ANY(%s)", (fps,))
        texts = dict(cur.fetchall())
    return rows, texts


# --------------------------------------------------------------------------------------
# Admin CLI (local only)
# --------------------------------------------------------------------------------------


def _psql(sql: str, *, user: str, database: str) -> None:
    result = subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "psql", "-v", "ON_ERROR_STOP=1", "-q", "-U", user, "-d", database],
        input=sql,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        # stderr can echo statements containing passwords; show only the SQL error lines.
        errors = [line for line in result.stderr.splitlines() if "ERROR" in line and "PASSWORD" not in line.upper()]
        raise RuntimeError("psql failed: " + ("; ".join(errors) or f"exit {result.returncode}"))


def _psql_rows(sql: str, *, user: str, database: str) -> list[list[str]]:
    result = subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-q", "-At", "-F", "|",
         "-U", user, "-d", database],
        input=sql,
        text=True,
        capture_output=True,
    )  # fmt: skip
    if result.returncode:
        errors = [line for line in result.stderr.splitlines() if "ERROR" in line]
        raise RuntimeError("psql failed: " + ("; ".join(errors) or f"exit {result.returncode}"))
    return [line.split("|") for line in result.stdout.splitlines() if line]


def cmd_prune(*, dry_run: bool, main_days: int, other_days: int, runner=None) -> int:
    """Delete sql_profile rows past retention, as bize_dev_admin (bize_dev_rw cannot delete)."""
    runner = runner or (lambda sql: _psql_rows(sql, user=ADMIN_ROLE, database=DATABASE))
    rows = runner(prune_sql(main_days=main_days, other_days=other_days, dry_run=dry_run) + ";\n")
    verb = "would delete" if dry_run else "deleted"
    counts = {label: int(n) for label, n in rows}
    print(
        f"sql_profile: {verb} {counts.get('main', 0)} main-run rows (> {main_days} days) and "
        f"{counts.get('other', 0)} other rows (> {other_days} days)"
    )
    return 0


def _vault():
    sys.path.insert(0, str(REPO_ROOT / "terraform"))
    from tf import Secrets  # noqa: PLC0415

    return Secrets()


def _stored_or_create(vault, entry: str, username: str) -> str:
    try:
        return vault.read(entry, "Password")
    except RuntimeError:
        password = secrets.token_hex(24)
        subprocess.run(
            [
                "keepassxc-cli",
                "add",
                "-q",
                "-p",
                "-u",
                username,
                "--url",
                f"postgres://{username}@{LOCAL_HOST}:{LOCAL_PORT}/{DATABASE}",
                vault.database,
                entry,
            ],
            input=vault.password + "\n" + password + "\n",
            text=True,
            capture_output=True,
            check=True,
        )
        return password


def cmd_setup() -> int:
    vault = _vault()
    admin_pw = _stored_or_create(vault, ADMIN_ENTRY, ADMIN_ROLE)
    rw_pw = _stored_or_create(vault, RW_ENTRY, RW_ROLE)
    roles = ""
    for role, password, extra in (
        (ADMIN_ROLE, admin_pw, "NOSUPERUSER CREATEDB NOCREATEROLE"),
        (RW_ROLE, rw_pw, "NOSUPERUSER NOCREATEDB NOCREATEROLE CONNECTION LIMIT 20"),
    ):
        escaped = password.replace("'", "''")
        roles += (
            f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}') "
            f"THEN CREATE ROLE {role} LOGIN; END IF; END $$;\n"
            f"ALTER ROLE {role} PASSWORD '{escaped}' {extra} NOREPLICATION NOBYPASSRLS;\n"
        )
    _psql(roles, user="terraform", database="terraform_state")
    exists = subprocess.run(
        ["docker", "exec", CONTAINER, "psql", "-U", "terraform", "-d", "terraform_state", "-Atc",
         f"SELECT 1 FROM pg_database WHERE datname = '{DATABASE}'"],
        capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    if not exists:
        _psql(f"CREATE DATABASE {DATABASE} OWNER {ADMIN_ROLE};\n", user="terraform", database="terraform_state")
    _psql(
        f"REVOKE ALL ON DATABASE {DATABASE} FROM PUBLIC;\n"
        f"GRANT CONNECT ON DATABASE {DATABASE} TO {RW_ROLE};\n"
        f"ALTER ROLE {RW_ROLE} IN DATABASE {DATABASE} SET search_path = {SCHEMA};\n"
        f"ALTER ROLE {RW_ROLE} IN DATABASE {DATABASE} SET statement_timeout = '15s';\n",
        user="terraform",
        database="terraform_state",
    )
    cmd_migrate()
    print(f"database {DATABASE}: roles {ADMIN_ROLE} (DDL) and {RW_ROLE} (INSERT/SELECT); credentials in KeePassXC")
    return 0


def cmd_migrate() -> int:
    _psql(SCHEMA_SQL.read_text(encoding="utf-8"), user=ADMIN_ROLE, database=DATABASE)
    _psql(GRANTS_SQL.read_text(encoding="utf-8"), user=ADMIN_ROLE, database=DATABASE)
    print(f"applied {SCHEMA_SQL.name} + {GRANTS_SQL.name} to {DATABASE}.{SCHEMA}")
    return 0


def cmd_status() -> int:
    try:
        with session() as conn, conn.cursor() as cur:
            print(f"connected: {conn.get_dsn_parameters()['host']}:{conn.get_dsn_parameters()['port']}/{DATABASE}")
            for table in (*REQUIRED_TABLES, *OPTIONAL_TABLES):
                cur.execute("SELECT to_regclass(%s) IS NOT NULL", (table,))
                if not cur.fetchone()[0]:
                    print(f"  {table}: missing (run metrics_db.py migrate)")
                    continue
                cur.execute(f"SELECT count(*) FROM {table}")  # table names are this module's constants
                print(f"  {table}: {cur.fetchone()[0]}")
    except MetricsDBUnavailableError as e:
        print(f"unavailable: {e}", file=sys.stderr)
        return 1
    print(f"spooled locally: {len(spool_read())} skill rows, {len(spool_read(path=indicator_spool_path()))} indicators")
    return 0


REQUIRED_TABLES = (
    "skill_runs",
    "skill_outcomes",
    "perf_runs",
    "perf_results",
    "page_load_runs",
    "page_load_samples",
    "market_indicators",
)
# Added by PERF-SQLPROF-CORE. Reported, not required, until the live bize_dev has been migrated:
# record_perf degrades without them, so a missing one must not turn the data_stores job red.
OPTIONAL_TABLES = ("sql_fingerprints", "sql_profile")


def cmd_check() -> int:
    """CI gate. Reachable-and-broken fails; unreachable/unconfigured is a visible skip."""
    try:
        with session() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = %s AND table_name = ANY(%s)",
                (os.environ.get("BIZE_METRICS_SCHEMA", SCHEMA), [*REQUIRED_TABLES, *OPTIONAL_TABLES]),
            )
            present = {row[0] for row in cur.fetchall()}
    except MetricsDBUnavailableError as e:
        print(f"SKIPPED: metrics DB not checked ({e}); this never blocks a merge")
        return 0
    found = len(present & set(REQUIRED_TABLES))
    if found != len(REQUIRED_TABLES):
        print(
            f"metrics DB reachable but schema incomplete ({found}/{len(REQUIRED_TABLES)} tables) "
            "-- run metrics_db.py migrate",
            file=sys.stderr,
        )
        return 1
    missing_optional = [table for table in OPTIONAL_TABLES if table not in present]
    if missing_optional:
        print(f"note: {', '.join(missing_optional)} not created yet -- metrics_db.py migrate adds them")
    print("metrics DB reachable, schema complete")
    return 0


def cmd_import_legacy(paths: list[str]) -> int:
    """Load the pre-DB files. Idempotent: re-running changes nothing."""
    base = Path(paths[0]) if paths else REPO_ROOT
    runs = _read_jsonl(base / ".agents/metrics/runs.jsonl")
    outcomes = _read_jsonl(base / ".agents/metrics/outcomes.jsonl")
    last_run = base / ".agents/reports/perf/last-run.json"
    with session() as conn:
        for rec in runs:
            _insert(conn, "run", rec)
        for rec in outcomes:
            _insert(conn, "outcome", rec)
        perf = json.loads(last_run.read_text(encoding="utf-8")) if last_run.exists() else None
        if perf:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM perf_runs WHERE source = 'local' AND measured_at = %s", (perf["generated"],))
                if cur.fetchone() is None:
                    cur.execute(
                        "INSERT INTO perf_runs (measured_at, commit_sha, branch, is_main, source) "
                        "VALUES (%s, 'legacy-import', 'main', false, 'local') RETURNING id",
                        (perf["generated"],),
                    )
                    run_id = cur.fetchone()[0]
                    rows = [
                        (
                            run_id,
                            r["route"],
                            r["kind"],
                            metric,
                            value,
                            any(i.startswith(f"{metric}=") for i in r["over_budget"]),
                            any(i.startswith(f"{metric}=") for i in r["over_ceiling"]),
                        )
                        for r in perf["results"]
                        for metric, value in r["metrics"].items()
                        if value is not None
                    ]
                    cur.executemany("INSERT INTO perf_results VALUES (%s, %s, %s, %s, %s, %s, %s)", rows)
    print(f"imported {len(runs)} runs, {len(outcomes)} outcomes, {1 if perf else 0} perf run")
    return 0


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("setup", "migrate", "status", "check"):
        sub.add_parser(name)
    prune = sub.add_parser(
        "prune", help=f"delete sql_profile rows past retention (main {PRUNE_MAIN_DAYS}d, other {PRUNE_OTHER_DAYS}d)"
    )
    prune.add_argument("--dry-run", action="store_true", help="count what would be deleted; delete nothing")
    prune.add_argument("--main-days", type=int, default=PRUNE_MAIN_DAYS)
    prune.add_argument("--other-days", type=int, default=PRUNE_OTHER_DAYS)
    imp = sub.add_parser("import-legacy")
    imp.add_argument("base", nargs="?", help="repo root holding the legacy files (default: this repo)")
    sub.add_parser("page-load-runs", help="list recent browser audit runs")
    samples = sub.add_parser("page-load-samples", help="show the samples for a browser audit run")
    samples.add_argument("run_id", type=int)
    summary = sub.add_parser("page-load-summary", help="cold and warm TTU, failures and navigation metrics")
    summary.add_argument("run_id", type=int)
    compare = sub.add_parser("page-load-compare", help="compare per-page cold and warm medians")
    compare.add_argument("before", type=int)
    compare.add_argument("after", type=int)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "page-load-runs":
            print(json.dumps(page_load_runs(), indent=2))
            return 0
        if args.cmd in ("page-load-samples", "page-load-summary"):
            rows = page_load_samples(args.run_id)
            if not rows:
                print(f"no page load samples for run {args.run_id}", file=sys.stderr)
                return 1
            if args.cmd == "page-load-summary":
                rows = [
                    {"route": path, "cache": cache, **values}
                    for (path, cache), values in summarize_page_load(rows).items()
                ]
                rows.sort(key=lambda row: row["ttu_p75_ms"] or 0, reverse=True)
            print(json.dumps(rows, indent=2))
            return 0
        if args.cmd == "page-load-compare":
            before = summarize_page_load(page_load_samples(args.before))
            after = summarize_page_load(page_load_samples(args.after))
            if not before or not after:
                print("both page load runs must contain samples", file=sys.stderr)
                return 1
            rows = [
                {
                    "route": route,
                    "cache": cache,
                    "before": before.get((route, cache)),
                    "after": after.get((route, cache)),
                }
                for route, cache in sorted(before.keys() | after.keys())
            ]
            print(json.dumps(rows, indent=2))
            return 0
        if args.cmd == "prune":
            return cmd_prune(dry_run=args.dry_run, main_days=args.main_days, other_days=args.other_days)
        if args.cmd == "import-legacy":
            return cmd_import_legacy([args.base] if args.base else [])
        return {"setup": cmd_setup, "migrate": cmd_migrate, "status": cmd_status, "check": cmd_check}[args.cmd]()
    except (RuntimeError, OSError, subprocess.CalledProcessError) as e:
        print(f"metrics_db: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
