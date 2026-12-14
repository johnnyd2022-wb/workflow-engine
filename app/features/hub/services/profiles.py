"""Business and member profiles, the member directory, org member management, notifications."""

from __future__ import annotations

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.hub.models import HubBusinessProfile, HubMember, HubNotification
from app.features.hub.models.safety import NOTIFICATION_KINDS
from app.features.hub.services.common import (
    ForbiddenError,
    InvalidError,
    NotFoundError,
    block_exists,
    blocked_ids,
    business_card,
    business_map,
    initials,
    iso,
    member_card,
    parse_id,
)
from app.features.hub.services.liveness import (
    business_live_clause,
    live_member_ids,
    member_live_clause,
    pillar_on_clause,
)
from app.features.hub.services.membership import Viewer
from app.features.hub.services.switches import PILLAR_OF_KIND
from app.observability import get_logger

logger = get_logger(__name__)

BUSINESS_FIELDS = ("display_name", "tagline", "about", "region", "industry", "website")
MEMBER_FIELDS = ("display_name", "job_title", "bio")


def _business_full(profile: HubBusinessProfile) -> dict:
    return business_card(profile) | {"about": profile.about, "website": profile.website}


def get_business(db: Session, viewer: Viewer, business_id) -> dict:
    profile = (
        db.query(HubBusinessProfile)
        .filter(HubBusinessProfile.id == parse_id(business_id), business_live_clause())
        .first()
    )
    if profile is None:
        raise NotFoundError("Business not found.")
    hidden = blocked_ids(db, viewer.id)
    members = (
        db.query(HubMember)
        .filter(HubMember.org_id == profile.org_id, member_live_clause())
        .order_by(HubMember.display_name)
        .limit(50)
        .all()
    )
    businesses = {profile.org_id: profile}
    data = _business_full(profile)
    data["mine"] = profile.org_id == viewer.org_id
    data["can_edit"] = data["mine"] and viewer.can("hub.manage") and viewer.speaks_for_business
    data["members"] = [member_card(m, businesses) for m in members if m.id not in hidden]
    from app.features.hub.services.stories import for_business

    data["stories"] = for_business(db, viewer, profile.org_id)
    return data


def my_business(db: Session, viewer: Viewer) -> dict:
    profile = db.query(HubBusinessProfile).filter(HubBusinessProfile.org_id == viewer.org_id).first()
    return get_business(db, viewer, profile.id)


def update_business(db: Session, viewer: Viewer, values: dict) -> dict:
    if not viewer.can("hub.manage") or not viewer.speaks_for_business:
        raise ForbiddenError("Your role can't edit your business's Hub profile.")
    profile = db.query(HubBusinessProfile).filter(HubBusinessProfile.org_id == viewer.org_id).first()
    for key in BUSINESS_FIELDS:
        if key in values:
            setattr(profile, key, values[key])
    db.commit()
    logger.info("hub.business_profile_updated", business_id=str(profile.id))
    return _business_full(profile)


def get_member(db: Session, viewer: Viewer, member_id) -> dict:
    member_id = parse_id(member_id)
    member = db.get(HubMember, member_id)
    if member is None or member_id in blocked_ids(db, viewer.id) or member_id not in live_member_ids(db, {member_id}):
        raise NotFoundError("Member not found.")
    from app.features.hub.services.messages import can_message

    card = member_card(member, business_map(db, {member.org_id}))
    is_me = member.id == viewer.id
    return card | {
        "bio": member.bio,
        "me": is_me,
        "can_message": viewer.pillar("dms") and not is_me and can_message(db, viewer, member.id),
    }


def me(db: Session, viewer: Viewer) -> dict:
    m = viewer.member
    profile = db.query(HubBusinessProfile).filter(HubBusinessProfile.org_id == viewer.org_id).first()
    return {
        "id": str(m.id),
        "display_name": m.display_name,
        "job_title": m.job_title,
        "bio": m.bio,
        "initials": initials(m.display_name),
        "business": business_card(profile),
        "notification_prefs": {k: (m.notification_prefs or {}).get(k, True) for k in visible_kinds(viewer)},
        "can_publish": viewer.can("hub.publish") and viewer.speaks_for_business,
        "can_manage_business": viewer.can("hub.manage") and viewer.speaks_for_business,
        "can_manage_members": viewer.can("hub.manage") and viewer.can("users.manage"),
        "is_platform_admin": viewer.is_platform_admin,
        "pillars": {k: v for k, v in viewer.switches.items() if k != "hub"},
    }


def update_me(db: Session, viewer: Viewer, values: dict) -> dict:
    for key in MEMBER_FIELDS:
        if key in values:
            setattr(viewer.member, key, values[key])
    db.commit()
    return me(db, viewer)


def visible_kinds(viewer: Viewer) -> list[str]:
    return [k for k in NOTIFICATION_KINDS if viewer.pillar(PILLAR_OF_KIND[k])]


def update_prefs(db: Session, viewer: Viewer, prefs: dict) -> dict:
    unknown = set(prefs) - set(NOTIFICATION_KINDS)
    if unknown:
        raise InvalidError("Unknown notification kind.")
    viewer.member.notification_prefs = (viewer.member.notification_prefs or {}) | prefs
    db.commit()
    return me(db, viewer)


def directory(db: Session, viewer: Viewer, *, q: str | None, page: int = 1, per_page: int = 30) -> dict:
    query = (
        db.query(HubMember, HubBusinessProfile)
        .join(HubBusinessProfile, HubBusinessProfile.org_id == HubMember.org_id)
        .filter(member_live_clause(), business_live_clause())
    )
    hidden = blocked_ids(db, viewer.id)
    if hidden:
        query = query.filter(HubMember.id.notin_(hidden))
    if q:
        like = f"%{q.replace('%', r'\%').replace('_', r'\_')}%"
        query = query.filter(
            or_(
                HubMember.display_name.ilike(like),
                HubMember.job_title.ilike(like),
                HubBusinessProfile.display_name.ilike(like),
            )
        )
    total = query.count()
    rows = (
        query.order_by(func.lower(HubBusinessProfile.display_name), func.lower(HubMember.display_name))
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    return {
        "members": [member_card(m, {b.org_id: b}) for m, b in rows],
        "page": page,
        "pages": max(1, -(-total // per_page)),
        "total": total,
    }


def businesses(db: Session, viewer: Viewer) -> dict:
    rows = (
        db.query(HubBusinessProfile).filter(business_live_clause()).order_by(HubBusinessProfile.display_name).limit(300)
    )
    return {"businesses": [business_card(b) for b in rows]}


# --- org admins manage their own members (A2) ---------------------------------------------------


def _require_member_manager(viewer: Viewer) -> None:
    if not (viewer.can("hub.manage") and viewer.can("users.manage")):
        raise ForbiddenError("Managing your team's Hub access needs People and Hub management.")


def org_members(db: Session, viewer: Viewer) -> dict:
    _require_member_manager(viewer)
    rows = db.query(HubMember).filter(HubMember.org_id == viewer.org_id).order_by(HubMember.display_name).all()
    live = live_member_ids(db, {m.id for m in rows})
    return {
        "members": [
            {
                "id": str(m.id),
                "name": m.display_name,
                "job_title": m.job_title,
                "initials": initials(m.display_name),
                "status": "suspended_by_org"
                if m.org_suspended_at
                else ("suspended_by_hub" if m.platform_suspended_at else ("active" if m.id in live else "inactive")),
                "last_seen_at": iso(m.last_seen_at),
                "me": m.id == viewer.id,
            }
            for m in rows
        ]
    }


def set_org_suspension(db: Session, viewer: Viewer, member_id, *, suspended: bool) -> dict:
    _require_member_manager(viewer)
    member = db.get(HubMember, parse_id(member_id))
    if member is None or member.org_id != viewer.org_id:
        raise NotFoundError("Member not found.")
    if member.id == viewer.id:
        raise InvalidError("You can't change your own Hub access.")
    from app.features.hub.services.moderation import audit

    if suspended:
        member.org_suspended_at = utc_now()
        member.org_suspended_by = viewer.user.id
        member.is_active = False
    else:
        # Restore lifts only the org's suspension; a platform suspension stays (A19).
        member.org_suspended_at = None
        member.org_suspended_by = None
    audit(db, viewer, "member_suspended_by_org" if suspended else "member_restored_by_org", "member", member.id, {})
    db.commit()
    return {"id": str(member.id), "suspended": suspended}


# --- notifications ------------------------------------------------------------------------------


def notification_visibility(viewer: Viewer):
    # The actor may be from another org. Use the same visibility for history, the badge and mark-read.
    permitted = [
        and_(HubNotification.kind == kind, pillar_on_clause(HubMember.org_id, PILLAR_OF_KIND[kind]))
        for kind in visible_kinds(viewer)
    ]
    visible_actor = (
        select(HubMember.id).where(HubMember.id == HubNotification.actor_id, or_(False, *permitted)).exists()
    )
    return and_(
        HubNotification.member_id == viewer.id,
        visible_actor,
        ~block_exists(viewer.id, HubNotification.actor_id),
    )


def notifications(db: Session, viewer: Viewer) -> dict:
    rows = (
        db.query(HubNotification)
        .filter(notification_visibility(viewer))
        .order_by(HubNotification.created_at.desc())
        .limit(50)
        .all()
    )
    return {
        "notifications": [
            {
                "id": str(n.id),
                "kind": n.kind,
                "title": n.title,
                "link": n.link,
                "read": n.read_at is not None,
                "created_at": iso(n.created_at),
            }
            for n in rows
        ]
    }


def unread_counts(db: Session, viewer: Viewer) -> dict:
    count = (
        db.query(func.count(HubNotification.id))
        .filter(notification_visibility(viewer))
        .filter(HubNotification.read_at.is_(None))
        .scalar()
    )
    data = {"notifications": count}
    if viewer.pillar("dms"):
        from app.features.hub.services.messages import unread_total

        data["messages"] = unread_total(db, viewer)
    return data


def mark_read(db: Session, viewer: Viewer, notification_id=None) -> dict:
    query = db.query(HubNotification).filter(notification_visibility(viewer)).filter(HubNotification.read_at.is_(None))
    if notification_id is not None:
        query = query.filter(HubNotification.id == parse_id(notification_id))
    if query.update({HubNotification.read_at: utc_now()}, synchronize_session=False):
        from app.features.hub.services.topics import hint

        hint(db, viewer.id, "hub.notification")
    db.commit()
    return unread_counts(db, viewer)
