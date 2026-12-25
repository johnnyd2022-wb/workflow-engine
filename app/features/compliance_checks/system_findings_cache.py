"""Read-through cache for /api/core/system-findings, split by check cost.

The endpoint feeds the /core banner and the Notifications page, and /core hits it on every
load. Its checks split cleanly:

- **expired_materials** runs a DAG traversal per expired-with-stock raw material (~1.3s /
  hundreds of queries on a real org) and is purely DATE-driven -- it only changes when a
  raw material crosses `expiry_date < date.today()`, evaluated in NZ local time. That one
  is CACHED here: fresh until the next Pacific/Auckland midnight, invalidated immediately
  by any inventory/execution/process mutation, recomputed single-flight (a pg
  transaction-scoped advisory lock keyed on the org, so a burst of /core loads runs it
  once). It effectively runs ~once per NZ day per active org.

- **inventory.stock_integrity** checks per-lot stock arithmetic and post-go-live sale
  matching. It is cached with the date-driven slice and recomputed by the same nightly
  warm job for every active tenant.

- **untracked_items / output_expiry / output_ready_date / compliant.<module>** are cheap
  (no DAG -- targeted queries + date math) and some are sub-day time-sensitive
  (output_expiry supports an `hours` unit). Those run LIVE on every request so the banner
  reflects them in real time.

The merged `{findings, system_status}` is round-tripped through Flask's JSON provider once
so the response shape is identical whether the expensive part came from cache or compute.
"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from app.features.activity_log.services.event_visibility import Viewer
from app.observability import get_logger

logger = get_logger(__name__)

# Full-org checks run from the nightly cache; cheap checks run live on every request.
_CACHED_CHECK_IDS = frozenset({"expired_materials", "inventory.stock_integrity"})

# Freshness of the cached (expensive) slice: until the next Pacific/Auckland midnight,
# hard-capped at 25h for DST / clock-jump safety.
_LOCAL_TZ = ZoneInfo("Pacific/Auckland")
_MAX_AGE = timedelta(hours=25)
TTL = _MAX_AGE  # kept as a module symbol for callers/tests wanting "the freshness ceiling"

# Event-type prefixes whose mutations can change what the cached checks report.
_INVALIDATING_PREFIXES = (
    "inventory_item.",
    "execution.",
    "process.",
    # Which sales still need a batch match (inventory.stock_integrity), often changed with no stock
    # moving. A change that writes no event calls ``invalidate`` itself.
    "crm_invoice.",
    "crm_credit_note.",
    "crm_product_mapping.",
    "crm_traceability_config.",
    "crm_sale_overlap.",
    "crm_xero.",  # the end of a sync that changed anything, among others
    "tasting.",  # a sale linked to an outing is matched to its bottles
)


def _last_local_midnight(now: datetime) -> datetime:
    """UTC instant of the most recent Pacific/Auckland midnight at or before ``now``."""
    local = now.astimezone(_LOCAL_TZ)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def _lock_key(org_id: UUID) -> int:
    """Deterministic signed int64 for pg_advisory_xact_lock, namespaced to this feature."""
    digest = hashlib.blake2b(f"{org_id}:system_findings".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def _fetch(session, org_id: UUID):
    from app.core.db.models.system_findings_cache import SystemFindingsCache

    # The global tenant filter protects request paths. Keep this predicate explicit too:
    # background work and direct callers do not necessarily have Flask's org context.
    return session.query(SystemFindingsCache).filter(SystemFindingsCache.org_id == org_id).first()


# Bump when a cached check's output changes shape or wording, so a deploy doesn't serve the old
# findings until the next midnight. (2: stock findings link to their lot and read in plain words.
# 3: a sale waiting for a batch match says what a reader without sales access gets instead.)
PAYLOAD_VERSION = 3


def _fresh(row, now: datetime) -> bool:
    if not row or row.stale:
        return False
    if (row.payload or {}).get("version") != PAYLOAD_VERSION:
        return False
    computed_at = row.computed_at
    if computed_at.tzinfo is None:
        computed_at = computed_at.replace(tzinfo=UTC)
    return computed_at >= _last_local_midnight(now) and (now - computed_at) < _MAX_AGE


def _result_to_dict(r) -> dict:
    return {"check_id": r.check_id, "flagged": r.flagged, "message": r.message, "data": r.data}


def _dict_to_result(d: dict):
    from app.features.compliance_checks.routes.corechecks import CheckResult

    return CheckResult(
        check_id=d["check_id"], flagged=bool(d.get("flagged")), message=d.get("message"), data=d.get("data")
    )


def _check_failed_dict(check_id: str, exc: Exception) -> dict:
    """A cached check that raised, rendered as a flagged 'Check failed' result dict.

    Mirrors ``CoreChecksRunner.run_all_checks()``'s contract exactly: a check that throws
    becomes a *visible, flagged* finding, never a silently dropped one. Swallowing it lets
    the /core banner and ``system_status`` report a healthier state than the checks
    actually support -- for a compliance product that is the worst failure mode here.
    """
    return {"check_id": check_id, "flagged": True, "message": f"Check failed: {exc}", "data": None}


def _check_failed_result(check_id: str, exc: Exception):
    """[CheckResult] form of :func:`_check_failed_dict`, for the live path."""
    return _dict_to_result(_check_failed_dict(check_id, exc))


def _compute_expensive(org_id: UUID, session) -> tuple[list[dict], bool]:
    """Run only the cached (DAG-heavy) checks; return ``(results as plain-JSON dicts, ok)``.

    ``ok`` is False when any cached check raised: the caller must then NOT persist the
    result (a transient failure otherwise sticks in the cache as "fresh" until the next
    NZ midnight), but must still return it so the failure stays visible this request.
    """
    from flask import json as flask_json

    from app.features.compliance_checks.routes.corechecks import CoreChecksRunner

    runner = CoreChecksRunner(org_id=org_id, session=session)
    out = []
    ok = True
    for cid in _CACHED_CHECK_IDS:
        try:
            r = runner.run_check(cid)
        except Exception as exc:
            logger.exception("cached system check %s failed for org %s", cid, org_id)
            out.append(_check_failed_dict(cid, exc))
            ok = False
            continue
        if r is not None:
            out.append(_result_to_dict(r))
    # Normalise Decimal/UUID/datetime out now so _upsert's json.dumps is safe and the
    # cached bytes match what jsonify would produce.
    return flask_json.loads(flask_json.dumps(out)), ok


def _run_live(org_id: UUID, session) -> list:
    """Run every registered check that is NOT cached, fresh. Returns [CheckResult].

    A check that raises is appended as a flagged 'Check failed' result (same as
    ``CoreChecksRunner.run_all_checks()``), never dropped.
    """
    from app.features.compliance_checks.routes.corechecks import CoreChecksRunner

    runner = CoreChecksRunner(org_id=org_id, session=session)
    results = []
    for cid in runner._checks:  # noqa: SLF001 -- the runner has no public id iterator
        if cid in _CACHED_CHECK_IDS:
            continue
        try:
            r = runner.run_check(cid)
        except Exception as exc:
            logger.exception("live system check %s failed for org %s", cid, org_id)
            results.append(_check_failed_result(cid, exc))
            continue
        if r is not None:
            results.append(r)
    return results


def _upsert(session, org_id: UUID, expensive_results: list[dict], now: datetime) -> None:
    session.execute(
        sa.text(
            """
            INSERT INTO system_findings_cache (id, org_id, payload, computed_at, stale)
            VALUES (gen_random_uuid(), :org_id, CAST(:payload AS jsonb), :now, false)
            ON CONFLICT (org_id) DO UPDATE
            SET payload = EXCLUDED.payload, computed_at = EXCLUDED.computed_at, stale = false
            """
        ),
        {
            "org_id": str(org_id),
            "payload": json.dumps({"version": PAYLOAD_VERSION, "results": expensive_results}),
            "now": now,
        },
    )


def _cached_expensive(org_id: UUID, session) -> list[dict]:
    """The cached (DAG-heavy) check results as plain-JSON dicts. Read-through with
    single-flight recompute; safe to call concurrently."""
    now = datetime.now(UTC)
    row = _fetch(session, org_id)
    if _fresh(row, now):
        return row.payload.get("results", [])

    key = _lock_key(org_id)
    got_lock = session.execute(sa.text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": key}).scalar()
    if not got_lock:
        # Another request is recomputing. Serve the stale copy if we have one; else wait.
        if row is not None:
            return row.payload.get("results", [])
        session.execute(sa.text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
        row = _fetch(session, org_id)
        if row is not None:
            return row.payload.get("results", [])

    row = _fetch(session, org_id)  # double-check: someone may have written just before we locked
    if _fresh(row, now):
        return row.payload.get("results", [])

    results, ok = _compute_expensive(org_id, session)
    if not ok:
        # A cached check raised. Do NOT persist (would freeze the failure into the cache
        # until the next NZ midnight); roll back to clear any aborted DB txn and release
        # the xact advisory lock, then return the flagged failure so it stays visible.
        session.rollback()
        return results
    try:
        _upsert(session, org_id, results, now)
        session.commit()  # persist AND release the xact advisory lock
    except Exception:
        session.rollback()
        logger.exception("Failed to write system_findings_cache for org %s", org_id)
    return results


def get_check_results(org_id: UUID, session) -> list:
    """The merged check-result list: the DAG-heavy checks from the per-org cache, the
    cheap checks recomputed live. Same set `CoreChecksRunner.run_all_checks()` returns,
    but the expensive slice is read-through cached. Returns `[CheckResult]`.

    Consumers that want findings + system_status should call `get_or_compute`; consumers
    that need the raw results (the dashboard summary) call this."""
    cached_results = [_dict_to_result(d) for d in _cached_expensive(org_id, session)]
    live_results = _run_live(org_id, session)
    return cached_results + live_results


def get_expired_materials_result(org_id: UUID, session):
    """Just the cached `expired_materials` CheckResult (or None) -- the DAG-heavy slice
    only, no live checks.

    For consumers that render only the expiry data (e.g. GET
    /api/core/inventory/expired-materials). `get_check_results()` would additionally run
    every cheap live check (untracked_items, output_expiry, output_ready_date, enabled
    compliance modules) on each request just to discard them here.
    """
    for d in _cached_expensive(org_id, session):
        if d.get("check_id") == "expired_materials":
            return _dict_to_result(d)
    return None


# Fields the /core banner, the sidebar badge and the Notifications page read off an
# `expired_materials` finding. Everything else on those item objects (supplier, quantity,
# unit, source_execution_id, extra_data, ...) and the whole `connections` edge list is
# dropped -- that DAG tree is ~400 KB on a real org and none of the three consumers touch
# it. The full shape is still served by /api/core/inventory/expired-materials (sourcemap).
_EXPIRED_RAW_KEEP = (
    "id",
    "name",
    # Notifications names the lot and what is left of it, so a person can act without opening it.
    "supplier_batch_number",
    "quantity",
    "unit",
    "expiry_date",
    "created_at",
    "purchase_date",
    "notification_triggered_at",
    "triggered_at",
    "detected_at",
    "evaluated_at",
    "metadata",
)
_IMPACTED_KEEP = ("id", "name", "expired_raw_material_id")


def _banner_finding_data(check_id: str, data):
    """Trim an `expired_materials` finding's `data` to the fields the banner / badge /
    Notifications page actually read. Other checks are small and pass through unchanged."""
    if check_id != "expired_materials" or not isinstance(data, dict):
        return data

    def _slim(rows, keys):
        return [{k: row.get(k) for k in keys if k in row} for row in (rows or []) if isinstance(row, dict)]

    expired = _slim(data.get("expired_raw_materials"), _EXPIRED_RAW_KEEP)
    impacted = _slim(data.get("impacted_items"), _IMPACTED_KEEP)
    return {
        "expired_raw_materials": expired,
        "impacted_items": impacted,
        "expired_count": len(expired),
        "impacted_count": len(impacted),
    }


def get_or_compute(org_id: UUID, session, viewer: Viewer | None = None) -> dict:
    """The `{findings, system_status}` payload for the /core banner: DAG-heavy checks from
    the per-org cache, cheap checks recomputed live, merged, with each finding's `data`
    trimmed to what the banner renders and to what ``viewer`` may read (the most restricted
    reader when none is given)."""
    from flask import json as flask_json

    from app.features.compliance_checks.finding_visibility import for_viewer
    from app.features.compliance_checks.system_status import build_system_status_payload

    results = get_check_results(org_id, session)

    findings = []
    for r in results:
        # Due-soon tasks are notifications without a health breach. Every other entry
        # remains a system finding only when its check is flagged.
        is_due_soon_notification = r.check_id == "tasks_due" and bool((r.data or {}).get("due_soon_tasks"))
        if (not r.flagged and not is_due_soon_notification) or not r.message:
            continue
        finding = {"text": r.message, "check_id": r.check_id}
        if r.data is not None:
            finding["data"] = for_viewer(_banner_finding_data(r.check_id, r.data), viewer or Viewer())
        findings.append(finding)

    system_status = build_system_status_payload(org_id, session, results)
    return flask_json.loads(flask_json.dumps({"findings": findings, "system_status": system_status}))


def prewarm(org_id: UUID, session) -> bool | None:
    """Force-recompute the cached (expensive) slice for one org. Used by the scheduled
    just-after-NZ-midnight warm job so the first user of the day never eats the DAG cost."""
    now = datetime.now(UTC)
    key = _lock_key(org_id)
    if not session.execute(sa.text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": key}).scalar():
        return None  # someone is already computing it
    results, ok = _compute_expensive(org_id, session)
    if not ok:
        # A cached check raised -- don't warm the cache with a failure; let the first real
        # request retry it. rollback clears any aborted txn and releases the xact lock.
        session.rollback()
        logger.warning("prewarm skipped cache write for org %s: a cached check failed", org_id)
        return False
    try:
        _upsert(session, org_id, results, now)
        session.commit()
        return True
    except Exception:
        session.rollback()
        logger.exception("prewarm system_findings_cache failed for org %s", org_id)
        return False


def mark_stale(session, org_id: UUID, event_type: str) -> None:
    """Called by EventWriter after a mutation. Invalidates the cached slice when the event
    is of a kind the cached checks read."""
    if event_type and event_type.startswith(_INVALIDATING_PREFIXES):
        invalidate(session, org_id)


def invalidate(session, org_id: UUID) -> None:
    """Mark the cached slice stale so the next request recomputes it. Call it in the
    transaction that makes the change. Guarded -- a cache-bookkeeping failure must never
    fail a mutation."""
    try:
        session.execute(
            sa.text("UPDATE system_findings_cache SET stale = true WHERE org_id = :org_id AND stale = false"),
            {"org_id": str(org_id)},
        )
    except Exception:
        logger.exception("Failed to mark system_findings_cache stale for org %s", org_id)
