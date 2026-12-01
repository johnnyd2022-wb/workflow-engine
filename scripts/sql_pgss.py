#!/usr/bin/env python3
"""``pg_stat_statements`` for the SQL sweep's own throwaway Postgres (PERF-SQLPROF-DETECT, assessment 3c).

The extension needs ``shared_preload_libraries``, which needs a server restart. Restarting the shared
``:8401`` test server would kill every other agent's run, so this module never touches it:

- **Locally**, ``scripts/sql_sweep.py --pgss`` starts a throwaway ``postgres:16`` container on a free
  loopback port with the extension preloaded (:func:`start_throwaway`), runs the whole sweep there, and
  removes the container afterwards.
- **In CI**, only the perf jobs' own ``postgres:16`` service gets the ``-c shared_preload_libraries=...``
  flag (``.gitlab-ci.yml``: ``mr_perf``, ``perf_baseline``), and ``tests/e2e/test_perf_budgets.py`` reads
  it only when those jobs set ``PERF_PG_STAT_STATEMENTS=1``.

A snapshot is taken before and after a suite and the two are diffed by ``queryid`` (:func:`diff`):
calls, total and mean execution time, rows, and shared/temp block counts. ``pg_stat_statements`` stores
statements with their constants already replaced by ``$n``, so no parameter value is ever read; the text is
truncated anyway. Nothing here is written to ``bize_dev``: the diff goes into the sweep's raw results and
its report.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
import uuid
from dataclasses import dataclass
from typing import Any

IMAGE = "postgres:16"
SHARED_TEST_PORT = 8401  # the shared test server: never a pg_stat_statements target
PRELOAD_FLAGS = (
    "-c",
    "shared_preload_libraries=pg_stat_statements",
    "-c",
    "track_io_timing=on",
    "-c",
    "pg_stat_statements.max=10000",
    "-c",
    "max_connections=200",
)
CONTAINER_LABEL = "bize.sqlsweep.pgss=1"
QUERY_CHARS = 300
COUNTERS = (
    "calls",
    "total_exec_time",
    "rows",
    "shared_blks_hit",
    "shared_blks_read",
    "shared_blks_dirtied",
    "shared_blks_written",
    "temp_blks_read",
    "temp_blks_written",
)


class PgssUnavailableError(RuntimeError):
    """The server can't give pg_stat_statements numbers (not preloaded, no docker, ...)."""


@dataclass
class Throwaway:
    container: str
    host: str
    port: int

    def stop(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.container], capture_output=True, check=False)


def refuse_shared(port: int) -> None:
    """Exit loudly before anything could point at the shared test server."""
    if int(port) == SHARED_TEST_PORT:
        raise PgssUnavailableError(f"port {port} is the shared test server: pg_stat_statements is never used there")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start_throwaway(user: str, password: str, *, image: str = IMAGE, timeout_s: float = 60.0) -> Throwaway:
    """A fresh ``postgres:16`` with the extension preloaded, on a free loopback port.

    The password reaches docker through the environment (``-e POSTGRES_PASSWORD`` with no value), never the
    command line. The container has ``--rm`` and a label, so ``docker ps --filter label=bize.sqlsweep.pgss``
    finds a leftover if the sweep was killed.
    """
    if shutil.which("docker") is None:
        raise PgssUnavailableError("docker is not on PATH: --pgss needs a throwaway Postgres container")
    port = _free_port()
    refuse_shared(port)
    name = f"sqlsweep-pgss-{uuid.uuid4().hex[:8]}"
    env = {**os.environ, "POSTGRES_USER": user, "POSTGRES_PASSWORD": password}
    cmd = [
        "docker",
        "run",
        "-d",
        "--rm",
        "--name",
        name,
        "--label",
        CONTAINER_LABEL,
        "-e",
        "POSTGRES_USER",
        "-e",
        "POSTGRES_PASSWORD",
        "-p",
        f"127.0.0.1:{port}:5432",
        image,
        "postgres",
        *PRELOAD_FLAGS,
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise PgssUnavailableError(f"docker run failed: {proc.stderr.strip()[:300]}")
    box = Throwaway(container=name, host="127.0.0.1", port=port)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        ready = subprocess.run(
            ["docker", "exec", name, "pg_isready", "-U", user, "-h", "127.0.0.1"], capture_output=True, check=False
        )
        if ready.returncode == 0 and _tcp_ok(box.host, box.port):
            # The image restarts once after initdb; wait until the restarted server answers too.
            time.sleep(1.0)
            if _tcp_ok(box.host, box.port):
                return box
        time.sleep(1.0)
    box.stop()
    raise PgssUnavailableError(f"throwaway Postgres {name} did not become ready in {timeout_s:.0f}s")


def _tcp_ok(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def ensure_extension(conn) -> None:
    """``CREATE EXTENSION`` in the connected DB, after proving the library is preloaded."""
    with conn.cursor() as cur:
        cur.execute("SHOW shared_preload_libraries")
        loaded = cur.fetchone()[0] or ""
        if "pg_stat_statements" not in loaded:
            raise PgssUnavailableError("pg_stat_statements is not in shared_preload_libraries on this server")
        cur.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")


def snapshot(conn, dbname: str) -> dict[str, dict[str, Any]]:
    """{queryid: counters} for statements run in ``dbname``, summed over users and nesting levels."""
    cols = ", ".join(f"s.{c}" for c in COUNTERS)
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT s.queryid::text, left(s.query, {QUERY_CHARS}), {cols} "  # noqa: S608 -- constant column list
            "FROM pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid WHERE d.datname = %s",
            (dbname,),
        )
        rows = cur.fetchall()
    out: dict[str, dict[str, Any]] = {}
    for queryid, query, *values in rows:
        entry = out.setdefault(queryid, {"query": query, **dict.fromkeys(COUNTERS, 0.0)})
        for name, value in zip(COUNTERS, values, strict=True):
            entry[name] += float(value or 0)
    return out


def diff(before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Per-queryid deltas between two snapshots, busiest (total execution time) first.

    A queryid only in ``after`` counts from zero. A queryid whose counters went backwards (the stats were
    reset or evicted between snapshots) is reported from zero too, flagged ``reset``, rather than as a
    negative delta.
    """
    rows = []
    for queryid, now in after.items():
        then = before.get(queryid)
        reset = then is not None and now["calls"] < then["calls"]
        base = None if (then is None or reset) else then
        delta = {c: now[c] - (base[c] if base else 0.0) for c in COUNTERS}
        if delta["calls"] <= 0:
            continue
        hit, read = delta["shared_blks_hit"], delta["shared_blks_read"]
        rows.append(
            {
                "queryid": queryid,
                "query": now["query"],
                **{c: round(v, 3) for c, v in delta.items()},
                "calls": int(delta["calls"]),
                "mean_exec_ms": round(delta["total_exec_time"] / delta["calls"], 3),
                "hit_ratio": round(hit / (hit + read), 4) if hit + read else None,
                "reset": reset,
            }
        )
    rows.sort(key=lambda r: (-r["total_exec_time"], r["queryid"]))
    return rows
