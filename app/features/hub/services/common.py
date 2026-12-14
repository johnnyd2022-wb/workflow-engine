"""Errors, block lookups and the member/business cards every Hub response is built from.

The cards are the *only* way a person or business appears in a Hub response. They carry Hub
profile fields and nothing else: no email, phone, role, org id or operational data (AC6, AC34).
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.features.hub.models import HubBlock, HubBusinessProfile, HubMember, HubNotification
from app.features.hub.services.topics import hint


class HubError(Exception):
    status = 400
    code = "invalid"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class NotFoundError(HubError):
    status, code = 404, "not_found"

    def __init__(self, message: str = "Not found."):
        super().__init__(message)


class ForbiddenError(HubError):
    status, code = 403, "forbidden"

    def __init__(self, message: str = "You can't do this in Hub."):
        super().__init__(message)


class ConflictError(HubError):
    status, code = 409, "conflict"


class InvalidError(HubError):
    status, code = 400, "invalid"


def parse_id(value) -> UUID:
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        raise NotFoundError() from None


def blocked_ids(db: Session, member_id) -> set:
    """Members hidden from ``member_id``: those they blocked and those who blocked them."""
    rows = (
        db.query(HubBlock.blocker_id, HubBlock.blocked_id)
        .filter(or_(HubBlock.blocker_id == member_id, HubBlock.blocked_id == member_id))
        .all()
    )
    return {blocked if blocker == member_id else blocker for blocker, blocked in rows}


def block_exists(a, b):
    return (
        select(HubBlock.id)
        .where(
            or_(
                (HubBlock.blocker_id == a) & (HubBlock.blocked_id == b),
                (HubBlock.blocker_id == b) & (HubBlock.blocked_id == a),
            )
        )
        .exists()
    )


def is_blocked_between(db: Session, a, b) -> bool:
    return db.query(block_exists(a, b)).scalar()


def initials(name: str) -> str:
    parts = [p for p in (name or "").split() if p and p[0].isalnum()]
    return ("".join(p[0] for p in parts[:2]) or "?").upper()


def business_map(db: Session, org_ids) -> dict:
    org_ids = {o for o in org_ids if o is not None}
    if not org_ids:
        return {}
    rows = db.query(HubBusinessProfile).filter(HubBusinessProfile.org_id.in_(org_ids)).all()
    return {row.org_id: row for row in rows}


def business_card(profile: HubBusinessProfile | None) -> dict | None:
    if profile is None:
        return None
    return {
        "id": str(profile.id),
        "name": profile.display_name,
        "tagline": profile.tagline,
        "region": profile.region,
        "industry": profile.industry,
        "initials": initials(profile.display_name),
        "active": bool(profile.is_active),
    }


def member_card(member: HubMember | None, businesses: dict, live: bool = True) -> dict:
    """``live`` comes from ``liveness`` (SQL, on this request); anything not live is a former member."""
    if member is None or not live:
        return {
            "id": None,
            "name": "Former member",
            "job_title": None,
            "initials": "?",
            "active": False,
            "business": None,
        }
    active = bool(member.is_active) and not member.suspended
    return {
        "id": str(member.id),
        "name": member.display_name if active else "Former member",
        "job_title": member.job_title if active else None,
        "initials": initials(member.display_name) if active else "?",
        "active": active,
        "business": business_card(businesses.get(member.org_id)) if active else None,
    }


def members_by_id(db: Session, ids) -> dict:
    ids = {i for i in ids if i is not None}
    if not ids:
        return {}
    return {m.id: m for m in db.query(HubMember).filter(HubMember.id.in_(ids)).all()}


def cards_for(db: Session, member_ids) -> dict:
    from app.features.hub.services.liveness import live_member_ids

    member_ids = set(member_ids)
    members = members_by_id(db, member_ids)
    live = live_member_ids(db, member_ids)
    businesses = business_map(db, {m.org_id for m in members.values()})
    return {mid: member_card(members.get(mid), businesses, mid in live) for mid in member_ids}


def _wants(member: HubMember | None, kind: str) -> bool:
    """An active member who hasn't switched this kind of notification off (AC28)."""
    return member is not None and member.is_active and (member.notification_prefs or {}).get(kind) is not False


def _deliver(db: Session, member: HubMember, kind: str, title: str, link: str | None, actor) -> None:
    db.add(
        HubNotification(
            org_id=member.org_id, member_id=member.id, actor_id=actor, kind=kind, title=title[:200], link=link
        )
    )
    hint(db, member.id, "hub.notification")


def notify(db: Session, member: HubMember, kind: str, title: str, link: str | None = None, *, actor) -> None:
    """Create an in-app notification unless the member switched this kind off (AC28), or the member
    and the ``actor`` (the member whose action caused it) have blocked each other (AC29)."""
    if _wants(member, kind) and (actor == member.id or not is_blocked_between(db, actor, member.id)):
        _deliver(db, member, kind, title, link, actor)


def notify_many(db: Session, members, kind: str, title: str, link: str | None = None, *, actor) -> None:
    """``notify`` for a fan-out, by the same rules, reading the actor's blocks once rather than per recipient."""
    wanted = [member for member in members if _wants(member, kind)]
    if not wanted:
        return
    hidden = blocked_ids(db, actor)
    for member in wanted:
        if member.id not in hidden:
            _deliver(db, member, kind, title, link, actor)


def iso(value) -> str | None:
    return value.isoformat() if value is not None else None
