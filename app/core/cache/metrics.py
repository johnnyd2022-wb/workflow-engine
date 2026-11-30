"""Cache counters: OpenTelemetry instruments plus an in-process tally tests and the baseline script read.

Labels are bounded: the cache name (from code, a handful) and an outcome from a fixed set. Never an org
id, key, argument or value.
"""

from __future__ import annotations

import threading
from collections import Counter

OUTCOMES = (
    "hit",  # served from be-cache
    "miss",  # computed and stored
    "bypass",  # cache off, inactive, or the circuit is open: computed, nothing stored
    "fallback",  # be-cache failed during this read: computed from Postgres
    "generation_error",  # the token read failed: computed, nothing stored
    "uncacheable",  # the value could not be encoded or was too big: computed, not stored
    "lock_wait",  # another request was filling this key; waited for it
    "lock_wait_timeout",  # waited, the value never arrived, computed anyway
    "decode_error",  # a stored value was unsigned, oversized or unreadable: treated as a miss
    "private_writes",  # the transaction had written: computed for it alone, nothing read or stored
    "foreign_org",  # the computed value held another org's org_id: returned, never stored (alert)
    "denied",  # the caller lacked a permission the cache requires: refused before any read
    "unaudited",  # an app cache with no graph_lock.json fingerprint: computed, nothing read or stored
)

_lock = threading.Lock()
_tally: Counter = Counter()
_instruments: dict = {}


def _otel():
    if not _instruments:
        try:
            from opentelemetry import metrics

            meter = metrics.get_meter("workflow-engine.cache")
            _instruments["requests"] = meter.create_counter(
                "cache.requests", unit="1", description="be-cache reads by cache name and outcome."
            )
            _instruments["fill_ms"] = meter.create_histogram(
                "cache.fill_duration_ms", unit="ms", description="Time to compute a cached value on a miss."
            )
            _instruments["store_errors"] = meter.create_counter(
                "cache.store_errors", unit="1", description="be-cache (Valkey) operation failures by kind."
            )
        except Exception:  # metrics are best effort; the cache never fails a request over them
            _instruments["disabled"] = True
    return _instruments


def record(cache: str, outcome: str) -> None:
    with _lock:
        _tally[(cache, outcome)] += 1
    inst = _otel().get("requests")
    if inst is not None:
        inst.add(1, {"cache": cache, "outcome": outcome})


def record_fill(cache: str, ms: float) -> None:
    with _lock:
        _tally[(cache, "fill_ms_total")] += ms
    inst = _otel().get("fill_ms")
    if inst is not None:
        inst.record(ms, {"cache": cache})


def record_store_error(kind: str) -> None:
    with _lock:
        _tally[("_store", kind)] += 1
    inst = _otel().get("store_errors")
    if inst is not None:
        inst.add(1, {"kind": kind})


def snapshot() -> dict:
    with _lock:
        return {f"{a}.{b}": v for (a, b), v in sorted(_tally.items())}


def reset() -> None:
    with _lock:
        _tally.clear()
