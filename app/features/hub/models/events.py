"""Meetups and events, and RSVPs."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.features.hub.models._base import created_at, member_fk, org_fk, pk, updated_at
from app.features.hub.models.offers import _in

EVENT_KINDS = ("tasting", "visit", "workshop", "social", "other")
RSVP_STATUSES = ("going", "maybe", "not_going")


class HubEvent(Base):
    __tablename__ = "hub_events"
    __table_args__ = (
        CheckConstraint(_in("kind", EVENT_KINDS), name="ck_hub_events_kind"),
        CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name="ck_hub_events_dates"),
        CheckConstraint("capacity IS NULL OR capacity > 0", name="ck_hub_events_capacity"),
    )

    id = pk()
    org_id = org_fk()
    host_id = member_fk()
    group_id = Column(UUID(as_uuid=True), ForeignKey("hub_groups.id", ondelete="SET NULL"), nullable=True)
    title = Column(String(140), nullable=False)
    kind = Column(String(20), nullable=False)
    description = Column(Text, nullable=True)
    starts_at = Column(DateTime(timezone=True), nullable=False, index=True)
    ends_at = Column(DateTime(timezone=True), nullable=True)
    location = Column(String(200), nullable=True)
    capacity = Column(Integer, nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    removed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = created_at()
    updated_at = updated_at()


class HubEventRsvp(Base):
    __tablename__ = "hub_event_rsvps"
    __table_args__ = (
        CheckConstraint(_in("status", RSVP_STATUSES), name="ck_hub_event_rsvps_status"),
        UniqueConstraint("event_id", "member_id", name="uq_hub_event_rsvps"),
    )

    id = pk()
    org_id = org_fk()
    event_id = Column(UUID(as_uuid=True), ForeignKey("hub_events.id", ondelete="CASCADE"), nullable=False, index=True)
    member_id = member_fk()
    status = Column(String(20), nullable=False)
    created_at = created_at()
    updated_at = updated_at()
