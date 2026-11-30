"""Producer stories: written by Biz-e (platform admins), approved by the featured business."""

from sqlalchemy import CheckConstraint, Column, DateTime, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.db.models.models import Base
from app.features.hub.models._base import created_at, org_fk, pk, updated_at
from app.features.hub.models.offers import _in

STORY_STATUSES = ("draft", "awaiting_approval", "changes_requested", "approved", "published", "withdrawn")
STORY_VISIBILITIES = ("members", "public")


class HubStory(Base):
    __tablename__ = "hub_stories"
    __table_args__ = (
        CheckConstraint(_in("status", STORY_STATUSES), name="ck_hub_stories_status"),
        CheckConstraint(_in("visibility", STORY_VISIBILITIES), name="ck_hub_stories_visibility"),
    )

    id = pk()
    # The featured business: its hub.manage holders approve the story.
    org_id = org_fk()
    slug = Column(String(100), nullable=False, unique=True)
    title = Column(String(160), nullable=False)
    summary = Column(String(400), nullable=True)
    body = Column(Text, nullable=True)
    # [{"kind": "video|podcast|clip", "url": "https://…", "title": "…"}], allow-listed hosts only.
    media = Column(JSONB, nullable=False, default=list, server_default="[]")
    visibility = Column(String(20), nullable=False, default="members")
    status = Column(String(30), nullable=False, default="draft")
    created_by_user_id = Column(UUID(as_uuid=True), nullable=False)
    approved_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    approval_note = Column(String(500), nullable=True)
    published_at = Column(DateTime(timezone=True), nullable=True)
    created_at = created_at()
    updated_at = updated_at()
