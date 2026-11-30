"""Safety (HUB-SAFETY): blocks, reports, the moderation queue and the audit trail."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.hub.models import (
    HubAnonymousBlock,
    HubAuditEvent,
    HubBlock,
    HubComment,
    HubEvent,
    HubMember,
    HubMessage,
    HubOffer,
    HubPost,
    HubReport,
)
from app.features.hub.services.common import (
    ConflictError,
    ForbiddenError,
    InvalidError,
    NotFoundError,
    cards_for,
    iso,
    parse_id,
)
from app.observability import get_logger

logger = get_logger(__name__)

REPORT_REASONS = ("spam", "harassment", "inappropriate", "misleading", "other")


def audit(db: Session, viewer, action: str, target_type: str, target_id, details: dict, note: str | None = None):
    db.add(
        HubAuditEvent(
            org_id=viewer.org_id,
            actor_user_id=viewer.user.id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details={k: (str(v) if v is not None else None) for k, v in details.items()},
            note=note,
        )
    )
    logger.info(f"hub.{action}", target_type=target_type, target_id=str(target_id) if target_id else None)


# --- blocks -------------------------------------------------------------------------------------


def block(db: Session, viewer, member_id) -> dict:
    other = db.get(HubMember, parse_id(member_id))
    if other is None:
        raise NotFoundError("Member not found.")
    if other.id == viewer.id:
        raise InvalidError("You can't block yourself.")
    exists = db.query(HubBlock.id).filter(HubBlock.blocker_id == viewer.id, HubBlock.blocked_id == other.id).first()
    if not exists:
        db.add(HubBlock(org_id=viewer.org_id, blocker_id=viewer.id, blocked_id=other.id))
        db.commit()
        logger.info("hub.member_blocked")
    return {"blocked": True}


def block_anonymous(db: Session, viewer, target_type: str, target_id) -> dict:
    from sqlalchemy.dialects.postgresql import insert

    from app.features.hub.services.feed import _readable_post, readable_comment

    if target_type == "post":
        row = _readable_post(db, viewer, target_id, include_concealed=True)
    else:
        row = readable_comment(db, viewer, target_id, include_concealed=True)
    if not row.anonymous:
        raise NotFoundError("Anonymous content not found.")
    if row.author_id == viewer.id:
        raise InvalidError("You can't block yourself.")
    db.execute(
        insert(HubAnonymousBlock)
        .values(org_id=viewer.org_id, blocker_id=viewer.id, author_id=row.author_id)
        .on_conflict_do_nothing()
    )
    db.commit()
    return {"blocked": True}


def unblock(db: Session, viewer, member_id) -> dict:
    db.query(HubBlock).filter(HubBlock.blocker_id == viewer.id, HubBlock.blocked_id == parse_id(member_id)).delete(
        synchronize_session=False
    )
    db.commit()
    return {"blocked": False}


def list_blocks(db: Session, viewer) -> dict:
    ids = [b for (b,) in db.query(HubBlock.blocked_id).filter(HubBlock.blocker_id == viewer.id)]
    members = {m.id: m for m in db.query(HubMember).filter(HubMember.id.in_(ids or [None]))}
    # The blocker always sees who they blocked by name, even if that member has since left.
    return {"blocked": [{"id": str(m.id), "name": m.display_name} for m in (members[i] for i in ids if i in members)]}


# --- reports ------------------------------------------------------------------------------------


def _target_text(db: Session, viewer, target_type: str, target_id, *, for_admin: bool):
    """The reported item, checked readable by the reporter; returns (author member id, text)."""
    if target_type == "post":
        if for_admin:
            row = db.get(HubPost, target_id)
        else:
            from app.features.hub.services.feed import _readable_post

            row = _readable_post(db, viewer, target_id)
        return (row.author_id, row.body) if row else (None, None)
    if target_type == "comment":
        if for_admin:
            row = db.get(HubComment, target_id)
        else:
            from app.features.hub.services.feed import readable_comment

            row = readable_comment(db, viewer, target_id)
        return (row.author_id, row.body) if row else (None, None)
    if target_type == "message":
        if for_admin:
            row = db.get(HubMessage, target_id)
        else:
            from app.features.hub.services.messages import message_for_report

            row = message_for_report(db, viewer, target_id)
        return (row.sender_id, row.body) if row else (None, None)
    if target_type == "offer":
        if not for_admin:
            from app.features.hub.services.offers import get

            get(db, viewer, target_id)
        row = db.get(HubOffer, target_id)
        return (row.created_by, f"{row.title}: {row.product_name}") if row else (None, None)
    if target_type == "event":
        if not for_admin:
            from app.features.hub.services.events import _readable

            _readable(db, viewer, target_id)  # 404 unless the reporter can see it
        row = db.get(HubEvent, target_id)
        return (row.host_id, f"{row.title}") if row else (None, None)
    if target_type == "member":
        if not for_admin:
            from app.features.hub.services.profiles import get_member

            get_member(db, viewer, target_id)  # 404 unless live and not blocked either way
        row = db.get(HubMember, target_id)
        return (row.id, row.display_name) if row else (None, None)
    raise InvalidError("Choose what you're reporting.")


def report(db: Session, viewer, *, target_type: str, target_id, reason: str, details: str | None) -> dict:
    target_id = parse_id(target_id)
    author, _text = _target_text(db, viewer, target_type, target_id, for_admin=False)
    if author is None:
        raise NotFoundError("We couldn't find that.")
    if author == viewer.id:
        raise InvalidError("You can't report your own content.")
    duplicate = (
        db.query(HubReport.id)
        .filter(
            HubReport.reporter_id == viewer.id,
            HubReport.target_type == target_type,
            HubReport.target_id == target_id,
            HubReport.status == "open",
        )
        .first()
    )
    if duplicate:
        raise ConflictError("You've already reported this. A Hub admin will look at it.")
    row = HubReport(
        org_id=viewer.org_id,
        reporter_id=viewer.id,
        target_type=target_type,
        target_id=target_id,
        reason=reason,
        details=details,
    )
    db.add(row)
    db.commit()
    logger.info("hub.report_created", report_id=str(row.id), target_type=target_type)
    return {"id": str(row.id), "status": row.status}


def _require_admin(viewer) -> None:
    if not viewer.is_platform_admin:
        raise ForbiddenError("Only Hub admins can see the moderation queue.")


def queue(db: Session, viewer, *, status: str = "open") -> dict:
    _require_admin(viewer)
    rows = db.query(HubReport).filter(HubReport.status == status).order_by(HubReport.created_at.asc()).limit(200).all()
    items, people = [], set()
    for r in rows:
        author, text = _target_text(db, viewer, r.target_type, r.target_id, for_admin=True)
        people |= {r.reporter_id, author}
        items.append((r, author, text))
    cards = cards_for(db, people)
    return {
        "reports": [
            {
                "id": str(r.id),
                "target_type": r.target_type,
                "target_id": str(r.target_id),
                "reason": r.reason,
                "details": r.details,
                "status": r.status,
                "content": text,  # the reported item only, never the conversation around it
                "author": cards.get(author) if author else None,
                "author_member_id": str(author) if author else None,
                "reporter": cards.get(r.reporter_id),
                "resolution_note": r.resolution_note,
                "created_at": iso(r.created_at),
            }
            for r, author, text in items
        ]
    }


def resolve(db: Session, viewer, report_id, *, outcome: str, remove_content: bool, suspend_member: bool, note):
    _require_admin(viewer)
    r = db.get(HubReport, parse_id(report_id))
    if r is None:
        raise NotFoundError("Report not found.")
    if r.status != "open":
        raise ConflictError("This report is already resolved.")
    author, _ = _target_text(db, viewer, r.target_type, r.target_id, for_admin=True)
    now = utc_now()
    if outcome == "actioned":
        if remove_content:
            remove(db, viewer, r.target_type, r.target_id)
        if suspend_member and author is not None:
            suspend_platform(db, viewer, author, note=note, commit=False)
    elif remove_content or suspend_member:
        raise InvalidError("Dismissing a report takes no action.")
    r.status = outcome
    r.resolved_by_user_id = viewer.user.id
    r.resolved_at = now
    r.resolution_note = note
    audit(
        db,
        viewer,
        "report_resolved",
        "report",
        r.id,
        {"outcome": outcome, "removed": remove_content, "suspended": suspend_member},
        note,
    )
    db.commit()
    return {"id": str(r.id), "status": r.status}


def remove(db: Session, viewer, target_type: str, target_id) -> None:
    model = {"post": HubPost, "comment": HubComment, "message": HubMessage, "offer": HubOffer, "event": HubEvent}.get(
        target_type
    )
    if model is None:
        return
    row = db.get(model, target_id)
    if row is None:
        return
    row.removed_at = utc_now()
    if hasattr(row, "removed_by"):
        row.removed_by = viewer.user.id
    audit(db, viewer, "content_removed", target_type, target_id, {})


def suspend_platform(db: Session, viewer, member_id, *, note=None, commit=True) -> dict:
    _require_admin(viewer)
    member = db.get(HubMember, parse_id(member_id))
    if member is None:
        raise NotFoundError("Member not found.")
    if member.id == viewer.id:
        raise InvalidError("You can't suspend yourself.")
    member.platform_suspended_at = utc_now()
    member.platform_suspended_by = viewer.user.id
    member.is_active = False
    audit(db, viewer, "member_suspended_platform", "member", member.id, {}, note)
    if commit:
        db.commit()
    return {"id": str(member.id), "suspended": True}


def restore_platform(db: Session, viewer, member_id) -> dict:
    _require_admin(viewer)
    member = db.get(HubMember, parse_id(member_id))
    if member is None:
        raise NotFoundError("Member not found.")
    member.platform_suspended_at = None
    member.platform_suspended_by = None
    audit(db, viewer, "member_restored_platform", "member", member.id, {})
    db.commit()
    return {"id": str(member.id), "suspended": False}


def audit_log(db: Session, viewer) -> dict:
    _require_admin(viewer)
    rows = db.query(HubAuditEvent).order_by(HubAuditEvent.created_at.desc()).limit(200).all()
    return {
        "events": [
            {
                "action": e.action,
                "target_type": e.target_type,
                "target_id": str(e.target_id) if e.target_id else None,
                "details": e.details,
                "note": e.note,
                "created_at": iso(e.created_at),
            }
            for e in rows
        ]
    }
