"""Products a person has said are not alcohol, so excise leaves them out (WB EXCISE-NOT-ALCOHOL)."""

import uuid

from sqlalchemy import TIMESTAMP, Column, ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class NotAlcoholProduct(TenantScoped, Base):
    __tablename__ = "compliance_not_alcohol_products"
    __table_args__ = (UniqueConstraint("org_id", "output_id", name="uq_not_alcohol_product_output"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # The product, by its workflow output's id (steps.outputs[].id), as Customs profiles are. Its library stock
    # shares it. Undoing the mark deletes the row; the audit log keeps who did each.
    output_id = Column(UUID(as_uuid=True), nullable=False)
    marked_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    marked_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
