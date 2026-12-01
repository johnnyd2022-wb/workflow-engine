"""pg_stat_statements snapshot diffing and the shared-server refusal (scripts/sql_pgss.py, PERF-SQLPROF-DETECT)."""

from __future__ import annotations

import pytest

from scripts import sql_pgss as p


def _entry(calls, ms, hit=0, read=0, query="SELECT $1"):
    return {
        "query": query,
        **dict.fromkeys(p.COUNTERS, 0.0),
        "calls": calls,
        "total_exec_time": ms,
        "shared_blks_hit": hit,
        "shared_blks_read": read,
    }


def test_diff_by_queryid_busiest_first():
    before = {"1": _entry(10, 5.0, hit=100), "2": _entry(3, 1.0)}
    after = {"1": _entry(30, 25.0, hit=180, read=20), "2": _entry(3, 1.0), "3": _entry(2, 40.0)}
    rows = p.diff(before, after)
    assert [r["queryid"] for r in rows] == ["3", "1"]  # "2" did not run between the snapshots
    one = rows[1]
    assert one["calls"] == 20 and one["total_exec_time"] == 20.0 and one["mean_exec_ms"] == 1.0
    assert one["shared_blks_hit"] == 80 and one["hit_ratio"] == 0.8
    assert rows[0]["reset"] is False


def test_diff_counts_from_zero_after_a_reset_instead_of_going_negative():
    rows = p.diff({"1": _entry(100, 50.0)}, {"1": _entry(4, 2.0)})
    assert rows[0]["calls"] == 4 and rows[0]["total_exec_time"] == 2.0 and rows[0]["reset"] is True


def test_the_shared_test_server_is_refused():
    with pytest.raises(p.PgssUnavailableError):
        p.refuse_shared(8401)
    p.refuse_shared(54321)


def test_extension_is_only_created_when_preloaded():
    class Cur:
        def __init__(self, log):
            self.log = log

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            self.log.append(sql)

        def fetchone(self):
            return ("",)

    class Conn:
        log: list = []

        def cursor(self):
            return Cur(self.log)

    conn = Conn()
    with pytest.raises(p.PgssUnavailableError):
        p.ensure_extension(conn)
    assert not any("CREATE EXTENSION" in s for s in conn.log)
