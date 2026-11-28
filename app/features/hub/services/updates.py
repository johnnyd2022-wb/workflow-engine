"""The Hub's one background poll. Visibility and unread counts use the same database snapshot."""

from sqlalchemy import and_, case, false, func, or_, select, true
from sqlalchemy.orm import Session

from app.features.hub.models import HubConversation, HubMember, HubMessage, HubNotification
from app.features.hub.services import cursor
from app.features.hub.services.common import InvalidError, block_exists, iso
from app.features.hub.services.liveness import pillar_on_clause
from app.features.hub.services.membership import Viewer
from app.features.hub.services.profiles import notification_visibility

_PAGE_SIZE = 50


def _conversations(viewer: Viewer):
    low = HubConversation.member_low_id == viewer.id
    high = HubConversation.member_high_id == viewer.id
    other = case((low, HubConversation.member_high_id), else_=HubConversation.member_low_id)
    read_at = case((low, HubConversation.low_last_read_at), else_=HubConversation.high_last_read_at)
    return (
        select(HubConversation.id, read_at.label("read_at"))
        .join(HubMember, HubMember.id == other)
        .where(or_(low, high), ~block_exists(viewer.id, other), pillar_on_clause(HubMember.org_id, "dms"))
        .where(true() if viewer.pillar("dms") else false())
        .cte("member_conversations")
    )


def poll(db: Session, viewer: Viewer, *, since: str | None) -> dict | None:
    position = "begin"
    if since is not None:
        position, sep, counts = since.partition(".")
        if not sep or not counts or not position:
            raise InvalidError("That update link isn't valid.")

    conversations = _conversations(viewer)
    messages = (
        select(HubMessage)
        .join(conversations, conversations.c.id == HubMessage.conversation_id)
        .where(HubMessage.removed_at.is_(None))
    )
    unread = (
        messages.with_only_columns(func.count(HubMessage.id))
        .where(
            HubMessage.sender_id != viewer.id,
            or_(conversations.c.read_at.is_(None), HubMessage.created_at > conversations.c.read_at),
        )
        .scalar_subquery()
    )
    notifications = (
        select(func.count(HubNotification.id))
        .where(notification_visibility(viewer), HubNotification.read_at.is_(None))
        .scalar_subquery()
    )
    if since is None:
        recent = messages.order_by(HubMessage.created_at.desc(), HubMessage.id.desc()).limit(1).subquery()
    else:
        if position != "begin":
            timestamp, message_id = cursor.decode(position)
            messages = messages.where(
                or_(
                    HubMessage.created_at > timestamp,
                    and_(HubMessage.created_at == timestamp, HubMessage.id > message_id),
                )
            )
        recent = messages.order_by(HubMessage.created_at, HubMessage.id).limit(_PAGE_SIZE + 1).subquery()
    query = (
        select(
            unread.label("unread_messages"),
            notifications.label("unread_notifications"),
            recent,
        )
        .select_from(select(1).subquery().outerjoin(recent, true()))
        .order_by(recent.c.created_at, recent.c.id)
    )
    rows = db.execute(query).all()
    counts = {"messages": rows[0].unread_messages, "notifications": rows[0].unread_notifications}

    page = [r for r in rows[:_PAGE_SIZE] if r.id is not None]
    if page:
        last = page[-1]
        position = cursor.encode(last.created_at, last.id)
    next_cursor = f"{position}.{counts['messages']}-{counts['notifications']}"
    if since == next_cursor and not page:
        return None
    return {
        "cursor": next_cursor,
        "unread": counts,
        "has_more": len(rows) > _PAGE_SIZE,
        "messages": [
            {
                "id": str(r.id),
                "conversation_id": str(r.conversation_id),
                "body": r.body,
                "mine": r.sender_id == viewer.id,
                "created_at": iso(r.created_at),
            }
            for r in page
            if since is not None
        ],
    }
