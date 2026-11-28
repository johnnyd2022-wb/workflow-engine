"""Blocks, reports, in-app notifications and the moderation audit trail."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.db.models.models import Base
from app.features.hub.models._base import created_at, member_fk, org_fk, pk
from app.features.hub.models.offers import _in

REPORT_TARGETS = ("post", "comment", "message", "offer", "event", "member")
REPORT_STATUSES = ("open", "dismissed", "actioned")
NOTIFICATION_KINDS = ("comment", "reaction", "dm", "order_request", "event", "story", "group")


class HubBlock(Base):
    __tablename__ = "hub_blocks"
    __table_args__ = (
        UniqueConstraint("blocker_id", "blocked_id", name="uq_hub_blocks_pair"),
        CheckConstraint("blocker_id <> blocked_id", name="ck_hub_blocks_not_self"),
    )

    id = pk()
    org_id = org_fk()
    blocker_id = member_fk()
    blocked_id = member_fk()
    created_at = created_at()


class HubAnonymousBlock(Base):
    """Hides only anonymous content for this viewer without exposing the author's identity."""

    __tablename__ = "hub_anonymous_blocks"
    __table_args__ = (CheckConstraint("blocker_id <> author_id", name="ck_hub_anonymous_blocks_not_self"),)

    org_id = org_fk()
    blocker_id = Column(UUID(as_uuid=True), ForeignKey("hub_members.id", ondelete="CASCADE"), primary_key=True)
    author_id = Column(UUID(as_uuid=True), ForeignKey("hub_members.id", ondelete="CASCADE"), primary_key=True)


class HubReport(Base):
    __tablename__ = "hub_reports"
    __table_args__ = (
        CheckConstraint(_in("target_type", REPORT_TARGETS), name="ck_hub_reports_target"),
        CheckConstraint(_in("status", REPORT_STATUSES), name="ck_hub_reports_status"),
        Index("ix_hub_reports_status", "status", "created_at"),
    )

    id = pk()
    org_id = org_fk()  # the reporter's org
    reporter_id = member_fk()
    target_type = Column(String(20), nullable=False)
    target_id = Column(UUID(as_uuid=True), nullable=False)
    reason = Column(String(40), nullable=False)
    details = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default="open")
    resolved_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    resolution_note = Column(String(500), nullable=True)
    created_at = created_at()


class HubNotification(Base):
    __tablename__ = "hub_notifications"
    __table_args__ = (
        CheckConstraint(_in("kind", NOTIFICATION_KINDS), name="ck_hub_notifications_kind"),
        Index("ix_hub_notifications_member", "member_id", "created_at"),
    )

    id = pk()
    org_id = org_fk()  # the recipient's org
    member_id = member_fk(index=False)
    actor_id = Column(
        UUID(as_uuid=True),
        ForeignKey("hub_members.id", name="fk_hub_notifications_actor", ondelete="CASCADE"),
        nullable=True,
    )
    kind = Column(String(20), nullable=False)
    title = Column(String(200), nullable=False)
    link = Column(String(300), nullable=True)
    read_at = Column(DateTime(timezone=True), nullable=True)
    created_at = created_at()


class HubAuditEvent(Base):
    """Admin and moderation actions in Hub, with the acting user."""

    __tablename__ = "hub_audit_events"

    id = pk()
    org_id = org_fk()  # the actor's org
    actor_user_id = Column(UUID(as_uuid=True), nullable=True)  # None for the operator CLI
    actor_label = Column(String(120), nullable=True)
    action = Column(String(60), nullable=False)
    target_type = Column(String(30), nullable=False)
    target_id = Column(UUID(as_uuid=True), nullable=True)
    details = Column(JSONB, nullable=False, default=dict, server_default="{}")
    note = Column(Text, nullable=True)
    created_at = created_at()
