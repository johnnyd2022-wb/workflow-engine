"""Meetups and events (HUB-EVENTS), with RSVPs."""

from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.hub.models import HubEvent, HubEventRsvp, HubGroup, HubMember
from app.features.hub.services.common import (
    ConflictError,
    InvalidError,
    NotFoundError,
    blocked_ids,
    cards_for,
    is_blocked_between,
    iso,
    notify,
    parse_id,
)
from app.features.hub.services.liveness import pillar_on_clause
from app.features.hub.services.membership import Viewer
from app.observability import get_logger

logger = get_logger(__name__)

EDITABLE = ("title", "kind", "description", "starts_at", "ends_at", "location", "capacity", "group_id")


def _visible(db: Session, viewer: Viewer, query):
    query = query.filter(HubEvent.removed_at.is_(None), pillar_on_clause(HubEvent.org_id, "events"))
    hidden = blocked_ids(db, viewer.id)
    if hidden:
        query = query.filter(HubEvent.host_id.notin_(hidden))
    return query


def _visible_rsvps(db: Session, viewer: Viewer, query):
    hidden = blocked_ids(db, viewer.id)
    return query.filter(HubEventRsvp.member_id.notin_(hidden)) if hidden else query


def _counts(db: Session, viewer: Viewer, ids) -> dict:
    query = db.query(HubEventRsvp.event_id, HubEventRsvp.status, func.count(HubEventRsvp.id)).filter(
        HubEventRsvp.event_id.in_(ids)
    )
    rows = _visible_rsvps(db, viewer, query).group_by(HubEventRsvp.event_id, HubEventRsvp.status).all()
    out: dict = {}
    for event_id, status, n in rows:
        out.setdefault(event_id, {"going": 0, "maybe": 0, "not_going": 0})[status] = n
    return out


def serialize(db: Session, viewer: Viewer, events: list) -> list[dict]:
    ids = [e.id for e in events]
    counts = _counts(db, viewer, ids)
    mine = dict(
        db.query(HubEventRsvp.event_id, HubEventRsvp.status).filter(
            HubEventRsvp.event_id.in_(ids or [None]), HubEventRsvp.member_id == viewer.id
        )
    )
    cards = cards_for(db, {e.host_id for e in events})
    groups = {}
    if viewer.pillar("groups"):
        gids = {e.group_id for e in events if e.group_id}
        groups = {
            g.id: {"id": str(g.id), "name": g.name} for g in db.query(HubGroup).filter(HubGroup.id.in_(gids or [None]))
        }
    return [
        {
            "id": str(e.id),
            "title": e.title,
            "kind": e.kind,
            "description": e.description,
            "starts_at": iso(e.starts_at),
            "ends_at": iso(e.ends_at),
            "location": e.location,
            "capacity": e.capacity,
            "cancelled": e.cancelled_at is not None,
            "host": cards[e.host_id],
            "mine": e.host_id == viewer.id,
            "group": groups.get(e.group_id),
            "counts": counts.get(e.id, {"going": 0, "maybe": 0, "not_going": 0}),
            "my_rsvp": mine.get(e.id),
        }
        for e in events
    ]


def upcoming(db: Session, viewer: Viewer, *, include_past: bool = False, limit: int = 50) -> dict:
    query = _visible(db, viewer, db.query(HubEvent))
    if not include_past:
        query = query.filter(func.coalesce(HubEvent.ends_at, HubEvent.starts_at) >= utc_now())
    rows = query.order_by(HubEvent.starts_at.asc()).limit(limit).all()
    return {"events": serialize(db, viewer, rows)}


def _readable(db: Session, viewer: Viewer, event_id) -> HubEvent:
    event = _visible(db, viewer, db.query(HubEvent).filter(HubEvent.id == parse_id(event_id))).first()
    if event is None:
        raise NotFoundError("Event not found.")
    return event


def get(db: Session, viewer: Viewer, event_id) -> dict:
    event = _readable(db, viewer, event_id)
    data = serialize(db, viewer, [event])[0]
    query = db.query(HubEventRsvp.member_id).filter(HubEventRsvp.event_id == event.id, HubEventRsvp.status == "going")
    cards = cards_for(db, [m for (m,) in _visible_rsvps(db, viewer, query).limit(60)])
    data["going"] = [c for c in cards.values() if c["active"]][:40]
    return data


def _check(values: dict, db: Session, viewer: Viewer) -> None:
    if values.get("ends_at") and values["ends_at"] <= values["starts_at"]:
        raise InvalidError("The event must end after it starts.")
    group_id = values.get("group_id")
    if group_id is not None:
        from app.features.hub.services import groups as groups_service

        if not viewer.pillar("groups"):
            raise InvalidError("Groups are switched off.")
        group = groups_service.readable_group(db, viewer, group_id)
        if group.status != "active":
            raise InvalidError("Choose an active group.")
        values["group_id"] = group.id


def create(db: Session, viewer: Viewer, values: dict) -> dict:
    _check(values, db, viewer)
    event = HubEvent(org_id=viewer.org_id, host_id=viewer.id, **{k: values.get(k) for k in EDITABLE})
    db.add(event)
    db.commit()
    logger.info("hub.event_created", event_id=str(event.id))
    return serialize(db, viewer, [event])[0]


def _own(db: Session, viewer: Viewer, event_id) -> HubEvent:
    event = db.get(HubEvent, parse_id(event_id))
    if event is None or event.host_id != viewer.id or event.removed_at is not None:
        raise NotFoundError("Event not found.")
    return event


def update(db: Session, viewer: Viewer, event_id, values: dict) -> dict:
    event = _own(db, viewer, event_id)
    merged = {k: getattr(event, k) for k in EDITABLE} | {k: v for k, v in values.items() if k in EDITABLE}
    _check(merged, db, viewer)
    for key in EDITABLE:
        setattr(event, key, merged.get(key))
    db.commit()
    return serialize(db, viewer, [event])[0]


def cancel(db: Session, viewer: Viewer, event_id) -> dict:
    event = _own(db, viewer, event_id)
    event.cancelled_at = utc_now()
    going = db.query(HubEventRsvp.member_id).filter(HubEventRsvp.event_id == event.id, HubEventRsvp.status == "going")
    for (member_id,) in going:
        if member_id != viewer.id:
            notify(
                db,
                db.get(HubMember, member_id),
                "event",
                f"{event.title} was cancelled",
                f"/hub/events/{event.id}",
                actor=viewer.id,
            )
    db.commit()
    logger.info("hub.event_cancelled", event_id=str(event.id))
    return serialize(db, viewer, [event])[0]


def rsvp(db: Session, viewer: Viewer, event_id, status: str) -> dict:
    event = _readable(db, viewer, event_id)
    if event.cancelled_at is not None:
        raise ConflictError("This event was cancelled.")
    if (event.ends_at or event.starts_at) < utc_now():
        raise ConflictError("This event has finished.")
    row = db.query(HubEventRsvp).filter(HubEventRsvp.event_id == event.id, HubEventRsvp.member_id == viewer.id).first()
    if status == "going" and event.capacity is not None and (row is None or row.status != "going"):
        db.query(HubEvent).filter(HubEvent.id == event.id).with_for_update().first()
        going = (
            db.query(func.count(HubEventRsvp.id))
            .filter(HubEventRsvp.event_id == event.id, HubEventRsvp.status == "going")
            .scalar()
        )
        if going >= event.capacity:
            raise ConflictError("This event is full.")
    if row is None:
        row = HubEventRsvp(org_id=viewer.org_id, event_id=event.id, member_id=viewer.id, status=status)
        db.add(row)
    else:
        row.status = status
    if status == "going" and event.host_id != viewer.id and not is_blocked_between(db, viewer.id, event.host_id):
        notify(
            db,
            db.get(HubMember, event.host_id),
            "event",
            f"{viewer.member.display_name} is going to {event.title}",
            f"/hub/events/{event.id}",
            actor=viewer.id,
        )
    db.commit()
    return serialize(db, viewer, [event])[0]
