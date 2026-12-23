"""Re-plan as soon as production changes, not when someone next opens the board (S2S-PLAN-REPLAN-LIVE).

The planner already re-plans when it is changed itself and when the board or Planner loads. This adds the
changes made elsewhere in the app: a batch step is finished, a batch ends, a lot's quality hold is placed or
released, or a lot's Ready Date or expiry changes. Once that request has committed, the plan is brought up to
date in a transaction of its own, by the same rules (``replan``), and an open board is told to refresh.

- Only a business with batches still to start is re-planned; for any other this is one small query.
- It never fails or undoes the work that set it off: any problem is logged, and the next page load catches up.
- Only web requests do this. An import or a job leaves it to the next page load.
"""

from __future__ import annotations

from uuid import UUID

from flask import g, has_request_context
from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session

from app.observability import get_logger

logger = get_logger(__name__)

SEEN, COMMITTED = "planning_live_seen", "planning_live_committed"
KIND = "planner.changed"


def planner_topic(org_id: UUID | str) -> str:
    return f"org:{org_id}:planner"


def planner_topics(user, org_id: UUID):
    """Topic provider (``app.core.realtime.register_topic_provider``): people who can see the board."""
    from app.core.security.access_policy import has_permission

    if user is None or str(getattr(user, "org_id", "")) != str(org_id):
        return []
    return [planner_topic(org_id)] if has_permission(user, "production.view") else []


def _dates(item) -> tuple:
    history = inspect(item).attrs.extra_data.history
    old, new = (
        (values[0] or {}) if values and isinstance(values[0], dict) else {}
        for values in (history.deleted, history.added)
    )
    return old.get("ready_date_actual"), new.get("ready_date_actual")


def _why(session, obj) -> str | None:
    """What about this row could change the plan, if anything."""
    from app.core.db.models.execution import Execution, ExecutionStatus
    from app.core.db.models.execution_step import ExecutionStep, ExecutionStepStatus
    from app.core.db.models.inventory_item import InventoryItem
    from app.core.db.models.lot_hold import LotHold

    if isinstance(obj, LotHold):
        return "quality_hold"
    if obj in session.new:
        return None
    attrs = inspect(obj).attrs
    if isinstance(obj, Execution):
        ended = (ExecutionStatus.COMPLETED, ExecutionStatus.FAILED, ExecutionStatus.CANCELLED)
        return "batch_ended" if attrs.status.history.has_changes() and obj.status in ended else None
    if isinstance(obj, ExecutionStep):
        done = attrs.status.history.has_changes() and obj.status == ExecutionStepStatus.COMPLETED
        return "step_finished" if done else None
    if isinstance(obj, InventoryItem):
        if attrs.expiry_date.history.has_changes():
            return "lot_date"
        if attrs.extra_data.history.has_changes():
            before, after = _dates(obj)
            return "lot_date" if before != after else None
    return None


def _after_flush(session, _flush_context):
    if not has_request_context():
        return
    for obj in session.new | session.dirty:
        why = _why(session, obj)
        if why:
            session.info.setdefault(SEEN, {}).setdefault(obj.org_id, why)


def _after_commit(session):
    seen = session.info.pop(SEEN, None)
    if seen:
        session.info.setdefault(COMMITTED, {}).update(seen)


def _after_rollback(session):
    session.info.pop(SEEN, None)


def _has_plan(db, org_id: UUID) -> bool:
    from app.features.planning.batch_models import PlanningBatch
    from app.features.planning.replan import UNSTARTED

    return (
        db.query(PlanningBatch.id)
        .filter(PlanningBatch.org_id == org_id, PlanningBatch.status.in_(UNSTARTED))
        .limit(1)
        .first()
        is not None
    )


def _tell_open_boards(db, org_id: UUID) -> None:
    """Queue the hint in this transaction, only when Pulse is configured. The id-free hint says nothing else."""
    from app.core.realtime import publish
    from app.core.realtime.settings import realtime_settings

    if not realtime_settings().enabled:
        return
    try:
        with db.begin_nested():
            publish(planner_topic(org_id), KIND, session=db)
    except Exception:  # a missing hint only means the open board refreshes when it is next loaded
        logger.exception("planning.live_hint_failed", org_id=str(org_id))


def after_request(response):
    """Runs once the request's own work has committed; see the module docstring."""
    from app.core.db import db_session
    from app.features.planning.routes import _replan

    if not db_session.registry.has():
        return response  # this request never touched the database
    committed = db_session().info.pop(COMMITTED, None)
    org_id = getattr(g, "current_org_id", None)
    user = getattr(g, "current_user", None)
    if not committed or org_id is None or user is None:
        return response
    org_id = UUID(str(org_id))
    why = committed.get(org_id)
    if why is None:
        return response
    try:
        if _has_plan(db_session, org_id):
            # Someone else is planning right now: don't hold up this response, the next change or load will do it.
            db_session.execute(text("SET LOCAL lock_timeout = '1s'"))
            if _replan(why):
                _tell_open_boards(db_session, org_id)
            db_session.commit()
        else:
            db_session.rollback()  # end the read
    except Exception:
        db_session.rollback()
        logger.exception("planning.live_replan_failed", org_id=str(org_id), trigger=why)
    finally:
        db_session().info.pop(COMMITTED, None)
    return response


def register_live_replan(_state=None) -> None:
    from app.core.realtime import register_topic_provider

    register_topic_provider(planner_topics)
    if not getattr(register_live_replan, "_registered", False):
        event.listen(Session, "after_flush", _after_flush, propagate=True)
        event.listen(Session, "after_commit", _after_commit, propagate=True)
        event.listen(Session, "after_rollback", _after_rollback, propagate=True)
        register_live_replan._registered = True
