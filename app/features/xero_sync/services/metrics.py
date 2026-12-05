"""Xero sync worker metrics: OpenTelemetry instruments plus an in-process tally tests read.

- ``xero_sync.runs``               counter, by outcome (done | failed | requeued | deferred | retry)
- ``xero_sync.run_duration_ms``    histogram, by outcome
- ``xero_sync.api_calls``          counter of Xero calls made by runs
- ``xero_sync.rate_limited``       counter of 429s Xero answered
- ``xero_sync.last_success_age_s`` observable gauge per org with a connected tenant. The one per-org label
  here: one series per connected Xero org, bounded by customers, and it is what the 3 h stale alert reads.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from uuid import UUID

_lock = threading.Lock()
_tally: Counter = Counter()
_last_success: dict[str, float] = {}  # org id -> epoch seconds of its last successful run
_instruments: dict = {}


def _observe_last_success(_options):
    from opentelemetry.metrics import Observation

    now = time.time()
    with _lock:
        items = list(_last_success.items())
    return [Observation(now - when, {"org_id": org}) for org, when in items]


def _otel():
    if not _instruments:
        try:
            from opentelemetry import metrics

            meter = metrics.get_meter("workflow-engine.xero_sync")
            _instruments["runs"] = meter.create_counter("xero_sync.runs", unit="1", description="Xero sync runs.")
            _instruments["duration"] = meter.create_histogram(
                "xero_sync.run_duration_ms", unit="ms", description="Wall time of one org's Xero sync run."
            )
            _instruments["api_calls"] = meter.create_counter(
                "xero_sync.api_calls", unit="1", description="Xero API calls made by sync runs."
            )
            _instruments["rate_limited"] = meter.create_counter(
                "xero_sync.rate_limited", unit="1", description="Xero 429 answers during sync runs."
            )
            meter.create_observable_gauge(
                "xero_sync.last_success_age_s",
                callbacks=[_observe_last_success],
                unit="s",
                description="Seconds since each connected org's last successful Xero sync.",
            )
        except Exception:  # metrics are best effort; a sync never fails over them
            _instruments["disabled"] = True
    return _instruments


def record_run(org_id: UUID, outcome: str, duration_ms: float, stats: dict) -> None:
    calls = int(stats.get("api_calls", 0))
    limited = int(stats.get("rate_limited", 0))
    with _lock:
        _tally[("runs", outcome)] += 1
        _tally[("api_calls", "")] += calls
        _tally[("rate_limited", "")] += limited
        if outcome == "done":
            _last_success[str(org_id)] = time.time()
    inst = _otel()
    if "runs" in inst:
        inst["runs"].add(1, {"outcome": outcome})
        inst["duration"].record(duration_ms, {"outcome": outcome})
        inst["api_calls"].add(calls)
        inst["rate_limited"].add(limited)


def seed_last_success(org_id: UUID, when_epoch: float) -> None:
    """At start-up, so the gauge reports orgs synced before this process began."""
    with _lock:
        _last_success.setdefault(str(org_id), when_epoch)


def snapshot() -> dict:
    with _lock:
        return {f"{a}.{b}" if b else a: v for (a, b), v in sorted(_tally.items())}
