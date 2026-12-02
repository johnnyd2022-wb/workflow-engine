"""Groups (HUB-GROUPS): admin-created, or member-proposed and approved (spec A11)."""

from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.hub.models import HubGroup, HubGroupMember, HubMember
from app.features.hub.services.common import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    blocked_ids,
    cards_for,
    iso,
    notify,
    parse_id,
)
from app.features.hub.services.membership import Viewer
from app.features.hub.services.moderation import audit
from app.observability import get_logger

logger = get_logger(__name__)

MAX_OPEN_PROPOSALS = 3


def is_member(db: Session, viewer: Viewer, group_id) -> bool:
    return (
        db.query(HubGroupMember.id)
        .filter(HubGroupMember.group_id == group_id, HubGroupMember.member_id == viewer.id)
        .first()
        is not None
    )


def readable_group(db: Session, viewer: Viewer, group_id) -> HubGroup:
    group = db.get(HubGroup, parse_id(group_id))
    if group is None:
        raise NotFoundError("Group not found.")
    if group.status == "active":
        return group
    if viewer.is_platform_admin or (group.status == "proposed" and group.created_by == viewer.id):
        return group
    raise NotFoundError("Group not found.")


def _visible_members(db: Session, viewer: Viewer, query):
    hidden = blocked_ids(db, viewer.id)
    return query.filter(HubGroupMember.member_id.notin_(hidden)) if hidden else query


def _counts(db: Session, viewer: Viewer, ids: list) -> dict:
    query = db.query(HubGroupMember.group_id, func.count(HubGroupMember.id)).filter(HubGroupMember.group_id.in_(ids))
    return dict(_visible_members(db, viewer, query).group_by(HubGroupMember.group_id).all())


def serialize(
    db: Session, viewer: Viewer, group: HubGroup, counts: dict | None = None, mine: set | None = None
) -> dict:
    if counts is None:
        counts = _counts(db, viewer, [group.id])
    if mine is None:
        mine = {group.id} if is_member(db, viewer, group.id) else set()
    return {
        "id": str(group.id),
        "name": group.name,
        "category": group.category,
        "description": group.description,
        "status": group.status,
        "member_count": counts.get(group.id, 0),
        "joined": group.id in mine,
        "proposed_by_me": group.created_by == viewer.id,
        "decision_note": group.decision_note if (viewer.is_platform_admin or group.created_by == viewer.id) else None,
        "created_at": iso(group.created_at),
    }


def list_groups(db: Session, viewer: Viewer, *, status: str = "active") -> dict:
    query = db.query(HubGroup)
    if status == "proposed":
        if viewer.is_platform_admin:
            query = query.filter(HubGroup.status == "proposed")
        else:
            query = query.filter(HubGroup.status.in_(("proposed", "rejected")), HubGroup.created_by == viewer.id)
    else:
        query = query.filter(HubGroup.status == "active")
    rows = query.order_by(HubGroup.name.asc()).limit(200).all()
    ids = [g.id for g in rows]
    counts = _counts(db, viewer, ids)
    mine = {
        gid
        for (gid,) in db.query(HubGroupMember.group_id).filter(
            HubGroupMember.member_id == viewer.id, HubGroupMember.group_id.in_(ids or [None])
        )
    }
    return {"groups": [serialize(db, viewer, g, counts, mine) for g in rows], "is_admin": viewer.is_platform_admin}


def create(db: Session, viewer: Viewer, *, name: str, category: str, description: str | None) -> dict:
    duplicate = (
        # nosemgrep: name-as-identifier-filter -- uniqueness check on a new group's display name
        db.query(HubGroup.id)
        .filter(func.lower(HubGroup.name) == name.lower(), HubGroup.status.in_(("active", "proposed")))
        .first()
    )
    if duplicate:
        raise ConflictError("A group with this name already exists or is waiting for approval.")
    if not viewer.is_platform_admin:
        open_count = (
            db.query(func.count(HubGroup.id))
            .filter(HubGroup.created_by == viewer.id, HubGroup.status == "proposed")
            .scalar()
        )
        if open_count >= MAX_OPEN_PROPOSALS:
            raise ConflictError(f"You already have {MAX_OPEN_PROPOSALS} groups waiting for approval.")
    group = HubGroup(
        org_id=viewer.org_id,
        name=name,
        category=category,
        description=description,
        created_by=viewer.id,
        status="active" if viewer.is_platform_admin else "proposed",
    )
    db.add(group)
    db.flush()
    if group.status == "active":
        db.add(HubGroupMember(org_id=viewer.org_id, group_id=group.id, member_id=viewer.id))
        audit(db, viewer, "group_created", "group", group.id, {"name": name})
    db.commit()
    logger.info("hub.group_created", group_id=str(group.id), status=group.status)
    return serialize(db, viewer, group)


def decide(db: Session, viewer: Viewer, group_id, *, approve: bool, note: str | None) -> dict:
    if not viewer.is_platform_admin:
        raise ForbiddenError("Only Hub admins approve groups.")
    group = db.get(HubGroup, parse_id(group_id))
    if group is None or group.status != "proposed":
        raise NotFoundError("Proposal not found.")
    group.status = "active" if approve else "rejected"
    group.decided_by = viewer.user.id
    group.decided_at = utc_now()
    group.decision_note = note
    if approve:
        db.add(HubGroupMember(org_id=group.org_id, group_id=group.id, member_id=group.created_by))
    proposer = db.get(HubMember, group.created_by)
    notify(
        db,
        proposer,
        "group",
        f"Your group {group.name} was {'approved' if approve else 'not approved'}",
        f"/hub/groups/{group.id}",
        actor=viewer.id,
    )
    audit(db, viewer, "group_approved" if approve else "group_rejected", "group", group.id, {"note": note})
    db.commit()
    return serialize(db, viewer, group)


def archive(db: Session, viewer: Viewer, group_id) -> dict:
    if not viewer.is_platform_admin:
        raise ForbiddenError("Only Hub admins archive groups.")
    group = db.get(HubGroup, parse_id(group_id))
    if group is None or group.status != "active":
        raise NotFoundError("Group not found.")
    group.status = "archived"
    audit(db, viewer, "group_archived", "group", group.id, {})
    db.commit()
    return serialize(db, viewer, group)


def join(db: Session, viewer: Viewer, group_id) -> dict:
    group = readable_group(db, viewer, group_id)
    if group.status != "active":
        raise ConflictError("This group isn't open yet.")
    if not is_member(db, viewer, group.id):
        db.add(HubGroupMember(org_id=viewer.org_id, group_id=group.id, member_id=viewer.id))
        db.commit()
    return serialize(db, viewer, group)


def leave(db: Session, viewer: Viewer, group_id) -> dict:
    group = readable_group(db, viewer, group_id)
    db.query(HubGroupMember).filter(HubGroupMember.group_id == group.id, HubGroupMember.member_id == viewer.id).delete(
        synchronize_session=False
    )
    db.commit()
    return serialize(db, viewer, group)


def get(db: Session, viewer: Viewer, group_id) -> dict:
    group = readable_group(db, viewer, group_id)
    data = serialize(db, viewer, group)
    query = db.query(HubGroupMember.member_id).filter(HubGroupMember.group_id == group.id)
    member_ids = [m for (m,) in _visible_members(db, viewer, query).limit(60)]
    cards = cards_for(db, member_ids)
    data["members"] = [c for c in cards.values() if c["active"]][:30]
    return data


def options_for_viewer(db: Session, viewer: Viewer) -> list[dict]:
    rows = (
        db.query(HubGroup)
        .join(HubGroupMember, HubGroupMember.group_id == HubGroup.id)
        .filter(HubGroupMember.member_id == viewer.id, HubGroup.status == "active")
        .order_by(HubGroup.name)
        .all()
    )
    return [{"id": str(g.id), "name": g.name} for g in rows]
