"""Which organisations are demos the admin site built. Only an organisation with a row here can be
wiped by a demo reset: a customer may call their business anything, so a name proves nothing."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models import organisation  # noqa: F401 -- the table org_id points at
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class DemoOrganisation(TenantScoped, Base):
    __tablename__ = "demo_organisations"
    __table_args__ = (
        CheckConstraint("company IN ('new', 'established')", name="ck_demo_organisations_company"),
        CheckConstraint("state IN ('building', 'ready')", name="ck_demo_organisations_state"),
        # One demo of each company in use; a replacement is 'building' until it takes over.
        Index("uq_demo_organisations_ready", "company", unique=True, postgresql_where=text("state = 'ready'")),
    )

    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), primary_key=True)
    company = Column(String(20), nullable=False)
    state = Column(String(20), nullable=False, default="building")
    built_by = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
