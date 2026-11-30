"""Query counting for tests, on top of the central SQL profiler (app/observability/sql_profile.py).

New query-count assertions should use ``count_queries()`` instead of attaching their own
``before_cursor_execute`` listener. The existing ad-hoc listeners (``git grep before_cursor_execute tests/``)
and ``tests/dag_traversal_helpers.py::QueryCounter`` move onto this helper in a follow-up MR.

    from tests.sql_profile_helpers import count_queries

    with count_queries() as counted:
        repo.list_items(org_id)
    assert counted.count == 3
    assert counted.repeats() == {}          # no fingerprint ran more than once (needs mode="full")
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from app.observability import sql_profile


@dataclass
class CountedQueries:
    """What ran inside the block. ``count`` includes statements from nested scopes (``@traced`` calls)."""

    count: int = 0
    sql_ms: float = 0.0
    errors: int = 0
    by_fingerprint: dict[str, int] = field(default_factory=dict)  # own statements only, mode="full"
    normalized: dict[str, str] = field(default_factory=dict)

    def repeats(self, threshold: int = 2) -> dict[str, int]:
        """Normalised statements that ran at least ``threshold`` times: the N+1 shape."""
        return {self.normalized.get(fp, fp): calls for fp, calls in self.by_fingerprint.items() if calls >= threshold}


@contextlib.contextmanager
def count_queries(
    engine: Any = None, *, mode: str = "full", name: str = "test.count_queries"
) -> Iterator[CountedQueries]:
    """Count every statement the current thread runs on ``engine`` (default: the app engine) in the block.

    Statements from other threads are not counted (they land in the profiler's ``unscoped`` bucket).
    The profiler is switched on for the block if it is off and restored afterwards.
    """
    if engine is None:
        from app.core.db import engine as app_engine

        engine = app_engine
    result = CountedQueries()
    with sql_profile.enabled(engine, mode), sql_profile.operation(name) as scope:
        try:
            yield result
        finally:
            result.count = scope.count
            result.sql_ms = scope.sql_ms
            result.errors = scope.errors
            result.by_fingerprint = {fp: stats.calls for fp, stats in scope.fps.items()}
            result.normalized = {fp: sql_profile.normalized_text(fp) or fp for fp in scope.fps}
