"""Newsfeed posts, comments and reactions."""

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.features.hub.models._base import created_at, member_fk, org_fk, pk
from app.features.hub.models.offers import _in

POST_KINDS = ("update", "launch", "question", "offer", "story")
REACTION_KINDS = ("like", "celebrate", "insightful")


class HubPost(Base):
    __tablename__ = "hub_posts"
    __table_args__ = (
        CheckConstraint(_in("kind", POST_KINDS), name="ck_hub_posts_kind"),
        Index("ix_hub_posts_feed", "created_at", "id"),
    )

    id = pk()
    org_id = org_fk()
    author_id = member_fk()
    anonymous = Column(Boolean, nullable=False, default=False, server_default=false())
    group_id = Column(UUID(as_uuid=True), ForeignKey("hub_groups.id", ondelete="CASCADE"), nullable=True, index=True)
    kind = Column(String(20), nullable=False)
    body = Column(Text, nullable=False)
    offer_id = Column(UUID(as_uuid=True), ForeignKey("hub_offers.id", ondelete="SET NULL"), nullable=True)
    story_id = Column(UUID(as_uuid=True), ForeignKey("hub_stories.id", ondelete="SET NULL"), nullable=True)
    edited_at = Column(DateTime(timezone=True), nullable=True)
    removed_at = Column(DateTime(timezone=True), nullable=True)
    removed_by = Column(UUID(as_uuid=True), nullable=True)
    created_at = created_at()


class HubComment(Base):
    __tablename__ = "hub_comments"

    id = pk()
    org_id = org_fk()
    post_id = Column(UUID(as_uuid=True), ForeignKey("hub_posts.id", ondelete="CASCADE"), nullable=False, index=True)
    author_id = member_fk()
    anonymous = Column(Boolean, nullable=False, default=False, server_default=false())
    body = Column(Text, nullable=False)
    edited_at = Column(DateTime(timezone=True), nullable=True)
    removed_at = Column(DateTime(timezone=True), nullable=True)
    removed_by = Column(UUID(as_uuid=True), nullable=True)
    created_at = created_at()


class HubReaction(Base):
    __tablename__ = "hub_reactions"
    __table_args__ = (
        CheckConstraint(_in("kind", REACTION_KINDS), name="ck_hub_reactions_kind"),
        UniqueConstraint("post_id", "member_id", "kind", name="uq_hub_reactions_post_member_kind"),
    )

    id = pk()
    org_id = org_fk()
    post_id = Column(UUID(as_uuid=True), ForeignKey("hub_posts.id", ondelete="CASCADE"), nullable=False, index=True)
    member_id = member_fk()
    kind = Column(String(20), nullable=False)
    created_at = created_at()
