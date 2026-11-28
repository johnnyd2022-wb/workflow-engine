"""Business profiles, member profiles and platform Hub admins."""

from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.db.models.models import Base
from app.features.hub.models._base import created_at, org_fk, pk, updated_at


class HubBusinessProfile(Base):
    """What a business shows about itself in Hub. Only these fields: never operational data."""

    __tablename__ = "hub_business_profiles"

    id = pk()
    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, unique=True)
    display_name = Column(String(120), nullable=False)
    tagline = Column(String(160), nullable=True)
    about = Column(Text, nullable=True)
    region = Column(String(80), nullable=True)
    industry = Column(String(80), nullable=True)
    website = Column(String(300), nullable=True)
    # False while the org has no active ``hub`` entitlement; its offers and profile are hidden.
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = created_at()
    updated_at = updated_at()


class HubMember(Base):
    """One person's Hub identity. Holds only what they chose to show in Hub."""

    __tablename__ = "hub_members"

    id = pk()
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True)
    org_id = org_fk()
    display_name = Column(String(120), nullable=False)
    job_title = Column(String(120), nullable=True)
    bio = Column(Text, nullable=True)
    # Kept in step with eligibility by ``services.eligibility``; the requester's own access is
    # always evaluated live, so this flag only decides how *others* see this member.
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    org_suspended_at = Column(DateTime(timezone=True), nullable=True)
    org_suspended_by = Column(UUID(as_uuid=True), nullable=True)
    platform_suspended_at = Column(DateTime(timezone=True), nullable=True)
    platform_suspended_by = Column(UUID(as_uuid=True), nullable=True)
    notification_prefs = Column(JSONB, nullable=False, default=dict, server_default="{}")
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    created_at = created_at()
    updated_at = updated_at()

    @property
    def suspended(self) -> bool:
        return self.org_suspended_at is not None or self.platform_suspended_at is not None


class HubPlatformAdmin(Base):
    """A Biz-e staff user who manages groups, stories and moderation across Hub.

    Granted only by the CLI (``workflow hub grant-admin``). No row exists by default.
    """

    __tablename__ = "hub_platform_admins"
    __table_args__ = (CheckConstraint("granted_by <> ''", name="ck_hub_platform_admins_granted_by"),)

    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    org_id = org_fk()
    granted_by = Column(String(120), nullable=False)
    granted_at = created_at()


class HubOrgSettings(Base):
    """Per-org overrides of the Hub rollout switches (spec A14). ``None`` = the platform default."""

    __tablename__ = "hub_org_settings"

    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), primary_key=True)
    hub = Column(Boolean, nullable=True)
    offers = Column(Boolean, nullable=True)
    feed = Column(Boolean, nullable=True)
    dms = Column(Boolean, nullable=True)
    groups = Column(Boolean, nullable=True)
    events = Column(Boolean, nullable=True)
    stories = Column(Boolean, nullable=True)
    anonymous = Column(Boolean, nullable=True)
    updated_by = Column(String(120), nullable=True)
    updated_at = updated_at()
