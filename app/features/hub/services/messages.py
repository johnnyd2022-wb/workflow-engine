"""Direct messages (HUB-DM): one-to-one, readable only by the two participants (AC18-AC20)."""

from __future__ import annotations

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.hub.models import HubConversation, HubMember, HubMessage
from app.features.hub.services import cursor
from app.features.hub.services.common import (
    ForbiddenError,
    InvalidError,
    NotFoundError,
    blocked_ids,
    cards_for,
    is_blocked_between,
    iso,
    notify,
    parse_id,
)
from app.features.hub.services.liveness import live_member_ids, pillar_on_for
from app.features.hub.services.membership import Viewer
from app.features.hub.services.topics import hint
from app.observability import get_logger

logger = get_logger(__name__)


def _participant(conv: HubConversation, viewer: Viewer) -> str | None:
    if conv.member_low_id == viewer.id:
        return "low"
    if conv.member_high_id == viewer.id:
        return "high"
    return None


def _other(conv: HubConversation, side: str):
    return conv.member_high_id if side == "low" else conv.member_low_id


def _conversation(db: Session, viewer: Viewer, conversation_id) -> tuple[HubConversation, str]:
    conv = db.get(HubConversation, parse_id(conversation_id))
    side = _participant(conv, viewer) if conv is not None else None
    if side is None:
        # Non-participants, platform admins included, get the same answer as a missing row.
        raise NotFoundError("Conversation not found.")
    return conv, side


def can_message(db: Session, viewer: Viewer, other_id) -> bool:
    other = db.get(HubMember, other_id)
    return bool(
        other is not None
        and other.id != viewer.id
        and other.id in live_member_ids(db, {other.id})
        and pillar_on_for(db, other.org_id, "dms")
        and not is_blocked_between(db, viewer.id, other.id)
    )


def _require_can_message(db: Session, viewer: Viewer, other_id) -> None:
    if not can_message(db, viewer, other_id):
        raise ForbiddenError("You can't message this member.")


def _unread_counts(db: Session, viewer: Viewer, convs: list) -> dict:
    """Unread messages per conversation, in one query."""
    from sqlalchemy import case, func

    if not convs:
        return {}
    read_at = case(
        (HubConversation.member_low_id == viewer.id, HubConversation.low_last_read_at),
        else_=HubConversation.high_last_read_at,
    )
    rows = (
        db.query(HubMessage.conversation_id, func.count(HubMessage.id))
        .join(HubConversation, HubConversation.id == HubMessage.conversation_id)
        .filter(
            HubMessage.conversation_id.in_([c.id for c in convs]),
            HubMessage.sender_id != viewer.id,
            HubMessage.removed_at.is_(None),
            or_(read_at.is_(None), HubMessage.created_at > read_at),
        )
        .group_by(HubMessage.conversation_id)
        .all()
    )
    return dict(rows)


def _visible_conversations(db: Session, viewer: Viewer) -> list:
    """Your conversations, minus those with someone blocked either way or whose business has
    messages switched off (A23). Most recent first."""
    from app.features.hub.services.liveness import pillar_on_clause

    hidden = blocked_ids(db, viewer.id)
    rows = (
        db.query(HubConversation)
        .filter(or_(HubConversation.member_low_id == viewer.id, HubConversation.member_high_id == viewer.id))
        .filter(HubConversation.last_message_at.isnot(None))
        .order_by(HubConversation.last_message_at.desc())
        .limit(100)
        .all()
    )
    rows = [c for c in rows if _other(c, _participant(c, viewer)) not in hidden]
    others = {_other(c, _participant(c, viewer)) for c in rows}
    if not others:
        return []
    dms_on = {
        mid
        for (mid,) in db.query(HubMember.id).filter(HubMember.id.in_(others), pillar_on_clause(HubMember.org_id, "dms"))
    }
    return [c for c in rows if _other(c, _participant(c, viewer)) in dms_on]


def inbox(db: Session, viewer: Viewer) -> dict:
    rows = _visible_conversations(db, viewer)
    others = {_other(c, _participant(c, viewer)) for c in rows}
    cards = cards_for(db, others)
    unread = _unread_counts(db, viewer, rows)
    live = live_member_ids(db, others)
    last_by_conv: dict = {}
    if rows:
        from sqlalchemy import func

        latest = (
            db.query(HubMessage.conversation_id, func.max(HubMessage.created_at).label("at"))
            .filter(HubMessage.conversation_id.in_([c.id for c in rows]), HubMessage.removed_at.is_(None))
            .group_by(HubMessage.conversation_id)
            .subquery()
        )
        latest_messages = (
            db.query(HubMessage)
            .join(
                latest,
                (HubMessage.conversation_id == latest.c.conversation_id) & (HubMessage.created_at == latest.c.at),
            )
            .all()
        )
        last_by_conv = {msg.conversation_id: msg for msg in latest_messages}
    out = []
    for conv in rows:
        other_id = _other(conv, _participant(conv, viewer))
        last = last_by_conv.get(conv.id)
        out.append(
            {
                "id": str(conv.id),
                "with": cards[other_id],
                "can_reply": other_id in live,  # blocks and switches already filtered above
                "last_message": (last.body[:160] if last else None),
                "last_from_me": bool(last and last.sender_id == viewer.id),
                "last_message_at": iso(conv.last_message_at),
                "unread": unread.get(conv.id, 0),
            }
        )
    return {"conversations": out}


def unread_total(db: Session, viewer: Viewer) -> int:
    """Polled every minute while a Hub page is open: two queries, whatever the inbox size."""
    return sum(_unread_counts(db, viewer, _visible_conversations(db, viewer)).values())


def start(db: Session, viewer: Viewer, member_id) -> dict:
    other_id = parse_id(member_id)
    _require_can_message(db, viewer, other_id)
    low, high = sorted([viewer.id, other_id], key=str)
    if str(low) == str(high):
        raise InvalidError("You can't message yourself.")
    conv = (
        db.query(HubConversation)
        .filter(and_(HubConversation.member_low_id == low, HubConversation.member_high_id == high))
        .first()
    )
    if conv is None:
        conv = HubConversation(org_id=viewer.org_id, member_low_id=low, member_high_id=high)
        db.add(conv)
        db.commit()
    return {"id": str(conv.id)}


def _visible_conversation(db: Session, viewer: Viewer, conversation_id) -> tuple[HubConversation, str]:
    conv, side = _conversation(db, viewer, conversation_id)
    other_id = _other(conv, side)
    other = db.get(HubMember, other_id)
    if other_id in blocked_ids(db, viewer.id) or other is None or not pillar_on_for(db, other.org_id, "dms"):
        raise NotFoundError("Conversation not found.")
    return conv, side


def _advance_read_at(db: Session, conv: HubConversation, side: str, latest) -> None:
    read_at = HubConversation.low_last_read_at if side == "low" else HubConversation.high_last_read_at
    # A concurrent request may already have read a newer page.
    changed = (
        db.query(HubConversation)
        .filter(HubConversation.id == conv.id, or_(read_at.is_(None), read_at < latest))
        .update({read_at: latest}, synchronize_session=False)
    )
    if changed:
        hint(db, conv.member_low_id if side == "low" else conv.member_high_id, "hub.message")
    db.commit()


def mark_read(db: Session, viewer: Viewer, conversation_id, message_id) -> dict:
    conv, side = _visible_conversation(db, viewer, conversation_id)
    timestamp = (
        db.query(HubMessage.created_at)
        .filter(HubMessage.conversation_id == conv.id, HubMessage.id == parse_id(message_id))
        .scalar()
    )
    if timestamp is None:
        raise NotFoundError("Message not found.")
    _advance_read_at(db, conv, side, timestamp)
    return {"read": True}


def messages(db: Session, viewer: Viewer, conversation_id, *, after: str | None = None) -> dict:
    conv, side = _visible_conversation(db, viewer, conversation_id)
    other_id = _other(conv, side)
    limit = 50
    query = db.query(HubMessage).filter(HubMessage.conversation_id == conv.id, HubMessage.removed_at.is_(None))
    rows = cursor.older_than(query, HubMessage, after).order_by(HubMessage.created_at.desc(), HubMessage.id.desc())
    page, next_cursor = cursor.page(rows.limit(limit + 1).all(), limit)
    if page:
        _advance_read_at(db, conv, side, page[0].created_at)
    cards = cards_for(db, {viewer.id, other_id})
    return {
        "id": str(conv.id),
        "with": cards[other_id],
        "can_reply": can_message(db, viewer, other_id),
        "next_cursor": next_cursor,
        "messages": [
            {"id": str(m.id), "body": m.body, "mine": m.sender_id == viewer.id, "created_at": iso(m.created_at)}
            for m in reversed(page)
        ],
    }


def send(db: Session, viewer: Viewer, conversation_id, body: str) -> dict:
    conv, side = _conversation(db, viewer, conversation_id)
    other_id = _other(conv, side)
    _require_can_message(db, viewer, other_id)
    msg = HubMessage(org_id=viewer.org_id, conversation_id=conv.id, sender_id=viewer.id, body=body)
    db.add(msg)
    conv.last_message_at = utc_now()
    notify(
        db,
        db.get(HubMember, other_id),
        "dm",
        f"New message from {viewer.member.display_name}",
        f"/hub/messages/{conv.id}",
        actor=viewer.id,
    )
    # A direct message still arrives when its recipient opts out of DM notifications.
    hint(db, other_id, "hub.message")
    db.commit()
    logger.info("hub.message_sent", conversation_id=str(conv.id))
    return {"id": str(msg.id), "body": msg.body, "mine": True, "created_at": iso(msg.created_at)}


def message_for_report(db: Session, viewer: Viewer, message_id) -> HubMessage:
    msg = db.get(HubMessage, parse_id(message_id))
    if msg is None:
        raise NotFoundError("Message not found.")
    _conversation(db, viewer, msg.conversation_id)
    return msg
