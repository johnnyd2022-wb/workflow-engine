"""Groups: created by platform admins, or proposed by members and approved (spec A11)."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.features.hub.models._base import created_at, member_fk, org_fk, pk
from app.features.hub.models.offers import _in

GROUP_CATEGORIES = ("industry", "region", "interest", "collaboration")
GROUP_STATUSES = ("proposed", "active", "rejected", "archived")


class HubGroup(Base):
    __tablename__ = "hub_groups"
    __table_args__ = (
        CheckConstraint(_in("category", GROUP_CATEGORIES), name="ck_hub_groups_category"),
        CheckConstraint(_in("status", GROUP_STATUSES), name="ck_hub_groups_status"),
    )

    id = pk()
    org_id = org_fk()  # the proposer's or creator's org
    name = Column(String(80), nullable=False)
    category = Column(String(20), nullable=False)
    description = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default="proposed")
    created_by = member_fk()
    decided_by = Column(UUID(as_uuid=True), nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decision_note = Column(String(300), nullable=True)
    created_at = created_at()


class HubGroupMember(Base):
    __tablename__ = "hub_group_members"
    __table_args__ = (UniqueConstraint("group_id", "member_id", name="uq_hub_group_members"),)

    id = pk()
    org_id = org_fk()
    group_id = Column(UUID(as_uuid=True), ForeignKey("hub_groups.id", ondelete="CASCADE"), nullable=False, index=True)
    member_id = member_fk()
    created_at = created_at()
