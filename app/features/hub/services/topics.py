"""Pulse only signals a change. Hub's visibility-checked updates endpoint supplies all content."""

from app.core.db import db_session
from app.core.realtime import publish, user_topic
from app.core.realtime.settings import realtime_settings
from app.features.hub.models import HubMember
from app.features.hub.services.liveness import member_live_clause
from app.observability import get_logger

logger = get_logger(__name__)


def hub_topics(user, org_id):
    """Grant an existing, eligible member's topic without provisioning or touching last_seen."""
    if user is None or str(user.org_id) != str(org_id):
        return []
    member_id = (
        db_session.query(HubMember.id)
        .filter(HubMember.user_id == user.id, HubMember.org_id == org_id, member_live_clause())
        .scalar()
    )
    return [user_topic(member_id)] if member_id is not None else []


def hint(db, member_id, kind):
    """Commit a content-free notification with the write. Polling covers missing hints."""
    try:
        if realtime_settings().enabled:
            with db.begin_nested():
                publish(user_topic(member_id), kind, session=db)
    except Exception:
        logger.exception("hub.pulse_publish_failed", kind=kind)
