"""One-to-one direct messages (spec A8)."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.features.hub.models._base import created_at, member_fk, org_fk, pk


class HubConversation(Base):
    """A pair of members. ``member_low_id < member_high_id`` so each pair has one row."""

    __tablename__ = "hub_conversations"
    __table_args__ = (
        UniqueConstraint("member_low_id", "member_high_id", name="uq_hub_conversations_pair"),
        CheckConstraint("member_low_id < member_high_id", name="ck_hub_conversations_order"),
    )

    id = pk()
    org_id = org_fk()  # the starter's org
    member_low_id = member_fk()
    member_high_id = member_fk()
    low_last_read_at = Column(DateTime(timezone=True), nullable=True)
    high_last_read_at = Column(DateTime(timezone=True), nullable=True)
    last_message_at = Column(DateTime(timezone=True), nullable=True, index=True)
    created_at = created_at()


class HubMessage(Base):
    __tablename__ = "hub_messages"
    __table_args__ = (Index("ix_hub_messages_conversation", "conversation_id", "created_at"),)

    id = pk()
    org_id = org_fk()  # the sender's org
    conversation_id = Column(UUID(as_uuid=True), ForeignKey("hub_conversations.id", ondelete="CASCADE"), nullable=False)
    sender_id = member_fk()
    body = Column(Text, nullable=False)
    removed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = created_at()
