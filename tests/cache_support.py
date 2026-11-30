"""Shared test support for anything cached with ``@cached`` (be-cache, docs/be-cache.md).

A feature that adds a cached read imports these instead of re-building them:

    from tests.cache_support import be_cache, valkey_uri, assert_reads_within_declaration  # noqa: F401

- ``be_cache``: the cache on, pointed at a Valkey this test run owns (CI's service, else a throwaway
  container, else a skip with the reason); yields a raw client to inspect or expire keys. The suite
  otherwise runs with the cache off (tests/conftest.py).
- ``reset_cache_state()``: forget settings, the pool, the generation-table check and the counters.
- ``org_keys(client, org_id)``: the value keys stored for one org (never the locks).
- ``assert_reads_within_declaration(fn, session, org_id, **kwargs)``: runs ``fn.uncached`` and asserts
  the tables its statements touched are inside ``depends_on`` (the runtime twin of scripts/cache_graph.py).
  It proves only the paths the test data reaches, so seed every table the computation can read.
"""

from __future__ import annotations

import pytest

from app.core.cache import generations, metrics
from app.core.cache import readthrough as _readthrough
from app.core.cache import store as _store
from app.core.cache.observe import observe_tables
from tests.valkey_support import valkey_uri  # noqa: F401  (session fixture, re-exported)


def reset_cache_state() -> None:
    _readthrough.reset_settings()
    _store.reset_store()
    generations.reset()
    metrics.reset()


@pytest.fixture
def be_cache(valkey_uri, monkeypatch):  # noqa: F811
    import redis

    monkeypatch.setenv("BIZE_CACHE_ENABLED", "1")
    monkeypatch.setenv("BIZE_CACHE_URL", valkey_uri)
    reset_cache_state()
    client = redis.Redis.from_url(valkey_uri)
    yield client
    client.close()
    reset_cache_state()


def org_keys(client, org_id) -> list[bytes]:
    return [k for k in client.scan_iter(match=f"bc:1:*:{org_id}:*") if not k.endswith(b":lock")]


def assert_reads_within_declaration(fn, session, org_id, **kwargs) -> set[str]:
    from app.core.db import engine

    with observe_tables(engine) as (seen, statements):
        fn.uncached(session, org_id, **kwargs)
    assert statements, "nothing was observed: the listener is not attached"
    declared = set(fn.cache_spec.depends_on)
    assert seen <= declared, f"{fn.cache_spec.name} read outside its declaration: {sorted(seen - declared)}"
    return seen
