"""The Pulse topic for Xero sync: ``org:<org_id>:xero``, hint kind ``xero.synced``.

Granted to a person of that org who can see Sales (``sales.view``); the hint carries only the request id,
never content. Pages refetch ``/api/crm/xero/status`` (and their own lists) when it arrives; with Pulse off
their poll does the same.
"""

from __future__ import annotations

from uuid import UUID

from app.observability import get_logger

logger = get_logger(__name__)

KIND = "xero.synced"


def xero_topic(org_id: UUID | str) -> str:
    return f"org:{org_id}:xero"


def xero_topics(user, org_id: UUID):
    """Topic provider (``app.core.realtime.register_topic_provider``)."""
    from app.core.security.access_policy import has_permission

    if user is None or str(getattr(user, "org_id", "")) != str(org_id):
        return []
    return [xero_topic(org_id)] if has_permission(user, "sales.view") else []


def publish_synced(db, org_id: UUID, row) -> None:
    """Queue the hint in the run's final transaction (sent on commit), only when Pulse is configured."""
    try:
        from app.core.realtime import publish
        from app.core.realtime.settings import realtime_settings

        if not realtime_settings().enabled:
            return
        with db.begin_nested():
            publish(xero_topic(org_id), KIND, ids=[row.id], session=db)
    except Exception:  # a missing hint only means the page's poll catches up
        logger.exception("xero_sync.pulse_publish_failed", org_id=str(org_id))
