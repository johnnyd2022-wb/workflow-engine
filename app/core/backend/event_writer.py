"""EventWriter — single entry point for all entity_events writes.

All event emission goes through EventWriter.emit(). Never write to entity_events
inline in business logic or route handlers.

Key rules:
- emit() is called inside the same DB transaction as the mutation. Events roll
  back with the mutation on failure — no dual-write problem.
- entity_event_summaries is upserted in the same transaction immediately after
  the event is written. Never update summaries in a separate transaction.
- actor_id/actor_label are pulled from Flask g (set by tenant_context middleware).
- correlation_id is supplied by a workflow when several events form one operation;
  otherwise it is pulled from g.correlation_id (set per-request in middleware).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import event, text
from sqlalchemy.orm import Session, SessionTransaction, scoped_session

from app.core.db.models.entity_event import EntityEvent
from app.observability import get_logger

if TYPE_CHECKING:
    pass

logger = get_logger(__name__)

_QUANTITY_HISTORY_CAP = 50


def _feed_cursor_lock_key(org_id: UUID) -> int:
    """Deterministic signed int64 for ``pg_advisory_xact_lock``, namespaced to the
    entity_events feed-cursor allocator (distinct from the system-findings-cache lock)."""
    digest = hashlib.blake2b(f"{org_id}:entity_event_feed_cursor".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def _next_feed_seq(session: Session, org_id: UUID) -> int:
    """Allocate this org's next ``entity_events.seq`` while holding a per-org advisory lock
    to COMMIT of the caller's transaction.

    A bare sequence is allocation-ordered, not commit-ordered: a transaction can take
    seq=N, stay open, and a later transaction can take seq=N+1 and commit first. A poller
    would then advance its cursor past N and never return N once it finally commits -- a
    permanently skipped event (MR !201 P1). Holding this advisory lock until commit makes
    seq order == commit order per org, so the feed needs no settle window and has no gaps.
    entity_events.seq has no DB default (the IDENTITY was dropped once every writer used
    this allocator), so this is the only path that assigns it.

    The lock is held to COMMIT, so once this transaction holds it no other transaction can
    allocate for the org: the head is read once per (transaction, org) and later events in the
    same transaction take the next value from ``session.info``. ``_FeedSeqCounters`` explains
    when that cache is dropped.
    """
    counters = _feed_seq_counters(session)
    next_seq = counters.next_by_org.get(org_id)
    if next_seq is None:
        session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _feed_cursor_lock_key(org_id)})
        next_seq = int(
            session.execute(
                text("SELECT COALESCE(MAX(seq), 0) + 1 FROM entity_events WHERE org_id = :org"),
                {"org": str(org_id)},
            ).scalar_one()
        )
    counters.next_by_org[org_id] = next_seq + 1
    return next_seq


_FEED_SEQ_INFO_KEY = "entity_events_feed_seq"


class _FeedSeqCounters:
    """Next ``entity_events.seq`` per org, valid only inside one root transaction.

    It is bound to the root ``SessionTransaction`` it was built in, so a counter can never
    outlive the database transaction whose advisory lock makes it safe: a lookup from any
    other root transaction starts afresh. The Session listeners below also drop it

    - when the root transaction ends (commit, rollback or close), and
    - on any rollback, including a savepoint's (``begin_nested``). Rolling back to a
      savepoint discards the events written inside it, and Postgres releases a lock taken
      after the savepoint, so the next emit must re-lock and re-read the head. Otherwise
      the feed would show a gap where those events were.
    """

    __slots__ = ("next_by_org", "root")

    def __init__(self, root: SessionTransaction | None):
        self.root = root
        self.next_by_org: dict[UUID, int] = {}


def _feed_seq_counters(session: Session | scoped_session) -> _FeedSeqCounters:
    if isinstance(session, scoped_session):  # the request's db_session proxy: use the Session it holds
        session = session()
    session.connection()  # autobegin, so an emit that opens the transaction binds to it
    root = session.get_transaction()
    counters = session.info.get(_FEED_SEQ_INFO_KEY)
    if counters is None or counters.root is not root:
        counters = session.info[_FEED_SEQ_INFO_KEY] = _FeedSeqCounters(root)
    return counters


# Registered on the Session class, so they cover every session: the request-scoped
# ``db_session``, ``SessionLocal()`` in CLI commands and scripts, and test sessions.
@event.listens_for(Session, "after_soft_rollback")
def _forget_feed_seq_on_rollback(session: Session, previous_transaction: SessionTransaction) -> None:
    session.info.pop(_FEED_SEQ_INFO_KEY, None)


@event.listens_for(Session, "after_transaction_end")
def _forget_feed_seq_on_end(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:
        session.info.pop(_FEED_SEQ_INFO_KEY, None)


def _get_g_attr(name: str, default=None):
    """Safely pull an attribute from Flask g (returns default outside request context)."""
    try:
        from flask import g

        return getattr(g, name, default)
    except RuntimeError:
        return default


def _request_metadata() -> dict:
    metadata: dict = {}
    try:
        from flask import request

        metadata["ip"] = request.remote_addr
        metadata["user_agent"] = request.user_agent.string[:200] if request.user_agent else None
    except RuntimeError:
        pass

    correlation_id = _get_g_attr("correlation_id")
    if correlation_id:
        metadata["correlation_id"] = str(correlation_id)

    trace_id, span_id = _otel_trace_ids()
    if trace_id:
        metadata["trace_id"] = trace_id
    if span_id:
        metadata["span_id"] = span_id

    return metadata


def _otel_trace_ids() -> tuple[str | None, str | None]:
    """Return active OTel trace/span ids as hex strings when available."""
    try:
        from opentelemetry import trace
    except Exception:
        return None, None

    span = trace.get_current_span()
    if span is None:
        return None, None

    span_context = span.get_span_context()
    if not getattr(span_context, "is_valid", False):
        return None, None

    trace_id = getattr(span_context, "trace_id", 0)
    span_id = getattr(span_context, "span_id", 0)
    if not trace_id or not span_id:
        return None, None
    return f"{trace_id:032x}", f"{span_id:016x}"


def _safe_uuid(value) -> UUID | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, AttributeError):
        return None


class EventWriter:
    """Writes events to entity_events and upserts entity_event_summaries atomically."""

    def __init__(self, session: Session, org_id: UUID):
        self.session = session
        self.org_id = org_id

    def emit(
        self,
        event_type: str,
        entity_type: str,
        entity_id: UUID,
        payload: dict,
        diff: dict | None = None,
        causation_id: UUID | None = None,
        actor_id: UUID | None = None,
        actor_label: str | None = None,
        actor_type: str = "user",
        correlation_id: UUID | None = None,
    ) -> EntityEvent:
        """Write one event and upsert the entity summary. Caller owns the transaction."""
        resolved_actor_id = actor_id or _safe_uuid(_get_g_attr("user_id"))
        resolved_actor_label = actor_label or _get_g_attr("user_email")
        resolved_correlation_id = correlation_id or _get_g_attr("correlation_id") or uuid4()

        event = EntityEvent(
            org_id=self.org_id,
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            # Commit-ordered per-org feed cursor, allocated under an advisory lock held to
            # this transaction's commit -- see _next_feed_seq. The column has no DB default,
            # so this is the sole assignment path; a bypass insert fails on NOT NULL.
            seq=_next_feed_seq(self.session, self.org_id),
            actor_id=resolved_actor_id,
            actor_type=actor_type,
            actor_label=resolved_actor_label,
            payload=payload,
            diff=diff,
            causation_id=causation_id,
            correlation_id=resolved_correlation_id,
            request_metadata=_request_metadata(),
            created_at=datetime.now(UTC),
        )
        self.session.add(event)
        self.session.flush()  # get event.id before upsert

        try:
            _upsert_summary(self.session, event)
        except Exception:
            logger.exception("Failed to upsert entity_event_summary for event %s", event_type)
            # Summary failure must not block the main event write

        # Invalidate the per-org system-findings cache for mutations the check suite reads
        # (inventory/execution/process). Guarded inside mark_stale -- never fails the write.
        from app.features.compliance_checks.system_findings_cache import mark_stale

        mark_stale(self.session, self.org_id, event_type)
        return event


# ---------------------------------------------------------------------------
# Summary upsert dispatcher
# ---------------------------------------------------------------------------


def _upsert_summary(session: Session, event: EntityEvent) -> None:
    entity_type = event.entity_type
    if entity_type == "inventory_item":
        _update_inventory_summary(session, event)
    elif entity_type == "execution":
        _update_execution_summary(session, event)
    elif entity_type == "process":
        _update_process_summary(session, event)
    elif entity_type == "user":
        _update_user_summary(session, event)
    elif entity_type == "org":
        _update_org_summary(session, event)


def _do_upsert(
    session: Session, entity_id: UUID, org_id: UUID, entity_type: str, summary: dict, event: EntityEvent
) -> None:
    """Generic upsert into entity_event_summaries."""
    now = datetime.now(UTC)
    session.execute(
        text(
            """
            INSERT INTO entity_event_summaries
                (entity_id, org_id, entity_type, summary, last_event_at, last_event_type, last_actor, updated_at)
            VALUES
                (:entity_id, :org_id, :entity_type, CAST(:summary AS jsonb), :last_event_at, :last_event_type, :last_actor, :updated_at)
            ON CONFLICT (entity_id) DO UPDATE SET
                summary        = CAST(:summary AS jsonb),
                last_event_at  = :last_event_at,
                last_event_type= :last_event_type,
                last_actor     = :last_actor,
                updated_at     = :updated_at
            WHERE entity_event_summaries.org_id = EXCLUDED.org_id
            """
        ),
        {
            "entity_id": str(entity_id),
            "org_id": str(org_id),
            "entity_type": entity_type,
            "summary": _json_dumps(summary),
            "last_event_at": event.created_at,
            "last_event_type": event.event_type,
            "last_actor": event.actor_label,
            "updated_at": now,
        },
    )


def _json_dumps(obj) -> str:
    import json

    def default(o):
        if isinstance(o, Decimal):
            return str(o)
        if isinstance(o, datetime):
            return o.isoformat()
        if isinstance(o, UUID):
            return str(o)
        raise TypeError(f"Object of type {type(o)} is not JSON serializable")

    return json.dumps(obj, default=default)


# ---------------------------------------------------------------------------
# Current summary loader (reads existing row before merging)
# ---------------------------------------------------------------------------


def _load_existing_summary(session: Session, event: EntityEvent) -> dict:
    # Raw SQL skips the ORM's tenant filter, so name the org explicitly (GL-S02).
    row = session.execute(
        text("SELECT summary FROM entity_event_summaries WHERE entity_id = :eid AND org_id = :org"),
        {"eid": str(event.entity_id), "org": str(event.org_id)},
    ).fetchone()
    if row and row[0]:
        return dict(row[0])
    return {}


# ---------------------------------------------------------------------------
# Per-entity summary updaters
# ---------------------------------------------------------------------------


def _update_inventory_summary(session: Session, event: EntityEvent) -> None:
    existing = _load_existing_summary(session, event)
    p = event.payload or {}

    if event.event_type == "inventory_item.created":
        summary = {
            "created_by": event.actor_label,
            "created_at": event.created_at.isoformat() if event.created_at else None,
            "add_method": p.get("add_method", "manual"),
            "last_consumed_at": None,
            "last_consumed_by": None,
            "last_consumed_execution": None,
            "times_consumed": 0,
            "processes_used_in": 0,
            "wastage_event_count": 0,
            "total_quantity_wasted": "0",
            "quantity_history": [
                {"at": event.created_at.isoformat() if event.created_at else None, "qty": str(p.get("quantity", "0"))}
            ],
            "status_hint": "available",
        }

    elif event.event_type == "inventory_item.quantity_adjusted":
        summary = dict(existing)
        qty_after = str(p.get("quantity_after", p.get("quantity", "0")))
        history = list(existing.get("quantity_history") or [])
        history.append({"at": event.created_at.isoformat() if event.created_at else None, "qty": qty_after})
        summary["quantity_history"] = history[-_QUANTITY_HISTORY_CAP:]

    elif event.event_type == "inventory_item.consumed":
        summary = dict(existing)
        summary["last_consumed_at"] = event.created_at.isoformat() if event.created_at else None
        summary["last_consumed_by"] = event.actor_label
        summary["last_consumed_execution"] = p.get("execution_name") or p.get("step_name")
        summary["times_consumed"] = int(existing.get("times_consumed") or 0) + 1
        # Track unique process count via a set stored as sorted list
        procs = set(existing.get("process_ids_used_in") or [])
        if p.get("process_id"):
            procs.add(str(p["process_id"]))
        summary["process_ids_used_in"] = sorted(procs)
        summary["processes_used_in"] = len(procs)
        summary["status_hint"] = _inventory_status_hint(summary)

    elif event.event_type == "inventory_item.wasted":
        summary = dict(existing)
        summary["wastage_event_count"] = int(existing.get("wastage_event_count") or 0) + 1
        prev_wasted = _parse_decimal(existing.get("total_quantity_wasted") or "0")
        new_wasted = _parse_decimal(str(p.get("quantity_wasted") or "0"))
        summary["total_quantity_wasted"] = str(prev_wasted + new_wasted)

    elif event.event_type == "inventory_item.updated":
        summary = dict(existing)
        # An edit or a consumption that moves the quantity is a point on the item's history,
        # the same as an explicit adjustment; without it the history never grows past creation.
        qty_change = (event.diff or {}).get("quantity")
        if isinstance(qty_change, dict) and qty_change.get("after") is not None:
            history = list(existing.get("quantity_history") or [])
            history.append(
                {"at": event.created_at.isoformat() if event.created_at else None, "qty": str(qty_change["after"])}
            )
            summary["quantity_history"] = history[-_QUANTITY_HISTORY_CAP:]

    elif event.event_type == "inventory_item.deleted":
        summary = dict(existing)

    else:
        summary = dict(existing)

    _do_upsert(session, event.entity_id, event.org_id, "inventory_item", summary, event)


def _inventory_status_hint(summary: dict) -> str:
    times = int(summary.get("times_consumed") or 0)
    if times == 0:
        return "available"
    # Rough heuristic — full accuracy requires querying current quantity
    return "partially_consumed"


def _update_execution_summary(session: Session, event: EntityEvent) -> None:
    existing = _load_existing_summary(session, event)
    p = event.payload or {}

    if event.event_type == "execution.created":
        summary = {
            "created_by": event.actor_label,
            "created_at": event.created_at.isoformat() if event.created_at else None,
            "process_version": p.get("process_version_number"),
            "process_version_date": p.get("process_version_date"),
            "steps_completed": 0,
            "last_step_completed_at": None,
            "last_step_actor": None,
            "evidence_count": 0,
            "items_consumed": [],
            "items_produced": [],
        }

    elif event.event_type == "execution.step_completed":
        summary = dict(existing)
        summary["steps_completed"] = int(existing.get("steps_completed") or 0) + 1
        summary["last_step_completed_at"] = event.created_at.isoformat() if event.created_at else None
        summary["last_step_actor"] = event.actor_label
        # Accumulate consumed/produced
        consumed = list(existing.get("items_consumed") or [])
        consumed.extend(p.get("items_consumed") or [])
        summary["items_consumed"] = consumed
        produced = list(existing.get("items_produced") or [])
        produced.extend(p.get("items_produced") or [])
        summary["items_produced"] = produced
        # Count evidence IDs
        ev_ids = p.get("evidence_ids") or []
        summary["evidence_count"] = int(existing.get("evidence_count") or 0) + len(ev_ids)

    elif event.event_type == "execution.completed":
        summary = dict(existing)
        summary["completed_at"] = event.created_at.isoformat() if event.created_at else None

    else:
        summary = dict(existing)

    _do_upsert(session, event.entity_id, event.org_id, "execution", summary, event)


def _update_process_summary(session: Session, event: EntityEvent) -> None:
    existing = _load_existing_summary(session, event)
    p = event.payload or {}

    if event.event_type == "process.created":
        summary = {
            "created_by": event.actor_label,
            "created_at": event.created_at.isoformat() if event.created_at else None,
            "current_version": p.get("version_number", 1),
            "last_modified_at": event.created_at.isoformat() if event.created_at else None,
            "last_modified_by": event.actor_label,
            "last_change_summary": "Process created",
            "total_runs": 0,
            "completed_runs": 0,
            "failed_runs": 0,
            "cancelled_runs": 0,
            "active_runs": 0,
            "last_run_at": None,
            "last_run_by": None,
        }

    elif event.event_type in (
        "process.updated",
        "process.step_added",
        "process.step_updated",
        "process.step_deleted",
        "process.step_doc_uploaded",
        "process.step_doc_created",
        "process.step_doc_updated",
        "process.step_doc_deleted",
    ):
        summary = dict(existing)
        summary["current_version"] = p.get("version_number", existing.get("current_version", 1))
        summary["last_modified_at"] = event.created_at.isoformat() if event.created_at else None
        summary["last_modified_by"] = event.actor_label
        summary["last_change_summary"] = (
            p.get("change_summary") or event.event_type.replace("process.", "").replace("_", " ").capitalize()
        )

    elif event.event_type == "execution.created":
        # Increment process run count when an execution is created for this process
        # Note: the entity_id here is the process_id from the event payload
        summary = dict(existing)
        summary["total_runs"] = int(existing.get("total_runs") or 0) + 1
        summary["active_runs"] = int(existing.get("active_runs") or 0) + 1
        summary["last_run_at"] = event.created_at.isoformat() if event.created_at else None
        summary["last_run_by"] = event.actor_label

    elif event.event_type == "execution.completed":
        summary = dict(existing)
        summary["completed_runs"] = int(existing.get("completed_runs") or 0) + 1
        summary["active_runs"] = max(0, int(existing.get("active_runs") or 0) - 1)

    elif event.event_type == "execution.cancelled":
        summary = dict(existing)
        summary["cancelled_runs"] = int(existing.get("cancelled_runs") or 0) + 1
        summary["active_runs"] = max(0, int(existing.get("active_runs") or 0) - 1)

    else:
        summary = dict(existing)

    _do_upsert(session, event.entity_id, event.org_id, "process", summary, event)


def _update_user_summary(session: Session, event: EntityEvent) -> None:
    existing = _load_existing_summary(session, event)
    p = event.payload or {}

    if event.event_type == "user.created":
        summary = {
            "created_at": event.created_at.isoformat() if event.created_at else None,
            "email": p.get("email"),
            "role": p.get("role"),
            "login_count": 0,
            "failed_login_count": 0,
            "last_login_at": None,
        }
    elif event.event_type == "user.login":
        summary = dict(existing)
        summary["login_count"] = int(existing.get("login_count") or 0) + 1
        summary["last_login_at"] = event.created_at.isoformat() if event.created_at else None
    elif event.event_type == "user.login_failed":
        summary = dict(existing)
        summary["failed_login_count"] = int(existing.get("failed_login_count") or 0) + 1
    elif event.event_type == "user.role_changed":
        summary = dict(existing)
        summary["role"] = p.get("new_role")
    else:
        summary = dict(existing)

    _do_upsert(session, event.entity_id, event.org_id, "user", summary, event)


def _update_org_summary(session: Session, event: EntityEvent) -> None:
    existing = _load_existing_summary(session, event)
    p = event.payload or {}
    summary = dict(existing)
    summary["name"] = p.get("name", existing.get("name"))
    summary["status"] = p.get("status", existing.get("status"))
    summary["last_changed_at"] = event.created_at.isoformat() if event.created_at else None
    summary["last_changed_by"] = event.actor_label
    _do_upsert(session, event.entity_id, event.org_id, "org", summary, event)


def _parse_decimal(value: str) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal("0")
