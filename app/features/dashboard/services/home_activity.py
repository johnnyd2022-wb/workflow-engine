"""Home's activity block, read through be-cache (cache audit 2026-11, item 1).

The week's operator-action count, the day and week audit logs and the operators' per-day counts: about a
quarter of the summary's statements, all from ``entity_events``. Home asks for them on load, every 60 s
per visible tab and after every colleague's change; between changes every tab of the org shares one
computation.

``entity_events`` needs no insert triggers: its per-org ``seq`` is the token (newest row's seq and id,
``SEQUENCE_TOKEN_TABLES``); the maintenance scripts that rewrite events bump a generation through
``cache_generations_002``. ``today`` is in the key, so day and week boundaries roll over with it.

Same content for every viewer of Home (the uncached code filters by nothing but org and dates).
"""

from __future__ import annotations

from datetime import date, timedelta
from uuid import UUID

from app.core.cache import cached
from app.core.db.models.entity_event import EntityEvent


@cached("home_activity", depends_on=("entity_events",), version=1)
def home_activity(session, org_id: UUID, *, today: date) -> dict:
    from app.features.dashboard.routes.dashboard_routes import (
        _dashboard_event_counts_by_day,
        _dashboard_event_log_period,
        _dashboard_week_boundaries,
        _local_midnight,
    )

    day_start = _local_midnight(today)
    next_day_start = _local_midnight(today + timedelta(days=1))
    week_start, next_week_start, _prev_week_start = _dashboard_week_boundaries(today)
    operator_actions = (
        session.query(EntityEvent)
        .filter(EntityEvent.org_id == org_id)
        .filter(EntityEvent.created_at >= week_start, EntityEvent.created_at < next_week_start)
        .filter(EntityEvent.actor_type == "user")
        .filter(EntityEvent.event_type.notin_(["user.login", "user.login_failed"]))
        .count()
    )
    counts = _dashboard_event_counts_by_day(org_id, session, week_start, next_week_start, actor_type="user")
    return {
        "operator_actions_week": operator_actions,
        "audit_log": {
            "limit": 10,
            "day": _dashboard_event_log_period(org_id, session, day_start, next_day_start, limit=10),
            "week": _dashboard_event_log_period(org_id, session, week_start, next_week_start, limit=10),
        },
        # (day, count) pairs: the codec keeps dict keys to strings.
        "operator_counts_by_day": sorted(counts.items()),
    }
