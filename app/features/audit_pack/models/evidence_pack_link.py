"""One frozen copy of the evidence pack, and the private link that opens it (WB AUDIT-CONNECT)."""

import uuid

from sqlalchemy import TIMESTAMP, CheckConstraint, Column, ForeignKey, Integer, LargeBinary, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import deferred

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class EvidencePackLink(TenantScoped, Base):
    """A row starts as a private copy only its business can see. Sharing it sets ``token_hash`` and
    ``expires_at`` together. The PDF itself is held here, so nothing an auditor opens reads live records."""

    __tablename__ = "evidence_pack_links"
    __table_args__ = (
        CheckConstraint("(token_hash IS NULL) = (expires_at IS NULL)", name="ck_evidence_pack_link_expires"),
        CheckConstraint("cancelled_at IS NULL OR content IS NULL", name="ck_evidence_pack_link_cancelled_wiped"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    business_name = Column(String(255), nullable=False)
    label = Column(String(100), nullable=True)  # the business's own note; never shown to the auditor
    content = deferred(Column(LargeBinary, nullable=True))
    size_bytes = Column(Integer, nullable=False)
    page_count = Column(Integer, nullable=False)
    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    reviewed_at = Column(TIMESTAMP(timezone=True), nullable=True)  # the business opened this exact copy
    token_hash = Column(String(64), nullable=True, unique=True)
    shared_at = Column(TIMESTAMP(timezone=True), nullable=True)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=True)
    cancelled_at = Column(TIMESTAMP(timezone=True), nullable=True)
    open_count = Column(Integer, nullable=False, default=0)
    first_opened_at = Column(TIMESTAMP(timezone=True), nullable=True)
    last_opened_at = Column(TIMESTAMP(timezone=True), nullable=True)
