"""Which tables a block of code actually touched: the runtime twin of scripts/cache_graph.py.

Integration tests run a cached function's ``uncached()`` inside ``observe_tables(engine)`` and assert the
tables seen are a subset of its ``depends_on``. Observed paths prove only the paths the test exercised
(conditional branches, lazy loads and data-dependent queries are covered only if the test data reaches
them); the static graph is the other half.
"""

from __future__ import annotations

import re
from contextlib import contextmanager

from sqlalchemy import event

_TABLE = re.compile(r'\b(?:FROM|JOIN|UPDATE|INTO)\s+(?:ONLY\s+)?(?:"?public"?\.)?"?([A-Za-z_][A-Za-z0-9_]*)"?', re.I)
# Not tables: function calls (``FROM generate_series(...)``) and the generation token's own read.
_IGNORE = {"generate_series", "unnest", "cache_generations", "lateral", "select"}


def tables_in(sql: str) -> set[str]:
    return {m.group(1).lower() for m in _TABLE.finditer(sql)} - _IGNORE


@contextmanager
def observe_tables(engine):
    seen: set[str] = set()
    statements: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
        seen.update(tables_in(statement))

    event.listen(engine, "before_cursor_execute", before)
    try:
        yield seen, statements
    finally:
        event.remove(engine, "before_cursor_execute", before)
